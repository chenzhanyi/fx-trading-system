"""倫敦交易窗口亞洲區間清掃與 FVG／IFVG 回撤入場。"""

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "asia_start_hour": 0,
    "london_start_hour": 8,
    "london_end_hour": 13,
    "asia_bar_count": 96,
    "fvg_bars": 3,
    "stop_buffer": 0.1,
    "reward_multiple": 2,
    "position_fraction": 1,
}

# [S2] 基本信息指定的每點價格，屬於單位換算。
POINT_SIZE = float("0.0001")


# [D5] 以已取整的穿越邊界維護最小堆，每個區域只入堆一次。
def heap_push(heap, item):
    heap.append(item)
    child = len(heap) - 1
    while child > 0:
        parent = (child - 1) // 2
        if heap[parent][:2] <= item[:2]:
            break
        heap[child] = heap[parent]
        child = parent
    heap[child] = item


# [D5] 只移除本根已首次反向穿越的區域，避免重掃全部登記。
def heap_pop(heap):
    first = heap[0]
    tail = heap.pop()
    if heap:
        parent = 0
        child = parent * 2 + 1
        while child < len(heap):
            right = child + 1
            if right < len(heap) and heap[right][:2] < heap[child][:2]:
                child = right
            if tail[:2] <= heap[child][:2]:
                break
            heap[parent] = heap[child]
            parent = child
            child = parent * 2 + 1
        heap[parent] = tail
    return first[2]


def price_snapshot(current, previous):
    """記錄當前與前一根的原值、取整值，返回值只用於核對。"""
    snapshot = {}
    for field in ("high", "low", "close"):
        snapshot[field] = current[field]
        snapshot[f"{field}_r"] = current[f"{field}_r"]
        snapshot[f"{field}_prev"] = None if previous is None else previous[field]
        snapshot[f"{field}_prev_r"] = (
            None if previous is None else previous[f"{field}_r"]
        )
    return snapshot


