"""多週期突破回踩與階梯式結構移動止損。

P1、P2 的基礎倉位須由平台設定為每筆風險模式，風險百分比為
DEFAULTS 中的 base_risk_pct；策略透過 size_factor 傳遞 position_factor。
"""

import math

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Modify, Open


DEFAULTS = {
    "swing_span": 2,
    "atr_period": 14,
    "volatility_period": 50,
    "entry_stop_atr": 0.5,
    "trail_break_atr": 0.3,
    "trail_stop_atr": 0.3,
    "base_risk_pct": 0.5,
    "position_factor": 1,
}


class Strategy:
    title = "多週期突破回踩與階梯式結構移動止損"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 固定為 {default}")
            p[name] = int(value) if isinstance(default, int) else float(value)
        self.params = p

        # [D1] 各週期獨立達到指定窗口後初始化。
        self.daily = {
            "ready": False, "last_time": None, "highs": [], "lows": [],
            "support": None, "resistance": None, "direction": 0,
        }
        self.four_hour = {
            "ready": False, "last_time": None, "highs": [], "lows": [],
            "support": None, "resistance": None, "direction": 0,
            "close": None, "close_prev": None,
            "atr": None, "atr_prev": None,
            "baseline": None, "baseline_prev": None,
        }
        # [D4] 固定長度環形 ATR 窗口及增量總和。
        self.atr_values = []
        self.atr_cursor = 0
        self.atr_total = 0
        # [D6] 候選內保存突破快照及回踩段原始極值。
        self.candidate = None
        self.last_h1_time = None
        self.last_h1 = None
        # [S2] 發出開倉指令時凍結，持倉結束或拒單後清空。
        self.entry_atr = None
        # [X5] 每筆持倉各自的階梯、使用標記與改單確認狀態。
        self.position_time = None
        self.position_pair = None
        self.used_structure_time = None
        self.pending_structure_time = None
        self.pending_stop = None

    def collect_frame(self, ctx, timeframe, need, state, fields):
        # [D1] 只取規則指定的窗口；時間欄先轉數組，無新收盤即返回。
        frame = ctx.bars(timeframe, need)
        if len(frame) < need:
            return None
        times = frame["close_time"].to_numpy()
        start = 0
        first = 0
        if state["ready"]:
            new_indices = np.flatnonzero(times > state["last_time"])
            if len(new_indices) == 0:
                return None
            first = int(new_indices[0])
            start = max(0, first - self.params["swing_span"] * 2)
            first -= start
        view = {
            field: (frame[f"bid_{field}"].to_numpy()[start:]
                    + frame[f"ask_{field}"].to_numpy()[start:]) / 2
            for field in fields
        }
        view["times"] = times[start:]
        view["first"] = first

        # [D2] 僅對新確認所需的固定分型窗口做向量比較。
        r = ctx.round_price
        high_r = np.array([r(float(value)) for value in view["high"]])
        low_r = np.array([r(float(value)) for value in view["low"]])
        span = self.params["swing_span"]
        width = span * 2 + 1
        high_windows = sliding_window_view(high_r, width)
        low_windows = sliding_window_view(low_r, width)
        other_high = np.maximum(high_windows[:, :span].max(axis=1),
                                high_windows[:, span + 1:].max(axis=1))
        other_low = np.minimum(low_windows[:, :span].min(axis=1),
                               low_windows[:, span + 1:].min(axis=1))
        view["is_high"] = high_r[span:-span] > other_high
        view["is_low"] = low_r[span:-span] < other_low
        view["high_r"] = high_r
        view["low_r"] = low_r
        return view

    def confirm_swing(self, state, view, index):
        # [D2] 右側指定根數收盤時確認，中心同時為高低時均登記。
        span = self.params["swing_span"]
        flag_index = index - span * 2
        center = index - span
        high_before = state["highs"][-1] if state["highs"] else None
        low_before = state["lows"][-1] if state["lows"] else None
        if view["is_high"][flag_index]:
            pivot = {
                "time": view["times"][center],
                "confirmed": view["times"][index],
                "price": float(view["high"][center]),
                "price_r": float(view["high_r"][center]),
            }
            state["highs"].append(pivot)
            del state["highs"][:-2]
            # [X4] 使用更新前的反向分型，排除同中心配對。
            state["resistance"] = {"pivot": pivot, "previous": low_before}
        if view["is_low"][flag_index]:
            pivot = {
                "time": view["times"][center],
                "confirmed": view["times"][index],
                "price": float(view["low"][center]),
                "price_r": float(view["low_r"][center]),
            }
            state["lows"].append(pivot)
            del state["lows"][:-2]
            # [X4] 中心時間遞增，更新前最新高即嚴格早於新低的最新高。
            state["support"] = {"pivot": pivot, "previous": high_before}
        state["direction"] = self.structure_direction(state)

    def structure_direction(self, state):
        # [D3] 只比較最近兩個已確認高、低的取整值。
        if len(state["highs"]) < 2 or len(state["lows"]) < 2:
            return 0
        high_now, high_prev = state["highs"][-1], state["highs"][-2]
        low_now, low_prev = state["lows"][-1], state["lows"][-2]
        if high_now["price_r"] > high_prev["price_r"] and low_now["price_r"] > low_prev["price_r"]:
            return 1
        if high_now["price_r"] < high_prev["price_r"] and low_now["price_r"] < low_prev["price_r"]:
            return -1
        return 0

    def update_daily(self, ctx):
        # [D1] 日線獨立初始化；其後只處理尚未見過的收盤。
        width = self.params["swing_span"] * 2 + 1
        view = self.collect_frame(ctx, "D1", width, self.daily, ("high", "low"))
        if view is None:
            return
        first = view["first"] if self.daily["ready"] else width - 1
        for index in range(first, len(view["times"])):
            self.confirm_swing(self.daily, view, index)
        self.daily["last_time"] = view["times"][-1]
        self.daily["ready"] = True

    def initialize_four_hour(self, view):
        # [D1] 初始化只建立分型與指標，不登記歷史突破。
        width = self.params["swing_span"] * 2 + 1
        for index in range(width - 1, len(view["times"])):
            self.confirm_swing(self.four_hour, view, index)

        # [D4] 最早一根只提供前收盤，第一個 ATR 為指定個 TR 的平均。
        high, low, close_px = view["high"], view["low"], view["close"]
        true_ranges = np.maximum(
            high[1:] - low[1:],
            np.maximum(np.abs(high[1:] - close_px[:-1]),
                       np.abs(low[1:] - close_px[:-1])),
        )
        period = self.params["atr_period"]
        atr_value = float(true_ranges[:period].mean())
        values = [atr_value]
        for true_range in true_ranges[period:]:
            atr_value = (atr_value * (period - 1) + float(true_range)) / period
            values.append(atr_value)
        self.atr_values = values[-self.params["volatility_period"]:]
        self.atr_total = sum(self.atr_values)
        self.atr_cursor = 0
        self.four_hour["atr"] = self.atr_values[-1]
        self.four_hour["atr_prev"] = self.atr_values[-2]
        self.four_hour["baseline"] = self.atr_total / self.params["volatility_period"]
        self.four_hour["baseline_prev"] = None
        self.four_hour["close"] = float(close_px[-1])
        self.four_hour["close_prev"] = float(close_px[-2])
        self.four_hour["last_time"] = view["times"][-1]
        self.four_hour["ready"] = True

    def update_four_hour(self, ctx, position):
        # [D1] 固定使用規則所列最小回看根數，新根以時間辨識。
        p = self.params
        need = max(p["atr_period"] + p["volatility_period"], p["swing_span"] * 2 + 1)
        state = self.four_hour
        view = self.collect_frame(ctx, "H4", need, state, ("high", "low", "close"))
        if view is None:
            return False
        if not state["ready"]:
            self.initialize_four_hour(view)
            return False
        for index in range(view["first"], len(view["times"])):
            # [D5] 本根才確認的分型不能作本根突破價位。
            previous_high = state["highs"][-1] if state["highs"] else None
            previous_low = state["lows"][-1] if state["lows"] else None
            self.confirm_swing(state, view, index)

            # [D4] ATR 用原始中間價計算，窗口以環形替換增量更新。
            close_px = float(view["close"][index])
            high_px = float(view["high"][index])
            low_px = float(view["low"][index])
            true_range = max(high_px - low_px, abs(high_px - state["close"]),
                             abs(low_px - state["close"]))
            state["atr_prev"] = state["atr"]
            state["baseline_prev"] = state["baseline"]
            state["atr"] = (state["atr"] * (p["atr_period"] - 1) + true_range) / p["atr_period"]
            self.atr_total += state["atr"] - self.atr_values[self.atr_cursor]
            self.atr_values[self.atr_cursor] = state["atr"]
            self.atr_cursor = (self.atr_cursor + 1) % p["volatility_period"]
            state["baseline"] = self.atr_total / p["volatility_period"]
            state["close_prev"] = state["close"]
            state["close"] = close_px
            state["last_time"] = view["times"][index]

            # [D6] 更新後先使既有候選失效，再登記新突破。
            self.validate_candidate(ctx)
            if position is None:
                self.register_candidate(ctx, previous_high, previous_low)
        return True

    def permission(self, ctx):
        # [F1] 趨勢與波動共同准入。
        # [F2] D1、H4 必須同向且非中性。
        direction = self.daily["direction"]
        if direction == 0 or direction != self.four_hour["direction"]:
            return 0
        # [F3] ATR 嚴格高於包含本根的基準；比較完整取整運算元。
        if not self.four_hour["ready"]:
            return 0
        r = ctx.round_price
        if r(self.four_hour["atr"]) > r(self.four_hour["baseline"]):
            return direction
        return 0

    def validate_candidate(self, ctx):
        # [D6] 方向或波動失效即結束候選，無全日或跨日例外。
        if self.candidate is not None and self.candidate["direction"] != self.permission(ctx):
            self.candidate = None

    def price_snapshot(self, ctx, snapshot, name, value):
        # 只記錄；判斷不讀快照。None 表示該前值當時尚未形成。
        snapshot[name] = value
        snapshot[name + "_r"] = None if value is None else ctx.round_price(value)

    def filter_snapshot(self, ctx, prefix=""):
        snapshot = {}
        # [D3] [F2] 記錄最新與前一分型的實際比較運算元。
        for label, state in (("d1", self.daily), ("h4", self.four_hour)):
            for kind, pivots in (("high", state["highs"]), ("low", state["lows"])):
                for suffix, pivot in (("", pivots[-1]), ("_prev", pivots[-2])):
                    name = prefix + label + "_" + kind + suffix
                    self.price_snapshot(ctx, snapshot, name, pivot["price"])
                    snapshot[name + "_time"] = pivot["time"].isoformat()
                    snapshot[name + "_confirmed"] = pivot["confirmed"].isoformat()
            snapshot[prefix + label + "_direction"] = state["direction"]
        # [D4] [F3] 包括最近兩個 H4 的 ATR、基準與收盤。
        for name, key in (("atr", "atr"), ("atr_prev", "atr_prev"),
                          ("volatility", "baseline"), ("volatility_prev", "baseline_prev"),
                          ("h4_close", "close"), ("h4_close_prev", "close_prev")):
            self.price_snapshot(ctx, snapshot, prefix + name, self.four_hour[key])
        return snapshot

    def register_candidate(self, ctx, previous_high, previous_low):
        # [D5] 只檢查各方向最新且在本根收盤前已確認的分型。
        direction = self.permission(ctx)
        if direction == 0:
            return
        pivot = previous_high if direction == 1 else previous_low
        state = self.four_hour
        if pivot is None or pivot["confirmed"] >= state["last_time"]:
            return
        r = ctx.round_price
        before, current, level = r(state["close_prev"]), r(state["close"]), pivot["price_r"]
        crossed = (before <= level and current > level) if direction == 1 else (before >= level and current < level)
        if not crossed:
            return
        snapshot = self.filter_snapshot(ctx, "breakout_")
        self.price_snapshot(ctx, snapshot, "breakout_level", pivot["price"])
        self.price_snapshot(ctx, snapshot, "breakout_level_prev", pivot["price"])
        snapshot["breakout_time"] = state["last_time"].isoformat()
        snapshot["breakout_level_time"] = pivot["time"].isoformat()
        snapshot["breakout_level_confirmed"] = pivot["confirmed"].isoformat()
        # [D6] 新候選替換舊候選，回踩極值重新起算。
        self.candidate = {
            "direction": direction, "level": pivot["price"],
            "break_time": state["last_time"], "low": None, "high": None,
            "low_prev": None, "high_prev": None, "snapshot": snapshot,
        }

    def sync_position(self, ctx):
        # [X5] 每筆入場重新建立管理狀態，平倉後清空。
        position = ctx.position
        if position is None or position.entry_time != self.position_time:
            self.position_time = None if position is None else position.entry_time
            self.position_pair = None
            self.used_structure_time = None
            self.pending_structure_time = None
            self.pending_stop = None
        if position is None:
            self.entry_atr = None
            return
        # [D6] 持倉時清空入場候選。
        self.candidate = None
        # [X5] 下一次判定從持倉確認改單生效，才標記使用；拒單保留配對。
        if self.pending_stop is not None:
            if ctx.round_price(position.stop) == ctx.round_price(self.pending_stop):
                self.used_structure_time = self.pending_structure_time
            self.pending_structure_time = None
            self.pending_stop = None

    def manage_position(self, ctx, signal):
        # [X2] 多頭依突破前高推進支撐止損。
        # [X3] 空頭依跌破前低推進阻力止損。
        # [X4] 僅新 H4 收盤後呼叫；使用更新後分型和本根 ATR。
        position = ctx.position
        state = self.four_hour
        pair = state["support"] if position.direction == "long" else state["resistance"]
        if pair is not None and pair["pivot"]["time"] > position.entry_time:
            self.position_pair = pair
        pair = self.position_pair
        if pair is None or pair["previous"] is None:
            return None
        structure_time = pair["pivot"]["time"]
        if self.used_structure_time is not None and structure_time <= self.used_structure_time:
            return None
        p = self.params
        r = ctx.round_price
        atr_value = state["atr"]
        if position.direction == "long":
            # [X4] 完整門檻先計算再取整，觸發允許相等。
            threshold = pair["previous"]["price"] + p["trail_break_atr"] * atr_value
            if r(state["close"]) < r(threshold):
                return None
            stop = pair["pivot"]["price"] - p["trail_stop_atr"] * atr_value
            # [X5] 同時收緊、進入價格獲利區、低於當次 H1 買價收盤。
            allowed = r(stop) > r(position.stop) and r(stop) > r(position.entry_price) and r(stop) < r(signal["bid_close"])
        else:
            # [X4] 空頭對稱，完整門檻允許相等。
            threshold = pair["previous"]["price"] - p["trail_break_atr"] * atr_value
            if r(state["close"]) > r(threshold):
                return None
            stop = pair["pivot"]["price"] + p["trail_stop_atr"] * atr_value
            # [X5] 空頭止損嚴格高於當次 H1 賣價收盤。
            allowed = r(stop) < r(position.stop) and r(stop) < r(position.entry_price) and r(stop) > r(signal["ask_close"])
        if not allowed:
            return None
        self.pending_structure_time = structure_time
        self.pending_stop = stop
        # [X5] 止損原值交付引擎。
        # [X1] 止盈保持空值。
        return Modify(stop=stop, clear_target=True)

    def consider_entry(self, ctx, signal, previous_signal):
        candidate = self.candidate
        if candidate is None:
            return None
        # [D6] 突破時刻剛收盤的 H1 不在回踩段內。
        if signal["open_time"] < candidate["break_time"]:
            return None
        r = ctx.round_price
        level = r(candidate["level"])
        close_px = r(signal["close_px"])
        direction = candidate["direction"]
        # [D6] 反向收盤嚴格越過結構價即失效，相等仍存續。
        if (direction == 1 and close_px < level) or (direction == -1 and close_px > level):
            self.candidate = None
            return None
        # [D1] [D6] 極值是原始價格的聚合，保留原值供 S2 的公式使用。
        candidate["low_prev"], candidate["high_prev"] = candidate["low"], candidate["high"]
        candidate["low"] = signal["low"] if candidate["low"] is None else min(candidate["low"], signal["low"])
        candidate["high"] = signal["high"] if candidate["high"] is None else max(candidate["high"], signal["high"])
        if direction == 1:
            # [E1] 使用原阻力轉為支撐的候選。
            # [E3] 觸及可相等，收回及陽線均嚴格。
            confirmed = r(signal["low"]) <= level and close_px > level and close_px > r(signal["open_px"])
        else:
            # [E2] 使用原支撐轉為阻力的候選。
            # [E4] 觸及可相等，收回及陰線均嚴格。
            confirmed = r(signal["high"]) >= level and close_px < level and close_px < r(signal["open_px"])
        # [E5] 空倉且無掛單，並且本次准入條件仍成立。
        if not confirmed or ctx.position is not None or ctx.order is not None:
            return None
        if self.permission(ctx) != direction:
            return None
        # [S1] 初始止損置於回踩結構外側。
        # [S2] 信號已納入回踩極值，凍結最後 H4 ATR。
        self.entry_atr = self.four_hour["atr"]
        if direction == 1:
            stop = candidate["low"] - self.params["entry_stop_atr"] * self.entry_atr
        else:
            stop = candidate["high"] + self.params["entry_stop_atr"] * self.entry_atr

        # 保存突破時與本次入場判定的原值、取整值；快照不參與判斷。
        snapshot = dict(candidate["snapshot"])
        snapshot.update(self.filter_snapshot(ctx))
        for label, values in (("", signal), ("_prev", previous_signal)):
            for name, key in (("signal_open", "open_px"), ("signal_high", "high"),
                              ("signal_low", "low"), ("signal_close", "close_px")):
                self.price_snapshot(ctx, snapshot, name + label, None if values is None else values[key])
        for name, value in (("level", candidate["level"]), ("level_prev", candidate["level"]),
                            ("retest_low", candidate["low"]), ("retest_high", candidate["high"]),
                            ("retest_low_prev", candidate["low_prev"]), ("retest_high_prev", candidate["high_prev"]),
                            ("entry_atr", self.entry_atr), ("entry_stop", stop)):
            self.price_snapshot(ctx, snapshot, name, value)
        snapshot["signal_open_time"] = signal["open_time"].isoformat()
        snapshot["signal_close_time"] = signal["close_time"].isoformat()
        snapshot["base_risk_pct"] = self.params["base_risk_pct"]
        snapshot["position_factor"] = self.params["position_factor"]
        # [E5] 發出即消耗候選，拒單亦不重用。
        self.candidate = None
        # [P1] 基礎風險百分比由平台的每筆風險模式設定。
        # [P2] 使用 position_factor，手數由引擎計算。
        # [X1] 無止盈，僅由引擎依原始止損全數出場。
        return Open("long" if direction == 1 else "short", stop=stop, target=None,
                    size_factor=self.params["position_factor"], indicators=snapshot)

    def on_bar(self, ctx):
        # [D1] 每根 H1 收盤判定，信號只取一根已收盤 H1。
        frame = ctx.bars("H1", 1)
        if len(frame) < 1:
            return None
        close_time = frame["close_time"].to_numpy()[-1]
        if self.last_h1_time is not None and close_time <= self.last_h1_time:
            return None
        signal = {
            "open_time": frame["open_time"].to_numpy()[-1], "close_time": close_time,
            "open_px": float((frame["bid_open"].to_numpy()[-1] + frame["ask_open"].to_numpy()[-1]) / 2),
            "high": float((frame["bid_high"].to_numpy()[-1] + frame["ask_high"].to_numpy()[-1]) / 2),
            "low": float((frame["bid_low"].to_numpy()[-1] + frame["ask_low"].to_numpy()[-1]) / 2),
            "close_px": float((frame["bid_close"].to_numpy()[-1] + frame["ask_close"].to_numpy()[-1]) / 2),
            "bid_close": float(frame["bid_close"].to_numpy()[-1]),
            "ask_close": float(frame["ask_close"].to_numpy()[-1]),
        }
        previous_signal = self.last_h1
        self.last_h1 = signal
        self.last_h1_time = close_time
        self.sync_position(ctx)
        # [D1] [D6] 先更新 D1、H4 及候選，再處理本根 H1。
        self.update_daily(ctx)
        new_h4 = self.update_four_hour(ctx, ctx.position)
        self.validate_candidate(ctx)
        if ctx.position is not None:
            # [X4] 趨勢、波動只控制入場，不阻擋當前持倉管理。
            return self.manage_position(ctx, signal) if new_h4 else None
        return self.consider_entry(ctx, signal, previous_signal)
