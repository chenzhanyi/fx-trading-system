"""日線歷史結構區的逆勢回調。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "swing_span": 2,
    "daily_lookback": 750,
    "signal_lookback": 60,
    "wick_body_ratio": 2.0,
    "stop_buffer": 5,
    "max_stop_dist": 30,
    "min_room_r": 1.8,
    "first_target_r": 1.4,
    "first_close_frac": 0.5,
    "base_size_frac": 1.0,
}

RANGES = {'swing_span': (1, 4), 'daily_lookback': (500, 1000), 'signal_lookback': (36, 84), 'wick_body_ratio': (1.5, 3.0), 'stop_buffer': (2, 8), 'max_stop_dist': (20, 40), 'min_room_r': (1.8, 2.2), 'first_target_r': (1.2, 1.6), 'first_close_frac': (0.35, 0.65), 'base_size_frac': (0.5, 1.0)}

PIP_SIZE = 0.0001


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Candle:
    close_time: np.datetime64
    opening: Price
    high: Price
    low: Price
    closing: Price


@dataclass(frozen=True)
class Swing:
    close_time: np.datetime64
    price: Price
    left: Price
    right: Price


@dataclass(frozen=True)
class Zone:
    low: Price
    high: Price


@dataclass(frozen=True)
class Opportunity:
    trend: int
    history: Zone
    endpoint: Zone
    evidence: dict


@dataclass(frozen=True)
class Signal:
    stop: Price
    evidence: dict


def price(ctx, raw):
    # [D2] 保留原值作計算，取整值用於比較。缺價用 NaN 使該比較不成立。
    raw = float(raw)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else float("nan"))


def midpoint(frame, bid_key, ask_key, rows):
    # [D2]
    bid = frame[bid_key].to_numpy(dtype=float, na_value=np.nan)[rows]
    ask = frame[ask_key].to_numpy(dtype=float, na_value=np.nan)[rows]
    return (bid + ask) / 2


def candles(ctx, frame, times, rows):
    opening = midpoint(frame, "bid_open", "ask_open", rows)
    high = midpoint(frame, "bid_high", "ask_high", rows)
    low = midpoint(frame, "bid_low", "ask_low", rows)
    closing = midpoint(frame, "bid_close", "ask_close", rows)
    return [Candle(t, price(ctx, op), price(ctx, hi), price(ctx, lo), price(ctx, cl))
            for t, op, hi, lo, cl in zip(times[rows], opening, high, low, closing)]


def add_prices(snapshot, **values):
    for key, value in values.items():
        if isfinite(value.rounded):
            snapshot[key] = value.raw
            snapshot[f"{key}_r"] = value.rounded


def add_swing(snapshot, key, swing):
    snapshot[f"{key}_time"] = str(swing.close_time)
    add_prices(snapshot, **{key: swing.price, f"{key}_left": swing.left,
                            f"{key}_right": swing.right})


def add_ohlc(snapshot, candle, suffix=""):
    add_prices(snapshot, **{f"mid_open{suffix}": candle.opening,
                            f"mid_high{suffix}": candle.high,
                            f"mid_low{suffix}": candle.low,
                            f"mid_close{suffix}": candle.closing})


def confirm_swing(close_time, values, span, is_high):
    # [D3] 兩側各 span 根，兩側全部有同欄位價格才確認。
    if not all(isfinite(value.rounded) for value in values):
        return None
    extreme = max if is_high else min
    left = extreme(values[:span], key=lambda value: value.raw)
    right = extreme(values[span + 1:], key=lambda value: value.raw)
    center = values[span]
    if is_high and center.rounded > max(left.rounded, right.rounded):
        return Swing(close_time, center, left, right)
    if not is_high and center.rounded < min(left.rounded, right.rounded):
        return Swing(close_time, center, left, right)
    return None


def swing_zone(candle, is_high):
    # [D5] 實體端點使用原值。任一區間邊界所需的價格缺失就無法建區。
    edge = candle.high if is_high else candle.low
    if not all(isfinite(value.rounded) for value in (candle.opening, candle.closing, edge)):
        return None
    if is_high:
        return Zone(max(candle.opening, candle.closing, key=lambda value: value.raw), edge)
    return Zone(edge, min(candle.opening, candle.closing, key=lambda value: value.raw))


def intersects(candle, zone):
    # [D2] [D5] [D6] [D7]
    return candle.low.rounded <= zone.high.rounded and candle.high.rounded >= zone.low.rounded


def wick_lengths(ctx, candle, ratio):
    # [D7] 各影線、實體和門檻皆由原值算出。
    opening, closing = candle.opening, candle.closing
    if not all(isfinite(value.rounded) for value in (opening, closing, candle.high, candle.low)):
        return None
    body = abs(opening.raw - closing.raw)
    lower = min(opening.raw, closing.raw) - candle.low.raw
    upper = candle.high.raw - max(opening.raw, closing.raw)
    return price(ctx, body), price(ctx, lower), price(ctx, upper), price(ctx, ratio * body)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = values[name]
            if name not in RANGES:
                if type(value) is not type(default) or value != default:
                    raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if type(default) is bool:
                allowed_types = (bool,)
            elif type(lower) is int and type(upper) is int:
                allowed_types = (int,)
            else:
                allowed_types = (int, float)
            if type(value) not in allowed_types:
                raise ValueError(f"{name} 的參數型別不符，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper}，收到 {value!r}")
            if allowed_types == (int, float):
                values[name] = float(value)

        self.params = values
        self.last_decision = None
        self.last_daily_close = None
        self.daily_index = -1
        self.daily_candles = {}
        self.daily_highs = []
        self.daily_lows = []
        self.daily_trend = 0
        self.trend_swings = ()
        self.opportunity = None
        self.touch_time = None
        self.touch_evidence = {}
        self.h4_swings = {"long": [], "short": []}
        self.necklines = {"long": None, "short": None}
        self.pending_signal = None
        self.partial_entry_time = None

    def replace_opportunity(self, opportunity):
        # [D6] [E3] [X3]
        self.opportunity = opportunity
        self.touch_time = None
        self.touch_evidence = {}
        self.h4_swings["long"].clear()
        self.h4_swings["short"].clear()
        self.necklines["long"] = None
        self.necklines["short"] = None
        self.pending_signal = None

    def mark_touch(self, h4_time, candle, timeframe):
        # [D6] 即使由 D1 觸區，D8 的起算點仍是處理它的 H4。
        self.touch_time = h4_time
        self.touch_evidence = {"touch_time": str(h4_time), "touch_bar_time": str(candle.close_time),
                               "touch_timeframe": timeframe}
        add_prices(self.touch_evidence, touch_high=candle.high, touch_low=candle.low)

    def find_history(self, trend, reference, start, current, previous):
        # [D1] [D5] 所有擺點來自 D4 已篩選的中心窗和確認截止時點。
        rising = trend == 1
        same_side = self.daily_highs if rising else self.daily_lows
        other_side = self.daily_lows if rising else self.daily_highs
        endpoint = swing_zone(self.daily_candles[reference], rising)
        opposite = sorted((swing for index, swing in other_side if index < start),
                          key=lambda swing: swing.price.rounded)
        if endpoint is None or not opposite:
            return None
        opposite_prices = np.array([swing.price.rounded for swing in opposite])

        # 依低點排序後，查詢每個候選上沿以下的區間，取其最高上沿。
        # 這樣每個候選只需一次二分查詢，日線間的跳空仍保留。
        segment = sorted((self.daily_candles[i] for i in range(start, self.daily_index)
                          if isfinite(self.daily_candles[i].low.rounded)
                          and isfinite(self.daily_candles[i].high.rounded)),
                         key=lambda candle: candle.low.rounded)
        segment_lows = np.array([candle.low.rounded for candle in segment])
        highest_through = []
        for candle in segment:
            if highest_through and highest_through[-1].high.rounded >= candle.high.rounded:
                highest_through.append(highest_through[-1])
            else:
                highest_through.append(candle)

        candidates = []
        for index, swing in same_side:
            if index >= start:
                break
            zone = swing_zone(self.daily_candles[index], rising)
            if zone is not None:
                near = zone.low.rounded if rising else -zone.high.rounded
                candidates.append((near, -index, zone, swing))
        candidates.sort(key=lambda item: (item[0], item[1]))

        for _, _, zone, swing in candidates:
            if rising and zone.low.rounded <= endpoint.high.rounded:
                continue
            if not rising and zone.high.rounded >= endpoint.low.rounded:
                continue
            witness_index = opposite_prices.searchsorted(zone.low.rounded)
            if witness_index == len(opposite) or opposite_prices[witness_index] > zone.high.rounded:
                continue
            segment_index = segment_lows.searchsorted(zone.high.rounded, side="right") - 1
            if segment_index >= 0 and highest_through[segment_index].high.rounded >= zone.low.rounded:
                continue
            evidence = {"breakout_time": str(current.close_time),
                        "breakout_reference_time": str(self.daily_candles[reference].close_time),
                        "leg_start_time": str(self.daily_candles[start].close_time)}
            add_prices(evidence, daily_close=current.closing, daily_close_prev=previous.closing,
                       daily_high=current.high, daily_low=current.low,
                       daily_high_prev=previous.high, daily_low_prev=previous.low,
                       history_low=zone.low, history_high=zone.high,
                       endpoint_low=endpoint.low, endpoint_high=endpoint.high)
            for name, item in self.trend_swings:
                add_swing(evidence, f"breakout_{name}", item)
            add_swing(evidence, "history_swing", swing)
            add_swing(evidence, "history_opposite_test", opposite[witness_index])
            if segment_index >= 0:
                add_prices(evidence, leg_highest_tested_high=highest_through[segment_index].high)
            if segment_index + 1 < len(segment):
                add_prices(evidence, leg_next_low=segment[segment_index + 1].low)
            return Opportunity(trend, zone, endpoint, evidence)
        return None

    def decide_daily(self, current, h4_time):
        # [D4] 使用截至前一根已確認的擺點，之後才確認當前 D1 帶來的擺點。
        self.daily_trend = 0
        self.trend_swings = ()
        if len(self.daily_highs) < 2 or len(self.daily_lows) < 2:
            return
        (_, high_prev), (high_index, high) = self.daily_highs[-2:]
        (_, low_prev), (low_index, low) = self.daily_lows[-2:]
        self.trend_swings = (("high", high), ("high_prev", high_prev),
                             ("low", low), ("low_prev", low_prev))
        previous = self.daily_candles[self.daily_index - 1]
        if high.price.rounded > high_prev.price.rounded and low.price.rounded > low_prev.price.rounded:
            self.daily_trend = 1
            if not previous.closing.rounded <= high.price.rounded < current.closing.rounded:
                return
            reference, start = high_index, low_index
        elif high.price.rounded < high_prev.price.rounded and low.price.rounded < low_prev.price.rounded:
            self.daily_trend = -1
            if not previous.closing.rounded >= low.price.rounded > current.closing.rounded:
                return
            reference, start = low_index, high_index
        else:
            return

        opportunity = self.find_history(self.daily_trend, reference, start, current, previous)
        self.replace_opportunity(opportunity)  # [D6] 無候選時同樣取代舊機會。
        if opportunity is not None and intersects(current, opportunity.history):
            self.mark_touch(h4_time, current, "D1")  # [D6]

    def advance_daily(self, ctx, boundary, h4_time):
        # [D4] [D6] 第二根用於判斷有沒有多根新收盤 D1，平常沿用已記下的窗口。
        recent_count = 1 if self.last_daily_close is None else 2
        frame = ctx.bars("D1", recent_count)
        if not len(frame):
            return
        times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
        if not times[-1] > boundary:
            return

        span = self.params["swing_span"]
        lookback = self.params["daily_lookback"]
        if self.last_daily_close is None:
            # 首輪載入歷史作擺點和候選窗資料，D6 的時段限制仍照下方判定。
            frame = ctx.bars("D1", lookback + span + 1)
            times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
            start = 0
        else:
            if len(times) > 1 and times[-2] > self.last_daily_close:
                frame = ctx.bars("D1", lookback + span + 1)
                times = frame["close_time"].to_numpy(dtype="datetime64[ns]")
            start = times.searchsorted(self.last_daily_close, side="right")
        for candle in candles(ctx, frame, times, slice(start, None)):
            self.daily_index += 1
            index = self.daily_index
            self.daily_candles[index] = candle
            self.daily_candles.pop(index - lookback - span - 1, None)
            for swings in (self.daily_highs, self.daily_lows):
                while swings and swings[0][0] < index - lookback:
                    swings.pop(0)  # [D4] 窗首恰好相等仍保留。
            if candle.close_time > boundary:
                self.decide_daily(candle, h4_time)
            if index >= 2 * span:
                center = index - span
                window = [self.daily_candles[i] for i in range(center - span, index + 1)]
                for swings, is_high in ((self.daily_highs, True), (self.daily_lows, False)):
                    values = [bar.high if is_high else bar.low for bar in window]
                    item = confirm_swing(window[span].close_time, values, span, is_high)
                    if item is not None:
                        swings.append((center, item))
            self.last_daily_close = candle.close_time

    def update_touch(self, candle):
        # [D6] 觸區根本身也要先通過失效判定。
        opportunity = self.opportunity
        if self.touch_time is None and intersects(candle, opportunity.history):
            self.mark_touch(candle.close_time, candle, "H4")
        close_r = candle.closing.rounded
        if opportunity.trend == 1:
            beyond_history = close_r > opportunity.history.high.rounded
            at_endpoint = close_r <= opportunity.endpoint.high.rounded
        else:
            beyond_history = close_r < opportunity.history.low.rounded
            at_endpoint = close_r >= opportunity.endpoint.low.rounded
        if beyond_history or (self.touch_time is not None and at_endpoint):
            self.replace_opportunity(None)

    def update_h4_swings(self, ctx, frame, times):
        # [D3] [D8] 只檢查這次剛有足夠右側確認根的 H4 中心。
        span = self.params["swing_span"]
        width = 2 * span + 1
        if len(times) < width or times[-1 - span] < self.touch_time:
            return
        center = times[-1 - span]
        confirm_rows = slice(-width, None)
        first_center = times[max(0, len(times) - self.params["signal_lookback"])]
        for direction, is_high, bid_key, ask_key, neck_bid, neck_ask in (
            ("long", False, "bid_low", "ask_low", "bid_high", "ask_high"),
            ("short", True, "bid_high", "ask_high", "bid_low", "ask_low"),
        ):
            values = [price(ctx, value) for value in midpoint(frame, bid_key, ask_key, confirm_rows)]
            item = confirm_swing(center, values, span, is_high)
            if item is None or item.close_time < first_center:
                continue
            swings = self.h4_swings[direction]
            swings.append(item)
            self.necklines[direction] = None
            if len(swings) < 2:
                continue
            self.h4_swings[direction] = swings[-2:]
            older, newer = self.h4_swings[direction]
            if older.close_time < first_center:
                continue
            start = times.searchsorted(older.close_time, side="right")
            end = times.searchsorted(newer.close_time)
            between = midpoint(frame, neck_bid, neck_ask, slice(start, end))
            if len(between) and np.isfinite(between).all():
                extreme = np.min(between) if is_high else np.max(between)
                self.necklines[direction] = price(ctx, extreme)

    def wick_signal(self, ctx, direction, current, snapshot):
        # [D7]
        lengths = wick_lengths(ctx, current, self.params["wick_body_ratio"])
        if lengths is None:
            return False
        body, lower, upper, limit = lengths
        add_prices(snapshot, wick_lower=lower, wick_upper=upper, wick_min_length=limit, wick_body=body)
        if not intersects(current, self.opportunity.history):
            return False
        opening, closing = current.opening.rounded, current.closing.rounded
        if direction == "long":
            return closing > opening and lower.rounded >= limit.rounded and lower.rounded > upper.rounded
        return closing < opening and upper.rounded >= limit.rounded and upper.rounded > lower.rounded

    def double_signal(self, direction, times, current, previous, snapshot):
        # [D8] 必須是窗內最近兩個，區外擺點不可跳過。
        neckline = self.necklines[direction]
        if neckline is None or previous is None:
            return ()
        older, newer = self.h4_swings[direction]
        first_center = times[max(0, len(times) - self.params["signal_lookback"])]
        if older.close_time < first_center:
            return ()
        add_swing(snapshot, "double_older", older)
        add_swing(snapshot, "double_newer", newer)
        add_prices(snapshot, neckline=neckline, neckline_prev=neckline)
        zone = self.opportunity.history
        points = (older.price, newer.price)
        if not all(zone.low.rounded <= value.rounded <= zone.high.rounded for value in points):
            return ()
        if direction == "long":
            if (neckline.rounded > max(value.rounded for value in points)
                    and previous.closing.rounded <= neckline.rounded < current.closing.rounded):
                return points
        elif (neckline.rounded < min(value.rounded for value in points)
              and previous.closing.rounded >= neckline.rounded > current.closing.rounded):
            return points
        return ()

    def reversal_signal(self, ctx, direction, times, current, previous):
        evidence = {"signal_time": str(current.close_time)}
        wick = self.wick_signal(ctx, direction, current, evidence)
        points = self.double_signal(direction, times, current, previous, evidence)
        if not (wick or points):
            return None
        evidence.update(wick_signal=wick, double_signal=bool(points))
        if previous is not None and "wick_body" in evidence:
            previous_lengths = wick_lengths(ctx, previous, self.params["wick_body_ratio"])
            if previous_lengths is not None:
                body, lower, upper, limit = previous_lengths
                add_prices(evidence, wick_body_prev=body, wick_lower_prev=lower,
                           wick_upper_prev=upper, wick_min_length_prev=limit)

        # [S2] 雙形態同時成立時也只用同一止損，合併信號根、擺點及區間。
        zone = self.opportunity.history
        buffer = self.params["stop_buffer"] * PIP_SIZE
        extreme_on_signal = current.low if direction == "long" else current.high
        if not isfinite(extreme_on_signal.rounded):
            return Signal(price(ctx, float("nan")), evidence)
        if direction == "long":
            stop = min(value.raw for value in (current.low, zone.low, *points)) - buffer
        else:
            stop = max(value.raw for value in (current.high, zone.high, *points)) + buffer
        return Signal(price(ctx, stop), evidence)

    def decision_snapshot(self, current, previous):
        snapshot = {**self.opportunity.evidence, **self.touch_evidence}
        add_ohlc(snapshot, current)
        if previous is not None:
            add_ohlc(snapshot, previous, "_prev")
        return snapshot

    def entry_check(self, ctx, frame, direction, signal, snapshot):
        # [F1] [F2] [S1] [X6] 終點取回調方向先抵達的邊界。
        opportunity = self.opportunity
        if direction == "long":
            quote_key = "ask_close"
            target = opportunity.endpoint.low
            boundary = opportunity.history.high
        else:
            quote_key = "bid_close"
            target = opportunity.endpoint.high
            boundary = opportunity.history.low
        quotes = frame[quote_key].to_numpy(dtype=float, na_value=np.nan)
        reference = price(ctx, quotes[-1])
        if len(quotes) > 1:
            add_prices(snapshot, entry_reference_prev=price(ctx, quotes[-2]))
        add_prices(snapshot, entry_reference=reference, initial_stop=signal.stop, final_target=target)
        if not isfinite(reference.rounded) or not isfinite(signal.stop.rounded):
            return None
        if direction == "long":
            within_room = reference.rounded < target.rounded
            room = price(ctx, target.raw - max(reference.raw, boundary.raw))
            risk = price(ctx, reference.raw - signal.stop.raw)
        else:
            within_room = reference.rounded > target.rounded
            room = price(ctx, min(reference.raw, boundary.raw) - target.raw)
            risk = price(ctx, signal.stop.raw - reference.raw)
        max_risk = price(ctx, self.params["max_stop_dist"] * PIP_SIZE)
        min_room = price(ctx, self.params["min_room_r"] * risk.raw)
        zero = price(ctx, 0)
        add_prices(snapshot, room=room, reference_risk=risk, max_risk=max_risk,
                   min_room=min_room, distance_floor=zero)
        if (within_room and room.rounded > zero.rounded and zero.rounded < risk.rounded <= max_risk.rounded
                and room.rounded >= min_room.rounded):
            return target.raw
        return None

    def partial_exit(self, ctx, frame, position):
        # [X1] [X4] 以實際成交價計算。發出後即記為已嘗試，含被拒情況。
        if position is None or position.entry_time == self.partial_entry_time:
            return None
        is_long = position.direction == "long"
        quotes = frame["bid_close" if is_long else "ask_close"].to_numpy(dtype=float, na_value=np.nan)
        risk = abs(position.entry_price - position.stop)
        distance = self.params["first_target_r"] * risk
        target = price(ctx, position.entry_price + distance if is_long else position.entry_price - distance)
        quote = price(ctx, quotes[-1])
        reached = quote.rounded >= target.rounded if is_long else quote.rounded <= target.rounded
        if not reached:
            return None
        self.partial_entry_time = position.entry_time
        snapshot = {}
        add_prices(snapshot, exit_quote=quote, first_target=target, first_target_prev=target,
                   entry_fill=price(ctx, position.entry_price), initial_stop=price(ctx, position.stop),
                   initial_risk=price(ctx, risk))
        if len(quotes) > 1:
            add_prices(snapshot, exit_quote_prev=price(ctx, quotes[-2]))
        return Close("第一目標分批平倉", indicators=snapshot, fraction=self.params["first_close_frac"])

    def on_bar(self, ctx):
        # [D1] [D6] 日線先更新，H4 再處理觸區、失效與訊號。
        # [D8] 當次新觸區時，窗內尚無已確認且不早於觸區的中心根。
        h4_need = 2
        if self.touch_time is not None:
            h4_need = self.params["signal_lookback"] + self.params["swing_span"]
        h4 = ctx.bars("H4", h4_need)
        if not len(h4):
            return None
        times = h4["close_time"].to_numpy(dtype="datetime64[ns]")
        boundary = self.last_decision
        if boundary is None:
            boundary = h4["open_time"].to_numpy(dtype="datetime64[ns]")[-1]
        self.advance_daily(ctx, boundary, times[-1])
        self.last_decision = ctx.now.to_datetime64()

        position = ctx.position
        if self.opportunity is not None:
            recent = candles(ctx, h4, times, slice(-2, None))
            current = recent[-1]
            previous = recent[-2] if len(recent) > 1 else None
            self.update_touch(current)
        if self.opportunity is None or self.touch_time is None:
            return self.partial_exit(ctx, h4, position)

        if self.touch_time < current.close_time:
            self.update_h4_swings(ctx, h4, times)
        opportunity = self.opportunity
        entry_direction = "short" if opportunity.trend == 1 else "long"  # [E1] [E2]

        # [X2] 平倉用當前 D4 趨勢與當前形態，優先於分批和開倉。
        trend_direction = {1: "long", -1: "short"}.get(self.daily_trend)
        if position is not None and position.direction == trend_direction:
            reversal = "short" if trend_direction == "long" else "long"
            signal = self.reversal_signal(ctx, reversal, times, current, previous)
            if signal is not None:
                snapshot = self.decision_snapshot(current, previous)
                snapshot.update(signal.evidence)
                for name, swing in self.trend_swings:
                    add_swing(snapshot, f"current_daily_{name}", swing)
                target = self.entry_check(ctx, h4, reversal, signal, snapshot)
                # [X3] 保留供下一次判定重查，風險或空間不合格即用完。
                if target is not None and self.pending_signal is None:
                    self.pending_signal = (reversal, signal, snapshot.copy())
                else:
                    self.replace_opportunity(None)
                return Close("反向形態平順勢倉", indicators=snapshot)

        # [X3] 延後訊號只活到緊接的一次判定，沿用原止損和區間。
        pending = self.pending_signal
        if position is None and ctx.order is None:  # [E3]
            if pending is None:
                signal = self.reversal_signal(ctx, entry_direction, times, current, previous)
            else:
                original_direction, original_signal, original_snapshot = pending
                signal = original_signal if original_direction == entry_direction else None  # [E1] [E2]
            if signal is not None:
                snapshot = self.decision_snapshot(current, previous)
                if pending is None:
                    snapshot.update(signal.evidence)
                else:
                    snapshot.update({f"original_{name}": value for name, value in original_snapshot.items()})
                target = self.entry_check(ctx, h4, entry_direction, signal, snapshot)
                if target is not None:
                    self.replace_opportunity(None)
                    return Open(entry_direction, stop=signal.stop.raw, target=target,
                                indicators=snapshot, size_factor=self.params["base_size_frac"])  # [S2] [X5] [X6] [P1]
        if pending is not None:
            self.replace_opportunity(None)  # [X3]
        return self.partial_exit(ctx, h4, position)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
