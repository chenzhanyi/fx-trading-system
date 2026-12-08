"""高週期供需區與分形破位回撤策略。"""
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {"fractal_side": 2, "stop_buffer": 0.1, "position_fraction": 1}
RANGES = {"fractal_side": (2, 2), "stop_buffer": (0.1, 0.1), "position_fraction": (1, 1)}
POINT_PRICE = 0.01
MINUTE_NS = int(np.timedelta64(1, "m") / np.timedelta64(1, "ns"))
HOUR_NS = int(np.timedelta64(1, "h") / np.timedelta64(1, "ns"))


@dataclass(frozen=True, slots=True)
class Bar:
    open_time: int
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


class Fractal:
    def __init__(self, window, center, confirmed, level, level_r):
        self.window = tuple(window)
        self.center = center
        self.confirmed = confirmed.close_time
        self.level = level
        self.level_r = level_r
        self.used = False
        self.extreme_close = confirmed


class Zone:
    def __init__(self, source, born, side):
        self.source = source
        self.born = born
        # 把需求區投影到反向價格軸，兩種區域皆以遠界失效、近界作目標。
        if side == 1:
            self.near, self.far = source.low_r, source.high_r
        else:
            self.near, self.far = -source.high_r, -source.low_r
        self.key = (self.near, -born)
        self.active = True


class ZoneNode:
    def __init__(self, zone):
        self.zone = zone
        self.left = None
        self.right = None
        self.height = 1
        self.nearest_far = zone
        self.farthest = zone


def height(node):
    return 0 if node is None else node.height


def refresh(node):
    node.height = 1 + max(height(node.left), height(node.right))
    node.nearest_far = node.zone
    node.farthest = node.zone
    for child in (node.left, node.right):
        if child is not None:
            if child.nearest_far.far < node.nearest_far.far:
                node.nearest_far = child.nearest_far
            if child.farthest.far > node.farthest.far:
                node.farthest = child.farthest


def rotate_left(node):
    head = node.right
    node.right = head.left
    head.left = node
    refresh(node)
    refresh(head)
    return head


def rotate_right(node):
    head = node.left
    node.left = head.right
    head.right = node
    refresh(node)
    refresh(head)
    return head


def balance(node):
    refresh(node)
    tilt = height(node.left) - height(node.right)
    if tilt > 1:
        if height(node.left.right) > height(node.left.left):
            node.left = rotate_left(node.left)
        return rotate_right(node)
    if tilt < -1:
        if height(node.right.left) > height(node.right.right):
            node.right = rotate_right(node.right)
        return rotate_left(node)
    return node


def insert_zone(node, zone):
    if node is None:
        return ZoneNode(zone)
    if zone.key < node.zone.key:
        node.left = insert_zone(node.left, zone)
    else:
        node.right = insert_zone(node.right, zone)
    return balance(node)


def remove_zone(node, key):
    if key < node.zone.key:
        node.left = remove_zone(node.left, key)
    elif key > node.zone.key:
        node.right = remove_zone(node.right, key)
    else:
        if node.left is None:
            return node.right
        if node.right is None:
            return node.left
        successor = node.right
        while successor.left is not None:
            successor = successor.left
        node.zone = successor.zone
        node.right = remove_zone(node.right, successor.zone.key)
    return balance(node)


def expire_zones(node, close_r):
    # [D5] 遠界與收盤相等時保留。只訪問需要淘汰的區域。
    while node is not None and node.nearest_far.far < close_r:
        expired = node.nearest_far
        expired.active = False
        node = remove_zone(node, expired.key)
    return node


def find_target(node, entry_r):
    # [X3] 以近界、成立時間倒序為鍵，找嚴格越過掛單價的第一個區域。
    target = None
    while node is not None:
        if node.zone.near > entry_r:
            target = node.zone
            node = node.left
        else:
            node = node.right
    return target


