"""前日高低價與次日模型的 H1 缺口策略。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "d1_lookback": 20,
    "h1_lookback": 48,
    "swing_side": 2,
    "fvg_bars": 3,
    "entry_fraction": 0.5,
    "stop_buffer": 0.1,
    "session_open_hour": 8,
    "session_close_hour": 17,
    "size_factor": 1.0,
}
RANGES = {
    "d1_lookback": (15, 30),
    "h1_lookback": (36, 72),
    "swing_side": (1, 3),
    "entry_fraction": (0.25, 0.75),
    "stop_buffer": (0.1, 0.5),
    "session_open_hour": (7, 9),
    "session_close_hour": (16, 18),
    "size_factor": (0.5, 1.0),
}

POINT_PRICE = 0.0001  # [S2] EURUSD 一點的價格距離
PRICE_FIELDS = ("high", "low", "close")
HIGH, LOW, CLOSE = range(len(PRICE_FIELDS))
SESSION_ZONES = ("Europe/London", "America/New_York")  # [F2]


@dataclass(frozen=True)
class Bars:
    starts: np.ndarray
    ends: np.ndarray
    prices: np.ndarray
    rounded: np.ndarray


@dataclass(frozen=True)
class Swing:
    first_start: np.datetime64
    center_start: np.datetime64
    center_end: np.datetime64
    confirmed_at: np.datetime64
    price: float
    rounded: float


@dataclass(frozen=True)
class Gap:
    first_start: np.datetime64
    formed_at: np.datetime64
    lower: float
    upper: float
    lower_r: float
    upper_r: float
    formation_prices: np.ndarray
    formation_rounded: np.ndarray


@dataclass(frozen=True)
class Target:
    kind: str
    starts_at: np.datetime64
    price: float
    rounded: float
    swing: Swing | None = None


@dataclass(frozen=True)
class Pending:
    gap_key: tuple
    daily_end: np.datetime64
    target_r: float
    snapshot: dict


def utc_timestamp(stamp):
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def collect_bars(ctx, timeframe, limit, previous):
    # [D1] 用收盤時間定位新根，沿用重疊部分已算好的原值和取整值。
    window = ctx.bars(timeframe, limit)
    if len(window) == 0:
        return None, 0
    ends = window["close_time"].to_numpy(dtype="datetime64[ns]")
    first_new = 0 if previous is None else int(ends.searchsorted(previous.ends[-1], side="right"))
    if previous is not None and first_new == len(ends) and len(ends) == len(previous.ends):
        return previous, first_new

    starts = window["open_time"].to_numpy(dtype="datetime64[ns]")
    mids = np.column_stack([
        (window[f"bid_{field}"].to_numpy()[first_new:] + window[f"ask_{field}"].to_numpy()[first_new:]) / 2
        for field in PRICE_FIELDS
    ])
    price_round = ctx.round_price
    rounded = np.array([price_round(value) for value in mids.flat]).reshape(mids.shape)
    if first_new:
        mids = np.concatenate((previous.prices[-first_new:], mids))
        rounded = np.concatenate((previous.rounded[-first_new:], rounded))
    return Bars(starts, ends, mids, rounded), first_new


def classify_daily(daily):
    # [D2] [D4] [D5] A、Y 的原值與時間戳保留於日線窗口中。
    a, y = daily.rounded[-2:]
    if y[CLOSE] > a[HIGH]:
        return 1, "continuation"
    if y[CLOSE] < a[LOW]:
        return -1, "continuation"
    if y[HIGH] > a[HIGH] and y[LOW] >= a[LOW]:
        return -1, "reversal"
    if y[LOW] < a[LOW] and y[HIGH] <= a[HIGH]:
        return 1, "reversal"
    return 0, None


def update_swings(window, first_new, side, swings):
    # [D6] 每根新收盤只確認以它作為最右根的中心。
    first_right = max(first_new, 2 * side)
    for direction, field in ((1, HIGH), (-1, LOW)):
        confirmed = swings[direction]
        while confirmed and confirmed[0].first_start < window.starts[0]:
            confirmed.pop(0)
        if first_right >= len(window.ends):
            continue
        offset = first_right - 2 * side
        prices = direction * window.rounded[offset:, field]
        neighborhoods = np.lib.stride_tricks.sliding_window_view(prices, 2 * side + 1)
        centers = neighborhoods[:, side:side + 1]
        qualifies = (centers > neighborhoods[:, :side]).all(axis=1)
        qualifies &= (centers > neighborhoods[:, side + 1:]).all(axis=1)
        for first in np.flatnonzero(qualifies) + offset:
            center = first + side
            confirmed.append(Swing(
                window.starts[first], window.starts[center], window.ends[center],
                window.ends[center + side], window.prices[center, field], window.rounded[center, field],
            ))


def insertion_index(ordered, key):
    left, right = 0, len(ordered)
    while left < right:
        middle = (left + right) // 2
        if ordered[middle] < key:
            left = middle + 1
        else:
            right = middle
    return left


def gap_boundary(gap, direction):
    return gap.lower_r if direction == 1 else -gap.upper_r


def session_expiry(signal_start, submitted_at, start_hour, end_hour):
    # [F2] 用兩地本地日期建立區間，再在 UTC 合併相交或相接的區間。
    windows = []
    for zone in SESSION_ZONES:
        local_dates = {
            stamp.tz_convert(zone).tz_localize(None).normalize()
            for stamp in (signal_start, submitted_at)
        }
        for date in local_dates:
            start = date.replace(hour=start_hour).tz_localize(zone).tz_convert("UTC")
            end = date.replace(hour=end_hour).tz_localize(zone).tz_convert("UTC")
            windows.append((start, end))

    merged = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    for start, end in merged:
        if start <= signal_start and submitted_at < end:
            return end
    return None


def extreme_index(prices, rounded, direction):
    # [D1] 先以取整值排序，同值時保留該方向的原值極端。
    return np.lexsort((direction * prices, direction * rounded))[-1]


def target_candidates(daily, swings, direction, bias, utc_now):
    # [D2] [X1] [X2] 日線候選依同價的優先順序排列。
    field = HIGH if direction == 1 else LOW
    if bias == "reversal":
        candidates = [Target("daily", daily.ends[idx], daily.prices[idx, field], daily.rounded[idx, field])
                      for idx in (-1, -2)]
    else:
        candidates = [Target("daily_swing", swing.center_end, swing.price, swing.rounded, swing)
                      for swing in reversed(swings[direction])]

    # [D3] [X2] 只用前一完整 UTC 日曆週內開盤的實有 D1。
    week_end = utc_now.normalize() - np.timedelta64(utc_now.weekday(), "D")
    week_end = week_end.to_datetime64()
    week_start = week_end - np.timedelta64(1, "W")
    if daily.starts[0] <= week_start:
        first, last = daily.starts.searchsorted((week_start, week_end))
        if first < last:
            idx = first + extreme_index(daily.prices[first:last, field], daily.rounded[first:last, field], direction)
            candidates.append(Target("previous_week", week_end, daily.prices[idx, field], daily.rounded[idx, field]))
    return candidates


def target_segment(window, starts, ends, direction, levels):
    # [X2] 每段分別檢查兩端覆蓋，段內只用完整實有 K 線。
    nonempty = starts < ends
    covered = ~nonempty | ((starts >= window.starts[0]) & (ends <= window.ends[-1]))
    inside = nonempty[:, None] & (starts[:, None] <= window.starts) & (window.ends <= ends[:, None])
    field = HIGH if direction == 1 else LOW
    rounded = direction * window.rounded[:, field]
    raw = direction * window.prices[:, field]
    extreme_r = np.where(inside, rounded, -np.inf).max(axis=1, keepdims=True)
    extreme = np.where(inside & (rounded == extreme_r), raw, -np.inf).argmax(axis=1)
    any_bars = inside.any(axis=1)
    touched = any_bars & (rounded[extreme] >= direction * levels)
    return covered, touched, any_bars, extreme


def record_price(snapshot, key, raw, rounded):
    snapshot[key] = float(raw)
    snapshot[f"{key}_r"] = float(rounded)


def record_bar(snapshot, window, index, field, key):
    record_price(snapshot, key, window.prices[index, field], window.rounded[index, field])


def record_swing(snapshot, window, swing, field, key, side):
    snapshot[f"{key}_time"] = str(swing.center_start)
    snapshot[f"{key}_confirmed_at"] = str(swing.confirmed_at)
    record_price(snapshot, key, swing.price, swing.rounded)
    center = int(window.starts.searchsorted(swing.center_start))
    for step in range(1, side + 1):
        record_bar(snapshot, window, center - step, field, f"{key}_left_{step}")
        record_bar(snapshot, window, center + step, field, f"{key}_right_{step}")


def choose_target(daily, hourly, candidates, direction, entry_r, side, snapshot):
    # [X2] 起點落在 D1 內時，先以 H1 檢查該 D1 的剩餘部分。
    if not candidates:
        return None
    starts = np.array([item.starts_at for item in candidates])
    levels = np.array([item.rounded for item in candidates])
    latest_daily = daily.ends[-1]
    first_daily = daily.ends.searchsorted(starts, side="right").clip(max=len(daily.ends) - 1)
    crosses = (daily.starts[first_daily] < starts) & (starts < daily.ends[first_daily])
    daily_starts = np.where(crosses, daily.ends[first_daily], starts)
    hourly_starts = np.maximum(starts, latest_daily)
    segments = (
        ("initial_h1", hourly, starts, daily_starts),
        ("d1", daily, daily_starts, np.full_like(starts, latest_daily)),
        ("final_h1", hourly, hourly_starts, np.full_like(starts, hourly.ends[-1])),
    )
    eligible = direction * levels > direction * entry_r
    audits = []
    for label, window, segment_start, segment_end in segments:
        covered, touched, any_bars, extremes = target_segment(window, segment_start, segment_end, direction, levels)
        eligible &= covered & ~touched
        audits.append((label, window, covered, any_bars, extremes))
    if not eligible.any():
        return None
    best = np.where(eligible, direction * levels, np.inf).argmin()

    # [X2] 保存各候選及每段實際用來比較的極值。
    field = HIGH if direction == 1 else LOW
    for idx, item in enumerate(candidates):
        key = f"target_candidate_{idx}"
        snapshot[f"{key}_kind"] = item.kind
        snapshot[f"{key}_start"] = str(item.starts_at)
        snapshot[f"{key}_eligible"] = bool(eligible[idx])
        if item.swing is None:
            record_price(snapshot, key, item.price, item.rounded)
        else:
            record_swing(snapshot, daily, item.swing, field, key, side)
    for label, window, covered, any_bars, extremes in audits:
        for idx, index in enumerate(extremes):
            key = f"target_candidate_{idx}_{label}"
            snapshot[f"{key}_covered"] = bool(covered[idx])
            if any_bars[idx]:
                record_bar(snapshot, window, index, field, key)
                snapshot[f"{key}_time"] = str(window.starts[index])
    return candidates[best]


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 必須是數值")
            if name not in RANGES:
                if value != DEFAULTS[name]:
                    raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
                values[name] = DEFAULTS[name]
                continue
            lower, upper = RANGES[name]
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
            if isinstance(lower, int):
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.params = values
        self.daily = None
        self.hourly = None
        self.bias = (0, None)
        self.daily_swings = {1: [], -1: []}
        self.hourly_swings = {1: [], -1: []}
        self.gaps = {}
        self.gap_boundaries = {1: [], -1: []}
        self.used_gaps = set()
        self.pending = None

    def update_gaps(self, hourly, first_new):
        # [D8] 字典按形成順序保存，過期時只移除窗口左側的缺口。
        while self.gaps:
            oldest = next(iter(self.gaps))
            gap = self.gaps[oldest]
            if gap.first_start >= hourly.starts[0]:
                break
            direction, formed_at = oldest
            boundaries = self.gap_boundaries[direction]
            boundaries.pop(insertion_index(boundaries, (gap_boundary(gap, direction), formed_at)))
            del self.gaps[oldest]

        for idx in range(first_new, len(hourly.ends)):
            close_r = hourly.rounded[idx, CLOSE]
            # [D8] 只有新收盤穿過遠端才失效。按遠端排序，從尾端移除。
            for direction in (1, -1):
                boundaries = self.gap_boundaries[direction]
                while boundaries and direction * close_r < boundaries[-1][0]:
                    _, formed_at = boundaries.pop()
                    del self.gaps[(direction, formed_at)]

            # [D7] 甲、乙、丙皆已收盤後才登記。
            first = idx + 1 - self.params["fvg_bars"]
            if first < 0:
                continue
            a, c = hourly.rounded[first], hourly.rounded[idx]
            if c[LOW] > a[HIGH]:
                direction, lower_idx, lower_field, upper_idx, upper_field = 1, first, HIGH, idx, LOW
            elif c[HIGH] < a[LOW]:
                direction, lower_idx, lower_field, upper_idx, upper_field = -1, idx, HIGH, first, LOW
            else:
                continue
            formed_at = hourly.ends[idx]
            gap = Gap(hourly.starts[first], formed_at,
                      hourly.prices[lower_idx, lower_field], hourly.prices[upper_idx, upper_field],
                      hourly.rounded[lower_idx, lower_field], hourly.rounded[upper_idx, upper_field],
                      hourly.prices[first:idx + 1, :CLOSE].copy(), hourly.rounded[first:idx + 1, :CLOSE].copy())
            self.gaps[(direction, formed_at)] = gap
            boundaries = self.gap_boundaries[direction]
            key = (gap_boundary(gap, direction), formed_at)
            boundaries.insert(insertion_index(boundaries, key), key)

    def check_pending(self, order, hourly, daily):
        # [F1] [X4] 引擎處理到期，策略只在 H1 收盤檢查撤單條件。
        pending = self.pending
        if daily is not None and daily.ends[-1] > pending.daily_end:
            return CancelOrder("新的 D1 已收盤")
        if pending.gap_key not in self.gaps:
            return CancelOrder("缺口已失效或退出窗口")
        submitted = utc_timestamp(order.signal_time).to_datetime64()
        first = hourly.ends.searchsorted(submitted, side="right")
        if order.direction == "long":
            touched = (hourly.rounded[first:, HIGH] >= pending.target_r).any()
        else:
            touched = (hourly.rounded[first:, LOW] <= pending.target_r).any()
        if touched:
            return CancelOrder("原目標已被 H1 觸及")
        return None

    def on_bar(self, ctx):
        # [D1] 僅使用指定品種、週期及窗口。
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        p = self.params
        hourly, first_hourly = collect_bars(ctx, "H1", p["h1_lookback"], self.hourly)
        if hourly is None:
            return None
        self.hourly = hourly
        update_swings(hourly, first_hourly, p["swing_side"], self.hourly_swings)
        self.update_gaps(hourly, first_hourly)
        daily, first_daily = collect_bars(ctx, "D1", p["d1_lookback"], self.daily)
        self.daily = daily
        if daily is not None and first_daily < len(daily.ends):
            update_swings(daily, first_daily, p["swing_side"], self.daily_swings)
            if len(daily.ends) >= 2:
                self.bias = classify_daily(daily)  # [D5]

        # [F1] [S1] [S2] [X3] 持倉只由引擎按固定保護單全數出場。
        if ctx.position is not None:
            self.pending = None
            return None
        order = ctx.order
        if order is not None:
            return self.check_pending(order, hourly, daily)  # [X4]
        self.pending = None

        # [F3] [F4] 偏見及兩個窗口均須就緒。
        direction, bias = self.bias
        if not direction or daily is None or len(daily.ends) < p["d1_lookback"] or len(hourly.ends) < p["h1_lookback"]:
            return None
        submitted_at = utc_timestamp(ctx.now)
        if hourly.ends[-1] != submitted_at.to_datetime64():  # [E1] 訊號必須剛收盤。
            return None

        # [D6] [E1] [E2] [E3] 使用訊號開盤時已確認的最後一個對側擺點。
        signal_start = hourly.starts[-1]
        swing = next((item for item in reversed(self.hourly_swings[-direction])
                      if item.confirmed_at <= signal_start), None)
        if swing is None:
            return None
        high_r, low_r, close_r = hourly.rounded[-1]
        if direction == 1 and not (low_r < swing.rounded <= close_r):
            return None  # [E2]
        if direction == -1 and not (high_r > swing.rounded >= close_r):
            return None  # [E3]

        # [F2] 訊號整段與提交時刻都在同一連續開放區間。
        signal_start_stamp = submitted_at + (signal_start - submitted_at.to_datetime64())
        expires = session_expiry(signal_start_stamp, submitted_at, p["session_open_hour"], p["session_close_hour"])
        if expires is None:
            return None

        # [D8] [E2] [E3] 反向走形成順序，取最新的合格且相交的同向缺口。
        checked_gaps = []
        for key, gap in reversed(self.gaps.items()):
            if key[0] != direction or gap.formed_at > signal_start or key in self.used_gaps:
                continue
            checked_gaps.append(gap)
            if high_r >= gap.lower_r and low_r <= gap.upper_r:
                break
        else:
            return None  # [F4]

        # [E4] [S1] [S2] 保留掛單及止損原值，取整只用於比較。
        price = gap.lower + p["entry_fraction"] * (gap.upper - gap.lower)
        price_r = ctx.round_price(price)
        stop_field = LOW if direction == 1 else HIGH
        pattern = np.append(gap.formation_prices[:, stop_field], hourly.prices[-1, stop_field])
        pattern_r = np.append(gap.formation_rounded[:, stop_field], hourly.rounded[-1, stop_field])
        extreme = extreme_index(pattern, pattern_r, -direction)
        stop = pattern[extreme] - direction * p["stop_buffer"] * POINT_PRICE
        stop_r = ctx.round_price(stop)
        if direction * stop_r >= direction * price_r:  # [F4]
            return None

        snapshot = {"bias": bias, "daily_a_time": str(daily.starts[-2]), "daily_y_time": str(daily.starts[-1]),
                    "gap_formed_at": str(gap.formed_at), "session_expire_at": expires.isoformat()}
        candidates = target_candidates(daily, self.daily_swings, direction, bias, submitted_at)
        target = choose_target(daily, hourly, candidates, direction, price_r, p["swing_side"], snapshot)
        if target is None:  # [X1] [X2] [F4]
            return None

        for field, name in enumerate(PRICE_FIELDS):
            record_bar(snapshot, hourly, -1, field, name)
            record_bar(snapshot, hourly, -2, field, f"{name}_prev")
            record_bar(snapshot, daily, -1, field, f"d1_{name}")
            record_bar(snapshot, daily, -2, field, f"d1_{name}_prev")
        record_swing(snapshot, hourly, swing, stop_field, "swing", p["swing_side"])
        for idx, label in enumerate(("a", "b", "c")):
            for field, name in ((HIGH, "high"), (LOW, "low")):
                record_price(snapshot, f"gap_{label}_{name}",
                             gap.formation_prices[idx, field], gap.formation_rounded[idx, field])
        for idx, checked in enumerate(checked_gaps[:-1]):
            name = f"newer_gap_{idx}"
            snapshot[f"{name}_formed_at"] = str(checked.formed_at)
            record_price(snapshot, f"{name}_lower", checked.lower, checked.lower_r)
            record_price(snapshot, f"{name}_upper", checked.upper, checked.upper_r)
        record_price(snapshot, "gap_lower", gap.lower, gap.lower_r)
        record_price(snapshot, "gap_upper", gap.upper, gap.upper_r)
        record_price(snapshot, "pattern_extreme", pattern[extreme], pattern_r[extreme])
        record_price(snapshot, "entry", price, price_r)
        record_price(snapshot, "stop", stop, stop_r)
        record_price(snapshot, "target", target.price, target.rounded)
        snapshot["target_kind"] = target.kind
        snapshot["target_start"] = str(target.starts_at)

        # [E4] [P1] 提交回撤單與相對倉位，止盈及止損在提交時固定。
        instruction = PlaceOrder(
            kind="limit", direction="long" if direction == 1 else "short", price=float(price),
            stop=float(stop), target=float(target.price), size_factor=p["size_factor"],
            expire_at=expires, indicators=snapshot,
        )
        self.pending = Pending(key, daily.ends[-1], target.rounded, snapshot)  # [X4]
        self.used_gaps.add(key)  # [D8] 提交後永久記為已使用。
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
