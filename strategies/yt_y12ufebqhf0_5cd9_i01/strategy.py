"""海龜湯內部清掃與外部目標。"""
from dataclasses import dataclass

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Open


DEFAULTS = {
    "swing_width": 2,
    "external_bars": 48,
    "internal_bars": 24,
    "gap_bars": 32,
    "ote_min": 0.62,
    "ote_max": 0.79,
    "stop_buffer": 0.1,
    "entry_size": 1.0,
}
RANGES = {'swing_width': (1, 3), 'external_bars': (24, 72), 'internal_bars': (16, 36), 'gap_bars': (16, 48), 'ote_min': (0.6, 0.66), 'ote_max': (0.75, 0.82), 'stop_buffer': (0.1, 0.5), 'entry_size': (0.75, 1.0)}

EURUSD_POINT = float("0.0001")  # [S2] 規則單基本信息所定的點值。
HIGH, LOW = 0, 1


@dataclass(frozen=True)
class Window:
    closes: np.ndarray
    raw: np.ndarray
    rounded: np.ndarray
    marks: np.ndarray


@dataclass(frozen=True)
class ExternalStructure:
    bullish: bool
    high: int
    high_prev: int
    low: int
    low_prev: int
    after_target: int
    anchor: int | None


def mid_price(bars, field, rows):
    # [D1]
    bid = bars[f"bid_{field}"].to_numpy()[rows]
    ask = bars[f"ask_{field}"].to_numpy()[rows]
    return (bid + ask) / 2


def update_swings(rounded, marks, retained, width):
    # [D2] 記號放在右側最後一根，只確認本次新增的右側終點。
    count = 2 * width
    start = max(count, retained)
    windows = sliding_window_view(rounded[start - count:], count + 1, axis=0)
    highs, lows = windows[:, HIGH], windows[:, LOW]
    marks[start:, HIGH] = (highs[:, width] > highs[:, :width].max(axis=1)) & (
        highs[:, width] > highs[:, width + 1:].max(axis=1)
    )
    marks[start:, LOW] = (lows[:, width] < lows[:, :width].min(axis=1)) & (
        lows[:, width] < lows[:, width + 1:].min(axis=1)
    )
    return start


def update_internal(rounded, marks, retained, width, high_tail, low_tail):
    # [D6] 已確認擺點只檢查新增的 K 線。新確認的擺點在確認前未被穿越。
    start = update_swings(rounded, marks, retained, width)
    count = 2 * width
    if retained > count:
        pivots = rounded[width:retained - width]
        marks[count:retained, HIGH] &= pivots[:, HIGH] >= high_tail[0]
        marks[count:retained, LOW] &= pivots[:, LOW] <= low_tail[0]
    pivots = rounded[start - width:len(rounded) - width]
    after = start - retained + 1
    marks[start:, HIGH] &= pivots[:, HIGH] >= high_tail[after:]
    marks[start:, LOW] &= pivots[:, LOW] <= low_tail[after:]


def update_gaps(rounded, marks, retained, high_tail, low_tail):
    # [D7] 記號放在第三根。HIGH 為空方缺口，LOW 為多方缺口。
    if retained > 2:
        firsts = rounded[:retained - 2]
        marks[2:retained, HIGH] &= firsts[:, LOW] > high_tail[0]
        marks[2:retained, LOW] &= firsts[:, HIGH] < low_tail[0]
    start = max(2, retained)
    firsts, thirds = rounded[start - 2:-2], rounded[start:]
    after = start - retained + 1
    marks[start:, HIGH] = (firsts[:, LOW] > thirds[:, HIGH]) & (firsts[:, LOW] > high_tail[after:])
    marks[start:, LOW] = (firsts[:, HIGH] < thirds[:, LOW]) & (firsts[:, HIGH] < low_tail[after:])


