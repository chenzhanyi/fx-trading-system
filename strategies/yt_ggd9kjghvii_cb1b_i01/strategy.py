"""RSI 極端區背離與趨勢線突破回踩；交易規則以旁註編號對應規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "rsi_period": 14,
    "rsi_flat_value": 50,
    "swing_span": 2,
    "rsi_upper": 70,
    "rsi_lower": 30,
    "retest_bars": 1,
    "stop_buffer": 0.1,
    "reward_ratio": 2,
    "position_fraction": 1,
}

# [D2] RSI 百分制的固定定義，不是策略參數。
RSI_SCALE = float("100")
# [S2] 基本信息明定的 EURUSD 點值，僅作單位換算。
POINT_PRICE = float("0.0001")


class Strategy:
    title = "RSI 極端區背離與趨勢線突破回踩"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義的參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, expected in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != expected):
                raise ValueError(f"{name} 為固定參數，只接受 {expected}")
            p[name] = int(value) if isinstance(expected, int) else float(value)

        self.params = p
        # [D1] 完整初始化窗口與固定長度的擺點確認緩衝。
        self.need = max(p["rsi_period"] + 1, p["swing_span"] * 2 + 1)
        self.swing_window = p["swing_span"] * 2 + 1
        self.last_close_time = None
        self.bar_index = -1
        self.recent = []
        # [D2] RSI 初值只用最早的指定次數變動，之後永久遞推。
        self.previous_close = None
        self.change_count = 0
        self.gain_sum = 0
        self.loss_sum = 0
        self.average_gain = None
        self.average_loss = None
        # [D3] 按中心時間保存所有已確認擺點。
        self.swing_highs = []
        self.swing_lows = []
        # [D4] 最新背離端點序號以內的反向擺點錨點快照。
        self.long_anchors = None
        self.short_anchors = None
        # [E2] [E3] [E4] 單一、凍結的突破等待狀態。
        self.pending = None

    def advance(self, ctx, open_time, close_time, high, low, close):
        """僅推進一根尚未處理的已收盤 M15。"""
        p = self.params
        self.bar_index += 1                                      # [D1]
        self.last_close_time = close_time
        rsi = None
        # [D2] 變動量及 Wilder 運算使用原始中間價，不作比較取整。
        if self.previous_close is not None:
            change = close - self.previous_close
            gain = max(change, 0)
            loss = max(-change, 0)
            if self.change_count < p["rsi_period"]:
                self.gain_sum += gain
                self.loss_sum += loss
                self.change_count += 1
                if self.change_count == p["rsi_period"]:
                    self.average_gain = self.gain_sum / p["rsi_period"]
                    self.average_loss = self.loss_sum / p["rsi_period"]
            else:
                self.average_gain = (
                    self.average_gain * (p["rsi_period"] - 1) + gain
                ) / p["rsi_period"]
                self.average_loss = (
                    self.average_loss * (p["rsi_period"] - 1) + loss
                ) / p["rsi_period"]
            if self.average_gain is not None:
                if self.average_loss == 0:
                    rsi = RSI_SCALE if self.average_gain > 0 else p["rsi_flat_value"]
                elif self.average_gain == 0:
                    rsi = 0
                else:
                    rsi = RSI_SCALE - RSI_SCALE / (
                        1 + self.average_gain / self.average_loss
                    )
        self.previous_close = close

        # [D1] [D3] 比較用取整值與計算用原值並存。
        bar = {
            "index": self.bar_index, "open_time": open_time, "close_time": close_time,
            "high": high, "high_r": ctx.round_price(high),
            "low": low, "low_r": ctx.round_price(low),
            "close": close, "close_r": ctx.round_price(close),
            "rsi": rsi, "rsi_r": None if rsi is None else ctx.round_price(rsi),
        }
        self.recent.append(bar)
        if len(self.recent) > self.swing_window:
            del self.recent[0]
        if len(self.recent) < self.swing_window:
            return
        center = self.recent[p["swing_span"]]
        if center["rsi"] is None:                                # [D2] [D3]
            return

        # [D3] swing_span 固定為 2；只確認這次新完成右側的單一中心。
        # 直接比較其四個鄰點，不重掃已確認擺點或歷史窗口。
        high_limit = max(self.recent[0]["high_r"], self.recent[1]["high_r"],
                         self.recent[-2]["high_r"], self.recent[-1]["high_r"])
        low_limit = min(self.recent[0]["low_r"], self.recent[1]["low_r"],
                        self.recent[-2]["low_r"], self.recent[-1]["low_r"])
        is_high = center["high_r"] > high_limit
        is_low = center["low_r"] < low_limit
        if is_high:
            self.swing_highs.append({
                "index": center["index"], "open_time": center["open_time"],
                "close_time": center["close_time"],
                "price": center["high"], "price_r": center["high_r"],
                "rsi": center["rsi"], "rsi_r": center["rsi_r"],
            })
        if is_low:
            self.swing_lows.append({
                "index": center["index"], "open_time": center["open_time"],
                "close_time": center["close_time"],
                "price": center["low"], "price_r": center["low_r"],
                "rsi": center["rsi"], "rsi_r": center["rsi_r"],
            })

        # [D3] [D4] 兩類先一同登記，故同中心的反向擺點亦可作錨點。
        # 確認延遲相同；此刻保存的最近兩點恰為不晚於本中心的最近兩點。
        if is_low:
            self.long_anchors = (tuple(self.swing_highs[-2:])
                                 if len(self.swing_highs) >= 2 else None)
        if is_high:
            self.short_anchors = (tuple(self.swing_lows[-2:])
                                  if len(self.swing_lows) >= 2 else None)

    def line_value(self, anchors, index):
        # [D4] 用原始錨點價格及實際 K 線序號計算直線。
        first, second = anchors
        return first["price"] + (second["price"] - first["price"]) * (
            index - first["index"]
        ) / (second["index"] - first["index"])

    def add_value(self, snapshot, name, raw, rounded):
        """快照只記錄，取整結果沿用判定時已算出的值。"""
        snapshot[name] = float(raw)
        snapshot[name + "_r"] = float(rounded)

    def bar_snapshot(self, current, previous):
        snapshot = {}
        for name in ("high", "low", "close", "rsi"):
            if current[name] is not None:
                self.add_value(snapshot, name, current[name], current[name + "_r"])
            if previous[name] is not None:
                self.add_value(snapshot, name + "_prev", previous[name],
                               previous[name + "_r"])
        snapshot["bar_index"] = current["index"]
        snapshot["bar_index_prev"] = previous["index"]
        return snapshot

    def candidate(self, ctx, direction, current, previous):
        p = self.params
        # [D5] 只配最近兩個同類擺點，不另找更早的配對。
        if direction == "long":
            swings, anchors = self.swing_lows, self.long_anchors
        else:
            swings, anchors = self.swing_highs, self.short_anchors
        if len(swings) < 2 or anchors is None:
            return None
        first, second = swings[-2], swings[-1]
        anchor_first, anchor_second = anchors
        if direction == "long":
            divergence = (second["price_r"] < first["price_r"]
                          and second["rsi_r"] > first["rsi_r"])   # [D5]
            limit = p["rsi_lower"]
            limit_r = ctx.round_price(limit)
            extreme = first["rsi_r"] < limit_r and second["rsi_r"] < limit_r  # [F2]
            slope = anchor_second["price_r"] < anchor_first["price_r"]  # [D4]
        else:
            divergence = (second["price_r"] > first["price_r"]
                          and second["rsi_r"] < first["rsi_r"])   # [D5]
            limit = p["rsi_upper"]
            limit_r = ctx.round_price(limit)
            extreme = first["rsi_r"] > limit_r and second["rsi_r"] > limit_r  # [F2]
            slope = anchor_second["price_r"] > anchor_first["price_r"]  # [D4]
        if not (divergence and extreme and slope):               # [F1] [F2]
            return None

        line_prev = self.line_value(anchors, previous["index"])  # [D4]
        line = self.line_value(anchors, current["index"])
        line_prev_r, line_r = ctx.round_price(line_prev), ctx.round_price(line)
        if direction == "long":
            breakout = previous["close_r"] <= line_prev_r and current["close_r"] > line_r  # [E2]
        else:
            breakout = previous["close_r"] >= line_prev_r and current["close_r"] < line_r  # [E3]
        if not breakout:
            return None

        snapshot = self.bar_snapshot(current, previous)
        self.add_value(snapshot, "line", line, line_r)
        self.add_value(snapshot, "line_prev", line_prev, line_prev_r)
        self.add_value(snapshot, "divergence_price", second["price"], second["price_r"])
        self.add_value(snapshot, "divergence_price_prev", first["price"], first["price_r"])
        self.add_value(snapshot, "divergence_rsi", second["rsi"], second["rsi_r"])
        self.add_value(snapshot, "divergence_rsi_prev", first["rsi"], first["rsi_r"])
        self.add_value(snapshot, "anchor_price", anchor_second["price"], anchor_second["price_r"])
        self.add_value(snapshot, "anchor_price_prev", anchor_first["price"], anchor_first["price_r"])
        self.add_value(snapshot, "rsi_limit", limit, limit_r)
        snapshot["divergence_index"] = second["index"]
        snapshot["divergence_index_prev"] = first["index"]
        snapshot["divergence_time"] = str(second["open_time"])
        snapshot["divergence_time_prev"] = str(first["open_time"])
        snapshot["anchor_index"] = anchor_second["index"]
        snapshot["anchor_index_prev"] = anchor_first["index"]
        snapshot["anchor_time"] = str(anchor_second["open_time"])
        snapshot["anchor_time_prev"] = str(anchor_first["open_time"])
        # [E1] [E2] [E3] [F2] 保存配對、極端區檢查及直線，本次不開倉。
        return {"direction": direction, "index": current["index"],
                "pair": (first, second), "anchors": anchors,
                "extreme_passed": extreme, "snapshot": snapshot}

    def decide(self, ctx, bid_low, ask_high, bid_close, ask_close):
        p = self.params
        current, previous = self.recent[-1], self.recent[-2]
        if ctx.position is not None:
            self.pending = None                                 # [E4]
            # [S2] [X2] [X3] 只沿用初始止損及固定目標，不發修改或平倉指令。
            return None

        if self.pending is not None:
            waiting = self.pending
            retest_index = waiting["index"] + p["retest_bars"]   # [E2] [E3]
            if current["index"] < retest_index:
                return None                                     # [E4] 不替換等待狀態
            self.pending = None                                 # [E4] 回踩只處理一次
            if current["index"] != retest_index or ctx.order is not None:
                return None                                     # [E4]
            anchors = waiting["anchors"]                        # [D4] 凍結錨點
            line = self.line_value(anchors, current["index"])
            line_r = ctx.round_price(line)
            if waiting["direction"] == "long":
                retest = current["low_r"] <= line_r and current["close_r"] > line_r  # [E2]
            else:
                retest = current["high_r"] >= line_r and current["close_r"] < line_r  # [E3]
            if not retest:
                return None                                     # [E2] [E3] [E4]

            # [E1] [F1] [F2] 回踩完成；沿用突破時通過檢查的背離配對。
            snapshot = self.bar_snapshot(current, previous)
            self.add_value(snapshot, "line", line, line_r)
            line_prev = self.line_value(anchors, previous["index"])
            self.add_value(snapshot, "line_prev", line_prev, ctx.round_price(line_prev))
            for name, value in waiting["snapshot"].items():
                snapshot["breakout_" + name] = value
            snapshot["extreme_passed"] = waiting["extreme_passed"]
            snapshot["breakout_index"] = waiting["index"]
            snapshot["retest_index"] = current["index"]

            # [S1] [S2] 回踩根指定報價側端點之外，原值交給引擎。
            buffer_price = p["stop_buffer"] * POINT_PRICE
            if waiting["direction"] == "long":
                stop = bid_low - buffer_price
                reference = ask_close
                risk = reference - stop                         # [X1] [X2]
                target = reference + p["reward_ratio"] * risk
                snapshot["stop_basis"] = bid_low
            else:
                stop = ask_high + buffer_price
                reference = bid_close
                risk = stop - reference                         # [X1] [X2]
                target = reference - p["reward_ratio"] * risk
                snapshot["stop_basis"] = ask_high
            snapshot["reference_entry"] = reference
            snapshot["reference_risk"] = risk
            snapshot["stop"] = stop
            snapshot["target"] = target
            # [E4] 已清除等待狀態，拒單亦不重送；本次不搜尋新突破。
            # [P1] 兩方向均使用平台基礎倉位的固定比例。
            return Open(waiting["direction"], stop=stop, target=target,
                        size_factor=p["position_fraction"], indicators=snapshot)

        if ctx.order is not None:                                # [E4]
            return None
        long_candidate = self.candidate(ctx, "long", current, previous)
        short_candidate = self.candidate(ctx, "short", current, previous)
        if long_candidate is not None and short_candidate is not None:
            # [E4] 比較第二個背離中心時刻；相同時兩方向均不登記。
            long_time = long_candidate["pair"][-1]["open_time"]
            short_time = short_candidate["pair"][-1]["open_time"]
            if long_time > short_time:
                self.pending = long_candidate
            elif short_time > long_time:
                self.pending = short_candidate
        elif long_candidate is not None:
            self.pending = long_candidate                        # [E2] [E4]
        elif short_candidate is not None:
            self.pending = short_candidate                       # [E3] [E4]
        return None                                             # [E1] 突破根不開倉

    def on_bar(self, ctx):
        # [D1] 固定 M15，完整窗口只初始化一次，休市及日期更換均不重設。
        bars = ctx.bars("M15", self.need)
        if len(bars) < self.need:
            return None
        close_times = bars["close_time"].to_numpy()
        if self.last_close_time is None:
            start = 0
        else:
            start = int(np.searchsorted(close_times, self.last_close_time, side="right"))
        if start == len(close_times):
            return None

        # [D1] 一次轉成 NumPy；其後只逐根推進新收盤資料。
        open_times = bars["open_time"].to_numpy()
        prices = bars[["bid_high", "ask_high", "bid_low", "ask_low",
                       "bid_close", "ask_close"]].to_numpy(dtype=float)
        bid_high, ask_high, bid_low, ask_low, bid_close, ask_close = prices.T
        mid_high = (bid_high + ask_high) / 2
        mid_low = (bid_low + ask_low) / 2
        mid_close = (bid_close + ask_close) / 2
        for index in range(start, len(close_times)):
            self.advance(ctx, open_times[index], close_times[index],
                         float(mid_high[index]), float(mid_low[index]), float(mid_close[index]))
        return self.decide(ctx, float(bid_low[-1]), float(ask_high[-1]),
                           float(bid_close[-1]), float(ask_close[-1]))
