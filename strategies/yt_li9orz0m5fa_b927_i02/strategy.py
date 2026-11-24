"""高週期流動性清掃後的三推楔形加雙重破位反轉（H4 限價回撤入場）。

按 strategies/yt_li9orz0m5fa_b927_i02/規則單.md 實現，規則編號見註釋。
做多是做空的鏡像：把 D1 的最高價、最低價、收盤價取負並對調高低後，用同一套做空算法計算（價格取整對正負對稱）。
"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import PlaceOrder
from fx.indicators import atr

DEFAULTS = {"fractal_n": 2, "wedge_span": 40, "liq_lookback": 60, "ext_lookback": 60, "ext_atr": 6,
            "atr_period": 14, "bos_window": 10, "sig_h4": 12, "order_valid": 6, "retrace": 0.5,
            "sl_buffer": 5, "rr": 1.5}
RANGES = {"fractal_n": (2, 3), "wedge_span": (20, 60), "liq_lookback": (40, 120), "ext_lookback": (40, 120),
          "ext_atr": (3, 12), "bos_window": (5, 20), "sig_h4": (6, 24), "order_valid": (3, 12),
          "sl_buffer": (0, 10)}
FIXED = ("atr_period", "retrace", "rr")        # 「固定」：只接受預設值

# 規則單基本信息 / 所需數據表裡給定的常數
POINT = 0.0001          # 點
H4_HOURS = 4            # 一根 H4 的小時數
H4_PER_DAY = 6          # 所需數據表：每個交易日按 6 根 H4 計


def find_candidate(hi, lo, cl, n, span, bos_window, rnd):
    """[D6] 從最新的分型三元組往前找，返回第一組同時滿足 [D4]、[D5] 的候選；沒有返回 None。

    hi / lo / cl 是（已取整的）D1 最高、最低、收盤價；做空用原序列，做多用取負並對調高低後的序列。
    """
    m = len(hi)
    if m < 2 * n + 1:
        return None
    core = hi[n:m - n]
    ok = np.ones(len(core), dtype=bool)
    for s in range(1, n + 1):                                   # [D2] 分型高點：高於左右各 n 根
        ok &= core > hi[n - s:m - n - s]
        ok &= core > hi[n + s:m - n + s]
    fr = np.flatnonzero(ok) + n
    for k in range(len(fr) - 1, 1, -1):                         # [D3][D4] 連續三個分型 H1、H2、H3
        i1, i2, i3 = int(fr[k - 2]), int(fr[k - 1]), int(fr[k])
        h1, h2, h3 = hi[i1], hi[i2], hi[i3]
        if not (h1 < h2 and h2 < h3):                           # [D4](a)
            continue
        if i3 - i1 > span:                                      # [D4](d)
            continue
        l1 = lo[i1 + 1:i2].min()                                # [D4] L1
        l2 = lo[i2 + 1:i3].min()                                # [D4] L2
        if not l1 < l2:                                         # [D4](b)
            continue
        d32, d21 = rnd(h3 - h2), rnd(h2 - h1)
        if not d32 < d21:                                       # [D4](c)
            continue
        after = cl[i3 + 1:]
        below_l2 = np.flatnonzero(after < l2)                   # [D5] B1：第一根收盤低於 L2
        if len(below_l2) == 0:
            continue
        b1 = i3 + 1 + int(below_l2[0])
        below_l1 = np.flatnonzero(cl[b1:] < l1)                 # [D5] B2：自 B1 起第一根收盤低於 L1
        if len(below_l1) == 0:
            continue
        b2 = b1 + int(below_l1[0])
        if b2 - i3 > bos_window:                                # [D5] 距 H3 不超過 bos_window
            continue
        if not hi[i3 + 1:].max() < h3:                          # [D5] H3 之後的最高價都低於 H3
            continue
        return {"i1": i1, "i2": i2, "i3": i3, "b1": b1, "b2": b2, "h1": float(h1), "h2": float(h2),
                "h3": float(h3), "l1": float(l1), "l2": float(l2), "d32": float(d32), "d21": float(d21)}
    return None


class Strategy:
    title = "高週期流動性清掃後的三推楔形加雙重破位反轉"
    param_labels = {"fractal_n": "D1 分型左右根數", "wedge_span": "楔形最大跨度（D1 根數）",
                    "liq_lookback": "清掃左側流動性回看（D1 根數）", "ext_lookback": "延伸幅度回看（D1 根數）",
                    "ext_atr": "延伸幅度下限（D1 ATR 倍數）", "atr_period": "D1 ATR 根數（固定）",
                    "bos_window": "第二次破位距 H3 最多根數（D1）", "sig_h4": "信號後允許掛單窗口（H4 根數）",
                    "order_valid": "掛單有效期（H4 判定次數）", "retrace": "回撤比例（固定）",
                    "sl_buffer": "止損緩衝（點）", "rr": "止盈風險回報比（固定）"}
    indicator_labels = {"ext1": "第 1 個極值（原值）", "ext1_r": "第 1 個極值（取整後）",
                        "ext2": "第 2 個極值（原值）", "ext2_r": "第 2 個極值（取整後）",
                        "ext3": "第 3 個極值 H3/P3（原值）", "ext3_r": "第 3 個極值 H3/P3（取整後）",
                        "gap32_r": "第 3 與第 2 個極值之差（取整後）", "gap21_r": "第 2 與第 1 個極值之差（取整後）",
                        "inner1": "L1/U1（原值）", "inner1_r": "L1/U1（取整後）",
                        "inner2": "L2/U2（原值）", "inner2_r": "L2/U2（取整後）",
                        "bos1_close": "B1 收盤（原值）", "bos1_close_r": "B1 收盤（取整後）",
                        "bos2_close": "B2 收盤（原值）", "bos2_close_r": "B2 收盤（取整後）",
                        "liq_ref": "清掃的左側極值（原值）", "liq_ref_r": "清掃的左側極值（取整後）",
                        "ext_range": "延伸幅度（原值）", "ext_range_r": "延伸幅度（取整後）",
                        "ext_need": "延伸下限 = ext_atr × ATR（原值）", "ext_need_r": "延伸下限（取整後）",
                        "atr_d1": "D1 平均真實波幅", "impulse": "H4 脈衝極值（原值）",
                        "h4_close": "H4 收盤（原值）", "h4_close_r": "H4 收盤（取整後）",
                        "entry": "掛單價（原值）", "entry_r": "掛單價（取整後）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_li9orz0m5fa_b927_i02 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if name in FIXED:
                if float(v) != float(default):
                    raise ValueError(f"{name} 是固定參數，只接受 {default}，收到 {v}")
                p[name] = default
                continue
            if isinstance(default, int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            lo, hi = RANGES[name]
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # [D6] 已觸發過掛單的 H3 / P3 所在 D1 K 線（開盤時刻的整數值）
        self.fired = set()

    def on_bar(self, ctx):
        p = self.params
        # [E2] 條件 3 / [E4]：當前無持倉、無掛單（引擎統一行為）
        if ctx.position is not None or ctx.order is not None:
            return None
        n = p["fractal_n"]
        need_d1 = (p["wedge_span"] + max(p["liq_lookback"], p["ext_lookback"]) + p["bos_window"]
                   + p["sig_h4"] // H4_PER_DAY + 2 * n + p["atr_period"] + 3)
        need_h4 = (p["bos_window"] + 3) * H4_PER_DAY + p["sig_h4"]
        d1 = ctx.bars("D1", need_d1)
        if len(d1) < need_d1:
            return None
        h4 = ctx.bars("H4", need_h4)
        if len(h4) < need_h4:
            return None

        r = ctx.round_price                                      # [D1] 比較前取整
        # [D1] 中間價；D1 / H4 的高低收
        hraw = ((d1["bid_high"] + d1["ask_high"]) / 2).to_numpy()
        lraw = ((d1["bid_low"] + d1["ask_low"]) / 2).to_numpy()
        craw = ((d1["bid_close"] + d1["ask_close"]) / 2).to_numpy()
        hr = np.array([r(x) for x in hraw])
        lr = np.array([r(x) for x in lraw])
        cr = np.array([r(x) for x in craw])
        d1_close_t = d1["close_time"].values
        d1_open_i = d1["open_time"].values.astype("int64")

        # [E1] 做空候選（頂部三推楔形 + 雙重破位）；[E3] 做多候選（底部，鏡像：取負並對調高低）
        cand_s = find_candidate(hr, lr, cr, n, p["wedge_span"], p["bos_window"], r)       # [D6]
        cand_l = find_candidate(-lr, -hr, -cr, n, p["wedge_span"], p["bos_window"], r)    # [D6]
        if cand_s is None and cand_l is None:
            return None
        if cand_s is not None and cand_l is not None:            # [D6] 兩側同時存在
            t_s, t_l = d1_close_t[cand_s["b2"]], d1_close_t[cand_l["b2"]]
            if t_s == t_l:                                       # [D6] T 相同不開倉
                return None
            sign = 1 if t_s > t_l else -1                        # [D6] 取 T 較晚者
        else:
            sign = 1 if cand_s is not None else -1
        cand = cand_s if sign == 1 else cand_l
        direction = "short" if sign == 1 else "long"
        hi_s, lo_s = (hr, lr) if sign == 1 else (-lr, -hr)       # 符號空間下的 D1 高、低
        hraw_s = hraw if sign == 1 else -lraw                    # 符號空間下的 D1 最高價原值
        i1, i3, b2 = cand["i1"], cand["i3"], cand["b2"]
        h3_raw = float(hraw_s[i3])

        # [E2] 條件 2 / [E4]：該 H3（P3）所在 D1 K 線尚未觸發過掛單
        key = int(d1_open_i[i3])
        if key in self.fired:
            return None
        # [E2] 條件 1 / [E4]：當前 H4 收盤時刻不早於 T，且早於 T 加 sig_h4 根 H4 的時長
        h4_close_t = h4["close_time"].values
        t_sig = d1_close_t[b2]
        now_t = h4_close_t[-1]
        window = np.timedelta64(p["sig_h4"] * H4_HOURS, "h")
        if not (now_t >= t_sig and now_t < t_sig + window):
            return None

        # [F1][F2] 清掃左側流動性：H3 高於 i1 之前 liq_lookback 根 D1 最高價的最大值（做多鏡像）
        liq = p["liq_lookback"]
        if i1 < liq:
            return None
        liq_ref = hi_s[i1 - liq:i1].max()
        if not cand["h3"] > liq_ref:                             # [F2]
            return None
        # [F3][F4] 延伸幅度（[D7] D1 平均真實波幅，截止於 i3）
        ext = p["ext_lookback"]
        if i3 < ext:
            return None
        a = atr(hraw[:i3 + 1], lraw[:i3 + 1], craw[:i3 + 1], p["atr_period"])      # [D7]
        if not np.isfinite(a):
            return None
        ext_low = lo_s[i3 - ext:i3 + 1].min()
        ext_range = r(cand["h3"] - ext_low)
        ext_need = r(p["ext_atr"] * a)
        if not ext_range >= ext_need:                            # [F4]
            return None
        # [F5] 沒有不經 E1 / E3 的入場：能走到這裡的都已經過三推楔形與雙重破位

        # [E2][E4] 脈衝極值：開盤時刻不早於 H3（P3）所在 D1 K 線收盤時刻的已收盤 H4 K 線
        h4_hi = ((h4["bid_high"] + h4["ask_high"]) / 2).to_numpy()
        h4_lo = ((h4["bid_low"] + h4["ask_low"]) / 2).to_numpy()
        h4_cl = ((h4["bid_close"] + h4["ask_close"]) / 2).to_numpy()
        h4_lo_s = h4_lo if sign == 1 else -h4_hi                 # 符號空間下的 H4 最低價
        mask = h4["open_time"].values >= d1_close_t[i3]
        if not mask.any():
            return None
        imp = float(h4_lo_s[mask].min())                         # LowImp（做多為 HighImp 取負）
        entry = h3_raw - (h3_raw - imp) * p["retrace"]           # [E2][E4] 掛單價（不取整，[D1]）
        c_s = float(h4_cl[-1]) * sign                            # 符號空間下的 H4 收盤
        c_r, e_r = r(c_s), r(entry)
        if not c_r < e_r:                                        # [E2][E4] 收盤須已越過掛單價，否則不掛單
            return None

        # [S1][S2] 止損：H3 之上加 sl_buffer 點（做多 P3 之下）；H3 取原值不取整
        stop_s = h3_raw + p["sl_buffer"] * POINT
        # [X1][X2] 止盈：以掛單價為入場價，風險 R = |E − 止損|，止盈距離 = rr × R
        risk = abs(entry - stop_s)
        target_s = entry - p["rr"] * risk
        # [S3] 開倉後止損不移動；[X3] 除止損與止盈外沒有規則出場；[P1] 不帶手數，倉位由回測設定決定
        if not entry < stop_s:                                   # 引擎要求止損在虧損一側（結構保護）
            return None

        snap = {"ext1": sign * float(hraw_s[cand["i1"]]), "ext1_r": sign * cand["h1"],
                "ext2": sign * float(hraw_s[cand["i2"]]), "ext2_r": sign * cand["h2"],
                "ext3": sign * h3_raw, "ext3_r": sign * cand["h3"],
                "gap32_r": cand["d32"], "gap21_r": cand["d21"],
                "inner1_r": sign * cand["l1"], "inner2_r": sign * cand["l2"],
                "bos1_close": float(craw[cand["b1"]]), "bos1_close_r": float(cr[cand["b1"]]),
                "bos2_close": float(craw[b2]), "bos2_close_r": float(cr[b2]),
                "liq_ref_r": sign * float(liq_ref),
                "ext_range_r": float(ext_range), "ext_need": float(p["ext_atr"] * a),
                "ext_need_r": float(ext_need), "atr_d1": float(a),
                "impulse": sign * imp, "h4_close": float(h4_cl[-1]), "h4_close_r": sign * float(c_r),
                "entry": sign * entry, "entry_r": sign * float(e_r)}
        self.fired.add(key)                                      # [D6][E5] 該 H3（P3）不再重新掛單
        # [E5] 掛單有效期 order_valid 次判定，到期撤銷；[E2] Sell Limit / [E4] Buy Limit
        return PlaceOrder("limit", direction, price=sign * entry, stop=sign * stop_s,
                          target=sign * target_s, expire_bars=p["order_valid"], indicators=snap)
