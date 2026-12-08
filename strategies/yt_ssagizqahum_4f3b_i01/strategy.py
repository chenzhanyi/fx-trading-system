"""高週期供需區與雙區突破 CHoCH 反轉。"""

from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {
    "swing_wing": 2,
    "pool_tolerance": 1,
    "pool_distance": 10,
    "poi_penetration": 0.5,
    "opposing_zones": 2,
    "stop_buffer": 2,
    "base_fraction": 1.0,
}
RANGES = {'swing_wing': (1, 4), 'pool_tolerance': (0, 2), 'pool_distance': (5, 15), 'poi_penetration': (0.35, 0.75), 'stop_buffer': (1, 4), 'base_fraction': (0.5, 1.0)}

# [D1] EURUSD 每點的價格單位，依規則單基本信息。
POINT = float("0.0001")
M15 = "M15"
M15_PERIOD_NS = int(np.timedelta64(int(M15[1:]), "m") / np.timedelta64(1, "ns"))
QUOTE_COLUMNS = ("bid_high", "bid_low", "bid_close", "ask_high", "ask_low", "ask_close")


class Price(NamedTuple):
    raw: float
    rounded: float


class Candle(NamedTuple):
    close_time: int
    high: Price
    low: Price
    close: Price
    bid_close: float
    ask_close: float


class Pivot(NamedTuple):
    price: Price
    point_time: int
    confirmed: int
    window: tuple


class Zone(NamedTuple):
    near: Price
    far: Price
    pivot: Pivot
    departure: Candle
    departure_closes: tuple


class Pool(NamedTuple):
    price: Price
    earlier: Pivot
    later: Pivot
    tolerance_ceiling: Price


class Sweep(NamedTuple):
    pool: Pool
    structure_earlier: Pivot
    structure_later: Pivot
    start: Candle
    previous: Candle | None


class Side:
    def __init__(self, sign):
        self.sign = sign
        self.pivots = ()
        self.pool = None
        self.sweeps = []
        self.visits = []
        self.micro_zones = []
        self.untested_zones = []
        self.target_pivots = []


class Visit:
    def __init__(self, zone, sweep, touch, touch_prev, pool_limit, penetration):
        self.zone = zone
        self.sweep = sweep
        self.touch = touch
        self.touch_prev = touch_prev
        self.pool_limit = pool_limit
        self.penetration = penetration
        self.origin = None
        self.origin_prev = None
        self.opposing = ()
        self.levels = ()
        self.broken = set()
        self.crossings = []


def price(raw, prices, round_price):
    raw = float(raw)
    value = prices.get(raw)
    if value is None:
        value = Price(raw, round_price(raw))
        prices[raw] = value
    return value


def bar_times(frame, column):
    return frame[column].to_numpy(dtype="datetime64[ns]").view("int64")


def candles(quotes, close_times, first, prices, round_price):
    # [D1] 只計算新收盤根（啟動時另載入左窗口），重用已按引擎取整的原價。
    bid_high, bid_low, bid_close, ask_high, ask_low, ask_close = quotes
    if first == len(close_times) - 1:
        bid, ask = bid_close[-1], ask_close[-1]
        return (Candle(int(close_times[-1]),
                       price((bid_high[-1] + ask_high[-1]) * 0.5, prices, round_price),
                       price((bid_low[-1] + ask_low[-1]) * 0.5, prices, round_price),
                       price((bid + ask) * 0.5, prices, round_price), float(bid), float(ask)),)

    high = (bid_high[first:] + ask_high[first:]) * 0.5
    low = (bid_low[first:] + ask_low[first:]) * 0.5
    close = (bid_close[first:] + ask_close[first:]) * 0.5
    rows = zip(close_times[first:], high, low, close, bid_close[first:], ask_close[first:])
    return tuple(
        Candle(int(when), price(hi, prices, round_price), price(lo, prices, round_price),
               price(cl, prices, round_price), float(bid), float(ask))
        for when, hi, lo, cl, bid, ask in rows
    )


