"""支撐阻力與趨勢線共振回撤策略。"""

from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import sma


DEFAULTS = {
    "structure_side": 7,
    "counter_side": 2,
    "swing_window": 120,
    "ma_period": 60,
    "min_factors": 2,
    "zone_distance": 5,
    "stop_pad": 1,
    "size_ratio": 1.0,
}
RANGES = {'structure_side': (4, 7), 'counter_side': (1, 3), 'swing_window': (96, 144), 'ma_period': (40, 60), 'zone_distance': (3, 8), 'stop_pad': (1, 3), 'size_ratio': (0.75, 1.0)}

# [D6] [S3] EURUSD 的點值是規則單指定的價格單位。
POINT = float("0.0001")


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


@dataclass(frozen=True)
class Swing:
    index: int
    price: Price
    neighbor: Price


@dataclass(frozen=True)
class Zone:
    direction: str
    origin: Swing
    lower: Price
    upper: Price
    indicators: dict


def priced(value, round_price):
    raw = float(value)
    return Price(raw, round_price(raw))


def record_price(snapshot, name, price):
    snapshot[name] = price.raw
    snapshot[f"{name}_r"] = price.rounded


def record_swing(snapshot, name, swing):
    record_price(snapshot, name, swing.price)
    record_price(snapshot, f"{name}_neighbor", swing.neighbor)
    snapshot[f"{name}_index"] = swing.index


