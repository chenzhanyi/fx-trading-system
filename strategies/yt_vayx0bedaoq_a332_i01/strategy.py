"""首調回撤（First Pullback）剝頭皮策略：按 strategies/yt_vayx0bedaoq_a332_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {
    "impulse_min": 25,
    "leg_max_bars": 36,
    "pb_window": 24,
    "pb_min": 0.382,
    "pb_max": 0.5,
    "level_lookback": 72,
    "level_n": 2,
    "level_tol": 5,
    "wick_ratio": 0.4,
    "sl_buffer": 2,
    "rr": 1.0,
    "size_factor": 1,
}
RANGES = {
    "impulse_min": (15, 60),
    "leg_max_bars": (12, 72),
    "pb_window": (12, 48),
    "pb_min": (0.25, 0.5),
    "pb_max": (0.5, 0.786),
    "level_lookback": (24, 168),
    "level_n": (1, 3),
    "level_tol": (2, 10),
    "wick_ratio": (0.3, 0.6),
    "sl_buffer": (0, 5),
    "rr": (1.0, 1.5),
}
INT_PARAMS = ("leg_max_bars", "pb_window", "level_lookback", "level_n")
FIXED_PARAMS = ("size_factor",)

POINT = 0.0001          # 基本信息：點
TF_DECISION = "M5"      # 基本信息：判定週期
TF_LEVEL = "H1"         # D4：關鍵位所用週期
PRICE_COLS = ["bid_open", "ask_open", "bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close"]


class Strategy:
    title = "首調回撤剝頭皮"
    param_labels = {
        "impulse_min": "衝擊腿最小幅度（點）", "leg_max_bars": "起點搜尋根數", "pb_window": "終點搜尋窗口根數",
        "pb_min": "中等深度下限", "pb_max": "中等深度上限", "level_lookback": "關鍵位搜尋 H1 根數",
        "level_n": "H1 擺動點左右根數", "level_tol": "觸及關鍵位容差（點）", "wick_ratio": "影線佔振幅最小比例",
        "sl_buffer": "止損緩衝（點）", "rr": "止盈距離（止損距離的倍數）", "size_factor": "倉位比例",
    }
    indicator_labels = {
        "open": "信號 K 線開盤（中間價，原值）", "open_r": "信號 K 線開盤（取整後）",
        "high": "信號 K 線最高（中間價，原值）", "high_r": "信號 K 線最高（取整後）",
        "low": "信號 K 線最低（中間價，原值）", "low_r": "信號 K 線最低（取整後）",
        "close": "信號 K 線收盤（中間價，原值）", "close_r": "信號 K 線收盤（取整後）",
        "range_r": "信號 K 線振幅（取整後）", "wick_r": "信號 K 線影線（取整後）",
        "wick_min_r": "影線下限 wick_ratio×振幅（取整後）",
        "level": "最近關鍵位（取整後）", "level_dist": "信號極點與最近關鍵位距離（原值）",
        "level_dist_r": "信號極點與最近關鍵位距離（取整後）", "level_tol_r": "觸及容差（取整後）",
        "T": "終點價（原值）", "T_r": "終點價（取整後）", "O": "起點價（原值）", "O_r": "起點價（取整後）",
        "R": "回撤極值價（原值）", "R_r": "回撤極值價（取整後）",
        "impulse": "衝擊幅度（原值）", "impulse_r": "衝擊幅度（取整後）", "impulse_min_r": "衝擊幅度下限（取整後）",
        "clean_dd": "腿內最大回撤（原值）", "clean_dd_r": "腿內最大回撤（取整後）",
        "pb_min_r": "pb_min×衝擊幅度（取整後）", "pb_max_r": "pb_max×衝擊幅度（取整後）",
        "depth": "回撤深度（原值）", "depth_r": "回撤深度（取整後的價差）", "depth_ratio": "回撤深度（比例）",
        "end_bar_idx": "終點 K 線序號", "start_bar_idx": "起點 K 線序號",
        "ref_price": "止盈參考價 C", "stop": "止損價", "target": "止盈價",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_vayx0bedaoq_a332_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED_PARAMS:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {v!r}")
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # 關鍵位快取：只由已看到的 H1 數據算出，以最新一根 H1 的收盤時間為鍵
        self.level_key = None
        self.levels = np.empty(0)

    def refresh_levels(self, ctx):
        """取最近 level_lookback 根 H1（中間價）的擺動高低點，取整後存成關鍵位。"""
        p = self.params
        # [D4] 關鍵位：H1 擺動高點與擺動低點（嚴格高於／低於左右各 level_n 根），價格取整
        n = p["level_n"]
        need = p["level_lookback"] + 2 * n                          # 所需數據：H1 回看根數
        last = ctx.bars(TF_LEVEL, 1)
        if len(last) < 1:
            return
        key = last["close_time"].iloc[-1]
        if self.level_key is not None and key == self.level_key:
            return
        self.level_key = key
        self.levels = np.empty(0)
        h = ctx.bars(TF_LEVEL, need)
        if len(h) < need:
            return
        r = ctx.round_price
        hi = np.array([r(x) for x in ((h["bid_high"] + h["ask_high"]) / 2).to_numpy()])
        lo = np.array([r(x) for x in ((h["bid_low"] + h["ask_low"]) / 2).to_numpy()])
        found = []
        for i in range(n, len(hi) - n):                             # 右側不足 level_n 根的不算
            if hi[i] > hi[i - n:i].max() and hi[i] > hi[i + 1:i + 1 + n].max():
                found.append(hi[i])                                 # 擺動高點
            if lo[i] < lo[i - n:i].min() and lo[i] < lo[i + 1:i + 1 + n].min():
                found.append(lo[i])                                 # 擺動低點
        self.levels = np.array(found, dtype=float)

    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price
        if ctx.position is not None:                                # [S3] [X3] 持倉中不動、不另設出場
            return None

        # [D1] 取 M5 已收盤 K 線，價格取中間價；序號 0 為當前這根
        b1 = ctx.bars(TF_DECISION, 1)
        if len(b1) < 1:
            return None
        q = b1[PRICE_COLS].to_numpy(dtype=float)[-1]
        bo, ao, bh, ah, bl, al, bc, ac = (float(x) for x in q)
        o_raw, h_raw, l_raw, c_raw = (bo + ao) / 2, (bh + ah) / 2, (bl + al) / 2, (bc + ac) / 2
        o_r, h_r, l_r, c_r = r(o_raw), r(h_raw), r(l_raw), r(c_raw)

        # [D5] 反轉確認 K 線
        rng_r = r(h_r - l_r)
        if not rng_r > 0:
            return None
        wick_min_r = r(p["wick_ratio"] * rng_r)
        bullish = c_r > o_r and r(o_r - l_r) >= wick_min_r          # [E4] 做多：看漲確認 K 線
        bearish = c_r < o_r and r(h_r - o_r) >= wick_min_r          # [E4] 做空：看跌確認 K 線
        if not (bullish or bearish):
            return None
        long_side = bullish
        wick_r = r(o_r - l_r) if long_side else r(h_r - o_r)

        # [E2] 回撤必須抵達關鍵位（D4）：做多用當前最低價、做空用當前最高價
        self.refresh_levels(ctx)
        if len(self.levels) == 0:
            return None
        ext_r = l_r if long_side else h_r
        dists = np.abs(self.levels - ext_r)
        k = int(np.argmin(dists))
        level = float(self.levels[k])
        level_dist_r = r(abs(level - ext_r))
        level_tol_r = r(p["level_tol"] * POINT)
        if not level_dist_r <= level_tol_r:
            return None

        # [E1] 衝擊腿與乾淨腿（D2、D3）
        win_n = p["pb_window"]
        leg_n = p["leg_max_bars"]
        total = win_n + leg_n
        b = ctx.bars(TF_DECISION, total)
        if len(b) < total:
            return None
        hi_mid = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()
        lo_mid = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()
        hi = np.array([r(x) for x in hi_mid])
        lo = np.array([r(x) for x in lo_mid])
        first = total - win_n                                       # 窗口（序號 0 至 pb_window-1）的第一根
        if long_side:
            win = hi[first:]
            T_r = float(win.max())
            e = first + int(np.flatnonzero(win == T_r)[-1])         # 最近一根達到終點價
            if e >= total - 1:                                      # 終點 K 線不能是當前這根
                return None
            seg = lo[e - leg_n:e + 1]
            O_r = float(seg.min())
            s = e - leg_n + int(np.flatnonzero(seg == O_r)[-1])     # 最近一根達到起點價
            if s >= e:                                              # 起點 K 線必須早於終點 K 線
                return None
            dd_arr = np.maximum.accumulate(hi[s:e + 1]) - lo[s:e + 1]
            dd_raw_arr = np.maximum.accumulate(hi_mid[s:e + 1]) - lo_mid[s:e + 1]
            after = lo[e + 1:]
            R_r = float(after.min())
            T_raw, O_raw = float(hi_mid[e]), float(lo_mid[s])
            R_raw = float(lo_mid[e + 1 + int(np.flatnonzero(after == R_r)[-1])])
        else:
            win = lo[first:]
            T_r = float(win.min())
            e = first + int(np.flatnonzero(win == T_r)[-1])
            if e >= total - 1:
                return None
            seg = hi[e - leg_n:e + 1]
            O_r = float(seg.max())
            s = e - leg_n + int(np.flatnonzero(seg == O_r)[-1])
            if s >= e:
                return None
            dd_arr = hi[s:e + 1] - np.minimum.accumulate(lo[s:e + 1])
            dd_raw_arr = hi_mid[s:e + 1] - np.minimum.accumulate(lo_mid[s:e + 1])
            after = hi[e + 1:]
            R_r = float(after.max())
            T_raw, O_raw = float(lo_mid[e]), float(hi_mid[s])
            R_raw = float(hi_mid[e + 1 + int(np.flatnonzero(after == R_r)[-1])])
        impulse_r = r(abs(T_r - O_r))
        impulse_min_r = r(p["impulse_min"] * POINT)
        if not impulse_r >= impulse_min_r:                          # [D2] 衝擊腿成立（含相等）
            return None
        if not impulse_r > 0:
            return None
        pb_min_r = r(p["pb_min"] * impulse_r)
        pb_max_r = r(p["pb_max"] * impulse_r)
        dd_r = r(float(dd_arr.max()))                               # [D3] 腿內最大回撤
        if not dd_r < pb_min_r:                                     # [E1] 乾淨腿：腿內沒有出現過中等深度回撤
            return None

        # [E3] 回撤為中等深度（D3），深度按截至當前這根（含）的回撤極值價 R 計算
        depth_r = r(abs(T_r - R_r))
        if not (depth_r >= pb_min_r and depth_r <= pb_max_r):
            return None

        # [F1] 同一條衝擊腿只交易一次：自終點 K 線收盤起已有本策略持倉開出則不再開倉
        end_close = b["close_time"].iloc[e]
        for tr in reversed(ctx.closed_trades):
            if tr.entry_time >= end_close:
                return None
            break                                                   # 成交按時間排列，最近一筆早於終點就不必再看

        snap = {
            "open": o_raw, "open_r": o_r, "high": h_raw, "high_r": h_r,
            "low": l_raw, "low_r": l_r, "close": c_raw, "close_r": c_r,
            "range_r": rng_r, "wick_r": wick_r, "wick_min_r": wick_min_r,
            "level": level, "level_dist": float(abs(level - (l_raw if long_side else h_raw))),
            "level_dist_r": level_dist_r, "level_tol_r": level_tol_r,
            "T": T_raw, "T_r": T_r, "O": O_raw, "O_r": O_r, "R": R_raw, "R_r": R_r,
            "impulse": abs(T_raw - O_raw), "impulse_r": impulse_r, "impulse_min_r": impulse_min_r,
            "clean_dd": float(dd_raw_arr.max()), "clean_dd_r": dd_r,
            "pb_min_r": pb_min_r, "pb_max_r": pb_max_r,
            "depth": abs(T_raw - R_raw), "depth_r": depth_r, "depth_ratio": depth_r / impulse_r,
            "end_bar_idx": total - 1 - e, "start_bar_idx": total - 1 - s,
        }

        # [S1] [S2] 止損放在信號 K 線極點之外加緩衝；[X1] [X2] 固定倍數止盈，參考價為信號 K 線收盤報價，不取整
        buffer_px = p["sl_buffer"] * POINT
        if long_side:
            stop = bl - buffer_px                                   # [S2] 做多：買價最低價 − 緩衝
            ref = ac                                                # [X2] 做多參考價：賣價收盤
            target = ref + p["rr"] * (ref - stop)
            direction = "long"
        else:
            stop = ah + buffer_px                                   # [S2] 做空：賣價最高價 + 緩衝
            ref = bc                                                # [X2] 做空參考價：買價收盤
            target = ref - p["rr"] * (stop - ref)
            direction = "short"
        snap["ref_price"], snap["stop"], snap["target"] = ref, stop, target
        # [P1] 不帶手數，倉位由回測設定計算；[P2] 倉位比例 size_factor
        return Open(direction, stop=stop, target=target, indicators=snap, size_factor=p["size_factor"])
