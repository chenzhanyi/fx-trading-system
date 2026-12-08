"""日線 EMA 價值帶與 COT 同向過濾的 H1 突破波段策略。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, Context, Instruction, OrderView, PlaceOrder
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
RANGES = {}
PRICE_PER_POINT = 0.0001  # [E5] [S2] EURUSD 每點價格


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def measure(ctx: Context, value: float) -> Price:
    raw = float(value)
    return Price(raw, ctx.round_price(raw))  # [D1]


def record_price(snapshot: dict, key: str, value: Price | None) -> None:
    snapshot[key] = value.raw if value is not None else None
    snapshot[f"{key}_r"] = value.rounded if value is not None else None


@dataclass(frozen=True)
class HourBar:
    open_time: np.datetime64
    close_time: np.datetime64
    high: Price
    low: Price
    bid_close: float
    ask_close: float


@dataclass(frozen=True)
class Pivot:
    open_time: np.datetime64
    confirmed_at: np.datetime64
    price: Price
    side_prices: tuple[Price, ...]


@dataclass(frozen=True)
class Decision:
    bar: HourBar
    fast: Price
    slow: Price
    touched: bool
    change_net: int | None
    report_date: str | None


@dataclass
class Event:
    direction: int
    start: Decision
    before_start: Decision | None
    pair_time: np.datetime64 | None = None


def record_band(snapshot: dict, prefix: str, decision: Decision, previous: Decision | None) -> None:
    for current, suffix in ((decision, ""), (previous, "_prev")):
        if current is None:
            continue
        fast, slow = current.fast, current.slow
        lower = Price(min(fast.raw, slow.raw), min(fast.rounded, slow.rounded))
        upper = Price(max(fast.raw, slow.raw), max(fast.rounded, slow.rounded))
        for key, value in (("fast", fast), ("slow", slow), ("low", current.bar.low), ("high", current.bar.high),
                           ("band_lower", lower), ("band_upper", upper)):
            record_price(snapshot, f"{prefix}{key}{suffix}", value)
        snapshot[f"{prefix}touch{suffix}"] = current.touched
        snapshot[f"{prefix}cot_change_net{suffix}"] = current.change_net
        snapshot[f"{prefix}cot_report_date{suffix}"] = current.report_date


def record_pivot(snapshot: dict, prefix: str, pivot: Pivot, span: int) -> None:
    snapshot[f"{prefix}_open_time"] = np.datetime_as_string(pivot.open_time, timezone="UTC")
    snapshot[f"{prefix}_confirmed_at"] = np.datetime_as_string(pivot.confirmed_at, timezone="UTC")
    record_price(snapshot, prefix, pivot.price)
    for index, value in enumerate(pivot.side_prices):
        offset = index - span if index < span else index - span + 1
        suffix = "prev" if offset == -1 else f"side_{offset:+d}"
        record_price(snapshot, f"{prefix}_{suffix}", value)


class Strategy:
    COT_REQUIREMENTS = [  # [D5] [F2]
        {
            "category": "noncommercial",
            "contract_code": "099741",
            "fields": ["net", "change_net"],
            "id": "eur_legacy_futures_only_noncommercial",
            "minimum_history_reports": 2,
            "report_type": "legacy",
            "series": "futures_only",
        },
    ]

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}，收到 {value!r}")

        self.params = DEFAULTS.copy()
        self.fast_alpha = 2 / (self.params["fast"] + 1)
        self.slow_alpha = 2 / (self.params["slow"] + 1)
        self.hour_window_size = 2 * self.params["pivot_span"] + 1
        self.daily_time = None
        self.fast = None
        self.slow = None
        self.fast_prev = None
        self.slow_prev = None
        self.hour_bars = []
        self.latest_high = None
        self.latest_low = None
        self.long_pair = None
        self.short_pair = None
        self.decision = None
        self.event = None

    def update_daily(self, ctx: Context) -> None:
        # [D1] ctx.bars 限定已收盤 K 線，轉為 UTC 的 NumPy 時間戳。
        slow_period = self.params["slow"]
        bars = ctx.bars("D1", slow_period)
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if len(times) < slow_period:
            return
        if self.daily_time is not None and times[-1] <= self.daily_time:
            return

        bid = bars["bid_close"].to_numpy()
        ask = bars["ask_close"].to_numpy()
        if self.daily_time is None:  # [D2] 在第一個完整慢線窗口內以 SMA 起算。
            closes = (bid + ask) * 0.5
            fast_line = ema(closes, self.params["fast"])
            slow_line = ema(closes, slow_period)
            self.fast = measure(ctx, fast_line[-1])
            self.fast_prev = measure(ctx, fast_line[-2])
            self.slow = measure(ctx, slow_line[-1])
        else:  # [D2] 只用新收盤的日線遞推，保留未取整的 EMA。
            first = times.searchsorted(self.daily_time, side="right")
            for close_px in (bid[first:] + ask[first:]) * 0.5:
                self.fast_prev, self.slow_prev = self.fast, self.slow
                self.fast = measure(ctx, self.fast_alpha * close_px + (1 - self.fast_alpha) * self.fast.raw)
                self.slow = measure(ctx, self.slow_alpha * close_px + (1 - self.slow_alpha) * self.slow.raw)
        self.daily_time = times[-1]

    def update_hour_bars(self, ctx: Context) -> bool:
        # [D1] [D3] 首次只看規定的窗口，之後只加入新收盤的 H1。
        bars = ctx.bars("H1", self.hour_window_size)
        closes = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first = closes.searchsorted(self.hour_bars[-1].close_time, side="right") if self.hour_bars else 0
        if first == len(closes):
            return False
        opens = bars["open_time"].to_numpy(dtype="datetime64[ns]")[first:]
        bid_close = bars["bid_close"].to_numpy()[first:]
        ask_close = bars["ask_close"].to_numpy()[first:]
        highs = (bars["bid_high"].to_numpy()[first:] + bars["ask_high"].to_numpy()[first:]) * 0.5
        lows = (bars["bid_low"].to_numpy()[first:] + bars["ask_low"].to_numpy()[first:]) * 0.5
        for started, closed, high, low, bid, ask in zip(opens, closes[first:], highs, lows, bid_close, ask_close):
            if len(self.hour_bars) == self.hour_window_size:
                self.hour_bars.pop(0)
            self.hour_bars.append(
                HourBar(started, closed, measure(ctx, high), measure(ctx, low), float(bid), float(ask))
            )
            if len(self.hour_bars) == self.hour_window_size:
                self.confirm_pivots()
        return True

    def confirm_pivots(self) -> None:
        # [D3] 先保留較早的高低點，同一中心的高低點因此不會互配。
        span = self.params["pivot_span"]
        center = self.hour_bars[span]
        sides = self.hour_bars[:span] + self.hour_bars[span + 1:]
        confirmed_at = self.hour_bars[-1].close_time
        prior_high, prior_low = self.latest_high, self.latest_low
        if all(center.high.rounded > bar.high.rounded for bar in sides):
            pivot = Pivot(center.open_time, confirmed_at, center.high, tuple(bar.high for bar in sides))
            self.latest_high = pivot
            self.short_pair = (
                (pivot, prior_low) if prior_low is not None and prior_low.open_time < pivot.open_time else None
            )
        if all(center.low.rounded < bar.low.rounded for bar in sides):
            pivot = Pivot(center.open_time, confirmed_at, center.low, tuple(bar.low for bar in sides))
            self.latest_low = pivot
            self.long_pair = (
                (pivot, prior_high) if prior_high is not None and prior_high.open_time < pivot.open_time else None
            )

    def end_event(self, order: OrderView | None, reason: str) -> CancelOrder | None:
        self.event = None  # [E6] 本次判定結束，等下一次觸帶事件。
        return CancelOrder(reason) if order is not None else None

    def on_bar(self, ctx: Context) -> Instruction | None:
        # [D5] [F2] 引擎核對契約所需的歷史份數，方向只使用最新報告的差值。
        requirement = self.COT_REQUIREMENTS[0]
        reports = ctx.cot.history(requirement["id"], lookback_reports=requirement["minimum_history_reports"])
        report = reports[-1] if reports else None
        change_net = report.change_net if report is not None else None

        self.update_daily(ctx)
        if not self.update_hour_bars(ctx) or self.fast is None:
            return None

        bar = self.hour_bars[-1]
        fast, slow = self.fast.rounded, self.slow.rounded
        # [D4] 持倉期間也記錄觸帶，只有未觸帶轉為觸帶才開始事件。
        touched = bar.high.rounded >= min(fast, slow) and bar.low.rounded <= max(fast, slow)
        prior_decision = self.decision
        decision = Decision(bar, self.fast, self.slow, touched, change_net,
                            report.report_date if report is not None else None)
        self.decision = decision
        new_touch = touched and (prior_decision is None or not prior_decision.touched)

        # [F1] [F2] EMA 與 COT 必須同向，相等、零或缺值皆不支持方向。
        direction = 0
        if change_net is not None:
            if fast > slow and change_net > 0:
                direction = 1
            elif fast < slow and change_net < 0:
                direction = -1

        order = ctx.order
        event = self.event
        if ctx.position is not None:  # [E6] [S2] [X3] 成交用完事件，固定止損止盈由引擎執行。
            self.event = None
            return None
        if event is not None:
            if event.pair_time is not None and order is None:  # [E6] 已拒單或在兩次判定間成交並出場。
                self.event = None
                return None
            if direction != event.direction:
                return self.end_event(order, "EMA 與 COT 方向不再支持活動事件")  # [E6]
        elif new_touch and direction != 0 and order is None:  # [E1] [E2]
            event = Event(direction, decision, prior_decision)
            self.event = event
        else:
            return None

        pair = self.long_pair if event.direction == 1 else self.short_pair  # [E3] [E4]
        if pair is None:
            return None  # [E2] 等待已確認的配對。
        retracement, structure = pair
        if retracement.open_time < event.start.bar.open_time:  # [E2]
            return None
        if order is not None and retracement.open_time == event.pair_time:  # [E6]
            return None

        return self.breakout_order(ctx, event, decision, prior_decision, retracement, structure, order)

    def breakout_order(
        self,
        ctx: Context,
        event: Event,
        decision: Decision,
        prior_decision: Decision | None,
        retracement: Pivot,
        structure: Pivot,
        order: OrderView | None,
    ) -> PlaceOrder | CancelOrder | None:
        side = event.direction
        is_long = side == 1
        price = measure(ctx, structure.price.raw + side * self.params["entry_buffer"] * PRICE_PER_POINT)  # [E5]
        stop = measure(ctx, retracement.price.raw - side * self.params["stop_buffer"] * PRICE_PER_POINT)  # [S1] [S2]
        risk = measure(ctx, side * (price.raw - stop.raw))  # [X2]
        bar = decision.bar
        quote = measure(ctx, bar.ask_close if is_long else bar.bid_close)  # [E5]
        if (side * price.rounded <= side * quote.rounded
                or side * price.rounded <= side * stop.rounded
                or risk.rounded <= 0):  # [E5] [X2]
            return self.end_event(order, "掛單方向或計畫風險不符合規則")
        target = measure(ctx, price.raw + side * self.params["reward_multiple"] * risk.raw)  # [X1] [X2]
        event.pair_time = retracement.open_time

        # [E6] 用提交原值檢查已確認配對是否改變掛單價格。
        if order is not None and (price.raw, stop.raw, target.raw) == (order.price, order.stop, order.target):
            return None

        snapshot = {
            "ema_seed": "sma_in_first_slow_window",
            "event_open_time": np.datetime_as_string(event.start.bar.open_time, timezone="UTC"),
        }
        for key, value in (("fast", self.fast), ("fast_prev", self.fast_prev),
                           ("slow", self.slow), ("slow_prev", self.slow_prev),
                           ("order_price", price), ("stop", stop), ("risk", risk),
                           ("target", target), ("quote_close", quote)):
            record_price(snapshot, key, value)
        prev_bar = self.hour_bars[-2]
        record_price(snapshot, "quote_close_prev", measure(ctx, prev_bar.ask_close if is_long else prev_bar.bid_close))
        record_band(snapshot, "h1_", decision, prior_decision)
        record_band(snapshot, "event_", event.start, event.before_start)
        span = self.params["pivot_span"]
        record_pivot(snapshot, "retracement_pivot", retracement, span)
        record_pivot(snapshot, "structure_pivot", structure, span)
        if order is not None:
            for key, value in (("replaced_price", order.price), ("replaced_stop", order.stop),
                               ("replaced_target", order.target)):
                record_price(snapshot, key, measure(ctx, value) if value is not None else None)

        return PlaceOrder(  # [E5] [E6] [P1] [P2]
            kind="stop",
            direction="long" if is_long else "short",
            price=price.raw,
            stop=stop.raw,
            target=target.raw,
            size_factor=self.params["base_fraction"],
            indicators=snapshot,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