def advance_window(round_price, timeframe, bars, cutoff, size, previous, width):
    # [D1] 先切出本次可用窗口，再沿用與上次重疊的已取整數據及確認記號。
    if len(bars) < size:
        return None
    closes = bars["close_time"].to_numpy(dtype="datetime64[ns]")
    end = closes.searchsorted(cutoff, side="right")
    if end < size:
        return None
    start = end - size
    closes = closes[start:end]
    if previous is not None and closes[-1] == previous.closes[-1]:
        return previous

    retained = 0 if previous is None else closes.searchsorted(previous.closes[-1], side="right")
    rows = slice(start + retained, end)
    new_raw = np.column_stack((mid_price(bars, "high", rows), mid_price(bars, "low", rows)))
    new_rounded = np.array([(round_price(high), round_price(low)) for high, low in new_raw])
    raw, rounded = new_raw, new_rounded
    marks = np.zeros((size, 2), dtype=bool)
    if retained:
        raw = np.concatenate((previous.raw[-retained:], new_raw))
        rounded = np.concatenate((previous.rounded[-retained:], new_rounded))
        marks[:retained] = previous.marks[-retained:]

    if timeframe == "H1":
        update_swings(rounded, marks, retained, width)  # [D2]
    else:
        # 後綴極值只由新加入的 K 線計算，末端代表後方沒有 K 線。
        high_tail = np.r_[np.maximum.accumulate(new_rounded[::-1, HIGH])[::-1], -np.inf]
        low_tail = np.r_[np.minimum.accumulate(new_rounded[::-1, LOW])[::-1], np.inf]
        if timeframe == "M5":
            update_internal(rounded, marks, retained, width, high_tail, low_tail)  # [D6]
        else:
            update_gaps(rounded, marks, retained, high_tail, low_tail)  # [D7]
    return Window(closes, raw, rounded, marks)


def swing_indices(window, width, side):
    # [D2] 確認根之前的整組 K 線必須仍在同一個窗口內。
    return np.flatnonzero(window.marks[2 * width:, side]) + width


def extreme_index(window, side, start, end=None):
    values = window.rounded[start:end, side]
    if values.size == 0:
        return None
    return start + (values.argmax() if side == HIGH else values.argmin())


def external_structure(window, width):
    # [D3] [D4] [D5] [F2] H1 結構決定方向和外部流動性目標。
    highs, lows = swing_indices(window, width, HIGH), swing_indices(window, width, LOW)
    if len(highs) < 2 or len(lows) < 2:
        return None
    high_prev, high = highs[-2:]
    low_prev, low = lows[-2:]
    upper_prev, upper = window.rounded[highs[-2:], HIGH]
    lower_prev, lower = window.rounded[lows[-2:], LOW]
    if not upper > lower:
        return None

    if upper > upper_prev and lower > lower_prev:
        bullish = True
        after_target = extreme_index(window, HIGH, high + 1)
        if window.rounded[after_target, HIGH] >= upper:
            return None
        anchors = lows[lows < high]  # [D8]
    elif upper < upper_prev and lower < lower_prev:
        bullish = False
        after_target = extreme_index(window, LOW, low + 1)
        if window.rounded[after_target, LOW] <= lower:
            return None
        anchors = highs[highs < low]  # [D8]
    else:
        return None

    anchor = anchors[-1] if anchors.size else None
    return ExternalStructure(bullish, high, high_prev, low, low_prev, after_target, anchor)


def ote_bounds(round_price, h1, structure, params):
    # [D8] 用已選目標及較早的反向擺點原值計算回撤區。
    if structure.anchor is None:
        return None
    if structure.bullish:
        high_index, low_index = structure.high, structure.anchor
    else:
        high_index, low_index = structure.anchor, structure.low
    if not h1.rounded[high_index, HIGH] > h1.rounded[low_index, LOW]:
        return None

    high, low = h1.raw[high_index, HIGH], h1.raw[low_index, LOW]
    span = high - low
    if structure.bullish:
        lower, upper = high - params["ote_max"] * span, high - params["ote_min"] * span
    else:
        lower, upper = low + params["ote_min"] * span, low + params["ote_max"] * span
    return lower, upper, round_price(lower), round_price(upper)


def matching_gap(m15, m5, side, old_level_r, signal_r):
    # [D7] [F3] M15 記號已反映後續 M15 的回補。再檢查兩週期之間的 M5。
    thirds = np.flatnonzero(m15.marks[2:, side]) + 2
    after_m15 = m5.closes.searchsorted(m15.closes[-1], side="right")
    fill = extreme_index(m5, side, after_m15)
    if side == LOW:
        lower = m15.rounded[thirds - 2, HIGH]
        upper = m15.rounded[thirds, LOW]
        matches = (upper <= old_level_r) & (lower <= signal_r) & (signal_r <= upper)
        if fill is not None:
            matches &= lower < m5.rounded[fill, LOW]
    else:
        lower = m15.rounded[thirds, HIGH]
        upper = m15.rounded[thirds - 2, LOW]
        matches = (lower >= old_level_r) & (lower <= signal_r) & (signal_r <= upper)
        if fill is not None:
            matches &= upper > m5.rounded[fill, HIGH]
    if not matches.any():
        return None
    return thirds[matches][-1], thirds, fill


