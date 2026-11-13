"""50/200 EMA 回踩次根確認，逐條依據規則單實現。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {
    "ema_fast": 50,
    "ema_slow": 200,
    "atr_period": 14,
    "stop_atr": 2,
    "reward_risk": 1.5,
    "history_bars": 1000,
    "risk_percent": 1,
}


def ema(close, period):
    # [D1] 固定窗口內 SMA 作種子；以等價加權累加在 NumPy 編譯層遞推。
    # y[k] = q**k * (seed + sum(alpha * close[j] / q**j))。
    # 每次只使用本窗口，不沿用前次窗口的 EMA 狀態。
    out = np.full(len(close), np.nan)
    seed = float(np.mean(close[:period]))
    out[period - 1] = seed
    alpha = 2 / (period + 1)
    decay = np.power(1 - alpha, np.arange(1, len(close) - period + 1))
    out[period:] = decay * (seed + np.cumsum(close[period:] * alpha / decay))
    return out


def wilder_atr(high, low, close, previous_close, period):
    # [D1] 額外前收盤只用於第一個 TR，不放入 EMA 或 ATR 窗口。
    prev = np.concatenate(([previous_close], close[:-1]))
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    out = np.full(len(close), np.nan)
    seed = float(np.mean(tr[:period]))
    out[period - 1] = seed
    # [D1] 展開 Wilder 遞推為幾何加權累加，整個窗口在 NumPy 中計算。
    # ATR[k] = decay[k] * (seed + sum(TR[j] / period / decay[j]))。
    decay = np.power((period - 1) / period, np.arange(1, len(close) - period + 1))
    out[period:] = decay * (seed + np.cumsum(tr[period:] / period / decay))
    return out


class Strategy:
    title = "50/200 EMA 回踩次根確認策略"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = dict(DEFAULTS)
        # [D1] [S1] [X1] [P1] 參數表全部固定，不截斷或放寬取值。
        for name, value in params.items():
            if isinstance(value, bool) or value != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

    def on_bar(self, ctx):
        # [E2] [S2] [X2] 持倉期間不加倉、不改保護價、不發平倉指令。
        if ctx.position is not None or ctx.order is not None:
            return None

        p = self.params
        # [D1] 固定最近 history_bars 根已收盤 M1，加一根前收盤。
        need = p["history_bars"] + 1
        bars = ctx.bars("M1", need)
        if len(bars) < need:
            return None
        mid = {
            field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
            for field in ("open", "high", "low", "close")
        }
        window = {field: values[1:] for field, values in mid.items()}
        fast = ema(window["close"], p["ema_fast"])
        slow = ema(window["close"], p["ema_slow"])

        # [D3] 比較用值單獨取整，原值保留供遞推、保護價與快照使用。
        r = ctx.round_price
        rounded = {name: [r(float(v)) for v in values[-(2 + 1):]]
                   for name, values in {**window, "fast": fast, "slow": slow}.items()}
        c, o = rounded["close"], rounded["open"]
        h, l = rounded["high"], rounded["low"]
        f, s = rounded["fast"], rounded["slow"]

        # [D2] [E1] 前置線在趨勢側，回踩線包含快線，緊接次根順勢實體確認。
        touch = l[-2] <= f[-2] <= h[-2]
        long_shape = c[0] > f[0] and touch and c[-1] > o[-1] and c[-1] > f[-1]
        short_shape = c[0] < f[0] and touch and c[-1] < o[-1] and c[-1] < f[-1]
        # [F1] [F3] 回踩線與確認線均須快線嚴格高於慢線。
        long_trend = f[-2] > s[-2] and f[-1] > s[-1]
        # [F2] [F3] 回踩線與確認線均須快線嚴格低於慢線。
        short_trend = f[-2] < s[-2] and f[-1] < s[-1]
        # [E2] 每根獨立判定；不等待新交叉、不保存回踩信號。
        if long_shape and long_trend:
            direction, sign = "long", 1
        elif short_shape and short_trend:
            direction, sign = "short", -1
        else:
            return None

        # [S1] [S2] 使用確認線未取整 ATR，非正值不入場。
        # [D1] 僅在形態與排列成立後才計算，仍按原固定窗口及 Wilder 公式。
        atr = wilder_atr(window["high"], window["low"], window["close"],
                         mid["close"][0], p["atr_period"])
        a = float(atr[-1])
        if a <= 0:
            return None
        distance = p["stop_atr"] * a
        # [D3] [S2] 參考價為確認線的中間價收盤，保護價提交原值。
        reference = float(window["close"][-1])
        stop = reference - sign * distance
        # [X1] [X2] 固定初始風險倍數的止盈，之後不修改或取消。
        target = reference + sign * p["reward_risk"] * distance
        reference_r, stop_r, target_r = r(reference), r(stop), r(target)
        # [S2] [X2] 取整後的保護價必須嚴格位於相應方向。
        if sign * (reference_r - stop_r) <= 0 or sign * (target_r - reference_r) <= 0:
            return None

        # [D1] [D2] [D3] 快照僅記錄：包含當前、回踩及前置線原值和取整值。
        snapshot = {}
        for name, values in {**window, "fast": fast, "slow": slow, "atr": atr}.items():
            for offset, suffix in ((-1, ""), (-2, "_prev"), (-(2 + 1), "_pre")):
                value = float(values[offset])
                snapshot[name + suffix] = value
                snapshot[name + suffix + "_r"] = r(value)
        snapshot.update(reference=reference, reference_r=reference_r,
                        stop=stop, stop_r=stop_r, target=target, target_r=target_r,
                        stop_distance=distance)
        # [P1] 風險百分比由回測配置施行，使用完整基礎倉位。
        # [E2] [S2] [X2] 僅提交帶固定止損止盈的市價開倉。
        return Open(direction, stop=stop, target=target, indicators=snapshot, size_factor=1)
