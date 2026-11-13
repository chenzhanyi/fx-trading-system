"""日線唐奇安通道突破與 Wilder ATR 追蹤止損。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Close, Modify, Open


DEFAULTS = {
    "channel_period": 20,
    "atr_period": 14,
    "atr_multiple": 3,
    "size_factor": 1,
}


class Strategy:
    title = "日線唐奇安通道突破與 ATR 追蹤止損"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, value in self.params.items():
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")
            self.params[name] = DEFAULTS[name]

        # [D2] ATR 跨空倉及持倉連續保存。
        self.atr_value = None
        self.atr_time = None
        # [D3] 持倉期極值按實際開倉時刻識別及清除。
        self.entry_time = None
        self.extreme_time = None
        self.highest = None
        self.lowest = None
        self.decision_time = None
        # 核對快照獨立保存，不用於交易判斷。
        self.previous_values = {}

    def snapshot(self, ctx, values):
        result = {}
        for name, value in values.items():
            previous = self.previous_values.get(name)
            result[name] = value
            result[name + "_r"] = ctx.round_price(value) if value is not None else None
            result[name + "_prev"] = previous
            result[name + "_prev_r"] = (
                ctx.round_price(previous) if previous is not None else None
            )
        self.previous_values = values.copy()
        return result

    def on_bar(self, ctx):
        # [E1] [E2] [D3] 僅在平台 D1 實際收盤判定一次。
        if ctx.timeframe != "D1":
            raise ValueError("本策略的判定週期固定為 D1")
        p = self.params
        need = max(p["channel_period"], p["atr_period"]) + 1
        bars = ctx.bars("D1", need)
        if len(bars) == 0:
            return None
        now = bars["close_time"].iloc[-1]
        if now != ctx.now or now == self.decision_time:
            return None
        self.decision_time = now
        mid = {
            field: ((bars["bid_" + field] + bars["ask_" + field]) / 2).to_numpy()
            for field in ("high", "low", "close")
        }
        high, low, close = mid["high"], mid["low"], mid["close"]
        values = {"close": float(close[-1]), "atr": None, "tr": None,
                  "upper": None, "lower": None, "highest": None, "lowest": None,
                  "candidate": None, "stop": None}

        # [D2] 首次僅以最近 atr_period + 1 根初始化 Wilder ATR。
        if len(bars) >= p["atr_period"] + 1:
            tr = np.maximum(
                high[1:] - low[1:],
                np.maximum(np.abs(high[1:] - close[:-1]),
                           np.abs(low[1:] - close[:-1])),
            )
            values["tr"] = float(tr[-1])
            if self.atr_value is None:
                self.atr_value = float(tr[-p["atr_period"]:].mean())
                self.atr_time = now
            else:
                # [D2] 每根新收盤日線依原精度遞推，空倉也更新。
                new_rows = (bars["close_time"].iloc[1:] > self.atr_time).to_numpy()
                for true_range in tr[new_rows]:
                    self.atr_value = (
                        self.atr_value * (p["atr_period"] - 1) + float(true_range)
                    ) / p["atr_period"]
                self.atr_time = now
        values["atr"] = self.atr_value

        # [D1] 通道用信號日之前的 channel_period 根原精度高低價。
        if len(bars) >= p["channel_period"] + 1:
            values["upper"] = float(high[-p["channel_period"] - 1:-1].max())
            values["lower"] = float(low[-p["channel_period"] - 1:-1].min())

        # [D3] 平倉後清除極值，新倉以實際入場所在的完整 D1 起算。
        pos = ctx.position
        if pos is None or pos.entry_time != self.entry_time:
            self.entry_time = pos.entry_time if pos is not None else None
            self.highest = None
            self.lowest = None
            self.extreme_time = None
        if pos is not None:
            held = bars["close_time"] > pos.entry_time
            if self.extreme_time is not None:
                held = held & (bars["close_time"] > self.extreme_time)
            held = held.to_numpy()
            if held.any():
                highest = float(high[held].max())
                lowest = float(low[held].min())
                self.highest = highest if self.highest is None else max(self.highest, highest)
                self.lowest = lowest if self.lowest is None else min(self.lowest, lowest)
                self.extreme_time = now
            values["highest"] = self.highest
            values["lowest"] = self.lowest
            values["stop"] = float(pos.stop)

        # [D3] 資料不足或 ATR 未初始化、不大於零，沿用原止損。
        if (len(bars) < need or self.atr_value is None
                or not self.atr_value > 0):
            self.snapshot(ctx, values)
            return None

        # [S1] [S2] [S3] ATR 距離及止損公式保留原精度。
        distance = p["atr_multiple"] * self.atr_value
        if pos is not None:
            # [E3] 持倉僅管理止損，所有入場信號忽略。
            if self.highest is None or self.lowest is None:  # [D3]
                self.snapshot(ctx, values)
                return None
            candidate = (self.highest - distance if pos.direction == "long"
                         else self.lowest + distance)  # [S3] [X1]
            values["candidate"] = candidate
            # [D4] [S3] 取整後嚴格收緊，相等不改。
            candidate_r = ctx.round_price(candidate)
            stop_r = ctx.round_price(pos.stop)
            tighter = (candidate_r > stop_r if pos.direction == "long"
                       else candidate_r < stop_r)
            close_r = ctx.round_price(close[-1])
            snap = self.snapshot(ctx, values)
            if not tighter:
                return None
            # [D4] [S4] 收盤已穿越收緊後的候選線，下一可成交時刻全平。
            crossed = (close_r <= candidate_r if pos.direction == "long"
                       else close_r >= candidate_r)
            if crossed:
                return Close("收盤穿越候選追蹤止損", indicators=snap)
            return Modify(stop=candidate)  # [S3] [S4] [X1] 提交原值。

        # [D4] [E1] [E2] 收盤嚴格突破，無需前一根位於通道內。
        close_r = ctx.round_price(close[-1])
        upper_r = ctx.round_price(values["upper"])
        lower_r = ctx.round_price(values["lower"])
        long_signal = close_r > upper_r
        short_signal = close_r < lower_r
        snap = self.snapshot(ctx, values)
        # [E3] [S2] [X1] [P1] 空倉市價入場，信號收盤錨定止損，無止盈。
        if long_signal:
            return Open("long", stop=float(close[-1]) - distance,
                        size_factor=p["size_factor"], indicators=snap)
        if short_signal:
            return Open("short", stop=float(close[-1]) + distance,
                        size_factor=p["size_factor"], indicators=snap)
        return None
