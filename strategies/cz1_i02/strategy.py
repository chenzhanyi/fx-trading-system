"""CZ1 趨勢線突破。"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import rma, sma


DEFAULTS = {
    "fast_period": 15,
    "slow_period": 50,
    "trend_bars": 3,
    "structure_window": 50,
    "hourly_reversal": 30,
    "entry_reversal": 10,
    "div_reversal": 7,
    "rsi_period": 14,
    "rr_base": 1.2,
    "rr_win": 1.0,
    "rr_loss": 1.5,
    "streak_trades": 2,
    "wick_multiple": 2,
    "star_body_ratio": 0.5,
    "reversal_bars": 2,
    "retrace_ratio": 0.5,
    "div_confirm_bars": 1,
    "size_aligned": 1.0,
    "size_other": 0.3,
}
RANGES = {"reversal_bars": (2, 3), "div_confirm_bars": (1, 2)}

POINT_PRICE = 0.0001
PRICE_TICK = 0.00001  # [D1]
TICKS_PER_POINT = round(POINT_PRICE / PRICE_TICK)
RSI_SCALE = 100  # [D6]
PATTERN_BARS = 3  # [X3]


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float
    ticks: int


def price(ctx, raw):
    # [D1]
    raw = float(raw)
    if not isfinite(raw):
        return None
    rounded = ctx.round_price(raw)
    return Price(raw, rounded, round(rounded / PRICE_TICK))


def record(snapshot, name, value):
    if value is not None:
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def mid(bars, field, selection=slice(None)):
    # [D1]
    bid = bars[f"bid_{field}"].to_numpy()[selection]
    ask = bars[f"ask_{field}"].to_numpy()[selection]
    return (bid + ask) / 2


def close_times(bars):
    return bars["close_time"].to_numpy(dtype="datetime64[ns]")


def first_new(times, last_time):
    return 0 if last_time is None else int(times.searchsorted(last_time, side="right"))


class WilderRSI:
    # [D6]
    def __init__(self, period):
        self.period = period
        self.alpha = 1 / period
        self.previous = None
        self.gain = None
        self.loss = None
        self.seed_gains = []
        self.seed_losses = []

    def advance(self, close_px):
        if not isfinite(close_px):
            self.previous = None
            self.gain = self.loss = None
            self.seed_gains.clear()
            self.seed_losses.clear()
            return None

        previous = self.previous
        self.previous = close_px
        if previous is None:
            return None

        change = close_px - previous
        gain, loss = max(change, 0), max(-change, 0)
        if self.gain is None:
            self.seed_gains.append(gain)
            self.seed_losses.append(loss)
            if len(self.seed_gains) < self.period:
                return None
            self.gain = float(rma(self.seed_gains, self.period)[-1])
            self.loss = float(rma(self.seed_losses, self.period)[-1])
            self.seed_gains.clear()
            self.seed_losses.clear()
        else:
            self.gain = self.alpha * gain + (1 - self.alpha) * self.gain
            self.loss = self.alpha * loss + (1 - self.alpha) * self.loss

        total = self.gain + self.loss
        return RSI_SCALE * (self.gain / total if total else 0.5)


@dataclass(frozen=True)
class Wick:
    value: Price
    index: int
    time: np.datetime64


@dataclass(frozen=True)
class Swing:
    wick: Wick
    counterwick: Wick
    confirmed_at: np.datetime64


class SwingScan:
    # [D4] [D5]
    def __init__(self, high, low):
        self.high = high
        self.low = low
        self.direction = 0
        self.highs = []
        self.lows = []

    def advance(self, high, low, stamp, threshold):
        candidate_high, candidate_low = self.high, self.low
        higher = high is not None and (
            candidate_high is None or high.value.ticks > candidate_high.value.ticks
        )
        lower = low is not None and (
            candidate_low is None or low.value.ticks < candidate_low.value.ticks
        )
        if self.direction == 1:
            if higher:
                self.high = high
            elif high is not None and low is not None:
                if candidate_high.value.ticks - low.value.ticks >= threshold:
                    self.highs.append(Swing(candidate_high, low, stamp))
                    self.direction, self.low = -1, low
            return
        if self.direction == -1:
            if lower:
                self.low = low
            elif high is not None and low is not None:
                if high.value.ticks - candidate_low.value.ticks >= threshold:
                    self.lows.append(Swing(candidate_low, high, stamp))
                    self.direction, self.high = 1, high
            return

        up = None if high is None or candidate_low is None else high.value.ticks - candidate_low.value.ticks
        down = None if low is None or candidate_high is None else candidate_high.value.ticks - low.value.ticks
        up_ready = up is not None and up >= threshold
        down_ready = down is not None and down >= threshold
        if up_ready and (not down_ready or up > down):
            self.lows.append(Swing(candidate_low, high, stamp))
            self.direction, self.high = 1, high
        elif down_ready and (not up_ready or down > up):
            self.highs.append(Swing(candidate_high, low, stamp))
            self.direction, self.low = -1, low
        else:
            if higher:
                self.high = high
            if lower:
                self.low = low


class SwingWindow:
    # [D4] [D5]
    def __init__(self, width, reversal):
        self.width = width
        self.threshold = reversal * TICKS_PER_POINT
        self.scans = []

    def advance(self, high, low, stamp):
        # 每個起點各自播種。只將新根交給仍在視窗內的起點。
        if len(self.scans) == self.width:
            self.scans.pop(0)
        for scan in self.scans:
            scan.advance(high, low, stamp, self.threshold)
        self.scans.append(SwingScan(high, low))

    def full_scan(self):
        return self.scans[0] if len(self.scans) == self.width else None


def record_swing(snapshot, name, swing):
    record(snapshot, name, swing.wick.value)
    snapshot[f"{name}_time"] = str(swing.wick.time)
    snapshot[f"{name}_confirmed_at"] = str(swing.confirmed_at)
    record(snapshot, f"{name}_confirmation_wick", swing.counterwick.value)
    raw_delta = abs(swing.wick.value.raw - swing.counterwick.value.raw)
    tick_delta = abs(swing.wick.value.ticks - swing.counterwick.value.ticks)
    snapshot[f"{name}_confirmation_distance"] = raw_delta
    snapshot[f"{name}_confirmation_distance_r"] = tick_delta * PRICE_TICK


def entry_cross(ctx, swings, direction, index, close_px, previous_close):
    if len(swings) < 2:
        return None
    earlier, later = swings[-2:]
    first, second = earlier.wick, later.wick
    # [E2] [E3]
    if direction * (second.value.ticks - first.value.ticks) >= 0:
        return None
    # [E1]
    slope = (second.value.raw - first.value.raw) / (second.index - first.index)
    line = price(ctx, second.value.raw + (index - second.index) * slope)
    previous_line = price(ctx, second.value.raw + (index - 1 - second.index) * slope)
    # [E2] [E3]
    if (direction * (previous_close.ticks - previous_line.ticks) > 0
            or direction * (close_px.ticks - line.ticks) <= 0):
        return None
    snapshot = {}
    record(snapshot, "close", close_px)
    record(snapshot, "close_prev", previous_close)
    record(snapshot, "trendline", line)
    record(snapshot, "trendline_prev", previous_line)
    record_swing(snapshot, "entry_swing", later)
    record_swing(snapshot, "entry_swing_prev", earlier)
    snapshot["entry_swing_index"] = second.index
    snapshot["entry_swing_prev_index"] = first.index
    snapshot["signal_index"] = index
    return snapshot


def trend(ctx, closes, params, prefix):
    # [D2] [D3]
    count = params["trend_bars"]
    needed = params["slow_period"] + count - 1
    closes = closes[-needed:]
    if len(closes) < needed or not np.isfinite(closes).all():
        return None, {}

    fast = sma(closes, params["fast_period"])[-count:]
    slow = sma(closes, params["slow_period"])[-count:]
    bullish, bearish = True, True
    snapshot = {}
    for offset, (close_px, fast_px, slow_px) in enumerate(zip(reversed(closes[-count:]), reversed(fast), reversed(slow))):
        bar_close, fast_line, slow_line = (price(ctx, v) for v in (close_px, fast_px, slow_px))
        bullish = bullish and bar_close.ticks > fast_line.ticks > slow_line.ticks
        bearish = bearish and bar_close.ticks < fast_line.ticks < slow_line.ticks
        suffix = "" if offset == 0 else "_prev" if offset == 1 else f"_prev_{offset}"
        for name, value in (("close", bar_close), ("fast", fast_line), ("slow", slow_line)):
            record(snapshot, f"{prefix}_{name}{suffix}", value)
    return (1 if bullish else -1 if bearish else 0), snapshot


def nearest(swings, close_px, side):
    # [F4] [S2]
    nearest_swing = None
    nearest_distance = None
    for swing in swings:
        distance = side * (swing.wick.value.ticks - close_px.ticks)
        if distance > 0 and (nearest_distance is None or distance <= nearest_distance):
            nearest_swing, nearest_distance = swing, distance
    return nearest_swing


class Candle:
    # [X3]
    def __init__(self, ctx, open_px, high, low, close_px):
        self.open_px = price(ctx, open_px)
        self.high = price(ctx, high)
        self.low = price(ctx, low)
        self.close_px = price(ctx, close_px)
        self.direction = 0
        self.top = None
        self.bottom = None
        self.body = None
        self.upper_wick = None
        self.lower_wick = None
        if self.open_px is None or self.close_px is None:
            return
        self.direction = int(self.close_px.ticks > self.open_px.ticks) - int(self.close_px.ticks < self.open_px.ticks)
        self.top = price(ctx, max(open_px, close_px))
        self.bottom = price(ctx, min(open_px, close_px))
        self.body = price(ctx, abs(close_px - open_px))
        if self.high is not None:
            self.upper_wick = price(ctx, high - self.top.raw)
        if self.low is not None:
            self.lower_wick = price(ctx, self.bottom.raw - low)

    def record_values(self, snapshot, suffix):
        for name, value in (
            ("open", self.open_px), ("high", self.high), ("low", self.low),
            ("close", self.close_px), ("body_top", self.top), ("body_bottom", self.bottom),
            ("body", self.body), ("upper_wick", self.upper_wick), ("lower_wick", self.lower_wick),
        ):
            record(snapshot, f"m15_pattern_{name}{suffix}", value)


def reversal_shape(ctx, candles, direction, params):
    # [X2] [X3] [X4]
    last = candles[-1]
    if len(candles) == PATTERN_BARS:
        first, middle, last = candles
        if first.direction == -direction and middle.body is not None and last.direction == direction:
            limit = price(ctx, params["star_body_ratio"] * first.body.raw)
            midpoint = price(ctx, (first.top.raw + first.bottom.raw) / 2)
            if (middle.body.ticks <= limit.ticks
                    and direction * (middle.close_px.ticks - first.close_px.ticks) <= 0
                    and direction * (last.close_px.ticks - midpoint.ticks) >= 0):
                details = {}
                record(details, "m15_star_body_limit", limit)
                record(details, "m15_star_midpoint", midpoint)
                return candles, "早晨之星" if direction == 1 else "黃昏之星", details

    if len(candles) >= 2:
        previous = candles[-2]
        if previous.direction == -direction and last.direction == direction:
            upper = last.top.ticks - previous.top.ticks
            lower = previous.bottom.ticks - last.bottom.ticks
            if upper >= 0 and lower >= 0 and (upper > 0 or lower > 0):
                return candles[-2:], "多頭吞沒" if direction == 1 else "空頭吞沒", {}

    if (last.body is not None and last.body.ticks > 0
            and last.upper_wick is not None and last.lower_wick is not None):
        main, other = (last.lower_wick, last.upper_wick) if direction == 1 else (last.upper_wick, last.lower_wick)
        limit = price(ctx, params["wick_multiple"] * last.body.raw)
        if main.ticks >= limit.ticks and other.ticks <= last.body.ticks:
            details = {}
            record(details, "m15_wick_limit", limit)
            return candles[-1:], "錘子線" if direction == 1 else "流星線", details
    return None


def extreme(first, second, sign):
    if first is None or second is None:
        return None
    # [X4] 取整同價時，以原值的極值計算回抽線。
    return max((first, second), key=lambda value: (sign * value.ticks, sign * value.raw))


class Reversal:
    # [X4]
    def __init__(self, origin, adverse, last_close, snapshot):
        self.origin = origin
        self.adverse = adverse
        self.last_close = last_close
        self.snapshot = snapshot
        self.count = 0
        self.previous_line = None


class Strategy:
    title = "CZ1 趨勢線突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if isinstance(value, (bool, np.bool_)):
                raise ValueError(f"{name} 須為數字")
            if name in RANGES or isinstance(default, int):
                if not isinstance(value, (int, np.integer)):
                    raise ValueError(f"{name} 須為整數")
            elif not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 須為數字")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 超出允許範圍")
            elif value != default:
                raise ValueError(f"{name} 固定為 {default}")
            values[name] = int(value) if name in RANGES or isinstance(default, int) else float(value)

        self.params = values
        width = values["structure_window"]
        self.entry_swings = SwingWindow(width, values["entry_reversal"])
        self.div_swings = SwingWindow(width, values["div_reversal"])
        self.hour_swings = SwingWindow(width, values["hourly_reversal"])
        self.rsi = WilderRSI(values["rsi_period"])
        self.rsi_values = [None] * width
        self.m5_time = None
        self.m5_index = -1
        self.m5_close = None
        self.hour_time = None
        self.hour_index = -1
        self.position_key = None
        self.m15_time = None
        self.reversal = None
        self.div_pair = None
        self.div_count = 0

    def advance_m5(self, ctx, bars, times, start):
        selection = slice(start, None)
        highs, lows, closes = (mid(bars, field, selection) for field in ("high", "low", "close"))
        previous_scan, previous_close = None, None
        for stamp, high_raw, low_raw, close_px in zip(times[selection], highs, lows, closes):
            self.m5_index += 1
            self.m5_time = stamp
            previous_close, self.m5_close = self.m5_close, float(close_px)
            # [D6]
            slot = self.m5_index % self.params["structure_window"]
            self.rsi_values[slot] = self.rsi.advance(self.m5_close)
            high, low = self.wicks(ctx, high_raw, low_raw, self.m5_index, stamp)
            # [E1]
            previous_scan = self.entry_swings.full_scan()
            self.entry_swings.advance(high, low, stamp)
            self.div_swings.advance(high, low, stamp)
        return previous_scan, previous_close

    def wicks(self, ctx, high_raw, low_raw, index, stamp):
        high, low = price(ctx, high_raw), price(ctx, low_raw)
        return (
            Wick(high, index, stamp) if high is not None else None,
            Wick(low, index, stamp) if low is not None else None,
        )

    def hourly_structure(self, ctx, bars):
        width = self.params["structure_window"]
        times = close_times(bars)
        start = max(len(times) - width, first_new(times, self.hour_time))
        selection = slice(start, None)
        for stamp, high, low in zip(times[selection], mid(bars, "high", selection), mid(bars, "low", selection)):
            self.hour_index += 1
            self.hour_time = stamp
            wicks = self.wicks(ctx, high, low, self.hour_index, stamp)
            self.hour_swings.advance(*wicks, stamp)
        return self.hour_swings.full_scan()

    def entry(self, ctx, scan, previous_close):
        if scan is None or previous_close is None:
            return None
        previous, current = price(ctx, previous_close), price(ctx, self.m5_close)
        if previous is None or current is None:
            return None
        long_signal = entry_cross(ctx, scan.highs, 1, self.m5_index, current, previous)
        short_signal = entry_cross(ctx, scan.lows, -1, self.m5_index, current, previous)
        if long_signal is None and short_signal is None:
            return None

        p = self.params
        trend_need = p["slow_period"] + p["trend_bars"] - 1
        hourly = ctx.bars("H1", max(trend_need, p["structure_window"]))
        if len(hourly) < trend_need:
            return None
        small, h1_snapshot = trend(ctx, mid(hourly, "close"), p, "h1")
        # [E4] [F1] [F2] H1 只允許一個方向，兩組同過因而無法成立。
        if small not in (1, -1):
            return None
        crossing = long_signal if small == 1 else short_signal
        if crossing is None:
            return None
        four_hour = ctx.bars("H4", trend_need)
        if len(four_hour) < trend_need:
            return None
        large, h4_snapshot = trend(ctx, mid(four_hour, "close"), p, "h4")
        if large is None:
            return None

        structure = self.hourly_structure(ctx, hourly)
        if structure is None:
            return None
        # [S2] [F4]
        high = nearest(structure.highs, current, 1)
        low = nearest(structure.lows, current, -1)
        if high is None or low is None:
            return None
        stop, reference = (low, high) if small == 1 else (high, low)
        stop_price, reference_price = stop.wick.value, reference.wick.value
        risk = abs(current.ticks - stop_price.ticks)
        reward = abs(current.ticks - reference_price.ticks)
        if risk <= 0 or reward <= 0:  # [F3]
            return None
        # [F4]
        recent = tuple(t.pnl_usd for t in ctx.closed_trades[-p["streak_trades"]:])
        threshold = p["rr_base"]
        if len(recent) == p["streak_trades"]:
            if all(net > 0 for net in recent):
                threshold = p["rr_win"]
            elif all(net < 0 for net in recent):
                threshold = p["rr_loss"]
        ratio = reward / risk
        if ratio < threshold:  # [F3]
            return None

        snapshot = {**crossing, **h1_snapshot, **h4_snapshot}
        record_swing(snapshot, "stop", stop)
        record_swing(snapshot, "target_reference", reference)
        snapshot.update(
            stop_distance=abs(current.raw - stop_price.raw), stop_distance_r=risk * PRICE_TICK,
            target_distance=abs(current.raw - reference_price.raw), target_distance_r=reward * PRICE_TICK,
            rr=ratio, rr_threshold=threshold, h1_direction=small, h4_direction=large,
            entry_reversal_distance=self.entry_swings.threshold * PRICE_TICK,
            hourly_reversal_distance=self.hour_swings.threshold * PRICE_TICK,
        )
        for offset, net in enumerate(reversed(recent)):
            snapshot[f"closed_net_{offset}"] = float(net)

        # [P1] [P2] [P3]
        factor = p["size_aligned"] if large == small else p["size_other"]
        # [E5] [S1] [S2] [X1]
        return Open("long" if small == 1 else "short", stop=stop_price.raw,
                    target=None, indicators=snapshot, size_factor=factor)

    def reversal_exit(self, ctx, position, direction):
        # [X2] [X4]
        bars = ctx.bars("M15", PATTERN_BARS)
        if not len(bars):
            return None
        times = close_times(bars)
        opened_at = position.entry_time.to_datetime64()
        start = first_new(times, opened_at if self.m15_time is None else self.m15_time)
        if start == len(times):
            return None
        values = [mid(bars, field) for field in ("open", "high", "low", "close")]
        candles = [Candle(ctx, *row) for row in zip(*values)]
        for index in range(start, len(times)):
            self.m15_time = times[index]
            result = self.advance_reversal(ctx, candles[:index + 1], direction)
            if result is not None:
                return result
        return None

    def advance_reversal(self, ctx, candles, direction):
        # [X4]
        last = candles[-1]
        adverse = last.low if direction == 1 else last.high
        candidate = self.reversal
        count = self.params["reversal_bars"]
        if candidate is not None and candidate.count == count:
            previous_adverse = candidate.adverse
            previous_close = candidate.last_close
            previous_line = candidate.previous_line
            candidate.last_close = last.close_px
            candidate.previous_line = None
            if adverse is None:
                return None
            candidate.adverse = extreme(previous_adverse, adverse, -direction)
            line_raw = candidate.adverse.raw + self.params["retrace_ratio"] * (
                candidate.origin.raw - candidate.adverse.raw
            )
            line = price(ctx, line_raw)
            candidate.previous_line = line
            if last.close_px is None or direction * (last.close_px.ticks - line.ticks) < 0:
                return None
            snapshot = dict(candidate.snapshot)
            for name, value in (
                ("m15_close", last.close_px), ("m15_close_prev", previous_close),
                ("m15_adverse_wick", adverse), ("m15_adverse_extreme", candidate.adverse),
                ("m15_adverse_extreme_prev", previous_adverse), ("m15_retrace", line),
                ("m15_retrace_prev", previous_line), ("m15_origin", candidate.origin),
            ):
                record(snapshot, name, value)
            snapshot["m15_retrace_time"] = str(self.m15_time)
            return Close("M15 反轉確認後回抽", indicators=snapshot)

        if candidate is not None:
            previous_close = candidate.last_close
            if (last.close_px is not None and previous_close is not None
                    and direction * (last.close_px.ticks - previous_close.ticks) < 0):
                candidate.count += 1
                candidate.last_close = last.close_px
                candidate.adverse = extreme(candidate.adverse, adverse, -direction)
                record(candidate.snapshot, f"m15_confirmation_close_{candidate.count}", last.close_px)
                record(candidate.snapshot, f"m15_confirmation_close_{candidate.count}_prev", previous_close)
                record(candidate.snapshot, f"m15_confirmation_wick_{candidate.count}", adverse)
                if candidate.count == count:
                    distance = None
                    if candidate.adverse is not None and candidate.origin is not None:
                        distance = price(ctx, abs(candidate.origin.raw - candidate.adverse.raw))
                    if distance is None or distance.ticks <= 0:
                        self.reversal = None
                    else:
                        record(candidate.snapshot, "m15_confirmed_extreme", candidate.adverse)
                        record(candidate.snapshot, "m15_origin_distance", distance)
                        candidate.snapshot["m15_confirmed_at"] = str(self.m15_time)
                return None
            self.reversal = None

        shape = reversal_shape(ctx, candles, -direction, self.params)
        if shape is not None:
            pattern_candles, name, snapshot = shape
            snapshot["m15_pattern"] = name
            snapshot["m15_pattern_time"] = str(self.m15_time)
            for offset, candle in enumerate(reversed(pattern_candles)):
                suffix = "" if offset == 0 else "_prev" if offset == 1 else f"_prev_{offset}"
                candle.record_values(snapshot, suffix)
            wicks = [candle.high if direction == 1 else candle.low for candle in pattern_candles]
            origin = None
            if all(wick is not None for wick in wicks):
                origin = max(wicks, key=lambda wick: (direction * wick.ticks, direction * wick.raw))
            self.reversal = Reversal(origin, adverse, last.close_px, snapshot)
        return None

    def divergence_exit(self, ctx, position, direction):
        # [X5] [X6]
        scan = self.div_swings.full_scan()
        pair = None
        if scan is not None:
            swings = scan.highs if direction == 1 else scan.lows
            if len(swings) >= 2:
                earlier, later = swings[-2:]
                first, second = earlier.wick, later.wick
                width = self.params["structure_window"]
                earlier_rsi = self.rsi_values[first.index % width]
                later_rsi = self.rsi_values[second.index % width]
                if (earlier_rsi is not None and later_rsi is not None
                        and direction * (second.value.ticks - first.value.ticks) > 0):
                    first_rsi, second_rsi = price(ctx, earlier_rsi), price(ctx, later_rsi)
                    if direction * (second_rsi.ticks - first_rsi.ticks) < 0:
                        pair = (first.time, second.time)
        if pair is not None and pair == self.div_pair:
            self.div_count += 1
            if self.div_count >= self.params["div_confirm_bars"]:
                snapshot = {
                    "rsi_seed": "sma_of_first_consecutive_changes",
                    "rsi_smoothing": "wilder",
                    "div_confirm_count": self.div_count,
                    "div_reversal_distance": self.div_swings.threshold * PRICE_TICK,
                    "div_position_entry_time": str(position.entry_time),
                    "div_signal_time": str(self.m5_time),
                }
                record_swing(snapshot, "div_swing", later)
                record_swing(snapshot, "div_swing_prev", earlier)
                record(snapshot, "rsi", second_rsi)
                record(snapshot, "rsi_prev", first_rsi)
                return Close("M5 RSI 背離確認", indicators=snapshot)
            return None

        self.div_pair, self.div_count = None, 0
        if (pair is not None and later.confirmed_at == self.m5_time
                and later.confirmed_at > position.entry_time.to_datetime64()):
            self.div_pair = pair
        return None

    def on_bar(self, ctx):
        # [D1]
        if ctx.timeframe != "M5" or ctx.symbol != "EURUSD":
            return None
        bars = ctx.bars("M5", self.params["structure_window"] + self.params["rsi_period"])
        if not len(bars):
            return None
        times = close_times(bars)
        start = first_new(times, self.m5_time)
        if start == len(times) or times[-1] != ctx.now.to_datetime64():
            return None
        previous_structure, previous_close = self.advance_m5(ctx, bars, times, start)

        # [X7]
        position = ctx.position
        key = None if position is None else (position.entry_time, position.direction)
        if key != self.position_key:
            self.position_key = key
            self.m15_time = None
            self.reversal = None
            self.div_pair = None
            self.div_count = 0
        if position is not None:
            direction = 1 if position.direction == "long" else -1
            reversal = self.reversal_exit(ctx, position, direction)
            divergence = self.divergence_exit(ctx, position, direction)
            return reversal if reversal is not None else divergence
        if ctx.order is not None:  # [E4]
            return None
        return self.entry(ctx, previous_structure, previous_close)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
