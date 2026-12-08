"""EURUSD VWAP KISS Pivot 觸碰反轉。"""
from dataclasses import dataclass
from math import isfinite

import numpy as np

from fx.backtest.strategy import Close, Open


DEFAULTS = {
    "session_start_minute": 570,
    "entry_cutoff_minute": 720,
    "session_end_minute": 960,
    "stop_buffer": 0.1,
    "size_factor": 1.0,
}
RANGES = {'entry_cutoff_minute': (690, 720), 'session_end_minute': (930, 960), 'stop_buffer': (0.1, 0.5), 'size_factor': (0.5, 1.0)}

TIMEFRAME = "M5"
NEW_YORK = "America/New_York"
MINUTES_PER_HOUR = int(np.timedelta64(1, "h") // np.timedelta64(1, "m"))
POINT_PRICE = float("0.0001")
QUOTE_STEP = float("0.00001")
BID_COLUMNS = ("bid_open", "bid_high", "bid_low", "bid_close")
ASK_COLUMNS = ("ask_open", "ask_high", "ask_low", "ask_close")


@dataclass(frozen=True)
class SessionBar:
    bid: tuple[float, ...]
    ask: tuple[float, ...]
    mid: tuple[float, ...]
    mid_r: tuple[float, ...]
    vwap: float
    vwap_r: float
    volume: float
    cumulative_volume: float


def candle_lengths(ohlc):
    open_px, high, low, close_px = ohlc
    return abs(close_px - open_px), min(open_px, close_px) - low, high - max(open_px, close_px)


def candle_ticks(rounded_ohlc):
    # [D1] 平台已量化價格，轉成整數以精確相減。
    return candle_lengths(tuple(int(np.rint(price / QUOTE_STEP)) for price in rounded_ohlc))


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        self.params = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} 必須是數值")

            if name not in RANGES:
                if value != default:
                    raise ValueError(f"{name} 固定為 {default}")
                continue

            lower, upper = RANGES[name]
            if isinstance(lower, int) and isinstance(upper, int) and not isinstance(value, int):
                raise ValueError(f"{name} 必須是整數")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 和 {upper} 之間")
            self.params[name] = value

        start = self.params["session_start_minute"]
        cutoff = self.params["entry_cutoff_minute"]
        self.lookback = (cutoff - start - 1) // int(TIMEFRAME[1:])
        self.session_date = None
        self.session_source = None
        self.session_valid = True
        self.last_close_time = None
        self.cumulative_volume = 0.0
        self.cumulative_value = 0.0
        self.previous_bar = None
        self.deviation_direction = None
        self.deviation_target = None
        self.signal_date = None

    def start_session(self, session_date):
        # [D2] [D3] 每個紐約曆日獨立累計。
        self.session_date = session_date
        self.session_source = None
        self.session_valid = True
        self.last_close_time = None
        self.cumulative_volume = 0.0
        self.cumulative_value = 0.0
        self.previous_bar = None
        self.deviation_direction = None
        self.deviation_target = None

    def advance_session(self, ctx, local_now):
        if not self.session_valid:
            return None
        bars = ctx.bars(TIMEFRAME, self.lookback)
        if not len(bars):
            return None

        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        # [D2] 第一次取同日錨點，之後只處理新收盤的根。
        if self.last_close_time is None:
            hour, minute = divmod(self.params["session_start_minute"], MINUTES_PER_HOUR)
            anchor = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0, nanosecond=0)
            open_times = bars["open_time"].to_numpy(dtype="datetime64[ns]")
            anchor_time = anchor.to_datetime64()
            first = int(np.searchsorted(open_times, anchor_time))
            if first == len(bars) or open_times[first] != anchor_time:
                return None
        else:
            first = int(np.searchsorted(close_times, self.last_close_time, side="right"))
        if first == len(bars):
            return None
        if "source" not in bars or "volume" not in bars:
            self.session_valid = False
            return None

        # [D1] 向量化計算本次新增根的中間價 OHLC。
        bid = np.column_stack([bars[column].to_numpy()[first:] for column in BID_COLUMNS])
        ask = np.column_stack([bars[column].to_numpy()[first:] for column in ASK_COLUMNS])
        mid = (bid + ask) / 2
        # [D2] 典型價是中間最高、最低和收盤價的平均。
        typical = (mid[:, 1] + mid[:, 2] + mid[:, -1]) / (1 + 2)
        sources = bars["source"].to_numpy()[first:]
        volumes = bars["volume"].to_numpy(dtype=float, na_value=np.nan)[first:]
        decision = None

        for index, close_time in enumerate(close_times[first:]):
            # [D2] 異源、混合、缺失或無效權重會使含該根的累計段失效。
            source = sources[index]
            volume = float(volumes[index])
            if (not isinstance(source, str) or not source or source == "mixed"
                    or not isfinite(volume) or volume < 0):
                self.session_valid = False
                return None
            if self.session_source is None:
                self.session_source = source
            if source != self.session_source:
                self.session_valid = False
                return None
            self.last_close_time = close_time
            self.cumulative_volume += volume
            if volume > 0:
                self.cumulative_value += float(typical[index]) * volume
            if self.cumulative_volume == 0:
                continue
            vwap = self.cumulative_value / self.cumulative_volume
            mid_ohlc = tuple(map(float, mid[index]))
            current = SessionBar(
                tuple(map(float, bid[index])), tuple(map(float, ask[index])), mid_ohlc,
                tuple(map(ctx.round_price, mid_ohlc)), vwap, ctx.round_price(vwap),
                volume, self.cumulative_volume,
            )

            # [D3] [X2] 先保留截至前一根的偏離段極值，再用當前根推進。
            prior_direction = self.deviation_direction
            prior_target = self.deviation_target
            decision = self.previous_bar, current, prior_direction, prior_target
            self.previous_bar = current
            if current.mid_r[2] > current.vwap_r:
                self.deviation_direction = "long"
                bid_high = current.bid[1]
                self.deviation_target = max(prior_target, bid_high) if prior_direction == "long" else bid_high
            elif current.mid_r[1] < current.vwap_r:
                self.deviation_direction = "short"
                ask_low = current.ask[2]
                self.deviation_target = min(prior_target, ask_low) if prior_direction == "short" else ask_low
            else:
                self.deviation_direction = None
                self.deviation_target = None

        if close_times[-1] == local_now.to_datetime64():
            return decision
        return None

    def on_bar(self, ctx):
        if ctx.timeframe != TIMEFRAME:  # [D1]
            return None
        local_now = ctx.now.tz_convert(NEW_YORK)
        local_date = local_now.date()
        minute = local_now.hour * MINUTES_PER_HOUR + local_now.minute
        position = ctx.position
        p = self.params

        # [X3] 信號日達截止或已跨日，先發市價全平。
        if position is not None and self.signal_date is not None:
            if local_date > self.signal_date or (
                local_date == self.signal_date and minute >= p["session_end_minute"]
            ):
                return Close("日內時限", fraction=1, indicators={
                    "ny_date": local_date.isoformat(),
                    "signal_ny_date": self.signal_date.isoformat(),
                    "ny_minute": minute,
                    "session_end_minute": p["session_end_minute"],
                })

        # [F1] [F2] 以信號根收盤的紐約鐘點過濾。
        if not p["session_start_minute"] <= minute < p["entry_cutoff_minute"]:
            return None
        if local_date != self.session_date:
            self.start_session(local_date)
        decision = self.advance_session(ctx, local_now)

        # [E5] [S2] [X2] 持倉期間保留初始止損止盈，只在空倉且無掛單時判斷開倉。
        if position is not None or ctx.order is not None or decision is None:
            return None
        previous, current, direction, target = decision
        if direction is None:
            return None  # [E2] 信號前須已有同方向偏離段。

        # [E1] 先有觸線，再按方向確認收盤彈回和拒絕形態。
        open_r, high_r, low_r, close_r = current.mid_r
        if not low_r <= current.vwap_r <= high_r:
            return None
        prev_open_r, _, _, prev_close_r = previous.mid_r
        body, lower, upper = candle_ticks(current.mid_r)
        target_r = ctx.round_price(target)
        stop_buffer_price = p["stop_buffer"] * POINT_PRICE

        if direction == "long":
            # [E3] 做多彈回、下影線或看漲吞沒、目標在賣價收盤之上。
            entry_close_r = ctx.round_price(current.ask[-1])
            engulfing = (prev_close_r < prev_open_r and close_r > open_r
                         and open_r <= prev_close_r and close_r >= prev_open_r
                         and (open_r < prev_close_r or close_r > prev_open_r))
            if not (close_r > current.vwap_r and (lower > body or engulfing) and target_r > entry_close_r):
                return None
            # [S1] [S2] [X1] [X2] 指令保留原值，目標取前段買價最高價。
            stop = min(current.vwap, current.bid[2]) - stop_buffer_price
        else:
            # [E4] 做空彈回、上影線或看跌吞沒、目標在買價收盤之下。
            entry_close_r = ctx.round_price(current.bid[-1])
            engulfing = (prev_close_r > prev_open_r and close_r < open_r
                         and open_r >= prev_close_r and close_r <= prev_open_r
                         and (open_r > prev_close_r or close_r < prev_open_r))
            if not (close_r < current.vwap_r and (upper > body or engulfing) and target_r < entry_close_r):
                return None
            # [S1] [S2] [X2] 指令保留原值，目標取前段賣價最低價。
            stop = max(current.vwap, current.ask[1]) + stop_buffer_price

        snapshot = {
            "vwap_method": "ny_session_source_volume_weighted_typical_price",
            "source": self.session_source,
            "ny_minute": minute,
            "session_start_minute": p["session_start_minute"],
            "entry_cutoff_minute": p["entry_cutoff_minute"],
            "target": target,
            "target_r": target_r,
            "stop": stop,
            "stop_buffer_price": stop_buffer_price,
        }
        for bar, suffix, lengths in ((current, "", (body, lower, upper)),
                                     (previous, "_prev", candle_ticks(previous.mid_r))):
            for key, raw, rounded in zip(("mid_open", "mid_high", "mid_low", "mid_close", "vwap"),
                                         (*bar.mid, bar.vwap), (*bar.mid_r, bar.vwap_r)):
                snapshot[key + suffix] = raw
                snapshot[key + suffix + "_r"] = rounded
            for key, raw, ticks in zip(("body", "lower_wick", "upper_wick"), candle_lengths(bar.mid), lengths):
                snapshot[key + suffix] = raw
                snapshot[key + suffix + "_r"] = ticks * QUOTE_STEP
                snapshot[key + suffix + "_ticks"] = ticks
            snapshot["volume" + suffix] = bar.volume
            snapshot["cumulative_volume" + suffix] = bar.cumulative_volume
            for keys, prices in ((BID_COLUMNS[1:], bar.bid[1:]), (ASK_COLUMNS[1:], bar.ask[1:])):
                for key, raw in zip(keys, prices):
                    snapshot[key + suffix] = raw
                    snapshot[key + suffix + "_r"] = ctx.round_price(raw)

        self.signal_date = local_date  # [X3] 以發出信號的日期計算期限。
        # [E5] [P1] 成交時點與基礎倉位由引擎處理。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=p["size_factor"])
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
