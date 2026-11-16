"""H4 結構突破與兩級流動性限價模型；唯一依據為同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "fractal_side": 1,
    "gap_bars": 3,
    "fib_ratio": 0.5,
    "liquidity_count": 2,
    "double_breaks": 2,
    "pause_sweeps": 2,
    "max_entries": 2,
    "model_entries": 1,
    "stop_buffer": 5,
    "rr_min": 1.5,
    "rr_max": 2,
    "reward_ratio": 1.5,
    "size_factor": 1,
}


class Strategy:
    title = "H4 結構突破、流動性分級入場與固定風險回報止盈"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未定義參數：{sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, expected in DEFAULTS.items():
            value = values[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != expected):
                raise ValueError(f"{name} 為固定參數，只接受 {expected}")
            values[name] = int(value) if isinstance(expected, int) else float(value)
        # [X1] 固定倍數仍須在規則單所列上下界內。
        if not values["rr_min"] <= values["reward_ratio"] <= values["rr_max"]:
            raise ValueError("reward_ratio 超出規則單上下界")
        self.params = values
        # [D1] [D2] 每次回測均由空的已見資料狀態開始。
        self.h4 = {"recent": [], "high": None, "low": None, "snapshot": {}}
        self.daily = {"recent": [], "high": None, "low": None, "snapshot": {}}
        self.weekly = {"recent": [], "high": None, "low": None, "snapshot": {}}
        self.last_h4_time = None
        self.last_daily_time = None
        self.last_decision_time = None
        self.decision_number = 0
        # [D8] 第一個日曆週組即使看似完整也捨去。
        self.week_key = None
        self.week_bar = None
        self.discard_week = True
        self.week_direction = 0
        self.direction = 0
        self.reverse_refs = set()
        self.reverse_events = []
        self.direction_snapshot = {}
        # [D3] [D4] 存活起點以時間排序，價格具有單調性。
        self.buy_origins = []
        self.sell_origins = []
        self.history = []
        self.extrema = []
        # [D5] [D6] 僅推進當前組；已完成候選只處理其首次觸及。
        self.current_group = None
        self.group_for_bar = []
        self.buy_liquidity = []
        self.sell_liquidity = []
        self.liquidity_snapshot = {}
        # [D10] 所有原識別保留；live_waves 只含仍需推進的新資料狀態。
        self.waves = {}
        self.live_waves = {}
        self.current_wave = None
        self.closed_seen = 0
        self.counted_entries = set()
        self.submissions = {}
        self.active_submission = None
        self.awaiting = []
        # [F2] [F3] 重設時凍結參照，不隨後續分型移動。
        self.paused = False
        self.sweep_count = 0
        self.main_low = None
        self.main_high = None
        self.reset_time = None
        self.sweep_events = []
        self.sweep_snapshot = {}

    def put_price(self, ctx, snapshot, name, value):
        """只寫核對快照；判斷不從 snapshot 讀值。"""
        snapshot[name] = float(value)
        snapshot[name + "_r"] = ctx.round_price(float(value))

    def prefixed(self, snapshot, prefix):
        return {prefix + name: value for name, value in snapshot.items()}

    def bar_snapshot(self, bar, previous, prefix):
        snapshot = {prefix + "time": str(bar["close_time"])}
        for field in ("open_px", "high", "low", "close"):
            snapshot[prefix + field] = bar[field]
            snapshot[prefix + field + "_r"] = bar[field + "_r"]
            if previous is not None:
                snapshot[prefix + field + "_prev"] = previous[field]
                snapshot[prefix + field + "_prev_r"] = previous[field + "_r"]
        return snapshot

    def collect_bars(self, ctx, timeframe, count, last_time):
        # [D1] 所需數據表：取最小窗口，欄位一次轉成 NumPy；不掃 pandas 行。
        frame = ctx.bars(timeframe, count)
        mid = {
            field: (frame["bid_" + field].to_numpy()
                    + frame["ask_" + field].to_numpy()) / 2
            for field in ("open", "high", "low", "close")
        }
        starts = frame["open_time"].to_numpy()
        finishes = frame["close_time"].to_numpy()
        result = []
        for index in range(len(finishes)):
            finish = finishes[index]
            if finish > ctx.now or (last_time is not None and finish <= last_time):
                continue
            bar = {"open_time": starts[index], "close_time": finish}
            for field in ("open", "high", "low", "close"):
                key = "open_px" if field == "open" else field
                bar[key] = float(mid[field][index])
                bar[key + "_r"] = ctx.round_price(bar[key])
            result.append(bar)
        return result

    def advance_structure(self, state, bar, available_at, prefix):
        # [D2] 新確認分型先成為當根結構參照；中心與確認時間分開。
        recent = state["recent"]
        previous = recent[-1] if recent else None
        recent.append(bar)
        width = self.params["fractal_side"] * 2 + 1
        if len(recent) > width:
            recent.pop(0)
        confirmed = {}
        decision_snapshot = self.bar_snapshot(bar, previous, prefix)
        for offset, item in enumerate(recent):
            for side in ("high", "low"):
                label = prefix + "window_" + str(offset) + "_" + side
                decision_snapshot[label] = item[side]
                decision_snapshot[label + "_r"] = item[side + "_r"]
        if len(recent) == width:
            center = recent[self.params["fractal_side"]]
            for side in ("high", "low"):
                center_r = center[side + "_r"]
                others = [item[side + "_r"] for item in recent if item is not center]
                valid = (all(center_r > other for other in others) if side == "high"
                         else all(center_r < other for other in others))
                if valid:
                    evidence = {}
                    for offset, item in enumerate(recent):
                        label = prefix + side + "_fractal_" + str(offset)
                        evidence[label] = item[side]
                        evidence[label + "_r"] = item[side + "_r"]
                    fractal = {"bar": center, "price": center[side], "price_r": center_r,
                               "time": center["open_time"], "confirmed_at": available_at,
                               "broken_at": None, "snapshot": evidence}
                    state[side] = fractal
                    confirmed[side] = fractal
        events = []
        for side in ("high", "low"):
            reference = state[side]
            if reference is not None:
                label = prefix + side + "_reference"
                decision_snapshot[label] = reference["price"]
                decision_snapshot[label + "_r"] = reference["price_r"]
                decision_snapshot[label + "_prev"] = reference["price"]
                decision_snapshot[label + "_prev_r"] = reference["price_r"]
        state["snapshot"] = decision_snapshot
        if previous is not None:
            for side, direction in (("high", 1), ("low", -1)):
                reference = state[side]
                if reference is None or reference["broken_at"] is not None:
                    continue
                crossed = (bar["close_r"] > reference["price_r"]
                           and previous["close_r"] <= reference["price_r"]
                           if direction == 1 else
                           bar["close_r"] < reference["price_r"]
                           and previous["close_r"] >= reference["price_r"])
                if crossed:
                    reference["broken_at"] = available_at
                    evidence = dict(decision_snapshot)
                    evidence.update(reference["snapshot"])
                    evidence[prefix + "bos_reference"] = reference["price"]
                    evidence[prefix + "bos_reference_r"] = reference["price_r"]
                    evidence[prefix + "bos_reference_prev"] = reference["price"]
                    evidence[prefix + "bos_reference_prev_r"] = reference["price_r"]
                    events.append({"direction": direction, "reference": reference,
                                   "time": available_at, "bar": bar, "snapshot": evidence})
        # [D2] 兩參照即使競合也都已登記首次突破；中心同時則沒有方向事件。
        if len(events) == 2:
            if events[0]["reference"]["time"] == events[1]["reference"]["time"]:
                return confirmed, None
            events.sort(key=lambda event: event["reference"]["time"])
        return confirmed, events[-1] if events else None

    def reset_sweeps(self, time, release):
        # [F3] 週線重設保留已開啟的暫停，日線雙破與 H4 BOS 才解除。
        self.sweep_count = 0
        self.main_low = self.h4["low"]
        self.main_high = self.h4["high"]
        self.reset_time = time
        self.sweep_events = []
        if release:
            self.paused = False

    def revoke_other_directions(self):
        # [F1] [F5] 方向回來不自動授權，須後續同向 H4 BOS。
        for wave in self.live_waves.values():
            if wave["direction"] != self.direction:
                wave["authorized"] = False

    def higher_event(self, event, weekly):
        # [D8] 事件只在首次可用時刻推進，從不回填週界。
        if event is None:
            return
        direction = event["direction"]
        old_direction = self.direction
        if weekly:
            self.week_direction = direction
            self.direction = direction
            self.reverse_refs.clear()
            self.reverse_events = []
            self.direction_snapshot = dict(event["snapshot"])
            if old_direction != direction:
                self.reset_sweeps(event["time"], False)  # [F3]
        elif self.week_direction:
            if direction == self.direction:
                self.reverse_refs.clear()
                self.reverse_events = []
            else:
                identity = (direction, event["reference"]["time"])
                if identity not in self.reverse_refs:
                    self.reverse_refs.add(identity)
                    self.reverse_events.append(event["snapshot"])
                if len(self.reverse_refs) >= self.params["double_breaks"]:
                    self.direction = direction
                    evidence = dict(self.direction_snapshot)
                    for index, snapshot in enumerate(self.reverse_events):
                        evidence.update(self.prefixed(snapshot, "reverse_" + str(index) + "_"))
                    self.direction_snapshot = evidence
                    self.reverse_refs.clear()
                    self.reverse_events = []
                    self.reset_sweeps(event["time"], True)  # [F2] [F3]
        if old_direction != self.direction:
            self.revoke_other_directions()  # [F1] [F5]

    def advance_daily(self, ctx, bar):
        # [D8] ISO 日曆週的鍵恰為 UTC 星期一 00 時起的分組。
        utc_start = bar["open_time"].tz_convert("UTC")
        calendar = utc_start.isocalendar()
        key = (calendar.year, calendar.week)
        if self.week_key is not None and key != self.week_key:
            if self.discard_week:
                self.discard_week = False
            else:
                # [D1] 同時刻封存週線先於當根 D1。
                sealed = dict(self.week_bar)
                sealed["close_time"] = bar["close_time"]
                for field in ("open_px", "high", "low", "close"):
                    sealed[field + "_r"] = ctx.round_price(sealed[field])
                _, event = self.advance_structure(
                    self.weekly, sealed, bar["close_time"], "weekly_")
                self.higher_event(event, True)
        if key != self.week_key:
            self.week_key = key
            self.week_bar = dict(bar)
        else:
            # [D8] 算術極值保存原值，所有方向比較仍使用 round_price 的值。
            self.week_bar["high"] = float(np.maximum(self.week_bar["high"], bar["high"]))
            self.week_bar["low"] = float(np.minimum(self.week_bar["low"], bar["low"]))
            self.week_bar["close"] = bar["close"]
            self.week_bar["close_time"] = bar["close_time"]
        _, event = self.advance_structure(self.daily, bar, bar["close_time"], "daily_")
        self.higher_event(event, False)
        self.last_daily_time = bar["close_time"]

    def join_extrema(self, left, right):
        # [D4] 原始區間極值；[D6] 同取整價的候選中心另取時間最後者。
        high_bar = right[2] if right[2]["high_r"] >= left[2]["high_r"] else left[2]
        low_bar = right[-1] if right[-1]["low_r"] <= left[-1]["low_r"] else left[-1]
        return (float(np.maximum(left[0], right[0])),
                float(np.minimum(left[1], right[1])), high_bar, low_bar)

    def append_extrema(self, bar):
        # [D4] 只登記新根的倍增區間；BOS 查詢不重掃起點以來的歷史。
        blocks = [(bar["high"], bar["low"], bar, bar)]
        end = len(self.extrema)
        span = 1
        level = 0
        while span * 2 <= end + 1:
            blocks.append(self.join_extrema(self.extrema[end - span][level], blocks[level]))
            span *= 2
            level += 1
        self.extrema.append(blocks)

    def range_extrema(self, start, end):
        # [D4] [D6] 兩個重疊的已保存區間即可查詢，不計算任何未見數據。
        length = end - start + 1
        level = length.bit_length() - 1
        span = 1 << level
        return self.join_extrema(self.extrema[start + span - 1][level], self.extrema[end][level])

    def insert_liquidity(self, candidate, direction):
        # [D6] 價格單調的存活表，之後觸及只從尾端移除一次。
        items = self.buy_liquidity if direction == 1 else self.sell_liquidity
        lo, hi = 0, len(items)
        while lo < hi:
            middle = (lo + hi) // 2
            if direction * items[middle]["price_r"] <= direction * candidate["price_r"]:
                lo = middle + 1
            else:
                hi = middle
        items.insert(lo, candidate)

    def group_candidate(self, group, start, end):
        # [D5] [D6] 起點若在連續組內，僅提取起點之後的組尾。
        direction = group["direction"]
        side = "low" if direction == 1 else "high"
        reference = self.history[start][side + "_before"]
        if reference is None:
            return None
        extreme = self.range_extrema(start, end)
        center = extreme[-1] if direction == 1 else extreme[2]
        price, price_r = center[side], center[side + "_r"]
        allowed = price_r >= reference["price_r"] if direction == 1 else price_r <= reference["price_r"]
        evidence = dict(reference["snapshot"])
        evidence.update(self.bar_snapshot(center, self.history[center["index"] - 1]
                                         if center["index"] else None, "liquidity_center_"))
        evidence["group_extreme"] = price
        evidence["group_extreme_r"] = price_r
        evidence["group_reference"] = reference["price"]
        evidence["group_reference_r"] = reference["price_r"]
        self.liquidity_snapshot.update(self.prefixed(
            evidence, "group_check_" + str(len(self.liquidity_snapshot)) + "_"))
        if not allowed:
            return None
        return {"price": price, "price_r": price_r, "center": center["open_time"],
                "start": start, "end": end, "snapshot": evidence}

    def advance_liquidity(self, bar):
        # [D5] [D6] 只更新新根：反色連續組、等開收結束、後續觸及。
        self.liquidity_snapshot = {}
        color = 1 if bar["close_r"] < bar["open_px_r"] else (
            -1 if bar["close_r"] > bar["open_px_r"] else 0)
        group = self.current_group
        if group is not None and color != group["direction"]:
            candidate = self.group_candidate(group, group["start"], group["end"])
            if candidate is not None:
                self.insert_liquidity(candidate, group["direction"])
            self.current_group = None
        # [D6] 組內不自掃；已完成組在本根的觸及仍須剔除。
        while self.buy_liquidity and bar["low_r"] <= self.buy_liquidity[-1]["price_r"]:
            self.buy_liquidity.pop()
        while self.sell_liquidity and bar["high_r"] >= self.sell_liquidity[-1]["price_r"]:
            self.sell_liquidity.pop()
        if color:
            if self.current_group is None:
                self.current_group = {"direction": color, "start": bar["index"], "end": bar["index"]}
            self.current_group["end"] = bar["index"]
        self.group_for_bar.append(self.current_group)
        # [D6] 缺口第一根之後即檢查觸及，並以第一根形成前的分型作參照。
        if len(self.history) >= self.params["gap_bars"]:
            first = self.history[-self.params["gap_bars"]]
            middle = self.history[-2]
            reference = first["high_before"]
            if (reference is not None and middle["close_r"] < middle["open_px_r"]
                    and bar["high_r"] < first["low_r"]
                    and first["high_r"] <= reference["price_r"]
                    and middle["high_r"] < first["high_r"]):
                evidence = dict(reference["snapshot"])
                for label, item in (("first_", first), ("middle_", middle), ("last_", bar)):
                    evidence.update(self.bar_snapshot(item, None, "gap_" + label))
                evidence["gap_reference"] = reference["price"]
                evidence["gap_reference_r"] = reference["price_r"]
                self.insert_liquidity({"price": first["high"], "price_r": first["high_r"],
                                       "center": first["open_time"], "start": first["index"],
                                       "end": bar["index"], "snapshot": evidence}, -1)

    def remove_swept_origins(self, bar):
        # [D4] [F5] 新極值只彈出被嚴格穿越的尾端起點，各起點最多刪一次。
        for items, direction, side in ((self.buy_origins, 1, "low"),
                                       (self.sell_origins, -1, "high")):
            while items and (bar[side + "_r"] < items[-1]["price_r"] if direction == 1
                             else bar[side + "_r"] > items[-1]["price_r"]):
                origin = items.pop()
                key = (direction, origin["time"])
                if key in self.waves:
                    wave = self.waves[key]
                    wave["valid"] = False
                    wave["authorized"] = False
                    self.live_waves.pop(key, None)

    def confirm_origins(self, confirmed):
        # [D3] [D4] 中心收盤時的清掃資格已記下，僅在分型確認後啟用。
        for side, direction, items in (("low", 1, self.buy_origins),
                                       ("high", -1, self.sell_origins)):
            fractal = confirmed.get(side)
            if fractal is not None and fractal["bar"][side + "_origin"]:
                items.append({"time": fractal["time"], "index": fractal["bar"]["index"],
                              "price": fractal["price"], "price_r": fractal["price_r"],
                              "snapshot": {**fractal["snapshot"],
                                           **fractal["bar"][side + "_origin_snapshot"]}})

    def latest_origin(self, direction, before):
        # [D4] 時間二分，取嚴格早於被突破分型中心的最後存活起點。
        items = self.buy_origins if direction == 1 else self.sell_origins
        lo, hi = 0, len(items)
        while lo < hi:
            middle = (lo + hi) // 2
            if items[middle]["time"] < before:
                lo = middle + 1
            else:
                hi = middle
        return items[lo - 1] if lo else None

    def in_zone(self, wave, price_r):
        # [D7] 多頭 (A, M]，空頭 [M, B)，取整後比較。
        if wave["direction"] == 1:
            return wave["a_r"] < price_r <= wave["mid_r"]
        return wave["mid_r"] <= price_r < wave["b_r"]

    def establish_wave(self, ctx, event):
        # [D4] [E1] [E2] 相同識別沿用凍結邊界、流動性及實際成交數。
        direction = event["direction"]
        origin = self.latest_origin(direction, event["reference"]["time"])
        if origin is None:
            return
        key = (direction, origin["time"])
        if key not in self.waves:
            bar = event["bar"]
            extrema = self.range_extrema(origin["index"], bar["index"])
            a = origin["price"] if direction == 1 else extrema[1]
            b = extrema[0] if direction == 1 else origin["price"]
            mid = a + self.params["fib_ratio"] * (b - a)
            wave = {"key": key, "direction": direction, "a": a, "b": b, "mid": mid,
                    "a_r": ctx.round_price(a), "b_r": ctx.round_price(b), "mid_r": ctx.round_price(mid),
                    "bos_time": bar["open_time"], "valid": True, "authorized": False,
                    "entries": 0, "model_counts": {1: 0, 2: 0}, "rejected": {1: False, 2: False},
                    "model_one_disabled": False, "pairs": [], "pending_pairs": [],
                    "entry_one": None, "choch_snapshot": {}, "shallow": None, "deep": None,
                    "shallow_touch": None, "deep_touch": None, "awaiting": False,
                    "snapshot": {**origin["snapshot"], **event["snapshot"]},
                    "authorization_snapshot": dict(event["snapshot"])}
            candidates = list(self.buy_liquidity if direction == 1 else self.sell_liquidity)
            start = origin["index"] + 1
            # [D6] BOS 當根仍在反色組中時，以已見組段參與首次凍結。
            group = self.current_group
            if group is not None and group["direction"] == direction and group["start"] > origin["index"]:
                candidate = self.group_candidate(group, group["start"], group["end"])
                if candidate is not None:
                    candidates.append(candidate)
            # [D6] 起點中心不提取；跨過起點的連續組按排除中心後的組尾計算。
            if start <= bar["index"]:
                group = self.group_for_bar[start]
                if group is not None and group["direction"] == direction and group["start"] <= origin["index"]:
                    candidate = self.group_candidate(group, start, group["end"])
                    if candidate is not None:
                        untouched = True
                        if group["end"] < bar["index"]:
                            later = self.range_extrema(group["end"] + 1, bar["index"])
                            later_px = later[1] if direction == 1 else later[0]
                            later_r = ctx.round_price(later_px)
                            untouched = (later_r > candidate["price_r"] if direction == 1
                                         else later_r < candidate["price_r"])
                            self.put_price(ctx, candidate["snapshot"], "after_group_extreme", later_px)
                        if untouched:
                            candidates.append(candidate)
            # [D6] [D7] 僅在新識別首次建立時凍結；不在每根重建歷史候選。
            merged = {}
            for index, candidate in enumerate(candidates):
                if candidate["start"] <= origin["index"]:
                    continue
                wave["snapshot"].update(self.prefixed(candidate["snapshot"], "candidate_" + str(index) + "_"))
                price_r = candidate["price_r"]
                if not (wave["a_r"] < price_r < wave["b_r"] and self.in_zone(wave, price_r)):
                    continue
                old = merged.get(price_r)
                if old is None or candidate["center"] > old["center"]:
                    merged[price_r] = candidate
            levels = sorted(merged.values(), key=lambda item: item["price_r"])
            if len(levels) > self.params["liquidity_count"]:
                levels = [levels[0], levels[-1]]
            if levels:
                wave["deep"] = levels[0] if direction == 1 else levels[-1]
                if len(levels) > 1:
                    wave["shallow"] = levels[-1] if direction == 1 else levels[0]
            self.waves[key] = wave
            self.live_waves[key] = wave
        wave = self.waves[key]
        self.current_wave = key
        # [F1] [F3] [F5] 只有此同向 BOS 可以恢復授權。
        wave["authorized"] = wave["valid"] and direction == self.direction and not self.paused
        wave["authorization_snapshot"] = dict(event["snapshot"])

    def entry_plan(self, ctx, wave, model, price):
        direction = wave["direction"]
        # [S1] [S2] [S3] 基本信息固定的每點價格是單位換算，非新增參數。
        buffer = self.params["stop_buffer"] * float("0.0001")
        anchor = (wave["shallow"]["price"] if model == 1 else
                  wave["a"] if direction == 1 else wave["b"])
        stop = anchor - direction * buffer
        # [X1] [X2] 用掛單原價及止損原價算固定目標，傳入引擎時不取整。
        target = price + self.params["reward_ratio"] * (price - stop)
        price_r, stop_r, target_r = (ctx.round_price(value) for value in (price, stop, target))
        # [E6] 價格方向與 D7 區域，任意所需相等均拒絕送單。
        executable = (direction * (price_r - stop_r) > 0
                      and direction * (target_r - price_r) > 0 and self.in_zone(wave, price_r))
        return {"price": price, "stop": stop, "target": target, "executable": executable}

    def advance_wave(self, ctx, wave, bar, confirmed):
        # [D7] 先記深層，再處理淺層及 CHoCH；同根深層優先。
        if wave["deep"] is None:
            return
        direction = wave["direction"]
        extreme_r = bar["low_r"] if direction == 1 else bar["high_r"]
        for layer in ("deep", "shallow"):
            level = wave[layer]
            if level is not None and wave[layer + "_touch"] is None:
                touched = extreme_r <= level["price_r"] if direction == 1 else extreme_r >= level["price_r"]
                if touched:
                    wave[layer + "_touch"] = bar["open_time"]
                    wave["snapshot"].update(self.bar_snapshot(bar, self.history[-2]
                                                            if len(self.history) > 1 else None,
                                                            layer + "_touch_"))
        # [D9] 已凍結或深層已觸及後，後續分型不移價。
        if (wave["shallow_touch"] is None or wave["deep_touch"] is not None
                or wave["entry_one"] is not None or wave["model_one_disabled"]):
            return
        same_side = "low" if direction == 1 else "high"
        opposite = "high" if direction == 1 else "low"
        fractal = confirmed.get(same_side)
        if fractal is not None and fractal["time"] >= wave["shallow_touch"]:
            # [D1] [D9] 配對用中心當時已確認的對側分型，不能用今天的參照回填。
            reference = fractal["bar"][opposite + "_at_close"]
            if (reference is not None and wave["bos_time"] < reference["time"] < fractal["time"]):
                pair = {"fractal": fractal, "reference": reference,
                        "confirmed_at": fractal["confirmed_at"]}
                wave["pairs"].append(pair)
                plan = self.entry_plan(ctx, wave, 1, reference["price"])
                # [D9] 原始配對全保留；固定區域或價格方向永不合格者不加入比較表。
                if plan["executable"]:
                    wave["pending_pairs"].append(pair)
        if len(self.history) < 2 or not wave["pending_pairs"]:
            return
        previous = self.history[-2]
        # [D9] 向量比較保存的配對，只推進新根；不回掃舊 K 線。
        pairs = wave["pending_pairs"]
        prices = np.array([pair["reference"]["price_r"] for pair in pairs])
        available = np.array([pair["confirmed_at"] < bar["close_time"] for pair in pairs])
        crossings = ((bar["close_r"] > prices) & (previous["close_r"] <= prices) if direction == 1
                     else (bar["close_r"] < prices) & (previous["close_r"] >= prices))
        qualified = np.flatnonzero(available & crossings)
        if not len(qualified):
            return
        # [D9] 同根只在全條件合格者中，以同向配對分型中心最後者決勝。
        pair = max((pairs[int(index)] for index in qualified), key=lambda item: item["fractal"]["time"])
        wave["entry_one"] = pair["reference"]["price"]
        evidence = self.bar_snapshot(bar, previous, "choch_")
        evidence.update(self.prefixed(pair["fractal"]["snapshot"], "choch_paired_"))
        evidence.update(self.prefixed(pair["reference"]["snapshot"], "choch_reference_"))
        self.put_price(ctx, evidence, "choch_level", pair["reference"]["price"])
        self.put_price(ctx, evidence, "choch_level_prev", pair["reference"]["price"])
        # [D9] 留下同根所有參與篩選配對的比較值，供核對競合排序。
        for index, compared in enumerate(pairs):
            label = "choch_compared_" + str(index) + "_"
            level = compared["reference"]["price"]
            self.put_price(ctx, evidence, label + "level", level)
            self.put_price(ctx, evidence, label + "level_prev", level)
            checks = self.entry_plan(ctx, wave, 1, level)
            for name in ("price", "stop", "target"):
                self.put_price(ctx, evidence, label + name, checks[name])
            evidence[label + "center"] = str(compared["fractal"]["time"])
            evidence[label + "confirmed_at"] = str(compared["confirmed_at"])
        evidence["choch_pair_center"] = str(pair["fractal"]["time"])
        wave["choch_snapshot"] = evidence

    def advance_h4(self, ctx, bar):
        # [D1] 歷史根的前置參照與收盤時參照各自保存，禁止事後回填。
        bar["index"] = len(self.history)
        bar["high_before"], bar["low_before"] = self.h4["high"], self.h4["low"]
        confirmed, event = self.advance_structure(self.h4, bar, bar["close_time"], "h4_")
        for side in ("high", "low"):
            bar[side + "_at_close"] = self.h4[side]
            reference_h4, reference_daily = self.h4[side], self.daily[side]
            evidence = {}
            swept = False
            for label, reference in (("h4_", reference_h4), ("daily_", reference_daily)):
                if reference is not None:
                    evidence.update(self.prefixed(reference["snapshot"], "origin_" + label))
                    evidence["origin_" + label + "reference"] = reference["price"]
                    evidence["origin_" + label + "reference_r"] = reference["price_r"]
                    swept = swept or (bar[side + "_r"] < reference["price_r"] if side == "low"
                                      else bar[side + "_r"] > reference["price_r"])
            evidence["origin_extreme"] = bar[side]
            evidence["origin_extreme_r"] = bar[side + "_r"]
            bar[side + "_origin"], bar[side + "_origin_snapshot"] = swept, evidence
        self.history.append(bar)
        self.append_extrema(bar)
        self.remove_swept_origins(bar)
        self.confirm_origins(confirmed)
        self.advance_liquidity(bar)
        # [D7] [D9] 每個仍存活的波段只接收這根新資料，不重新識別既有波段。
        for wave in tuple(self.live_waves.values()):
            self.advance_wave(ctx, wave, bar, confirmed)
        # [F2] [F3] 重設同根不清掃；週線或日線的同時刻重設亦適用。
        if event is not None:
            self.reset_sweeps(bar["close_time"], True)
            for wave in self.live_waves.values():
                if wave["direction"] != event["direction"]:
                    wave["authorized"] = False  # [F5]
        previous_count = self.sweep_count
        evidence = self.bar_snapshot(bar, self.history[-2] if len(self.history) > 1 else None, "sweep_")
        reference = self.main_low if self.direction == 1 else self.main_high
        if reference is not None:
            evidence.update(self.prefixed(reference["snapshot"], "sweep_reference_"))
            evidence["sweep_level"] = reference["price"]
            evidence["sweep_level_r"] = reference["price_r"]
        swept = False
        if self.direction and reference is not None and self.reset_time != bar["close_time"]:
            swept = (bar["low_r"] < reference["price_r"] <= bar["close_r"] if self.direction == 1
                     else bar["high_r"] > reference["price_r"] >= bar["close_r"])
        if swept:
            self.sweep_count += 1
            if len(self.sweep_events) < self.params["pause_sweeps"]:
                self.sweep_events.append(dict(evidence))
        if self.sweep_count >= self.params["pause_sweeps"]:
            self.paused = True
            for wave in self.live_waves.values():
                wave["authorized"] = False  # [F3] [F5]
        evidence["sweep_count_prev"], evidence["sweep_count"] = previous_count, self.sweep_count
        self.sweep_snapshot = evidence
        if event is not None:
            self.establish_wave(ctx, event)
        self.last_h4_time = bar["close_time"]

    def count_entry(self, submission, direction, entry_time):
        # [D10] [F4] 開倉時刻去重，持倉和之後的平倉記錄不重複計次。
        identity = (direction, entry_time)
        if identity in self.counted_entries:
            return
        self.counted_entries.add(identity)
        wave = self.waves[submission["wave"]]
        model = submission["model"]
        wave["entries"] += 1
        wave["model_counts"][model] += 1
        wave["rejected"][model] = False
        wave["awaiting"] = False
        submission["filled"] = True
        if model == 2:
            # [E5] 模型二一旦成交，本波段結束新入場。
            wave["model_one_disabled"] = True
            self.live_waves.pop(wave["key"], None)

    def reconcile(self, ctx):
        # [D10] 先核對新增平倉，再核對持倉，涵蓋兩次判定間的完整開平。
        trades = ctx.closed_trades
        for index in range(self.closed_seen, len(trades)):
            trade = trades[index]
            submission = self.submissions.get(trade.signal_time)
            if submission is not None:
                self.count_entry(submission, trade.direction, trade.entry_time)
        self.closed_seen = len(trades)
        active = self.active_submission
        if ctx.position is not None and active is not None and not active["filled"]:
            position = ctx.position
            if position.direction == active["direction"] and position.entry_time >= active["time"]:
                self.count_entry(active, position.direction, position.entry_time)
        # [E6] 待核對期間新出現的持倉也先歸屬成交，再判斷是否拒單。
        if ctx.position is not None:
            position = ctx.position
            for submission in self.awaiting:
                if (not submission["filled"] and position.direction == submission["direction"]
                        and position.entry_time >= submission["time"]):
                    self.count_entry(submission, position.direction, position.entry_time)
        # [E6] 消失當次先待核對，到下一次 H4 判定仍無成交才標拒單。
        still_awaiting = []
        for submission in self.awaiting:
            wave = self.waves[submission["wave"]]
            if submission["filled"]:
                wave["awaiting"] = False
            elif self.decision_number > submission["missing_at"]:
                wave["rejected"][submission["model"]] = True
                wave["awaiting"] = False
            else:
                still_awaiting.append(submission)
        self.awaiting = still_awaiting
        if active is not None:
            if active["filled"]:
                self.active_submission = None
            elif ctx.order is None or ctx.order.signal_time != active["time"]:
                active["missing_at"] = self.decision_number
                self.waves[active["wave"]]["awaiting"] = True
                self.awaiting.append(active)
                self.active_submission = None

    def usable_model(self, wave, model):
        # [E5] [E6] 每模型實際成交上限；拒單不重送，模型二成交後全停。
        return (wave["model_counts"][2] < self.params["model_entries"]
                and wave["model_counts"][model] < self.params["model_entries"]
                and not wave["rejected"][model]
                and (model != 1 or not wave["model_one_disabled"]))

    def permitted(self, wave):
        # [E1] [E2] [F1] [F2] [F3] [F4] [F5]
        return (wave["valid"] and wave["authorized"] and wave["direction"] == self.direction
                and not self.paused and wave["entries"] < self.params["max_entries"]
                and wave["deep"] is not None)

    def withdraw(self, submission):
        # [E5] [F5] 撤換不是成交；未成交的模型一一經撤換即停用。
        if submission is not None:
            if submission["model"] == 1 and not submission["filled"]:
                self.waves[submission["wave"]]["model_one_disabled"] = True
            submission["withdrawn"] = True
        self.active_submission = None

    def choose_instruction(self, ctx):
        # [S3] [X2] [X3] 持倉不改絕對止損止盈，全倉交由引擎退出。
        if ctx.position is not None:
            return None
        wave = self.waves.get(self.current_wave)
        current = self.submissions.get(ctx.order.signal_time) if ctx.order is not None else None
        if ctx.order is not None:
            old_wave = self.waves[current["wave"]] if current is not None else None
            # [F5] [E6] 須先撤單時僅撤單，下一次 H4 才能安排新波段。
            if (old_wave is None or old_wave is not wave or not self.permitted(old_wave)
                    or not self.usable_model(old_wave, current["model"])
                    or (current["model"] == 1 and old_wave["deep_touch"] is not None
                        and not self.usable_model(old_wave, 2))):
                self.withdraw(current)
                return CancelOrder(reason="F5 波段失效、撤權、替代或模型已用盡")
        if wave is None or not self.permitted(wave) or wave["awaiting"]:
            return None
        # [E3] [E4] [E5] 先深層；合格 CHoCH 替換為淺層回踩，觸深再切回。
        model = 2
        if (wave["entry_one"] is not None and wave["deep_touch"] is None
                and self.usable_model(wave, 1)):
            model = 1
        if not self.usable_model(wave, model):
            return None
        if current is not None and current["model"] == model:
            return None  # [E5] 同模型保留原價，不重發。
        price = wave["entry_one"] if model == 1 else wave["deep"]["price"]
        plan = self.entry_plan(ctx, wave, model, price)
        if not plan["executable"]:
            return None  # [E6] 相等或價格方向不符，不送單。
        # [D10] 快照只記錄；所有比較均已用上面的狀態原值及取整值完成。
        snapshot = dict(wave["snapshot"])
        snapshot.update(self.prefixed(self.h4["snapshot"], "latest_"))
        snapshot.update(self.prefixed(self.daily["snapshot"], "latest_"))
        snapshot.update(self.prefixed(self.weekly["snapshot"], "latest_"))
        snapshot.update(self.liquidity_snapshot)
        snapshot.update(self.prefixed(wave["authorization_snapshot"], "authorization_"))
        snapshot.update(self.direction_snapshot)
        snapshot.update(self.sweep_snapshot)
        for index, evidence in enumerate(self.sweep_events):
            snapshot.update(self.prefixed(evidence, "counted_sweep_" + str(index) + "_"))
        snapshot.update(self.bar_snapshot(self.history[-1], self.history[-2]
                                         if len(self.history) > 1 else None, "signal_"))
        if model == 1:
            snapshot.update(wave["choch_snapshot"])
        for label in ("a", "b", "mid"):
            self.put_price(ctx, snapshot, label, wave[label])
            self.put_price(ctx, snapshot, label + "_prev", wave[label])
        for layer in ("shallow", "deep"):
            if wave[layer] is not None:
                self.put_price(ctx, snapshot, layer, wave[layer]["price"])
                self.put_price(ctx, snapshot, layer + "_prev", wave[layer]["price"])
        for label in ("price", "stop", "target"):
            self.put_price(ctx, snapshot, label, plan[label])
            self.put_price(ctx, snapshot, label + "_prev", plan[label])
        snapshot.update({"model": model, "wave_origin": str(wave["key"][1]),
                         "wave_direction": wave["direction"], "direction": self.direction,
                         "entries": wave["entries"], "model_entries": wave["model_counts"][model],
                         "sweep_count": self.sweep_count, "authorized": wave["authorized"]})
        if current is not None:
            self.withdraw(current)  # [E5] 模型切換以新單直接替換，毋須先發撤單。
        submission = {"time": ctx.now, "wave": wave["key"], "model": model,
                      "direction": "long" if wave["direction"] == 1 else "short",
                      "filled": False, "withdrawn": False, "missing_at": None}
        self.submissions[ctx.now] = submission
        self.active_submission = submission
        # [P1] 基礎倉位由平台決定；[P2] 每模型使用相同的 size_factor。
        return PlaceOrder(kind="limit", direction=submission["direction"], price=plan["price"],
                          stop=plan["stop"], target=plan["target"],
                          size_factor=self.params["size_factor"], indicators=snapshot)

    def on_bar(self, ctx):
        # [D1] H4 固定判定週期，不宣告可調優週期。
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":
            raise ValueError("本規則單僅允許 EURUSD / H4")
        if self.last_decision_time is not None and ctx.now <= self.last_decision_time:
            return None
        self.last_decision_time = ctx.now
        self.decision_number += 1
        self.reconcile(ctx)  # [D10] 成交歸屬先於本次結構事件。
        width = self.params["fractal_side"] * 2 + 1
        h4_bars = self.collect_bars(ctx, "H4", max(width, self.params["gap_bars"]), self.last_h4_time)
        daily_bars = self.collect_bars(ctx, "D1", width, self.last_daily_time)
        # [D1] 首次資料與增量資料都按可用收盤時間排序；同時先 D1（內部先週線）。
        events = [(bar["close_time"], 0, bar) for bar in daily_bars]
        events.extend((bar["close_time"], 1, bar) for bar in h4_bars)
        events.sort(key=lambda event: (event[0], event[1]))
        for _, timeframe_rank, bar in events:
            if timeframe_rank == 0:
                self.advance_daily(ctx, bar)
            else:
                self.advance_h4(ctx, bar)
        if not h4_bars:
            return None
        return self.choose_instruction(ctx)
