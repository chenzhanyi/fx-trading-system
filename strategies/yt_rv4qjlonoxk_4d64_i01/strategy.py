"""VWAP 偏離後首觸與供需區共振。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, Open
from fx.backtest.symbol_info import point_size
from fx.indicators import atr_series


DEFAULTS = {
    "fx_day_hour": 17,
    "session_bars": 288,
    "untouched_bars": 96,
    "move_run_bars": 6,
    "atr_period": 14,
    "atr_multiple": 3.0,
    "zone_wing_bars": 2,
    "zone_history": 120,
    "stop_buffer": 1,
    "exit_lead_bars": 1,
    "entry_exit_bars": 2,
    "size_fraction": 1.0,
}
RANGES = {
    "untouched_bars": (72, 120),
    "move_run_bars": (4, 12),
    "atr_period": (10, 20),
    "atr_multiple": (2.0, 4.0),
    "zone_wing_bars": (1, 3),
    "zone_history": (72, 168),
    "stop_buffer": (1, 3),
    "exit_lead_bars": (1, 3),
    "entry_exit_bars": (2, 4),
    "size_fraction": (0.5, 1.0),
}

NEW_YORK = "America/New_York"
SIGNAL_TIMEFRAME = "M5"
M5_STEP = np.timedelta64(int(SIGNAL_TIMEFRAME[1:]), "m")
MID_COLUMNS = (
    ("bid_open", "ask_open"),
    ("bid_high", "ask_high"),
    ("bid_low", "ask_low"),
    ("bid_close", "ask_close"),
)

PricePair = tuple[float | None, float | None]


@dataclass(frozen=True)
class M5Reading:
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: PricePair
    high: PricePair
    low: PricePair
    close: PricePair
    vwap: PricePair
    atr: float | None
    distance_line: PricePair


@dataclass(frozen=True)
class Pullback:
    side: int
    run_bars: int
    distance_hit: M5Reading | None


def mid_prices(frame, start):
    # [D1] Keep the raw mid prices for all indicator calculations.
    return tuple(
        (frame[bid].to_numpy(dtype=float, na_value=np.nan)[start:]
         + frame[ask].to_numpy(dtype=float, na_value=np.nan)[start:]) / 2
        for bid, ask in MID_COLUMNS
    )


def quote(value, round_price):
    # [D1]
    if not isfinite(value):
        return None, None
    return float(value), round_price(value)


def price_columns(values, round_price):
    # [D1]
    raw = np.where(np.isfinite(values), values, np.nan)
    rounded = np.fromiter(
        (round_price(value) if isfinite(value) else np.nan for value in raw),
        dtype=float,
        count=len(raw),
    )
    return np.column_stack((raw, rounded))


def utc_text(timestamp):
    return str(np.datetime_as_string(timestamp, timezone="UTC"))


def record_price(snapshot, name, pair, suffix=""):
    if pair[1] is not None:
        snapshot[f"{name}{suffix}"] = pair[0]
        snapshot[f"{name}{suffix}_r"] = pair[1]


def record_m5(snapshot, reading, suffix=""):
    if reading is None:
        return
    snapshot[f"m5_open_time{suffix}"] = utc_text(reading.open_time)
    snapshot[f"m5_close_time{suffix}"] = utc_text(reading.close_time)
    snapshot[f"atr{suffix}"] = reading.atr
    for name, pair in (
        ("open_px", reading.open_px), ("high", reading.high), ("low", reading.low),
        ("close", reading.close), ("vwap", reading.vwap), ("distance_line", reading.distance_line),
    ):
        record_price(snapshot, name, pair, suffix)


def update_zone_table(active, window_start, times, first_new, wing, side, openings, levels, closes):
    # [D5] Apply the new closes once to retained zones. The oldest left wing
    # and the most extreme new close determine which retained zones survive.
    extreme = np.min if side == 1 else np.max
    combine = np.minimum if side == 1 else np.maximum
    incoming = extreme(closes[first_new:], axis=0)
    if active is not None:
        keep = ((active["zone_left_time"] >= window_start)
                & (side * incoming[1] >= side * active["zone_outer"][:, 1]))
        active = {name: column[keep] for name, column in active.items()}
        active["zone_close_extreme"] = combine(active["zone_close_extreme"], incoming)

    # [D5] The caller supplies the new H1 bars and just enough overlap for
    # newly confirmed wings. Suffix extrema cover all closes after each centre.
    span = 2 * wing + 1
    if len(levels) < span:
        return active
    wings = sliding_window_view(levels, span, axis=0)
    centres = slice(wing, -wing)
    outer = levels[centres]
    left = extreme(wings[:, :, :wing], axis=-1)
    right = extreme(wings[:, :, wing + 1:], axis=-1)
    inner = extreme((openings[centres], closes[centres]), axis=0)
    suffix_extrema = combine.accumulate(closes[::-1], axis=0)[::-1]
    close_extreme = suffix_extrema[wing + 1:len(closes) - wing + 1]
    valid = ((side * outer[:, 1] < side * left[:, 1])
             & (side * outer[:, 1] < side * right[:, 1])
             & (side * close_extreme[:, 1] >= side * outer[:, 1])
             & np.isfinite(inner[:, 1]))
    new = {
        "zone_left_time": times[:len(wings)][valid],
        "zone_center_time": times[centres][valid],
        "zone_confirmed_time": times[span - 1:][valid],
        "zone_center_open_px": openings[centres][valid],
        "zone_center_close": closes[centres][valid],
        "zone_inner": inner[valid],
        "zone_outer": outer[valid],
        "zone_left_extreme": left[valid],
        "zone_right_extreme": right[valid],
        "zone_close_extreme": close_extreme[valid],
    }
    return new if active is None else {
        name: np.concatenate((active[name], column)) for name, column in new.items()
    }


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if (isinstance(value, (bool, np.bool_, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數字")
            if name not in RANGES:
                if value != DEFAULTS[name]:
                    raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
                values[name] = DEFAULTS[name]
                continue
            low, high = RANGES[name]
            if not low <= value <= high:
                raise ValueError(f"{name} 必須在 {low}–{high} 內")
            if isinstance(low, int):
                if int(value) != value:
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.params = values
        self.session_start = None
        self.session_end = None
        self.session_end_key = None
        self.vwap_source = None
        self.vwap_weight = 0.0
        self.vwap_weighted_price = 0.0
        self.run_side = 0
        self.run_bars = 0
        self.distance_hit = None
        self.m5_current = None
        self.m5_previous = None
        self.h1_last_close = None
        self.h1_closes = ()
        self.demand_zones = None
        self.supply_zones = None
        self.signal_open_time = None
        self.signal_close_time = None
        self.signal_exit_at = None

    def set_session(self, reference, open_time):
        # [D2] Build both boundaries as New York wall times before localizing,
        # so the closing boundary keeps the same clock hour through DST.
        local_open = (reference + (open_time - reference.to_datetime64())).tz_convert(NEW_YORK)
        wall_open = local_open.tz_localize(None)
        day = np.timedelta64(1, "D")
        wall_start = wall_open.normalize() + np.timedelta64(self.params["fx_day_hour"], "h")
        if wall_open < wall_start:
            wall_start -= day
        self.session_start = wall_start.tz_localize(NEW_YORK)
        self.session_end = (wall_start + day).tz_localize(NEW_YORK)
        self.session_end_key = self.session_end.to_datetime64()
        self.vwap_source = None

    def advance_m5(self, ctx, open_time, close_time, opening, high, low, closing, atr, weight, source):
        if open_time >= self.session_end_key:
            self.set_session(ctx.now, open_time)  # [D2]

        # [D2] Missing or mixed data end the source segment. Time gaps alone
        # leave the VWAP sums intact.
        components = (high, low, closing)
        typical = sum(components) / len(components)
        valid = (isinstance(source, str) and source not in ("", "mixed")
                 and isfinite(weight) and weight >= 0 and isfinite(typical))
        same_segment = valid and self.vwap_source == source
        if not same_segment:
            self.vwap_weight = 0.0
            self.vwap_weighted_price = 0.0
        self.vwap_source = source if valid else None
        if valid:
            self.vwap_weight += weight
            self.vwap_weighted_price += typical * weight
        vwap = self.vwap_weighted_price / self.vwap_weight if self.vwap_weight > 0 else np.nan

        # [D3] Round prices before classifying the range or testing the open.
        round_price = ctx.round_price
        open_pair, high_pair, low_pair, close_pair, vwap_pair = (
            quote(value, round_price) for value in (opening, high, low, closing, vwap)
        )
        open_r, high_r, low_r, close_r, vwap_r = (
            pair[1] for pair in (open_pair, high_pair, low_pair, close_pair, vwap_pair)
        )
        side = 0
        touched = False
        if vwap_r is not None and low_r is not None and high_r is not None:
            if low_r > vwap_r:
                side = 1
            elif high_r < vwap_r:
                side = -1
            else:
                touched = low_r <= vwap_r <= high_r

        previous = self.m5_current
        continues = (same_segment and previous is not None
                     and open_time - previous.open_time == M5_STEP)
        usable_atr = float(atr) if isfinite(atr) else None
        distance_line = (None, None)
        if side and usable_atr is not None and usable_atr > 0:
            distance_line = quote(vwap + side * self.params["atr_multiple"] * usable_atr, round_price)  # [D4]
        reading = M5Reading(open_time, close_time, open_pair, high_pair, low_pair, close_pair,
                            vwap_pair, usable_atr, distance_line)

        pullback = None
        if side:
            if not continues or side != self.run_side:  # [D3]
                self.run_bars = 0
                self.distance_hit = None
            self.run_side = side
            self.run_bars += 1
            # [D4] Keep a witness for the run's inclusive distance test.
            line_r = distance_line[1]
            if (line_r is not None and close_r is not None and side * close_r >= side * line_r
                    and self.distance_hit is None):
                self.distance_hit = reading
        else:
            run_side = self.run_side
            # [D3] The open must be on the side of the preceding run or on the line.
            if (touched and continues and run_side and open_r is not None
                    and run_side * open_r >= run_side * vwap_r):
                # [D4] [E1] [F2] A first touch needs a completed qualifying run.
                if (self.run_bars >= self.params["untouched_bars"]
                        or (self.run_bars >= self.params["move_run_bars"] and self.distance_hit is not None)):
                    pullback = Pullback(run_side, self.run_bars, self.distance_hit)
            self.run_side = 0  # [D3] Every touch or missing comparison ends the run.
            self.run_bars = 0
            self.distance_hit = None

        self.m5_previous = previous
        self.m5_current = reading
        return pullback

    def advance_h1(self, ctx):
        # [D1] [D5] The clock gate includes H1 bars closing at ctx.now.
        frame = ctx.bars("H1", self.params["zone_history"])
        if len(frame) == 0:
            return
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        if self.h1_last_close is not None and times[-1] <= self.h1_last_close:
            return
        first = 0 if self.h1_last_close is None else int(np.searchsorted(times, self.h1_last_close, side="right"))
        wing = self.params["zone_wing_bars"]
        start = max(0, first - 2 * wing)
        openings, highs, lows, closes = (price_columns(values, ctx.round_price)
                                        for values in mid_prices(frame, start))
        # Retain the full-window boundary alongside the small confirmation slice.
        self.demand_zones = update_zone_table(
            self.demand_zones, times[0], times[start:], first - start, wing, 1, openings, lows, closes,
        )
        self.supply_zones = update_zone_table(
            self.supply_zones, times[0], times[start:], first - start, wing, -1, openings, highs, closes,
        )
        self.h1_last_close = times[-1]
        self.h1_closes = tuple(zip(times[-2:][::-1], closes[-2:][::-1]))

    def on_bar(self, ctx):
        params = self.params
        now = ctx.now
        now_key = now.to_datetime64()
        atr_period = params["atr_period"]
        need = params["session_bars"] + atr_period  # [D2] [D4]
        if self.m5_current is not None:
            elapsed = now_key - self.m5_current.close_time
            if elapsed <= np.timedelta64(0, "ns"):
                return None  # [E4] A signal is evaluated once.
            need = min(need, max(1, int(elapsed // M5_STEP)) + atr_period)

        frame = ctx.bars(SIGNAL_TIMEFRAME, need)
        if len(frame) == 0:
            return None
        close_times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        if close_times[-1] != now_key:  # [D1]
            return None
        open_times = frame["open_time"].to_numpy(dtype="datetime64[ns]")
        if self.m5_current is None:
            self.set_session(now, open_times[-1])  # [D2] Rebuild the visible part of this trading day.
            first = int(np.searchsorted(open_times, self.session_start.to_datetime64()))
        else:
            first = int(np.searchsorted(close_times, self.m5_current.close_time, side="right"))
        start = max(0, first - atr_period)
        openings, highs, lows, closes = mid_prices(frame, start)
        weights = frame["volume"].to_numpy(dtype=float, na_value=np.nan)[first:]
        sources = frame["source"].to_numpy()[first:]
        # [D4] SMA of true ranges, each with a preceding close, across session boundaries.
        atrs = atr_series(highs, lows, closes, atr_period, method="sma")
        pullback = None
        for index, (weight, source) in enumerate(zip(weights, sources), start=first):
            offset = index - start
            pullback = self.advance_m5(
                ctx, open_times[index], close_times[index], openings[offset], highs[offset],
                lows[offset], closes[offset], atrs[offset], weight, source,
            )  # [D3] [E4] Consume historical touches without emitting orders.

        # [X1] The signalled session's deadline remains in effect after a gap or day change.
        if ctx.position is not None:  # [F3] [E4]
            if self.signal_exit_at is not None and now >= self.signal_exit_at:
                snapshot = {
                    "signal_open_time": utc_text(self.signal_open_time),
                    "signal_close_time": utc_text(self.signal_close_time),
                    "exit_at": self.signal_exit_at.isoformat(),
                }
                record_m5(snapshot, self.m5_current)
                record_m5(snapshot, self.m5_previous, "_prev")
                return Close("交易日定時全平", indicators=snapshot)
            return None
        if pullback is None:  # [E1] [F2]
            return None
        exit_at = self.session_end - params["exit_lead_bars"] * M5_STEP  # [X1]
        last_entry = exit_at - params["entry_exit_bars"] * M5_STEP  # [F3]
        if not self.session_start < now <= last_entry:  # [F3]
            return None

        self.advance_h1(ctx)
        if pullback.side == 1:  # [F1] [E2]
            zones = self.demand_zones
            direction = "long"
        else:  # [F2] [E3]
            zones = self.supply_zones
            direction = "short"
        if zones is None:
            return None
        current = self.m5_current
        vwap, vwap_r = current.vwap
        side = pullback.side
        # [E2] [E3] The outer edge is below the inner edge on demand and above on supply.
        matches = np.flatnonzero((side * zones["zone_outer"][:, 1] <= side * vwap_r)
                                & (side * vwap_r <= side * zones["zone_inner"][:, 1]))
        if len(matches) == 0:
            return None

        # [S3] Keep the raw stop for the instruction and round it for the side comparison.
        stop, stop_r = quote(
            vwap - side * params["stop_buffer"] * point_size(ctx.symbol), ctx.round_price,
        )
        if side * stop_r >= side * vwap_r:  # [S1] [S2]
            return None

        snapshot = {
            "run_side": direction,
            "run_bars": pullback.run_bars,
            "untouched_bars": params["untouched_bars"],
            "move_run_bars": params["move_run_bars"],
            "atr_method": "sma",
            "atr_period": atr_period,
            "atr_multiple": params["atr_multiple"],
            "session_start": self.session_start.isoformat(),
            "last_entry": last_entry.isoformat(),
            "exit_at": exit_at.isoformat(),
        }
        record_m5(snapshot, current)
        record_m5(snapshot, self.m5_previous, "_prev")
        record_m5(snapshot, pullback.distance_hit, "_distance_hit")
        record_price(snapshot, "stop", (stop, stop_r))
        for suffix, (timestamp, pair) in zip(("", "_prev"), self.h1_closes):
            snapshot[f"h1_close_time{suffix}"] = utc_text(timestamp)
            close_pair = tuple(float(value) if isfinite(value) else None for value in pair)
            record_price(snapshot, "h1_close", close_pair, suffix)
        # Any matching zone gives the same signal. Record the earliest confirmation.
        for name, column in zones.items():
            value = column[matches[0]]
            if column.ndim == 1:
                snapshot[name] = utc_text(value)
            else:
                record_price(snapshot, name, (float(value[0]), float(value[1])))

        self.signal_open_time = current.open_time  # [X1]
        self.signal_close_time = current.close_time
        self.signal_exit_at = exit_at
        # [E4] [S3] [X1] [P1] The engine executes the market instruction and sizes the base position.
        return Open(direction, stop=stop, target=None, size_factor=params["size_fraction"], indicators=snapshot)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
