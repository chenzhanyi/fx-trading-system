"""順勢訂單塊三步過濾與一分鐘確認；僅實現本目錄規則單。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "history_bars": 240,
    "swing_span": 2,
    "stop_buffer_points": 0.1,
    "min_rr": 5,
    "size_factor": 1,
}

# [S2] 基本信息指定的點價值，為單位換算而非可調參數。
POINT = float("0.0001")
FIELDS = ("open", "high", "low", "close")


class Strategy:
    title = "順勢訂單塊三步過濾與一分鐘確認"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        # [D1] [D2] [S2] [X1] [P1] 參數表各項均固定，拒絕布林冒充數字。
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 固定為 {default}")
            self.params[name] = default
        # [D7] [E4] 只保留待用區域及已發單區域；已用區域不能重用。
        self.zone = None
        self.order_zone = None
        self.last_h1 = None
        # [D1] 取整緩存只保存先前已看見的當期窗口。
        self.cache = {}

    def data(self, ctx, tf):
        # [D1] 僅取各週期最近 history_bars 根已收盤資料，中間價 OHLC。
        bars = ctx.bars(tf, self.params["history_bars"])
        times = bars["open_time"].to_numpy()
        closes = bars["close_time"].to_numpy()
        raw = np.column_stack([
            ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
            for field in FIELDS
        ])
        rounded = np.empty_like(raw)
        reuse = np.zeros(len(bars), dtype=bool)
        old = self.cache.get(tf)
        if old is not None and len(old["time"]):
            indices = np.searchsorted(old["time"], times)
            safe = np.minimum(indices, len(old["time"]) - 1)
            reuse = (indices < len(old["time"])) & (old["time"][safe] == times)
            rounded[reuse] = old["r"][safe[reuse]]
        # [D1] 只對新增 K 線調用平台取整，並非逐次重算整個 M1 窗口。
        for i in np.flatnonzero(~reuse):
            rounded[i] = [ctx.round_price(float(value)) for value in raw[i]]
        data = {"time": times, "close_time": closes, "raw": raw, "r": rounded}
        self.cache[tf] = data
        return data

    def swings(self, data):
        # [D2] 中心及左右窗口均須在本次 D1 窗口內；向量化嚴格分形。
        span = self.params["swing_span"]
        high = data["r"][:, FIELDS.index("high")]
        low = data["r"][:, FIELDS.index("low")]
        width = span * 2 + 1
        if len(high) < width:
            return np.array([], dtype=int), np.array([], dtype=int)
        hw = np.lib.stride_tricks.sliding_window_view(high, width)
        lw = np.lib.stride_tricks.sliding_window_view(low, width)
        highs = ((hw[:, span] > hw[:, :span].max(axis=1))
                 & (hw[:, span] > hw[:, span + 1:].max(axis=1)))
        lows = ((lw[:, span] < lw[:, :span].min(axis=1))
                & (lw[:, span] < lw[:, span + 1:].min(axis=1)))
        return np.flatnonzero(highs) + span, np.flatnonzero(lows) + span

    def before(self, data, swings, when):
        # [D3] [D6] a 開盤前已完成右側確認；嚴格排除同時刻確認。
        span = self.params["swing_span"]
        return tuple(indices[data["close_time"][indices + span] < when]
                     for indices in swings)

    def trend(self, data, swings):
        # [D3] 最近兩個高點與最近兩個低點必須同向嚴格推進。
        highs, lows = swings
        if len(highs) < 2 or len(lows) < 2:
            return None
        high = data["r"][highs[-2:], FIELDS.index("high")]
        low = data["r"][lows[-2:], FIELDS.index("low")]
        if high[-1] > high[-2] and low[-1] > low[-2]:
            return "long"
        if high[-1] < high[-2] and low[-1] < low[-2]:
            return "short"
        return None

    def pattern(self, data, swings):
        # [D4] [D5] a、b、c 為最後三根；a 反色，b/c 同向，首尾留缺口。
        a = len(data["time"]) - (2 + 1)
        b, c = a + 1, a + 2
        op, hi, lo, cl = (FIELDS.index(field) for field in FIELDS)
        r = data["r"]
        direction = None
        if (r[a, cl] < r[a, op] and r[b, cl] > r[b, op]
                and r[c, cl] > r[c, op] and r[c, lo] > r[a, hi]):
            direction = "long"
        elif (r[a, cl] > r[a, op] and r[b, cl] < r[b, op]
                and r[c, cl] < r[c, op] and r[c, hi] < r[a, lo]):
            direction = "short"
        if direction is None:
            return None
        prior = self.before(data, swings, data["time"][a])
        if not len(prior[0]) or not len(prior[1]):  # [D6] 缺基準不成立。
            return None
        high, low = prior[0][-1], prior[1][-1]
        # [D6] 凍結 a 前最近已確認高低點；掃過並收回，c 收盤突破。
        if direction == "long":
            valid = (r[a, lo] < r[low, lo] < r[a, cl]
                     and r[c, cl] > r[high, hi])
        else:
            valid = (r[a, hi] > r[high, hi] > r[a, cl]
                     and r[c, cl] < r[low, lo])
        if not valid:
            return None
        return {"direction": direction, "a": a, "prior": prior,
                "high": high, "low": low}

    def record_bar(self, snap, prefix, data, index):
        # [D1] 核對快照不參與任何判斷，原值及平台取整值成對保存。
        for col, field in enumerate(FIELDS):
            key = f"{prefix}_{field}"
            snap[key] = float(data["raw"][index, col])
            snap[f"{key}_r"] = float(data["r"][index, col])
        snap[f"{prefix}_open_time"] = str(data["time"][index])
        snap[f"{prefix}_close_time"] = str(data["close_time"][index])

    def record_swings(self, snap, prefix, data, swings):
        # [D2] 保存實際使用波段及其完整左右確認資料，便於核對嚴格比較。
        span = self.params["swing_span"]
        for side, indices in zip(("high", "low"), swings):
            for number, index in enumerate(indices):
                for offset in range(-span, span + 1):
                    self.record_bar(snap, f"{prefix}_{side}_{number}_offset_{offset}",
                                    data, index + offset)

    def record_pattern(self, prefix, data, pattern):
        # [D5] [D6] 記錄 a/b/c、凍結基準及形態前趨勢。
        snap = {}
        for offset, name in enumerate(("a", "b", "c")):
            self.record_bar(snap, f"{prefix}_{name}", data, pattern["a"] + offset)
        self.record_swings(snap, f"{prefix}_prior", data,
                           tuple(indices[-2:] for indices in pattern["prior"]))
        return snap

    def on_bar(self, ctx):
        # [D1] [E1] 固定 EURUSD/M1 判定，不宣告其他可調優週期。
        if ctx.timeframe != "M1" or ctx.symbol != "EURUSD":
            raise ValueError("本策略僅適用 EURUSD / M1")
        m1 = self.data(ctx, "M1")
        h1 = self.data(ctx, "H1")
        h1_time = h1["close_time"][-1] if len(h1["time"]) else None
        new_h1 = h1_time is not None and h1_time != self.last_h1
        self.last_h1 = h1_time
        # [D7] [F4] [S2] [X2] 持倉忽略新區域，止損止盈固定，無主動平倉。
        if ctx.position is not None:
            self.zone = None
            self.order_zone = None
            return None
        # [E4] 掛單已成交、取消或被拒，所屬區域仍然已消耗。
        if ctx.order is None:
            self.order_zone = None
        hs = self.swings(h1)
        current_trend = self.trend(h1, hs)
        active = self.order_zone if ctx.order is not None else self.zone
        # [F4] 每次先查現有區域，撤單當次不再發其他指令。
        if active is not None and len(m1["time"]):
            close_r = m1["r"][-1, FIELDS.index("close")]
            invalid = current_trend != active["direction"]
            if active["direction"] == "long":
                invalid = invalid or close_r < active["low_r"]
            else:
                invalid = invalid or close_r > active["high_r"]
            if invalid:
                self.zone = None
                self.order_zone = None
                if ctx.order is not None:
                    return CancelOrder("H1 區域價格或趨勢失效")
        # [D1] 任一窗口不足，不辨識新形態、不發新掛單。
        need = self.params["history_bars"]
        if len(m1["time"]) < need or len(h1["time"]) < need:
            return None
        if ctx.order is not None:  # [F4] 有效掛單不改價、不改止損止盈。
            return None
        hi, lo = FIELDS.index("high"), FIELDS.index("low")
        # [D7] 只接受本次剛收盤的 H1 c，歷史形態永不重新登記。
        if new_h1 and h1_time == ctx.now:
            pattern = self.pattern(h1, hs)
            if pattern is not None:
                direction = pattern["direction"]
                # [F1] 登記要求形態前趨勢同向；[F2] 掃流動性、[F3] 缺口及突破。
                if self.trend(h1, pattern["prior"]) == direction:
                    a = pattern["a"]
                    self.zone = {
                        "direction": direction, "low": float(h1["raw"][a, lo]),
                        "high": float(h1["raw"][a, hi]),
                        "low_r": float(h1["r"][a, lo]),
                        "high_r": float(h1["r"][a, hi]),
                        "confirmed": h1_time, "touch": None,
                        "snapshot": self.record_pattern("h1", h1, pattern),
                    }
        zone = self.zone
        if zone is None:
            return None
        # [F1] [F4] 新區域亦須滿足當前趨勢，收盤未越過遠端。
        close_r = m1["r"][-1, FIELDS.index("close")]
        if (current_trend != zone["direction"]
                or (zone["direction"] == "long" and close_r < zone["low_r"])
                or (zone["direction"] == "short" and close_r > zone["high_r"])):
            self.zone = None
            return None
        # [D7] 確認之後的 M1 區間相交（含相等）才記首次觸及。
        if (zone["touch"] is None and m1["close_time"][-1] > zone["confirmed"]
                and m1["r"][-1, hi] >= zone["low_r"]
                and m1["r"][-1, lo] <= zone["high_r"]):
            zone["touch"] = m1["close_time"][-1]
            self.record_bar(zone["snapshot"], "first_touch", m1, -1)
        if zone["touch"] is None:
            return None
        # [E2] [E3] M1 形態須同向，a 開始於首次觸及收盤之後且完全包含於 H1 區域。
        micro = self.pattern(m1, self.swings(m1))
        if micro is None or micro["direction"] != zone["direction"]:
            return None
        a = micro["a"]
        if (m1["time"][a] < zone["touch"] or m1["r"][a, lo] < zone["low_r"]
                or m1["r"][a, hi] > zone["high_r"]):
            return None
        direction = zone["direction"]
        # [E4] 近端回撤單；[S1] [S2] 止損放在 a 極值外，提交原值。
        long = direction == "long"
        price = float(m1["raw"][a, hi if long else lo])
        buffer = self.params["stop_buffer_points"] * POINT
        stop = float(m1["raw"][a, lo if long else hi]) + (-buffer if long else buffer)
        price_r, stop_r = ctx.round_price(price), ctx.round_price(stop)
        # [X1] [X2] 最新 H1 確認波段中，選掛單價有利方向最近價格。
        candidates = hs[0] if long else hs[1]
        field = hi if long else lo
        values_r = h1["r"][candidates, field]
        eligible = candidates[values_r > price_r] if long else candidates[values_r < price_r]
        if not len(eligible):
            return None
        target_values_r = h1["r"][eligible, field]
        target_index = eligible[np.argmin(target_values_r) if long else np.argmax(target_values_r)]
        target = float(h1["raw"][target_index, field])
        target_r = ctx.round_price(target)
        # [F4] 價格兩側比較先取整；[X2] 距離及 RR 明確使用原值，不取整。
        side = 1 if long else -1
        risk, reward = (price - stop) * side, (target - price) * side
        if ((price_r - stop_r) * side <= 0 or (target_r - price_r) * side <= 0
                or risk <= 0 or reward <= 0):
            return None
        rr = reward / risk
        if rr < self.params["min_rr"]:
            return None
        snap = dict(zone["snapshot"])
        snap.update(self.record_pattern("m1", m1, micro))
        self.record_bar(snap, "current", m1, -1)
        self.record_bar(snap, "prev", m1, -2)
        self.record_swings(snap, "h1_current_trend", h1,
                           tuple(indices[-2:] for indices in hs))
        # [X2] 快照包括目標候選及其確認窗口，保留目標選取的比較依據。
        self.record_swings(snap, "h1_target_candidates", h1,
                           (hs[0], np.array([], dtype=int)) if long
                           else (np.array([], dtype=int), hs[1]))
        for name, value in (("price", price), ("stop", stop), ("target", target),
                            ("zone_low", zone["low"]), ("zone_high", zone["high"])):
            snap[name] = value
            snap[f"{name}_r"] = ctx.round_price(value)
        snap.update(risk=risk, reward=reward, rr=rr, min_rr=self.params["min_rr"],
                    direction=direction, confirmed=str(zone["confirmed"]),
                    first_touch=str(zone["touch"]))
        # [E4] 發出即消耗；拒單、撤單、平倉後皆不重用。
        self.zone = None
        self.order_zone = zone
        # [P1] 只用平台基礎倉位乘固定 size_factor，不加倉。
        return PlaceOrder(kind="limit", direction=direction, price=price, stop=stop,
                          target=target, size_factor=self.params["size_factor"],
                          indicators=snap)
