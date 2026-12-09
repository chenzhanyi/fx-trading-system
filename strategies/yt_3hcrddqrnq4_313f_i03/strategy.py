"""按規則單實現均線貼線擺動極值突破。"""
from __future__ import annotations

import math

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, Open
from fx.indicators import atr_series, sma


DEFAULTS = {
    "ma_period": 24,
    "trend_bars": 10,
    "swing_side": 2,
    "atr_period": 20,
    "ma_gap_atr": 1.0,
    "stop_atr_mult": 1.25,
    "size_factor": 1.0,
}
RANGES = {'atr_period': (14, 26), 'ma_gap_atr': (0.75, 1.25), 'ma_period': (16, 24), 'size_factor': (0.5, 1.0), 'stop_atr_mult': (0.75, 1.25), 'swing_side': (1, 3), 'trend_bars': (10, 20)}


def closing_averages(close_prices, period):
    # [D1] [D2] 缺值只影響包含該值的均線窗口。
    valid = np.isfinite(close_prices)
    if valid.all():
        return sma(close_prices, period)
    averages = sma(np.where(valid, close_prices, 0), period)
    complete = sliding_window_view(valid, period).all(axis=1)
    averages[period - 1:] = np.where(complete, averages[period - 1:], np.nan)
    return averages


def rounded_prices(round_price, prices):
    return np.array([
        round_price(float(price)) if math.isfinite(price) else np.nan
        for price in prices
    ])


def record_price(snapshot, name, value, rounded):
    snapshot[name] = float(value) if math.isfinite(value) else None
    snapshot[f"{name}_r"] = float(rounded) if math.isfinite(rounded) else None


def decision_snapshot(closes, closes_r, averages, averages_r, swing_comparisons):
    snapshot = {"ma_method": "sma"}
    record_price(snapshot, "close", closes[-1], closes_r[-1])
    record_price(snapshot, "close_prev", closes[-2], closes_r[-2])
    record_price(snapshot, "ma", averages[-1], averages_r[-1])
    record_price(snapshot, "ma_prev", averages[-2], averages_r[-2])
    for lag in range(2, len(closes)):
        index = -1 - lag
        record_price(snapshot, f"close_lag_{lag}", closes[index], closes_r[index])
        record_price(snapshot, f"ma_lag_{lag}", averages[index], averages_r[index])

    if swing_comparisons is not None:
        highs, highs_r, lows, lows_r = swing_comparisons
        for lag in range(1, len(highs) + 1):
            suffix = "_prev" if lag == 1 else f"_lag_{lag}"
            record_price(snapshot, f"high{suffix}", highs[-lag], highs_r[-lag])
            record_price(snapshot, f"low{suffix}", lows[-lag], lows_r[-lag])
    return snapshot


