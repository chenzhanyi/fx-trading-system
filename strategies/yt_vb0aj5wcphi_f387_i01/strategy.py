"""按規則單實作 H1 EMA、RSI 與 MACD 順勢策略。"""

import math
from dataclasses import dataclass

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import ema, rma


DEFAULTS = {
    "ema_period": 50,
    "rsi_period": 14,
    "rsi_mid": 50,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "use_candle_confirmation": True,
    "swing_lookback": 20,
    "swing_flank": 2,
    "reward_multiple": 1.5,
    "size_factor": 1,
}


class Smoother:
    """逐根延續指標庫的 EMA 或 Wilder 平滑。"""

    def __init__(self, period, wilder=False):
        self.period = period
        self.seed_series = rma if wilder else ema
        self.alpha = 1 / period if wilder else 2 / (period + 1)
        self.samples = []
        self.value = math.nan

    def advance(self, value):
        # [D2] 缺值重置，以首段連續有效輸入建立 SMA 種子。
        if math.isnan(value):
            self.samples.clear()
            self.value = math.nan
        elif math.isnan(self.value):
            self.samples.append(value)
            if len(self.samples) == self.period:
                self.value = float(self.seed_series(np.asarray(self.samples), self.period)[-1])
                self.samples.clear()
        else:
            self.value = self.alpha * value + (1 - self.alpha) * self.value
        return self.value


@dataclass(frozen=True)
class IndicatorValues:
    close: float = math.nan
    ema: float = math.nan
    rsi: float = math.nan
    macd: float = math.nan
    signal: float = math.nan


def price_column(bars, column):
    return bars[column].to_numpy(dtype=float, na_value=np.nan)


def midpoint(bars, bid_column, ask_column, start):
    # [D1] 同一根 K 線的兩側報價取算術平均。
    bid_values = price_column(bars, bid_column)[start:]
    ask_values = price_column(bars, ask_column)[start:]
    return (bid_values + ask_values) / 2


def round_value(value, round_price):
    # [D1] 缺值保留為不可比較的值，其餘由平台取整。
    return round_price(value) if math.isfinite(value) else math.nan


def candle_confirmation(bars, current_close_r, previous_close_r, direction, round_price):
    # [D4] 形態以兩根中間價的取整值判定。
    mid_open = midpoint(bars, "bid_open", "ask_open", -2)
    current_open_r = round_value(mid_open[-1], round_price)
    previous_open_r = round_value(mid_open[-2], round_price)
    candle_values = {"mid_open": mid_open}

    if direction == "short":
        # [F6]
        bearish_engulfing = (
            previous_close_r > previous_open_r
            and current_close_r < current_open_r
            and current_open_r >= previous_close_r
            and current_close_r <= previous_open_r
            and (current_open_r > previous_close_r or current_close_r < previous_open_r)
        )
        return bearish_engulfing, candle_values

    mid_high = midpoint(bars, "bid_high", "ask_high", -2)
    mid_low = midpoint(bars, "bid_low", "ask_low", -2)
    current_high_r = round_value(mid_high[-1], round_price)
    current_low_r = round_value(mid_low[-1], round_price)
    candle_values.update(mid_high=mid_high, mid_low=mid_low)
    # [F5]
    bullish_engulfing = (
        previous_close_r < previous_open_r
        and current_close_r > current_open_r
        and current_open_r <= previous_close_r
        and current_close_r >= previous_open_r
        and (current_open_r < previous_close_r or current_close_r > previous_open_r)
    )
    wickless_bullish = (
        current_close_r > current_open_r
        and current_open_r == current_low_r
        and current_close_r == current_high_r
    )
    return bullish_engulfing or wickless_bullish, candle_values


