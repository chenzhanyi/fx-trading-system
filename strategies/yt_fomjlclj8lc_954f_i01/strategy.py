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
    "atr_buffer": 1.0,
    "reward_multiple": 2.0,
}
RANGES = {
    "fast": (15, 25),
    "slow": (160, 240),
    "atr_period": (10, 20),
    "swing_span": (1, 3),
    "swing_lookback": (40, 60),
    "overlap_atr": (0.25, 0.75),
    "atr_buffer": (0.75, 1.25),
    "reward_multiple": (1.5, 2.5),
}
INTEGER_PARAMS = ("fast", "slow", "atr_period", "swing_span", "swing_lookback")


@dataclass(frozen=True)
class Swing:
    index: int
    level: float
    level_r: float
    neighbor: float
    neighbor_r: float
    time: np.datetime64
    confirm_time: np.datetime64


@dataclass(frozen=True)
class Conversion:
    swing: Swing
    close: float
    close_r: float
    time: np.datetime64


def insertion_index(pending, key):
    """找出按有向價位及候選根序號排列的插入位置。"""
    left, right = 0, len(pending)
    while left < right:
        middle = (left + right) // 2
        if pending[middle][:2] < key:
            left = middle + 1
        else:
            right = middle
    return left


def rounded_price(price, round_price):
    return round_price(price) if isfinite(price) else np.nan


def touches_both(low_r, high_r, fast_r, level_r, lower_r, upper_r):
    # [E2] 同一根的高低涵蓋兩個價位，短線落在含端點的容差帶內。
    return (
        low_r <= min(fast_r, level_r)
        and high_r >= max(fast_r, level_r)
        and lower_r <= fast_r <= upper_r
    )


