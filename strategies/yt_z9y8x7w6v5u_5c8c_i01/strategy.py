"""EURUSD M5 VWAP 均價線回撤反轉策略。"""
from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series


DEFAULTS = {
    "anchor_hour": 17,
    "atr_period": 14,
    "push_atr_mult": 3.0,
    "touch_band": 5,
    "pin_wick_ratio": 0.6,
    "stop_buffer": 1,
    "tp_rr": 2.0,
}
RANGES = {
    "atr_period": (7, 30),
    "push_atr_mult": (2.0, 5.0),
    "touch_band": (0, 10),
    "pin_wick_ratio": (0.5, 0.8),
    "stop_buffer": (1, 3),
    "tp_rr": (2.0, 3.0),
}

INTEGER_PARAMS = ("anchor_hour", "atr_period", "touch_band", "stop_buffer")
SESSION_ZONE = "America/New_York"
MAX_SESSION_BARS = 300
TYPICAL_PRICE_DIVISOR = 3
POINT_PRICE = 0.0001
QUOTE_SCALE = 100_000
POINT_TICKS = int(POINT_PRICE * QUOTE_SCALE)
DECIMAL_BASE = 10


class Prices(NamedTuple):
    open_px: float | None
    high: float | None
    low: float | None
    close: float | None
    vwap: float | None
    atr: float | None


PRICE_NAMES = ("mid_open", "mid_high", "mid_low", "mid_close", "vwap", "atr")


class Candle(NamedTuple):
    close_time: np.datetime64
    raw: Prices
    rounded: Prices
    volume: float
    cumulative_volume: float
    bid_low: float
    ask_high: float
    bid_close: float
    ask_close: float


def decimal_ratio(value):
    """用參數的十進制表示建立分數，供門檻比較。"""
    whole, _, fractional = str(value).partition(".")
    return int(whole + fractional), DECIMAL_BASE ** len(fractional)


def quote_ticks(rounded_price):
    # 輸入已由 ctx.round_price 取整。轉為整數報價單位時吸收浮點表示誤差。
    scaled = rounded_price * QUOTE_SCALE
    return int(scaled + 0.5) if scaled >= 0 else int(scaled - 0.5)


def finite_value(value):
    return float(value) if math.isfinite(value) else None


