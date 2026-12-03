"""月線影線區、週線頸線與 H4 轉向。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "swing_span": 2,
    "h4_history": 90,
    "month_history": 24,
    "wick_min": 3,
    "week_history": 78,
    "daily_history": 90,
    "stop_buffer": 0.1,
    "size_factor": 1,
}

INTEGER_RANGES = {
    "swing_span": "1 3",
    "h4_history": "45 180",
    "month_history": "12 48",
    "wick_min": "1 6",
    "week_history": "52 156",
    "daily_history": "45 180",
}

DAYS_PER_WEEK = int("7")
MAX_DAYS_PER_MONTH = int("31")
EURUSD_POINT = float("0.0001")
PATTERN_POINTS = 2 + 2
ENTRY_POINTS = PATTERN_POINTS + 1
PRICE_FIELDS = ("open_px", "high", "low", "close")
OHLC_FIELDS = range(len(PRICE_FIELDS))
OPEN_PX, HIGH, LOW, CLOSE_PX = OHLC_FIELDS
BID_FIELDS = ("bid_open", "bid_high", "bid_low", "bid_close")
ASK_FIELDS = ("ask_open", "ask_high", "ask_low", "ask_close")


@dataclass(frozen=True)
class Bar:
    start: np.datetime64
    time: np.datetime64
    raw: np.ndarray
    rounded: np.ndarray


@dataclass(frozen=True)
class Group:
    key: np.datetime64
    start: np.datetime64
    time: np.datetime64
    raw: np.ndarray


@dataclass(frozen=True)
class Pivot:
    index: int
    side: int
    bar: Bar

    @property
    def field(self):
        return HIGH if self.side == 1 else LOW

    @property
    def raw(self):
        return self.bar.raw[self.field]

    @property
    def rounded(self):
        return self.bar.rounded[self.field]


@dataclass(frozen=True)
class Zone:
    source: Bar
    low: float
    high: float
    low_r: float
    high_r: float
    wick_count: int


@dataclass(frozen=True)
class WeekPattern:
    pivots: tuple
    breakout: int
    support: int
    resistance: int


@dataclass(frozen=True)
class DayPattern:
    pivots: tuple
    breakout: int
    lines: np.ndarray
    lines_r: np.ndarray


def ordered_rows(ctx, timeframe, count):
    # [D1] ctx.bars 提供已收盤資料，按收盤時刻排序。
    frame = ctx.bars(timeframe, count)
    times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
    rows = np.argsort(times, kind="stable")
    return frame, rows, times[rows]


def mid_prices(frame, rows):
    # [D1] 每個 OHLC 欄位分別取兩側平均。
    bid = np.column_stack([frame[name].to_numpy(dtype=float, na_value=np.nan)[rows] for name in BID_FIELDS])
    ask = np.column_stack([frame[name].to_numpy(dtype=float, na_value=np.nan)[rows] for name in ASK_FIELDS])
    return (bid + ask) / 2


def round_prices(ctx, values):
    # [D1] 缺值保留為 NaN，所有有效比較價均經過平台取整。
    return np.array([ctx.round_price(float(value)) if isfinite(value) else np.nan for value in values])


def trade_groups(frame, rows):
    # [D2] 先換成紐約當地民用日期，再做週末歸日及曆週、曆月分組。
    local = frame["close_time"].take(rows).dt.tz_convert("America/New_York")
    dates = local.dt.tz_localize(None).to_numpy(dtype="datetime64[D]")
    weekdays = local.dt.dayofweek.to_numpy()
    shift = np.where(weekdays == DAYS_PER_WEEK - 2, -1, weekdays == DAYS_PER_WEEK - 1)
    trading_dates = dates + shift.astype("timedelta64[D]")
    days_from_monday = (weekdays + shift) % DAYS_PER_WEEK
    weeks = trading_dates - days_from_monday.astype("timedelta64[D]")
    return trading_dates.astype("datetime64[M]"), weeks


def advance_group(ctx, group, key, time, prices):
    # [D2] 直到後組的第一根 D1 收盤才交出前組。空組不會生成。
    if group is None:
        return Group(key, time, time, prices), None
    if key != group.key:
        finished = Bar(group.start, group.time, group.raw, round_prices(ctx, group.raw))
        return Group(key, time, time, prices), finished
    combined = np.array([
        group.raw[OPEN_PX],
        np.maximum(group.raw[HIGH], prices[HIGH]),
        np.minimum(group.raw[LOW], prices[LOW]),
        prices[CLOSE_PX],
    ])
    return Group(key, group.start, time, combined), None


class SwingWindow:
    def __init__(self, limit, span):
        self.limit = limit
        self.span = span
        self.bars = []
        self.runs = []
        self.first_index = 0
        self.bad_extremes = 0

    def add_bar(self, bar):
        # [D3] 每次只確認右側剛滿 span 根的中心。
        self.bars.append(bar)
        self.bad_extremes += int(not np.isfinite(bar.rounded[HIGH:LOW + 1]).all())
        if len(self.bars) > self.limit:
            expired = self.bars.pop(0)
            self.bad_extremes -= int(not np.isfinite(expired.rounded[HIGH:LOW + 1]).all())
            self.first_index += 1

        if len(self.bars) >= self.span * 2 + 1:
            window = self.bars[-(self.span * 2 + 1):]
            center = window[self.span]
            neighbors = window[:self.span] + window[self.span + 1:]
            high = all(center.rounded[HIGH] > neighbor.rounded[HIGH] for neighbor in neighbors)
            low = all(center.rounded[LOW] < neighbor.rounded[LOW] for neighbor in neighbors)
            if high != low:
                index = self.first_index + len(self.bars) - self.span - 1
                self.add_pivot(Pivot(index, 1 if high else -1, center))

        # [D3] 中心的左側確認窗口也必須在當前回看範圍內。
        first_center = self.first_index + self.span
        while self.runs:
            first_run = self.runs[0]
            while first_run and first_run[0].index < first_center:
                first_run.pop(0)
            if first_run:
                break
            self.runs.pop(0)

    def add_pivot(self, pivot):
        # [D3] 同類保留最外側點。同價保留較早的點直到它離開窗口。
        if self.runs and self.runs[-1][0].side == pivot.side:
            run = self.runs[-1]
            while run and pivot.side * pivot.rounded > pivot.side * run[-1].rounded:
                run.pop()
            run.append(pivot)
        else:
            self.runs.append([pivot])

    def pivots(self, start=0):
        return [run[0] for run in self.runs[start:]]


def month_zones(bars, wick_min):
    # [F1]
    # [F2] 歷史每根依次提供上影線、下影線候選。用同一歷史窗口檢查所有候選。
    raw = np.stack([bar.raw for bar in bars])
    rounded = np.stack([bar.rounded for bar in bars])
    if not np.isfinite(rounded).all():
        return None, None
    opens, highs, lows, closes = rounded.T
    body_high = np.maximum(opens, closes)
    body_low = np.minimum(opens, closes)
    raw_body_high = np.maximum(raw[:, OPEN_PX], raw[:, CLOSE_PX])
    raw_body_low = np.minimum(raw[:, OPEN_PX], raw[:, CLOSE_PX])

    zone_low = np.column_stack((body_high[:-1], lows[:-1])).ravel()
    zone_high = np.column_stack((highs[:-1], body_low[:-1])).ravel()
    lower = zone_low[:, None]
    upper = zone_high[:, None]
    intersects = (highs[:-1] >= lower) & (lows[:-1] <= upper)
    from_below = (body_high[:-1] <= lower) & (highs[:-1] >= lower) & (highs[:-1] > body_high[:-1])
    from_above = (body_low[:-1] >= upper) & (lows[:-1] <= upper) & (lows[:-1] < body_low[:-1])
    wicks = from_below | from_above
    up_body = (opens[:-1] <= lower) & (closes[:-1] > upper)
    down_body = (opens[:-1] >= upper) & (closes[:-1] < lower)
    wick_counts = np.count_nonzero(intersects & wicks, axis=1)
    valid = (
        (zone_high > zone_low)
        & ~np.any(intersects & ~(wicks | up_body | down_body), axis=1)
        & (wick_counts >= wick_min)
    )

    support = (body_low[-1] >= zone_high) & (lows[-1] <= zone_high) & (lows[-1] < body_low[-1])
    resistance = (body_high[-1] <= zone_low) & (highs[-1] >= zone_low) & (highs[-1] > body_high[-1])
    raw_lows = np.column_stack((raw_body_high[:-1], raw[:-1, LOW])).ravel()
    raw_highs = np.column_stack((raw[:-1, HIGH], raw_body_low[:-1])).ravel()

    selected = []
    for tested, preferred in ((support, 1), (resistance, 0)):
        candidates = np.flatnonzero(valid & tested)
        if not len(candidates):
            selected.append(None)
            continue
        choice = candidates[-1]
        same_month_preferred = choice // 2 * 2 + preferred
        if valid[same_month_preferred] and tested[same_month_preferred]:
            choice = same_month_preferred
        selected.append(Zone(
            bars[choice // 2], raw_lows[choice], raw_highs[choice],
            zone_low[choice], zone_high[choice], int(wick_counts[choice]),
        ))
    return tuple(selected)


def pivot_groups(window):
    pivots = window.pivots()
    return list(zip(pivots, pivots[1:], pivots[2:], pivots[PATTERN_POINTS - 1:]))


def week_pattern(window, direction):
    # [F3]
    # [F4] 統一以突破方向比較 W 和 M；頸線保留 C 的原值。
    bars = np.stack([bar.rounded for bar in window.bars])
    if not np.isfinite(bars).all():
        return None
    groups = [group for group in pivot_groups(window) if group[0].side == -direction]
    if not groups:
        return None
    a, b, c, d = np.array([[pivot.rounded for pivot in group] for group in groups]).T
    a_index = np.array([group[0].index for group in groups]) - window.first_index
    d_index = np.array([group[-1].index for group in groups]) - window.first_index
    breakout_side = -direction
    neck = breakout_side * c
    closes = breakout_side * bars[:, CLOSE_PX]
    shape = (
        (breakout_side * a > neck)
        & (breakout_side * b < neck)
        & (breakout_side * d < neck)
        & (closes[d_index] <= neck)
        & (closes[-1] > neck)
    )

    positions = np.arange(len(bars))
    crossings = (
        (positions[None, 1:] > d_index[:, None])
        & (closes[None, :-1] <= neck[:, None])
        & (closes[None, 1:] > neck[:, None])
    )
    before_a = positions[None, :] < a_index[:, None]
    body_low = np.minimum(bars[:, OPEN_PX], bars[:, CLOSE_PX])
    body_high = np.maximum(bars[:, OPEN_PX], bars[:, CLOSE_PX])
    support = before_a & (bars[None, :, LOW] <= c[:, None]) & (body_low > c[:, None])
    resistance = before_a & (bars[None, :, HIGH] >= c[:, None]) & (body_high < c[:, None])
    eligible = np.flatnonzero(shape & crossings.any(axis=1) & support.any(axis=1) & resistance.any(axis=1))
    if not len(eligible):
        return None
    first_breakouts = crossings.argmax(axis=1) + 1
    choice = max(eligible, key=lambda index: (first_breakouts[index], d_index[index]))
    return WeekPattern(
        groups[choice], int(first_breakouts[choice]),
        int(np.flatnonzero(support[choice])[-1]), int(np.flatnonzero(resistance[choice])[-1]),
    )


def day_pattern(ctx, window, direction, zone):
    # [F5]
    # [F6] 先選符合盤整和月線區的最新結構，再判定選定結構的穿越。
    if window.bad_extremes:
        return None
    for pivots in reversed(pivot_groups(window)):
        a, b, c, d = pivots
        if (
            a.side == direction
            and direction * c.rounded < direction * a.rounded
            and direction * d.rounded > direction * b.rounded
            and direction * d.rounded < direction * c.rounded
            and b.bar.rounded[HIGH] >= zone.low_r
            and b.bar.rounded[LOW] <= zone.high_r
        ):
            break
    else:
        return None

    since_d = window.bars[d.index - window.first_index:]
    positions = np.arange(d.index, d.index + len(since_d))
    fraction = (positions - a.index) / (c.index - a.index)
    lines = a.raw + (c.raw - a.raw) * fraction
    lines_r = round_prices(ctx, lines)
    closes = np.array([bar.rounded[CLOSE_PX] for bar in since_d])
    if not np.isfinite(closes).all():
        return None
    beyond = direction * closes > direction * lines_r
    if not beyond[-1]:
        return None
    before_break = np.flatnonzero(~beyond[:-1])
    if not len(before_break):
        return None
    return DayPattern(pivots, int(before_break[-1]) + 1, lines, lines_r)


def h4_trigger(window):
    if len(window.bars) < window.limit or window.bad_extremes:
        return None
    pivots = window.pivots(-ENTRY_POINTS)
    if len(pivots) < ENTRY_POINTS:
        return None
    a, b, c, d, e = pivots
    direction = -e.side
    previous, current = window.bars[-2:]
    close_r = current.rounded[CLOSE_PX]
    close_prev_r = previous.rounded[CLOSE_PX]
    if not isfinite(close_r):
        return None

    # [E1]
    # [E2]
    # [E3]
    last_index = window.first_index + len(window.bars) - 1
    confirmed_now = e.index + window.span == last_index
    if not (
        direction * c.rounded < direction * a.rounded
        and direction * d.rounded < direction * b.rounded
        and direction * e.rounded > direction * c.rounded
        and direction * close_r > direction * d.rounded
        and (confirmed_now or direction * close_prev_r <= direction * d.rounded)
    ):
        return None

    # [F7]
    # [F8]
    if direction * e.rounded < direction * c.rounded and direction * d.rounded < direction * b.rounded:
        return None
    return direction, pivots, confirmed_now


def save_price(snapshot, name, raw, rounded):
    snapshot[name] = float(raw)
    snapshot[f"{name}_r"] = float(rounded)


def save_bar(snapshot, prefix, bar, fields, suffix=""):
    for field in fields:
        if isfinite(bar.raw[field]):
            save_price(snapshot, f"{prefix}_{PRICE_FIELDS[field]}{suffix}", bar.raw[field], bar.rounded[field])


def save_body(snapshot, prefix, bar, suffix=""):
    save_price(
        snapshot, f"{prefix}_body_high{suffix}",
        max(bar.raw[OPEN_PX], bar.raw[CLOSE_PX]), max(bar.rounded[OPEN_PX], bar.rounded[CLOSE_PX]),
    )
    save_price(
        snapshot, f"{prefix}_body_low{suffix}",
        min(bar.raw[OPEN_PX], bar.raw[CLOSE_PX]), min(bar.rounded[OPEN_PX], bar.rounded[CLOSE_PX]),
    )


def save_window(snapshot, prefix, bars, fields):
    for index, bar in enumerate(bars):
        name = f"{prefix}_{index}"
        save_bar(snapshot, name, bar, fields)
        if fields == OHLC_FIELDS:
            save_body(snapshot, name, bar)


def save_pivots(snapshot, prefix, pivots):
    for label, pivot in zip("abcde", pivots):
        save_price(snapshot, f"{prefix}_{label}", pivot.raw, pivot.rounded)
        snapshot[f"{prefix}_{label}_time"] = str(pivot.bar.time)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        configured = {**DEFAULTS, **params}
        number_types = (int, float, np.integer, np.floating)
        for name, limits in INTEGER_RANGES.items():
            lower, upper = map(int, limits.split())
            value = configured[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, number_types)
                or not lower <= value <= upper
                or value % 1 != 0
            ):
                raise ValueError(f"{name} 必須為 {lower} 至 {upper} 的整數")
        for name in ("stop_buffer", "size_factor"):
            value = configured[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, number_types)
                or value != DEFAULTS[name]
            ):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        self.span = int(configured["swing_span"])
        self.stop_buffer = float(configured["stop_buffer"])
        self.size_factor = float(configured["size_factor"])
        self.wick_min = int(configured["wick_min"])
        self.month_count = int(configured["month_history"]) + 1
        self.h4_count = int(configured["h4_history"])
        self.week_count = int(configured["week_history"])
        self.day_count = int(configured["daily_history"])
        # [D1] D1 表中的讀取上限，與各方向條件的獨立窗口分開。
        self.daily_limit = max(
            MAX_DAYS_PER_MONTH * (self.month_count + 2),
            DAYS_PER_WEEK * (self.week_count + 2),
            self.day_count,
        )
        self.h4 = SwingWindow(self.h4_count, self.span)
        self.weeks = SwingWindow(self.week_count, self.span)
        self.days = SwingWindow(self.day_count, self.span)
        self.months = []
        self.pending_month = None
        self.pending_week = None
        self.last_h4_time = None
        self.last_day_time = None
        self.first_day_time = None
        self.zone_cache = None
        self.week_cache = {}
        self.day_cache = {}

    def update_h4(self, ctx, frame, rows, times):
        # [D1]
        # [D3]
        first_new = 0 if self.last_h4_time is None else times.searchsorted(self.last_h4_time, side="right")
        for time, prices in zip(times[first_new:], mid_prices(frame, rows[first_new:])):
            self.h4.add_bar(Bar(time, time, prices, round_prices(ctx, prices)))
        self.last_h4_time = times[-1]

    def update_days(self, ctx):
        # [D1]
        # [D2] 用這次 D1 切片的首根排除各自的第一個週、月組。
        frame, rows, times = ordered_rows(ctx, "D1", self.daily_limit)
        if not len(times):
            return False
        self.first_day_time = times[0]
        if times[-1] == self.last_day_time:
            return True
        first_new = 0 if self.last_day_time is None else times.searchsorted(self.last_day_time, side="right")
        if first_new == 0:
            # 前次讀取與本次切片沒有重疊，重新從這次可用的資料開始。
            self.days = SwingWindow(self.day_count, self.span)
            self.weeks = SwingWindow(self.week_count, self.span)
            self.months.clear()
            self.pending_month = None
            self.pending_week = None
            self.zone_cache = None
            self.week_cache.clear()

        self.day_cache.clear()
        new_rows = rows[first_new:]
        month_keys, week_keys = trade_groups(frame, new_rows)
        for time, prices, month_key, week_key in zip(
            times[first_new:], mid_prices(frame, new_rows), month_keys, week_keys,
        ):
            self.days.add_bar(Bar(time, time, prices, round_prices(ctx, prices)))
            self.pending_month, month = advance_group(ctx, self.pending_month, month_key, time, prices)
            self.pending_week, week = advance_group(ctx, self.pending_week, week_key, time, prices)
            if month is not None:
                self.months.append(month)
                if len(self.months) > self.month_count:
                    self.months.pop(0)
                self.zone_cache = None
            if week is not None:
                self.weeks.add_bar(week)
                self.week_cache.clear()
        self.last_day_time = times[-1]
        return True

    def direction_filters(self, ctx, direction):
        # [D1]
        # [D2] 滿窗且首組的第一根晚於切片首根，才有足夠已確認組。
        if (
            len(self.months) < self.month_count
            or self.months[0].start <= self.first_day_time
            or len(self.weeks.bars) < self.week_count
            or self.weeks.bars[0].start <= self.first_day_time
            or len(self.days.bars) < self.day_count
        ):
            return None

        # [F1]
        # [F2]
        if self.zone_cache is None:
            self.zone_cache = month_zones(self.months, self.wick_min)
        zone = self.zone_cache[0 if direction == 1 else 1]
        if zone is None:
            return None

        # [F3]
        # [F4]
        if direction not in self.week_cache:
            self.week_cache[direction] = week_pattern(self.weeks, direction)
        weekly = self.week_cache[direction]
        if weekly is None:
            return None

        # [F5]
        # [F6]
        if direction not in self.day_cache:
            self.day_cache[direction] = day_pattern(ctx, self.days, direction, zone)
        daily = self.day_cache[direction]
        if daily is None:
            return None
        return zone, weekly, daily

    def snapshot(self, pivots, confirmed_now, zone, weekly, daily):
        snapshot = {
            "h4_e_confirmed_now": confirmed_now,
            "month_zone_source_time": str(zone.source.time),
            "month_wick_count": zone.wick_count,
            "month_wick_min": self.wick_min,
        }

        save_pivots(snapshot, "h4", pivots)
        save_bar(snapshot, "h4", self.h4.bars[-1], (CLOSE_PX,))
        save_bar(snapshot, "h4", self.h4.bars[-2], (CLOSE_PX,), "_prev")
        save_window(snapshot, "h4_window", self.h4.bars, (HIGH, LOW))

        save_price(snapshot, "month_zone_low", zone.low, zone.low_r)
        save_price(snapshot, "month_zone_high", zone.high, zone.high_r)
        save_bar(snapshot, "month", self.months[-1], OHLC_FIELDS)
        save_bar(snapshot, "month", self.months[-2], OHLC_FIELDS, "_prev")
        save_body(snapshot, "month", self.months[-1])
        save_body(snapshot, "month", self.months[-2], "_prev")
        save_window(snapshot, "month_history", self.months[:-1], OHLC_FIELDS)

        week_bars = self.weeks.bars
        save_pivots(snapshot, "week", weekly.pivots)
        snapshot["week_break_time"] = str(week_bars[weekly.breakout].time)
        save_bar(snapshot, "week", week_bars[-1], (CLOSE_PX,))
        save_bar(snapshot, "week", week_bars[-2], (CLOSE_PX,), "_prev")
        save_bar(snapshot, "week_break", week_bars[weekly.breakout], (CLOSE_PX,))
        save_bar(snapshot, "week_break", week_bars[weekly.breakout - 1], (CLOSE_PX,), "_prev")
        save_bar(snapshot, "week_d", weekly.pivots[-1].bar, (CLOSE_PX,))
        save_bar(snapshot, "week_support", week_bars[weekly.support], (OPEN_PX, LOW, CLOSE_PX))
        save_bar(snapshot, "week_resistance", week_bars[weekly.resistance], (OPEN_PX, HIGH, CLOSE_PX))
        save_window(snapshot, "week_window", week_bars, OHLC_FIELDS)

        day_bars = self.days.bars
        day_d = daily.pivots[-1].index - self.days.first_index
        save_pivots(snapshot, "day", daily.pivots)
        save_bar(snapshot, "day_b", daily.pivots[1].bar, (HIGH, LOW))
        save_window(snapshot, "day_window", day_bars, (HIGH, LOW))
        since_d = day_bars[day_d:]
        snapshot["day_break_time"] = str(since_d[daily.breakout].time)
        for prefix, suffix, offset in (
            ("day", "", -1), ("day", "_prev", -2),
            ("day_break", "", daily.breakout), ("day_break", "_prev", daily.breakout - 1),
        ):
            save_bar(snapshot, prefix, since_d[offset], (CLOSE_PX,), suffix)
            save_price(snapshot, f"{prefix}_line{suffix}", daily.lines[offset], daily.lines_r[offset])
        for offset, (bar, line, line_r) in enumerate(zip(since_d, daily.lines, daily.lines_r)):
            save_bar(snapshot, f"day_since_d_{offset}", bar, (CLOSE_PX,))
            save_price(snapshot, f"day_since_d_{offset}_line", line, line_r)
        return snapshot

    def on_bar(self, ctx):
        # [D1]
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":
            return None

        # [S2]
        # [X2] 持倉由引擎的固定止損、止盈管理。
        # [E4]
        if ctx.position is not None or ctx.order is not None:
            return None
        frame, rows, times = ordered_rows(ctx, "H4", self.h4_count)
        if not len(times):
            return None
        self.update_h4(ctx, frame, rows, times)
        trigger = h4_trigger(self.h4)
        if trigger is None or not self.update_days(ctx):
            return None
        direction, pivots, confirmed_now = trigger
        filters = self.direction_filters(ctx, direction)
        if filters is None:
            return None
        zone, weekly, daily = filters

        # [S1]
        # [S2] E 中心根的出場側報價，加減固定點數。
        e = pivots[-1]
        center_row = rows[e.index - self.h4.first_index]
        anchor_field = "bid_low" if direction == 1 else "ask_high"
        anchor = float(frame[anchor_field].to_numpy(dtype=float, na_value=np.nan)[center_row])
        stop = anchor - direction * self.stop_buffer * EURUSD_POINT

        # [X1]
        # [X2] 指令價格使用頸線原值。
        target = float(weekly.pivots[2].raw)

        # [E4]
        bid_closes = frame["bid_close"].to_numpy(dtype=float, na_value=np.nan)
        ask_closes = frame["ask_close"].to_numpy(dtype=float, na_value=np.nan)
        bid = float(bid_closes[rows[-1]])
        ask = float(ask_closes[rows[-1]])
        if not all(map(isfinite, (anchor, stop, target, bid, ask))):
            return None
        anchor_r, stop_r, target_r, bid_r, ask_r = round_prices(ctx, (anchor, stop, target, bid, ask))
        if direction == 1:
            if not (stop_r < bid_r and target_r > ask_r):
                return None
        elif not (target_r < bid_r and stop_r > ask_r):
            return None

        snapshot = self.snapshot(pivots, confirmed_now, zone, weekly, daily)
        save_price(snapshot, "stop_anchor", anchor, anchor_r)
        save_price(snapshot, "stop", stop, stop_r)
        save_price(snapshot, "target", target, target_r)
        save_price(snapshot, "h4_bid_close", bid, bid_r)
        save_price(snapshot, "h4_ask_close", ask, ask_r)
        for name, quotes in (("h4_bid_close_prev", bid_closes), ("h4_ask_close_prev", ask_closes)):
            value = float(quotes[rows[-2]])
            if isfinite(value):
                save_price(snapshot, name, value, ctx.round_price(value))
        # [P1]
        return Open(
            "long" if direction == 1 else "short",
            stop=stop,
            target=target,
            indicators=snapshot,
            size_factor=self.size_factor,
        )
