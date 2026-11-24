"""雙重布林帶動能區順勢策略：按 strategies/yt_pf4xugxinkw_e05c_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import sma

DEFAULTS = {"bb_period": 20, "sd_inner": 1, "sd_outer": 2, "stop_buffer": 2}
RANGES = {"bb_period": (10, 100), "stop_buffer": (1, 5)}
FIXED = ("sd_inner", "sd_outer")          # 「固定」參數：只接受預設值
PIP = 0.0001                              # 基本信息：1 點 = 0.0001 價格


class Strategy:
    title = "雙重布林帶動能區順勢策略"
    param_labels = {"bb_period": "布林帶均線與標準差根數", "sd_inner": "內帶標準差倍數（固定）",
                    "sd_outer": "外帶標準差倍數（固定）", "stop_buffer": "止損緩衝（點）"}
    indicator_labels = {"close": "收盤（中間價，當前一根，原值）", "close_r": "收盤（當前一根，取整後）",
                        "close_prev": "收盤（前一根，原值）", "close_prev_r": "收盤（前一根，取整後）",
                        "mid": "中線（當前一根，原值）", "sd": "標準差（當前一根）",
                        "upper1": "內帶上軌（當前一根，原值）", "upper1_r": "內帶上軌（當前一根，取整後）",
                        "lower1": "內帶下軌（當前一根，原值）", "lower1_r": "內帶下軌（當前一根，取整後）",
                        "upper2": "外帶上軌（當前一根，原值）", "upper2_r": "外帶上軌（當前一根，取整後）",
                        "lower2": "外帶下軌（當前一根，原值）", "lower2_r": "外帶下軌（當前一根，取整後）",
                        "upper1_prev": "內帶上軌（前一根，原值）", "upper1_prev_r": "內帶上軌（前一根，取整後）",
                        "lower1_prev": "內帶下軌（前一根，原值）", "lower1_prev_r": "內帶下軌（前一根，取整後）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_pf4xugxinkw_e05c_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {v!r}")
            p[name] = DEFAULTS[name]
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if float(v) != int(v):
                raise ValueError(f"{name} 必須是整數，收到 {v}")
            v = int(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    def chart_overlays(self) -> list[dict]:
        p = self.params
        return [{"kind": "sma", "period": p["bb_period"], "price": "mid", "label": f"中線 SMA{p['bb_period']}"}]

    def on_bar(self, ctx):
        p = self.params
        n = p["bb_period"]
        need = n + 1                                                # [D2] 當前與前一根各需 n 根
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        c = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()      # [D2] 中間價收盤
        mids = sma(c, n)
        mid, mid_prev = float(mids[-1]), float(mids[-2])            # [D1]
        sd = float(np.std(c[-n:]))                                  # [D2] 母體標準差
        sd_prev = float(np.std(c[-need:-1]))
        k1, k2 = p["sd_inner"], p["sd_outer"]
        upper1, lower1 = mid + k1 * sd, mid - k1 * sd               # [D1]
        upper2, lower2 = mid + k2 * sd, mid - k2 * sd               # [D1]
        upper1_prev, lower1_prev = mid_prev + k1 * sd_prev, mid_prev - k1 * sd_prev   # [D1]

        r = ctx.round_price                                         # [D4]
        cl, cl_prev = float(c[-1]), float(c[-2])
        cl_r, cl_prev_r = r(cl), r(cl_prev)
        u1_r, l1_r, u2_r, l2_r = r(upper1), r(lower1), r(upper2), r(lower2)
        u1p_r, l1p_r = r(upper1_prev), r(lower1_prev)

        snap = {"close": cl, "close_r": cl_r, "close_prev": cl_prev, "close_prev_r": cl_prev_r,
                "mid": mid, "sd": sd,
                "upper1": upper1, "upper1_r": u1_r, "lower1": lower1, "lower1_r": l1_r,
                "upper2": upper2, "upper2_r": u2_r, "lower2": lower2, "lower2_r": l2_r,
                "upper1_prev": upper1_prev, "upper1_prev_r": u1p_r,
                "lower1_prev": lower1_prev, "lower1_prev_r": l1p_r}

        pos = ctx.position
        if pos is not None:
            # [X3] 持倉當根（開倉後第一根完整判定週期 K 線）收盤起才檢查
            if b["open_time"].iloc[-1] < pos.entry_time:
                return None
            if pos.direction == "long" and cl_r < u1_r:             # [X3] 持多：收盤低於 upper1
                return Close("動能減弱", indicators=snap)
            if pos.direction == "short" and cl_r > l1_r:            # [X3] 持空：收盤高於 lower1
                return Close("動能減弱", indicators=snap)
            return None                                             # [S3] 止損不移動
        if ctx.order is not None:                                   # [E5] 無掛單
            return None

        if l1_r <= cl_r <= u1_r:                                    # [F1] [D3] 低波動區（含邊界）不開倉
            return None

        long_sig = (cl_r > u1_r                                     # [E1]
                    and cl_prev_r <= u1p_r                          # [E3]
                    and cl_r < u2_r)                                # [E4]
        short_sig = (cl_r < l1_r                                    # [E2]
                     and cl_prev_r >= l1p_r                         # [E3]
                     and cl_r > l2_r)                               # [E4]
        buffer_dist = p["stop_buffer"] * PIP                        # [S2] 緩衝點數換價格距離
        # [P1] [E5] 開倉指令不帶倉位比例：倉位由回測設定計算
        if long_sig:
            return Open("long", stop=mid - buffer_dist, target=upper2, indicators=snap)    # [S1] [S2] [X1] [X2] [E5]
        if short_sig:
            return Open("short", stop=mid + buffer_dist, target=lower2, indicators=snap)   # [S1] [S2] [X1] [X2] [E5]
        return None