def record_price(snapshot, key, raw, rounded):
    snapshot[key] = float(raw)
    snapshot[f"{key}_r"] = float(rounded)


def record_bar_price(snapshot, key, window, index, side):
    if index is not None:
        record_price(snapshot, key, window.raw[index, side], window.rounded[index, side])


def record_swing(snapshot, key, window, index, side, width, suffix=""):
    record_bar_price(snapshot, f"{key}{suffix}", window, index, side)
    left = extreme_index(window, side, index - width, index)
    right = extreme_index(window, side, index + 1, index + width + 1)
    record_bar_price(snapshot, f"{key}_left{suffix}", window, left, side)
    record_bar_price(snapshot, f"{key}_right{suffix}", window, right, side)


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            bounds = RANGES.get(name)
            is_switch = isinstance(default, bool)
            if is_switch:
                value_types = (bool,)
            elif bounds is not None and all(isinstance(bound, int) for bound in bounds):
                value_types = (int, np.integer)
            else:
                value_types = (int, float, np.integer, np.floating)
            if not isinstance(value, value_types) or (
                not is_switch and isinstance(value, (bool, np.timedelta64))
            ):
                raise ValueError(f"{name} 的參數型別不符，收到 {value!r}")
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = bounds
            if isinstance(value, (np.integer, np.floating)):
                value = value.item()
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間，收到 {value!r}")
            self.params[name] = float(value) if isinstance(value, np.floating) else value
        self.h1_window = None
        self.structure = None
        self.m5_window = None
        self.m15_window = None

    def on_bar(self, ctx):
        # [E3] [X2] 持倉交由引擎按入場時的止損與止盈整筆管理。
        if ctx.position is not None or ctx.order is not None:
            return None

        p = self.params
        width = p["swing_width"]
        internal = p["internal_bars"]
        external = p["external_bars"]
        m5_bars = ctx.bars("M5", internal + 1)  # [D1]
        if len(m5_bars) <= internal:
            return None
        cutoff = m5_bars["open_time"].to_numpy(dtype="datetime64[ns]")[-1]  # [D1]
        h1_bars = ctx.bars("H1", external + 1)
        h1 = advance_window(ctx.round_price, "H1", h1_bars, cutoff, external, self.h1_window, width)
        if h1 is not self.h1_window:
            self.h1_window = h1
            self.structure = external_structure(h1, width) if h1 is not None else None  # [D5]
        structure = self.structure
        if structure is None:
            return None  # [F2]

        bullish = structure.bullish
        target_side, sweep_side = (HIGH, LOW) if bullish else (LOW, HIGH)
        target_index = structure.high if bullish else structure.low
        target_r = h1.rounded[target_index, target_side]
        signal_high = mid_price(m5_bars, "high", -1)
        signal_low = mid_price(m5_bars, "low", -1)
        signal_raw = (signal_high, signal_low)
        signal_rounded = (ctx.round_price(signal_high), ctx.round_price(signal_low))
        signal_target_r = signal_rounded[target_side]
        signal_r = signal_rounded[sweep_side]
        if (bullish and signal_target_r >= target_r) or (not bullish and signal_target_r <= target_r):
            return None  # [D5] [F2] 信號根也可能令目標失效。

        m5 = advance_window(ctx.round_price, "M5", m5_bars, cutoff, internal, self.m5_window, width)
        self.m5_window = m5
        if m5 is None:
            return None  # [D1]
        after_h1 = m5.closes.searchsorted(h1.closes[-1], side="right")
        m5_touch = extreme_index(m5, target_side, after_h1)
        if m5_touch is not None:
            touch_r = m5.rounded[m5_touch, target_side]
            if (bullish and touch_r >= target_r) or (not bullish and touch_r <= target_r):
                return None  # [D5] [F2] H1 截點之後的先前 M5 亦可令目標失效。

        # [D4] [D6] 從外部區間內仍未清掃的擺點取最新同側水準。
        candidates = swing_indices(m5, width, sweep_side)
        levels = m5.rounded[candidates, sweep_side]
        within = (levels > h1.rounded[structure.low, LOW]) & (levels < h1.rounded[structure.high, HIGH])
        if not within.any():
            return None
        old_index = candidates[within][-1]
        old_level_r = m5.rounded[old_index, sweep_side]
        if bullish and not signal_r < old_level_r:  # [E1] [E3]
            return None
        if not bullish and not signal_r > old_level_r:  # [E2] [E3]
            return None

        # [F1] [F3] OTE 或仍可用的同向 FVG 任一通過即可入場。
        ote = ote_bounds(ctx.round_price, h1, structure, p)
        region = "OTE"
        gap = None
        if ote is None or not ote[2] <= signal_r <= ote[-1]:
            gap_size = p["gap_bars"]
            m15_bars = ctx.bars("M15", gap_size + 1)
            m15 = advance_window(ctx.round_price, "M15", m15_bars, cutoff, gap_size, self.m15_window, width)
            self.m15_window = m15
            if m15 is None:
                return None
            gap = matching_gap(m15, m5, sweep_side, old_level_r, signal_r)
            if gap is None:
                return None
            region = "FVG"

        snapshot = {"region": region}
        for field, side in (("high", HIGH), ("low", LOW)):
            key = f"signal_{field}"
            record_price(snapshot, key, signal_raw[side], signal_rounded[side])
            record_bar_price(snapshot, f"{key}_prev", m5, -1, side)
        record_swing(snapshot, "h1_high", h1, structure.high, HIGH, width)
        record_swing(snapshot, "h1_high", h1, structure.high_prev, HIGH, width, "_prev")
        record_swing(snapshot, "h1_low", h1, structure.low, LOW, width)
        record_swing(snapshot, "h1_low", h1, structure.low_prev, LOW, width, "_prev")
        record_bar_price(snapshot, "target", h1, target_index, target_side)
        record_bar_price(snapshot, "h1_after_target_extreme", h1, structure.after_target, target_side)
        record_bar_price(snapshot, "m5_after_h1_extreme", m5, m5_touch, target_side)
        record_swing(snapshot, "old_low" if bullish else "old_high", m5, old_index, sweep_side, width)
        for candidate in candidates:
            if candidate != old_index:
                record_bar_price(snapshot, f"internal_candidate_{candidate}", m5, candidate, sweep_side)
        remaining = extreme_index(m5, sweep_side, old_index + 1)
        record_bar_price(snapshot, "m5_after_old_level_extreme", m5, remaining, sweep_side)
        if structure.anchor is not None:
            record_swing(snapshot, "ote_anchor", h1, structure.anchor, sweep_side, width)
        if ote is not None:
            lower, upper, lower_r, upper_r = ote
            record_price(snapshot, "ote_lower", lower, lower_r)
            record_price(snapshot, "ote_upper", upper, upper_r)
        if gap is not None:
            third, evaluated_thirds, fill = gap
            for candidate in evaluated_thirds:
                key = "fvg" if candidate == third else f"fvg_candidate_{candidate}"
                if bullish:
                    lower_index, upper_index = candidate - 2, candidate
                else:
                    lower_index, upper_index = candidate, candidate - 2
                record_bar_price(snapshot, f"{key}_lower", m15, lower_index, HIGH)
                record_bar_price(snapshot, f"{key}_upper", m15, upper_index, LOW)
            fill_m15 = extreme_index(m15, sweep_side, third + 1)
            record_bar_price(snapshot, "m15_after_fvg_extreme", m15, fill_m15, sweep_side)
            record_bar_price(snapshot, "m5_after_m15_extreme", m5, fill, sweep_side)

        # [S1] [S2] 止損用信號根的平倉側極值，再向外加減指定點數。
        buffer = p["stop_buffer"] * EURUSD_POINT
        if bullish:
            stop_reference = m5_bars["bid_low"].to_numpy()[-1]
            stop = float(stop_reference - buffer)
        else:
            stop_reference = m5_bars["ask_high"].to_numpy()[-1]
            stop = float(stop_reference + buffer)
        snapshot["stop_reference"] = float(stop_reference)
        snapshot["initial_stop"] = stop
        return Open(  # [E3] [X1] [P1]
            "long" if bullish else "short",
            stop=stop,
            target=float(h1.raw[target_index, target_side]),
            indicators=snapshot,
            size_factor=p["entry_size"],
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
