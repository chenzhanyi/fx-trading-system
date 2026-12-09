"""八項條件篩選的供需區策略。"""
from dataclasses import dataclass
from typing import Optional

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "structure_span": 2,
    "inducement_span": 1,
    "range_min_bars": 6,
    "pivot_max_bars": 2,
    "swing_half": 0.5,
    "stop_buffer": 0.5,
    "reward_multiple": 3,
    "size_fraction": 1.0,
}
RANGES = {'structure_span': (2, 4), 'range_min_bars': (2, 6), 'stop_buffer': (0.1, 0.5), 'reward_multiple': (2, 4), 'size_fraction': (0.5, 1.0)}
SIDES = (1, -1)
POINT_PRICE = float("0.0001")  # [S1] EURUSD point value from the rule sheet.


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price(raw, rounding):
    raw = float(raw)
    return Price(raw, rounding(raw))


@dataclass(eq=False)
class Bar:
    number: int
    end: object
    opening: Price
    high: Price
    low: Price
    close: Price
    bid_high: Price
    ask_low: Price
    prev: Optional["Bar"]
    prior_swings: dict


@dataclass(eq=False)
class Swing:
    center: Bar
    level: Price
    neighbors: tuple
    broken: Bar | None = None


@dataclass(eq=False)
class Zone:
    side: int
    low: Price
    high: Price
    mid: Price
    base: Bar
    depart: Bar
    pivot: bool
    reference: Swing
    sweep_level: Swing | None
    sweep_bar: Bar | None
    confirmed: Bar | None = None
    tested: Bar | None = None
    first_crossing: Bar | None = None
    flip: Optional["Flip"] = None

    def near(self):
        return self.high if self.side == 1 else self.low

    def far(self):
        return self.low if self.side == 1 else self.high


@dataclass(frozen=True)
class Flip:
    opponent: Zone
    contact: Bar


class LevelQueue:
    """Max heap for one-sided price thresholds."""

    def __init__(self):
        self.items = []

    def push(self, priority, item):
        entry = (priority, item)
        index = len(self.items)
        self.items.append(entry)
        while index:
            parent = (index - 1) // 2
            if self.items[parent][0] >= priority:
                break
            self.items[index] = self.items[parent]
            index = parent
        self.items[index] = entry

    def pop_first(self):
        first = self.items[0][1]
        tail = self.items.pop()
        index = 0
        count = len(self.items)
        while 2 * index + 1 < count:
            child = 2 * index + 1
            if child + 1 < count and self.items[child + 1][0] > self.items[child][0]:
                child += 1
            if tail[0] >= self.items[child][0]:
                break
            self.items[index] = self.items[child]
            index = child
        if count:
            self.items[index] = tail
        return first


class BarBlock:
    """Completed chronological block indexed by low and prefix maximum high."""

    def __init__(self, bar, left=None, right=None):
        self.bar = bar
        self.left = left
        self.right = right
        if bar is not None:
            self.count = 1
            self.lows = np.array([bar.low.rounded])
            self.highs = np.array([bar.high.rounded])
        else:
            self.count = left.count + right.count
            lows = np.concatenate((left.lows, right.lows))
            highs = np.concatenate((left.highs, right.highs))
            order = np.argsort(lows, kind="stable")
            self.lows = lows[order]
            self.highs = np.maximum.accumulate(highs[order])

    def intersects(self, low, high):
        index = self.lows.searchsorted(high, side="right") - 1
        return index >= 0 and self.highs[index] >= low


