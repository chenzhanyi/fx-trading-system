"""ICT Macro 時間窗與流動性清掃。"""

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr


DEFAULTS = {
    "macro_minutes": 10,
    "entry_lead_minutes": 10,
    "min_minutes_to_end": 2,
    "rollover_hour": 17,
    "range_bars": 5,
    "atr_period": 14,
    "range_atr_multiple": 2.0,
    "pivot_span": 2,
    "stop_buffer": 0.1,
}

RANGES = {'macro_minutes': (8, 12), 'entry_lead_minutes': (5, 15), 'min_minutes_to_end': (2, 5), 'rollover_hour': (17, 17), 'range_bars': (3, 8), 'atr_period': (10, 20), 'range_atr_multiple': (1.5, 2.5), 'pivot_span': (1, 4), 'stop_buffer': (0.1, 0.5)}

NEW_YORK = "America/New_York"
MINUTE = np.timedelta64(1, "m")
HOUR = np.timedelta64(1, "h")
MINUTES_PER_HOUR = int(HOUR / MINUTE)
MINUTE_NS = int(MINUTE.astype("timedelta64[ns]").astype(np.int64))
SESSION_LOOKBACK = 1440
POINT_VALUE = 0.0001


@dataclass(slots=True)
class Bar:
    opened_at: Any
    closed_at: Any
    bid_high: float
    bid_high_r: float
    bid_low: float
    bid_close: float
    ask_high: float
    ask_low: float
    ask_low_r: float
    ask_close: float
    mid_high: float
    mid_low: float
    mid_close: float


@dataclass(slots=True)
class Window:
    start: Any
    end: Any
    lead: Any
    entry_deadline: Any
    next_lead: Any
    weekend: bool


@dataclass(slots=True)
class Consolidation:
    cutoff: Any
    width: float
    width_r: float
    average_tr: float
    limit: float
    limit_r: float


@dataclass(slots=True)
class Gap:
    side: int
    first: Bar
    last: Bar
    edge: float
    edge_r: float
    opposite_edge: float
    opposite_edge_r: float
    score: float
    consolidation: Consolidation | None


@dataclass(slots=True)
class Level:
    price: float
    price_r: float
    score: float
    formed_at: Any
    kind: str
    flanks: tuple[Bar, ...] = ()


def new_york_time(timestamp):
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    return timestamp.tz_convert(NEW_YORK)


def count_higher_scores(levels, threshold, include_equal=False):
    """在分數由高至低排列的列表上尋找分界。"""
    start, end = 0, len(levels)
    while start < end:
        middle = (start + end) // 2
        score = levels[middle].score
        if score > threshold or (include_equal and score == threshold):
            start = middle + 1
        else:
            end = middle
    return start


def count_closed_by(bars, cutoff):
    start, end = 0, len(bars)
    while start < end:
        middle = (start + end) // 2
        if bars[middle].closed_at <= cutoff:
            start = middle + 1
        else:
            end = middle
    return start


