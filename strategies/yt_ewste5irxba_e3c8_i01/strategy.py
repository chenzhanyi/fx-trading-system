"""高週期供需區與分形破位回撤策略。"""
from dataclasses import dataclass
from math import inf

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {"fractal_side": 2, "stop_buffer": 0.1, "position_fraction": 1.0}
RANGES = {"fractal_side": (1, 3), "stop_buffer": (0.1, 1.0), "position_fraction": (0.5, 1.0)}

PRICE_PER_POINT = 0.01  # [S3] XAUUSD 每點的報價價格
HOUR_NS = int(np.timedelta64(1, "h") / np.timedelta64(1, "ns"))
SUPPLY = 1
DEMAND = -1


@dataclass(slots=True)
class Candle:
    open_time: int | None
    close_time: int
    open_px: float
    high: float
    low: float
    close: float
    open_r: float
    high_r: float
    low_r: float
    close_r: float
    bid_close: float
    ask_close: float


@dataclass(slots=True)
class Fractal:
    center: Candle
    confirmed_at: int
    price: float
    price_r: float
    bos_seen: bool = False
    outermost_close: Candle | None = None


@dataclass(slots=True)
class Crossing:
    direction: int
    level: Fractal
    previous: Candle
    current: Candle


@dataclass(slots=True)
class Zone:
    born: int
    source: Candle
    inner_r: float
    outer_r: float
    active: bool = True


@dataclass(slots=True)
class Candidate:
    bos: Crossing
    reference: Fractal
    reference_extreme_at_bos: Candle
    touches: dict[int, tuple[Zone, Candle]]


def lower_bound(entries, key, probes=None):
    left, right = 0, len(entries)
    while left < right:
        middle = (left + right) // 2
        entry_key, zone = entries[middle]
        if probes is not None:
            probes.append(zone)
        if entry_key < key:
            left = middle + 1
        else:
            right = middle
    return left


class ZoneBook:
    """在供應側用原價格排序，需求側反轉價格軸。"""

    def __init__(self, side):
        self.side = side
        self.by_outer = []
        self.by_inner = []

    def register(self, zone):
        # [D5] 外界索引用於失效，內界索引按成立時間由新到舊處理同價。
        outer_key = (zone.outer_r, zone.born)
        inner_key = (zone.inner_r, -zone.born)
        self.by_outer.insert(lower_bound(self.by_outer, outer_key), (outer_key, zone))
        self.by_inner.insert(lower_bound(self.by_inner, inner_key), (inner_key, zone))

    def expire(self, close_r):
        # [D5] 僅移除被本根收盤嚴格穿越的舊區域。
        threshold = close_r * self.side
        if not self.by_outer or self.by_outer[0][0][0] >= threshold:
            return
        stop = lower_bound(self.by_outer, (threshold, -inf))
        for _, zone in self.by_outer[:stop]:
            zone.active = False
            inner_key = (zone.inner_r, -zone.born)
            del self.by_inner[lower_bound(self.by_inner, inner_key)]
        del self.by_outer[:stop]

    def record_touches(self, bar, touches):
        # [F3] 先用排序較窄的一側找可能重疊的區域。
        if not self.by_outer:
            return
        low, high = (bar.low_r, bar.high_r) if self.side == SUPPLY else (-bar.high_r, -bar.low_r)
        if self.by_inner[0][0][0] > high or self.by_outer[-1][0][0] < low:
            return
        outer_start = lower_bound(self.by_outer, (low, -inf))
        inner_stop = lower_bound(self.by_inner, (high, inf))
        if len(self.by_outer) - outer_start < inner_stop:
            entries = self.by_outer
            indices = range(outer_start, len(entries))
        else:
            entries = self.by_inner
            indices = range(inner_stop)
        for index in indices:
            _, zone = entries[index]
            if zone.born not in touches and bar.open_time >= zone.born:
                if zone.inner_r <= high and zone.outer_r >= low:
                    touches[zone.born] = (zone, bar)

    def nearest_target(self, entry_r, probes):
        # [X3] 跳過同價，最小的有利內界排第一，同價時先取最新區域。
        index = lower_bound(self.by_inner, (entry_r * self.side, inf), probes)
        if index == len(self.by_inner):
            return None
        return self.by_inner[index][1]