class FlipIndex:
    """Track first crossings and their latest preceding contact."""

    def __init__(self):
        self.blocks = []
        self.waiting = {side: LevelQueue() for side in SIDES}
        self.armed = {side: LevelQueue() for side in SIDES}
        self.events = {side: {} for side in SIDES}

    def add_bar(self, bar):
        block = BarBlock(bar)
        while self.blocks and self.blocks[-1].count == block.count:
            block = BarBlock(None, self.blocks.pop(), block)
        self.blocks.append(block)

    def latest_contact(self, zone):
        low, high = zone.low.rounded, zone.high.rounded
        for block in reversed(self.blocks):
            if block.intersects(low, high):
                while block.bar is None:
                    block = block.right if block.right.intersects(low, high) else block.left
                return block.bar
        return None

    def register(self, zone):
        side = -zone.side
        threshold = side * zone.far().rounded
        if side * zone.confirmed.close.rounded <= threshold:
            self.armed[side].push(-threshold, zone)
        else:
            self.waiting[side].push(threshold, zone)

    def advance(self, bar):
        # [F2] [F3] A crossing is armed only by a close on the zone's side of the far edge.
        self.add_bar(bar)
        for side in SIDES:
            close = side * bar.close.rounded
            armed, waiting = self.armed[side], self.waiting[side]
            while armed.items and close > -armed.items[0][0]:
                zone = armed.pop_first()
                zone.first_crossing = bar
                contact = self.latest_contact(zone)
                if contact is not None and contact.number > zone.confirmed.number:
                    self.add_event(side, zone.confirmed.number + 1, bar.number, Flip(zone, contact))
            while waiting.items and close <= waiting.items[0][0]:
                zone = waiting.pop_first()
                armed.push(-side * zone.far().rounded, zone)

    def add_event(self, side, first, last, event):
        # For every possible departure in [first, last], keep the newest contact.
        events = self.events[side]
        level = 0
        last += 1
        while first < last:
            if first % 2:
                self.keep_contact(events, (level, first), event)
                first += 1
            if last % 2:
                last -= 1
                self.keep_contact(events, (level, last), event)
            first //= 2
            last //= 2
            level += 1

    def keep_contact(self, events, key, event):
        previous = events.get(key)
        if previous is None or event.contact.number > previous.contact.number:
            events[key] = event

    def lookup(self, zone):
        events = self.events[zone.side]
        index, level = zone.depart.number, 0
        while index:
            event = events.get((level, index))
            if event is not None and event.contact.number >= zone.base.number:
                return event
            index //= 2
            level += 1
        return None


class ZoneNode:
    """AVL node ordered by the entry price, with bounds for price and time queries."""

    def __init__(self, key, zone):
        self.key = key
        self.zone = zone
        self.left = None
        self.right = None
        self.height = 1
        self.farthest = zone
        self.mid_min = zone.side * zone.mid.rounded
        self.mid_max = self.mid_min
        self.first_departure = zone.depart.number
        self.has_flip = zone.flip is not None


def zone_key(zone):
    return zone.side * zone.near().rounded, zone.depart.number, zone.pivot


def height(node):
    return 0 if node is None else node.height


def refresh(node):
    zone = node.zone
    node.height = 1 + max(height(node.left), height(node.right))
    node.farthest = zone
    node.mid_min = node.mid_max = zone.side * zone.mid.rounded
    node.first_departure = zone.depart.number
    node.has_flip = zone.flip is not None
    for child in (node.left, node.right):
        if child is not None:
            if zone.side * child.farthest.far().rounded < zone.side * node.farthest.far().rounded:
                node.farthest = child.farthest
            node.mid_min = min(node.mid_min, child.mid_min)
            node.mid_max = max(node.mid_max, child.mid_max)
            node.first_departure = min(node.first_departure, child.first_departure)
            node.has_flip = node.has_flip or child.has_flip
    return node


def rotate_left(node):
    root = node.right
    node.right = root.left
    root.left = refresh(node)
    return refresh(root)


def rotate_right(node):
    root = node.left
    node.left = root.right
    root.right = refresh(node)
    return refresh(root)


def balance(node):
    spread = height(node.left) - height(node.right)
    if spread > 1:
        if height(node.left.right) > height(node.left.left):
            node.left = rotate_left(node.left)
        return rotate_right(node)
    if spread < -1:
        if height(node.right.left) > height(node.right.right):
            node.right = rotate_right(node.right)
        return rotate_left(node)
    return refresh(node)