class Strategy:
    title = "20 期均線貼線擺動極值突破"

    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 到 {upper} 之間")

        self.ma_period = values["ma_period"]  # [D1]
        self.trend_bars = values["trend_bars"]
        self.swing_side = values["swing_side"]
        self.atr_period = values["atr_period"]
        self.ma_gap_atr = values["ma_gap_atr"]
        self.stop_atr_mult = values["stop_atr_mult"]
        self.size_factor = values["size_factor"]
        self.lookback = max(
            self.ma_period + self.trend_bars - 1,
            self.atr_period + 2,
            2 * self.swing_side + 2,
        )
        self.last_confirmation = None  # [D4]
        self.swing_high = None
        self.swing_high_time = None
        self.swing_low = None
        self.swing_low_time = None

    def update_swings(self, close_times, highs, lows, round_price):
        # [D4] 訊號根的前一根是最後可納入的確認根。
        side = self.swing_side
        window = 2 * side + 1
        end = len(close_times) - 1
        first_confirmation = window - 1
        if self.last_confirmation is not None:
            first_confirmation = max(
                first_confirmation,
                close_times[:end].searchsorted(self.last_confirmation, side="right"),
            )
        if first_confirmation >= end:
            return None

        start = first_confirmation - (window - 1)
        highs, lows = highs[start:end], lows[start:end]
        highs_r = rounded_prices(round_price, highs)
        lows_r = rounded_prices(round_price, lows)
        high_windows = sliding_window_view(highs_r, window)
        low_windows = sliding_window_view(lows_r, window)
        complete = np.isfinite(high_windows).all(axis=1) & np.isfinite(low_windows).all(axis=1)
        high_neighbors = np.maximum(
            high_windows[:, :side].max(axis=1), high_windows[:, side + 1:].max(axis=1)
        )
        low_neighbors = np.minimum(
            low_windows[:, :side].min(axis=1), low_windows[:, side + 1:].min(axis=1)
        )
        high_matches = np.flatnonzero(complete & (high_windows[:, side] > high_neighbors))
        low_matches = np.flatnonzero(complete & (low_windows[:, side] < low_neighbors))

        # [D4] 按中心根時間各自保留最新的高點及低點，供之後判定使用。
        if high_matches.size:
            center = high_matches[-1] + side
            self.swing_high = float(highs[center])
            self.swing_high_time = str(close_times[start + center])
        if low_matches.size:
            center = low_matches[-1] + side
            self.swing_low = float(lows[center])
            self.swing_low_time = str(close_times[start + center])
        self.last_confirmation = close_times[end - 1]
        return highs, highs_r, lows, lows_r

    def exit_instruction(self, position, close_prices, round_price, swing_comparisons):
        # [X1] 持倉僅以當根收盤價和均線的相對位置判定市價全平。
        if len(close_prices) < self.ma_period:
            return None
        closes = close_prices[-(self.ma_period + 1):]
        averages = closing_averages(closes, self.ma_period)[-2:]
        closes = closes[-2:]
        closes_r = rounded_prices(round_price, closes)
        averages_r = rounded_prices(round_price, averages)
        if (position.direction == "long" and closes_r[-1] < averages_r[-1]) or (
            position.direction == "short" and closes_r[-1] > averages_r[-1]
        ):
            snapshot = decision_snapshot(closes, closes_r, averages, averages_r, swing_comparisons)
            return Close(reason="收盤落在均線反側", indicators=snapshot)
        return None

    def on_bar(self, ctx):
        if ctx.timeframe != "H4":  # [D2]
            return None
        bars = ctx.bars(ctx.timeframe, self.lookback)  # [E3] 窗口末根是剛收盤的訊號根
        if bars.empty:
            return None
        mids = {
            field: (bars[f"bid_{field}"].to_numpy() + bars[f"ask_{field}"].to_numpy()) / 2
            for field in ("high", "low", "close")
        }  # [D2]
        close_prices = mids["close"]
        round_price = ctx.round_price
        swing_comparisons = self.update_swings(
            bars["close_time"].to_numpy(), mids["high"], mids["low"], round_price
        )  # [D4]

        position = ctx.position
        if position is not None:  # [E5] [S3] [X1]
            return self.exit_instruction(position, close_prices, round_price, swing_comparisons)
        if ctx.order is not None:  # [E5]
            return None
        if len(close_prices) < self.lookback:  # [F2] [F4]
            return None

        # [E4] 前一根與訊號根的收盤價共用同一個已確認擺點。
        closes = close_prices[-self.trend_bars:]
        closes_r = rounded_prices(round_price, closes)
        if not np.isfinite(closes_r).all():  # [E4] [F2]
            return None
        high_r = round_price(self.swing_high) if self.swing_high is not None else None
        low_r = round_price(self.swing_low) if self.swing_low is not None else None
        if high_r is not None and closes_r[-2] <= high_r < closes_r[-1]:  # [E1] [E4]
            direction = "long"
        elif low_r is not None and closes_r[-2] >= low_r > closes_r[-1]:  # [E2] [E4]
            direction = "short"
        else:
            return None

        averages = closing_averages(close_prices, self.ma_period)[-self.trend_bars:]
        averages_r = rounded_prices(round_price, averages)
        if direction == "long" and not (closes_r > averages_r).all():  # [F1] [F2]
            return None
        if direction == "short" and not (closes_r < averages_r).all():  # [F1] [F2]
            return None

        atr_window = slice(-(self.atr_period + 2), None)
        atr_values = atr_series(
            mids["high"][atr_window], mids["low"][atr_window], close_prices[atr_window],
            self.atr_period, method="sma",
        )  # [D3]
        atr_now, atr_prev = float(atr_values[-1]), float(atr_values[-2])
        if not math.isfinite(atr_prev):  # [F3] [F4]
            return None
        gap = self.ma_gap_atr * atr_prev  # [F4]
        lower_prev = float(averages[-2]) - gap
        upper_prev = float(averages[-2]) + gap
        lower_prev_r = round_price(lower_prev)
        upper_prev_r = round_price(upper_prev)
        if not lower_prev_r <= closes_r[-2] <= upper_prev_r:  # [F3] [F4]
            return None

        # [S3] 要有反向擺點和訊號根的 ATR 才能算初始止損。
        if self.swing_high is None or self.swing_low is None or not math.isfinite(atr_now):
            return None
        stop_buffer = self.stop_atr_mult * atr_now  # [S3]
        if direction == "long":
            stop = self.swing_low - stop_buffer  # [S1]
        else:
            stop = self.swing_high + stop_buffer  # [S2]

        snapshot = decision_snapshot(closes, closes_r, averages, averages_r, swing_comparisons)
        record_price(snapshot, "swing_high", self.swing_high, high_r)
        record_price(snapshot, "swing_low", self.swing_low, low_r)
        record_price(snapshot, "ma_gap_lower_prev", lower_prev, lower_prev_r)
        record_price(snapshot, "ma_gap_upper_prev", upper_prev, upper_prev_r)
        snapshot.update(
            swing_high_time=self.swing_high_time,
            swing_low_time=self.swing_low_time,
            atr_method="sma",
            atr=atr_now,
            atr_prev=atr_prev,
            stop=stop,
        )
        return Open(  # [E5]
            direction=direction,
            stop=stop,  # [S3]
            target=None,  # [X1]
            indicators=snapshot,
            size_factor=self.size_factor,  # [P1]
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
