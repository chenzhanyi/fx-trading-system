"""EURUSD H1 順勢訂單塊與 K 線反轉確認。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "swing_side": 2,
    "range_period": 14,
    "wide_ratio": 2.0,
    "narrow_ratio": 0.5,
    "wick_ratio": 0.6,
    "stop_buffer": 1.0,
    "narrow_buffer": 2,
    "reward_risk": 2,
    "size_factor": 1.0,
}
RANGES = {'swing_side': (1, 4), 'range_period': (8, 24), 'wide_ratio': (1.5, 3.0), 'narrow_ratio': (0.25, 0.75), 'wick_ratio': (0.55, 0.75), 'stop_buffer': (0.5, 1.5), 'narrow_buffer': (2, 4), 'reward_risk': (2, 3), 'size_factor': (0.5, 1.0)}

# 基本信息所定的 EURUSD 每點價格。
EURUSD_POINT = float("0.0001")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price(value, rounding):
    raw = float(value)
    return Price(raw, rounding(raw) if math.isfinite(raw) else math.nan)


def snapshot(values):
    result = {}
    for name, value in values.items():
        result[name] = value.raw if math.isfinite(value.raw) else None
        result[f"{name}_r"] = value.rounded if math.isfinite(value.rounded) else None
    return result


def mid_values(bars, bid_field, ask_field):
    bid = bars[bid_field].to_numpy(dtype=float, na_value=np.nan)
    ask = bars[ask_field].to_numpy(dtype=float, na_value=np.nan)
    return (bid + ask) / 2


@dataclass(frozen=True)
class Candle:
    close_time: np.datetime64
    open_px: Price
    high: Price
    low: Price
    close: Price

    def values(self, suffix=""):
        return {
            f"open_px{suffix}": self.open_px,
            f"high{suffix}": self.high,
            f"low{suffix}": self.low,
            f"close{suffix}": self.close,
        }


def candle_at(index, times, ohlc, rounding):
    return Candle(times[index], *(price(values[index], rounding) for values in ohlc))


@dataclass(frozen=True)
class Zone:
    origin: Candle
    midpoint: Price
    wide: bool
    narrow: bool
    formation: dict


def wick_values(candle, long_side, ratio, rounding):
    # [E3] [E4] 先按原價計算全幅、指定引線及比例門檻。
    full_range = candle.high.raw - candle.low.raw
    wick = math.nan
    if math.isfinite(candle.open_px.raw) and math.isfinite(candle.close.raw):
        if long_side:
            wick = min(candle.open_px.raw, candle.close.raw) - candle.low.raw
        else:
            wick = candle.high.raw - max(candle.open_px.raw, candle.close.raw)
    return price(full_range, rounding), price(wick, rounding), price(ratio * full_range, rounding)


class Strategy:
    title = "順勢訂單塊與 K 線反轉確認"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if name in RANGES:
                lower, upper = RANGES[name]
                integer_range = isinstance(lower, int) and isinstance(upper, int)
                allowed_type = int if integer_range else (int, float)
                if isinstance(value, bool) or not isinstance(value, allowed_type):
                    raise ValueError(f"{name} 須為整數" if integer_range else f"{name} 須為數值")
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 須介於 {lower} 和 {upper} 之間")
            else:
                default = DEFAULTS[name]
                if isinstance(default, bool):
                    valid_type = isinstance(value, bool)
                else:
                    valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}")

        self.params = {**DEFAULTS, **params}
        self.daily_lookback = 2 * self.params["swing_side"] + 1
        self.hourly_lookback = max(self.params["range_period"] + 1, 2 + 1)
        self.last_daily_close = None
        self.daily_tail = None
        self.last_hourly_close = None
        self.swing_highs = ()
        self.swing_lows = ()
        self.last_candidate_close = None
        self.last_bearish = None
        self.last_bullish = None
        self.long_zone = None
        self.short_zone = None
        self.last_long_origin = None
        self.last_short_origin = None

    def update_swings(self, ctx):
        daily = ctx.bars("D1", self.daily_lookback)  # [D1]
        if len(daily) == 0:
            return {}

        close_times = daily["close_time"].to_numpy(dtype="datetime64[ns]")
        last_close = close_times[-1]
        start = 0
        if self.last_daily_close is not None:
            if last_close <= self.last_daily_close:
                return {}
            start = close_times.searchsorted(self.last_daily_close, side="right")
        self.last_daily_close = last_close

        # [D2] 保留補齊下一個窗口所需的已見 D1，按右端收盤順序處理新窗口。
        highs = mid_values(daily, "bid_high", "ask_high")
        lows = mid_values(daily, "bid_low", "ask_low")
        series = np.stack((highs[start:], lows[start:]))
        if self.daily_tail is not None:
            series = np.concatenate((self.daily_tail, series), axis=1)
        self.daily_tail = series[:, -(self.daily_lookback - 1):].copy()
        if series.shape[1] < self.daily_lookback:
            return {}

        side = self.params["swing_side"]
        high_windows, low_windows = np.lib.stride_tricks.sliding_window_view(series, self.daily_lookback, axis=1)
        comparisons = zip(
            high_windows[:, side], high_windows[:, :side].max(axis=1), high_windows[:, side + 1:].max(axis=1),
            low_windows[:, side], low_windows[:, :side].min(axis=1), low_windows[:, side + 1:].min(axis=1),
        )
        rounding = ctx.round_price
        values = {}
        for index, window in enumerate(comparisons):
            center_high, left_high, right_high, center_low, left_low, right_low = (
                price(value, rounding) for value in window
            )
            # [D2] 同一中央根可以同時確認高點和低點。
            if center_high.rounded > left_high.rounded and center_high.rounded > right_high.rounded:
                self.swing_highs = (*self.swing_highs[-1:], center_high)
            if center_low.rounded < left_low.rounded and center_low.rounded < right_low.rounded:
                self.swing_lows = (*self.swing_lows[-1:], center_low)

            prefix = f"d1_window_{index}"
            values.update({
                f"{prefix}_center_high": center_high,
                f"{prefix}_left_high": left_high,
                f"{prefix}_right_high": right_high,
                f"{prefix}_center_low": center_low,
                f"{prefix}_left_low": left_low,
                f"{prefix}_right_low": right_low,
            })
        return snapshot(values)

    def update_candidates(self, times, ohlc, rounding):
        # [D5] 只納入 B 之前的 K 線。初始化走到 A，之後依收盤時間推進。
        end = len(times) - 2
        start = 0
        if self.last_candidate_close is not None:
            start = times.searchsorted(self.last_candidate_close, side="right")
        for index in range(start, end):
            candidate = candle_at(index, times, ohlc, rounding)
            if candidate.close.rounded < candidate.open_px.rounded:
                self.last_bearish = candidate
            elif candidate.close.rounded > candidate.open_px.rounded:
                self.last_bullish = candidate
            self.last_candidate_close = candidate.close_time

    def invalidate_zones(self, current):
        # [D7] [F3] 收盤穿透舊區即失效，先於本根入場判定。
        close_r = current.close.rounded
        if self.long_zone is not None and close_r < self.long_zone.origin.low.rounded:
            self.long_zone = None
        if self.short_zone is not None and close_r > self.short_zone.origin.high.rounded:
            self.short_zone = None

    def register_zone(self, rounding, a, b, c, range_inputs):
        # [D3] B 的方向與 A、C 的引線間隙必須一致。
        upward = b.close.rounded > b.open_px.rounded and c.low.rounded > a.high.rounded
        downward = b.close.rounded < b.open_px.rounded and c.high.rounded < a.low.rounded
        if not (upward or downward):
            return

        origin = self.last_bearish if upward else self.last_bullish  # [D5]
        if origin is None:
            return

        # [D4] [D7] 使用成區根的完整上下限，同方向同根只登記一次。
        registered = self.last_long_origin if upward else self.last_short_origin
        low, high = origin.low, origin.high
        if origin.close_time == registered:
            return
        if not all(math.isfinite(value) for value in (low.raw, high.raw, c.close.raw)):
            return  # [D6] [D7] 缺少區界或無法核對 C 收盤。
        if (upward and c.close.rounded < low.rounded) or (downward and c.close.rounded > high.rounded):
            return  # [D7] C 收盤已穿透。

        # [D6] 使用最近 range_period 根 TR 的簡單平均。
        basis = price(atr(*range_inputs, self.params["range_period"]), rounding)
        if not basis.rounded > 0:
            return
        width = price(high.raw - low.raw, rounding)
        wide_cutoff = price(self.params["wide_ratio"] * basis.raw, rounding)
        narrow_cutoff = price(self.params["narrow_ratio"] * basis.raw, rounding)
        wide = width.rounded >= wide_cutoff.rounded
        narrow = width.rounded <= narrow_cutoff.rounded
        midpoint = price((high.raw + low.raw) / 2, rounding)  # [E2]

        formation = snapshot({
            "gap_a_edge": a.high if upward else a.low,
            "gap_b_open_px": b.open_px,
            "gap_b_close": b.close,
            "gap_c_edge": c.low if upward else c.high,
            "gap_c_close": c.close,
            "zone_origin_open_px": origin.open_px,
            "zone_origin_close": origin.close,
            "range_basis": basis,
            "zone_width": width,
            "wide_cutoff": wide_cutoff,
            "narrow_cutoff": narrow_cutoff,
        })
        formation.update({
            "range_basis_method": "sma_true_range",
            "zone_origin_close_time": str(origin.close_time),
            "zone_registration_close_time": str(c.close_time),
            "zone_wide": wide,
            "zone_narrow": narrow,
        })
        zone = Zone(origin, midpoint, wide, narrow, formation)
        if upward:  # [D7] 新區取代舊區。
            self.long_zone = zone
            self.last_long_origin = origin.close_time
        else:
            self.short_zone = zone
            self.last_short_origin = origin.close_time

    def entry(self, ctx, current, previous, reference_quotes, daily_snapshot):
        if ctx.position is not None or ctx.order is not None:  # [E5] [X2]
            return None
        if len(self.swing_highs) < 2 or len(self.swing_lows) < 2:  # [F1] [F2]
            return None

        high_prev, high = self.swing_highs
        low_prev, low = self.swing_lows
        if high.rounded > high_prev.rounded and low.rounded > low_prev.rounded:  # [F1]
            long_side, zone = True, self.long_zone
        elif high.rounded < high_prev.rounded and low.rounded < low_prev.rounded:  # [F2]
            long_side, zone = False, self.short_zone
        else:
            return None
        if zone is None:  # [F3] 本根新區尚未登記。
            return None

        rounding = ctx.round_price
        zone_low, zone_high = zone.origin.low, zone.origin.high
        # [E2] 先比較區內重疊，寬區再比較中線。
        if not (math.isfinite(current.low.raw) and math.isfinite(current.high.raw)):
            return None
        overlap_high = price(min(current.high.raw, zone_high.raw), rounding)
        overlap_low = price(max(current.low.raw, zone_low.raw), rounding)
        if overlap_high.rounded <= overlap_low.rounded:
            return None
        if zone.wide and not current.low.rounded <= zone.midpoint.rounded <= current.high.rounded:
            return None

        o, c = current.open_px.rounded, current.close.rounded
        prev_o, prev_c = previous.open_px.rounded, previous.close.rounded
        if long_side:  # [E3] 看漲吞沒。
            engulf = prev_c < prev_o and c > o and o <= prev_c and c >= prev_o and (o < prev_c or c > prev_o)
        else:  # [E4] 看跌吞沒。
            engulf = prev_c > prev_o and c < o and o >= prev_c and c <= prev_o and (o > prev_c or c < prev_o)

        ratio = self.params["wick_ratio"]
        full_range, wick, wick_cutoff = wick_values(current, long_side, ratio, rounding)
        pin = full_range.rounded > 0 and wick.rounded > 0 and wick.rounded >= wick_cutoff.rounded  # [E3] [E4]
        if not (engulf or pin):  # [E1]
            return None

        # [S1] [S2] 止損使用原始區界、訊號極值及對應緩衝。
        buffer_name = "narrow_buffer" if zone.narrow else "stop_buffer"
        buffer = self.params[buffer_name] * EURUSD_POINT
        bid_close, ask_close = reference_quotes  # [X3]
        if long_side:
            direction = "long"
            stop = min(zone_low.raw, current.low.raw) - buffer
            reference = float(ask_close)  # [X3]
            risk = price(reference - stop, rounding)
        else:
            direction = "short"
            stop = max(zone_high.raw, current.high.raw) + buffer
            reference = float(bid_close)  # [X3]
            risk = price(stop - reference, rounding)
        if not risk.rounded > 0:  # [E5] [X3]
            return None
        reward = self.params["reward_risk"] * risk.raw  # [X1] [X3]
        target = reference + reward if long_side else reference - reward  # [X3]

        range_prev, wick_prev, cutoff_prev = wick_values(previous, long_side, ratio, rounding)
        indicators = {**zone.formation, **daily_snapshot}
        indicators.update(snapshot({
            **current.values(),
            **previous.values("_prev"),
            "swing_high": high,
            "swing_high_prev": high_prev,
            "swing_low": low,
            "swing_low_prev": low_prev,
            "zone_low": zone_low,
            "zone_high": zone_high,
            "zone_midpoint": zone.midpoint,
            "overlap_high": overlap_high,
            "overlap_low": overlap_low,
            "full_range": full_range,
            "full_range_prev": range_prev,
            "wick": wick,
            "wick_prev": wick_prev,
            "wick_cutoff": wick_cutoff,
            "wick_cutoff_prev": cutoff_prev,
            "risk": risk,
        }))
        indicators.update({
            "engulfing": engulf,
            "rejection_pin": pin,
            "stop_buffer_price": buffer,
            "entry_reference": reference,
            "stop": stop,
            "target": target,
        })
        return Open(direction, stop, target, indicators=indicators, size_factor=self.params["size_factor"])  # [E5] [P1]

    def on_bar(self, ctx):
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":  # [D1] 與基本信息。
            return None
        hours = ctx.bars("H1", self.hourly_lookback)  # [D1]
        if len(hours) == 0:
            return None

        times = hours["close_time"].to_numpy(dtype="datetime64[ns]")
        if self.last_hourly_close is not None and times[-1] <= self.last_hourly_close:
            return None
        self.last_hourly_close = times[-1]
        daily_snapshot = self.update_swings(ctx)
        rounding = ctx.round_price
        opens = mid_values(hours, "bid_open", "ask_open")
        highs = mid_values(hours, "bid_high", "ask_high")
        lows = mid_values(hours, "bid_low", "ask_low")
        bid_close = hours["bid_close"].to_numpy(dtype=float, na_value=np.nan)
        ask_close = hours["ask_close"].to_numpy(dtype=float, na_value=np.nan)
        closes = (bid_close + ask_close) / 2
        ohlc = (opens, highs, lows, closes)
        current = candle_at(-1, times, ohlc, rounding)
        self.invalidate_zones(current)  # [D7]

        if len(hours) < 2 + 1:  # [D3] [D5]
            return None
        previous = candle_at(-2, times, ohlc, rounding)
        quotes = (bid_close[-1], ask_close[-1])
        instruction = self.entry(ctx, current, previous, quotes, daily_snapshot)  # [D7] [X2]

        self.update_candidates(times, ohlc, rounding)  # [D5]
        a = candle_at(-(2 + 1), times, ohlc, rounding)
        self.register_zone(rounding, a, previous, current, (highs, lows, closes))  # [D3] [D7]
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
