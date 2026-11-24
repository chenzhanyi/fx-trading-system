"""H4 至少 2 次測試結構區 + H1 雙頂／雙底第二極值反轉 K 線策略（EURUSD）。
按 strategies/yt_f61gtr_cave_2b8e_i01/規則單.md 實現，規則編號見註釋。
"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {
    "h4_swing_n": 2, "zone_lookback": 180, "zone_halfwidth": 25, "min_tests": 2,
    "h1_swing_n": 2, "t2_window": 3, "gap_min": 4, "gap_max": 30, "top_tol": 15,
    "neck_depth": 20, "wick_ratio": 2.0, "opp_wick_max": 0.25, "sl_buffer": 2, "rr": 1.4,
}
RANGES = {
    "h4_swing_n": (1, 4), "zone_lookback": (90, 360), "zone_halfwidth": (15, 40),
    "h1_swing_n": (1, 3), "t2_window": (1, 3), "gap_min": (3, 8), "gap_max": (15, 48),
    "top_tol": (5, 25), "neck_depth": (10, 40), "wick_ratio": (1.5, 3.0),
    "opp_wick_max": (0.1, 0.35), "sl_buffer": (1, 2),
}
FIXED = ("min_tests", "rr")          # 固定參數：只接受預設值

POINT = 0.0001                       # 基本信息：1 點 = 0.0001
EPS = 1e-10                          # 影線比例比較的浮點容差（非參數）


class Strategy:
    title = "H4 結構區 + H1 雙頂/雙底反轉 K 線"
    param_labels = {
        "h4_swing_n": "H4 擺動左右根數", "zone_lookback": "結構區回看（H4 根數）",
        "zone_halfwidth": "測試簇半寬（點）", "min_tests": "最少測試次數（固定）",
        "h1_swing_n": "H1 擺動左右根數", "t2_window": "第二個頂/底所在窗口（H1 根數）",
        "gap_min": "兩頂/底最小間隔（H1 根數）", "gap_max": "兩頂/底最大間隔（H1 根數）",
        "top_tol": "兩頂/底價差容許（點）", "neck_depth": "頸線最小深度（點）",
        "wick_ratio": "主影線/實體倍數", "opp_wick_max": "反向影線/全幅上限",
        "sl_buffer": "止損緩衝（點）", "rr": "止盈盈虧比（固定）",
    }
    indicator_labels = {
        "sig_open": "信號 K 線開盤（中間價，原值）", "sig_open_r": "信號 K 線開盤（取整後）",
        "sig_high": "信號 K 線最高（原值）", "sig_high_r": "信號 K 線最高（取整後）",
        "sig_low": "信號 K 線最低（原值）", "sig_low_r": "信號 K 線最低（取整後）",
        "sig_close": "信號 K 線收盤（原值）", "sig_close_r": "信號 K 線收盤（取整後）",
        "prev_open": "前一根開盤（原值）", "prev_open_r": "前一根開盤（取整後）",
        "prev_close": "前一根收盤（原值）", "prev_close_r": "前一根收盤（取整後）",
        "t2": "第二個頂/底極值（原值）", "t2_r": "第二個頂/底極值（取整後）",
        "t1": "第一個頂/底極值（原值）", "t1_r": "第一個頂/底極值（取整後）",
        "t2_idx": "第二個頂/底編號", "t1_idx": "第一個頂/底編號",
        "neck_r": "頸線（取整後）", "neck_depth_r": "頸線深度（取整後）",
        "zone_up_r": "結構區上沿（取整後）", "zone_lo_r": "結構區下沿（取整後）",
        "tests": "測試次數", "ref": "開倉參考價", "ref_r": "開倉參考價（取整後）",
        "stop_r": "止損價（取整後）", "target_r": "止盈價（取整後）",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_f61gtr_cave_2b8e_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in DEFAULTS:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if isinstance(DEFAULTS[name], int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if name in FIXED:
                if v != DEFAULTS[name]:
                    raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {v}")
            else:
                lo, hi = RANGES[name]
                if not lo <= v <= hi:
                    raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        if p["gap_min"] > p["gap_max"]:
            raise ValueError("須 gap_min ≤ gap_max")
        self.params = p

    # ------------------------------------------------------------------ 輔助
    def mid_arrays(self, b, fields):
        """[D1] 中間價原值數組，按編號排列（下標 0 = 最新一根，即信號 K 線；H4 只含已收盤）。"""
        out = {}
        for f in fields:
            # [D1] 中間價 = (買價 + 賣價) / 2；反轉後下標即 H1 K 線編號
            out[f] = ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy(dtype=float)[::-1]
        return out

    def find_double(self, r, ext, opp):
        """D5 / D6 的統一寫法：ext 是「極值方向」數組（雙頂用最高價，雙底用最低價取負），
        opp 是反方向數組（雙頂用最低價，雙底用最高價取負）。返回 (t2, t1, neck_q, depth) 或 None。"""
        p = self.params
        n = p["h1_swing_n"]
        w = p["t2_window"]
        # [D5][D6] 第二個頂/底：窗口內極值最大，並列取編號最大（最早）
        t2 = w - 1 - int(np.argmax(ext[:w][::-1]))
        tol = r(p["top_tol"] * POINT)
        t1 = None
        last = min(t2 + p["gap_max"], len(ext) - 1 - n)
        for k in range(t2 + p["gap_min"], last + 1):                       # [D5][D6] 編號差範圍；由近到遠
            if not ext[k] > max(ext[k - n:k].max(), ext[k + 1:k + n + 1].max()):   # [D4] 擺動點
                continue
            if r(abs(ext[k] - ext[t2])) > tol:                              # [D5][D6] 兩極值價差
                continue
            if ext[t2 + 1:k].max() > max(ext[k], ext[t2]):                  # [D5][D6] 兩頂之間不越過
                continue
            t1 = k
            break
        if t1 is None:                                                      # [D5][D6] 找不到第一個頂/底
            return None
        neck_q = opp[t2 + 1:t1].min()                                       # [D5][D6] 頸線
        depth = r(min(ext[t1], ext[t2]) - neck_q)
        if depth < r(p["neck_depth"] * POINT):                              # [D5][D6] 頸線深度
            return None
        return t2, t1, neck_q, depth

    def zone_for(self, ctx, price):
        """[D2][D3][E2] 以 price 為中心的 H4 測試簇；返回 (測試次數, 上沿, 下沿)，簇為空返回 None。"""
        p = self.params
        r = ctx.round_price
        n = p["h4_swing_n"]
        need = p["zone_lookback"] + 2 * n                                  # 所需數據：H4 回看根數
        b4 = ctx.bars("H4", need)
        if len(b4) < need:
            return None
        raw = self.mid_arrays(b4, ("high", "low"))
        hi = np.array([r(x) for x in raw["high"][::-1]])                   # 按時間正序
        lo = np.array([r(x) for x in raw["low"][::-1]])
        total = len(hi)
        pos = np.arange(2 * n, total - n)                                  # [D2] 最近 zone_lookback 根內、右側已收盤
        sh = np.ones(len(pos), dtype=bool)
        sl = np.ones(len(pos), dtype=bool)
        for j in range(1, n + 1):
            sh &= (hi[pos] > hi[pos - j]) & (hi[pos] > hi[pos + j])        # [D2] 擺動高點
            sl &= (lo[pos] < lo[pos - j]) & (lo[pos] < lo[pos + j])        # [D2] 擺動低點
        levels = np.concatenate([hi[pos][sh], lo[pos][sl]])                # [D2] 測試位
        halfw = r(p["zone_halfwidth"] * POINT)
        cluster = [v for v in levels if r(abs(v - price)) <= halfw]        # [D3] 測試簇
        if not cluster:
            return None
        return len(cluster), max(cluster), min(cluster)                    # [D3] 次數、上沿、下沿

    # ------------------------------------------------------------------ 判定
    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price
        if ctx.position is not None or ctx.order is not None:              # [F1] 有持倉或掛單不評估
            return None
        need = p["gap_max"] + p["t2_window"] + p["h1_swing_n"]             # 所需數據：H1 回看根數
        b = ctx.bars("H1", need)
        if len(b) < need:
            return None
        raw = self.mid_arrays(b, ("open", "high", "low", "close"))

        # [D7] 信號 K 線形態（第 0 根，必要時用第 1 根）
        o0, h0, l0, c0 = (r(raw[f][0]) for f in ("open", "high", "low", "close"))
        o1, c1 = r(raw["open"][1]), r(raw["close"][1])
        rng = r(h0 - l0)
        if not rng > 0:
            return None
        body = r(abs(c0 - o0))
        upper = r(h0 - max(o0, c0))
        lower = r(min(o0, c0) - l0)
        bear_engulf = c1 > o1 and c0 < o0 and o0 >= c1 and c0 <= o1                  # [D7] 看跌吞沒
        bull_engulf = c1 < o1 and c0 > o0 and o0 <= c1 and c0 >= o1                  # [D7] 看漲吞沒
        star = upper + EPS >= p["wick_ratio"] * body and lower <= p["opp_wick_max"] * rng + EPS   # [D7] 射擊之星
        hammer = lower + EPS >= p["wick_ratio"] * body and upper <= p["opp_wick_max"] * rng + EPS  # [D7] 錘子線
        want_long = bull_engulf or hammer                                  # [E5]
        want_short = bear_engulf or star                                   # [E6]
        if not (want_long or want_short):
            return None

        hi = np.array([r(x) for x in raw["high"]])
        lo = np.array([r(x) for x in raw["low"]])
        for direction in ("long", "short"):
            if direction == "long" and not want_long:
                continue
            if direction == "short" and not want_short:
                continue
            sign = 1 if direction == "short" else -1
            if direction == "short":
                ext, opp = hi, lo                                          # [E4] 雙頂用最高價
            else:
                ext, opp = -lo, -hi                                        # [E3] 雙底用最低價（取負統一處理）
            found = self.find_double(r, ext, opp)        # [D5] / [D6]
            if found is None:
                continue
            t2, t1, neck_q, depth = found
            t2_px = sign * ext[t2]                                         # 第二個頂/底價
            t1_px = sign * ext[t1]
            dbl_ext = sign * max(ext[t1], ext[t2])                         # 兩極值中更極端者
            neck = sign * neck_q
            zone = self.zone_for(ctx, t2_px)                               # [E1][E2][D3]
            if zone is None:
                continue
            tests, zone_up, zone_lo = zone
            if tests < p["min_tests"]:                                     # [E1][E2] 測試次數不小於 min_tests
                continue

            buf = p["sl_buffer"] * POINT
            if direction == "short":                                       # [E4][E6]
                edge = max(zone_up, dbl_ext)                               # [S1][S2] 區上沿，極值更高則用極值
                stop = r(edge + buf)                                       # [S1]
                ref = float(b["bid_close"].iloc[-1])                       # [E7] 做空取買價收盤
                if not stop > r(ref):                                      # [E7] 止損不高於參考價則不開倉
                    continue
                target = r(ref - p["rr"] * (stop - ref))                   # [X1]
            else:                                                          # [E3][E5]
                edge = min(zone_lo, dbl_ext)                               # [S1][S2] 區下沿，極值更低則用極值
                stop = r(edge - buf)                                       # [S1]
                ref = float(b["ask_close"].iloc[-1])                       # [E7] 做多取賣價收盤
                if not stop < r(ref):                                      # [E7] 止損不低於參考價則不開倉
                    continue
                target = r(ref + p["rr"] * (ref - stop))                   # [X1]

            snap = {
                "sig_open": float(raw["open"][0]), "sig_open_r": o0,
                "sig_high": float(raw["high"][0]), "sig_high_r": h0,
                "sig_low": float(raw["low"][0]), "sig_low_r": l0,
                "sig_close": float(raw["close"][0]), "sig_close_r": c0,
                "prev_open": float(raw["open"][1]), "prev_open_r": o1,
                "prev_close": float(raw["close"][1]), "prev_close_r": c1,
                "t2": float(raw["high"][t2] if direction == "short" else raw["low"][t2]),
                "t2_r": float(t2_px),
                "t1": float(raw["high"][t1] if direction == "short" else raw["low"][t1]),
                "t1_r": float(t1_px),
                "t2_idx": t2, "t1_idx": t1,
                "neck_r": float(neck), "neck_depth_r": float(depth),
                "zone_up_r": float(zone_up), "zone_lo_r": float(zone_lo), "tests": tests,
                "ref": ref, "ref_r": r(ref), "stop_r": stop, "target_r": target,
            }
            # [P1] 開倉指令不帶倉位比例；[S3] 止損之後不移動；[X2] 無其他出場
            return Open(direction, stop=stop, target=target, indicators=snap)
        return None
