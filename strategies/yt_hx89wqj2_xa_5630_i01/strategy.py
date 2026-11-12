"""H4 均線回撤與隨機 RSI 動能突破；規則單為唯一交易依據。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "ema_fast": 50,
    "ema_slow": 200,
    "rsi_length": 14,
    "stoch_length": 14,
    "k_smooth": 3,
    "d_smooth": 3,
    "osc_scale": 100,
    "oversold": 20,
    "overbought": 80,
    "atr_length": 14,
    "atr_multiple": 2,
    "reward_risk": 2,
    "risk_percent": 1,
}


def seeded_average(values, period, alpha, start=0):
    # [D2] [D3] [D4] 完整週期均值種子，其後按指定係數遞推。
    out = np.full(len(values), np.nan)
    seed = start + period - 1
    if seed < len(values):
        out[seed] = np.mean(values[start:seed + 1])
        for i in range(seed + 1, len(values)):
            out[i] = out[i - 1] * (1 - alpha) + values[i] * alpha
    return out


def simple_average(values, period, start):
    # [D3] K、D 均採完整窗口簡單平均。
    out = np.full(len(values), np.nan)
    for i in range(start + period - 1, len(values)):
        out[i] = np.mean(values[i - period + 1:i + 1])
    return out


class Strategy:
    title = "H4 均線回撤與隨機 RSI 動能突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 為固定參數，必須等於 {default}")
            self.params[name] = default
        # [D5] 啟動時等待為空；只保存已見到的回撤與歷史請求長度。
        self.waiting = None
        self.wait_snapshot = {}
        p = self.params
        # [F3] 規則單「所需數據」的最低回看根數。
        self.need = max(p["ema_slow"], p["ema_fast"], p["atr_length"] + 1,
                        p["rsi_length"] + p["stoch_length"] + p["k_smooth"] + p["d_smooth"] - 1)
        self.history_request = self.need

    def indicators(self, high, low, close):
        p = self.params
        # [D1] [D2] 全部中間收盤歷史，SMA 種子的 EMA。
        fast = seeded_average(close, p["ema_fast"], 2 / (p["ema_fast"] + 1))
        slow = seeded_average(close, p["ema_slow"], 2 / (p["ema_slow"] + 1))
        # [D3] RSI 最早 n 個收盤差作種子；Wilder 平滑。
        changes = np.diff(close)
        gain = seeded_average(np.maximum(changes, 0), p["rsi_length"], 1 / p["rsi_length"])
        loss = seeded_average(np.maximum(-changes, 0), p["rsi_length"], 1 / p["rsi_length"])
        rsi = np.full(len(close), np.nan)
        for i in range(p["rsi_length"], len(close)):
            g, l = gain[i - 1], loss[i - 1]
            if l == 0:
                rsi[i] = p["osc_scale"] if g > 0 else p["osc_scale"] / 2
            else:
                rsi[i] = p["osc_scale"] - p["osc_scale"] / (1 + g / l)
        # [D3] 窗口含當根，平坦窗口取量尺中值；D 僅計算不交易。
        raw = np.full(len(close), np.nan)
        raw_start = p["rsi_length"] + p["stoch_length"] - 1
        for i in range(raw_start, len(close)):
            window = rsi[i - p["stoch_length"] + 1:i + 1]
            bottom, top = np.min(window), np.max(window)
            raw[i] = (p["osc_scale"] / 2 if top == bottom else
                      p["osc_scale"] * (rsi[i] - bottom) / (top - bottom))
        k = simple_average(raw, p["k_smooth"], raw_start)
        d = simple_average(k, p["d_smooth"], raw_start + p["k_smooth"] - 1)
        # [D4] 第一根沒有前收盤，不計入 ATR 種子。
        tr = np.maximum(high[1:] - low[1:],
                        np.maximum(np.abs(high[1:] - close[:-1]), np.abs(low[1:] - close[:-1])))
        atr = np.full(len(close), np.nan)
        atr[1:] = seeded_average(tr, p["atr_length"], 1 / p["atr_length"])
        return {"fast": fast, "slow": slow, "k": k, "d": d, "atr": atr}

    def snapshot(self, ctx, series):
        # 判定快照不回饋交易；K、D 無量綱，_r 保留實際比較的未取整值。
        snap = {}
        for name, values in series.items():
            for suffix, offset in (("", -1), ("_prev", -2)):
                value = float(values[offset])
                snap[name + suffix] = value
                snap[name + suffix + "_r"] = (value if name in ("k", "d") else
                                                  ctx.round_price(value) if math.isfinite(value) else None)
        for name in ("oversold", "overbought"):
            snap[name] = self.params[name]
            snap[name + "_r"] = self.params[name]
        return snap

    def on_bar(self, ctx):
        # [D5] [S2] [X2] 持倉僅等待原保護價，清空等待，不改單或主動平倉。
        if ctx.position is not None:
            self.waiting = None
            self.wait_snapshot = {}
            return None

        # [D1] [D2] 逐次擴大 ctx 請求，直到取得全部已收盤 H4 歷史。
        bars = ctx.bars("H4", self.history_request)
        while len(bars) == self.history_request:
            self.history_request *= 2
            bars = ctx.bars("H4", self.history_request)
        if len(bars) < self.need:  # [F3] 無效判定保留原等待。
            return None
        mid = {name: ((bars[f"bid_{name}"] + bars[f"ask_{name}"]) / 2).to_numpy()
               for name in ("high", "low", "close")}
        values = self.indicators(mid["high"], mid["low"], mid["close"])
        r = ctx.round_price
        # [F3] 僅在當根 EMA、ATR、當根與前根 K 有效且 ATR 為正時處理等待。
        required = (values["fast"][-1], values["slow"][-1], values["atr"][-1],
                    values["k"][-1], values["k"][-2])
        if not all(math.isfinite(float(v)) for v in required):
            return None
        if r(values["atr"][-1]) <= 0:
            return None
        c, f, s = r(mid["close"][-1]), r(values["fast"][-1]), r(values["slow"][-1])
        long_trend = c > f and c > s and f > s  # [F1]
        short_trend = c < f and c < s and f < s  # [F2]
        # [D5] 先檢查既有等待方向的趨勢，失效即清除。
        if ((self.waiting == "long" and not long_trend) or
                (self.waiting == "short" and not short_trend)):
            self.waiting = None
            self.wait_snapshot = {}
        p = self.params
        k, k_prev = values["k"][-1], values["k"][-2]
        # [E1] [E2] 更早收盤建立的等待才可觸發；無量綱 K 直接比較。
        long_entry = self.waiting == "long" and long_trend and k_prev <= p["oversold"] < k
        short_entry = self.waiting == "short" and short_trend and k_prev >= p["overbought"] > k
        if long_entry or short_entry:
            snap = self.snapshot(ctx, {**mid, **values})
            snap.update({"wait_" + key: value for key, value in self.wait_snapshot.items()})
            self.waiting = None  # [D5] 發指令即清除等待。
            self.wait_snapshot = {}
            direction = "long" if long_entry else "short"
            sign = 1 if long_entry else -1
            reference = float(mid["close"][-1])
            distance = p["atr_multiple"] * float(values["atr"][-1])  # [S1] [S2]
            # [E3] [P1] 市價入場且不縮放倉位；risk_percent 僅由回測設定使用。
            # [S2] [X1] [X2] 信號中間收盤基準，保護價原值提交且持倉後固定。
            return Open(direction, stop=reference - sign * distance,
                        target=reference + sign * p["reward_risk"] * distance, indicators=snap)

        # [D5] 未發出入場才檢查新回撤；邊界相等算觸線，極值邊界不算進區。
        touch = r(mid["low"][-1]) <= f <= r(mid["high"][-1])
        if touch and ((long_trend and k < p["oversold"]) or
                      (short_trend and k > p["overbought"])):
            self.waiting = "long" if long_trend else "short"
            self.wait_snapshot = self.snapshot(ctx, {**mid, **values})
        return None
