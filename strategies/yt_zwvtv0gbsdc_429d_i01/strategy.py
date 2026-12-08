"""FVG 中線回撤確認策略。"""
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "fvg_bars": 3,
    "ce_fraction": 0.5,
    "swing_radius": 2,
    "engulf_bars": 2,
    "trend_swings": 2,
    "stop_buffer": 0.001,
    "reward_risk": 2,
    "size_fraction": 1.0,
}
RANGES = {'swing_radius': (1, 4), 'stop_buffer': (0.001, 0.005), 'reward_risk': (2, 3), 'size_fraction': (0.5, 1.0)}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Extremes:
    closed_at: np.datetime64
    high: Price
    low: Price


@dataclass(frozen=True)
class Swing:
    price: Price
    pivot_at: np.datetime64
    confirmed_at: np.datetime64


@dataclass
class Zone:
    formed_at: np.datetime64
    lower: Price
    upper: Price
    ce: Price
    last_touch: np.datetime64 | None = None


def price(ctx, value):
    raw = float(value)
    return Price(raw, ctx.round_price(raw))


def mid_values(bars, field, start):
    bid = bars[f"bid_{field}"].to_numpy()[start:]
    ask = bars[f"ask_{field}"].to_numpy()[start:]
    return (bid + ask) * 0.5


def collect_extremes(ctx, bars, history):
    # [D6] 歷史根只補入視窗，已見的根沿用原值與取整值。
    if len(bars) == 0:
        return []
    times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
    start = times.searchsorted(history[-1].closed_at, side="right") if history else 0
    if start == len(times):
        return []
    highs = mid_values(bars, "high", start)
    lows = mid_values(bars, "low", start)
    return [
        Extremes(closed_at, price(ctx, high), price(ctx, low))
        for closed_at, high, low in zip(times[start:], highs, lows)
    ]


def append_recent(history, item, limit):
    history.append(item)
    if len(history) > limit:
        del history[0]


def confirm_swings(history, radius, limit, highs, lows):
    # [D4] 只檢查新收盤根為右側末根的窗口，高低位各自確認。
    if len(history) < 2 * radius + 1:
        return
    pivot = history[radius]
    neighbors = history[:radius] + history[radius + 1:]
    confirmed_at = history[-1].closed_at
    if all(pivot.high.rounded > bar.high.rounded for bar in neighbors):
        append_recent(highs, Swing(pivot.high, pivot.closed_at, confirmed_at), limit)
    if all(pivot.low.rounded < bar.low.rounded for bar in neighbors):
        append_recent(lows, Swing(pivot.low, pivot.closed_at, confirmed_at), limit)


def record_price(snapshot, name, value):
    snapshot[name] = value.raw
    snapshot[f"{name}_r"] = value.rounded


