"""順勢回調與三種入場確認。"""

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import rma, sma


DEFAULTS = {
    "major_pivot_span": 5,
    "minor_pivot_span": 2,
    "sma_period": 50,
    "rsi_period": 14,
    "rsi_midline": 50,
    "hammer_shadow_ratio": 2,
    "reward_risk": 1.5,
}
RANGES = {'major_pivot_span': (4, 7), 'minor_pivot_span': (1, 3), 'sma_period': (40, 65), 'rsi_period': (10, 20), 'hammer_shadow_ratio': (2, 3), 'reward_risk': (1.25, 2.0)}
INTEGER_PARAMS = (
    "major_pivot_span",
    "minor_pivot_span",
    "sma_period",
    "rsi_period",
    "hammer_shadow_ratio",
)
# 參數表的固定取值同時用於檢查顯式傳入的參數。
FIXED_PARAMS = {
    "rsi_midline": 50,
}
RSI_SCALE = 100  # [D7]
LONG, SHORT = 1, -1
SIDES = (LONG, SHORT)


class Price(NamedTuple):
    raw: float
    rounded: float


class Bar(NamedTuple):
    index: int
    open_px: Price
    high: Price
    low: Price
    close: Price
    bid_low: float
    ask_high: float
    bid_close: float
    ask_close: float


class Pivot(NamedTuple):
    index: int
    price: Price


class Level(NamedTuple):
    identity: tuple
    price: Price


class Pullback(NamedTuple):
    origin: Pivot
    extreme_close: Price
    stop: float


class Touch(NamedTuple):
    bar: Bar
    level: Price
    level_prev: Price
    close_prev: Price


class Frame(NamedTuple):
    bar: Bar
    major: tuple
    minor: tuple
    pivot_tests: tuple
    pullbacks: tuple
    levels: tuple
    rsi_value: Price | None


def price(ctx, raw):
    # [D1]
    value = float(raw)
    return Price(value, ctx.round_price(value) if isfinite(value) else np.nan)


def line_value(ctx, anchors, index):
    # [D3]
    older, newer = anchors
    raw = older.price.raw + (newer.price.raw - older.price.raw) * (
        index - older.index
    ) / (newer.index - older.index)
    return price(ctx, raw)


def swing_extreme(bar, side):
    return bar.high if side == LONG else bar.low


def confirm_pivots(recent_bars, span, swings):
    # [D2]
    width = span * 2 + 1
    if len(recent_bars) < width:
        return swings, ((), ())
    center = recent_bars[-span - 1]
    left = recent_bars[-width:-span - 1]
    right = recent_bars[-span:]
    updated = []
    tests = []
    for side, confirmed in zip(SIDES, swings):
        candidate = swing_extreme(center, side)
        left_limit, right_limit = (
            max(
                (swing_extreme(bar, side) for bar in wing),
                key=lambda value: side * value.rounded if isfinite(value.rounded) else np.inf,
            )
            for wing in (left, right)
        )
        tests.append((candidate, left_limit, right_limit))
        pivot_price = side * candidate.rounded
        if pivot_price > side * left_limit.rounded and pivot_price > side * right_limit.rounded:
            confirmed = confirmed[-1:] + (Pivot(center.index, candidate),)
        updated.append(confirmed)
    return tuple(updated), tuple(tests)


def conversion_level(side, remembered, candidates, bar, prev):
    # [D4]
    if candidates:
        pivot = candidates[-1]
        if side * prev.close.rounded <= side * pivot.price.rounded < side * bar.close.rounded:
            remembered = Level((pivot.index,), pivot.price)
    if remembered is not None and side * bar.close.rounded < side * remembered.price.rounded:
        return None
    return remembered


def major_line(ctx, side, anchors, index):
    # [D5]
    if len(anchors) < 2:
        return None
    older, newer = anchors
    if side * newer.price.rounded > side * older.price.rounded:
        kind = "low" if side == LONG else "high"
        return Level((older.index, newer.index, kind), line_value(ctx, anchors, index))
    return None


