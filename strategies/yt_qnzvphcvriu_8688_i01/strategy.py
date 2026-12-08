"""黃金供需區：僅由 ctx 已收盤資料增量更新結構與設定。"""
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
    "base_atr": 1.0,
    "stop_atr": 0.5,
    "reward_risk": 3.0,
    "london_start": 8,
    "london_end": 17,
    "newyork_start": 8,
    "newyork_end": 17,
    "friday_cutoff": 12,
    "daily_history": 10,
    "mone_history": 5,
    "size_factor": 1.0,
}
RANGES = {'history_bars': (180, 300), 'swing_left': (1, 3), 'swing_right': (1, 3), 'atr_period': (10, 20), 'impulse_atr': (1.25, 2.0), 'base_atr': (0.75, 1.2), 'stop_atr': (0.25, 0.75), 'reward_risk': (2.5, 3.5), 'london_start': (8, 10), 'london_end': (16, 18), 'newyork_start': (8, 10), 'newyork_end': (15, 17), 'friday_cutoff': (12, 14), 'daily_history': (6, 14), 'size_factor': (0.5, 1.0)}


class Strategy:
    title = "黃金多週期供需區與 M5 CHoCH 回撤策略"

    def __init__(self, **params):
        if set(params) - set(DEFAULTS):
            raise ValueError("含有未知參數")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為數值")
            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                self.params[name] = default
                continue
            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
        # [D1] [D8] 有界窗口、已確認擺點和消耗狀態皆只來自已見資料。
        self.frames = {
            tf: {"bars": [], "high": [], "low": [], "next": 0, "last": None}
            for tf in ("H4", "H1", "M5", "D1", "M1")
        }
        self.pois = {"long": None, "short": None}
        self.waiting = None
        self.pending = None
        self.initialized = False
        self.clock_key = None
        self.clock = None

    def collect_new_bars(self, ctx, tf, count):
        # [D1] [D8] 整數時間數組找新增線；沒有新收盤便不轉換或重算價格。
        df = ctx.bars(tf, count)
        state = self.frames[tf]
        if not len(df):
            return []
        closes = df["close_time"].array.asi8
        last = state["last"]
        if last is not None and closes[-1] <= last:
            return []
        start = 0 if last is None else int(np.searchsorted(closes, last, side="right"))
        opens = df["open_time"].array.asi8
        prices = {
            field: (df["bid_" + field].to_numpy()[start:]
                    + df["ask_" + field].to_numpy()[start:]) / 2
            for field in ("open", "high", "low", "close")
        }
        stamps = df["open_time"].array if tf == "D1" else None
        result = []
        r = ctx.round_price
        for offset in range(len(closes) - start):
            index = start + offset
            bar = {"time": int(opens[index]), "closed": int(closes[index])}
            for field, values in prices.items():
                raw = float(values[offset])
                bar[field] = raw
                bar[field + "_r"] = r(raw)
            if stamps is not None:
                bar["stamp"] = stamps[index]
            result.append(bar)
        state["last"] = int(closes[-1])
        return result

    def append(self, ctx, tf, bar, count):
        # [D1] 每根只確認一個新中心；到期點連同其左鄰不完整者移除。
        state = self.frames[tf]
        bar["seq"] = state["next"]
        state["next"] += 1
        bars = state["bars"]
        bars.append(bar)
        if len(bars) > count:
            bars.pop(0)
        if tf not in ("H4", "H1", "M5"):
            return
        left, right = self.params["swing_left"], self.params["swing_right"]
        for field in ("high", "low"):
            points = state[field]
            while points and points[0]["seq"] - left < bars[0]["seq"]:
                points.pop(0)
        # [D4] 推進前已確認的點不包括由本根推進線才確認的中心。
        if tf == "H1":
            self.advance_pois(ctx, bar)
        width = left + right + 1
        if len(bars) < width:
            return
        neighbours = bars[-width:]
        center = neighbours[left]
        for field in ("high", "low"):
            value = center[field + "_r"]
            others = (b[field + "_r"] for j, b in enumerate(neighbours) if j != left)
            strict = all(value > v for v in others) if field == "high" else all(value < v for v in others)
            if strict:
                state[field].append({
                    "seq": center["seq"], "bar": center, "witness": tuple(neighbours),
                    "value": center[field], "value_r": value,
                })

    def get_atr(self, bars):
        # [D2] 非遞推 TR 簡單均值，窗口另含一根前收盤。
        tail = bars[-self.params["atr_period"] - 1:]
        return atr(*(np.array([b[f] for b in tail]) for f in ("high", "low", "close")),
                   self.params["atr_period"])

    def advance_pois(self, ctx, bar):
        # [D4] 候選不回退；失效狀態保存，到形成線離開 H1 窗口才移除。
        state = self.frames["H1"]
        bars = state["bars"]
        for side, poi in self.pois.items():
            if poi is None:
                continue
            if poi["formed"] < bars[0]["seq"]:
                self.pois[side] = None
            elif ((side == "long" and bar["close_r"] < poi["low_r"])
                  or (side == "short" and bar["close_r"] > poi["high_r"])):
                poi["valid"] = False
        if len(bars) < self.params["atr_period"] + 2:
            return
        base = bars[-2]
        a = self.get_atr(bars[:-1])
        metrics = {
            "base_atr": a,
            "impulse_body": abs(bar["close"] - bar["open"]),
            "impulse_threshold": self.params["impulse_atr"] * a,
            "base_range": base["high"] - base["low"],
            "base_threshold": self.params["base_atr"] * a,
        }
        rounded = {key: ctx.round_price(value) for key, value in metrics.items()}
        if (rounded["impulse_body"] < rounded["impulse_threshold"]
                or rounded["base_range"] > rounded["base_threshold"]):
            return
        for side, field in (("long", "high"), ("short", "low")):
            if not state[field]:
                continue
            point = state[field][-1]
            qualifies = (
                bar["close_r"] > bar["open_r"] and bar["close_r"] > point["value_r"]
                and base["close_r"] <= base["open_r"]
                if side == "long" else
                bar["close_r"] < bar["open_r"] and bar["close_r"] < point["value_r"]
                and base["close_r"] >= base["open_r"]
            )
            if qualifies:
                self.pois[side] = {
                    "id": (base["time"], side), "formed": bar["seq"],
                    "effective": bar["closed"], "valid": True, "consumed": False,
                    "low": base["low"], "low_r": base["low_r"],
                    "high": base["high"], "high_r": base["high_r"],
                    "evidence": tuple(bars[-self.params["atr_period"] - 2:]),
                    "point": point, "metrics": metrics, "metrics_r": rounded,
                }

    def trend(self):
        # [D3] [F1] 只用 H4 最近兩個高點及兩個低點，相等歸中性。
        state = self.frames["H4"]
        if len(state["high"]) < 2 or len(state["low"]) < 2:
            return None
        changes = []
        for field in ("high", "low"):
            old, new = state[field][-2:]
            changes.append(1 if new["value_r"] > old["value_r"] else
                           -1 if new["value_r"] < old["value_r"] else 0)
        if changes == [1, 1]:
            return "long"
        if changes == [-1, -1]:
            return "short"
        return None

    def time_filter(self, ctx):
        # [F2] [F3] [F4] IANA 時區換算與當日時段端點隨夏令時間變化。
        london = ctx.now.tz_convert("Europe/London")
        ny = ctx.now.tz_convert("America/New_York")
        utc = ctx.now.tz_convert("UTC")
        daily = self.frames["D1"]
        key = (london.date(), ny.date(), utc.date(), daily["last"])
        if key != self.clock_key:
            p = self.params

            def boundary(stamp, hour):
                return stamp.replace(hour=hour, minute=0, second=0, microsecond=0,
                                     nanosecond=0).tz_convert("UTC")

            ls, le = (boundary(london, p[k]) for k in ("london_start", "london_end"))
            ns, ne = (boundary(ny, p[k]) for k in ("newyork_start", "newyork_end"))
            days = {}
            week = utc.isocalendar()
            weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday")
            for bar in daily["bars"]:
                stamp = bar["stamp"].tz_convert("UTC")
                calendar = stamp.isocalendar()
                if (calendar.year == week.year and calendar.week == week.week
                        and stamp.day_name() in weekdays):
                    days[stamp.date()] = bar
            directions = [1 if b["close_r"] > b["open_r"] else
                          -1 if b["close_r"] < b["open_r"] else 0 for b in days.values()]
            one_way = len(days) == len(weekdays) and (
                all(d == 1 for d in directions) or all(d == -1 for d in directions))
            expiry = max(le, ne)
            if ny.day_name() == "Friday" and one_way:
                expiry = boundary(ny, p["friday_cutoff"])
            self.clock = (ls.value, le.value, ns.value, ne.value, expiry)
            self.clock_key = key
        ls, le, ns, ne, expiry = self.clock
        now = ctx.now.value
        return (ls <= now < le or ns <= now < ne) and now < expiry.value, expiry

    @staticmethod
    def intersects(bar, poi):
        # [D5] 取整後的相等邊界算觸區。
        return bar["low_r"] <= poi["high_r"] and bar["high_r"] >= poi["low_r"]

    def initialize(self, now):
        # [D8] 初次只看當次 M5 窗口；不重建歷史等待設定。
        bars = self.frames["M5"]["bars"]
        for poi in self.pois.values():
            if poi is None:
                continue
            if poi["effective"] < bars[0]["time"]:
                poi["consumed"] = True
            else:
                poi["consumed"] = any(
                    b["time"] >= poi["effective"] and b["closed"] < now
                    and self.intersects(b, poi) for b in bars)
        self.initialized = True

    def touch(self, ctx, bar, direction, allowed):
        # [D5] 首觸立即消耗，包括逆主趨勢、時段外、有倉及有掛單時。
        state = self.frames["M5"]
        for side, poi in self.pois.items():
            if (poi is None or not poi["valid"] or poi["consumed"]
                    or bar["time"] < poi["effective"] or not self.intersects(bar, poi)):
                continue
            poi["consumed"] = True
            if (side != direction or not allowed or ctx.position is not None
                    or ctx.order is not None):
                continue
            if len(state["high"]) < 2 or len(state["low"]) < 2:
                continue
            pairs = {f: tuple(state[f][-2:]) for f in ("high", "low")}
            if not all(new["value_r"] < old["value_r"] if side == "long" else
                       new["value_r"] > old["value_r"] for old, new in pairs.values()):
                continue
            point = pairs["high" if side == "long" else "low"][-1]
            extreme = pairs["low" if side == "long" else "high"][-1]
            tail = state["bars"][extreme["seq"] - state["bars"][0]["seq"]:]
            field = "low" if side == "long" else "high"
            values = np.array([b[field] for b in tail])
            # [D6] 極值只初始化一次，其後每根增量更新。
            value = float(values.min() if side == "long" else values.max())
            self.waiting = {
                "id": poi["id"], "side": side, "poi": poi,
                "touch": bar["seq"], "extreme_seq": extreme["seq"],
                "break": point["value"], "break_r": point["value_r"],
                "extreme": value, "extreme_r": ctx.round_price(value),
                "pairs": pairs, "gaps": [],
                "touch_trend": {f: tuple(self.frames["H4"][f][-2:]) for f in ("high", "low")},
            }

    def waiting_valid(self, direction, allowed):
        # [D6] 凍結結構起點與觸區線均須留在窗口，設定不恢復。
        s = self.waiting
        if s is None:
            return
        poi = self.pois[s["side"]]
        first = self.frames["M5"]["bars"][0]["seq"]
        if (not allowed or direction != s["side"] or poi is None or not poi["valid"]
                or poi["id"] != s["id"] or s["touch"] < first or s["extreme_seq"] < first):
            self.waiting = None

    def signal(self, ctx, bar, expiry):
        s = self.waiting
        side = s["side"]
        bars = self.frames["M5"]["bars"]
        sign = 1 if side == "long" else -1
        field = "low" if side == "long" else "high"
        # [D6] 結構原始極值保留，價格比較使用平台取整值。
        s["extreme"] = min(s["extreme"], bar[field]) if side == "long" else max(s["extreme"], bar[field])
        s["extreme_r"] = ctx.round_price(s["extreme"])
        # [D7] 未回補缺口的近端單調排列：每個缺口最多入棧、出棧一次。
        gaps = s["gaps"]
        while gaps and sign * (bar[field + "_r"] - gaps[-1]["near_r"]) <= 0:
            gaps.pop()
        if bar["seq"] - s["touch"] >= 2:
            first = bars[-1 - 2]
            far_field = "high" if side == "long" else "low"
            if sign * (bar[field + "_r"] - first[far_field + "_r"]) > 0:
                gaps.append({"near": bar[field], "near_r": bar[field + "_r"],
                             "first": first, "third": bar})
        # [D6] [E1] 首根嚴格破位即消耗，不等第二根或另一個失衡。
        if sign * (bar["close_r"] - s["break_r"]) <= 0:
            return None
        self.waiting = None
        if not gaps or ctx.position is not None or ctx.order is not None:
            return None
        gap = gaps[-1]
        entry, entry_r = gap["near"], gap["near_r"]
        # [S1] [S2] 信號線簡單 ATR，原始結構極值外加緩衝後凍結。
        a = self.get_atr(bars)
        stop = s["extreme"] - sign * self.params["stop_atr"] * a
        stop_r = ctx.round_price(stop)
        risk = sign * (entry - stop)
        risk_r = ctx.round_price(risk)
        # [E3] 只檢查已選最新 FVG 近端，失敗不改選。
        if (sign * (bar["close_r"] - entry_r) <= 0
                or sign * (entry_r - stop_r) <= 0 or risk_r <= 0):
            return None
        # [X1] [X3] 固定止盈，持倉只由引擎固定止損止盈出場。
        target = entry + sign * self.params["reward_risk"] * risk
        snapshot = self.snapshot(ctx, s, gap, a, entry, stop, risk, target)
        self.pending = s["id"]
        self.frames["M1"]["last"] = ctx.now.value
        # [E2] [E3] [P1] 原始價限價回撤、基礎倉位比例、當日時段終點。
        return PlaceOrder(kind="limit", direction=side, price=entry, stop=stop,
                          target=target, size_factor=self.params["size_factor"],
                          expire_at=expiry, indicators=snapshot)

    def snapshot(self, ctx, setting, gap, a, entry, stop, risk, target):
        """只在提交指令時展開核對資料；快照不作判斷輸入。"""
        result = {}

        def value(name, raw, rounded=None):
            result[name] = float(raw)
            result[name + "_r"] = ctx.round_price(raw) if rounded is None else rounded

        def record(name, bar):
            for f in ("open", "high", "low", "close"):
                value(name + f, bar[f], bar[f + "_r"])

        def points(prefix, pairs):
            for field, pair in pairs.items():
                for label, point in zip(("_prev", ""), pair):
                    value(prefix + field + label, point["value"], point["value_r"])
                    for j, witness in enumerate(point["witness"]):
                        record(prefix + field + label + "_neighbour_" + str(j) + "_", witness)

        # [D1] [D3] [D5] 當前及觸區時凍結的兩組高低點與確認鄰線。
        points("hfour_swing_", {f: self.frames["H4"][f][-2:] for f in ("high", "low")})
        points("touch_hfour_", setting["touch_trend"])
        points("touch_swing_", setting["pairs"])
        # [D2] [D4] 建區的前線 ATR 輸入、推進線及所突破擺點。
        poi = setting["poi"]
        for j, bar in enumerate(poi["evidence"]):
            record("poi_source_" + str(j) + "_", bar)
        for j, bar in enumerate(poi["point"]["witness"]):
            record("poi_swing_neighbour_" + str(j) + "_", bar)
        value("poi_structure", poi["point"]["value"], poi["point"]["value_r"])
        for name, raw in poi["metrics"].items():
            value(name, raw, poi["metrics_r"][name])
        value("poi_low", poi["low"], poi["low_r"])
        value("poi_high", poi["high"], poi["high_r"])
        # [D6] [D7] 保留觸區、缺口形成、其後未回補及止損極值的輸入。
        bars = self.frames["M5"]["bars"]
        start = min(setting["touch"], setting["extreme_seq"],
                    bars[-1]["seq"] - self.params["atr_period"] - 1)
        for bar in bars[max(0, start - bars[0]["seq"]):]:
            record("mfive_" + str(bar["seq"]) + "_", bar)
        record("", bars[-1])
        for f in ("open", "high", "low", "close"):
            value(f + "_prev", bars[-2][f], bars[-2][f + "_r"])
        record("fvg_first_", gap["first"])
        record("fvg_third_", gap["third"])
        value("break_line", setting["break"], setting["break_r"])
        value("structure_extreme", setting["extreme"], setting["extreme_r"])
        value("atr", a)
        value("atr_prev", self.get_atr(bars[:-1]))
        for name, raw in (("entry", entry), ("stop", stop), ("risk_distance", risk), ("target", target)):
            value(name, raw)
        # [F4] 本次周五單向週判斷所見的已收盤 D1。
        for j, bar in enumerate(self.frames["D1"]["bars"]):
            record("daily_" + str(j) + "_", bar)
        return result

    def cancel_pending(self, ctx, direction, allowed):
        # [F4] [D8] 撤單優先，本次不建替代掛單。
        order = ctx.order
        poi = self.pois[order.direction]
        cancel = (not allowed or direction != order.direction or poi is None
                  or not poi["valid"] or poi["id"] != self.pending)
        # [X2] [X3] 只讀掛單提交後新收盤 M1；已成交時不走撤單分支。
        for bar in self.collect_new_bars(ctx, "M1", self.params["mone_history"]):
            if bar["closed"] <= order.signal_time.value or order.target is None:
                continue
            target = ctx.round_price(order.target)
            cancel = cancel or (bar["high_r"] >= target if order.direction == "long"
                                else bar["low_r"] <= target)
        return cancel

    def on_bar(self, ctx):
        # [D1] [F4] 僅固定 M5 判定；不宣告其他可調週期。
        if ctx.timeframe != "M5":
            return None
        p = self.params
        for tf in ("H4", "H1", "D1"):
            count = p["daily_history"] if tf == "D1" else p["history_bars"]
            for bar in self.collect_new_bars(ctx, tf, count):
                self.append(ctx, tf, bar, count)
        new = self.collect_new_bars(ctx, "M5", p["history_bars"])
        if not new:
            return None
        if not self.initialized:
            for bar in new:
                self.append(ctx, "M5", bar, p["history_bars"])
            self.initialize(ctx.now.value)
            new = [b for b in new if b["closed"] == ctx.now.value]
            already_appended = True
        else:
            already_appended = False
        # [F4] 所需 H4/H1/M5/D1 窗口須完整；M1 只於掛單期間比較。
        ready = all(len(self.frames[tf]["bars"]) == p["history_bars"] for tf in ("H4", "H1"))
        ready = ready and len(self.frames["D1"]["bars"]) == p["daily_history"]
        direction = self.trend()
        allowed, expiry = self.time_filter(ctx)
        allowed = allowed and ready
        # [D8] [S2] [X3] 持倉不建立設定、不修改固定止損止盈。
        if ctx.position is not None:
            self.waiting = None
            self.pending = None
        cancel = False
        if ctx.order is not None:
            cancel = self.cancel_pending(ctx, direction, allowed)
            self.waiting = None
        else:
            self.pending = None
        for bar in new:
            if not already_appended:
                self.append(ctx, "M5", bar, p["history_bars"])
            full = len(self.frames["M5"]["bars"]) == p["history_bars"]
            permit = allowed and full and not cancel
            self.waiting_valid(direction, permit)
            self.touch(ctx, bar, direction, permit)
            if self.waiting is not None:
                instruction = self.signal(ctx, bar, expiry)
                if instruction is not None:
                    return instruction
        if cancel:
            return CancelOrder("趨勢、區域、時段或目標先到條件撤單")
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
