"""EURUSD H4 多次觸線的零刺穿趨勢線反彈策略。"""
from dataclasses import dataclass
from math import isfinite, isqrt

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import atr


DEFAULTS = {
    "line_lookback": 120,
    "atr_period": 14,
    "touch_atr": 0.15,
    "min_touches": 3,
    "stop_atr": 0.5,
}
RANGES = {'line_lookback': (90, 150), 'atr_period': (10, 20), 'touch_atr': (0.1, 0.25), 'min_touches': (3, 5), 'stop_atr': (0.3, 0.75)}


@dataclass(frozen=True)
class Ray:
    first: int
    last: int
    first_price: float
    last_price: float
    slope: float

    def value_at(self, number):
        return self.first_price + self.slope * (number - self.first)  # [D4]


@dataclass(frozen=True)
class LineChoice:
    ray: Ray
    touches: int
    previous_touch: bool


def midpoint(bid, ask):
    return (bid + ask) / 2  # [D3]


def quote_parts(price):
    whole, _, fraction = np.format_float_positional(price, trim="-").partition(".")
    return int(whole + fraction), int("1" + "0" * len(fraction))


def hull_points(first, bid, ask):
    # [D4] 在凸包判向時保留報價的十進制精度，讓共線點能精確合併。
    for number, (bid_px, ask_px) in enumerate(zip(bid, ask), start=first):
        b, b_scale = quote_parts(bid_px)
        a, a_scale = quote_parts(ask_px)
        scale = max(b_scale, a_scale)
        yield number, b * (scale // b_scale) + a * (scale // a_scale), scale


def turn(first, middle, last):
    scale = max(first[2], middle[2], last[2])
    a = first[1] * (scale // first[2])
    b = middle[1] * (scale // middle[2])
    c = last[1] * (scale // last[2])
    return (middle[0] - first[0]) * (c - b) - (last[0] - middle[0]) * (b - a)


def hull_boundary(points, side):
    # [D4] 支撐保留下凸包，阻力保留上凸包。共線時移除中間頂點。
    boundary = []
    for point in points:
        while len(boundary) >= 2 and side * turn(boundary[-2], boundary[-1], point) <= 0:
            boundary.pop()
        boundary.append(point)
    return boundary


def record_pair(snapshot, name, current, previous, round_price):
    for suffix, value in (("", current), ("_prev", previous)):
        value = float(value)
        key = name + suffix
        snapshot[key] = value if isfinite(value) else None
        snapshot[key + "_r"] = round_price(value) if isfinite(value) else None


def record_ray(snapshot, name, ray, number, round_price):
    snapshot[name + "_first_bar"] = ray.first
    snapshot[name + "_last_bar"] = ray.last
    snapshot[name + "_first_price"] = ray.first_price
    snapshot[name + "_last_price"] = ray.last_price
    snapshot[name + "_slope"] = ray.slope
    record_pair(snapshot, name, ray.value_at(number), ray.value_at(number - 1), round_price)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            bounds = RANGES.get(name)
            is_switch = isinstance(default, bool)
            if is_switch:
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif (isinstance(value, (bool, np.bool_))
                  or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數值")

            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = bounds
            if not is_switch and isinstance(lower, int) and isinstance(upper, int):
                if not isinstance(value, (int, np.integer)):
                    raise ValueError(f"{name} 必須是整數")
                value = int(value)
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
            self.params[name] = value
        self.block_size = isqrt(self.params["line_lookback"])
        self.hull_blocks = {}
        self.ray_history = {1: {}, -1: {}}
        self.last_close_time = None
        self.bar_number = -1
        self.trade_signal = None

    def history_boundary(self, first, bid, ask, side):
        # [D4] 完整區塊的凸包可沿用。合併時只需區塊邊界上的頂點。
        vertices = []
        end = first + len(bid)
        block_size = self.block_size
        start = first
        while start < end:
            block_end = min(end, (start // block_size + 1) * block_size)
            key = (side, start)
            full = block_end - start == block_size
            boundary = self.hull_blocks.get(key) if full else None
            if boundary is None:
                part = slice(start - first, block_end - first)
                boundary = hull_boundary(hull_points(start, bid[part], ask[part]), side)
                if full:
                    self.hull_blocks[key] = boundary
            vertices.extend(boundary)
            start = block_end
        return hull_boundary(vertices, side)

    def project_history(self, first, starts, ends, prices, slopes, offsets, side, round_values):
        # [D4] 相同錨點的射線在重疊區間投影不變，只計算新納入的根。
        levels = np.empty(offsets.shape, dtype=float)
        levels_r = np.empty_like(levels)
        cached = self.ray_history[side]
        current = {}
        for row, (start, end, slope) in enumerate(zip(starts, ends, slopes)):
            key = (first + int(start), first + int(end))
            previous = cached.get(key)
            overlap = 0
            if previous is not None:
                previous_first, previous_levels, previous_rounded = previous
                shift = first - previous_first
                overlap = max(0, len(previous_levels) - shift)
                levels[row, :overlap] = previous_levels[shift:]
                levels_r[row, :overlap] = previous_rounded[shift:]
            tail = levels[row, overlap:]
            tail[:] = prices[start] + slope * offsets[row, overlap:]
            levels_r[row, overlap:] = round_values(tail).astype(float)
            current[key] = (first, levels[row], levels_r[row])
        self.ray_history[side] = current
        return levels, levels_r

    def select_line(self, ctx, first, bid, ask, prices, side, width):
        boundary = self.history_boundary(first, bid, ask, side)
        vertices = np.asarray([point[0] - first for point in boundary], dtype=int)
        starts, ends = vertices[:-1], vertices[1:]
        slopes = (prices[ends] - prices[starts]) / (ends - starts)
        right_slope = side * slopes > 0  # [D1] [D4]
        starts, ends, slopes = starts[right_slope], ends[right_slope], slopes[right_slope]
        if not len(starts):
            return None

        # [D4] 同時驗證各射線與整個歷史視窗，含首錨點之前。
        offsets = np.arange(len(prices))[None, :] - starts[:, None]
        round_values = np.frompyfunc(ctx.round_price, 1, 1)
        levels, levels_r = self.project_history(first, starts, ends, prices, slopes, offsets, side, round_values)
        prices_r = round_values(prices).astype(float)
        valid = (side * prices_r >= side * levels_r).all(axis=1)
        if not valid.any():
            return None

        # [D5] 首錨點之前的根不計觸線。只在每段連續觸線的第一根計一次。
        starts, ends, slopes = starts[valid], ends[valid], slopes[valid]
        in_ray = offsets[valid] >= 0
        levels = levels[valid]
        edges_r = np.empty_like(levels)
        edges_r[in_ray] = round_values(levels[in_ray] + side * width).astype(float)
        touched = np.zeros_like(in_ray)
        touched[in_ray] = (side * np.broadcast_to(prices_r, levels.shape)[in_ray]
                           <= side * edges_r[in_ray])
        counts = touched[:, 0].astype(int) + np.count_nonzero(
            touched[:, 1:] & ~touched[:, :-1], axis=1,
        )

        # [D1] [D6] 依歷史觸線次數、跨度、後錨點順序取首條。
        qualified = np.flatnonzero(counts >= self.params["min_touches"] - 1)
        if not len(qualified):
            return None
        best = max(qualified, key=lambda i: (counts[i], ends[i] - starts[i], ends[i]))
        start, end = int(starts[best]), int(ends[best])
        ray = Ray(first + start, first + end, float(prices[start]), float(prices[end]), float(slopes[best]))
        return LineChoice(ray, int(counts[best]), bool(touched[best, -1]))

    def manage_position(self, ctx, bars, position):
        if self.trade_signal is None:
            return None
        safety, signal_atr, opposite = self.trade_signal  # [D2] [E5]
        side = 1 if position.direction == "long" else -1
        safety_field = "low" if side == 1 else "high"
        safety_extreme = midpoint(bars[f"bid_{safety_field}"].to_numpy(), bars[f"ask_{safety_field}"].to_numpy())
        number = self.bar_number
        round_price = ctx.round_price
        safety_value = safety.value_at(number)
        # [X1] [X2] 穿越安全線才出場，相等可保留。
        broken = (isfinite(safety_extreme[-1])
                  and side * round_price(safety_extreme[-1]) < side * round_price(safety_value))

        reached = False
        if opposite is not None:
            # [X3] [X4] 對面線觸及含相等。
            opposite_field = "high" if side == 1 else "low"
            opposite_extreme = midpoint(bars[f"bid_{opposite_field}"].to_numpy(),
                                        bars[f"ask_{opposite_field}"].to_numpy())
            reached = (isfinite(opposite_extreme[-1])
                       and side * round_price(opposite_extreme[-1]) >= side * round_price(opposite.value_at(number)))

        if broken or reached:  # [X2] [X4] 同根出場訊號以安全線破線優先。
            snapshot = {"bar_number": number}
            record_pair(snapshot, f"mid_{safety_field}", safety_extreme[-1], safety_extreme[-2], round_price)
            record_ray(snapshot, "safety_line", safety, number, round_price)
            if opposite is not None:
                record_pair(snapshot, f"mid_{opposite_field}", opposite_extreme[-1], opposite_extreme[-2], round_price)
                record_ray(snapshot, "opposite_line", opposite, number, round_price)
            return Close("安全線破線" if broken else "觸及對面線", indicators=snapshot, fraction=1)

        # [S3] 多單核對買價收盤，空單核對賣價收盤。
        quote = "bid_close" if side == 1 else "ask_close"
        close_px = bars[quote].to_numpy()[-1]
        stop = safety_value - side * self.params["stop_atr"] * signal_atr
        stop_r = round_price(stop)
        if (isfinite(close_px)
                and side * round_price(position.stop) < side * stop_r < side * round_price(close_px)):
            return Modify(stop=stop)
        return None

    def on_bar(self, ctx):
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":  # [D3]
            return None
        p = self.params
        position = ctx.position
        need = max(p["line_lookback"] + 1, p["atr_period"] + 2)  # [D3]
        bars = ctx.bars("H4", 2 if position is not None else need)
        if not len(bars):
            return None
        close_times = bars["close_time"].to_numpy()
        current_time = close_times[-1]
        if current_time != ctx.now or (self.last_close_time is not None and current_time <= self.last_close_time):
            return None

        # [D3] 按收盤序列累加序號，跨休市時只計收到的 K 線。
        first_new = 0 if self.last_close_time is None else close_times.searchsorted(self.last_close_time, side="right")
        self.bar_number += len(close_times) - int(first_new)
        self.last_close_time = current_time
        if position is not None:
            return self.manage_position(ctx, bars, position)

        self.trade_signal = None
        if ctx.order is not None or len(bars) < need:  # [F2]
            return None
        return self.find_entry(ctx, bars)

    def find_entry(self, ctx, bars):
        p = self.params
        n = p["line_lookback"]
        atr_period = p["atr_period"]
        bid_open, ask_open = (bars[f"{quote}_open"].to_numpy() for quote in ("bid", "ask"))
        bid_low, ask_low = (bars[f"{quote}_low"].to_numpy() for quote in ("bid", "ask"))
        bid_high, ask_high = (bars[f"{quote}_high"].to_numpy() for quote in ("bid", "ask"))
        bid_close, ask_close = (bars[f"{quote}_close"].to_numpy() for quote in ("bid", "ask"))
        opens = midpoint(bid_open[-2:], ask_open[-2:])
        lows, highs = midpoint(bid_low, ask_low), midpoint(bid_high, ask_high)
        closes = midpoint(bid_close[-atr_period - 2:], ask_close[-atr_period - 2:])

        # [D3] [F2] 畫線極值、真實波幅所需價格與訊號 OHLC 均須有限。
        if (not np.isfinite(lows[-n - 1:]).all() or not np.isfinite(highs[-n - 1:]).all()
                or not np.isfinite(closes[:-2]).all() or not isfinite(closes[-1]) or not isfinite(opens[-1])):
            return None
        atr_window = slice(-atr_period - 2, -1)
        signal_atr = atr(highs[atr_window], lows[atr_window], closes[:-1], atr_period)
        round_price = ctx.round_price
        if not isfinite(signal_atr) or round_price(signal_atr) <= 0:
            return None

        # [E1] [E2] [E3] [E4] 同一根的取整開收盤只可能符合一個反彈方向。
        open_r, close_r = round_price(opens[-1]), round_price(closes[-1])
        if close_r == open_r:
            return None
        side = 1 if close_r > open_r else -1
        number = self.bar_number
        first = number - n
        self.hull_blocks = {key: block for key, block in self.hull_blocks.items() if key[1] >= first}
        width = p["touch_atr"] * signal_atr  # [D5]
        hist = slice(-n - 1, -1)
        extremes, bid, ask = (lows, bid_low, ask_low) if side == 1 else (highs, bid_high, ask_high)
        choice = self.select_line(ctx, first, bid[hist], ask[hist], extremes[hist], side, width)
        if choice is None:
            return None

        ray = choice.ray
        level = ray.value_at(number)
        level_r = round_price(level)
        extreme_r = round_price(extremes[-1])
        if side * extreme_r < side * level_r:  # [F1]
            return None
        # [D5] [E3] [E4] 須觸線、前一根未觸線，且達到含訊號根的總次數。
        edge_r = round_price(level + side * width)
        if side * extreme_r > side * edge_r or choice.previous_touch or choice.touches + 1 < p["min_touches"]:
            return None
        if side * close_r <= side * level_r:  # [E3] [E4]
            return None

        # [S1] [S2] [S4] 取整檢查安全線背面，委託使用止損原值。
        stop_offset = side * p["stop_atr"] * signal_atr
        stop = level - stop_offset
        if side * round_price(stop) >= side * level_r:
            return None

        # [X4] 對面線同樣依歷史窗口選出，之後才檢查訊號根是否尚未碰線。
        other, other_bid, other_ask = (highs, bid_high, ask_high) if side == 1 else (lows, bid_low, ask_low)
        other_choice = self.select_line(ctx, first, other_bid[hist], other_ask[hist], other[hist], -side, width)
        opposite = None
        if other_choice is not None:
            candidate = other_choice.ray
            if side * round_price(other[-1]) < side * round_price(candidate.value_at(number)):
                opposite = candidate

        snapshot = {"bar_number": number, "atr_method": "sma_true_range", "touch_width": width,
                    "touch_count_history": choice.touches, "touch_count": choice.touches + 1,
                    "min_touches": p["min_touches"], "previous_touch": choice.previous_touch,
                    "opposite_line_saved": opposite is not None}
        record_pair(snapshot, "mid_open", opens[-1], opens[-2], round_price)
        record_pair(snapshot, "mid_close", closes[-1], closes[-2], round_price)
        record_pair(snapshot, "mid_low" if side == 1 else "mid_high", extremes[-1], extremes[-2], round_price)
        record_ray(snapshot, "safety_line", ray, number, round_price)
        previous_level = ray.value_at(number - 1)
        record_pair(snapshot, "touch_band_edge", level + side * width, previous_level + side * width, round_price)
        record_pair(snapshot, "initial_stop", stop, previous_level - stop_offset, round_price)
        previous_window = slice(-atr_period - 2 - 1, -2)
        previous_close = midpoint(bid_close[previous_window], ask_close[previous_window])
        previous_atr = atr(highs[previous_window], lows[previous_window], previous_close, atr_period)
        record_pair(snapshot, "atr", signal_atr, previous_atr, round_price)
        if other_choice is not None:
            snapshot["opposite_touch_count_history"] = other_choice.touches
            snapshot["opposite_previous_touch"] = other_choice.previous_touch
            record_ray(snapshot, "opposite_line", candidate, number, round_price)
            record_pair(snapshot, "opposite_touch_band_edge", candidate.value_at(number) - side * width,
                        candidate.value_at(number - 1) - side * width, round_price)
            record_pair(snapshot, "mid_high" if side == 1 else "mid_low", other[-1], other[-2], round_price)

        self.trade_signal = (ray, signal_atr, opposite)  # [D2] [E5] [X4]
        # [P1] [P2] 回測設定提供每筆權益風險 2%，指令使用完整基礎倉位。
        return Open("long" if side == 1 else "short", stop=stop, target=None,
                    indicators=snapshot, size_factor=1)  # [E5] [X4]
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
