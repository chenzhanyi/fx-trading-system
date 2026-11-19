"""流動性清掃、CHoCH 與 FVG 回撤反轉；規則編號對應同目錄規則單。"""

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {
    "swing_left": 2,
    "swing_right": 2,
    "structure_lookback": 100,
    "entry_fraction": 0.5,
    "stop_buffer": 0.1,
    "size_factor": 1,
}

# [D1] [S3] 基本信息指定的價格單位，並非額外可調參數。
POINT_PRICE = float("0.0001")


class Strategy:
    title = "流動性清掃、CHoCH 與 FVG 回撤反轉"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 為固定參數，只接受 {default!r}")
            p[name] = int(value) if isinstance(default, int) else float(value)

        self.params = p
        # [F2] 所需數據的固定窗口；已見根數只按實際存在的 H1 累加。
        self.required_bars = (p["structure_lookback"] + p["swing_left"]
                              + p["swing_right"] + 1)
        self.last_close_time = None
        self.seen_bars = 0
        # [D2] [D3] 各類擺點按所在 K 線時間排列，確認事件增量登記及過期。
        self.swing_highs = []
        self.swing_lows = []
        # [D4] [D6] 每次新回測從無候選開始。
        self.candidate = None

    def make_swing(self, kind, values, rounded_windows, row, first_value,
                   bar_times, close_times, confirmation):
        """[D2] 保存已確認擺點及其實際比較輸入；不保存未來資料。"""
        left = self.params["swing_left"]
        right = self.params["swing_right"]
        width = left + right + 1
        pivot = confirmation - right
        window_start = first_value + row
        return {
            "kind": kind,
            "bar_time": bar_times[pivot],
            "confirmation_time": close_times[confirmation],
            "confirmation_index": self.seen_bars - len(close_times) + confirmation + 1,
            "price": float(values[pivot]),
            "price_r": float(rounded_windows[row, left]),
            "window": tuple(float(v) for v in values[window_start:window_start + width]),
            "window_r": tuple(float(v) for v in rounded_windows[row]),
        }

    def collect_structure(self, ctx, high, low, bar_times, close_times, start):
        # [D3] 窗口為當前根之前的指定根數，兩端包含。
        earliest = self.seen_bars - self.params["structure_lookback"]
        while (self.swing_highs
               and self.swing_highs[0]["confirmation_index"] < earliest):
            self.swing_highs.pop(0)
        while (self.swing_lows
               and self.swing_lows[0]["confirmation_index"] < earliest):
            self.swing_lows.pop(0)

        left = self.params["swing_left"]
        right = self.params["swing_right"]
        width = left + right + 1
        count = len(close_times)
        first_confirmation = max(start, width - 1)
        current_high = None
        current_low = None
        if first_confirmation < count:
            # [D1] [D2] 只計算尚未處理的確認事件所需窗口。
            # 首次以當次可見歷史初始化結構；往後通常只比較一個固定寬度窗口。
            first_value = first_confirmation - width + 1
            high_r = np.array([ctx.round_price(v) for v in high[first_value:]])
            low_r = np.array([ctx.round_price(v) for v in low[first_value:]])
            high_windows = sliding_window_view(high_r, width)
            low_windows = sliding_window_view(low_r, width)
            high_pivots = high_windows[:, left:left + 1]
            low_pivots = low_windows[:, left:left + 1]
            high_mask = (np.all(high_pivots > high_windows[:, :left], axis=1)
                         & np.all(high_pivots > high_windows[:, left + 1:], axis=1))
            low_mask = (np.all(low_pivots < low_windows[:, :left], axis=1)
                        & np.all(low_pivots < low_windows[:, left + 1:], axis=1))

            # [D2] 僅登記本次新增的確認；不重掃既有擺點或歷史清掃候選。
            for row in np.flatnonzero(high_mask):
                confirmation = first_confirmation + int(row)
                swing = self.make_swing("high", high, high_windows, int(row),
                                        first_value, bar_times, close_times, confirmation)
                if swing["confirmation_index"] < earliest:
                    continue
                if confirmation == count - 1:
                    current_high = swing
                else:
                    self.swing_highs.append(swing)
            for row in np.flatnonzero(low_mask):
                confirmation = first_confirmation + int(row)
                swing = self.make_swing("low", low, low_windows, int(row),
                                        first_value, bar_times, close_times, confirmation)
                if swing["confirmation_index"] < earliest:
                    continue
                if confirmation == count - 1:
                    current_low = swing
                else:
                    self.swing_lows.append(swing)

        # [D3] [D6] 先取得本次池，再保存本根確認事件，供下一次判定使用。
        pool_highs = tuple(self.swing_highs)
        pool_lows = tuple(self.swing_lows)
        if current_high is not None:
            self.swing_highs.append(current_high)
        if current_low is not None:
            self.swing_lows.append(current_low)
        return pool_highs, pool_lows

    def bar_snapshot(self, ctx, high, low, close, bar_times, close_times, prefix=""):
        """只記錄原值及取整值，不把快照作為交易條件的輸入。"""
        values = {
            "high": high[-1], "low": low[-1], "close": close[-1],
            "high_prev": high[-2], "low_prev": low[-2], "close_prev": close[-2],
        }
        snap = {}
        for name, value in values.items():
            snap[prefix + name] = float(value)
            snap[prefix + name + "_r"] = ctx.round_price(value)
        # [D2] 補足當前與前一根確認窗口的其餘原始高低價，僅記錄、不參與判斷。
        width = self.params["swing_left"] + self.params["swing_right"] + 1
        for offset in range(2, width + 1):
            high_key = prefix + f"high_back_{offset}"
            low_key = prefix + f"low_back_{offset}"
            snap[high_key] = float(high[-1 - offset])
            snap[high_key + "_r"] = ctx.round_price(high[-1 - offset])
            snap[low_key] = float(low[-1 - offset])
            snap[low_key + "_r"] = ctx.round_price(low[-1 - offset])
        snap[prefix + "bar_time"] = str(bar_times[-1])
        snap[prefix + "close_time"] = str(close_times[-1])
        snap[prefix + "bar_time_prev"] = str(bar_times[-2])
        snap[prefix + "close_time_prev"] = str(close_times[-2])
        return snap

    def add_swing_snapshot(self, snap, prefix, swing):
        """記錄被選擺點的確認依據，含每個嚴格比較的原值與取整值。"""
        snap[prefix] = swing["price"]
        snap[prefix + "_r"] = swing["price_r"]
        snap[prefix + "_bar_time"] = str(swing["bar_time"])
        snap[prefix + "_confirmation_time"] = str(swing["confirmation_time"])
        snap[prefix + "_pivot_offset"] = self.params["swing_left"]
        for offset, (value, rounded) in enumerate(zip(swing["window"], swing["window_r"])):
            key = f"{prefix}_window_{offset}"
            snap[key] = value
            snap[key + "_r"] = rounded

    def on_bar(self, ctx):
        # [D1] 固定 H1，所有結構、清掃及缺口只使用已收盤的中間價。
        bars = ctx.bars("H1", self.required_bars)
        count = len(bars)
        if count == 0:
            return None
        bar_times = bars["open_time"].to_numpy()
        close_times = bars["close_time"].to_numpy()
        start = (0 if self.last_close_time is None else
                 int(np.searchsorted(close_times, self.last_close_time, side="right")))
        if start == count:
            return None
        high = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        low = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        close = (bars["bid_close"].to_numpy() + bars["ask_close"].to_numpy()) / 2

        # [D6] 結構持續推進，啟動時只允許當次剛收盤 K 線建立清掃。
        self.seen_bars += count - start
        pool_highs, pool_lows = self.collect_structure(
            ctx, high, low, bar_times, close_times, start)
        self.last_close_time = close_times[-1]

        # [D6] [F2] 有持倉或掛單時不保留入場候選。
        # [S3] [X3] 沿用掛單附帶的原始保護價，不修改、不主動平倉或撤單。
        if ctx.position is not None or ctx.order is not None:
            self.candidate = None
            return None

        if self.candidate is None:
            # [F1] [F2] 清掃僅在 H1 支撐阻力處，取滿窗口且池內同時有高低擺點。
            if (self.seen_bars < self.required_bars
                    or not pool_highs or not pool_lows):
                return None
            support = pool_lows[-1]                              # [D3]
            resistance = pool_highs[-1]                          # [D3]
            high_r = ctx.round_price(high[-1])
            low_r = ctx.round_price(low[-1])
            close_r = ctx.round_price(close[-1])
            close_prev_r = ctx.round_price(close[-2])
            long_sweep = (low_r < support["price_r"]              # [E3]
                          and close_r > support["price_r"]
                          and close_prev_r >= support["price_r"]
                          and close_r <= resistance["price_r"])
            short_sweep = (high_r > resistance["price_r"]         # [E4]
                           and close_r < resistance["price_r"]
                           and close_prev_r <= resistance["price_r"]
                           and close_r >= support["price_r"])
            if long_sweep == short_sweep:                        # [E3] [E4] 雙向或均無則放棄。
                return None

            direction = "long" if long_sweep else "short"
            level = support if long_sweep else resistance
            reference = resistance if long_sweep else support
            extreme = float(low[-1] if long_sweep else high[-1])
            snap = self.bar_snapshot(ctx, high, low, close, bar_times,
                                     close_times, "sweep_")
            self.add_swing_snapshot(snap, "sweep_support", support)
            self.add_swing_snapshot(snap, "sweep_resistance", resistance)
            snap["sweep_seen_bars"] = self.seen_bars
            snap["required_bars"] = self.required_bars
            # [D4] 凍結方向、清掃時刻、水位、反向參考與清掃極值，不接受替換。
            self.candidate = {
                "direction": direction,
                "stage": "choch",
                "sweep_bar_time": bar_times[-1],
                "sweep_close_time": close_times[-1],
                "level": level["price"],
                "level_r": level["price_r"],
                "reference": reference["price"],
                "reference_r": reference["price_r"],
                "extreme": extreme,
                "extreme_r": ctx.round_price(extreme),
                "choch_bar_time": None,
                "choch_close_time": None,
                "sweep_snapshot": snap,
                "choch_snapshot": {},
            }
            return None                                         # [E1] [E5] 清掃當根不確認 CHoCH。

        candidate = self.candidate
        direction = candidate["direction"]
        high_r = ctx.round_price(high[-1])
        low_r = ctx.round_price(low[-1])
        close_r = ctx.round_price(close[-1])
        close_prev_r = ctx.round_price(close[-2])

        # [D4] [D6] 先判失效；失效本次只清空，不另建候選，等價不失效。
        invalid = ((direction == "long" and low_r < candidate["extreme_r"])
                   or (direction == "short" and high_r > candidate["extreme_r"]))
        if invalid:
            self.candidate = None
            return None

        # [E1] [E5] 清掃後首次收盤穿越凍結參考，前收盤可等於參考。
        if candidate["stage"] == "choch":
            crossed = ((direction == "long" and close_prev_r <= candidate["reference_r"]
                        and close_r > candidate["reference_r"])
                       or (direction == "short" and close_prev_r >= candidate["reference_r"]
                           and close_r < candidate["reference_r"]))
            if not crossed:
                return None
            candidate["stage"] = "fvg"
            candidate["choch_bar_time"] = bar_times[-1]
            candidate["choch_close_time"] = close_times[-1]
            candidate["choch_snapshot"] = self.bar_snapshot(
                ctx, high, low, close, bar_times, close_times, "choch_")

        # [D5] [E6] 三根連續實存 H1；首個同向缺口須屬於本次清掃及 CHoCH 歷程。
        front = count - 2 - 1
        if (bar_times[front] < candidate["sweep_bar_time"]
                or close_times[-1] < candidate["choch_close_time"]):
            return None
        front_high_r = ctx.round_price(high[front])
        front_low_r = ctx.round_price(low[front])
        if direction == "long":
            if not low_r > front_high_r:                         # [D5]
                return None
            lower, upper = float(high[front]), float(low[-1])
        else:
            if not high_r < front_low_r:                         # [D5]
                return None
            lower, upper = float(high[-1]), float(low[front])

        # [D6] [E6] 首個合格缺口即消耗候選，後續驗證或引擎拒單均不重送。
        self.candidate = None
        price = lower + self.params["entry_fraction"] * (upper - lower)  # [E6]
        price_r = ctx.round_price(price)
        buffer_price = self.params["stop_buffer"] * POINT_PRICE
        if direction == "long":
            stop = lower - buffer_price                          # [S1] [S3]
            target_pool = pool_highs
        else:
            stop = upper + buffer_price                          # [S2] [S3]
            target_pool = pool_lows
        stop_r = ctx.round_price(stop)

        # [X1] [X2] 方向內最近的歷史停頓價；按取整價排序，同價以最後所在時間勝出。
        target_swing = None
        for swing in target_pool:
            if direction == "long":
                eligible = swing["price_r"] > price_r
                better = (target_swing is None
                          or swing["price_r"] <= target_swing["price_r"])
            else:
                eligible = swing["price_r"] < price_r
                better = (target_swing is None
                          or swing["price_r"] >= target_swing["price_r"])
            if eligible and better:
                target_swing = swing
        if target_swing is None:                                 # [F2] [X2]
            return None
        target = target_swing["price"]
        target_r = target_swing["price_r"]
        valid_prices = ((direction == "long" and stop_r < price_r < target_r)
                        or (direction == "short" and stop_r > price_r > target_r))
        if not valid_prices:                                    # [F2] 價格取整後必須嚴格位於兩側。
            return None

        # 核對快照：包含本次、前根、三根式前根，以及凍結的清掃和 CHoCH 比較值。
        snap = dict(candidate["sweep_snapshot"])
        snap.update(candidate["choch_snapshot"])
        snap.update(self.bar_snapshot(ctx, high, low, close, bar_times, close_times))
        values = {
            "sweep_level": candidate["level"],
            "sweep_extreme": candidate["extreme"],
            "choch_reference": candidate["reference"],
            "fvg_front_high": float(high[front]),
            "fvg_front_low": float(low[front]),
            "fvg_lower": lower, "fvg_upper": upper,
            "entry": price, "stop": stop, "target": target,
        }
        for name, value in values.items():
            snap[name] = value
            snap[name + "_r"] = ctx.round_price(value)
        snap["fvg_front_bar_time"] = str(bar_times[front])
        snap["fvg_front_close_time"] = str(close_times[front])
        snap["seen_bars"] = self.seen_bars
        # X2 比較過的每個候選價及選中擺點的確認輸入，全部僅用於記錄。
        for offset, swing in enumerate(target_pool):
            key = f"target_pool_{offset}"
            snap[key] = swing["price"]
            snap[key + "_r"] = swing["price_r"]
            snap[key + "_bar_time"] = str(swing["bar_time"])
            snap[key + "_confirmation_time"] = str(swing["confirmation_time"])
        self.add_swing_snapshot(snap, "target_swing", target_swing)

        # [E2] [E6] 只掛回撤單，不附期限、不因後續信號撤換。
        # [S3] [X3] 保護價提交未取整原值，成交後持有至初始止損或固定止盈。
        # [P1] 只指定基礎倉位比例，不另算手數、風險比例或加倉。
        return PlaceOrder(kind="limit", direction=direction, price=price, stop=stop,
                          target=target, size_factor=self.params["size_factor"],
                          indicators=snap)
