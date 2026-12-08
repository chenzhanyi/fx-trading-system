"""周線過度延伸 M 完成後的日線 W 回撤做空。"""

from dataclasses import dataclass

import numpy as np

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

RANGES = {
    "h4_history": (240, 420),
    "daily_history": (1600, 2400),
    "swing_span": (1, 3),
    "major_span": (4, 6),
    "stop_buffer": (1, 3),
    "normal_factor": (0.75, 1.0),
    "holiday_factor": (0.35, 0.65),
}

INTEGER_PARAMS = ("h4_history", "daily_history", "swing_span", "major_span", "stop_buffer")
POINT_PRICE = 0.0001
FORMATION_LENGTH = 4
HIGH = 1
LOW = -1
WEEK_ANCHOR = np.datetime64("1970-01-05", "D")
WEEK = np.timedelta64(1, "W")
DAYS_PER_WEEK = 7
CHRISTMAS_MONTH = 12
CHRISTMAS_DAY = 25


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Swing:
    direction: int
    time: np.datetime64
    confirmed_at: np.datetime64
    high: Price
    low: Price
    neighbor_high: Price
    neighbor_low: Price

    @property
    def price(self):
        return self.high if self.direction == HIGH else self.low


class SwingRun:
    """同向候選按時間排隊，隊首為仍在窗口內的最強點。"""

    def __init__(self, point):
        self.direction = point.direction
        self.points = [point]
        self.first = 0

    def add(self, point):
        strength = self.direction * point.price.rounded
        # [D2] 之後更強的點可淘汰之前的點。同價保留先到者，直到它離開窗口。
        while (len(self.points) > self.first
               and strength > self.direction * self.points[-1].price.rounded):
            self.points.pop()
        self.points.append(point)

    def expire(self, cutoff):
        while self.first < len(self.points) and self.points[self.first].time < cutoff:
            self.first += 1
        if self.first * 2 >= len(self.points):
            del self.points[:self.first]
            self.first = 0
        return self.first < len(self.points)


class SwingWindow:
    """以同向隊列保存完整交替序列，向前推進確認及窗口左界。"""

    def __init__(self, span):
        self.span = span
        self.last_confirmed_bar = None
        self.runs = []
        self.first_run = 0

    def recent(self):
        first = max(self.first_run, len(self.runs) - FORMATION_LENGTH)
        return tuple(run.points[run.first] for run in self.runs[first:])

    def advance(self, times, highs, lows, round_price):
        # [D2] 候選點必須在窗口內同時具備完整左翼及右翼。
        span = self.span
        if len(times) <= 2 * span:
            return
        cutoff = times[span]
        while self.first_run < len(self.runs) and not self.runs[self.first_run].expire(cutoff):
            self.first_run += 1
        if self.first_run * 2 >= len(self.runs):
            del self.runs[:self.first_run]
            self.first_run = 0

        first = span
        if self.last_confirmed_bar is not None:
            next_confirmation = times.searchsorted(self.last_confirmed_bar, side="right")
            first = max(first, next_confirmation - span)
        if first >= len(times) - span:
            return
        self.last_confirmed_bar = times[-1]

        # [D2] 只對新增確認所需的價格取整，並用嚴格不等式排除同價。
        highs = highs[first - span:]
        lows = lows[first - span:]
        high_r = np.asarray([round_price(float(value)) for value in highs])
        low_r = np.asarray([round_price(float(value)) for value in lows])
        width = 2 * span + 1
        windows = np.lib.stride_tricks.sliding_window_view
        high_r = windows(high_r, width)
        low_r = windows(low_r, width)
        high_limit = np.maximum(high_r[:, :span].max(axis=1), high_r[:, span + 1:].max(axis=1))
        low_limit = np.minimum(low_r[:, :span].min(axis=1), low_r[:, span + 1:].min(axis=1))
        is_high = high_r[:, span] > high_limit
        is_low = low_r[:, span] < low_limit

        high_raw = windows(highs, width)
        low_raw = windows(lows, width)
        for row in np.flatnonzero(is_high != is_low):
            index = first + row
            point = Swing(
                direction=HIGH if is_high[row] else LOW,
                time=times[index],
                confirmed_at=times[index + span],
                high=Price(float(high_raw[row, span]), float(high_r[row, span])),
                low=Price(float(low_raw[row, span]), float(low_r[row, span])),
                neighbor_high=Price(
                    float(max(high_raw[row, :span].max(), high_raw[row, span + 1:].max())),
                    float(high_limit[row]),
                ),
                neighbor_low=Price(
                    float(min(low_raw[row, :span].min(), low_raw[row, span + 1:].min())),
                    float(low_limit[row]),
                ),
            )
            if self.runs and self.runs[-1].direction == point.direction:
                self.runs[-1].add(point)
            else:
                self.runs.append(SwingRun(point))


