"""VWAP 均價線回撤反轉策略：按 strategies/yt_z9y8x7w6v5u_5c8c_i01/規則單.md 實現，規則編號見註釋。

增量寫法：每次判定只處理上次判定之後新收盤的 M5 K 線，VWAP 累計、ATR 真實波幅、
推動方向與首次觸及都記在策略對象自己的屬性裡。
"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {"anchor_hour": 17, "atr_period": 14, "push_atr_mult": 3.0, "touch_band": 5,
            "pin_wick_ratio": 0.6, "stop_buffer": 1, "tp_rr": 2.0}
RANGES = {"atr_period": (7, 30), "push_atr_mult": (2.0, 5.0), "touch_band": (0, 10),
          "pin_wick_ratio": (0.5, 0.8), "stop_buffer": (0, 3), "tp_rr": (2.0, 3.0)}
FIXED = ("anchor_hour",)                    # 「固定」開關只接受預設值

POINT = 0.0001                             # 點：1 點 = 0.0001（規則單「基本信息」）
WINDOW_BARS = 300                          # 所需數據：300 根覆蓋最長 25 小時的一個 VWAP 日
NY_TZ = "America/New_York"                 # D1：以紐約時間 anchor_hour 為每日起點


class Strategy:
    title = "VWAP 均價線回撤反轉"
    param_labels = {"anchor_hour": "VWAP 每日起點（紐約時間鐘點，固定）", "atr_period": "ATR 根數",
                    "push_atr_mult": "推動門檻（ATR 倍數）", "touch_band": "觸及 VWAP 容差（點）",
                    "pin_wick_ratio": "Pin Bar 影線佔振幅最低比例", "stop_buffer": "止損外放（點）",
                    "tp_rr": "止盈風險回報比"}
    indicator_labels = {"close": "信號收盤（中間價，原值）", "close_r": "信號收盤（取整後）",
                        "vwap": "VWAP（當前一根，原值）", "vwap_r": "VWAP（當前一根，取整後）",
                        "vwap_prev": "VWAP（前一根，原值）", "vwap_prev_r": "VWAP（前一根，取整後）",
                        "close_prev": "前一根收盤（中間價，原值）", "close_prev_r": "前一根收盤（取整後）",
                        "atr": "ATR（原值）", "atr_r": "ATR（取整後）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_z9y8x7w6v5u_5c8c_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:
            v = p[name]
            if isinstance(v, bool) or v != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定項，只接受 {DEFAULTS[name]}，收到 {v!r}")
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
        # ---- 增量狀態（每次回測從這裡的初值開始）----
        self.last_close_time = None      # 已處理的最後一根 K 線收盤時間
        self.bar_no = 0                  # 已處理的 K 線序號
        self.day_key = None              # 當前 VWAP 日
        self.cum_pv = 0.0                # D1 當日（典型價 × volume）累計
        self.cum_v = 0.0                 # D1 當日 volume 累計
        self.prev_close = None           # 前一根中間價收盤（真實波幅用）
        self.tr_hist = []                # 最近 atr_period 根真實波幅
        self.push_dir = 0                # D4 的推動方向：1 向上，-1 向下，0 沒有
        self.touch_no = None             # D4 的首次觸及 K 線 T 的序號
        self.push_info = (0.0, 0.0, 0.0)  # 推動 K 線 j* 的 (收盤取整, VWAP 取整, 門檻取整)
        self.prev_bar = None             # 前一根 K 線：(中間開, 中間收, 買價最低, 賣價最高, vwap, vwap_r)

    def on_bar(self, ctx):
        p = self.params
        need = WINDOW_BARS + p["atr_period"] + 1
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:                                              # 數據不足不判斷
            return None
        ct = b["close_time"]
        if self.last_close_time is None:
            n_new = len(b)
        else:
            n_new = int((ct > self.last_close_time).sum())
        if n_new == 0:
            return None
        self.last_close_time = ct.iloc[-1]
        t = b.iloc[-n_new:]
        cols = {k: t[k].to_numpy(dtype=float) for k in
                ("bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close",
                 "volume")}
        o = (cols["bid_open"] + cols["ask_open"]) / 2                  # 中間價
        h = (cols["bid_high"] + cols["ask_high"]) / 2
        lo = (cols["bid_low"] + cols["ask_low"]) / 2
        c = (cols["bid_close"] + cols["ask_close"]) / 2
        typ = np.mean([h, lo, c], axis=0)                              # [D1] 典型價
        times = t["open_time"].tolist()
        last = n_new - 1
        out = None
        for i in range(n_new):
            res = self.step(ctx, times[i], float(o[i]), float(h[i]), float(lo[i]), float(c[i]),
                            float(typ[i]), float(cols["volume"][i]), float(cols["bid_low"][i]),
                            float(cols["ask_high"][i]), float(cols["bid_close"][i]), float(cols["ask_close"][i]),
                            i == last)
            if i == last:
                out = res
        return out

    def step(self, ctx, open_time, o, h, lo, c, typ, vol, bid_low, ask_high, bid_close, ask_close, is_last):
        p = self.params
        r = ctx.round_price
        point = POINT

        # ---- [D1] VWAP 日起點：紐約時間 anchor_hour 點整（含該時刻開盤的 K 線）----
        if open_time.tzinfo is None:
            open_time = open_time.tz_localize("UTC")
        local = open_time.tz_convert(NY_TZ)
        day = local.toordinal() + (1 if local.hour >= p["anchor_hour"] else 0)
        if day != self.day_key:
            self.day_key = day
            self.cum_pv = 0.0
            self.cum_v = 0.0
            self.push_dir = 0                                          # [D4] 推動只在同一天找
            self.touch_no = None
        self.bar_no += 1
        self.cum_pv += typ * vol                                       # [D1]
        self.cum_v += vol
        vwap = self.cum_pv / self.cum_v if self.cum_v > 0 else None    # [D1] [F2]
        vwap_r = r(vwap) if vwap is not None else None

        # ---- [D2] ATR：最近 atr_period 根真實波幅的簡單平均（可用到起點之前的 K 線）----
        if self.prev_close is not None:
            tr = max(h - lo, abs(h - self.prev_close), abs(lo - self.prev_close))
            self.tr_hist.append(tr)
            if len(self.tr_hist) > p["atr_period"]:
                del self.tr_hist[0]
        self.prev_close = c
        atr_v = sum(self.tr_hist) / len(self.tr_hist) if len(self.tr_hist) == p["atr_period"] else None
        atr_r = r(atr_v) if atr_v is not None else None

        c_r = r(c)
        o_r, h_r, lo_r = r(o), r(h), r(lo)

        # ---- [D4] 首次觸及：j* 之後（不含 j*，含 c）第一根滿足觸及的 K 線 ----
        band = p["touch_band"] * point
        if self.push_dir != 0 and self.touch_no is None and vwap_r is not None:
            if self.push_dir == 1:
                touched = lo_r <= r(vwap_r + band)                     # [D4] 向上推動：低點回到 VWAP 區域
            else:
                touched = h_r >= r(vwap_r - band)                      # [D4] 向下推動：高點回到 VWAP 區域
            if touched:
                self.touch_no = self.bar_no

        out = None
        if is_last:
            out = self.signal(ctx, o, h, lo, c, o_r, h_r, lo_r, c_r, vwap, vwap_r, atr_v, atr_r,
                              bid_low, ask_high, bid_close, ask_close)

        # ---- [D3] 當前 K 線若是推動 K 線，成為新的 j*（只影響之後的 K 線）----
        if vwap_r is not None and atr_r is not None:
            thr = r(p["push_atr_mult"] * atr_r)
            diff = r(c_r - vwap_r)
            if diff >= thr:                                            # [D3] 向上推動
                self.push_dir = 1
                self.touch_no = None
                self.push_info = (c_r, vwap_r, thr)
            elif r(vwap_r - c_r) >= thr:                               # [D3] 向下推動
                self.push_dir = -1
                self.touch_no = None
                self.push_info = (c_r, vwap_r, thr)

        self.prev_bar = {"open": o, "close": c, "bid_low": bid_low, "ask_high": ask_high,
                         "vwap": vwap, "vwap_r": vwap_r}
        return out

    def signal(self, ctx, o, h, lo, c, o_r, h_r, lo_r, c_r, vwap, vwap_r, atr_v, atr_r,
               bid_low, ask_high, bid_close, ask_close):
        p = self.params
        r = ctx.round_price
        point = POINT
        pv = self.prev_bar

        # [E3] T 存在，且 c 就是 T 或 T 的下一根
        if self.touch_no is None or self.bar_no - self.touch_no not in (0, 1):
            return None
        if self.push_dir == 0:
            return None
        # [F2] 累計 volume 為 0 時 VWAP 無定義
        if vwap_r is None:
            return None
        long_side = self.push_dir == 1                                 # [E1] 向上推動 → 做多
        short_side = self.push_dir == -1                               # [E2] 向下推動 → 做空
        # [F1] 做多要求收盤高於 VWAP，做空要求收盤低於 VWAP（相等不成立）
        if long_side and not c_r > vwap_r:
            return None
        if short_side and not c_r < vwap_r:
            return None

        # [D5] Pin Bar（K 線 c 的中間價）
        rng = r(h_r - lo_r)
        pin = False
        if rng > 0:
            need_wick = r(p["pin_wick_ratio"] * rng)
            if long_side:
                wick = r(min(o_r, c_r) - lo_r)
            else:
                wick = r(h_r - max(o_r, c_r))
            pin = wick >= need_wick
        # [D6] 吞沒形態（c 與前一根，取整後比較）
        engulf = False
        if pv is not None:
            po_r, pc_r = r(pv["open"]), r(pv["close"])
            if long_side:                                              # [E4] 看漲吞沒
                engulf = pc_r < po_r and c_r > o_r and o_r <= pc_r and c_r >= po_r
            else:                                                      # [E5] 看跌吞沒
                engulf = pc_r > po_r and c_r < o_r and o_r >= pc_r and c_r <= po_r
        if not (pin or engulf):                                        # [E4] [E5]
            return None

        # [D7] [S1] [S2] 拒絕 K 線極值與止損
        buf = p["stop_buffer"] * point
        if long_side:
            extreme = bid_low if (pin or pv is None) else min(bid_low, pv["bid_low"])      # [D7]
            stop = extreme - buf                                       # [S2] 做多
            ref = ask_close                                            # [X1] 參考入場價
            target = ref + p["tp_rr"] * (ref - stop)                   # [X1]
            direction = "long"
        else:
            extreme = ask_high if (pin or pv is None) else max(ask_high, pv["ask_high"])    # [D7]
            stop = extreme + buf                                       # [S2] 做空
            ref = bid_close                                            # [X1] 參考入場價
            target = ref - p["tp_rr"] * (stop - ref)                   # [X1]
            direction = "short"

        # 快照：判定實際比較的數（當前一根與前一根，原值與取整後）
        snap = {"close": c, "close_r": c_r, "open": o, "open_r": o_r, "high": h, "high_r": h_r, "low": lo,
                "low_r": lo_r, "vwap": vwap, "vwap_r": vwap_r,
                "close_prev": pv["close"] if pv else None, "close_prev_r": r(pv["close"]) if pv else None,
                "open_prev": pv["open"] if pv else None, "open_prev_r": r(pv["open"]) if pv else None,
                "vwap_prev": pv["vwap"] if pv else None, "vwap_prev_r": pv["vwap_r"] if pv else None,
                "atr": atr_v, "atr_r": atr_r, "push_dir": self.push_dir,
                "push_close_r": self.push_info[0], "push_vwap_r": self.push_info[1],
                "push_thr_r": self.push_info[2], "bars_since_touch": self.bar_no - self.touch_no,
                "range_r": rng, "pin": pin, "engulf": engulf, "extreme": extreme, "ref_entry": ref}
        # [E6] 在 K 線 c 收盤時發市價開倉指令，帶止損與止盈；[P1] 不帶手數，不設 size_factor
        # [S3] 持倉期間止損不移動；[X2] 除止損與止盈外沒有其他出場（本策略不發 Modify / Close）
        return Open(direction, stop=stop, target=target, indicators=snap)
