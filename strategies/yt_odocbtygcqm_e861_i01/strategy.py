"""XAUUSD M5 三均線與三兵吞沒回撤。"""
from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import rma


DEFAULTS = {
    "smma_fast": 21,
    "smma_mid": 50,
    "smma_slow": 200,
    "pullback_bars": 3,
    "strike_fraction": 0.5,
    "stop_multiple": 2.0,
    "stop_buffer": 0.1,
    "rsi_period": 14,
    "pivot_span": 2,
    "stall_bars": 2,
    "max_hold_minutes": 60,
    "max_hold_bars": 6,
    "entry_size": 1.0,
}
RANGES = {'smma_fast': (15, 30), 'smma_mid': (40, 70), 'smma_slow': (150, 250), 'strike_fraction': (0.4, 0.65), 'stop_multiple': (1.5, 2.5), 'stop_buffer': (0.1, 0.5), 'rsi_period': (10, 21), 'pivot_span': (1, 3), 'stall_bars': (1, 3), 'max_hold_minutes': (25, 60), 'max_hold_bars': (4, 10), 'entry_size': (0.5, 1.0)}

POINT_PRICE = float("0.01")  # [S2] 每點的美元報價
RSI_SCALE = float("100")  # [D4] 把漲幅占比轉成 RSI


class Bar(NamedTuple):
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: float
    high: float
    low: float
    close: float
    bid_close: float
    ask_close: float
    smma: tuple[float, ...]
    rsi: float


class Quote(NamedTuple):
    raw: float
    rounded: float


class Pivot(NamedTuple):
    bar: Bar
    price: Quote
    boundary: Quote
    confirmed: bool


def quote(value, round_price):
    # [D1] 缺值保留為 NaN，價格比較自然不成立。
    return Quote(value, round_price(value) if math.isfinite(value) else math.nan)


def record_quotes(snapshot, **values):
    for name, value in values.items():
        snapshot[name] = value.raw if math.isfinite(value.raw) else None
        snapshot[f"{name}_r"] = value.rounded if math.isfinite(value.rounded) else None


def utc_text(value):
    return str(np.datetime_as_string(value, unit="ns", timezone="UTC"))


