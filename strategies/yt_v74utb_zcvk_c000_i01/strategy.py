"""日線關鍵支阻與四小時雙底雙頂吞沒策略。"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "daily_pivot": 2,
    "setup_pivot": 1,
    "atr_period": 14,
    "daily_band_atr": 0.25,
    "daily_seed_bars": 120,
    "pair_atr": 0.5,
    "pair_max_bars": 24,
    "trend_only": False,
    "min_tests": 1,
    "atr_stop_mult": 1,
    "target_r": 3,
    "full_factor": 1,
    "counter_factor": 0.5,
}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def comparison_price(raw, round_price):
    # [D1] 保留原值供後續計算，取整值只供條件比較。
    raw = float(raw)
    return Price(raw, round_price(raw) if isfinite(raw) else raw)


@dataclass(frozen=True)
class Bar:
    number: int
    open_time: object
    close_time: object
    opening: Price
    high: Price
    low: Price
    close: Price
    atr: Price | None
    bid_close: float
    ask_close: float
    prior_high: Price | None
    prior_lows: tuple[Price, ...]


@dataclass(frozen=True)
class Pivot:
    bar: Bar
    confirmed_at: object
    neighbors: tuple[Price, ...]


@dataclass(eq=False)
class Zone:
    pivot: Pivot
    center: Price
    lower: Price
    upper: Price
    role: str
    converted: bool = False
    tests: int = 0
    last_test: tuple[str, Bar, Bar] | None = None


@dataclass(frozen=True)
class Touch:
    zone: Zone
    previous: Bar
    bar: Bar
    distance: Price
    tests: int
    last_test: tuple[str, Bar, Bar] | None
    alternatives: list[tuple[Zone, Price]]


class EdgeIndex:
    def __init__(self):
        self.values = np.empty(0)
        self.zones = []

    def add(self, edge, zone):
        index = int(self.values.searchsorted(edge, side="right"))
        self.values = np.insert(self.values, index, edge)
        self.zones.insert(index, zone)

    def between(self, low, high, left="left", right="right"):
        start = self.values.searchsorted(low, side=left)
        end = self.values.searchsorted(high, side=right)
        return self.zones[start:end]


def new_rows(frame, last_close, cutoff=None, seed_count=None):
    # [D1] [D7] 先按收盤時刻選取新根，再將報價一次轉為數組。
    if not len(frame):
        return
    closes = frame["close_time"].to_numpy()
    end = len(closes) if cutoff is None else closes.searchsorted(cutoff, side="right")
    start = 0 if last_close is None else closes.searchsorted(last_close, side="right")
    if seed_count is not None:
        start = max(start, end - seed_count)
    if start >= end:
        return
    rows = slice(start, end)
    opens = frame["open_time"].to_numpy()[rows]
    fields = ("open", "high", "low", "close")
    bid = [frame[f"bid_{field}"].to_numpy()[rows] for field in fields]
    ask = [frame[f"ask_{field}"].to_numpy()[rows] for field in fields]
    mids = [(bid_prices + ask_prices) / 2 for bid_prices, ask_prices in zip(bid, ask)]
    yield from zip(opens, closes[rows], *mids, bid[-1], ask[-1])


class BarHistory:
    def __init__(self, period, wing, capacity):
        self.period = period
        self.wing = wing
        self.capacity = capacity
        self.bars = []
        self.highs = []
        self.lows = []
        self.count = 0
        self.last_close = None
        self.atr = None
        self.tr_count = 0
        self.tr_sum = 0.0

    def append(self, row, round_price):
        open_time, close_time, opening, high, low, close, bid_close, ask_close = row
        # [D3] Wilder 種子只使用有前收盤的 TR。
        if self.bars:
            previous_close = self.bars[-1].close.raw
            if isfinite(previous_close) and isfinite(high) and isfinite(low):
                tr = float(max(high - low, abs(high - previous_close), abs(low - previous_close)))
                if self.atr is None:
                    self.tr_sum += tr
                    self.tr_count += 1
                    if self.tr_count == self.period:
                        self.atr = self.tr_sum / self.period
                else:
                    self.atr = (self.atr * (self.period - 1) + tr) / self.period
            else:
                self.atr = None
                self.tr_count = 0
                self.tr_sum = 0.0

        # [D7] [E5] 推進前的擺動點就是當根開盤已確認的結構。
        prior_high = self.highs[-1].bar.high if self.highs else None
        prior_lows = tuple(pivot.bar.low for pivot in self.lows[-2:])
        bar = Bar(
            self.count, open_time, close_time,
            comparison_price(opening, round_price), comparison_price(high, round_price),
            comparison_price(low, round_price), comparison_price(close, round_price),
            None if self.atr is None else comparison_price(self.atr, round_price),
            float(bid_close), float(ask_close), prior_high, prior_lows,
        )
        self.count += 1
        self.last_close = close_time
        self.bars.append(bar)
        if len(self.bars) > self.capacity:
            del self.bars[0]
        return bar

    def confirm(self):
        # [D2] 右側最後一根已有收盤，才可確認中心根。
        width = self.wing * 2 + 1
        if len(self.bars) < width:
            return None, None
        window = self.bars[-width:]
        center = window[self.wing]
        neighbors = window[:self.wing] + window[self.wing + 1:]
        high_neighbors = tuple(bar.high for bar in neighbors)
        low_neighbors = tuple(bar.low for bar in neighbors)
        high = low = None
        if all(center.high.rounded > price.rounded for price in high_neighbors):
            high = Pivot(center, self.last_close, high_neighbors)
            self.highs.append(high)
        if all(center.low.rounded < price.rounded for price in low_neighbors):
            low = Pivot(center, self.last_close, low_neighbors)
            self.lows.append(low)
        return high, low


def intersects(bar, zone):
    return bar.high.rounded >= zone.lower.rounded and bar.low.rounded <= zone.upper.rounded


def holds_close(bar, zone):
    if zone.role == "support":
        return bar.close.rounded >= zone.lower.rounded
    return bar.close.rounded <= zone.upper.rounded


def crosses_far_edge(bar, zone):
    if zone.role == "support":
        return bar.close.rounded < zone.lower.rounded
    return bar.close.rounded > zone.upper.rounded


def add_price(snapshot, name, price):
    if price is not None and isfinite(price.raw):
        snapshot[name] = price.raw
        snapshot[f"{name}_r"] = price.rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if name == "trend_only":
                if type(value) is not bool:
                    raise ValueError("trend_only 只接受布林值")
            elif type(value) not in (int, float) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        self.params = {**DEFAULTS, "trend_only": params.get("trend_only", DEFAULTS["trend_only"])}
        p = self.params
        self.h4_count = max(p["atr_period"] + 1, p["setup_pivot"] * 2 + 1,
                            p["pair_max_bars"] + p["setup_pivot"] + 1)
        self.daily = BarHistory(p["atr_period"], p["daily_pivot"], p["daily_pivot"] * 2 + 1)
        self.h4 = BarHistory(p["atr_period"], p["setup_pivot"], self.h4_count)
        self.trend = None
        self.trend_prices = {}
        self.lower_edges = EdgeIndex()
        self.upper_edges = EdgeIndex()
        self.new_zones = []
        self.tracking = {}

    def touched_edges(self, previous, bar, role):
        if role == "support":
            return self.upper_edges.between(bar.low.rounded, previous.close.rounded, right="left")
        return self.lower_edges.between(previous.close.rounded, bar.high.rounded, left="right")

    def update_zones(self, previous, bar):
        # [D6] 已處理的區在前收盤沒有被反穿。只需查本根越過的區界，
        # 以及前一根剛登記、這次首次接受檢查的區。
        close = bar.close.rounded
        prev_close = previous.close.rounded
        possible_flips = list(self.new_zones)
        if not isfinite(prev_close):
            possible_flips.extend(self.lower_edges.between(close, float("inf"), left="right"))
            possible_flips.extend(self.upper_edges.between(-float("inf"), close, right="left"))
        elif close < prev_close:
            possible_flips.extend(self.lower_edges.between(close, prev_close, left="right"))
        elif close > prev_close:
            possible_flips.extend(self.upper_edges.between(prev_close, close, right="left"))

        changed = set()
        for zone in possible_flips:
            if crosses_far_edge(bar, zone):
                key = (zone.role, zone.converted)
                tracked = self.tracking.get(key)
                if tracked is not None and tracked.zone is zone:
                    del self.tracking[key]  # [E2] 角色改變取消原追蹤。
                zone.role = "resistance" if zone.role == "support" else "support"
                zone.converted = True
                changed.add(zone)

        if isfinite(prev_close):
            for role in ("support", "resistance"):
                for zone in self.touched_edges(previous, bar, role):
                    if zone.role == role and zone not in changed and intersects(bar, zone) and holds_close(bar, zone):
                        zone.tests += 1
                        zone.last_test = (role, previous, bar)

    def advance_daily(self, row, round_price):
        previous = self.daily.bars[-1] if self.daily.bars else None
        bar = self.daily.append(row, round_price)
        old_trend = self.trend
        # [D5] 反轉比較的擺動點必須在本根收盤前已確認。
        if self.trend == "down" and self.daily.highs:
            high = self.daily.highs[-1].bar.high
            if bar.close.rounded > high.rounded:
                self.trend = "up"
                self.trend_prices = {"trend_break_close": bar.close, "trend_break_high": high}
        elif self.trend == "up" and self.daily.lows:
            low = self.daily.lows[-1].bar.low
            if bar.close.rounded < low.rounded:
                self.trend = "down"
                self.trend_prices = {"trend_break_close": bar.close, "trend_break_low": low}
        if previous is not None:
            self.update_zones(previous, bar)

        high, low = self.daily.confirm()
        # [D4] [D5] 初始化用截至本根收盤已確認的兩高兩低。
        if self.trend is None and len(self.daily.highs) >= 2 and len(self.daily.lows) >= 2:
            first_high, last_high = (point.bar.high for point in self.daily.highs[-2:])
            first_low, last_low = (point.bar.low for point in self.daily.lows[-2:])
            if last_high.rounded > first_high.rounded and last_low.rounded > first_low.rounded:
                self.trend = "up"
            elif last_high.rounded < first_high.rounded and last_low.rounded < first_low.rounded:
                self.trend = "down"
            if self.trend is not None:
                self.trend_prices = {
                    "trend_high_prev": first_high, "trend_high": last_high,
                    "trend_low_prev": first_low, "trend_low": last_low,
                }
        if old_trend != self.trend:
            self.tracking.clear()  # [E2] 趨勢改變取消原追蹤。

        # [D6] 本日登記的區從下一根日線才開始轉換及測試。
        self.new_zones = []
        for pivot, role in ((low, "support"), (high, "resistance")):
            if pivot is None or pivot.bar.atr is None or pivot.bar.atr.rounded == 0:
                continue
            center = pivot.bar.low if role == "support" else pivot.bar.high
            half_width = pivot.bar.atr.raw * self.params["daily_band_atr"]
            lower = comparison_price(center.raw - half_width, round_price)
            upper = comparison_price(center.raw + half_width, round_price)
            zone = Zone(pivot, center, lower, upper, role)
            self.lower_edges.add(lower.rounded, zone)
            self.upper_edges.add(upper.rounded, zone)
            self.new_zones.append(zone)

    def update_tracking(self, previous, bar, round_price):
        # [E2] [F3] 遠側穿越優先於本根觸區與形態判定。
        for key, track in list(self.tracking.items()):
            if crosses_far_edge(bar, track.zone):
                del self.tracking[key]
        if self.trend is None or not isfinite(previous.close.rounded):
            return

        # [E1] [F1] 趨勢分支限定可看的價區角色。
        for role, in_trend in (("support", self.trend == "up"),
                               ("resistance", self.trend == "down")):
            if not in_trend and self.params["trend_only"]:
                continue
            selected = {}
            ranked = {}
            for zone in self.touched_edges(previous, bar, role):
                if zone.role != role or (zone.converted and not in_trend):
                    continue
                if zone.tests < self.params["min_tests"]:  # [F2]
                    continue
                if not intersects(bar, zone) or not holds_close(bar, zone):  # [E2]
                    continue
                edge = zone.upper if role == "support" else zone.lower
                distance = comparison_price(abs(previous.close.raw - edge.raw), round_price)
                key = (role, zone.converted)
                rank = (-distance.rounded, zone.pivot.bar.close_time)
                ranked.setdefault(key, []).append((zone, distance))
                if key not in selected or rank > selected[key][0]:  # [E2]
                    selected[key] = (rank, zone, distance)
            for key, (_, zone, distance) in selected.items():
                current = self.tracking.get(key)
                if current is None or current.zone is not zone:  # [E2]
                    alternatives = [(other, gap) for other, gap in ranked[key] if other is not zone]
                    self.tracking[key] = Touch(zone, previous, bar, distance, zone.tests, zone.last_test, alternatives)

    def on_bar(self, ctx):
        r = ctx.round_price
        # [D7] 歷史 H4 只初始化 ATR 與擺動。追蹤從首次判定的當前根開始。
        initial = self.h4.last_close is None
        window = ctx.bars("H4", self.h4_count)
        bar = high = low = None
        for row in new_rows(window, self.h4.last_close):
            bar = self.h4.append(row, r)
            high, low = self.h4.confirm()
        if bar is None or bar.close_time != ctx.now:
            return None

        # [D1] [D7] 初次多取一根排除開盤後才收盤的 D1。日線背景逐根推進。
        seed_count = self.params["daily_seed_bars"] if initial else None
        daily_count = seed_count + 1 if seed_count is not None else 2
        daily = ctx.bars("D1", daily_count)
        for row in new_rows(daily, self.daily.last_close, bar.open_time, seed_count):
            self.advance_daily(row, r)

        if len(self.h4.bars) < 2:
            return None
        previous = self.h4.bars[-2]
        self.update_tracking(previous, bar, r)
        return self.entry(ctx, previous, bar, high, low)

    def entry(self, ctx, previous, bar, high, low):
        # [E3] [E4] [E5] [E6] 吞沒方向與本根確認的第二極值須一致。
        before_open, before_close = previous.opening.rounded, previous.close.rounded
        current_open, current_close = bar.opening.rounded, bar.close.rounded
        bullish = (before_close < before_open and current_close > current_open
                   and current_open < before_close and current_close > before_open)
        bearish = (before_close > before_open and current_close < current_open
                   and current_open > before_close and current_close < before_open)
        if low is not None and bullish:
            is_long = True
            role = "support"
            points, opposite = self.h4.lows, self.h4.highs
        elif high is not None and bearish:
            is_long = False
            role = "resistance"
            points, opposite = self.h4.highs, self.h4.lows
        else:
            return None
        if len(points) < 2 or not any(key[0] == role for key in self.tracking):
            return None

        # [E5] 先核對形態的共用部分，同方向的各區再檢查交集與觸區時刻。
        first, second = (point.bar for point in points[-2:])
        pair_bars = second.number - first.number
        if pair_bars > self.params["pair_max_bars"] or first.atr is None or first.atr.rounded <= 0:
            return None
        first_px, second_px = (first.low, second.low) if is_long else (first.high, second.high)
        r = ctx.round_price
        gap = comparison_price(abs(second_px.raw - first_px.raw), r)
        tolerance = comparison_price(first.atr.raw * self.params["pair_atr"], r)
        if gap.rounded > tolerance.rounded:
            return None

        between = []
        for point in reversed(opposite):
            if point.bar.number <= first.number:
                break
            if point.bar.number < second.number:
                between.append(point.bar.high if is_long else point.bar.low)
        if not between:
            return None

        length = bar.number - first.number + 1
        interval = self.h4.bars[-length:]
        shape_prices = {}
        if is_long:
            separation = max(between, key=lambda price: price.rounded)
            if separation.rounded <= max(first_px.rounded, second_px.rounded):
                return None
            lower_limit = comparison_price(first_px.raw - tolerance.raw, r)
            later_low = min((item.low for item in interval[1:]),
                            key=lambda price: price.raw if isfinite(price.raw) else -float("inf"))
            if not isfinite(later_low.raw) or later_low.rounded < lower_limit.rounded:
                return None
            shape_prices = {"pair_floor": lower_limit, "pair_later_low": later_low}
        else:
            separation = min(between, key=lambda price: price.rounded)
            if separation.rounded >= min(first_px.rounded, second_px.rounded) or second_px.rounded > first_px.rounded:
                return None
            prior_high = first.prior_high
            if prior_high is None or len(first.prior_lows) < 2 or prior_high.rounded >= first_px.rounded:
                return None
            prior_low, last_low = first.prior_lows
            if last_low.rounded <= prior_low.rounded:
                return None
            shape_prices = {"prior_high": prior_high, "prior_low_prev": prior_low, "prior_low": last_low}

        # [E7] 收集所有完成的區，清除它們的追蹤，再處理持倉及送單條件。
        candidates = []
        for key, track in list(self.tracking.items()):
            zone = track.zone
            if key[0] != role or first.number < track.bar.number:
                continue
            if not intersects(first, zone) or not intersects(second, zone):
                continue
            del self.tracking[key]
            distance = comparison_price(abs(second_px.raw - zone.center.raw), r)
            rank = (-distance.rounded, zone.pivot.bar.close_time, zone.converted)
            candidates.append((rank, track, distance))
        if not candidates or ctx.position is not None:  # [E7] [X3] 固定止損與止盈由引擎執行。
            return None

        # [S1] [S2] 原始保護價格納入第一極值至信號根的全部影線。
        if bar.atr is None or bar.atr.rounded <= 0:
            return None
        offset = bar.atr.raw * self.params["atr_stop_mult"]
        if is_long:
            extreme = min((first.low, later_low), key=lambda price: price.raw)
            stop = comparison_price(extreme.raw - offset, r)
            reference = comparison_price(bar.ask_close, r)
            if not stop.rounded < reference.rounded:  # [X2]
                return None
            risk = reference.raw - stop.raw
            target = reference.raw + risk * self.params["target_r"]  # [X1] [X2]
        else:
            interval_highs = [item.high for item in interval]
            if not all(isfinite(price.raw) for price in interval_highs):
                return None
            extreme = max(interval_highs, key=lambda price: price.raw)
            stop = comparison_price(extreme.raw + offset, r)
            reference = comparison_price(bar.bid_close, r)
            if not stop.rounded > reference.rounded:  # [X2]
                return None
            risk = stop.raw - reference.raw
            target = reference.raw - risk * self.params["target_r"]  # [X1] [X2]
        if not isfinite(stop.raw) or not isfinite(target):  # [E7]
            return None

        _, track, distance = max(candidates, key=lambda candidate: candidate[0])  # [E7]
        zone = track.zone
        in_trend = self.trend == ("up" if is_long else "down")
        factor = self.params["full_factor" if in_trend else "counter_factor"]  # [P1] [P2]
        snapshot = {
            "atr_method": "wilder",
            "atr_seed": "mean_of_first_period_true_ranges_with_previous_close",
            "daily_trend": self.trend, "with_trend": in_trend, "zone_role": role,
            "zone_converted": zone.converted, "zone_tests": zone.tests,
            "zone_tests_at_touch": track.tests, "min_tests": self.params["min_tests"],
            "daily_close_time": str(self.daily.last_close), "signal_open_time": str(bar.open_time),
            "zone_pivot_time": str(zone.pivot.bar.close_time),
            "zone_confirm_time": str(zone.pivot.confirmed_at),
            "touch_time": str(track.bar.close_time), "touch_bar": track.bar.number,
            "first_time": str(first.close_time), "second_time": str(second.close_time),
            "first_confirm_time": str(points[-2].confirmed_at),
            "second_confirm_time": str(points[-1].confirmed_at),
            "first_bar": first.number, "second_bar": second.number,
            "pair_bars": pair_bars, "pair_max_bars": self.params["pair_max_bars"],
            "risk": risk, "target": target,
        }
        prices = {
            "zone_center": zone.center, "zone_lower": zone.lower, "zone_upper": zone.upper,
            "zone_atr": zone.pivot.bar.atr, "zone_distance": distance, "touch_distance": track.distance,
            "first_extreme": first_px, "second_extreme": second_px,
            "pair_gap": gap, "pair_tolerance": tolerance, "pair_opposite": separation,
            "stop_extreme": extreme, "stop": stop, "reference": reference,
            **self.trend_prices, **shape_prices,
        }
        for prefix, suffix, item in (
            ("", "", bar), ("", "_prev", previous), ("touch_", "", track.bar),
            ("touch_", "_prev", track.previous), ("first_", "", first), ("second_", "", second),
        ):
            prices[f"{prefix}open{suffix}"] = item.opening
            prices[f"{prefix}high{suffix}"] = item.high
            prices[f"{prefix}low{suffix}"] = item.low
            prices[f"{prefix}close{suffix}"] = item.close
            prices[f"{prefix}atr{suffix}"] = item.atr
        if track.last_test is not None:
            test_role, test_prev, test_bar = track.last_test
            snapshot["zone_test_role"] = test_role
            snapshot["zone_test_time"] = str(test_bar.close_time)
            prices.update({"zone_test_close_prev": test_prev.close, "zone_test_close": test_bar.close,
                           "zone_test_high": test_bar.high, "zone_test_low": test_bar.low})
        for prefix, point in (("first", points[-2]), ("second", points[-1]), ("zone", zone.pivot)):
            for index, price in enumerate(point.neighbors):
                prices[f"{prefix}_pivot_neighbor_{index}"] = price
        for index, (other_zone, other_gap) in enumerate(track.alternatives):
            prefix = f"touch_alternative_{index}"
            snapshot[f"{prefix}_pivot_time"] = str(other_zone.pivot.bar.close_time)
            prices[f"{prefix}_lower"] = other_zone.lower
            prices[f"{prefix}_upper"] = other_zone.upper
            prices[f"{prefix}_distance"] = other_gap
        for _, other, other_distance in candidates:
            if other is not track:
                prices["other_zone_distance"] = other_distance
                prices["other_zone_center"] = other.zone.center
                prices["other_zone_lower"] = other.zone.lower
                prices["other_zone_upper"] = other.zone.upper
                snapshot["other_touch_bar"] = other.bar.number
                snapshot["other_zone_pivot_time"] = str(other.zone.pivot.bar.close_time)
                snapshot["other_zone_converted"] = other.zone.converted
        for name, price in prices.items():
            add_price(snapshot, name, price)
        return Open("long" if is_long else "short", stop=stop.raw, target=target,
                    indicators=snapshot, size_factor=factor)
