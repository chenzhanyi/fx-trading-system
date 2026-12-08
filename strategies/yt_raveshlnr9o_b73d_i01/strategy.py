"""唐奇安通道突破與中軌移動止損。"""

from math import isfinite

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import donchian


DEFAULTS = {
    "channel_period": 20,
    "swing_side_bars": 2,
    "atr_period": 14,
    "atr_multiplier": 1,
    "size_factor": 1,
}
RANGES = {
    "channel_period": (20, 20),
    "swing_side_bars": (2, 2),
    "atr_period": (14, 14),
    "atr_multiplier": (1, 1),
    "size_factor": (1, 1),
}

UNAVAILABLE_CHANNEL = (np.nan, np.nan, np.nan)


def channel_at(upper, lower, index):
    # [D1] 保留軌道原值，以算術平均得到中軌。
    if len(upper) >= -index and isfinite(upper[index]) and isfinite(lower[index]):
        top, bottom = float(upper[index]), float(lower[index])
        return top, bottom, (top + bottom) / 2
    return UNAVAILABLE_CHANNEL  # [D3]


def price_pair(round_price, value):
    if not isfinite(value):
        return None, None
    value = float(value)
    return value, round_price(value)


def record_price(snapshot, name, pair):
    snapshot[name], snapshot[f"{name}_r"] = pair


