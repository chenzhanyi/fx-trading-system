"""日線 EMA 價值帶、歐元 COT 與 H1 結構突破。"""
from __future__ import annotations

from typing import Any, NamedTuple

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder
from fx.indicators import ema


DEFAULTS = {
    "fast": 10,
    "slow": 20,
    "pivot_span": 2,
    "entry_buffer": 3,
    "stop_buffer": 3,
    "reward_multiple": 3,
    "base_fraction": 1,
}

RANGES = {
    "fast": (10, 10),
    "slow": (20, 20),
    "pivot_span": (2, 2),
    "entry_buffer": (3, 3),
    "stop_buffer": (3, 3),
    "reward_multiple": (3, 3),
    "base_fraction": (1, 1),
}

PRICE_PER_POINT = 0.0001


class Price(NamedTuple):
    raw: float
    rounded: float


class HourBar(NamedTuple):
    opened_at: np.datetime64
    closed_at: np.datetime64
    high: Price
    low: Price
    bid_close: Price
    ask_close: Price


class Pivot(NamedTuple):
    occurred_at: np.datetime64
    confirmed_at: np.datetime64
    level: Price
    window: tuple[Price, ...]


class Observation(NamedTuple):
    hour: HourBar
    day_closed_at: np.datetime64 | None
    fast: Price | None
    slow: Price | None
    fast_prev_d1: Price | None
    slow_prev_d1: Price | None
    cot_report: Any
    cot_prev_report: Any
    touching: bool

    def price_evidence(self):
        values = {
            "fast": self.fast,
            "slow": self.slow,
            "mid_high": self.hour.high,
            "mid_low": self.hour.low,
            "bid_close": self.hour.bid_close,
            "ask_close": self.hour.ask_close,
        }
        if self.fast is not None and self.slow is not None:
            # 快照記錄兩條原始邊界及對應的取整值，連兩線取整後相等時也保留原值。
            lines = (self.fast, self.slow)
            values["band_low"] = min(lines, key=lambda line: line.raw)
            values["band_high"] = max(lines, key=lambda line: line.raw)
        return values


def priced(value, round_price):
    raw = float(value)
    return Price(raw, round_price(raw))


def record_price(snapshot, name, value):
    snapshot[name] = value.raw if value is not None else None
    snapshot[f"{name}_r"] = value.rounded if value is not None else None


def utc_string(moment):
    return str(np.datetime_as_string(moment, timezone="UTC")) if moment is not None else None


def record_observations(snapshot, prefix, current, previous):
    previous_prices = previous.price_evidence() if previous is not None else {}
    for name, value in current.price_evidence().items():
        record_price(snapshot, f"{prefix}{name}", value)
        record_price(snapshot, f"{prefix}{name}_prev", previous_prices.get(name))
    record_price(snapshot, f"{prefix}fast_prev_d1", current.fast_prev_d1)
    record_price(snapshot, f"{prefix}slow_prev_d1", current.slow_prev_d1)
    snapshot[f"{prefix}hour_open_time"] = utc_string(current.hour.opened_at)
    snapshot[f"{prefix}hour_close_time"] = utc_string(current.hour.closed_at)
    snapshot[f"{prefix}hour_open_time_prev"] = utc_string(previous.hour.opened_at) if previous is not None else None
    snapshot[f"{prefix}d1_close_time"] = utc_string(current.day_closed_at)
    snapshot[f"{prefix}touching"] = current.touching
    snapshot[f"{prefix}touching_prev"] = previous.touching if previous is not None else False

    latest = current.cot_report
    prior_report = current.cot_prev_report
    prior_hour_report = previous.cot_report if previous is not None else None
    snapshot[f"{prefix}cot_report_date"] = latest.report_date if latest is not None else None
    snapshot[f"{prefix}cot_net"] = latest.net if latest is not None else None
    snapshot[f"{prefix}cot_change_net"] = latest.change_net if latest is not None else None
    snapshot[f"{prefix}cot_change_net_prev"] = (
        prior_hour_report.change_net if prior_hour_report is not None else None
    )
    snapshot[f"{prefix}cot_prev_report_date"] = prior_report.report_date if prior_report is not None else None
    snapshot[f"{prefix}cot_prev_report_net"] = prior_report.net if prior_report is not None else None