def edges(bar, sign):
    return (bar.low, bar.high) if sign == 1 else (bar.high, bar.low)


def bound(records, key, include_equal=False):
    """在升序價位索引找插入點，並可將相等價位納入左側。"""
    start, end = 0, len(records)
    while start < end:
        middle = (start + end) // 2
        value = records[middle][0]
        if value < key or (include_equal and value == key):
            start = middle + 1
        else:
            end = middle
    return start


def record(snapshot, name, value):
    snapshot[name] = value.raw
    snapshot[f"{name}_r"] = value.rounded


def record_pivot(snapshot, name, pivot):
    record(snapshot, name, pivot.price)
    snapshot[f"{name}_point_time_ns"] = pivot.point_time
    snapshot[f"{name}_confirmed_ns"] = pivot.confirmed
    for index, value in enumerate(pivot.window, start=1):
        record(snapshot, f"{name}_window_{index}", value)


def record_zone(snapshot, name, zone):
    record(snapshot, f"{name}_near", zone.near)
    record_pivot(snapshot, f"{name}_far", zone.pivot)
    record(snapshot, f"{name}_departure_close", zone.departure.close)
    snapshot[f"{name}_departure_ns"] = zone.departure.close_time
    for index, value in enumerate(zone.departure_closes, start=1):
        record(snapshot, f"{name}_departure_window_{index}", value)


