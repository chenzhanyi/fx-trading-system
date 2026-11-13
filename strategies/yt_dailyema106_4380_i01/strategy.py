"""日線雙 EMA、RSI 確認與固定 ATR 追蹤；編號對應規則單。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Close, Modify, Open


DEFAULTS = {
    "fast_period": 10,
    "slow_period": 20,
    "rsi_period": 14,
    "rsi_midline": 50,
    "atr_period": 14,
    "atr_multiple": 2,
    "history_bars": 251,
    "size_factor": 1.0,
}


def ema(values, period):
    # [D1] [D2] 首段均值種子，從固定窗口起點重新遞推。
    out = np.full(len(values), np.nan)
    out[period - 1] = np.mean(values[:period])
    alpha = 2 / (period + 1)
    for i in range(period, len(values)):
        out[i] = alpha * values[i] + (1 - alpha) * out[i - 1]
    return out


def wilder(values, period):
    # [D3] 首 period 個變化量的均值為初值。
    out = np.full(len(values), np.nan)
    out[period - 1] = np.mean(values[:period])
    for i in range(period, len(values)):
        out[i] = (out[i - 1] * (period - 1) + values[i]) / period
    return out


class Strategy:
    title = "日線雙 EMA 交叉與 ATR 追蹤策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        for name, value in params.items():
            # 參數表全部固定；不接受布林值冒充數字或字串轉型。
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value != DEFAULTS[name]):
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]!r}")
        # [D5] 每個已收盤 D1 僅處理一次。
        self.last_close_time = None
        # [S2] [S3] 僅保存本筆信號 ATR 及入場後的收盤極值。
        self.fixed_atr = None
        self.extreme = None

    def on_bar(self, ctx):
        p = self.params
        # [S3] 已平倉（或開倉被拒）後丟棄上一筆狀態。
        if ctx.position is None:
            self.fixed_atr = None
            self.extreme = None

        # [D1] [D2] 僅取平台已收盤 D1，固定窗口，不切換判定週期。
        bars = ctx.bars("D1", p["history_bars"])
        if len(bars) < p["history_bars"]:
            return None
        # [D5] 依交付的收盤時間去重，不另切日或限制鐘點。
        close_time = bars["close_time"].iloc[-1]
        if self.last_close_time == close_time:
            return None
        self.last_close_time = close_time
        # [D2] [D3] 指標輸入均為未取整的中間價。
        mid = {field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
               for field in ("high", "low", "close")}
        close = mid["close"]
        fast = ema(close, p["fast_period"])
        slow = ema(close, p["slow_period"])
        delta = np.diff(close)
        gain = wilder(np.maximum(delta, 0), p["rsi_period"])
        loss = wilder(np.maximum(-delta, 0), p["rsi_period"])
        # [D3] 固定中軸為百分比量程的一半；避免另設可調參數。
        scale = 2 * DEFAULTS["rsi_midline"]
        rsi = np.full(len(delta), np.nan)
        for i in range(p["rsi_period"] - 1, len(delta)):
            if loss[i] == 0:
                rsi[i] = scale if gain[i] != 0 else scale / 2
            elif gain[i] == 0:
                rsi[i] = 0
            else:
                rsi[i] = scale - scale / (1 + gain[i] / loss[i])
        tr = np.maximum(mid["high"][1:] - mid["low"][1:],
                        np.maximum(np.abs(mid["high"][1:] - close[:-1]),
                                   np.abs(mid["low"][1:] - close[:-1])))
        atr = wilder(tr, p["atr_period"])
        r = ctx.round_price
        # [D4] 四個線值分別取整，再用嚴格當前、不嚴格前一根判定。
        f, s = r(fast[-1]), r(slow[-1])
        fp, sp = r(fast[-2]), r(slow[-2])
        up = fp <= sp and f > s
        down = fp >= sp and f < s

        # 只記錄快照，以下原值及取整值不作為交易狀態或判斷來源。
        snap = {}
        for name, values in (("fast", fast), ("slow", slow), ("rsi", rsi),
                             ("atr", atr), ("close", close)):
            snap[name] = float(values[-1])
            snap[name + "_r"] = r(values[-1])
            snap[name + "_prev"] = float(values[-2])
            snap[name + "_prev_r"] = r(values[-2])
        snap["rsi_midline"] = p["rsi_midline"]
        snap["rsi_midline_r"] = r(p["rsi_midline"])

        pos = ctx.position
        if pos is not None:
            # [E3] [X2] 持倉時忽略交叉，不加倉、不反手。
            # [S3] 首次入場後 D1 收盤開始，信號收盤不列入極值。
            if close_time <= pos.entry_time:
                return None
            previous_extreme = self.extreme
            current = float(close[-1])
            if previous_extreme is None:
                self.extreme = current
            elif pos.direction == "long":
                self.extreme = float(np.maximum(previous_extreme, current))
            else:
                self.extreme = float(np.minimum(previous_extreme, current))
            # [S3] [X1] [X2] 固定信號 ATR，多空對稱追蹤收盤極值。
            direction = 1 if pos.direction == "long" else -1
            distance = p["atr_multiple"] * self.fixed_atr
            candidate = self.extreme - direction * distance
            candidate_r, stop_r, close_r = r(candidate), r(pos.stop), r(current)
            for name, value in (("fixed_atr", self.fixed_atr), ("extreme", self.extreme),
                                ("extreme_prev", previous_extreme), ("candidate", candidate),
                                ("candidate_prev", None if previous_extreme is None else
                                 previous_extreme - direction * distance), ("stop", pos.stop)):
                snap[name] = value
                snap[name + "_r"] = None if value is None else r(value)
            # [S3] 穿越當前收盤時全平，與改止損互斥。
            if ((direction == 1 and candidate_r >= close_r)
                    or (direction == -1 and candidate_r <= close_r)):
                return Close("追蹤止損已穿越收盤", indicators=snap)
            # [S3] 僅在取整後嚴格改善時提交原值。
            if ((direction == 1 and candidate_r > stop_r)
                    or (direction == -1 and candidate_r < stop_r)):
                return Modify(stop=candidate)
            return None

        # [E3] 空倉且無掛單才評估新倉，不建立掛單。
        if ctx.order is not None:
            return None
        # [E1] [E2] [F1] RSI 原值嚴格比較；不記憶或補做舊交叉。
        long_signal = up and rsi[-1] > p["rsi_midline"]
        short_signal = down and rsi[-1] < p["rsi_midline"]
        if not (long_signal or short_signal):
            return None
        # [S1] [S2] 保存信號 ATR；非正值不開倉，拒單後不重試。
        if atr[-1] <= 0:
            return None
        self.fixed_atr = float(atr[-1])
        self.extreme = None
        direction = 1 if long_signal else -1
        stop = float(close[-1] - direction * p["atr_multiple"] * self.fixed_atr)
        snap["fixed_atr"] = self.fixed_atr
        snap["fixed_atr_r"] = r(self.fixed_atr)
        snap["stop"] = stop
        snap["stop_r"] = r(stop)
        # [D5] [E2] 下一可成交 M1 開盤由引擎執行。
        # [S2] 初始止損提交原值；[X1] [X2] 無固定止盈。
        # [P1] 基礎倉位乘固定比例。
        return Open("long" if long_signal else "short", stop=stop,
                    size_factor=p["size_factor"], indicators=snap)
