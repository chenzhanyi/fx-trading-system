"""晚間供需區反轉與再測突破掛單。"""

from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import PlaceOrder
from fx.indicators import atr_series, ema


DEFAULTS = {
    "atr_period": 14,
    "impulse_bars": 3,
    "impulse_atr": 2.0,
    "pivot_wing": 2,
    "setup_bars": 18,
    "approach_atr": 1.0,
    "macd_bars": 100,
    "macd_fast": 12,
    "macd_slow": 26,
    "evening_start": 18,
    "evening_end": 22,
    "break_offset": 0.1,
    "stop_atr": 0.5,
    "level_bars": 120,
    "size_fraction": 1.0,
}
RANGES = {'atr_period': (10, 21), 'impulse_bars': (2, 5), 'impulse_atr': (1.5, 3.0), 'pivot_wing': (1, 3), 'setup_bars': (16, 24), 'approach_atr': (0.5, 1.5), 'macd_bars': (90, 140), 'macd_fast': (8, 16), 'macd_slow': (20, 34), 'evening_start': (16, 18), 'evening_end': (21, 23), 'break_offset': (0.1, 1.0), 'stop_atr': (0.25, 1.0), 'level_bars': (80, 160), 'size_fraction': (0.5, 1.0)}

BERLIN = "Europe/Berlin"
POINT_SIZE = float("0.0001")  # [E7] 規則單基本信息的 EURUSD 點值。


@dataclass(frozen=True)
class Price:
    raw: float
    rounded: float


def priced(ctx, value):
    raw = float(value)
    return Price(raw, ctx.round_price(raw) if isfinite(raw) else float("nan"))


def record(snapshot, name, value):
    snapshot[name] = value.raw if isfinite(value.raw) else None
    snapshot[f"{name}_r"] = value.rounded if isfinite(value.rounded) else None


@dataclass(frozen=True)
class Bar:
    index: int
    opened: np.datetime64
    closed: np.datetime64
    opening: Price
    high: Price
    low: Price
    close: Price
    atr: Price


@dataclass(frozen=True)
class Pivot:
    center: Bar
    confirmed: Bar
    kind: str
    value: Price
    wings: tuple


@dataclass
class Zone:
    base: Bar
    impulse: tuple
    lower: Price
    upper: Price
    move: Price
    minimum_move: Price
    first_touch: Bar | None = None
    first_exit: Bar | None = None
    active: bool = True


class Boundaries:
    """Keep zones ordered by one edge so a bar visits only the crossed edges."""

    def __init__(self):
        self.entries = []

    def boundary(self, value, after_equal):
        low, high = 0, len(self.entries)
        while low < high:
            middle = (low + high) // 2
            edge = self.entries[middle][0]
            if edge < value or (after_equal and edge == value):
                low = middle + 1
            else:
                high = middle
        return low

    def add(self, edge, zone):
        self.entries.insert(self.boundary(edge, True), (edge, zone))

    def take_upper(self, edge, inclusive):
        start = self.boundary(edge, after_equal=not inclusive)
        taken = self.entries[start:]
        del self.entries[start:]
        return taken

    def take_lower(self, edge):
        end = self.boundary(edge, after_equal=False)
        taken = self.entries[:end]
        del self.entries[:end]
        return taken


