"""紐約開盤首根 K 線突破與 FVG 回踩雙模式策略。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open, PlaceOrder


DEFAULTS = {
    "scalping": True,
    "open_hour": 9,
    "open_minute": 30,
    "window_minutes": 60,
    "stop_buffer": 0.1,
    "scalp_rr": 3,
    "day_rr": 2,
    "size_factor": 1,
}

NEW_YORK = "America/New_York"
EURUSD_POINT = float("0.0001")
FVG_BARS = 2 + 1


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Gap:
    number: int
    direction: str
    lower: Price
    upper: Price
    boundary: Price
    first_stop: float
    first_open: np.datetime64
    second_open: np.datetime64
    confirmed_at: np.datetime64


@dataclass(frozen=True)
class RetestStart:
    number: int
    opened_at: np.datetime64
    high: Price
    low: Price
    preceding_close: Price


def timeframe_span(timeframe):
    return np.timedelta64(int(timeframe[1:]), "m")


def bar_times(bars, field):
    return bars[field].to_numpy(dtype="datetime64[ns]")


def mid_prices(bars, bid_field, ask_field):
    # [D2] 中間價在 NumPy 數組上計算，保留原值供下單公式使用。
    return (bars[bid_field].to_numpy() + bars[ask_field].to_numpy()) * 0.5


def quoted(ctx, value):
    # [D2] 用平台取整後的價格判定訊號。
    raw = float(value)
    return Price(raw, ctx.round_price(raw))


def record_prices(snapshot, **prices):
    for name, value in prices.items():
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def gap_snapshot(gap):
    snapshot = {
        "fvg_first_open_time": str(gap.first_open),
        "fvg_second_open_time": str(gap.second_open),
        "fvg_third_close_time": str(gap.confirmed_at),
    }
    record_prices(snapshot, fvg_lower=gap.lower, fvg_upper=gap.upper,
                  range_boundary=gap.boundary)
    return snapshot


def insertion_index(items, key):
    """回傳第一個不小於 key 的索引。"""
    first, last = 0, len(items)
    while first < last:
        middle = (first + last) // 2
        if items[middle] < key:
            first = middle + 1
        else:
            last = middle
    return first


class Retests:
    """按邊界索引等待中及進行中的回踩，只更新開始或結束的段。"""

    def __init__(self, direction):
        self.direction = direction
        self.waiting = []
        self.by_lower = []
        self.by_upper = []
        self.segments = {}
        self.active = 0

    def register(self, gap):
        edge = gap.upper if self.direction == "long" else gap.lower
        entry = (edge.rounded, gap.number)
        self.waiting.insert(insertion_index(self.waiting, entry), entry)

    def remove_segment(self, gap):
        lower = (gap.lower.rounded, gap.number)
        upper = (gap.upper.rounded, gap.number)
        self.by_lower.pop(insertion_index(self.by_lower, lower))
        self.by_upper.pop(insertion_index(self.by_upper, upper))
        self.active &= ~(1 << gap.number)
        return self.segments.pop(gap.number)

    def end_segments(self, gaps, high_r, low_r, adjacent):
        # [E5] 吞沒檢查後，結束失去相交或時間連續性的回踩段。
        if adjacent:
            lower_cut = insertion_index(self.by_lower, (high_r, 0))
            upper_cut = insertion_index(self.by_upper, (low_r, len(gaps)))
            ended = [number for _, number in self.by_lower[lower_cut:]]
            ended.extend(number for _, number in self.by_upper[:upper_cut])
        else:
            ended = tuple(self.segments)
        for number in ended:
            gap = gaps[number]
            self.remove_segment(gap)
            self.register(gap)

    def start_segments(self, gaps, start):
        # [E4] 從突破的一側回到已確認的缺口內部。
        # [E5] 先用前收和本根影線限定起始邊緣，只查這段價格區間。
        if self.direction == "long":
            first_key = (start.low.rounded, len(gaps))
            last_key = (start.preceding_close.rounded, len(gaps))
        else:
            first_key = (start.preceding_close.rounded, 0)
            last_key = (start.high.rounded, 0)
        first = insertion_index(self.waiting, first_key)
        last = insertion_index(self.waiting, last_key)
        for index in range(last - 1, first - 1, -1):
            gap = gaps[self.waiting[index][1]]
            if gap.lower.rounded < start.high.rounded and start.low.rounded < gap.upper.rounded:
                self.waiting.pop(index)
                lower = (gap.lower.rounded, gap.number)
                upper = (gap.upper.rounded, gap.number)
                self.by_lower.insert(insertion_index(self.by_lower, lower), lower)
                self.by_upper.insert(insertion_index(self.by_upper, upper), upper)
                self.segments[gap.number] = start
                self.active |= 1 << gap.number


def extend_extrema(extrema, low, high):
    # [S2] 增量合併倍增窗口的原始極值，供任意段首的止損公式查詢。
    trailing = [(low, high)]
    span = 1
    while span * 2 <= len(extrema) + 1:
        earlier_low, earlier_high = extrema[-span][len(trailing) - 1]
        later_low, later_high = trailing[-1]
        trailing.append((min(earlier_low, later_low), max(earlier_high, later_high)))
        span *= 2
    extrema.append(trailing)


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        if type(values["scalping"]) is not bool:
            raise ValueError("scalping 必須是布林值")
        for name, default in DEFAULTS.items():
            if name != "scalping":
                value = values[name]
                if type(value) not in (int, float) or value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                values[name] = default

        # [D1] 僅在 M1 做判定，每次只使用其中一種模式。
        self.params = values
        self.range_tf = "M5" if values["scalping"] else "M15"
        self.range_span = timeframe_span(self.range_tf)
        self.signal_span = timeframe_span("M1" if values["scalping"] else "M5")
        self.window_span = np.timedelta64(values["window_minutes"], "m")
        self.session_date = None
        self.session_open = None
        self.range_close = None
        self.session_end = None
        self.range_high = None
        self.range_low = None
        self.gaps = []
        self.retests = {direction: Retests(direction) for direction in ("long", "short")}
        self.last_m1_close = None
        self.extrema = []

    def begin_session(self, local):
        # [F1] 先在紐約當地日曆上組合開盤鐘點，再按當地時區定位。
        self.session_date = local.date()
        self.session_open = local.tz_localize(None).replace(
            hour=self.params["open_hour"], minute=self.params["open_minute"],
            second=0, microsecond=0, nanosecond=0,
        ).tz_localize(NEW_YORK)
        self.range_close = self.session_open + self.range_span
        self.session_end = self.session_open + self.window_span
        self.range_high = None
        self.range_low = None
        self.gaps.clear()
        self.retests = {direction: Retests(direction) for direction in ("long", "short")}
        self.last_m1_close = None
        self.extrema.clear()

    def capture_range(self, ctx):
        # [E1] 模式 A 只取錨點起算的首根 M5。
        # [E2] 模式 B 只取錨點起算的首根 M15。
        # [F1] 只在該根預定收盤時刻讀取並核對兩個時間端點。
        bars = ctx.bars(self.range_tf, 1)
        if (len(bars) == 1
                and bar_times(bars, "open_time")[-1] == self.session_open.to_datetime64()
                and bar_times(bars, "close_time")[-1] == self.range_close.to_datetime64()):
            self.range_high = quoted(ctx, mid_prices(bars, "bid_high", "ask_high")[-1])
            self.range_low = quoted(ctx, mid_prices(bars, "bid_low", "ask_low")[-1])

    def detect_gap(self, ctx, opens, closes, highs, lows, high, low):
        # [D3] 三根相鄰，第二根須在開盤區間成立後才開盤。
        if (len(opens) != FVG_BARS or opens[1] < self.range_close.to_datetime64()
                or not np.array_equal(opens[1:], closes[:-1])):
            return None
        first_high = quoted(ctx, highs[0])
        first_low = quoted(ctx, lows[0])
        # [E3] 開盤區間對應邊界必須嚴格位於缺口內部。
        if first_high.rounded < self.range_high.rounded < low.rounded:
            return Gap(len(self.gaps), "long", first_high, low, self.range_high,
                       first_low.raw, opens[0], opens[1], closes[-1])
        if high.rounded < self.range_low.rounded < first_low.rounded:
            return Gap(len(self.gaps), "short", high, first_low, self.range_low,
                       first_high.raw, opens[0], opens[1], closes[-1])
        return None

    def scalp_order(self, gap, start, bid_close, ask_close, snapshot):
        # [S1] 止損置於該段回踩波段的極值外。
        # [S2] 用兩個可重疊的窗口覆蓋段首至當前根，取未取整的極值。
        count = len(self.extrema) - start.number
        level = count.bit_length() - 1
        span = 1 << level
        first_low, first_high = self.extrema[start.number + span - 1][level]
        last_low, last_high = self.extrema[-1][level]
        buffer = self.params["stop_buffer"] * EURUSD_POINT
        # [X2] 以訊號根入場側收盤計算固定止盈。
        if gap.direction == "long":
            extreme = min(first_low, last_low)
            stop = extreme - buffer
            reference = float(ask_close)
            risk = reference - stop
            target = reference + self.params["scalp_rr"] * risk
        else:
            extreme = max(first_high, last_high)
            stop = extreme + buffer
            reference = float(bid_close)
            risk = stop - reference
            target = reference - self.params["scalp_rr"] * risk
        snapshot.update(retest_extreme=extreme, reference_entry=reference,
                        initial_risk=risk, stop=stop, target=target)
        # [E6] 吞沒確認根收盤發市價指令。
        # [P1] 倉位採基礎倉位乘規則指定比例。
        return Open(gap.direction, stop=stop, target=target, indicators=snapshot,
                    size_factor=self.params["size_factor"])

    def scalping_signal(self, ctx, clock, can_enter):
        bars = ctx.bars("M1", FVG_BARS)
        if len(bars) < 2:
            return None
        closes = bar_times(bars, "close_time")
        if closes[-1] != clock or closes[-1] == self.last_m1_close:
            return None
        opens = bar_times(bars, "open_time")
        adjacent_segment = self.last_m1_close == opens[-1]
        adjacent_bar = closes[-2] == opens[-1]
        self.last_m1_close = closes[-1]

        highs = mid_prices(bars, "bid_high", "ask_high")
        lows = mid_prices(bars, "bid_low", "ask_low")
        mid_opens = mid_prices(bars, "bid_open", "ask_open")
        bid_close = bars["bid_close"].to_numpy()
        ask_close = bars["ask_close"].to_numpy()
        mid_closes = (bid_close + ask_close) * 0.5
        high, low = quoted(ctx, highs[-1]), quoted(ctx, lows[-1])
        body_open, body_close = quoted(ctx, mid_opens[-1]), quoted(ctx, mid_closes[-1])
        preceding_open, preceding_close = quoted(ctx, mid_opens[-2]), quoted(ctx, mid_closes[-2])
        bar_number = len(self.extrema)
        extend_extrema(self.extrema, low.raw, high.raw)

        order = None
        # [E5] 檢查上一根所屬的回踩段，確認根本身可在缺口外。
        if can_enter and adjacent_segment and adjacent_bar:
            book = None
            if (preceding_close.rounded < preceding_open.rounded
                    and body_open.rounded < body_close.rounded
                    and body_open.rounded <= preceding_close.rounded
                    and body_close.rounded >= preceding_open.rounded
                    and (body_open.rounded < preceding_close.rounded
                         or body_close.rounded > preceding_open.rounded)):
                book = self.retests["long"]
            elif (preceding_open.rounded < preceding_close.rounded
                    and body_close.rounded < body_open.rounded
                    and body_close.rounded <= preceding_open.rounded
                    and body_open.rounded >= preceding_close.rounded
                    and (body_close.rounded < preceding_open.rounded
                         or body_open.rounded > preceding_close.rounded)):
                book = self.retests["short"]
            if book is not None and book.active:
                # [E5] 最高活躍位元對應最新確認的同向 FVG，該缺口只送一次。
                nearest = book.active.bit_length() - 1
                gap = self.gaps[nearest]
                start = book.remove_segment(gap)
                snapshot = gap_snapshot(gap)
                snapshot.update(retest_start_time=str(start.opened_at), signal_open_time=str(opens[-1]),
                                previous_open_time=str(opens[-2]))
                record_prices(snapshot, mid_open=body_open, mid_close=body_close,
                              mid_open_prev=preceding_open, mid_close_prev=preceding_close,
                              high=high, low=low, high_prev=quoted(ctx, highs[-2]),
                              low_prev=quoted(ctx, lows[-2]), retest_start_high=start.high,
                              retest_start_low=start.low, retest_start_close_prev=start.preceding_close)
                order = self.scalp_order(gap, start, bid_close[-1], ask_close[-1], snapshot)

        for book in self.retests.values():
            book.end_segments(self.gaps, high.rounded, low.rounded, adjacent_segment)
            if adjacent_bar and book.waiting:
                start = RetestStart(bar_number, opens[-1], high, low, preceding_close)
                book.start_segments(self.gaps, start)

        # [E5] 從下一根 M1 才開始檢查新確認的缺口是否回踩。
        gap = self.detect_gap(ctx, opens, closes, highs, lows, high, low)
        if gap is not None:
            self.gaps.append(gap)
            self.retests[gap.direction].register(gap)
        return order

    def day_signal(self, ctx, clock):
        # [D1] 只在 M1 判定時鐘與 M5 收盤重合時使用 M5 訊號。
        elapsed = clock - self.range_close.to_datetime64()
        if elapsed % self.signal_span != np.timedelta64(0, "m"):
            return None
        bars = ctx.bars("M5", FVG_BARS)
        if len(bars) != FVG_BARS:
            return None
        closes = bar_times(bars, "close_time")
        if closes[-1] != clock:
            return None
        opens = bar_times(bars, "open_time")
        highs = mid_prices(bars, "bid_high", "ask_high")
        lows = mid_prices(bars, "bid_low", "ask_low")
        high, low = quoted(ctx, highs[-1]), quoted(ctx, lows[-1])
        gap = self.detect_gap(ctx, opens, closes, highs, lows, high, low)
        if gap is None:
            return None
        # [E7] 缺口確認時在起始邊緣放回撤限價單。
        # [E8] 多單取上沿，空單取下沿，期限為當日視窗終點。
        # [S3] 止損使用缺口第一根的極值。
        # [S4] 多單用中間價最低，空單用中間價最高。
        stop = gap.first_stop
        # [X2] 限價單以未取整的掛單價格為固定止盈的參考價。
        if gap.direction == "long":
            reference = gap.upper.raw
            risk = reference - stop
            target = reference + self.params["day_rr"] * risk
        else:
            reference = gap.lower.raw
            risk = stop - reference
            target = reference - self.params["day_rr"] * risk
        snapshot = gap_snapshot(gap)
        snapshot.update(reference_entry=reference, initial_risk=risk, stop=stop, target=target,
                        expire_at=self.session_end.isoformat())
        record_prices(snapshot, high=high, low=low, high_prev=quoted(ctx, highs[-2]),
                      low_prev=quoted(ctx, lows[-2]))
        # [F1] expire_at 讓引擎只檢查收盤不晚於視窗終點的 M1。
        # [P1] 掛單沿用相同的基礎倉位比例。
        return PlaceOrder("limit", gap.direction, price=reference, stop=stop, target=target,
                          expire_at=self.session_end, size_factor=self.params["size_factor"],
                          indicators=snapshot)

    def on_bar(self, ctx):
        # [D1] 判定週期固定為 M1。
        if ctx.timeframe != "M1":
            return None
        now = ctx.now
        local = now.tz_convert(NEW_YORK)
        if local.date() != self.session_date:
            self.begin_session(local)

        # [X1] 持倉由引擎按固定止損、止盈出場。
        # [F1] 視窗起點含、終點不含，開盤區間缺失則跳過當日。
        if now < self.range_close or now >= self.session_end:
            return None
        if now == self.range_close:
            self.capture_range(ctx)
            return None
        if self.range_high is None:
            return None

        # [F2] 有持倉或掛單時跳過當次訊號，模式 A 的回踩段仍依 K 線推進。
        can_enter = ctx.position is None and ctx.order is None
        if self.params["scalping"]:
            return self.scalping_signal(ctx, now.to_datetime64(), can_enter)
        if can_enter:
            return self.day_signal(ctx, now.to_datetime64())
        return None
