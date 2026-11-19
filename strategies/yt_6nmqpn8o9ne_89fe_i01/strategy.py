"""H4／H1／M15 三步價格行為；唯一交易依據為同目錄規則單。"""

import numpy as np

from fx.backtest.strategy import Open


# [D2] [D3] [D6] [S2] [X1] [P1] 參數表全部為固定值。
DEFAULTS = {
    "swing_span": 2,
    "equilibrium_ratio": 0.5,
    "pin_wick_ratio": 0.6,
    "stop_buffer": 0.1,
    "reward_r": 3,
    "size_factor": 1,
}

# [D1] 基本信息指定的價格單位，不是額外策略參數。
POINT_PRICE = float("0.0001")
FIELDS = ("open", "high", "low", "close")
TIMEFRAMES = ("H4", "H1", "M15")


def structure_state(timeframe):
    # [D2] [D8] 每個週期獨立初始化；窗口外不重掃歷史。
    return {
        "timeframe": timeframe,
        "ready": False,
        "last_close_time": None,
        "window": [],
        "high": None,
        "low": None,
        "direction": 0,
        "latest_event": None,
    }


class Strategy:
    title = "H4／H1／M15 三步價格行為策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        settings = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = settings[name]
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 為固定參數，只接受 {default}")
            settings[name] = default

        # [D8] 全部跨 K 線狀態在構造時顯式建立。
        self.params = settings
        self.window_size = 2 * settings["swing_span"] + 1
        self.m15_window_size = max(self.window_size, 2 + 2)
        self.structures = {
            "H4": structure_state("H4"),
            "H1": structure_state("H1"),
            "M15": structure_state("M15"),
        }
        self.h4_range = None
        self.demand = None
        self.supply = None
        self.candidate = None

    def collect_updates(self, ctx, timeframe, priority):
        # [D1] [D8] 僅取所需的已收盤窗口；先轉數組，再處理新增行。
        state = self.structures[timeframe]
        need = self.m15_window_size if timeframe == "M15" else self.window_size
        frame = ctx.bars(timeframe, need)
        if len(frame) < need:
            return []
        close_times = frame["close_time"].dt.tz_convert("UTC").to_numpy()
        if state["ready"] and close_times[-1] <= state["last_close_time"]:
            return []
        initializing = not state["ready"]
        indices = (range(len(frame)) if initializing else
                   np.flatnonzero(close_times > state["last_close_time"]))
        open_times = frame["open_time"].dt.tz_convert("UTC").to_numpy()
        quotes = {
            side: frame[[f"{side}_{field}" for field in FIELDS]].to_numpy()
            for side in ("bid", "ask")
        }
        bars = []
        for index in indices:
            bid = {field: float(quotes["bid"][index, column])
                   for column, field in enumerate(FIELDS)}
            ask = {field: float(quotes["ask"][index, column])
                   for column, field in enumerate(FIELDS)}
            mid = {field: (bid[field] + ask[field]) / 2 for field in FIELDS}
            bars.append({
                "open_time": open_times[index],
                "close_time": close_times[index],
                "bid": bid,
                "ask": ask,
                "mid": mid,
                "rounded": {field: ctx.round_price(mid[field]) for field in FIELDS},
            })
        if initializing:
            # [D8] 初始化是窗口末根的狀態，不重播窗口內的歷史信號。
            return [(bars[-1]["close_time"], priority, timeframe, True, bars)]
        return [(bar["close_time"], priority, timeframe, False, [bar]) for bar in bars]

    def confirm_swings(self, state):
        # [D2] 固定最小窗口只確認本根剛取得完整右側資料的一個中心。
        window = state["window"]
        span = self.params["swing_span"]
        center = window[span]
        highs = np.asarray([bar["rounded"]["high"] for bar in window])
        lows = np.asarray([bar["rounded"]["low"] for bar in window])
        others = np.arange(len(window)) != span
        if np.all(highs[span] > highs[others]):
            # [D3] 極值是原值公式；僅在新擺點確認時以最小窗口初始化。
            extreme = (float(np.min([bar["mid"]["low"] for bar in window[span:]]))
                       if state["timeframe"] == "H4" else None)
            state["high"] = {
                "bar": center, "witness": tuple(window), "used": False,
                "extreme": extreme,
            }
        if np.all(lows[span] < lows[others]):
            # [D3] 保存低點中心以來的原始最高價，後續逐根更新。
            extreme = (float(np.max([bar["mid"]["high"] for bar in window[span:]]))
                       if state["timeframe"] == "H4" else None)
            state["low"] = {
                "bar": center, "witness": tuple(window), "used": False,
                "extreme": extreme,
            }

    def initialize_structure(self, state, bars):
        # [D8] 不追認突破、區域或候選，只初始化擺點和最近收盤。
        state["window"] = bars[-self.window_size:]
        state["last_close_time"] = bars[-1]["close_time"]
        self.confirm_swings(state)
        state["ready"] = True

    def advance_structure(self, state, bar):
        # [D2] 用前根收盤時的擺點檢查本根突破，之後才確認新擺點。
        previous = state["window"][-1]
        high = state["high"]
        low = state["low"]
        if state["timeframe"] == "H4":
            # [D3] 原始區間極值的增量計算，無須保存或重掃整段歷史。
            if high is not None:
                high["extreme"] = min(high["extreme"], bar["mid"]["low"])
            if low is not None:
                low["extreme"] = max(low["extreme"], bar["mid"]["high"])

        direction = 0
        boundary = None
        opposite = None
        if (high is not None and not high["used"]
                and previous["rounded"]["close"] <= high["bar"]["rounded"]["high"]
                and bar["rounded"]["close"] > high["bar"]["rounded"]["high"]):
            direction, boundary, opposite = 1, high, low
        elif (low is not None and not low["used"]
              and previous["rounded"]["close"] >= low["bar"]["rounded"]["low"]
              and bar["rounded"]["close"] < low["bar"]["rounded"]["low"]):
            direction, boundary, opposite = -1, low, high

        event = None
        if direction:
            boundary["used"] = True
            state["direction"] = direction
            event = {
                "id": bar["close_time"], "direction": direction,
                "bar": bar, "previous": previous,
                "boundary": boundary["bar"],
                "boundary_window": boundary["witness"],
                "opposite": None if opposite is None else opposite["bar"],
                "opposite_window": () if opposite is None else opposite["witness"],
                "extreme": None if opposite is None else opposite["extreme"],
            }
            state["latest_event"] = event

        state["window"].append(bar)
        state["window"].pop(0)
        self.confirm_swings(state)
        state["last_close_time"] = bar["close_time"]
        return event

    def update_h4(self, ctx, event):
        # [D3] 每個事件（包括同向）替換區間；無法建立時清空舊區間。
        if event is None:
            return
        self.h4_range = None
        opposite = event["opposite"]
        if opposite is None:
            return
        direction = event["direction"]
        lower = opposite["mid"]["low"] if direction == 1 else event["extreme"]
        upper = event["extreme"] if direction == 1 else opposite["mid"]["high"]
        lower_r, upper_r = ctx.round_price(lower), ctx.round_price(upper)
        if upper_r <= lower_r:
            return
        midline = lower + self.params["equilibrium_ratio"] * (upper - lower)
        self.h4_range = {
            "id": event["id"], "direction": direction,
            "lower": lower, "upper": upper, "midline": midline,
            "lower_r": lower_r, "upper_r": upper_r,
            "midline_r": ctx.round_price(midline),
            "event": event,
        }

    def update_h1(self, event, bar):
        # [D4] 同向事件替換單一區域；反向區域獨立保留。
        if event is not None:
            opposite = event["opposite"]
            zone = None
            if (opposite is not None
                    and opposite["rounded"]["high"] > opposite["rounded"]["low"]):
                zone = {
                    "id": (event["direction"], event["id"]),
                    "direction": event["direction"], "bar": opposite,
                    "low": opposite["mid"]["low"], "high": opposite["mid"]["high"],
                    "low_r": opposite["rounded"]["low"],
                    "high_r": opposite["rounded"]["high"], "event": event,
                }
            if event["direction"] == 1:
                self.demand = zone
            else:
                self.supply = zone
        # [D4] 建立當根也檢查收盤失效，等於邊界及影線越界均保留。
        close_r = bar["rounded"]["close"]
        if self.demand is not None and close_r < self.demand["low_r"]:
            self.demand = None
        if self.supply is not None and close_r > self.supply["high_r"]:
            self.supply = None

    def active_zone(self):
        # [D4] [F1] [F2] 活動區由當前有效 H4 方向選定。
        if self.h4_range is None:
            return None
        return self.demand if self.h4_range["direction"] == 1 else self.supply

    def invalidate_candidate(self):
        # [D5] [D8] 區間或活動區識別一變便永久放棄舊 r。
        if self.candidate is None:
            return
        zone = self.active_zone()
        if (self.h4_range is None or zone is None
                or self.h4_range["id"] != self.candidate["range_id"]
                or zone["id"] != self.candidate["zone_id"]):
            self.candidate = None

    def rejection(self, ctx, previous, bar):
        # [D6] [D1] 原值計算影線及門檻，再將價差兩側各自取整。
        raw, rounded = bar["mid"], bar["rounded"]
        prior = previous["rounded"]
        full_range = raw["high"] - raw["low"]
        lower_wick = min(raw["open"], raw["close"]) - raw["low"]
        upper_wick = raw["high"] - max(raw["open"], raw["close"])
        threshold = self.params["pin_wick_ratio"] * full_range
        lower_wick_r = ctx.round_price(lower_wick)
        upper_wick_r = ctx.round_price(upper_wick)
        threshold_r = ctx.round_price(threshold)
        bullish = rounded["close"] > rounded["open"]
        bearish = rounded["close"] < rounded["open"]
        long_engulf = (
            prior["close"] < prior["open"] and bullish
            and rounded["open"] <= prior["close"]
            and rounded["close"] >= prior["open"]
            and (rounded["open"] < prior["close"] or rounded["close"] > prior["open"])
        )
        short_engulf = (
            prior["close"] > prior["open"] and bearish
            and rounded["open"] >= prior["close"]
            and rounded["close"] <= prior["open"]
            and (rounded["open"] > prior["close"] or rounded["close"] < prior["open"])
        )
        long_pin = bullish and lower_wick_r > threshold_r
        short_pin = bearish and upper_wick_r > threshold_r
        nonflat = rounded["high"] > rounded["low"]
        return {
            "long": nonflat and (long_engulf or long_pin),
            "short": nonflat and (short_engulf or short_pin),
            "long_engulf": long_engulf, "short_engulf": short_engulf,
            "long_pin": long_pin, "short_pin": short_pin,
            "full_range": full_range, "lower_wick": lower_wick,
            "upper_wick": upper_wick, "wick_threshold": threshold,
            "lower_wick_r": lower_wick_r, "upper_wick_r": upper_wick_r,
            "wick_threshold_r": threshold_r,
        }

    def make_candidate(self, ctx, previous, bar):
        # [D5] [F1] [F2] 只在本根 r 收盤，以當時區間、區域建立觸區記錄。
        zone = self.active_zone()
        if self.h4_range is None or zone is None:
            return None
        direction = self.h4_range["direction"]
        shape = self.rejection(ctx, previous, bar)
        if not shape["long" if direction == 1 else "short"]:
            return None
        lower = max(bar["mid"]["low"], zone["low"])
        upper = min(bar["mid"]["high"], zone["high"])
        lower_r, upper_r = ctx.round_price(lower), ctx.round_price(upper)
        if lower_r > upper_r:
            return None
        midline_r = self.h4_range["midline_r"]
        if ((direction == 1 and lower_r >= midline_r)
                or (direction == -1 and upper_r <= midline_r)):
            return None

        # [D5] 快照僅記錄，候選判斷使用上述獨立的原值與取整值。
        snapshot = {}
        self.capture_bar(snapshot, "r", bar)
        self.capture_bar(snapshot, "r", previous, previous=True)
        for name in ("full_range", "lower_wick", "upper_wick", "wick_threshold"):
            self.capture_price(ctx, snapshot, name, shape[name])
        for name in ("long_engulf", "short_engulf", "long_pin", "short_pin"):
            snapshot[name] = shape[name]
        self.capture_price(ctx, snapshot, "touch_lower", lower)
        self.capture_price(ctx, snapshot, "touch_upper", upper)
        for name in ("lower", "upper", "midline"):
            self.capture_price(ctx, snapshot, f"h4_{name}", self.h4_range[name])
        for name in ("low", "high"):
            self.capture_price(ctx, snapshot, f"h1_zone_{name}", zone[name])
        snapshot["r_time"] = str(bar["close_time"])
        snapshot["h4_range_id"] = str(self.h4_range["id"])
        snapshot["h1_zone_id"] = str(zone["id"])
        snapshot["h4_range_start"] = str(self.h4_range["event"]["opposite"]["open_time"])
        snapshot["h1_zone_start"] = str(zone["bar"]["open_time"])
        return {
            "r": bar, "previous": previous, "f": None, "direction": direction,
            "range_id": self.h4_range["id"], "zone_id": zone["id"],
            "snapshot": snapshot,
        }

    def attempt_valid(self, candidate, bar):
        # [D7] f 必須是 r 緊後一根、反向實體，且不越過 r 反向極值。
        values = bar["rounded"]
        rejection = candidate["r"]["rounded"]
        if candidate["direction"] == 1:
            return values["close"] < values["open"] and values["low"] >= rejection["low"]
        return values["close"] > values["open"] and values["high"] <= rejection["high"]

    def confirmation_valid(self, candidate, bar):
        # [D7] [E1] c 嚴格收盤突破 f，並守住 r 的極值；不延後等待。
        values = bar["rounded"]
        attempt = candidate["f"]["rounded"]
        rejection = candidate["r"]["rounded"]
        if candidate["direction"] == 1:
            return (values["close"] > values["open"]
                    and values["close"] > attempt["high"]
                    and values["low"] >= rejection["low"])
        return (values["close"] < values["open"]
                and values["close"] < attempt["low"]
                and values["high"] <= rejection["high"])

    def make_entry(self, ctx, candidate, bar):
        # [F5] 完整初始化與 r、f、c；候選有效性已先經 D5 檢查。
        if not all(state["ready"] for state in self.structures.values()):
            return None
        zone = self.active_zone()
        if self.h4_range is None or zone is None or candidate["f"] is None:
            return None
        direction = candidate["direction"]
        # [F1] [F2] [F3] 原觸區記錄必須仍對應當前的區間和活動區。
        if (self.h4_range["direction"] != direction
                or self.structures["H4"]["direction"] != direction
                or candidate["range_id"] != self.h4_range["id"]
                or candidate["zone_id"] != zone["id"]):
            return None
        close_r = bar["rounded"]["close"]
        midline_r = self.h4_range["midline_r"]
        if ((direction == 1 and close_r >= midline_r)
                or (direction == -1 and close_r <= midline_r)):
            return None
        # [F4] [F5] 方向未定（0）可通過，只有反向突破禁止入場。
        if self.structures["M15"]["direction"] == -direction:
            return None

        rejection = candidate["r"]
        buffer_price = self.params["stop_buffer"] * POINT_PRICE
        # [S1] [S2] 原始報價止損，整筆持倉不修改。
        if direction == 1:
            stop = rejection["bid"]["low"] - buffer_price
            reference = bar["ask"]["close"]
        else:
            stop = rejection["ask"]["high"] + buffer_price
            reference = bar["bid"]["close"]
        reference_r, stop_r = ctx.round_price(reference), ctx.round_price(stop)
        # [F5] 信號參考報價與止損的嚴格比較也先取整。
        if ((direction == 1 and reference_r <= stop_r)
                or (direction == -1 and reference_r >= stop_r)):
            return None
        # [X1] [X2] 原值計算信號報價風險倍數，不按後續成交價改寫。
        risk = direction * (reference - stop)
        target = reference + direction * self.params["reward_r"] * risk

        snapshot = dict(candidate["snapshot"])
        self.capture_bar(snapshot, "c", bar)
        self.capture_bar(snapshot, "c", candidate["f"], previous=True)
        snapshot["f_time"] = str(candidate["f"]["close_time"])
        snapshot["c_time"] = str(bar["close_time"])
        snapshot["direction"] = direction
        for timeframe in TIMEFRAMES:
            state = self.structures[timeframe]
            prefix = timeframe.lower()
            snapshot[f"{prefix}_direction"] = state["direction"]
            self.capture_bar(snapshot, prefix, state["window"][-1])
            self.capture_bar(snapshot, prefix, state["window"][-2], previous=True)
            self.capture_event(ctx, snapshot, f"{prefix}_break", state["latest_event"])
        self.capture_event(ctx, snapshot, "zone_break", zone["event"])
        side, extreme = ("bid", "low") if direction == 1 else ("ask", "high")
        self.capture_price(ctx, snapshot, f"r_{side}_{extreme}", rejection[side][extreme])
        self.capture_price(ctx, snapshot, "reference", reference)
        self.capture_price(ctx, snapshot, "stop", stop)
        self.capture_price(ctx, snapshot, "target", target)
        self.capture_price(ctx, snapshot, "risk", risk)
        # [E2] [E3] [P1] 只發市價開倉；基礎倉位由平台決定。
        return Open("long" if direction == 1 else "short", stop=stop, target=target,
                    size_factor=self.params["size_factor"], indicators=snapshot)

    def process_signal(self, ctx, bar):
        # [D8] 已有 r 先處理 f/c，然後本根才有機會成為新的 r。
        self.invalidate_candidate()
        candidate = self.candidate
        if candidate is not None:
            if candidate["f"] is None:
                if self.attempt_valid(candidate, bar):
                    candidate["f"] = bar
                else:
                    self.candidate = None
            else:
                # [D7] 無論確認、過濾或引擎接受與否，c 判定即消耗舊 r。
                self.candidate = None
                if self.confirmation_valid(candidate, bar):
                    instruction = self.make_entry(ctx, candidate, bar)
                    if instruction is not None:
                        return instruction
        previous = self.structures["M15"]["window"][-2]
        fresh = self.make_candidate(ctx, previous, bar)
        if fresh is not None:
            self.candidate = fresh
        return None

    def capture_price(self, ctx, snapshot, name, value):
        # [D1] 核對快照：記錄原值與既有取整算法結果，從不反向參與判斷。
        snapshot[name] = float(value)
        snapshot[f"{name}_r"] = ctx.round_price(value)

    def capture_bar(self, snapshot, prefix, bar, previous=False):
        # [D1] 當前根及前根的中間價 OHLC 原值／取整值成對保存。
        for field in FIELDS:
            name = f"{prefix}_{field}" + ("_prev" if previous else "")
            snapshot[name] = bar["mid"][field]
            snapshot[f"{name}_r"] = bar["rounded"][field]

    def capture_event(self, ctx, snapshot, prefix, event):
        # [D2] [D3] [D4] 保存方向及區域來源事件的實際突破比較和擺點證據。
        if event is None:
            return
        direction = event["direction"]
        snapshot[f"{prefix}_time"] = str(event["id"])
        snapshot[f"{prefix}_direction"] = direction
        self.capture_price(ctx, snapshot, f"{prefix}_close", event["bar"]["mid"]["close"])
        self.capture_price(ctx, snapshot, f"{prefix}_close_prev", event["previous"]["mid"]["close"])
        boundary_field = "high" if direction == 1 else "low"
        self.capture_price(ctx, snapshot, f"{prefix}_boundary", event["boundary"]["mid"][boundary_field])
        for index, witness in enumerate(event["boundary_window"]):
            self.capture_price(ctx, snapshot, f"{prefix}_boundary_witness_{index}",
                               witness["mid"][boundary_field])
        if event["opposite"] is not None:
            opposite_field = "low" if direction == 1 else "high"
            for field in ("low", "high"):
                self.capture_price(ctx, snapshot, f"{prefix}_origin_{field}",
                                   event["opposite"]["mid"][field])
            for index, witness in enumerate(event["opposite_window"]):
                self.capture_price(ctx, snapshot, f"{prefix}_origin_witness_{index}",
                                   witness["mid"][opposite_field])
        if event["extreme"] is not None:
            self.capture_price(ctx, snapshot, f"{prefix}_extreme", event["extreme"])

    def on_bar(self, ctx):
        # [D1] 固定 M15 判定，不宣告可切換的調優週期。
        if ctx.timeframe != "M15":
            raise ValueError("本策略只在 M15 收盤判定")
        # [D8] [S2] [X2] 觀察到持倉便清候選；固定止損止盈由引擎執行。
        if ctx.position is not None:
            self.candidate = None

        updates = []
        for priority, timeframe in enumerate(TIMEFRAMES):
            updates.extend(self.collect_updates(ctx, timeframe, priority))
        instruction = None
        # [D1] [D8] UTC 時序，同時收盤依 H4、H1、M15 更新。
        for stamp, priority, timeframe, initializing, bars in sorted(
                updates, key=lambda item: (item[0], item[1])):
            state = self.structures[timeframe]
            if initializing:
                self.initialize_structure(state, bars)
                continue
            bar = bars[0]
            event = self.advance_structure(state, bar)
            if timeframe == "H4":
                self.update_h4(ctx, event)
                self.invalidate_candidate()
            elif timeframe == "H1":
                self.update_h1(event, bar)
                self.invalidate_candidate()
            elif ctx.position is None:
                # [D5] [D7] 只在本次剛收盤的 M15 建立候選／發單，不回填舊 r。
                if stamp == ctx.now:
                    instruction = self.process_signal(ctx, bar)
        # [D8] 發單後不再建立新 r；不發 Modify 或市價平倉指令。
        return instruction
