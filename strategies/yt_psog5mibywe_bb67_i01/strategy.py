"""日線 50 EMA 同側 1-2-3 突破回踩與 H4 K 線組合。"""

from __future__ import annotations

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series, ema


DEFAULTS = {
    "ema_period": 50,
    "swing_side": 2,
    "break_atr_period": 14,
    "break_atr_mult": 0.10,
    "confirm_bars": 1,
    "long_wick_min": 2.0,
    "short_wick_max": 0.5,
    "stop_buffer": 20,
    "reward_risk": 2.0,
    "size_fraction": 1.0,
}
RANGES = {'ema_period': (40, 65), 'swing_side': (1, 3), 'break_atr_period': (10, 20), 'break_atr_mult': (0.05, 0.2), 'long_wick_min': (1.5, 3.0), 'short_wick_max': (0.25, 0.75), 'stop_buffer': (10, 30), 'reward_risk': (1.5, 2.5), 'size_fraction': (0.5, 1.0)}
EURUSD_POINT = float("0.0001")


class Price(NamedTuple):
    raw: float
    rounded: float


class Candle(NamedTuple):
    open_px: Price
    high: Price
    low: Price
    close: Price
    body_low: Price
    body_high: Price


class DailyBar(NamedTuple):
    close_time: object
    candle: Candle
    ema: Price


class Swing(NamedTuple):
    close_time: object
    level: Price
    zone_edge: Price
    ema_edge: Price
    ema: Price
    neighbors: tuple[Price, ...]


class Breakout(NamedTuple):
    direction: int
    bar: DailyBar
    previous: DailyBar
    swing: Swing
    atr: float
    threshold: Price
    zone_low: Price
    zone_high: Price


def price(ctx, value):
    # [D3] 缺值不進入取整函數，任一側缺值的大小比較均不成立。
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else np.nan)


def mid_prices(bars, start=0):
    # [D3] 每個欄位分別使用同根的 bid/ask 中間價。
    fields = ("open", "high", "low", "close")
    bid = {field: bars[f"bid_{field}"].to_numpy(dtype=float, na_value=np.nan)[start:]
           for field in fields}
    ask = {field: bars[f"ask_{field}"].to_numpy(dtype=float, na_value=np.nan)[start:]
           for field in fields}
    mid = {field: (bid[field] + ask[field]) / 2 for field in fields}
    return mid, bid["close"], ask["close"]


def candle_at(ctx, mid, index):
    # [D3] 實體邊緣用原值計算。
    open_px = mid["open"][index]
    close = mid["close"][index]
    return Candle(
        price(ctx, open_px), price(ctx, mid["high"][index]),
        price(ctx, mid["low"][index]), price(ctx, close),
        price(ctx, np.minimum(open_px, close)), price(ctx, np.maximum(open_px, close)),
    )


def ema_side(day):
    close_r, ema_r = day.candle.close.rounded, day.ema.rounded
    if close_r > ema_r:
        return 1
    if close_r < ema_r:
        return -1
    return 0


def candle_direction(candle):
    if candle.close.rounded > candle.open_px.rounded:
        return 1
    if candle.close.rounded < candle.open_px.rounded:
        return -1
    return 0


def touches(candle, breakout):
    # [E5] 形態根與區域的區間交集包含端點。
    return (candle.high.rounded >= breakout.zone_low.rounded
            and candle.low.rounded <= breakout.zone_high.rounded)


def engulfing(first, last, direction):
    # [E4] 異色實體包覆，至少一邊嚴格越過。
    if candle_direction(first) != -direction or candle_direction(last) != direction:
        return False
    last_low, first_low = last.body_low.rounded, first.body_low.rounded
    last_high, first_high = last.body_high.rounded, first.body_high.rounded
    return (last_low <= first_low and last_high >= first_high
            and (last_low < first_low or last_high > first_high))


def record_prices(snapshot, values):
    for name, (raw, rounded) in values.items():
        snapshot[name] = raw if isfinite(raw) else None
        snapshot[f"{name}_r"] = rounded if isfinite(rounded) else None


def record_candle(snapshot, candle, suffix):
    record_prices(snapshot, {
        f"{name}{suffix}": value
        for name, value in zip(("mid_open", "mid_high", "mid_low", "mid_close",
                                "body_low", "body_high"), candle)
    })


