"""唐奇安通道折價回調突破。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import donchian, ema


DEFAULTS = {
    "signal_minutes": 30,
    "ema_period": 200,
    "donchian_period": 20,
    "pullback_lookback": 20,
    "stop_buffer": 0.1,
    "reward_risk": 1.5,
}
RANGES = {'ema_period': (150, 250), 'donchian_period': (15, 30), 'pullback_lookback': (12, 30), 'stop_buffer': (0.1, 2.0), 'reward_risk': (1.2, 2.0)}

POINT_PRICE = float("0.01")  # [S3] XAUUSD 每點的美元報價變動


@dataclass(frozen=True)
class ChannelLevels:
    upper: float
    lower: float
    upper_r: float
    lower_r: float


def side_quotes(bars, side):
    return np.column_stack((
        bars[f"{side}_open"].to_numpy(dtype=float),
        bars[f"{side}_high"].to_numpy(dtype=float),
        bars[f"{side}_low"].to_numpy(dtype=float),
        bars[f"{side}_close"].to_numpy(dtype=float),
    ))


def combine_groups(bars, signal_interval, half_interval):
    # [D1] 時間數組使用 UTC，前後半組的開收盤時間須各自吻合。
    starts = bars["open_time"].to_numpy(dtype="datetime64[ns]")
    ends = bars["close_time"].to_numpy(dtype="datetime64[ns]")
    first_starts = starts[:-1]
    from_hour = first_starts - first_starts.astype("datetime64[h]")
    midpoints = first_starts + half_interval
    pairs = np.flatnonzero(
        (from_hour % signal_interval == np.timedelta64(0, "m"))
        & (ends[:-1] == midpoints)
        & (starts[1:] == midpoints)
        & (ends[1:] == first_starts + signal_interval)
    )
    quotes = np.stack((side_quotes(bars, "bid"), side_quotes(bars, "ask")), axis=1)
    first, second = quotes[pairs], quotes[pairs + 1]
    complete = (np.isfinite(first) & np.isfinite(second)).all(axis=(1, 2))

    # [D1] 買賣價分側合成，欄位依序是開、高、低、收。
    groups, second = first[complete], second[complete]
    groups[:, :, 1] = np.maximum(groups[:, :, 1], second[:, :, 1])
    groups[:, :, 2] = np.minimum(groups[:, :, 2], second[:, :, 2])
    groups[:, :, -1] = second[:, :, -1]
    return ends[pairs[complete] + 1], groups


class Strategy:
    title = "唐奇安通道折價回調突破"

    def __init__(self, **params):
        resolved = DEFAULTS.copy()
        integer_types = (int, np.integer)
        numeric_types = (int, float, np.integer, np.floating)
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")
            if name not in RANGES:
                default = DEFAULTS[name]
                fixed_types = bool if isinstance(default, bool) else numeric_types
                if not isinstance(value, fixed_types) or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            low, high = RANGES[name]
            integer_range = isinstance(low, int) and isinstance(high, int)
            allowed_types = integer_types if integer_range else numeric_types
            if isinstance(value, (bool, np.timedelta64)) or not isinstance(value, allowed_types):
                expected = "整數" if integer_range else "數值"
                raise ValueError(f"{name} 必須是{expected}")
            if not low <= value <= high:
                raise ValueError(f"{name} 必須介於 {low} 和 {high} 之間")
            resolved[name] = int(value) if integer_range else float(value)

        self.signal_interval = np.timedelta64(resolved["signal_minutes"], "m")
        self.half_interval = np.timedelta64(resolved["signal_minutes"] // 2, "m")
        self.ema_period = resolved["ema_period"]
        self.donchian_period = resolved["donchian_period"]
        self.pullback_lookback = resolved["pullback_lookback"]
        self.stop_buffer = resolved["stop_buffer"]
        self.reward_risk = resolved["reward_risk"]
        self.alpha = 2 / (self.ema_period + 1)
        self.history_started = False
        self.last_group_end = None
        self.groups_seen = 0
        self.close_value = None
        self.close_prev = None
        self.ema_value = None
        self.ema_prev = None
        self.ema_warmup = []
        self.high_window = np.full(self.donchian_period, np.nan)
        self.low_window = np.full(self.donchian_period, np.nan)
        self.channels = []
        self.last_lower_down = None
        self.last_upper_up = None

    def advance(self, ctx, high, low, close):
        self.groups_seen += 1
        self.close_prev, self.close_value = self.close_value, close

        # [D3] 用指標庫的 SMA 種子，之後每根只推進一次 EMA。
        self.ema_prev = self.ema_value
        if self.ema_value is None:
            self.ema_warmup.append(close)
            if len(self.ema_warmup) == self.ema_period:
                values = np.asarray(self.ema_warmup, dtype=float)
                self.ema_value = float(ema(values, self.ema_period)[-1])
                self.ema_warmup.clear()
        else:
            self.ema_value = self.alpha * close + (1 - self.alpha) * self.ema_value

        # [D4] [D5] 環形窗口含當前根，只計算本根的新軌值。
        slot = (self.groups_seen - 1) % self.donchian_period
        self.high_window[slot] = high
        self.low_window[slot] = low
        if self.groups_seen < self.donchian_period:
            return False, False
        highs, lows = donchian(self.high_window, self.low_window, self.donchian_period)
        upper, lower = float(highs[-1]), float(lows[-1])
        levels = ChannelLevels(upper, lower, ctx.round_price(upper), ctx.round_price(lower))  # [D2] [D5]

        # [E3] 先檢查既有回調，再記錄當前的移動，供後續合成根使用。
        long_pullback = (self.last_lower_down is not None
                         and self.groups_seen - self.last_lower_down <= self.pullback_lookback)
        short_pullback = (self.last_upper_up is not None
                          and self.groups_seen - self.last_upper_up <= self.pullback_lookback)
        if self.channels:
            previous = self.channels[-1]
            if levels.lower_r < previous.lower_r:  # [D5] [E3]
                self.last_lower_down = self.groups_seen
            if levels.upper_r > previous.upper_r:  # [D5] [E3]
                self.last_upper_up = self.groups_seen
        self.channels.append(levels)
        if len(self.channels) > self.pullback_lookback + 2:
            self.channels.pop(0)
        return long_pullback, short_pullback

    def snapshot(self, ctx, close_r, ema_r):
        snapshot = {
            "close": self.close_value,
            "close_r": close_r,
            "close_prev": self.close_prev,
            "close_prev_r": ctx.round_price(self.close_prev),
            "ema": self.ema_value,
            "ema_r": ema_r,
            "ema_prev": self.ema_prev,
            "ema_prev_r": None if self.ema_prev is None else ctx.round_price(self.ema_prev),
            "ema_seed": "sma",
        }
        for age, levels in enumerate(reversed(self.channels)):
            suffix = ""
            if age == 1:
                suffix = "_prev"
            elif age > 1:
                suffix = f"_prev_{age}"
            snapshot[f"upper{suffix}"] = levels.upper
            snapshot[f"upper{suffix}_r"] = levels.upper_r
            snapshot[f"lower{suffix}"] = levels.lower
            snapshot[f"lower{suffix}_r"] = levels.lower_r
        return snapshot

    def on_bar(self, ctx):
        # [D1] 只在 M15 判定週期的 UTC 組末更新合成序列。
        if ctx.timeframe != "M15":
            return None
        now = ctx.now.to_datetime64()
        from_hour = now - now.astype("datetime64[h]")
        if from_hour % self.signal_interval != np.timedelta64(0, "m"):
            return None
        if self.last_group_end is not None and now <= self.last_group_end:
            return None

        first_check = not self.history_started
        needed = 2
        if first_check:  # [D1] 首次組末讀取所需數據表指定的歷史長度。
            needed = 2 * max(self.ema_period, self.donchian_period + self.pullback_lookback + 1)
        bars = ctx.bars("M15", needed)
        ends, groups = combine_groups(bars, self.signal_interval, self.half_interval)
        self.history_started = True
        has_current = len(ends) > 0 and ends[-1] == now
        if not first_check and not has_current:  # [D1]
            return None

        bid, ask = groups[:, 0], groups[:, 1]
        mid_values = (bid[:, 1:] + ask[:, 1:]) / 2  # [D2] 合成後取中間價高、低、收。
        long_pullback, short_pullback = False, False
        for end, (high, low, close) in zip(ends, mid_values):
            long_pullback, short_pullback = self.advance(ctx, float(high), float(low), float(close))
            self.last_group_end = end

        if not has_current or self.ema_value is None or len(self.channels) < self.pullback_lookback + 2:  # [E5]
            return None
        if ctx.position is not None:  # [E5]
            # [X3] 持倉沿用初始止損與止盈。
            return None

        earlier, previous, current = self.channels[-(2 + 1):]
        upper_up = current.upper_r > previous.upper_r  # [D5]
        lower_down = current.lower_r < previous.lower_r  # [D5]
        if ((upper_up and current.lower_r > previous.lower_r)
                or (lower_down and current.upper_r < previous.upper_r)):  # [F3]
            return None

        long_trigger = upper_up and previous.upper_r == earlier.upper_r  # [E4]
        short_trigger = lower_down and previous.lower_r == earlier.lower_r  # [E4]
        close_r = ctx.round_price(self.close_value)  # [D2]
        ema_r = ctx.round_price(self.ema_value)  # [D2]
        long_allowed = close_r > ema_r  # [F1]
        short_allowed = close_r < ema_r  # [F2]
        long_signal = long_pullback and long_trigger and long_allowed  # [E1]
        short_signal = short_pullback and short_trigger and short_allowed  # [E2]
        if not (long_signal or short_signal):  # [E5]
            return None

        buffer_price = self.stop_buffer * POINT_PRICE  # [S3]
        if long_signal:
            direction = "long"
            stop = current.lower - buffer_price  # [S3]
            stop_r = ctx.round_price(stop)  # [D2]
            if not stop_r < current.lower_r:  # [S1]
                return None
            reference = float(ask[-1, -1])  # [X2]
            stop_distance = reference - stop  # [X2]
            target = reference + self.reward_risk * stop_distance  # [X1] [X2]
        else:
            direction = "short"
            stop = current.upper + buffer_price  # [S3]
            stop_r = ctx.round_price(stop)  # [D2]
            if not stop_r > current.upper_r:  # [S2]
                return None
            reference = float(bid[-1, -1])  # [X2]
            stop_distance = stop - reference  # [X2]
            target = reference - self.reward_risk * stop_distance  # [X1] [X2]

        snapshot = self.snapshot(ctx, close_r, ema_r)
        snapshot.update(reference_price=reference, stop=stop, stop_r=stop_r,
                        stop_distance=stop_distance, target=target)
        return Open(direction, stop=stop, target=target, indicators=snapshot,  # [E5] [D2]
                    size_factor=1)  # [P1]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
