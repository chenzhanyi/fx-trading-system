"""EURUSD 日線順勢價值區與雙問入場。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series, sma


DEFAULTS = {
    "structure_bars": 120,
    "swing_span": 2,
    "ma_period": 50,
    "atr_period": 20,
    "touch_atr": 0.10,
    "ma_prior_tests": 2,
    "flip_tests": 3,
    "close_tail": 0.20,
    "size_bars": 3,
    "size_ratio": 1.0,
    "stop_atr": 1.0,
    "target_atr": 0.15,
}

RANGES = {
    "structure_bars": (90, 180),
    "swing_span": (1, 3),
    "ma_period": (40, 60),
    "atr_period": (15, 25),
    "touch_atr": (0.05, 0.20),
    "ma_prior_tests": (2, 4),
    "close_tail": (0.10, 0.20),
    "size_bars": (2, 3),
    "size_ratio": (1.0, 1.25),
    "stop_atr": (0.75, 1.25),
    "target_atr": (0.05, 0.25),
}

COUNT_PARAMS = {
    "structure_bars", "swing_span", "ma_period", "atr_period",
    "ma_prior_tests", "flip_tests", "size_bars",
}
ZONE_PRIORITY = {"horizontal": 0, "ma": 1, "trendline": 2}  # [E4]


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price(ctx, raw):
    # [D1] Preserve the original value for formulas and broker instructions.
    raw = float(raw)
    return Price(raw, ctx.round_price(raw) if math.isfinite(raw) else raw)


def record(snapshot, name, value):
    snapshot[name] = value.raw
    snapshot[f"{name}_r"] = value.rounded


@dataclass(frozen=True)
class DailyBar:
    number: int
    high: Price
    low: Price
    close: Price
    ma: Price
    atr: Price
    tolerance: Price
    amplitude: Price
    ma_lower: Price
    ma_upper: Price
    previous_close: Price
    previous_ma: Price
    ma_long: bool
    ma_short: bool


@dataclass(frozen=True)
class Swing:
    center: DailyBar
    confirmed: DailyBar
    level: Price
    support: bool


@dataclass
class FlipLine:
    anchors: tuple[Swing, ...]
    slope: float
    last_touch_distance: Price
    levels: list[Price]
    break_bar: DailyBar | None = None

    def level_at(self, ctx, bar):
        first = self.anchors[0]
        return price(ctx, first.level.raw + self.slope * (bar.number - first.center.number))


@dataclass(frozen=True)
class Zone:
    kind: str
    level: Price
    previous_level: Price
    centers: tuple[int, ...]
    lower: Price
    upper: Price
    distance: Price
    tested: bool
    ma_gap: Price | None = None


def touches(high, low, close, level, lower, upper, is_long):
    # [D5] Both ends of the bar must reach the tolerance interval.
    if high.rounded < lower.rounded or low.rounded > upper.rounded:
        return False
    if is_long:
        return close.rounded >= level.rounded
    return close.rounded <= level.rounded


class Strategy:
    title = "EURUSD 日線順勢價值區與雙問入場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, supplied in values.items():
            if isinstance(supplied, bool) or not isinstance(supplied, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 必須是數值")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= supplied <= upper:
                    raise ValueError(f"{name} 必須介於 {lower} 與 {upper}")
            elif supplied != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            if name in COUNT_PARAMS:
                if supplied != int(supplied):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(supplied)
            else:
                values[name] = float(supplied)

        self.params = values
        self.history = []
        self.high_swings = []
        self.low_swings = []
        self.horizontal_levels = {}
        self.flip_lines = []
        self.ma_long_runs = 0
        self.ma_short_runs = 0
        self.close_before_run = None
        self.last_close_time = None
        self.next_number = 0

    def clear_history(self):
        self.history.clear()
        self.high_swings.clear()
        self.low_swings.clear()
        self.horizontal_levels.clear()
        self.flip_lines.clear()
        self.ma_long_runs = 0
        self.ma_short_runs = 0
        self.close_before_run = None
        self.last_close_time = None
        self.next_number = 0

    def daily_bar(self, ctx, high, low, close, ma, atr, previous_close, previous_ma):
        # [D1] [D5] [D6] All derived values use original prices.
        tolerance = price(ctx, atr * self.params["touch_atr"])
        ma_lower = price(ctx, ma.raw - tolerance.raw)
        ma_upper = price(ctx, ma.raw + tolerance.raw)
        amplitude = price(ctx, high.raw - low.raw)
        # [D8] Previous close must already be on the correct side of its MA.
        ma_long = (touches(high, low, close, ma, ma_lower, ma_upper, True)
                   and previous_close.rounded >= previous_ma.rounded
                   and low.rounded >= ma_lower.rounded)
        ma_short = (touches(high, low, close, ma, ma_lower, ma_upper, False)
                    and previous_close.rounded <= previous_ma.rounded
                    and high.rounded <= ma_upper.rounded)
        return DailyBar(
            self.next_number, high, low, close, ma, price(ctx, atr), tolerance,
            amplitude, ma_lower, ma_upper, previous_close, previous_ma, ma_long, ma_short,
        )

    def register_swing(self, center, bar, level, support):
        swing = Swing(center, bar, level, support)
        (self.low_swings if support else self.high_swings).append(swing)  # [D3]
        # [D7] Centers arrive in order. Register the low after the high.
        self.horizontal_levels[level.rounded] = swing

    def advance_flip(self, ctx, line, bar):
        level = line.level_at(ctx, bar)
        line.levels.append(level)
        # [D9] A strict close above the line after the first strict break kills it.
        if line.break_bar is not None:
            return bar.close.rounded <= level.rounded
        if bar.close.rounded < level.rounded:
            line.break_bar = bar
        return True

    def register_flip(self, ctx):
        # [D9] A new group exists only when another swing low is confirmed.
        count = self.params["flip_tests"]
        if len(self.low_swings) < count:
            return
        anchors = tuple(self.low_swings[-count:])
        first, second, last = anchors
        if second.level.rounded <= first.level.rounded:
            return
        slope = (second.level.raw - first.level.raw) / (second.center.number - first.center.number)
        projected_last = first.level.raw + slope * (last.center.number - first.center.number)
        distance = price(ctx, abs(last.level.raw - projected_last))
        if distance.rounded > last.center.tolerance.rounded:
            return
        line = FlipLine(anchors, slope, distance, [])
        oldest_number = self.history[0].number
        first_index = first.center.number - oldest_number
        last_index = last.center.number - oldest_number
        for bar in self.history[first_index:last_index + 1]:
            level = line.level_at(ctx, bar)
            line.levels.append(level)
            if bar.close.rounded < level.rounded:
                return
        for bar in self.history[last_index + 1:]:
            if not self.advance_flip(ctx, line, bar):
                return
        self.flip_lines.append(line)

    def advance_history(self, ctx, bar, close_time):
        previous = self.history[-1] if self.history else None
        if previous is not None and previous.close.rounded != bar.close.rounded:
            self.close_before_run = previous  # [D7] Last close before this equal-price run.

        # [D2] [D8] Update the window and counts of contiguous MA tests.
        if len(self.history) == self.params["structure_bars"]:
            expired = self.history.pop(0)
            oldest = self.history[0]
            self.ma_long_runs -= int(expired.ma_long and not oldest.ma_long)
            self.ma_short_runs -= int(expired.ma_short and not oldest.ma_short)
        self.ma_long_runs += int(bar.ma_long and (previous is None or not previous.ma_long))
        self.ma_short_runs += int(bar.ma_short and (previous is None or not previous.ma_short))
        self.history.append(bar)
        self.last_close_time = close_time
        self.next_number += 1

        # [D3] [D7] Drop centers as soon as their left flank leaves the window.
        span = self.params["swing_span"]
        earliest_center = self.history[0].number + span
        for swings in (self.high_swings, self.low_swings):
            while swings and swings[0].center.number < earliest_center:
                expired = swings.pop(0)
                level_key = expired.level.rounded
                if self.horizontal_levels.get(level_key) is expired:
                    del self.horizontal_levels[level_key]

        # [D9] Already registered lines only need the newly closed bar.
        self.flip_lines = [
            line for line in self.flip_lines
            if line.anchors[0].center.number >= earliest_center and self.advance_flip(ctx, line, bar)
        ]

        # [D3] A single center has just acquired its entire right flank.
        if len(self.history) < 2 * span + 1:
            return
        center = self.history[-span - 1]
        neighbors = self.history[-2 * span - 1:-span - 1] + self.history[-span:]
        if center.high.rounded > max(neighbor.high.rounded for neighbor in neighbors):
            self.register_swing(center, bar, center.high, False)
        if center.low.rounded < min(neighbor.low.rounded for neighbor in neighbors):
            self.register_swing(center, bar, center.low, True)
            self.register_flip(ctx)

    def market_direction(self, ctx):
        # [D4] [F1] Direction uses confirmed swings from the prior close.
        if len(self.high_swings) < 2 or len(self.low_swings) < 2:
            return None, None
        previous_high, recent_high = self.high_swings[-2:]
        previous_low, recent_low = self.low_swings[-2:]
        if (recent_high.level.rounded > previous_high.level.rounded
                and recent_low.level.rounded > previous_low.level.rounded):
            return "long", None
        if recent_low.level.rounded >= previous_low.level.rounded:
            return None, None
        if recent_high.level.rounded < previous_high.level.rounded:
            return "short", None
        if len(self.high_swings) <= 2 or recent_high.level.rounded <= previous_high.level.rounded:
            return None, None
        earlier_high = self.high_swings[-2 - 1]
        overshoot = price(ctx, recent_high.level.raw - previous_high.level.raw)
        if (previous_high.level.rounded < earlier_high.level.rounded
                and overshoot.rounded <= recent_high.center.tolerance.rounded
                and recent_high.center.close.rounded < previous_high.level.rounded
                and recent_high.confirmed.close.rounded < previous_high.level.rounded):
            return "short", overshoot
        return None, None

    def level_roles(self):
        # [D7] The latest strictly different close after confirmation sets the role.
        previous = self.history[-1]
        roles = []
        for swing in self.horizontal_levels.values():
            deciding_bar = previous
            if previous.close.rounded == swing.level.rounded:
                deciding_bar = self.close_before_run
            if deciding_bar is None or deciding_bar.number <= swing.confirmed.number:
                roles.append((swing, swing.support, None))
            else:
                roles.append((swing, deciding_bar.close.rounded > swing.level.rounded, deciding_bar))
        return roles

    def tested_zone(self, ctx, bar, extreme, is_long, kind, level, previous_level, centers):
        lower = price(ctx, level.raw - bar.tolerance.raw)
        upper = price(ctx, level.raw + bar.tolerance.raw)
        distance = price(ctx, abs(level.raw - extreme.raw))
        tested = touches(bar.high, bar.low, bar.close, level, lower, upper, is_long)
        gap = price(ctx, abs(level.raw - bar.ma.raw)) if kind == "horizontal" and tested else None
        return Zone(kind, level, previous_level, centers, lower, upper, distance, tested, gap)

    def value_zone(self, ctx, bar, is_long, roles):
        # [E3] [E4] Evaluate current touches against the prior structure.
        extreme = bar.low if is_long else bar.high
        zones = [
            self.tested_zone(ctx, bar, extreme, is_long, "horizontal", swing.level,
                             swing.level, (swing.center.number,))
            for swing, support, _ in roles if support == is_long
        ]
        ma_touched = bar.ma_long if is_long else bar.ma_short  # [D8]
        if ma_touched:
            overlaps = [zone for zone in zones if zone.tested and zone.ma_gap.rounded <= bar.tolerance.rounded]
            if overlaps:
                chosen = min(overlaps, key=lambda zone: (zone.distance.rounded, -zone.centers[0]))
                return chosen, True, zones

        ma_runs = self.ma_long_runs if is_long else self.ma_short_runs
        if ma_touched and ma_runs >= self.params["ma_prior_tests"]:  # [D8]
            distance = price(ctx, abs(bar.ma.raw - extreme.raw))
            zones.append(Zone("ma", bar.ma, bar.previous_ma, (), bar.ma_lower, bar.ma_upper, distance, True))
        if not is_long:  # [D9]
            for line in self.flip_lines:
                if line.break_bar is not None:
                    zones.append(self.tested_zone(
                        ctx, bar, extreme, False, "trendline", line.level_at(ctx, bar), line.levels[-1],
                        tuple(swing.center.number for swing in line.anchors),
                    ))

        # [E4] Use rounded distance, type priority, then newest centers first.
        chosen = min(
            (zone for zone in zones if zone.tested),
            key=lambda zone: (zone.distance.rounded, ZONE_PRIORITY[zone.kind],
                              tuple(-number for number in reversed(zone.centers))),
            default=None,
        )
        return chosen, False, zones

    def protection(self, ctx, bar, is_long, zone, overlap, roles):
        # [S1] [S2] Compare rounded extremes and resolve a tie on original values.
        extremes = [bar.low if is_long else bar.high, zone.level]
        if overlap:
            extremes.append(bar.ma)
        extreme = (min if is_long else max)(extremes, key=lambda value: (value.rounded, value.raw))
        sign = 1 if is_long else -1
        stop = price(ctx, extreme.raw - sign * bar.atr.raw * self.params["stop_atr"])

        # [X1] [X2] Nearest contrary swing or horizontal level strictly ahead.
        references = list(self.high_swings if is_long else self.low_swings)
        references.extend(swing for swing, support, _ in roles if support != is_long)
        target_reference = min(
            (swing for swing in references if sign * swing.level.rounded > sign * bar.close.rounded),
            key=lambda swing: (sign * swing.level.rounded, -swing.center.number, sign * swing.level.raw),
            default=None,
        )
        if target_reference is None:
            return None
        target = price(ctx, target_reference.level.raw - sign * bar.atr.raw * self.params["target_atr"])
        return stop, target, extreme, target_reference, references

    def signal(self, ctx, bar, bid_close, ask_close):
        # [F4] [S3] [X3] The engine manages the original protection during a position.
        if ctx.position is not None or ctx.order is not None:
            return None
        if not math.isfinite(bar.atr.raw) or bar.atr.rounded <= 0:
            return None
        direction, overshoot = self.market_direction(ctx)  # [F1]
        if direction is None:
            return None
        is_long = direction == "long"

        # [E1] [E2] Only the close's position inside the high-low range matters.
        if bar.amplitude.rounded <= 0:
            return None
        tail = self.tail_boundary(ctx, bar, is_long)
        if not math.isfinite(tail.raw):  # [F4]
            return None
        if (is_long and bar.close.rounded < tail.rounded) or (not is_long and bar.close.rounded > tail.rounded):
            return None

        # [F2] [F3] Compare the signal range with the prior consecutive ranges.
        size_bars = self.params["size_bars"]
        threshold = self.size_threshold(ctx, self.history[-size_bars:])
        if not math.isfinite(threshold.raw) or bar.amplitude.rounded < threshold.rounded:  # [F4]
            return None
        roles = self.level_roles()
        zone, overlap, zones = self.value_zone(ctx, bar, is_long, roles)  # [E3] [E4]
        if zone is None:
            return None

        protection = self.protection(ctx, bar, is_long, zone, overlap, roles)
        if protection is None:
            return None  # [F4] [X2]
        stop, target, extreme, target_reference, references = protection
        entry_closes = ask_close if is_long else bid_close
        quote = price(ctx, entry_closes[-1])
        # [F4] Validate both prices against the known entry-side closing quote.
        if not all(math.isfinite(value.raw) for value in (quote, stop, target)):
            return None
        if is_long and not stop.rounded < quote.rounded < target.rounded:
            return None
        if not is_long and not target.rounded < quote.rounded < stop.rounded:
            return None

        snapshot = self.signal_snapshot(
            ctx, bar, is_long, overshoot, tail, threshold, roles, zone, overlap, zones,
            quote, price(ctx, entry_closes[-2]), stop, target, extreme, target_reference, references,
        )
        # [E5] [E6] Submit at this D1 close for the first eligible M1 opening.
        # [S3] [X3] Attach fixed protection. [P1] Use the full platform base size.
        return Open(direction, stop=stop.raw, target=target.raw, indicators=snapshot, size_factor=1)

    def tail_boundary(self, ctx, bar, is_long):
        tail_size = self.params["close_tail"] * bar.amplitude.raw
        return price(ctx, bar.high.raw - tail_size if is_long else bar.low.raw + tail_size)  # [E2]

    def size_threshold(self, ctx, history):
        average = np.mean([bar.amplitude.raw for bar in history])
        return price(ctx, average * self.params["size_ratio"])  # [F3]

    def signal_snapshot(self, ctx, bar, is_long, overshoot, tail, threshold, roles,
                        zone, overlap, zones, quote, previous_quote, stop, target,
                        extreme, target_reference, references):
        previous = self.history[-1]
        size_count = self.params["size_bars"]
        zone_extreme = bar.low if is_long else bar.high
        previous_extreme = previous.low if is_long else previous.high
        snapshot = {
            "atr_method": "sma_true_range",
            "zone": zone.kind,
            "ma_overlap": overlap,
            "ma_prior_test_runs": self.ma_long_runs if is_long else self.ma_short_runs,
            "ma_prior_tests_required": self.params["ma_prior_tests"],
            "zone_center_offsets": [number - bar.number for number in zone.centers],
            "target_center_offset": target_reference.center.number - bar.number,
        }
        for name, value, prior in (
            ("high", bar.high, previous.high),
            ("low", bar.low, previous.low),
            ("close", bar.close, previous.close),
            ("ma", bar.ma, previous.ma),
            ("ma_lower", bar.ma_lower, previous.ma_lower),
            ("ma_upper", bar.ma_upper, previous.ma_upper),
            ("atr", bar.atr, previous.atr),
            ("tolerance", bar.tolerance, previous.tolerance),
            ("amplitude", bar.amplitude, previous.amplitude),
            ("close_tail_boundary", tail, self.tail_boundary(ctx, previous, is_long)),
            ("size_threshold", threshold, self.size_threshold(ctx, self.history[-size_count - 1:-1])),
            ("zone_level", zone.level, zone.previous_level),
            ("zone_lower", zone.lower, price(ctx, zone.previous_level.raw - previous.tolerance.raw)),
            ("zone_upper", zone.upper, price(ctx, zone.previous_level.raw + previous.tolerance.raw)),
            ("zone_distance", zone.distance, price(ctx, abs(zone.previous_level.raw - previous_extreme.raw))),
            ("entry_quote", quote, previous_quote),
        ):
            record(snapshot, name, value)
            record(snapshot, f"{name}_prev", prior)
        for name, value in (
            ("zone_extreme", zone_extreme), ("stop_extreme", extreme), ("stop", stop),
            ("target_reference", target_reference.level), ("target", target),
        ):
            record(snapshot, name, value)
        if zone.ma_gap is not None:
            record(snapshot, "ma_gap", zone.ma_gap)
            record(snapshot, "ma_gap_prev", price(ctx, abs(zone.previous_level.raw - previous.ma.raw)))

        for side, swings in (("high", self.high_swings), ("low", self.low_swings)):
            for name, swing in zip(("recent", "prior"), reversed(swings)):
                record(snapshot, f"{name}_swing_{side}", swing.level)
        if overshoot is not None:
            recent = self.high_swings[-1]
            record(snapshot, "swing_high_overshoot", overshoot)
            record(snapshot, "swing_high_overshoot_limit", recent.center.tolerance)
            record(snapshot, "earlier_swing_high", self.high_swings[-2 - 1].level)
            record(snapshot, "overshoot_center_close", recent.center.close)
            record(snapshot, "overshoot_confirmation_close", recent.confirmed.close)

        # The offsets index a shared history for the swing and level comparisons.
        historical = {"first_offset": self.history[0].number - bar.number}
        fields = {
            "high": [item.high for item in self.history],
            "low": [item.low for item in self.history],
            "close": [item.close for item in self.history],
            "atr": [item.atr for item in self.history],
            "tolerance": [item.tolerance for item in self.history],
            "amplitude": [item.amplitude for item in self.history],
            "ma": [item.ma for item in self.history],
            "ma_lower": [item.ma_lower for item in self.history],
            "ma_upper": [item.ma_upper for item in self.history],
        }
        for name, values in fields.items():
            historical[name] = [value.raw for value in values]
            historical[f"{name}_r"] = [value.rounded for value in values]
        record(historical, "first_close_prev", self.history[0].previous_close)
        record(historical, "first_ma_prev", self.history[0].previous_ma)
        historical["swing_high_offsets"] = [swing.center.number - bar.number for swing in self.high_swings]
        historical["swing_low_offsets"] = [swing.center.number - bar.number for swing in self.low_swings]
        snapshot["history"] = historical

        candidate_details = []
        for candidate in zones:
            detail = {
                "kind": candidate.kind,
                "tested": candidate.tested,
                "center_offsets": [number - bar.number for number in candidate.centers],
            }
            record(detail, "level", candidate.level)
            record(detail, "level_prev", candidate.previous_level)
            record(detail, "touch_lower", candidate.lower)
            record(detail, "touch_upper", candidate.upper)
            record(detail, "distance", candidate.distance)
            if candidate.ma_gap is not None:
                record(detail, "ma_gap", candidate.ma_gap)
            candidate_details.append(detail)
        snapshot["zone_candidates"] = candidate_details

        role_details = []
        for swing, support, deciding_bar in roles:
            detail = {"center_offset": swing.center.number - bar.number, "support": support}
            record(detail, "level", swing.level)
            if deciding_bar is not None:
                detail["role_close_offset"] = deciding_bar.number - bar.number
                record(detail, "role_close", deciding_bar.close)
            role_details.append(detail)
        snapshot["horizontal_roles"] = role_details

        target_details = []
        for swing in references:
            detail = {"center_offset": swing.center.number - bar.number}
            record(detail, "level", swing.level)
            target_details.append(detail)
        snapshot["target_candidates"] = target_details

        if any(candidate.kind == "trendline" for candidate in zones):
            details = []
            for line in self.flip_lines:
                if line.break_bar is None:
                    continue
                detail = {
                    "center_offsets": [swing.center.number - bar.number for swing in line.anchors],
                    "break_offset": line.break_bar.number - bar.number,
                    "slope": line.slope,
                    "levels": [level.raw for level in line.levels],
                    "levels_r": [level.rounded for level in line.levels],
                }
                record(detail, "last_touch_distance", line.last_touch_distance)
                details.append(detail)
            snapshot["trendline_history"] = details
        return snapshot

    def on_bar(self, ctx):
        # [D2] [E6] Use the platform's D1 bars and close schedule.
        if ctx.timeframe != "D1":
            return None
        p = self.params
        ma_period, atr_period = p["ma_period"], p["atr_period"]
        need = max(p["structure_bars"] + max(ma_period, atr_period), p["size_bars"]) + 1
        data = ctx.bars("D1", need)
        if len(data) < need:  # [F4]
            return None
        close_times = data["close_time"].to_numpy()
        if close_times[-1] == self.last_close_time:
            return None

        # [D1] Mid quotations for analysis. Keep the two closing quotes for F4.
        bid_close = data["bid_close"].to_numpy(dtype=float)
        ask_close = data["ask_close"].to_numpy(dtype=float)
        high = (data["bid_high"].to_numpy(dtype=float) + data["ask_high"].to_numpy(dtype=float)) / 2
        low = (data["bid_low"].to_numpy(dtype=float) + data["ask_low"].to_numpy(dtype=float)) / 2
        close = (bid_close + ask_close) / 2
        history_start = len(data) - p["structure_bars"] - 1
        tr_start = history_start - atr_period + 1
        # [F4] The first TR included in a historical ATR uses the preceding close.
        if not (np.isfinite(close).all() and np.isfinite(high[tr_start:]).all()
                and np.isfinite(low[tr_start:]).all()):
            self.clear_history()
            return None

        start = history_start
        if self.last_close_time is not None:
            first_new = int(np.searchsorted(close_times, self.last_close_time, side="right"))
            if first_new > history_start and close_times[first_new - 1] == self.last_close_time:
                start = first_new
            else:
                self.clear_history()

        # [D5] [D6] Compute the newly needed averages with their exact warm-up.
        ma_values = sma(close[start - ma_period:], ma_period)[ma_period - 1:]
        atr_start = start - atr_period
        atr_values = atr_series(high[atr_start:], low[atr_start:], close[atr_start:], atr_period, method="sma")
        atr_values = atr_values[atr_period:]
        if not (np.isfinite(ma_values).all() and np.isfinite(atr_values).all()):  # [F4]
            self.clear_history()
            return None
        if self.history:
            previous_close, previous_ma = self.history[-1].close, self.history[-1].ma
        else:
            previous_close = price(ctx, close[start - 1])
            previous_ma = price(ctx, ma_values[0])
        instruction = None
        for index in range(start, len(data)):
            offset = index - start
            bar = self.daily_bar(
                ctx, price(ctx, high[index]), price(ctx, low[index]), price(ctx, close[index]),
                price(ctx, ma_values[offset + 1]), atr_values[offset], previous_close, previous_ma,
            )
            if index == len(data) - 1:
                instruction = self.signal(ctx, bar, bid_close, ask_close)
            # [D2] Current-bar structural changes first become visible at the next decision.
            self.advance_history(ctx, bar, close_times[index])
            previous_close, previous_ma = bar.close, bar.ma
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
