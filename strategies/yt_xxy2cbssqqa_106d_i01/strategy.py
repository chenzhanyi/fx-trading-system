"""清掃訂單塊與反轉缺口確認；僅實現同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "swing_span": 2,
    "context_bars": 20,
    "execution_bars": 120,
    "wait_bars": 30,
    "stop_buffer": 1,
    "position_fraction": 1,
}

# [S3] 基本信息規定的價格單位，並非額外策略參數。
POINT_VALUE = float("0.01")


class Strategy:
    title = "清掃訂單塊與反轉缺口確認"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value != default):
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            p[name] = default

        self.params = p
        # [D1] 所需數據表的最小回看；執行週期固定，不宣告調優週期。
        self.context_need = p["context_bars"] + 2 * p["swing_span"] + 1
        self.execution_need = max(p["execution_bars"] + 2 * p["swing_span"], 2 + 1)
        self.execution_history_need = max(2 * p["swing_span"] + 1, 2 + 1)
        self.first_time = None
        self.context_last_close = None
        self.context_next_close = None
        self.context_available = 0
        self.context_sequence = -1
        self.context_rows = []
        self.context_highs = []
        self.context_lows = []
        self.context_latest_high = None
        self.context_latest_low = None
        self.execution_last_close = None
        self.execution_sequence = -1
        self.execution_rows = []
        self.execution_latest_high = None
        self.execution_latest_low = None
        self.liquidity_highs = []
        self.liquidity_lows = []
        self.sweep_candidate = None
        self.block = None
        self.gap = None

    def collect_rows(self, ctx, frame, first, background):
        """[D1] 一次取出各欄的 NumPy 視圖，只換算新增的已收盤資料。"""
        rounder = ctx.round_price
        highs = (frame["bid_high"].to_numpy()[first:]
                 + frame["ask_high"].to_numpy()[first:]) / 2
        lows = (frame["bid_low"].to_numpy()[first:]
                + frame["ask_low"].to_numpy()[first:]) / 2
        bids = frame["bid_close"].to_numpy()[first:]
        asks = frame["ask_close"].to_numpy()[first:]
        closes = (bids + asks) / 2
        starts = frame["open_time"].to_numpy(dtype="datetime64[ns]")[first:]
        ends = frame["close_time"].to_numpy(dtype="datetime64[ns]")[first:]
        if background:
            openings = (frame["bid_open"].to_numpy()[first:]
                        + frame["ask_open"].to_numpy()[first:]) / 2
        rows = []
        for index in range(len(highs)):
            high_px, low_px, close_px = float(highs[index]), float(lows[index]), float(closes[index])
            row = {
                "open_time": starts[index], "close_time": ends[index],
                "high": high_px, "high_r": rounder(high_px),
                "low": low_px, "low_r": rounder(low_px),
                "close": close_px, "close_r": rounder(close_px),
                "bid_close": float(bids[index]), "ask_close": float(asks[index]),
            }
            if background:
                row["open_px"] = float(openings[index])
                row["open_px_r"] = rounder(row["open_px"])
            rows.append(row)
        return rows

    def confirm_swings(self, rows):
        # [D2] 只確認本根剛補齊右側資料的中心；不重掃舊中心。
        span = self.params["swing_span"]
        width = 2 * span + 1
        if len(rows) < width:
            return None, None
        window = tuple(rows[-width:])
        center = window[span]
        neighbors = window[:span] + window[span + 1:]
        is_high = all(center["high_r"] > row["high_r"] for row in neighbors)
        is_low = all(center["low_r"] < row["low_r"] for row in neighbors)
        if not (is_high or is_low):
            return None, None
        swing = {
            "row": center,
            "sequence": center["sequence"],
            "confirmed_at": rows[-1]["close_time"],
            "window": window,
        }
        return swing if is_high else None, swing if is_low else None

    def update_context(self, ctx, now):
        # [D1] 未到下一個背景收盤時刻時，沒有新的 M15 可供比較。
        if self.context_next_close is not None and now < self.context_next_close:
            return
        frame = ctx.bars("M15", self.context_need)
        self.context_available = len(frame)
        if not len(frame):
            return
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        first = 0 if self.context_last_close is None else int(
            np.searchsorted(times, self.context_last_close, side="right"))
        if first == len(frame):
            return
        for row in self.collect_rows(ctx, frame, first, True):
            self.context_sequence += 1
            row["sequence"] = self.context_sequence
            self.context_rows.append(row)
            if len(self.context_rows) > self.context_need:
                self.context_rows.pop(0)

            # [D1] 首次判定以前的資料只建參考值，不回放清掃與設定。
            if row["close_time"] >= self.first_time:
                self.context_events(row)

            high_swing, low_swing = self.confirm_swings(self.context_rows)
            if high_swing is not None:
                self.context_latest_high = high_swing
            if low_swing is not None:
                self.context_latest_low = low_swing
            # [D2] 此處保留以本根為基準的中心範圍，供下一根清掃使用。
            earliest = self.context_sequence - self.params["swing_span"] - self.params["context_bars"] + 1
            if (self.context_latest_high is not None
                    and self.context_latest_high["sequence"] < earliest):
                self.context_latest_high = None
            if (self.context_latest_low is not None
                    and self.context_latest_low["sequence"] < earliest):
                self.context_latest_low = None

            # [D3] 單調佇列維護下一根所需的此前 context_bars 根極值。
            boundary = self.context_sequence - self.params["context_bars"]
            while self.context_highs and self.context_highs[0]["sequence"] <= boundary:
                self.context_highs.pop(0)
            while self.context_lows and self.context_lows[0]["sequence"] <= boundary:
                self.context_lows.pop(0)
            while self.context_highs and self.context_highs[-1]["high_r"] <= row["high_r"]:
                self.context_highs.pop()
            while self.context_lows and self.context_lows[-1]["low_r"] >= row["low_r"]:
                self.context_lows.pop()
            self.context_highs.append(row)
            self.context_lows.append(row)
            self.context_last_close = row["close_time"]
            self.context_next_close = row["close_time"] + (row["close_time"] - row["open_time"])

    def context_events(self, row):
        # [D3] 清掃先於候選失效及結構突破；雙向清掃只清除候選。
        if self.context_sequence >= self.params["context_bars"]:
            low_reference = self.context_lows[0]
            high_reference = self.context_highs[0]
            bullish = row["low_r"] < low_reference["low_r"] < row["close_r"]
            bearish = row["high_r"] > high_reference["high_r"] > row["close_r"]
            if bullish or bearish:
                self.sweep_candidate = None
                if bullish != bearish:
                    direction = 1 if bullish else -1
                    structure = self.context_latest_high if bullish else self.context_latest_low
                    # [D4] 只用清掃開盤時已確認、以前根為檢索基準的擺點。
                    earliest = self.context_sequence - self.params["swing_span"] - self.params["context_bars"]
                    if (structure is not None and structure["sequence"] >= earliest
                            and structure["confirmed_at"] <= row["open_time"]):
                        previous_window = self.context_rows[-self.params["context_bars"] - 2:-2]
                        self.sweep_candidate = {
                            "direction": direction, "row": row,
                            "previous": self.context_rows[-2], "structure": structure,
                            "low_reference": low_reference, "high_reference": high_reference,
                            "low_reference_prev": min(previous_window, key=lambda item: item["low_r"])
                            if previous_window else None,
                            "high_reference_prev": max(previous_window, key=lambda item: item["high_r"])
                            if previous_window else None,
                        }

        candidate = self.sweep_candidate
        if candidate is None:
            return
        # [D4] 新清掃更新後，先判失效；等於清掃極值不失效。
        bullish = candidate["direction"] == 1
        sweep_row = candidate["row"]
        if ((bullish and row["close_r"] < sweep_row["low_r"])
                or (not bullish and row["close_r"] > sweep_row["high_r"])):
            self.sweep_candidate = None
            return
        previous = self.context_rows[-2]
        structure_row = candidate["structure"]["row"]
        level = structure_row["high_r"] if bullish else structure_row["low_r"]
        crossed = (row["close_r"] > level and previous["close_r"] <= level) if bullish else (
            row["close_r"] < level and previous["close_r"] >= level)
        if crossed:
            # [D4] 首次突破立即消耗；找不到反向組也不重用候選。
            self.sweep_candidate = None
            self.create_block(candidate, row, previous)

    def create_block(self, candidate, row, previous):
        # [D5] 只在突破時掃一次有限窗口，取最後反向連續組。
        bullish = candidate["direction"] == 1
        preceding = self.context_rows[:-1][-self.params["context_bars"]:]
        last = None
        for index in range(len(preceding) - 1, -1, -1):
            item = preceding[index]
            opposite = item["close_r"] < item["open_px_r"] if bullish else (
                item["close_r"] > item["open_px_r"])
            if opposite:
                last = index
                break
        if last is None:
            return
        first = last
        while first > 0:
            item = preceding[first - 1]
            opposite = item["close_r"] < item["open_px_r"] if bullish else (
                item["close_r"] > item["open_px_r"])
            if not opposite:
                break
            first -= 1
        group = tuple(preceding[first:last + 1])
        lower_row = min(group, key=lambda item: item["low_r"])
        upper_row = max(group, key=lambda item: item["high_r"])
        self.block = {
            "direction": candidate["direction"], "generated_at": row["close_time"],
            "lower": lower_row["low"], "lower_r": lower_row["low_r"],
            "upper": upper_row["high"], "upper_r": upper_row["high_r"],
            "candidate": candidate, "break_row": row, "break_previous": previous,
            "group": group, "touch_sequence": None, "touch_row": None,
            "touch_previous": None, "search_after": tuple(preceding[last + 1:]),
            "group_boundary": preceding[first - 1] if first > 0 else None,
        }
        # [D5] [E1] 新塊替換舊塊，回踩與缺口一起清除；不恢復舊塊。
        self.gap = None

    def update_execution_references(self, row):
        # [D2] [X3] 新根推進中心窗口，流動性被影線觸及即永久移除。
        self.execution_sequence += 1
        row["sequence"] = self.execution_sequence
        self.execution_rows.append(row)
        if len(self.execution_rows) > self.execution_history_need:
            self.execution_rows.pop(0)
        earliest = self.execution_sequence - self.params["swing_span"] - self.params["execution_bars"] + 1
        while self.liquidity_highs and self.liquidity_highs[0]["sequence"] < earliest:
            self.liquidity_highs.pop(0)
        while self.liquidity_lows and self.liquidity_lows[0]["sequence"] < earliest:
            self.liquidity_lows.pop(0)
        # [X3] 未取走擺高按時間遞減、擺低遞增；每個擺點只進出一次。
        while self.liquidity_highs and row["high_r"] >= self.liquidity_highs[-1]["row"]["high_r"]:
            self.liquidity_highs.pop()
        while self.liquidity_lows and row["low_r"] <= self.liquidity_lows[-1]["row"]["low_r"]:
            self.liquidity_lows.pop()
        high_swing, low_swing = self.confirm_swings(self.execution_rows)
        if high_swing is not None:
            self.execution_latest_high = high_swing
            self.liquidity_highs.append(high_swing)
        if low_swing is not None:
            self.execution_latest_low = low_swing
            self.liquidity_lows.append(low_swing)
        if (self.execution_latest_high is not None
                and self.execution_latest_high["sequence"] < earliest):
            self.execution_latest_high = None
        if (self.execution_latest_low is not None
                and self.execution_latest_low["sequence"] < earliest):
            self.execution_latest_low = None

    def execution_events(self, ctx, row, available, now):
        block = self.block
        if block is None:
            return None
        bullish = block["direction"] == 1
        # [D6] [F1] 先判穿透，再回踩、期限、反轉；已持倉也只停用設定。
        invalid = row["close_r"] < block["lower_r"] if bullish else row["close_r"] > block["upper_r"]
        if invalid:
            self.block = None
            self.gap = None
            return None
        previous = self.execution_rows[-2] if len(self.execution_rows) >= 2 else None
        if block["touch_sequence"] is not None:
            age = self.execution_sequence - block["touch_sequence"]
            if age > self.params["wait_bars"]:
                self.block = None
                self.gap = None
                return None
        elif (row["open_time"] >= block["generated_at"]
                and row["high_r"] >= block["lower_r"] and row["low_r"] <= block["upper_r"]):
            block["touch_sequence"] = self.execution_sequence
            block["touch_row"] = row
            block["touch_previous"] = previous

        # [D8] 先核對上一根留下的缺口；回踩前或同根越過只消耗缺口。
        gap = self.gap
        if gap is not None and previous is not None:
            crossed = (row["close_r"] > gap["upper_r"] and previous["close_r"] <= gap["upper_r"]) if bullish else (
                row["close_r"] < gap["lower_r"] and previous["close_r"] >= gap["lower_r"])
            if crossed:
                self.gap = None
                if block["touch_sequence"] is not None:
                    age = self.execution_sequence - block["touch_sequence"]
                    if 1 <= age <= self.params["wait_bars"]:
                        # [D8] 消耗前的設定用於核對；不論是否發單都停用整塊。
                        instruction = self.make_entry(ctx, block, gap, row, previous, available, now)
                        self.block = None
                        self.gap = None
                        return instruction

        # [D7] [D8] 再登記本根形成的最新回調方向三根缺口。
        if len(self.execution_rows) >= 2 + 1 and row["close_time"] > block["generated_at"]:
            first = self.execution_rows[-(2 + 1)]
            if bullish and first["low_r"] > row["high_r"]:
                self.gap = {
                    "lower": row["high"], "lower_r": row["high_r"],
                    "upper": first["low"], "upper_r": first["low_r"],
                    "first": first, "third": row, "previous": previous,
                }
            elif not bullish and first["high_r"] < row["low_r"]:
                self.gap = {
                    "lower": first["high"], "lower_r": first["high_r"],
                    "upper": row["low"], "upper_r": row["low_r"],
                    "first": first, "third": row, "previous": previous,
                }
        return None

    def price_snapshot(self, snapshot, name, value, rounded):
        # [D1] 只記錄實際資料；快照不回流到判斷。
        snapshot[name] = value
        snapshot[name + "_r"] = rounded

    def bar_snapshot(self, snapshot, prefix, row, previous=None):
        # [D1] 當根及前根的原值與平台取整值成對保留。
        for field in ("open_px", "high", "low", "close"):
            if field in row:
                self.price_snapshot(snapshot, prefix + field, row[field], row[field + "_r"])
            if previous is not None and field in previous:
                self.price_snapshot(snapshot, prefix + field + "_prev", previous[field], previous[field + "_r"])
        snapshot[prefix + "time"] = str(row["close_time"])
        if previous is not None:
            snapshot[prefix + "time_prev"] = str(previous["close_time"])

    def swing_snapshot(self, snapshot, prefix, swing):
        # [D2] 擺點中心、確認時刻與左右側比較資料，只在發單時展開。
        center = swing["row"]
        self.bar_snapshot(snapshot, prefix, center)
        snapshot[prefix + "confirmed_at"] = str(swing["confirmed_at"])
        for index, item in enumerate(swing["window"]):
            for field in ("high", "low"):
                self.price_snapshot(snapshot, prefix + "neighbor_" + str(index) + "_" + field,
                                    item[field], item[field + "_r"])

    def entry_snapshot(self, ctx, block, gap, row, previous, stop_swing, target_swing,
                       stop, target, stop_r, target_r, bid_r, ask_r, options):
        # [E1] [E4] 核對清掃、結構、訂單塊、回踩、缺口及本次越過的完整證據鏈。
        snapshot = {}
        self.bar_snapshot(snapshot, "", row, previous)
        for field, rounded in (("bid_close", bid_r), ("ask_close", ask_r)):
            self.price_snapshot(snapshot, field, row[field], rounded)
            self.price_snapshot(snapshot, field + "_prev", previous[field], ctx.round_price(previous[field]))
        for prefix, item in (("block_", block), ("gap_", gap)):
            for field in ("lower", "upper"):
                self.price_snapshot(snapshot, prefix + field, item[field], item[field + "_r"])
                self.price_snapshot(snapshot, prefix + field + "_prev", item[field], item[field + "_r"])
        candidate = block["candidate"]
        self.bar_snapshot(snapshot, "sweep_", candidate["row"], candidate["previous"])
        for field in ("high", "low"):
            reference = candidate[field + "_reference"]
            self.price_snapshot(snapshot, "sweep_reference_" + field, reference[field], reference[field + "_r"])
            reference_prev = candidate[field + "_reference_prev"]
            if reference_prev is not None:
                self.price_snapshot(snapshot, "sweep_reference_" + field + "_prev",
                                    reference_prev[field], reference_prev[field + "_r"])
        self.swing_snapshot(snapshot, "structure_swing_", candidate["structure"])
        structure_field = "high" if block["direction"] == 1 else "low"
        structure_row = candidate["structure"]["row"]
        for suffix in ("", "_prev"):
            self.price_snapshot(snapshot, "structure" + suffix,
                                structure_row[structure_field], structure_row[structure_field + "_r"])
        self.bar_snapshot(snapshot, "break_", block["break_row"], block["break_previous"])
        for index, item in enumerate(block["group"]):
            self.bar_snapshot(snapshot, "block_group_" + str(index) + "_", item)
        for index, item in enumerate(block["search_after"]):
            for field in ("open_px", "close"):
                self.price_snapshot(snapshot, "block_search_" + str(index) + "_" + field,
                                    item[field], item[field + "_r"])
        if block["group_boundary"] is not None:
            for field in ("open_px", "close"):
                item = block["group_boundary"]
                self.price_snapshot(snapshot, "block_boundary_" + field, item[field], item[field + "_r"])
        self.bar_snapshot(snapshot, "touch_", block["touch_row"], block["touch_previous"])
        self.bar_snapshot(snapshot, "fvg_first_", gap["first"])
        self.bar_snapshot(snapshot, "fvg_third_", gap["third"], gap["previous"])
        self.swing_snapshot(snapshot, "stop_swing_", stop_swing)
        self.swing_snapshot(snapshot, "target_swing_", target_swing)
        self.price_snapshot(snapshot, "stop", stop, stop_r)
        self.price_snapshot(snapshot, "target", target, target_r)
        # [X3] 也記錄被方向價位條件排除的未取走擺點，供核對篩選。
        candidates = self.liquidity_highs if block["direction"] == 1 else self.liquidity_lows
        field = "high" if block["direction"] == 1 else "low"
        for index, item in enumerate(candidates):
            self.price_snapshot(snapshot, "liquidity_candidate_" + str(index),
                                item["row"][field], item["row"][field + "_r"])
        for index, option in enumerate(options):
            item, distance, distance_r = option
            field = "high" if block["direction"] == 1 else "low"
            self.price_snapshot(snapshot, "target_candidate_" + str(index), item["row"][field], item["row"][field + "_r"])
            self.price_snapshot(snapshot, "target_distance_" + str(index), distance, distance_r)
            snapshot["target_candidate_" + str(index) + "_time"] = str(item["row"]["close_time"])
        snapshot["block_generated_at"] = str(block["generated_at"])
        snapshot["wait_age"] = self.execution_sequence - block["touch_sequence"]
        snapshot["wait_bars"] = self.params["wait_bars"]
        snapshot["position_fraction"] = self.params["position_fraction"]
        return snapshot

    def make_entry(self, ctx, block, gap, row, previous, available, now):
        # [F2] 有持倉、資料不足或已過訊號時刻，一律不保存訊號追入。
        if (ctx.position is not None or available < self.execution_need
                or self.context_available < self.context_need or row["close_time"] != now):
            return None
        bullish = block["direction"] == 1
        # [S1] [S2] [S3] 最近形成的執行週期擺點，與是否已取走流動性無關。
        stop_swing = self.execution_latest_low if bullish else self.execution_latest_high
        if stop_swing is None:
            return None
        buffer_px = self.params["stop_buffer"] * POINT_VALUE
        stop = stop_swing["row"]["low"] - buffer_px if bullish else stop_swing["row"]["high"] + buffer_px
        rounder = ctx.round_price
        bid_r, ask_r, stop_r = rounder(row["bid_close"]), rounder(row["ask_close"]), rounder(stop)
        if not math.isfinite(stop) or not (stop_r < bid_r if bullish else stop_r > ask_r):
            return None

        # [X1] [X2] [X3] 只從未取走且仍在中心窗口內的 M1 流動性選目標。
        candidates = self.liquidity_highs if bullish else self.liquidity_lows
        field = "high" if bullish else "low"
        reference = row["ask_close"] if bullish else row["bid_close"]
        reference_r = ask_r if bullish else bid_r
        options = []
        for item in candidates:
            value, value_r = item["row"][field], item["row"][field + "_r"]
            usable = value_r > reference_r if bullish else value_r < reference_r
            if usable:
                distance = abs(value - reference)
                distance_r = rounder(abs(value_r - reference_r))
                options.append((item, distance, distance_r))
        if not options:
            return None
        chosen = min(options, key=lambda option: (option[2], -option[0]["sequence"]))
        target_swing = chosen[0]
        target, target_r = target_swing["row"][field], target_swing["row"][field + "_r"]
        # [F2] 兩側可用性均按訊號收盤的買賣價判斷；不使用未來成交價。
        if not math.isfinite(target) or not (target_r > ask_r if bullish else target_r < bid_r):
            return None
        snapshot = self.entry_snapshot(ctx, block, gap, row, previous, stop_swing, target_swing,
                                       stop, target, stop_r, target_r, bid_r, ask_r, options)
        # [E2] [E3] [E4] [E5] 當次確認立即按最新塊方向市價開倉。
        # [S3] [X3] 初始原始止損與止盈固定；無修改、分批或主動平倉指令。
        # [P1] 僅使用平台基礎倉位比例。
        return Open("long" if bullish else "short", stop=stop, target=target,
                    size_factor=self.params["position_fraction"], indicators=snapshot)

    def on_bar(self, ctx):
        # [D1] 固定 M1 判定；時間只取自上下文，不按日界或休市清空。
        if ctx.timeframe != "M1":
            raise ValueError("本策略判定週期固定為 M1")
        now = ctx.now.to_datetime64()
        if self.first_time is None:
            self.first_time = now
        # [D1] 同時收盤時先更新背景，再處理執行週期。
        self.update_context(ctx, now)
        frame = ctx.bars("M1", self.execution_need)
        if not len(frame):
            return None
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        first = 0 if self.execution_last_close is None else int(
            np.searchsorted(times, self.execution_last_close, side="right"))
        if first == len(frame):
            return None
        instruction = None
        for row in self.collect_rows(ctx, frame, first, False):
            self.update_execution_references(row)
            # [D1] 初次可見歷史只初始化擺點與流動性，不建立歷史設定。
            if row["close_time"] >= self.first_time:
                instruction = self.execution_events(ctx, row, len(frame), now)
            self.execution_last_close = row["close_time"]
        return instruction
