"""200 EMA 趨勢過濾與 SuperTrend。"""
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import ema, rma


DEFAULTS = {
    "ema_period": 200,
    "atr_period": 10,
    "st_multiplier": 3,
    "size_factor": 1.0,
}
RANGES = {'ema_period': (160, 240), 'atr_period': (7, 14), 'st_multiplier': (2, 4), 'size_factor': (0.5, 1.0)}


@dataclass(frozen=True)
class Price:
    value: float
    rounded: float


@dataclass(frozen=True)
class BarValues:
    close: Price
    bid_close: float
    ask_close: float
    ema: float | None
    atr: float | None
    raw_upper: Price | None = None
    raw_lower: Price | None = None
    upper: Price | None = None
    lower: Price | None = None
    direction: str | None = None

    @property
    def supertrend(self) -> Price | None:
        return self.lower if self.direction == "long" else self.upper  # [D3]


def record_prices(snapshot, name, current, previous):
    snapshot[name] = None if current is None else current.value
    snapshot[f"{name}_r"] = None if current is None else current.rounded
    snapshot[f"{name}_prev"] = None if previous is None else previous.value
    snapshot[f"{name}_prev_r"] = None if previous is None else previous.rounded


def supertrend_snapshot(current, previous):
    snapshot = {
        "direction": current.direction,
        "direction_prev": previous.direction,
        "atr": current.atr,
        "atr_prev": previous.atr,
        "atr_method": "wilder",
        "atr_seed": "sma",
        "atr_first_tr": "high_minus_low",
        "supertrend_initial_direction": "short",
    }
    for name, value, preceding in (
        ("close", current.close, previous.close),
        ("raw_upper", current.raw_upper, previous.raw_upper),
        ("raw_lower", current.raw_lower, previous.raw_lower),
        ("upper", current.upper, previous.upper),
        ("lower", current.lower, previous.lower),
        ("supertrend", current.supertrend, previous.supertrend),
    ):
        record_prices(snapshot, name, value, preceding)
    return snapshot


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知策略參數：{sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if name not in RANGES:
                default = DEFAULTS[name]
                allowed_types = (bool,) if type(default) is bool else (int, float)
                if type(value) not in allowed_types or value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if type(lower) is int and type(upper) is int:
                allowed_types = (int,)
            else:
                allowed_types = (int, float)
            if type(value) not in allowed_types or not lower <= value <= upper:
                raise ValueError(f"{name} 須符合 {lower}–{upper} 的型別與範圍，收到 {value!r}")

        self.ema_period = values["ema_period"]
        self.atr_period = values["atr_period"]
        self.st_multiplier = values["st_multiplier"]
        self.size_factor = values["size_factor"]
        self.lookback = max(self.ema_period, self.atr_period + 1)  # [D1]
        self.ema_alpha = 2 / (self.ema_period + 1)  # [D2]
        self.last_close_time = None
        self.last_bar = None
        self.ema_warmup = []
        self.atr_warmup = []

    def advance(self, ctx, previous, high, low, close_px, bid_close, ask_close):
        close = Price(close_px, ctx.round_price(close_px))  # [D1]

        # [D2] 以庫函數取得 SMA 種子，再按規則逐根遞推。
        if previous is None or previous.ema is None:
            self.ema_warmup.append(close_px)
            ema_value = None
            if len(self.ema_warmup) == self.ema_period:
                ema_value = float(ema(np.asarray(self.ema_warmup), self.ema_period)[-1])
                self.ema_warmup.clear()
        else:
            ema_value = previous.ema + self.ema_alpha * (close_px - previous.ema)

        # [D3] 每段有效序列的首根以高低差起算 TR。
        tr = high - low
        if previous is not None:
            previous_close = previous.close.value
            tr = max(tr, abs(high - previous_close), abs(low - previous_close))

        if previous is None or previous.atr is None:
            self.atr_warmup.append(tr)
            if len(self.atr_warmup) < self.atr_period:
                return BarValues(close, bid_close, ask_close, ema_value, None)
            atr_value = float(rma(np.asarray(self.atr_warmup), self.atr_period)[-1])
            self.atr_warmup.clear()
        else:
            atr_value = previous.atr + (tr - previous.atr) / self.atr_period

        # [D3] 軌道原值用於遞推與下單，比較用各自取整的值 [D1]。
        midpoint = (high + low) / 2
        distance = self.st_multiplier * atr_value
        raw_upper_px = midpoint + distance
        raw_lower_px = midpoint - distance
        raw_upper = Price(raw_upper_px, ctx.round_price(raw_upper_px))
        raw_lower = Price(raw_lower_px, ctx.round_price(raw_lower_px))
        upper, lower = raw_upper, raw_lower
        if previous is None or previous.direction is None:
            direction = "short"  # [D3] 首個 ATR 有值時初始化為空向。
        else:
            previous_close_r = previous.close.rounded
            previous_upper = previous.upper
            previous_lower = previous.lower
            if not (raw_upper.rounded < previous_upper.rounded or previous_close_r > previous_upper.rounded):
                upper = previous_upper
            if not (raw_lower.rounded > previous_lower.rounded or previous_close_r < previous_lower.rounded):
                lower = previous_lower

            direction = previous.direction
            if direction == "short" and close.rounded > upper.rounded:
                direction = "long"
            elif direction == "long" and close.rounded < lower.rounded:
                direction = "short"

        return BarValues(
            close, bid_close, ask_close, ema_value, atr_value,
            raw_upper, raw_lower, upper, lower, direction,
        )

    def on_bar(self, ctx):
        # [D1] 只推進已收盤且先前未處理的 M15。
        if ctx.timeframe != "M15":
            return None
        bars = ctx.bars(ctx.timeframe, self.lookback)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.last_close_time is None else close_times.searchsorted(self.last_close_time, side="right")
        if start == len(close_times):
            return None

        quotes = np.array([
            bars[field].to_numpy(dtype=float, na_value=np.nan)[start:]
            for field in ("bid_high", "bid_low", "bid_close", "ask_high", "ask_low", "ask_close")
        ])
        valid = np.isfinite(quotes).all(axis=0)
        quotes[:, ~valid] = np.nan
        bid_highs, bid_lows, bid_closes, ask_highs, ask_lows, ask_closes = quotes
        highs = (bid_highs + ask_highs) / 2
        lows = (bid_lows + ask_lows) / 2
        closes = (bid_closes + ask_closes) / 2

        current = self.last_bar
        previous = None
        for is_valid, high, low, close_px, bid_close, ask_close in zip(
            valid, highs, lows, closes, bid_closes, ask_closes,
        ):
            previous = current
            if is_valid:
                current = self.advance(
                    ctx, previous, float(high), float(low), float(close_px), float(bid_close), float(ask_close),
                )
            else:  # [D1] 無效報價中斷指標序列，下一根有效 K 線重新初始化。
                current = None
                self.ema_warmup.clear()
                self.atr_warmup.clear()
        self.last_bar = current
        self.last_close_time = close_times[-1]

        if self.last_close_time != ctx.now.to_datetime64():  # [D1]
            return None
        if current is None or current.direction is None or previous is None or previous.direction is None:
            return None  # [D3] [X1]

        position = ctx.position
        if position is not None:  # [E3]
            if (position.direction == "long" and current.direction == "short") or (
                position.direction == "short" and current.direction == "long"
            ):  # [X1]
                snapshot = supertrend_snapshot(current, previous)
                snapshot["position_direction"] = position.direction
                return Close(reason="SuperTrend 反向", indicators=snapshot, fraction=1)
            return None  # [S1] 持倉沿用初始止損。

        buy_signal = previous.direction == "short" and current.direction == "long"  # [E1]
        sell_signal = previous.direction == "long" and current.direction == "short"  # [E2]
        if current.ema is None or not (buy_signal or sell_signal):  # [E3] [F1] [F2]
            return None

        ema_price = Price(current.ema, ctx.round_price(current.ema))  # [D1]
        if buy_signal and current.close.rounded > ema_price.rounded:  # [E1] [F1]
            stop = current.lower  # [S1]
            quote_name = "bid_close"
            quote = Price(current.bid_close, ctx.round_price(current.bid_close))
            preceding_quote = previous.bid_close
            stop_valid = stop.rounded < quote.rounded  # [S1]
        elif sell_signal and current.close.rounded < ema_price.rounded:  # [E2] [F2]
            stop = current.upper  # [S1]
            quote_name = "ask_close"
            quote = Price(current.ask_close, ctx.round_price(current.ask_close))
            preceding_quote = previous.ask_close
            stop_valid = stop.rounded > quote.rounded  # [S1]
        else:
            return None  # [E3]
        if not stop_valid:  # [E3] [S1]
            return None

        snapshot = supertrend_snapshot(current, previous)
        snapshot["ema_seed"] = "sma"
        preceding_ema = None if previous.ema is None else Price(previous.ema, ctx.round_price(previous.ema))
        record_prices(snapshot, "ema", ema_price, preceding_ema)
        record_prices(snapshot, quote_name, quote, Price(preceding_quote, ctx.round_price(preceding_quote)))
        return Open(  # [E3]
            direction=current.direction,
            stop=stop.value,  # [S1]
            target=None,  # [X1]
            indicators=snapshot,
            size_factor=self.size_factor,  # [P1]
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
