"""ICT 最佳交易入場（OTE）。"""

from dataclasses import dataclass
from math import fsum

import numpy as np

from fx.backtest.strategy import CancelOrder, Close, PlaceOrder


DEFAULTS = {
    "swing_span": 2,
    "zone_start": 0.618,
    "zone_end": 0.786,
    "ote_entry": 0.705,
    "stop_buffer": 2,
    "tp_second": -0.27,
    "tp_final": -0.618,
    "target_parts": 3,
    "size_factor": 1.0,
}
RANGES = {'swing_span': (1, 4), 'ote_entry': (0.68, 0.73), 'stop_buffer': (1, 4), 'tp_second': (-0.35, -0.2), 'tp_final': (-0.75, -0.5), 'size_factor': (0.5, 1.0)}

DECISION_TIMEFRAME = "M5"
M1_LOOKBACK = int(DECISION_TIMEFRAME[1:])
POINT_PRICE = float("0.0001")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def checked_price(round_price, value):
    raw = float(value)
    return Price(raw, round_price(raw))


def record_price(snapshot, name, price):
    if price is not None:
        snapshot[name] = price.raw
        snapshot[f"{name}_r"] = price.rounded


@dataclass(frozen=True)
class Bar:
    open_time: np.datetime64
    close_time: np.datetime64
    high: Price
    low: Price
    close: Price | None
    bid_close: float | None
    ask_close: float | None

    def extreme(self, side):
        return self.high if side == 1 else self.low


@dataclass(frozen=True)
class Swing:
    side: int
    center: Bar
    previous: Bar
    other_high: Price
    other_low: Price

    @property
    def price(self):
        return self.center.extreme(self.side)


# [D1] 每個週期首次取完整確認窗口，此後只轉換新增的已收盤根。
def new_bars(ctx, frame, window_size, last_close, with_close):
    if len(frame) < window_size:
        return
    close_times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
    if last_close is not None and close_times[-1] <= last_close:
        return
    start = 0 if last_close is None else int(close_times.searchsorted(last_close, side="right"))
    rows = slice(start, None)
    open_times = frame["open_time"].to_numpy(dtype="datetime64[ns]")[rows]
    highs = (frame["bid_high"].to_numpy()[rows] + frame["ask_high"].to_numpy()[rows]) / 2
    lows = (frame["bid_low"].to_numpy()[rows] + frame["ask_low"].to_numpy()[rows]) / 2
    if with_close:
        bid_closes = frame["bid_close"].to_numpy()[rows]
        ask_closes = frame["ask_close"].to_numpy()[rows]
        closes = (bid_closes + ask_closes) / 2
    round_price = ctx.round_price
    for index, close_time in enumerate(close_times[rows]):
        yield Bar(
            open_times[index], close_time,
            checked_price(round_price, highs[index]), checked_price(round_price, lows[index]),
            checked_price(round_price, closes[index]) if with_close else None,
            float(bid_closes[index]) if with_close else None,
            float(ask_closes[index]) if with_close else None,
        )


def confirm_swing(window, span):
    # [D1] 同時是最高與最低、以及與比較邊界相等的擺點均不登記。
    center = window[span]
    neighbors = window[:span] + window[span + 1:]
    other_high = max(neighbors, key=lambda bar: bar.high.rounded).high
    other_low = min(neighbors, key=lambda bar: bar.low.rounded).low
    is_high = center.high.rounded > other_high.rounded
    is_low = center.low.rounded < other_low.rounded
    if is_high == is_low:
        return None
    return Swing(1 if is_high else -1, center, window[span - 1], other_high, other_low)


def record_swing(snapshot, name, swing):
    snapshot[f"{name}_open_time"] = str(swing.center.open_time)
    record_price(snapshot, name, swing.price)
    record_price(snapshot, f"{name}_prev", swing.previous.extreme(swing.side))
    for label, current, previous, bound in (
        ("high", swing.center.high, swing.previous.high, swing.other_high),
        ("low", swing.center.low, swing.previous.low, swing.other_low),
    ):
        record_price(snapshot, f"{name}_{label}", current)
        record_price(snapshot, f"{name}_{label}_prev", previous)
        record_price(snapshot, f"{name}_window_{label}", bound)