@dataclass(frozen=True)
class CandleGroups:
    starts: np.ndarray
    ends: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray


def mid_prices(frame, field):
    return (frame[f"bid_{field}"].to_numpy() + frame[f"ask_{field}"].to_numpy()) / 2


def group_candles(starts, ends, opens, highs, lows, closes):
    # [D1] 只保留首組以後的聚合 K 線。完成時間用組的右邊界。
    boundaries = np.flatnonzero(starts[1:] != starts[:-1]) + 1
    first = np.concatenate(([0], boundaries))
    last = np.concatenate((boundaries - 1, [len(starts) - 1]))
    return CandleGroups(
        starts[first][1:].astype("datetime64[ns]"),
        ends[first][1:].astype("datetime64[ns]"),
        opens[first][1:],
        np.maximum.reduceat(highs, first)[1:],
        np.minimum.reduceat(lows, first)[1:],
        closes[last][1:],
    )


def extended_formation(points, first_direction):
    # [D3] M 的高低點都下降。[D5]、[D6] W 的高低點都上升。
    if len(points) != FORMATION_LENGTH or points[0].direction != first_direction:
        return False
    first, second, third, fourth = points
    return (
        first_direction * third.price.rounded < first_direction * first.price.rounded
        and first_direction * fourth.price.rounded < first_direction * second.price.rounded
    )


def compared_price(round_price, value):
    raw = float(value)
    return Price(raw, round_price(raw))


def month_number(end):
    return int(end.astype("datetime64[M]").astype(np.int64)) - 1


def utc_text(when):
    return str(np.datetime_as_string(when, timezone="UTC"))


def record_price(snapshot, name, value):
    snapshot[name] = value.raw
    snapshot[f"{name}_r"] = value.rounded