def trend_side(major):
    # [F1]
    # [F2]
    highs, lows = major
    if len(highs) < 2 or len(lows) < 2:
        return None
    high_prev, high = (pivot.price.rounded for pivot in highs)
    low_prev, low = (pivot.price.rounded for pivot in lows)
    if high > high_prev and low > low_prev:
        return LONG
    if high < high_prev and low < low_prev:
        return SHORT
    return None


def stop_quote(bar, side):
    # [S1]
    return bar.bid_low if side == LONG else bar.ask_high


def advance_pullback(side, previous, origins, recent_bars, span):
    # [E3]
    # [S1]
    if not origins:
        return None
    origin = origins[-1]
    if previous is None or previous.origin.index != origin.index:
        # 新擺點的右側確認視窗恰為起點之後已收盤的各根。
        after_origin = recent_bars[-span:]
        close = max((bar.close for bar in after_origin), key=lambda value: side * value.rounded)
        # 止損保留區間內的原始報價極值，取整價用於 S2。
        raw_stop = side * min(side * stop_quote(bar, side) for bar in after_origin)
    else:
        bar = recent_bars[-1]
        close = max(previous.extreme_close, bar.close, key=lambda value: side * value.rounded)
        raw_stop = side * min(side * previous.stop, side * stop_quote(bar, side))
    return Pullback(origin, close, raw_stop)


def update_touches(side, touches, levels, levels_prev, bar, prev):
    for name, level in levels.items():
        # [E3]
        old_level = levels_prev[name]
        if level is None or old_level is None or level.identity != old_level.identity:
            touches.pop(name, None)
            continue
        close_from_trend_side = side * bar.close.rounded
        level_from_trend_side = side * level.price.rounded
        if close_from_trend_side < level_from_trend_side:
            touches.pop(name, None)
            continue
        # [E2]
        if (name not in touches
                and side * prev.close.rounded > side * old_level.price.rounded
                and bar.low.rounded <= level.price.rounded <= bar.high.rounded
                and close_from_trend_side >= level_from_trend_side):
            touches[name] = Touch(bar, level.price, old_level.price, prev.close)


def body_edges(bar):
    # [E5]
    return (max(bar.open_px, bar.close, key=lambda value: value.rounded),
            min(bar.open_px, bar.close, key=lambda value: value.rounded))


def pattern_confirmation(ctx, side, bar, pattern, preceding, touches, ratio):
    # [E5]
    if not any(touch.bar.index <= pattern.index for touch in touches.values()):
        return False, {}
    top, bottom = body_edges(pattern)
    top_prev, bottom_prev = body_edges(preceding)
    body = price(ctx, top.rounded - bottom.rounded)
    upper = price(ctx, pattern.high.rounded - top.rounded)
    lower = price(ctx, bottom.rounded - pattern.low.rounded)
    shadow_min = price(ctx, body.raw * ratio)
    engulf = (
        side * preceding.close.rounded < side * preceding.open_px.rounded
        and side * pattern.close.rounded > side * pattern.open_px.rounded
        and top.rounded >= top_prev.rounded and bottom.rounded <= bottom_prev.rounded
        and (top.rounded > top_prev.rounded or bottom.rounded < bottom_prev.rounded)
    )
    main, opposite = (lower, upper) if side == LONG else (upper, lower)
    hammer = body.rounded > 0 and main.rounded >= shadow_min.rounded and opposite.rounded <= body.rounded
    boundary = swing_extreme(pattern, side)
    confirmed = (engulf or hammer) and side * bar.close.rounded > side * boundary.rounded
    return confirmed, {
        "pattern_body_top": top, "pattern_body_bottom": bottom,
        "pattern_body_top_prev": top_prev, "pattern_body_bottom_prev": bottom_prev,
        "pattern_body": body, "pattern_upper_shadow": upper, "pattern_lower_shadow": lower,
        "pattern_shadow_min": shadow_min,
    }


