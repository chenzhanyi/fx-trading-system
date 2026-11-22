"""布林帶+RSI+ADX 雙週期均值回歸：按 strategies/yt_c9_sipy3dew_d20d_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Open

DEFAULTS = {
    "bb_period": 20, "bb_mult": 2.0, "rsi_period": 14, "adx_period": 14, "atr_period": 14,
    "rsi_long": 55, "rsi_short": 45, "adx_h1_min": 20, "adx_h4_min": 25, "atr_mult": 4.5,
    "pct_scale": 100, "warmup": 200,
}
# 參數表中全部為「固定」：只接受預設值
FIXED = tuple(DEFAULTS)

H1 = "H1"
H4 = "H4"


def wilder(x, n):
    """[D2] Wilder 平滑：首個平滑值取前 n 個的算術平均，之後 (上一個 × (n-1) + 當前) ÷ n。前 n-1 個為 nan。"""
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    out[n - 1] = float(np.mean(x[:n]))                        # [D2] 首值取前 n 個的算術平均
    for i in range(n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n            # [D2]
    return out


def true_range(h, l, c):
    """[D3] 真實波幅（第一根沒有前一根收盤價，不算）：長度比輸入少 1。"""
    return np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))


def adx_series(h, l, c, n, scale):
    """[D5] ADX 序列（最後一個是當前一根）；根數不足時返回空數組。"""
    tr = true_range(h, l, c)
    up = h[1:] - h[:-1]
    dn = l[:-1] - l[1:]
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    s_tr, s_p, s_m = wilder(tr, n), wilder(pdm, n), wilder(mdm, n)
    s_tr, s_p, s_m = s_tr[n - 1:], s_p[n - 1:], s_m[n - 1:]
    if len(s_tr) < n:
        return np.full(0, np.nan)
    safe = np.where(s_tr > 0, s_tr, 1.0)
    pdi = np.where(s_tr > 0, s_p / safe, 0.0)
    mdi = np.where(s_tr > 0, s_m / safe, 0.0)
    den = pdi + mdi
    dx = np.where(den > 0, scale * np.abs(pdi - mdi) / np.where(den > 0, den, 1.0), 0.0)
    return wilder(dx, n)


def rsi_series(c, n, scale):
    """[D4] RSI 序列（最後一個是當前一根）。"""
    d = c[1:] - c[:-1]
    ag = wilder(np.where(d > 0, d, 0.0), n)
    al = wilder(np.where(d < 0, -d, 0.0), n)
    ok = al > 0
    rs = np.where(ok, ag / np.where(ok, al, 1.0), 0.0)
    return np.where(ok, scale - scale / (1 + rs), scale)


class Strategy:
    title = "布林帶+RSI+ADX 雙週期均值回歸"
    param_labels = {
        "bb_period": "H1 布林帶中軌均線根數", "bb_mult": "布林帶標準差倍數", "rsi_period": "H4 RSI 週期",
        "adx_period": "H1 與 H4 ADX 週期", "atr_period": "H1 ATR 週期", "rsi_long": "做多要求 H4 RSI 高於",
        "rsi_short": "做空要求 H4 RSI 低於", "adx_h1_min": "H1 ADX 須高於", "adx_h4_min": "H4 ADX 須高於",
        "atr_mult": "止損距離（ATR 倍數）", "pct_scale": "RSI、DX 百分數刻度", "warmup": "指標預熱額外根數",
    }
    indicator_labels = {
        "close": "信號收盤（中間價，原值）", "close_r": "信號收盤（取整後）",
        "close_prev": "前一根收盤（原值）", "close_prev_r": "前一根收盤（取整後）",
        "upper": "上軌（原值）", "upper_r": "上軌（取整後）", "upper_prev": "前一根上軌（原值）",
        "upper_prev_r": "前一根上軌（取整後）", "lower": "下軌（原值）", "lower_r": "下軌（取整後）",
        "lower_prev": "前一根下軌（原值）", "lower_prev_r": "前一根下軌（取整後）",
        "rsi_h4": "H4 RSI（當前）", "rsi_h4_prev": "H4 RSI（前一根）", "adx_h1": "H1 ADX（當前）",
        "adx_h1_prev": "H1 ADX（前一根）", "adx_h4": "H4 ADX（當前）", "adx_h4_prev": "H4 ADX（前一根）",
        "atr": "H1 ATR", "high": "信號最高（中間價）", "low": "信號最低（中間價）",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_c9_sipy3dew_d20d_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or float(v) != float(DEFAULTS[name]):
                raise ValueError(f"{name} 是固定參數，只接受預設值 {DEFAULTS[name]}，收到 {v!r}")
            p[name] = DEFAULTS[name]
        self.params = p
        # [D7] 各週期回看根數（規則單「所需數據」）
        self.need_h1 = max(p["bb_period"], p["atr_period"] + 1, 2 * p["adx_period"] + 1) + p["warmup"]
        self.need_h4 = max(p["rsi_period"] + 1, 2 * p["adx_period"] + 1) + p["warmup"]

    def chart_overlays(self) -> list[dict]:
        return []

    def bands(self, c, end):
        """[D1] 以 c[:end] 最後 bb_period 根收盤價算布林帶，返回 (中軌, 上軌, 下軌)。"""
        p = self.params
        w = c[end - p["bb_period"]:end]
        mid = float(np.mean(w))
        sd = float(np.sqrt(np.mean((w - mid) ** 2)))        # 總體標準差
        return mid, mid + p["bb_mult"] * sd, mid - p["bb_mult"] * sd

    def on_bar(self, ctx):
        p = self.params
        b1 = ctx.bars(H1, self.need_h1)
        if len(b1) < self.need_h1:                           # [D7] 數據不足不判斷
            return None
        # [D1] [P1] 價格口徑：中間價
        h1 = ((b1["bid_high"] + b1["ask_high"]) / 2).to_numpy()
        l1 = ((b1["bid_low"] + b1["ask_low"]) / 2).to_numpy()
        c1 = ((b1["bid_close"] + b1["ask_close"]) / 2).to_numpy()
        n = len(c1)
        r = ctx.round_price
        _, up_now, lo_now = self.bands(c1, n)                # [D1]
        _, up_prev, lo_prev = self.bands(c1, n - 1)
        close = float(c1[-1])
        # [D8] 比較前取整
        close_r, up_r, lo_r = r(close), r(up_now), r(lo_now)
        close_prev_r, up_prev_r, lo_prev_r = r(float(c1[-2])), r(up_prev), r(lo_prev)
        snap = {
            "close": close, "close_r": close_r, "close_prev": float(c1[-2]), "close_prev_r": close_prev_r,
            "upper": up_now, "upper_r": up_r, "upper_prev": up_prev, "upper_prev_r": up_prev_r,
            "lower": lo_now, "lower_r": lo_r, "lower_prev": lo_prev, "lower_prev_r": lo_prev_r,
            "high": float(h1[-1]), "low": float(l1[-1]),
        }

        pos = ctx.position
        if pos is not None:
            # [E4] 持倉時只評估 X1、X2；[X4] 建倉所在信號 K 線不評估（持倉在其後的判定才存在）；與 F1–F4 無關
            if pos.direction == "long" and close_r > up_r:            # [X1]
                return Close("收盤高於上軌", indicators=snap)
            if pos.direction == "short" and close_r < lo_r:           # [X2]
                return Close("收盤低於下軌", indicators=snap)
            return None                                               # [X3] 無固定止盈；[S3] 止損不移動

        go_long = close_r < lo_r                                      # [E1]
        go_short = close_r > up_r                                     # [E2]
        if not (go_long or go_short):
            return None

        # [F3] H1 ADX
        adx1 = adx_series(h1, l1, c1, p["adx_period"], p["pct_scale"])
        if len(adx1) < 2:                                             # [D7]
            return None
        # [D6] H4 取已收盤的最後一批
        b4 = ctx.bars(H4, self.need_h4)
        if len(b4) < self.need_h4:                                    # [D7]
            return None
        h4 = ((b4["bid_high"] + b4["ask_high"]) / 2).to_numpy()
        l4 = ((b4["bid_low"] + b4["ask_low"]) / 2).to_numpy()
        c4 = ((b4["bid_close"] + b4["ask_close"]) / 2).to_numpy()
        rsi4 = rsi_series(c4, p["rsi_period"], p["pct_scale"])        # [D4]
        adx4 = adx_series(h4, l4, c4, p["adx_period"], p["pct_scale"])  # [D5]
        if len(rsi4) < 2 or len(adx4) < 2:                            # [D7]
            return None
        rsi_now, adx1_now, adx4_now = float(rsi4[-1]), float(adx1[-1]), float(adx4[-1])
        if not (math.isfinite(rsi_now) and math.isfinite(adx1_now) and math.isfinite(adx4_now)):
            return None                                               # [D7]
        snap["rsi_h4"], snap["rsi_h4_prev"] = rsi_now, float(rsi4[-2])
        snap["adx_h1"], snap["adx_h1_prev"] = adx1_now, float(adx1[-2])
        snap["adx_h4"], snap["adx_h4_prev"] = adx4_now, float(adx4[-2])

        if not adx1_now > p["adx_h1_min"]:                            # [F3]
            return None
        if not adx4_now > p["adx_h4_min"]:                            # [F4]
            return None

        # [S1] [S2] ATR 取信號 K 線處（D3：TR 做 Wilder 平滑）
        atr_arr = wilder(true_range(h1, l1, c1), p["atr_period"])     # [D3]
        a = float(atr_arr[-1])
        if not math.isfinite(a):                                      # [D7]
            return None
        snap["atr"] = a

        # [E3] 市價開倉，下一根開盤成交；不帶止盈；[P1] 不縮小倉位；[S3] 止損不取整
        if go_long and rsi_now > p["rsi_long"]:                       # [F1]
            stop = min(close - p["atr_mult"] * a, float(l1[-1]))      # [S1]
            return Open("long", stop=stop, indicators=snap)
        if go_short and rsi_now < p["rsi_short"]:                     # [F2]
            stop = max(close + p["atr_mult"] * a, float(h1[-1]))      # [S2]
            return Open("short", stop=stop, indicators=snap)
        return None
