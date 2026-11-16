"""日線與 H4 流動性簇清掃後反轉回撤掛單；僅按同目錄規則單實現。"""

import math

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "fractal_span": 2,
    "cluster_count": 2,
    "h4_lookback": 60,
    "daily_lookback": 60,
    "reversal_bars": 5,
    "stop_buffer": 1,
    "reward_ratio": 1.5,
    "risk_percent": 2,
    "size_factor": 1,
}

# [D1] 固定的 H4/H1 根數關係；[S2] 基本信息指定的每點價格，非可調參數。
H1_PER_H4 = 2 + 2
POINT_PRICE = float("0.0001")


class Strategy:
    title = "日線與 H4 流動性簇清掃後反轉回撤掛單"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 固定為 {default}")
            values[name] = int(value) if isinstance(default, int) else float(value)

        self.params = values
        # [D2] [D3] [D6] 視窗及未清掃分型逐根更新；不保存未來資料。
        self.h1_need = H1_PER_H4 * (values["reversal_bars"] + 1) + values["fractal_span"]
        self.h4_need = values["h4_lookback"] + 1
        self.daily_need = values["daily_lookback"] + 1
        self.h1_state = {"rows": [], "highs": [], "lows": [], "count": 0,
                         "limit": self.h1_need, "last_close": None}
        self.h4_state = {"rows": [], "highs": [], "lows": [], "count": 0,
                         "limit": values["h4_lookback"], "last_close": None}
        self.daily_state = {"rows": [], "highs": [], "lows": [], "count": 0,
                            "limit": values["daily_lookback"], "last_close": None}
        # [D4] [D5] [E5] [F1] 所有跨判定狀態在此初始化。
        self.candidates = []
        self.ready = False
        self.last_h1_close = None
        self.pending_daily_target = None

    def arrays(self, frame):
        # [D1] 一次轉成數組；後續只在數組和已看到的增量狀態上運算。
        data = {"open_time": frame["open_time"].to_numpy(),
                "close_time": frame["close_time"].to_numpy()}
        for field in ("high", "low", "close"):
            bid = frame[f"bid_{field}"].to_numpy()
            ask = frame[f"ask_{field}"].to_numpy()
            data[field] = (bid + ask) / 2
            if field == "close":
                data["bid_close"] = bid
                data["ask_close"] = ask
        return data

    def bar_row(self, ctx, data, index):
        # [D1] 價格同時保存原值和平台取整值；比較只用後者。
        row = {"open_time": data["open_time"][index],
               "close_time": data["close_time"][index]}
        for field in ("high", "low", "close", "bid_close", "ask_close"):
            value = float(data[field][index])
            row[field] = value
            row[f"{field}_r"] = ctx.round_price(value)
        return row

    def sweep_points(self, state, row):
        # [D3] [D6] 未清掃高點依時間價格不升、低點不降；尾端依次失效。
        # 相等保留。每個點只登記、移除一次，毋須重掃中心之後的歷史。
        while state["highs"] and row["high_r"] > state["highs"][-1]["price_r"]:
            state["highs"].pop()
        while state["lows"] and row["low_r"] < state["lows"][-1]["price_r"]:
            state["lows"].pop()

    def append_bar(self, state, row):
        # [D2] [D3] 每根新收盤只檢查剛取得完整右側的唯一分型中心。
        span = self.params["fractal_span"]
        width = span * 2 + 1
        row["index"] = state["count"]
        state["count"] += 1
        state["last_close"] = row["close_time"]
        state["rows"].append(row)
        if len(state["rows"]) > state["limit"]:
            state["rows"].pop(0)
        first_index = state["rows"][0]["index"]
        # [D3] 分型左側也必須完整位於當次的固定長度視窗內。
        for side in ("highs", "lows"):
            while state[side] and state[side][0]["left_index"] < first_index:
                state[side].pop(0)
        self.sweep_points(state, row)
        if len(state["rows"]) < width:
            return
        window = state["rows"][-width:]
        center = window[span]
        for side, field in (("highs", "high"), ("lows", "low")):
            rounded = np.asarray([item[f"{field}_r"] for item in window])
            neighbors = np.concatenate((rounded[:span], rounded[span + 1:]))
            is_fractal = (np.all(rounded[span] > neighbors) if field == "high"
                          else np.all(rounded[span] < neighbors))
            if is_fractal:
                state[side].append({
                    "price": center[field], "price_r": center[f"{field}_r"],
                    "center_time": center["open_time"],
                    "center_close": center["close_time"],
                    "confirm_time": row["close_time"],
                    "index": center["index"], "left_index": window[0]["index"],
                    "field": field, "window": tuple(window),
                })

    def advance(self, ctx, state, data, boundary):
        # [D1] [D2] 僅推進本次 ctx 交出、且未曾處理的已收盤根。
        mask = data["close_time"] <= boundary
        if state["last_close"] is not None:
            mask = mask & (data["close_time"] > state["last_close"])
        for index in np.flatnonzero(mask):
            self.append_bar(state, self.bar_row(ctx, data, index))

    def snapshot_bar(self, snapshot, prefix, row):
        # [D1] 純記錄：不讓快照反過來參與判斷。
        snapshot[f"{prefix}_open_time"] = str(row["open_time"])
        snapshot[f"{prefix}_close_time"] = str(row["close_time"])
        for field in ("high", "low", "close", "bid_close", "ask_close"):
            snapshot[f"{prefix}_{field}"] = row[field]
            snapshot[f"{prefix}_{field}_r"] = row[f"{field}_r"]

    def snapshot_point(self, snapshot, prefix, point):
        # [D2] 保存所用分型及當時實際比較的兩側原值、取整值。
        snapshot[prefix] = point["price"]
        snapshot[f"{prefix}_r"] = point["price_r"]
        snapshot[f"{prefix}_center_time"] = str(point["center_time"])
        snapshot[f"{prefix}_confirm_time"] = str(point["confirm_time"])
        field = point["field"]
        for index, row in enumerate(point["window"]):
            key = f"{prefix}_fractal_{index}"
            snapshot[key] = row[field]
            snapshot[f"{key}_r"] = row[f"{field}_r"]
        previous = point["window"][self.params["fractal_span"] - 1]
        snapshot[f"{prefix}_prev"] = previous[field]
        snapshot[f"{prefix}_prev_r"] = previous[f"{field}_r"]

    def sample_candidates(self, row):
        # [D3] 狀態此刻只含 s 開盤邊界的完整 H4、D1 視窗。
        # [D4] [E1] [E2] 同一 s 的兩個方向獨立取樣，候選參照點固定。
        count = self.params["cluster_count"]
        for direction, cluster_side, base_side in (
                ("short", "highs", "lows"),
                ("long", "lows", "highs")):
            cluster = self.h4_state[cluster_side][-count:]
            daily_points = self.daily_state[cluster_side]
            bases = self.h4_state[base_side]
            if len(cluster) != count or not daily_points or not bases:
                continue
            values = np.asarray([point["price_r"] for point in cluster])
            if direction == "short":
                ordered = np.all(values[1:] < values[:-1])
                swept = (np.all(row["high_r"] > values)
                         and row["high_r"] > daily_points[-1]["price_r"])
            else:
                ordered = np.all(values[1:] > values[:-1])
                swept = (np.all(row["low_r"] < values)
                         and row["low_r"] < daily_points[-1]["price_r"])
            if not ordered or not swept:
                continue
            snapshot = {"direction": direction, "sample_boundary": str(row["open_time"])}
            self.snapshot_bar(snapshot, "sweep", row)
            self.snapshot_bar(snapshot, "sweep_prev", self.h4_state["rows"][-1])
            self.snapshot_bar(snapshot, "daily_sample", self.daily_state["rows"][-1])
            self.snapshot_bar(snapshot, "daily_sample_prev", self.daily_state["rows"][-2])
            snapshot["h4_window_start"] = str(self.h4_state["rows"][0]["open_time"])
            snapshot["daily_window_start"] = str(self.daily_state["rows"][0]["open_time"])
            for index, point in enumerate(cluster):
                self.snapshot_point(snapshot, f"cluster_{index}", point)
            self.snapshot_point(snapshot, "daily_swept", daily_points[-1])
            self.snapshot_point(snapshot, "structure", bases[-1])
            self.candidates.append({
                "direction": direction, "s_open": row["open_time"],
                "s_close": row["close_time"], "age": 0,
                "structure": bases[-1], "cluster": tuple(cluster),
                "daily_swept": daily_points[-1], "snapshot": snapshot,
            })

    def breakout_events(self, row, previous):
        # [D5] s 自身記 age=0；最後一根先判斷突破，再使未突破者失效。
        events = []
        remaining = []
        for candidate in self.candidates:
            base = candidate["structure"]["price_r"]
            broken = (row["close_r"] < base if candidate["direction"] == "short"
                      else row["close_r"] > base)
            if broken:
                event = {**candidate, "b": row, "b_prev": previous}
                events.append(event)
            elif candidate["age"] < self.params["reversal_bars"]:
                candidate["age"] += 1
                remaining.append(candidate)
        # [E5] 首次突破的候選一律移除，不論忙碌、無入場位或指令被拒。
        self.candidates = remaining
        return events

    def entry_order(self, ctx, event):
        # [D6] 只在 b 收盤評估一次固定反轉段，兩側分型由增量狀態提供。
        direction = event["direction"]
        end = event["b"]["close_time"]
        segment = [row for row in self.h1_state["rows"]
                   if row["open_time"] >= event["s_open"] and row["close_time"] <= end]
        field = "high" if direction == "short" else "low"
        side = "highs" if direction == "short" else "lows"
        raw_values = np.asarray([row[field] for row in segment])
        rounded_values = np.asarray([row[f"{field}_r"] for row in segment])
        # [D1] [D6] 先以取整值找極值組，原值最大／最小值仍作止損計算值。
        extreme_r = float(np.max(rounded_values) if direction == "short"
                          else np.min(rounded_values))
        extreme_indices = np.flatnonzero(rounded_values == extreme_r)
        extreme_raw = raw_values[extreme_indices]
        extreme = float(np.max(extreme_raw) if direction == "short" else np.min(extreme_raw))
        extreme_index = int(extreme_indices[-1])
        extreme_time = segment[extreme_index]["open_time"]
        internal = None
        for point in self.h1_state[side]:
            if (point["center_time"] <= extreme_time or point["center_time"] < event["s_open"]
                    or point["center_close"] > end or point["confirm_time"] > end):
                continue
            inside = (point["price_r"] < extreme_r if direction == "short"
                      else point["price_r"] > extreme_r)
            if inside:
                internal = point
                break
        if internal is None:
            return None

        entry = internal["price"]
        entry_r = internal["price_r"]
        # [S1] [S2] 固定採 V 型端點分支，不另選相鄰分型、不改止損。
        distance = self.params["stop_buffer"] * POINT_PRICE
        stop = extreme + distance if direction == "short" else extreme - distance
        # [X1] [X2] 按掛單原價計畫風險及固定止盈，不按成交價重算。
        risk = stop - entry if direction == "short" else entry - stop
        target = (entry - self.params["reward_ratio"] * risk if direction == "short"
                  else entry + self.params["reward_ratio"] * risk)
        stop_r = ctx.round_price(stop)
        target_r = ctx.round_price(target)

        # [D3] [F2] 日線狀態已推進至 b 收盤，包含尚未組成 D1 的 H4 清掃。
        goal_side = "lows" if direction == "short" else "highs"
        goal = None
        for point in reversed(self.daily_state[goal_side]):
            beyond_entry = (point["price_r"] < entry_r if direction == "short"
                            else point["price_r"] > entry_r)
            if not beyond_entry:
                continue
            if goal is None:
                goal = point
            elif ((direction == "short" and point["price_r"] > goal["price_r"])
                  or (direction == "long" and point["price_r"] < goal["price_r"])):
                goal = point
            # 同價時保留倒序走訪首先遇到的、中心時間最新者。
        if goal is None:
            return None
        latest = self.h1_state["rows"][-1]
        if direction == "short":
            valid = (stop_r > entry_r > target_r >= goal["price_r"]
                     and entry_r > latest["bid_close_r"])
        else:
            valid = (stop_r < entry_r < target_r <= goal["price_r"]
                     and entry_r < latest["ask_close_r"])
        if not valid:
            return None

        # [D1] [D2] [D4] [D5] [D6] [F2] 快照不參與上述任何判斷。
        snapshot = dict(event["snapshot"])
        self.snapshot_bar(snapshot, "h1", latest)
        self.snapshot_bar(snapshot, "h1_prev", self.h1_state["rows"][-2])
        self.snapshot_bar(snapshot, "breakout", event["b"])
        self.snapshot_bar(snapshot, "breakout_prev", event["b_prev"])
        self.snapshot_bar(snapshot, "daily", self.daily_state["rows"][-1])
        self.snapshot_bar(snapshot, "daily_prev", self.daily_state["rows"][-2])
        self.snapshot_point(snapshot, "entry", internal)
        self.snapshot_point(snapshot, "daily_target", goal)
        snapshot.update({"extreme": extreme, "extreme_r": extreme_r,
                         "extreme_time": str(extreme_time), "stop": stop, "stop_r": stop_r,
                         "target": target, "target_r": target_r, "planned_risk": risk})
        for index, row in enumerate(segment):
            # [D6] 保留反轉段內用於極值、末次等價頂底時間及未清掃核對的數。
            self.snapshot_bar(snapshot, f"segment_{index}", row)
        for index, point in enumerate(self.daily_state[goal_side]):
            # [F2] 同時保留參與日線目標價格排序及入場價方向檢查的全部點。
            self.snapshot_point(snapshot, f"daily_target_option_{index}", point)
        # [P1] 基礎倉位必須由平台設定為權益風險 risk_percent%，策略不自算手數。
        snapshot["risk_percent"] = self.params["risk_percent"]
        # [P2] [E3] [E4] [E5] 只掛第一個內部價位，無鐘點或根數到期。
        return (PlaceOrder(kind="limit", direction=direction, price=entry, stop=stop,
                           target=target, size_factor=self.params["size_factor"],
                           indicators=snapshot), goal["price"])

    def on_bar(self, ctx):
        # [D1] 本單只允許固定 H1 判定，不宣告可調優週期。
        if ctx.timeframe != "H1":
            raise ValueError("本策略的判定週期固定為 H1")
        h1_frame = ctx.bars("H1", self.h1_need)
        if len(h1_frame) == 0:
            return None
        h1_data = self.arrays(h1_frame)
        current_close = h1_data["close_time"][-1]
        if self.last_h1_close is not None and current_close <= self.last_h1_close:
            return None
        self.last_h1_close = current_close
        current = self.bar_row(ctx, h1_data, -1)

        # [E5] [F1] 先管仍存在的掛單；撤單當次仍推進事件，但不得再掛。
        cancel = None
        if ctx.order is not None and self.pending_daily_target is not None:
            daily_target_r = ctx.round_price(self.pending_daily_target)
            reached = (current["low_r"] <= daily_target_r if ctx.order.direction == "short"
                       else current["high_r"] >= daily_target_r)
            if reached:
                cancel = CancelOrder(reason="固定日線目標已到達")

        h4_frame = ctx.bars("H4", self.h4_need)
        if not self.ready:
            # [F1] 首次備齊只初始化參照點；不補做任何歷史清掃或突破。
            daily_frame = ctx.bars("D1", self.daily_need)
            if (len(h1_frame) < self.h1_need or len(h4_frame) < self.h4_need
                    or len(daily_frame) < self.daily_need):
                return cancel
            h4_data = self.arrays(h4_frame)
            daily_data = self.arrays(daily_frame)
            self.advance(ctx, self.h1_state, h1_data, current_close)
            self.advance(ctx, self.h4_state, h4_data, current_close)
            # [D3] 即使 D1 在尚未收盤的 H4 內換日，也先停在最後 H4 邊界。
            self.advance(ctx, self.daily_state, daily_data, self.h4_state["last_close"])
            # [D3] 初始化時只補查最後已收盤 D1 之後的已收盤 H4。
            for row in self.h4_state["rows"]:
                if row["close_time"] > self.daily_state["last_close"]:
                    self.sweep_points(self.daily_state, row)
            self.ready = True
            return cancel

        self.advance(ctx, self.h1_state, h1_data, current_close)
        events = []
        h4_times = h4_frame["close_time"].to_numpy()
        new_h4 = np.flatnonzero(h4_times > self.h4_state["last_close"])
        if len(new_h4):
            h4_data = self.arrays(h4_frame)
            daily_data = self.arrays(ctx.bars("D1", self.daily_need))
            for index in new_h4:
                row = self.bar_row(ctx, h4_data, index)
                # [D3] [D4] 先停在 s 開盤取樣，不能使用 s 內新確認的 D1 點。
                self.advance(ctx, self.daily_state, daily_data, row["open_time"])
                self.sample_candidates(row)
                # [D3] [F2] b 的日線取樣則要包括 b 收盤時剛完成的 D1。
                self.advance(ctx, self.daily_state, daily_data, row["close_time"])
                previous = self.h4_state["rows"][-1]
                self.append_bar(self.h4_state, row)
                if row["close_time"] > self.daily_state["last_close"]:
                    self.sweep_points(self.daily_state, row)
                events.extend(self.breakout_events(row, previous))

        if cancel is not None:
            return cancel
        # [F1] [E5] [X3] 忙碌期間已照常消耗候選期限及 b 事件；持倉不發管理指令。
        if ctx.position is not None or ctx.order is not None:
            return None
        # [E3] [E4] 僅當次 H1 恰好收到的 b 事件可下單。
        events = [event for event in events if event["b"]["close_time"] == current_close]
        # [E5] 先按最早 s，完全同時則空方優先；失敗者不阻塞合資格者。
        events.sort(key=lambda event: (event["s_close"], event["direction"] != "short"))
        for event in events:
            result = self.entry_order(ctx, event)
            if result is not None:
                instruction, daily_target = result
                self.pending_daily_target = daily_target
                return instruction
        # [S2] [X2] [X3] 止損、止盈及整筆出場交給平台，跨日不重置任何狀態。
        return None