def select_stop(extremes_r, signal_close_r, flank, direction):
    # [S1] 只比較兩側確認根都在窗口內的候選根，優先取最近的合格擺點。
    beyond = np.less if direction == "long" else np.greater
    windows = np.lib.stride_tricks.sliding_window_view(extremes_r, 2 * flank + 1)
    centers = windows[:, flank]
    pivots = np.flatnonzero(
        beyond(centers, signal_close_r)
        & beyond(centers[:, None], windows[:, :flank]).all(axis=1)
        & beyond(centers[:, None], windows[:, flank + 1:]).all(axis=1)
    )
    if pivots.size:
        return int(pivots[-1]) + flank, "swing"

    # [S1] 回退至方向正確的窗口極值，以最新到最舊的順序解決並列。
    eligible = np.flatnonzero(beyond(extremes_r, signal_close_r))[::-1]
    if not eligible.size:
        return None, None
    best = np.argmin if direction == "long" else np.argmax
    return int(eligible[best(extremes_r[eligible])]), "window_extreme"


def record_value(snapshot, key, value, round_price):
    if math.isfinite(value):
        snapshot[key] = float(value)
        snapshot[f"{key}_r"] = round_price(value)
    else:
        snapshot[key] = None
        snapshot[f"{key}_r"] = None


def record_pair(snapshot, key, current, previous, round_price):
    record_value(snapshot, key, current, round_price)
    record_value(snapshot, f"{key}_prev", previous, round_price)


