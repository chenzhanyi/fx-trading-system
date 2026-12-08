"""雙均線與支阻轉換位吞沒回調。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import sma


DEFAULTS = {
    "fast": 20,
    "slow": 200,
    "atr_period": 14,
    "swing_span": 2,
    "swing_lookback": 50,
    "overlap_atr": 0.5,
    "atr_buffer": 1,
    "reward_multiple": 2,
}

# 參數表各項均為固定值，上下限相同。
RANGES = {
    "fast": (20, 20),
    "slow": (200, 200),
    "atr_period": (14, 14),
    "swing_span": (2, 2),
    "swing_lookback": (50, 50),
    "overlap_atr": (0.5, 0.5),
    "atr_buffer": (1, 1),
    "reward_multiple": (2, 2),
}


@dataclass(frozen=True)
class Pivot:
    index: int
    time: np.datetime64
    confirmation_time: np.datetime64
    price: float
    price_r: float
    neighbors: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class Conversion:
    pivot: Pivot
    time: np.datetime64
    close: float
    close_r: float


def lower_bound(keys, key):
    left, right = 0, len(keys)
    while left < right:
        middle = (left + right) // 2
        if keys[middle] < key:
            left = middle + 1
        else:
            right = middle
    return left


def record_pair(snapshot, name, raw, rounded):
    snapshot[name] = raw[-1]
    snapshot[f"{name}_r"] = rounded[-1]
    snapshot[f"{name}_prev"] = raw[-2]
    snapshot[f"{name}_prev_r"] = rounded[-2]


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or not lower <= value <= upper):
                raise ValueError(f"{name} 固定為 {lower}，收到 {value!r}")
            values[name] = lower

        self.params = values
        self.history_size = max(values["slow"], values["fast"] + 1,
                                values["atr_period"] + 1, values["swing_lookback"] + 2)
        self.last_close_time = None
        self.atr_first_close_time = None
        self.atr_run_start_time = None
        self.atr_seed_close_time = None
        self.atr_previous_close = None
        self.atr_seed_ranges = []
        self.atr_previous_range = None
        self.atr_current_range = None
        self.atr_previous = None
        self.atr_current = None
        self.structure_index = -1
        self.swing_times = []
        self.swing_prices = {1: [], -1: []}
        self.last_missing_swing_price = {1: None, -1: None}
        self.pending_keys = {1: [], -1: []}
        self.pending_pivots = {1: {}, -1: {}}
        self.conversions = {1: [], -1: []}

    def advance_atr(self, time, high, low, close):
        # [D3] 首次可取的歷史和後續新根共用同一遞迴序列。
        self.atr_previous = self.atr_current
        self.atr_previous_range = self.atr_current_range
        if not (isfinite(high) and isfinite(low) and isfinite(close)):
            # [D3] 缺值中斷序列，下一根完整 H1 的 TR 從高低差起算。
            self.atr_run_start_time = None
            self.atr_seed_close_time = None
            self.atr_previous_close = None
            self.atr_seed_ranges.clear()
            self.atr_current_range = None
            self.atr_current = None
            return

        true_range = high - low
        if self.atr_previous_close is None:
            self.atr_run_start_time = time
        else:
            true_range = max(true_range, abs(high - self.atr_previous_close),
                             abs(low - self.atr_previous_close))
        self.atr_previous_close = close
        self.atr_current_range = true_range

        # [D3] 首值為前 atr_period 個有效 TR 的平均，之後用規則指定的遞迴式。
        period = self.params["atr_period"]
        if self.atr_current is None:
            self.atr_seed_ranges.append(true_range)
            if len(self.atr_seed_ranges) == period:
                self.atr_current = float(np.mean(self.atr_seed_ranges))
                self.atr_seed_close_time = time
                self.atr_seed_ranges.clear()
        else:
            self.atr_current = (self.atr_current * (period - 1) + true_range) / period

    def advance_structure(self, ctx, time, high, low, close):
        # [D4] 每次只處理新進辨識窗的一根。前高與前低各自保存最近的比較根。
        span = self.params["swing_span"]
        width = 2 * span + 1
        self.structure_index += 1
        index = self.structure_index
        expired = index - self.params["swing_lookback"] + span
        self.swing_times.append(time)
        if len(self.swing_times) > width:
            self.swing_times.pop(0)
        close_r = ctx.round_price(close) if isfinite(close) else None

        for sign, price in ((1, high), (-1, low)):
            keys = self.pending_keys[sign]
            pending = self.pending_pivots[sign]
            conversions = self.conversions[sign]
            prices = self.swing_prices[sign]
            price_r = ctx.round_price(price) if isfinite(price) else float("nan")
            prices.append((price, price_r))
            if len(prices) > width:
                prices.pop(0)
            if not isfinite(price):
                self.last_missing_swing_price[sign] = index  # [D1]

            # [D4] 候選根左側最早的比較根滑出視窗時，候選及其轉換都到期。
            expired_pivot = pending.pop(expired, None)
            if expired_pivot is not None:
                key = (-sign * expired_pivot.price_r, expired)
                keys.pop(lower_bound(keys, key))
            while conversions and conversions[-1].pivot.index <= expired:
                conversions.pop()

            # [D5] 從已確認的候選中移除首次越價者。同根取候選時點最近者。
            if close_r is not None:
                newest = None
                while keys and keys[-1][0] > -sign * close_r:
                    pivot = pending.pop(keys.pop()[1])
                    if newest is None or pivot.index > newest.index:
                        newest = pivot
                if newest is not None:
                    # 較早的轉換若也較早到期，以後便不會再被選中。
                    while conversions and conversions[-1].pivot.index <= newest.index:
                        conversions.pop()
                    conversions.append(Conversion(newest, time, close, close_r))

            # [D4] [D5] 先處理轉換才確認擺點，確認根的收盤不計入突破。
            if len(prices) == width:
                pivot_price, pivot_r = prices[span]
                neighbors = tuple(prices[:span] + prices[span + 1:])
                if all(sign * pivot_r > sign * neighbor_r for _, neighbor_r in neighbors):
                    center = index - span
                    pivot = Pivot(center, self.swing_times[span], time, pivot_price,
                                  pivot_r, neighbors)
                    key = (-sign * pivot_r, center)
                    keys.insert(lower_bound(keys, key), key)
                    pending[center] = pivot

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":  # [D1]
            return None
        bars = ctx.bars("H1", self.history_size)
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        signal_time = times[-1]
        first = 0
        if self.last_close_time is None:
            self.atr_first_close_time = times[0]  # [D3]
        else:
            first = times.searchsorted(self.last_close_time, side="right")
        if first == len(times):
            return None

        # [D1] 以原始買賣價計算中間價。多取新根之前兩根供辨識窗使用。
        start = max(0, first - 2)
        tail = slice(start, None)
        bid_close = bars["bid_close"].to_numpy(dtype=float)
        ask_close = bars["ask_close"].to_numpy(dtype=float)
        mids = {field: (bars[f"bid_{field}"].to_numpy(dtype=float)[tail]
                        + bars[f"ask_{field}"].to_numpy(dtype=float)[tail]) / 2
                for field in ("high", "low")}
        highs, lows = mids["high"], mids["low"]
        closes = (bid_close[tail] + ask_close[tail]) / 2
        for i in range(first - start, len(closes)):
            self.advance_atr(times[start + i], float(highs[i]), float(lows[i]),
                             float(closes[i]))  # [D3]
            if i >= 2:  # [D4] [D5] 辨識窗末根在當前收盤之前兩根。
                j = i - 2
                self.advance_structure(ctx, times[start + j], float(highs[j]),
                                       float(lows[j]), float(closes[j]))
        self.last_close_time = signal_time

        if signal_time != ctx.now.to_datetime64():  # [D1] 訊號根須在本次判定時刻收盤。
            return None
        # [D1] [E5] [S2] [X2] 持倉交由隨單提交的固定止損和止盈管理。
        if ctx.position is not None or len(times) < self.history_size:
            return None
        atr = self.atr_current
        if atr is None or not isfinite(atr):
            return None

        bid_open = bars["bid_open"].to_numpy(dtype=float)[-2:]
        ask_open = bars["ask_open"].to_numpy(dtype=float)[-2:]
        body_opens = tuple(float(value) for value in (bid_open + ask_open) / 2)
        body_closes = tuple(float(value) for value in closes[-2:])
        highs_pair = tuple(float(value) for value in highs[-2:])
        lows_pair = tuple(float(value) for value in lows[-2:])
        if not all(isfinite(value) for value in body_opens + body_closes + highs_pair + lows_pair):
            return None  # [D1]

        # [E3] [E4] 兩端可各自觸及，至少一端須嚴格超出。
        round_price = ctx.round_price
        opens_r = tuple(map(round_price, body_opens))
        closes_r = tuple(map(round_price, body_closes))
        prev_open_r, open_r = opens_r
        prev_close_r, close_r = closes_r
        if (prev_close_r < prev_open_r and close_r > open_r
                and open_r <= prev_close_r and close_r >= prev_open_r
                and (open_r < prev_close_r or close_r > prev_open_r)):
            direction, sign = "long", 1
        elif (prev_close_r > prev_open_r and close_r < open_r
              and open_r >= prev_close_r and close_r <= prev_open_r
              and (open_r > prev_close_r or close_r < prev_open_r)):
            direction, sign = "short", -1
        else:
            return None

        # [D1] [D4] [D5] [E1] 只使用該方向窗內最近的有效轉換位。
        p = self.params
        window_start = self.structure_index - p["swing_lookback"] + 1
        missing = self.last_missing_swing_price[sign]
        if (missing is not None and missing >= window_start) or not self.conversions[sign]:
            return None
        conversion = self.conversions[sign][-1]
        pivot = conversion.pivot

        # [D2] [F1] 短均線須有兩根的值，長均線只用訊號根的值。
        slow, fast = p["slow"], p["fast"]
        mean_input = max(slow, fast + 1)
        mid_history = (bid_close[-mean_input:] + ask_close[-mean_input:]) / 2
        if not np.isfinite(mid_history).all():  # [D1]
            return None
        fast_pair = tuple(float(value) for value in sma(mid_history[-fast - 1:], fast)[-2:])
        slow_now = float(sma(mid_history[-slow:], slow)[-1])
        fast_r = tuple(map(round_price, fast_pair))
        slow_r = round_price(slow_now)
        if not (sign * close_r > sign * fast_r[-1] and sign * close_r > sign * slow_r):
            return None

        # [E2] 先檢查訊號根，再檢查前一根，各用同根的均線及 ATR。
        highs_r = tuple(map(round_price, highs_pair))
        lows_r = tuple(map(round_price, lows_pair))
        atr_pair = (self.atr_previous, atr)
        tested_bounds = {}
        for bar, suffix in ((-1, ""), (-2, "_prev")):
            bar_atr = atr_pair[bar]
            if bar_atr is None or not isfinite(bar_atr):
                continue
            distance = p["overlap_atr"] * bar_atr
            lower = pivot.price - distance
            upper = pivot.price + distance
            lower_r, upper_r = round_price(lower), round_price(upper)
            tested_bounds[f"overlap_lower{suffix}"] = lower
            tested_bounds[f"overlap_lower{suffix}_r"] = lower_r
            tested_bounds[f"overlap_upper{suffix}"] = upper
            tested_bounds[f"overlap_upper{suffix}_r"] = upper_r

            if (lows_r[bar] <= min(fast_r[bar], pivot.price_r)
                    and highs_r[bar] >= max(fast_r[bar], pivot.price_r)
                    and lower_r <= fast_r[bar] <= upper_r):
                break
        else:
            return None

        # [D1] [S1] [S2] 以原值計算極值和保護價格。
        buffer = p["atr_buffer"] * atr
        if sign == 1:
            pullback_price = min(lows_pair)
            stop = min(pivot.price, pullback_price) - buffer
            reference = float(ask_close[-1])  # [X2] 多單以訊號根收盤賣價為參考。
        else:
            pullback_price = max(highs_pair)
            stop = max(pivot.price, pullback_price) + buffer
            reference = float(bid_close[-1])  # [X2] 空單以訊號根收盤買價為參考。

        # [X1] [X2] 風險距離為正才提交固定止盈。
        risk = sign * (reference - stop)
        if not isfinite(risk) or risk <= 0:
            return None
        target = reference + sign * p["reward_multiple"] * risk
        if not isfinite(target) or not isfinite(stop):
            return None  # [D1]

        snapshot = {
            "atr": atr,
            "atr_prev": self.atr_previous,
            "atr_method": "wilder",
            "atr_seed": "sma_of_initial_true_ranges",
            "atr_reset": "restart_at_next_complete_hlc",
            "atr_first_close_time": str(self.atr_first_close_time),
            "atr_run_start_time": str(self.atr_run_start_time),
            "atr_seed_close_time": str(self.atr_seed_close_time),
            "true_range": self.atr_current_range,
            "true_range_prev": self.atr_previous_range,
            "slow": slow_now,
            "slow_r": slow_r,
            "key_price": pivot.price,
            "key_price_r": pivot.price_r,
            "pivot_close_time": str(pivot.time),
            "pivot_confirmation_time": str(pivot.confirmation_time),
            "conversion_time": str(conversion.time),
            "conversion_close": conversion.close,
            "conversion_close_r": conversion.close_r,
            "touch_bar": "signal" if bar == -1 else "previous",
            "pullback_price": pullback_price,
            "entry_reference": reference,
            "risk_distance": risk,
            "stop": stop,
            "target": target,
            **tested_bounds,
        }
        record_pair(snapshot, "mid_open", body_opens, opens_r)
        record_pair(snapshot, "close", body_closes, closes_r)
        record_pair(snapshot, "high", highs_pair, highs_r)
        record_pair(snapshot, "low", lows_pair, lows_r)
        record_pair(snapshot, "fast", fast_pair, fast_r)
        for number, (price, price_r) in enumerate(pivot.neighbors, start=1):
            snapshot[f"pivot_neighbor_{number}"] = price
            snapshot[f"pivot_neighbor_{number}_r"] = price_r

        # [E5] [P1] 由引擎在第一根可執行的 M1 開盤使用全額基礎倉位。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