def find_touch(node, near_limit, far_limit, open_time):
    # [F3] 取重疊區域中遠界最外的一個，可用子樹遠界省略整段查找。
    if node is None or node.farthest.far < far_limit:
        return None
    farthest = node.farthest
    if farthest.near <= near_limit and farthest.born <= open_time:
        return farthest
    zone = node.zone
    if zone.near > near_limit:
        return find_touch(node.left, near_limit, far_limit, open_time)
    best = zone if zone.far >= far_limit and zone.born <= open_time else None
    for child in (node.left, node.right):
        if best is not None:
            far_limit = best.far
            if child is None or child.farthest.far <= far_limit:
                continue
        other = find_touch(child, near_limit, far_limit, open_time)
        if other is not None:
            best = other
    return best


def crosses(direction, previous, bar, fractal):
    # [D3] 前收在內或恰等，本收嚴格越界。
    level = direction * fractal.level_r
    return direction * previous.close_r <= level < direction * bar.close_r


class Structure:
    def __init__(self, side):
        self.side = side
        self.window_size = 2 * side + 1
        self.window = []
        self.last = None
        self.swings = {1: None, -1: None}
        self.last_bull = None
        self.last_bear = None
        self.zones = {1: None, -1: None}

    def make_zone(self, direction, fractal, bar):
        # [D4] 保存的是上一根收盤時的紀錄，故不含破位根。
        source = self.last_bear if direction == 1 else self.last_bull
        if source is None or source.close_time < fractal.center.close_time:
            return None
        if source.high_r == source.low_r:
            return None
        return Zone(source, bar.close_time, -direction)

    def advance(self, bar):
        previous = self.last
        self.last = bar

        # [D2] 在右側末根收盤確認。視窗在各週期各自向前移一根。
        window = self.window
        window.append(bar)
        if len(window) > self.window_size:
            del window[0]
        if len(window) == self.window_size:
            center = window[self.side]
            is_high = True
            is_low = True
            for peer in window:
                if peer is not center:
                    is_high = is_high and center.high_r > peer.high_r
                    is_low = is_low and center.low_r < peer.low_r
            if is_high:
                self.swings[1] = Fractal(window, center, bar, center.high, center.high_r)
            if is_low:
                self.swings[-1] = Fractal(window, center, bar, center.low, center.low_r)

        # [D5] 先淘汰已成立區域，再登記本根新成立的區域。
        self.zones[1] = expire_zones(self.zones[1], bar.close_r)
        self.zones[-1] = expire_zones(self.zones[-1], -bar.close_r)
        bos = 0
        for side, fractal in self.swings.items():
            if fractal is None:
                continue
            # [E3] 記錄該分形確認以來最靠外的收盤，供反向參考分形核對。
            if side * bar.close_r > side * fractal.extreme_close.close_r:
                fractal.extreme_close = bar
            # [D3] 常規 BOS 只登記該分形的首次同向穿越。
            if not fractal.used and crosses(side, previous, bar, fractal):
                fractal.used = True
                bos = side
                zone = self.make_zone(side, fractal, bar)
                if zone is not None:
                    self.zones[-side] = insert_zone(self.zones[-side], zone)
        return bos

    def record_candle(self, bar):
        # [D4] 本根可從下一根起成為區域來源。
        if bar.close_r > bar.open_r:
            self.last_bull = bar
        elif bar.close_r < bar.open_r:
            self.last_bear = bar


@dataclass(frozen=True, slots=True)
class Touch:
    zone: Zone
    bar: Bar
    previous: Bar
    h1_bar: Bar
    h1_previous: Bar


class Candidate:
    def __init__(self, direction, broken, reference, bos, previous):
        self.direction = direction
        self.broken = broken
        self.reference = reference
        self.reference_extreme = reference.extreme_close
        self.bos = bos
        self.previous = previous
        self.touch = None


