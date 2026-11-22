"""H1 的 25 EMA／50 EMA 交叉疊加 ATR(14) 上穿 5 LWMA 波動率確認策略（yt_fpialigfi0y_c14f_i01）。

規則編號見 規則單.md：D1–D7、E1–E5、F1、S1–S3、X1–X3、P1。
"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {
    "fast": 25,
    "slow": 50,
    "atr_period": 14,
    "lwma_period": 5,
    "sync_window": 3,
    "sl_dist": 30,
    "tp_dist": 60,
    "ema_warmup": 250,
}

FIXED = ("fast", "slow", "atr_period", "lwma_period", "ema_warmup")
RANGES = {"sync_window": (1, 6), "sl_dist": (25, 30), "tp_dist": (50, 60)}

POINT = 0.0001  # 基本信息「點」


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for k in FIXED:  # 固定參數只接受預設值
            if isinstance(p[k], bool) or p[k] != DEFAULTS[k]:
                raise ValueError(f"參數 {k} 固定為 {DEFAULTS[k]}，收到 {p[k]!r}")
        for k, (lo, hi) in RANGES.items():
            if not is_number(p[k]) or not lo <= p[k] <= hi:
                raise ValueError(f"參數 {k} 須在 {lo}–{hi}，收到 {p[k]!r}")
        if isinstance(p["sync_window"], float) and p["sync_window"] != int(p["sync_window"]):
            raise ValueError("sync_window 須為整數")
        p["sync_window"] = int(p["sync_window"])
        self.params = p
        self.need = max(p["ema_warmup"], p["atr_period"] + p["lwma_period"] + p["sync_window"] + 1)

    @staticmethod
    def ema_series(c, period):
        # [D2] 起始值取窗口最舊一根的中間收盤價，之後遞推
        k = 2 / (period + 1)
        vals = c.tolist()
        e = vals[0]
        out = [e]
        for x in vals[1:]:
            e = e + k * (x - e)
            out.append(e)
        return out

    def on_bar(self, ctx):
        p = self.params
        # [E5] 同一時刻已有持倉時不開新倉
        if ctx.position is not None:
            return None
        b = ctx.bars(ctx.timeframe, self.need)
        n = len(b)
        if n < self.need:
            return None
        # [D1] 中間價
        hi = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()
        lo = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()
        cl = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        ask_c, bid_c = b["ask_close"].to_numpy(), b["bid_close"].to_numpy()
        w = p["sync_window"]
        na, nl = p["atr_period"], p["lwma_period"]

        # [D2] EMA
        fast = self.ema_series(cl, p["fast"])
        slow = self.ema_series(cl, p["slow"])
        # [D3] TR 與 ATR（TR 下標 i 對應第 i+1 根；ATR 為最近 atr_period 個 TR 的簡單平均）
        prev_c = cl[:-1]
        tr = np.maximum(hi[1:] - lo[1:], np.maximum(np.abs(hi[1:] - prev_c), np.abs(lo[1:] - prev_c)))
        csum = np.cumsum(np.insert(tr, 0, 0.0))
        # atr_at(j)：第 j 根（整體下標）的 ATR，用 TR 下標 j-na .. j-1
        def atr_at(j):
            return float((csum[j] - csum[j - na]) / na)

        # [D4] ATR 的 LWMA：最舊權重 1，最新權重 lwma_period
        wts = np.arange(1, nl + 1, dtype=float)
        wsum = float(wts.sum())
        last = n - 1
        offs = list(range(w + 1))  # 0 = 當前一根，1 = 前一根，…
        atr_v, lwma_v = {}, {}
        for o in offs:
            j = last - o
            seg = np.array([atr_at(j - nl + 1 + t) for t in range(nl)])
            atr_v[o] = atr_at(j)
            lwma_v[o] = float((seg * wts).sum() / wsum)

        rp = ctx.round_price
        fast_r = {o: rp(fast[last - o]) for o in offs}
        slow_r = {o: rp(slow[last - o]) for o in offs}
        atr_r = {o: rp(atr_v[o]) for o in offs}
        lwma_r = {o: rp(lwma_v[o]) for o in offs}

        # [D5] 均線上穿／下穿事件（o 為該事件所在 K 線的偏移，需用到 o+1）
        def ema_up(o):
            return fast_r[o + 1] <= slow_r[o + 1] and fast_r[o] > slow_r[o]

        def ema_down(o):
            return fast_r[o + 1] >= slow_r[o + 1] and fast_r[o] < slow_r[o]

        # [D6] ATR 上穿事件
        def atr_up(o):
            return atr_r[o + 1] <= lwma_r[o + 1] and atr_r[o] > lwma_r[o]

        # [D7] 同步窗口：最近 sync_window 根（含當前），偏移 0 .. w-1
        win = range(w)
        # [E1] 做多方向的均線條件
        long_ema = any(ema_up(o) for o in win)
        # [E2] 做空方向的均線條件
        short_ema = any(ema_down(o) for o in win)
        # [E3] 波動率確認（不分方向）
        atr_ok = any(atr_up(o) for o in win)
        # [F1] 當前 ATR 取整後高於 LWMA 取整後
        f1 = atr_r[0] > lwma_r[0]
        # [E4] 當前這根至少有一個事件
        long_now = ema_up(0) or atr_up(0)
        short_now = ema_down(0) or atr_up(0)

        go_long = long_ema and atr_ok and long_now and f1
        go_short = short_ema and atr_ok and short_now and f1
        if not (go_long or go_short):
            return None

        # 快照：窗口內各根的原值與取整值（0 = 當前，1 = prev，其餘 m{o}），只記錄不參與判斷
        snap = {}
        for o in offs:
            suf = "" if o == 0 else ("_prev" if o == 1 else f"_m{o}")
            snap["fast" + suf], snap["fast" + suf + "_r"] = float(fast[last - o]), fast_r[o]
            snap["slow" + suf], snap["slow" + suf + "_r"] = float(slow[last - o]), slow_r[o]
            snap["atr" + suf], snap["atr" + suf + "_r"] = atr_v[o], atr_r[o]
            snap["lwma" + suf], snap["lwma" + suf + "_r"] = lwma_v[o], lwma_r[o]
        snap["ema_up_now"], snap["ema_down_now"], snap["atr_up_now"] = ema_up(0), ema_down(0), atr_up(0)
        snap["long_ema"], snap["short_ema"], snap["atr_ok"] = long_ema, short_ema, atr_ok

        # [E5] 市價開倉，不縮小倉位 [P1]
        # [S3][X3] 之後不移動止損，不設其他出場
        if go_long:
            ref = float(ask_c[-1])  # [S2][X2] 做多參考價：當根收盤賣價
            snap["ref"] = ref
            return Open(
                "long",
                stop=ref - p["sl_dist"] * POINT,  # [S1][S2]
                target=ref + p["tp_dist"] * POINT,  # [X1][X2]
                indicators=snap,
                size_factor=1.0,
            )
        ref = float(bid_c[-1])  # [S2][X2] 做空參考價：當根收盤買價
        snap["ref"] = ref
        return Open(
            "short",
            stop=ref + p["sl_dist"] * POINT,  # [S1][S2]
            target=ref - p["tp_dist"] * POINT,  # [X1][X2]
            indicators=snap,
            size_factor=1.0,
        )
