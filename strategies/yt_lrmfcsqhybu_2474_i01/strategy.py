"""日線結構區與四小時雙底雙頂反轉。"""
from __future__ import annotations

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "daily_lookback": 252,
    "daily_pivot_span": 2,
    "entry_pivot_span": 1,
    "atr_period": 14,
    "zone_atr_tolerance": 0.5,
    "min_tests": 2,
    "hammer_main_wick_ratio": 2.0,
    "hammer_other_wick_ratio": 1.0,
    "stop_atr_multiple": 1.0,
    "target_risk_multiple": 1.4,
    "base_size_fraction": 1.0,
}
RANGES = {'daily_lookback': (126, 378), 'daily_pivot_span': (1, 4), 'entry_pivot_span': (1, 3), 'atr_period': (10, 21), 'zone_atr_tolerance': (0.25, 0.75), 'min_tests': (2, 4), 'hammer_main_wick_ratio': (1.5, 3.0), 'hammer_other_wick_ratio': (0.25, 1.25), 'stop_atr_multiple': (0.5, 1.5), 'target_risk_multiple': (1.1, 1.8), 'base_size_fraction': (0.5, 1.0)}

POSITION_PRIORITY = ("flip", "origin", "countertrend")
QUOTE_COLUMNS = (
    ("bid_open", "ask_open"),
    ("bid_high", "ask_high"),
    ("bid_low", "ask_low"),
    ("bid_close", "ask_close"),
)


class Price(NamedTuple):
    raw: float
    rounded: float | None


def price(ctx, value):
    # [D1] Keep the original value for arithmetic and the rounded value for comparisons.
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else None)


class Candle(NamedTuple):
    time: np.datetime64
    opening: Price
    high: Price
    low: Price
    close: Price
    bid_close: float
    ask_close: float

    def valid(self):
        return all(p.rounded is not None for p in (self.opening, self.high, self.low, self.close))


class Pivot(NamedTuple):
    index: int
    candle: Candle
    window: tuple


class WilderATR:
    def __init__(self, period):
        self.period = period
        self.prev_close = None
        self.seed_count = 0
        self.seed_sum = 0.0
        self.value = None
        self.previous_value = None

    def advance(self, candle):
        # [D5] The next valid bar after a reset starts with its own high minus low.
        self.previous_value = self.value
        if not candle.valid():
            self.prev_close = None
            self.seed_count = 0
            self.seed_sum = 0.0
            self.value = None
            return

        high, low = candle.high.raw, candle.low.raw
        tr = high - low
        if self.prev_close is not None:
            tr = max(tr, abs(high - self.prev_close), abs(low - self.prev_close))
        self.prev_close = candle.close.raw
        if self.value is not None:
            self.value = (self.value * (self.period - 1) + tr) / self.period
        else:
            self.seed_count += 1
            self.seed_sum += tr
            if self.seed_count == self.period:
                self.value = self.seed_sum / self.period


class BarHistory:
    def __init__(self, limit, atr_period):
        self.limit = limit
        self.last_close_time = None
        self.count = 0
        self.candles = []
        self.atr = WilderATR(atr_period)

    def collect(self, ctx, timeframe, lookback, now):
        # [D1] Preserve bar adjacency as delivered, including across market closures.
        bars = ctx.bars(timeframe, lookback)
        if bars.empty:
            return
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        end = int(times.searchsorted(now, side="right"))
        start = 0
        if self.last_close_time is not None:
            start = int(times.searchsorted(self.last_close_time, side="right"))
        if start >= end:
            return

        bids, asks = zip(*(
            (bars[bid].to_numpy(dtype=float, na_value=np.nan)[start:end],
             bars[ask].to_numpy(dtype=float, na_value=np.nan)[start:end])
            for bid, ask in QUOTE_COLUMNS
        ))
        mids = tuple((bid + ask) * 0.5 for bid, ask in zip(bids, asks))
        for time, mid, bid_close, ask_close in zip(times[start:end], zip(*mids), bids[-1], asks[-1]):
            opening, high, low, close = (price(ctx, value) for value in mid)
            yield Candle(time, opening, high, low, close, float(bid_close), float(ask_close))

    def advance(self, candle):
        self.candles.append(candle)
        if len(self.candles) > self.limit:
            self.candles.pop(0)
        self.last_close_time = candle.time
        self.count += 1
        self.atr.advance(candle)  # [D5]

    def swing(self, side, span):
        # [D3] [E5] A pivot is confirmed only when its whole window is available.
        length = span * 2 + 1
        if len(self.candles) < length:
            return None
        window = tuple(self.candles[-length:])
        if any(not candle.valid() for candle in window):  # [D1]
            return None
        center = window[span]
        neighbors = window[:span] + window[span + 1:]
        if side == "low":
            confirmed = center.low.rounded < min(bar.low.rounded for bar in neighbors)
        else:
            confirmed = center.high.rounded > max(bar.high.rounded for bar in neighbors)
        if confirmed:
            return Pivot(self.count - 1 - span, center, window)
        return None


