"""四步 SMC 流動性清掃與 CHoCH 確認策略。"""

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {"swing_span": 2, "stop_buffer": 0.1, "base_fraction": 1}
PIP_PRICE = float("0.0001")  # 規則單基本信息所定義的 EURUSD 點值


class Price(NamedTuple):
    rounded: float
    raw: float


class Candle(NamedTuple):
    open_time: int
    close_time: int
    high: Price
    low: Price
    close: Price
    bid_close: float
    ask_close: float


class Swing(NamedTuple):
    price: Price
    center: Candle
    confirmed: int
    neighbors: tuple


class Zone:
    def __init__(self, kind, lower, upper, origin, origin_prev, gap_start=None, swept=None):
        self.kind = kind
        self.lower = lower
        self.upper = upper
        self.origin = origin
        self.origin_prev = origin_prev
        self.gap_start = gap_start
        self.swept = swept
        self.touch = None


def quote(value, round_price):
    value = float(value)
    return Price(round_price(value) if isfinite(value) else value, value)


def new_candles(ctx, timeframe, structure, count):
    # [D1] 首次只將最後一根交給判定流程，之前各根只填充擺點窗口。
    frame = ctx.bars(timeframe, count)
    if len(frame) == 0:
        return ()
    ends = frame["close_time"].to_numpy(dtype="datetime64[ns]").view("int64")
    last_seen = structure.last_close
    if last_seen is None:
        start = 0
        first_new = len(ends) - 1
    elif ends[-1] <= last_seen:
        return ()
    else:
        start = int(ends.searchsorted(last_seen, side="right"))
        first_new = start

    opens = frame["open_time"].to_numpy(dtype="datetime64[ns]").view("int64")[start:]
    bid_high = frame["bid_high"].to_numpy()[start:]
    ask_high = frame["ask_high"].to_numpy()[start:]
    bid_low = frame["bid_low"].to_numpy()[start:]
    ask_low = frame["ask_low"].to_numpy()[start:]
    bid_close = frame["bid_close"].to_numpy()[start:]
    ask_close = frame["ask_close"].to_numpy()[start:]
    highs = (bid_high + ask_high) * 0.5
    lows = (bid_low + ask_low) * 0.5
    closes = (bid_close + ask_close) * 0.5
    round_price = ctx.round_price
    fresh = []
    for offset, close_time in enumerate(ends[start:]):
        candle = Candle(
            int(opens[offset]), int(close_time),
            quote(highs[offset], round_price), quote(lows[offset], round_price),
            quote(closes[offset], round_price),
            float(bid_close[offset]), float(ask_close[offset]),
        )
        if start + offset < first_new:
            structure.window.append(candle)
        else:
            fresh.append(candle)
    return fresh


class Structure:
    def __init__(self):
        self.window = []
        self.last_close = None
        self.high = None
        self.high_prev = None
        self.low = None
        self.low_prev = None
        self.direction = 0

    def advance(self, candle, span, count):
        # [D1]
        if len(self.window) == count:
            self.window.pop(0)
        self.window.append(candle)
        self.last_close = candle.close_time
        if len(self.window) < count:
            return None, None

        # [D2] 右側收齊才確認。擺點價位保留中央根原價。
        center = self.window[span]
        neighbors = self.window[:span] + self.window[span + 1:]
        high = low = None
        if all(center.high.rounded > other.high.rounded for other in neighbors):
            high = Swing(center.high, center, candle.close_time, tuple(neighbors))
            self.high_prev, self.high = self.high, high
        if all(center.low.rounded < other.low.rounded for other in neighbors):
            low = Swing(center.low, center, candle.close_time, tuple(neighbors))
            self.low_prev, self.low = self.low, low

        # [D3]
        if high is not None or low is not None:
            self.direction = 0
            if self.high_prev is not None and self.low_prev is not None:
                h, h_prev = self.high.price.rounded, self.high_prev.price.rounded
                l, l_prev = self.low.price.rounded, self.low_prev.price.rounded
                if h > h_prev and l > l_prev:
                    self.direction = 1
                elif h < h_prev and l < l_prev:
                    self.direction = -1
        return high, low


