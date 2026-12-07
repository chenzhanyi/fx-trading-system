"""MACD 頂底背離固定點數反轉策略。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import ema


DEFAULTS = {
    "signal_minutes": 30,
    "fast": 12,
    "slow": 26,
    "pivot_span": 2,
    "stop_distance": 13,
    "target_distance": 20,
}

# 固定參數的上下限相同，與預設值的設定分開。
RANGES = {
    "signal_minutes": (30, 30),
    "fast": (12, 12),
    "slow": (26, 26),
    "pivot_span": (2, 2),
    "stop_distance": (13, 13),
    "target_distance": (20, 20),
}

ONE_MINUTE = np.timedelta64(1, "m")
NANOSECONDS_PER_MINUTE = int(ONE_MINUTE / np.timedelta64(1, "ns"))
POINT_SIZE = 0.0001


@dataclass(frozen=True)
class SignalBar:
    close_time: str
    high: float
    low: float
    high_r: float
    low_r: float
    macd: float | None


@dataclass(frozen=True)
class Pivot:
    close_time: str
    price: float
    price_r: float
    macd: float
    macd_r: float


def advance_ema(previous, initial_closes, mid_close, period, alpha):
    # [D3] 指標庫在首批收盤價上給出 SMA 種子，之後按指定公式增量推進。
    if previous is not None:
        return previous + alpha * (mid_close - previous)
    if len(initial_closes) == period:
        return float(ema(np.asarray(initial_closes), period)[-1])
    return None


class Strategy:
    title = "MACD 頂底背離固定點數反轉策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (
                isinstance(value, (bool, np.bool_, np.datetime64, np.timedelta64))
                or not isinstance(value, (int, float, np.integer, np.floating))
                or not lower <= value <= upper
            ):
                raise ValueError(f"{name} 的固定值為 {lower}，收到 {value!r}")

        self.signal_minutes = int(values["signal_minutes"])
        self.signal_interval_ns = self.signal_minutes * NANOSECONDS_PER_MINUTE
        self.fast_period = int(values["fast"])
        self.slow_period = int(values["slow"])
        self.fast_alpha = 2 / (self.fast_period + 1)
        self.slow_alpha = 2 / (self.slow_period + 1)
        self.pivot_span = int(values["pivot_span"])
        self.pivot_width = 2 * self.pivot_span + 1
        self.stop_gap = float(values["stop_distance"]) * POINT_SIZE
        self.target_gap = float(values["target_distance"]) * POINT_SIZE
        self.initial_closes = []
        self.fast_ema = None
        self.slow_ema = None
        self.pivot_window = []
        self.low_pivot = None
        self.high_pivot = None
        self.pending_entry_basis = None
        self.retained_signal = None

    def update_macd(self, mid_close):
        # [D3]
        if self.fast_ema is None or self.slow_ema is None:
            self.initial_closes.append(mid_close)
        self.fast_ema = advance_ema(
            self.fast_ema, self.initial_closes, mid_close, self.fast_period, self.fast_alpha
        )
        self.slow_ema = advance_ema(
            self.slow_ema, self.initial_closes, mid_close, self.slow_period, self.slow_alpha
        )
        if self.fast_ema is None or self.slow_ema is None:
            return None
        self.initial_closes.clear()
        return self.fast_ema - self.slow_ema

    def boundary_signals(self, ctx, now, bars):
        # [D2] 確認完整的 UTC 窗口，再由每根 M1 的中間價組合訊號 K 線。
        if len(bars) != self.signal_minutes:
            return False, False, None
        bar_starts = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        bar_ends = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if (
            bar_ends[-1] != now.to_datetime64()
            or not (bar_ends - bar_starts == ONE_MINUTE).all()
            or not (bar_starts[1:] == bar_ends[:-1]).all()
        ):
            return False, False, None

        quotes = tuple(
            bars[column].to_numpy(dtype=float)
            for column in ("bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close")
        )
        if not all(np.isfinite(series).all() for series in quotes):
            return False, False, None
        bid_high, ask_high, bid_low, ask_low, bid_close, ask_close = quotes
        high = float(((bid_high + ask_high) / 2).max())
        low = float(((bid_low + ask_low) / 2).min())
        mid_close = float((bid_close[-1] + ask_close[-1]) / 2)
        bar = SignalBar(
            now.isoformat(), high, low, ctx.round_price(high), ctx.round_price(low),
            self.update_macd(mid_close),
        )
        return self.confirm_pivots(ctx, bar)

    def confirm_pivots(self, ctx, bar):
        # [D4] 保留剛好足以確認下一個中心的窗口。
        window = self.pivot_window
        window.append(bar)
        if len(window) < self.pivot_width:
            return False, False, None
        if len(window) > self.pivot_width:
            del window[0]
        center = window[self.pivot_span]
        if center.macd is None:
            return False, False, None
        neighbors = window[:self.pivot_span] + window[self.pivot_span + 1:]
        is_low = center.low_r < min(neighbor.low_r for neighbor in neighbors)
        is_high = center.high_r > max(neighbor.high_r for neighbor in neighbors)
        if not (is_low or is_high):
            return False, False, None

        # [D1] [D5] 價格和 MACD 的低位反向變動為底背離，高位反向變動為頂背離。
        macd_r = ctx.round_price(center.macd)
        previous_low = previous_high = None
        bullish = bearish = False
        if is_low:
            previous_low = self.low_pivot
            bullish = previous_low is not None and (
                center.low_r < previous_low.price_r and macd_r > previous_low.macd_r
            )
            self.low_pivot = Pivot(center.close_time, center.low, center.low_r, center.macd, macd_r)
        if is_high:
            previous_high = self.high_pivot
            bearish = previous_high is not None and (
                center.high_r > previous_high.price_r and macd_r < previous_high.macd_r
            )
            self.high_pivot = Pivot(center.close_time, center.high, center.high_r, center.macd, macd_r)
        if not (bullish or bearish):
            return False, False, None

        snapshot = {
            "signal_time": bar.close_time,
            "pivot_time": center.close_time,
            "ema_seed": "sma",
            "ema_update": "previous_plus_alpha_delta",
            "bullish_divergence": bullish,
            "bearish_divergence": bearish,
            "low": center.low,
            "low_r": center.low_r,
            "high": center.high,
            "high_r": center.high_r,
        }
        for offset, neighbor in enumerate(window, start=-self.pivot_span):
            if offset == 0:
                continue
            side = "left" if offset < 0 else "right"
            label = f"{side}_{abs(offset)}"
            snapshot[f"low_{label}"] = neighbor.low
            snapshot[f"low_{label}_r"] = neighbor.low_r
            snapshot[f"high_{label}"] = neighbor.high
            snapshot[f"high_{label}_r"] = neighbor.high_r
        for label, previous in (("low", previous_low), ("high", previous_high)):
            if previous is not None:
                snapshot[f"{label}_prev_time"] = previous.close_time
                snapshot[f"{label}_prev"] = previous.price
                snapshot[f"{label}_prev_r"] = previous.price_r
                snapshot[f"{label}_macd"] = center.macd
                snapshot[f"{label}_macd_r"] = macd_r
                snapshot[f"{label}_macd_prev"] = previous.macd
                snapshot[f"{label}_macd_prev_r"] = previous.macd_r
        return bullish, bearish, snapshot

    def exit_prices(self, direction, basis):
        sign = 1 if direction == "long" else -1
        stop = basis - sign * self.stop_gap       # [S1]
        target = basis + sign * self.target_gap   # [X1] 觸價出場由引擎處理。
        return stop, target

    def on_bar(self, ctx):
        # [X3] 保留訊號只活到下一次 M1 判定。
        retained = self.retained_signal
        self.retained_signal = None
        # [S3] 市價單在下一根 M1 開盤執行，僅在隨後首次判定考慮校正。
        entry_basis = self.pending_entry_basis
        self.pending_entry_basis = None

        now = ctx.now
        bars = None
        bullish = bearish = False
        snapshot = None
        # [D2] 固定半小時整除 UTC 一日，故 Unix 時刻對該長度取餘即為邊界檢查。
        if now.value % self.signal_interval_ns == 0:
            bars = ctx.bars("M1", self.signal_minutes)
            bullish, bearish, snapshot = self.boundary_signals(ctx, now, bars)

        position = ctx.position
        if position is not None:  # [F1] [F2] 持倉時不開新倉。
            # [X2] 反向背離優先全平。雙向背離時仍有反向訊號。
            reverse_direction = None
            if position.direction == "long" and bearish:
                reverse_direction = "short"
            elif position.direction == "short" and bullish:
                reverse_direction = "long"
            if reverse_direction is not None:
                self.retained_signal = (reverse_direction, snapshot)  # [X3]
                return Close(reason="反向背離", indicators=snapshot)
            if entry_basis is not None and (  # [S3]
                ctx.round_price(entry_basis) != ctx.round_price(position.entry_price)
            ):
                stop, target = self.exit_prices(position.direction, position.entry_price)
                return Modify(stop=stop, target=target)
            return None

        if bullish and bearish:  # [F3]
            return None
        if bullish:  # [E1] [E3]
            direction = "long"
        elif bearish:  # [E2] [E3]
            direction = "short"
        elif retained is not None:  # [E3] [X3]
            direction, snapshot = retained
        else:
            return None

        # [S2] 多單以賣價收盤為基準，空單以買價收盤為基準。
        if bars is None:
            bars = ctx.bars("M1", 1)
        quote_column = "ask_close" if direction == "long" else "bid_close"
        basis = float(bars[quote_column].to_numpy()[-1])
        stop, target = self.exit_prices(direction, basis)
        self.pending_entry_basis = basis  # [S3]
        return Open(  # [E3] [P1]
            direction, stop=stop, target=target,
            indicators={**snapshot, "entry_basis": basis}, size_factor=1,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
