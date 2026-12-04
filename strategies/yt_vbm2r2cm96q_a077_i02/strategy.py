"""主擺動防守位破位回踩反轉。"""

from __future__ import annotations

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "pullback_candles": 3,
    "min_tests": 2,
    "test_lookback": 150,
    "atr_period": 14,
    "zone_atr_factor": 0.25,
    "stop_buffer": 2,
    "reward_risk": 1.4,
}

POINT_PRICE = float("0.0001")  # [S3] EURUSD 的固定點值


class Price(NamedTuple):
    raw: float
    rounded: float


class Bar(NamedTuple):
    open_px: Price
    high: Price
    low: Price
    close: Price


class Swing(NamedTuple):
    candidate: Price
    pullback_extreme: Price | None
    opposing_candles: int


class Zone(NamedTuple):
    center: Price
    lower: Price
    upper: Price
    breakout_close: Price
    atr_value: float
    test_count: int


class Confirmation(NamedTuple):
    zone: Zone
    retest_low: Price
    retest_high: Price
    retest_low_prev: Price | None
    retest_high_prev: Price | None


def price_pair(round_price, value):
    raw = float(value)
    return Price(raw, round_price(raw))


def intersects(high_r, low_r, lower_r, upper_r):
    # [D8] [D9]
    return (high_r >= lower_r) & (low_r <= upper_r)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if (isinstance(value, (bool, np.bool_, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}，收到 {value!r}")

        self.params = DEFAULTS.copy()
        self.prior_bars = max(self.params["test_lookback"], self.params["atr_period"] + 1)
        self.history = []
        self.last_close_time = None
        self.direction = 0
        self.defense = None
        self.swings = {1: None, -1: None}
        self.zone = None
        self.retest_low = None
        self.retest_high = None

    def advance_swing(self, direction, candidate_px, pullback_px, close_px, candle):
        # [D2] [D3] [D4] 用同一組規則追蹤兩個方向
        swing = self.swings[direction]
        if swing is None:
            self.swings[direction] = Swing(candidate_px, None, 0)
            return None

        confirmed = swing.opposing_candles >= self.params["pullback_candles"]
        if confirmed:
            if direction * close_px.rounded > direction * swing.candidate.rounded:
                self.swings[direction] = Swing(candidate_px, None, 0)
                return swing.pullback_extreme
        elif direction * candidate_px.rounded > direction * swing.candidate.rounded:
            self.swings[direction] = Swing(candidate_px, None, 0)
            return None

        extreme = swing.pullback_extreme
        if extreme is None or direction * pullback_px.rounded < direction * extreme.rounded:
            extreme = pullback_px
        count = swing.opposing_candles + int(not confirmed and candle == -direction)
        self.swings[direction] = Swing(swing.candidate, extreme, count)
        return None

    def advance_structure(self, bar, candle):
        # [D5] [D6] 用原防守位先判反轉
        direction = self.direction
        defense = self.defense
        if defense is not None and direction * bar.close.rounded < direction * defense.rounded:
            self.direction = -direction
            self.defense = None
            self.swings[direction] = None
            candidate = bar.low if direction == 1 else bar.high
            self.swings[-direction] = Swing(candidate, None, 0)
            return defense

        # [D5] 未定方向時兩邊獨立更新
        if direction == 0:
            upper_break = self.advance_swing(1, bar.high, bar.low, bar.close, candle)
            lower_break = self.advance_swing(-1, bar.low, bar.high, bar.close, candle)
            if upper_break is not None and lower_break is not None:
                self.swings[1] = Swing(bar.high, None, 0)
                self.swings[-1] = Swing(bar.low, None, 0)
            elif upper_break is not None:
                self.direction = 1
                self.defense = upper_break
                self.swings[-1] = None
            elif lower_break is not None:
                self.direction = -1
                self.defense = lower_break
                self.swings[1] = None
            return None

        if direction == 1:
            next_defense = self.advance_swing(1, bar.high, bar.low, bar.close, candle)
        else:
            next_defense = self.advance_swing(-1, bar.low, bar.high, bar.close, candle)
        if next_defense is not None:
            self.defense = next_defense
        return None

    def build_zone(self, round_price, center, breakout_close):
        # [D7] 歷史僅到破位前一根，ATR 視窗另含一根供前收盤
        period = self.params["atr_period"]
        atr_bars = self.history[-(period + 1):]
        atr_value = atr(
            np.array([bar.high.raw for bar in atr_bars]),
            np.array([bar.low.raw for bar in atr_bars]),
            np.array([bar.close.raw for bar in atr_bars]),
            period,
        )
        if not isfinite(atr_value):
            return None
        half_width = atr_value * self.params["zone_atr_factor"]
        lower = price_pair(round_price, center.raw - half_width)
        upper = price_pair(round_price, center.raw + half_width)

        # [D8] 視窗首根相交與每次由不相交轉為相交，各計一段
        test_bars = self.history[-self.params["test_lookback"]:]
        highs_r = np.array([bar.high.rounded for bar in test_bars])
        lows_r = np.array([bar.low.rounded for bar in test_bars])
        touches = intersects(highs_r, lows_r, lower.rounded, upper.rounded)
        test_count = int(touches[0]) + int(np.count_nonzero(touches[1:] & ~touches[:-1]))
        if test_count < self.params["min_tests"]:  # [F1]
            return None
        return Zone(center, lower, upper, breakout_close, atr_value, test_count)

    def clear_setup(self):
        # [D9]
        self.zone = None
        self.retest_low = None
        self.retest_high = None

    def advance_retest(self, bar, previous, candle):
        zone = self.zone
        if zone is None:
            return None

        # [D9] [F1] 從首次相交到第一根離區 K 線，均可確認
        touching = intersects(bar.high.rounded, bar.low.rounded, zone.lower.rounded, zone.upper.rounded)
        prior_low, prior_high = self.retest_low, self.retest_high
        if prior_low is None and not touching:
            return None

        # [S3] 極值包含確認根，取整後平價保留已記錄的原值
        if prior_low is None or bar.low.rounded < prior_low.rounded:
            self.retest_low = bar.low
        if prior_high is None or bar.high.rounded > prior_high.rounded:
            self.retest_high = bar.high

        if self.direction == 1:
            confirmed = candle == 1 and bar.close.rounded > previous.high.rounded  # [E1]
        else:
            confirmed = candle == -1 and bar.close.rounded < previous.low.rounded  # [E2]

        if confirmed:
            confirmation = Confirmation(zone, self.retest_low, self.retest_high, prior_low, prior_high)
            self.clear_setup()  # [D9] 先消耗設定，再由當前判定檢查是否能發單
            return confirmation
        if not touching:
            self.clear_setup()  # [D9]
        return None

    def entry_order(
        self, round_price, confirmation, bar, previous, bid_close, ask_close, defense, swing,
    ):
        zone = confirmation.zone
        buffer = self.params["stop_buffer"] * POINT_PRICE
        reward_risk = self.params["reward_risk"]
        if self.direction == 1:
            # [S1] [S3] 平價取區域原值
            extreme = confirmation.retest_low
            anchor = extreme if extreme.rounded < zone.lower.rounded else zone.lower
            stop = price_pair(round_price, anchor.raw - buffer)
            reference = price_pair(round_price, ask_close)  # [X2]
            if reference.rounded <= stop.rounded:  # [F3]
                return None
            target = reference.raw + reward_risk * (reference.raw - stop.raw)  # [X1] [X2]
            direction = "long"
        else:
            # [S2] [S3] 平價取區域原值
            extreme = confirmation.retest_high
            anchor = extreme if extreme.rounded > zone.upper.rounded else zone.upper
            stop = price_pair(round_price, anchor.raw + buffer)
            reference = price_pair(round_price, bid_close)  # [X2]
            if reference.rounded >= stop.rounded:  # [F3]
                return None
            target = reference.raw - reward_risk * (stop.raw - reference.raw)  # [X1] [X2]
            direction = "short"

        levels = {
            "open_px": bar.open_px, "open_px_prev": previous.open_px,
            "high": bar.high, "high_prev": previous.high,
            "low": bar.low, "low_prev": previous.low,
            "close": bar.close, "close_prev": previous.close,
            "defense_before": defense,
            "swing_candidate_before": swing.candidate,
            "swing_pullback_extreme_before": swing.pullback_extreme,
            "zone_center": zone.center, "zone_lower": zone.lower, "zone_upper": zone.upper,
            "breakout_close": zone.breakout_close,
            "retest_low": confirmation.retest_low, "retest_low_prev": confirmation.retest_low_prev,
            "retest_high": confirmation.retest_high, "retest_high_prev": confirmation.retest_high_prev,
            "entry_reference": reference, "stop": stop,
        }
        snapshot = {
            "atr": zone.atr_value,
            "atr_method": "sma",
            "historical_tests": zone.test_count,
            "min_tests": self.params["min_tests"],
            "swing_opposing_candles_before": swing.opposing_candles,
            "pullback_candles": self.params["pullback_candles"],
            "target": target,
        }
        for name, price in levels.items():
            if price is not None:
                snapshot[name] = price.raw
                snapshot[f"{name}_r"] = price.rounded

        # [E3] [S3] [X2] 固定價位隨市價單送出，後續由引擎依 M1 執行
        # [P1] 使用全額基礎倉位
        return Open(direction, stop=stop.raw, target=target, indicators=snapshot, size_factor=1)

    def on_bar(self, ctx):
        # [D1] [D5] 只讀 EURUSD 已收盤 D1，按收盤時間增量推進
        if ctx.symbol != "EURUSD" or ctx.timeframe != "D1":
            return None
        bars = ctx.bars("D1", self.prior_bars + 1)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy()
        start = 0
        if self.last_close_time is not None:
            start = close_times.searchsorted(self.last_close_time, side="right")
        if start == len(close_times):
            return None

        bid_fields = ("bid_open", "bid_high", "bid_low", "bid_close")
        ask_fields = ("ask_open", "ask_high", "ask_low", "ask_close")
        quotes = {name: bars[name].to_numpy()[start:] for name in bid_fields + ask_fields}
        mid = tuple((quotes[bid] + quotes[ask]) / 2 for bid, ask in zip(bid_fields, ask_fields))
        round_price = ctx.round_price

        for close_time, prices in zip(close_times[start:], zip(*mid)):
            bar = Bar(*(price_pair(round_price, value) for value in prices))
            # [D1] 開收盤取整後相等時無顏色
            candle = int(bar.close.rounded > bar.open_px.rounded) - int(bar.close.rounded < bar.open_px.rounded)
            previous = self.history[-1] if self.history else None
            defense = self.defense
            swing = self.swings.get(self.direction)
            center = self.advance_structure(bar, candle)
            if center is not None:
                self.clear_setup()  # [D9] 新反轉取代舊設定，破位根不參與回踩
                self.zone = self.build_zone(round_price, center, bar.close)
                confirmation = None
            else:
                confirmation = self.advance_retest(bar, previous, candle)

            self.history.append(bar)
            if len(self.history) > self.prior_bars:
                del self.history[0]
            self.last_close_time = close_time

        # [D5] [F2] 歷史根只推進狀態，當前根有持倉時不開倉
        if confirmation is None or self.last_close_time != ctx.now or ctx.position is not None:
            return None
        return self.entry_order(
            round_price, confirmation, bar, previous,
            quotes["bid_close"][-1], quotes["ask_close"][-1], defense, swing,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
