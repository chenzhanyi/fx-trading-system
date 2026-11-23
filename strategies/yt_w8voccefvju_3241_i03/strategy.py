"""單週期順勢支阻回踩拒絕K線次根開盤入場，ATR 止損配結構前止盈（D1）。
按 strategies/yt_w8voccefvju_3241_i03/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Open
from fx.indicators import atr

DEFAULTS = {"atr_period": 20, "stop_k": 1.0, "swing_n": 2, "struct_lookback": 120, "zone_k": 0.5,
            "shadow_ratio": 2.0, "upper_shadow_max": 0.2, "tp_buffer": 0.15}
RANGES = {"atr_period": (20, 20), "stop_k": (0.5, 2.0), "swing_n": (2, 5), "struct_lookback": (60, 250),
          "zone_k": (0.25, 1.0), "shadow_ratio": (2.0, 2.0), "upper_shadow_max": (0.2, 0.2),
          "tp_buffer": (0.0, 0.5)}


class Strategy:
    title = "順勢支阻回踩拒絕K線（D1）"
    param_labels = {"atr_period": "ATR 根數（固定）", "stop_k": "止損距離（ATR 倍數）",
                    "swing_n": "擺動點左右確認根數", "struct_lookback": "擺動點回看根數",
                    "zone_k": "回測區半寬（ATR 倍數）", "shadow_ratio": "長影線／實體最小倍數（固定）",
                    "upper_shadow_max": "短影線佔全幅最大比例（固定）", "tp_buffer": "止盈內縮（ATR 倍數）"}
    indicator_labels = {"atr": "ATR", "close": "信號收盤（中間價）", "close_r": "信號收盤（取整後）",
                        "open": "信號開盤", "open_r": "信號開盤（取整後）",
                        "high": "信號最高", "high_r": "信號最高（取整後）",
                        "low": "信號最低", "low_r": "信號最低（取整後）",
                        "prev_open": "前一根開盤", "prev_open_r": "前一根開盤（取整後）",
                        "prev_close": "前一根收盤", "prev_close_r": "前一根收盤（取整後）",
                        "prev_high": "前一根最高", "prev_high_r": "前一根最高（取整後）",
                        "prev_low": "前一根最低", "prev_low_r": "前一根最低（取整後）",
                        "h1": "較早擺動高點", "h1_r": "較早擺動高點（取整後）",
                        "h2": "較晚擺動高點（阻力）", "h2_r": "較晚擺動高點（取整後）",
                        "l1": "較早擺動低點", "l1_r": "較早擺動低點（取整後）",
                        "l2": "較晚擺動低點（支撐）", "l2_r": "較晚擺動低點（取整後）",
                        "level": "支撐／阻力位", "level_r": "支撐／阻力位（取整後）",
                        "extreme2": "兩根極值（做多取低、做空取高）", "extreme2_r": "兩根極值（取整後）",
                        "zone_lo": "回測區下沿", "zone_lo_r": "回測區下沿（取整後）",
                        "zone_hi": "回測區上沿", "zone_hi_r": "回測區上沿（取整後）",
                        "body": "實體", "body_r": "實體（取整後）",
                        "range": "全幅", "range_r": "全幅（取整後）",
                        "lower_shadow": "下影線", "lower_shadow_r": "下影線（取整後）",
                        "upper_shadow": "上影線", "upper_shadow_r": "上影線（取整後）",
                        "long_shadow_min_r": "長影線下限（取整後）", "short_shadow_max_r": "短影線上限（取整後）",
                        "struct_price": "止盈結構位", "struct_price_r": "止盈結構位（取整後）",
                        "tp": "止盈價", "tp_r": "止盈價（取整後）", "stop": "止損價"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_w8voccefvju_3241_i03 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool):
                raise ValueError(f"{name} 不接受布林值")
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

    def on_bar(self, ctx):
        p = self.params
        n = p["swing_n"]
        look = p["struct_lookback"]
        need = max(look + 2 * n, p["atr_period"] + 1)               # 所需數據：回看根數
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:                                           # 數據不足不判斷
            return None

        # [E4] 當前須為空倉且無掛單
        if ctx.position is not None or ctx.order is not None:       # [X4] 除止損止盈外無其他出場，持倉中不動
            return None

        r = ctx.round_price
        mid = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("open", "high", "low", "close")}
        o_a, h_a, l_a, c_a = mid["open"], mid["high"], mid["low"], mid["close"]
        size = len(c_a)

        # [D2] ATR：最近 atr_period 根真實波幅的簡單平均（中間價，含信號 K 線），不取整
        a = atr(h_a, l_a, c_a, p["atr_period"])                     # [D1] atr_period 根 SMA 的 ATR
        if not math.isfinite(a):
            return None

        # [D3] 擺動點：左右各 swing_n 根嚴格更極端；右側已收盤才確認；樞軸須在信號 K 線起算 struct_lookback 根內
        hr = np.array([r(x) for x in h_a])
        lr = np.array([r(x) for x in l_a])
        wh = sliding_window_view(hr, 2 * n + 1)
        wl = sliding_window_view(lr, 2 * n + 1)
        is_hi = wh[:, n] > np.maximum(wh[:, :n].max(axis=1), wh[:, n + 1:].max(axis=1))
        is_lo = wl[:, n] < np.minimum(wl[:, :n].min(axis=1), wl[:, n + 1:].min(axis=1))
        first = size - look                                         # [D3] 樞軸索引下限（含）
        hi_idx = [int(j) + n for j in np.flatnonzero(is_hi) if int(j) + n >= first]
        lo_idx = [int(j) + n for j in np.flatnonzero(is_lo) if int(j) + n >= first]

        # [D4] [D5] 趨勢：最近兩個擺動高點與低點（按時間先後）同向抬高或降低
        if len(hi_idx) < 2 or len(lo_idx) < 2:
            return None                                             # [D5] 不足兩個擺動點 = 無趨勢
        h1_i, h2_i = hi_idx[-2], hi_idx[-1]
        l1_i, l2_i = lo_idx[-2], lo_idx[-1]
        h1_r, h2_r, l1_r, l2_r = hr[h1_i], hr[h2_i], lr[l1_i], lr[l2_i]
        up_trend = h2_r > h1_r and l2_r > l1_r                      # [D5]
        down_trend = h2_r < h1_r and l2_r < l1_r                    # [D5]
        if up_trend:                                                # [F1] 上升趨勢只做多
            direction = "long"
        elif down_trend:                                            # [F1] 下跌趨勢只做空
            direction = "short"
        else:
            return None                                             # [F1] 無趨勢不交易

        # [D6] 支撐位 = L2 最低價；阻力位 = H2 最高價
        level_r = l2_r if direction == "long" else h2_r
        level = float(l_a[l2_i]) if direction == "long" else float(h_a[h2_i])

        # [D7] 信號 K 線與前一根（均取整後）
        o_r, h_r, l_r, c_r = r(o_a[-1]), hr[-1], lr[-1], r(c_a[-1])
        po_r, ph_r, pl_r, pc_r = r(o_a[-2]), hr[-2], lr[-2], r(c_a[-2])
        body = abs(c_r - o_r)
        rng = h_r - l_r
        lower = min(o_r, c_r) - l_r
        upper = h_r - max(o_r, c_r)
        body_r, rng_r, lower_r, upper_r = r(body), r(rng), r(lower), r(upper)
        long_min_r = r(p["shadow_ratio"] * body_r)                  # [D7] 長影線下限
        short_max_r = r(p["upper_shadow_max"] * rng_r)              # [D7] 短影線上限
        has_range = rng_r > 0                                       # [D7] 全幅須大於 0
        hammer = has_range and lower_r >= long_min_r and upper_r <= short_max_r              # [D7] 錘子線
        star = has_range and upper_r >= long_min_r and lower_r <= short_max_r                # [D7] 射擊之星
        bull_engulf = pc_r < po_r and c_r > o_r and o_r <= pc_r and c_r >= po_r              # [D7] 看漲吞沒
        bear_engulf = pc_r > po_r and c_r < o_r and o_r >= pc_r and c_r <= po_r              # [D7] 看跌吞沒

        zone = p["zone_k"] * a                                      # [E2] 回測區半寬
        long_side = direction == "long"
        if long_side:
            ext_r = min(l_r, pl_r)                                  # [E2] 兩根最低價中的最小值 low2
            zone_lo, zone_hi = level - zone, level + zone
            zone_lo_r, zone_hi_r = r(zone_lo), r(zone_hi)
            in_zone = zone_lo_r <= ext_r <= zone_hi_r               # [E2] 回測區內
            close_ok = c_r >= level_r                               # [E2] 收盤不低於支撐
            pattern = hammer or bull_engulf                         # [E3] 錘子線或看漲吞沒
        else:
            ext_r = max(h_r, ph_r)                                  # [E2] 兩根最高價中的最大值 high2
            zone_lo, zone_hi = level - zone, level + zone
            zone_lo_r, zone_hi_r = r(zone_lo), r(zone_hi)
            in_zone = zone_lo_r <= ext_r <= zone_hi_r               # [E2] 回測區內
            close_ok = c_r <= level_r                               # [E2] 收盤不高於阻力
            pattern = star or bear_engulf                           # [E3] 射擊之星或看跌吞沒
        if not (in_zone and close_ok):                              # [E1] 順勢回測支撐／阻力
            return None
        if not pattern:                                             # [E3]
            return None

        # [X2] [X1] 止盈：前方最近的已確認擺動極值（樞軸在回看根數內），內縮 tp_buffer 倍 ATR
        if long_side:
            cand = [float(h_a[i]) for i in hi_idx if hr[i] > c_r]   # [X2] 最高價高於信號收盤
            if not cand:
                return None                                         # [E5] 前方無結構位不入場
            struct = min(cand)
            tp = struct - p["tp_buffer"] * a
            tp_ok = r(tp) > c_r                                     # [E5] 止盈價須高於信號收盤
        else:
            cand = [float(l_a[i]) for i in lo_idx if lr[i] < c_r]   # [X2] 最低價低於信號收盤
            if not cand:
                return None                                         # [E5] 前方無結構位不入場
            struct = max(cand)
            tp = struct + p["tp_buffer"] * a
            tp_ok = r(tp) < c_r                                     # [E5] 止盈價須低於信號收盤
        if not tp_ok:
            return None                                             # [X3] 只受 E5 約束，不設最小盈虧比

        # [S1] 止損：信號 K 線極值之外 stop_k 倍 ATR，不取整；[S2] 開倉後不移動
        if long_side:
            stop = float(l_a[-1]) - p["stop_k"] * a
        else:
            stop = float(h_a[-1]) + p["stop_k"] * a

        snap = {"atr": float(a),
                "close": float(c_a[-1]), "close_r": c_r, "open": float(o_a[-1]), "open_r": o_r,
                "high": float(h_a[-1]), "high_r": h_r, "low": float(l_a[-1]), "low_r": l_r,
                "prev_open": float(o_a[-2]), "prev_open_r": po_r, "prev_close": float(c_a[-2]),
                "prev_close_r": pc_r, "prev_high": float(h_a[-2]), "prev_high_r": ph_r,
                "prev_low": float(l_a[-2]), "prev_low_r": pl_r,
                "h1": float(h_a[h1_i]), "h1_r": h1_r, "h2": float(h_a[h2_i]), "h2_r": h2_r,
                "l1": float(l_a[l1_i]), "l1_r": l1_r, "l2": float(l_a[l2_i]), "l2_r": l2_r,
                "level": level, "level_r": level_r,
                "extreme2": float(min(l_a[-1], l_a[-2]) if long_side else max(h_a[-1], h_a[-2])),
                "extreme2_r": ext_r, "zone_lo": float(zone_lo), "zone_lo_r": zone_lo_r,
                "zone_hi": float(zone_hi), "zone_hi_r": zone_hi_r,
                "body": float(abs(c_a[-1] - o_a[-1])), "body_r": body_r,
                "range": float(h_a[-1] - l_a[-1]), "range_r": rng_r,
                "lower_shadow": float(min(o_a[-1], c_a[-1]) - l_a[-1]), "lower_shadow_r": lower_r,
                "upper_shadow": float(h_a[-1] - max(o_a[-1], c_a[-1])), "upper_shadow_r": upper_r,
                "long_shadow_min_r": long_min_r, "short_shadow_max_r": short_max_r,
                "struct_price": float(struct), "struct_price_r": r(struct),
                "tp": float(tp), "tp_r": r(tp), "stop": float(stop)}

        # [P1] 開倉指令用基礎倉位全部（size_factor 取預設 1）；[E4] 下一根開盤市價入場由引擎執行
        return Open(direction, stop=stop, target=tp, indicators=snap, size_factor=1)
