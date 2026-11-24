"""VWAP 支撐阻力共振反轉策略：按 strategies/yt_seqvunanfey_ce11_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr

DEFAULTS = {
    "session_start_hour": 17,
    "session_max_bars": 96,
    "atr_period": 14,
    "zone_atr": 0.5,
    "min_levels": 1,
    "fib_ratio": 0.5,
    "swing_n": 5,
    "sr_lookback": 192,
    "wick_frac": 0.6,
    "sl_buffer": 2,
    "no_entry_minutes": 30,
    "flat_minutes": 15,
}
# 「固定」參數只接受預設值，範圍寫成 (預設, 預設)
RANGES = {
    "session_start_hour": (17, 17),
    "session_max_bars": (96, 96),
    "atr_period": (10, 20),
    "zone_atr": (0.25, 1.0),
    "min_levels": (1, 2),
    "fib_ratio": (0.5, 0.5),
    "swing_n": (3, 8),
    "sr_lookback": (96, 384),
    "wick_frac": (0.5, 0.75),
    "sl_buffer": (1, 5),
    "no_entry_minutes": (30, 120),
    "flat_minutes": (15, 15),
}
INT_PARAMS = ("session_start_hour", "session_max_bars", "atr_period", "min_levels", "swing_n",
              "sr_lookback", "no_entry_minutes", "flat_minutes")

NY_TZ = "America/New_York"
POINT = 0.0001      # 基本信息：1 點 = 0.0001 價格


def swing_points(h: np.ndarray, l: np.ndarray, n: int):
    """[D3] 嚴格高於（低於）左右各 n 根；右側不足 n 根不算。返回窗口內的下標數組。"""
    size = len(h)
    if size < 2 * n + 1:
        empty = np.zeros(0, dtype=np.int64)
        return empty, empty
    ch, cl = h[n:size - n], l[n:size - n]
    up = np.ones(size - 2 * n, dtype=bool)
    dn = np.ones(size - 2 * n, dtype=bool)
    for k in range(1, n + 1):
        up &= (ch > h[n - k:size - n - k]) & (ch > h[n + k:size - n + k])
        dn &= (cl < l[n - k:size - n - k]) & (cl < l[n + k:size - n + k])
    return np.nonzero(up)[0] + n, np.nonzero(dn)[0] + n


class Strategy:
    title = "VWAP 支撐阻力共振反轉"
    param_labels = {
        "session_start_hour": "Session VWAP 起點（紐約時間整點）", "session_max_bars": "時段起點回看根數",
        "atr_period": "ATR 根數", "zone_atr": "共振區間半寬（ATR 倍數）", "min_levels": "共振所需關鍵價位種類數",
        "fib_ratio": "斐波那契回撤比例", "swing_n": "擺動點左右根數", "sr_lookback": "擺動點回看根數",
        "wick_frac": "反轉影線最小比例", "sl_buffer": "止損緩衝（點）",
        "no_entry_minutes": "距重置不開倉分鐘數", "flat_minutes": "距重置強平分鐘數",
    }
    indicator_labels = {
        "close": "信號收盤（中間價，原值）", "close_r": "信號收盤（取整後）",
        "high": "信號最高（中間價，原值）", "high_r": "信號最高（取整後）",
        "low": "信號最低（中間價，原值）", "low_r": "信號最低（取整後）",
        "open_px": "信號開盤（中間價，原值）", "open_px_r": "信號開盤（取整後）",
        "vwap": "Session VWAP（原值）", "vwap_r": "Session VWAP（取整後）",
        "atr": "ATR", "zone_upper": "共振區間上沿（原值）", "zone_upper_r": "共振區間上沿（取整後）",
        "zone_lower": "共振區間下沿（原值）", "zone_lower_r": "共振區間下沿（取整後）",
        "wick": "反轉影線長度（原值）", "wick_r": "反轉影線長度（取整後）",
        "wick_min": "影線下限（原值）", "wick_min_r": "影線下限（取整後）",
        "range": "K 線區間（原值）", "range_r": "K 線區間（取整後）",
        "fib": "斐波那契回撤位（原值）", "fib_r": "斐波那契回撤位（取整後）",
        "n_flip": "落入區間的轉換位個數", "levels": "共振種類數",
        "target": "目標價位（原值）", "target_r": "目標價位（取整後）",
        "m": "距時段重置分鐘數",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_seqvunanfey_ce11_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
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
        # 增量狀態：最近已見 K 線的取整後中間價高/低/收，只由已見數據算出
        self.last_stamp = None
        self.rh = []
        self.rl = []
        self.rc = []

    def sync_cache(self, ctx, b, hi, lo, cl):
        """把新收盤的 K 線的取整後中間價追加到緩存，只處理上次之後新收盤的那幾根。"""
        stamps = b["open_time"].array.asi8
        n = len(stamps)
        if self.last_stamp is None:
            new = n
        else:
            new = int((stamps > self.last_stamp).sum())
        if new > n or len(self.rc) + new < n:
            new = n
            self.rh, self.rl, self.rc = [], [], []
        r = ctx.round_price
        for i in range(n - new, n):
            self.rh.append(r(hi[i]))
            self.rl.append(r(lo[i]))
            self.rc.append(r(cl[i]))
        if len(self.rc) > n:
            self.rh, self.rl, self.rc = self.rh[-n:], self.rl[-n:], self.rc[-n:]
        self.last_stamp = int(stamps[-1])

    def minutes_to_reset(self, ctx):
        """[D9] 判定時刻（信號 K 線收盤）到下一個 session_start_hour 整點的分鐘數。"""
        now = ctx.now
        if now.tzinfo is None:
            now = now.tz_localize("UTC")
        wall = now.tz_convert(NY_TZ).tz_localize(None).to_datetime64()
        day = wall.astype("datetime64[D]")
        reset = day.astype("datetime64[m]") + np.timedelta64(self.params["session_start_hour"], "h")
        if reset < wall:
            reset = reset + np.timedelta64(1, "D")
        return float((reset - wall) / np.timedelta64(1, "m"))

    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price
        m = self.minutes_to_reset(ctx)                              # [D9]

        pos = ctx.position
        if pos is not None:
            if m <= p["flat_minutes"]:                              # [X3] 日內強制平倉
                return Close("日內強制平倉", indicators={"m": m})
            return None                                             # [X2] 無其他規則出場；[S3] 止損不移動
        if not m > p["no_entry_minutes"]:                           # [F3] 不開倉時段
            return None

        need = max(p["session_max_bars"], p["sr_lookback"], p["atr_period"] + 1)
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        op = ((b["bid_open"] + b["ask_open"]) / 2).to_numpy()
        hi = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()
        lo = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()
        cl = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        self.sync_cache(ctx, b, hi, lo, cl)

        # [D1] Session VWAP：信號 K 線所在時段（以開盤時刻判定）內的典型價按 volume 加權
        ot = b["open_time"].tail(p["session_max_bars"])
        if ot.dt.tz is None:
            ot = ot.dt.tz_localize("UTC")
        wall = ot.dt.tz_convert(NY_TZ).dt.tz_localize(None).to_numpy()
        key = (wall - np.timedelta64(p["session_start_hour"], "h")).astype("datetime64[D]")
        k = int((key == key[-1]).sum())
        typ = np.mean([hi[-k:], lo[-k:], cl[-k:]], axis=0)
        vol = b["volume"].to_numpy(dtype=float)[-k:]
        vol_sum = float(vol.sum())
        if not vol_sum > 0:                                         # [D1] volume 之和為 0 不產生信號
            return None
        vwap = float((typ * vol).sum() / vol_sum)
        vwap_r = r(vwap)

        c_r, h_r, l_r = self.rc[-1], self.rh[-1], self.rl[-1]
        o_r = r(op[-1])
        up_side = c_r > vwap_r                                      # [F1] 只做多
        down_side = c_r < vwap_r                                    # [F2] 只做空
        if not (up_side or down_side):
            return None
        is_long = up_side

        # [D7] 反轉 K 線（中間價，比較前取整）
        rng_raw = h_r - l_r
        rng_r = r(rng_raw)
        if not rng_r > 0:
            return None
        if is_long:
            wick_raw = min(o_r, c_r) - l_r                          # 下影線
        else:
            wick_raw = h_r - max(o_r, c_r)                          # 上影線
        wick_r = r(wick_raw)
        wick_min = p["wick_frac"] * rng_r
        wick_min_r = r(wick_min)
        if not wick_r >= wick_min_r:                                # [E3] 順勢反轉 K 線
            return None

        # [D2] ATR
        a = atr(hi, lo, cl, p["atr_period"])
        if not math.isfinite(a):
            return None

        # [D6] 共振區間
        tol = p["zone_atr"] * a
        upper_raw, lower_raw = vwap + tol, vwap - tol
        upper_r, lower_r = r(upper_raw), r(lower_raw)
        if not (h_r >= lower_r and l_r <= upper_r):                 # [E2] 信號 K 線到達共振區間
            return None

        # [D3] 擺動高低點（最近 sr_lookback 根）
        w = p["sr_lookback"]
        rhw, rlw, rcw = np.array(self.rh[-w:]), np.array(self.rl[-w:]), np.array(self.rc[-w:])
        hw, lw = hi[-w:], lo[-w:]
        hi_idx, lo_idx = swing_points(rhw, rlw, p["swing_n"])

        n_flip = 0
        fib_raw = None
        fib_r = None
        fib_in = False
        if is_long:
            # [D4] 阻力轉支撐：擺動高點之後有收盤價高於該價位
            for i in hi_idx:
                lvl = rhw[i]
                if lower_r <= lvl <= upper_r and rcw[i + 1:].max() > lvl:
                    n_flip += 1
            # [D5] 上漲段：最晚的擺動高點與其之前最近的擺動低點
            if len(hi_idx) > 0:
                j = hi_idx[-1]
                earlier = lo_idx[lo_idx < j]
                if len(earlier) > 0:
                    fib_raw = float(hw[j] - p["fib_ratio"] * (hw[j] - lw[earlier[-1]]))
        else:
            # [D4] 支撐轉阻力：擺動低點之後有收盤價低於該價位
            for i in lo_idx:
                lvl = rlw[i]
                if lower_r <= lvl <= upper_r and rcw[i + 1:].min() < lvl:
                    n_flip += 1
            # [D5] 下跌段：最晚的擺動低點與其之前最近的擺動高點
            if len(lo_idx) > 0:
                j = lo_idx[-1]
                earlier = hi_idx[hi_idx < j]
                if len(earlier) > 0:
                    fib_raw = float(lw[j] + p["fib_ratio"] * (hw[earlier[-1]] - lw[j]))
        if fib_raw is not None:
            fib_r = r(fib_raw)
            fib_in = lower_r <= fib_r <= upper_r
        levels = int(n_flip > 0) + int(fib_in)                      # [D6] 共振種類數
        if not levels >= p["min_levels"]:                           # [E1] 必須有共振
            return None

        # [D8] 目標價位
        if is_long:
            cand = hi_idx[rhw[hi_idx] > c_r]
            if len(cand) == 0:                                      # [E5] 沒有目標價位不入場
                return None
            best = cand[np.lexsort((hw[cand], rhw[cand]))[0]]       # 價位最低的一個
            target = float(hw[best])
        else:
            cand = lo_idx[rlw[lo_idx] < c_r]
            if len(cand) == 0:                                      # [E5] 沒有目標價位不入場
                return None
            best = cand[np.lexsort((lw[cand], rlw[cand]))[-1]]      # 價位最高的一個
            target = float(lw[best])

        snap = {
            "close": float(cl[-1]), "close_r": c_r, "high": float(hi[-1]), "high_r": h_r,
            "low": float(lo[-1]), "low_r": l_r, "open_px": float(op[-1]), "open_px_r": o_r,
            "vwap": vwap, "vwap_r": vwap_r, "atr": float(a),
            "zone_upper": float(upper_raw), "zone_upper_r": upper_r,
            "zone_lower": float(lower_raw), "zone_lower_r": lower_r,
            "wick": float(wick_raw), "wick_r": wick_r, "wick_min": float(wick_min), "wick_min_r": wick_min_r,
            "range": float(rng_raw), "range_r": rng_r,
            "fib": fib_raw, "fib_r": fib_r, "n_flip": n_flip, "levels": levels,
            "target": target, "target_r": r(target), "m": m,
        }
        buffer = p["sl_buffer"] * POINT
        # [P1] 開倉指令不帶手數比例：用基礎倉位的全部
        if is_long:
            return Open("long", stop=float(lo[-1]) - buffer, target=target, indicators=snap)    # [E4] [S1] [S2] [X1]
        return Open("short", stop=float(hi[-1]) + buffer, target=target, indicators=snap)       # [E4] [S1] [S2] [X1]