def line_at(first, last, index):
    slope = (last.price.raw - first.price.raw) / (last.index - first.index)
    return last.price.raw + slope * (index - last.index)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            expected = DEFAULTS[name]
            if isinstance(expected, bool):
                valid_type = isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)

            if name not in RANGES:
                if not valid_type or value != expected:
                    raise ValueError(f"{name} 固定為 {expected}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int):
                valid_type = valid_type and isinstance(value, int)
            if not valid_type:
                raise ValueError(f"{name} 的型別不符，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 須介於 {lower} 和 {upper} 之間，收到 {value!r}")
            self.params[name] = value

        self.lookback = max(
            self.params["swing_window"] + max(self.params["structure_side"], self.params["counter_side"]),
            self.params["ma_period"] + 1,
        )
        self.last_close_time = None
        self.bar_index = -1
        self.structure_highs = []
        self.structure_lows = []
        self.counter_highs = []
        self.counter_lows = []
        self.waiting_zone = None

    def update_swings(self, times, highs, lows, round_price):
        # [D2] 首次用可見窗口建立擺點，其後只由新收盤根確認新擺點。
        start = 0
        if self.last_close_time is not None:
            start = int(times.searchsorted(self.last_close_time, side="right"))
        first_index = self.bar_index + 1 - start
        self.bar_index = first_index + len(times) - 1
        self.last_close_time = times[-1]
        oldest = self.bar_index - self.params["swing_window"] + 1

        for side, swing_highs, swing_lows in (
            (self.params["structure_side"], self.structure_highs, self.structure_lows),
            (self.params["counter_side"], self.counter_highs, self.counter_lows),
        ):
            confirm_from = max(start, 2 * side, oldest - first_index + side)
            if confirm_from < len(times):
                offset = confirm_from - 2 * side
                first_candidate = first_index + confirm_from - side
                self.confirm_swings(highs[offset:], side, first_candidate, swing_highs, round_price, True)
                self.confirm_swings(lows[offset:], side, first_candidate, swing_lows, round_price, False)
            for swings in (swing_highs, swing_lows):
                expired = 0
                while expired < len(swings) and swings[expired].index < oldest:
                    expired += 1
                del swings[:expired]

    def confirm_swings(self, values, side, first_candidate, swings, round_price, is_high):
        # [D2] 取整具單調性，候選價只需同兩側窗口合計的極值比較。
        windows = np.lib.stride_tricks.sliding_window_view(values, 2 * side + 1)
        extreme = np.max if is_high else np.min
        combine = np.maximum if is_high else np.minimum
        bounds = combine(extreme(windows[:, :side], axis=1), extreme(windows[:, side + 1:], axis=1))
        centers = windows[:, side]
        for offset in np.flatnonzero(np.isfinite(centers) & np.isfinite(bounds)):
            center = priced(centers[offset], round_price)
            bound = priced(bounds[offset], round_price)
            confirmed = center.rounded > bound.rounded if is_high else center.rounded < bound.rounded
            if confirmed:
                swings.append(Swing(first_candidate + int(offset), center, bound))

    def trend(self):
        # [F1] [F2] 方向要求結構高、低點同時抬高或同時下移。
        if len(self.structure_highs) < 2 or len(self.structure_lows) < 2:
            return None
        old_high, new_high = (point.price.rounded for point in self.structure_highs[-2:])
        old_low, new_low = (point.price.rounded for point in self.structure_lows[-2:])
        if new_high > old_high and new_low > old_low:
            return "long"
        if new_high < old_high and new_low < old_low:
            return "short"
        return None

    def find_zone(self, direction, origin, closes, current, previous, round_price):
        is_long = direction == "long"
        # [D4] 主線用順勢兩個結構擺點，均線只用截至前一根的收盤。
        anchors = self.structure_lows if is_long else self.structure_highs
        main_line = priced(line_at(anchors[-2], anchors[-1], self.bar_index), round_price)
        ma_period = self.params["ma_period"]
        average = priced(sma(closes[-ma_period - 1:-1], ma_period)[-1], round_price)

        # [D5] 水平位須在前一根收盤時已確認，前收須已越過該位。
        swings = self.structure_highs if is_long else self.structure_lows
        previous_close = previous["close"].rounded
        known = [point for point in swings if point.index + self.params["structure_side"] < self.bar_index]
        if is_long:
            levels = [point for point in known if previous_close > point.price.rounded]
        else:
            levels = [point for point in known if previous_close < point.price.rounded]

        # [D3] [D6] 每類最多一項，並列舉含水平位及不含水平位的組合。
        combinations = [(True, True, None)]
        for level in levels:
            combinations.extend(((True, False, level), (False, True, level), (True, True, level)))

        distance = self.params["zone_distance"] * POINT
        half_distance = distance / 2
        winner = None
        best_rank = None
        tests = []
        for use_line, use_average, level in combinations:
            factors = []
            if use_line:
                factors.append(main_line)
            if use_average:
                factors.append(average)
            if level is not None:
                factors.append(level.price)
            if len(factors) < self.params["min_factors"]:
                continue

            lowest = min(price.raw for price in factors)
            highest = max(factors, key=lambda price: price.raw)
            limit = priced(lowest + distance, round_price)
            if highest.rounded > limit.rounded:
                tests.append((use_line, use_average, level, highest, limit, None, None))
                continue

            lower = priced(lowest - half_distance, round_price)
            upper = priced(highest.raw + half_distance, round_price)
            tests.append((use_line, use_average, level, highest, limit, lower, upper))
            if current["high"].rounded < lower.rounded or current["low"].rounded > upper.rounded:
                continue
            if is_long and previous_close <= upper.rounded:
                continue
            if not is_long and previous_close >= lower.rounded:
                continue

            rank = (
                len(factors),
                upper.rounded if is_long else -lower.rounded,
                level is not None,
                use_line,
                level.index if level is not None else -1,
            )
            if best_rank is None or rank > best_rank:
                best_rank = rank
                winner = (len(tests) - 1, lower, upper)

        if winner is None:
            return None
        chosen, lower, upper = winner
        snapshot = {"zone_touch_index": self.bar_index, "zone_candidate": chosen}
        record_price(snapshot, "zone_main_line", main_line)
        record_price(snapshot, "zone_sma_prev", average)
        record_price(snapshot, "zone_touch_high", current["high"])
        record_price(snapshot, "zone_touch_low", current["low"])
        record_price(snapshot, "zone_touch_close", current["close"])
        record_price(snapshot, "zone_touch_close_prev", previous["close"])
        record_swing(snapshot, "zone_main_anchor_prev", anchors[-2])
        record_swing(snapshot, "zone_main_anchor", anchors[-1])
        for point in known:
            record_price(snapshot, f"zone_level_{point.index}", point.price)
        for index, (use_line, use_average, level, highest, limit, edge_low, edge_high) in enumerate(tests):
            label = f"zone_option_{index}"
            snapshot[f"{label}_main"] = use_line
            snapshot[f"{label}_ma"] = use_average
            if level is not None:
                snapshot[f"{label}_level_index"] = level.index
            record_price(snapshot, f"{label}_highest", highest)
            record_price(snapshot, f"{label}_limit", limit)
            if edge_low is not None:
                record_price(snapshot, f"{label}_lower", edge_low)
                record_price(snapshot, f"{label}_upper", edge_high)
        return Zone(direction, origin, lower, upper, snapshot)

    def engulfing(self, zone, current, previous):
        # [E1] [E5] 反包至少一端嚴格超出，並須在當前根觸區。
        if current["high"].rounded < zone.lower.rounded or current["low"].rounded > zone.upper.rounded:
            return False
        now_open, now_close = current["open_px"].rounded, current["close"].rounded
        prev_open, prev_close = previous["open_px"].rounded, previous["close"].rounded
        if zone.direction == "long":
            return (
                prev_close < prev_open
                and now_close > now_open
                and now_open <= prev_close
                and now_close >= prev_open
                and (now_open < prev_close or now_close > prev_open)
            )
        return (
            prev_close > prev_open
            and now_close < now_open
            and now_open >= prev_close
            and now_close <= prev_open
            and (now_open > prev_close or now_close < prev_open)
        )

    def counter_break(self, zone, current, round_price):
        # [E2] [E6] 用回撤起點以來已確認的反向線檢查當前實體。
        is_long = zone.direction == "long"
        swings = self.counter_highs if is_long else self.counter_lows
        if len(swings) < 2:
            return False, (), None
        first, last = swings[-2:]
        if first.index < zone.origin.index:
            return False, (first, last), None
        before, after = first.price.rounded, last.price.rounded
        if (is_long and after >= before) or (not is_long and after <= before):
            return False, (first, last), None
        value = priced(line_at(first, last, self.bar_index), round_price)
        now_open, now_close = current["open_px"].rounded, current["close"].rounded
        crossed = now_open <= value.rounded < now_close if is_long else now_open >= value.rounded > now_close
        return crossed, (first, last), value

    def initial_stop(self, zone, current, engulfed, round_price):
        # [S1] [S2] [S3] 以區界及反轉結構的原價計算外側止損。
        is_long = zone.direction == "long"
        edge = zone.lower if is_long else zone.upper
        reference_swing = None
        if engulfed:
            reference = current["low"] if is_long else current["high"]
        else:
            swings = self.counter_lows if is_long else self.counter_highs
            if swings and swings[-1].index > zone.origin.index:
                reference_swing = swings[-1]
            reference = reference_swing.price if reference_swing is not None else edge
        pad = self.params["stop_pad"] * POINT
        stop = min(edge.raw, reference.raw) - pad if is_long else max(edge.raw, reference.raw) + pad
        return priced(stop, round_price), reference, reference_swing

    def initial_target(self, direction, current):
        # [X1] [X2] [X3] 先按取整價選最近水平位，同價時取最新擺點。
        if direction == "long":
            ask = current["ask_close"].rounded
            eligible = (point for point in self.structure_highs if point.price.rounded > ask)
            return min(eligible, key=lambda point: (point.price.rounded, -point.index), default=None)
        bid = current["bid_close"].rounded
        eligible = (point for point in self.structure_lows if point.price.rounded < bid)
        return min(eligible, key=lambda point: (-point.price.rounded, -point.index), default=None)

    def on_bar(self, ctx):
        # [D1] 固定以 EURUSD 的已收盤 H1 判定。
        if ctx.timeframe != "H1" or ctx.symbol != "EURUSD":
            return None
        bars = ctx.bars("H1", self.lookback)
        if len(bars) < self.lookback:
            self.waiting_zone = None
            return None

        highs = (
            bars["bid_high"].to_numpy(dtype=float, na_value=np.nan)
            + bars["ask_high"].to_numpy(dtype=float, na_value=np.nan)
        ) / 2
        lows = (
            bars["bid_low"].to_numpy(dtype=float, na_value=np.nan)
            + bars["ask_low"].to_numpy(dtype=float, na_value=np.nan)
        ) / 2
        times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        round_price = ctx.round_price
        self.update_swings(times, highs, lows, round_price)

        # [E4] [S3] [X3] 持倉時只保留引擎管理的初始止損和固定止盈。
        if ctx.position is not None:
            self.waiting_zone = None
            return None

        # [D1] 開價用最近兩根，收價用均線窗口及訊號根，高低價用擺點窗口。
        mid_opens = (
            bars["bid_open"].to_numpy(dtype=float, na_value=np.nan)[-2:]
            + bars["ask_open"].to_numpy(dtype=float, na_value=np.nan)[-2:]
        ) / 2
        close_count = self.params["ma_period"] + 1
        bids = bars["bid_close"].to_numpy(dtype=float, na_value=np.nan)[-close_count:]
        asks = bars["ask_close"].to_numpy(dtype=float, na_value=np.nan)[-close_count:]
        closes = (bids + asks) / 2
        if not all(np.isfinite(values).all() for values in (highs, lows, mid_opens, closes)):
            self.waiting_zone = None
            return None

        direction = self.trend()
        if direction is None:
            self.waiting_zone = None  # [F4]
            return None
        is_long = direction == "long"
        origin = self.structure_highs[-1] if is_long else self.structure_lows[-1]
        values = {
            "open_px": mid_opens, "high": highs, "low": lows,
            "close": closes, "bid_close": bids, "ask_close": asks,
        }
        current = {name: priced(series[-1], round_price) for name, series in values.items()}
        previous = {name: priced(series[-2], round_price) for name, series in values.items()}

        # [E4] 接觸根開始檢查確認，並固定本次回撤的區界與起點。
        zone = self.waiting_zone
        if zone is None:
            zone = self.find_zone(direction, origin, closes, current, previous, round_price)
            if zone is None:
                return None
            self.waiting_zone = zone

        # [F3] [F4] 方向、起點或收盤的區界條件失效時，本根停止判定。
        if zone.direction != direction or zone.origin.index != origin.index:
            self.waiting_zone = None
            return None
        close_r = current["close"].rounded
        if (is_long and close_r < zone.lower.rounded) or (not is_long and close_r > zone.upper.rounded):
            self.waiting_zone = None
            return None

        # [E3] 本根反包或反向線突破才可進場。
        engulfed = self.engulfing(zone, current, previous)
        crossed, counter_points, counter_line = self.counter_break(zone, current, round_price)
        if not (engulfed or crossed):
            return None

        stop, stop_reference, stop_swing = self.initial_stop(zone, current, engulfed, round_price)
        target = self.initial_target(direction, current)
        if target is None:
            return None
        if is_long:
            # [E7] 檢查訊號根買價側的止損與賣價側的止盈。
            valid = stop.rounded < current["bid_close"].rounded and target.price.rounded > current["ask_close"].rounded
        else:
            # [E8] 檢查訊號根賣價側的止損與買價側的止盈。
            valid = stop.rounded > current["ask_close"].rounded and target.price.rounded < current["bid_close"].rounded
        if not valid:
            return None

        snapshot = dict(zone.indicators)
        snapshot.update({"signal_index": self.bar_index, "engulfed": engulfed, "counter_crossed": crossed})
        for name in values:
            record_price(snapshot, name, current[name])
            record_price(snapshot, f"{name}_prev", previous[name])
        record_price(snapshot, "zone_lower", zone.lower)
        record_price(snapshot, "zone_upper", zone.upper)
        record_swing(snapshot, "retrace_origin", zone.origin)
        for name, swings in (("structure_high", self.structure_highs), ("structure_low", self.structure_lows)):
            record_swing(snapshot, name, swings[-1])
            record_swing(snapshot, f"{name}_prev", swings[-2])
        if counter_points:
            first, last = counter_points
            record_swing(snapshot, "counter_swing_prev", first)
            record_swing(snapshot, "counter_swing", last)
        if counter_line is not None:
            record_price(snapshot, "counter_line", counter_line)
        record_price(snapshot, "stop", stop)
        record_price(snapshot, "stop_reference", stop_reference)
        if stop_swing is not None:
            record_swing(snapshot, "stop_swing", stop_swing)
        record_swing(snapshot, "target", target)
        target_levels = self.structure_highs if is_long else self.structure_lows
        for point in target_levels:
            record_price(snapshot, f"target_level_{point.index}", point.price)

        self.waiting_zone = None  # [E4]
        # [P1] [P2] 引擎按回測的基礎倉位設定計算手數，再套用 size_ratio。
        return Open(
            direction, stop=stop.raw, target=target.price.raw,
            indicators=snapshot, size_factor=self.params["size_ratio"],
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
