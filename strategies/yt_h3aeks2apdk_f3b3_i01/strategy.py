"""斐波那契回撤與擴展順勢入場。"""
from __future__ import annotations

from typing import Any, NamedTuple

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "swing_span": 2,
    "retracement_one": 0.382,
    "retracement_two": 0.50,
    "retracement_three": 0.618,
    "retracement_four": 0.786,
    "retracement_full": 1.00,
    "wick_ratio": 0.60,
    "star_body_ratio": 0.50,
    "stop_buffer": 0.1,
    "extension_ratio": -0.27,
    "size_ratio": 1.0,
}
RANGES = {'swing_span': (1, 4), 'retracement_one': (0.35, 0.42), 'retracement_two': (0.46, 0.54), 'retracement_three': (0.58, 0.66), 'retracement_four': (0.74, 0.83), 'wick_ratio': (0.5, 0.75), 'star_body_ratio': (0.3, 0.65), 'stop_buffer': (0.1, 2.0), 'extension_ratio': (-0.35, -0.2), 'size_ratio': (0.5, 1.0)}

EURUSD_POINT = float("0.0001")  # 規則單基本信息指定的點值。
SWING_POINT_COUNT = 2 + 2
STAR_BAR_COUNT = 2 + 1


class SwingPoint(NamedTuple):
    is_high: bool
    open_time: Any
    price: float
    price_r: float


class Wave(NamedTuple):
    direction: str
    points: tuple[SwingPoint, ...]
    levels: tuple[float, ...]
    levels_r: tuple[float, ...]
    full: float
    full_r: float


def fibonacci_price(a, b, ratio):
    return b + ratio * (a - b)  # [D7]


def price_snapshot(snapshot, name, raw, rounded):
    snapshot[name] = float(raw)
    snapshot[f"{name}_r"] = float(rounded)


def swing_snapshot(snapshot, name, point):
    price_snapshot(snapshot, name, point.price, point.price_r)
    snapshot[f"{name}_open_time"] = str(point.open_time)


