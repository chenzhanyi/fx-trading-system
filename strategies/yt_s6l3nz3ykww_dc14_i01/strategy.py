"""高低價雙均線通道 + ADX 與日線 ATR 過濾突破策略：按 strategies/yt_s6l3nz3ykww_dc14_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import sma

DEFAULTS = {"channel_period": 20, "trend_period": 100, "adx_period": 14, "adx_min": 25,
            "atr_d1_period": 14, "atr_d1_pct": 3, "atr_period": 14, "atr_mult": 0.7}
RANGES = {"adx_period": (10, 20), "atr_d1_period": (10, 20), "atr_period": (10, 20)}
FIXED = ("channel_period", "trend_period", "adx_min", "atr_d1_pct", "atr_mult")   # 「固定」：只接受預設值
INT_PARAMS = ("channel_period", "trend_period", "adx_period", "atr_d1_period", "atr_period")

PERCENT = 100          # 百分數換算（D6 的「以百分數表示」、F4 的百分點）
WARMUP_MULT = 10       # 所需數據表：平滑預熱根數 = 10 * 週期
D1_TF = "D1"
H4_TF = "H4"


def mid_arr(b, field):
    """中間價數組（買價與賣價的平均）。"""                                  # [D1]
    return ((b[f"bid_{field}"] + b[f"ask_{field}"]) / 2).to_numpy(dtype=float)


def true_range(high, low, close):
    """真實波幅；第一根沒有前一根收盤價，只用最高價減最低價。"""             # [D5]
    tr = np.empty(len(close))
    tr[0] = high[0] - low[0]
    prev = close[:-1]
    h, l = high[1:], low[1:]
    tr[1:] = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return tr


def wilder_atr(high, low, close, n):
    """Wilder 平滑 ATR：第一個值取前 n 根真實波幅的算術平均，之後 (前值 × (n-1) + 當根) / n。"""   # [D5]
    if len(close) < n:
        return float("nan")
    tr = true_range(high, low, close)
    val = float(tr[:n].mean())
    for x in tr[n:].tolist():
        val = (val * (n - 1) + x) / n
    return val


def wilder_adx(high, low, close, n):
    """Wilder 標準 ADX。"""                                                  # [D6]
    if len(close) < 2 * n:
        return float("nan")
    up = high[1:] - high[:-1]
    down = low[:-1] - low[1:]
    pdm = np.where((up > down) & (up > 0), up, 0.0)
    mdm = np.where((down > up) & (down > 0), down, 0.0)
    tr = true_range(high, low, close)[1:]
    s_p, s_m, s_t = float(pdm[:n].sum()), float(mdm[:n].sum()), float(tr[:n].sum())

    def dx_of(sp, sm, st):
        if st <= 0:
            return 0.0
        pdi = PERCENT * sp / st
        mdi = PERCENT * sm / st
        tot = pdi + mdi
        return 0.0 if tot == 0 else PERCENT * abs(pdi - mdi) / tot

    dxs = [dx_of(s_p, s_m, s_t)]
    for i in range(n, len(tr)):
        s_p = s_p - s_p / n + float(pdm[i])
        s_m = s_m - s_m / n + float(mdm[i])
        s_t = s_t - s_t / n + float(tr[i])
        dxs.append(dx_of(s_p, s_m, s_t))
    if len(dxs) < n:
        return float("nan")
    adx = sum(dxs[:n]) / n
    for d in dxs[n:]:
        adx = (adx * (n - 1) + d) / n
    return adx


class Strategy:
    title = "高低價雙均線通道 + ADX 與日線 ATR 過濾突破"
    param_labels = {"channel_period": "高低價均線根數（H4）", "trend_period": "趨勢均線根數（H4 收盤價）",
                    "adx_period": "ADX 週期（H4）", "adx_min": "ADX 門檻（須大於）",
                    "atr_d1_period": "日線 ATR 週期", "atr_d1_pct": "日線 ATR 佔收盤價百分比門檻",
                    "atr_period": "H4 ATR 週期（出場緩衝與止損）", "atr_mult": "出場緩衝（ATR 倍數）"}
    indicator_labels = {
        "close": "信號收盤（中間價，原值）", "close_r": "信號收盤（取整後）",
        "close_prev": "前一根收盤（原值）", "close_prev_r": "前一根收盤（取整後）",
        "hi": "高價均線（當前一根，原值）", "hi_r": "高價均線（當前一根，取整後）",
        "hi_prev": "高價均線（前一根，原值）", "hi_prev_r": "高價均線（前一根，取整後）",
        "lo": "低價均線（當前一根，原值）", "lo_r": "低價均線（當前一根，取整後）",
        "lo_prev": "低價均線（前一根，原值）", "lo_prev_r": "低價均線（前一根，取整後）",
        "trend": "趨勢均線（原值）", "trend_r": "趨勢均線（取整後）",
        "adx": "ADX", "adx_min": "ADX 門檻",
        "atr": "H4 ATR", "line": "出場線（均線 ∓ 緩衝，原值）", "line_r": "出場線（取整後）",
        "atr_d1": "日線 ATR（原值）", "atr_d1_r": "日線 ATR（取整後）",
        "atr_d1_thr": "日線 ATR 門檻價格（原值）", "atr_d1_thr_r": "日線 ATR 門檻價格（取整後）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_s6l3nz3ykww_dc14_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in DEFAULTS:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是有限數字，收到 {v!r}")
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v) if isinstance(DEFAULTS[name], float) else v
            if name in FIXED and v != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定參數，只接受預設值 {DEFAULTS[name]}，收到 {v}")
            if name in RANGES:
                lo, hi = RANGES[name]
                if not lo <= v <= hi:
                    raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    def on_bar(self, ctx):
        p = self.params
        cp, tp = p["channel_period"], p["trend_period"]
        # 所需數據：H4 回看根數
        need = max(tp, cp + 1, WARMUP_MULT * p["adx_period"], WARMUP_MULT * p["atr_period"]) + 1
        b = ctx.bars(H4_TF, need)
        if len(b) < need:
            return None
        r = ctx.round_price
        hi_a, lo_a, c = mid_arr(b, "high"), mid_arr(b, "low"), mid_arr(b, "close")   # [D1]

        # [D2][D4] 高價均線／低價均線：窗口含當前這根；取當前與前一根的值
        hi_ma = sma(hi_a[-(cp + 1):], cp)
        lo_ma = sma(lo_a[-(cp + 1):], cp)
        hi_now, hi_prev = float(hi_ma[-1]), float(hi_ma[-2])
        lo_now, lo_prev = float(lo_ma[-1]), float(lo_ma[-2])
        c_now, c_prev = float(c[-1]), float(c[-2])
        c_r, c_prev_r = r(c_now), r(c_prev)
        hi_r, hi_prev_r, lo_r, lo_prev_r = r(hi_now), r(hi_prev), r(lo_now), r(lo_prev)

        snap = {"close": c_now, "close_r": c_r, "close_prev": c_prev, "close_prev_r": c_prev_r,
                "hi": hi_now, "hi_r": hi_r, "hi_prev": hi_prev, "hi_prev_r": hi_prev_r,
                "lo": lo_now, "lo_r": lo_r, "lo_prev": lo_prev, "lo_prev_r": lo_prev_r}

        pos = ctx.position
        if pos is not None:
            # [E3] 持倉中不開新倉；只看出場
            atr_n = p["atr_period"]
            a = wilder_atr(hi_a, lo_a, c, atr_n)                                    # [D5]
            if not math.isfinite(a):
                return None
            snap["atr"] = a
            if pos.direction == "long":
                line = lo_now - p["atr_mult"] * a
                line_r = r(line)
                snap["line"], snap["line_r"] = line, line_r
                if c_r < line_r:                                                    # [X1]
                    return Close("X1 多單收盤跌破低價均線緩衝線", indicators=snap)
                return None                                                         # [S2][X3] 不改止損、無止盈
            line = hi_now + p["atr_mult"] * a
            line_r = r(line)
            snap["line"], snap["line_r"] = line, line_r
            if c_r > line_r:                                                        # [X2]
                return Close("X2 空單收盤升破高價均線緩衝線", indicators=snap)
            return None                                                             # [S2][X3]

        # [D7] 上穿／下穿（兩側取整後比較）
        up = c_prev_r <= hi_prev_r and c_r > hi_r                                   # [E1]
        down = c_prev_r >= lo_prev_r and c_r < lo_r                                 # [E2]
        if not (up or down):
            return None

        trend = float(sma(c[-tp:], tp)[-1])                                         # [D3]
        trend_r = r(trend)
        snap["trend"], snap["trend_r"] = trend, trend_r
        if up and not c_r > trend_r:                                                # [F1]
            return None
        if down and not c_r < trend_r:                                              # [F2]
            return None

        adx = wilder_adx(hi_a, lo_a, c, p["adx_period"])                            # [D6]
        snap["adx"], snap["adx_min"] = adx, p["adx_min"]
        if not math.isfinite(adx) or not adx > p["adx_min"]:                        # [F3] [F5]
            return None

        # [D8] 只用已收盤的 D1 K 線，取最後一根上算出的 ATR
        need_d1 = WARMUP_MULT * p["atr_d1_period"] + 1
        d1 = ctx.bars(D1_TF, need_d1)
        if len(d1) < need_d1:
            return None
        atr_d1 = wilder_atr(mid_arr(d1, "high"), mid_arr(d1, "low"), mid_arr(d1, "close"), p["atr_d1_period"])   # [D5]
        if not math.isfinite(atr_d1):
            return None
        thr = c_now * p["atr_d1_pct"] / PERCENT
        atr_d1_r, thr_r = r(atr_d1), r(thr)
        snap.update({"atr_d1": atr_d1, "atr_d1_r": atr_d1_r, "atr_d1_thr": thr, "atr_d1_thr_r": thr_r})
        if not atr_d1_r > thr_r:                                                    # [F4] [F5]
            return None

        a = wilder_atr(hi_a, lo_a, c, p["atr_period"])                              # [D5]
        if not math.isfinite(a):
            return None
        snap["atr"] = a
        # [E3] 下一根開盤市價開倉；[P1] 不帶手數；[P2] 倉位比例 1；[X3] 不帶止盈
        if up:
            stop = lo_now - p["atr_mult"] * a                                       # [S1]
            return Open("long", stop=stop, indicators=snap, size_factor=1)
        stop = hi_now + p["atr_mult"] * a                                           # [S1]
        return Open("short", stop=stop, indicators=snap, size_factor=1)
