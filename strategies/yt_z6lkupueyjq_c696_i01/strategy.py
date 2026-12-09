"""EURUSD 日線順勢價值區與雙問入場。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series, sma


DEFAULTS = {
    "structure_bars": 120,
    "swing_span": 2,
    "ma_period": 50,
    "atr_period": 20,
    "touch_atr": 0.10,
    "ma_prior_tests": 2,
    "flip_tests": 3,
    "close_tail": 0.20,
    "size_bars": 3,
    "size_ratio": 1.0,
    "stop_atr": 1.0,
    "target_atr": 0.15,
}

RANGES = {
    "structure_bars": (90, 180),
    "swing_span": (1, 3),
    "ma_period": (40, 60),
    "atr_period": (15, 25),
    "touch_atr": (0.05, 0.20),
    "ma_prior_tests": (2, 4),
    "close_tail": (0.10, 0.20),
    "size_bars": (2, 3),
    "size_ratio": (1.0, 1.25),
    "stop_atr": (0.75, 1.25),
    "target_atr": (0.05, 0.25),
}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class DailyBar:
    index: int
    close_time: object
    high: Price
    low: Price
    close: Price
    ma: Price
    atr: Price
    tolerance: Price
    ma_floor: Price
    ma_ceiling: Price
    long_test: bool
    short_test: bool
    long_starts: int
    short_starts: int
    complete: bool


@dataclass(frozen=True)
class Pivot:
    center: DailyBar
    confirmed: DailyBar
    price: Price
    kind: str


@dataclass
class FlipLine:
    anchors: tuple[Pivot, ...]
    slope: float
    last_distance: Price
    breach: DailyBar | None = None

    def price_at(self, index):
        first = self.anchors[0]
        return first.price.raw + self.slope * (index - first.center.index)


@dataclass(frozen=True)
class Candidate:
    lines: tuple[Price, ...]
    distance: Price
    rank: tuple
    kind: str


def price(raw, round_price):
    # [D1] 保留公式使用的原值，並獨立取得供比較的取整值。
    raw = float(raw)
    return Price(raw, round_price(raw) if isfinite(raw) else raw)


def snapshot(**values):
    result = {}
    for name, value in values.items():
        result[name] = value.raw
        result[f"{name}_r"] = value.rounded
    return result


def history_snapshot(history, first, last):
    # [D8] 前根收盤與均線從窗首前一根起，測試區間從窗首起。
    window = [history[i] for i in range(first - 1, last + 1)]
    tested = window[1:]
    columns = {
        "close": [bar.close for bar in window],
        "ma": [bar.ma for bar in window],
        "high": [bar.high for bar in tested],
        "low": [bar.low for bar in tested],
        "ma_floor": [bar.ma_floor for bar in tested],
        "ma_ceiling": [bar.ma_ceiling for bar in tested],
    }
    result = {"first_test_time": str(tested[0].close_time), "last_test_time": str(tested[-1].close_time)}
    for name, values in columns.items():
        result[name] = [value.raw for value in values]
        result[f"{name}_r"] = [value.rounded for value in values]
    return result


def touch(high, low, close_px, level, floor, ceiling, direction):
    # [D5] 線值與容差界線分別取整。
    if not (high.rounded >= floor.rounded and low.rounded <= ceiling.rounded):
        return False
    if direction == "long":
        return close_px.rounded >= level.rounded
    return close_px.rounded <= level.rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if isinstance(value, (bool, np.bool_, np.timedelta64, np.datetime64)) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise ValueError(f"{name} 必須是數值")
            if name not in RANGES:
                if value != DEFAULTS[name]:
                    raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
                values[name] = int(value)
                continue
            lower, upper = RANGES[name]
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            if isinstance(lower, int):
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.params = values
        self.need = max(
            values["structure_bars"] + max(values["ma_period"], values["atr_period"]),
            values["size_bars"],
        ) + 1
        self.history = {}
        self.next_index = 0
        self.last_bar = None
        self.signal_bar = None
        self.prior_distinct_close = None
        self.latest_incomplete = -1
        self.highs = []
        self.lows = []
        self.levels = {}
        self.flip_lines = []

    def daily_bar(self, index, close_time, high, low, close_px, ma, atr, round_price):
        high, low, close_px, ma, atr = (
            price(raw, round_price) for raw in (high, low, close_px, ma, atr)
        )
        tolerance = price(atr.raw * self.params["touch_atr"], round_price)  # [D5]
        floor = price(ma.raw - tolerance.raw, round_price)
        ceiling = price(ma.raw + tolerance.raw, round_price)
        prev = self.last_bar
        complete = prev is not None and all(isfinite(item.raw) for item in (
            high, low, close_px, ma, atr, tolerance, floor, ceiling, prev.close, prev.ma,
        ))  # [F4]

        long_test = short_test = False
        long_starts = short_starts = 0
        if prev is not None:
            long_starts, short_starts = prev.long_starts, prev.short_starts
        if complete:
            # [D5] [D8] 測試當根、前根收盤及穿越深度。
            long_test = (
                touch(high, low, close_px, ma, floor, ceiling, "long")
                and prev.close.rounded >= prev.ma.rounded and low.rounded >= floor.rounded
            )
            short_test = (
                touch(high, low, close_px, ma, floor, ceiling, "short")
                and prev.close.rounded <= prev.ma.rounded and high.rounded <= ceiling.rounded
            )
            long_starts += long_test and not prev.long_test
            short_starts += short_test and not prev.short_test

        return DailyBar(index, close_time, high, low, close_px, ma, atr, tolerance, floor,
                        ceiling, long_test, short_test, long_starts, short_starts, complete)

    def add_to_history(self, bar, round_price):
        # [D2] 歷史狀態只推進新增的已收盤根，保留窗首前一根供 D8 核對。
        first_index = bar.index - self.params["structure_bars"] + 1
        self.history.pop(first_index - 2, None)
        self.history[bar.index] = bar
        prev = self.last_bar
        if prev is not None and prev.close.rounded != bar.close.rounded:
            self.prior_distinct_close = prev
        self.last_bar = bar
        self.next_index = bar.index + 1
        if not bar.complete:
            self.latest_incomplete = bar.index

        # [D3] 每根只確認一個中心，並移出左側確認根已離窗的擺點。
        span = self.params["swing_span"]
        for pivots in (self.highs, self.lows):
            while pivots and pivots[0].center.index - span < first_index:
                expired = pivots.pop(0)
                level_key = expired.price.rounded
                if self.levels.get(level_key) is expired:
                    del self.levels[level_key]

        # [D9] 既有線只核對新收盤，失效或離窗後移除。
        self.flip_lines = [
            line for line in self.flip_lines
            if line.anchors[0].center.index - span >= first_index
            and self.advance_flip(line, bar, round_price)
        ]

        center_index = bar.index - span
        if center_index - span < max(first_index, 0):
            return
        center = self.history[center_index]
        neighbors = [self.history[i] for i in range(center_index - span, bar.index + 1)
                     if i != center_index]
        if isfinite(center.high.raw) and all(
            isfinite(other.high.raw) and center.high.rounded > other.high.rounded
            for other in neighbors
        ):
            pivot = Pivot(center, bar, center.high, "high")
            self.highs.append(pivot)
            self.levels[pivot.price.rounded] = pivot  # [D7]
        if isfinite(center.low.raw) and all(
            isfinite(other.low.raw) and center.low.rounded < other.low.rounded
            for other in neighbors
        ):
            pivot = Pivot(center, bar, center.low, "low")
            self.lows.append(pivot)
            self.levels[pivot.price.rounded] = pivot  # [D7] 同根同價時由低點覆蓋。
            self.register_flip(round_price)

    def advance_flip(self, line, bar, round_price):
        # [D9] 跌破是首根收在下方，之後任何一根收回上方都使線失效。
        level = price(line.price_at(bar.index), round_price)
        if not (isfinite(level.raw) and isfinite(bar.close.raw)):
            return False
        if line.breach is None:
            if bar.close.rounded < level.rounded:
                line.breach = bar
            return True
        return bar.close.rounded <= level.rounded

    def register_flip(self, round_price):
        # [D9] 新低點只組成一組連續擺點，先核對成線及確認前的收盤。
        count = self.params["flip_tests"]
        if len(self.lows) < count:
            return
        anchors = tuple(self.lows[-count:])
        first, second, last = anchors
        if second.price.rounded <= first.price.rounded:
            return
        slope = (second.price.raw - first.price.raw) / (second.center.index - first.center.index)
        projected = first.price.raw + slope * (last.center.index - first.center.index)
        distance = price(abs(last.price.raw - projected), round_price)
        if not (isfinite(distance.raw) and isfinite(last.center.tolerance.raw)
                and distance.rounded <= last.center.tolerance.rounded):
            return
        line = FlipLine(anchors, slope, distance)
        for i in range(first.center.index, last.center.index + 1):
            close_px = self.history[i].close
            level = price(line.price_at(i), round_price)
            if not (isfinite(close_px.raw) and isfinite(level.raw) and close_px.rounded >= level.rounded):
                return
        for i in range(last.center.index + 1, last.confirmed.index + 1):
            if not self.advance_flip(line, self.history[i], round_price):
                return
        self.flip_lines.append(line)

    def trend(self, round_price):
        # [D4] [F1] 高低點同向才做單，空方另檢查上刺收回。
        if len(self.highs) < 2 or len(self.lows) < 2:
            return None, {}
        high_prev, high = self.highs[-2:]
        low_prev, low = self.lows[-2:]
        values = {"trend_high": high.price, "trend_high_prev": high_prev.price,
                  "trend_low": low.price, "trend_low_prev": low_prev.price}
        if low.price.rounded > low_prev.price.rounded and high.price.rounded > high_prev.price.rounded:
            return "long", values
        if low.price.rounded >= low_prev.price.rounded:
            return None, values
        if high.price.rounded < high_prev.price.rounded:
            return "short", values
        if len(self.highs) <= 2 or high.price.rounded <= high_prev.price.rounded:
            return None, values
        prior = self.highs[-2 - 1]
        exceedance = price(high.price.raw - high_prev.price.raw, round_price)
        cap = high.center.tolerance
        if (prior.price.rounded > high_prev.price.rounded
                and isfinite(exceedance.raw) and isfinite(cap.raw) and exceedance.rounded <= cap.rounded
                and high.center.close.rounded < high_prev.price.rounded
                and high.confirmed.close.rounded < high_prev.price.rounded):
            values.update(trend_older_high=prior.price, upthrust_distance=exceedance, upthrust_cap=cap,
                          upthrust_center_close=high.center.close, upthrust_confirm_close=high.confirmed.close)
            return "short", values
        return None, values

    def horizontal_roles(self):
        # [D7] 最近一次不同價的收盤決定角色，確認根以前沿用登記角色。
        prev = self.last_bar
        for pivot in self.levels.values():
            decisive = prev
            if decisive.close.rounded == pivot.price.rounded:
                decisive = self.prior_distinct_close
            support = pivot.kind == "low"
            if decisive is not None and decisive.index > pivot.confirmed.index:
                support = decisive.close.rounded > pivot.price.rounded
            yield pivot, support, decisive

    def tested_value_area(self, bar, direction, roles, round_price):
        # [E3] [E4] 先排疊合，再以距離、類別和擺點順序排獨立候選。
        long_side = direction == "long"
        reference = bar.low if long_side else bar.high
        ma_test = bar.long_test if long_side else bar.short_test
        independent, confluences, audit = [], [], []
        for pivot, support, decisive in roles:
            level = pivot.price
            details = snapshot(line=level)
            details.update(kind=pivot.kind, center_time=str(pivot.center.close_time),
                           confirm_time=str(pivot.confirmed.close_time), support=support)
            if decisive is not None and decisive.index > pivot.confirmed.index:
                details.update(snapshot(role_close=decisive.close), role_time=str(decisive.close_time))
            audit.append(details)
            if support != long_side:
                continue
            floor, ceiling = test_bounds(bar, level, round_price)
            details.update(snapshot(floor=floor, ceiling=ceiling))
            if not touch(bar.high, bar.low, bar.close, level, floor, ceiling, direction):
                continue
            distance = price(abs(level.raw - reference.raw), round_price)
            rank = (distance.rounded, 0, -pivot.center.index, pivot.kind != "low")
            candidate = Candidate((level,), distance, rank, "horizontal")
            independent.append(candidate)
            details.update(snapshot(distance=distance))
            if ma_test:
                gap = price(abs(level.raw - bar.ma.raw), round_price)
                details.update(snapshot(ma_gap=gap))
                if gap.rounded <= bar.tolerance.rounded:
                    confluences.append(Candidate((level, bar.ma), distance, rank, "confluence"))

        if confluences:
            return min(confluences, key=lambda candidate: candidate.rank), audit, None

        # [D8] 窗首已在測試段內時，窗內這一段仍算一次。
        count = None
        if ma_test:
            first = self.history[bar.index - self.params["structure_bars"]]
            prev = self.last_bar
            if long_side:
                count = prev.long_starts - first.long_starts + first.long_test
            else:
                count = prev.short_starts - first.short_starts + first.short_test
            if count >= self.params["ma_prior_tests"]:
                distance = price(abs(bar.ma.raw - reference.raw), round_price)
                independent.append(Candidate((bar.ma,), distance, (distance.rounded, 1), "ma"))
                audit.append({"kind": "ma", **snapshot(line=bar.ma, distance=distance)})

        if not long_side:
            for line in self.flip_lines:
                if line.breach is None:
                    continue
                level = price(line.price_at(bar.index), round_price)
                floor, ceiling = test_bounds(bar, level, round_price)
                details = snapshot(line=level, floor=floor, ceiling=ceiling,
                                   line_prev=price(line.price_at(self.last_bar.index), round_price),
                                   third_distance=line.last_distance,
                                   third_tolerance=line.anchors[-1].center.tolerance,
                                   breach_close=line.breach.close,
                                   breach_line=price(line.price_at(line.breach.index), round_price))
                details.update(kind="flip", anchor_times=[str(p.center.close_time) for p in line.anchors],
                               anchor_prices=[p.price.raw for p in line.anchors],
                               anchor_prices_r=[p.price.rounded for p in line.anchors],
                               breach_time=str(line.breach.close_time))
                audit.append(details)
                if touch(bar.high, bar.low, bar.close, level, floor, ceiling, direction):
                    distance = price(abs(level.raw - reference.raw), round_price)
                    recency = tuple(-p.center.index for p in reversed(line.anchors))
                    rank = (distance.rounded, 2, *recency)
                    independent.append(Candidate((level,), distance, rank, "flip"))
                    details.update(snapshot(distance=distance))

        return min(independent, key=lambda candidate: candidate.rank, default=None), audit, count

    def target_reference(self, close_px, direction, roles):
        # [X1] [X2] 候選須位於收盤前方，以取整價位、中心時間、原價依次排序。
        long_side = direction == "long"
        sign = 1 if long_side else -1
        pivots = self.highs if long_side else self.lows
        candidates = {*pivots, *(pivot for pivot, support, _ in roles if support != long_side)}
        ahead = [pivot for pivot in candidates if sign * pivot.price.rounded > sign * close_px.rounded]
        best = min(ahead, key=lambda pivot: (sign * pivot.price.rounded, -pivot.center.index,
                                             sign * pivot.price.raw), default=None)
        return best, candidates

    def on_bar(self, ctx):
        p = self.params
        bars = ctx.bars("D1", self.need)  # [D2] [E6] 平台 D1 日界與判定時鐘。
        if len(bars) < self.need:
            return None  # [F4]
        times = bars["close_time"].to_numpy(dtype=object)
        seed_index = len(times) - p["structure_bars"] - 2
        start = seed_index
        if self.last_bar is not None:
            last_time = self.last_bar.close_time
            after = int(np.searchsorted(times, last_time, side="right"))
            if seed_index <= after < len(times) and times[after - 1] == last_time:
                start = after
            else:
                # [D2] 目前切片已不銜接上一窗時，用本次可見資料重建。
                self.history.clear()
                self.next_index = 0
                self.last_bar = None
                self.signal_bar = None
                self.prior_distinct_close = None
                self.latest_incomplete = -1
                self.highs.clear()
                self.lows.clear()
                self.levels.clear()
                self.flip_lines.clear()

        round_price = ctx.round_price
        # [D2] 上次信號根此時才進入歷史窗，沿用當時算出的指標原值。
        if (self.signal_bar is not None and start < len(times) - 1
                and times[start] == self.signal_bar.close_time):
            self.add_to_history(self.signal_bar, round_price)
            start += 1

        ma_period, atr_period = p["ma_period"], p["atr_period"]
        data_start = min(start - ma_period + 1, start - atr_period)
        data_slice = slice(data_start, None)
        # [D1] 中間價的 H、L、C 由各自的買賣報價求平均。
        bid_close = bars["bid_close"].to_numpy(dtype=float)[data_slice]
        ask_close = bars["ask_close"].to_numpy(dtype=float)[data_slice]
        close_px = (bid_close + ask_close) / 2
        high = (bars["bid_high"].to_numpy(dtype=float)[data_slice]
                + bars["ask_high"].to_numpy(dtype=float)[data_slice]) / 2
        low = (bars["bid_low"].to_numpy(dtype=float)[data_slice]
               + bars["ask_low"].to_numpy(dtype=float)[data_slice]) / 2

        # [D5] [D6] 指標只為新增根計算，窗首所需的前根收盤一併提供。
        new_index = start - data_start
        ma_input = close_px[new_index - ma_period + 1:]
        finite_ma_input = np.isfinite(ma_input)
        ma_values = sma(np.where(finite_ma_input, ma_input, 0), ma_period)[ma_period - 1:]
        valid_ma = np.lib.stride_tricks.sliding_window_view(finite_ma_input, ma_period).all(axis=-1)
        ma_values[~valid_ma] = np.nan
        atr_start = new_index - atr_period
        atr_values = atr_series(high[atr_start:], low[atr_start:], close_px[atr_start:],
                                atr_period, method="sma")[atr_period:]

        for source_index, ma, atr in zip(range(start, len(times) - 1), ma_values, atr_values):
            i = source_index - data_start
            history_bar = self.daily_bar(self.next_index, times[source_index], high[i], low[i],
                                         close_px[i], ma, atr, round_price)
            self.add_to_history(history_bar, round_price)

        bar = self.daily_bar(self.next_index, times[-1], high[-1], low[-1], close_px[-1],
                             ma_values[-1], atr_values[-1], round_price)
        self.signal_bar = bar
        # [F4] [S3] [X3] 持倉沿用開倉的兩個保護價，按平台逐根 M1 執行。
        if ctx.position is not None or ctx.order is not None:
            return None
        first_index = bar.index - p["structure_bars"]
        if not bar.complete or self.latest_incomplete >= first_index or bar.atr.rounded <= 0:
            return None  # [F4]

        direction, direction_values = self.trend(round_price)
        if direction is None:
            return None  # [F1]
        long_side = direction == "long"
        span = price(bar.high.raw - bar.low.raw, round_price)
        # [E1] [E2] 第一問只看收盤在振幅的位置。
        edge_raw = (bar.high.raw - p["close_tail"] * span.raw if long_side
                    else bar.low.raw + p["close_tail"] * span.raw)
        edge = price(edge_raw, round_price)
        if not (isfinite(span.raw) and isfinite(edge.raw) and span.rounded > 0):
            return None
        if (long_side and bar.close.rounded < edge.rounded) or (not long_side and bar.close.rounded > edge.rounded):
            return None

        # [F2] [F3] 第二問比較此前數根的平均振幅乘指定倍數。
        prior_ranges = high[-p["size_bars"] - 1:-1] - low[-p["size_bars"] - 1:-1]
        threshold = price(prior_ranges.mean() * p["size_ratio"], round_price)
        if not isfinite(threshold.raw) or span.rounded < threshold.rounded:
            return None

        roles = list(self.horizontal_roles())
        selected, area_audit, ma_count = self.tested_value_area(bar, direction, roles, round_price)
        if selected is None:
            return None  # [E3] [E4]

        # [S1] [S2] 同取整價時保留原價最外側的結構極值。
        extreme = bar.low if long_side else bar.high
        choose = min if long_side else max
        stop_base = choose((extreme, *selected.lines), key=lambda value: (value.rounded, value.raw))
        sign = 1 if long_side else -1
        stop = price(stop_base.raw - sign * bar.atr.raw * p["stop_atr"], round_price)

        target_pivot, target_candidates = self.target_reference(bar.close, direction, roles)
        if target_pivot is None:
            return None  # [F4] [X2]
        # [X2] 參考位往成交方向的反側留 ATR 距離。
        target = price(target_pivot.price.raw - sign * bar.atr.raw * p["target_atr"], round_price)
        quoted_close = price(ask_close[-1] if long_side else bid_close[-1], round_price)
        # [F4] 送單前以信號收盤報價核對，嚴格排除任何相等。
        if not all(isfinite(v.raw) for v in (stop, target, quoted_close)):
            return None
        if not sign * stop.rounded < sign * quoted_close.rounded < sign * target.rounded:
            return None

        prev = self.last_bar
        indicators = snapshot(high=bar.high, low=bar.low, close=bar.close, ma=bar.ma, atr=bar.atr,
                              high_prev=prev.high, low_prev=prev.low, close_prev=prev.close,
                              ma_prev=prev.ma, atr_prev=prev.atr, tolerance_prev=prev.tolerance,
                              ma_floor=bar.ma_floor, ma_ceiling=bar.ma_ceiling, tolerance=bar.tolerance,
                              signal_range=span, tail_edge=edge, size_threshold=threshold,
                              selected_distance=selected.distance, stop_base=stop_base, stop=stop,
                              target_reference=target_pivot.price, target=target, quoted_close=quoted_close,
                              **direction_values)
        for i, value in enumerate(prior_ranges, start=1):
            indicators.update(snapshot(**{f"size_range_{i}": price(value, round_price)}))
        for i, level in enumerate(selected.lines, start=1):
            indicators.update(snapshot(**{f"selected_line_{i}": level}))
        if ma_count is not None:
            indicators["ma_history"] = history_snapshot(self.history, first_index, prev.index)
        indicators.update(
            ma_method="sma", atr_method="sma", selected_kind=selected.kind, value_areas=area_audit,
            signal_open_time=str(bars["open_time"].to_numpy(dtype=object)[-1]),
            signal_close_time=str(bar.close_time), prev_close_time=str(prev.close_time),
            ma_prior_test_count=ma_count, ma_prior_tests_required=p["ma_prior_tests"],
            target_candidates=[{"center_time": str(pivot.center.close_time),
                                "kind": pivot.kind, **snapshot(level=pivot.price)}
                               for pivot in sorted(target_candidates, key=pivot_order)],
        )

        # [E5] [E6] 引擎在開盤不早於判定時刻的首根 M1 核對擬成交原價及保護價。
        # [P1] 全額使用平台基礎倉位。
        return Open(direction, stop=stop.raw, target=target.raw, size_factor=1, indicators=indicators)


def test_bounds(bar, level, round_price):
    # [D5] 以原值生成界線，再取整供測試。
    return (price(level.raw - bar.tolerance.raw, round_price),
            price(level.raw + bar.tolerance.raw, round_price))


def pivot_order(pivot):
    return pivot.center.index, pivot.kind
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