def collect_new_candles(ctx, frame, close_times, previous, include_open_time):
    if not len(close_times):
        return
    if previous is None:
        start = 0
    elif len(close_times) == 1 or close_times[-2] <= previous.close_time:
        start = len(close_times) - int(close_times[-1] > previous.close_time)
    else:
        start = int(close_times.searchsorted(previous.close_time, side="right"))
    if start == len(close_times):
        return

    open_times = frame["open_time"].to_numpy(dtype="datetime64[ns]").view(np.int64) if include_open_time else None
    bid_open, ask_open = frame["bid_open"].to_numpy(), frame["ask_open"].to_numpy()
    bid_high, ask_high = frame["bid_high"].to_numpy(), frame["ask_high"].to_numpy()
    bid_low, ask_low = frame["bid_low"].to_numpy(), frame["ask_low"].to_numpy()
    bid_close, ask_close = frame["bid_close"].to_numpy(), frame["ask_close"].to_numpy()
    rounded = ctx.round_price
    for index in range(start, len(close_times)):
        # [D1] 每根中間價只計算、取整一次，原值留作區界與委託價。
        open_px = float((bid_open[index] + ask_open[index]) / 2)
        high = float((bid_high[index] + ask_high[index]) / 2)
        low = float((bid_low[index] + ask_low[index]) / 2)
        close = float((bid_close[index] + ask_close[index]) / 2)
        yield Candle(
            int(open_times[index]) if include_open_time else None, int(close_times[index]),
            open_px, high, low, close, rounded(open_px), rounded(high), rounded(low), rounded(close),
            float(bid_close[index]), float(ask_close[index]),
        )


def crosses(level, direction, previous, current):
    # [D3] 前收可相等，本收必須嚴格穿越。
    if direction == 1:
        return previous.close_r <= level.price_r < current.close_r
    return previous.close_r >= level.price_r > current.close_r


class Structure:
    def __init__(self, side):
        self.fractal_side = side
        self.window = 2 * side + 1
        self.recent = []
        self.previous = None
        self.upper = None
        self.lower = None
        self.last_bull = None
        self.last_bear = None
        self.supply = ZoneBook(SUPPLY)
        self.demand = ZoneBook(DEMAND)

    def confirm_fractals(self, bar):
        # [D2] 以本根作為最後一根右側 K 線，僅核對新確認的中心。
        recent = self.recent
        recent.append(bar)
        if len(recent) > self.window:
            del recent[0]
        if len(recent) < self.window:
            return

        center = recent[self.fractal_side]
        upper, lower = True, True
        for index in range(self.fractal_side):
            left, right = recent[index], recent[-1 - index]
            upper = upper and center.high_r > left.high_r and center.high_r > right.high_r
            lower = lower and center.low_r < left.low_r and center.low_r < right.low_r
            if not upper and not lower:
                return
        if upper:
            self.upper = Fractal(center, bar.close_time, center.high, center.high_r)
        if lower:
            self.lower = Fractal(center, bar.close_time, center.low, center.low_r)

    def inspect_level(self, level, direction, bar):
        if level is None:
            return None
        # [E3] 保存該分形確認後的最外側收盤，供 BOS 核對參考分形。
        extreme = level.outermost_close
        if extreme is None or bar.close_r * direction > extreme.close_r * direction:
            level.outermost_close = bar
        # [D3] 只登記最後確認分形的首次同向穿越。
        previous = self.previous
        if not level.bos_seen and crosses(level, direction, previous, bar):
            level.bos_seen = True
            return Crossing(direction, level, previous, bar)
        return None

    def zone_for(self, event):
        # [D4] 最後一根反向 K 線必須位於分形中心至破位前一根。
        supply = event.direction == -1
        source = self.last_bull if supply else self.last_bear
        if source is None or source.close_time < event.level.center.close_time:
            return None
        if source.high_r == source.low_r:
            return None
        if supply:
            return Zone(event.current.close_time, source, source.low_r, source.high_r)
        return Zone(event.current.close_time, source, -source.high_r, -source.low_r)

    def assess(self, bar):
        # [D5] 先淘汰舊區域，再依本根常規 BOS 登記新區域。
        self.supply.expire(bar.close_r)
        self.demand.expire(bar.close_r)
        self.confirm_fractals(bar)
        upward = self.inspect_level(self.upper, 1, bar)
        downward = self.inspect_level(self.lower, -1, bar)
        bos = upward or downward
        if bos is not None:
            zone = self.zone_for(bos)
            if zone is not None:
                book = self.demand if upward is not None else self.supply
                book.register(zone)
        return bos

    def finish(self, bar):
        # [D4] 本根方向在全部破位畫區完成後才併入紀錄。
        if bar.close_r > bar.open_r:
            self.last_bull = bar
        elif bar.close_r < bar.open_r:
            self.last_bear = bar
        self.previous = bar


