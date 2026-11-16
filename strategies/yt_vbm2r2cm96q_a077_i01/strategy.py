"""主擺動突破、歷史測試區域回踩與收盤越界；唯一依據為同目錄規則單。"""

import math

from fx.backtest.strategy import Open


DEFAULTS = {
    "pullback_count": 3,
    "test_lookback": 150,
    "min_prior_tests": 1,
    "stop_buffer": 2,
    "reward_risk": 1.4,
    "size_factor": 1,
}

# [S2] 基本信息中的固定價格單位，並非可調參數。
PIP_SIZE = float("0.0001")


class Strategy:
    title = "主擺動突破、歷史測試區域回踩與收盤越界波段策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        # 參數表全部固定；布林值不能充當數字參數。
        for name, default in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != default
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} 固定為 {default}")
            p[name] = int(value) if isinstance(default, int) else float(value)

        self.params = p
        # [D3] 每次回測由首次歷史窗口的最早一根開始，狀態不隨窗口滑動重建。
        self.last_close_time = None
        self.previous_bar = None
        self.n_seen = 0
        self.up_search = None
        self.down_search = None
        self.swings = {}
        # [D4] 無趨勢；保護價位僅由已確認的配對擺點建立。
        self.trend = 0
        self.protection = None
        # [D8] 最新尚可入場區域，以及等待引擎執行結果的市價指令。
        self.zone = None
        self.pending_zone = None
        self.pending_signal_time = None
        self.pending_trade_count = 0

    def start_search(self, bar):
        # [D3] 起始線本身不算回調；保存完整極值 K 線。
        return {"candidate": bar, "count": 0, "locked": False, "pullback": None}

    def confirm_swing(self, direction, bar, confirmed_at):
        # [D3] direction=1 是高點，direction=-1 是低點；同根同類不重複登記。
        points = self.swings.setdefault(bar["index"], {})
        if direction not in points:
            field = "high" if direction == 1 else "low"
            points[direction] = {
                "direction": direction,
                "price": bar[field],
                "price_r": bar[f"{field}_r"],
                "index": bar["index"],
                "open_time": bar["open_time"],
                "close_time": bar["close_time"],
                "confirmed_at": confirmed_at,
                "bar": bar,
            }
        return points[direction]

    def advance_search(self, search, direction, bar):
        # [D2] [D3] 上下搜索共用鏡像狀態轉移，反色根數累計而非連續計數。
        candidate = search["candidate"]
        if direction == 1:
            replaces = bar["high_r"] > candidate["high_r"]
            opposite = bar["close_r"] < bar["open_px_r"]
            breaks = bar["close_r"] > candidate["high_r"]
        else:
            replaces = bar["low_r"] < candidate["low_r"]
            opposite = bar["close_r"] > bar["open_px_r"]
            breaks = bar["close_r"] < candidate["low_r"]

        if not search["locked"] and replaces:
            search.update(self.start_search(bar))
            return None

        # [D1] [D3] 候選之後每根（包含突破根）都納入影線極值；等價保留早者。
        pullback = search["pullback"]
        if pullback is None:
            search["pullback"] = bar
        elif direction == 1 and bar["low_r"] < pullback["low_r"]:
            search["pullback"] = bar
        elif direction == -1 and bar["high_r"] > pullback["high_r"]:
            search["pullback"] = bar

        if not search["locked"]:
            if opposite:
                search["count"] += 1
            if search["count"] >= self.params["pullback_count"]:
                search["locked"] = True
                self.confirm_swing(direction, candidate, bar["close_time"])

        # [D3] 鎖定後影線越界不重置，只有嚴格收盤突破才確認配對擺點。
        if search["locked"] and breaks:
            broken = self.swings[candidate["index"]][direction]
            paired = self.confirm_swing(-direction, search["pullback"], bar["close_time"])
            search.update(self.start_search(bar))
            return {"direction": direction, "broken": broken, "paired": paired}
        return None

    def build_zone(self, event, bar):
        # [D5] [D8] 每次續行突破先刪舊區域，歷史測試不合格也不回退。
        self.zone = None
        broken = event["broken"]
        extreme = broken["bar"]
        direction = event["direction"]
        # [D1] [D6] 並列價格取整後相等時取第一項（開盤）的原值。
        if direction == 1:
            lower = (
                extreme["open_px"]
                if extreme["open_px_r"] >= extreme["close_r"]
                else extreme["close"]
            )
            lower_r = max(extreme["open_px_r"], extreme["close_r"])
            upper, upper_r = extreme["high"], extreme["high_r"]
        else:
            lower, lower_r = extreme["low"], extreme["low_r"]
            upper = (
                extreme["open_px"]
                if extreme["open_px_r"] <= extreme["close_r"]
                else extreme["close"]
            )
            upper_r = min(extreme["open_px_r"], extreme["close_r"])

        # [D7] 僅在續行突破時查規定窗口，按極值發生根數計次；不重掃結構。
        first = max(0, bar["index"] - self.params["test_lookback"])
        last_exclusive = min(bar["index"], broken["index"])
        tests = []
        test_count = 0
        for occurrence in range(first, last_exclusive):
            points = self.swings.get(occurrence)
            if points is None:
                continue
            tested = False
            for kind in (1, -1):
                point = points.get(kind)
                if point is None or point["confirmed_at"] > bar["close_time"]:
                    continue
                inside = lower_r <= point["price_r"] <= upper_r
                tests.append({"point": point, "inside": inside})
                tested = tested or inside
            if tested:
                test_count += 1
        if test_count < self.params["min_prior_tests"]:
            return

        # [D6] [D7] [D8] 上下沿及歷史測試結果均在突破收盤固定。
        self.zone = {
            "index": bar["index"],
            "direction": direction,
            "lower": lower,
            "lower_r": lower_r,
            "upper": upper,
            "upper_r": upper_r,
            "broken": broken,
            "break_bar": bar,
            "tests": tests,
            "test_count": test_count,
            "test_first_index": first,
            "test_last_index": bar["index"] - 1,
            "touched": False,
            "touched_prev": False,
            "touch_bar": None,
            "pullback_low": None,
            "pullback_high": None,
            "pullback_low_prev": None,
            "pullback_high_prev": None,
        }

    def advance_structure(self, bar):
        # [D4] 快照保存本根更新前的結構；價格判定仍直接使用狀態。
        audit = {
            "trend_prev": self.trend,
            "protection_prev": self.protection,
            "up_search_prev": None if self.up_search is None else self.up_search.copy(),
            "down_search_prev": None if self.down_search is None else self.down_search.copy(),
        }
        # [F1] 必須先檢查更新前的保護價位；相等有效。
        invalid = (
            self.trend == 1 and bar["close_r"] < self.protection["price_r"]
        ) or (
            self.trend == -1 and bar["close_r"] > self.protection["price_r"]
        )
        if invalid:
            # [D4] 失效本根只重啟雙向搜索，保留已確認擺點檔案。
            self.trend = 0
            self.protection = None
            self.zone = None
            self.up_search = self.start_search(bar)
            self.down_search = self.start_search(bar)
            return audit

        if self.up_search is None and self.down_search is None:
            # [D3] 首次取得窗口，兩方向從同一根開始，不假設已有擺點。
            self.up_search = self.start_search(bar)
            self.down_search = self.start_search(bar)
            return audit

        up_event = None
        down_event = None
        # [D3] 無趨勢同時推進兩方向，有趨勢只推進同方向。
        if self.trend in (0, 1):
            up_event = self.advance_search(self.up_search, 1, bar)
        if self.trend in (0, -1):
            down_event = self.advance_search(self.down_search, -1, bar)
        event = up_event if up_event is not None else down_event
        if event is not None:
            if self.trend == 0:
                # [D4] 第一次突破只建立趨勢及保護價，不建立交易區域。
                self.trend = event["direction"]
                self.protection = event["paired"]
                if self.trend == 1:
                    self.down_search = None
                else:
                    self.up_search = None
            else:
                # [D4] 更新保護價，然後以最新續行突破更新區域。
                self.protection = event["paired"]
                self.build_zone(event, bar)

        zone = self.zone
        if zone is not None and bar["index"] > zone["index"]:
            # [D8] [D9] 突破後下一根起累計全部影線極值；持倉時也繼續更新。
            zone["touched_prev"] = zone["touched"]
            zone["pullback_low_prev"] = zone["pullback_low"]
            zone["pullback_high_prev"] = zone["pullback_high"]
            if zone["pullback_low"] is None or bar["low_r"] < zone["pullback_low"]["low_r"]:
                zone["pullback_low"] = bar
            if zone["pullback_high"] is None or bar["high_r"] > zone["pullback_high"]["high_r"]:
                zone["pullback_high"] = bar
            # [D9] 區間閉交集；首次觸及後保存，不要求信號根再次觸及。
            touches = bar["low_r"] <= zone["upper_r"] and bar["high_r"] >= zone["lower_r"]
            if touches and not zone["touched"]:
                zone["touched"] = True
                zone["touch_bar"] = bar
        return audit

    def reconcile_entry(self, ctx):
        # [D8] 送出指令不等於成功；下一判定讀取實際持倉或期間已平倉紀錄。
        if self.pending_signal_time is None or ctx.now <= self.pending_signal_time:
            return
        successful = ctx.position is not None and ctx.position.entry_time >= self.pending_signal_time
        if not successful:
            for trade in ctx.closed_trades[self.pending_trade_count:]:
                if trade.signal_time == self.pending_signal_time:
                    successful = True
                    break
        if successful and self.zone is not None and self.zone["index"] == self.pending_zone:
            self.zone = None
        # [D8] 拒單則保留區域；只會由其後新收盤的信號再嘗試。
        self.pending_zone = None
        self.pending_signal_time = None
        self.pending_trade_count = 0

    def put_price(self, ctx, snap, name, value):
        # [D1] 核對快照只記錄原值及平台取整值，不回饋交易判斷。
        snap[name] = float(value)
        snap[f"{name}_r"] = ctx.round_price(value)

    def put_bar(self, ctx, snap, bar, suffix):
        # [D1] 當前及前根的中間價，以及買賣收盤價。
        if bar is None:
            return
        for field in ("open_px", "high", "low", "close", "bid_close", "ask_close"):
            self.put_price(ctx, snap, f"{field}{suffix}", bar[field])
        snap[f"bar_index{suffix}"] = bar["index"]
        snap[f"open_time{suffix}"] = str(bar["open_time"])
        snap[f"close_time{suffix}"] = str(bar["close_time"])

    def make_snapshot(self, ctx, bar, previous, audit, reference, stop_base, stop, target):
        # [E1] [E2] 保留當前和前根的所有信號比較輸入。
        snap = {}
        self.put_bar(ctx, snap, bar, "")
        self.put_bar(ctx, snap, previous, "_prev")
        # [F1] 保護價位及本根更新前的保護價位。
        self.put_price(ctx, snap, "protection", self.protection["price"])
        if audit["protection_prev"] is not None:
            self.put_price(ctx, snap, "protection_prev", audit["protection_prev"]["price"])
        snap["protection_time"] = str(self.protection["close_time"])
        snap["protection_confirmed_at"] = str(self.protection["confirmed_at"])
        snap["trend"] = self.trend
        snap["trend_prev"] = audit["trend_prev"]
        # [D3] 保存本根結構更新前後的候選、回調極值及反色計數。
        for label, search in (("up", self.up_search), ("down", self.down_search)):
            for suffix, state in (("", search), ("_prev", audit[f"{label}_search_prev"])):
                if state is None:
                    continue
                self.put_bar(ctx, snap, state["candidate"], f"_{label}_candidate{suffix}")
                snap[f"{label}_count{suffix}"] = state["count"]
                snap[f"{label}_locked{suffix}"] = state["locked"]
                if state["pullback"] is not None:
                    field = "low" if label == "up" else "high"
                    self.put_price(ctx, snap, f"{label}_search_pullback{suffix}", state["pullback"][field])
                    snap[f"{label}_search_pullback_time{suffix}"] = str(state["pullback"]["close_time"])
        snap["pullback_count"] = self.params["pullback_count"]

        zone = self.zone
        # [D6] [D7] 原極值 K 線、突破根、固定歷史測試及區域上下沿。
        self.put_bar(ctx, snap, zone["broken"]["bar"], "_broken")
        self.put_bar(ctx, snap, zone["break_bar"], "_break")
        for field in ("lower", "upper"):
            self.put_price(ctx, snap, f"zone_{field}", zone[field])
        snap["broken_confirmed_at"] = str(zone["broken"]["confirmed_at"])
        snap["test_count"] = zone["test_count"]
        snap["min_prior_tests"] = self.params["min_prior_tests"]
        snap["test_first_index"] = zone["test_first_index"]
        snap["test_last_index"] = zone["test_last_index"]
        for test_index, test in enumerate(zone["tests"]):
            point = test["point"]
            label = f"prior_test_{test_index}"
            self.put_price(ctx, snap, label, point["price"])
            snap[f"{label}_index"] = point["index"]
            snap[f"{label}_direction"] = point["direction"]
            snap[f"{label}_time"] = str(point["close_time"])
            snap[f"{label}_confirmed_at"] = str(point["confirmed_at"])
            snap[f"{label}_inside"] = test["inside"]

        # [D9] [E3] 首次觸及證據、信號根前後的累計回調極值。
        self.put_bar(ctx, snap, zone["touch_bar"], "_touch")
        snap["zone_touched"] = zone["touched"]
        snap["zone_touched_prev"] = zone["touched_prev"]
        for label, field in (("pullback_low", "low"), ("pullback_high", "high")):
            for suffix in ("", "_prev"):
                extreme = zone[f"{label}{suffix}"]
                if extreme is not None:
                    self.put_price(ctx, snap, f"{label}{suffix}", extreme[field])
                    snap[f"{label}_time{suffix}"] = str(extreme["close_time"])
        # [F2] 預熱及單倉條件的判定輸入。
        snap["n_seen"] = self.n_seen
        snap["required_bars"] = self.params["test_lookback"] + 1
        snap["position_present"] = ctx.position is not None
        snap["order_present"] = ctx.order is not None
        # [S1] [S2] [F3] [X1] [X2] 原值公式與取整後方向檢查輸入。
        for name, value in (
            ("reference", reference),
            ("stop_base", stop_base),
            ("stop", stop),
            ("target", target),
            ("risk_distance", (reference - stop) * self.trend),
        ):
            self.put_price(ctx, snap, name, value)
        snap["stop_buffer"] = self.params["stop_buffer"]
        snap["pip_size"] = PIP_SIZE
        snap["reward_risk"] = self.params["reward_risk"]
        snap["size_factor"] = self.params["size_factor"]
        return snap

    def entry_instruction(self, ctx, bar, previous, audit):
        # [F2] 僅本根新收盤信號；空倉、無掛單、完整預熱及可用同向區域。
        zone = self.zone
        if (
            previous is None
            or self.n_seen < self.params["test_lookback"] + 1
            or ctx.position is not None
            or ctx.order is not None
            or zone is None
        ):
            return None
        if self.trend == 0 or zone["direction"] != self.trend:
            return None
        # [D8] [E3] 區域突破根不得入場；觸及可以與信號同根成立。
        if bar["index"] <= zone["index"] or not zone["touched"]:
            return None

        if self.trend == 1:
            # [E1] 陽線且收盤嚴格高於前一根最高價。
            signal = bar["close_r"] > bar["open_px_r"] and bar["close_r"] > previous["high_r"]
            if not signal:
                return None
            # [D1] [S1] [S2] min 的第一項為區域下沿；相等取其原值。
            stop_base = (
                zone["lower"]
                if zone["lower_r"] <= zone["pullback_low"]["low_r"]
                else zone["pullback_low"]["low"]
            )
            stop = stop_base - self.params["stop_buffer"] * PIP_SIZE
            # [X1] [X2] 依信號收盤賣價預算，實際成交後不重算。
            reference = bar["ask_close"]
            target = reference + self.params["reward_risk"] * (reference - stop)
            direction = "long"
            # [F3] 嚴格價格方向檢查；送給引擎的價格仍為原值。
            valid = (
                ctx.round_price(reference) > ctx.round_price(stop)
                and ctx.round_price(target) > ctx.round_price(reference)
            )
        else:
            # [E2] 陰線且收盤嚴格低於前一根最低價。
            signal = bar["close_r"] < bar["open_px_r"] and bar["close_r"] < previous["low_r"]
            if not signal:
                return None
            # [D1] [S1] [S2] max 的第一項為區域上沿；相等取其原值。
            stop_base = (
                zone["upper"]
                if zone["upper_r"] >= zone["pullback_high"]["high_r"]
                else zone["pullback_high"]["high"]
            )
            stop = stop_base + self.params["stop_buffer"] * PIP_SIZE
            # [X1] [X2] 依信號收盤買價預算固定目標。
            reference = bar["bid_close"]
            target = reference - self.params["reward_risk"] * (stop - reference)
            direction = "short"
            # [F3] 相等及方向錯誤都不送單，不調整任何價格。
            valid = (
                ctx.round_price(reference) < ctx.round_price(stop)
                and ctx.round_price(target) < ctx.round_price(reference)
            )
        if not valid:
            return None

        snap = self.make_snapshot(ctx, bar, previous, audit, reference, stop_base, stop, target)
        # [D8] 先等待成交確認，不能在送單時直接消耗區域。
        self.pending_zone = zone["index"]
        self.pending_signal_time = ctx.now
        self.pending_trade_count = len(ctx.closed_trades)
        # [E3] [S2] [X2] [P1] 同時提交固定原值止損止盈與基礎倉位比例。
        return Open(direction, stop=stop, target=target, indicators=snap, size_factor=self.params["size_factor"])

    def on_bar(self, ctx):
        # [D1] 本單只有 H4 判定週期，沒有可切換或可調優週期。
        if ctx.timeframe != "H4":
            raise ValueError("本策略的判定週期固定為 H4")
        self.reconcile_entry(ctx)
        # [D3] [D7] [F2] 僅取規定的最小窗口；不足窗口仍從最早可見根建立結構。
        bars = ctx.bars("H4", self.params["test_lookback"] + 1)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy()
        # [D3] 收盤時間單調；二分定位新資料，不逐根重掃移動窗口。
        start = (
            0 if self.last_close_time is None
            else int(close_times.searchsorted(self.last_close_time, side="right"))
        )
        if start == len(bars):
            return None
        open_times = bars["open_time"].to_numpy()
        # [D1] 各欄一次轉 NumPy，買賣價對應欄位的平均為中間價。
        fields = (("open", "open_px"), ("high", "high"), ("low", "low"), ("close", "close"))
        bid = {field: bars[f"bid_{field}"].to_numpy() for field, label in fields}
        ask = {field: bars[f"ask_{field}"].to_numpy() for field, label in fields}
        mid = {label: (bid[field][start:] + ask[field][start:]) / 2 for field, label in fields}
        instruction = None
        for offset in range(start, len(bars)):
            # [D1] 價格只取整一次供比較；原值獨立保存供選價及公式使用。
            bar = {label: float(mid[label][offset - start]) for field, label in fields}
            for field, label in fields:
                bar[f"{label}_r"] = ctx.round_price(bar[label])
            bar["bid_close"] = float(bid["close"][offset])
            bar["ask_close"] = float(ask["close"][offset])
            bar["index"] = self.n_seen
            bar["open_time"] = open_times[offset]
            bar["close_time"] = close_times[offset]
            self.n_seen += 1
            previous = self.previous_bar
            # [D4] 結構在持倉時照常更新，順序為失效、擺點、區域、觸及。
            audit = self.advance_structure(bar)
            self.previous_bar = bar
            self.last_close_time = bar["close_time"]
            # [F2] 初始化窗口及補上的歷史根只更新狀態，不補發過往信號。
            if offset == len(bars) - 1 and bar["close_time"] == ctx.now:
                instruction = self.entry_instruction(ctx, bar, previous, audit)
        # [S2] [X2] 已有持倉僅由固定止損、止盈或引擎數據結束處理；不改單、不平倉。
        return instruction
