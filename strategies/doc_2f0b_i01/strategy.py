"""H4 SMA 順勢回撤；交易規則以同目錄規則單為準。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "sma_period": 200,
    "rsi_period": 14,
    "rsi_long_level": 30,
    "rsi_short_level": 70,
    "rsi_upper_bound": 100,
    "rsi_lower_bound": 0,
    "atr_period": 14,
    "atr_multiplier": 1.5,
    "reward_ratio": 1.5,
    "history_bars": 201,
    "position_fraction": 1,
}


class Strategy:
    title = "H4 200 SMA 順勢回撤與 RSI 交叉"

    def __init__(self, **params):
        if set(params) - set(DEFAULTS):
            raise ValueError("未知參數")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
            self.params[name] = default
        # [F1] 啟動前不回溯狀態，首個完整窗口只保存前值。
        self.previous = None
        self.long_low = None
        self.short_high = None
        self.long_decline = False
        self.short_rise = False

    @staticmethod
    def wilder(values, period):
        # [D2] 窗口最早 period 項初始化，其後逐項 Wilder 遞推。
        result = float(np.mean(values[:period]))
        for value in values[period:]:
            result = (result * (period - 1) + float(value)) / period
        return result

    def on_bar(self, ctx):
        p = self.params
        # [D1] [D2] [F1] 僅使用已收盤 H4 固定窗口。
        bars = ctx.bars("H4", p["history_bars"])
        if len(bars) < p["history_bars"]:
            return None
        mid = {field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
               for field in ("high", "low", "close")}
        close = mid["close"]
        # [D2] SMA、RSI、ATR 都重新在本次窗口初始化。
        average = float(np.mean(close[-p["sma_period"]:]))
        change = np.diff(close)
        gain = self.wilder(np.maximum(change, 0), p["rsi_period"])
        loss = self.wilder(np.maximum(-change, 0), p["rsi_period"])
        upper, lower = p["rsi_upper_bound"], p["rsi_lower_bound"]
        if loss == 0:
            rsi = upper if gain > 0 else (upper + lower) / 2
        elif gain == 0:
            rsi = lower
        else:
            rsi = upper - upper / (1 + gain / loss)
        tr = np.maximum(mid["high"][1:] - mid["low"][1:],
                        np.maximum(np.abs(mid["high"][1:] - close[:-1]),
                                   np.abs(mid["low"][1:] - close[:-1])))
        atr = self.wilder(tr, p["atr_period"])
        current = {"close": float(close[-1]), "sma": average, "rsi": rsi,
                   "atr": atr, "high": float(mid["high"][-1]), "low": float(mid["low"][-1])}
        previous = self.previous
        self.previous = current
        if previous is None:  # [F1]
            return None
        r = ctx.round_price
        c, cp, ma = r(current["close"]), r(previous["close"]), r(average)
        rp = previous["rsi"]
        long_level, short_level = p["rsi_long_level"], p["rsi_short_level"]
        long_signal = short_signal = False
        low_before, high_before = self.long_low, self.short_high
        long_extreme = short_extreme = None

        # [D3] [F2] 不在 SMA 嚴格同側立即取消，重新入區才可開始。
        if c <= ma:
            self.long_low = None
            self.long_decline = False
        else:
            if self.long_low is None and rp >= long_level and rsi < long_level:
                self.long_low = current["low"]
                self.long_decline = False
            if self.long_low is not None:
                if r(current["low"]) < r(self.long_low):
                    self.long_low = current["low"]
                elif r(current["low"]) == r(self.long_low):
                    self.long_low = min(self.long_low, current["low"])
                self.long_decline = self.long_decline or c < cp
                if rsi > long_level:  # [E1] 首次嚴格上穿，相等保持狀態。
                    long_signal = rp <= long_level and self.long_decline
                    long_extreme = self.long_low
                    self.long_low = None
                    self.long_decline = False

        # [D4] [F2] 空頭鏡像，狀態跨日、跨週持續且無等待上限。
        if c >= ma:
            self.short_high = None
            self.short_rise = False
        else:
            if self.short_high is None and rp <= short_level and rsi > short_level:
                self.short_high = current["high"]
                self.short_rise = False
            if self.short_high is not None:
                if r(current["high"]) > r(self.short_high):
                    self.short_high = current["high"]
                elif r(current["high"]) == r(self.short_high):
                    self.short_high = max(self.short_high, current["high"])
                self.short_rise = self.short_rise or c > cp
                if rsi < short_level:
                    short_signal = rp >= short_level and self.short_rise
                    short_extreme = self.short_high
                    self.short_high = None
                    self.short_rise = False

        # [F1] 候選已在本根耗盡，持倉或掛單時不入場。
        if ctx.position is not None or ctx.order is not None:
            return None
        if not (long_signal or short_signal):  # [E2] [E3]
            return None
        if atr <= 0:  # [S2]
            return None
        direction = "long" if long_signal else "short"
        sign = 1 if long_signal else -1
        extreme = long_extreme if long_signal else short_extreme
        # [S1] [S2] 提交未取整止損，檢查時取整。
        stop = extreme - sign * p["atr_multiplier"] * atr
        if sign * (c - r(stop)) <= 0:
            return None
        # [X1] [X2] 唯一固定目標，無主動平倉、保本或修改指令。
        risk = sign * (current["close"] - stop)
        target = current["close"] + sign * p["reward_ratio"] * risk
        # 核對快照：價格原值及取整值；RSI 的判斷保持原精度。
        snap = {}
        for name, value in current.items():
            snap[name] = value
            snap[name + "_r"] = r(value)
            snap[name + "_prev"] = previous[name]
            snap[name + "_prev_r"] = r(previous[name])
        for name, value in {"swing": extreme, "swing_prev": low_before if long_signal else high_before,
                            "stop": stop, "target": target, "risk": risk,
                            "rsi_long_level": long_level, "rsi_short_level": short_level}.items():
            if value is not None:
                snap[name] = value
                snap[name + "_r"] = r(value)
        # [E2] [E3] [P1] 觸發收盤發出市價指令，使用平台基礎倉位比例。
        return Open(direction, stop=stop, target=target, indicators=snap,
                    size_factor=p["position_fraction"])
