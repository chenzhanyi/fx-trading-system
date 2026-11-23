"""趨勢回撤共振入場（斐波那契 50% + 均線帶 + K 線確認）：按 strategies/yt_iamobsnn_oa_1927_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {"ema_fast": 20, "ema_slow": 50, "slope_bars": 12, "swing_lookback": 60, "min_leg": 150,
            "fib_ratio": 0.5, "fib_tol": 10, "pin_frac": 0.6, "tp_rr": 5}
RANGES = {"ema_fast": (10, 30), "ema_slow": (40, 100), "slope_bars": (6, 24), "swing_lookback": (30, 120),
          "min_leg": (80, 300), "fib_tol": (5, 20), "pin_frac": (0.5, 0.75), "tp_rr": (2, 5)}
INT_PARAMS = ("ema_fast", "ema_slow", "slope_bars", "swing_lookback")
FIXED_PARAMS = ("fib_ratio",)                    # 「固定」參數只接受預設值
POINT = 0.0001                                   # 基本信息「點」：config/symbols.yaml 的 pip_size


def ema_series(x: np.ndarray, n: int) -> np.ndarray:
    """[D2] 指數均線：係數 2 ÷（根數 + 1），初值取所取數據中最早一根的收盤價。"""
    alpha = 2.0 / (n + 1)
    out = np.empty(len(x))
    acc = float(x[0])
    out[0] = acc
    for i in range(1, len(x)):
        acc = alpha * float(x[i]) + (1.0 - alpha) * acc
        out[i] = acc
    return out


class Strategy:
    title = "趨勢回撤共振入場（斐波那契 50% + 均線帶 + K 線確認）"
    param_labels = {"ema_fast": "快線指數均線根數（H4）", "ema_slow": "慢線指數均線根數（H4）",
                    "slope_bars": "慢線方向比較根數", "swing_lookback": "主波段窗口根數（H4）",
                    "min_leg": "主波段最小幅度（點）", "fib_ratio": "斐波那契回撤比例（固定）",
                    "fib_tol": "回撤位容差（點）", "pin_frac": "Pin bar 長影線最低比例",
                    "tp_rr": "止盈距離（止損距離的倍數）"}
    indicator_labels = {"fast": "快線（當前一根，原值）", "fast_r": "快線（當前一根，取整後）",
                        "slow": "慢線（當前一根，原值）", "slow_r": "慢線（當前一根，取整後）",
                        "slow_back": "慢線（slope_bars 根前，原值）", "slow_back_r": "慢線（slope_bars 根前，取整後）",
                        "swing_h": "主波段高點（原值）", "swing_h_r": "主波段高點（取整後）",
                        "swing_l": "主波段低點（原值）", "swing_l_r": "主波段低點（取整後）",
                        "leg": "波段幅度（原值）", "leg_r": "波段幅度（取整後）",
                        "min_leg_px": "最小波段幅度價差（原值）", "min_leg_px_r": "最小波段幅度價差（取整後）",
                        "retrace": "回撤位（原值）", "retrace_r": "回撤位（取整後）",
                        "zone_lo": "共振區下沿（原值）", "zone_lo_r": "共振區下沿（取整後）",
                        "zone_hi": "共振區上沿（原值）", "zone_hi_r": "共振區上沿（取整後）",
                        "open": "當前開盤（原值）", "open_r": "當前開盤（取整後）",
                        "high": "當前最高（原值）", "high_r": "當前最高（取整後）",
                        "low": "當前最低（原值）", "low_r": "當前最低（取整後）",
                        "close": "當前收盤（原值）", "close_r": "當前收盤（取整後）",
                        "open_prev": "前一根開盤（原值）", "open_prev_r": "前一根開盤（取整後）",
                        "close_prev": "前一根收盤（原值）", "close_prev_r": "前一根收盤（取整後）",
                        "stop": "止損價", "ref": "止盈參考價", "target": "止盈價"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_iamobsnn_oa_1927_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in DEFAULTS:
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if name in FIXED_PARAMS:
                if v != DEFAULTS[name]:
                    raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {v}")
                p[name] = float(v)
                continue
            lo, hi = RANGES[name]
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        if p["ema_fast"] >= p["ema_slow"]:
            raise ValueError("須 ema_fast < ema_slow")
        self.params = p

    def chart_overlays(self) -> list[dict]:
        p = self.params
        return [{"kind": "ema", "period": p["ema_fast"], "price": "mid", "label": f"快線 EMA{p['ema_fast']}"},
                {"kind": "ema", "period": p["ema_slow"], "price": "mid", "label": f"慢線 EMA{p['ema_slow']}"}]

    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price                                          # [D1] 比較前先取整
        need = max(p["ema_slow"] * 3 + p["slope_bars"], p["swing_lookback"] + 1)   # 所需數據：回看根數
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        if ctx.position is not None or ctx.order is not None:        # [E3] 有持倉或掛單時不開新倉
            return None

        # [D1] 中間價口徑；「當前這根」= 最後一根已收盤 K 線
        bid_o, bid_h, bid_l, bid_c = (b[f"bid_{f}"].to_numpy() for f in ("open", "high", "low", "close"))
        ask_h, ask_c = b["ask_high"].to_numpy(), b["ask_close"].to_numpy()
        mid_o = (bid_o + b["ask_open"].to_numpy()) / 2
        mid_h = (bid_h + ask_h) / 2
        mid_l = (bid_l + b["ask_low"].to_numpy()) / 2
        mid_c = (bid_c + ask_c) / 2

        # [D2] 快慢線
        fast_all, slow_all = ema_series(mid_c, p["ema_fast"]), ema_series(mid_c, p["ema_slow"])
        fast, slow, slow_back = float(fast_all[-1]), float(slow_all[-1]), float(slow_all[-1 - p["slope_bars"]])
        fast_r, slow_r, slow_back_r = r(fast), r(slow), r(slow_back)

        # [D3] 趨勢方向；[F1] 無趨勢不入場
        up_trend = fast_r > slow_r and slow_r > slow_back_r
        down_trend = fast_r < slow_r and slow_r < slow_back_r
        if not (up_trend or down_trend):                             # [F1]
            return None
        is_long = up_trend

        # 當前與前一根 K 線（中間價），原值與取整後
        o_now, h_now, l_now, c_now = float(mid_o[-1]), float(mid_h[-1]), float(mid_l[-1]), float(mid_c[-1])
        o_prev, c_prev = float(mid_o[-2]), float(mid_c[-2])
        o_r, h_r, l_r, c_r = r(o_now), r(h_now), r(l_now), r(c_now)
        op_r, cp_r = r(o_prev), r(c_prev)

        # [D4]/[D5] 主波段（窗口 swing_lookback 根，含當前這根）
        win = p["swing_lookback"]
        wh = np.array([r(float(x)) for x in mid_h[-win:]])
        wl = np.array([r(float(x)) for x in mid_l[-win:]])
        if is_long:                                                  # [D4]
            ih = win - 1 - int(np.argmax(wh[::-1]))                  # 並列取最近
            if ih == win - 1:
                return None
            swing_h, swing_l = float(wh[ih]), float(np.min(wl[:ih + 1]))
        else:                                                        # [D5]
            il = win - 1 - int(np.argmin(wl[::-1]))                  # 並列取最近
            if il == win - 1:
                return None
            swing_l, swing_h = float(wl[il]), float(np.max(wh[:il + 1]))
        swing_h_r, swing_l_r = r(swing_h), r(swing_l)
        leg = swing_h_r - swing_l_r
        leg_r = r(leg)
        min_leg_px = p["min_leg"] * POINT
        min_leg_px_r = r(min_leg_px)
        if not leg_r >= min_leg_px_r:                                # [D4][D5] 波段幅度不小於 min_leg
            return None
        if is_long:
            retrace = swing_h_r - p["fib_ratio"] * leg_r             # [D4] 回撤位
        else:
            retrace = swing_l_r + p["fib_ratio"] * leg_r             # [D5] 回撤位
        retrace_r = r(retrace)

        # [D6] 共振區 = 斐波那契帶 ∩ 均線帶（含邊界）
        tol = p["fib_tol"] * POINT
        fib_lo_r, fib_hi_r = r(retrace_r - tol), r(retrace_r + tol)
        ma_lo_r, ma_hi_r = min(fast_r, slow_r), max(fast_r, slow_r)
        zone_lo_r, zone_hi_r = max(fib_lo_r, ma_lo_r), min(fib_hi_r, ma_hi_r)
        if not zone_lo_r <= zone_hi_r:                               # [D6][E1] 無共振區不入場
            return None
        if not (l_r <= zone_hi_r and h_r >= zone_lo_r):              # [E1] 回撤到共振區
            return None

        # [E2] K 線形態確認（當前這根已收盤）
        rng_r = r(h_r - l_r)
        if is_long:
            engulf = (cp_r < op_r and c_r > o_r and o_r <= cp_r and c_r >= op_r)             # [D7] 看漲吞沒
            wick_r = r(min(o_r, c_r) - l_r)                                                   # [D8] 下影線
        else:
            engulf = (cp_r > op_r and c_r < o_r and o_r >= cp_r and c_r <= op_r)             # [D7] 看跌吞沒
            wick_r = r(h_r - max(o_r, c_r))                                                   # [D8] 上影線
        pin = rng_r > 0 and wick_r >= r(p["pin_frac"] * rng_r)                               # [D8] Pin bar
        if not (engulf or pin):                                      # [E2]
            return None

        # [S1][S2] 初始止損：形態所含 K 線極值（出場一側價格），不加緩衝，不取整；
        # 吞沒含前一根；僅 Pin bar 成立時只取當前這根
        if is_long:
            stop = float(min(bid_l[-1], bid_l[-2])) if engulf else float(bid_l[-1])
            ref = float(ask_c[-1])                                   # [X2] 參考價：收盤賣價
            target = ref + p["tp_rr"] * (ref - stop)                 # [X2] 固定止盈
        else:
            stop = float(max(ask_h[-1], ask_h[-2])) if engulf else float(ask_h[-1])
            ref = float(bid_c[-1])                                   # [X2] 參考價：收盤買價
            target = ref - p["tp_rr"] * (stop - ref)                 # [X2] 固定止盈
        # [X1] 目標順趨勢延伸；[X3] 除止損、止盈、強制平倉外無其他出場；[S3] 開倉後不改止損

        snap = {"fast": fast, "fast_r": fast_r, "slow": slow, "slow_r": slow_r,
                "slow_back": slow_back, "slow_back_r": slow_back_r,
                "swing_h": swing_h, "swing_h_r": swing_h_r, "swing_l": swing_l, "swing_l_r": swing_l_r,
                "leg": leg, "leg_r": leg_r, "min_leg_px": min_leg_px, "min_leg_px_r": min_leg_px_r,
                "retrace": retrace, "retrace_r": retrace_r,
                "zone_lo": zone_lo_r, "zone_lo_r": zone_lo_r, "zone_hi": zone_hi_r, "zone_hi_r": zone_hi_r,
                "open": o_now, "open_r": o_r, "high": h_now, "high_r": h_r,
                "low": l_now, "low_r": l_r, "close": c_now, "close_r": c_r,
                "open_prev": o_prev, "open_prev_r": op_r, "close_prev": c_prev, "close_prev_r": cp_r,
                "stop": stop, "ref": ref, "target": target}
        direction = "long" if is_long else "short"
        # [E3] 市價開倉帶止損與止盈；[P1] 倉位比例 1（沿用基礎倉位）
        return Open(direction, stop=stop, target=target, indicators=snap, size_factor=1.0)
