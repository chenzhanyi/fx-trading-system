"""依規則單實現；結構、時段與缺口只由已交付的收盤資料增量更新。"""

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_span": 2,
    "structure_lookback": 120,
    "session_lookback": 600,
    "asia_start_hour": 0,
    "asia_end_hour": 8,
    "london_start_hour": 8,
    "london_end_hour": 17,
    "trade_cutoff_hour": 17,
    "entry_fraction": 0.5,
    "stop_buffer": 0.1,
    "reward_ratio": 3,
    "size_factor": 1.0,
}
RANGES = {'swing_span': (1, 4), 'structure_lookback': (80, 180), 'session_lookback': (540, 864), 'entry_fraction': (0.25, 0.75), 'stop_buffer': (0.1, 1.0), 'reward_ratio': (2, 4), 'size_factor': (0.5, 1.0)}

# [S2] 基本信息明定的點與價格換算；不是額外的可調參數。
POINT_SIZE = float("0.01")


class Strategy:
    title = "XAUUSD 高週期位置與 M5 結構轉向固定風報比策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")
            if name in RANGES:
                low, high = RANGES[name]
                if isinstance(low, int) and isinstance(high, int) and not isinstance(value, int):
                    raise ValueError(f"{name} 必須是整數")
                if not low <= value <= high:
                    raise ValueError(f"{name} 必須介於 {low} 和 {high} 之間")
            else:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                p[name] = default
        self.params = p
        # [D2] 三個週期分別保存已確認極值、有效區域及確認所需的短尾。
        self.structures = {
            "H4": self.new_structure(),
            "M15": self.new_structure(),
            "M5": self.new_structure(),
        }
        self.structure_rows = p["structure_lookback"] + 1
        self.m5_rows = max(p["session_lookback"] + 1, self.structure_rows)
        # [D5] 每類只需保存當前及上一個含行情的分段。
        self.sessions = self.new_sessions()
        self.session_calendar = None
        self.trade_calendar = None
        # [D6] 事件與掛單分開保存，發出指令後事件立即消耗。
        self.pending = None
        self.order_state = None

    def new_structure(self):
        # [D2] 索引是本策略已看過的該週期 K 線序號。
        return {"count": 0, "last_close": None, "recent": [],
                "highs": [], "lows": [], "demand": [], "supply": []}

    def new_sessions(self):
        return {"day": [], "asia": [], "london": []}

    def time_values(self, frame, field):
        # 以 UTC 奈秒搜尋窗口，避免把整欄轉成一個個有時區的 Timestamp。
        return frame[field].to_numpy(dtype="datetime64[ns]").view("int64")

    def unseen_start(self, state, times):
        last_close = state["last_close"]
        if last_close is None:
            return 0
        return int(np.searchsorted(times, last_close, side="right"))

    def collect_prices(self, frame, opens, closes, start, end):
        # [D1] 只計算新收盤；時間及價格欄均以 NumPy 存取。
        values = {"open_time": opens[start:end], "close_time": closes[start:end]}
        for field in ("open", "high", "low", "close"):
            bid = frame[f"bid_{field}"].to_numpy()[start:end]
            ask = frame[f"ask_{field}"].to_numpy()[start:end]
            values["open_px" if field == "open" else field] = (bid + ask) / 2
            if field == "close":
                values["bid_close"] = bid
                values["ask_close"] = ask
        return values

    def make_bar(self, ctx, values, index):
        # [D1] 結構、區域與時段共用同一組取整價格。
        bar = {"open_time": int(values["open_time"][index]),
               "close_time": int(values["close_time"][index])}
        for field in ("open_px", "high", "low", "close", "bid_close", "ask_close"):
            bar[field] = float(values[field][index])
        for field in ("high", "low", "close"):
            bar[f"{field}_r"] = ctx.round_price(bar[field])
        return bar

    def price_snapshot(self, ctx, bar, prefix="", suffix=""):
        # [D1] 只在產生快照時補記未參與結構比較的報價。
        snap = {}
        for field in ("open_px", "high", "low", "close", "bid_close", "ask_close"):
            key = f"{prefix}{field}{suffix}"
            value = bar[field]
            rounded = bar.get(f"{field}_r")
            snap[key] = value
            snap[f"{key}_r"] = ctx.round_price(value) if rounded is None else rounded
        return snap

    def swing_snapshot(self, ctx, swing, prefix, suffix=""):
        snap = self.price_snapshot(ctx, swing, f"{prefix}center_", suffix)
        for index, neighbor in enumerate(swing["neighbors"]):
            for field in ("high", "low"):
                key = f"{prefix}neighbor_{index}_{field}{suffix}"
                snap[key] = neighbor[field]
                snap[f"{key}_r"] = neighbor[f"{field}_r"]
        return snap

    def advance_structure(self, ctx, state, bar, with_zones):
        # [D2] 每個新收盤只確認一個中心，左右各 swing_span 根。
        p = self.params
        span = p["swing_span"]
        bar["index"] = state["count"]
        state["count"] += 1
        state["last_close"] = bar["close_time"]
        recent = state["recent"]
        recent.append(bar)
        if len(recent) > 2 * span + 1:
            recent.pop(0)
        first_index = max(0, state["count"] - p["structure_lookback"])
        for kind in ("highs", "lows", "demand", "supply"):
            queue = state[kind]
            while queue and queue[0]["index"] - span < first_index:
                queue.pop(0)

        # [D4] 邊界單調棧：只移除本根失效的尾端，不重掃歷史區域。
        if with_zones:
            while state["demand"] and bar["close_r"] < state["demand"][-1]["lower_r"]:
                state["demand"].pop()
            while state["supply"] and bar["close_r"] > state["supply"][-1]["upper_r"]:
                state["supply"].pop()
        if len(recent) < 2 * span + 1:
            return
        center = recent[span]
        neighbors = [item for index, item in enumerate(recent) if index != span]
        is_high = all(center["high_r"] > item["high_r"] for item in neighbors)
        is_low = all(center["low_r"] < item["low_r"] for item in neighbors)
        if not (is_high or is_low):
            return
        swing = dict(center)
        swing["neighbors"] = neighbors
        if is_high:
            state["highs"].append(swing)
        if is_low:
            state["lows"].append(swing)
        if not with_zones:
            return

        # [D4] 新區域若使舊區域永遠不可能再次被選中，即移除舊區域。
        # 需求區舊下界不低於新下界時，舊區域必定先失效、先到窗口外。
        if is_low:
            zone = dict(swing)
            zone["lower"] = center["low"]
            zone["upper"] = max(center["open_px"], center["close"])
            zone["lower_r"] = center["low_r"]
            zone["upper_r"] = ctx.round_price(zone["upper"])
            while state["demand"] and state["demand"][-1]["lower_r"] >= zone["lower_r"]:
                state["demand"].pop()
            state["demand"].append(zone)
        if is_high:
            zone = dict(swing)
            zone["lower"] = min(center["open_px"], center["close"])
            zone["upper"] = center["high"]
            zone["lower_r"] = ctx.round_price(zone["lower"])
            zone["upper_r"] = center["high_r"]
            while state["supply"] and state["supply"][-1]["upper_r"] <= zone["upper_r"]:
                state["supply"].pop()
            state["supply"].append(zone)

    def direction_view(self, state):
        # [D3] 最近兩個同類極值可以連續出現；不足或方向衝突均為中性。
        if len(state["highs"]) < 2 or len(state["lows"]) < 2:
            return 0, ()
        new_high, old_high = state["highs"][-1], state["highs"][-2]
        new_low, old_low = state["lows"][-1], state["lows"][-2]
        direction = 0
        if new_high["high_r"] > old_high["high_r"] and new_low["low_r"] > old_low["low_r"]:
            direction = 1
        elif new_high["high_r"] < old_high["high_r"] and new_low["low_r"] < old_low["low_r"]:
            direction = -1
        return direction, (new_high, old_high, new_low, old_low)

    def timestamp_at(self, now, value):
        return now + np.timedelta64(value - now.value, "ns")

    def direction_snapshot(self, ctx, now, swings, suffix=""):
        snap = {}
        for (name, field), item in zip(
            (("high_new", "high"), ("high_old", "high"), ("low_new", "low"), ("low_old", "low")),
            swings,
        ):
            key = f"h4_{name}{suffix}"
            snap[key] = item[field]
            snap[f"{key}_r"] = item[f"{field}_r"]
            snap[f"h4_{name}_time{suffix}"] = str(self.timestamp_at(now, item["open_time"]))
            snap.update(self.swing_snapshot(ctx, item, f"h4_{name}_", suffix))
        return snap

    def higher_view(self, ctx, timeframe, cutoff):
        # [D2] [D4] 同根剛收盤的高週期資料不能倒流進定位事件的資料截止。
        state = self.structures[timeframe]
        frame = ctx.bars(timeframe, self.structure_rows)
        times = self.time_values(frame, "close_time")
        split = len(times)
        if split and times[-1] > cutoff:
            split = int(np.searchsorted(times, cutoff, side="right"))
        need_direction = timeframe == "H4"
        end = len(times) if need_direction else split
        start = self.unseen_start(state, times)
        values = None
        if start < end:
            # 上一次已見根已滑出窗口時，以可見窗口重建結構和區域。
            if start == 0 and state["last_close"] is not None:
                state = self.new_structure()
                self.structures[timeframe] = state
            opens = self.time_values(frame, "open_time")
            values = self.collect_prices(frame, opens, times, start, end)
            for index in range(split - start):
                self.advance_structure(ctx, state, self.make_bar(ctx, values, index), True)
        demand = state["demand"][-1] if state["demand"] else None
        supply = state["supply"][-1] if state["supply"] else None
        view = {"demand": demand, "supply": supply}
        if need_direction:
            previous = self.direction_view(state)
            current = previous
            if values is not None and split < end:
                for index in range(max(0, split - start), end - start):
                    self.advance_structure(ctx, state, self.make_bar(ctx, values, index), True)
                current = self.direction_view(state)
            view["direction"], view["swings"] = current
            view["direction_prev"], view["swings_prev"] = previous
        return view

    def london_calendar(self, timestamp):
        # [D5] 本地自然日的日曆邊界隨 Europe/London 夏令時間變化。
        # [F3] 在本地牆鐘建立截止時刻，保留 UTC 有效期給引擎。
        p = self.params
        zone = "Europe/London"
        day = timestamp.tz_convert(zone).normalize()
        wall_day = day.tz_localize(None)
        next_day = (wall_day + np.timedelta64(1, "D")).tz_localize(zone)
        cutoff = wall_day.replace(hour=p["trade_cutoff_hour"]).tz_localize(zone)
        asia_start = wall_day.replace(hour=p["asia_start_hour"]).tz_localize(zone)
        asia_end = wall_day.replace(hour=p["asia_end_hour"]).tz_localize(zone)
        london_start = wall_day.replace(hour=p["london_start_hour"]).tz_localize(zone)
        london_end = wall_day.replace(hour=p["london_end_hour"]).tz_localize(zone)
        return {"day": day.value, "next_day": next_day.value, "cutoff": cutoff.value,
                "expire_at": cutoff.tz_convert("UTC"),
                "bounds": (("day", day.value, next_day.value),
                           ("asia", asia_start.value, asia_end.value),
                           ("london", london_start.value, london_end.value))}

    def advance_sessions(self, now, bar):
        # [D5] 每根只更新自己所屬的分段。空分段不登記。
        open_time, close_time = bar["open_time"], bar["close_time"]
        calendar = self.session_calendar
        if calendar is None or not calendar["day"] <= open_time < calendar["next_day"]:
            calendar = self.trade_calendar
            if not calendar["day"] <= open_time < calendar["next_day"]:
                calendar = self.london_calendar(self.timestamp_at(now, open_time))
            self.session_calendar = calendar
        for kind, start, end in calendar["bounds"]:
            if not (start <= open_time < end and close_time <= end):
                continue
            segments = self.sessions[kind]
            if not segments or segments[-1]["start"] != start:
                segments.append({"start": start, "end": end, "high": bar["high"], "low": bar["low"],
                                 "high_r": bar["high_r"], "low_r": bar["low_r"]})
                if len(segments) > 2:
                    segments.pop(0)
            else:
                # [D1] 保留原價極值，取整極值沿用每根已取整的價格。
                segment = segments[-1]
                segment["high"] = max(segment["high"], bar["high"])
                segment["high_r"] = max(segment["high_r"], bar["high_r"])
                segment["low"] = min(segment["low"], bar["low"])
                segment["low_r"] = min(segment["low_r"], bar["low_r"])

    def session_levels(self, cutoff, first_open):
        # [D5] 至多末段尚未結束；空段從不登記，故自然跳過休市段。
        result = {}
        for kind in ("day", "asia", "london"):
            segments = self.sessions[kind]
            candidate = None
            if segments:
                if segments[-1]["end"] <= cutoff:
                    candidate = segments[-1]
                elif len(segments) > 1:
                    candidate = segments[-2]
            if candidate is not None and candidate["start"] >= first_open:
                result[kind] = candidate
        return result

    def locate(self, ctx, now, direction, h4, levels, previous, current):
        # [D4] [D5] [D6] [E2] 嚴格按 H4、M15、自然日、亞洲、倫敦選第一個事件。
        snap = {}
        kind = "demand" if direction == 1 else "supply"
        for name in ("h4_zone", "m15_zone"):
            view = h4 if name == "h4_zone" else self.higher_view(ctx, "M15", previous["close_time"])
            zone = view[kind]
            if zone is None:
                continue
            for field in ("lower", "upper"):
                snap[f"{name}_{field}"] = zone[field]
                snap[f"{name}_{field}_r"] = zone[f"{field}_r"]
            if direction == 1:
                matched = (previous["close_r"] > zone["upper_r"]
                           and current["low_r"] <= zone["upper_r"]
                           and current["high_r"] >= zone["lower_r"]
                           and current["close_r"] >= zone["lower_r"])
                field = "lower"
            else:
                matched = (previous["close_r"] < zone["lower_r"]
                           and current["high_r"] >= zone["lower_r"]
                           and current["low_r"] <= zone["upper_r"]
                           and current["close_r"] <= zone["upper_r"])
                field = "upper"
            if matched:
                snap["location"] = name
                snap["location_center_time"] = str(self.timestamp_at(now, zone["open_time"]))
                snap.update(self.swing_snapshot(ctx, zone, f"{name}_"))
                return zone[field], zone[f"{field}_r"], snap
        for name in ("day", "asia", "london"):
            if name not in levels:
                continue
            level = levels[name]
            field = "low" if direction == 1 else "high"
            snap[f"{name}_{field}"] = level[field]
            snap[f"{name}_{field}_r"] = level[f"{field}_r"]
            if direction == 1:
                matched = (previous["close_r"] >= level["low_r"]
                           and current["low_r"] < level["low_r"]
                           and current["close_r"] > level["low_r"])
            else:
                matched = (previous["close_r"] <= level["high_r"]
                           and current["high_r"] > level["high_r"]
                           and current["close_r"] < level["high_r"])
            if matched:
                snap["location"] = name
                snap["location_start"] = str(self.timestamp_at(now, level["start"]).tz_convert("Europe/London"))
                snap["location_end"] = str(self.timestamp_at(now, level["end"]).tz_convert("Europe/London"))
                return level[field], level[f"{field}_r"], snap
        return None

    def advance_gaps(self, event, recent, current):
        # [D8] 缺口亦用單調棧維持最新尚未填滿者；每個缺口只入棧、出棧一次。
        gaps = event["gaps"]
        direction = event["direction"]
        if direction == 1:
            while gaps and current["low_r"] <= gaps[-1]["lower_r"]:
                gaps.pop()
        else:
            while gaps and current["high_r"] >= gaps[-1]["upper_r"]:
                gaps.pop()
        if len(recent) < 2 + 1:
            return
        first, middle, last = recent[-(2 + 1)], recent[-2], recent[-1]
        if direction == 1:
            if last["low_r"] <= first["high_r"]:
                return
            lower, upper = first["high"], last["low"]
            lower_r, upper_r = first["high_r"], last["low_r"]
            while gaps and gaps[-1]["lower_r"] >= lower_r:
                gaps.pop()
        else:
            if last["high_r"] >= first["low_r"]:
                return
            lower, upper = last["high"], first["low"]
            lower_r, upper_r = last["high_r"], first["low_r"]
            while gaps and gaps[-1]["upper_r"] <= upper_r:
                gaps.pop()
        gaps.append({"lower": lower, "upper": upper, "lower_r": lower_r, "upper_r": upper_r,
                     "first": first, "middle": middle, "last": last})

    def entry_snapshot(self, ctx, now, event, gap, h4, previous, current, entry, stop, target):
        # [D1] 原值與 _r 並存；此方法的所有結果只寫入 indicators。
        snap = dict(event["audit"])
        snap.update(self.price_snapshot(ctx, current))
        snap.update(self.price_snapshot(ctx, previous, suffix="_prev"))
        snap.update(self.direction_snapshot(ctx, now, h4["swings"]))
        snap.update(self.direction_snapshot(ctx, now, h4["swings_prev"], suffix="_prev"))
        snap["h4_direction"] = h4["direction"]
        snap["h4_direction_prev"] = h4["direction_prev"]
        for name in ("reference", "defense"):
            snap[name] = event[name]
            snap[f"{name}_r"] = event[f"{name}_r"]
            snap[f"{name}_prev"] = event[name]
            snap[f"{name}_prev_r"] = event[f"{name}_r"]
        for name in ("min_low", "max_high"):
            snap[f"event_{name}"] = event[name]
            snap[f"event_{name}_r"] = ctx.round_price(event[name])
        for name in ("lower", "upper"):
            snap[f"gap_{name}"] = gap[name]
            snap[f"gap_{name}_r"] = gap[f"{name}_r"]
        for name in ("first", "middle", "last"):
            snap.update(self.price_snapshot(ctx, gap[name], f"gap_{name}_"))
            snap[f"gap_{name}_time"] = str(self.timestamp_at(now, gap[name]["open_time"]))
        # [D8] 僅在成交信號形成時整理一次填補範圍的核對數，不參與缺口選擇。
        subsequent = [bar for bar in event["history"] if bar["close_time"] > gap["last"]["close_time"]]
        if subsequent:
            field = "low" if event["direction"] == 1 else "high"
            prices = np.asarray([bar[field] for bar in subsequent])
            value = float(np.min(prices) if field == "low" else np.max(prices))
            snap[f"gap_subsequent_{field}"] = value
            snap[f"gap_subsequent_{field}_r"] = ctx.round_price(value)
        for name, value in (("entry", entry), ("stop", stop), ("target", target)):
            snap[name] = value
            snap[f"{name}_r"] = ctx.round_price(value)
        snap["event_time"] = str(self.timestamp_at(now, event["time"]))
        snap["confirmation_time"] = str(self.timestamp_at(now, current["close_time"]))
        return snap

    def on_bar(self, ctx):
        # [E1] 固定在 M5 已收盤時判定，未宣告可調優週期。
        if ctx.timeframe != "M5" or ctx.symbol != "XAUUSD":
            raise ValueError("本策略只適用於 XAUUSD 的 M5 判定")
        # [X2] [F3] 持倉全天只由初始止損、固定止盈整筆退出。
        if ctx.position is not None:
            self.pending = None
            self.order_state = None
            return None

        now = ctx.now
        now_ns = now.value
        state = self.structures["M5"]
        if state["last_close"] is not None and now_ns <= state["last_close"]:
            return None
        if self.trade_calendar is None or now_ns >= self.trade_calendar["next_day"]:
            self.trade_calendar = self.london_calendar(now)
        calendar = self.trade_calendar
        day = calendar["day"]
        cutoff = calendar["cutoff"]
        order = ctx.order
        if order is not None:
            guard = self.order_state
            if guard is None:
                raise ValueError("可見掛單缺少本策略發出時保存的防守資料")
            # [F3] 時間失效先於價格、方向失效；舊掛單先撤。
            if guard["day"] != day or now_ns >= cutoff:
                self.order_state = None
                return CancelOrder(reason="F3 掛單時間失效")
        else:
            # [D6] 指令被拒、掛單成交、撤銷或到期，都不恢復已消耗事件。
            self.order_state = None
        if self.pending is not None and (self.pending["day"] != day or now_ns >= cutoff):
            self.pending = None
        if now_ns >= cutoff:
            return None

        p = self.params
        frame = ctx.bars("M5", self.m5_rows)
        if frame.empty:
            return None
        times = self.time_values(frame, "close_time")
        opens = self.time_values(frame, "open_time")
        # [F3] 開、收都必須在同一英國自然日的 [午夜, 截止) 內。
        if not (day <= opens[-1] < cutoff and day <= times[-1] < cutoff):
            self.pending = None
            if order is not None:
                self.order_state = None
                return CancelOrder(reason="F3 掛單時間失效")
            return None

        start = self.unseen_start(state, times)
        if start == len(times):
            return None
        if start == 0 and state["last_close"] is not None:
            state = self.new_structure()
            self.structures["M5"] = state
            self.sessions = self.new_sessions()
            self.session_calendar = None
        values = self.collect_prices(frame, opens, times, start, len(times))
        # [D2] [D5] 從已收盤資料補進略過的 K 線，僅用當根作交易判定。
        for index in range(len(times) - start - 1):
            bar = self.make_bar(ctx, values, index)
            self.advance_structure(ctx, state, bar, False)
            self.advance_sessions(now, bar)
        current = self.make_bar(ctx, values, -1)
        previous = state["recent"][-1] if state["recent"] else None
        reference_high = state["highs"][-1] if state["highs"] else None
        reference_low = state["lows"][-1] if state["lows"] else None
        levels = {}
        if previous is not None and order is None and self.pending is None and (reference_high or reference_low):
            # [D5] 界線使用前根收盤及前根窗口的第一個開盤。
            first_open = opens[max(0, len(times) - p["session_lookback"] - 1)]
            levels = self.session_levels(previous["close_time"], first_open)
        self.advance_structure(ctx, state, current, False)
        self.advance_sessions(now, current)

        # [F2] 當根、前根或所需結構資料未齊時等待。
        if previous is None or (order is None and self.pending is None and not (reference_high or reference_low)):
            return None
        h4 = self.higher_view(ctx, "H4", previous["close_time"])
        if order is not None:
            # [F4] 只管理未成交掛單，任一失效即結束本次判定。
            price_failed = (current["close_r"] < guard["defense_r"] if guard["direction"] == 1
                            else current["close_r"] > guard["defense_r"])
            if h4["direction"] != guard["direction"] or price_failed:
                self.order_state = None
                return CancelOrder(reason="F4 方向或凍結防守邊界失效")
            return None
        if self.pending is not None:
            # [F4] 待確認事件先判失效；失效根不得再建新事件。
            event = self.pending
            price_failed = (current["close_r"] < event["defense_r"] if event["direction"] == 1
                            else current["close_r"] > event["defense_r"])
            if h4["direction"] != event["direction"] or price_failed:
                self.pending = None
                return None
        if self.pending is None:
            # [F1] [F2] [D3] 新事件方向須與當前已收盤 H4 方向一致。
            direction = h4["direction"]
            if direction == 0:
                return None
            reference = reference_high if direction == 1 else reference_low
            if reference is None:
                return None
            location = self.locate(ctx, now, direction, h4, levels, previous, current)
            if location is None:
                return None
            defense, defense_r, audit = location
            field = "high" if direction == 1 else "low"
            # [D6] 凍結事件、位置與前根已確認參考；新事件不替換它。
            audit.update(self.price_snapshot(ctx, current, "event_"))
            audit.update(self.price_snapshot(ctx, previous, "event_prev_"))
            audit.update(self.swing_snapshot(ctx, reference, "reference_swing_"))
            audit["reference_center_time"] = str(self.timestamp_at(now, reference["open_time"]))
            self.pending = {"direction": direction, "day": day, "time": current["open_time"],
                            "defense": defense, "defense_r": defense_r,
                            "reference": reference[field], "reference_r": reference[f"{field}_r"],
                            "min_low": current["low"], "max_high": current["high"],
                            "gaps": [], "history": [], "audit": audit}
        event = self.pending
        # [D6] [S1] [S2] 事件至確認根的影線極值逐根累計，包含兩個端點。
        event["min_low"] = min(event["min_low"], current["low"])
        event["max_high"] = max(event["max_high"], current["high"])
        event["history"].append(current)
        self.advance_gaps(event, state["recent"], current)
        # [D7] [E1] [E3] 首次收盤交叉凍結參考；同根定位及確認亦有效。
        if event["direction"] == 1:
            confirmed = previous["close_r"] <= event["reference_r"] < current["close_r"]
        else:
            confirmed = previous["close_r"] >= event["reference_r"] > current["close_r"]
        if not confirmed:
            return None
        # [D6] [E3] 首次 CHoCH 即消耗；缺口或掛單兩側不合格也不能重用。
        self.pending = None
        if not event["gaps"]:
            return None
        gap = event["gaps"][-1]
        # [D8] 全段缺口計算原始掛單價，不能以取整後邊界計算。
        entry = gap["lower"] + p["entry_fraction"] * (gap["upper"] - gap["lower"])
        buffer_price = p["stop_buffer"] * POINT_SIZE
        if event["direction"] == 1:
            stop = min(event["min_low"], event["defense"]) - buffer_price  # [S1] [S2]
            current["ask_close_r"] = ctx.round_price(current["ask_close"])
            valid = ctx.round_price(stop) < ctx.round_price(entry) < current["ask_close_r"]  # [E4]
            target = entry + p["reward_ratio"] * (entry - stop)  # [X1]
            direction = "long"
        else:
            stop = max(event["max_high"], event["defense"]) + buffer_price  # [S1] [S2]
            current["bid_close_r"] = ctx.round_price(current["bid_close"])
            valid = ctx.round_price(stop) > ctx.round_price(entry) > current["bid_close_r"]  # [E4]
            target = entry - p["reward_ratio"] * (stop - entry)  # [X1]
            direction = "short"
        if not valid:
            return None
        # [F3] 以當日英國截止鐘點轉成 UTC 的絕對有效期。
        expire_at = calendar["expire_at"]
        self.order_state = {"direction": event["direction"], "day": day,
                            "defense": event["defense"], "defense_r": event["defense_r"]}
        snap = self.entry_snapshot(ctx, now, event, gap, h4, previous, current, entry, stop, target)
        snap["expire_at"] = str(expire_at)
        # [E4] [P1] 初始止損、固定止盈及基礎倉位比例隨回撤掛單一併提供。
        return PlaceOrder(kind="limit", direction=direction, price=entry, stop=stop, target=target,
                          size_factor=p["size_factor"], expire_at=expire_at, indicators=snap)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
