"""無日內方向預判的 AM 銀彈區間反轉；僅實現同目錄規則單。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, Modify, PlaceOrder


DEFAULTS = {
    "anchor_hour": 9,
    "entry_start_hour": 10,
    "entry_end_hour": 11,
    "anchor_bars": 60,
    "entry_bars": 60,
    "swing_span": 1,
    "entry_fraction": 0.5,
    "stop_buffer": 0.1,
    "be_r": 3,
    "size_factor": 1,
}


@dataclass(frozen=True)
class MinuteBar:
    open_time: object
    close_time: object
    values: dict
    rounded: dict


def record_values(ctx, snapshot, prefix, values):
    """快照只記錄原值及平台取整值，不回饋交易判斷。"""
    for name, value in values.items():
        snapshot[prefix + name] = float(value)
        snapshot[prefix + name + "_r"] = ctx.round_price(value)


def record_bar(snapshot, prefix, bar, previous=None):
    snapshot[prefix + "open_time"] = str(bar.open_time)
    snapshot[prefix + "close_time"] = str(bar.close_time)
    for name, value in bar.values.items():
        snapshot[prefix + name] = value
        snapshot[prefix + name + "_r"] = bar.rounded[name]
    if previous is not None:
        for name, value in previous.values.items():
            snapshot[prefix + name + "_prev"] = value
            snapshot[prefix + name + "_prev_r"] = previous.rounded[name]


class Strategy:
    title = "無日內方向預判的 AM 銀彈區間反轉"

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
        self.minute = np.timedelta64(1, "m")
        # [S3] 基本信息指定的點轉價格單位，非可調參數。
        self.point_size = float("0.0001")
        # [D2] [D3] 當日區間與增量資料狀態。
        self.day = None
        self.anchor_start = None
        self.entry_start = None
        self.window_end = None
        self.history_ready = False
        self.last_close_time = None
        self.anchor_count = 0
        self.anchor_last_close = None
        self.anchor_valid = True
        self.anchor_finalized = False
        self.range_high = None
        self.range_low = None
        self.range_ready = False
        # [D5] [D7] [D8] 僅保留尾部兩根、最近擺點與最近方向 K 線。
        self.recent = []
        self.last_swing_high = None
        self.last_swing_low = None
        self.last_bullish = None
        self.last_bearish = None
        # [D4] [D6] [D8] [D9] 候選狀態。
        self.wait_start = None
        self.candidate_direction = None
        self.sweep_bar = None
        self.structure = None
        self.breaker = None
        self.candidate_bid_low = None
        self.candidate_ask_high = None
        self.displacement = False
        self.displacement_time = None
        self.candidate_evidence = {}
        # [D9] [S3] [S5] 掛單及持倉資料跨日保留。
        self.sent = False
        self.fixed_region = None
        self.fixed_stop = None
        self.fixed_target = None
        self.trade_entry_time = None
        self.trade_entry = None
        self.trade_r = None
        self.be_done = False

    def reset_candidate(self, wait_start):
        # [D9] 不改動已發掛單或已成交持倉的固定資料。
        self.wait_start = wait_start
        self.candidate_direction = None
        self.sweep_bar = None
        self.structure = None
        self.breaker = None
        self.candidate_bid_low = None
        self.candidate_ask_high = None
        self.displacement = False
        self.displacement_time = None
        self.candidate_evidence = {}

    def start_day(self, local_now, now):
        # [D3] 先用當地日期建立鐘點，再依 America/New_York 轉 UTC。
        # 每個鐘點各自定位時區，因此春秋切換日也不沿用午夜的偏移。
        p = self.params
        date_base = local_now.tz_localize(None).normalize()
        self.day = local_now.date()
        self.anchor_start = date_base.replace(hour=p["anchor_hour"]).tz_localize(
            "America/New_York"
        ).tz_convert("UTC")
        self.entry_start = date_base.replace(hour=p["entry_start_hour"]).tz_localize(
            "America/New_York"
        ).tz_convert("UTC")
        self.window_end = date_base.replace(hour=p["entry_end_hour"]).tz_localize(
            "America/New_York"
        ).tz_convert("UTC")
        # [D2] [D3] [D5] [D9] 不繼承前一交易日的區間、擺點或候選。
        self.history_ready = False
        self.last_close_time = None
        self.anchor_count = 0
        self.anchor_last_close = None
        self.anchor_valid = True
        self.anchor_finalized = False
        self.range_high = None
        self.range_low = None
        self.range_ready = False
        self.recent = []
        self.last_swing_high = None
        self.last_swing_low = None
        self.last_bullish = None
        self.last_bearish = None
        self.reset_candidate(now)

    def continuous(self, first, second):
        # [D3] [D4] [D5] [D7] 一分鐘長度及相鄰時刻均須成立。
        return (
            first.close_time == second.open_time
            and first.close_time == first.open_time + self.minute
            and second.close_time == second.open_time + self.minute
        )

    def update_range(self, ctx, bar):
        # [D2] [D3] 極值計算保存原值；完整性只在本日參考小時判斷。
        if self.anchor_start <= bar.open_time < self.entry_start:
            expected = self.anchor_start if self.anchor_count == 0 else self.anchor_last_close
            if bar.open_time != expected or bar.close_time != bar.open_time + self.minute:
                self.anchor_valid = False
            self.anchor_count += 1
            self.anchor_last_close = bar.close_time
            high, low = bar.values["mid_high"], bar.values["mid_low"]
            self.range_high = high if self.range_high is None else max(self.range_high, high)
            self.range_low = low if self.range_low is None else min(self.range_low, low)
        if not self.anchor_finalized and bar.close_time >= self.entry_start:
            self.anchor_finalized = True
            self.range_ready = (
                self.anchor_valid
                and self.anchor_count == self.params["anchor_bars"]
                and self.anchor_last_close == self.entry_start
                and self.range_high is not None
                and self.range_low is not None
                and ctx.round_price(self.range_high) > ctx.round_price(self.range_low)
            )

    def confirm_swings(self, bar):
        # [D5] swing_span 固定為一；本根僅確認尾部中間根，絕不重掃舊擺點。
        if len(self.recent) < 2:
            return
        left, center = self.recent[-2], self.recent[-1]
        if not (self.continuous(left, center) and self.continuous(center, bar)):
            return
        if left.open_time < self.anchor_start:
            return
        high = (
            center.rounded["mid_high"] > left.rounded["mid_high"]
            and center.rounded["mid_high"] > bar.rounded["mid_high"]
        )
        low = (
            center.rounded["mid_low"] < left.rounded["mid_low"]
            and center.rounded["mid_low"] < bar.rounded["mid_low"]
        )
        if not (high or low):
            return
        evidence = {}
        record_bar(evidence, "pivot_", center, left)
        record_bar(evidence, "confirmation_", bar, center)
        # [D8] 同一根若同時為局部高低值，彼此不是「之前」的擺點。
        previous_high, previous_low = self.last_swing_high, self.last_swing_low
        if high:
            self.last_swing_high = {
                "price": center.values["mid_high"],
                "bar": center,
                "confirmed_at": bar.close_time,
                "precursor": previous_low,
                "evidence": evidence,
            }
        if low:
            self.last_swing_low = {
                "price": center.values["mid_low"],
                "bar": center,
                "confirmed_at": bar.close_time,
                "precursor": previous_high,
                "evidence": evidence,
            }

    def find_breaker(self, ctx, bar):
        # [D8] 結構擺點保存其之前最近的反向擺點；選線使用增量保存的最後方向 K 線。
        precursor = self.structure["precursor"]
        if precursor is None or precursor["confirmed_at"] >= bar.open_time:
            return None
        evidence = {"breaker_prior_" + key: value for key, value in precursor["evidence"].items()}
        record_values(ctx, evidence, "breaker_", {"prior_price": precursor["price"]})
        self.candidate_evidence.update(evidence)
        if self.candidate_direction == "short":
            crossed = bar.rounded["mid_high"] > ctx.round_price(precursor["price"])
            chosen = self.last_bullish
        else:
            crossed = bar.rounded["mid_low"] < ctx.round_price(precursor["price"])
            chosen = self.last_bearish
        if not crossed or chosen is None:
            return None
        candle, previous = chosen
        record_bar(evidence, "breaker_candle_", candle, previous)
        self.candidate_evidence.update(evidence)
        if candle.open_time < self.structure["bar"].open_time:
            return None
        low, high = candle.values["mid_low"], candle.values["mid_high"]
        width = high - low
        record_values(ctx, evidence, "breaker_", {"width": width})
        self.candidate_evidence.update(evidence)
        if ctx.round_price(width) <= ctx.round_price(0):
            return None
        return {"low": low, "high": high, "evidence": evidence}

    def begin_sweep(self, ctx, bar, previous):
        # [D4] [E1] [E2] 首個可辨掃掠決定方向；雙側同根直接丟棄。
        if previous is None or not self.continuous(previous, bar):
            return
        upper, lower = ctx.round_price(self.range_high), ctx.round_price(self.range_low)
        swept_high = bar.rounded["mid_high"] > upper and previous.rounded["mid_close"] <= upper
        swept_low = bar.rounded["mid_low"] < lower and previous.rounded["mid_close"] >= lower
        if swept_high == swept_low:
            return
        # [D5] 本根的新擺點稍後才確認，這裡只可用掃掠開盤前已確認的結構。
        structure = self.last_swing_low if swept_high else self.last_swing_high
        if structure is None or structure["confirmed_at"] > bar.open_time:
            return
        self.candidate_direction = "short" if swept_high else "long"
        self.sweep_bar = bar
        self.structure = structure
        self.candidate_bid_low = bar.values["bid_low"]
        self.candidate_ask_high = bar.values["ask_high"]
        self.displacement = False
        self.displacement_time = None
        evidence = {"structure_" + key: value for key, value in structure["evidence"].items()}
        record_bar(evidence, "sweep_", bar, previous)
        record_values(ctx, evidence, "", {
            "range_high": self.range_high,
            "range_low": self.range_low,
            "structure_price": structure["price"],
        })
        self.candidate_evidence = evidence
        self.candidate_evidence["structure_confirmed_at"] = str(structure["confirmed_at"])
        self.breaker = self.find_breaker(ctx, bar)  # [D8] 掃掠收盤固定區域，後續不重選。

    def find_fvg(self, bar):
        # [D7] 只在第三根收盤建立一次新區域，且首根不早於本次掃掠。
        if not self.displacement or len(self.recent) < 2:
            return None
        first, middle = self.recent[-2], self.recent[-1]
        if first.open_time < self.sweep_bar.open_time:
            return None
        if not (self.continuous(first, middle) and self.continuous(middle, bar)):
            return None
        if self.candidate_direction == "long":
            formed = (
                bar.rounded["mid_low"] > first.rounded["mid_high"]
                and middle.rounded["mid_close"] > middle.rounded["mid_open"]
            )
            low, high = first.values["mid_high"], bar.values["mid_low"]
        else:
            formed = (
                bar.rounded["mid_high"] < first.rounded["mid_low"]
                and middle.rounded["mid_close"] < middle.rounded["mid_open"]
            )
            low, high = bar.values["mid_high"], first.values["mid_low"]
        if not formed:
            return None
        evidence = {}
        record_bar(evidence, "fvg_a_", first)
        record_bar(evidence, "fvg_b_", middle, first)
        record_bar(evidence, "fvg_c_", bar, middle)
        return {"low": low, "high": high, "evidence": evidence}

    def advance_candidate(self, ctx, bar, previous):
        # [S1] [S2] [S3] 從掃掠根至發單根，累積出場側原始極值。
        self.candidate_bid_low = min(self.candidate_bid_low, bar.values["bid_low"])
        self.candidate_ask_high = max(self.candidate_ask_high, bar.values["ask_high"])
        new_displacement = False
        # [D6] [E3] 掃掠之後的反向實體收盤破位；首次確認後維持成立。
        if not self.displacement and bar.open_time >= self.sweep_bar.close_time:
            structure_r = ctx.round_price(self.structure["price"])
            if self.candidate_direction == "long":
                new_displacement = (
                    bar.rounded["mid_close"] > structure_r
                    and bar.rounded["mid_close"] > bar.rounded["mid_open"]
                )
            else:
                new_displacement = (
                    bar.rounded["mid_close"] < structure_r
                    and bar.rounded["mid_close"] < bar.rounded["mid_open"]
                )
            if new_displacement:
                self.displacement = True
                self.displacement_time = bar.close_time
                record_bar(self.candidate_evidence, "displacement_", bar, previous)
        if not self.displacement:
            return None
        # [D7] [D8] [E4] Breaker 只在首次位移時提供；不合格也消耗此次機會。
        fvg = self.find_fvg(bar)
        breaker = self.breaker if new_displacement else None
        if new_displacement:
            self.breaker = None
        choices = (("fvg", fvg), ("breaker", breaker))
        snapshot = dict(self.candidate_evidence)
        record_bar(snapshot, "signal_", bar, previous)
        snapshot["displacement_confirmed_at"] = str(self.displacement_time)
        # [D7] 也記錄未形成 FVG 時檢查過的三根，供 Breaker 成交核對優先順序。
        if len(self.recent) >= 2:
            record_bar(snapshot, "fvg_a_", self.recent[-2])
            record_bar(snapshot, "fvg_b_", self.recent[-1], self.recent[-2])
            record_bar(snapshot, "fvg_c_", bar, self.recent[-1])
        # [S3] [X1] [X2] 止損偏移及對側區間目標均以原值送入引擎。
        buffer_price = self.params["stop_buffer"] * self.point_size
        if self.candidate_direction == "long":
            stop = self.candidate_bid_low - buffer_price
            target = self.range_high
        else:
            stop = self.candidate_ask_high + buffer_price
            target = self.range_low
        record_values(ctx, snapshot, "", {
            "candidate_bid_low": self.candidate_bid_low,
            "candidate_ask_high": self.candidate_ask_high,
            "stop_buffer_price": buffer_price,
            "stop": stop,
            "target": target,
        })
        for pattern, region in choices:
            if region is None:
                continue
            low, high = region["low"], region["high"]
            entry = low + self.params["entry_fraction"] * (high - low)
            entry_r, stop_r, target_r = (
                ctx.round_price(entry), ctx.round_price(stop), ctx.round_price(target)
            )
            # [E4] 所有條件為嚴格比較；先試 FVG，失敗才試同根 Breaker。
            if self.candidate_direction == "long":
                accepted = stop_r < entry_r < target_r and entry_r < bar.rounded["ask_close"]
            else:
                accepted = target_r < entry_r < stop_r and entry_r > bar.rounded["bid_close"]
            snapshot.update(region["evidence"])
            record_values(ctx, snapshot, pattern + "_", {
                "region_low": low, "region_high": high, "entry": entry,
            })
            if not accepted:
                continue
            record_values(ctx, snapshot, "", {"region_low": low, "region_high": high, "entry": entry})
            snapshot["pattern"] = pattern
            # [D9] 發出即消耗候選；拒單也不能重用。固定資料不因後來型態改動。
            self.sent = True
            self.fixed_region = (low, high)
            self.fixed_stop = stop
            self.fixed_target = target
            self.trade_entry_time = None
            self.trade_entry = None
            self.trade_r = None
            self.be_done = False
            return PlaceOrder(
                kind="limit", direction=self.candidate_direction, price=entry,
                stop=stop, target=target, indicators=snapshot,
                size_factor=self.params["size_factor"],  # [P1]
                expire_at=self.window_end,  # [X3]
            )
        return None

    def scan_bar(self, ctx, bar):
        previous = self.recent[-1] if self.recent else None
        self.update_range(ctx, bar)
        # [D8] 最近方向 K 線的保存涵蓋結構根至掃掠根，無須回掃該區間。
        if bar.rounded["mid_close"] > bar.rounded["mid_open"]:
            self.last_bullish = (bar, previous)
        if bar.rounded["mid_close"] < bar.rounded["mid_open"]:
            self.last_bearish = (bar, previous)
        instruction = None
        # [F1] [F2] [F3] [D9] 不回放等待起點之前的掃掠或入場訊號。
        eligible = (
            self.range_ready
            and ctx.position is None and ctx.order is None and not self.sent
            and bar.open_time >= self.entry_start
            and bar.open_time >= self.wait_start
            and bar.close_time < self.window_end
        )
        if eligible:
            if self.candidate_direction is None:
                self.begin_sweep(ctx, bar, previous)
            else:
                instruction = self.advance_candidate(ctx, bar, previous)
        # [D5] 確認次序在掃掠選結構之後，避免引用掃掠根內才確認的極值。
        self.confirm_swings(bar)
        self.recent = (self.recent + [bar])[-2:]
        self.last_close_time = bar.close_time
        return instruction

    def manage_position(self, ctx, bid_close, ask_close):
        # [S5] 實際成交價及原始 R 只在首次觀察到該持倉時保存，跨日不重算。
        pos = ctx.position
        if self.trade_entry_time != pos.entry_time:
            self.trade_entry_time = pos.entry_time
            self.trade_entry = pos.entry_price
            if self.fixed_stop is None:
                self.fixed_stop = pos.stop
            self.trade_r = (
                self.trade_entry - self.fixed_stop if pos.direction == "long"
                else self.fixed_stop - self.trade_entry
            )
            self.be_done = False
        if ctx.round_price(self.trade_r) <= ctx.round_price(0):
            return None
        # [S4] [S5] 以實際持倉止損確認成功；改單未成功時下次重新判斷。
        if ctx.round_price(pos.stop) == ctx.round_price(self.trade_entry):
            self.be_done = True
        if self.be_done:
            return None
        distance = self.params["be_r"] * self.trade_r
        if pos.direction == "long":
            reached = ctx.round_price(bid_close) >= ctx.round_price(self.trade_entry + distance)
        else:
            reached = ctx.round_price(ask_close) <= ctx.round_price(self.trade_entry - distance)
        if reached:
            return Modify(stop=self.trade_entry)  # [S5] target=None 保留原止盈。
        return None

    def on_bar(self, ctx):
        # [D3] [D10] 規則僅定義 EURUSD、M1，不宣告可調優週期或跨品種條件。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M1":
            raise ValueError("本策略只適用 EURUSD / M1")
        now = ctx.now
        local_now = now.tz_convert("America/New_York")
        if self.day != local_now.date():
            self.start_day(local_now, now)
        # [D9] 指令被拒或整個倉單週期結束後，從本次判定起重新等待新根。
        if self.sent and ctx.position is None and ctx.order is None:
            self.reset_candidate(now)
            self.sent = False
            self.fixed_region = None
            self.fixed_stop = None
            self.fixed_target = None
            self.trade_entry_time = None
            self.trade_entry = None
            self.trade_r = None
            self.be_done = False
        if now >= self.window_end and self.wait_start < self.window_end:
            self.reset_candidate(now)  # [D9] [X3] 終點清除候選，不平掉已成交持倉。
        if ctx.order is not None and (
            now >= self.window_end
            or (ctx.order.expire_at is not None and now >= ctx.order.expire_at)
        ):
            return CancelOrder("紐約入場窗口結束")  # [X3] 撤單優先。

        active = self.anchor_start < now < self.window_end
        if not active:
            # [F2] [S5] [X3] 窗口外有持倉時只取本根出場側收盤，繼續原持倉管理。
            if ctx.position is None:
                return None
            if self.be_done and self.trade_entry_time == ctx.position.entry_time:
                return None  # [S5] 已成功移損，無須再讀行情或重複改單。
            bars = ctx.bars("M1", 1)
            if len(bars) == 0:
                return None
            bid_close = bars["bid_close"].to_numpy()
            ask_close = bars["ask_close"].to_numpy()
            return self.manage_position(ctx, float(bid_close[-1]), float(ask_close[-1]))

        # [D3] [D5] [D7] [D9] 每日首次恢復才取規定上限，其後只處理一根新 M1。
        p = self.params
        need = 1 if self.history_ready else max(
            p["anchor_bars"] + p["entry_bars"], 2 * p["swing_span"] + 1, 2 + 1
        )
        # [D3] 建區間時多保留一根尾部以辨認同時刻的重複列。
        if self.history_ready and now <= self.entry_start:
            need = 2
        bars = ctx.bars("M1", need)
        if len(bars) == 0:
            return None
        # [D1] 先轉 NumPy，再計算中間價；不使用逐行 pandas 存取。
        open_times = bars["open_time"].to_numpy()
        close_times = bars["close_time"].to_numpy()
        # [D3] 重複時刻不能因增量去重而被誤認為完整參考小時。
        anchor_times = open_times[(open_times >= self.anchor_start) & (open_times < self.entry_start)]
        if len(np.unique(anchor_times)) != len(anchor_times):
            self.anchor_valid = False
        arrays = {
            side + "_" + field: bars[side + "_" + field].to_numpy()
            for side in ("bid", "ask") for field in ("open", "high", "low", "close")
        }
        mid = {
            "mid_" + field: (arrays["bid_" + field] + arrays["ask_" + field]) / 2
            for field in ("open", "high", "low", "close")
        }
        instruction = None
        seen_before = self.last_close_time
        for index in range(len(open_times)):
            if open_times[index] < self.anchor_start or close_times[index] > now:
                continue
            if seen_before is not None and close_times[index] <= seen_before:
                continue
            values = {name: float(array[index]) for name, array in mid.items()}
            values.update({name: float(arrays[name][index]) for name in (
                "bid_low", "ask_high", "bid_close", "ask_close"
            )})
            rounded = {name: ctx.round_price(value) for name, value in values.items()}
            bar = MinuteBar(open_times[index], close_times[index], values, rounded)
            result = self.scan_bar(ctx, bar)
            if result is not None:
                instruction = result
        self.history_ready = True
        if ctx.position is not None:
            return self.manage_position(
                ctx, float(arrays["bid_close"][-1]), float(arrays["ask_close"][-1])
            )
        return instruction
