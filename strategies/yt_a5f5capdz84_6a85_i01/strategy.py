from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import CancelOrder, PlaceOrder


DEFAULTS = {
    "h4_lookback": 30,
    "m15_lookback": 30,
    "swing_side": 2,
    "fresh_bars": 6,
    "neighbor_pts": 5,
    "pool_match_pts": 1,
    "pool_offset_pts": 5,
    "session_start_hour": 8,
    "session_end_hour": 17,
    "small_ob_pts": 3,
    "stop_buffer_pts": 0.1,
    "small_extra_pts": 1,
    "reward_risk": 2,
    "size_ratio": 1,
}

RANGES = {
    "h4_lookback": ("24", "60"),
    "m15_lookback": ("16", "60"),
    "swing_side": ("1", "3"),
    "fresh_bars": ("3", "12"),
    "neighbor_pts": ("1", "10"),
    "pool_match_pts": ("0", "3"),
    "pool_offset_pts": ("1", "10"),
    "small_ob_pts": ("1", "6"),
    "stop_buffer_pts": ("0.1", "1"),
    "small_extra_pts": ("1", "3"),
    "reward_risk": ("1", "3"),
}
INTEGER_PARAMS = {"h4_lookback", "m15_lookback", "swing_side", "fresh_bars",
                  "session_start_hour", "session_end_hour"}
POINT_VALUE = float("0.0001")  # [D1] EURUSD
LONG, SHORT = 1, -1


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def price(round_price, value):
    raw = float(value)
    return Price(raw, round_price(raw))  # [D1]


def rounded_value(value):
    return value.rounded


@dataclass(frozen=True)
class Bar:
    index: int
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: Price
    high: Price
    low: Price
    close_px: Price


@dataclass(frozen=True)
class Swing:
    pivot: Bar
    confirmed_at: np.datetime64
    level: Price
    neighbor_extreme: Price


class Window:
    def __init__(self, limit, swing_side):
        self.limit = limit
        self.swing_side = swing_side
        self.bars = []
        self.highs = []
        self.lows = []
        self.count = 0
        self.last_close_time = None

    def unseen(self, frame, round_price):
        if len(frame) == 0:
            return
        closes = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0
        if self.last_close_time is not None:
            start = int(closes.searchsorted(self.last_close_time, side="right"))
        if start == len(frame):
            return
        opens = frame["open_time"].to_numpy(dtype="datetime64[ns]")[start:]
        columns = (("bid_open", "ask_open"), ("bid_high", "ask_high"),
                   ("bid_low", "ask_low"), ("bid_close", "ask_close"))
        mid = [
            (frame[bid].to_numpy()[start:] + frame[ask].to_numpy()[start:]) * 0.5
            for bid, ask in columns
        ]  # [D1]
        for bar_values in zip(opens, closes[start:], *mid):
            open_time, close_time, *values = bar_values
            yield Bar(self.count, open_time, close_time,
                      *(price(round_price, value) for value in values))

    def append(self, bar):
        self.bars.append(bar)
        self.count += 1
        self.last_close_time = bar.close_time
        if len(self.bars) > self.limit:
            self.bars.pop(0)

        # [D2] 只確認右側最後一根剛收盤的擺動點。
        side = self.swing_side
        first_pivot = self.bars[0].index + side
        for swings in (self.highs, self.lows):
            while swings and swings[0].pivot.index < first_pivot:
                swings.pop(0)
        span = side * 2 + 1
        if len(self.bars) < span:
            return None, None
        window = self.bars[-span:]
        pivot = window[side]
        neighbors = window[:side] + window[side + 1:]
        neighbor_high = max((other.high for other in neighbors), key=rounded_value)
        neighbor_low = min((other.low for other in neighbors), key=rounded_value)
        high = low = None
        if pivot.high.rounded > neighbor_high.rounded:
            high = Swing(pivot, bar.close_time, pivot.high, neighbor_high)
            self.highs.append(high)
        if pivot.low.rounded < neighbor_low.rounded:
            low = Swing(pivot, bar.close_time, pivot.low, neighbor_low)
            self.lows.append(low)
        return high, low


@dataclass
class Zone:
    kind: str
    direction: int
    first: Bar
    middle: Bar
    last: Bar
    lower: Price
    upper: Price
    active: bool = True
    sweep_ref: Swing | None = None
    swept: bool = False


