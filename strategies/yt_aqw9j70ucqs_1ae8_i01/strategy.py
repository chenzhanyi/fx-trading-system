"""紐約開盤流動性清掃與結構突破回踩。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {
    "ny_start_hour": 8,
    "ny_end_hour": 11,
    "asia_start_hour": 20,
    "asia_end_hour": 0,
    "london_start_hour": 2,
    "london_end_hour": 5,
    "swing_side_bars": 2,
    "h4_window": 60,
    "m5_structure_window": 24,
    "stop_buffer": 0.1,
    "size_factor": 1.0,
}
RANGES = {'asia_start_hour': (19, 21), 'asia_end_hour': (0, 2), 'london_start_hour': (2, 4), 'london_end_hour': (5, 7), 'swing_side_bars': (1, 3), 'h4_window': (42, 84), 'm5_structure_window': (12, 36), 'stop_buffer': (0.1, 0.5), 'size_factor': (0.5, 1.0)}

HOUR = np.timedelta64(1, "h")
DAY = np.timedelta64(1, "D")
M5 = "M5"
M15 = "M15"
H4 = "H4"
M5_STEP = np.timedelta64(int(M5[1:]), "m")
M15_STEP = np.timedelta64(int(M15[1:]), "m")
H4_STEP = int(H4[1:]) * HOUR
POINT_SIZE = float("0.0001")  # 基本信息的 EURUSD 點值。
EST = "Etc/GMT+5"  # Etc/GMT 採反向符號，這是固定 UTC−05:00。


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Candle:
    opened_at: np.datetime64
    closed_at: np.datetime64
    high: Price
    low: Price
    opening: Price | None = None
    closing: Price | None = None
    ask_close: float | None = None
    bid_close: float | None = None


@dataclass
class Swing:
    candle: Candle
    earliest: np.datetime64
    confirmed_at: np.datetime64
    value: Price
    flank: Price
    checked_close: Price | None = None


@dataclass(frozen=True)
class Zone:
    kind: str
    earliest: np.datetime64
    lower: Price
    upper: Price
    direction: int


@dataclass
class Sequence:
    direction: int
    sweep: Candle
    structure: Swing
    breaker: Candle | None
    opposing: Candle | None
    snapshot: dict


def price_pair(ctx, value):
    raw = float(value)
    return Price(raw, ctx.round_price(raw))  # [D1]


def mid_values(frame, field, rows):
    bid = frame[f"bid_{field}"].to_numpy()[rows]
    ask = frame[f"ask_{field}"].to_numpy()[rows]
    return (bid + ask) / 2  # [D1]


def bar_times(frame):
    return (
        frame["open_time"].to_numpy(dtype="datetime64[ns]"),
        frame["close_time"].to_numpy(dtype="datetime64[ns]"),
    )


def candle_batch(ctx, frame, opens, closes, rows, with_body):
    highs = mid_values(frame, "high", rows)
    lows = mid_values(frame, "low", rows)
    if with_body:
        opening = mid_values(frame, "open", rows)
        ask = frame["ask_close"].to_numpy()[rows]
        bid = frame["bid_close"].to_numpy()[rows]
        closing = (ask + bid) / 2  # [D1]
    for i, (opened_at, closed_at) in enumerate(zip(opens[rows], closes[rows])):
        high = price_pair(ctx, highs[i])
        low = price_pair(ctx, lows[i])
        if with_body:
            yield Candle(opened_at, closed_at, high, low, price_pair(ctx, opening[i]),
                         price_pair(ctx, closing[i]), float(ask[i]), float(bid[i]))
        else:
            yield Candle(opened_at, closed_at, high, low)


def record_prices(snapshot, **prices):
    for name, pair in prices.items():
        snapshot[name] = pair.raw
        snapshot[f"{name}_r"] = pair.rounded


def record_candle(snapshot, name, candle):
    record_prices(snapshot, **{
        f"{name}_open": candle.opening, f"{name}_high": candle.high,
        f"{name}_low": candle.low, f"{name}_close": candle.closing,
    })


def record_swing(snapshot, name, swing):
    snapshot[f"{name}_center_utc"] = str(swing.candle.opened_at)
    snapshot[f"{name}_confirmation_utc"] = str(swing.confirmed_at)
    record_prices(snapshot, **{name: swing.value, f"{name}_flank": swing.flank})


def swings_at_end(candles, side_bars):
    # [D2] 確認新擺點時，兩側都必須在視窗內。
    span = 2 * side_bars + 1
    if len(candles) < span:
        return None, None
    center = candles[-side_bars - 1]
    flanks = candles[-span:-side_bars - 1] + candles[-side_bars:]
    high_flank = max((bar.high for bar in flanks), key=lambda price: price.rounded)
    low_flank = min((bar.low for bar in flanks), key=lambda price: price.rounded)
    earliest = candles[-span].opened_at
    confirmed_at = candles[-1].closed_at
    high = (Swing(center, earliest, confirmed_at, center.high, high_flank)
            if center.high.rounded > high_flank.rounded else None)
    low = (Swing(center, earliest, confirmed_at, center.low, low_flank)
           if center.low.rounded < low_flank.rounded else None)
    return high, low


def fvg(first, last, direction):
    # [D3] first 和 last 是三根相鄰 K 線的首尾。
    if direction == 1 and last.low.rounded > first.high.rounded:
        return Zone("fvg", first.opened_at, first.high, last.low, direction)
    if direction == -1 and last.high.rounded < first.low.rounded:
        return Zone("fvg", first.opened_at, last.high, first.low, direction)
    return None


def intersects(candle, zone):
    # [D1] [D5] 邊界相等也算相交。
    return candle.low.rounded <= zone.upper.rounded and zone.lower.rounded <= candle.high.rounded


def session_levels(ctx, timeframe, need, starts_at, ends_at, step):
    frame = ctx.bars(timeframe, need)
    if len(frame) == 0:
        return None
    opens, closes = bar_times(frame)
    first, last = opens.searchsorted([starts_at, ends_at])
    rows = slice(first, last)
    # [D4] 階段起點包含、終點排除，每個預期開盤都要有已收盤資料。
    expected = np.arange(starts_at, ends_at, step)
    if not np.array_equal(opens[rows], expected) or not np.all(closes[rows] <= ends_at):
        return None
    highs = [price_pair(ctx, value) for value in mid_values(frame, "high", rows)]
    lows = [price_pair(ctx, value) for value in mid_values(frame, "low", rows)]
    return (max(highs, key=lambda price: price.rounded),
            min(lows, key=lambda price: price.rounded))  # [D4] 同值取最早。


def new_bar_index(closes, candles):
    if not candles:
        return 0
    last_seen = candles[-1].closed_at
    first = int(closes.searchsorted(last_seen, side="right"))
    if first and closes[first - 1] == last_seen:
        return first
    return 0


def keep_structure(swings, candle, earliest, direction):
    # [D6] 從確認根本身開始，以收盤價逐根淘汰被穿越的擺點。
    kept = []
    close = candle.closing
    for swing in swings:
        if swing.earliest < earliest or direction * close.rounded > direction * swing.value.rounded:
            continue
        checked = swing.checked_close
        if checked is None or direction * close.rounded > direction * checked.rounded:
            swing.checked_close = close
        kept.append(swing)
    return kept


def body_direction(candle):
    # [D7] 取整後開收相等時為中性。
    return int(candle.closing.rounded > candle.opening.rounded) - int(
        candle.closing.rounded < candle.opening.rounded)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in RANGES:
                default = DEFAULTS[name]
                allowed_types = (bool,) if type(default) is bool else (int, float)
                if type(value) not in allowed_types or value != default:
                    raise ValueError(f"{name} 的固定值為 {default!r}")
                continue

            lower, upper = RANGES[name]
            allowed_types = (int, float)
            if type(lower) is int and type(upper) is int:
                allowed_types = (int,)
            if type(value) not in allowed_types or not lower <= value <= upper:
                raise ValueError(f"{name} 的值 {value!r} 不符合 {lower}–{upper} 的型別或範圍")
            self.params[name] = value
        self.m5_need = max(self.params["m5_structure_window"], int(H4_STEP // M5_STEP)) + 1
        self.h1_need = int(DAY // HOUR) - self.params["asia_start_hour"] + self.params["ny_end_hour"]
        self.m15_need = (self.params["ny_end_hour"] - self.params["london_start_hour"]) * int(HOUR // M15_STEP)
        self.session_date = None
        self.window_start = None
        self.window_end = None
        self.liquidity = []
        self.sequence = None
        self.m5_candles = []
        self.m5_highs = []
        self.m5_lows = []
        self.h4_candles = []
        self.h4_highs = []
        self.h4_lows = []
        self.h4_zones = []
        self.m5_retest_zones = []
        self.m5_retest_through = None

    def start_session(self, ctx, now_est):
        p = self.params
        self.session_date = now_est.date()
        midnight = now_est.normalize()
        self.window_start = midnight.replace(hour=p["ny_start_hour"]).to_datetime64()
        self.window_end = midnight.replace(hour=p["ny_end_hour"]).tz_convert("UTC")
        self.sequence = None  # [F3]
        day = midnight.to_datetime64()
        asia = session_levels(ctx, "H1", self.h1_need, day - DAY + p["asia_start_hour"] * HOUR,
                              day + p["asia_end_hour"] * HOUR, HOUR)
        london = session_levels(ctx, M15, self.m15_need, day + p["london_start_hour"] * HOUR,
                                day + p["london_end_hour"] * HOUR, M15_STEP)
        # [D4] [X3] 同日固定價位，亞盤排在倫敦盤前。
        self.liquidity = [(name, levels) for name, levels in (("asia", asia), ("london", london))
                          if levels is not None]

    def extend_m5(self, ctx, frame, opens, closes):
        first = new_bar_index(closes, self.m5_candles)
        if first == 0:
            self.m5_candles = []
            self.m5_highs = []
            self.m5_lows = []
        for candle in candle_batch(ctx, frame, opens, closes, slice(first, None), with_body=True):
            self.m5_candles.append(candle)
            if len(self.m5_candles) > self.m5_need:
                del self.m5_candles[0]
            high, low = swings_at_end(self.m5_candles, self.params["swing_side_bars"])
            if high is not None:
                self.m5_highs.append(high)
            if low is not None:
                self.m5_lows.append(low)
            earliest = self.m5_candles[0].opened_at
            self.m5_highs = keep_structure(self.m5_highs, candle, earliest, 1)
            self.m5_lows = keep_structure(self.m5_lows, candle, earliest, -1)

    def extend_h4(self, ctx, as_of):
        window = self.params["h4_window"]
        frame = ctx.bars(H4, window + 1)
        if len(frame) < window:
            return False
        opens, closes = bar_times(frame)
        end = int(closes.searchsorted(as_of, side="right"))
        if end < window:
            return False  # [D5] 只用清掃根開盤時已收盤的 H4。
        start = end - window
        first = start + new_bar_index(closes[start:end], self.h4_candles)
        if first == end:
            return True
        if first == start:
            self.h4_candles = []
            self.h4_highs = []
            self.h4_lows = []
            self.h4_zones = []
        for candle in candle_batch(ctx, frame, opens, closes, slice(first, end), with_body=False):
            self.h4_candles.append(candle)
            if len(self.h4_candles) > window:
                del self.h4_candles[0]
            earliest = self.h4_candles[0].opened_at
            high, low = swings_at_end(self.h4_candles, self.params["swing_side_bars"])
            if high is not None:
                self.h4_highs.append(high)
            if low is not None:
                self.h4_lows.append(low)
            self.h4_highs = [swing for swing in self.h4_highs if swing.earliest >= earliest]
            self.h4_lows = [swing for swing in self.h4_lows if swing.earliest >= earliest]
            # [D5] 新收盤 H4 先檢查既有區域，再登記新形成的區域。
            self.h4_zones = [zone for zone in self.h4_zones
                             if zone.earliest >= earliest and not intersects(candle, zone)]
            if len(self.h4_candles) >= 2 + 1:
                for direction in (1, -1):
                    zone = fvg(self.h4_candles[-(2 + 1)], candle, direction)
                    if zone is not None:
                        self.h4_zones.append(zone)
        self.m5_retest_zones = self.h4_zones.copy()
        self.m5_retest_through = self.h4_candles[-1].closed_at
        return True

    def check_m5_retests(self, sweep):
        # [D5] 只補查最新完整 H4 之後、清掃開盤前已收盤的 M5。
        h4_closed = self.h4_candles[-1].closed_at
        new = []
        for bar in reversed(self.m5_candles):
            if bar.closed_at <= self.m5_retest_through:
                break
            if bar.opened_at >= h4_closed and bar.closed_at <= sweep.opened_at:
                new.append(bar)
        if new and self.m5_retest_zones:
            highs = np.array([bar.high.rounded for bar in new])
            lows = np.array([bar.low.rounded for bar in new])
            lower = np.array([zone.lower.rounded for zone in self.m5_retest_zones])
            upper = np.array([zone.upper.rounded for zone in self.m5_retest_zones])
            tested = ((lows[:, None] <= upper) & (lower <= highs[:, None])).any(axis=0)
            self.m5_retest_zones = [zone for zone, touched in zip(self.m5_retest_zones, tested) if not touched]
        self.m5_retest_through = sweep.opened_at

    def begin_sequence(self, ctx, sweep):
        lookback = self.params["m5_structure_window"]
        if len(self.m5_candles) <= lookback:
            return  # [D6]
        # [E1] [E2] [E4] 高低越過、收盤收回同一流動性價。
        swept = {1: [], -1: []}
        for name, (buy_side, sell_side) in self.liquidity:
            if sweep.low.rounded < sell_side.rounded < sweep.closing.rounded:
                swept[1].append(name)
            if sweep.high.rounded > buy_side.rounded > sweep.closing.rounded:
                swept[-1].append(name)
        if not (swept[1] or swept[-1]) or not self.extend_h4(ctx, sweep.opened_at):
            return
        if len(self.h4_highs) < 2 or len(self.h4_lows) < 2:
            return  # [D5] [F2]
        high_prev, high = self.h4_highs[-2:]
        low_prev, low = self.h4_lows[-2:]
        # [D5] [F2] 高點與低點都須往同一方向推進。
        if high.value.rounded > high_prev.value.rounded and low.value.rounded > low_prev.value.rounded:
            direction = 1
        elif high.value.rounded < high_prev.value.rounded and low.value.rounded < low_prev.value.rounded:
            direction = -1
        else:
            return
        if not swept[direction]:
            return
        self.check_m5_retests(sweep)
        # [D5] [F2] 清掃根須接觸尚未測試的同向 H4 區域。
        touched = next((zone for zone in self.m5_retest_zones
                        if zone.direction == direction and intersects(sweep, zone)), None)
        if touched is None:
            return
        earliest = self.m5_candles[-lookback - 1].opened_at
        swings = self.m5_highs if direction == 1 else self.m5_lows
        # [D6] 兩側都在清掃前視窗內，且擺點處理到清掃收盤仍可用。
        structure = next((swing for swing in reversed(swings)
                          if swing.earliest >= earliest and swing.confirmed_at <= sweep.opened_at), None)
        if structure is None:
            return
        breaker = None
        for bar in reversed(self.m5_candles[:-1]):
            if bar.opened_at < structure.candle.opened_at:
                break
            if body_direction(bar) == direction:
                breaker = bar  # [D7] 保存擺點中心根起至清掃前的前身。
                break
        snap = {"sweep_close_utc": str(sweep.closed_at), "swept_sessions": ",".join(swept[direction]),
                "h4_zone_first_open_utc": str(touched.earliest)}
        record_candle(snap, "sweep", sweep)
        record_candle(snap, "sweep_prev", self.m5_candles[-2])
        for name, (buy_side, sell_side) in self.liquidity:
            record_prices(snap, **{f"{name}_buy_side": buy_side, f"{name}_sell_side": sell_side})
        for name, swing in (("h4_high", high), ("h4_high_prev", high_prev),
                            ("h4_low", low), ("h4_low_prev", low_prev), ("structure", structure)):
            record_swing(snap, name, swing)
        record_prices(snap, h4_zone_lower=touched.lower, h4_zone_upper=touched.upper,
                      structure_checked_close=structure.checked_close, structure_prev=structure.value)
        opposing = sweep if body_direction(sweep) == -direction else None
        self.sequence = Sequence(direction, sweep, structure, breaker, opposing, snap)  # [E4] [D7]

    def breakout_zones(self, sequence, candle, snap):
        # [D7] [E3] [E6] 三類候選依 FVG、Breaker、OB 出現。
        direction = sequence.direction
        first = self.m5_candles[-(2 + 1)]
        record_prices(snap, fvg_first_high=first.high, fvg_first_low=first.low)
        gap = fvg(first, candle, direction)
        if gap is not None:
            yield gap

        breaker = sequence.breaker
        if breaker is not None:
            record_candle(snap, "breaker_candle", breaker)
            sweep_edge = sequence.sweep.low if direction == 1 else sequence.sweep.high
            outer_edge = breaker.low if direction == 1 else breaker.high
            inner_edge = breaker.high if direction == 1 else breaker.low
            if (direction * sweep_edge.rounded < direction * outer_edge.rounded
                    and direction * candle.closing.rounded > direction * inner_edge.rounded):
                yield Zone("breaker", breaker.opened_at, breaker.low, breaker.high, direction)

        opposing = sequence.opposing
        if opposing is not None:
            record_candle(snap, "ob_candle", opposing)
            inner_edge = opposing.high if direction == 1 else opposing.low
            if direction * candle.closing.rounded > direction * inner_edge.rounded:
                yield Zone("ob", opposing.opened_at, opposing.low, opposing.high, direction)

    def target_for(self, direction, candle, entry):
        # [X1] [X2] [X3] 留下獲利一側且在突破根範圍外最近的目標。
        breakout_edge = candle.high if direction == 1 else candle.low
        threshold = max(direction * breakout_edge.rounded, direction * entry.rounded)
        target = None
        for _, (buy_side, sell_side) in self.liquidity:
            level = buy_side if direction == 1 else sell_side
            if direction * level.rounded > threshold and (
                    target is None or direction * level.rounded < direction * target.rounded):
                target = level
        return target

    def place_on_breakout(self, ctx, candle, previous, sequence):
        direction = sequence.direction
        snap = sequence.snapshot.copy()
        record_prices(snap, mid_close=candle.closing, mid_close_prev=previous.closing,
                      mid_high=candle.high, mid_high_prev=previous.high,
                      mid_low=candle.low, mid_low_prev=previous.low)
        quote_column = "ask_close" if direction == 1 else "bid_close"
        if direction == 1:
            quote, prev_quote = candle.ask_close, previous.ask_close
        else:
            quote, prev_quote = candle.bid_close, previous.bid_close
        quote = price_pair(ctx, quote)
        record_prices(snap, **{quote_column: quote, f"{quote_column}_prev": price_pair(ctx, prev_quote)})
        for zone in self.breakout_zones(sequence, candle, snap):
            entry = zone.upper if direction == 1 else zone.lower
            outer = zone.lower if direction == 1 else zone.upper
            record_prices(snap, **{f"{zone.kind}_lower": zone.lower, f"{zone.kind}_upper": zone.upper,
                                   f"{zone.kind}_entry": entry})
            if direction * entry.rounded >= direction * quote.rounded:
                continue  # [E6]
            # [S1] [S2] [S3] 止損從原始外沿向區外偏移。
            stop = price_pair(ctx, outer.raw - direction * self.params["stop_buffer"] * POINT_SIZE)
            record_prices(snap, **{f"{zone.kind}_stop": stop})
            if direction * stop.rounded >= direction * entry.rounded:
                continue  # [E6]
            target = self.target_for(direction, candle, entry)
            if target is None:
                continue  # [E6] [X3]
            snap["entry_zone"] = zone.kind
            record_prices(snap, entry=entry, stop=stop, target=target)
            # [E6] [F3] [P1] 引擎以原價掛單，並按時窗終點及初始止損止盈處理。
            return PlaceOrder(kind="limit", direction="long" if direction == 1 else "short",
                              price=entry.raw, stop=stop.raw, target=target.raw,
                              size_factor=self.params["size_factor"], expire_at=self.window_end,
                              indicators=snap)
        return None

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != M5:
            return None
        now = ctx.now
        if now.tzinfo is None:
            now = now.tz_localize("UTC")
        now_est = now.tz_convert(EST)  # [F1] [F3] 全年固定 EST。
        if not self.params["ny_start_hour"] <= now_est.hour < self.params["ny_end_hour"]:
            self.sequence = None  # [F3]
            return None
        if ctx.position is not None or ctx.order is not None:
            return None  # [E4] [E6] [S3] [X3]
        if now_est.date() != self.session_date:
            self.start_session(ctx, now_est)
        if not self.liquidity:
            return None  # [D4] [E4]

        frame = ctx.bars(M5, self.m5_need)
        if len(frame) < 2:
            return None
        opens, closes = bar_times(frame)
        if closes[-1] != now.to_datetime64() or opens[-1] < self.window_start:
            return None  # [D1] [F3] 只判定剛收盤且完全落在時窗內的 M5。
        self.extend_m5(ctx, frame, opens, closes)
        previous, candle = self.m5_candles[-2:]
        sequence = self.sequence
        if sequence is None:
            self.begin_sequence(ctx, candle)  # [E4]
            return None
        if candle.closed_at <= sequence.sweep.closed_at:
            return None  # [E5] 清掃與突破須在不同根。

        # [E1] [E2] [E5] 清掃之後首次收盤穿越固定結構位。
        direction = sequence.direction
        level = direction * sequence.structure.value.rounded
        if direction * previous.closing.rounded <= level < direction * candle.closing.rounded:
            self.sequence = None  # [E6] 首次突破即消耗序列。
            return self.place_on_breakout(ctx, candle, previous, sequence)
        if body_direction(candle) == -direction:
            sequence.opposing = candle  # [D7] OB 只納入突破前的 K 線。
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
