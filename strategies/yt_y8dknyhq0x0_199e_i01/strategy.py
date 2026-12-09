"""訂單塊分級與實體中線掛單。"""

from dataclasses import dataclass

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_side_bars": 1,
    "body_ratio_cutoff": 0.60,
    "mean_fraction": 0.50,
    "stop_buffer": 0.1,
    "base_size_fraction": 1.0,
}
RANGES = {'swing_side_bars': (1, 3), 'body_ratio_cutoff': (0.55, 0.75), 'stop_buffer': (0.1, 1.0), 'base_size_fraction': (0.5, 1.0)}
POINT_SIZE = float("0.0001")  # 規則單的 EURUSD 點值


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Candle:
    open_time: object
    close_time: object
    open_px: Price
    high_px: Price
    low_px: Price
    close_px: Price
    bid_close: float
    ask_close: float


@dataclass(frozen=True)
class Swing:
    center_time: object
    confirmed_at: object
    level: Price


@dataclass(frozen=True)
class Candidate:
    sweep: Candle
    swept_swing: Swing
    structure: Swing
    ob: Candle
    body_length: float
    full_length: float
    body_ratio: float
    at_open: bool


def price_pair(round_price, value):
    raw = float(value)
    return Price(raw, round_price(raw))


def mid_array(bars, field):
    bid = bars[f"bid_{field}"].to_numpy()
    ask = bars[f"ask_{field}"].to_numpy()
    return (bid + ask) / 2


def invalidated(bar, ob, is_long):
    # [F2] [F3] 只比較 OB 之後的中間價收盤與遠側影線。
    if bar.open_time <= ob.open_time:
        return False
    if is_long:
        return bar.close_px.rounded < ob.low_px.rounded
    return bar.close_px.rounded > ob.high_px.rounded


