"""H4 主結構區與 RSI 背離波段策略。"""

from dataclasses import dataclass
from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import atr, rsi


DEFAULTS = {
    "rsi_period": 14,
    "protect_r": 1.4,
    "risk_pct": 1,
    "structure_bars": 150,
    "swing_bars": 2,
    "atr_period": 14,
    "zone_half_atr": 0.5,
    "test_count": 2,
    "departure_atr": 3,
    "departure_bars": 10,
    "stop_buffer": 0.1,
}

EURUSD_POINT = float("0.0001")
DIRECTIONS = ("long", "short")


class Value(NamedTuple):
    raw: float
    rounded: float


class H4Bar(NamedTuple):
    index: int
    time: object
    high: Value
    low: Value
    close: Value
    bid_low: float
    ask_high: float


class Swing(NamedTuple):
    bar: H4Bar
    price: Value
    neighbors: tuple


@dataclass
class Zone:
    swing: Swing
    lower: Value
    upper: Value
    center_atr: float
    departure_level: Value
    tests: int
    worst_close: Value | None = None
    departure_close: Value | None = None


class Signal(NamedTuple):
    direction: str
    time: object
    lower: Value
    upper: Value
    stop_extreme: Value
    evidence: dict


@dataclass
class TradeState:
    sent_at: object
    initial_stop: float
    touched_at: object | None = None
    touch_extreme: Value | None = None
    touch_previous_extreme: Value | None = None
    modify_at: object | None = None


def price(ctx, raw):
    # [D3]
    raw = float(raw)
    rounded = ctx.round_price(raw) if isfinite(raw) else float("nan")
    return Value(raw, rounded)


def midpoint(bars, field, start=0):
    # [D3]
    bid = bars[f"bid_{field}"].to_numpy(dtype=float)[start:]
    ask = bars[f"ask_{field}"].to_numpy(dtype=float)[start:]
    return (bid + ask) / 2


def snapshot(**values):
    recorded = {}
    for name, value in values.items():
        recorded[name] = value.raw if isfinite(value.raw) else None
        recorded[f"{name}_r"] = value.rounded if isfinite(value.rounded) else None
    return recorded


