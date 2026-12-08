"""周線過度延伸 M 完成後的日線 W 回撤做空。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Open


DEFAULTS = {
    "h4_history": 300,
    "daily_history": 2000,
    "swing_span": 2,
    "major_span": 4,
    "fib_ratio": 0.382,
    "cot_delta_cutoff": 0,
    "stop_buffer": 1,
    "normal_factor": 1.0,
    "holiday_factor": 0.5,
}
RANGES = {}

H4_HISTORY = 300
DAILY_HISTORY = 2000
MAJOR_SPAN = 4
FIB_RATIO = 0.382
FIXED_PARAMS = {
    "h4_history": H4_HISTORY,
    "daily_history": DAILY_HISTORY,
    "swing_span": 2,
    "major_span": MAJOR_SPAN,
    "fib_ratio": FIB_RATIO,
    "cot_delta_cutoff": 0,
    "stop_buffer": 1,
    "normal_factor": 1.0,
    "holiday_factor": 0.5,
}

PIP_SIZE = 0.0001
DAYS_PER_WEEK = 7
WEEK_LENGTH = np.timedelta64(DAYS_PER_WEEK, "D")
UTC_MONDAY = np.datetime64("1970-01-05", "D")
TIME_TICK = np.timedelta64(1, "ns")
TIME_DTYPE = "datetime64[ns]"
CHRISTMAS_MONTH = 12
CHRISTMAS_DAY = 25
PATTERN_LENGTH = 2 + 2
HIGH = 1
LOW = -1
M_KINDS = (HIGH, LOW, HIGH, LOW)
W_KINDS = (LOW, HIGH, LOW, HIGH)


def mid_prices(frame, field, start=0):
    bid = frame[f"bid_{field}"].to_numpy()[start:]
    ask = frame[f"ask_{field}"].to_numpy()[start:]
    return (bid + ask) / 2


def week_ends(close_times):
    days = (close_times - TIME_TICK).astype("datetime64[D]")
    weeks = (days - UTC_MONDAY) // WEEK_LENGTH
    return (UTC_MONDAY + (weeks + 1) * WEEK_LENGTH).astype(TIME_DTYPE)


def month_ends(close_times):
    months = (close_times - TIME_TICK).astype("datetime64[M]")
    return (months + 1).astype(TIME_DTYPE)


@dataclass(frozen=True)
class Swing:
    kind: int
    time: np.datetime64
    confirmed_at: np.datetime64
    raw: float
    rounded: float
    left: tuple[float, float]
    right: tuple[float, float]
    opposite: tuple[tuple[float, float], ...]


class SwingWindow:
    """保留交替序列及同類點在窗口左端移出時的替補。"""

    def __init__(self, span):
        self.span = span
        self.last_close = None
        self.runs = []

    def advance(self, ctx, times, highs, lows):
        # [D2] 每個候選需要完整的左右鄰域，右端收盤後才確認。
        span = self.span
        width = 2 * span + 1
        if len(times) < width:
            self.last_close = None
            self.runs.clear()
            return

        earliest = times[span]
        while self.runs:
            run = self.runs[0]
            while run and run[0].time < earliest:
                run.pop(0)
            if run:
                break
            self.runs.pop(0)

        first = width - 1
        if self.last_close is not None:
            first = max(first, int(times.searchsorted(self.last_close, side="right")))
        self.last_close = times[-1]
        if first >= len(times):
            return

        start = first - width + 1
        high_raw = highs[start:]
        low_raw = lows[start:]
        high_r = np.fromiter(map(ctx.round_price, high_raw), dtype=float, count=len(high_raw))
        low_r = np.fromiter(map(ctx.round_price, low_raw), dtype=float, count=len(low_raw))
        high_windows = sliding_window_view(high_r, width)
        low_windows = sliding_window_view(low_r, width)
        left_high = high_windows[:, :span].argmax(axis=1)
        right_high = high_windows[:, span + 1:].argmax(axis=1) + span + 1
        left_low = low_windows[:, :span].argmin(axis=1)
        right_low = low_windows[:, span + 1:].argmin(axis=1) + span + 1
        rows = np.arange(len(high_windows))
        is_high = (high_windows[:, span] > high_windows[rows, left_high]) & (
            high_windows[:, span] > high_windows[rows, right_high]
        )
        is_low = (low_windows[:, span] < low_windows[rows, left_low]) & (
            low_windows[:, span] < low_windows[rows, right_low]
        )

        for i in np.flatnonzero(is_high ^ is_low):
            if is_high[i]:
                kind, raw, rounded = HIGH, high_raw, high_r
                left, right = left_high[i], right_high[i]
                other_raw, other_rounded = low_raw, low_r
                other_left, other_right = left_low[i], right_low[i]
            else:
                kind, raw, rounded = LOW, low_raw, low_r
                left, right = left_low[i], right_low[i]
                other_raw, other_rounded = high_raw, high_r
                other_left, other_right = left_high[i], right_high[i]
            center = i + span
            point = Swing(
                kind, times[start + center], times[first + i],
                float(raw[center]), float(rounded[center]),
                (float(raw[i + left]), float(rounded[i + left])),
                (float(raw[i + right]), float(rounded[i + right])),
                tuple((float(other_raw[j]), float(other_rounded[j]))
                      for j in (center, i + other_left, i + other_right)),
            )
            if self.runs and self.runs[-1][0].kind == kind:
                run = self.runs[-1]
                # 嚴格更極端的新點淘汰舊點。同價者依時間順序保留。
                while run and kind * point.rounded > kind * run[-1].rounded:
                    run.pop()
                run.append(point)
            else:
                self.runs.append([point])

    def recent(self):
        return tuple(run[0] for run in self.runs[-PATTERN_LENGTH:])


@dataclass
class CalendarBar:
    end: np.datetime64
    open_px: float
    high: float
    low: float
    close_px: float


class CalendarWindow:
    """把新收盤的 D1 加入對應日曆組，保留已完成組的擺動序列。"""

    def __init__(self, spans):
        self.groups = []
        self.swings = tuple(SwingWindow(span) for span in spans)
        self.completed_bounds = None
        self.latest = None

    def add_days(self, ends, opens, highs, lows, closes):
        # [D1] 日線以收盤時間歸組，組內聚合原始中間價。
        for end, open_px, high, low, close_px in zip(ends, opens, highs, lows, closes):
            if self.groups and self.groups[-1].end == end:
                group = self.groups[-1]
                group.high = max(group.high, high)
                group.low = min(group.low, low)
                group.close_px = close_px
            else:
                self.groups.append(CalendarBar(end, open_px, high, low, close_px))

    def advance(self, ctx, discarded_end, now):
        # [D1] 丟棄回看首組，並等右邊界到達才把組交給 D2。
        while self.groups and self.groups[0].end <= discarded_end:
            self.groups.pop(0)
        count = len(self.groups)
        if count and self.groups[-1].end > now:
            count -= 1
        bounds = (self.groups[0].end, self.groups[count - 1].end) if count else None
        if bounds == self.completed_bounds:
            return
        self.completed_bounds = bounds
        self.latest = self.groups[count - 1] if count else None
        complete = self.groups[:count]
        times = np.array([group.end for group in complete], dtype=TIME_DTYPE)
        highs = np.array([group.high for group in complete], dtype=float)
        lows = np.array([group.low for group in complete], dtype=float)
        for sequence in self.swings:
            sequence.advance(ctx, times, highs, lows)


def is_formation(points, kinds):
    if tuple(point.kind for point in points) != kinds:
        return False
    first, second, third, fourth = (point.rounded for point in points)
    if kinds == M_KINDS:  # [D3]
        return third < first and fourth < second
    return third > first and fourth > second  # [D5]


def month_ordinal(end):
    return int((end - TIME_TICK).astype("datetime64[M]").astype("int64"))


def utc_text(value):
    return np.datetime_as_string(value, timezone="UTC")


def record_price(snapshot, name, raw, rounded):
    snapshot[name] = float(raw)
    snapshot[f"{name}_r"] = float(rounded)


def record_swing(snapshot, name, point):
    record_price(snapshot, name, point.raw, point.rounded)
    record_price(snapshot, f"{name}_left", *point.left)
    record_price(snapshot, f"{name}_right", *point.right)
    other_side = "low" if point.kind == HIGH else "high"
    center, left, right = point.opposite
    record_price(snapshot, f"{name}_{other_side}", *center)
    record_price(snapshot, f"{name}_{other_side}_left", *left)
    record_price(snapshot, f"{name}_{other_side}_right", *right)
    snapshot[f"{name}_time"] = utc_text(point.time)
    snapshot[f"{name}_confirmed_at"] = utc_text(point.confirmed_at)


class Strategy:
    COT_REQUIREMENTS = [
        {
            "category": "noncommercial",
            "contract_code": "099741",
            "fields": ["long", "short", "net", "change_long", "change_short", "change_net", "pct_short"],
            "id": "eur_legacy_futures_only_noncommercial",
            "minimum_history_reports": 2,
            "report_type": "legacy",
            "series": "futures_only",
        },
    ]

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, fixed in FIXED_PARAMS.items():
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != fixed:
                raise ValueError(f"{name} 固定為 {fixed}")

        self.params = FIXED_PARAMS.copy()
        self.h4_swings = SwingWindow(self.params["swing_span"])
        self.daily_swings = SwingWindow(self.params["swing_span"])
        self.weekly = CalendarWindow((self.params["swing_span"], self.params["major_span"]))
        self.monthly = CalendarWindow((self.params["swing_span"],))
        self.daily_times = np.empty(0, dtype=TIME_DTYPE)
        self.daily_highs = np.empty(0)
        self.daily_lows = np.empty(0)
        self.consumed_setups = set()

    def update_daily(self, ctx, daily, now):
        # [D1] 只把本次新增的 D1 加入滾動窗口和周月聚合。
        times = daily["close_time"].to_numpy(dtype=TIME_DTYPE)
        if not len(self.daily_times) or times[-1] != self.daily_times[-1]:
            start = 0
            if len(self.daily_times):
                start = int(times.searchsorted(self.daily_times[-1], side="right"))
            keep = int(self.daily_times.searchsorted(times[0], side="left"))
            opens = mid_prices(daily, "open", start)
            highs = mid_prices(daily, "high", start)
            lows = mid_prices(daily, "low", start)
            closes = mid_prices(daily, "close", start)
            self.daily_times = times
            self.daily_highs = np.concatenate((self.daily_highs[keep:], highs))
            self.daily_lows = np.concatenate((self.daily_lows[keep:], lows))
            self.daily_swings.advance(ctx, times, self.daily_highs, self.daily_lows)
            self.weekly.add_days(week_ends(times[start:]), opens, highs, lows, closes)
            self.monthly.add_days(month_ends(times[start:]), opens, highs, lows, closes)

        self.weekly.advance(ctx, week_ends(times[:1])[0], now)
        self.monthly.advance(ctx, month_ends(times[:1])[0], now)

    def on_bar(self, ctx):
        params = self.params

        # [F2] 按契約由引擎驗證兩期連續性。方向只取最新一期。
        requirement = self.COT_REQUIREMENTS[0]
        reports = ctx.cot.history(requirement["id"], lookback_reports=requirement["minimum_history_reports"])
        report = reports[-1] if reports else None
        change_short = report.change_short if report is not None else None
        change_long = report.change_long if report is not None else None
        cutoff = params["cot_delta_cutoff"]
        cot_pass = change_short is not None and change_long is not None and change_short > cutoff > change_long

        # [D1] [D7] 持倉或有掛單時也更新 H4 擺動序列。
        h4 = ctx.bars("H4", params["h4_history"])
        daily = ctx.bars("D1", params["daily_history"])
        if len(h4) < params["h4_history"]:
            return None
        h4_times = h4["close_time"].to_numpy(dtype=TIME_DTYPE)
        h4_highs = mid_prices(h4, "high")
        h4_lows = mid_prices(h4, "low")
        # [E2] 先讀取前一根 H4 收盤凍結的序列，再確認本根可見的新點。
        prior = self.h4_swings.recent() if self.h4_swings.last_close == h4_times[-2] else ()
        self.h4_swings.advance(ctx, h4_times, h4_highs, h4_lows)
        if len(daily) < params["daily_history"]:
            return None
        now = ctx.now.to_datetime64().astype(TIME_DTYPE)
        self.update_daily(ctx, daily, now)

        # [D5] 等待期間，脈衝高價以已收盤 D1 的當前窗口更新。
        daily_w = self.daily_swings.recent()
        impulse_high = None
        if is_formation(daily_w, W_KINDS):
            daily_low = daily_w[-2]
            impulse_start = self.daily_times.searchsorted(daily_low.time, side="left")
            impulse_high = float(self.daily_highs[impulse_start:].max())

        # [E1] [E2] [D7] 只在空倉、無掛單且此前多頭結構收破前低時考慮做空。
        if ctx.position is not None or ctx.order is not None or len(prior) != PATTERN_LENGTH:
            return None
        high_prev, high_now = (point for point in prior if point.kind == HIGH)
        low_prev, low_now = (point for point in prior if point.kind == LOW)
        if not (high_now.rounded > high_prev.rounded and low_now.rounded > low_prev.rounded):
            return None
        close_prev, close_now = mid_prices(h4, "close", len(h4) - 2)
        close_prev_r, close_now_r = ctx.round_price(close_prev), ctx.round_price(close_now)
        if not close_prev_r >= low_now.rounded > close_now_r:
            return None

        # [E3] [D3] 周線兩級 M 同時成立，且小 M 位於大 M 的兩端之內。
        small_m, major_m = (sequence.recent() for sequence in self.weekly.swings)
        if not (is_formation(small_m, M_KINDS) and is_formation(major_m, M_KINDS)):
            return None
        if not (major_m[0].time <= small_m[0].time and small_m[-1].time <= major_m[-1].time):
            return None
        weekly_high, weekly_low = small_m[-2:]
        week_start = weekly_low.time - WEEK_LENGTH
        week_first = self.daily_times.searchsorted(week_start, side="right")
        touch_high = float(self.daily_highs[week_first:].max())
        h4_start = h4_times.searchsorted(self.daily_times[-1], side="right")
        if h4_start < len(h4_times):
            touch_high = max(touch_high, float(h4_highs[h4_start:].max()))
        fib = params["fib_ratio"]
        completion = weekly_low.raw + fib * (weekly_high.raw - weekly_low.raw)
        touch_high_r, completion_r = ctx.round_price(touch_high), ctx.round_price(completion)
        if not touch_high_r >= completion_r:
            return None

        # [E3] [D5] 歸組左開右閉，時間門檻仍允許 D1 恰在週起點收盤。
        if impulse_high is None or daily_low.time < week_start:
            return None
        # [D7] 以周線小 M 低乙和日線 W 低乙的收盤時間為鍵。
        setup = (weekly_low.time, daily_low.time)
        if setup in self.consumed_setups:
            return None

        # [F1] [D4] 以兩個已確認月低點的原值按月序號外推。
        month_lows = tuple(point for point in self.monthly.swings[0].recent() if point.kind == LOW)
        if len(month_lows) != 2 or not month_lows[-1].rounded > month_lows[0].rounded:
            return None
        month_low_prev, month_low_now = month_lows
        month = self.monthly.latest
        month_prev_index = month_ordinal(month_low_prev.time)
        month_low_index = month_ordinal(month_low_now.time)
        month_test_index = month_ordinal(month.end)
        months_between = month_low_index - month_prev_index
        if months_between == 0:
            return None
        support = month_low_now.raw + (month_test_index - month_low_index) * (
            (month_low_now.raw - month_low_prev.raw) / months_between
        )
        if not isfinite(support):
            return None
        support_r = ctx.round_price(support)
        month_low_r, month_close_r = ctx.round_price(month.low), ctx.round_price(month.close_px)
        if not month_low_r <= support_r <= month_close_r or not cot_pass:
            return None

        # [S1] [S2] [D6] [X1] [X2] 原始止損與目標在信號時鎖定，由引擎出場。
        stop = high_now.raw + params["stop_buffer"] * PIP_SIZE
        target = impulse_high - fib * (impulse_high - daily_low.raw)
        stop_r, target_r = ctx.round_price(stop), ctx.round_price(target)
        if not stop_r > close_now_r > target_r:  # [E2]
            return None

        # [P1] [P2] 只傳相對比例，信號時間以紐約當地日期判定聖誕週。
        ny_date = ctx.now.tz_convert("America/New_York").date()
        christmas = ny_date.replace(month=CHRISTMAS_MONTH, day=CHRISTMAS_DAY)
        signal_week = ny_date.toordinal() - ny_date.weekday()
        christmas_week = christmas.toordinal() - christmas.weekday()
        factor = params["holiday_factor"] if signal_week == christmas_week else params["normal_factor"]

        snapshot = {
            "h4_time": utc_text(h4_times[-1]),
            "h4_prev_time": utc_text(h4_times[-2]),
            "weekly_low_b_week_start": utc_text(week_start),
            "month_low_prev_index": month_prev_index,
            "month_low_index": month_low_index,
            "month_test_index": month_test_index,
            "month_test_time": utc_text(month.end),
            "cot_change_short": change_short,
            "cot_change_long": change_long,
            "cot_delta_cutoff": cutoff,
            "signal_week": signal_week,
            "christmas_week": christmas_week,
            "size_factor": factor,
        }
        for name, raw, rounded in (
            ("close", close_now, close_now_r),
            ("close_prev", close_prev, close_prev_r),
            ("breakout", low_now.raw, low_now.rounded),
            ("breakout_prev", low_now.raw, low_now.rounded),
            ("weekly_touch_high", touch_high, touch_high_r),
            ("weekly_completion", completion, completion_r),
            ("monthly_support", support, support_r),
            ("monthly_low", month.low, month_low_r),
            ("monthly_close", month.close_px, month_close_r),
            ("stop", stop, stop_r),
            ("target", target, target_r),
        ):
            record_price(snapshot, name, raw, rounded)
        snapshot["daily_impulse_high"] = impulse_high
        snapshot["daily_impulse_low"] = daily_low.raw

        for name, point in (
            ("h4_high_prev", high_prev), ("h4_high", high_now),
            ("h4_low_prev", low_prev), ("h4_low", low_now),
            ("monthly_pivot_low_prev", month_low_prev), ("monthly_pivot_low", month_low_now),
        ):
            record_swing(snapshot, name, point)
        for prefix, points in (("weekly_small", small_m), ("weekly_major", major_m), ("daily", daily_w)):
            for name, point in zip(("first", "second", "third", "fourth"), points):
                record_swing(snapshot, f"{prefix}_{name}", point)

        instruction = Open("short", stop=stop, target=target, indicators=snapshot, size_factor=factor)  # [E2] [X2]
        self.consumed_setups.add(setup)  # [D7]
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