def insert_zone(node, key, zone):
    if node is None:
        return ZoneNode(key, zone)
    if key < node.key:
        node.left = insert_zone(node.left, key, zone)
    else:
        node.right = insert_zone(node.right, key, zone)
    return balance(node)


def remove_zone(node, key):
    if key < node.key:
        node.left = remove_zone(node.left, key)
    elif key > node.key:
        node.right = remove_zone(node.right, key)
    else:
        if node.left is None:
            return node.right
        if node.right is None:
            return node.left
        successor = node.right
        while successor.left is not None:
            successor = successor.left
        node.key, node.zone = successor.key, successor.zone
        node.right = remove_zone(node.right, successor.key)
    return balance(node)


def find_overlap(node, zone):
    # [F8] [F9] The right subtree can be queried by its farthest edge once
    # its entry edges are all strictly past the H1 zone's far edge.
    side = zone.side
    far, near = side * zone.far().rounded, side * zone.near().rounded
    while node is not None and side * node.farthest.far().rounded < near:
        other = node.zone
        if side * other.near().rounded <= far:
            node = node.right
        else:
            if side * other.far().rounded < near:
                return other
            if node.right is not None and side * node.right.farthest.far().rounded < near:
                return node.right.farthest
            node = node.left
    return None


def eligible_zones(node, side, side_floor, mid_ceiling, inducement):
    # [F7] [F11] [F14] Traverse just the compatible section of the index, nearest first.
    if (node is None or node.mid_max < side_floor or node.mid_min >= mid_ceiling
            or node.first_departure >= inducement.center.number):
        return
    zone = node.zone
    near = side * zone.near().rounded
    ceiling = side * inducement.level.rounded
    if near < ceiling:
        yield from eligible_zones(node.right, side, side_floor, mid_ceiling, inducement)
    if (side_floor <= near < ceiling and zone.depart.number < inducement.center.number
            and side_floor <= side * zone.mid.rounded < mid_ceiling):
        yield zone
    if near >= side_floor:
        yield from eligible_zones(node.left, side, side_floor, mid_ceiling, inducement)


def swept(side, bar, swing):
    # [F4] [F5] The same candle takes the old extreme and closes back through it.
    if swing is None:
        return False
    wick = bar.low if side == 1 else bar.high
    return side * wick.rounded < side * swing.level.rounded < side * bar.close.rounded


class Box:
    def __init__(self, bar, track_sweeps):
        self.base = bar
        self.low = bar.low
        self.high = bar.high
        self.common_low = bar.low
        self.common_high = bar.high
        self.count = 1
        self.sweeps = {side: None for side in SIDES}
        if track_sweeps:
            self.check_sweeps(bar)

    def check_sweeps(self, bar):
        for side in SIDES:
            if self.sweeps[side] is None and swept(side, bar, self.base.prior_swings[-side]):
                self.sweeps[side] = bar


