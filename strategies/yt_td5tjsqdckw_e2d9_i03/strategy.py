"""主擺動破位後首次回踩反轉。"""

from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "pullback_candles": 2,
    "body_fraction": 0.50,
    "retrace_fraction": 0.382,
    "platform_bars": 2,
    "test_lookback": 150,
    "min_tests": 2,
    "stop_buffer": 3,
    "reward_risk": 1.4,
    "size_fraction": 1,
}
RANGES = {"reward_risk": (1.4, 2.0)}
POINT_SIZE = 0.0001


class Price(NamedTuple):
    raw: float
    rounded: float


def priced(ctx, value):
    value = float(value)
    return Price(value, ctx.round_price(value))


def outward(first, second, direction):
    # [D1] 同價保留先出現的原值。direction 為多時用下界，為空時用上界。
    if first is None or direction * second.rounded < direction * first.rounded:
        return second
    return first


class Candle(NamedTuple):
    open_time: np.datetime64
    close_time: np.datetime64
    opening: Price
    high: Price
    low: Price
    closing: Price
    body_top: Price
    body_bottom: Price
    body_size: Price
    span: Price
    body_threshold: Price
    color: int
    pressure: int
    bid_close: float
    ask_close: float

    def extreme(self, direction):
        return self.low if direction == 1 else self.high

    def body_edge(self, direction):
        return self.body_bottom if direction == 1 else self.body_top


def make_candle(ctx, params, open_time, close_time, opening, high, low, bid_close, ask_close):
    # [D1]
    opening, high, low = priced(ctx, opening), priced(ctx, high), priced(ctx, low)
    closing = priced(ctx, (bid_close + ask_close) / 2)
    # [D3]
    if closing.rounded > opening.rounded:
        color, body_bottom, body_top = 1, opening, closing
    elif closing.rounded < opening.rounded:
        color, body_bottom, body_top = -1, closing, opening
    else:
        color, body_bottom, body_top = 0, opening, opening
    body_size = priced(ctx, body_top.raw - body_bottom.raw)
    span = priced(ctx, high.raw - low.raw)
    threshold = priced(ctx, span.raw * params["body_fraction"])
    pressure = color if span.rounded > 0 and body_size.rounded > threshold.rounded else 0
    return Candle(open_time, close_time, opening, high, low, closing, body_top, body_bottom,
                  body_size, span, threshold, color, pressure, float(bid_close), float(ask_close))


class Zone(NamedTuple):
    lower: Price
    upper: Price

    def edge(self, direction):
        return self.lower if direction == 1 else self.upper

    def touches(self, bar):
        # [D7]
        return bar.low.rounded <= self.upper.rounded and bar.high.rounded >= self.lower.rounded


class Structure:
    def __init__(self, direction, seed_bar):
        # [D4]
        self.direction = direction
        self.impulse = seed_bar.extreme(-direction)
        self.pullback_count = 0
        self.pullback_bar = None

    def restart(self, bar):
        self.impulse = bar.extreme(-self.direction)
        self.pullback_count = 0
        self.pullback_bar = None

    def advance(self, bar, params, audit):
        # [D4]
        direction = self.direction
        prefix = "up" if direction == 1 else "down"
        audit[f"{prefix}_impulse"] = self.impulse
        audit[f"{prefix}_pullback_count"] = self.pullback_count
        if self.pullback_count == params["pullback_candles"]:
            if direction * bar.closing.rounded > direction * self.impulse.rounded:
                confirmed = self.pullback_bar
                self.restart(bar)
                return confirmed
        elif direction * bar.extreme(-direction).rounded > direction * self.impulse.rounded:
            self.restart(bar)
            return None
        elif bar.pressure == -direction:
            # [D2]
            self.pullback_count += 1

        if self.pullback_count:
            previous = self.pullback_bar
            if previous is not None:
                audit[f"{prefix}_pullback_extreme"] = previous.extreme(direction)
            if previous is None or (
                direction * bar.extreme(direction).rounded < direction * previous.extreme(direction).rounded
            ):
                self.pullback_bar = bar
        return None


