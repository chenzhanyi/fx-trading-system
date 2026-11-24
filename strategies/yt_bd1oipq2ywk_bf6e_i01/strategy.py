"""順勢回踩多次雙向測試主結構位加長影線拒絕K線波段策略：按規則單實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Modify, Open
from fx.indicators import atr

DEFAULTS = {"atr_period": 14, "fractal_n": 2, "lookback": 150, "zone_width": 0.5, "min_tests": 3,
            "min_each": 1, "wick_ratio": 2, "wick_min_atr": 0.5, "stop_atr": 1, "tp_r": 1.5, "be_frac": 0.8}
RANGES = {"atr_period": (10, 30), "fractal_n": (1, 3), "lookback": (100, 300), "zone_width": (0.25, 1),
          "min_tests": (2, 5), "min_each": (1, 1), "wick_ratio": (1, 3), "wick_min_atr": (0.25, 1),
          "stop_atr": (1, 2), "tp_r": (1, 3), "be_frac": (0.6, 0.9)}
INT_PARAMS = ("atr_period", "fractal_n", "lookback", "min_tests", "min_each")


class Strategy:
    title = "順勢回踩多次雙向測試主結構位加長影線拒絕K線波段策略"
    param_labels = {"atr_period": "ATR 根數", "fractal_n": "分型左右各比較根數", "lookback": "分型回看根數",
                    "zone_width": "結構位群帶寬（ATR 倍數）", "min_tests": "結構位群最少極值個數",
                    "min_each": "結構位群分型高低各自最少個數（固定）", "wick_ratio": "影線至少是實體的幾倍",
                    "wick_min_atr": "影線至少是 ATR 的幾倍", "stop_atr": "止損外推（ATR 倍數）",
                    "tp_r": "止盈距離（R 倍數）", "be_frac": "保本觸發（止盈距離比例）"}
    indicator_labels = {"atr": "ATR", "open": "當前一根開盤（中間價，原值）", "open_r": "當前一根開盤（取整後）",
                        "high": "當前一根最高（中間價，原值）", "high_r": "當前一根最高（取整後）",
                        "low": "當前一根最低（中間價，原值）", "low_r": "當前一根最低（取整後）",
                        "close": "當前一根收盤（中間價，原值）", "close_r": "當前一根收盤（取整後）",
                        "high_prev": "前一根最高（原值）", "high_prev_r": "前一根最高（取整後）",
                        "low_prev": "前一根最低（原值）", "low_prev_r": "前一根最低（取整後）",
                        "close_prev": "前一根收盤（原值）", "close_prev_r": "前一根收盤（取整後）",
                        "h1": "最近分型高（原值）", "h1_r": "最近分型高（取整後）",
                        "h0": "前一分型高（原值）", "h0_r": "前一分型高（取整後）",
                        "l1": "最近分型低（原值）", "l1_r": "最近分型低（取整後）",
                        "l0": "前一分型低（原值）", "l0_r": "前一分型低（取整後）",
                        "zone_low": "入場結構位下沿（取整後）", "zone_high": "入場結構位上沿（取整後）",
                        "zone_n": "入場結構位群極值個數", "zone_n_high": "群內分型高個數", "zone_n_low": "群內分型低個數",
                        "band": "帶寬 w（原值）", "band_r": "帶寬 w（取整後）",
                        "zone_low_ext_r": "下沿減 w（取整後）", "zone_high_ext_r": "上沿加 w（取整後）",
                        "wick": "觸發影線長度（取整後）", "wick_min_r": "影線下限 wick_ratio×實體（取整後）",
                        "wick_atr_r": "影線下限 wick_min_atr×ATR（取整後）", "body_r": "實體（取整後）",
                        "ref_entry": "參考進場價", "risk": "風險距離 R"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"本策略沒有參數 {sorted(unknown)}")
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
        if p["min_each"] != DEFAULTS["min_each"]:                    # 固定開關只接受預設值
            raise ValueError("min_each 是固定參數，只接受預設值")
        self.params = p
        self.rcache = {}            # 原值 → 取整值（純函數緩存）
        self.ref_dir = None         # 最近一次開倉信號的方向
        self.ref_price = None       # [D7] 參考進場價
        self.ref_risk = None        # [D7] 風險距離 R
        self.be_done = False        # [S4] 是否已移保本
        self.be_last = None         # [S4] 已處理到的最後一根 K 線收盤時刻
        self.be_ext = None          # [S4] 持倉以來最高買價高點（多）／最低賣價低點（空）

    def round_arr(self, ctx, arr):
        out = np.empty(len(arr))
        cache = self.rcache
        for j, v in enumerate(arr.tolist()):
            r = cache.get(v)
            if r is None:
                r = ctx.round_price(v)
                cache[v] = r
            out[j] = r
        return out

    def on_bar(self, ctx):
        p = self.params
        fn = p["fractal_n"]
        need = p["lookback"] + fn + p["atr_period"]                  # 所需數據
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        r = ctx.round_price
        pos = ctx.position
        if pos is not None:
            return self.manage(ctx, b, pos)                          # [S3] [S4] [E7] 持倉中不開新倉
        if ctx.order is not None:                                    # [E7] 不使用掛單
            return None

        mid = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("open", "high", "low", "close")}
        hi, lo, op, cl = mid["high"], mid["low"], mid["open"], mid["close"]
        n = len(cl)
        a = atr(hi, lo, cl, p["atr_period"])                         # [D1]
        if not math.isfinite(a) or a <= 0:
            return None
        band = p["zone_width"] * a                                   # [D6] w

        # [D2] 分型極值：窗口為最近 lookback 根，右側 fractal_n 根都已收盤才確認，比較前取整
        rh, rl = self.round_arr(ctx, hi), self.round_arr(ctx, lo)
        idx = np.arange(n - p["lookback"], n - fn)
        fh = np.ones(len(idx), dtype=bool)
        fl = np.ones(len(idx), dtype=bool)
        for k in range(1, fn + 1):
            fh &= (rh[idx] > rh[idx - k]) & (rh[idx] > rh[idx + k])
            fl &= (rl[idx] < rl[idx - k]) & (rl[idx] < rl[idx + k])
        hi_idx, lo_idx = idx[fh], idx[fl]
        if len(hi_idx) < 2 or len(lo_idx) < 2:                       # [D4] 不足兩個則結構不成立
            return None
        h1, h0 = rh[hi_idx[-1]], rh[hi_idx[-2]]
        l1, l0 = rl[lo_idx[-1]], rl[lo_idx[-2]]
        up = h1 > h0 and l1 > l0                                     # [D4] [E1] 上升結構
        down = h1 < h0 and l1 < l0                                   # [D4] [E4] 下降結構
        if not (up or down):
            return None

        # [D5] 長影線 K 線（當前一根，取整後比較）
        o_r, h_r, l_r, c_r = r(op[-1]), r(hi[-1]), r(lo[-1]), r(cl[-1])
        body = r(abs(c_r - o_r))
        low_wick = r(min(o_r, c_r) - l_r)
        up_wick = r(h_r - max(o_r, c_r))
        wick_min = r(p["wick_ratio"] * body)
        wick_atr = r(p["wick_min_atr"] * a)
        long_wick = low_wick >= wick_min and low_wick >= wick_atr    # [E3] 長下影線
        short_wick = up_wick >= wick_min and up_wick >= wick_atr     # [E6] 長上影線
        want_long = up and long_wick                                 # [E1] [E3]
        want_short = down and short_wick                             # [E4] [E6]
        if not (want_long or want_short):
            return None

        # [D3] 結構位群：以每個極值為下端、寬 w 的閉區間；[F1] 只有合格群才算主結構位
        pr = np.concatenate([rh[hi_idx], rl[lo_idx]])
        is_high = np.concatenate([np.ones(len(hi_idx), dtype=bool), np.zeros(len(lo_idx), dtype=bool)])
        upper = np.array([r(x + band) for x in pr.tolist()])
        member = (pr[None, :] >= pr[:, None]) & (pr[None, :] <= upper[:, None])
        cnt = member.sum(axis=1)
        n_high = (member & is_high[None, :]).sum(axis=1)
        n_low = (member & ~is_high[None, :]).sum(axis=1)
        ok = (cnt >= p["min_tests"]) & (n_high >= p["min_each"]) & (n_low >= p["min_each"])   # [F1]
        if not ok.any():
            return None
        z_low = np.where(member, pr[None, :], np.inf).min(axis=1)
        z_high = np.where(member, pr[None, :], -np.inf).max(axis=1)

        # [D6] 回踩進入結構位；[E2] 做多位置 / [E5] 做空位置
        best = None
        for j in np.nonzero(ok)[0].tolist():
            bot, top = float(z_low[j]), float(z_high[j])
            if want_long:                                            # [E2]
                if l_r <= top and l_r >= r(bot - band) and c_r > top and top < h1:
                    key = (top, -bot)                                # 上沿最高，其次下沿最小
                else:
                    continue
            else:                                                    # [E5]
                if h_r >= bot and h_r <= r(top + band) and c_r < bot and bot > l1:
                    key = (-bot, top)                                # 下沿最低，其次上沿最大
                else:
                    continue
            if best is None or key > best[0]:
                best = (key, j, bot, top)
        if best is None:
            return None
        _, j, bot, top = best

        # [D7] 參考進場價：做多用賣價、做空用買價
        ask_c, bid_c = float(b["ask_close"].to_numpy()[-1]), float(b["bid_close"].to_numpy()[-1])
        direction = "long" if want_long else "short"
        ref = ask_c if want_long else bid_c
        if want_long:                                                # [S1] [S2] 止損在結構位與影線外側
            stop = min(float(lo[-1]), bot) - p["stop_atr"] * a
        else:
            stop = max(float(hi[-1]), top) + p["stop_atr"] * a
        risk = abs(ref - stop)                                       # [D7] R
        if not math.isfinite(risk) or risk <= 0:
            return None
        sign = 1 if want_long else -1
        target = ref + sign * p["tp_r"] * risk                       # [X1] [X2] 單一止盈目標

        snap = {"atr": float(a), "open": float(op[-1]), "open_r": o_r, "high": float(hi[-1]), "high_r": h_r,
                "low": float(lo[-1]), "low_r": l_r, "close": float(cl[-1]), "close_r": c_r,
                "high_prev": float(hi[-2]), "high_prev_r": float(rh[-2]), "low_prev": float(lo[-2]),
                "low_prev_r": float(rl[-2]), "close_prev": float(cl[-2]), "close_prev_r": r(cl[-2]),
                "h1": float(hi[hi_idx[-1]]), "h1_r": float(h1), "h0": float(hi[hi_idx[-2]]), "h0_r": float(h0),
                "l1": float(lo[lo_idx[-1]]), "l1_r": float(l1), "l0": float(lo[lo_idx[-2]]), "l0_r": float(l0),
                "zone_low": bot, "zone_high": top, "zone_n": int(cnt[j]), "zone_n_high": int(n_high[j]),
                "zone_n_low": int(n_low[j]), "band": float(band), "band_r": r(band),
                "zone_low_ext_r": r(bot - band), "zone_high_ext_r": r(top + band),
                "body_r": body, "wick": low_wick if want_long else up_wick, "wick_min_r": wick_min,
                "wick_atr_r": wick_atr, "ref_entry": ref, "risk": risk}

        self.ref_dir, self.ref_price, self.ref_risk = direction, ref, risk
        self.be_done, self.be_last, self.be_ext = False, None, None
        # [E7] 市價開倉，帶 [S2] 止損與 [X2] 止盈；[P1] 倉位比例 1；[X3] 之後沒有其他規則出場
        return Open(direction, stop=stop, target=target, indicators=snap, size_factor=1.0)

    def manage(self, ctx, b, pos):
        """[S3] [S4] 持倉期間每次判定檢查一次保本移動；[X3] 沒有其他規則出場。"""
        p = self.params
        if self.be_done or self.ref_price is None or self.ref_dir != pos.direction:
            return None
        r = ctx.round_price
        cts = b["close_time"]
        m = cts > pos.entry_time                                     # [S4] 收盤時刻晚於開倉時刻
        if self.be_last is not None:
            m = m & (cts > self.be_last)
        if m.any():
            new = b[m]
            if pos.direction == "long":
                v = float(new["bid_high"].max())
                self.be_ext = v if self.be_ext is None else max(self.be_ext, v)
            else:
                v = float(new["ask_low"].min())
                self.be_ext = v if self.be_ext is None else min(self.be_ext, v)
            self.be_last = cts.iloc[-1]
        if self.be_ext is None:
            return None
        trig_dist = p["be_frac"] * p["tp_r"] * self.ref_risk
        entry_r = r(pos.entry_price)
        if pos.direction == "long":
            trig = r(self.ref_price + trig_dist)
            close_ok = r(float(b["bid_close"].to_numpy()[-1])) > entry_r
            if r(self.be_ext) >= trig and close_ok and r(pos.stop) < entry_r:    # [S4] 止損不放寬
                self.be_done = True
                return Modify(stop=pos.entry_price)
        else:
            trig = r(self.ref_price - trig_dist)
            close_ok = r(float(b["ask_close"].to_numpy()[-1])) < entry_r
            if r(self.be_ext) <= trig and close_ok and r(pos.stop) > entry_r:
                self.be_done = True
                return Modify(stop=pos.entry_price)
        return None
