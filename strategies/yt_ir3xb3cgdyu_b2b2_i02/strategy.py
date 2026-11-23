"""五腿 5-0 諧波形態：BC 腿 50% 回撤與 B 點供需區共振順勢入場。
按 strategies/yt_ir3xb3cgdyu_b2b2_i02/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {
    "pivot_n": 3, "scan_bars": 300,
    "ab_xa_min": 1.13, "ab_xa_max": 1.618, "bc_ab_min": 1.618, "bc_ab_max": 2.24,
    "cd_target": 0.5, "cd_min": 0.47, "cd_max": 0.55,
    "zone_bars": 2, "zone_tol": 30, "pin_frac": 0.6, "sl_buffer": 5, "rr_ratio": 3,
}
# 允許範圍；「固定」參數的上下限都等於預設值，只接受預設值
RANGES = {
    "pivot_n": (2, 5), "scan_bars": (200, 500),
    "ab_xa_min": (1.13, 1.13), "ab_xa_max": (1.618, 1.618), "bc_ab_min": (1.618, 1.618), "bc_ab_max": (2.24, 2.24),
    "cd_target": (0.5, 0.5), "cd_min": (0.45, 0.50), "cd_max": (0.50, 0.60),
    "zone_bars": (0, 3), "zone_tol": (0, 60), "pin_frac": (0.5, 0.7), "sl_buffer": (0, 10), "rr_ratio": (3, 5),
}
INT_PARAMS = ("pivot_n", "scan_bars", "zone_bars")
PIP = 0.0001            # 基本信息：1 點等於 0.0001
FIELDS = ("open", "high", "low", "close")
LEGS = "0XABC"          # 五個點的順序：0、X、A、B、C


class Strategy:
    title = "五腿 5-0 諧波形態"
    param_labels = {
        "pivot_n": "分型左右各比較根數", "scan_bars": "掃描根數",
        "ab_xa_min": "AB/XA 下限", "ab_xa_max": "AB/XA 上限",
        "bc_ab_min": "BC/AB 下限", "bc_ab_max": "BC/AB 上限",
        "cd_target": "CD 回撤 BC 目標比例", "cd_min": "回撤比下限", "cd_max": "回撤比上限",
        "zone_bars": "供需區兩側根數", "zone_tol": "供需區擴展（點）", "pin_frac": "Pin Bar 影線最低比例",
        "sl_buffer": "止損緩衝（點）", "rr_ratio": "止盈倍數",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_ir3xb3cgdyu_b2b2_i02 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, rng in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not rng[0] <= v <= rng[1]:
                raise ValueError(f"{name}={v} 不在允許範圍 {rng[0]}–{rng[1]} 內")
            p[name] = v
        if p["cd_min"] > p["cd_max"]:
            raise ValueError("須 cd_min ≤ cd_max")
        self.params = p
        # 增量狀態：只由已看到的 H4 K 線算出
        self.need = p["scan_bars"] + p["pivot_n"]
        self.last_open = None                     # 已收進緩衝的最後一根 K 線的開盤時刻
        self.times = []                           # 緩衝內每根 K 線的開盤時刻
        self.raw = {f: np.zeros(0) for f in FIELDS}   # 中間價原值
        self.rnd = {f: np.zeros(0) for f in FIELDS}   # 中間價取整後

    def collect_new(self, ctx, b):
        """把窗口裡上次判定之後新收盤的 K 線並入緩衝（中間價原值與取整值）。"""
        times = b["open_time"].to_numpy()
        n_all = len(times)
        k = 0
        if self.last_open is None:
            k = n_all
        else:
            while k < n_all and times[n_all - 1 - k] > self.last_open:
                k += 1
        if k == 0:
            return
        for f in FIELDS:
            new = (b[f"bid_{f}"].to_numpy()[-k:] + b[f"ask_{f}"].to_numpy()[-k:]) / 2
            new_r = np.array([ctx.round_price(float(v)) for v in new])
            if k == n_all:
                self.raw[f], self.rnd[f] = new, new_r
            else:
                self.raw[f] = np.concatenate((self.raw[f], new))[-self.need:]
                self.rnd[f] = np.concatenate((self.rnd[f], new_r))[-self.need:]
        if k == n_all:
            self.times = list(times[-k:])
        else:
            self.times = (self.times + list(times[-k:]))[-self.need:]
        self.last_open = times[-1]

    def pivot_sequence(self):
        """[D1] 分型；[D2] 合併連續同類後的高低交替序列，元素 (索引, 1 高點 / -1 低點)。"""
        n = self.params["pivot_n"]
        h, l = self.rnd["high"], self.rnd["low"]
        total = len(h)
        hc, lc = h[n:total - n], l[n:total - n]
        is_h = np.ones(len(hc), dtype=bool)
        is_l = np.ones(len(lc), dtype=bool)
        for k in range(1, n + 1):
            is_h &= (hc > h[n - k:total - n - k]) & (hc >= h[n + k:total - n + k])      # [D1]
            is_l &= (lc < l[n - k:total - n - k]) & (lc <= l[n + k:total - n + k])      # [D1]
        both = is_h & is_l                                                              # [D1] 兩種都滿足則都不取
        is_h &= ~both
        is_l &= ~both
        cand = sorted([(int(i) + n, 1) for i in np.nonzero(is_h)[0]]
                      + [(int(i) + n, -1) for i in np.nonzero(is_l)[0]])
        seq = []
        for i, kind in cand:                                                            # [D2]
            if seq and seq[-1][1] == kind:
                j = seq[-1][0]
                if (kind == 1 and h[i] > h[j]) or (kind == -1 and l[i] < l[j]):         # [D2] 保留更極端，相等保留較早
                    seq[-1] = (i, kind)
            else:
                seq.append((i, kind))
        return seq

    def candle_confirm(self, r, d):
        """[D5] 確認 K 線（當前一根與前一根，中間價取整值）。d=1 看漲，d=-1 看跌。"""
        o, h, l, c = (self.rnd[f] for f in FIELDS)
        r_now = h[-1] - l[-1]
        if d == 1:
            engulf = (c[-2] < o[-2] and c[-1] > o[-1] and c[-1] > o[-2] and o[-1] < c[-2])        # [D5] 看漲吞沒
            wick = min(o[-1], c[-1]) - l[-1]
        else:
            engulf = (c[-2] > o[-2] and c[-1] < o[-1] and c[-1] < o[-2] and o[-1] > c[-2])        # [D5] 看跌吞沒
            wick = h[-1] - max(o[-1], c[-1])
        pin = bool(r_now > 0 and r(wick) >= r(self.params["pin_frac"] * r_now))                    # [D5] Pin Bar
        return bool(engulf), pin

    def check_side(self, ctx, b, seq, d):
        """檢查一個方向（d=1 看漲 E1，d=-1 看跌 E2）；成立返回 (Open 指令)，否則 None。"""
        p = self.params
        r = ctx.round_price
        # [D2] 取 C 與其前四點
        k = len(seq) - 1
        if seq[k][1] != d:
            k -= 1
        if k < len(LEGS) - 1:
            return None
        zero, x, a, bb, c = seq[:k + 1][-len(LEGS):]
        h, l = self.rnd["high"], self.rnd["low"]
        ph, pl = (h, l) if d == 1 else (l, h)          # ph：與 C 同類的價；pl：與 B 同類的價
        rph, rpl = (self.raw["high"], self.raw["low"]) if d == 1 else (self.raw["low"], self.raw["high"])
        px, pa, pb, pc = pl[x[0]], ph[a[0]], pl[bb[0]], ph[c[0]]     # [E1] [E2] 各點取整價
        xa, ab, bc = d * (pa - px), d * (pa - pb), d * (pc - pb)
        if xa <= 0 or ab <= 0:                                        # [E1] [E2] 腿長取正，B 越過 X 的方向
            return None
        ab_xa, bc_ab = ab / xa, bc / ab
        if not (p["ab_xa_min"] <= ab_xa <= p["ab_xa_max"]):           # [E1] [E2]
            return None
        if not (p["bc_ab_min"] <= bc_ab <= p["bc_ab_max"]):           # [E1] [E2]
            return None
        # [D3] D 點與回撤比
        after_c = slice(c[0] + 1, None)
        dpx = pl[after_c].min() if d == 1 else pl[after_c].max()
        retr = d * (pc - dpx) / bc
        # [E3] 回撤位 L50
        l50_raw = pc - d * p["cd_target"] * bc
        l50 = r(l50_raw)
        # [E4] 回撤比容差、C 之後不越過 C、當前這根碰到回撤帶
        if not (p["cd_min"] <= retr <= p["cd_max"]):
            return None
        far = ph[after_c].max() if d == 1 else ph[after_c].min()
        if not d * (pc - far) >= 0:
            return None
        band_raw = pc - d * p["cd_min"] * bc
        band = r(band_raw)
        if not d * (band - pl[-1]) >= 0:
            return None
        # [D4] B 點供需區
        zb = p["zone_bars"]
        lo_i, hi_i = max(0, bb[0] - zb), min(bb[0] + zb, c[0] - 1)
        zone_low = float(l[lo_i:hi_i + 1].min())
        zone_high = float(h[lo_i:hi_i + 1].max())
        tol = p["zone_tol"] * PIP
        zone_lo_e, zone_hi_e = r(zone_low - tol), r(zone_high + tol)
        # [E5] L50 落在擴展後的區間內
        if not (zone_lo_e <= l50 <= zone_hi_e):
            return None
        # [E6] [E7] [E8] 價格進入反轉區後須有確認 K 線
        engulf, pin = self.candle_confirm(r, d)
        if not (engulf or pin):
            return None
        # [F1] 同一形態只交易一次
        c_open = self.times[c[0]]
        direction = "long" if d == 1 else "short"
        for t in ctx.closed_trades:
            if t.direction == direction and t.entry_time > c_open:
                return None
        # [S1] 結構外沿（D4 取未擴展區間）
        edge = zone_low if d == 1 else zone_high
        outer = min(dpx, edge) if d == 1 else max(dpx, edge)
        # [S2] 止損 = 外沿之外加緩衝，不取整
        stop = outer - d * p["sl_buffer"] * PIP
        # [X2] 參考價：做多賣價收盤，做空買價收盤
        ref = float(b["ask_close"].to_numpy()[-1]) if d == 1 else float(b["bid_close"].to_numpy()[-1])
        dist = d * (ref - stop)
        if dist <= 0:                                                 # [X1] 止損須在參考價虧損一側
            return None
        target = ref + d * p["rr_ratio"] * dist                       # [X1]
        o_r, h_r, l_r, c_r = (self.rnd[f] for f in FIELDS)
        o_w, h_w, l_w, c_w = (self.raw[f] for f in FIELDS)
        snap = {
            "open": float(o_w[-1]), "high": float(h_w[-1]), "low": float(l_w[-1]), "close": float(c_w[-1]),
            "open_r": float(o_r[-1]), "high_r": float(h_r[-1]), "low_r": float(l_r[-1]), "close_r": float(c_r[-1]),
            "open_prev": float(o_w[-2]), "high_prev": float(h_w[-2]), "low_prev": float(l_w[-2]),
            "close_prev": float(c_w[-2]),
            "open_prev_r": float(o_r[-2]), "high_prev_r": float(h_r[-2]), "low_prev_r": float(l_r[-2]),
            "close_prev_r": float(c_r[-2]),
            "p0_r": float(ph[zero[0]]),
            "x": float(rpl[x[0]]), "x_r": float(px), "a": float(rph[a[0]]), "a_r": float(pa),
            "b": float(rpl[bb[0]]), "b_r": float(pb), "c": float(rph[c[0]]), "c_r": float(pc),
            "d_r": float(dpx), "ab_xa": float(ab_xa), "bc_ab": float(bc_ab), "retrace": float(retr),
            "l50": float(l50_raw), "l50_r": float(l50), "band": float(band_raw), "band_r": float(band),
            "zone_low": zone_low, "zone_high": zone_high,
            "zone_low_ext_r": float(zone_lo_e), "zone_high_ext_r": float(zone_hi_e),
            "wick_frac": float(p["pin_frac"]), "engulf": bool(engulf), "pin": bool(pin),
            "outer": float(outer), "ref": ref,
        }
        return Open(direction, stop=stop, target=target, indicators=snap)    # [E9] [P1] 不帶倉位比例

    def on_bar(self, ctx):
        b = ctx.bars(ctx.timeframe, self.need)
        if len(b) < self.need:
            return None
        self.collect_new(ctx, b)
        if len(self.times) < self.need:
            return None
        # [E9] 空倉且無掛單才入場
        if ctx.position is not None or ctx.order is not None:
            return None
        seq = self.pivot_sequence()
        if len(seq) < 2:
            return None
        for d in (1, -1):                                              # 先看漲 [E1]，再看跌 [E2]
            cmd = self.check_side(ctx, b, seq, d)
            if cmd is not None:
                return cmd
        return None
