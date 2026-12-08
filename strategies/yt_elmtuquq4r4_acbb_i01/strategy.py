"""日線 1–2–3 突破回踩與 H4 反擊波段策略。"""

from dataclasses import dataclass

from numpy import datetime64

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "swing_side": 2,
    "wick_ratio": 2.0,
    "reaction_run": 3,
    "stop_buffer": 0.1,
    "first_target_r": 1.4,
    "target_days": 60,
    "final_target_r": 3.0,
    "first_exit_fraction": 0.5,
    "min_split_lots": 0.02,
}

RANGES = {'swing_side': (1, 3), 'wick_ratio': (1.5, 3.0), 'reaction_run': (2, 4), 'stop_buffer': (0.1, 2.0), 'first_target_r': (1.2, 1.8), 'target_days': (40, 90), 'final_target_r': (2.5, 4.0), 'first_exit_fraction': (0.5, 0.7), 'min_split_lots': (0.02, 0.02)}

POINT_PRICE = float("0.01")  # [S2] XAUUSD 的點值
THREE_SWINGS = 2 + 1
FIVE_SWINGS = 2 + 2 + 1


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    open_time: datetime64
    close_time: datetime64
    open_px: Price
    high: Price
    low: Price
    close_px: Price


@dataclass
class Swing:
    kind: int
    bar: Bar
    price: Price
    range_extreme: Price


@dataclass
class Candidate:
    direction: int
    breakout_time: datetime64
    breakout: Price
    lower: Price
    upper: Price
    daily_snapshot: dict
    first_touch: Bar | None = None
    used: bool = False


@dataclass(frozen=True)
class EntryPlan:
    stop: Price
    breakout: Price
    daily_swings: tuple[Swing, ...]


@dataclass
class Targets:
    first: Price
    final: Price
    snapshot: dict
    first_sent: bool = False


def as_price(value, round_price):
    raw = float(value)
    return Price(raw, round_price(raw))


