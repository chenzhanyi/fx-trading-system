"""XAUUSD D1 均線方向基線；交易規則以同目錄規則單為準。"""

import math

from fx.backtest.strategy import Close, Open
from fx.indicators import atr


DEFAULTS = {
    "long_period": 200,
    "short_period": 50,
    "slope_lookback": 20,
    "atr_period": 20,
    "atr_multiple": 2.0,
    "risk_percent": 1,
    "size_factor": 1,
}

# 參數表：長線 150–250、短線 30–70、ATR 倍數 1.5–3。
# 邊界從不可變的預設值表達，不隨傳入參數改變。
RANGES = {
    "long_period": (
        DEFAULTS["long_period"] - DEFAULTS["short_period"],
        DEFAULTS["long_period"] + DEFAULTS["short_period"],
    ),
    "short_period": (
        DEFAULTS["short_period"] - DEFAULTS["slope_lookback"],
        DEFAULTS["short_period"] + DEFAULTS["slope_lookback"],
    ),
    "atr_multiple": (
        DEFAULTS["atr_multiple"] - 0.5,
        DEFAULTS["atr_multiple"] + 1,
    ),
}


class Strategy:
    title = "XAUUSD D1 均線方向基線"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"doc_6497_i02 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, value in p.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} 必須是有限數值，收到 {value!r}")
        for name in ("long_period", "short_period", "slope_lookback", "atr_period"):
            value = p[name]
            if value != int(value):
                raise ValueError(f"{name} 必須是整數，收到 {value!r}")
            p[name] = int(value)
        for name, (lower, upper) in RANGES.items():
            if not lower <= p[name] <= upper:
                raise ValueError(f"{name} 必須在 {lower}–{upper} 內")
        for name in ("slope_lookback", "atr_period", "risk_percent", "size_factor"):
            if p[name] != DEFAULTS[name]:
                raise ValueError(f"{name} 固定為 {DEFAULTS[name]}")

        self.params = p
        self.need = max(                                      # [D6]
            p["long_period"] + p["slope_lookback"],
            p["short_period"] + 1,
            p["atr_period"] + 1,
        )
        self.last_close_time = None                          # [D1]
        self.long_total = 0.0                                # [D2]
        self.long_history_total = 0.0                         # [D2]
        self.long_history_outgoing = 0.0                      # [D2]
        self.short_total = 0.0                               # [D2]

    def on_bar(self, ctx):
        p = self.params
        bars = ctx.bars("D1", self.need)                      # [D1] 固定 D1，不宣告可調週期
        if len(bars) < self.need:                             # [D6] 不足完整窗口不發指令
            return None
        close_times = bars["close_time"].to_numpy()
        signal_time = close_times[-1]
        if self.last_close_time is not None and signal_time <= self.last_close_time:  # [D1]
            return None

        # [D1] 中間價收盤；取得數組後只在數組上計算。
        close_px = (
            bars["bid_close"].to_numpy() + bars["ask_close"].to_numpy()
        ) / 2
        long_n = p["long_period"]
        short_n = p["short_period"]
        slope_n = p["slope_lookback"]

        # [D2] 連續新收盤只更新移入、移出的值；首次完整窗口或中間漏判時重新建立。
        if self.last_close_time is not None and close_times[-2] == self.last_close_time:
            short_prev = self.short_total / short_n
            long_prev = self.long_total / long_n
            self.short_total += float(close_px[-1] - close_px[-short_n - 1])
            self.long_total += float(close_px[-1] - close_px[-long_n - 1])
            self.long_history_total += (
                float(close_px[-slope_n - 1]) - self.long_history_outgoing
            )
        else:
            self.short_total = float(close_px[-short_n:].sum())
            self.long_total = float(close_px[-long_n:].sum())
            self.long_history_total = float(close_px[-(long_n + slope_n):-slope_n].sum())
            short_prev = float(close_px[-short_n - 1:-1].mean())
            long_prev = float(close_px[-long_n - 1:-1].mean())
        self.long_history_outgoing = float(close_px[-(long_n + slope_n)])  # [D2]
        self.last_close_time = signal_time                    # [D1]
        short_line = self.short_total / short_n               # [D2]
        long_line = self.long_total / long_n                  # [D2]
        long_history = self.long_history_total / long_n       # [D2] 前 slope_lookback 根的長線
        close_now = float(close_px[-1])
        close_prev = float(close_px[-2])

        # [D5] 前根允許相等，信號根必須嚴格越過短線；先沿用平台算法取整。
        close_r = ctx.round_price(close_now)
        close_prev_r = ctx.round_price(close_prev)
        short_r = ctx.round_price(short_line)
        short_prev_r = ctx.round_price(short_prev)
        up = close_prev_r <= short_prev_r and close_r > short_r
        down = close_prev_r >= short_prev_r and close_r < short_r
        if not (up or down):                                  # [E1] [E2] [X1] [X2]
            return None

        # [D5] 快照只記錄比較輸入，不回流至判斷。
        snapshot = {
            "close": close_now,
            "close_r": close_r,
            "close_prev": close_prev,
            "close_prev_r": close_prev_r,
            "short": short_line,
            "short_r": short_r,
            "short_prev": short_prev,
            "short_prev_r": short_prev_r,
        }
        position = ctx.position
        if position is not None:                             # [P2] 有倉不開倉或加倉
            if position.direction == "long" and down:        # [X1] 不要求方向過濾
                return Close("收盤下穿短線", indicators=snapshot, fraction=1)
            if position.direction == "short" and up:         # [X2] 不要求方向過濾
                return Close("收盤上穿短線", indicators=snapshot, fraction=1)
            return None                                      # [S1] 沿用初始止損，不移動

        long_r = ctx.round_price(long_line)                   # [F1] [F2]
        long_history_r = ctx.round_price(long_history)        # [F1] [F2]
        if up and close_r > long_r and long_r > long_history_r:  # [E1] [F1]
            direction = "long"
        elif down and close_r < long_r and long_r < long_history_r:  # [E2] [F2]
            direction = "short"
        else:
            return None

        # [D3] ATR 高、低及前收盤均用中間價。
        high_px = (bars["bid_high"].to_numpy() + bars["ask_high"].to_numpy()) / 2
        low_px = (bars["bid_low"].to_numpy() + bars["ask_low"].to_numpy()) / 2
        atr_value = atr(high_px, low_px, close_px, p["atr_period"])  # [D4] 最近完整 TR 窗口簡單平均
        distance = p["atr_multiple"] * atr_value              # [S1]
        if direction == "long":                              # [S1] 信號收盤錨定，不按成交價重算
            stop = close_now - distance
        else:
            stop = close_now + distance

        # [D2] [F1] [F2] 保存方向比較的原值及取整值；前根長線亦供核對。
        snapshot.update({
            "long": long_line,
            "long_r": long_r,
            "long_prev": long_prev,
            "long_prev_r": ctx.round_price(long_prev),
            "long_history": long_history,
            "long_history_r": long_history_r,
            "atr": atr_value,
            "stop": stop,
        })
        # [P1] risk_percent 固定為規則值；基礎風險倉位須由回測端設定，不指定手數。
        # [P3] 多空使用相同比例，不因歷史盈虧改變。
        # [E1] [E2] [S1] [X3] 市價開倉，附未取整止損；不設固定止盈。
        return Open(
            direction,
            stop=stop,
            target=None,
            indicators=snapshot,
            size_factor=p["size_factor"],
        )