class Strategy:
    def __init__(self, **params):
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")
            if name not in RANGES:
                default = DEFAULTS[name]
                if isinstance(default, bool):
                    valid_type = isinstance(value, bool)
                else:
                    valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            allowed_type = int if integer_range else (int, float)
            if isinstance(value, bool) or not isinstance(value, allowed_type):
                raise ValueError(f"{name} 的參數型別不符")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            self.params[name] = value

        self.swing_window = 2 * self.params["swing_radius"] + 1
        self.m5_window = max(self.swing_window, self.params["engulf_bars"])
        self.last_decision = None
        self.h1_extremes = []
        self.m15_extremes = []
        self.m5_extremes = []
        self.h1_highs = []
        self.h1_lows = []
        self.m5_highs = []
        self.m5_lows = []
        self.zones = {}

    def trend_direction(self):
        needed = self.params["trend_swings"]
        if len(self.h1_highs) < needed or len(self.h1_lows) < needed:
            return None
        high_prev, high_now = self.h1_highs
        low_prev, low_now = self.h1_lows
        # [F1]
        if high_now.price.rounded > high_prev.price.rounded and low_now.price.rounded > low_prev.price.rounded:
            return "long"
        # [F2]
        if high_now.price.rounded < high_prev.price.rounded and low_now.price.rounded < low_prev.price.rounded:
            return "short"
        return None

    def register_zone(self, ctx):
        if len(self.m15_extremes) < self.params["fvg_bars"]:
            return
        first, last = self.m15_extremes[0], self.m15_extremes[-1]
        direction = self.trend_direction()
        # [D1] [D7] [F1]
        if direction == "long" and first.high.rounded < last.low.rounded:
            lower, upper = first.high, last.low
        # [D2] [D7] [F2]
        elif direction == "short" and first.low.rounded > last.high.rounded:
            lower, upper = last.high, first.low
        else:
            return
        # [D3] [D7]
        ce = price(ctx, lower.raw + self.params["ce_fraction"] * (upper.raw - lower.raw))
        self.zones[direction] = Zone(last.closed_at, lower, upper, ce)

    def check_signal(self, ctx, bars, signal):
        if not self.zones:
            return None
        opened_at = bars["open_time"].to_numpy(dtype="datetime64[ns]")[-1]
        closes = mid_values(bars, "close", -self.params["engulf_bars"])
        close_now = price(ctx, closes[-1])
        tracked = []
        for direction, zone in tuple(self.zones.items()):
            # [E3] [F4]
            if opened_at < zone.formed_at:
                continue
            tracked.append((direction, zone))
            invalid = (close_now.rounded < zone.lower.rounded if direction == "long"
                       else close_now.rounded > zone.upper.rounded)
            if invalid:
                del self.zones[direction]  # [F3] [F4] [D7]
            elif signal.low.rounded <= zone.ce.rounded <= signal.high.rounded:
                zone.last_touch = signal.closed_at  # [E3]

        if ctx.position is not None or len(closes) < self.params["engulf_bars"]:  # [E5] [D5] [E4]
            return None
        direction = self.trend_direction()  # [F1] [F2]
        zone = self.zones.get(direction)
        if zone is None or zone.last_touch is None or opened_at < zone.formed_at:  # [F3] [E3]
            return None

        prev = self.m5_extremes[-1]
        close_prev = price(ctx, closes[-2])
        is_long = direction == "long"
        swings = self.m5_highs if is_long else self.m5_lows
        swing = swings[-1] if swings and swings[-1].confirmed_at <= opened_at else None
        breakout = False
        if swing is not None:  # [E1] [E2] [E4]
            level = swing.price.rounded
            if is_long:
                breakout = close_prev.rounded <= level < close_now.rounded
            else:
                breakout = close_prev.rounded >= level > close_now.rounded

        engulf = False
        opens_compared = None
        if zone.last_touch in (signal.closed_at, prev.closed_at):  # [E4]
            opens = mid_values(bars, "open", -self.params["engulf_bars"])
            open_prev, open_now = (price(ctx, value) for value in opens)
            opens_compared = open_prev, open_now
            if is_long:  # [D5] [E1]
                engulf = (open_now.rounded <= close_prev.rounded < open_prev.rounded <= close_now.rounded
                          and open_now.rounded < close_now.rounded)
            else:  # [D5] [E2]
                engulf = (open_now.rounded >= close_prev.rounded > open_prev.rounded >= close_now.rounded
                          and open_now.rounded > close_now.rounded)
        if not (breakout or engulf):  # [E1] [E2] [E4]
            return None

        snapshot = {
            "fvg_formed_at": str(zone.formed_at),
            "ce_last_touch": str(zone.last_touch),
            "breakout": breakout,
            "engulf": engulf,
        }
        for name, value in (("high", signal.high), ("high_prev", prev.high),
                            ("low", signal.low), ("low_prev", prev.low),
                            ("close", close_now), ("close_prev", close_prev),
                            ("h1_swing_high", self.h1_highs[-1].price),
                            ("h1_swing_high_prev", self.h1_highs[-2].price),
                            ("h1_swing_low", self.h1_lows[-1].price),
                            ("h1_swing_low_prev", self.h1_lows[-2].price)):
            record_price(snapshot, name, value)
        for tracked_direction, candidate in tracked:
            prefix = "" if tracked_direction == direction else f"{tracked_direction}_"
            record_price(snapshot, f"{prefix}fvg_lower", candidate.lower)
            record_price(snapshot, f"{prefix}fvg_upper", candidate.upper)
            record_price(snapshot, f"{prefix}ce", candidate.ce)
        if swing is not None:
            record_price(snapshot, "m5_break_level", swing.price)
            snapshot["m5_swing_at"] = str(swing.pivot_at)
            snapshot["m5_swing_confirmed_at"] = str(swing.confirmed_at)
        if opens_compared is not None:
            open_prev, open_now = opens_compared
            record_price(snapshot, "open_prev", open_prev)
            record_price(snapshot, "open", open_now)

        # [S1] [S2] [S3] [X1] [X2] 用原始入場側收盤及止損側極值計算。
        buffer = self.params["stop_buffer"]
        multiple = self.params["reward_risk"]
        if is_long:
            stop_extreme = float(bars["bid_low"].to_numpy()[-1])
            reference = float(bars["ask_close"].to_numpy()[-1])
            stop = stop_extreme - buffer
            target = reference + multiple * (reference - stop)
        else:
            stop_extreme = float(bars["ask_high"].to_numpy()[-1])
            reference = float(bars["bid_close"].to_numpy()[-1])
            stop = stop_extreme + buffer
            target = reference - multiple * (stop - reference)
        snapshot["stop_extreme"] = stop_extreme
        snapshot["entry_reference"] = reference
        instruction = Open(direction, stop=stop, target=target, indicators=snapshot,
                           size_factor=self.params["size_fraction"])  # [E5] [P1]
        del self.zones[direction]  # [D7] [E5]
        return instruction

    def on_bar(self, ctx):
        # [D6] 同時收盤時，穩定排序保留 H1、M5、M15 的處理順序。
        now = ctx.now.to_datetime64()
        m5 = ctx.bars("M5", self.m5_window)
        events = []
        for timeframe, bars, history, limit in (
            ("H1", ctx.bars("H1", self.swing_window), self.h1_extremes, self.swing_window),
            ("M5", m5, self.m5_extremes, self.m5_window),
            ("M15", ctx.bars("M15", self.params["fvg_bars"]), self.m15_extremes, self.params["fvg_bars"]),
        ):
            for bar in collect_extremes(ctx, bars, history):
                events.append((timeframe, bar, history, limit))
        events.sort(key=lambda event: event[1].closed_at)

        instruction = None
        for timeframe, bar, history, limit in events:
            closed_at = bar.closed_at
            new_close = (closed_at == now if self.last_decision is None
                         else self.last_decision < closed_at)
            if new_close and timeframe == "M5" and closed_at == now:
                instruction = self.check_signal(ctx, m5, bar)  # [D6] [E5]
            append_recent(history, bar, limit)
            if not new_close:
                continue
            radius = self.params["swing_radius"]
            if timeframe == "H1":
                confirm_swings(history, radius, self.params["trend_swings"], self.h1_highs, self.h1_lows)  # [D4]
            elif timeframe == "M5":
                confirm_swings(history, radius, 1, self.m5_highs, self.m5_lows)  # [D4]
            else:
                self.register_zone(ctx)  # [D7]

        self.last_decision = now
        return instruction  # [S3] [X2] 持倉的初始止損止盈由引擎執行。
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
