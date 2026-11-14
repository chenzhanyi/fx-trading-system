"""一分鐘動能突破回踩，規則以同目錄規則單為準。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "level_lookback": 240,
    "pivot_wing": 2,
    "impulse_period": 20,
    "impulse_multiple": 1.5,
    "impulse_body_ratio": 0.6,
    "pin_body_max": 0.33,
    "pin_wick_min": 0.66,
    "pin_opposite_max": 0.33,
    "retest_bars": 20,
    "stop_buffer": 0.1,
    "size_factor": 1.0,
}
# 規則單基本信息的點價換算，並非可調參數。
POINT = float("0.0001")
FIELDS = ("open", "high", "low", "close")


class Strategy:
    title = "一分鐘動能突破回踩與 K 線確認"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
            self.params[name] = default
        # [D6] 初始化無候選，已用識別按方向保存。
        self.candidate = None
        self.used = {"long": set(), "short": set()}
        self.last_time = None
        self.rounded_times = None
        self.rounded_prices = None

    def rounded_window(self, ctx, times, prices):
        """緩存已見 K 線的 ctx 取整結果，窗口計算仍取本次 bars。"""
        if self.rounded_times is None:
            retained = np.empty((0, len(FIELDS)))
        else:
            start = np.searchsorted(self.rounded_times, times[0])
            retained = self.rounded_prices[start:]
        count = len(retained)
        fresh = np.array([
            [ctx.round_price(float(value)) for value in row]
            for row in prices[count:]
        ]).reshape((-1, len(FIELDS)))
        self.rounded_prices = np.concatenate((retained, fresh))
        self.rounded_times = times.copy()
        return self.rounded_prices

    def pivots(self, rounded):
        # [D1] 候選及左右翼均在傳入窗口內，嚴格比較排除等高等低。
        wing = self.params["pivot_wing"]
        width = wing * 2 + 1
        highs = np.lib.stride_tricks.sliding_window_view(rounded[:, 1], width)
        lows = np.lib.stride_tricks.sliding_window_view(rounded[:, 2], width)
        high_mask = ((highs[:, wing] > highs[:, :wing].max(axis=1))
                     & (highs[:, wing] > highs[:, wing + 1:].max(axis=1)))
        low_mask = ((lows[:, wing] < lows[:, :wing].min(axis=1))
                    & (lows[:, wing] < lows[:, wing + 1:].min(axis=1)))
        return np.flatnonzero(high_mask) + wing, np.flatnonzero(low_mask) + wing

    def candle_values(self, row):
        # [D3] [D4] 原始中間價上計算長度，於比較前各自取整。
        opening, high, low, close = row
        span = high - low
        p = self.params
        return {
            "open": opening, "high": high, "low": low, "close": close,
            "body": abs(close - opening), "span": span,
            "lower_wick": min(opening, close) - low,
            "upper_wick": high - max(opening, close),
            "impulse_body_min": span * p["impulse_body_ratio"],
            "pin_body_limit": span * p["pin_body_max"],
            "pin_wick_limit": span * p["pin_wick_min"],
            "pin_opposite_limit": span * p["pin_opposite_max"],
        }

    def snapshot(self, ctx, prices, rounded, values, values_prev):
        """記錄比較輸入及前根，快照不參與判斷。"""
        snap = {}
        for suffix, items in (("", values), ("_prev", values_prev)):
            for key, value in items.items():
                snap[key + suffix] = float(value)
                snap[key + suffix + "_r"] = ctx.round_price(float(value))
        # 完整高低窗口供核對擺動點、趨勢及目標選擇。
        for column, name in ((1, "high"), (2, "low")):
            snap["window_" + name] = prices[:, column].tolist()
            snap["window_" + name + "_r"] = rounded[:, column].tolist()
        return snap

    def on_bar(self, ctx):
        p = self.params
        # [F3] 完整前根窗口就緒才判定，固定使用 M1。
        need = max(p["level_lookback"] + 1, p["impulse_period"] + 1)
        bars = ctx.bars("M1", need)
        if len(bars) < need:
            return None
        time_values = bars["open_time"]
        # Keep comparisons and rolling identity keys as UTC nanoseconds; converting
        # this timezone-aware Series to numpy's default object array is costly.
        times = time_values.array.asi8
        # [D6] 每根實際已收盤 K 線只處理一次。
        if self.last_time is not None and times[-1] == self.last_time:
            return None
        self.last_time = times[-1]
        # [D6] [S2] [X2] 持倉期間不建候選，固定止損止盈交由引擎。
        if ctx.position is not None:
            return None
        prices = np.empty((len(bars), len(FIELDS)), dtype=np.float64)
        for column, name in enumerate(FIELDS):
            bid = bars["bid_" + name].to_numpy(dtype=np.float64, copy=False)
            ask = bars["ask_" + name].to_numpy(dtype=np.float64, copy=False)
            prices[:, column] = (bid + ask) / 2
        rounded = self.rounded_window(ctx, times, prices)
        values = self.candle_values(prices[-1])
        values_prev = self.candle_values(prices[-2])
        r = {name: ctx.round_price(float(value)) for name, value in values.items()}
        rp = {name: ctx.round_price(float(value)) for name, value in values_prev.items()}

        if self.candidate is not None:
            # [D6] [E1] [F2] 突破後第一根開始計數，末根包含。
            candidate = self.candidate
            candidate["age"] += 1
            if candidate["age"] > p["retest_bars"]:
                self.candidate = None
                return None
            direction = candidate["direction"]
            is_long = direction == "long"
            level_r = ctx.round_price(candidate["level"])
            invalid = r["close"] <= level_r if is_long else r["close"] >= level_r
            if invalid:
                self.candidate = None
                return None
            touched = r["low"] <= level_r if is_long else r["high"] >= level_r
            if not touched:
                return None
            # [D6] 首次回踩即消耗，不論形態、過濾或引擎是否接受。
            self.candidate = None
            # [D4] Pin Bar 無顏色條件，門檻含等號。
            rejection = r["lower_wick"] if is_long else r["upper_wick"]
            opposite = r["upper_wick"] if is_long else r["lower_wick"]
            pin = (r["span"] > 0 and r["body"] <= r["pin_body_limit"]
                   and rejection >= r["pin_wick_limit"]
                   and opposite <= r["pin_opposite_limit"])
            # [D5] 吞沒實體的前後顏色嚴格，邊界含等號。
            if is_long:
                engulf = (rp["close"] < rp["open"] and r["close"] > r["open"]
                          and r["open"] <= rp["close"] and r["close"] >= rp["open"])
            else:
                engulf = (rp["close"] > rp["open"] and r["close"] < r["open"]
                          and r["open"] >= rp["close"] and r["close"] <= rp["open"])
            # [E2] [E3] [F3] 只在確認收盤、空倉且無掛單時發令。
            if not (pin or engulf) or ctx.order is not None:
                return None
            # [S1] [S2] 確認根極點外加點差緩衝，原值提交。
            sign = 1 if is_long else -1
            stop = (values["low"] if is_long else values["high"]) - sign * p["stop_buffer"] * POINT
            stop_r = ctx.round_price(stop)
            if (stop_r >= r["close"] if is_long else stop_r <= r["close"]):
                return None
            # [D1] [X1] [X2] 當前窗口取最近的順方向支阻，同價取最新。
            window = prices[-p["level_lookback"]:]
            window_r = rounded[-p["level_lookback"]:]
            highs, lows = self.pivots(window_r)
            indices = highs if is_long else lows
            column = 1 if is_long else 2
            levels_r = window_r[indices, column]
            eligible = levels_r > r["close"] if is_long else levels_r < r["close"]
            indices = indices[eligible]
            levels_r = levels_r[eligible]
            if not len(indices):
                return None
            target_r = levels_r.min() if is_long else levels_r.max()
            chosen = indices[levels_r == target_r][-1]
            target = float(window[chosen, column])
            snap = dict(candidate["snapshot"])
            snap.update(self.snapshot(ctx, prices, rounded, values, values_prev))
            snap.update({"level": candidate["level"], "level_r": level_r,
                         "stop": float(stop), "stop_r": stop_r,
                         "target": target, "target_r": float(target_r),
                         "breakout_time": str(candidate["time"]),
                         "target_time": str(time_values.iloc[-p["level_lookback"] + chosen]),
                         "retest_age": candidate["age"], "pin": bool(pin), "engulf": bool(engulf)})
            # [E1] [E2] [E3] [P1] 回踩確認後順突破方向市價入場。
            return Open(direction, stop=float(stop), target=target,
                        size_factor=p["size_factor"], indicators=snap)

        # [D2] 前一根的完整窗口建立趨勢及突破水平。
        previous = prices[-p["level_lookback"] - 1:-1]
        previous_r = rounded[-p["level_lookback"] - 1:-1]
        previous_times = times[-p["level_lookback"] - 1:-1]
        highs, lows = self.pivots(previous_r)
        if len(highs) < 2 or len(lows) < 2:
            return None
        high_old, high_new = previous_r[highs[-2:], 1]
        low_old, low_new = previous_r[lows[-2:], 2]
        rising = high_new > high_old and low_new > low_old
        falling = high_new < high_old and low_new < low_old
        # [D3] 此前實體均值不含當前根，長度及門檻各自取整。
        bodies = np.abs(prices[-p["impulse_period"] - 1:-1, -1]
                        - prices[-p["impulse_period"] - 1:-1, 0])
        mean = float(bodies.mean())
        impulse_limit = mean * p["impulse_multiple"]
        if not (ctx.round_price(mean) > 0 and r["span"] > 0
                and r["body"] >= ctx.round_price(impulse_limit)
                and r["body"] >= r["impulse_body_min"]):
            return None
        # [D2] [D3] [F1] 區間等待有效突破，向上排除下降、向下排除上升。
        up_level = previous_r[highs[-1], 1]
        down_level = previous_r[lows[-1], 2]
        up = (not falling and rp["close"] <= up_level < r["close"]
              and r["close"] > r["open"])
        down = (not rising and rp["close"] >= down_level > r["close"]
                and r["close"] < r["open"])
        if not (up or down):
            return None
        direction = "long" if up else "short"
        index = highs[-1] if up else lows[-1]
        column = 1 if up else 2
        identity = previous_times[index]
        # [D6] 已用方向及擺動時間的識別不遺忘。
        if identity in self.used[direction]:
            return None
        self.used[direction].add(identity)
        snap = self.snapshot(ctx, prices, rounded, values, values_prev)
        for name, value in {
            "mean_body": mean, "impulse_limit": impulse_limit,
            "trend_high_old": previous[highs[-2], 1],
            "trend_high_new": previous[highs[-1], 1],
            "trend_low_old": previous[lows[-2], 2],
            "trend_low_new": previous[lows[-1], 2],
            "up_level": previous[highs[-1], 1],
            "down_level": previous[lows[-1], 2],
        }.items():
            snap[name] = float(value)
            snap[name + "_r"] = ctx.round_price(float(value))
        # [D6] [E1] 建立時只保存候選，突破根不入場。
        self.candidate = {
            "direction": direction, "level": float(previous[index, column]),
            "time": time_values.iloc[-1], "age": 0,
            "snapshot": {"breakout_" + key: value for key, value in snap.items()},
        }
        return None
