"""按規則單實現 H1 FVG、M5 CHoCH 與回撤掛單。"""

import numpy as np

from fx.backtest.strategy import CancelOrder, Close, Modify, PlaceOrder


DEFAULTS = {
    "swing_span": 2,
    "trend_swings": 2,
    "fvg_bars": 3,
    "fib_ratio": 0.5,
    "stop_buffer": 1,
    "min_stop": 2,
    "first_rr": 1,
    "partial_fraction": 0.5,
    "min_lot": 0.01,
    "lot_step": 0.01,
    "size_factor": 1,
}


def decimal_fraction(value):
    """[X3] 將可見手數的十進制表示轉為整數分數，避免二進制除法下取整。"""
    mantissa, separator, exponent = str(value).lower().partition("e")
    whole, separator, fraction = mantissa.partition(".")
    numerator = int(whole + fraction)
    power = int(exponent or "0") - len(fraction)
    base = len("0123456789")
    if power >= 0:
        return numerator * base ** power, 1
    return numerator, base ** (-power)


def heap_add(heap, item):
    """[D5] 失效價位的小頂堆；每個區域只加入及移除一次。"""
    heap.append(item)
    child = len(heap) - 1
    while child:
        parent = (child - 1) // 2
        if heap[parent] <= item:
            break
        heap[child] = heap[parent]
        child = parent
    heap[child] = item


def heap_take(heap):
    """[D5] 彈出已被本次收盤穿越的失效價位。"""
    first = heap[0]
    last = heap.pop()
    if heap:
        parent = 0
        while parent * 2 + 1 < len(heap):
            child = parent * 2 + 1
            if child + 1 < len(heap) and heap[child + 1] < heap[child]:
                child += 1
            if last <= heap[child]:
                break
            heap[parent] = heap[child]
            parent = child
        heap[parent] = last
    return first


