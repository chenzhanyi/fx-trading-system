"""趨勢線第三次觸及假突破與 FVG 回踩反轉。"""

from dataclasses import dataclass

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_span": 2,
    "history_bars": 120,
    "breakout_bars": 2,
    "max_body_ratio": 0.5,
    "equal_tolerance": 1.0,
    "stop_buffer": 0.1,
    "size_factor": 1.0,
}
RANGES = {'swing_span': (1, 4), 'history_bars': (72, 168), 'breakout_bars': (2, 4), 'max_body_ratio': (0.35, 0.65), 'equal_tolerance': (0.5, 2.0), 'stop_buffer': (0.1, 1.0), 'size_factor': (0.5, 1.0)}
PRICE_PER_POINT = float("0.0001")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price(ctx, raw):
    raw = float(raw)
    return Price(raw, ctx.round_price(raw))  # [D1]


@dataclass(frozen=True)
class Bar:
    index: int
    close_time: object
    prices: dict[str, Price]

    def color(self, sign):
        return sign * self.prices["mid_close"].rounded > sign * self.prices["mid_open"].rounded


@dataclass(frozen=True)
class Side:
    direction: str
    sign: int
    outer: str
    inner: str
    stop_quote: str
    retest_quote: str

    def beyond(self, value, level):
        return self.sign * value.rounded > self.sign * level.rounded

    def reaches(self, value, level):
        return self.sign * value.rounded >= self.sign * level.rounded

# 以原突破方向為正。做空追蹤高點及向上越線，做多為鏡像。
SIDES = (
    Side("short", 1, "mid_high", "mid_low", "ask_high", "bid_high"),
    Side("long", -1, "mid_low", "mid_high", "bid_low", "ask_low"),
)


@dataclass(frozen=True)
class Swing:
    bar: Bar
    level: Price


@dataclass(frozen=True)
class Line:
    side: Side
    first: Swing
    second: Swing

    def at(self, ctx, bar):
        # [D2] [D3] 按實際 K 線索引延伸兩個影線端的連線。
        a, b = self.first, self.second
        offset = bar.index - a.bar.index
        distance = b.bar.index - a.bar.index
        return price(ctx, a.level.raw + (b.level.raw - a.level.raw) * offset / distance)


@dataclass(frozen=True)
class EqualPair:
    first: Swing
    second: Swing
    level: Price
    difference: Price


@dataclass(frozen=True)
class Observation:
    bar: Bar
    line_level: Price


@dataclass(frozen=True)
class Gap:
    first: Bar
    last: Bar
    price: Price


@dataclass(frozen=True)
class GapCheck:
    first_edge: Price
    retest_levels: list[Price]


class Formation:
    def __init__(self, line, reference, body_bar, body_limit, targets, equal_pairs, start):
        self.line = line
        self.reference = reference
        self.body_bar = body_bar
        self.body_limit = body_limit
        self.targets = targets
        self.equal_pairs = equal_pairs
        self.start = start
        self.breakout_end = None
        self.sweep = None
        self.engulf = None
        self.stop_bar = start.bar
        self.gaps = []
        self.gap_check = None
        self.gap_check_prev = None
        self.last_observation = None
        self.continuation = None
        self.first_break = None
        self.second_swing = None
        self.second_break = None
        self.true_breakout = False


def record_price(snapshot, name, value):
    snapshot[name] = value.raw
    snapshot[f"{name}_r"] = value.rounded


def record_bar(snapshot, bar, prefix="", suffix=""):
    snapshot[f"{prefix}close_time{suffix}"] = str(bar.close_time)
    for name, value in bar.prices.items():
        record_price(snapshot, f"{prefix}{name}{suffix}", value)