class Market:
    def __init__(self, span, minor_span):
        self.span = span
        self.minor_span = minor_span
        self.window_size = 2 * max(span, minor_span) + 1
        self.window = []
        self.last = None
        self.main = {side: None for side in SIDES}
        self.minor = {side: [] for side in SIDES}
        self.latest_bos = None
        self.pending = {side: {} for side in SIDES}
        self.untested = {side: LevelQueue() for side in SIDES}
        self.live = {side: None for side in SIDES}
        self.flips = FlipIndex() if minor_span else None
        self.box = None

    def new_rows(self, ctx, timeframe):
        # [D1] Read only the prescribed lookback and convert only unseen rows into state.
        frame = ctx.bars(timeframe, self.window_size)
        if len(frame) == 0:
            return []
        ends = frame["close_time"].to_numpy()
        start = 0 if self.last is None else ends.searchsorted(self.last.end, side="right")
        if start == len(ends):
            return []
        bids = [frame[name].to_numpy()[start:] for name in ("bid_open", "bid_high", "bid_low", "bid_close")]
        asks = [frame[name].to_numpy()[start:] for name in ("ask_open", "ask_high", "ask_low", "ask_close")]
        mids = [(bid + ask) / 2 for bid, ask in zip(bids, asks)]
        return zip(ends[start:], *mids, bids[1], asks[-2])

    def advance(self, row, params, rounding):
        end, opening, high, low, close, bid_high, ask_low = row
        prev = self.last
        number = 1 if prev is None else prev.number + 1
        bar = Bar(number, end, price(opening, rounding), price(high, rounding),
                  price(low, rounding), price(close, rounding), price(bid_high, rounding),
                  price(ask_low, rounding), prev, self.main.copy())
        self.test_zones(bar)
        if self.flips is not None:
            self.flips.advance(bar)
        # [D4] Both formation paths see the structure from the previous close.
        self.range_candidates(bar, params, rounding)
        self.pivot_candidates(bar, params, rounding)
        self.break_structure(bar)
        self.window.append(bar)
        if len(self.window) > self.window_size:
            self.window.pop(0)
        for side in SIDES:
            fresh = self.swing(self.span, side)
            if fresh is not None:
                # [D3] [D7] The new reference applies to the next bar only.
                self.main[side] = fresh
                self.pending[side] = {}
        if self.minor_span:
            self.advance_inducement(bar)
        self.last = bar

    def test_zones(self, bar):
        # [F12] [F13] New departures are inserted only after this test.
        for side, quote in ((1, bar.ask_low), (-1, bar.bid_high)):
            queue = self.untested[side]
            while queue.items and side * quote.rounded <= queue.items[0][0]:
                zone = queue.pop_first()
                zone.tested = bar
                if zone.confirmed is None:
                    self.pending[side].pop(zone, None)
                elif self.flips is None or zone.sweep_bar is not None:
                    self.live[side] = remove_zone(self.live[side], zone_key(zone))

    def swing(self, span, side):
        # [D2] The comparison covers exactly the full left/right confirmation window.
        if len(self.window) < 2 * span + 1:
            return None
        bars = self.window[-(2 * span + 1):]
        center = bars[span]
        neighbors = tuple(bars[:span] + bars[span + 1:])
        extreme = swing_extreme(center, side)
        if all(side * extreme.rounded > side * swing_extreme(bar, side).rounded for bar in neighbors):
            return Swing(center, extreme, neighbors)
        return None

    def advance_inducement(self, bar):
        # [D2] [F6] [F7] Surviving pivots are ordered by both time and oriented price.
        # A newer pivot at or below an older oriented level would have touched
        # the older level on its center bar or prevented its confirmation.
        for side in SIDES:
            levels = self.minor[side]
            wick = bar.low if side == 1 else bar.high
            while levels and side * wick.rounded <= side * levels[-1].level.rounded:
                levels.pop()
            new = self.swing(self.minor_span, -side)
            if new is not None:
                levels.append(new)

    def break_structure(self, bar):
        # [D3] [D7] [F1] Tests have already been applied to previously registered candidates.
        if bar.prev is None:
            return
        for side, reference in self.main.items():
            if reference is None or reference.broken is not None:
                continue
            level = side * reference.level.rounded
            if side * bar.prev.close.rounded <= level < side * bar.close.rounded:
                reference.broken = bar
                self.latest_bos = (side, reference)
                for zone in self.pending[side]:
                    zone.confirmed = bar
                    if self.flips is not None:
                        zone.flip = self.flips.lookup(zone)
                        self.flips.register(zone)
                    if self.flips is None or zone.sweep_bar is not None:
                        self.live[side] = insert_zone(self.live[side], zone_key(zone), zone)
                self.pending[side] = {}

    def register(self, side, low, high, base, depart, pivot, sweep_bar, rounding):
        # [D7] Store the eligible reference before processing its possible BOS.
        reference = self.main[side]
        if reference is None or reference.broken is not None or high.rounded <= low.rounded:
            return
        mid = price((low.raw + high.raw) / 2, rounding)
        zone = Zone(side, low, high, mid, base, depart, pivot, reference,
                    base.prior_swings[-side], sweep_bar)
        self.pending[side][zone] = None
        self.untested[side].push(side * zone.near().rounded, zone)

    def range_candidates(self, bar, params, rounding):
        # [D5] Test the original box first, then extend it or seed a new one.
        box = self.box
        track_sweeps = self.flips is not None
        if box is not None:
            if bar.close.rounded > box.high.rounded:
                side = 1
            elif bar.close.rounded < box.low.rounded:
                side = -1
            else:
                side = 0
            if side:
                if box.count >= params["range_min_bars"]:
                    sweep_bar = box.sweeps[side]
                    if track_sweeps and sweep_bar is None and swept(side, bar, box.base.prior_swings[-side]):
                        sweep_bar = bar
                    self.register(side, box.low, box.high, box.base, bar, False, sweep_bar, rounding)
            else:
                common_low = max(box.common_low, bar.low, key=raw_price)
                common_high = min(box.common_high, bar.high, key=raw_price)
                if common_high.rounded > common_low.rounded:
                    box.common_low, box.common_high = common_low, common_high
                    box.low = min(box.low, bar.low, key=raw_price)
                    box.high = max(box.high, bar.high, key=raw_price)
                    box.count += 1
                    if track_sweeps:
                        box.check_sweeps(bar)
                    return
        self.box = Box(bar, track_sweeps)

    def pivot_candidates(self, bar, params, rounding):
        # [D6] Prefer the contained double base to a single base in the same direction.
        prev = bar.prev
        if prev is None or bar.close.rounded == bar.opening.rounded:
            return
        side = 1 if bar.close.rounded > bar.opening.rounded else -1
        base = prev
        older = prev.prev
        if (params["pivot_max_bars"] == 2 and older is not None
                and prev.high.rounded <= older.high.rounded and prev.low.rounded >= older.low.rounded
                and pivot_break(side, older, (older, prev), bar)):
            base = older
            low = min(older.low, prev.low, key=raw_price)
            high = max(older.high, prev.high, key=raw_price)
            bases = (older, prev)
        elif pivot_break(side, prev, (prev,), bar):
            low, high = prev.low, prev.high
            bases = (prev,)
        else:
            return
        sweep_bar = None
        if self.flips is not None:
            swing = base.prior_swings[-side]
            sweep_bar = next((candle for candle in (*bases, bar) if swept(side, candle, swing)), None)
        self.register(side, low, high, base, bar, True, sweep_bar, rounding)


