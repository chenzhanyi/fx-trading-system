"""大小週期 OB 與 Market Shift 回撤入場；僅實現本目錄規則單。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_left": 2,
    "swing_right": 2,
    "stop_buffer": 0.1,
    "entry_fraction": 1,
}


class Strategy:
    title = "大小週期 OB 與 Market Shift 回撤入場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 固定為 {default}")
        p["swing_left"] = int(p["swing_left"])
        p["swing_right"] = int(p["swing_right"])
        self.params = p

        # [D1] 所有跨柱狀態從空開始；窗口只供新柱的局部計算使用。
        self.h1 = {
            "last_close": None, "highs": [], "lows": [],
            "broken_highs": set(), "broken_lows": set(),
            "long": None, "short": None, "zones": [], "snapshot": {}, "shift_snapshot": {},
        }
        self.m15 = {
            "last_close": None, "highs": [], "lows": [],
            "broken_highs": set(), "broken_lows": set(),
            "long": None, "short": None, "zones": [], "snapshot": {}, "shift_snapshot": {},
        }
        self.selected_zone = None
        self.flow = None
        self.submitted = None

    def collect_events(self, ctx, timeframe, state, priority):
        # [D1] 嚴格使用指定窗口，初次只處理最新柱，不重放舊機會。
        need = self.params["swing_left"] + self.params["swing_right"] + 1
        bars = ctx.bars(timeframe, need)
        if len(bars) == 0:
            return []
        close_times = bars["close_time"].to_numpy()
        if state["last_close"] is None:
            indices = [len(close_times) - 1]
        else:
            indices = np.flatnonzero(close_times > state["last_close"])
        if len(indices) == 0:
            return []
        # [D1] 先轉數組；所有價格比較都使用 ctx 的取整契約。
        prices = {
            field: (bars[f"bid_{field}"].to_numpy()
                    + bars[f"ask_{field}"].to_numpy()) / 2
            for field in ("open", "high", "low", "close")
        }
        rounded = {
            field: np.array([ctx.round_price(float(value)) for value in values])
            for field, values in prices.items()
        }
        data = {
            "prices": prices, "rounded": rounded,
            "open_times": bars["open_time"].to_numpy(),
            "close_times": close_times,
        }
        return [(close_times[index], priority, state, data, int(index))
                for index in indices]

    def bar_snapshot(self, data, index):
        """只記錄已見數據，快照不回饋交易判斷。"""
        snap = {"bar_time": str(data["open_times"][index]),
                "close_time": str(data["close_times"][index])}
        for field, values in data["prices"].items():
            snap[f"{field}_px"] = float(values[index])
            snap[f"{field}_px_r"] = float(data["rounded"][field][index])
            if index > 0:
                snap[f"{field}_px_prev"] = float(values[index - 1])
                snap[f"{field}_px_prev_r"] = float(data["rounded"][field][index - 1])
        return snap

    def add_snapshot(self, destination, prefix, source):
        for key, value in source.items():
            destination[f"{prefix}_{key}"] = value

    def market_shift(self, state, data, index):
        # [D3] 先判定轉變；此時還沒有登記本柱剛確認的擺點。
        state["shift_snapshot"] = {}
        if index == 0 or len(state["highs"]) < 2 or len(state["lows"]) < 2:
            return None
        high_prev, high = state["highs"][-2:]
        low_prev, low = state["lows"][-2:]
        current = data["rounded"]["close"][index]
        previous = data["rounded"]["close"][index - 1]
        snap = self.bar_snapshot(data, index)
        for label, swing in (("swing_high", high), ("swing_high_prev", high_prev),
                             ("swing_low", low), ("swing_low_prev", low_prev)):
            snap[label] = swing["price"]
            snap[f"{label}_r"] = swing["price_r"]
            snap[f"{label}_time"] = str(swing["bar_time"])
            snap[f"{label}_confirmed"] = str(swing["confirmed"])
        state["shift_snapshot"] = snap
        falling = high["price_r"] < high_prev["price_r"] and low["price_r"] < low_prev["price_r"]
        rising = high["price_r"] > high_prev["price_r"] and low["price_r"] > low_prev["price_r"]
        if (falling and previous <= high["price_r"] < current
                and high["bar_time"] not in state["broken_highs"]):
            direction = "long"
            broken = high
            state["broken_highs"].add(high["bar_time"])
        elif (rising and previous >= low["price_r"] > current
              and low["bar_time"] not in state["broken_lows"]):
            direction = "short"
            broken = low
            state["broken_lows"].add(low["bar_time"])
        else:
            return None
        return {"direction": direction, "broken": broken,
                "bar_time": data["open_times"][index],
                "time": data["close_times"][index], "snapshot": snap}

    def confirm_swings(self, state, data, index):
        # [D2] 固定小窗口上的向量比較；不掃描既有擺點列表。
        left = self.params["swing_left"]
        right = self.params["swing_right"]
        if index < left + right:
            return
        center = index - right
        begin = center - left
        for field, collection, higher in (("high", "highs", True), ("low", "lows", False)):
            values = data["rounded"][field]
            neighbors = np.concatenate((values[begin:center], values[center + 1:index + 1]))
            confirmed = (bool(np.all(values[center] > neighbors)) if higher
                         else bool(np.all(values[center] < neighbors)))
            if confirmed:
                state[collection].append({
                    "price": float(data["prices"][field][center]),
                    "price_r": float(values[center]),
                    "bar_time": data["open_times"][center],
                    "confirmed": data["close_times"][index],
                })

    def fair_value_gap(self, data, index):
        # [D4] 三根相鄰柱；中柱不另加任何條件。
        if index < 2:
            return None
        first = index - 2
        values = data["rounded"]
        if values["low"][index] > values["high"][first]:
            direction = "long"
            lower = float(data["prices"]["high"][first])
            upper = float(data["prices"]["low"][index])
            lower_r = float(values["high"][first])
            upper_r = float(values["low"][index])
        elif values["high"][index] < values["low"][first]:
            direction = "short"
            lower = float(data["prices"]["high"][index])
            upper = float(data["prices"]["low"][first])
            lower_r = float(values["high"][index])
            upper_r = float(values["low"][first])
        else:
            return None
        snap = self.bar_snapshot(data, index)
        self.add_snapshot(snap, "first", self.bar_snapshot(data, first))
        snap.update({"lower": lower, "lower_r": lower_r,
                     "upper": upper, "upper_r": upper_r})
        return {"direction": direction, "first_time": data["open_times"][first],
                "time": data["close_times"][index], "snapshot": snap}

    def update_period(self, state, data, index):
        # [D1] [D3] 上一柱擺點判斷轉變，再登記本柱擺點，最後推進 OB。
        shift = self.market_shift(state, data, index)
        self.confirm_swings(state, data, index)
        gap = self.fair_value_gap(data, index)                       # [D4]
        raw = data["prices"]
        values = data["rounded"]
        bar_time = data["open_times"][index]
        close_time = data["close_times"][index]
        snap = self.bar_snapshot(data, index)
        # 本次實際用於擺點與 FVG 比較的窗口原值、取整值，只作核對記錄。
        period_snapshot = dict(snap)
        begin = max(0, index - self.params["swing_left"] - self.params["swing_right"])
        for offset in range(index - begin + 1):
            for field in ("high", "low"):
                key = f"window_{offset}_{field}"
                period_snapshot[key] = float(raw[field][index - offset])
                period_snapshot[f"{key}_r"] = float(values[field][index - offset])
        self.add_snapshot(period_snapshot, "shift", state["shift_snapshot"])
        state["snapshot"] = period_snapshot

        # [D5] 兩個方向來源獨立；只有新的反向實體柱才替換候選。
        source_direction = None
        if values["close"][index] < values["open"][index]:
            source_direction = "long"
        elif values["close"][index] > values["open"][index]:
            source_direction = "short"
        if source_direction is not None:
            state[source_direction] = {
                "direction": source_direction, "source_time": bar_time,
                "lower": float(raw["low"][index]), "upper": float(raw["high"][index]),
                "lower_r": float(values["low"][index]), "upper_r": float(values["high"][index]),
                "source_snapshot": snap, "departure": None, "gap": None, "shift": None,
            }

        created = []
        for direction in ("long", "short"):
            candidate = state[direction]
            if candidate is None or bar_time <= candidate["source_time"]:
                continue
            for bound in ("lower", "upper"):
                period_snapshot[f"candidate_{direction}_{bound}"] = candidate[bound]
                period_snapshot[f"candidate_{direction}_{bound}_r"] = candidate[f"{bound}_r"]
            # [D5] [F3] 離開之後（不含離開柱）任何含邊界重疊即淘汰。
            overlaps = (values["high"][index] >= candidate["lower_r"]
                        and values["low"][index] <= candidate["upper_r"])
            if candidate["departure"] is not None and overlaps:
                state[direction] = None
                continue
            if candidate["departure"] is None:
                departed = (values["low"][index] > candidate["upper_r"] if direction == "long"
                            else values["high"][index] < candidate["lower_r"])
                if departed:
                    candidate["departure"] = {"time": close_time, "snapshot": snap}
            # [D5] [F1] [F2] 保存首個合條件的證據；條件一旦成立便持續有效。
            if (candidate["gap"] is None and gap is not None
                    and gap["direction"] == direction
                    and gap["first_time"] >= candidate["source_time"]):
                candidate["gap"] = gap
            if (candidate["shift"] is None and shift is not None
                    and shift["direction"] == direction
                    and shift["bar_time"] > candidate["source_time"]):
                candidate["shift"] = shift
            if (candidate["departure"] is None or candidate["gap"] is None
                    or candidate["shift"] is None):
                continue
            # [D5] 首次同時滿足即建立，完成候選移出活動槽，不可再次建立。
            zone = {
                **candidate, "created": close_time, "consumed": False, "invalid": False,
                "completion_snapshot": snap,
            }
            state["zones"].append(zone)
            created.append(zone)
            state[direction] = None
        state["last_close"] = close_time                            # [D1]
        return created

    def zone_snapshot(self, zone):
        snap = {"direction": zone["direction"], "source_time": str(zone["source_time"]),
                "created": str(zone["created"]),
                "lower": zone["lower"], "lower_r": zone["lower_r"],
                "upper": zone["upper"], "upper_r": zone["upper_r"]}
        self.add_snapshot(snap, "source", zone["source_snapshot"])
        self.add_snapshot(snap, "departure", zone["departure"]["snapshot"])
        self.add_snapshot(snap, "gap", zone["gap"]["snapshot"])
        self.add_snapshot(snap, "shift", zone["shift"]["snapshot"])
        self.add_snapshot(snap, "completion", zone["completion_snapshot"])
        return snap

    def update_opportunity(self, ctx, data, index):
        # [D6] [E1] [F3] 首觸在建立之後；越界檢查先於流程啟動。
        zone = self.selected_zone
        if zone is None:
            return
        values = data["rounded"]
        current = values["close"][index]
        invalid = (current < zone["lower_r"] if zone["direction"] == "long"
                   else current > zone["upper_r"])
        if invalid:
            zone["invalid"] = True
            zone["consumed"] = True
            self.selected_zone = None
            self.flow = None
            return
        close_time = data["close_times"][index]
        if zone["consumed"] or close_time <= zone["created"]:
            return
        overlaps = (values["high"][index] >= zone["lower_r"]
                    and values["low"][index] <= zone["upper_r"])
        if not overlaps:
            return
        zone["consumed"] = True
        if ctx.position is None and ctx.order is None:
            self.flow = {
                "zone": zone, "touch_open": data["open_times"][index],
                "touch_close": close_time, "touch_snapshot": self.bar_snapshot(data, index),
                "phase": "confirm",
            }

    def pending_reason(self, data, index):
        # [E5] 大流程取消優先；小區域只檢查提交時刻之後的柱。
        if self.submitted is None:
            return None
        if self.flow is not self.submitted["flow"]:
            return "大 OB 失效或被取代"
        if data["close_times"][index] <= self.submitted["time"]:
            return None
        small = self.submitted["small"]
        values = data["rounded"]
        overlaps = (values["high"][index] >= small["lower_r"]
                    and values["low"][index] <= small["upper_r"])
        broken = (values["close"][index] < small["lower_r"] if small["direction"] == "long"
                  else values["close"][index] > small["upper_r"])
        if overlaps or broken:
            self.flow = None
            return "小 OB 已首觸未成交或已收盤越界"
        return None

    def evaluate_entry(self, ctx, small, data, index, flow):
        # [D7] 第一個合資格 OB 只評估一次，任何失敗都結束流程。
        self.flow = None
        big = flow["zone"]
        direction = big["direction"]
        entry = small["upper"] if direction == "long" else small["lower"]
        entry_r = ctx.round_price(entry)
        current_r = float(data["rounded"]["close"][index])
        # [E2] [E3] [E4] 只掛回撤單；收盤與掛單價相等時不掛。
        if direction == "long":
            if not entry_r < current_r:
                return None
        elif not entry_r > current_r:
            return None
        # [F4] 兩週期全部結構輸入均須已存在。
        if (len(self.h1["highs"]) < 2 or len(self.h1["lows"]) < 2
                or len(self.m15["highs"]) < 2 or len(self.m15["lows"]) < 2):
            return None

        # [S1] [S2] 點的價格換算是基本信息的固定品種單位，並非新增參數。
        buffer_price = self.params["stop_buffer"] * float("0.0001")
        stop = (small["lower"] - buffer_price if direction == "long"
                else small["upper"] + buffer_price)
        stop_r = ctx.round_price(stop)
        # [X1] [X2] 僅在實際掛單評估時，從已存 H1 擺點逆時序尋找第一個。
        swings = self.h1["highs"] if direction == "long" else self.h1["lows"]
        target_swing = None
        target_comparisons = []
        for swing in reversed(swings):
            target_comparisons.append(swing)
            valid = swing["price_r"] > entry_r if direction == "long" else swing["price_r"] < entry_r
            if valid:
                target_swing = swing
                break
        if target_swing is None:                                    # [F4] [X2]
            return None
        target = target_swing["price"]
        target_r = ctx.round_price(target)
        # [F4] 取整後嚴格排序，交引擎的價格仍保持原值。
        valid_prices = (stop_r < entry_r < target_r if direction == "long"
                        else stop_r > entry_r > target_r)
        if not valid_prices:
            return None

        snap = self.bar_snapshot(data, index)
        self.add_snapshot(snap, "h1_current", self.h1["snapshot"])
        self.add_snapshot(snap, "m15_current", self.m15["snapshot"])
        self.add_snapshot(snap, "h1_ob", self.zone_snapshot(big))
        self.add_snapshot(snap, "m15_ob", self.zone_snapshot(small))
        self.add_snapshot(snap, "touch", flow["touch_snapshot"])
        snap.update({"entry": entry, "entry_r": entry_r, "stop": stop, "stop_r": stop_r,
                     "target": target, "target_r": target_r, "buffer_price": buffer_price,
                     "target_time": str(target_swing["bar_time"]),
                     "target_confirmed": str(target_swing["confirmed"])})
        for period, state in (("h1", self.h1), ("m15", self.m15)):
            snap[f"{period}_high_count"] = len(state["highs"])
            snap[f"{period}_low_count"] = len(state["lows"])
        for offset, swing in enumerate(target_comparisons):
            snap[f"target_candidate_{offset}"] = swing["price"]
            snap[f"target_candidate_{offset}_r"] = swing["price_r"]
            snap[f"target_candidate_{offset}_time"] = str(swing["bar_time"])
        self.flow = flow
        flow["phase"] = "pending"
        self.submitted = {"flow": flow, "small": small, "time": ctx.now}
        # [E3] [E4] [E5] [P1] 無期限、不重掛；基礎倉位只乘固定比例。
        return PlaceOrder(kind="limit", direction=direction, price=entry, stop=stop,
                          target=target, size_factor=self.params["entry_fraction"], indicators=snap)

    def on_bar(self, ctx):
        # [D1] 固定品種、固定判定週期；不宣告可調優週期。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M15":
            raise ValueError("本策略固定使用 EURUSD / M15")
        # [E5] 成交、成交後已平倉或拒單，均結束已提交流程，不重試。
        if self.submitted is not None and ctx.order is None:
            self.submitted["small"]["consumed"] = True              # [E5] [F3]
            if self.flow is self.submitted["flow"]:
                self.flow = None
            self.submitted = None

        # [D1] 時間升序，同刻 H1 在 M15 之前；不使用未來柱。
        events = self.collect_events(ctx, "H1", self.h1, 0)
        events.extend(self.collect_events(ctx, "M15", self.m15, 1))
        events.sort(key=lambda event: (event[0], event[1]))
        instruction = None
        cancel_reason = None
        for close_time, priority, state, data, index in events:
            created = self.update_period(state, data, index)
            if priority == 0:
                if created:
                    # [D6] 僅新建立 OB 才替換；同刻依來源時間取最後者。
                    self.selected_zone = max(created, key=lambda zone: (zone["created"], zone["source_time"]))
                    self.flow = None
                    instruction = None
                continue

            self.update_opportunity(ctx, data, index)                # [D6] [E1]
            if ctx.order is not None:
                reason = self.pending_reason(data, index)           # [E5]
                if reason is not None:
                    cancel_reason = reason
                continue
            # [E5] [S3] [X2] 持倉只由原始止損止盈管理，繼續更新形態但不下單。
            if ctx.position is not None or instruction is not None:
                continue
            flow = self.flow
            if flow is None or flow["phase"] != "confirm":
                continue
            big = flow["zone"]
            for small in created:
                # [D7] [E1] [E2] 新小 OB 來源位於本次回踩，方向相同且區間重疊。
                if (small["direction"] == big["direction"]
                        and small["source_time"] >= flow["touch_open"]
                        and small["upper_r"] >= big["lower_r"]
                        and small["lower_r"] <= big["upper_r"]
                        and small["shift"]["time"] > flow["touch_close"]):
                    instruction = self.evaluate_entry(ctx, small, data, index, flow)
                    break
        if ctx.order is not None:
            # [E5] 即使本次無新 M15，已被 H1 取代的流程也只能撤舊掛單。
            if self.submitted is not None and self.flow is not self.submitted["flow"]:
                cancel_reason = cancel_reason or "大 OB 失效或被取代"
            if cancel_reason is not None:
                self.submitted = None
                return CancelOrder(reason=cancel_reason)
            return None
        # [D6] [E5] 同次可見的新柱若已取消流程，不送出過時的入場指令。
        if self.submitted is not None and self.flow is not self.submitted["flow"]:
            self.submitted = None
            instruction = None
        return instruction
