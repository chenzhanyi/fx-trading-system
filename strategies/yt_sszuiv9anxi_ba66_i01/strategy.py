"""MAEE 日線支阻回撤與五期均線突破；僅實現同目錄規則單。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Open
from fx.indicators import atr


DEFAULTS = {
    "entry_period": 5,
    "value_period": 50,
    "long_exit_period": 100,
    "atr_multiple": 1,
    "atr_period": 20,
    "pivot_span": 2,
    "exit_mode": 1,
    "target_buffer_atr": 0.15,
    "activation_r": 1,
    "size_factor": 1,
}


class Strategy:
    title = "MAEE 日線支阻回撤與五期均線突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, value in p.items():
            if name == "exit_mode":
                if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2:
                    raise ValueError("exit_mode 只接受範圍內的整數")
            else:
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or value != DEFAULTS[name]):
                    raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
                p[name] = DEFAULTS[name]

        self.params = p
        # [D1] [D6] [F2] 僅取規則單所需的共同有限窗口。
        self.lookback = max(
            p["entry_period"] + 1, p["value_period"], p["long_exit_period"],
            p["atr_period"] + 1, p["pivot_span"] * 2 + 2,
        )
        self.last_close_time = None
        self.last_lines = {}
        self.pivot_highs = []
        self.pivot_lows = []
        # [D5] 等待只保存已見資料；所有跨根狀態在此初始化。
        self.wait_direction = None
        self.wait_zone_low = None
        self.wait_zone_high = None
        self.wait_pivot_time = None
        self.wait_zone_kind = None
        self.wait_extreme = None
        self.wait_touch_time = None
        self.wait_touch_values = {}
        # [S2] [X1] [X2] [X4] 每筆成交的固定出場選擇及盈利保護狀態。
        self.position_entry_time = None
        self.trade_mode = None
        self.entry_price = None
        self.initial_stop = None
        self.risk_distance = None
        self.activation_price = None
        self.trend_active = False

    def make_pivot(self, ctx, mid, times, index, kind):
        # [D2] [D4] 保存擺點原價與影線區；取整只供比較。
        open_px = float(mid["open"][index])
        close_px = float(mid["close"][index])
        if kind == "high":
            price = float(mid["high"][index])
            zone_low, zone_high = max(open_px, close_px), price
        else:
            price = float(mid["low"][index])
            zone_low, zone_high = price, min(open_px, close_px)
        return {
            "time": times[index], "kind": kind, "price": price,
            "price_r": ctx.round_price(price),
            "zone_low": zone_low, "zone_high": zone_high,
            "zone_low_r": ctx.round_price(zone_low),
            "zone_high_r": ctx.round_price(zone_high),
        }

    def initialize_pivots(self, ctx, mid, times):
        # [D6] 首次只用本根以前的資料初始化，不回補等待或交易。
        span = self.params["pivot_span"]
        width = span * 2 + 1
        if len(times) - 1 < width:
            return
        high_r = np.array([ctx.round_price(x) for x in mid["high"][:-1]])
        low_r = np.array([ctx.round_price(x) for x in mid["low"][:-1]])
        high_windows = np.lib.stride_tricks.sliding_window_view(high_r, width)
        low_windows = np.lib.stride_tricks.sliding_window_view(low_r, width)
        # [D2] 左右鄰域均為嚴格比較；取整同價不構成擺點。
        high_centers = high_windows[:, span:span + 1]
        low_centers = low_windows[:, span:span + 1]
        high_mask = (np.all(high_centers > high_windows[:, :span], axis=1)
                     & np.all(high_centers > high_windows[:, span + 1:], axis=1))
        low_mask = (np.all(low_centers < low_windows[:, :span], axis=1)
                    & np.all(low_centers < low_windows[:, span + 1:], axis=1))
        # [D6] 各保留最近兩個，不隨取數窗口滑動刪除。
        self.pivot_highs = [
            self.make_pivot(ctx, mid, times, int(index) + span, "high")
            for index in np.flatnonzero(high_mask)[-2:]
        ]
        self.pivot_lows = [
            self.make_pivot(ctx, mid, times, int(index) + span, "low")
            for index in np.flatnonzero(low_mask)[-2:]
        ]

    def confirm_latest_pivot(self, ctx, mid, times):
        # [D2] [D6] 本次交易判定結束後，僅檢查本根剛完成的鄰域。
        span = self.params["pivot_span"]
        width = span * 2 + 1
        if len(times) < width:
            return
        high_r = np.array([ctx.round_price(x) for x in mid["high"][-width:]])
        low_r = np.array([ctx.round_price(x) for x in mid["low"][-width:]])
        is_high = (np.all(high_r[span] > high_r[:span])
                   and np.all(high_r[span] > high_r[span + 1:]))
        is_low = (np.all(low_r[span] < low_r[:span])
                  and np.all(low_r[span] < low_r[span + 1:]))
        index = len(times) - span - 1
        if is_high:
            self.pivot_highs.append(self.make_pivot(ctx, mid, times, index, "high"))
            self.pivot_highs = self.pivot_highs[-2:]
        if is_low:
            self.pivot_lows.append(self.make_pivot(ctx, mid, times, index, "low"))
            self.pivot_lows = self.pivot_lows[-2:]

    def market_values(self, mid):
        # [D1] 所有指標在本次 ctx.bars 的中間價有限窗口上現算。
        close_px = mid["close"]
        values = {}
        for field in ("high", "low", "close"):
            values[field] = float(mid[field][-1])
            values[f"{field}_prev"] = float(mid[field][-2]) if len(close_px) >= 2 else None
        for name, parameter in (
            ("entry_ma", "entry_period"), ("value_ma", "value_period"),
            ("long_exit_ma", "long_exit_period"),
        ):
            period = self.params[parameter]
            values[name] = float(np.mean(close_px[-period:])) if len(close_px) >= period else None
            if len(close_px) >= period + 1:
                values[f"{name}_prev"] = float(np.mean(close_px[-period - 1:-1]))
            else:
                # 僅供快照：百期前值可來自上一判定已見的有限窗口。
                values[f"{name}_prev"] = self.last_lines.get(name)
        values["atr"] = atr(mid["high"], mid["low"], close_px, self.params["atr_period"])
        values["atr_prev"] = atr(
            mid["high"][:-1], mid["low"][:-1], close_px[:-1], self.params["atr_period"],
        )
        return values

    def structure(self):
        # [D3] [E1] 最近兩高、兩低均嚴格同向；不要求交替。
        if len(self.pivot_highs) < 2 or len(self.pivot_lows) < 2:
            return None
        high_new, high_old = self.pivot_highs[-1]["price_r"], self.pivot_highs[-2]["price_r"]
        low_new, low_old = self.pivot_lows[-1]["price_r"], self.pivot_lows[-2]["price_r"]
        if high_new > high_old and low_new > low_old:
            return "long"
        if high_new < high_old and low_new < low_old:
            return "short"
        return None

    def structure_values(self):
        # [D3] [D4] 快照保留實際結構比較值及兩個候選區邊界。
        values = {}
        for kind, pivots in (("high", self.pivot_highs), ("low", self.pivot_lows)):
            if pivots:
                values[f"pivot_{kind}"] = pivots[-1]["price"]
                values[f"pivot_{kind}_zone_low"] = pivots[-1]["zone_low"]
                values[f"pivot_{kind}_zone_high"] = pivots[-1]["zone_high"]
            if len(pivots) >= 2:
                values[f"pivot_{kind}_prev"] = pivots[-2]["price"]
        return values

    def choose_zone(self, direction, close_prev_r, high_r, low_r):
        # [D4] 僅考察最近高、低區；轉換區資格與新觸及分別檢查。
        selected = None
        preferred_kind = "low" if direction == "long" else "high"
        for pivot in (self.pivot_highs[-1], self.pivot_lows[-1]):
            lower, upper = pivot["zone_low_r"], pivot["zone_high_r"]
            if direction == "long":
                eligible = pivot["kind"] == "low" or close_prev_r > upper
                touched = close_prev_r >= upper and low_r <= upper and high_r >= lower
            else:
                eligible = pivot["kind"] == "high" or close_prev_r < lower
                touched = close_prev_r <= lower and high_r >= lower and low_r <= upper
            if eligible and touched:
                if (selected is None or pivot["time"] > selected["time"]
                        or (pivot["time"] == selected["time"] and pivot["kind"] == preferred_kind)):
                    selected = pivot
        return selected

    def clear_wait(self):
        # [D5] 失效或第一次交叉評估結束即消耗，不因指令被拒恢復。
        self.wait_direction = None
        self.wait_zone_low = None
        self.wait_zone_high = None
        self.wait_pivot_time = None
        self.wait_zone_kind = None
        self.wait_extreme = None
        self.wait_touch_time = None
        self.wait_touch_values = {}

    def numeric_snapshot(self, ctx, values):
        # 快照只記錄，從不把此函數的輸出用於交易判斷。
        snapshot = {}
        for name, value in values.items():
            if value is not None and math.isfinite(value):
                snapshot[name] = float(value)
                snapshot[f"{name}_r"] = ctx.round_price(value)
        return snapshot

    def position_instruction(self, ctx, values, close_time):
        pos = ctx.position
        # [D5] 持倉期間不建立等待；結構由 on_bar 繼續更新。
        self.clear_wait()
        if self.position_entry_time != pos.entry_time:
            # [S2] [X1] [X2] [X4] 沿用訊號時凍結的止損及模式，以實際成交價固定 R。
            self.position_entry_time = pos.entry_time
            self.entry_price = pos.entry_price
            self.risk_distance = abs(self.entry_price - self.initial_stop)
            sign = 1 if pos.direction == "long" else -1
            self.activation_price = self.entry_price + sign * self.params["activation_r"] * self.risk_distance
            self.trend_active = False
        if self.trade_mode == 0:
            return None  # [X2] 波段固定目標及硬止損完全交由引擎。
        if close_time <= self.position_entry_time:
            return None  # [X4] 只在成交後已收盤的日線啟用。

        r = ctx.round_price
        close_r, activation_r = r(values["close"]), r(self.activation_price)
        active_before = self.trend_active
        # [X4] 先更新永久啟用旗標；相等達標，僅使用收盤價。
        if ((pos.direction == "long" and close_r >= activation_r)
                or (pos.direction == "short" and close_r <= activation_r)):
            self.trend_active = True
        name = "value_ma" if self.trade_mode == 1 else "long_exit_ma"
        exit_ma = values[name]
        if not self.trend_active or exit_ma is None:
            return None
        # [X3] [X4] 啟用後只查本根嚴格越界，不要求收盤交叉。
        exit_r = r(exit_ma)
        should_close = ((pos.direction == "long" and close_r < exit_r)
                        or (pos.direction == "short" and close_r > exit_r))
        if not should_close:
            return None
        snapshot = self.numeric_snapshot(ctx, {
            **values, "exit_ma": exit_ma, "exit_ma_prev": values[f"{name}_prev"],
            "entry_price": self.entry_price, "initial_stop": self.initial_stop,
            "initial_risk": self.risk_distance, "activation_price": self.activation_price,
            "activation_price_prev": self.activation_price,
        })
        snapshot["trend_active_before"] = active_before
        snapshot["trend_active"] = self.trend_active
        snapshot["exit_mode"] = self.trade_mode
        return Close("日線收盤越過已啟用的趨勢均線", indicators=snapshot)  # [X3] [X4]

    def entry_instruction(self, ctx, values, close_time, count):
        # [X4] 觀察到空倉後，下一筆成交必須重新啟用。
        self.position_entry_time = None
        self.trade_mode = None
        self.entry_price = None
        self.initial_stop = None
        self.risk_distance = None
        self.activation_price = None
        self.trend_active = False
        direction = self.structure()
        r = ctx.round_price
        close_r, high_r, low_r = r(values["close"]), r(values["high"]), r(values["low"])
        if self.wait_direction is None:
            if direction is None or values["close_prev"] is None:
                return None
            zone = self.choose_zone(direction, r(values["close_prev"]), high_r, low_r)
            if zone is None:
                return None
            # [D4] [D5] [E2] 首次觸及凍結所選區域及原擺點時間。
            self.wait_direction = direction
            self.wait_zone_low = zone["zone_low"]
            self.wait_zone_high = zone["zone_high"]
            self.wait_pivot_time = zone["time"]
            self.wait_zone_kind = zone["kind"]
            self.wait_extreme = values["low"] if direction == "long" else values["high"]
            self.wait_touch_time = close_time
            self.wait_touch_values = {**values, **self.structure_values()}

        direction = self.wait_direction
        # [D5] [F1] 建立當根亦先檢查失效；失效當根不另建等待。
        invalid = (self.structure() != direction
                   or (direction == "long" and close_r < r(self.wait_zone_low))
                   or (direction == "short" and close_r > r(self.wait_zone_high)))
        if invalid:
            self.clear_wait()
            return None
        # [D5] 原價極值供止損運算，與擺點及區域一樣不先量化。
        extreme_prev = self.wait_extreme
        if direction == "long":
            self.wait_extreme = min(self.wait_extreme, values["low"])
        else:
            self.wait_extreme = max(self.wait_extreme, values["high"])
        if values["entry_ma"] is None or values["entry_ma_prev"] is None:
            return None
        entry_r, entry_prev_r = r(values["entry_ma"]), r(values["entry_ma_prev"])
        close_prev_r = r(values["close_prev"])
        # [E3] [E4] [E5] 本根嚴格越過，前根另一側含相等。
        crossed = ((direction == "long" and close_r > entry_r and close_prev_r <= entry_prev_r)
                   or (direction == "short" and close_r < entry_r and close_prev_r >= entry_prev_r))
        if not crossed:
            return None

        a = values["atr"]
        mode = self.params["exit_mode"]  # [X1] [X2] 開倉前選定，持倉不切換。
        stop, target = None, None
        if math.isfinite(a):
            # [S1] [S2] 訊號根極值及 ATR 原值凍結，提交後不移動。
            sign = 1 if direction == "long" else -1
            stop = self.wait_extreme - sign * self.params["atr_multiple"] * a
            if mode == 0:
                # [X2] 前根已確認的最近擺點，訊號 ATR 的內側緩衝。
                pivot_price = (self.pivot_highs[-1]["price"] if direction == "long"
                               else self.pivot_lows[-1]["price"])
                target = pivot_price - sign * self.params["target_buffer_atr"] * a

        # [F2] 共同暖機、指標定義、ATR 及止損／目標所在側均須成立。
        ready = (count >= self.lookback
                 and all(values[name] is not None and math.isfinite(values[name]) for name in (
                     "entry_ma", "entry_ma_prev", "value_ma", "long_exit_ma",
                 ))
                 and len(self.pivot_highs) >= 2 and len(self.pivot_lows) >= 2
                 and math.isfinite(a) and r(a) > 0 and stop is not None and math.isfinite(stop))
        if ready:
            ready = r(stop) < close_r if direction == "long" else r(stop) > close_r
        if ready and mode == 0:
            ready = (target is not None and math.isfinite(target)
                     and (r(target) > close_r if direction == "long" else r(target) < close_r))

        snapshot = {}
        if ready:
            raw_values = {
                **values, **self.structure_values(), "zone_low": self.wait_zone_low,
                "zone_high": self.wait_zone_high, "retrace_extreme": self.wait_extreme,
                "retrace_extreme_prev": extreme_prev, "stop": stop, "target": target,
            }
            snapshot = self.numeric_snapshot(ctx, raw_values)
            snapshot.update(self.numeric_snapshot(ctx, {
                f"touch_{name}": value for name, value in self.wait_touch_values.items()
            }))
            # [D4] 均線疊合只作記錄，水平區自身已具有相同入場資格。
            snapshot["value_ma_overlap"] = (
                r(self.wait_zone_low) <= r(values["value_ma"]) <= r(self.wait_zone_high)
            )
            snapshot["zone_pivot_time"] = str(self.wait_pivot_time)
            snapshot["zone_kind"] = self.wait_zone_kind
            snapshot["touch_time"] = str(self.wait_touch_time)
            snapshot["exit_mode"] = mode
            snapshot["history_bars"] = count
        # [D5] 先用尚未消耗的等待評估 E2、F1、F2；首次交叉必消耗。
        self.clear_wait()
        if not ready:
            return None
        # [S2] [X1] [X2] 開倉指令發出前凍結；拒單後空倉判定會清除此筆狀態。
        self.initial_stop = stop
        self.trade_mode = mode
        # [E6] [P1] 收盤發市價指令；下一可成交 M1 及基礎倉位由平台處理。
        return Open(direction, stop=stop, target=target, indicators=snapshot,
                    size_factor=self.params["size_factor"])

    def on_bar(self, ctx):
        # [D1] 本版本僅允許 D1 判定，不宣告其他可調優週期。
        if ctx.timeframe != "D1":
            raise ValueError("規則單僅允許 D1 判定週期")
        bars = ctx.bars("D1", self.lookback)
        if len(bars) == 0:
            return None  # [D6] 尚無已收盤日線。
        times = bars["open_time"].to_numpy()
        close_times = bars["close_time"].to_numpy()
        close_time = close_times[-1]
        if self.last_close_time is not None and close_time <= self.last_close_time:
            return None  # [D6] 不重複處理同一根已收盤日線。
        # [D1] 一次轉成數組；中間價保留原始精度。
        mid = {
            field: (bars[f"bid_{field}"].to_numpy() + bars[f"ask_{field}"].to_numpy()) / 2
            for field in ("open", "high", "low", "close")
        }
        if self.last_close_time is None:
            self.initialize_pivots(ctx, mid, times)  # [D6]
        values = self.market_values(mid)
        # [D6] 先以截至前根的結構、區域與等待狀態作本根判定。
        if ctx.position is None:
            instruction = self.entry_instruction(ctx, values, close_time, len(bars))
        else:
            instruction = self.position_instruction(ctx, values, close_time)
        # [D2] [D6] 新確認擺點延至下次使用，持倉時亦持續更新。
        self.confirm_latest_pivot(ctx, mid, times)
        self.last_close_time = close_time
        self.last_lines = {name: values[name] for name in ("entry_ma", "value_ma", "long_exit_ma")}
        return instruction
