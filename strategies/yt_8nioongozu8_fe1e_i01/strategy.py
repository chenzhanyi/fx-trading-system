"""H1 趨勢線脈衝突破、二次結構突破與 FVG 回踩。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import PlaceOrder
from fx.indicators import atr


DEFAULTS = {
    "anchor_count": 2,
    "bos_count": 2,
    "swing_side": 1,
    "atr_period": 24,
    "fvg_bars": 3,
    "body_atr": 0.75,
    "stop_atr": 0.5,
    "size_factor": 1.0,
}
RANGES = {'swing_side': (1, 4), 'atr_period': (8, 24), 'body_atr': (0.75, 1.5), 'stop_atr': (0.25, 1.0), 'size_factor': (0.5, 1.0)}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Swing:
    index: int
    price: Price
    left: Price
    right: Price


@dataclass(frozen=True)
class Window:
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    opening: float
    close_now: Price
    close_prev: Price


class Sequence:
    def __init__(self, first_index, first_close, anchor, baseline, snapshot):
        self.first_index = first_index
        self.first_close = first_close
        self.anchor = anchor
        self.baseline = baseline
        self.snapshot = snapshot
        self.breaks = 1
        self.drive_extreme = None
        self.structure_extreme = None
        self.second_swing = None
        self.pullback = None


def midpoint(bars, bid_column, ask_column):
    # [D2]
    return (bars[bid_column].to_numpy() + bars[ask_column].to_numpy()) / 2


def priced(ctx, raw):
    # [D2] 保留公式用原值，另存判定用取整值。
    value = float(raw)
    return Price(value, ctx.round_price(value))


def extend_extreme(side, previous, current):
    # [D2] 以原值計算公式所需的極值。
    return float(current if previous is None else side * max(side * previous, side * current))


def record_prices(snapshot, **prices):
    for name, value in prices.items():
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def record_swing(snapshot, name, swing):
    record_prices(snapshot, **{
        name: swing.price,
        f"{name}_left": swing.left,
        f"{name}_right": swing.right,
    })


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if name in RANGES:
                lower, upper = RANGES[name]
                accepted_type = int if name in ("swing_side", "atr_period") else (int, float)
                if isinstance(value, bool) or not isinstance(value, accepted_type):
                    raise ValueError(f"{name} 的型別不符")
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
                continue

            default = DEFAULTS[name]
            if isinstance(value, bool) or not isinstance(value, int) or value != default:
                raise ValueError(f"{name} 固定為整數 {default}")

        self.params = {**DEFAULTS, **params}
        self.lookback = max(2 * self.params["swing_side"] + 1,
                            self.params["atr_period"] + 2, self.params["fvg_bars"])
        self.last_close_time = None
        self.bar_index = -1
        self.high_swings = ()
        self.low_swings = ()
        self.sequences = {1: None, -1: None}

    def confirm_swing(self, ctx, prices, side):
        # [D3] 只評估右側剛滿指定根數的擺點位置。
        wing = self.params["swing_side"]
        if len(prices) < 2 * wing + 1:
            return None
        centre = len(prices) - wing - 1
        extreme = np.max if side == 1 else np.min
        tip = priced(ctx, prices[centre])
        left = priced(ctx, extreme(prices[centre - wing:centre]))
        right = priced(ctx, extreme(prices[centre + 1:]))
        if side * tip.rounded > side * left.rounded and side * tip.rounded > side * right.rounded:
            return Swing(self.bar_index - wing, tip, left, right)
        return None

    def start_sequence(self, ctx, side, window, anchors, opposite):
        # [D1] 兩個影線錨使用同類擺點。
        # [D4] 只用截至前一根收盤已確認的錨點。
        if len(anchors) < self.params["anchor_count"] or not opposite:
            return None
        first, last = anchors
        if not side * last.price.rounded < side * first.price.rounded:
            return None
        rise = last.price.raw - first.price.raw
        span = last.index - first.index
        offset = self.bar_index - first.index
        line = priced(ctx, first.price.raw + rise * (offset / span))
        line_prev = priced(ctx, first.price.raw + rise * ((offset - 1) / span))

        # [E3]
        if not (side * window.close_prev.rounded <= side * line_prev.rounded
                and side * window.close_now.rounded > side * line.rounded
                and side * window.close_now.rounded > side * last.price.rounded):
            return None

        # [F1] 在首突破根核對實體方向與幅度。
        opening = priced(ctx, window.opening)
        if not side * window.close_now.rounded > side * opening.rounded:
            return None
        # [D5] 截至前一根的簡單平均 ATR，每個 TR 都有實際前收盤。
        atr_prev = atr(window.high[:-1], window.low[:-1], window.close[:-1], self.params["atr_period"])
        if not isfinite(atr_prev):
            return None
        body = priced(ctx, abs(window.close_now.raw - opening.raw))
        minimum_body = priced(ctx, self.params["body_atr"] * atr_prev)
        if not body.rounded >= minimum_body.rounded:
            return None

        baseline = opposite[-1]
        snapshot = {"atr_method": "sma"}
        record_prices(snapshot, first_close=window.close_now, first_close_prev=window.close_prev,
                      trendline=line, trendline_prev=line_prev, first_open=opening,
                      body=body, minimum_body=minimum_body, atr_prev=priced(ctx, atr_prev))
        record_swing(snapshot, "first_anchor", first)
        record_swing(snapshot, "last_anchor", last)
        record_swing(snapshot, "structure_baseline", baseline)
        return Sequence(self.bar_index, window.close_now, last.price, baseline.price, snapshot)

    def find_second_swing(self, ctx, setup, side, drive, adverse, swing):
        # [E4] 隨確認窗逐根累積到擺點根為止的推進極值。
        wing = self.params["swing_side"]
        if self.bar_index - wing < setup.first_index:
            return
        setup.drive_extreme = extend_extreme(side, setup.drive_extreme, drive[-wing - 1])
        if swing is None or side * swing.price.rounded <= side * setup.anchor.rounded:
            return
        extreme = priced(ctx, setup.drive_extreme)
        if swing.price.rounded != extreme.rounded:
            return
        setup.second_swing = swing
        # 右側確認窗就是擺點後、截至確認根的初始回調區間。
        setup.pullback = float(-side * np.max(-side * adverse[-wing:]))
        record_swing(setup.snapshot, "second_level", swing)
        record_prices(setup.snapshot, drive_extreme=extreme)

    def advance_sequence(self, ctx, setup, side, window, swing):
        drive, adverse = (window.high, window.low) if side == 1 else (window.low, window.high)
        if setup.breaks == self.params["bos_count"]:
            # [E5] 第二次突破之後的第一根，也是唯一的缺口確認根。
            return None, self.retest_order(ctx, setup, side, window, drive, adverse)

        # [E4] 自首突破後至第二次突破根，逐根檢查結構基準。
        current_adverse = priced(ctx, adverse[-1])
        if not side * current_adverse.rounded > side * setup.baseline.rounded:
            return None, None
        setup.structure_extreme = extend_extreme(-side, setup.structure_extreme, current_adverse.raw)
        if self.bar_index == setup.first_index + 1:
            if not side * window.close_now.rounded > side * setup.first_close.rounded:
                return None, None
            record_prices(setup.snapshot, extension_close=window.close_now,
                          extension_close_prev=setup.first_close, extension_adverse=current_adverse)

        if setup.second_swing is None:
            self.find_second_swing(ctx, setup, side, drive, adverse, swing)
            return setup, None

        level = side * setup.second_swing.price.rounded
        if side * window.close_prev.rounded <= level < side * window.close_now.rounded:
            # [E4] 回調極值已累積到前一根，所以排除第二次突破當根。
            pullback = priced(ctx, setup.pullback)
            if not side * pullback.rounded > side * setup.baseline.rounded:
                return None, None
            setup.breaks += 1
            record_prices(setup.snapshot, second_close=window.close_now, second_close_prev=window.close_prev,
                          pullback=pullback, second_adverse=current_adverse,
                          structure_extreme=priced(ctx, setup.structure_extreme))
        else:
            setup.pullback = extend_extreme(-side, setup.pullback, current_adverse.raw)
        return setup, None

    def retest_order(self, ctx, setup, side, window, drive, adverse):
        # [D6] 比對首根及確認根的影線。
        first_edge = priced(ctx, drive[-self.params["fvg_bars"]])
        last_edge = priced(ctx, adverse[-1])
        # [E5] 第二突破門檻須在缺口內，含兩端。
        retest = setup.second_swing.price
        if not (side * first_edge.rounded < side * last_edge.rounded
                and side * first_edge.rounded <= side * retest.rounded <= side * last_edge.rounded):
            return None

        # [D5] 確認根的簡單平均 ATR。
        atr_now = atr(window.high, window.low, window.close, self.params["atr_period"])
        if not isfinite(atr_now):
            return None
        # [S1] 止損置於向上 FVG 下方或做空回調高位上方。
        # [S2] 從回調極值和 FVG 的外側邊沿外移。
        stop_base = extend_extreme(-side, setup.pullback, first_edge.raw)
        stop = stop_base - side * self.params["stop_atr"] * atr_now

        # [X1] 止盈取順向結構位。
        # [X2] 只用第二次突破根和確認根的推進極值，隨委託附上固定止盈。
        target = extend_extreme(side, drive[-2], drive[-1])
        snapshot = setup.snapshot
        record_prices(snapshot, fvg_first_edge=first_edge, fvg_last_edge=last_edge, retest=retest,
                      atr=priced(ctx, atr_now), stop_base=priced(ctx, stop_base), stop=priced(ctx, stop),
                      drive=priced(ctx, drive[-1]), drive_prev=priced(ctx, drive[-2]),
                      target=priced(ctx, target))

        # [E6] 回撤單有效期留空，觸發和出場由引擎處理。
        # [P1] 掛單按指定比例使用平台基礎倉位。
        return PlaceOrder(kind="limit", direction="long" if side == 1 else "short",
                          price=retest.rounded, stop=stop, target=target,
                          size_factor=self.params["size_factor"], indicators=snapshot)

    def on_bar(self, ctx):
        # [D2] 固定在 EURUSD 的 H1 收盤逐根判定。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None
        bars = ctx.bars("H1", self.lookback)
        if not len(bars):
            return None
        close_time = bars["close_time"].to_numpy()[-1]
        if self.last_close_time is not None and close_time <= self.last_close_time:
            return None
        self.last_close_time = close_time
        self.bar_index += 1

        high = midpoint(bars, "bid_high", "ask_high")
        low = midpoint(bars, "bid_low", "ask_low")
        previous_highs, previous_lows = self.high_swings, self.low_swings
        new_high = self.confirm_swing(ctx, high, 1)
        new_low = self.confirm_swing(ctx, low, -1)
        # [F2] 即使有持倉或掛單，也更新已確認擺點。
        anchor_count = self.params["anchor_count"]
        if new_high is not None:
            self.high_swings = (previous_highs + (new_high,))[-anchor_count:]
        if new_low is not None:
            self.low_swings = (previous_lows + (new_low,))[-anchor_count:]
        # [F2] 產生掛單時已清空序列，持倉或掛單期間暫停建立序列。
        if ctx.position is not None or ctx.order is not None or len(bars) < 2:
            return None

        close = midpoint(bars, "bid_close", "ask_close")
        opening = midpoint(bars, "bid_open", "ask_open")[-1]
        window = Window(high, low, close, opening, priced(ctx, close[-1]), priced(ctx, close[-2]))
        # [E1] 做多順次確認上穿、兩次突破及回踩位。
        # [E2] 做空依同一時序對稱判定。
        # [F2] 各方向只追蹤首個序列，失效當根不重建該方向。
        for side, anchors, opposite, swing in (
            (1, previous_highs, previous_lows, new_high),
            (-1, previous_lows, previous_highs, new_low),
        ):
            setup = self.sequences[side]
            if setup is None:
                self.sequences[side] = self.start_sequence(ctx, side, window, anchors, opposite)
                continue
            self.sequences[side], order = self.advance_sequence(ctx, setup, side, window, swing)
            if order is not None:
                # [F2] 提交委託即消耗兩個方向的序列。
                self.sequences[1] = None
                self.sequences[-1] = None
                return order
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
