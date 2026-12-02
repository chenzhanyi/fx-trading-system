"""50 EMA 穿越後極值雙底／雙頂反轉。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema, rma, true_range


DEFAULTS = {
    "ema_period": 50,
    "min_span": 2,
    "max_span": 30,
    "atr_period": 14,
    "atr_multiple": 2,
    "reward_risk": 1.4,
    "position_fraction": 1,
}


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    number: int
    close_time: np.datetime64
    open_px: Price
    high: Price
    low: Price
    close: Price
    ema: Price | None
    atr: float | None


def record_price(snapshot, name, price):
    if price is not None:
        snapshot[name] = price.raw
        snapshot[f"{name}_r"] = price.rounded


def record_bar(snapshot, bar, suffix):
    if bar is not None:
        record_price(snapshot, f"open_px{suffix}", bar.open_px)
        record_price(snapshot, f"high{suffix}", bar.high)
        record_price(snapshot, f"low{suffix}", bar.low)
        record_price(snapshot, f"close{suffix}", bar.close)
        record_price(snapshot, f"ema{suffix}", bar.ema)


class Pattern:
    def __init__(self, first, lower, upper):
        self.first = first
        self.lower = lower
        self.upper = upper
        self.rebound_close = None
        self.between_neckline = None
        self.second = None
        self.neckline = None


class Side:
    def __init__(self, is_long):
        self.is_long = is_long
        self.cross_bar = None
        self.cross_previous = None
        self.section_price = None
        self.pattern = None

    def extreme(self, bar):
        return bar.low if self.is_long else bar.high

    def more_extreme(self, price, reference):
        # [D3] 區段與第二極值以取整後的嚴格比較更新。
        if self.is_long:
            return price.rounded < reference.rounded
        return price.rounded > reference.rounded

    def outer_edge(self, pattern):
        return pattern.lower if self.is_long else pattern.upper

    def new_pattern(self, bar):
        # [E3] [E4] 用取整值判定終止區，原值供快照核對。
        body_edge = min if self.is_long else max
        body_rounded = body_edge(bar.open_px.rounded, bar.close.rounded)
        body = Price(body_edge(bar.open_px.raw, bar.close.raw), body_rounded)
        if self.is_long:
            pattern = Pattern(bar, bar.low, body)  # [E1]
        else:
            pattern = Pattern(bar, body, bar.high)  # [E2]
        # [F1] 第一極值當根也須通過收盤過濾。
        if self.more_extreme(bar.close, self.outer_edge(pattern)):
            return None
        return pattern

    def advance(self, bar, previous, crossed, min_span, max_span):
        price = self.extreme(bar)
        if crossed:
            # [D3] [D5] [E1] [E2] 本方向新穿越取代舊形態，穿越根可作第一極值。
            self.cross_bar = bar
            self.cross_previous = previous
            self.section_price = price
            self.pattern = self.new_pattern(bar)
            return None
        if self.section_price is None:
            return None

        # [D5] 第二極值與突破先判定，然後才用區段新紀錄建立第一極值。
        new_record = self.more_extreme(price, self.section_price)
        signal = self.advance_pattern(bar, price, min_span, max_span)
        if new_record:
            if signal is None and (self.pattern is None or self.pattern.second is None):
                self.pattern = self.new_pattern(bar)  # [E1] [E2]
            self.section_price = price
        return signal

    def advance_pattern(self, bar, price, min_span, max_span):
        pattern = self.pattern
        if pattern is None:
            return None

        # [F1] 每根收盤通過才延續形態，邊界等價仍有效。
        if self.more_extreme(bar.close, self.outer_edge(pattern)):
            self.pattern = None
            return None

        span = bar.number - pattern.first.number  # [D4]
        if pattern.second is None:
            if span > max_span:  # [D5]
                self.pattern = None
                return None
            # [D4] [E3] [E4] 反彈／回落須已出現在中間一根，觸及可等於邊界。
            if (span >= min_span and pattern.rebound_close is not None
                    and bar.high.rounded >= pattern.lower.rounded
                    and bar.low.rounded <= pattern.upper.rounded):
                pattern.second = bar
                pattern.neckline = pattern.between_neckline
        elif self.more_extreme(price, self.extreme(pattern.second)):
            # [D5] 暫定第二極值只向更極端的影線更新，重新套用跨度上限。
            if span > max_span:
                self.pattern = None
                return None
            pattern.second = bar
            pattern.neckline = pattern.between_neckline

        # [E5] [E6] [D5] 頸線可在當根確定或更新，首次嚴格突破即用畢。
        if pattern.neckline is not None and self.more_extreme(pattern.neckline, bar.close):
            self.pattern = None
            return pattern

        # [D4] 當前根在本次判定後才計入中間區間，確保頸線排除兩端。
        inside_edge = pattern.upper if self.is_long else pattern.lower
        if pattern.rebound_close is None and self.more_extreme(inside_edge, bar.close):
            pattern.rebound_close = bar.close
        price_for_neckline = bar.high if self.is_long else bar.low
        if pattern.between_neckline is None:
            pattern.between_neckline = price_for_neckline
        else:
            neck_extreme = max if self.is_long else min
            between = pattern.between_neckline
            rounded = neck_extreme(between.rounded, price_for_neckline.rounded)
            pattern.between_neckline = Price(neck_extreme(between.raw, price_for_neckline.raw), rounded)
        return None

    def price_levels(self, pattern):
        if pattern is None:
            return {"section_extreme": self.section_price}
        second = pattern.second
        return {
            "section_extreme": self.section_price,
            "zone_low": pattern.lower,
            "zone_high": pattern.upper,
            "rebound_close": pattern.rebound_close,
            "second_extreme": None if second is None else self.extreme(second),
            "between_neckline": pattern.between_neckline,
            "neckline": pattern.neckline,
        }

    def record_shape(self, snapshot, prefix, before, signal, bar):
        pattern = signal if signal is not None else self.pattern
        for name, price in before.items():
            record_price(snapshot, f"{prefix}{name}_prev", price)
        for name, price in self.price_levels(pattern).items():
            record_price(snapshot, f"{prefix}{name}", price)

        if self.cross_bar is not None:
            cross_bar = self.cross_bar
            snapshot[f"{prefix}cross_number"] = cross_bar.number
            snapshot[f"{prefix}cross_time"] = np.datetime_as_string(cross_bar.close_time, timezone="UTC")
            record_price(snapshot, f"{prefix}cross_close", cross_bar.close)
            record_price(snapshot, f"{prefix}cross_ema", cross_bar.ema)
            record_price(snapshot, f"{prefix}cross_close_prev", self.cross_previous.close)
            record_price(snapshot, f"{prefix}cross_ema_prev", self.cross_previous.ema)
        if pattern is not None:
            first, second = pattern.first, pattern.second
            snapshot[f"{prefix}span_now"] = bar.number - first.number
            snapshot[f"{prefix}first_time"] = np.datetime_as_string(first.close_time, timezone="UTC")
            record_price(snapshot, f"{prefix}first_open_px", first.open_px)
            record_price(snapshot, f"{prefix}first_close", first.close)
            if second is not None:
                snapshot[f"{prefix}span"] = second.number - first.number
                snapshot[f"{prefix}second_time"] = np.datetime_as_string(second.close_time, timezone="UTC")
                record_price(snapshot, f"{prefix}second_high", second.high)
                record_price(snapshot, f"{prefix}second_low", second.low)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]!r}，收到 {value!r}")

        self.params = DEFAULTS.copy()
        self.last_close_time = None
        self.number = 0
        self.previous = None
        self.ema_seed_values = []
        self.tr_seed_values = []
        self.ema_alpha = 2 / (self.params["ema_period"] + 1)
        self.atr_alpha = 1 / self.params["atr_period"]
        self.long_side = Side(True)
        self.short_side = Side(False)

    def make_bar(self, ctx, close_time, mid):
        # [D1] [D2] 以未取整的中間價續算 EMA、TR 和 ATR。
        open_px, high, low, close = map(float, mid)
        previous = self.previous
        if previous is None:
            tr = high - low
        else:
            tr = float(true_range((previous.high.raw, high), (previous.low.raw, low),
                                  (previous.close.raw, close))[-1])

        # 指標庫提供 SMA 種子。後續每根以相同係數接續上一個值。
        ema_value = None
        if previous is not None and previous.ema is not None:
            ema_value = self.ema_alpha * close + (1 - self.ema_alpha) * previous.ema.raw
        else:
            self.ema_seed_values.append(close)
            period = self.params["ema_period"]
            if len(self.ema_seed_values) == period:
                ema_value = float(ema(np.asarray(self.ema_seed_values), period)[-1])
                self.ema_seed_values.clear()

        atr_value = None
        if previous is not None and previous.atr is not None:
            atr_value = self.atr_alpha * tr + (1 - self.atr_alpha) * previous.atr
        else:
            self.tr_seed_values.append(tr)
            period = self.params["atr_period"]
            if len(self.tr_seed_values) == period:
                atr_value = float(rma(np.asarray(self.tr_seed_values), period)[-1])
                self.tr_seed_values.clear()

        round_px = ctx.round_price
        return Bar(self.number, close_time, Price(open_px, round_px(open_px)),
                   Price(high, round_px(high)), Price(low, round_px(low)),
                   Price(close, round_px(close)),
                   None if ema_value is None else Price(ema_value, round_px(ema_value)), atr_value)

    def on_bar(self, ctx):
        # [D1] 只使用 EURUSD 已收盤的 H1 資料。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None

        # [D2] 初次只讀所需的預熱資料，往後每次只讀一根。
        p = self.params
        need = max(p["ema_period"] + 1, p["atr_period"]) if self.last_close_time is None else 1
        bars = ctx.bars("H1", need)
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        bid = np.column_stack(tuple(bars[name].to_numpy(dtype=float, na_value=np.nan)
                                    for name in ("bid_open", "bid_high", "bid_low", "bid_close")))
        ask = np.column_stack(tuple(bars[name].to_numpy(dtype=float, na_value=np.nan)
                                    for name in ("ask_open", "ask_high", "ask_low", "ask_close")))
        mid = (bid + ask) / 2  # [D1]
        valid = np.isfinite(mid).all(axis=1)

        instruction = None
        for i in np.argsort(close_times, kind="stable"):
            close_time = close_times[i]
            if self.last_close_time is not None and close_time <= self.last_close_time:
                continue
            self.last_close_time = close_time
            self.number += 1
            if not valid[i]:
                # [D2] 缺價則重置兩項指標及兩個方向的全部形態狀態。
                self.previous = None
                self.ema_seed_values.clear()
                self.tr_seed_values.clear()
                self.long_side = Side(True)
                self.short_side = Side(False)
                continue

            previous = self.previous
            bar = self.make_bar(ctx, close_time, mid[i])
            self.previous = bar
            if bar.ema is None or previous is None or previous.ema is None:
                continue

            # [D3] 前一收盤可與 EMA 同價，當前收盤須嚴格穿越。
            down = previous.close.rounded >= previous.ema.rounded and bar.close.rounded < bar.ema.rounded
            up = previous.close.rounded <= previous.ema.rounded and bar.close.rounded > bar.ema.rounded
            sides = (self.long_side, self.short_side)
            before = tuple(side.price_levels(side.pattern) for side in sides)
            signals = (self.long_side.advance(bar, previous, down, p["min_span"], p["max_span"]),
                       self.short_side.advance(bar, previous, up, p["min_span"], p["max_span"]))

            # [D2] [E7] 補算根僅推進狀態，市價指令只來自當前收盤。
            if not any(signals) or close_time != ctx.now.to_datetime64():
                continue
            if ctx.position is not None or ctx.order is not None or bar.atr is None or bar.atr <= 0:
                continue  # [F2] [D2]

            # [F2] 同時有兩個突破時，以最近的對應穿越決定唯一方向。
            chosen = 0
            if signals[0] is None or (signals[1] is not None
                                      and self.short_side.cross_bar.number > self.long_side.cross_bar.number):
                chosen = 1
            instruction = self.make_order(ctx, bar, previous, float(bid[i, -1]), float(ask[i, -1]),
                                          sides, before, signals, chosen)
        return instruction

    def make_order(self, ctx, bar, previous, bid_close, ask_close, sides, before, signals, chosen):
        p = self.params
        stop_distance = bar.atr * p["atr_multiple"]  # [S1]
        target_distance = stop_distance * p["reward_risk"]  # [X1]
        is_long = sides[chosen].is_long
        direction = "long" if is_long else "short"
        entry_reference = ask_close if is_long else bid_close  # [S2]
        sign = 1 if is_long else -1
        stop = entry_reference - sign * stop_distance  # [S2]
        target = entry_reference + sign * target_distance  # [X2]

        snapshot = {
            "ema_seed": "sma",
            "atr_seed": "sma",
            "atr_method": "wilder",
            "tr_seed": "high_minus_low",
            "atr": bar.atr,
            "atr_r": ctx.round_price(bar.atr),
            "atr_prev": previous.atr,
            "atr_floor": 0,
            "min_span": p["min_span"],
            "max_span": p["max_span"],
            "bid_close": bid_close,
            "ask_close": ask_close,
            "entry_reference": entry_reference,
            "stop_distance": stop_distance,
            "target_distance": target_distance,
            "both_signals": all(signals),
        }
        if previous.atr is not None:
            snapshot["atr_prev_r"] = ctx.round_price(previous.atr)
        record_bar(snapshot, bar, "")
        record_bar(snapshot, previous, "_prev")
        for index, side in enumerate(sides):
            prefix = "" if index == chosen else "other_"
            side.record_shape(snapshot, prefix, before[index], signals[index], bar)

        # [P1] [P2] 基礎倉位由回測設定按權益風險比例計算，策略傳入倉位比例。
        # [D1] [S2] [X2] 止損和止盈以原值交引擎，持倉後由引擎沿用並整筆出場。
        return Open(direction, stop=stop, target=target, indicators=snapshot,
                    size_factor=p["position_fraction"])  # [E7]
