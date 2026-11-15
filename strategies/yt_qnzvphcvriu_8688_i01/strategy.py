"""黃金多週期供需區與 M5 CHoCH 回撤策略。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder
from fx.indicators import atr


DEFAULTS = {
    "history_bars": 240,
    "swing_left": 2,
    "swing_right": 2,
    "atr_period": 14,
    "impulse_atr": 1.5,
    "base_atr": 1,
    "stop_atr": 0.5,
    "reward_risk": 3,
    "london_start": 8,
    "london_end": 17,
    "newyork_start": 8,
    "newyork_end": 17,
    "friday_cutoff": 12,
    "daily_history": 10,
    "mone_history": 5,
    "size_factor": 1,
}


class Strategy:
    title = "黃金多週期供需區與 M5 CHoCH 回撤策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
            self.params[name] = default
        # [D8] 狀態只由已見資料更新，消耗狀態不因窗口滾動而重置。
        self.pois = {"long": None, "short": None}
        self.waiting = None
        self.initialized = False
        self.last_hone = None
        self.last_mfive = None
        self.last_mone = None
        self.pending = None

    def value(self, ctx, snapshot, name, raw):
        """記錄比較輸入，回傳平台取整值。"""
        raw = float(raw)
        rounded = ctx.round_price(raw)
        snapshot[name] = raw
        snapshot[name + "_r"] = rounded
        return rounded

    def prices(self, bars):
        # [D1] 價格均使用 ctx 已收盤資料的中間價。
        return {
            field: ((bars["bid_" + field] + bars["ask_" + field]) / 2).to_numpy()
            for field in ("open", "high", "low", "close")
        }

    def swings(self, ctx, bars, mid, prefix, snapshot):
        # [D1] 僅認定左右鄰線完整落在窗口內的嚴格分形。
        left = self.params["swing_left"]
        right = self.params["swing_right"]
        result = {"high": [], "low": []}
        for field in result:
            rounded = np.array([
                self.value(ctx, snapshot, f"{prefix}_{field}_{i}", raw)
                for i, raw in enumerate(mid[field])
            ])
            for i in range(left, len(bars) - right):
                neighbours = np.concatenate((rounded[i - left:i], rounded[i + 1:i + right + 1]))
                strict = np.all(rounded[i] > neighbours) if field == "high" else np.all(rounded[i] < neighbours)
                if strict:
                    result[field].append((i, float(mid[field][i]), bars["open_time"].iloc[i]))
        return result

    def trend(self, ctx, swings, snapshot):
        # [D3] [F1] H4 最近兩個高、低點須同時嚴格同向。
        if any(len(swings[field]) < 2 for field in swings):
            return None
        changes = []
        for field in ("high", "low"):
            previous, current = swings[field][-2:]
            old = self.value(ctx, snapshot, "hfour_swing_" + field + "_prev", previous[1])
            new = self.value(ctx, snapshot, "hfour_swing_" + field, current[1])
            changes.append(1 if new > old else -1 if new < old else 0)
        if changes == [1, 1]:
            return "long"
        if changes == [-1, -1]:
            return "short"
        return None

    def update_pois(self, ctx, bars, mid, swings, snapshot):
        # [D4] 只在推進線收盤時建區，既有候選保留直到新候選替換。
        right = self.params["swing_right"]
        period = self.params["atr_period"]
        for i in range(len(bars)):
            closed = bars["close_time"].iloc[i]
            if self.last_hone is not None and closed <= self.last_hone:
                continue
            close = self.value(ctx, snapshot, f"hone_close_{i}", mid["close"][i])
            for direction, poi in self.pois.items():
                if poi is not None and poi["valid"]:
                    edge = self.value(ctx, snapshot, f"poi_{direction}_invalidation", poi["low" if direction == "long" else "high"])
                    if (direction == "long" and close < edge) or (direction == "short" and close > edge):
                        poi["valid"] = False
            if i < period + 1:
                continue
            # [D2] 前線 ATR 另需其窗口前一根收盤，使用簡單 TR 平均。
            a = atr(mid["high"][:i], mid["low"][:i], mid["close"][:i], period)
            body = self.value(ctx, snapshot, f"hone_body_{i}", abs(mid["close"][i] - mid["open"][i]))
            threshold = self.value(ctx, snapshot, f"hone_impulse_threshold_{i}", self.params["impulse_atr"] * a)
            base_range = self.value(ctx, snapshot, f"hone_base_range_{i}", mid["high"][i - 1] - mid["low"][i - 1])
            base_threshold = self.value(ctx, snapshot, f"hone_base_threshold_{i}", self.params["base_atr"] * a)
            if body < threshold or base_range > base_threshold:
                continue
            opening = self.value(ctx, snapshot, f"hone_open_{i}", mid["open"][i])
            base_open = self.value(ctx, snapshot, f"hone_base_open_{i}", mid["open"][i - 1])
            base_close = self.value(ctx, snapshot, f"hone_base_close_{i}", mid["close"][i - 1])
            for direction, field in (("long", "high"), ("short", "low")):
                confirmed = [point for point in swings[field] if point[0] + right < i]
                if not confirmed:
                    continue
                structure = self.value(ctx, snapshot, f"hone_{direction}_structure_{i}", confirmed[-1][1])
                qualifies = (
                    close > opening and close > structure and base_close <= base_open
                    if direction == "long" else
                    close < opening and close < structure and base_close >= base_open
                )
                if qualifies:
                    self.pois[direction] = {
                        "id": (bars["open_time"].iloc[i - 1], direction),
                        "effective": closed,
                        "low": float(mid["low"][i - 1]),
                        "high": float(mid["high"][i - 1]),
                        "valid": True,
                        "consumed": False,
                        "snapshot": dict(snapshot),
                    }
            self.last_hone = closed
        if len(bars):
            self.last_hone = bars["close_time"].iloc[-1]

    def intersects(self, ctx, mid, i, poi, snapshot):
        # [D5] 觸及任一邊界亦算相交。
        low = self.value(ctx, snapshot, f"touch_low_{i}", mid["low"][i])
        high = self.value(ctx, snapshot, f"touch_high_{i}", mid["high"][i])
        lower = self.value(ctx, snapshot, "poi_low", poi["low"])
        upper = self.value(ctx, snapshot, "poi_high", poi["high"])
        return low <= upper and high >= lower

    def time_filter(self, ctx, daily, mid, snapshot):
        # [F2] [F3] [F4] 使用 IANA 時區，時間戳自身處理夏令時間。
        p = self.params
        london = ctx.now.tz_convert("Europe/London")
        newyork = ctx.now.tz_convert("America/New_York")
        london_end = london.replace(hour=p["london_end"], minute=0, second=0, microsecond=0, nanosecond=0)
        newyork_end = newyork.replace(hour=p["newyork_end"], minute=0, second=0, microsecond=0, nanosecond=0)
        expiry = max(london_end.tz_convert("UTC"), newyork_end.tz_convert("UTC"))
        allowed = (
            p["london_start"] <= london.hour < p["london_end"]
            or p["newyork_start"] <= newyork.hour < p["newyork_end"]
        )
        weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday")
        utc = ctx.now.tz_convert("UTC")
        week = utc.isocalendar()
        days = {}
        for i in range(len(daily)):
            opened = daily["open_time"].iloc[i].tz_convert("UTC")
            calendar = opened.isocalendar()
            if calendar.year == week.year and calendar.week == week.week and opened.day_name() in weekdays:
                days[opened.date()] = i
        directions = []
        for i in days.values():
            opening = self.value(ctx, snapshot, f"daily_open_{i}", mid["open"][i])
            close = self.value(ctx, snapshot, f"daily_close_{i}", mid["close"][i])
            directions.append(1 if close > opening else -1 if close < opening else 0)
        one_way = len(days) == len(weekdays) and (all(d == 1 for d in directions) or all(d == -1 for d in directions))
        if newyork.day_name() == "Friday" and one_way:
            cutoff = newyork.replace(hour=p["friday_cutoff"], minute=0, second=0, microsecond=0, nanosecond=0)
            expiry = cutoff.tz_convert("UTC")
            allowed = allowed and ctx.now < expiry
        return allowed, expiry

    def initialize(self, ctx, bars, mid):
        # [D8] 僅首次套用保守消耗規則，當次收盤線留給正常處理。
        for poi in self.pois.values():
            if poi is None:
                continue
            snapshot = {}
            if poi["effective"] < bars["open_time"].iloc[0]:
                poi["consumed"] = True
            else:
                for i in range(len(bars)):
                    if bars["close_time"].iloc[i] >= ctx.now:
                        continue
                    if bars["open_time"].iloc[i] >= poi["effective"] and self.intersects(ctx, mid, i, poi, snapshot):
                        poi["consumed"] = True
                        break
        self.initialized = True
        historical = bars[bars["close_time"] < ctx.now]
        if len(historical):
            self.last_mfive = historical["close_time"].iloc[-1]

    def touch(self, ctx, bars, mid, i, swings, direction, allowed, snapshot):
        # [D5] 兩方向首觸均需消耗，不合方向或時段的觸區不得延後補做。
        for side, poi in self.pois.items():
            if poi is None or poi["consumed"] or not poi["valid"]:
                continue
            if bars["open_time"].iloc[i] < poi["effective"]:
                continue
            if not self.intersects(ctx, mid, i, poi, snapshot):
                continue
            poi["consumed"] = True
            if side != direction or not allowed or ctx.position is not None or ctx.order is not None:
                continue
            confirmed = {
                field: [point for point in points if point[0] + self.params["swing_right"] <= i]
                for field, points in swings.items()
            }
            if any(len(points) < 2 for points in confirmed.values()):
                continue
            reverse = True
            for field, points in confirmed.items():
                old = self.value(ctx, snapshot, "touch_swing_" + field + "_prev", points[-2][1])
                new = self.value(ctx, snapshot, "touch_swing_" + field, points[-1][1])
                reverse = reverse and (new < old if side == "long" else new > old)
            if not reverse:
                continue
            break_point = confirmed["high" if side == "long" else "low"][-1]
            extreme = confirmed["low" if side == "long" else "high"][-1]
            self.waiting = {
                "id": poi["id"], "direction": side,
                "touch": bars["open_time"].iloc[i],
                "break": break_point[1], "extreme_time": extreme[2],
                "snapshot": {
                    **{"poi_creation_" + name: value for name, value in poi["snapshot"].items()},
                    **snapshot,
                },
            }

    def signal(self, ctx, bars, mid, i, expiry, snapshot):
        # [D6] [E1] 首根嚴格越過凍結結構線的收盤即決定成敗。
        setting = self.waiting
        side = setting["direction"]
        snapshot.update({"setup_" + name: value for name, value in setting["snapshot"].items()})
        for field in ("open", "high", "low", "close"):
            self.value(ctx, snapshot, field, mid[field][i])
            self.value(ctx, snapshot, field + "_prev", mid[field][i - 1])
        close = self.value(ctx, snapshot, "close", mid["close"][i])
        structure = self.value(ctx, snapshot, "break_line", setting["break"])
        broken = close > structure if side == "long" else close < structure
        if not broken:
            return None
        self.waiting = None
        touch_indices = [j for j in range(i + 1) if bars["open_time"].iloc[j] == setting["touch"]]
        extreme_indices = [j for j in range(i + 1) if bars["open_time"].iloc[j] == setting["extreme_time"]]
        if not touch_indices or not extreme_indices:
            return None
        # [D7] 只選信號前最新、形成後未觸及近端的三線缺口。
        selected = None
        for third in range(touch_indices[0] + 2, i + 1):
            first = third - 2
            first_field, third_field = ("high", "low") if side == "long" else ("low", "high")
            first_value = self.value(ctx, snapshot, f"fvg_first_{third}", mid[first_field][first])
            third_value = self.value(ctx, snapshot, f"fvg_third_{third}", mid[third_field][third])
            gap = third_value > first_value if side == "long" else third_value < first_value
            if not gap:
                continue
            filled = False
            for later in range(third + 1, i + 1):
                price = self.value(ctx, snapshot, f"fvg_retest_{third}_{later}", mid[third_field][later])
                if (side == "long" and price <= third_value) or (side == "short" and price >= third_value):
                    filled = True
                    break
            if not filled:
                selected = float(mid[third_field][third])
        if selected is None or ctx.position is not None or ctx.order is not None:
            return None
        # [S1] [S2] 結構極值與信號 ATR 決定固定止損。
        field = "low" if side == "long" else "high"
        values = mid[field][extreme_indices[0]:i + 1]
        for j, raw in enumerate(values):
            self.value(ctx, snapshot, f"stop_structure_{j}", raw)
        extreme = float(np.min(values) if side == "long" else np.max(values))
        a = atr(mid["high"][:i + 1], mid["low"][:i + 1], mid["close"][:i + 1], self.params["atr_period"])
        self.value(ctx, snapshot, "atr", a)
        previous_atr = atr(mid["high"][:i], mid["low"][:i], mid["close"][:i], self.params["atr_period"])
        self.value(ctx, snapshot, "atr_prev", previous_atr)
        sign = 1 if side == "long" else -1
        stop = extreme - sign * self.params["stop_atr"] * a
        # [E3] 只用已選 FVG 近端，不成立即終止。
        entry_r = self.value(ctx, snapshot, "entry", selected)
        stop_r = self.value(ctx, snapshot, "stop", stop)
        distance = sign * (selected - stop)
        distance_r = self.value(ctx, snapshot, "risk_distance", distance)
        if sign * (close - entry_r) <= 0 or sign * (entry_r - stop_r) <= 0 or distance_r <= 0:
            return None
        # [X1] [X3] 固定風險回報，所有持倉出場由引擎固定止損止盈處理。
        target = selected + sign * self.params["reward_risk"] * distance
        self.value(ctx, snapshot, "target", target)
        self.pending = {"id": setting["id"]}
        self.last_mone = ctx.now
        # [E2] [E3] [P1] 提交原始價，當日時段聯集終點到期。
        return PlaceOrder(
            kind="limit", direction=side, price=selected, stop=stop,
            target=target, size_factor=self.params["size_factor"],
            expire_at=expiry, indicators=snapshot,
        )

    def on_bar(self, ctx):
        # [D1] [F4] 固定 M5 判定，所有窗口只經 ctx 取得。
        p = self.params
        frames = {tf: ctx.bars(tf, p["history_bars"]) for tf in ("H4", "H1", "M5")}
        frames["D1"] = ctx.bars("D1", p["daily_history"])
        frames["M1"] = ctx.bars("M1", p["mone_history"])
        mid = {tf: self.prices(bars) for tf, bars in frames.items()}
        snapshot = {}
        swings = {tf: self.swings(ctx, frames[tf], mid[tf], tf, snapshot) for tf in ("H4", "H1", "M5")}
        # [D2] ATR 使用的歷史收盤亦留下原值與取整值供逐項核對。
        for tf in ("H1", "M5"):
            for i, raw in enumerate(mid[tf]["close"]):
                self.value(ctx, snapshot, f"{tf}_close_{i}", raw)
        self.update_pois(ctx, frames["H1"], mid["H1"], swings["H1"], snapshot)
        bars = frames["M5"]
        if not len(bars):
            return None
        if not self.initialized:
            self.initialize(ctx, bars, mid["M5"])
        ready = (
            ctx.timeframe == "M5"
            and all(len(frames[tf]) == p["history_bars"] for tf in ("H4", "H1", "M5"))
            and len(frames["D1"]) == p["daily_history"]
            and len(frames["M1"]) == p["mone_history"]
        )
        direction = self.trend(ctx, swings["H4"], snapshot)
        allowed, expiry = self.time_filter(ctx, frames["D1"], mid["D1"], snapshot)
        allowed = allowed and ready
        # [D8] [S2] [X3] 持倉期間不建立設定，不改止損止盈。
        if ctx.position is not None:
            self.waiting = None
            self.pending = None
        # [F4] [D8] 撤單判定優先，該次不建立替代掛單。
        if ctx.order is not None:
            order = ctx.order
            poi = self.pois[order.direction]
            valid = self.pending is not None and poi is not None and poi["valid"] and poi["id"] == self.pending["id"]
            cancel = not allowed or direction != order.direction or not valid
            # [X2] [X3] 只檢查提交後新增 M1，首次可見時在 M5 撤單。
            for i in range(len(frames["M1"])):
                closed = frames["M1"]["close_time"].iloc[i]
                if closed <= order.signal_time or (self.last_mone is not None and closed <= self.last_mone):
                    continue
                if order.target is not None:
                    target = ctx.round_price(order.target)
                    high = ctx.round_price(float(mid["M1"]["high"][i]))
                    low = ctx.round_price(float(mid["M1"]["low"][i]))
                    cancel = cancel or (high >= target if order.direction == "long" else low <= target)
                self.last_mone = closed
            if cancel:
                self.waiting = None
                # [D5] 本次仍須消耗在掛單期間發生的首觸。
                for i in range(len(bars)):
                    if self.last_mfive is None or bars["close_time"].iloc[i] > self.last_mfive:
                        self.touch(ctx, bars, mid["M5"], i, swings["M5"], direction, False, snapshot)
                self.last_mfive = bars["close_time"].iloc[-1]
                return CancelOrder("趨勢、區域、時段或目標先到條件撤單")
        else:
            self.pending = None
        # [D6] 等待設定一旦失去方向、區域、時段或窗口即終止。
        if self.waiting is not None:
            setting = self.waiting
            poi = self.pois[setting["direction"]]
            visible = set(bars["open_time"])
            if (
                not allowed or direction != setting["direction"]
                or poi is None or not poi["valid"] or poi["id"] != setting["id"]
                or setting["touch"] not in visible or setting["extreme_time"] not in visible
            ):
                self.waiting = None
        # [D8] 每根新增收盤線僅處理一次。
        for i in range(len(bars)):
            closed = bars["close_time"].iloc[i]
            if self.last_mfive is not None and closed <= self.last_mfive:
                continue
            self.last_mfive = closed
            self.touch(ctx, bars, mid["M5"], i, swings["M5"], direction, allowed, snapshot)
            if self.waiting is not None:
                instruction = self.signal(ctx, bars, mid["M5"], i, expiry, dict(snapshot))
                if instruction is not None:
                    return instruction
        return None
