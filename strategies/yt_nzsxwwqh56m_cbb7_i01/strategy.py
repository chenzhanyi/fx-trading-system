"""H1 三類結構突破回踩。"""

from dataclasses import dataclass
from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "structure_lookback": 48,
    "pivot_span": 2,
    "atr_period": 14,
    "zone_atr": 0.3,
    "flat_tests": 2,
    "wick_body_ratio": 2,
    "opposite_wick_ratio": 1,
    "require_two_candles": False,
    "entry_fraction": 1,
    "stop_atr": 0.2,
    "min_stop_buffer": 0.1,
    "reward_risk": 1.5,
    "risk_pct": 2,
}

EURUSD_POINT = float("0.0001")  # [S3] 基本信息指定的品種點值。


class Price(NamedTuple):
    raw: float
    rounded: float


@dataclass(frozen=True)
class Candle:
    index: int
    close_time: object
    open_px: Price
    high: Price
    low: Price
    close: Price
    bid_close: float
    ask_close: float


@dataclass(frozen=True)
class StructureBreak:
    kind: str
    level: Price
    base: Candle


@dataclass(frozen=True)
class Candidate:
    direction: str
    structure: StructureBreak
    zone_low: Price
    zone_high: Price
    atr_value: float

    @property
    def inner(self):
        return self.zone_low if self.direction == "long" else self.zone_high

    @property
    def outer(self):
        return self.zone_high if self.direction == "long" else self.zone_low


class CandleShape(NamedTuple):
    body: Price
    lower_wick: Price
    upper_wick: Price
    min_wick: Price
    max_opposite_wick: Price


def priced(value, round_price):
    return Price(float(value), round_price(value))  # [D1]


def crosses(direction, previous, current, level):
    if direction == "long":  # [E1] [E3] [F2]
        return previous.close.rounded <= level.rounded < current.close.rounded
    # [E2] [E3] [F2]
    return current.close.rounded < level.rounded <= previous.close.rounded