def record_pivot(snapshot, name, pivot, center):
    record_price(snapshot, name, pivot.level)
    record_price(snapshot, f"{name}_prev", pivot.window[center - 1])
    snapshot[f"{name}_open_time"] = utc_string(pivot.occurred_at)
    snapshot[f"{name}_confirmed_at"] = utc_string(pivot.confirmed_at)
    for index, value in enumerate(pivot.window):
        if index != center:
            record_price(snapshot, f"{name}_neighbor_{index - center}", value)


class Strategy:
    COT_REQUIREMENTS = [
        {
            "category": "noncommercial",
            "contract_code": "099741",
            "fields": ["net", "change_net"],
            "id": "eur_legacy_futures_only_noncommercial",
            "minimum_history_reports": 2,
            "report_type": "legacy",
            "series": "futures_only",
        }
    ]

    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not lower <= value <= upper:
                raise ValueError(f"{name} 的固定值為 {lower}，收到 {value!r}")

        self.fast_period = int(values["fast"])
        self.slow_period = int(values["slow"])
        self.fast_alpha = 2 / (self.fast_period + 1)
        self.slow_alpha = 2 / (self.slow_period + 1)
        self.pivot_span = int(values["pivot_span"])
        self.pivot_window = 2 * self.pivot_span + 1
        self.entry_offset = values["entry_buffer"] * PRICE_PER_POINT
        self.stop_offset = values["stop_buffer"] * PRICE_PER_POINT
        self.reward_multiple = values["reward_multiple"]
        self.base_fraction = values["base_fraction"]

        self.last_day_close = None
        self.fast = None
        self.slow = None
        self.fast_prev_d1 = None
        self.slow_prev_d1 = None
        self.last_hour_close = None
        self.hours = []
        self.latest_high = None
        self.latest_low = None
        self.long_pair = None
        self.short_pair = None
        self.last_observation = None
        self.event = None
        self.event_previous = None
        self.event_direction = None
        self.evaluated_pair = None
        self.sent_order = False

    def update_daily(self, ctx):
        # [D1] 時鐘閘口只交出已收盤 K 線，時間戳轉為 UTC 的 NumPy 表示。
        bars = ctx.bars("D1", self.slow_period)
        if len(bars) < self.slow_period:
            return
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if times[-1] == self.last_day_close:
            return

        # [D2] 首次只在指定窗口內以 SMA 種子計算，之後逐根遞推。
        start = 0 if self.last_day_close is None else times.searchsorted(self.last_day_close, side="right")
        bid = bars["bid_close"].to_numpy()[start:]
        ask = bars["ask_close"].to_numpy()[start:]
        closes = (bid + ask) / 2
        if self.last_day_close is None:
            self.fast = priced(ema(closes, self.fast_period)[-1], ctx.round_price)
            self.slow = priced(ema(closes, self.slow_period)[-1], ctx.round_price)
        else:
            for close_px in closes:
                self.fast_prev_d1, self.slow_prev_d1 = self.fast, self.slow
                fast = self.fast_alpha * close_px + (1 - self.fast_alpha) * self.fast.raw
                slow = self.slow_alpha * close_px + (1 - self.slow_alpha) * self.slow.raw
                self.fast = priced(fast, ctx.round_price)
                self.slow = priced(slow, ctx.round_price)
        self.last_day_close = times[-1]

    def scan_hours(self, ctx):
        # [D1] [D3] 只讀 H1 分型窗口，逐根納入新收盤的 K 線。
        bars = ctx.bars("H1", self.pivot_window)
        if bars.empty:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.last_hour_close is None else times.searchsorted(self.last_hour_close, side="right")
        if start == len(times):
            return None
        opened = bars["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
        highs = (bars["bid_high"].to_numpy()[start:] + bars["ask_high"].to_numpy()[start:]) / 2
        lows = (bars["bid_low"].to_numpy()[start:] + bars["ask_low"].to_numpy()[start:]) / 2
        bids = bars["bid_close"].to_numpy()[start:]
        asks = bars["ask_close"].to_numpy()[start:]
        rounding = ctx.round_price
        for opened_at, closed_at, high, low, bid, ask in zip(opened, times[start:], highs, lows, bids, asks):
            hour = HourBar(opened_at, closed_at, priced(high, rounding), priced(low, rounding),
                           priced(bid, rounding), priced(ask, rounding))
            self.hours.append(hour)
            if len(self.hours) > self.pivot_window:
                self.hours.pop(0)
            if len(self.hours) == self.pivot_window:
                self.confirm_pivots()
        self.last_hour_close = times[-1]
        return self.hours[-1]

    def confirm_pivots(self):
        # [D3] 先取前一個對向擺點，同一中心的高低可各自確認。
        index = self.pivot_span
        center = self.hours[index]
        sides = self.hours[:index] + self.hours[index + 1:]
        confirmed_at = self.hours[-1].closed_at
        prior_high, prior_low = self.latest_high, self.latest_low
        if all(center.high.rounded > side.high.rounded for side in sides):
            self.latest_high = Pivot(center.opened_at, confirmed_at, center.high,
                                     tuple(hour.high for hour in self.hours))
            self.short_pair = None
            if prior_low is not None and prior_low.occurred_at < center.opened_at:
                self.short_pair = (prior_low, self.latest_high)
        if all(center.low.rounded < side.low.rounded for side in sides):
            self.latest_low = Pivot(center.opened_at, confirmed_at, center.low,
                                    tuple(hour.low for hour in self.hours))
            self.long_pair = None
            if prior_high is not None and prior_high.occurred_at < center.opened_at:
                self.long_pair = (prior_high, self.latest_low)

    def finish_event(self):
        # [E6] 結束事件並清除掛單送出記錄。
        self.event = None
        self.event_previous = None
        self.event_direction = None
        self.evaluated_pair = None
        self.sent_order = False

    def on_bar(self, ctx):
        # [D5] 每次判定讀取核准的連續歷史，資格與可用時間由引擎處理。
        requirement = self.COT_REQUIREMENTS[0]
        minimum = requirement["minimum_history_reports"]
        reports = ctx.cot.history(requirement["id"], lookback_reports=minimum)
        report, prior_report = None, None
        if reports is not None and len(reports) >= minimum:
            report, prior_report = reports[-1], reports[-2]
        change_net = report.change_net if report is not None else None

        self.update_daily(ctx)
        hour = self.scan_hours(ctx)
        if hour is None:
            return None

        # [D4] 使用這根 H1 收盤時可見的兩線，持倉期間也更新觸帶狀態。
        touching = False
        direction = None
        if self.fast is not None and self.slow is not None:
            fast, slow = self.fast.rounded, self.slow.rounded
            touching = hour.high.rounded >= min(fast, slow) and hour.low.rounded <= max(fast, slow)
            # [F1] [F2] 各方向都要求取整後的 EMA 與 COT 變化同向。
            if change_net is not None:
                if fast > slow and change_net > 0:
                    direction = "long"
                elif fast < slow and change_net < 0:
                    direction = "short"

        previous = self.last_observation
        current = Observation(hour, self.last_day_close, self.fast, self.slow,
                              self.fast_prev_d1, self.slow_prev_d1, report, prior_report, touching)
        self.last_observation = current
        new_touch = touching and (previous is None or not previous.touching)  # [D4]

        order = ctx.order
        if ctx.position is not None:
            self.finish_event()  # [E6]
            return None  # [S2] [X3] 固定止損、止盈由引擎執行。

        if self.sent_order and order is None:  # [E6] 成交、拒單或兩次判定間已開平倉。
            self.finish_event()
            return None
        if self.event is not None and direction != self.event_direction:  # [E6]
            self.finish_event()
            return CancelOrder("EMA 與 COT 方向失效") if order is not None else None

        if self.event is None:
            # [E1] [E2] 只登記空倉、無掛單且方向相符的新觸帶。
            if not new_touch or order is not None or direction is None:
                return None
            self.event = current
            self.event_previous = previous
            self.event_direction = direction

        pair = self.long_pair if self.event_direction == "long" else self.short_pair
        if pair is None or pair[-1].occurred_at < self.event.hour.opened_at:  # [E2]
            return None
        breakout, retracement = pair
        pair_times = (breakout.occurred_at, retracement.occurred_at)
        if pair_times == self.evaluated_pair:  # [E6]
            return None
        self.evaluated_pair = pair_times
        return self.plan_order(ctx, current, previous, order, breakout, retracement)

    def plan_order(self, ctx, current, previous, order, breakout, retracement):
        direction = self.event_direction
        rounding = ctx.round_price
        if direction == "long":
            sign = 1
            quote = current.hour.ask_close
            prior_quote = previous.hour.ask_close if previous is not None else None
            entry = priced(breakout.level.raw + self.entry_offset, rounding)  # [E3] [E5]
            stop = priced(retracement.level.raw - self.stop_offset, rounding)  # [S1] [S2]
            valid_prices = entry.rounded > quote.rounded and stop.rounded < entry.rounded  # [E5]
        else:
            sign = -1
            quote = current.hour.bid_close
            prior_quote = previous.hour.bid_close if previous is not None else None
            entry = priced(breakout.level.raw - self.entry_offset, rounding)  # [E4] [E5]
            stop = priced(retracement.level.raw + self.stop_offset, rounding)  # [S1] [S2]
            valid_prices = entry.rounded < quote.rounded and stop.rounded > entry.rounded  # [E5]

        risk = priced(sign * (entry.raw - stop.raw), rounding)  # [X2]
        if not valid_prices or risk.rounded <= 0:  # [E5] [X2]
            self.finish_event()
            return CancelOrder("更新配對的掛單價或風險條件失效") if order is not None else None
        target = entry.raw + sign * self.reward_multiple * risk.raw  # [X1] [X2]

        # [E6] 以原值判定是否替換，無到期設定，一次只交一張突破單。
        if order is not None and (entry.raw, stop.raw, target) == (order.price, order.stop, order.target):
            return None

        snapshot = {
            "ema_seed": "sma_in_initial_slow_window",
            "ema_update": "new_d1_close_only",
            "cot_change_net_threshold": 0,
            "risk_floor": 0,
            "risk_floor_r": 0,
        }
        record_observations(snapshot, "", current, previous)
        record_observations(snapshot, "event_", self.event, self.event_previous)
        record_pivot(snapshot, "breakout_pivot", breakout, self.pivot_span)
        record_pivot(snapshot, "retracement_pivot", retracement, self.pivot_span)
        record_price(snapshot, "quote", quote)
        record_price(snapshot, "quote_prev", prior_quote)
        for name, value, prior in (
            ("entry", entry, order.price if order is not None else None),
            ("stop", stop, order.stop if order is not None else None),
            ("target", priced(target, rounding), order.target if order is not None else None),
            ("risk", risk, sign * (order.price - order.stop) if order is not None else None),
        ):
            record_price(snapshot, name, value)
            record_price(snapshot, f"{name}_prev", priced(prior, rounding) if prior is not None else None)

        self.sent_order = True  # [E6]
        # [P1] [P2] 引擎決定基礎倉位，指令只帶相對比例。
        return PlaceOrder(kind="stop", direction=direction, price=entry.raw, stop=stop.raw,
                          target=target, size_factor=self.base_fraction, indicators=snapshot)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
