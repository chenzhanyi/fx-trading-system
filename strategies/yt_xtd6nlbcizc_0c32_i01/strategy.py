"""EURUSD 日線支撐阻力蓄勢突破。"""

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Open
from fx.indicators import atr_series, macd


DEFAULTS = {
    "setup_bars": 20,
    "swing_span": 1,
    "setup_width_atr": 2.5,
    "level_tolerance_atr": 0.25,
    "level_test_count": 2,
    "contraction_bars": 3,
    "atr_period": 14,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "stop_atr_multiple": 1.0,
    "target_r_multiple": 2.0,
    "base_fraction": 1.0,
}
RANGES = {'setup_bars': (20, 25), 'swing_span': (1, 3), 'setup_width_atr': (2.0, 3.0), 'level_tolerance_atr': (0.15, 0.35), 'level_test_count': (2, 4), 'contraction_bars': (3, 5), 'atr_period': (10, 20), 'macd_fast': (8, 16), 'macd_slow': (22, 32), 'macd_signal': (6, 12), 'stop_atr_multiple': (0.75, 1.25), 'target_r_multiple': (1.5, 2.5), 'base_fraction': (0.5, 1.0)}


def round_values(ctx, values):
    # [D1] 各價位、價差及指標各自取整。
    return np.fromiter(
        (ctx.round_price(float(value)) for value in values),
        dtype=float,
        count=len(values),
    )


