"""高週期主擺動位回踩與雙底雙頂策略。"""

from dataclasses import dataclass
from math import isfinite

from fx.backtest.strategy import Open


DEFAULTS = {
    "pullback_bars": 2,
    "atr_period": 14,
    "stop_atr_mult": 1.0,
    "pullback_atr_mult": 1.0,
    "merge_atr_mult": 0.1,
    "target_pivot_side": 1,
}
RANGES = {}
TUNING_TIMEFRAMES = ("H1", "H4")  # [D2] [D3]
STRUCTURE_TIMEFRAMES = {"H1": "H4", "H4": "D1"}
MISSING_PRICE = float("nan")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    end: object
    high: Price | None
    low: Price | None
    close: Price | None


@dataclass(frozen=True)
class DecisionBar(Bar):
    start: object
    open_px: Price | None
    bid_close: float
    ask_close: float


@dataclass(frozen=True)
class Pivot:
    center: Bar
    neighbors: tuple[Bar, ...]


def price(round_price, value):
    # [D1] 比較使用取整值，原值留給公式、價位指令及快照。
    value = float(value)
    if isfinite(value):
        return Price(value, round_price(value))
    return None


def midpoint(bars, rows, field):
    # [D1]
    bid = bars[f"bid_{field}"].to_numpy(dtype=float, na_value=MISSING_PRICE)[rows]
    ask = bars[f"ask_{field}"].to_numpy(dtype=float, na_value=MISSING_PRICE)[rows]
    return (bid + ask) / 2


def new_rows(bars, last_end, now):
    # [D1] [D3] 時鐘閘口的時間欄轉為 UTC 的 NumPy 時間。
    ends = bars["close_time"].to_numpy(dtype="datetime64[ns]")
    first = 0 if last_end is None else ends.searchsorted(last_end, side="right")
    past = ends.searchsorted(now, side="right")
    return slice(first, past), ends[first:past]


def more_extreme(candidate, reference, direction):
    # [D1] 等價時保留先出現的原值。
    return direction * candidate.rounded > direction * reference.rounded


def intersects(bar, lower, upper):
    # [D1] [E1]
    return bar.low.rounded <= upper.rounded and bar.high.rounded >= lower.rounded


def record_price(snapshot, name, value):
    if value is not None:
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def record_bar(snapshot, prefix, bar, suffix=""):
    if bar is not None:
        snapshot[f"{prefix}close_time{suffix}"] = str(bar.end)
        record_price(snapshot, f"{prefix}high{suffix}", bar.high)
        record_price(snapshot, f"{prefix}low{suffix}", bar.low)
        record_price(snapshot, f"{prefix}close{suffix}", bar.close)


def record_decision_bar(snapshot, prefix, bar, suffix=""):
    if bar is not None:
        record_bar(snapshot, prefix, bar, suffix)
        snapshot[f"{prefix}open_time{suffix}"] = str(bar.start)
        record_price(snapshot, f"{prefix}open{suffix}", bar.open_px)


class WilderATR:
    def __init__(self, period):
        self.period = period
        self.close = None
        self.total = 0.0
        self.count = 0
        self.value = None
        self.previous_value = None

    def step(self, bar, valid):
        # [D5] 首有效根只提供前收盤，後續 n 個 TR 的均值才是種子。
        self.previous_value = self.value
        if not valid:
            self.close = None
            self.total = 0.0
            self.count = 0
            self.value = None
            return

        if self.close is not None:
            high, low = bar.high.raw, bar.low.raw
            tr = max(high - low, abs(high - self.close), abs(low - self.close))
            if self.value is None:
                self.total += tr
                self.count += 1
                if self.count == self.period:
                    self.value = self.total / self.period
            else:
                self.value = (self.value * (self.period - 1) + tr) / self.period
        self.close = bar.close.raw