class ZoneTest(NamedTuple):
    pivot: Pivot
    gap: Price
    lower: float
    upper: float


class ZoneProfile:
    def __init__(self, tests):
        # [D4] A tree over distance order supports both a tolerance prefix and window expiry.
        self.tests = tuple(sorted(tests, key=lambda test: test.gap.rounded))
        self.gaps = np.asarray([test.gap.rounded for test in self.tests])
        self.leaf = 1 << (len(self.tests) - 1).bit_length()
        self.positions = {test.pivot.index: self.leaf + index for index, test in enumerate(self.tests)}
        self.empty = (0, float("inf"), -float("inf"))
        self.tree = [self.empty] * (self.leaf * 2)
        for index, test in enumerate(self.tests, self.leaf):
            self.tree[index] = (1, test.lower, test.upper)
        for index in range(self.leaf - 1, 0, -1):
            self.refresh(index)

    def refresh(self, index):
        left, right = index * 2, index * 2 + 1
        self.tree[index] = combine_bounds(self.tree[left], self.tree[right])

    def expire(self, pivot_index):
        index = self.positions.pop(pivot_index, None)
        if index is None:
            return
        self.tree[index] = self.empty
        while index > 1:
            index //= 2
            self.refresh(index)

    def bounds(self, end):
        left, right = self.leaf, self.leaf + end
        result = self.empty
        while left < right:
            if left % 2:
                result = combine_bounds(result, self.tree[left])
                left += 1
            if right % 2:
                right -= 1
                result = combine_bounds(result, self.tree[right])
            left //= 2
            right //= 2
        return result


def combine_bounds(left, right):
    return left[0] + right[0], min(left[1], right[1]), max(left[-1], right[-1])


class Zone(NamedTuple):
    anchor: Pivot
    side: str
    lower: Price
    upper: Price
    tolerance: Price
    tests_by_distance: tuple
    count: int
    distance_end: int
    oldest_index: int


class Candidate(NamedTuple):
    direction: str
    kind: str
    zone: Zone
    trend_highs: tuple
    trend_lows: tuple
    atr: float
    atr_prev: float | None
    daily_bar: Candle
    daily_prev: Candle
    impulse_start: Pivot | None
    impulse_end: Pivot | None
    crossing: tuple
    limit: Pivot | None


def overlaps(candle, lower, upper):
    # [E4] [E5] Both intervals include their endpoints.
    return candle.low.rounded <= upper.rounded and candle.high.rounded >= lower.rounded


def guards(direction, candle, lower, upper):
    # [E4] Only the close must stay inside the outer edge.
    if direction == "long":
        return candle.close.rounded >= lower.rounded
    return candle.close.rounded <= upper.rounded