def raw_price(value):
    return value.raw


def swing_extreme(bar, side):
    return bar.high if side == 1 else bar.low


def pivot_break(side, base, bases, depart):
    return (side * base.close.rounded < side * base.opening.rounded
            and side * depart.close.rounded > max(side * swing_extreme(bar, side).rounded for bar in bases))


@dataclass(frozen=True)
class Band:
    low: Swing
    high: Swing
    middle: Price


def band_for(market, half, rounding):
    # [D8] Use the latest confirmed points, even when they have already broken.
    high, low = market.main[1], market.main[-1]
    if high is None or low is None or high.center is low.center or high.level.rounded <= low.level.rounded:
        return None
    middle = price(low.level.raw + half * (high.level.raw - low.level.raw), rounding)
    return Band(low, high, middle)


def band_floor(side, band):
    return band.low.level.rounded if side == 1 else -band.high.level.rounded


def in_band(zone, band):
    # [D9] [F11] Include the far edge and exclude the midpoint.
    return (band is not None
            and band_floor(zone.side, band) <= zone.side * zone.mid.rounded < zone.side * band.middle.rounded)


def last_inducement(levels, side, close):
    # [F7] Points behind the close cannot be used, even if not yet touched by a wick.
    lo, hi = 0, len(levels)
    while lo < hi:
        mid = (lo + hi) // 2
        if side * levels[mid].level.rounded < side * close.rounded:
            lo = mid + 1
        else:
            hi = mid
    return levels[lo - 1] if lo else None


@dataclass(frozen=True)
class RankedZone:
    zone: Zone
    overlap: Zone | None
    distance: Price
    score: int | None