def short_line_confirmation(ctx, side, bar, prev, anchors, origin):
    # [E6]
    # [E7]
    if len(anchors) < 2 or anchors[0].index < origin.index:
        return False, None, None
    older, newer = anchors
    if side * newer.price.rounded >= side * older.price.rounded:
        return False, None, None
    line_prev = line_value(ctx, anchors, prev.index)
    line = line_value(ctx, anchors, bar.index)
    confirmed = (side * prev.close.rounded <= side * line_prev.rounded
                 and side * bar.close.rounded > side * line.rounded)
    return confirmed, line, line_prev


def rsi_confirmation(side, current, previous, midline):
    # [E8]
    # [E9]
    # [E10]
    return (current is not None and previous is not None
            and side * previous.rounded <= side * midline.rounded < side * current.rounded)


def record_price(snapshot, name, value):
    if value is not None and isfinite(value.raw):
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def record_bar(snapshot, bar, suffix):
    for name, value in (("open_px", bar.open_px), ("high", bar.high), ("low", bar.low), ("close", bar.close)):
        record_price(snapshot, f"{name}{suffix}", value)


def record_frame(snapshot, frame, side_index, suffix):
    record_bar(snapshot, frame.bar, suffix)
    record_price(snapshot, f"rsi{suffix}", frame.rsi_value)
    for kind, swings in (("major", frame.major), ("minor", frame.minor)):
        for extreme, anchors in zip(("high", "low"), swings):
            for age, pivot in zip(("new", "old"), reversed(anchors)):
                name = f"{kind}_{extreme}_{age}{suffix}"
                record_price(snapshot, name, pivot.price)
                snapshot[f"{name}_index"] = pivot.index
    pivot_kinds = ("major_high", "major_low", "minor_high", "minor_low")
    for kind, test in zip(pivot_kinds, frame.pivot_tests):
        for part, value in zip(("center", "left", "right"), test):
            record_price(snapshot, f"{kind}_pivot_{part}{suffix}", value)
    for name, level in frame.levels[side_index].items():
        if level is not None:
            record_price(snapshot, f"{name}{suffix}", level.price)
            snapshot[f"{name}_identity{suffix}"] = list(level.identity)
    pullback = frame.pullbacks[side_index]
    if pullback is not None:
        record_price(snapshot, f"pullback_origin{suffix}", pullback.origin.price)
        record_price(snapshot, f"pullback_extreme_close{suffix}", pullback.extreme_close)
        snapshot[f"pullback_origin_index{suffix}"] = pullback.origin.index