def latest_confirmation(prices, close_times, side, round_price, is_high):
    # [D4] 每個窗口的末根收盤時才能確認它的中心。
    width = 2 * side + 1
    rounded = np.array([price_pair(round_price, value)[1] for value in prices], dtype=float)
    windows = sliding_window_view(rounded, width)
    centers = windows[:, side:side + 1]
    if is_high:
        comparisons = centers > windows
    else:
        comparisons = centers < windows
    comparisons[:, side] = True
    matches = np.flatnonzero(comparisons.all(axis=1))
    if not len(matches):
        return None
    start = matches[-1]
    return close_times[start + side], prices[start:start + width].copy(), windows[start].copy()


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (minimum, maximum) in RANGES.items():
            value = values[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not minimum <= value <= maximum):
                raise ValueError(f"{name} 固定為 {minimum}，收到 {value!r}")

        self.channel_period = int(values["channel_period"])
        self.swing_side = int(values["swing_side_bars"])
        self.atr_period = int(values["atr_period"])
        self.atr_multiplier = values["atr_multiplier"]
        self.size_factor = values["size_factor"]
        self.last_close_time = None
        self.entry_channel = UNAVAILABLE_CHANNEL
        self.previous_position = None
        self.swing_high = None
        self.swing_low = None
        self.atr_previous_close = None
        self.atr_run_start = None
        self.atr_seed_end = None
        self.atr_seed_count = 0
        self.atr_seed_sum = 0.0
        self.atr_value = np.nan

    def advance_atr(self, high, low, close, close_time):
        # [D5] 逐根保留 Wilder 狀態。非有限 HLC 重置，重啟首根的 TR 用高低差。
        if not (isfinite(high) and isfinite(low) and isfinite(close)):
            self.atr_previous_close = None
            self.atr_run_start = None
            self.atr_seed_end = None
            self.atr_seed_count = 0
            self.atr_seed_sum = 0.0
            self.atr_value = np.nan
            return np.nan

        tr = high - low
        if self.atr_previous_close is None:
            self.atr_run_start = close_time
        else:
            tr = max(tr, abs(high - self.atr_previous_close), abs(low - self.atr_previous_close))
        self.atr_previous_close = close
        if self.atr_seed_count < self.atr_period:
            self.atr_seed_count += 1
            self.atr_seed_sum += tr
            if self.atr_seed_count == self.atr_period:
                self.atr_value = self.atr_seed_sum / self.atr_period
                self.atr_seed_end = close_time
        else:
            self.atr_value = (self.atr_value * (self.atr_period - 1) + tr) / self.atr_period
        return tr

    def on_bar(self, ctx):
        # [D2] 僅在 EURUSD 的 D1 收盤判定。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "D1":
            return None
        need = max(self.channel_period + 1, self.atr_period + 1)
        bars = ctx.bars("D1", need)
        if not len(bars):
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if times[-1] != ctx.now.to_datetime64():
            return None

        first_decision = self.last_close_time is None
        start = 0 if first_decision else times.searchsorted(self.last_close_time, side="right")
        if start == len(times):
            return None
        previous_bar_seen = len(times) > 1 and self.last_close_time == times[-2]
        prior_entry = self.entry_channel if previous_bar_seen else UNAVAILABLE_CHANNEL
        prior_position = self.previous_position if previous_bar_seen else None

        bid_high, ask_high, bid_low, ask_low, bid_close, ask_close = (
            bars[column].to_numpy(dtype=float, na_value=np.nan)
            for column in ("bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close")
        )
        high = (bid_high + ask_high) / 2  # [D2]
        low = (bid_low + ask_low) / 2
        close = (bid_close + ask_close) / 2

        # [D5] 啟動窗口截至首次判定的收盤根。其後只納入新收盤的 D1。
        atr_start = max(0, len(times) - self.atr_period) if first_decision else start
        for index in range(atr_start, len(times)):
            atr_prev = self.atr_value
            atr_tr = self.advance_atr(high[index], low[index], close[index], times[index])

        round_price = ctx.round_price
        side = self.swing_side
        first_window = max(0, start - 2 * side)
        if len(times) - first_window >= 2 * side + 1:  # [D4] 只確認右側新收盤的候選。
            swing_high = latest_confirmation(high[first_window:], times[first_window:], side, round_price, True)
            swing_low = latest_confirmation(low[first_window:], times[first_window:], side, round_price, False)
            if swing_high is not None:
                self.swing_high = swing_high
            if swing_low is not None:
                self.swing_low = swing_low

        upper, lower = donchian(np.where(np.isfinite(high), high, np.nan),
                                np.where(np.isfinite(low), low, np.nan), self.channel_period)  # [D1] [D3]
        self.entry_channel = channel_at(upper, lower, -2)  # [D3] 排除當前根。
        position = ctx.position
        self.previous_position = position
        self.last_close_time = times[-1]
        if position is not None:  # [S3] [E4]
            if position.entry_time >= ctx.now:  # [S4]
                return None
            side_close = bid_close if position.direction == "long" else ask_close  # [X2]
            mid = channel_at(upper, lower, -1)[-1]  # [D3] 包含當前根。
            return self.manage_position(round_price, position, prior_position, side_close,
                                        mid, self.entry_channel[-1])

        if ctx.order is not None or len(times) <= self.channel_period:  # [E4] [D3]
            return None
        earliest_center = times[-(self.channel_period + 1) + side]  # [D4] 左側也須落在入場窗口內。
        return self.enter(round_price, close, prior_entry, earliest_center, atr_prev, atr_tr)

    def enter(self, round_price, close, prior_entry, earliest_center, atr_prev, atr_tr):
        upper, lower, mid = self.entry_channel
        if not (isfinite(close[-1]) and isfinite(mid)):  # [E3] [D3]
            return None
        close_pair = price_pair(round_price, close[-1])  # [E3]
        upper_pair = price_pair(round_price, upper)
        lower_pair = price_pair(round_price, lower)
        mid_pair = price_pair(round_price, mid)
        close_r = close_pair[1]
        # [F1] 做多須同時高於中軌。
        # [F2] 做空須同時低於中軌。
        if close_r > upper_pair[1] and close_r > mid_pair[1]:  # [E1]
            direction, swing = "long", self.swing_low
            swing_name, stop_sign = "swing_low", -1  # [S2]
        elif close_r < lower_pair[1] and close_r < mid_pair[1]:  # [E2]
            direction, swing = "short", self.swing_high
            swing_name, stop_sign = "swing_high", 1  # [S1]
        else:
            return None

        if swing is None or swing[0] < earliest_center or not isfinite(self.atr_value):  # [D4] [D5] [E4]
            return None
        _, raw_swing, rounded_swing = swing
        side = self.swing_side
        stop = float(raw_swing[side] + stop_sign * self.atr_multiplier * self.atr_value)  # [S1] [S2]
        if not isfinite(stop):  # [E4]
            return None

        snapshot = {
            "atr": float(self.atr_value),
            "atr_prev": float(atr_prev) if isfinite(atr_prev) else None,
            "atr_tr": float(atr_tr),
            "atr_method": "wilder",
            "atr_seed": "mean_tr_first_high_minus_low_restart_on_nonfinite_hlc",
            "atr_seed_start_time": np.datetime_as_string(self.atr_run_start, timezone="UTC"),
            "atr_seed_end_time": np.datetime_as_string(self.atr_seed_end, timezone="UTC"),
            "atr_seed_value": float(self.atr_seed_sum / self.atr_period),
            "initial_stop": stop,
        }
        record_price(snapshot, "close", close_pair)
        record_price(snapshot, "close_prev", price_pair(round_price, close[-2]))
        for name, pair, previous in zip(("upper", "lower", "mid"), (upper_pair, lower_pair, mid_pair), prior_entry):
            record_price(snapshot, name, pair)
            record_price(snapshot, f"{name}_prev", price_pair(round_price, previous))

        record_price(snapshot, swing_name, (float(raw_swing[side]), float(rounded_swing[side])))
        record_price(snapshot, f"{swing_name}_prev", (float(raw_swing[side - 1]), float(rounded_swing[side - 1])))
        for offset, (raw, rounded) in enumerate(zip(raw_swing, rounded_swing), start=-side):
            if offset < -1:
                record_price(snapshot, f"{swing_name}_left_{-offset}", (float(raw), float(rounded)))
            elif offset > 0:
                record_price(snapshot, f"{swing_name}_right_{offset}", (float(raw), float(rounded)))
        # [P1] 以 size_factor 指定平台基礎倉位的比例。
        # [X1] 開倉沿用指令預設的空止盈價。
        return Open(direction, stop=stop, size_factor=self.size_factor, indicators=snapshot)  # [E4]

    def manage_position(self, round_price, position, prior_position, side_close, mid, mid_prev):
        # [S4] 使用引擎中已生效的止損，只允許候選中軌收緊。
        if not (isfinite(mid) and isfinite(side_close[-1])):
            return None
        mid_pair = price_pair(round_price, mid)
        stop_pair = price_pair(round_price, position.stop)
        mid_r, stop_r = mid_pair[1], stop_pair[1]
        is_long = position.direction == "long"
        tightens_stop = mid_r > stop_r if is_long else mid_r < stop_r
        if not tightens_stop:
            return None

        # [X2] 觸及已生效的止損由引擎處理。新候選在收盤已觸價時全數市價平倉。
        close_pair = price_pair(round_price, side_close[-1])
        close_r = close_pair[1]
        candidate_touched = close_r <= mid_r if is_long else close_r >= mid_r
        if candidate_touched:
            prev_stop = np.nan
            if prior_position is not None and prior_position.entry_time == position.entry_time:
                prev_stop = prior_position.stop
            snapshot = {}
            record_price(snapshot, "mid", mid_pair)
            record_price(snapshot, "mid_prev", price_pair(round_price, mid_prev))
            record_price(snapshot, "stop", stop_pair)
            record_price(snapshot, "stop_prev", price_pair(round_price, prev_stop))
            record_price(snapshot, "close", close_pair)
            record_price(snapshot, "close_prev", price_pair(round_price, side_close[-2]))
            return Close("收盤觸及候選中軌止損", indicators=snapshot)  # [X2]
        return Modify(stop=mid)  # [S4]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
