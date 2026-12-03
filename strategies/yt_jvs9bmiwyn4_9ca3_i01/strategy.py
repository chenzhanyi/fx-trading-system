"""M15／M1 紐約開盤 CHoCH 與 FVG 回撤。"""

from math import isfinite
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "swing_side_bars": 2,
    "ny_open_hour": 8,
    "ny_end_hour": 9,
    "sl_buffer": 0.1,
    "target_r": 3,
    "size_fraction": 1,
}
RANGES = {"target_r": (DEFAULTS["target_r"], float("4"))}
EURUSD_POINT = float("0.0001")
NY_ZONE = "America/New_York"
UTC_TIME_DTYPE = "datetime64[ns]"


class Price(NamedTuple):
    raw: float
    rounded: float


class Candle(NamedTuple):
    number: int
    close_time: np.datetime64
    high: Price
    low: Price
    close_px: Price
    bid_low: float
    ask_high: float


class Swing(NamedTuple):
    candle: Candle
    price: Price


class Crossing(NamedTuple):
    direction: str
    previous_direction: str | None
    candle: Candle
    previous_candle: Candle
    level: Swing


class Gap(NamedTuple):
    direction: str
    lower: Price
    upper: Price
    middle: Candle
    close_time: np.datetime64


class TrendLine(NamedTuple):
    older: Swing
    newer: Swing
    value: Price


class Candidate(NamedTuple):
    crossing: Crossing
    expiry: object
    background: dict


def price_value(ctx, value):
    raw = float(value)
    # [D1] [D6] 缺價保留為 NaN，使相應的大小比較不成立。
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else float("nan"))


def quote_column(frame, name, start):
    column = frame[name]
    values = column.to_numpy()
    if values.dtype.kind == "O":
        values = column.to_numpy(dtype=float, na_value=np.nan)
    return values[start:]


def utc_text(value):
    return str(np.datetime_as_string(value, timezone="UTC"))


def record_price(snapshot, key, price):
    if price is not None and isfinite(price.raw):
        snapshot[key] = price.raw
        snapshot[f"{key}_r"] = price.rounded


def record_crossing(snapshot, prefix, crossing):
    snapshot[f"{prefix}_direction"] = crossing.direction
    snapshot[f"{prefix}_previous_direction"] = crossing.previous_direction
    snapshot[f"{prefix}_close_time"] = utc_text(crossing.candle.close_time)
    snapshot[f"{prefix}_swing_close_time"] = utc_text(crossing.level.candle.close_time)
    record_price(snapshot, f"{prefix}_close", crossing.candle.close_px)
    record_price(snapshot, f"{prefix}_close_prev", crossing.previous_candle.close_px)
    record_price(snapshot, f"{prefix}_level", crossing.level.price)
    record_price(snapshot, f"{prefix}_level_prev", crossing.level.price)


def record_gap(snapshot, prefix, gap):
    snapshot[f"{prefix}_direction"] = gap.direction
    snapshot[f"{prefix}_close_time"] = utc_text(gap.close_time)
    record_price(snapshot, f"{prefix}_lower", gap.lower)
    record_price(snapshot, f"{prefix}_upper", gap.upper)


def remember_swing(swings, candle, price):
    swings.append(Swing(candle, price))
    if len(swings) > 2:
        swings.pop(0)


def trend_line(ctx, swings, number):
    if len(swings) < 2:
        return None
    # [D4] 擺點之間每根已收盤 K 線占一個序號。
    older, newer = swings
    distance = number - newer.candle.number
    span = newer.candle.number - older.candle.number
    value = newer.price.raw + (newer.price.raw - older.price.raw) * distance / span
    return TrendLine(older, newer, price_value(ctx, value))


