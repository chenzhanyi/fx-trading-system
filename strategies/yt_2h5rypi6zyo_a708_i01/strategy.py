"""高週期主擺動位回踩與雙底雙頂策略。"""
from __future__ import annotations

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "pullback_bars": 2,
    "atr_period": 14,
    "stop_atr_mult": 1.0,
    "pullback_atr_mult": 1.0,
    "merge_atr_mult": 0.1,
    "target_pivot_side": 1,
}

# [D2] [D3] 各回測以判定週期決定唯一的高週期。
STRUCTURE_TIMEFRAMES = {"H1": "H4", "H4": "D1"}
TUNING_TIMEFRAMES = ("H1", "H4")


class Price(NamedTuple):
    raw: float
    rounded: float


class Bar(NamedTuple):
    close_time: np.datetime64
    high: Price | None
    low: Price | None
    close: Price | None
    open_px: Price | None = None
    open_time: np.datetime64 | None = None
    bid_close: float | None = None
    ask_close: float | None = None

    @property
    def valid_hlc(self):
        return self.high is not None and self.low is not None and self.close is not None


class Pivot(NamedTuple):
    bar: Bar
    price: Price
    neighbors: tuple[Price, ...]


def midpoint_columns(frame, start, fields):
    # [D1] 每個欄位先取出買賣價數組，再計算新收盤根的中間價。
    return tuple(
        (frame[f"bid_{field}"].to_numpy()[start:] + frame[f"ask_{field}"].to_numpy()[start:]) / 2
        for field in fields
    )


def quoted_price(round_price, value):
    # [D1] 原值供指標與指令計價，取整值供比較。
    if isfinite(value):
        raw = float(value)
        return Price(raw, round_price(raw))
    return None


def beyond(price, level, direction):
    # [D1] direction 為 1 時比較高於，為 -1 時比較低於。
    return direction * price.rounded > direction * level.rounded


def keep_extreme(earlier, later, direction):
    # [D1] 同價保留先出現的原值。
    if earlier is None or beyond(later, earlier, direction):
        return later
    return earlier


def overlaps(bar, low, high):
    # [D1] [E1] [E2] 含端點的區間交集。
    return bar.low.rounded <= high.rounded and bar.high.rounded >= low.rounded


class WilderATR:
    def __init__(self, period):
        self.period = period
        self.previous_close = None
        self.seed_total = 0.0
        self.seed_count = 0
        self.value = None

    def advance(self, bar, valid):
        # [D5] 累計首根有效 K 線後的 TR。缺值時由下一根有效 K 線重新起算。
        if not valid:
            self.previous_close = None
            self.seed_total = 0.0
            self.seed_count = 0
            self.value = None
            return
        previous_close = self.previous_close
        self.previous_close = bar.close.raw
        if previous_close is None:
            return
        high, low = bar.high.raw, bar.low.raw
        true_span = max(high - low, abs(high - previous_close), abs(low - previous_close))
        if self.value is None:
            self.seed_total += true_span
            self.seed_count += 1
            if self.seed_count == self.period:
                self.value = self.seed_total / self.period
        else:
            self.value = (self.value * (self.period - 1) + true_span) / self.period


class Pattern:
    def __init__(self, bar, direction):
        # [E2] 按方向取實體邊與影線外沿，建立首底或首頂候選。
        self.first_bar = bar
        self.edge = bar.low if direction == 1 else bar.high
        self.body = keep_extreme(bar.open_px, bar.close, -direction)
        self.extreme = self.edge
        self.departure = None
        self.departure_prev_close = None
        self.test = None


def record_prices(snapshot, **prices):
    for name, price in prices.items():
        if price is not None:
            snapshot[name] = price.raw
            snapshot[f"{name}_r"] = price.rounded