def count_tests(zone, defense, history):
    # [F1] 只在破位時統計回看窗口內觸區序列的起點。
    lows = np.fromiter((bar.low.rounded for bar in history), dtype=float, count=len(history))
    highs = np.fromiter((bar.high.rounded for bar in history), dtype=float, count=len(history))
    touches = (lows <= zone.upper.rounded) & (highs >= zone.lower.rounded)
    starts = touches.copy()
    starts[1:] &= ~touches[:-1]
    count = int(np.count_nonzero(starts))
    # 初始區取自防守根自身的影線，因此防守根在窗內時必屬於一組。
    if history and history[0].close_time <= defense.close_time <= history[-1].close_time:
        count -= 1
    return count


def is_pivot(left, center, right, direction, audit):
    # [D13]
    if left is None:
        return False
    before, at, after = (bar.extreme(direction) for bar in (left, center, right))
    audit.update(pivot_left=before, pivot_center=at, pivot_right=after)
    return direction * at.rounded < direction * before.rounded and direction * at.rounded <= direction * after.rounded


def wick_boundary(ctx, bar, direction, fraction):
    # [D11]
    return priced(ctx, bar.extreme(-direction).raw - direction * bar.span.raw * fraction)


class Reversal:
    def __init__(self, direction, breakout, defense, initial_zone, test_count, platform_bars):
        self.direction = direction
        self.breakout = breakout
        self.defense = defense
        self.initial_zone = initial_zone
        self.zone = initial_zone
        self.test_count = test_count
        self.platform_left = platform_bars
        self.platform_overlap = None
        self.platform_audit = {}
        self.pending_zone = None
        self.first_touch = None
        self.continuation = breakout.extreme(-direction)
        self.retest_extreme = None
        self.first_pivot = None
        self.first_leg_shadow = None
        self.first_leg_body = None
        self.terminal_zone = None
        self.neck_pivot = None
        self.second_pivot = None
        self.second_leg_extreme = None
        self.conservative_finished = False

    def advance_platform(self, ctx, bar, audit):
        # [D8]
        if self.pending_zone is not None:
            self.zone = self.pending_zone
            self.pending_zone = None
        if self.platform_left == 0:
            return
        direction = self.direction
        adjacent_edge = self.initial_zone.edge(-direction)
        audit["platform_adjacent_edge"] = adjacent_edge
        if direction * bar.extreme(direction).rounded <= direction * adjacent_edge.rounded:
            self.platform_left = 0
            return

        overlap = self.platform_overlap
        if overlap is None:
            overlap = Zone(bar.low, bar.high)
        else:
            audit.update(platform_prior_lower=overlap.lower, platform_prior_upper=overlap.upper)
            overlap = Zone(outward(overlap.lower, bar.low, -1), outward(overlap.upper, bar.high, 1))
        self.platform_overlap = overlap
        self.platform_left -= 1
        if self.platform_left == 0:
            width = priced(ctx, self.initial_zone.upper.raw - self.initial_zone.lower.raw)
            overlap_width = priced(ctx, overlap.upper.raw - overlap.lower.raw)
            gap = priced(ctx, direction * (overlap.edge(direction).raw - adjacent_edge.raw))
            self.platform_audit = {
                "platform_lower": overlap.lower, "platform_upper": overlap.upper,
                "platform_gap": gap, "initial_zone_width": width, "platform_overlap_width": overlap_width,
            }
            audit.update(self.platform_audit)
            if overlap_width.rounded > 0 and gap.rounded <= width.rounded:
                if direction == 1:
                    self.pending_zone = Zone(self.initial_zone.lower, overlap.upper)
                else:
                    self.pending_zone = Zone(overlap.lower, self.initial_zone.upper)

    def conservative(self, bar, prev, left, pressure, audit):
        # [D13]
        if self.conservative_finished:
            return None
        direction = self.direction
        if self.first_pivot is None:
            if (prev is not None and prev.close_time >= self.first_touch.close_time
                    and self.zone.touches(prev) and is_pivot(left, prev, bar, direction, audit)):
                self.first_pivot = prev
                # [D12] [D13] 確認根尚未計入第一腿極值。
                if direction == 1:
                    self.terminal_zone = Zone(self.first_leg_shadow, self.first_leg_body)
                else:
                    self.terminal_zone = Zone(self.first_leg_body, self.first_leg_shadow)
            else:
                self.first_leg_shadow = outward(self.first_leg_shadow, bar.extreme(direction), direction)
                self.first_leg_body = outward(self.first_leg_body, bar.body_edge(direction), direction)
                return None

        terminal = self.terminal_zone
        audit.update(terminal_lower=terminal.lower, terminal_upper=terminal.upper)
        if direction * bar.closing.rounded < direction * terminal.edge(direction).rounded:
            # [D12] [D13] 確認極值與確認壓力的當根均先檢查收盤。
            self.conservative_finished = True
            return None

        if self.neck_pivot is None:
            if prev.close_time > self.first_pivot.close_time and is_pivot(left, prev, bar, -direction, audit):
                self.neck_pivot = prev
                self.second_leg_extreme = bar.extreme(direction)
            return None

        if self.second_pivot is None:
            if (prev.close_time > self.neck_pivot.close_time
                    and terminal.touches(prev) and is_pivot(left, prev, bar, direction, audit)):
                self.second_pivot = prev
            else:
                self.second_leg_extreme = outward(self.second_leg_extreme, bar.extreme(direction), direction)
                return None

        if pressure:
            self.conservative_finished = True
            # [S2]
            return outward(self.first_leg_shadow, self.second_leg_extreme, direction)
        return None

    def advance(self, ctx, bar, prev, left, params, audit):
        self.advance_platform(ctx, bar, audit)
        direction = self.direction
        zone = self.zone
        audit.update(zone_lower=zone.lower, zone_upper=zone.upper, continuation=self.continuation)
        # [D9] 作廢優先於觸區、型態與入場。
        if direction * bar.closing.rounded < direction * zone.edge(direction).rounded:
            return True, None
        touches = zone.touches(bar)
        if self.first_touch is None:
            # [F2]
            if not touches:
                self.continuation = outward(self.continuation, bar.extreme(-direction), -direction)
                return False, None
            self.first_touch = bar

        finished = direction * bar.closing.rounded > direction * self.continuation.rounded
        if self.retest_extreme is not None:
            audit["retest_prior_extreme"] = self.retest_extreme
        self.retest_extreme = outward(self.retest_extreme, bar.extreme(direction), direction)
        audit["retest_extreme"] = self.retest_extreme

        # [D10]
        engulfing = (prev is not None and prev.color == -direction and bar.color == direction
                     and bar.body_size.rounded > prev.body_size.rounded)
        # [D11] 錘子線比較實體下緣，射擊之星比較實體上緣。
        wick_limit = wick_boundary(ctx, bar, direction, params["retrace_fraction"])
        audit["wick_limit"] = wick_limit
        wick_pattern = (bar.high.rounded > bar.low.rounded
                        and direction * bar.body_edge(direction).rounded > direction * wick_limit.rounded)
        audit.update(engulfing=engulfing, wick_pattern=wick_pattern)
        conservative = self.conservative(bar, prev, left, bar.pressure == direction or wick_pattern, audit)

        # [E3] [E4] [E5] 同根出現兩類型態時，保守型極值優先。
        if conservative is not None:
            audit["pattern"] = "conservative"
            return finished, conservative
        if touches and (engulfing or wick_pattern):
            # [S2]
            signal_extreme = self.retest_extreme
            if engulfing and prev.close_time < self.first_touch.close_time:
                signal_extreme = outward(prev.extreme(direction), signal_extreme, direction)
            audit["pattern"] = "aggressive"
            return finished, signal_extreme
        return finished, None


