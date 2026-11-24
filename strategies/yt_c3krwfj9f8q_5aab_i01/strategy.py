"""200 均線趨勢過濾 + 三類價值區 + 五類反轉 K 線（TAE 框架）波段策略。
按 strategies/yt_c3krwfj9f8q_5aab_i01/規則單.md 實現，規則編號見註釋。

取整約定（D1）：K 線價格、均線值、區域上下沿、擺動點價位在比較前一律先經 ctx.round_price 取整；
ATR 倍數形成的價格門檻（大實體、平頭容差）也取整後再比；
與實體、全長相乘的比例門檻（影線倍數、十字星比例、星線比例、收盤位置）直接比取整後 K 線算出的距離。
止損價與止盈價不取整。
"""
from __future__ import annotations

import math

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Open
from fx.indicators import atr, sma

DEFAULTS = {
    "trend_ma_period": 200,
    "value_ma_period": 50,
    "atr_period": 20,
    "swing_n": 5,
    "sr_lookback": 120,
    "zone_tol_atr": 0.15,
    "ma_respect_lookback": 50,
    "ma_respect_skip": 3,
    "ma_respect_count": 1,
    "wick_body_ratio": 2.0,
    "hammer_close_pos": 0.7,
    "doji_body_max": 0.1,
    "doji_wick_max": 0.1,
    "big_body_atr": 0.5,
    "star_body_max": 0.3,
    "tweezer_tol_atr": 0.1,
    "stop_buffer_atr": 0.5,
    "tp_buffer_atr": 0.15,
}

# 允許範圍；「固定」參數的上下限都等於預設值，只接受預設值
RANGES = {
    "trend_ma_period": (200, 200),
    "value_ma_period": (50, 50),
    "atr_period": (10, 30),
    "swing_n": (3, 8),
    "sr_lookback": (60, 200),
    "zone_tol_atr": (0.1, 0.5),
    "ma_respect_lookback": (30, 100),
    "ma_respect_skip": (3, 3),
    "ma_respect_count": (1, 4),
    "wick_body_ratio": (1.5, 3.0),
    "hammer_close_pos": (0.6, 0.8),
    "doji_body_max": (0.05, 0.15),
    "doji_wick_max": (0.05, 0.15),
    "big_body_atr": (0.3, 1.0),
    "star_body_max": (0.2, 0.5),
    "tweezer_tol_atr": (0.05, 0.2),
    "stop_buffer_atr": (0.5, 1.5),
    "tp_buffer_atr": (0.05, 0.3),
}

EXTRA_BARS = 5   # 所需數據表：ATR 與取整餘量
PATTERN_BARS = ("K0", "K1", "K2")   # [D2] 形態最多用到的 K 線