def record_swing(snapshot, name, point):
    record_price(snapshot, name, point.price)
    snapshot[f"{name}_time"] = utc_text(point.time)
    snapshot[f"{name}_confirmed_at"] = utc_text(point.confirmed_at)
    record_price(snapshot, f"{name}_high", point.high)
    record_price(snapshot, f"{name}_low", point.low)
    record_price(snapshot, f"{name}_neighbor_high", point.neighbor_high)
    record_price(snapshot, f"{name}_neighbor_low", point.neighbor_low)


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
        for name, value in values.items():
            if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 須為數字")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 須在 {lower}–{upper} 內")
            elif value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            if name in INTEGER_PARAMS:
                if value != int(value):
                    raise ValueError(f"{name} 須為整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.params = values
        self.h4_swings = SwingWindow(values["swing_span"])
        self.h4_saved_at = None
        self.daily_swings = SwingWindow(values["swing_span"])
        self.small_week_swings = SwingWindow(values["swing_span"])
        self.large_week_swings = SwingWindow(values["major_span"])
        self.month_swings = SwingWindow(values["swing_span"])
        self.daily_times = np.empty(0, dtype="datetime64[ns]")
        self.daily_highs = np.empty(0)
        self.weeks = None
        self.months = None
        self.consumed_setups = set()

    def refresh_daily(self, frame, times, round_price):
        if len(self.daily_times) and times[-1] == self.daily_times[-1]:
            return
        opens = mid_prices(frame, "open")
        highs = mid_prices(frame, "high")
        lows = mid_prices(frame, "low")
        closes = mid_prices(frame, "close")
        # [D1] 收盤在左邊界的日線歸入前一組。
        dates = (times - np.timedelta64(1, "ns")).astype("datetime64[D]")
        week_starts = WEEK_ANCHOR + ((dates - WEEK_ANCHOR) // WEEK) * WEEK
        month_starts = dates.astype("datetime64[M]")
        self.weeks = group_candles(week_starts, week_starts + WEEK, opens, highs, lows, closes)
        self.months = group_candles(month_starts, month_starts + 1, opens, highs, lows, closes)
        self.daily_times = times
        self.daily_highs = highs
        self.daily_swings.advance(times, highs, lows, round_price)

    def on_bar(self, ctx):
        # [F2] 每次判定都履行契約，報告連續性例外交由引擎處理。
        requirement = self.COT_REQUIREMENTS[0]
        reports = ctx.cot.history(requirement["id"], lookback_reports=requirement["minimum_history_reports"])
        report = reports[-1] if reports is not None and len(reports) else None

        p = self.params
        round_price = ctx.round_price
        h4 = ctx.bars("H4", p["h4_history"])  # [D1]
        if len(h4) < p["h4_history"]:
            self.h4_saved_at = None  # [E2]
            return None
        h4_times = h4["close_time"].to_numpy(dtype="datetime64[ns]")
        h4_highs = mid_prices(h4, "high")
        h4_lows = mid_prices(h4, "low")
        # [E2] 先讀出前次完整窗口的結構，再推進本次窗口，持倉中也照常保存。
        previous_swings = self.h4_swings.recent() if self.h4_saved_at == h4_times[-2] else ()
        self.h4_swings.advance(h4_times, h4_highs, h4_lows, round_price)
        self.h4_saved_at = h4_times[-1]

        daily = ctx.bars("D1", p["daily_history"])  # [D1]
        if len(daily) < p["daily_history"]:
            return None
        daily_times = daily["close_time"].to_numpy(dtype="datetime64[ns]")
        self.refresh_daily(daily, daily_times, round_price)
        decision_time = ctx.now.to_datetime64()
        weeks, months = self.weeks, self.months
        week_end = weeks.ends.searchsorted(decision_time, side="right")  # [D1]
        month_end = months.ends.searchsorted(decision_time, side="right")
        for swings, groups, end in (
            (self.small_week_swings, weeks, week_end),
            (self.large_week_swings, weeks, week_end),
            (self.month_swings, months, month_end),
        ):
            swings.advance(groups.ends[:end], groups.highs[:end], groups.lows[:end], round_price)

        # [D7] [E2] [S2] [X2] 只由已附的止損止盈管理持倉。
        if ctx.position is not None or ctx.order is not None:
            return None

        # [E3] [D3] 大小 M 同時有效，小 M 的頭尾均須在大 M 內。
        small_m = self.small_week_swings.recent()
        large_m = self.large_week_swings.recent()
        if not (extended_formation(small_m, HIGH) and extended_formation(large_m, HIGH)):
            return None
        if small_m[0].time < large_m[0].time or small_m[-1].time > large_m[-1].time:
            return None
        week_high, week_low = small_m[-2:]
        week_start = weeks.starts[weeks.ends.searchsorted(week_low.time)]
        completion = compared_price(
            round_price, week_low.price.raw + p["fib_ratio"] * (week_high.price.raw - week_low.price.raw),
        )
        first_touch_day = daily_times.searchsorted(week_start, side="right")
        latest_d1 = daily_times[-1]
        first_touch_h4 = h4_times.searchsorted(latest_d1, side="right")
        daily_touch = float(self.daily_highs[first_touch_day:].max())
        h4_touch = float(h4_highs[first_touch_h4:].max()) if first_touch_h4 < len(h4_times) else None
        touch = compared_price(round_price, daily_touch if h4_touch is None else max(daily_touch, h4_touch))
        if touch.rounded < completion.rounded:
            return None

        # [D5] 低乙按 D1 收盤時間對齊周組左界，等於左界也通過。
        daily_w = self.daily_swings.recent()
        if not extended_formation(daily_w, LOW):
            return None
        pulse_low = daily_w[-2]
        if pulse_low.time < week_start:
            return None
        pulse_start = daily_times.searchsorted(pulse_low.time)
        pulse_high = float(self.daily_highs[pulse_start:].max())
        # [D6] [X1] 目標沿用當次信號的未取整脈衝回撤價。
        target = compared_price(round_price, pulse_high - p["fib_ratio"] * (pulse_high - pulse_low.price.raw))
        # [D7] 同一對低乙只能發出一次開倉指令。
        setup = (week_low.time, pulse_low.time)
        if setup in self.consumed_setups:
            return None

        # [E1] [E2] 前次結構高低點抬升，當前收盤首次嚴格跌穿凍結低點。
        if len(previous_swings) != FORMATION_LENGTH:
            return None
        h4_high_prev, h4_high = (point for point in previous_swings if point.direction == HIGH)
        h4_low_prev, h4_low = (point for point in previous_swings if point.direction == LOW)
        if not (h4_high.price.rounded > h4_high_prev.price.rounded
                and h4_low.price.rounded > h4_low_prev.price.rounded):
            return None
        h4_closes = mid_prices(h4, "close")
        close_prev = compared_price(round_price, h4_closes[-2])
        close_now = compared_price(round_price, h4_closes[-1])
        if not close_prev.rounded >= h4_low.price.rounded > close_now.rounded:
            return None

        # [S1] [S2] 初始止損以同一前次窗口的最近高點原值定價。
        stop = compared_price(round_price, h4_high.price.raw + p["stop_buffer"] * POINT_PRICE)
        if not stop.rounded > close_now.rounded > target.rounded:  # [E2]
            return None

        # [F1] [D4] 用兩個已確認並抬高的月線低點外推至最新完成月。
        month_lows = [point for point in self.month_swings.recent() if point.direction == LOW]
        if len(month_lows) < 2:
            return None
        month_low_prev, month_low = month_lows
        if month_low.price.rounded <= month_low_prev.price.rounded:
            return None
        prev_month = month_number(month_low_prev.time)
        support_month = month_number(month_low.time)
        last_month = month_number(months.ends[month_end - 1])
        slope = (month_low.price.raw - month_low_prev.price.raw) / (support_month - prev_month)
        support_value = month_low.price.raw + slope * (last_month - support_month)
        if not np.isfinite(support_value):
            return None
        support = compared_price(round_price, support_value)
        tested_low = compared_price(round_price, months.lows[month_end - 1])
        tested_close = compared_price(round_price, months.closes[month_end - 1])
        if not tested_low.rounded <= support.rounded <= tested_close.rounded:
            return None

        # [F2] 只用最近已可用報告的兩個持倉變動欄位。
        if report is None:
            return None
        change_short, change_long = report.change_short, report.change_long
        cot_cutoff = p["cot_delta_cutoff"]
        if change_short is None or change_long is None or not change_short > cot_cutoff > change_long:
            return None

        # [P1] [P2] 以紐約日期鎖定相對於平台基礎倉位的比例。
        ny_date = ctx.now.tz_convert("America/New_York").date()
        christmas = ny_date.replace(month=CHRISTMAS_MONTH, day=CHRISTMAS_DAY)
        days_from_holiday_monday = (ny_date - christmas).days + christmas.weekday()
        holiday_week = 0 <= days_from_holiday_monday < DAYS_PER_WEEK
        size_factor = p["holiday_factor"] if holiday_week else p["normal_factor"]

        snapshot = {
            "week_start": utc_text(week_start),
            "latest_daily_close_time": utc_text(latest_d1),
            "signal_close_time_prev": utc_text(h4_times[-2]),
            "signal_close_time": utc_text(h4_times[-1]),
            "month_number_prev": prev_month,
            "month_number": support_month,
            "month_number_tested": last_month,
            "cot_change_short": float(change_short),
            "cot_change_long": float(change_long),
            "cot_delta_cutoff": cot_cutoff,
            "ny_signal_date": ny_date.isoformat(),
            "holiday_week": holiday_week,
            "size_factor": size_factor,
        }
        for name, value in (
            ("close", close_now), ("close_prev", close_prev), ("breakout", h4_low.price),
            ("stop", stop), ("target", target), ("completion", completion), ("touch", touch),
            ("daily_touch", compared_price(round_price, daily_touch)),
            ("pulse_high", compared_price(round_price, pulse_high)), ("pulse_low", pulse_low.price),
            ("support", support), ("tested_month_low", tested_low), ("tested_month_close", tested_close),
        ):
            record_price(snapshot, name, value)
        if h4_touch is not None:
            record_price(snapshot, "h4_touch", compared_price(round_price, h4_touch))
        for prefix, points in (("small_m", small_m), ("large_m", large_m), ("daily_w", daily_w)):
            highs = (point for point in points if point.direction == HIGH)
            lows = (point for point in points if point.direction == LOW)
            record_swing(snapshot, f"{prefix}_high_prev", next(highs))
            record_swing(snapshot, f"{prefix}_high", next(highs))
            record_swing(snapshot, f"{prefix}_low_prev", next(lows))
            record_swing(snapshot, f"{prefix}_low", next(lows))
        for name, point in (
            ("h4_high_prev", h4_high_prev), ("h4_high", h4_high),
            ("h4_low_prev", h4_low_prev), ("h4_low", h4_low),
            ("month_low_prev", month_low_prev), ("month_low", month_low),
        ):
            record_swing(snapshot, name, point)

        # [E2] [X2] 由引擎執行市價開倉與固定止損止盈。
        instruction = Open("short", stop=stop.raw, target=target.raw, indicators=snapshot, size_factor=size_factor)
        self.consumed_setups.add(setup)  # [D7] 發出即消耗，包含引擎拒單。
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