def select_zone(node, h4_zones, side, band, inducement, bar, rounding):
    # [F14] F1, F5, F13 are enforced by the live index. F10 is enforced by side.
    if node is None or band is None or inducement is None:
        return None, []
    score_limit = int(node.has_flip) + int(h4_zones is not None)
    best_key, best = None, None
    compared = []
    cutoff_level = None
    for zone in eligible_zones(node, side, band_floor(side, band), side * band.middle.rounded, inducement):
        entry_level = zone.near()
        if cutoff_level is not None and entry_level.rounded != cutoff_level:
            break
        distance = price(abs(entry_level.raw - bar.close.raw), rounding)
        if best is not None and best.score == score_limit and distance.rounded > best.distance.rounded:
            # Prices inside a rounded level can still give different distances.
            cutoff_level = entry_level.rounded
            compared.append(RankedZone(zone, None, distance, None))
            continue
        overlap = find_overlap(h4_zones, zone)
        score = int(zone.flip is not None) + int(overlap is not None)
        ranked = RankedZone(zone, overlap, distance, score)
        compared.append(ranked)
        key = (-score, distance.rounded, -zone.depart.number, -int(zone.pivot))
        if best is None or key < best_key:
            best, best_key = ranked, key
    return best, compared


def snapshot_price(snap, name, value):
    snap[name] = value.raw
    snap[f"{name}_r"] = value.rounded


def snapshot_bar(snap, prefix, bar):
    for suffix, candle in (("", bar), ("_prev", bar.prev)):
        if candle is None:
            continue
        snap[f"{prefix}time{suffix}"] = str(candle.end)
        for name, value in (("opening", candle.opening), ("high", candle.high), ("low", candle.low),
                            ("close", candle.close), ("bid_high", candle.bid_high), ("ask_low", candle.ask_low)):
            snapshot_price(snap, f"{prefix}{name}{suffix}", value)


def snapshot_swing(snap, prefix, swing, extreme_side):
    snapshot_price(snap, prefix, swing.level)
    snap[f"{prefix}_time"] = str(swing.center.end)
    for index, bar in enumerate(swing.neighbors):
        snapshot_price(snap, f"{prefix}_neighbor_{index}", swing_extreme(bar, extreme_side))


def snapshot_zone(snap, prefix, zone):
    snapshot_price(snap, f"{prefix}low", zone.low)
    snapshot_price(snap, f"{prefix}high", zone.high)
    snapshot_price(snap, f"{prefix}mid", zone.mid)
    snap[f"{prefix}base_time"] = str(zone.base.end)
    snap[f"{prefix}departure_time"] = str(zone.depart.end)
    snap[f"{prefix}confirmation_time"] = str(zone.confirmed.end)
    snap[f"{prefix}pivot"] = zone.pivot


