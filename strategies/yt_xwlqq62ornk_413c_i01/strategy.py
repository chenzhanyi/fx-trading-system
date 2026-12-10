"""EURUSD H1 雙錨定 AVWAP 共振帶回撤策略。"""

from dataclasses import dataclass
from math import floor

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "swing_side": 4,
    "stop_buffer": 5,
    "exit_fraction": 0.95,
    "min_lot": 0.01,
    "lot_step": 0.01,
    "entry_factor": 1.0,
}
RANGES = {'swing_side': (1, 4), 'stop_buffer': (1, 5), 'exit_fraction': (0.8, 0.95), 'entry_factor': (0.5, 1.0)}
POINT_SIZE = float("0.0001")  # [S3] 基本信息定義的 EURUSD 點值。


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price_value(ctx, raw):
    raw = float(raw)
    return Price(raw, ctx.round_price(raw))  # [D1]


def price_snapshot(**prices):
    values = {}
    for name, price in prices.items():
        values[name] = price.raw if price is not None else None
        values[f"{name}_r"] = price.rounded if price is not None else None
    return values


@dataclass(frozen=True)
class Bar:
    open_time: object
    close_time: object
    open_px: Price
    high: Price
    low: Price
    close: Price
    volume: float
    weighted_price: float


@dataclass(eq=False)
class Swing:
    kind: str
    pivot: Bar
    extreme: Price
    volume_sum: float
    weighted_sum: float
    highest: float
    lowest: float

    def include(self, bar):
        # [D3] 從極值根起累積，零權重根貢獻為零。
        self.volume_sum += bar.volume
        self.weighted_sum += bar.weighted_price
        # [X3] 同一區間的原始價格極值，突破比較時才取整。
        self.highest = max(self.highest, bar.high.raw)
        self.lowest = min(self.lowest, bar.low.raw)


@dataclass(frozen=True)
class Band:
    first: Price
    second: Price
    lower: Price
    upper: Price