class Liquidity:
    def __init__(self, direction):
        self.direction = direction
        self.keys = []
        self.levels = []

    def first_above(self, key):
        left, right = 0, len(self.keys)
        while left < right:
            middle = (left + right) // 2
            if self.keys[middle] <= key:
                left = middle + 1
            else:
                right = middle
        return left

    def register(self, swing):
        # [X2] 高位按價位升序，低位按價位降序。同一取整價只保留最新確認者。
        key = self.direction * swing.price.rounded
        index = self.first_above(key)
        if index and self.keys[index - 1] == key:
            self.levels[index - 1] = swing
        else:
            self.keys.insert(index, key)
            self.levels.insert(index, swing)

    def consume(self, extreme, open_time):
        # [X2] 只檢查報價觸及的價位前綴。
        key = self.direction * extreme.rounded
        if not self.keys:
            return (), None
        if not self.keys[0] <= key:
            return (), self.levels[0]
        end = self.first_above(key)
        crossed = self.levels[:end]
        first_unreached = self.levels[end] if end < len(self.levels) else None
        waiting = [level for level in crossed if open_time < level.confirmed]
        self.keys[:end] = [self.direction * level.price.rounded for level in waiting]
        self.levels[:end] = waiting
        return crossed, first_unreached


def update_zone(zone, candle, direction):
    # [E2] [F3] 先查失效，再登記首次接觸。
    if zone is None or candle.open_time < zone.origin.close_time:
        return zone
    if direction == 1 and candle.close.rounded < zone.lower.rounded:
        return None
    if direction == -1 and candle.close.rounded > zone.upper.rounded:
        return None
    if (zone.touch is None and candle.low.rounded <= zone.upper.rounded
            and candle.high.rounded >= zone.lower.rounded):
        zone.touch = candle
    return zone


def eligible(zone, candle):
    # [E2]
    return zone is not None and zone.touch is not None and candle.close_time > zone.touch.close_time


def time_text(value):
    return str(np.datetime_as_string(np.datetime64(value, "ns"), timezone="UTC"))


def record_price(snapshot, name, price):
    snapshot[name] = price.raw
    snapshot[f"{name}_r"] = price.rounded


def record_candle(snapshot, prefix, candle, suffix=""):
    snapshot[f"{prefix}open_time{suffix}"] = time_text(candle.open_time)
    snapshot[f"{prefix}close_time{suffix}"] = time_text(candle.close_time)
    record_price(snapshot, f"{prefix}high{suffix}", candle.high)
    record_price(snapshot, f"{prefix}low{suffix}", candle.low)
    record_price(snapshot, f"{prefix}close{suffix}", candle.close)


def record_swing(snapshot, name, swing, high, suffix=""):
    record_price(snapshot, f"{name}{suffix}", swing.price)
    snapshot[f"{name}_center_time{suffix}"] = time_text(swing.center.open_time)
    snapshot[f"{name}_confirmed_time{suffix}"] = time_text(swing.confirmed)
    for index, candle in enumerate(swing.neighbors):
        neighbor = candle.high if high else candle.low
        record_price(snapshot, f"{name}_neighbor_{index}{suffix}", neighbor)


def record_structure(snapshot, prefix, structure):
    record_swing(snapshot, f"{prefix}_high", structure.high, True)
    record_swing(snapshot, f"{prefix}_high", structure.high_prev, True, "_prev")
    record_swing(snapshot, f"{prefix}_low", structure.low, False)
    record_swing(snapshot, f"{prefix}_low", structure.low_prev, False, "_prev")


def record_zone(snapshot, zone):
    if zone is None:
        return
    prefix = f"{zone.kind}_"
    record_price(snapshot, f"{prefix}lower", zone.lower)
    record_price(snapshot, f"{prefix}upper", zone.upper)
    record_candle(snapshot, prefix, zone.origin)
    record_candle(snapshot, prefix, zone.origin_prev, "_prev")
    if zone.touch is not None:
        record_candle(snapshot, f"{prefix}touch_", zone.touch)
    if zone.gap_start is not None:
        record_candle(snapshot, f"{prefix}start_", zone.gap_start)
    else:
        record_price(snapshot, f"{prefix}reference", zone.swept.price)
        snapshot[f"{prefix}reference_confirmed_time"] = time_text(zone.swept.confirmed)


