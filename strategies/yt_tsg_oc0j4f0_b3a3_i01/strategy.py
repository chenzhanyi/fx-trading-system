"""前日日線高低點突破策略（黃金）。"""

from __future__ import annotations

from fx.backtest.strategy import Context, Open


DEFAULTS = {"sl_frac": 0.1, "tp_rr": 2.5}


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"未知參數 {sorted(unknown)}")

        sl_frac = float(params.get("sl_frac", DEFAULTS["sl_frac"]))
        tp_rr = float(params.get("tp_rr", DEFAULTS["tp_rr"]))
        if sl_frac != DEFAULTS["sl_frac"]:
            raise ValueError(f"sl_frac 固定為 {DEFAULTS['sl_frac']}")
        # [X1] 上限對應突破端外半個前日波幅。
        tp_rr_max = 0.5 / DEFAULTS["sl_frac"]
        if not DEFAULTS["tp_rr"] <= tp_rr <= tp_rr_max:
            raise ValueError(f"tp_rr 必須介於 {DEFAULTS['tp_rr']} 和 {tp_rr_max} 之間")

        self.sl_frac = sl_frac
        self.tp_rr = tp_rr
        self.day_start = None
        self.d1_high = None
        self.d1_low = None
        self.d1_high_r = None
        self.d1_low_r = None
        self.d1_range = None

    def on_bar(self, ctx: Context) -> Open | None:
        # [D4] 持倉時視為當日已入場。
        # [F1] 當日已入場時不再開倉。
        # [F2] 跨日仍持倉時沿用原倉位。
        # [S2] 持倉期間沿用初始止損。
        # [X2] 持倉交由引擎按止損及止盈管理。
        if ctx.position is not None:
            return None

        # [D1] 前日是最近一根已收盤的 D1。
        daily = ctx.bars("D1", 1)
        if len(daily) == 0:
            return None

        # [D3] 以該 D1 收盤時刻為當日起點。
        day_start = daily["close_time"].to_numpy()[-1]

        # [D4] 單一持倉使最後平倉的一筆也是最後開倉的一筆。
        # [F1] 以實際開倉時刻檢查當日是否已入場。
        closed_trades = ctx.closed_trades
        last_entry = closed_trades[-1].entry_time if closed_trades else None
        if last_entry is not None and last_entry >= day_start:
            return None

        minute = ctx.bars("M1", 1)
        if len(minute) == 0:
            return None

        # [D3] 只評估從當日起點起開盤的 M1。
        minute_start = minute["open_time"].to_numpy()[-1]
        if minute_start < day_start:
            return None

        # [D2] 每根新 D1 只計算一次。波幅使用買價原值，取整值用於觸發比較。
        if day_start != self.day_start:
            self.d1_high = float(daily["bid_high"].to_numpy()[-1])
            self.d1_low = float(daily["bid_low"].to_numpy()[-1])
            self.d1_range = self.d1_high - self.d1_low
            self.d1_high_r = ctx.round_price(self.d1_high)
            self.d1_low_r = ctx.round_price(self.d1_low)
            self.day_start = day_start

        ask_high = float(minute["ask_high"].to_numpy()[-1])
        bid_low = float(minute["bid_low"].to_numpy()[-1])
        ask_high_r = ctx.round_price(ask_high)
        bid_low_r = ctx.round_price(bid_low)
        long_trigger = ask_high_r >= self.d1_high_r  # [E1]
        short_trigger = bid_low_r <= self.d1_low_r  # [E2]
        if long_trigger == short_trigger:  # [E4] 雙向同時觸及或均未觸及。
            return None

        if long_trigger:  # [E1]
            direction, breakout_px, sign = "long", self.d1_high, 1
        else:  # [E2]
            direction, breakout_px, sign = "short", self.d1_low, -1

        # [D2] 止損與止盈價用原值計算後直接交給引擎。
        stop_distance = self.sl_frac * self.d1_range  # [S1]
        stop_px = breakout_px - sign * stop_distance  # [S1]
        target_px = breakout_px + sign * (self.tp_rr * stop_distance)  # [X1]

        snapshot = {
            "m1_ask_high": ask_high,
            "m1_ask_high_r": ask_high_r,
            "m1_bid_low": bid_low,
            "m1_bid_low_r": bid_low_r,
            "prev_d1_bid_high": self.d1_high,
            "prev_d1_bid_high_r": self.d1_high_r,
            "prev_d1_bid_low": self.d1_low,
            "prev_d1_bid_low_r": self.d1_low_r,
            "prev_d1_range": self.d1_range,
            "day_start": day_start.isoformat(),
            "m1_open_time": minute_start.isoformat(),
            "last_closed_entry_time": last_entry.isoformat() if last_entry is not None else None,
        }

        # [E3] 由引擎在下一根 M1 開盤執行市價指令。
        # [P1] 使用平台設定的全額基礎倉位。
        return Open(direction, stop=stop_px, target=target_px, indicators=snapshot, size_factor=1)
