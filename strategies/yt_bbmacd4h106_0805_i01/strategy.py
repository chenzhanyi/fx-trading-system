"""H4 布林帶擠壓與 MACD 順勢突破，按同目錄規則單實現。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import sma


DEFAULTS = {
    "trend_period": 200,
    "history_bars": 1000,
    "bb_period": 20,
    "bb_deviation": 2,
    "bandwidth_period": 20,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "atr_period": 14,
    "atr_multiplier": 1.5,
    "reward_risk": 2,
    "position_fraction": 1,
}


def ema(values, period):
    # [D2] [D4] 窗口首值初始化，逐根遞推。
    result = np.empty(len(values), dtype=float)
    result[0] = values[0]
    weight = 2 / (period + 1)
    for index in range(1, len(values)):
        result[index] = weight * values[index] + (1 - weight) * result[index - 1]
    return result


def wilder_atr(high, low, close, period):
    # [D4] 窗口首根只用高低差，首 period 根 TR 均值初始化。
    previous_close = np.concatenate((close[:1], close[:-1]))
    true_range = np.maximum(high - low, np.maximum(
        np.abs(high - previous_close), np.abs(low - previous_close)))
    true_range[0] = high[0] - low[0]
    result = np.full(len(close), np.nan)
    result[period - 1] = np.mean(true_range[:period])
    for index in range(period, len(close)):
        result[index] = (result[index - 1] * (period - 1) + true_range[index]) / period
    return result


class Strategy:
    title = "H4 布林帶擠壓與 MACD 順勢突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = {}
        for name, default in DEFAULTS.items():
            value = params.get(name, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
            self.params[name] = type(default)(value)
        # [D6] [D7] 每次回測從未初始化、未等待開始。
        self.initialized = False
        self.waiting = False

    def on_bar(self, ctx):
        p = self.params
        # [D1] [D2] 固定 H4，僅在完整窗口可用時現算並更新狀態。
        bars = ctx.bars("H4", p["history_bars"])
        if len(bars) < p["history_bars"]:
            return None
        mid = {
            field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy(dtype=float)
            for field in ("high", "low", "close")
        }
        close, high, low = mid["close"], mid["high"], mid["low"]
        trend = ema(close, p["trend_period"])  # [D1] [D2]

        # [D3] 中軌 SMA，總體標準差，帶寬與帶寬 SMA。
        middle = sma(close, p["bb_period"])
        deviation = np.full(len(close), np.nan)
        windows = np.lib.stride_tricks.sliding_window_view(close, p["bb_period"])
        deviation[p["bb_period"] - 1:] = np.std(windows, axis=-1, ddof=0)
        upper = middle + p["bb_deviation"] * deviation
        lower = middle - p["bb_deviation"] * deviation
        bandwidth = np.full(len(close), np.nan)
        np.divide(upper - lower, middle, out=bandwidth, where=middle != 0)
        bandwidth_mean = np.full(len(close), np.nan)
        bandwidth_windows = np.lib.stride_tricks.sliding_window_view(
            bandwidth, p["bandwidth_period"])
        bandwidth_mean[p["bandwidth_period"] - 1:] = np.mean(bandwidth_windows, axis=-1)

        # [D4] MACD、信號線及柱狀圖均從本次窗口起算。
        macd = ema(close, p["macd_fast"]) - ema(close, p["macd_slow"])
        signal = ema(macd, p["macd_signal"])
        histogram = macd - signal
        atr = wilder_atr(high, low, close, p["atr_period"])

        # [D3] 所需當根、前根數值未定義時不處理擠壓及突破。
        price_lines = {
            "close": close, "high": high, "low": low, "trend": trend,
            "middle": middle, "upper": upper, "lower": lower,
            "macd": macd, "signal": signal, "histogram": histogram, "atr": atr,
        }
        needed = list(price_lines.values()) + [bandwidth, bandwidth_mean]
        if not all(np.isfinite(values[-2:]).all() for values in needed):
            return None

        # [D2] 價格及價格衍生線值比較前取整，帶寬保留無量綱原值。
        rounded = {
            name: (ctx.round_price(values[-1]), ctx.round_price(values[-2]))
            for name, values in price_lines.items()
        }
        close_r = rounded["close"][0]
        high_r = rounded["high"][0]
        low_r = rounded["low"][0]
        trend_r = rounded["trend"][0]
        upper_r = rounded["upper"][0]
        lower_r = rounded["lower"][0]
        histogram_r = rounded["histogram"][0]
        zero_r = ctx.round_price(0)

        # [D5] [D6] 首次具備數據且帶寬在均線下方，也建立擠壓事件。
        below = bandwidth[-1] < bandwidth_mean[-1]
        squeeze = below and (
            not self.initialized or bandwidth[-2] >= bandwidth_mean[-2])
        waiting_before = self.waiting
        # [D7] 僅此前已等待才檢查首次帶外收盤，突破優先消耗狀態。
        above_band = close_r > upper_r
        below_band = close_r < lower_r
        breakout = waiting_before and (above_band or below_band)
        self.initialized = True
        if breakout:
            self.waiting = False
        elif squeeze:
            self.waiting = True

        # [E3] [D7] 持倉、掛單期間照常更新狀態，僅空倉無掛單可開倉。
        # [S2] [X2] 持倉期間僅保留開倉附帶的固定止損止盈。
        if not breakout or ctx.position is not None or ctx.order is not None:
            return None
        long_signal = above_band and histogram_r > zero_r  # [E1]
        short_signal = below_band and histogram_r < zero_r  # [E2]
        long_allowed = long_signal and low_r > trend_r  # [F1]
        short_allowed = short_signal and high_r < trend_r  # [F1]
        if not (long_allowed or short_allowed):  # [D7] 不通過仍已消耗突破。
            return None

        # 快照只記錄判定數值，包含當根、前根原值及取整值。
        snapshot = {}
        for name, values in price_lines.items():
            snapshot[name] = float(values[-1])
            snapshot[f"{name}_prev"] = float(values[-2])
            snapshot[f"{name}_r"] = rounded[name][0]
            snapshot[f"{name}_prev_r"] = rounded[name][1]
        for name, values in (("bandwidth", bandwidth), ("bandwidth_mean", bandwidth_mean)):
            snapshot[name] = float(values[-1])
            snapshot[f"{name}_prev"] = float(values[-2])
        snapshot.update(zero=0, zero_r=zero_r, waiting_before=waiting_before, squeeze=bool(squeeze))

        # [S1] [S2] 突破 K 線極值外的 ATR 距離，原值交付並維持初值。
        distance = p["atr_multiplier"] * atr[-1]
        if long_allowed:
            direction = "long"
            stop = low[-1] - distance
            # [X1] [X2] 用信號中間收盤價的初始風險計算固定止盈。
            target = close[-1] + p["reward_risk"] * (close[-1] - stop)
        else:
            direction = "short"
            stop = high[-1] + distance
            # [X1] [X2]
            target = close[-1] - p["reward_risk"] * (stop - close[-1])
        # [E3] [P1] 市價指令，同時附止損止盈和基礎倉位比例。
        return Open(direction, stop=float(stop), target=float(target),
                    size_factor=p["position_fraction"], indicators=snapshot)
