"""唐奇安通道與 EMA 順勢突破；規則對應見各段註釋。"""

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open


DEFAULTS = {
    "signal_minutes": 30,
    "ema_period": 200,
    "channel_period": 20,
    "stop_buffer": 0.1,
    "size_factor": 1,
}

# [S3] 基本信息的固定點值：十進制的負四次方；不是新增策略參數。
POINT_PRICE = 1 / (2 * (2 + 2 + 1)) ** (2 + 2)


class Strategy:
    title = "唐奇安通道與 200 EMA 順勢突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value != default
            ):
                raise ValueError(f"{name} 固定為 {default}")
            p[name] = int(value) if isinstance(default, int) else float(value)

        self.params = p
        # [D1] [D5] 僅保存已取得的完整合成線所推進的狀態。
        self.last_complete_time = None
        self.ema = None
        self.ema_prev = None
        self.close = None
        self.close_prev = None
        self.bid_close = None
        self.bid_close_prev = None
        self.ask_close = None
        self.ask_close_prev = None
        # [D3] 單調佇列只保留通道窗口內仍可能成為極值的線。
        self.n_complete = 0
        self.upper_queue = []
        self.lower_queue = []
        self.upper = None
        self.upper_r = None
        self.upper_prev = None
        self.upper_prev_r = None
        self.lower = None
        self.lower_r = None
        self.lower_prev = None
        self.lower_prev_r = None
        self.upper_up = False
        self.lower_down = False
        # [E3] 計數器與事件證據跨交易保存，不消耗已使用的事件。
        self.events = []
        self.upper_event_count = 0
        self.lower_event_count = 0
        self.prior_events = ()
        self.prior_upper_count = 0
        self.prior_lower_count = 0

    def advance_channel(self, ctx, high, low, close_px, bid_close, ask_close, end_time):
        # [D1] [D2] 這個方法每次只接收一根新完成合成線的原值。
        self.close_prev = self.close
        self.close = float(close_px)
        self.bid_close_prev = self.bid_close
        self.bid_close = float(bid_close)
        self.ask_close_prev = self.ask_close
        self.ask_close = float(ask_close)
        self.n_complete += 1
        period = self.params["channel_period"]
        expired = self.n_complete - period

        # [D3] 極值按未取整值求取；下列比較屬於極值算法，非事件比較。
        # 每個元素僅進出佇列一次，不重掃舊窗口。
        while self.upper_queue and self.upper_queue[0][0] <= expired:
            self.upper_queue.pop(0)
        while self.upper_queue and self.upper_queue[-1][1] <= high:
            self.upper_queue.pop()
        self.upper_queue.append((self.n_complete, float(high)))
        while self.lower_queue and self.lower_queue[0][0] <= expired:
            self.lower_queue.pop(0)
        while self.lower_queue and self.lower_queue[-1][1] >= low:
            self.lower_queue.pop()
        self.lower_queue.append((self.n_complete, float(low)))
        if self.n_complete < period:
            return

        # [D2] [D3] 原值保存供遞推和快照；軌道事件只比較平台取整值。
        self.upper_prev, self.upper_prev_r = self.upper, self.upper_r
        self.lower_prev, self.lower_prev_r = self.lower, self.lower_r
        self.upper = self.upper_queue[0][1]
        self.lower = self.lower_queue[0][1]
        self.upper_r = ctx.round_price(self.upper)
        self.lower_r = ctx.round_price(self.lower)
        if self.upper_prev is None:
            return
        self.upper_up = self.upper_r > self.upper_prev_r
        self.lower_down = self.lower_r < self.lower_prev_r

        # [E3] 先保存 t 之前的事件及計數，再加入 t；同線事件不互相支持。
        self.prior_events = tuple(self.events)
        self.prior_upper_count = self.upper_event_count
        self.prior_lower_count = self.lower_event_count
        event = {
            "time": str(end_time),
            "upper": self.upper,
            "upper_r": self.upper_r,
            "upper_prev": self.upper_prev,
            "upper_prev_r": self.upper_prev_r,
            "lower": self.lower,
            "lower_r": self.lower_r,
            "lower_prev": self.lower_prev,
            "lower_prev_r": self.lower_prev_r,
            "upper_up": self.upper_up,
            "lower_down": self.lower_down,
        }
        self.events.append(event)
        self.upper_event_count += int(self.upper_up)
        self.lower_event_count += int(self.lower_down)
        if len(self.events) > period:
            old = self.events.pop(0)
            self.upper_event_count -= int(old["upper_up"])
            self.lower_event_count -= int(old["lower_down"])

    def snapshot(self, ctx):
        # [D2] [D3] [D5] 快照僅記錄，不回饋交易判斷。
        snap = {
            "signal_time": str(self.last_complete_time),
            "upper": self.upper,
            "upper_r": self.upper_r,
            "upper_prev": self.upper_prev,
            "upper_prev_r": self.upper_prev_r,
            "lower": self.lower,
            "lower_r": self.lower_r,
            "lower_prev": self.lower_prev,
            "lower_prev_r": self.lower_prev_r,
            "upper_up": self.upper_up,
            "lower_down": self.lower_down,
            "prior_upper_count": self.prior_upper_count,
            "prior_lower_count": self.prior_lower_count,
        }
        for name, current, previous in (
            ("close", self.close, self.close_prev),
            ("ema", self.ema, self.ema_prev),
            ("bid_close", self.bid_close, self.bid_close_prev),
            ("ask_close", self.ask_close, self.ask_close_prev),
        ):
            snap[name] = current
            snap[f"{name}_r"] = None if current is None else ctx.round_price(current)
            snap[f"{name}_prev"] = previous
            snap[f"{name}_prev_r"] = None if previous is None else ctx.round_price(previous)
        # [E3] 展開此前窗口每次事件比較的原值及取整值，供逐項核算。
        for offset, event in enumerate(self.prior_events, 1):
            for name, value in event.items():
                snap[f"prior_event_{offset}_{name}"] = value
        return snap

    def on_bar(self, ctx):
        p = self.params
        signal_span = np.timedelta64(p["signal_minutes"], "m")
        half_span = np.timedelta64(p["signal_minutes"] // 2, "m")
        now_time = ctx.now.tz_convert("UTC").to_datetime64()
        # [D1] UTC 午夜對齊；非合成線收盤判定不取行情、不發指令。
        if (now_time - now_time.astype("datetime64[D]")) % signal_span != np.timedelta64(0, "m"):
            return None
        if self.last_complete_time is not None and now_time <= self.last_complete_time:
            return None

        # [D1] [D5] 嚴格使用所需數據表的窗口，不取額外歷史。
        required = max(p["ema_period"], 2 * p["channel_period"] + 1)
        bars = ctx.bars("M15", 2 * required + 1)
        if len(bars) < 2:
            return None
        starts = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        ends = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        # [D1] 僅相鄰、各自足長、首尾相接且首根對齊 UTC 分組的線能配對。
        complete = (
            ((starts[:-1] - starts[:-1].astype("datetime64[D]")) % signal_span == np.timedelta64(0, "m"))
            & (ends[:-1] - starts[:-1] == half_span)
            & (starts[1:] == ends[:-1])
            & (ends[1:] - starts[1:] == half_span)
        )
        pair_rows = np.flatnonzero(complete)
        if len(pair_rows) == 0 or ends[pair_rows[-1] + 1] != now_time:
            return None
        n_available = len(pair_rows)
        initializing = self.ema is None
        if initializing:
            # [D5] 首次必須在本次回看內同時具備播種及事件窗口。
            if n_available < required:
                return None
        else:
            # [D5] 已初始化後，僅合成並處理上次之後的新線。
            pair_rows = pair_rows[ends[pair_rows + 1] > self.last_complete_time]
        if len(pair_rows) == 0:
            return None

        # [D1] 各側先分別合成完整 OHLC，再按 [D2] 取同名算術平均。
        synthetic = {}
        for side in ("bid", "ask"):
            for field in ("open", "high", "low", "close"):
                values = bars[f"{side}_{field}"].to_numpy()
                if field == "open":
                    aggregated = values[pair_rows]
                elif field == "high":
                    aggregated = np.maximum(values[pair_rows], values[pair_rows + 1])
                elif field == "low":
                    aggregated = np.minimum(values[pair_rows], values[pair_rows + 1])
                else:
                    aggregated = values[pair_rows + 1]
                synthetic[f"{side}_{field}"] = aggregated
        mid = {
            field: (synthetic[f"bid_{field}"] + synthetic[f"ask_{field}"]) / 2
            for field in ("open", "high", "low", "close")
        }
        new_ends = ends[pair_rows + 1]

        # [D4] [D5] 中間收盤 EMA：首次 SMA 播種，其後永不重播種。
        alpha = 2 / (p["ema_period"] + 1)
        if initializing:
            self.ema = float(mid["close"][:p["ema_period"]].mean())
            self.ema_prev = None
        for index in range(len(pair_rows)):
            if not initializing or index >= p["ema_period"]:
                self.ema_prev = self.ema
                self.ema = alpha * float(mid["close"][index]) + (1 - alpha) * self.ema
            self.advance_channel(
                ctx, mid["high"][index], mid["low"][index], mid["close"][index],
                synthetic["bid_close"][index], synthetic["ask_close"][index], new_ends[index],
            )
            self.last_complete_time = new_ends[index]

        # [D3] [D5] 持久狀態不能補足本次回看中不存在的通道窗口。
        if n_available < p["channel_period"]:
            return None
        buffer_price = p["stop_buffer"] * POINT_PRICE                  # [S3]
        pos = ctx.position
        if pos is not None:                                           # [E4] [X1]
            # [S4] [S5] 只推進既有倉位的止損，不因方向訊號換倉。
            if pos.direction == "long":
                candidate = self.lower - buffer_price
                candidate_prev = self.lower_prev - buffer_price
            else:
                candidate = self.upper + buffer_price
                candidate_prev = self.upper_prev + buffer_price
            candidate_r = ctx.round_price(candidate)                  # [D2]
            stop_r = ctx.round_price(pos.stop)                        # [D2]
            improves = (
                candidate_r > stop_r if pos.direction == "long" else candidate_r < stop_r
            )                                                        # [S5]
            if not improves:
                return None
            executable = self.bid_close if pos.direction == "long" else self.ask_close
            executable_r = ctx.round_price(executable)                # [D2] [X2]
            crossed = (
                candidate_r >= executable_r
                if pos.direction == "long" else candidate_r <= executable_r
            )                                                        # [X2]
            if crossed:
                snap = self.snapshot(ctx)
                snap.update({
                    "candidate": candidate,
                    "candidate_r": candidate_r,
                    "candidate_prev": candidate_prev,
                    "candidate_prev_r": ctx.round_price(candidate_prev),
                    "position_stop": float(pos.stop),
                    "position_stop_r": stop_r,
                    "executable_close": executable,
                    "executable_close_r": executable_r,
                })
                return Close("通道候選止損達到可執行側收盤", indicators=snap, fraction=1)  # [X2] [P1]
            return Modify(stop=candidate)                            # [S5] 使用原值

        # [E3] [E4] 當前窗口足以判定此前每個事件，且空倉無掛單才可開倉。
        if ctx.order is not None or n_available < 2 * p["channel_period"] + 1:
            return None
        close_r = ctx.round_price(self.close)                         # [D2] [F3]
        ema_r = ctx.round_price(self.ema)                             # [D2] [F3]
        long_signal = self.upper_up and self.prior_lower_count > 0     # [E1] [E3]
        short_signal = self.lower_down and self.prior_upper_count > 0  # [E2] [E3]
        if long_signal and close_r > ema_r:                           # [F1] [F3]
            direction = "long"
            stop = self.lower - buffer_price                         # [S1] [S3]
        elif short_signal and close_r < ema_r:                        # [F2] [F3]
            direction = "short"
            stop = self.upper + buffer_price                         # [S2] [S3]
        else:
            return None
        snap = self.snapshot(ctx)
        snap["initial_stop"] = stop
        snap["initial_stop_r"] = ctx.round_price(stop)
        # [E4] 市價、信號不延後；[X1] 無固定止盈；[P1] 使用平台基礎倉位倍數。
        return Open(direction, stop=stop, target=None, indicators=snap, size_factor=p["size_factor"])
