"""CHoCH 與 BOS 雙重確認回撤策略。"""
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_span": 10,
    "ote_ratio": 0.705,
    "stop_buffer": 0.1,
    "reward_risk": 3,
    "size_ratio": 1.0,
}
RANGES = {'swing_span': (6, 14), 'ote_ratio': (0.62, 0.79), 'stop_buffer': (0.1, 0.5), 'reward_risk': (2, 4), 'size_ratio': (0.5, 1.0)}
EURUSD_POINT = float("0.0001")  # [S2] 基本信息所定的點到報價的換算


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Swing:
    center_time: object
    price: Price
    left: Price
    right: Price


@dataclass(frozen=True)
class Choch:
    direction: int
    time: object
    high: Swing
    low: Swing
    earlier_high: Swing
    earlier_low: Swing
    close: Price
    previous_close: Price


def priced(value, round_price):
    raw = float(value)
    return Price(raw, round_price(raw))


def swing_window(values, center_time, span, extreme, round_price):
    # [D2] 左右各自只需比較其極值。取整保序，所以先聚合再取整等價。
    return Swing(
        center_time,
        priced(values[span], round_price),
        priced(extreme(values[:span]), round_price),
        priced(extreme(values[span + 1:]), round_price),
    )


def record_prices(snapshot, **prices):
    for name, price in prices.items():
        if price is not None:
            snapshot[name] = price.raw
            snapshot[f"{name}_r"] = price.rounded


def record_swing(snapshot, name, swing):
    if swing is not None:
        snapshot[f"{name}_time"] = str(swing.center_time)
        record_prices(snapshot, **{
            name: swing.price,
            f"{name}_left": swing.left,
            f"{name}_right": swing.right,
        })


