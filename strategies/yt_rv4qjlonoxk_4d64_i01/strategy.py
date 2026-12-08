"""VWAP 偏離後首觸與供需區共振。"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, Open
from fx.indicators import atr_series


DEFAULTS = {
    "fx_day_hour": 17,
    "session_bars": 288,
    "untouched_bars": 96,
    "move_run_bars": 6,
    "atr_period": 14,
    "atr_multiple": 3,
    "zone_wing_bars": 2,
    "zone_history": 120,
    "stop_buffer": 1,
    "exit_lead_bars": 1,
    "entry_exit_bars": 2,
    "size_fraction": 1,
}

# 參數表中的固定值各自形成單點區間。
RANGES = {
    "fx_day_hour": (17, 17),
    "session_bars": (288, 288),
    "untouched_bars": (96, 96),
    "move_run_bars": (6, 6),
    "atr_period": (14, 14),
    "atr_multiple": (3, 3),
    "zone_wing_bars": (2, 2),
    "zone_history": (120, 120),
    "stop_buffer": (1, 1),
    "exit_lead_bars": (1, 1),
    "entry_exit_bars": (2, 2),
    "size_fraction": (1, 1),
}

TIMEFRAME = "M5"
BAR_STEP = np.timedelta64(int(TIMEFRAME[1:]), "m")
DAY = np.timedelta64(1, "D")
NEW_YORK = "America/New_York"
EURUSD_POINT = float("0.0001")

PricePair = tuple[float | None, float | None]


@dataclass(frozen=True)
class M5Reading:
    open_time: np.datetime64
    close_time: np.datetime64
    open_px: PricePair
    high: PricePair
    low: PricePair
    close: PricePair
    vwap: PricePair
    atr: float | None
    move_line: PricePair


@dataclass
class Zone:
    left_time: np.datetime64
    center_time: np.datetime64
    confirm_time: np.datetime64
    body: PricePair
    edge: PricePair
    wing_extreme: PricePair
    close_extreme: PricePair


def mid_values(bars, field, start):
    # [D1] 各 OHLC 欄位分別取買賣價均值。
    bid = bars[f"bid_{field}"].to_numpy(dtype=float, na_value=np.nan)[start:]
    ask = bars[f"ask_{field}"].to_numpy(dtype=float, na_value=np.nan)[start:]
    return (bid + ask) / 2


def price_pair(ctx, value):
    # [D1] 保留原值，價位比較使用引擎取整值。
    return (float(value), ctx.round_price(value)) if isfinite(value) else (None, None)


def time_text(value):
    return f"{value}Z" if value is not None else None


def add_price(snapshot, key, pair):
    snapshot[key], snapshot[f"{key}_r"] = pair


def add_m5(snapshot, reading, suffix=""):
    if reading is None:
        return
    snapshot[f"open_time{suffix}"] = time_text(reading.open_time)
    snapshot[f"close_time{suffix}"] = time_text(reading.close_time)
    snapshot[f"atr{suffix}"] = reading.atr
    for key, pair in (
        ("open_px", reading.open_px), ("high", reading.high), ("low", reading.low),
        ("close", reading.close), ("vwap", reading.vwap), ("move_line", reading.move_line),
    ):
        add_price(snapshot, f"{key}{suffix}", pair)


def new_zones(ctx, times, close_times, opens, closes, prices, wing, side):
    # [D5] 只檢查新確認的中心根。供應取最高，需求取最低。
    width = 2 * wing + 1
    if len(prices) < width:
        return []
    extreme = np.maximum if side == 1 else np.minimum
    windows = sliding_window_view(prices, width)
    wings = extreme(extreme.reduce(windows[:, :wing], axis=1),
                    extreme.reduce(windows[:, wing + 1:], axis=1))
    later_closes = extreme.accumulate(closes[::-1])[::-1]
    zones = []
    for center, peer in enumerate(wings, start=wing):
        body = extreme(opens[center], closes[center])
        edge = prices[center]
        later_close = later_closes[center + 1]
        if not all(isfinite(value) for value in (body, edge, peer, later_close)):
            continue
        edge_pair = price_pair(ctx, edge)
        peer_pair = price_pair(ctx, peer)
        close_pair = price_pair(ctx, later_close)
        if side * edge_pair[1] <= side * peer_pair[1]:
            continue
        if side * close_pair[1] > side * edge_pair[1]:
            continue
        zones.append(Zone(times[center - wing], times[center], close_times[center + wing],
                          price_pair(ctx, body), edge_pair, peer_pair, close_pair))
    return zones


def update_zones(ctx, zones, first_time, new_closes, side):
    # [D5] 失效只比較上次讀取後新收盤的 H1，並移除左翼已退出窗口的區帶。
    if not zones:
        return []
    extreme = np.maximum if side == 1 else np.minimum
    latest = price_pair(ctx, extreme.reduce(new_closes))
    if latest[1] is None:
        return []
    active = []
    for zone in zones:
        if zone.left_time < first_time or side * latest[1] > side * zone.edge[1]:
            continue
        if side * latest[0] > side * zone.close_extreme[0]:
            zone.close_extreme = latest
        active.append(zone)
    return active


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (lower, upper) in RANGES.items():
            value = values[name]
            if (isinstance(value, (bool, np.bool_))
                    or not isinstance(value, (int, float, np.integer, np.floating))
                    or not lower <= value <= upper):
                raise ValueError(f"{name} 固定為 {lower}")
            values[name] = lower
        self.params = values
        self.session_start = None
        self.session_end = None
        self.segment_source = None
        self.weight_total = 0.0
        self.weighted_total = 0.0
        self.run_side = 0
        self.run_bars = 0
        self.move_witness = None
        self.last_m5 = None
        self.previous_m5 = None
        self.last_h1_close = None
        self.supply_zones = []
        self.demand_zones = []
        self.position_exit = None

    def set_session(self, bar_open, now):
        # [D2] 在紐約本地日曆加一天後才轉回 UTC，保留夏令時間分界。
        utc_now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
        local = (utc_now + (bar_open - utc_now.to_datetime64())).tz_convert(NEW_YORK).tz_localize(None)
        start = local.replace(hour=self.params["fx_day_hour"], minute=0, second=0,
                              microsecond=0, nanosecond=0)
        if local < start:
            start -= DAY
        self.session_start = start.tz_localize(NEW_YORK).to_datetime64()
        self.session_end = (start + DAY).tz_localize(NEW_YORK).to_datetime64()
        self.reset_vwap()

    def reset_vwap(self):
        # [D2] 段的來源和兩個累加量一同重置。
        self.segment_source = None
        self.weight_total = 0.0
        self.weighted_total = 0.0

    def update_vwap(self, source, weight, typical):
        # [D2] 只累加來源相同且資料有效的 K 線。零權重保留在段內。
        if not isinstance(source, str) or not source.strip() or source == "mixed" or (
            not isfinite(weight) or weight < 0 or not isfinite(typical)
        ):
            self.reset_vwap()
            return np.nan, False
        same_segment = source == self.segment_source
        if not same_segment:
            self.reset_vwap()
            self.segment_source = source
        self.weight_total += weight
        self.weighted_total += weight * typical
        vwap = self.weighted_total / self.weight_total if self.weight_total > 0 else np.nan
        return vwap, same_segment

    def advance_run(self, ctx, bar_open, bar_close, open_px, high, low, close,
                    vwap, atr, same_segment):
        p = self.params
        prev = self.last_m5
        joined = same_segment and prev is not None and bar_open - prev.open_time == BAR_STEP
        open_pair, high_pair, low_pair, close_pair, vwap_pair = (
            price_pair(ctx, value) for value in (open_px, high, low, close, vwap)
        )
        open_r, high_r, low_r, vwap_r = open_pair[1], high_pair[1], low_pair[1], vwap_pair[1]
        side = 0
        touch = False
        # [D3] 價域完全在上方或下方才累計，觸線含相等。
        if None not in (high_r, low_r, vwap_r):
            if low_r > vwap_r:
                side = 1
            elif high_r < vwap_r:
                side = -1
            else:
                touch = low_r <= vwap_r <= high_r

        # [D4] 空間證據只來自當段同側 K 線，ATR 必須有效且為正。
        atr_value = float(atr) if isfinite(atr) else None
        line_pair = (None, None)
        move_met = False
        if side and atr_value is not None and atr_value > 0 and close_pair[1] is not None:
            line_pair = price_pair(ctx, vwap_pair[0] + side * p["atr_multiple"] * atr_value)
            if line_pair[1] is not None:
                move_met = side * close_pair[1] >= side * line_pair[1]
        reading = M5Reading(bar_open, bar_close, open_pair, high_pair, low_pair, close_pair,
                            vwap_pair, atr_value, line_pair)
        self.previous_m5 = prev
        self.last_m5 = reading

        signal = None
        # [D3] 首觸方向以觸線根開盤價判定，偏離段截至上一根。
        if touch and joined and self.run_side and open_r is not None:
            retracing = self.run_side * open_r >= self.run_side * vwap_r
            # [D4] 兩個門檻皆含相等，觸線根不計入任一門檻。
            qualified = self.run_bars >= p["untouched_bars"] or (
                self.run_bars >= p["move_run_bars"] and self.move_witness is not None
            )
            # [E1] 合格偏離段的回調首觸才產生入場候選。
            if retracing and qualified:
                signal = self.run_side, self.run_bars, self.move_witness

        # [D3] 每次觸線都結束偏離段，即使倉位、時段或區帶阻止下單。
        if not joined or not side or side != self.run_side:
            self.run_bars = 0
            self.move_witness = None
        self.run_side = side
        if side:
            self.run_bars += 1
            if move_met and self.move_witness is None:
                self.move_witness = reading
        return signal

    def advance_m5(self, ctx, now, now_utc):
        p = self.params
        # [D1] [D2] [D4] 首次重建當日狀態，其後只推進新收盤的 M5。
        if self.last_m5 is not None and now_utc - self.last_m5.close_time == BAR_STEP:
            need = p["atr_period"] + 1
        else:
            need = p["session_bars"] + p["atr_period"]
        bars = ctx.bars(TIMEFRAME, need)
        if len(bars) == 0:
            return None
        times = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if self.last_m5 is None:
            self.set_session(times[-1], now)
            first = int(times.searchsorted(self.session_start))
        else:
            first = int(close_times.searchsorted(self.last_m5.close_time, side="right"))
        if first == len(close_times):
            return None
        start = max(0, first - p["atr_period"])
        highs = mid_values(bars, "high", start)
        lows = mid_values(bars, "low", start)
        closes = mid_values(bars, "close", start)
        # [D4] 從前一根收盤價開始取足真實波幅，窗口跨交易日。
        atr_values = atr_series(highs, lows, closes, p["atr_period"], method="sma")
        offset = first - start
        highs, lows, closes = highs[offset:], lows[offset:], closes[offset:]
        # [D2] VWAP 典型價使用 HLC 的算術平均。
        typical = np.stack((highs, lows, closes)).mean(axis=0)
        opens = mid_values(bars, "open", first)
        weights = bars["volume"].to_numpy(dtype=float, na_value=np.nan)[first:]
        sources = bars["source"].to_numpy()[first:]
        signal = None
        for index, (bar_open, bar_close) in enumerate(zip(times[first:], close_times[first:])):
            if bar_open >= self.session_end:
                self.set_session(bar_open, now)
            vwap, same_segment = self.update_vwap(sources[index], weights[index], typical[index])
            signal = self.advance_run(ctx, bar_open, bar_close, opens[index], highs[index],
                                      lows[index], closes[index], vwap,
                                      atr_values[offset + index], same_segment)
        # [E4] 補進的已收盤 K 線只更新狀態，開倉訊號必須來自當前收盤。
        return signal if self.last_m5.close_time == now_utc else None

    def advance_h1(self, ctx):
        # [D5] 只讀判定時刻已收盤的 H1，窗口不足時使用實際根數。
        bars = ctx.bars("H1", self.params["zone_history"])
        if len(bars) == 0:
            return
        times = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        seen = 0
        if self.last_h1_close is not None:
            seen = int(close_times.searchsorted(self.last_h1_close, side="right"))
        if seen == len(close_times):
            return
        wing = self.params["zone_wing_bars"]
        # 最早的新中心須在此次新增的 H1 才完成右翼，為它保留左右翼用的窗口。
        start = max(0, seen - 2 * wing)
        opens = mid_values(bars, "open", start)
        closes = mid_values(bars, "close", start)
        highs = mid_values(bars, "high", start)
        lows = mid_values(bars, "low", start)
        for values in (opens, closes, highs, lows):
            values[~np.isfinite(values)] = np.nan
        new_closes = closes[seen - start:]
        self.supply_zones = update_zones(ctx, self.supply_zones, times[0], new_closes, 1)
        self.demand_zones = update_zones(ctx, self.demand_zones, times[0], new_closes, -1)
        self.supply_zones.extend(new_zones(ctx, times[start:], close_times[start:], opens, closes, highs, wing, 1))
        self.demand_zones.extend(new_zones(ctx, times[start:], close_times[start:], opens, closes, lows, wing, -1))
        self.last_h1_close = close_times[-1]

    def snapshot(self):
        snapshot = {"atr_method": "sma_true_range", "vwap_method": "source_segment_typical_volume"}
        add_m5(snapshot, self.last_m5)
        add_m5(snapshot, self.previous_m5, "_prev")
        return snapshot

    def on_bar(self, ctx):
        # [D1] EURUSD 固定在 M5 收盤判定。
        if ctx.timeframe != TIMEFRAME or ctx.symbol != "EURUSD":
            return None
        p = self.params
        now = ctx.now
        now_utc = now.to_datetime64()
        signal = self.advance_m5(ctx, now, now_utc)

        # [X1] 出場時刻取自開倉訊號的交易日，並優先於入場。
        if ctx.position is not None:
            if self.position_exit is not None and now_utc >= self.position_exit:
                snapshot = self.snapshot()
                snapshot["decision_time"] = time_text(now_utc)
                snapshot["scheduled_exit_time"] = time_text(self.position_exit)
                snapshot["session_end"] = time_text(self.position_exit + p["exit_lead_bars"] * BAR_STEP)
                self.position_exit = None
                return Close(reason="交易日結束前平倉", indicators=snapshot)
            return None
        self.position_exit = None
        if signal is None:
            return None

        # [F3] 空倉，嚴格晚於交易日起點，允許恰好達到離場間隔下限。
        exit_time = self.session_end - p["exit_lead_bars"] * BAR_STEP  # [X1]
        latest_entry = exit_time - p["entry_exit_bars"] * BAR_STEP
        if not self.session_start < now_utc <= latest_entry:
            return None

        side, run_bars, witness = signal
        self.advance_h1(ctx)
        # [F1] 上方偏離只做多。
        # [F2] 下方偏離只做空，未達門檻的偏離不產生訊號。
        if side == 1:
            direction = "long"
            # [E2] 做多比較需求區的下緣和實體邊界。
            bounds = [(zone.edge, zone.body, zone) for zone in self.demand_zones]
        else:
            direction = "short"
            # [E3] 做空比較供應區的實體邊界和上緣。
            bounds = [(zone.body, zone.edge, zone) for zone in self.supply_zones]
        vwap, vwap_r = self.last_m5.vwap
        checked = [(lower, upper, zone, lower[1] <= vwap_r <= upper[1]) for lower, upper, zone in bounds]
        if not any(contains for lower, upper, zone, contains in checked):
            return None

        # [S1] 多單止損在線下。
        # [S2] 空單止損在線上。
        # [S3] 按點數計算原值止損，隨開倉指令設定一次。
        stop = vwap - side * p["stop_buffer"] * EURUSD_POINT
        snapshot = self.snapshot()
        snapshot.update({
            "decision_time": time_text(now_utc),
            "session_start": time_text(self.session_start),
            "session_end": time_text(self.session_end),
            "latest_entry_time": time_text(latest_entry),
            "scheduled_exit_time": time_text(exit_time),
            "entry_exit_bars": p["entry_exit_bars"],
            "deviation_bars": run_bars,
            "untouched_bars": p["untouched_bars"],
            "move_run_bars": p["move_run_bars"],
            "atr_multiple": p["atr_multiple"],
        })
        add_price(snapshot, "stop", price_pair(ctx, stop))
        add_m5(snapshot, witness, "_move_witness")
        for index, (lower, upper, zone, contains) in enumerate(checked):
            key = f"zone_{index}"
            snapshot[f"{key}_left_time"] = time_text(zone.left_time)
            snapshot[f"{key}_center_time"] = time_text(zone.center_time)
            snapshot[f"{key}_confirm_time"] = time_text(zone.confirm_time)
            snapshot[f"{key}_contains_vwap"] = contains
            add_price(snapshot, f"{key}_lower", lower)
            add_price(snapshot, f"{key}_upper", upper)
            add_price(snapshot, f"{key}_wing_extreme", zone.wing_extreme)
            add_price(snapshot, f"{key}_later_close_extreme", zone.close_extreme)

        self.position_exit = exit_time  # [X1]
        # [E4] 於當前收盤發出市價開倉指令。
        # [X1] 止盈留空。
        # [P1] 把規則指定的比例套用於平台基礎倉位。
        return Open(direction, stop=stop, target=None, indicators=snapshot,
                    size_factor=p["size_fraction"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