def candle_audit(bar):
    return {
        "mid_open": bar.opening, "mid_high": bar.high, "mid_low": bar.low, "mid_close": bar.closing,
        "body_top": bar.body_top, "body_bottom": bar.body_bottom, "body_size": bar.body_size,
        "range": bar.span, "body_threshold": bar.body_threshold,
    }


def add_snapshot(snapshot, audit, suffix):
    for name, value in audit.items():
        key = name + suffix
        if isinstance(value, Price):
            snapshot[key] = value.raw
            snapshot[key + "_r"] = value.rounded
        else:
            snapshot[key] = value


class Strategy:
    title = "主擺動破位後首次回踩反轉"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 須為數值")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 須在 {lower} 至 {upper} 之間")
            elif value != default:
                raise ValueError(f"{name} 固定為 {default}")
            else:
                values[name] = default

        self.params = values
        self.history = []
        self.previous_audit = {}
        self.trend = 0
        self.defense = None
        self.upward = None
        self.downward = None
        self.candidate = None

    def reset_structure(self, bar):
        # [D5]
        self.trend = 0
        self.defense = None
        self.upward = Structure(1, bar)
        self.downward = Structure(-1, bar)

    def advance_structure(self, bar, audit):
        # [D5]
        if self.upward is None:
            self.reset_structure(bar)
            return None
        if self.trend == 0:
            up = self.upward.advance(bar, self.params, audit)
            down = self.downward.advance(bar, self.params, audit)
            if up is not None and down is not None:
                if bar.color == 0:
                    self.reset_structure(bar)
                else:
                    self.trend = bar.color
                    self.defense = up if self.trend == 1 else down
            elif up is not None:
                self.trend, self.defense = 1, up
            elif down is not None:
                self.trend, self.defense = -1, down
            return None

        defense = self.defense
        level = defense.extreme(self.trend)
        audit["defense_level"] = level
        # [E1] [E2] 用前一根當時已知的防守位先判破位。
        if self.trend * bar.closing.rounded < self.trend * level.rounded:
            direction = -self.trend
            self.reset_structure(bar)
            return direction, defense

        tracker = self.upward if self.trend == 1 else self.downward
        confirmed = tracker.advance(bar, self.params, audit)
        if confirmed is not None:
            self.defense = confirmed
        return None

    def new_candidate(self, bar, breakout):
        # [D5] [D6] [D7] 新破位即取代之前的候選。
        direction, defense = breakout
        self.candidate = None
        if direction == 1:
            zone = Zone(defense.body_top, defense.high)
        else:
            zone = Zone(defense.low, defense.body_bottom)
        # [F1]
        tests = count_tests(zone, defense, self.history)
        if tests >= self.params["min_tests"]:
            self.candidate = Reversal(direction, bar, defense, zone, tests, self.params["platform_bars"])

    def entry(self, ctx, candidate, bar, prev, signal_extreme, audit):
        # [E5]
        if ctx.position is not None or ctx.order is not None:
            return None

        # [S1] [S2] 區界先傳入，取整平手以區界為準。
        direction = candidate.direction
        zone_edge = candidate.zone.edge(direction)
        anchor = outward(zone_edge, signal_extreme, direction)
        stop = priced(ctx, anchor.raw - direction * self.params["stop_buffer"] * POINT_SIZE)
        # [X2]
        estimate = priced(ctx, bar.ask_close if direction == 1 else bar.bid_close)
        risk = priced(ctx, direction * (estimate.raw - stop.raw))
        if risk.rounded <= 0:
            return None
        # [X1] [X2] 開倉指令同時設定全倉的固定止盈與止損。
        target = estimate.raw + direction * risk.raw * self.params["reward_risk"]

        snapshot = {}
        add_snapshot(snapshot, self.previous_audit, "_prev")
        add_snapshot(snapshot, audit, "")
        add_snapshot(snapshot, candidate.platform_audit, "")
        add_snapshot(snapshot, {
            "breakout_close": candidate.breakout.closing,
            "breakout_defense": candidate.defense.extreme(-direction),
            "defense_time": str(candidate.defense.open_time),
            "initial_zone_lower": candidate.initial_zone.lower,
            "initial_zone_upper": candidate.initial_zone.upper,
            "historical_tests": candidate.test_count,
            "min_tests": self.params["min_tests"],
            "first_touch_time": str(candidate.first_touch.open_time),
            "breakout_time": str(candidate.breakout.open_time),
            "stop_extreme": signal_extreme,
            "stop_anchor": anchor,
            "stop": stop,
            "estimated_entry": estimate,
            "estimated_risk": risk,
        }, "")
        if prev is not None:
            add_snapshot(snapshot, {
                "estimated_entry": priced(ctx, prev.ask_close if direction == 1 else prev.bid_close),
                "wick_limit": wick_boundary(ctx, prev, direction, self.params["retrace_fraction"]),
            }, "_prev")
        if candidate.first_pivot is not None:
            add_snapshot(snapshot, {
                "first_pivot_time": str(candidate.first_pivot.open_time),
                "first_leg_shadow": candidate.first_leg_shadow,
                "first_leg_body": candidate.first_leg_body,
            }, "")
        if candidate.second_pivot is not None:
            add_snapshot(snapshot, {
                "neck_pivot_time": str(candidate.neck_pivot.open_time),
                "second_pivot_time": str(candidate.second_pivot.open_time),
                "second_leg_extreme": candidate.second_leg_extreme,
            }, "")

        # [P1]
        return Open("long" if direction == 1 else "short", stop=stop.raw, target=target,
                    indicators=snapshot, size_factor=self.params["size_fraction"])

    def observe(self, ctx, bar, allow_candidate, current, audit):
        breakout = self.advance_structure(bar, audit)
        if breakout is not None:
            # [D5] [D9] 候選最早在初始化完成時的當前根建立，回踩從其後才算。
            if allow_candidate:
                self.new_candidate(bar, breakout)
            return None
        candidate = self.candidate
        if candidate is None:
            return None

        prev = self.history[-1] if self.history else None
        left = self.history[-2] if len(self.history) >= 2 else None
        finished, extreme = candidate.advance(ctx, bar, prev, left, self.params, audit)
        instruction = self.entry(ctx, candidate, bar, prev, extreme, audit) if current and extreme is not None else None
        # [D9] [E5] 推進越界當根先完成入場判定，再終止候選。
        if finished or instruction is not None:
            self.candidate = None
        return instruction

    def on_bar(self, ctx):
        # [D1] [D5] 只讀已收盤 H4，首次重放可見歷史，其後只推進新根。
        lookback = self.params["test_lookback"]
        data = ctx.bars("H4", lookback + 1)
        if data.empty:
            return None
        close_times = data["close_time"].to_numpy(dtype="datetime64[ns]")
        first_call = not self.history
        start = 0 if first_call else close_times.searchsorted(self.history[-1].close_time, side="right")
        if start == len(close_times):
            return None

        times = data["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
        bid_close = data["bid_close"].to_numpy()[start:]
        ask_close = data["ask_close"].to_numpy()[start:]
        middle = tuple((data[bid].to_numpy()[start:] + data[ask].to_numpy()[start:]) / 2 for bid, ask in (
            ("bid_open", "ask_open"), ("bid_high", "ask_high"), ("bid_low", "ask_low"),
        ))
        for row in zip(times, close_times[start:], *middle, bid_close, ask_close):
            bar = make_candle(ctx, self.params, *row)
            audit = candle_audit(bar)
            current = bar.close_time == close_times[-1]
            instruction = self.observe(ctx, bar, current or not first_call, current, audit)
            self.previous_audit = audit
            self.history.append(bar)
            if len(self.history) > lookback:
                del self.history[0]
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
