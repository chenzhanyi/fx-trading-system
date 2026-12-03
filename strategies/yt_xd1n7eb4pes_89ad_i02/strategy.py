"""水平位假突破反轉（Fade the Move）。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Context, Open
from fx.indicators import atr


DEFAULTS = {
    "atr_period": 14,
    "pivot_span": 2,
    "level_lookback": 60,
    "touch_count": 2,
    "level_tolerance": 5,
    "momentum_bars": 5,
    "momentum_atr": 2.0,
    "reclaim_bars": 2,
    "reclaim_atr": 0.8,
    "stop_buffer": 5,
    "size_factor": 1.0,
}

BAR_RANGES = {
    "momentum_bars": (2 + 1, DEFAULTS["momentum_bars"]),
    "reclaim_bars": (1, DEFAULTS["reclaim_bars"]),
}
POINT_VALUE = float("0.0001")  # [D1] EURUSD 的一點價格


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Pivot:
    index: int
    price: Price
    left: Price
    right: Price


@dataclass(frozen=True)
class Level:
    pivot: Pivot
    touches: tuple[tuple[Pivot, Price], ...]


@dataclass(frozen=True)
class Piercing:
    index: int
    side: int
    level: Level
    target: Pivot
    comparison_values: dict[str, Price]


@dataclass(frozen=True)
class MidPrices:
    open_px: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray

    def atr_at(self, index: int, period: int) -> float:
        # [D2] 取足指定根數的 TR 與第一根 TR 所需的前收盤。
        window = slice(index - period, index + 1)
        return atr(self.high[window], self.low[window], self.close[window], period)


def price(ctx: Context, value: float) -> Price:
    # [D1] 保留原值給差值、極值及送單，另存取整值給比較。
    raw = float(value)
    return Price(raw, ctx.round_price(raw))


def midpoint(bars, bid_field: str, ask_field: str) -> np.ndarray:
    # [D1]
    return (bars[bid_field].to_numpy() + bars[ask_field].to_numpy()) / 2


def record_price(snapshot: dict, name: str, value: Price) -> None:
    snapshot[name] = value.raw
    snapshot[f"{name}_r"] = value.rounded


def record_pivot(snapshot: dict, name: str, pivot: Pivot, index: int) -> None:
    snapshot[f"{name}_bars_ago"] = index - pivot.index
    record_price(snapshot, name, pivot.price)
    record_price(snapshot, f"{name}_left_extreme", pivot.left)
    record_price(snapshot, f"{name}_right_extreme", pivot.right)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        settings = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = settings[name]
            if isinstance(value, (bool, np.bool_, np.timedelta64)) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise ValueError(f"{name} 必須是數值")
            if name in BAR_RANGES:
                lower, upper = BAR_RANGES[name]
                if not lower <= value <= upper or value != int(value):
                    raise ValueError(f"{name} 必須是 {lower}–{upper} 的整數")
            elif value != default:
                raise ValueError(f"{name} 固定為 {default}")
            settings[name] = type(default)(value)

        self.params = settings
        # [D1] 從最早的動量起點回看，留足分型左側及 ATR 前收盤。
        self.piercing_history = settings["momentum_bars"] + max(
            settings["level_lookback"] + settings["pivot_span"],
            settings["atr_period"] + 1,
        )
        self.window = settings["reclaim_bars"] + self.piercing_history
        self.last_close_time = None
        self.last_index = -1
        self.high_pivots = []
        self.low_pivots = []
        self.piercings = []

    def confirm_pivot(self, ctx, data, row, index, levels, extreme, sign, tolerance):
        # [D3] 當前根是中心右側末根。對各側原始極值取整後做嚴格比較。
        span = self.params["pivot_span"]
        center = row - span
        window = data[center - span:row + 1]
        if not np.isfinite(window).all():
            return
        value = price(ctx, data[center])
        left = price(ctx, extreme(window[:span]))
        right = price(ctx, extreme(window[span + 1:]))
        if sign * value.rounded <= max(sign * left.rounded, sign * right.rounded):
            return
        pivot = Pivot(index - span, value, left, right)

        # [D4] 只為新分型登記價差合格的更早同類觸及，按中心時間由近到遠。
        touches = []
        for earlier in reversed(levels):
            distance = price(ctx, abs(value.raw - earlier.pivot.price.raw))
            if distance.rounded <= tolerance.rounded:
                touches.append((earlier.pivot, distance))
        levels.append(Level(pivot, tuple(touches)))

    def choose_level(self, levels, earliest, latest, side, close_a, close_before_b):
        # [D4] 最新可用中心的右側末根不能晚於 a。價位相等時保留較新的中心。
        limit = min(side * close_a.rounded, side * close_before_b.rounded)
        required = self.params["touch_count"] - 1  # 候選中心本身算一次觸及
        best = None
        for level in reversed(levels):
            if level.pivot.index > latest:
                continue
            candidate_price = side * level.pivot.price.rounded
            if candidate_price > limit or (
                best is not None and candidate_price <= side * best.pivot.price.rounded
            ):
                continue
            if len(level.touches) >= required and level.touches[required - 1][0].index >= earliest:
                best = level
        return best

    def find_piercing(self, ctx, mid, row, index, earliest):
        # [E3] 動量以 a 和 b 的收盤及截至 a 的 ATR 判定。
        p = self.params
        start = row - p["momentum_bars"]
        if not all(isfinite(mid.close[k]) for k in (start, row - 1, row)):
            return None
        close_a = price(ctx, mid.close[start])
        close_b = price(ctx, mid.close[row])
        if close_a.rounded == close_b.rounded:
            return None
        side = 1 if close_a.rounded > close_b.rounded else -1
        atr_a = mid.atr_at(start, p["atr_period"])
        if not isfinite(atr_a):
            return None
        move = price(ctx, side * (close_a.raw - close_b.raw))
        threshold = price(ctx, p["momentum_atr"] * atr_a)
        if move.rounded < threshold.rounded:
            return None

        close_before_b = price(ctx, mid.close[row - 1])
        index_a = index - p["momentum_bars"]
        supports = self.low_pivots if side == 1 else self.high_pivots
        level = self.choose_level(
            supports, earliest, index_a - p["pivot_span"], side, close_a, close_before_b,
        )
        extreme = mid.low[row] if side == 1 else mid.high[row]
        if level is None or not isfinite(extreme):
            return None
        penetration = price(ctx, extreme)
        level_on_side = side * level.pivot.price.rounded
        if side * penetration.rounded >= level_on_side or side * close_b.rounded > level_on_side:
            return None

        # [X1]
        # [X2] 名冊已更新至 b，選中心不晚於 a 的最後一個反向分型。
        targets = self.high_pivots if side == 1 else self.low_pivots
        target = next((item.pivot for item in reversed(targets) if item.pivot.index <= index_a), None)
        if target is None:
            return None

        values = {
            "close_a": close_a,
            "close_b": close_b,
            "close_before_b": close_before_b,
            "penetration_b": penetration,
            "atr_a": price(ctx, atr_a),
            "momentum_move": move,
            "momentum_threshold": threshold,
        }
        return Piercing(index, side, level, target, values)

    def entry(self, ctx, mid, index, tolerance):
        p = self.params
        # [E4] 先檢查 t 的反向實體。ATR 使用 t−1 及之前的資料。
        if not self.piercings or not all(isfinite(v) for v in (mid.open_px[-1], mid.close[-1], mid.close[-2])):
            return None
        close_now = price(ctx, mid.close[-1])
        open_now = price(ctx, mid.open_px[-1])
        if close_now.rounded == open_now.rounded:
            return None
        side = 1 if close_now.rounded > open_now.rounded else -1
        body = price(ctx, side * (close_now.raw - open_now.raw))
        atr_prev = mid.atr_at(len(mid.close) - 2, p["atr_period"])
        if not isfinite(atr_prev):
            return None
        threshold = price(ctx, p["reclaim_atr"] * atr_prev)
        if body.rounded < threshold.rounded:
            return None
        close_prev = price(ctx, mid.close[-2])

        # [E5] 由最新的 b 開始尋找，跳過 t 本身及無法定出兩個價位的候選。
        for piercing in reversed(self.piercings):
            age = index - piercing.index
            if age == 0 or piercing.side != side:
                continue
            level = piercing.level.pivot.price.rounded
            # [E1]
            # [E2]
            # [E4] 嚴格站回。只有隔兩根的候選有中間收盤，該根已站回就失效。
            if side * close_now.rounded <= side * level:
                continue
            if age > 1 and side * close_prev.rounded > side * level:
                continue
            if side * piercing.target.price.rounded <= side * close_now.rounded:  # [X2]
                continue

            # [S1]
            # [S2] 含 b 和 t 的原始低點或高點，加上指定點數的緩衝。
            extrema = mid.low[-age - 1:] if side == 1 else mid.high[-age - 1:]
            if not np.isfinite(extrema).all():
                continue
            edge = float(np.min(extrema) if side == 1 else np.max(extrema))
            stop = edge - side * p["stop_buffer"] * POINT_VALUE
            snapshot = {
                "piercing_bars_ago": age,
                "momentum_start_bars_ago": age + p["momentum_bars"],
                "atr_method": "sma",
                "stop_extreme": edge,
                "stop": stop,
            }
            values = {
                **piercing.comparison_values,
                "open_px": open_now,
                "close": close_now,
                "close_prev": close_prev,
                "reclaim_body": body,
                "atr_prev": price(ctx, atr_prev),
                "reclaim_threshold": threshold,
                "level_tolerance": tolerance,
            }
            if isfinite(mid.open_px[-2]):
                values["open_px_prev"] = price(ctx, mid.open_px[-2])
                values["reclaim_body_prev"] = price(ctx, side * (close_prev.raw - mid.open_px[-2]))
            atr_now = mid.atr_at(len(mid.close) - 1, p["atr_period"])
            if isfinite(atr_now):
                values["atr"] = price(ctx, atr_now)
            for name, value in values.items():
                record_price(snapshot, name, value)
            stop_field = "low" if side == 1 else "high"
            for bars_ago, value in enumerate(reversed(extrema)):
                record_price(snapshot, f"stop_{stop_field}_{bars_ago}_bars_ago", price(ctx, value))
            record_pivot(snapshot, "level", piercing.level.pivot, index)
            record_pivot(snapshot, "target", piercing.target, index)
            earliest = piercing.index - p["momentum_bars"] - p["level_lookback"] + 1
            touches = [(pivot, gap) for pivot, gap in piercing.level.touches if pivot.index >= earliest]
            snapshot["level_touch_count"] = 1 + len(touches)
            for number, (pivot, gap) in enumerate(touches, start=1):
                label = f"level_touch_{number}"
                record_pivot(snapshot, label, pivot, index)
                record_price(snapshot, f"{label}_distance", gap)

            # [E5] 市價成交由引擎處理。止損及止盈交付原價。[D1]
            return Open(
                "long" if side == 1 else "short",
                stop=stop,
                target=piercing.target.price.raw,
                indicators=snapshot,
                size_factor=p["size_factor"],  # [P1]
            )
        return None

    def on_bar(self, ctx: Context) -> Open | None:
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":  # [D1]
            return None
        bars = ctx.bars(ctx.timeframe, self.window)
        if len(bars) < self.window:  # [D1]
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if self.last_close_time is not None and times[-1] <= self.last_close_time:
            return None
        if self.last_close_time is None or self.last_close_time < times[0]:
            first_new = 0
            offset = 0
            self.high_pivots.clear()
            self.low_pivots.clear()
            self.piercings.clear()
        else:
            first_new = int(times.searchsorted(self.last_close_time, side="right"))
            offset = self.last_index + 1 - first_new

        mid = MidPrices(
            open_px=midpoint(bars, "bid_open", "ask_open"),
            high=midpoint(bars, "bid_high", "ask_high"),
            low=midpoint(bars, "bid_low", "ask_low"),
            close=midpoint(bars, "bid_close", "ask_close"),
        )  # [D1]
        p = self.params
        tolerance = price(ctx, p["level_tolerance"] * POINT_VALUE)
        last_row = len(bars) - 1
        earliest_piercing_row = max(self.piercing_history - 1, last_row - p["reclaim_bars"])
        for row in range(first_new, len(bars)):
            index = row + offset
            earliest = index - p["momentum_bars"] - p["level_lookback"] + 1
            # [D4] 只移除已早於本次及未來搜尋窗口的中心。
            for levels in (self.high_pivots, self.low_pivots):
                while levels and levels[0].pivot.index < earliest:
                    del levels[0]
            if row >= 2 * p["pivot_span"]:  # [D3]
                self.confirm_pivot(ctx, mid.high, row, index, self.high_pivots, np.max, 1, tolerance)
                self.confirm_pivot(ctx, mid.low, row, index, self.low_pivots, np.min, -1, tolerance)
            if row >= earliest_piercing_row:  # [E3]
                piercing = self.find_piercing(ctx, mid, row, index, earliest)
                if piercing is not None:
                    self.piercings.append(piercing)

        self.last_close_time = times[-1]
        self.last_index = last_row + offset
        earliest_b = self.last_index - p["reclaim_bars"]  # [E4]
        self.piercings = [piercing for piercing in self.piercings if piercing.index >= earliest_b]
        if ctx.position is not None:  # [E5] [S2] [X2] 由引擎按初始價位出場。
            return None
        return self.entry(ctx, mid, self.last_index, tolerance)