def latest_zones(bars):
    # [D3] [D4] 缺口及其訂單塊一起確認，各自保留邊界。
    triple = 2 + 1
    if len(bars) < triple:
        return None, None
    first, middle, last = bars[-triple:]
    if last.low.rounded > first.high.rounded:
        direction = LONG
        lower, upper = first.high, last.low
        has_block = (first.close_px.rounded < first.open_px.rounded
                     and middle.close_px.rounded > middle.open_px.rounded)
    elif last.high.rounded < first.low.rounded:
        direction = SHORT
        lower, upper = last.high, first.low
        has_block = (first.close_px.rounded > first.open_px.rounded
                     and middle.close_px.rounded < middle.open_px.rounded)
    else:
        return None, None
    gap = Zone("fvg", direction, first, middle, last, lower, upper)
    block = None
    if has_block:
        block = Zone("ob", direction, first, middle, last, first.low, first.high)
    return gap, block


@dataclass(frozen=True)
class Pool:
    direction: int
    first: Swing
    second: Swing
    level: Price
    spread: Price


class Candidate:
    def __init__(self, block):
        self.block = block
        self.filter_count = None
        self.filters_passed = False
        self.filter_values = {}
        self.touch = None
        self.touch_prev = None
        self.touch_filter_values = {}
        self.reference = None
        self.choch = None
        self.choch_prev = None


def add_prices(snapshot, **values):
    for name, value in values.items():
        snapshot[name] = value.raw
        snapshot[f"{name}_r"] = value.rounded


def add_swing(snapshot, name, swing, suffix=""):
    add_prices(snapshot, **{f"{name}{suffix}": swing.level,
                            f"{name}_neighbor_extreme{suffix}": swing.neighbor_extreme})
    snapshot[f"{name}_pivot_time{suffix}"] = str(swing.pivot.close_time)
    snapshot[f"{name}_confirmed_at{suffix}"] = str(swing.confirmed_at)


