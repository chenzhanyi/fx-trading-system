"""三均線斜率與影線限制剝頭皮策略。"""
from __future__ import annotations

from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import donchian, ema


DEFAULTS = {
    "fast_period": 40,
    "medium_period": 115,
    "slow_period": 170,
    "slope_bars": 3,
    "wick_limit": 0.2,
    "stop_bars": 6,
    "reward_ratio": 1.2,
    "size_factor": 1.0,
}
RANGES = {'fast_period': (40, 60), 'medium_period': (85, 115), 'slow_period': (130, 170), 'slope_bars': (3, 5), 'wick_limit': (0.1, 0.4), 'stop_bars': (4, 8), 'reward_ratio': (1.0, 1.5), 'size_factor': (0.5, 1.0)}

PRICE_PER_POINT = float("0.0001")  # 規則單基本信息中的 EURUSD 點值


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = DEFAULTS.copy()
        for name, value in params.items():
            if name in RANGES:
                lower, upper = RANGES[name]
                integer_range = isinstance(lower, int) and isinstance(upper, int)
                allowed_types = (int,) if integer_range else (int, float)
                if (isinstance(value, bool) or not isinstance(value, allowed_types)
                        or not lower <= value <= upper):
                    raise ValueError(f"{name} 須符合範圍 {lower}–{upper} 及其型別，收到 {value!r}")
                values[name] = value
            else:
                default = DEFAULTS[name]
                if (not isinstance(value, (int, float))
                        or isinstance(value, bool) != isinstance(default, bool)
                        or value != default):
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")

        # [D1]
        self.periods = (values["fast_period"], values["medium_period"], values["slow_period"])
        self.weights = tuple(2 / (period + 1) for period in self.periods)  # [D2]
        self.slope_bars = values["slope_bars"]  # [D3]
        self.stop_bars = values["stop_bars"]  # [S1] [S2]
        self.lookback = max(self.periods[-1] + self.slope_bars, self.stop_bars + 1)
        self.wick_limit_price = values["wick_limit"] * PRICE_PER_POINT  # [F1]
        self.reward_ratio = values["reward_ratio"]  # [X1]
        self.size_factor = values["size_factor"]  # [P1]

        self.last_close_time = None
        self.ema_seed_closes = []
        self.ema_history = []

    def advance_emas(self, mid_closes):
        # [D2] 初值使用指標庫的 SMA 種子，之後延續上一根的 EMA。
        unavailable = (None,) * len(self.periods)
        for mid_close in mid_closes:
            if not isfinite(mid_close):
                self.ema_seed_closes.clear()
                current = unavailable
            else:
                previous = self.ema_history[-1] if self.ema_history else unavailable
                if previous[-1] is None:
                    self.ema_seed_closes.append(mid_close)
                seed_count = len(self.ema_seed_closes)

                updated = []
                for prior, period, weight in zip(previous, self.periods, self.weights):
                    if prior is not None:
                        value = float(weight * mid_close + (1 - weight) * prior)
                    elif seed_count == period:
                        value = float(ema(np.asarray(self.ema_seed_closes), period)[-1])
                    else:
                        value = None
                    updated.append(value)
                current = tuple(updated)
                if seed_count == self.periods[-1]:
                    self.ema_seed_closes.clear()

            # [D3] 缺值也佔一根的位置，斜率回溯按已收盤 K 線根數。
            self.ema_history.append(current)
            if len(self.ema_history) > self.slope_bars + 1:
                del self.ema_history[0]

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M15":  # [D2]
            return None
        bars = ctx.bars("M15", self.lookback)  # [D2] [D3] [S1] [S2]
        if len(bars) == 0:
            return None  # [F2]

        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        # [D2] 首次從可見窗口起算，其後只處理新收盤的 K 線。
        start = 0
        if self.last_close_time is not None:
            start = close_times.searchsorted(self.last_close_time, side="right")
        if start == len(close_times):
            return None
        bid_closes = bars["bid_close"].to_numpy()[start:]
        ask_closes = bars["ask_close"].to_numpy()[start:]
        mid_closes = (bid_closes + ask_closes) / 2  # [D2]
        self.advance_emas(mid_closes)
        self.last_close_time = close_times[-1]
        if self.last_close_time != ctx.now.to_datetime64():  # [D2]
            return None

        # [X3] 由引擎使用初始止損與止盈出場，跨日沿用。
        if ctx.position is not None:  # [E7]
            return None
        if len(self.ema_history) <= self.slope_bars:  # [F2]
            return None
        current = self.ema_history[-1]
        slope_ref = self.ema_history[-1 - self.slope_bars]  # [D3]
        if None in current or None in slope_ref:  # [F2]
            return None

        round_price = ctx.round_price
        current_r = tuple(round_price(value) for value in current)
        fast_r, medium_r, slow_r = current_r
        long_signal = fast_r > medium_r > slow_r  # [E1]
        short_signal = fast_r < medium_r < slow_r  # [E2]
        if not (long_signal or short_signal):
            return None

        slope_ref_r = tuple(round_price(value) for value in slope_ref)  # [D3]
        long_signal = long_signal and all(value > prior for value, prior in zip(current_r, slope_ref_r))  # [E3]
        short_signal = short_signal and all(value < prior for value, prior in zip(current_r, slope_ref_r))  # [E4]
        if not (long_signal or short_signal):
            return None

        bid_open = float(bars["bid_open"].to_numpy()[-1])
        ask_open = float(bars["ask_open"].to_numpy()[-1])
        mid_open = (bid_open + ask_open) / 2  # [D2]
        mid_close = float(mid_closes[-1])
        if not (isfinite(mid_open) and isfinite(mid_close)):  # [F2]
            return None
        mid_open_r = round_price(mid_open)
        mid_close_r = round_price(mid_close)
        long_signal = long_signal and mid_open_r < fast_r < mid_close_r  # [E5]
        short_signal = short_signal and mid_open_r > fast_r > mid_close_r  # [E6]
        if not (long_signal or short_signal):
            return None

        extreme = "low" if long_signal else "high"
        bid_extreme = bars[f"bid_{extreme}"].to_numpy()
        ask_extreme = bars[f"ask_{extreme}"].to_numpy()
        mid_extreme = (float(bid_extreme[-1]) + float(ask_extreme[-1])) / 2  # [D2]
        if not isfinite(mid_extreme):  # [F2]
            return None
        wick = mid_open - mid_extreme if long_signal else mid_extreme - mid_open  # [D4]
        wick_r = round_price(wick)
        wick_limit_r = round_price(self.wick_limit_price)
        if wick_r > wick_limit_r:  # [F1] 等於門檻時通過。
            return None

        if len(bars) <= self.stop_bars:  # [F2]
            return None
        stop_window = slice(-self.stop_bars - 1, -1)
        bid_lows = bars["bid_low"].to_numpy()[stop_window]  # [D5] [S1]
        ask_highs = bars["ask_high"].to_numpy()[stop_window]  # [D5] [S2]
        stop_inputs = bid_lows if long_signal else ask_highs
        entry = float(ask_closes[-1] if long_signal else bid_closes[-1])  # [D5]
        if not (np.isfinite(stop_inputs).all() and isfinite(entry)):  # [F2]
            return None
        stop_high, stop_low = donchian(ask_highs, bid_lows, self.stop_bars)
        stop = float(stop_low[-1] if long_signal else stop_high[-1])  # [S1] [S2]
        stop_r = round_price(stop)
        entry_r = round_price(entry)
        stop_on_risk_side = stop_r < entry_r if long_signal else stop_r > entry_r  # [F2]
        if not stop_on_risk_side:
            return None

        stop_distance = abs(entry - stop)  # [X2]
        target_distance = self.reward_ratio * stop_distance  # [X1]
        target = entry + target_distance if long_signal else entry - target_distance  # [X2]

        snapshot = {
            "ema_seed": "sma",
            "mid_open": mid_open,
            "mid_open_r": mid_open_r,
            "mid_close": mid_close,
            "mid_close_r": mid_close_r,
            f"mid_{extreme}": mid_extreme,
            "wick": wick,
            "wick_r": wick_r,
            "wick_limit": self.wick_limit_price,
            "wick_limit_r": wick_limit_r,
            "entry_ref": entry,
            "entry_ref_r": entry_r,
            "stop": stop,
            "stop_r": stop_r,
        }
        previous = self.ema_history[-2]
        for index, name in enumerate(("fast", "medium", "slow")):
            snapshot[name] = current[index]
            snapshot[f"{name}_r"] = current_r[index]
            snapshot[f"{name}_prev"] = previous[index]
            snapshot[f"{name}_prev_r"] = round_price(previous[index])
            snapshot[f"{name}_slope_ref"] = slope_ref[index]
            snapshot[f"{name}_slope_ref_r"] = slope_ref_r[index]

        # [E7] [S1] [S2] [X2] [P1]
        return Open(
            direction="long" if long_signal else "short",
            stop=stop,
            target=target,
            indicators=snapshot,
            size_factor=self.size_factor,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
