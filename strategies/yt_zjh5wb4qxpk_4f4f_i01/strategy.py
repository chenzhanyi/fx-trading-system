"""依規則單實現；結構、時段與缺口只由已交付的收盤資料增量更新。"""

import math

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
    "size_factor": 1,
}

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
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值，且固定為 {default}")
            if not math.isfinite(value) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
            p[name] = default
        self.params = p
        # [D2] 三個週期分別保存已確認極值、有效區域及確認所需的短尾。
        self.structures = {
            "H4": self.new_structure(),
            "M15": self.new_structure(),
            "M5": self.new_structure(),
        }
        # [D5] 每類時段按時間保存；窗口左端前進時只刪除過期段。
        self.sessions = {"day": [], "asia": [], "london": []}
        self.calendar_day = None
        self.calendar_bounds = {}
        # [D6] 事件與掛單分開保存，發出指令後事件立即消耗。
        self.pending = None
        self.order_state = None
        self.last_decision = None

    def new_structure(self):
        # [D2] 索引是本策略已看過的該週期 K 線序號。
        return {"count": 0, "last_close": None, "recent": [],
                "highs": [], "lows": [], "demand": [], "supply": []}

    def collect_prices(self, frame, start):
        # [D1] 先轉 NumPy；只計算尚未處理的收盤 K 線。
        values = {"open_time": frame["open_time"].to_numpy()[start:],
                  "close_time": frame["close_time"].to_numpy()[start:]}
        for field in ("open", "high", "low", "close"):
            bid = frame[f"bid_{field}"].to_numpy()[start:]
            ask = frame[f"ask_{field}"].to_numpy()[start:]
            key = "open_px" if field == "open" else field
            values[key] = (bid + ask) / 2
            if field == "close":
                values["bid_close"] = bid
                values["ask_close"] = ask
        return values

    def make_bar(self, ctx, values, index):
        # [D1] 原價供計算，取整價專供比較。
        bar = {"open_time": values["open_time"][index],
               "close_time": values["close_time"][index]}
        for field in ("open_px", "high", "low", "close", "bid_close", "ask_close"):
            value = float(values[field][index])
            bar[field] = value
            bar[f"{field}_r"] = ctx.round_price(value)
        return bar

    def price_snapshot(self, bar, prefix=""):
        # [D1] 快照獨立於判斷，保存實際報價的原值與取整值。
        snap = {}
        for field in ("open_px", "high", "low", "close", "bid_close", "ask_close"):
            snap[f"{prefix}{field}"] = bar[field]
            snap[f"{prefix}{field}_r"] = bar[f"{field}_r"]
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
        audit = self.price_snapshot(center, "center_")
        for index, item in enumerate(neighbors):
            audit[f"neighbor_{index}_high"] = item["high"]
            audit[f"neighbor_{index}_high_r"] = item["high_r"]
            audit[f"neighbor_{index}_low"] = item["low"]
            audit[f"neighbor_{index}_low_r"] = item["low_r"]
        swing["audit"] = audit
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
            zone["lower_r"] = ctx.round_price(zone["lower"])
            zone["upper_r"] = ctx.round_price(zone["upper"])
            while state["demand"] and state["demand"][-1]["lower_r"] >= zone["lower_r"]:
                state["demand"].pop()
            state["demand"].append(zone)
        if is_high:
            zone = dict(swing)
            zone["lower"] = min(center["open_px"], center["close"])
            zone["upper"] = center["high"]
            zone["lower_r"] = ctx.round_price(zone["lower"])
            zone["upper_r"] = ctx.round_price(zone["upper"])
            while state["supply"] and state["supply"][-1]["upper_r"] <= zone["upper_r"]:
                state["supply"].pop()
            state["supply"].append(zone)

    def direction_view(self, state):
        # [D3] 最近兩個同類極值可以連續出現；不足或方向衝突均為中性。
        if len(state["highs"]) < 2 or len(state["lows"]) < 2:
            return 0, {}
        new_high, old_high = state["highs"][-1], state["highs"][-2]
        new_low, old_low = state["lows"][-1], state["lows"][-2]
        direction = 0
        if new_high["high_r"] > old_high["high_r"] and new_low["low_r"] > old_low["low_r"]:
            direction = 1
        elif new_high["high_r"] < old_high["high_r"] and new_low["low_r"] < old_low["low_r"]:
            direction = -1
        snap = {}
        for name, item, field in (("high_new", new_high, "high"),
                                  ("high_old", old_high, "high"),
                                  ("low_new", new_low, "low"),
                                  ("low_old", old_low, "low")):
            snap[f"h4_{name}"] = item[field]
            snap[f"h4_{name}_r"] = item[f"{field}_r"]
            snap[f"h4_{name}_time"] = str(item["open_time"])
            for key, value in item["audit"].items():
                snap[f"h4_{name}_{key}"] = value
        return direction, snap

    def higher_view(self, ctx, timeframe, cutoff):
        # [D2] [D4] 同根剛收盤的高週期資料不能倒流進定位事件的資料截止。
        state = self.structures[timeframe]
        frame = ctx.bars(timeframe, self.params["structure_lookback"] + 1)
        times = frame["close_time"].to_numpy()
        start = 0 if state["last_close"] is None else int(np.searchsorted(times, state["last_close"], side="right"))
        split = int(np.searchsorted(times, cutoff, side="right"))
        values = None
        if start < len(times):
            values = self.collect_prices(frame, start)
            for index in range(max(0, split - start)):
                self.advance_structure(ctx, state, self.make_bar(ctx, values, index), True)
        demand = state["demand"][-1] if state["demand"] else None
        supply = state["supply"][-1] if state["supply"] else None
        previous_direction, previous_audit = self.direction_view(state) if timeframe == "H4" else (0, {})
        if values is not None:
            for index in range(max(0, split - start), len(times) - start):
                self.advance_structure(ctx, state, self.make_bar(ctx, values, index), True)
        direction, audit = self.direction_view(state) if timeframe == "H4" else (0, {})
        return {"demand": demand, "supply": supply, "direction": direction,
                "direction_prev": previous_direction, "audit": audit, "audit_prev": previous_audit}

    def advance_sessions(self, ctx, bar):
        # [D5] 本地自然日的日曆邊界隨 Europe/London 夏令時間變化。
        p = self.params
        local_open = bar["open_time"].tz_convert("Europe/London")
        local_close = bar["close_time"].tz_convert("Europe/London")
        bar["local_open"] = local_open
        bar["local_close"] = local_close
        day = local_open.normalize()
        if self.calendar_day != day:
            # 先在本地牆鐘上建立邊界，再各自定位時區，日長可為夏令時間切換日的實際長度。
            wall_day = day.tz_localize(None)
            next_day = (wall_day + np.timedelta64(1, "D")).tz_localize("Europe/London")
            self.calendar_day = day
            self.calendar_bounds = {
                "day": (day, next_day),
                "asia": (wall_day.replace(hour=p["asia_start_hour"]).tz_localize("Europe/London"),
                         wall_day.replace(hour=p["asia_end_hour"]).tz_localize("Europe/London")),
                "london": (wall_day.replace(hour=p["london_start_hour"]).tz_localize("Europe/London"),
                           wall_day.replace(hour=p["london_end_hour"]).tz_localize("Europe/London")),
            }
        for kind in ("day", "asia", "london"):
            start, end = self.calendar_bounds[kind]
            if not (start <= local_open < end and local_close <= end):
                continue
            segments = self.sessions[kind]
            if not segments or segments[-1]["start"] != start:
                segments.append({"start": start, "end": end, "high": bar["high"], "low": bar["low"]})
            else:
                segment = segments[-1]
                segment["high"] = max(segment["high"], bar["high"])
                segment["low"] = min(segment["low"], bar["low"])
            # [D1] 計算極值保留原值；事件比較使用取整邊界。
            segments[-1]["high_r"] = ctx.round_price(segments[-1]["high"])
            segments[-1]["low_r"] = ctx.round_price(segments[-1]["low"])

    def session_levels(self, cutoff, first_open):
        # [D5] 至多末段尚未結束；空段從不登記，故自然跳過休市段。
        result = {}
        for kind in ("day", "asia", "london"):
            segments = self.sessions[kind]
            while len(segments) > 1 and segments[0]["start"] < first_open:
                segments.pop(0)
            candidate = None
            if segments:
                if segments[-1]["end"] <= cutoff:
                    candidate = segments[-1]
                elif len(segments) > 1:
                    candidate = segments[-2]
            if candidate is not None and candidate["start"] >= first_open:
                result[kind] = candidate
        return result

    def locate(self, direction, h4, m15, levels, previous, current):
        # [D4] [D5] [D6] [E2] 嚴格按 H4、M15、自然日、亞洲、倫敦選第一個事件。
        snap = {}
        kind = "demand" if direction == 1 else "supply"
        for name, view in (("h4_zone", h4), ("m15_zone", m15)):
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
                snap["location_center_time"] = str(zone["open_time"])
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
                snap["location_start"] = str(level["start"])
                snap["location_end"] = str(level["end"])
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

    def entry_snapshot(self, ctx, event, gap, h4, previous, current, entry, stop, target):
        # [D1] 原值與 _r 並存；此方法的所有結果只寫入 indicators。
        snap = dict(event["audit"])
        snap.update(self.price_snapshot(current))
        for key, value in self.price_snapshot(previous).items():
            if key.endswith("_r"):
                snap[f"{key[:-2]}_prev_r"] = value
            else:
                snap[f"{key}_prev"] = value
        snap.update(h4["audit"])
        for key, value in h4["audit_prev"].items():
            if key.endswith("_r"):
                snap[f"{key[:-2]}_prev_r"] = value
            else:
                snap[f"{key}_prev"] = value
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
            snap.update(self.price_snapshot(gap[name], f"gap_{name}_"))
            snap[f"gap_{name}_time"] = str(gap[name]["open_time"])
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
        snap["event_time"] = str(event["time"])
        snap["confirmation_time"] = str(current["close_time"])
        return snap

    def on_bar(self, ctx):
        # [E1] 固定在 M5 已收盤時判定，未宣告可調優週期。
        if ctx.timeframe != "M5" or ctx.symbol != "XAUUSD":
            raise ValueError("本策略只適用於 XAUUSD 的 M5 判定")
        p = self.params
        frame = ctx.bars("M5", max(p["session_lookback"] + 1, p["structure_lookback"] + 1))
        times = frame["close_time"].to_numpy()
        if not len(times):
            return None
        if self.last_decision is not None and times[-1] <= self.last_decision:
            return None
        state = self.structures["M5"]
        start = 0 if state["last_close"] is None else int(np.searchsorted(times, state["last_close"], side="right"))
        values = self.collect_prices(frame, start)
        count = len(times) - start
        # [D2] [D5] 首次呼叫只初始化已見歷史，不對歷史補發交易指令。
        for index in range(count - 1):
            bar = self.make_bar(ctx, values, index)
            self.advance_structure(ctx, state, bar, False)
            self.advance_sessions(ctx, bar)
        current = self.make_bar(ctx, values, count - 1)
        previous = state["recent"][-1] if state["recent"] else None
        reference_high = state["highs"][-1] if state["highs"] else None
        reference_low = state["lows"][-1] if state["lows"] else None
        levels = {}
        h4 = None
        m15 = None
        if previous is not None:
            # [D2] [D5] 所有定位依據及 M5 參考均截在前一根 M5 收盤。
            first_open = frame["open_time"].to_numpy()[max(0, len(times) - p["session_lookback"] - 1)]
            levels = self.session_levels(previous["close_time"], first_open)
            h4 = self.higher_view(ctx, "H4", previous["close_time"])
            m15 = self.higher_view(ctx, "M15", previous["close_time"])
        self.advance_structure(ctx, state, current, False)
        self.advance_sessions(ctx, current)
        self.last_decision = current["close_time"]

        # [X2] [F3] 持倉全天只由初始止損、固定止盈整筆退出。
        if ctx.position is not None:
            self.pending = None
            self.order_state = None
            return None
        # [F2] 當根、前根或 H4 方向尚不能計算時等待。
        if previous is None:
            return None
        local_open, local_close = current["local_open"], current["local_close"]
        day = local_close.normalize()
        cutoff = day.tz_localize(None).replace(hour=p["trade_cutoff_hour"]).tz_localize("Europe/London")
        # [F3] 開、收都必須在同一英國自然日的 [午夜, 截止) 內。
        allowed = (local_open.normalize() == day and day <= local_open < cutoff and day <= local_close < cutoff)
        if ctx.order is not None:
            guard = self.order_state
            if guard is None:
                raise ValueError("可見掛單缺少本策略發出時保存的防守資料")
            # [F3] 時間失效先於價格、方向失效；舊掛單先撤。
            if guard["day"] != day or not allowed or ctx.now >= guard["expire_at"]:
                self.order_state = None
                return CancelOrder(reason="F3 掛單時間失效")
            # [F4] 只管理未成交掛單，任一失效即結束本次判定。
            price_failed = (current["close_r"] < guard["defense_r"] if guard["direction"] == 1
                            else current["close_r"] > guard["defense_r"])
            if h4["direction"] != guard["direction"] or price_failed:
                self.order_state = None
                return CancelOrder(reason="F4 方向或凍結防守邊界失效")
            return None
        # [D6] 指令被拒、掛單成交、撤銷或到期，都不恢復已消耗事件。
        self.order_state = None
        if self.pending is not None and (self.pending["day"] != day or not allowed):
            self.pending = None
        if not allowed:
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
            location = self.locate(direction, h4, m15, levels, previous, current)
            if location is None:
                return None
            defense, defense_r, audit = location
            field = "high" if direction == 1 else "low"
            # [D6] 凍結事件、位置與前根已確認參考；新事件不替換它。
            audit.update(self.price_snapshot(current, "event_"))
            audit.update(self.price_snapshot(previous, "event_prev_"))
            for key, value in reference["audit"].items():
                audit[f"reference_swing_{key}"] = value
            audit["reference_center_time"] = str(reference["open_time"])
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
            valid = ctx.round_price(stop) < ctx.round_price(entry) < current["ask_close_r"]  # [E4]
            target = entry + p["reward_ratio"] * (entry - stop)  # [X1]
            direction = "long"
        else:
            stop = max(event["max_high"], event["defense"]) + buffer_price  # [S1] [S2]
            valid = ctx.round_price(stop) > ctx.round_price(entry) > current["bid_close_r"]  # [E4]
            target = entry - p["reward_ratio"] * (stop - entry)  # [X1]
            direction = "short"
        if not valid:
            return None
        # [F3] 以當日英國截止鐘點轉成 UTC 的絕對有效期。
        expire_at = cutoff.tz_convert("UTC")
        self.order_state = {"direction": event["direction"], "day": day,
                            "defense": event["defense"], "defense_r": event["defense_r"],
                            "expire_at": expire_at}
        snap = self.entry_snapshot(ctx, event, gap, h4, previous, current, entry, stop, target)
        snap["expire_at"] = str(expire_at)
        # [E4] [P1] 初始止損、固定止盈及基礎倉位比例隨回撤掛單一併提供。
        return PlaceOrder(kind="limit", direction=direction, price=entry, stop=stop, target=target,
                          size_factor=p["size_factor"], expire_at=expire_at, indicators=snap)
