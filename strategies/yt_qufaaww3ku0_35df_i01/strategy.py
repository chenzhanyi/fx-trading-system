"""箱體支撐與阻力拒絕波段策略。"""

from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr, donchian


DEFAULTS = {
    "box_lookback": 24,
    "band_fraction": 0.15,
    "min_visits": 4,
    "close_fraction": 0.25,
    "wick_ratio": 2.0,
    "atr_period": 14,
    "stop_atr": 1.0,
    "target_atr": 0.20,
}

RANGES = {
    "box_lookback": (16, 48),
    "band_fraction": (0.10, 0.20),
    "min_visits": (4, 8),
    "close_fraction": (0.15, 0.35),
    "wick_ratio": (1.0, 3.0),
    "atr_period": (7, 28),
    "stop_atr": (0.50, 1.50),
    "target_atr": (0.10, 0.40),
}

INTEGER_PARAMS = ("box_lookback", "min_visits", "atr_period")

OHLC_COLUMNS = {
    "opening": ("bid_open", "ask_open"),
    "high": ("bid_high", "ask_high"),
    "low": ("bid_low", "ask_low"),
    "close": ("bid_close", "ask_close"),
}
QUOTE_COLUMNS = tuple(column for pair in OHLC_COLUMNS.values() for column in pair)


def box_levels(high, low, lookback, fraction):
    # [D2] 傳入訊號根之前的窗口，取極值時保留原始精度。
    upper, lower = donchian(high, low, lookback)
    box_high, box_low = float(upper[-1]), float(lower[-1])
    height = box_high - box_low
    return {
        "box_low": box_low,
        "box_high": box_high,
        "box_height": height,
        "support_upper": box_low + height * fraction,
        "resistance_lower": box_high - height * fraction,
    }


def alternating_visits(high_r, low_r, support_r, resistance_r):
    # [D3] 異或留下單側觸及。連續同側只計入第一次。
    support = low_r <= support_r
    resistance = high_r >= resistance_r
    single_side = support[support ^ resistance]
    if len(single_side) == 0:
        return 0
    return 1 + int(np.count_nonzero(single_side[1:] != single_side[:-1]))


def candle_values(mid, offset, wick_ratio):
    # [D4] 先以原值計算實體、全長及影線。
    opening, high, low, close = (float(mid[field][offset]) for field in OHLC_COLUMNS)
    length = high - low
    body = abs(close - opening)
    return {
        "mid_open": opening,
        "mid_high": high,
        "mid_low": low,
        "mid_close": close,
        "candle_length": length,
        "body": body,
        "lower_wick": min(opening, close) - low,
        "upper_wick": high - max(opening, close),
        "required_wick": body * wick_ratio,
    }


def close_fractions(candle):
    length = candle["candle_length"]
    close = candle["mid_close"]
    return {
        "fraction_from_high": (candle["mid_high"] - close) / length,  # [E3]
        "fraction_from_low": (close - candle["mid_low"]) / length,  # [E4]
    }


def order_levels(direction, box, candle, volatility, params):
    stop_buffer = volatility * params["stop_atr"]  # [S3]
    target_buffer = volatility * params["target_atr"]  # [X3]
    if direction == "long":
        stop = min(box["box_low"], candle["mid_low"]) - stop_buffer  # [S1]
        target = box["resistance_lower"] - target_buffer  # [X1]
    else:
        stop = max(box["box_high"], candle["mid_high"]) + stop_buffer  # [S2]
        target = box["support_upper"] + target_buffer  # [X2]
    return {"stop": stop, "target": target}