def mid_bars(frame, close_times, start, round_price):
    # [D1] 保留中間價原值，供區域、影線和止損計算。
    openings = frame["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
    columns = (
        (frame[f"bid_{field}"].to_numpy()[start:] + frame[f"ask_{field}"].to_numpy()[start:]) / 2
        for field in ("open", "high", "low", "close")
    )
    for start_time, end_time, *values in zip(openings, close_times[start:], *columns):
        yield Bar(start_time, end_time, *(as_price(value, round_price) for value in values))


def record_price(snapshot, key, price):
    snapshot[key] = price.raw
    snapshot[f"{key}_r"] = price.rounded


def record_bar(snapshot, bar, suffix=""):
    record_price(snapshot, f"open{suffix}", bar.open_px)
    record_price(snapshot, f"high{suffix}", bar.high)
    record_price(snapshot, f"low{suffix}", bar.low)
    record_price(snapshot, f"close{suffix}", bar.close_px)


def record_swings(snapshot, prefix, swings):
    for index, swing in enumerate(swings, start=1):
        key = f"{prefix}_{index}"
        record_price(snapshot, key, swing.price)
        snapshot[f"{key}_time"] = str(swing.bar.open_time)


def record_swing_window(snapshot, prefix, window, side):
    # [D2] 以距中心根的根數標示擺點判定中的高低價。
    if len(window) == side * 2 + 1:
        for index, bar in enumerate(window):
            offset = index - side
            record_price(snapshot, f"{prefix}_high_{offset}", bar.high)
            record_price(snapshot, f"{prefix}_low_{offset}", bar.low)


def confirmed_swing(window, side):
    # [D2] 中心根兩側各有 side 根已收盤 K 線。
    if len(window) < side * 2 + 1:
        return None
    center = window[side]
    neighbors = window[:side] + window[side + 1:]
    is_high = all(center.high.rounded > bar.high.rounded for bar in neighbors)
    is_low = all(center.low.rounded < bar.low.rounded for bar in neighbors)
    if is_high == is_low:
        return None
    kind, price = (1, center.high) if is_high else (-1, center.low)
    return Swing(kind, center, price, price)


def merge_swing(swings, new, capacity):
    # [D2] 同類且更極端才替換，取整相等保留先確認者。
    if swings and swings[-1].kind == new.kind:
        old = swings[-1]
        if new.kind * new.price.rounded > old.kind * old.price.rounded:
            swings[-1] = new
        return old.price
    swings.append(new)
    if len(swings) > capacity:
        del swings[0]
    return None


def structural_extreme(bars, kind):
    if kind == 1:
        return max((bar.high for bar in bars), key=lambda price: price.raw)
    return min((bar.low for bar in bars), key=lambda price: price.raw)


def body_edge(bar, upper):
    bound = max if upper else min
    return bound(bar.open_px, bar.close_px, key=lambda price: price.raw)


def overlaps(low, high, candidate):
    return low.rounded <= candidate.upper.rounded and high.rounded >= candidate.lower.rounded


class Strategy:
    title = "日線 1–2–3 突破回踩與 H4 反擊波段策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            bounds = RANGES.get(name)
            if bounds is None or bounds[0] == bounds[1]:
                if (not isinstance(value, type(default))
                        or isinstance(value, bool) != isinstance(default, bool)
                        or value != default):
                    raise ValueError(f"{name} 的固定值為 {default}")
                values[name] = default
                continue

            lower, upper = bounds
            if isinstance(default, bool):
                param_type, allowed_types = bool, (bool,)
            elif type(lower) is int and type(upper) is int:
                param_type, allowed_types = int, (int,)
            else:
                param_type, allowed_types = float, (int, float)
            if (not isinstance(value, allowed_types)
                    or (param_type is not bool and isinstance(value, bool))):
                raise ValueError(f"{name} 的參數型別不符")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 到 {upper} 之間")
            values[name] = param_type(value)

        self.params = values
        self.side = values["swing_side"]
        self.swing_window = self.side * 2 + 1
        self.reaction_window = values["reaction_run"] + 2
        self.h4_lookback = max(self.swing_window, self.reaction_window)
        self.daily_lookback = values["target_days"] + self.side
        self.daily_last = None
        self.daily_index = -1
        self.daily_bars = []
        self.daily_swings = []
        self.daily_raw_swings = []
        self.registered_breakouts = set()
        self.candidate = None
        self.h4_last = None
        self.h4_bars = []
        self.h4_swings = []
        self.entry_plan = None
        self.targets = None

    def on_bar(self, ctx):
        frame = ctx.bars("H4", self.h4_lookback)
        if not len(frame):
            return None
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.h4_last is None else times.searchsorted(self.h4_last, side="right")
        if start == len(times):
            return None

        self.advance_daily(ctx)  # [D4]
        position = ctx.position
        current = times[-1]
        exit_signal = self.exit_signal(ctx, frame, current, position)  # [X4]
        self.h4_last = current
        for bar in mid_bars(frame, times, start, ctx.round_price):
            self.h4_bars.append(bar)
            if len(self.h4_bars) > self.h4_lookback:
                del self.h4_bars[0]
            prior_swings, merge_level = self.advance_candidate(bar)

        if exit_signal is not None:
            return exit_signal  # [F4]
        candidate = self.candidate
        if (position is not None or ctx.order is not None
                or candidate is None or candidate.first_touch is None or candidate.used):  # [F1] [F2] [F3] [F4]
            return None

        snapshot = dict(candidate.daily_snapshot)
        snapshot["swing_method"] = "strict_two_sided"
        record_bar(snapshot, self.h4_bars[-1])
        record_bar(snapshot, self.h4_bars[-2], "_prev")
        record_swing_window(snapshot, "h4_confirm", self.h4_bars[-self.swing_window:], self.side)
        if merge_level is not None:
            record_price(snapshot, "h4_merge_previous_swing", merge_level)
        record_price(snapshot, "zone_lower", candidate.lower)
        record_price(snapshot, "zone_upper", candidate.upper)
        record_bar(snapshot, candidate.first_touch, "_first_touch")  # [F1]
        snapshot["first_touch_time"] = str(candidate.first_touch.open_time)
        shape = self.entry_shape(candidate, prior_swings, snapshot, ctx.round_price)  # [E1] [E2]
        if shape is None:
            return None

        name, shape_start, extreme = shape
        # [S1] [S2] 形態區間原值外移，止損隨開倉送出並沿用至全平。
        direction = candidate.direction
        stop = as_price(extreme.raw - direction * (self.params["stop_buffer"] * POINT_PRICE), ctx.round_price)
        snapshot["shape"] = name
        snapshot["shape_start_time"] = str(shape_start.open_time)
        record_price(snapshot, "structure_extreme", extreme)
        record_price(snapshot, "initial_stop", stop)
        daily_swings = tuple(swing for _, swing in self.daily_raw_swings if swing.kind == direction)
        self.entry_plan = EntryPlan(stop, candidate.breakout, daily_swings)  # [X3]
        candidate.used = True  # [F4]
        return Open("long" if direction == 1 else "short", stop=stop.raw, indicators=snapshot,
                    size_factor=1)  # [E3] [P1]

    def advance_daily(self, ctx):
        frame = ctx.bars("D1", self.daily_lookback)
        if not len(frame):
            return
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.daily_last is None else times.searchsorted(self.daily_last, side="right")
        if start == len(times):
            return

        initializing = self.h4_last is None  # [D4]
        for bar in mid_bars(frame, times, start, ctx.round_price):
            self.daily_index += 1
            self.daily_bars.append(bar)
            if len(self.daily_bars) > self.swing_window:
                del self.daily_bars[0]
            swing = confirmed_swing(self.daily_bars, self.side)
            merge_level = None
            if swing is not None:
                self.daily_raw_swings.append((self.daily_index - self.side, swing))  # [X3]
                merge_level = merge_swing(self.daily_swings, swing, THREE_SWINGS)  # [D2]
            if not initializing:
                self.register_daily_breakout(merge_level)  # [D4]
        self.daily_last = times[-1]
        earliest = self.daily_index - self.params["target_days"] + 1
        while self.daily_raw_swings and self.daily_raw_swings[0][0] < earliest:  # [X3]
            del self.daily_raw_swings[0]

    def register_daily_breakout(self, merge_level):
        if len(self.daily_swings) < THREE_SWINGS:
            return
        first, middle, last = self.daily_swings
        direction = middle.kind
        identity = (direction, middle.bar.open_time)
        if identity in self.registered_breakouts:
            return  # [D4]
        previous, current = self.daily_bars[-2:]
        level = middle.price.rounded * direction
        # [D3] [D4] 交替序列由 D2 保證，三點與當前及前根收盤按突破方向比較。
        if not (last.price.rounded * direction > first.price.rounded * direction
                and previous.close_px.rounded * direction <= level < current.close_px.rounded * direction):
            return

        # [D5] [D6] 區界由被突破擺點的中心根決定，登記後鎖定。
        if direction == 1:
            lower, upper = body_edge(middle.bar, upper=True), middle.bar.high
        else:
            lower, upper = middle.bar.low, body_edge(middle.bar, upper=False)
        snapshot = {"breakout_time": str(current.close_time)}
        record_swings(snapshot, "daily_swing", self.daily_swings)
        record_swing_window(snapshot, "daily_confirm", self.daily_bars, self.side)
        if merge_level is not None:
            record_price(snapshot, "daily_merge_previous_swing", merge_level)
        record_bar(snapshot, middle.bar, "_breakout_swing")
        record_price(snapshot, "breakout_level", middle.price)
        record_price(snapshot, "daily_close", current.close_px)
        record_price(snapshot, "daily_close_prev", previous.close_px)
        self.candidate = Candidate(direction, current.close_time, middle.price, lower, upper, snapshot)
        self.registered_breakouts.add(identity)
        self.h4_swings.clear()

    def advance_candidate(self, bar):
        candidate = self.candidate
        if candidate is None or bar.open_time < candidate.breakout_time:  # [F1]
            return (), None
        direction = candidate.direction
        outside = candidate.lower if direction == 1 else candidate.upper
        if direction * bar.close_px.rounded < direction * outside.rounded:  # [F3]
            self.candidate = None
            self.h4_swings.clear()
            return (), None
        if candidate.first_touch is None and overlaps(bar.low, bar.high, candidate):  # [F1]
            candidate.first_touch = bar
        if candidate.first_touch is None:
            return (), None

        prior_swings = tuple(swing.bar.open_time for swing in self.h4_swings)
        for swing in self.h4_swings:  # [S2] 每個形態起點的結構極值只用新收盤根更新。
            edge = bar.high if swing.kind == 1 else bar.low
            if edge.raw * swing.kind > swing.range_extreme.raw * swing.kind:
                swing.range_extreme = edge

        window = self.h4_bars[-self.swing_window:]
        swing = confirmed_swing(window, self.side)  # [D2]
        if swing is not None and swing.bar.open_time >= candidate.first_touch.open_time:  # [D7]
            swing.range_extreme = structural_extreme(window[self.side:], swing.kind)
            return prior_swings, merge_swing(self.h4_swings, swing, FIVE_SWINGS)
        return prior_swings, None

    def wick_tests_zone(self, bar, candidate, snapshot, suffix, round_price):
        # [D7] 影線與門檻用原值計算，兩個距離分別取整後比較。
        direction = candidate.direction
        edge = body_edge(bar, upper=direction == -1)
        low, high = (bar.low, edge) if direction == 1 else (edge, bar.high)
        length = as_price(high.raw - low.raw, round_price)
        body = abs(bar.close_px.raw - bar.open_px.raw)
        threshold = as_price(body * self.params["wick_ratio"], round_price)
        record_price(snapshot, f"wick_low{suffix}", low)
        record_price(snapshot, f"wick_high{suffix}", high)
        record_price(snapshot, f"wick_length{suffix}", length)
        record_price(snapshot, f"wick_threshold{suffix}", threshold)
        return length.rounded >= threshold.rounded and overlaps(low, high, candidate)

    def reaction_shape(self, candidate, snapshot, round_price):
        # [D7] 連續同色組、反向測試及當根反包。
        bars = self.h4_bars[-self.reaction_window:]
        if len(bars) < self.reaction_window or bars[0].open_time < candidate.first_touch.open_time:
            return None
        run, counter, current = bars[:-2], bars[-2], bars[-1]
        direction = candidate.direction
        for index, bar in enumerate(run, start=1):
            record_bar(snapshot, bar, f"_reaction_{index}")
        if not (direction * counter.close_px.rounded < direction * counter.open_px.rounded
                and direction * current.close_px.rounded > direction * current.open_px.rounded
                and direction * current.open_px.rounded <= direction * counter.close_px.rounded
                and direction * current.close_px.rounded > direction * counter.open_px.rounded
                and all(direction * bar.close_px.rounded > direction * bar.open_px.rounded for bar in run)):
            return None
        run_extreme = structural_extreme(run, -direction)
        record_price(snapshot, "reaction_run_extreme", run_extreme)
        if direction * counter.close_px.rounded < direction * run_extreme.rounded:
            return None
        if not any(self.wick_tests_zone(bar, candidate, snapshot, f"_reaction_{index}", round_price)
                   for index, bar in enumerate(run, start=1)):
            return None
        return "reaction_engulfing", run[0], structural_extreme(bars, -direction)

    def neckline_shape(self, candidate, prior_swings, count, snapshot):
        # [D7] 最新連續擺點已過濾首次觸區時間，並依 D2 交替。
        if len(self.h4_swings) < count:
            return None
        swings = self.h4_swings[-count:]
        direction = candidate.direction
        if swings[0].kind != -direction:
            return None
        is_head_shoulders = count == FIVE_SWINGS
        name = "head_shoulders" if is_head_shoulders else "double_turn"
        record_swings(snapshot, name, swings)
        first, last = swings[0], swings[-1]
        if not (candidate.lower.rounded <= first.price.rounded <= candidate.upper.rounded
                and candidate.lower.rounded <= last.price.rounded <= candidate.upper.rounded):
            return None
        neckline = swings[1].price
        if is_head_shoulders:
            head = swings[2].price.rounded * direction
            if not (head < first.price.rounded * direction and head < last.price.rounded * direction):
                return None
            neckline = max((neckline, swings[-2].price), key=lambda price: direction * price.raw)

        record_price(snapshot, f"{name}_neckline", neckline)
        current_group = tuple(swing.bar.open_time for swing in swings)
        was_latest = current_group == prior_swings[-count:]
        snapshot[f"{name}_was_latest"] = was_latest
        previous, current = self.h4_bars[-2:]
        level = direction * neckline.rounded
        if direction * current.close_px.rounded <= level:
            return None
        if was_latest and direction * previous.close_px.rounded > level:
            return None
        return name, first.bar, first.range_extreme

    def entry_shape(self, candidate, prior_swings, snapshot, round_price):
        # [S2] 反包、頭肩、雙轉折、影線依序選取首個成立形態。
        shape = self.reaction_shape(candidate, snapshot, round_price)
        if shape is not None:
            return shape
        for count in (FIVE_SWINGS, THREE_SWINGS):
            shape = self.neckline_shape(candidate, prior_swings, count, snapshot)
            if shape is not None:
                return shape
        current = self.h4_bars[-1]
        direction = candidate.direction
        edge = candidate.upper if direction == 1 else candidate.lower
        if (direction * current.close_px.rounded > direction * current.open_px.rounded
                and direction * current.close_px.rounded > direction * edge.rounded
                and self.wick_tests_zone(current, candidate, snapshot, "", round_price)):  # [D7]
            return "wick_rejection", current, structural_extreme((current,), -direction)
        return None

    def fill_targets(self, position, direction, round_price):
        # [X1] [X2] [X3] 使用實際成交價和 E3 指令所帶的原始止損。
        plan = self.entry_plan
        entry = as_price(position.entry_price, round_price)
        risk = abs(entry.raw - plan.stop.raw)
        first = as_price(entry.raw + direction * self.params["first_target_r"] * risk, round_price)
        snapshot = {"target_basis": "initial_risk"}
        record_price(snapshot, "entry_price", entry)
        record_price(snapshot, "initial_stop", plan.stop)
        record_price(snapshot, "initial_risk", as_price(risk, round_price))
        record_price(snapshot, "breakout_level", plan.breakout)
        record_swings(snapshot, "daily_target_swing", plan.daily_swings)

        best = None
        for swing in plan.daily_swings:
            level = direction * swing.price.rounded
            if level > direction * first.rounded and level > direction * plan.breakout.rounded:
                # [X3] 凍結的擺點按中心時間遞增，取整同價時由較新者替換。
                if best is None or level <= direction * best.price.rounded:
                    best = swing
        if best is None:
            final = as_price(entry.raw + direction * self.params["final_target_r"] * risk, round_price)
        else:
            final = best.price
            snapshot["target_basis"] = "daily_swing"
            snapshot["target_swing_time"] = str(best.bar.open_time)
        record_price(snapshot, "first_target", first)
        record_price(snapshot, "final_target", final)
        return Targets(first, final, snapshot)

    def exit_signal(self, ctx, frame, close_time, position):
        # [X4] 引擎先結算止損，H4 只管理收盤時仍持有的倉位。
        if position is None:
            self.targets = None
            return None
        if close_time <= position.entry_time.to_datetime64():
            return None

        direction = 1 if position.direction == "long" else -1
        if self.targets is None:
            self.targets = self.fill_targets(position, direction, ctx.round_price)
        targets = self.targets
        quote_field = "bid_high" if direction == 1 else "ask_low"
        quotes = frame[quote_field].to_numpy()
        touch = as_price(quotes[-1], ctx.round_price)
        final_hit = direction * touch.rounded >= direction * targets.final.rounded
        first_hit = (not final_hit and not targets.first_sent
                     and direction * touch.rounded >= direction * targets.first.rounded)
        if not final_hit and not first_hit:
            return None

        snapshot = dict(targets.snapshot)
        record_price(snapshot, quote_field, touch)
        record_price(snapshot, f"{quote_field}_prev", as_price(quotes[-2], ctx.round_price))
        if final_hit:
            return Close("final_target", indicators=snapshot)  # [X2] [X4]
        targets.first_sent = True  # [X4] 第一目標只發令一次。
        snapshot["lots"] = position.lots
        snapshot["min_split_lots"] = self.params["min_split_lots"]
        fraction = self.params["first_exit_fraction"] if position.lots >= self.params["min_split_lots"] else 1
        return Close("first_target", indicators=snapshot, fraction=fraction)  # [X1] [X4]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
