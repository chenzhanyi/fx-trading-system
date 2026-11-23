"""20/50 均線交叉加 ATR 追蹤止損：按 strategies/yt_k_kscjdf8d0_0a3c_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Modify, Open

DEFAULTS = {"fast": 20, "slow": 50, "atr_period": 14, "atr_mult": 3.0}
RANGES = {"atr_period": (10, 20), "atr_mult": (2.0, 4.0)}
FIXED = ("fast", "slow")


class Strategy:
    title = "20/50 均線交叉加 ATR 追蹤止損"
    param_labels = {"fast": "快線均線根數", "slow": "慢線均線根數", "atr_period": "ATR 根數",
                    "atr_mult": "ATR 追蹤止損距離（倍數）"}
    indicator_labels = {"fast": "快線（當前一根，原值）", "slow": "慢線（當前一根，原值）",
                        "fast_r": "快線（當前一根，取整後）", "slow_r": "慢線（當前一根，取整後）",
                        "fast_prev": "快線（前一根，原值）", "slow_prev": "慢線（前一根，原值）",
                        "fast_prev_r": "快線（前一根，取整後）", "slow_prev_r": "慢線（前一根，取整後）",
                        "atr": "ATR", "close": "信號收盤（中間價）", "cand": "初始止損價（原值）",
                        "cand_r": "初始止損價（取整後）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_k_kscjdf8d0_0a3c_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:                                           # 固定參數只接受預設值
            v = p[name]
            if isinstance(v, bool) or float(v) != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}，收到 {v}")
            p[name] = DEFAULTS[name]
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if isinstance(DEFAULTS[name], int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    def chart_overlays(self) -> list[dict]:
        p = self.params
        return [{"kind": "sma", "period": p["fast"], "price": "mid", "label": f"快線 SMA{p['fast']}"},
                {"kind": "sma", "period": p["slow"], "price": "mid", "label": f"慢線 SMA{p['slow']}"}]

    def on_bar(self, ctx):
        p = self.params
        need = max(p["slow"] + 1, p["atr_period"] + 1)               # 所需數據：回看根數
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        hi = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()        # [D2] 中間價
        lo = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()
        c = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        r = ctx.round_price

        # [D3] ATR：最近 atr_period 根 TR 的算術平均（TR 見 [D2]）
        n = p["atr_period"]
        prev_c = c[-n - 1:-1]
        h, l = hi[-n:], lo[-n:]
        tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))   # [D2]
        a = float(tr.mean())
        if not math.isfinite(a):
            return None

        pos = ctx.position
        if pos is not None:
            # [S3] 追蹤移動：候選價按 [D4]，只朝盈利方向、取整後比較
            if pos.direction == "long":
                cand = float(c[-1]) - p["atr_mult"] * a               # [D4]
            else:
                cand = float(c[-1]) + p["atr_mult"] * a               # [D4]
            cand_r, stop_r = r(cand), r(pos.stop)
            better = cand_r > stop_r if pos.direction == "long" else cand_r < stop_r
            if better:
                return Modify(stop=cand)                              # [S3] 不取整；[X1] 不平倉、不設止盈
            return None
        if ctx.order is not None:                                     # [E4] 有掛單時不處理觸發
            return None

        # [D1] 簡單均線，中間價收盤，含當前這根
        csum = np.cumsum(np.insert(c, 0, 0.0))
        fast_now = (csum[-1] - csum[-1 - p["fast"]]) / p["fast"]
        fast_prev = (csum[-2] - csum[-2 - p["fast"]]) / p["fast"]
        slow_now = (csum[-1] - csum[-1 - p["slow"]]) / p["slow"]
        slow_prev = (csum[-2] - csum[-2 - p["slow"]]) / p["slow"]
        f_now, s_now, f_prev, s_prev = r(fast_now), r(slow_now), r(fast_prev), r(slow_prev)
        up = f_prev <= s_prev and f_now > s_now                       # [E1] 上穿
        down = f_prev >= s_prev and f_now < s_now                     # [E2] 下穿
        if not (up or down):                                          # [E4] 僅空倉無掛單時處理觸發
            return None

        dist = p["atr_mult"] * a                                      # [D4]
        snap = {"fast": float(fast_now), "slow": float(slow_now), "fast_r": f_now, "slow_r": s_now,
                "fast_prev": float(fast_prev), "slow_prev": float(slow_prev), "fast_prev_r": f_prev,
                "slow_prev_r": s_prev, "atr": a, "close": float(c[-1])}
        # [P1] 開倉指令不帶倉位比例
        if up:
            stop = float(c[-1]) - dist                                # [S2] 初始止損，不取整
            snap["cand"], snap["cand_r"] = stop, r(stop)
            return Open("long", stop=stop, indicators=snap)           # [E3] 市價開倉，不帶止盈；[S1]
        stop = float(c[-1]) + dist                                    # [S2]
        snap["cand"], snap["cand_r"] = stop, r(stop)
        return Open("short", stop=stop, indicators=snap)              # [E3] [S1]
