"""50 EMA 順勢、連續反色 K 線回調、折價區與左側需求區、首根順色 K 線確認的波段策略。

按 strategies/yt_jl7hdukrxfi_f419_i01/規則單.md 實現，規則編號見註釋。
所有價格用中間價（買賣價平均）；比較前用 ctx.round_price 取整。
"""
from __future__ import annotations

import math

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Open

DEFAULTS = {"ema_period": 50, "pb_min": 3, "fib_level": 0.5, "dz_min": 4, "atr_period": 14,
            "pb_atr_mult": 1.0, "swing_n": 3, "leg_lookback": 150, "zone_lookback": 100,
            "touch_tol": 0.2, "sl_buffer_atr": 0.3, "tp_r": 3.0}
# 「固定」的參數：允許範圍只含預設值
RANGES = {"ema_period": (50, 50), "pb_min": (3, 3), "fib_level": (0.5, 0.5), "dz_min": (4, 6),
          "atr_period": (10, 20), "pb_atr_mult": (0.5, 1.5), "swing_n": (2, 5),
          "leg_lookback": (100, 300), "zone_lookback": (50, 200), "touch_tol": (0.1, 0.3),
          "sl_buffer_atr": (0.3, 0.5), "tp_r": (2.0, 3.0)}


class Strategy:
    title = "50 EMA 順勢回調（折價區＋左側區域＋順色確認）"
    param_labels = {"ema_period": "EMA 週期", "pb_min": "回調最少連續反色根數", "fib_level": "折價／溢價分界",
                    "dz_min": "需求／供應區最少連續同色根數", "atr_period": "ATR 週期",
                    "pb_atr_mult": "回調幅度下限（ATR 倍數）", "swing_n": "波段點左右比較根數",
                    "leg_lookback": "費波那契波段回看根數", "zone_lookback": "左側區域回看根數",
                    "touch_tol": "觸及容差（ATR 倍數）", "sl_buffer_atr": "止損緩衝（ATR 倍數）",
                    "tp_r": "止盈倍數（風險的倍數）"}
    indicator_labels = {
        "close": "信號收盤（中間價，原值）", "close_r": "信號收盤（取整後）",
        "open": "信號開盤（原值）", "open_r": "信號開盤（取整後）",
        "close_prev": "前一根收盤（原值）", "close_prev_r": "前一根收盤（取整後）",
        "ema": "EMA（原值）", "ema_r": "EMA（取整後）",
        "ema_prev": "前一根 EMA（原值）", "ema_prev_r": "前一根 EMA（取整後）",
        "atr": "ATR", "seg_n": "回調連續段根數", "seg_start_open": "段首開盤（原值）",
        "seg_start_open_r": "段首開盤（取整後）", "seg_end_close": "段末收盤（原值）",
        "seg_end_close_r": "段末收盤（取整後）", "pb_move": "回調幅度（原值）",
        "pb_move_r": "回調幅度（取整後）", "pb_thr": "回調幅度門檻（原值）", "pb_thr_r": "回調幅度門檻（取整後）",
        "seg_ext": "連續段極值（原值）", "seg_ext_r": "連續段極值（取整後）",
        "swing_h": "波段高點 H（原值）", "swing_h_r": "波段高點 H（取整後）",
        "swing_l": "波段低點 L（原值）", "swing_l_r": "波段低點 L（取整後）",
        "fib_px": "折價／溢價位（原值）", "fib_px_r": "折價／溢價位（取整後）",
        "zone_l": "選定區域下沿 zl（原值）", "zone_l_r": "選定區域下沿（取整後）",
        "zone_u": "選定區域上沿 zu（原值）", "zone_u_r": "選定區域上沿（取整後）",
        "band_lo": "觸及帶下沿（原值）", "band_lo_r": "觸及帶下沿（取整後）",
        "band_hi": "觸及帶上沿（原值）", "band_hi_r": "觸及帶上沿（取整後）",
        "stop": "止損價（原值）", "stop_r": "止損價（取整後）", "target": "止盈價"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_jl7hdukrxfi_f419_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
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
        # [D1] [D2] 所需根數與 EMA／Wilder ATR 的遞推權重（只由參數算出）
        self.need = p["leg_lookback"] + p["zone_lookback"] + p["ema_period"] * 4
        self.ema_coef = self.build_coef(2.0 / (p["ema_period"] + 1))
        self.atr_coef = self.build_coef(1.0 / p["atr_period"])
        self.ema_alpha = 2.0 / (p["ema_period"] + 1)
        # 增量狀態：窗口內每根 K 線取整後的中間價（隨新收盤的 K 線滾動）
        self.last_close_time = None
        self.ro = np.empty(0)
        self.rh = np.empty(0)
        self.rl = np.empty(0)
        self.rc = np.empty(0)

    def build_coef(self, alpha):
        """遞推 x_t = alpha*v_t + (1-alpha)*x_{t-1}、首值取最舊一根，最後一值對各根的線性權重。"""
        pw = (1.0 - alpha) ** np.arange(self.need - 1, -1, -1)
        coef = alpha * pw
        coef[0] = pw[0]
        return coef

    def refresh_rounded(self, ctx, ct, mo, mh, ml, mc):
        """[D7] 價格比較前一律取整；只對上次判定之後新收盤的 K 線取整，其餘沿用。"""
        need = self.need
        k = 0
        if self.last_close_time is None:
            k = need
        else:
            while k < need and ct[need - 1 - k] > self.last_close_time:
                k += 1
        if k == 0:
            return
        r = ctx.round_price
        # [D7] 逐根用 ctx.round_price 取整（恰好一半時進位）
        n_o, n_h, n_l, n_c = (np.array([r(x) for x in a[need - k:]]) for a in (mo, mh, ml, mc))
        if k >= need:
            self.ro, self.rh, self.rl, self.rc = n_o, n_h, n_l, n_c
        else:
            self.ro = np.concatenate((self.ro[k:], n_o))
            self.rh = np.concatenate((self.rh[k:], n_h))
            self.rl = np.concatenate((self.rl[k:], n_l))
            self.rc = np.concatenate((self.rc[k:], n_c))
        self.last_close_time = ct[-1]

    def swing_mask(self, arr, is_high):
        """[D4] 左右各 swing_n 根都嚴格更高（更低）的已確認波段點；arr 為取整後的價格。"""
        m = self.params["swing_n"]
        w = sliding_window_view(arr, 2 * m + 1)
        c = w[:, m]
        left, right = w[:, :m], w[:, m + 1:]
        if is_high:
            ok = (c > left.max(axis=1)) & (c > right.max(axis=1))
        else:
            ok = (c < left.min(axis=1)) & (c < right.min(axis=1))
        mask = np.zeros(len(arr), dtype=bool)
        mask[m:m + len(ok)] = ok
        return mask

    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price
        if ctx.position is not None or ctx.order is not None:       # [F4] 已有持倉或掛單不開新倉
            return None                                             # [S3] [X2] 開倉後不移動止損、不另設出場
        need = self.need
        b = ctx.bars(ctx.timeframe, need)                           # [F3] 根數不足不入場
        if len(b) < need:
            return None
        mo, mh, ml, mc = (((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("open", "high", "low", "close"))
        self.refresh_rounded(ctx, b["close_time"].to_numpy(), mo, mh, ml, mc)
        ro, rh, rl, rc = self.ro, self.rh, self.rl, self.rc
        cur = need - 1

        # [E6] 確認 K 線：當前這根陽線做多、陰線做空（顏色用取整後的中間價；相等不算）
        if rc[cur] > ro[cur]:
            d = 1
        elif rc[cur] < ro[cur]:
            d = -1
        else:
            return None
        col = np.sign(rc - ro)

        # [D3] [E2] 回調連續段：以前一根為終點向前的最長反色段
        n = 0
        i = cur - 1
        while i >= 0 and col[i] == -d:
            n += 1
            i -= 1
        if n < p["pb_min"]:                                         # [F1] 連續反色不足不交易
            return None
        s = cur - n                                                 # [D3] 段首序號
        seg_ext = float((ml[s:cur].min() if d == 1 else mh[s:cur].max()))
        seg_ext_r = float(rl[s:cur].min() if d == 1 else rh[s:cur].max())

        # [D1] EMA（窗口內首值取最舊一根收盤，依時間順序遞推）
        ema = float(self.ema_coef @ mc)
        ema_prev = (ema - self.ema_alpha * mc[cur]) / (1.0 - self.ema_alpha)
        # [D2] ATR（Wilder；首根真實波幅取最高價減最低價）
        pc = mc[:-1]
        tr = np.empty(need)
        tr[0] = mh[0] - ml[0]
        tr[1:] = np.maximum(mh[1:] - ml[1:], np.maximum(np.abs(mh[1:] - pc), np.abs(ml[1:] - pc)))
        atr = float(self.atr_coef @ tr)
        if not math.isfinite(atr) or atr <= 0:                      # [F3]
            return None

        # [E3] 回調幅度：段首開盤與段末收盤之差不低於 pb_atr_mult 乘 ATR
        pb_move = d * (mo[s] - mc[cur - 1])
        pb_move_r = r(d * (ro[s] - rc[cur - 1]))
        pb_thr = p["pb_atr_mult"] * atr
        pb_thr_r = r(pb_thr)
        if not pb_move_r >= pb_thr_r:
            return None

        # [E1] 趨勢方向：收盤高於（低於）EMA
        ema_r = r(ema)
        if d == 1:
            if not rc[cur] > ema_r:
                return None
        elif not rc[cur] < ema_r:
            return None

        # [D4] 已確認波段點
        sh = self.swing_mask(rh, True)
        sl = self.swing_mask(rl, False)

        # [D5] [F2] 費波那契波段：只看當前這根之前 leg_lookback 根以內；新高（低）使舊波段作廢，錨點由此上移
        lo_leg = cur - p["leg_lookback"]
        if d == 1:
            hs = np.flatnonzero(sh[lo_leg:s + 1])
            if len(hs) == 0:
                return None
            hi_i = int(hs[-1]) + lo_leg
            ls = np.flatnonzero(sl[lo_leg:hi_i])
            if len(ls) == 0:
                return None
            lo_i = int(ls[-1]) + lo_leg
            start = hi_i
        else:
            ls = np.flatnonzero(sl[lo_leg:s + 1])
            if len(ls) == 0:
                return None
            lo_i = int(ls[-1]) + lo_leg
            hs = np.flatnonzero(sh[lo_leg:lo_i])
            if len(hs) == 0:
                return None
            hi_i = int(hs[-1]) + lo_leg
            start = lo_i
        sw_h, sw_l = float(mh[hi_i]), float(ml[lo_i])
        sw_h_r, sw_l_r = float(rh[hi_i]), float(rl[lo_i])
        if not (sw_h_r > sw_l_r and rh[start:cur + 1].max() <= sw_h_r and rl[start:cur + 1].min() >= sw_l_r):
            return None

        # [E4] 折價（溢價）區：連續段極值越過分界位、且未越出波段另一端；[F1] 不成立不交易
        if d == 1:
            fib_px = sw_h - p["fib_level"] * (sw_h - sw_l)
        else:
            fib_px = sw_l + p["fib_level"] * (sw_h - sw_l)
        fib_px_r = r(fib_px)
        if d == 1:
            if not (seg_ext_r <= fib_px_r and seg_ext_r >= sw_l_r):
                return None
        elif not (seg_ext_r >= fib_px_r and seg_ext_r <= sw_h_r):
            return None

        # [D6] 左側區域：序號早於 s 且不早於 s 往前數 zone_lookback 根
        z_lo = max(0, s - p["zone_lookback"])
        z_hi = s - 1
        zones = []                                                  # (形成序號, zl, zu, zl_r, zu_r)
        i = z_lo
        while i <= z_hi:                                            # 需求區（做多）／供應區（做空）
            if col[i] == d:
                j = i
                while j + 1 <= z_hi and col[j + 1] == d:
                    j += 1
                if j - i + 1 >= p["dz_min"]:
                    zones.append((j, float(ml[i]), float(mh[i]), float(rl[i]), float(rh[i])))
                i = j + 1
            else:
                i += 1
        same = sl if d == 1 else sh                                 # 做多：波段低點；做空：波段高點
        other = sh if d == 1 else sl
        same_px, same_r = (ml, rl) if d == 1 else (mh, rh)
        other_px, other_r = (mh, rh) if d == 1 else (ml, rl)
        for j in np.flatnonzero(same[z_lo:z_hi + 1]) + z_lo:
            j = int(j)                                              # 支撐（做多）／阻力（做空）位
            zones.append((j, float(same_px[j]), float(same_px[j]), float(same_r[j]), float(same_r[j])))
        for j in np.flatnonzero(other[z_lo:z_hi + 1]) + z_lo:
            j = int(j)                                              # 阻力轉支撐（做多）／支撐轉阻力（做空）
            seg_c = rc[j + 1:s]
            broken = (seg_c > other_r[j]).any() if d == 1 else (seg_c < other_r[j]).any()
            if broken:
                zones.append((j, float(other_px[j]), float(other_px[j]), float(other_r[j]), float(other_r[j])))

        # [D6] [E5] 觸及：連續段極值落在 [zl - touch_tol*ATR, zu + touch_tol*ATR]（取整後，邊界相等算觸及）
        best = None
        best_key = None
        for (f, zl, zu, zl_r, zu_r) in zones:
            lo_b = r(zl - p["touch_tol"] * atr)
            hi_b = r(zu + p["touch_tol"] * atr)
            if lo_b <= seg_ext_r <= hi_b:
                key = (-f, zl_r, zl) if d == 1 else (-f, -zu_r, -zu)    # [D6] 選區：最晚形成；同序號做多取 zl 最小、做空取 zu 最大
                if best_key is None or key < best_key:
                    best_key = key
                    best = (f, zl, zu, zl_r, zu_r, lo_b, hi_b)
        if best is None:                                            # [F3] [E5] 沒有被觸及的區域不入場
            return None
        _, zl, zu, zl_r, zu_r, lo_b, hi_b = best
        band_lo = zl - p["touch_tol"] * atr
        band_hi = zu + p["touch_tol"] * atr

        # [S1] [S2] 止損：做多在選定區域 zl 下方、做空在 zu 上方，各留 sl_buffer_atr 乘 ATR（不取整）
        if d == 1:
            stop = zl - p["sl_buffer_atr"] * atr
            if r(stop) >= rc[cur]:                                  # [S2] 止損不在收盤價下方則不入場
                return None
        else:
            stop = zu + p["sl_buffer_atr"] * atr
            if r(stop) <= rc[cur]:                                  # [S2] 止損不在收盤價上方則不入場
                return None
        # [X1] 固定止盈：收盤價加 tp_r 乘（收盤價減止損價），空頭自然落在收盤價下方
        close = float(mc[cur])
        target = close + p["tp_r"] * (close - stop)

        snap = {"close": close, "close_r": float(rc[cur]), "open": float(mo[cur]), "open_r": float(ro[cur]),
                "close_prev": float(mc[cur - 1]), "close_prev_r": float(rc[cur - 1]),
                "ema": ema, "ema_r": ema_r, "ema_prev": float(ema_prev), "ema_prev_r": r(ema_prev),
                "atr": atr, "seg_n": n,
                "seg_start_open": float(mo[s]), "seg_start_open_r": float(ro[s]),
                "seg_end_close": float(mc[cur - 1]), "seg_end_close_r": float(rc[cur - 1]),
                "pb_move": float(pb_move), "pb_move_r": pb_move_r, "pb_thr": pb_thr, "pb_thr_r": pb_thr_r,
                "seg_ext": seg_ext, "seg_ext_r": seg_ext_r,
                "swing_h": sw_h, "swing_h_r": sw_h_r, "swing_l": sw_l, "swing_l_r": sw_l_r,
                "fib_px": float(fib_px), "fib_px_r": fib_px_r,
                "zone_l": zl, "zone_l_r": zl_r, "zone_u": zu, "zone_u_r": zu_r,
                "band_lo": float(band_lo), "band_lo_r": lo_b, "band_hi": float(band_hi), "band_hi_r": hi_b,
                "stop": float(stop), "stop_r": r(stop), "target": float(target)}
        # [P1] 開倉不帶倉位比例，用平台基礎倉位
        return Open("long" if d == 1 else "short", stop=stop, target=target, indicators=snap)
