"""布林帶與 RSI 極值反轉策略。"""
from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import bollinger


DEFAULTS = {
    "bb_period": 20,
    "bb_deviation": 2.0,
    "rsi_period": 14,
    "rsi_low": 30,
    "rsi_high": 70,
    "stop_buffer": 0.1,
}
RANGES = {'bb_period': (15, 30), 'bb_deviation': (1.5, 2.5), 'rsi_period': (10, 20), 'rsi_low': (25, 35), 'rsi_high': (65, 75), 'stop_buffer': (0.1, 0.5)}

EURUSD_POINT = 0.0001  # [S1] EURUSD 每點的價格差
RSI_SCALE = 100  # [D4] RSI 刻度上限


class ComparedPrice(NamedTuple):
    raw: float | None
    rounded: float | None


class Candidate:
    def __init__(self, extreme, snapshot):
        self.extreme = extreme
        self.snapshot = snapshot


def compared_price(ctx, value):
    # [D2] 缺值不參與比較，有限的價格和軌線依引擎契約取整。
    if value is None or not math.isfinite(value):
        return ComparedPrice(None, None)
    raw = float(value)
    return ComparedPrice(raw, ctx.round_price(raw))


def price_snapshot(name, current, previous):
    return {
        name: current.raw,
        f"{name}_r": current.rounded,
        f"{name}_prev": previous.raw,
        f"{name}_prev_r": previous.rounded,
    }