class Zones:
    def __init__(self, demand):
        self.demand = demand
        self.invalidations = Boundaries()
        self.touches = Boundaries()
        self.departures = Boundaries()
        self.untested = {}
        self.tested = {}

    def add(self, zone):
        # [D2] 各種類按基準根開盤時刻識別，重疊區獨立保留。
        outer = zone.lower.rounded if self.demand else -zone.upper.rounded
        inner = zone.upper.rounded if self.demand else -zone.lower.rounded
        self.untested[zone.base.opened] = zone
        self.invalidations.add(outer, zone)
        self.touches.add(inner, zone)

    def advance(self, bar):
        # [D3] 對供給區取負值，使兩種區域都能用同一套邊沿次序。
        extreme = bar.low.rounded if self.demand else -bar.high.rounded
        if not isfinite(extreme):
            return
        for _, zone in self.invalidations.take_upper(extreme, inclusive=False):
            zone.active = False
            self.untested.pop(zone.base.opened, None)
            self.tested.pop(zone.base.opened, None)
        for inner, zone in self.departures.take_lower(extreme):
            if zone.active:
                zone.first_exit = bar
                self.tested[zone.base.opened] = zone
                self.touches.add(inner, zone)
        # [D3] 未失效時，需求區的高已不低於下沿，供給區的低已不高於上沿。
        opposite = bar.high.rounded if self.demand else bar.low.rounded
        if not isfinite(opposite):
            return
        for inner, zone in self.touches.take_upper(extreme, inclusive=True):
            if not zone.active:
                continue
            if zone.first_touch is None:
                zone.first_touch = bar
                self.untested.pop(zone.base.opened)
                self.departures.add(inner, zone)
            else:
                zone.active = False
                self.tested.pop(zone.base.opened)


