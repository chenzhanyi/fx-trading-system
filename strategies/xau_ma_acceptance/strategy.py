"""測試專用 XAUUSD M15 均線交叉驗收策略；規則編號見規則單與註釋。"""
from __future__ import annotations

import math

from fx.backtest.strategy import Close, Open
from fx.indicators import atr, sma

DEFAULTS = {"fast": 10, "slow": 30, "atr_n": 14, "atr_mult": 2.0, "rr": 2.0}
RANGES = {"fast": (2, 20), "slow": (21, 100), "atr_n": (5, 50), "atr_mult": (0.5, 5.0), "rr": (0.5, 5.0)}


class Strategy:
    title = "XAUUSD M15 均線交叉驗收（測試專用）"
    param_labels = {"fast": "快線根數", "slow": "慢線根數", "atr_n": "ATR 根數",
                    "atr_mult": "止損距離（ATR 倍數）", "rr": "止盈距離（止損距離的倍數）"}
    indicator_labels = {"fast": "快線（當前一根，原值）", "slow": "慢線（當前一根，原值）",
                        "fast_r": "快線（當前一根，取整後）", "slow_r": "慢線（當前一根，取整後）",
                        "fast_prev": "快線（前一根，原值）", "slow_prev": "慢線（前一根，原值）",
                        "fast_prev_r": "快線（前一根，取整後）", "slow_prev_r": "慢線（前一根，取整後）",
                        "atr": "ATR", "close": "信號收盤（中間價）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"xau_ma_acceptance 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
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
        need = max(p["slow"], p["atr_n"]) + 1                       # [F2]
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:                                           # [F2] 數據不足不判斷
            return None
        mid = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("high", "low", "close")}
        c = mid["close"]
        fast, slow = sma(c, p["fast"]), sma(c, p["slow"])
        # XAUUSD 使用運行環境的品種精度：歷史數據為 3 位小數；
        # FXCM shadow 若配置為 2 位小數，則由 ctx.round_price 自動採用該精度。
        r = ctx.round_price
        f_now, s_now, f_prev, s_prev = r(fast[-1]), r(slow[-1]), r(fast[-2]), r(slow[-2])
        up = f_now > s_now and f_prev <= s_prev                     # [E1] 上穿
        down = f_now < s_now and f_prev >= s_prev                   # [E2] 下穿

        # 指標快照：當前一根與前一根，原值與取整後的值，供抽查核對
        snap = {"fast": float(fast[-1]), "slow": float(slow[-1]), "fast_r": f_now, "slow_r": s_now,
                "fast_prev": float(fast[-2]), "slow_prev": float(slow[-2]), "fast_prev_r": f_prev,
                "slow_prev_r": s_prev, "close": float(c[-1])}

        pos = ctx.position
        if pos is not None:                                         # [E3] 持倉中不開新倉
            if (pos.direction == "long" and down) or (pos.direction == "short" and up):
                return Close("反向交叉", indicators=snap)            # [X2]
            return None                                             # [S2] 止損不移動
        if not (up or down):
            return None
        a = atr(mid["high"], mid["low"], c, p["atr_n"])             # [S1] ATR
        if not math.isfinite(a) or a <= 0:                          # [F1]
            return None
        dist = p["atr_mult"] * a                                    # [S1]
        snap["atr"] = a
        # [P1] 開倉指令不帶手數：倉位由回測設定計算
        if up:
            return Open("long", stop=c[-1] - dist, target=c[-1] + p["rr"] * dist,       # [S1] [X1]
                        indicators=snap)
        return Open("short", stop=c[-1] + dist, target=c[-1] - p["rr"] * dist,          # [S1] [X1]
                    indicators=snap)