class Strategy:
    title = "倫敦交易窗口亞洲區間清掃與 FVG／IFVG 回撤入場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        parameters = {**DEFAULTS, **params}
        for name, expected in DEFAULTS.items():
            value = parameters[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != expected
            ):
                raise ValueError(f"{name} 為固定參數，只接受 {expected}")
            parameters[name] = int(value) if isinstance(expected, int) else float(value)
        self.params = parameters

        # [D1] [D2] 所有跨 K 線狀態都從本次回測的空狀態開始。
        self.last_close_time = None
        self.bar_step = np.timedelta64(int("M5"[1:]), "m")
        self.session_date = None
        self.asia_start = None
        self.london_start = None
        self.london_end = None
        self.window_closed = False
        self.asia_next_time = None
        self.asia_count = 0
        self.asia_high = None
        self.asia_low = None
        self.asia_high_r = None
        self.asia_low_r = None
        self.asia_ready = False
        self.recent_bars = []
        self.upper_sweep = None
        self.lower_sweep = None
        self.bullish_zones = []
        self.bearish_zones = []

    def reset_session(self, local_time):
        # [D1] 直接設定倫敦當地鐘點，再轉 UTC，保留夏令時間語義。
        self.session_date = local_time.date()
        midnight = local_time.replace(hour=0, minute=0, second=0, microsecond=0, nanosecond=0)
        self.asia_start = midnight.replace(
            hour=self.params["asia_start_hour"]
        ).tz_convert("UTC")
        self.london_start = midnight.replace(
            hour=self.params["london_start_hour"]
        ).tz_convert("UTC")
        self.london_end = midnight.replace(
            hour=self.params["london_end_hour"]
        ).tz_convert("UTC")
        self.clear_session()
        self.window_closed = False
        self.asia_next_time = self.asia_start

    def clear_session(self):
        # [D1] [D5] [X2] 日界與窗口終點清除當日全部信號狀態。
        self.window_closed = True
        self.asia_next_time = None
        self.asia_count = 0
        self.asia_high = None
        self.asia_low = None
        self.asia_high_r = None
        self.asia_low_r = None
        self.asia_ready = False
        self.recent_bars = []
        self.upper_sweep = None
        self.lower_sweep = None
        self.bullish_zones = []
        self.bearish_zones = []

    def update_asia(self, ctx, current):
        # [D2] 只接受從起點逐根銜接、全根處在亞洲區間的資料。
        if not (
            self.asia_start <= current["start"]
            and current["end"] <= self.london_start
            and current["end"] - current["start"] == self.bar_step
            and current["start"] == self.asia_next_time
        ):
            return
        if self.asia_count == 0:
            self.asia_high = current["high"]
            self.asia_low = current["low"]
        else:
            self.asia_high = float(np.maximum(self.asia_high, current["high"]))
            self.asia_low = float(np.minimum(self.asia_low, current["low"]))
        self.asia_count += 1
        self.asia_next_time = current["end"]
        if (
            self.asia_count == self.params["asia_bar_count"]
            and current["end"] == self.london_start
        ):
            self.asia_high_r = ctx.round_price(self.asia_high)
            self.asia_low_r = ctx.round_price(self.asia_low)
            self.asia_ready = True

    def update_sweeps(self, current, previous, in_window):
        # [D4] 同根兩側條件獨立登記，各自覆蓋最近一次清掃。
        if not (in_window and self.asia_ready):
            return
        if current["high_r"] > self.asia_high_r and current["close_r"] < self.asia_high_r:
            self.upper_sweep = {
                "time": current["end"],
                "snapshot": price_snapshot(current, previous),
            }
        if current["low_r"] < self.asia_low_r and current["close_r"] > self.asia_low_r:
            self.lower_sweep = {
                "time": current["end"],
                "snapshot": price_snapshot(current, previous),
            }

    def confirm_inversions(self, heap, signed_close, current, sweep, in_window):
        newest = None
        # [D5] 嚴格越界才消耗原區域，取整後相等繼續留在堆內。
        while heap and heap[0][0] < signed_close:
            zone = heap_pop(heap)
            # [E4] 原始形成不晚於最近清掃，首次反轉嚴格晚於清掃。
            if (
                in_window
                and sweep is not None
                and zone["formed"] <= sweep["time"] < current["end"]
            ):
                # [E5] 多個首次反轉事件中保留原始形成最晚的區域。
                if newest is None or zone["formed"] > newest["zone"]["formed"]:
                    newest = {
                        "zone": zone,
                        "model": "IFVG",
                        "sweep": sweep,
                    }
        return newest

    def register_gap(self):
        # [D3] recent_bars 按已收盤資料順序保留相鄰的 A、B、C。
        if len(self.recent_bars) < self.params["fvg_bars"]:
            return None
        first, middle, current = self.recent_bars
        if first["start"] < self.asia_start:
            return None
        if current["low_r"] > first["high_r"]:
            direction = "long"
            lower, upper = first["high"], current["low"]
            lower_r, upper_r = first["high_r"], current["low_r"]
        elif current["high_r"] < first["low_r"]:
            direction = "short"
            lower, upper = current["high"], first["low"]
            lower_r, upper_r = current["high_r"], first["low_r"]
        else:
            return None
        zone = {
            "direction": direction,
            "formed": current["end"],
            "lower": lower,
            "upper": upper,
            "lower_r": lower_r,
            "upper_r": upper_r,
            "formation_snapshot": price_snapshot(current, middle),
            "first_snapshot": price_snapshot(first, None),
            "first_start": first["start"],
            "middle_start": middle["start"],
            "current_start": current["start"],
        }
        # [D5] 多頭以負下邊界排序，空頭以上邊界排序。
        if direction == "long":
            heap_push(self.bullish_zones, (-lower_r, zone["formed"], zone))
        else:
            heap_push(self.bearish_zones, (upper_r, zone["formed"], zone))
        return zone

    def scan_new(self, ctx, current):
        local_time = current["end"].tz_convert("Europe/London")
        if self.session_date != local_time.date():
            self.reset_session(local_time)                           # [D1]
        if current["end"] >= self.london_end:
            if not self.window_closed:
                self.clear_session()                                 # [X2]
            return {}, None
        if self.window_closed or current["start"] < self.asia_start:
            return {}, None

        self.update_asia(ctx, current)                                # [D2]
        previous = self.recent_bars[-1] if self.recent_bars else None
        # [D1] [F1] 全根在窗口內，而且本次收盤嚴格早於窗口終點。
        in_window = (
            current["start"] >= self.london_start
            and current["end"] < self.london_end
        )
        self.update_sweeps(current, previous, in_window)               # [D4]
        short_event = self.confirm_inversions(
            self.bullish_zones, -current["close_r"], current,
            self.upper_sweep, in_window,
        )                                                            # [D5] [E4]
        long_event = self.confirm_inversions(
            self.bearish_zones, current["close_r"], current,
            self.lower_sweep, in_window,
        )                                                            # [D5] [E4]
        events = {"long": long_event, "short": short_event}
        self.recent_bars.append(current)
        if len(self.recent_bars) > self.params["fvg_bars"]:
            self.recent_bars.pop(0)
        zone = self.register_gap()                                    # [D3]
        if in_window and zone is not None:
            sweep = self.lower_sweep if zone["direction"] == "long" else self.upper_sweep
            if sweep is not None and zone["formed"] > sweep["time"]:
                # [E3] 本次新 FVG 嚴格晚於最近對應清掃。
                # [E5] 常規模型覆蓋同方向的 IFVG 事件。
                events[zone["direction"]] = {
                    "zone": zone,
                    "model": "FVG",
                    "sweep": sweep,
                }
        return events, price_snapshot(current, previous)

    def on_bar(self, ctx):
        # [D1] 規則單固定為 M5 判定。
        if ctx.timeframe != "M5":
            raise ValueError("此策略的判定週期固定為 M5")
        bars = ctx.bars("M5", self.params["asia_bar_count"] + self.params["fvg_bars"])
        close_times = bars["close_time"].to_numpy()
        start = 0 if self.last_close_time is None else int(
            np.searchsorted(close_times, self.last_close_time, side="right")
        )
        events = {}
        current_snapshot = None
        latest_time = None
        if start < len(bars):
            open_times = bars["open_time"].to_numpy()
            # [D2] 先取 NumPy 數組，首次按序初始化，之後只推進新增 K 線。
            mid = {
                field: (
                    bars[f"bid_{field}"].to_numpy()[start:]
                    + bars[f"ask_{field}"].to_numpy()[start:]
                ) / 2
                for field in ("high", "low", "close")
            }
            for offset in range(len(bars) - start):
                index = start + offset
                current = {"start": open_times[index], "end": close_times[index]}
                for field in ("high", "low", "close"):
                    current[field] = float(mid[field][offset])
                    current[f"{field}_r"] = ctx.round_price(current[field])
                events, current_snapshot = self.scan_new(ctx, current)
                latest_time = current["end"]
                self.last_close_time = latest_time

        local_now = ctx.now.tz_convert("Europe/London")
        if self.session_date != local_now.date():
            self.reset_session(local_now)                             # [D1]
            events = {}
        if ctx.now >= self.london_end and not self.window_closed:
            self.clear_session()                                     # [X2]
            events = {}

        # [X2] 若到期後平台仍顯示掛單，先撤單，期間狀態已照常推進。
        if ctx.order is not None and (
            ctx.now >= self.london_end
            or (ctx.order.expire_at is not None and ctx.now >= ctx.order.expire_at)
        ):
            return CancelOrder(reason="倫敦交易窗口結束")
        # [E5] [F3] 已有持倉或掛單時，當次新信號作廢。
        # [S3] [X1] 持倉沿用掛單設定的止損與止盈，由平台管理出場。
        if ctx.position is not None or ctx.order is not None:
            return None
        # [F1] [F3] 僅提交本次剛收盤的事件，且亞洲區間完整可用。
        if (
            not self.asia_ready
            or self.window_closed
            or latest_time != ctx.now
            or not any(events.values())
        ):
            return None

        # [D6] [F2] [F3] 只在提交新掛單時取最近一根已收盤 H1。
        hourly = ctx.bars("H1", 1)
        if len(hourly) < 1:
            return None
        h1_open = float(
            (hourly["bid_open"].to_numpy()[-1] + hourly["ask_open"].to_numpy()[-1]) / 2
        )
        h1_close = float(
            (hourly["bid_close"].to_numpy()[-1] + hourly["ask_close"].to_numpy()[-1]) / 2
        )
        h1_open_r = ctx.round_price(h1_open)
        h1_close_r = ctx.round_price(h1_close)
        if h1_close_r > h1_open_r:
            direction = "long"
        elif h1_close_r < h1_open_r:
            direction = "short"
        else:
            return None
        event = events.get(direction)
        if event is None:
            return None
        zone = event["zone"]
        buffer_price = self.params["stop_buffer"] * POINT_SIZE
        # [E1] [E2] 回撤限價單取區域起始端，價格保留計算原值。
        # [S1] [S2] 做空在上界外止損，做多在下界外止損。
        if direction == "long":
            entry = zone["upper"]
            stop = zone["lower"] - buffer_price
            sign = 1
        else:
            entry = zone["lower"]
            stop = zone["upper"] + buffer_price
            sign = -1
        # [X1] 名義風險按掛單價計算，成交後保持初始目標。
        risk = abs(entry - stop)
        target = entry + sign * self.params["reward_multiple"] * risk

        # [D3] [D4] [D5] [D6] 核對快照不參與信號判斷。
        snapshot = dict(current_snapshot)
        snapshot.update({
            "model": event["model"],
            "asia_high": self.asia_high,
            "asia_high_r": self.asia_high_r,
            "asia_low": self.asia_low,
            "asia_low_r": self.asia_low_r,
            "asia_count": self.asia_count,
            "zone_lower": zone["lower"],
            "zone_lower_r": zone["lower_r"],
            "zone_upper": zone["upper"],
            "zone_upper_r": zone["upper_r"],
            "zone_formed": zone["formed"].isoformat(),
            "zone_a_start": zone["first_start"].isoformat(),
            "zone_b_start": zone["middle_start"].isoformat(),
            "zone_c_start": zone["current_start"].isoformat(),
            "sweep_time": event["sweep"]["time"].isoformat(),
            "signal_time": ctx.now.isoformat(),
            "h1_open": h1_open,
            "h1_open_r": h1_open_r,
            "h1_close": h1_close,
            "h1_close_r": h1_close_r,
            "entry": entry,
            "entry_r": ctx.round_price(entry),
            "stop": stop,
            "stop_r": ctx.round_price(stop),
            "target": target,
            "target_r": ctx.round_price(target),
        })
        for name, value in zone["formation_snapshot"].items():
            snapshot[f"fvg_{name}"] = value
        for name, value in zone["first_snapshot"].items():
            snapshot[f"fvg_a_{name}"] = value
        for name, value in event["sweep"]["snapshot"].items():
            snapshot[f"sweep_{name}"] = value

        return PlaceOrder(
            kind="limit",                                             # [E1] [E2]
            direction=direction,
            price=entry,
            stop=stop,                                                # [S1] [S2] [S3]
            target=target,                                            # [X1]
            size_factor=self.params["position_fraction"],             # [P1]
            expire_at=self.london_end,                                # [E2] [X2]
            indicators=snapshot,
        )
