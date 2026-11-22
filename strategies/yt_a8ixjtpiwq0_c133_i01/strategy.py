"""盤整區間收盤突破與中軸止損：按 strategies/yt_a8ixjtpiwq0_c133_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {"max_box_bars": 48, "min_box_bars": 6, "trend_bars": 24, "trend_min": 15,
            "stop_ratio": 0.5, "rr": 1.5}
RANGES = {"max_box_bars": (24, 96), "min_box_bars": (3, 12), "trend_bars": (12, 48), "trend_min": (10, 40)}
FIXED = ("stop_ratio", "rr")          # 「固定」開關：只接受預設值
POINT = 0.0001                        # 基本信息：1 點 = 0.0001


class Strategy:
    title = "盤整區間收盤突破與中軸止損"
    param_labels = {"max_box_bars": "頂/底部 K 線搜尋根數", "min_box_bars": "盤整至少持續根數",
                    "trend_bars": "趨勢回看根數", "trend_min": "趨勢最小幅度（點）",
                    "stop_ratio": "止損位置占盒子高度比例（固定）", "rr": "止盈距離與止損距離比值（固定）"}
    indicator_labels = {"close": "信號收盤（中間價，原值）", "close_r": "信號收盤（中間價，取整後）",
                        "close_prev": "前一根收盤（中間價，原值）", "close_prev_r": "前一根收盤（中間價，取整後）",
                        "box_high": "盒子上沿 H（原值）", "box_high_r": "盒子上沿 H（取整後）",
                        "box_low": "盒子下沿 L（原值）", "box_low_r": "盒子下沿 L（取整後）",
                        "mid_line": "盒子中軸 M（止損價）", "ref_entry": "參考入場價",
                        "trend_extreme": "趨勢段另一端極值（原值）", "trend_extreme_r": "趨勢段另一端極值（取整後）",
                        "trend_range_r": "趨勢幅度（取整後）", "trend_min_r": "趨勢最小幅度（取整後）",
                        "gap_bars": "頂/底部 K 線與信號 K 線之間的根數"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_a8ixjtpiwq0_c133_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or float(v) != float(DEFAULTS[name]):
                raise ValueError(f"{name} 為固定參數，只接受預設值 {DEFAULTS[name]}，收到 {v!r}")
            p[name] = float(DEFAULTS[name])
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if float(v) != int(v):
                raise ValueError(f"{name} 必須是整數，收到 {v}")
            v = int(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # 增量狀態：最近 need 根已收盤 M5 的中間價（原值與取整後），只由已看到的數據算出
        self.need = p["max_box_bars"] + p["trend_bars"] + 1          # 所需數據：回看根數
        self.last_close_time = None
        self.hi_raw = []
        self.lo_raw = []
        self.cl_raw = []
        self.hi_r = []
        self.lo_r = []
        self.cl_r = []

    def update_history(self, ctx, b):
        """只處理上次判定之後新收盤的 K 線，取整後記進滾動歷史。"""
        n = len(b)
        ct = b["close_time"].to_numpy(dtype="datetime64[ns]")
        if self.last_close_time is None:
            fresh = n
        else:
            fresh = n - int(np.searchsorted(ct, self.last_close_time, side="right"))
        self.last_close_time = ct[-1]
        if fresh <= 0:
            return
        hi = ((b["bid_high"].to_numpy()[-fresh:] + b["ask_high"].to_numpy()[-fresh:]) / 2)
        lo = ((b["bid_low"].to_numpy()[-fresh:] + b["ask_low"].to_numpy()[-fresh:]) / 2)
        cl = ((b["bid_close"].to_numpy()[-fresh:] + b["ask_close"].to_numpy()[-fresh:]) / 2)
        r = ctx.round_price
        if fresh >= self.need:                                     # 新數據已覆蓋整個窗口：整體替換
            self.hi_raw, self.lo_raw, self.cl_raw = [], [], []
            self.hi_r, self.lo_r, self.cl_r = [], [], []
        for x in hi:
            self.hi_raw.append(float(x))
            self.hi_r.append(r(float(x)))
        for x in lo:
            self.lo_raw.append(float(x))
            self.lo_r.append(r(float(x)))
        for x in cl:
            self.cl_raw.append(float(x))
            self.cl_r.append(r(float(x)))
        excess = len(self.hi_r) - self.need
        if excess > 0:
            for lst in (self.hi_raw, self.lo_raw, self.cl_raw, self.hi_r, self.lo_r, self.cl_r):
                del lst[:excess]

    def on_bar(self, ctx):
        p = self.params
        need = self.need
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:                                          # 數據不足不判斷
            return None
        self.update_history(ctx, b)
        if len(self.hi_r) < need:
            return None
        if ctx.position is not None or ctx.order is not None:      # [X2] 引擎同時只持一筆倉；持倉中只等止損/止盈
            return None

        r = ctx.round_price
        n = need
        t = n - 1                                                  # [D1] 信號 K 線（第 t 根）
        mb, nb, tb = p["max_box_bars"], p["min_box_bars"], p["trend_bars"]
        hi_r = np.array(self.hi_r)
        lo_r = np.array(self.lo_r)
        c_now, c_prev = self.cl_r[t], self.cl_r[t - 1]             # [D1] 中間收盤價（取整後）
        c_now_raw, c_prev_raw = self.cl_raw[t], self.cl_raw[t - 1]
        trend_min_px = r(p["trend_min"] * POINT)                   # [D2] 點換價格差

        # [D2][E1] 上升盤整盒
        w = hi_r[t - mb:t]                                         # [D2] 甲：第 t-max_box_bars 至 t-1 根
        top = t - mb + (len(w) - 1 - int(np.argmax(w[::-1])))      # [D2] 甲：中間最高價最大，並列取最晚
        long_box = None
        gap = t - top - 1
        if gap >= nb:                                              # [D2] 乙
            seg_lo = lo_r[top - tb:top + 1]
            seg_hi = hi_r[top - tb:top + 1]
            span = r(hi_r[top] - float(seg_lo.min()))
            if hi_r[top] >= float(seg_hi.max()) and span >= trend_min_px:   # [D2] 丙
                h_raw = self.hi_raw[top]                           # [D2] 甲：H
                lows_after = self.lo_raw[top + 1:t]
                l_raw = min(lows_after)                            # [D2] 丁：L
                l_r = r(l_raw)
                m = l_raw + p["stop_ratio"] * (h_raw - l_raw)      # [D2] 戊：中軸 M
                long_box = (h_raw, float(hi_r[top]), l_raw, l_r, m, float(seg_lo.min()), span)
        if long_box is not None:                                   # [E1]
            h_raw, h_r, l_raw, l_r, m, extreme, span = long_box
            if c_now > h_r:                                        # [E3] 中間收盤價高於 H，相等不算；[F1] 收盤在盒外
                ref = float(b["ask_close"].iloc[-1])               # [D4] 做多參考入場價：賣價收盤價
                snap = {"close": c_now_raw, "close_r": c_now, "close_prev": c_prev_raw, "close_prev_r": c_prev,
                        "box_high": h_raw, "box_high_r": h_r, "box_low": l_raw, "box_low_r": l_r,
                        "mid_line": m, "ref_entry": ref, "trend_extreme": extreme,
                        "trend_extreme_r": r(extreme), "trend_range_r": span, "trend_min_r": trend_min_px,
                        "gap_bars": gap}
                # [S1] 止損在中軸 M（不取整）；[X1] 止盈 = 參考入場價 + rr × (參考入場價 − M)（不取整）；[S2] 止損不移動
                # [P1] 開倉不縮小倉位（size_factor 預設 1）
                return Open("long", stop=m, target=ref + p["rr"] * (ref - m), indicators=snap)

        # [D3][E2] 下降盤整盒
        w = lo_r[t - mb:t]                                         # [D3] 甲
        bot = t - mb + (len(w) - 1 - int(np.argmin(w[::-1])))      # [D3] 甲：中間最低價最小，並列取最晚
        gap = t - bot - 1
        if gap >= nb:                                              # [D3] 乙
            seg_lo = lo_r[bot - tb:bot + 1]
            seg_hi = hi_r[bot - tb:bot + 1]
            span = r(float(seg_hi.max()) - lo_r[bot])
            if lo_r[bot] <= float(seg_lo.min()) and span >= trend_min_px:   # [D3] 丙
                l_raw = self.lo_raw[bot]                           # [D3] 甲：L
                highs_after = self.hi_raw[bot + 1:t]
                h_raw = max(highs_after)                           # [D3] 丁：H
                h_r = r(h_raw)
                m = h_raw - p["stop_ratio"] * (h_raw - l_raw)      # [D3] 戊：中軸 M
                l_r = float(lo_r[bot])
                if c_now < l_r:                                    # [E4] 中間收盤價低於 L，相等不算；[F1] 收盤在盒外；[E2]
                    ref = float(b["bid_close"].iloc[-1])           # [D4] 做空參考入場價：買價收盤價
                    extreme = float(seg_hi.max())
                    snap = {"close": c_now_raw, "close_r": c_now, "close_prev": c_prev_raw,
                            "close_prev_r": c_prev, "box_high": h_raw, "box_high_r": h_r,
                            "box_low": l_raw, "box_low_r": l_r, "mid_line": m, "ref_entry": ref,
                            "trend_extreme": extreme, "trend_extreme_r": r(extreme),
                            "trend_range_r": span, "trend_min_r": trend_min_px, "gap_bars": gap}
                    # [S1] 止損在中軸 M；[X1] 止盈 = 參考入場價 − rr × (M − 參考入場價)；[S2] 止損不移動
                    return Open("short", stop=m, target=ref - p["rr"] * (m - ref), indicators=snap)
        return None
