"""日線均線與價格結構定向的 H4 價值區回踩策略。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, Open
from fx.indicators import atr_series, sma


DEFAULTS = {
    "trend_period": 200,
    "value_period": 50,
    "atr_period": 14,
    "zone_atr_mult": 0.5,
    "swing_span": 2,
    "swing_lookback": 60,
    "respect_lookback": 20,
    "respect_count": 2,
    "entry_max_atr": 1.0,
    "stop_buffer_atr": 1.0,
    "trail_period": 50,
    "size_factor": 1.0,
}

# [X2] 參數表的短檔 20、中檔 50 至 100、長檔 200。
TRAIL_SHORT = DEFAULTS["respect_lookback"]
TRAIL_MEDIUM_MIN = DEFAULTS["trail_period"]
TRAIL_MEDIUM_MAX = 2 * TRAIL_MEDIUM_MIN
TRAIL_LONG = DEFAULTS["trend_period"]


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Zone:
    lower: Price
    upper: Price


@dataclass(frozen=True)
class Swing:
    left_time: np.datetime64
    center: Price
    window: tuple[Price, ...]


@dataclass(frozen=True)
class H4Bar:
    time: np.datetime64
    high: Price
    low: Price
    close: Price
    average: Price
    atr: Price
    zone: Zone | None
    touched: bool | None
    respect: int


@dataclass(frozen=True)
class EntryTest:
    name: str
    zone: Zone
    limit: Price
    accepted: bool


def price(ctx, value):
    # [D1] 缺值不可比較，其餘價格沿用引擎取整。
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else np.nan)


def midpoint(bars, field):
    # [D1]
    return (bars[f"bid_{field}"].to_numpy() + bars[f"ask_{field}"].to_numpy()) * 0.5


def available_sma(values, period):
    # [D2] 缺值只影響包含它的窗口。指標庫的 SMA 使用累計和。
    valid = np.isfinite(values)
    if valid.all():
        return sma(values, period)
    averages = sma(np.where(valid, values, 0), period)
    return np.where(sma(valid, period) == 1, averages, np.nan)


def make_zone(ctx, center, volatility, multiplier):
    # [D2] 建區需要取整後大於零的 ATR。
    # [D4] 區間上下界用原值計算。
    if not isfinite(center.raw) or not volatility.rounded > 0:
        return None
    width = multiplier * volatility.raw
    return Zone(price(ctx, center.raw - width), price(ctx, center.raw + width))


def touched_zone(high, low, zone):
    # [D4]
    if zone is None or not (isfinite(high.raw) and isfinite(low.raw)):
        return None
    return high.rounded >= zone.lower.rounded and low.rounded <= zone.upper.rounded


def rejects_zone(direction, current, previous, zone):
    # [D4]
    if direction == 1:
        return current.rounded > zone.upper.rounded and previous.rounded > zone.upper.rounded
    return current.rounded < zone.lower.rounded and previous.rounded < zone.lower.rounded


def latest_swing(ctx, values, times, start, span, compare):
    # [D3] start 是首個新確認窗口的左端。中心及兩側以取整價比較。
    raw = values[start:]
    prices = [price(ctx, value) for value in raw]
    windows = sliding_window_view(np.asarray([item.rounded for item in prices]), 2 * span + 1)
    centers = windows[:, span:span + 1]
    matches = np.flatnonzero(
        compare(centers, windows[:, :span]).all(axis=1)
        & compare(centers, windows[:, span + 1:]).all(axis=1)
    )
    if not len(matches):
        return None
    left = matches[-1]
    return Swing(times[start + left], prices[left + span], tuple(prices[left:left + 2 * span + 1]))


def test_entry(ctx, name, direction, current, previous, zone, max_atr):
    # [E1] 觸區後，前收及當收都須在信號區同一側。
    rejected = touched_zone(current.high, current.low, zone) and rejects_zone(
        direction, current.close, previous.close, zone
    )
    # [E3] 以原值計算距離門檻，再取整比較。
    distance = max_atr * current.atr.raw
    if direction == 1:
        limit = price(ctx, zone.upper.raw + distance)
        within_limit = current.close.rounded <= limit.rounded
    else:
        limit = price(ctx, zone.lower.raw - distance)
        within_limit = current.close.rounded >= limit.rounded
    return EntryTest(name, zone, limit, bool(rejected and within_limit))


def price_snapshot(values):
    result = {}
    for name, value in values.items():
        available = value is not None and isfinite(value.raw)
        result[name] = value.raw if available else None
        result[f"{name}_r"] = value.rounded if available else None
    return result


def zone_values(name, zone):
    return {
        f"{name}_lower": zone.lower if zone is not None else None,
        f"{name}_upper": zone.upper if zone is not None else None,
    }


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        configured = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = configured[name]
            integer = isinstance(value, (int, np.integer)) and not isinstance(value, (bool, np.timedelta64))
            if name == "trail_period":
                if not integer or not (
                    value in (TRAIL_SHORT, TRAIL_LONG) or TRAIL_MEDIUM_MIN <= value <= TRAIL_MEDIUM_MAX
                ):
                    raise ValueError("trail_period 只接受整數 20、50 至 100 或 200")
                configured[name] = int(value)
            else:
                numeric = integer or isinstance(value, (float, np.floating))
                if not numeric or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                configured[name] = default

        self.params = configured
        self.daily_window = max(configured["trend_period"], configured["swing_lookback"])
        self.h4_window = max(
            configured["value_period"] + configured["respect_lookback"] + 1,
            configured["atr_period"] + configured["respect_lookback"] + 2,
            configured["trail_period"],
        )
        self.h4_history = []
        self.respect_counts = {1: 0, -1: 0, 0: 0}
        self.trail = None
        self.trail_prev = None
        self.daily_time = None
        self.daily_close = None
        self.daily_close_prev = None
        self.daily_average = None
        self.daily_average_prev = None
        self.support = None
        self.resistance = None

    def update_h4(self, ctx, bars):
        # [D1] 閘口已按收盤時刻交付 K 線。只為新增的根計算指標與事件。
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0
        if self.h4_history:
            start = times.searchsorted(self.h4_history[-1].time, side="right")
            if start == len(times):
                return
            if start == 0:
                self.h4_history.clear()
                self.respect_counts = {1: 0, -1: 0, 0: 0}

        p = self.params
        close = midpoint(bars, "close")
        high = midpoint(bars, "high")
        low = midpoint(bars, "low")
        begin = max(0, start - max(p["value_period"] - 1, p["atr_period"]))
        # [D2]
        averages = available_sma(close[begin:], p["value_period"])
        volatilities = atr_series(high[begin:], low[begin:], close[begin:], p["atr_period"], method="sma")

        # [D5] 保留歷史事件、事件的前根及當根。計數只包含當根之前的事件。
        history = self.h4_history
        capacity = p["respect_lookback"] + 2
        for index in range(start, len(times)):
            high_px, low_px, close_px = price(ctx, high[index]), price(ctx, low[index]), price(ctx, close[index])
            average = price(ctx, averages[index - begin])
            volatility = price(ctx, volatilities[index - begin])
            zone = make_zone(ctx, average, volatility, p["zone_atr_mult"])
            touched = touched_zone(high_px, low_px, zone)
            respect = 0
            if history:
                prior = history[-1]
                if touched and prior.touched is False:
                    if rejects_zone(1, close_px, prior.close, zone):
                        respect = 1
                    elif rejects_zone(-1, close_px, prior.close, zone):
                        respect = -1
                self.respect_counts[prior.respect] += 1
            if len(history) == capacity:
                self.respect_counts[history[1].respect] -= 1
                del history[0]
            history.append(H4Bar(times[index], high_px, low_px, close_px, average, volatility, zone, touched, respect))

        # [X2] 以指定週期計出場均線。前根均線供快照核對。
        if p["trail_period"] == p["value_period"]:
            self.trail = history[-1].average
            self.trail_prev = history[-2].average if len(history) > 1 else None
        else:
            trail = available_sma(close[-p["trail_period"] - 1:], p["trail_period"])
            self.trail_prev = price(ctx, trail[-2]) if len(close) > p["trail_period"] else (
                self.trail if start > 0 and len(times) - start == 1 else None
            )
            self.trail = price(ctx, trail[-1])

    def update_daily(self, ctx):
        # [D1] 閘口包含與 H4 同時收盤的日線。
        bars = ctx.bars("D1", self.daily_window)
        if not len(bars):
            return
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if times[-1] == self.daily_time:
            return

        p = self.params
        close = midpoint(bars, "close")
        self.daily_close = price(ctx, close[-1])
        self.daily_close_prev = price(ctx, close[-2]) if len(close) > 1 else None
        self.daily_average_prev = self.daily_average if len(times) > 1 and times[-2] == self.daily_time else None
        # [D2]
        self.daily_average = price(ctx, available_sma(close[-p["trend_period"]:], p["trend_period"])[-1])

        # [D3] 只看上次日線之後收盤的右端。最新擺點過期時，更早的也已過期。
        window = times[-p["swing_lookback"]:]
        if self.support is not None and self.support.left_time < window[0]:
            self.support = None
        if self.resistance is not None and self.resistance.left_time < window[0]:
            self.resistance = None
        span = p["swing_span"]
        right = 2 * span
        if self.daily_time is not None:
            right = max(right, window.searchsorted(self.daily_time, side="right"))
        if right < len(window):
            start = right - 2 * span
            support = latest_swing(ctx, midpoint(bars, "low")[-len(window):], window, start, span, np.less)
            resistance = latest_swing(ctx, midpoint(bars, "high")[-len(window):], window, start, span, np.greater)
            if support is not None:
                self.support = support
            if resistance is not None:
                self.resistance = resistance
        self.daily_time = times[-1]

    def exit_signal(self, ctx, current, previous):
        # [X1] 以收盤越過出場均線作出場信號。
        # [X3] 自第一根能看到持倉的 H4 收盤起，判斷收盤所在側。
        held_long = ctx.position.direction == "long"
        exit_now = current.close.rounded < self.trail.rounded if held_long else current.close.rounded > self.trail.rounded
        if exit_now:
            snapshot = price_snapshot({
                "close": current.close,
                "close_prev": previous.close if previous is not None else None,
                "trail": self.trail,
                "trail_prev": self.trail_prev,
            })
            snapshot["sma_missing"] = "window_only"
            return Close("收盤越過出場均線", indicators=snapshot)
        return None

    def on_bar(self, ctx):
        # [D1]
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H4":
            return None
        h4 = ctx.bars("H4", self.h4_window)
        if not len(h4):
            return None
        self.update_h4(ctx, h4)
        current = self.h4_history[-1]
        previous = self.h4_history[-2] if len(self.h4_history) > 1 else None
        if ctx.position is not None:
            return self.exit_signal(ctx, current, previous)
        # [E4] 多單入場須空倉且無掛單。
        # [E5] 空單入場須空倉且無掛單。
        if ctx.order is not None or previous is None or not current.atr.rounded > 0:
            return None

        self.update_daily(ctx)
        if self.daily_average is None or not isfinite(self.daily_average.raw):
            return None

        # [F1] 先取得日線均線方向。
        daily_close, daily_average = self.daily_close.rounded, self.daily_average.rounded
        ma_direction = int(daily_close > daily_average) - int(daily_close < daily_average)
        # [F2] 結構觸區優先，兩側同時觸區時無方向。
        p = self.params
        width = p["zone_atr_mult"]
        support = make_zone(ctx, self.support.center, current.atr, width) if self.support is not None else None
        resistance = make_zone(ctx, self.resistance.center, current.atr, width) if self.resistance is not None else None
        at_support = bool(touched_zone(current.high, current.low, support))
        at_resistance = bool(touched_zone(current.high, current.low, resistance))
        if at_support and at_resistance:
            return None
        direction = (1 if at_support else -1) if at_support or at_resistance else ma_direction
        if direction == 0:
            return None

        # [E2] 逆均線或均線無向時，只檢查結構區。同向依共振、H4 均線的順序檢查。
        swing = self.support if direction == 1 else self.resistance
        structure = support if direction == 1 else resistance
        max_atr = p["entry_max_atr"]
        daily_zone = None
        overlap = None
        confluence_test = None
        chosen = None
        stop_zone = None
        if direction != ma_direction:
            chosen = test_entry(ctx, "structure", direction, current, previous, structure, max_atr)
            stop_zone = structure
        else:
            if structure is not None:
                daily_zone = make_zone(ctx, self.daily_average, current.atr, width)
                if daily_zone.lower.rounded <= swing.center.rounded <= daily_zone.upper.rounded:
                    overlap = Zone(
                        max(daily_zone.lower, structure.lower, key=lambda value: value.raw),
                        min(daily_zone.upper, structure.upper, key=lambda value: value.raw),
                    )
                    if overlap.lower.rounded <= overlap.upper.rounded:
                        confluence_test = test_entry(ctx, "confluence", direction, current, previous, overlap, max_atr)
                        if confluence_test.accepted:
                            chosen = confluence_test
                            # [S2] 共振止損用兩區外側邊界。
                            stop_zone = Zone(
                                min(daily_zone.lower, structure.lower, key=lambda value: value.raw),
                                max(daily_zone.upper, structure.upper, key=lambda value: value.raw),
                            )
            # [D5]
            if chosen is None and current.zone is not None and self.respect_counts[direction] >= p["respect_count"]:
                chosen = test_entry(ctx, "h4_average", direction, current, previous, current.zone, max_atr)
                stop_zone = current.zone
        if chosen is None or not chosen.accepted:
            return None

        # [S1] 止損設在價值區外並留出緩衝。
        # [S2] 以原值定價，後續維持初始止損。
        buffer = p["stop_buffer_atr"] * current.atr.raw
        stop = stop_zone.lower.raw - buffer if direction == 1 else stop_zone.upper.raw + buffer
        snapshot = self.entry_snapshot(current, previous, chosen, support, resistance, daily_zone, overlap, confluence_test)
        # [P1] 市價單按平台的基礎倉位比例執行。
        return Open("long" if direction == 1 else "short", stop=stop, indicators=snapshot, size_factor=p["size_factor"])

    def entry_snapshot(self, current, previous, chosen, support, resistance, daily_zone, overlap, confluence_test):
        result = price_snapshot({
            "high": current.high, "high_prev": previous.high,
            "low": current.low, "low_prev": previous.low,
            "close": current.close, "close_prev": previous.close,
            "atr": current.atr, "atr_prev": previous.atr,
            "value_sma": current.average, "value_sma_prev": previous.average,
            "daily_close": self.daily_close, "daily_close_prev": self.daily_close_prev,
            "daily_sma": self.daily_average, "daily_sma_prev": self.daily_average_prev,
            "support": self.support.center if self.support is not None else None,
            "resistance": self.resistance.center if self.resistance is not None else None,
            "entry_limit": chosen.limit,
            "confluence_limit": confluence_test.limit if confluence_test is not None else None,
            **zone_values("support_zone", support),
            **zone_values("resistance_zone", resistance),
            **zone_values("daily_zone", daily_zone),
            **zone_values("overlap", overlap),
            **zone_values("signal_zone", chosen.zone),
            **zone_values("value_zone", current.zone),
            "value_zone_lower_prev": previous.zone.lower if previous.zone is not None else None,
            "value_zone_upper_prev": previous.zone.upper if previous.zone is not None else None,
        })
        result["candidate"] = chosen.name
        result["sma_missing"] = "window_only"
        result["atr_method"] = "sma"
        for name, swing in (("support", self.support), ("resistance", self.resistance)):
            if swing is not None:
                result[f"{name}_window"] = [price_snapshot({"price": value}) for value in swing.window]
        if chosen.name == "h4_average":
            result["respect_long"] = self.respect_counts[1]
            result["respect_short"] = self.respect_counts[-1]
            result["respect_required"] = self.params["respect_count"]
            # 最早一根若落在計數窗口之外，供核對首個事件的前根觸區。
            result["respect_history"] = [
                {"close_time": str(bar.time), "respect": bar.respect, **price_snapshot({
                    "high": bar.high, "low": bar.low, "close": bar.close,
                    "atr": bar.atr, "value_sma": bar.average,
                    **zone_values("zone", bar.zone),
                })}
                for bar in self.h4_history[:-1]
            ]
        return result
