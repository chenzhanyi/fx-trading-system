"""按規則單實現 D1 方向、H4 結構與 H1 柱狀圖翻轉。"""

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "fast_period": 12,
    "slow_period": 26,
    "signal_period": 9,
    "warmup": 260,
    "distance_period": 100,
    "distance_factor": 1,
    "pivot_span": 2,
    "swing_lookback": 100,
    "cross_wait": 2,
    "stop_buffer": 0.1,
    "reward_multiple": 2,
    "position_fraction": 1,
}


class Strategy:
    title = "MACD 多週期：日線方向、H4 結構與 H1 翻轉"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != default or not np.isfinite(value)):
                raise ValueError(f"{name} 為固定參數，只接受 {default}")
            p[name] = int(value) if isinstance(default, int) else float(value)

        self.params = p
        # [S3] 基本信息中的固定價格單位，並非新增的策略參數。
        self.pip_size = float("0.0001")
        # [D5] 僅保存已經確認的價格極值，不保存舊窗口的 MACD。
        self.h1_lows = []
        self.h1_highs = []
        self.h4_lows = []
        self.h4_highs = []
        self.last_h1_close = None
        self.last_h4_pivot_close = None
        # [D7] 結構事件與極值更新各有時鐘，缺失資料不補發結構。
        self.last_h4_close = None
        self.candidate_direction = None
        self.candidate_kind = None
        self.candidate_time = None
        self.candidate_wait = 0
        self.candidate_snapshot = {}

    def clear_candidate(self):
        # [D7] 清除、替換、持倉及發單消耗共用同一組候選狀態。
        self.candidate_direction = None
        self.candidate_kind = None
        self.candidate_time = None
        self.candidate_wait = 0
        self.candidate_snapshot = {}

    def missing_data(self, h4_frame):
        # [F2] 缺失時停止新入場；恢復後重新建立價格極值資料。
        self.clear_candidate()
        self.h1_lows.clear()
        self.h1_highs.clear()
        self.h4_lows.clear()
        self.h4_highs.clear()
        self.last_h1_close = None
        self.last_h4_pivot_close = None
        if self.last_h4_close is not None and len(h4_frame):
            self.last_h4_close = h4_frame["close_time"].to_numpy()[-1]

    def prices(self, frame):
        # [D2] 一次轉換每個所需欄位；指標全程使用中間價原值。
        data = {
            name: frame[name].to_numpy(dtype=float)
            for name in ("bid_close", "ask_close", "bid_low", "ask_low",
                         "bid_high", "ask_high")
        }
        data["mid_close"] = (data["bid_close"] + data["ask_close"]) / 2
        data["mid_low"] = (data["bid_low"] + data["ask_low"]) / 2
        data["mid_high"] = (data["bid_high"] + data["ask_high"]) / 2
        data["open_time"] = frame["open_time"].to_numpy()
        data["close_time"] = frame["close_time"].to_numpy()
        return data

    def macd(self, values):
        # [D2] 每次由本次固定窗口首值重新初始化，絕不沿用舊 EMA。
        p = self.params
        fast_alpha = 2 / (p["fast_period"] + 1)
        slow_alpha = 2 / (p["slow_period"] + 1)
        signal_alpha = 2 / (p["signal_period"] + 1)
        line = np.empty(len(values), dtype=float)
        signal = np.empty(len(values), dtype=float)
        fast = float(values[0])
        slow = fast
        signal_value = 0
        line[0] = 0
        signal[0] = 0
        # 固定窗口的 EMA 遞推是規則指定的重算；此處不掃描結構。
        for index in range(1, len(values)):
            close_px = float(values[index])
            fast = fast + fast_alpha * (close_px - fast)
            slow = slow + slow_alpha * (close_px - slow)
            macd_value = fast - slow
            signal_value = signal_value + signal_alpha * (macd_value - signal_value)
            line[index] = macd_value
            signal[index] = signal_value
        return line, signal, line - signal

    def value_snapshot(self, ctx, snapshot, name, value):
        # [D2] 快照只記錄，交易條件不從快照讀取。
        snapshot[name] = float(value)
        snapshot[name + "_r"] = ctx.round_price(float(value))

    def line_snapshot(self, ctx, snapshot, prefix, line, signal, index):
        # [D2] 當根和前根來自同一次固定窗口計算。
        self.value_snapshot(ctx, snapshot, prefix + "macd", line[index])
        self.value_snapshot(ctx, snapshot, prefix + "macd_prev", line[index - 1])
        self.value_snapshot(ctx, snapshot, prefix + "signal", signal[index])
        self.value_snapshot(ctx, snapshot, prefix + "signal_prev", signal[index - 1])

    def pivot_record(self, data, center, side, samples, rounded):
        # [D5] 記住價格、中心時間與確認時間；指標留待當次窗口現算。
        span = self.params["pivot_span"]
        quote_name = "bid_low" if side == "low" else "ask_high"
        return {
            "time": data["open_time"][center],
            "confirmed": data["close_time"][center + span],
            "left_time": data["open_time"][center - span],
            "price": float(samples[span]),
            "price_r": float(rounded[span]),
            "quote": float(data[quote_name][center]),
            "samples": tuple(float(value) for value in samples),
            "samples_r": tuple(float(value) for value in rounded),
        }

    def prime_swings(self, ctx, data, end, lows, highs):
        # [D5] 只在初次可用或資料中斷後，向量化建立窗口內的已確認極值。
        p = self.params
        span = p["pivot_span"]
        width = 2 * span + 1
        start = end - p["swing_lookback"] + 1
        lows.clear()
        highs.clear()
        for side, storage in (("low", lows), ("high", highs)):
            raw = data["mid_" + side][start:end + 1]
            rounded = np.array([ctx.round_price(float(value)) for value in raw])
            windows = np.lib.stride_tricks.sliding_window_view(rounded, width)
            centers = windows[:, span:span + 1]
            if side == "low":
                mask = ((centers < windows[:, :span]).all(axis=1)
                        & (centers < windows[:, span + 1:]).all(axis=1))
            else:
                mask = ((centers > windows[:, :span]).all(axis=1)
                        & (centers > windows[:, span + 1:]).all(axis=1))
            for left in np.flatnonzero(mask):
                center = start + left + span
                storage.append(self.pivot_record(
                    data, center, side, raw[left:left + width], rounded[left:left + width]))

    def advance_swings(self, ctx, data, end, lows, highs):
        # [D5] 每根新 K 線只確認一個新中心，並移除左側鄰根已出窗口的極值。
        p = self.params
        span = p["pivot_span"]
        boundary = data["open_time"][end - p["swing_lookback"] + 1]
        while lows and lows[0]["left_time"] < boundary:
            lows.pop(0)
        while highs and highs[0]["left_time"] < boundary:
            highs.pop(0)
        center = end - span
        left = center - span
        for side, storage in (("low", lows), ("high", highs)):
            raw = data["mid_" + side][left:end + 1]
            rounded = np.array([ctx.round_price(float(value)) for value in raw])
            if side == "low":
                confirmed = (rounded[span] < rounded[:span].min()
                             and rounded[span] < rounded[span + 1:].min())
            else:
                confirmed = (rounded[span] > rounded[:span].max()
                             and rounded[span] > rounded[span + 1:].max())
            if confirmed:
                storage.append(self.pivot_record(data, center, side, raw, rounded))

    def pivot_snapshot(self, snapshot, prefix, pivot):
        # [D5] 保存中心及實際比較過的全部鄰根；快照不參與判斷。
        span = self.params["pivot_span"]
        snapshot[prefix + "_time"] = str(pivot["time"])
        snapshot[prefix + "_confirmed"] = str(pivot["confirmed"])
        for index, (value, rounded) in enumerate(zip(pivot["samples"], pivot["samples_r"])):
            if index < span:
                name = prefix + f"_left_{span - index}"
            elif index > span:
                name = prefix + f"_right_{index - span}"
            else:
                name = prefix
            snapshot[name] = value
            snapshot[name + "_r"] = rounded

    def maintain_candidate(self, direction, macd_r, signal_r):
        # [D7] 方向失配清除；交叉候選還須嚴格維持同向線序。
        if self.candidate_direction is None:
            return
        if self.candidate_direction != direction:
            self.clear_candidate()
        elif self.candidate_kind == "cross":
            valid = macd_r > signal_r if direction == 1 else macd_r < signal_r
            if not valid:
                self.clear_candidate()

    def h4_structure(self, ctx, data, line, signal, end, direction, d1_line, holding):
        # [D7] 先累計建立之後的新 H4，再判斷失效及新結構替換。
        event_time = data["close_time"][end]
        if self.candidate_time is not None and event_time > self.candidate_time:
            self.candidate_wait += 1
        macd_r = ctx.round_price(float(line[end]))
        signal_r = ctx.round_price(float(signal[end]))
        self.maintain_candidate(direction, macd_r, signal_r)
        if holding or direction == 0:
            self.clear_candidate()  # [D7] [F1] 持倉及無日線方向均不登記候選。
            return

        p = self.params
        macd_prev_r = ctx.round_price(float(line[end - 1]))
        signal_prev_r = ctx.round_price(float(signal[end - 1]))
        # [D3] [E1] [E2] 當根嚴格穿越，前根相等可以形成交叉。
        if direction == 1:
            crossed = macd_r > signal_r and macd_prev_r <= signal_prev_r
        else:
            crossed = macd_r < signal_r and macd_prev_r >= signal_prev_r
        sigma = float(np.std(line[end - p["distance_period"] + 1:end + 1], ddof=0))
        threshold = p["distance_factor"] * sigma
        sigma_r = ctx.round_price(sigma)
        signed_threshold = threshold if direction == 1 else -threshold
        threshold_r = ctx.round_price(signed_threshold)
        # [D4] 標準差、MACD 與正負門檻分別取整後比較。
        cross_ok = crossed and sigma_r != 0 and (
            macd_r > threshold_r if direction == 1 else macd_r < threshold_r)

        # [D6] 只在第二個極值此次首次確認時檢查背離；MACD 不讀舊快照。
        pivots = self.h4_lows if direction == 1 else self.h4_highs
        divergence = False
        first = None
        second = None
        first_macd = None
        second_macd = None
        if len(pivots) >= 2 and pivots[-1]["confirmed"] == event_time:
            first, second = pivots[-2], pivots[-1]
            first_index = int(np.searchsorted(data["open_time"], first["time"]))
            second_index = int(np.searchsorted(data["open_time"], second["time"]))
            first_macd = float(line[first_index])
            second_macd = float(line[second_index])
            first_macd_r = ctx.round_price(first_macd)
            second_macd_r = ctx.round_price(second_macd)
            if direction == 1:
                divergence = (second["price_r"] < first["price_r"]
                              and second_macd_r > first_macd_r)
            else:
                divergence = (second["price_r"] > first["price_r"]
                              and second_macd_r < first_macd_r)
        if not (cross_ok or divergence):
            return

        snapshot = {}
        self.line_snapshot(ctx, snapshot, "structure_h4_", line, signal, end)
        self.value_snapshot(ctx, snapshot, "structure_d1_macd", d1_line[-1])
        self.value_snapshot(ctx, snapshot, "structure_d1_macd_prev", d1_line[-2])
        self.value_snapshot(ctx, snapshot, "structure_h4_sigma", sigma)
        self.value_snapshot(ctx, snapshot, "structure_h4_threshold", signed_threshold)
        if first is not None:
            side = "low" if direction == 1 else "high"
            self.pivot_snapshot(snapshot, "structure_h4_" + side + "_prev", first)
            self.pivot_snapshot(snapshot, "structure_h4_" + side, second)
            self.value_snapshot(ctx, snapshot, "structure_h4_pivot_macd_prev", first_macd)
            self.value_snapshot(ctx, snapshot, "structure_h4_pivot_macd", second_macd)
        # [D7] 同根交叉與背離成立時選背離；任何新合格結構都重新開始等待。
        self.candidate_direction = direction
        self.candidate_kind = "divergence" if divergence else "cross"
        self.candidate_time = event_time
        self.candidate_wait = 0
        self.candidate_snapshot = snapshot

    def on_bar(self, ctx):
        # [D1] [E5] 判定週期固定 H1，不聲明其他可調優週期。
        if ctx.timeframe != "H1":
            raise ValueError("本策略的判定週期固定為 H1")
        p = self.params
        d1_need = p["warmup"] + 1
        h4_need = p["warmup"] + max(p["distance_period"], p["swing_lookback"])
        h1_need = p["warmup"] + p["swing_lookback"]
        d1_frame = ctx.bars("D1", d1_need)
        h4_frame = ctx.bars("H4", h4_need)
        h1_frame = ctx.bars("H1", h1_need)
        # [D2] ctx.bars 只交出收盤不晚於判定時刻的 K 線。
        if len(d1_frame) < d1_need or len(h4_frame) < h4_need or len(h1_frame) < h1_need:
            self.missing_data(h4_frame)  # [F2]
            return None

        d1_close = (d1_frame["bid_close"].to_numpy(dtype=float)
                    + d1_frame["ask_close"].to_numpy(dtype=float)) / 2
        h4 = self.prices(h4_frame)
        h1 = self.prices(h1_frame)
        # [F2] EMA 的完整輸入，以及極值識別的尾端完整窗口，均須存在。
        valid = np.isfinite(d1_close).all()
        for data in (h4, h1):
            valid = valid and np.isfinite(data["mid_close"]).all()
            for name in ("mid_low", "mid_high", "bid_low", "ask_high"):
                valid = valid and np.isfinite(data[name][-p["swing_lookback"]:]).all()
        if not valid:
            self.missing_data(h4_frame)
            return None
        d1_line, d1_signal, d1_hist = self.macd(d1_close)
        h4_line, h4_signal, h4_hist = self.macd(h4["mid_close"])
        h1_line, h1_signal, h1_hist = self.macd(h1["mid_close"])
        if not all(np.isfinite(values).all() for values in (
                d1_line, d1_signal, d1_hist, h4_line, h4_signal, h4_hist,
                h1_line, h1_signal, h1_hist)):
            self.missing_data(h4_frame)  # [F2]
            return None

        # [D7] [F1] 每次先以最新 D1 的取整 MACD 更新方向。
        d1_r = ctx.round_price(float(d1_line[-1]))
        direction = 1 if d1_r > 0 else -1 if d1_r < 0 else 0
        holding = ctx.position is not None
        if holding or direction == 0 or self.candidate_direction != direction:
            self.clear_candidate()  # [D7] [F2] 零值日線亦清除候選。

        h4_end = len(h4_line) - 1
        # [D7] 初次資料齊備僅處理最新結構，不補發較早的交叉或背離。
        if self.last_h4_close is None:
            new_h4 = (h4_end,)
        else:
            new_h4 = np.flatnonzero(h4["close_time"] > self.last_h4_close)
        if self.last_h4_pivot_close is None:
            initial_end = int(new_h4[0]) if len(new_h4) else h4_end
            self.prime_swings(ctx, h4, initial_end, self.h4_lows, self.h4_highs)
            self.last_h4_pivot_close = h4["close_time"][initial_end]
        for end in new_h4:
            if h4["close_time"][end] > self.last_h4_pivot_close:
                self.advance_swings(ctx, h4, end, self.h4_lows, self.h4_highs)
                self.last_h4_pivot_close = h4["close_time"][end]
            self.h4_structure(ctx, h4, h4_line, h4_signal, end, direction, d1_line, holding)
            self.last_h4_close = h4["close_time"][end]
        self.maintain_candidate(direction, ctx.round_price(float(h4_line[-1])),
                                ctx.round_price(float(h4_signal[-1])))  # [D7]

        # [D5] H1 極值獨立增量推進，持倉期間也只記錄已確認價格。
        h1_end = len(h1_line) - 1
        if self.last_h1_close is None:
            self.prime_swings(ctx, h1, h1_end, self.h1_lows, self.h1_highs)
        else:
            for end in np.flatnonzero(h1["close_time"] > self.last_h1_close):
                self.advance_swings(ctx, h1, end, self.h1_lows, self.h1_highs)
        self.last_h1_close = h1["close_time"][-1]
        # [X2] 持倉僅由引擎按初始止損或止盈整筆退出，不改價、不鐘點平倉。
        if holding or self.candidate_direction is None:
            return None
        # [E6] H1 必須嚴格晚於建立時刻；交叉當根不計入等待根數。
        if h1["close_time"][-1] <= self.candidate_time:
            return None
        if self.candidate_kind == "cross" and self.candidate_wait < p["cross_wait"]:
            return None
        hist_r = ctx.round_price(float(h1_hist[-1]))
        hist_prev_r = ctx.round_price(float(h1_hist[-2]))
        if self.candidate_direction == 1:
            triggered = hist_r > 0 and hist_prev_r <= 0  # [E1] [E3] [E5]
            pivots = self.h1_lows
            reference = float(h1["ask_close"][-1])  # [X2]
            reference_prev = float(h1["ask_close"][-2])
        else:
            triggered = hist_r < 0 and hist_prev_r >= 0  # [E2] [E4] [E5]
            pivots = self.h1_highs
            reference = float(h1["bid_close"][-1])  # [X2]
            reference_prev = float(h1["bid_close"][-2])
        if not triggered or not pivots:
            return None  # [S1] [S3] [F2] 缺少相應極值不以其他價格代替。

        direction = self.candidate_direction
        pivot = pivots[-1]  # [D5] [S1] 中心時間最晚的已確認 H1 極值。
        # [S2] [S3] 買價低外移或賣價高外移，提交價格保留原值。
        stop = pivot["quote"] - direction * p["stop_buffer"] * self.pip_size
        stop_r = ctx.round_price(stop)
        reference_r = ctx.round_price(reference)
        if not (stop_r < reference_r if direction == 1 else stop_r > reference_r):
            return None  # [F3] 取整後必須嚴格處於風險一側。
        risk = direction * (reference - stop)
        target = reference + direction * p["reward_multiple"] * risk  # [X1] [X2]

        snapshot = dict(self.candidate_snapshot)
        snapshot["candidate_kind"] = self.candidate_kind
        snapshot["candidate_time"] = str(self.candidate_time)
        snapshot["candidate_wait"] = self.candidate_wait
        snapshot["cross_wait"] = p["cross_wait"]
        snapshot["signal_time"] = str(h1["close_time"][-1])
        self.value_snapshot(ctx, snapshot, "d1_macd", d1_line[-1])
        self.value_snapshot(ctx, snapshot, "d1_macd_prev", d1_line[-2])
        self.line_snapshot(ctx, snapshot, "h4_", h4_line, h4_signal, h4_end)
        self.line_snapshot(ctx, snapshot, "h1_", h1_line, h1_signal, h1_end)
        self.value_snapshot(ctx, snapshot, "h1_hist", h1_hist[-1])
        self.value_snapshot(ctx, snapshot, "h1_hist_prev", h1_hist[-2])
        self.value_snapshot(ctx, snapshot, "zero", 0)
        self.pivot_snapshot(snapshot, "h1_stop_pivot", pivot)
        self.value_snapshot(ctx, snapshot, "h1_stop_quote", pivot["quote"])
        self.value_snapshot(ctx, snapshot, "reference", reference)
        self.value_snapshot(ctx, snapshot, "reference_prev", reference_prev)
        self.value_snapshot(ctx, snapshot, "stop", stop)
        self.value_snapshot(ctx, snapshot, "risk", risk)
        self.value_snapshot(ctx, snapshot, "target", target)
        self.clear_candidate()  # [D7] 發出指令即消耗，拒單亦不重用。
        # [E1] [E2] [E6] 市價開倉；[P1] 使用平台基礎倉位的固定比例。
        return Open("long" if direction == 1 else "short", stop=stop, target=target,
                    indicators=snapshot, size_factor=p["position_fraction"])