class Strategy:
    title = "高週期供需區與雙區突破 CHoCH 反轉"

    def __init__(self, **params):
        unknown = set(params) - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = DEFAULTS.copy()
        for name, default in DEFAULTS.items():
            value = params.get(name, default)
            bounds = RANGES.get(name)
            if type(default) is bool:
                allowed_types = (bool,)
            elif bounds is not None and all(type(endpoint) is int for endpoint in bounds):
                allowed_types = (int,)
            else:
                allowed_types = (int, float)
            if type(value) not in allowed_types:
                raise ValueError(f"{name} 的型別不符，收到 {value!r}")
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue
            lower, upper = bounds
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間，收到 {value!r}")
            values[name] = value

        self.wing = values["swing_wing"]
        self.window_size = 2 * self.wing + 1
        self.pool_tolerance = values["pool_tolerance"] * POINT
        self.pool_distance = values["pool_distance"] * POINT
        self.penetration_fraction = values["poi_penetration"]
        self.opposing_count = values["opposing_zones"]
        self.stop_buffer = values["stop_buffer"] * POINT
        self.base_fraction = values["base_fraction"]
        self.first_decision = None
        self.micro_window = []
        self.m15_window = []
        self.next_m15_scan = None
        self.prices = {}
        self.quote_layout = None
        self.quote_indices = None
        self.long_side = Side(1)
        self.short_side = Side(-1)

    def quote_arrays(self, frame):
        # [D1] 數值欄一同轉成 NumPy，欄序相同時重用欄位索引。
        columns = frame.columns
        if self.quote_layout is None or not columns.equals(self.quote_layout):
            indices = columns.get_indexer(QUOTE_COLUMNS)
            if (indices < 0).any():
                raise KeyError("缺少中間價所需的買賣報價欄位")
            self.quote_indices = indices
            self.quote_layout = columns
        return frame.take(self.quote_indices, axis=1).to_numpy(copy=False).T

    def formation(self, window, sign, high_timeframe=False):
        # [D2] 乘上多空符號後，兩類擺點都須不高於左側、嚴格低於右側。
        if len(window) < self.window_size:
            return None, None
        wing = self.wing
        demand = sign == 1
        center = window[wing]
        far, near = edges(center, sign)
        level = sign * far.rounded
        for i in range(len(window) - 1, wing, -1):
            bar = window[i]
            if sign * (bar.low if demand else bar.high).rounded <= level:
                return None, None
        for i in range(wing):
            bar = window[i]
            if sign * (bar.low if demand else bar.high).rounded < level:
                return None, None
        pivot = Pivot(far, center.close_time, window[-1].close_time,
                      tuple(bar.low if demand else bar.high for bar in window))

        # [D3] M15 區若離區後已在右窗內觸及，直接排除於未測索引。
        near_level = sign * near.rounded
        departure = None
        departure_closes = []
        for bar in window[wing + 1:]:
            if departure is None:
                departure_closes.append(bar.close)
                if sign * bar.close.rounded > near_level:
                    departure = bar
            elif high_timeframe and sign * (bar.low if demand else bar.high).rounded <= near_level:
                return pivot, None
        if departure is None:
            return pivot, None
        return pivot, Zone(near, far, pivot, departure, tuple(departure_closes))

    def new_m15_zones(self, ctx, decision_ns, round_price):
        # [D1] 依已觀察的 M15 收盤對齊下一個時段，只讀取可能新收盤的根。
        last_close = self.m15_window[-1].close_time if self.m15_window else None
        count = self.window_size
        if self.next_m15_scan is not None:
            elapsed = (decision_ns - self.next_m15_scan) // M15_PERIOD_NS + 1
            count = min(count, elapsed)
            self.next_m15_scan += elapsed * M15_PERIOD_NS
        frame = ctx.bars(M15, count)
        if not len(frame):
            return ()
        times = bar_times(frame, "close_time")
        latest = int(times[-1])
        if last_close is not None and latest <= last_close:
            return ()
        self.next_m15_scan = decision_ns + M15_PERIOD_NS - (decision_ns - latest) % M15_PERIOD_NS
        first = 0 if last_close is None else int(times.searchsorted(last_close, side="right"))
        zones = []
        # [D1] 首次判定前的根只作確認窗口。
        for bar in candles(self.quote_arrays(frame), times, first, self.prices, round_price):
            self.m15_window.append(bar)
            if len(self.m15_window) > self.window_size:
                self.m15_window.pop(0)
            if bar.close_time < self.first_decision or len(self.m15_window) < self.window_size:
                continue
            for side in (self.long_side, self.short_side):
                _, zone = self.formation(self.m15_window, side.sign, True)
                if zone is not None:
                    zones.append((side, zone))
        return zones

    def register_m15(self, side, zone):
        # [D3] 相等近端按確認先後排列，保留每個未測區的獨立首觸狀態。
        key = side.sign * zone.near.rounded
        index = bound(side.untested_zones, key, include_equal=True)
        side.untested_zones.insert(index, (key, zone))

    def start_sweep(self, side, opposite, bar, previous):
        # [E1] [E2] 清掃使用本根確認之前的同向池和反向結構。
        pool = side.pool
        sign = side.sign
        if pool is None or sign * edges(bar, sign)[0].rounded >= sign * pool.price.rounded:
            return
        side.pool = None
        # [E3] 做多取下降擺高，做空取上升擺低。
        if len(opposite.pivots) < 2:
            return
        earlier, later = opposite.pivots
        if sign * later.price.rounded >= sign * earlier.price.rounded:
            return
        sweep = Sweep(pool, earlier, later, bar, previous)
        key = sign * pool.price.rounded
        index = bound(side.sweeps, key)
        if index < len(side.sweeps) and side.sweeps[index][0] == key:
            side.sweeps[index] = (key, sweep)
        else:
            side.sweeps.insert(index, (key, sweep))

    def touch_zones(self, side, bar, previous, round_price):
        sign = side.sign
        # [F2] 只從仍未測試的 M15 區索引取得首觸。
        # [D3] 首觸含等於近端和跳過整區，一律從未測索引移除。
        extreme = sign * edges(bar, sign)[0].rounded
        while side.untested_zones and side.untested_zones[-1][0] >= extreme:
            near_key, zone = side.untested_zones.pop()
            # [F3] 依池價篩選，符合者取開始時刻最新的清掃。
            if not side.sweeps:
                continue
            pool_limit = price(zone.near.raw + sign * self.pool_distance, self.prices, round_price)
            first = bound(side.sweeps, near_key)
            end = bound(side.sweeps, sign * pool_limit.rounded, include_equal=True)
            if first >= end:
                continue
            sweep = max((side.sweeps[i][1] for i in range(first, end)),
                        key=lambda candidate: candidate.start.close_time)
            width = sign * (zone.near.raw - zone.far.raw)
            penetration = price(zone.near.raw - sign * self.penetration_fraction * width,
                                self.prices, round_price)
            side.visits.append(Visit(zone, sweep, bar, previous, pool_limit, penetration))

    def end_sweeps(self, side, bar):
        # [E2] 收回池價的根先接受首觸，之後才結束清掃。
        if side.sweeps and side.sweeps[0][0] <= side.sign * bar.close.rounded:
            end = bound(side.sweeps, side.sign * bar.close.rounded, include_equal=True)
            del side.sweeps[:end]

    def invalidate_m1(self, side, bar):
        # [D3] 收盤嚴格越過遠端才失效。
        close = side.sign * bar.close.rounded
        while side.micro_zones and side.micro_zones[-1][0] > close:
            side.micro_zones.pop()

    def register_m1(self, side, pivot, zone, round_price):
        if pivot is None:
            return
        # [D4] 每次新擺點確認都換對，判定門檻以較低原值加點數後取整。
        side.pivots = (*side.pivots[-1:], pivot)
        side.pool = None
        if len(side.pivots) == 2:
            earlier, later = side.pivots
            lower, higher = earlier.price, later.price
            if lower.raw > higher.raw:
                lower, higher = higher, lower
            ceiling = price(lower.raw + self.pool_tolerance, self.prices, round_price)
            if higher.rounded <= ceiling.rounded:
                side.pool = Pool(lower if side.sign == 1 else higher, earlier, later, ceiling)

        # [X2] 新點位若比舊點位更遠，同時也更新，舊點位不可能成為首選。
        key = side.sign * pivot.price.rounded
        while side.target_pivots and side.target_pivots[-1][0] >= key:
            side.target_pivots.pop()
        side.target_pivots.append((key, pivot))

        # [D3] [E5] 同價位的 M1 區共用失效門檻，索引保留確認最新的一區。
        if zone is not None:
            index = bound(side.micro_zones, key)
            if index < len(side.micro_zones) and side.micro_zones[index][0] == key:
                side.micro_zones[index] = (key, zone)
            else:
                side.micro_zones.insert(index, (key, zone))

    def advance_visits(self, side, opposite, opposite_pivot, bar, previous):
        active, signals = [], []
        sign = side.sign
        extreme = sign * edges(bar, sign)[0].rounded
        close = sign * bar.close.rounded
        for visit in side.visits:
            # [F1] [F3] 遠端檢查優先於刺入門檻與離區收盤。
            if extreme < sign * visit.zone.far.rounded:
                continue
            if visit.origin is None and extreme > sign * visit.penetration.rounded:
                if close <= sign * visit.zone.near.rounded:
                    active.append(visit)
                continue

            structure = visit.sweep.structure_later.price
            new_extreme = visit.origin is not None and extreme < sign * edges(visit.origin, sign)[0].rounded
            # [E3] 首次突破前，區內新極值先更新起點，該根不確認突破。
            if visit.origin is None or (not visit.broken and new_extreme):
                if close > sign * structure.rounded:
                    continue
                visit.origin = bar
                visit.origin_prev = previous
                # [E5] 舊區已按本根收盤淘汰，本根確認的新區尚未登記。
                end = bound(opposite.micro_zones, -close)
                first = max(0, end - self.opposing_count)
                visit.opposing = tuple(zone for _, zone in reversed(opposite.micro_zones[first:end]))
                visit.levels = (structure, *(zone.far for zone in visit.opposing))
                visit.crossings = [None] * len(visit.levels)
                active.append(visit)
                continue

            # [E5] 結束條件優先於同根可能發生的最後突破。
            if (visit.broken and new_extreme) or (
                opposite_pivot is not None and opposite_pivot.point_time > visit.origin.close_time
            ):
                continue
            if any(close <= sign * visit.levels[index].rounded for index in visit.broken):
                continue

            # [E4] [E5] 各鎖定區界及 E3 結構位從前根未越過到本根嚴格越過才記錄。
            prior_close = sign * previous.close.rounded
            for index, level in enumerate(visit.levels):
                if index not in visit.broken and prior_close <= sign * level.rounded < close:
                    visit.broken.add(index)
                    visit.crossings[index] = (previous.close, bar.close, bar.close_time)
            if len(visit.opposing) == self.opposing_count and len(visit.broken) == len(visit.levels):
                signals.append(visit)
            else:
                active.append(visit)
        side.visits = active
        return signals

    def order_values(self, side, opposite, visit, bar, round_price):
        sign = side.sign
        # [E6] [E7] 用最終起點區的回撤側邊界，依訊號根入場側收盤查驗。
        far, limit = edges(visit.origin, sign)
        entry_quote = price(bar.ask_close if sign == 1 else bar.bid_close, self.prices, round_price)
        if sign * entry_quote.rounded <= sign * limit.rounded:
            return None
        # [S1] 止損在極端區外。
        # [S2] 以區界原價加減緩衝，掛單後由引擎維持固定。
        stop = price(far.raw - sign * self.stop_buffer, self.prices, round_price)
        if sign * stop.rounded >= sign * limit.rounded:
            return None

        # [X1] [X2] 反向價位索引中，小於雙門檻的一側才是盈利側。
        ceiling = -max(sign * limit.rounded, sign * bar.close.rounded)
        index = bound(opposite.untested_zones, ceiling)
        if index:
            zone = opposite.untested_zones[index - 1][1]
            return limit, stop, zone.near, entry_quote, zone, None
        index = bound(opposite.target_pivots, ceiling)
        if index:
            pivot = opposite.target_pivots[index - 1][1]
            return limit, stop, pivot.price, entry_quote, None, pivot
        return None

    def make_order(self, side, visit, bar, previous, values, round_price):
        limit, stop, target, entry_quote, zone, pivot = values
        sign = side.sign
        snapshot = {"origin_ns": visit.origin.close_time, "signal_ns": bar.close_time,
                    "touch_ns": visit.touch.close_time, "sweep_ns": visit.sweep.start.close_time,
                    "swing_rule": "left_inclusive_right_strict"}
        for index, candle in enumerate(self.micro_window[:-2], start=1):
            record(snapshot, f"signal_window_{index}_high", candle.high)
            record(snapshot, f"signal_window_{index}_low", candle.low)
        for name, candle in (("", bar), ("_prev", previous), ("_origin", visit.origin),
                             ("_origin_prev", visit.origin_prev), ("_touch", visit.touch),
                             ("_touch_prev", visit.touch_prev), ("_sweep", visit.sweep.start),
                             ("_sweep_prev", visit.sweep.previous)):
            if candle is not None:
                record(snapshot, f"high{name}", candle.high)
                record(snapshot, f"low{name}", candle.low)
                record(snapshot, f"close{name}", candle.close)
        record(snapshot, "entry_quote", entry_quote)
        record(snapshot, "entry_quote_prev", price(previous.ask_close if sign == 1 else previous.bid_close,
                                                   self.prices, round_price))
        record(snapshot, "limit", limit)
        record(snapshot, "stop", stop)
        record(snapshot, "target", target)
        record(snapshot, "pool", visit.sweep.pool.price)
        record(snapshot, "pool_tolerance_ceiling", visit.sweep.pool.tolerance_ceiling)
        record(snapshot, "pool_distance_limit", visit.pool_limit)
        record(snapshot, "poi_penetration", visit.penetration)
        record_zone(snapshot, "poi", visit.zone)
        record_pivot(snapshot, "pool_earlier", visit.sweep.pool.earlier)
        record_pivot(snapshot, "pool_later", visit.sweep.pool.later)
        record_pivot(snapshot, "structure_earlier", visit.sweep.structure_earlier)
        record_pivot(snapshot, "choch", visit.sweep.structure_later)
        for number, opposing in enumerate(visit.opposing, start=1):
            record_zone(snapshot, f"opposing_{number}", opposing)
        for number, (prior, current, when) in enumerate(visit.crossings):
            name = "choch_cross" if number == 0 else f"opposing_{number}_cross"
            record(snapshot, name, current)
            record(snapshot, f"{name}_prev", prior)
            snapshot[f"{name}_ns"] = when
        if zone is not None:
            snapshot["target_kind"] = "m15_untested_zone"
            record_zone(snapshot, "target_zone", zone)
        else:
            snapshot["target_kind"] = "m1_swing"
            record_pivot(snapshot, "target_pivot", pivot)

        # [E7] 無期限單，止損、止盈及掛單價用原值。
        # [P1] 倉位使用回測基礎倉位的固定比例。
        return PlaceOrder(kind="limit", direction="long" if sign == 1 else "short",
                          price=limit.raw, stop=stop.raw, target=target.raw,
                          size_factor=self.base_fraction, indicators=snapshot)

    def on_bar(self, ctx):
        # [D1] 首次載入左窗口，此後每次判定只補剛收盤的 M1 根。
        round_price = ctx.round_price
        first = self.first_decision is None
        frame = ctx.bars("M1", self.window_size if first else 1)
        if not len(frame):
            return None
        times = bar_times(frame, "close_time")
        if self.micro_window and times[-1] <= self.micro_window[-1].close_time:
            return None
        bars = candles(self.quote_arrays(frame), times, 0, self.prices, round_price)
        if first:
            self.first_decision = ctx.now.value
            self.micro_window.extend(bars[:-1])
        bar = bars[-1]
        previous = self.micro_window[-1] if self.micro_window else None
        self.micro_window.append(bar)
        if len(self.micro_window) > self.window_size:
            self.micro_window.pop(0)

        long_side, short_side = self.long_side, self.short_side
        pending_m15 = ()
        if self.next_m15_scan is None or bar.close_time >= self.next_m15_scan:
            m15_zones = self.new_m15_zones(ctx, bar.close_time, round_price)
            if m15_zones:
                opened = int(bar_times(frame, "open_time")[-1])
                pending_m15 = []
                for side, zone in m15_zones:
                    if zone.pivot.confirmed <= opened:
                        self.register_m15(side, zone)
                    else:
                        pending_m15.append((side, zone))
        if long_side.pool is not None:
            self.start_sweep(long_side, short_side, bar, previous)
        if short_side.pool is not None:
            self.start_sweep(short_side, long_side, bar, previous)
        for side in (long_side, short_side):
            if side.untested_zones:
                self.touch_zones(side, bar, previous, round_price)
            if side.sweeps:
                self.end_sweeps(side, bar)
            self.invalidate_m1(side, bar)
        # [D3] 同根新確認的 M15 區，首次觸及須等到下一根合格 M1。
        for side, zone in pending_m15:
            self.register_m15(side, zone)

        low, demand = self.formation(self.micro_window, 1)
        high, supply = self.formation(self.micro_window, -1)
        long_signals = self.advance_visits(long_side, short_side, high, bar, previous) if long_side.visits else ()
        short_signals = self.advance_visits(short_side, long_side, low, bar, previous) if short_side.visits else ()
        self.register_m1(long_side, low, demand, round_price)
        self.register_m1(short_side, high, supply, round_price)

        # [E7] 兩方向的完成根需要相反的收盤變動，同根只可能完成一個方向。
        if not (long_signals or short_signals) or ctx.position is not None or ctx.order is not None:
            return None
        if long_signals:
            side, opposite, signals = long_side, short_side, long_signals
        else:
            side, opposite, signals = short_side, long_side, short_signals
        ranked = sorted(signals, key=lambda visit: (visit.origin.close_time,
                                                   side.sign * visit.zone.near.rounded,
                                                   visit.zone.pivot.confirmed), reverse=True)
        for visit in ranked:
            values = self.order_values(side, opposite, visit, bar, round_price)
            if values is not None:
                return self.make_order(side, visit, bar, previous, values, round_price)
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
