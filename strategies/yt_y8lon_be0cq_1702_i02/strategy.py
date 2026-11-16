"""H4 缺口、雙水平清掃與固定風險倍數掛單；僅實現本目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "context_bars": 30,
    "swing_span": 2,
    "atr_period": 14,
    "equal_tolerance": 0.1,
    "zone_distance_atr": 1,
    "stop_buffer": 0.1,
    "reward_risk": 3,
    "size_factor": 1,
}


class Strategy:
    title = "H4 缺口方向與流動性清掃：固定三倍風險止盈"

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

        self.params = p
        # [D8] 所需數據表的初始門檻；三根 FVG 用結構性計數表示。
        self.need = max(p["context_bars"], p["atr_period"] + 2,
                        p["swing_span"] * 2 + 1, 2 + 1)
        # [S3] 基本信息的固定單位：一點等於價格 0.01，並非可調參數。
        self.stop_offset = p["stop_buffer"] * float("0.01")
        # [D8] 每次回測獨立初始化，歷史資料只由 ctx.bars 逐根輸入。
        self.last_close_time = None
        self.n_seen = 0
        self.history = []
        self.true_ranges = []
        self.true_range_total = 0.0
        self.swing_highs = []
        self.swing_lows = []
        self.zones = []
        self.latest_fvg = {"long": None, "short": None}
        self.setup = None
        self.order_zone = None

    def put_value(self, ctx, snap, name, value):
        """僅記錄原值和比較精度，不從快照取數作判斷。"""
        snap[name] = float(value)
        snap[name + "_r"] = ctx.round_price(float(value))

    def put_bar(self, snap, prefix, bar):
        """記錄已看見的一根 K 線；時間和根數不是價格。"""
        for field in ("open_px", "high", "low", "close"):
            snap[prefix + field] = bar[field]
            snap[prefix + field + "_r"] = bar[field + "_r"]
        snap[prefix + "seq"] = bar["seq"]
        snap[prefix + "open_time"] = str(bar["open_time"])
        snap[prefix + "close_time"] = str(bar["close_time"])

    def put_zone(self, ctx, snap, prefix, zone):
        """所選區域的形成值、返回證據及形成後收盤極值。"""
        snap[prefix + "kind"] = zone["kind"]
        snap[prefix + "direction"] = zone["direction"]
        snap[prefix + "formed_seq"] = zone["formed_seq"]
        snap[prefix + "invalid"] = zone["invalid"]
        self.put_value(ctx, snap, prefix + "lower", zone["lower"])
        self.put_value(ctx, snap, prefix + "upper", zone["upper"])
        for index, bar in enumerate(zone["formation"]):
            self.put_bar(snap, prefix + f"formation_{index}_", bar)
            if zone["kind"] == "VI":
                self.put_value(ctx, snap, prefix + f"body_{index}_lower",
                               min(bar["open_px"], bar["close"]))
                self.put_value(ctx, snap, prefix + f"body_{index}_upper",
                               max(bar["open_px"], bar["close"]))
        for suffix in ("min_close", "max_close", "min_close_prev", "max_close_prev"):
            if zone[suffix] is not None:
                self.put_value(ctx, snap, prefix + suffix, zone[suffix])
        if zone["return_bar"] is not None:
            self.put_bar(snap, prefix + "return_", zone["return_bar"])
            self.put_bar(snap, prefix + "return_prev_", zone["return_prev"])

    def new_zone(self, ctx, kind, direction, lower, upper, formation):
        # [D3] [D4] 邊界用原值保存，另存比較用的取整值；形成後不縮減。
        return {
            "kind": kind, "direction": direction,
            "lower": lower, "upper": upper,
            "lower_r": ctx.round_price(lower), "upper_r": ctx.round_price(upper),
            "formed_seq": formation[-1]["seq"],
            "first_seq": formation[0]["seq"],
            "middle_seq": formation[-2]["seq"],
            "formation": formation,
            "invalid": False, "return_bar": None, "return_prev": None,
            "min_close": None, "max_close": None,
            "min_close_prev": None, "max_close_prev": None,
        }

    def advance(self, ctx, bar):
        """[D8] 每根已看見的新 K 僅推進一次；不重建舊區域或舊擺點。"""
        p = self.params
        previous = self.history[-1] if self.history else None
        # [D5] 前一根 ATR 在加入本根真實波幅之前取得。
        bar["atr_prev"] = (self.true_range_total / p["atr_period"]
                           if len(self.true_ranges) == p["atr_period"] else None)
        if previous is not None:
            true_range = max(bar["high"] - bar["low"],
                             abs(bar["high"] - previous["close"]),
                             abs(bar["low"] - previous["close"]))
            self.true_ranges.append(true_range)
            self.true_range_total += true_range
            if len(self.true_ranges) > p["atr_period"]:
                self.true_range_total -= self.true_ranges.pop(0)
        bar["atr"] = (self.true_range_total / p["atr_period"]
                      if len(self.true_ranges) == p["atr_period"] else None)
        self.history.append(bar)
        if len(self.history) > self.need:
            self.history.pop(0)
        window_start = bar["seq"] - p["context_bars"] + 1

        # [D6] [D7] 舊區域只加入本根事件；不掃描形成後的整段歷史。
        for zone in self.zones:
            zone["min_close_prev"] = zone["min_close"]
            zone["max_close_prev"] = zone["max_close"]
            if zone["min_close"] is None:
                zone["min_close"] = bar["close"]
                zone["max_close"] = bar["close"]
            else:
                zone["min_close"] = min(zone["min_close"], bar["close"])
                zone["max_close"] = max(zone["max_close"], bar["close"])
            beyond = (bar["close_r"] < zone["lower_r"] if zone["direction"] == "long"
                      else bar["close_r"] > zone["upper_r"])
            zone["invalid"] = zone["invalid"] or beyond
            if zone["kind"] == "FVG" and zone["return_bar"] is None:
                intersects = (bar["high_r"] >= zone["lower_r"]
                              and bar["low_r"] <= zone["upper_r"])
                returns = (bar["close_r"] > zone["upper_r"] if zone["direction"] == "long"
                           else bar["close_r"] < zone["lower_r"])
                if intersects and returns:
                    zone["return_bar"] = bar
                    zone["return_prev"] = previous

        # [D6] 背景要求全部三根在窗口內；本根形成的 FVG 尚不能作本根背景。
        for direction in ("long", "short"):
            latest = self.latest_fvg[direction]
            if latest is not None and latest["first_seq"] < window_start:
                self.latest_fvg[direction] = None
        background = dict(self.latest_fvg)
        # [D7] 活設定的清掃不早於 window_start，候選形成必須更晚。
        # 保留 formed_seq >= window_start 亦完整涵蓋 D6 的背景區域。
        self.zones = [zone for zone in self.zones if zone["formed_seq"] >= window_start]

        # [D5] 只確認本根剛完成右側參照的中心，對已取整的鄰根作向量比較。
        span = p["swing_span"]
        width = span * 2 + 1
        self.swing_highs = [s for s in self.swing_highs if s["first_seq"] >= window_start]
        self.swing_lows = [s for s in self.swing_lows if s["first_seq"] >= window_start]
        if len(self.history) >= width:
            segment = self.history[-width:]
            center = segment[span]
            high_r = np.array([item["high_r"] for item in segment])
            low_r = np.array([item["low_r"] for item in segment])
            high_refs = np.concatenate((high_r[:span], high_r[span + 1:]))
            low_refs = np.concatenate((low_r[:span], low_r[span + 1:]))
            swing = {"first_seq": segment[0]["seq"], "center_seq": center["seq"],
                     "confirmed_seq": bar["seq"], "bars": segment}
            if np.all(high_r[span] > high_refs):
                self.swing_highs.append({**swing, "price": center["high"]})
            if np.all(low_r[span] < low_refs):
                self.swing_lows.append({**swing, "price": center["low"]})

        # [D4] 每根只檢查新形成的兩根 VI；先登記 VI，供 D7 逆序時優先同時的 FVG。
        if previous is not None:
            a_lower = min(previous["open_px"], previous["close"])
            a_upper = max(previous["open_px"], previous["close"])
            b_lower = min(bar["open_px"], bar["close"])
            b_upper = max(bar["open_px"], bar["close"])
            intersects = (previous["high_r"] >= bar["low_r"]
                          and bar["high_r"] >= previous["low_r"])
            if intersects:
                if ctx.round_price(b_lower) > ctx.round_price(a_upper):
                    self.zones.append(self.new_zone(ctx, "VI", "long", a_upper, b_lower,
                                                    [previous, bar]))
                elif ctx.round_price(b_upper) < ctx.round_price(a_lower):
                    self.zones.append(self.new_zone(ctx, "VI", "short", b_upper, a_lower,
                                                    [previous, bar]))

        # [D3] 每根只檢查剛收盤的三根；B 不另加實體或訂單塊條件。
        if len(self.history) >= 2 + 1:
            first, middle = self.history[-(2 + 1)], self.history[-2]
            zone = None
            if bar["low_r"] > first["high_r"]:
                zone = self.new_zone(ctx, "FVG", "long", first["high"], bar["low"],
                                     [first, middle, bar])
            elif bar["high_r"] < first["low_r"]:
                zone = self.new_zone(ctx, "FVG", "short", bar["high"], first["low"],
                                     [first, middle, bar])
            if zone is not None:
                self.zones.append(zone)
                self.latest_fvg[zone["direction"]] = zone
        return background

    def preceding_pair(self, swings, sequence):
        # [D5] 排除在清掃 K 本身才確認的擺點，僅取清掃開始前最近兩個。
        pair = []
        for swing in reversed(swings):
            if swing["confirmed_seq"] < sequence:
                pair.append(swing)
                if len(pair) == 2:
                    break
        return pair

    def detect_setup(self, ctx, bar, background):
        # [E1] [D5] [D6] 反向穿越、順向返回與雙水平清掃缺一不可。
        bullish, bearish = background["long"], background["short"]
        atr_previous = bar["atr_prev"]
        if bullish is None or bearish is None or atr_previous is None:
            return None
        if ctx.round_price(atr_previous) <= 0:
            return None
        tolerance = atr_previous * self.params["equal_tolerance"]
        tolerance_r = ctx.round_price(tolerance)
        high_pair = self.preceding_pair(self.swing_highs, bar["seq"])
        low_pair = self.preceding_pair(self.swing_lows, bar["seq"])
        direction, pair = None, None

        # [E2] 取原始雙高計算價差、最大值和最小值，再分別取整比較。
        if len(high_pair) == 2:
            first, second = high_pair[0]["price"], high_pair[1]["price"]
            high_background = (bullish["invalid"] and bar["close_r"] < bullish["lower_r"]
                               and bearish["return_bar"] is not None and not bearish["invalid"])
            if (high_background and ctx.round_price(abs(first - second)) <= tolerance_r
                    and bar["high_r"] > ctx.round_price(max(first, second))
                    and bar["open_px_r"] <= ctx.round_price(min(first, second))
                    and bar["close_r"] < ctx.round_price(min(first, second))
                    and bar["close_r"] < bar["open_px_r"]):
                direction, pair = "short", high_pair

        # [E3] 完全對稱的雙低影線清掃；與 E2 的收開關係互斥。
        if len(low_pair) == 2:
            first, second = low_pair[0]["price"], low_pair[1]["price"]
            low_background = (bearish["invalid"] and bar["close_r"] > bearish["upper_r"]
                              and bullish["return_bar"] is not None and not bullish["invalid"])
            if (low_background and ctx.round_price(abs(first - second)) <= tolerance_r
                    and bar["low_r"] < ctx.round_price(min(first, second))
                    and bar["open_px_r"] >= ctx.round_price(max(first, second))
                    and bar["close_r"] > ctx.round_price(max(first, second))
                    and bar["close_r"] > bar["open_px_r"]):
                direction, pair = "long", low_pair
        if direction is None:
            return None

        # [S1] [S2] [S3] 原始清掃極值加減點數；不提前取整送單價格。
        extreme = bar["high"] if direction == "short" else bar["low"]
        stop = extreme + self.stop_offset if direction == "short" else extreme - self.stop_offset
        # 清掃時使用過的比較數，留待 E5 隨開倉掛單提交。
        snap = {}
        self.put_bar(snap, "sweep_", bar)
        self.put_bar(snap, "sweep_prev_", self.history[-2])
        self.put_value(ctx, snap, "sweep_atr_prev", atr_previous)
        self.put_value(ctx, snap, "sweep_atr", bar["atr"])
        self.put_value(ctx, snap, "equal_limit", tolerance)
        self.put_value(ctx, snap, "swing_difference", abs(pair[0]["price"] - pair[1]["price"]))
        self.put_value(ctx, snap, "swing_min", min(item["price"] for item in pair))
        self.put_value(ctx, snap, "swing_max", max(item["price"] for item in pair))
        for index, swing in enumerate(pair):
            self.put_value(ctx, snap, f"swing_{index}", swing["price"])
            snap[f"swing_{index}_confirmed_seq"] = swing["confirmed_seq"]
            for offset, reference in enumerate(swing["bars"]):
                self.put_bar(snap, f"swing_{index}_reference_{offset}_", reference)
        self.put_zone(ctx, snap, "background_bullish_", bullish)
        self.put_zone(ctx, snap, "background_bearish_", bearish)
        self.put_value(ctx, snap, "sweep_extreme", extreme)
        self.put_value(ctx, snap, "stop", stop)
        # [D7] [D8] 新設定先暫存；既有設定與掛單尚未被覆蓋。
        return {"direction": direction, "sweep_seq": bar["seq"],
                "sweep_time": bar["close_time"], "extreme": extreme,
                "stop": stop, "used": False, "snapshot": snap}

    def select_zone(self, ctx, bar):
        # [D7] [F1] 只選設定方向、清掃之後形成且未永久失效的候選。
        setup = self.setup
        atr_previous = bar["atr_prev"]
        if atr_previous is None or ctx.round_price(atr_previous) <= 0:
            return None, {}
        distance_limit = atr_previous * self.params["zone_distance_atr"]
        limit_r, stop_r = ctx.round_price(distance_limit), ctx.round_price(setup["stop"])
        checks = {}
        # [D7] 時間逆序且同根 FVG 後登記，故第一個合格者正是規定的優先者。
        for index, zone in enumerate(reversed(self.zones)):
            if (zone["direction"] != setup["direction"] or zone["invalid"]
                    or zone["formed_seq"] <= setup["sweep_seq"]):
                continue
            if zone["kind"] == "FVG" and zone["middle_seq"] < setup["sweep_seq"]:
                continue
            entry = zone["lower"] if setup["direction"] == "short" else zone["upper"]
            entry_r = zone["lower_r"] if setup["direction"] == "short" else zone["upper_r"]
            distance = abs(bar["close"] - entry)
            distance_r = ctx.round_price(distance)
            prefix = f"candidate_{index}_"
            self.put_value(ctx, checks, prefix + "price", entry)
            self.put_value(ctx, checks, prefix + "distance", distance)
            self.put_value(ctx, checks, prefix + "distance_limit", distance_limit)
            # [D7] [S3] 近端在回撤方向，止損在虧損方向；等於止損不可用。
            correct_side = (bar["close_r"] < entry_r and stop_r > entry_r
                            if setup["direction"] == "short"
                            else bar["close_r"] > entry_r and stop_r < entry_r)
            if correct_side and distance_r <= limit_r:
                return zone, checks
        return None, checks

    def decide(self, ctx, bar, background):
        # [D8] [S3] [X2] 持倉時僅更新市場狀態，保留原有止損、止盈。
        if ctx.position is not None:
            self.setup = None
            self.order_zone = None
            return None
        # [D8] 先評估當根清掃，但先不覆蓋舊掛單所屬設定。
        new_setup = self.detect_setup(ctx, bar, background)
        cancellation = None
        if self.setup is not None:
            age = bar["seq"] - self.setup["sweep_seq"]
            stop_r = ctx.round_price(self.setup["stop"])
            # [F2] 相等即失效；年齡以實際已收盤 H4 根數累計。
            stop_reached = (bar["close_r"] >= stop_r if self.setup["direction"] == "short"
                            else bar["close_r"] <= stop_r)
            expired = age >= self.params["context_bars"] or stop_reached
            if ctx.order is not None:
                if expired or self.order_zone["invalid"] or new_setup is not None:
                    cancellation = CancelOrder(reason="設定到期、止損失效、區域失效或新設定替換")
                    self.setup = None
                    self.order_zone = None
            elif expired:
                self.setup = None
                self.order_zone = None
        # [D8] 舊設定處理完才登記新設定，同向清掃亦替換。
        if new_setup is not None:
            self.setup = new_setup
        # [E5] 發撤單的本次判定不能同時再掛單。
        if cancellation is not None:
            return cancellation
        if ctx.order is not None:
            return None
        self.order_zone = None
        # [F2] [D8] 被拒、未成交或已平倉都不令 used 回復。
        if self.setup is None or self.setup["used"]:
            return None
        zone, checks = self.select_zone(ctx, bar)
        if zone is None:
            return None
        # [E4] [E5] 確認候選後即發近端回撤掛單，後續觸價由引擎處理。
        direction = self.setup["direction"]
        entry = zone["lower"] if direction == "short" else zone["upper"]
        stop = self.setup["stop"]
        # [X1] [X2] 目標錨定掛單原價與初始止損原價，成交後不再更改。
        risk = abs(entry - stop)
        target_distance = self.params["reward_risk"] * risk
        target = entry - target_distance if direction == "short" else entry + target_distance
        snap = dict(self.setup["snapshot"])
        snap.update(checks)
        self.put_bar(snap, "", bar)
        self.put_bar(snap, "prev_", self.history[-2])
        self.put_value(ctx, snap, "atr_prev", bar["atr_prev"])
        self.put_value(ctx, snap, "atr", bar["atr"])
        self.put_value(ctx, snap, "distance", abs(bar["close"] - entry))
        self.put_value(ctx, snap, "distance_limit",
                       bar["atr_prev"] * self.params["zone_distance_atr"])
        self.put_value(ctx, snap, "entry", entry)
        self.put_value(ctx, snap, "stop", stop)
        self.put_value(ctx, snap, "risk", risk)
        self.put_value(ctx, snap, "target", target)
        self.put_zone(ctx, snap, "entry_zone_", zone)
        snap["setup_age"] = bar["seq"] - self.setup["sweep_seq"]
        snap["context_bars"] = self.params["context_bars"]
        # [D8] 發出即已用；不設引擎自動到期，以免改變 F2 的撤單時點。
        self.setup["used"] = True
        self.order_zone = zone
        # [P1] 平台基礎倉位乘固定比例，無方向或輸贏調整。
        return PlaceOrder(kind="limit", direction=direction, price=entry, stop=stop,
                          target=target, size_factor=self.params["size_factor"], indicators=snap)

    def on_bar(self, ctx):
        # [D1] 僅 H4 判定，未宣告任何可調優的其他週期。
        if ctx.timeframe != "H4":
            raise ValueError("本策略只允許 H4 判定")
        frame = ctx.bars("H4", self.need)
        if len(frame) == 0:
            return None
        # [D2] 各列一次轉成 NumPy；中間價原值計算，不在 pandas 逐根索引。
        mid = {field: (frame[f"bid_{field}"].to_numpy(dtype=float)
                       + frame[f"ask_{field}"].to_numpy(dtype=float)) / 2
               for field in ("open", "high", "low", "close")}
        close_times = frame["close_time"].to_numpy()
        open_times = frame["open_time"].to_numpy()
        if self.last_close_time is None:
            indices = np.arange(len(frame))
        else:
            indices = np.flatnonzero(close_times > self.last_close_time)
        instruction = None
        for index in indices:
            self.n_seen += 1
            bar = {"seq": self.n_seen, "open_time": open_times[index],
                   "close_time": close_times[index]}
            for field in ("open", "high", "low", "close"):
                key = "open_px" if field == "open" else field
                bar[key] = float(mid[field][index])
                bar[key + "_r"] = ctx.round_price(bar[key])
            background = self.advance(ctx, bar)
            self.last_close_time = close_times[index]
            # [D8] 歷史只初始化背景；足夠根數後僅剛收盤 K 能產生設定。
            if index == len(frame) - 1 and self.n_seen >= self.need:
                instruction = self.decide(ctx, bar, background)
        return instruction
