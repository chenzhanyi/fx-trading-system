"""日線肯特納通道回撤與 RSI，逐條依規則單實作。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import sma


DEFAULTS = {
    "trend_period": 200,
    "channel_period": 20,
    "channel_multiplier": 1.5,
    "rsi_period": 14,
    "rsi_lower": 30,
    "rsi_upper": 70,
    "atr_period": 14,
    "stop_atr_multiplier": 1,
    "reward_ratio": 2,
    "position_fraction": 1,
}

# [D4] RSI 公式明定的算法常數。
RSI_SCALE = 100
RSI_FLAT = 50


def wilder(values, period):
    # [D4] 首 period 個有效輸入均值作種子，其後按 Wilder 公式遞推。
    result = np.full(len(values), np.nan)
    result[period - 1] = np.mean(values[:period])
    for index in range(period, len(values)):
        result[index] = (
            result[index - 1] * (period - 1) + values[index]
        ) / period
    return result


class Strategy:
    title = "日線肯特納通道回撤與 RSI 策略"

    def __init__(self, **params):
        # [D2] 參數表全部固定，構造時逐項驗證。
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"doc_cdea_i01 沒有參數 {sorted(unknown)}")
        for name, value in params.items():
            if isinstance(value, bool) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}，收到 {value!r}")
        self.params = DEFAULTS.copy()
        # [D5] 候選只保存已看到的觸軌日期及原始極值。
        self.candidate = None
        self.touch_time = None
        self.extreme = None

    def clear_candidate(self):
        # [D5] [E3] [E4] 趨勢失效、持倉或消耗交叉後清除候選。
        self.candidate = None
        self.touch_time = None
        self.extreme = None

    def on_bar(self, ctx):
        # [E3] [E4] [F2] [S2] [S3] [X2] 持倉時清除候選，固定止損止盈。
        if ctx.position is not None:
            self.clear_candidate()
            return None

        p = self.params
        # [D1] [D4] 僅使用已收盤 D1 的指定固定窗口。
        need = max(
            p["trend_period"], p["channel_period"],
            p["atr_period"] + 1, p["rsi_period"] + 1,
        ) + 1
        bars = ctx.bars("D1", need)
        if len(bars) < need:
            return None
        # [D3] 中間價 OHLC。
        mid = {
            name: ((bars[f"bid_{name}"] + bars[f"ask_{name}"]) / 2).to_numpy()
            for name in ("open", "high", "low", "close")
        }
        close, high, low = mid["close"], mid["high"], mid["low"]
        # [D2] [D4] 所有可計算指標按窗口時間順序現算。
        trend = sma(close, p["trend_period"])
        ema = np.full(len(close), np.nan)
        period = p["channel_period"]
        ema[period - 1] = np.mean(close[:period])
        weight = 2 / (period + 1)
        for index in range(period, len(close)):
            ema[index] = weight * close[index] + (1 - weight) * ema[index - 1]

        tr = np.maximum(
            high[1:] - low[1:],
            np.maximum(np.abs(high[1:] - close[:-1]), np.abs(low[1:] - close[:-1])),
        )
        atr = np.concatenate(([np.nan], wilder(tr, p["atr_period"])))
        upper = ema + p["channel_multiplier"] * atr
        lower = ema - p["channel_multiplier"] * atr
        change = np.diff(close)
        gain = wilder(np.maximum(change, 0), p["rsi_period"])
        loss = wilder(np.maximum(-change, 0), p["rsi_period"])
        rsi_changes = np.full(len(change), np.nan)
        positive_loss = loss > 0
        rsi_changes[positive_loss] = RSI_SCALE - RSI_SCALE / (
            1 + gain[positive_loss] / loss[positive_loss]
        )
        rsi_changes[(loss == 0) & (gain > 0)] = RSI_SCALE
        rsi_changes[(loss == 0) & (gain == 0)] = RSI_FLAT
        rsi = np.concatenate(([np.nan], rsi_changes))

        # [D3] 所有價格比較只用取整值，RSI 比較用原值。
        r = ctx.round_price
        close_r, trend_r = r(close[-1]), r(trend[-1])
        high_r, low_r = r(high[-1]), r(low[-1])
        upper_r, lower_r = r(upper[-1]), r(lower[-1])
        # [F1] [F2] 當日嚴格趨勢比較，相等時兩方向均無效。
        direction = None
        if close_r > trend_r:
            direction = "long"
        elif close_r < trend_r:
            direction = "short"
        if self.candidate != direction:
            self.clear_candidate()
        if direction is None:
            return None

        # [E1] [E2] [E3] 同日觸下軌且 RSI 嚴格低於門檻。
        long_touch = (
            direction == "long" and low_r <= lower_r and rsi[-1] < p["rsi_lower"]
        )
        # [E4] 同日觸上軌且 RSI 嚴格高於門檻。
        short_touch = (
            direction == "short" and high_r >= upper_r and rsi[-1] > p["rsi_upper"]
        )
        if self.candidate is None:
            if not (long_touch or short_touch):
                return None
            # [D5] 首次合格觸軌建立候選，重觸不重置。
            self.candidate = direction
            self.touch_time = bars["close_time"].iloc[-1]
            self.extreme = float(low[-1] if direction == "long" else high[-1])

        # [D3] [D5] [E3] [E4] 先更新含觸發日在內的區間極值，保留原值。
        extreme_before = self.extreme
        if direction == "long" and low_r < r(self.extreme):
            self.extreme = float(low[-1])
        elif direction == "short" and high_r > r(self.extreme):
            self.extreme = float(high[-1])

        # [E1] [E3] [E4] 前根含等號，當根嚴格跨越原始 RSI 門檻。
        long_cross = (
            direction == "long"
            and rsi[-2] <= p["rsi_lower"] < rsi[-1]
        )
        short_cross = (
            direction == "short"
            and rsi[-2] >= p["rsi_upper"] > rsi[-1]
        )
        if not (long_cross or short_cross):
            return None

        # [S1] [S2] [S3] 止損用候選原始極值及信號日 ATR，提交原值。
        side = 1 if direction == "long" else -1
        stop = self.extreme - side * p["stop_atr_multiplier"] * atr[-1]
        stop_r = r(stop)
        # [F3] 交叉即消耗候選，參考風險須在取整比較後嚴格為正。
        valid_stop = close_r > stop_r if direction == "long" else close_r < stop_r

        # 快照只記錄，不參與判斷。RSI 的 _r 僅作核對展示，判斷使用原值。
        snapshot = {}
        for name, values in {
            **mid, "sma": trend, "ema": ema, "atr": atr,
            "upper": upper, "lower": lower, "rsi": rsi,
        }.items():
            snapshot[name] = float(values[-1])
            snapshot[f"{name}_r"] = r(values[-1])
            snapshot[f"{name}_prev"] = float(values[-2])
            snapshot[f"{name}_prev_r"] = r(values[-2])
        snapshot.update({
            "extreme": self.extreme,
            "extreme_r": r(self.extreme),
            "extreme_prev": extreme_before,
            "extreme_prev_r": r(extreme_before),
            "stop": float(stop), "stop_r": stop_r,
            "rsi_lower": p["rsi_lower"], "rsi_lower_r": r(p["rsi_lower"]),
            "rsi_upper": p["rsi_upper"], "rsi_upper_r": r(p["rsi_upper"]),
            "touch_time": self.touch_time.isoformat(),
        })
        self.clear_candidate()
        if not valid_stop:
            return None
        # [X1] [X2] 固定止盈以原始信號收盤及原始參考風險計算。
        risk = side * (close[-1] - stop)
        target = close[-1] + side * p["reward_ratio"] * risk
        snapshot.update({"target": float(target), "target_r": r(target)})
        # [E1] [E3] [E4] [P1] 市價入場使用規定的基礎倉位比例。
        return Open(
            direction, stop=float(stop), target=float(target),
            size_factor=p["position_fraction"], indicators=snapshot,
        )
