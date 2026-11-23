"""50 周期均線順勢回踩叠加錘子線／吞沒 K 線波段策略（Catch the Wave）。

按 strategies/yt_qufaaww3ku0_35df_i02/規則單.md 實現，規則編號見註釋。
"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr, sma

DEFAULTS = {"ma_period": 50, "slope_bars": 10, "atr_period": 14, "touch_atr": 0.5, "hammer_ratio": 2.0,
            "hammer_opp_max": 0.25, "engulf_close_frac": 0.25, "fractal_n": 3, "swing_lookback": 60,
            "stop_atr": 1.0, "tp_inset_atr": 0.2}
# ma_period 是「固定」參數，只接受預設值，不在 RANGES 裡。
RANGES = {"slope_bars": (5, 20), "atr_period": (10, 20), "touch_atr": (0.25, 1.0), "hammer_ratio": (1.5, 3.0),
          "hammer_opp_max": (0.1, 0.35), "engulf_close_frac": (0.1, 0.35), "fractal_n": (2, 5),
          "swing_lookback": (30, 120), "stop_atr": (0.5, 2.0), "tp_inset_atr": (0.0, 0.5)}
FIXED = ("ma_period",)


class Strategy:
    title = "50 周期均線順勢回踩 + 錘子線／吞沒（Catch the Wave）"
    param_labels = {"ma_period": "均線根數（固定）", "slope_bars": "均線方向比較間隔根數",
                    "atr_period": "ATR 根數", "touch_atr": "觸及均線容差（ATR 倍數）",
                    "hammer_ratio": "錘子線影線／實體最小倍數", "hammer_opp_max": "錘子線反向影線佔全幅上限",
                    "engulf_close_frac": "吞沒線收盤距極端價佔全幅上限", "fractal_n": "分形左右根數",
                    "swing_lookback": "前高前低回看根數", "stop_atr": "止損緩衝（ATR 倍數）",
                    "tp_inset_atr": "止盈內縮（ATR 倍數）"}
    indicator_labels = {"ma": "均線（當前，原值）", "ma_r": "均線（當前，取整後）",
                        "ma_slope": "均線（slope_bars 根之前，原值）", "ma_slope_r": "均線（slope_bars 根之前，取整後）",
                        "close": "當前收盤（中間價）", "close_r": "當前收盤（取整後）",
                        "atr": "ATR", "swing": "前高／前低（原值）", "swing_r": "前高／前低（取整後）",
                        "pullback": "回調低點／高點", "stop": "止損價", "target": "止盈價"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_qufaaww3ku0_35df_i02 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:
            if isinstance(p[name], bool) or p[name] != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {p[name]!r}")
            p[name] = DEFAULTS[name]
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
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

    def chart_overlays(self) -> list[dict]:
        p = self.params
        return [{"kind": "sma", "period": p["ma_period"], "price": "mid", "label": f"SMA{p['ma_period']}"}]

    def rounded(self, ctx, arr):
        return np.array([ctx.round_price(float(x)) for x in arr])

    def find_swing(self, hr, lr, want_high):
        """[D8] 在已取整的高/低價數組（末尾是當前 K 線）上找 k 最小的分形；返回 k（距當前的根數）或 None。"""
        p = self.params
        n = p["fractal_n"]
        size = len(hr)
        for k in range(n, p["swing_lookback"] + 1):
            i = size - 1 - k
            if i - n < 0:
                return None
            if want_high:
                v = hr[i]
                if v > hr[i - n:i].max() and v > hr[i + 1:i + n + 1].max():
                    return k
            else:
                v = lr[i]
                if v < lr[i - n:i].min() and v < lr[i + 1:i + n + 1].min():
                    return k
        return None

    def on_bar(self, ctx):
        p = self.params
        # 所需數據：H4 回看根數
        need = max(p["ma_period"] + p["slope_bars"], p["swing_lookback"] + p["fractal_n"] + 1,
                   p["atr_period"] + 1)
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        if ctx.position is not None:                               # [E3] 引擎同時只持一筆倉，持倉中不開新倉
            return None
        r = ctx.round_price
        mid = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("open", "high", "low", "close")}
        o, h, lo, c = mid["open"], mid["high"], mid["low"], mid["close"]

        ma = sma(c, p["ma_period"])                                # [D1] [D2] SMA，中間價收盤
        ma_now, ma_old = float(ma[-1]), float(ma[-1 - p["slope_bars"]])
        ma_now_r, ma_old_r = r(ma_now), r(ma_old)
        c_r = r(c[-1])
        up_trend = c_r > ma_now_r and ma_now_r > ma_old_r          # [D7] [F1]
        down_trend = c_r < ma_now_r and ma_now_r < ma_old_r        # [D7] [F2]
        if not (up_trend or down_trend):
            return None

        a = atr(h, lo, c, p["atr_period"])                         # [D3] ATR
        if not math.isfinite(a):
            return None

        # [D4] 當前與前一根的 K 線幾何量（取整後的價格再相減）
        o_r, h_r, l_r = r(o[-1]), r(h[-1]), r(lo[-1])
        po_r, pc_r = r(o[-2]), r(c[-2])
        full = r(h_r - l_r)
        if not full > 0:                                           # [D4] 全幅為 0 不構成形態
            return None
        body = r(abs(c_r - o_r))
        lower = r(min(o_r, c_r) - l_r)
        upper = r(h_r - max(o_r, c_r))
        ratio_body = r(p["hammer_ratio"] * body)
        opp_full = r(p["hammer_opp_max"] * full)
        engulf_full = r(p["engulf_close_frac"] * full)
        to_high = r(h_r - c_r)
        to_low = r(c_r - l_r)

        if up_trend:
            hammer = lower >= ratio_body and upper <= opp_full     # [D5] 錘子線
            engulf = (pc_r < po_r and c_r > o_r and o_r <= pc_r and c_r >= po_r
                      and to_high <= engulf_full)                  # [D6] 看漲吞沒
            pattern = hammer or engulf                             # [E1]
            touch_line = r(ma_now + p["touch_atr"] * a)
            touched = l_r <= touch_line                            # [D10] [E2]
        else:
            hammer = upper >= ratio_body and lower <= opp_full     # [D5] 倒錘線
            engulf = (pc_r > po_r and c_r < o_r and o_r >= pc_r and c_r <= po_r
                      and to_low <= engulf_full)                   # [D6] 看跌吞沒
            pattern = hammer or engulf                             # [E5]
            touch_line = r(ma_now - p["touch_atr"] * a)
            touched = h_r >= touch_line                            # [D10] [E6]
        if not (pattern and touched):
            return None

        # [D8] 擺動高低點：只在取整後的最近 swing_lookback + fractal_n + 1 根上找
        seg = p["swing_lookback"] + p["fractal_n"] + 1
        hr = self.rounded(ctx, h[-seg:])
        lr = self.rounded(ctx, lo[-seg:])
        k = self.find_swing(hr, lr, up_trend)
        if k is None:                                              # [E4] [E7] 前高/前低不存在不開倉
            return None
        idx = len(h) - 1 - k                                       # 擺點所在 K 線在 b 中的位置

        if up_trend:
            swing = float(h[idx])
            swing_r = r(swing)
            pullback = float(lo[idx + 1:].min())                   # [D9] 回調低點（不含擺點那根）
            stop = pullback - p["stop_atr"] * a                    # [S1] [S2] 不取整
            target = swing - p["tp_inset_atr"] * a                 # [X1] [X2] 不取整
            ask_close = float(b["ask_close"].to_numpy()[-1])
            if not r(target) > r(ask_close):                       # [E4] 止盈須高於收盤賣價
                return None
            direction = "long"
        else:
            swing = float(lo[idx])
            swing_r = r(swing)
            pullback = float(h[idx + 1:].max())                    # [D9] 回調高點（不含擺點那根）
            stop = pullback + p["stop_atr"] * a                    # [S1] [S2] 不取整
            target = swing + p["tp_inset_atr"] * a                 # [X1] [X2] 不取整
            ask_close = float(b["bid_close"].to_numpy()[-1])
            if not r(target) < r(ask_close):                       # [E7] 止盈須低於收盤買價
                return None
            direction = "short"

        snap = {"ma": ma_now, "ma_r": ma_now_r, "ma_slope": ma_old, "ma_slope_r": ma_old_r,
                "close": float(c[-1]), "close_r": c_r, "open": float(o[-1]), "open_r": o_r,
                "high": float(h[-1]), "high_r": h_r, "low": float(lo[-1]), "low_r": l_r,
                "open_prev": float(o[-2]), "open_prev_r": po_r, "close_prev": float(c[-2]), "close_prev_r": pc_r,
                "atr": a, "full": float(h[-1] - lo[-1]), "full_r": full, "body_r": body,
                "lower_r": lower, "upper_r": upper, "touch_line": touch_line,
                "swing": swing, "swing_r": swing_r, "pullback": pullback, "pullback_r": r(pullback),
                "quote_close": ask_close, "quote_close_r": r(ask_close), "stop": stop, "target": target,
                "target_r": r(target)}
        # [E3] 市價開倉，帶止損與止盈，倉位比例 1（[P1] 手數由回測設定決定）；[S3] [X3] 之後不改單、無其他出場
        return Open(direction, stop=stop, target=target, indicators=snap, size_factor=1.0)
