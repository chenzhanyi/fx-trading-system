"""週線 1-2-3 突破回踩與 H4 共振。"""

from dataclasses import dataclass

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import atr, rsi


DEFAULTS = {
    "pivot_span": 2,
    "wide_span": 4,
    "week_bars": 26,
    "range_weeks": 6,
    "day_bars": 120,
    "setup_bars": 120,
    "atr_period": 14,
    "rsi_period": 14,
    "rsi_low": 30,
    "rsi_high": 70,
    "test_count": 2,
    "zone_atr": 0.5,
    "stop_atr": 1.0,
    "fib_major": 1.27,
    "fib_minor": 1.414,
    "first_r": 1.0,
    "first_fraction": 0.5,
}
RANGES = {'pivot_span': (1, 3), 'wide_span': (4, 7), 'week_bars': (20, 36), 'range_weeks': (5, 10), 'day_bars': (90, 160), 'setup_bars': (96, 160), 'atr_period': (10, 20), 'rsi_period': (10, 20), 'rsi_low': (25, 35), 'rsi_high': (65, 75), 'test_count': (2, 4), 'zone_atr': (0.35, 0.75), 'stop_atr': (0.75, 1.25), 'fib_major': (1.22, 1.32), 'fib_minor': (1.36, 1.47), 'first_r': (0.8, 1.2), 'first_fraction': (0.4, 0.6)}

