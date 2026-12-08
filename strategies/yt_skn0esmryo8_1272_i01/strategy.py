"""SMC 銀彈嵌套流動性清掃。"""
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {"swing_span": 2, "fvg_bars": 3, "stop_buffer": 0.1}
RANGES = {'swing_span': (1, 4), 'fvg_bars': (3, 3), 'stop_buffer': (0.1, 0.5)}
EURUSD_POINT = 0.0001


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    open_time: np.datetime64
    close_time: np.datetime64
    high: Price
    low: Price
    close: Price


@dataclass(frozen=True)
class Gap:
    direction: str
    first: Bar
    last: Bar
    previous: Bar
    lower: Price
    upper: Price


@dataclass
class Candidate:
    sweep_time: np.datetime64
    extreme: Price
    choch_level: Price
    reverse_gap: Gap
    notes: dict
    crossed_time: np.datetime64 | None = None
    choch_time: np.datetime64 | None = None


def new_bars(ctx, timeframe, count, history):
    # [D1] 首次只判定窗口末根，其餘已可見的根只用於湊足窗口。
    frame = ctx.bars(timeframe, count)
    if len(frame) == 0:
        return []
    closes = frame["close_time"].to_numpy(dtype="datetime64[ns]")
    start = int(closes.searchsorted(history[-1].close_time, side="right")) if history else 0
    if start == len(closes):
        return []
    opens = frame["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
    prices = []
    for field in ("high", "low", "close"):
        bid = frame[f"bid_{field}"].to_numpy()[start:]
        ask = frame[f"ask_{field}"].to_numpy()[start:]
        prices.append((bid + ask) / 2)
    round_price = ctx.round_price
    bars = [
        Bar(open_time, close_time, *(Price(float(value), round_price(value)) for value in values))
        for open_time, close_time, *values in zip(opens, closes[start:], *prices)
    ]
    if not history:
        history.extend(bars[:-1])
        return bars[-1:]
    return bars


def push_bar(history, count, bar):
    if len(history) == count:
        del history[0]
    history.append(bar)


def swings(history, span):
    # [D2] 兩側都完整時，才在最右根的收盤確認中央擺點。
    if len(history) < 2 * span + 1:
        return None, None
    center = len(history) - span - 1
    swing = history[center]
    neighbors = history[center - span:center] + history[center + 1:]
    high = swing if all(swing.high.rounded > bar.high.rounded for bar in neighbors) else None
    low = swing if all(swing.low.rounded < bar.low.rounded for bar in neighbors) else None
    return high, low


def new_gap(history, count):
    # [D3] 相鄰窗口的首尾影線必須留出嚴格間隔。
    if len(history) < count:
        return None
    first, last = history[-count], history[-1]
    if last.low.rounded > first.high.rounded:
        return Gap("long", first, last, history[-2], first.high, last.low)
    if last.high.rounded < first.low.rounded:
        return Gap("short", first, last, history[-2], last.high, first.low)
    return None


def crossed(gap, close):
    if gap.direction == "long":
        return close.rounded < gap.lower.rounded  # [D3]
    return close.rounded > gap.upper.rounded  # [D3]


def keep_gap(gaps, gap):
    # [D3] [E4] 較新的缺口若至少一樣難穿越，較舊的缺口便不會再成為配對首選。
    if gap.direction == "long":
        while gaps and gaps[-1].lower.rounded >= gap.lower.rounded:
            gaps.pop()
    else:
        while gaps and gaps[-1].upper.rounded <= gap.upper.rounded:
            gaps.pop()
    gaps.append(gap)


def price_index(prices, value, sign=1, skip_equal=False):
    """在已依 sign × 取整價排序的價位中找插入點。"""
    start, end = 0, len(prices)
    while start < end:
        mid = (start + end) // 2
        level = sign * prices[mid].rounded
        if level < value or (skip_equal and level == value):
            start = mid + 1
        else:
            end = mid
    return start


def record_price(notes, name, price):
    if price is not None:
        notes[name] = price.raw
        notes[f"{name}_r"] = price.rounded


def record_bar(notes, name, bar, previous=None):
    notes[f"{name}_open_time"] = str(np.datetime_as_string(bar.open_time, timezone="UTC"))
    notes[f"{name}_close_time"] = str(np.datetime_as_string(bar.close_time, timezone="UTC"))
    for field, price in (("high", bar.high), ("low", bar.low), ("close", bar.close)):
        record_price(notes, f"{name}_{field}", price)
    if previous is not None:
        for field, price in (("high", previous.high), ("low", previous.low), ("close", previous.close)):
            record_price(notes, f"{name}_{field}_prev", price)


def record_gap(notes, name, gap):
    record_bar(notes, f"{name}_first", gap.first)
    record_bar(notes, f"{name}_last", gap.last, gap.previous)
    record_price(notes, f"{name}_lower", gap.lower)
    record_price(notes, f"{name}_upper", gap.upper)


class Strategy:
    title = "SMC 銀彈嵌套流動性清掃"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            minimum, maximum = RANGES.get(name, (default, default))
            if isinstance(default, bool):
                expected = "布林值"
                valid_type = isinstance(value, bool)
            elif isinstance(minimum, int) and isinstance(maximum, int):
                expected = "整數"
                valid_type = isinstance(value, int) and not isinstance(value, bool)
            else:
                expected = "數值"
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not valid_type:
                raise ValueError(f"{name} 必須為{expected}")
            if not minimum <= value <= maximum:
                if minimum == maximum:
                    raise ValueError(f"{name} 固定為 {minimum}")
                raise ValueError(f"{name} 必須介於 {minimum} 與 {maximum} 之間（含端點）")

        self.span = int(values["swing_span"])
        self.fvg_bars = int(values["fvg_bars"])
        self.stop_distance = values["stop_buffer"] * EURUSD_POINT
        self.swing_window = 2 * self.span + 1
        self.gap_window = max(self.swing_window, self.fvg_bars)
        self.daily_bars = []
        self.h4_bars = []
        self.m15_bars = []
        self.daily_highs = []
        self.daily_lows = []
        self.h4_last_high = None
        self.h4_last_low = None
        self.h4_active_high = None
        self.h4_active_low = None
        self.h4_long_gap = None
        self.h4_short_gap = None
        self.h4_high_targets = []
        self.h4_low_targets = []
        self.h4_close_time = None
        self.m15_high_since_h4 = None
        self.m15_low_since_h4 = None
        self.m15_active_high = None
        self.m15_active_low = None
        self.m15_long_gaps = []
        self.m15_short_gaps = []
        self.direction = None
        self.bos_time = None
        self.zone = None
        self.zone_notes = None
        self.candidate = None
        self.order_bos_time = None

    def update_daily(self, bar):
        push_bar(self.daily_bars, self.swing_window, bar)
        high, low = swings(self.daily_bars, self.span)
        # [D6] 先淘汰由本根突破的舊擺點，再加入本根才確認的擺點。
        high_cut = price_index(self.daily_highs, bar.close.rounded)
        low_cut = price_index(self.daily_lows, bar.close.rounded, skip_equal=True)
        del self.daily_highs[:high_cut]
        del self.daily_lows[low_cut:]
        if high is not None:
            index = price_index(self.daily_highs, high.high.rounded)
            self.daily_highs.insert(index, high.high)
        if low is not None:
            index = price_index(self.daily_lows, low.low.rounded)
            self.daily_lows.insert(index, low.low)

    def update_h4(self, bar):
        previous = self.h4_bars[-1] if self.h4_bars else None
        push_bar(self.h4_bars, self.gap_window, bar)
        high, low = swings(self.h4_bars, self.span)
        gap = new_gap(self.h4_bars, self.fvg_bars)
        if gap is not None:
            if gap.direction == "long":
                self.h4_long_gap = gap  # [E1] [E2] 保留最新同向缺口，含本根確認的缺口。
            else:
                self.h4_short_gap = gap  # [E1] [E2]

        # [D2] [D4] 結構突破比較本根開盤即有效的價位。
        old_high, old_low = self.h4_active_high, self.h4_active_low
        up = old_high is not None and bar.close.rounded > old_high.high.rounded
        down = old_low is not None and bar.close.rounded < old_low.low.rounded
        if up or down:
            # [E2] [F1] 每次 BOS 都替換舊情境，雙向突破清除方向。
            self.bos_time = bar.close_time
            self.direction = None
            self.zone = None
            self.zone_notes = None
            self.candidate = None
            if up != down:
                self.direction = "long" if up else "short"
                # [D4] 驅動波段從開盤已確認的最近反向擺點起算。
                origin = self.h4_last_low if up else self.h4_last_high
                zone = self.h4_long_gap if up else self.h4_short_gap
                if origin is not None and zone is not None and zone.first.open_time >= origin.open_time:
                    self.zone = zone  # [E1] [E2] 首根位於波段內，末根至遲為 BOS 根。
                    notes = {}
                    record_bar(notes, "bos", bar, previous)
                    record_price(notes, "bos_swing_high", old_high.high if old_high is not None else None)
                    record_price(notes, "bos_swing_low", old_low.low if old_low is not None else None)
                    record_bar(notes, "h4_wave_origin", origin)
                    record_gap(notes, "h4_zone", zone)
                    self.zone_notes = notes

        # [D2] 收盤突破消耗舊擺點，當根新確認的擺點從下一根開始可用。
        self.h4_active_high = high or (None if up else old_high)
        self.h4_active_low = low or (None if down else old_low)
        self.h4_last_high = high or self.h4_last_high
        self.h4_last_low = low or self.h4_last_low

        # [X1] [X2] [X3] 未達到的擺點按時間入列。剩餘高點的價位遞減，低點遞增。
        while self.h4_high_targets and self.h4_high_targets[-1].rounded <= bar.high.rounded:
            self.h4_high_targets.pop()
        while self.h4_low_targets and self.h4_low_targets[-1].rounded >= bar.low.rounded:
            self.h4_low_targets.pop()
        if high is not None:
            self.h4_high_targets.append(high.high)
        if low is not None:
            self.h4_low_targets.append(low.low)
        self.h4_close_time = bar.close_time
        self.m15_high_since_h4 = None
        self.m15_low_since_h4 = None

    def update_m15(self, ctx, bar):
        previous = self.m15_bars[-1] if self.m15_bars else None
        push_bar(self.m15_bars, self.gap_window, bar)
        gap = new_gap(self.m15_bars, self.fvg_bars)
        high, low = swings(self.m15_bars, self.span)

        # [X3] 只用最新 H4 收盤之後的 M15 補足尚未納入 H4 的極值。
        if self.h4_close_time is not None and bar.close_time > self.h4_close_time:
            if self.m15_high_since_h4 is None or bar.high.rounded > self.m15_high_since_h4.rounded:
                self.m15_high_since_h4 = bar.high
            if self.m15_low_since_h4 is None or bar.low.rounded < self.m15_low_since_h4.rounded:
                self.m15_low_since_h4 = bar.low

        # [D3] [E4] 清掃配對的缺口須在開盤已確認，且到本根收盤仍未穿越。
        for gaps in (self.m15_long_gaps, self.m15_short_gaps):
            while gaps and crossed(gaps[-1], bar.close):
                gaps.pop()
        instruction = self.m15_signal(ctx, bar, previous, gap)
        if gap is not None:
            gaps = self.m15_long_gaps if gap.direction == "long" else self.m15_short_gaps
            keep_gap(gaps, gap)

        # [D2] 本根的清掃等判定完成後，才更新下一根可用的擺點。
        old_high, old_low = self.m15_active_high, self.m15_active_low
        if old_high is not None and bar.close.rounded > old_high.high.rounded:
            old_high = None
        if old_low is not None and bar.close.rounded < old_low.low.rounded:
            old_low = None
        self.m15_active_high = high or old_high
        self.m15_active_low = low or old_low
        return instruction

    def obstruction(self, direction, entry, target):
        # [D6] [F3] 找到掛單價朝止盈方向的第一個日線障礙。
        if direction == "long":
            index = price_index(self.daily_highs, entry.rounded)
            level = self.daily_highs[index] if index < len(self.daily_highs) else None
            return level is not None and level.rounded < target.rounded, level
        index = price_index(self.daily_lows, entry.rounded, skip_equal=True)
        level = self.daily_lows[index - 1] if index else None
        return level is not None and level.rounded > target.rounded, level

    def pending_signal(self, ctx, bar, order):
        # [E8] [F1] 原 BOS 被替換或當前方向不符時撤單。
        if self.bos_time != self.order_bos_time or self.direction != order.direction:
            return CancelOrder("H4 BOS 已替換或方向已變更")
        entry = Price(order.price, ctx.round_price(order.price))
        target = Price(order.target, ctx.round_price(order.target))
        blocked, _ = self.obstruction(order.direction, entry, target)  # [F3]
        if blocked:
            return CancelOrder("日線擺點擋住原止盈路徑")
        if bar.close_time > order.signal_time.to_datetime64():
            if order.direction == "long" and bar.high.rounded >= target.rounded:
                return CancelOrder("M15 最高價已達原多單止盈")  # [E8]
            if order.direction == "short" and bar.low.rounded <= target.rounded:
                return CancelOrder("M15 最低價已達原空單止盈")  # [E8]
        return None

    def sweep(self, bar, previous):
        # [D3] [E4] 當根須屬於此 BOS，影線範圍須與 H4 關注區相交。
        zone = self.zone
        if bar.open_time < self.bos_time or bar.low.rounded > zone.upper.rounded or bar.high.rounded < zone.lower.rounded:
            return None
        if self.direction == "long":
            if self.m15_active_low is None or self.m15_active_high is None or not self.m15_short_gaps:
                return None
            swept, choch = self.m15_active_low.low, self.m15_active_high.high
            if not bar.low.rounded < swept.rounded <= bar.close.rounded <= choch.rounded:
                return None
            extreme, pairing = bar.low, self.m15_short_gaps[-1]
        else:
            if self.m15_active_high is None or self.m15_active_low is None or not self.m15_long_gaps:
                return None
            swept, choch = self.m15_active_high.high, self.m15_active_low.low
            if not bar.high.rounded > swept.rounded >= bar.close.rounded >= choch.rounded:
                return None
            extreme, pairing = bar.high, self.m15_long_gaps[-1]
        if pairing.last.close_time > bar.open_time:
            return None
        notes = {}
        record_bar(notes, "sweep", bar, previous)
        record_price(notes, "swept_swing", swept)
        record_price(notes, "choch_level", choch)
        record_gap(notes, "reverse_fvg", pairing)
        return Candidate(bar.close_time, extreme, choch, pairing, notes)

    def advance_candidate(self, bar, previous):
        candidate = self.candidate
        if candidate is None or bar.close_time <= candidate.sweep_time:
            return
        # [E3] [E5] 穿越反向缺口與 CHoCH 必須在不同的後續收盤確認。
        sign = 1 if self.direction == "long" else -1
        breaks_choch = sign * bar.close.rounded > sign * candidate.choch_level.rounded
        if candidate.crossed_time is None:
            if breaks_choch:
                self.candidate = None
            elif crossed(candidate.reverse_gap, bar.close):
                candidate.crossed_time = bar.close_time
                record_bar(candidate.notes, "reverse_cross", bar, previous)
        elif breaks_choch and bar.close_time > candidate.crossed_time:
            candidate.choch_time = bar.close_time
            record_bar(candidate.notes, "choch", bar, previous)

    def m15_signal(self, ctx, bar, previous, gap):
        if ctx.position is not None:
            return None  # [E8] [S1] [X3] 持倉由引擎執行原止損止盈。
        if ctx.order is not None:
            return self.pending_signal(ctx, bar, ctx.order)  # [E8]
        if self.zone is None or self.direction is None:
            return None  # [E2] [F1]

        candidate = self.candidate
        confirmed = candidate is not None and candidate.choch_time is not None
        # [D5] [F2] [F4] 在清掃前，依本根開始時的候選確認狀態判斷區域穿透。
        if not confirmed and bar.open_time >= self.bos_time and crossed(self.zone, bar.close):
            self.zone = None
            self.zone_notes = None
            self.candidate = None
            return None
        if not confirmed:
            replacement = self.sweep(bar, previous)  # [E4]
            if replacement is not None:
                self.candidate = replacement
            self.advance_candidate(bar, previous)  # [E5]
            return None
        if gap is None or gap.direction != self.direction or gap.last.close_time <= candidate.choch_time:
            return None  # [E6]

        # [E8] [F4] 第一個同向 FVG 即結束候選及其確認狀態。
        self.candidate = None
        return self.entry_order(ctx, candidate, gap)

    def entry_order(self, ctx, candidate, gap):
        direction = gap.direction
        is_long = direction == "long"
        sign = 1 if is_long else -1
        entry = gap.upper if is_long else gap.lower  # [E6] [E7] [E8]
        stop_raw = candidate.extreme.raw - sign * self.stop_distance  # [S1]
        stop = Price(stop_raw, ctx.round_price(stop_raw))

        # [X1] [X2] [X3] 以掛單價與 H4 收盤後的 M15 極值，找最近仍未達到的 H4 目標。
        extreme = self.m15_high_since_h4 if is_long else self.m15_low_since_h4
        targets = self.h4_high_targets if is_long else self.h4_low_targets
        threshold = sign * entry.rounded
        if extreme is not None:
            threshold = max(threshold, sign * extreme.rounded)
        index = price_index(targets, -threshold, sign=-sign)
        if index == 0:
            return None
        target = targets[index - 1]
        if not sign * stop.rounded < sign * entry.rounded < sign * target.rounded:
            return None  # [X3]
        blocked, obstruction = self.obstruction(direction, entry, target)
        if blocked:
            return None  # [F3]

        notes = {**self.zone_notes, **candidate.notes}
        record_gap(notes, "entry_fvg", gap)
        record_price(notes, "sweep_extreme", candidate.extreme)
        record_price(notes, "entry", entry)
        record_price(notes, "stop", stop)
        record_price(notes, "target", target)
        record_price(notes, "m15_extreme_since_h4", extreme)
        record_price(notes, "daily_obstruction", obstruction)
        self.order_bos_time = self.bos_time
        # [D1] [E8] [S1] [X3] [P1] 原價送回撤單，沿用引擎的生效時刻和基礎倉位。
        return PlaceOrder(kind="limit", direction=direction, price=entry.raw, stop=stop.raw,
                          target=target.raw, indicators=notes)

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M15":
            return None  # [D1]
        # [D1] 依收盤時刻合併新根，同時收盤時穩定排序保留日線、H4、M15 的處理順序。
        updates = []
        for timeframe, count, history in (("D1", self.swing_window, self.daily_bars),
                                          ("H4", self.gap_window, self.h4_bars),
                                          ("M15", self.gap_window, self.m15_bars)):
            updates.extend((bar.close_time, timeframe, bar) for bar in new_bars(ctx, timeframe, count, history))
        updates.sort(key=lambda event: event[0])
        instruction = None
        for _, timeframe, bar in updates:
            if timeframe == "D1":
                self.update_daily(bar)
            elif timeframe == "H4":
                self.update_h4(bar)
            else:
                instruction = self.update_m15(ctx, bar)
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
