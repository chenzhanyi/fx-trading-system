"""順勢雙擺點支阻區反轉策略。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series


DEFAULTS = {
    "swing_lookback": 120,
    "swing_side": 2,
    "zone_swings": 2,
    "zone_atr_pad": 0.30,
    "touch_min": 2,
    "range_atr_limit": 0.50,
    "wick_body_ratio": 2.0,
    "close_edge_fraction": 0.25,
    "atr_period": 20,
    "stop_atr_mult": 1.0,
    "target_atr_offset": 0.15,
    "size_factor": 1.0,
}
RANGES = {'swing_lookback': (80, 160), 'swing_side': (1, 3), 'zone_atr_pad': (0.15, 0.45), 'touch_min': (2, 4), 'range_atr_limit': (0.25, 0.75), 'wick_body_ratio': (1.5, 3.0), 'close_edge_fraction': (0.15, 0.35), 'atr_period': (14, 28), 'stop_atr_mult': (0.75, 1.5), 'target_atr_offset': (0.05, 0.3), 'size_factor': (0.5, 1.0)}

TUNING_TIMEFRAMES = ("H4", "D1")  # [D1]


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


MISSING = Price(np.nan, np.nan)


def price(value, round_price):
    # [D2] NaN 保留在比較值中，使涉及缺值的價格比較不成立。
    return Price(float(value), round_price(float(value))) if isfinite(value) else MISSING


def midpoint(frame, bid_field, ask_field, start):
    # [D2]
    bid = frame[bid_field].to_numpy(dtype=float, na_value=np.nan)[start:]
    ask = frame[ask_field].to_numpy(dtype=float, na_value=np.nan)[start:]
    return (bid + ask) / 2


@dataclass(frozen=True)
class Bar:
    index: int
    time: object
    high: Price
    low: Price
    opening: Price = MISSING
    close: Price = MISSING
    atr: float = np.nan
    bid_close: Price = MISSING
    ask_close: Price = MISSING


@dataclass(frozen=True)
class Swing:
    center: Bar
    confirmed: Bar
    extreme: Price
    neighbors: tuple[Price, ...]


@dataclass
class Zone:
    lower: Price
    upper: Price
    touches: dict[int, tuple[Swing, Bar | None]]

    def contains(self, extreme):
        # [D5]
        return self.lower.rounded <= extreme.rounded <= self.upper.rounded


class SwingWindow:
    def __init__(self):
        self.bars = []
        self.highs = []
        self.lows = []
        self.zones = {1: {}, -1: {}}

    def update(self, ctx, timeframe, params, full):
        # [D1] [D3] [S2] 取規則單所列的窗口，重疊部分沿用已確認的狀態。
        lookback, side = params["swing_lookback"], params["swing_side"]
        period = params["atr_period"]
        need = lookback + max(side, period) + 2 if full else lookback + side
        frame = ctx.bars(timeframe, need)
        if len(frame) == 0:
            return
        times = frame["close_time"].to_numpy()
        start = int(np.searchsorted(times, self.bars[-1].time, side="right")) if self.bars else 0
        if start == len(times):
            return
        if start == 0:
            self.bars.clear()
            self.highs.clear()
            self.lows.clear()
            self.zones[1].clear()
            self.zones[-1].clear()

        source_start = max(0, start - period) if full else start
        high = midpoint(frame, "bid_high", "ask_high", source_start)
        low = midpoint(frame, "bid_low", "ask_low", source_start)
        round_price = ctx.round_price
        if full:
            bid_close = frame["bid_close"].to_numpy(dtype=float, na_value=np.nan)[source_start:]
            ask_close = frame["ask_close"].to_numpy(dtype=float, na_value=np.nan)[source_start:]
            close = (bid_close + ask_close) / 2
            opening = midpoint(frame, "bid_open", "ask_open", start)
            # [S1] [S2] SMA ATR 跳過缺少前收盤的第一根 TR。
            atr_values = atr_series(high, low, close, period, method="sma")

        next_index = self.bars[-1].index + 1 if self.bars else 0
        for offset, time in enumerate(times[start:]):
            row = start - source_start + offset
            common = (next_index + offset, time, price(high[row], round_price), price(low[row], round_price))
            if full:
                bar = Bar(*common, price(opening[offset], round_price), price(close[row], round_price),
                          float(atr_values[row]), price(bid_close[row], round_price), price(ask_close[row], round_price))
            else:
                bar = Bar(*common)
            self.bars.append(bar)
            self.confirm_swing(bar, params, full, round_price)

        del self.bars[:-need]
        earliest = self.bars[-1].index - lookback - 1  # [E3] 保留 T−2 的搜尋範圍。
        for swings, direction in ((self.highs, -1), (self.lows, 1)):
            while swings and swings[0].center.index < earliest:
                expired = swings.pop(0)
                self.zones[direction].pop(expired.center.index, None)

    def confirm_swing(self, bar, params, full, round_price):
        # [D3] 每根新收盤 K 線只會確認一個新的中心，兩側擺點各自判定。
        side = params["swing_side"]
        if len(self.bars) < 2 * side + 1:
            return
        window = self.bars[-(2 * side + 1):]
        center = window[side]
        neighbors = window[:side] + window[side + 1:]
        highs = tuple(item.high for item in neighbors)
        lows = tuple(item.low for item in neighbors)
        if all(center.high.rounded > item.rounded for item in highs):
            self.register(Swing(center, bar, center.high, highs), self.highs, self.lows, -1, params, full, round_price)
        if all(center.low.rounded < item.rounded for item in lows):
            self.register(Swing(center, bar, center.low, lows), self.lows, self.highs, 1, params, full, round_price)

    def register(self, swing, same_side, opposite, direction, params, full, round_price):
        # [D4] [D5] [F3] 先把新觸點加入仍可能使用的舊區，再登記新區。
        zones = self.zones[direction]
        if full:
            for older in same_side[-params["zone_swings"]:]:
                zone = zones.get(older.center.index)
                if zone is not None and zone.contains(swing.extreme):
                    zone.touches[swing.center.index] = (swing, None)
        same_side.append(swing)
        if not full or not isfinite(swing.center.atr):
            return

        center = swing.center
        pad = params["zone_atr_pad"] * center.atr
        if direction == 1:
            lower = center.low.raw - pad
            upper = np.minimum(center.opening.raw, center.close.raw) + pad
        else:
            lower = np.maximum(center.opening.raw, center.close.raw) - pad
            upper = center.high.raw + pad
        zone = Zone(price(lower, round_price), price(upper, round_price), {})
        zones[center.index] = zone

        # [D5] 在區域建立時只搜一次既有觸點。日後只增記新確認同側觸點。
        first = swing.confirmed.index - params["swing_lookback"] + 1
        for touch in same_side:
            if touch.center.index >= first and zone.contains(touch.extreme):
                zone.touches[touch.center.index] = (touch, None)
        candidates = [touch for touch in opposite
                      if touch.center.index >= first and touch.confirmed.index < center.index
                      and touch.center.index not in zone.touches and zone.contains(touch.extreme)]
        if candidates:
            self.add_role_reversals(swing, zone, candidates, direction)

    def add_role_reversals(self, swing, zone, candidates, direction):
        # [D5] 各候選的穿越區間終點相同。一次求出所有後綴的極值和見證根。
        first = candidates[0].confirmed.index
        base = self.bars[0].index
        bars = self.bars[first - base:swing.center.index - base]
        closes = np.fromiter((direction * bar.close.rounded for bar in bars), dtype=float)
        best = np.fmax.accumulate(closes[::-1])[::-1]
        indexes = np.where(closes == best, np.arange(len(bars)), len(bars))
        best_index = np.minimum.accumulate(indexes[::-1])[::-1]
        for touch in candidates:
            start = touch.confirmed.index - first
            if best[start] > direction * touch.extreme.rounded:
                witness = bars[best_index[start]]
                zone.touches[touch.center.index] = (touch, witness)


def recent(swings, cutoff, params, count):
    # [D3] 依當時可見的已確認中心由新到舊取值。
    first = cutoff.index - params["swing_lookback"] + 1
    selected = []
    for swing in reversed(swings):
        if swing.center.index < first:
            break
        if swing.confirmed.index <= cutoff.index:
            selected.append(swing)
            if len(selected) == count:
                break
    return selected


def remember(snapshot, name, value):
    snapshot[name] = value.raw if isfinite(value.raw) else None
    snapshot[f"{name}_r"] = value.rounded if isfinite(value.rounded) else None


def remember_bar(snapshot, bar, suffix):
    snapshot[f"close_time{suffix}"] = str(bar.time)
    for name, value in (("open_px", bar.opening), ("high", bar.high), ("low", bar.low), ("close", bar.close)):
        remember(snapshot, f"{name}{suffix}", value)


def remember_swing(snapshot, name, swing):
    remember(snapshot, name, swing.extreme)
    snapshot[f"{name}_center_time"] = str(swing.center.time)
    snapshot[f"{name}_confirmed_time"] = str(swing.confirmed.time)
    for index, value in enumerate(swing.neighbors, 1):
        remember(snapshot, f"{name}_neighbor_{index}", value)


def swing_pairs(history, cutoff, params, snapshot, name):
    # [F2] 兩個最近高點和兩個最近低點。
    highs = recent(history.highs, cutoff, params, 2)
    lows = recent(history.lows, cutoff, params, 2)
    if len(highs) < 2 or len(lows) < 2:
        return None
    for side, pair in (("high", highs), ("low", lows)):
        remember_swing(snapshot, f"{name}_{side}", pair[0])
        remember_swing(snapshot, f"{name}_{side}_prev", pair[1])
    return tuple(swing.extreme for swing in highs + lows)


def direction_at(daily, params, snapshot):
    # [F1] [F2]
    if not daily.bars:
        return 0
    cutoff = daily.bars[-1]
    snapshot["daily_cutoff"] = str(cutoff.time)
    pairs = swing_pairs(daily, cutoff, params, snapshot, "daily")
    if pairs is None:
        return 0
    high, high_prev, low, low_prev = pairs
    if high.rounded > high_prev.rounded and low.rounded > low_prev.rounded:
        return 1
    if high.rounded < high_prev.rounded and low.rounded < low_prev.rounded:
        return -1
    return 0


def range_at(history, cutoff, params, snapshot, label, round_price):
    # [F1] [F2] 頂底須分離，且同側原始價差與 ATR 上限分別取整後比較。
    pairs = swing_pairs(history, cutoff, params, snapshot, f"{label}_range")
    if pairs is None:
        return False
    high, high_prev, low, low_prev = pairs
    high_gap = price(abs(high.raw - high_prev.raw), round_price)
    low_gap = price(abs(low.raw - low_prev.raw), round_price)
    atr_limit = price(params["range_atr_limit"] * cutoff.atr, round_price)
    remember(snapshot, f"{label}_range_atr", price(cutoff.atr, round_price))
    remember(snapshot, f"{label}_range_limit", atr_limit)
    remember(snapshot, f"{label}_range_high_gap", high_gap)
    remember(snapshot, f"{label}_range_low_gap", low_gap)
    return (min(high.rounded, high_prev.rounded) > max(low.rounded, low_prev.rounded)
            and high_gap.rounded <= atr_limit.rounded and low_gap.rounded <= atr_limit.rounded)


def shapes(current, previous, direction, params, snapshot, round_price):
    # [E2] [E4] [E5] [E6] 三種形態共用信號根方向、振幅和收盤位置。
    body = current.close.raw - current.opening.raw
    span = current.high.raw - current.low.raw
    close_edge = current.high.raw if direction == 1 else current.low.raw
    edge = price(close_edge - direction * params["close_edge_fraction"] * span, round_price)
    remember(snapshot, "close_edge", edge)
    if not (current.high.rounded > current.low.rounded
            and direction * current.close.rounded > direction * current.opening.rounded
            and direction * current.close.rounded >= direction * edge.rounded):
        return ()

    # [E6] 刺破和回收需在配對到特定區域後再檢查。
    previous_edge = previous.high if direction == 1 else previous.low
    breakout = direction * current.close.rounded > direction * previous_edge.rounded

    # [E5]
    first_open, first_close = direction * previous.opening.rounded, direction * previous.close.rounded
    last_open, last_close = direction * current.opening.rounded, direction * current.close.rounded
    engulfing = (first_close < first_open and last_open <= first_close and last_close >= first_open
                 and (last_open < first_close or last_close > first_open))

    # [E4]
    wick_limit = price(current.opening.raw - params["wick_body_ratio"] * body, round_price)
    remember(snapshot, "wick_limit", wick_limit)
    wick_edge = current.low if direction == 1 else current.high
    wick = direction * wick_edge.rounded <= direction * wick_limit.rounded
    # [E7]
    wick_name = "hammer" if direction == 1 else "shooting_star"
    return tuple(name for name, matches in (("false_breakout", breakout), ("engulfing", engulfing), (wick_name, wick))
                 if matches)


def intersects(bar, zone):
    # [E3]
    return bar.low.rounded <= zone.upper.rounded and bar.high.rounded >= zone.lower.rounded


def zone_match(shape, current, previous, cutoff, candidates, zones, direction, params, snapshot, round_price):
    # [E3] [D5] [F3] 候選按中心時間由新到舊，觸點須在該截止根可見。
    first = cutoff.index - params["swing_lookback"] + 1
    for number, swing in enumerate(candidates, 1):
        zone = zones.get(swing.center.index)
        if zone is None:
            continue
        name = f"{shape}_zone_{number}"
        remember(snapshot, f"{name}_lower", zone.lower)
        remember(snapshot, f"{name}_upper", zone.upper)
        boundary = zone.lower if direction == 1 else zone.upper
        if not direction * current.close.rounded >= direction * boundary.rounded:
            continue
        if shape == "false_breakout":
            # [E6]
            piercing = previous.low if direction == 1 else previous.high
            recovery = zone.upper if direction == 1 else zone.lower
            if not (intersects(previous, zone) and direction * piercing.rounded < direction * boundary.rounded
                    and direction * current.close.rounded > direction * recovery.rounded):
                continue
        elif not (intersects(current, zone) or (shape == "engulfing" and intersects(previous, zone))):
            continue

        touches = [(touch, witness) for touch, witness in zone.touches.values()
                   if touch.center.index >= first and touch.confirmed.index <= cutoff.index]
        snapshot[f"{name}_touch_count"] = len(touches)
        remember_swing(snapshot, f"{name}_center", swing)
        remember(snapshot, f"{name}_center_open", swing.center.opening)
        remember(snapshot, f"{name}_center_close", swing.center.close)
        remember(snapshot, f"{name}_center_atr", price(swing.center.atr, round_price))
        for index, (touch, witness) in enumerate(touches, 1):
            touch_name = f"{name}_touch_{index}"
            remember_swing(snapshot, touch_name, touch)
            if witness is not None:
                remember(snapshot, f"{touch_name}_breach_close", witness.close)
                snapshot[f"{touch_name}_breach_time"] = str(witness.time)
        if len(touches) >= params["touch_min"]:
            return name
    return None


class Strategy:
    title = "順勢雙擺點支阻區反轉策略（單一前極值止盈）"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            bounds = RANGES.get(name)
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            elif bounds is not None and all(isinstance(bound, int) for bound in bounds):
                valid_type = isinstance(value, int) and not isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not valid_type:
                raise ValueError(f"{name} 參數型別不符，收到 {value!r}")

            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            minimum, maximum = bounds
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} 須在 {minimum} 至 {maximum} 之間，收到 {value!r}")
            self.params[name] = value
        self.execution = SwingWindow()
        self.daily = SwingWindow()

    def on_bar(self, ctx):
        # [D1] [D2]
        timeframe = ctx.timeframe
        if timeframe not in TUNING_TIMEFRAMES or ctx.symbol != "EURUSD":
            return None
        params = self.params
        execution = self.execution
        execution.update(ctx, timeframe, params, full=True)
        # [E8] [X3] 由引擎保持並執行開倉時附帶的整筆止損和止盈。
        if ctx.position is not None or ctx.order is not None or len(execution.bars) <= 2:
            return None
        before, previous, current = execution.bars[-(2 + 1):]
        if not isfinite(current.atr):
            return None

        snapshot = {"timeframe": timeframe, "atr_method": "sma", "touch_min": params["touch_min"]}
        if timeframe == "H4":
            self.daily.update(ctx, "D1", params, full=False)
        daily = self.daily if timeframe == "H4" else execution
        direction = direction_at(daily, params, snapshot)  # [F1] [F2]
        if direction == 0:
            return None

        round_price = ctx.round_price
        remember_bar(snapshot, current, "")
        remember_bar(snapshot, previous, "_prev")
        pattern_names = shapes(current, previous, direction, params, snapshot, round_price)
        side_swings = execution.lows if direction == 1 else execution.highs

        # [E2] [E3] [E7] 按規則優先序找第一個通過區域和過濾的形態。
        for shape in pattern_names:
            two_bars = shape in ("false_breakout", "engulfing")
            cutoff = before if two_bars else previous
            snapshot[f"{shape}_zone_cutoff"] = str(cutoff.time)
            if timeframe == "H4" and not range_at(execution, cutoff, params, snapshot, shape, round_price):
                continue
            candidates = recent(side_swings, cutoff, params, params["zone_swings"])  # [F3]
            matched = zone_match(shape, current, previous, cutoff, candidates, execution.zones[direction],
                                 direction, params, snapshot, round_price)
            if matched is not None:
                snapshot["shape"] = shape
                snapshot["matched_zone"] = matched
                return self.entry(current, previous, shape, direction, snapshot, round_price)
        return None

    def entry(self, current, previous, shape, direction, snapshot, round_price):
        params = self.params
        # [S1] [S2]
        if direction == 1:
            extreme = min(current.low.raw, previous.low.raw) if shape == "false_breakout" else current.low.raw
        else:
            extreme = max(current.high.raw, previous.high.raw) if shape == "false_breakout" else current.high.raw
        stop = price(extreme - direction * params["stop_atr_mult"] * current.atr, round_price)

        # [X1] [X2] 以 T 為截止根找相反側最新擺點，與配對區的截止根獨立。
        targets = self.execution.highs if direction == 1 else self.execution.lows
        latest = recent(targets, current, params, 1)
        if not latest:
            return None
        swing = latest[0]
        target = price(swing.extreme.raw - direction * params["target_atr_offset"] * current.atr, round_price)

        # [E8] 區域及形態確認後才用該方向的入場側收盤價檢查指令。
        quote = current.ask_close if direction == 1 else current.bid_close
        if not direction * stop.rounded < direction * quote.rounded < direction * target.rounded:
            return None

        quote_prev = previous.ask_close if direction == 1 else previous.bid_close
        remember(snapshot, "entry_quote", quote)
        remember(snapshot, "entry_quote_prev", quote_prev)
        remember(snapshot, "atr", price(current.atr, round_price))
        remember(snapshot, "atr_prev", price(previous.atr, round_price))
        remember(snapshot, "stop_extreme", price(extreme, round_price))
        remember(snapshot, "stop", stop)
        remember(snapshot, "target", target)
        remember_swing(snapshot, "target_swing", swing)
        # [E1] [X3] [P1] 下一個可用 M1 開盤市價成交，止損及單一整筆止盈使用原價。
        return Open("long" if direction == 1 else "short", stop=stop.raw, target=target.raw,
                    indicators=snapshot, size_factor=params["size_factor"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
