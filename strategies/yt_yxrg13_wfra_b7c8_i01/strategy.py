"""M5／M1 嵌套訂單塊。"""
from __future__ import annotations

from dataclasses import dataclass

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "swing_span": 4,
    "stop_buffer": 0.1,
    "first_reward_r": 2.5,
    "first_exit_fraction": 0.5,
    "entry_fraction": 1.0,
}
RANGES = {'swing_span': (1, 4), 'stop_buffer': (0.1, 0.5), 'first_reward_r': (1.5, 2.5), 'first_exit_fraction': (0.25, 0.75), 'entry_fraction': (0.5, 1.0)}

EURUSD_POINT = float("0.0001")  # 規則單「基本信息」的品種點值。
Price = tuple[float, float]


def price_pair(raw, round_price) -> Price:
    raw = float(raw)
    return raw, round_price(raw)


def mid_price(bars, field, index):
    bid = bars[f"bid_{field}"].to_numpy()[index]
    ask = bars[f"ask_{field}"].to_numpy()[index]
    return (bid + ask) / 2


def bar_times(bars, field):
    return bars[field].to_numpy(dtype="datetime64[ns]").view("int64")


def add_price(snapshot, key, price):
    if price is None:
        snapshot[key] = None
    else:
        snapshot[key], snapshot[f"{key}_r"] = price


@dataclass(frozen=True, slots=True)
class ExtremeBar:
    time: int
    high: Price
    low: Price


@dataclass(frozen=True, slots=True)
class Breakout:
    direction: int
    time: int
    pivot: ExtremeBar
    previous: Price
    current: Price

    def add_snapshot(self, snapshot, prefix):
        level = self.pivot.high if self.direction == 1 else self.pivot.low
        snapshot[f"{prefix}_time_ns"] = self.time
        snapshot[f"{prefix}_swing_time_ns"] = self.pivot.time
        add_price(snapshot, f"{prefix}_swing", level)
        add_price(snapshot, f"{prefix}_close_prev", self.previous)
        add_price(snapshot, f"{prefix}_close", self.current)


@dataclass(frozen=True, slots=True)
class Block:
    bar: ExtremeBar
    open_px: Price
    close_px: Price
    lower: Price
    upper: Price

    def breached(self, close, direction):
        return close[1] < self.lower[1] if direction == 1 else close[1] > self.upper[1]

    def touched(self, bar):
        # [D5]
        return bar.low[1] <= self.upper[1] and bar.high[1] >= self.lower[1]

    def contains(self, close):
        # [D5]
        return self.lower[1] <= close[1] <= self.upper[1]

    def add_snapshot(self, snapshot, prefix):
        snapshot[f"{prefix}_candidate_time_ns"] = self.bar.time
        add_price(snapshot, f"{prefix}_candidate_open", self.open_px)
        add_price(snapshot, f"{prefix}_candidate_close", self.close_px)
        add_price(snapshot, f"{prefix}_lower", self.lower)
        add_price(snapshot, f"{prefix}_upper", self.upper)


def candidate_block(bar, open_px, close_px, direction):
    # [D3] [D4] [D5] 只採首選影線，原始邊界留給止損公式。
    if direction == 1 and close_px[1] < open_px[1] < bar.high[1]:
        return Block(bar, open_px, close_px, open_px, bar.high)
    if direction == -1 and bar.low[1] < open_px[1] < close_px[1]:
        return Block(bar, open_px, close_px, bar.low, open_px)
    return None


@dataclass(frozen=True, slots=True)
class Trend:
    high: ExtremeBar
    high_prev: ExtremeBar
    low: ExtremeBar
    low_prev: ExtremeBar

    def direction(self):
        # [F1] [F2]
        high, high_prev = self.high.high[1], self.high_prev.high[1]
        low, low_prev = self.low.low[1], self.low_prev.low[1]
        if high > high_prev and low > low_prev:
            return 1
        if high < high_prev and low < low_prev:
            return -1
        return 0

    def add_snapshot(self, snapshot, prefix):
        add_price(snapshot, f"{prefix}_high", self.high.high)
        add_price(snapshot, f"{prefix}_high_prev", self.high_prev.high)
        add_price(snapshot, f"{prefix}_low", self.low.low)
        add_price(snapshot, f"{prefix}_low_prev", self.low_prev.low)
        snapshot[f"{prefix}_high_time_ns"] = self.high.time
        snapshot[f"{prefix}_high_prev_time_ns"] = self.high_prev.time
        snapshot[f"{prefix}_low_time_ns"] = self.low.time
        snapshot[f"{prefix}_low_prev_time_ns"] = self.low_prev.time


