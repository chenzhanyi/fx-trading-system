"""雙均線與支阻轉換位吞沒回調。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import sma


DEFAULTS = {
    "fast": 20,
    "slow": 200,
    "atr_period": 14,
    "swing_span": 2,
    "swing_lookback": 50,
    "overlap_atr": 0.5,
    "atr_buffer": 1,
    "reward_multiple": 2,
}
RANGES = {}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float | None


@dataclass(frozen=True)
class Bar:
    close_time: np.datetime64
    high: Price
    low: Price
    close: Price
    atr: float | None


@dataclass(frozen=True)
class Pivot:
    left_index: int
    close_time: np.datetime64
    price: Price
    neighbors: tuple[Price, ...]


@dataclass(frozen=True)
class Conversion:
    pivot: Pivot
    close_time: np.datetime64
    close: Price


def mid_prices(bars, field, start=0):
    # [D1]
    bid = bars[f"bid_{field}"].to_numpy()[start:]
    ask = bars[f"ask_{field}"].to_numpy()[start:]
    return (bid + ask) / 2


def price_pair(ctx, value):
    # [D1]
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if math.isfinite(raw) else None)


def record_price(snapshot, name, pair):
    snapshot[name] = pair.raw if pair.rounded is not None else None
    snapshot[f"{name}_r"] = pair.rounded


def utc_text(close_time):
    return str(np.datetime_as_string(close_time, timezone="UTC"))


class SwingBook:
    def __init__(self, side):
        self.side = side
        self.pending = []
        self.pivots_by_start = {}
        self.conversions = []

    def threshold_index(self, key):
        start, end = 0, len(self.pending)
        while start < end:
            middle = (start + end) // 2
            if self.pending[middle] < key:
                start = middle + 1
            else:
                end = middle
        return start

    def add_pivot(self, pivot):
        # [D4] 待轉換的擺點按已取整的突破門檻排序。
        key = (self.side * pivot.price.rounded, pivot.left_index)
        self.pending.insert(self.threshold_index(key), key)
        self.pivots_by_start[pivot.left_index] = pivot

    def advance(self, window_start, bar):
        # [D4] 左側比較根離開辨識窗時，該擺點隨之失效。
        expired = self.pivots_by_start.pop(window_start - 1, None)
        if expired is not None:
            key = (self.side * expired.price.rounded, expired.left_index)
            self.pending.pop(self.threshold_index(key))
        while self.conversions and self.conversions[-1].pivot.left_index < window_start:
            self.conversions.pop()

        # [D5] 僅取嚴格越過的門檻。同根轉換時，保留時間最近的候選根。
        if bar.close.rounded is None:
            return
        passed = self.threshold_index((self.side * bar.close.rounded, 0))
        if passed == 0:
            return
        crossed = self.pending[:passed]
        newest_start = max(start for _, start in crossed)
        newest = self.pivots_by_start[newest_start]
        for _, start in crossed:
            del self.pivots_by_start[start]
        del self.pending[:passed]

        # [D5] 較早的轉換只在其候選根較新、因而可能活得更久時保留。
        while self.conversions and self.conversions[-1].pivot.left_index <= newest_start:
            self.conversions.pop()
        self.conversions.append(Conversion(newest, bar.close_time, bar.close))

    def latest(self):
        # [D5]
        return self.conversions[-1] if self.conversions else None


def engulfing_direction(signal, previous, signal_open, previous_open):
    # [E3]
    # [E4]
    current_o, current_c = signal_open.rounded, signal.close.rounded
    previous_o, previous_c = previous_open.rounded, previous.close.rounded
    if None in (current_o, current_c, previous_o, previous_c):
        return None
    if (
        previous_c < previous_o and current_c > current_o
        and current_o <= previous_c and current_c >= previous_o
        and (current_o < previous_c or current_c > previous_o)
    ):
        return "long"
    if (
        previous_c > previous_o and current_c < current_o
        and current_o >= previous_c and current_c <= previous_o
        and (current_o > previous_c or current_c < previous_o)
    ):
        return "short"
    return None


def overlap_bounds(ctx, level, atr_value, multiple):
    # [E2]
    if atr_value is None:
        return None
    width = multiple * atr_value
    return price_pair(ctx, level.raw - width), price_pair(ctx, level.raw + width)


def reaches_levels(bar, fast, level, bounds):
    # [E2]
    if bounds is None:
        return False
    lower, upper = bounds
    if None in (bar.low.rounded, bar.high.rounded, fast.rounded, lower.rounded, upper.rounded):
        return False
    return (
        bar.low.rounded <= min(fast.rounded, level.rounded)
        and bar.high.rounded >= max(fast.rounded, level.rounded)
        and lower.rounded <= fast.rounded <= upper.rounded
    )


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數字")
            if value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
        self.params = DEFAULTS.copy()
        self.minimum_history = max(
            self.params["slow"], self.params["fast"] + 1,
            self.params["atr_period"] + 1, self.params["swing_lookback"] + 2,
        )  # [D3]
        self.last_close_time = None
        self.history_count = 0
        self.atr_prev_close = None
        self.atr_seed_sum = 0.0
        self.atr_seed_count = 0
        self.atr_value = None
        self.atr_start_time = None
        self.recent_bars = []
        self.swing_end_index = -1
        self.swing_bars = []
        self.support = SwingBook(1)
        self.resistance = SwingBook(-1)

    def bars_to_advance(self, ctx):
        # [D3] 首次取得全部可見暖機資料。其後只在有多根新收盤時擴張切片。
        count = self.minimum_history if self.last_close_time is None else 2
        while True:
            bars = ctx.bars("H1", count)
            if len(bars) == 0:
                return bars, np.empty(0, dtype="datetime64[ns]")
            times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
            if len(times) < count or (self.last_close_time is not None and times[0] <= self.last_close_time):
                return bars, times
            count *= 2

    def advance_atr(self, high, low, close, close_time):
        # [D3] 缺值後重建 TR 種子。遞推保留規則單指定的運算式。
        if not all(math.isfinite(value) for value in (high, low, close)):
            self.atr_prev_close = None
            self.atr_seed_sum = 0.0
            self.atr_seed_count = 0
            self.atr_value = None
            self.atr_start_time = None
            return None
        tr = high - low
        if self.atr_prev_close is None:
            self.atr_start_time = close_time
        else:
            tr = max(tr, abs(high - self.atr_prev_close), abs(low - self.atr_prev_close))
        self.atr_prev_close = close
        period = self.params["atr_period"]
        if self.atr_value is not None:
            self.atr_value = (self.atr_value * (period - 1) + tr) / period
        else:
            self.atr_seed_sum += tr
            self.atr_seed_count += 1
            if self.atr_seed_count == period:
                self.atr_value = self.atr_seed_sum / period
        return self.atr_value

    def advance_swings(self, bar):
        # [D4] 呼叫時 bar 恰為當前訊號根之前第二根。
        self.swing_end_index += 1
        window_start = self.swing_end_index - self.params["swing_lookback"] + 1
        # [D5] 本根可轉換已確認的擺點，之後才加入本根確認的新擺點。
        self.support.advance(window_start, bar)
        self.resistance.advance(window_start, bar)

        span = self.params["swing_span"]
        self.swing_bars.append(bar)
        if len(self.swing_bars) < 2 * span + 1:
            return
        # [D4]
        pivot_bar = self.swing_bars[span]
        neighbors = self.swing_bars[:span] + self.swing_bars[span + 1:]
        first = self.swing_end_index - 2 * span
        high = pivot_bar.high.rounded
        highs = tuple(neighbor.high for neighbor in neighbors)
        if high is not None and all(p.rounded is not None and high > p.rounded for p in highs):
            self.support.add_pivot(Pivot(first, pivot_bar.close_time, pivot_bar.high, highs))
        low = pivot_bar.low.rounded
        lows = tuple(neighbor.low for neighbor in neighbors)
        if low is not None and all(p.rounded is not None and low < p.rounded for p in lows):
            self.resistance.add_pivot(Pivot(first, pivot_bar.close_time, pivot_bar.low, lows))
        self.swing_bars.pop(0)

    def collect_new(self, ctx, bars, times, first):
        # [D1] [D3] [D4]
        highs = mid_prices(bars, "high", first)
        lows = mid_prices(bars, "low", first)
        closes = mid_prices(bars, "close", first)
        for close_time, high_raw, low_raw, close_raw in zip(times[first:], highs, lows, closes):
            high = price_pair(ctx, high_raw)
            low = price_pair(ctx, low_raw)
            close = price_pair(ctx, close_raw)
            atr_value = self.advance_atr(high.raw, low.raw, close.raw, close_time)
            if len(self.recent_bars) == 2:
                self.advance_swings(self.recent_bars.pop(0))
            self.recent_bars.append(Bar(close_time, high, low, close, atr_value))
            self.history_count += 1
        self.last_close_time = times[-1]

    def on_bar(self, ctx):
        # [D1]
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        bars, times = self.bars_to_advance(ctx)
        first = 0 if self.last_close_time is None else times.searchsorted(self.last_close_time, side="right")
        if first == len(times):
            return None
        self.collect_new(ctx, bars, times, first)
        if times[-1] != ctx.now.to_datetime64() or self.history_count < self.minimum_history:
            return None
        # [E5] [S2] [X2] 固定保護價由引擎觸發。
        if ctx.position is not None:
            return None
        previous, signal = self.recent_bars
        if signal.atr is None:
            return None  # [D3]

        opening = mid_prices(bars, "open", -2)
        signal_open = price_pair(ctx, opening[-1])
        previous_open = price_pair(ctx, opening[-2])
        direction = engulfing_direction(signal, previous, signal_open, previous_open)
        if direction is None:
            return None

        # [D2] 只計算入場所需的均線，長均線僅比較訊號根。
        history = bars if len(bars) >= self.minimum_history else ctx.bars("H1", self.minimum_history)
        if len(history) < self.minimum_history:
            return None  # [D1]
        p = self.params
        closes = mid_prices(history, "close", -max(p["slow"], p["fast"] + 1))
        slow = price_pair(ctx, sma(closes[-p["slow"]:], p["slow"])[-1])
        if slow.rounded is None:
            return None  # [D1]
        fast_values = sma(closes[-(p["fast"] + 1):], p["fast"])
        fast = price_pair(ctx, fast_values[-1])
        fast_prev = price_pair(ctx, fast_values[-2])
        if fast.rounded is None:
            return None  # [D1]

        # [F1]
        if direction == "long":
            allowed = signal.close.rounded > max(fast.rounded, slow.rounded)
            conversion = self.support.latest()
        else:
            allowed = signal.close.rounded < min(fast.rounded, slow.rounded)
            conversion = self.resistance.latest()
        if not allowed or conversion is None:
            return None  # [E1]

        level = conversion.pivot.price
        bounds = overlap_bounds(ctx, level, signal.atr, p["overlap_atr"])
        bounds_prev = overlap_bounds(ctx, level, previous.atr, p["overlap_atr"])
        # [E2]
        if reaches_levels(signal, fast, level, bounds):
            touch = "signal"
        elif reaches_levels(previous, fast_prev, level, bounds_prev):
            touch = "previous"
        else:
            return None

        # [S1] [S2] [X2] 用原值計算極值、保護價及風險距離。
        buffer = p["atr_buffer"] * signal.atr
        if direction == "long":
            if signal.low.rounded is None or previous.low.rounded is None:
                return None  # [D1] [S2]
            pullback_extreme = min(signal.low.raw, previous.low.raw)
            stop = min(level.raw, pullback_extreme) - buffer
            entry_reference = float(bars["ask_close"].to_numpy()[-1])
            risk_distance = entry_reference - stop
            target = entry_reference + p["reward_multiple"] * risk_distance  # [X1]
        else:
            if signal.high.rounded is None or previous.high.rounded is None:
                return None  # [D1] [S2]
            pullback_extreme = max(signal.high.raw, previous.high.raw)
            stop = max(level.raw, pullback_extreme) + buffer
            entry_reference = float(bars["bid_close"].to_numpy()[-1])
            risk_distance = stop - entry_reference
            target = entry_reference - p["reward_multiple"] * risk_distance  # [X1]
        if not all(math.isfinite(value) for value in (risk_distance, stop, target)) or risk_distance <= 0:
            return None  # [D1] [X2]

        snapshot = {
            "atr_method": "wilder",
            "atr_seed": "mean_of_initial_true_ranges",
            "atr_first_true_range": "high_minus_low",
            "atr_start_time": utc_text(self.atr_start_time),
            "swing_time": utc_text(conversion.pivot.close_time),
            "conversion_time": utc_text(conversion.close_time),
            "touch_bar": touch,
        }
        for name, pair in (
            ("open_px", signal_open), ("open_px_prev", previous_open),
            ("high", signal.high), ("high_prev", previous.high),
            ("low", signal.low), ("low_prev", previous.low),
            ("close", signal.close), ("close_prev", previous.close),
            ("fast", fast), ("fast_prev", fast_prev), ("slow", slow),
            ("key_level", level), ("conversion_close", conversion.close),
            ("entry_reference", price_pair(ctx, entry_reference)),
            ("pullback_extreme", price_pair(ctx, pullback_extreme)),
            ("initial_stop", price_pair(ctx, stop)), ("initial_target", price_pair(ctx, target)),
            ("risk_distance", price_pair(ctx, risk_distance)),
        ):
            record_price(snapshot, name, pair)
        for suffix, bar, pair in (("", signal, bounds), ("_prev", previous, bounds_prev)):
            snapshot[f"atr{suffix}"] = bar.atr
            if pair is not None:
                lower, upper = pair
                record_price(snapshot, f"overlap_lower{suffix}", lower)
                record_price(snapshot, f"overlap_upper{suffix}", upper)
        for index, price in enumerate(conversion.pivot.neighbors, start=1):
            record_price(snapshot, f"swing_neighbor_{index}", price)

        # [E5] [P1]
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
