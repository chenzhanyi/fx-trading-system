"""日線順勢與 H4 箱體假突破分批出場。"""

from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr_series, donchian, sma


DEFAULTS = {
    "trend_period": 50,
    "range_period": 40,
    "range_test_min": 2,
    "test_band_atr": 0.25,
    "range_max_atr": 6.0,
    "atr_period": 20,
    "atr_stop_mult": 1.0,
    "target_offset_atr": 0.15,
    "first_exit_fraction": 0.5,
    "exit_ma_period": 50,
}

RANGES = {
    "trend_period": (50, 50),
    "range_period": (40, 40),
    "range_test_min": (2, 2),
    "test_band_atr": (0.25, 0.25),
    "range_max_atr": (6.0, 6.0),
    "atr_period": (20, 20),
    "atr_stop_mult": (1.0, 1.0),
    "target_offset_atr": (0.15, 0.15),
    "first_exit_fraction": (0.5, 0.5),
    "exit_ma_period": (50, 50),
}


def midpoint(bars, field):
    # [D1]
    bid = bars[f"bid_{field}"].to_numpy(dtype=float)
    ask = bars[f"ask_{field}"].to_numpy(dtype=float)
    return (bid + ask) / 2


def latest_sma(values, period):
    if len(values) < period:
        return math.nan
    return sma(values[-period:], period)[-1]


def test_starts(hits):
    # [D3] 每段連續命中只記第一根。
    return np.flatnonzero(hits & np.r_[True, ~hits[:-1]])


def record_prices(ctx, snapshot, name, current, previous):
    for suffix, value in (("", current), ("_prev", previous)):
        available = math.isfinite(value)
        snapshot[name + suffix] = float(value) if available else None
        snapshot[name + suffix + "_r"] = ctx.round_price(value) if available else None