class Structure:
    def __init__(self, span):
        self.span = span
        self.window = []
        self.last_time = None
        self.previous_close = None
        self.high = None
        self.high_prev = None
        self.low = None
        self.low_prev = None
        self.high_broken = False
        self.low_broken = False

    def warm_up(self, bars, times, end, round_price):
        # [D6] 更早的根只供擺點窗口及前收盤使用。
        history = slice(max(0, end - 2 * self.span), end)
        highs = mid_price(bars, "high", history)
        lows = mid_price(bars, "low", history)
        for time, high, low in zip(times[history], highs, lows):
            self.window.append(ExtremeBar(int(time), price_pair(high, round_price), price_pair(low, round_price)))
        if end > 0:
            self.previous_close = price_pair(mid_price(bars, "close", end - 1), round_price)

    def breakout(self, time, close):
        # [D2] 比對同一擺點，且在確認當根新擺點之前消耗首次突破。
        previous = self.previous_close
        if previous is None:
            return None
        if self.high is not None and not self.high_broken:
            if previous[1] <= self.high.high[1] < close[1]:
                self.high_broken = True
                return Breakout(1, time, self.high, previous, close)
        if self.low is not None and not self.low_broken:
            if previous[1] >= self.low.low[1] > close[1]:
                self.low_broken = True
                return Breakout(-1, time, self.low, previous, close)
        return None

    def confirm(self, bar, close):
        # [D1] [D6] 每根只確認一個候選，可同時確認擺動高位及低位。
        self.last_time = bar.time
        self.previous_close = close
        self.window.append(bar)
        if len(self.window) < 2 * self.span + 1:
            return
        pivot = self.window[self.span]
        high_ok = low_ok = True
        for offset, neighbor in enumerate(self.window):
            if offset != self.span:
                high_ok = high_ok and pivot.high[1] > neighbor.high[1]
                low_ok = low_ok and pivot.low[1] < neighbor.low[1]
        if high_ok:
            self.high_prev, self.high = self.high, pivot
            self.high_broken = False
        if low_ok:
            self.low_prev, self.low = self.low, pivot
            self.low_broken = False
        self.window.pop(0)

    def trend(self):
        # [F2]
        if self.high_prev is not None and self.low_prev is not None:
            return Trend(self.high, self.high_prev, self.low, self.low_prev)
        return None