class Strategy:
    title = "200 均線趨勢過濾 + 三類價值區 + 五類反轉 K 線（TAE）"
    param_labels = {
        "trend_ma_period": "趨勢過濾均線根數", "value_ma_period": "價值區均線根數",
        "atr_period": "ATR 根數", "swing_n": "擺動點左右根數", "sr_lookback": "擺動點搜索根數",
        "zone_tol_atr": "價值區寬度（ATR 倍數）", "ma_respect_lookback": "均線尊重次數回看根數",
        "ma_respect_skip": "尊重次數跳過根數", "ma_respect_count": "均線最少尊重次數",
        "wick_body_ratio": "長影線至少為實體倍數", "hammer_close_pos": "錘子線收盤位置下限",
        "doji_body_max": "十字星實體最大比例", "doji_wick_max": "十字星反向影線最大比例",
        "big_body_atr": "晨暮星大實體下限（ATR 倍數）", "star_body_max": "星線實體最大比例",
        "tweezer_tol_atr": "平頭容差（ATR 倍數）", "stop_buffer_atr": "止損緩衝（ATR 倍數）",
        "tp_buffer_atr": "止盈預留（ATR 倍數）",
    }
    indicator_labels = {
        "close": "K0 收盤（原值）", "close_r": "K0 收盤（取整）",
        "close_prev": "K1 收盤（原值）", "close_prev_r": "K1 收盤（取整）",
        "trend_ma": "趨勢均線 K0（原值）", "trend_ma_r": "趨勢均線 K0（取整）",
        "trend_ma_prev": "趨勢均線 K1（原值）", "trend_ma_prev_r": "趨勢均線 K1（取整）",
        "atr": "ATR", "tol": "區域寬度 tol",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_c3krwfj9f8q_5aab_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, rng in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if isinstance(DEFAULTS[name], int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if rng[0] == rng[1]:
                if v != DEFAULTS[name]:
                    raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {v}")
            else:
                lo, hi = rng
                if not lo <= v <= hi:
                    raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    # ------------------------------------------------------------------ 輔助

    def swing_points(self, rh, rl, n):
        """[D3] 擺動點。返回 (擺動高點的陣列索引, 擺動低點的陣列索引)；比較用取整後的最高價/最低價，嚴格不等。"""
        p = self.params
        s = p["swing_n"]
        width = 2 * s + 1
        first = n - 1 - p["sr_lookback"]      # k = sr_lookback 的陣列索引
        last = n - 1 - s                      # k = swing_n 的陣列索引
        if first < s:
            first = s
        wh = sliding_window_view(rh, width)[first - s:last - s + 1]
        wl = sliding_window_view(rl, width)[first - s:last - s + 1]
        center_h, center_l = wh[:, s], wl[:, s]
        is_high = (center_h > wh[:, :s].max(axis=1)) & (center_h > wh[:, s + 1:].max(axis=1))
        is_low = (center_l < wl[:, :s].min(axis=1)) & (center_l < wl[:, s + 1:].min(axis=1))
        offs = np.arange(first, last + 1)
        return offs[is_high], offs[is_low]

    def bull_patterns(self, bar, a, rr):
        """[D8] 看漲形態。bar[k] 為 K_k 的 (開, 高, 低, 收) 取整值與最高、最低原值；返回 [(名稱, 形態低點原值)]。"""
        p = self.params
        o0, h0, l0, c0 = bar[0]["r"]
        o1, h1, l1, c1 = bar[1]["r"]
        o2, h2, l2, c2 = bar[2]["r"]
        found = []
        big = rr(p["big_body_atr"] * a)
        tw = rr(p["tweezer_tol_atr"] * a)
        body0, body1, body2 = rr(abs(c0 - o0)), rr(abs(c1 - o1)), rr(abs(c2 - o2))   # [D2]
        rng0 = rr(h0 - l0)                                                      # [D2]
        lower0 = rr(min(o0, c0) - l0)                                           # [D2]
        upper0 = rr(h0 - max(o0, c0))                                           # [D2]
        if c1 < o1 and c0 > o0 and o0 <= c1 and c0 >= o1:                       # [D8] 看漲吞沒
            found.append(("engulf", min(bar[0]["low"], bar[1]["low"])))
        if rng0 > 0 and lower0 >= p["wick_body_ratio"] * body0 and (c0 - l0) / rng0 >= p["hammer_close_pos"]:
            found.append(("hammer", bar[0]["low"]))                              # 錘子線
        if rng0 > 0 and body0 <= p["doji_body_max"] * rng0 and upper0 <= p["doji_wick_max"] * rng0:
            found.append(("doji", bar[0]["low"]))                                # 蜻蜓十字星
        if (c2 < o2 and body2 >= big and body1 <= p["star_body_max"] * body2
                and c0 > o0 and body0 >= big and c0 >= rr((o2 + c2) * 0.5)):     # 晨星
            found.append(("star", min(bar[0]["low"], bar[1]["low"], bar[2]["low"])))
        if c1 < o1 and c0 > o0 and rr(abs(l0 - l1)) <= tw:                       # 平頭底
            found.append(("tweezer", min(bar[0]["low"], bar[1]["low"])))
        return found

    def bear_patterns(self, bar, a, rr):
        """[D9] 看跌形態，與 D8 鏡像；返回 [(名稱, 形態高點原值)]。"""
        p = self.params
        o0, h0, l0, c0 = bar[0]["r"]
        o1, h1, l1, c1 = bar[1]["r"]
        o2, h2, l2, c2 = bar[2]["r"]
        found = []
        big = rr(p["big_body_atr"] * a)
        tw = rr(p["tweezer_tol_atr"] * a)
        body0, body1, body2 = rr(abs(c0 - o0)), rr(abs(c1 - o1)), rr(abs(c2 - o2))   # [D2]
        rng0 = rr(h0 - l0)                                                      # [D2]
        lower0 = rr(min(o0, c0) - l0)                                           # [D2]
        upper0 = rr(h0 - max(o0, c0))                                           # [D2]
        if c1 > o1 and c0 < o0 and o0 >= c1 and c0 <= o1:                       # [D9] 看跌吞沒
            found.append(("engulf", max(bar[0]["high"], bar[1]["high"])))
        if rng0 > 0 and upper0 >= p["wick_body_ratio"] * body0 and (h0 - c0) / rng0 >= p["hammer_close_pos"]:
            found.append(("shooting", bar[0]["high"]))                           # 射擊之星
        if rng0 > 0 and body0 <= p["doji_body_max"] * rng0 and lower0 <= p["doji_wick_max"] * rng0:
            found.append(("gravestone", bar[0]["high"]))                         # 墓碑十字星
        if (c2 > o2 and body2 >= big and body1 <= p["star_body_max"] * body2
                and c0 < o0 and body0 >= big and c0 <= rr((o2 + c2) * 0.5)):     # 暮星
            found.append(("evening", max(bar[0]["high"], bar[1]["high"], bar[2]["high"])))
        if c1 > o1 and c0 < o0 and rr(abs(h0 - h1)) <= tw:                       # 平頭頂
            found.append(("tweezer", max(bar[0]["high"], bar[1]["high"])))
        return found

    # ------------------------------------------------------------------ 主流程

    def on_bar(self, ctx):
        p = self.params
        rr = ctx.round_price
        if ctx.position is not None or ctx.order is not None:                   # [E5] 已有持倉不發新指令
            return None                                                         # [S2] [X2] 持倉期間不改單、不主動平倉
        need = max(p["trend_ma_period"], p["sr_lookback"] + 2 * p["swing_n"],
                   p["ma_respect_lookback"] + p["value_ma_period"] + p["ma_respect_skip"]) \
            + p["atr_period"] + EXTRA_BARS
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        n = len(b)
        o = ((b["bid_open"] + b["ask_open"]) / 2).to_numpy()                    # [D1] 中間價
        h = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()
        lo = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()
        c = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()

        trend = sma(c, p["trend_ma_period"])                                    # [D1] 簡單均線
        c0_r, c1_r = rr(c[-1]), rr(c[-2])
        t0_r, t1_r = rr(trend[-1]), rr(trend[-2])
        can_long = c0_r > t0_r                                                  # [F1]
        can_short = c0_r < t0_r                                                 # [F2]
        if not (can_long or can_short):
            return None
        a = atr(h, lo, c, p["atr_period"])                                      # [D1] ATR
        if not math.isfinite(a) or a <= 0:
            return None

        bar = []
        for k in range(len(PATTERN_BARS)):
            i = n - 1 - k
            bar.append({"r": (rr(o[i]), rr(h[i]), rr(lo[i]), rr(c[i])), "low": float(lo[i]), "high": float(h[i])})

        longs = self.bull_patterns(bar, a, rr) if can_long else []              # [E3]
        shorts = self.bear_patterns(bar, a, rr) if can_short else []            # [E4]
        if not (longs or shorts):
            return None

        tol = p["zone_tol_atr"] * a                                             # [D7]
        # 以下只在趨勢過濾與形態都通過後才取整整個窗口
        ro = np.array([rr(x) for x in o])
        rh = np.array([rr(x) for x in h])
        rl = np.array([rr(x) for x in lo])
        rc = np.array([rr(x) for x in c])
        hi_idx, lo_idx = self.swing_points(rh, rl, n)                           # [D3]
        value_ma = sma(c, p["value_ma_period"])
        m0 = float(value_ma[-1])

        snap = {
            "close": float(c[-1]), "close_r": c0_r, "close_prev": float(c[-2]), "close_prev_r": c1_r,
            "trend_ma": float(trend[-1]), "trend_ma_r": t0_r,
            "trend_ma_prev": float(trend[-2]), "trend_ma_prev_r": t1_r,
            "value_ma": m0, "value_ma_r": rr(m0), "value_ma_prev": float(value_ma[-2]),
            "value_ma_prev_r": rr(value_ma[-2]), "atr": float(a), "tol": float(tol),
        }
        for k in range(len(PATTERN_BARS)):
            i = n - 1 - k
            for nm, arr, rarr in (("open", o, ro), ("high", h, rh), ("low", lo, rl), ("close", c, rc)):
                snap[f"k{k}_{nm}"] = float(arr[i])
                snap[f"k{k}_{nm}_r"] = float(rarr[i])

        all_idx = np.concatenate([hi_idx, lo_idx])
        lookback = p["ma_respect_lookback"]
        skip = p["ma_respect_skip"]
        j_first = n - 1 - (lookback + skip - 1)                                 # j = lookback+skip-1 的索引
        j_last = n - 1 - skip                                                   # j = skip 的索引
        rma = np.array([rr(x) for x in value_ma[j_first:j_last + 1]])           # 取整後的均線值（逐根）
        rma0 = rr(m0)

        if longs:
            out = self.try_long(snap, longs, hi_idx, lo_idx, all_idx, o, h, lo, c, rh, rl, rc, a, tol,
                                rr, c0_r, rma, rma0, j_first, j_last, n)
            if out is not None:
                return out
        if shorts:
            return self.try_short(snap, shorts, hi_idx, lo_idx, all_idx, o, h, lo, c, rh, rl, rc, a, tol,
                                  rr, c0_r, rma, rma0, j_first, j_last, n)
        return None

    def try_long(self, snap, longs, hi_idx, lo_idx, all_idx, o, h, lo, c, rh, rl, rc, a, tol,
                 rr, c0_r, rma, rma0, j_first, j_last, n):
        p = self.params
        plow = min(x[1] for x in longs)                                         # [D10]
        plow_r = rr(plow)
        # [E1] 水平支撐位 [D4]
        levels = [float(lo[i]) for i in lo_idx]
        for i in hi_idx:
            if i + 1 < n and rc[i + 1:].max() > rh[i]:
                levels.append(float(h[i]))
        hit_sr = False
        for lv in levels:
            if plow_r <= rr(lv + tol) and c0_r >= rr(lv - tol):
                hit_sr = True
                break
        # [E1] 50 均線動態支撐
        resp = int(np.sum((rl[j_first:j_last + 1] <= rma) & (rc[j_first:j_last + 1] >= rma)))
        hit_ma = (resp >= p["ma_respect_count"] and plow_r <= rr(snap["value_ma"] + tol)
                  and c0_r >= rr(snap["value_ma"] - tol))
        # [E1] 上升趨勢線支撐 [D6]
        hit_tl = False
        tl = float("nan")
        if len(lo_idx) >= 2:
            i1, i2 = lo_idx[-1], lo_idx[-2]                                     # 近者位置 k 較小
            k1, k2 = n - 1 - i1, n - 1 - i2
            near, far = float(lo[i1]), float(lo[i2])
            if rl[i1] > rl[i2]:
                tl = near + (near - far) / (k2 - k1) * k1
                hit_tl = plow_r <= rr(tl + tol) and c0_r >= rr(tl - tol)
        if not (hit_sr or hit_ma or hit_tl):
            return None
        # [F3] 止盈目標
        levels_all = [(rh[i], float(h[i])) for i in hi_idx] + [(rl[i], float(lo[i])) for i in lo_idx]
        up = [x for x in levels_all if x[0] > c0_r]
        if not up:
            return None
        rnear_r, rnear = min(up, key=lambda x: x[0])
        tp = rnear - p["tp_buffer_atr"] * a                                     # [X1]
        if not rr(tp) > c0_r:                                                   # [F3]
            return None
        stop = plow - p["stop_buffer_atr"] * a                                  # [S1]
        snap.update({"plow": plow, "plow_r": plow_r, "respect_count": resp, "value_ma_respect_r": rma0,
                     "zone_sr": int(hit_sr), "zone_ma": int(hit_ma), "zone_tl": int(hit_tl),
                     "trendline": float(tl) if math.isfinite(tl) else None,
                     "trendline_r": rr(tl) if math.isfinite(tl) else None,
                     "rnear": rnear, "rnear_r": float(rnear_r), "tp": tp, "tp_r": rr(tp), "stop": stop})
        return Open("long", stop=stop, target=tp, indicators=snap)              # [E5] [P1] [P2]

    def try_short(self, snap, shorts, hi_idx, lo_idx, all_idx, o, h, lo, c, rh, rl, rc, a, tol,
                  rr, c0_r, rma, rma0, j_first, j_last, n):
        p = self.params
        phigh = max(x[1] for x in shorts)                                       # [D10]
        phigh_r = rr(phigh)
        # [E2] 水平阻力位 [D5]
        levels = [float(h[i]) for i in hi_idx]
        for i in lo_idx:
            if i + 1 < n and rc[i + 1:].min() < rl[i]:
                levels.append(float(lo[i]))
        hit_sr = False
        for lv in levels:
            if phigh_r >= rr(lv - tol) and c0_r <= rr(lv + tol):
                hit_sr = True
                break
        # [E2] 50 均線動態阻力
        resp = int(np.sum((rh[j_first:j_last + 1] >= rma) & (rc[j_first:j_last + 1] <= rma)))
        hit_ma = (resp >= p["ma_respect_count"] and phigh_r >= rr(snap["value_ma"] - tol)
                  and c0_r <= rr(snap["value_ma"] + tol))
        # [E2] 下降趨勢線阻力 [D6]
        hit_tl = False
        tl = float("nan")
        if len(hi_idx) >= 2:
            i1, i2 = hi_idx[-1], hi_idx[-2]
            k1, k2 = n - 1 - i1, n - 1 - i2
            near, far = float(h[i1]), float(h[i2])
            if rh[i1] < rh[i2]:
                tl = near - (far - near) / (k2 - k1) * k1
                hit_tl = phigh_r >= rr(tl - tol) and c0_r <= rr(tl + tol)
        if not (hit_sr or hit_ma or hit_tl):
            return None
        # [F4] 止盈目標
        levels_all = [(rh[i], float(h[i])) for i in hi_idx] + [(rl[i], float(lo[i])) for i in lo_idx]
        down = [x for x in levels_all if x[0] < c0_r]
        if not down:
            return None
        snear_r, snear = max(down, key=lambda x: x[0])
        tp = snear + p["tp_buffer_atr"] * a                                     # [X1]
        if not rr(tp) < c0_r:                                                   # [F4]
            return None
        stop = phigh + p["stop_buffer_atr"] * a                                 # [S1]
        snap.update({"phigh": phigh, "phigh_r": phigh_r, "respect_count": resp, "value_ma_respect_r": rma0,
                     "zone_sr": int(hit_sr), "zone_ma": int(hit_ma), "zone_tl": int(hit_tl),
                     "trendline": float(tl) if math.isfinite(tl) else None,
                     "trendline_r": rr(tl) if math.isfinite(tl) else None,
                     "snear": snear, "snear_r": float(snear_r), "tp": tp, "tp_r": rr(tp), "stop": stop})
        return Open("short", stop=stop, target=tp, indicators=snap)             # [E5] [P1] [P2]
