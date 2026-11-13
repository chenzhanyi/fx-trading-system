"""H1 EMA 順勢突破回踩；唯一依據為同目錄規則單。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "ema_period": 50,
    "ema_history": 250,
    "structure_lookback": 120,
    "pivot_span": 2,
    "min_tests": 2,
    "zone_tolerance_points": 3,
    "body_ratio": 0.65,
    "wick_ratio": 0.15,
    "stop_buffer_points": 3,
    "entry_start_hour": 18,
    "entry_end_hour": 24,
    "reward_ratio": 1.4,
    "risk_percent": 1,
    "size_factor": 1,
}

# 基本信息的點單位，非可調參數。
POINT = 0.0001


class Strategy:
    title = "H1 50 EMA 順勢突破回踩支阻轉換區"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 為固定參數，必須等於 {DEFAULTS[name]}")
        # 所有參數固定；使用表內原型，避免整數窗口被浮點覆寫。
        self.zone = None
        self.last_time = None
        self.started = False

    def price_snapshot(self, ctx, values):
        """僅記錄，不參與判定。"""
        out = {}
        for name, value in values.items():
            out[name] = float(value)
            out[name + "_r"] = ctx.round_price(float(value))
        return out

    def update_zone(self, ctx, mid, rounded, times, i):
        # [D4] 先檢查舊區失效，再找新突破，最後才標記回踩。
        r = ctx.round_price
        if self.zone is not None:
            z = self.zone
            invalid = (rounded["close"][i] > r(z["upper"]) if z["direction"] == "short"
                       else rounded["close"][i] < r(z["lower"]))
            if invalid:
                self.zone = None

        # [D3] 當前根不在結構窗口；左右確認根都必須在窗口內。
        p = self.params
        start = i - p["structure_lookback"]
        span = p["pivot_span"]
        candidates = []
        if start >= 0:
            for direction, field in (("short", "low"), ("long", "high")):
                pivots = []
                for j in range(start + span, i - span):
                    neighbors = np.concatenate((rounded[field][j - span:j],
                                                rounded[field][j + 1:j + span + 1]))
                    pivot = (np.all(rounded[field][j] < neighbors) if direction == "short"
                             else np.all(rounded[field][j] > neighbors))
                    if pivot:
                        pivots.append(j)
                if not pivots:
                    continue
                indices = np.asarray(pivots, dtype=int)
                edges = (np.minimum(mid["open"][indices], mid["close"][indices])
                         if direction == "short" else
                         np.maximum(mid["open"][indices], mid["close"][indices]))
                tolerance = p["zone_tolerance_points"] * POINT
                for anchor, edge in zip(indices, edges):
                    distances = np.abs(edges - edge)
                    members = indices[np.asarray([r(float(d)) <= r(tolerance) for d in distances])]
                    if len(members) < p["min_tests"]:
                        continue
                    member_edges = (np.minimum(mid["open"][members], mid["close"][members])
                                    if direction == "short" else
                                    np.maximum(mid["open"][members], mid["close"][members]))
                    lower = (float(np.min(mid["low"][members])) if direction == "short"
                             else float(np.min(member_edges)))
                    upper = (float(np.max(member_edges)) if direction == "short"
                             else float(np.max(mid["high"][members])))
                    # [D4] 收盤嚴格越過外沿，前收盤包含相等。
                    broken = (rounded["close"][i - 1] >= r(lower) > rounded["close"][i]
                              if direction == "short" else
                              rounded["close"][i - 1] <= r(upper) < rounded["close"][i])
                    if broken:
                        candidates.append((times[int(members[-1])], times[int(anchor)],
                                           direction, lower, upper, int(anchor), members.tolist(),
                                           indices.tolist(), edges.tolist(), distances.tolist()))

        if candidates:
            # [D3] 雙向一起按最近測試、錨時刻排序，最多鎖定一區。
            chosen = max(candidates, key=lambda candidate: candidate[:2])
            (_, _, direction, lower, upper, anchor, members,
             pivots, edges, distances) = chosen
            evidence = self.price_snapshot(ctx, {
                "break_close": mid["close"][i], "break_close_prev": mid["close"][i - 1],
                "zone_lower": lower, "zone_upper": upper,
                "zone_tolerance": p["zone_tolerance_points"] * POINT,
            })
            # [D3] 保存突破所用完整結構窗口，含樞紐鄰根，方便核對。
            evidence["structure"] = {
                "close_times": [str(t) for t in times[start:i]],
                "anchor_time": str(times[anchor]),
                "member_times": [str(times[j]) for j in members],
                "pivot_times": [str(times[j]) for j in pivots],
                "body_edges": edges,
                "body_edges_r": [r(edge) for edge in edges],
                "anchor_distances": distances,
                "anchor_distances_r": [r(distance) for distance in distances],
            }
            for field in mid:
                evidence["structure"][field] = mid[field][start:i].tolist()
                evidence["structure"][field + "_r"] = rounded[field][start:i].tolist()
            self.zone = {"direction": direction, "lower": lower, "upper": upper,
                         "break_time": times[i], "retested": False, "evidence": evidence}
            return  # [D4] 新突破當根不算回踩。

        if self.zone is not None:
            z = self.zone
            if rounded["high"][i] >= r(z["lower"]) and rounded["low"][i] <= r(z["upper"]):
                # [D4] 端點接觸也算回踩，標記持續保留。
                z["retested"] = True
                z["retest_time"] = str(times[i])
                z["retest_evidence"] = self.price_snapshot(ctx, {
                    "retest_high": mid["high"][i], "retest_low": mid["low"][i],
                    "retest_close": mid["close"][i],
                    "retest_high_prev": mid["high"][i - 1],
                    "retest_low_prev": mid["low"][i - 1],
                    "retest_close_prev": mid["close"][i - 1],
                })

    def on_bar(self, ctx):
        p = self.params
        # [D1] [D2] 僅取已收盤 H1；EMA 窗口不足不判定。
        need = max(p["ema_history"], p["structure_lookback"] + 1)
        bars = ctx.bars("H1", need)
        if len(bars) < need:
            return None
        times = bars["close_time"].tolist()
        if self.last_time is not None and times[-1] <= self.last_time:
            return None  # [D4] 每根只處理一次。
        mid = {field: ((bars["bid_" + field] + bars["ask_" + field]) / 2).to_numpy()
               for field in ("open", "high", "low", "close")}
        rounded = {field: np.asarray([ctx.round_price(float(v)) for v in values])
                   for field, values in mid.items()}

        if ctx.position is not None:
            # [D4] 持倉中不建立或保留區域。[S2] [X3] 保護價不移動，無其他出場。
            self.zone = None
            self.started = True
            self.last_time = times[-1]
            return None

        if not self.started:
            # [D4] 啟動只重播具有完整結構窗口的時點，不在重播中入場。
            for i in range(p["structure_lookback"], len(bars) - 1):
                self.update_zone(ctx, mid, rounded, times, i)
            self.started = True
        else:
            # [D4] 之後逐根更新；正常每次僅有最新的一根。
            for i in range(p["structure_lookback"], len(bars) - 1):
                if times[i] > self.last_time:
                    self.update_zone(ctx, mid, rounded, times, i)
        self.update_zone(ctx, mid, rounded, times, len(bars) - 1)
        self.last_time = times[-1]
        if self.zone is None or not self.zone["retested"]:
            return None  # [E1] [E3] 必須有突破後的有效回踩。

        # [D1] [D2] 最近固定窗口，首 ema_period 根均值初始化後遞推。
        closes = mid["close"][-p["ema_history"]:]
        ema = float(np.mean(closes[:p["ema_period"]]))
        alpha = 2 / (p["ema_period"] + 1)
        for value in closes[p["ema_period"]:]:
            ema = alpha * float(value) + (1 - alpha) * ema

        o, h, low, c = (float(mid[field][-1]) for field in ("open", "high", "low", "close"))
        cr, op = rounded["close"][-1], rounded["open"][-1]
        full = h - low
        if full <= 0:
            return None  # [E2] [E4] 全長必須嚴格大於零，比例用原始 OHLC。
        body = abs(c - o) / full
        lower_wick = (min(o, c) - low) / full
        upper_wick = (h - max(o, c)) / full
        short = self.zone["direction"] == "short"
        if short:
            momentum = (cr < rounded["low"][-2] and cr < op and
                        body >= p["body_ratio"] and lower_wick <= p["wick_ratio"])  # [E1] [E2]
            trend = cr < ctx.round_price(ema)  # [F1]
        else:
            momentum = (cr > rounded["high"][-2] and cr > op and
                        body >= p["body_ratio"] and upper_wick <= p["wick_ratio"])  # [E3] [E4]
            trend = cr > ctx.round_price(ema)  # [F1]
        # [F2] Etc/GMT+5 是固定 UTC−05:00，沒有夏令時間。
        hour = times[-1].tz_convert("Etc/GMT+5").hour
        if not (momentum and trend and p["entry_start_hour"] <= hour < p["entry_end_hour"]):
            return None

        z = self.zone
        # [S1] [S2] 區外緩衝，保留原值並與入場同時送出。
        buffer = p["stop_buffer_points"] * POINT
        stop = z["upper"] + buffer if short else z["lower"] - buffer
        risk = stop - c if short else c - stop  # [X2] 中間收盤參考風險。
        self.zone = None  # [D4] [X2] 入場嘗試或非正風險均消耗區域。
        if ctx.round_price(risk) <= 0:
            return None
        target = c - p["reward_ratio"] * risk if short else c + p["reward_ratio"] * risk  # [X1] [X2]

        snapshot = self.price_snapshot(ctx, {
            **{field: mid[field][-1] for field in mid},
            **{field + "_prev": mid[field][-2] for field in mid},
            "ema": ema, "zone_lower": z["lower"], "zone_upper": z["upper"],
            "reference_risk": risk, "stop": stop, "target": target,
        })
        snapshot.update({"body_length": abs(c - o), "full_length": full,
                         "body_ratio": body, "lower_wick_ratio": lower_wick,
                         "upper_wick_ratio": upper_wick,
                         "body_ratio_threshold": p["body_ratio"], "wick_ratio_threshold": p["wick_ratio"],
                         "entry_hour_est": hour, "entry_start_hour": p["entry_start_hour"],
                         "entry_end_hour": p["entry_end_hour"],
                         "break_time": str(z["break_time"]), "break_evidence": z["evidence"],
                         "retest_time": z["retest_time"], "retest_evidence": z["retest_evidence"]})
        # [P1] 基礎每筆權益風險 risk_percent 是規則指定的回測設定，由引擎計手數。
        # [P2] 全部有效信號均採相同 size_factor。
        return Open("short" if short else "long", stop=stop, target=target,
                    indicators=snapshot, size_factor=p["size_factor"])
