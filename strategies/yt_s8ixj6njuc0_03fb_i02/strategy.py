"""50／100 SMA 壓縮入場與擴張後收斂出場。"""

from __future__ import annotations

from math import isfinite, nan
from typing import NamedTuple

from fx.backtest.strategy import Close, Open
from fx.indicators import atr, sma


DEFAULTS = {
    "fast": 50,
    "slow": 100,
    "atr_period": 14,
    "cross_window": 3,
    "slope_lookback": 3,
    "compression_atr": 0.8,
    "proximity_atr": 0.5,
    "expansion_atr": 1.5,
    "stop_atr": 0.5,
    "size_factor": 1.0,
}
RANGES = {'fast': (40, 60), 'slow': (90, 110), 'atr_period': (10, 20), 'cross_window': (1, 5), 'slope_lookback': (2, 5), 'compression_atr': (0.5, 1.0), 'proximity_atr': (0.25, 0.75), 'expansion_atr': (1.2, 2.0), 'stop_atr': (0.25, 0.75), 'size_factor': (0.5, 1.0)}


class Price(NamedTuple):
    raw: float
    rounded: float


class Lines(NamedTuple):
    fast: Price
    slow: Price


def midpoint(bars, field, start=0):
    # [D3] 逐欄取同一根 K 線的買賣價中間值。
    bid = bars[f"bid_{field}"].to_numpy(dtype=float, na_value=nan)[start:]
    ask = bars[f"ask_{field}"].to_numpy(dtype=float, na_value=nan)[start:]
    return (bid + ask) / 2


def price(raw, round_price):
    # [D2] 缺值保留為 NaN，使涉及該值的大小比較不成立。
    # [D4] 有效價位依引擎的價格取整口徑處理。
    raw = float(raw)
    return Price(raw, round_price(raw) if isfinite(raw) else nan)


def distance(left, right, round_price):
    # [D4] 距離用已取整的端點計算，再取整一次。
    difference = price(abs(left.rounded - right.rounded), round_price)
    return Price(abs(left.raw - right.raw), difference.rounded)


def crossing(current, previous):
    # [D4] 換側必須嚴格穿越，前一根允許相等。
    if current.fast.rounded > current.slow.rounded and previous.fast.rounded <= previous.slow.rounded:
        return "long"
    if current.fast.rounded < current.slow.rounded and previous.fast.rounded >= previous.slow.rounded:
        return "short"
    return None


def record_price(snapshot, name, value):
    snapshot[name] = value.raw if isfinite(value.raw) else None
    snapshot[f"{name}_r"] = value.rounded if isfinite(value.rounded) else None


