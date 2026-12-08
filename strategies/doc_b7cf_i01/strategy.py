"""H4 通道突破與 ATR 追蹤止損。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Modify, Open
from fx.indicators import donchian, ema, true_range


DEFAULTS = {
    "ema_period": 100,
    "breakout_period": 20,
    "atr_period": 14,
    "body_atr_multiple": 1.0,
    "stop_atr_multiple": 2.0,
    "size_factor": 1.0,
}

RANGES = {'ema_period': (80, 120), 'breakout_period': (15, 25), 'atr_period': (10, 18), 'body_atr_multiple': (0.8, 1.2), 'stop_atr_multiple': (1.5, 2.5), 'size_factor': (0.75, 1.0)}


def mid_values(bars, bid_column, ask_column):
    # [D1] 各欄分別按買賣價計算中間價。
    return (bars[bid_column].to_numpy() + bars[ask_column].to_numpy()) / 2


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            bounds = RANGES.get(name)
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值，收到 {value!r}")
            else:
                integer_only = (
                    isinstance(default, int)
                    if bounds is None
                    else all(isinstance(bound, int) for bound in bounds)
                )
                valid_types = (int, np.integer)
                if not integer_only:
                    valid_types += (float, np.floating)
                if isinstance(value, (bool, np.bool_)) or not isinstance(value, valid_types):
                    expected = "整數" if integer_only else "數值"
                    raise ValueError(f"{name} 必須為{expected}，收到 {value!r}")

            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            else:
                lower, upper = bounds
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 必須介於 {lower} 和 {upper}，收到 {value!r}")

        self.ema_period = int(values["ema_period"])
        self.breakout_period = int(values["breakout_period"])
        self.atr_period = int(values["atr_period"])
        self.body_atr_multiple = float(values["body_atr_multiple"])
        self.stop_atr_multiple = float(values["stop_atr_multiple"])
        self.size_factor = float(values["size_factor"])
        self.ema_alpha = 2 / (self.ema_period + 1)  # [D2]
        self.initial_bars = max(self.ema_period, self.breakout_period + 1, self.atr_period + 1)  # [F3]
        self.last_close_time = None
        self.last_close_px = None
        self.last_open_px = None
        self.last_ema = None
        self.last_atr = None
        self.high_window = None
        self.low_window = None
        self.signal_close_px = None
        self.signal_atr = None
        self.extreme_close = None

    def next_atr(self, previous_atr, tr):
        # [D3] Wilder 遞推使用未取整值。
        return (previous_atr * (self.atr_period - 1) + tr) / self.atr_period

    def initial_atr(self, highs, lows, closes):
        # [D3] 首根只提供下一根所需的前收盤價。
        ranges = true_range(highs, lows, closes)[1:]
        atr_now = float(ranges[:self.atr_period].mean())
        atr_prev = None
        for tr in ranges[self.atr_period:]:
            atr_prev = atr_now
            atr_now = self.next_atr(atr_now, float(tr))
        return atr_prev, atr_now

    def manage_position(self, ctx, position, close_time, close_px):
        # [D4] 每筆從入場信號收盤價開始，只納入成交後收盤的 H4。
        if self.extreme_close is None:
            self.extreme_close = self.signal_close_px
        if close_time <= position.entry_time:
            return None
        distance = self.stop_atr_multiple * self.signal_atr
        # [S4] 只在候選價的取整值嚴格改善時，提交候選價的原值。
        stop_r = ctx.round_price(position.stop)
        if position.direction == "long":
            self.extreme_close = max(self.extreme_close, close_px)  # [D4]
            candidate = self.extreme_close - distance  # [S3]
            if ctx.round_price(candidate) > stop_r:  # [S3] [S4]
                return Modify(stop=candidate)
        else:
            self.extreme_close = min(self.extreme_close, close_px)  # [D4]
            candidate = self.extreme_close + distance  # [S4]
            if ctx.round_price(candidate) < stop_r:  # [S4]
                return Modify(stop=candidate)
        return None

    def on_bar(self, ctx):
        if ctx.timeframe != "H4" or ctx.symbol != "XAUUSD":  # [D1]
            return None
        initializing = self.last_close_time is None
        needed = self.initial_bars if initializing else 1  # [F3]
        bars = ctx.bars(ctx.timeframe, needed)
        if len(bars) < needed:  # [F3]
            return None
        close_time = bars["close_time"].array[-1]
        if close_time != ctx.now or close_time == self.last_close_time:  # [D1] [F3]
            return None

        highs = mid_values(bars, "bid_high", "ask_high")  # [D1]
        lows = mid_values(bars, "bid_low", "ask_low")
        closes = mid_values(bars, "bid_close", "ask_close")
        opens = mid_values(bars, "bid_open", "ask_open")
        close_px = float(closes[-1])
        open_px = float(opens[-1])
        if initializing:
            ema_values = ema(closes, self.ema_period)  # [D2] [F3]
            ema_now = float(ema_values[-1])
            # 首個 EMA 恰在信號根初始化時，前一根尚無 EMA。
            ema_prev = float(ema_values[-2]) if needed > self.ema_period else None
            atr_prev, atr_now = self.initial_atr(highs, lows, closes)  # [D3] [F3]
            close_prev, open_prev = float(closes[-2]), float(opens[-2])
            # [E1] [E2] 當前與前一根的突破前窗均排除相應信號根。
            prior_start = -(self.breakout_period + 2)
            prior_highs, prior_lows = highs[prior_start:-1], lows[prior_start:-1]
            window_start = -(self.breakout_period + 1)
            self.high_window = highs[window_start:].copy()
            self.low_window = lows[window_start:].copy()
        else:
            close_prev, open_prev = self.last_close_px, self.last_open_px
            ema_prev, atr_prev = self.last_ema, self.last_atr
            ema_now = ema_prev + self.ema_alpha * (close_px - ema_prev)  # [D2] [F3]
            high_px, low_px = float(highs[-1]), float(lows[-1])
            tr = max(high_px - low_px, abs(high_px - close_prev), abs(low_px - close_prev))  # [D3]
            atr_now = self.next_atr(atr_prev, tr)  # [D3] [F3]
            prior_highs, prior_lows = self.high_window, self.low_window  # [E1] [E2]
            self.high_window = np.append(prior_highs[1:], high_px)
            self.low_window = np.append(prior_lows[1:], low_px)

        self.last_close_time = close_time  # [F3]
        self.last_close_px, self.last_open_px = close_px, open_px
        self.last_ema, self.last_atr = ema_now, atr_now

        position = ctx.position
        if position is not None:  # [E3] [S4] [X1]
            return self.manage_position(ctx, position, close_time, close_px)
        self.signal_close_px = None  # [D4]
        self.signal_atr = None
        self.extreme_close = None

        round_price = ctx.round_price  # [D1]
        body = abs(close_px - open_px)  # [F2]
        threshold = self.body_atr_multiple * atr_now
        body_r, threshold_r = round_price(body), round_price(threshold)
        if not body_r > threshold_r:  # [F2]
            return None

        close_r, ema_r = round_price(close_px), round_price(ema_now)
        if close_r > ema_r:  # [F1]
            direction = "long"
        elif close_r < ema_r:  # [F1]
            direction = "short"
        else:
            return None

        upper, lower = donchian(prior_highs, prior_lows, self.breakout_period)  # [E1] [E2]
        distance = self.stop_atr_multiple * atr_now
        if direction == "long":
            channel = upper
            level_r = round_price(float(channel[-1]))
            if not close_r > level_r:  # [E1]
                return None
            stop = close_px - distance  # [S1]
        else:
            channel = lower
            level_r = round_price(float(channel[-1]))
            if not close_r < level_r:  # [E2]
                return None
            stop = close_px + distance  # [S2]

        level_prev = float(channel[-2]) if len(channel) > self.breakout_period else None
        threshold_prev = self.body_atr_multiple * atr_prev if atr_prev is not None else None
        indicators = {
            "ema_seed": "first_window_sma",
            "atr_seed": "first_window_tr_sma_excluding_first_bar",
            "atr_method": "wilder",
            "open_px": open_px,
            "open_px_prev": open_prev,
        }
        for name, (raw, rounded, previous) in {
            "close": (close_px, close_r, close_prev),
            "ema": (ema_now, ema_r, ema_prev),
            "breakout_level": (float(channel[-1]), level_r, level_prev),
            "body": (body, body_r, abs(close_prev - open_prev)),
            "body_atr_threshold": (threshold, threshold_r, threshold_prev),
            "atr": (atr_now, round_price(atr_now), atr_prev),
        }.items():
            indicators[name] = raw
            indicators[f"{name}_r"] = rounded
            indicators[f"{name}_prev"] = previous
            indicators[f"{name}_prev_r"] = round_price(previous) if previous is not None else None

        self.signal_close_px = close_px  # [D4]
        self.signal_atr = atr_now
        # [E3] [X1] [P1]
        return Open(direction, stop=stop, target=None, indicators=indicators, size_factor=self.size_factor)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