class Formation:
    def __init__(self, first, first_candidate, lower, upper, guard_bar):
        self.first = first
        self.first_candidate = first_candidate
        self.lower = lower
        self.upper = upper
        self.guard_bar = guard_bar
        self.extreme_bar = first.candle
        self.second = None

    def advance(self, current, delayed, swing):
        direction = self.first_candidate.direction
        # [E4] [E6] Invalidate before testing the next newly confirmed swing.
        if not guards(direction, current, self.lower, self.upper):
            return False
        if direction == "long":
            self.guard_bar = min(self.guard_bar, current, key=lambda bar: bar.close.rounded)
        else:
            self.guard_bar = max(self.guard_bar, current, key=lambda bar: bar.close.rounded)
        if self.second is not None:
            return True

        # [S1] Advance through center bars, so bars after the second center never enter the extreme.
        if direction == "long":
            self.extreme_bar = min(self.extreme_bar, delayed, key=lambda bar: bar.low.raw)
        else:
            self.extreme_bar = max(self.extreme_bar, delayed, key=lambda bar: bar.high.raw)
        if swing is not None and swing.index > self.first.index:
            # [E4] [E6] The first subsequent same-side swing is the only second-swing attempt.
            if not overlaps(swing.candle, self.lower, self.upper):
                return False
            self.second = swing
        return True


class Trigger(NamedTuple):
    direction: str
    patterns: tuple
    body: Price
    main_wick: Price
    other_wick: Price
    main_required: Price
    other_allowed: Price


def capture_price(snapshot, name, value):
    snapshot[name] = value.raw if value.rounded is not None else None
    snapshot[f"{name}_r"] = value.rounded


def capture_candle(snapshot, prefix, candle, suffix=""):
    snapshot[f"{prefix}_time{suffix}"] = str(candle.time)
    for field, value in (("opening", candle.opening), ("high", candle.high),
                         ("low", candle.low), ("close", candle.close)):
        capture_price(snapshot, f"{prefix}_{field}{suffix}", value)


def capture_pivot(snapshot, prefix, pivot, side):
    capture_candle(snapshot, prefix, pivot.candle)
    snapshot[f"{prefix}_confirmation_time"] = str(pivot.window[-1].time)
    for index, bar in enumerate(pivot.window):
        if bar.time != pivot.candle.time:
            level = bar.low if side == "low" else bar.high
            capture_price(snapshot, f"{prefix}_neighbor_{index}_{side}", level)