def record_bar(snapshot, prefix, bar, suffix=""):
    if bar is None:
        return
    snapshot[f"{prefix}close_time{suffix}"] = str(bar.close_time)
    if bar.open_time is not None:
        snapshot[f"{prefix}open_time{suffix}"] = str(bar.open_time)
    record_prices(snapshot, **{
        f"{prefix}open_px{suffix}": bar.open_px,
        f"{prefix}high{suffix}": bar.high,
        f"{prefix}low{suffix}": bar.low,
        f"{prefix}close{suffix}": bar.close,
    })


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知策略參數 {sorted(unknown)}")
        for name, value in params.items():
            if (isinstance(value, (bool, np.bool_))
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        self.params = DEFAULTS.copy()
        self.signal_lookback = self.params["atr_period"] + 1
        self.pivot_window_size = self.params["target_pivot_side"] * 2 + 1
        self.high_lookback = max(self.signal_lookback, self.pivot_window_size)
        self.high_atr = WilderATR(self.params["atr_period"])
        self.signal_atr = WilderATR(self.params["atr_period"])
        self.high_bar = None
        self.high_bar_prev = None
        self.high_atr_prev = None
        self.signal_bar = None

        self.direction = 0
        self.upper = None
        self.lower = None
        self.defense = None
        self.advance_price = None
        self.advance_time = None
        self.correction_extreme = None
        self.correction_count = 0
        self.locked = False
        self.has_confirmed_level = False

        self.area_time = None
        self.area_low = None
        self.area_high = None
        self.previous_level = None
        self.previous_level_direction = 0
        self.pattern = None
        self.pivot_window = []
        self.eligible_pivots = []

    def begin_advance(self, direction, price, close_time):
        # [D6] [D7] [D8] 由突破根或新推進極值重新起算。
        self.direction = direction
        self.advance_price = price
        self.advance_time = close_time
        self.correction_extreme = None
        self.correction_count = 0
        self.locked = False

    def publish_level(self, round_price, level, close_time, high_checks):
        # [D9] 同方向且未經盤整的相鄰突破才可能合併。
        self.area_time = close_time
        self.area_low = level
        self.area_high = level
        self.pattern = None
        self.eligible_pivots.clear()
        atr = self.high_atr.value
        previous = self.previous_level
        if atr is not None and previous is not None and self.previous_level_direction == self.direction:
            distance = quoted_price(round_price, abs(level.raw - previous.raw))
            limit = quoted_price(round_price, atr * self.params["merge_atr_mult"])
            high_checks.update(level=level, prior_level=previous, area_distance=distance, area_limit=limit)
            if distance.rounded <= limit.rounded:
                self.area_low = keep_extreme(previous, level, -1)
                self.area_high = keep_extreme(previous, level, 1)
        self.previous_level = level
        self.previous_level_direction = self.direction

    def update_structure(self, round_price, bar, previous, high_checks):
        # [D5] 無效根不更新價格結構，僅中斷未鎖定的連續計數。
        if not bar.valid_hlc:
            if not self.locked:
                self.correction_count = 0
            return

        if self.direction == 0:
            # [D6] [D8] 種子與盤整都由後續收盤嚴格越過固定邊界解除。
            if self.upper is None:
                if self.high_atr.value is not None:
                    self.upper, self.lower = bar.high, bar.low
                return
            high_checks.update(upper=self.upper, lower=self.lower)
            if beyond(bar.close, self.upper, 1):
                direction, level, defense, advance = 1, self.upper, self.lower, bar.high
            elif beyond(bar.close, self.lower, -1):
                direction, level, defense, advance = -1, self.lower, self.upper, bar.low
            else:
                return
            self.defense = defense
            self.begin_advance(direction, advance, bar.close_time)
            if self.has_confirmed_level:
                self.publish_level(round_price, level, bar.close_time, high_checks)
            return

        direction = self.direction
        advance = bar.high if direction == 1 else bar.low
        counter_extreme = bar.low if direction == 1 else bar.high
        high_checks.update(defense=self.defense, advance=self.advance_price,
                           correction_extreme=self.correction_extreme)

        # [D8] 防守位先於推進極值判定。失效根只計入反向極值。
        if beyond(bar.close, self.defense, -direction):
            boundary = keep_extreme(self.correction_extreme, counter_extreme, -direction)
            if direction == 1:
                self.upper, self.lower = self.advance_price, boundary
            else:
                self.upper, self.lower = boundary, self.advance_price
            self.direction = 0
            self.locked = False
            self.area_time = None
            self.area_low = None
            self.area_high = None
            self.previous_level = None
            self.previous_level_direction = 0
            self.pattern = None
            self.eligible_pivots.clear()
            return

        # [D4] [D7] 鎖定後先判斷收盤突破，突破根不計入已確認的回調極值。
        if self.locked:
            if beyond(bar.close, self.advance_price, direction):
                self.defense = self.correction_extreme
                self.has_confirmed_level = True
                self.publish_level(round_price, self.advance_price, bar.close_time, high_checks)
                self.begin_advance(direction, advance, bar.close_time)
            else:
                self.correction_extreme = keep_extreme(self.correction_extreme, counter_extreme, -direction)
            return
        if beyond(advance, self.advance_price, direction):
            self.begin_advance(direction, advance, bar.close_time)
            return

        # [D4] [D7] 追蹤推進極值之後的反向極值，另計相鄰有效根的連續回調。
        self.correction_extreme = keep_extreme(self.correction_extreme, counter_extreme, -direction)
        if previous is not None and previous.valid_hlc and beyond(bar.close, previous.close, -direction):
            self.correction_count += 1
        else:
            self.correction_count = 0
        atr = self.high_atr.value
        if self.correction_count >= self.params["pullback_bars"] and atr is not None:
            depth = quoted_price(round_price, direction * (self.advance_price.raw - self.correction_extreme.raw))
            minimum = quoted_price(round_price, atr * self.params["pullback_atr_mult"])
            high_checks.update(pullback_depth=depth, pullback_minimum=minimum)
            self.locked = depth.rounded >= minimum.rounded

    def update_pivots(self, bar, high_checks):
        # [X3] 等完整左右窗口收盤。每個主位只保留最近兩個合格局部極值，供排除推進根。
        window = self.pivot_window
        window.append(bar)
        if len(window) > self.pivot_window_size:
            window.pop(0)
        if self.area_time is None or len(window) < self.pivot_window_size:
            return
        center_index = self.params["target_pivot_side"]
        center = window[center_index]
        if center.close_time < self.area_time:
            return
        direction = self.direction
        if direction == 1:
            price = center.high
            neighbors = tuple(item.high for index, item in enumerate(window) if index != center_index)
            boundary = self.area_high
        else:
            price = center.low
            neighbors = tuple(item.low for index, item in enumerate(window) if index != center_index)
            boundary = self.area_low
        high_checks.update(pivot_center=price, pivot_boundary=boundary)
        for index, neighbor in enumerate(neighbors):
            high_checks[f"pivot_neighbor_{index}"] = neighbor
        if (price is not None and beyond(price, boundary, direction)
                and all(neighbor is not None and beyond(price, neighbor, direction) for neighbor in neighbors)):
            pivots = self.eligible_pivots
            pivots.append(Pivot(center, price, neighbors))
            if len(pivots) > 2:
                pivots.pop(0)

    def scan_structure(self, ctx, round_price, timeframe, high_checks):
        # [D1] [D3] 閘口只交出已收盤 K 線，從上次處理時間向後逐根推進。
        frame = ctx.bars(timeframe, self.high_lookback)
        if len(frame) == 0:
            return
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.high_bar is None else times.searchsorted(self.high_bar.close_time, side="right")
        if start == len(times):
            return
        highs, lows, closes = midpoint_columns(frame, start, ("high", "low", "close"))
        for close_time, high, low, close in zip(times[start:], highs, lows, closes):
            bar = Bar(close_time, quoted_price(round_price, high), quoted_price(round_price, low),
                      quoted_price(round_price, close))
            previous = self.high_bar
            self.high_bar_prev = previous
            self.high_bar = bar
            self.high_atr_prev = self.high_atr.value
            self.high_atr.advance(bar, bar.valid_hlc)  # [D5]
            high_checks.clear()
            self.update_structure(round_price, bar, previous, high_checks)
            self.update_pivots(bar, high_checks)

    def start_pattern(self, bar):
        # [E1] [E2] 突破收盤後開出的判定根才可登記首次回踩。
        if bar.open_time >= self.area_time and overlaps(bar, self.area_low, self.area_high):
            self.pattern = Pattern(bar, self.direction)

    def update_pattern(self, bar, previous):
        # [F1] [F2] 沒有已啟用的回踩區時，兩個方向都暫停入場。
        if self.direction == 0 or self.area_time is None:
            return None
        pattern = self.pattern
        if pattern is None:
            self.start_pattern(bar)
            return None

        direction = self.direction
        wick = bar.low if direction == 1 else bar.high
        if pattern.departure is None:
            # [E2] 離區前更新候選。獨立離區根需整根脫離且收盤順轉。
            if beyond(wick, pattern.edge, -direction):
                self.pattern = Pattern(bar, direction)
            elif (beyond(wick, pattern.body, direction) and previous is not None
                  and beyond(bar.close, previous.close, direction)):
                pattern.departure = bar
                pattern.departure_prev_close = previous.close
            return None

        # [E1] [E3] [E4] [E5] 固定首底或首頂後逐根檢查收盤，越界根可重新候選。
        if beyond(bar.close, pattern.edge, -direction):
            self.pattern = None
            self.start_pattern(bar)
            return None

        prior_extreme = pattern.extreme
        pattern.extreme = keep_extreme(prior_extreme, wick, -direction)
        if pattern.test is None:
            low, high = (pattern.edge, pattern.body) if direction == 1 else (pattern.body, pattern.edge)
            if overlaps(bar, low, high):  # [E3] [E4] 第一根重新觸及終止區。
                pattern.test = bar
            return None
        if beyond(bar.close, bar.open_px, direction):  # [E3] [E4] 測試根之後才可確認。
            self.pattern = None  # [E5] 首次確認消耗型態，與是否能發單無關。
            return pattern, prior_extreme
        return None

    def select_target(self, round_price):
        # [X1] [X2] [X3] 先取推進極值，從最近的合格局部頂底排除推進根。
        base = self.advance_price
        for pivot in reversed(self.eligible_pivots):
            if pivot.bar.close_time == self.advance_time:
                continue
            distance = quoted_price(round_price, abs(pivot.price.raw - base.raw))
            limit = quoted_price(round_price, self.high_atr.value * self.params["merge_atr_mult"])
            target = base
            if distance.rounded <= limit.rounded:
                if pivot.bar.close_time < self.advance_time:
                    target = keep_extreme(pivot.price, base, -self.direction)
                else:
                    target = keep_extreme(base, pivot.price, -self.direction)
            return target, pivot, distance, limit
        return base, None, None, None

    def make_entry(self, ctx, round_price, bar, previous, previous_atr, confirmation, high_checks):
        # [D5] [E5] [F3] 任一 ATR 不可用、有持倉或有掛單時不發入場指令。
        atr = self.signal_atr.value
        high_atr = self.high_atr.value
        if atr is None or high_atr is None or ctx.position is not None or ctx.order is not None:
            return None
        direction = self.direction
        pattern, prior_extreme = confirmation
        # [S1] [S2] 未取整的型態極值及 ATR 決定初始止損原值。
        stop = quoted_price(round_price, pattern.extreme.raw - direction * atr * self.params["stop_atr_mult"])
        target, pivot, distance, limit = self.select_target(round_price)
        executable_close = quoted_price(round_price, bar.ask_close if direction == 1 else bar.bid_close)
        # [F3] 多單用賣價收盤，空單用買價收盤。兩端都須嚴格夾住確認根的報價。
        if (stop is None or executable_close is None or not beyond(executable_close, stop, direction)
                or not beyond(target, executable_close, direction)):
            return None

        snapshot = {
            "atr_method": "wilder",
            "atr_seed": "mean_of_first_n_tr_with_previous_close",
            "atr": atr,
            "atr_prev": previous_atr,
            "structure_atr": high_atr,
            "structure_atr_prev": self.high_atr_prev,
            "area_time": str(self.area_time),
            "target_base_time": str(self.advance_time),
        }
        record_bar(snapshot, "", bar)
        record_bar(snapshot, "", previous, "_prev")
        record_bar(snapshot, "structure_", self.high_bar)
        record_bar(snapshot, "structure_", self.high_bar_prev, "_prev")
        record_bar(snapshot, "first_", pattern.first_bar)
        record_bar(snapshot, "departure_", pattern.departure)
        record_bar(snapshot, "test_", pattern.test)
        record_prices(snapshot, stop=stop, target=target, executable_close=executable_close,
                      area_low=self.area_low, area_high=self.area_high, first_edge=pattern.edge,
                      first_body=pattern.body, departure_close_prev=pattern.departure_prev_close,
                      pattern_extreme=pattern.extreme, pattern_extreme_prev=prior_extreme,
                      target_base=self.advance_price, target_distance=distance, target_merge_limit=limit)
        if previous is not None:
            prev_quote = previous.ask_close if direction == 1 else previous.bid_close
            record_prices(snapshot, executable_close_prev=quoted_price(round_price, prev_quote))
        if pivot is not None:
            record_bar(snapshot, "target_pivot_", pivot.bar)
            record_prices(snapshot, target_pivot=pivot.price)
            for index, neighbor in enumerate(pivot.neighbors):
                record_prices(snapshot, **{f"target_pivot_neighbor_{index}": neighbor})
        record_prices(snapshot, **{f"structure_checked_{name}": price for name, price in high_checks.items()})

        # [X4] 固定止損和止盈由引擎執行出場。[P1] 使用全額基礎倉位。
        return Open("long" if direction == 1 else "short", stop=stop.raw, target=target.raw,
                    indicators=snapshot, size_factor=1.0)

    def on_bar(self, ctx):
        # [D2] [D3] 同時收盤時先更新高週期，再處理當前判定根。
        timeframe = ctx.timeframe
        structure_timeframe = STRUCTURE_TIMEFRAMES.get(timeframe)
        if structure_timeframe is None:
            raise ValueError(f"不支援判定週期 {timeframe}")
        round_price = ctx.round_price
        high_checks = {}
        self.scan_structure(ctx, round_price, structure_timeframe, high_checks)

        frame = ctx.bars(timeframe, self.signal_lookback)
        if len(frame) == 0:
            return None
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.signal_bar is None else times.searchsorted(self.signal_bar.close_time, side="right")
        if start == len(times):
            return None
        open_times = frame["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
        bid_closes = frame["bid_close"].to_numpy()[start:]
        ask_closes = frame["ask_close"].to_numpy()[start:]
        opens, highs, lows = midpoint_columns(frame, start, ("open", "high", "low"))
        closes = (bid_closes + ask_closes) / 2
        for close_time, open_time, open_px, high, low, close, bid, ask in zip(
                times[start:], open_times, opens, highs, lows, closes, bid_closes, ask_closes):
            bar = Bar(close_time, quoted_price(round_price, high), quoted_price(round_price, low),
                      quoted_price(round_price, close), quoted_price(round_price, open_px), open_time,
                      float(bid), float(ask))
            previous = self.signal_bar
            previous_atr = self.signal_atr.value
            self.signal_bar = bar
            valid = bar.valid_hlc and bar.open_px is not None
            self.signal_atr.advance(bar, valid)  # [D5] 回看根用於初始化，型態只在當前根判定。
            if not valid:
                self.pattern = None  # [E5] 無效根清空所有型態進度。
        if not valid:
            return None
        confirmation = self.update_pattern(bar, previous)
        if confirmation is None:
            return None
        return self.make_entry(ctx, round_price, bar, previous, previous_atr, confirmation, high_checks)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
