"""日線孕線動能突破與均線出場，依規則單實現。"""
from __future__ import annotations

from fx.backtest.strategy import CancelOrder, Close, PlaceOrder
from fx.indicators import sma


DEFAULTS = {"ma_period": 20, "position_fraction": 1}


class Strategy:
    title = "日線孕線動能突破與均線出場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數：{sorted(unknown)}")
        self.params = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            value = self.params[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != default:
                raise ValueError(f"{name} 固定為 {default}")
        self.params["ma_period"] = int(self.params["ma_period"])
        self.mother_high = None
        self.mother_low = None
        self.signal_time = None
        self.previous_ma = None

    def on_bar(self, ctx):
        # [D1] [F2] 固定 D1，僅取規定窗口內的已收盤中間價。
        period = self.params["ma_period"]
        bars = ctx.bars("D1", max(period, 2))
        if len(bars) == 0:
            return None
        mid = {
            field: ((bars[f"bid_{field}"] + bars[f"ask_{field}"]) / 2).to_numpy()
            for field in ("high", "low", "close")
        }
        r = ctx.round_price
        high, low, close = (float(mid[field][-1]) for field in ("high", "low", "close"))
        high_r, low_r, close_r = r(high), r(low), r(close)

        # [D1] 上次已觀察的 SMA 只用於核對快照，不參與交易判斷。
        ma = float(sma(mid["close"], period)[-1]) if len(bars) >= period else None
        ma_prev = self.previous_ma
        self.previous_ma = ma
        ma_r = r(ma) if ma is not None else None
        snap = {"close": close, "close_r": close_r,
                "high": high, "high_r": high_r, "low": low, "low_r": low_r,
                "ma": ma, "ma_r": ma_r, "ma_prev": ma_prev,
                "ma_prev_r": r(ma_prev) if ma_prev is not None else None}
        for field in ("high", "low", "close"):
            previous = float(mid[field][-2]) if len(bars) >= 2 else None
            snap[f"{field}_prev"] = previous
            snap[f"{field}_prev_r"] = r(previous) if previous is not None else None

        # [X4] [X5] 只檢查尚存掛單，自信號後第一根日線起觀察原母線。
        if ctx.order is not None:
            if bars["close_time"].iloc[-1] > self.signal_time:
                if ((ctx.order.direction == "long" and low_r < r(self.mother_low))
                        or (ctx.order.direction == "short" and high_r > r(self.mother_high))):
                    return CancelOrder("反向突破信號母線")
            return None  # [F2] 不因新孕線或均線方向替換掛單。

        if ctx.position is not None:
            # [S3] 保留初始止損，不提交修改指令。
            if ma is None:
                return None
            entry = ctx.position.entry_price
            entry_r = r(entry)
            snap.update({"entry": entry, "entry_r": entry_r,
                         "entry_prev": entry, "entry_prev_r": entry_r})
            # [D3] 價格浮盈嚴格比較，不扣費用。
            long_profit = close_r > entry_r
            short_profit = close_r < entry_r
            # [X2] 不要求前一根在均線另一側；[P1] 全倉平倉。
            if ctx.position.direction == "long" and long_profit and close_r < ma_r:
                return Close("浮盈多單收盤低於 SMA", indicators=snap, fraction=1)
            # [X3] 空單對稱出場，否則繼續保留初始止損。
            if ctx.position.direction == "short" and short_profit and close_r > ma_r:
                return Close("浮盈空單收盤高於 SMA", indicators=snap, fraction=1)
            return None  # [F2] 持倉中不提交新入場。

        if len(bars) < max(period, 2):  # [F2]
            return None
        # [D2] [E3] 任一端取整後相等都不是孕線。
        inside = high_r < snap["high_prev_r"] and low_r > snap["low_prev_r"]
        if not inside:
            return None
        # [F1] 收盤與同根 SMA 嚴格比較，相等不入場。
        if close_r > ma_r:
            direction, price, stop = "long", high, low  # [E1] [S1] 保留原值。
        elif close_r < ma_r:
            direction, price, stop = "short", low, high  # [E2] [S2] 保留原值。
        else:
            return None
        # [X5] 保存原信號母線，掛單不設到期時間。
        self.mother_high = snap["high_prev"]
        self.mother_low = snap["low_prev"]
        self.signal_time = bars["close_time"].iloc[-1]
        # [E1] [E2] 突破掛單；[X1] 不設固定止盈；[P1] 固定基礎倉位比例。
        return PlaceOrder(kind="stop", direction=direction, price=price, stop=stop,
                          target=None, size_factor=self.params["position_fraction"],
                          indicators=snap)