def record_touch(snapshot, name, touch):
    snapshot[f"{name}_touch_index"] = touch.bar.index
    record_price(snapshot, f"{name}_touch_level", touch.level)
    record_price(snapshot, f"{name}_touch_level_prev", touch.level_prev)
    record_price(snapshot, f"{name}_touch_close_prev", touch.close_prev)
    record_price(snapshot, f"{name}_touch_close", touch.bar.close)
    record_price(snapshot, f"{name}_touch_low", touch.bar.low)
    record_price(snapshot, f"{name}_touch_high", touch.bar.high)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if name in INTEGER_PARAMS:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"{name} 必須是整數，收到 {value!r}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 到 {upper} 之間，收到 {value!r}")
        for name, fixed in FIXED_PARAMS.items():
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != fixed:
                raise ValueError(f"{name} 固定為 {fixed}，收到 {value!r}")
            values[name] = fixed
        self.params = values
        self.pivot_width = max(values["major_pivot_span"], values["minor_pivot_span"]) * 2 + 1
        self.lookback = max(values["sma_period"] + 1, self.pivot_width, values["rsi_period"] + 2)
        self.close_time = None
        self.index = -1
        self.recent_bars = []
        self.frame = None
        self.touches = ({}, {})
        self.sma_closes = []
        self.sma_sum = None
        self.rsi_changes = []
        self.rsi_gain = None
        self.rsi_loss = None

    def advance_sma(self, ctx, close):
        # [D6]
        period = self.params["sma_period"]
        outgoing = self.sma_closes.pop(0) if len(self.sma_closes) == period else 0
        self.sma_closes.append(close)
        if len(self.sma_closes) < period:
            return None
        if self.sma_sum is None or not isfinite(self.sma_sum):
            self.sma_sum = float(sma(self.sma_closes, period)[-1]) * period
        else:
            self.sma_sum += close - outgoing
        return price(ctx, self.sma_sum / period) if isfinite(self.sma_sum) else None

    def advance_rsi(self, ctx, close, close_prev):
        # [D7]
        period = self.params["rsi_period"]
        delta = close - close_prev
        if not isfinite(delta):
            self.rsi_changes.clear()
            self.rsi_gain = None
            self.rsi_loss = None
            return None
        if self.rsi_gain is None:
            self.rsi_changes.append(delta)
            if len(self.rsi_changes) < period:
                return None
            changes = np.asarray(self.rsi_changes)
            self.rsi_gain = float(rma(np.maximum(changes, 0), period)[-1])
            self.rsi_loss = float(rma(np.maximum(-changes, 0), period)[-1])
            self.rsi_changes.clear()
        else:
            self.rsi_gain = (self.rsi_gain * (period - 1) + max(delta, 0)) / period
            self.rsi_loss = (self.rsi_loss * (period - 1) + max(-delta, 0)) / period
        total = self.rsi_gain + self.rsi_loss
        return price(ctx, RSI_SCALE * self.rsi_gain / total if total else RSI_SCALE * 0.5)

    def advance_frame(self, ctx, bar, previous):
        major_span = self.params["major_pivot_span"]
        minor_span = self.params["minor_pivot_span"]
        empty_swings = ((), ())
        major_prev = previous.major if previous is not None else empty_swings
        minor_prev = previous.minor if previous is not None else empty_swings
        major, major_tests = confirm_pivots(self.recent_bars, major_span, major_prev)
        minor, minor_tests = confirm_pivots(self.recent_bars, minor_span, minor_prev)
        sma_value = self.advance_sma(ctx, bar.close.raw)
        average = Level(("sma",), sma_value) if sma_value is not None else None
        rsi_value = None
        pullbacks = []
        levels = []
        if previous is not None:
            rsi_value = self.advance_rsi(ctx, bar.close.raw, previous.bar.close.raw)
        for index, side in enumerate(SIDES):
            converted = None
            last_pullback = None
            if previous is not None:
                converted = conversion_level(
                    side, previous.levels[index]["conversion"], major_prev[index], bar, previous.bar,
                )
                last_pullback = previous.pullbacks[index]
            pullbacks.append(advance_pullback(side, last_pullback, major[index], self.recent_bars, major_span))
            # [E1]
            levels.append({
                "conversion": converted,
                "major_line": major_line(ctx, side, major[1 - index], bar.index),
                "sma": average,
            })
        return Frame(bar, major, minor, major_tests + minor_tests, tuple(pullbacks), tuple(levels), rsi_value)

    def entry(self, ctx, current, previous, side_index, touches):
        side = SIDES[side_index]
        bar, prev = current.bar, previous.bar
        pullback = current.pullbacks[side_index]
        preceding = self.recent_bars[-2 - 1]
        pattern_ok, pattern_data = pattern_confirmation(
            ctx, side, bar, prev, preceding, touches, self.params["hammer_shadow_ratio"],
        )
        short_ok, short_line, short_line_prev = short_line_confirmation(
            ctx, side, bar, prev, previous.minor[side_index], pullback.origin,
        )
        midline = price(ctx, self.params["rsi_midline"])
        rsi_ok = rsi_confirmation(side, current.rsi_value, previous.rsi_value, midline)
        # [E4]
        if not (pattern_ok or short_ok or rsi_ok):
            return None
        # [S2]
        reference = price(ctx, bar.ask_close if side == LONG else bar.bid_close)
        stop = price(ctx, pullback.stop)
        if not side * stop.rounded < side * reference.rounded:
            return None
        # [X1]
        risk = abs(reference.raw - stop.raw)
        target = reference.raw + side * risk * self.params["reward_risk"]
        snapshot = {
            "bar_index": bar.index,
            "pattern_confirmed": pattern_ok,
            "short_line_confirmed": short_ok,
            "rsi_confirmed": rsi_ok,
            "rsi_method": "wilder",
            "rsi_seed": "sma_of_first_period_changes",
            "planned_risk": risk,
            "target": target,
        }
        record_frame(snapshot, current, side_index, "")
        record_frame(snapshot, previous, side_index, "_prev")
        if pattern_data:
            record_bar(snapshot, preceding, "_before_pattern")
            for name, value in pattern_data.items():
                record_price(snapshot, name, value)
        record_price(snapshot, "short_line", short_line)
        record_price(snapshot, "short_line_prev", short_line_prev)
        record_price(snapshot, "rsi_midline", midline)
        record_price(snapshot, "entry_reference", reference)
        record_price(snapshot, "stop", stop)
        reference_prev = prev.ask_close if side == LONG else prev.bid_close
        record_price(snapshot, "entry_reference_prev", price(ctx, reference_prev))
        record_price(snapshot, "stop_quote", price(ctx, stop_quote(bar, side)))
        record_price(snapshot, "stop_quote_prev", price(ctx, stop_quote(prev, side)))
        previous_pullback = previous.pullbacks[side_index]
        if previous_pullback is not None:
            record_price(snapshot, "stop_prev", price(ctx, previous_pullback.stop))
        for name, touch in touches.items():
            record_touch(snapshot, name, touch)
        # [E3]
        touches.clear()
        # [P1]
        return Open("long" if side == LONG else "short", stop=stop.raw, target=target,
                    indicators=snapshot, size_factor=1)

    def on_bar(self, ctx):
        # [D1]
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        bars = ctx.bars("H1", self.lookback)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.close_time is None else close_times.searchsorted(self.close_time, side="right")
        if start == len(bars):
            return None
        new_times = close_times[start:]
        bid_o, bid_h, bid_l, bid_c, ask_o, ask_h, ask_l, ask_c = (
            bars[column].to_numpy()[start:] for column in (
                "bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close",
            )
        )
        mid_o = (bid_o + ask_o) / 2
        mid_h = (bid_h + ask_h) / 2
        mid_l = (bid_l + ask_l) / 2
        mid_c = (bid_c + ask_c) / 2
        # [F3]
        flat = ctx.position is None and ctx.order is None
        instruction = None
        for position, close_time in enumerate(new_times):
            self.index += 1
            bar = Bar(self.index, price(ctx, mid_o[position]), price(ctx, mid_h[position]),
                      price(ctx, mid_l[position]), price(ctx, mid_c[position]),
                      float(bid_l[position]), float(ask_h[position]), float(bid_c[position]), float(ask_c[position]))
            self.recent_bars.append(bar)
            if len(self.recent_bars) > self.pivot_width:
                self.recent_bars.pop(0)
            previous = self.frame
            current = self.advance_frame(ctx, bar, previous)
            self.frame = current
            self.close_time = close_time
            # [E3]
            live = position == len(new_times) - 1
            allowed = trend_side(current.major) if live and flat else None
            for side_index, side in enumerate(SIDES):
                touches = self.touches[side_index]
                pullback = current.pullbacks[side_index]
                if (side != allowed or pullback is None or bar.index <= pullback.origin.index
                        or side * pullback.extreme_close.rounded >= side * pullback.origin.price.rounded):
                    touches.clear()
                    continue
                previous_pullback = previous.pullbacks[side_index]
                if previous_pullback is None or previous_pullback.origin.index != pullback.origin.index:
                    touches.clear()
                update_touches(side, touches, current.levels[side_index], previous.levels[side_index], bar, previous.bar)
                if touches:
                    instruction = self.entry(ctx, current, previous, side_index, touches)
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
