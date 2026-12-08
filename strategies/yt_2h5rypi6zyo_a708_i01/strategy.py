"""高週期主擺動位回踩與雙底雙頂策略。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "pullback_bars": 2,
    "atr_period": 14,
    "stop_atr_mult": 1.0,
    "pullback_atr_mult": 1.0,
    "merge_atr_mult": 0.1,
    "target_pivot_side": 1,
}
RANGES = {'pullback_bars': (2, 4), 'atr_period': (10, 20), 'stop_atr_mult': (0.75, 1.25), 'pullback_atr_mult': (0.75, 1.5), 'merge_atr_mult': (0.05, 0.2), 'target_pivot_side': (1, 3)}

# [D2] [D3]
HIGHER_TIMEFRAMES = {"H1": "H4", "H4": "D1"}
TUNING_TIMEFRAMES = ("H1", "H4")
TIME_DTYPE = "datetime64[ns]"


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: Price | None
    high: Price | None
    low: Price | None
    close: Price | None
    bid_close: float | None
    ask_close: float | None
    valid: bool


@dataclass(frozen=True)
class TargetPivot:
    close_time: np.datetime64
    price: Price
    neighbors: tuple[Price, ...]


def price_value(round_price, value):
    # [D1]
    if value is None or not isfinite(value):
        return None
    value = float(value)
    return Price(value, round_price(value))


def extreme(earlier, later, direction):
    # [D1] 取整同價時保留先出現的原值。
    if earlier is None or direction * later.rounded > direction * earlier.rounded:
        return later
    return earlier


def intersects(bar, low, high):
    # [D1] [E2] [E3] [E4]
    return bar.low.rounded <= high.rounded and bar.high.rounded >= low.rounded


def midpoint(frame, bid_field, ask_field, first):
    # [D1]
    return (frame[bid_field].to_numpy()[first:] + frame[ask_field].to_numpy()[first:]) / 2


def new_bars(frame, after, round_price, decision):
    # [D1] [D3] 時鐘閘口只交出已收盤根，依收盤時間去除已處理的根。
    if len(frame) == 0:
        return
    times = frame["close_time"].to_numpy(dtype=TIME_DTYPE)
    first = times.searchsorted(after, side="right") if after is not None else 0
    if first == len(times):
        return
    opens = frame["open_time"].to_numpy(dtype=TIME_DTYPE)[first:]
    bid = frame["bid_close"].to_numpy()[first:]
    ask = frame["ask_close"].to_numpy()[first:]
    closes = (bid + ask) / 2
    highs = midpoint(frame, "bid_high", "ask_high", first)
    lows = midpoint(frame, "bid_low", "ask_low", first)
    open_prices = midpoint(frame, "bid_open", "ask_open", first) if decision else None
    for i, close_time in enumerate(times[first:]):
        high = price_value(round_price, highs[i])
        low = price_value(round_price, lows[i])
        close = price_value(round_price, closes[i])
        open_px = price_value(round_price, open_prices[i]) if decision else None
        # [D5]
        valid = (high is not None and low is not None and close is not None
                 and (not decision or open_px is not None))
        yield Bar(opens[i], close_time, open_px, high, low, close,
                  float(bid[i]), float(ask[i]), valid)


class WilderAtr:
    def __init__(self, period):
        self.period = period
        self.initial_bars = []
        self.prev_close = None
        self.value = None

    def advance(self, bar):
        # [D5] atr 的 SMA 種子排除第一根，後續依指定 Wilder 公式推進。
        if not bar.valid:
            self.initial_bars.clear()
            self.prev_close = None
            self.value = None
            return
        high, low, close = bar.high.raw, bar.low.raw, bar.close.raw
        if self.value is None:
            self.initial_bars.append((high, low, close))
            if len(self.initial_bars) == self.period + 1:
                highs, lows, closes = zip(*self.initial_bars)
                self.value = atr(highs, lows, closes, self.period)
                self.initial_bars.clear()
        else:
            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
            self.value = (self.value * (self.period - 1) + tr) / self.period
        self.prev_close = close


def add_bar_prices(prices, bar, prefix="", suffix=""):
    if bar is not None:
        prices[f"{prefix}open_px{suffix}"] = bar.open_px
        prices[f"{prefix}high{suffix}"] = bar.high
        prices[f"{prefix}low{suffix}"] = bar.low
        prices[f"{prefix}close{suffix}"] = bar.close


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if name not in RANGES:
                if type(value) is not type(default) or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            allowed_types = (int, np.integer) if isinstance(lower, int) else (
                int, float, np.integer, np.floating
            )
            if isinstance(value, (bool, np.timedelta64)) or not isinstance(value, allowed_types):
                raise ValueError(f"{name} 的參數型別不符")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 須介於 {lower} 與 {upper}（含端點）")
            values[name] = type(lower)(value)
        self.params = values
        self.decision_atr = WilderAtr(values["atr_period"])
        self.structure_atr = WilderAtr(values["atr_period"])
        self.decision_bar = None
        self.structure_bar = None
        self.structure_prev = None
        self.structure_prev_atr = None
        self.structure_start = None
        self.direction = 0
        self.range_low = None
        self.range_high = None
        self.defense = None
        self.push_bar = None
        self.retracement = None
        self.pullback_count = 0
        self.pullback_locked = False
        self.has_trade_level = False
        self.last_level = None
        self.zone_low = None
        self.zone_high = None
        self.zone_time = None
        self.zone_prices = {}
        self.structure_prices = {}
        self.pivot_window = []
        self.target_pivots = []
        self.candidate_bar = None
        self.first_wick = None
        self.termination_body = None
        self.pattern_extreme = None
        self.departure_bar = None
        self.departure_prev_close = None
        self.retest_bar = None

    def on_bar(self, ctx):
        # [D2] [D3] 每輪只使用該判定週期配對的高週期。
        higher_tf = HIGHER_TIMEFRAMES.get(ctx.timeframe)
        if higher_tf is None:
            raise ValueError(f"判定週期須為 H1 或 H4，收到 {ctx.timeframe}")
        atr_count = self.params["atr_period"] + 1
        pivot_count = self.params["target_pivot_side"] * 2 + 1
        decision = ctx.bars(ctx.timeframe, atr_count)
        if len(decision) == 0:
            return None
        if self.structure_start is None:
            # [D6]
            self.structure_start = decision["open_time"].to_numpy(dtype=TIME_DTYPE)[-1]

        structure = ctx.bars(higher_tf, max(atr_count, pivot_count))
        after = self.structure_bar.close_time if self.structure_bar is not None else None
        for bar in new_bars(structure, after, ctx.round_price, decision=False):
            self.advance_structure(ctx, bar)

        # [D3] [D5] 判定週期歷史根只推進 ATR，型態從當前判定根開始。
        after = self.decision_bar.close_time if self.decision_bar is not None else None
        previous = self.decision_bar
        previous_atr = self.decision_atr.value
        for bar in new_bars(decision, after, ctx.round_price, decision=True):
            previous = self.decision_bar
            previous_atr = self.decision_atr.value
            self.decision_atr.advance(bar)
            self.decision_bar = bar
        if self.decision_bar is not None and self.decision_bar.close_time != after:
            return self.advance_pattern(ctx, self.decision_bar, previous, previous_atr)
        return None

    def advance_structure(self, ctx, bar):
        # [D3] [D5] [D6]
        self.structure_prev = self.structure_bar
        self.structure_prev_atr = self.structure_atr.value
        self.structure_bar = bar
        self.structure_atr.advance(bar)
        self.structure_prices = {}
        if bar.open_time < self.structure_start:
            return
        if not bar.valid:
            if not self.pullback_locked:
                self.pullback_count = 0
        elif self.range_high is None:
            if self.structure_atr.value is not None:
                self.range_low, self.range_high = bar.low, bar.high
        elif self.direction == 0:
            self.advance_range(ctx, bar)
        else:
            self.advance_trend(ctx, bar)
        self.advance_pivots(bar)

    def advance_range(self, ctx, bar):
        # [D6] [D8] [F2]
        self.structure_prices = {"range_high": self.range_high, "range_low": self.range_low}
        if bar.close.rounded > self.range_high.rounded:
            direction, defense, level = 1, self.range_low, self.range_high
        elif bar.close.rounded < self.range_low.rounded:
            direction, defense, level = -1, self.range_high, self.range_low
        else:
            return
        self.direction = direction
        self.defense = defense
        self.start_push(bar)
        if self.has_trade_level:
            self.set_zone(ctx, level, bar)

    def start_push(self, bar):
        # [D4] [D7]
        self.push_bar = bar
        self.retracement = None
        self.pullback_count = 0
        self.pullback_locked = False

    def advance_trend(self, ctx, bar):
        # [D4] [D7] 多空共用同一執行順序。
        direction = self.direction
        push = self.push_bar.high if direction == 1 else self.push_bar.low
        extension = bar.high if direction == 1 else bar.low
        opposite = bar.low if direction == 1 else bar.high
        self.structure_prices = {"defense": self.defense, "push": push}
        if direction * bar.close.rounded < direction * self.defense.rounded:
            # [D8] [F2] 防守判定先於推進更新，失效根納入反向極值。
            tail = extreme(self.retracement, opposite, -direction)
            self.range_low, self.range_high = (tail, push) if direction == 1 else (push, tail)
            self.direction = 0
            self.last_level = None
            self.zone_low = None
            self.zone_high = None
            self.zone_time = None
            self.zone_prices = {}
            self.target_pivots.clear()
            self.reset_pattern()
            return
        if self.pullback_locked:
            if direction * bar.close.rounded > direction * push.rounded:
                # [D7] 突破根不納入剛確認的回調極值。
                self.defense = self.retracement
                self.set_zone(ctx, push, bar)
                self.start_push(bar)
            else:
                self.structure_prices["retracement_prev"] = self.retracement
                self.retracement = extreme(self.retracement, opposite, -direction)
            return
        if direction * extension.rounded > direction * push.rounded:
            self.start_push(bar)
            return

        # [D5] [D7]
        self.structure_prices["retracement_prev"] = self.retracement
        self.retracement = extreme(self.retracement, opposite, -direction)
        previous = self.structure_prev
        if (previous is not None and previous.valid
                and direction * bar.close.rounded < direction * previous.close.rounded):
            self.pullback_count += 1
        else:
            self.pullback_count = 0
        high_atr = self.structure_atr.value
        if self.pullback_count >= self.params["pullback_bars"] and high_atr is not None:
            move = price_value(ctx.round_price, direction * (push.raw - self.retracement.raw))
            minimum = price_value(ctx.round_price, high_atr * self.params["pullback_atr_mult"])
            self.structure_prices.update(retracement=self.retracement, pullback_move=move, pullback_minimum=minimum)
            self.pullback_locked = move.rounded >= minimum.rounded

    def set_zone(self, ctx, level, bar):
        # [D9] 盤整會清空可供合併的前主位，同向延續才保留。
        older = self.last_level
        self.zone_low = self.zone_high = level
        self.zone_prices = {"broken_level": level, "breakout_close": bar.close}
        high_atr = self.structure_atr.value
        if older is not None and high_atr is not None:
            distance = price_value(ctx.round_price, abs(level.raw - older.raw))
            limit = price_value(ctx.round_price, high_atr * self.params["merge_atr_mult"])
            self.zone_prices.update(previous_broken_level=older, level_distance=distance, level_merge_limit=limit)
            if distance.rounded <= limit.rounded:
                self.zone_low = extreme(older, level, -1)
                self.zone_high = extreme(older, level, 1)
        self.last_level = level
        self.has_trade_level = True
        self.zone_time = bar.close_time
        self.target_pivots.clear()
        self.reset_pattern()

    def advance_pivots(self, bar):
        # [X3] 按收盤次序保存定長窗口，等右側各根收盤才確認。
        side = self.params["target_pivot_side"]
        width = side * 2 + 1
        self.pivot_window.append(bar)
        if len(self.pivot_window) > width:
            self.pivot_window.pop(0)
        if len(self.pivot_window) < width or self.zone_time is None:
            return
        center = self.pivot_window[side]
        if center.close_time < self.zone_time:
            return
        # 局部頂只比較各根的 H，局部底只比較各根的 L。
        neighbors = self.pivot_window[:side] + self.pivot_window[side + 1:]
        if self.direction == 1:
            price = center.high
            bound = self.zone_high
            sides = tuple(neighbor.high for neighbor in neighbors)
        else:
            price = center.low
            bound = self.zone_low
            sides = tuple(neighbor.low for neighbor in neighbors)
        direction = self.direction
        if (price is not None and direction * price.rounded > direction * bound.rounded
                and all(value is not None and direction * price.rounded > direction * value.rounded
                        for value in sides)):
            self.target_pivots.append(TargetPivot(center.close_time, price, sides))
            # 只會排除推進極值所在的一根，保存最近兩個候選便足以選值。
            if len(self.target_pivots) > 2:
                self.target_pivots.pop(0)

    def reset_pattern(self):
        # [D8] [D9] [E5]
        self.candidate_bar = None
        self.first_wick = None
        self.termination_body = None
        self.pattern_extreme = None
        self.departure_bar = None
        self.departure_prev_close = None
        self.retest_bar = None

    def set_candidate(self, bar):
        # [E1] [E2] 開盤先於收盤，同價時保留開盤原值。
        direction = self.direction
        self.candidate_bar = bar
        self.first_wick = bar.low if direction == 1 else bar.high
        self.termination_body = extreme(bar.open_px, bar.close, -direction)
        self.pattern_extreme = self.first_wick

    def consider_touch(self, bar):
        # [E1] [E2] [E5]
        if bar.open_time >= self.zone_time and intersects(bar, self.zone_low, self.zone_high):
            self.set_candidate(bar)

    def advance_pattern(self, ctx, bar, previous, previous_atr):
        if not bar.valid:  # [D5] [E5]
            self.reset_pattern()
            return None
        if self.direction == 0 or self.zone_time is None:  # [F1] [F2]
            return None
        if self.candidate_bar is None:
            self.consider_touch(bar)
            return None
        direction = self.direction
        wick = bar.low if direction == 1 else bar.high
        if self.departure_bar is None:
            # [E2] 更新候選的根與離區根分開。
            if direction * wick.rounded < direction * self.first_wick.rounded:
                self.set_candidate(bar)
            elif (direction * wick.rounded > direction * self.termination_body.rounded
                  and previous is not None and previous.valid
                  and direction * bar.close.rounded > direction * previous.close.rounded):
                self.departure_bar = bar
                self.departure_prev_close = previous.close
            return None

        # [E1] [E3] [E4] [E5]
        if direction * bar.close.rounded < direction * self.first_wick.rounded:
            self.reset_pattern()
            self.consider_touch(bar)
            return None
        self.pattern_extreme = extreme(self.pattern_extreme, wick, -direction)
        if self.retest_bar is None:
            low, high = (self.first_wick, self.termination_body) if direction == 1 else (
                self.termination_body, self.first_wick)
            if intersects(bar, low, high):
                self.retest_bar = bar
            return None
        if direction * bar.close.rounded <= direction * bar.open_px.rounded:
            return None
        instruction = self.opening_order(ctx, bar, previous, previous_atr)
        self.reset_pattern()  # [E5]
        return instruction

    def target_price(self, ctx):
        # [X1] [X2] [X3]
        direction = self.direction
        base = self.push_bar.high if direction == 1 else self.push_bar.low
        for pivot in reversed(self.target_pivots):
            if pivot.close_time == self.push_bar.close_time:
                continue
            distance = price_value(ctx.round_price, abs(pivot.price.raw - base.raw))
            limit = price_value(ctx.round_price, self.structure_atr.value * self.params["merge_atr_mult"])
            target = base
            if distance.rounded <= limit.rounded:
                if pivot.close_time < self.push_bar.close_time:
                    target = extreme(pivot.price, base, -direction)
                else:
                    target = extreme(base, pivot.price, -direction)
            return target, base, pivot, distance, limit
        return base, base, None, None, None

    def opening_order(self, ctx, bar, previous, previous_atr):
        # [D5] [E5] [F3]
        decision_atr = self.decision_atr.value
        structure_atr = self.structure_atr.value
        if (decision_atr is None or structure_atr is None
                or ctx.position is not None or ctx.order is not None):
            return None
        direction = self.direction
        # [S1] [S2]
        stop_offset = decision_atr * self.params["stop_atr_mult"]
        stop = price_value(ctx.round_price, self.pattern_extreme.raw - direction * stop_offset)
        target, base, pivot, distance, limit = self.target_price(ctx)
        quote = price_value(ctx.round_price, bar.ask_close if direction == 1 else bar.bid_close)
        # [F3]
        if stop is None or quote is None or not (
                direction * stop.rounded < direction * quote.rounded < direction * target.rounded):
            return None

        # 快照只記錄實際用過的價位及其來源。
        prices = {
            **self.zone_prices,
            **{f"higher_{name}": value for name, value in self.structure_prices.items()},
            "stop": stop, "target": target, "target_base": base, "entry_quote": quote,
            "target_distance": distance, "target_merge_limit": limit,
            "zone_low": self.zone_low, "zone_high": self.zone_high,
            "first_wick": self.first_wick, "termination_body": self.termination_body,
            "pattern_extreme": self.pattern_extreme,
            "departure_close_prev": self.departure_prev_close,
            "atr": price_value(ctx.round_price, decision_atr),
            "atr_prev": price_value(ctx.round_price, previous_atr),
            "higher_atr": price_value(ctx.round_price, structure_atr),
            "higher_atr_prev": price_value(ctx.round_price, self.structure_prev_atr),
        }
        if previous is not None:
            prev_quote = previous.ask_close if direction == 1 else previous.bid_close
            prices["entry_quote_prev"] = price_value(ctx.round_price, prev_quote)
        add_bar_prices(prices, bar)
        add_bar_prices(prices, previous, suffix="_prev")
        add_bar_prices(prices, self.structure_bar, prefix="higher_")
        add_bar_prices(prices, self.structure_prev, prefix="higher_", suffix="_prev")
        add_bar_prices(prices, self.candidate_bar, prefix="candidate_")
        add_bar_prices(prices, self.departure_bar, prefix="departure_")
        add_bar_prices(prices, self.retest_bar, prefix="retest_")
        snapshot = {
            "atr_method": "wilder",
            "atr_seed": "sma_of_tr_excluding_first_valid_bar",
            "higher_pullback_count": self.pullback_count,
            "higher_pullback_count_minimum": self.params["pullback_bars"],
            "higher_structure_start": str(self.structure_start),
            "higher_close_time": str(self.structure_bar.close_time),
            "breakout_close_time": str(self.zone_time),
            "target_base_close_time": str(self.push_bar.close_time),
            "candidate_close_time": str(self.candidate_bar.close_time),
            "departure_close_time": str(self.departure_bar.close_time),
            "retest_close_time": str(self.retest_bar.close_time),
            "confirmation_open_time": str(bar.open_time),
            "confirmation_close_time": str(bar.close_time),
        }
        if pivot is not None:
            snapshot["target_pivot_close_time"] = str(pivot.close_time)
            prices["target_pivot"] = pivot.price
            for i, neighbor in enumerate(pivot.neighbors):
                prices[f"target_pivot_neighbor_{i + 1}"] = neighbor
        for name, value in prices.items():
            if value is not None:
                snapshot[name] = value.raw
                snapshot[f"{name}_r"] = value.rounded

        # [E5] [X4] [P1] 平台執行市價進場及固定止損止盈，使用全額基礎倉位。
        return Open("long" if direction == 1 else "short", stop=stop.raw, target=target.raw,
                    indicators=snapshot, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