def record_liquidity(snapshot, side, comparison):
    crossed, first_unreached = comparison
    for rank, candidate in enumerate(crossed):
        name = f"liquidity_{side}_crossed_{rank}"
        record_price(snapshot, name, candidate.price)
        snapshot[f"{name}_confirmed_time"] = time_text(candidate.confirmed)
    if first_unreached is not None:
        record_price(snapshot, f"liquidity_{side}_unreached", first_unreached.price)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 的固定值為 {DEFAULTS[name]}")

        self.span = DEFAULTS["swing_span"]
        self.count = 2 * self.span + 1
        self.stop_offset = DEFAULTS["stop_buffer"] * PIP_PRICE
        self.fraction = DEFAULTS["base_fraction"]
        self.m15 = Structure()
        self.m1 = Structure()
        self.high_targets = Liquidity(1)
        self.low_targets = Liquidity(-1)
        self.sweep_zone = None
        self.gap_zone = None
        self.low_after_high = None
        self.high_after_low = None

    def advance_m15(self, candle):
        old_direction = self.m15.direction
        old_high, old_low = self.m15.high, self.m15.low
        previous = self.m15.window[-1] if self.m15.window else None
        high, low = self.m15.advance(candle, self.span, self.count)
        # [X2]
        if high is not None:
            self.high_targets.register(high)
        if low is not None:
            self.low_targets.register(low)

        # [F1] [F2] [E1] [E2]
        direction = self.m15.direction
        if direction != old_direction:
            self.sweep_zone = self.gap_zone = None
        if direction == 0:
            return

        # [D4] [D5] 用本根 M15 開盤時已確認的擺點作為清掃基準。
        if direction == 1 and old_low is not None:
            if candle.low.rounded < old_low.price.rounded < candle.close.rounded:
                self.sweep_zone = Zone("sweep", candle.low, old_low.price, candle, previous, swept=old_low)
        if direction == -1 and old_high is not None:
            if candle.close.rounded < old_high.price.rounded < candle.high.rounded:
                self.sweep_zone = Zone("sweep", old_high.price, candle.high, candle, previous, swept=old_high)

        # [D6] [D7] 尾根已收盤。窗口中的 B 位於 A 和 C 之間。
        if len(self.m15.window) >= 2 + 1:
            first = self.m15.window[-(2 + 1)]
            if direction == 1 and candle.low.rounded > first.high.rounded:
                self.gap_zone = Zone("fvg", first.high, candle.low, candle, previous, gap_start=first)
            if direction == -1 and candle.high.rounded < first.low.rounded:
                self.gap_zone = Zone("fvg", candle.high, first.low, candle, previous, gap_start=first)

    def entry(self, ctx, candle, sweep, gap, high_comparison, low_comparison):
        # [E6] [X3] 持倉交由初始止損及固定止盈管理。
        if ctx.position is not None or ctx.order is not None:
            return None
        # [E1] [E2] [F3] 同時形成時優先選清掃區。
        zone = self.sweep_zone if eligible(self.sweep_zone, candle) else None
        if eligible(self.gap_zone, candle) and (zone is None or self.gap_zone.origin.close_time > zone.origin.close_time):
            zone = self.gap_zone
        if zone is None:
            return None

        previous = self.m1.window[-1]
        direction = self.m15.direction  # [F1] [F2]
        if self.m1.direction != -direction:  # [E3]
            return None
        if direction == 1:
            pivot = self.m1.high
            if not previous.close.rounded <= pivot.price.rounded < candle.close.rounded:  # [E4]
                return None
            side_close, side_prev = candle.ask_close, previous.ask_close  # [E6]
            targets = self.high_targets
            extreme = self.low_after_high
            current_extreme = candle.low
            operation = min
        else:
            pivot = self.m1.low
            if not candle.close.rounded < pivot.price.rounded <= previous.close.rounded:  # [E5]
                return None
            side_close, side_prev = candle.bid_close, previous.bid_close  # [E6]
            targets = self.low_targets
            extreme = self.high_after_low
            current_extreme = candle.high
            operation = max

        # [S1] [S2] 同取整價時，極值歸約仍保留原序列的最小／最大原價。
        if zone.kind == "sweep":
            stop_prev = stop_extreme = zone.lower if direction == 1 else zone.upper
        else:
            stop_prev = extreme
            stop_extreme = operation(extreme, current_extreme)
        stop = quote(stop_extreme.raw - direction * self.stop_offset, ctx.round_price)
        entry = quote(side_close, ctx.round_price)
        if not isfinite(stop.raw) or not direction * stop.rounded < direction * entry.rounded:  # [E6]
            return None

        # [X1] [X2] [E6] 選取已更新清單中報價嚴格前方的第一級。
        index = targets.first_above(direction * entry.rounded)
        if index == len(targets.levels):
            return None
        target = targets.levels[index]

        order_direction = "long" if direction == 1 else "short"
        snapshot = {"zone_kind": zone.kind, "direction": order_direction}
        record_candle(snapshot, "", candle)
        record_candle(snapshot, "", previous, "_prev")
        record_structure(snapshot, "m15", self.m15)
        record_candle(snapshot, "m15_bar_", self.m15.window[-1])
        record_candle(snapshot, "m15_bar_", self.m15.window[-2], "_prev")
        record_structure(snapshot, "m1_prior", self.m1)
        record_price(snapshot, "breakout", pivot.price)
        record_price(snapshot, "breakout_prev", pivot.price)
        record_price(snapshot, "entry_close", entry)
        record_price(snapshot, "entry_close_prev", quote(side_prev, ctx.round_price))
        record_price(snapshot, "stop_extreme", stop_extreme)
        record_price(snapshot, "stop_extreme_prev", stop_prev)
        record_price(snapshot, "stop", stop)
        record_price(snapshot, "stop_prev", quote(stop_prev.raw - direction * self.stop_offset, ctx.round_price))
        record_swing(snapshot, "target", target, direction == 1)
        if index:
            record_price(snapshot, "target_at_or_behind_entry", targets.levels[index - 1].price)
        record_liquidity(snapshot, "high", high_comparison)
        record_liquidity(snapshot, "low", low_comparison)
        record_zone(snapshot, sweep)
        record_zone(snapshot, gap)

        instruction = Open(order_direction, stop=stop.raw, target=target.price.raw,
                           indicators=snapshot, size_factor=self.fraction)  # [E6] [P1]
        # [E2] 送單時移除已用區域，與引擎是否接受無關。
        if zone.kind == "sweep":
            self.sweep_zone = None
        else:
            self.gap_zone = None
        return instruction

    def advance_m1(self, ctx, candle, decide):
        # [X2] 觸及判定早於目標選取，兩側候選都逐根更新。
        high_comparison = self.high_targets.consume(candle.high, candle.open_time)
        low_comparison = self.low_targets.consume(candle.low, candle.open_time)
        # [E2]
        sweep, gap = self.sweep_zone, self.gap_zone
        self.sweep_zone = update_zone(sweep, candle, self.m15.direction)
        self.gap_zone = update_zone(gap, candle, self.m15.direction)

        # [E4] [E5] 先用前一根收盤時的擺點和結構，再登記本根所確認者。
        instruction = self.entry(ctx, candle, sweep, gap, high_comparison, low_comparison) if decide else None
        high, low = self.m1.advance(candle, self.span, self.count)
        # [S2] 每根只併入新極值。新擺點確認時從中央根之後的右側根起算。
        if high is not None:
            self.low_after_high = min(bar.low for bar in self.m1.window[self.span + 1:])
        elif self.low_after_high is not None:
            self.low_after_high = min(self.low_after_high, candle.low)
        if low is not None:
            self.high_after_low = max(bar.high for bar in self.m1.window[self.span + 1:])
        elif self.high_after_low is not None:
            self.high_after_low = max(self.high_after_low, candle.high)
        return instruction

    def on_bar(self, ctx):
        # [D1] 同時收盤先處理 M15，其餘按收盤時間合併。
        minute = new_candles(ctx, "M1", self.m1, self.count)
        quarter = new_candles(ctx, "M15", self.m15, self.count)
        quarter_index = 0
        instruction = None
        for candle in minute:
            while quarter_index < len(quarter) and quarter[quarter_index].close_time <= candle.close_time:
                self.advance_m15(quarter[quarter_index])
                quarter_index += 1
            instruction = self.advance_m1(ctx, candle, candle.close_time == ctx.now.value)
        for candle in quarter[quarter_index:]:
            self.advance_m15(candle)
        return instruction
