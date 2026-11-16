"""按規則單實現：結構收盤突破後的深回撤掛單。"""

import numpy as np

from fx.backtest.strategy import Modify, PlaceOrder


DEFAULTS = {
    "pivot_wing": 2,
    "retracement": 0.786,
    "stop_buffer": 5,
    "breakeven_distance": 2,
    "size_factor": 1,
}


class Strategy:
    title = "結構收盤突破後的 0.786 深回撤策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
            p[name] = default

        self.params = p
        # [D1] 基本信息的固定價格單位，不增加參數表之外的參數。
        self.point_price = float("0.0001")
        self.h4_need = p["pivot_wing"] * 2 + 1
        self.initialized = False
        self.last_h4_close_time = None
        self.h4_window = []
        self.latest_high = None
        self.latest_low = None
        # [D6] 全部跨 K 線狀態均在此顯式初始化。
        self.phase = "idle"
        self.direction = None
        self.start = None
        self.end = None
        self.structure = None
        self.breakout_time = None
        self.entry_price = None
        self.initial_stop = None
        self.candidate_target = None
        self.platforms = []
        self.platform_heap = []
        self.entry_snapshot = {}
        self.target_snapshot = {}
        self.m1_current = None
        self.m1_previous = None

    def clear_wave(self):
        # [D6] 保留已看到的結構及行情，只清空本次機會。
        self.phase = "idle"
        self.direction = None
        self.start = None
        self.end = None
        self.structure = None
        self.breakout_time = None
        self.entry_price = None
        self.initial_stop = None
        self.candidate_target = None
        self.platforms = []
        self.platform_heap = []
        self.entry_snapshot = {}
        self.target_snapshot = {}

    def price_snapshot(self, ctx, values):
        # [D1] 快照只記錄；判斷不讀取快照。
        result = {}
        for name, value in values.items():
            result[name] = float(value)
            result[f"{name}_r"] = ctx.round_price(value)
        return result

    def collect_m1(self, ctx):
        # [D1] [F2] [S4] M1 僅取規則指定的一根，先轉 NumPy。
        frame = ctx.bars("M1", 1)
        if len(frame) < 1:
            return None
        current = {
            name: float(frame[name].to_numpy()[-1])
            for name in ("bid_close", "ask_close", "bid_low", "ask_high")
        }
        current["open_time"] = frame["open_time"].to_numpy()[-1]
        current["close_time"] = frame["close_time"].to_numpy()[-1]
        # [D1] 僅把實際相鄰、已看到的上一根 M1 列為 prev。
        if self.m1_current is not None and self.m1_current["close_time"] == current["open_time"]:
            self.m1_previous = self.m1_current
        else:
            self.m1_previous = None
        self.m1_current = current
        return current

    def m1_snapshot(self, ctx, m1):
        # [D1] 當根及已看到的相鄰前根，原值與平台取整值。
        values = {f"m1_{name}": m1[name] for name in ("bid_close", "ask_close", "bid_low", "ask_high")}
        if self.m1_previous is not None:
            values.update({
                f"m1_{name}_prev": self.m1_previous[name]
                for name in ("bid_close", "ask_close", "bid_low", "ask_high")
            })
        return self.price_snapshot(ctx, values)

    def confirm_pivots(self):
        # [D2] 固定長度窗口僅在新 H4 到來時確認一個新中心。
        wing = self.params["pivot_wing"]
        center = self.h4_window[wing]
        neighbors = self.h4_window[:wing] + self.h4_window[wing + 1:]
        highs = np.asarray([bar["high_r"] for bar in neighbors])
        lows = np.asarray([bar["low_r"] for bar in neighbors])
        is_high = bool(np.all(center["high_r"] > highs))
        is_low = bool(np.all(center["low_r"] < lows))
        snapshot = {}
        for index, bar in enumerate(self.h4_window):
            if index < wing:
                label = f"left_{wing - index}"
            elif index > wing:
                label = f"right_{index - wing}"
            else:
                label = "center"
            for field in ("high", "low"):
                snapshot[f"{label}_{field}"] = bar[field]
                snapshot[f"{label}_{field}_r"] = bar[f"{field}_r"]
        high = None
        low = None
        for exists, field in ((is_high, "high"), (is_low, "low")):
            if exists:
                pivot = {
                    "center_time": center["open_time"],
                    "confirm_time": self.h4_window[-1]["close_time"],
                    "price": center[field],
                    "price_r": center[f"{field}_r"],
                    "used": False,
                    "snapshot": snapshot.copy(),
                }
                if field == "high":
                    high = pivot
                    self.latest_high = pivot
                else:
                    low = pivot
                    self.latest_low = pivot
        return high, low

    def origin_invalid(self, ctx, m1):
        # [F2] 掛單提交之前逐 M1 檢查；相等不失效。
        if self.direction == "long":
            return ctx.round_price(m1["bid_low"]) < self.start["price_r"]
        return ctx.round_price(m1["ask_high"]) > self.start["price_r"]

    def accept_event(self, ctx, direction, structure, current, previous, m1):
        # [E3] 只使用突破時最新已確認的反向分型。
        start = self.latest_low if direction == "long" else self.latest_high
        if start is None or start["center_time"] >= current["open_time"]:
            return True
        if direction == "long":
            if not start["price_r"] < current["close_r"]:
                return True
        elif not start["price_r"] > current["close_r"]:
            return True
        self.phase = "candidate"
        self.direction = direction
        self.start = start
        self.structure = structure
        self.breakout_time = current["open_time"]
        # [F2] 接收當次同時檢查整根突破 H4 與最新 M1。
        h4_invalid = (
            current["bid_low_r"] < start["price_r"]
            if direction == "long"
            else current["ask_high_r"] > start["price_r"]
        )
        if h4_invalid or self.origin_invalid(ctx, m1):
            self.clear_wave()
            return False
        # [E1] [E2] [E3] 留存真正接收的突破前後收盤、結構及起點證據。
        self.entry_snapshot = self.price_snapshot(ctx, {
            "breakout_close": current["close"],
            "breakout_close_prev": previous["close"],
            "structure": structure["price"],
            "a": start["price"],
            "breakout_bid_low": current["bid_low"],
            "breakout_ask_high": current["ask_high"],
        })
        self.entry_snapshot["breakout_time"] = str(self.breakout_time)
        self.entry_snapshot["a_center_time"] = str(start["center_time"])
        self.entry_snapshot["a_confirm_time"] = str(start["confirm_time"])
        self.entry_snapshot["structure_center_time"] = str(structure["center_time"])
        self.entry_snapshot.update({
            f"breakout_{key}": value for key, value in self.m1_snapshot(ctx, m1).items()
        })
        self.entry_snapshot.update({f"a_pivot_{key}": value for key, value in start["snapshot"].items()})
        self.entry_snapshot.update({
            f"structure_pivot_{key}": value for key, value in structure["snapshot"].items()
        })
        return True

    def select_endpoint(self, ctx, high, low, m1):
        # [E4] 第一個滿足全部條件的新確認同向終點，確認後不重畫。
        pivot = high if self.direction == "long" else low
        if pivot is None or pivot["center_time"] < self.breakout_time:
            return True
        if pivot["center_time"] <= self.start["center_time"]:
            return True
        if self.direction == "long":
            valid = pivot["price_r"] > self.structure["price_r"] and pivot["price_r"] > self.start["price_r"]
        else:
            valid = pivot["price_r"] < self.structure["price_r"] and pivot["price_r"] < self.start["price_r"]
        if not valid:
            return True
        self.end = pivot
        a, b = self.start["price"], pivot["price"]
        # [D4] 計算與送交引擎的價格保留原值。
        if self.direction == "long":
            self.entry_price = b - self.params["retracement"] * (b - a)
            # [S2] 多頭止損鏡像放在起點之外。
            self.initial_stop = a - self.params["stop_buffer"] * self.point_price
        else:
            self.entry_price = b + self.params["retracement"] * (a - b)
            # [S1] [S2] 空頭止損位於起點高點之外。
            self.initial_stop = a + self.params["stop_buffer"] * self.point_price
        entry_r = ctx.round_price(self.entry_price)
        right = self.h4_window[self.params["pivot_wing"] + 1:]
        # [F1] 僅檢查中心收盤之後的右側 H4，不推斷中心內的先後。
        if self.direction == "long":
            extremes = np.asarray([bar["ask_low_r"] for bar in right])
            untouched = bool(np.all(extremes > entry_r)) and ctx.round_price(m1["ask_close"]) > entry_r
            quote_field = "ask_low"
        else:
            extremes = np.asarray([bar["bid_high_r"] for bar in right])
            untouched = bool(np.all(extremes < entry_r)) and ctx.round_price(m1["bid_close"]) < entry_r
            quote_field = "bid_high"
        if not untouched:
            self.clear_wave()
            return False
        # [E4] [F1] [S2] [X1] 終點、首次回撤檢查及原始委託價快照。
        values = {
            "b": b,
            "entry": self.entry_price,
            "initial_stop": self.initial_stop,
            "initial_target": b,
            "h4_close": self.h4_window[-1]["close"],
            "h4_close_prev": self.h4_window[-2]["close"],
        }
        for index, bar in enumerate(right):
            values[f"right_{index + 1}_{quote_field}"] = bar[quote_field]
        self.entry_snapshot.update(self.price_snapshot(ctx, values))
        self.entry_snapshot.update({
            f"initial_{key}": value for key, value in self.m1_snapshot(ctx, m1).items()
        })
        self.entry_snapshot.update({f"b_pivot_{key}": value for key, value in pivot["snapshot"].items()})
        self.entry_snapshot["b_center_time"] = str(pivot["center_time"])
        self.entry_snapshot["b_confirm_time"] = str(pivot["confirm_time"])
        return True

    def heap_push(self, platform):
        # [D5] [X3] 以取整平台價維護堆；每個平台只入堆及出堆一次。
        heap = self.platform_heap
        heap.append(platform)
        index = len(heap) - 1
        while index > 0:
            parent = (index - 1) // 2
            if heap[parent]["priority"] <= platform["priority"]:
                break
            heap[index] = heap[parent]
            index = parent
        heap[index] = platform

    def heap_pop(self):
        # [D5] [X3] 自行維護堆，避免逐根 H4 重掃全部未穿越平台。
        heap = self.platform_heap
        first = heap[0]
        last = heap.pop()
        if heap:
            index = 0
            while index * 2 + 1 < len(heap):
                child = index * 2 + 1
                if child + 1 < len(heap) and heap[child + 1]["priority"] < heap[child]["priority"]:
                    child += 1
                if last["priority"] <= heap[child]["priority"]:
                    break
                heap[index] = heap[child]
                index = child
            heap[index] = last
        return first

    def register_platform(self, ctx, high, low):
        # [D5] 僅登記終點中心之後、嚴格位於終點與原掛單價之間的反向分型。
        if self.end is None:
            return
        pivot = low if self.direction == "long" else high
        if pivot is None or pivot["center_time"] <= self.end["center_time"]:
            return
        entry_r = ctx.round_price(self.entry_price)
        level_r = pivot["price_r"]
        if self.direction == "long":
            valid = entry_r < level_r < self.end["price_r"]
            priority = -level_r
        else:
            valid = self.end["price_r"] < level_r < entry_r
            priority = level_r
        if not valid:
            return
        platform = {
            "pivot": pivot,
            "priority": priority,
            "used": False,
            "number": len(self.platforms) + 1,
        }
        self.platforms.append(platform)
        self.heap_push(platform)

    def shrink_target(self, ctx, current, previous):
        # [X2] [X3] 多頭先處理最高平台，空頭先處理最低平台。
        # [D2] 新平台確認時，當根收盤必在未穿越的一側；此後第一次越過即出堆。
        # 因而未用平台無須反覆掃描，前收盤條件仍逐次明確檢查。
        if self.end is None or not self.platform_heap:
            return
        if ctx.position is not None:
            engine_target = ctx.position.target
        elif ctx.order is not None:
            engine_target = ctx.order.target
        else:
            engine_target = self.end["price"]
        target = engine_target
        target_r = ctx.round_price(target)
        if self.candidate_target is not None:
            saved_r = ctx.round_price(self.candidate_target)
            if (self.direction == "long" and saved_r < target_r) or (self.direction == "short" and saved_r > target_r):
                target = self.candidate_target
                target_r = saved_r
        entry_r = ctx.round_price(self.entry_price)
        while self.platform_heap:
            platform = self.platform_heap[0]
            pivot = platform["pivot"]
            level_r = pivot["price_r"]
            if self.direction == "long":
                crossed = previous["close_r"] >= level_r and current["close_r"] < level_r
            else:
                crossed = previous["close_r"] <= level_r and current["close_r"] > level_r
            if not crossed:
                break
            self.heap_pop()
            platform["used"] = True
            before = target
            # [X3] 僅朝原掛單價收縮；取整後相等不造成改單。
            if self.direction == "long":
                if entry_r < level_r < target_r:
                    target = pivot["price"]
                    target_r = level_r
            elif target_r < level_r < entry_r:
                target = pivot["price"]
                target_r = level_r
            label = f"platform_{platform['number']}"
            self.target_snapshot.update(self.price_snapshot(ctx, {
                f"{label}_price": pivot["price"],
                f"{label}_close": current["close"],
                f"{label}_close_prev": previous["close"],
                f"{label}_target_before": before,
                f"{label}_engine_target": engine_target,
                f"{label}_target_after": target,
            }))
            self.target_snapshot.update({f"{label}_{key}": value for key, value in pivot["snapshot"].items()})
            self.target_snapshot[f"{label}_center_time"] = str(pivot["center_time"])
            self.target_snapshot[f"{label}_confirm_time"] = str(pivot["confirm_time"])
            self.target_snapshot[f"{label}_cross_time"] = str(current["close_time"])
        # [X3] [X4] 保存尚未能提交的收縮目標，後續每根 M1 重檢。
        if (self.direction == "long" and target_r < ctx.round_price(engine_target)) or (
            self.direction == "short" and target_r > ctx.round_price(engine_target)
        ):
            self.candidate_target = target

    def advance_h4(self, ctx, current, m1, allow_new):
        # [D1] 每個 H4 收盤只推進一次，窗口始終恰為分型所需長度。
        self.h4_window.append(current)
        if len(self.h4_window) > self.h4_need:
            self.h4_window.pop(0)
        self.last_h4_close_time = current["close_time"]
        if len(self.h4_window) < self.h4_need:
            return allow_new
        # [D2] [D3] 先登記新分型，再用最新同類結構判斷突破。
        high, low = self.confirm_pivots()
        previous = self.h4_window[-2]
        events = []
        resistance = self.latest_high
        support = self.latest_low
        # [E1] [D3] 嚴格上破，前收盤可等於同一阻力。
        if resistance is not None and not resistance["used"]:
            if previous["close_r"] <= resistance["price_r"] and current["close_r"] > resistance["price_r"]:
                resistance["used"] = True
                events.append(("long", resistance))
        # [E2] [D3] 嚴格下破，前收盤可等於同一支撐。
        if support is not None and not support["used"]:
            if previous["close_r"] >= support["price_r"] and current["close_r"] < support["price_r"]:
                support["used"] = True
                events.append(("short", support))
        # [D6] 忙碌或本次剛清空時，事件照樣消耗但不建立候選。
        if allow_new and self.phase == "idle" and m1 is not None:
            for direction, structure in events:
                allow_new = self.accept_event(ctx, direction, structure, current, previous, m1)
                if self.phase != "idle" or not allow_new:
                    break
        if self.phase == "candidate" and self.end is None:
            # [E4] [F1] F2 已在本次 M1 以及接收當次完成檢查。
            if not self.select_endpoint(ctx, high, low, m1):
                allow_new = False
        if self.end is not None:
            self.register_platform(ctx, high, low)
            self.shrink_target(ctx, current, previous)
        return allow_new

    def make_order(self, ctx, m1, target):
        # [E5] [E6] 回撤觸發及其後逐 M1 的觸價交給引擎。
        # [X1] 初始目標為 B；[X4] 替換時沿用原掛單價、初始止損及比例。
        snapshot = self.entry_snapshot.copy()
        snapshot.update(self.target_snapshot)
        snapshot.update(self.m1_snapshot(ctx, m1))
        values = {"submitted_target": target}
        if ctx.order is not None:
            values["engine_target"] = ctx.order.target
        if self.candidate_target is not None:
            values["candidate_target"] = self.candidate_target
        snapshot.update(self.price_snapshot(ctx, values))
        self.phase = "order"
        return PlaceOrder(
            kind="limit",
            direction=self.direction,
            price=self.entry_price,
            stop=self.initial_stop,
            target=target,
            # [P1] 初始及替換掛單均使用平台基礎倉位比例，無有效期。
            size_factor=self.params["size_factor"],
            indicators=snapshot,
        )

    def manage_live(self, ctx, m1):
        # [X4] 新目標必須仍在最新 M1 出場側收盤價的盈利方向。
        position = ctx.position
        order = ctx.order
        live = position if position is not None else order
        if live is None:
            return None
        target = live.target
        target_r = ctx.round_price(target)
        exit_close = m1["bid_close"] if self.direction == "long" else m1["ask_close"]
        exit_close_r = ctx.round_price(exit_close)
        new_target = None
        if self.candidate_target is not None:
            candidate_r = ctx.round_price(self.candidate_target)
            if self.direction == "long":
                can_submit = candidate_r < target_r and candidate_r > exit_close_r
            else:
                can_submit = candidate_r > target_r and candidate_r < exit_close_r
            if can_submit:
                new_target = self.candidate_target
                target = new_target
        if position is None:
            if new_target is not None:
                return self.make_order(ctx, m1, new_target)
            return None
        # [S3] [S4] 距離用原始價格相減，價格衍生距離亦先按平台取整。
        distance = target - exit_close if self.direction == "long" else exit_close - target
        distance_r = ctx.round_price(distance)
        limit_r = ctx.round_price(self.params["breakeven_distance"] * self.point_price)
        new_stop = None
        if 0 < distance_r <= limit_r:
            entry_r = ctx.round_price(position.entry_price)
            stop_r = ctx.round_price(position.stop)
            if self.direction == "long":
                improve = entry_r > stop_r and entry_r < exit_close_r
            else:
                improve = entry_r < stop_r and entry_r > exit_close_r
            if improve:
                new_stop = position.entry_price
        # [X4] [X5] 目標更新與保本合併成最多一條指令。
        if new_target is not None or new_stop is not None:
            return Modify(stop=new_stop, target=new_target)
        return None

    def on_bar(self, ctx):
        # [D1] 判定週期固定為 M1，未宣告其他可調優週期。
        # [X5] 先同步掛單、成交、拒單或全部平倉的結果。
        allow_new = True
        if self.phase == "order":
            if ctx.position is not None:
                self.phase = "position"
            elif ctx.order is None:
                self.clear_wave()
                allow_new = False
        elif self.phase == "position" and ctx.position is None:
            self.clear_wave()
            allow_new = False

        # [D1] [D2] 只取所需的 H4 窗口，未更新時不重算指標或分型。
        frame = ctx.bars("H4", self.h4_need)
        times = frame["close_time"].to_numpy() if len(frame) else np.asarray([])
        new_h4 = len(times) > 0 and (self.last_h4_close_time is None or times[-1] > self.last_h4_close_time)
        if not new_h4 and self.phase == "idle":
            return None
        m1 = self.collect_m1(ctx)
        if m1 is None:
            return None
        # [F2] [D6] 已存在候選失效時，本次不再接收別的突破。
        if self.phase == "candidate" and self.origin_invalid(ctx, m1):
            self.clear_wave()
            allow_new = False
        # [F2] 當次交出的 H4 不足分型窗口時不能新建候選。
        allow_new = allow_new and len(frame) >= self.h4_need

        if new_h4:
            # [D1] 僅對本次交出的資料轉數組；逐根新增並保存已知狀態。
            quotes = {
                name: frame[name].to_numpy()
                for name in ("bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close")
            }
            starts = frame["open_time"].to_numpy()
            first = 0 if self.last_h4_close_time is None else int(np.searchsorted(times, self.last_h4_close_time, side="right"))
            for index in range(first, len(times)):
                values = {
                    "high": (quotes["bid_high"][index] + quotes["ask_high"][index]) / 2,
                    "low": (quotes["bid_low"][index] + quotes["ask_low"][index]) / 2,
                    "close": (quotes["bid_close"][index] + quotes["ask_close"][index]) / 2,
                    "bid_low": quotes["bid_low"][index],
                    "ask_high": quotes["ask_high"][index],
                    "ask_low": quotes["ask_low"][index],
                    "bid_high": quotes["bid_high"][index],
                }
                # [D1] 行情狀態獨立於 indicators 快照，先保存原值及比較值。
                current = {name: float(value) for name, value in values.items()}
                current.update({f"{name}_r": ctx.round_price(value) for name, value in values.items()})
                current["open_time"] = starts[index]
                current["close_time"] = times[index]
                if not self.initialized:
                    # [D6] 初始化只建立分型與前收盤，不補做窗口中的突破。
                    self.h4_window.append(current)
                    self.last_h4_close_time = times[index]
                    if len(self.h4_window) == self.h4_need:
                        self.confirm_pivots()
                        self.initialized = True
                    continue
                allow_new = self.advance_h4(ctx, current, m1, allow_new)

        # [X5] 持倉優先合併改單；掛單只替換目標；候選才可初次掛單。
        if self.phase in ("position", "order"):
            return self.manage_live(ctx, m1)
        if self.phase == "candidate" and self.end is not None:
            # [E6] [F1] [F2] 終點確認當次通過全部檢查後只提交一次。
            return self.make_order(ctx, m1, self.end["price"])
        return None
