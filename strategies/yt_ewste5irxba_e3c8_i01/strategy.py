"""高週期供需區與分形破位回撤策略。"""
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {"fractal_side": 2, "stop_buffer": 0.1, "position_fraction": 1}
PRICE_PER_POINT = float("0.01")  # [S3] XAUUSD 一點的報價價格


@dataclass(slots=True)
class Bar:
    open_time: int
    close_time: int
    open_px: float
    high: float
    low: float
    close: float
    open_px_r: float
    high_r: float
    low_r: float
    close_r: float
    bid_close: float
    ask_close: float


def new_bars(ctx, timeframe, window, previous):
    # [D5] 只轉換上次更新之後的 K 線。
    frame = ctx.bars(timeframe, window)
    if len(frame) == 0:
        return ()
    times = frame["close_time"].to_numpy(dtype="datetime64[ns]").view(np.int64)
    start = len(times)
    if previous is None:
        start = 0
    else:
        while start > 0 and times[start - 1] > previous.close_time:
            start -= 1
    if start == len(times):
        return ()

    # [D1] 四個欄位各自取中間價，保留原值與比較用的取整值。
    opening = frame["open_time"].to_numpy(dtype="datetime64[ns]").view(np.int64)[start:]
    bid_close = frame["bid_close"].to_numpy()[start:]
    ask_close = frame["ask_close"].to_numpy()[start:]
    opens, highs, lows = (
        (frame[bid_column].to_numpy()[start:] + frame[ask_column].to_numpy()[start:]) * 0.5
        for bid_column, ask_column in (("bid_open", "ask_open"), ("bid_high", "ask_high"), ("bid_low", "ask_low"))
    )
    closes = (bid_close + ask_close) * 0.5
    round_price = ctx.round_price
    return tuple(
        Bar(int(start_time), int(end_time), float(op), float(hi), float(lo), float(cl),
            round_price(op), round_price(hi), round_price(lo), round_price(cl), float(bid), float(ask))
        for start_time, end_time, op, hi, lo, cl, bid, ask in
        zip(opening, times[start:], opens, highs, lows, closes, bid_close, ask_close)
    )


class Fractal:
    def __init__(self, direction, center, confirmed_at):
        self.direction = direction
        self.center = center
        self.confirmed_at = confirmed_at
        self.level = center.high if direction == 1 else center.low
        self.level_r = center.high_r if direction == 1 else center.low_r
        self.used = False
        self.outside = False

    def crosses(self, previous, bar):
        # [D3] 常規 BOS 和 CHoCH 採用相同的嚴格穿越判準。
        direction = self.direction
        return direction * previous.close_r <= direction * self.level_r < direction * bar.close_r

    def track_outside(self, bar):
        # [E3]
        if bar.close_time > self.confirmed_at and self.direction * bar.close_r > self.direction * self.level_r:
            self.outside = True


class Zone:
    def __init__(self, direction, source, formed_at):
        self.source = source
        self.formed_at = formed_at
        self.outer = source.low if direction == 1 else source.high
        self.inner = source.high if direction == 1 else source.low
        # 需求區用原價方向，供應區反號，兩者的外界都在內界下方。
        self.outer_key = source.low_r if direction == 1 else -source.high_r
        self.inner_key = source.high_r if direction == 1 else -source.low_r
        self.key = (self.inner_key, formed_at)
        self.active = True


class ZoneNode:
    """按內界和成立時間排序的 AVL 節點，另存子樹外界的極值。"""

    def __init__(self, zone):
        self.zone = zone
        self.left = None
        self.right = None
        self.height = 1
        self.min_outer = zone
        self.max_outer = zone

    def refresh(self):
        self.height = 1 + max(height(self.left), height(self.right))
        self.min_outer = self.zone
        self.max_outer = self.zone
        for child in (self.left, self.right):
            if child is not None:
                if child.min_outer.outer_key < self.min_outer.outer_key:
                    self.min_outer = child.min_outer
                if child.max_outer.outer_key > self.max_outer.outer_key:
                    self.max_outer = child.max_outer


