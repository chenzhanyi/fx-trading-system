"""4H 大數關口未清掃流動性、反向 FVG 擊穿與慢速回調回踩 OB/FVG 的 3:1 波段策略。
按 strategies/yt_bqp37ad1jle_2ef9_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {"swing_n": 3, "struct_look": 120, "trend_bars": 600, "fig_step": 100, "fig_dist": 20,
            "fig_look": 180, "body_ratio": 0.6, "sl_buffer": 2, "tp_r": 3.0}
RANGES = {"swing_n": (2, 5), "struct_look": (60, 240), "trend_bars": (250, 1000), "fig_step": (50, 100),
          "fig_dist": (10, 30), "fig_look": (60, 360), "body_ratio": (0.4, 0.8), "sl_buffer": (0, 5)}
FIXED = ("tp_r",)                      # 「固定」參數只接受預設值
POINT = 0.0001                         # [D1] 1 點 = 0.0001 價格
BAR_FIELDS = ("open", "high", "low", "close")


class Strategy:
    title = "4H 大數關口未清掃流動性與回踩 OB/FVG 波段"
    param_labels = {"swing_n": "分型左右根數", "struct_look": "結構搜索窗口根數", "trend_bars": "大方向比較根數",
                    "fig_step": "大關口間距（點）", "fig_dist": "前高（低）到關口最大距離（點）",
                    "fig_look": "尋找未清掃前高（低）的回看根數", "body_ratio": "回調/推進平均實體比上限",
                    "sl_buffer": "止損緩衝（點）", "tp_r": "止盈倍數（固定）"}
    indicator_labels = {
        "close": "信號收盤（中間價，原值）", "close_r": "信號收盤（取整）",
        "close_prev": "前一根收盤（原值）", "close_prev_r": "前一根收盤（取整）",
        "high": "信號 K 線最高（原值）", "high_r": "信號 K 線最高（取整）",
        "high_prev": "前一根最高（原值）", "high_prev_r": "前一根最高（取整）",
        "low": "信號 K 線最低（原值）", "low_r": "信號 K 線最低（取整）",
        "low_prev": "前一根最低（原值）", "low_prev_r": "前一根最低（取整）",
        "trend_ref": "往回 trend_bars 根的收盤（原值）", "trend_ref_r": "往回 trend_bars 根的收盤（取整）",
        "zone_upper_r": "進場區上沿（取整）", "zone_lower_r": "進場區下沿（取整）",
        "zone_is_fvg": "進場區是否 FVG（1 是 0 為 OB）", "base_r": "止損基準價（取整）",
        "fig_hi_r": "F2/F6 前高（低）（取整）", "fig_g_r": "F2/F6 關口（取整）",
        "fig_gap_r": "F2/F6 前高（低）到關口距離（取整）", "fig_dist_r": "fig_dist 換算價格（取整）",
        "sweep_b_r": "F3/F7 的 B 值（取整）",
        "pull_body_r": "回調段平均實體（取整）", "imp_body_r": "推進段平均實體（取整）",
        "body_limit_r": "body_ratio × 推進段平均實體（取整）",
        "ref": "進場參考價（賣價/買價收盤）", "stop": "止損價", "target": "止盈價",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_bqp37ad1jle_2ef9_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:
            if p[name] != DEFAULTS[name] or isinstance(p[name], bool):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}，收到 {p[name]!r}")
            p[name] = float(DEFAULTS[name])
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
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
        # 所需數據回看根數
        self.need = max(p["trend_bars"] + 1, p["fig_look"] + 2 * p["swing_n"] + 1,
                        p["struct_look"] + 2 * p["swing_n"] + 1)
        # 增量狀態：已看到的 H4 K 線的取整中間價 O/H/L/C，最多保留 need 根
        self.last_close_time = None
        self.hist = np.zeros((len(BAR_FIELDS), 0))

    # ------------------------------------------------------------------ 數據
    def collect_new(self, ctx, b):
        """只處理上次判定之後新收盤的 K 線，取整後追加到 self.hist。"""
        ct = b["close_time"]
        n_new = len(b) if self.last_close_time is None else int((ct > self.last_close_time).sum())
        if n_new <= 0:
            return
        tail = b.iloc[-n_new:]
        cols = []
        for f in BAR_FIELDS:
            mid = ((tail[f"bid_{f}"] + tail[f"ask_{f}"]) / 2).to_numpy()
            cols.append([ctx.round_price(float(x)) for x in mid])      # [D1] 先取整
        self.hist = np.concatenate([self.hist, np.array(cols)], axis=1)[:, -self.need:]
        self.last_close_time = ct.iloc[-1]

    def fractals(self, series, n, sign):
        """[D2] 已確認分型標記：sign=1 分型高點（嚴格大於兩側各 swing_n 根），sign=-1 分型低點。"""
        sn = self.params["swing_n"]
        flags = np.zeros(n, dtype=bool)
        ks = np.arange(sn, n - sn)                                        # [D2] 兩側各 swing_n 根；k ≤ c - swing_n 才算已確認
        ok = np.ones(len(ks), dtype=bool)
        for j in range(1, sn + 1):
            ok &= (sign * series[ks]) > (sign * series[ks - j])          # [D2] 嚴格比較
            ok &= (sign * series[ks]) > (sign * series[ks + j])
        flags[ks] = ok
        return flags

    def fig_level(self, ctx, price, up):
        """[D3] up=True：上方關口 U(price)（嚴格大於）；False：下方關口 Dn(price)（嚴格小於）。"""
        step = self.params["fig_step"] * POINT
        q = ctx.round_price(price / step)
        m = math.floor(q) + 1 if up else math.ceil(q) - 1
        return ctx.round_price(m * step)

    # ------------------------------------------------------------------ 判定
    def on_bar(self, ctx):
        p = self.params
        b = ctx.bars(ctx.timeframe, self.need)
        if len(b) < self.need:
            return None
        self.collect_new(ctx, b)
        if self.hist.shape[1] < self.need:
            return None
        # 引擎同一時刻只允許一筆持倉或一張掛單（平台約束，不是交易規則）
        if ctx.position is not None or ctx.order is not None:
            return None
        O, H, L, C = self.hist
        n = self.need
        c = n - 1
        sn = p["swing_n"]
        ws = c - p["struct_look"] + 1

        # ---------------- 做多（E1 + F1..F4）
        fh = self.fractals(H, n, 1)
        hs = np.flatnonzero(fh[ws:c - sn + 1]) + ws
        if len(hs) >= 2:                                                  # [D4]
            iH, iHp = int(hs[-1]), int(hs[-2])
            iL = iHp + 1 + int(np.argmin(L[iHp + 1:iH]))
            res = self.check_long(ctx, b, H, L, O, C, c, iH, iHp, iL, fh)
            if res is not None:
                return res

        # ---------------- 做空（E2 + F5..F8）
        fl = self.fractals(L, n, -1)
        ls = np.flatnonzero(fl[ws:c - sn + 1]) + ws
        if len(ls) >= 2:                                                  # [D5]
            iS, iSp = int(ls[-1]), int(ls[-2])
            iT = iSp + 1 + int(np.argmax(H[iSp + 1:iS]))
            res = self.check_short(ctx, b, H, L, O, C, c, iS, iSp, iT, fl)
            if res is not None:
                return res
        return None

    def snapshot(self, ctx, b, c_idx_trend, extra):
        """核對用快照：當前一根與前一根的原值與取整值。"""
        r = ctx.round_price
        raw = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("high", "low", "close")}
        snap = {}
        for f in ("high", "low", "close"):
            snap[f] = float(raw[f][-1])
            snap[f + "_r"] = r(raw[f][-1])
            snap[f + "_prev"] = float(raw[f][-2])
            snap[f + "_prev_r"] = r(raw[f][-2])
        snap["trend_ref"] = float(raw["close"][c_idx_trend])
        snap["trend_ref_r"] = r(raw["close"][c_idx_trend])
        snap.update(extra)
        return snap

    def check_long(self, ctx, b, H, L, O, C, c, iH, iHp, iL, fh):
        p = self.params
        r = ctx.round_price
        sn = p["swing_n"]
        pt = POINT

        # [D6] FVG 區：推進段 iL..iH 內 t 最小的一組 L[t] > H[t-2]
        zones = []
        ts = np.arange(iL + 2, iH + 1)
        hit = np.flatnonzero(L[ts] > H[ts - 2]) if len(ts) else np.array([], dtype=int)
        if len(hit):
            t = int(ts[hit[0]])
            zones.append((True, L[t], H[t - 2], L[t - 2]))               # 上沿、下沿、止損基準價
        # [D6] OB 區：iHp+1..iL 之間 C < O 的最後一根
        obs = np.flatnonzero(C[iHp + 1:iL + 1] < O[iHp + 1:iL + 1])
        if len(obs):
            k = iHp + 1 + int(obs[-1])
            zones.append((False, H[k], L[k], L[k]))

        # [E1] 先 FVG 區後 OB 區，取第一個滿足 (a)(b)(c) 的
        zone = None
        for is_fvg, upper, lower, base in zones:
            a_ok = L[c] <= upper                                          # [E1](a)
            b_ok = bool(np.all(L[iH + 1:c] > upper))                      # [E1](b)
            c_ok = C[c] >= lower                                          # [E1](c)
            if a_ok and b_ok and c_ok:
                zone = (is_fvg, upper, lower, base)
                break
        if zone is None:
            return None
        is_fvg, upper, lower, base = zone

        # [F3] 下跌段 iHp..iL 內的看跌 FVG 被擊穿並掃掉舊高點
        td = np.arange(iHp + 2, iL + 1)
        bear = np.flatnonzero(H[td] < L[td - 2]) if len(td) else np.array([], dtype=int)
        if len(bear) == 0:
            return None
        sweep_b = float(np.max(L[td[bear] - 2]))
        if not bool(np.any(C[iL + 1:iH + 1] > sweep_b)):
            return None
        if not H[iH] > H[iHp]:
            return None

        # [F4] 回調段平均實體不大於 body_ratio × 推進段平均實體，且推進段平均實體大於 0
        imp_body = float(np.mean(np.abs(C[iL:iH + 1] - O[iL:iH + 1])))
        pull_body = float(np.mean(np.abs(C[iH + 1:c + 1] - O[iH + 1:c + 1])))
        imp_r, pull_r, lim_r = r(imp_body), r(pull_body), r(p["body_ratio"] * imp_body)
        if not (imp_r > 0 and pull_r <= lim_r):
            return None

        # [F1] 大方向向上
        if not C[c] > C[c - p["trend_bars"]]:
            return None

        # [F2] 上方關口流動性未被清掃
        dist_r = r(p["fig_dist"] * pt)
        fig = None
        fks = np.flatnonzero(fh[c - p["fig_look"]:c - sn + 1]) + (c - p["fig_look"])
        for k in fks:
            k = int(k)
            g = self.fig_level(ctx, H[k], True)                           # [D3]
            gap = r(g - H[k])
            if gap <= dist_r and bool(np.all(H[k:c + 1] < g)):
                fig = (H[k], g, gap)
                break
        if fig is None:
            return None

        # [S1][S3][S2] 止損；[X2][X1] 止盈
        stop = float(base) - p["sl_buffer"] * pt
        ref = float(b["ask_close"].iloc[-1])
        target = ref + p["tp_r"] * abs(ref - stop)
        snap = self.snapshot(ctx, b, len(b) - 1 - p["trend_bars"], {})
        snap.update({"zone_upper_r": r(upper), "zone_lower_r": r(lower), "zone_is_fvg": 1 if is_fvg else 0,
                     "base_r": r(base), "fig_hi_r": r(fig[0]), "fig_g_r": r(fig[1]), "fig_gap_r": fig[2],
                     "fig_dist_r": dist_r, "sweep_b_r": r(sweep_b), "pull_body_r": pull_r,
                     "imp_body_r": imp_r, "body_limit_r": lim_r, "ref": ref, "stop": stop, "target": target})
        # [S4][X3] 開倉後不移動止損、不取消止損，沒有其他出場指令；[P1] 開倉指令不帶倉位比例，倉位由回測設定決定
        return Open("long", stop=stop, target=target, indicators=snap)

    def check_short(self, ctx, b, H, L, O, C, c, iS, iSp, iT, fl):
        p = self.params
        r = ctx.round_price
        sn = p["swing_n"]
        pt = POINT

        # [D7] FVG 區：推進段 iT..iS 內 t 最小的一組 H[t] < L[t-2]
        zones = []
        ts = np.arange(iT + 2, iS + 1)
        hit = np.flatnonzero(H[ts] < L[ts - 2]) if len(ts) else np.array([], dtype=int)
        if len(hit):
            t = int(ts[hit[0]])
            zones.append((True, L[t - 2], H[t], H[t - 2]))               # 上沿、下沿、止損基準價
        # [D7] OB 區：iSp+1..iT 之間 C > O 的最後一根
        obs = np.flatnonzero(C[iSp + 1:iT + 1] > O[iSp + 1:iT + 1])
        if len(obs):
            k = iSp + 1 + int(obs[-1])
            zones.append((False, H[k], L[k], H[k]))

        # [E2] 先 FVG 區後 OB 區，取第一個滿足 (a)(b)(c) 的
        zone = None
        for is_fvg, upper, lower, base in zones:
            a_ok = H[c] >= lower                                          # [E2](a)
            b_ok = bool(np.all(H[iS + 1:c] < lower))                      # [E2](b)
            c_ok = C[c] <= upper                                          # [E2](c)
            if a_ok and b_ok and c_ok:
                zone = (is_fvg, upper, lower, base)
                break
        if zone is None:
            return None
        is_fvg, upper, lower, base = zone

        # [F7] 上漲段 iSp..iT 內的看漲 FVG 被擊穿並掃掉舊低點
        tu = np.arange(iSp + 2, iT + 1)
        bull = np.flatnonzero(L[tu] > H[tu - 2]) if len(tu) else np.array([], dtype=int)
        if len(bull) == 0:
            return None
        sweep_b = float(np.min(H[tu[bull] - 2]))
        if not bool(np.any(C[iT + 1:iS + 1] < sweep_b)):
            return None
        if not L[iS] < L[iSp]:
            return None

        # [F8] 回調段平均實體不大於 body_ratio × 推進段平均實體，且推進段平均實體大於 0
        imp_body = float(np.mean(np.abs(C[iT:iS + 1] - O[iT:iS + 1])))
        pull_body = float(np.mean(np.abs(C[iS + 1:c + 1] - O[iS + 1:c + 1])))
        imp_r, pull_r, lim_r = r(imp_body), r(pull_body), r(p["body_ratio"] * imp_body)
        if not (imp_r > 0 and pull_r <= lim_r):
            return None

        # [F5] 大方向向下
        if not C[c] < C[c - p["trend_bars"]]:
            return None

        # [F6] 下方關口流動性未被清掃
        dist_r = r(p["fig_dist"] * pt)
        fig = None
        fks = np.flatnonzero(fl[c - p["fig_look"]:c - sn + 1]) + (c - p["fig_look"])
        for k in fks:
            k = int(k)
            g = self.fig_level(ctx, L[k], False)                          # [D3]
            gap = r(L[k] - g)
            if gap <= dist_r and bool(np.all(L[k:c + 1] > g)):
                fig = (L[k], g, gap)
                break
        if fig is None:
            return None

        # [S1][S3][S2] 止損；[X2][X1] 止盈
        stop = float(base) + p["sl_buffer"] * pt
        ref = float(b["bid_close"].iloc[-1])
        target = ref - p["tp_r"] * abs(ref - stop)
        snap = self.snapshot(ctx, b, len(b) - 1 - p["trend_bars"], {})
        snap.update({"zone_upper_r": r(upper), "zone_lower_r": r(lower), "zone_is_fvg": 1 if is_fvg else 0,
                     "base_r": r(base), "fig_hi_r": r(fig[0]), "fig_g_r": r(fig[1]), "fig_gap_r": fig[2],
                     "fig_dist_r": dist_r, "sweep_b_r": r(sweep_b), "pull_body_r": pull_r,
                     "imp_body_r": imp_r, "body_limit_r": lim_r, "ref": ref, "stop": stop, "target": target})
        # [S4][X3] 開倉後不移動止損、不取消止損，沒有其他出場指令；[P1] 開倉指令不帶倉位比例，倉位由回測設定決定
        return Open("short", stop=stop, target=target, indicators=snap)