def advance_candidate(candidate, bar, previous, is_long):
    # [D8] [F3] 先移除失效候選，再檢查存留候選的首次 BOS。
    if candidate is None or invalidated(bar, candidate.ob, is_long):
        return None, None
    level = candidate.structure.level.rounded  # [D5]
    current_close = bar.close_px.rounded
    previous_close = previous.close_px.rounded
    if is_long:
        crossed = previous_close <= level < current_close  # [E1] [F1]
    else:
        crossed = previous_close >= level > current_close  # [E2] [F1]
    if crossed:
        return None, candidate  # [D8] [F4]
    return candidate, None


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數 {sorted(unknown)}")
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間（含端點）")
        self.params = {**DEFAULTS, **params}
        self.lookback = self.params["swing_side_bars"] * 2 + 1
        self.m5_window = []
        self.m5_last_close = None
        self.h1_last_close = None
        self.h1_waiting = None  # [D1] 已確認且仍待下一根適用的 M5。
        self.h1_high = None  # [D8]
        self.h1_low = None
        self.m5_high = None
        self.m5_low = None
        self.latest_bearish = None
        self.latest_bullish = None
        self.bearish_invalid = False
        self.bullish_invalid = False
        self.long_candidate = None  # [D8]
        self.short_candidate = None
        self.order_ob = None

    def find_swings(self, highs, lows, center_time, confirmed_at):
        # [D2] 高低擺點獨立成立。中心價等於任何同側窗口價即不成立。
        side = self.params["swing_side_bars"]
        high = highs[side]
        low = lows[side]
        other_highs = highs[:side] + highs[side + 1:]
        other_lows = lows[:side] + lows[side + 1:]
        swing_high = None
        swing_low = None
        if all(high.rounded > other.rounded for other in other_highs):
            swing_high = Swing(center_time, confirmed_at, high)
        if all(low.rounded < other.rounded for other in other_lows):
            swing_low = Swing(center_time, confirmed_at, low)
        return swing_high, swing_low

    def update_hourly_swings(self, ctx, m5_open):
        # [D1] 開盤後確認的擺點保留至可用，期間維持原本可用的高低點。
        if self.h1_waiting is not None:
            confirmed_at, high, low = self.h1_waiting
            if confirmed_at <= m5_open:
                if high is not None:
                    self.h1_high = high
                if low is not None:
                    self.h1_low = low
                self.h1_waiting = None

        bars = ctx.bars("H1", self.lookback)  # [D1] [D2]
        if len(bars) < self.lookback:
            return
        confirmed_at = bars["close_time"].to_numpy()[-1]
        if confirmed_at == self.h1_last_close:
            return
        center = self.params["swing_side_bars"]
        center_time = bars["open_time"].to_numpy()[center]
        round_price = ctx.round_price
        highs = [price_pair(round_price, value) for value in mid_array(bars, "high")]
        lows = [price_pair(round_price, value) for value in mid_array(bars, "low")]
        high, low = self.find_swings(highs, lows, center_time, confirmed_at)  # [D2]
        self.h1_last_close = confirmed_at
        if confirmed_at > m5_open:
            self.h1_waiting = (confirmed_at, high, low)  # [D1]
        else:
            if high is not None:
                self.h1_high = high
            if low is not None:
                self.h1_low = low

    def update_m5_swings(self, bar):
        self.m5_window.append(bar)
        if len(self.m5_window) == self.lookback:
            center = self.m5_window[self.params["swing_side_bars"]]
            highs = [candle.high_px for candle in self.m5_window]
            lows = [candle.low_px for candle in self.m5_window]
            high, low = self.find_swings(highs, lows, center.open_time, bar.close_time)  # [D2]
            if high is not None:
                self.m5_high = high
            if low is not None:
                self.m5_low = low
            self.m5_window.pop(0)

    def update_ob_choices(self, bar):
        # [D4] [D5] 各側只保留最後一根反向 K 線及其失效狀態。
        if bar.close_px.rounded < bar.open_px.rounded:
            self.latest_bearish = bar
            self.bearish_invalid = False
        elif self.latest_bearish is not None and invalidated(bar, self.latest_bearish, True):
            self.bearish_invalid = True  # [F3]

        if bar.close_px.rounded > bar.open_px.rounded:
            self.latest_bullish = bar
            self.bullish_invalid = False
        elif self.latest_bullish is not None and invalidated(bar, self.latest_bullish, False):
            self.bullish_invalid = True  # [F3]

    def make_candidate(self, bar, swept_swing, structure, ob, ob_invalid):
        if structure is None or structure.confirmed_at > bar.open_time:  # [D1] [D5]
            return None
        if ob is None or ob.open_time < structure.center_time or ob_invalid:  # [D5] [F3]
            return None
        body_length = abs(ob.open_px.raw - ob.close_px.raw)  # [D6]
        full_length = ob.high_px.raw - ob.low_px.raw
        if not full_length > 0:
            return None
        body_ratio = body_length / full_length
        at_open = body_ratio >= self.params["body_ratio_cutoff"]  # [D6]
        return Candidate(bar, swept_swing, structure, ob, body_length, full_length, body_ratio, at_open)

    def record_sweeps(self, bar):
        close = bar.close_px.rounded
        low = self.h1_low
        high = self.h1_high
        # [D3] [D8] 符合清掃即替換該側候選，也可能清空。
        if low is not None and bar.low_px.rounded < low.level.rounded < close:
            self.long_candidate = self.make_candidate(
                bar, low, self.m5_high, self.latest_bearish, self.bearish_invalid,
            )
        if high is not None and bar.high_px.rounded > high.level.rounded > close:
            self.short_candidate = self.make_candidate(
                bar, high, self.m5_low, self.latest_bullish, self.bullish_invalid,
            )

    def build_order(self, ctx, bar, previous, candidate, is_long):
        target_swing = self.h1_high if is_long else self.h1_low  # [D1] [X1] [X2]
        if target_swing is None:  # [E6]
            return None
        ob = candidate.ob
        round_price = ctx.round_price
        if candidate.at_open:
            entry = ob.open_px  # [E3]
        else:
            body_bottom = min(ob.open_px.raw, ob.close_px.raw)  # [D7] 原始端點
            mean = body_bottom + candidate.body_length * self.params["mean_fraction"]
            entry = price_pair(round_price, mean)  # [E4]

        distance = self.params["stop_buffer"] * POINT_SIZE  # [S2]
        target = target_swing.level  # [X2]
        if is_long:
            stop = price_pair(round_price, ob.low_px.raw - distance)  # [S2]
            quote = price_pair(round_price, bar.ask_close)
            stop_outside = stop.rounded < ob.low_px.rounded  # [S1]
            prices_valid = quote.rounded > entry.rounded and stop.rounded < entry.rounded < target.rounded
        else:
            stop = price_pair(round_price, ob.high_px.raw + distance)  # [S2]
            quote = price_pair(round_price, bar.bid_close)
            stop_outside = stop.rounded > ob.high_px.rounded  # [S1]
            prices_valid = quote.rounded < entry.rounded and target.rounded < entry.rounded < stop.rounded
        if not (stop_outside and prices_valid):  # [E6]
            return None

        previous_quote = price_pair(round_price, previous.ask_close if is_long else previous.bid_close)
        sweep = candidate.sweep
        snapshot = {
            "ob_class": "candle_open" if candidate.at_open else "body_midpoint",
            "body_length": candidate.body_length,
            "ob_full_length": candidate.full_length,
            "body_ratio": candidate.body_ratio,
            "body_ratio_cutoff": self.params["body_ratio_cutoff"],
            "ob_open_time": str(ob.open_time),
            "sweep_close_time": str(sweep.close_time),
            "swept_swing_confirmed_at": str(candidate.swept_swing.confirmed_at),
            "structure_center_time": str(candidate.structure.center_time),
            "structure_confirmed_at": str(candidate.structure.confirmed_at),
            "target_confirmed_at": str(target_swing.confirmed_at),
        }
        for key, price in (
            ("mid_close", bar.close_px),
            ("mid_close_prev", previous.close_px),
            ("structure", candidate.structure.level),
            ("structure_prev", candidate.structure.level),
            ("sweep_extreme", sweep.low_px if is_long else sweep.high_px),
            ("sweep_close", sweep.close_px),
            ("sweep_reference", candidate.swept_swing.level),
            ("ob_open", ob.open_px),
            ("ob_high", ob.high_px),
            ("ob_low", ob.low_px),
            ("ob_close", ob.close_px),
            ("quote_close", quote),
            ("quote_close_prev", previous_quote),
            ("entry", entry),
            ("stop", stop),
            ("target", target),
        ):
            snapshot[key] = price.raw
            snapshot[f"{key}_r"] = price.rounded

        # [E5] [E6] [F4] [S2] [X2] [X3] 引擎沿用送單時的原始止損、止盈價。
        instruction = PlaceOrder(
            kind="limit",
            direction="long" if is_long else "short",
            price=entry.raw,
            stop=stop.raw,
            target=target.raw,
            size_factor=self.params["base_size_fraction"],  # [P1]
            indicators=snapshot,
        )
        self.order_ob = ob  # [F3]
        return instruction

    def decide(self, ctx, bar, previous):
        self.long_candidate, long_bos = advance_candidate(self.long_candidate, bar, previous, True)  # [D8]
        self.short_candidate, short_bos = advance_candidate(self.short_candidate, bar, previous, False)

        instruction = None
        order = ctx.order  # [F4]
        if order is not None:
            if invalidated(bar, self.order_ob, order.direction == "long"):
                instruction = CancelOrder(reason="訂單塊失效")  # [F3] [F4]
        else:
            self.order_ob = None
            if ctx.position is None:  # [F4]
                if long_bos is not None:
                    instruction = self.build_order(ctx, bar, previous, long_bos, True)
                elif short_bos is not None:
                    instruction = self.build_order(ctx, bar, previous, short_bos, False)

        self.update_ob_choices(bar)  # [D5] 清掃波段納入當根。
        self.record_sweeps(bar)  # [D8] 新候選自下一根起才供 BOS 使用。
        return instruction

    def on_bar(self, ctx):
        bars = ctx.bars("M5", self.lookback)  # [D1] [D2]
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy()
        start = 0
        if self.m5_last_close is not None:
            if close_times[-1] == self.m5_last_close:
                return None
            start = close_times.searchsorted(self.m5_last_close, side="right")
        open_times = bars["open_time"].to_numpy()
        mid_open = mid_array(bars, "open")
        mid_high = mid_array(bars, "high")
        mid_low = mid_array(bars, "low")
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        mid_close = (bid_close + ask_close) / 2
        round_price = ctx.round_price
        instruction = None
        for idx in range(start, len(bars)):
            bar = Candle(
                open_times[idx], close_times[idx],
                price_pair(round_price, mid_open[idx]), price_pair(round_price, mid_high[idx]),
                price_pair(round_price, mid_low[idx]), price_pair(round_price, mid_close[idx]),
                float(bid_close[idx]), float(ask_close[idx]),
            )
            if idx == len(bars) - 1:
                previous = self.m5_window[-1] if self.m5_window else None
                self.update_hourly_swings(ctx, bar.open_time)
                instruction = self.decide(ctx, bar, previous)
            else:
                # [D5] [D8] 首次視窗的舊 K 線只初始化 OB 與擺點窗口。
                self.update_ob_choices(bar)
            self.update_m5_swings(bar)  # [D1] [D2] 當根確認的擺點供其後的 M5 使用。
        self.m5_last_close = close_times[-1]
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