class Strategy:
    title = "雙均線與支阻轉換位吞沒回調"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if isinstance(value, (bool, np.bool_, np.timedelta64)):
                raise ValueError(f"{name} 必須為數字，收到 {value!r}")
            if name in INTEGER_PARAMS:
                if not isinstance(value, (int, np.integer)):
                    raise ValueError(f"{name} 必須為整數，收到 {value!r}")
            elif not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 必須為數字，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name}={value!r} 超出允許範圍 {lower}–{upper}")
            values[name] = int(value) if name in INTEGER_PARAMS else float(value)

        self.params = values
        self.lookback = max(
            values["slow"], values["fast"] + 1,
            values["atr_period"] + 1, values["swing_lookback"] + 2,
        )  # [D1] [D3]
        self.last_close_time = None
        self.atr_start_time = None
        self.atr_prev_close = None
        self.atr_seed_count = 0
        self.atr_seed_sum = 0.0
        self.atr = np.nan
        self.atr_prev = np.nan
        self.last_swing_time = None
        self.swing_index = -1
        self.recent_highs = []
        self.recent_lows = []
        self.pending_highs = []
        self.pending_lows = []
        self.high_keys = {}
        self.low_keys = {}
        self.supports = []
        self.resistances = []

    def update_atr(self, time, high, low, close):
        # [D3] 缺值重置，下一段從 high-low 起算，再以首段 TR 平均值作種子。
        self.atr_prev = self.atr
        self.last_close_time = time
        if not (isfinite(high) and isfinite(low) and isfinite(close)):
            self.atr_start_time = None
            self.atr_prev_close = None
            self.atr_seed_count = 0
            self.atr_seed_sum = 0.0
            self.atr = np.nan
            return

        tr = high - low
        if self.atr_prev_close is None:
            self.atr_start_time = time
        else:
            tr = max(tr, abs(high - self.atr_prev_close), abs(low - self.atr_prev_close))
        self.atr_prev_close = close

        period = self.params["atr_period"]
        if self.atr_seed_count < period:
            self.atr_seed_count += 1
            self.atr_seed_sum += tr
            if self.atr_seed_count == period:
                self.atr = self.atr_seed_sum / period
        else:
            self.atr = (self.atr * (period - 1) + tr) / period

    def update_swings(self, time, high, low, close, round_price):
        self.last_swing_time = time
        self.swing_index += 1
        span = self.params["swing_span"]
        width = 2 * span + 1
        # [D4] 候選根的左側比較根離開辨識窗時，候選根同時失效。
        expired = self.swing_index - self.params["swing_lookback"] + span
        close_r = rounded_price(close, round_price)

        for sign, price, recent, pending, keys, converted in (
            (1, high, self.recent_highs, self.pending_highs, self.high_keys, self.supports),
            (-1, low, self.recent_lows, self.pending_lows, self.low_keys, self.resistances),
        ):
            expired_key = keys.pop(expired, None)
            if expired_key is not None:
                del pending[insertion_index(pending, expired_key)]
            if converted and converted[-1].swing.index == expired:
                converted.pop()

            # [D5] 先處理嚴格突破，再確認本根的分型。轉換後從待突破名單移除。
            if isfinite(close_r):
                crossed = insertion_index(pending, (sign * close_r, -1))
                if crossed:
                    broken = pending[:crossed]
                    del pending[:crossed]
                    for entry in broken:
                        del keys[entry[1]]
                    swing = max(broken, key=lambda entry: entry[1])[2]
                    # 較新的轉換優先。被它覆蓋且更早到期的舊轉換可以移除。
                    while converted and converted[-1].swing.index < swing.index:
                        converted.pop()
                    converted.append(Conversion(swing, close, close_r, time))

            # [D4] 每根只確認一個中心根。兩側皆齊備且候選價嚴格越過極值才成立。
            recent.append((price, rounded_price(price, round_price), time))
            if len(recent) > width:
                recent.pop(0)
            if len(recent) != width or not all(isfinite(sample[1]) for sample in recent):
                continue
            level, level_r, swing_time = recent[span]
            neighbors = recent[:span] + recent[span + 1:]
            neighbor, neighbor_r, _ = max(neighbors, key=lambda sample: sign * sample[1])
            if sign * level_r > sign * neighbor_r:
                index = self.swing_index - span
                swing = Swing(index, level, level_r, neighbor, neighbor_r, swing_time, time)
                key = (sign * level_r, index)
                pending.insert(insertion_index(pending, key), (*key, swing))
                keys[index] = key

    def on_bar(self, ctx):
        # [D1] 每根 H1 收盤只判定一次。
        if ctx.timeframe != "H1":
            return None

        # [D3] 首次取到可見歷史的起點，其後只在切片未涵蓋上次進度時擴大。
        count = self.lookback
        while True:
            bars = ctx.bars("H1", count)
            if len(bars) == 0:
                return None
            times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
            if len(bars) < count or (self.last_swing_time is not None and times[0] <= self.last_swing_time):
                break
            count *= 2

        start = (
            0 if self.last_close_time is None
            else times.searchsorted(self.last_close_time, side="right")
        )
        if start == len(times):
            return None

        # [D1] 使用已收盤的買賣價欄位計算原值中間價。
        bid_close = bars["bid_close"].to_numpy(dtype=float, na_value=np.nan)
        ask_close = bars["ask_close"].to_numpy(dtype=float, na_value=np.nan)
        close = (bid_close + ask_close) / 2
        high = (
            bars["bid_high"].to_numpy(dtype=float, na_value=np.nan)
            + bars["ask_high"].to_numpy(dtype=float, na_value=np.nan)
        ) / 2
        low = (
            bars["bid_low"].to_numpy(dtype=float, na_value=np.nan)
            + bars["ask_low"].to_numpy(dtype=float, na_value=np.nan)
        ) / 2
        for index in range(start, len(times)):
            self.update_atr(times[index], float(high[index]), float(low[index]), float(close[index]))

        p = self.params
        round_price = ctx.round_price
        # [D4] 辨識窗末端在訊號根前第二根，兩根回調 K 線留在窗外。
        swing_end = len(times) - 2
        if self.last_swing_time is None:
            swing_start = max(0, swing_end - p["swing_lookback"])
        else:
            swing_start = times.searchsorted(self.last_swing_time, side="right")
        for index in range(swing_start, swing_end):
            self.update_swings(times[index], float(high[index]), float(low[index]), float(close[index]), round_price)

        if times[-1] != ctx.now.to_datetime64() or len(times) < self.lookback or not isfinite(self.atr):
            return None  # [D1] [D3]
        if ctx.position is not None:
            return None  # [E5] [S2] [X2] 持倉期間由引擎檢查固定止損與止盈。

        # [D2] 最近兩根短線和訊號根長線皆含各自當根收盤。
        fast_prev, fast = map(float, sma(close[-(p["fast"] + 1):], p["fast"])[-2:])
        slow = float(sma(close[-p["slow"]:], p["slow"])[-1])
        if not (isfinite(fast) and isfinite(slow)):
            return None  # [D1]

        close_now, close_prev = float(close[-1]), float(close[-2])
        close_r, close_prev_r = round_price(close_now), round_price(close_prev)
        fast_r, slow_r = round_price(fast), round_price(slow)
        # [F1] 收盤價必須嚴格位於兩條均線的同一側。
        if close_r > max(fast_r, slow_r):
            direction, sign, conversions, swing_prices = "long", 1, self.supports, high
        elif close_r < min(fast_r, slow_r):
            direction, sign, conversions, swing_prices = "short", -1, self.resistances, low
        else:
            return None
        if not conversions:
            return None  # [E1]

        # [D1] [D4] [D5] 檢查辨識窗所需的價位及可能用來登記轉換的收盤價。
        window_start = -p["swing_lookback"] - 2
        first_break = window_start + 2 * p["swing_span"] + 1
        if not (np.isfinite(swing_prices[window_start:-2]).all() and np.isfinite(close[first_break:-2]).all()):
            return None

        bid_opens = bars["bid_open"].to_numpy(dtype=float, na_value=np.nan)[-2:]
        ask_opens = bars["ask_open"].to_numpy(dtype=float, na_value=np.nan)[-2:]
        open_prev, open_now = map(float, (bid_opens + ask_opens) / 2)
        if not (isfinite(open_prev) and isfinite(open_now)):
            return None  # [D1]
        open_prev_r, open_r = round_price(open_prev), round_price(open_now)
        # [E3] [E4] 將做空比較反向，兩個方向共用嚴格吞沒條件。
        prev_start, prev_end = sign * open_prev_r, sign * close_prev_r
        body_start, body_end = sign * open_r, sign * close_r
        if not (
            prev_end < prev_start and body_end > body_start
            and body_start <= prev_end and body_end >= prev_start
            and (body_start < prev_end or body_end > prev_start)
        ):
            return None

        # [E1] [E2] 訊號根優先，容差帶用該根的原始 ATR 和關鍵價位計算。
        conversion = conversions[-1]
        swing = conversion.swing
        high_now, high_prev = float(high[-1]), float(high[-2])
        low_now, low_prev = float(low[-1]), float(low[-2])
        high_r, high_prev_r = round_price(high_now), round_price(high_prev)
        low_r, low_prev_r = round_price(low_now), round_price(low_prev)
        fast_prev_r = rounded_price(fast_prev, round_price)
        overlap = p["overlap_atr"] * self.atr
        overlap_prev = p["overlap_atr"] * self.atr_prev
        lower, upper = swing.level - overlap, swing.level + overlap
        lower_prev, upper_prev = swing.level - overlap_prev, swing.level + overlap_prev
        lower_r, upper_r = round_price(lower), round_price(upper)
        lower_prev_r = rounded_price(lower_prev, round_price)
        upper_prev_r = rounded_price(upper_prev, round_price)

        if touches_both(low_r, high_r, fast_r, swing.level_r, lower_r, upper_r):
            pullback_bar = "signal"
        elif touches_both(low_prev_r, high_prev_r, fast_prev_r, swing.level_r, lower_prev_r, upper_prev_r):
            pullback_bar = "previous"
        else:
            return None

        # [S1] [S2] 極值與緩衝使用原值。引擎按所提交的固定止損價觸發離場。
        buffer = p["atr_buffer"] * self.atr
        if direction == "long":
            pullback_extreme = min(low_now, low_prev)
            stop = min(swing.level, pullback_extreme) - buffer
            reference = float(ask_close[-1])
        else:
            pullback_extreme = max(high_now, high_prev)
            stop = max(swing.level, pullback_extreme) + buffer
            reference = float(bid_close[-1])

        # [X1] [X2] 用訊號根收盤的入場側報價計算固定止盈。
        risk = sign * (reference - stop)
        if risk <= 0:
            return None
        target = reference + sign * p["reward_multiple"] * risk

        snapshot = {
            "atr_method": "wilder",
            "atr_seed": "sma_of_first_true_ranges",
            "atr_start_time": str(self.atr_start_time),
            "swing_time": str(swing.time),
            "swing_confirm_time": str(swing.confirm_time),
            "conversion_time": str(conversion.time),
            "pullback_bar": pullback_bar,
        }
        for name, raw, rounded in (
            ("open_px", open_now, open_r), ("open_px_prev", open_prev, open_prev_r),
            ("close", close_now, close_r), ("close_prev", close_prev, close_prev_r),
            ("high", high_now, high_r), ("high_prev", high_prev, high_prev_r),
            ("low", low_now, low_r), ("low_prev", low_prev, low_prev_r),
            ("fast", fast, fast_r), ("fast_prev", fast_prev, fast_prev_r),
            ("slow", slow, slow_r),
            ("atr", self.atr, round_price(self.atr)),
            ("atr_prev", self.atr_prev, rounded_price(self.atr_prev, round_price)),
            ("key_price", swing.level, swing.level_r),
            ("swing_neighbor", swing.neighbor, swing.neighbor_r),
            ("conversion_close", conversion.close, conversion.close_r),
            ("overlap_lower", lower, lower_r), ("overlap_lower_prev", lower_prev, lower_prev_r),
            ("overlap_upper", upper, upper_r), ("overlap_upper_prev", upper_prev, upper_prev_r),
            ("pullback_extreme", pullback_extreme, round_price(pullback_extreme)),
            ("entry_reference", reference, round_price(reference)),
            ("risk_distance", risk, round_price(risk)),
            ("stop", stop, round_price(stop)), ("target", target, round_price(target)),
        ):
            snapshot[name] = raw if isfinite(raw) else None
            snapshot[f"{name}_r"] = rounded if isfinite(rounded) else None

        # [E5] 市價指令交由引擎在第一根可執行的 M1 開盤成交。
        # [P1] 使用平台基礎倉位全額。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=1.0)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