def add_price(snapshot, key, raw, rounded):
    snapshot[key] = raw
    snapshot[f"{key}_r"] = rounded


def add_candle(snapshot, prefix, candle, suffix=""):
    if candle.open_time is not None:
        snapshot[f"{prefix}open_time{suffix}_ns"] = candle.open_time
    snapshot[f"{prefix}close_time{suffix}_ns"] = candle.close_time
    add_price(snapshot, f"{prefix}open_px{suffix}", candle.open_px, candle.open_r)
    add_price(snapshot, f"{prefix}high{suffix}", candle.high, candle.high_r)
    add_price(snapshot, f"{prefix}low{suffix}", candle.low, candle.low_r)
    add_price(snapshot, f"{prefix}close{suffix}", candle.close, candle.close_r)


def add_crossing(snapshot, prefix, event):
    add_candle(snapshot, prefix, event.current)
    add_candle(snapshot, prefix, event.previous, "_prev")
    level = event.level
    add_price(snapshot, f"{prefix}fractal", level.price, level.price_r)
    add_price(snapshot, f"{prefix}fractal_prev", level.price, level.price_r)
    snapshot[f"{prefix}fractal_center_ns"] = level.center.close_time
    snapshot[f"{prefix}fractal_confirmed_ns"] = level.confirmed_at


def add_zone(snapshot, prefix, zone):
    snapshot[f"{prefix}formed_ns"] = zone.born
    add_candle(snapshot, prefix, zone.source)