def record_swing(snapshot, name, swing):
    record_price(snapshot, name, swing.level)
    snapshot[f"{name}_time"] = str(swing.bar.close_time)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            default = DEFAULTS[name]
            bounds = RANGES.get(name)
            if type(default) is bool:
                valid_type = type(value) is bool
            elif bounds is not None and all(type(bound) is int for bound in bounds):
                valid_type = type(value) is int
            else:
                valid_type = type(value) in (int, float)

            if bounds is None:
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            else:
                lower, upper = bounds
                if not valid_type or not lower <= value <= upper:
                    raise ValueError(f"{name} 的型別或範圍不符（{lower}–{upper}），收到 {value!r}")
        self.params = {**DEFAULTS, **params}
        self.lookback = (
            self.params["history_bars"] + self.params["breakout_bars"] + self.params["swing_span"]
        )
        self.last_open_time = None
        self.bar_index = -1
        self.history = {}
        self.swings = {side.sign: {} for side in SIDES}
        self.equal_pairs = {side.sign: [] for side in SIDES}
        self.lines = {side.sign: None for side in SIDES}
        self.drafts = {side.sign: None for side in SIDES}
        self.candidates = {side.sign: None for side in SIDES}
        self.pending = None
        self.pending_time = None

    def confirm_swing(self, side, bar):
        # [D3] 只在右側驗證根剛收盤時確認該中心。
        span = self.params["swing_span"]
        center_index = bar.index - span
        if center_index < span:
            return None
        center = self.history[center_index]
        level = center.prices[side.outer]
        for index in range(center_index - span, bar.index + 1):
            if index != center_index and not side.beyond(level, self.history[index].prices[side.outer]):
                return None
        return Swing(center, level)

    def trim_history(self, side, oldest):
        swings = self.swings[side.sign]
        while swings and next(iter(swings)) < oldest:
            del swings[next(iter(swings))]
        pairs = self.equal_pairs[side.sign]
        while pairs and pairs[0].first.bar.index < oldest:
            del pairs[0]
        line = self.lines[side.sign]
        if line is not None and line.first.bar.index < oldest:
            self.lines[side.sign] = None  # [D3]

    def update_history(self, ctx, side, bar, swing):
        sign = side.sign
        extreme = bar.prices[side.outer]
        pairs = self.equal_pairs[sign]
        # [E6] 存活配對按中心時間排列，向外的掃掠價單調不增。
        while pairs and side.beyond(extreme, pairs[-1].level):
            pairs.pop()
        if swing is None:
            line = self.lines[sign]
            if line is not None and not side.beyond(line.at(ctx, bar), extreme):
                self.lines[sign] = None  # [D3]
            return

        swings = self.swings[sign]
        prior = next(reversed(swings.values()), None)
        swings[swing.bar.index] = swing
        self.lines[sign] = None
        if prior is None:
            return

        # [E6] 右側驗證根都在線內，配對在後一點確認時仍未被掃掠。
        difference = price(ctx, abs(prior.level.raw - swing.level.raw))
        tolerance = price(ctx, self.params["equal_tolerance"] * PRICE_PER_POINT)
        if difference.rounded <= tolerance.rounded:
            level = swing.level if side.beyond(swing.level, prior.level) else prior.level
            pairs.append(EqualPair(prior, swing, level, difference))

        # [D3] 錨點改變才驗證新線的既有區段，其後每根只檢查一次。
        if not side.beyond(prior.level, swing.level):
            return
        line = Line(side, prior, swing)
        for index in range(prior.bar.index + 1, bar.index + 1):
            past = self.history[index]
            if index != swing.bar.index and not side.beyond(line.at(ctx, past), past.prices[side.outer]):
                return
        self.lines[sign] = line

    def start_draft(self, ctx, side, bar, swing):
        # [D3] [E1] 用 T 前一根收盤的錨點與線，當根觸線並首次越線收盤。
        line = self.lines[side.sign]
        if line is None:
            return None
        level = line.at(ctx, bar)
        if (not side.reaches(level, bar.prices[side.inner])
                or not side.reaches(bar.prices[side.outer], level)
                or not side.beyond(bar.prices["mid_close"], level)
                or not bar.color(side.sign)):
            return None  # [D3] [E1] [E2] [E3]
        pairs = self.equal_pairs[side.sign]
        if not pairs:
            return None  # [E5] [E6]

        # [D4] 鎖定 B 之後的最近反側擺點與該段指定方向的最大實體。
        opposite = self.swings[-side.sign]
        reference = next(reversed(opposite.values()), None)
        if reference is None or reference.bar.index <= line.second.bar.index:
            return None
        body_bar = None
        for index in range(line.second.bar.index + 1, reference.bar.index + 1):
            past = self.history[index]
            if past.color(-side.sign) and (
                body_bar is None or past.prices["body"].rounded > body_bar.prices["body"].rounded
            ):
                body_bar = past
        if body_bar is None:
            return None
        body_limit = price(ctx, self.params["max_body_ratio"] * body_bar.prices["body"].raw)
        if not bar.prices["body"].rounded <= body_limit.rounded:  # [E4]
            return None

        targets = tuple(past for past in reversed(opposite.values()) if past.bar.index < reference.bar.index)  # [X2]
        start = Observation(bar, level)
        form = Formation(line, reference, body_bar, body_limit, targets, tuple(pairs), start)
        self.advance_true(form, start, swing)  # [F2]
        return form

    def finish_draft(self, ctx, form, bar):
        side = form.line.side
        level = form.line.at(ctx, bar)
        if not bar.color(side.sign) or not side.beyond(bar.prices["mid_close"], level):
            return False  # [E2] [E3]
        if not bar.prices["body"].rounded <= form.body_limit.rounded:
            return False  # [E4]

        # [E5] [E6] 配對在 T 前尚有效，且 T 到突破末根中至少有一根跨越。
        for pair in reversed(form.equal_pairs):
            if self.crosses_sweep(side, form.start.bar, pair.level):
                crossing = form.start.bar
            elif self.crosses_sweep(side, bar, pair.level):
                crossing = bar
            else:
                continue
            form.breakout_end = Observation(bar, level)
            form.sweep = (pair, crossing)
            return True
        return False

    def crosses_sweep(self, side, bar, level):
        # [E6] 線內側可相等，向外須嚴格越過。
        return side.reaches(level, bar.prices[side.inner]) and side.beyond(bar.prices[side.outer], level)

    def advance_true(self, form, current, swing):
        # [F1] [F2] 第一次及第二次結構突破各只認首根。
        side = form.line.side
        bar = current.bar
        prev = form.last_observation
        reference_body = form.body_bar.prices["body"]
        if form.continuation is None and prev is not None:
            if (prev.bar.color(side.sign) and bar.color(side.sign)
                    and side.beyond(prev.bar.prices["mid_close"], prev.line_level)
                    and side.beyond(bar.prices["mid_close"], current.line_level)
                    and prev.bar.prices["body"].rounded >= reference_body.rounded
                    and bar.prices["body"].rounded >= reference_body.rounded
                    and bar.prices["body"].rounded > prev.bar.prices["body"].rounded):
                form.continuation = (prev, current)
        if form.first_break is None and side.beyond(bar.prices["mid_close"], form.line.second.level):
            form.first_break = bar
        if (form.first_break is not None and form.second_swing is None and swing is not None
                and swing.bar.index >= form.first_break.index and side.beyond(swing.level, form.line.second.level)):
            form.second_swing = swing
        if (form.second_swing is not None and form.second_break is None
                and side.beyond(bar.prices["mid_close"], form.second_swing.level)):
            form.second_break = bar
            form.true_breakout = form.continuation is not None
        form.last_observation = current

    def is_engulf(self, side, prev, bar):
        # [E7] [E8] [E9] 實體覆蓋前根，至少一端嚴格越過。
        if not prev.color(side.sign) or not bar.color(-side.sign):
            return False
        end = side.sign * bar.prices["mid_close"].rounded
        prev_start = side.sign * prev.prices["mid_open"].rounded
        start = side.sign * bar.prices["mid_open"].rounded
        prev_end = side.sign * prev.prices["mid_close"].rounded
        return start >= prev_end and end <= prev_start and (start > prev_end or end < prev_start)

    def update_gaps(self, form, bar):
        # [E8] [E10] [E11] 先按成交報價剔除已回踩的舊缺口，再認定當根缺口。
        side = form.line.side
        gaps = form.gaps
        quote = bar.prices[side.retest_quote]
        retest_levels = []
        while gaps:
            level = gaps[-1].price
            retest_levels.append(level)
            if not side.reaches(quote, level):
                break
            gaps.pop()
        first = self.history[bar.index - 2]
        first_edge = first.prices[side.inner]
        form.gap_check_prev = form.gap_check
        form.gap_check = GapCheck(first_edge, retest_levels)
        entry = bar.prices[side.outer]
        if side.beyond(first_edge, entry):
            # 較新的缺口先被選取，且它被回踩時，被此處移除的缺口也會被回踩。
            while gaps and not side.beyond(gaps[-1].price, entry):
                gaps.pop()
            gaps.append(Gap(first, bar, entry))

    def advance_candidate(self, ctx, side, bar, prev, swing):
        # [E13] 新突破組合先取代同方向舊候選，再推進事件。
        draft = self.drafts[side.sign]
        self.drafts[side.sign] = self.start_draft(ctx, side, bar, swing)
        form = self.candidates[side.sign]
        if (draft is not None
                and bar.index == draft.start.bar.index + self.params["breakout_bars"] - 1
                and self.finish_draft(ctx, draft, bar)):
            form = draft
            self.candidates[side.sign] = form
        if form is None:
            return None

        current = Observation(bar, form.line.at(ctx, bar))
        self.advance_true(form, current, swing)
        if form.true_breakout:
            self.candidates[side.sign] = None  # [F1] [F2]
            return None

        # [E9] [E13] BOS 由突破末根起算，首根 BOS 立即移除候選。
        bos = side.beyond(form.reference.level, bar.prices["mid_close"])
        if bos:
            self.candidates[side.sign] = None
            if form.engulf is None:
                return None
        if form.engulf is None:
            # [S1] [S2] [S3] 從 T 累計到吞沒根，取整同值時保留最早原值。
            if side.beyond(bar.prices[side.stop_quote], form.stop_bar.prices[side.stop_quote]):
                form.stop_bar = bar
            if bar.index > form.breakout_end.bar.index and self.is_engulf(side, prev, bar):
                form.engulf = (prev, bar)
        if form.engulf is not None:
            self.update_gaps(form, bar)  # [E11]
        return form if bos and form.gaps else None  # [E11] [E13]

    def order_prices(self, ctx, form, bar):
        # [X1] [X2] 以 T 時已知的反側擺點由新到舊尋找固定止盈。
        side = form.line.side
        entry = form.gaps[-1].price
        bos_extreme = bar.prices[side.inner]
        tested = []
        target = None
        for swing in form.targets:
            tested.append(swing)
            if side.beyond(entry, swing.level) and side.beyond(bos_extreme, swing.level):
                target = swing
                break
        if target is None:
            return None
        # [S1] [S2] [S3] [E12] 比較取整值，送單用原值。
        stop = price(ctx, form.stop_bar.prices[side.stop_quote].raw
                     + side.sign * self.params["stop_buffer"] * PRICE_PER_POINT)
        if not side.beyond(stop, entry) or not side.beyond(entry, target.level):
            return None
        return stop, target, tested

    def snapshot(self, ctx, form, bar, prev, stop, target, tested):
        side = form.line.side
        snap = {}
        record_bar(snap, bar)
        record_bar(snap, prev, suffix="_prev")
        record_price(snap, "trendline", form.last_observation.line_level)
        record_price(snap, "trendline_prev", form.line.at(ctx, prev))
        record_swing(snap, "anchor_a", form.line.first)
        record_swing(snap, "anchor_b", form.line.second)
        record_swing(snap, "bos_reference", form.reference)
        snap["body_reference_time"] = str(form.body_bar.close_time)
        record_price(snap, "body_reference_open", form.body_bar.prices["mid_open"])
        record_price(snap, "body_reference_close", form.body_bar.prices["mid_close"])
        record_price(snap, "body_reference", form.body_bar.prices["body"])
        record_price(snap, "body_limit", form.body_limit)
        for label, observation in (("breakout_first", form.start), ("breakout_last", form.breakout_end)):
            record_bar(snap, observation.bar, prefix=f"{label}_")
            record_price(snap, f"{label}_trendline", observation.line_level)
        pair, crossing = form.sweep
        record_swing(snap, "sweep_first", pair.first)
        record_swing(snap, "sweep_second", pair.second)
        record_price(snap, "sweep_level", pair.level)
        record_price(snap, "sweep_difference", pair.difference)
        record_price(snap, "sweep_tolerance", price(ctx, self.params["equal_tolerance"] * PRICE_PER_POINT))
        snap["sweep_time"] = str(crossing.close_time)
        record_price(snap, "sweep_high", crossing.prices["mid_high"])
        record_price(snap, "sweep_low", crossing.prices["mid_low"])
        record_bar(snap, form.engulf[0], prefix="engulf_", suffix="_prev")
        record_bar(snap, form.engulf[1], prefix="engulf_")
        gap = form.gaps[-1]
        snap["gap_first_time"] = str(gap.first.close_time)
        snap["gap_last_time"] = str(gap.last.close_time)
        record_price(snap, "gap_first_edge", gap.first.prices[side.inner])
        record_price(snap, "entry", gap.price)
        for suffix, check in (("", form.gap_check), ("_prev", form.gap_check_prev)):
            if check is not None:
                record_price(snap, f"gap_check_first_edge{suffix}", check.first_edge)
                for index, level in enumerate(check.retest_levels):
                    record_price(snap, f"gap_retest_level_{index}{suffix}", level)
        snap["stop_extreme_time"] = str(form.stop_bar.close_time)
        record_price(snap, "stop_extreme", form.stop_bar.prices[side.stop_quote])
        record_price(snap, "stop", stop)
        record_swing(snap, "target", target)
        for index, swing in enumerate(tested):
            record_swing(snap, f"target_checked_{index}", swing)
        snap["true_breakout"] = form.true_breakout
        if form.first_break is not None:
            snap["first_structure_break_time"] = str(form.first_break.close_time)
            record_price(snap, "first_structure_break_close", form.first_break.prices["mid_close"])
        if form.second_swing is not None:
            record_swing(snap, "second_structure_swing", form.second_swing)
        if form.second_break is not None:
            snap["second_structure_break_time"] = str(form.second_break.close_time)
            record_price(snap, "second_structure_break_close", form.second_break.prices["mid_close"])
        if form.continuation is not None:
            for label, observation in zip(("continuation_first", "continuation_last"), form.continuation):
                record_bar(snap, observation.bar, prefix=f"{label}_")
                record_price(snap, f"{label}_trendline", observation.line_level)
        return snap

    def update_bar(self, ctx, bar):
        self.history[bar.index] = bar
        self.history.pop(bar.index - self.lookback, None)
        oldest = bar.index - self.params["history_bars"]
        prev = self.history.get(bar.index - 1)
        completed = []
        confirmed = {}
        for side in SIDES:
            self.trim_history(side, oldest)
            confirmed[side.sign] = self.confirm_swing(side, bar)
        for side in SIDES:
            swing = confirmed[side.sign]
            form = self.advance_candidate(ctx, side, bar, prev, swing)
            if form is not None:
                completed.append(form)
            if self.pending is not None and self.pending.line.side == side:
                order_form = self.pending
                if not order_form.true_breakout:
                    self.advance_true(order_form, Observation(bar, order_form.line.at(ctx, bar)), swing)  # [E12] [F2]
        for side in SIDES:
            self.update_history(ctx, side, bar, confirmed[side.sign])
        return completed

    def instruction(self, ctx, forms, bar):
        # [E12] [E13] 只在空倉選擇最新合格 T。同 T 的雙向信號作廢。
        choices = []
        if ctx.position is None:
            for form in forms:
                levels = self.order_prices(ctx, form, bar)
                if levels is not None:
                    choices.append((form, levels))
        choices.sort(key=lambda choice: choice[0].start.bar.close_time, reverse=True)
        if choices and (len(choices) == 1 or choices[0][0].start.bar.close_time != choices[1][0].start.bar.close_time):
            form, (stop, target, tested) = choices[0]
            prev = self.history[bar.index - 1]
            self.pending = form
            self.pending_time = ctx.now
            return PlaceOrder(
                kind="limit", direction=form.line.side.direction, price=form.gaps[-1].price.raw,
                stop=stop.raw, target=target.level.raw, size_factor=self.params["size_factor"],  # [S3] [X2] [P1]
                indicators=self.snapshot(ctx, form, bar, prev, stop, target, tested),
            )
        if self.pending is not None and self.pending.true_breakout:
            return CancelOrder("真突破")  # [E12]
        return None

    def on_bar(self, ctx):
        # [D1] 同一判定週期按已收盤 H1 的先後次序建立連續索引。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None
        data = ctx.bars("H1", self.lookback)
        open_times = data["open_time"].to_numpy(dtype="datetime64[ns]")
        if self.last_open_time is None:
            indices = open_times.argsort(kind="stable")
        else:
            indices = (open_times > self.last_open_time).nonzero()[0]
            indices = indices[open_times[indices].argsort(kind="stable")]
        if len(indices) == 0:
            return None
        close_times = data["close_time"].to_numpy(dtype="datetime64[ns]")

        if ctx.order is None or ctx.order.signal_time != self.pending_time:
            self.pending = None  # [E12] [E13]
            self.pending_time = None

        mids = {
            name: (data[bid].to_numpy()[indices] + data[ask].to_numpy()[indices]) / 2
            for name, bid, ask in (
                ("mid_open", "bid_open", "ask_open"),
                ("mid_high", "bid_high", "ask_high"),
                ("mid_low", "bid_low", "ask_low"),
                ("mid_close", "bid_close", "ask_close"),
            )
        }
        columns = {
            **mids,
            "body": abs(mids["mid_close"] - mids["mid_open"]),
            **{field: data[field].to_numpy()[indices] for field in ("bid_high", "bid_low", "ask_high", "ask_low")},
        }
        for offset, index in enumerate(indices):
            self.bar_index += 1
            prices = {name: price(ctx, values[offset]) for name, values in columns.items()}
            bar = Bar(self.bar_index, close_times[index], prices)
            completed = self.update_bar(ctx, bar)
            self.last_open_time = open_times[index]
        return self.instruction(ctx, completed, bar)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
