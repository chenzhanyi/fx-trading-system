"""EURUSD M1 的 MACD 頂底背離反轉策略。"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import ema


DEFAULTS = {
    "signal_minutes": 30,
    "fast": 12,
    "slow": 26,
    "pivot_span": 2,
    "warmup_bars": 130,
    "stop_distance": 13,
    "target_distance": 20,
}
RANGES = {'signal_minutes': (30, 30), 'fast': (9, 15), 'slow': (22, 30), 'pivot_span': (1, 3), 'warmup_bars': (130, 170), 'stop_distance': (10, 16), 'target_distance': (18, 24)}

PIP_SIZE = 0.0001
MINUTE = np.timedelta64(1, "m")
QUOTE_COLUMNS = (
    "bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close",
)


@dataclass(frozen=True)
class SignalBar:
    close_time: np.datetime64
    high: float
    high_r: float
    low: float
    low_r: float
    macd: float | None
    macd_r: float | None


def complete_signal_bars(m1, signal_minutes):
    # [D2] 以 UTC 邊界對應的 M1 收盤行定位窗口，再逐列核對開收盤時間。
    if len(m1) < signal_minutes:
        return []
    starts = m1["open_time"].to_numpy(dtype="datetime64[ns]")
    ends = m1["close_time"].to_numpy(dtype="datetime64[ns]")
    close_minutes = ends.astype("datetime64[m]")
    boundaries = (ends == close_minutes) & (close_minutes.astype(np.int64) % signal_minutes == 0)
    boundary_rows = np.flatnonzero(boundaries)
    boundary_rows = boundary_rows[boundary_rows >= signal_minutes - 1]
    offsets = np.arange(1 - signal_minutes, 1)
    windows = boundary_rows[:, None] + offsets
    expected_ends = ends[boundary_rows, None] + offsets * MINUTE
    complete = ((ends[windows] == expected_ends) & (starts[windows] == expected_ends - MINUTE)).all(axis=1)
    windows = windows[complete]
    boundary_rows = boundary_rows[complete]

    quotes = m1[list(QUOTE_COLUMNS)].to_numpy(dtype=float)[windows]
    finite = np.isfinite(quotes).all(axis=(1, 2))
    quotes = quotes[finite]
    mid = (quotes[:, :, ::2] + quotes[:, :, 1::2]) / 2
    highs = mid[:, :, 0].max(axis=1)
    lows = mid[:, :, 1].min(axis=1)
    closes = mid[:, -1, 2]
    return list(zip(ends[boundary_rows[finite]], highs, lows, closes))


def next_ema(previous, period, alpha, seed_closes, close_px):
    # [D3] 沿用指標庫的 SMA 種子，遞迴按規則單指定的運算順序增量更新。
    if previous is not None:
        return previous + alpha * (close_px - previous)
    if len(seed_closes) == period:
        return float(ema(seed_closes, period)[-1])
    return None


def signal_snapshot(center, neighbors, span, prior_low, prior_high, signal_time, bullish, bearish):
    snapshot = {
        "signal_time": str(signal_time),
        "pivot_time": str(center.close_time),
        "ema_seed": "sma",
        "ema_update": "prev + alpha * (close - prev)",
        "high": center.high,
        "high_r": center.high_r,
        "low": center.low,
        "low_r": center.low_r,
        "macd": center.macd,
        "macd_r": center.macd_r,
        "bullish": bullish,
        "bearish": bearish,
    }
    for offset, bar in enumerate(neighbors):
        side = f"left_{span - offset}" if offset < span else f"right_{offset - span + 1}"
        snapshot[f"high_{side}"] = bar.high
        snapshot[f"high_{side}_r"] = bar.high_r
        snapshot[f"low_{side}"] = bar.low
        snapshot[f"low_{side}_r"] = bar.low_r
    if prior_low is not None:
        snapshot.update(
            low_prev=prior_low.low,
            low_prev_r=prior_low.low_r,
            macd_low_prev=prior_low.macd,
            macd_low_prev_r=prior_low.macd_r,
            low_prev_time=str(prior_low.close_time),
        )
    if prior_high is not None:
        snapshot.update(
            high_prev=prior_high.high,
            high_prev_r=prior_high.high_r,
            macd_high_prev=prior_high.macd,
            macd_high_prev_r=prior_high.macd_r,
            high_prev_time=str(prior_high.close_time),
        )
    return snapshot


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if name not in RANGES:
                if type(value) is not type(default) or value != default:
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if type(default) is bool:
                allowed_types = (bool,)
            elif type(lower) is int and type(upper) is int:
                allowed_types = (int,)
            else:
                allowed_types = (int, float)
            if type(value) not in allowed_types:
                raise ValueError(f"{name} 的型別須為 {allowed_types}，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower!r} 和 {upper!r}，收到 {value!r}")

        self.signal_minutes = values["signal_minutes"]
        self.fast = values["fast"]
        self.slow = values["slow"]
        self.pivot_span = values["pivot_span"]
        self.warmup_bars = values["warmup_bars"]
        self.stop_offset = values["stop_distance"] * PIP_SIZE  # [S1]
        self.target_offset = values["target_distance"] * PIP_SIZE  # [X1]
        self.fast_alpha = 2 / (self.fast + 1)  # [D3]
        self.slow_alpha = 2 / (self.slow + 1)
        self.initialized = False
        self.last_signal_close = None
        self.bars_seen = 0
        self.seed_closes = []
        self.fast_ema = None
        self.slow_ema = None
        self.pivot_window = []
        self.last_low_pivot = None
        self.last_high_pivot = None
        self.pending_direction = None
        self.pending_snapshot = None
        self.entry_reference = None

    def advance_signal_bar(self, ctx, data):
        close_time, high, low, close_px = data
        # [D6] 每個完整區間至多納入一次。加入前的根數決定可否發訊號。
        if self.last_signal_close is not None and close_time <= self.last_signal_close:
            return False, False, None
        self.last_signal_close = close_time
        ready = self.bars_seen >= self.warmup_bars
        self.bars_seen += 1

        # [D3] 快慢 EMA 延續上一根有效訊號 K 線的狀態。
        close_px = float(close_px)
        if self.slow_ema is None:
            self.seed_closes.append(close_px)
        self.fast_ema = next_ema(self.fast_ema, self.fast, self.fast_alpha, self.seed_closes, close_px)
        self.slow_ema = next_ema(self.slow_ema, self.slow, self.slow_alpha, self.seed_closes, close_px)
        macd = None
        macd_r = None
        if self.slow_ema is not None:
            macd = self.fast_ema - self.slow_ema
            macd_r = ctx.round_price(macd)

        # [D4] 僅保留確認下一個中心所需的左右鄰線，價格取整後嚴格比較。
        high, low = float(high), float(low)
        bar = SignalBar(close_time, high, ctx.round_price(high), low, ctx.round_price(low), macd, macd_r)
        window = self.pivot_window
        window.append(bar)
        span = self.pivot_span
        width = 2 * span + 1
        if len(window) > width:
            window.pop(0)
        if len(window) < width or window[span].macd is None:
            return False, False, None
        center = window[span]
        neighbors = window[:span] + window[span + 1:]
        is_low_pivot = center.low_r < min(bar.low_r for bar in neighbors)
        is_high_pivot = center.high_r > max(bar.high_r for bar in neighbors)

        # [D1] [D5] 各自與最近一次同類擺點比較，並登記本次確認的擺點。
        bullish = bearish = False
        prior_low = prior_high = None
        if is_low_pivot:
            prior_low = self.last_low_pivot
            if prior_low is not None:
                lower_low = center.low_r < prior_low.low_r
                higher_macd = center.macd_r > prior_low.macd_r
                bullish = lower_low and higher_macd
            self.last_low_pivot = center
        if is_high_pivot:
            prior_high = self.last_high_pivot
            if prior_high is not None:
                higher_high = center.high_r > prior_high.high_r
                lower_macd = center.macd_r < prior_high.macd_r
                bearish = higher_high and lower_macd
            self.last_high_pivot = center

        if not ready or not (bullish or bearish):  # [D6]
            return False, False, None
        snapshot = signal_snapshot(center, neighbors, span, prior_low, prior_high, close_time, bullish, bearish)
        return bullish, bearish, snapshot

    def exit_levels(self, direction, reference):
        sign = 1 if direction == "long" else -1
        stop = reference - sign * self.stop_offset  # [S1]
        target = reference + sign * self.target_offset  # [X1]
        return stop, target

    def on_bar(self, ctx):
        # [X3] 原保留訊號僅可供本次判定使用。
        pending_direction = self.pending_direction
        pending_snapshot = self.pending_snapshot
        self.pending_direction = None
        self.pending_snapshot = None

        now = ctx.now
        utc_now = now.tz_convert("UTC") if now.tzinfo is not None else now
        first = not self.initialized
        m1 = None
        bullish, bearish, snapshot = False, False, None
        # [D2] [D6] 開局取一次預熱歷史，其後僅在 UTC 訊號邊界取完整窗口。
        if first or (
            utc_now.minute % self.signal_minutes == 0
            and not (utc_now.second or utc_now.microsecond or utc_now.nanosecond)
        ):
            count = (self.warmup_bars + 1) * self.signal_minutes if first else self.signal_minutes
            m1 = ctx.bars("M1", count)
            bars = complete_signal_bars(m1, self.signal_minutes)
            decision_time = now.to_datetime64()
            if first:
                history = [bar for bar in bars if bar[0] < decision_time]
                for bar in history[-self.warmup_bars:]:
                    self.advance_signal_bar(ctx, bar)
                self.initialized = True
            if bars and bars[-1][0] == decision_time:
                bullish, bearish, snapshot = self.advance_signal_bar(ctx, bars[-1])

        # [S3] 市價開倉於下一根 M1 開盤執行，只有該次收盤仍在的倉位需校正。
        entry_reference = self.entry_reference
        self.entry_reference = None
        position = ctx.position
        if position is not None:  # [F1] [F2]
            # [X2] 持倉時，反向訊號優先平倉。
            if (position.direction == "long" and bearish) or (position.direction == "short" and bullish):
                self.pending_direction = "short" if position.direction == "long" else "long"  # [X3]
                self.pending_snapshot = snapshot.copy()
                return Close(reason="MACD 反向背離", indicators=snapshot)
            if entry_reference is not None and ctx.round_price(entry_reference) != ctx.round_price(position.entry_price):
                stop, target = self.exit_levels(position.direction, position.entry_price)  # [S3]
                return Modify(stop=stop, target=target)
            return None

        if bullish and bearish:  # [F3]
            return None
        if bullish:  # [E1] [E3]
            direction = "long"
        elif bearish:  # [E2] [E3]
            direction = "short"
        elif pending_direction is not None:  # [E3] [X3]
            direction = pending_direction
            snapshot = pending_snapshot
        else:
            return None

        if m1 is None:
            m1 = ctx.bars("M1", 1)  # [S2]
        quote_column = "ask_close" if direction == "long" else "bid_close"  # [S2]
        reference = float(m1[quote_column].to_numpy()[-1])
        stop, target = self.exit_levels(direction, reference)
        self.entry_reference = reference  # [S3]
        return Open(
            direction, stop=stop, target=target,
            indicators={**snapshot, "entry_reference": reference},
            size_factor=1,  # [P1]
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