class Strategy:
    def __init__(self, **params):
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")
            default = DEFAULTS[name]
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool) != isinstance(default, bool)
            ):
                raise ValueError(f"{name} 的型別不符")
            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if (
                isinstance(lower, int)
                and isinstance(upper, int)
                and not isinstance(value, int)
            ):
                raise ValueError(f"{name} 必須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
            self.params[name] = value

        self.last_close_time = None
        self.swings = []
        self.wave = None
        self.wave_valid = False
        self.wave_used = False

    def update_swings(self, times, highs, lows, highs_r, lows_r):
        # [D2] 兩側各用已收盤的 swing_span 根。
        center = self.params["swing_span"]
        high_pivot = highs_r[center] > max(highs_r[:center].max(), highs_r[center + 1:].max())
        low_pivot = lows_r[center] < min(lows_r[:center].min(), lows_r[center + 1:].min())
        if high_pivot == low_pivot:
            return False, None

        price = highs[center] if high_pivot else lows[center]
        price_r = highs_r[center] if high_pivot else lows_r[center]
        point = SwingPoint(high_pivot, times[center], float(price), float(price_r))
        if self.swings and self.swings[-1].is_high == high_pivot:
            previous = self.swings[-1]
            more_extreme = price_r > previous.price_r if high_pivot else price_r < previous.price_r
            if more_extreme:
                self.swings[-1] = point
            return bool(more_extreme), previous

        self.swings.append(point)
        if len(self.swings) > SWING_POINT_COUNT:
            del self.swings[0]
        return True, None

    def register_wave(self, round_px):
        # [D5] D2 序列中的高低點交替，首點類型決定檢查方向。
        if len(self.swings) < SWING_POINT_COUNT:
            return False
        prior_a, prior_b, a, b = self.swings
        if (
            not prior_a.is_high
            and a.price_r > prior_a.price_r
            and b.price_r > prior_b.price_r
            and b.price_r > a.price_r
        ):
            direction = "long"  # [D3] 後低為 A，後高為 B。
        elif (
            prior_a.is_high
            and a.price_r < prior_a.price_r
            and b.price_r < prior_b.price_r
            and b.price_r < a.price_r
        ):
            direction = "short"  # [D4] 後高為 A，後低為 B。
        else:
            return False

        if self.wave is not None:
            current_a, current_b = self.wave.points[-2:]
            if a.open_time == current_a.open_time and b.open_time == current_b.open_time:
                return False

        # [D6] 以原始錨點價格計算每條回撤線。
        p = self.params
        ratios = (p["retracement_one"], p["retracement_two"], p["retracement_three"], p["retracement_four"])
        levels = tuple(fibonacci_price(a.price, b.price, ratio) for ratio in ratios)
        full = fibonacci_price(a.price, b.price, p["retracement_full"])  # [F1]
        self.wave = Wave(direction, tuple(self.swings), levels, tuple(map(round_px, levels)), full, round_px(full))
        self.wave_valid = True  # [D5]
        self.wave_used = False  # [F3]
        return True

    def match_patterns(self, round_px, direction, opens, closes, high, low):
        # [E5] 實體、影線、全幅與門檻都從原值計算。
        opens_r = np.array([round_px(value) for value in opens])
        closes_r = np.array([round_px(value) for value in closes])
        body_low = np.minimum(opens, closes)
        body_high = np.maximum(opens, closes)
        body_low_r = np.array([round_px(value) for value in body_low])
        body_high_r = np.array([round_px(value) for value in body_high])
        full_range = high - low
        wick_threshold = self.params["wick_ratio"] * full_range
        middle_body = body_high[-2] - body_low[-2]
        first_body = body_high[0] - body_low[0]
        star_threshold = self.params["star_body_ratio"] * first_body
        first_mid = (opens[0] + closes[0]) * 0.5

        full_range_r = round_px(full_range)
        wick_threshold_r = round_px(wick_threshold)
        middle_body_r = round_px(middle_body)
        star_threshold_r = round_px(star_threshold)
        first_mid_r = round_px(first_mid)
        bullish = closes_r > opens_r
        bearish = closes_r < opens_r
        if direction == "long":  # [E3]
            along, against = bullish, bearish
            wick = body_low[-1] - low
            star_side = body_high_r[-2] <= first_mid_r < closes_r[-1]
            wick_name, engulf_name, star_name = "lower_wick_rejection", "bullish_engulfing", "morning_star"
        else:  # [E4]
            along, against = bearish, bullish
            wick = high - body_high[-1]
            star_side = body_low_r[-2] >= first_mid_r > closes_r[-1]
            wick_name, engulf_name, star_name = "upper_wick_rejection", "bearish_engulfing", "evening_star"

        wick_r = round_px(wick)
        rejection = along[-1] and full_range_r > 0 and wick_r > wick_threshold_r  # [E5]
        engulfing = (  # [E5]
            against[-2] and along[-1]
            and body_high_r[-1] >= body_high_r[-2] and body_low_r[-1] <= body_low_r[-2]
            and (body_high_r[-1] > body_high_r[-2] or body_low_r[-1] < body_low_r[-2])
        )
        star = against[0] and along[-1] and middle_body_r <= star_threshold_r and star_side  # [E5]

        patterns = []
        for qualifies, name, width in (
            (rejection, wick_name, 1),
            (engulfing, engulf_name, 2),
            (star, star_name, STAR_BAR_COUNT),
        ):
            if qualifies:
                patterns.append((name, width))
        if not patterns:
            return patterns, ()

        # 供核對的原值及比較時使用的取整值。
        evidence = [
            ("full_range", full_range, full_range_r),
            ("wick", wick, wick_r),
            ("wick_threshold", wick_threshold, wick_threshold_r),
            ("body_length_prev", middle_body, middle_body_r),
            ("body_length_prev_2", first_body, round_px(first_body)),
            ("star_threshold", star_threshold, star_threshold_r),
            ("first_body_mid", first_mid, first_mid_r),
        ]
        for i, suffix in ((-1, ""), (-2, "_prev"), (-STAR_BAR_COUNT, "_prev_2")):
            evidence.extend((
                (f"mid_open{suffix}", opens[i], opens_r[i]),
                (f"mid_close{suffix}", closes[i], closes_r[i]),
                (f"body_low{suffix}", body_low[i], body_low_r[i]),
                (f"body_high{suffix}", body_high[i], body_high_r[i]),
            ))
        return patterns, evidence

    def on_bar(self, ctx):
        # [D1] 引擎在 H1 收盤判定，資料窗口只含已收盤 K 線。
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        p = self.params
        span = p["swing_span"]
        need = max(2 * span + 1, STAR_BAR_COUNT)
        bars = ctx.bars("H1", need)
        if len(bars) < need:  # [D2]
            return None
        close_time = bars["close_time"].to_numpy()[-1]
        if close_time == self.last_close_time:
            return None
        self.last_close_time = close_time

        times = bars["open_time"].to_numpy()
        highs = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) * 0.5
        lows = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) * 0.5
        round_px = ctx.round_price
        highs_r = np.array([round_px(value) for value in highs])  # [D1]
        lows_r = np.array([round_px(value) for value in lows])

        updated, compared_swing = self.update_swings(times, highs, lows, highs_r, lows_r)
        registered = updated and self.register_wave(round_px)  # [D5]
        if not self.wave_valid:  # [F1]
            return None

        wave = self.wave
        going_long = wave.direction == "long"
        a, b = wave.points[-2:]
        # [F2] 新登記時 B 是剛確認的候選點，檢查其後所有已收盤根。
        check_from = span + 1 if registered else -1
        if going_long:
            self.wave_valid = bool(np.all(lows_r[check_from:] >= wave.full_r))
        else:
            self.wave_valid = bool(np.all(highs_r[check_from:] <= wave.full_r))
        if not self.wave_valid:
            return None
        if ctx.position is not None or ctx.order is not None or self.wave_used:  # [F3]
            return None

        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        opens = (bars["bid_open"].to_numpy() + bars["ask_open"].to_numpy()) * 0.5  # [D1]
        closes = (bid_close + ask_close) * 0.5
        patterns, pattern_evidence = self.match_patterns(
            round_px, wave.direction, opens[-STAR_BAR_COUNT:], closes[-STAR_BAR_COUNT:], highs[-1], lows[-1]
        )
        if not patterns:
            return None

        # [E1] 檢查活躍波段的回撤線是否被碰觸。
        # [E2] 每個形態只使用它自己的組成根，每根須以同一回撤線檢查高低價。
        first_offset = -max(width for _, width in patterns)
        touches = (times[first_offset:] > b.open_time) & np.any(
            (lows_r[first_offset:, None] <= wave.levels_r) & (highs_r[first_offset:, None] >= wave.levels_r),
            axis=1,
        )
        touched_patterns = [name for name, width in patterns if touches[-width:].any()]
        if not touched_patterns:
            return None

        stop_distance = p["stop_buffer"] * EURUSD_POINT  # [S3]
        target = fibonacci_price(a.price, b.price, p["extension_ratio"])  # [X1]
        if going_long:
            quote = ask_close  # [E6] 賣價收盤。
            stop = a.price - stop_distance  # [S1] [S3]
        else:
            quote = bid_close  # [E6] 買價收盤。
            stop = a.price + stop_distance  # [S2] [S3]
        stop_r, entry_r, target_r = round_px(stop), round_px(quote[-1]), round_px(target)
        if going_long:
            if not (stop_r < a.price_r and stop_r < entry_r < target_r):  # [S1] [E6]
                return None
        elif not (stop_r > a.price_r and target_r < entry_r < stop_r):  # [S2] [E6]
            return None

        snapshot = {
            "patterns": ", ".join(touched_patterns),
            "direction": wave.direction,
            "wave_registered": registered,
        }
        for name, raw, rounded in pattern_evidence:
            price_snapshot(snapshot, name, raw, rounded)
        for offset in range(len(times)):
            i = -1 - offset
            suffix = "" if offset == 0 else "_prev" if offset == 1 else f"_prev_{offset}"
            snapshot[f"bar_open_time{suffix}"] = str(times[i])
            price_snapshot(snapshot, f"mid_high{suffix}", highs[i], highs_r[i])
            price_snapshot(snapshot, f"mid_low{suffix}", lows[i], lows_r[i])
        for name, point in zip(("anchor_a_prev", "anchor_b_prev", "anchor_a", "anchor_b"), wave.points):
            swing_snapshot(snapshot, name, point)
        if compared_swing is not None:
            swing_snapshot(snapshot, "same_type_swing_prev", compared_swing)
        if updated and not registered and len(self.swings) == SWING_POINT_COUNT:
            for i, point in enumerate(self.swings, 1):
                swing_snapshot(snapshot, f"checked_swing_{i}", point)
        for i, (level, level_r) in enumerate(zip(wave.levels, wave.levels_r), 1):
            price_snapshot(snapshot, f"retracement_{i}", level, level_r)
        price_snapshot(snapshot, "retracement_full", wave.full, wave.full_r)
        price_snapshot(snapshot, "entry_close", quote[-1], entry_r)
        price_snapshot(snapshot, "entry_close_prev", quote[-2], round_px(quote[-2]))
        price_snapshot(snapshot, "stop", stop, stop_r)
        price_snapshot(snapshot, "target", target, target_r)

        instruction = Open(  # [E6]
            direction=wave.direction,
            stop=stop,
            target=target,
            size_factor=p["size_ratio"],  # [P1]
            indicators=snapshot,
        )
        self.wave_used = True  # [F3] 發單即耗用波段。
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
