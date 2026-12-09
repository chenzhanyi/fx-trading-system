"""ICT 亞洲盤流動性掃掠與 M1 結構反轉。"""

from dataclasses import dataclass

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import CancelOrder, PlaceOrder
from fx.indicators import sma


DEFAULTS = {
    "entry_start_minute": 1200,
    "entry_end_minute": 1320,
    "mark_lead_minutes": 5,
    "swing_wing": 2,
    "session_lookback": 24,
    "structure_lookback": 30,
    "displacement_bars": 10,
    "displacement_factor": 1.5,
    "stop_spread_factor": 1.0,
    "min_stop_buffer": 0.1,
    "reward_risk": 2.0,
}
RANGES = {'entry_end_minute': (1305, 1320), 'mark_lead_minutes': (3, 5), 'swing_wing': (1, 3), 'session_lookback': (16, 32), 'structure_lookback': (20, 45), 'displacement_bars': (5, 20), 'displacement_factor': (1.2, 2.0), 'stop_spread_factor': (0.5, 2.0), 'min_stop_buffer': (0.1, 2.0), 'reward_risk': (1.5, 2.5)}

POINT_PRICE = float("0.01")  # XAUUSD 一點對應的報價價格
MINUTE = np.timedelta64(1, "m")
MINUTES_PER_HOUR = int(np.timedelta64(1, "h") / MINUTE)


@dataclass(frozen=True)
class Price:
    value: float
    rounded: float


@dataclass(frozen=True)
class Zone:
    kind: str
    low: Price
    high: Price


def mid(bars, field):
    # [D1]
    return (bars[f"bid_{field}"].to_numpy() + bars[f"ask_{field}"].to_numpy()) / 2


def price(value, round_price):
    # [D1]
    value = float(value)
    return Price(value, round_price(value))


def record_prices(snapshot, **prices):
    for name, quote in prices.items():
        snapshot[name] = quote.value
        snapshot[f"{name}_r"] = quote.rounded


def swing_indices(rounded, wing, high_side):
    # [D2] 視窗最後一根為確認根，回傳中心根的索引。
    width = 2 * wing + 1
    if len(rounded) < width:
        return np.empty(0, dtype=int)
    windows = sliding_window_view(rounded, width)
    centers = windows[:, wing:wing + 1]
    compare = np.greater if high_side else np.less
    left = compare(centers, windows[:, :wing]).all(axis=1)
    right = compare(centers, windows[:, wing + 1:]).all(axis=1)
    return np.flatnonzero(left & right) + wing


def swing_prices(bars, high_side, round_price):
    values = mid(bars, "high" if high_side else "low")
    rounded = np.fromiter(map(round_price, values), dtype=float, count=len(values))
    return values, rounded


def record_swing(snapshot, name, values, rounded, center, wing):
    record_prices(snapshot, **{name: Price(float(values[center]), float(rounded[center]))})
    for offset in range(1, wing + 1):
        for side, index in (("left", center - offset), ("right", center + offset)):
            quote = Price(float(values[index]), float(rounded[index]))
            record_prices(snapshot, **{f"{name}_{side}_{offset}": quote})


def mark_level(bars, reference, wing, high_side, round_price, snapshot):
    # [E2] 由最新中心根往前比較，同距時保留先遇到的候選。
    values, rounded = swing_prices(bars, high_side, round_price)
    label = "mark_high" if high_side else "mark_low"
    nearest = None
    nearest_distance = None
    nearest_index = None
    for index in reversed(swing_indices(rounded, wing, high_side)):
        candidate = Price(float(values[index]), float(rounded[index]))
        record_prices(snapshot, **{f"{label}_candidate_{index}": candidate})
        on_side = (candidate.rounded > reference.rounded if high_side
                   else candidate.rounded < reference.rounded)
        if not on_side:
            continue
        distance = price(abs(candidate.value - reference.value), round_price)
        record_prices(snapshot, **{f"{label}_distance_{index}": distance})
        if nearest_distance is None or distance.rounded < nearest_distance.rounded:
            nearest, nearest_distance, nearest_index = candidate, distance, index
    if nearest is not None:
        record_swing(snapshot, label, values, rounded, nearest_index, wing)
        snapshot[f"{label}_time"] = bars["close_time"].to_numpy()[nearest_index].isoformat()
    return nearest