@dataclass
class Wave:
    direction: int
    start: Swing
    end: Swing
    reference: Swing
    interval_high: Price
    interval_low: Price
    breakout_close: Price
    previous_high: Price
    previous_low: Price
    previous_breakout_close: Price | None
    origin_extreme: Price
    previous_origin_extreme: Price | None

    def check_origin(self, bar):
        # [E4] [E5] 累積逆向極值。曾經越過 A 的波段會一直失效。
        extreme = bar.extreme(-self.direction)
        self.previous_origin_extreme = self.origin_extreme
        if self.direction * extreme.rounded < self.direction * self.origin_extreme.rounded:
            self.origin_extreme = extreme

    def origin_valid(self):
        # [E4] 等於 A 時仍有效。
        return self.direction * self.origin_extreme.rounded >= self.direction * self.start.price.rounded


class ImpulseRange:
    """從最近的同側擺點累積至最新可確認中心根的區間。"""

    def __init__(self, start, reference):
        self.start = start
        self.reference = reference
        self.high = start.center.high
        self.low = start.center.low
        self.breakout_close = None
        self.after_start_origin = None
        self.previous_high = self.high
        self.previous_low = self.low
        self.previous_breakout_close = None

    def advance(self, center):
        # [D3] 高低極值含 A，突破收盤極值只從 A 之後開始。
        self.previous_high = self.high
        self.previous_low = self.low
        self.previous_breakout_close = self.breakout_close
        if center.high.rounded > self.high.rounded:
            self.high = center.high
        if center.low.rounded < self.low.rounded:
            self.low = center.low
        direction = -self.start.side
        if (self.breakout_close is None
                or direction * center.close.rounded > direction * self.breakout_close.rounded):
            self.breakout_close = center.close
        # [E4] [E5] 掛單前的失效檢查從 A 中心根之後開始。
        origin = center.extreme(self.start.side)
        if self.after_start_origin is None or direction * origin.rounded < direction * self.after_start_origin.rounded:
            self.after_start_origin = origin

    def wave_ending_at(self, end):
        # [D3] 區間端點容許相等，結構突破及 A 到 B 的方向要求嚴格比較。
        direction = end.side
        if self.reference is None:
            return None
        start_r = self.start.price.rounded
        end_r = end.price.rounded
        origin = self.low if direction == 1 else self.high
        end_extreme = self.high if direction == 1 else self.low
        if not (
            direction * self.breakout_close.rounded > direction * self.reference.price.rounded
            and direction * origin.rounded >= direction * start_r
            and direction * end_extreme.rounded <= direction * end_r
            and direction * end_r > direction * start_r
        ):
            return None
        return Wave(direction, self.start, end, self.reference, self.high, self.low,
                    self.breakout_close, self.previous_high, self.previous_low,
                    self.previous_breakout_close, self.after_start_origin, None)


@dataclass(frozen=True)
class OrderPlan:
    wave: Wave
    entry: Price
    first: Price
    second: Price
    final: Price


