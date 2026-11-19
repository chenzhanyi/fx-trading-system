"""布林帶延伸後日線極值反轉；規則編號對應同目錄的規則單。"""

import numpy as np

from fx.backtest.strategy import PlaceOrder


DEFAULTS = {
    "bb_period": 20,
    "bb_std": 2,
    "entry_buffer": 0.1,
    "order_life": 1,
    "size_factor": 1.0,
}

# [D1] 基本信息指定的 EURUSD 每點價格，是單位換算而非可調參數。
POINT_PRICE = float("0.0001")


class Strategy:
    title = "布林帶延伸後日線極值反轉"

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
                raise ValueError(f"{name} 固定為 {default}，收到 {value!r}")
            p[name] = int(value) if isinstance(default, int) else float(value)
        self.params = p

    def on_bar(self, ctx):
        # [D1] 固定品種及原生 D1 判定，不宣告其他可調判定週期。
        if ctx.symbol != "EURUSD" or ctx.timeframe != "D1":
            raise ValueError("本策略只支援 EURUSD 的 D1 判定")

        # [F3] 有持倉或未到期掛單時，不建立新掛單。
        # [E4] 等待中的掛單不改單；到期交由引擎處理。
        # [S1] [S2] [X1] [X2] 持倉沿用原固定止損及中軌止盈，無其他退出。
        if ctx.position is not None or ctx.order is not None:
            return None

        p = self.params
        period = p["bb_period"]
        need = period + 1                                      # [F3]
        bars = ctx.bars("D1", need)                            # [D1]
        if len(bars) < need:                                   # [F3]
            return None

        # [D1] 一次轉為數組；僅取中間收盤及掛單所需的兩種報價極值。
        quotes = bars[["bid_close", "ask_close", "bid_low", "ask_high"]].to_numpy(dtype=float)
        mid_close = (quotes[:, 0] + quotes[:, 1]) / 2

        # [D2] [D3] 前一日與信號日各自使用包含該日的完整窗口。
        # 直接向量化計算均值及離均差平方，無逐根掃描或候選重掃。
        windows = np.stack((mid_close[:-1], mid_close[1:]))
        middle = windows.mean(axis=1)
        deviations = windows - middle[:, None]
        std = np.sqrt(np.sum(deviations * deviations, axis=1) / period)
        upper = middle + p["bb_std"] * std
        lower = middle - p["bb_std"] * std
        width = upper - lower                                 # [D3]

        close_now = float(mid_close[-1])
        close_prev = float(mid_close[-2])
        close_prev2 = float(mid_close[-2 - 1])
        change_now = close_now - close_prev                    # [D3]
        change_prev = close_prev - close_prev2                 # [D3]

        # [D1] [D3] 原值先完成所有計算，再各自使用平台算法取整。
        r = ctx.round_price
        close_r = r(close_now)
        upper_r = r(float(upper[-1]))
        lower_r = r(float(lower[-1]))
        change_r = r(change_now)
        change_prev_r = r(change_prev)
        width_r = r(float(width[-1]))
        width_prev_r = r(float(width[-2]))

        # [F1] [F2] 僅帶寬嚴格擴張時准許新掛單，不影響既有持倉。
        if not width_r > width_prev_r:
            return None

        # [D4] [E1] 僅檢查信號日帶外收盤及同方向加速，全部嚴格比較。
        short_candidate = close_r > upper_r and change_r > change_prev_r > 0
        long_candidate = close_r < lower_r and change_r < change_prev_r < 0
        if not (short_candidate or long_candidate):
            return None

        signal_bid_low = float(quotes[-1, 2])
        signal_ask_high = float(quotes[-1, -1])
        buffer_price = p["entry_buffer"] * POINT_PRICE          # [D1] [E4]
        target = float(middle[-1])                             # [X1] [X2]
        if long_candidate:
            direction = "long"
            entry = signal_ask_high + buffer_price             # [E3] [E4]
            stop = signal_bid_low                              # [S2]
        else:
            direction = "short"
            entry = signal_bid_low - buffer_price              # [E2] [E4]
            stop = signal_ask_high                             # [S1] [S2]

        entry_r, stop_r, target_r = r(entry), r(stop), r(target) # [D1] [F3]
        if direction == "long":
            ordered = stop_r < entry_r < target_r              # [F3]
        else:
            ordered = target_r < entry_r < stop_r              # [F3]
        if not ordered:
            return None

        # 快照只記錄，不參與判斷；保留比較量的原值及前一根值。
        snapshot = {
            "close": close_now,
            "close_prev": close_prev,
            "close_prev2": close_prev2,
            "middle": target,
            "middle_prev": float(middle[-2]),
            "upper": float(upper[-1]),
            "upper_prev": float(upper[-2]),
            "lower": float(lower[-1]),
            "lower_prev": float(lower[-2]),
            "width": float(width[-1]),
            "width_prev": float(width[-2]),
            "change": change_now,
            "change_prev": change_prev,
            "bid_low": signal_bid_low,
            "bid_low_prev": float(quotes[-2, 2]),
            "ask_high": signal_ask_high,
            "ask_high_prev": float(quotes[-2, -1]),
            "entry": entry,
            "stop": stop,
            "target": target,
            "zero": 0,
        }
        rounded_snapshot = {f"{name}_r": r(value) for name, value in snapshot.items()}
        snapshot.update(rounded_snapshot)

        # [E2] [E3] [E4] 由引擎自下一根 M1 執行突破觸發及判定次數到期。
        # [S1] [S2] [X1] [X2] 掛單、止損和固定中軌止盈均提交計算原值。
        # [P1] 雙向同一比例；基礎倉位由平台設定，無加倉或盈虧調整。
        return PlaceOrder(
            kind="stop",
            direction=direction,
            price=entry,
            stop=stop,
            target=target,
            size_factor=p["size_factor"],
            expire_bars=p["order_life"],
            indicators=snapshot,
        )
