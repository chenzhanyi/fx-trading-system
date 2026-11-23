"""八大 XABCD 諧波形態 PRZ 反轉區加 K 線確認的 3:1 至 5:1 波段策略。
按 strategies/yt_ir3xb3cgdyu_b2b2_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr

DEFAULTS = {
    "pivot_n": 3, "scan_bars": 300, "tol": 0.03, "confirm_window": 3, "pin_tail_frac": 0.66,
    "atr_period": 14, "sl_atr_mult": 0.5, "rr": 4.0,
    "fib_382": 0.382, "fib_500": 0.5, "fib_618": 0.618, "fib_786": 0.786, "fib_886": 0.886,
    "fib_1130": 1.13, "fib_1270": 1.27, "fib_1410": 1.41, "fib_1618": 1.618, "fib_2000": 2.0,
    "fib_2240": 2.24, "fib_2618": 2.618, "fib_3618": 3.618,
}
RANGES = {
    "pivot_n": (2, 5), "scan_bars": (100, 600), "tol": (0.02, 0.03), "confirm_window": (1, 5),
    "pin_tail_frac": (0.5, 0.8), "atr_period": (10, 20), "sl_atr_mult": (0, 1), "rr": (3, 5),
}
INT_PARAMS = ("pivot_n", "scan_bars", "confirm_window", "atr_period")
FIXED_PARAMS = tuple(k for k in DEFAULTS if k.startswith("fib_"))

# [D4] 八種形態的比率表：每個比率是 ("range", 下界名, 上界名)、("pm", 中心名)（中心 ± tol）或 ("any",)；
# 四個比率依次為 r_ab、r_bc、r_cd、r_ad。
PATTERNS = (
    ("Bat", ("range", "fib_382", "fib_500"), ("range", "fib_382", "fib_886"),
     ("range", "fib_1618", "fib_2618"), ("pm", "fib_886")),
    ("Alt Bat", ("pm", "fib_382"), ("range", "fib_382", "fib_886"),
     ("range", "fib_2000", "fib_3618"), ("pm", "fib_1130")),
    ("Butterfly", ("pm", "fib_786"), ("range", "fib_382", "fib_886"),
     ("range", "fib_1618", "fib_2240"), ("range", "fib_1270", "fib_1410")),
    ("Crab", ("range", "fib_382", "fib_618"), ("range", "fib_382", "fib_886"),
     ("range", "fib_2618", "fib_3618"), ("pm", "fib_1618")),
    ("Deep Crab", ("pm", "fib_886"), ("range", "fib_382", "fib_886"),
     ("range", "fib_2000", "fib_3618"), ("pm", "fib_1618")),
    ("Gartley", ("pm", "fib_618"), ("range", "fib_382", "fib_886"),
     ("range", "fib_1130", "fib_1618"), ("pm", "fib_786")),
    ("Shark", ("any",), ("range", "fib_1130", "fib_1618"),
     ("range", "fib_1618", "fib_2240"), ("range", "fib_886", "fib_1130")),
    ("Cypher", ("range", "fib_382", "fib_618"), ("range", "fib_1130", "fib_1410"),
     ("range", "fib_1270", "fib_2000"), ("pm", "fib_786")),
)

HIGH = 1
LOW = -1


class Strategy:
    title = "八大 XABCD 諧波形態 PRZ 加 K 線確認"
    param_labels = {
        "pivot_n": "樞紐左右各比較根數", "scan_bars": "找樞紐回看根數", "tol": "單一比率容差",
        "confirm_window": "D 點時效（根數，含當前）", "pin_tail_frac": "Pin Bar 影線最低占比",
        "atr_period": "ATR 根數", "sl_atr_mult": "止損緩衝（ATR 倍數）", "rr": "止盈距離（止損距離的倍數）",
    }
    indicator_labels = {
        "pattern": "命中的形態序號（PATTERNS 順序，從 0 起）", "x": "X 點價格", "a": "A 點價格",
        "b": "B 點價格", "c": "C 點價格", "d": "D 點價格",
        "x_r": "X 點（取整後）", "a_r": "A 點（取整後）", "b_r": "B 點（取整後）",
        "c_r": "C 點（取整後）", "d_r": "D 點（取整後）",
        "r_ab": "AB/XA（原值）", "r_bc": "BC/AB（原值）", "r_cd": "CD/BC（原值）", "r_ad": "AD/XA（原值）",
        "r_ab_r": "AB/XA（取整後）", "r_bc_r": "BC/AB（取整後）", "r_cd_r": "CD/BC（取整後）",
        "r_ad_r": "AD/XA（取整後）",
        "o": "當前開盤（中間價，原值）", "h": "當前最高（原值）", "l": "當前最低（原值）", "c": "當前收盤（原值）",
        "o_r": "當前開盤（取整後）", "h_r": "當前最高（取整後）", "l_r": "當前最低（取整後）",
        "c_r": "當前收盤（取整後）",
        "o_prev": "前一根開盤（原值）", "h_prev": "前一根最高（原值）", "l_prev": "前一根最低（原值）",
        "c_prev": "前一根收盤（原值）",
        "o_prev_r": "前一根開盤（取整後）", "h_prev_r": "前一根最高（取整後）",
        "l_prev_r": "前一根最低（取整後）", "c_prev_r": "前一根收盤（取整後）",
        "tail": "影線長度（取整後）", "tail_min_r": "影線下限 pin_tail_frac×K 線高度（取整後）",
        "atr": "ATR", "ref_entry": "參考入場價", "risk": "風險距離 R", "d_idx_from_now": "D 距當前根數",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"本策略沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED_PARAMS:                                   # 固定開關只接受預設值
            if isinstance(p[name], bool) or float(p[name]) != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定值，只接受 {DEFAULTS[name]}，收到 {p[name]!r}")
            p[name] = DEFAULTS[name]
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # 增量狀態：只由已經看到過的已收盤 K 線算出
        self.last_close = None          # 上次判定看到的最後一根 K 線的 close_time
        self.rh = []                    # 取整後中間價最高價（最近 scan_bars 根）
        self.rl = []                    # 取整後中間價最低價
        self.ro = []                    # 取整後中間價開盤價
        self.rc = []                    # 取整後中間價收盤價

    # ---------- 輔助 ----------
    def update_cache(self, ctx, b):
        """把上次判定之後新收盤的 K 線（中間價 OHLC，取整）追加進緩存。"""
        p = self.params
        ct = b["close_time"]
        if self.last_close is None:
            k = len(b)
        else:
            k = int((ct > self.last_close).sum())
        self.last_close = ct.array[-1]
        k = min(k, p["scan_bars"])
        if k <= 0:
            return
        r = ctx.round_price
        cols = {f: (b[f"bid_{f}"].to_numpy()[-k:] + b[f"ask_{f}"].to_numpy()[-k:]) / 2
                for f in ("open", "high", "low", "close")}
        for i in range(k):
            self.ro.append(r(float(cols["open"][i])))
            self.rh.append(r(float(cols["high"][i])))
            self.rl.append(r(float(cols["low"][i])))
            self.rc.append(r(float(cols["close"][i])))
        extra = len(self.rh) - p["scan_bars"]
        if extra > 0:
            del self.ro[:extra], self.rh[:extra], self.rl[:extra], self.rc[:extra]

    def build_swings(self, hi, lo):
        """[D1] 擺動樞紐與高低交替序列 L：[(位置, 類型, 價格), ...]。"""
        n = self.params["pivot_n"]
        size = len(hi)
        hc, lc = hi[n:size - n], lo[n:size - n]
        # 逐側計算左右各 n 根的極值
        left_h = np.full(len(hc), -np.inf)
        right_h = np.full(len(hc), -np.inf)
        left_l = np.full(len(hc), np.inf)
        right_l = np.full(len(hc), np.inf)
        for k in range(1, n + 1):
            left_h = np.maximum(left_h, hi[n - k:size - n - k])
            right_h = np.maximum(right_h, hi[n + k:size - n + k])
            left_l = np.minimum(left_l, lo[n - k:size - n - k])
            right_l = np.minimum(right_l, lo[n + k:size - n + k])
        is_high = (hc > left_h) & (right_h <= hc)
        is_low = (lc < left_l) & (right_l >= lc)
        both = is_high & is_low                                     # 同時滿足高低樞紐的不作樞紐
        is_high = is_high & ~both
        is_low = is_low & ~both
        seq = []
        for j in np.flatnonzero(is_high | is_low):
            i = int(j) + n
            if is_high[j]:
                seq.append((i, HIGH, float(hi[i])))
            else:
                seq.append((i, LOW, float(lo[i])))
        out = []
        for item in seq:
            if out and out[-1][1] == item[1]:                       # 相鄰同類型只留更極端的，相等留較早的
                if (item[1] == HIGH and item[2] > out[-1][2]) or (item[1] == LOW and item[2] < out[-1][2]):
                    out[-1] = item
            else:
                out.append(item)
        return out

    def find_structure(self, swings, hi, lo, direction):
        """[D2] 認定 XABCD；返回 (x, a, b, c, d, c_idx, d_idx) 或 None。direction=1 做多、-1 做空。"""
        c_type = HIGH if direction == 1 else LOW
        if not swings:
            return None
        ci = len(swings) - 1 if swings[-1][1] == c_type else len(swings) - 2
        back = len(("X", "A", "B"))                                 # C 之前還要有 B、A、X 三個點
        if ci < back:                                               # 四個點有任何一個找不到則無結構
            return None
        x, a, b, c = swings[ci - back], swings[ci - 2], swings[ci - 1], swings[ci]
        c_idx, c_px = c[0], c[2]
        if direction == 1:
            seg_lo = lo[c_idx + 1:]
            if len(seg_lo) == 0 or float(hi[c_idx + 1:].max()) > c_px:
                return None
            rel = len(seg_lo) - 1 - int(np.argmin(seg_lo[::-1]))    # 取得最低價的最近一根
            d_px = float(seg_lo[rel])
        else:
            seg_hi = hi[c_idx + 1:]
            if len(seg_hi) == 0 or float(lo[c_idx + 1:].min()) < c_px:
                return None
            rel = len(seg_hi) - 1 - int(np.argmax(seg_hi[::-1]))
            d_px = float(seg_hi[rel])
        return x[2], a[2], b[2], c_px, d_px, c_idx, c_idx + 1 + rel

    def ratios(self, ctx, x, a, b, c, d, direction):
        """[D3] 四個縱軸比率（原值與取整後）；任一腿長不大於 0 返回 None。"""
        r = ctx.round_price
        if direction == 1:
            xa, ab, bc, cd, ad = a - x, a - b, c - b, c - d, a - d
        else:
            xa, ab, bc, cd, ad = x - a, b - a, b - c, d - c, d - a
        xa, ab, bc, cd, ad = r(xa), r(ab), r(bc), r(cd), r(ad)
        if min(xa, ab, bc, cd, ad) <= 0:
            return None
        raw = (ab / xa, bc / ab, cd / bc, ad / xa)
        return raw, tuple(r(v) for v in raw)

    def match_pattern(self, ctx, rr):
        """[D4] 返回第一個四個比率都落在範圍內的形態序號，沒有則 -1（取整後的比率與界限比較，含兩端）。"""
        p = self.params
        r = ctx.round_price
        for idx, pat in enumerate(PATTERNS):
            ok = True
            for kind, val in zip(pat[1:], rr):
                if kind[0] == "any":
                    continue
                if kind[0] == "range":
                    lo_b, hi_b = r(p[kind[1]]), r(p[kind[2]])
                else:
                    lo_b, hi_b = r(p[kind[1]] - p["tol"]), r(p[kind[1]] + p["tol"])
                if not lo_b <= val <= hi_b:
                    ok = False
                    break
            if ok:
                return idx
        return -1

    def traded_since(self, ctx, t):
        """[E6] C 所在 K 線收盤之後本策略是否已開過倉（持倉中或已平倉）。"""
        pos = ctx.position
        if pos is not None and pos.entry_time >= t:
            return True
        for tr in ctx.closed_trades:
            if tr.entry_time >= t:
                return True
        return False

    def on_bar(self, ctx):
        p = self.params
        need = max(p["scan_bars"], p["atr_period"] + 1)             # 所需數據
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        self.update_cache(ctx, b)
        if ctx.position is not None:                                # 引擎同時只持一筆倉；[X3] 除止損止盈外沒有其他出場
            return None
        size = len(self.rh)
        if size < need or size < 2:
            return None
        r = ctx.round_price

        # [D5] 確認 K 線：當前與前一根的取整後中間價 OHLC
        o1, h1, l1, c1 = self.ro[-1], self.rh[-1], self.rl[-1], self.rc[-1]
        o0, h0, l0, c0 = self.ro[-2], self.rh[-2], self.rl[-2], self.rc[-2]
        bull_engulf = c1 > o1 and c0 < o0 and o1 <= c0 and c1 >= o0
        bear_engulf = c1 < o1 and c0 > o0 and o1 >= c0 and c1 <= o0
        height = r(h1 - l1)
        tail_min = r(p["pin_tail_frac"] * height)
        tail_up = r(min(o1, c1) - l1)                               # 錘頭下影線
        tail_dn = r(h1 - max(o1, c1))                               # 射擊線上影線
        bull_pin = h1 > l1 and tail_up >= tail_min
        bear_pin = h1 > l1 and tail_dn >= tail_min
        bull_confirm = bull_engulf or bull_pin                      # [E3]
        bear_confirm = bear_engulf or bear_pin                      # [E4]
        if not (bull_confirm or bear_confirm):
            return None

        hi = np.array(self.rh)
        lo = np.array(self.rl)
        swings = self.build_swings(hi, lo)                          # [D1]
        for direction in (1, -1):
            if direction == 1 and not bull_confirm:
                continue
            if direction == -1 and not bear_confirm:
                continue
            st = self.find_structure(swings, hi, lo, direction)     # [D2]
            if st is None:
                continue
            x, a, b_px, c, d, c_idx, d_idx = st
            if d_idx < size - p["confirm_window"]:                  # [E5] D 點時效
                continue
            rt = self.ratios(ctx, x, a, b_px, c, d, direction)      # [D3]
            if rt is None:
                continue
            raw, rnd = rt
            pat = self.match_pattern(ctx, rnd)                      # [E1] 做多 / [E2] 做空；[F1] 比率超出則丟棄
            if pat < 0:
                continue
            c_close = b["close_time"].array[len(b) - size + c_idx]
            if self.traded_since(ctx, c_close):                     # [E6] 同一個 C 點只入場一次
                continue

            # [D6] ATR（簡單平均，中間價，ATR 取當前這根收盤時的值）
            k = p["atr_period"] + 1
            mh = (b["bid_high"].to_numpy()[-k:] + b["ask_high"].to_numpy()[-k:]) / 2
            ml = (b["bid_low"].to_numpy()[-k:] + b["ask_low"].to_numpy()[-k:]) / 2
            mc = (b["bid_close"].to_numpy()[-k:] + b["ask_close"].to_numpy()[-k:]) / 2
            av = atr(mh, ml, mc, p["atr_period"])
            if not math.isfinite(av) or av <= 0:
                continue
            buf = p["sl_atr_mult"] * av
            raw_o = (b["bid_open"].to_numpy()[-2:] + b["ask_open"].to_numpy()[-2:]) / 2
            if direction == 1:
                ref = float(b["ask_close"].to_numpy()[-1])          # [X2] 做多參考入場價取賣價收盤
                stop = d - buf                                      # [S1] 止損在 D 點外側；[S2] D 點價格減 sl_atr_mult×ATR
                risk = ref - stop
            else:
                ref = float(b["bid_close"].to_numpy()[-1])          # [X2] 做空參考入場價取買價收盤
                stop = d + buf                                      # [S2]
                risk = stop - ref
            if risk <= 0:                                           # [X2] 風險距離須為正
                continue
            target = ref + direction * p["rr"] * risk               # [X1] 止盈為止損大小的 rr 倍；[X2] 不取整
            snap = {
                "pattern": float(pat),
                "x": x, "a": a, "b": b_px, "c": c, "d": d,
                "x_r": r(x), "a_r": r(a), "b_r": r(b_px), "c_r": r(c), "d_r": r(d),
                "r_ab": raw[0], "r_bc": raw[1], "r_cd": raw[2], "r_ad": raw[-1],
                "r_ab_r": rnd[0], "r_bc_r": rnd[1], "r_cd_r": rnd[2], "r_ad_r": rnd[-1],
                "o": float(raw_o[-1]), "o_r": o1, "o_prev": float(raw_o[-2]), "o_prev_r": o0,
                "h": float(mh[-1]), "h_r": h1, "h_prev": float(mh[-2]), "h_prev_r": h0,
                "l": float(ml[-1]), "l_r": l1, "l_prev": float(ml[-2]), "l_prev_r": l0,
                "c": float(mc[-1]), "c_r": c1, "c_prev": float(mc[-2]), "c_prev_r": c0,
                "tail": tail_up if direction == 1 else tail_dn, "tail_min_r": tail_min,
                "atr": av, "ref_entry": ref, "risk": risk, "d_idx_from_now": float(size - 1 - d_idx),
            }
            # [E7] 市價開倉，帶止損與止盈，不帶倉位比例；[P1] 倉位沿用平台設定；[S3] 開倉後止損不移動
            return Open("long" if direction == 1 else "short", stop=stop, target=target, indicators=snap)
        return None
