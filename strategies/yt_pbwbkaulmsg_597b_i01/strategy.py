"""日線開盤清掃與吞沒突破，逐條實現同目錄規則單。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "day_hour": 22,
    "trend_days": 3,
    "structure_bars": 3,
    "stop_buffer": 1,
    "reward_r": 3.0,
    "size_factor": 1.0,
    "intraday_history": 600,
}
RANGES = {'trend_days': (3, 5), 'structure_bars': (2, 5), 'stop_buffer': (1, 5), 'reward_r': (2.5, 3.5), 'size_factor': (0.5, 1.0)}

# [S2] 基本信息指定每點價格，並非可調參數。
POINT_PRICE = 0.01


class Strategy:
    title = "日線開盤清掃與吞沒突破"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            bounds = RANGES.get(name)
            if bounds is None:
                if isinstance(default, bool):
                    valid = isinstance(value, bool) and value == default
                else:
                    valid = (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and value == default
                    )
                if not valid:
                    raise ValueError(f"{name} 固定為 {default}")
                self.params[name] = default
                continue

            lower, upper = bounds
            integer_range = isinstance(lower, int) and isinstance(upper, int)
            allowed_types = (int,) if integer_range else (int, float)
            if isinstance(value, bool) or not isinstance(value, allowed_types):
                raise ValueError(f"{name} 的型別不符")
            if not lower <= value <= upper:
                raise ValueError(f"{name} 必須介於 {lower} 與 {upper} 之間")

        # [D2] 僅由首次判定時刻建立啟動交易日。
        self.startup_day = None
        # [E3] 每根 C 僅判定一次，包括持倉期間出現的 C。
        self.last_signal_time = None

    def on_bar(self, ctx):
        # [D1] 判定週期固定為 M5。
        if ctx.timeframe != "M5":
            raise ValueError("本策略判定週期固定為 M5")
        p = self.params
        now = ctx.now
        local_now = now.tz_convert("Europe/London")
        # [D2] 使用當地日曆與鐘點，夏令切換時仍以當地整點分日。
        day = local_now.date().toordinal() - int(local_now.hour < p["day_hour"])
        if self.startup_day is None:
            self.startup_day = day
        if day == self.startup_day:
            return None

        # [E3] 包括持倉時刻在內，同一收盤時刻不重複處理。
        if now == self.last_signal_time:
            return None
        self.last_signal_time = now

        # [F3] [S2] [X2] 持倉時保持原止損止盈，等待引擎出場。
        if ctx.position is not None or ctx.order is not None:
            return None

        # [D1] [D2] 僅使用當日已收盤 M5，窗口由參數表指定。
        bars = ctx.bars("M5", p["intraday_history"])
        if bars.empty:
            return None
        local_open = bars["open_time"].dt.tz_convert("Europe/London")
        open_days = local_open.dt.date.map(lambda date: date.toordinal())
        open_days = open_days - (local_open.dt.hour < p["day_hour"]).astype(int)
        today = bars.loc[(open_days == day) & (bars["close_time"] <= now)]
        # [F3] [D4] [D5] B、結構窗口與 C 全部必須在本交易日。
        if len(today) < max(p["structure_bars"] + 1, 2):
            return None
        signal_time = today["close_time"].iloc[-1]
        # [E3] [E4] 只在本根剛收盤時判定，日界前舊棒不追單。
        if signal_time != now:
            return None

        # [D3] [F1] [F2] 趨勢每次重新讀取已收盤平台 D1。
        daily = ctx.bars("D1", p["trend_days"])
        daily = daily.loc[daily["close_time"] <= now]
        if len(daily) < p["trend_days"]:
            return None
        trend_close = ((daily["bid_close"] + daily["ask_close"]) / 2).to_numpy()
        r = ctx.round_price
        trend_r = np.array([r(value) for value in trend_close])
        rising = bool(np.all(trend_r[1:] > trend_r[:-1]))
        falling = bool(np.all(trend_r[1:] < trend_r[:-1]))
        if not (rising or falling):
            return None

        # [D1] 所有形態、結構及開盤參考價均為中間價，先取整再比較。
        mid = {
            field: ((today[f"bid_{field}"] + today[f"ask_{field}"]) / 2).to_numpy()
            for field in ("open", "high", "low", "close")
        }
        rounded = {
            field: np.array([r(value) for value in values])
            for field, values in mid.items()
        }
        open_r, close_r = rounded["open"], rounded["close"]
        # [D2] 啟動日已跳過，窗口覆蓋整日，首根實存棒提供日開盤。
        day_open = float(mid["open"][0])
        day_open_r = r(day_open)

        # [D5] [E1] 清掃只看 C 前的本日歷史，資格不因交易清除。
        sweep_low = float(np.min(mid["low"][:-1]))
        sweep_high = float(np.max(mid["high"][:-1]))
        sweep_low_r, sweep_high_r = r(sweep_low), r(sweep_high)
        swept_long = sweep_low_r < day_open_r
        swept_short = sweep_high_r > day_open_r
        # [D5] [E2] 結構含 B、不含 C。
        structure = slice(-p["structure_bars"] - 1, -1)
        structure_high = float(np.max(mid["high"][structure]))
        structure_low = float(np.min(mid["low"][structure]))
        structure_high_r, structure_low_r = r(structure_high), r(structure_low)

        # [D4] [E2] 異色實體吞沒，端點可相等，十字線不成立。
        bullish = (
            close_r[-2] < open_r[-2]
            and close_r[-1] > open_r[-1]
            and open_r[-1] <= close_r[-2]
            and close_r[-1] >= open_r[-2]
        )
        bearish = (
            close_r[-2] > open_r[-2]
            and close_r[-1] < open_r[-1]
            and open_r[-1] >= close_r[-2]
            and close_r[-1] <= open_r[-2]
        )
        # [E3] [F1] [F2] 清掃逆趨勢，吞沒與嚴格結構突破順趨勢。
        long_signal = rising and swept_long and bullish and close_r[-1] > structure_high_r
        short_signal = falling and swept_short and bearish and close_r[-1] < structure_low_r
        if not (long_signal or short_signal):
            return None

        # [S1] [S2] 以取整值選 B/C 極值，相等選 B，公式代入原值。
        if long_signal:
            base_index = -2 if rounded["low"][-2] <= rounded["low"][-1] else -1
            base = float(mid["low"][base_index])
            stop = base - p["stop_buffer"] * POINT_PRICE
            direction = "long"
        else:
            base_index = -2 if rounded["high"][-2] >= rounded["high"][-1] else -1
            base = float(mid["high"][base_index])
            stop = base + p["stop_buffer"] * POINT_PRICE
            direction = "short"
        # [F3] 止損與 C 收盤的嚴格側向比較也使用取整值。
        stop_r = r(stop)
        if (long_signal and stop_r >= close_r[-1]) or (short_signal and stop_r <= close_r[-1]):
            return None

        # [X1] [X2] 參考 C 原始收盤，止盈止損均提交原值且不再修改。
        reference = float(mid["close"][-1])
        sign = 1 if long_signal else -1
        risk = sign * (reference - stop)
        target = reference + sign * p["reward_r"] * risk

        # [D1] [D3] [D4] [D5] [F3] [S2] 核對快照只記錄判定輸入。
        snapshot = {}
        for field in mid:
            snapshot[field] = float(mid[field][-1])
            snapshot[f"{field}_r"] = float(rounded[field][-1])
            snapshot[f"{field}_prev"] = float(mid[field][-2])
            snapshot[f"{field}_prev_r"] = float(rounded[field][-2])
        for offset in range(p["trend_days"]):
            suffix = "" if offset == 0 else "_prev" if offset == 1 else f"_prev_{offset}"
            snapshot[f"trend_close{suffix}"] = float(trend_close[-1 - offset])
            snapshot[f"trend_close{suffix}_r"] = float(trend_r[-1 - offset])
        for name, value in (
            ("day_open", day_open),
            ("sweep_low", sweep_low),
            ("sweep_high", sweep_high),
            ("structure_high", structure_high),
            ("structure_low", structure_low),
            ("stop_base", base),
            ("stop", stop),
        ):
            snapshot[name] = value
            snapshot[f"{name}_r"] = r(value)
        snapshot["risk"] = risk
        snapshot["target"] = target

        # [E4] [P1] 收盤發市價開倉，使用平台基礎倉位比例。
        return Open(
            direction=direction,
            stop=stop,
            target=target,
            size_factor=p["size_factor"],
            indicators=snapshot,
        )
# fx-generated-engine-sha256: 365690eca8fd066048f9f5ddd23828360b1acad967738bbaa3b4691a5bc8684c