def touch_snapshot(ctx, price_name, price, prices, band_name, band, band_prev):
    price_prev = prices[-2] if len(prices) > 1 else None
    return {
        **price_snapshot(price_name, price, compared_price(ctx, price_prev)),
        **price_snapshot(band_name, band, compared_price(ctx, band_prev)),
    }


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值，收到 {value!r}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
                continue

            minimum, maximum = RANGES[name]
            if isinstance(minimum, int) and isinstance(maximum, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數，收到 {value!r}")
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} 必須介於 {minimum} 和 {maximum}，收到 {value!r}")

        self.bb_period = int(values["bb_period"])
        self.bb_deviation = values["bb_deviation"]
        self.rsi_period = int(values["rsi_period"])
        self.rsi_low = values["rsi_low"]
        self.rsi_high = values["rsi_high"]
        self.stop_distance = values["stop_buffer"] * EURUSD_POINT  # [S1]
        self.lookback = max(self.bb_period + 1, self.rsi_period + 1)
        self.rsi_weight = 1 / self.rsi_period  # [D4]
        self.last_close_time = None  # [D2] [D4]
        self.latest_bands = (None, None, None)  # [D1] [D3]
        self.rsi_prev_close = None  # [D4]
        self.rsi_seed_gains = []  # [D4]
        self.rsi_seed_losses = []  # [D4]
        self.rsi_avg_gain = None  # [D4]
        self.rsi_avg_loss = None  # [D4]
        self.latest_rsi = None  # [D4]
        self.long_candidate = None  # [E6]
        self.short_candidate = None  # [E6]

    def advance_rsi(self, mid_close):
        # [D4] 每個新收盤價推進一次。缺值中斷相鄰變化及 Wilder 狀態。
        previous_close = self.rsi_prev_close
        if not math.isfinite(mid_close):
            self.rsi_prev_close = None
            self.rsi_seed_gains.clear()
            self.rsi_seed_losses.clear()
            self.rsi_avg_gain = None
            self.rsi_avg_loss = None
            return None
        self.rsi_prev_close = mid_close
        if previous_close is None:
            return None

        change = mid_close - previous_close
        gain, loss = max(change, 0), max(-change, 0)
        if self.rsi_avg_gain is None:
            self.rsi_seed_gains.append(gain)
            self.rsi_seed_losses.append(loss)
            if len(self.rsi_seed_gains) < self.rsi_period:
                return None
            self.rsi_avg_gain = float(np.mean(self.rsi_seed_gains))
            self.rsi_avg_loss = float(np.mean(self.rsi_seed_losses))
            self.rsi_seed_gains.clear()
            self.rsi_seed_losses.clear()
        else:
            weight = self.rsi_weight
            self.rsi_avg_gain = weight * gain + (1 - weight) * self.rsi_avg_gain
            self.rsi_avg_loss = weight * loss + (1 - weight) * self.rsi_avg_loss
        if self.rsi_avg_loss == 0:
            return RSI_SCALE / 2 if self.rsi_avg_gain == 0 else float(RSI_SCALE)
        return RSI_SCALE - RSI_SCALE / (1 + self.rsi_avg_gain / self.rsi_avg_loss)

    def bands_at_close(self, closes):
        # [D1] [D3] 單一窗口的 SMA 中軌及母體標準差外軌。
        bands = bollinger(closes[-self.bb_period:], self.bb_period, self.bb_deviation)
        return tuple(line[-1] for line in bands)

    def confirm_candidate(self, ctx, closes, middle, middle_prev):
        if self.long_candidate is None and self.short_candidate is None:
            return None
        # [E5] 比較相鄰兩根收盤價各自相對同根中軌的位置。
        close_px = compared_price(ctx, closes[-1])
        close_prev = compared_price(ctx, closes[-2] if len(closes) > 1 else None)
        mid = compared_price(ctx, middle)
        mid_prev = compared_price(ctx, middle_prev)
        if None in (close_px.rounded, close_prev.rounded, mid.rounded, mid_prev.rounded):
            return None

        if (self.long_candidate is not None
                and close_prev.rounded <= mid_prev.rounded and close_px.rounded > mid.rounded):  # [E3] [E5]
            direction = "long"
            candidate = self.long_candidate
            stop = candidate.extreme - self.stop_distance  # [S1]
        elif (self.short_candidate is not None
                and close_prev.rounded >= mid_prev.rounded and close_px.rounded < mid.rounded):  # [E4] [E5]
            direction = "short"
            candidate = self.short_candidate
            stop = candidate.extreme + self.stop_distance  # [S1]
        else:
            return None

        snapshot = {
            **price_snapshot("close", close_px, close_prev),
            **price_snapshot("bb_mid", mid, mid_prev),
            **candidate.snapshot,
            "stop_extreme": candidate.extreme,
            "stop": stop,
        }
        self.long_candidate = self.short_candidate = None  # [E6] 送出指令即消耗兩側候選
        return Open(direction, stop=stop, size_factor=1, indicators=snapshot)  # [E6] [S1] [X1] [P1]

    def new_candidate(self, close_time, extreme, touch, threshold, rsi_prev):
        snapshot = {f"candidate_{name}": value for name, value in touch.items()}
        snapshot.update(
            candidate_close_time=str(np.datetime_as_string(close_time, timezone="UTC")),
            candidate_rsi=self.latest_rsi,
            candidate_rsi_prev=rsi_prev,
            candidate_rsi_threshold=threshold,
            rsi_seed="sma_of_first_contiguous_changes",
        )
        return Candidate(extreme, snapshot)  # [E6] [S1]

    def on_bar(self, ctx):
        position = ctx.position
        entry_allowed = position is None and ctx.order is None  # [F1]
        if not entry_allowed:
            self.long_candidate = self.short_candidate = None  # [E6]

        bars = ctx.bars("M15", self.lookback)  # [D2]
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0
        if self.last_close_time is not None:
            first_new = close_times.searchsorted(self.last_close_time, side="right")
        if first_new == len(bars):
            return None

        bid_closes = bars["bid_close"].to_numpy(dtype=float, na_value=np.nan)
        ask_closes = bars["ask_close"].to_numpy(dtype=float, na_value=np.nan)
        closes = (bid_closes + ask_closes) / 2  # [D2]
        rsi_prev = None
        for mid_close in closes[first_new:]:  # [D4] 首次使用整個可見窗口，其後只用新收盤根
            rsi_prev = self.latest_rsi
            self.latest_rsi = self.advance_rsi(float(mid_close))

        if len(bars) > 1 and close_times[-2] == self.last_close_time:
            previous_bands = self.latest_bands
        elif len(bars) > self.bb_period:
            previous_bands = self.bands_at_close(closes[:-1])  # [D1] [D3] 補算尚未計過的前一根
        else:
            previous_bands = (None, None, None)
        middle_prev, upper_prev, lower_prev = previous_bands
        self.latest_bands = self.bands_at_close(closes)
        middle, upper, lower = self.latest_bands
        self.last_close_time = close_times[-1]

        if position is None and not entry_allowed:  # [F1] 掛單期間沒有進出場判定
            return None
        bid_lows = bars["bid_low"].to_numpy(dtype=float, na_value=np.nan)
        ask_highs = bars["ask_high"].to_numpy(dtype=float, na_value=np.nan)
        if entry_allowed:
            # [E6] [S1] 確認前先把新收盤根的原始報價納入舊候選區間。
            if self.long_candidate is not None:
                new_lows = bid_lows[first_new:]
                if np.isfinite(new_lows).all():
                    self.long_candidate.extreme = min(self.long_candidate.extreme, float(new_lows.min()))
                else:
                    self.long_candidate = None
            if self.short_candidate is not None:
                new_highs = ask_highs[first_new:]
                if np.isfinite(new_highs).all():
                    self.short_candidate.extreme = max(self.short_candidate.extreme, float(new_highs.max()))
                else:
                    self.short_candidate = None
            instruction = self.confirm_candidate(ctx, closes, middle, middle_prev)  # [E6]
            if instruction is not None:
                return instruction

        if position is not None:  # [X1] 持倉期間只比較對側外軌。
            check_lower = position.direction == "short"
            check_upper = position.direction == "long"
        elif self.latest_rsi is None:  # [E1] [E2]
            return None
        else:
            check_lower = self.latest_rsi < self.rsi_low  # [E1]
            check_upper = self.latest_rsi > self.rsi_high  # [E2]

        if check_lower:
            ask_lows = bars["ask_low"].to_numpy(dtype=float, na_value=np.nan)
            lows = (bid_lows[-2:] + ask_lows[-2:]) / 2  # [D2]
            low, lower_band = compared_price(ctx, lows[-1]), compared_price(ctx, lower)
            if (low.rounded is not None and lower_band.rounded is not None
                    and low.rounded <= lower_band.rounded):  # [D5]
                touch = touch_snapshot(ctx, "mid_low", low, lows, "bb_lower", lower_band, lower_prev)
                if position is not None:  # [X1]
                    return Close("觸及布林帶下軌", indicators=touch)
                self.long_candidate = self.new_candidate(  # [E1] [E6]
                    close_times[-1], float(bid_lows[-1]), touch, self.rsi_low, rsi_prev,
                )
        if check_upper:
            bid_highs = bars["bid_high"].to_numpy(dtype=float, na_value=np.nan)
            highs = (bid_highs[-2:] + ask_highs[-2:]) / 2  # [D2]
            high, upper_band = compared_price(ctx, highs[-1]), compared_price(ctx, upper)
            if (high.rounded is not None and upper_band.rounded is not None
                    and high.rounded >= upper_band.rounded):  # [D5]
                touch = touch_snapshot(ctx, "mid_high", high, highs, "bb_upper", upper_band, upper_prev)
                if position is not None:  # [X1]
                    return Close("觸及布林帶上軌", indicators=touch)
                self.short_candidate = self.new_candidate(  # [E2] [E6]
                    close_times[-1], float(ask_highs[-1]), touch, self.rsi_high, rsi_prev,
                )
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
