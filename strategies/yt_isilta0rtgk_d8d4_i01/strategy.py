"""日線突破回踩與 H4 RSI 背離波段策略。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import rma


DEFAULTS = {
    "pivot_span": 2,
    "d1_history": 60,
    "rsi_period": 14,
    "rsi_oversold": 30,
    "rsi_overbought": 70,
    "stop_buffer": 5,
    "size_ratio": 1.0,
}
RANGES = {'pivot_span': (1, 3), 'd1_history': (40, 90), 'rsi_period': (10, 20), 'rsi_oversold': (25, 35), 'rsi_overbought': (65, 75), 'stop_buffer': (2, 10), 'size_ratio': (0.5, 1.0)}

POINT_PRICE = float("0.0001")  # [S2] EURUSD 的固定點值
RSI_SCALE = float("100")  # [D4] RSI 的百分尺度


@dataclass(frozen=True)
class Value:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Candle:
    number: int
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: Value
    high: Value
    low: Value
    close: Value
    bid_close: float
    ask_close: float
    rsi: Value | None


@dataclass(frozen=True)
class Pivot:
    candle: Candle
    confirmed_at: np.datetime64
    extreme: Value
    body_edge: Value
    left_extreme: Value
    right_extreme: Value


@dataclass(frozen=True)
class ShapePivot:
    pivot: Pivot
    opposite_before: Pivot | None


@dataclass(frozen=True)
class ZonePair:
    earlier: Pivot
    low: Value
    high: Value
    boundary: float


@dataclass
class DailyCandidates:
    later: Pivot
    pairs: list[ZonePair]
    intervening_close: Value


@dataclass(frozen=True)
class Breakout:
    direction: str
    candle: Candle
    previous: Candle
    pair: ZonePair
    later: Pivot
    intervening_close: Value


def price_value(ctx, raw):
    # [D1] 保留指令及區界的原值，比較使用品種取整。
    raw = float(raw)
    return Value(raw, ctx.round_price(raw) if isfinite(raw) else float("nan"))


def rounded_extreme(values, sign):
    # 缺值也須傳給比較，才能逐根驗證窗口條件。
    return max(values, key=lambda value: sign * value.rounded if isfinite(value.rounded) else float("inf"))


def raw_value(value):
    return value.raw


def mid_prices(frame, first, end):
    # [D1]
    return tuple(
        (frame[bid_field].to_numpy()[first:end] + frame[ask_field].to_numpy()[first:end]) * 0.5
        for bid_field, ask_field in (
            ("bid_open", "ask_open"), ("bid_high", "ask_high"),
            ("bid_low", "ask_low"), ("bid_close", "ask_close"),
        )
    )


def pivots_in_window(window, span):
    # [D2] 這個窗口的最後一根收盤後，才可確認中心分型。
    center = window[span]
    confirmation = window[-1].close_time
    left, right = window[:span], window[span + 1:]
    high_pivot = low_pivot = None

    left_high = rounded_extreme((candle.high for candle in left), 1)
    right_high = rounded_extreme((candle.high for candle in right), 1)
    left_low = rounded_extreme((candle.low for candle in left), -1)
    right_low = rounded_extreme((candle.low for candle in right), -1)
    body = (center.open_px, center.close)
    missing_body = next((value for value in body if not isfinite(value.rounded)), None)

    if center.high.rounded > left_high.rounded and center.high.rounded > right_high.rounded:
        high_pivot = Pivot(
            center, confirmation, center.high,
            missing_body or max(body, key=raw_value), left_high, right_high,
        )
    if center.low.rounded < left_low.rounded and center.low.rounded < right_low.rounded:
        low_pivot = Pivot(
            center, confirmation, center.low,
            missing_body or min(body, key=raw_value), left_low, right_low,
        )
    return high_pivot, low_pivot


def advance_daily_candidates(candle, previous, oldest, groups, direction):
    # [D3] 配對只在晚一個分型確認時建立。收盤首次越過邊界後，
    # 無論當下是否入選，該配對都不再符合「其間從未越界」。
    sign = 1 if direction == "long" else -1
    close_r = sign * candle.close.rounded
    breakout = None
    active = []
    if not isfinite(close_r):
        return breakout, active

    for group in reversed(groups):
        if group.later.candle.number < oldest:
            continue
        selected = None
        while group.pairs and close_r > group.pairs[-1].boundary:
            pair = group.pairs.pop()
            if pair.earlier.candle.number < oldest or group.later.confirmed_at > candle.open_time:
                continue
            if not sign * previous.close.rounded <= pair.boundary:
                continue
            if selected is None or pair.earlier.candle.number > selected.earlier.candle.number:
                selected = pair
        if selected is not None and breakout is None:
            breakout = Breakout(direction, candle, previous, selected, group.later, group.intervening_close)
        if group.pairs:
            if sign * candle.close.rounded > sign * group.intervening_close.rounded:
                group.intervening_close = candle.close
            active.append(group)
    active.reverse()
    return breakout, active


def add_daily_pivot(pivots, groups, later, right, direction):
    # [D3] 晚中心之後、確認時已收盤的右翼也要檢查是否曾越界。
    sign = 1 if direction == "long" else -1
    intervening_close = rounded_extreme((candle.close for candle in right), sign)
    if isfinite(later.body_edge.rounded) and isfinite(intervening_close.rounded):
        pairs = []
        for earlier in pivots:
            if not isfinite(earlier.body_edge.rounded):
                continue
            if direction == "long":
                low = max(earlier.body_edge, later.body_edge, key=raw_value)
                high = min(earlier.extreme, later.extreme, key=raw_value)
                boundary = high.rounded
            else:
                low = max(earlier.extreme, later.extreme, key=raw_value)
                high = min(earlier.body_edge, later.body_edge, key=raw_value)
                boundary = -low.rounded
            if low.rounded <= high.rounded and sign * intervening_close.rounded <= boundary:
                pairs.append(ZonePair(earlier, low, high, boundary))
        if pairs:
            pairs.sort(key=lambda pair: pair.boundary, reverse=True)
            groups.append(DailyCandidates(later, pairs, intervening_close))
    pivots.append(later)


def touches(candle, pair):
    # [F2]
    return candle.low.rounded <= pair.high.rounded and candle.high.rounded >= pair.low.rounded


def record_value(snapshot, name, value):
    snapshot[name] = value.raw if isfinite(value.raw) else None
    snapshot[f"{name}_r"] = value.rounded if isfinite(value.rounded) else None


def record_candle(snapshot, prefix, candle, suffix=""):
    snapshot[f"{prefix}open_time{suffix}"] = str(np.datetime_as_string(candle.open_time, timezone="UTC"))
    snapshot[f"{prefix}close_time{suffix}"] = str(np.datetime_as_string(candle.close_time, timezone="UTC"))
    record_value(snapshot, f"{prefix}open_px{suffix}", candle.open_px)
    record_value(snapshot, f"{prefix}high{suffix}", candle.high)
    record_value(snapshot, f"{prefix}low{suffix}", candle.low)
    record_value(snapshot, f"{prefix}close{suffix}", candle.close)
    if candle.rsi is not None:
        record_value(snapshot, f"{prefix}rsi{suffix}", candle.rsi)


def record_pivot(snapshot, prefix, pivot):
    record_candle(snapshot, prefix, pivot.candle)
    snapshot[f"{prefix}confirmed_at"] = str(np.datetime_as_string(pivot.confirmed_at, timezone="UTC"))
    record_value(snapshot, f"{prefix}extreme", pivot.extreme)
    record_value(snapshot, f"{prefix}body_edge", pivot.body_edge)
    record_value(snapshot, f"{prefix}left_extreme", pivot.left_extreme)
    record_value(snapshot, f"{prefix}right_extreme", pivot.right_extreme)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            bounds = RANGES.get(name)
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 須為布林值")
                if bounds is None and value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                self.params[name] = value
                continue

            if (isinstance(value, (bool, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 須為數值")
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = bounds
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            if integer_range and not isinstance(value, (int, np.integer)):
                raise ValueError(f"{name} 須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 須介於 {lower} 和 {upper} 之間")
            self.params[name] = int(value) if integer_range else float(value)

        self.span = self.params["pivot_span"]
        self.daily_history = self.params["d1_history"]
        self.daily_window = self.daily_history + self.span + 1
        self.rsi_period = self.params["rsi_period"]
        self.pivot_window = 2 * self.span + 1
        self.h4_window = max(self.rsi_period + 1, self.pivot_window)
        self.last_decision = None
        self.daily_bars = []
        self.daily_highs = []
        self.daily_lows = []
        self.resistance_candidates = []
        self.support_candidates = []
        self.h4_bars = []
        self.rsi_previous_close = None
        self.rsi_seed_gains = []
        self.rsi_seed_losses = []
        self.rsi_gain = None
        self.rsi_loss = None
        self.h4_highs = []
        self.h4_lows = []
        self.high_since_pivot = None
        self.low_since_pivot = None
        self.breakout = None
        self.retest = None
        self.target_high = None
        self.target_low = None
        self.used_center = None

    def advance_rsi(self, ctx, close):
        # [D4] 只以首批連續變化作種子，之後沿用前一根的 Wilder 平均。
        previous = self.rsi_previous_close
        self.rsi_previous_close = close
        if not isfinite(close):
            self.rsi_seed_gains.clear()
            self.rsi_seed_losses.clear()
            self.rsi_gain = self.rsi_loss = None
            return None
        if previous is None or not isfinite(previous):
            return None

        delta = close - previous
        gain, loss = max(delta, 0), max(-delta, 0)
        period = self.rsi_period
        if self.rsi_gain is None:
            self.rsi_seed_gains.append(gain)
            self.rsi_seed_losses.append(loss)
            if len(self.rsi_seed_gains) < period:
                return None
            self.rsi_gain = float(rma(self.rsi_seed_gains, period)[-1])
            self.rsi_loss = float(rma(self.rsi_seed_losses, period)[-1])
            self.rsi_seed_gains.clear()
            self.rsi_seed_losses.clear()
        else:
            self.rsi_gain = (self.rsi_gain * (period - 1) + gain) / period
            self.rsi_loss = (self.rsi_loss * (period - 1) + loss) / period

        if self.rsi_loss == 0:
            rsi = RSI_SCALE * 0.5 if self.rsi_gain == 0 else RSI_SCALE
        elif self.rsi_gain == 0:
            rsi = 0
        else:
            rsi = RSI_SCALE - RSI_SCALE / (1 + self.rsi_gain / self.rsi_loss)
        return price_value(ctx, rsi)

    def advance_daily(self, candle):
        # [D3] 先用開盤前已確認的候選判突破，再登記本根才確認的分型。
        previous = self.daily_bars[-1] if self.daily_bars else None
        oldest = candle.number - self.daily_history
        self.daily_highs = [pivot for pivot in self.daily_highs if pivot.candle.number >= oldest]
        self.daily_lows = [pivot for pivot in self.daily_lows if pivot.candle.number >= oldest]
        up, self.resistance_candidates = advance_daily_candidates(
            candle, previous, oldest, self.resistance_candidates, "long",
        )
        down, self.support_candidates = advance_daily_candidates(
            candle, previous, oldest, self.support_candidates, "short",
        )

        self.daily_bars.append(candle)
        if len(self.daily_bars) > self.pivot_window:
            del self.daily_bars[0]
        if len(self.daily_bars) == self.pivot_window:
            high, low = pivots_in_window(self.daily_bars, self.span)
            right = self.daily_bars[-self.span:]
            if high is not None:
                add_daily_pivot(self.daily_highs, self.resistance_candidates, high, right, "long")
            if low is not None:
                add_daily_pivot(self.daily_lows, self.support_candidates, low, right, "short")
        # [D3] 同一收盤相對前收盤只能嚴格上移或嚴格下移。
        return up or down

    def update_zone(self, candle, breakout):
        # [F1] [F2] 新突破取代舊區，越過對側區界時失效。
        current = self.breakout
        if breakout is None:
            if current is None:
                return
            if current.direction == "long" and not candle.close.rounded < current.pair.low.rounded:
                return
            if current.direction == "short" and not candle.close.rounded > current.pair.high.rounded:
                return

        self.breakout = breakout
        self.retest = None
        self.used_center = None
        self.h4_highs.clear()
        self.h4_lows.clear()
        self.high_since_pivot = None
        self.low_since_pivot = None
        # [X1] [X2] 目標計價從突破日的原始高低價開始。
        self.target_high = breakout.candle.high if breakout is not None else None
        self.target_low = breakout.candle.low if breakout is not None else None

    def collect_daily(self, ctx, left, now):
        # [F2] 首次僅用左界以前的 D1 初始化分型與候選，不啟用歷史突破。
        frame = ctx.bars("D1", self.daily_window)
        if not len(frame):
            return
        closes = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        previous = self.daily_bars[-1] if self.daily_bars else None
        first = closes.searchsorted(previous.close_time, side="right") if previous is not None else 0
        end = closes.searchsorted(now, side="right")
        if first >= end:
            return

        opens = frame["open_time"].to_numpy(dtype="datetime64[ns]")
        bids = frame["bid_close"].to_numpy()
        asks = frame["ask_close"].to_numpy()
        number = previous.number + 1 if previous is not None else 0
        for index, prices in enumerate(zip(*mid_prices(frame, first, end)), start=first):
            candle = Candle(
                number, opens[index], closes[index],
                *(price_value(ctx, value) for value in prices),
                float(bids[index]), float(asks[index]), None,
            )
            breakout = self.advance_daily(candle)
            if left < candle.close_time:
                self.update_zone(candle, breakout)
            number += 1

    def advance_h4(self, candle):
        self.h4_bars.append(candle)
        if len(self.h4_bars) > self.pivot_window:
            del self.h4_bars[0]
        if len(self.h4_bars) < self.pivot_window or self.breakout is None:
            return

        # [E2] 保留最近三個同類分型。
        # [E4] [F4] 同時確認兩側時，只取中心嚴格在前的反側分型。
        high, low = pivots_in_window(self.h4_bars, self.span)
        before_high = self.h4_highs[-1].pivot if self.h4_highs else None
        before_low = self.h4_lows[-1].pivot if self.h4_lows else None
        right = self.h4_bars[-self.span:]
        if high is not None:
            self.h4_highs[:] = self.h4_highs[-2:] + [ShapePivot(high, before_low)]
            self.high_since_pivot = rounded_extreme((bar.high for bar in right), 1)
        elif self.high_since_pivot is not None:
            self.high_since_pivot = rounded_extreme((candle.high, self.high_since_pivot), 1)
        if low is not None:
            self.h4_lows[:] = self.h4_lows[-2:] + [ShapePivot(low, before_high)]
            self.low_since_pivot = rounded_extreme((bar.low for bar in right), -1)
        elif self.low_since_pivot is not None:
            self.low_since_pivot = rounded_extreme((candle.low, self.low_since_pivot), -1)

    def advance_retest(self, candle):
        # [X2] 首根合資格觸區的 H4 使目標定稿，該根極值不併入。
        breakout = self.breakout
        if breakout is None or self.retest is not None or candle.open_time < breakout.candle.close_time:
            return
        if touches(candle, breakout.pair):
            self.retest = candle
        else:
            self.target_high = max(self.target_high, candle.high, key=raw_value)
            self.target_low = min(self.target_low, candle.low, key=raw_value)

    def entry(self, ctx, candle):
        # [E5] 持倉由原指令附帶的止損、止盈處理。[S2] [X2]
        if self.retest is None or ctx.position is not None or ctx.order is not None:
            return None
        breakout = self.breakout
        is_long = breakout.direction == "long"
        shape = self.h4_lows if is_long else self.h4_highs
        if len(shape) <= 2:
            return None
        a, b, c = (item.pivot for item in shape)
        if self.used_center == c.candle.number:  # [E5]
            return None
        if not all(
            pivot.candle.open_time >= self.retest.open_time and touches(pivot.candle, breakout.pair)
            for pivot in (a, b, c)
        ):  # [F2]
            return None

        # [E1] A 的 RSI 先越過門檻。
        # [E2] [D4] B 以中心根當時的 RSI 驗證嚴格背離。
        rsi_a, rsi_b = a.candle.rsi, b.candle.rsi
        if rsi_a is None or rsi_b is None or c.candle.rsi is None:
            return None
        limit = "rsi_oversold" if is_long else "rsi_overbought"
        threshold = price_value(ctx, self.params[limit])
        sign = 1 if is_long else -1
        if not (sign * rsi_a.rounded < sign * threshold.rounded
                and sign * b.extreme.rounded < sign * a.extreme.rounded
                and sign * rsi_b.rounded > sign * rsi_a.rounded):
            return None

        # [F3] 以兩側的分型走勢核對次級方向。
        # [F4] 比較 A 之前及 A/B 之間的最後一個反側分型。
        before_a, before_b, before_c = (item.opposite_before for item in shape)
        if before_a is None or before_b is None or before_b.candle.number <= a.candle.number:
            return None
        if (before_a.candle.close_time < breakout.candle.close_time
                or before_b.candle.close_time < breakout.candle.close_time
                or not sign * before_b.extreme.rounded < sign * before_a.extreme.rounded):
            return None

        # [E3] 等待雙底或雙頂及 K 線確認。
        # [E4] C 重測 B 的影線，且從 C 中心之後起形態極值未被穿越。
        if not sign * b.extreme.rounded <= sign * c.extreme.rounded <= sign * b.body_edge.rounded:
            return None
        if before_c is None or before_c.candle.number <= b.candle.number:
            return None
        since_c = self.low_since_pivot if is_long else self.high_since_pivot
        if not sign * since_c.rounded >= min(sign * b.extreme.rounded, sign * c.extreme.rounded):
            return None
        if not sign * candle.close.rounded > sign * candle.open_px.rounded:
            return None

        # [S1] [S2] [X1] [X2] 指令價用原值；[E5] 夾界檢查使用取整值。
        shape_extreme = min((b.extreme, c.extreme), key=lambda value: sign * value.raw)
        stop = price_value(ctx, shape_extreme.raw - sign * self.params["stop_buffer"] * POINT_PRICE)
        target = self.target_high if is_long else self.target_low
        quote = price_value(ctx, candle.ask_close if is_long else candle.bid_close)
        if not sign * stop.rounded < sign * quote.rounded < sign * target.rounded:
            return None

        previous = self.h4_bars[-2]
        previous_quote = price_value(ctx, previous.ask_close if is_long else previous.bid_close)
        snapshot = {"rsi_seed": "sma", "rsi_smoothing": "wilder"}
        record_candle(snapshot, "", candle)
        record_candle(snapshot, "", previous, suffix="_prev")
        for name, pivot in (
            ("a", a), ("b", b), ("c", c), ("before_a", before_a), ("before_b", before_b),
            ("between_b_c", before_c), ("zone_earlier", breakout.pair.earlier), ("zone_later", breakout.later),
        ):
            record_pivot(snapshot, f"{name}_", pivot)
        record_candle(snapshot, "retest_", self.retest)
        record_candle(snapshot, "breakout_", breakout.candle)
        record_value(snapshot, "breakout_close_prev", breakout.previous.close)
        record_value(snapshot, "last_daily_close", self.daily_bars[-1].close)
        record_value(snapshot, "last_daily_close_prev", self.daily_bars[-2].close)
        for name, value in (
            ("zone_low", breakout.pair.low), ("zone_high", breakout.pair.high),
            ("intervening_daily_close", breakout.intervening_close), (limit, threshold),
            ("since_c_extreme", since_c), ("shape_extreme", shape_extreme),
            ("entry_quote", quote), ("entry_quote_prev", previous_quote),
            ("stop", stop), ("target", target),
        ):
            record_value(snapshot, name, value)

        self.used_center = c.candle.number  # [E5]
        # [P1] 使用回測設定的基礎倉位乘固定比例。
        return Open(breakout.direction, stop.raw, target.raw, indicators=snapshot,
                    size_factor=self.params["size_ratio"])  # [E5]

    def on_bar(self, ctx):
        # [D1] [F2] 每次 H4 收盤先更新新收盤的 D1，再判當前 H4。
        frame = ctx.bars("H4", self.h4_window)
        if not len(frame):
            return None
        now = ctx.now.to_datetime64()
        opens = frame["open_time"].to_numpy(dtype="datetime64[ns]")
        closes = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        end = closes.searchsorted(now, side="right")
        if not end:
            return None
        first = closes.searchsorted(self.last_decision, side="right") if self.last_decision is not None else 0
        if first >= end:
            return None
        left = self.last_decision if self.last_decision is not None else opens[end - 1]
        self.collect_daily(ctx, left, now)

        bids = frame["bid_close"].to_numpy()
        asks = frame["ask_close"].to_numpy()
        number = self.h4_bars[-1].number + 1 if self.h4_bars else 0
        for index, prices in enumerate(zip(*mid_prices(frame, first, end)), start=first):
            rsi = self.advance_rsi(ctx, float(prices[-1]))
            candle = Candle(
                number, opens[index], closes[index],
                *(price_value(ctx, value) for value in prices),
                float(bids[index]), float(asks[index]), rsi,
            )
            self.advance_h4(candle)
            if candle.close_time > left:
                self.advance_retest(candle)
            number += 1

        self.last_decision = now
        return self.entry(ctx, self.h4_bars[-1])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