def collect_bars(ctx, timeframe, count, last):
    # [D5] 只轉換及處理本次新可讀的價格列，時刻用 UTC 納秒對齊。
    data = ctx.bars(timeframe, count)
    if not len(data):
        return ()
    times = data["close_time"].to_numpy(dtype="datetime64[ns]", copy=False).view("int64")
    start = 0
    if last is not None:
        if times[-1] <= last.close_time:
            return ()
        if len(times) > 1:
            start = times.searchsorted(last.close_time, side="right")
    rows = slice(start, None)
    opens = data["open_time"].to_numpy(dtype="datetime64[ns]", copy=False).view("int64")[rows]
    # [D1] 每欄分別取買賣兩側的平均，留存原值供報價和快照使用。
    bid_close = data["bid_close"].to_numpy()[rows]
    ask_close = data["ask_close"].to_numpy()[rows]
    mid_close = (bid_close + ask_close) * 0.5
    mid_open = (data["bid_open"].to_numpy()[rows] + data["ask_open"].to_numpy()[rows]) * 0.5
    mid_high = (data["bid_high"].to_numpy()[rows] + data["ask_high"].to_numpy()[rows]) * 0.5
    mid_low = (data["bid_low"].to_numpy()[rows] + data["ask_low"].to_numpy()[rows]) * 0.5
    bars = []
    round_price = ctx.round_price
    for t_open, t_close, opening, high, low, close, bid, ask in zip(
        opens, times[rows], mid_open, mid_high, mid_low, mid_close, bid_close, ask_close
    ):
        opening, high, low, close = float(opening), float(high), float(low), float(close)
        bars.append(Bar(int(t_open), int(t_close), opening, high, low, close,
                        round_price(opening), round_price(high), round_price(low), round_price(close),
                        float(bid), float(ask)))
    return bars


def time_text(value):
    return str(np.datetime64(value, "ns")) + "Z"


def snapshot_price(snapshot, key, value, value_r):
    snapshot[key] = value
    snapshot[f"{key}_r"] = value_r


def snapshot_candle(snapshot, prefix, bar, suffix=""):
    snapshot[f"{prefix}open_time{suffix}"] = time_text(bar.open_time)
    snapshot[f"{prefix}close_time{suffix}"] = time_text(bar.close_time)
    snapshot_price(snapshot, f"{prefix}open{suffix}", bar.open_px, bar.open_r)
    snapshot_price(snapshot, f"{prefix}high{suffix}", bar.high, bar.high_r)
    snapshot_price(snapshot, f"{prefix}low{suffix}", bar.low, bar.low_r)
    snapshot_price(snapshot, f"{prefix}close{suffix}", bar.close, bar.close_r)


def snapshot_zone(snapshot, prefix, zone):
    snapshot[f"{prefix}born"] = time_text(zone.born)
    source = zone.source
    snapshot[f"{prefix}source_time"] = time_text(source.close_time)
    snapshot_price(snapshot, f"{prefix}low", source.low, source.low_r)
    snapshot_price(snapshot, f"{prefix}high", source.high, source.high_r)
    snapshot_price(snapshot, f"{prefix}open", source.open_px, source.open_r)
    snapshot_price(snapshot, f"{prefix}close", source.close, source.close_r)