class Strategy:
    title = "日線順勢與 H4 箱體假突破分批出場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (isinstance(value, (bool, np.bool_))
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or not lower <= value <= upper):
                raise ValueError(f"{name} 只接受固定值 {lower}")
            values[name] = type(lower)(value)

        self.params = values
        self.h4_lookback = max(
            values["range_period"] + 2,
            values["atr_period"] + 1 + 2,
            values["exit_ma_period"] + 1,
        )
        self.first_target = None
        self.first_exit_requested = False

    def on_bar(self, ctx):
        bars = ctx.bars("H4", self.h4_lookback)  # [D1]
        position = ctx.position
        if position is not None:  # [E2] [E3] [S3]
            return self.manage_position(ctx, bars, position)

        # [X4] 空倉後結束該筆出場狀態。
        self.first_target = None
        self.first_exit_requested = False
        return self.check_entry(ctx, bars)

    def check_entry(self, ctx, bars):
        params = self.params
        period = params["range_period"]
        if len(bars) < period + 1:  # [D3]
            return None

        high = midpoint(bars, "high")
        low = midpoint(bars, "low")
        close = midpoint(bars, "close")
        # [D3] 只取當前及前一個箱體所需的窗口，排除信號根。
        upper, lower = donchian(high[-period - 2:-1], low[-period - 2:-1], period)
        if not all(math.isfinite(value) for value in (upper[-1], lower[-1], close[-1])):
            return None
        upper_r = ctx.round_price(upper[-1])
        lower_r = ctx.round_price(lower[-1])
        close_r = ctx.round_price(close[-1])
        if not lower_r < close_r < upper_r:  # [E2] [E3]
            return None
        long_signal = math.isfinite(low[-1]) and ctx.round_price(low[-1]) < lower_r  # [E2]
        short_signal = math.isfinite(high[-1]) and ctx.round_price(high[-1]) > upper_r  # [E3]
        if not (long_signal or short_signal):
            return None

        trend_period = params["trend_period"]
        # [D1] 時鐘閘口交出的最後一根日線已收盤。
        daily = ctx.bars("D1", trend_period + 1)
        if len(daily) < trend_period:
            return None
        daily_close = midpoint(daily, "close")
        daily_ma = latest_sma(daily_close, trend_period)  # [D2]
        if not (math.isfinite(daily_close[-1]) and math.isfinite(daily_ma)):
            return None
        daily_close_r = ctx.round_price(daily_close[-1])
        daily_ma_r = ctx.round_price(daily_ma)
        if long_signal and daily_close_r > daily_ma_r:  # [F1]
            direction = "long"
        elif short_signal and daily_close_r < daily_ma_r:  # [F2]
            direction = "short"
        else:
            return None

        # [D4] 為當根 ATR、前根 ATR 及前一個箱體保留首個 TR 的前收盤價。
        atr_period = params["atr_period"]
        atr_window = slice(-atr_period - 1 - 2, None)
        atr_values = atr_series(high[atr_window], low[atr_window], close[atr_window],
                                atr_period, method="sma")
        current_atr, box_atr = atr_values[-1], atr_values[-2]
        if not math.isfinite(box_atr) or box_atr <= 0:  # [D3] 檢查 ATR 原值。
            return None
        if not math.isfinite(current_atr):  # [S2]
            return None

        # [D3] 各門檻以原值計算，取整後比較。
        band = box_atr * params["test_band_atr"]
        span = upper[-1] - lower[-1]
        max_span = box_atr * params["range_max_atr"]
        if not ctx.round_price(2 * band) < ctx.round_price(span) <= ctx.round_price(max_span):
            return None
        lower_limit, upper_limit = lower[-1] + band, upper[-1] - band
        box_lows, box_highs = low[-period - 1:-1], high[-period - 1:-1]
        if not (np.isfinite(box_lows).all() and np.isfinite(box_highs).all()):
            return None
        box_lows_r = np.fromiter(map(ctx.round_price, box_lows), dtype=float, count=period)
        box_highs_r = np.fromiter(map(ctx.round_price, box_highs), dtype=float, count=period)
        lower_hits = box_lows_r <= ctx.round_price(lower_limit)
        upper_hits = box_highs_r >= ctx.round_price(upper_limit)
        lower_tests, upper_tests = test_starts(lower_hits), test_starts(upper_hits)
        minimum_tests = params["range_test_min"]
        if len(lower_tests) < minimum_tests or len(upper_tests) < minimum_tests:
            return None

        offset = params["target_offset_atr"] * box_atr  # [X2]
        stop_distance = params["atr_stop_mult"] * current_atr  # [S1] [S2]
        if direction == "long":
            start = upper_tests[-1]  # [X2]
            extreme = box_highs[start:][upper_hits[start:]].max()
            target = extreme - offset  # [X1] [X2]
            stop = low[-1] - stop_distance  # [S1] [S2]
        else:
            start = lower_tests[-1]  # [X2]
            extreme = box_lows[start:][lower_hits[start:]].min()
            target = extreme + offset  # [X2]
            stop = high[-1] + stop_distance  # [S2]
        self.first_target = float(target)  # [X2]

        previous_box_atr = atr_values[-2 - 1]
        previous_band = previous_box_atr * params["test_band_atr"]
        snapshot = {
            "lower_tests": len(lower_tests),
            "upper_tests": len(upper_tests),
            "minimum_tests": minimum_tests,
            "test_window": {
                "mid_low": box_lows.tolist(),
                "mid_low_r": box_lows_r.tolist(),
                "mid_high": box_highs.tolist(),
                "mid_high_r": box_highs_r.tolist(),
            },
            "target_test_extreme": float(extreme),
            "first_target": self.first_target,
            "first_target_r": ctx.round_price(self.first_target),
            "initial_stop": float(stop),
        }
        for name, current, previous in (
            ("daily_close", daily_close[-1], daily_close[-2]),
            ("daily_ma", daily_ma, latest_sma(daily_close[:-1], trend_period)),
            ("mid_close", close[-1], close[-2]),
            ("mid_low", low[-1], low[-2]),
            ("mid_high", high[-1], high[-2]),
            ("range_lower", lower[-1], lower[-2]),
            ("range_upper", upper[-1], upper[-2]),
            ("range_span", span, upper[-2] - lower[-2]),
            ("range_min_span", 2 * band, 2 * previous_band),
            ("range_max_span", max_span, previous_box_atr * params["range_max_atr"]),
            ("lower_test_limit", lower_limit, lower[-2] + previous_band),
            ("upper_test_limit", upper_limit, upper[-2] - previous_band),
            ("atr", current_atr, box_atr),
            ("box_atr", box_atr, previous_box_atr),
        ):
            record_prices(ctx, snapshot, name, current, previous)

        # [E1] [E3] 市價進場由引擎安排下一根可成交 M1。
        # [P1] 使用全部基礎倉位。
        return Open(direction, stop=float(stop), indicators=snapshot, size_factor=1)

    def manage_position(self, ctx, bars, position):
        # [X4] 開倉所在 H4 的首根可成交 M1 即為進場時點。
        if not len(bars) or position.entry_time >= bars["close_time"].array[-1]:
            return None
        is_long = position.direction == "long"
        first_exit = not self.first_exit_requested  # [X4]
        if first_exit:
            quote_field = "bid_high" if is_long else "ask_low"  # [X4]
            quotes = bars[quote_field].to_numpy(dtype=float)
            if not math.isfinite(quotes[-1]):
                return None
            quote_r = ctx.round_price(quotes[-1])
            target_r = ctx.round_price(self.first_target)
            touched = quote_r >= target_r if is_long else quote_r <= target_r  # [X4]
            if not touched:
                return None

        # [X5] 首批觸價同根及往後，以收盤中間價與 SMA 判定。
        close = midpoint(bars, "close")
        period = self.params["exit_ma_period"]
        exit_ma = latest_sma(close, period)
        ma_exit = False
        if math.isfinite(exit_ma) and math.isfinite(close[-1]):
            close_r, ma_r = ctx.round_price(close[-1]), ctx.round_price(exit_ma)
            ma_exit = close_r < ma_r if is_long else close_r > ma_r  # [X3] [X5]
        if not (first_exit or ma_exit):
            return None

        snapshot = {"lots": position.lots, "initial_lots": position.initial_lots}
        previous_close = close[-2] if len(close) > 1 else math.nan
        record_prices(ctx, snapshot, "mid_close", close[-1], previous_close)
        record_prices(ctx, snapshot, "exit_ma", exit_ma, latest_sma(close[:-1], period))
        if first_exit:
            previous_quote = quotes[-2] if len(quotes) > 1 else math.nan
            record_prices(ctx, snapshot, quote_field, quotes[-1], previous_quote)
            record_prices(ctx, snapshot, "first_target", self.first_target, self.first_target)
            snapshot["previous_bar_in_position"] = (
                len(bars) > 1 and position.entry_time < bars["close_time"].array[-2]
            )
            # [X4] 發出後即轉入均線管理，分批被拒也不重發。
            self.first_exit_requested = True
            if not ma_exit:
                # [X1] [X4] 首次減倉前的當前手數等於開倉手數。
                return Close("首批目標觸價", indicators=snapshot,
                             fraction=self.params["first_exit_fraction"])
            return Close("首批目標觸價且符合均線出場", indicators=snapshot)  # [X4] [X5]
        # [S3] 初始止損持續有效，均線出場以市價指令執行。
        return Close("均線出場", indicators=snapshot)  # [X3] [X5]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