class Strategy:
    title = "高週期主擺動位回踩與雙底雙頂策略"

    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
        self.params = DEFAULTS.copy()

        self.decision_atr = WilderATR(self.params["atr_period"])
        self.structure_atr = WilderATR(self.params["atr_period"])
        self.last_decision = None
        self.last_structure = None
        self.previous_structure = None
        self.structure_comparisons = {}

        self.direction = 0
        self.ever_tradeable = False
        self.range_low = None
        self.range_high = None
        self.defense = None
        self.impulse = None
        self.impulse_time = None
        self.reaction = None
        self.pullback_count = 0
        self.pullback_locked = False

        self.breakout_time = None
        self.major = None
        self.zone_low = None
        self.zone_high = None
        self.zone_comparisons = {}
        self.pivot_window = []
        self.target_pivots = []

        self.candidate = None
        self.body_edge = None
        self.pattern_extreme = None
        self.departure = None
        self.departure_prev_close = None
        self.retest = None

    def on_bar(self, ctx):
        # [D2] [D3] 同時到期時，結構與可交易方向先完成更新。
        timeframe = ctx.timeframe
        if timeframe not in STRUCTURE_TIMEFRAMES:
            raise ValueError(f"不支援判定週期 {timeframe}")
        now = ctx.now.to_datetime64()
        round_price = ctx.round_price
        atr_bars = self.params["atr_period"] + 1
        pivot_bars = 2 * self.params["target_pivot_side"] + 1
        structure = ctx.bars(STRUCTURE_TIMEFRAMES[timeframe], max(atr_bars, pivot_bars))
        self.advance_structure_bars(structure, now, round_price)

        decision = ctx.bars(timeframe, atr_bars)
        if not len(decision):
            return None
        last_end = None if self.last_decision is None else self.last_decision.end
        rows, ends = new_rows(decision, last_end, now)
        if not len(ends):
            return None
        starts = decision["open_time"].to_numpy(dtype="datetime64[ns]")[rows]
        bid = decision["bid_close"].to_numpy(dtype=float, na_value=MISSING_PRICE)[rows]
        ask = decision["ask_close"].to_numpy(dtype=float, na_value=MISSING_PRICE)[rows]
        highs, lows, opens = (midpoint(decision, rows, field) for field in ("high", "low", "open"))
        closes = (bid + ask) / 2  # [D1]
        for end, start, h, l, o, c, bid_close, ask_close in zip(ends, starts, highs, lows, opens, closes, bid, ask):
            previous = self.last_decision
            bar = DecisionBar(end, price(round_price, h), price(round_price, l), price(round_price, c),
                              start, price(round_price, o), bid_close, ask_close)
            valid = all(value is not None for value in (bar.high, bar.low, bar.close, bar.open_px))
            self.decision_atr.step(bar, valid)  # [D5]
            self.last_decision = bar
            if not valid:
                self.clear_pattern()  # [E5]
            elif end == now:
                return self.advance_pattern(ctx, bar, previous)
        return None

    def advance_structure_bars(self, bars, now, round_price):
        if not len(bars):
            return
        last_end = None if self.last_structure is None else self.last_structure.end
        rows, ends = new_rows(bars, last_end, now)
        if not len(ends):
            return
        highs, lows, closes = (midpoint(bars, rows, field) for field in ("high", "low", "close"))
        for end, h, l, c in zip(ends, highs, lows, closes):
            self.previous_structure = self.last_structure
            self.last_structure = bar = Bar(end, price(round_price, h), price(round_price, l), price(round_price, c))
            valid = all(value is not None for value in (bar.high, bar.low, bar.close))
            previous_close = self.structure_atr.close
            self.structure_atr.step(bar, valid)  # [D5]
            self.structure_comparisons = {}
            if valid:
                prev = self.previous_structure.close if previous_close is not None else None
                self.advance_structure(bar, prev, round_price)
            elif not self.pullback_locked:
                self.pullback_count = 0  # [D5] 無效根斷開連續計數。
            self.advance_pivots(bar)

    def begin_impulse(self, direction, defense, bar):
        # [D6] [D7] [D8]
        self.direction = direction
        self.defense = defense
        self.impulse = bar.high if direction == 1 else bar.low
        self.impulse_time = bar.end
        self.reaction = None
        self.pullback_count = 0
        self.pullback_locked = False

    def advance_structure(self, bar, previous_close, round_price):
        direction = self.direction
        comparisons = self.structure_comparisons
        if direction == 0:
            # [D6] [D8] [F2] 種子與盤整邊界都須由收盤嚴格突破。
            if self.range_low is None:
                if self.structure_atr.value is not None:
                    self.range_low, self.range_high = bar.low, bar.high
                return
            comparisons.update(range_low=self.range_low, range_high=self.range_high)
            if bar.close.rounded > self.range_high.rounded:
                self.begin_impulse(1, self.range_low, bar)
                if self.ever_tradeable:
                    self.set_zone(self.range_high, bar.end, round_price)
            elif bar.close.rounded < self.range_low.rounded:
                self.begin_impulse(-1, self.range_high, bar)
                if self.ever_tradeable:
                    self.set_zone(self.range_low, bar.end, round_price)
            return

        forward, backward = (bar.high, bar.low) if direction == 1 else (bar.low, bar.high)
        comparisons.update(defense=self.defense, impulse=self.impulse, reaction=self.reaction)
        if more_extreme(bar.close, self.defense, -direction):  # [D8] [F2]
            reaction = self.reaction
            if reaction is None or more_extreme(backward, reaction, -direction):
                reaction = backward
            if direction == 1:
                self.range_low, self.range_high = reaction, self.impulse
            else:
                self.range_low, self.range_high = self.impulse, reaction
            self.direction = 0
            self.pullback_locked = False
            self.major = self.breakout_time = None
            self.zone_low = self.zone_high = None
            self.zone_comparisons = {}
            self.target_pivots.clear()
            self.clear_pattern()
            return

        if self.pullback_locked and more_extreme(bar.close, self.impulse, direction):  # [D4] [D7]
            major, defense = self.impulse, self.reaction
            self.begin_impulse(direction, defense, bar)
            self.ever_tradeable = True
            self.set_zone(major, bar.end, round_price)
            return

        if not self.pullback_locked and more_extreme(forward, self.impulse, direction):  # [D7]
            self.begin_impulse(direction, self.defense, bar)
            return
        if self.reaction is None or more_extreme(backward, self.reaction, -direction):  # [D7]
            self.reaction = backward
        if self.pullback_locked:
            return
        if previous_close is not None and more_extreme(bar.close, previous_close, -direction):
            self.pullback_count += 1  # [D4] [D7]
        else:
            self.pullback_count = 0
        atr = self.structure_atr.value
        if self.pullback_count >= self.params["pullback_bars"] and atr is not None:
            depth = price(round_price, direction * (self.impulse.raw - self.reaction.raw))
            minimum = price(round_price, atr * self.params["pullback_atr_mult"])
            comparisons.update(pullback_depth=depth, pullback_minimum=minimum)
            self.pullback_locked = depth.rounded >= minimum.rounded  # [D7]

    def set_zone(self, major, end, round_price):
        # [D9] 進入盤整即清除前主位，因此只比較同方向的連續突破。
        previous = self.major
        atr = self.structure_atr.value
        self.zone_comparisons = {}
        self.zone_low = self.zone_high = major
        if previous is not None and atr is not None:
            gap = price(round_price, abs(major.raw - previous.raw))
            limit = price(round_price, atr * self.params["merge_atr_mult"])
            self.zone_comparisons.update(major_prev=previous, zone_gap=gap, zone_gap_limit=limit)
            if gap.rounded <= limit.rounded:
                self.zone_low = major if major.rounded < previous.rounded else previous
                self.zone_high = major if major.rounded > previous.rounded else previous
        self.major = major
        self.breakout_time = end
        self.target_pivots.clear()
        self.clear_pattern()

    def advance_pivots(self, bar):
        # [X3] 視窗含相鄰實際收盤根。局部頂只比較 H，局部底只比較 L。
        side = self.params["target_pivot_side"]
        window = self.pivot_window
        window.append(bar)
        if len(window) > 2 * side + 1:
            window.pop(0)
        if len(window) < 2 * side + 1 or self.breakout_time is None:
            return
        center = window[side]
        if center.end < self.breakout_time:
            return
        direction = self.direction
        level, edge = (center.high, self.zone_high) if direction == 1 else (center.low, self.zone_low)
        if level is None or not more_extreme(level, edge, direction):
            return
        neighbors = tuple(window[:side] + window[side + 1:])
        for neighbor in neighbors:
            other = neighbor.high if direction == 1 else neighbor.low
            if other is None or not more_extreme(level, other, direction):
                return
        # [X3] 按收盤順序，只需保留最新兩個以排除當前推進根。
        self.target_pivots.append(Pivot(center, neighbors))
        if len(self.target_pivots) > 2:
            self.target_pivots.pop(0)

    def clear_pattern(self):
        # [D8] [D9] [E5]
        self.candidate = None
        self.body_edge = None
        self.pattern_extreme = None
        self.departure = None
        self.departure_prev_close = None
        self.retest = None

    def set_candidate(self, bar, extreme, direction):
        # [E2] 開盤先於收盤，兩者取整相等時保留開盤原值。
        self.candidate = bar
        self.pattern_extreme = extreme
        self.body_edge = bar.close if more_extreme(bar.close, bar.open_px, -direction) else bar.open_px

    def advance_pattern(self, ctx, bar, previous):
        direction = self.direction
        if direction == 0 or self.breakout_time is None:  # [F1] [F2]
            return None
        extreme = bar.low if direction == 1 else bar.high
        previous_close = None if previous is None else previous.close
        if self.departure is not None:
            first_extreme = self.candidate.low if direction == 1 else self.candidate.high
            if more_extreme(bar.close, first_extreme, -direction):  # [E3] [E4] [E5]
                self.clear_pattern()

        if self.candidate is None:
            if bar.start >= self.breakout_time and intersects(bar, self.zone_low, self.zone_high):  # [E1] [E2] [E5]
                self.set_candidate(bar, extreme, direction)
            return None

        if self.departure is None:
            if more_extreme(extreme, self.pattern_extreme, -direction):  # [E2]
                self.set_candidate(bar, extreme, direction)
            elif (more_extreme(extreme, self.body_edge, direction) and previous_close is not None
                  and more_extreme(bar.close, previous_close, direction)):
                self.departure = bar
                self.departure_prev_close = previous_close
            return None

        previous_extreme = self.pattern_extreme
        if more_extreme(extreme, previous_extreme, -direction):  # [E3] [E4]
            self.pattern_extreme = extreme
        if self.retest is None:
            lower, upper = ((self.candidate.low, self.body_edge) if direction == 1
                            else (self.body_edge, self.candidate.high))
            if intersects(bar, lower, upper):  # [E1] [E3] [E4]
                self.retest = bar
            return None

        if not more_extreme(bar.close, bar.open_px, direction):  # [E1] [E3] [E4]
            return None
        entry = self.make_entry(ctx, bar, previous, previous_extreme)
        self.clear_pattern()  # [E5] 首次確認消耗型態，即使當次無法發單。
        return entry

    def select_target(self, round_price):
        # [X1] [X2] [X3]
        target = self.impulse
        for pivot in reversed(self.target_pivots):
            center = pivot.center
            if center.end == self.impulse_time:
                continue
            direction = self.direction
            level = center.high if direction == 1 else center.low
            gap = price(round_price, abs(level.raw - target.raw))
            limit = price(round_price, self.structure_atr.value * self.params["merge_atr_mult"])
            if gap.rounded <= limit.rounded:
                if more_extreme(level, target, -direction) or (
                    level.rounded == target.rounded and center.end < self.impulse_time
                ):
                    target = level
            return target, pivot, gap, limit
        return target, None, None, None

    def make_entry(self, ctx, bar, previous, previous_extreme):
        if self.decision_atr.value is None or self.structure_atr.value is None:  # [D5] [E5]
            return None
        if ctx.position is not None or ctx.order is not None:  # [F3]
            return None

        direction = self.direction  # [F1] 高週期先更新，方向即為本型態方向。
        round_price = ctx.round_price
        distance = self.params["stop_atr_mult"] * self.decision_atr.value
        stop = price(round_price, self.pattern_extreme.raw - direction * distance)  # [S1] [S2]
        target, pivot, gap, limit = self.select_target(round_price)  # [X1] [X2] [X3]
        execution_close = price(round_price, bar.ask_close if direction == 1 else bar.bid_close)
        if stop is None or target is None or execution_close is None:  # [F3]
            return None
        if not (more_extreme(execution_close, stop, direction) and more_extreme(target, execution_close, direction)):
            return None  # [F3] 嚴格位於止損與止盈之間。

        name = "long" if direction == 1 else "short"
        snapshot = self.entry_snapshot(round_price, bar, previous, previous_extreme, execution_close,
                                       stop, target, pivot, gap, limit, name)
        # [E5] [F3] [X4] [P1] 原值提交，由平台執行市價入場與固定止損止盈。
        return Open(name, stop=stop.raw, target=target.raw, indicators=snapshot, size_factor=1)

    def entry_snapshot(self, round_price, bar, previous, previous_extreme, execution_close,
                       stop, target, pivot, gap, limit, direction):
        snapshot = {
            "structure_direction": direction,
            "breakout_time": str(self.breakout_time),
            "impulse_time": str(self.impulse_time),
            "atr_method": "wilder",
            "atr_seed": "sma_tr_after_first_close",
        }
        record_decision_bar(snapshot, "", bar)
        record_decision_bar(snapshot, "", previous, "_prev")
        record_bar(snapshot, "structure_", self.last_structure)
        record_bar(snapshot, "structure_", self.previous_structure, "_prev")
        record_decision_bar(snapshot, "candidate_", self.candidate)
        record_decision_bar(snapshot, "departure_", self.departure)
        record_decision_bar(snapshot, "retest_", self.retest)
        compared = {
            "execution_close": execution_close,
            "stop": stop, "target": target, "target_base": self.impulse,
            "target_gap": gap, "target_gap_limit": limit,
            "major": self.major, "zone_low": self.zone_low, "zone_high": self.zone_high,
            "body_edge": self.body_edge, "pattern_extreme": self.pattern_extreme,
            "pattern_extreme_prev": previous_extreme,
            "departure_close_prev": self.departure_prev_close,
        }
        if previous is not None:
            previous_quote = previous.ask_close if direction == "long" else previous.bid_close
            compared["execution_close_prev"] = price(round_price, previous_quote)
        compared.update(self.zone_comparisons)
        compared.update({f"structure_{key}_before": value for key, value in self.structure_comparisons.items()})
        for key, value in compared.items():
            record_price(snapshot, key, value)
        for prefix, atr in (("atr", self.decision_atr), ("structure_atr", self.structure_atr)):
            for suffix, value in (("", atr.value), ("_prev", atr.previous_value)):
                if value is not None:
                    record_price(snapshot, f"{prefix}{suffix}", price(round_price, value))
        if pivot is not None:
            record_bar(snapshot, "pivot_", pivot.center)
            for index, neighbor in enumerate(pivot.neighbors):
                record_bar(snapshot, f"pivot_neighbor_{index}_", neighbor)
        return snapshot
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
