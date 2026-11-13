"""H1 遠端多次測試主結構位逆勢反彈；規則單是唯一交易依據。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr


DEFAULTS = {
    "ema_period": 50,
    "structure_lookback": 250,
    "pivot_wing": 2,
    "min_tests": 2,
    "zone_tolerance": 5,
    "signal_lookback": 32,
    "touch_lookback": 12,
    "atr_period": 14,
    "big_body_atr": 0.8,
    "hammer_shadow_body": 2,
    "hammer_opposite_body": 0.5,
    "hammer_body_range": 0.35,
    "double_tolerance": 5,
    "double_min_gap": 4,
    "stop_buffer": 3,
    "reward_risk": 1.4,
    "entry_start_hour": 18,
    "size_factor": 1.0,
}
# [D1] 規則單指定的點值，不是可調參數。
PIP = 0.0001


class Strategy:
    def __init__(self, **params):
        if set(params) - set(DEFAULTS):
            raise ValueError(f"未知參數：{sorted(set(params) - set(DEFAULTS))}")
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

    def on_bar(self, ctx):
        p = self.params
        # [E3] [P1] 單一持倉、無掛單；[S3] [X2] 保護價不改動，整筆保護單出場。
        if ctx.position is not None or ctx.order is not None:
            return None
        # [F3] 使用判定時刻的紐約民用時間，含夏令時間。
        if ctx.now.tz_convert("America/New_York").hour < p["entry_start_hour"]:
            return None

        # [D1] 固定、已收盤的資料窗口；只經 ctx 取數據。
        hn = max(p["structure_lookback"] + 2 * p["pivot_wing"], p["ema_period"] + 1)
        mn = max(p["signal_lookback"] + 2 * p["pivot_wing"], p["atr_period"] + 1,
                 p["touch_lookback"])
        hb, mb = ctx.bars("H1", hn), ctx.bars("M15", mn)
        if len(hb) < hn or len(mb) < mn:
            return None
        h = {f: ((hb[f"bid_{f}"] + hb[f"ask_{f}"]) / 2).to_numpy()
             for f in ("open", "high", "low", "close")}
        m = {f: ((mb[f"bid_{f}"] + mb[f"ask_{f}"]) / 2).to_numpy()
             for f in ("open", "high", "low", "close")}
        snap = {}

        # 快照只記錄；所有價格類比較都使用 ctx.round_price 的結果。
        def record(name, value):
            raw = float(value)
            rounded = ctx.round_price(raw)
            snap[name], snap[name + "_r"] = raw, rounded
            return rounded

        rounded = {}
        for label, data in (("h1", h), ("m15", m)):
            rounded[label] = {}
            for field, values in data.items():
                rounded[label][field] = np.array([
                    record(f"{label}_{field}_{i}", value) for i, value in enumerate(values)])
                record(f"{label}_{field}", values[-1])
                record(f"{label}_{field}_prev", values[-2])

        # [D1] 固定 H1 窗口內以 SMA 初始化，再用原值遞推 EMA。
        ep = p["ema_period"]
        ema = np.empty(hn - ep + 1)
        ema[0] = h["close"][:ep].mean()
        alpha = 2 / (ep + 1)
        for i in range(1, len(ema)):
            ema[i] = alpha * h["close"][ep + i - 1] + (1 - alpha) * ema[i - 1]
        ema_r = record("ema", ema[-1])
        record("ema_prev", ema[-2])

        # [D2] 僅完整確認的中心；對所有鄰居作嚴格比較，相等不構成分型。
        def pivots(data, field, lookback, low):
            values = data[field]
            wing = p["pivot_wing"]
            centers = np.arange(len(values) - wing - lookback, len(values) - wing)
            valid = np.ones(len(centers), dtype=bool)
            for offset in range(-wing, wing + 1):
                if offset:
                    valid &= (values[centers] < values[centers + offset] if low
                              else values[centers] > values[centers + offset])
            return centers[valid]

        # [D6] 原值計算實體、影線、ATR 與價格乘積，之後取整作比較。
        def candle(i, suffix):
            o, hi, lo, c = (m[f][i] for f in ("open", "high", "low", "close"))
            body, span = abs(c - o), hi - lo
            upper, lower = hi - max(o, c), min(o, c) - lo
            end = len(m["close"]) + i + 1
            a = atr(m["high"][:end], m["low"][:end], m["close"][:end], p["atr_period"])
            raw = {"body": body, "range": span, "upper": upper, "lower": lower,
                   "atr": a, "big_threshold": p["big_body_atr"] * a,
                   "main_shadow_threshold": p["hammer_shadow_body"] * body,
                   "opposite_shadow_threshold": p["hammer_opposite_body"] * body,
                   "body_range_threshold": p["hammer_body_range"] * span}
            return {key: record(key + suffix, value) for key, value in raw.items()}

        candle(-2, "_prev")
        shape = candle(-1, "")
        record("zero", 0)
        zone_tol = record("zone_tolerance_price", p["zone_tolerance"] * PIP)
        double_tol = record("double_tolerance_price", p["double_tolerance"] * PIP)

        for direction in ("long", "short"):
            long = direction == "long"
            field = "low" if long else "high"
            hr, mr = rounded["h1"], rounded["m15"]
            # [F1] [F2] 反向 EMA 位置，等於不成立。
            if not (hr["close"][-1] < ema_r if long else hr["close"][-1] > ema_r):
                continue
            hp = pivots(hr, field, p["structure_lookback"], long)
            if not len(hp):
                continue
            # [D3] 最新同類分型為 L1，最新 H1 收盤須位於突破側。
            l1_index = int(hp[-1])
            l1 = record("l1", h[field][l1_index])
            if not (hr["close"][-1] < l1 if long else hr["close"][-1] > l1):
                continue
            snap["l1_index"] = l1_index

            # [D4] 只聚類早於 L1 的同類中心；每個中心各自作錨。
            old = hp[:-1]
            bodies = (np.minimum(h["open"], h["close"]) if long
                      else np.maximum(h["open"], h["close"]))
            candidates = []
            for anchor in old:
                distances = np.abs(bodies[old] - bodies[anchor])
                distance_r = np.array([record(f"zone_distance_{int(anchor)}_{int(j)}", d)
                                       for j, d in zip(old, distances)])
                group = old[distance_r <= zone_tol]
                if len(group) < p["min_tests"]:
                    continue
                lower = float(h["low"][group].min() if long else bodies[group].min())
                upper = float(bodies[group].max() if long else h["high"][group].max())
                lower_r = record(f"zone_lower_{int(anchor)}", lower)
                upper_r = record(f"zone_upper_{int(anchor)}", upper)
                if (upper_r < l1 if long else lower_r > l1):
                    key = upper_r if long else -lower_r
                    candidates.append((key, int(anchor), lower, upper, len(group)))
            if not candidates:
                continue
            chosen = max(candidates, key=lambda item: (item[0], item[1]))
            _, anchor, lower, upper, tests = chosen
            snap.update(zone_anchor_index=anchor, zone_tests=tests)
            lower_r, upper_r = record("zone_lower", lower), record("zone_upper", upper)

            # [D5] 含端點觸區；最新觸區至信號為觸發段。
            touches = (mr["low"] <= upper_r) & (mr["high"] >= lower_r)
            recent = np.flatnonzero(touches & (np.arange(mn) >= mn - p["touch_lookback"]))
            if not len(recent):
                continue
            trigger_start = int(recent[-1])
            snap["trigger_start_index"] = trigger_start

            # [D7] 最新兩個完整確認分型，頸線區間不含兩中心。
            mp = pivots(mr, field, p["signal_lookback"], long)
            double = False
            first = None
            if len(mp) >= 2:
                first, second = int(mp[-2]), int(mp[-1])
                gap = second - first
                diff = record("double_distance", abs(m[field][second] - m[field][first]))
                record("double_first", m[field][first])
                record("double_second", m[field][second])
                snap.update(double_first_index=first, double_second_index=second, double_gap=gap)
                if gap >= p["double_min_gap"] and second >= mn - p["touch_lookback"]:
                    neck = (m["high"][first + 1:second].max() if long
                            else m["low"][first + 1:second].min())
                    neck_r = record("neckline", neck)
                    record("neckline_prev", neck)
                    cross = (mr["close"][-2] <= neck_r < mr["close"][-1] if long
                             else mr["close"][-2] >= neck_r > mr["close"][-1])
                    double = bool(diff <= double_tol and touches[first] and touches[second] and cross)

            # [D6] [E1] [E2] 陽/陰方向與大實體、錘子/流星；三者任一即可。
            color = (mr["close"][-1] > mr["open"][-1] if long
                     else mr["close"][-1] < mr["open"][-1])
            big = color and shape["body"] >= shape["big_threshold"]
            main, opposite = ("lower", "upper") if long else ("upper", "lower")
            hammer = (color and shape["range"] > 0
                      and shape[main] >= shape["main_shadow_threshold"]
                      and shape[opposite] <= shape["opposite_shadow_threshold"]
                      and shape["body"] <= shape["body_range_threshold"])
            if not (double or hammer or big):
                continue

            # [E3] 雙形態優先，其次影線、再大實體；僅影響止損參考段。
            start = first if double else trigger_start
            snap.update(pattern="double" if double else "hammer" if hammer else "big",
                        stop_start_index=start)
            # [S1] [S2] [S3] 原值極值外加緩衝；開倉後維持不變。
            swing = float(m[field][start:].min() if long else m[field][start:].max())
            sign = 1 if long else -1
            stop = swing - sign * p["stop_buffer"] * PIP
            # [X1] [X2] 信號中間收盤價計算固定風險回報目標，原值提交。
            close = float(m["close"][-1])
            risk = sign * (close - stop)
            target = close + sign * p["reward_risk"] * risk
            record("swing", swing)
            record("risk", risk)
            stop_r, target_r = record("stop", stop), record("target", target)
            close_r = record("close", close)
            record("close_prev", m["close"][-2])
            # [E3] 比較前取整，止損止盈須嚴格分居參考價兩側。
            if not (stop_r < close_r < target_r if long else target_r < close_r < stop_r):
                continue
            # [P1] 使用平台基礎倉位的固定比例；不加倉、不分批退出。
            return Open(direction, stop=stop, target=target, indicators=snap,
                        size_factor=p["size_factor"])
        return None
