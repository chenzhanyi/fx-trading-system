"""H4 清掃與反向吞沒反轉，按同目錄規則單實現。"""

import numpy as np

from fx.backtest.strategy import Open


DEFAULTS = {"ema_period": 200, "reward_risk": 2, "size_factor": 1}


class Strategy:
    title = "H4 清掃與反向吞沒反轉策略"
    param_labels = {
        "ema_period": "中間價收盤 EMA 根數",
        "reward_risk": "固定參考風險回報倍數",
        "size_factor": "基礎倉位使用比例",
    }

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = p[name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value != default
            ):
                raise ValueError(f"{name} 固定為 {default!r}，收到 {value!r}")
            p[name] = default

        self.params = p
        # [D2] 每次回測從未初始化的 EMA 開始，跨日與休市不重置。
        self.ema = None
        self.ema_prev = None
        self.last_close_time = None

    def on_bar(self, ctx):
        p = self.params
        # [D1] 固定使用平台 H4，窗口末兩根就是信號與前一根。
        # [F4] 初始化及相鄰形態所需的最小窗口。
        need = max(p["ema_period"], 2)
        bars = ctx.bars("H4", need)
        if len(bars) < need:
            return None

        close_times = bars["close_time"].to_numpy()
        # [D1] 同一信號不重複判定，不把信號留到之後入場。
        # [D2] 已處理的 K 線不再遞推。
        if (
            self.last_close_time is not None
            and close_times[-1] <= self.last_close_time
        ):
            return None

        bid_close = bars["bid_close"].to_numpy(dtype=float)
        ask_close = bars["ask_close"].to_numpy(dtype=float)

        # [D2] 首次窗口只在最後一根設 EMA 首值；此後僅處理新增收盤。
        if self.ema is None:
            seed_close = (
                bid_close[-p["ema_period"]:] + ask_close[-p["ema_period"]:]
            ) / 2
            self.ema = float(seed_close.mean())
        else:
            weight = 2 / (p["ema_period"] + 1)
            first_new = int(
                np.searchsorted(close_times, self.last_close_time, side="right")
            )
            for index in range(first_new, len(bid_close)):
                close_new = float((bid_close[index] + ask_close[index]) / 2)
                self.ema_prev = self.ema
                self.ema = (
                    close_new * weight + self.ema * (1 - weight)
                )
        self.last_close_time = close_times[-1]

        # [D1] 只在信號本身收盤時入場，不使用較早收盤的形態。
        if close_times[-1] != ctx.now:
            return None

        # [F4] 只有空倉且無掛單才可入場；持倉時仍已更新 EMA。
        # [S3] 持有期間不提交修改止損或保本指令。
        # [X3] 固定止盈不改；全額由引擎止損止盈，無其他平倉或反手。
        if ctx.position is not None or ctx.order is not None:
            return None

        # [D1] 各買賣價欄先轉數組，形態只計算末兩根中間價 OHLC。
        mid_open = (
            bars["bid_open"].to_numpy(dtype=float)[-2:]
            + bars["ask_open"].to_numpy(dtype=float)[-2:]
        ) / 2
        mid_high = (
            bars["bid_high"].to_numpy(dtype=float)[-2:]
            + bars["ask_high"].to_numpy(dtype=float)[-2:]
        ) / 2
        mid_low = (
            bars["bid_low"].to_numpy(dtype=float)[-2:]
            + bars["ask_low"].to_numpy(dtype=float)[-2:]
        ) / 2
        mid_close = (bid_close[-2:] + ask_close[-2:]) / 2

        open_px, open_prev = float(mid_open[-1]), float(mid_open[-2])
        high_px, high_prev = float(mid_high[-1]), float(mid_high[-2])
        low_px, low_prev = float(mid_low[-1]), float(mid_low[-2])
        close_px, close_prev = float(mid_close[-1]), float(mid_close[-2])

        # [D1] 所有形態及 EMA 價格比較均使用平台取整後的值。
        r = ctx.round_price
        open_r, open_prev_r = r(open_px), r(open_prev)
        high_r, high_prev_r = r(high_px), r(high_prev)
        low_r, low_prev_r = r(low_px), r(low_prev)
        close_r, close_prev_r = r(close_px), r(close_prev)
        ema_r = r(self.ema)

        # [E1] 向下清掃，最低價嚴格低於前一根。
        long_sweep = low_r < low_prev_r
        # [E2] 向上清掃，最高價嚴格高於前一根。
        short_sweep = high_r > high_prev_r
        # [E3] 前陰後陽，開盤含相等，收盤嚴格越過前高。
        long_engulf = (
            close_prev_r < open_prev_r
            and close_r > open_r
            and open_r <= close_prev_r
            and close_r > high_prev_r
        )
        # [E4] 前陽後陰，開盤含相等，收盤嚴格越過前低。
        short_engulf = (
            close_prev_r > open_prev_r
            and close_r < open_r
            and open_r >= close_prev_r
            and close_r < low_prev_r
        )

        # [F1] 使用 D2 已初始化、遞推至信號同根的 EMA。
        # [F2] 收盤嚴格高於 EMA 才可做多，不判斷斜率。
        long_trend = close_r > ema_r
        # [F3] 收盤嚴格低於 EMA 才可做空，相等時兩邊均不成立。
        short_trend = close_r < ema_r
        # [F5] 不建立區域，也不疊加鐘點、時段或點差條件。
        go_long = long_sweep and long_engulf and long_trend
        go_short = short_sweep and short_engulf and short_trend
        # [E5] 清掃、吞沒及方向過濾必須在同根收盤同時確認。
        if not (go_long or go_short):
            return None

        if go_long:
            # [S1] 初始止損直接取信號中間價最低價的原值。
            stop = low_px
            # [X2] 以信號賣價收盤原值作參考，不依實際成交價回算。
            reference_px = float(ask_close[-1])
            reference_risk = reference_px - stop
            # [X1] 固定風險回報倍數。
            target = reference_px + p["reward_risk"] * reference_risk
            direction = "long"
        else:
            # [S2] 初始止損直接取信號中間價最高價的原值，無緩衝。
            stop = high_px
            # [X2] 做空用信號買價收盤原值及上方極值計算固定目標。
            reference_px = float(bid_close[-1])
            reference_risk = stop - reference_px
            # [X1] 止盈原值直接提交。
            target = reference_px - p["reward_risk"] * reference_risk
            direction = "short"

        # [D1] 核對快照只記錄；以上判斷不讀取快照。
        # [D2] 首次初始化之前沒有前根 EMA，記 None，不捏造歷史值。
        snapshot = {
            "mid_open": open_px,
            "mid_open_r": open_r,
            "mid_open_prev": open_prev,
            "mid_open_prev_r": open_prev_r,
            "mid_high": high_px,
            "mid_high_r": high_r,
            "mid_high_prev": high_prev,
            "mid_high_prev_r": high_prev_r,
            "mid_low": low_px,
            "mid_low_r": low_r,
            "mid_low_prev": low_prev,
            "mid_low_prev_r": low_prev_r,
            "mid_close": close_px,
            "mid_close_r": close_r,
            "mid_close_prev": close_prev,
            "mid_close_prev_r": close_prev_r,
            "ema": self.ema,
            "ema_r": ema_r,
            "ema_prev": self.ema_prev,
            "ema_prev_r": None if self.ema_prev is None else r(self.ema_prev),
            "bid_close": float(bid_close[-1]),
            "ask_close": float(ask_close[-1]),
            "entry_reference": reference_px,
            "reference_risk": reference_risk,
            "stop": stop,
            "target": target,
        }
        # [P1] 不指定手數或帳戶風險，基礎倉位交由平台設定。
        # [P2] 兩個方向均使用同一固定比例，不依上一筆輸贏變動。
        # [E5] 只發市價開倉，初始止損與固定止盈一併提交。
        return Open(
            direction=direction,
            stop=stop,
            target=target,
            indicators=snapshot,
            size_factor=p["size_factor"],
        )
