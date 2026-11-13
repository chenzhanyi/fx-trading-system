"""H4 均線回撤與 MACD 零軸交叉；規則單為唯一交易依據。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "trend_period": 200,
    "pullback_period": 50,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "atr_period": 14,
    "atr_multiple": 1.5,
    "reward_multiple": 2,
    "history_bars": 600,
    "position_fraction": 1,
}


def seeded_smooth(values, period, weight):
    # [D3] 窗口起始的 period 個值以簡單平均初始化，再遞推。
    result = np.full(len(values), np.nan)
    result[period - 1] = np.mean(values[:period])
    for i in range(period, len(values)):
        result[i] = weight * values[i] + (1 - weight) * result[i - 1]
    return result


def ema(values, period):
    # [D3] EMA 新值權重二除以週期加一。
    return seeded_smooth(values, period, 2 / (period + 1))


class Strategy:
    title = "H4 均線回撤與 MACD 零軸交叉波段策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            default = DEFAULTS[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != default):
                raise ValueError(f"{name} 固定為 {default}")
        # [D5] 初始不追溯歷史等待形態；兩個方向各自記錄狀態和原始極值。
        self.states = {"long": "breakout", "short": "breakout"}
        self.extremes = {"long": None, "short": None}

    def reset(self, direction):
        # [D5] 清空對應方向的形態與回撤區間。
        self.states[direction] = "breakout"
        self.extremes[direction] = None

    def on_bar(self, ctx):
        # [D5] [X2] [S2] 持倉中維持等待突破，不改止損、止盈或發出平倉。
        if ctx.position is not None:
            self.reset("long")
            self.reset("short")
            return None

        p = self.params
        # [D1] [D3] 固定 H4，額外最前一根只供首個 TR 的前收盤。
        bars = ctx.bars("H4", p["history_bars"] + 1)
        if len(bars) < p["history_bars"] + 1:
            return None
        mid = {
            field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
            for field in ("high", "low", "close")
        }
        high, low, close = (mid[field][1:] for field in ("high", "low", "close"))
        # [D1] [D3] 每次在當次固定窗口重新初始化兩條 EMA。
        trend = ema(close, p["trend_period"])
        pullback = ema(close, p["pullback_period"])
        # [D2] [D3] 兩條 EMA 均有效後才初始化 MACD 信號 EMA。
        macd = ema(close, p["macd_fast"]) - ema(close, p["macd_slow"])
        first_macd = max(p["macd_fast"], p["macd_slow"]) - 1
        signal = np.full(len(close), np.nan)
        signal[first_macd:] = ema(macd[first_macd:], p["macd_signal"])
        histogram = macd - signal
        # [D2] [D3] 首個 TR 也使用窗口外的前收盤；ATR 為 Wilder 平滑。
        tr = np.maximum(high - low, np.maximum(
            np.abs(high - mid["close"][:-1]),
            np.abs(low - mid["close"][:-1]),
        ))
        atr = seeded_smooth(tr, p["atr_period"], 1 / p["atr_period"])

        # [D4] 所有信號比較先取整，快照僅供記錄，不參與判斷。
        r = ctx.round_price
        close_r, close_prev_r = r(close[-1]), r(close[-2])
        pullback_r, pullback_prev_r = r(pullback[-1]), r(pullback[-2])
        trend_r = r(trend[-1])
        high_r, low_r = r(high[-1]), r(low[-1])
        hist_r, hist_prev_r = r(histogram[-1]), r(histogram[-2])
        price_up = close_prev_r <= pullback_prev_r and close_r > pullback_r
        price_down = close_prev_r >= pullback_prev_r and close_r < pullback_r
        hist_up = hist_prev_r <= 0 and hist_r > 0
        hist_down = hist_prev_r >= 0 and hist_r < 0

        # [F1] [F2] 先按長期 EMA 方向清空失效狀態，相等清空兩邊。
        allowed = {"long": close_r > trend_r, "short": close_r < trend_r}
        for direction in ("long", "short"):
            if not allowed[direction]:
                self.reset(direction)

        for direction in ("long", "short"):
            if not allowed[direction]:
                continue
            is_long = direction == "long"
            state = self.states[direction]
            # [E1] [E2] [E3] 突破根僅進入等待觸線，不能同根確認回撤。
            if state == "breakout":
                if price_up if is_long else price_down:
                    self.states[direction] = "touch"
                continue

            # [D5] [E2] [E3] 觸線包含相等；觸線之前不確認逆勢穿零。
            if state == "touch":
                touched = low_r <= pullback_r if is_long else high_r >= pullback_r
                if not touched:
                    continue
                self.extremes[direction] = float(low[-1] if is_long else high[-1])
                self.states[direction] = "counter"
                state = "counter"
            else:
                # [D5] [S2] 極值取原始價格，首次觸線至信號根全部納入。
                self.extremes[direction] = (
                    min(self.extremes[direction], float(low[-1])) if is_long
                    else max(self.extremes[direction], float(high[-1]))
                )

            # [E1] [E2] [E3] 觸線根可逆勢穿零，順勢穿回必須在後續根。
            if state == "counter":
                if hist_down if is_long else hist_up:
                    self.states[direction] = "return"
                continue
            if not (hist_up if is_long else hist_down):
                continue

            # [D5] [S2] 信號一經產生即消耗，止損不合格或成交被拒也不恢復。
            extreme = self.extremes[direction]
            self.reset("long")
            self.reset("short")
            a = float(atr[-1])
            # [S1] [S2] 原始區間極值外加減信號 ATR 緩衝；只比較時取整。
            stop = extreme - p["atr_multiple"] * a if is_long else extreme + p["atr_multiple"] * a
            stop_r = r(stop)
            if r(a) <= 0 or not (stop_r < close_r if is_long else stop_r > close_r):
                return None
            # [X1] [X3] 參考信號原始收盤價計算固定風險報酬，不按未知成交價改動。
            reference = float(close[-1])
            risk = reference - stop if is_long else stop - reference
            target = reference + p["reward_multiple"] * risk if is_long else reference - p["reward_multiple"] * risk

            snapshot = {}
            for name, values in {
                "close": close, "high": high, "low": low,
                "trend": trend, "pullback": pullback,
                "macd": macd, "signal": signal, "histogram": histogram, "atr": atr,
            }.items():
                snapshot[name] = float(values[-1])
                snapshot[name + "_r"] = r(values[-1])
                snapshot[name + "_prev"] = float(values[-2])
                snapshot[name + "_prev_r"] = r(values[-2])
            snapshot.update(extreme=extreme, extreme_r=r(extreme),
                            stop=stop, stop_r=stop_r, target=target, target_r=r(target),
                            reference=reference, reference_r=close_r, risk=risk, risk_r=r(risk),
                            zero=0, zero_r=0)
            # [P1] 基礎倉位由平台提供；僅提交固定使用比例。
            return Open(direction, stop=stop, target=target, indicators=snapshot,
                        size_factor=p["position_fraction"])
        return None