def add_bar(snapshot, bar, prefix="", suffix=""):
    for name, value in (("open_px", bar.open_px), ("high", bar.high),
                        ("low", bar.low), ("close_px", bar.close_px)):
        key = f"{prefix}{name}{suffix}"
        snapshot[key] = value.raw
        snapshot[f"{key}_r"] = value.rounded
    snapshot[f"{prefix}open_time{suffix}"] = str(bar.open_time)
    snapshot[f"{prefix}close_time{suffix}"] = str(bar.close_time)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        config = {**DEFAULTS, **params}
        numeric_types = (int, float, np.integer, np.floating)
        for name, value in config.items():
            if isinstance(value, bool) or not isinstance(value, numeric_types):
                raise ValueError(f"{name} 必須為數值")
            if name in RANGES:
                lower, upper = map(float, RANGES[name])
                if not lower <= value <= upper:
                    raise ValueError(f"{name} 須介於 {lower:g} 和 {upper:g} 之間")
            elif value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            if name in INTEGER_PARAMS:
                if value != int(value):
                    raise ValueError(f"{name} 必須為整數")
                config[name] = int(value)
            else:
                config[name] = float(value)

        self.params = config
        self.h4 = Window(config["h4_lookback"], config["swing_side"])
        self.m15 = Window(config["m15_lookback"], config["swing_side"])
        self.h4_gaps = []
        self.h4_blocks = []
        self.h4_pools = []
        self.h4_trend = 0
        self.h4_filter_prices = None
        self.ready_at = None
        self.candidates = []
        self.order_candidate = None

    def advance_h4(self, bar, round_price):
        high, low = self.h4.append(bar)
        oldest = self.h4.bars[0].index

        # [D5] 以下只更新較早確認的區域，新區域在更新後才加入。
        gaps = []
        for gap in self.h4_gaps:
            filled = (bar.low.rounded <= gap.lower.rounded if gap.direction == LONG
                      else bar.high.rounded >= gap.upper.rounded)
            if gap.first.index >= oldest and not filled:
                gaps.append(gap)
        self.h4_gaps = gaps
        blocks = []
        for block in self.h4_blocks:
            broken = (bar.close_px.rounded < block.lower.rounded if block.direction == LONG
                      else bar.close_px.rounded > block.upper.rounded)
            block.active = block.first.index >= oldest and not broken
            if block.active:
                blocks.append(block)
        self.h4_blocks = blocks

        # [D2] [F1] H4 高點和低點必須同向變動。
        self.h4_trend = 0
        highs, lows = self.h4.highs, self.h4.lows
        if len(highs) >= 2 and len(lows) >= 2:
            high_now, high_prev = highs[-1].level.rounded, highs[-2].level.rounded
            low_now, low_prev = lows[-1].level.rounded, lows[-2].level.rounded
            if high_now > high_prev and low_now > low_prev:
                self.h4_trend = LONG
            elif high_now < high_prev and low_now < low_prev:
                self.h4_trend = SHORT

        # [F6] 池的兩個擺動須仍在 D2 窗口，且確認後沒有被穿越。
        first_pivot = oldest + self.h4.swing_side
        self.h4_pools = [
            pool for pool in self.h4_pools
            if pool.first.pivot.index >= first_pivot
            and (bar.low.rounded >= pool.level.rounded if pool.direction == LONG
                 else bar.high.rounded <= pool.level.rounded)
        ]
        _, _, match = self.h4_filter_prices
        for direction, swing, swings in ((LONG, low, lows), (SHORT, high, highs)):
            if swing is None or len(swings) < 2:
                continue
            prior = swings[-2]
            spread = price(round_price, abs(swing.level.raw - prior.level.raw))
            if spread.rounded <= match.rounded:
                select = min if direction == LONG else max
                level = price(round_price, select(swing.level.raw, prior.level.raw))
                self.h4_pools.append(Pool(direction, prior, swing, level, spread))

        gap, block = latest_zones(self.h4.bars)
        if gap is not None:
            self.h4_gaps.append(gap)
        if block is not None:
            # [D6] [D7] 甲開盤前或同時確認，且仍屬於本次確認窗口。
            swings = lows if block.direction == LONG else highs
            for swing in reversed(swings):
                if swing.confirmed_at <= block.first.open_time:
                    block.sweep_ref = swing
                    level = swing.level.rounded
                    if block.direction == LONG:
                        block.swept = block.first.low.rounded < level <= block.first.close_px.rounded
                    else:
                        block.swept = block.first.high.rounded > level >= block.first.close_px.rounded
                    break
            self.h4_blocks.append(block)
        return block

    def fresh(self, candidate, bar):
        # [E2] [F2] 候選必須仍有效，且從 H4 確認後逐根檢查 M15 收價。
        block = candidate.block
        age = self.h4.bars[-1].index - block.last.index
        if not block.active or age >= self.params["fresh_bars"]:
            return False
        if bar.close_time <= block.last.close_time:
            return True
        if block.direction == LONG:
            return bar.close_px.rounded >= block.lower.rounded
        return bar.close_px.rounded <= block.upper.rounded

    def check_filters(self, candidate, round_price):
        if candidate.filter_count == self.h4.count:
            return candidate.filters_passed
        candidate.filter_count = self.h4.count
        candidate.filters_passed = False
        candidate.filter_values = {}
        block = candidate.block
        if block.direction != self.h4_trend:  # [F1]
            return False

        neighbor_limit, pool_limit, match_limit = self.h4_filter_prices
        is_long = block.direction == LONG
        edge = block.lower if is_long else block.upper
        values = candidate.filter_values
        add_swing(values, "trend_high", self.h4.highs[-1])
        add_swing(values, "trend_high", self.h4.highs[-2], "_prev")
        add_swing(values, "trend_low", self.h4.lows[-1])
        add_swing(values, "trend_low", self.h4.lows[-2], "_prev")
        add_prices(values, neighbor_limit=neighbor_limit, pool_offset_limit=pool_limit,
                   pool_match_limit=match_limit)

        # [F3] [F4] 以確認根排除自身 OB 及同一型態的 FVG。
        for index, other in enumerate(self.h4_gaps + self.h4_blocks):
            if other.direction != block.direction or other.last.index == block.last.index:
                continue
            prefix = f"{other.kind}_{index}"
            far = other.lower if is_long else other.upper
            add_prices(values, **{f"{prefix}_far": far})
            behind = far.rounded < edge.rounded if is_long else far.rounded > edge.rounded
            if behind:
                near = other.upper if is_long else other.lower
                gap = edge.raw - near.raw if is_long else near.raw - edge.raw
                distance = price(round_price, max(0, gap))
                add_prices(values, **{f"{prefix}_near": near, f"{prefix}_distance": distance})
                if distance.rounded <= neighbor_limit.rounded:
                    return False

        # [F5] [F6] 到池價位的距離和方向分別作取整比較。
        for index, pool in enumerate(self.h4_pools):
            if pool.direction != block.direction:
                continue
            prefix = f"pool_{index}"
            add_prices(values, **{f"{prefix}_level": pool.level, f"{prefix}_match": pool.spread})
            add_swing(values, f"{prefix}_swing", pool.second)
            add_swing(values, f"{prefix}_swing", pool.first, "_prev")
            behind = pool.level.rounded <= edge.rounded if is_long else pool.level.rounded >= edge.rounded
            if behind:
                distance = price(round_price, abs(edge.raw - pool.level.raw))
                add_prices(values, **{f"{prefix}_distance": distance})
                if distance.rounded <= pool_limit.rounded:
                    return False
        candidate.filters_passed = True
        return True

    def advance_candidates(self, bar, previous, block, round_price):
        remaining, complete = [], []
        for candidate in self.candidates:
            if not self.fresh(candidate, bar):  # [E2]
                continue
            region = candidate.block
            is_long = region.direction == LONG
            if candidate.touch is None:
                # [E1] [E2] [F2] 先處理失效，再登記唯一的首次回觸。
                touches = (bar.open_time >= region.last.close_time
                           and bar.low.rounded <= region.upper.rounded
                           and bar.high.rounded >= region.lower.rounded)
                if not touches:
                    remaining.append(candidate)
                    continue
                if not self.check_filters(candidate, round_price):
                    continue
                swings = self.m15.highs if is_long else self.m15.lows  # [E3] [E4]
                if swings:
                    candidate.touch = bar
                    candidate.touch_prev = previous
                    candidate.touch_filter_values = candidate.filter_values
                    candidate.reference = swings[-1]
                    remaining.append(candidate)
                continue

            if not self.check_filters(candidate, round_price):  # [E2]
                continue
            if candidate.choch is None:
                # [E3] [E4] 回觸後才以固定參照判定第一次收價穿越。
                level = candidate.reference.level.rounded
                current, prior = bar.close_px.rounded, previous.close_px.rounded
                crossed = prior <= level < current if is_long else prior >= level > current
                if crossed:
                    candidate.choch = bar
                    candidate.choch_prev = previous
                remaining.append(candidate)
                continue

            # [E1] [E5] 首個符合時間條件的同向 OB 確認後即消耗送單時機。
            if (block is not None and block.direction == region.direction
                    and block.last.close_time > candidate.choch.close_time
                    and block.first.close_time >= candidate.touch.close_time):
                complete.append(candidate)
            else:
                remaining.append(candidate)
        self.candidates = remaining
        return complete

    def session_end(self, now):
        # [F7] [F8] 先在各自當地日期建立時段，再以 UTC 求連續區間終點。
        start_hour, end_hour = self.params["session_start_hour"], self.params["session_end_hour"]
        intervals = []
        for zone in ("Europe/London", "America/New_York"):
            local = now.tz_convert(zone)
            start = local.replace(hour=start_hour, minute=0, second=0, microsecond=0, nanosecond=0)
            end = local.replace(hour=end_hour, minute=0, second=0, microsecond=0, nanosecond=0)
            intervals.append((start.tz_convert("UTC"), end.tz_convert("UTC")))
        (start, end), (next_start, next_end) = sorted(intervals)
        if next_start <= end:
            end = max(end, next_end)
        elif next_start <= now < next_end:
            return next_end
        if start <= now < end:
            return end
        return None

    def make_order(self, candidate, block, previous, expiry, round_price):
        # [E6] [S1] [S2] 委託、止損、止盈皆提交原值。
        is_long = block.direction == LONG
        width = price(round_price, block.upper.raw - block.lower.raw)
        small_limit = price(round_price, self.params["small_ob_pts"] * POINT_VALUE)
        buffer = self.params["stop_buffer_pts"] * POINT_VALUE
        if width.rounded <= small_limit.rounded:
            buffer += self.params["small_extra_pts"] * POINT_VALUE
        entry = block.upper.raw if is_long else block.lower.raw
        stop = block.lower.raw - buffer if is_long else block.upper.raw + buffer
        risk = abs(entry - stop)  # [X1]
        target = entry + block.direction * self.params["reward_risk"] * risk

        h4 = candidate.block
        snapshot = dict(candidate.filter_values)
        snapshot.update({f"touch_{key}": value for key, value in candidate.touch_filter_values.items()})
        add_prices(snapshot, h4_lower=h4.lower, h4_upper=h4.upper, m15_lower=block.lower,
                   m15_upper=block.upper, ob_width=width, small_ob_limit=small_limit,
                   choch_reference_prev=candidate.reference.level,
                   choch_close=candidate.choch.close_px, choch_close_prev=candidate.choch_prev.close_px)
        add_swing(snapshot, "choch_reference", candidate.reference)
        if h4.sweep_ref is not None:
            add_swing(snapshot, "sweep_reference", h4.sweep_ref)
        add_bar(snapshot, block.last)
        add_bar(snapshot, previous, suffix="_prev")
        add_bar(snapshot, candidate.touch, "touch_")
        add_bar(snapshot, candidate.touch_prev, "touch_", "_prev")
        add_bar(snapshot, self.h4.bars[-1], "h4_")
        add_bar(snapshot, self.h4.bars[-2], "h4_", "_prev")
        for prefix, region in (("h4_ob_", h4), ("m15_ob_", block)):
            add_bar(snapshot, region.first, prefix + "first_")
            add_bar(snapshot, region.middle, prefix + "middle_")
            add_bar(snapshot, region.last, prefix + "last_")
        snapshot.update(h4_age=self.h4.bars[-1].index - h4.last.index,
                        fresh_bars=self.params["fresh_bars"], swept=h4.swept,
                        choch_time=str(candidate.choch.close_time),
                        expires_at=str(expiry), entry=entry, stop=stop, target=target,
                        stop_buffer=buffer, initial_risk=risk)
        return PlaceOrder(kind="limit", direction="long" if is_long else "short",
                          price=entry, stop=stop, target=target, expire_at=expiry,  # [F8] [X1]
                          size_factor=self.params["size_ratio"], indicators=snapshot)  # [P1]

    def on_bar(self, ctx):
        if ctx.symbol != "EURUSD" or ctx.timeframe != "M15":
            return None
        round_price = ctx.round_price
        if self.h4_filter_prices is None:  # [D1] [F4] [F6] 參數門檻與價差採同一取整口徑。
            self.h4_filter_prices = tuple(
                price(round_price, self.params[name] * POINT_VALUE)
                for name in ("neighbor_pts", "pool_offset_pts", "pool_match_pts")
            )
        h4_frame = ctx.bars("H4", self.h4.limit)
        new_blocks = []
        for bar in self.h4.unseen(h4_frame, round_price):
            block = self.advance_h4(bar, round_price)
            if block is not None:
                new_blocks.append(block)

        m15_frame = ctx.bars(ctx.timeframe, self.m15.limit)
        new_m15 = False
        for bar in self.m15.unseen(m15_frame, round_price):
            self.m15.append(bar)
            new_m15 = True
        if not new_m15 or len(self.h4.bars) < self.h4.limit or len(self.m15.bars) < self.m15.limit:
            return None  # [E2]
        if self.ready_at is None:
            self.ready_at = ctx.now.to_datetime64()  # [E2]
        self.candidates.extend(Candidate(block) for block in new_blocks
                               if block.last.close_time >= self.ready_at)  # [E2]

        current, previous = self.m15.bars[-1], self.m15.bars[-2]
        block = None
        complete = []
        if self.candidates:
            _, block = latest_zones(self.m15.bars)  # [D4] [E5]
            complete = self.advance_candidates(current, previous, block, round_price)
        if ctx.order is not None:  # [E6] 撤單判定只發撤單。
            candidate = self.order_candidate
            if not self.fresh(candidate, current) or not self.check_filters(candidate, round_price):
                return CancelOrder("H4 候選已過期、失效或不再符合過濾條件")
            return None
        self.order_candidate = None
        if ctx.position is not None or not complete:  # [E6] [S2] [X1]
            return None
        expiry = self.session_end(ctx.now)  # [F8]
        if expiry is None:
            return None
        # [D6] [E5] 先比較清掃，再比較 H4 確認時間。
        candidate = max(complete, key=lambda item: (item.block.swept, item.block.last.index))
        command = self.make_order(candidate, block, previous, expiry, round_price)
        self.order_candidate = candidate
        return command
