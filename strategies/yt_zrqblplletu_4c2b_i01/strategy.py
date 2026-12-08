"""H4 RSI 預警後的安德魯分叉線反轉。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import rma, true_range


DEFAULTS = {
    "rsi_period": 14,
    "rsi_upper": 70,
    "rsi_lower": 30,
    "rsi_scale": 100,
    "swing_span": 10,
    "atr_period": 14,
    "atr_mult": 1.0,
}
RANGES = {'rsi_period': (10, 20), 'rsi_upper': (65, 75), 'rsi_lower': (25, 35), 'swing_span': (8, 15), 'atr_period': (10, 20), 'atr_mult': (0.75, 1.5)}


@dataclass(frozen=True)
class Bar:
    open_px: float
    high: float
    low: float
    close: float
    open_px_r: float
    high_r: float
    low_r: float
    close_r: float
    rsi: float
    rsi_r: float
    atr: float


@dataclass(frozen=True)
class Swing:
    index: int
    kind: str
    price: float
    price_r: float


@dataclass(frozen=True)
class Pitchfork:
    p0: Swing
    p1: Swing
    p2: Swing
    slope: float
    direction: str

    # [D4] [D6]
    def middle_at(self, index):
        return self.p0.price + self.slope * (index - self.p0.index)

    # [X1] [X2]
    def rail_at(self, index):
        return self.middle_at(index) + self.p2.price - self.middle_at(self.p2.index)


@dataclass(frozen=True)
class Warning:
    fork: Pitchfork
    index: int
    bar: Bar
    previous: Bar
    middle: float
    middle_r: float


# [D3] [S1] 以庫函數取得 SMA 種子，之後按指定的 Wilder 公式遞推。
def advance_wilder(previous, samples, value, period):
    if not math.isfinite(value):
        samples.clear()
        return math.nan
    if math.isfinite(previous):
        return (previous * (period - 1) + value) / period
    samples.append(value)
    if len(samples) == period:
        result = float(rma(np.asarray(samples), period)[-1])
        samples.clear()
        return result
    return math.nan


# [D2]
def round_value(round_price, value):
    return round_price(value) if math.isfinite(value) else math.nan


def record_value(snapshot, name, value, rounded):
    snapshot[name] = value if math.isfinite(value) else None
    snapshot[f"{name}_r"] = rounded if math.isfinite(rounded) else None


def record_bar(snapshot, bar, suffix=""):
    for name, value, rounded in (
        ("open_px", bar.open_px, bar.open_px_r),
        ("high", bar.high, bar.high_r),
        ("low", bar.low, bar.low_r),
        ("close", bar.close, bar.close_r),
        ("rsi", bar.rsi, bar.rsi_r),
    ):
        record_value(snapshot, name + suffix, value, rounded)
    snapshot[f"atr{suffix}"] = bar.atr if math.isfinite(bar.atr) else None


def decision_snapshot(index, fork, bar, previous):
    snapshot = {
        "bar_index": index,
        "slope": fork.slope,
        "rsi_seed": "sma_of_price_changes",
        "atr_seed": "sma_of_true_ranges",
        "atr_first_tr": "high_minus_low",
    }
    for axis, name, point in (("t0", "p0", fork.p0), ("t1", "p1", fork.p1), ("t2", "p2", fork.p2)):
        snapshot[axis] = point.index
        record_value(snapshot, name, point.price, point.price_r)
    record_bar(snapshot, bar)
    record_bar(snapshot, previous, "_prev")
    return snapshot


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            expected_type = (int, float) if name == "atr_mult" else int
            if isinstance(value, bool) or not isinstance(value, expected_type):
                raise ValueError(f"{name} 的參數型別不符")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 須介於 {lower} 和 {upper} 之間（含端點）")
            elif value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        self.rsi_period = values["rsi_period"]
        self.rsi_upper = values["rsi_upper"]
        self.rsi_lower = values["rsi_lower"]
        self.rsi_scale = values["rsi_scale"]
        self.swing_span = values["swing_span"]
        self.atr_period = values["atr_period"]
        self.atr_mult = values["atr_mult"]
        self.swing_window = 2 * self.swing_span + 1
        self.lookback = max(self.swing_window, self.rsi_period + 2, self.atr_period)

        self.last_open_time = None
        self.bar_index = -1
        self.previous_bar = None
        self.gain_samples = []
        self.loss_samples = []
        self.tr_samples = []
        self.average_gain = math.nan
        self.average_loss = math.nan
        self.atr = math.nan
        self.swing_highs = np.full(self.swing_window, np.nan)
        self.swing_lows = np.full(self.swing_window, np.nan)
        self.raw_swing_highs = np.full(self.swing_window, np.nan)
        self.raw_swing_lows = np.full(self.swing_window, np.nan)
        self.swings = []
        self.waiting = None
        self.active_fork = None
        self.entry_signal_index = None

    def advance_bar(self, round_price, previous, open_px, high, low, close, tr):
        # [D3]
        change = close - previous.close if previous is not None else math.nan
        gain, loss = (max(change, 0), max(-change, 0)) if math.isfinite(change) else (math.nan, math.nan)
        self.average_gain = advance_wilder(self.average_gain, self.gain_samples, gain, self.rsi_period)
        self.average_loss = advance_wilder(self.average_loss, self.loss_samples, loss, self.rsi_period)
        total = self.average_gain + self.average_loss
        rsi = math.nan
        if math.isfinite(total):
            if total == 0:
                rsi = self.rsi_scale / 2
            elif self.average_loss == 0:
                rsi = float(self.rsi_scale)
            else:
                rsi = self.rsi_scale * self.average_gain / total

        # [S1]
        self.atr = advance_wilder(self.atr, self.tr_samples, tr, self.atr_period)
        # [D2]
        return Bar(
            open_px, high, low, close,
            round_value(round_price, open_px), round_value(round_price, high),
            round_value(round_price, low), round_value(round_price, close),
            rsi, round_value(round_price, rsi), self.atr,
        )

    def confirm_swing(self, bar):
        # [D5] 環形窗口每次只確認新收盤根所對應的一個候選。
        slot = self.bar_index % self.swing_window
        self.swing_highs[slot], self.swing_lows[slot] = bar.high_r, bar.low_r
        self.raw_swing_highs[slot], self.raw_swing_lows[slot] = bar.high, bar.low
        if self.bar_index + 1 < self.swing_window:
            return

        index = self.bar_index - self.swing_span
        slot = index % self.swing_window
        high_r, low_r = float(self.swing_highs[slot]), float(self.swing_lows[slot])
        neighbors = self.swing_window - 1
        is_high = np.count_nonzero(self.swing_highs < high_r) == neighbors
        is_low = np.count_nonzero(self.swing_lows > low_r) == neighbors
        if is_high == is_low:
            return
        if is_high:
            point = Swing(index, "high", float(self.raw_swing_highs[slot]), high_r)
        else:
            point = Swing(index, "low", float(self.raw_swing_lows[slot]), low_r)

        # [D6]
        if self.swings and point.kind == self.swings[-1].kind:
            last = self.swings[-1]
            if (is_high and point.price_r > last.price_r) or (is_low and point.price_r < last.price_r):
                self.swings[-1] = point
        else:
            if len(self.swings) == 2 + 1:
                del self.swings[0]
            self.swings.append(point)

    def qualifying_fork(self, direction):
        # [D4] [D6] [F1] 分型已交替，中央點的類別確定三點次序。
        if len(self.swings) <= 2:
            return None
        p0, p1, p2 = self.swings
        middle_price = (p1.price + p2.price) / 2
        middle_index = (p1.index + p2.index) / 2
        slope = (middle_price - p0.price) / (middle_index - p0.index)
        if direction == "short":
            if p1.kind == "high" and p1.price_r > p0.price_r and p1.price_r > p2.price_r and slope > 0:
                return Pitchfork(p0, p1, p2, slope, direction)
        elif p1.kind == "low" and p1.price_r < p0.price_r and p1.price_r < p2.price_r and slope < 0:
            return Pitchfork(p0, p1, p2, slope, direction)
        return None

    def register_warning(self, round_price, direction, bar, previous):
        # [E2] [E3] 新預警取代舊等待，當根只登記。
        self.waiting = None
        fork = self.qualifying_fork(direction)  # [F1]
        if fork is None:
            return
        middle = fork.middle_at(self.bar_index)
        middle_r = round_price(middle)
        if (direction == "short" and bar.close_r < middle_r) or (direction == "long" and bar.close_r > middle_r):
            self.waiting = Warning(fork, self.bar_index, bar, previous, middle, middle_r)

    def check_entry(self, round_price, bar, previous, upper_r, lower_r):
        # [E2] [E3] [F1]
        warning = self.waiting
        if warning is None or self.bar_index <= warning.index:
            return None
        if not all(math.isfinite(value) for value in (bar.open_px, bar.high, bar.low, bar.close)):
            self.waiting = None
            return None

        fork = warning.fork
        short = fork.direction == "short"
        middle = fork.middle_at(self.bar_index)
        middle_r = round_price(middle)
        if (short and bar.high_r < middle_r) or (not short and bar.low_r > middle_r):
            return None
        self.waiting = None  # [E2] 首次抵達中線價層即結束等待。

        middle_prev = fork.middle_at(self.bar_index - 1)
        middle_prev_r = round_price(middle_prev)
        if not bar.low_r <= middle_r <= bar.high_r:  # [E4] [E5]
            return None
        if short and not (  # [E5]
            previous.close_r < middle_prev_r and bar.close_r < bar.open_px_r and bar.close_r < middle_r
        ):
            return None
        if not short and not (  # [E4]
            previous.close_r > middle_prev_r and bar.close_r > bar.open_px_r and bar.close_r > middle_r
        ):
            return None

        # [S1] [E6] 用原值計算外側極值及止損緩衝。
        if not math.isfinite(bar.atr):
            return None
        buffer = bar.atr * self.atr_mult
        stop = max(bar.high, middle) + buffer if short else min(bar.low, middle) - buffer

        snapshot = decision_snapshot(self.bar_index, fork, bar, previous)
        record_value(snapshot, "middle", middle, middle_r)
        record_value(snapshot, "middle_prev", middle_prev, middle_prev_r)
        record_value(snapshot, "rsi_upper", self.rsi_upper, upper_r)
        record_value(snapshot, "rsi_lower", self.rsi_lower, lower_r)
        snapshot.update(warning_index=warning.index, stop=stop, atr_buffer=buffer)
        record_value(snapshot, "warning_middle", warning.middle, warning.middle_r)
        record_value(snapshot, "warning_close", warning.bar.close, warning.bar.close_r)
        record_value(snapshot, "warning_rsi", warning.bar.rsi, warning.bar.rsi_r)
        record_value(snapshot, "warning_rsi_prev", warning.previous.rsi, warning.previous.rsi_r)

        # [E6] [X2] 分叉線錨點隨指令記錄，並留在策略內供持倉出場使用。
        self.active_fork = fork
        self.entry_signal_index = self.bar_index
        return Open(fork.direction, stop=stop, size_factor=1, indicators=snapshot)  # [P1]

    def check_exit(self, round_price, position, bar, previous):
        # [X1] [X2]
        fork = self.active_fork
        if fork is None or self.bar_index <= self.entry_signal_index:
            return None
        rail = fork.rail_at(self.bar_index)
        rail_r = round_price(rail)
        touched = bar.low_r <= rail_r if position.direction == "short" else bar.high_r >= rail_r
        if not touched:
            return None

        snapshot = decision_snapshot(self.bar_index, fork, bar, previous)
        snapshot["entry_signal_index"] = self.entry_signal_index
        rail_prev = fork.rail_at(self.bar_index - 1)
        record_value(snapshot, "rail", rail, rail_r)
        record_value(snapshot, "rail_prev", rail_prev, round_price(rail_prev))
        return Close("觸及分叉線對側平行軌", indicators=snapshot)

    def on_bar(self, ctx):
        # [D1] [D3] 只用 EURUSD 已收盤 H4。初始窗口按時間推進指標和分型。
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":
            return None
        bars = ctx.bars("H4", self.lookback)
        if len(bars) == 0:
            return None
        times = bars["open_time"].to_numpy()
        start = 0 if self.last_open_time is None else times.searchsorted(self.last_open_time, side="right")
        if start == len(times):
            return None

        # [D2]
        opens, highs, lows, closes = (
            (bars[bid].to_numpy(dtype=float, na_value=np.nan)[start:]
             + bars[ask].to_numpy(dtype=float, na_value=np.nan)[start:]) / 2
            for bid, ask in (("bid_open", "ask_open"), ("bid_high", "ask_high"),
                             ("bid_low", "ask_low"), ("bid_close", "ask_close"))
        )
        # [S1] 僅在首根使用高低差。後續批次沿用已看到的前收盤。
        if self.previous_bar is None:
            ranges = true_range(highs, lows, closes)
        else:
            prior = self.previous_bar
            ranges = true_range(
                np.concatenate(((prior.high,), highs)),
                np.concatenate(((prior.low,), lows)),
                np.concatenate(((prior.close,), closes)),
            )[1:]

        round_price = ctx.round_price
        for open_px, high, low, close, tr in zip(opens, highs, lows, closes, ranges):
            self.bar_index += 1  # [D2]
            previous = self.previous_bar
            bar = self.advance_bar(round_price, previous, float(open_px), float(high), float(low), float(close), float(tr))
            self.confirm_swing(bar)  # [D5] [D6]
            self.previous_bar = bar
        self.last_open_time = times[-1]

        # [F2] [E2] 持倉時仍更新指標及分型，只判定出場。
        position = ctx.position
        if position is not None:
            self.waiting = None
            return self.check_exit(round_price, position, bar, previous)
        self.active_fork = None
        self.entry_signal_index = None

        # [E1] [E2] 新預警先於同根觸線判定。
        upper_r, lower_r = round_price(self.rsi_upper), round_price(self.rsi_lower)
        if previous is not None:
            if previous.rsi_r <= upper_r < bar.rsi_r:
                self.register_warning(round_price, "short", bar, previous)
                return None
            if previous.rsi_r >= lower_r > bar.rsi_r:
                self.register_warning(round_price, "long", bar, previous)
                return None
        return self.check_entry(round_price, bar, previous, upper_r, lower_r)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
