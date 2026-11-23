"""流動性誘導陷阱與真實供需區策略：按 strategies/yt_nudje7wt_vs_8908_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import PlaceOrder

DEFAULTS = {"swing_n": 3, "lookback": 192, "eq_tol": 2, "fvg_min": 3, "sl_buffer": 2, "order_expiry": 96}
RANGES = {"swing_n": (2, 5), "lookback": (96, 480), "eq_tol": (1, 5), "fvg_min": (2, 10),
          "sl_buffer": (1, 5), "order_expiry": (32, 288)}

POINT = 0.0001  # 規則單基本信息「點」：1 點 = 0.0001（參數單位換算，不是策略參數）

# 每根已收盤 K 線在狀態列表裡的一行：下列列序
COLUMNS = ("h", "l", "bh", "bl", "hraw", "lraw", "bhraw", "blraw")
C_H, C_L, C_BH, C_BL, C_HRAW, C_LRAW, C_BHRAW, C_BLRAW = tuple(range(len(COLUMNS)))


def find_swings(h, l, n):
    """[D2] 擺動高低點：每一根都要比左右各 n 根（嚴格）；只取已確認且序號在最近 lookback 根內者。
    陣列長度為 lookback + swing_n，所以可取序號範圍正好是 [n, 長度 - 1 - n]。"""
    m = len(h)
    idx = np.arange(n, m - n)
    hi_ok = np.ones(len(idx), dtype=bool)
    lo_ok = np.ones(len(idx), dtype=bool)
    for j in range(1, n + 1):
        hi_ok &= (h[idx] > h[idx - j]) & (h[idx] > h[idx + j])
        lo_ok &= (l[idx] < l[idx - j]) & (l[idx] < l[idx + j])
    return idx[hi_ok], idx[lo_ok]


def pair(name, i, rounded, raw):
    """快照：同一根 K 線上某個值的原值與取整後的值。"""
    return {name: float(raw[i]), name + "_r": float(rounded[i])}


class Strategy:
    title = "流動性誘導陷阱與真實供需區"
    param_labels = {"swing_n": "擺動點左右根數", "lookback": "回看根數", "eq_tol": "相等高低點容差（點）",
                    "fvg_min": "缺口最小值（點）", "sl_buffer": "止損外加距離（點）",
                    "order_expiry": "掛單有效期（判定次數）"}
    indicator_labels = {"z1": "誘導區擺動點", "z2_edge": "真實區近端邊緣（掛單價）", "z2_ext": "真實區外沿極點",
                        "eq": "相等高低點", "gap_lo": "缺口下沿", "gap_up": "缺口上沿",
                        "gap_size": "缺口大小", "tp_extreme": "止盈極值"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_nudje7wt_vs_8908_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or float(v) != int(v):
                raise ValueError(f"{name} 必須是整數，收到 {v!r}")
            v = int(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # 跨 K 線狀態：已看過的已收盤 K 線（取整後與原值），及最後一根的收盤時間
        self.rows = []
        self.last_close = None

    def update_rows(self, ctx, b, need):
        """只對上次判定之後新收盤的 K 線做中間價與取整（[D1]）。"""
        r = ctx.round_price
        mid = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("open", "high", "low", "close")}
        ct = b["close_time"].to_numpy()
        total = len(ct)
        n_new = total
        if self.last_close is not None:
            n_new = 0
            for j in range(total - 1, -1, -1):
                if ct[j] == self.last_close:
                    break
                n_new += 1
            else:
                n_new = total          # 與已存的 K 線接不上，整窗重建
        if n_new == total:
            self.rows = []
        for j in range(total - n_new, total):
            o_raw, c_raw = float(mid["open"][j]), float(mid["close"][j])
            h_raw, l_raw = float(mid["high"][j]), float(mid["low"][j])
            bh_raw, bl_raw = max(o_raw, c_raw), min(o_raw, c_raw)
            self.rows.append((r(h_raw), r(l_raw), r(bh_raw), r(bl_raw), h_raw, l_raw, bh_raw, bl_raw))
        self.last_close = ct[-1]
        if len(self.rows) > need + need:
            self.rows = self.rows[-need:]

    def structure(self, r, h, l, sh, sl, tol_r):
        """[F3] 結構判定：回傳 (下跌結構, 上升結構)。"""
        if len(sh) < 2 or len(sl) < 2:
            return False, False
        h1, h0 = h[sh[-1]], h[sh[-2]]
        l1, l0 = l[sl[-1]], l[sl[-2]]
        down = h1 <= r(h0 + tol_r) and l1 < l0          # [F1] [F3]
        up = l1 >= r(l0 - tol_r) and h1 > h0            # [F2] [F3]
        return down, up

    def short_setup(self, r, a, sh, tol_r, fvg_r):
        """[D6] 做空設定的機械識別。成立回傳 (z1, z2, e, k) 的序號，否則 None。"""
        h, bh = a[:, C_H], a[:, C_BH]
        l = a[:, C_L]
        if len(sh) < 2:
            return None
        s1 = int(sh[-1])                                   # [D6] 第一步 Z1
        z1_up = h[s1]                                      # [D3] 供應區上沿
        if h[s1 + 1:].max() > z1_up:                       # [D6] Z1 已被掃破則不成立
            return None
        sm = np.maximum.accumulate(h[::-1])[::-1]          # sm[k] = max(h[k:])
        for pos in range(len(sh) - 2, -1, -1):             # [D6] 第三步：由近到遠
            s2 = int(sh[pos])
            z2_lo = bh[s2]                                 # [D3] 供應區下沿
            if not z2_lo > z1_up:                          # [D6] (a)
                continue
            if not sm[s2 + 1] < z2_lo:                     # [D6] (b) 未測試
                continue
            e_found = None                                 # [D6] 第二步：相等高點
            for e in sh[pos + 1:-1]:
                if r(abs(h[e] - z1_up)) <= tol_r:
                    e_found = int(e)
                    break
            if e_found is None:
                continue
            # [D5] 做空：Z1 是誘導區、Z2 是其上方隔著缺口的未測試真實區
            ks = np.arange(s2 + 2, s1)                     # [D6] 第四步：缺口（末根序號 k，首根 k-2）
            # [D4] 看跌缺口：末根最高價 < 首根最低價；缺口下沿 = 末根最高價，上沿 = 首根最低價
            if len(ks) == 0:
                continue
            ok = (h[ks] < l[ks - 2]) & (l[ks - 2] <= z2_lo) & (h[ks] > z1_up) & (sm[ks + 1] < h[ks])
            for k in ks[ok][::-1]:
                k = int(k)
                if r(l[k - 2] - h[k]) >= fvg_r:
                    return s1, s2, e_found, k
        return None

    def long_setup(self, r, a, sl, tol_r, fvg_r):
        """[D7] 做多設定的機械識別（D6 的鏡像）。成立回傳 (z1, z2, e, k) 的序號，否則 None。"""
        h, bl = a[:, C_H], a[:, C_BL]
        l = a[:, C_L]
        if len(sl) < 2:
            return None
        s1 = int(sl[-1])                                   # [D7] 第一步 Z1
        z1_lo = l[s1]                                      # [D3] 需求區下沿
        if l[s1 + 1:].min() < z1_lo:                       # [D7] Z1 已被掃破則不成立
            return None
        sm = np.minimum.accumulate(l[::-1])[::-1]          # sm[k] = min(l[k:])
        for pos in range(len(sl) - 2, -1, -1):             # [D7] 第三步：由近到遠
            s2 = int(sl[pos])
            z2_up = bl[s2]                                 # [D3] 需求區上沿
            if not z2_up < z1_lo:                          # [D7] (a)
                continue
            if not sm[s2 + 1] > z2_up:                     # [D7] (b) 未測試
                continue
            e_found = None                                 # [D7] 第二步：相等低點
            for e in sl[pos + 1:-1]:
                if r(abs(l[e] - z1_lo)) <= tol_r:
                    e_found = int(e)
                    break
            if e_found is None:
                continue
            # [D5] 做多：Z1 是誘導區、Z2 是其下方隔著缺口的未測試真實區
            ks = np.arange(s2 + 2, s1)                     # [D7] 第四步：缺口（末根序號 k，首根 k-2）
            # [D4] 看漲缺口：末根最低價 > 首根最高價；缺口下沿 = 首根最高價，上沿 = 末根最低價
            if len(ks) == 0:
                continue
            ok = (l[ks] > h[ks - 2]) & (h[ks - 2] >= z2_up) & (l[ks] < z1_lo) & (sm[ks + 1] > l[ks])
            for k in ks[ok][::-1]:
                k = int(k)
                if r(l[k] - h[k - 2]) >= fvg_r:
                    return s1, s2, e_found, k
        return None

    def on_bar(self, ctx):
        p = self.params
        if ctx.position is not None or ctx.order is not None:      # [E4] 有持倉或掛單時不發新單
            return None                                            # [S3] [X3] 開倉後不改單、不主動平倉
        need = p["lookback"] + p["swing_n"]                        # 所需數據：lookback + swing_n
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        r = ctx.round_price
        self.update_rows(ctx, b, need)                             # [D1] 中間價並取整
        a = np.array(self.rows[-need:], dtype=float)
        h, l = a[:, C_H], a[:, C_L]
        sh, sl = find_swings(h, l, p["swing_n"])                   # [D2]
        tol_r = r(p["eq_tol"] * POINT)
        down, up = self.structure(r, h, l, sh, sl, tol_r)          # [F3]
        fvg_r = r(p["fvg_min"] * POINT)
        buf = p["sl_buffer"] * POINT
        res_s = self.short_setup(r, a, sh, tol_r, fvg_r) if down else None    # [F1] [E1] [D6]
        res_l = self.long_setup(r, a, sl, tol_r, fvg_r) if up else None       # [F2] [E2] [D7]
        if (res_s is None) == (res_l is None):    # [E4] 同時成立或都不成立：不發單（一次只持一張單）
            return None
        raw_h, raw_l = a[:, C_HRAW], a[:, C_LRAW]
        snap = {"tol_r": tol_r, "fvg_min_r": fvg_r, "swing_n": float(p["swing_n"])}
        if res_s is not None:
            s1, s2, e, k = res_s
            price = float(a[s2, C_BH])                             # [E3] 掛單價：Z2 供應區下沿（取整後）
            stop = float(a[s2, C_HRAW]) + buf                      # [S1] [S2] Z2 上沿原值加緩衝，不取整
            target = float(raw_l[s2:].min())                       # [X1] [X2] Z2 擺動點起到當前的最低價原值
            snap.update(pair("z1_hi", s1, a[:, C_H], raw_h))
            snap.update(pair("z2_lo", s2, a[:, C_BH], a[:, C_BHRAW]))
            snap.update(pair("z2_hi", s2, a[:, C_H], raw_h))
            snap.update(pair("eq_hi", e, a[:, C_H], raw_h))
            snap.update(pair("gap_lo", k, a[:, C_H], raw_h))
            snap.update(pair("gap_up", k - 2, a[:, C_L], raw_l))
            snap.update({"gap_size": float(raw_l[k - 2] - raw_h[k]), "gap_size_r": r(l[k - 2] - h[k])})
            i_tp = s2 + int(np.argmin(raw_l[s2:]))
            snap.update(pair("tp_extreme", i_tp, a[:, C_L], raw_l))
            snap.update({"struct_hi": float(raw_h[sh[-1]]), "struct_hi_r": float(h[sh[-1]]),
                         "struct_hi_prev": float(raw_h[sh[-2]]), "struct_hi_prev_r": float(h[sh[-2]]),
                         "struct_lo": float(raw_l[sl[-1]]), "struct_lo_r": float(l[sl[-1]]),
                         "struct_lo_prev": float(raw_l[sl[-2]]), "struct_lo_prev_r": float(l[sl[-2]])})
            return PlaceOrder("limit", "short", price, stop, target=target,       # [E1] [E3] [E5] [P1]
                              expire_bars=p["order_expiry"], indicators=snap)     # [E4]
        s1, s2, e, k = res_l
        price = float(a[s2, C_BL])                                 # [E3] 掛單價：Z2 需求區上沿（取整後）
        stop = float(a[s2, C_LRAW]) - buf                          # [S1] [S2] Z2 下沿原值減緩衝，不取整
        target = float(raw_h[s2:].max())                           # [X1] [X2] Z2 擺動點起到當前的最高價原值
        snap.update(pair("z1_lo", s1, a[:, C_L], raw_l))
        snap.update(pair("z2_up", s2, a[:, C_BL], a[:, C_BLRAW]))
        snap.update(pair("z2_lo", s2, a[:, C_L], raw_l))
        snap.update(pair("eq_lo", e, a[:, C_L], raw_l))
        snap.update(pair("gap_up", k, a[:, C_L], raw_l))
        snap.update(pair("gap_lo", k - 2, a[:, C_H], raw_h))
        snap.update({"gap_size": float(raw_l[k] - raw_h[k - 2]), "gap_size_r": r(l[k] - h[k - 2])})
        i_tp = s2 + int(np.argmax(raw_h[s2:]))
        snap.update(pair("tp_extreme", i_tp, a[:, C_H], raw_h))
        snap.update({"struct_hi": float(raw_h[sh[-1]]), "struct_hi_r": float(h[sh[-1]]),
                     "struct_hi_prev": float(raw_h[sh[-2]]), "struct_hi_prev_r": float(h[sh[-2]]),
                     "struct_lo": float(raw_l[sl[-1]]), "struct_lo_r": float(l[sl[-1]]),
                     "struct_lo_prev": float(raw_l[sl[-2]]), "struct_lo_prev_r": float(l[sl[-2]])})
        return PlaceOrder("limit", "long", price, stop, target=target,            # [E2] [E3] [E5] [P1]
                          expire_bars=p["order_expiry"], indicators=snap)         # [E4]