class Strategy:
    title = "高週期供需區與分形破位回撤策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        values = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            value = values[name]
            if isinstance(value, (bool, np.bool_, np.timedelta64)) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise ValueError(f"{name} 必須是數值")
            if not lo <= value <= hi:
                raise ValueError(f"{name} 必須在 {lo} 至 {hi} 之間")
            if name == "fractal_side":
                if int(value) != value:
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.params = values
        self.window = 2 * values["fractal_side"] + 1
        # [D5] 兩個週期及候選從空狀態開始，跨午夜和休市沿用。
        self.m1 = Structure(values["fractal_side"])
        self.h1 = Structure(values["fractal_side"])
        self.candidate = None
        self.next_hour = None

    def candidate_for(self, bos):
        # [E1] 向上 BOS 後以最近的下分形等待做空。
        # [E2] 向下 BOS 後以最近的上分形等待做多。
        reference = self.m1.lower if bos.direction == 1 else self.m1.upper
        # [E3] 參考中心在 BOS 波段內，且確認後未被往外穿越。
        if reference is None or not (
            bos.level.center.close_time < reference.center.close_time < bos.current.close_time
        ):
            return None
        extreme = reference.outermost_close
        if extreme.close_r * bos.direction < reference.price_r * bos.direction:
            return None
        return Candidate(bos, reference, extreme, {})

    def entry_order(self, ctx, candidate, reversal):
        # [E6] 次級區、空倉及合格目標是掛單的必要條件。
        entry_zone = self.m1.zone_for(reversal)
        if entry_zone is None or ctx.position is not None:
            return None
        # [F3] 只接受在觸區和轉向時均成立的 H1 區域。
        touch = next((item for item in candidate.touches.values() if item[0].active), None)
        if touch is None:
            return None

        long = reversal.direction == 1
        source = entry_zone.source
        if long:
            entry, entry_r = source.low, source.low_r  # [E5]
            target_book = self.m1.supply  # [X2]
        else:
            entry, entry_r = source.high, source.high_r  # [E4]
            target_book = self.m1.demand  # [X1]
        target_probes = []
        target_zone = target_book.nearest_target(entry_r, target_probes)  # [X3]
        if target_zone is None:
            return None

        bar = reversal.current
        spread = bar.ask_close - bar.bid_close  # [S3]
        distance = spread + self.params["stop_buffer"] * PRICE_PER_POINT
        if long:
            stop = entry - distance  # [S2]
            target, target_r = target_zone.source.low, target_zone.source.low_r  # [X3]
        else:
            stop = entry + distance  # [S1]
            target, target_r = target_zone.source.high, target_zone.source.high_r  # [X3]

        snapshot = {"spread": spread, "stop": stop, "stop_buffer": self.params["stop_buffer"]}
        add_crossing(snapshot, "", reversal)
        add_crossing(snapshot, "bos_", candidate.bos)
        add_candle(snapshot, "reference_extreme_at_bos_", candidate.reference_extreme_at_bos)
        add_candle(snapshot, "h1_touch_", touch[1])
        add_zone(snapshot, "h1_zone_", touch[0])
        add_zone(snapshot, "entry_zone_", entry_zone)
        add_zone(snapshot, "target_zone_", target_zone)
        add_price(snapshot, "entry", entry, entry_r)
        add_price(snapshot, "target", target, target_r)
        add_price(snapshot, "bid_close", bar.bid_close, ctx.round_price(bar.bid_close))
        add_price(snapshot, "ask_close", bar.ask_close, ctx.round_price(bar.ask_close))
        previous = reversal.previous
        add_price(snapshot, "bid_close_prev", previous.bid_close, ctx.round_price(previous.bid_close))
        add_price(snapshot, "ask_close_prev", previous.ask_close, ctx.round_price(previous.ask_close))
        for index, zone in enumerate(target_probes):
            boundary = zone.source.low if long else zone.source.high
            add_price(snapshot, f"target_probe_{index}", boundary, zone.inner_r * target_book.side)
            snapshot[f"target_probe_{index}_formed_ns"] = zone.born

        # [E6] 回撤限價單無到期設定，換單由引擎處理。回測使用 trade_through_pips=0。
        # [S3] [X3] 發單時固定原值止損和止盈，由引擎全數出場。
        return PlaceOrder(
            kind="limit", direction="long" if long else "short", price=entry,
            stop=stop, target=target, indicators=snapshot,
            size_factor=self.params["position_fraction"],  # [P1]
        )

    def advance_minute(self, ctx, bar, current_decision):
        bos = self.m1.assess(bar)
        candidate = self.candidate
        instruction = None
        if candidate is not None:
            # [E3] 先判既有候選，首次反向穿越後即消耗。
            direction = -candidate.bos.direction
            previous = self.m1.previous
            if crosses(candidate.reference, direction, previous, bar):
                self.candidate = None
                if current_decision:
                    reversal = Crossing(direction, candidate.reference, previous, bar)
                    instruction = self.entry_order(ctx, candidate, reversal)
            else:
                # [F1] 做空候選只記錄 H1 供應區。
                # [F2] 做多候選只記錄 H1 需求區。
                # [F3] 既有候選仍在等待，故本根介於 BOS 與轉向之間。
                book = self.h1.supply if direction == -1 else self.h1.demand
                book.record_touches(bar, candidate.touches)

        if bos is not None:
            self.candidate = self.candidate_for(bos)  # [E3]
        self.m1.finish(bar)
        return instruction

    def on_bar(self, ctx):
        minutes = ctx.bars("M1", self.window)
        if not len(minutes):
            return None
        minute_times = minutes["close_time"].to_numpy(dtype="datetime64[ns]").view(np.int64)
        latest = int(minute_times[-1])
        if self.m1.previous is not None and latest <= self.m1.previous.close_time:
            return None

        # [D5] 首次讀取可見的 H1，此後在重採樣的整點收盤時更新。
        hours = iter(())
        if self.next_hour is None or latest >= self.next_hour:
            frame = ctx.bars("H1", self.window)
            if len(frame):
                hour_times = frame["close_time"].to_numpy(dtype="datetime64[ns]").view(np.int64)
                hours = collect_new_candles(ctx, frame, hour_times, self.h1.previous, False)
            self.next_hour = (latest // HOUR_NS + 1) * HOUR_NS

        # [D5] 合併新收盤事件。同時收盤時先更新 H1。
        hour = next(hours, None)
        instruction = None
        for minute in collect_new_candles(ctx, minutes, minute_times, self.m1.previous, True):
            while hour is not None and hour.close_time <= minute.close_time:
                self.h1.assess(hour)
                self.h1.finish(hour)
                hour = next(hours, None)
            instruction = self.advance_minute(ctx, minute, minute.close_time == latest)
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
