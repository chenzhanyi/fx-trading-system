"""50/100/200 SMA 同向排列下的第 2 或第 3 次 50 SMA 回踩：按 規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr, sma

DEFAULTS = {
    "fast_ma": 50, "mid_ma": 100, "slow_ma": 200,
    "prior_touch_min": 1, "prior_touch_max": 2,
    "atr_period": 14, "slope_bars": 5, "slope_atr_mult": 0.5, "touch_window": 120,
    "ext_atr_mult": 1, "swing_n": 10, "sl_atr_mult": 1,
}
FIXED = ("fast_ma", "mid_ma", "slow_ma", "prior_touch_min", "prior_touch_max")
RANGES = {
    "atr_period": (10, 20), "slope_bars": (3, 10), "slope_atr_mult": (0.25, 1),
    "touch_window": (60, 240), "ext_atr_mult": (1, 2), "swing_n": (5, 20), "sl_atr_mult": (1, 2),
}
INT_PARAMS = ("fast_ma", "mid_ma", "slow_ma", "prior_touch_min", "prior_touch_max",
              "atr_period", "slope_bars", "touch_window", "swing_n")

# [F5] 週界常量（品種規格的週開市：紐約時間週日 17:00）。與 DEFAULTS 無關，不是可調參數。
WEEK_CONST = {"open_hour": 17, "day_hours": 24, "week_days": 7, "epoch_weekday": 3, "tz": "America/New_York"}


class Strategy:
    title = "50/100/200 SMA 同向排列下的第 2 或第 3 次 50 SMA 回踩"
    param_labels = {
        "fast_ma": "快線 SMA 根數", "mid_ma": "中線 SMA 根數", "slow_ma": "慢線 SMA 根數",
        "prior_touch_min": "先前成功測試次數下限", "prior_touch_max": "先前成功測試次數上限",
        "atr_period": "ATR 根數", "slope_bars": "斜率比較間隔根數", "slope_atr_mult": "SMA50 斜率門檻（ATR 倍數）",
        "touch_window": "先前測試次數回看根數", "ext_atr_mult": "離 SMA50 最大距離（ATR 倍數）",
        "swing_n": "止損回調極值回看根數", "sl_atr_mult": "止損緩衝（ATR 倍數）",
    }
    indicator_labels = {"close": "收盤（中間價）", "atr": "ATR"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"本策略沒有參數 {sorted(unknown)}")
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
                v = float(v)
            if name in FIXED:
                if v != DEFAULTS[name]:
                    raise ValueError(f"{name} 固定為 {DEFAULTS[name]}，收到 {v}")
            else:
                lo, hi = RANGES[name]
                if not lo <= v <= hi:
                    raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    def chart_overlays(self) -> list[dict]:
        p = self.params
        return [{"kind": "sma", "period": p[k], "price": "mid", "label": f"SMA{p[k]}"}
                for k in ("fast_ma", "mid_ma", "slow_ma")]

    @staticmethod
    def mid_arrays(b):
        return {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("open", "high", "low", "close")}

    def on_bar(self, ctx):
        p = self.params
        pos = ctx.position
        if pos is not None:
            return self.check_exit(ctx, pos)                        # [X1]
        need = p["touch_window"] + p["slow_ma"]                     # 所需數據：H1 touch_window + slow_ma
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        r = ctx.round_price
        m = self.mid_arrays(b)
        c, o = m["close"], m["open"]
        s50, s100, s200 = sma(c, p["fast_ma"]), sma(c, p["mid_ma"]), sma(c, p["slow_ma"])   # [D1]
        n = len(c)
        c_r, o_r = r(c[-1]), r(o[-1])
        s50_r, s50_prev_r = r(s50[-1]), r(s50[-2])
        s100_r, s200_r = r(s100[-1]), r(s200[-1])

        for d, name in ((1, "long"), (-1, "short")):                # d=1 做多版本；d=-1 做空版本
            ext = m["low"] if d == 1 else m["high"]                 # [D2] 做多看最低價，做空看最高價
            ext_r, ext_prev_r = r(ext[-1]), r(ext[-2])
            contact = d * (s50_r - ext_r) >= 0                      # [D2] 當前是接觸 K 線
            if not (contact and d * (c_r - s50_r) > 0):             # [E1] 接觸且收盤在 SMA50 另一側（收回）
                continue
            if d * (s50_prev_r - ext_prev_r) >= 0:                  # [E2] 前一根不是接觸 K 線
                continue
            if not d * (c_r - o_r) > 0:                             # [E3] 確認 K 線
                continue
            if not (d * (s50_r - s100_r) > 0 and d * (s100_r - s200_r) > 0):    # [F2] 三線排列（SMA 部分）
                continue                                            # [F2]
            prior, prior_snap = self.prior_tests(ctx, d, ext, c, s50, s100, s200)   # [D3]
            if not (p["prior_touch_min"] <= prior <= p["prior_touch_max"]):         # [E4]
                continue
            a = atr(m["high"], m["low"], c, p["atr_period"])        # [D1] ATR
            if not math.isfinite(a) or a <= 0:
                continue
            a_r = r(a)
            old = p["slope_bars"] + 1
            s50_old_r, s100_old_r, s200_old_r = r(s50[-old]), r(s100[-old]), r(s200[-old])
            slope_r = r(d * (s50[-1] - s50[-old]))
            thr_slope_r = r(p["slope_atr_mult"] * a)
            if not slope_r >= thr_slope_r:                          # [F3] SMA50 斜率
                continue
            if not (d * (s100_r - s100_old_r) > 0 and d * (s200_r - s200_old_r) > 0):    # [F3] SMA100/200 同向
                continue
            dist_r = r(d * (c[-1] - s50[-1]))
            thr_ext_r = r(p["ext_atr_mult"] * a)
            if not dist_r <= thr_ext_r:                             # [F4] 未過度延伸
                continue
            h4 = ctx.bars("H4", p["slow_ma"])                       # [F1] 最近已收盤的 H4
            if len(h4) < p["slow_ma"]:
                continue
            h4c = ((h4["bid_close"] + h4["ask_close"]) / 2).to_numpy()
            h4_100, h4_200 = sma(h4c, p["mid_ma"])[-1], sma(h4c, p["slow_ma"])[-1]
            h4_100_r, h4_200_r = r(h4_100), r(h4_200)
            if not d * (h4_100_r - h4_200_r) > 0:                   # [F1]
                continue
            if not self.week_touched(b, d, ext, s50, r):            # [F5] 當週觸及配額
                continue
            if d == 1:                                              # [S1] 初始止損（買價低點 / 賣價高點）
                stop = float(np.min(b["bid_low"].to_numpy()[-p["swing_n"]:])) - p["sl_atr_mult"] * a
            else:
                stop = float(np.max(b["ask_high"].to_numpy()[-p["swing_n"]:])) + p["sl_atr_mult"] * a
            snap = {
                "close": float(c[-1]), "close_r": c_r, "open": float(o[-1]), "open_r": o_r,
                "ext": float(ext[-1]), "ext_r": ext_r, "ext_prev": float(ext[-2]), "ext_prev_r": ext_prev_r,
                "fast": float(s50[-1]), "fast_r": s50_r, "fast_prev": float(s50[-2]), "fast_prev_r": s50_prev_r,
                "mid": float(s100[-1]), "mid_r": s100_r, "mid_prev": float(s100[-2]), "mid_prev_r": r(s100[-2]),
                "slow": float(s200[-1]), "slow_r": s200_r, "slow_prev": float(s200[-2]), "slow_prev_r": r(s200[-2]),
                "fast_old": float(s50[-old]), "fast_old_r": s50_old_r,
                "mid_old": float(s100[-old]), "mid_old_r": s100_old_r,
                "slow_old": float(s200[-old]), "slow_old_r": s200_old_r,
                "atr": a, "atr_r": a_r, "slope_r": slope_r, "slope_thr_r": thr_slope_r,
                "dist_r": dist_r, "ext_thr_r": thr_ext_r,
                "h4_mid": float(h4_100), "h4_mid_r": h4_100_r, "h4_slow": float(h4_200), "h4_slow_r": h4_200_r,
                "prior_tests": prior, "stop": stop,
            }
            snap.update(prior_snap)
            return Open(name, stop=stop, indicators=snap)           # [S1] [S2] 不帶止盈；[P1] 開倉比例用預設 1
        return None

    def prior_tests(self, ctx, d, ext, c, s50, s100, s200):
        """[D3] 先前成功測試次數：最近 touch_window+1 根內、連續排列段中已結束且收盤都在 SMA50 同側的接觸段個數。"""
        r = ctx.round_price
        n = len(c)
        first = n - (self.params["touch_window"] + 1)
        aligned, contact, ok = [], [], []
        for i in range(first, n):
            a50, a100, a200 = r(s50[i]), r(s100[i]), r(s200[i])
            aligned.append(d * (a50 - a100) > 0 and d * (a100 - a200) > 0)
            contact.append(d * (a50 - r(ext[i])) >= 0)
            ok.append(d * (r(c[i]) - a50) > 0)
        last = len(aligned) - 1
        start = last + 1
        while start - 1 >= 0 and aligned[start - 1]:                # 從當前這根往前連續排列的段
            start -= 1
        count = 0
        in_seg, seg_ok = False, True
        for i in range(start, last):                                # 當前這根之前
            if contact[i]:
                if not in_seg:
                    in_seg, seg_ok = True, True
                seg_ok = seg_ok and ok[i]
            elif in_seg:
                if seg_ok:
                    count += 1
                in_seg = False
        return count, {"align_start_offset": last - start}

    def week_touched(self, b, d, ext, s50, r):
        """[F5] 當前這根所在自然週（週界：紐約時間週日 17:00，含當前這根）內至少有一根接觸 K 線。"""
        k = WEEK_CONST
        ts = b["open_time"]
        if ts.dt.tz is None:
            ts = ts.dt.tz_localize("UTC")
        wall = ts.dt.tz_convert(k["tz"]).dt.tz_localize(None).to_numpy()
        shifted = wall + np.timedelta64(k["day_hours"] - k["open_hour"], "h")
        days = shifted.astype("datetime64[D]").astype(np.int64)
        week = days - (days + k["epoch_weekday"]) % k["week_days"]
        for i in range(len(week) - 1, -1, -1):
            if week[i] != week[-1]:
                break
            if d * (r(s50[i]) - r(ext[i])) >= 0:
                return True
        return False

    def check_exit(self, ctx, pos):
        """[X1] 每根 H1 收盤：做多 SMA50 不高於 SMA100、做空 SMA50 不低於 SMA100 則市價全平。"""
        p = self.params
        b = ctx.bars(ctx.timeframe, p["mid_ma"] + 1)
        if len(b) < p["mid_ma"] + 1:
            return None
        r = ctx.round_price
        c = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        s50, s100 = sma(c, p["fast_ma"]), sma(c, p["mid_ma"])
        f_r, m_r = r(s50[-1]), r(s100[-1])
        d = 1 if pos.direction == "long" else -1
        if d * (f_r - m_r) <= 0:                                    # [X1]
            snap = {"fast": float(s50[-1]), "fast_r": f_r, "fast_prev": float(s50[-2]), "fast_prev_r": r(s50[-2]),
                    "mid": float(s100[-1]), "mid_r": m_r, "mid_prev": float(s100[-2]), "mid_prev_r": r(s100[-2]),
                    "close": float(c[-1]), "close_r": r(c[-1])}
            return Close("SMA50 與 SMA100 收斂", indicators=snap)    # [X1]
        return None                                                 # [S2] 止損不移動
