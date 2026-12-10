"""SMC 五步法。按已收盤的 M1、M5、M15 逐根維護狀態。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_span": 2,
    "fvg_bars": 3,
    "utc_offset": -5,
    "asia_start": 1200,
    "asia_end": 0,
    "london_start": 150,
    "london_end": 270,
    "ny_start": 450,
    "ny_end": 600,
    "stop_buffer": 0.1,
    "position_fraction": 1.0,
}
RANGES = {'swing_span': (1, 4), 'asia_start': (1170, 1230), 'asia_end': (0, 30), 'london_start': (90, 150), 'london_end': (270, 330), 'ny_start': (390, 450), 'ny_end': (570, 630), 'stop_buffer': (0.1, 0.5), 'position_fraction': (0.5, 1.0)}

M5 = "M5"
M15 = "M15"
MINUTE = np.timedelta64(1, "m")
MINUTE_NS = int(MINUTE / np.timedelta64(1, "ns"))
HOUR_MINUTES = int(np.timedelta64(1, "h") / MINUTE)
DAY_MINUTES = int(np.timedelta64(1, "D") / MINUTE)
POINT_VALUE = float("0.0001")
REGION_PRIORITY = {"order_block": 0, "fvg": -1, "inverted_fvg": -2}


@dataclass(slots=True)
class Bar:
    opens_at: int
    closes_at: int
    high: float
    low: float
    close: float
    high_r: float
    low_r: float
    close_r: float
    open_px: float | None = None
    open_r: float | None = None
    bid_close: float | None = None
    ask_close: float | None = None


@dataclass(slots=True)
class Swing:
    bar: Bar
    left: Bar
    right: Bar
    px: float
    px_r: float


@dataclass(slots=True)
class Break:
    direction: int
    switched: bool
    reference: Swing
    previous: Bar
    current: Bar


@dataclass(slots=True)
class Sweep:
    previous: Bar
    current: Bar
    asia_px: tuple[float, float]
    bias: Break


@dataclass(slots=True)
class Confirmation:
    window: tuple[int, int]
    shift: Break
    sweep: Sweep


@dataclass(slots=True)
class Region:
    direction: int
    kind: str
    lower: float
    upper: float
    lower_r: float
    upper_r: float
    formed: Bar
    setup: tuple[Bar, Bar] | tuple[Break, Bar] | tuple["Region", Bar]
    stop: float
    stop_r: float
    entry: float
    entry_r: float
    rank: tuple
    active: bool = True


def new_bars(ctx, timeframe, length, last_close):
    # [D1] 只轉換窗口中尚未處理的已收盤 K 線。
    frame = ctx.bars(timeframe, length)
    if len(frame) == 0:
        return []
    closes_at = frame["close_time"].to_numpy(dtype="datetime64[ns]").view(np.int64)
    start = 0 if last_close is None else closes_at.searchsorted(last_close, side="right")
    if start == len(frame):
        return []
    opens_at = frame["open_time"].to_numpy(dtype="datetime64[ns]").view(np.int64)[start:]
    bid_close = frame["bid_close"].to_numpy()[start:]
    ask_close = frame["ask_close"].to_numpy()[start:]
    mid_close = (bid_close + ask_close) * 0.5
    high = (frame["bid_high"].to_numpy()[start:] + frame["ask_high"].to_numpy()[start:]) * 0.5
    low = (frame["bid_low"].to_numpy()[start:] + frame["ask_low"].to_numpy()[start:]) * 0.5
    mid_open = None
    if timeframe == M5:
        mid_open = (frame["bid_open"].to_numpy()[start:] + frame["ask_open"].to_numpy()[start:]) * 0.5
    round_px = ctx.round_price
    result = []
    for index, close_ns in enumerate(closes_at[start:]):
        high_px = float(high[index])
        low_px = float(low[index])
        close_px = float(mid_close[index])
        candle = Bar(int(opens_at[index]), int(close_ns), high_px, low_px, close_px,
                     round_px(high_px), round_px(low_px), round_px(close_px))
        if mid_open is not None:
            candle.open_px = float(mid_open[index])
            candle.open_r = round_px(candle.open_px)
        if timeframe == "M1":
            candle.bid_close = float(bid_close[index])
            candle.ask_close = float(ask_close[index])
        result.append(candle)
    return result


class Structure:
    def __init__(self, span):
        self.span = span
        self.width = span * 2 + 1
        self.recent = []
        self.high_ref = None
        self.low_ref = None
        self.direction = 0
        self.last_break = None
        self.last_close = None

    def advance(self, bar):
        # [D3] 先比較舊參考點，本根確認的新波段從下一根才可用。
        event = None
        if self.recent:
            previous = self.recent[-1]
            high_ref = self.high_ref
            low_ref = self.low_ref
            if high_ref is not None and previous.close_r <= high_ref.px_r < bar.close_r:
                event = Break(1, self.direction == -1, high_ref, previous, bar)
                self.high_ref = None
            elif low_ref is not None and previous.close_r >= low_ref.px_r > bar.close_r:
                event = Break(-1, self.direction == 1, low_ref, previous, bar)
                self.low_ref = None
            if event is not None:
                self.direction = event.direction
                self.last_break = event

        # [D2] 保留固定長度的左右窗口，並記下候選根與兩側比較所用極值。
        self.recent.append(bar)
        self.last_close = bar.closes_at
        if len(self.recent) < self.width:
            return event, None, None
        span = self.span
        candidate = self.recent[span]
        left = self.recent[:span]
        right = self.recent[span + 1:]
        left_high = max(left, key=high_key)
        right_high = max(right, key=high_key)
        left_low = min(left, key=low_key)
        right_low = min(right, key=low_key)
        high_swing = low_swing = None
        if candidate.high_r > max(left_high.high_r, right_high.high_r):
            high_swing = Swing(candidate, left_high, right_high, candidate.high, candidate.high_r)
            self.high_ref = high_swing
        if candidate.low_r < min(left_low.low_r, right_low.low_r):
            low_swing = Swing(candidate, left_low, right_low, candidate.low, candidate.low_r)
            self.low_ref = low_swing
        del self.recent[0]
        return event, high_swing, low_swing


def high_key(bar):
    return bar.high_r


def low_key(bar):
    return bar.low_r


def lower_bound(entries, key):
    """第一個排序鍵不小於 key 的位置。"""
    first, end = 0, len(entries)
    while first < end:
        middle = (first + end) // 2
        if entries[middle][0] < key:
            first = middle + 1
        else:
            end = middle
    return first


def queue_push(queue, entry):
    """按失效邊界維護最小堆積。"""
    index = len(queue)
    queue.append(entry)
    while index > 0:
        parent = (index - 1) // 2
        if queue[parent] <= entry:
            break
        queue[index] = queue[parent]
        index = parent
    queue[index] = entry


def queue_pop(queue):
    head = queue[0]
    last = queue.pop()
    if not queue:
        return head
    index = 0
    child = 1
    while child < len(queue):
        sibling = child + 1
        if sibling < len(queue) and queue[sibling] < queue[child]:
            child = sibling
        if last <= queue[child]:
            break
        queue[index] = queue[child]
        index = child
        child = index * 2 + 1
    queue[index] = last
    return head


def record_price(snapshot, key, value, rounded):
    snapshot[key] = value
    snapshot[f"{key}_r"] = rounded


def record_close(snapshot, key, current, previous):
    record_price(snapshot, f"{key}_close", current.close, current.close_r)
    record_price(snapshot, f"{key}_close_prev", previous.close, previous.close_r)


def record_swing(snapshot, key, swing, direction):
    record_price(snapshot, key, swing.px, swing.px_r)
    snapshot[f"{key}_time_ns"] = swing.bar.opens_at
    if direction == 1:
        record_price(snapshot, f"{key}_left_high", swing.left.high, swing.left.high_r)
        record_price(snapshot, f"{key}_right_high", swing.right.high, swing.right.high_r)
    else:
        record_price(snapshot, f"{key}_left_low", swing.left.low, swing.left.low_r)
        record_price(snapshot, f"{key}_right_low", swing.right.low, swing.right.low_r)


def record_break(snapshot, key, event):
    snapshot[f"{key}_time_ns"] = event.current.closes_at
    record_close(snapshot, key, event.current, event.previous)
    record_swing(snapshot, f"{key}_reference", event.reference, event.direction)


def record_region(snapshot, region):
    snapshot["region_kind"] = region.kind
    snapshot["region_time_ns"] = region.formed.closes_at
    record_price(snapshot, "region_lower", region.lower, region.lower_r)
    record_price(snapshot, "region_upper", region.upper, region.upper_r)
    original = region
    if region.kind == "inverted_fvg":
        original, previous = region.setup
        snapshot["original_fvg_time_ns"] = original.formed.closes_at
        record_close(snapshot, "inversion", region.formed, previous)
    if original.kind == "fvg":
        first, previous = original.setup
        third = original.formed
        if original.direction == 1:
            record_price(snapshot, "fvg_first_high", first.high, first.high_r)
            record_price(snapshot, "fvg_third_low", third.low, third.low_r)
            record_price(snapshot, "fvg_third_low_prev", previous.low, previous.low_r)
        else:
            record_price(snapshot, "fvg_first_low", first.low, first.low_r)
            record_price(snapshot, "fvg_third_high", third.high, third.high_r)
            record_price(snapshot, "fvg_third_high_prev", previous.high, previous.high_r)
    else:
        event, opposite = original.setup
        record_break(snapshot, "order_block_break", event)
        record_price(snapshot, "opposite_open", opposite.open_px, opposite.open_r)
        record_price(snapshot, "opposite_close", opposite.close, opposite.close_r)


class Strategy:
    title = "SMC 五步法"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif (isinstance(value, (bool, np.bool_, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            if isinstance(value, bool):
                values[name] = value
            elif isinstance(lower, int) and isinstance(upper, int):
                if not isinstance(value, (int, np.integer)):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        span = values["swing_span"]
        self.m1 = Structure(span)
        self.m5 = Structure(span)
        self.m15 = Structure(span)
        self.fvg_bars = DEFAULTS["fvg_bars"]
        self.m5_length = max(self.m5.width, self.fvg_bars)
        self.m5_interval = int(M5[1:]) * MINUTE_NS
        self.m15_interval = int(M15[1:]) * MINUTE_NS
        self.m5_bucket = None
        self.m15_bucket = None
        self.utc_offset = DEFAULTS["utc_offset"] * HOUR_MINUTES
        self.asia_start = values["asia_start"]
        self.asia_end = values["asia_end"]
        self.windows = ((values["london_start"], values["london_end"]),
                        (values["ny_start"], values["ny_end"]))
        self.stop_distance = values["stop_buffer"] * POINT_VALUE
        self.position_fraction = values["position_fraction"]
        self.local_date = None
        self.asia_ranges = {}
        self.sweep_window = None
        self.sweeps = {}
        self.confirmation = None
        self.selection = []
        self.pending_region = None
        self.fvg_window = []
        self.last_bear = None
        self.last_bull = None
        self.target_highs = []
        self.target_lows = []
        self.region_queues = {1: [], -1: []}
        self.region_count = 0
        self.region_window = None
        self.recent_regions = []

    def local_clock(self, time_ns):
        return divmod(time_ns // MINUTE_NS + self.utc_offset, DAY_MINUTES)

    def window_at(self, local_date, minute):
        # [F1] [F2] 同日的兩個窗口以各自的終點區別，含起點、排除終點。
        for start, end in self.windows:
            if start <= minute < end:
                return local_date, end
        return None

    def advance_asia(self, bar, local_date, minute):
        # [D4] 各區間必須看到恰好在起點開盤的 M1，之後缺檔不影響累積。
        if local_date != self.local_date:
            self.local_date = local_date
            self.asia_ranges = {day: prices for day, prices in self.asia_ranges.items() if day >= local_date}
        if minute >= self.asia_start:
            asia_date = local_date + 1
        elif minute < self.asia_end:
            asia_date = local_date
        else:
            return
        if asia_date not in self.asia_ranges:
            if bar.opens_at % MINUTE_NS == 0 and local_date < asia_date and minute == self.asia_start:
                self.asia_ranges[asia_date] = ((bar.high, bar.high_r), (bar.low, bar.low_r))
            else:
                self.asia_ranges[asia_date] = None
        elif self.asia_ranges[asia_date] is not None:
            asia_high, asia_low = self.asia_ranges[asia_date]
            high = (bar.high, bar.high_r)
            low = (bar.low, bar.low_r)
            self.asia_ranges[asia_date] = (max(asia_high, high, key=rounded_then_raw),
                                          min(asia_low, low, key=rounded_then_raw))

    def record_sweep(self, bar, previous, local_date, window):
        # [D5] 以本根開盤時間歸屬窗口，以本根收盤時間排序清掃。
        if window is None or previous is None:
            return
        prices = self.asia_ranges.get(local_date)
        if prices is None:
            return
        asia_high, asia_low = prices
        swept_low = previous.close_r >= asia_low[1] > bar.low_r
        swept_high = previous.close_r <= asia_high[1] < bar.high_r
        # [E2] [E3] 只保存該側可供順 M15 方向確認的清掃。
        bias = self.m15.last_break
        if swept_low and self.m15.direction == 1:
            self.sweeps[1] = Sweep(previous, bar, asia_low, bias)
        if swept_high and self.m15.direction == -1:
            self.sweeps[-1] = Sweep(previous, bar, asia_high, bias)

    def advance_m15(self, bar):
        # [X2] 未被突破的高點按形成次序必然不升，低點必然不降。
        # 較新的候選極值若先越過舊價位，舊價位已在候選根收盤時移除。
        while self.target_highs and self.target_highs[-1].px_r < bar.high_r:
            self.target_highs.pop()
        while self.target_lows and self.target_lows[-1].px_r > bar.low_r:
            self.target_lows.pop()
        _, high, low = self.m15.advance(bar)
        if high is not None:
            self.target_highs.append(high)
        if low is not None:
            self.target_lows.append(low)
        if self.confirmation is not None and self.m15.direction != self.confirmation.shift.direction:
            self.clear_confirmation()  # [E7]

    def add_region(self, ctx, direction, kind, lower, upper, lower_r, upper_r, formed, setup):
        # [S1] [S2] [S3] 以區域外緣的原值計算止損。
        if direction == 1:
            stop = lower - self.stop_distance
            entry, entry_r = upper, upper_r
            invalidation = -lower_r
        else:
            stop = upper + self.stop_distance
            entry, entry_r = lower, lower_r
            invalidation = upper_r
        original_time = setup[0].formed.closes_at if kind == "inverted_fvg" else formed.closes_at
        # [E6] 同方向下，選最接近報價的價格等同選可用的最大有向價格。
        rank = (direction * entry_r, formed.closes_at, REGION_PRIORITY[kind], original_time)
        region = Region(direction, kind, lower, upper, lower_r, upper_r, formed, setup,
                        stop, ctx.round_price(stop), entry, entry_r, rank)
        self.region_count += 1
        queue_push(self.region_queues[direction], (invalidation, self.region_count, region))
        window = self.window_at(*self.local_clock(formed.closes_at))
        if window is not None:
            if window != self.region_window:
                self.region_window = window
                self.recent_regions.clear()
            self.recent_regions.append(region)
            if (self.confirmation is not None and window == self.confirmation.window
                    and self.region_matches(region, self.confirmation)):
                index = lower_bound(self.selection, rank)
                self.selection.insert(index, (rank, region))

    def advance_m5(self, ctx, bar):
        previous = self.m5.recent[-1] if self.m5.recent else None
        # [D6] [D7] 先使舊區域失效，再登記本根形成的區域。
        inversions = []
        for direction, queue in self.region_queues.items():
            boundary = -direction * bar.close_r
            while queue and queue[0][0] < boundary:
                _, _, region = queue_pop(queue)
                region.active = False
                if region.kind == "fvg":
                    inversions.append(region)
        for region in inversions:
            self.add_region(ctx, -region.direction, "inverted_fvg", region.lower, region.upper,
                            region.lower_r, region.upper_r, bar, (region, previous))

        # [D6] 缺口窗口的每對相鄰 K 線都須時間首尾相接。
        if self.fvg_window and self.fvg_window[-1].closes_at != bar.opens_at:
            self.fvg_window.clear()
        self.fvg_window.append(bar)
        if len(self.fvg_window) == self.fvg_bars:
            first = self.fvg_window[0]
            if bar.low_r > first.high_r:
                self.add_region(ctx, 1, "fvg", first.high, bar.low, first.high_r, bar.low_r,
                                bar, (first, previous))
            elif bar.high_r < first.low_r:
                self.add_region(ctx, -1, "fvg", bar.high, first.low, bar.high_r, first.low_r,
                                bar, (first, previous))
            del self.fvg_window[0]

        # [D7] 本根破壞只能採用破壞之前、且不早於波段候選根的反向 K 線。
        event, _, _ = self.m5.advance(bar)
        if event is not None:
            opposite = self.last_bear if event.direction == 1 else self.last_bull
            if opposite is not None and opposite.opens_at >= event.reference.bar.opens_at:
                self.add_region(ctx, event.direction, "order_block", opposite.low, opposite.high,
                                opposite.low_r, opposite.high_r, bar, (event, opposite))
        if bar.close_r < bar.open_r:
            self.last_bear = bar
        elif bar.close_r > bar.open_r:
            self.last_bull = bar

    def clear_confirmation(self):
        self.confirmation = None
        self.selection.clear()

    def region_matches(self, region, confirmation):
        # [E4] [E6] 區域必須仍有效、與確認同向、形成不早於該次清掃。
        direction = confirmation.shift.direction
        return (region.active and region.direction == direction
                and region.formed.closes_at >= confirmation.sweep.current.closes_at
                and direction * region.stop_r < direction * region.entry_r)  # [S3]

    def advance_m1(self, bar, can_confirm):
        previous = self.m1.recent[-1] if self.m1.recent else None
        shift, _, _ = self.m1.advance(bar)
        local_date, minute = self.local_clock(bar.opens_at)
        self.advance_asia(bar, local_date, minute)
        sweep_window = self.window_at(local_date, minute)
        if sweep_window != self.sweep_window:
            self.sweep_window = sweep_window
            self.sweeps.clear()
        close_date, close_minute = self.local_clock(bar.closes_at)
        window = self.window_at(close_date, close_minute)

        confirmation = self.confirmation
        if confirmation is not None:
            direction = confirmation.shift.direction
            if window != confirmation.window or self.m1.direction != direction or self.m15.direction != direction:
                self.clear_confirmation()  # [E7]

        # [E1] [E2] [E3] [F2] [F3] 先用已存在的清掃確認，再記本根清掃。
        if can_confirm and window is not None and window == sweep_window and shift is not None and shift.switched:
            sweep = self.sweeps.get(shift.direction)
            if shift.direction == self.m15.direction and sweep is not None and sweep.current.closes_at < bar.closes_at:
                self.confirmation = Confirmation(window, shift, sweep)
                self.selection.clear()
                if window == self.region_window:
                    self.selection = sorted(
                        ((region.rank, region) for region in self.recent_regions
                         if self.region_matches(region, self.confirmation)),
                        key=rank_key,
                    )
        self.record_sweep(bar, previous, local_date, sweep_window)

    def nearest_target(self, targets, entry_r, direction):
        # [X1] [X2] 有向價格由大至小；同價選最後插入、候選時間最近的一筆。
        first, end = 0, len(targets)
        boundary = direction * entry_r
        while first < end:
            middle = (first + end) // 2
            if direction * targets[middle].px_r > boundary:
                first = middle + 1
            else:
                end = middle
        return targets[first - 1]

    def place_entry(self, ctx, bar, previous, confirmation):
        # [E6] [X2] 同時限制報價側與目標側，再依價格、形成時間和區域類型選取。
        direction = confirmation.shift.direction
        targets = self.target_highs if direction == 1 else self.target_lows
        if not targets or not self.selection:
            return None
        quote = bar.ask_close if direction == 1 else bar.bid_close
        quote_r = ctx.round_price(quote)
        limit = min(direction * quote_r, direction * targets[0].px_r)
        candidate = lower_bound(self.selection, (limit,)) - 1
        while candidate >= 0 and not self.selection[candidate][1].active:
            self.selection.pop(candidate)
            candidate -= 1
        if candidate < 0:
            return None
        _, region = self.selection[candidate]
        target = self.nearest_target(targets, region.entry_r, direction)

        # [F2] [E7] expire_at 含在窗口終點收盤的最後一根 M1。
        _, minute = self.local_clock(bar.closes_at)
        expiry = ctx.now + (confirmation.window[1] - minute) * MINUTE
        snapshot = self.entry_snapshot(ctx, bar, previous, confirmation, region, target, targets[0], quote, quote_r)
        command = PlaceOrder(  # [E5] [P1] [S3] [X2] [X3]
            kind="limit", direction="long" if direction == 1 else "short",
            price=region.entry, stop=region.stop, target=target.px,
            size_factor=self.position_fraction, expire_at=expiry, indicators=snapshot,
        )
        # [E7] 送單即用完確認及其清掃，保留確認之後發生的清掃。
        sweep = self.sweeps.get(direction)
        if sweep is not None and sweep.current.closes_at <= confirmation.sweep.current.closes_at:
            del self.sweeps[direction]
        self.pending_region = region
        self.clear_confirmation()
        return command

    def entry_snapshot(self, ctx, bar, previous, confirmation, region, target, outer_target, quote, quote_r):
        snapshot = {}
        direction = region.direction
        record_close(snapshot, "m1", bar, previous)
        record_price(snapshot, "entry_quote", quote, quote_r)
        prev_quote = previous.ask_close if direction == 1 else previous.bid_close
        record_price(snapshot, "entry_quote_prev", prev_quote, ctx.round_price(prev_quote))
        record_price(snapshot, "entry_price", region.entry, region.entry_r)
        record_price(snapshot, "stop", region.stop, region.stop_r)
        record_swing(snapshot, "target", target, direction)
        record_price(snapshot, "outer_target", outer_target.px, outer_target.px_r)
        current_m15, previous_m15 = self.m15.recent[-1], self.m15.recent[-2]
        if direction == 1:
            record_price(snapshot, "m15_high", current_m15.high, current_m15.high_r)
            record_price(snapshot, "m15_high_prev", previous_m15.high, previous_m15.high_r)
        else:
            record_price(snapshot, "m15_low", current_m15.low, current_m15.low_r)
            record_price(snapshot, "m15_low_prev", previous_m15.low, previous_m15.low_r)
        record_close(snapshot, "m5", self.m5.recent[-1], self.m5.recent[-2])

        record_break(snapshot, "m1_shift", confirmation.shift)
        record_break(snapshot, "m15_bias", self.m15.last_break)
        sweep = confirmation.sweep
        record_break(snapshot, "sweep_m15_bias", sweep.bias)
        snapshot["sweep_time_ns"] = sweep.current.closes_at
        record_close(snapshot, "sweep", sweep.current, sweep.previous)
        record_price(snapshot, "asia_reference", *sweep.asia_px)
        if direction == 1:
            record_price(snapshot, "sweep_low", sweep.current.low, sweep.current.low_r)
            record_price(snapshot, "sweep_low_prev", sweep.previous.low, sweep.previous.low_r)
        else:
            record_price(snapshot, "sweep_high", sweep.current.high, sweep.current.high_r)
            record_price(snapshot, "sweep_high_prev", sweep.previous.high, sweep.previous.high_r)
        record_region(snapshot, region)
        return snapshot

    def on_bar(self, ctx):
        # [D1] 較高週期只在跨越其收盤邊界時讀取，缺檔後也補入新收盤的 K 線。
        now_ns = ctx.now.value
        m5_bucket = now_ns // self.m5_interval
        m15_bucket = now_ns // self.m15_interval
        bars_m5 = bars_m15 = ()
        if m5_bucket != self.m5_bucket:
            bars_m5 = new_bars(ctx, M5, self.m5_length, self.m5.last_close)
            self.m5_bucket = m5_bucket
        if m15_bucket != self.m15_bucket:
            bars_m15 = new_bars(ctx, M15, self.m15.width, self.m15.last_close)
            self.m15_bucket = m15_bucket
        previous = self.m1.recent[-1] if self.m1.recent else None
        bars_m1 = new_bars(ctx, "M1", self.m1.width, self.m1.last_close)
        order = ctx.order
        is_flat = ctx.position is None and order is None  # [F2] [X3]
        next_m5 = next_m15 = 0
        for bar in bars_m1:
            # [D1] 初始化也依收盤時刻推進，兩個較高週期都先於同時收盤的 M1。
            while next_m15 < len(bars_m15) and bars_m15[next_m15].closes_at <= bar.closes_at:
                self.advance_m15(bars_m15[next_m15])
                next_m15 += 1
            while next_m5 < len(bars_m5) and bars_m5[next_m5].closes_at <= bar.closes_at:
                self.advance_m5(ctx, bars_m5[next_m5])
                next_m5 += 1
            self.advance_m1(bar, is_flat)

        if order is not None:
            # [E7] 掛單仍存在時，檢查原區域及最新 M15 方向。
            if self.pending_region is not None and not self.pending_region.active:
                return CancelOrder("入場區域失效")
            direction = 1 if order.direction == "long" else -1
            if self.m15.direction != direction:
                return CancelOrder("M15 方向不符")
            return None
        self.pending_region = None
        if is_flat and self.confirmation is not None and bars_m1:
            if len(bars_m1) > 1:
                previous = bars_m1[-2]
            return self.place_entry(ctx, bars_m1[-1], previous, self.confirmation)
        return None


def rounded_then_raw(value):
    return value[1], value[0]


def rank_key(entry):
    return entry[0]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