def entry_snapshot(winner, compared, inducement, bar, h4, band):
    zone = winner.zone
    snap = {"flip": zone.flip is not None, "h4_overlap": winner.overlap is not None,
            "h4_direction": h4.latest_bos[0], "score": winner.score}
    snapshot_bar(snap, "", bar)
    snapshot_bar(snap, "departure_", zone.depart)
    snapshot_bar(snap, "bos_", zone.confirmed)
    snapshot_bar(snap, "sweep_", zone.sweep_bar)
    snapshot_bar(snap, "h4_", h4.last)
    snapshot_bar(snap, "h4_bos_", h4.latest_bos[1].broken)
    snapshot_zone(snap, "zone_", zone)
    snapshot_swing(snap, "bos_level", zone.reference, zone.side)
    snapshot_swing(snap, "sweep_level", zone.sweep_level, -zone.side)
    snapshot_swing(snap, "inducement", inducement, -zone.side)
    snapshot_swing(snap, "h4_bos_level", h4.latest_bos[1], zone.side)
    snapshot_swing(snap, "band_low", band.low, -1)
    snapshot_swing(snap, "band_high", band.high, 1)
    snapshot_price(snap, "band_mid", band.middle)
    snapshot_price(snap, "distance", winner.distance)
    snapshot_price(snap, "pending_price", zone.near())
    if zone.flip is not None:
        snapshot_zone(snap, "opposite_", zone.flip.opponent)
        snapshot_bar(snap, "flip_crossing_", zone.flip.opponent.first_crossing)
        snapshot_bar(snap, "flip_contact_", zone.flip.contact)
    if winner.overlap is not None:
        snapshot_zone(snap, "overlap_", winner.overlap)
    for index, choice in enumerate(compared):
        prefix = f"rank_{index}_"
        snapshot_zone(snap, prefix, choice.zone)
        snapshot_price(snap, f"{prefix}distance", choice.distance)
        if choice.score is not None:
            snap[f"{prefix}score"] = choice.score
            snap[f"{prefix}flip"] = choice.zone.flip is not None
            snap[f"{prefix}h4_overlap"] = choice.overlap is not None
            if choice.overlap is not None:
                snapshot_price(snap, f"{prefix}overlap_low", choice.overlap.low)
                snapshot_price(snap, f"{prefix}overlap_high", choice.overlap.high)
    return snap


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            bounds = RANGES.get(name)
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            elif bounds is not None and all(isinstance(bound, int) for bound in bounds):
                valid_type = isinstance(value, int) and not isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
            if bounds is None:
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue
            if not valid_type:
                raise ValueError(f"{name} 的參數型別無效")
            lower, upper = bounds
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper}（含端點）")
            self.params[name] = value
        self.h1 = Market(self.params["structure_span"], self.params["inducement_span"])
        self.h4 = Market(self.params["structure_span"], 0)
        self.order_zone = None

    def on_bar(self, ctx):
        # [D1] At a shared close H4 is processed before H1, including during initialization.
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        rounding = ctx.round_price
        work = [(row[0], 0, row) for row in self.h4.new_rows(ctx, "H4")]
        work.extend((row[0], 1, row) for row in self.h1.new_rows(ctx, "H1"))
        for _, priority, row in sorted(work):
            market = self.h4 if priority == 0 else self.h1
            market.advance(row, self.params, rounding)

        bar = self.h1.last
        if bar is None or bar.end != ctx.now:
            return None
        band = band_for(self.h4, self.params["swing_half"], rounding)
        # [D8] [F10] Direction changes only at an H4 BOS.
        side = self.h4.latest_bos[0] if self.h4.latest_bos is not None else 0
        if ctx.order is not None:
            # [E4] A live order is only rechecked for F10, F11 and F13.
            zone = self.order_zone
            if zone.tested is not None:
                return CancelOrder("F13 區域已測試")
            if zone.side != side:
                return CancelOrder("F10 H4 方向不符")
            if not in_band(zone, band):
                return CancelOrder("F11 折溢價位置不符")
            return None

        self.order_zone = None
        # [E3] [X2] Existing positions exit via the engine's attached stop or target.
        if ctx.position is not None or not side or band is None:
            return None
        inducement = last_inducement(self.h1.minor[side], side, bar.close)
        winner, compared = select_zone(self.h1.live[side], self.h4.live[side], side,
                                       band, inducement, bar, rounding)
        if winner is None:
            return None

        zone = winner.zone
        direction = "long" if side == 1 else "short"  # [E1] [E2]
        entry = zone.near().raw  # [E3]
        stop = zone.far().raw - side * self.params["stop_buffer"] * POINT_PRICE  # [S1]
        risk = abs(entry - stop)
        target = entry + side * self.params["reward_multiple"] * risk  # [X1] [X2]
        snap = entry_snapshot(winner, compared, inducement, bar, self.h4, band)
        snap.update({"planned_risk": risk, "stop": stop, "target": target})
        self.order_zone = zone
        # [E4] Omitting expiry keeps the order live until fill or cancellation.
        return PlaceOrder("limit", direction, entry, stop, target,
                          size_factor=self.params["size_fraction"], indicators=snap)  # [P1]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