class Strategy:
    def __init__(self, **params):
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif (isinstance(value, (bool, np.bool_))
                  or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            if isinstance(value, (np.integer, np.floating)):
                value = value.item()
            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            self.params[name] = value

        self.swing_width = 2 * self.params["swing_side"] + 1
        self.daily_lookback = max(self.params["ema_period"] + self.swing_width,
                                  self.params["break_atr_period"] + 1)
        self.ema_alpha = 2 / (self.params["ema_period"] + 1)
        self.ema_seed_values = []
        self.atr_history = tuple(np.empty(0) for field in ("high", "low", "close"))
        self.daily_window = []
        self.latest_daily = None
        self.candidates = {1: None, -1: None}
        self.candidate_starts = {1: None, -1: None}
        self.breakout = None

    def next_ema(self, close):
        # [D1]
        # [D3] 每段有效收盤用庫函數的 SMA 種子，之後接續遞迴。
        if not isfinite(close):
            self.ema_seed_values.clear()
            return np.nan
        if self.latest_daily is not None and isfinite(self.latest_daily.ema.raw):
            return self.ema_alpha * close + (1 - self.ema_alpha) * self.latest_daily.ema.raw
        self.ema_seed_values.append(close)
        period = self.params["ema_period"]
        if len(self.ema_seed_values) < period:
            return np.nan
        value = ema(self.ema_seed_values, period)[-1]
        self.ema_seed_values.clear()
        return value

    def register_swings(self):
        # [D2]
        # [D4] 滿窗時才確認中心根。兩側分別檢查各自需要的價格。
        if len(self.daily_window) < self.swing_width:
            return
        side = self.params["swing_side"]
        center = self.daily_window[side]
        candle = center.candle
        neighbors = self.daily_window[:side] + self.daily_window[side + 1:]
        for direction, level, ema_edge, zone_edge, levels in (
            (1, candle.high, candle.body_low, candle.body_high,
             tuple(day.candle.high for day in neighbors)),
            (-1, candle.low, candle.body_high, candle.body_low,
             tuple(day.candle.low for day in neighbors)),
        ):
            # [D5] 候選起點包含突破收盤時刻。
            start = self.candidate_starts[direction]
            if start is not None and center.close_time < start:
                continue
            if not (direction * ema_edge.rounded > direction * center.ema.rounded
                    and all(direction * level.rounded > direction * other.rounded for other in levels)):
                continue
            previous = self.candidates[direction]
            if (previous is None or direction * level.rounded > direction * previous.level.rounded
                    or (level.rounded == previous.level.rounded and center.close_time > previous.close_time)):
                self.candidates[direction] = Swing(center.close_time, level, zone_edge,
                                                    ema_edge, center.ema, levels)

    def confirm_breakout(self, ctx, day, atr_value):
        # [D2]
        # [D5] 均線側決定本根可檢查的突破方向。
        direction = ema_side(day)
        swing = self.candidates.get(direction)
        if swing is None or not isfinite(atr_value):
            return
        close_r = day.candle.close.rounded
        threshold = price(ctx, swing.level.raw + direction * self.params["break_atr_mult"] * atr_value)
        if not (direction * close_r > direction * swing.level.rounded
                and direction * close_r >= direction * threshold.rounded):
            return

        # [D6]
        # [D7] 由被突破的候選根極值與實體邊緣重建區域。
        zone_low, zone_high = ((swing.zone_edge, swing.level) if direction == 1
                               else (swing.level, swing.zone_edge))
        # [D5] 首次確認或反轉時，兩側候選從新突破時刻開始。
        if self.breakout is None or self.breakout.direction != direction:
            self.candidates[-direction] = None
            self.candidate_starts[-direction] = day.close_time
        self.breakout = Breakout(direction, day, self.latest_daily, swing,
                                 float(atr_value), threshold, zone_low, zone_high)
        self.candidates[direction] = None
        self.candidate_starts[direction] = day.close_time

    def update_daily(self, ctx):
        # [D5] 初始化後只轉換並處理新增的 D1，額外一根用於辨認重疊。
        seen = self.latest_daily
        count = self.daily_lookback if seen is None else 2
        while True:
            bars = ctx.bars("D1", count)
            if len(bars) == 0:
                return
            times = bars["close_time"].to_numpy()
            if seen is None or len(times) < count or times[0] <= seen.close_time:
                break
            count *= 2
        start = 0 if seen is None else times.searchsorted(seen.close_time, side="right")
        if start == len(times):
            return

        mid, _, _ = mid_prices(bars, start)
        # [D3] ATR 保留前收盤和滾動窗口所需的原始資料。
        period = self.params["break_atr_period"]
        history = tuple(np.concatenate((previous, mid[field]))
                        for field, previous in zip(("high", "low", "close"), self.atr_history))
        atr_values = atr_series(*history, period, method="sma")[-len(mid["close"]):]
        self.atr_history = tuple(values[-period:].copy() for values in history)
        for index, (close_time, atr_value) in enumerate(zip(times[start:], atr_values)):
            candle = candle_at(ctx, mid, index)
            day = DailyBar(close_time, candle, price(ctx, self.next_ema(candle.close.raw)))
            self.daily_window.append(day)
            if len(self.daily_window) > self.swing_width:
                del self.daily_window[0]
            self.register_swings()
            self.confirm_breakout(ctx, day, atr_value)
            self.latest_daily = day

    def on_bar(self, ctx):
        self.update_daily(ctx)
        # [F1] 方向只隨已確認的突破更新。
        breakout = self.breakout
        if breakout is None:
            return None
        direction = breakout.direction
        # [F2]
        # [X3] 持倉交由引擎按初始止損、止盈處理。
        if ctx.position is not None or ema_side(self.latest_daily) != direction:
            return None

        # [D1]
        # [E1]
        # [E6] 只在確認根收盤判定，所需組合含一根或兩根形態線。
        confirm_bars = self.params["confirm_bars"]
        bars = ctx.bars("H4", confirm_bars + 2)
        if len(bars) <= confirm_bars:
            return None
        close_times = bars["close_time"].to_numpy()
        if close_times[-1] != ctx.now:
            return None
        open_times = bars["open_time"].to_numpy()
        last_index = -1 - confirm_bars
        breakout_time = breakout.bar.close_time
        # [E5] 確認根和形態末根須在突破收盤時刻或之後開盤。
        if not (open_times[-1] >= breakout_time and open_times[last_index] >= breakout_time):
            return None

        mid, bid_close, ask_close = mid_prices(bars)
        current = candle_at(ctx, mid, -1)
        # [E2]
        # [E3] 固定一根確認線，收盤與開盤須嚴格同向。
        if candle_direction(current) != direction:
            return None

        last = candle_at(ctx, mid, last_index)
        first_index = last_index - 1
        first = candle_at(ctx, mid, first_index) if len(bars) >= -first_index else None
        last_touches = touches(last, breakout)
        # [E4]
        # [E5] 兩種形態都成立時，吞沒優先。
        use_engulfing = (first is not None and open_times[first_index] >= breakout_time
                         and (last_touches or touches(first, breakout))
                         and engulfing(first, last, direction))
        body = price(ctx, last.body_high.raw - last.body_low.raw)
        upper = price(ctx, last.high.raw - last.body_high.raw)
        lower = price(ctx, last.body_low.raw - last.low.raw)
        min_wick = price(ctx, self.params["long_wick_min"] * body.raw)
        max_wick = price(ctx, self.params["short_wick_max"] * body.raw)
        main_wick, other_wick = (lower, upper) if direction == 1 else (upper, lower)
        if not use_engulfing and not (last_touches and body.rounded > 0
                                     and main_wick.rounded >= min_wick.rounded
                                     and other_wick.rounded <= max_wick.rounded):
            return None

        # [S1]
        # [S2] 只用獲選形態根的原始極值，送出的止損保留原值。
        pattern = (first, last) if use_engulfing else (last,)
        if direction == 1:
            extreme = np.min([bar.low.raw for bar in pattern])
            entry_quotes = ask_close
        else:
            extreme = np.max([bar.high.raw for bar in pattern])
            entry_quotes = bid_close
        entry_quote = price(ctx, entry_quotes[-1])
        distance = self.params["stop_buffer"] * EURUSD_POINT
        stop = price(ctx, extreme - direction * distance)
        if not direction * stop.rounded < direction * entry_quote.rounded:
            return None

        # [X1]
        # [X2] 用信號收盤的入場側報價計算固定止盈，保留原值。
        risk = direction * (entry_quote.raw - stop.raw)
        target = entry_quote.raw + direction * self.params["reward_risk"] * risk

        swing = breakout.swing
        daily_prev = self.daily_window[-2]
        snapshot = {
            "ema_seed": "sma",
            "atr_method": "sma",
            "pattern": "engulfing" if use_engulfing else ("hammer" if direction == 1 else "shooting_star"),
            "signal_open_time": str(open_times[-1]),
            "signal_close_time": str(close_times[-1]),
            "pattern_last_open_time": str(open_times[last_index]),
            "breakout_close_time": str(breakout_time),
            "swing_close_time": str(swing.close_time),
            "breakout_atr": breakout.atr,
        }
        record_candle(snapshot, current, "")
        record_candle(snapshot, last, "_prev")
        if first is not None:
            record_candle(snapshot, first, "_pattern_first")
            snapshot["pattern_first_open_time"] = str(open_times[first_index])
        record_prices(snapshot, {
            "daily_close": self.latest_daily.candle.close,
            "daily_close_prev": daily_prev.candle.close,
            "daily_ema": self.latest_daily.ema,
            "daily_ema_prev": daily_prev.ema,
            "breakout_close": breakout.bar.candle.close,
            "breakout_close_prev": breakout.previous.candle.close,
            "breakout_ema": breakout.bar.ema,
            "breakout_ema_prev": breakout.previous.ema,
            "breakout_threshold": breakout.threshold,
            "swing_level": swing.level,
            "swing_ema_edge": swing.ema_edge,
            "swing_ema": swing.ema,
            "zone_low": breakout.zone_low,
            "zone_high": breakout.zone_high,
            "body_prev": body,
            "upper_wick_prev": upper,
            "lower_wick_prev": lower,
            "min_wick_prev": min_wick,
            "max_wick_prev": max_wick,
            "entry_quote": entry_quote,
            "entry_quote_prev": price(ctx, entry_quotes[last_index]),
            "stop": stop,
        })
        record_prices(snapshot, {f"swing_neighbor_{index}": value
                                 for index, value in enumerate(swing.neighbors)})
        # [E6]
        # [P1] 引擎按基礎倉位及固定比例執行市價指令。
        return Open("long" if direction == 1 else "short", stop=stop.raw, target=target,
                    size_factor=self.params["size_fraction"], indicators=snapshot)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