def height(node):
    return 0 if node is None else node.height


def rotate_left(node):
    pivot = node.right
    node.right = pivot.left
    pivot.left = node
    node.refresh()
    pivot.refresh()
    return pivot


def rotate_right(node):
    pivot = node.left
    node.left = pivot.right
    pivot.right = node
    node.refresh()
    pivot.refresh()
    return pivot


def balance(node):
    node.refresh()
    difference = height(node.left) - height(node.right)
    if difference > 1:
        if height(node.left.left) < height(node.left.right):
            node.left = rotate_left(node.left)
        return rotate_right(node)
    if difference < -1:
        if height(node.right.right) < height(node.right.left):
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


def invalidate_zones(node, close_key):
    # [D5] 從外界索引取出嚴格越界的區域，每區只淘汰一次。
    while node is not None and close_key < node.max_outer.outer_key:
        expired = node.max_outer
        expired.active = False
        node = remove_zone(node, expired.key)
    return node


def target_zone(node, entry_key):
    # [X3] 找嚴格低於有向掛單價的最大內界，同界時時間越晚排序越後。
    best = None
    while node is not None:
        if node.zone.inner_key < entry_key:
            best = node.zone
            node = node.right
        else:
            node = node.left
    return best


def touched_zone(node, low_key, high_key, opening, best):
    # [F3] 內界至少到達 K 線低點，外界至多到達 K 線高點。
    if node is None or node.min_outer.outer_key > high_key:
        return best
    min_outer = node.min_outer
    if best is not None and min_outer.outer_key >= best.outer_key:
        return best
    if min_outer.inner_key >= low_key and min_outer.formed_at <= opening:
        return min_outer
    zone = node.zone
    if zone.inner_key < low_key:
        return touched_zone(node.right, low_key, high_key, opening, best)
    if (zone.outer_key <= high_key and zone.formed_at <= opening
            and (best is None or zone.outer_key < best.outer_key)):
        best = zone
    best = touched_zone(node.right, low_key, high_key, opening, best)
    return touched_zone(node.left, low_key, high_key, opening, best)


class Structure:
    def __init__(self, side_count, window):
        self.side_count = side_count
        self.window_size = window
        self.window = []
        self.previous = None
        self.current = None
        self.last_bull = None
        self.last_bear = None
        self.up_fractal = None
        self.down_fractal = None
        self.demand = None
        self.supply = None

    def confirm_fractals(self, bar):
        # [D2] 本根是右側末根，中心的同價高點或低點不成立。
        window = self.window
        window.append(bar)
        if len(window) == self.window_size:
            center = window[self.side_count]
            neighbors = window[:self.side_count] + window[self.side_count + 1:]
            if all(center.high_r > other.high_r for other in neighbors):
                self.up_fractal = Fractal(1, center, bar.close_time)
            if all(center.low_r < other.low_r for other in neighbors):
                self.down_fractal = Fractal(-1, center, bar.close_time)
            del window[0]

    def make_zone(self, fractal, bar):
        # [D4] 本根尚未寫入紅綠 K 線紀錄，所取 K 線最晚是前一根。
        source = self.last_bear if fractal.direction == 1 else self.last_bull
        if (source is None or source.close_time < fractal.center.close_time
                or source.low_r == source.high_r):
            return None
        return Zone(fractal.direction, source, bar.close_time)

    def advance(self, bar):
        previous = self.current
        self.previous = previous
        self.current = bar
        self.confirm_fractals(bar)

        # [D5] 已成立的區域先檢查失效，本根新區域從本根收盤起成立。
        self.demand = invalidate_zones(self.demand, bar.close_r)
        self.supply = invalidate_zones(self.supply, -bar.close_r)

        # [D3] 只看兩個方向各自最後確認的分形，每個分形只登記一次。
        if previous is not None:
            for fractal in (self.up_fractal, self.down_fractal):
                if fractal is not None and not fractal.used and fractal.crosses(previous, bar):
                    fractal.used = True
                    zone = self.make_zone(fractal, bar)
                    if zone is not None:
                        if fractal.direction == 1:
                            self.demand = insert_zone(self.demand, zone)
                        else:
                            self.supply = insert_zone(self.supply, zone)
                    return fractal
        return None

    def finish_bar(self, bar):
        # [D4] 按中間價開收盤比較，平盤 K 線兩側都不登記。
        if bar.close_r > bar.open_px_r:
            self.last_bull = bar
        elif bar.close_r < bar.open_px_r:
            self.last_bear = bar


