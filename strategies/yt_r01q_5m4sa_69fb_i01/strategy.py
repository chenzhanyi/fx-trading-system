"""日線支阻與四小時結構反轉。"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from fx.backtest.strategy import Close, Open
from fx.indicators import atr


DEFAULTS = {"pivot_side": 2, "atr_period": 20, "stop_atr_mult": 1.0, "size_factor": 1.0}
RANGES = {'pivot_side': (1, 3), 'atr_period': (14, 30), 'stop_atr_mult': (0.5, 1.5), 'size_factor': (0.5, 1.0)}
STRUCTURE_SIZE = 2 + 2 + 1


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float | None


def price_value(ctx, value):
    # [D1] 所有價格比較使用同一取整契約。缺值留到使用該價格的條件判定。
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else None)


def note_price(snapshot, name, price):
    snapshot[name] = price.raw if price is not None and isfinite(price.raw) else None
    snapshot[f"{name}_r"] = price.rounded if price is not None else None


@dataclass(frozen=True)
class Candle:
    close_time: object
    opening: Price
    high: Price
    low: Price
    closing: Price


def quote_values(bars, column):
    return bars[column].to_numpy(dtype=float, na_value=float("nan"))


def mid_values(bars, bid_column, ask_column, rows):
    # [D1] 先算中間價原值。
    return (quote_values(bars, bid_column)[rows] + quote_values(bars, ask_column)[rows]) / 2


def candles(ctx, bars, times, rows):
    columns = (
        ("bid_open", "ask_open"), ("bid_high", "ask_high"),
        ("bid_low", "ask_low"), ("bid_close", "ask_close"),
    )
    values = [mid_values(bars, bid, ask, rows) for bid, ask in columns]
    return [Candle(time, *(price_value(ctx, value) for value in prices))
            for time, prices in zip(times[rows], zip(*values))]


def note_candle(snapshot, prefix, candle, suffix=""):
    for name, value in (("open_px", candle.opening), ("high", candle.high),
                        ("low", candle.low), ("close", candle.closing)):
        note_price(snapshot, f"{prefix}{name}{suffix}", value)


@dataclass(frozen=True)
class Fractal:
    is_high: bool
    center: Candle
    neighbor_high: Price | None
    neighbor_low: Price | None

    @property
    def price(self):
        return self.center.high if self.is_high else self.center.low


def fractal(window, side):
    # [D2] 最右根收盤才比較。用其餘各根的取整極值判斷嚴格分型。
    if len(window) < 2 * side + 1:
        return None
    center = window[side]
    neighbors = window[:side] + window[side + 1:]
    highs = [bar.high for bar in neighbors]
    lows = [bar.low for bar in neighbors]
    neighbor_high = (max(highs, key=lambda price: price.rounded)
                     if all(price.rounded is not None for price in highs) else None)
    neighbor_low = (min(lows, key=lambda price: price.rounded)
                    if all(price.rounded is not None for price in lows) else None)
    is_high = (center.high.rounded is not None and neighbor_high is not None
               and center.high.rounded > neighbor_high.rounded)
    is_low = (center.low.rounded is not None and neighbor_low is not None
              and center.low.rounded < neighbor_low.rounded)
    if is_high == is_low:
        return None
    return Fractal(is_high, center, neighbor_high, neighbor_low)


def note_fractal(snapshot, name, shape):
    snapshot[f"{name}_time"] = str(shape.center.close_time)
    note_price(snapshot, name, shape.price)
    note_price(snapshot, f"{name}_high", shape.center.high)
    note_price(snapshot, f"{name}_low", shape.center.low)
    note_price(snapshot, f"{name}_neighbor_high", shape.neighbor_high)
    note_price(snapshot, f"{name}_neighbor_low", shape.neighbor_low)


@dataclass(frozen=True)
class Zone:
    shape: Fractal
    lower: Price
    upper: Price
    confirmed_at: object


@dataclass
class ZoneNode:
    key: tuple
    zone: Zone
    role_close: Candle | None
    reach: float
    height: int = 1
    left: ZoneNode | None = None
    right: ZoneNode | None = None


def zone_node(zone, support, role_close=None):
    # [D5] 支撐以原方向索引，阻力以反向索引。兩棵樹都從右端移出越界區域。
    if support:
        start, end = zone.lower.rounded, zone.upper.rounded
    else:
        start, end = -zone.upper.rounded, -zone.lower.rounded
    return ZoneNode((start, end, zone.shape.center.close_time), zone, role_close, end)


def height(node):
    return node.height if node is not None else 0


def refresh(node):
    node.height = max(height(node.left), height(node.right)) + 1
    node.reach = node.key[1]
    if node.left is not None:
        node.reach = max(node.reach, node.left.reach)
    if node.right is not None:
        node.reach = max(node.reach, node.right.reach)
    return node


def rotate_left(node):
    right = node.right
    node.right = right.left
    right.left = refresh(node)
    return refresh(right)


def rotate_right(node):
    left = node.left
    node.left = left.right
    left.right = refresh(node)
    return refresh(left)


def balance(node):
    difference = height(node.left) - height(node.right)
    if difference > 1:
        if height(node.left.right) > height(node.left.left):
            node.left = rotate_left(node.left)
        return rotate_right(node)
    if difference < -1:
        if height(node.right.left) > height(node.right.right):
            node.right = rotate_right(node.right)
        return rotate_left(node)
    return refresh(node)


def insert_zone(root, node):
    if root is None:
        return node
    if node.key < root.key:
        root.left = insert_zone(root.left, node)
    else:
        root.right = insert_zone(root.right, node)
    return balance(root)


def remove_last_zone(root):
    if root.right is None:
        return root.left, root.zone
    root.right, zone = remove_last_zone(root.right)
    return balance(root), zone


def move_zones(source, destination, cutoff, daily, to_support):
    # [D5] 只移動越過整個區域的角色，等於邊界不改角色。
    while source is not None:
        last = source
        while last.right is not None:
            last = last.right
        if last.key[0] <= cutoff:
            break
        source, zone = remove_last_zone(source)
        destination = insert_zone(destination, zone_node(zone, to_support, daily))
    return source, destination


@dataclass(frozen=True)
class Touch:
    candle: Candle
    zone: Zone
    role_close: Candle | None


def find_touch(root, candle, support):
    # [D5] 兩個邊界含相等。子樹的最大終點用於略過無交集的區域。
    low, high = candle.low.rounded, candle.high.rounded
    if low is None or high is None:
        return None
    if not support:
        low, high = -high, -low
    while root is not None:
        start, end = root.key[:2]
        if start <= high and end >= low:
            return Touch(candle, root.zone, root.role_close)
        if root.left is not None and root.left.reach >= low:
            root = root.left
        elif start <= high:
            root = root.right
        else:
            return None
    return None


def note_touch(snapshot, name, touch):
    snapshot[f"{name}_time"] = str(touch.candle.close_time)
    snapshot[f"{name}_zone_confirmed_at"] = str(touch.zone.confirmed_at)
    note_price(snapshot, f"{name}_high", touch.candle.high)
    note_price(snapshot, f"{name}_low", touch.candle.low)
    note_price(snapshot, f"{name}_zone_lower", touch.zone.lower)
    note_price(snapshot, f"{name}_zone_upper", touch.zone.upper)
    note_fractal(snapshot, f"{name}_daily_pivot", touch.zone.shape)
    if touch.role_close is not None:
        snapshot[f"{name}_role_time"] = str(touch.role_close.close_time)
        note_price(snapshot, f"{name}_role_close", touch.role_close.closing)


@dataclass(frozen=True)
class Bodies:
    up_sum: float = 0
    down_sum: float = 0
    up_count: int = 0
    down_count: int = 0
    invalid_count: int = 0


def accumulate_bodies(previous, candle):
    # [D4] 取整後選方向，原值算實體，累計值包含當前根。
    opening, closing = candle.opening, candle.closing
    if opening.rounded is None or closing.rounded is None:
        return Bodies(previous.up_sum, previous.down_sum, previous.up_count,
                      previous.down_count, previous.invalid_count + 1)
    body = abs(closing.raw - opening.raw)
    if not isfinite(body):
        return Bodies(previous.up_sum, previous.down_sum, previous.up_count,
                      previous.down_count, previous.invalid_count + 1)
    if closing.rounded > opening.rounded:
        return Bodies(previous.up_sum + body, previous.down_sum, previous.up_count + 1,
                      previous.down_count, previous.invalid_count)
    if closing.rounded < opening.rounded:
        return Bodies(previous.up_sum, previous.down_sum + body, previous.up_count,
                      previous.down_count + 1, previous.invalid_count)
    return previous


@dataclass(frozen=True)
class H4Bar:
    candle: Candle
    bid_low: float
    ask_high: float
    bodies: Bodies
    support_touch: Touch | None
    resistance_touch: Touch | None


@dataclass
class Swing:
    shape: Fractal
    bar: H4Bar
    extreme: Price | None = None
    invalid_close: bool = False

    def observe_close(self, closing):
        # [E3] 擺高保存區間最高收盤，擺低保存區間最低收盤。
        if closing.rounded is None:
            self.invalid_close = True
        elif self.extreme is None or exceeds(closing, self.extreme, self.shape.is_high):
            self.extreme = closing


def exceeds(first, second, upward):
    return first.rounded > second.rounded if upward else first.rounded < second.rounded


def wave_mean(ctx, start, end, upward):
    # [D4] 終點減起點的累計值，排除起點並納入終點。
    before, after = start.bar.bodies, end.bar.bodies
    if after.invalid_count != before.invalid_count:
        return None
    if upward:
        total, count = after.up_sum - before.up_sum, after.up_count - before.up_count
    else:
        total, count = after.down_sum - before.down_sum, after.down_count - before.down_count
    if not count:
        return None
    mean = price_value(ctx, total / count)
    return mean if mean.rounded is not None else None


def wave_touch(start, end, support):
    # [D5] 只需檢查波段終點當時、所需角色的最近一次觸及。
    touch = end.bar.support_touch if support else end.bar.resistance_touch
    if touch is not None and touch.candle.close_time > start.bar.candle.close_time:
        return touch
    return None


@dataclass(frozen=True)
class Signal:
    direction: str
    level: Price
    pivot: Swing
    snapshot: dict


@dataclass(frozen=True)
class PendingEntry:
    signal: Signal
    stop: float
    stop_values: dict


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if name in RANGES:
                lower, upper = RANGES[name]
                integer_bounds = isinstance(lower, int) and isinstance(upper, int)
                accepted_types = int if integer_bounds else (int, float)
                if isinstance(value, bool) or not isinstance(value, accepted_types):
                    expected = "整數" if integer_bounds else "數值"
                    raise ValueError(f"{name} 必須為{expected}")
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            elif (not isinstance(value, (int, float))
                  or isinstance(value, bool) != isinstance(default, bool)
                  or value != default):
                raise ValueError(f"{name} 固定為 {default}")

        self.pivot_side = values["pivot_side"]
        self.atr_period = values["atr_period"]
        self.stop_atr_mult = values["stop_atr_mult"]
        self.size_factor = values["size_factor"]
        self.pivot_window = 2 * self.pivot_side + 1
        self.h4_lookback = max(self.pivot_window, self.atr_period + 1)
        self.h4_window = []
        self.daily_window = []
        self.last_h4_close = None
        self.last_daily_close = None
        self.support_zones = None
        self.resistance_zones = None
        self.swings = []
        self.pending_entry = None

    def new_daily_candles(self, ctx):
        # [D5] 起點只取最新完整日線窗口，之後只接續新收盤的日線。
        bars = ctx.bars("D1", self.pivot_window)
        if not len(bars):
            return []
        times = bars["close_time"].to_numpy()
        if self.last_daily_close is None:
            if len(bars) < self.pivot_window:
                return []
            window = candles(ctx, bars, times, slice(None))
            self.daily_window = window[:-1]
            return window[-1:]
        start = times.searchsorted(self.last_daily_close, side="right")
        if start == len(times):
            return []
        return candles(ctx, bars, times, slice(start, None))

    def update_daily(self, ctx, daily):
        # [D5] 用當根收盤更新舊區域，再登記當根確認的區域。
        closing = daily.closing.rounded
        if closing is not None:
            self.support_zones, self.resistance_zones = move_zones(
                self.support_zones, self.resistance_zones, closing, daily, False)
            self.resistance_zones, self.support_zones = move_zones(
                self.resistance_zones, self.support_zones, -closing, daily, True)
        self.last_daily_close = daily.close_time
        self.daily_window.append(daily)
        if len(self.daily_window) > self.pivot_window:
            self.daily_window.pop(0)
        shape = fractal(self.daily_window, self.pivot_side)
        if shape is None:
            return
        center = shape.center
        if center.opening.rounded is None or center.closing.rounded is None:
            return
        if shape.is_high:
            lower = price_value(ctx, max(center.opening.raw, center.closing.raw))
            zone = Zone(shape, lower, center.high, daily.close_time)
            self.resistance_zones = insert_zone(self.resistance_zones, zone_node(zone, False))
        else:
            upper = price_value(ctx, min(center.opening.raw, center.closing.raw))
            zone = Zone(shape, center.low, upper, daily.close_time)
            self.support_zones = insert_zone(self.support_zones, zone_node(zone, True))

    def update_swings(self):
        # [D2] 最右根已納入窗口。
        # [D3] 確認與交替序列更新先於信號判定。
        shape = fractal([bar.candle for bar in self.h4_window], self.pivot_side)
        if shape is None:
            return
        last = self.swings[-1] if self.swings else None
        same_kind = last is not None and last.shape.is_high == shape.is_high
        if same_kind and not exceeds(shape.price, last.shape.price, shape.is_high):
            return
        swing = Swing(shape, self.h4_window[self.pivot_side])
        # [E3] 初始化擺點所在根至當前根之前的收盤極值。
        for bar in self.h4_window[self.pivot_side:-1]:
            swing.observe_close(bar.candle.closing)
        if same_kind:
            self.swings[-1] = swing
        else:
            self.swings.append(swing)
            if len(self.swings) > STRUCTURE_SIZE:
                self.swings.pop(0)

    def find_signal(self, ctx, current, previous):
        # [D3] 五點的每對相鄰擺高、擺低都須符合嚴格次序。
        if len(self.swings) < STRUCTURE_SIZE:
            return None
        first, second, third, fourth, fifth = self.swings
        for left, right in zip(self.swings, self.swings[1:]):
            if not exceeds(left.shape.price, right.shape.price, left.shape.is_high):
                return None
        rising = first.shape.is_high
        if not (exceeds(third.shape.price, first.shape.price, rising)
                and exceeds(fourth.shape.price, second.shape.price, rising)):
            return None

        # [E1] 原下跌結構的戊擺低須高於丙。
        # [E2] 原上升結構的戊擺高須低於丙。
        upward = not rising
        if not exceeds(fifth.shape.price, third.shape.price, upward):
            return None

        # [E3] 截至前一根沒有越界，當前根首次嚴格越界。
        level = fourth.shape.price
        if (current.closing.rounded is None or fourth.invalid_close or fourth.extreme is None
                or exceeds(fourth.extreme, level, upward)
                or not exceeds(current.closing, level, upward)):
            return None

        # [F1] 推進兩段任一段有同方向反轉所需的支阻觸及。
        prior_touch = wave_touch(second, third, upward)
        recent_touch = wave_touch(fourth, fifth, upward)
        if prior_touch is None and recent_touch is None:
            return None

        # [F2] 最近推進段實體較小。
        push_prev = wave_mean(ctx, second, third, rising)
        push = wave_mean(ctx, fourth, fifth, rising)
        if push_prev is None or push is None or not exceeds(push_prev, push, True):
            return None
        # [F3] 最近回調段實體較大。
        pullback_prev = wave_mean(ctx, first, second, not rising)
        pullback = wave_mean(ctx, third, fourth, not rising)
        if pullback_prev is None or pullback is None or not exceeds(pullback, pullback_prev, True):
            return None

        snapshot = {"signal_time": str(current.close_time)}
        note_candle(snapshot, "signal_", current)
        note_candle(snapshot, "signal_", previous, "_prev")
        for label, swing in zip(("pivot_a", "pivot_b", "pivot_c", "pivot_d", "pivot_e"), self.swings):
            note_fractal(snapshot, label, swing.shape)
        note_price(snapshot, "breakout_prior_extreme", fourth.extreme)
        note_price(snapshot, "push", push)
        note_price(snapshot, "push_prev", push_prev)
        note_price(snapshot, "pullback", pullback)
        note_price(snapshot, "pullback_prev", pullback_prev)
        if prior_touch is not None:
            note_touch(snapshot, "touch_prev", prior_touch)
        if recent_touch is not None:
            note_touch(snapshot, "touch_recent", recent_touch)
        return Signal("long" if upward else "short", level, fifth, snapshot)

    def initial_stop(self, signal, bars):
        # [S1] 最近 atr_period 根 TR 的簡單平均，止損使用原值。
        need = self.atr_period + 1
        if len(bars) < need:
            return None
        rows = slice(-need, None)
        high = mid_values(bars, "bid_high", "ask_high", rows)
        low = mid_values(bars, "bid_low", "ask_low", rows)
        close = mid_values(bars, "bid_close", "ask_close", rows)
        distance = atr(high, low, close, self.atr_period)
        if signal.direction == "long":
            base = signal.pivot.bar.bid_low
            stop = base - distance * self.stop_atr_mult
        else:
            base = signal.pivot.bar.ask_high
            stop = base + distance * self.stop_atr_mult
        if not isfinite(stop):
            return None
        values = {"atr": distance, "atr_method": "sma", "stop_base": base, "stop": stop}
        return PendingEntry(signal, stop, values)

    def open_signal(self, entry, current, previous):
        # [P1] 用 size_factor 乘平台基礎倉位。
        # [X2] 市價開倉的止盈留空。
        snapshot = {**entry.signal.snapshot, **entry.stop_values}
        note_candle(snapshot, "", current)
        note_candle(snapshot, "", previous, "_prev")
        note_price(snapshot, "breakout_level", entry.signal.level)
        return Open(entry.signal.direction, stop=entry.stop, indicators=snapshot,
                    size_factor=self.size_factor)

    def on_bar(self, ctx):
        # [D1] 只在 H4 收盤判定，H4 結構從首根判定起累積。
        if ctx.timeframe != "H4":
            return None
        bars = ctx.bars("H4", self.h4_lookback)
        if not len(bars):
            return None
        times = bars["close_time"].to_numpy()
        if times[-1] != ctx.now or times[-1] == self.last_h4_close:
            return None
        current = candles(ctx, bars, times, slice(-1, None))[0]
        opened_at = bars["open_time"].to_numpy()[-1]
        previous_bar = self.h4_window[-1] if self.h4_window else None
        previous = previous_bar.candle if previous_bar is not None else None
        self.last_h4_close = current.close_time

        # [D5] 含與 H4 開盤同時收盤的 D1。其後更新只對更晚的 H4 生效。
        daily_candles = self.new_daily_candles(ctx)
        for daily in daily_candles:
            if daily.close_time <= opened_at:
                self.update_daily(ctx, daily)
        support_touch = find_touch(self.support_zones, current, True)
        resistance_touch = find_touch(self.resistance_zones, current, False)
        for daily in daily_candles:
            if daily.close_time > opened_at:
                self.update_daily(ctx, daily)
        if previous_bar is not None:
            support_touch = support_touch or previous_bar.support_touch
            resistance_touch = resistance_touch or previous_bar.resistance_touch

        # [D4] 每根 H4 只累計一次實體資料。
        bodies = accumulate_bodies(previous_bar.bodies if previous_bar is not None else Bodies(), current)
        current_bar = H4Bar(current, float(quote_values(bars, "bid_low")[-1]),
                            float(quote_values(bars, "ask_high")[-1]), bodies, support_touch, resistance_touch)
        self.h4_window.append(current_bar)
        if len(self.h4_window) > self.pivot_window:
            self.h4_window.pop(0)
        self.update_swings()
        signal = self.find_signal(ctx, current, previous)
        # [E3] 先判定，再納入當前收盤供下一根檢查。只有末兩點可成為後續的丁點。
        for swing in self.swings[-2:]:
            swing.observe_close(current.closing)

        # [E5] 保留信號僅在這次判定有效。
        pending = self.pending_entry
        self.pending_entry = None
        if ctx.position is not None:
            # [X1] 反向組合成立時退出。
            # [X2] 市價全平，僅在 S1 可算時保留反向開倉。
            if signal is not None and signal.direction != ctx.position.direction:
                self.pending_entry = self.initial_stop(signal, bars)
                snapshot = dict(signal.snapshot)
                note_candle(snapshot, "", current)
                note_candle(snapshot, "", previous, "_prev")
                note_price(snapshot, "breakout_level", signal.level)
                if self.pending_entry is not None:
                    snapshot.update(self.pending_entry.stop_values)
                return Close("反向組合", indicators=snapshot)
            # [S1] 持倉期間維持原止損。
            return None
        if ctx.order is not None:
            return None  # [E4] [E5]
        if signal is not None:
            entry = self.initial_stop(signal, bars)  # [E4]
            return self.open_signal(entry, current, previous) if entry is not None else None
        if (pending is not None and current.closing.rounded is not None
                and exceeds(current.closing, pending.signal.level, pending.signal.direction == "long")):
            return self.open_signal(pending, current, previous)  # [E5]
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
