from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr_series, ema


DEFAULTS = {
    "ema_period": 50,
    "atr_period": 14,
    "atr_body_ratio": 0.5,
    "min_swings": 2,
    "swing_span": 1,
    "stop_offset": 0.1,
    "target_r": 1.4,
}

RANGES = {
    "ema_period": (50, 50),
    "atr_period": (14, 14),
    "atr_body_ratio": (0.5, 0.5),
    "min_swings": (2, 2),
    "swing_span": (1, 1),
    "stop_offset": (0.1, 0.1),
    "target_r": (1.4, 1.4),
}

POINT_VALUE = 0.0001  # [D1] [S3] EURUSD 的點值。


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price(ctx, value):
    # [D1]
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else np.nan)


@dataclass(frozen=True)
class Bar:
    index: int
    open_px: float
    high: Price
    low: Price
    close: Price
    average: Price
    bid_close: float
    ask_close: float


@dataclass(frozen=True)
class Swing:
    index: int
    kind: int
    extreme: Price


@dataclass
class Candidate:
    swings: tuple[Swing, ...]
    first_anchor: Swing
    last_anchor: Swing
    slope: float
    active: bool

    def line_at(self, ctx, index):
        # [D6]
        return price(ctx, self.first_anchor.extreme.raw + self.slope * (index - self.first_anchor.index))


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (isinstance(value, (bool, np.bool_)) or
                    not isinstance(value, (int, float, np.integer, np.floating)) or
                    not lower <= value <= upper):
                raise ValueError(f"{name} 固定為 {lower}")
            values[name] = int(value) if isinstance(lower, int) else float(value)

        self.params = values
        self.pivot_window = 2 * values["swing_span"] + 1
        self.group_length = 2 * values["min_swings"] + 1
        self.lookback = max(values["ema_period"], values["atr_period"] + 1, self.pivot_window)
        self.bar_capacity = max(values["atr_period"] + 2, self.pivot_window)
        self.alpha = 2 / (values["ema_period"] + 1)
        self.last_close_time = None
        self.bar_index = -1
        self.recent_bars = []
        self.ema_value = np.nan
        self.ema_seed_values = []
        self.swings = []
        self.candidates = {1: None, -1: None}
        self.last_ema_failure = {1: -1, -1: -1}

    def update_ema(self, close_px):
        # [D2] 以指標庫初始化，之後從前值延續同一序列。
        if not isfinite(close_px):
            self.ema_seed_values.clear()
            self.ema_value = np.nan
        elif isfinite(self.ema_value):
            self.ema_value = self.alpha * close_px + (1 - self.alpha) * self.ema_value
        else:
            self.ema_seed_values.append(close_px)
            period = self.params["ema_period"]
            if len(self.ema_seed_values) == period:
                self.ema_value = float(ema(np.asarray(self.ema_seed_values), period)[-1])
                self.ema_seed_values.clear()
        return self.ema_value

    def confirm_swing(self):
        # [D4]
        if len(self.recent_bars) < self.pivot_window:
            return False
        span = self.params["swing_span"]
        window = self.recent_bars[-self.pivot_window:]
        center = window[span]
        neighbors = window[:span] + window[span + 1:]
        is_high = all(center.high.rounded > bar.high.rounded for bar in neighbors)
        is_low = all(center.low.rounded < bar.low.rounded for bar in neighbors)
        if is_high == is_low:
            return False
        swing = Swing(center.index, 1, center.high) if is_high else Swing(center.index, -1, center.low)

        # [D6] 交替保留擺點，同類只在取整後更極端時替換。
        if self.swings and self.swings[-1].kind == swing.kind:
            retained = self.swings[-1]
            if swing.kind * swing.extreme.rounded <= swing.kind * retained.extreme.rounded:
                return False
            self.swings[-1] = swing
        else:
            self.swings.append(swing)
            if len(self.swings) > self.group_length + 1:
                del self.swings[0]
        return True

    def update_candidate(self, ctx, bar, side):
        # [D5] [D6] 找出最新以低點（多單）或高點（空單）結尾的相鄰擺點組。
        end = len(self.swings)
        if self.swings[-1].kind == side:
            end -= 1
        if end < self.group_length:
            self.candidates[side] = None
            return
        group = tuple(self.swings[end - self.group_length:end])
        origin, impulse_end = group[:2]
        first, last = group[1::2][-2:]
        if (side * impulse_end.extreme.rounded <= side * origin.extreme.rounded or
                side * last.extreme.rounded > side * first.extreme.rounded):
            self.candidates[side] = None
            return
        slope = (last.extreme.raw - first.extreme.raw) / (last.index - first.index)

        # [D8] 同一對錨點保留原狀態，整理的末端擺點仍可更新。
        previous = self.candidates[side]
        candidate = Candidate(group, first, last, slope, False)
        if previous is not None and (first.index, last.index) == (
                previous.first_anchor.index, previous.last_anchor.index):
            candidate.active = previous.active
        else:
            line = candidate.line_at(ctx, bar.index)
            candidate.active = side * bar.close.rounded <= side * line.rounded
        self.candidates[side] = candidate

    def check_breakouts(self, ctx, previous, bar, can_enter):
        instruction = None
        for side, candidate in self.candidates.items():
            if candidate is None or not candidate.active:
                continue
            line = candidate.line_at(ctx, bar.index)
            # [D8] [E1] [E2] 首次收在線外即用完這組錨點，持倉中及歷史預熱同樣更新。
            if not side * bar.close.rounded > side * line.rounded:
                continue
            candidate.active = False
            if not can_enter:
                continue

            line_prev = candidate.line_at(ctx, previous.index)
            if side == 1:
                crossed = previous.close.rounded <= line_prev.rounded  # [E1]
            else:
                crossed = previous.close.rounded >= line_prev.rounded  # [E2]
            if not crossed:
                continue
            if not side * bar.close.rounded > side * bar.average.rounded:  # [F1]
                continue
            if self.last_ema_failure[side] > candidate.swings[1].index:  # [D7] [F2]
                continue
            instruction = self.entry(ctx, side, candidate, previous, bar, line_prev, line)
        return instruction

    def entry(self, ctx, side, candidate, previous, bar, line_prev, line):
        # [D3] 只在突破通過方向及回調檢查時，計算本根及前根 ATR。
        highs = np.array([sample.high.raw for sample in self.recent_bars])
        lows = np.array([sample.low.raw for sample in self.recent_bars])
        closes = np.array([sample.close.raw for sample in self.recent_bars])
        atr_values = atr_series(highs, lows, closes, self.params["atr_period"], method="sma")

        # [E3]
        body = price(ctx, abs(bar.close.raw - bar.open_px))
        ratio = self.params["atr_body_ratio"]
        threshold = price(ctx, atr_values[-1] * ratio)
        if not body.rounded >= threshold.rounded:
            return None

        # [S1] [S2] [S3] 同一取整價以未取整極值決定止損錨點。
        stop_swings = candidate.swings[2::2]
        stop_swing = min(stop_swings, key=lambda swing: (
            side * swing.extreme.rounded, side * swing.extreme.raw))
        stop = price(ctx, stop_swing.extreme.raw - side * self.params["stop_offset"] * POINT_VALUE)

        # [X2] 多單用賣價，空單用買價。送給引擎的止損、止盈維持原值。
        reference = price(ctx, bar.ask_close if side == 1 else bar.bid_close)
        if not side * reference.rounded > side * stop.rounded:
            return None
        distance = abs(reference.raw - stop.raw)
        target = reference.raw + side * self.params["target_r"] * distance  # [X1] [X2]

        values = {
            "close": bar.close, "close_prev": previous.close,
            "high": bar.high, "high_prev": previous.high,
            "low": bar.low, "low_prev": previous.low,
            "ema": bar.average, "ema_prev": previous.average,
            "trendline": line, "trendline_prev": line_prev,
            "body": body, "body_prev": price(ctx, abs(previous.close.raw - previous.open_px)),
            "atr": price(ctx, atr_values[-1]), "atr_prev": price(ctx, atr_values[-2]),
            "atr_body_threshold": threshold, "atr_body_threshold_prev": price(ctx, atr_values[-2] * ratio),
            "entry_reference": reference,
            "entry_reference_prev": price(ctx, previous.ask_close if side == 1 else previous.bid_close),
            "stop": stop, "impulse_start": candidate.swings[0].extreme,
            "line_first_anchor": candidate.first_anchor.extreme, "line_last_anchor": candidate.last_anchor.extreme,
        }
        indicators = {
            "ema_seed": "sma",
            "atr_method": "sma",
            "bar_index": bar.index,
            "bar_index_prev": previous.index,
            "last_ema_failure_index": self.last_ema_failure[side],
            "impulse_end_index": candidate.swings[1].index,
            "line_first_anchor_index": candidate.first_anchor.index,
            "line_last_anchor_index": candidate.last_anchor.index,
            "stop_anchor_index": stop_swing.index,
            "target": target,
        }
        for swing_number, swing in enumerate(stop_swings, start=1):
            values[f"stop_swing_{swing_number}"] = swing.extreme
            indicators[f"stop_swing_{swing_number}_index"] = swing.index
        for name, value in values.items():
            indicators[name] = value.raw if isfinite(value.raw) else None
            indicators[f"{name}_r"] = value.rounded if isfinite(value.rounded) else None

        # [P1] [P2] 基礎風險由平台設定，每次用全額基礎倉位。
        # [E4] [S3] [X2] 市價單附固定止損與止盈，由引擎成交及出場。
        return Open("long" if side == 1 else "short", stop=stop.raw, target=target,
                    size_factor=1, indicators=indicators)

    def on_bar(self, ctx):
        # [D1]
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            return None
        frame = ctx.bars(ctx.timeframe, self.lookback)
        if len(frame) == 0:
            return None
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0 if self.last_close_time is None else times.searchsorted(self.last_close_time, side="right")
        if start == len(times):
            return None
        bid_close = frame["bid_close"].to_numpy(dtype=float, na_value=np.nan)[start:]
        ask_close = frame["ask_close"].to_numpy(dtype=float, na_value=np.nan)[start:]
        mids = {"close": (bid_close + ask_close) / 2}
        for field in ("open", "high", "low"):
            bid = frame[f"bid_{field}"].to_numpy(dtype=float, na_value=np.nan)[start:]
            ask = frame[f"ask_{field}"].to_numpy(dtype=float, na_value=np.nan)[start:]
            mids[field] = (bid + ask) / 2

        signal_time = ctx.now.to_datetime64()
        flat = ctx.position is None and ctx.order is None  # [F3]
        instruction = None
        for i, close_time in enumerate(times[start:]):
            self.bar_index += 1
            previous = self.recent_bars[-1] if self.recent_bars else None
            close_px = float(mids["close"][i])
            bar = Bar(self.bar_index, float(mids["open"][i]), price(ctx, mids["high"][i]),
                      price(ctx, mids["low"][i]), price(ctx, close_px), price(ctx, self.update_ema(close_px)),
                      float(bid_close[i]), float(ask_close[i]))
            self.recent_bars.append(bar)
            if len(self.recent_bars) > self.bar_capacity:
                del self.recent_bars[0]

            # [D7] 只須記下各方向最近一次觸線或缺值的序號。
            if not bar.low.rounded > bar.average.rounded:
                self.last_ema_failure[1] = bar.index
            if not bar.high.rounded < bar.average.rounded:
                self.last_ema_failure[-1] = bar.index

            # [D8] 先判突破，再處理這根新確認的擺點。
            can_enter = previous is not None and flat and close_time == signal_time
            order = self.check_breakouts(ctx, previous, bar, can_enter)
            if order is not None:
                instruction = order
            if self.confirm_swing():
                self.update_candidate(ctx, bar, 1)
                self.update_candidate(ctx, bar, -1)
            self.last_close_time = close_time
        return instruction
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
