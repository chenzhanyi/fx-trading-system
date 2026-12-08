"""XAUUSD 多週期供需區清掃入場。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {"swing_width": 2, "stop_buffer": 0.1}
RANGES = {'swing_width': (1, 4), 'stop_buffer': (0.1, 1.0)}
POINT_SIZE = 0.01


@dataclass(frozen=True, slots=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True, slots=True)
class BarRange:
    time: np.datetime64
    high: Price
    low: Price


@dataclass(frozen=True, slots=True)
class Candle:
    extremes: BarRange
    opening: Price
    close: Price
    bid_low: float
    ask_high: float


@dataclass(frozen=True, slots=True)
class Level:
    price: Price
    time: np.datetime64


class Zone:
    def __init__(self, base, confirmed, side):
        high, low = base.extremes.high, base.extremes.low
        self.base = base
        self.confirmed = confirmed
        self.proximal, self.distal = (high, low) if side == 1 else (low, high)
        self.rank = (side * self.proximal.rounded, confirmed)
        self.bounds = (low.rounded, high.rounded)
        self.locked = None
        self.signaled = False


def as_price(ctx, value):
    raw = float(value)
    return Price(raw, ctx.round_price(raw))


def new_rows(ctx, timeframe, count, last_time):
    bars = ctx.bars(timeframe, count)
    times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
    start = 0 if last_time is None else int(np.searchsorted(times, last_time, side="right"))
    return bars, times[start:], start


def midpoint(bars, field, start):
    bid = bars[f"bid_{field}"].to_numpy()[start:]
    ask = bars[f"ask_{field}"].to_numpy()[start:]
    return (bid + ask) / 2


def heap_add(heap, zone):
    """從最大上界（需求）或最小下界（供給）取區，同價依確認時間。"""
    index = len(heap)
    heap.append(zone)
    while index > 0:
        parent = (index - 1) // 2
        if heap[parent].rank >= zone.rank:
            break
        heap[index] = heap[parent]
        index = parent
    heap[index] = zone


def heap_take(heap):
    first = heap[0]
    last = heap.pop()
    if heap:
        index = 0
        child = 1
        while child < len(heap):
            right = child + 1
            if right < len(heap) and heap[right].rank > heap[child].rank:
                child = right
            if last.rank >= heap[child].rank:
                break
            heap[index] = heap[child]
            index = child
            child = 2 * index + 1
        heap[index] = last
    return first


class Swings:
    def __init__(self, width):
        self.width = width
        self.count = 2 * width + 1
        self.window = []
        self.last_time = None
        self.high = None
        self.high_prev = None
        self.low = None
        self.low_prev = None

    def advance(self, bar):
        # [D1] 每次只確認新收盤根能確認的候選根。
        self.last_time = bar.time
        self.window.append(bar)
        if len(self.window) < self.count:
            return None, None
        if len(self.window) > self.count:
            self.window.pop(0)
        center = self.window[self.width]
        neighbors = self.window[:self.width] + self.window[self.width + 1:]
        high = low = None
        if all(center.high.rounded > other.high.rounded for other in neighbors):
            high = Level(center.high, center.time)
            self.high_prev, self.high = self.high, high
        if all(center.low.rounded < other.low.rounded for other in neighbors):
            low = Level(center.low, center.time)
            self.low_prev, self.low = self.low, low
        return high, low

    def trend(self):
        # [D2]
        if self.high_prev is None or self.low_prev is None:
            return 0
        high, high_prev = self.high.price.rounded, self.high_prev.price.rounded
        low, low_prev = self.low.price.rounded, self.low_prev.price.rounded
        if high > high_prev and low > low_prev:
            return 1
        if high < high_prev and low < low_prev:
            return -1
        return 0

    def snapshot(self, tag, values, times):
        for name, level in (("high", self.high), ("high_prev", self.high_prev),
                            ("low", self.low), ("low_prev", self.low_prev)):
            key = f"{tag}_swing_{name}"
            values[key] = level.price
            times[f"{key}_time"] = str(level.time)
        for index, bar in enumerate(self.window):
            values[f"{tag}_window_high_{index}"] = bar.high
            values[f"{tag}_window_low_{index}"] = bar.low
        for suffix, bar in (("", self.window[-1]), ("_prev", self.window[-2])):
            values[f"{tag}_high{suffix}"] = bar.high
            values[f"{tag}_low{suffix}"] = bar.low


class ZoneBook:
    def __init__(self, side, label):
        self.side = side
        self.label = label
        self.levels = []
        self.untested = []
        self.registered = set()
        self.active = None
        self.structure_used = False

    def advance_levels(self, extreme, new_level, checks):
        # [D4] 未穿越的波段低依時序不下降，波段高不升高。
        # 嚴格穿越只會移除尾端，D1 的新水平在確認窗口內尚未被穿越。
        threshold = self.side * extreme.rounded
        while self.levels:
            index = len(self.levels) - 1
            value = self.levels[index].price
            checks[f"{self.label}_breach_level_{index}"] = value
            if self.side * value.rounded <= threshold:
                break
            self.levels.pop()
        if new_level is not None:
            self.levels.append(new_level)

    def latest_level(self, limit, allow_equal, checks, name):
        """找有向價格低於上限的最後一個水平，按規則決定是否含等號。"""
        threshold = self.side * limit.rounded
        start, end = 0, len(self.levels)
        while start < end:
            middle = (start + end) // 2
            value = self.levels[middle].price
            checks[f"{name}_probe_{middle}"] = value
            key = self.side * value.rounded
            if key < threshold or (allow_equal and key == threshold):
                start = middle + 1
            else:
                end = middle
        return self.levels[start - 1] if start else None

    def visit(self, bar, previous, checks):
        # [D5] 未測試區上一根收盤必在迎向價格的一側。
        # 只有邊界達到本根極值的區，才可能被觸及或被整根跳過。
        side = self.side
        close = side * bar.close.rounded
        if side == 1:
            near, far = bar.extremes.low.rounded, bar.extremes.high.rounded
        else:
            near, far = -bar.extremes.high.rounded, -bar.extremes.low.rounded
        selected = self.active
        if selected is not None:
            checks[f"{self.label}_active_proximal"] = selected.proximal
            checks[f"{self.label}_active_distal"] = selected.distal
            if near > selected.rank[0] or far < side * selected.distal.rounded:
                self.registered.remove(selected.bounds)
                selected = None

        tested = 0
        while self.untested:
            candidate = self.untested[0]
            checks[f"{self.label}_test_proximal_{tested}"] = candidate.proximal
            if near > candidate.rank[0]:
                break
            candidate = heap_take(self.untested)
            checks[f"{self.label}_test_distal_{tested}"] = candidate.distal
            tested += 1
            if selected is not None or far < side * candidate.distal.rounded:
                self.registered.remove(candidate.bounds)
                continue
            selected = candidate
            # [D4] 水平取自前一根收盤的狀態，首訪期間保持不變。
            level = self.latest_level(previous.close, True, checks, f"{self.label}_lock")
            if level is not None:
                checks[f"{self.label}_lock_candidate"] = level.price
                if (level.time > selected.base.extremes.time
                        and side * level.price.rounded > selected.rank[0]):
                    selected.locked = level

        self.active = selected
        if selected is None:
            return None
        # [E1] [E2] 選出的區已觸及。[E3] [E4] 先確認清掃，再判首訪是否結束。
        signal = None
        if selected.locked is not None and not selected.signaled:
            value = selected.locked.price
            checks[f"{self.label}_sweep_level"] = value
            if near < side * value.rounded < close:
                selected.signaled = True
                signal = selected
        if not side * selected.distal.rounded <= close <= selected.rank[0]:
            self.registered.remove(selected.bounds)
            self.active = None
        return signal

    def register_crossing(self, bar, previous, structure, base, checks):
        # [D3] 用前一根已確認的結構水平，每個水平只認第一次同向收盤穿越。
        if structure is None or self.structure_used:
            return
        side = self.side
        checks[f"{self.label}_structure"] = structure.price
        boundary = side * structure.price.rounded
        close = side * bar.close.rounded
        if not side * previous.close.rounded <= boundary < close:
            return
        self.structure_used = True
        if base is None or base.extremes.time <= structure.time:
            return

        zone = Zone(base, bar.extremes.time, side)
        checks[f"{self.label}_base_high"] = base.extremes.high
        checks[f"{self.label}_base_low"] = base.extremes.low
        checks[f"{self.label}_base_open"] = base.opening
        checks[f"{self.label}_base_close"] = base.close
        if close <= zone.rank[0] or zone.bounds in self.registered:
            return
        heap_add(self.untested, zone)
        self.registered.add(zone.bounds)


class Strategy:
    title = "XAUUSD 多週期供需區清掃入場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        width, buffer = values["swing_width"], values["stop_buffer"]
        if isinstance(width, (bool, np.timedelta64)) or not isinstance(width, (int, np.integer)):
            raise ValueError("swing_width 必須是整數")
        if isinstance(buffer, (bool, np.timedelta64)) or not isinstance(buffer, (int, float, np.integer, np.floating)):
            raise ValueError("stop_buffer 必須是實數")
        for name, (lower, upper) in RANGES.items():
            if not lower <= values[name] <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")

        self.h1 = Swings(int(width))
        self.m15 = Swings(int(width))
        self.stop_distance = float(buffer) * POINT_SIZE
        self.demand = ZoneBook(1, "demand")
        self.supply = ZoneBook(-1, "supply")
        self.previous = None
        self.last_bearish = None
        self.last_bullish = None

    def advance_m15(self, bar, previous, checks):
        demand_signal = supply_signal = None
        if previous is not None:
            # [D5] [E4] 先以舊區域及舊水平處理首訪和清掃。
            demand_signal = self.demand.visit(bar, previous, checks)
            supply_signal = self.supply.visit(bar, previous, checks)
            # [D3] 首訪狀態更新後才登記新區，且只用截至上一根的基準及波段。
            self.demand.register_crossing(bar, previous, self.m15.high, self.last_bearish, checks)
            self.supply.register_crossing(bar, previous, self.m15.low, self.last_bullish, checks)
        if bar.close.rounded < bar.opening.rounded:
            self.last_bearish = bar  # [D3]
        elif bar.close.rounded > bar.opening.rounded:
            self.last_bullish = bar  # [D3]

        high, low = self.m15.advance(bar.extremes)  # [D1]
        if high is not None:
            self.demand.structure_used = False  # [D3]
        if low is not None:
            self.supply.structure_used = False  # [D3]
        self.demand.advance_levels(bar.extremes.low, low, checks)  # [D4]
        self.supply.advance_levels(bar.extremes.high, high, checks)  # [D4]
        self.previous = bar
        return demand_signal, supply_signal

    def on_bar(self, ctx):
        # [D1] 已收盤窗口內只推進新根，首次按時間順序初始化。
        h1_bars, h1_times, h1_start = new_rows(ctx, "H1", self.h1.count, self.h1.last_time)
        if len(h1_times):
            h1_high = midpoint(h1_bars, "high", h1_start)
            h1_low = midpoint(h1_bars, "low", h1_start)
            for time, high, low in zip(h1_times, h1_high, h1_low):
                self.h1.advance(BarRange(time, as_price(ctx, high), as_price(ctx, low)))

        bars, times, start = new_rows(ctx, "M15", self.m15.count, self.m15.last_time)
        if not len(times):
            return None
        mid_high = midpoint(bars, "high", start)
        mid_low = midpoint(bars, "low", start)
        mid_open = midpoint(bars, "open", start)
        mid_close = midpoint(bars, "close", start)
        bid_low = bars["bid_low"].to_numpy()[start:]
        ask_high = bars["ask_high"].to_numpy()[start:]

        for index, time in enumerate(times):
            extremes = BarRange(time, as_price(ctx, mid_high[index]), as_price(ctx, mid_low[index]))
            bar = Candle(extremes, as_price(ctx, mid_open[index]), as_price(ctx, mid_close[index]),
                         float(bid_low[index]), float(ask_high[index]))
            previous = self.previous
            checks = {}
            demand_signal, supply_signal = self.advance_m15(bar, previous, checks)

        if ctx.position is not None:  # [E5] [X4] 持倉以已送出的止損止盈交引擎管理。
            return None
        if demand_signal is None and supply_signal is None:
            return None
        trend = self.m15.trend()
        if trend != self.h1.trend():  # [F1]
            return None
        if trend == 1 and demand_signal is not None:  # [E1] [F1]
            direction, zone = "long", demand_signal
            stop_extreme = bar.bid_low
            stop = stop_extreme - self.stop_distance  # [S1] [S3]
            target = self.supply.latest_level(bar.close, False, checks, "target")  # [X1] [X3]
        elif trend == -1 and supply_signal is not None:  # [E2] [F1]
            direction, zone = "short", supply_signal
            stop_extreme = bar.ask_high
            stop = stop_extreme + self.stop_distance  # [S2] [S3]
            target = self.demand.latest_level(bar.close, False, checks, "target")  # [X2] [X3]
        else:
            return None
        if target is None:  # [F2]
            return None

        times_used = {
            "zone_base_time": str(zone.base.extremes.time),
            "zone_confirmed_time": str(zone.confirmed),
            "sweep_level_time": str(zone.locked.time),
            "target_time": str(target.time),
        }
        self.h1.snapshot("h1", checks, times_used)
        self.m15.snapshot("m15", checks, times_used)
        for suffix, candle in (("", bar), ("_prev", previous)):
            checks[f"high{suffix}"] = candle.extremes.high
            checks[f"low{suffix}"] = candle.extremes.low
            checks[f"open{suffix}"] = candle.opening
            checks[f"close{suffix}"] = candle.close
        checks.update({
            "zone_low": zone.base.extremes.low,
            "zone_high": zone.base.extremes.high,
            "sweep_level": zone.locked.price,
            "target": target.price,
            "stop_extreme": as_price(ctx, stop_extreme),
            "stop": as_price(ctx, stop),
        })
        snapshot = dict(times_used)
        for name, price in checks.items():
            snapshot[name] = price.raw
            snapshot[f"{name}_r"] = price.rounded

        # [E5] [X4] 市價單附固定止損、止盈。[P1] 使用基礎倉位全額。
        return Open(direction, stop=stop, target=target.price.raw, indicators=snapshot, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
