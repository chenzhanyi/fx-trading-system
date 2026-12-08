"""MACD 雙重背離與趨勢線突破。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema


DEFAULTS = {
    "swing_span": 2,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "stop_buffer": 0.1,
    "target_rr": 2.0,
    "size_factor": 1.0,
}
RANGES = {'swing_span': (1, 4), 'macd_fast': (8, 16), 'macd_slow': (20, 34), 'macd_signal': (5, 13), 'stop_buffer': (0.1, 0.5), 'target_rr': (1.5, 3.0), 'size_factor': (0.5, 1.0)}

POINT_SIZE = float("0.0001")  # 基本信息給定的 EURUSD 點值。
SWINGS_TO_KEEP = 2 + 1  # [D4]


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Bar:
    index: int
    high: Price | None
    low: Price | None
    close: Price | None
    bid_low: float
    ask_high: float
    bid_close: float
    ask_close: float
    macd_line: float
    signal_line: float
    histogram: float
    volume: int | float | None
    source: str | None


def price_pair(ctx, raw):
    # [D1]
    return Price(raw, ctx.round_price(raw)) if isfinite(raw) else None


def record_price(snapshot, name, value):
    if value is not None:
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def step_ema(value, period, samples, previous):
    # [D3] 以庫函數建立 SMA 種子，之後只更新本根的遞迴值。
    if not isfinite(value):
        samples.clear()
        return np.nan
    if isfinite(previous):
        alpha = 2 / (period + 1)
        return alpha * value + (1 - alpha) * previous
    samples.append(value)
    if len(samples) < period:
        return np.nan
    seeded_value = float(ema(np.asarray(samples), period)[-1])
    samples.clear()
    return seeded_value


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 須為布林值，收到 {value!r}")
            elif isinstance(value, (bool, np.bool_, np.timedelta64)) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise ValueError(f"{name} 須為數值，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            if integer_range and not isinstance(value, (int, np.integer)):
                raise ValueError(f"{name} 須為整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 須介於 {lower} 和 {upper} 之間，收到 {value!r}")
            if not isinstance(value, bool):
                values[name] = int(value) if integer_range else float(value)

        self.span = values["swing_span"]
        self.window_size = max(2, 2 * self.span + 1)
        self.fast_period = values["macd_fast"]
        self.slow_period = values["macd_slow"]
        self.signal_period = values["macd_signal"]
        self.stop_distance = values["stop_buffer"] * POINT_SIZE
        self.target_rr = values["target_rr"]
        self.size_factor = values["size_factor"]
        self.last_close_time = None
        self.bar_index = -1
        self.window = []
        self.swing_highs = []
        self.swing_lows = []
        self.fast_samples = []
        self.slow_samples = []
        self.signal_samples = []
        self.fast_ema = np.nan
        self.slow_ema = np.nan
        self.signal_ema = np.nan

    def on_bar(self, ctx):
        # [D1] 從首次判定的當前根起編號並推進指標。
        if ctx.timeframe != "M15" or ctx.symbol != "EURUSD":
            return None
        bars = ctx.bars("M15", self.window_size)
        if len(bars) == 0:
            return None
        times = bars["close_time"].to_numpy()
        if self.last_close_time is None:
            start = len(times) - 1
        else:
            start = times.searchsorted(self.last_close_time, side="right")
        if start == len(times):
            return None

        fields = ("bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close")
        bid_high, ask_high, bid_low, ask_low, bid_close, ask_close = (
            bars[name].to_numpy(dtype=float, na_value=np.nan)[start:] for name in fields
        )
        mid_high = (bid_high + ask_high) / 2
        mid_low = (bid_low + ask_low) / 2
        mid_close = (bid_close + ask_close) / 2
        times = times[start:]
        volumes = bars["volume"].to_numpy()[start:] if "volume" in bars else None
        sources = bars["source"].to_numpy()[start:] if "source" in bars else None

        instruction = None
        for i, close_time in enumerate(times):
            self.bar_index += 1  # [D1]
            close = float(mid_close[i])
            # [D3]
            self.fast_ema = step_ema(close, self.fast_period, self.fast_samples, self.fast_ema)
            self.slow_ema = step_ema(close, self.slow_period, self.slow_samples, self.slow_ema)
            macd_line = self.fast_ema - self.slow_ema
            self.signal_ema = step_ema(macd_line, self.signal_period, self.signal_samples, self.signal_ema)

            # [F6] 保留來源欄位的數值與來源代號。
            volume = volumes[i] if volumes is not None else None
            if isinstance(volume, np.generic):
                volume = volume.item()
            if isinstance(volume, bool) or not isinstance(volume, (int, float)):
                volume = None
            source = sources[i] if sources is not None else None
            bar = Bar(
                index=self.bar_index,
                high=price_pair(ctx, float(mid_high[i])),
                low=price_pair(ctx, float(mid_low[i])),
                close=price_pair(ctx, close),
                bid_low=float(bid_low[i]),
                ask_high=float(ask_high[i]),
                bid_close=float(bid_close[i]),
                ask_close=float(ask_close[i]),
                macd_line=macd_line,
                signal_line=self.signal_ema,
                histogram=macd_line - self.signal_ema,
                volume=volume,
                source=str(source) if isinstance(source, str) else None,
            )

            # [D4] 本根新確認的擺點在本次入場判定完成後才登記。
            # [E4] 只在當前根且空倉無掛單時判定入場。
            if i == len(times) - 1 and self.window and ctx.position is None and ctx.order is None:
                instruction = self.entry_signal(ctx, self.window[-1], bar)
            self.confirm_swings(bar)
            self.last_close_time = close_time
        return instruction

    def confirm_swings(self, bar):
        # [D2]
        self.window.append(bar)
        if len(self.window) < self.window_size:
            return
        if len(self.window) > self.window_size:
            del self.window[0]
        candidate = self.window[self.span]
        if candidate.high is not None and all(
            neighbor.high is not None and candidate.high.rounded > neighbor.high.rounded
            for neighbor in self.window if neighbor is not candidate
        ):
            self.swing_highs.append(candidate)
            del self.swing_highs[:-SWINGS_TO_KEEP]  # [D4]
        if candidate.low is not None and all(
            neighbor.low is not None and candidate.low.rounded < neighbor.low.rounded
            for neighbor in self.window if neighbor is not candidate
        ):
            self.swing_lows.append(candidate)
            del self.swing_lows[:-SWINGS_TO_KEEP]  # [D4]

    def entry_signal(self, ctx, previous, current):
        if previous.close is None or current.close is None:
            return None  # [E2] [E3]
        snapshot = {"ema_seed": "sma", "bar_index": current.index}
        record_price(snapshot, "close", current.close)
        record_price(snapshot, "close_prev", previous.close)

        # [E4] 兩個方向都完成判定後，僅在恰好有一個信號時發單。
        long_signal = self.direction_signal(ctx, previous, current, "long", 1, snapshot)
        short_signal = self.direction_signal(ctx, previous, current, "short", -1, snapshot)
        if (long_signal is None) == (short_signal is None):
            return None
        direction = "long" if long_signal is not None else "short"
        reference, stop = long_signal if long_signal is not None else short_signal

        # [X1] 多單的參考價減止損為正，空單為負，故可用同一式子算原價目標。
        target = reference + self.target_rr * (reference - stop)
        # [S2] 持倉期沿用開倉時的止損，交由引擎檢查止損和目標。
        # [P1] 按固定比例使用平台基礎倉位。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=self.size_factor)

    def direction_signal(self, ctx, previous, current, direction, sign, snapshot):
        long_side = direction == "long"
        # [E2] 多單從最近兩個擺高畫線。
        # [E3] 空單從最近兩個擺低畫線。
        anchors, divergence = (self.swing_highs, self.swing_lows) if long_side else (self.swing_lows, self.swing_highs)

        # [E1] 以同一對擺點的原價延伸趨勢線，再比較兩根收盤是否穿越。
        if len(anchors) < 2:
            return None
        a, b = anchors[-2:]
        anchor_a, anchor_b = (a.high, b.high) if long_side else (a.low, b.low)
        slope = (anchor_b.raw - anchor_a.raw) / (b.index - a.index)
        line_prev = price_pair(ctx, anchor_b.raw + (previous.index - b.index) * slope)
        line = price_pair(ctx, anchor_b.raw + (current.index - b.index) * slope)
        if line_prev is None or line is None:
            return None
        record_price(snapshot, f"{direction}_trendline_prev", line_prev)
        record_price(snapshot, f"{direction}_trendline", line)
        snapshot[f"{direction}_trend_a_index"] = a.index
        snapshot[f"{direction}_trend_b_index"] = b.index
        record_price(snapshot, f"{direction}_trend_a", anchor_a)
        record_price(snapshot, f"{direction}_trend_b", anchor_b)
        previous_inside = sign * previous.close.rounded <= sign * line_prev.rounded
        current_beyond = sign * current.close.rounded > sign * line.rounded
        if not (previous_inside and current_beyond):
            return None

        if not self.structure_reverses(sign, snapshot):  # [F1]
            return None
        if not self.divergence_with_lower_volume(ctx, divergence, direction, sign, snapshot):
            return None

        # [S1] 止損設在突破前的擺點外側。
        # [S2] 取最新已確認擺點的出場側報價作止損錨點。
        anchor = divergence[-1]
        stop_anchor = anchor.bid_low if long_side else anchor.ask_high
        stop = price_pair(ctx, stop_anchor - sign * self.stop_distance)
        entry = price_pair(ctx, current.ask_close if long_side else current.bid_close)
        if entry is None or stop is None:
            return None  # [E4]
        snapshot[f"{direction}_stop_anchor"] = stop_anchor
        snapshot[f"{direction}_stop_anchor_index"] = anchor.index
        record_price(snapshot, f"{direction}_entry", entry)
        record_price(snapshot, f"{direction}_stop", stop)
        if sign * entry.rounded <= sign * stop.rounded:  # [E4]
            return None
        return entry.raw, stop.raw

    def structure_reverses(self, sign, snapshot):
        # [F2]
        reversal = False
        for side, swings in (("high", self.swing_highs), ("low", self.swing_lows)):
            if len(swings) < 2:
                continue
            a, b = swings[-2:]
            price_a, price_b = (a.high, b.high) if side == "high" else (a.low, b.low)
            record_price(snapshot, f"structure_{side}_a", price_a)
            record_price(snapshot, f"structure_{side}_b", price_b)
            if sign * price_b.rounded > sign * price_a.rounded:
                reversal = True
        return reversal

    def divergence_with_lower_volume(self, ctx, swings, direction, sign, snapshot):
        # [F4] 最新配對的價格若已沿反轉方向移動，改用緊鄰的前一對。
        if len(swings) < 2:
            return False
        previous, latest = swings[-2:]
        long_side = direction == "long"
        previous_price, latest_price = (previous.low, latest.low) if long_side else (previous.high, latest.high)
        prefix = f"{direction}_div"
        record_price(snapshot, f"{prefix}_previous_swing", previous_price)
        record_price(snapshot, f"{prefix}_latest_swing", latest_price)
        if sign * latest_price.rounded > sign * previous_price.rounded:
            if len(swings) < SWINGS_TO_KEEP:
                return False
            a, b = swings[0], previous
        else:
            a, b = previous, latest

        price_a, price_b = (a.low, b.low) if long_side else (a.high, b.high)
        snapshot[f"{prefix}_a_index"] = a.index
        snapshot[f"{prefix}_b_index"] = b.index
        record_price(snapshot, f"{prefix}_price_a", price_a)
        record_price(snapshot, f"{prefix}_price_b", price_b)
        if sign * price_b.rounded >= sign * price_a.rounded:
            return False
        # [F3] MACD 柱、MACD 線與信號線都須出現同方向背離。
        for name, raw_a, raw_b in (
            ("histogram", a.histogram, b.histogram),
            ("macd_line", a.macd_line, b.macd_line),
            ("signal_line", a.signal_line, b.signal_line),
        ):
            value_a, value_b = price_pair(ctx, raw_a), price_pair(ctx, raw_b)
            if value_a is None or value_b is None:
                return False
            record_price(snapshot, f"{prefix}_{name}_a", value_a)
            record_price(snapshot, f"{prefix}_{name}_b", value_b)
            if sign * value_b.rounded <= sign * value_a.rounded:
                return False

        # [F5] [F6] 量值使用背離的同一對擺點，直接比較來源欄位。
        snapshot[f"{prefix}_source_a"] = a.source
        snapshot[f"{prefix}_source_b"] = b.source
        if not a.source or a.source != b.source or a.source == "mixed":
            return False
        volume_a, volume_b = a.volume, b.volume
        if volume_a is None or volume_b is None or not isfinite(volume_a) or not isfinite(volume_b):
            return False
        snapshot[f"{prefix}_volume_a"] = volume_a
        snapshot[f"{prefix}_volume_b"] = volume_b
        return volume_a >= 0 and volume_b >= 0 and volume_b < volume_a
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
