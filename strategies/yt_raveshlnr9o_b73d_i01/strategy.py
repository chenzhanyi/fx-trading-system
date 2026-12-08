"""唐奇安通道突破與中軌移動止損。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import donchian, true_range


DEFAULTS = {
    "channel_period": 20,
    "swing_side_bars": 2,
    "atr_period": 14,
    "atr_multiplier": 1.0,
    "size_factor": 1.0,
}
RANGES = {
    "channel_period": (15, 25),
    "swing_side_bars": (1, 3),
    "atr_period": (10, 20),
    "atr_multiplier": (0.5, 1.5),
    "size_factor": (0.5, 1.0),
}
PERIOD_PARAMS = ("channel_period", "swing_side_bars", "atr_period")
EMPTY_CHANNEL = (None, None, None)
EMPTY_PRICE = (None, None)


@dataclass(frozen=True)
class SwingWindow:
    left_time: object
    center_time: object
    center: tuple[float, float]
    left_limit: tuple[float, float]
    right_limit: tuple[float, float]


def channel_at(high, low, end, period):
    # [D3] 兩側都須有完整的有限價格窗口。
    start = end - period
    if start < 0:
        return EMPTY_CHANNEL
    window_high, window_low = high[start:end], low[start:end]
    if not (np.isfinite(window_high).all() and np.isfinite(window_low).all()):
        return EMPTY_CHANNEL
    # [D1]
    upper, lower = donchian(window_high, window_low, period)
    top, bottom = float(upper[-1]), float(lower[-1])
    return top, bottom, (top + bottom) / 2


def price_pair(round_price, value):
    if value is None or not isfinite(value):
        return EMPTY_PRICE
    raw = float(value)
    return raw, round_price(raw)


def record_price(snapshot, name, current, previous):
    snapshot[name], snapshot[f"{name}_r"] = current
    snapshot[f"{name}_prev"], snapshot[f"{name}_prev_r"] = previous


def swing_window(round_price, prices, times, side, extreme):
    # [D4] 取整保持大小順序，比較每側的極值即涵蓋該側所有根。
    if not np.isfinite(prices).all():
        return None
    center = price_pair(round_price, prices[side])
    left = price_pair(round_price, extreme(prices[:side]))
    right = price_pair(round_price, extreme(prices[side + 1:]))
    return SwingWindow(times[0], times[side], center, left, right)


def record_swing(snapshot, name, swing, previous):
    suffixes = ("", "_left_limit", "_right_limit")
    empty = (EMPTY_PRICE,) * len(suffixes)
    values = (swing.center, swing.left_limit, swing.right_limit) if swing is not None else empty
    prior = (previous.center, previous.left_limit, previous.right_limit) if previous is not None else empty
    for suffix, current, prev in zip(suffixes, values, prior):
        record_price(snapshot, f"{name}{suffix}", current, prev)
    snapshot[f"{name}_time"] = swing.center_time.isoformat() if swing is not None else None
    snapshot[f"{name}_time_prev"] = previous.center_time.isoformat() if previous is not None else None


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (isinstance(value, (bool, np.bool_, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or not lower <= value <= upper):
                raise ValueError(f"{name} 必須在 {lower}–{upper} 內，收到 {value!r}")
            if name in PERIOD_PARAMS:
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數，收到 {value!r}")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.channel_period = values["channel_period"]
        self.swing_side_bars = values["swing_side_bars"]
        self.atr_period = values["atr_period"]
        self.atr_multiplier = values["atr_multiplier"]
        self.size_factor = values["size_factor"]
        self.lookback = max(self.channel_period + 1, self.atr_period + 1)
        self.last_close_time = None
        self.atr_value = None
        self.latest_swing_high = None
        self.latest_swing_low = None
        self.entry_swings = (None, None)
        self.swing_candidates = (None, None)
        self.previous_swing_candidates = (None, None)
        self.entry_channel = EMPTY_CHANNEL
        self.management_channel = EMPTY_CHANNEL
        self.last_position_time = None
        self.last_position_stop = None

    def update_atr(self, high, low, close, valid, end):
        # [D5] 每段有限 OHLC 的首個可用窗口以首根 high-low 起算。
        index = end - 1
        if not valid[index]:
            self.atr_value = None
            return
        period = self.atr_period
        if self.atr_value is None:
            start = end - period
            if start >= 0 and valid[start:end].all():
                ranges = true_range(high[start:end], low[start:end], close[start:end])
                self.atr_value = float(ranges.mean())
            return

        # [D5] 初值建立後以當前 TR 逐根平滑。
        high_px, low_px, prev_close = high[index], low[index], close[index - 1]
        current_tr = max(high_px - low_px, abs(high_px - prev_close), abs(low_px - prev_close))
        self.atr_value = float((self.atr_value * (period - 1) + current_tr) / period)

    def update_swings(self, round_price, times, high, low, end):
        # [D4] 新收盤根確認一個中心。各方向只需保留最新的確認結果。
        side = self.swing_side_bars
        start = end - (2 * side + 1)
        if start < 0:
            return
        window_times = times[start:end]
        swing_high = swing_window(round_price, high[start:end], window_times, side, np.max)
        swing_low = swing_window(round_price, low[start:end], window_times, side, np.min)
        self.previous_swing_candidates = self.swing_candidates
        self.swing_candidates = (swing_high, swing_low)
        if swing_high is not None and swing_high.center[1] > max(
            swing_high.left_limit[1], swing_high.right_limit[1]
        ):
            self.latest_swing_high = swing_high
        if swing_low is not None and swing_low.center[1] < min(
            swing_low.left_limit[1], swing_low.right_limit[1]
        ):
            self.latest_swing_low = swing_low

    def swings_in_window(self, times, end):
        # [D4] 最新中心若連左側也已移出窗口，更舊的中心同樣不適用。
        start = end - (self.channel_period + 1)
        if start < 0:
            return None, None
        oldest_time = times[start]
        return tuple(
            swing if swing is not None and swing.left_time >= oldest_time else None
            for swing in (self.latest_swing_high, self.latest_swing_low)
        )

    def manage_position(self, ctx, position, exit_quotes, previous_stop):
        # [S3] [S4] 從成交後第一個 D1 收盤開始用中軌收緊止損。
        if position.entry_time >= ctx.now:
            return None
        round_price = ctx.round_price
        midpoint = price_pair(round_price, self.management_channel[2])
        exit_close = price_pair(round_price, exit_quotes[-1])
        if midpoint[0] is None or exit_close[0] is None:
            return None
        stop = price_pair(round_price, position.stop)
        # [X2] 已生效止損的盤中觸價由引擎處理。
        if position.direction == "long":
            improves = midpoint[1] > stop[1]                         # [S4]
            close_now = improves and exit_close[1] <= midpoint[1]     # [X2]
        else:
            improves = midpoint[1] < stop[1]                         # [S4]
            close_now = improves and exit_close[1] >= midpoint[1]     # [X2]
        if close_now:
            snapshot = {"channel_window": "includes_current_bar"}
            prior_mid = price_pair(round_price, self.entry_channel[2])
            prior_close = price_pair(round_price, exit_quotes[-2] if len(exit_quotes) > 1 else None)
            record_price(snapshot, "management_mid", midpoint, prior_mid)
            record_price(snapshot, "exit_close", exit_close, prior_close)
            record_price(snapshot, "stop", stop, price_pair(round_price, previous_stop))
            return Close("收盤觸及候選中軌止損", indicators=snapshot)  # [X2]
        if improves:
            return Modify(stop=midpoint[0])                          # [S4]
        return None

    def enter_position(self, ctx, close, previous_channel, previous_swings, previous_atr):
        # [E3] 收盤中間價和入場通道須可用，並以取整值判斷。
        round_price = ctx.round_price
        signal_close = price_pair(round_price, close[-1])
        if signal_close[0] is None or self.entry_channel[2] is None:
            return None
        upper, lower, midpoint = (price_pair(round_price, value) for value in self.entry_channel)
        close_r = signal_close[1]
        # [E1]
        if close_r > upper[1] and close_r > midpoint[1]:            # [F1]
            direction = "long"
            swing, prior_swing = self.entry_swings[1], previous_swings[1]
            stop_sign = -1                                          # [S2]
        # [E2]
        elif close_r < lower[1] and close_r < midpoint[1]:          # [F2]
            direction = "short"
            swing, prior_swing = self.entry_swings[0], previous_swings[0]
            stop_sign = 1                                           # [S1]
        else:
            return None

        # [E4] 初始止損使用擺動極值及 ATR 原值。
        if swing is None or self.atr_value is None:
            return None
        stop = swing.center[0] + stop_sign * self.atr_multiplier * self.atr_value  # [S1] [S2]
        if not isfinite(stop):
            return None
        snapshot = {
            "channel_window": "excludes_current_bar",
            "atr_method": "wilder",
            "atr_seed": "mean_tr_first_high_minus_low",
            "atr": self.atr_value,
            "atr_prev": previous_atr,
            "initial_stop": stop,
        }
        prior_close = price_pair(round_price, close[-2] if len(close) > 1 else None)
        record_price(snapshot, "close", signal_close, prior_close)
        for name, current, previous in zip(
            ("entry_upper", "entry_lower", "entry_mid"), (upper, lower, midpoint), previous_channel
        ):
            record_price(snapshot, name, current, price_pair(round_price, previous))
        record_swing(snapshot, "swing", swing, prior_swing)
        for name, candidate, previous in zip(
            ("swing_high_candidate", "swing_low_candidate"), self.swing_candidates, self.previous_swing_candidates
        ):
            record_swing(snapshot, name, candidate, previous)
        # [X1] 省略固定止盈。
        # [P1] 倉位比例乘在平台設定的基礎倉位上。
        return Open(direction, stop=stop, indicators=snapshot, size_factor=self.size_factor)  # [E4]

    def on_bar(self, ctx):
        # [D2] 只處理剛收盤的 D1。
        if ctx.timeframe != "D1":
            return None
        bars = ctx.bars(ctx.timeframe, self.lookback)
        if bars.empty:
            return None
        times = bars["close_time"].array
        size = len(times)
        last_time = times[-1]
        if last_time != ctx.now or (self.last_close_time is not None and last_time <= self.last_close_time):
            return None

        # [D2] 用相應欄位的買賣價計算中間價，保留兩側原始收盤價。
        high = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        low = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        close = (bid_close + ask_close) / 2
        valid = np.isfinite(high) & np.isfinite(low) & np.isfinite(close)

        if self.last_close_time is None:
            first_new = size - 1                                  # [D5] 首次只於當前根嘗試建初值。
            # [D4] 已提供的暖機根可確認擺動。
            for end in range(2 * self.swing_side_bars + 1, first_new + 1):
                self.update_swings(ctx.round_price, times, high, low, end)
            self.entry_swings = self.swings_in_window(times, first_new)
            # [D3] 暖機窗口提供前一根已可計算的通道值。
            self.entry_channel = channel_at(high, low, first_new - 1, self.channel_period)
            self.management_channel = channel_at(high, low, first_new, self.channel_period)
        else:
            first_new = times.searchsorted(self.last_close_time, side="right")

        for index in range(first_new, size):
            end = index + 1
            previous_atr = self.atr_value
            self.update_atr(high, low, close, valid, end)
            previous_swings = self.entry_swings
            self.update_swings(ctx.round_price, times, high, low, end)
            self.entry_swings = self.swings_in_window(times, end)
            # [D3] 前一根的管理通道是當前根的入場通道。
            previous_channel = self.entry_channel
            self.entry_channel = self.management_channel
            self.management_channel = channel_at(high, low, end, self.channel_period)
        self.last_close_time = last_time

        position = ctx.position
        if position is not None:                                   # [E4]
            previous_stop = None
            if self.last_position_time == position.entry_time:
                previous_stop = self.last_position_stop
            self.last_position_time = position.entry_time
            self.last_position_stop = position.stop
            exit_quotes = bid_close if position.direction == "long" else ask_close  # [X2]
            return self.manage_position(ctx, position, exit_quotes, previous_stop)
        self.last_position_time = None
        self.last_position_stop = None
        if ctx.order is not None:                                  # [E4]
            return None
        return self.enter_position(ctx, close, previous_channel, previous_swings, previous_atr)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