def capture_candidate(ctx, snapshot, prefix, candidate):
    zone = candidate.zone
    snapshot[f"{prefix}_kind"] = candidate.kind
    snapshot[f"{prefix}_test_count"] = zone.count
    capture_price(snapshot, f"{prefix}_lower", zone.lower)
    capture_price(snapshot, f"{prefix}_upper", zone.upper)
    capture_price(snapshot, f"{prefix}_tolerance", zone.tolerance)
    capture_price(snapshot, f"{prefix}_d1_atr", price(ctx, candidate.atr))
    if candidate.atr_prev is not None:
        capture_price(snapshot, f"{prefix}_d1_atr_prev", price(ctx, candidate.atr_prev))
    capture_candle(snapshot, f"{prefix}_d1", candidate.daily_bar)
    capture_candle(snapshot, f"{prefix}_d1", candidate.daily_prev, "_prev")
    for side, points in (("high", candidate.trend_highs), ("low", candidate.trend_lows)):
        capture_pivot(snapshot, f"{prefix}_trend_{side}_prev", points[0], side)
        capture_pivot(snapshot, f"{prefix}_trend_{side}", points[-1], side)
    capture_pivot(snapshot, f"{prefix}_anchor", zone.anchor, zone.side)
    members = (test for test in zone.tests_by_distance[:zone.distance_end]
               if test.pivot.index >= zone.oldest_index)
    for index, test in enumerate(members):
        test_prefix = f"{prefix}_test_{index}"
        snapshot[f"{test_prefix}_time"] = str(test.pivot.candle.time)
        level = test.pivot.candle.low if zone.side == "low" else test.pivot.candle.high
        capture_price(snapshot, f"{test_prefix}_level", level)
        capture_price(snapshot, f"{test_prefix}_gap", test.gap)
        capture_price(snapshot, f"{test_prefix}_lower", price(ctx, test.lower))
        capture_price(snapshot, f"{test_prefix}_upper", price(ctx, test.upper))
    if candidate.crossing:
        previous, crossed = candidate.crossing
        capture_candle(snapshot, f"{prefix}_cross", crossed)
        capture_candle(snapshot, f"{prefix}_cross", previous, "_prev")
    if candidate.impulse_start is not None:
        start_side = "low" if candidate.direction == "long" else "high"
        end_side = "high" if start_side == "low" else "low"
        capture_pivot(snapshot, f"{prefix}_impulse_start", candidate.impulse_start, start_side)
        capture_pivot(snapshot, f"{prefix}_impulse_end", candidate.impulse_end, end_side)
    if candidate.limit is not None:
        capture_pivot(snapshot, f"{prefix}_countertrend_limit", candidate.limit, zone.side)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = dict(DEFAULTS)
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
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
                continue

            lower, upper = bounds
            if not valid_type:
                raise ValueError(f"{name} 的參數型別不合法，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 須介於 {lower!r} 與 {upper!r}，收到 {value!r}")
            self.params[name] = value

        daily_lookback = self.params["daily_lookback"]
        atr_period = self.params["atr_period"]
        h4_span = self.params["entry_pivot_span"]
        self.h4_lookback = max(atr_period + 1, h4_span * 2 + 1)
        self.daily = BarHistory(daily_lookback, atr_period)
        self.h4 = BarHistory(h4_span * 2 + 1, atr_period)
        self.daily_pivots = {"low": [], "high": []}
        self.zone_profiles = {"low": {}, "high": {}}
        self.candidates = {}
        self.candidate_frames = []
        self.formations = {}

    def advance_daily(self, ctx, candle):
        self.daily.advance(candle)
        span = self.params["daily_pivot_span"]
        # [D3] The center's left flank must remain inside the D1 lookback.
        oldest = self.daily.count - len(self.daily.candles) + span
        for side in ("low", "high"):
            pivots = self.daily_pivots[side]
            profiles = self.zone_profiles[side]
            if pivots and pivots[0].index < oldest:
                expired = pivots.pop(0).index
                del profiles[expired]
                # [D4] Remove expired members without recomputing historical gaps.
                for profile in profiles.values():
                    profile.expire(expired)

            anchor = self.daily.swing(side, span)
            if anchor is None:
                continue
            # [D4] Build the distance profile once when the anchor confirms.
            tests = []
            for member in (*pivots, anchor):
                bar = member.candle
                if side == "low":
                    gap = price(ctx, abs(bar.low.raw - anchor.candle.low.raw))
                    lower, upper = bar.low.raw, min(bar.opening.raw, bar.close.raw)
                else:
                    gap = price(ctx, abs(bar.high.raw - anchor.candle.high.raw))
                    lower, upper = max(bar.opening.raw, bar.close.raw), bar.high.raw
                tests.append(ZoneTest(member, gap, lower, upper))
            profiles[anchor.index] = ZoneProfile(tests)
            pivots.append(anchor)

    def trend(self):
        # [D2] [D3] Both strict comparisons use the two newest confirmed pivots of that side.
        highs, lows = self.daily_pivots["high"], self.daily_pivots["low"]
        if len(highs) < 2 or len(lows) < 2:
            return None
        high, high_prev = highs[-1].candle.high.rounded, highs[-2].candle.high.rounded
        low, low_prev = lows[-1].candle.low.rounded, lows[-2].candle.low.rounded
        if high > high_prev and low > low_prev:
            return "long"
        if high < high_prev and low < low_prev:
            return "short"
        return None

    def zone_for(self, ctx, anchor, side, tolerance):
        # [D4] [F1] Select the tests within the current D1 ATR tolerance, including equality.
        profile = self.zone_profiles[side][anchor.index]
        end = int(profile.gaps.searchsorted(tolerance.rounded, side="right"))
        count, lower, upper = profile.bounds(end)
        if count < self.params["min_tests"]:
            return None
        oldest = self.daily.count - len(self.daily.candles) + self.params["daily_pivot_span"]
        return Zone(anchor, side, price(ctx, lower), price(ctx, upper), tolerance,
                    profile.tests, count, end, oldest)

    def flip_zone(self, zones, direction, start, end):
        if not zones:
            return None, ()

        # [E3] All these anchors precede the start center. With the fixed D1 pivot span,
        # the latest possible anchor confirmation is the first bar after the start center.
        offset = self.daily.count - len(self.daily.candles)
        bars = self.daily.candles[start.index - offset:end.index - offset + 1]
        closes = np.asarray([bar.close.rounded for bar in bars], dtype=float)
        previous, current = closes[:-1], closes[1:]
        if direction == "long":
            ranked = sorted(zones, key=lambda zone: (zone.upper.rounded, zone.anchor.index))
            levels = np.asarray([zone.upper.rounded for zone in ranked])
            left = levels.searchsorted(previous, side="left")
            right = levels.searchsorted(current, side="left")
            best = right - 1
        else:
            ranked = sorted(zones, key=lambda zone: (zone.lower.rounded, -zone.anchor.index))
            levels = np.asarray([zone.lower.rounded for zone in ranked])
            left = levels.searchsorted(current, side="right")
            right = levels.searchsorted(previous, side="right")
            best = left
        # [D1] A crossing requires both adjacent closes, including across market closures.
        crossings = np.flatnonzero(np.isfinite(previous) & np.isfinite(current) & (left < right))
        if len(crossings):
            index = int(crossings[-1])
            return ranked[best[index]], (bars[index], bars[index + 1])
        return None, ()

    def daily_candidates(self, ctx):
        # [D4] [E3] Only a new D1 close can change daily candidates.
        atr = self.daily.atr.value
        direction = self.trend()
        if atr is None or direction is None:
            return {}
        tolerance = price(ctx, atr * self.params["zone_atr_tolerance"])
        # [E1] [E2] A bullish impulse starts at a low and a bearish impulse starts at a high.
        origin_side, end_side = ("low", "high") if direction == "long" else ("high", "low")
        opposite = "short" if direction == "long" else "long"
        origins, ends = self.daily_pivots[origin_side], self.daily_pivots[end_side]
        end = ends[-1]
        start = next((pivot for pivot in reversed(origins) if pivot.index < end.index), None)
        candidates = {}
        highs = tuple(self.daily_pivots["high"][-2:])
        lows = tuple(self.daily_pivots["low"][-2:])

        def record(side_direction, kind, zone, impulse_start=None, impulse_end=None, crossing=(), limit=None):
            if zone is not None:
                key = (side_direction, kind, zone.anchor.candle.time)
                candidates[key] = Candidate(side_direction, kind, zone, highs, lows, atr,
                                            self.daily.atr.previous_value, self.daily.candles[-1],
                                            self.daily.candles[-2], impulse_start, impulse_end, crossing, limit)

        if start is not None:
            # [E1] [E2] [E3] The origin and most recent eligible flip are separate positions.
            record(direction, "origin", self.zone_for(ctx, start, origin_side, tolerance), start, end)
            earlier = (pivot for pivot in ends if pivot.index < start.index)
            zones = [self.zone_for(ctx, pivot, end_side, tolerance) for pivot in earlier]
            flip, crossing = self.flip_zone([zone for zone in zones if zone is not None], direction, start, end)
            record(direction, "flip", flip, start, end, crossing)

        # [E1] [E2] [E3] Search below the latest low for a long and above the latest high for a short.
        limit = end
        zones = (self.zone_for(ctx, pivot, end_side, tolerance) for pivot in ends[:-1])
        if opposite == "long":
            eligible = (zone for zone in zones if zone is not None
                        and zone.upper.rounded < limit.candle.low.rounded)
            next_zone = max(eligible, key=lambda zone: (zone.upper.rounded, zone.anchor.index), default=None)
        else:
            eligible = (zone for zone in zones if zone is not None
                        and zone.lower.rounded > limit.candle.high.rounded)
            next_zone = min(eligible, key=lambda zone: (zone.lower.rounded, -zone.anchor.index), default=None)
        record(opposite, "countertrend", next_zone, limit=limit)
        return candidates

    def first_formation(self, ctx, key, pivot, span):
        # [E5] Use the zone at the center close and require uninterrupted candidate identity.
        if (pivot is None or len(self.candidate_frames) < span + 1
                or any(key not in frame for frame in self.candidate_frames)):
            return None
        candidate = self.candidate_frames[0][key]
        first_bar = pivot.candle
        if not overlaps(first_bar, candidate.zone.lower, candidate.zone.upper):
            return None
        right = pivot.window[span + 1:]
        # [E4] [E5] The right flank has already closed, so check every one of its closes.
        if candidate.direction == "long":
            lower = first_bar.low
            upper = price(ctx, min(first_bar.opening.raw, first_bar.close.raw))
            guard_bar = min(right, key=lambda bar: bar.close.rounded)
        else:
            lower = price(ctx, max(first_bar.opening.raw, first_bar.close.raw))
            upper = first_bar.high
            guard_bar = max(right, key=lambda bar: bar.close.rounded)
        if guards(candidate.direction, guard_bar, lower, upper):
            return Formation(pivot, candidate, lower, upper, guard_bar)
        return None

    def reversal_trigger(self, ctx, current, previous):
        # [E7] [E8] Candle color, shadows, engulfing and breakout all compare rounded values.
        opening, close = current.opening, current.close
        if opening.rounded == close.rounded:
            return None
        direction = "long" if close.rounded > opening.rounded else "short"
        lower, upper = sorted((opening.raw, close.raw))
        body = price(ctx, upper - lower)
        lower_wick = price(ctx, lower - current.low.raw)
        upper_wick = price(ctx, current.high.raw - upper)
        main_wick, other_wick = (lower_wick, upper_wick) if direction == "long" else (upper_wick, lower_wick)
        main_required = price(ctx, self.params["hammer_main_wick_ratio"] * body.raw)
        other_allowed = price(ctx, self.params["hammer_other_wick_ratio"] * body.raw)
        patterns = []
        if main_wick.rounded >= main_required.rounded and other_wick.rounded <= other_allowed.rounded:
            patterns.append("hammer")
        if previous is not None and previous.valid():
            prev_open, prev_close = previous.opening.rounded, previous.close.rounded
            if direction == "long":
                engulf = (prev_close < prev_open and opening.rounded <= prev_close and close.rounded >= prev_open
                          and (opening.rounded < prev_close or close.rounded > prev_open))
                breakout = close.rounded > previous.high.rounded
            else:
                engulf = (prev_close > prev_open and opening.rounded >= prev_close and close.rounded <= prev_open
                          and (opening.rounded > prev_close or close.rounded < prev_open))
                breakout = close.rounded < previous.low.rounded
            if engulf:
                patterns.append("engulfing")
            if breakout:
                patterns.append("breakout")
        if patterns:
            return Trigger(direction, tuple(patterns), body, main_wick, other_wick, main_required, other_allowed)
        return None

    def advance_formations(self, ctx, current, previous):
        # [D1] [E6] Clear missing bars and candidate gaps even when a position is open.
        if not current.valid():
            self.candidate_frames.clear()
            self.formations.clear()
            return (), None
        span = self.params["entry_pivot_span"]
        self.candidate_frames.append(self.candidates)
        if len(self.candidate_frames) > span + 1:
            self.candidate_frames.pop(0)
        if not self.candidates:
            self.formations.clear()
            return (), None

        pivots = {"long": self.h4.swing("low", span), "short": self.h4.swing("high", span)}
        retained, ready = {}, []
        for key, candidate in self.candidates.items():
            pivot = pivots[candidate.direction]
            shape = self.formations.get(key)
            if shape is not None and not shape.advance(current, self.h4.candles[-1 - span], pivot):
                shape = None
            if shape is None:
                shape = self.first_formation(ctx, key, pivot, span)
            if shape is not None:
                retained[key] = shape
                if shape.second is not None and current.time > shape.second.candle.time:  # [E8]
                    ready.append((key, shape))

        trigger = self.reversal_trigger(ctx, current, previous) if ready else None
        triggered = []
        if trigger is not None:
            for key, shape in ready:
                if key[0] == trigger.direction:
                    triggered.append((self.candidates[key], shape))
                    del retained[key]  # [E6] Consume the first trigger before evaluating entry filters.
        self.formations = retained
        return triggered, trigger

    def entry(self, ctx, current, previous, triggered, trigger):
        # [F2] Position and order checks follow the shape and trigger updates.
        atr = self.h4.atr.value
        if not triggered or ctx.position is not None or ctx.order is not None or atr is None:
            return None
        direction = trigger.direction
        reference = price(ctx, current.ask_close if direction == "long" else current.bid_close)  # [X2]
        if reference.rounded is None:
            return None

        eligible, tested = [], []
        distance = self.params["stop_atr_multiple"] * atr
        for candidate, shape in triggered:
            # [S1] [F2] The original stop is sent only if it is on the required side after rounding.
            if direction == "long":
                extreme = shape.extreme_bar.low
                stop = price(ctx, extreme.raw - distance)
                valid = stop.rounded < reference.rounded
                edge = shape.first_candidate.zone.upper
                priority = edge.rounded
            else:
                extreme = shape.extreme_bar.high
                stop = price(ctx, extreme.raw + distance)
                valid = stop.rounded > reference.rounded
                edge = shape.first_candidate.zone.lower
                priority = -edge.rounded
            tested.append((candidate.kind, stop, edge))
            if valid:
                rank = (priority, -POSITION_PRIORITY.index(candidate.kind))  # [E9]
                eligible.append((rank, candidate, shape, stop, extreme))
        if not eligible:
            return None

        # [E9] Rank by the original H4 center's zone edge, after checking each stop.
        _, candidate, shape, stop, extreme = max(eligible, key=lambda item: item[0])
        # [X1] [X2] The engine carries the two fixed prices and executes either exit.
        target = reference.raw + self.params["target_risk_multiple"] * (reference.raw - stop.raw)

        snapshot = {"atr_seed": "sma_of_first_true_ranges", "atr_method": "wilder_incremental_full_ohlc_reset",
                    "trigger_patterns": ",".join(trigger.patterns), "min_tests": self.params["min_tests"]}
        capture_candle(snapshot, "h4", current)
        if previous is not None:
            capture_candle(snapshot, "h4", previous, "_prev")
            prev_reference = previous.ask_close if direction == "long" else previous.bid_close
            capture_price(snapshot, "entry_reference_prev", price(ctx, prev_reference))
        capture_price(snapshot, "h4_atr", price(ctx, atr))
        if self.h4.atr.previous_value is not None:
            capture_price(snapshot, "h4_atr_prev", price(ctx, self.h4.atr.previous_value))
        for name, value in (("entry_reference", reference), ("stop", stop), ("target", price(ctx, target)),
                            ("formation_extreme", extreme), ("termination_lower", shape.lower),
                            ("termination_upper", shape.upper), ("guard_close", shape.guard_bar.close),
                            ("body", trigger.body), ("main_wick", trigger.main_wick),
                            ("other_wick", trigger.other_wick), ("main_wick_required", trigger.main_required),
                            ("other_wick_allowed", trigger.other_allowed)):
            capture_price(snapshot, name, value)
        snapshot["formation_extreme_time"] = str(shape.extreme_bar.time)
        snapshot["guard_close_time"] = str(shape.guard_bar.time)
        pivot_side = "low" if direction == "long" else "high"
        capture_pivot(snapshot, "h4_first", shape.first, pivot_side)
        capture_pivot(snapshot, "h4_second", shape.second, pivot_side)
        capture_candidate(ctx, snapshot, "candidate", candidate)
        capture_candidate(ctx, snapshot, "first_candidate", shape.first_candidate)
        for kind, tested_stop, edge in tested:
            capture_price(snapshot, f"{kind}_tested_stop", tested_stop)
            capture_price(snapshot, f"{kind}_priority_edge", edge)

        # [P1] The engine applies this factor to its configured base position size.
        return Open(direction, stop=stop.raw, target=target, indicators=snapshot,
                    size_factor=self.params["base_size_fraction"])

    def on_bar(self, ctx):
        if ctx.timeframe != "H4":  # [D1]
            return None
        now = ctx.now.to_datetime64()
        daily_changed = False
        for candle in self.daily.collect(ctx, "D1", self.params["daily_lookback"], now):
            self.advance_daily(ctx, candle)  # [D1] Include a D1 that closes at this H4 close.
            daily_changed = True
        if daily_changed:
            self.candidates = self.daily_candidates(ctx)

        for candle in self.h4.collect(ctx, "H4", self.h4_lookback, now):
            previous = self.h4.candles[-1] if self.h4.candles else None
            self.h4.advance(candle)  # [D5] On the first call this also warms up on earlier bars.
            if candle.time == now:
                triggered, trigger = self.advance_formations(ctx, candle, previous)
                return self.entry(ctx, candle, previous, triggered, trigger)
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
