"""高週期支阻與斐波那契回撤共振。"""

from dataclasses import dataclass
from typing import NamedTuple

from fx.backtest.strategy import Open


DEFAULTS = {
    "structure_bars": 96,
    "pivot_side": 2,
    "fib_primary": 0.382,
    "fib_secondary": 0.50,
    "stop_buffer": 0.1,
    "size_factor": 1.0,
}
RANGES = {'structure_bars': (72, 120), 'pivot_side': (1, 4), 'fib_primary': (0.36, 0.41), 'fib_secondary': (0.47, 0.53), 'stop_buffer': (0.1, 10.0), 'size_factor': (0.5, 1.0)}

# [S1] 規則單基本信息所列的每點美元報價差。
POINT_VALUE = float("0.01")


class Price(NamedTuple):
    raw: float
    rounded: float


class Candle(NamedTuple):
    open_px: Price
    high: Price
    low: Price
    close: Price


@dataclass(eq=False)
class Region:
    center: int
    close_time: str
    pivot: Price
    neighbors: tuple[Price, ...]
    lower: Price
    upper: Price
    initial_support: bool
    support: bool
    last_flip_close: Price | None = None


class Setup(NamedTuple):
    is_long: bool
    wave_high: Region
    wave_low: Region
    primary: Price
    secondary: Price
    candidates: list[Region]


def price(ctx, raw):
    raw = float(raw)
    return Price(raw, ctx.round_price(raw))


def midpoint_columns(bars, start=0):
    return tuple(
        (bars[bid].to_numpy()[start:] + bars[ask].to_numpy()[start:]) / 2
        for bid, ask in (("bid_open", "ask_open"), ("bid_high", "ask_high"),
                         ("bid_low", "ask_low"), ("bid_close", "ask_close"))
    )


def record_price(snapshot, name, value):
    snapshot[name] = value.raw
    snapshot[f"{name}_r"] = value.rounded


def record_pivot(snapshot, name, region):
    record_price(snapshot, name, region.pivot)
    snapshot[f"{name}_center_close_time"] = region.close_time
    for offset, neighbor in enumerate(region.neighbors, 1):
        record_price(snapshot, f"{name}_neighbor_{offset}", neighbor)


