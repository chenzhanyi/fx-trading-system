"""50 週期均線回調與晨星／黃昏星確認。"""
from __future__ import annotations

from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series, sma


DEFAULTS = {
    "ma_period": 50,
    "atr_period": 14,
    "swing_side_bars": 2,
    "doji_atr_max": 0.25,
    "doji_range_max": 0.10,
    "confirm_atr_min": 0.8,
    "stop_buffer": 5,
}
RANGES = {'ma_period': (40, 60), 'atr_period': (10, 20), 'swing_side_bars': (1, 3), 'doji_atr_max': (0.1, 0.35), 'doji_range_max': (0.05, 0.15), 'confirm_atr_min': (0.6, 1.1), 'stop_buffer': (2, 8)}
POINT_VALUE = 0.0001


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        supplied = {**DEFAULTS, **params}
        for name, value in supplied.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)

            if name not in RANGES:
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int):
                valid_type = valid_type and isinstance(value, int)
            if not valid_type or not lower <= value <= upper:
                raise ValueError(f"{name} 的型別不符或超出 {lower} 至 {upper}，收到 {value!r}")

        self.params = supplied
        # [D2] [D3] [D4] 涵蓋前根及信號根各自所需的窗口。
        self.lookback = max(
            self.params["ma_period"] + 1,
            self.params["atr_period"] + 2,
            self.params["swing_side_bars"] * 2 + 2,
        )
        self.last_close_time = None
        self.swing_highs = []
        self.swing_lows = []
        self.pullback_high = None
        self.pullback_low = None

    def confirm_swings(self, index, mid_high, mid_low, round_price):
        # [D4] 右側最後一根收盤後，才比較中心根與兩側鄰根。
        side = self.params["swing_side_bars"]
        center = index - side
        first = center - side
        if first < 0:
            return

        highs = mid_high[first:index + 1]
        if np.isfinite(highs).all():
            highs_r = [round_price(value) for value in highs]
            center_high_r = highs_r[side]
            if center_high_r > max(highs_r[:side] + highs_r[side + 1:]):
                self.swing_highs = [*self.swing_highs[-1:], (float(mid_high[center]), center_high_r)]
                # [D5] 做多起點替換，從中心根右側已收盤的根數建立極值。
                self.pullback_low = np.min(mid_low[center + 1:index + 1])

        lows = mid_low[first:index + 1]
        if np.isfinite(lows).all():
            lows_r = [round_price(value) for value in lows]
            center_low_r = lows_r[side]
            if center_low_r < min(lows_r[:side] + lows_r[side + 1:]):
                self.swing_lows = [*self.swing_lows[-1:], (float(mid_low[center]), center_low_r)]
                # [D5] 做空起點替換，同樣從中心根之後建立極值。
                self.pullback_high = np.max(mid_high[center + 1:index + 1])

    def on_bar(self, ctx):
        if ctx.timeframe != "H4":  # [D2]
            return None
        bars = ctx.bars("H4", self.lookback)  # [D2]
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0
        if self.last_close_time is not None:
            first_new = times.searchsorted(self.last_close_time, side="right")
        if first_new == len(times):
            return None

        # [D2] [D4] [D5] 擺點與回調極值都採中間價。
        bid_high = bars["bid_high"].to_numpy(dtype=float, na_value=np.nan)
        ask_high = bars["ask_high"].to_numpy(dtype=float, na_value=np.nan)
        bid_low = bars["bid_low"].to_numpy(dtype=float, na_value=np.nan)
        ask_low = bars["ask_low"].to_numpy(dtype=float, na_value=np.nan)
        mid_high = (bid_high + ask_high) / 2
        mid_low = (bid_low + ask_low) / 2
        mid_high = np.where(np.isfinite(mid_high), mid_high, np.nan)
        mid_low = np.where(np.isfinite(mid_low), mid_low, np.nan)
        round_price = ctx.round_price
        instruction = None
        last = len(times) - 1
        for index in range(first_new, len(times)):
            # [D5] 先將本根納入原起點的原價極值，包括用於入場的信號根。
            if self.pullback_high is not None:
                self.pullback_high = np.maximum(self.pullback_high, mid_high[index])
            if self.pullback_low is not None:
                self.pullback_low = np.minimum(self.pullback_low, mid_low[index])

            # [E5] [F3] [X3] 只在最新一根收盤、空倉且窗口足夠時判定入場。
            if index == last and ctx.position is None and len(times) >= self.lookback:
                instruction = self.entry(bars, mid_high, mid_low, round_price)

            # [D4] [D5] 本根確認的擺點供後續信號使用。
            self.confirm_swings(index, mid_high, mid_low, round_price)

        self.last_close_time = times[-1]
        return instruction

    def entry(self, bars, mid_high, mid_low, round_price):
        if len(self.swing_highs) < 2 or len(self.swing_lows) < 2:  # [F1] [F2] [F3]
            return None
        (swing_high_prev, swing_high_prev_r), (swing_high, swing_high_r) = self.swing_highs
        (swing_low_prev, swing_low_prev_r), (swing_low, swing_low_r) = self.swing_lows
        descending = swing_high_r < swing_high_prev_r and swing_low_r < swing_low_prev_r  # [F1]
        ascending = swing_high_r > swing_high_prev_r and swing_low_r > swing_low_prev_r  # [F2]
        if not (descending or ascending):
            return None

        p = self.params
        # [D1] [D2] 兩根各用自身收盤時可見的均線。
        bid_close = bars["bid_close"].to_numpy(dtype=float, na_value=np.nan)
        ask_close = bars["ask_close"].to_numpy(dtype=float, na_value=np.nan)
        mid_close = (bid_close + ask_close) / 2
        ma = sma(mid_close, p["ma_period"])[-2:]
        bid_open = bars["bid_open"].to_numpy(dtype=float, na_value=np.nan)
        ask_open = bars["ask_open"].to_numpy(dtype=float, na_value=np.nan)
        mid_open = (bid_open[-2:] + ask_open[-2:]) / 2

        # [D3] 最早一個 TR 之前保留一根收盤價，分別取得兩根的 SMA ATR。
        atr_start = -(p["atr_period"] + 2)
        atr = atr_series(
            mid_high[atr_start:], mid_low[atr_start:], mid_close[atr_start:],
            p["atr_period"], method="sma",
        )[-2:]
        body = np.abs(mid_open - mid_close[-2:])  # [D3]
        full_range = mid_high[-2:] - mid_low[-2:]  # [D3]

        series = {
            "mid_open": mid_open,
            "mid_close": mid_close[-2:],
            "mid_high": mid_high[-2:],
            "mid_low": mid_low[-2:],
            "ma": ma,
            "atr": atr,
            "body": body,
            "range": full_range,
        }
        values = {}
        for name, pair in series.items():
            values[name] = float(pair[-1])
            values[f"{name}_prev"] = float(pair[-2])
        values["doji_atr_limit_prev"] = values["atr_prev"] * p["doji_atr_max"]  # [E3]
        values["doji_range_limit_prev"] = values["range_prev"] * p["doji_range_max"]  # [E3]
        values["confirm_body_min"] = values["atr"] * p["confirm_atr_min"]  # [E4]
        if not all(map(isfinite, values.values())):  # [F3]
            return None
        rounded = {name: round_price(value) for name, value in values.items()}

        # [E3] 前根觸線且為十字星，觸線邊界和實體上限均含等號。
        if not (
            rounded["mid_low_prev"] <= rounded["ma_prev"] <= rounded["mid_high_prev"]
            and rounded["range_prev"] > 0
            and rounded["body_prev"] <= rounded["doji_atr_limit_prev"]
            and rounded["body_prev"] <= rounded["doji_range_limit_prev"]
        ):
            return None
        confirmation_body_ok = rounded["body"] >= rounded["confirm_body_min"]  # [E4]
        if not confirmation_body_ok:
            return None

        close_r = rounded["mid_close"]
        open_r = rounded["mid_open"]
        ma_r = rounded["ma"]
        buffer = p["stop_buffer"] * POINT_VALUE  # [S3]
        if ascending and close_r > open_r and close_r > ma_r:  # [E2] [E4] [F2]
            direction = "long"
            pullback = self.pullback_low  # [D5]
            stop = float(pullback) - buffer  # [S2] [S3]
            target = swing_high  # [X2]
            quote = ask_close  # [F3]
        elif descending and close_r < open_r and close_r < ma_r:  # [E1] [E4] [F1]
            direction = "short"
            pullback = self.pullback_high  # [D5]
            stop = float(pullback) + buffer  # [S1] [S3]
            target = swing_low  # [X1]
            quote = bid_close  # [F3]
        else:
            return None

        # [F3] 用入場側收盤價檢查原設價位，僅比較時取整。
        entry_close = float(quote[-1])
        if not all(map(isfinite, (stop, entry_close, target))):
            return None
        stop_r, entry_close_r, target_r = map(round_price, (stop, entry_close, target))
        if direction == "long":
            valid_levels = stop_r < entry_close_r < target_r
        else:
            valid_levels = target_r < entry_close_r < stop_r
        if not valid_levels:
            return None

        entry_close_prev = float(quote[-2])
        indicators = {
            **values,
            **{f"{name}_r": value for name, value in rounded.items()},
            "swing_high": swing_high,
            "swing_high_r": swing_high_r,
            "swing_high_prev": swing_high_prev,
            "swing_high_prev_r": swing_high_prev_r,
            "swing_low": swing_low,
            "swing_low_r": swing_low_r,
            "swing_low_prev": swing_low_prev,
            "swing_low_prev_r": swing_low_prev_r,
            "pullback_extreme": float(pullback),
            "entry_close": entry_close,
            "entry_close_r": entry_close_r,
            "entry_close_prev": entry_close_prev,
            "entry_close_prev_r": round_price(entry_close_prev),
            "stop": stop,
            "stop_r": stop_r,
            "target": target,
            "target_r": target_r,
        }
        # [E5] [X3] 由引擎執行市價開倉和固定價位出場。
        return Open(direction, stop=stop, target=target, indicators=indicators, size_factor=1)  # [P1]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
