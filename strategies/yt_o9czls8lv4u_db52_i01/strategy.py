"""順勢訂單塊三步過濾與 M1 確認；規則單為唯一交易依據。"""

import math

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {"swing_span": 2, "stop_buffer": 0.1, "min_rr": 5, "size_factor": 1}
# [D1] 基本信息指定的點值，不是新增可調參數。
POINT = float("0.0001")


class Strategy:
    title = "順勢訂單塊三步過濾與 M1 確認"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 為固定參數，只接受 {default}")
            p[name] = default
        self.params = p
        # [D7] 每次回測從空狀態開始；所有跨根狀態在此初始化。
        self.started_at = None
        self.last_m1_close = None
        self.last_m30_close = None
        self.checked_boundary = None
        self.m1 = {"bars": [], "highs": [], "lows": [],
                   "candidates": {1: None, -1: None}}
        self.m30 = {"bars": [], "highs": [], "lows": [],
                    "candidates": {1: None, -1: None}}
        self.m30_high_archive = []
        self.m30_low_archive = []
        self.untouched_highs = []
        self.untouched_lows = []
        self.trend = 0
        self.region = None

    def candle(self, ctx, start, end, values):
        # [D1] 原始中間價保留供委託；所有比較另用平台取整值。
        bar = {"start": start, "end": end}
        for name, value in zip(("open_px", "high", "low", "close"), values):
            bar[name] = float(value)
            bar[name + "_r"] = ctx.round_price(float(value))
        return bar

    def stamp(self, snap, prefix, bar, previous=None):
        # [D1] 僅記錄證據，不以快照驅動交易判斷。
        snap[prefix + "_start"] = str(bar["start"])
        snap[prefix + "_end"] = str(bar["end"])
        for name in ("open_px", "high", "low", "close"):
            snap[prefix + "_" + name] = bar[name]
            snap[prefix + "_" + name + "_r"] = bar[name + "_r"]
            if previous is not None:
                snap[prefix + "_" + name + "_prev"] = previous[name]
                snap[prefix + "_" + name + "_prev_r"] = previous[name + "_r"]

    def boundary_index(self, records, key, direction):
        # [D2] [X2] 有序未觸及集合的二分上界；同價目標無需額外排序。
        left, right = 0, len(records)
        while left < right:
            middle = (left + right) // 2
            if records[middle]["price_r"] * direction <= key:
                left = middle + 1
            else:
                right = middle
        return left

    def touch_targets(self, bar):
        # [D2] 僅新收盤 M30 更新目標。每個擺點只被移出集合一次。
        for records, direction, field in (
                (self.untouched_highs, 1, "high_r"),
                (self.untouched_lows, -1, "low_r")):
            count = self.boundary_index(records, bar[field] * direction, direction)
            for point in records[:count]:
                point["touched"] = True
                point["touch_time"] = bar["end"]
            del records[:count]

    def confirm_swings(self, state, bar, higher):
        # [D2] 固定大小的增量窗口，僅檢查本根剛能確認的中心。
        span = self.params["swing_span"]
        window = state["bars"]
        if len(window) < span * 2 + 1:
            return
        center = window[span]
        for kind, field, direction in (("highs", "high", 1), ("lows", "low", -1)):
            value = center[field + "_r"] * direction
            if not all(value > other[field + "_r"] * direction
                       for index, other in enumerate(window) if index != span):
                continue
            evidence = {}
            for index, other in enumerate(window):
                self.stamp(evidence, "swing_window_" + str(index), other,
                           window[index - 1] if index else None)
            point = {"price": center[field], "price_r": center[field + "_r"],
                     "start": center["start"], "confirmed": bar["end"],
                     "touched": False, "touch_time": None, "evidence": evidence}
            state[kind].append(point)
            state[kind] = state[kind][-2:]
            if higher:
                archive = self.m30_high_archive if direction == 1 else self.m30_low_archive
                records = self.untouched_highs if direction == 1 else self.untouched_lows
                archive.append(point)
                index = self.boundary_index(records, value, direction)
                records.insert(index, point)

    def update_trend(self):
        # [D2] [F1] 最近兩個同類擺點；不足兩組時方向為無。
        highs, lows = self.m30["highs"], self.m30["lows"]
        self.trend = 0
        if len(highs) < 2 or len(lows) < 2:
            return
        if (highs[-1]["price_r"] > highs[-2]["price_r"]
                and lows[-1]["price_r"] > lows[-2]["price_r"]):
            self.trend = 1
        elif (highs[-1]["price_r"] < highs[-2]["price_r"]
              and lows[-1]["price_r"] < lows[-2]["price_r"]):
            self.trend = -1

    def append_bar(self, state, bar):
        # [D2] [D3] 僅保存規定大小的窗口；不重建已處理的擺點或候選。
        state["bars"].append(bar)
        need = self.params["swing_span"] * 2 + 1
        if len(state["bars"]) > need:
            del state["bars"][0]

    def clear_m1(self):
        # [D6] [D7] 失效、首次觸及或設定切換均清除未確認候選。
        self.m1["candidates"][1] = None
        self.m1["candidates"][-1] = None

    def candidates(self, state, bar, allowed):
        # [D3] [D4] [D5] [E2] [F2] 兩個週期共用同一清掃、缺口、突破算法。
        window = state["bars"]
        previous = window[-2] if len(window) >= 2 else None
        results = []
        for direction in (1, -1):
            if direction not in allowed:
                state["candidates"][direction] = None
                continue
            reverse = (bar["close_r"] < bar["open_px_r"] if direction == 1
                       else bar["close_r"] > bar["open_px_r"])
            if reverse:
                # [D5] 新反色根先替換舊候選；不合清掃條件則不建立。
                state["candidates"][direction] = None
                high = next((point for point in reversed(state["highs"])
                             if point["confirmed"] < bar["start"]), None)
                low = next((point for point in reversed(state["lows"])
                            if point["confirmed"] < bar["start"]), None)
                if high is None or low is None:
                    continue
                swept = (bar["low_r"] < low["price_r"] < bar["close_r"]
                         if direction == 1 else
                         bar["high_r"] > high["price_r"] > bar["close_r"])
                if not swept:
                    continue
                evidence = {}
                self.stamp(evidence, "anchor", bar, previous)
                for label, point in (("reference_high", high), ("reference_low", low)):
                    evidence[label] = point["price"]
                    evidence[label + "_r"] = point["price_r"]
                    evidence[label + "_confirmed"] = str(point["confirmed"])
                    for name, value in point["evidence"].items():
                        evidence[label + "_" + name] = value
                state["candidates"][direction] = {
                    "direction": direction, "anchor": bar, "high": high, "low": low,
                    "gap": False, "evidence": evidence}
                continue

            candidate = state["candidates"][direction]
            if candidate is None:
                continue
            anchor = candidate["anchor"]
            invalid = (bar["low_r"] < anchor["low_r"] if direction == 1
                       else bar["high_r"] > anchor["high_r"])
            if invalid:
                state["candidates"][direction] = None
                continue
            # [D3] [D5] 缺口首根不得早於錨點；只在出現時記錄一次。
            if len(window) >= 2 + 1 and not candidate["gap"]:
                first = window[-(2 + 1)]
                gap = (first["high_r"] < bar["low_r"] if direction == 1
                       else first["low_r"] > bar["high_r"])
                if first["start"] >= anchor["start"] and gap:
                    candidate["gap"] = True
                    for index, gap_bar in enumerate(window[-(2 + 1):]):
                        self.stamp(candidate["evidence"], "gap_" + str(index), gap_bar)
            broken = (bar["close_r"] > candidate["high"]["price_r"] if direction == 1
                      else bar["close_r"] < candidate["low"]["price_r"])
            if broken:
                # [D5] 首次突破缺口不足即作廢，不等待後續補認。
                state["candidates"][direction] = None
                if candidate["gap"]:
                    self.stamp(candidate["evidence"], "confirmation", bar, previous)
                    candidate["confirmed"] = bar["end"]
                    results.append(candidate)
        return results

    def process_m30(self, ctx, bar):
        # [D1] [D2] M30 先推進目標觸及，再確認本根擺點；不回溯標記新擺點。
        self.touch_targets(bar)
        self.append_bar(self.m30, bar)
        allowed = (1, -1) if ctx.position is None else ()  # [E4]
        confirmed = self.candidates(self.m30, bar, allowed)
        self.confirm_swings(self.m30, bar, True)
        self.update_trend()
        cancel = False
        if self.region is not None and self.trend != self.region["direction"]:
            # [D6] [E4] 趨勢失效先於觸及、新信號；持倉不因此平倉。
            self.region = None
            self.clear_m1()
            cancel = ctx.order is not None
        for candidate in confirmed:
            if candidate["direction"] != self.trend:
                continue
            # [D6] [F1] 最新合格 M30 區域替換舊區域，固定錨點和邊界。
            self.region = {"direction": candidate["direction"],
                           "anchor": candidate["anchor"],
                           "confirmed": candidate["confirmed"],
                           "touch": None, "consumed": False,
                           "evidence": candidate["evidence"]}
            for kind in ("highs", "lows"):
                for index, point in enumerate(self.m30[kind]):
                    prefix = "trend_" + kind + "_" + str(index)
                    self.region["evidence"][prefix] = point["price"]
                    self.region["evidence"][prefix + "_r"] = point["price_r"]
                    for name, value in point["evidence"].items():
                        self.region["evidence"][prefix + "_" + name] = value
            self.clear_m1()
            if ctx.order is not None:
                cancel = True  # [E4] 本次只撤舊單，下一次才啟動新區域流程。
        return cancel

    def collect_m30(self, ctx):
        # [D1] 只在新的 UTC 半小時邊界取兩根 M15，不每分鐘重算。
        boundary = ctx.now.tz_convert("UTC").floor("30min")
        if self.checked_boundary is not None and boundary <= self.checked_boundary:
            return False
        self.checked_boundary = boundary
        if boundary < self.started_at:
            return False  # [D7] 不處理啟動前已收盤的 M30。
        frame = ctx.bars("M15", 2)
        if len(frame) < 2:
            return False
        starts = frame["open_time"].to_numpy()
        ends = frame["close_time"].to_numpy()
        # [D1] 兩根必須連續，覆蓋同一個完整半小時。
        if (starts[0] != starts[0].tz_convert("UTC").floor("30min") or ends[0] != starts[1]
                or ends[-1] != boundary
                or starts[1] != starts[0] + (boundary - starts[0]) / 2):
            return False
        if self.last_m30_close is not None and ends[-1] <= self.last_m30_close:
            return False
        # [D1] 先向量化轉 NumPy，再合成；聚合按原價，只有比較才取整。
        fields = ("open", "high", "low", "close")
        mid = {field: (frame["bid_" + field].to_numpy(dtype=float)
                       + frame["ask_" + field].to_numpy(dtype=float)) / 2
               for field in fields}
        values = (mid["open"][0], mid["high"].max(), mid["low"].min(), mid["close"][-1])
        bar = self.candle(ctx, starts[0], ends[-1], values)
        self.last_m30_close = ends[-1]
        return self.process_m30(ctx, bar)

    def make_order(self, ctx, candidate, bar, previous):
        # [D7] [E3] 首個 M1 確認只判定一次；未通過亦消耗 M30 區域。
        region = self.region
        region["consumed"] = True
        self.clear_m1()
        if ctx.position is not None or ctx.order is not None:
            return None
        direction = candidate["direction"]
        anchor = candidate["anchor"]
        price = anchor["high"] if direction == 1 else anchor["low"]
        price_r = anchor["high_r"] if direction == 1 else anchor["low_r"]
        outside = bar["close_r"] > price_r if direction == 1 else bar["close_r"] < price_r
        if not outside:
            return None  # [E3] 嚴格位於回撤價外側；相等不掛單。
        # [S1] [S2] 初始止損在 M1 錨點極值之外，掛單後永不修改。
        buffer = self.params["stop_buffer"] * POINT
        stop = anchor["low"] - buffer if direction == 1 else anchor["high"] + buffer
        stop_r = ctx.round_price(stop)
        # [X1] [X2] 價格方向上第一個尚未被 M30 觸及的目標，不另選遠端。
        records = self.untouched_highs if direction == 1 else self.untouched_lows
        index = self.boundary_index(records, price_r * direction, direction)
        if index == len(records):
            return None
        target_point = records[index]
        target, target_r = target_point["price"], target_point["price_r"]
        risk = (price - stop) * direction
        reward = (target - price) * direction
        minimum = self.params["min_rr"] * risk
        risk_r = ctx.round_price(risk)
        reward_r = ctx.round_price(reward)
        minimum_r = ctx.round_price(minimum)
        # [F3] 價格及價格距離分別取整；等於門檻通過。
        correct_sides = (stop_r < price_r < target_r if direction == 1
                         else target_r < price_r < stop_r)
        if (not correct_sides or risk_r <= 0 or reward_r <= 0 or reward_r < minimum_r):
            return None
        snap = {"direction": direction, "trend": self.trend,
                "entry": price, "entry_r": price_r,
                "stop": stop, "stop_r": stop_r,
                "target": target, "target_r": target_r,
                "risk": risk, "risk_r": risk_r,
                "reward": reward, "reward_r": reward_r,
                "minimum_reward": minimum, "minimum_reward_r": minimum_r,
                "min_rr": self.params["min_rr"], "stop_buffer": self.params["stop_buffer"],
                "target_center": str(target_point["start"]),
                "target_confirmed": str(target_point["confirmed"])}
        self.stamp(snap, "signal", bar, previous)
        # [D2] [F1] 記錄掛單判定當下的趨勢輸入，並保留區域形成時的輸入。
        for kind in ("highs", "lows"):
            latest, previous_point = self.m30[kind][-1], self.m30[kind][-2]
            label = "trend_" + kind
            snap[label] = latest["price"]
            snap[label + "_r"] = latest["price_r"]
            snap[label + "_prev"] = previous_point["price"]
            snap[label + "_prev_r"] = previous_point["price_r"]
            for index, point in enumerate(self.m30[kind]):
                prefix = "current_trend_" + kind + "_" + str(index)
                snap[prefix] = point["price"]
                snap[prefix + "_r"] = point["price_r"]
                for name, value in point["evidence"].items():
                    snap[prefix + "_" + name] = value
        for prefix, evidence in (("m30_", region["evidence"]),
                                 ("m1_", candidate["evidence"]),
                                 ("target_", target_point["evidence"])):
            for name, value in evidence.items():
                snap[prefix + name] = value
        # [E1] [E2] [E3] [P1] 僅 M1 確認後發出一張固定倉位比例的回撤單。
        # [S2] [X2] 不發 Modify 或 Close；成交後由引擎執行固定止損止盈。
        return PlaceOrder(kind="limit", direction="long" if direction == 1 else "short",
                          price=price, stop=stop, target=target,
                          size_factor=self.params["size_factor"], indicators=snap)

    def process_m1(self, ctx, bar, blocked, enough):
        # [D2] M1 結構持續累積；先處理候選，再確認本根新擺點。
        self.append_bar(self.m1, bar)
        previous = self.m1["bars"][-2] if len(self.m1["bars"]) >= 2 else None
        cancel = False
        region = self.region
        if ctx.position is not None:
            # [E4] 持倉期間不建立設定，也不因區域或趨勢失效提前平倉。
            self.region = None
            self.clear_m1()
        elif region is not None:
            direction = region["direction"]
            anchor = region["anchor"]
            later = bar["end"] > region["confirmed"]
            invalid_price = later and (bar["low_r"] < anchor["low_r"] if direction == 1
                                       else bar["high_r"] > anchor["high_r"])
            # [D6] [E4] 失效優先於首次觸及及任何 M1 信號。
            if self.trend != direction or invalid_price:
                self.region = None
                self.clear_m1()
                cancel = ctx.order is not None
            elif not blocked and ctx.order is None and not region["consumed"]:
                if (region["touch"] is None and bar["start"] >= region["confirmed"]
                        and bar["high_r"] >= anchor["low_r"]
                        and bar["low_r"] <= anchor["high_r"]):
                    # [D1] [D6] [D7] [E1] 不用同時收盤的 M1 回溯觸及新 M30 區域。
                    region["touch"] = bar["end"]
                    self.clear_m1()
                    self.stamp(region["evidence"], "touch", bar, previous)
                if region["touch"] is not None and bar["start"] >= region["touch"]:
                    # [D7] [E2] 第一個合格 M1 區域為唯一設定。
                    confirmed = self.candidates(self.m1, bar, (direction,))
                    self.confirm_swings(self.m1, bar, False)
                    if confirmed:
                        if enough:
                            return self.make_order(ctx, confirmed[0], bar, previous)
                        region["consumed"] = True
                        self.clear_m1()
                    return None
        if (self.region is None or ctx.order is not None or blocked
                or self.region["consumed"]):
            self.clear_m1()  # [D6] [D7] [E4]
        self.confirm_swings(self.m1, bar, False)
        if cancel:
            return CancelOrder(reason="M30 區域失效")  # [E4]
        return None

    def on_bar(self, ctx):
        # [D1] 固定品種及判定週期；不宣告其他可調優週期。
        if ctx.timeframe != "M1" or ctx.symbol != "EURUSD":
            raise ValueError("本策略只適用於 EURUSD / M1")
        if self.started_at is None:
            self.started_at = ctx.now  # [D7] 啟動前資料不補發設定。
        cancel = self.collect_m30(ctx)  # [D1] 每次判定先 M30，後 M1。
        need = max(2 + 1, self.params["swing_span"] * 2 + 1)
        frame = ctx.bars("M1", need)
        if len(frame) == 0:
            return CancelOrder(reason="M30 區域失效或替換") if cancel else None  # [E4]
        ends = frame["close_time"].to_numpy()
        # [D7] 初次只處理當次新收盤根；其後只處理上次之後的新根。
        first = len(frame) - 1
        if self.last_m1_close is not None:
            first = int(ends.searchsorted(self.last_m1_close, side="right"))
        if first == len(frame):
            return CancelOrder(reason="M30 區域失效或替換") if cancel else None  # [E4]
        starts = frame["open_time"].to_numpy()
        fields = ("open", "high", "low", "close")
        mid = {field: (frame["bid_" + field].to_numpy(dtype=float)
                       + frame["ask_" + field].to_numpy(dtype=float)) / 2
               for field in fields}
        instruction = None
        for index in range(first, len(frame)):
            bar = self.candle(ctx, starts[index], ends[index],
                              tuple(mid[field][index] for field in fields))
            self.last_m1_close = ends[index]
            result = self.process_m1(ctx, bar, cancel or instruction is not None,
                                     len(frame) >= need)
            if result is not None:
                instruction = result
        if cancel:
            return CancelOrder(reason="M30 區域失效或替換")  # [E4]
        return instruction