class Strategy:
    def __init__(self, **params):
        self.params = DEFAULTS.copy()
        for name, value in params.items():
            if name not in DEFAULTS:
                raise ValueError(f"未知參數 {name}")

            default = DEFAULTS[name]
            if isinstance(default, bool):
                valid_type = isinstance(value, bool)
            else:
                valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not valid_type:
                raise ValueError(f"{name} 的參數型別不正確，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須為整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間，收到 {value!r}")
            self.params[name] = value

        self.last_m15_close = None
        self.m15_index = -1
        self.pivot_window = []
        self.high_swings = []
        self.low_swings = []
        self.supports = []
        self.resistances = []
        self.setup_time = None
        self.setup = None

    def confirm_pivots(self, ctx, center, window, side):
        # [D1] 當前根是右側最後一根，窗口內兩側皆已收盤。
        close_time, candle = window[side]
        neighbors = window[:side] + window[side + 1:]
        highs = tuple(bar.high for _, bar in neighbors)
        lows = tuple(bar.low for _, bar in neighbors)
        high = low = None
        # [D3] 區界用原值公式，取整值供後續比較。
        if all(candle.high.rounded > neighbor.rounded for neighbor in highs):
            body_top = price(ctx, max(candle.open_px.raw, candle.close.raw))
            high = Region(center, str(close_time), candle.high, highs, body_top, candle.high, False, False)
        if all(candle.low.rounded < neighbor.rounded for neighbor in lows):
            body_bottom = price(ctx, min(candle.open_px.raw, candle.close.raw))
            low = Region(center, str(close_time), candle.low, lows, candle.low, body_bottom, True, True)
        return high, low

    def advance_structure(self, ctx, bars, times):
        # [D1] 按收盤時間只推進新資料，並淘汰左側比較根已離開窗口的擺點。
        start = 0 if self.last_m15_close is None else times.searchsorted(self.last_m15_close, side="right")
        if start == 0:
            self.m15_index = -1
            self.pivot_window.clear()
            self.high_swings.clear()
            self.low_swings.clear()
            self.supports.clear()
            self.resistances.clear()

        side = self.params["pivot_side"]
        width = 2 * side + 1
        for close_time, *mid in zip(times[start:], *midpoint_columns(bars, start)):
            candle = Candle(*(price(ctx, value) for value in mid))
            self.m15_index += 1
            self.pivot_window.append((close_time, candle))
            if len(self.pivot_window) > width:
                self.pivot_window.pop(0)
            if len(self.pivot_window) < width:
                continue

            first_center = self.m15_index + 1 - self.params["structure_bars"] + side
            for swings in (self.high_swings, self.low_swings):
                while swings and swings[0].center < first_center:
                    expired = swings.pop(0)
                    # [D3] 擺點離開有效窗口時，同時移出對應區域。
                    regions = self.supports if expired.support else self.resistances
                    regions.remove(expired)

            # [D3] 只更新已確認的區域。兩個列表把可能換標記的邊界放在末端。
            new_supports = []
            new_resistances = []
            while self.resistances and candle.close.rounded > self.resistances[-1].upper.rounded:
                region = self.resistances.pop()
                region.support = True
                region.last_flip_close = candle.close
                new_supports.append(region)
            while self.supports and candle.close.rounded < self.supports[-1].lower.rounded:
                region = self.supports.pop()
                region.support = False
                region.last_flip_close = candle.close
                new_resistances.append(region)

            # [D1] [D3] 新確認的擺點從本根起以初始標記登記。
            high, low = self.confirm_pivots(ctx, self.m15_index - side, self.pivot_window, side)
            if high is not None:
                self.high_swings.append(high)
                new_resistances.append(high)
            if low is not None:
                self.low_swings.append(low)
                new_supports.append(low)
            if new_supports:
                self.supports.extend(new_supports)
                self.supports.sort(key=lambda region: region.lower.rounded)
            if new_resistances:
                self.resistances.extend(new_resistances)
                self.resistances.sort(key=lambda region: -region.upper.rounded)

        self.last_m15_close = times[-1]

    def build_setup(self, ctx):
        # [F2] [F1] 以各自最近兩個有效高低點判定唯一可交易方向。
        if len(self.high_swings) < 2 or len(self.low_swings) < 2:
            return None
        prev_high, high = self.high_swings[-2:]
        prev_low, low = self.low_swings[-2:]
        is_long = high.pivot.rounded > prev_high.pivot.rounded and low.pivot.rounded > prev_low.pivot.rounded
        is_short = high.pivot.rounded < prev_high.pivot.rounded and low.pivot.rounded < prev_low.pivot.rounded
        if not (is_long or is_short):
            return None

        # [D2] 終點取最新同向擺點，起點中心根必須早於終點。
        if is_long:
            low = next((region for region in reversed(self.low_swings) if region.center < high.center), None)
        else:
            high = next((region for region in reversed(self.high_swings) if region.center < low.center), None)
        if high is None or low is None or high.pivot.rounded <= low.pivot.rounded:
            return None

        # [E1] [E2] 由波段原價計算回撤，按取整後的價格比較封閉區間。
        span = high.pivot.raw - low.pivot.raw
        primary, secondary = (
            price(ctx, high.pivot.raw - span * self.params[name] if is_long
                  else low.pivot.raw + span * self.params[name])
            for name in ("fib_primary", "fib_secondary")
        )
        ranked = []
        regions = self.supports if is_long else self.resistances
        for region in regions:
            has_primary = region.lower.rounded <= primary.rounded <= region.upper.rounded
            if has_primary or region.lower.rounded <= secondary.rounded <= region.upper.rounded:
                # [D3] [E5] 依頂底轉換、主要回撤位、擺點日期排序。
                rank = (region.support != region.initial_support, has_primary, region.center)
                ranked.append((rank, region))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return Setup(is_long, high, low, primary, secondary, [region for _, region in ranked])

    def on_bar(self, ctx):
        # [D1] 讀截至本次判定時刻已收盤的 M15，包含同時收盤的 K 線。
        m15 = ctx.bars("M15", self.params["structure_bars"])
        if len(m15) < self.params["structure_bars"]:
            return None
        times = m15["close_time"].to_numpy(dtype="datetime64[ns]")
        if times[-1] != self.last_m15_close:
            self.advance_structure(ctx, m15, times)

        # [E5] [S1] [X2] 持倉期間由引擎沿用原始止損與固定目標。
        if ctx.position is not None:
            return None
        if self.setup_time != self.last_m15_close:
            self.setup = self.build_setup(ctx)
            self.setup_time = self.last_m15_close
        setup = self.setup
        if setup is None or not setup.candidates:
            return None

        # [E2] [D4] 以信號根和前一根的已收盤 M5 判定接觸與形態。
        m5 = ctx.bars("M5", 2)
        if len(m5) < 2:
            return None
        prev, signal = (Candle(*(price(ctx, value) for value in row)) for row in zip(*midpoint_columns(m5)))
        bid_prev, bid_close = (price(ctx, value) for value in m5["bid_close"].to_numpy())
        ask_prev, ask_close = (price(ctx, value) for value in m5["ask_close"].to_numpy())

        is_long = setup.is_long
        signal_open = signal.open_px.rounded
        signal_close = signal.close.rounded
        prev_open = prev.open_px.rounded
        prev_close = prev.close.rounded
        if is_long:
            # [D4] [E3] 看漲吞沒，兩個實體邊至少一側嚴格包覆。
            directional_candle = signal_close > signal_open
            engulfing = (directional_candle and prev_close < prev_open
                         and signal_open <= prev_close and signal_close >= prev_open
                         and (signal_open < prev_close or signal_close > prev_open))
        else:
            # [D4] [E4] 看跌吞沒，兩個實體邊至少一側嚴格包覆。
            directional_candle = signal_close < signal_open
            engulfing = (directional_candle and prev_close > prev_open
                         and signal_open >= prev_close and signal_close <= prev_open
                         and (signal_open > prev_close or signal_close < prev_open))
        if not directional_candle:
            return None

        # [S1] 止損與信號根收盤的比較側別。
        stop_buffer = self.params["stop_buffer"] * POINT_VALUE
        stop_side = bid_close if is_long else ask_close
        checked_stops = []
        # [E5] 按優先序取第一個同時通過接觸、確認和止損檢查的區域。
        for region in setup.candidates:
            lower, upper = region.lower.rounded, region.upper.rounded
            # [E2] 同一根 K 線的高低價必須與區域相交。
            if not (signal.low.rounded <= upper and signal.high.rounded >= lower
                    or prev.low.rounded <= upper and prev.high.rounded >= lower):
                continue
            # [E3] [E4] 看漲／看跌已成立，再檢查吞沒或嚴格收在區外。
            beyond = signal_close > upper if is_long else signal_close < lower
            if not (engulfing or beyond):
                continue
            # [S1] 以原始區界計算止損，再按取整後的價位做嚴格比較。
            stop = price(ctx, region.lower.raw - stop_buffer if is_long else region.upper.raw + stop_buffer)
            checked_stops.append((region, stop))
            if (is_long and stop.rounded < stop_side.rounded
                    or not is_long and stop.rounded > stop_side.rounded):
                break
        else:
            return None

        # [X1] [X2] 從已有擺點選合格的最近價位，取整同價時用較新的擺點。
        target_side = ask_close if is_long else bid_close
        target_swings = self.high_swings if is_long else self.low_swings
        if is_long:
            target = min((s for s in target_swings if s.pivot.rounded > target_side.rounded),
                         key=lambda s: (s.pivot.rounded, -s.center), default=None)
        else:
            target = max((s for s in target_swings if s.pivot.rounded < target_side.rounded),
                         key=lambda s: (s.pivot.rounded, s.center), default=None)
        if target is None:
            return None

        snapshot = self.entry_snapshot(setup, region, stop, target, checked_stops, target_swings)
        for suffix, candle, bid, ask in (("", signal, bid_close, ask_close), ("_prev", prev, bid_prev, ask_prev)):
            for name, value in (("mid_open", candle.open_px), ("mid_high", candle.high),
                                ("mid_low", candle.low), ("mid_close", candle.close),
                                ("bid_close", bid), ("ask_close", ask)):
                record_price(snapshot, f"{name}{suffix}", value)

        # [E5] [S1] [X2] [P1] 送出原價市價指令，基礎倉位由平台設定。
        return Open("long" if is_long else "short", stop=stop.raw, target=target.pivot.raw,
                    indicators=snapshot, size_factor=self.params["size_factor"])

    def entry_snapshot(self, setup, selected, stop, target, checked_stops, target_swings):
        snapshot = {
            "pivot_convention": "strict_rounded_center_with_closed_neighbors",
            "zone_initial_role": "support" if selected.initial_support else "resistance",
            "zone_current_role": "support" if selected.support else "resistance",
        }
        for name, swing in (("structure_high", self.high_swings[-1]), ("structure_high_prev", self.high_swings[-2]),
                            ("structure_low", self.low_swings[-1]), ("structure_low_prev", self.low_swings[-2]),
                            ("wave_high", setup.wave_high), ("wave_low", setup.wave_low),
                            ("zone_pivot", selected), ("target", target)):
            record_pivot(snapshot, name, swing)
        for name, value in (("fib_primary", setup.primary), ("fib_secondary", setup.secondary),
                            ("zone_lower", selected.lower), ("zone_upper", selected.upper), ("stop", stop),
                            ("m15_mid_close", self.pivot_window[-1][1].close),
                            ("m15_mid_close_prev", self.pivot_window[-2][1].close)):
            record_price(snapshot, name, value)
        if selected.last_flip_close is not None:
            record_price(snapshot, "zone_last_flip_close", selected.last_flip_close)

        for role, regions in (("support", self.supports), ("resistance", self.resistances)):
            for candidate in regions:
                origin = "low" if candidate.initial_support else "high"
                key = f"{role}_{origin}_{candidate.center}"
                snapshot[f"{key}_center_close_time"] = candidate.close_time
                record_price(snapshot, f"{key}_lower", candidate.lower)
                record_price(snapshot, f"{key}_upper", candidate.upper)
        for candidate, checked_stop in checked_stops:
            origin = "low" if candidate.initial_support else "high"
            record_price(snapshot, f"stop_{origin}_{candidate.center}", checked_stop)
        for candidate in target_swings:
            key = f"target_swing_{candidate.center}"
            snapshot[f"{key}_center_close_time"] = candidate.close_time
            record_price(snapshot, key, candidate.pivot)
        return snapshot
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