def snapshot_fractal(snapshot, prefix, fractal, direction):
    snapshot[f"{prefix}_center"] = time_text(fractal.center.close_time)
    snapshot[f"{prefix}_confirmed"] = time_text(fractal.confirmed)
    snapshot_price(snapshot, prefix, fractal.level, fractal.level_r)
    for index, peer in enumerate(fractal.window):
        if peer is fractal.center:
            continue
        key = f"{prefix}_window_{index}"
        if direction == 1:
            snapshot_price(snapshot, key, peer.high, peer.high_r)
        else:
            snapshot_price(snapshot, key, peer.low, peer.low_r)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating))
                    or not lower <= value <= upper):
                raise ValueError(f"{name} 固定為 {lower}")
            values[name] = type(lower)(value)
        self.stop_buffer = values["stop_buffer"]
        self.position_fraction = values["position_fraction"]
        self.h1 = Structure(values["fractal_side"])
        self.m1 = Structure(values["fractal_side"])
        self.candidate = None

    def start_candidate(self, bos, bar, previous):
        # [E1] 向上 BOS 的候選方向為空。
        # [E2] 向下 BOS 的候選方向為多。
        # [E3] 只用當時最後確認且仍未向外穿越的反向分形。
        direction = -bos
        broken = self.m1.swings[bos]
        reference = self.m1.swings[direction]
        if (reference is None
                or not broken.center.close_time < reference.center.close_time < bar.close_time
                or direction * reference.extreme_close.close_r > direction * reference.level_r):
            self.candidate = None
        else:
            self.candidate = Candidate(direction, broken, reference, bar, previous)

    def mark_touch(self, candidate, bar, previous):
        # [F1] 空單只觸供應區。
        # [F2] 多單只觸需求區。
        side = -candidate.direction
        zones = self.h1.zones[side]
        if zones is None:
            return
        # [F3] 只須保存遠界最外的觸區：它與其餘已觸區同時或更晚失效。
        old_touch = candidate.touch
        if old_touch is not None and old_touch.zone.active and old_touch.zone.far >= zones.farthest.far:
            return
        lower, upper = (bar.low_r, bar.high_r) if side == 1 else (-bar.high_r, -bar.low_r)
        zone = find_touch(zones, upper, lower, bar.open_time)
        if zone is None:
            return
        if old_touch is None or not old_touch.zone.active or zone.far > old_touch.zone.far:
            candidate.touch = Touch(zone, bar, previous, self.h1.last, self.h1.window[-2])

    def make_order(self, ctx, candidate, bar, previous, secondary):
        touch = candidate.touch
        # [F3] 區域須在觸區時和這次轉向判定時都成立。
        if touch is None or not touch.zone.active:
            return None
        direction = candidate.direction
        # [E6] 只在轉向收盤當下、空倉且有次級區時掛單。
        if secondary is None or bar.close_time != ctx.now.value or ctx.position is not None:
            return None
        if direction == 1:
            # [E5] 需求區下界掛多。
            entry, entry_r = secondary.source.low, secondary.source.low_r
        else:
            # [E4] 供應區上界掛空。
            entry, entry_r = secondary.source.high, secondary.source.high_r

        # [X3] 目標只用當前仍成立的 M1 對向區域。
        target_zone = find_target(self.m1.zones[direction], direction * entry_r)
        if target_zone is None:
            return None
        if direction == 1:
            # [X2] 多單取上方供應區下界。
            target, target_r = target_zone.source.low, target_zone.source.low_r
        else:
            # [X1] 空單取下方需求區上界。
            target, target_r = target_zone.source.high, target_zone.source.high_r

        # [S3] 原始點差與緩衝換算後加在區外，發單後維持固定止損。
        spread = bar.ask_close - bar.bid_close
        distance = spread + self.stop_buffer * POINT_PRICE
        if direction == 1:
            stop = entry - distance  # [S2]
        else:
            stop = entry + distance  # [S1]

        snapshot = {"fractal_method": "strict_both_sides", "fractal_side": self.m1.side}
        snapshot_candle(snapshot, "", bar)
        snapshot_candle(snapshot, "", previous, "_prev")
        snapshot_candle(snapshot, "bos_", candidate.bos)
        snapshot_price(snapshot, "bos_close_prev", candidate.previous.close, candidate.previous.close_r)
        snapshot_fractal(snapshot, "bos_fractal", candidate.broken, -direction)
        snapshot_fractal(snapshot, "reference", candidate.reference, direction)
        extreme = candidate.reference_extreme
        snapshot["reference_extreme_time"] = time_text(extreme.close_time)
        snapshot_price(snapshot, "reference_extreme", extreme.close, extreme.close_r)
        snapshot_candle(snapshot, "touch_", touch.bar)
        snapshot_price(snapshot, "touch_low_prev", touch.previous.low, touch.previous.low_r)
        snapshot_price(snapshot, "touch_high_prev", touch.previous.high, touch.previous.high_r)
        snapshot["h1_close_time_at_touch"] = time_text(touch.h1_bar.close_time)
        snapshot["h1_close_time_at_signal"] = time_text(self.h1.last.close_time)
        h1_previous = self.h1.window[-2]
        snapshot["h1_close_time_at_touch_prev"] = time_text(touch.h1_previous.close_time)
        snapshot["h1_close_time_at_signal_prev"] = time_text(h1_previous.close_time)
        snapshot_price(snapshot, "h1_close_at_touch", touch.h1_bar.close, touch.h1_bar.close_r)
        snapshot_price(snapshot, "h1_close_at_signal", self.h1.last.close, self.h1.last.close_r)
        snapshot_price(snapshot, "h1_close_at_touch_prev", touch.h1_previous.close, touch.h1_previous.close_r)
        snapshot_price(snapshot, "h1_close_at_signal_prev", h1_previous.close, h1_previous.close_r)
        snapshot_zone(snapshot, "h1_zone_", touch.zone)
        snapshot_zone(snapshot, "secondary_", secondary)
        snapshot_zone(snapshot, "target_zone_", target_zone)
        snapshot_price(snapshot, "entry", entry, entry_r)
        snapshot_price(snapshot, "target", target, target_r)
        snapshot["bid_close"] = bar.bid_close
        snapshot["ask_close"] = bar.ask_close
        snapshot["spread"] = spread
        snapshot["stop"] = stop

        # [E6] 無有效期，新單直接替換舊單。觸價由回測引擎判定。
        # [X3] 固定止盈與初始止損交給引擎全平。
        return PlaceOrder(kind="limit", direction="long" if direction == 1 else "short",
                          price=entry, stop=stop, target=target, indicators=snapshot,
                          size_factor=self.position_fraction)  # [P1]

    def advance_minute(self, ctx, bar):
        previous = self.m1.last
        bos = self.m1.advance(bar)
        candidate = self.candidate
        order = None
        # [E3] 先消耗舊候選的首次轉向信號，再由本根常規 BOS 替換候選。
        if candidate is not None:
            if crosses(candidate.direction, previous, bar, candidate.reference):
                # [E3] 轉向次級區以舊候選引用的分形為起點。
                secondary = self.m1.make_zone(candidate.direction, candidate.reference, bar)
                order = self.make_order(ctx, candidate, bar, previous, secondary)
                self.candidate = None
            elif not bos:
                # [F3] 觸區根嚴格位於 BOS 與轉向根之間。
                self.mark_touch(candidate, bar, previous)
        if bos:
            self.start_candidate(bos, bar, previous)
        self.m1.record_candle(bar)
        return order

    def on_bar(self, ctx):
        # [D5] 初次有資料便按收盤順序更新。同時收盤的 H1 先於 M1。
        now_ns = ctx.now.value
        last_hour = self.h1.last
        hours = ()
        # H1 重採樣的相鄰收盤邊界間隔一小時。遇休市缺根就繼續等第一根新收盤。
        if last_hour is None or now_ns >= last_hour.close_time + HOUR_NS:
            hours = collect_bars(ctx, "H1", self.h1.window_size, last_hour)

        last_minute = self.m1.last
        minute_count = self.m1.window_size
        if last_minute is not None and now_ns == last_minute.close_time + MINUTE_NS:
            # 先前處理過的根已在分形窗口內，只需取這次剛收盤的一根。
            minute_count = 1
        minutes = collect_bars(ctx, "M1", minute_count, last_minute)

        if not hours and len(minutes) == 1:
            return self.advance_minute(ctx, minutes[0])

        hour_index = 0
        order = None
        for minute in minutes:
            while hour_index < len(hours) and hours[hour_index].close_time <= minute.close_time:
                hour = hours[hour_index]
                self.h1.advance(hour)
                self.h1.record_candle(hour)
                hour_index += 1
            decision = self.advance_minute(ctx, minute)
            if decision is not None:
                order = decision
        for hour in hours[hour_index:]:
            self.h1.advance(hour)
            self.h1.record_candle(hour)
        return order
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
