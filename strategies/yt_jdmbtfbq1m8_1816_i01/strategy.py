"""VWAP 與 EMA 回踩吞沒。"""
from typing import NamedTuple

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema


DEFAULTS = {
    "signal_minutes": 3,
    "ema_period": 50,
    "vwap_reset_hour": 17,
    "stop_buffer": 0.3,
    "rr_multiple": 1.5,
}
RANGES = {'signal_minutes': (2, 4), 'ema_period': (40, 60), 'stop_buffer': (0.1, 0.5), 'rr_multiple': (1.2, 1.8)}

MINUTE = np.timedelta64(1, "m")
POINT_PRICE = float("0.0001")
QUOTE_COLUMNS = (
    ("bid_open", "bid_high", "bid_low", "bid_close"),
    ("ask_open", "ask_high", "ask_low", "ask_close"),
)


class Prices(NamedTuple):
    open_px: float
    high: float
    low: float
    close: float


class SignalBar(NamedTuple):
    mid: Prices
    bid: Prices
    ask: Prices
    ema: float | None
    vwap: float | None


def numeric_values(column):
    values = column.to_numpy()
    if values.dtype.kind == "O":
        return column.where(column.notna(), np.nan).to_numpy(dtype=float, na_value=np.nan)
    return values


def aggregate_prices(values) -> Prices:
    # [D1] 每個價側分別合成開、高、低、收。
    opens, highs, lows, closes = values
    return Prices(float(opens[0]), float(highs.max()), float(lows.min()), float(closes[-1]))


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        resolved = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須為布林值，收到 {value!r}")
            elif (
                isinstance(value, (bool, np.bool_, np.timedelta64))
                or not isinstance(value, (int, float, np.integer, np.floating))
            ):
                raise ValueError(f"{name} 必須為數值，收到 {value!r}")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 的固定值為 {default}，收到 {value!r}")
                continue

            lower, upper = RANGES[name]
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            if integer_range and not isinstance(value, (int, np.integer)):
                raise ValueError(f"{name} 必須為整數，收到 {value!r}")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper}，收到 {value!r}")
            resolved[name] = int(value) if integer_range else float(value)

        self.signal_minutes = resolved["signal_minutes"]
        self.window_duration = self.signal_minutes * MINUTE
        self.close_offsets = np.arange(1 - self.signal_minutes, 1) * MINUTE
        self.open_offsets = self.close_offsets - MINUTE
        self.last_complete_close = None
        self.previous_bar = None

        self.ema_period = resolved["ema_period"]
        self.ema_alpha = 2 / (self.ema_period + 1)
        self.ema_seed_closes = []
        self.ema_value = None

        self.vwap_reset_offset = np.timedelta64(resolved["vwap_reset_hour"], "h")
        self.vwap_segment = None
        self.vwap_weight = 0.0
        self.vwap_value_sum = 0.0

        self.stop_buffer_price = resolved["stop_buffer"] * POINT_PRICE  # [S3]
        self.rr_multiple = resolved["rr_multiple"]

    def update_ema(self, mid_close: float) -> float | None:
        # [D2] 首批完整根以 SMA 起算，此後按規則公式沿用前值。
        if self.ema_value is None:
            self.ema_seed_closes.append(mid_close)
            if len(self.ema_seed_closes) == self.ema_period:
                self.ema_value = float(ema(np.asarray(self.ema_seed_closes), self.ema_period)[-1])
                self.ema_seed_closes.clear()
        else:
            self.ema_value += self.ema_alpha * (mid_close - self.ema_value)
        return self.ema_value

    def update_vwap(self, window_open, mid: Prices, sources, volumes) -> float | None:
        # [D3] 缺量或來源無效的完整根中斷當前累計。
        source = sources[0]
        segment = None
        if (
            isinstance(source, str)
            and source not in ("", "mixed")
            and all(isinstance(value, str) and value == source for value in sources[1:])
            and np.isfinite(volumes).all()
            and (volumes >= 0).all()
        ):
            wall_time = window_open.tz_convert("America/New_York").tz_localize(None)
            session = (wall_time.to_datetime64() - self.vwap_reset_offset).astype("datetime64[D]")
            segment = (session, source)

        if segment is None or segment != self.vwap_segment:
            self.vwap_segment = segment
            self.vwap_weight = 0.0
            self.vwap_value_sum = 0.0
        if segment is None:
            return None

        weight = float(volumes.sum(dtype=float))
        typical_prices = (mid.high, mid.low, mid.close)
        typical = sum(typical_prices) / len(typical_prices)
        self.vwap_weight += weight
        self.vwap_value_sum += typical * weight
        if self.vwap_weight == 0:
            return None
        return self.vwap_value_sum / self.vwap_weight

    def on_bar(self, ctx):
        # [D1] UTC 午夜起分窗。固定窗長整除一小時。
        now = ctx.now
        now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
        if now.minute % self.signal_minutes or now.second or now.microsecond or now.nanosecond:
            return None
        if self.last_complete_close is not None and now <= self.last_complete_close:
            return None

        bars = ctx.bars("M1", self.signal_minutes)
        if len(bars) != self.signal_minutes:
            return None
        boundary = now.to_datetime64()
        opens = bars["open_time"].to_numpy(dtype="datetime64[ns]")
        closes = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        if not (
            np.array_equal(opens, boundary + self.open_offsets)
            and np.array_equal(closes, boundary + self.close_offsets)
        ):
            return None

        quotes = np.array(
            [[numeric_values(bars[column]) for column in side] for side in QUOTE_COLUMNS],
            dtype=float,
        )
        if not np.isfinite(quotes).all():
            return None
        bid_values, ask_values = quotes
        mid = aggregate_prices((bid_values + ask_values) / 2)
        bid, ask = aggregate_prices(bid_values), aggregate_prices(ask_values)

        ema_now = self.update_ema(mid.close)  # [D2]
        vwap_now = self.update_vwap(  # [D3]
            now - self.window_duration, mid,
            bars["source"].to_numpy(), numeric_values(bars["volume"]),
        )
        # [D1] 保留上一根完整合成 K 線，略過缺漏窗。
        prev = self.previous_bar
        self.previous_bar = SignalBar(mid, bid, ask, ema_now, vwap_now)
        self.last_complete_close = now

        # [E6] [X3] 持倉期間保留初始止損與止盈，交由引擎出場。
        if ctx.position is not None or prev is None:
            return None
        if ema_now is None or vwap_now is None:  # [F3]
            return None
        if prev.ema is None:  # [E4]
            return None

        rounded = ctx.round_price
        ema_r, vwap_r = rounded(ema_now), rounded(vwap_now)
        if ema_r == vwap_r:  # [F3]
            return None

        # [E1] [E4] 觸線根自己的 EMA 須落在該根價域內。
        ema_prev_r = rounded(prev.ema)
        low_prev_r, high_prev_r = rounded(prev.mid.low), rounded(prev.mid.high)
        if not low_prev_r <= ema_prev_r <= high_prev_r:
            return None

        open_r, close_r = rounded(mid.open_px), rounded(mid.close)
        open_prev_r, close_prev_r = rounded(prev.mid.open_px), rounded(prev.mid.close)
        if ema_r > vwap_r:  # [F1]
            if not (close_r > ema_r and close_prev_r > ema_prev_r):  # [E3] [E4]
                return None
            # [E2] [E5] 相鄰完整根的反向實體吞沒。
            if not (close_prev_r < open_prev_r and close_r > open_r
                    and open_r <= close_prev_r and close_r >= open_prev_r):
                return None

            direction = "long"
            extreme_key, ref_key = "bid_low", "ask_close"
            extreme, extreme_prev = bid.low, prev.bid.low
            ref, ref_prev = ask.close, prev.ask.close
            stop = min(extreme, extreme_prev) - self.stop_buffer_price  # [S1] [S3]
            distance = ref - stop  # [X2]
            target = ref + self.rr_multiple * distance  # [X1] [X2]
        else:  # [F2] EMA 嚴格低於 VWAP。
            if not (close_r < ema_r and close_prev_r < ema_prev_r):  # [E2] [E4]
                return None
            # [E2] [E5] 相鄰完整根的反向實體吞沒。
            if not (close_prev_r > open_prev_r and close_r < open_r
                    and open_r >= close_prev_r and close_r <= open_prev_r):
                return None

            direction = "short"
            extreme_key, ref_key = "ask_high", "bid_close"
            extreme, extreme_prev = ask.high, prev.ask.high
            ref, ref_prev = bid.close, prev.bid.close
            stop = max(extreme, extreme_prev) + self.stop_buffer_price  # [S2] [S3]
            distance = stop - ref  # [X2]
            target = ref - self.rr_multiple * distance  # [X1] [X2]

        snapshot = {
            "ema_seed": "sma",
            "vwap_price_basis": "mid_hlc_mean",
            "ema": ema_now, "ema_r": ema_r,
            "ema_prev": prev.ema, "ema_prev_r": ema_prev_r,
            "vwap": vwap_now, "vwap_r": vwap_r,
            "vwap_prev": prev.vwap, "vwap_prev_r": None if prev.vwap is None else rounded(prev.vwap),
            "mid_open": mid.open_px, "mid_open_r": open_r,
            "mid_open_prev": prev.mid.open_px, "mid_open_prev_r": open_prev_r,
            "mid_close": mid.close, "mid_close_r": close_r,
            "mid_close_prev": prev.mid.close, "mid_close_prev_r": close_prev_r,
            "mid_low": mid.low, "mid_low_r": rounded(mid.low),
            "mid_low_prev": prev.mid.low, "mid_low_prev_r": low_prev_r,
            "mid_high": mid.high, "mid_high_r": rounded(mid.high),
            "mid_high_prev": prev.mid.high, "mid_high_prev_r": high_prev_r,
            "stop": stop, "target": target, "initial_stop_distance": distance,
        }
        for key, price in (
            (extreme_key, extreme), (f"{extreme_key}_prev", extreme_prev),
            (ref_key, ref), (f"{ref_key}_prev", ref_prev),
        ):
            snapshot[key] = price
            snapshot[f"{key}_r"] = rounded(price)

        # [E6] [P1] 市價入場使用平台基礎倉位的全額。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=1)
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
