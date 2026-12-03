"""EURUSD 多週期 VWAP 與關鍵區順勢回調。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Open


DEFAULTS = {
    "vwap_reset_hour": 17,
    "vwap_m1_lookback": 1560,
    "pivot_span": 2,
    "zone_lookback": 48,
    "m5_per_h1": 12,
    "wick_fraction": 0.5,
    "stop_buffer": 0.1,
    "reward_risk": 2,
    "size_factor": 1,
}

NEW_YORK = "America/New_York"
PRICE_PER_POINT = float("0.0001")  # [S1] 基本信息指定的 EURUSD 點值。


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Swing:
    index: int
    price: Price
    left: Price
    right: Price


@dataclass(frozen=True)
class Zone:
    low: Price
    high: Price
    window_start: np.datetime64
    swing: Swing


@dataclass(frozen=True)
class Layout:
    direction: int
    start: np.datetime64
    zone: Zone
    stop_extreme: Price
    evidence: dict


def column(bars, name):
    return bars[name].to_numpy(dtype=float, na_value=np.nan)


def mid(bars, field):
    # [D1]
    return (column(bars, f"bid_{field}") + column(bars, f"ask_{field}")) / 2


def price(ctx, raw):
    # [D1]
    raw = float(raw)
    if isfinite(raw):
        return Price(raw, ctx.round_price(raw))
    return None


def price_snapshot(**values):
    snapshot = {}
    for name, value in values.items():
        snapshot[name] = value.raw if value is not None else None
        snapshot[f"{name}_r"] = value.rounded if value is not None else None
    return snapshot


def swing_snapshot(prefix, swing):
    return price_snapshot(**{
        prefix: swing.price,
        f"{prefix}_left": swing.left,
        f"{prefix}_right": swing.right,
    })


def swings(ctx, values, first, end, span, is_high):
    # [D3] 同側只需比較最外側的極值。單調的價格取整保持其極值地位。
    if first >= end:
        return []
    windows = sliding_window_view(values[first - span:end + span], 2 * span + 1)
    extreme = np.max if is_high else np.min
    left_values = extreme(windows[:, :span], axis=1)
    right_values = extreme(windows[:, span + 1:], axis=1)
    sign = 1 if is_high else -1
    found = []
    for offset in np.flatnonzero(np.isfinite(windows).all(axis=1)):
        index = first + int(offset)
        center = price(ctx, values[index])
        left = price(ctx, left_values[offset])
        right = price(ctx, right_values[offset])
        if sign * center.rounded > max(sign * left.rounded, sign * right.rounded):
            found.append(Swing(index, center, left, right))
    return found


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]!r}，收到 {value!r}")

        self.params = dict(DEFAULTS)
        self.span = self.params["pivot_span"]
        self.h1_window = self.params["zone_lookback"] + 1
        self.m5_window = 2 * self.params["m5_per_h1"] + 2 * self.span + 1
        self.last_h1_time = None
        self.h1_close = None
        self.h1_vwap = None
        self.h1_vwap_source = None
        self.h1_vwap_volume = None
        self.h1_direction = 0
        self.support = None
        self.resistance = None
        self.layout = None
        self.last_m5_time = None
        self.m5_index = -1
        self.m5_pivots = ()
        self.broken_out = False
        self.breakout_snapshot = {}

    def vwap(self, ctx, h1_time):
        # [D2] 先在紐約的本地日曆上定位嚴格更早的日界，再換回 UTC。
        local_close = h1_time.tz_convert(NEW_YORK).tz_localize(None)
        reset = local_close.replace(
            hour=self.params["vwap_reset_hour"], minute=0, second=0, microsecond=0, nanosecond=0,
        )
        if reset >= local_close:
            reset -= np.timedelta64(1, "D")
        start = reset.tz_localize(NEW_YORK).to_datetime64()
        minutes = ctx.bars("M1", self.params["vwap_m1_lookback"])
        if len(minutes) == 0 or "source" not in minutes or "volume" not in minutes:
            return None, None, None

        opens = minutes["open_time"].to_numpy(dtype="datetime64[ns]")
        closes = minutes["close_time"].to_numpy(dtype="datetime64[ns]")
        first = int(np.searchsorted(opens, start, side="left"))
        end = int(np.searchsorted(closes, h1_time.to_datetime64(), side="right"))
        if first >= end:
            return None, None, None
        sources = minutes["source"].to_numpy(dtype=object, na_value="")
        source = sources[end - 1]
        if not isinstance(source, str) or not source.strip() or source == "mixed":
            return None, None, None
        different = np.flatnonzero(sources[first:end] != source)
        if different.size:
            first += int(different[-1]) + 1

        same_source = minutes[first:end]
        volume = column(same_source, "volume")
        typical = (mid(same_source, "high") + mid(same_source, "low")
                   + mid(same_source, "close")) / (2 + 1)
        if not np.isfinite(typical).all() or not np.isfinite(volume).all() or (volume < 0).any():
            return None, None, None
        total_volume = float(volume.sum())
        if total_volume == 0 or not isfinite(total_volume):
            return None, None, None
        return price(ctx, np.dot(typical, volume) / total_volume), source, total_volume

    def update_zones(self, ctx, bars, times):
        # [D3] 最新 H1 只當候選反應根。上一輪的反應根現在才可確認擺點。
        newly_eligible = 0
        if self.last_h1_time is not None:
            newly_eligible = int(np.searchsorted(times, self.last_h1_time.to_datetime64()))
        first = max(self.span, newly_eligible - self.span)
        end = len(times) - 1 - self.span

        if self.support is not None and self.support.window_start < times[0]:
            self.support = None
        if self.resistance is not None and self.resistance.window_start < times[0]:
            self.resistance = None
        if first >= end:
            return

        highs = swings(ctx, mid(bars, "high"), first, end, self.span, is_high=True)
        lows = swings(ctx, mid(bars, "low"), first, end, self.span, is_high=False)
        if not highs and not lows:
            return
        bodies_open = mid(bars, "open")
        bodies_close = mid(bars, "close")
        if highs:
            self.resistance = self.zone(ctx, times, highs[-1], bodies_open, bodies_close, is_high=True)
        if lows:
            self.support = self.zone(ctx, times, lows[-1], bodies_open, bodies_close, is_high=False)

    def zone(self, ctx, times, swing, bodies_open, bodies_close, is_high):
        # [D3]
        body_open = bodies_open[swing.index]
        body_close = bodies_close[swing.index]
        if not (isfinite(body_open) and isfinite(body_close)):
            return None
        start = times[swing.index - self.span]
        if is_high:
            return Zone(price(ctx, max(body_open, body_close)), swing.price, start, swing)
        return Zone(swing.price, price(ctx, min(body_open, body_close)), start, swing)

    def reaction(self, ctx, bars):
        # [E3]
        # [E4]
        direction = self.h1_direction
        if direction == 0:
            return None
        zone = self.support if direction == 1 else self.resistance
        vwap = self.h1_vwap
        if zone is None or not zone.low.rounded <= vwap.rounded <= zone.high.rounded:
            return None

        bid_low = column(bars, "bid_low")[-1]
        ask_high = column(bars, "ask_high")[-1]
        low = price(ctx, (bid_low + column(bars, "ask_low")[-1]) / 2)
        high = price(ctx, (ask_high + column(bars, "bid_high")[-1]) / 2)
        body_open = price(ctx, mid(bars, "open")[-1])
        body_close = self.h1_close
        if low is None or high is None or body_open is None or high.rounded <= low.rounded:
            return None
        if direction == 1:
            body_edge = min(body_open, body_close, key=lambda value: value.raw)
            wick_low, wick_high = low, body_edge
            stop_extreme = price(ctx, bid_low)
        else:
            body_edge = max(body_open, body_close, key=lambda value: value.raw)
            wick_low, wick_high = body_edge, high
            stop_extreme = price(ctx, ask_high)
        if not wick_low.rounded <= vwap.rounded <= wick_high.rounded:
            return None
        bar_range = high.raw - low.raw
        wick_length = wick_high.raw - wick_low.raw
        wick_fraction = wick_length / bar_range
        if not isfinite(wick_fraction) or wick_fraction < self.params["wick_fraction"]:
            return None

        evidence = price_snapshot(
            reaction_open=body_open, reaction_high=high, reaction_low=low,
            reaction_close=body_close, reaction_vwap=vwap,
            reaction_wick_low=wick_low, reaction_wick_high=wick_high,
            zone_low=zone.low, zone_high=zone.high, reaction_stop_extreme=stop_extreme,
        )
        evidence.update(swing_snapshot("zone_pivot", zone.swing))
        evidence.update(
            reaction_wick_fraction=wick_fraction,
            wick_fraction_min=self.params["wick_fraction"],
            reaction_wick_length=wick_length,
            reaction_range=bar_range,
            reaction_vwap_source=self.h1_vwap_source,
            reaction_vwap_volume=self.h1_vwap_volume,
        )
        start = bars["open_time"].to_numpy(dtype="datetime64[ns]")[-1]
        return Layout(direction, start, zone, stop_extreme, evidence)

    def clear_breakout(self):
        # [E5]
        self.broken_out = False
        self.breakout_snapshot = {}

    def set_layout(self, layout):
        # [E6]
        self.layout = layout
        self.last_m5_time = None
        self.m5_index = -1
        self.m5_pivots = ()
        self.clear_breakout()

    def update_h1(self, ctx):
        # [D1]
        bars = ctx.bars("H1", self.h1_window)
        if len(bars) == 0:
            return
        latest = bars["close_time"].array[-1]
        if latest == self.last_h1_time:
            return
        self.update_zones(ctx, bars, bars["close_time"].to_numpy(dtype="datetime64[ns]"))
        self.last_h1_time = latest
        self.h1_vwap, self.h1_vwap_source, self.h1_vwap_volume = self.vwap(ctx, latest)
        self.h1_close = price(ctx, mid(bars, "close")[-1])

        # [F3]
        self.h1_direction = 0
        if self.h1_close is not None and self.h1_vwap is not None:
            if self.h1_close.rounded > self.h1_vwap.rounded:
                self.h1_direction = 1  # [F1]
            elif self.h1_close.rounded < self.h1_vwap.rounded:
                self.h1_direction = -1  # [F2]

        # [E6]
        new_layout = self.reaction(ctx, bars)
        if new_layout is not None:
            self.set_layout(new_layout)
        elif self.layout is not None:
            direction = self.layout.direction
            far_edge = self.layout.zone.low if direction == 1 else self.layout.zone.high
            if (direction != self.h1_direction
                    or direction * self.h1_close.rounded < direction * far_edge.rounded):
                self.set_layout(None)

    def update_m5_pivots(self, ctx, bars, times):
        # [D4] 首次取全窗口。之後只檢查右側最後一根剛收盤的中心根。
        first_new = 0
        if self.last_m5_time is not None:
            first_new = int(np.searchsorted(times, self.last_m5_time, side="right"))
        if first_new == len(times):
            return False
        self.last_m5_time = times[-1]
        self.m5_index += len(times) - first_new

        opens = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        first_allowed = int(np.searchsorted(opens, self.layout.start))
        first = max(self.span, first_new - self.span, first_allowed)
        end = len(times) - self.span
        if first < end:
            is_high = self.layout.direction == 1
            values = mid(bars, "high" if is_high else "low")
            found = swings(ctx, values, first, end, self.span, is_high)
            if found:
                base_index = self.m5_index - (len(times) - 1)
                new_pivots = tuple((base_index + swing.index, swing) for swing in found[-2:])
                self.m5_pivots = (self.m5_pivots + new_pivots)[-2:]
                # [E5]
                self.clear_breakout()
        return True

    def trigger(self, ctx, bars, latest):
        # [D4]
        if len(self.m5_pivots) < 2 or len(bars) < 2:
            return False, None
        direction = self.layout.direction
        (early_index, early), (late_index, late) = self.m5_pivots
        if direction * late.price.rounded >= direction * early.price.rounded:
            # [E5]
            self.clear_breakout()
            return False, None
        slope = (late.price.raw - early.price.raw) / (late_index - early_index)
        line = price(ctx, late.price.raw + slope * (self.m5_index - late_index))
        line_prev = price(ctx, late.price.raw + slope * (self.m5_index - 1 - late_index))

        # [E5]
        # [E1] 多方須上破趨勢線，再收在後一個擺動高點之上。
        # [E2] 空方須下破趨勢線，再收在後一個擺動低點之下。
        if line is None or line_prev is None:
            self.clear_breakout()
            return False, None
        closes = mid(bars, "close")
        close = price(ctx, closes[-1])
        close_prev = price(ctx, closes[-2])
        if close is None:
            return False, None
        if direction * close.rounded <= direction * line.rounded:
            self.clear_breakout()
            return False, None
        if close_prev is not None and direction * close_prev.rounded <= direction * line_prev.rounded:
            self.broken_out = True
            self.breakout_snapshot = price_snapshot(
                breakout_close=close, breakout_close_prev=close_prev,
                breakout_line=line, breakout_line_prev=line_prev,
            )
            self.breakout_snapshot["breakout_time"] = str(latest)
        if not self.broken_out or direction * close.rounded <= direction * late.price.rounded:
            return False, None

        snapshot = price_snapshot(close=close, close_prev=close_prev, line=line, line_prev=line_prev)
        snapshot.update(swing_snapshot("pivot_early", early))
        snapshot.update(swing_snapshot("pivot_late", late))
        snapshot.update(self.breakout_snapshot)
        snapshot.update(pivot_early_index=early_index, pivot_late_index=late_index, m5_index=self.m5_index)
        return True, snapshot

    def entry(self, ctx, bars, layout, snapshot):
        # [F3]
        direction = layout.direction
        if direction != self.h1_direction:
            return None
        # [F4]
        if ctx.position is not None or ctx.order is not None:
            return None

        # [S1]
        buffer = self.params["stop_buffer"] * PRICE_PER_POINT
        if direction == 1:
            stop = price(ctx, min(layout.zone.low.raw, layout.stop_extreme.raw) - buffer)
            entry_closes = column(bars, "ask_close")
        else:
            stop = price(ctx, max(layout.zone.high.raw, layout.stop_extreme.raw) + buffer)
            entry_closes = column(bars, "bid_close")
        # [F4]
        reference = price(ctx, entry_closes[-1])
        if (reference is None or stop is None
                or direction * reference.rounded <= direction * stop.rounded):
            return None

        # [X1] 隨單提交原值，由引擎按固定止損和止盈出場。
        risk = direction * (reference.raw - stop.raw)
        target = reference.raw + direction * self.params["reward_risk"] * risk
        if not isfinite(target):
            return None
        snapshot.update(layout.evidence)
        snapshot.update(price_snapshot(
            h1_close=self.h1_close, h1_vwap=self.h1_vwap,
            entry_reference=reference, entry_reference_prev=price(ctx, entry_closes[-2]), stop=stop,
        ))
        snapshot.update(
            reaction_open_time=str(layout.start),
            h1_close_time=str(self.last_h1_time),
            vwap_method="same_source_m1_typical_price",
            h1_vwap_source=self.h1_vwap_source,
            h1_vwap_volume=self.h1_vwap_volume,
            initial_risk=risk,
            target=target,
        )
        # [E7]
        return Open(
            direction="long" if direction == 1 else "short",
            stop=stop.raw,
            target=target,
            indicators=snapshot,
            size_factor=self.params["size_factor"],  # [P1]
        )

    def on_bar(self, ctx):
        # [D1]
        if ctx.timeframe != "M5":
            return None
        # [E6]
        self.update_h1(ctx)
        layout = self.layout
        if layout is None:
            return None
        bars = ctx.bars("M5", self.m5_window)
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if not self.update_m5_pivots(ctx, bars, times):
            return None
        triggered, snapshot = self.trigger(ctx, bars, times[-1])
        if not triggered:
            return None

        # [E6] 首次觸發即耗用，包括 F4 不通過的情況。
        instruction = self.entry(ctx, bars, layout, snapshot)
        self.set_layout(None)
        return instruction