class Strategy:
    title = "VWAP 均價線回撤反轉策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if (isinstance(value, (bool, np.bool_, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數字")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            elif value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            if name in INTEGER_PARAMS:
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.anchor_offset = np.timedelta64(values["anchor_hour"], "h")
        self.atr_period = values["atr_period"]
        self.history_bars = MAX_SESSION_BARS + self.atr_period + 1
        self.push_numerator, self.push_denominator = decimal_ratio(values["push_atr_mult"])
        self.touch_ticks = values["touch_band"] * POINT_TICKS
        self.pin_numerator, self.pin_denominator = decimal_ratio(values["pin_wick_ratio"])
        self.stop_offset = values["stop_buffer"] * POINT_PRICE
        self.tp_rr = values["tp_rr"]
        self.session_day = None
        self.cumulative_volume = 0.0
        self.cumulative_weighted_price = 0.0
        self.previous = None
        self.push_bar = None
        self.push_direction = 0
        self.first_touch = None

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M5":
            return None
        bars = ctx.bars("M5", self.history_bars)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first = 0 if self.previous is None else close_times.searchsorted(self.previous.close_time, side="right")
        if first == len(close_times):
            return None

        # [D1] 以紐約本地鐘面時間歸日，保留夏令時間切換時的 17 點日界。
        local_open = bars["open_time"].iloc[first:].dt.tz_convert(SESSION_ZONE).dt.tz_localize(None)
        days = (local_open.to_numpy(dtype="datetime64[h]") - self.anchor_offset).astype("datetime64[D]")
        volumes = bars["volume"].to_numpy()[first:]
        mid_open = (bars["bid_open"].to_numpy()[first:] + bars["ask_open"].to_numpy()[first:]) / 2

        # [D2] 只為新 K 線計算 ATR，另取所需的前收盤價與 TR 窗口。
        atr_start = max(0, first - self.atr_period)
        bid_low = bars["bid_low"].to_numpy()[atr_start:]
        ask_high = bars["ask_high"].to_numpy()[atr_start:]
        bid_close = bars["bid_close"].to_numpy()[atr_start:]
        ask_close = bars["ask_close"].to_numpy()[atr_start:]
        mid_high = (bars["bid_high"].to_numpy()[atr_start:] + ask_high) / 2
        mid_low = (bid_low + bars["ask_low"].to_numpy()[atr_start:]) / 2
        mid_close = (bid_close + ask_close) / 2
        atr_values = atr_series(mid_high, mid_low, mid_close, self.atr_period, method="sma")

        signal_time = ctx.now.to_datetime64()
        round_price = ctx.round_price
        instruction = None
        for offset, day in enumerate(days):
            index = first + offset
            atr_index = index - atr_start
            if day != self.session_day:  # [D1] [D4]
                self.session_day = day
                self.cumulative_volume = 0.0
                self.cumulative_weighted_price = 0.0
                self.push_bar = None
                self.push_direction = 0
                self.first_touch = None

            high = mid_high[atr_index]
            low = mid_low[atr_index]
            close_px = mid_close[atr_index]
            volume = float(volumes[offset])
            # [D1] 直接使用資料來源提供的 volume 作權重。
            typical_price = (high + low + close_px) / TYPICAL_PRICE_DIVISOR
            self.cumulative_volume += volume
            self.cumulative_weighted_price += typical_price * volume
            vwap = None
            if self.cumulative_volume > 0:  # [F2]
                vwap = finite_value(self.cumulative_weighted_price / self.cumulative_volume)

            raw = Prices(finite_value(mid_open[offset]), finite_value(high), finite_value(low),
                         finite_value(close_px), vwap, finite_value(atr_values[atr_index]))
            rounded = Prices(*(None if value is None else round_price(value) for value in raw))
            candle = Candle(close_times[index], raw, rounded, volume, self.cumulative_volume,
                            float(bid_low[atr_index]), float(ask_high[atr_index]),
                            float(bid_close[atr_index]), float(ask_close[atr_index]))

            is_signal_bar = candle.close_time == signal_time  # [E6]
            can_enter = is_signal_bar and ctx.position is None  # [S3] [X2]
            entry = self.advance(candle, can_enter)
            if entry is not None:
                instruction = entry
        return instruction

    def push_values(self, bar):
        # [D3] 價差以整數報價單位表示，ATR 門檻保留十進制乘積的精度。
        rounded = bar.rounded
        if rounded.close is None or rounded.vwap is None or rounded.atr is None:
            return None, None
        gap = quote_ticks(rounded.close) - quote_ticks(rounded.vwap)
        threshold_numerator = quote_ticks(rounded.atr) * self.push_numerator
        return gap, threshold_numerator

    def touch_level(self, bar, direction):
        # [D4] 回傳取整 VWAP 加減點數後的報價單位數。
        if bar.rounded.vwap is None:
            return None
        return quote_ticks(bar.rounded.vwap) + direction * self.touch_ticks

    def advance(self, candle, can_enter):
        previous = self.previous
        self.previous = candle
        push = self.push_bar
        direction = self.push_direction
        touch = self.first_touch

        # [D4] 先用 c 之前的 j* 判定觸及，再登記 c 對後續 K 線的影響。
        if push is not None and touch is None:
            level = self.touch_level(candle, direction)
            edge = candle.rounded.low if direction == 1 else candle.rounded.high
            if level is not None and edge is not None and direction * quote_ticks(edge) <= direction * level:
                touch = candle
                self.first_touch = touch

        gap, threshold_numerator = self.push_values(candle)
        if gap is not None and gap != 0 and abs(gap) * self.push_denominator >= threshold_numerator:  # [D3]
            self.push_direction = 1 if gap > 0 else -1
            self.push_bar = candle  # [D4]
            self.first_touch = None

        if not can_enter or touch is None or (touch is not candle and touch is not previous):  # [E3]
            return None
        if candle.rounded.vwap is None or candle.rounded.close is None:  # [F2]
            return None
        if direction == 1:  # [E1]
            if candle.rounded.close <= candle.rounded.vwap:  # [F1]
                return None
        else:  # [E2]
            if candle.rounded.close >= candle.rounded.vwap:  # [F1]
                return None

        pin, amplitude, wick = self.pin_bar(candle.rounded, direction)  # [D5]
        engulf = self.engulfing(candle, previous, direction)  # [D6]
        if not (pin or engulf):  # [E4] [E5]
            return None
        return self.entry_order(candle, previous, push, touch, direction, pin, engulf, amplitude, wick)

    def pin_bar(self, price, direction):
        # [D5] 從已取整的 OHLC 算振幅與影線，精確比較影線比例。
        if any(value is None for value in (price.open_px, price.high, price.low, price.close)):
            return False, None, None
        high, low = quote_ticks(price.high), quote_ticks(price.low)
        amplitude = high - low
        if amplitude <= 0:
            return False, amplitude, None
        opening, closing = quote_ticks(price.open_px), quote_ticks(price.close)
        wick = min(opening, closing) - low if direction == 1 else high - max(opening, closing)
        return wick * self.pin_denominator >= amplitude * self.pin_numerator, amplitude, wick

    def engulfing(self, candle, previous, direction):
        # [D6] 兩根取整後的開收盤決定實體方向，包覆邊界可以相等。
        if previous is None:
            return False
        current = candle.rounded
        prior = previous.rounded
        if any(value is None for value in (current.open_px, current.close, prior.open_px, prior.close)):
            return False
        if direction == 1:
            return (prior.close < prior.open_px and current.close > current.open_px
                    and current.open_px <= prior.close and current.close >= prior.open_px)
        return (prior.close > prior.open_px and current.close < current.open_px
                and current.open_px >= prior.close and current.close <= prior.open_px)

    def entry_order(self, candle, previous, push, touch, direction, pin, engulf, amplitude, wick):
        # [D7] Pin Bar 優先使用自己的極值，僅吞沒成立時加入前一根。
        if direction == 1:
            extreme = candle.bid_low if pin else min(candle.bid_low, previous.bid_low)
            reference = candle.ask_close
            side = "long"
        else:
            extreme = candle.ask_high if pin else max(candle.ask_high, previous.ask_high)
            reference = candle.bid_close
            side = "short"
        if not math.isfinite(extreme) or not math.isfinite(reference):
            return None
        stop = extreme - direction * self.stop_offset  # [S1] [S2]
        risk = abs(reference - stop)
        target = reference + direction * self.tp_rr * risk  # [X1]

        indicators = {
            "atr_method": "sma",
            "vwap_weight": "source_volume",
            "pin_bar": pin,
            "engulfing": engulf,
            "pin_range": None if amplitude is None else amplitude / QUOTE_SCALE,
            "pin_wick": None if wick is None else wick / QUOTE_SCALE,
            "pin_threshold": (None if wick is None else
                              amplitude * self.pin_numerator / (QUOTE_SCALE * self.pin_denominator)),
            "push_direction": side,
            "rejection_extreme": extreme,
            "stop_buffer_price": self.stop_offset,
            "entry_reference": reference,
            "risk_distance": risk,
            "stop_price": stop,
            "target_price": target,
        }
        for suffix, bar in (("", candle), ("_prev", previous), ("_push", push), ("_touch", touch)):
            if bar is None:
                continue
            for name, raw, rounded in zip(PRICE_NAMES, bar.raw, bar.rounded):
                indicators[f"{name}{suffix}"] = raw
                indicators[f"{name}{suffix}_r"] = rounded
            indicators[f"close_time{suffix}"] = str(np.datetime_as_string(bar.close_time, timezone="UTC"))
            indicators[f"volume{suffix}"] = bar.volume
            indicators[f"cumulative_volume{suffix}"] = bar.cumulative_volume
            indicators[f"bid_low{suffix}"] = finite_value(bar.bid_low)
            indicators[f"ask_high{suffix}"] = finite_value(bar.ask_high)
            gap, threshold_numerator = self.push_values(bar)
            if gap is not None:
                indicators[f"push_gap{suffix}"] = gap / QUOTE_SCALE
                indicators[f"push_threshold{suffix}"] = threshold_numerator / (QUOTE_SCALE * self.push_denominator)
            touch_level = self.touch_level(bar, direction)
            if touch_level is not None:
                indicators[f"touch_level{suffix}_r"] = touch_level / QUOTE_SCALE

        # [E6] 一條市價開倉指令。 [P1] 使用 Open 的預設倉位比例。
        return Open(side, stop=stop, target=target, indicators=indicators)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
