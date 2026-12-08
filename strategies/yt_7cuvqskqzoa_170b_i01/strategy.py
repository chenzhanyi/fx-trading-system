"""CA Crush H1 波段策略。"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema, rma


DEFAULTS = {
    "ema_period": 200,
    "st_atr_period": 10,
    "st_multiplier": 3,
    "stop_atr_period": 14,
    "stop_atr_multiplier": 2.0,
    "reward_multiple": 2.0,
}
RANGES = {'ema_period': (150, 250), 'st_atr_period': (7, 14), 'st_multiplier': (2, 4), 'stop_atr_period': (10, 20), 'stop_atr_multiplier': (1.5, 2.5), 'reward_multiple': (1.5, 2.5)}
PIVOT_NAMES = ("pivot", "pivot_r1", "pivot_r2", "pivot_r3", "pivot_s1", "pivot_s2", "pivot_s3")


@dataclass(frozen=True)
class SuperTrendValues:
    raw_upper: float
    raw_lower: float
    raw_upper_r: float
    raw_lower_r: float
    upper: float
    lower: float
    upper_r: float
    lower_r: float
    direction: str


@dataclass(frozen=True)
class HourValues:
    open_time: np.datetime64
    mid_open: float | None
    mid_close: float | None
    mid_close_r: float | None
    ema: float | None
    st_atr: float | None
    stop_atr: float | None
    trend: SuperTrendValues | None


def midpoint(bars, bid_column, ask_column, rows):
    # [D1] 先取得報價數組，再按所需位置計算中間價。
    bid = bars[bid_column].to_numpy(dtype=float, na_value=math.nan)[rows]
    ask = bars[ask_column].to_numpy(dtype=float, na_value=math.nan)[rows]
    return (bid + ask) / 2


def advance_atr(tr, period, previous, samples):
    # [D3] 使用函數庫的 SMA 種子，續值依規則單的 Wilder 算式更新。
    if previous is not None:
        return previous + (tr - previous) / period
    samples.append(tr)
    if len(samples) == period:
        value = float(rma(samples, period)[-1])
        samples.clear()
        return value
    return None


def update_supertrend(ctx, high, low, close_r, atr_value, multiplier, previous):
    # [D4] 軌道以原值計算，延伸軌道及翻向都比較取整後的價格。
    middle = (high + low) / 2
    distance = atr_value * multiplier
    raw_upper, raw_lower = middle + distance, middle - distance
    if not (math.isfinite(raw_upper) and math.isfinite(raw_lower)):
        return None
    raw_upper_r, raw_lower_r = ctx.round_price(raw_upper), ctx.round_price(raw_lower)
    upper, lower = raw_upper, raw_lower
    upper_r, lower_r = raw_upper_r, raw_lower_r
    direction = "short"

    if previous is not None and previous.trend is not None:
        prior = previous.trend
        if not (raw_upper_r < prior.upper_r or previous.mid_close_r > prior.upper_r):
            upper, upper_r = prior.upper, prior.upper_r
        if not (raw_lower_r > prior.lower_r or previous.mid_close_r < prior.lower_r):
            lower, lower_r = prior.lower, prior.lower_r

        direction = prior.direction
        if direction == "short" and close_r > upper_r:
            direction = "long"
        elif direction == "long" and close_r < lower_r:
            direction = "short"

    return SuperTrendValues(raw_upper, raw_lower, raw_upper_r, raw_lower_r,
                            upper, lower, upper_r, lower_r, direction)


def daily_pivots(bars, index):
    # [D5] [D6] 傳統日樞軸與三組壓力、支撐線。
    high = float(midpoint(bars, "bid_high", "ask_high", index))
    low = float(midpoint(bars, "bid_low", "ask_low", index))
    close = float(midpoint(bars, "bid_close", "ask_close", index))
    if not all(map(math.isfinite, (high, low, close))):
        return None

    pivot = (high + low + close) / (2 + 1)
    span = high - low
    levels = (pivot, 2 * pivot - low, pivot + span, high + 2 * (pivot - low),
              2 * pivot - high, pivot - span, low - 2 * (high - pivot))
    return levels if all(map(math.isfinite, levels)) else None


def hour_snapshot(hour, open_r, ema_r, suffix):
    pairs = [
        ("mid_open", hour.mid_open, open_r),
        ("mid_close", hour.mid_close, hour.mid_close_r),
        ("ema", hour.ema, ema_r),
    ]
    values = {f"st_atr{suffix}": hour.st_atr, f"stop_atr{suffix}": hour.stop_atr}
    trend = hour.trend
    if trend is not None:
        values[f"st_direction{suffix}"] = trend.direction
        pairs.extend((
            ("st_raw_upper", trend.raw_upper, trend.raw_upper_r),
            ("st_raw_lower", trend.raw_lower, trend.raw_lower_r),
            ("st_upper", trend.upper, trend.upper_r),
            ("st_lower", trend.lower, trend.lower_r),
        ))
    for name, raw, rounded in pairs:
        values[f"{name}{suffix}"] = raw
        values[f"{name}{suffix}_r"] = rounded
    return values


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if name not in RANGES:
                fixed = DEFAULTS[name]
                if isinstance(fixed, bool):
                    valid = value is fixed
                else:
                    valid = (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and value == fixed
                    )
                if not valid:
                    raise ValueError(f"{name} 固定為 {fixed}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            expected_type = int if isinstance(lower, int) and isinstance(upper, int) else (int, float)
            if isinstance(value, bool) or not isinstance(value, expected_type):
                raise ValueError(f"{name} 的參數型別不符，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間，收到 {value!r}")

        self.ema_period = values["ema_period"]
        self.st_atr_period = values["st_atr_period"]
        self.st_multiplier = values["st_multiplier"]
        self.stop_atr_period = values["stop_atr_period"]
        self.stop_atr_multiplier = values["stop_atr_multiplier"]
        self.reward_multiple = values["reward_multiple"]
        self.initial_hours = max(self.ema_period, self.st_atr_period, self.stop_atr_period)
        self.last_hour_close_time = None
        self.last_hour = None
        self.ema_samples = []
        self.st_atr_samples = []
        self.stop_atr_samples = []
        self.tr_previous_close = None

    def advance_ema(self, close, previous):
        # [D1] [D2] EMA 只依賴收盤，按連續有效收盤重新收集種子。
        if close is None:
            self.ema_samples.clear()
            return None
        if previous is not None and previous.ema is not None:
            alpha = 2 / (self.ema_period + 1)
            value = alpha * close + (1 - alpha) * previous.ema
            return value if math.isfinite(value) else None
        self.ema_samples.append(close)
        if len(self.ema_samples) == self.ema_period:
            value = float(ema(self.ema_samples, self.ema_period)[-1])
            self.ema_samples.clear()
            return value if math.isfinite(value) else None
        return None

    def advance_hour(self, ctx, open_time, mid_open, high, low, mid_close, previous):
        # [D1] 開盤缺值只影響實體判定，收盤缺值同時影響遞迴指標。
        opening = mid_open if math.isfinite(mid_open) else None
        close = mid_close if math.isfinite(mid_close) else None
        close_r = ctx.round_price(close) if close is not None else None
        ema_value = self.advance_ema(close, previous)

        # [D1] [D3] 高、低或收盤無效時，重置兩條 ATR 及其 SuperTrend。
        if close is None or not (math.isfinite(high) and math.isfinite(low)):
            self.tr_previous_close = None
            self.st_atr_samples.clear()
            self.stop_atr_samples.clear()
            return HourValues(open_time, opening, close, close_r, ema_value, None, None, None)

        # [D3] 重置後首根只用高低差，之後用已處理的前根收盤計算 TR。
        tr = high - low
        if self.tr_previous_close is not None:
            tr = max(tr, abs(high - self.tr_previous_close), abs(low - self.tr_previous_close))
        self.tr_previous_close = close

        previous_st_atr = previous.st_atr if previous is not None else None
        previous_stop_atr = previous.stop_atr if previous is not None else None
        st_atr = advance_atr(tr, self.st_atr_period, previous_st_atr, self.st_atr_samples)
        stop_atr = advance_atr(tr, self.stop_atr_period, previous_stop_atr, self.stop_atr_samples)
        trend = None
        if st_atr is not None:
            trend = update_supertrend(ctx, high, low, close_r, st_atr, self.st_multiplier, previous)
        return HourValues(open_time, opening, close, close_r, ema_value, st_atr, stop_atr, trend)

    def on_bar(self, ctx):
        # [D1] 引擎逐根判定 H1，只有首次需要回看歷史以初始化。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None
        count = self.initial_hours if self.last_hour_close_time is None else 1
        h1 = ctx.bars("H1", count)
        if len(h1) == 0:
            return None
        close_times = h1["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0
        if self.last_hour_close_time is not None:
            first_new = close_times.searchsorted(self.last_hour_close_time, side="right")
        if first_new == len(h1):
            return None

        rows = slice(first_new, None)
        open_times = h1["open_time"].to_numpy(dtype="datetime64[ns]")[rows]
        opens = midpoint(h1, "bid_open", "ask_open", rows)
        highs = midpoint(h1, "bid_high", "ask_high", rows)
        lows = midpoint(h1, "bid_low", "ask_low", rows)
        bid_closes = h1["bid_close"].to_numpy(dtype=float, na_value=math.nan)[rows]
        ask_closes = h1["ask_close"].to_numpy(dtype=float, na_value=math.nan)[rows]
        closes = (bid_closes + ask_closes) / 2
        for open_time, opening, high, low, close in zip(open_times, opens, highs, lows, closes):
            previous = self.last_hour
            self.last_hour = self.advance_hour(ctx, open_time, float(opening), float(high),
                                               float(low), float(close), previous)
        self.last_hour_close_time = close_times[-1]
        hour = self.last_hour

        # [E5] [S2] [X2] 持倉時保護價固定，全部出場由引擎觸發。
        if ctx.position is not None:
            return None
        # [D1] 所需輸入和線值均須可得。
        if (hour.mid_open is None or hour.mid_close is None or hour.ema is None
                or hour.trend is None or hour.stop_atr is None):
            return None

        # [F1] [F2] 用當前 H1 的 EMA 與 SuperTrend 過濾交易方向。
        round_price = ctx.round_price
        ema_r = round_price(hour.ema)
        close_r = hour.mid_close_r
        direction = hour.trend.direction
        if direction == "long" and close_r > ema_r:
            side = 1
        elif direction == "short" and close_r < ema_r:
            side = -1
        else:
            return None

        # [D6] 日線收盤在信號根開盤或之前才可用。
        daily = ctx.bars("D1", 2)
        if len(daily) == 0:
            return None
        daily_closes = daily["close_time"].to_numpy(dtype="datetime64[ns]")
        day_index = daily_closes.searchsorted(hour.open_time, side="right") - 1
        if day_index < 0:
            return None
        levels = daily_pivots(daily, day_index)
        if levels is None:
            return None

        # [E1] [E2] [E3] [E4] 實體兩端與同一條線比較，多線穿越合併成一次訊號。
        open_r = round_price(hour.mid_open)
        levels_r = tuple(round_price(level) for level in levels)
        if side == 1:
            crossed = any(open_r <= level < close_r for level in levels_r)
        else:
            crossed = any(close_r < level <= open_r for level in levels_r)
        if not crossed:
            return None

        # [S1] [S2] 以信號根收盤中間價和原值 ATR 確定初始止損。
        stop_distance = self.stop_atr_multiplier * hour.stop_atr
        if not math.isfinite(stop_distance) or stop_distance <= 0:
            return None
        stop = hour.mid_close - side * stop_distance

        # [X1] [X2] 取信號根同側可成交報價，以原值風險距離確定固定止盈。
        reference = float(ask_closes[-1] if side == 1 else bid_closes[-1])
        risk_distance = side * (reference - stop)
        if not math.isfinite(risk_distance) or risk_distance <= 0:
            return None
        target = reference + side * self.reward_multiple * risk_distance
        if not math.isfinite(target):
            return None

        indicators = hour_snapshot(hour, open_r, ema_r, "")
        indicators.update({
            "ema_seed": "sma",
            "atr_method": "wilder",
            "atr_seed": "sma",
            "tr_initial": "high_low",
            "st_initial_direction": "short",
            "stop_distance": stop_distance,
            "entry_reference": reference,
            "risk_distance": risk_distance,
        })
        for name, raw, rounded in zip(PIVOT_NAMES, levels, levels_r):
            indicators[name] = raw
            indicators[f"{name}_r"] = rounded

        if previous is not None:
            previous_open_r = round_price(previous.mid_open) if previous.mid_open is not None else None
            previous_ema_r = round_price(previous.ema) if previous.ema is not None else None
            indicators.update(hour_snapshot(previous, previous_open_r, previous_ema_r, "_prev"))
            previous_day = daily_closes.searchsorted(previous.open_time, side="right") - 1
            if previous_day >= 0:
                previous_levels = levels if previous_day == day_index else daily_pivots(daily, previous_day)
                if previous_levels is not None:
                    for name, value in zip(PIVOT_NAMES, previous_levels):
                        indicators[f"{name}_prev"] = value
                        indicators[f"{name}_prev_r"] = round_price(value)

        # [E5] [P1] 附上固定保護價，以平台基礎倉位全額市價開倉。
        return Open(direction, stop=stop, target=target, indicators=indicators, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