def record_pivot(snapshot, name, pivot):
    record(snapshot, name, pivot.value)
    snapshot[f"{name}_kind"] = pivot.kind
    snapshot[f"{name}_center"] = str(pivot.center.opened)
    snapshot[f"{name}_confirmed"] = str(pivot.confirmed.closed)
    for neighbor, value in enumerate(pivot.wings, start=1):
        record(snapshot, f"{name}_wing_{neighbor}", value)


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = self.params[name]
            bounds = RANGES.get(name)
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            elif bounds is not None and all(type(bound) is int for bound in bounds):
                valid_type = isinstance(value, int) and not isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not valid_type:
                raise ValueError(f"{name} 的參數型別不正確")
            if bounds is None:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue
            lower, upper = bounds
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須在 {lower} 至 {upper} 之間")
            self.params[name] = value

        p = self.params
        self.lookback = max(
            p["level_bars"] + p["pivot_wing"],
            p["macd_bars"],
            p["setup_bars"] + p["pivot_wing"] + p["impulse_bars"] + p["atr_period"] + 1,
        )
        self.recent_count = max(2 * p["pivot_wing"], p["impulse_bars"]) + 1
        self.last_close_time = None
        self.last_evening = None
        self.bar_index = -1
        self.recent = []
        self.demand = Zones(demand=True)
        self.supply = Zones(demand=False)
        self.pulses = []
        self.highs = []
        self.lows = []
        self.last_level_close = None
        self.previous_distinct_close = None

    def confirm_zone(self, ctx):
        # [D2] 基準根與脈衝方向相反，末根收盤確認。
        p = self.params
        count = p["impulse_bars"]
        if len(self.recent) <= count:
            return
        base = self.recent[-count - 1]
        if not base.atr.rounded > 0:
            return
        impulse = tuple(self.recent[-count:])
        terminal = impulse[-1].close
        minimum_move = priced(ctx, base.atr.raw * p["impulse_atr"])
        if base.close.rounded < base.opening.rounded and all(
            bar.close.rounded > bar.opening.rounded for bar in impulse
        ):
            move = priced(ctx, terminal.raw - base.close.raw)
            if (move.rounded >= minimum_move.rounded and terminal.rounded > base.opening.rounded
                    and all(bar.low.rounded >= base.low.rounded for bar in impulse)):
                self.demand.add(Zone(base, impulse, base.low, base.opening, move, minimum_move))
                self.pulses.append((impulse[-1], "up"))
        elif base.close.rounded > base.opening.rounded and all(
            bar.close.rounded < bar.opening.rounded for bar in impulse
        ):
            move = priced(ctx, base.close.raw - terminal.raw)
            if (move.rounded >= minimum_move.rounded and terminal.rounded < base.opening.rounded
                    and all(bar.high.rounded <= base.high.rounded for bar in impulse)):
                self.supply.add(Zone(base, impulse, base.opening, base.high, move, minimum_move))
                self.pulses.append((impulse[-1], "down"))

    def confirm_pivots(self, bar):
        # [D4] 確認根在右側末端，價格以中心根為準。
        wing = self.params["pivot_wing"]
        if len(self.recent) < 2 * wing + 1:
            return
        center = self.recent[-wing - 1]
        neighbors = self.recent[-2 * wing - 1:-wing - 1] + self.recent[-wing:]
        high_wings = tuple(neighbor.high for neighbor in neighbors)
        low_wings = tuple(neighbor.low for neighbor in neighbors)
        if all(center.high.rounded > value.rounded for value in high_wings):
            self.highs.append(Pivot(center, bar, "high", center.high, high_wings))
        if all(center.low.rounded < value.rounded for value in low_wings):
            self.lows.append(Pivot(center, bar, "low", center.low, low_wings))

    def advance(self, ctx, bar):
        # [D2] [D3] 先更新既有區域，剛確認的區域從下一根才開始受測。
        self.recent.append(bar)
        if len(self.recent) > self.recent_count:
            self.recent.pop(0)
        self.demand.advance(bar)
        self.supply.advance(bar)
        self.confirm_zone(ctx)
        self.confirm_pivots(bar)

        # [X3] 最新不同價的收盤可直接決定角色。水平位等於最新收盤時，
        # 沿用最近一次不同收盤決定的角色，且該收盤必須在確認根之後。
        if isfinite(bar.close.rounded):
            previous = self.last_level_close
            if previous is not None and previous.close.rounded != bar.close.rounded:
                self.previous_distinct_close = previous
            self.last_level_close = bar
        for pivots in (self.highs, self.lows):
            while pivots and pivots[0].center.index <= bar.index - self.params["level_bars"]:
                pivots.pop(0)
        while self.pulses and self.pulses[0][0].index <= bar.index - self.params["setup_bars"]:
            self.pulses.pop(0)

    def setup_pair(self, bar, pivots):
        # [D5] [D6] 擺點窗口按中心根計算。
        if len(pivots) >= 2 and pivots[-2].center.index > bar.index - self.params["setup_bars"]:
            return tuple(pivots[-2:])
        return ()

    def pattern(self, high_pair, low_pair):
        # [D5] 通道同向排列，旗形反向排列並有同方向脈衝。
        if not high_pair or not low_pair:
            return {}
        older_high, newer_high = high_pair
        older_low, newer_low = low_pair
        up = newer_high.value.rounded > older_high.value.rounded and newer_low.value.rounded > older_low.value.rounded
        down = newer_high.value.rounded < older_high.value.rounded and newer_low.value.rounded < older_low.value.rounded
        if not up and not down:
            return {}
        patterns = {"long" if up else "short": ("channel", None)}
        earliest = min(older_high.center.index, older_low.center.index)
        for pulse, direction in reversed(self.pulses):
            if pulse.index < earliest:
                if up and direction == "down":
                    patterns["short"] = ("flag", pulse)
                elif down and direction == "up":
                    patterns["long"] = ("flag", pulse)
                break
        return patterns

    def divergence(self, ctx, bar, close_values, high_pair, low_pair):
        # [D6] 每次以截至信號根的指定窗口，分別用 SMA 種子計算快慢 EMA。
        p = self.params
        if not high_pair and not low_pair:
            return {}
        window = close_values[-p["macd_bars"]:]
        macd = ema(window, p["macd_fast"]) - ema(window, p["macd_slow"])
        first_index = bar.index - len(macd) + 1
        results = {}
        for direction, pair, sign in (("long", low_pair, 1), ("short", high_pair, -1)):
            if not pair:
                continue
            older, newer = pair
            older_macd = priced(ctx, macd[older.center.index - first_index])
            newer_macd = priced(ctx, macd[newer.center.index - first_index])
            supported = (sign * newer.value.rounded < sign * older.value.rounded
                         and sign * newer_macd.rounded > sign * older_macd.rounded)
            results[direction] = (supported, pair, older_macd, newer_macd)
        return results

    def target_levels(self):
        # [X1] [X2] [X3] 只索引已轉換角色的水平位，同價保留中心根最新者。
        levels = {"long": {}, "short": {}}
        for direction, pivots, sign in (("long", self.lows, -1), ("short", self.highs, 1)):
            for pivot in pivots:
                witness = self.last_level_close
                if witness is not None and witness.close.rounded == pivot.value.rounded:
                    witness = self.previous_distinct_close
                if (witness is not None and witness.index > pivot.confirmed.index
                        and sign * witness.close.rounded > sign * pivot.value.rounded):
                    levels[direction][pivot.value.rounded] = (pivot, witness)
        return {
            direction: (np.array(sorted(by_price)), by_price)
            for direction, by_price in levels.items()
        }

    def candidate(self, ctx, zone, bar, previous, quote, kind, direction, patterns, targets):
        p = self.params
        long_side = direction == "long"
        sign = 1 if long_side else -1
        inner = zone.base.opening  # [D2] 供需區內沿均為基準根的中間價開盤。
        approach = None
        # [E3] [E4] 未測區的內沿是反轉掛單價。
        entry = inner
        if kind == "stop":
            # [E5] [E6] [D5] 初測生效的區域須有形態與收盤再度接近。
            if direction not in patterns or previous is None:
                return None
            distance = priced(ctx, sign * (inner.raw - bar.close.raw))
            maximum = priced(ctx, bar.atr.raw * p["approach_atr"])
            if not (sign * previous.close.rounded < sign * bar.close.rounded < sign * inner.rounded
                    and distance.rounded <= maximum.rounded):
                return None
            approach = (inner, distance, maximum)
            # [E7] 突破單以外沿與點數偏移定價。
            outer = zone.upper if long_side else zone.lower
            entry = priced(ctx, outer.raw + sign * p["break_offset"] * POINT_SIZE)
            if not (sign * entry.rounded > sign * outer.rounded
                    and sign * quote.rounded < sign * entry.rounded):
                return None
        elif not sign * quote.rounded > sign * entry.rounded:  # [E7]
            return None

        # [S1] 初始止損取區域反向外沿加上 ATR 緩衝。
        stop_edge = zone.lower if long_side else zone.upper
        stop = priced(ctx, stop_edge.raw - sign * bar.atr.raw * p["stop_atr"])
        if not sign * stop.rounded < sign * entry.rounded:  # [E7]
            return None
        # [X3] 取嚴格在進場價盈利一側的最近轉換水平位。
        prices, by_price = targets[direction]
        if long_side:
            index = int(prices.searchsorted(entry.rounded, side="right"))
        else:
            index = int(prices.searchsorted(entry.rounded, side="left")) - 1
        if not 0 <= index < len(prices):  # [E7] [X3]
            return None
        target, witness = by_price[prices[index]]
        distance = priced(ctx, abs(entry.raw - quote.raw))  # [E8]
        return entry, stop, target, witness, distance, approach

    def select(self, ctx, data, close_values, bar, previous, expires):
        if not (self.demand.untested or self.supply.untested or self.demand.tested or self.supply.tested):
            return None
        high_pair = self.setup_pair(bar, self.highs)
        low_pair = self.setup_pair(bar, self.lows)
        patterns = self.pattern(high_pair, low_pair)
        divergences = self.divergence(ctx, bar, close_values, high_pair, low_pair)
        targets = self.target_levels()
        bid_closes = data["bid_close"].to_numpy()
        ask_closes = data["ask_close"].to_numpy()
        bid, ask = priced(ctx, bid_closes[-1]), priced(ctx, ask_closes[-1])
        # [E3] [E4] [E5] [E6] 順序同時是 [E8] 的最後一層排名。
        branches = (
            ("limit", "long", self.demand.untested, ask),
            ("limit", "short", self.supply.untested, bid),
            ("stop", "long", self.supply.tested, ask),
            ("stop", "short", self.demand.tested, bid),
        )
        best_key, best = None, None
        ranking = []
        for priority, (kind, direction, zones, quote) in enumerate(branches):
            if not len(targets[direction][0]) or (kind == "stop" and direction not in patterns):
                continue
            divergence = divergences.get(direction) if kind == "limit" else None
            has_divergence = divergence is not None and divergence[0]
            for zone in zones.values():
                result = self.candidate(ctx, zone, bar, previous, quote, kind, direction, patterns, targets)
                if result is None:
                    continue
                entry, stop, target, _, distance, _ = result
                confirmed = zone.impulse[-1]
                # [E8] 同距離、有背離的限價優先，其次確認時刻及分支順序。
                key = (distance.rounded, not has_divergence, -confirmed.index, priority)
                rank_snapshot = {"kind": kind, "direction": direction, "confirmed": str(confirmed.closed),
                                 "divergence": has_divergence}
                record(rank_snapshot, "entry", entry)
                record(rank_snapshot, "quote", quote)
                record(rank_snapshot, "stop", stop)
                record(rank_snapshot, "target", target.value)
                record(rank_snapshot, "distance", distance)
                ranking.append(rank_snapshot)
                if best_key is None or key < best_key:
                    best_key = key
                    best = (kind, direction, zone, result, divergence)
        if best is None:
            return None

        kind, direction, zone, result, divergence = best
        entry, stop, target, _, _, approach = result
        snapshot = self.snapshot(bar, previous, zone, kind, direction, result, divergence)
        snapshot["ranking"] = ranking
        snapshot["expire_at"] = expires.isoformat()
        record(snapshot, "bid_close", bid)
        record(snapshot, "ask_close", ask)
        if previous is not None:
            record(snapshot, "bid_close_prev", priced(ctx, bid_closes[-2]))
            record(snapshot, "ask_close_prev", priced(ctx, ask_closes[-2]))
        if approach is not None:
            pattern, pulse = patterns[direction]
            snapshot["pattern"] = pattern
            if pulse is not None:
                snapshot["flag_pulse_confirmed"] = str(pulse.closed)
            for name, pair in (("pattern_high", high_pair), ("pattern_low", low_pair)):
                record_pivot(snapshot, f"{name}_prev", pair[0])
                record_pivot(snapshot, name, pair[-1])

        # [E1] [E2] [E8] [P1] 只送排名第一的掛單，原始價格交給引擎執行。
        return PlaceOrder(kind=kind, direction=direction, price=entry.raw, stop=stop.raw,
                          target=target.value.raw, size_factor=self.params["size_fraction"],
                          expire_at=expires, indicators=snapshot)

    def snapshot(self, bar, previous, zone, kind, direction, result, divergence):
        entry, stop, target, witness, distance, approach = result
        snapshot = {
            "kind": kind, "direction": direction, "zone_base": str(zone.base.opened),
            "zone_confirmed": str(zone.impulse[-1].closed), "atr_method": "sma",
            "ema_seed": "sma", "zone_first_test_complete": zone.first_exit is not None,
            "divergence": divergence is not None and divergence[0],
        }
        for name, value in (
            ("entry", entry), ("stop", stop), ("target", target.value), ("rank_distance", distance),
            ("zone_lower", zone.lower), ("zone_upper", zone.upper),
            ("base_open", zone.base.opening), ("base_close", zone.base.close),
            ("base_high", zone.base.high), ("base_low", zone.base.low), ("base_atr", zone.base.atr),
            ("impulse_move", zone.move), ("impulse_minimum", zone.minimum_move),
            ("target_role_close", witness.close),
        ):
            record(snapshot, name, value)
        for index, impulse_bar in enumerate(zone.impulse, start=1):
            for name, value in (("opening", impulse_bar.opening), ("high", impulse_bar.high),
                                ("low", impulse_bar.low), ("close", impulse_bar.close)):
                record(snapshot, f"impulse_{index}_{name}", value)
        for suffix, signal in (("", bar), ("_prev", previous)):
            if signal is not None:
                for name, value in (("opening", signal.opening), ("high", signal.high), ("low", signal.low),
                                    ("close", signal.close), ("atr", signal.atr)):
                    record(snapshot, f"{name}{suffix}", value)
        for key, event in (("first_touch", zone.first_touch), ("first_exit", zone.first_exit)):
            if event is not None:
                snapshot[key] = str(event.closed)
                record(snapshot, f"{key}_high", event.high)
                record(snapshot, f"{key}_low", event.low)
        record_pivot(snapshot, "target_pivot", target)
        snapshot["target_role_time"] = str(witness.closed)
        if approach is not None:
            for name, value in zip(("approach_edge", "approach_distance", "approach_maximum"), approach):
                record(snapshot, name, value)
        if divergence is not None:
            _, pair, older_macd, newer_macd = divergence
            record_pivot(snapshot, "divergence_pivot_prev", pair[0])
            record_pivot(snapshot, "divergence_pivot", pair[-1])
            record(snapshot, "macd_prev", older_macd)
            record(snapshot, "macd", newer_macd)
        return snapshot

    def on_bar(self, ctx):
        if ctx.timeframe != "H4" or ctx.symbol != "EURUSD":
            return None
        data = ctx.bars("H4", self.lookback)
        if data.empty:
            return None
        closes = data["close_time"].to_numpy(dtype="datetime64[ns]")
        first_new = 0
        if self.last_close_time is not None:
            first_new = int(closes.searchsorted(self.last_close_time, side="right"))
        if first_new == len(closes):
            return None

        # [D1] 使用未取整中間價計算 TR 和簡單 ATR，第一根 TR 要有前收。
        p = self.params
        opened = data["open_time"].to_numpy(dtype="datetime64[ns]")
        mid = {name: (data[f"bid_{name}"].to_numpy() + data[f"ask_{name}"].to_numpy()) / 2
               for name in ("high", "low", "close")}
        mid_openings = (data["bid_open"].to_numpy() + data["ask_open"].to_numpy()) / 2
        offset = max(0, first_new - p["atr_period"])
        atrs = atr_series(mid["high"][offset:], mid["low"][offset:], mid["close"][offset:],
                          p["atr_period"], method="sma")
        # [D2] 首次由舊到新初始化，其後只處理新增的收盤根。
        for row in range(first_new, len(closes)):
            self.bar_index += 1
            bar = Bar(self.bar_index, opened[row], closes[row], priced(ctx, mid_openings[row]),
                      priced(ctx, mid["high"][row]), priced(ctx, mid["low"][row]),
                      priced(ctx, mid["close"][row]), priced(ctx, atrs[row - offset]))
            self.advance(ctx, bar)
        self.last_close_time = closes[-1]

        # [E2] 窗口首根即登記當地日期，後續資格與有無候選不影響登記。
        now = ctx.now
        if self.last_close_time != now.to_datetime64():
            return None
        local = now.tz_convert(BERLIN)
        if not p["evening_start"] <= local.hour < p["evening_end"] or local.date() == self.last_evening:
            return None
        self.last_evening = local.date()
        previous = self.recent[-2] if len(self.recent) >= 2 else None
        if previous is not None:
            previous_local = type(now)(previous.closed).tz_localize("UTC").tz_convert(BERLIN)
            if previous_local.date() == self.last_evening and p["evening_start"] <= previous_local.hour < p["evening_end"]:
                return None
        if ctx.position is not None:  # [E2] [X4] 原止損與止盈由引擎觸發。
            return None
        order = ctx.order
        if order is not None and (order.expire_at is None or order.expire_at > now):  # [E2]
            return None
        if not bar.atr.rounded > 0:  # [S1]
            return None
        # [E2] 按 Berlin 日曆推進，將翌日晚間起點交給 M1 有效期處理。
        next_day = local.tz_localize(None).normalize() + np.timedelta64(1, "D")
        expires = (next_day + np.timedelta64(p["evening_start"], "h")).tz_localize(BERLIN).tz_convert("UTC")
        return self.select(ctx, data, mid["close"], bar, previous, expires)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
