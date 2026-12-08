"""EURUSD M1 EMA 回踩次根確認策略。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Context, Open
from fx.indicators import ema, true_range


DEFAULTS = {
    "ema_fast": 50,
    "ema_slow": 200,
    "atr_period": 14,
    "stop_atr": 2.0,
    "reward_risk": 1.5,
    "history_bars": 1000,
}
RANGES = {'ema_fast': (35, 65), 'ema_slow': (160, 240), 'atr_period': (10, 20), 'stop_atr': (1.5, 2.5), 'reward_risk': (1.2, 2.0), 'history_bars': (1000, 1200)}

PRECEDING = -2 - 1


def quote_arrays(bars, field):
    return bars[f"bid_{field}"].to_numpy(), bars[f"ask_{field}"].to_numpy()


def window_atr(high, low, close, period):
    # [D1] 第一根只提供前收盤，其 TR 不進入計算窗口。
    ranges = true_range(high, low, close)[1:]
    value = float(ranges[:period].mean())
    for bar_range in ranges[period:].tolist():
        value = (value * (period - 1) + bar_range) / period
    return value


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知策略參數：{sorted(unknown)}")
        values = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值，收到 {value!r}")
            elif (isinstance(value, (bool, np.bool_, np.timedelta64, np.datetime64))
                    or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數值，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if (isinstance(lower, int) and isinstance(upper, int)
                    and not isinstance(value, (int, np.integer))):
                raise ValueError(f"{name} 必須是整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間，收到 {value!r}")
            if isinstance(value, np.integer):
                value = int(value)
            elif isinstance(value, np.floating):
                value = float(value)
            values[name] = value

        self.history_bars = values["history_bars"]
        self.ema_fast = values["ema_fast"]
        self.ema_slow = values["ema_slow"]
        self.atr_period = values["atr_period"]
        self.stop_atr = values["stop_atr"]
        self.reward_risk = values["reward_risk"]
        # [D1] 種子差在傳到前置線時已衰減這麼多次。
        self.fast_alpha = 2 / (self.ema_fast + 1)
        self.fast_decay = 1 - self.fast_alpha
        self.seed_weight = self.fast_decay ** (self.history_bars - self.ema_fast - 2)
        self.fast_roundoff = (2 * self.history_bars) ** 2 * float(np.finfo(float).eps)
        self.last_close_time = None
        self.fast_seed = 0.0
        self.fast_preceding = 0.0
        self.close_scale = 1.0
        self.window_shifts = 0

    def on_bar(self, ctx: Context) -> Open | None:
        # [E2] 只在 EURUSD M1 的空倉、無掛單判定開倉。
        # [S2] [X2] 已提交的保護價固定，由引擎處理出場。
        if ctx.position is not None or ctx.order is not None:
            return None
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M1":
            return None

        # [D1] 固定窗口另加一根前收盤。
        needed = self.history_bars + 1
        bars = ctx.bars("M1", needed)
        if len(bars) < needed:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        bid_close, ask_close = quote_arrays(bars, "close")
        close_px = float((bid_close[-1] + ask_close[-1]) * 0.5)
        close_prev = float((bid_close[-2] + ask_close[-2]) * 0.5)
        close_preceding = float((bid_close[PRECEDING] + ask_close[PRECEDING]) * 0.5)
        if not math.isfinite(close_px):
            self.last_close_time = None
            return None

        midpoint_close = None
        exact_fast = None
        if (self.last_close_time != close_times[-2]
                or self.window_shifts >= self.history_bars):
            midpoint_close = (bid_close + ask_close) * 0.5
            window_close = midpoint_close[1:]
            if not np.isfinite(window_close).all():
                self.last_close_time = None
                return None
            exact_fast = ema(window_close, self.ema_fast)
            self.fast_seed = float(window_close[:self.ema_fast].mean())
            self.fast_preceding = float(exact_fast[PRECEDING])
            self.close_scale = max(1.0, float(np.abs(window_close).max()))
            self.window_shifts = 0
        else:
            # [D1] 換窗後，以新 SMA 取代舊窗口在同一根的遞推值。
            # 兩者的差乘上後續遞推的衰減，便是前置線上的種子修正。
            leaving = float((bid_close[0] + ask_close[0]) * 0.5)
            period = self.ema_fast
            entering = float((bid_close[period] + ask_close[period]) * 0.5)
            seed_change = (entering - leaving) / period
            seed_correction = seed_change + self.fast_alpha * (self.fast_seed - entering)
            self.fast_preceding = (
                close_preceding * self.fast_alpha
                + self.fast_preceding * self.fast_decay
                + seed_correction * self.seed_weight
            )
            self.fast_seed += seed_change
            self.close_scale = max(self.close_scale, abs(close_px))
            self.window_shifts += 1
        self.last_close_time = close_times[-1]

        # [D2] [D3] 先排除在浮點誤差界內仍不可能觸碰或確認的形態。
        # 定期重新錨定限制累積誤差，通過初篩後以當窗原式確認。
        fast_prev_estimate = close_prev * self.fast_alpha + self.fast_preceding * self.fast_decay
        margin = self.fast_roundoff * self.close_scale
        round_px = ctx.round_price
        bid_low, ask_low = quote_arrays(bars, "low")
        low_prev = float((bid_low[-2] + ask_low[-2]) * 0.5)
        if not math.isfinite(low_prev):
            return None
        low_prev_r = round_px(low_prev)
        if low_prev_r > round_px(fast_prev_estimate + margin):
            return None
        bid_high, ask_high = quote_arrays(bars, "high")
        high_prev = float((bid_high[-2] + ask_high[-2]) * 0.5)
        if not math.isfinite(high_prev):
            return None
        high_prev_r = round_px(high_prev)
        if high_prev_r < round_px(fast_prev_estimate - margin):
            return None

        bid_open = bars["bid_open"].to_numpy()
        ask_open = bars["ask_open"].to_numpy()
        open_px = float((bid_open[-1] + ask_open[-1]) * 0.5)
        if not math.isfinite(open_px):
            return None
        open_r, close_r = round_px(open_px), round_px(close_px)
        if close_r == open_r:  # [D2] 十字線不確認。
            return None
        side = 1 if close_r > open_r else -1
        close_preceding_r = round_px(close_preceding)
        fast_estimate = close_px * self.fast_alpha + fast_prev_estimate * self.fast_decay
        if (side * close_preceding_r <= side * round_px(self.fast_preceding - side * margin)
                or side * close_r <= side * round_px(fast_estimate - side * margin)):
            return None

        # [D1] [D2] [D3] [E1] 只用當窗的 SMA 種子與遞推結果確認三根形態。
        if midpoint_close is None:
            midpoint_close = (bid_close + ask_close) * 0.5
        if exact_fast is None:
            exact_fast = ema(midpoint_close[1:], self.ema_fast)
        fast_preceding, fast_prev, fast = map(float, exact_fast[PRECEDING:])
        fast_preceding_r = round_px(fast_preceding)
        fast_prev_r, fast_r = round_px(fast_prev), round_px(fast)
        if (side * close_preceding_r <= side * fast_preceding_r
                or not low_prev_r <= fast_prev_r <= high_prev_r
                or side * close_r <= side * fast_r):
            return None

        # [D1] [D3] [F1] [F2] [F3] 回踩線與確認線都要有嚴格的同向排列。
        slow_prev, slow = map(float, ema(midpoint_close[1:], self.ema_slow)[-2:])
        slow_prev_r, slow_r = round_px(slow_prev), round_px(slow)
        if side * fast_prev_r <= side * slow_prev_r or side * fast_r <= side * slow_r:
            return None

        # [D1] [D3] [S1] ATR 與保護價使用原值。
        high = (bid_high + ask_high) * 0.5
        low = (bid_low + ask_low) * 0.5
        atr = window_atr(high, low, midpoint_close, self.atr_period)
        if not math.isfinite(atr) or atr <= 0:  # [S2]
            return None
        stop_distance = self.stop_atr * atr  # [S1]
        stop = close_px - side * stop_distance  # [S2]
        target = close_px + side * self.reward_risk * stop_distance  # [X1] [X2]
        stop_r, target_r = round_px(stop), round_px(target)  # [D3]
        if side * stop_r >= side * close_r:  # [S2]
            return None
        if side * target_r <= side * close_r:  # [X2]
            return None

        indicators = {
            "open_px": open_px, "open_px_r": open_r,
            "close": close_px, "close_r": close_r,
            "close_preceding": close_preceding, "close_preceding_r": close_preceding_r,
            "high_prev": high_prev, "high_prev_r": high_prev_r,
            "low_prev": low_prev, "low_prev_r": low_prev_r,
            "fast_preceding": fast_preceding, "fast_preceding_r": fast_preceding_r,
            "fast_prev": fast_prev, "fast_prev_r": fast_prev_r,
            "fast": fast, "fast_r": fast_r,
            "slow_prev": slow_prev, "slow_prev_r": slow_prev_r,
            "slow": slow, "slow_r": slow_r,
            "atr": atr,
            "stop": stop, "stop_r": stop_r,
            "target": target, "target_r": target_r,
            "ema_seed": "window_sma",
            "atr_seed": "window_sma_with_previous_close",
            "atr_method": "wilder",
        }
        # [E2] [P1] 市價開倉使用完整基礎倉位，提交未取整保護價。
        return Open("long" if side == 1 else "short", stop=stop, target=target,
                    indicators=indicators, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
