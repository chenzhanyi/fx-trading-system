"""反轉 K 線結構突破與 MACD 確認。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr, macd


DEFAULTS = {
    "structure_bars": 120,
    "swing_span": 2,
    "pin_tail_ratio": 2.0,
    "star_body_ratio": 0.5,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "atr_period": 14,
    "stop_atr_mult": 0.5,
    "fallback_r": 2.0,
    "size_factor": 1.0,
}
RANGES = {'structure_bars': (96, 144), 'swing_span': (1, 4), 'pin_tail_ratio': (1.5, 3.0), 'star_body_ratio': (0.3, 0.7), 'macd_fast': (8, 16), 'macd_slow': (20, 34), 'macd_signal': (6, 12), 'atr_period': (10, 20), 'stop_atr_mult': (0.25, 0.75), 'fallback_r': (1.5, 3.0), 'size_factor': (0.5, 1.0)}

MAX_PATTERN_BARS = 2 + 1  # [D4]


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Candle:
    index: int
    opening: Price
    high: Price
    low: Price
    close: Price


@dataclass
class Swing:
    candle: Candle
    price: Price
    neighbors: tuple[Price, ...]
    close_extremes: list[Candle]

    def track_close(self, candle, sign):
        # [D6] 區域確認後只記錄更靠外的收盤，供不同截止根查詢。
        if (not self.close_extremes
                or sign * candle.close.rounded > sign * self.close_extremes[-1].close.rounded):
            self.close_extremes.append(candle)


@dataclass(frozen=True)
class Candidate:
    first: int
    last: int
    upper: Price
    lower: Price
    evidence: dict


def priced(value, round_px):
    raw = float(value)
    return Price(raw, round_px(raw))


def record(snapshot, name, price):
    snapshot[name] = price.raw
    snapshot[f"{name}_r"] = price.rounded


def record_swing(snapshot, name, swing):
    snapshot[f"{name}_index"] = swing.candle.index
    record(snapshot, name, swing.price)
    for neighbor_index, price in enumerate(swing.neighbors):
        record(snapshot, f"{name}_neighbor_{neighbor_index}", price)


class Strategy:
    title = "反轉 K 線結構突破與 MACD 確認"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            is_switch = isinstance(default, bool)
            if is_switch:
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, (bool, np.bool_, np.timedelta64)) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise ValueError(f"{name} 必須為數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            if integer_range and not is_switch and not isinstance(value, (int, np.integer)):
                raise ValueError(f"{name} 必須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
            if not is_switch:
                value = int(value) if integer_range else float(value)
            self.params[name] = value

        self.window = max(
            self.params["structure_bars"] + MAX_PATTERN_BARS,
            self.params["structure_bars"] + self.params["macd_slow"] + self.params["macd_signal"],
            self.params["atr_period"] + 1,
        )
        self.last_close_time = None
        self.index = -1
        self.recent = []
        self.high_swings = []
        self.low_swings = []
        self.candidates = {}  # [E5]

    def discard_window(self):
        self.candidates.clear()  # [E5]
        self.last_close_time = None
        self.index = -1
        self.recent.clear()
        self.high_swings.clear()
        self.low_swings.clear()

    def sync_candles(self, times, mid, round_px):
        start = 0
        if self.last_close_time is not None:
            start = int(np.searchsorted(times, self.last_close_time, side="right"))

        span = self.params["swing_span"]
        neighbor_window = 2 * span + 1
        recent_count = max(neighbor_window, MAX_PATTERN_BARS + 1)
        for offset in range(start, len(times)):
            self.index += 1
            candle = Candle(self.index, *(priced(value, round_px) for value in mid[:, offset]))
            self.recent.append(candle)
            if len(self.recent) > recent_count:
                del self.recent[0]
            if len(self.recent) >= neighbor_window:
                window = self.recent[-neighbor_window:]
                pivot = window[span]
                neighbors = window[:span] + window[span + 1:]
                earliest_q = self.index - MAX_PATTERN_BARS
                earliest_pivot = earliest_q - self.params["structure_bars"] + 1 + span
                for swings, side, sign in (
                    (self.high_swings, "high", 1),
                    (self.low_swings, "low", -1),
                ):
                    if swings:
                        swings[-1].track_close(candle, sign)  # [D6]
                    pivot_price = pivot.high if side == "high" else pivot.low
                    adjacent = tuple(bar.high if side == "high" else bar.low for bar in neighbors)
                    if all(sign * pivot_price.rounded > sign * price.rounded for price in adjacent):
                        swing = Swing(pivot, pivot_price, adjacent, [])  # [D5]
                        for right_bar in window[span + 1:]:
                            swing.track_close(right_bar, sign)  # [D6]
                        swings.append(swing)
                    while swings and swings[0].candle.index < earliest_pivot:
                        del swings[0]
        self.last_close_time = times[-1]
        return start < len(times)

    def swings_at(self, swings, q):
        # [D5] 兩側鄰根都須在截止 q 的完整結構窗口內。
        span = self.params["swing_span"]
        first = q - self.params["structure_bars"] + 1 + span
        last = q - span
        for swing in reversed(swings):
            if swing.candle.index < first:
                break
            if swing.candle.index <= last:
                yield swing

    def latest_pair(self, swings, q):
        available = self.swings_at(swings, q)
        newest = next(available, None)
        older = next(available, None)
        return older, newest

    def zone_at(self, swing, q, supply, evidence, prefix):
        if swing is None:
            return None
        # [D6] 各自只用最後一個擺點。用截至 q 最靠外的收盤檢驗失效。
        edge = swing.price
        extreme = next(bar for bar in reversed(swing.close_extremes) if bar.index <= q)
        record_swing(evidence, f"{prefix}_swing", swing)
        record(evidence, f"{prefix}_extreme_close", extreme.close)
        evidence[f"{prefix}_extreme_index"] = extreme.index
        candle = swing.candle
        if supply:
            if extreme.close.rounded > edge.rounded:
                return None
            inner = max((candle.opening, candle.close), key=lambda price: price.raw)
            return inner, edge
        if extreme.close.rounded < edge.rounded:
            return None
        inner = min((candle.opening, candle.close), key=lambda price: price.raw)
        return edge, inner

    def channel_at(self, high_pair, low_pair, q, round_px, evidence):
        # [D6] 先選基準組，再依對側擺點計算平行軌間距。
        high_first, high_last = high_pair
        low_first, low_last = low_pair
        if high_first is None and low_first is None:
            return None
        base_is_low = low_first is not None and (
            high_first is None or low_last.candle.index >= high_last.candle.index
        )
        first, last = low_pair if base_is_low else high_pair
        side_swings = self.high_swings if base_is_low else self.low_swings
        sign = 1 if base_is_low else -1
        first_index = first.candle.index
        slope = (last.price.raw - first.price.raw) / (last.candle.index - first_index)

        def baseline(index):
            return first.price.raw + slope * (index - first_index)

        opposite = []
        for swing in self.swings_at(side_swings, q):
            if swing.candle.index < first_index:
                break
            opposite.append(swing)
        if not opposite:
            return None
        furthest = max(
            opposite,
            key=lambda swing: sign * (swing.price.raw - baseline(swing.candle.index)),
        )
        opposite_base = priced(baseline(furthest.candle.index), round_px)
        distance = priced(sign * (furthest.price.raw - opposite_base.raw), round_px)
        record_swing(evidence, "channel_first", first)
        record_swing(evidence, "channel_last", last)
        record_swing(evidence, "channel_opposite", furthest)
        record(evidence, "channel_opposite_baseline", opposite_base)
        record(evidence, "channel_distance", distance)
        if distance.rounded <= 0:
            return None
        return baseline, base_is_low, distance.raw

    def patterns(self, round_px):
        # [D3] [D4] [E5] 先看涵蓋根數最多的形態，再按同根數優先序。
        first, middle, last = self.recent[-MAX_PATTERN_BARS:]
        star_body = priced(abs(middle.close.raw - middle.opening.raw), round_px)
        star_limit = priced(
            self.params["star_body_ratio"] * abs(first.close.raw - first.opening.raw), round_px
        )
        midpoint = priced((first.opening.raw + first.close.raw) / 2, round_px)
        star_top = max((middle.opening, middle.close), key=lambda price: price.raw)
        star_bottom = min((middle.opening, middle.close), key=lambda price: price.raw)
        star_values = {"star_body": star_body, "star_limit": star_limit, "star_midpoint": midpoint}
        if star_body.rounded <= star_limit.rounded:
            if (first.close.rounded < first.opening.rounded and star_top.rounded <= midpoint.rounded
                    and last.close.rounded > last.opening.rounded and last.close.rounded > midpoint.rounded):
                yield "morning_star", (first, middle, last), ("long",), {**star_values, "star_top": star_top}
            if (first.close.rounded > first.opening.rounded and star_bottom.rounded >= midpoint.rounded
                    and last.close.rounded < last.opening.rounded and last.close.rounded < midpoint.rounded):
                yield "evening_star", (first, middle, last), ("short",), {**star_values, "star_bottom": star_bottom}

        if last.high.rounded > middle.high.rounded and last.low.rounded < middle.low.rounded:
            if middle.close.rounded < middle.opening.rounded and last.close.rounded > last.opening.rounded:
                yield "engulfing", (middle, last), ("long",), {}
            if middle.close.rounded > middle.opening.rounded and last.close.rounded < last.opening.rounded:
                yield "engulfing", (middle, last), ("short",), {}
        if last.high.rounded < middle.high.rounded and last.low.rounded > middle.low.rounded:
            yield "harami", (middle, last), ("long", "short"), {}

        body = priced(abs(last.close.raw - last.opening.raw), round_px)
        upper_tail = priced(last.high.raw - max(last.opening.raw, last.close.raw), round_px)
        lower_tail = priced(min(last.opening.raw, last.close.raw) - last.low.raw, round_px)
        tail_limit = priced(self.params["pin_tail_ratio"] * body.raw, round_px)
        if ((upper_tail.rounded > 0 and upper_tail.rounded >= tail_limit.rounded
             and lower_tail.rounded <= body.rounded)
                or (lower_tail.rounded > 0 and lower_tail.rounded >= tail_limit.rounded
                    and upper_tail.rounded <= body.rounded)):
            yield "pin_bar", (last,), ("long", "short"), {
                "pin_body": body, "pin_upper_tail": upper_tail,
                "pin_lower_tail": lower_tail, "pin_tail_limit": tail_limit,
            }

    def pattern_location(self, candles, is_long, qbar, high_pair, low_pair, channel, round_px, evidence):
        # [D6] [F1] 水平位按 q 收盤定角色，通道沿同斜率延伸，區域用 q 當時的狀態。
        q = qbar.index
        record(evidence, "structure_close", qbar.close)
        levels = []
        for name, swing in (("high_level", high_pair[-1]), ("low_level", low_pair[-1])):
            if swing is None:
                continue
            record_swing(evidence, name, swing)
            level = swing.price
            if ((is_long and qbar.close.rounded >= level.rounded)
                    or (not is_long and qbar.close.rounded <= level.rounded)):
                levels.append((name, [(level, level)] * len(candles)))
        if channel is not None:
            baseline, base_is_low, distance = channel
            shift = 0
            if is_long != base_is_low:
                shift = -distance if is_long else distance
            rail = [priced(baseline(bar.index) + shift, round_px) for bar in candles]
            levels.append(("channel_rail", [(price, price) for price in rail]))
        zone_swing = low_pair[-1] if is_long else high_pair[-1]
        zone = self.zone_at(zone_swing, q, not is_long, evidence, "pattern_zone")
        if zone is not None:
            levels.append(("zone", [zone] * len(candles)))

        # [F2] 交集與末根收盤條件須由同一個結構滿足。
        last_close = candles[-1].close.rounded
        for name, bounds in levels:
            touched = False
            for bar, (lower, upper) in zip(candles, bounds):
                record(evidence, f"{name}_{bar.index}_lower", lower)
                record(evidence, f"{name}_{bar.index}_upper", upper)
                if bar.high.rounded >= lower.rounded and bar.low.rounded <= upper.rounded:
                    touched = True
            last_lower, last_upper = bounds[-1]
            if touched and ((is_long and last_close >= last_lower.rounded)
                            or (not is_long and last_close <= last_upper.rounded)):
                evidence["pattern_structure"] = name
                return True
        return False

    def register_patterns(self, round_px):
        selected = {}
        for name, candles, directions, checks in self.patterns(round_px):
            remaining = [direction for direction in directions if direction not in selected]
            if not remaining:
                continue
            # [F2] q 在形態首根之前，結構資料只可用截至 q 已確認的擺點。
            qbar = self.recent[-len(candles) - 1]
            high_pair = self.latest_pair(self.high_swings, qbar.index)
            low_pair = self.latest_pair(self.low_swings, qbar.index)
            evidence = {"pattern": name, "structure_index": qbar.index}
            channel = self.channel_at(high_pair, low_pair, qbar.index, round_px, evidence)
            for direction in remaining:
                comparison = evidence.copy()
                if self.pattern_location(
                    candles, direction == "long", qbar, high_pair, low_pair, channel, round_px, comparison
                ):
                    for field, price in checks.items():
                        record(comparison, field, price)
                    for bar in candles:
                        record(comparison, f"pattern_{bar.index}_open", bar.opening)
                        record(comparison, f"pattern_{bar.index}_high", bar.high)
                        record(comparison, f"pattern_{bar.index}_low", bar.low)
                        record(comparison, f"pattern_{bar.index}_close", bar.close)
                    # [D4] [E5] 保留形態全幅極值的原值與取整值。
                    upper = max((bar.high for bar in candles), key=lambda price: price.raw)
                    lower = min((bar.low for bar in candles), key=lambda price: price.raw)
                    selected[direction] = Candidate(
                        candles[0].index, candles[-1].index, upper, lower, comparison
                    )
        self.candidates.update(selected)

    def breakouts(self, candle):
        triggered = {}
        compared = {}
        for direction, candidate in tuple(self.candidates.items()):
            compared[direction] = candidate
            above = candle.high.rounded > candidate.upper.rounded
            below = candle.low.rounded < candidate.lower.rounded
            if above or below:
                del self.candidates[direction]  # [E1] [E5] 任一邊界首次越過即用完。
            if direction == "long" and above and candle.low.rounded >= candidate.lower.rounded:  # [E3]
                triggered[direction] = candidate
            if direction == "short" and below and candle.high.rounded <= candidate.upper.rounded:  # [E4]
                triggered[direction] = candidate
        return triggered, compared

    def divergence(self, swings, histogram, sign, round_px, prefix, evidence):
        # [D7] 配對 q=t 的同類擺點及其在本次 MACD 窗口中的柱值。
        older, newest = self.latest_pair(swings, self.index)
        if older is None:
            return False
        old_hist = histogram[older.candle.index - self.index - 1]
        new_hist = histogram[newest.candle.index - self.index - 1]
        if not (math.isfinite(old_hist) and math.isfinite(new_hist)):
            return False
        previous = priced(old_hist, round_px)
        current = priced(new_hist, round_px)
        record_swing(evidence, f"{prefix}_swing_prev", older)
        record_swing(evidence, f"{prefix}_swing", newest)
        record(evidence, f"{prefix}_hist_prev", previous)
        record(evidence, f"{prefix}_hist", current)
        return (sign * newest.price.rounded > sign * older.price.rounded
                and sign * current.rounded < sign * previous.rounded)

    def order_prices(self, direction, candidate, reference, candle, atr_value, round_px, evidence):
        is_long = direction == "long"
        sign = 1 if is_long else -1
        record(evidence, "risk_reference", reference)
        # [S1] 固定止損，距候選外界半個 ATR，以信號當根的交易側收盤驗證。
        outside = candidate.lower if is_long else candidate.upper
        stop = priced(outside.raw - sign * self.params["stop_atr_mult"] * atr_value.raw, round_px)
        record(evidence, "stop", stop)
        if sign * stop.rounded >= sign * reference.rounded:
            return None

        # [X1] [X2] 對側區端、高點水平、低點水平依序處理取整後的同價。
        q = candle.index - 1
        evidence["target_structure_index"] = q
        _, high = self.latest_pair(self.high_swings, q)
        _, low = self.latest_pair(self.low_swings, q)
        zone = self.zone_at(high if is_long else low, q, is_long, evidence, "target_zone")
        options = []
        if zone is not None:
            options.append(("zone", zone[0] if is_long else zone[-1]))
            record(evidence, "target_option_zone", options[-1][1])
        for name, swing in (("high_level", high), ("low_level", low)):
            if swing is not None:
                options.append((name, swing.price))
                record_swing(evidence, f"target_option_{name}", swing)
        extreme = candle.high if is_long else candle.low
        front = max((extreme, reference), key=lambda price: sign * price.raw)
        record(evidence, "target_threshold", front)
        eligible = []
        for source, price in options:
            if sign * price.rounded > sign * front.rounded:
                eligible.append((source, price))
        if eligible:
            source, target = min(eligible, key=lambda option: sign * option[1].rounded)
        else:
            source = "fallback_r"
            risk = abs(reference.raw - stop.raw)
            record(evidence, "unit_risk", priced(risk, round_px))
            target = priced(reference.raw + sign * self.params["fallback_r"] * risk, round_px)
        evidence["target_source"] = source
        record(evidence, "target", target)
        if sign * target.rounded <= sign * reference.rounded:
            return None
        return stop.raw, target.raw  # [D2] 提交原值。

    def on_bar(self, ctx):
        # [D1] [D2] 價格形態、結構與 MACD 同用 H4 的中間價。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H4":
            return None
        bars = ctx.bars("H4", self.window)
        if len(bars) < self.window:
            self.discard_window()
            return None
        bid = np.stack([
            bars[field].to_numpy(dtype=float, na_value=np.nan)
            for field in ("bid_open", "bid_high", "bid_low", "bid_close")
        ])
        ask = np.stack([
            bars[field].to_numpy(dtype=float, na_value=np.nan)
            for field in ("ask_open", "ask_high", "ask_low", "ask_close")
        ])
        if not (np.isfinite(bid).all() and np.isfinite(ask).all()):
            self.discard_window()
            return None
        mid = (bid + ask) / 2
        round_px = ctx.round_price
        if not self.sync_candles(bars["close_time"].to_numpy(dtype="datetime64[ns]"), mid, round_px):
            return None
        candle = self.recent[-1]
        prior = self.recent[-2]
        _, highs, lows, closes = mid

        # [D7] 每次按完整窗口重算，沿用 SMA 起算的 MACD。
        p = self.params
        _, _, histogram = macd(closes, p["macd_fast"], p["macd_slow"], p["macd_signal"])
        hist = priced(histogram[-1], round_px)
        hist_prev = priced(histogram[-2], round_px)
        snapshot = {"ema_seed": "sma"}
        bottom = self.divergence(self.low_swings, histogram, -1, round_px, "bull_div", snapshot)
        top = self.divergence(self.high_swings, histogram, 1, round_px, "bear_div", snapshot)
        confirmed = {  # [E2] [E3] [E4]
            "long": hist.rounded > hist_prev.rounded or bottom,
            "short": hist.rounded < hist_prev.rounded or top,
        }
        triggered, compared = self.breakouts(candle)
        proposals = []
        price_evidence = {}
        if triggered and ctx.position is None and ctx.order is None:  # [E5]
            for direction, candidate in compared.items():
                record(snapshot, f"{direction}_candidate_upper", candidate.upper)
                record(snapshot, f"{direction}_candidate_lower", candidate.lower)
            atr_raw = atr(highs, lows, closes, p["atr_period"])  # [S1]
            if math.isfinite(atr_raw):
                atr_value = priced(atr_raw, round_px)
                if atr_value.rounded > 0:
                    for direction, candidate in triggered.items():
                        if confirmed[direction]:
                            side_closes = ask[-1] if direction == "long" else bid[-1]  # [E5]
                            reference = priced(side_closes[-1], round_px)
                            price_checks = {}
                            amounts = self.order_prices(
                                direction, candidate, reference, candle, atr_value, round_px, price_checks
                            )
                            record(price_checks, "risk_reference_prev", priced(side_closes[-2], round_px))
                            price_evidence[direction] = price_checks
                            if amounts is not None:
                                proposals.append((direction, candidate, amounts))

        self.register_patterns(round_px)  # [E5] 登記當根形態前，先處理既有候選。
        if len(proposals) != 1:
            return None  # [E5]
        direction, candidate, (stop, target) = proposals[0]
        snapshot.update(candidate.evidence)
        snapshot.update(price_evidence.pop(direction))
        for other_direction, checks in price_evidence.items():
            snapshot.update({f"{other_direction}_{key}": value for key, value in checks.items()})
        snapshot["pattern_first_index"] = candidate.first
        snapshot["pattern_last_index"] = candidate.last
        record(snapshot, "hist", hist)
        record(snapshot, "hist_prev", hist_prev)
        for name, bar in (("", candle), ("_prev", prior)):
            record(snapshot, f"mid_open{name}", bar.opening)
            record(snapshot, f"mid_high{name}", bar.high)
            record(snapshot, f"mid_low{name}", bar.low)
            record(snapshot, f"mid_close{name}", bar.close)
        record(snapshot, "atr", atr_value)
        record(snapshot, "atr_prev", priced(atr(highs[:-1], lows[:-1], closes[:-1], p["atr_period"]), round_px))
        snapshot["atr_method"] = "sma"
        # [X2] 固定保護價交由平台出場。[P1] 以平台基礎倉位乘固定比例。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=p["size_factor"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
