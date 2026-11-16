"""雙週期主結構區回踩與 K 線形態入場，依規則單逐根更新。"""

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "doji_body_ratio": 0.1,
    "pullback_count": 2,
    "structure_lookback": 120,
    "test_count": 2,
    "hammer_ratio": 0.382,
    "stop_buffer": 1,
    "reward_ratio": 1.4,
    "position_factor": 1,
}

# [S2] 基本信息指定的固定價格單位。
POINT_SIZE = float("0.0001")


class Strategy:
    title = "雙週期主結構區回踩與 K 線形態入場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")
            if not math.isfinite(value):
                raise ValueError(f"{name} 必須是有限數值")
            if name == "reward_ratio":                         # [X1] [X2]
                if not default <= value <= 2:
                    raise ValueError(f"{name} 必須介於 {default} 與 2 之間")
            elif value != default:
                raise ValueError(f"{name} 固定為 {default}")
            p[name] = int(value) if isinstance(default, int) else float(value)

        self.params = p
        # [D1] 每次回測從這些初值開始，首次從交付窗口最早一根 H4 推進。
        self.last_h4_close_time = None
        self.last_h1_close_time = None
        self.last_h4_bar = None
        self.h4_count = 0
        self.up_tracker = None
        self.down_tracker = None
        self.direction = 0
        self.protection = None
        self.zone = None
        # [D5] 單調佇列保存保護來源起的反向極值及來源，並列保留較早者。
        self.high_queue = {"bars": [], "head": 0}
        self.low_queue = {"bars": [], "head": 0}
        # [D6] 環形窗口只保存已處理的突破前資料。
        self.history_high = np.zeros(p["structure_lookback"])
        self.history_low = np.zeros(p["structure_lookback"])
        self.history_high_r = np.zeros(p["structure_lookback"])
        self.history_low_r = np.zeros(p["structure_lookback"])
        self.history_size = 0
        self.history_next = 0
        self.h4_audit = {}

    def price_arrays(self, frame):
        # [D1] 每次交付資料先轉 NumPy；四欄各自取買賣價算術平均。
        bid = frame[["bid_open", "bid_high", "bid_low", "bid_close"]].to_numpy(dtype=float)
        ask = frame[["ask_open", "ask_high", "ask_low", "ask_close"]].to_numpy(dtype=float)
        return (bid + ask) / 2, bid, ask

    def candle(self, ctx, mid, open_times, close_times, index):
        # [D1] 公式使用原值，所有供比較的價格衍生量另存平台取整值。
        values = mid[index]
        bar = {"open_time": open_times[index], "close_time": close_times[index]}
        for name, column in (("open_px", 0), ("high", 1), ("low", 2), ("close", -1)):
            bar[name] = float(values[column])
        body_change = bar["close"] - bar["open_px"]
        bar["body"] = abs(body_change)
        bar["range"] = bar["high"] - bar["low"]
        # [D1] 原值等價式計算 min(O, C)、max(O, C)，比較時才使用取整值。
        bar["body_low"] = bar["open_px"] + (body_change - bar["body"]) / 2
        bar["body_high"] = bar["open_px"] + (body_change + bar["body"]) / 2
        for name in ("open_px", "high", "low", "close", "body", "range", "body_low", "body_high"):
            bar[name + "_r"] = ctx.round_price(bar[name])
        return bar

    def fresh_tracker(self, bar):
        # [D4] 候選來源即重置 K 線，該根不屬於其後的回調。
        return {"candidate": bar, "counter": 0, "locked": False, "extreme": None}

    def advance_tracker(self, tracker, bar, direction, countable):
        # [D3] [D4] direction 為 1 時追蹤高點及回調低點，-1 時完全鏡像。
        candidate_field = "high" if direction == 1 else "low"
        extreme_field = "low" if direction == 1 else "high"
        candidate = tracker["candidate"]
        if not tracker["locked"]:
            if direction * bar[candidate_field + "_r"] > direction * candidate[candidate_field + "_r"]:
                tracker.update(self.fresh_tracker(bar))
                return None
            extreme = tracker["extreme"]
            if extreme is None or direction * bar[extreme_field + "_r"] < direction * extreme[extreme_field + "_r"]:
                tracker["extreme"] = bar
            if countable and direction * bar["close_r"] < direction * bar["open_px_r"]:
                tracker["counter"] += 1
            if tracker["counter"] >= self.params["pullback_count"]:
                tracker["locked"] = True
            return None

        # [D4] 已鎖定後連突破當根也納入極值；同價不替換較早來源。
        extreme = tracker["extreme"]
        if direction * bar[extreme_field + "_r"] < direction * extreme[extreme_field + "_r"]:
            tracker["extreme"] = bar
        if direction * bar["close_r"] > direction * candidate[candidate_field + "_r"]:
            event = {"direction": direction, "broken": candidate, "extreme": tracker["extreme"]}
            tracker.update(self.fresh_tracker(bar))
            return event
        return None

    def push_extreme(self, queue, bar, field, direction):
        # [D1] [D5] 嚴格更極端才移除舊候選，相等者仍按時間排序。
        items = queue["bars"]
        while len(items) > queue["head"] and direction * bar[field + "_r"] > direction * items[-1][field + "_r"]:
            items.pop()
        items.append(bar)

    def trim_extreme(self, queue, first_sequence):
        # [D5] 保護來源只向時間較後的位置推進，佇列逐根加入、逐根移除。
        items = queue["bars"]
        head = queue["head"]
        while head < len(items) and items[head]["sequence"] < first_sequence:
            head += 1
        if head > len(items) // 2:
            queue["bars"] = items[head:]
            head = 0
        queue["head"] = head

    def snapshot_price(self, ctx, snapshot, name, value):
        # [D1] 核對快照獨立記錄原值及取整值。
        snapshot[name] = float(value)
        snapshot[name + "_r"] = ctx.round_price(value)

    def snapshot_candle(self, snapshot, bar, prefix, suffix=""):
        # [D1] 同時記下比較使用的原值與實際取整值。
        for field in ("open_px", "high", "low", "close", "body", "range", "body_low", "body_high"):
            name = prefix + field + suffix
            snapshot[name] = bar[field]
            snapshot[name + "_r"] = bar[field + "_r"]
        snapshot[prefix + "open_time" + suffix] = str(bar["open_time"])
        snapshot[prefix + "close_time" + suffix] = str(bar["close_time"])

    def register_zone(self, ctx, direction, source, breakout):
        # [D6] 新突破一定取代舊區域，包含零寬及不合格區域。
        if direction == 1:
            lower, upper = source["body_high"], source["high"]
        else:
            lower, upper = source["low"], source["body_low"]
        lower_r, upper_r = ctx.round_price(lower), ctx.round_price(upper)
        available = self.history_size
        indices = np.arange(available)
        if available == self.params["structure_lookback"]:
            indices = (indices + self.history_next) % available
        highs_r = self.history_high_r[indices]
        lows_r = self.history_low_r[indices]
        touches = (highs_r >= lower_r) & (lows_r <= upper_r)
        tests = 0
        if available:
            tests = int(touches[0]) + int(np.count_nonzero(touches[1:] & ~touches[:-1]))
        qualified = available == self.params["structure_lookback"] and tests >= self.params["test_count"]

        audit = {
            "zone_direction": direction,
            "zone_created_at": str(breakout["close_time"]),
            "zone_history_count": available,
            "zone_required_history": self.params["structure_lookback"],
            "zone_tests": tests,
            "zone_required_tests": self.params["test_count"],
            "zone_qualified": qualified,
            "zone_history_touches": touches.tolist(),
        }
        # [D6] 測試已向量化算完，這個迴圈只展開核對快照的數值鍵。
        for offset, history_index in enumerate(indices):
            audit[f"zone_history_high_{offset}"] = float(self.history_high[history_index])
            audit[f"zone_history_high_{offset}_r"] = float(highs_r[offset])
            audit[f"zone_history_low_{offset}"] = float(self.history_low[history_index])
            audit[f"zone_history_low_{offset}_r"] = float(lows_r[offset])
        self.snapshot_price(ctx, audit, "zone_lower", lower)
        self.snapshot_price(ctx, audit, "zone_upper", upper)
        self.snapshot_candle(audit, source, "zone_source_")
        self.snapshot_candle(audit, breakout, "zone_breakout_")
        self.zone = {
            "direction": direction,
            "lower": lower,
            "upper": upper,
            "lower_r": lower_r,
            "upper_r": upper_r,
            "created_at": breakout["close_time"],
            "qualified": qualified,
            "tests": tests,
            "audit": audit,
        }

    def advance_h4(self, ctx, bar):
        # [D1] 每根只處理一次，極值來源使用遞增序號保留 UTC 時間先後。
        bar["sequence"] = self.h4_count
        self.h4_count += 1
        # [D2] 十字星排除只用於 H4 回調計數。
        threshold = self.params["doji_body_ratio"] * bar["range"]
        threshold_r = ctx.round_price(threshold)
        countable = bar["high_r"] > bar["low_r"] and bar["body_r"] > threshold_r

        audit = {"h4_countable": countable, "h4_direction_before": self.direction,
                 "h4_required_pullback": self.params["pullback_count"]}
        self.snapshot_candle(audit, bar, "h4_")
        self.snapshot_price(ctx, audit, "h4_doji_threshold", threshold)
        if self.last_h4_bar is not None:
            self.snapshot_candle(audit, self.last_h4_bar, "h4_", "_prev")
            previous_threshold = self.params["doji_body_ratio"] * self.last_h4_bar["range"]
            self.snapshot_price(ctx, audit, "h4_doji_threshold_prev", previous_threshold)
        if self.up_tracker is not None:
            self.snapshot_candle(audit, self.up_tracker["candidate"], "h4_up_candidate_")
            self.snapshot_candle(audit, self.down_tracker["candidate"], "h4_down_candidate_")
            audit["h4_up_counter_before"] = self.up_tracker["counter"]
            audit["h4_down_counter_before"] = self.down_tracker["counter"]
            audit["h4_up_locked_before"] = self.up_tracker["locked"]
            audit["h4_down_locked_before"] = self.down_tracker["locked"]
            if self.up_tracker["extreme"] is not None:
                self.snapshot_candle(audit, self.up_tracker["extreme"], "h4_up_pullback_")
            if self.down_tracker["extreme"] is not None:
                self.snapshot_candle(audit, self.down_tracker["extreme"], "h4_down_pullback_")
        if self.protection is not None:
            self.snapshot_candle(audit, self.protection, "h4_protection_before_")

        # [D5] 先加入本根，確保反轉極值兩端均包含。
        self.push_extreme(self.high_queue, bar, "high", 1)
        self.push_extreme(self.low_queue, bar, "low", -1)
        up_event = None
        down_event = None
        if self.up_tracker is None:                             # [D4]
            self.up_tracker = self.fresh_tracker(bar)
            self.down_tracker = self.fresh_tracker(bar)
        else:
            up_event = self.advance_tracker(self.up_tracker, bar, 1, countable)
            down_event = self.advance_tracker(self.down_tracker, bar, -1, countable)

        reset_trackers = False
        if self.direction == 0:                                # [D5] 首次事件及衝突
            if (up_event is None) != (down_event is None):
                event = up_event if up_event is not None else down_event
                self.direction = event["direction"]
                self.protection = event["extreme"]
                self.register_zone(ctx, self.direction, event["broken"], bar)
                reset_trackers = True
            elif up_event is not None and down_event is not None:
                reset_trackers = True
        else:
            protection_field = "low" if self.direction == 1 else "high"
            if self.direction * bar["close_r"] < self.direction * self.protection[protection_field + "_r"]:
                # [D5] 反轉優先，突破對象是舊保護來源，忽略同根追蹤事件。
                broken = self.protection
                reverse_queue = self.high_queue if self.direction == 1 else self.low_queue
                self.protection = reverse_queue["bars"][reverse_queue["head"]]
                self.direction = -self.direction
                self.register_zone(ctx, self.direction, broken, bar)
                reset_trackers = True
            else:
                # [D5] 延續時只採原方向的事件，反向追蹤器繼續運作。
                event = up_event if self.direction == 1 else down_event
                if event is not None:
                    self.protection = event["extreme"]
                    self.register_zone(ctx, self.direction, event["broken"], bar)
        if reset_trackers:                                     # [D4] [D5]
            self.up_tracker = self.fresh_tracker(bar)
            self.down_tracker = self.fresh_tracker(bar)
        if self.protection is not None:                        # [D5]
            self.trim_extreme(self.high_queue, self.protection["sequence"])
            self.trim_extreme(self.low_queue, self.protection["sequence"])

        # [D6] 區域評級完成後才將突破當根加入歷史窗口。
        slot = self.history_next
        self.history_high[slot] = bar["high"]
        self.history_low[slot] = bar["low"]
        self.history_high_r[slot] = bar["high_r"]
        self.history_low_r[slot] = bar["low_r"]
        self.history_next = (slot + 1) % self.params["structure_lookback"]
        self.history_size = min(self.history_size + 1, self.params["structure_lookback"])
        audit["h4_up_event"] = up_event is not None
        audit["h4_down_event"] = down_event is not None
        audit["h4_direction"] = self.direction
        self.h4_audit = audit
        self.last_h4_bar = bar
        self.last_h4_close_time = bar["close_time"]

    def on_bar(self, ctx):
        # [D1] H4 先於 H1，首次依交付窗口順序初始化，以後只推進新收盤根。
        h4 = ctx.bars("H4", self.params["structure_lookback"] + 1)
        if len(h4) > 0:
            h4_close_times = h4["close_time"].to_numpy()
            start = 0
            if self.last_h4_close_time is not None:
                start = int(np.searchsorted(h4_close_times, self.last_h4_close_time, side="right"))
            if start < len(h4):
                h4_open_times = h4["open_time"].to_numpy()
                h4_mid = self.price_arrays(h4)[0]
                for index in range(start, len(h4)):
                    bar = self.candle(ctx, h4_mid, h4_open_times, h4_close_times, index)
                    self.advance_h4(ctx, bar)

        # [E5] 只消費剛收盤的新 H1 訊號，不保存待執行形態。
        h1 = ctx.bars("H1", 2)
        if len(h1) == 0:
            return None
        h1_close_times = h1["close_time"].to_numpy()
        signal_time = h1_close_times[-1]
        if signal_time != ctx.now or signal_time == self.last_h1_close_time:
            return None
        self.last_h1_close_time = signal_time
        if ctx.position is not None:                            # [S2] [X2] 持倉只由原止損止盈出場。
            return None
        zone = self.zone
        if self.direction == 0 or zone is None or not zone["qualified"]:
            return None                                        # [F1]
        if zone["direction"] != self.direction:                # [F1]
            return None

        h1_open_times = h1["open_time"].to_numpy()
        h1_mid, h1_bid, h1_ask = self.price_arrays(h1)
        current = self.candle(ctx, h1_mid, h1_open_times, h1_close_times, -1)
        previous = None
        if len(h1) >= 2:
            previous = self.candle(ctx, h1_mid, h1_open_times, h1_close_times, -2)
        if current["open_time"] < zone["created_at"]:          # [D7]
            return None
        current_touch = current["high_r"] >= zone["lower_r"] and current["low_r"] <= zone["upper_r"]
        previous_touch = False
        engulf = False
        if previous is not None:
            previous_touch = previous["high_r"] >= zone["lower_r"] and previous["low_r"] <= zone["upper_r"]
            if self.direction == 1:                             # [E1]
                engulf = (current["close_r"] > current["open_px_r"]
                          and previous["close_r"] < previous["open_px_r"]
                          and current["body_r"] > previous["body_r"])
            else:                                               # [E2]
                engulf = (current["close_r"] < current["open_px_r"]
                          and previous["close_r"] > previous["open_px_r"]
                          and current["body_r"] > previous["body_r"])
            engulf = (engulf and previous["open_time"] >= zone["created_at"]
                      and (current_touch or previous_touch))    # [D7]

        long_threshold = current["high"] - self.params["hammer_ratio"] * current["range"]
        short_threshold = current["low"] + self.params["hammer_ratio"] * current["range"]
        long_threshold_r = ctx.round_price(long_threshold)
        short_threshold_r = ctx.round_price(short_threshold)
        if self.direction == 1:                                 # [E3]
            single = current["high_r"] > current["low_r"] and current["body_low_r"] > long_threshold_r
        else:                                                   # [E4]
            single = current["high_r"] > current["low_r"] and current["body_high_r"] < short_threshold_r
        single = single and current_touch                       # [D7]
        if not engulf and not single:
            return None

        # [E5] 合格吞沒優先，否則只用合格單根分支的形態區間。
        extreme_field = "low" if self.direction == 1 else "high"
        shape_extreme = current
        if engulf and self.direction * previous[extreme_field + "_r"] <= self.direction * current[extreme_field + "_r"]:
            shape_extreme = previous                            # [D1] 同價選較早形態根。
        boundary = "lower" if self.direction == 1 else "upper"
        # [D1] [S1] [S2] 區域來源早於形態區間，與形態極值同價時選區域原值。
        if self.direction * zone[boundary + "_r"] <= self.direction * shape_extreme[extreme_field + "_r"]:
            stop_base = zone[boundary]
        else:
            stop_base = shape_extreme[extreme_field]
        stop = stop_base - self.direction * self.params["stop_buffer"] * POINT_SIZE
        reference = float(h1_ask[-1, -1] if self.direction == 1 else h1_bid[-1, -1])
        risk = self.direction * (reference - stop)                # [X2]
        risk_r = ctx.round_price(risk)
        if risk_r <= ctx.round_price(0):
            return None
        target = reference + self.direction * self.params["reward_ratio"] * risk  # [X1] [X2]

        # [D1] 快照覆蓋 H4 狀態、區域測試、當根及前根 H1 的原值與取整值。
        snapshot = dict(self.h4_audit)
        snapshot.update(zone["audit"])
        self.snapshot_candle(snapshot, current, "")
        if previous is not None:
            self.snapshot_candle(snapshot, previous, "", "_prev")
            self.snapshot_price(ctx, snapshot, "long_threshold_prev",
                                previous["high"] - self.params["hammer_ratio"] * previous["range"])
            self.snapshot_price(ctx, snapshot, "short_threshold_prev",
                                previous["low"] + self.params["hammer_ratio"] * previous["range"])
            self.snapshot_price(ctx, snapshot, "bid_close_prev", h1_bid[-2, -1])
            self.snapshot_price(ctx, snapshot, "ask_close_prev", h1_ask[-2, -1])
        self.snapshot_price(ctx, snapshot, "long_threshold", long_threshold)
        self.snapshot_price(ctx, snapshot, "short_threshold", short_threshold)
        self.snapshot_price(ctx, snapshot, "bid_close", h1_bid[-1, -1])
        self.snapshot_price(ctx, snapshot, "ask_close", h1_ask[-1, -1])
        self.snapshot_price(ctx, snapshot, "shape_extreme", shape_extreme[extreme_field])
        self.snapshot_price(ctx, snapshot, "stop_base", stop_base)
        self.snapshot_price(ctx, snapshot, "stop", stop)
        self.snapshot_price(ctx, snapshot, "reference", reference)
        self.snapshot_price(ctx, snapshot, "risk", risk)
        self.snapshot_price(ctx, snapshot, "target", target)
        self.snapshot_price(ctx, snapshot, "zero", 0)
        self.snapshot_candle(snapshot, self.protection, "protection_")
        snapshot["direction"] = self.direction
        snapshot["pattern"] = "engulf" if engulf else "single"
        snapshot["current_touch"] = current_touch
        snapshot["previous_touch"] = previous_touch
        snapshot["reward_ratio"] = self.params["reward_ratio"]
        snapshot["stop_buffer"] = self.params["stop_buffer"]
        snapshot["position_factor"] = self.params["position_factor"]
        # [E5] [S1] [S2] [X1] [X2] [P1] 原值止損止盈隨市價開倉一次交付。
        return Open("long" if self.direction == 1 else "short", stop=stop, target=target,
                    indicators=snapshot, size_factor=self.params["position_factor"])