def record_series(snapshot, name, values, rounded):
    """記錄以信號根結尾的序列，lag 表示距信號根的根數。"""
    for lag, (value, rounded_value) in enumerate(zip(values[::-1], rounded[::-1])):
        if lag == 0:
            key = name
        elif lag == 1:
            key = f"{name}_prev"
        else:
            key = f"{name}_lag_{lag}"
        snapshot[key] = float(value)
        snapshot[f"{key}_r"] = float(rounded_value)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 只接受布林值，收到 {value!r}")
            elif (
                isinstance(value, (bool, np.bool_, np.timedelta64))
                or not isinstance(value, (int, float, np.integer, np.floating))
            ):
                raise ValueError(f"{name} 只接受數值，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            if integer_range and not isinstance(value, (int, np.integer)):
                raise ValueError(f"{name} 只接受整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 到 {upper} 之間，收到 {value!r}")

            if isinstance(value, np.integer):
                value = int(value)
            elif isinstance(value, np.floating):
                value = float(value)
            self.params[name] = value

        p = self.params
        self.bars_needed = p["macd_slow"] + p["macd_signal"] + p["setup_bars"] - 1  # [D1] [D4]
        self.swing_flags = {}

    def setup_swings(self, close_times, high_r, low_r):
        # [D2] 只確認左右各 span 根均在窗內的中心，按收盤時間保留結果。
        span = self.params["swing_span"]
        center_times = close_times[span:-span]
        new_rows = np.flatnonzero([stamp not in self.swing_flags for stamp in center_times])
        if new_rows.size:
            width = 2 * span + 1
            highs = sliding_window_view(high_r, width)[new_rows]
            lows = sliding_window_view(low_r, width)[new_rows]
            swing_high = (highs[:, span] >= highs[:, :span].max(axis=1)) & (
                highs[:, span] > highs[:, span + 1:].max(axis=1)
            )
            swing_low = (lows[:, span] <= lows[:, :span].min(axis=1)) & (
                lows[:, span] < lows[:, span + 1:].min(axis=1)
            )
            self.swing_flags.update(zip(center_times[new_rows], zip(swing_high, swing_low)))
        self.swing_flags = {stamp: self.swing_flags[stamp] for stamp in center_times}
        swing_high, swing_low = np.asarray(list(self.swing_flags.values()), dtype=bool).T
        return np.flatnonzero(swing_high) + span, np.flatnonzero(swing_low) + span

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "D1":  # [D1]
            return None
        if ctx.position is not None or ctx.order is not None:  # [E4] [S2] [X1]
            return None

        # [D1] 用規定長度的已收盤 D1 序列。回看不足或有缺值時略過。
        bars = ctx.bars(ctx.timeframe, self.bars_needed)
        if len(bars) < self.bars_needed:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        decision_time = ctx.now
        if np.isnat(close_times).any() or close_times[-1] != decision_time.to_datetime64():
            return None
        bid = bars[["bid_open", "bid_high", "bid_low", "bid_close"]].to_numpy(dtype=float)
        ask = bars[["ask_open", "ask_high", "ask_low", "ask_close"]].to_numpy(dtype=float)
        mid = (bid + ask) / 2
        if not np.isfinite(mid).all():
            return None
        _, high, low, close = mid.T

        p = self.params
        setup_start = -p["setup_bars"] - 1
        setup = slice(setup_start, -1)
        setup_high, setup_low = high[setup], low[setup]
        resistance, support = float(setup_high.max()), float(setup_low.min())  # [D3]
        resistance_r, support_r = ctx.round_price(resistance), ctx.round_price(support)
        close_pair = close[-2:]
        close_r = round_values(ctx, close_pair)
        breaks_resistance = close_r[-1] > resistance_r  # [E2]
        breaks_support = close_r[-1] < support_r  # [E3]
        if not (breaks_resistance or breaks_support):  # [E1]
            return None

        # [F1] [F2] t 只供快照顯示，收縮比較窗止於 t−1。
        contraction = slice(-p["contraction_bars"] - 1, None)
        ranges = high[contraction] - low[contraction]
        ranges_r = round_values(ctx, ranges)
        if not (ranges_r[1:-1] < ranges_r[:-2]).all():
            return None

        # [D4] 每次均從本次交出的同一窗口起算 ATR 和 MACD。
        atr_values = atr_series(high, low, close, p["atr_period"], method="wilder")[contraction]
        _, _, hist = macd(close, p["macd_fast"], p["macd_slow"], p["macd_signal"])
        hist = hist[setup_start:]
        if not (np.isfinite(atr_values).all() and np.isfinite(hist).all()):  # [D1]
            return None

        # [F1] [F3] 兩種序列各自嚴格逐根下降，任一序列通過即可。
        atr_r = round_values(ctx, atr_values)
        hist_abs = np.abs(hist[contraction])
        hist_abs_r = round_values(ctx, hist_abs)
        atr_contracts = (atr_r[1:-1] < atr_r[:-2]).all()
        hist_contracts = (hist_abs_r[1:-1] < hist_abs_r[:-2]).all()
        if not (atr_contracts or hist_contracts):
            return None

        # [F6] [F7] 柱值同向且達到蓄勢窗同側極值時排除。
        hist_r = round_values(ctx, hist)
        if breaks_resistance:
            hist_extreme = float(hist[:-1].max())
            hist_extreme_r = ctx.round_price(hist_extreme)
            if hist_r[-1] > 0 and hist_r[-1] >= hist_extreme_r:
                return None
        else:
            hist_extreme = float(hist[:-1].min())
            hist_extreme_r = ctx.round_price(hist_extreme)
            if hist_r[-1] < 0 and hist_r[-1] <= hist_extreme_r:
                return None

        # [D3] 用 t−1 的原始 ATR 計算窗寬上限與貼位上限，並各自取整。
        atr_prev = float(atr_values[-2])
        setup_width = resistance - support
        width_limit = p["setup_width_atr"] * atr_prev
        tolerance = p["level_tolerance_atr"] * atr_prev
        setup_width_r = ctx.round_price(setup_width)
        width_limit_r = ctx.round_price(width_limit)
        tolerance_r = ctx.round_price(tolerance)
        if setup_width_r > width_limit_r:  # [E2] [E3]
            return None

        # [E2] [E3] 突破前一根的收盤距被突破價位不得超過貼位門檻。
        breakout_level = resistance if breaks_resistance else support
        prev_distance = abs(float(close_pair[-2]) - breakout_level)
        prev_distance_r = ctx.round_price(prev_distance)
        if prev_distance_r > tolerance_r:
            return None

        # [D2] 用蓄勢窗的高低價確認擺點，並保留訊號根的高低價供核對。
        high_values, low_values = high[setup_start:], low[setup_start:]
        high_r, low_r = round_values(ctx, high_values), round_values(ctx, low_values)
        swing_highs, swing_lows = self.setup_swings(close_times[setup], high_r[:-1], low_r[:-1])

        # [D3] 每個已確認擺點以原始價差取整後單獨檢查貼位。
        resistance_distances = resistance - setup_high[swing_highs]
        support_distances = setup_low[swing_lows] - support
        resistance_distances_r = round_values(ctx, resistance_distances)
        support_distances_r = round_values(ctx, support_distances)
        resistance_tests = int(np.count_nonzero(resistance_distances_r <= tolerance_r))
        support_tests = int(np.count_nonzero(support_distances_r <= tolerance_r))
        resistance_tested = resistance_tests >= p["level_test_count"]
        support_tested = support_tests >= p["level_test_count"]

        if breaks_resistance:
            # [E2] 上升三角形或窄區間。
            rising_lows = len(swing_lows) >= 2 and low_r[swing_lows[-1]] > low_r[swing_lows[-2]]
            if not (resistance_tested and (rising_lows or support_tested)):
                return None
            if not swing_lows.size:  # [F4] [F5] 用擺動低點確認逆向回調。
                return None
            direction, sign = "long", 1
            swing_price = float(setup_low[swing_lows[-1]])  # [S1] [S2]
            entry_reference = float(ask[-1, -1])  # [X1] 信號根賣價收盤。
        else:
            # [E3] 下降三角形或窄區間。
            falling_highs = len(swing_highs) >= 2 and high_r[swing_highs[-1]] < high_r[swing_highs[-2]]
            if not (support_tested and (falling_highs or resistance_tested)):
                return None
            if not swing_highs.size:  # [F4] [F5] 用擺動高點確認逆向回調。
                return None
            direction, sign = "short", -1
            swing_price = float(setup_high[swing_highs[-1]])  # [S1] [S2]
            entry_reference = float(bid[-1, -1])  # [X1] 信號根買價收盤。

        stop_distance = p["stop_atr_multiple"] * float(atr_values[-1])  # [S1] [S2]
        stop = swing_price - sign * stop_distance  # [S1] [S2]
        risk_distance = abs(entry_reference - stop)  # [X1]
        target = entry_reference + sign * p["target_r_multiple"] * risk_distance  # [X1]

        snapshot = {
            "decision_time": decision_time.isoformat(),
            "close_time": str(np.datetime_as_string(close_times[-1], timezone="UTC")),
            "close_time_prev": str(np.datetime_as_string(close_times[-2], timezone="UTC")),
            "atr_seed": "sma_of_true_range_including_first_high_minus_low",
            "atr_method": "wilder",
            "macd_ema_seed": "sma_of_first_period_valid_values",
            "resistance": resistance,
            "resistance_r": resistance_r,
            "support": support,
            "support_r": support_r,
            "setup_width": setup_width,
            "setup_width_r": setup_width_r,
            "width_limit": width_limit,
            "width_limit_r": width_limit_r,
            "level_tolerance": tolerance,
            "level_tolerance_r": tolerance_r,
            "breakout_distance_prev": prev_distance,
            "breakout_distance_prev_r": prev_distance_r,
            "resistance_tests": resistance_tests,
            "support_tests": support_tests,
            "level_test_count": p["level_test_count"],
            "swing_high_lags": [p["setup_bars"] - int(index) for index in swing_highs],
            "swing_low_lags": [p["setup_bars"] - int(index) for index in swing_lows],
            "macd_hist_extreme": hist_extreme,
            "macd_hist_extreme_r": hist_extreme_r,
            "macd_hist_zero": 0,
            "macd_hist_zero_r": 0,
            "stop_swing_price": swing_price,
            "entry_reference": entry_reference,
            "risk_distance": risk_distance,
            "stop": stop,
            "target": target,
        }
        record_series(snapshot, "close", close_pair, close_r)
        record_series(snapshot, "high", high_values, high_r)
        record_series(snapshot, "low", low_values, low_r)
        record_series(snapshot, "bar_range", ranges, ranges_r)
        record_series(snapshot, "atr", atr_values, atr_r)
        record_series(snapshot, "macd_hist", hist, hist_r)
        record_series(snapshot, "macd_hist_abs", hist_abs, hist_abs_r)
        for level, swings, distances, distances_r in (
            ("resistance", swing_highs, resistance_distances, resistance_distances_r),
            ("support", swing_lows, support_distances, support_distances_r),
        ):
            for index, distance, distance_r in zip(swings, distances, distances_r):
                lag = p["setup_bars"] - int(index)
                snapshot[f"{level}_test_distance_lag_{lag}"] = float(distance)
                snapshot[f"{level}_test_distance_lag_{lag}_r"] = float(distance_r)

        # [E4] [P1] 由引擎在首根可用的 M1 開盤執行市價單。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=p["base_fraction"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