class Strategy:
    def __init__(self, **params):
        unknown = params.keys() - DEFAULTS.keys()
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        values = DEFAULTS.copy()
        for name, value in params.items():
            default = DEFAULTS[name]
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必須是布林值")
                values[name] = value
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}")

        self.params = values
        self.initial_lookback = max(
            values["ema_period"], values["rsi_period"] + 1,
            max(values["macd_fast"], values["macd_slow"]) + values["macd_signal"],
            values["swing_lookback"], 2,
        )
        # [D2] 量尺上界為固定中值的兩倍。
        self.rsi_scale = 2 * DEFAULTS["rsi_mid"]
        self.trend = Smoother(values["ema_period"])
        self.average_gain = Smoother(values["rsi_period"], wilder=True)
        self.average_loss = Smoother(values["rsi_period"], wilder=True)
        self.fast = Smoother(values["macd_fast"])
        self.slow = Smoother(values["macd_slow"])
        self.signal = Smoother(values["macd_signal"])
        self.latest = IndicatorValues()
        self.previous = IndicatorValues()
        self.last_close_time = None

    def advance_indicators(self, mid_close):
        # [D2] 使用原值遞推。缺少任一相鄰收盤價時，該次變動也是缺值。
        delta = mid_close - self.latest.close
        gain = self.average_gain.advance(max(delta, 0))
        loss = self.average_loss.advance(max(-delta, 0))
        total = gain + loss
        rsi_value = self.rsi_scale / 2 if total == 0 else gain / total * self.rsi_scale
        macd_value = self.fast.advance(mid_close) - self.slow.advance(mid_close)
        self.previous = self.latest
        self.latest = IndicatorValues(
            close=mid_close,
            ema=self.trend.advance(mid_close),
            rsi=rsi_value,
            macd=macd_value,
            signal=self.signal.advance(macd_value),
        )

    def on_bar(self, ctx):
        # [D1] 判定與回看都使用 XAUUSD 已收盤 H1 K 線。
        if ctx.symbol != "XAUUSD" or ctx.timeframe != "H1":
            return None
        need = self.initial_lookback if self.last_close_time is None else 2
        bars = ctx.bars("H1", need)
        if len(bars) == 0:
            return None
        close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
        start = 0
        if self.last_close_time is not None:
            if self.last_close_time < close_times[0]:
                bars = ctx.bars("H1", self.initial_lookback)
                close_times = bars["close_time"].to_numpy(dtype="datetime64[ns]")
            start = close_times.searchsorted(self.last_close_time, side="right")
        if start == len(close_times):
            return None

        # [D2] 初次從回看最早一根開始，後續僅推進新收盤的 K 線。
        for mid_close in midpoint(bars, "bid_close", "ask_close", start):
            self.advance_indicators(float(mid_close))
        self.last_close_time = close_times[-1]
        if self.last_close_time != ctx.now.to_datetime64():              # [D1]
            return None
        if ctx.position is not None:                                    # [E3]
            return None

        current, previous = self.latest, self.previous
        required = (current.close, current.ema, current.rsi, current.macd,
                    current.signal, previous.macd, previous.signal)
        if not all(math.isfinite(value) for value in required):           # [D2]
            return None

        round_price = ctx.round_price
        macd_r, signal_r = round_price(current.macd), round_price(current.signal)
        macd_prev_r, signal_prev_r = round_price(previous.macd), round_price(previous.signal)
        # [D3] 前一根可相等，信號根須嚴格穿越。
        crosses_up = macd_prev_r <= signal_prev_r and macd_r > signal_r   # [E1]
        crosses_down = macd_prev_r >= signal_prev_r and macd_r < signal_r # [E2]
        if not (crosses_up or crosses_down):
            return None

        p = self.params
        close_r, ema_r = round_price(current.close), round_price(current.ema)
        rsi_r, rsi_mid_r = round_price(current.rsi), round_price(p["rsi_mid"])
        if crosses_up:
            if not (
                close_r > ema_r                                         # [F1]
                and rsi_r > rsi_mid_r                                   # [F2]
            ):
                return None
            direction = "long"
            extreme_col, stop_close_col, entry_col = "bid_low", "bid_close", "ask_close"
        else:
            if not (
                close_r < ema_r                                         # [F3]
                and rsi_r < rsi_mid_r                                   # [F4]
            ):
                return None
            direction = "short"
            extreme_col, stop_close_col, entry_col = "ask_high", "ask_close", "bid_close"

        candle_values = {}
        if p["use_candle_confirmation"]:                               # [F7]
            previous_close_r = round_value(previous.close, round_price)
            confirmed, candle_values = candle_confirmation(
                bars, close_r, previous_close_r, direction, round_price,
            )
            if not confirmed:
                return None

        # [S1] 只在入場組合通過後搜尋固定大小的止損窗口。
        lookback = p["swing_lookback"]
        window = bars if len(bars) >= lookback else ctx.bars("H1", lookback)
        if len(window) < lookback:
            return None
        stop_closes = price_column(window, stop_close_col)[-2:]
        extremes = price_column(window, extreme_col)[-lookback:]
        extremes_r = np.asarray([round_value(value, round_price) for value in extremes])
        stop_index, stop_method = select_stop(
            extremes_r, round_value(stop_closes[-1], round_price), p["swing_flank"], direction,
        )
        if stop_index is None:
            return None
        stop = float(extremes[stop_index])

        # [X1] 風險距離與固定止盈按信號根入場參考價及止損原值計算。
        entry_closes = price_column(window, entry_col)[-2:]
        reference = float(entry_closes[-1])
        sign = 1 if direction == "long" else -1
        risk = sign * (reference - stop)
        if not math.isfinite(reference) or not math.isfinite(risk) or risk <= 0:
            return None
        target = reference + sign * p["reward_multiple"] * risk
        if not math.isfinite(target):
            return None

        snapshot = {
            "ema_seed": "sma", "macd_seed": "sma", "rsi_seed": "sma", "rsi_smoothing": "wilder",
            "stop_method": stop_method, "stop_bars_ago": lookback - 1 - stop_index,
        }
        for key, current_value, previous_value in (
            ("mid_close", current.close, previous.close),
            ("ema", current.ema, previous.ema),
            ("rsi", current.rsi, previous.rsi),
            ("rsi_mid", p["rsi_mid"], p["rsi_mid"]),
            ("macd", current.macd, previous.macd),
            ("macd_signal", current.signal, previous.signal),
            (stop_close_col, stop_closes[-1], stop_closes[-2]),
            (entry_col, entry_closes[-1], entry_closes[-2]),
        ):
            record_pair(snapshot, key, current_value, previous_value, round_price)
        for key, values in candle_values.items():
            record_pair(snapshot, key, values[-1], values[-2], round_price)
        record_pair(snapshot, extreme_col, extremes[-1], extremes[-2], round_price)
        for lag, value in enumerate(extremes[:-2][::-1], start=2):
            record_value(snapshot, f"{extreme_col}_lag_{lag}", value, round_price)
        record_value(snapshot, "stop", stop, round_price)
        record_value(snapshot, "risk_distance", risk, round_price)

        # [E3] 市價開倉，由引擎執行初始止損與固定止盈。
        return Open(
            direction, stop=stop, target=target, indicators=snapshot,
            size_factor=p["size_factor"],                               # [P1]
        )
