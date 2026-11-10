"""示例策略：均線交叉。只用來跑通引擎，不追求盈利、不調參。

- 快線上穿慢線做多、下穿做空（判定週期收盤中間價）。
- 止損 = 信號收盤價 ∓ atr_mult × ATR；止盈 = 止損距離 × rr。
- 持倉中出現反向交叉 ⟹ 市價平倉（不同時反手）。
"""
from __future__ import annotations

import numpy as np

from ..backtest.strategy import Close, Open
from ..indicators import atr, sma

DEFAULTS = {"fast": 10, "slow": 30, "atr_n": 14, "atr_mult": 2.0, "rr": 2.0}


class MACross:
    # 以下三項是給分析平台看的可選說明，不屬於策略協議，其他策略可以不寫。
    title = "均線交叉"
    param_labels = {"fast": "快線週期", "slow": "慢線週期", "atr_n": "ATR 週期",
                    "atr_mult": "止損距離（ATR 倍數）", "rr": "止盈距離（止損距離的倍數）"}
    indicator_labels = {"fast": "快線", "slow": "慢線", "atr": "ATR", "close": "信號收盤（中間價）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"ma_cross 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        p["fast"], p["slow"], p["atr_n"] = int(p["fast"]), int(p["slow"]), int(p["atr_n"])
        p["atr_mult"], p["rr"] = float(p["atr_mult"]), float(p["rr"])
        if not 1 <= p["fast"] < p["slow"]:
            raise ValueError("須 1 ≤ fast < slow")
        self.params = p

    def chart_overlays(self) -> list[dict]:
        """可選聲明（不屬於策略協議）：分析平台打開回測時默認疊加的指標。"""
        p = self.params
        return [{"kind": "sma", "period": p["fast"], "price": "mid", "label": f"快線 SMA{p['fast']}"},
                {"kind": "sma", "period": p["slow"], "price": "mid", "label": f"慢線 SMA{p['slow']}"}]

    def on_bar(self, ctx):
        p = self.params
        need = max(p["slow"] + 1, p["atr_n"] + 1)
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        mid = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("high", "low", "close")}
        c = mid["close"]
        fast, slow = sma(c, p["fast"]), sma(c, p["slow"])
        diff_prev, diff_now = fast[-2] - slow[-2], fast[-1] - slow[-1]
        up = diff_prev <= 0 < diff_now
        down = diff_prev >= 0 > diff_now
        pos = ctx.position
        if pos is not None:
            if (pos.direction == "long" and down) or (pos.direction == "short" and up):
                return Close("反向交叉")
            return None
        if not (up or down):
            return None
        a = atr(mid["high"], mid["low"], c, p["atr_n"])
        if not np.isfinite(a) or a <= 0:
            return None
        dist = p["atr_mult"] * a
        snap = {"fast": float(fast[-1]), "slow": float(slow[-1]), "atr": a, "close": float(c[-1])}
        if up:
            return Open("long", stop=c[-1] - dist, target=c[-1] + p["rr"] * dist, indicators=snap)
        return Open("short", stop=c[-1] + dist, target=c[-1] - p["rr"] * dist, indicators=snap)