def fvg_zone(bars, long_side, earliest_middle, round_price, snapshot, label):
    # [D3] [E10]
    width = 2 + 1
    if len(bars) < width:
        return None
    opens = bars["open_time"].to_numpy()[-width:]
    closes = bars["close_time"].to_numpy()[-width:]
    if (closes[0] != opens[1] or closes[1] != opens[-1]
            or opens[1] < earliest_middle):
        return None

    middle_open = price(mid(bars, "open")[-2], round_price)
    middle_close = price(mid(bars, "close")[-2], round_price)
    first_edge = price(mid(bars, "high" if long_side else "low")[-width], round_price)
    last_edge = price(mid(bars, "low" if long_side else "high")[-1], round_price)
    record_prices(snapshot, **{
        f"{label}_middle_open": middle_open, f"{label}_middle_close": middle_close,
        f"{label}_first_edge": first_edge, f"{label}_last_edge": last_edge,
    })
    if long_side and middle_close.rounded > middle_open.rounded and last_edge.rounded > first_edge.rounded:
        return Zone("FVG", first_edge, last_edge)
    if not long_side and middle_close.rounded < middle_open.rounded and last_edge.rounded < first_edge.rounded:
        return Zone("FVG", last_edge, first_edge)
    return None


def breaker_zone(candles, breaking_close, long_side, round_price, snapshot):
    # [D4] 先選最近的同向實體，再檢查破位收盤是否越過遠端。
    for index, (close_time, raw_open, raw_close) in enumerate(reversed(candles)):
        body_open = price(raw_open, round_price)
        body_close = price(raw_close, round_price)
        record_prices(snapshot, **{
            f"breaker_open_{index}": body_open, f"breaker_close_{index}": body_close,
        })
        if long_side and body_close.rounded > body_open.rounded:
            snapshot["breaker_time"] = close_time.isoformat()
            if breaking_close.rounded > body_close.rounded:
                return Zone("Breaker Block", body_open, body_close)
            return None
        if not long_side and body_close.rounded < body_open.rounded:
            snapshot["breaker_time"] = close_time.isoformat()
            if breaking_close.rounded < body_close.rounded:
                return Zone("Breaker Block", body_close, body_open)
            return None
    return None


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須為數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須為整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            self.params[name] = value

        self.mark_minute = self.params["entry_start_minute"] - self.params["mark_lead_minutes"]
        self.entry_start_at = None
        self.entry_end_at = None
        self.mark_high = None
        self.mark_low = None
        self.mark_snapshot = {}
        self.phase = "sweep"
        self.direction = None
        self.sweep_open_at = None
        self.last_setup_close = None
        self.sweep_snapshot = {}
        self.structure = None
        self.breaker_candles = ()
        self.structure_snapshot = {}
        self.stop_anchor = None
        self.stop_anchor_time = None
        self.break_close_at = None
        self.break_snapshot = {}
        self.await_resolution = False

    def reset_setup(self):
        # [E11] 呼叫本方法的判定結束後，下一根才可再次掃掠。
        self.phase = "sweep"
        self.direction = None
        self.sweep_open_at = None
        self.last_setup_close = None
        self.sweep_snapshot = {}
        self.structure = None
        self.breaker_candles = ()
        self.structure_snapshot = {}
        self.stop_anchor = None
        self.stop_anchor_time = None
        self.break_close_at = None
        self.break_snapshot = {}

    def clear_marks(self):
        # [E11] [F2]
        self.entry_start_at = None
        self.entry_end_at = None
        self.mark_high = None
        self.mark_low = None
        self.mark_snapshot = {}
        self.reset_setup()

    def mark_session(self, ctx, now):
        # [E1] [E2] 只在標記時刻取 M15。
        current = ctx.bars(ctx.timeframe, 1)
        if not len(current):
            return
        round_price = ctx.round_price
        reference = price(mid(current, "close")[-1], round_price)
        bars = ctx.bars("M15", self.params["session_lookback"])
        wing = self.params["swing_wing"]
        snapshot = {"mark_time": now.isoformat()}
        record_prices(snapshot, mark_reference=reference)
        high = mark_level(bars, reference, wing, True, round_price, snapshot)
        low = mark_level(bars, reference, wing, False, round_price, snapshot)
        if high is None or low is None:
            return

        self.mark_high, self.mark_low = high, low
        self.mark_snapshot = snapshot
        # [F2] 此晚的標記與交易窗口相隔固定分鐘數。
        self.entry_start_at = now + (self.params["entry_start_minute"] - self.mark_minute) * MINUTE
        self.entry_end_at = now + (self.params["entry_end_minute"] - self.mark_minute) * MINUTE

    def find_structure(self, ctx):
        # [E6] [E7] 固定掃掠收盤時已確認且中心根最新的參考極點。
        bars = ctx.bars(ctx.timeframe, self.params["structure_lookback"])
        wing = self.params["swing_wing"]
        values, rounded = swing_prices(bars, self.direction == "long", ctx.round_price)
        indices = swing_indices(rounded, wing, self.direction == "long")
        if not len(indices):
            return False
        center = indices[-1]
        self.structure = Price(float(values[center]), float(rounded[center]))
        record_swing(self.structure_snapshot, "structure", values, rounded, center, wing)
        closes = bars["close_time"].to_numpy()
        self.structure_snapshot["structure_time"] = closes[center].isoformat()

        # [D4] 保存參考中心根及左翼供破位時選 Breaker Block。
        window = slice(center - wing, center + 1)
        self.breaker_candles = tuple(zip(closes[window], mid(bars, "open")[window], mid(bars, "close")[window]))
        return True

    def find_sweep(self, ctx, now):
        # [E3] [E5] 僅檢查窗口內開盤的 M1，前根必須時間相接。
        bars = ctx.bars(ctx.timeframe, 2)
        if not len(bars):
            return
        current_open_at = bars["open_time"].to_numpy()[-1]
        if current_open_at < self.entry_start_at:
            return
        round_price = ctx.round_price
        opening = price(mid(bars, "open")[-1], round_price)
        high = price(mid(bars, "high")[-1], round_price)
        low = price(mid(bars, "low")[-1], round_price)
        previous = None
        if len(bars) == 2 and bars["close_time"].to_numpy()[-2] == current_open_at:
            previous = price(mid(bars, "close")[-2], round_price)

        high_level, low_level = self.mark_high.rounded, self.mark_low.rounded
        opens_above = opening.rounded > high_level
        opens_below = opening.rounded < low_level
        swept_high = high.rounded > high_level and (
            opening.rounded <= high_level or (previous is not None and previous.rounded <= high_level))
        swept_low = low.rounded < low_level and (
            opening.rounded >= low_level or (previous is not None and previous.rounded >= low_level))

        if swept_high and swept_low:
            if opens_above:
                swept_low = False
            elif opens_below:
                swept_high = False
            else:
                self.phase = "abandoned"  # [E5] 停止找新組合，標記維持至截止。
                return
        if not (swept_high or swept_low):
            return

        # [E4] [E5] 首次掃掠鎖定反向；之後只有本組狀態會推進。
        self.direction = "long" if swept_low else "short"
        self.sweep_open_at = current_open_at
        self.last_setup_close = now
        self.sweep_snapshot = {"sweep_time": now.isoformat()}
        record_prices(self.sweep_snapshot, sweep_open=opening, sweep_high=high, sweep_low=low)
        if previous is not None:
            record_prices(self.sweep_snapshot, sweep_close_prev=previous)
        self.stop_anchor = low if swept_low else high  # [S3]
        self.stop_anchor_time = now
        if self.find_structure(ctx):
            self.phase = "mss"
        else:
            self.reset_setup()

    def update_anchor(self, ctx, bars, now):
        # [S3] 逐根更新；取整後並列時，當前根的收盤時間較晚。
        long_side = self.direction == "long"
        current = price(mid(bars, "low" if long_side else "high")[-1], ctx.round_price)
        previous = self.stop_anchor
        replaces = (current.rounded <= previous.rounded if long_side
                    else current.rounded >= previous.rounded)
        if replaces:
            self.stop_anchor = current
            self.stop_anchor_time = now
        self.last_setup_close = now
        return current, previous

    def find_mss(self, ctx, now):
        # [E6] [E7]
        bars = ctx.bars(ctx.timeframe, 2)
        if not len(bars) or now <= self.last_setup_close:
            return None
        anchors = self.update_anchor(ctx, bars, now)
        if len(bars) < 2:
            return None

        long_side = self.direction == "long"
        round_price = ctx.round_price
        opens, closes = mid(bars, "open"), mid(bars, "close")
        opening = price(opens[-1], round_price)
        closing = price(closes[-1], round_price)
        previous = price(closes[-2], round_price)
        reference = self.structure.rounded
        if long_side:
            crossed = previous.rounded <= reference < closing.rounded and closing.rounded > opening.rounded
        else:
            crossed = previous.rounded >= reference > closing.rounded and closing.rounded < opening.rounded
        if not crossed:
            return None

        # [E7] 只在已收盤跨過結構價時，取計算位移所需的前置窗口。
        count = self.params["displacement_bars"]
        history = ctx.bars(ctx.timeframe, count + 1)
        if len(history) < count + 1:
            return None
        bodies = np.abs(mid(history, "close") - mid(history, "open"))
        body = price(bodies[-1], round_price)
        threshold = price(sma(bodies[:-1], count)[-1] * self.params["displacement_factor"], round_price)
        if not body.rounded >= threshold.rounded:
            return None

        self.break_close_at = now
        self.break_snapshot = {"mss_time": now.isoformat()}
        record_prices(self.break_snapshot, mss_open=opening, mss_close=closing,
                      mss_open_prev=price(opens[-2], round_price), mss_close_prev=previous,
                      mss_body=body, mss_body_prev=price(bodies[-2], round_price),
                      mss_displacement_threshold=threshold)

        # [E8] [E10] 依序找同根 FVG、Breaker Block、下一分鐘的 FVG。
        zone = fvg_zone(history, long_side, self.sweep_open_at, round_price, self.break_snapshot, "break_fvg")
        if zone is None:
            zone = breaker_zone(self.breaker_candles, closing, long_side, round_price, self.break_snapshot)
        if zone is None:
            self.phase = "next_fvg"
            return None
        return self.finish_setup(ctx, history, zone, anchors)

    def find_next_fvg(self, ctx, now):
        # [E10] 只有緊接破位根的一分鐘可完成此形態。
        if now != self.break_close_at + MINUTE:
            self.reset_setup()
            return None
        bars = ctx.bars(ctx.timeframe, 2 + 1)
        if not len(bars):
            self.reset_setup()
            return None
        anchors = self.update_anchor(ctx, bars, now)
        zone = fvg_zone(bars, self.direction == "long", self.sweep_open_at,
                        ctx.round_price, self.break_snapshot, "next_fvg")
        if zone is None:
            self.reset_setup()
            return None
        return self.finish_setup(ctx, bars, zone, anchors)

    def finish_setup(self, ctx, bars, zone, anchors):
        order = self.retracement_order(ctx, bars, zone, anchors)
        self.reset_setup()
        if order is not None:
            self.await_resolution = True  # [E11]
        return order

    def retracement_order(self, ctx, bars, zone, anchors):
        # [E9] [E10] 掛在回踩先觸及的一端。
        long_side = self.direction == "long"
        round_price = ctx.round_price
        entry = zone.high if long_side else zone.low
        bids = bars["bid_close"].to_numpy()
        asks = bars["ask_close"].to_numpy()
        bid_close = price(bids[-1], round_price)
        ask_close = price(asks[-1], round_price)

        # [S1] [S2] [S3] 用原始點差、錨點與緩衝算外側止損。
        spread_buffer = (ask_close.value - bid_close.value) * self.params["stop_spread_factor"]
        minimum_buffer = self.params["min_stop_buffer"] * POINT_PRICE
        buffer = max(spread_buffer, minimum_buffer)
        anchor = self.stop_anchor if zone.kind == "FVG" else (zone.low if long_side else zone.high)
        stop = price(anchor.value - buffer if long_side else anchor.value + buffer, round_price)
        if long_side:
            valid_limit = ask_close.rounded > entry.rounded > stop.rounded
        else:
            valid_limit = bid_close.rounded < entry.rounded < stop.rounded
        if not valid_limit:
            return None

        # [X1] [X2] [X3] 發單前的目標檢查使用可出場側的收盤價。
        reward = abs(entry.value - stop.value) * self.params["reward_risk"]
        target = price(entry.value + reward if long_side else entry.value - reward, round_price)
        already_hit = (bid_close.rounded >= target.rounded if long_side
                       else ask_close.rounded <= target.rounded)
        if already_hit:
            return None

        current_extreme, previous_anchor = anchors
        snapshot = {**self.mark_snapshot, **self.sweep_snapshot, **self.structure_snapshot,
                    **self.break_snapshot, "zone_kind": zone.kind, "stop_spread_buffer": spread_buffer,
                    "stop_minimum_buffer": minimum_buffer, "stop_buffer": buffer}
        record_prices(snapshot, zone_low=zone.low, zone_high=zone.high,
                      bid_close=bid_close, ask_close=ask_close,
                      bid_close_prev=price(bids[-2], round_price), ask_close_prev=price(asks[-2], round_price),
                      entry=entry, stop=stop, target=target, stop_anchor=anchor)
        if zone.kind == "FVG":
            snapshot["stop_anchor_time"] = self.stop_anchor_time.isoformat()
            record_prices(snapshot, stop_current_extreme=current_extreme, stop_anchor_prev=previous_anchor)

        # [F2] [P1] 由引擎執行到期邊界與完整基礎倉位。
        return PlaceOrder(kind="limit", direction=self.direction, price=entry.value,
                          stop=stop.value, target=target.value, expire_at=self.entry_end_at,
                          size_factor=1, indicators=snapshot)

    def check_pending_target(self, ctx, order):
        # [X2] [X3] 只有引擎仍顯示待成交時才做觸目標撤單判定。
        bars = ctx.bars(ctx.timeframe, 1)
        if not len(bars):
            return None
        long_side = order.direction == "long"
        column = "bid_high" if long_side else "ask_low"
        extreme = ctx.round_price(bars[column].to_numpy()[-1])
        target = ctx.round_price(order.target)
        reached = extreme >= target if long_side else extreme <= target
        if reached:
            return CancelOrder("未成交前達止盈目標")
        return None

    def on_bar(self, ctx):
        if ctx.symbol != "XAUUSD" or ctx.timeframe != "M1":
            return None

        # [F1] [F2] 標記依紐約時鐘，搜尋及發單窗以已收盤時刻判定。
        now = ctx.now
        local = now.tz_convert("America/New_York")
        minute = local.hour * MINUTES_PER_HOUR + local.minute
        if self.entry_end_at is not None and now >= self.entry_end_at:
            self.clear_marks()
        if minute == self.mark_minute:
            self.mark_session(ctx, now)

        # [E11] [X4] 掛單或持倉延續期間禁止啟動新組合，持倉交由引擎出場。
        order = ctx.order
        if order is not None:
            return self.check_pending_target(ctx, order)
        if ctx.position is not None:
            return None
        if self.await_resolution:
            self.await_resolution = False
            return None

        if self.entry_start_at is None or not self.entry_start_at <= now < self.entry_end_at:
            return None
        if self.phase == "sweep":
            self.find_sweep(ctx, now)
            return None
        if self.phase == "mss":
            return self.find_mss(ctx, now)
        if self.phase == "next_fvg":
            return self.find_next_fvg(ctx, now)
        return None
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