def valid_limit(direction, entry, quote, stop):
    # [E8] 回撤方向和止損側都採嚴格比較。
    return direction * stop.rounded < direction * entry.rounded < direction * quote.rounded


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if name not in RANGES:
                default = DEFAULTS[name]
                valid_type = (
                    isinstance(value, bool) if isinstance(default, bool)
                    else isinstance(value, (int, float)) and not isinstance(value, bool)
                )
                if not valid_type or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            low, high = RANGES[name]
            integer_range = isinstance(low, int) and isinstance(high, int)
            numeric_type = int if integer_range else (int, float)
            if isinstance(value, bool) or not isinstance(value, numeric_type):
                expected = "整數" if integer_range else "數字"
                raise ValueError(f"{name} 必須是{expected}")
            if not low <= value <= high:
                raise ValueError(f"{name} 必須在 {low} 到 {high} 之間")
        self.params = {**DEFAULTS, **params}
        self.span = self.params["swing_span"]
        self.lookback = 2 * self.span + 1
        self.last_close_time = None
        self.latest_high = None
        self.latest_low = None
        self.earlier_high = None
        self.earlier_low = None
        self.high_broken = False
        self.low_broken = False
        self.choch = None
        self.a = None
        self.b = None
        self.leg_highs = []
        self.leg_lows = []
        self.pending_b = None

    def trend(self):
        # [D3] 用擺動高低點的移動方向判斷趨勢。
        # [D4] 各取最近兩個已確認點，兩類須同向嚴格移動。
        if self.earlier_high is None or self.earlier_low is None:
            return 0
        high, earlier_high = self.latest_high.price.rounded, self.earlier_high.price.rounded
        low, earlier_low = self.latest_low.price.rounded, self.earlier_low.price.rounded
        if high > earlier_high and low > earlier_low:
            return 1
        if high < earlier_high and low < earlier_low:
            return -1
        return 0

    def clear_candidate(self):
        self.choch = None
        self.a = None
        self.b = None
        self.leg_highs = []
        self.leg_lows = []

    def advance_candidate(self, current, new_high, new_low, highs, lows):
        # [E1] CHoCH 之後才確認同向 BOS。
        # [E5] 依序檢查失效、A、B 及收盤價突破。
        choch = self.choch
        direction = choch.direction
        if direction == 1:  # [E2] 多方由低點回調後突破 A 高點。
            a_reference, b_reference = choch.high, choch.low
            next_a, next_b = new_high, new_low
        else:  # [E3] 空方由高點回調後跌破 A 低點。
            a_reference, b_reference = choch.low, choch.high
            next_a, next_b = new_low, new_high

        if direction * current.rounded < direction * b_reference.price.rounded:
            self.clear_candidate()
            return False

        if (self.b is None and next_a is not None and next_a.center_time >= choch.time
                and direction * next_a.price.rounded > direction * a_reference.price.rounded
                and (self.a is None or direction * next_a.price.rounded > direction * self.a.price.rounded)):
            self.a = next_a

        if (self.a is not None and next_b is not None
                and next_b.center_time > self.a.center_time
                and (self.b is None or next_b.center_time > self.b.center_time)
                and direction * b_reference.price.rounded < direction * next_b.price.rounded
                < direction * self.a.price.rounded):
            self.b = next_b
            # [E7] B 剛確認，其中心及其後已收盤的根都在本次擺點窗口中。
            self.leg_highs = highs[self.span:].tolist()
            self.leg_lows = lows[self.span:].tolist()
        elif self.b is not None:
            self.leg_highs.append(float(highs[-1]))
            self.leg_lows.append(float(lows[-1]))

        return self.b is not None and direction * current.rounded > direction * self.a.price.rounded

    def choose_pullback(self, direction, quote, stop, round_price, snapshot):
        # [E7] 逆向累計極值，令每個 FVG 的後續觸及檢查只需一次比較。
        highs, lows = np.asarray(self.leg_highs), np.asarray(self.leg_lows)
        if direction == 1:
            first_values, third_values = highs, lows
            later_extremes = np.minimum.accumulate(lows[::-1])[::-1]
        else:
            first_values, third_values = lows, highs
            later_extremes = np.maximum.accumulate(highs[::-1])[::-1]

        fvg_checks = []
        snapshot["fvg_checks"] = fvg_checks
        for third_index in range(2, len(third_values)):
            first = priced(first_values[third_index - 2], round_price)
            third = priced(third_values[third_index], round_price)
            check = {"third_offset_from_b": third_index}
            record_prices(check, first=first, third=third)
            fvg_checks.append(check)
            if direction * third.rounded <= direction * first.rounded:
                continue
            entry = priced((first.raw + third.raw) / 2, round_price)
            tail = None
            if third_index + 1 < len(third_values):
                tail = priced(later_extremes[third_index + 1], round_price)
            record_prices(check, midpoint=entry, later_extreme=tail)
            if tail is not None and direction * tail.rounded <= direction * entry.rounded:
                continue
            if valid_limit(direction, entry, quote, stop):  # [E8]
                snapshot["pullback"] = "FVG"
                record_prices(snapshot, fvg_first=first, fvg_third=third, fvg_later_extreme=tail)
                return entry

        # [E7] C 是 B 之後的原始波段極值。C 與 B 的資格比較才取整。
        extreme = np.max if direction == 1 else np.min
        c = priced(extreme(first_values[1:]), round_price)
        record_prices(snapshot, c=c)
        b = self.b.price
        if direction * c.rounded <= direction * b.rounded:
            return None
        entry = priced(c.raw - self.params["ote_ratio"] * (c.raw - b.raw), round_price)
        if valid_limit(direction, entry, quote, stop):  # [E8]
            snapshot["pullback"] = "OTE"
            return entry
        return None

    def on_bar(self, ctx):
        # [D1] 僅在 EURUSD 的 H1 判定，結構用 bid、ask 的中間價。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None
        bars = ctx.bars(ctx.timeframe, self.lookback)
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy()
        current_time = times[-1]
        if self.last_close_time is not None and current_time <= self.last_close_time:
            return None
        self.last_close_time = current_time
        round_price = ctx.round_price
        highs = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        lows = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        closes = (bid_close[-2:] + ask_close[-2:]) / 2
        current = priced(closes[-1], round_price)
        previous = priced(closes[-2], round_price) if len(closes) > 1 else None

        # [D2] [D4] [E4] [F1] 每根只確認當下窗口的中心，兩類各自重設突破記錄。
        high_window = low_window = new_high = new_low = None
        if len(bars) == self.lookback:
            center_time = times[self.span]
            high_window = swing_window(highs, center_time, self.span, np.max, round_price)
            low_window = swing_window(lows, center_time, self.span, np.min, round_price)
            if high_window.price.rounded > max(high_window.left.rounded, high_window.right.rounded):
                new_high = high_window
                self.earlier_high, self.latest_high = self.latest_high, new_high
                self.high_broken = False
            if low_window.price.rounded < min(low_window.left.rounded, low_window.right.rounded):
                new_low = low_window
                self.earlier_low, self.latest_low = self.latest_low, new_low
                self.low_broken = False
        trend = self.trend()

        # [E4] 首次突破在所有判定上記錄，啟動候選另受 F1 限制。
        high_first = (self.latest_high is not None and not self.high_broken
                      and current.rounded > self.latest_high.price.rounded)
        low_first = (self.latest_low is not None and not self.low_broken
                     and current.rounded < self.latest_low.price.rounded)
        if high_first:
            self.high_broken = True
        if low_first:
            self.low_broken = True

        order = ctx.order
        if order is not None:  # [F1] [E8]
            direction = 1 if order.direction == "long" else -1
            if self.pending_b is not None and direction * current.rounded < direction * self.pending_b.price.rounded:
                return CancelOrder(reason="H1 中間收盤價突破掛單的 B")
            return None
        self.pending_b = None
        if ctx.position is not None:  # [F1] [S2] [X2] 持倉出場由固定止損與止盈管理。
            return None

        if self.choch is None:  # [E1] [E2] [E3] [E4]
            if previous is None:
                return None
            if trend == -1 and high_first and previous.rounded <= self.latest_high.price.rounded:
                direction = 1
            elif trend == 1 and low_first and previous.rounded >= self.latest_low.price.rounded:
                direction = -1
            else:
                return None
            self.choch = Choch(direction, current_time, self.latest_high, self.latest_low,
                               self.earlier_high, self.earlier_low, current, previous)
            return None

        prior_a, prior_b = self.a, self.b
        if not self.advance_candidate(current, new_high, new_low, highs, lows):  # [E5]
            return None

        choch = self.choch
        direction = choch.direction
        side_closes = ask_close if direction == 1 else bid_close  # [E8]
        quote = priced(side_closes[-1], round_price)
        buffer = self.params["stop_buffer"] * EURUSD_POINT
        stop = priced(self.b.price.raw - direction * buffer, round_price)  # [S1] [S2]

        snapshot = {"choch_time": str(choch.time), "bos_time": str(current_time)}
        record_prices(
            snapshot, close=current, close_prev=previous, quote_close=quote,
            quote_close_prev=priced(side_closes[-2], round_price), stop=stop,
            mid_high=priced(highs[-1], round_price), mid_high_prev=priced(highs[-2], round_price),
            mid_low=priced(lows[-1], round_price), mid_low_prev=priced(lows[-2], round_price),
            choch_close=choch.close, choch_close_prev=choch.previous_close,
        )
        for name, swing in (
            ("high_window", high_window), ("low_window", low_window),
            ("latest_high", self.latest_high), ("earlier_high", self.earlier_high),
            ("latest_low", self.latest_low), ("earlier_low", self.earlier_low),
            ("choch_high", choch.high), ("choch_earlier_high", choch.earlier_high),
            ("choch_low", choch.low), ("choch_earlier_low", choch.earlier_low),
            ("a", self.a), ("b", self.b), ("a_prev", prior_a), ("b_prev", prior_b),
        ):
            record_swing(snapshot, name, swing)

        # [E5] 只在首次確認 BOS 的當根選價，無論結果都清除候選。
        # [E6] 使用該段的 FVG 或 OTE 回撤價掛限價單。
        entry = self.choose_pullback(direction, quote, stop, round_price, snapshot)
        if entry is None:
            self.clear_candidate()
            return None
        risk = abs(entry.raw - stop.raw)  # [X1] [X2]
        target = entry.raw + direction * self.params["reward_risk"] * risk
        record_prices(snapshot, entry=entry, target=priced(target, round_price))
        self.pending_b = self.b  # [E8]
        self.clear_candidate()
        return PlaceOrder(
            kind="limit",
            direction="long" if direction == 1 else "short",
            price=entry.raw,
            stop=stop.raw,  # [S2]
            target=target,  # [X2]
            size_factor=self.params["size_ratio"],  # [P1]
            indicators=snapshot,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