class Structure:
    def __init__(self, side_bars, track_lines):
        self.side_bars = side_bars
        self.width = 2 * side_bars + 1
        self.track_lines = track_lines
        # [D6] 每個週期從空結構獨立起算。
        self.candles = []
        self.next_number = 0
        self.last_close_time = None
        self.highs = []
        self.lows = []
        self.high_broken = False
        self.low_broken = False
        self.break_high = None
        self.break_low = None
        self.latest_crossing = None
        self.latest_gap = None
        self.support = None
        self.resistance = None
        self.support_prev = None
        self.resistance_prev = None
        self.bias = None

    def advance(self, ctx, frame):
        if len(frame) == 0:
            return False
        # [D6] 首次只判最新根。可見的較早根先放入鄰根窗口。
        times = frame["close_time"].to_numpy(dtype=UTC_TIME_DTYPE)
        last = self.last_close_time
        if last is not None and times[-1] <= last:
            return False
        if last is None or (len(times) > 1 and times[-2] == last):
            first_new = len(times) - 1
        else:
            first_new = int(times.searchsorted(last, side="right"))
        start = 0 if last is None else first_new
        if last is not None and first_new == 0:
            # [D6] 前一根超出可見窗口時，不能把它接成已知鄰根。
            self.candles.clear()

        # [D1] 結構和缺口需要的中間價只在新增切片計算。
        bid_low = quote_column(frame, "bid_low", start)
        ask_high = quote_column(frame, "ask_high", start)
        highs = (quote_column(frame, "bid_high", start) + ask_high) * 0.5
        lows = (bid_low + quote_column(frame, "ask_low", start)) * 0.5
        closes = (quote_column(frame, "bid_close", start) + quote_column(frame, "ask_close", start)) * 0.5
        for offset, close_time in enumerate(times[start:]):
            candle = Candle(
                self.next_number, close_time,
                price_value(ctx, highs[offset]), price_value(ctx, lows[offset]),
                price_value(ctx, closes[offset]), float(bid_low[offset]), float(ask_high[offset]),
            )
            self.next_number += 1
            evaluate = start + offset >= first_new
            if evaluate:
                self.check_break(candle)  # [D3] [D6] 只用這根收盤前已確認的水平。
            self.candles.append(candle)
            if len(self.candles) > self.width:
                self.candles.pop(0)
            if evaluate:
                self.confirm_swings()  # [D2] [D6]
                self.confirm_gap()  # [D5] [D6]
                if self.track_lines:
                    self.update_lines(ctx, candle)  # [D4] [F3] [F4]
        self.last_close_time = times[-1]
        return True

    def check_break(self, candle):
        # [D3] 兩側各自記錄已被穿越的擺點。
        self.break_high = self.highs[-1] if self.highs and not self.high_broken else None
        self.break_low = self.lows[-1] if self.lows and not self.low_broken else None
        if not self.candles:
            return
        previous = self.candles[-1]
        close_r = candle.close_px.rounded
        close_prev_r = previous.close_px.rounded
        previous_direction = self.latest_crossing.direction if self.latest_crossing else None
        if self.break_high and close_prev_r <= self.break_high.price.rounded < close_r:
            self.high_broken = True
            self.latest_crossing = Crossing("long", previous_direction, candle, previous, self.break_high)
        elif self.break_low and close_prev_r >= self.break_low.price.rounded > close_r:
            self.low_broken = True
            self.latest_crossing = Crossing("short", previous_direction, candle, previous, self.break_low)

    def confirm_swings(self):
        if len(self.candles) < self.width:
            return
        # [D2] 中心根須嚴格高於或低於同側所有鄰根。
        center = self.candles[self.side_bars]
        high, low = center.high.rounded, center.low.rounded
        swing_high, swing_low = True, True
        for neighbor in self.candles:
            if neighbor is center:
                continue
            swing_high = swing_high and high > neighbor.high.rounded
            swing_low = swing_low and low < neighbor.low.rounded
        if swing_high:
            remember_swing(self.highs, center, center.high)
            self.high_broken = False
        if swing_low:
            remember_swing(self.lows, center, center.low)
            self.low_broken = False

    def confirm_gap(self):
        if len(self.candles) < 2 + 1:
            return
        # [D5] 三根連續已收盤 K 線，以首尾影線定界。
        first, middle, last = self.candles[-(2 + 1):]
        if first.high.rounded < last.low.rounded:
            self.latest_gap = Gap("long", first.high, last.low, middle, last.close_time)
        elif first.low.rounded > last.high.rounded:
            self.latest_gap = Gap("short", last.high, first.low, middle, last.close_time)

    def update_lines(self, ctx, candle):
        # [D4] 當根確認的 M15 擺點可用來更新趨勢線。
        self.support_prev = self.support.value if self.support else None
        self.resistance_prev = self.resistance.value if self.resistance else None
        self.support = trend_line(ctx, self.lows, candle.number)
        self.resistance = trend_line(ctx, self.highs, candle.number)

        # [F3] [F4] 最近一次 BOS、同向斜率和收盤位置共同決定方向。
        self.bias = None
        if self.latest_crossing is None:
            return
        direction = self.latest_crossing.direction
        line = self.support if direction == "long" else self.resistance
        if line is None:
            return
        older, newer = line.older.price.rounded, line.newer.price.rounded
        close_r, line_r = candle.close_px.rounded, line.value.rounded
        if direction == "long" and newer > older and close_r > line_r:
            self.bias = "long"
        elif direction == "short" and newer < older and close_r < line_r:
            self.bias = "short"

    def background_snapshot(self, prefix):
        snapshot = {f"{prefix}_direction": self.bias, f"{prefix}_close_time": utc_text(self.last_close_time)}
        line = self.support if self.bias == "long" else self.resistance
        line_prev = self.support_prev if self.bias == "long" else self.resistance_prev
        record_price(snapshot, f"{prefix}_close", self.candles[-1].close_px)
        if len(self.candles) > 1:
            record_price(snapshot, f"{prefix}_close_prev", self.candles[-2].close_px)
        record_price(snapshot, f"{prefix}_line", line.value)
        record_price(snapshot, f"{prefix}_line_prev", line_prev)
        record_price(snapshot, f"{prefix}_swing", line.newer.price)
        record_price(snapshot, f"{prefix}_swing_prev", line.older.price)
        snapshot[f"{prefix}_swing_bar"] = line.newer.candle.number
        snapshot[f"{prefix}_swing_bar_prev"] = line.older.candle.number
        snapshot[f"{prefix}_bar"] = self.candles[-1].number
        record_crossing(snapshot, f"{prefix}_bos", self.latest_crossing)
        # [F3] [F4] 只記錄 M15 缺口作背景。
        if self.latest_gap:
            record_gap(snapshot, f"{prefix}_fvg", self.latest_gap)
        return snapshot

    def signal_snapshot(self, snapshot):
        for offset, candle in enumerate(reversed(self.candles)):
            suffix = "" if offset == 0 else "_prev" if offset == 1 else f"_prev_{offset}"
            record_price(snapshot, f"m1_high{suffix}", candle.high)
            record_price(snapshot, f"m1_low{suffix}", candle.low)
            if offset < 2:
                record_price(snapshot, f"m1_close{suffix}", candle.close_px)
        if self.break_high:
            record_price(snapshot, "m1_break_high", self.break_high.price)
            record_price(snapshot, "m1_break_high_prev", self.break_high.price)
        if self.break_low:
            record_price(snapshot, "m1_break_low", self.break_low.price)
            record_price(snapshot, "m1_break_low_prev", self.break_low.price)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
                raise ValueError(f"{name} 必須是數值")
            if name in RANGES:
                lower, upper = RANGES[name]
                if not lower <= value <= upper:  # [X1]
                    raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間（含兩端）")
            elif value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        sides = DEFAULTS["swing_side_bars"]
        self.ny_open_hour = DEFAULTS["ny_open_hour"]
        self.ny_end_hour = DEFAULTS["ny_end_hour"]
        self.stop_buffer = DEFAULTS["sl_buffer"] * EURUSD_POINT
        self.target_multiple = float(values["target_r"])
        self.size_fraction = DEFAULTS["size_fraction"]
        self.m1_count = 2 * sides + 1
        self.m15_count = 2 * sides + 2
        self.m1 = Structure(sides, track_lines=False)
        self.m15 = Structure(sides, track_lines=True)
        self.candidate = None  # [D6]

    def window_expiry(self, now, frame):
        # [F1] [F2] 以紐約當地日曆建立兩個整點，再分別轉回 UTC。
        local_date = now.tz_convert(NY_ZONE).tz_localize(None).normalize()
        start = local_date.replace(hour=self.ny_open_hour).tz_localize(NY_ZONE).tz_convert("UTC")
        end = local_date.replace(hour=self.ny_end_hour).tz_localize(NY_ZONE).tz_convert("UTC")
        open_time = frame["open_time"].to_numpy(dtype=UTC_TIME_DTYPE)[-1]
        if start.to_datetime64() <= open_time and now < end:
            return end
        return None

    def on_bar(self, ctx):
        # [D1] [D6] 先處理這次可見的 M15，再判定剛收盤的 M1。
        self.m15.advance(ctx, ctx.bars("M15", self.m15_count))
        frame = ctx.bars("M1", self.m1_count)
        if not self.m1.advance(ctx, frame):
            return None

        now = ctx.now
        current = self.m1.last_close_time
        bias = self.m15.bias
        crossing = self.m1.latest_crossing
        choch = None
        # [D3] [E1] 首次破位只建立方向，後續反向破位才是 CHoCH。
        if (crossing and crossing.candle.close_time == current
                and crossing.previous_direction is not None
                and crossing.previous_direction != crossing.direction):
            choch = crossing

        candidate = self.candidate
        if candidate is not None:
            direction = candidate.crossing.direction
            if now >= candidate.expiry:  # [F2]
                self.candidate = None
            elif direction != bias or (choch and choch.direction != direction):  # [E6] [F4]
                self.candidate = None

        order = ctx.order
        if order is not None:
            # [E6] [F2] 截止交由掛單有效期處理，保留收盤等於截止的 K 線。
            if now < order.expire_at and (order.direction != bias or (choch and choch.direction != order.direction)):
                return CancelOrder(reason="入場方向失效")
            return None

        # [X3] 成交後沿用引擎的全倉止損及止盈。
        if ctx.position is not None:
            return None

        # [E5] 窗口內的合格 CHoCH 登記或更新候選。
        if choch is not None and choch.direction == bias:
            expiry = self.window_expiry(now, frame)
            if expiry is not None:
                self.candidate = Candidate(choch, expiry, self.m15.background_snapshot("choch_m15"))

        candidate = self.candidate
        gap = self.m1.latest_gap
        if candidate is None or gap is None or gap.close_time != current:
            return None
        trigger = candidate.crossing
        # [E2] [E5] 只評估同方向且時間順序合格的第一個 FVG。
        if (gap.direction != trigger.direction or gap.close_time <= trigger.candle.close_time
                or gap.middle.close_time < trigger.candle.close_time):
            return None
        self.candidate = None  # [E5] 評估一次即消耗候選。

        expiry = self.window_expiry(now, frame)
        if expiry is None or expiry != candidate.expiry or gap.direction != bias:  # [F2] [F4]
            return None
        return self.place_limit(ctx, candidate, gap, expiry)

    def place_limit(self, ctx, candidate, gap, expiry):
        long_side = gap.direction == "long"
        # [D5] [E3] 缺口中位與指令價格保留原值。
        entry = price_value(ctx, (gap.lower.raw + gap.upper.raw) * 0.5)
        # [S1] [S2] 多單取 B 的買價低點，空單取 B 的賣價高點。
        extreme = gap.middle.bid_low if long_side else gap.middle.ask_high
        stop = price_value(ctx, extreme - self.stop_buffer if long_side else extreme + self.stop_buffer)
        if long_side:
            if not stop.rounded < entry.rounded:
                return None
        elif not stop.rounded > entry.rounded:
            return None

        # [X1] [X2] 以計劃入場價和原始止損價算固定倍數目標。
        risk = abs(entry.raw - stop.raw)
        reward = self.target_multiple * risk
        target = entry.raw + reward if long_side else entry.raw - reward

        snapshot = {**candidate.background, **self.m15.background_snapshot("m15")}
        self.m1.signal_snapshot(snapshot)
        record_crossing(snapshot, "choch", candidate.crossing)
        record_gap(snapshot, "m1_fvg", gap)
        snapshot["m1_fvg_middle_close_time"] = utc_text(gap.middle.close_time)
        snapshot["stop_reference"] = extreme
        snapshot["target"] = target
        record_price(snapshot, "entry", entry)
        record_price(snapshot, "stop", stop)

        # [E4] [E5] [F2] [P1] 回撤檢查、到期及基礎倉位交由引擎。
        return PlaceOrder(
            kind="limit", direction=gap.direction, price=entry.raw, stop=stop.raw,
            target=target, size_factor=self.size_fraction, expire_at=expiry, indicators=snapshot,
        )