class Strategy:
    def __init__(self, **params):
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")

            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")

            bounds = RANGES.get(name)
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = bounds
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間（含端點）")
            self.params[name] = value

        # [D2] 交叉回看還需要最早被檢查那一根的前一根。
        self.line_count = max(self.params["cross_window"], self.params["slope_lookback"]) + 1
        self.lookback = max(self.params["slow"] + self.line_count - 1, self.params["atr_period"] + 1)
        self.recent_lines = {}
        # [X2] 依實際入場時刻識別持倉，擴張時刻只保留至該筆平倉。
        self.entry_time = None
        self.expanded_at = None

    def line_values(self, closes, close_times, round_price):
        p = self.params
        recent_lines = {}
        first_end = len(closes) - len(close_times) + 1
        for end, close_time in enumerate(close_times, start=first_end):
            values = self.recent_lines.get(close_time)
            if values is None:
                # [D1] 每條 SMA 只使用該根所屬的窗口。
                # [D3] 窗口輸入為中間價收盤，窗口外的缺值不影響該線值。
                fast = sma(closes[end - p["fast"]:end], p["fast"])[-1]
                slow = sma(closes[end - p["slow"]:end], p["slow"])[-1]
                values = Lines(price(fast, round_price), price(slow, round_price))
            recent_lines[close_time] = values
        self.recent_lines = recent_lines
        return list(recent_lines.values())

    def snapshot(self, lines, atr_bars, atr_now, round_price, entry):
        p = self.params
        highs, lows, closes = atr_bars
        atr_prev = atr(highs[:-1], lows[:-1], closes[:-1], p["atr_period"])
        snapshot = {"atr_method": "sma"}

        checked_lines = lines if entry else lines[-2:]
        for lag, values in enumerate(reversed(checked_lines)):
            suffix = "" if lag == 0 else "_prev" if lag == 1 else f"_lag_{lag}"
            record_price(snapshot, f"fast{suffix}", values.fast)
            record_price(snapshot, f"slow{suffix}", values.slow)

        for lag, atr_value in enumerate((atr_now, atr_prev)):
            suffix = "" if lag == 0 else "_prev"
            values = lines[-1 - lag]
            close_px = price(closes[-1 - lag], round_price)
            record_price(snapshot, f"close{suffix}", close_px)
            record_price(snapshot, f"gap{suffix}", distance(values.fast, values.slow, round_price))
            record_price(snapshot, f"atr{suffix}", price(atr_value, round_price))
            record_price(snapshot, f"compression_limit{suffix}", price(atr_value * p["compression_atr"], round_price))
            record_price(snapshot, f"expansion_limit{suffix}", price(atr_value * p["expansion_atr"], round_price))
            if entry:
                record_price(snapshot, f"price_distance{suffix}", distance(close_px, values.fast, round_price))
                record_price(snapshot, f"proximity_limit{suffix}", price(atr_value * p["proximity_atr"], round_price))
        return snapshot

    def on_bar(self, ctx):
        # [D2] 按固定 H4 判定週期取已收盤資料。
        if ctx.timeframe != "H4":
            return None

        bars = ctx.bars(ctx.timeframe, self.lookback)
        # [D2] 未達所需根數時沒有信號，也不更新擴張狀態。
        if len(bars) < self.lookback:
            return None

        position = ctx.position
        entry_time = position.entry_time if position is not None else None
        # [X2] 持倉變更時清除上一筆的擴張時刻。
        if entry_time != self.entry_time:
            self.entry_time = entry_time
            self.expanded_at = None

        p = self.params
        round_price = ctx.round_price
        closes = midpoint(bars, "close")
        close_times = bars["close_time"].tail(self.line_count).to_numpy()
        lines = self.line_values(closes, close_times, round_price)
        current, previous = lines[-1], lines[-2]
        close_time = close_times[-1]

        # [D3] 簡單 ATR 使用當前窗口，保留一根位移供前根快照使用。
        atr_start = -p["atr_period"] - 2
        atr_bars = (midpoint(bars, "high", atr_start), midpoint(bars, "low", atr_start), closes[atr_start:])
        atr_now = atr(*atr_bars, p["atr_period"])
        atr_valid = isfinite(atr_now) and atr_now > 0
        gap = distance(current.fast, current.slow, round_price)
        # [E5] 壓縮上限包含相等。
        compression_limit = price(atr_now * p["compression_atr"], round_price)
        compressed = atr_valid and gap.rounded <= compression_limit.rounded
        # [F2] 擴張下限包含相等。
        expansion_limit = price(atr_now * p["expansion_atr"], round_price)
        expanded = atr_valid and gap.rounded >= expansion_limit.rounded

        if position is not None:
            # [X1] 持倉只按擴張後的收斂或反向交叉發策略出場指令。
            # [X3] 當前根之前已擴張才可觸發全平。
            if self.expanded_at is not None and self.expanded_at < close_time:
                previous_gap = distance(previous.fast, previous.slow, round_price)
                converging = compressed and gap.rounded < previous_gap.rounded
                reverse_direction = "short" if position.direction == "long" else "long"
                reversed_cross = crossing(current, previous) == reverse_direction
                if converging or reversed_cross:
                    snapshot = self.snapshot(lines, atr_bars, atr_now, round_price, entry=False)
                    snapshot["expanded_at"] = self.expanded_at.isoformat()
                    return Close("收斂" if converging else "反向交叉", indicators=snapshot)

            # [X2] 只從實際入場之後收盤的 H4 起記錄同方向擴張。
            aligned = (
                current.fast.rounded > current.slow.rounded if position.direction == "long"
                else current.fast.rounded < current.slow.rounded
            )
            if self.expanded_at is None and close_time > entry_time and expanded and aligned:
                self.expanded_at = close_time
            return None

        # [F1] 擴張禁止入場，即使同時符合壓縮門檻。
        if expanded or not compressed:
            return None

        # [E1] 只在期限內發生過交叉且當前壓縮時考慮入場。
        window = p["cross_window"]
        recent_crosses = {crossing(bar, prior) for bar, prior in zip(lines[-window:], lines[-window - 1:-1])}
        slope_reference = lines[-1 - p["slope_lookback"]]
        # [E2] 兩條均線需順交叉方向傾斜，並符合下方的價格距離條件。
        # [E3] 做多要求上穿、當前多方排列及雙線上升。
        if (
            "long" in recent_crosses
            and current.fast.rounded > current.slow.rounded
            and current.fast.rounded > slope_reference.fast.rounded
            and current.slow.rounded > slope_reference.slow.rounded
        ):
            direction = "long"
        # [E4] 做空要求下穿、當前空方排列及雙線下降。
        elif (
            "short" in recent_crosses
            and current.fast.rounded < current.slow.rounded
            and current.fast.rounded < slope_reference.fast.rounded
            and current.slow.rounded < slope_reference.slow.rounded
        ):
            direction = "short"
        else:
            return None

        # [E6] 收盤距離須在含等號的 ATR 門檻內。
        price_distance = distance(price(closes[-1], round_price), current.fast, round_price)
        proximity_limit = price(atr_now * p["proximity_atr"], round_price)
        if not price_distance.rounded <= proximity_limit.rounded:
            return None

        # [S1] 初始止損放在兩條線的外側。
        # [S2] 以原值計算並提交，整筆持倉沿用。
        stop_offset = atr_now * p["stop_atr"]
        if direction == "long":
            stop = min(current.fast.raw, current.slow.raw) - stop_offset
        else:
            stop = max(current.fast.raw, current.slow.raw) + stop_offset

        snapshot = self.snapshot(lines, atr_bars, atr_now, round_price, entry=True)
        # [E6] 空倉且滿足同方向的入場組合時發市價開倉。
        # [P1] 由引擎設定基礎倉位，再乘固定比例。
        return Open(direction, stop=stop, indicators=snapshot, size_factor=p["size_factor"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