@dataclass
class Candidate:
    direction: str
    first: Swing
    middle: Swing
    second: Swing
    band: Band | None = None
    departure: tuple[Bar, Band] | None = None

    def calculate_band(self, ctx):
        # [D2] [D3] 分別使用兩個固定錨點至當前根的含首尾加權和。
        if self.first.volume_sum <= 0 or self.second.volume_sum <= 0:
            return None
        first = price_value(ctx, self.first.weighted_sum / self.first.volume_sum)
        second = price_value(ctx, self.second.weighted_sum / self.second.volume_sum)
        lower, upper = (first, second) if first.raw <= second.raw else (second, first)
        return Band(first, second, lower, upper)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            default = DEFAULTS[name]
            if name not in RANGES:
                allowed_types = (bool,) if type(default) is bool else (int, float)
                if type(value) not in allowed_types or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if type(default) is bool:
                allowed_types = (bool,)
            elif type(lower) is int and type(upper) is int:
                allowed_types = (int,)
            else:
                allowed_types = (int, float)
            if type(value) not in allowed_types or not lower <= value <= upper:
                raise ValueError(f"{name} 的型別或取值無效，允許範圍為 {lower}–{upper}")

        self.params = {**DEFAULTS, **params}
        self.window_size = 2 * self.params["swing_side"] + 1
        self.last_close_time = None
        self.last_close = None
        self.source = None
        self.window = []
        self.swings = []
        self.candidate = None
        self.breakout_reference = None
        self.breakout_processed = False

    def on_bar(self, ctx):
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":  # [D1]
            return None
        bars = ctx.bars("H1", self.window_size)  # [D1] [D4] [E4]
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy()
        start = 0
        if self.last_close_time is not None:
            start = close_times.searchsorted(self.last_close_time, side="right")
        if start == len(bars):
            return None

        open_times = bars["open_time"].to_numpy()[start:]
        sources = bars["source"].to_numpy()[start:]
        volumes = bars["volume"].to_numpy(dtype=float, na_value=np.nan)[start:]
        # [D1] 在原值上算中間價，只轉換尚未處理的根。
        mid_open, mid_high, mid_low, mid_close = (
            (bars[bid_col].to_numpy(dtype=float, na_value=np.nan)[start:]
             + bars[ask_col].to_numpy(dtype=float, na_value=np.nan)[start:]) / 2
            for bid_col, ask_col in (
                ("bid_open", "ask_open"), ("bid_high", "ask_high"),
                ("bid_low", "ask_low"), ("bid_close", "ask_close"),
            )
        )
        finite_close = np.isfinite(mid_close)
        valid = (np.isfinite(mid_open) & np.isfinite(mid_high) & np.isfinite(mid_low)
                 & finite_close & np.isfinite(volumes) & (volumes >= 0))  # [D3]

        position = ctx.position
        if position is None:  # [X3] [X4] 已結束或未成交的開倉不再有突破狀態。
            self.breakout_reference = None
            self.breakout_processed = False

        for index, close_time in enumerate(close_times[start:]):
            self.last_close_time = close_time
            previous_close = self.last_close
            self.last_close = price_value(ctx, mid_close[index]) if finite_close[index] else None
            is_current = index == len(volumes) - 1

            source = sources[index]
            # [D3] 無效根中斷資料段，持倉的固定參考價不受影響。
            if not valid[index] or not isinstance(source, str) or not source.strip() or source == "mixed":
                self.reset_segment(None)
            else:
                if source != self.source:
                    self.reset_segment(source)
                typical = (mid_high[index] + mid_low[index] + mid_close[index]) / (2 + 1)  # [D3]
                bar = Bar(
                    open_times[index], close_time,
                    price_value(ctx, mid_open[index]), price_value(ctx, mid_high[index]),
                    price_value(ctx, mid_low[index]), self.last_close,
                    float(volumes[index]), float(typical * volumes[index]),
                )
                appended = self.advance_segment(bar)
                if appended and position is None and self.candidate is None:
                    self.build_candidate()  # [D5]
                if self.candidate is not None:
                    instruction = self.check_entry(ctx, bar, is_current and position is None)
                    if instruction is not None:
                        return instruction

            if is_current and position is not None:
                return self.check_exit(position, self.last_close, previous_close)  # [X3]
        return None

    def reset_segment(self, source):
        # [D3] 清除原段的錨、擺動、區帶及離帶記錄。
        self.source = source
        self.window.clear()
        self.swings.clear()
        self.candidate = None

    def advance_segment(self, bar):
        # [D3] [D5] [X3] 只更新序列尾部及候選仍持有的錨點與中項。
        tracked = self.swings
        if self.candidate is not None:
            candidate = self.candidate
            tracked = dict.fromkeys((*self.swings, candidate.first, candidate.middle, candidate.second))
        for swing in tracked:
            swing.include(bar)

        # [D4] 只確認本根收盤剛補足右側窗口的極值。
        self.window.append(bar)
        if len(self.window) > self.window_size:
            self.window.pop(0)
        if len(self.window) < self.window_size:
            return False
        side = self.params["swing_side"]
        pivot = self.window[side]
        right = self.window[side + 1:]
        neighbors = self.window[:side] + right
        is_low = all(pivot.low.rounded < neighbor.low.rounded for neighbor in neighbors)
        is_high = all(pivot.high.rounded > neighbor.high.rounded for neighbor in neighbors)
        if is_low == is_high:
            return False

        kind = "low" if is_low else "high"
        extreme = pivot.low if is_low else pivot.high
        replacing = bool(self.swings) and self.swings[-1].kind == kind
        if replacing:
            last = self.swings[-1].extreme.rounded
            more_extreme = extreme.rounded < last if is_low else extreme.rounded > last
            if not more_extreme:
                return False

        swing = Swing(kind, pivot, extreme, pivot.volume, pivot.weighted_price,
                      pivot.high.raw, pivot.low.raw)
        for following in right:
            swing.include(following)  # [D3] [X3] 確認時補入極值根右側已收盤的根。
        if replacing:
            self.swings[-1] = swing  # [D4] 同類替換不建帶。
            return False
        self.swings.append(swing)  # [D4] 序列末三項涵蓋 D5 需要的全部極值。
        if len(self.swings) > 2 + 1:
            self.swings.pop(0)
        return True

    def build_candidate(self):
        if len(self.swings) < 2 + 1:
            return
        first, middle, second = self.swings
        shape = (first.kind, middle.kind, second.kind)
        # [D2] [D5] 建帶後保持方向和極值根，即使擺動序列其後更新。
        if shape == ("low", "high", "low") and second.extreme.rounded > first.extreme.rounded:
            self.candidate = Candidate("long", first, middle, second)
        elif shape == ("high", "low", "high") and second.extreme.rounded < first.extreme.rounded:
            self.candidate = Candidate("short", first, middle, second)

    def check_entry(self, ctx, bar, can_open):
        candidate = self.candidate
        previous_band = candidate.band
        band = candidate.calculate_band(ctx)
        candidate.band = band
        if band is None:  # [F2] 等候兩條線都可用。
            return None

        long_side = candidate.direction == "long"
        below = bar.close.rounded < band.lower.rounded
        above = bar.close.rounded > band.upper.rounded
        if (long_side and below) or (not long_side and above):  # [F1] [F2]
            self.candidate = None
            return None
        if (long_side and above) or (not long_side and below):  # [E3]
            if candidate.departure is None:
                candidate.departure = (bar, band)
            return None
        # [E3] 留在兩軌之間，含邊界，且須先前已離帶。
        if candidate.departure is None or not can_open or ctx.order is not None:  # [E5]
            return None

        previous = self.window[-2]
        now_open, now_close = bar.open_px.rounded, bar.close.rounded
        prev_open, prev_close = previous.open_px.rounded, previous.close.rounded
        if long_side:  # [E1] [E4]
            engulfed = (prev_close < prev_open and now_close > now_open
                        and now_open <= prev_close and now_close >= prev_open)
        else:  # [E2] [E4]
            engulfed = (prev_close > prev_open and now_close < now_open
                        and now_open >= prev_close and now_close <= prev_open)
        if not engulfed:
            return None

        stop_distance = self.params["stop_buffer"] * POINT_SIZE  # [S3]
        if long_side:
            stop = band.lower.raw - stop_distance  # [S1] [S3]
            reference = price_value(ctx, candidate.middle.highest)  # [X3]
        else:
            stop = band.upper.raw + stop_distance  # [S2] [S3]
            reference = price_value(ctx, candidate.middle.lowest)  # [X3]

        departed_bar, departed_band = candidate.departure
        snapshot = price_snapshot(
            open_px=bar.open_px, open_px_prev=previous.open_px,
            close=bar.close, close_prev=previous.close,
            high=bar.high, high_prev=previous.high, low=bar.low, low_prev=previous.low,
            avwap_first=band.first, avwap_first_prev=previous_band.first,
            avwap_second=band.second, avwap_second_prev=previous_band.second,
            lower=band.lower, lower_prev=previous_band.lower,
            upper=band.upper, upper_prev=previous_band.upper,
            departure_close=departed_bar.close, departure_lower=departed_band.lower,
            departure_upper=departed_band.upper, first_swing=candidate.first.extreme,
            middle_swing=candidate.middle.extreme, second_swing=candidate.second.extreme,
            breakout_reference=reference,
        )
        snapshot.update(
            source=self.source, stop=stop, departure_close_time=str(departed_bar.close_time),
            first_anchor_open_time=str(candidate.first.pivot.open_time),
            second_anchor_open_time=str(candidate.second.pivot.open_time),
            middle_swing_open_time=str(candidate.middle.pivot.open_time),
            avwap_convention="mid_hlc_mean_source_volume_inclusive_anchor",
            first_volume_sum=candidate.first.volume_sum, second_volume_sum=candidate.second.volume_sum,
        )
        self.breakout_reference = reference  # [E5] [X3]
        self.candidate = None  # [E5] 發令時即清除區帶和離帶記錄。
        # [X4] 不設固定止盈。引擎保留初始止損，包括分批後的餘倉。[S3]
        return Open(candidate.direction, stop=stop, indicators=snapshot,
                    size_factor=self.params["entry_factor"])  # [E5] [P1]

    def check_exit(self, position, close, previous_close):
        reference = self.breakout_reference
        if self.breakout_processed or reference is None or close is None:  # [X3] [X4]
            return None
        if position.direction == "long":
            crossed = close.rounded > reference.rounded  # [X1] [X3]
        else:
            crossed = close.rounded < reference.rounded  # [X2] [X3]
        if not crossed:
            return None

        self.breakout_processed = True  # [X4] 本次無指令或指令被拒也不再重試。
        lot_step = self.params["lot_step"]
        raw_steps = position.lots / lot_step
        steps = floor(raw_steps + 0.5)
        minimum = int(self.params["min_lot"] / lot_step)
        min_position_steps = 2 * minimum
        if steps < min_position_steps:
            return None
        target_steps = floor(steps * self.params["exit_fraction"])
        max_close_steps = steps - minimum
        close_steps = min(target_steps, max_close_steps)
        if close_steps < minimum:
            return None

        fraction = (close_steps + 0.5) / steps  # [X4]
        snapshot = price_snapshot(close=close, close_prev=previous_close,
                                  breakout_reference=reference, breakout_reference_prev=reference)
        snapshot.update(lots=position.lots, raw_steps=raw_steps, lot_steps=steps, min_lot_steps=minimum,
                        min_position_steps=min_position_steps, target_close_steps=target_steps,
                        max_close_steps=max_close_steps, close_steps=close_steps, fraction=fraction)
        return Close("首次突破", indicators=snapshot, fraction=fraction)  # [X1] [X2] [X4]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