def rounded(values, round_price):
    # [D1] 統一使用判定品種的取整方法。
    return {name: round_price(value) for name, value in values.items()}


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知策略參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (isinstance(value, (bool, np.bool_, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數字")
            if not lower <= value <= upper:
                raise ValueError(f"{name}={value} 不在允許範圍 {lower}–{upper} 內")
            if name in INTEGER_PARAMS:
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.params = values
        self.required_bars = max(values["box_lookback"], values["atr_period"]) + 1
        self.last_signal_time = None
        self.last_window_head = None
        self.last_rounded_window = None

    def rounded_box_window(self, times, high, low, round_price):
        # [D3] 重疊的已收盤 K 線沿用原先取整的高低價。
        overlap = 0
        if self.last_rounded_window is not None:
            last_time, previous_high_r, previous_low_r = self.last_rounded_window
            overlap = int(times.searchsorted(last_time, side="right"))
            if overlap and times[overlap - 1] != last_time:
                overlap = 0

        new_count = len(times) - overlap
        high_r = np.fromiter(map(round_price, high[overlap:]), dtype=float, count=new_count)
        low_r = np.fromiter(map(round_price, low[overlap:]), dtype=float, count=new_count)
        if overlap:
            high_r = np.concatenate((previous_high_r[-overlap:], high_r))
            low_r = np.concatenate((previous_low_r[-overlap:], low_r))
        self.last_rounded_window = (times[-1], high_r, low_r)
        return high_r, low_r

    def previous_values(self, mid, previous_time, prior_head, direction, quote, round_price):
        params = self.params
        prev = candle_values(mid, -2, params["wick_ratio"])
        prev["entry_quote"] = float(quote[-2])
        if round_price(prev["candle_length"]) > round_price(0):
            prev.update(close_fractions(prev))

        series = tuple(mid[field][:-1] for field in ("high", "low", "close"))
        if prior_head is not None and prior_head[0] == previous_time:
            # 前一根的回看窗口只比目前可見的歷史多一根，取自上次已收盤窗口。
            series = tuple(np.concatenate(([head], values))
                           for head, values in zip(prior_head[1:], series))
        high, low, close = series

        period = params["atr_period"]
        if len(close) > period:
            prev["atr"] = atr(high, low, close, period)

        previous_visits = None
        lookback = params["box_lookback"]
        if len(close) > lookback:
            window = slice(-lookback - 1, -1)
            box = box_levels(high[window], low[window], lookback, params["band_fraction"])
            prev.update(box)
            # [D3] 前一根的交替次數也使用當時的帶緣，供核對。
            high_r, low_r = (
                np.fromiter(map(round_price, values[window]), dtype=float, count=lookback)
                for values in (high, low)
            )
            previous_visits = alternating_visits(
                high_r, low_r, round_price(box["support_upper"]), round_price(box["resistance_lower"])
            )
            if "atr" in prev:
                prev.update(order_levels(direction, box, prev, prev["atr"], params))
        return prev, previous_visits

    def on_bar(self, ctx):
        # [D1] 固定在 EURUSD 的 H4 收盤判定。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H4":
            return None
        if ctx.now == self.last_signal_time:  # [E5]
            return None

        bars = ctx.bars("H4", self.required_bars)
        if len(bars) < self.required_bars or any(name not in bars.columns for name in QUOTE_COLUMNS):  # [F2]
            return None
        quotes = {name: bars[name].to_numpy(dtype=float, na_value=np.nan) for name in QUOTE_COLUMNS}
        if not all(np.isfinite(values).all() for values in quotes.values()):  # [F2]
            return None
        # [D1] 中間價分別取對應買賣價的平均。
        mid = {field: (quotes[bid] + quotes[ask]) * 0.5 for field, (bid, ask) in OHLC_COLUMNS.items()}
        high, low, close = (mid[field] for field in ("high", "low", "close"))
        times = bars["close_time"].to_numpy()
        prior_head = self.last_window_head
        self.last_window_head = (times[-1], high[0], low[0], close[0])

        # [F2] [S3] [X3] 持倉沿用開倉時的價位，由引擎逐根 M1 判定價格出場。
        if ctx.position is not None:
            return None

        params = self.params
        round_price = ctx.round_price
        zero_r = round_price(0)
        volatility = atr(high, low, close, params["atr_period"])  # [D5]
        volatility_r = round_price(volatility)
        if volatility_r <= zero_r:  # [F2]
            return None

        lookback = params["box_lookback"]
        window = slice(-lookback - 1, -1)
        high_window, low_window = high[window], low[window]
        box = box_levels(high_window, low_window, lookback, params["band_fraction"])
        box_r = rounded(box, round_price)
        if (box_r["box_low"] >= box_r["box_high"]
                or box_r["support_upper"] >= box_r["resistance_lower"]):  # [D2]
            return None

        # [D3] 當期帶緣可能改變，因此用當期帶緣向量化比較整個箱體窗口。
        high_window_r, low_window_r = self.rounded_box_window(times[window], high_window, low_window, round_price)
        visits = alternating_visits(high_window_r, low_window_r, box_r["support_upper"], box_r["resistance_lower"])
        if visits < params["min_visits"]:  # [F1]
            return None

        candle = candle_values(mid, -1, params["wick_ratio"])
        candle_r = rounded(candle, round_price)
        if candle_r["candle_length"] <= zero_r:  # [E3] [E4]
            return None
        if not box_r["box_low"] <= candle_r["mid_close"] <= box_r["box_high"]:  # [E3] [E4]
            return None

        fractions = close_fractions(candle)
        fractions_r = rounded(fractions, round_price)
        fraction_limit = params["close_fraction"]
        fraction_limit_r = round_price(fraction_limit)
        # [E1] [E3] 收在高端的支撐拒絕。
        if (candle_r["mid_low"] <= box_r["support_upper"]
                and candle_r["lower_wick"] > zero_r
                and candle_r["lower_wick"] >= candle_r["required_wick"]
                and fractions_r["fraction_from_high"] <= fraction_limit_r):
            direction, quote = "long", quotes["ask_close"]
        # [E2] [E4] 收在低端的阻力拒絕。兩端比例之和為一，兩方向互斥。
        elif (candle_r["mid_high"] >= box_r["resistance_lower"]
                and candle_r["upper_wick"] > zero_r
                and candle_r["upper_wick"] >= candle_r["required_wick"]
                and fractions_r["fraction_from_low"] <= fraction_limit_r):
            direction, quote = "short", quotes["bid_close"]
        else:
            return None

        order = order_levels(direction, box, candle, volatility, params)
        order_r = rounded(order, round_price)
        entry_quote = float(quote[-1])
        entry_quote_r = round_price(entry_quote)
        # [F3] 用訊號根同側入場報價核對兩個價位的嚴格順序。
        if direction == "long":
            if not order_r["stop"] < entry_quote_r < order_r["target"]:
                return None
        elif not order_r["target"] < entry_quote_r < order_r["stop"]:
            return None

        current = {**box, **candle, **fractions, **order, "atr": volatility,
                   "entry_quote": entry_quote, "close_fraction_limit": fraction_limit, "zero": 0}
        current_r = {**box_r, **candle_r, **fractions_r, **order_r, "atr": volatility_r,
                     "entry_quote": entry_quote_r, "close_fraction_limit": fraction_limit_r, "zero": zero_r}
        prev, previous_visits = self.previous_values(mid, times[-2], prior_head, direction, quote, round_price)
        snapshot = {**current, **{f"{name}_r": value for name, value in current_r.items()}}
        snapshot.update({f"{name}_prev": value for name, value in prev.items()})
        snapshot.update({f"{name}_prev_r": value for name, value in rounded(prev, round_price).items()})
        if previous_visits is not None:
            snapshot["visits_prev"] = previous_visits
        snapshot.update({
            "atr_method": "sma",
            "bar_count": len(bars),
            "required_bars": self.required_bars,
            "visits": visits,
            "min_visits": params["min_visits"],
            "box_window": {
                "mid_high": high_window.tolist(), "mid_high_r": high_window_r.tolist(),
                "mid_low": low_window.tolist(), "mid_low_r": low_window_r.tolist(),
            },
        })

        # [E5] 引擎在首根可用 M1 開盤執行，指令保留止損與止盈原價。
        # [P1] 用平台基礎倉位全額。
        instruction = Open(direction, stop=order["stop"], target=order["target"], indicators=snapshot, size_factor=1)
        self.last_signal_time = ctx.now
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
