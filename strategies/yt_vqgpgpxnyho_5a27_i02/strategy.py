"""H4 清掃後分型突破；交易判準僅來自同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import CancelOrder, Modify, PlaceOrder


DEFAULTS = {
    "fractal_span": 1,
    "bos_confirmations": 2,
    "retracement": 0.5,
    "trend_min_swings": 2,
    "daily_pool_size": 2,
    "minimum_reward_r": 2.0,
    "reward_r": 2.0,
    "entry_buffer": 0.1,
    "stop_buffer": 0.1,
    "risk_percent": 2.0,
    "size_factor": 1.0,
    "h4_seed": 600,
    "daily_seed": 400,
}

# [D1] [E5] [S2] 基本信息規定的價格單位，並非額外策略參數。
POINT_PRICE = float("0.0001")


class RangeBook:
    """增量區間樹：極值、已確認候選及最早低價清掃時間。"""

    def __init__(self):
        self.capacity = 1
        self.leaves = []
        self.nodes = {}

    def empty(self):
        return {"high": None, "low": None, "fh": None, "fl": None,
                "low_taken": None}

    def merge(self, left, right):
        result = self.empty()
        # [D4] [D5] [D7] 價格鍵已由 ctx.round_price 取整；同價取最後一根。
        for key in ("high", "low", "fh", "fl"):
            a, b = left[key], right[key]
            if a is None:
                result[key] = b
            elif b is None or a[:2] >= b[:2]:
                result[key] = a
            else:
                result[key] = b
        a, b = left["low_taken"], right["low_taken"]
        result["low_taken"] = b if a is None else a if b is None else min(a, b)
        return result

    def refresh(self, index):
        node = self.capacity + index
        self.nodes[node] = self.leaves[index]
        node //= 2
        while node:
            self.nodes[node] = self.merge(
                self.nodes.get(node * 2, self.empty()),
                self.nodes.get(node * 2 + 1, self.empty()),
            )
            node //= 2

    def append(self, bar):
        index = bar["index"]
        leaf = self.empty()
        leaf["high"] = (bar["high_r"], index, bar)
        leaf["low"] = (-bar["low_r"], index, bar)
        self.leaves.append(leaf)
        if len(self.leaves) > self.capacity:
            # 容量倍增只在邊界重建，總成本為線性，非逐根重掃歷史。
            self.capacity *= 2
            self.nodes = {self.capacity + i: value
                          for i, value in enumerate(self.leaves)}
            for node in range(self.capacity - 1, 0, -1):
                self.nodes[node] = self.merge(
                    self.nodes.get(node * 2, self.empty()),
                    self.nodes.get(node * 2 + 1, self.empty()),
                )
        else:
            self.refresh(index)

    def register(self, fractal):
        # [D7] 僅相應顏色的中心根進入最終流動性候選樹。
        bar = fractal["bar"]
        index = fractal["index"]
        if fractal["side"] == 1 and bar["close_r"] > bar["open_r"]:
            self.leaves[index]["fh"] = (fractal["price_r"], index, fractal)
            self.refresh(index)
        elif fractal["side"] == -1 and bar["close_r"] < bar["open_r"]:
            self.leaves[index]["fl"] = (-fractal["price_r"], index, fractal)
            self.refresh(index)

    def mark_low(self, fractal):
        # [D4] [D9] 保存首次取走時間，查詢可分辨清掃前與當根才被取走。
        self.leaves[fractal["index"]]["low_taken"] = fractal["taken_time"]
        self.refresh(fractal["index"])

    def interval(self, first, end):
        left, right = first + self.capacity, end + self.capacity
        result = self.empty()
        while left < right:
            if left % 2:
                result = self.merge(result, self.nodes.get(left, self.empty()))
                left += 1
            if right % 2:
                right -= 1
                result = self.merge(result, self.nodes.get(right, self.empty()))
            left //= 2
            right //= 2
        return result


class Structure:
    """各週期獨立的分型、一次性 BOS 及未清掃流動性狀態。"""

    def __init__(self, timeframe, span, confirmations):
        self.timeframe = timeframe
        self.span = span
        self.confirmations = confirmations
        self.history = []
        self.book = RangeBook()
        self.latest_high = None
        self.latest_low = None
        self.low_fractals = []
        self.active_highs = []
        self.active_lows = []
        self.last_direction = 0
        self.event_count = 0
        self.events = []
        self.last_close_time = None

    def direction(self):
        # [D3] [D4] 反向首個事件後即未定，直至再次達到連續確認數。
        return self.last_direction if self.event_count >= self.confirmations else 0

    def confirm(self, ctx, side, center, current):
        # [D2] 分別保留中心及確認時間，同根容許兩側分型。
        field = "high" if side == 1 else "low"
        previous = self.latest_high if side == 1 else self.latest_low
        fractal = {
            "timeframe": self.timeframe, "side": side,
            "index": center["index"], "bar": center,
            "price": center[field], "price_r": center[field + "_r"],
            "center_time": center["open_time"],
            "confirmed_time": current["close_time"],
            "left": self.history[center["index"] - self.span:center["index"]],
            "right": self.history[center["index"] + 1:current["index"] + 1],
            "taken_time": None, "broken": False, "previous": previous,
            "ordinal": None, "run_start": None,
        }
        if side == 1:
            self.latest_high = fractal
            self.active_highs.append(fractal)
        else:
            # [D9] 價格遞增的最長連續後綴以首個分型的序號增量保存。
            ordinal = len(self.low_fractals)
            fractal["ordinal"] = ordinal
            fractal["run_start"] = (
                previous["run_start"] if previous is not None
                and previous["price_r"] < fractal["price_r"] else ordinal
            )
            self.latest_low = fractal
            self.low_fractals.append(fractal)
            self.active_lows.append(fractal)
        self.book.register(fractal)
        return fractal

    def advance(self, ctx, bar):
        # [D10] 每根只推進一次，歷史極值以區間樹查詢。
        old_high, old_low = self.latest_high, self.latest_low
        bar["index"] = len(self.history)
        self.history.append(bar)
        self.last_close_time = bar["close_time"]
        self.book.append(bar)

        # [D7] [D8] 單調棧各分型只入棧、出棧一次；嚴格越價才取走。
        while self.active_highs and bar["high_r"] > self.active_highs[-1]["price_r"]:
            fractal = self.active_highs.pop()
            fractal["taken_time"] = bar["close_time"]
        while self.active_lows and bar["low_r"] < self.active_lows[-1]["price_r"]:
            fractal = self.active_lows.pop()
            fractal["taken_time"] = bar["close_time"]
            self.book.mark_low(fractal)

        new_high, new_low = None, None
        center_index = bar["index"] - self.span
        if center_index >= self.span:
            # [D2] 只檢查此次剛獲得完整右側的中心，窗口為固定分型寬度。
            center = self.history[center_index]
            neighbors = (self.history[i] for i in range(
                center_index - self.span, bar["index"] + 1) if i != center_index)
            neighbors = tuple(neighbors)
            if all(center["high_r"] > other["high_r"] for other in neighbors):
                new_high = self.confirm(ctx, 1, center, bar)
            if all(center["low_r"] < other["low_r"] for other in neighbors):
                new_low = self.confirm(ctx, -1, center, bar)

        event = None
        if len(self.history) >= 2:
            prev = self.history[-2]
            high, low = self.latest_high, self.latest_low
            # [D3] 同一關卡只觸發一次，當根及前根收盤比較同一關卡。
            up = (high is not None and not high["broken"]
                  and bar["close_r"] > high["price_r"]
                  and prev["close_r"] <= high["price_r"])
            down = (low is not None and not low["broken"]
                    and bar["close_r"] < low["price_r"]
                    and prev["close_r"] >= low["price_r"])
            if up:
                high["broken"] = True
            if down:
                low["broken"] = True
            direction = 0
            if up and down:
                direction = (1 if bar["close_r"] > prev["close_r"] else
                             -1 if bar["close_r"] < prev["close_r"] else 0)
            elif up:
                direction = 1
            elif down:
                direction = -1
            if direction:
                # [D3] 事件當根新確認的反向分型不得充當脈衝起點。
                start = old_low if direction == 1 else old_high
                if start is not None and start["confirmed_time"] >= bar["close_time"]:
                    start = None
                event = {"direction": direction, "bar": bar, "prev": prev,
                         "time": bar["close_time"],
                         "level": high if direction == 1 else low, "start": start}
                self.event_count = self.event_count + 1 if direction == self.last_direction else 1
                self.last_direction = direction
                self.events.append(event)
                self.events = self.events[-self.confirmations:]
        return event, new_high, new_low


class Strategy:
    title = "H4 最終流動性清掃／月度開盤價清掃後分型突破"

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
            p[name] = int(value) if isinstance(default, int) else float(value)
        # [X1] 最低風報比；[P1] risk_percent 由平台基礎倉位設定使用。
        if p["reward_r"] < p["minimum_reward_r"]:
            raise ValueError("reward_r 不得低於 minimum_reward_r")
        self.params = p
        self.h4 = Structure("H4", p["fractal_span"], p["bos_confirmations"])
        self.daily = Structure("D1", p["fractal_span"], p["bos_confirmations"])
        self.weekly = Structure("W1", p["fractal_span"], p["bos_confirmations"])
        self.initialized = False
        self.week_group = None
        self.first_week = True
        self.month_key = None
        self.month_opens = {}
        self.daily_impulse = None
        self.impulse = None
        self.impulse_number = 0
        self.pending = None
        self.used_liquidity = set()
        self.used_monthly = set()
        self.order_background = None
        self.position_time = None
        self.breakeven_seen = False
        self.breakeven_requested = False
        self.breakeven_done = False

    def collect(self, ctx, timeframe, count, last_time):
        # [D1] [D10] 僅 ctx 提供的已收盤數據，欄位一次轉為 NumPy。
        frame = ctx.bars(timeframe, count)
        if len(frame) == 0:
            return []
        starts = frame["open_time"].dt.tz_convert("UTC").to_numpy()
        ends = frame["close_time"].dt.tz_convert("UTC").to_numpy()
        quotes = {side + "_" + field: frame[side + "_" + field].to_numpy()
                  for side in ("bid", "ask") for field in ("open", "high", "low", "close")}
        mids = {field: (quotes["bid_" + field] + quotes["ask_" + field]) / 2
                for field in ("open", "high", "low", "close")}
        result = []
        for i in range(len(ends)):
            if (last_time is not None and ends[i] <= last_time) or ends[i] > ctx.now:
                continue
            bar = {"open_time": starts[i], "close_time": ends[i], "index": None}
            for name, values in mids.items():
                bar[name] = float(values[i])
                bar[name + "_r"] = ctx.round_price(bar[name])
            for name, values in quotes.items():
                bar[name] = float(values[i])
                bar[name + "_r"] = ctx.round_price(bar[name])
            result.append(bar)
        return result

    def midpoint(self, ctx, start, end):
        # [D6] 日線及 H4 使用相同區間中線算法，保存原值。
        lower, upper = (start, end) if ctx.round_price(start) <= ctx.round_price(end) else (end, start)
        return lower + (upper - lower) * self.params["retracement"]

    def finish_week(self, ctx, visible_time):
        # [D4] 週界及成分的收盤時間都已可見時，才提交合成週線。
        group = self.week_group
        if group is None or group["close_time"] > visible_time:
            return
        self.week_group = None
        if self.first_week:
            self.first_week = False
            return
        self.weekly.advance(ctx, group)

    def advance_daily(self, ctx, bar):
        # [D4] 以 D1 開盤的 UTC 日期分組，週一為零。
        stamp = bar["open_time"]
        week_start = stamp.normalize() - np.timedelta64(stamp.weekday(), "D")
        if self.week_group is not None and self.week_group["open_time"] != week_start:
            self.finish_week(ctx, bar["close_time"])
        if self.week_group is None:
            group = {"open_time": week_start,
                     "close_time": max(week_start + np.timedelta64(1, "W"), bar["close_time"]),
                     "index": None}
            for field in ("open", "high", "low", "close"):
                group[field] = bar[field]
                group[field + "_r"] = bar[field + "_r"]
            self.week_group = group
        else:
            group = self.week_group
            if bar["high_r"] >= group["high_r"]:
                group["high"], group["high_r"] = bar["high"], bar["high_r"]
            if bar["low_r"] <= group["low_r"]:
                group["low"], group["low_r"] = bar["low"], bar["low_r"]
            group["close"], group["close_r"] = bar["close"], bar["close_r"]
            group["close_time"] = max(group["close_time"], bar["close_time"])
        event, new_high, new_low = self.daily.advance(ctx, bar)
        if event is not None:
            # [D4] 每個日線事件固定一次區間；缺少事前起點則脈衝未定。
            self.daily_impulse = None
            start = event["start"]
            if start is not None:
                field = "high" if event["direction"] == 1 else "low"
                extreme = self.daily.book.interval(start["index"], bar["index"] + 1)[field][2]
                endpoint = extreme[field]
                self.daily_impulse = {
                    "direction": event["direction"], "start": start, "end": endpoint,
                    "end_bar": extreme, "mid": self.midpoint(ctx, start["price"], endpoint),
                    "event": event,
                }

    def update_month(self, bar):
        # [D9] 初始月份不可用；觀察到換月後，首根收盤才登記月開。
        stamp = bar["open_time"]
        key = (stamp.year, stamp.month)
        if self.month_key is not None and key != self.month_key:
            self.month_opens[key] = {"price": bar["open"], "price_r": bar["open_r"],
                                     "bar": bar}
        self.month_key = key

    def make_impulse(self, ctx, event, bar):
        # [D5] 首次確認及空閒時的同向新確認，都取最近一組連續事件。
        if event is None or self.h4.event_count < self.params["bos_confirmations"]:
            return
        if self.impulse is not None and event["direction"] != self.impulse["direction"]:
            return
        start = self.h4.events[0]["start"]
        if start is None:
            return
        field = "high" if event["direction"] == 1 else "low"
        extreme = self.h4.book.interval(start["index"], bar["index"] + 1)[field][2]
        endpoint = extreme[field]
        if ctx.round_price(start["price"]) == ctx.round_price(endpoint):
            return
        midpoint = self.midpoint(ctx, start["price"], endpoint)
        midpoint_r = ctx.round_price(midpoint)
        # [D7] 嚴格位於起終點時間之間；同價由區間樹選最後中心。
        key = "fl" if event["direction"] == 1 else "fh"
        selected = self.h4.book.interval(start["index"] + 1, extreme["index"])[key]
        liquidity = None if selected is None else selected[2]
        if liquidity is not None:
            in_zone = (liquidity["price_r"] < midpoint_r if event["direction"] == 1
                       else liquidity["price_r"] > midpoint_r)
            if not in_zone:
                liquidity = None
        self.impulse_number += 1
        self.impulse = {
            "number": self.impulse_number, "direction": event["direction"],
            "start": start, "end": endpoint, "end_r": ctx.round_price(endpoint),
            "end_bar": extreme, "mid": midpoint, "mid_r": midpoint_r,
            "events": tuple(self.h4.events), "liquidity": liquidity,
            "liquidity_usable": liquidity is not None and liquidity["taken_time"] is None,
        }
        # [F3] [F4] 新建立的脈衝也必須通過建立當根的起點有效性檢查。
        self.invalidate_impulse(bar)

    def invalidate_impulse(self, bar):
        if self.impulse is None:
            return False
        start_r = self.impulse["start"]["price_r"]
        invalid = (bar["low_r"] < start_r if self.impulse["direction"] == 1
                   else bar["high_r"] > start_r)
        if invalid:
            # [F3] [F4] [D5] 失效根事件不得計入下一輪方向確認。
            self.impulse = None
            self.pending = None
            self.h4.last_direction = 0
            self.h4.event_count = 0
            self.h4.events = []
        return invalid

    def before_open(self, fractal, bar):
        # [D8] [D9] 當根收盤剛確認的分型不能充當清掃前的關卡。
        while fractal is not None and fractal["confirmed_time"] > bar["open_time"]:
            fractal = fractal["previous"]
        return fractal

    def monthly_sweep(self, ctx, bar, impulse):
        # [D9] 二分定位脈衝起點之後的最長遞增後綴，不逐根重掃序列。
        month = self.month_opens.get(self.month_key)
        latest = self.before_open(self.h4.latest_low, bar)
        if month is None or latest is None:
            return None
        lows = self.h4.low_fractals
        first, end = latest["run_start"], latest["ordinal"] + 1
        left, right = first, end
        while left < right:
            middle = (left + right) // 2
            if lows[middle]["index"] <= impulse["start"]["index"]:
                left = middle + 1
            else:
                right = middle
        first = left
        if end - first < self.params["trend_min_swings"]:
            return None
        initial = lows[first]
        taken = self.h4.book.interval(initial["index"], latest["index"] + 1)["low_taken"]
        if taken is not None and taken < bar["close_time"]:
            return None
        if initial["center_time"] in self.used_monthly:
            return None
        initial_bar = initial["bar"]
        if not (initial["price_r"] > impulse["start"]["price_r"]
                and initial_bar["low_r"] <= month["price_r"] <= initial_bar["high_r"]
                and bar["low_r"] < initial["price_r"]
                and bar["low_r"] <= month["price_r"]
                and bar["close_r"] >= initial["price_r"]
                and bar["close_r"] >= month["price_r"]
                and bar["low_r"] < impulse["mid_r"]):
            return None
        return {"month": month, "month_key": self.month_key,
                "sequence": tuple(lows[first:end]), "first": initial}

    def new_candidate(self, ctx, bar, impulse, untaken_level):
        # [D8] 使用處理當根前保存的未清掃關卡，再核對當根的首次取走。
        direction = impulse["direction"]
        level = impulse["liquidity"]
        final = False
        if (impulse["liquidity_usable"] and level is not None and level is untaken_level
                and level["taken_time"] == bar["close_time"]
                and (level["side"], level["center_time"]) not in self.used_liquidity):
            final = (bar["low_r"] < level["price_r"] <= bar["close_r"] if direction == 1
                     else bar["high_r"] > level["price_r"] >= bar["close_r"])
        monthly = self.monthly_sweep(ctx, bar, impulse) if direction == 1 else None
        if not final and monthly is None:
            return
        choch = self.before_open(
            self.h4.latest_high if direction == 1 else self.h4.latest_low, bar)
        if choch is None or choch["center_time"] <= impulse["end_bar"]["open_time"]:
            return
        # [E2] [E3] [E4] 先保存清掃，僅在指定右側確認根檢查一次。
        self.pending = {"impulse": impulse, "sweep": bar, "choch": choch,
                        "final": final, "monthly": monthly}
        # [E5] 每個來源分型只供一次候選使用，失敗亦不恢復。
        if final:
            self.used_liquidity.add((level["side"], level["center_time"]))
        if monthly is not None:
            self.used_monthly.add(monthly["first"]["center_time"])

    def daily_pool(self):
        # [D4] 最新指定個數，不以更早的未清掃分型替換已清掃者。
        count = self.params["daily_pool_size"]
        pool = self.daily.low_fractals[-count:]
        return (len(pool) == count and all(fractal["taken_time"] is None for fractal in pool)
                and all(pool[i - 1]["price_r"] < pool[i]["price_r"]
                        for i in range(1, len(pool))))

    def background_ok(self, ctx, candidate):
        # [F1] [F2] 確認／送單使用最新已收盤的背景，不要求湊足種子根數。
        if candidate["impulse"]["direction"] == -1:
            return self.weekly.direction() == -1 and (
                self.daily.last_direction == -1 or self.daily_pool())
        daily = self.daily_impulse
        return (self.daily.last_direction == 1 and daily is not None
                and daily["direction"] == 1
                and candidate["sweep"]["low_r"] < ctx.round_price(daily["mid"]))

    def value_snapshot(self, ctx, snapshot, name, value):
        snapshot[name] = float(value)
        snapshot[name + "_r"] = ctx.round_price(value)

    def bar_snapshot(self, snapshot, prefix, bar):
        snapshot[prefix + "open_time"] = bar["open_time"].isoformat()
        snapshot[prefix + "close_time"] = bar["close_time"].isoformat()
        for field in ("open", "high", "low", "close",
                      "bid_high", "bid_low", "bid_close", "ask_high", "ask_low", "ask_close"):
            if field in bar:
                snapshot[prefix + field] = bar[field]
                snapshot[prefix + field + "_r"] = bar[field + "_r"]

    def fractal_snapshot(self, snapshot, prefix, fractal):
        if fractal is None:
            return
        snapshot[prefix + "price"] = fractal["price"]
        snapshot[prefix + "price_r"] = fractal["price_r"]
        snapshot[prefix + "center_time"] = fractal["center_time"].isoformat()
        snapshot[prefix + "confirmed_time"] = fractal["confirmed_time"].isoformat()
        snapshot[prefix + "taken_time"] = (None if fractal["taken_time"] is None
                                           else fractal["taken_time"].isoformat())
        self.bar_snapshot(snapshot, prefix + "center_", fractal["bar"])
        for side in ("left", "right"):
            for i, bar in enumerate(fractal[side]):
                self.bar_snapshot(snapshot, prefix + side + str(i) + "_", bar)

    def event_snapshot(self, snapshot, prefix, event):
        snapshot[prefix + "direction"] = event["direction"]
        self.bar_snapshot(snapshot, prefix, event["bar"])
        self.bar_snapshot(snapshot, prefix + "prev_", event["prev"])
        self.fractal_snapshot(snapshot, prefix + "level_", event["level"])
        self.fractal_snapshot(snapshot, prefix + "start_", event["start"])

    def entry_snapshot(self, ctx, candidate, bar, path, price, stop, risk, target, extreme):
        # 判斷完成後才製作快照；所有記錄都不回流到交易條件。
        impulse = candidate["impulse"]
        snapshot = {"path": path, "impulse_number": impulse["number"],
                    "daily_direction": self.daily.last_direction,
                    "weekly_direction": self.weekly.direction(),
                    "daily_increasing_pool": self.daily_pool()}
        self.bar_snapshot(snapshot, "", bar)
        self.bar_snapshot(snapshot, "prev_", self.h4.history[-2])
        # 同時提供慣用的 *_prev／*_prev_r 鍵供邊界抽樣。
        for field in ("open", "high", "low", "close", "bid_close", "ask_close"):
            snapshot[field + "_prev"] = self.h4.history[-2][field]
            snapshot[field + "_prev_r"] = self.h4.history[-2][field + "_r"]
        self.bar_snapshot(snapshot, "sweep_", candidate["sweep"])
        if candidate["sweep"]["index"]:
            self.bar_snapshot(snapshot, "sweep_prev_",
                              self.h4.history[candidate["sweep"]["index"] - 1])
        self.fractal_snapshot(snapshot, "choch_", candidate["choch"])
        self.fractal_snapshot(snapshot, "liquidity_", impulse["liquidity"])
        self.fractal_snapshot(snapshot, "impulse_start_", impulse["start"])
        self.bar_snapshot(snapshot, "impulse_end_", impulse["end_bar"])
        for name, value in (("impulse_end", impulse["end"]), ("impulse_mid", impulse["mid"]),
                            ("entry", price), ("stop", stop), ("risk", risk), ("target", target),
                            ("entry_buffer_price", self.params["entry_buffer"] * POINT_PRICE),
                            ("stop_buffer_price", self.params["stop_buffer"] * POINT_PRICE)):
            self.value_snapshot(ctx, snapshot, name, value)
        self.bar_snapshot(snapshot, "entry_window_extreme_", extreme)
        for i, event in enumerate(impulse["events"]):
            self.event_snapshot(snapshot, "impulse_bos" + str(i) + "_", event)
        for prefix, structure in (("daily_", self.daily), ("weekly_", self.weekly)):
            if structure.history:
                self.bar_snapshot(snapshot, prefix, structure.history[-1])
            if len(structure.history) >= 2:
                self.bar_snapshot(snapshot, prefix + "prev_", structure.history[-2])
            for i, event in enumerate(structure.events):
                self.event_snapshot(snapshot, prefix + "bos" + str(i) + "_", event)
        if self.daily_impulse is not None:
            daily = self.daily_impulse
            self.fractal_snapshot(snapshot, "daily_impulse_start_", daily["start"])
            self.bar_snapshot(snapshot, "daily_impulse_end_", daily["end_bar"])
            self.value_snapshot(ctx, snapshot, "daily_impulse_mid", daily["mid"])
            self.value_snapshot(ctx, snapshot, "daily_impulse_end", daily["end"])
        for i, fractal in enumerate(self.daily.low_fractals[-self.params["daily_pool_size"]:]):
            self.fractal_snapshot(snapshot, "daily_pool" + str(i) + "_", fractal)
        monthly = candidate["monthly"]
        if monthly is not None:
            self.value_snapshot(ctx, snapshot, "monthly_open", monthly["month"]["price"])
            self.bar_snapshot(snapshot, "monthly_first_bar_", monthly["month"]["bar"])
            for i, fractal in enumerate(monthly["sequence"]):
                self.fractal_snapshot(snapshot, "monthly_low" + str(i) + "_", fractal)
        return snapshot

    def confirm_candidate(self, ctx, bar, new_high, new_low):
        candidate = self.pending
        if candidate is None:
            return None
        due = candidate["sweep"]["index"] + self.params["fractal_span"]
        if bar["index"] < due:
            return None
        self.pending = None  # [E5] 此確認根只檢查一次。
        if bar["index"] != due or self.impulse is not candidate["impulse"]:
            return None
        direction = candidate["impulse"]["direction"]
        confirmed = new_low if direction == 1 else new_high
        if confirmed is None or confirmed["index"] != candidate["sweep"]["index"]:
            return None  # [E2] [E3] [E4] 清掃根必須恰在當根確認為所需分型。
        final = candidate["final"]
        # [D9] [E3] 月開分支的確認根收陽且收盤高於清掃根收盤。
        monthly = (candidate["monthly"] is not None and bar["close_r"] > bar["open_r"]
                   and bar["close_r"] > candidate["sweep"]["close_r"])
        if not final and not monthly:
            return None
        if ctx.position is not None or ctx.order is not None or not self.background_ok(ctx, candidate):
            return None  # [F1] [F2]
        # [E1] [E5] 突破單先掛於固定 CHoCH 關卡外；保存原計算價格。
        price = candidate["choch"]["price"] + direction * self.params["entry_buffer"] * POINT_PRICE
        price_r = ctx.round_price(price)
        field = "high" if direction == 1 else "low"
        extreme = self.h4.book.interval(candidate["sweep"]["index"], bar["index"] + 1)[field][2]
        if direction == 1:
            if not (extreme["high_r"] < price_r and bar["ask_close_r"] < price_r):
                return None
        elif not (extreme["low_r"] > price_r and bar["bid_close_r"] > price_r):
            return None
        # [S1] [S2] 清掃根經確認的擺動極值之外；價及價差分別取整比較。
        sweep_field = "low" if direction == 1 else "high"
        stop = candidate["sweep"][sweep_field] - direction * self.params["stop_buffer"] * POINT_PRICE
        risk = (price - stop) * direction
        if ctx.round_price(risk) <= 0:
            return None
        if direction == 1 and not ctx.round_price(stop) < price_r:
            return None
        if direction == -1 and not ctx.round_price(stop) > price_r:
            return None
        # [X1] [X2] [F5] 固定預定風險倍數，且必須嚴格越過原脈衝終點。
        target = price + direction * risk * self.params["reward_r"]
        target_r = ctx.round_price(target)
        if direction == 1 and not target_r > candidate["impulse"]["end_r"]:
            return None
        if direction == -1 and not target_r < candidate["impulse"]["end_r"]:
            return None
        path = "final_liquidity" if final else "monthly_open"  # [E3] 同根優先最終流動性。
        snapshot = self.entry_snapshot(ctx, candidate, bar, path, price, stop, risk, target, extreme)
        self.order_background = candidate  # [F4] 掛單原依據完整凍結，不重新定價。
        # [P1] 引擎計算基礎風險倉位；[P2] 三條路徑使用相同的比例。
        return PlaceOrder(kind="stop", direction="long" if direction == 1 else "short",
                          price=price, stop=stop, target=target,
                          size_factor=self.params["size_factor"], indicators=snapshot)

    def manage_position(self, ctx, bar, event):
        # [S3] [S4] 以實際成交時間辨認本筆持倉，獨立保存觸發與完成狀態。
        position = ctx.position
        if self.position_time != position.entry_time:
            self.position_time = position.entry_time
            self.breakeven_seen = False
            self.breakeven_requested = False
            self.breakeven_done = False
        direction = 1 if position.direction == "long" else -1
        if event is not None and event["direction"] == direction:
            level = event["level"]
            if (level["center_time"] > position.entry_time
                    and level["confirmed_time"] > position.entry_time
                    and event["time"] > position.entry_time):
                self.breakeven_seen = True
        if not self.breakeven_seen or self.breakeven_done:
            return None
        entry_r, stop_r = ctx.round_price(position.entry_price), ctx.round_price(position.stop)
        if self.breakeven_requested and entry_r == stop_r:
            self.breakeven_done = True  # [S4] 由後續 ctx 持倉確認修改已成功。
            return None
        possible = (entry_r > stop_r and entry_r < bar["bid_close_r"] if direction == 1
                    else entry_r < stop_r and entry_r > bar["ask_close_r"])
        if possible:
            self.breakeven_requested = True
            return Modify(stop=position.entry_price)  # [S4] 原止盈保留。
        return None

    def advance_h4(self, ctx, bar, tradable):
        # [F4] 日線／週線已由 on_bar 更新，再處理 H4 結構及失效。
        # [D8] 必須在當根更新流動性紀錄之前保存其未清掃狀態。
        untaken_level = None
        if self.impulse is not None:
            level = self.impulse["liquidity"]
            if level is not None and level["taken_time"] is None:
                untaken_level = level
        self.update_month(bar)
        event, new_high, new_low = self.h4.advance(ctx, bar)
        invalidated = self.invalidate_impulse(bar)
        if invalidated:
            if tradable and ctx.order is not None:
                self.order_background = None
                return CancelOrder(reason="原 H4 脈衝起點失效")
        if not tradable:
            # [D10] 初始化的舊清掃只更新背景，不建立可交易候選。
            if not invalidated:
                self.make_impulse(ctx, event, bar)
            return None
        if ctx.order is not None:
            # [F4] 用掛單原止損與買／賣價極值判定，不改動原掛單。
            order = ctx.order
            touched = (bar["bid_low_r"] <= ctx.round_price(order.stop)
                       if order.direction == "long"
                       else bar["ask_high_r"] >= ctx.round_price(order.stop))
            if touched:
                self.order_background = None
                return CancelOrder(reason="未成交掛單的原止損已被觸及")
            return None
        if ctx.position is not None:
            self.pending = None
            return self.manage_position(ctx, bar, event)
        self.position_time = None
        self.breakeven_seen = False
        self.breakeven_requested = False
        self.breakeven_done = False
        self.order_background = None
        if not invalidated and self.pending is None:
            self.make_impulse(ctx, event, bar)  # [D5] 僅空倉、無掛單、無待確認事件時替換。
        instruction = self.confirm_candidate(ctx, bar, new_high, new_low)
        if instruction is not None:
            return instruction
        if not invalidated and self.impulse is not None and self.pending is None:
            self.new_candidate(ctx, bar, self.impulse, untaken_level)
        # [X3] [F6] 全時段、跨日月週保留；保護單出場完全交由引擎。
        return None

    def on_bar(self, ctx):
        # [D1] [F6] 唯一判定週期固定 H4，沒有鐘點或星期過濾。
        if ctx.timeframe != "H4":
            raise ValueError("此規則單的判定週期固定為 H4")
        p = self.params
        initial = not self.initialized
        h4_count = max(p["h4_seed"], 2 * p["fractal_span"] + 2) if initial else 2 * p["fractal_span"] + 2
        daily_count = max(p["daily_seed"], 2 * p["fractal_span"] + 2) if initial else 2
        h4_rows = self.collect(ctx, "H4", h4_count, self.h4.last_close_time)
        daily_rows = self.collect(ctx, "D1", daily_count, self.daily.last_close_time)
        daily_index = 0
        instruction = None
        # [D10] 依實際收盤時間合併回放；同時刻先更新日線與週線。
        for i, bar in enumerate(h4_rows):
            while daily_index < len(daily_rows) and daily_rows[daily_index]["close_time"] <= bar["close_time"]:
                self.advance_daily(ctx, daily_rows[daily_index])
                daily_index += 1
            self.finish_week(ctx, bar["close_time"])
            tradable = not initial or i == len(h4_rows) - 1
            instruction = self.advance_h4(ctx, bar, tradable)
            if instruction is not None:
                break  # [F4] 每次判定最多一條指令。
        if h4_rows:
            self.initialized = True
        return instruction