class Strategy:
    title = "大週期折價／溢價 FVG 與小週期確認回撤策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 只接受固定數值 {default}")
            if value != default:
                raise ValueError(f"{name} 固定為 {default}")
            p[name] = default

        self.params = p
        # [D1] 基本信息的一點是固定十進制單位，不是可調參數。
        self.point = float("0.0001")
        self.need = max(p["swing_span"] * 2 + 1, p["fvg_bars"])
        # [D2] [D5] 所有跨 K 線狀態均在此初始化；各次回測互不共用。
        self.first_time = None
        self.hour_bucket = None
        self.last_h1_close = None
        self.last_m5_close = None
        self.h1_pending = []
        self.h1_buffer = []
        self.m5_buffer = []
        self.h1_highs = []
        self.h1_lows = []
        self.m5_high = None
        self.m5_low = None
        self.zones = []
        self.long_invalidations = []
        self.short_invalidations = []
        self.wave = None
        self.candidates = []
        self.candidate_lows = np.array([], dtype=float)
        self.candidate_highs = np.array([], dtype=float)
        self.candidate_available = np.array([], dtype=object)
        self.candidate_live = np.array([], dtype=bool)
        # [D6] [D7] [D8] 同一流程在觸區、確認、掛單三階段間推進。
        self.flow = None
        # [X3] [S5] 以實際持倉識別同一筆及確認分批、改單是否生效。
        self.position_key = None
        self.entry_price = None
        self.initial_stop = None
        self.first_target = None
        self.partial_request_lots = None
        self.partial_before_lots = None
        self.partial_after_lots = None
        self.partial_done = False
        self.breakeven_done = False
        self.position_stop_seen = None
        self.position_lots_seen = None

    def collect_bars(self, ctx, timeframe, last_close):
        # [D1] [F2] 僅請求規定的最小窗口；先轉 NumPy，再處理新收盤資料。
        frame = ctx.bars(timeframe, self.need)
        if len(frame) == 0:
            return []
        closes = frame["close_time"].to_numpy()
        if last_close is None:
            indices = np.arange(len(closes))
        else:
            indices = np.flatnonzero(closes > last_close)
        if len(indices) == 0:
            return []
        starts = frame["open_time"].to_numpy()
        fields = ("open", "high", "low", "close")
        columns = [f"{side}_{field}" for side in ("bid", "ask") for field in fields]
        quotes = frame[columns].to_numpy(dtype=float).reshape(len(frame), 2, -1)
        mid = (quotes[:, 0] + quotes[:, 1]) / 2
        result = []
        for index in indices:
            open_px, high, low, close = mid[index]
            bid_close = float(quotes[index, 0, -1])
            ask_close = float(quotes[index, 1, -1])
            result.append({
                "open_time": starts[index], "close_time": closes[index],
                "open_px": float(open_px), "high": float(high), "low": float(low),
                "close": float(close), "bid_close": bid_close, "ask_close": ask_close,
                "high_r": ctx.round_price(high), "low_r": ctx.round_price(low),
                "close_r": ctx.round_price(close),
                "bid_close_r": ctx.round_price(bid_close),
                "ask_close_r": ctx.round_price(ask_close),
            })
        return result

    def prices_snapshot(self, ctx, prefix, values):
        # [D1] 僅記錄原值與平台取整值；此字典從不作為判斷輸入。
        snapshot = {}
        for name, value in values.items():
            if value is not None:
                snapshot[prefix + name] = float(value)
                snapshot[prefix + name + "_r"] = ctx.round_price(value)
        return snapshot

    def bars_snapshot(self, buffer, prefix):
        # [D1] 保存事件當根及前一根實際使用的報價，而非日後回看重建。
        snapshot = {}
        for suffix, bar in (("", buffer[-1]), ("_prev", buffer[-2])):
            snapshot[prefix + "time" + suffix] = str(bar["close_time"])
            for name in ("high", "low", "close", "bid_close", "ask_close"):
                snapshot[prefix + name + suffix] = bar[name]
                snapshot[prefix + name + suffix + "_r"] = bar[name + "_r"]
        return snapshot

    def confirm_swing(self, buffer):
        # [D2] 每新增一根只確認唯一一個右側窗口剛齊的候選。
        span = self.params["swing_span"]
        width = span * 2 + 1
        if len(buffer) < width:
            return None
        window = buffer[-width:]
        candidate = window[span]
        others = window[:span] + window[span + 1:]
        high = all(candidate["high_r"] > bar["high_r"] for bar in others)
        low = all(candidate["low_r"] < bar["low_r"] for bar in others)
        if high == low:
            return None
        field = "high" if high else "low"
        evidence = {}
        for index, bar in enumerate(window):
            for name in ("high", "low"):
                key = f"window_{index}_{name}"
                evidence[key] = bar[name]
                evidence[key + "_r"] = bar[name + "_r"]
        return {
            "kind": field, "price": candidate[field], "price_r": candidate[field + "_r"],
            "open_time": candidate["open_time"], "close_time": candidate["close_time"],
            "confirmed": buffer[-1]["close_time"], "evidence": evidence,
            "opposite": None,
        }

    def new_fvg(self, buffer, prefix):
        # [D3] [D5] 不補登首次判定以前已經形成的任何週期區域。
        if len(buffer) < self.params["fvg_bars"]:
            return None
        a = buffer[-self.params["fvg_bars"]]
        c = buffer[-1]
        if c["close_time"] < self.first_time:
            return None
        if a["high_r"] < c["low_r"]:
            direction, lower, upper = "long", a["high"], c["low"]
            lower_r, upper_r = a["high_r"], c["low_r"]
        elif c["high_r"] < a["low_r"]:
            direction, lower, upper = "short", c["high"], a["low"]
            lower_r, upper_r = c["high_r"], a["low_r"]
        else:
            return None
        evidence = self.bars_snapshot(buffer, prefix + "c_")
        evidence[prefix + "a_time"] = str(a["open_time"])
        for name in ("high", "low"):
            evidence[prefix + "a_" + name] = a[name]
            evidence[prefix + "a_" + name + "_r"] = a[name + "_r"]
        evidence[prefix + "lower"] = lower
        evidence[prefix + "lower_r"] = lower_r
        evidence[prefix + "upper"] = upper
        evidence[prefix + "upper_r"] = upper_r
        return {
            "direction": direction, "a_time": a["open_time"], "close_time": c["close_time"],
            "lower": lower, "upper": upper, "lower_r": lower_r, "upper_r": upper_r,
            "valid": True, "consumed": False, "evidence": evidence,
            "candidate_version": None, "candidate_index": None,
        }

    def advance_h1(self, ctx, bar):
        # [D1] [D2] [D9] 同時收盤時先更新 H1，端點按候選時間自然順序登記。
        self.last_h1_close = bar["close_time"]
        self.h1_buffer.append(bar)
        if len(self.h1_buffer) > self.need:
            self.h1_buffer.pop(0)
        swing = self.confirm_swing(self.h1_buffer)
        if swing is not None:
            same = self.h1_highs if swing["kind"] == "high" else self.h1_lows
            other = self.h1_lows if swing["kind"] == "high" else self.h1_highs
            if other:
                point = other[-1]
                # [D4] 凍結此候選之前的最後異類點，不需要保存整串歷史。
                swing["opposite"] = {name: point[name] for name in (
                    "price", "price_r", "open_time", "close_time", "confirmed", "evidence"
                )}
            same.append(swing)
            if len(same) > self.params["trend_swings"]:
                same.pop(0)
        zone = self.new_fvg(self.h1_buffer, "parent_")
        if zone is not None:
            zone_id = len(self.zones)
            self.zones.append(zone)
            if zone["direction"] == "long":
                heap_add(self.long_invalidations, (-zone["lower_r"], zone_id))
            else:
                heap_add(self.short_invalidations, (zone["upper_r"], zone_id))
        if swing is not None:
            self.update_wave(ctx, bar["close_time"])

    def update_wave(self, ctx, available_at):
        # [D4] 方向取最近兩高、兩低；等價與混合方向均不成立。
        # [F1] 多頭僅使用折價區，空頭僅使用溢價區。
        # [F2] 兩類點的個數及前置異類端點均不可省略。
        wave = None
        if (len(self.h1_highs) == self.params["trend_swings"]
                and len(self.h1_lows) == self.params["trend_swings"]):
            high_prev, high = self.h1_highs
            low_prev, low = self.h1_lows
            rising = high["price_r"] > high_prev["price_r"] and low["price_r"] > low_prev["price_r"]
            falling = high["price_r"] < high_prev["price_r"] and low["price_r"] < low_prev["price_r"]
            direction = "long" if rising else "short" if falling else None
            if direction is not None:
                h = high if rising else low["opposite"]
                l = high["opposite"] if rising else low
                if h is not None and l is not None and h["price_r"] > l["price_r"]:
                    midpoint = l["price"] + self.params["fib_ratio"] * (h["price"] - l["price"])
                    start = l if rising else h
                    end = h if rising else l
                    evidence = self.prices_snapshot(ctx, "wave_", {
                        "high": high["price"], "high_prev": high_prev["price"],
                        "low": low["price"], "low_prev": low_prev["price"],
                        "H": h["price"], "L": l["price"], "midpoint": midpoint,
                    })
                    for name, point in (("high", high), ("high_prev", high_prev),
                                        ("low", low), ("low_prev", low_prev), ("H", h), ("L", l)):
                        evidence[f"wave_{name}_time"] = str(point["open_time"])
                        evidence[f"wave_{name}_confirmed"] = str(point["confirmed"])
                        evidence.update({f"wave_{name}_{key}": value
                                         for key, value in point["evidence"].items()})
                    wave = {
                        "direction": direction, "H": h["price"], "L": l["price"],
                        "H_r": h["price_r"], "L_r": l["price_r"],
                        "midpoint": midpoint, "midpoint_r": ctx.round_price(midpoint),
                        "start": start["open_time"], "end": end["close_time"],
                        "version": (direction, start["open_time"], end["open_time"]),
                        "evidence": evidence,
                    }
        old_version = None if self.wave is None else self.wave["version"]
        new_version = None if wave is None else wave["version"]
        self.wave = wave
        if old_version == new_version:
            return
        # [D4] [D5] 僅波段版本改變時查該段的區域，不在每根 M5 重掃歷史。
        for zone in self.candidates:
            zone["candidate_version"] = None
            zone["candidate_index"] = None
        candidates = []
        if wave is not None:
            left, right = 0, len(self.zones)
            while left < right:
                middle = (left + right) // 2
                if self.zones[middle]["close_time"] < wave["start"]:
                    left = middle + 1
                else:
                    right = middle
            for index in range(left, len(self.zones)):
                zone = self.zones[index]
                if zone["close_time"] > wave["end"]:
                    break
                if (not zone["valid"] or zone["consumed"]
                        or zone["direction"] != wave["direction"] or zone["a_time"] < wave["start"]):
                    continue
                if wave["direction"] == "long":
                    qualified = zone["lower_r"] >= wave["L_r"] and zone["upper_r"] <= wave["midpoint_r"]
                else:
                    qualified = zone["lower_r"] >= wave["midpoint_r"] and zone["upper_r"] <= wave["H_r"]
                if qualified:
                    zone["candidate_version"] = new_version
                    zone["candidate_index"] = len(candidates)
                    candidates.append(zone)
        self.candidates = candidates
        self.candidate_lows = np.array([zone["lower_r"] for zone in candidates], dtype=float)
        self.candidate_highs = np.array([zone["upper_r"] for zone in candidates], dtype=float)
        self.candidate_available = np.array([available_at for zone in candidates], dtype=object)
        self.candidate_live = np.ones(len(candidates), dtype=bool)

    def invalidate_zones(self, bar):
        # [D5] 價格嚴格穿越才永久失效；堆只處理本次新失效的區域。
        for heap, direction in ((self.long_invalidations, "long"), (self.short_invalidations, "short")):
            while heap:
                boundary = -heap[0][0] if direction == "long" else heap[0][0]
                crossed = bar["close_r"] < boundary if direction == "long" else bar["close_r"] > boundary
                if not crossed:
                    break
                threshold, zone_id = heap_take(heap)
                zone = self.zones[zone_id]
                if zone["close_time"] < bar["close_time"]:
                    zone["valid"] = False
                    if self.wave is not None and zone["candidate_version"] == self.wave["version"]:
                        self.candidate_live[zone["candidate_index"]] = False

    def advance_m5(self, bar):
        # [D2] [D3] [D5] [D9] 窗口持續推進，持倉及掛單期間也更新。
        self.last_m5_close = bar["close_time"]
        self.m5_buffer.append(bar)
        if len(self.m5_buffer) > self.need:
            self.m5_buffer.pop(0)
        swing = self.confirm_swing(self.m5_buffer)
        if swing is not None:
            if swing["kind"] == "high":
                self.m5_high = swing
            else:
                self.m5_low = swing
        child = self.new_fvg(self.m5_buffer, "child_")
        self.invalidate_zones(bar)
        return child

    def flow_valid(self):
        # [D6] [D8] 等待及掛單僅依父區域、方向與波段版本終止。
        return (self.wave is not None and self.flow["parent"]["valid"]
                and self.flow["version"] == self.wave["version"])

    def start_touch(self, bar):
        # [D6] [F2] 已有參考擺動才啟動；候選必須在本根開盤時已取得資格。
        if self.wave is None or len(self.candidates) == 0:
            return
        reference = self.m5_high if self.wave["direction"] == "long" else self.m5_low
        if reference is None or len(self.m5_buffer) < self.need or len(self.h1_buffer) < self.need:
            return
        touched = np.flatnonzero(
            self.candidate_live & (self.candidate_available <= bar["open_time"])
            & (bar["low_r"] <= self.candidate_highs) & (bar["high_r"] >= self.candidate_lows)
        )
        if len(touched) == 0:
            return
        # [D6] 登記順序即 c 收盤順序，最後一個是同根觸及的最新區域。
        parent = self.candidates[int(touched[-1])]
        evidence = dict(self.wave["evidence"])
        evidence.update(parent["evidence"])
        evidence.update(self.bars_snapshot(self.m5_buffer, "touch_"))
        evidence["parent_available_at"] = str(self.candidate_available[int(touched[-1])])
        evidence["wave_start"] = str(self.wave["start"])
        evidence["wave_end"] = str(self.wave["end"])
        evidence["touch_reference"] = reference["price"]
        evidence["touch_reference_r"] = reference["price_r"]
        evidence["touch_reference_time"] = str(reference["open_time"])
        evidence["touch_reference_confirmed"] = str(reference["confirmed"])
        evidence.update({"touch_reference_" + key: value for key, value in reference["evidence"].items()})
        self.flow = {
            "parent": parent, "direction": self.wave["direction"], "version": self.wave["version"],
            "H": self.wave["H"], "L": self.wave["L"], "touch_time": bar["close_time"],
            "reference": reference["price"], "reference_r": reference["price_r"],
            "choch_time": None, "submitted": False, "evidence": evidence,
        }

    def process_flow(self, ctx, bar, child):
        # [E1] 只有先觸父區域，後 CHoCH，再有新子區域才可提交。
        flow = self.flow
        if bar["close_time"] <= flow["touch_time"]:
            return None
        if flow["choch_time"] is None:
            previous = self.m5_buffer[-2]
            # [D7] [E2] [E3] 固定觸區參考，嚴格突破及含相等的前根條件。
            if flow["direction"] == "long":
                # [E3] 做多收盤嚴格突破觸區時固定的前高。
                crossed = previous["close_r"] <= flow["reference_r"] < bar["close_r"]
            else:
                # [E2] 做空收盤嚴格跌破觸區時固定的前低。
                crossed = previous["close_r"] >= flow["reference_r"] > bar["close_r"]
            if not crossed:
                return None
            flow["choch_time"] = bar["close_time"]
            flow["evidence"].update(self.bars_snapshot(self.m5_buffer, "choch_"))
            flow["evidence"]["choch_reference"] = flow["reference"]
            flow["evidence"]["choch_reference_r"] = flow["reference_r"]
            flow["evidence"]["choch_reference_prev"] = flow["reference"]
            flow["evidence"]["choch_reference_prev_r"] = flow["reference_r"]
        # [D7] 子區域只作時序關聯，不增加區間包含條件。
        if (child is None or child["direction"] != flow["direction"]
                or child["a_time"] < flow["touch_time"] or child["close_time"] < flow["choch_time"]):
            return None
        p = self.params
        # [S3] 緩衝及最小距離合併為原值公式，掛單後不重算初始止損。
        if flow["direction"] == "long":
            # [E5] 全寬度均掛上界。
            # [S2] 止損在下界外，並按最小止損距離擴展。
            entry = child["upper"]
            boundary_stop = child["lower"] - p["stop_buffer"] * self.point
            distance_stop = entry - p["min_stop"] * self.point
            stop = min(boundary_stop, distance_stop)
            target = flow["H"]                                      # [X4] 固定觸區時的前高原值。
            quote = bar["ask_close"]
            entry_r, stop_r, target_r = (ctx.round_price(value) for value in (entry, stop, target))
            admissible = stop_r < entry_r < bar["ask_close_r"] and target_r > entry_r
        else:
            # [E4] 全寬度均掛下界。
            # [S1] 止損在上界外。
            entry = child["lower"]
            boundary_stop = child["upper"] + p["stop_buffer"] * self.point
            distance_stop = entry + p["min_stop"] * self.point
            stop = max(boundary_stop, distance_stop)
            target = flow["L"]                                      # [X2] 前低目標具體採 X4。
            quote = bar["bid_close"]
            entry_r, stop_r, target_r = (ctx.round_price(value) for value in (entry, stop, target))
            admissible = stop_r > entry_r > bar["bid_close_r"] and target_r < entry_r
        if not admissible:                                          # [D8] 跳過，等下一個新 FVG。
            return None
        snapshot = dict(flow["evidence"])
        snapshot.update({"submit_current_" + name: value
                         for name, value in self.wave["evidence"].items()})
        snapshot.update(child["evidence"])
        snapshot.update(self.bars_snapshot(self.m5_buffer, "submit_"))
        snapshot.update(self.prices_snapshot(ctx, "submit_", {
            "entry": entry, "stop": stop, "target": target, "quote": quote,
            "boundary_stop": boundary_stop, "distance_stop": distance_stop,
        }))
        snapshot["size_factor"] = p["size_factor"]
        # [D8] [E6] 發出即消耗，不依後續成交、拒單或撤單恢復資格。
        flow["submitted"] = True
        flow["parent"]["consumed"] = True
        self.candidate_live[flow["parent"]["candidate_index"]] = False
        # [E6] 在子區域 c 收盤提交，附帶初始止損及固定最終止盈。
        # [P1] 不按方向、止損距離、成交盈虧調整比例；不設掛單到期。
        return PlaceOrder("limit", flow["direction"], entry, stop, target=target,
                          size_factor=p["size_factor"], indicators=snapshot)

    def exit_snapshot(self, ctx, previous_stop, previous_lots):
        # [X3] [S5] 僅在發平倉指令時製作快照，保留實際判斷及分批確認數字。
        position = ctx.position
        quote_field = "bid_close" if position.direction == "long" else "ask_close"
        snapshot = self.bars_snapshot(self.m5_buffer, "exit_")
        snapshot.update(self.prices_snapshot(ctx, "exit_", {
            "quote": self.m5_buffer[-1][quote_field],
            "quote_prev": self.m5_buffer[-2][quote_field],
            "entry": self.entry_price, "entry_prev": self.entry_price,
            "initial_stop": self.initial_stop, "initial_stop_prev": self.initial_stop,
            "first_target": self.first_target, "first_target_prev": self.first_target,
            "stop": position.stop, "stop_prev": previous_stop,
            "final_target": position.target, "final_target_prev": position.target,
        }))
        snapshot["lots"] = position.lots
        snapshot["lots_prev"] = previous_lots
        snapshot["partial_request_lots"] = self.partial_request_lots
        snapshot["partial_before_lots"] = self.partial_before_lots
        snapshot["partial_after_lots"] = self.partial_after_lots
        snapshot["partial_done"] = self.partial_done
        return snapshot

    def manage_position(self, ctx):
        position = ctx.position
        key = (position.entry_time, position.direction)
        if key != self.position_key:
            # [X1] [X3] 實際成交後固定開倉價、S3 初始止損及首個目標。
            self.position_key = key
            self.entry_price = position.entry_price
            self.initial_stop = position.stop
            risk = abs(self.entry_price - self.initial_stop)
            direction = 1 if position.direction == "long" else -1
            self.first_target = self.entry_price + direction * self.params["first_rr"] * risk
            self.partial_request_lots = None
            self.partial_before_lots = None
            self.partial_after_lots = None
            self.partial_done = False
            self.breakeven_done = False
            self.position_stop_seen = position.stop
            self.position_lots_seen = position.lots
        previous_stop = self.position_stop_seen
        previous_lots = self.position_lots_seen
        self.position_stop_seen = position.stop
        self.position_lots_seen = position.lots
        self.flow = None                                             # [D8] 成交後清除入場等待。
        if self.partial_request_lots is not None and position.lots < self.partial_request_lots:
            self.partial_done = True                                 # [X3] [S5] 觀察同筆手數實減。
            self.partial_before_lots = self.partial_request_lots
            self.partial_after_lots = position.lots
            self.partial_request_lots = None
        if self.breakeven_done:
            return None                                              # [S5] 保本完成後不再移動。
        bar = self.m5_buffer[-1]
        long_position = position.direction == "long"
        quote_field = "bid_close" if long_position else "ask_close"  # [D1]
        quote_r = bar[quote_field + "_r"]
        if self.partial_done:
            # [S4] [S5] 已改到開倉價才確認完成；只保本一次並保留原止盈。
            entry_r = ctx.round_price(self.entry_price)
            stop_r = ctx.round_price(position.stop)
            effective = stop_r >= entry_r if long_position else stop_r <= entry_r
            if effective:
                self.breakeven_done = True
                return None
            favorable = quote_r > entry_r if long_position else quote_r < entry_r
            if favorable:
                return Modify(stop=self.entry_price)
            snapshot = self.exit_snapshot(ctx, previous_stop, previous_lots)
            return Close("S5：分批後報價未越過保本價，市價平餘倉", indicators=snapshot)
        # [X1] [X3] 只看本次收盤，不追認高低價；等於目標即可觸發。
        target_r = ctx.round_price(self.first_target)
        reached = quote_r >= target_r if long_position else quote_r <= target_r
        if not reached:
            return None
        volume_n, volume_d = decimal_fraction(position.lots)
        fraction_n, fraction_d = decimal_fraction(self.params["partial_fraction"])
        step_n, step_d = decimal_fraction(self.params["lot_step"])
        minimum_n, minimum_d = decimal_fraction(self.params["min_lot"])
        steps = volume_n * fraction_n * step_d // (volume_d * fraction_d * step_n)
        close_n = steps * step_n
        snapshot = self.exit_snapshot(ctx, previous_stop, previous_lots)
        snapshot["lot_step"] = self.params["lot_step"]
        snapshot["min_lot"] = self.params["min_lot"]
        snapshot["partial_fraction"] = self.params["partial_fraction"]
        snapshot["partial_steps"] = steps
        snapshot["estimated_partial_lots"] = close_n / step_d
        if close_n * minimum_d < minimum_n * step_d:
            return Close("X3：預計分批手數不足最小手，市價全平", indicators=snapshot)
        self.partial_request_lots = position.lots
        return Close("X3：首個風險倍數目標分批", indicators=snapshot,
                     fraction=self.params["partial_fraction"])

    def on_bar(self, ctx):
        # [D1] 唯一允許的品種與判定週期；不宣告可調優週期。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M5":
            raise ValueError("本規則單只適用 EURUSD、M5 判定")
        if self.first_time is None:
            self.first_time = ctx.now
        m5_new = self.collect_bars(ctx, "M5", self.last_m5_close)
        if not m5_new:
            return None
        # [D1] [D9] H1 僅在進入新小時時取窗口；不重算同一根 H1。
        bucket = ctx.now.floor("h")
        if bucket != self.hour_bucket:
            self.h1_pending.extend(self.collect_bars(ctx, "H1", self.last_h1_close))
            self.hour_bucket = bucket
        cursor = 0
        child = None
        for bar in m5_new:
            while cursor < len(self.h1_pending) and self.h1_pending[cursor]["close_time"] <= bar["close_time"]:
                self.advance_h1(ctx, self.h1_pending[cursor])
                cursor += 1
            child = self.advance_m5(bar)
            # [D5] 初始化的舊 M5 只填緩衝；不追認歷史觸區或發歷史指令。
        self.h1_pending = self.h1_pending[cursor:]
        bar = self.m5_buffer[-1]
        if len(self.m5_buffer) < 2:
            return None                                              # [F2]
        # [D9] [X4] 先持倉管理；止損/最終止盈已平倉時不發本筆管理。
        if ctx.position is not None:
            return self.manage_position(ctx)
        self.position_key = None
        self.partial_request_lots = None
        self.partial_before_lots = None
        self.partial_after_lots = None
        self.partial_done = False
        self.breakeven_done = False
        self.position_stop_seen = None
        self.position_lots_seen = None
        if ctx.order is not None:
            # [D8] 持有掛單時不啟動其他流程；不設鐘點、根數到期。
            if self.flow is not None and not self.flow_valid():
                return CancelOrder("D8：父區域失效或 H1 方向／波段版本改變")
            return None
        if self.flow is not None and self.flow["submitted"]:
            self.flow = None                                         # [D8] 拒單、撤單、已結束成交不重試父區。
        if self.flow is not None and not self.flow_valid():
            self.flow = None                                         # [D6] 離開區間本身不終止。
        if self.flow is not None:
            return self.process_flow(ctx, bar, child)
        self.start_touch(bar)                                        # [D6] 本根觸區不能本根確認 CHoCH。
        return None