class Strategy:
    title = "ICT 最佳交易入場（OTE）"

    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not valid_type:
                raise ValueError(f"{name} 的參數型別不正確")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
            self.params[name] = value

        self.span = self.params["swing_span"]
        self.window_size = 2 * self.span + 1
        self.h1_window = []
        self.m5_window = []
        self.last_h1_close = None
        self.last_m5_close = None
        self.h1_swings = {1: [], -1: []}
        self.h1_levels = {1: [], -1: []}
        self.impulse_ranges = {1: None, -1: None}
        self.latest_waves = {1: None, -1: None}
        self.plan = None
        self.last_decision = None
        self.entry_time = None
        self.initial_lots = None
        self.processed_parts = 0
        self.last_m1_quote = None

    def advance_h1(self, ctx):
        # [D1] [F2] [F3] 按已收盤 H1 的時間順序登記擺點並移除已測試價位。
        frame = ctx.bars("H1", self.window_size)
        for bar in new_bars(ctx, frame, self.window_size, self.last_h1_close, False):
            self.last_h1_close = bar.close_time
            self.h1_window.append(bar)
            if len(self.h1_window) > self.window_size:
                del self.h1_window[0]
            for side, levels in self.h1_levels.items():
                tested_to = side * bar.extreme(side).rounded
                while levels and side * levels[-1].price.rounded <= tested_to:
                    levels.pop()
            if len(self.h1_window) == self.window_size:
                swing = confirm_swing(self.h1_window, self.span)
                if swing is not None:
                    history = self.h1_swings[swing.side]
                    history.append(swing)
                    if len(history) > 2:
                        del history[0]
                    # 同側擺點的中心晚於上一同側擺點的確認根。中心根來到時，
                    # 已移除被它測試的價位，留下由遠及近排列的未測試價位。
                    self.h1_levels[swing.side].append(swing)

    def advance_m5(self, ctx, now):
        # [D1] [D3] 每個中心根只推進一次區間，直到它有完整的右側確認窗口。
        frame = ctx.bars(ctx.timeframe, self.window_size)
        confirmed_wave = None
        for bar in new_bars(ctx, frame, self.window_size, self.last_m5_close, True):
            self.last_m5_close = bar.close_time
            self.m5_window.append(bar)
            if len(self.m5_window) > self.window_size:
                del self.m5_window[0]
            for wave in self.latest_waves.values():
                if wave is not None:
                    wave.check_origin(bar)  # [E4] [E5]
            if len(self.m5_window) < self.window_size:
                continue
            center = self.m5_window[self.span]
            for interval in self.impulse_ranges.values():
                if interval is not None:
                    interval.advance(center)
            swing = confirm_swing(self.m5_window, self.span)
            if swing is None:
                continue
            opposite = self.impulse_ranges[-swing.side]
            if opposite is not None:
                wave = opposite.wave_ending_at(swing)
                if wave is not None:
                    # [E4] [E5] 區間已累積 A 之後至 B 的逆向極值。補上 B 之後至確認根。
                    for right_bar in self.m5_window[self.span + 1:]:
                        wave.check_origin(right_bar)
                    self.latest_waves[swing.side] = wave
                    if bar.close_time == now:  # [E3]
                        confirmed_wave = wave
            reference = opposite.start if opposite is not None else None
            self.impulse_ranges[swing.side] = ImpulseRange(swing, reference)
        return confirmed_wave

    def direction_valid(self, direction):
        # [F2] 兩組最近擺點都必須嚴格同向。
        for swings in self.h1_swings.values():
            if len(swings) < 2 or direction * swings[-1].price.rounded <= direction * swings[-2].price.rounded:
                return False
        return True

    def space_filter(self, direction, entry, final):
        # [F3] 從由遠及近的清單找出嚴格在委託價前方的最近價位。
        levels = self.h1_levels[direction]
        entry_r = direction * entry.rounded
        left, right = 0, len(levels)
        while left < right:
            middle = (left + right) // 2
            if direction * levels[middle].price.rounded > entry_r:
                left = middle + 1
            else:
                right = middle
        ahead = levels[left - 1].price if left > 0 else None
        at_or_behind = levels[left].price if left < len(levels) else None
        return (ahead is None or direction * ahead.rounded > direction * final.rounded,
                ahead, at_or_behind)

    def fibonacci(self, wave, ratio):
        # [D2] 先用原值計算，再為需要的比較取整。
        endpoint = wave.end.price.raw
        return endpoint + ratio * (wave.start.price.raw - endpoint)

    def new_order(self, ctx, wave):
        # [E3] [E4] [F1] 只在空倉且新波段首次確認時檢查入場組合。
        direction = wave.direction
        if not wave.origin_valid() or not self.direction_valid(direction):
            return None
        round_price = ctx.round_price
        params = self.params
        # [E1] [E2] [E3] 多單檢查賣價，空單檢查買價，等於限價不掛單。
        entry = checked_price(round_price, self.fibonacci(wave, params["ote_entry"]))
        current, previous = self.m5_window[-1], self.m5_window[-2]
        quote = checked_price(round_price, current.ask_close if direction == 1 else current.bid_close)
        if direction * quote.rounded <= direction * entry.rounded:
            return None

        # [X2] [X4] 最終目標以引擎原生止盈執行。
        second = checked_price(round_price, self.fibonacci(wave, params["tp_second"]))
        final = checked_price(round_price, self.fibonacci(wave, params["tp_final"]))
        space_valid, ahead, at_or_behind = self.space_filter(direction, entry, final)  # [F1] [F3]
        if not space_valid:
            return None

        # [X1] [X3] B 中心根收盤須嚴格位於委託價與 B 之間。
        end_close = wave.end.center.close
        if direction * entry.rounded < direction * end_close.rounded < direction * wave.end.price.rounded:
            first = end_close
        else:
            first = wave.end.price

        # [S1] [S2] [S3] 原值止損。分批平倉沿用掛單所附的原始止損。
        stop = wave.start.price.raw - direction * params["stop_buffer"] * POINT_PRICE

        snapshot = {"confirmation_time": str(current.close_time)}
        record_swing(snapshot, "a", wave.start)
        record_swing(snapshot, "b", wave.end)
        record_swing(snapshot, "structure_reference", wave.reference)
        for name, price in (
            ("entry_quote", quote),
            ("entry_quote_prev", checked_price(round_price, previous.ask_close if direction == 1 else previous.bid_close)),
            ("entry", entry), ("first_target", first), ("second_target", second), ("final_target", final),
            ("b_close", end_close), ("b_close_prev", wave.end.previous.close),
            ("interval_high", wave.interval_high), ("interval_high_prev", wave.previous_high),
            ("interval_low", wave.interval_low), ("interval_low_prev", wave.previous_low),
            ("breakout_close", wave.breakout_close), ("breakout_close_prev", wave.previous_breakout_close),
            ("origin_extreme", wave.origin_extreme), ("origin_extreme_prev", wave.previous_origin_extreme),
            ("h1_nearest_ahead", ahead), ("h1_nearest_at_or_behind", at_or_behind),
        ):
            record_price(snapshot, name, price)
        for side, name in ((1, "h1_high"), (-1, "h1_low")):
            swings = self.h1_swings[side]
            record_price(snapshot, name, swings[-1].price)
            record_price(snapshot, f"{name}_prev", swings[-2].price)
        # [D4] [E3] OTZ 界線供核對，入場價格固定採 OTE。
        snapshot["zone_start"] = self.fibonacci(wave, params["zone_start"])
        snapshot["zone_end"] = self.fibonacci(wave, params["zone_end"])
        snapshot["stop"] = stop

        # [P1] 引擎計算基礎手數，掛單附上規則指定的比例。
        instruction = PlaceOrder(
            kind="limit", direction="long" if direction == 1 else "short",
            price=entry.raw, stop=stop, target=final.raw, size_factor=params["size_factor"],
            indicators=snapshot,
        )
        # [E5] 固定原波段及目標，無預設有效期。
        self.plan = OrderPlan(wave, entry, first, second, final)
        return instruction

    def partial_close(self, ctx, position, previous_decision):
        # [X4] 以首次見到的手數為準，首次觸發即登記，包含手數不足而拒絕的指令。
        entry_time = position.entry_time.to_datetime64()
        if self.entry_time != entry_time:
            self.entry_time = entry_time
            self.initial_lots = position.lots
            self.processed_parts = 0
            self.last_m1_quote = None
        if self.processed_parts == 2:
            return None

        frame = ctx.bars("M1", M1_LOOKBACK)
        if len(frame) == 0:
            return None
        opens = frame["open_time"].to_numpy(dtype="datetime64[ns]")
        closes = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        direction = self.plan.wave.direction
        quotes = frame["bid_high" if direction == 1 else "ask_low"].to_numpy()
        start = int(opens.searchsorted(entry_time, side="right"))
        if previous_decision is not None:
            start = max(start, int(closes.searchsorted(previous_decision, side="right")))

        round_price = ctx.round_price
        previous_quote = self.last_m1_quote if start == 0 else checked_price(round_price, quotes[start - 1])
        checked_quotes = []
        hits = {}
        first, second = self.plan.first, self.plan.second
        for index in range(start, len(quotes)):
            quote = checked_price(round_price, quotes[index])
            checked_quotes.append((quote, opens[index]))
            reached = direction * quote.rounded
            if self.processed_parts == 0 and 1 not in hits and reached >= direction * first.rounded:
                hits[1] = (quote, previous_quote, opens[index])
            if reached >= direction * second.rounded:
                hits[2] = (quote, previous_quote, opens[index])
                break
            previous_quote = quote
        self.last_m1_quote = checked_quotes[-1][0] if checked_quotes else previous_quote
        if not hits:
            return None

        # [X4] 同次到達兩段時，以最遠一段的累計手數發一條指令。
        self.processed_parts = max(hits)
        cumulative_lots = self.initial_lots * self.processed_parts / self.params["target_parts"]
        closed_lots = fsum(part.lots for part in position.partial_exits)
        lots_to_close = cumulative_lots - closed_lots
        if lots_to_close <= 0:
            return None
        fraction = lots_to_close / position.lots
        snapshot = {
            "target_part": self.processed_parts, "initial_lots": self.initial_lots,
            "closed_lots": closed_lots, "cumulative_lots": cumulative_lots,
            "current_lots": position.lots, "lots_to_close": lots_to_close, "fraction": fraction,
        }
        record_price(snapshot, "first_target", first)
        record_price(snapshot, "second_target", second)
        for index, (quote, bar_time) in enumerate(checked_quotes, start=1):
            name = f"m1_checked_{index}"
            snapshot[f"{name}_open_time"] = str(bar_time)
            record_price(snapshot, name, quote)
        for part, (hit, preceding, bar_time) in hits.items():
            name = f"part_{part}_touch"
            snapshot[f"{name}_open_time"] = str(bar_time)
            record_price(snapshot, name, hit)
            record_price(snapshot, f"{name}_prev", preceding)
        return Close(f"第 {self.processed_parts} 段目標觸價", indicators=snapshot, fraction=fraction)

    def on_bar(self, ctx):
        if ctx.timeframe != DECISION_TIMEFRAME or ctx.symbol != "EURUSD":
            return None
        now = ctx.now.to_datetime64()
        previous_decision = self.last_decision
        self.last_decision = now
        self.advance_h1(ctx)
        wave = self.advance_m5(ctx, now)

        position = ctx.position
        if position is not None:  # [X4] 持倉已全平就終止該筆交易的分批處理。
            return self.partial_close(ctx, position, previous_decision)
        self.entry_time = None

        # [E3] [E5] 符合條件的新掛單直接替換舊單。
        if wave is not None:
            instruction = self.new_order(ctx, wave)
            if instruction is not None:
                return instruction

        if ctx.order is None:
            self.plan = None
            return None

        # [E4] [E5] [F1] 舊掛單存續檢查使用原波段和原委託、最終止盈價。
        plan = self.plan
        direction = plan.wave.direction
        if self.latest_waves[direction] is not plan.wave:
            return CancelOrder("同方向已確認新波段")
        if not plan.wave.origin_valid():
            return CancelOrder("波段起點失效")
        if not self.direction_valid(direction) or not self.space_filter(direction, plan.entry, plan.final)[0]:
            return CancelOrder("H1 方向或空間失效")
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
