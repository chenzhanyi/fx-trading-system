"""關鍵事件錨定 VWAP 波段趨勢過濾策略（yt_d2p_0xh6aem_93b6_i01）。

H1 收盤判定：以最近 anchor_lookback 根 D1 中 volume 最大者為錨定日，算 AVWAP；
價格在 AVWAP 上方只做多、下方只做空，入場為 brk_n 根 H1 收盤突破，止損為 D1 ATR 倍數，
持倉靠止損或收盤越過 AVWAP 離場。
"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr

DEFAULTS = {"anchor_lookback": 20, "brk_n": 24, "atr_period": 14, "atr_mult": 2.0}

# 允許範圍（含端點）
RANGES = {"anchor_lookback": (10, 60), "brk_n": (12, 72), "atr_period": (10, 20), "atr_mult": (1.5, 4.0)}

# 所需數據表：每個交易日的 H1 根數上限
H1_PER_DAY = 24


class Strategy:
    title = "關鍵事件錨定 VWAP 波段趨勢過濾"
    param_labels = {"anchor_lookback": "選錨定日回看的 D1 根數", "brk_n": "突破參照的 H1 根數",
                    "atr_period": "D1 ATR 根數", "atr_mult": "初始止損（D1 ATR 倍數）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"本策略沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for k in ("anchor_lookback", "brk_n", "atr_period"):
            v = p[k]
            if isinstance(v, bool) or not isinstance(v, (int, np.integer)) or int(v) != v:
                raise ValueError(f"{k} 必須是整數，收到 {v!r}")
            p[k] = int(v)
        v = p["atr_mult"]
        if isinstance(v, bool) or not isinstance(v, (int, float, np.integer, np.floating)):
            raise ValueError(f"atr_mult 必須是數字，收到 {v!r}")
        p["atr_mult"] = float(v)
        for k, (lo, hi) in RANGES.items():
            if not lo <= p[k] <= hi:
                raise ValueError(f"{k}={p[k]!r} 超出允許範圍 {lo}–{hi}")
        self.params = p

    def on_bar(self, ctx):
        p = self.params
        al, bn, ap, am = p["anchor_lookback"], p["brk_n"], p["atr_period"], p["atr_mult"]
        d1_need = max(al, ap + 1)
        h1_need = max((al + 1) * H1_PER_DAY, bn + 1)

        d1 = ctx.bars("D1", d1_need)
        if len(d1) < d1_need:
            return None
        h1 = ctx.bars("H1", h1_need)
        if len(h1) < bn + 1:
            return None

        # [D1] 最近 anchor_lookback 根已收盤 D1 中 volume 最大者；並列取最近
        d1_vol = d1["volume"].to_numpy(dtype=float)[-al:]
        d1_open = d1["open_time"].to_numpy()[-al:]
        if not np.all(np.isfinite(d1_vol)):
            return None
        idx = len(d1_vol) - 1 - int(np.argmax(d1_vol[::-1]))
        anchor_open = d1_open[idx]

        # [D2] 錨定 VWAP：錨定日開盤起的所有已收盤 H1（含當前），中間價典型價按 volume 加權
        h_open = h1["open_time"].to_numpy()
        h_high = ((h1["bid_high"] + h1["ask_high"]) / 2).to_numpy(dtype=float)
        h_low = ((h1["bid_low"] + h1["ask_low"]) / 2).to_numpy(dtype=float)
        h_close = ((h1["bid_close"] + h1["ask_close"]) / 2).to_numpy(dtype=float)
        h_vol = h1["volume"].to_numpy(dtype=float)
        sel = h_open >= anchor_open
        tp = (h_high[sel] + h_low[sel] + h_close[sel]) / (2 + 1)
        vol = h_vol[sel]
        if len(vol) == 0 or not np.all(np.isfinite(vol)):
            return None
        cum_v = np.cumsum(vol)
        if not cum_v[-1] > 0:
            return None  # [D2] volume 之和為 0：不開倉也不平倉
        cum_pv = np.cumsum(tp * vol)
        avwap = float(cum_pv[-1] / cum_v[-1])
        has_prev = len(vol) >= 2 and cum_v[-2] > 0
        avwap_prev = float(cum_pv[-2] / cum_v[-2]) if has_prev else float("nan")

        # [D5] 比較前一律按報價單位取整
        close = float(h_close[-1])
        close_prev = float(h_close[-2])
        close_r = ctx.round_price(close)
        close_prev_r = ctx.round_price(close_prev)
        avwap_r = ctx.round_price(avwap)
        avwap_prev_r = ctx.round_price(avwap_prev) if has_prev else float("nan")

        snap = {"close": close, "close_r": close_r, "close_prev": close_prev, "close_prev_r": close_prev_r,
                "avwap": avwap, "avwap_r": avwap_r, "avwap_prev": avwap_prev, "avwap_prev_r": avwap_prev_r}

        pos = ctx.position
        if pos is not None:
            # [X1] 多單：收盤價低於 AVWAP 則市價全平
            if pos.direction == "long" and close_r < avwap_r:
                return Close("X1 多單收盤跌破 AVWAP", indicators=snap)
            # [X2] 空單：收盤價高於 AVWAP 則市價全平
            if pos.direction == "short" and close_r > avwap_r:
                return Close("X2 空單收盤突破 AVWAP", indicators=snap)
            # [X3] 不設固定止盈；[S2] 止損開倉後不移動——持倉期間不發任何改單
            return None

        # [D3] 當前這根之前連續 brk_n 根已收盤 H1 的中間價最高價最大值與最低價最小值
        hh = float(np.max(h_high[-bn - 1:-1]))
        ll = float(np.min(h_low[-bn - 1:-1]))
        hh_r = ctx.round_price(hh)
        ll_r = ctx.round_price(ll)

        # [E1] 做多突破 + [F1] 收盤高於 AVWAP
        go_long = close_r > hh_r and close_r > avwap_r
        # [E2] 做空突破 + [F2] 收盤低於 AVWAP
        go_short = close_r < ll_r and close_r < avwap_r
        if not (go_long or go_short):
            return None

        # [D4] D1 ATR：最近 atr_period 根已收盤 D1 的真實波幅算術平均（中間價）
        d_high = ((d1["bid_high"] + d1["ask_high"]) / 2).to_numpy(dtype=float)
        d_low = ((d1["bid_low"] + d1["ask_low"]) / 2).to_numpy(dtype=float)
        d_close = ((d1["bid_close"] + d1["ask_close"]) / 2).to_numpy(dtype=float)
        a = atr(d_high, d_low, d_close, ap)
        if not np.isfinite(a) or a <= 0:
            return None
        dist = am * a  # [S1] 止損距離 = atr_mult × ATR，不取整

        snap.update({"brk_high": hh, "brk_high_r": hh_r, "brk_low": ll, "brk_low_r": ll_r,
                     "atr": a, "anchor_volume": float(d1_vol[idx])})

        # [E3] 收盤判定成立且空倉：市價開倉，帶 S1 止損，不帶止盈（X3）
        # [P1] 沿用平台基礎倉位；[P2] 不帶 size_factor（不縮小倉位）
        if go_long:
            return Open("long", stop=close - dist, indicators=snap)
        return Open("short", stop=close + dist, indicators=snap)