NEW_YORK = "America/New_York"
WEEK_LENGTH = np.timedelta64(1, "W")
WEEK_DAYS = int(WEEK_LENGTH // np.timedelta64(1, "D"))
SATURDAY_BOUNDARY = np.datetime64("1970-01-03T17:00")
TIME_DTYPE = "datetime64[ns]"


def time_values(bars, name):
    return bars[name].to_numpy(dtype=TIME_DTYPE)


def mid_values(bars, field):
    # [D1]
    return (bars[f"bid_{field}"].to_numpy() + bars[f"ask_{field}"].to_numpy()) / 2


def record(snapshot, name, value, rounded):
    snapshot[name] = float(value)
    snapshot[f"{name}_r"] = float(rounded)


@dataclass(frozen=True)
class Pivot:
    time: np.datetime64
    confirmation: np.datetime64
    side: int
    price: float
    rounded: float
    neighbors: tuple
    neighbors_r: tuple


class Fractals:
    def __init__(self):
        self.last_time = None
        self.points = []
        self.swings = []

    def advance(self, times, close_times, highs, lows, span, round_price):
        # [D3] 每個右端點只確認一次。窗口滑動時移除左側不足的分型。
        first_right = 2 * span
        if self.last_time is not None:
            first_right = max(first_right, times.searchsorted(self.last_time, side="right"))
        first_center = times[span]
        removed = 0
        while removed < len(self.points) and self.points[removed].time < first_center:
            removed += 1
        if removed:
            del self.points[:removed]
            self.trim_swings(first_center)
        if first_right >= len(times):
            return

        width = 2 * span + 1
        high_windows = sliding_window_view(highs[first_right - 2 * span:], width)
        low_windows = sliding_window_view(lows[first_right - 2 * span:], width)
        high_r = sliding_window_view(
            np.fromiter(map(round_price, highs[first_right - 2 * span:]), dtype=float),
            width,
        )
        low_r = sliding_window_view(
            np.fromiter(map(round_price, lows[first_right - 2 * span:]), dtype=float),
            width,
        )
        high_center = high_r[:, span]
        low_center = low_r[:, span]
        is_high = (high_center > high_r[:, :span].max(axis=1)) & (
            high_center > high_r[:, span + 1:].max(axis=1)
        )
        is_low = (low_center < low_r[:, :span].min(axis=1)) & (
            low_center < low_r[:, span + 1:].min(axis=1)
        )
        for offset in np.flatnonzero(is_high ^ is_low):
            side = 1 if is_high[offset] else -1
            raw = high_windows[offset] if side == 1 else low_windows[offset]
            rounded = high_r[offset] if side == 1 else low_r[offset]
            right = first_right + offset
            point = Pivot(
                times[right - span], close_times[right], side,
                raw[span], rounded[span],
                tuple(raw[:span]) + tuple(raw[span + 1:]),
                tuple(rounded[:span]) + tuple(rounded[span + 1:]),
            )
            self.points.append(point)
            append_swing(self.swings, point)
        self.last_time = times[-1]

    def trim_swings(self, first_center):
        # [D3] 只有左端仍留在窗口中的同類分型組可能需要更換代表點。
        if not self.points:
            self.swings.clear()
            return
        while self.swings and self.swings[0].time < first_center:
            del self.swings[0]
        first = self.points[0]
        if self.swings and self.swings[0].side == first.side:
            return
        for point in self.points:
            if point.side != first.side:
                break
            if point.side * point.rounded > first.side * first.rounded:
                first = point
        self.swings.insert(0, first)


def append_swing(swings, point):
    # [D3] 同類取取整後較極端的一點。相等時保留先確認的中心。
    if not swings or swings[-1].side != point.side:
        swings.append(point)
    elif point.side * point.rounded > point.side * swings[-1].rounded:
        swings[-1] = point


def record_pivot(snapshot, name, point):
    record(snapshot, name, point.price, point.rounded)
    snapshot[f"{name}_time"] = str(point.time)
    snapshot[f"{name}_confirmed"] = str(point.confirmation)
    span = len(point.neighbors) // 2
    record(snapshot, f"{name}_left", point.neighbors[span - 1], point.neighbors_r[span - 1])
    record(snapshot, f"{name}_right", point.neighbors[span], point.neighbors_r[span])
    extreme = max if point.side == 1 else min
    record(snapshot, f"{name}_left_extreme", extreme(point.neighbors[:span]), extreme(point.neighbors_r[:span]))
    record(snapshot, f"{name}_right_extreme", extreme(point.neighbors[span:]), extreme(point.neighbors_r[span:]))


def week_groups(bars, highs, lows):
    # [D2] 在紐約本地日曆分組，跨夏令時仍以週六 17:00 為端點。
    opens = bars["open_time"].dt.tz_convert(NEW_YORK).dt.tz_localize(None).to_numpy(dtype=TIME_DTYPE)
    if np.isnat(opens).any():
        return None
    groups = (opens - SATURDAY_BOUNDARY) // WEEK_LENGTH
    first = np.r_[0, np.flatnonzero(groups[1:] != groups[:-1]) + 1]
    last = np.r_[first[1:] - 1, len(opens) - 1]
    ends = SATURDAY_BOUNDARY + (groups[first] + 1) * WEEK_LENGTH
    return (
        ends, opens[first], mid_values(bars, "open")[first],
        np.maximum.reduceat(highs, first), np.minimum.reduceat(lows, first),
        mid_values(bars, "close")[last], opens[last],
    )


def latest_breakout(weeks, points, range_weeks, round_price):
    # [F2] 先依候選第一根 D1 的開盤時間納入確認分型，再交替化。
    ends, first_opens, _, highs, lows, closes, _ = weeks
    upper = sliding_window_view(highs[:-1], range_weeks).max(axis=1)
    lower = sliding_window_view(lows[:-1], range_weeks).min(axis=1)
    swings = []
    next_point = 0
    latest = None
    for candidate in range(range_weeks, len(closes)):
        while next_point < len(points) and points[next_point].confirmation < first_opens[candidate]:
            append_swing(swings, points[next_point])
            next_point += 1
        if len(swings) < 2 or swings[-2].time < ends[candidate - range_weeks]:
            continue
        direction = swings[-2].side
        offset = candidate - range_weeks
        boundary = upper[offset] if direction == 1 else lower[offset]
        close_r = round_price(closes[candidate])
        boundary_r = round_price(boundary)
        if direction * close_r > direction * boundary_r:
            latest = candidate, direction, swings[-2], swings[-1], boundary, boundary_r, close_r
    return latest


def breakout_snapshot(weeks, points, range_weeks, round_price):
    ends, first_opens, _, highs, lows, closes, _ = weeks
    latest = latest_breakout(weeks, points, range_weeks, round_price)
    if latest is None:
        return None
    candidate, direction, first, second, boundary, boundary_r, close_r = latest
    snapshot = {"breakout_time_ny": str(first_opens[candidate])}
    record_pivot(snapshot, "weekly_123_first", first)
    record_pivot(snapshot, "weekly_123_second", second)
    record(snapshot, "weekly_range_boundary", boundary, boundary_r)
    record(snapshot, "weekly_breakout_close", closes[candidate], close_r)
    record(snapshot, "weekly_breakout_close_prev", closes[candidate - 1], round_price(closes[candidate - 1]))

    # [F4] 最新突破失效即拒絕，搜尋不回到較早的突破。
    extreme = highs[candidate] if direction == 1 else lows[candidate]
    threshold = None
    threshold_r = None
    for index in range(candidate + 1, len(closes)):
        previous_r = close_r
        close_r = round_price(closes[index])
        record(snapshot, f"weekly_followup_{index}", closes[index], close_r)
        record(snapshot, f"weekly_followup_{index}_prev", closes[index - 1], previous_r)
        if direction * close_r < direction * second.rounded:
            return None
        if threshold is None:
            if direction * close_r < direction * previous_r:
                threshold = extreme
                threshold_r = round_price(threshold)
                record(snapshot, "weekly_continuation", threshold, threshold_r)
            elif direction == 1:
                extreme = max(extreme, highs[index])
            else:
                extreme = min(extreme, lows[index])
        elif direction * close_r > direction * threshold_r:
            return None
    return ends[candidate], direction, snapshot


def pullback(swings, direction):
    # [F3]
    highs = [point for point in swings if point.side == 1]
    lows = [point for point in swings if point.side == -1]
    if len(highs) < 2 or len(lows) < 2:
        return None
    high_prev, high = highs[-2:]
    low_prev, low = lows[-2:]
    if direction * high.rounded >= direction * high_prev.rounded:
        return None
    if direction * low.rounded >= direction * low_prev.rounded:
        return None
    return high, high_prev, low, low_prev


def fib_projection(short_swings, wide_swings, direction, params):
    # [D6]
    end_index = len(short_swings) - 1
    if short_swings[end_index].side == direction:
        end_index -= 1
    if end_index < 1:
        return None
    end = short_swings[end_index]
    recent = short_swings[end_index - 1]
    major = next((
        point for point in reversed(wide_swings)
        if point.side == direction and point.time < recent.time
    ), None)
    if major is None or direction * major.rounded <= direction * recent.rounded:
        return None
    major_price = major.price + params["fib_major"] * (end.price - major.price)
    recent_price = recent.price + params["fib_minor"] * (end.price - recent.price)
    return major_price, recent_price, (major, recent, end)


def abcd(swings, direction):
    # [D7] 使用最近一個交易方向對應的 C，價序失敗即停止。
    c_index = len(swings) - 1
    if c_index >= 0 and swings[c_index].side != direction:
        c_index -= 1
    if c_index < 2:
        return None
    a, b, c = swings[c_index - 2:c_index + 1]
    if not direction * a.rounded > direction * c.rounded > direction * b.rounded:
        return None
    return c.price + (b.price - a.price), (a, b, c)


def structure_bands(day_points, weekly_points, half_width, test_count, round_price):
    # [D5] 每個確認分型只對應一個 D1 時刻。排序後用邊界索引計數。
    by_price = np.asarray(sorted(day_points, key=lambda point: point.rounded), dtype=object)
    prices = np.asarray([point.rounded for point in by_price])
    weekly_by_price = np.asarray(sorted(weekly_points, key=lambda point: point.rounded), dtype=object)
    weekly_prices = np.asarray([point.rounded for point in weekly_by_price])
    centers = np.asarray([point.price for point in day_points])
    lower, upper = centers - half_width, centers + half_width
    lower_r = np.fromiter(map(round_price, lower), dtype=float)
    upper_r = np.fromiter(map(round_price, upper), dtype=float)
    day_left = prices.searchsorted(lower_r, side="left")
    day_right = prices.searchsorted(upper_r, side="right")
    week_left = weekly_prices.searchsorted(lower_r, side="left")
    week_right = weekly_prices.searchsorted(upper_r, side="right")
    bands = []
    for index in np.flatnonzero(day_right - day_left >= test_count):
        bands.append(Band(
            day_points[index], lower[index], upper[index], lower_r[index], upper_r[index],
            by_price[day_left[index]:day_right[index]],
            weekly_by_price[week_left[index]:week_right[index]],
        ))
    return bands


@dataclass(frozen=True)
class Band:
    center: Pivot
    lower: float
    upper: float
    lower_r: float
    upper_r: float
    tests: np.ndarray
    weekly_tests: np.ndarray


def confluence_band(bands, signal_close, prices_r, round_price):
    # [E1]
    # [E2] 共振價全部落在同一帶中，用取整後的價差打破重疊。
    lowest, highest = min(prices_r), max(prices_r)
    nearest = None
    nearest_distance = None
    for band in bands:
        if not band.weekly_tests.size or not band.lower_r <= lowest <= highest <= band.upper_r:
            continue
        distance = round_price(abs(band.center.price - signal_close))
        if nearest is None or distance < nearest_distance or (
            distance == nearest_distance and band.center.time > nearest.center.time
        ):
            nearest, nearest_distance = band, distance
    return nearest


def final_band(bands, entry_band, first_target_r, direction):
    # [E5] 用取整後的中心價排序，相同價選時間最新者。
    outer = entry_band.upper_r if direction == 1 else entry_band.lower_r
    threshold = max(direction * outer, direction * first_target_r)
    selected = None
    for band in bands:
        price = direction * band.center.rounded
        if price <= threshold:
            continue
        if selected is None or price < direction * selected.center.rounded or (
            price == direction * selected.center.rounded and band.center.time > selected.center.time
        ):
            selected = band
    return selected


def record_band(snapshot, name, band):
    record_pivot(snapshot, f"{name}_center", band.center)
    record(snapshot, f"{name}_lower", band.lower, band.lower_r)
    record(snapshot, f"{name}_upper", band.upper, band.upper_r)
    snapshot[f"{name}_test_count"] = len(band.tests)
    for index, point in enumerate(band.tests):
        record(snapshot, f"{name}_test_{index}", point.price, point.rounded)
        snapshot[f"{name}_test_{index}_time"] = str(point.time)
    for index, point in enumerate(band.weekly_tests):
        record(snapshot, f"{name}_weekly_test_{index}", point.price, point.rounded)
        snapshot[f"{name}_weekly_test_{index}_time"] = str(point.time)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in {**DEFAULTS, **params}.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif isinstance(value, (bool, np.timedelta64)) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            if isinstance(value, np.integer):
                value = int(value)
            elif isinstance(value, np.floating):
                value = float(value)
            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間（含邊界）")
            self.params[name] = value
        self.day_lookback = max(self.params["day_bars"], WEEK_DAYS * (self.params["week_bars"] + 2))
        self.short_fractals = Fractals()
        self.wide_fractals = Fractals()
        self.day_fractals = Fractals()
        self.week_fractals = Fractals()
        self.day_latest = None
        self.day_points = []
        self.day_swings = []
        self.day_groups = None
        self.week_key = None
        self.week_points = []
        self.breakout = None
        self.used_breakouts = set()
        self.pending_signal = None
        self.pending_breakout = None
        self.initial_stop = None
        self.final_target = None
        self.exit_levels = None
        self.partial_lots = None
        self.partial_snapshot = None
        self.previous_m1 = None
        self.protection_active = False

    def update_day_week(self, ctx, now):
        newest = ctx.bars("D1", 1)
        if not len(newest):
            self.breakout = None
            return
        latest = time_values(newest, "close_time")[-1]
        if latest != self.day_latest:
            p = self.params
            days = ctx.bars("D1", self.day_lookback)
            highs, lows = mid_values(days, "high"), mid_values(days, "low")
            self.day_groups = week_groups(days, highs, lows)
            self.day_points = []
            self.day_swings = []
            day_count = p["day_bars"]
            closes = time_values(days, "close_time")[-day_count:]
            if (
                self.day_groups is not None and len(days) >= day_count
                and np.isfinite(highs[-day_count:]).all() and np.isfinite(lows[-day_count:]).all()
                and not np.isnat(closes).any()
            ):
                self.day_fractals.advance(
                    time_values(days, "open_time")[-day_count:], closes,
                    highs[-day_count:], lows[-day_count:], p["pivot_span"], ctx.round_price,
                )
                self.day_points = self.day_fractals.points
                self.day_swings = self.day_fractals.swings
            self.day_latest = latest

        # [D2] 即使沒有新 D1，也以判定時刻檢查週組是否完成。
        if self.day_groups is None:
            self.breakout = None
            return
        local_now = now.tz_convert(NEW_YORK).tz_localize(None).to_datetime64()
        group_ends = self.day_groups[0]
        group_last_opens = self.day_groups[-1]
        completed = group_ends.searchsorted(local_now, side="right")
        week_count = self.params["week_bars"]
        start = completed - week_count
        if start < 1:
            self.breakout = None
            return
        key = group_ends[start], group_ends[completed - 1], group_last_opens[completed - 1]
        if key == self.week_key:
            return
        if self.week_key is not None:
            _, prior_end, prior_last_open = self.week_key
            prior_index = group_ends.searchsorted(prior_end)
            if prior_index < completed and group_ends[prior_index] == prior_end:
                if prior_last_open != group_last_opens[prior_index]:
                    self.week_fractals = Fractals()
        self.week_key = key
        self.breakout = None
        self.week_points = []
        weeks = tuple(values[start:completed] for values in self.day_groups)
        ends, _, opens, highs, lows, closes, _ = weeks
        # [D1]
        if not all(np.isfinite(values).all() for values in (opens, highs, lows, closes)):
            return
        self.week_fractals.advance(
            ends, ends, highs, lows, self.params["pivot_span"], ctx.round_price,
        )
        self.week_points = self.week_fractals.points
        self.breakout = breakout_snapshot(weeks, self.week_points, self.params["range_weeks"], ctx.round_price)

    def entry(self, ctx, now):
        # [E4] M1 平時只查看最新已完成 H4 的收盤時刻。
        latest = ctx.bars("H4", 1)
        if not len(latest) or time_values(latest, "close_time")[-1] != now.to_datetime64():
            return None
        p = self.params
        bars = ctx.bars("H4", p["setup_bars"])
        if len(bars) < p["setup_bars"]:
            return None
        opening, high, low, close = (mid_values(bars, field) for field in ("open", "high", "low", "close"))
        price_round = ctx.round_price
        # [D1]
        if not all(np.isfinite(values).all() for values in (opening, high, low, close)):
            return None
        open_r, close_r = price_round(opening[-1]), price_round(close[-1])
        if close_r == open_r:
            return None
        # [E3]
        direction = 1 if close_r > open_r else -1
        self.update_day_week(ctx, now)
        if self.breakout is None:
            return None
        breakout_key, weekly_direction, weekly_snapshot = self.breakout
        # [F1]
        # [F4]
        if direction != weekly_direction or breakout_key in self.used_breakouts:
            return None

        # [D4]
        atr_now = atr(high, low, close, p["atr_period"])
        if not np.isfinite(atr_now):
            return None
        atr_r = price_round(atr_now)
        if atr_r <= 0:
            return None
        rsi_values = rsi(close, p["rsi_period"])
        rsi_r = price_round(rsi_values[-1])
        # [F5]
        # [F6]
        rsi_limit = p["rsi_low"] if direction == 1 else p["rsi_high"]
        rsi_limit_r = price_round(rsi_limit)
        if direction * rsi_r >= direction * rsi_limit_r:
            return None

        # [F3]
        day_trend = pullback(self.day_swings, direction)
        if day_trend is None:
            return None
        times = time_values(bars, "open_time")
        close_times = time_values(bars, "close_time")
        if np.isnat(times).any() or np.isnat(close_times).any():
            return None
        self.short_fractals.advance(times, close_times, high, low, p["pivot_span"], price_round)
        short_swings = self.short_fractals.swings
        h4_trend = pullback(short_swings, direction)
        if h4_trend is None:
            return None
        self.wide_fractals.advance(times, close_times, high, low, p["wide_span"], price_round)
        wide_swings = self.wide_fractals.swings
        fib = fib_projection(short_swings, wide_swings, direction, p)
        abcd_short, abcd_wide = abcd(short_swings, direction), abcd(wide_swings, direction)
        if fib is None or abcd_short is None or abcd_wide is None:
            return None
        major, minor, fib_anchors = fib
        short_d, short_anchors = abcd_short
        wide_d, wide_anchors = abcd_wide
        if tuple(point.time for point in short_anchors) == tuple(point.time for point in wide_anchors):
            return None  # [D7]
        projections = (major, minor, short_d, wide_d)
        projections_r = tuple(map(price_round, projections))
        half_width = p["zone_atr"] * atr_now
        bands = structure_bands(self.day_points, self.week_points, half_width, p["test_count"], price_round)
        band = confluence_band(bands, close[-1], (close_r, *projections_r), price_round)
        if band is None:
            return None

        # [S1]
        # [S2]
        border = band.lower if direction == 1 else band.upper
        stop = border - direction * p["stop_atr"] * atr_now
        # [E5]
        quote = "ask" if direction == 1 else "bid"
        quote_closes = bars[f"{quote}_close"].to_numpy()
        estimate = quote_closes[-1]
        risk = direction * (estimate - stop)
        risk_r = price_round(risk)
        if risk_r <= 0:
            return None
        estimated_first = estimate + direction * p["first_r"] * risk
        estimated_first_r = price_round(estimated_first)
        target_band = final_band(bands, band, estimated_first_r, direction)
        if target_band is None:
            return None

        snapshot = dict(weekly_snapshot)
        snapshot["atr_method"] = "sma_tr_with_previous_close"
        snapshot["rsi_seed"] = "sma_of_first_price_changes"
        record(snapshot, "h4_open", opening[-1], open_r)
        record(snapshot, "h4_open_prev", opening[-2], price_round(opening[-2]))
        record(snapshot, "h4_close", close[-1], close_r)
        record(snapshot, "h4_close_prev", close[-2], price_round(close[-2]))
        record(snapshot, "atr", atr_now, atr_r)
        atr_prev = atr(high[:-1], low[:-1], close[:-1], p["atr_period"])
        record(snapshot, "atr_prev", atr_prev, price_round(atr_prev))
        record(snapshot, "rsi", rsi_values[-1], rsi_r)
        record(snapshot, "rsi_prev", rsi_values[-2], price_round(rsi_values[-2]))
        record(snapshot, "rsi_limit", rsi_limit, rsi_limit_r)
        for prefix, trend in (("day", day_trend), ("h4", h4_trend)):
            for name, point in zip(("high", "high_prev", "low", "low_prev"), trend):
                record_pivot(snapshot, f"{prefix}_{name}", point)
        for name, raw, rounded in zip(("fib_major", "fib_minor", "abcd_short", "abcd_wide"), projections, projections_r):
            record(snapshot, name, raw, rounded)
        for name, point in zip(("fib_major_start", "fib_minor_start", "fib_end"), fib_anchors):
            record_pivot(snapshot, name, point)
        for name, anchors in (("abcd_short", short_anchors), ("abcd_wide", wide_anchors)):
            for letter, point in zip(("a", "b", "c"), anchors):
                record_pivot(snapshot, f"{name}_{letter}", point)
        record_band(snapshot, "entry_band", band)
        record_band(snapshot, "final_band", target_band)
        distance = abs(band.center.price - close[-1])
        record(snapshot, "entry_band_distance", distance, price_round(distance))
        record(snapshot, "estimated_entry", estimate, price_round(estimate))
        record(snapshot, "estimated_entry_prev", quote_closes[-2], price_round(quote_closes[-2]))
        record(snapshot, "estimated_risk", risk, risk_r)
        record(snapshot, "estimated_first_target", estimated_first, estimated_first_r)
        record(snapshot, "initial_stop", stop, price_round(stop))
        snapshot["test_count"] = p["test_count"]

        self.pending_signal = now
        self.pending_breakout = breakout_key
        self.initial_stop = float(stop)
        self.final_target = float(target_band.center.price)
        signal_m1 = ctx.bars("M1", 1)
        self.previous_m1 = self.m1_quotes(signal_m1, direction)
        # [P1]
        # [P2] 單筆基礎倉位，市價指令只帶初始止損。
        return Open("long" if direction == 1 else "short", stop=self.initial_stop, size_factor=1, indicators=snapshot)

    def m1_quotes(self, bars, direction):
        if not len(bars):
            return None
        quote = "bid" if direction == 1 else "ask"
        high = bars[f"{quote}_high"].to_numpy()[-1]
        low = bars[f"{quote}_low"].to_numpy()[-1]
        return high, low

    def exit_snapshot(self, price_round, direction, quotes=None, previous=None):
        entry, entry_r, stop_r, risk, risk_r, first, first_r, _ = self.exit_levels
        snapshot = {}
        record(snapshot, "entry_price", entry, entry_r)
        record(snapshot, "initial_stop", self.initial_stop, stop_r)
        record(snapshot, "initial_risk", risk, risk_r)
        if risk_r > 0:
            record(snapshot, "first_target", first, first_r)
        quote = "bid" if direction == 1 else "ask"
        for suffix, prices in (("", quotes), ("_prev", previous)):
            if prices is not None:
                for field, value in zip(("high", "low"), prices):
                    if np.isfinite(value):
                        record(snapshot, f"m1_{quote}_{field}{suffix}", value, price_round(value))
        return snapshot

    def manage_position(self, ctx, position):
        if self.protection_active:
            return None
        price_round = ctx.round_price
        entry = position.entry_price
        direction = 1 if position.direction == "long" else -1
        # [X2]
        if self.exit_levels is None:
            risk = direction * (entry - self.initial_stop)
            first = entry + direction * self.params["first_r"] * risk
            self.exit_levels = (
                entry, price_round(entry), price_round(self.initial_stop), risk, price_round(risk),
                first, price_round(first), price_round(self.final_target),
            )
        _, entry_r, _, _, risk_r, _, first_r, target_r = self.exit_levels
        if risk_r <= 0:
            return Close("初始風險非正", indicators=self.exit_snapshot(price_round, direction))

        if self.partial_lots is not None and position.lots >= self.partial_lots:
            snapshot = dict(self.partial_snapshot)
            snapshot["lots_before_partial"] = self.partial_lots
            snapshot["lots_after_partial"] = position.lots
            return Close("首批減倉未成交", indicators=snapshot)

        # [S3]
        # [X3] 用持倉回報確認先前送出的改單生效。
        if self.partial_lots is not None and position.target == self.final_target and position.stop == entry:
            self.protection_active = True
            return None

        bars = ctx.bars("M1", 1)
        quotes = self.m1_quotes(bars, direction)
        if quotes is None:
            return None
        previous = self.previous_m1
        self.previous_m1 = quotes

        high, low = quotes
        favorable = high if direction == 1 else low
        if self.partial_lots is None:
            if time_values(bars, "open_time")[-1] < position.entry_time.to_datetime64():
                return None
            if not np.isfinite(favorable) or direction * price_round(favorable) < direction * first_r:
                return None
            # [X1]
            # [P2]
            self.partial_lots = position.lots
            snapshot = self.exit_snapshot(price_round, direction, quotes, previous)
            snapshot["first_fraction"] = self.params["first_fraction"]
            self.partial_snapshot = dict(snapshot)
            return Close("首個風險倍數目標", indicators=snapshot, fraction=self.params["first_fraction"])

        adverse = low if direction == 1 else high
        if np.isfinite(adverse) and direction * price_round(adverse) <= direction * entry_r:
            reason = "餘倉碰保本"
        elif np.isfinite(favorable) and direction * price_round(favorable) >= direction * target_r:
            reason = "餘倉碰日線目標"
        elif direction * target_r <= direction * first_r:
            reason = "日線目標在首個目標內側"
        else:
            return Modify(stop=entry, target=self.final_target)
        snapshot = self.exit_snapshot(price_round, direction, quotes, previous)
        record(snapshot, "final_target", self.final_target, target_r)
        snapshot["lots_before_partial"] = self.partial_lots
        snapshot["lots_after_partial"] = position.lots
        return Close(reason, indicators=snapshot)

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M1":
            return None  # [D1] [E4]
        now = ctx.now
        position = ctx.position
        if self.pending_signal is not None:
            # [F4] 首個可執行 M1 收盤時，成交可能已經在同一根內止損。
            if position is not None or (
                ctx.closed_trades and ctx.closed_trades[-1].signal_time == self.pending_signal
            ):
                self.used_breakouts.add(self.pending_breakout)
            self.pending_signal = None
            self.pending_breakout = None
        if position is not None:
            return self.manage_position(ctx, position)
        # [X3] 平倉後清除該筆交易的出場狀態。
        if self.initial_stop is not None:
            self.initial_stop = None
            self.final_target = None
            self.exit_levels = None
            self.partial_lots = None
            self.partial_snapshot = None
            self.previous_m1 = None
            self.protection_active = False
        if ctx.order is not None:
            return None  # [E4]
        return self.entry(ctx, now)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