def inside(value, lower, upper):
    return lower.rounded <= value.rounded <= upper.rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}，收到 {value!r}")

        self.params = DEFAULTS.copy()
        self.h4_need = self.params["structure_bars"] + max(
            self.params["swing_bars"], self.params["rsi_period"], self.params["atr_period"]
        ) + 1
        self.h4_tail = []
        self.swings = {direction: [] for direction in DIRECTIONS}
        self.zones = {direction: [] for direction in DIRECTIONS}
        self.pending = {direction: None for direction in DIRECTIONS}
        self.trade = None
        self.first_h1 = True

    def new_h4(self, ctx):
        # [D3] 用收盤時刻辨認新根，只轉換本次新增的行情。
        latest = ctx.bars("H4", 1)
        if not len(latest):
            return []
        last = self.h4_tail[-1] if self.h4_tail else None
        if last is not None and latest["close_time"].to_numpy()[-1] <= last.time:
            return []

        bars = ctx.bars("H4", self.h4_need)
        times = bars["close_time"].to_numpy()
        start = 0 if last is None else int(times.searchsorted(last.time, side="right"))
        highs, lows, closes = (midpoint(bars, field, start) for field in ("high", "low", "close"))
        bid_lows = bars["bid_low"].to_numpy(dtype=float)[start:]
        ask_highs = bars["ask_high"].to_numpy(dtype=float)[start:]
        first_index = 0 if last is None else last.index + 1
        return [
            H4Bar(first_index + offset, time, price(ctx, high), price(ctx, low), price(ctx, close),
                  float(bid_low), float(ask_high))
            for offset, (time, high, low, close, bid_low, ask_high) in enumerate(
                zip(times[start:], highs, lows, closes, bid_lows, ask_highs)
            )
        ]

    def advance_h4(self, ctx, bar, check_entry=False):
        self.h4_tail.append(bar)
        if len(self.h4_tail) > self.h4_need:
            del self.h4_tail[0]

        # [E3] 背離查前一根 H4 截面，先評估，再讓新根更新結構。
        signals = self.divergences(ctx, bar) if check_entry else ()
        self.advance_structure(ctx, bar)
        return signals

    def advance_structure(self, ctx, bar):
        # [D4] 新收盤根恰好能確認一個中心位置。
        wing = self.params["swing_bars"]
        low_swing, high_swing = None, None
        if len(self.h4_tail) >= wing + wing + 1:
            latest_center = self.h4_tail[-wing - 1]
            neighbors = self.h4_tail[-wing - wing - 1:-wing - 1] + self.h4_tail[-wing:]
            neighbor_lows = tuple(item.low for item in neighbors)
            neighbor_highs = tuple(item.high for item in neighbors)
            if all(latest_center.low.rounded < item.rounded for item in neighbor_lows):
                low_swing = Swing(latest_center, latest_center.low, neighbor_lows)
            if all(latest_center.high.rounded > item.rounded for item in neighbor_highs):
                high_swing = Swing(latest_center, latest_center.high, neighbor_highs)

        center_atr = float("nan")
        if low_swing is not None or high_swing is not None:
            # [D3] 平台 ATR 數值為截至中心根的簡單平均 TR。
            period = self.params["atr_period"]
            history = self.h4_tail[-wing - period - 1:-wing]
            if len(history) == period + 1:
                center_atr = atr(
                    [item.high.raw for item in history],
                    [item.low.raw for item in history],
                    [item.close.raw for item in history],
                    period,
                )

        first = bar.index - self.params["structure_bars"] + 1
        for direction, swing in zip(DIRECTIONS, (low_swing, high_swing)):
            self.advance_side(ctx, direction, bar, first, swing, center_atr)

    def advance_side(self, ctx, direction, bar, first, swing, center_atr):
        # [D4] 隨截止時刻移動，僅移出剛離開窗口的擺點。
        swings = self.swings[direction]
        expired = swings.pop(0) if swings and swings[0].bar.index < first else None
        if swing is not None:
            swings.append(swing)

        # [D5] 每區只計入新擺點、扣除過期擺點，並處理新 H4 的收盤。
        surviving = []
        for zone in self.zones[direction]:
            if zone.swing.bar.index < first or not self.update_zone(zone, bar, direction):
                continue
            if expired is not None and inside(expired.price, zone.lower, zone.upper):
                zone.tests -= 1
            if swing is not None and inside(swing.price, zone.lower, zone.upper):
                zone.tests += 1
            surviving.append(zone)
        self.zones[direction] = surviving

        if swing is None or not isfinite(center_atr):
            return
        half_width = center_atr * self.params["zone_half_atr"]
        if half_width <= 0:
            return
        lower = price(ctx, swing.price.raw - half_width)
        upper = price(ctx, swing.price.raw + half_width)
        sign = 1 if direction == "long" else -1
        departure = price(ctx, swing.price.raw + sign * center_atr * self.params["departure_atr"])
        tests = sum(inside(item.price, lower, upper) for item in swings)
        zone = Zone(swing, lower, upper, center_atr, departure, tests)
        # [D5] 確認中心時，也要納入中心至確認根之間已收盤的行情。
        if all(self.update_zone(zone, item, direction) for item in self.h4_tail[-self.params["swing_bars"]:]):
            surviving.append(zone)

    def update_zone(self, zone, bar, direction):
        # [D5] 越過區外界才失效。記下有效期內最不利收盤，及推動窗口最有利收盤。
        support = direction == "long"
        close = bar.close
        if not isfinite(close.rounded):
            return True
        if support and close.rounded < zone.lower.rounded:
            return False
        if not support and close.rounded > zone.upper.rounded:
            return False

        sign = 1 if support else -1
        if zone.worst_close is None or sign * close.rounded < sign * zone.worst_close.rounded:
            zone.worst_close = close
        if bar.index - zone.swing.bar.index <= self.params["departure_bars"]:
            if zone.departure_close is None or sign * close.rounded > sign * zone.departure_close.rounded:
                zone.departure_close = close
        return True

    def main_zone(self, zone, direction):
        # [D2] [D5] 區中心本身計一次測試，再以重複測試或起始推動確認。
        if zone.tests >= self.params["test_count"]:
            return True
        if zone.departure_close is None:
            return False
        if direction == "long":
            return zone.departure_close.rounded >= zone.departure_level.rounded
        return zone.departure_close.rounded <= zone.departure_level.rounded

    def select_zone(self, direction, *, extreme=None, threshold=None):
        # [E3] [F1] [X3] 兩種選區都按取整後近側邊界排序，同價取最近中心。
        support = direction == "long"
        choices = []
        for zone in self.zones[direction]:
            if not self.main_zone(zone, direction):
                continue
            edge = zone.upper.rounded if support else zone.lower.rounded
            if extreme is not None and not inside(extreme, zone.lower, zone.upper):
                continue
            if threshold is not None and (edge > threshold.rounded if support else edge < threshold.rounded):
                continue
            choices.append((edge if support else -edge, zone.swing.bar.index, zone))
        return max(choices)[-1] if choices else None

    def zone_snapshot(self, zone, direction):
        values = {"zone_center": zone.swing.price, "zone_lower": zone.lower, "zone_upper": zone.upper,
                  "departure_level": zone.departure_level}
        if zone.worst_close is not None:
            values["zone_worst_close"] = zone.worst_close
        if zone.departure_close is not None:
            values["departure_close"] = zone.departure_close
        for index, value in enumerate(zone.swing.neighbors):
            values[f"zone_swing_neighbor_{index}"] = value
        hits = (item for item in self.swings[direction] if inside(item.price, zone.lower, zone.upper))
        for index, item in enumerate(hits):
            values[f"zone_test_{index}"] = item.price
        return {**snapshot(**values), "zone_center_time": str(zone.swing.bar.time),
                "zone_atr": zone.center_atr, "atr_method": "sma_of_true_range", "zone_tests": zone.tests}

    def divergences(self, ctx, bar):
        # [D1] [D3] 同一 H4 回看窗口內，當根和參照根使用同一次 Wilder RSI 序列。
        if len(self.h4_tail) <= self.params["rsi_period"]:
            return ()
        candidates = []
        for direction in DIRECTIONS:
            swings = self.swings[direction]
            if not swings:
                continue
            reference = swings[-1]
            extreme = bar.low if direction == "long" else bar.high
            sign = 1 if direction == "long" else -1
            # [E1] [E2] [E3] 價格創出同方向新極值。
            if not sign * extreme.rounded < sign * reference.price.rounded:
                continue
            zone = self.select_zone(direction, extreme=extreme)  # [F1]
            if zone is not None:
                candidates.append((direction, sign, reference, extreme, zone))
        if not candidates:
            return ()

        closes = np.fromiter((item.close.raw for item in self.h4_tail), dtype=float, count=len(self.h4_tail))
        series = rsi(closes, self.params["rsi_period"])
        current_rsi = price(ctx, series[-1])
        previous_rsi = price(ctx, series[-2])
        previous = self.h4_tail[-2]
        signals = []
        for direction, sign, reference, extreme, zone in candidates:
            offset = reference.bar.index - self.h4_tail[0].index
            reference_rsi = price(ctx, series[offset])
            # [E1] [E2] [E3] RSI 的方向與價格極值相反。
            if not sign * current_rsi.rounded > sign * reference_rsi.rounded:
                continue
            stop_extreme = price(ctx, bar.bid_low if direction == "long" else bar.ask_high)
            if not isfinite(stop_extreme.raw):
                continue
            evidence = self.zone_snapshot(zone, direction)
            evidence.update(snapshot(h4_extreme=extreme, h4_extreme_prev=previous.low if direction == "long" else previous.high,
                                     divergence_reference=reference.price, h4_rsi=current_rsi, h4_rsi_prev=previous_rsi,
                                     rsi_reference=reference_rsi, h4_stop_extreme=stop_extreme))
            evidence.update(snapshot(**{f"reference_neighbor_{index}": value
                                        for index, value in enumerate(reference.neighbors)}))
            evidence.update(h4_signal_time=str(bar.time), h4_structure_cutoff=str(previous.time),
                            divergence_reference_time=str(reference.bar.time), rsi_seed="wilder_sma_at_window_start",
                            rsi_window_start=str(self.h4_tail[0].time))
            signals.append(Signal(direction, bar.time, zone.lower, zone.upper, stop_extreme, evidence))
        return signals

    def zone_check_h1(self, ctx, h1, signal):
        values = {f"h1_mid_{field}": price(ctx, midpoint(h1, field)[-1])
                  for field in ("high", "low", "close")}
        high = values["h1_mid_high"].rounded
        low = values["h1_mid_low"].rounded
        close = values["h1_mid_close"].rounded
        # [F2] 當根觸及選定區，收盤留在允許側。
        intersects = high >= signal.lower.rounded and low <= signal.upper.rounded
        allowed = close >= signal.lower.rounded if signal.direction == "long" else close <= signal.upper.rounded
        return values if intersects and allowed else None

    def entry(self, ctx, h1):
        # [E6]
        if not len(h1):
            return None
        starts_at = h1["open_time"].to_numpy()[-1]
        for direction, signal in self.pending.items():
            if signal is None or starts_at < signal.time:
                continue
            values = self.zone_check_h1(ctx, h1, signal)
            if values is None:
                self.pending[direction] = None  # [F2]
                continue
            if len(h1) < 2:
                continue
            mid_opens = midpoint(h1, "open")
            mid_closes = midpoint(h1, "close")
            open_px = price(ctx, mid_opens[-1])
            close_px = values["h1_mid_close"]
            previous_open = price(ctx, mid_opens[-2])
            previous_close = price(ctx, mid_closes[-2])
            open_r, close_r = open_px.rounded, close_px.rounded
            prev_open_r, prev_close_r = previous_open.rounded, previous_close.rounded
            if direction == "long":
                # [E4]
                engulf = (close_r > open_r and prev_close_r < prev_open_r
                          and open_r <= prev_close_r and close_r >= prev_open_r
                          and (open_r < prev_close_r or close_r > prev_open_r))
            else:
                # [E5]
                engulf = (close_r < open_r and prev_close_r > prev_open_r
                          and open_r >= prev_close_r and close_r <= prev_open_r
                          and (open_r > prev_close_r or close_r < prev_open_r))
            if not engulf:
                continue

            # [S1] [S2] 初始止損以三個原始價格的最外側再外移。
            field = "bid_low" if direction == "long" else "ask_high"
            extremes = h1[field].to_numpy(dtype=float)
            h1_stop_extreme = price(ctx, extremes[-1])
            if not isfinite(h1_stop_extreme.raw):
                continue
            buffer = self.params["stop_buffer"] * EURUSD_POINT
            if direction == "long":
                stop = min(signal.lower.raw, signal.stop_extreme.raw, h1_stop_extreme.raw) - buffer
            else:
                stop = max(signal.upper.raw, signal.stop_extreme.raw, h1_stop_extreme.raw) + buffer

            values.update(h1_mid_open=open_px, h1_mid_open_prev=previous_open, h1_mid_close_prev=previous_close,
                          h1_mid_high_prev=price(ctx, midpoint(h1, "high")[-2]),
                          h1_mid_low_prev=price(ctx, midpoint(h1, "low")[-2]), h1_stop_extreme=h1_stop_extreme,
                          h1_stop_extreme_prev=price(ctx, extremes[-2]), initial_stop=price(ctx, stop))
            evidence = {**signal.evidence, **snapshot(**values), "h1_open_time": str(starts_at),
                        "h1_close_time": str(ctx.now), "risk_pct": self.params["risk_pct"]}
            self.trade = TradeState(ctx.now, stop)
            # [E6] 發出開倉時清空兩方向訊號。
            self.pending = dict.fromkeys(DIRECTIONS)
            # [P1] 基礎倉位由回測設為每筆權益風險 1%，此處使用整筆。
            # [X1] [X3] 門檻只用於保本與選區，開倉不設固定止盈。
            return Open(direction, stop=stop, size_factor=1, indicators=evidence)
        return None

    def manage_s4(self, ctx, h1, trade, position, buy, level):
        starts_at = h1["open_time"].to_numpy()[-1]
        if starts_at < trade.sent_at:
            return None
        extreme_name = "bid_high" if buy else "ask_low"
        close_name = "bid_close" if buy else "ask_close"
        extremes = h1[extreme_name].to_numpy(dtype=float)
        extreme = price(ctx, extremes[-1])
        # [S3] [S4] 首次觸及後保留觸及證據，後續 H1 仍按當前收盤處理。
        crossed = extreme.rounded >= level.rounded if buy else extreme.rounded <= level.rounded
        if trade.touched_at is None and crossed:
            trade.touched_at = ctx.now
            trade.touch_extreme = extreme
            if len(h1) >= 2:
                trade.touch_previous_extreme = price(ctx, extremes[-2])
        # [D3] [S4] 用引擎回報的原始價格確認保本。
        if trade.touched_at is None or position.stop == position.entry_price:
            return None
        close = price(ctx, h1[close_name].to_numpy(dtype=float)[-1])
        if not isfinite(close.rounded):
            return None
        entry = price(ctx, position.entry_price)
        favorable = close.rounded > entry.rounded if buy else close.rounded < entry.rounded
        if favorable:
            trade.modify_at = ctx.now
            return Modify(stop=position.entry_price)
        return Close("保本門檻觸及後收盤退回成交價", indicators=self.exit_snapshot(ctx, h1, trade, position, buy, level))

    def exit_snapshot(self, ctx, h1, trade, position, buy, level):
        extreme = h1["bid_high" if buy else "ask_low"].to_numpy(dtype=float)
        close = h1["bid_close" if buy else "ask_close"].to_numpy(dtype=float)
        values = {"h1_exit_extreme": price(ctx, extreme[-1]), "h1_exit_close": price(ctx, close[-1]),
                  "entry_price": price(ctx, position.entry_price), "reported_stop": price(ctx, position.stop),
                  "initial_stop": price(ctx, trade.initial_stop), "protection_level": level}
        if len(h1) >= 2:
            values.update(h1_exit_extreme_prev=price(ctx, extreme[-2]), h1_exit_close_prev=price(ctx, close[-2]))
        if trade.touch_extreme is not None:
            values["protection_touch"] = trade.touch_extreme
        if trade.touch_previous_extreme is not None:
            values["protection_touch_prev"] = trade.touch_previous_extreme
        return {**snapshot(**values), "entry_signal_time": str(trade.sent_at),
                "protection_touch_time": str(trade.touched_at),
                "break_even_modify_time": str(trade.modify_at) if trade.modify_at is not None else None,
                "h1_open_time": str(h1["open_time"].to_numpy()[-1]), "h1_close_time": str(ctx.now)}

    def structure_exit(self, ctx, h1, trade, position, buy, level):
        # [D3] [X2] [X3] 保本改單已生效，且只使用改單時刻之後開盤的 H1。
        cutoff = h1["open_time"].to_numpy()[-1]
        if trade.modify_at is None or position.stop != position.entry_price or cutoff < trade.modify_at:
            return None
        opposite = "short" if buy else "long"
        zone = self.select_zone(opposite, threshold=level)
        if zone is None:
            return None
        if buy:
            high = price(ctx, h1["bid_high"].to_numpy(dtype=float)[-1])
            close = price(ctx, h1["bid_close"].to_numpy(dtype=float)[-1])
            reacted = high.rounded >= zone.lower.rounded and close.rounded < zone.lower.rounded
        else:
            low = price(ctx, h1["ask_low"].to_numpy(dtype=float)[-1])
            close = price(ctx, h1["ask_close"].to_numpy(dtype=float)[-1])
            reacted = low.rounded <= zone.upper.rounded and close.rounded > zone.upper.rounded
        if not reacted:
            return None
        evidence = self.exit_snapshot(ctx, h1, trade, position, buy, level)
        evidence.update(self.zone_snapshot(zone, opposite), h4_structure_cutoff=str(cutoff))
        return Close("對面主結構區出現反向反應", indicators=evidence)

    def on_bar(self, ctx):
        # [D3] 固定 EURUSD、H1 判定。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None
        first = self.first_h1
        self.first_h1 = False
        new_bars = self.new_h4(ctx)
        position = ctx.position

        if position is not None:
            # [S4] [X3] 用 H1 開盤時的 H4 截面評估出場，再加入其後收盤的 H4。
            h1 = ctx.bars("H1", 2)
            instruction = None
            split = 0
            if len(h1) and self.trade is not None:
                cutoff = h1["open_time"].to_numpy()[-1]
                while split < len(new_bars) and new_bars[split].time <= cutoff:
                    self.advance_h4(ctx, new_bars[split])
                    split += 1
                buy = position.direction == "long"
                trade = self.trade
                distance = abs(position.entry_price - trade.initial_stop)
                sign = 1 if buy else -1
                level = price(ctx, position.entry_price + sign * self.params["protect_r"] * distance)
                instruction = self.manage_s4(ctx, h1, trade, position, buy, level)
                if instruction is None:
                    instruction = self.structure_exit(ctx, h1, trade, position, buy, level)
            for bar in new_bars[split:]:
                self.advance_h4(ctx, bar)
            return instruction

        self.trade = None  # [S4] 持倉結束，清除保本狀態。
        # [E6] 先查已登記訊號；只有空倉且無掛單，才可進場或登記新訊號。
        can_enter = ctx.order is None
        instruction = None
        h1 = None
        if can_enter and any(self.pending.values()):
            h1 = ctx.bars("H1", 2)
            instruction = self.entry(ctx, h1)
        for bar in new_bars:
            check_entry = can_enter and instruction is None and (not first or bar.time == ctx.now)
            for signal in self.advance_h4(ctx, bar, check_entry):
                # [E6] 新訊號此根只登記；[F2] 遇時間缺口仍從首根合資格 H1 查失效。
                self.pending[signal.direction] = signal
                if signal.time < ctx.now:
                    if h1 is None:
                        h1 = ctx.bars("H1", 2)
                    if len(h1) and h1["open_time"].to_numpy()[-1] >= signal.time:
                        if self.zone_check_h1(ctx, h1, signal) is None:
                            self.pending[signal.direction] = None
        return instruction
