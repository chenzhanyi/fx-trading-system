"""突破前主擺動點與支阻轉換回踩。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "swing_side": 2,
    "atr_period": 20,
    "stop_atr_mult": 1.0,
    "zone_count": 2,
    "zone_atr_mult": 0.3,
    "hammer_wick_mult": 2.0,
    "hammer_close_fraction": 0.25,
    "target_atr_mult": 0.15,
    "size_factor": 1.0,
}
RANGES = {'swing_side': (1, 3), 'atr_period': (14, 28), 'stop_atr_mult': (0.75, 1.5), 'zone_atr_mult': (0.15, 0.45), 'hammer_wick_mult': (1.5, 3.0), 'hammer_close_fraction': (0.15, 0.35), 'target_atr_mult': (0.05, 0.25), 'size_factor': (0.5, 1.0)}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    date: np.datetime64
    mid_open: Price
    high: Price
    low: Price
    close: Price
    bid_close: Price
    ask_close: Price

    def extreme(self, direction):
        return self.high if direction == 1 else self.low


@dataclass(frozen=True)
class Swing:
    date: np.datetime64
    price: Price


@dataclass(frozen=True)
class Breakout:
    date: np.datetime64
    direction: int
    extreme: Price
    reference: Swing
    anchor: Swing


@dataclass(frozen=True)
class Zone:
    date: np.datetime64
    center: Price
    lower: Price
    upper: Price


def price(ctx, value):
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if math.isfinite(raw) else math.nan)  # [D2]


def record_price(snapshot, key, value):
    snapshot[key] = value.raw
    snapshot[f"{key}_r"] = value.rounded


def record_swing(snapshot, key, swing):
    record_price(snapshot, key, swing.price)
    snapshot[f"{key}_date"] = str(swing.date)


def record_ohlc(snapshot, bar, suffix):
    record_price(snapshot, f"mid_open{suffix}", bar.mid_open)
    record_price(snapshot, f"high{suffix}", bar.high)
    record_price(snapshot, f"low{suffix}", bar.low)
    record_price(snapshot, f"close{suffix}", bar.close)


class SwingHistory:
    def __init__(self, direction):
        self.direction = direction
        self.swings = []
        self.extrema = []

    def append(self, swing):
        self.swings.append(swing)  # [D3] [F3]
        # [D5] [X3] 日期更新且價格更極端或相等的點，涵蓋較早點的所有查詢條件。
        rank = self.direction * swing.price.rounded
        while self.extrema and rank >= self.direction * self.extrema[-1].price.rounded:
            self.extrema.pop()
        self.extrema.append(swing)

    def latest(self):
        return self.swings[-1] if self.swings else None  # [D5]

    def strongest_since(self, date, inclusive):
        # [D5] 索引按日期遞增，從所求日期起的首點即為區間極值。
        left, right = 0, len(self.extrema)
        while left < right:
            middle = (left + right) // 2
            candidate = self.extrema[middle]
            if candidate.date < date or (candidate.date == date and not inclusive):
                left = middle + 1
            else:
                right = middle
        return self.extrema[left] if left < len(self.extrema) else None

    def latest_beyond(self, close, snapshot):
        # [X3] 按價格二分，取仍嚴格越過信號收盤的最後一點。
        left, right = 0, len(self.extrema)
        edge = self.direction * close.rounded
        while left < right:
            middle = (left + right) // 2
            candidate = self.extrema[middle]
            record_swing(snapshot, f"target_candidate_{middle}", candidate)
            if self.direction * candidate.price.rounded > edge:
                left = middle + 1
            else:
                right = middle
        return self.extrema[left - 1] if left else None


class Strategy:
    def __init__(self, **params):
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")
            default = DEFAULTS[name]
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            else:
                valid_type = (
                    isinstance(value, (int, float, np.integer, np.floating))
                    and not isinstance(value, (bool, np.bool_, np.timedelta64))
                )
            if name not in RANGES:
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            if not valid_type:
                raise ValueError(f"{name} 的型別不符")
            lower, upper = RANGES[name]
            if not isinstance(value, bool):
                if isinstance(value, (int, np.integer)):
                    value = int(value)
                elif isinstance(lower, int) and isinstance(upper, int):
                    raise ValueError(f"{name} 必須為整數")
                else:
                    value = float(value)
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            self.params[name] = value

        self.swing_window = 2 * self.params["swing_side"] + 1  # [D3]
        self.atr_window = self.params["atr_period"] + 1  # [D4]
        self.lookback = max(self.swing_window, self.atr_window)  # [D1] [F3]
        self.last_close_time = None
        self.atr_history = None
        self.recent_bars = []
        self.high_swings = SwingHistory(1)
        self.low_swings = SwingHistory(-1)
        self.breakout = None
        self.zones = []

    def on_bar(self, ctx):
        bars = ctx.bars("D1", self.lookback)  # [D1]
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        # [F3] 首次從最早可用根開始，其後只推進尚未處理的收盤。
        first = 0 if self.last_close_time is None else close_times.searchsorted(
            self.last_close_time, side="right"
        )
        if first == len(close_times):
            return None

        dates = bars["open_time"].to_numpy(dtype="datetime64[ns]")[first:]
        bid_close = bars["bid_close"].to_numpy()[first:]
        ask_close = bars["ask_close"].to_numpy()[first:]
        mid_open = (bars["bid_open"].to_numpy()[first:] + bars["ask_open"].to_numpy()[first:]) / 2  # [D2]
        mid_high = (bars["bid_high"].to_numpy()[first:] + bars["ask_high"].to_numpy()[first:]) / 2  # [D2]
        mid_low = (bars["bid_low"].to_numpy()[first:] + bars["ask_low"].to_numpy()[first:]) / 2  # [D2]
        mid_close = (bid_close + ask_close) / 2  # [D2]
        new_hlc = np.array((mid_high, mid_low, mid_close))
        # [D4] 保留已處理的 ATR 窗口尾端，跨批次提供最早新根的前收盤。
        hlc = new_hlc if self.atr_history is None else np.concatenate(
            (self.atr_history, new_hlc), axis=1
        )
        earlier = hlc.shape[1] - len(dates)
        instruction = None
        for index, date in enumerate(dates):
            current = Bar(
                date, price(ctx, mid_open[index]), price(ctx, mid_high[index]),
                price(ctx, mid_low[index]), price(ctx, mid_close[index]),
                price(ctx, bid_close[index]), price(ctx, ask_close[index]),
            )
            end = earlier + index + 1
            atr_input = hlc[:, max(0, end - self.atr_window):end]
            # [F3] 批次內的早期根只推進狀態。 [E7] [X4] 持倉由引擎的原保護價管理。
            may_enter = index == len(dates) - 1 and ctx.position is None
            instruction = self.advance(ctx, current, atr_input, may_enter)

        self.atr_history = hlc[:, -self.params["atr_period"]:].copy()  # [D4]
        self.last_close_time = close_times[-1]  # [F3]
        return instruction

    def confirm_swings(self, snapshot):
        if len(self.recent_bars) < self.swing_window:
            return
        # [D3] 當根是右側最後一根，擺動點仍記在中央根。
        side = self.params["swing_side"]
        center = self.recent_bars[side]
        neighbors = self.recent_bars[:side] + self.recent_bars[side + 1:]
        snapshot["swing_candidate_date"] = str(center.date)
        record_price(snapshot, "swing_candidate_high", center.high)
        record_price(snapshot, "swing_candidate_low", center.low)
        for index, neighbor in enumerate(neighbors):
            record_price(snapshot, f"swing_neighbor_{index}_high", neighbor.high)
            record_price(snapshot, f"swing_neighbor_{index}_low", neighbor.low)
        if all(center.high.rounded > neighbor.high.rounded for neighbor in neighbors):  # [D3]
            self.high_swings.append(Swing(center.date, center.high))
        if all(center.low.rounded < neighbor.low.rounded for neighbor in neighbors):  # [D3]
            self.low_swings.append(Swing(center.date, center.low))

    def filter_trend(self, current, snapshot):
        trend = self.breakout
        if trend is None:
            return
        record_swing(snapshot, "existing_anchor", trend.anchor)
        close, anchor = current.close.rounded, trend.anchor.price.rounded
        long_invalid = trend.direction == 1 and close < anchor  # [F1]
        short_invalid = trend.direction == -1 and close > anchor  # [F2]
        if long_invalid or short_invalid:
            self.breakout = None  # [F3]
            self.zones.clear()  # [F3]

    def find_breakout(self, direction, current, previous, snapshot):
        # [D5] 無趨勢時查最近點，有趨勢時查上次突破以來的極值。
        references, anchors = (self.high_swings, self.low_swings) if direction == 1 else (
            self.low_swings, self.high_swings
        )
        prefix = "up" if direction == 1 else "down"
        trend = self.breakout
        reference = references.latest() if trend is None else references.strongest_since(
            trend.date, inclusive=True
        )
        if reference is None:
            return None
        record_swing(snapshot, f"{prefix}_reference", reference)
        level = direction * reference.price.rounded
        if trend is not None:
            record_price(snapshot, f"{prefix}_last_break_extreme", trend.extreme)
            snapshot[f"{prefix}_last_break_date"] = str(trend.date)
            if level < direction * trend.extreme.rounded:  # [D5]
                return None
        if not direction * previous.close.rounded <= level < direction * current.close.rounded:  # [D5]
            return None
        # [D3] 最新確認點的中央根也早於當前根。 [D5] 排除參考點的日期。
        anchor = anchors.strongest_since(reference.date, inclusive=False)
        if anchor is None:
            return None
        record_swing(snapshot, f"{prefix}_new_anchor", anchor)
        return Breakout(current.date, direction, current.extreme(direction), reference, anchor)

    def advance(self, ctx, current, atr_input, may_enter):
        snapshot = {"signal_date": str(current.date)}
        self.recent_bars.append(current)  # [F3]
        if len(self.recent_bars) > self.swing_window:
            self.recent_bars.pop(0)
        self.confirm_swings(snapshot)  # [D3] [F3]
        self.filter_trend(current, snapshot)  # [F1] [F2] [F3]
        if len(self.recent_bars) == 1:
            return None

        previous = self.recent_bars[-2]  # [D2]
        snapshot["previous_date"] = str(previous.date)
        record_ohlc(snapshot, current, "")
        record_ohlc(snapshot, previous, "_prev")

        trend = self.breakout
        if trend is None:
            # [D5] 兩種收盤穿越要求的收盤移動方向互斥。
            breakout = self.find_breakout(1, current, previous, snapshot) or self.find_breakout(
                -1, current, previous, snapshot
            )
        else:
            breakout = self.find_breakout(trend.direction, current, previous, snapshot)  # [D5]
        if breakout is not None:
            self.breakout = breakout  # [F3]

        trend = self.breakout
        entry = (may_enter and trend is not None and bool(self.zones)
                 and self.retest(ctx, trend.direction, current, previous, snapshot))  # [E5] [F3]
        if not entry and breakout is None:
            return None
        current_atr = atr(*atr_input, n=self.params["atr_period"])  # [D4]
        if not math.isfinite(current_atr):  # [D4] [D6] [S1] [S2] [X3]
            return None

        instruction = None
        if entry:
            record_swing(snapshot, "trend_anchor", trend.anchor)
            record_swing(snapshot, "trend_reference", trend.reference)
            snapshot["trend_break_date"] = str(trend.date)
            snapshot["atr"] = current_atr
            snapshot["atr_method"] = "sma"
            instruction = self.entry_instruction(ctx, trend.direction, current, previous, current_atr, snapshot)
        if breakout is not None:
            self.register_zone(ctx, breakout, current_atr)  # [D6] [F3]
        return instruction

    def retest(self, ctx, direction, current, previous, snapshot):
        # [E4] 實體、影線及全幅由原值計算，各比較側才取整。 [D2]
        opening, close = current.mid_open, current.close
        body = price(ctx, abs(close.raw - opening.raw))
        full = price(ctx, current.high.raw - current.low.raw)
        if direction == 1:
            wick = price(ctx, min(opening.raw, close.raw) - current.low.raw)
            close_gap = price(ctx, current.high.raw - close.raw)
        else:
            wick = price(ctx, current.high.raw - max(opening.raw, close.raw))
            close_gap = price(ctx, close.raw - current.low.raw)
        min_wick = price(ctx, self.params["hammer_wick_mult"] * body.raw)
        max_gap = price(ctx, self.params["hammer_close_fraction"] * full.raw)
        for key, value in (("body", body), ("full_range", full), ("hammer_wick", wick),
                           ("hammer_min_wick", min_wick), ("hammer_close_gap", close_gap),
                           ("hammer_max_close_gap", max_gap)):
            record_price(snapshot, key, value)
        hammer = (body.rounded > 0 and full.rounded > 0
                  and wick.rounded >= min_wick.rounded and close_gap.rounded <= max_gap.rounded)  # [E4]

        start, end = direction * opening.rounded, direction * close.rounded
        prev_start = direction * previous.mid_open.rounded
        prev_end = direction * previous.close.rounded
        engulf = (prev_end < prev_start and end > start and start <= prev_end and end >= prev_start
                  and (start < prev_end or end > prev_start))  # [E4]
        if not (hammer or engulf):  # [E3]
            return False
        snapshot["hammer"] = hammer
        snapshot["engulfing"] = engulf

        for index, zone in enumerate(self.zones):  # [E5]
            prefix = f"zone_{index}"
            record_price(snapshot, f"{prefix}_center", zone.center)
            record_price(snapshot, f"{prefix}_lower", zone.lower)
            record_price(snapshot, f"{prefix}_upper", zone.upper)
            snapshot[f"{prefix}_break_date"] = str(zone.date)
            if intersects(current, zone) or (engulf and intersects(previous, zone)):  # [E6]
                return True
        return False

    def register_zone(self, ctx, breakout, current_atr):
        # [D6] 按本次突破固定上下界，同價中心只留最新區域。
        center = breakout.reference.price
        width = current_atr * self.params["zone_atr_mult"]
        zone = Zone(breakout.date, center, price(ctx, center.raw - width), price(ctx, center.raw + width))
        remaining = [old for old in self.zones if old.center.rounded != center.rounded]
        self.zones = ([zone] + remaining)[:self.params["zone_count"]]

    def entry_instruction(self, ctx, direction, current, previous, current_atr, snapshot):
        if direction == 1:
            targets = self.high_swings  # [X1]
            quote, quote_prev = current.ask_close, previous.ask_close  # [E7]
            stop_raw = current.low.raw - self.params["stop_atr_mult"] * current_atr  # [S1] [S3]
        else:
            targets = self.low_swings  # [X2]
            quote, quote_prev = current.bid_close, previous.bid_close  # [E7]
            stop_raw = current.high.raw + self.params["stop_atr_mult"] * current_atr  # [S2] [S3]

        target_swing = targets.latest_beyond(current.close, snapshot)  # [X3]
        if target_swing is None:
            return None
        target = price(ctx, target_swing.price.raw - direction * self.params["target_atr_mult"] * current_atr)  # [X3]
        stop = price(ctx, stop_raw)
        if not (stop.rounded > 0 and target.rounded > 0
                and direction * stop.rounded < direction * quote.rounded < direction * target.rounded):  # [E7]
            return None

        record_swing(snapshot, "target_swing", target_swing)
        record_price(snapshot, "stop", stop)
        record_price(snapshot, "target", target)
        record_price(snapshot, "entry_quote_close", quote)
        record_price(snapshot, "entry_quote_close_prev", quote_prev)
        # [E1] [E2] [E7] 送出市價指令，由引擎於下一個可成交開盤處理。
        return Open(
            "long" if direction == 1 else "short", stop=stop.raw, target=target.raw,
            indicators=snapshot, size_factor=self.params["size_factor"],  # [D2] [P1]
        )


def intersects(bar, zone):
    return (bar.date > zone.date and bar.low.rounded <= zone.upper.rounded
            and bar.high.rounded >= zone.lower.rounded)  # [E6]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
