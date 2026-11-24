"""4小時多次測試結構區＋1小時終止區雙底/雙頂＋反轉K線收盤策略：
按 strategies/yt_a4djmwtefve_2348_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr

DEFAULTS = {"atr_period": 14, "atr_mult": 1.0, "rr": 1.4, "otz_lookback": 120, "fractal_n": 2,
            "otz_min_tests": 2, "otz_width_atr": 0.5, "h1_swing_n": 2, "db_lookback": 48,
            "hammer_shadow_ratio": 2.0, "hammer_opposite_ratio": 1.0, "use_engulfing": True}
RANGES = {"atr_period": (14, 14), "atr_mult": (1.0, 1.0), "rr": (1.4, 1.4),
          "otz_lookback": (90, 240), "fractal_n": (1, 3), "otz_min_tests": (2, 3),
          "otz_width_atr": (0.3, 1.0), "h1_swing_n": (1, 3), "db_lookback": (24, 96),
          "hammer_shadow_ratio": (2.0, 3.0), "hammer_opposite_ratio": (0.25, 1.0)}

H4 = "H4"


class Strategy:
    title = "4小時多次測試結構區＋1小時終止區雙底/雙頂＋反轉K線收盤"
    param_labels = {"atr_period": "ATR 根數", "atr_mult": "止損距離（H1 ATR 倍數）", "rr": "止盈距離（止損距離的倍數）",
                    "otz_lookback": "H4 OTZ 回看根數", "fractal_n": "H4 擺動點左右根數",
                    "otz_min_tests": "OTZ 最少測試次數", "otz_width_atr": "OTZ 寬度（H4 ATR 倍數）",
                    "h1_swing_n": "H1 擺動點左右根數", "db_lookback": "第一底/頂最遠根數",
                    "hammer_shadow_ratio": "長影線至少為實體的倍數",
                    "hammer_opposite_ratio": "另一側影線最多為實體的倍數", "use_engulfing": "是否含吞沒形態"}
    indicator_labels = {"atr_h1": "H1 ATR", "atr_h4": "H4 ATR", "sig_low": "信號K線最低價", "sig_high": "信號K線最高價",
                        "ref_price": "開倉參考價", "extreme": "雙底/雙頂極值", "first_low": "第一底最低價",
                        "first_high": "第一頂最高價"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_a4djmwtefve_2348_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            v = p[name]
            if isinstance(default, bool):
                if not isinstance(v, bool):
                    raise ValueError(f"{name} 只接受布林值，收到 {v!r}")
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是有限數字，收到 {v!r}")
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
        # 增量狀態：H4 結構區只在新的 H4 K 線收盤後重算一次
        self.h4_key = None
        self.long_zones = []       # [(下沿取整, 上沿取整)]
        self.short_zones = []
        self.h4_atr = float("nan")

    # ------------------------------------------------------------------
    def swing_mask(self, low_r, high_r, n):
        """擺動點（嚴格高於／低於左右各 n 根）；回傳 (索引數組, 低點布林, 高點布林)。"""
        size = len(low_r)
        idx = np.arange(n, size - n)
        is_low = np.ones(len(idx), dtype=bool)
        is_high = np.ones(len(idx), dtype=bool)
        for j in range(1, n + 1):
            is_low &= (low_r[idx] < low_r[idx - j]) & (low_r[idx] < low_r[idx + j])
            is_high &= (high_r[idx] > high_r[idx - j]) & (high_r[idx] > high_r[idx + j])
        return idx, is_low, is_high

    def origin_ok(self, close_r, lo, hi, want_above):
        """[D4] 來向條件：最近一根往前，第一根收盤在區域之外的 H4 K 線。"""
        outside = np.flatnonzero((close_r < lo) | (close_r > hi))
        if len(outside) == 0:
            return False
        c = close_r[outside[-1]]
        return bool(c > hi) if want_above else bool(c < lo)

    def build_zones(self, ctx, b4):
        """[D3] [D4] 由已收盤 H4 K 線算出可用的做多／做空 OTZ。"""
        p = self.params
        r = ctx.round_price
        hi_raw = ((b4["bid_high"] + b4["ask_high"]) / 2).to_numpy()
        lo_raw = ((b4["bid_low"] + b4["ask_low"]) / 2).to_numpy()
        cl_raw = ((b4["bid_close"] + b4["ask_close"]) / 2).to_numpy()
        self.h4_atr = atr(hi_raw, lo_raw, cl_raw, p["atr_period"])                    # [D2] H4 ATR
        self.long_zones = []
        self.short_zones = []
        if not math.isfinite(self.h4_atr) or self.h4_atr <= 0:
            return
        w = p["otz_width_atr"] * self.h4_atr                                          # [D4]
        hi_r = np.array([r(x) for x in hi_raw])
        lo_r = np.array([r(x) for x in lo_raw])
        cl_r = np.array([r(x) for x in cl_raw])
        n = p["fractal_n"]
        idx, is_low, is_high = self.swing_mask(lo_r, hi_r, n)                         # [D3]
        sl_i, sh_i = idx[is_low], idx[is_high]
        sl_p, sh_p = lo_r[sl_i], hi_r[sh_i]
        need = p["otz_min_tests"]
        long_zones, short_zones = [], []
        for a in sl_p:                                                                # [D4] 直接支撐 / 轉換阻力
            zlo, zhi = float(a), r(a + w)
            members = (sl_p >= zlo) & (sl_p <= zhi)
            if int(members.sum()) < need:
                continue
            if self.origin_ok(cl_r, zlo, zhi, True):                                  # 直接支撐區
                long_zones.append((zlo, zhi))
            latest = int(sl_i[members].max())
            if bool((cl_r[latest + 1:] < zlo).any()) and self.origin_ok(cl_r, zlo, zhi, False):
                short_zones.append((zlo, zhi))                                        # 轉換阻力區
        for b in sh_p:                                                                # [D4] 直接阻力 / 轉換支撐
            zlo, zhi = r(b - w), float(b)
            members = (sh_p >= zlo) & (sh_p <= zhi)
            if int(members.sum()) < need:
                continue
            if self.origin_ok(cl_r, zlo, zhi, False):                                 # 直接阻力區
                short_zones.append((zlo, zhi))
            latest = int(sh_i[members].max())
            if bool((cl_r[latest + 1:] > zhi).any()) and self.origin_ok(cl_r, zlo, zhi, True):
                long_zones.append((zlo, zhi))                                         # 轉換支撐區
        self.long_zones, self.short_zones = long_zones, short_zones

    def in_zones(self, value_r, zones):
        for zlo, zhi in zones:
            if zlo <= value_r <= zhi:
                return (zlo, zhi)
        return None

    # ------------------------------------------------------------------
    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price               # [D1] 中間價、比較前取整；只用已收盤 K 線，信號K線 = 最後一根
        n = p["h1_swing_n"]
        need = max(p["db_lookback"] + n + 1, p["atr_period"] + 1)
        b1 = ctx.bars(ctx.timeframe, need)
        if len(b1) < need:
            return None
        if ctx.position is not None:      # [P1] 持倉期間不開新倉；[S3] 止損不移動；[X3] 除止損止盈外沒有其他出場
            return None

        # ---- [D7] 反轉K線形態（信號K線與前一根，中間價取整）
        def mid(field):
            return ((b1[f"bid_{field}"] + b1[f"ask_{field}"]) / 2).to_numpy()
        o_raw, h_raw, l_raw, c_raw = mid("open"), mid("high"), mid("low"), mid("close")
        o_s, h_s, l_s, c_s = (r(x[-1]) for x in (o_raw, h_raw, l_raw, c_raw))
        o_p, c_p = r(o_raw[-2]), r(c_raw[-2])
        body = r(abs(c_s - o_s))
        lower = r(min(o_s, c_s) - l_s)
        upper = r(h_s - max(o_s, c_s))
        long_cap = r(p["hammer_shadow_ratio"] * body)
        short_cap = r(p["hammer_opposite_ratio"] * body)
        bull = lower > 0 and lower >= long_cap and upper <= short_cap                 # [D7] 錘子線
        bear = upper > 0 and upper >= long_cap and lower <= short_cap                 # [D7] 射擊之星
        if p["use_engulfing"]:
            bull = bull or (c_p < o_p and c_s > o_s and c_s > o_p and o_s <= c_p)     # [D7] 看漲吞沒
            bear = bear or (c_p > o_p and c_s < o_s and c_s < o_p and o_s >= c_p)     # [D7] 看跌吞沒
        if not (bull or bear):                                                        # [E4] [E8] 觸發條件
            return None

        # ---- [D4] H4 OTZ（有新的已收盤 H4 K 線時才重算）
        need4 = max(p["otz_lookback"], p["atr_period"] + 1)
        b4 = ctx.bars(H4, need4)
        if len(b4) < need4:
            return None
        key = b4["close_time"].iloc[-1]
        if key != self.h4_key:
            self.build_zones(ctx, b4)
            self.h4_key = key

        a1 = atr(h_raw, l_raw, c_raw, p["atr_period"])                                # [D2] H1 ATR
        if not math.isfinite(a1) or a1 <= 0:
            return None

        # ---- [D5] H1 擺動點與第一底／頂
        size = len(b1)
        hi_r = np.array([r(x) for x in h_raw])
        lo_r = np.array([r(x) for x in l_raw])
        cl_r = np.array([r(x) for x in c_raw])
        op_r = np.array([r(x) for x in o_raw])
        long_hit = self.find_first(lo_r, hi_r, size, n, True) if bull else None
        short_hit = self.find_first(lo_r, hi_r, size, n, False) if bear else None

        long_ok = False
        short_ok = False
        if long_hit is not None:
            i1, zone = long_hit                                                       # [E1] 第一底落在 H4 OTZ 內
            low1 = lo_r[i1]
            term_top = r(min(op_r[i1], cl_r[i1]))                                     # [D6] 終止區上沿
            touch = l_s <= term_top                                                   # [E2]
            intact = bool((cl_r[i1 + 1:] >= low1).all())                              # [E3]
            long_ok = touch and intact
        if short_hit is not None:
            j1, zone_s = short_hit                                                    # [E5] 第一頂落在 H4 OTZ 內
            high1 = hi_r[j1]
            term_bot = r(max(op_r[j1], cl_r[j1]))                                     # [D6] 終止區下沿
            touch_s = h_s >= term_bot                                                 # [E6]
            intact_s = bool((cl_r[j1 + 1:] <= high1).all())                           # [E7]
            short_ok = touch_s and intact_s
        if long_ok == short_ok:               # 都不成立，或同時成立 ⟹ 不開倉
            return None

        snap = {"atr_h1": float(a1), "atr_h4": float(self.h4_atr),
                "sig_open": float(o_raw[-1]), "sig_open_r": o_s, "sig_high": float(h_raw[-1]), "sig_high_r": h_s,
                "sig_low": float(l_raw[-1]), "sig_low_r": l_s, "sig_close": float(c_raw[-1]), "sig_close_r": c_s,
                "prev_open": float(o_raw[-2]), "prev_open_r": o_p, "prev_close": float(c_raw[-2]),
                "prev_close_r": c_p, "body_r": body, "lower_shadow_r": lower, "upper_shadow_r": upper}
        if long_ok:
            ext = float(l_raw[i1:].min())                                             # [S1] 雙底擺動低點
            stop = ext - p["atr_mult"] * a1                                           # [S1]
            ref = float(b1["ask_close"].to_numpy()[-1])                               # [X2] 參考價（賣價收盤）
            dist = abs(ref - stop)
            if not math.isfinite(dist) or dist <= 0:
                return None
            target = ref + p["rr"] * dist                                             # [X1] [X2]
            snap.update({"first_low": float(l_raw[i1]), "first_low_r": float(low1), "term_top_r": term_top,
                         "first_open_r": float(op_r[i1]), "first_close_r": float(cl_r[i1]),
                         "otz_lo_r": zone[0], "otz_hi_r": zone[1], "min_close_after_first_r": float(cl_r[i1 + 1:].min()),
                         "extreme": ext, "ref_price": ref})
            return Open("long", stop=stop, target=target, indicators=snap)            # [E4] [P1]
        ext = float(h_raw[j1:].max())                                                 # [S2] 雙頂擺動高點
        stop = ext + p["atr_mult"] * a1                                               # [S2]
        ref = float(b1["bid_close"].to_numpy()[-1])                                   # [X2] 參考價（買價收盤）
        dist = abs(ref - stop)
        if not math.isfinite(dist) or dist <= 0:
            return None
        target = ref - p["rr"] * dist                                                 # [X1] [X2]
        snap.update({"first_high": float(h_raw[j1]), "first_high_r": float(high1), "term_bottom_r": term_bot,
                     "first_open_r": float(op_r[j1]), "first_close_r": float(cl_r[j1]),
                     "otz_lo_r": zone_s[0], "otz_hi_r": zone_s[1], "max_close_after_first_r": float(cl_r[j1 + 1:].max()),
                     "extreme": ext, "ref_price": ref})
        return Open("short", stop=stop, target=target, indicators=snap)               # [E8] [P1]

    def find_first(self, lo_r, hi_r, size, n, is_long):
        """[D5] 最晚出現、極值落在可用 OTZ 內的 H1 擺動低點（做多）／高點（做空）；回傳 (索引, 區域) 或 None。"""
        p = self.params
        zones = self.long_zones if is_long else self.short_zones
        if not zones:
            return None
        series = lo_r if is_long else hi_r
        newest = size - 1 - (n + 1)                       # 第 n+1 根
        oldest = size - 1 - p["db_lookback"]              # 第 db_lookback 根
        for i in range(newest, oldest - 1, -1):
            swing = True
            for j in range(1, n + 1):
                if is_long:
                    swing = series[i] < series[i - j] and series[i] < series[i + j]
                else:
                    swing = series[i] > series[i - j] and series[i] > series[i + j]
                if not swing:
                    break
            if not swing:
                continue
            zone = self.in_zones(float(series[i]), zones)
            if zone is not None:
                return (i, zone)
        return None