class Strategy:
    title = "M5／M1 嵌套訂單塊"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
        self.params = {**DEFAULTS, **params}
        span = self.params["swing_span"]
        self.m1_count = 2 * span + 1
        self.m5_count = 2 * span + 2
        self.m1 = Structure(span)
        self.m5 = Structure(span)
        self.m5_long_candidate = None
        self.m5_short_candidate = None
        self.m5_trend = None
        self.m5_direction = 0
        self.m5_block = None
        self.m5_bos = None
        self.m5_bos_trend = None
        self.m5_touch = None
        self.m1_candidate = None
        self.m1_block = None
        self.m1_bos = None
        self.first_target = None
        self.second_target = None
        self.second_target_time = None
        self.entry_price = None
        self.initial_stop = None
        self.risk_distance = None
        self.second_stage_available = False
        self.exit_stage = "first"
        self.partial_signal_time = None
        self.partial_execution_open_time = None
        self.partial_lots = None

    def clear_m1_sequence(self):
        # [E3] [E4] [E6]
        self.m5_touch = None
        self.m1_candidate = None
        self.m1_block = None
        self.m1_bos = None

    def clear_m5_block(self):
        # [E3]
        self.m5_block = None
        self.m5_bos = None
        self.m5_bos_trend = None
        self.clear_m1_sequence()

    def update_m5(self, bar, close, open_px):
        # [D2] [D6] [E1] [E3] [F2] BOS 只用本根之前的擺點與排列。
        bos = self.m5.breakout(bar.time, close)
        if bos is not None and bos.direction == self.m5_direction:
            if bos.direction == 1:
                candidate, origin = self.m5_long_candidate, self.m5_trend.low
            else:
                candidate, origin = self.m5_short_candidate, self.m5_trend.high
            # [D5] 最近候選若早於起點，其他候選也早於起點。
            if candidate is not None and candidate.bar.time >= origin.time:
                self.m5_block = candidate
                self.m5_bos = bos
                self.m5_bos_trend = self.m5_trend
                self.clear_m1_sequence()

        self.m5.confirm(bar, close)  # [D1] [D6]
        self.m5_trend = self.m5.trend()
        self.m5_direction = self.m5_trend.direction() if self.m5_trend is not None else 0
        if self.m5_bos is not None and self.m5_bos.direction != self.m5_direction:
            self.clear_m5_block()  # [E3] [F2]

        # [D5] [E3] 本根只可成為未來 BOS 的候選。
        long_candidate = candidate_block(bar, open_px, close, 1)
        short_candidate = candidate_block(bar, open_px, close, -1)
        if long_candidate is not None:
            self.m5_long_candidate = long_candidate
        if short_candidate is not None:
            self.m5_short_candidate = short_candidate

    def advance_m5(self, bars, times, start, end, round_price):
        # [D6] 只轉換本批新增的 M5 價格。
        if start >= end:
            return
        batch = slice(start, end)
        highs = mid_price(bars, "high", batch)
        lows = mid_price(bars, "low", batch)
        closes = mid_price(bars, "close", batch)
        opens = mid_price(bars, "open", batch)
        for time, high, low, close, open_px in zip(times[batch], highs, lows, closes, opens):
            bar = ExtremeBar(int(time), price_pair(high, round_price), price_pair(low, round_price))
            self.update_m5(bar, price_pair(close, round_price), price_pair(open_px, round_price))

    def entry_snapshot(self, bar, close, stop, side_close, side):
        snapshot = {
            "swing_confirmation": "strict_extremum_at_right_span_close",
            "structure_initialization": "empty_at_first_decision",
        }
        previous = self.m1.window[-1]
        self.m5_block.add_snapshot(snapshot, "m5_ob")
        self.m1_block.add_snapshot(snapshot, "m1_ob")
        self.m5_bos.add_snapshot(snapshot, "m5_bos")
        self.m1_bos.add_snapshot(snapshot, "m1_bos")
        self.m5_bos_trend.add_snapshot(snapshot, "m5_bos_trend")
        self.m5_trend.add_snapshot(snapshot, "m5_entry_trend")
        snapshot["m5_touch_time_ns"] = self.m5_touch.time
        snapshot["m1_close_time_ns"] = bar.time
        add_price(snapshot, "m5_touch_high", self.m5_touch.high)
        add_price(snapshot, "m5_touch_low", self.m5_touch.low)
        add_price(snapshot, "m1_high", bar.high)
        add_price(snapshot, "m1_low", bar.low)
        add_price(snapshot, "m1_close", close)
        add_price(snapshot, "m1_high_prev", previous.high)
        add_price(snapshot, "m1_low_prev", previous.low)
        add_price(snapshot, "m1_close_prev", self.m1.previous_close)
        add_price(snapshot, "initial_stop", stop)
        add_price(snapshot, "second_target", self.second_target)
        snapshot["second_target_time_ns"] = self.second_target_time
        snapshot["stop_quote_side"] = side
        add_price(snapshot, "stop_side_close", side_close)
        return snapshot

    def check_entry(self, ctx, bars, bar, close, bos, round_price):
        # [E1] [E4] 只在空倉推進觸區、BOS、回踩的序列。
        block = self.m5_block
        if block is None:
            return None
        direction = self.m5_bos.direction
        nested = self.m1_block
        if nested is None:
            if self.m5_touch is None:
                if not block.touched(bar):
                    return None
                self.m5_touch = bar
            elif bos is not None and bos.direction == direction:
                candidate = self.m1_candidate
                # [D5] [E4] 先取時間最晚的首選候選，再檢查兩區是否相交。
                if candidate is not None and max(candidate.lower[1], block.lower[1]) <= min(
                    candidate.upper[1], block.upper[1]
                ):
                    self.m1_block = candidate
                    self.m1_bos = bos
                    return None
            open_px = price_pair(mid_price(bars, "open", -1), round_price)
            candidate = candidate_block(bar, open_px, close, direction)
            if candidate is not None:
                self.m1_candidate = candidate
            return None

        if nested.breached(close, direction):
            self.clear_m1_sequence()  # [E4] 下一根才可重新觸區。
            return None

        # [E2] [E5] 由區外回踩，且收在兩個區域的交集。
        previous_close = self.m1.previous_close[1]
        from_outside = previous_close > nested.upper[1] if direction == 1 else previous_close < nested.lower[1]
        if not (from_outside and nested.touched(bar) and nested.contains(close) and block.contains(close)):
            return None
        if ctx.order is not None or self.m5_direction != direction:
            return None  # [E6] [F1] [F2]

        # [S1] [S2] 只對比較取整，交給引擎的是未取整止損。
        buffer_px = self.params["stop_buffer"] * EURUSD_POINT
        if direction == 1:
            stop = price_pair(nested.lower[0] - buffer_px, round_price)
            side = "bid"
        else:
            stop = price_pair(nested.upper[0] + buffer_px, round_price)
            side = "ask"
        side_closes = bars[f"{side}_close"].to_numpy()
        side_close = price_pair(side_closes[-1], round_price)
        if not (direction * side_close[1] > direction * stop[1]):
            return None

        # [X3] 定格發單時已收盤的 D1 價位。
        daily = ctx.bars("D1", 1)
        if len(daily):
            field = "high" if direction == 1 else "low"
            self.second_target = price_pair(mid_price(daily, field, -1), round_price)
            self.second_target_time = int(bar_times(daily, "close_time")[-1])
        self.initial_stop = stop
        snapshot = self.entry_snapshot(bar, close, stop, side_close, side)
        add_price(snapshot, "stop_side_close_prev", price_pair(side_closes[-2], round_price))
        self.clear_m1_sequence()  # [E6]
        return Open("long" if direction == 1 else "short", stop=stop[0], indicators=snapshot,
                    size_factor=self.params["entry_fraction"])  # [E6] [P1]

    def clear_trade(self):
        # [X3] [X4] 原倉已全平，或開倉沒有留下持倉。
        self.first_target = None
        self.second_target = None
        self.second_target_time = None
        self.entry_price = None
        self.initial_stop = None
        self.risk_distance = None
        self.second_stage_available = False
        self.exit_stage = "first"
        self.partial_signal_time = None
        self.partial_execution_open_time = None
        self.partial_lots = None

    def exit_signal(self, reason, fraction, field, quotes, quote, round_price, position):
        snapshot = {
            "target_quote_field": field,
            "risk_distance": self.risk_distance,
            "second_target_time_ns": self.second_target_time,
        }
        if self.partial_lots is not None:
            snapshot["lots_at_partial_signal"] = self.partial_lots
            snapshot["lots_at_decision"] = position.lots
            snapshot["partial_signal_time_ns"] = self.partial_signal_time
            snapshot["partial_execution_open_time_ns"] = self.partial_execution_open_time
        add_price(snapshot, "target_quote", quote)
        add_price(snapshot, "target_quote_prev", price_pair(quotes[-2], round_price) if len(quotes) > 1 else None)
        add_price(snapshot, "entry_price", self.entry_price)
        add_price(snapshot, "initial_stop", self.initial_stop)
        add_price(snapshot, "first_target", self.first_target)
        add_price(snapshot, "second_target", self.second_target)
        return Close(reason, indicators=snapshot, fraction=fraction)

    def check_exit(self, bars, time, position, round_price):
        # [S2] [X5] 初始止損由引擎沿用，跨交易日保留出場狀態。
        direction = 1 if position.direction == "long" else -1
        if self.first_target is None:
            # [X1] [X3] 以實際成交價和送單原始止損計算固定的 R 及第一目標。
            self.entry_price = price_pair(position.entry_price, round_price)
            self.risk_distance = abs(self.entry_price[0] - self.initial_stop[0])
            target = self.entry_price[0] + direction * self.params["first_reward_r"] * self.risk_distance
            self.first_target = price_pair(target, round_price)
            self.second_stage_available = (
                self.second_target is not None and direction * self.second_target[1] > direction * self.first_target[1]
            )

        # [X4] 本次仍持倉時，從成交根起使用平倉側極值判定。
        if self.exit_stage == "closing":
            return None
        field = "bid_high" if direction == 1 else "ask_low"
        if self.exit_stage == "partial":
            open_time = int(bar_times(bars, "open_time")[-1])
            if open_time < self.partial_signal_time:
                return None
            self.partial_execution_open_time = open_time
            if position.lots >= self.partial_lots:
                self.exit_stage = "closing"
                quotes = bars[field].to_numpy()
                quote = price_pair(quotes[-1], round_price)
                return self.exit_signal("分批手數未減少", 1, field, quotes, quote, round_price, position)
            self.exit_stage = "second"

        quotes = bars[field].to_numpy()
        quote = price_pair(quotes[-1], round_price)
        if self.exit_stage == "second":
            if direction * quote[1] >= direction * self.second_target[1]:
                self.exit_stage = "closing"
                return self.exit_signal("第二目標", 1, field, quotes, quote, round_price, position)
            return None

        # [X2] [X4] 首次觸價時，兩階段同根觸及合併為一條全平指令。
        if not (direction * quote[1] >= direction * self.first_target[1]):
            return None
        if not self.second_stage_available:
            self.exit_stage = "closing"
            return self.exit_signal("第一目標全平", 1, field, quotes, quote, round_price, position)
        if direction * quote[1] >= direction * self.second_target[1]:
            self.exit_stage = "closing"
            return self.exit_signal("同根觸及兩個目標", 1, field, quotes, quote, round_price, position)
        self.exit_stage = "partial"
        self.partial_signal_time = time
        self.partial_lots = position.lots
        return self.exit_signal("第一目標分批", self.params["first_exit_fraction"], field, quotes, quote,
                                round_price, position)

    def on_bar(self, ctx):
        # [D6] [E3] 只消費新收盤根，兩週期同時收盤時先判 M1。
        minutes = ctx.bars("M1", self.m1_count)
        if not len(minutes):
            return None
        time = ctx.now.value
        if self.m1.last_time == time:
            return None
        round_price = ctx.round_price
        higher = ctx.bars("M5", self.m5_count)
        times = bar_times(higher, "close_time") if len(higher) else ()
        start = len(times)
        if start:
            if self.m5.last_time is None:
                start = len(times) - 1 if self.m1.last_time is None else 0
            elif times[-1] > self.m5.last_time:
                start = int(times.searchsorted(self.m5.last_time, side="right"))
        split = start
        if start < len(times):
            open_time = bar_times(minutes, "open_time")[-1]
            split = max(start, int(times.searchsorted(open_time, side="right")))
            if self.m5.last_time is None:
                self.m5.warm_up(higher, times, start, round_price)
            self.advance_m5(higher, times, start, split, round_price)

        if self.m1.last_time is None:
            self.m1.warm_up(minutes, bar_times(minutes, "close_time"), len(minutes) - 1, round_price)
        high = price_pair(mid_price(minutes, "high", -1), round_price)
        low = price_pair(mid_price(minutes, "low", -1), round_price)
        current = ExtremeBar(time, high, low)
        close = price_pair(mid_price(minutes, "close", -1), round_price)
        bos = self.m1.breakout(time, close)  # [D2] [D6]
        if self.m5_block is not None and self.m5_block.breached(close, self.m5_bos.direction):
            self.clear_m5_block()  # [E3] 持倉中也檢查 M5 區域失效。

        result = None
        position = ctx.position
        if position is not None:
            result = self.check_exit(minutes, time, position, round_price)  # [E6] [X4]
        else:
            if self.initial_stop is not None:
                self.clear_trade()  # [X4]
            if self.m5_block is not None:
                result = self.check_entry(ctx, minutes, current, close, bos, round_price)  # [E6]
        self.m1.confirm(current, close)  # [D1] [D6]

        if split < len(times):
            self.advance_m5(higher, times, split, len(times), round_price)
        return result
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