def record_prices(snapshot, values, suffix=""):
    for name, price in values.items():
        key = name + suffix
        snapshot[key] = price.raw
        snapshot[f"{key}_r"] = price.rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        settings = {**DEFAULTS, **params}
        for name, value in settings.items():
            if name == "require_two_candles":
                if type(value) is not bool:
                    raise ValueError(f"{name} 必須是布林值")
            elif type(value) not in (int, float):
                raise ValueError(f"{name} 必須是數字")
            elif name == "reward_risk":
                if not DEFAULTS[name] <= value <= 2:
                    raise ValueError(f"{name} 超出允許範圍")
            elif value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            else:
                settings[name] = DEFAULTS[name]

        self.params = settings
        self.window_size = max(settings["structure_lookback"], settings["atr_period"] + 1)
        self.swing_limit = max(2, settings["flat_tests"])
        self.history = []
        # 環形緩衝區存原值高低收及取整高低，鏡像一份以便跨尾端取連續窗口。
        self.window_prices = np.empty((2 * self.window_size, 2 + 1 + 2))
        self.swing_highs = []
        self.swing_lows = []
        self.candidate = None
        self.candidate_active = False
        self.activation_bar = None
        self.activation_prev = None
        self.activation_level = None
        self.pullback_low = None
        self.pullback_high = None
        self.confirmation = None

    def on_bar(self, ctx):
        # [D1] [X3] H1 收盤推進，跨休市仍沿用狀態。
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        bars = ctx.bars("H1", self.window_size + 1)
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy()
        start = 0
        index = 0
        if self.history:
            last = self.history[-1]
            if times[-1] <= last.close_time:
                return None
            start = int(times.searchsorted(last.close_time, side="right"))
            index = last.index + 1

        bid_close = bars["bid_close"].to_numpy()[start:]
        ask_close = bars["ask_close"].to_numpy()[start:]
        mids = {
            field: (bars[f"bid_{field}"].to_numpy()[start:] + bars[f"ask_{field}"].to_numpy()[start:]) / 2
            for field in ("open", "high", "low")
        }  # [D1]
        mids["close"] = (bid_close + ask_close) / 2
        round_price = ctx.round_price
        decision_time = ctx.now
        instruction = None
        for offset, close_time in enumerate(times[start:]):
            candle = Candle(
                index + offset,
                close_time,
                priced(mids["open"][offset], round_price),
                priced(mids["high"][offset], round_price),
                priced(mids["low"][offset], round_price),
                priced(mids["close"][offset], round_price),
                float(bid_close[offset]),
                float(ask_close[offset]),
            )
            instruction = self.process_candle(ctx, candle, close_time == decision_time)
            # [D2] 當前根判定完成後才進入下一次判定的歷史。
            self.remember_candle(candle)
        return instruction

    def prices_between(self, start, end):
        offset = start % self.window_size
        return self.window_prices[offset:offset + end - start].T

    def remember_candle(self, candle):
        offset = candle.index % self.window_size
        values = (candle.high.raw, candle.low.raw, candle.close.raw,
                  candle.high.rounded, candle.low.rounded)
        self.window_prices[offset] = values
        self.window_prices[offset + self.window_size] = values
        self.history.append(candle)
        if len(self.history) > self.window_size:
            del self.history[0]

        # [D2] 只確認最新一根已備齊右側 K 線的中心，並淘汰超出窗口的擺點。
        span = self.params["pivot_span"]
        if len(self.history) < 2 * span + 1:
            return
        center = self.history[-span - 1]
        neighbors = self.history[-2 * span - 1:-span - 1] + self.history[-span:]
        if all(center.high.rounded > bar.high.rounded for bar in neighbors):
            self.swing_highs.append(center)
        if all(center.low.rounded < bar.low.rounded for bar in neighbors):
            self.swing_lows.append(center)

        first_center = candle.index - self.params["structure_lookback"] + 1 + span
        for points in (self.swing_highs, self.swing_lows):
            while points and (len(points) > self.swing_limit or points[0].index < first_center):
                del points[0]

    def trend_break(self, direction, previous, current):
        # [D4] 同一中心若同時是高低擺點，嚴格的時序條件會排除該組合。
        if len(self.swing_highs) < 2 or len(self.swing_lows) < 2:
            return None
        first_high, second_high = self.swing_highs[-2:]
        first_low, second_low = self.swing_lows[-2:]
        if direction == "long":
            if (first_high.close_time < first_low.close_time < second_high.close_time < second_low.close_time
                    and second_high.high.rounded > first_high.high.rounded
                    and second_low.low.rounded > first_low.low.rounded
                    and crosses(direction, previous, current, second_high.high)):
                return StructureBreak("trend", second_high.high, second_high)
        elif (first_low.close_time < first_high.close_time < second_low.close_time < second_high.close_time
              and second_low.low.rounded < first_low.low.rounded
              and second_high.high.rounded < first_high.high.rounded
              and crosses(direction, previous, current, second_low.low)):
            return StructureBreak("trend", second_low.low, second_low)
        return None

    def range_break(self, round_price, direction, previous, current, width):
        tests = self.params["flat_tests"]
        if len(self.swing_highs) < tests or len(self.swing_lows) < tests:
            return None  # [E3]
        highs = self.swing_highs[-tests:]
        lows = self.swing_lows[-tests:]
        # [D5] [D6] 時序交替、中心互異且高低側分開。
        sides = [(bar, True) for bar in highs] + [(bar, False) for bar in lows]
        order = sorted(sides, key=lambda point: point[0].close_time)
        if any(a.close_time == b.close_time or side_a == side_b
               for (a, side_a), (b, side_b) in zip(order, order[1:])):
            return None
        if min(bar.high.rounded for bar in highs) <= max(bar.low.rounded for bar in lows):
            return None

        first_index = order[0][0].index
        high_values, low_values, _, high_rounded, low_rounded = self.prices_between(first_index, current.index)
        highest, lowest = float(high_values.max()), float(low_values.min())
        # [D1] [D5] [D6] 原值區間極值用於距離，取整同價時用最新根作區域基準。
        if direction == "long":
            latest_offset = int(high_rounded[::-1].argmax())
            base = self.history[-1 - latest_offset]
            level = Price(highest, base.high.rounded)
            horizontal_distances = (highest - bar.high.raw for bar in highs)
            opposite_distances = (bar.low.raw - lowest for bar in lows)
            sloped = all(a.low.rounded < b.low.rounded for a, b in zip(lows, lows[1:]))
        else:
            latest_offset = int(low_rounded[::-1].argmin())
            base = self.history[-1 - latest_offset]
            level = Price(lowest, base.low.rounded)
            horizontal_distances = (bar.low.raw - lowest for bar in lows)
            opposite_distances = (highest - bar.high.raw for bar in highs)
            sloped = all(a.high.rounded > b.high.rounded for a, b in zip(highs, highs[1:]))
        if not crosses(direction, previous, current, level):
            return None
        if not all(round_price(distance) <= width.rounded for distance in horizontal_distances):
            return None
        if sloped:  # [D6] [E3] 同一區間同時屬於兩類時，三角形優先。
            kind = "triangle"
        elif all(round_price(distance) <= width.rounded for distance in opposite_distances):  # [D5]
            kind = "range"
        else:
            return None
        return StructureBreak(kind, level, base)

    def initial_break(self, round_price, previous, current):
        if len(self.history) < self.window_size or current.close.rounded == previous.close.rounded:
            return None  # [E3]
        direction = "long" if current.close.rounded > previous.close.rounded else "short"
        # [D3] 使用突破前的 ATR，並保留計算首根 TR 所需的前收盤。
        period = self.params["atr_period"]
        high, low, close, _, _ = self.prices_between(current.index - period - 1, current.index)
        atr_value = atr(high, low, close, period)
        if not isfinite(atr_value):
            return None  # [E3]
        width = priced(self.params["zone_atr"] * atr_value, round_price)

        trend = self.trend_break(direction, previous, current)
        horizontal = self.range_break(round_price, direction, previous, current, width)
        # [E3] 依區域基準根的收盤時間選取，時間相等時盤整與三角形優先於趨勢。
        chosen = trend
        if horizontal is not None and (trend is None or horizontal.base.close_time >= trend.base.close_time):
            chosen = horizontal
        if chosen is None:
            return None
        if (self.candidate is not None and self.candidate.direction == direction
                and self.candidate.structure.level.rounded == chosen.level.rounded):
            return None  # [E3] 同方向、同價保留原候選及其狀態。

        # [D7] 區域從指定基準根的影線與實體邊緣計算。
        bar = chosen.base
        if direction == "long":
            zone_low = max(bar.open_px.raw, bar.close.raw) - width.raw
            zone_high = bar.high.raw + width.raw
        else:
            zone_low = bar.low.raw - width.raw
            zone_high = min(bar.open_px.raw, bar.close.raw) + width.raw
        return Candidate(direction, chosen, priced(zone_low, round_price),
                         priced(zone_high, round_price), atr_value)

    def reset_pullback(self):
        self.pullback_low = None
        self.pullback_high = None
        self.confirmation = None

    def activate(self, candidate, previous, current, level):
        self.candidate = candidate
        self.candidate_active = True
        self.activation_bar = current
        self.activation_prev = previous
        self.activation_level = level
        self.reset_pullback()  # [E3] [F2]

    def candle_shape(self, candle, round_price):
        # [D8] 用原始 OHLC 計算實體、影線與門檻，再對各比較量取整。
        body_low = min(candle.open_px.raw, candle.close.raw)
        body_high = max(candle.open_px.raw, candle.close.raw)
        body = body_high - body_low
        return CandleShape(
            priced(body, round_price),
            priced(body_low - candle.low.raw, round_price),
            priced(candle.high.raw - body_high, round_price),
            priced(self.params["wick_body_ratio"] * body, round_price),
            priced(self.params["opposite_wick_ratio"] * body, round_price),
        )

    def retest(self, ctx, candidate, current):
        # [S3] 突破後的每根有效 K 線都納入極值，包括尚未觸區的 K 線。
        previous_extremes = self.pullback_low, self.pullback_high
        self.pullback_low = (current.low.raw if self.pullback_low is None
                             else min(current.low.raw, self.pullback_low))
        self.pullback_high = (current.high.raw if self.pullback_high is None
                              else max(current.high.raw, self.pullback_high))
        before = self.confirmation
        self.confirmation = None
        # [E5]
        if not (current.low.rounded <= candidate.zone_high.rounded
                and current.high.rounded >= candidate.zone_low.rounded):
            return None

        shape = self.candle_shape(current, ctx.round_price)
        zero = ctx.round_price(0)
        if candidate.direction == "long":  # [D8] [E6]
            same_body = current.close.rounded > current.open_px.rounded
            wick, opposite = shape.lower_wick, shape.upper_wick
        else:  # [D8] [E7]
            same_body = current.close.rounded < current.open_px.rounded
            wick, opposite = shape.upper_wick, shape.lower_wick
        reversal = (wick.rounded > zero and wick.rounded >= shape.min_wick.rounded
                    and opposite.rounded <= shape.max_opposite_wick.rounded)
        self.confirmation = same_body, reversal
        # [E8] 只有上一根在本次啟用後仍可用且觸區，才留下配對狀態。
        if self.params["require_two_candles"]:
            if before is None or not ((before[0] and reversal) or (before[1] and same_body)):
                return None
        elif not (same_body or reversal):
            return None
        return shape, previous_extremes

    def process_candle(self, ctx, current, is_current):
        if not self.history:
            return None
        previous = self.history[-1]
        candidate = self.candidate
        if candidate is not None:
            # [F1] [F2] [E3] 先失效、再檢查回踩，最後才嘗試重新啟用。
            close = current.close.rounded
            inner = candidate.inner.rounded
            invalid = close < inner if candidate.direction == "long" else close > inner
            if self.candidate_active and invalid:
                self.candidate_active = False
                self.reset_pullback()

            if self.candidate_active:
                if current.close_time > self.activation_bar.close_time:  # [E4]
                    signal = self.retest(ctx, candidate, current)
                    if signal is not None:
                        instruction = None
                        # [E9] 信號只消耗一次，持倉與掛單狀態只限制指令發送。
                        if is_current and ctx.position is None and ctx.order is None:
                            instruction = self.entry_order(ctx, candidate, previous, current, *signal)
                        self.candidate = None
                        self.candidate_active = False
                        self.activation_bar = None
                        self.activation_prev = None
                        self.activation_level = None
                        self.reset_pullback()
                        return instruction
            elif crosses(candidate.direction, previous, current, candidate.outer):  # [F2]
                self.activate(candidate, previous, current, candidate.outer)
                return None

        # [E3] 沒有信號且未重新啟用，才允許當前根建檔。
        new_candidate = self.initial_break(ctx.round_price, previous, current)
        if new_candidate is not None:
            self.activate(new_candidate, previous, current, new_candidate.structure.level)
        return None

    def entry_order(self, ctx, candidate, previous, current, shape, previous_extremes):
        # [S3] [X1] [X2] 止損與固定止盈以原值計算及提交。
        atr_buffer = self.params["stop_atr"] * candidate.atr_value
        minimum_buffer = self.params["min_stop_buffer"] * EURUSD_POINT
        buffer = max(atr_buffer, minimum_buffer)
        if candidate.direction == "long":  # [S1]
            stop = self.pullback_low - buffer
            reference = current.ask_close
            risk = reference - stop
            target = reference + self.params["reward_risk"] * risk
        else:  # [S2]
            stop = self.pullback_high + buffer
            reference = current.bid_close
            risk = stop - reference
            target = reference - self.params["reward_risk"] * risk

        snapshot = {
            "structure": candidate.structure.kind,
            "base_time": str(candidate.structure.base.close_time),
            "breakout_time": str(self.activation_bar.close_time),
            "atr_method": "sma",
            "reference": reference,
            "risk": risk,
            "stop": stop,
            "target": target,
        }
        round_price = ctx.round_price
        record_prices(snapshot, {
            "atr": priced(candidate.atr_value, round_price),
            "zone_low": candidate.zone_low,
            "zone_high": candidate.zone_high,
            "zone_inner": candidate.inner,
            "zone_outer": candidate.outer,
            "structure_extreme": candidate.structure.level,
            "breakout_level": self.activation_level,
            "breakout_close": self.activation_bar.close,
            "breakout_close_prev": self.activation_prev.close,
            "pullback_low": priced(self.pullback_low, round_price),
            "pullback_high": priced(self.pullback_high, round_price),
            "atr_buffer": priced(atr_buffer, round_price),
            "minimum_buffer": priced(minimum_buffer, round_price),
            "stop_buffer": priced(buffer, round_price),
            "zero_wick": priced(0, round_price),
        })
        if previous_extremes[0] is not None:
            record_prices(snapshot, {
                "pullback_low_prev": priced(previous_extremes[0], round_price),
                "pullback_high_prev": priced(previous_extremes[1], round_price),
            })
        for bar, bar_shape, suffix in ((current, shape, ""),
                                        (previous, self.candle_shape(previous, round_price), "_prev")):
            record_prices(snapshot, {
                "open": bar.open_px,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "body": bar_shape.body,
                "lower_wick": bar_shape.lower_wick,
                "upper_wick": bar_shape.upper_wick,
                "min_wick": bar_shape.min_wick,
                "max_opposite_wick": bar_shape.max_opposite_wick,
            }, suffix)

        # [P1] 基礎風險百分比由回測設定；指令只指定使用基礎倉位的比例。
        # [E9] [X3] 止損及止盈由引擎執行，持倉期間沿用原價。
        return Open(candidate.direction, stop=stop, target=target, indicators=snapshot,
                    size_factor=self.params["entry_fraction"])