class Strategy:
    title = "ICT Macro 時間窗與流動性清掃"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        settings = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = settings[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            allowed_types = (int, np.integer) if integer_range else (int, float, np.integer, np.floating)
            if isinstance(value, (bool, np.bool_, np.timedelta64)) or not isinstance(value, allowed_types):
                expected = "整數" if integer_range else "數值"
                raise ValueError(f"{name} 必須是{expected}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 到 {upper} 之間")
            settings[name] = int(value) if integer_range else float(value)

        self.macro = settings["macro_minutes"]
        self.entry_lead = settings["entry_lead_minutes"]
        self.min_to_end = settings["min_minutes_to_end"]
        self.rollover_hour = settings["rollover_hour"]
        self.range_bars = settings["range_bars"]
        self.atr_period = settings["atr_period"]
        self.range_multiple = settings["range_atr_multiple"]
        self.pivot_span = settings["pivot_span"]
        self.pivot_length = 2 * self.pivot_span + 1
        self.stop_offset = settings["stop_buffer"] * POINT_VALUE
        self.recent_limit = 2 * self.macro + self.entry_lead + self.range_bars + self.atr_period + 2
        self.lookback = max(SESSION_LOOKBACK, self.recent_limit)

        self.last_close_ns = None
        self.recent = []
        self.rounded = {}
        self.window = None
        self.window_consolidation = None
        self.window_consolidation_known = False
        self.long_gaps = []
        self.short_gaps = []
        self.trade_day = None
        self.daily_high = None
        self.daily_low = None
        self.daily_high_tested = False
        self.daily_low_tested = False
        self.pivot_bars = []
        self.swing_highs = []
        self.swing_lows = []
        self.trade_end = None

    def rounded_price(self, ctx, price):
        value = self.rounded.get(price)
        if value is None and math.isfinite(price):
            value = ctx.round_price(price)
            self.rounded[price] = value
        return price if value is None else value

    def update_window(self, closed_at):
        if self.window is not None and closed_at < self.window.next_lead:
            return
        # [D1] [D2] 以實際的整點作錨，日期與 UTC 偏移一併保留。
        local = new_york_time(closed_at)
        hour = closed_at - local.minute * MINUTE
        if local.minute >= MINUTES_PER_HOUR - self.macro - self.entry_lead:
            hour += HOUR
        start = hour - self.macro * MINUTE
        end = hour + self.macro * MINUTE
        lead = start - self.entry_lead * MINUTE

        # [F3] 預定週休按 T 在紐約的日期和鐘點判斷。
        local_end = new_york_time(end)
        weekday = local_end.day_name()
        weekend = (weekday == "Saturday"
                   or (weekday == "Friday" and local_end.hour >= self.rollover_hour)
                   or (weekday == "Sunday" and local_end.hour < self.rollover_hour))
        self.window = Window(
            start, end, lead, end - self.min_to_end * MINUTE, lead + HOUR, weekend,  # [F2]
        )
        self.window_consolidation = None
        self.window_consolidation_known = False
        self.long_gaps.clear()  # [D4]
        self.short_gaps.clear()

    def consolidation_at(self, ctx, cutoff):
        # [D3] 箱體和 TR 窗口互不重疊，TR 窗口額外需要首根的前收。
        end = count_closed_by(self.recent, cutoff)
        box_start = end - self.range_bars
        atr_start = box_start - self.atr_period - 1
        if atr_start < 0:
            return None
        box = self.recent[box_start:end]
        atr_bars = self.recent[atr_start:box_start]
        width = float(np.max([bar.mid_high for bar in box]) - np.min([bar.mid_low for bar in box]))
        average_tr = atr(
            [bar.mid_high for bar in atr_bars],
            [bar.mid_low for bar in atr_bars],
            [bar.mid_close for bar in atr_bars],
            self.atr_period,
        )
        limit = average_tr * self.range_multiple
        if not (math.isfinite(width) and math.isfinite(limit)):
            return None
        width_r = self.rounded_price(ctx, width)
        limit_r = self.rounded_price(ctx, limit)
        if width_r <= limit_r:  # [F1]
            return Consolidation(cutoff, width, width_r, average_tr, limit, limit_r)
        return None

    def register_gap(self, ctx, bar):
        if len(self.recent) < 2 + 1:
            return
        first = self.recent[-(2 + 1)]
        # [D4] 只比較相鄰三根已收盤 K 線的首末根，等值不形成缺口。
        first_low_r = self.rounded_price(ctx, first.mid_low)
        last_high_r = self.rounded_price(ctx, bar.mid_high)
        if last_high_r < first_low_r:
            side, gaps = 1, self.long_gaps
            edge, edge_r = first.mid_low, first_low_r
            opposite_edge, opposite_edge_r = bar.mid_high, last_high_r
        else:
            first_high_r = self.rounded_price(ctx, first.mid_high)
            last_low_r = self.rounded_price(ctx, bar.mid_low)
            if not last_low_r > first_high_r:
                return
            side, gaps = -1, self.short_gaps
            edge, edge_r = first.mid_high, first_high_r
            opposite_edge, opposite_edge_r = bar.mid_low, last_low_r

        start = self.window.start
        if first.opened_at < start:
            consolidation = self.consolidation_at(ctx, first.opened_at)  # [D3] [F1]
        else:
            if not self.window_consolidation_known:
                self.window_consolidation = self.consolidation_at(ctx, start)  # [D3] [F1]
                self.window_consolidation_known = True
            consolidation = self.window_consolidation
        score = side * edge_r
        index = count_higher_scores(gaps, score, include_equal=True)
        gaps.insert(index, Gap(side, first, bar, edge, edge_r, opposite_edge, opposite_edge_r,
                               score, consolidation))

    def consume_crossings(self, gaps, previous, current):
        # [D4] 穿越區間是 [前值, 當前值)。已確認候選一律移除。
        start = count_higher_scores(gaps, current, include_equal=True)
        end = count_higher_scores(gaps, previous, include_equal=True)
        if start == end:
            return None
        crossed = gaps[start:end]
        del gaps[start:end]
        return max((gap for gap in crossed if gap.consolidation is not None),  # [E4] [F1]
                   key=lambda gap: gap.last.closed_at, default=None)

    def update_gaps(self, ctx, previous, bar):
        # [D4] 先消耗舊候選，再加入此刻才完成的缺口。
        if not self.window.lead <= bar.closed_at < self.window.end:
            return None
        trigger = None
        if previous is not None:
            previous_r = self.rounded_price(ctx, previous.mid_close)
            current_r = self.rounded_price(ctx, bar.mid_close)
            if current_r > previous_r and self.long_gaps:  # [E2]
                trigger = self.consume_crossings(self.long_gaps, previous_r, current_r)
            elif current_r < previous_r and self.short_gaps:  # [E3]
                trigger = self.consume_crossings(self.short_gaps, -previous_r, -current_r)
        self.register_gap(ctx, bar)
        return trigger

    def update_trade_day(self, opened_at):
        # [D5] 開盤時間歸日，17:00 開盤的 K 線屬於新的交易日。
        local = new_york_time(opened_at)
        day = local.date().toordinal() - (local.hour < self.rollover_hour)
        if day != self.trade_day:
            self.trade_day = day
            self.daily_high = None
            self.daily_low = None
            self.daily_high_tested = False
            self.daily_low_tested = False
            self.pivot_bars.clear()
            self.swing_highs.clear()
            self.swing_lows.clear()

    def test_swings(self, bar):
        # [D5] 仍未測試的擺點按形成順序排列，分數必定嚴格遞減。
        while self.swing_highs and bar.bid_high_r >= self.swing_highs[-1].price_r:
            self.swing_highs.pop()
        while self.swing_lows and bar.ask_low_r <= self.swing_lows[-1].price_r:
            self.swing_lows.pop()

    def advance_liquidity(self, bar):
        # [D5] 此根可測試先前價位，形成的新極值只對之後的信號根有效。
        if math.isfinite(bar.bid_high_r):
            if self.daily_high is None or bar.bid_high_r > self.daily_high.price_r:
                self.daily_high = Level(bar.bid_high, bar.bid_high_r, bar.bid_high_r, bar.opened_at, "daily")
                self.daily_high_tested = False
            elif bar.bid_high_r == self.daily_high.price_r:
                self.daily_high_tested = True
        if math.isfinite(bar.ask_low_r):
            if self.daily_low is None or bar.ask_low_r < self.daily_low.price_r:
                self.daily_low = Level(bar.ask_low, bar.ask_low_r, -bar.ask_low_r, bar.opened_at, "daily")
                self.daily_low_tested = False
            elif bar.ask_low_r == self.daily_low.price_r:
                self.daily_low_tested = True

        # [D5] 此根是最右側確認根，新增的擺點供下一根起使用。
        bars = self.pivot_bars
        bars.append(bar)
        if len(bars) > self.pivot_length:
            del bars[0]
        if len(bars) == self.pivot_length:
            center = bars[self.pivot_span]
            flanks = tuple(bars[:self.pivot_span] + bars[self.pivot_span + 1:])
            if all(center.bid_high_r > other.bid_high_r for other in flanks):
                self.swing_highs.append(Level(center.bid_high, center.bid_high_r, center.bid_high_r,
                                              center.opened_at, "swing", flanks))
            if all(center.ask_low_r < other.ask_low_r for other in flanks):
                self.swing_lows.append(Level(center.ask_low, center.ask_low_r, -center.ask_low_r,
                                             center.opened_at, "swing", flanks))

    def select_target(self, score, swings, extreme, extreme_tested, test_score):
        # [D5] 未測試且嚴格越過信號收盤價的最近價位。
        count = count_higher_scores(swings, score)
        target = swings[count - 1] if count else None
        if (extreme is not None and not extreme_tested
                and extreme.score > score and extreme.score > test_score):
            if (target is None or extreme.score < target.score
                    or (extreme.score == target.score and extreme.formed_at < target.formed_at)):
                target = extreme
        return target

    def entry(self, ctx, previous, bar, gap):
        # [E1] [E4] [F2] [F3] 只在允許進場的窗口交易已確認的反轉。
        window = self.window
        if gap is None or not window.lead <= bar.closed_at <= window.entry_deadline or window.weekend:
            return None

        if gap.side == 1:
            direction = "long"
            quote, quote_previous = bar.ask_close, previous.ask_close
            tested, tested_r, tested_previous = bar.bid_high, bar.bid_high_r, previous.bid_high
            swings, extreme, extreme_tested = self.swing_highs, self.daily_high, self.daily_high_tested
        else:
            direction = "short"
            quote, quote_previous = bar.bid_close, previous.bid_close
            tested, tested_r, tested_previous = bar.ask_low, bar.ask_low_r, previous.ask_low
            swings, extreme, extreme_tested = self.swing_lows, self.daily_low, self.daily_low_tested
        quote_r = self.rounded_price(ctx, quote)
        if not (math.isfinite(quote_r) and math.isfinite(tested_r)):
            return None
        target = self.select_target(gap.side * quote_r, swings, extreme, extreme_tested, gap.side * tested_r)
        if target is None:  # [D5] [E4]
            return None

        # [S1] [S2] 只對選中的缺口取整段結構極值，止損以原始價提交。
        structure = self.recent[count_closed_by(self.recent, gap.first.opened_at):]
        if gap.side == 1:
            extreme_price = float(np.min([item.bid_low for item in structure]))
        else:
            extreme_price = float(np.max([item.ask_high for item in structure]))
        stop = extreme_price - gap.side * self.stop_offset
        if not math.isfinite(stop):
            return None

        consolidation = gap.consolidation
        snapshot = {
            "close_time": bar.closed_at.isoformat(),
            "close_time_prev": previous.closed_at.isoformat(),
            "window_start": window.start.isoformat(),
            "window_end": window.end.isoformat(),
            "entry_lead": window.lead.isoformat(),
            "entry_deadline": window.entry_deadline.isoformat(),
            "gap_first_open": gap.first.opened_at.isoformat(),
            "gap_last_close": gap.last.closed_at.isoformat(),
            "mid_close": bar.mid_close,
            "mid_close_r": self.rounded_price(ctx, bar.mid_close),
            "mid_close_prev": previous.mid_close,
            "mid_close_prev_r": self.rounded_price(ctx, previous.mid_close),
            "gap_edge": gap.edge,
            "gap_edge_r": gap.edge_r,
            "gap_opposite_edge": gap.opposite_edge,
            "gap_opposite_edge_r": gap.opposite_edge_r,
            "range_cutoff": consolidation.cutoff.isoformat(),
            "range_width": consolidation.width,
            "range_width_r": consolidation.width_r,
            "average_tr": consolidation.average_tr,
            "atr_method": "sma",
            "range_limit": consolidation.limit,
            "range_limit_r": consolidation.limit_r,
            "entry_side_close": quote,
            "entry_side_close_r": quote_r,
            "entry_side_close_prev": quote_previous,
            "entry_side_close_prev_r": self.rounded_price(ctx, quote_previous),
            "target_test": tested,
            "target_test_r": tested_r,
            "target_test_prev": tested_previous,
            "target_test_prev_r": self.rounded_price(ctx, tested_previous),
            "target": target.price,
            "target_r": target.price_r,
            "target_formed_at": target.formed_at.isoformat(),
            "target_kind": target.kind,
            "structure_extreme": extreme_price,
            "stop": stop,
        }
        for index, flank in enumerate(target.flanks):  # [D5] 依形成根左、右側順序記錄。
            label = f"target_pivot_flank_{index + 1}"
            if gap.side == 1:
                snapshot[label], snapshot[f"{label}_r"] = flank.bid_high, flank.bid_high_r
            else:
                snapshot[label], snapshot[f"{label}_r"] = flank.ask_low, flank.ask_low_r
        self.trade_end = window.end  # [E4]
        return Open(direction, stop=stop, target=target.price, indicators=snapshot, size_factor=1)  # [X1] [X3] [P1]

    def decide(self, ctx, previous, bar, gap):
        if ctx.position is not None:  # [E4]
            if self.trade_end is not None and bar.closed_at >= self.trade_end:  # [X2] [X3]
                snapshot = {"close_time": bar.closed_at.isoformat(), "window_end": self.trade_end.isoformat()}
                if previous is not None:
                    snapshot["close_time_prev"] = previous.closed_at.isoformat()
                return Close(reason="ICT Macro 時間窗到期", indicators=snapshot, fraction=1)
            return None
        self.trade_end = None
        return self.entry(ctx, previous, bar, gap)

    def on_bar(self, ctx):
        now_ns = ctx.now.value
        if self.last_close_ns is None:
            count = self.lookback
        else:
            if self.last_close_ns >= now_ns:
                return None
            count = min(self.lookback, (now_ns - self.last_close_ns + MINUTE_NS - 1) // MINUTE_NS)
        frame = ctx.bars("M1", count)  # [D2]
        if len(frame) == 0:
            return None
        close_times = frame["close_time"].to_numpy(dtype=object)
        start = 0
        if self.last_close_ns is not None:
            while start < len(close_times) and close_times[start].value <= self.last_close_ns:
                start += 1
        open_times = frame["open_time"].to_numpy(dtype=object)
        columns = ("bid_high", "bid_low", "bid_close", "ask_high", "ask_low", "ask_close")
        arrays = [frame[column].to_numpy()[start:] for column in columns]
        instruction = None
        for closed_at, opened_at, bid_high, bid_low, bid_close, ask_high, ask_low, ask_close in zip(
                close_times[start:], open_times[start:], *arrays):
            bid_high, bid_low, bid_close = float(bid_high), float(bid_low), float(bid_close)
            ask_high, ask_low, ask_close = float(ask_high), float(ask_low), float(ask_close)
            bar = Bar(opened_at, closed_at, bid_high, self.rounded_price(ctx, bid_high), bid_low, bid_close,
                      ask_high, ask_low, self.rounded_price(ctx, ask_low), ask_close,
                      (bid_high + ask_high) / 2, (bid_low + ask_low) / 2, (bid_close + ask_close) / 2)  # [D2]
            previous = self.recent[-1] if self.recent else None
            self.recent.append(bar)
            if len(self.recent) > self.recent_limit:
                del self.recent[0]
            self.update_window(closed_at)
            self.update_trade_day(opened_at)
            self.test_swings(bar)
            gap = self.update_gaps(ctx, previous, bar)
            if closed_at.value == now_ns:
                instruction = self.decide(ctx, previous, bar, gap)
            self.advance_liquidity(bar)
            self.last_close_ns = closed_at.value
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
