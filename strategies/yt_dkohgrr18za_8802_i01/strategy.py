"""趨勢線動量突破策略（分批離場）。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import atr_series


DEFAULTS = {
    "zone_bars": 20,
    "pivot_side": 2,
    "atr_period": 14,
    "body_large": 1.5,
    "body_medium": 0.75,
    "medium_count": 2,
    "wick_limit": 0.25,
    "ema_fast": 9,
    "ema_slow": 21,
    "stop_buffer": 1,
    "target_r": 3.0,
    "partial_fraction": 0.5,
    "lot_step": 0.01,
    "min_lot": 0.01,
    "entry_fraction": 1.0,
}
RANGES = {'zone_bars': (16, 28), 'pivot_side': (1, 3), 'atr_period': (10, 20), 'body_large': (1.25, 2.0), 'body_medium': (0.6, 1.0), 'medium_count': (2, 4), 'wick_limit': (0.15, 0.35), 'ema_fast': (7, 12), 'ema_slow': (17, 28), 'stop_buffer': (1, 3), 'target_r': (2.5, 3.5), 'partial_fraction': (0.4, 0.6), 'entry_fraction': (0.75, 1.0)}

PRICE_PER_POINT = float("0.0001")


def midpoint(bars, field, start=0):
    # [D1]
    bid = bars[f"bid_{field}"].to_numpy(dtype=float, na_value=np.nan)
    ask = bars[f"ask_{field}"].to_numpy(dtype=float, na_value=np.nan)
    return (bid[start:] + ask[start:]) / 2


def rounded_price(ctx, value):
    # [D1] 缺值保留為 NaN，讓依賴該值的比較失敗。
    return ctx.round_price(float(value)) if math.isfinite(value) else math.nan


def rounded_prices(ctx, values):
    return np.fromiter((rounded_price(ctx, value) for value in values), float, count=len(values))


def snapshot_number(value):
    return float(value) if math.isfinite(value) else None


def advance_pivots(window, pivots, index, side, value, value_r, sign):
    # [D2] [D3] 只確認右側已齊備的候選根。窗口末端為訊號根的前一根。
    if len(window) == 2 * side + 1:
        center = window[side]
        neighbors = window[:side] + window[side + 1:]
        if all(sign * center[1] > sign * neighbor[1] for neighbor in neighbors):
            pivots.append((index - side - 1, center, neighbors))
            del pivots[:-2]
        del window[0]
    window.append((float(value), value_r))


def pivot_snapshot(pivots):
    return [
        {
            "index": index,
            "price": price,
            "price_r": price_r,
            "neighbors": [value for value, _ in neighbors],
            "neighbors_r": [value_r for _, value_r in neighbors],
        }
        for index, (price, price_r), neighbors in pivots
    ]


def trendline(indices, pivots):
    # [D2] [D3] 以原值連線，再按已收盤根的序號延伸。
    (first, (price, _), _), (last, (last_price, _), _) = pivots
    slope = (last_price - price) / (last - first)
    return price + slope * (indices - first)


def decimal_ratio(value):
    """將手數及比例的十進制表示轉成精確的整數比。"""
    mantissa, _, exponent = str(value).lower().partition("e")
    whole, _, fractional = mantissa.partition(".")
    scale = len(fractional) - int(exponent or "0")
    coefficient = int(whole + fractional)
    base = int("10")
    return coefficient * base ** max(-scale, 0), base ** max(scale, 0)


class EmaState:
    def __init__(self, period):
        self.period = period
        self.alpha = 2 / (period + 1)
        self.seed_prices = []
        self.value = math.nan
        self.previous = math.nan

    def push(self, price):
        # [D5] [D6] 相鄰根的值分開保留。缺值中斷遞推並重置種子。
        self.previous = self.value
        if not math.isfinite(price):
            self.value = math.nan
            self.seed_prices.clear()
        elif math.isfinite(self.value):
            self.value += self.alpha * (price - self.value)
        else:
            self.seed_prices.append(price)
            if len(self.seed_prices) == self.period:
                self.value = float(np.mean(self.seed_prices))
                self.seed_prices.clear()


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        integer_types = (int, np.integer)
        real_types = integer_types + (float, np.floating)
        nonnumeric_types = (bool, np.bool_, np.timedelta64)
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in RANGES:
                default = DEFAULTS[name]
                if isinstance(default, bool):
                    valid = value is default
                else:
                    valid = (
                        isinstance(value, real_types)
                        and not isinstance(value, nonnumeric_types)
                        and value == default
                    )
                if not valid:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            allowed_types = integer_types if integer_range else real_types
            if isinstance(value, nonnumeric_types) or not isinstance(value, allowed_types):
                expected = "整數" if integer_range else "數值"
                raise ValueError(f"{name} 必須是{expected}")
            if isinstance(value, (np.integer, np.floating)):
                value = value.item()
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            self.params[name] = int(value) if integer_range else float(value)

        self.atr_lookback = self.params["atr_period"] + self.params["medium_count"] + 1
        self.m15_lookback = max(
            self.params["zone_bars"] + 1, self.atr_lookback, self.params["ema_slow"]
        )
        self.last_m15_time = None
        self.m15_index = -1
        self.high_window = []
        self.low_window = []
        self.upper_pivots = []
        self.lower_pivots = []
        self.fast_ema = EmaState(self.params["ema_fast"])
        self.slow_ema = EmaState(self.params["ema_slow"])

        self.entry_time = None
        self.initial_stop = None
        self.first_target = None
        self.first_target_r = None
        self.target_touched = False
        self.touch_indicators = None
        self.partial_request_lots = None
        self.partial_time = None

        self.fraction_ratio = decimal_ratio(self.params["partial_fraction"])
        self.step_ratio = decimal_ratio(self.params["lot_step"])
        self.min_lot_ratio = decimal_ratio(self.params["min_lot"])

    def collect_m15(self, ctx):
        # [D1] [D3] [D6] 平時只查看最新收盤時刻，更新時再取規則所需窗口。
        if self.last_m15_time is None:
            bars = ctx.bars("M15", self.m15_lookback)
        else:
            bars = ctx.bars("M15", 1)
        if len(bars) == 0:
            return None

        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if times[-1] == self.last_m15_time:
            return None
        if self.last_m15_time is None:
            start = 0
            ema_start = max(0, len(times) - self.params["ema_slow"])
        else:
            bars = ctx.bars("M15", self.m15_lookback)
            times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
            start = times.searchsorted(self.last_m15_time, side="right")
            ema_start = 0

        high, low, close = (midpoint(bars, field, start) for field in ("high", "low", "close"))
        side = self.params["pivot_side"]
        for offset in range(len(close)):
            self.m15_index += 1
            advance_pivots(
                self.high_window, self.upper_pivots, self.m15_index, side,
                high[offset], rounded_price(ctx, high[offset]), 1,
            )
            advance_pivots(
                self.low_window, self.lower_pivots, self.m15_index, side,
                low[offset], rounded_price(ctx, low[offset]), -1,
            )
            if offset >= ema_start:
                self.fast_ema.push(float(close[offset]))
                self.slow_ema.push(float(close[offset]))

        self.last_m15_time = times[-1]
        return bars

    def momentum(self, ctx, direction, bars):
        # [D4] 取受檢各根之前的 ATR。方向比較取整，距離及比值保留原值。
        p = self.params
        count = p["medium_count"]
        lookback = self.atr_lookback
        high, low, close = (midpoint(bars, field, -lookback) for field in ("high", "low", "close"))
        atr = atr_series(
            high[:-1], low[:-1], close[:-1],
            p["atr_period"], method="sma",
        )[-count:]
        open_px = midpoint(bars, "open", -count)
        close_px = close[-count:]
        high_px, low_px = high[-count:], low[-count:]
        open_r, close_r = (rounded_prices(ctx, values) for values in (open_px, close_px))
        bar_range = high_px - low_px
        body = np.abs(close_px - open_px)
        if direction == "long":
            moves_with_breakout = close_r > open_r
            wick = high_px - close_px
        else:
            moves_with_breakout = close_r < open_r
            wick = close_px - low_px

        wick_ratio, body_ratio = np.full(count, np.nan), np.full(count, np.nan)
        np.divide(wick, bar_range, out=wick_ratio, where=bar_range > 0)
        np.divide(body, atr, out=body_ratio, where=atr > 0)
        valid = moves_with_breakout & (wick_ratio <= p["wick_limit"])
        large = body_ratio >= p["body_large"]
        single = bool(valid[-1] and large[-1])
        if not single and not np.all(valid & (body_ratio >= p["body_medium"]) & ~large):
            return None

        indicators = {
            "atr_method": "sma_previous_tr",
            "momentum": "single" if single else "consecutive",
            "wick_limit": p["wick_limit"],
            "body_medium": p["body_medium"],
            "body_large": p["body_large"],
        }
        for suffix, offset in (("", -1), ("_prev", -2)):
            for name, series in (
                ("mid_open", open_px), ("mid_high", high_px), ("mid_low", low_px),
                ("atr", atr), ("bar_range", bar_range), ("body", body), ("wick", wick),
                ("wick_ratio", wick_ratio), ("body_ratio", body_ratio),
            ):
                indicators[name + suffix] = snapshot_number(series[offset])
            indicators[f"mid_open{suffix}_r"] = snapshot_number(open_r[offset])
        return indicators

    def entry_signal(self, ctx, bars):
        p = self.params
        # [D2] [D3] 最早的轉折連同左側根都須落在訊號根之前的窗口。
        oldest = self.m15_index - p["zone_bars"] + p["pivot_side"]
        if len(bars) < p["zone_bars"] + 1 or any(
            len(pivots) < 2 or pivots[0][0] < oldest
            for pivots in (self.upper_pivots, self.lower_pivots)
        ):
            return None

        first = max(self.upper_pivots[0][0], self.lower_pivots[0][0])
        indices = np.arange(first, self.m15_index + 1)
        upper = trendline(indices, self.upper_pivots)
        lower = trendline(indices, self.lower_pivots)
        close_last_two = midpoint(bars, "close", -2)
        ends = tuple(rounded_prices(ctx, series) for series in (close_last_two, upper[-2:], lower[-2:]))
        close_end, upper_end, lower_end = ends
        if not upper_end[-1] > lower_end[-1]:  # [D3]
            return None

        if close_end[-2] <= upper_end[-2] and close_end[-1] > upper_end[-1]:  # [E3]
            direction = "long"
        elif close_end[-2] >= lower_end[-2] and close_end[-1] < lower_end[-1]:  # [E4]
            direction = "short"
        else:
            return None

        levels = midpoint(bars, "close", -len(indices)), upper, lower
        close_r, upper_r, lower_r = rounded = tuple(
            np.concatenate((rounded_prices(ctx, series[:-2]), end))
            for series, end in zip(levels, ends)
        )
        if not np.all(  # [D3] t 之前的收盤須在區內，碰到線仍算有效。
            (upper_r[:-1] > lower_r[:-1])
            & (close_r[:-1] <= upper_r[:-1])
            & (close_r[:-1] >= lower_r[:-1])
        ):
            return None

        indicators = self.momentum(ctx, direction, bars)  # [D4] [E1]
        if indicators is None:
            return None

        # [S1] [S2] [X3] 以原線值算止損，只附止損的市價單。
        buffer = p["stop_buffer"] * PRICE_PER_POINT
        stop = upper[-1] - buffer if direction == "long" else lower[-1] + buffer
        indicators["initial_stop"] = float(stop)
        indicators["upper_pivots"] = pivot_snapshot(self.upper_pivots)
        indicators["lower_pivots"] = pivot_snapshot(self.lower_pivots)
        indicators["zone"] = {"first_index": first}
        for name, series, series_r in zip(("close", "upper", "lower"), levels, rounded):
            indicators[name] = float(series[-1])
            indicators[f"{name}_r"] = float(series_r[-1])
            indicators[f"{name}_prev"] = float(series[-2])
            indicators[f"{name}_prev_r"] = float(series_r[-2])
            indicators["zone"][name] = series[:-2].tolist()
            indicators["zone"][f"{name}_r"] = series_r[:-2].tolist()

        # [E1] [P1]
        return Open(direction, stop=float(stop), size_factor=p["entry_fraction"], indicators=indicators)

    def track_position(self, position, ctx):
        # [S4] [X3] 換倉或空倉時清理原持倉的管理狀態。
        self.entry_time = position.entry_time if position is not None else None
        self.target_touched = False
        self.touch_indicators = None
        self.partial_request_lots = None
        self.partial_time = None
        self.initial_stop = None
        self.first_target = None
        self.first_target_r = None
        if position is not None:
            # [X1] [X3] 以實際入場成交價和初始止損固定第一目標。
            self.initial_stop = position.stop
            risk = abs(position.entry_price - self.initial_stop)
            distance = risk * self.params["target_r"]
            sign = 1 if position.direction == "long" else -1
            self.first_target = position.entry_price + sign * distance
            self.first_target_r = ctx.round_price(self.first_target)

    def target_exit(self, ctx, position):
        # [X3] 已觸價的部分平倉持續重發，無須重新觸價。
        if self.partial_request_lots is not None:
            return Close("第一目標分批平倉", indicators=self.touch_indicators,
                         fraction=self.params["partial_fraction"])
        if self.target_touched:
            return None

        bars = ctx.bars("M1", 1)
        if len(bars) == 0:
            return None
        close_time = bars["close_time"].to_numpy(dtype="datetime64[ns]")[-1]
        open_time = bars["open_time"].to_numpy(dtype="datetime64[ns]")[-1]
        if close_time != ctx.now.to_datetime64() or open_time < position.entry_time.to_datetime64():
            return None

        # [X1] [X3] 多單看買價高，空單看賣價低，觸及取整後的目標即成立。
        long_position = position.direction == "long"
        quote_key = "bid_high" if long_position else "ask_low"
        quote = float(bars[quote_key].to_numpy(dtype=float, na_value=np.nan)[-1])
        quote_r = rounded_price(ctx, quote)
        touched = quote_r >= self.first_target_r if long_position else quote_r <= self.first_target_r
        if not touched:
            return None
        self.target_touched = True

        # [X3] 以精確的十進制整數比按步長向下取整，再比較最小手數。
        lots_num, lots_den = decimal_ratio(position.lots)
        fraction_num, fraction_den = self.fraction_ratio
        step_num, step_den = self.step_ratio
        min_num, min_den = self.min_lot_ratio
        steps = (lots_num * fraction_num * step_den) // (lots_den * fraction_den * step_num)
        below_minimum = steps * step_num * min_den < min_num * step_den
        indicators = {
            quote_key: quote,
            f"{quote_key}_r": quote_r,
            "first_target": self.first_target,
            "first_target_r": self.first_target_r,
            "trigger_open_time": str(open_time),
            "trigger_close_time": ctx.now.isoformat(),
            "entry_price": position.entry_price,
            "initial_stop": self.initial_stop,
            "initial_risk": abs(position.entry_price - self.initial_stop),
            "lots": position.lots,
            "planned_close_lots": steps * step_num / step_den,
            "lot_step": self.params["lot_step"],
            "min_lot": self.params["min_lot"],
            "partial_fraction": self.params["partial_fraction"],
        }
        if below_minimum:
            return Close("第一目標分批手數不足，全平", indicators=indicators)

        self.partial_request_lots = position.lots
        self.touch_indicators = indicators
        return Close("第一目標分批平倉", indicators=indicators,
                     fraction=self.params["partial_fraction"])

    def cross_exit(self, ctx, position):
        # [D6] [X2] [X4] 僅比較相鄰兩根的快慢線。兩根均已初始化才會成立。
        fast, slow = self.fast_ema.value, self.slow_ema.value
        fast_prev, slow_prev = self.fast_ema.previous, self.slow_ema.previous
        values = fast, slow, fast_prev, slow_prev
        if not all(math.isfinite(value) for value in values):
            return None
        fast_r, slow_r, fast_prev_r, slow_prev_r = (ctx.round_price(value) for value in values)
        if position.direction == "long":
            crossed = fast_prev_r >= slow_prev_r and fast_r < slow_r
        else:
            crossed = fast_prev_r <= slow_prev_r and fast_r > slow_r
        if crossed:
            indicators = {
                "fast": fast,
                "slow": slow,
                "fast_prev": fast_prev,
                "slow_prev": slow_prev,
                "fast_r": fast_r,
                "slow_r": slow_r,
                "fast_prev_r": fast_prev_r,
                "slow_prev_r": slow_prev_r,
                "ema_seed": "sma",
                "partial_time": self.partial_time.isoformat(),
            }
            return Close("尾倉反向 EMA 交叉", indicators=indicators)
        return None

    def on_bar(self, ctx):
        m15 = self.collect_m15(ctx)
        # [E2] [X4] 訊號只在與 M1 同時收盤的 M15 上判定。
        aligned = m15 is not None and self.last_m15_time == ctx.now.to_datetime64()
        position = ctx.position
        if position is None:
            if self.entry_time is not None:
                self.track_position(None, ctx)  # [S4]
            if aligned and ctx.order is None:  # [E2]
                return self.entry_signal(ctx, m15)
            return None

        if self.entry_time != position.entry_time:
            self.track_position(position, ctx)
        if self.partial_time is None:
            # [S4] [X3] 確認原持倉手數已減少，並使用引擎記錄的實際成交時間。
            if self.partial_request_lots is None or not 0 < position.lots < self.partial_request_lots:
                return self.target_exit(ctx, position)
            self.partial_time = position.partial_exits[-1].time

        # [S4] [X4] 交叉和平移止損同時適用時，先全平。
        if aligned and ctx.now > self.partial_time:
            instruction = self.cross_exit(ctx, position)
            if instruction is not None:
                return instruction
        # [S3] [S4] 使用成交原價，並用原值核對改單是否已生效。
        if position.stop != position.entry_price:
            return Modify(stop=position.entry_price)
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
