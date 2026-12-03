"""EMA 同側突破回踩與雙 K 線確認。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema, rma, true_range


DEFAULTS = {
    "trend_bars": 100,
    "ema_period": 50,
    "pivot_side": 2,
    "confirm_bars": 2,
    "atr_period": 14,
    "atr_mult": 1,
    "reward_risk": 1.4,
    "risk_pct": 2,
}

RANGES = {
    "trend_bars": (100, 150),
    "ema_period": (50, 50),
    "pivot_side": (2, 2),
    "confirm_bars": (2, 2),
    "atr_period": (14, 14),
    "atr_mult": (1, 1),
    "reward_risk": (1.4, 1.4),
    "risk_pct": (1, 2),  # [P1] [P2] 基礎風險百分比由回測設定套用。
}


@dataclass(frozen=True)
class Candle:
    number: int
    open_px: float
    high: float
    low: float
    close: float
    open_r: float
    high_r: float
    low_r: float
    close_r: float
    bid_close: float
    ask_close: float
    ema: float
    ema_r: float
    atr: float


@dataclass(frozen=True)
class Pivot:
    candle: Candle
    left: tuple[Candle, ...]
    right: tuple[Candle, ...]


@dataclass(frozen=True)
class Breakout:
    direction: str
    lower: float
    upper: float
    lower_r: float
    upper_r: float
    candle: Candle
    previous: Candle
    window_first: Candle
    high_recent: Pivot
    high_older: Pivot
    low_recent: Pivot
    low_older: Pivot
    correction: tuple[Candle, ...]


def round_finite(round_price, value):
    return round_price(value) if math.isfinite(value) else math.nan


def advance_average(value, previous, pending, period, alpha, series):
    # [D3] [D4] 由指標庫初始化，後續每根沿用上一根的平滑值。
    if math.isnan(value):
        pending.clear()
        return math.nan
    if not math.isnan(previous):
        return alpha * value + (1 - alpha) * previous
    pending.append(value)
    if len(pending) < period:
        return math.nan
    seeded = float(series(np.asarray(pending), period)[-1])
    pending.clear()
    return seeded


def record_pair(snapshot, key, value, rounded):
    snapshot[key] = value if math.isfinite(value) else None
    snapshot[f"{key}_r"] = rounded if math.isfinite(rounded) else None


def record_pivot(snapshot, key, pivot, price_key):
    candles = (*pivot.left, pivot.candle, *pivot.right)
    for offset, candle in enumerate(candles, start=-len(pivot.left)):
        if price_key == "high":
            level, rounded = candle.high, candle.high_r
        else:
            level, rounded = candle.low, candle.low_r
        name = key if offset == 0 else f"{key}_{offset:+}"
        record_pair(snapshot, name, level, rounded)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        checked = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = checked[name]
            if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 必須是數值")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower}–{upper} 之間")
            if name in ("trend_bars", "ema_period", "pivot_side", "confirm_bars", "atr_period"):
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                checked[name] = int(value)
            else:
                checked[name] = float(value)
        self.params = checked
        self.lookback = checked["trend_bars"] + max(checked["ema_period"], checked["atr_period"])
        self.ema_alpha = 2 / (checked["ema_period"] + 1)  # [D3]
        self.atr_alpha = 1 / checked["atr_period"]  # [D4]
        self.ema_pending = []
        self.atr_pending = []
        self.last_close_time = None
        self.seen = 0
        self.history = {}
        self.high_recent = None
        self.high_older = None
        self.low_recent = None
        self.low_older = None
        self.high_intact = False
        self.low_intact = False
        self.pattern = None
        self.retest = None
        self.retest_previous = None
        self.retest_extreme = None
        self.confirmations = 0

    def on_bar(self, ctx):
        # [D1] [D3] [D4] 首次從可取的最早一根起算，以後只取用新收盤的資料。
        frame = ctx.bars("H4", self.lookback)
        if len(frame) == 0:
            return None
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        first = self.last_close_time is None
        start = 0 if first else times.searchsorted(self.last_close_time, side="right")
        if start == len(times):
            return None

        def prices(field):
            return frame[field].to_numpy()[start:]

        bid_close, ask_close = prices("bid_close"), prices("ask_close")
        opening = (prices("bid_open") + prices("ask_open")) / 2
        high = (prices("bid_high") + prices("ask_high")) / 2
        low = (prices("bid_low") + prices("ask_low")) / 2
        close = (bid_close + ask_close) / 2
        previous = self.history.get(self.seen - 1)
        # [D4] 保留上一根收盤作為新批次首根真實波幅的基準。
        if previous is None:
            ranges = true_range(high, low, close)
        else:
            ranges = true_range(np.r_[previous.high, high], np.r_[previous.low, low], np.r_[previous.close, close])[1:]

        round_price = ctx.round_price
        instruction = None
        for index, close_time in enumerate(times[start:]):
            open_px, high_px, low_px, close_px = map(float, (opening[index], high[index], low[index], close[index]))
            ema_value = advance_average(
                close_px, previous.ema if previous else math.nan, self.ema_pending,
                self.params["ema_period"], self.ema_alpha, ema,
            )  # [D3]
            atr_value = advance_average(
                float(ranges[index]), previous.atr if previous else math.nan, self.atr_pending,
                self.params["atr_period"], self.atr_alpha, rma,
            )  # [D4]
            # [D1] 保存原值供計算，條件比較使用各自已取整的值。
            candle = Candle(
                self.seen, open_px, high_px, low_px, close_px,
                round_finite(round_price, open_px), round_finite(round_price, high_px),
                round_finite(round_price, low_px), round_finite(round_price, close_px),
                float(bid_close[index]), float(ask_close[index]), ema_value,
                round_finite(round_price, ema_value), atr_value,
            )
            current = index == len(close) - 1
            # [E8] 歷史根只供預熱及辨認擺點。先處理舊型態，再登記新突破。
            if not first or current:
                instruction = self.advance_pattern(ctx, candle, previous, current)
            upward, downward = self.advance_breakout_checks(candle)
            if (not first or current) and (upward or downward):
                self.register_breakout(round_price, candle, previous, upward, downward)

            # [D5] 當根才確認的擺點所需右側根含當根，留給下一根的觀察窗。
            self.history[candle.number] = candle
            self.confirm_pivots(candle.number)
            self.history.pop(candle.number - self.params["trend_bars"], None)
            self.seen += 1
            self.last_close_time = close_time
            previous = candle
        return instruction

    def confirm_pivots(self, number):
        # [D2] 當根收盤時只檢查剛滿足右側根數的候選根。
        side = self.params["pivot_side"]
        if number < 2 * side:
            return
        center = number - side
        pivot = self.history[center]
        left = tuple(self.history[index] for index in range(center - side, center))
        right = tuple(self.history[index] for index in range(center + 1, number + 1))
        neighbors = left + right
        if all(pivot.high_r > bar.high_r for bar in neighbors):
            self.high_older = self.high_recent
            self.high_recent = Pivot(pivot, left, right)
            self.high_intact = all(bar.close_r <= pivot.high_r for bar in right)  # [E2]
        if all(pivot.low_r < bar.low_r for bar in neighbors):
            self.low_older = self.low_recent
            self.low_recent = Pivot(pivot, left, right)
            self.low_intact = all(bar.close_r >= pivot.low_r for bar in right)  # [E3]

    def advance_breakout_checks(self, candle):
        # [E2] [E3] 先按截至上一根的狀態判定，再把當根納入後續判定。
        upward = downward = False
        if self.high_intact:
            level = self.high_recent.candle.high_r
            upward = candle.close_r > level  # [E2]
            self.high_intact = candle.close_r <= level
        if self.low_intact:
            level = self.low_recent.candle.low_r
            downward = candle.close_r < level  # [E3]
            self.low_intact = candle.close_r >= level
        return upward, downward

    def register_breakout(self, round_price, candle, previous, upward, downward):
        # [D5] [F1] 只用突破根之前的觀察窗，次近擺點的左側也須在窗內。
        start = candle.number - self.params["trend_bars"]
        first = self.history.get(start)
        high_recent, high_older = self.high_recent, self.high_older
        low_recent, low_older = self.low_recent, self.low_older
        if (first is None or high_older is None or low_older is None
                or high_older.left[0].number < start or low_older.left[0].number < start):
            return

        trend = (
            (previous.close_r, first.close_r),
            (high_recent.candle.high_r, high_older.candle.high_r),
            (low_recent.candle.low_r, low_older.candle.low_r),
        )  # [F2]
        if upward and all(recent > older for recent, older in trend):
            pivot, direction = high_recent.candle, "long"
            lower, upper = max(pivot.open_px, pivot.close), pivot.high  # [E2]
        elif downward and all(recent < older for recent, older in trend):
            pivot, direction = low_recent.candle, "short"
            lower, upper = pivot.low, min(pivot.open_px, pivot.close)  # [E3]
        else:
            return

        # [F3] [F4] [F5] 每個擺點只有首次收盤突破可能進入此檢查。
        correction = tuple(self.history[index] for index in range(pivot.number + 1, candle.number))
        if direction == "long":
            if not all(bar.close_r >= bar.ema_r for bar in correction):
                return
        elif not all(bar.close_r <= bar.ema_r for bar in correction):
            return

        # [E1] [E8] 登記方向與結構區，開始等待突破後的回踩。
        self.pattern = Breakout(
            direction, lower, upper, round_price(lower), round_price(upper),
            candle, previous, first, high_recent, high_older, low_recent, low_older, correction,
        )
        self.retest = None
        self.retest_previous = None
        self.retest_extreme = None
        self.confirmations = 0

    def advance_pattern(self, ctx, candle, previous, current):
        pattern = self.pattern
        if pattern is None:
            return None
        is_long = pattern.direction == "long"
        if self.retest is None:
            # [E4] 閉區間相交；回踩根本身不納入確認計數。
            if candle.low_r <= pattern.upper_r and candle.high_r >= pattern.lower_r:
                self.retest = candle
                self.retest_previous = previous
                self.retest_extreme = candle.low if is_long else candle.high  # [S2]
            return None

        if is_long:
            self.retest_extreme = min(self.retest_extreme, candle.low)  # [S2] 原值計算
            same_color = candle.close_r > candle.open_r  # [E5] [E7]
        else:
            self.retest_extreme = max(self.retest_extreme, candle.high)  # [S2] 原值計算
            same_color = candle.close_r < candle.open_r  # [E6] [E7]
        self.confirmations = self.confirmations + 1 if same_color else 0  # [E7]
        if self.confirmations < self.params["confirm_bars"]:
            return None

        self.pattern = None  # [E8] 首組確認即消耗型態。
        if not current or not math.isfinite(candle.atr):  # [E7] [E9]
            return None
        if ctx.position is not None or ctx.order is not None:  # [F6]
            return None

        round_price = ctx.round_price
        buffer = self.params["atr_mult"] * candle.atr  # [S1]
        if is_long:
            reference, reference_previous = candle.ask_close, previous.ask_close  # [X2]
            stop = self.retest_extreme - buffer  # [S1]
        else:
            reference, reference_previous = candle.bid_close, previous.bid_close  # [X2]
            stop = self.retest_extreme + buffer  # [S1]
        reference_r, stop_r = round_finite(round_price, reference), round_finite(round_price, stop)
        positive_risk = reference_r > stop_r if is_long else reference_r < stop_r  # [F7]
        if not positive_risk:
            return None

        # [X1] [X2] 以原值的參考價和止損計算固定止盈，交由引擎出場。
        if is_long:
            target = reference + self.params["reward_risk"] * (reference - stop)
        else:
            target = reference - self.params["reward_risk"] * (stop - reference)
        snapshot = self.entry_snapshot(round_price, pattern, candle, previous)
        record_pair(snapshot, "reference", reference, reference_r)
        record_pair(snapshot, "reference_prev", reference_previous, round_finite(round_price, reference_previous))
        record_pair(snapshot, "stop", stop, stop_r)
        # [E9] [P1] [P2] 市價開倉使用引擎按回測風險百分比計算的全額基礎倉位。
        return Open(pattern.direction, stop=stop, target=target, indicators=snapshot, size_factor=1)

    def entry_snapshot(self, round_price, pattern, candle, previous):
        snapshot = {"ema_seed": "sma", "atr_seed": "sma", "atr_method": "wilder"}
        for suffix, bar in (("", candle), ("_prev", previous)):
            record_pair(snapshot, f"open_px{suffix}", bar.open_px, bar.open_r)
            record_pair(snapshot, f"high{suffix}", bar.high, bar.high_r)
            record_pair(snapshot, f"low{suffix}", bar.low, bar.low_r)
            record_pair(snapshot, f"close{suffix}", bar.close, bar.close_r)
            record_pair(snapshot, f"ema{suffix}", bar.ema, bar.ema_r)
            record_pair(snapshot, f"atr{suffix}", bar.atr, round_finite(round_price, bar.atr))

        record_pair(snapshot, "breakout_close", pattern.candle.close, pattern.candle.close_r)
        record_pair(snapshot, "breakout_close_prev", pattern.previous.close, pattern.previous.close_r)
        record_pair(snapshot, "trend_first_close", pattern.window_first.close, pattern.window_first.close_r)
        record_pivot(snapshot, "swing_high", pattern.high_recent, "high")
        record_pivot(snapshot, "prior_swing_high", pattern.high_older, "high")
        record_pivot(snapshot, "swing_low", pattern.low_recent, "low")
        record_pivot(snapshot, "prior_swing_low", pattern.low_older, "low")
        pivot = pattern.high_recent.candle if pattern.direction == "long" else pattern.low_recent.candle
        record_pair(snapshot, "broken_pivot_open_px", pivot.open_px, pivot.open_r)
        record_pair(snapshot, "broken_pivot_close", pivot.close, pivot.close_r)
        for index, bar in enumerate(pattern.correction, start=1):
            record_pair(snapshot, f"correction_{index}_close", bar.close, bar.close_r)
            record_pair(snapshot, f"correction_{index}_ema", bar.ema, bar.ema_r)

        record_pair(snapshot, "zone_lower", pattern.lower, pattern.lower_r)
        record_pair(snapshot, "zone_upper", pattern.upper, pattern.upper_r)
        for suffix, bar in (("", self.retest), ("_prev", self.retest_previous)):
            record_pair(snapshot, f"retest_high{suffix}", bar.high, bar.high_r)
            record_pair(snapshot, f"retest_low{suffix}", bar.low, bar.low_r)
        extreme = self.retest_extreme
        record_pair(snapshot, "retest_extreme", extreme, round_finite(round_price, extreme))
        return snapshot