def wilder_step(value, previous, samples, period):
    # [D3] 用指標庫建立 SMA 種子，之後只用新值推進同一條遞迴序列。
    if not math.isfinite(value):
        samples.clear()
        return math.nan
    if math.isfinite(previous):
        alpha = 1 / period
        return alpha * value + (1 - alpha) * previous
    samples.append(value)
    if len(samples) < period:
        return math.nan
    seeded = float(rma(np.asarray(samples, dtype=float), period)[-1])
    samples.clear()
    return seeded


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
                valid_type = isinstance(value, bool)
            elif bounds is not None and all(isinstance(bound, int) for bound in bounds):
                valid_type = isinstance(value, int) and not isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not valid_type:
                raise ValueError(f"{name} 的型別不符，收到 {value!r}")
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue
            lower, upper = bounds
            if not lower <= value <= upper:
                raise ValueError(f"{name} 須在 {lower} 至 {upper} 之間，收到 {value!r}")
            self.params[name] = value
        # [D2]
        self.smma_periods = tuple(self.params[name] for name in ("smma_fast", "smma_mid", "smma_slow"))
        self.pivot_width = 2 * self.params["pivot_span"] + 1
        self.shape_width = self.params["pullback_bars"] + 1
        self.recent_width = max(self.pivot_width, self.shape_width)
        self.history_width = max(self.params["smma_slow"] + 1, self.params["rsi_period"] + 1, self.recent_width)
        self.smma = tuple(math.nan for period in self.smma_periods)
        self.smma_samples = tuple([] for period in self.smma_periods)
        self.last_mid_close = math.nan
        self.rsi_gain = math.nan
        self.rsi_loss = math.nan
        self.gain_samples = []
        self.loss_samples = []
        self.last_close_time = None
        self.recent_bars = []
        self.last_pivots = {"long": None, "short": None}
        self.entry_time = None
        self.held_bars = 0
        self.stall_bar = None
        self.stall_extreme = None
        self.stall_count = 0

    def advance_indicators(self, closing):
        # [D3]
        self.smma = tuple(
            wilder_step(closing, previous, samples, period)
            for previous, samples, period in zip(self.smma, self.smma_samples, self.smma_periods)
        )
        # [D4] 缺值後需重新取得連續收盤變化。
        change = closing - self.last_mid_close
        self.last_mid_close = closing
        gain, loss = (max(change, 0), max(-change, 0)) if math.isfinite(change) else (math.nan, math.nan)
        period = self.params["rsi_period"]
        self.rsi_gain = wilder_step(gain, self.rsi_gain, self.gain_samples, period)
        self.rsi_loss = wilder_step(loss, self.rsi_loss, self.loss_samples, period)
        total = self.rsi_gain + self.rsi_loss
        return RSI_SCALE * (0.5 if total == 0 else self.rsi_gain / total)

    def scan_pivots(self, round_price):
        # [X3] 只確認剛取得完整右側窗口的擺點。
        if len(self.recent_bars) < self.pivot_width:
            return {}
        span = self.params["pivot_span"]
        window = self.recent_bars[-self.pivot_width:]
        center = window[span]
        neighbors = window[:span] + window[span + 1:]
        checks = {}
        for direction, center_px, surrounding, extreme, sign in (
            ("long", center.high, (bar.high for bar in neighbors), max, 1),
            ("short", center.low, (bar.low for bar in neighbors), min, -1),
        ):
            prices = tuple(surrounding)
            limit = extreme(prices) if all(map(math.isfinite, prices)) else math.nan
            pivot_px, boundary = quote(center_px, round_price), quote(limit, round_price)
            confirmed = sign * pivot_px.rounded > sign * boundary.rounded
            pivot = Pivot(center, pivot_px, boundary, confirmed)
            checks[direction] = pivot, self.last_pivots[direction]
            if confirmed:
                self.last_pivots[direction] = pivot
        return checks

    def on_bar(self, ctx):
        # [D1] 首次由窗口最早可用根開始，續次只處理未見過的已收盤根。
        bars = ctx.bars("M5", self.history_width)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.last_close_time is None else close_times.searchsorted(self.last_close_time, side="right")
        if start == len(close_times):
            return None
        open_times = bars["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
        fields = ("open", "high", "low", "close")
        bid = {field: bars[f"bid_{field}"].to_numpy()[start:] for field in fields}
        ask = {field: bars[f"ask_{field}"].to_numpy()[start:] for field in fields}
        mid = tuple((bid[field] + ask[field]) / 2 for field in fields)
        round_price = ctx.round_price

        for opened_at, closed_at, opening, high, low, closing, bid_close, ask_close in zip(
            open_times, close_times[start:], *mid, bid["close"], ask["close"]
        ):
            rsi = self.advance_indicators(float(closing))
            bar = Bar(opened_at, closed_at, float(opening), float(high), float(low), float(closing),
                      float(bid_close), float(ask_close), self.smma, rsi)
            self.recent_bars.append(bar)
            if len(self.recent_bars) > self.recent_width:
                del self.recent_bars[0]
            pivots = self.scan_pivots(round_price)
        self.last_close_time = bar.close_time

        position = ctx.position
        if position is not None:
            return self.exit_signal(round_price, position, bar, pivots)
        # [X5] [X8] 每筆持倉獨立計數。
        if self.entry_time is not None:
            self.reset_holding(None)
        # [E4] 空倉時才檢查開倉組合。
        return self.entry_signal(round_price)

    def entry_signal(self, round_price):
        if len(self.recent_bars) < self.shape_width:
            return None
        current, previous = self.recent_bars[-1], self.recent_bars[-2]
        fast, middle, slow = (quote(value, round_price) for value in current.smma)
        # [F2] [F3] 嚴格排列排除接觸。
        if fast.rounded > middle.rounded > slow.rounded:
            direction, sign = "long", 1
        elif fast.rounded < middle.rounded < slow.rounded:
            direction, sign = "short", -1
        else:
            return None
        close_px = quote(current.close, round_price)
        # [F1]
        if not (sign * close_px.rounded > sign * slow.rounded):
            return None
        fast_prev, middle_prev, slow_prev = (quote(value, round_price) for value in previous.smma)
        # [F3] 前一根同向排列，三條線都向交易方向移動。
        if not (
            sign * fast_prev.rounded > sign * middle_prev.rounded > sign * slow_prev.rounded
            and sign * fast.rounded > sign * fast_prev.rounded
            and sign * middle.rounded > sign * middle_prev.rounded
            and sign * slow.rounded > sign * slow_prev.rounded
        ):
            return None
        fast_gap = quote(abs(fast.raw - middle.raw), round_price)
        slow_gap = quote(abs(middle.raw - slow.raw), round_price)
        fast_gap_prev = quote(abs(fast_prev.raw - middle_prev.raw), round_price)
        slow_gap_prev = quote(abs(middle_prev.raw - slow_prev.raw), round_price)
        if not (fast_gap.rounded > fast_gap_prev.rounded and slow_gap.rounded > slow_gap_prev.rounded):  # [F3]
            return None

        signal_open = quote(current.open_px, round_price)
        pullback = self.recent_bars[-self.shape_width:-1]
        pullback_prices = [(quote(bar.open_px, round_price), quote(bar.close, round_price)) for bar in pullback]
        # [E1] [E2] [E3] 信號根順勢，前面的每一根都嚴格逆勢。
        if not (
            sign * close_px.rounded > sign * signal_open.rounded
            and all(sign * opening.rounded > sign * closing.rounded for opening, closing in pullback_prices)
        ):
            return None
        if not all(math.isfinite(bar.low) and math.isfinite(bar.high) for bar in pullback):  # [D1]
            return None
        # [E3] 以原值求區間交集，取整後比較波幅及覆蓋門檻。
        range_low, range_high = min(bar.low for bar in pullback), max(bar.high for bar in pullback)
        body_low, body_high = sorted((current.open_px, current.close))
        pullback_range = quote(range_high - range_low, round_price)
        coverage = quote(max(0, min(range_high, body_high) - max(range_low, body_low)), round_price)
        threshold = quote(pullback_range.raw * self.params["strike_fraction"], round_price)
        if not (pullback_range.rounded > 0 and coverage.rounded >= threshold.rounded):
            return None

        # [S1] [S2] 止損價用原值，只有分支門檻需要取整。
        signal_range = quote(current.high - current.low, round_price)
        slow_distance = quote(abs(current.close - slow.raw), round_price)
        if not math.isfinite(signal_range.raw):
            return None
        stop_reference = current.ask_close if direction == "long" else current.bid_close
        if slow_distance.rounded <= signal_range.rounded:
            stop = slow.raw - sign * self.params["stop_buffer"] * POINT_PRICE
        else:
            stop = stop_reference - sign * signal_range.raw * self.params["stop_multiple"]

        snapshot = {"smma_method": "wilder", "smma_seed": "sma", "stop_reference": stop_reference, "stop": stop}
        record_quotes(
            snapshot, fast=fast, mid=middle, slow=slow, fast_prev=fast_prev, mid_prev=middle_prev, slow_prev=slow_prev,
            fast_gap=fast_gap, slow_gap=slow_gap, fast_gap_prev=fast_gap_prev, slow_gap_prev=slow_gap_prev,
            open_px=signal_open, close=close_px, pullback_range=pullback_range, coverage=coverage,
            strike_threshold=threshold, signal_range=signal_range, slow_distance=slow_distance,
            pullback_low=quote(range_low, round_price), pullback_high=quote(range_high, round_price),
            high=quote(current.high, round_price), low=quote(current.low, round_price),
        )
        prior_candles = zip(reversed(pullback), reversed(pullback_prices))
        for distance, (bar, (opening, closing)) in enumerate(prior_candles, start=1):
            suffix = "prev" if distance == 1 else f"prev_{distance}"
            record_quotes(snapshot, **{
                f"open_px_{suffix}": opening, f"close_{suffix}": closing,
                f"high_{suffix}": quote(bar.high, round_price), f"low_{suffix}": quote(bar.low, round_price),
            })
        # [E4] [X6] [P1]
        return Open(direction, stop=stop, target=None, indicators=snapshot, size_factor=self.params["entry_size"])

    def reset_holding(self, entry_time):
        self.entry_time = entry_time
        self.held_bars = 0
        self.stall_bar = None
        self.stall_extreme = None
        self.stall_count = 0

    def advance_stall(self, round_price, bar, previous, sign, snapshot):
        # [X5]
        fast = quote(bar.smma[0], round_price)
        high, low, closing = (quote(value, round_price) for value in (bar.high, bar.low, bar.close))
        record_quotes(snapshot, fast=fast, high=high, low=low, close=closing)
        if previous is not None:
            record_quotes(
                snapshot, fast_prev=quote(previous.smma[0], round_price), high_prev=quote(previous.high, round_price),
                low_prev=quote(previous.low, round_price), close_prev=quote(previous.close, round_price),
            )

        if bar.open_time < self.entry_time:
            return False
        extreme = high if sign == 1 else low
        snapshot["stall_count_prev"] = self.stall_count
        if self.stall_bar is not None:
            snapshot["stall_candidate_time"] = utc_text(self.stall_bar.open_time)
            record_quotes(
                snapshot, stall_candidate_extreme=self.stall_extreme, stall_extreme=extreme,
                stall_extreme_prev=quote(
                    (previous.high if sign == 1 else previous.low) if previous is not None else math.nan,
                    round_price,
                ),
            )
            if sign * extreme.rounded <= sign * self.stall_extreme.rounded:
                self.stall_count += 1
                snapshot["stall_count"] = self.stall_count
                return self.stall_count >= self.params["stall_bars"]
            # 缺失順勢極值或嚴格越過候選價，兩者都會中斷等待。
            self.stall_bar = None
            self.stall_extreme = None
            self.stall_count = 0
        if low.rounded <= fast.rounded <= high.rounded and sign * closing.rounded > sign * fast.rounded:
            self.stall_bar = bar
            self.stall_extreme = extreme
        snapshot["stall_count"] = self.stall_count
        return False

    def exit_signal(self, round_price, position, bar, pivots):
        # [X7] [X8] 使用實際成交時刻，只有完整持倉根計入根數。
        entry_time = position.entry_time.to_datetime64()
        if self.entry_time != entry_time:
            self.reset_holding(entry_time)
        previous = self.recent_bars[-2] if len(self.recent_bars) >= 2 else None
        held_bars_prev = self.held_bars
        if bar.open_time >= entry_time:
            self.held_bars += 1
        minute = np.timedelta64(1, "m")
        elapsed = float((bar.close_time - entry_time) / minute)
        expired = elapsed >= self.params["max_hold_minutes"] or self.held_bars >= self.params["max_hold_bars"]

        direction = position.direction
        sign = 1 if direction == "long" else -1
        snapshot = {
            "smma_method": "wilder", "smma_seed": "sma", "rsi_method": "wilder", "rsi_seed": "sma",
            "entry_time": utc_text(entry_time), "bar_open_time": utc_text(bar.open_time),
            "bar_close_time": utc_text(bar.close_time), "elapsed_minutes": elapsed, "held_bars": self.held_bars,
            "held_bars_prev": held_bars_prev, "max_hold_minutes": self.params["max_hold_minutes"],
            "max_hold_bars": self.params["max_hold_bars"], "stall_bars": self.params["stall_bars"],
        }
        record_quotes(snapshot, rsi=quote(bar.rsi, round_price))
        if previous is not None:
            record_quotes(snapshot, rsi_prev=quote(previous.rsi, round_price))
            snapshot["bar_open_time_prev"] = utc_text(previous.open_time)
            snapshot["bar_close_time_prev"] = utc_text(previous.close_time)
            if previous.close_time >= entry_time:
                snapshot["elapsed_minutes_prev"] = float((previous.close_time - entry_time) / minute)

        # [X1] [X2] [X3] 只用當前確認的擺點和上一個同類已確認擺點。
        divergence = False
        if direction in pivots:
            pivot, prior = pivots[direction]
            pivot_rsi = quote(pivot.bar.rsi, round_price)
            snapshot["pivot_time"] = utc_text(pivot.bar.open_time)
            record_quotes(snapshot, pivot_price=pivot.price, pivot_boundary=pivot.boundary, pivot_rsi=pivot_rsi)
            if pivot.confirmed and pivot.bar.open_time >= entry_time and prior is not None:
                prior_rsi = quote(prior.bar.rsi, round_price)
                snapshot["prior_pivot_time"] = utc_text(prior.bar.open_time)
                record_quotes(snapshot, pivot_price_prev=prior.price, pivot_rsi_prev=prior_rsi)
                divergence = (
                    sign * pivot.price.rounded > sign * prior.price.rounded
                    and sign * pivot_rsi.rounded < sign * prior_rsi.rounded
                )

        stalled = self.advance_stall(round_price, bar, previous, sign, snapshot)  # [X4]
        # [X9] 合併同一次判定命中的全平條件。
        reasons = []
        if divergence:
            reasons.append("RSI 頂部背離" if direction == "long" else "RSI 底部背離")
        if stalled:
            reasons.append("短線受阻後停滯")
        if expired:
            reasons.append("持有上限")
        if reasons:
            return Close("、".join(reasons), indicators=snapshot, fraction=1)
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
