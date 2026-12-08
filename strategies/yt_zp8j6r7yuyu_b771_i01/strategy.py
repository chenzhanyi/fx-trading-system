"""日線方向、H4 支阻轉換與 EMA、H1 突破回測；只按同目錄規則單實現。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open


DEFAULTS = {
    "swing_span": 2,
    "daily_lookback": 20,
    "zone_lookback": 120,
    "micro_lookback": 48,
    "zone_tests": 2,
    "ema_period": 50,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "rsi_period": 14,
    "rsi_upper": 70,
    "rsi_lower": 30,
    "atr_period": 14,
    "zone_atr_band": 0.5,
    "retest_atr_band": 0.1,
    "body_fraction": 0.6,
    "stop_atr_buffer": 0.5,
    "trail_atr_buffer": 0.3,
    "partial_fraction": 0.5,
    "size_factor": 1.0,
    "lot_step": 0.01,
    "min_lot": 0.01,
}
RANGES = {'swing_span': (1, 3), 'daily_lookback': (15, 30), 'zone_lookback': (90, 150), 'micro_lookback': (36, 72), 'zone_tests': (2, 4), 'ema_period': (40, 65), 'macd_fast': (8, 16), 'macd_slow': (20, 34), 'macd_signal': (6, 12), 'rsi_period': (10, 20), 'rsi_upper': (65, 80), 'rsi_lower': (20, 35), 'atr_period': (10, 20), 'zone_atr_band': (0.3, 0.75), 'retest_atr_band': (0.05, 0.2), 'body_fraction': (0.5, 0.75), 'stop_atr_buffer': (0.25, 0.75), 'trail_atr_buffer': (0.15, 0.45), 'partial_fraction': (0.3, 0.7), 'size_factor': (0.5, 1.0)}

# [X2] 一個 H1 的分鐘數；由時間單位換算，並非可調參數。
M1_PER_H1 = int(np.timedelta64(1, "h") / np.timedelta64(1, "m"))
# [D3] RSI 使用 0 至 100 的百分比尺度。
RSI_SCALE = 100


def ema_state():
    # [D3] 每條 EMA 各自累積第一批完整輸入。
    return {"count": 0, "total": 0.0, "value": None, "previous": None}


def ema_step(state, value, period):
    # [D3] SMA 初始化，之後遞推；不隨回看窗口重設。
    state["previous"] = state["value"]
    if state["value"] is None:
        state["count"] += 1
        state["total"] += value
        if state["count"] == period:
            state["value"] = state["total"] / period
    else:
        state["value"] += (value - state["value"]) * (2 / (period + 1))


def period_state(lookback):
    # [D2] buffer 僅留確認下一個擺點所需鄰根；擺點另按中心窗口保留。
    return {
        "lookback": lookback, "last_time": None, "index": -1,
        "current": None, "previous": None, "buffer": [],
        "highs": [], "lows": [], "ordered_highs": [], "ordered_lows": [],
        "price_records": {"highs": {}, "lows": {}},
        "new_swings": [], "indicators": {}, "indicators_prev": {},
        "ema": ema_state(), "fast": ema_state(), "slow": ema_state(),
        "signal": ema_state(), "change_count": 0, "gain": 0.0, "loss": 0.0,
        "atr_count": 0, "tr_total": 0.0, "atr": None,
        "direction": 0, "direction_snapshot": {},
    }


def price_snapshot(ctx, values):
    # [D1] 快照與判斷分開；每個價格值同時保留原值及平台取整值。
    result = {}
    for name, value in values.items():
        if value is not None:
            result[name] = float(value)
            result[name + "_r"] = ctx.round_price(value)
    return result


def candle_snapshot(state, prefix):
    # [D1] 保存當根及前根實際見到的原始價與比較價。
    result = {}
    for suffix, candle in (("", state["current"]), ("_prev", state["previous"])):
        if candle is not None:
            for name in ("open_px", "high", "low", "close", "bid_close", "ask_close"):
                result[prefix + name + suffix] = candle[name]
                result[prefix + name + suffix + "_r"] = candle[name + "_r"]
            result[prefix + "open_time" + suffix] = str(candle["open_time"])
            result[prefix + "close_time" + suffix] = str(candle["close_time"])
    return result


class Strategy:
    title = "日線方向、H4 支阻轉換與 EMA、H1 突破回測波段策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = dict(DEFAULTS)
        for name, value in params.items():
            if name not in RANGES:
                default = p[name]
                if isinstance(default, bool):
                    valid = value is default
                else:
                    valid = (isinstance(value, (int, float)) and not isinstance(value, bool)
                             and value == default)
                if not valid:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            whole_number = isinstance(lower, int) and isinstance(upper, int)
            numeric_type = int if whole_number else (int, float)
            if isinstance(value, bool) or not isinstance(value, numeric_type):
                expected = "整數" if whole_number else "數值"
                raise ValueError(f"{name} 只接受{expected}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")
            p[name] = value
        self.params = p
        # [D1] [D2] [D3] 所有跨判定狀態均在唯一初始化鉤子顯式建立。
        self.daily = period_state(p["daily_lookback"])
        self.h4 = period_state(p["zone_lookback"])
        self.h1 = period_state(p["micro_lookback"])
        self.zones = {"long": None, "short": None}
        self.setup = None
        self.setup_invalidated = False
        self.last_decision_time = None
        # [E4] 指令至實際成交間保存第一目標，不把發單當作成交。
        self.entry_plan = None
        self.position_key = None
        self.trade_target = None
        self.target_touched = False
        self.target_snapshot = {}
        self.partial_done = False
        self.partial_time = None
        # [S4] 已掃描事件與待生效事件分開保存，拒單不丟失候選。
        self.trail_candidate = None
        self.trail_pending = []
        self.trail_processed_time = None
        self.trail_sent = None
        self.trail_snapshot = {}

    def clear_trade(self):
        # [S4] [X2] 一筆持倉結束，清除其目標、成交階段與改單狀態。
        self.position_key = None
        self.trade_target = None
        self.target_touched = False
        self.target_snapshot = {}
        self.partial_done = False
        self.partial_time = None
        self.trail_candidate = None
        self.trail_pending = []
        self.trail_processed_time = None
        self.trail_sent = None
        self.trail_snapshot = {}

    def sync_position(self, ctx):
        # [E4] [X2] 只以可見持倉及實際部分平倉記錄確認成交。
        pos = ctx.position
        if pos is None:
            self.clear_trade()
            self.entry_plan = None
            return
        if self.position_key != pos.entry_time:
            plan = self.entry_plan
            self.clear_trade()
            self.position_key = pos.entry_time
            self.trade_target = None if plan is None else plan["target"]
            self.entry_plan = None
        if not self.partial_done and pos.partial_exits:
            self.partial_done = True
            self.partial_time = pos.partial_exits[0].time

    def update_indicators(self, state, kind, candle):
        # [D3] 每次只消費本週期一根新收盤輸入。
        p = self.params
        prior = state["current"]
        state["indicators_prev"] = dict(state["indicators"])
        if kind == "D1":
            ema_step(state["fast"], candle["close"], p["macd_fast"])
            ema_step(state["slow"], candle["close"], p["macd_slow"])
            if state["fast"]["value"] is not None and state["slow"]["value"] is not None:
                macd = state["fast"]["value"] - state["slow"]["value"]
                ema_step(state["signal"], macd, p["macd_signal"])
                state["indicators"]["macd"] = macd
                state["indicators"]["signal"] = state["signal"]["value"]
            if prior is not None:
                change = candle["close"] - prior["close"]
                # [D3] 漲跌量與 TR 皆為原值公式；取整只用於交易條件比較。
                gain, loss = max(change, 0), max(-change, 0)
                if state["change_count"] < p["rsi_period"]:
                    state["gain"] += gain
                    state["loss"] += loss
                    state["change_count"] += 1
                    if state["change_count"] == p["rsi_period"]:
                        state["gain"] /= p["rsi_period"]
                        state["loss"] /= p["rsi_period"]
                else:
                    state["gain"] = (state["gain"] * (p["rsi_period"] - 1) + gain) / p["rsi_period"]
                    state["loss"] = (state["loss"] * (p["rsi_period"] - 1) + loss) / p["rsi_period"]
            if state["change_count"] == p["rsi_period"]:
                gain, loss = state["gain"], state["loss"]
                if loss == 0:
                    rsi = RSI_SCALE if gain > 0 else RSI_SCALE / 2
                elif gain == 0:
                    rsi = 0
                else:
                    rsi = RSI_SCALE - RSI_SCALE / (1 + gain / loss)
                state["indicators"]["rsi"] = rsi
        elif kind == "H4":
            ema_step(state["ema"], candle["close"], p["ema_period"])
            state["indicators"]["ema"] = state["ema"]["value"]
            if prior is not None:
                tr = max(candle["high"] - candle["low"],
                         abs(candle["high"] - prior["close"]),
                         abs(candle["low"] - prior["close"]))
                if state["atr"] is None:
                    state["atr_count"] += 1
                    state["tr_total"] += tr
                    if state["atr_count"] == p["atr_period"]:
                        state["atr"] = state["tr_total"] / p["atr_period"]
                else:
                    state["atr"] = (state["atr"] * (p["atr_period"] - 1) + tr) / p["atr_period"]
            state["indicators"]["atr"] = state["atr"]

    def confirm_swings(self, state, candle):
        # [D2] 新根只確認一個中心，從不重掃歷史候選。
        span = self.params["swing_span"]
        buffer = state["buffer"]
        buffer.append(candle)
        if len(buffer) > 2 * span + 1:
            buffer.pop(0)
        if len(buffer) == 2 * span + 1:
            center = buffer[span]
            high_ok, low_ok = True, True
            for offset, neighbor in enumerate(buffer):
                if offset != span:
                    high_ok = high_ok and center["high_r"] > neighbor["high_r"]
                    low_ok = low_ok and center["low_r"] < neighbor["low_r"]
            for field, confirmed, group, ordered in (
                ("high", high_ok, "highs", "ordered_highs"),
                ("low", low_ok, "lows", "ordered_lows"),
            ):
                if confirmed:
                    swing = {
                        "kind": field, "index": center["index"],
                        "center_time": center["close_time"],
                        "confirmed": candle["close_time"],
                        "price": center[field], "price_r": center[field + "_r"],
                        "atr": state["atr"],
                        "atr_prev": state["indicators_prev"].get("atr"),
                    }
                    state[group].append(swing)
                    state["new_swings"].append(swing)
                    insertion = int(np.searchsorted(state[ordered], swing["price"]))
                    state[ordered].insert(insertion, swing["price"])
                    state["price_records"][group].setdefault(swing["price"], []).append(swing)
        # [D2] 窗口依中心根的序號，額外左鄰根不屬窗口。
        first = candle["index"] - state["lookback"] + 1
        for group, ordered in (("highs", "ordered_highs"), ("lows", "ordered_lows")):
            while state[group] and state[group][0]["index"] < first:
                expired = state[group].pop(0)
                state[ordered].remove(expired["price"])
                records = state["price_records"][group][expired["price"]]
                records.pop(0)
                if not records:
                    del state["price_records"][group][expired["price"]]

    def update_direction(self, ctx):
        # [F1] [F2] 最新兩高與兩低必須嚴格同向。
        state = self.daily
        previous_direction = state["direction"]
        direction, snap = 0, {}
        if len(state["highs"]) >= 2 and len(state["lows"]) >= 2:
            high_prev, high = state["highs"][-2:]
            low_prev, low = state["lows"][-2:]
            if high["price_r"] > high_prev["price_r"] and low["price_r"] > low_prev["price_r"]:
                direction = 1
            elif high["price_r"] < high_prev["price_r"] and low["price_r"] < low_prev["price_r"]:
                direction = -1
            snap = price_snapshot(ctx, {
                "daily_swing_high": high["price"], "daily_swing_high_prev": high_prev["price"],
                "daily_swing_low": low["price"], "daily_swing_low_prev": low_prev["price"],
            })
        state["direction"] = direction
        state["direction_snapshot"] = snap
        # [D5] 即使同次還有後續資料，也不重用已被方向變化清除的上下文。
        if self.setup is not None and previous_direction != direction:
            self.setup_invalidated = True

    def test_count(self, ctx, ordered, center, width_r):
        # [D4] 排序表增量維護；二分找出取整後距離合格區間，避免候選間巢狀重掃。
        split = int(np.searchsorted(ordered, center))
        left, right = 0, split
        while left < right:
            middle = (left + right) // 2
            if ctx.round_price(center - ordered[middle]) <= width_r:
                right = middle
            else:
                left = middle + 1
        lower = left
        left, right = split, len(ordered)
        while left < right:
            middle = (left + right) // 2
            if ctx.round_price(ordered[middle] - center) <= width_r:
                left = middle + 1
            else:
                right = middle
        return left - lower

    def invalidate_zone(self, direction):
        # [D4] [D5] 舊區失效或被取代時，其入場事件一併作廢。
        old = self.zones[direction]
        if old is not None and self.setup is not None:
            if self.setup["direction"] == direction and self.setup["zone_time"] == old["time"]:
                self.setup_invalidated = True
        self.zones[direction] = None

    def first_edge(self, ctx, prices, shift, threshold, strict):
        # [D4] 邊界隨中心價單調，二分定位本根實際跨越的候選區間。
        left, right = 0, len(prices)
        while left < right:
            middle = (left + right) // 2
            edge_r = ctx.round_price(prices[middle] + shift)
            advance = edge_r <= threshold if strict else edge_r < threshold
            if advance:
                left = middle + 1
            else:
                right = middle
        return left

    def update_zones(self, ctx):
        # [D4] 只在新 H4 收盤時推進區域生命週期。
        state, p, r = self.h4, self.params, ctx.round_price
        candle, previous = state["current"], state["previous"]
        for direction in ("long", "short"):
            zone = self.zones[direction]
            if zone is not None:
                expired = candle["index"] - zone["index"] >= p["zone_lookback"]
                broken = (candle["close_r"] < r(zone["center"] - zone["width"]) if direction == "long"
                          else candle["close_r"] > r(zone["center"] + zone["width"]))
                if expired or broken:
                    self.invalidate_zone(direction)
        atr = state["atr"]
        if previous is None or atr is None or r(atr) <= 0:
            return
        width = p["zone_atr_band"] * atr
        width_r = r(width)
        for direction, group, ordered in (
            ("long", "highs", "ordered_highs"), ("short", "lows", "ordered_lows"),
        ):
            # [D4] 從增量價格索引定位跨越區間，不逐根重掃全部歷史候選。
            prices = state[ordered]
            if direction == "long":
                if candle["close_r"] <= previous["close_r"]:
                    continue
                first = self.first_edge(ctx, prices, width, previous["close_r"], False)
                last = self.first_edge(ctx, prices, width, candle["close_r"], False)
            else:
                if candle["close_r"] >= previous["close_r"]:
                    continue
                first = self.first_edge(ctx, prices, -width, candle["close_r"], True)
                last = self.first_edge(ctx, prices, -width, previous["close_r"], True)
            crossed_prices = set(prices[first:last])
            candidates = [swing for price in crossed_prices for swing in state["price_records"][group][price]]
            candidates.sort(key=lambda item: item["index"], reverse=True)
            # [D4] 同根多個合格中心採中心時刻最晚者；測試次數用二分取得。
            for swing in candidates:
                center = swing["price"]
                count = self.test_count(ctx, state[ordered], center, width_r)
                if count < p["zone_tests"]:
                    continue
                snap = candle_snapshot(state, "zone_h4_")
                snap.update(price_snapshot(ctx, {
                    "zone_center": center, "zone_width": width,
                    "zone_upper": center + width, "zone_lower": center - width,
                    "zone_atr": atr, "zone_atr_prev": state["indicators_prev"].get("atr"),
                }))
                snap["zone_tests"] = count
                snap["zone_tests_required"] = p["zone_tests"]
                # 快照列出本區中心對各已確認測試點的距離；僅登記成功時生成。
                for offset, test_price in enumerate(state[ordered]):
                    snap.update(price_snapshot(ctx, {
                        f"zone_test_price_{offset}": test_price,
                        f"zone_test_distance_{offset}": abs(test_price - center),
                    }))
                self.invalidate_zone(direction)
                self.zones[direction] = {
                    "center": center, "width": width, "time": candle["close_time"],
                    "index": candle["index"], "snapshot": snap,
                }
                break

    def advance(self, ctx, state, kind, need):
        # [D1] 每次只從 ctx 取規則指定最小窗口，過濾後才轉換新增的價格資料。
        frame = ctx.bars(kind, need)
        state["new_swings"] = []
        if len(frame) == 0:
            return
        close_times = frame["close_time"].to_numpy()
        fresh = close_times <= ctx.now
        if state["last_time"] is not None:
            fresh = fresh & (close_times > state["last_time"])
        if not np.any(fresh):
            return
        columns = ["bid_open", "ask_open", "bid_high", "ask_high", "bid_low", "ask_low", "bid_close", "ask_close"]
        prices = frame[columns].to_numpy(dtype=float)[fresh]
        mid = (prices[:, ::2] + prices[:, 1::2]) / 2
        starts = frame["open_time"].to_numpy()[fresh]
        ends = close_times[fresh]
        for offset in range(len(ends)):
            candle = {"open_time": starts[offset], "close_time": ends[offset], "index": state["index"] + 1}
            for field, value in zip(("open_px", "high", "low", "close"), mid[offset]):
                candle[field] = float(value)
                candle[field + "_r"] = ctx.round_price(value)
            for field, value in zip(("bid_close", "ask_close"), prices[offset, -2:]):
                candle[field] = float(value)
                candle[field + "_r"] = ctx.round_price(value)
            self.update_indicators(state, kind, candle)
            state["previous"] = state["current"]
            state["current"] = candle
            state["index"] = candle["index"]
            state["last_time"] = candle["close_time"]
            self.confirm_swings(state, candle)
            if kind == "D1":
                self.update_direction(ctx)
            elif kind == "H4":
                self.update_zones(ctx)

    def recent_micro(self, group, before):
        # [E2] 排除本根才確認的擺點；窗口已由 D2 按當根中心範圍裁剪。
        result = []
        for swing in reversed(self.h1[group]):
            if swing["confirmed"] < before:
                result.append(swing)
                if len(result) == 2:
                    break
        return result

    def record_breakout(self, ctx):
        # [E1] [E2] 觸區後才可登記突破；突破事實和數值固定至回測。
        setup, state, p = self.setup, self.h1, self.params
        candle, previous = state["current"], state["previous"]
        highs = self.recent_micro("highs", candle["close_time"])
        lows = self.recent_micro("lows", candle["close_time"])
        atr = self.h4["atr"]
        if len(highs) < 2 or len(lows) < 2 or previous is None or atr is None or ctx.round_price(atr) <= 0:
            return
        high, high_prev = highs
        low, low_prev = lows
        direction = setup["direction"]
        level = high["price"] if direction == "long" else low["price"]
        level_r = ctx.round_price(level)
        body = candle["close"] - candle["open_px"] if direction == "long" else candle["open_px"] - candle["close"]
        body_required = p["body_fraction"] * (candle["high"] - candle["low"])
        if direction == "long":
            structure = high["price_r"] < high_prev["price_r"] and low["price_r"] < low_prev["price_r"]
            crossed = candle["close_r"] > candle["open_px_r"] and candle["close_r"] > level_r and previous["close_r"] <= level_r
        else:
            structure = high["price_r"] > high_prev["price_r"] and low["price_r"] > low_prev["price_r"]
            crossed = candle["close_r"] < candle["open_px_r"] and candle["close_r"] < level_r and previous["close_r"] >= level_r
        if not (structure and crossed and candle["high_r"] > candle["low_r"]
                and ctx.round_price(body) >= ctx.round_price(body_required)):
            return
        snap = candle_snapshot(state, "break_h1_")
        snap.update(price_snapshot(ctx, {
            "micro_high": high["price"], "micro_high_prev": high_prev["price"],
            "micro_low": low["price"], "micro_low_prev": low_prev["price"],
            "break_level": level, "break_body": body, "break_body_required": body_required,
            "break_atr": atr, "break_atr_prev": self.h4["indicators_prev"].get("atr"),
            "retest_tolerance": p["retest_atr_band"] * atr,
        }))
        snap["body_fraction"] = p["body_fraction"]
        setup.update({"stage": "retest", "level": level, "time": candle["close_time"],
                      "tolerance": p["retest_atr_band"] * atr})
        setup["snapshot"].update(snap)

    def confirm_entry(self, ctx, setup):
        # [E4] 回測事件先消耗；濾網失敗或開倉被拒均不得重用。
        self.setup = None
        p, r = self.params, ctx.round_price
        direction = setup["direction"]
        candle = self.h1["current"]
        indicators = self.daily["indicators"]
        macd, signal, rsi = indicators.get("macd"), indicators.get("signal"), indicators.get("rsi")
        atr = self.h4["atr"]
        # [F1] [F2] [F3] [F4] 所需指標與方向均須可用。
        if macd is None or signal is None or rsi is None or atr is None or r(atr) <= 0:
            return None
        if direction == "long":
            filters = self.daily["direction"] == 1 and r(macd) > r(signal) and rsi < p["rsi_upper"]
            stop_swings, entry_px = self.h4["lows"], candle["ask_close"]
        else:
            filters = self.daily["direction"] == -1 and r(macd) < r(signal) and rsi > p["rsi_lower"]
            stop_swings, entry_px = self.h4["highs"], candle["bid_close"]
        # [F5] 觸區記錄所屬區在本次確認時仍須有效。
        zone = self.zones[direction]
        if not filters or zone is None or zone["time"] != setup["zone_time"]:
            return None
        target = setup["target"]
        # [F6] 已確認擺點列表已依 zone_lookback 裁剪，目標則沿用觸區原值。
        if not stop_swings or target is None:
            return None
        stop_swing = stop_swings[-1]
        # [S1] [S2] 止損公式使用原值，提交亦保持原值。
        stop = (stop_swing["price"] - p["stop_atr_buffer"] * atr if direction == "long"
                else stop_swing["price"] + p["stop_atr_buffer"] * atr)
        if direction == "long":
            valid_prices = r(stop) < r(entry_px) and r(target) > r(entry_px)
        else:
            valid_prices = r(stop) > r(entry_px) and r(target) < r(entry_px)
        if not valid_prices:
            return None
        snap = dict(setup["snapshot"])
        snap.update(candle_snapshot(self.h1, "h1_"))
        snap.update(candle_snapshot(self.daily, "daily_"))
        snap.update(candle_snapshot(self.h4, "h4_"))
        snap.update(self.daily["direction_snapshot"])
        prev = self.daily["indicators_prev"]
        snap.update(price_snapshot(ctx, {
            "macd": macd, "signal": signal, "macd_prev": prev.get("macd"), "signal_prev": prev.get("signal"),
            "atr": atr, "atr_prev": self.h4["indicators_prev"].get("atr"),
            "stop_swing": stop_swing["price"], "initial_stop": stop,
            "entry_reference": entry_px, "first_target": target,
            "retest_upper": setup["level"] + setup["tolerance"],
            "retest_lower": setup["level"] - setup["tolerance"],
        }))
        snap.update({"rsi": rsi, "rsi_prev": prev.get("rsi"), "rsi_upper": p["rsi_upper"],
                     "rsi_lower": p["rsi_lower"], "daily_direction": self.daily["direction"],
                     "zone_break_time": str(setup["zone_time"]), "break_time": str(setup["time"])})
        self.entry_plan = {"target": target}
        # [E1] [E3] [E4] [P1] 目標不交給引擎全平；僅由 X2 消費。
        return Open(direction, stop=stop, size_factor=p["size_factor"], indicators=snap)

    def seek_entry(self, ctx):
        # [D5] 方向、區域的清除在本次停止舊上下文，下一次才重新尋找觸區。
        if self.setup_invalidated:
            self.setup = None
            return None
        direction_value = self.daily["direction"]
        direction = "long" if direction_value == 1 else "short"
        zone = self.zones[direction] if direction_value != 0 else None
        if self.setup is not None:
            if direction_value == 0 or self.setup["direction"] != direction or zone is None or zone["time"] != self.setup["zone_time"]:
                self.setup = None
                return None
        if zone is None:
            return None
        candle, r = self.h1["current"], ctx.round_price
        if self.setup is None:
            self.setup = {"direction": direction, "zone_time": zone["time"], "stage": "touch",
                          "target": None, "snapshot": dict(zone["snapshot"])}
        setup = self.setup
        if candle["open_time"] < zone["time"]:
            return None
        if setup["stage"] == "touch":
            # [D5] [F5] 第一次同時滿足價格觸區及 EMA 共振時固定目標。
            ema = self.h4["indicators"].get("ema")
            if ema is None:
                return None
            upper, lower = zone["center"] + zone["width"], zone["center"] - zone["width"]
            distance = abs(ema - zone["center"])
            if not (candle["high_r"] >= r(lower) and candle["low_r"] <= r(upper) and r(distance) <= r(zone["width"])):
                return None
            targets = self.h4["highs"] if direction == "long" else self.h4["lows"]
            setup["target"] = targets[-1]["price"] if targets else None
            setup["stage"] = "breakout"
            setup["snapshot"].update(candle_snapshot(self.h1, "touch_h1_"))
            setup["snapshot"].update(price_snapshot(ctx, {
                "touch_ema": ema, "touch_ema_prev": self.h4["indicators_prev"].get("ema"),
                "touch_ema_distance": distance, "touch_first_target": setup["target"],
            }))
            setup["snapshot"]["touch_time"] = str(candle["close_time"])
        if setup["stage"] == "breakout":
            self.record_breakout(ctx)
            return None
        # [D5] [E3] 只在突破之後的另一根 H1 檢查失效與回測。
        if candle["close_time"] <= setup["time"]:
            return None
        upper, lower = setup["level"] + setup["tolerance"], setup["level"] - setup["tolerance"]
        invalid = candle["close_r"] < r(lower) if direction == "long" else candle["close_r"] > r(upper)
        if invalid:
            self.setup = None
            return None
        if candle["open_time"] < setup["time"]:
            return None
        overlaps = candle["low_r"] <= r(upper) and candle["high_r"] >= r(lower)
        confirms = (candle["close_r"] > r(setup["level"]) and candle["close_r"] > candle["open_px_r"]
                    if direction == "long" else
                    candle["close_r"] < r(setup["level"]) and candle["close_r"] < candle["open_px_r"])
        if overlaps and confirms:
            return self.confirm_entry(ctx, setup)
        return None

    def collect_trailing(self, ctx):
        # [S3] [S4] 修改生效後才完成對應事件；新擺點僅從本次增量事件取用。
        pos, r, p = ctx.position, ctx.round_price, self.params
        if self.trail_sent is not None and r(pos.stop) == r(self.trail_sent):
            if self.trail_pending:
                self.trail_processed_time = self.trail_pending[-1]["confirmed"]
            self.trail_candidate = None
            self.trail_pending = []
            self.trail_sent = None
            self.trail_snapshot = {}
        if not self.partial_done or ctx.now <= self.partial_time:
            return
        needed_kind = "low" if pos.direction == "long" else "high"
        for swing in self.h4["new_swings"]:
            if swing["kind"] != needed_kind or swing["confirmed"] <= self.partial_time:
                continue
            atr = swing["atr"]
            if atr is None or r(atr) <= 0:
                continue
            raw = (swing["price"] - p["trail_atr_buffer"] * atr if pos.direction == "long"
                   else swing["price"] + p["trail_atr_buffer"] * atr)
            base = pos.stop if self.trail_candidate is None else self.trail_candidate
            # [S4] 原值 max/min 屬明定候選公式；發單及越價條件另按取整值比較。
            candidate = max(base, raw) if pos.direction == "long" else min(base, raw)
            improved = r(candidate) > r(pos.stop) if pos.direction == "long" else r(candidate) < r(pos.stop)
            if not improved:
                self.trail_processed_time = swing["confirmed"]
                continue
            self.trail_pending.append(swing)
            self.trail_candidate = candidate
            prefix = "trail_" + str(swing["index"]) + "_"
            self.trail_snapshot.update(price_snapshot(ctx, {
                prefix + "swing": swing["price"], prefix + "atr": atr,
                prefix + "atr_prev": swing["atr_prev"], prefix + "raw_stop": raw,
                prefix + "base_stop": base, prefix + "candidate": candidate,
            }))
            self.trail_snapshot[prefix + "confirmed"] = str(swing["confirmed"])

    def check_target(self, ctx, previous_decision):
        # [X1] [X2] 僅首次減倉前讀 M1，已觸及後保留標誌並重試。
        if self.target_touched or self.trade_target is None:
            return
        pos, r = ctx.position, ctx.round_price
        frame = ctx.bars("M1", M1_PER_H1)
        if len(frame) == 0 or previous_decision is None:
            return
        starts, ends = frame["open_time"].to_numpy(), frame["close_time"].to_numpy()
        eligible = (starts >= pos.entry_time) & (ends > previous_decision) & (ends <= ctx.now)
        indices = np.flatnonzero(eligible)
        if len(indices) == 0:
            return
        field = "bid_high" if pos.direction == "long" else "ask_low"
        prices = frame[field].to_numpy(dtype=float)
        # [D1] [X2] 先取整再找極值；極值觸及等價於逐根任一觸及。
        rounded_prices = np.fromiter((r(value) for value in prices[indices]), dtype=float, count=len(indices))
        offset = int(np.argmax(rounded_prices) if pos.direction == "long" else np.argmin(rounded_prices))
        index = int(indices[offset])
        extreme, target = float(prices[index]), self.trade_target
        touched = r(extreme) >= r(target) if pos.direction == "long" else r(extreme) <= r(target)
        if touched:
            self.target_touched = True
            values = {"target_m1_extreme": extreme, "first_target": target}
            if index > 0:
                values["target_m1_extreme_prev"] = float(prices[index - 1])
            self.target_snapshot = price_snapshot(ctx, values)
            self.target_snapshot["target_m1_open_time"] = str(starts[index])
            self.target_snapshot["target_m1_close_time"] = str(ends[index])
            self.target_snapshot["target_previous_decision"] = str(previous_decision)
            self.target_snapshot["actual_entry_time"] = str(pos.entry_time)

    def manage_position(self, ctx, previous_decision):
        # [D5] 持倉時一律清除待入場事件；方向不參與出場。
        self.setup = None
        self.collect_trailing(ctx)
        pos, r = ctx.position, ctx.round_price
        snap = candle_snapshot(self.h1, "h1_")
        snap.update(price_snapshot(ctx, {"position_stop": pos.stop, "trail_candidate": self.trail_candidate}))
        snap.update(self.trail_snapshot)
        if self.partial_time is not None:
            snap["partial_fill_time"] = str(self.partial_time)
        candidate = self.trail_candidate
        improves = candidate is not None and (r(candidate) > r(pos.stop) if pos.direction == "long" else r(candidate) < r(pos.stop))
        if improves:
            # [X4] [X5] 已越過改善後候選時先全平，優先於減倉與改單。
            candle = self.h1["current"]
            crossed = candle["bid_close_r"] <= r(candidate) if pos.direction == "long" else candle["ask_close_r"] >= r(candidate)
            if crossed:
                return Close("X4 候選止損越價", indicators=snap)
        if not self.partial_done:
            self.check_target(ctx, previous_decision)
            if self.target_touched:
                # [X2] [X3] 每次發單前重算欲平手數；過小時直接全平。
                p = self.params
                close_lots = math.floor(pos.lots * p["partial_fraction"] / p["lot_step"]) * p["lot_step"]
                fraction = 1 if close_lots < p["min_lot"] else p["partial_fraction"]
                snap.update(self.target_snapshot)
                snap.update({"position_lots": pos.lots, "desired_close_lots": close_lots,
                             "lot_step": p["lot_step"], "min_lot": p["min_lot"],
                             "partial_fraction": p["partial_fraction"], "close_fraction": fraction})
                return Close("X2 第一目標", fraction=fraction, indicators=snap)
        # [S3] [S4] [X5] 候選原值持續保留，遭拒後下一次重新檢查越價再重試。
        if improves:
            self.trail_sent = candidate
            return Modify(stop=candidate)
        return None

    def on_bar(self, ctx):
        # [D1] 本策略只允許 EURUSD / H1，不宣告可切換判定週期。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "H1":
            raise ValueError("規則單限定 EURUSD 與 H1")
        if self.last_decision_time is not None and ctx.now <= self.last_decision_time:
            return None
        previous_decision = self.last_decision_time
        self.last_decision_time = ctx.now
        self.setup_invalidated = False
        self.sync_position(ctx)
        p = self.params
        # [D1] [D3] 按 D1、H4、H1 順序推進，初始化僅消費當次已取得資料。
        self.advance(ctx, self.daily, "D1", max(p["daily_lookback"] + p["swing_span"],
                                               p["macd_slow"] + p["macd_signal"] - 1, p["rsi_period"] + 1))
        self.advance(ctx, self.h4, "H4", max(p["zone_lookback"] + p["swing_span"],
                                           p["ema_period"], p["atr_period"] + 1))
        self.advance(ctx, self.h1, "H1", p["micro_lookback"] + p["swing_span"])
        candle = self.h1["current"]
        if candle is None or candle["close_time"] != ctx.now:
            return None
        # [X5] 跨日、跨周末延續；每次最多回傳一項管理動作。
        if ctx.position is not None:
            return self.manage_position(ctx, previous_decision)
        # [D5] 歷史僅重建擺點及 H4 區；H1 事件只從本次最新一根開始登記。
        return self.seek_entry(ctx)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
