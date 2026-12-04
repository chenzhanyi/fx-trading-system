"""EURUSD H4 橫盤箱體假突破回歸。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr, donchian


DEFAULTS = {
    "box_bars": 40,
    "box_touch_frac": 0.10,
    "confirm_bars": 3,
    "atr_period": 14,
    "body_atr_mult": 0.8,
    "doji_body_frac": 0.10,
    "upper_wick_frac": 0.50,
    "stop_buffer": 0.1,
}

PARAMETER_BOUNDS = {
    "box_bars": ("30", "50"),
    "box_touch_frac": ("0.05", "0.20"),
    "confirm_bars": ("2", "5"),
    "atr_period": ("10", "28"),
    "body_atr_mult": ("0.5", "1.5"),
    "doji_body_frac": ("0.05", "0.20"),
    "upper_wick_frac": ("0.40", "0.75"),
}
EURUSD_POINT = float("0.0001")  # [S2] 規則單的固定價格換算


@dataclass(frozen=True)
class Box:
    upper: float
    lower: float
    upper_r: float
    lower_r: float
    evidence: dict


@dataclass
class Candidate:
    direction: str
    box: Box
    age: int
    lowest: float
    highest: float
    breakout: dict


def round_if_present(round_price, value):
    return round_price(value) if np.isfinite(value) else np.nan


def record_price(snapshot, name, value, rounded):
    snapshot[name] = float(value) if np.isfinite(value) else None
    snapshot[f"{name}_r"] = float(rounded) if np.isfinite(rounded) else None


def alternating_touches(upper_indices, lower_indices):
    # [D3] 每個起始方向都選最早可用的下一觸點，索引須嚴格遞增。
    upper, lower = ("upper", upper_indices), ("lower", lower_indices)
    for first, second in ((upper, lower), (lower, upper)):
        previous = -1
        selected = []
        for side, indices in (first, second, first, second):
            offset = indices.searchsorted(previous, side="right")
            if offset == len(indices):
                break
            previous = int(indices[offset])
            selected.append((side, previous))
        else:
            return selected
    return None


class Strategy:
    title = "橫盤箱體假突破回歸"

    def __init__(self, **params):
        unknown = set(params) - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if (isinstance(value, (bool, np.bool_, np.timedelta64))
                    or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數值")
            if name == "stop_buffer":
                if value != DEFAULTS[name]:
                    raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            else:
                lower, upper = PARAMETER_BOUNDS[name]
                if not float(lower) <= value <= float(upper):
                    raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            if isinstance(DEFAULTS[name], int):
                if value != int(value):
                    raise ValueError(f"{name} 必須是整數")
                values[name] = int(value)
            else:
                values[name] = float(value)

        self.params = values
        self.lookback = max(values["box_bars"] + 1, values["atr_period"] + 2, 2 + 1)
        self.last_close_time = None
        self.high_r = np.full(self.lookback, np.nan)
        self.low_r = np.full(self.lookback, np.nan)
        self.high_turns = np.zeros(self.lookback, dtype=bool)
        self.low_turns = np.zeros(self.lookback, dtype=bool)
        self.candidate = None

    def update_turns(self, first_new, highs, lows, round_price):
        # [D1] [D3] 保留重疊區段，僅為新根及剛取得右鄰的轉折更新。
        if first_new:
            for values in (self.high_r, self.low_r, self.high_turns, self.low_turns):
                values[:first_new] = values[-first_new:]
        self.high_r[first_new:] = [round_if_present(round_price, value) for value in highs[first_new:]]
        self.low_r[first_new:] = [round_if_present(round_price, value) for value in lows[first_new:]]
        start = max(1, first_new - 1)
        middle = slice(start, -1)
        left = slice(start - 1, -2)
        right = slice(start + 1, None)
        h, low = self.high_r, self.low_r
        self.high_turns[middle] = (h[middle] > h[left]) & (h[middle] > h[right])
        self.low_turns[middle] = (low[middle] < low[left]) & (low[middle] < low[right])

    def find_box(self, highs, lows, times, round_price):
        # [D3] [F1] 極值只取刺穿檢查根之前的完整窗口。
        period = self.params["box_bars"]
        start = len(highs) - period - 1
        window_highs, window_lows = highs[start:-1], lows[start:-1]
        if not (np.isfinite(window_highs).all() and np.isfinite(window_lows).all()):  # [D1]
            return None
        upper_line, lower_line = donchian(window_highs, window_lows, period)
        upper, lower = float(upper_line[-1]), float(lower_line[-1])
        width = upper - lower
        width_r = round_price(width)
        if width_r <= 0:
            return None

        band = width * self.params["box_touch_frac"]
        upper_min, lower_max = upper - band, lower + band
        upper_min_r, lower_max_r = round_price(upper_min), round_price(lower_max)
        inner_start = start + 1
        interior = slice(inner_start, -2)
        upper_indices = np.flatnonzero(self.high_turns[interior] & (self.high_r[interior] >= upper_min_r))
        lower_indices = np.flatnonzero(self.low_turns[interior] & (self.low_r[interior] <= lower_max_r))
        touches = alternating_touches(upper_indices, lower_indices)
        if touches is None:
            return None

        upper_r, lower_r = round_price(upper), round_price(lower)
        evidence = {}
        record_price(evidence, "box_upper", upper, upper_r)
        record_price(evidence, "box_lower", lower, lower_r)
        record_price(evidence, "box_width", width, width_r)
        record_price(evidence, "upper_touch_min", upper_min, upper_min_r)
        record_price(evidence, "lower_touch_max", lower_max, lower_max_r)
        for number, (side, offset) in enumerate(touches, start=1):
            index = inner_start + offset
            prices, rounded = (highs, self.high_r) if side == "upper" else (lows, self.low_r)
            key = f"touch_{number}_{side}"
            evidence[f"{key}_close_time"] = str(times[index])
            for at, suffix in ((index - 1, "_prev"), (index, ""), (index + 1, "_next")):
                record_price(evidence, f"{key}{suffix}", prices[at], rounded[at])
        return Box(upper, lower, upper_r, lower_r, evidence)

    def on_bar(self, ctx):
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":  # [D1]
            return None
        bars = ctx.bars("H4", self.lookback)
        if len(bars) < self.lookback:  # [D1]
            self.candidate = None
            self.last_close_time = None
            return None

        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0
        if self.last_close_time is not None:
            first_new = times.searchsorted(self.last_close_time, side="right")
        if first_new == len(times):
            return None
        self.last_close_time = times[-1]

        mid = tuple(
            (bars[bid].to_numpy(dtype=float, na_value=np.nan)
             + bars[ask].to_numpy(dtype=float, na_value=np.nan)) * 0.5
            for bid, ask in (
                ("bid_open", "ask_open"),
                ("bid_high", "ask_high"),
                ("bid_low", "ask_low"),
                ("bid_close", "ask_close"),
            )
        )  # [D1]
        _, highs, lows, _ = mid
        round_price = ctx.round_price
        self.update_turns(first_new, highs, lows, round_price)
        if not (np.isfinite(highs[-1]) and np.isfinite(lows[-1])):  # [D1]
            self.candidate = None
            return None

        candidate = self.candidate
        # [D4] [F1] 既有候選沿用刺穿根鎖定的箱體。
        box = self.find_box(highs, lows, times, round_price) if candidate is None else candidate.box
        if box is None:
            return None
        below = self.low_r[-1] < box.lower_r  # [D4]
        above = self.high_r[-1] > box.upper_r  # [D4]
        if candidate is None:
            if below == above:  # [D4] [F2] 須只穿一側。
                return None
            breakout = {"breakout_close_time": str(times[-1])}
            record_price(breakout, "breakout_low", lows[-1], self.low_r[-1])
            record_price(breakout, "breakout_high", highs[-1], self.high_r[-1])
            direction = "long" if below else "short"  # [E1] [E3]
            candidate = Candidate(direction, box, 0, float(lows[-1]), float(highs[-1]), breakout)  # [D4]
            self.candidate = candidate
        else:
            opposite_break = above if candidate.direction == "long" else below  # [F2]
            if opposite_break:
                self.candidate = None  # [D4]
                return None
            candidate.age += 1  # [D4]
            candidate.lowest = min(candidate.lowest, float(lows[-1]))  # [D4]
            candidate.highest = max(candidate.highest, float(highs[-1]))  # [D4]

        return self.check_confirmation(ctx, candidate, mid, below)

    def check_confirmation(self, ctx, candidate, mid, below):
        opens, highs, lows, closes = mid
        current = len(closes) - 1
        previous = current - 1
        doji = current - 2
        is_long = candidate.direction == "long"
        if not is_long and candidate.age < 2:  # [E4] 十字星最早在刺穿根。
            return None

        open_px, close_px = float(opens[current]), float(closes[current])
        if not (np.isfinite(open_px) and np.isfinite(close_px)):  # [D1]
            self.candidate = None
            return None
        if is_long:
            if not below and not np.isfinite(closes[previous]):  # [D1] [E2]
                self.candidate = None
                return None
        elif not all(np.isfinite(values[doji:current]).all() for values in mid):  # [D1] [E4]
            self.candidate = None
            return None

        round_price = ctx.round_price
        period = self.params["atr_period"]
        atr_now = atr(highs[:-1], lows[:-1], closes[:-1], period)  # [D2]
        if not np.isfinite(atr_now):  # [D1]
            self.candidate = None
            return None
        body = abs(close_px - open_px)  # [D1]
        body_min = atr_now * self.params["body_atr_mult"]
        open_r, close_r = round_price(open_px), round_price(close_px)
        body_r, body_min_r = round_price(body), round_price(body_min)
        previous_close_r = round_if_present(round_price, closes[previous])
        box = candidate.box
        inside_and_large = box.lower_r < close_r < box.upper_r and body_r >= body_min_r  # [E2] [E4]

        if is_long:
            returned_from_below = below or previous_close_r <= box.lower_r  # [E2]
            confirmed = inside_and_large and close_r > open_r and returned_from_below  # [E2]
        else:
            doji_range = highs[doji] - lows[doji]  # [E4]
            doji_body = abs(closes[doji] - opens[doji])
            doji_limit = doji_range * self.params["doji_body_frac"]
            wick_range = highs[previous] - lows[previous]
            upper_wick = highs[previous] - max(opens[previous], closes[previous])
            wick_min = wick_range * self.params["upper_wick_frac"]
            doji_range_r, doji_body_r, doji_limit_r = (
                round_price(value) for value in (doji_range, doji_body, doji_limit)
            )
            wick_range_r, upper_wick_r, wick_min_r = (
                round_price(value) for value in (wick_range, upper_wick, wick_min)
            )
            confirmed = (inside_and_large and close_r < open_r  # [E4]
                         and doji_range_r > 0 and doji_body_r <= doji_limit_r
                         and wick_range_r > 0 and upper_wick_r >= wick_min_r
                         and self.high_r[previous] > box.upper_r)

        if confirmed or candidate.age >= self.params["confirm_bars"]:  # [D4] [F2]
            self.candidate = None
        if not confirmed or ctx.position is not None:  # [F2] [F3]
            return None

        snapshot = {
            **box.evidence,
            **candidate.breakout,
            "candidate_age": candidate.age,
            "confirm_bars": self.params["confirm_bars"],
            "atr_method": "sma",
        }
        record_price(snapshot, "candidate_lowest", candidate.lowest, round_price(candidate.lowest))
        record_price(snapshot, "candidate_highest", candidate.highest, round_price(candidate.highest))
        for index, suffix in ((current, ""), (previous, "_prev")):
            record_price(snapshot, f"open_px{suffix}", opens[index], round_if_present(round_price, opens[index]))
            record_price(snapshot, f"high{suffix}", highs[index], self.high_r[index])
            record_price(snapshot, f"low{suffix}", lows[index], self.low_r[index])
            record_price(snapshot, f"close{suffix}", closes[index], close_r if index == current else previous_close_r)
        record_price(snapshot, "body", body, body_r)
        record_price(snapshot, "body_min", body_min, body_min_r)
        record_price(snapshot, "atr", atr_now, round_price(atr_now))
        previous_body = abs(closes[previous] - opens[previous])
        previous_atr = atr(highs[:-2], lows[:-2], closes[:-2], period)  # [D2]
        previous_body_min = previous_atr * self.params["body_atr_mult"]
        for name, value in (("body_prev", previous_body), ("atr_prev", previous_atr),
                            ("body_min_prev", previous_body_min)):
            record_price(snapshot, name, value, round_if_present(round_price, value))
        if not is_long:
            record_price(snapshot, "doji_open_px", opens[doji], round_price(opens[doji]))
            record_price(snapshot, "doji_high", highs[doji], self.high_r[doji])
            record_price(snapshot, "doji_low", lows[doji], self.low_r[doji])
            record_price(snapshot, "doji_close", closes[doji], round_price(closes[doji]))
            for name, value, rounded in (
                ("doji_range", doji_range, doji_range_r),
                ("doji_body", doji_body, doji_body_r),
                ("doji_body_max", doji_limit, doji_limit_r),
                ("range_prev", wick_range, wick_range_r),
                ("upper_wick_prev", upper_wick, upper_wick_r),
                ("upper_wick_min_prev", wick_min, wick_min_r),
            ):
                record_price(snapshot, name, value, rounded)

        buffer = self.params["stop_buffer"] * EURUSD_POINT  # [S2]
        if is_long:
            stop = candidate.lowest - buffer  # [S1] [S2]
            target = box.upper  # [X1] [X2]
        else:
            stop = candidate.highest + buffer  # [S1] [S2]
            target = box.lower  # [X3]
        # [X4] 由引擎在 M1 執行固定止損與止盈。
        return Open(candidate.direction, stop=stop, target=target, indicators=snapshot, size_factor=1)  # [E5] [P1]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
