"""支阻清掃影線拒絕策略。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "level_lookback": 96,
    "swing_side": 2,
    "level_tolerance": 2,
    "min_touches": 2,
    "min_wick_ratio": 0.5,
    "stop_buffer": 0.1,
    "risk_reward": 2.0,
    "size_factor": 1.0,
}
RANGES = {'level_lookback': (48, 144), 'swing_side': (1, 4), 'level_tolerance': (1, 4), 'min_touches': (2, 4), 'min_wick_ratio': (0.5, 0.75), 'stop_buffer': (0.1, 0.5), 'risk_reward': (1.5, 2.5), 'size_factor': (0.5, 1.0)}

PIP_SIZE = float("0.0001")
QUOTE_STEP = float("0.00001")
HLC = ("high", "low", "close")
LEVEL_DTYPE = np.dtype([
    ("close_time", "datetime64[ns]"),
    ("level", float),
    ("level_r", float),
    ("lower", float),
    ("lower_r", float),
    ("upper", float),
    ("upper_r", float),
    ("touches", int),
])


def advance_levels(levels, times, extremes, extremes_r, closes_r,
                   first_new, side, polarity, tolerance, round_price):
    # [D2] 候選根的左側也必須仍在窗口內。
    levels = levels[levels["close_time"] >= times[side]]
    if first_new == len(times):
        return levels

    # [D2] 支撐比較低點，阻力將高點反向後做同樣的嚴格比較。
    left_edge = max(0, first_new - 2 * side)
    windows = np.lib.stride_tricks.sliding_window_view(
        polarity * extremes_r[left_edge:], 2 * side + 1,
    )
    centers = windows[:, side]
    swings = ((centers < windows[:, :side].min(axis=1))
              & (centers < windows[:, side + 1:].min(axis=1)))
    first_confirmation = left_edge + 2 * side

    for index in range(first_new, len(times)):
        # [D3] 新收盤越線時淘汰既有候選，等於線值仍有效。
        levels = levels[polarity * closes_r[index] >= polarity * levels["level_r"]]
        if index < first_confirmation or not swings[index - first_confirmation]:
            continue
        center = index - side
        level_r = extremes_r[center]

        # [D3] 新確認的同類擺動可測試舊線，即使它自身的候選線已失效。
        levels["touches"] += (levels["lower_r"] <= level_r) & (level_r <= levels["upper_r"])
        right_closes = closes_r[center + 1:index + 1]
        if np.any(polarity * right_closes < polarity * level_r):
            continue

        # [D3] 區間以取整後的線值為中心，新候選已有自身的一次測試。
        lower, upper = level_r - tolerance, level_r + tolerance
        candidate = np.array([(
            times[center], extremes[center], level_r,
            lower, round_price(lower), upper, round_price(upper), 1,
        )], dtype=LEVEL_DTYPE)
        levels = np.concatenate((levels, candidate))
    return levels


def level_snapshot(level):
    return {
        "level_close_time": np.datetime_as_string(level["close_time"], timezone="UTC"),
        "level": float(level["level"]),
        "level_r": float(level["level_r"]),
        "level_lower": float(level["lower"]),
        "level_lower_r": float(level["lower_r"]),
        "level_upper": float(level["upper"]),
        "level_upper_r": float(level["upper_r"]),
        "touches": int(level["touches"]),
    }


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            default = DEFAULTS[name]
            is_switch = isinstance(default, bool)
            if is_switch:
                if not isinstance(value, (bool, np.bool_)):
                    raise ValueError(f"{name} 必須是布林值")
                value = bool(value)
            elif (isinstance(value, (bool, np.bool_, np.timedelta64))
                  or not isinstance(value, (int, float, np.integer, np.floating))):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                values[name] = default
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            if integer_range and not is_switch and not isinstance(value, (int, np.integer)):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            if not is_switch:
                value = int(value) if integer_range else float(value)
            values[name] = value

        self.level_lookback = values["level_lookback"]
        self.swing_side = values["swing_side"]
        self.level_tolerance = values["level_tolerance"] * PIP_SIZE
        self.min_touches = values["min_touches"]
        self.min_wick_ratio = values["min_wick_ratio"]
        self.stop_buffer = values["stop_buffer"] * PIP_SIZE  # [S3]
        self.risk_reward = values["risk_reward"]
        self.size_factor = values["size_factor"]
        self.last_history_time = None
        self.history = np.empty((0, len(HLC)))
        self.history_r = np.empty((0, len(HLC)))
        self.supports = np.empty(0, dtype=LEVEL_DTYPE)
        self.resistances = np.empty(0, dtype=LEVEL_DTYPE)

    def on_bar(self, ctx):
        # [X3] 持倉沿用開倉時提交的止損及固定止盈。
        if ctx.position is not None:
            return None
        # [D1] [E4] 只在 EURUSD 的 M15 信號根收盤時判定。
        if ctx.timeframe != "M15" or ctx.symbol != "EURUSD":
            return None
        needed = self.level_lookback + 1
        bars = ctx.bars(ctx.timeframe, needed)
        if len(bars) < needed:
            return None
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if times[-1] != ctx.now.to_datetime64():
            return None
        history_times = times[:-1]

        # [D1] 已處理的歷史根沿用已取整的中間價，信號根留在支阻窗口之外。
        first_new = 0
        if self.last_history_time is not None:
            first_new = int(history_times.searchsorted(self.last_history_time, side="right"))
            if first_new and history_times[first_new - 1] != self.last_history_time:
                first_new = 0
        bid = np.column_stack(tuple(bars[f"bid_{field}"].to_numpy()[first_new:] for field in HLC))
        ask = np.column_stack(tuple(bars[f"ask_{field}"].to_numpy()[first_new:] for field in HLC))
        bid_opens = bars["bid_open"].to_numpy()
        ask_opens = bars["ask_open"].to_numpy()
        if not (np.isfinite(bid).all() and np.isfinite(ask).all()
                and np.isfinite(bid_opens[-1]) and np.isfinite(ask_opens[-1])):
            return None

        mid = bid * 0.5 + ask * 0.5
        mid_open = float(bid_opens[-1] * 0.5 + ask_opens[-1] * 0.5)
        round_price = ctx.round_price
        mid_r = np.array([round_price(value) for value in mid.ravel()]).reshape(mid.shape)
        mid_open_r = round_price(mid_open)
        if first_new:
            self.history = np.concatenate((self.history[-first_new:], mid[:-1]))
            self.history_r = np.concatenate((self.history_r[-first_new:], mid_r[:-1]))
        else:
            self.history = mid[:-1]
            self.history_r = mid_r[:-1]
            self.supports = np.empty(0, dtype=LEVEL_DTYPE)
            self.resistances = np.empty(0, dtype=LEVEL_DTYPE)

        highs, lows, closes = self.history.T
        highs_r, lows_r, closes_r = self.history_r.T
        self.supports = advance_levels(
            self.supports, history_times, lows, lows_r, closes_r,
            first_new, self.swing_side, 1, self.level_tolerance, round_price,
        )
        self.resistances = advance_levels(
            self.resistances, history_times, highs, highs_r, closes_r,
            first_new, self.swing_side, -1, self.level_tolerance, round_price,
        )
        self.last_history_time = history_times[-1]

        high_r, low_r, close_r = mid_r[-1]
        # [E3] 已取整的價格轉為整數報價單位，以十進制差值比較影線。
        open_ticks, high_ticks, low_ticks, close_ticks = (
            int(f"{value:.5f}".replace(".", ""))
            for value in (mid_open_r, high_r, low_r, close_r)
        )
        span = high_ticks - low_ticks
        if span <= 0:
            return None
        lower_wick = min(open_ticks, close_ticks) - low_ticks
        upper_wick = high_ticks - max(open_ticks, close_ticks)
        required_wick = span * self.min_wick_ratio

        support_r = self.supports["level_r"]
        resistance_r = self.resistances["level_r"]
        # [E1] 刺穿及收回同一條達到 [D3] 門檻的支撐，並滿足 [E3]。
        long_matches = self.supports[
            (self.supports["touches"] >= self.min_touches)
            & (low_r < support_r) & (support_r < close_r)
            & (mid_open_r >= support_r) & (lower_wick >= required_wick)
        ]
        # [E2] 刺穿及收回同一條達到 [D3] 門檻的阻力，並滿足 [E3]。
        short_matches = self.resistances[
            (self.resistances["touches"] >= self.min_touches)
            & (high_r > resistance_r) & (resistance_r > close_r)
            & (mid_open_r <= resistance_r) & (upper_wick >= required_wick)
        ]
        # [F1] 只接受一個方向。
        if bool(len(long_matches)) == bool(len(short_matches)):
            return None

        # [E5] 最接近開盤的合格支撐是最高支撐，合格阻力是最低阻力。
        # 由最新的候選排起，極值相同時取排序第一條。
        if len(long_matches):
            matches = long_matches[::-1]
            level = matches[np.argmax(matches["level_r"])]
            direction, polarity = "long", 1
            stop_anchor = float(bid[-1, 1])
            entry_reference = float(ask[-1, -1])
            # [S2] [S3] 多單止損低於信號根的買價最低價。
            stop = stop_anchor - self.stop_buffer
        else:
            matches = short_matches[::-1]
            level = matches[np.argmin(matches["level_r"])]
            direction, polarity = "short", -1
            stop_anchor = float(ask[-1, 0])
            entry_reference = float(bid[-1, -1])
            # [S1] [S3] 空單止損高於信號根的賣價最高價。
            stop = stop_anchor + self.stop_buffer

        # [X2] 以信號收盤的入場側報價與原始止損算風險。
        risk = polarity * (entry_reference - stop)
        # [X1] 固定止盈距離為風險乘 risk_reward，提交原始價格。
        target = entry_reference + polarity * risk * self.risk_reward

        indicators = level_snapshot(level)
        indicators.update({
            "open_px": mid_open,
            "open_px_r": mid_open_r,
            "stop_anchor": stop_anchor,
            "entry_reference": entry_reference,
            "stop": stop,
            "target": target,
            "risk": risk,
            "min_touches": self.min_touches,
            "min_wick_ratio": self.min_wick_ratio,
            "supports": [level_snapshot(candidate) for candidate in self.supports],
            "resistances": [level_snapshot(candidate) for candidate in self.resistances],
        })
        for field, value, value_r in zip(HLC, mid[-1], mid_r[-1]):
            indicators[field] = float(value)
            indicators[f"{field}_r"] = float(value_r)
        if np.isfinite(bid_opens[-2]) and np.isfinite(ask_opens[-2]):
            prev_open = float(bid_opens[-2] * 0.5 + ask_opens[-2] * 0.5)
            indicators["open_px_prev"] = prev_open
            indicators["open_px_prev_r"] = round_price(prev_open)
        for field, raw_column, rounded_column in zip(HLC, self.history.T, self.history_r.T):
            indicators[f"{field}_prev"] = float(raw_column[-1])
            indicators[f"{field}_prev_r"] = float(rounded_column[-1])
        high, low, close = mid[-1]
        indicators.update({
            "span": float(high - low),
            "span_r": span * QUOTE_STEP,
            "span_ticks": span,
            "lower_wick": float(min(mid_open, close) - low),
            "lower_wick_r": lower_wick * QUOTE_STEP,
            "lower_wick_ticks": lower_wick,
            "upper_wick": float(high - max(mid_open, close)),
            "upper_wick_r": upper_wick * QUOTE_STEP,
            "upper_wick_ticks": upper_wick,
            "required_wick": float((high - low) * self.min_wick_ratio),
            "required_wick_r": required_wick * QUOTE_STEP,
            "required_wick_ticks": required_wick,
            "history": {
                "high": highs.tolist(), "high_r": highs_r.tolist(),
                "low": lows.tolist(), "low_r": lows_r.tolist(),
                "close": closes.tolist(), "close_r": closes_r.tolist(),
            },
        })

        # [E4] [E5] 信號收盤發出市價指令，由引擎在首個可用 M1 開盤撮合。
        # [P1] 使用平台計算的基礎倉位乘以固定比例。
        return Open(direction, stop=stop, target=target, size_factor=self.size_factor,
                    indicators=indicators)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
