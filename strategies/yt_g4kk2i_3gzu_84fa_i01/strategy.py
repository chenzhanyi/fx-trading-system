"""前時段清算與逆向公允價值缺口回踩；僅實現同目錄規則單。"""

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {
    "gap_bars": 3,
    "reward_multiple": 2.5,
    "position_factor": 1,
    "asia_start_hour": 0,
    "asia_end_hour": 8,
    "london_start_hour": 8,
    "london_end_hour": 13,
    "new_york_start_hour": 13,
    "new_york_end_hour": 21,
}


class Strategy:
    title = "前時段清算與逆向公允價值缺口回踩"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != default
            ):
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            values[name] = default
        self.params = values

        # [D2] UTC 日期與當日區間邊界。
        self.current_day = None
        self.asia_start = None
        self.asia_end = None
        self.london_start = None
        self.london_end = None
        self.new_york_start = None
        self.new_york_end = None
        # [D3] 參考資料只由實際見過的新收盤 K 線增量累積。
        self.last_close_time = None
        self.asia = {
            "high": None,
            "low": None,
            "last_close": None,
            "continuous": False,
            "complete": False,
        }
        self.london = {
            "high": None,
            "low": None,
            "last_close": None,
            "continuous": False,
            "complete": False,
        }
        # [D7] 搜尋、鎖定候選及核對快照；快照不參與判斷。
        self.active_session = None
        self.search_start = None
        self.gap_direction = None
        self.gap_lower = None
        self.gap_upper = None
        self.gap_close_time = None
        self.sweep_snapshot = {}
        self.gap_snapshot = {}

    def clear_setup(self):
        # [D7] 棄置或消耗後，不保留可供重發的候選。
        self.search_start = None
        self.gap_direction = None
        self.gap_lower = None
        self.gap_upper = None
        self.gap_close_time = None
        self.sweep_snapshot = {}
        self.gap_snapshot = {}

    def begin_day(self, day):
        # [D2] 已見 K 線的 UTC 開盤日期決定邊界，沒有夏令調整。
        p = self.params
        self.current_day = day
        self.asia_start = day.replace(hour=p["asia_start_hour"])
        self.asia_end = day.replace(hour=p["asia_end_hour"])
        self.london_start = day.replace(hour=p["london_start_hour"])
        self.london_end = day.replace(hour=p["london_end_hour"])
        self.new_york_start = day.replace(hour=p["new_york_start_hour"])
        self.new_york_end = day.replace(hour=p["new_york_end_hour"])
        # [D3] 高低價及完整性不跨日沿用。
        self.asia = {
            "high": None,
            "low": None,
            "last_close": None,
            "continuous": False,
            "complete": False,
        }
        self.london = {
            "high": None,
            "low": None,
            "last_close": None,
            "continuous": False,
            "complete": False,
        }
        # [D7] 只清除策略候選，不觸碰跨日持倉。
        self.active_session = None
        self.clear_setup()

    def accumulate_reference(
        self, reference, start, end, bar_start, bar_end, high_px, low_px
    ):
        # [D2] 只納入整根位於半開時段內、且由 ctx 交出的已收盤 K 線。
        if not (start <= bar_start < end and bar_end <= end):
            return
        # [D3] 終點收盤後凍結；首根、相鄰時間及末根缺一不可。
        if reference["complete"]:
            return
        if reference["last_close"] is None:
            reference["continuous"] = bar_start == start
            reference["high"] = high_px
            reference["low"] = low_px
        else:
            reference["continuous"] = (
                reference["continuous"] and reference["last_close"] == bar_start
            )
            # [D3] 按定義計算原始極值，供後續 D1 取整比較。
            reference["high"] = max(reference["high"], high_px)
            reference["low"] = min(reference["low"], low_px)
        reference["last_close"] = bar_end
        reference["complete"] = reference["continuous"] and bar_end == end

    def candle_snapshot(self, ctx, mid, index, prefix="", suffix=""):
        """只記錄原值與取整值，不讀取快照作交易判斷。"""
        snapshot = {}
        for field, label in (
            ("open", "open_px"),
            ("high", "high"),
            ("low", "low"),
            ("close", "close"),
        ):
            key = f"{prefix}{label}{suffix}"
            value = float(mid[field][index])
            snapshot[key] = value
            snapshot[f"{key}_r"] = ctx.round_price(value)
        return snapshot

    def on_bar(self, ctx):
        # [D1] 固定 M5；只取 D6 所需的最小窗口，先轉 NumPy 再計算中間價。
        p = self.params
        bars = ctx.bars("M5", p["gap_bars"])
        count = len(bars)
        if count == 0:
            return None
        starts = bars["open_time"].to_numpy()
        ends = bars["close_time"].to_numpy()
        mid = {
            field: (
                bars[f"bid_{field}"].to_numpy()
                + bars[f"ask_{field}"].to_numpy()
            ) / 2
            for field in ("open", "high", "low", "close")
        }
        # [D3] 每根資料只累積一次，不重掃已處理的參考區間。
        if self.last_close_time is None:
            new_indices = range(count)
        else:
            new_indices = np.flatnonzero(ends > self.last_close_time)
        if len(new_indices) == 0:
            return None
        for index in new_indices:
            bar_start = starts[index].tz_convert("UTC")
            bar_end = ends[index].tz_convert("UTC")
            day = bar_start.normalize()
            if day != self.current_day:
                self.begin_day(day)
            high_px = float(mid["high"][index])
            low_px = float(mid["low"][index])
            # [F1] 即使持倉或掛單中，也持續累積兩個參考區間。
            self.accumulate_reference(
                self.asia, self.asia_start, self.asia_end,
                bar_start, bar_end, high_px, low_px,
            )
            self.accumulate_reference(
                self.london, self.london_start, self.london_end,
                bar_start, bar_end, high_px, low_px,
            )
            self.last_close_time = bar_end

        bar_start = starts[-1].tz_convert("UTC")
        bar_end = ends[-1].tz_convert("UTC")
        # [F2] 信號必須在倫敦或紐約內，收盤嚴格早於終點。
        if self.london_start <= bar_start and bar_end < self.london_end:
            session = "london"
            session_end = self.london_end
            reference = self.asia
        elif self.new_york_start <= bar_start and bar_end < self.new_york_end:
            session = "new_york"
            session_end = self.new_york_end
            reference = self.london
        else:
            session = None
            session_end = None
            reference = None
        # [D7] 區間終點、切換區間或跨日均不帶走搜尋與候選。
        if session != self.active_session:
            self.clear_setup()
            self.active_session = session
        if session is None:
            return None
        # [F1] 持倉或掛單時不建候選、不發入場，也不按反向信號平倉。
        # [S2] [X3] 已成交的止損止盈由引擎保留，策略不修改、不平倉。
        if ctx.position is not None or ctx.order is not None:
            self.clear_setup()
            return None
        # [F3] 未完整觀察到的當日參考區間不得使用。
        if not reference["complete"]:
            return None

        r = ctx.round_price
        if self.search_start is None:
            # [D5] [F3] 清算只在相鄰兩根時間相接時成立。
            if count < 2 or ends[-2] != starts[-1]:
                return None
            low_r = r(float(mid["low"][-1]))
            low_prev_r = r(float(mid["low"][-2]))
            ref_low_r = r(reference["low"])
            low_sweep = low_r < ref_low_r and low_prev_r >= ref_low_r
            # [D4] 倫敦只看亞洲低價；紐約看倫敦高價或低價。
            high_sweep = False
            if session == "new_york":
                high_r = r(float(mid["high"][-1]))
                high_prev_r = r(float(mid["high"][-2]))
                ref_high_r = r(reference["high"])
                high_sweep = high_r > ref_high_r and high_prev_r <= ref_high_r
            # [D5] 同根掃高、掃低合併，不假定盤中先後。
            if not (low_sweep or high_sweep):
                return None
            # [D7] [E1] 只有空閒時的新清算事件能啟動一次搜尋。
            self.search_start = bar_start
            self.sweep_snapshot = {
                **self.candle_snapshot(ctx, mid, -1, prefix="sweep_"),
                **self.candle_snapshot(ctx, mid, -2, prefix="sweep_", suffix="_prev"),
                "reference_low": reference["low"],
                "reference_low_r": ref_low_r,
                "reference_high": reference["high"],
                "reference_high_r": r(reference["high"]),
                "low_sweep": low_sweep,
                "high_sweep": high_sweep,
                "sweep_open_time": bar_start.isoformat(),
                "sweep_close_time": bar_end.isoformat(),
                "sweep_prev_close_time": ends[-2].isoformat(),
            }

        if self.gap_direction is None:
            # [D6] [F3] 三根時間連續才辨識形態，不估算缺失 K 線。
            if count < p["gap_bars"]:
                return None
            first = count - p["gap_bars"]
            if not np.all(ends[first:-1] == starts[first + 1:]):
                return None
            # [D7] 甲不能早於清算根；逐根搜尋，鎖定丙最先收盤的缺口。
            if starts[first] < self.search_start:
                return None
            a_high = float(mid["high"][first])
            a_low = float(mid["low"][first])
            c_high = float(mid["high"][-1])
            c_low = float(mid["low"][-1])
            # [D1] [D6] 首尾界線取整後仍須嚴格分離，不加乙根條件。
            if r(a_high) < r(c_low):
                self.gap_direction = "up"
                self.gap_lower = a_high
                self.gap_upper = c_low
            elif r(a_low) > r(c_high):
                self.gap_direction = "down"
                self.gap_lower = c_high
                self.gap_upper = a_low
            else:
                return None
            self.gap_close_time = bar_end
            self.gap_snapshot = {
                **self.candle_snapshot(ctx, mid, first, prefix="fvg_a_"),
                **self.candle_snapshot(ctx, mid, -1, prefix="fvg_c_"),
                "gap_direction": self.gap_direction,
                "gap_lower": self.gap_lower,
                "gap_lower_r": r(self.gap_lower),
                "gap_upper": self.gap_upper,
                "gap_upper_r": r(self.gap_upper),
                "fvg_a_open_time": starts[first].isoformat(),
                "fvg_b_open_time": starts[first + 1].isoformat(),
                "fvg_c_open_time": bar_start.isoformat(),
                "fvg_c_close_time": bar_end.isoformat(),
            }
            return None  # [D8] 不在丙本身判反轉。

        # [D7] 已鎖定時忽略後續清算與其他 FVG，只等首次 D8 反轉。
        if bar_end <= self.gap_close_time:
            return None
        open_px = float(mid["open"][-1])
        close_px = float(mid["close"][-1])
        open_r = r(open_px)
        close_r = r(close_px)
        lower_r = r(self.gap_lower)
        upper_r = r(self.gap_upper)
        # [D8] 實體方向與完整越界都使用嚴格比較，不看影線穿越。
        reverse_up = (
            self.gap_direction == "down"
            and close_r > upper_r
            and close_r > open_r
        )
        reverse_down = (
            self.gap_direction == "up"
            and close_r < lower_r
            and close_r < open_r
        )
        if not (reverse_up or reverse_down):
            return None

        # [E2] [E3] 回撤價採鎖定缺口原始界線，只在反轉收盤後發單。
        direction = "long" if reverse_up else "short"
        entry_px = self.gap_upper if reverse_up else self.gap_lower
        # [S1] [S2] 止損取反轉 K 線實體端，沒有緩衝。
        stop_px = min(open_px, close_px) if reverse_up else max(open_px, close_px)
        entry_r = r(entry_px)
        stop_r = r(stop_px)
        # [S3] 首次反轉止損無效即棄置，不等待下一次反轉。
        valid_stop = stop_r < entry_r if reverse_up else stop_r > entry_r
        if not valid_stop:
            self.clear_setup()
            return None
        # [X1] [X2] 風險及固定目標完全用原價計算，之後不更改。
        risk = abs(entry_px - stop_px)
        reward = p["reward_multiple"] * risk
        target_px = entry_px + reward if reverse_up else entry_px - reward

        # 核對快照：沿用事件和 FVG 當時實際比較值，另記反轉當前及前根。
        snapshot = {
            **self.sweep_snapshot,
            **self.gap_snapshot,
            **self.candle_snapshot(ctx, mid, -1),
            **self.candle_snapshot(ctx, mid, -2, suffix="_prev"),
            "open_px_r": open_r,
            "close_r": close_r,
            "gap_lower_r": lower_r,
            "gap_upper_r": upper_r,
            "entry_price": entry_px,
            "entry_price_r": entry_r,
            "stop": stop_px,
            "stop_r": stop_r,
            "initial_risk": risk,
            "initial_risk_r": r(risk),
            "target": target_px,
            "target_r": r(target_px),
            "session": session,
            "signal_open_time": bar_start.isoformat(),
            "signal_close_time": bar_end.isoformat(),
            "expire_at": session_end.isoformat(),
        }
        # [D7] 發出即消耗，拒單也不重發。
        self.clear_setup()
        # [E1] [E2] [E3] 引擎在信號收盤後才使回撤掛單生效。
        # [E4] 引擎按 UTC 終點自動到期，不替換未成交掛單。
        # [P1] 使用平台基礎倉位比例，不依交易結果調整。
        # [S1] [X2] 止損與止盈隨掛單一起提交原值。
        return PlaceOrder(
            kind="limit",
            direction=direction,
            price=entry_px,
            stop=stop_px,
            target=target_px,
            size_factor=p["position_factor"],
            expire_at=session_end,
            indicators=snapshot,
        )
