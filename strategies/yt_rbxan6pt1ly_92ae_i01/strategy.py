"""高低點流動性清掃反轉。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "pivot_span": 2,
    "ltf_lookback": 48,
    "htf_lookback": 24,
    "sweep_min": 2,
    "sweep_max": 5,
    "wick_share": 0.5,
    "stop_buffer": 0.1,
}
RANGES = {'pivot_span': (1, 4), 'ltf_lookback': (24, 72), 'htf_lookback': (16, 36), 'sweep_min': (2, 4), 'sweep_max': (4, 7), 'wick_share': (0.45, 0.7), 'stop_buffer': (0.1, 1.0)}

POINT_VALUE = 0.01
HTF_INTERVAL = "datetime64[30m]"  # [D2] NumPy 時界從 UTC 整點對齊。
TIME_DTYPE = "datetime64[ns]"
QUOTE_COLUMNS = (
    "bid_open", "bid_high", "bid_low", "bid_close",
    "ask_open", "ask_high", "ask_low", "ask_close",
)


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price_pair(round_price, value):
    # [D1]
    raw = float(value)
    return Price(raw, round_price(raw) if isfinite(raw) else float("nan"))


@dataclass(frozen=True)
class Candle:
    time_valid: bool
    opening: Price
    high: Price
    low: Price
    close: Price
    bid_low: float
    ask_high: float
    bid_close: float
    ask_close: float


def make_candle(round_price, quotes, time_valid):
    # [D1] 先以原始買賣價計算中間價。
    bid_opening, bid_high, bid_low, bid_close, ask_opening, ask_high, ask_low, ask_close = quotes
    return Candle(
        time_valid,
        price_pair(round_price, (bid_opening + ask_opening) / 2),
        price_pair(round_price, (bid_high + ask_high) / 2),
        price_pair(round_price, (bid_low + ask_low) / 2),
        price_pair(round_price, (bid_close + ask_close) / 2),
        float(bid_low), float(ask_high), float(bid_close), float(ask_close),
    )


@dataclass(frozen=True)
class Pivot:
    index: int
    price: Price
    left: tuple
    right: tuple


class PivotWindow:
    def __init__(self, lookback, span):
        self.lookback = lookback
        self.span = span
        self.width = 2 * span + 1
        self.count = 0
        self.candles = []
        self.highs = []
        self.lows = []

    def append_candle(self, candle):
        # [D3] 每新增一根，只確認一個候選中心並移除過期的價位。
        self.count += 1
        self.candles.append(candle)
        if len(self.candles) > self.width:
            self.candles.pop(0)
        center_index = self.count - 1 - self.span
        oldest = center_index - self.lookback + 1
        for pivots in (self.highs, self.lows):
            if pivots and pivots[0].index < oldest:
                pivots.pop(0)
        if len(self.candles) < self.width or not all(bar.time_valid for bar in self.candles):
            return
        before = self.candles[:self.span]
        after = self.candles[self.span + 1:]
        center = self.candles[self.span]
        if all(center.high.rounded > bar.high.rounded for bar in before + after):
            self.highs.append(Pivot(center_index, center.high, tuple(bar.high for bar in before),
                                    tuple(bar.high for bar in after)))
        if all(center.low.rounded < bar.low.rounded for bar in before + after):
            self.lows.append(Pivot(center_index, center.low, tuple(bar.low for bar in before),
                                   tuple(bar.low for bar in after)))


@dataclass
class Sweep:
    level: Pivot
    breakout: Candle
    before_breakout: Candle
    extreme: float
    outside_closes: list
    shape: dict | None = None


def real_body(candle):
    # [E4] 實體端點由原始開、收價決定。
    if not candle.time_valid or not (isfinite(candle.opening.raw) and isfinite(candle.close.raw)):
        return None
    body = (candle.opening, candle.close)
    return min(body, key=lambda value: value.raw), max(body, key=lambda value: value.raw)


def record_price(snapshot, key, value):
    if isfinite(value.rounded):
        snapshot[key] = value.raw
        snapshot[f"{key}_r"] = value.rounded


def record_candle(snapshot, candle, prefix="", suffix=""):
    for field, value in (("opening", candle.opening), ("high", candle.high),
                         ("low", candle.low), ("close", candle.close)):
        record_price(snapshot, f"{prefix}{field}{suffix}", value)


def record_pivot(snapshot, key, pivot):
    record_price(snapshot, key, pivot.price)
    snapshot[f"{key}_index"] = pivot.index
    for flank, prices in (("left", pivot.left), ("right", pivot.right)):
        for offset, value in enumerate(prices, 1):
            record_price(snapshot, f"{key}_{flank}_{offset}", value)


def single_shape(round_price, side, candle, previous, wick_share):
    # [E3] [E4]
    body = real_body(candle)
    if body is None:
        return False, {}
    body_low, body_high = body
    full_span = price_pair(round_price, candle.high.raw - candle.low.raw)
    threshold = price_pair(round_price, full_span.raw * wick_share)
    wick_raw = body_low.raw - candle.low.raw if side == 1 else candle.high.raw - body_high.raw
    wick = price_pair(round_price, wick_raw)
    wick_valid = full_span.rounded > 0 and wick.rounded >= threshold.rounded

    prior_body = real_body(previous)
    engulfed = False
    if prior_body is not None:
        prior_low, prior_high = prior_body
        engulfed = (
            side * candle.close.rounded > side * candle.opening.rounded
            and side * previous.close.rounded < side * previous.opening.rounded
            and body_low.rounded <= prior_low.rounded
            and body_high.rounded >= prior_high.rounded
        )
    if not (wick_valid or engulfed):
        return False, {}

    snapshot = {"wick_valid": wick_valid, "engulfed": engulfed}
    record_price(snapshot, "wick", wick)
    record_price(snapshot, "wick_threshold", threshold)
    record_price(snapshot, "full_span", full_span)
    record_price(snapshot, "body_low", body_low)
    record_price(snapshot, "body_high", body_high)
    if prior_body is not None:
        record_price(snapshot, "body_low_prev", prior_low)
        record_price(snapshot, "body_high_prev", prior_high)
    return True, snapshot


def advance_sweep(round_price, side, sweep, level, candle, previous, params):
    # [D1] [S3] 依方向累計原始報價極值，位外計數只看中間收盤價。
    extreme = candle.bid_low if side == 1 else candle.ask_high
    if not candle.time_valid or not (isfinite(candle.close.rounded) and isfinite(extreme)):
        return None, None
    closing = side * candle.close.rounded

    if sweep is not None:
        # [E5] [E6] 這根只推進原有掃掠。
        sweep.extreme = min(sweep.extreme, extreme) if side == 1 else max(sweep.extreme, extreme)
        boundary = side * sweep.level.price.rounded
        if closing < boundary and len(sweep.outside_closes) < params["sweep_max"]:
            sweep.outside_closes.append(candle.close)
            return sweep, None
        if closing > boundary and params["sweep_min"] <= len(sweep.outside_closes) <= params["sweep_max"]:
            return None, sweep
        return None, None

    # [E1] [E4] 前收盤在內側或線上，當根嚴格越線，固定突破時的價位。
    if level is None or previous is None or not previous.time_valid:
        return None, None
    edge = candle.low if side == 1 else candle.high
    boundary = side * level.price.rounded
    if not (side * previous.close.rounded >= boundary and side * edge.rounded < boundary):
        return None, None
    if closing == boundary:
        return None, None
    sweep = Sweep(level, candle, previous, extreme, [])
    if closing < boundary:  # [E6] 突破根為首個位外收盤。
        sweep.outside_closes.append(candle.close)
        return sweep, None

    # [E2] 同根嚴格越位並嚴格收回。
    valid, snapshot = single_shape(round_price, side, candle, previous, params["wick_share"])
    if valid:
        sweep.shape = snapshot
        return None, sweep
    return None, None


def follows_side(pivots, side):
    # [D4]
    return len(pivots) >= 2 and side * pivots[-1].price.rounded > side * pivots[-2].price.rounded


def htf_references(round_price, side, pivots):
    # [D4] 測試根的序號接在確認窗口之後，趨勢線以原始價位外推。
    levels = pivots.lows if side == 1 else pivots.highs
    if not levels:
        return []
    latest = levels[-1]
    references = [("horizontal", latest.price, latest.price)]
    if follows_side(levels, side):
        earlier = levels[-2]
        slope = (latest.price.raw - earlier.price.raw) / (latest.index - earlier.index)
        line = latest.price.raw + slope * (pivots.count - latest.index)
        line_prev = latest.price.raw + slope * (pivots.count - 1 - latest.index)
        references.append(("trendline", price_pair(round_price, line), price_pair(round_price, line_prev)))
    return references


def htf_support(side, references, candle, previous, up_or_down):
    # [F1] [F2] 觸及且嚴格收在交易側，另須前收盤在交易側或同向結構。
    if not candle.time_valid:
        return False
    for _, level, level_prev in references:
        touched = candle.low.rounded <= level.rounded <= candle.high.rounded
        reclaimed = side * candle.close.rounded > side * level.rounded
        previous_held = previous.time_valid and side * previous.close.rounded >= side * level_prev.rounded
        if touched and reclaimed and (previous_held or up_or_down):
            return True
    return False


def next_target(side, pivots, entry_quote):
    # [X1] [X2] [X3] 比較價最近者優先，相等取候選中心最新的一個。
    return min(
        (pivot for pivot in pivots if side * pivot.price.rounded > side * entry_quote.rounded),
        key=lambda pivot: (side * pivot.price.rounded, -pivot.index),
        default=None,
    )


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, (bool, np.bool_)):
                raise ValueError(f"{name} 不接受布林值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                values[name] = default
                continue

            lower, upper = RANGES[name]
            if isinstance(default, bool):
                value_type = bool
                accepted_types = (bool,)
            elif isinstance(lower, int) and isinstance(upper, int):
                value_type = int
                accepted_types = (int, np.integer)
            else:
                value_type = float
                accepted_types = (int, float, np.integer, np.floating)
            if not isinstance(value, accepted_types) or not lower <= value <= upper:
                raise ValueError(f"{name} 的型別或取值不符，允許範圍為 {lower}–{upper}")
            values[name] = value_type(value)

        self.params = values
        self.ltf_need = values["ltf_lookback"] + 2 * values["pivot_span"] + 1
        self.htf_need = values["htf_lookback"] + 2 * values["pivot_span"] + 1
        self.m15_need = 2 * self.htf_need + 2 + 1
        self.stop_offset = values["stop_buffer"] * POINT_VALUE
        self.ltf_pivots = PivotWindow(values["ltf_lookback"], values["pivot_span"])
        self.htf_pivots = PivotWindow(values["htf_lookback"], values["pivot_span"])
        self.last_m5_time = None
        self.htf_test = None
        self.last_htf_interval = None
        self.long_sweep = None
        self.short_sweep = None

    def update_htf(self, ctx, decision_time):
        # [D2] 按 UTC 開盤半小時分組，移除窗口首組與尚未收完的組。
        m15 = ctx.bars("M15", self.m15_need)
        if len(m15) == 0:
            return False
        openings = m15["open_time"].to_numpy(dtype=TIME_DTYPE)
        if np.isnat(openings).any():
            return False
        intervals = openings.astype(HTF_INTERVAL)
        cutoff = decision_time.astype(HTF_INTERVAL)
        end = intervals.searchsorted(cutoff)
        starts = np.flatnonzero(intervals[1:end] != intervals[:end - 1]) + 1 if end > 1 else np.empty(0, dtype=int)
        if len(starts) < self.htf_need:  # [D1]
            return False

        starts = starts[-self.htf_need:]
        available = intervals[starts]
        start_at = 0
        if self.last_htf_interval is not None:
            prior = available.searchsorted(self.last_htf_interval)
            if prior < len(available) and available[prior] == self.last_htf_interval:
                start_at = prior + 1
            else:
                self.htf_pivots = PivotWindow(self.params["htf_lookback"], self.params["pivot_span"])
                self.htf_test = None
        if start_at == len(starts):
            return True

        ends = np.append(starts[1:], end)
        closes = m15["close_time"].to_numpy(dtype=TIME_DTYPE)
        bid_opening, bid_high, bid_low, bid_close, ask_opening, ask_high, ask_low, ask_close = (
            m15[name].to_numpy(dtype=float) for name in QUOTE_COLUMNS
        )
        for start, stop in zip(starts[start_at:], ends[start_at:]):
            last = stop - 1
            quotes = (
                bid_opening[start], bid_high[start:stop].max(), bid_low[start:stop].min(), bid_close[last],
                ask_opening[start], ask_high[start:stop].max(), ask_low[start:stop].min(), ask_close[last],
            )
            if self.htf_test is not None:
                self.htf_pivots.append_candle(self.htf_test)
            # [D4] 最新根留作測試根，波段最晚確認於其前一根。
            self.htf_test = make_candle(ctx.round_price, quotes, not np.isnat(closes[start:stop]).any())
        self.last_htf_interval = available[-1]
        return True

    def entry(self, round_price, side, sweep, candle, previous):
        if sweep is None:
            return None
        htf = self.htf_pivots
        htf_prev = htf.candles[-1]
        references = htf_references(round_price, side, htf)
        structure = follows_side(htf.highs, side) and follows_side(htf.lows, side)  # [D4]
        if not htf_support(side, references, self.htf_test, htf_prev, structure):  # [F1] [F2]
            return None

        # [S1] [S2] [S3] 檢查止損在原始掃掠極值外，送單使用原值。
        extreme = price_pair(round_price, sweep.extreme)
        stop = price_pair(round_price, extreme.raw - side * self.stop_offset)
        if not side * stop.rounded < side * extreme.rounded:
            return None
        # [X3] 做多用信號根賣價收盤，做空用買價收盤。
        entry_quote = price_pair(round_price, candle.ask_close if side == 1 else candle.bid_close)
        targets = self.ltf_pivots.highs if side == 1 else self.ltf_pivots.lows
        target = next_target(side, targets, entry_quote)
        if target is None:
            return None

        snapshot = {
            "sweep_type": "multiple" if sweep.outside_closes else "single",
            "outside_count": len(sweep.outside_closes),
            "sweep_min": self.params["sweep_min"],
            "sweep_max": self.params["sweep_max"],
            "htf_structure": structure,
            "htf_index": htf.count,
            "htf_index_prev": htf.count - 1,
        }
        record_candle(snapshot, candle)
        record_candle(snapshot, previous, suffix="_prev")
        record_candle(snapshot, sweep.breakout, prefix="breakout_")
        record_price(snapshot, "breakout_close_prev", sweep.before_breakout.close)
        record_pivot(snapshot, "sweep_level", sweep.level)
        record_price(snapshot, "sweep_level_prev", sweep.level.price)
        for offset, outside in enumerate(sweep.outside_closes, 1):
            record_price(snapshot, f"outside_close_{offset}", outside)
        if sweep.shape is not None:
            snapshot.update(sweep.shape)
        record_price(snapshot, "stop_extreme", extreme)
        record_price(snapshot, "stop", stop)
        record_price(snapshot, "entry_quote", entry_quote)
        previous_quote = previous.ask_close if side == 1 else previous.bid_close
        record_price(snapshot, "entry_quote_prev", price_pair(round_price, previous_quote))
        record_pivot(snapshot, "target", target)
        for offset, candidate in enumerate(targets, 1):
            record_price(snapshot, f"target_candidate_{offset}", candidate.price)
            snapshot[f"target_candidate_{offset}_index"] = candidate.index

        record_candle(snapshot, self.htf_test, prefix="htf_")
        record_candle(snapshot, htf_prev, prefix="htf_", suffix="_prev")
        for key, level, level_prev in references:
            record_price(snapshot, f"htf_{key}", level)
            record_price(snapshot, f"htf_{key}_prev", level_prev)
        for key, levels in (("htf_pivot_high", htf.highs), ("htf_pivot_low", htf.lows)):
            if levels:
                record_pivot(snapshot, key, levels[-1])
            if len(levels) >= 2:
                record_pivot(snapshot, f"{key}_prev", levels[-2])

        # [E7] [S3] [X3] 固定止損和止盈交由引擎處理。
        # [P1] 使用完整平台基礎倉位。
        return Open("long" if side == 1 else "short", stop=stop.raw, target=target.price.raw,
                    indicators=snapshot, size_factor=1)

    def on_bar(self, ctx):
        # [D1] [D2] XAUUSD 的 M5 收盤是唯一判定時點。
        if ctx.timeframe != "M5" or ctx.symbol != "XAUUSD":
            return None
        now = ctx.now.to_datetime64()
        if self.last_m5_time == now:
            return None
        count = self.ltf_need if self.last_m5_time is None else 1
        m5 = ctx.bars("M5", count)
        if len(m5) == 0:
            return None
        closes = m5["close_time"].to_numpy(dtype=TIME_DTYPE)
        if not np.isnat(closes[-1]) and closes[-1] != now:
            return None
        openings = m5["open_time"].to_numpy(dtype=TIME_DTYPE)
        quotes = tuple(m5[name].to_numpy(dtype=float) for name in QUOTE_COLUMNS)
        round_price = ctx.round_price
        candles = self.ltf_pivots
        for index in range(len(m5) - 1):
            valid = not (np.isnat(openings[index]) or np.isnat(closes[index]))
            candles.append_candle(make_candle(round_price, (column[index] for column in quotes), valid))

        previous = candles.candles[-1] if candles.candles else None
        current_valid = not (np.isnat(openings[-1]) or np.isnat(closes[-1]))
        candle = make_candle(round_price, (column[-1] for column in quotes), current_valid)
        # [D1] [D3] [E4] 掃掠起點只採前一根收盤時完整窗口裡的價位。
        ready = candles.count >= self.ltf_need - 1
        low = candles.lows[-1] if ready and candles.lows else None
        high = candles.highs[-1] if ready and candles.highs else None
        self.long_sweep, long_signal = advance_sweep(
            round_price, 1, self.long_sweep, low, candle, previous, self.params
        )
        self.short_sweep, short_signal = advance_sweep(
            round_price, -1, self.short_sweep, high, candle, previous, self.params
        )
        candles.append_candle(candle)  # [X3] 目標窗口納入信號根確認的波段。
        self.last_m5_time = now

        # [E8] 兩方向的掃掠已推進，收回信號只在當根檢查開倉資格。
        if ctx.position is not None or ctx.order is not None or (long_signal is None and short_signal is None):
            return None
        if not self.update_htf(ctx, now):  # [F1] [F2]
            return None
        long_entry = self.entry(round_price, 1, long_signal, candle, previous)
        short_entry = self.entry(round_price, -1, short_signal, candle, previous)
        if long_entry is not None and short_entry is not None:  # [E8]
            return None
        return long_entry if long_entry is not None else short_entry
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
