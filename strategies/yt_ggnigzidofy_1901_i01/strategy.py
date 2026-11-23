"""日線200日收盤價唐奇安通道突破加吊灯止損（Chandelier Exit）收盤移動止損趨勢策略。
按 strategies/yt_ggnigzidofy_1901_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open

DEFAULTS = {"channel_len": 200, "ce_period": 20, "ce_mult": 6, "risk_pct": 2, "atr_bars": 200}
FIXED = ("channel_len", "ce_period", "ce_mult", "risk_pct")      # 固定：只接受預設值
RANGES = {"atr_bars": (100, 400)}


class Strategy:
    title = "日線200日收盤價通道突破加吊灯止損"
    param_labels = {"channel_len": "收盤價通道根數", "ce_period": "吊灯線回看根數與ATR平滑週期",
                    "ce_mult": "吊灯線ATR乘數", "risk_pct": "每筆風險百分比（回測基礎倉位設定）",
                    "atr_bars": "ATR計算使用的D1根數"}
    indicator_labels = {"close": "信號收盤（中間價，原值）", "close_r": "信號收盤（取整後）",
                        "close_prev": "前一根收盤（中間價，原值）", "close_prev_r": "前一根收盤（取整後）",
                        "upper": "通道上軌（原值）", "upper_r": "通道上軌（取整後）",
                        "lower": "通道下軌（原值）", "lower_r": "通道下軌（取整後）",
                        "atr": "ATR（Wilder）",
                        "ce_long_raw": "做多吊灯線原始值", "ce_short_raw": "做空吊灯線原始值",
                        "line": "吊灯線 D5（原值）", "line_r": "吊灯線 D5（取整後）",
                        "stop_prev": "持倉當前止損價"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_ggnigzidofy_1901_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in DEFAULTS:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if name in FIXED:
                if v != DEFAULTS[name]:
                    raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {v}")
                p[name] = DEFAULTS[name]
            else:
                lo, hi = RANGES[name]
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
                if not lo <= v <= hi:
                    raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
                p[name] = v
        self.params = p

    def wilder_atr(self, high, low, close):
        """[D3] 最近 atr_bars 根 TR；最前 ce_period 根簡單平均作起始值，之後 Wilder 平滑。"""
        p = self.params
        n, k = p["atr_bars"], p["ce_period"]
        h, l, pc = high[-n:], low[-n:], close[-n - 1:-1]
        tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
        a = float(tr[:k].mean())
        for x in tr[k:]:
            a = (a * (k - 1) + float(x)) / k
        return a

    def on_bar(self, ctx):
        p = self.params
        need = max(p["channel_len"], p["atr_bars"] + 1)             # [F1] 所需數據
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:                                           # [F1] 數據不足不開倉
            return None
        # [D1] 中間價
        high = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()
        low = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()
        c = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        r = ctx.round_price

        k = p["ce_period"]
        a = self.wilder_atr(high, low, c)                           # [D3]
        if not math.isfinite(a):
            return None
        dist = p["ce_mult"] * a
        ce_long_raw = float(high[-k:].max()) - dist                 # [D4] 做多線原始值
        ce_short_raw = float(low[-k:].min()) + dist                 # [D4] 做空線原始值

        c_now, c_prev = float(c[-1]), float(c[-2])
        c_now_r, c_prev_r = r(c_now), r(c_prev)
        win = c[-p["channel_len"]:]
        upper, lower = float(win.max()), float(win.min())           # [D2] 含當前這根
        upper_r, lower_r = r(upper), r(lower)                       # [D2] 取整

        snap = {"close": c_now, "close_r": c_now_r, "close_prev": c_prev, "close_prev_r": c_prev_r,
                "upper": upper, "upper_r": upper_r, "lower": lower, "lower_r": lower_r,
                "atr": a, "ce_long_raw": ce_long_raw, "ce_short_raw": ce_short_raw}

        pos = ctx.position
        if pos is not None:                                         # [X4] 平倉的同一次判定只發平倉，不開新倉
            # [S4] 引擎止損逐根 M1 檢查，吊灯線止損價是替代；收盤確認出場仍由 X1、X2 負責
            stop_prev = float(pos.stop)
            snap["stop_prev"] = stop_prev
            if pos.direction == "long":
                line = max(ce_long_raw, stop_prev)                  # [D5] 持多只升不降
                line_r = r(line)
                snap["line"], snap["line_r"] = line, line_r
                if c_now_r < line_r:                                # [X1] 嚴格低於
                    return Close("X1 收盤跌破吊灯線", indicators=snap)
                if line > stop_prev:                                # [S3] 單邊上移止損，無止盈
                    return Modify(stop=line, clear_target=True)
                return None
            line = min(ce_short_raw, stop_prev)                     # [D5] 持空只降不升
            line_r = r(line)
            snap["line"], snap["line_r"] = line, line_r
            if c_now_r > line_r:                                    # [X2] 嚴格高於
                return Close("X2 收盤升破吊灯線", indicators=snap)
            if line < stop_prev:                                    # [S3] 單邊下移止損，無止盈
                return Modify(stop=line, clear_target=True)
            return None

        if ctx.order is not None:                                   # [F1] 有掛單不開倉
            return None
        # [X3] 開倉不帶止盈；[E3] 同一次判定發市價開倉，不帶倉位比例（[P1] 倉位由回測設定計算）
        # [E4] 只比較收盤價與取整後的通道，盤中越界但收盤未創出者不入場
        if c_now_r >= upper_r:                                      # [E1] 創出最高收盤價
            if ce_long_raw >= c_now:                                # [S2] 止損須在入場價虧損一側
                return None
            snap["line"], snap["line_r"] = ce_long_raw, r(ce_long_raw)
            return Open("long", stop=ce_long_raw, indicators=snap)  # [S2] [S1]
        if c_now_r <= lower_r:                                      # [E2] 創出最低收盤價
            if ce_short_raw <= c_now:                               # [S2]
                return None
            snap["line"], snap["line_r"] = ce_short_raw, r(ce_short_raw)
            return Open("short", stop=ce_short_raw, indicators=snap)  # [S2] [S1]
        return None