@dataclass(slots=True)
class Touch:
    zone: Zone
    bar: Bar
    previous: Bar
    hour: Bar
    hour_previous: Bar | None


class Candidate:
    def __init__(self, reference, broken, bos_bar, bos_previous):
        self.reference = reference
        self.broken = broken
        self.bos_bar = bos_bar
        self.bos_previous = bos_previous
        self.touch = None


def record_bar(snapshot, suffix, bar):
    if bar is not None:
        for name, value, rounded in (
            ("open_px", bar.open_px, bar.open_px_r), ("high", bar.high, bar.high_r),
            ("low", bar.low, bar.low_r), ("close", bar.close, bar.close_r),
        ):
            snapshot[name + suffix] = value
            snapshot[name + suffix + "_r"] = rounded


def record_zone(snapshot, name, zone):
    snapshot[name + "_formed_ns"] = zone.formed_at
    snapshot[name + "_source_ns"] = zone.source.close_time
    record_bar(snapshot, "_" + name + "_source", zone.source)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知策略參數 {sorted(unknown)}")
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 為固定值 {DEFAULTS[name]}")

        self.window = 2 * DEFAULTS["fractal_side"] + 1
        self.stop_buffer_price = DEFAULTS["stop_buffer"] * PRICE_PER_POINT
        self.position_fraction = DEFAULTS["position_fraction"]
        self.hour = Structure(DEFAULTS["fractal_side"], self.window)
        self.minute = Structure(DEFAULTS["fractal_side"], self.window)
        self.candidate = None  # [D5]

    def on_bar(self, ctx):
        minutes = new_bars(ctx, "M1", self.window, self.minute.current)
        hours = new_bars(ctx, "H1", self.window, self.hour.current)
        now = ctx.now.value
        hour_index = 0
        order = None
        for bar in minutes:
            # [D5] 同時收盤先更新 H1，之後才檢查 M1 觸區及進場。
            while hour_index < len(hours) and hours[hour_index].close_time <= bar.close_time:
                hour = hours[hour_index]
                self.hour.advance(hour)
                self.hour.finish_bar(hour)
                hour_index += 1
            if bar.close_time == now:
                order = self.advance_minute(bar, ctx.position is None)
            else:
                self.advance_minute(bar, False)
        for hour in hours[hour_index:]:
            self.hour.advance(hour)
            self.hour.finish_bar(hour)
        return order

    def advance_minute(self, bar, can_order):
        previous = self.minute.current
        broken = self.minute.advance(bar)
        for fractal in (self.minute.up_fractal, self.minute.down_fractal):
            if fractal is not None:
                fractal.track_outside(bar)

        # [E3] 先判斷既有候選，轉向根消耗候選，且不計為觸區根。
        order = None
        candidate = self.candidate
        if candidate is not None:
            if candidate.reference.crosses(previous, bar):
                self.candidate = None
                secondary = self.minute.make_zone(candidate.reference, bar)
                touch = candidate.touch
                if can_order and secondary is not None and touch is not None and touch.zone.active:
                    order = self.limit_order(candidate, bar, previous, secondary)
            elif broken is None:
                self.track_touch(candidate, bar, previous)

        # [E3] 同根的新常規 BOS 在判定結束時取代候選。
        if broken is not None:
            if broken.direction == 1:
                reference = self.minute.down_fractal  # [E1]
            else:
                reference = self.minute.up_fractal  # [E2]
            self.candidate = None
            if (reference is not None and not reference.outside
                    and broken.center.close_time < reference.center.close_time < bar.close_time):
                self.candidate = Candidate(reference, broken, bar, previous)

        self.minute.finish_bar(bar)
        return order

    def track_touch(self, candidate, bar, previous):
        # [F3] 最耐失效的已觸區若失效，所有較早記錄的已觸區也已失效。
        touch = candidate.touch
        best = touch.zone if touch is not None and touch.zone.active else None
        if candidate.reference.direction == -1:
            zone = touched_zone(self.hour.supply, -bar.high_r, -bar.low_r, bar.open_time, best)  # [F1]
        else:
            zone = touched_zone(self.hour.demand, bar.low_r, bar.high_r, bar.open_time, best)  # [F2]
        if zone is not None and zone is not best:
            candidate.touch = Touch(zone, bar, previous, self.hour.current, self.hour.previous)

    def limit_order(self, candidate, bar, previous, secondary):
        direction = candidate.reference.direction
        entry = secondary.outer  # [E4]
        # [E5] 做多時 outer 是次級需求區下界。
        if direction == -1:
            target = target_zone(self.minute.demand, -secondary.outer_key)  # [X1]
        else:
            target = target_zone(self.minute.supply, -secondary.outer_key)  # [X2]
        if target is None:
            return None  # [E6]

        spread = bar.ask_close - bar.bid_close  # [S3]
        stop = entry - direction * (spread + self.stop_buffer_price)  # [S1] [S2]
        snapshot = {
            "entry": entry,
            "entry_r": direction * secondary.outer_key,
            "target": target.inner,
            "target_r": -direction * target.inner_key,
            "stop": stop,
            "spread": spread,
            "bid_close": bar.bid_close,
            "ask_close": bar.ask_close,
            "signal_ns": bar.close_time,
            "bos_ns": candidate.bos_bar.close_time,
            "bos_level": candidate.broken.level,
            "bos_level_r": candidate.broken.level_r,
            "bos_fractal_ns": candidate.broken.center.close_time,
            "choch_level": candidate.reference.level,
            "choch_level_r": candidate.reference.level_r,
            "choch_fractal_ns": candidate.reference.center.close_time,
            "choch_confirmation_ns": candidate.reference.confirmed_at,
            "touch_ns": candidate.touch.bar.close_time,
            "touch_open_ns": candidate.touch.bar.open_time,
        }
        record_bar(snapshot, "", bar)
        record_bar(snapshot, "_prev", previous)
        record_bar(snapshot, "_bos", candidate.bos_bar)
        record_bar(snapshot, "_bos_prev", candidate.bos_previous)
        record_bar(snapshot, "_touch", candidate.touch.bar)
        record_bar(snapshot, "_touch_prev", candidate.touch.previous)
        record_bar(snapshot, "_h1_at_touch", candidate.touch.hour)
        record_bar(snapshot, "_h1_at_touch_prev", candidate.touch.hour_previous)
        record_bar(snapshot, "_h1_at_signal", self.hour.current)
        record_bar(snapshot, "_h1_at_signal_prev", self.hour.previous)
        record_zone(snapshot, "secondary", secondary)
        record_zone(snapshot, "h1_zone", candidate.touch.zone)
        record_zone(snapshot, "target_zone", target)

        # [E6] 觸價模式用 trade_through_pips=0，由引擎成交及替換未成交舊單。
        # [X3] 固定止盈和初始止損交由引擎全數出場。
        return PlaceOrder(
            kind="limit", direction="long" if direction == 1 else "short",
            price=entry, stop=stop, target=target.inner, indicators=snapshot,
            size_factor=self.position_fraction,  # [P1]
        )
