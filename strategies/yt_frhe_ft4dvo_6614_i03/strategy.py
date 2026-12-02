"""順勢支撐阻力假突破。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import CancelOrder, Open, PlaceOrder
from fx.indicators import atr


DEFAULTS = {
    "swing_side_bars": 2,
    "swing_lookback": 60,
    "reclaim_bars": 2,
    "wick_ratio": 0.40,
    "atr_period": 20,
    "stop_atr_mult": 1.00,
    "target_atr_mult": 0.15,
    "limit_atr_mult": 0.25,
    "use_limit": False,
    "position_fraction": 1.00,
}


@dataclass(frozen=True)
class Swing:
    window_start: np.datetime64
    confirmed_at: np.datetime64
    price: float
    price_r: float
    neighbor_extreme: float
    neighbor_extreme_r: float


def midpoint(bars, field):
    return (bars[f"bid_{field}"].to_numpy() + bars[f"ask_{field}"].to_numpy()) / 2  # [D1]


def wick_fraction(direction, high, low, open_px, close):
    # [E4] 影線比例使用原值。
    span = high - low
    if span == 0:
        return 0
    if direction == 1:
        return (high - max(open_px, close)) / span
    return (min(open_px, close) - low) / span


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if name == "use_limit":
                if type(value) is not bool:
                    raise ValueError("use_limit 只接受布林值")
            elif (isinstance(value, bool) or not isinstance(value, (int, float))
                  or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
        self.params = {**DEFAULTS, "use_limit": params.get("use_limit", DEFAULTS["use_limit"])}
        self.history_bars = max(
            self.params["swing_lookback"] + self.params["reclaim_bars"],
            self.params["atr_period"] + 1,
        )
        self.last_swing_close = None
        self.swing_highs = []
        self.swing_lows = []

    def advance_swings(self, round_price, close_times, high, low):
        # [D2] 一個確認窗口以右側最後一根的收盤時間識別。
        side = self.params["swing_side_bars"]
        width = 2 * side + 1
        start = width - 1
        if self.last_swing_close is not None:
            start = max(start, close_times.searchsorted(self.last_swing_close, side="right"))
        end = len(close_times) - 1
        if start >= end:
            return

        highs = sliding_window_view(high[start - width + 1:end], width)
        lows = sliding_window_view(low[start - width + 1:end], width)
        other_highs = np.maximum(highs[:, :side].max(axis=1), highs[:, side + 1:].max(axis=1))
        other_lows = np.minimum(lows[:, :side].min(axis=1), lows[:, side + 1:].min(axis=1))

        # 兩個擺點供趨勢判定，再保留確認窗內較晚出現、較早刺破根尚未知的擺點。
        keep = 2 + self.params["reclaim_bars"] - 1
        for idx, other_high, other_low in zip(range(start, end), other_highs, other_lows):
            window_start = close_times[idx - width + 1]
            confirmed_at = close_times[idx]
            center_high = float(high[idx - side])
            center_low = float(low[idx - side])
            if isfinite(center_high) and isfinite(other_high):
                center_r, other_r = round_price(center_high), round_price(other_high)
                if center_r > other_r:  # [D2]
                    self.swing_highs.append(Swing(window_start, confirmed_at, center_high,
                                                  center_r, float(other_high), other_r))
                    del self.swing_highs[:-keep]
            if isfinite(center_low) and isfinite(other_low):
                center_r, other_r = round_price(center_low), round_price(other_low)
                if center_r < other_r:  # [D2]
                    self.swing_lows.append(Swing(window_start, confirmed_at, center_low,
                                                 center_r, float(other_low), other_r))
                    del self.swing_lows[:-keep]
        self.last_swing_close = close_times[end - 1]

    def on_bar(self, ctx):
        if ctx.timeframe != "D1":  # [D1]
            return None
        order = ctx.order
        if order is None and ctx.position is not None:  # [F1] [S3] [X3]
            return None
        bars = ctx.bars("D1", 1 if order is not None else self.history_bars)
        if len(bars) == 0:
            return None
        round_price = ctx.round_price
        if order is not None:  # [F1] [E6] [X4] [X5]
            open_time = bars["open_time"].to_numpy(dtype="datetime64[ns]")[-1]
            if open_time < order.signal_time.to_datetime64():
                return None
            target_r = round_price(order.target)
            if order.direction == "long":
                hit = round_price(bars["bid_high"].to_numpy()[-1]) >= target_r
            else:
                hit = round_price(bars["ask_low"].to_numpy()[-1]) <= target_r
            return CancelOrder(reason="回撤掛單未成交，已觸及原定止盈") if hit else None

        p = self.params
        count = len(bars)
        window = p["swing_lookback"]
        if count < max(window + 1, p["atr_period"] + 1):  # [D2] [D4] [F1]
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        open_px = midpoint(bars, "open")
        high = midpoint(bars, "high")
        low = midpoint(bars, "low")
        close = midpoint(bars, "close")
        self.advance_swings(round_price, close_times, high, low)

        atr_value = None
        # [E4] [E5] 次根可獨立成為新刺破根。先考察時間較早的型態。
        for span in range(p["reclaim_bars"], 0, -1):
            pierce = count - span
            first = pierce - window
            if first < 0:  # [D2] [F1]
                continue
            start_time, cutoff = close_times[first], close_times[pierce - 1]
            highs = [swing for swing in self.swing_highs
                     if swing.window_start >= start_time and swing.confirmed_at <= cutoff]
            lows = [swing for swing in self.swing_lows
                    if swing.window_start >= start_time and swing.confirmed_at <= cutoff]
            if len(highs) < 2 or len(lows) < 2:  # [D3]
                continue
            high_now, high_prev = highs[-1], highs[-2]
            low_now, low_prev = lows[-1], lows[-2]

            # [D3] 整個型態沿用刺破前的趨勢、守位及目標基準。
            if high_now.price_r > high_prev.price_r and low_now.price_r > low_prev.price_r:
                direction, level, prior_target = 1, low_now, high_now
                extreme_at_pierce = low[pierce]
            elif high_now.price_r < high_prev.price_r and low_now.price_r < low_prev.price_r:
                direction, level, prior_target = -1, high_now, low_now
                extreme_at_pierce = high[pierce]
            else:
                continue

            if (not all(np.isfinite(values[pierce:]).all() for values in (open_px, high, low, close))
                    or not isfinite(close[pierce - 1])):  # [D1] [D2] [F1]
                continue
            signed_level = direction * level.price_r
            if direction * round_price(extreme_at_pierce) >= signed_level:  # [E1] [E2]
                continue
            if direction * round_price(close[pierce - 1]) <= signed_level:  # [E4]
                continue
            confirm_close_r = round_price(close[-1])
            if direction * confirm_close_r <= signed_level:  # [E1] [E2] [E4]
                continue

            # [E4] 未收回、立即收回、收回但影線超限，分別套用各自的確認條件。
            pierce_close_r = round_price(close[pierce])
            pierce_wick = None
            if direction * pierce_close_r > signed_level:
                pierce_wick = wick_fraction(direction, high[pierce], low[pierce],
                                            open_px[pierce], close[pierce])
            confirm_wick = None
            if span == 1:
                if pierce_wick is None or pierce_wick > p["wick_ratio"]:
                    continue
                confirm_wick = pierce_wick
            elif pierce_wick is None:
                confirm_wick = wick_fraction(direction, high[-1], low[-1], open_px[-1], close[-1])
                if confirm_wick > p["wick_ratio"]:
                    continue
            else:
                if pierce_wick <= p["wick_ratio"]:
                    continue
                if (direction * confirm_close_r <= direction * round_price(open_px[-1])
                        or direction * confirm_close_r <= direction * pierce_close_r):
                    continue

            if not (np.isfinite(high[first:pierce]).all() and np.isfinite(low[first:pierce]).all()):  # [D2] [F1]
                continue
            if atr_value is None:  # [D4] [F1]
                atr_value = atr(high, low, close, p["atr_period"])
            if not isfinite(atr_value) or atr_value <= 0:
                return None
            if direction == 1:
                stop_base = float(low[pierce:].min())  # [S1] [S3]
            else:
                stop_base = float(high[pierce:].max())  # [S2] [S3]
            stop = stop_base - direction * p["stop_atr_mult"] * atr_value  # [S3]
            target = prior_target.price - direction * p["target_atr_mult"] * atr_value  # [X1] [X2] [X3]
            stop_r, target_r = round_price(stop), round_price(target)
            if direction * stop_r >= direction * target_r:  # [E5]
                continue

            if p["use_limit"]:  # [E5] [E6] [E7]
                limit = float(close[-1]) - direction * p["limit_atr_mult"] * atr_value
                limit_r = round_price(limit)
                if not (direction * stop_r < direction * limit_r < direction * target_r
                        and direction * limit_r < direction * confirm_close_r):
                    continue

            indicators = {
                "atr": atr_value,
                "atr_method": "sma",
                "wick_ratio_limit": p["wick_ratio"],
                "stop_base": stop_base,
                "stop": stop,
                "stop_r": stop_r,
                "target": target,
                "target_r": target_r,
            }
            if pierce_wick is not None:
                indicators["pierce_wick_ratio"] = float(pierce_wick)
            if confirm_wick is not None:
                indicators["confirm_wick_ratio"] = float(confirm_wick)
            for field, values in (("mid_open", open_px), ("mid_high", high),
                                  ("mid_low", low), ("mid_close", close)):
                for suffix, idx in (("", -1), ("_prev", -2), ("_pierce", pierce)):
                    value = float(values[idx])
                    if isfinite(value):
                        indicators[field + suffix] = value
                        indicators[field + suffix + "_r"] = round_price(value)
            prior_close = float(close[pierce - 1])
            indicators["close_before_pierce"] = prior_close
            indicators["close_before_pierce_r"] = round_price(prior_close)
            indicators["level"] = level.price
            indicators["level_r"] = level.price_r
            for name, swing in (("swing_high", high_now), ("swing_high_prev", high_prev),
                                ("swing_low", low_now), ("swing_low_prev", low_prev)):
                indicators[name] = swing.price
                indicators[name + "_r"] = swing.price_r
                indicators[name + "_neighbor"] = swing.neighbor_extreme
                indicators[name + "_neighbor_r"] = swing.neighbor_extreme_r

            side = "long" if direction == 1 else "short"
            size = p["position_fraction"]  # [P1]
            if p["use_limit"]:  # [E5] [E6] [E7]
                indicators["limit"] = limit
                indicators["limit_r"] = limit_r
                return PlaceOrder("limit", side, price=limit, stop=stop, target=target,
                                  size_factor=size, indicators=indicators)
            return Open(side, stop=stop, target=target, size_factor=size,
                        indicators=indicators)  # [E3] [E5]
        return None
