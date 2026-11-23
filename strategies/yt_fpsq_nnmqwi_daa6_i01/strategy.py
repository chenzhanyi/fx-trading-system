"""強突破慢回踩的三重過濾供需區策略：按 strategies/yt_fpsq_nnmqwi_daa6_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr

DEFAULTS = {"impulse_bars": 5, "impulse_atr": 3, "atr_period": 14, "swing_n": 3, "swing_lookback": 50,
            "slow_ratio": 2, "zone_max_age": 200, "stop_buffer": 2}
RANGES = {"impulse_bars": (3, 8), "impulse_atr": (2, 5), "atr_period": (10, 20), "swing_n": (2, 5),
          "swing_lookback": (30, 100), "slow_ratio": (1, 4), "zone_max_age": (96, 400), "stop_buffer": (1, 5)}
INT_PARAMS = ("impulse_bars", "atr_period", "swing_n", "swing_lookback", "zone_max_age", "stop_buffer")

# 規則單基本信息「點 = 0.0001」：S2 的 stop_buffer 以點為單位，換算成價格用。
POINT_SIZE = 0.0001


class Strategy:
    title = "強突破慢回踩的三重過濾供需區"
    param_labels = {"impulse_bars": "移動窗口根數", "impulse_atr": "激進移動最小幅度（ATR 倍數）",
                    "atr_period": "ATR 根數", "swing_n": "前波高低左右比較根數",
                    "swing_lookback": "前波回看根數", "slow_ratio": "回踩根數 / 移動根數 最小倍數",
                    "zone_max_age": "供需區最大根數", "stop_buffer": "止損緩衝（點）"}
    indicator_labels = {"atr": "Z 的 ATR 值", "atr_thr_r": "激進移動門檻（取整後）",
                        "impulse_r": "窗口移動幅度（取整後）", "zone_top": "區域上沿（原值）",
                        "zone_top_r": "區域上沿（取整後）", "zone_bot": "區域下沿（原值）",
                        "zone_bot_r": "區域下沿（取整後）", "swing_r": "前波高/低（取整後）",
                        "bos_close_r": "窗口最高/最低收盤（取整後）", "p_extreme": "P 極值（原值）",
                        "p_extreme_r": "P 極值（取整後）", "moves": "移動根數", "pullback": "回踩根數",
                        "z_age": "Z 與 t 相隔根數"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_fpsq_nnmqwi_daa6_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # 所需數據根數（見規則單「所需數據」）
        self.need = (p["zone_max_age"] + p["swing_lookback"] + p["swing_n"] + p["atr_period"] + 2)
        # 增量狀態：已規整（取整）的中間價序列，只由看過的 K 線算出
        self.last_open = None
        self.o_r = np.zeros(0)
        self.h_r = np.zeros(0)
        self.l_r = np.zeros(0)
        self.c_r = np.zeros(0)

    def update_cache(self, ctx, o, h, l, c, times):
        """只對上次判定之後新收盤的 K 線做取整，其餘沿用。"""
        need = self.need
        if self.last_open is None:
            k = need
        else:
            k = need - int(np.searchsorted(times, self.last_open, side="right"))
        if k > 0:
            k = min(k, need)
            rr = ctx.round_price
            new_o, new_h, new_l, new_c = [np.array([rr(x) for x in a[need - k:]]) for a in (o, h, l, c)]
            if k >= need:
                self.o_r, self.h_r, self.l_r, self.c_r = new_o, new_h, new_l, new_c
            else:
                self.o_r = np.concatenate((self.o_r[k:], new_o))
                self.h_r = np.concatenate((self.h_r[k:], new_h))
                self.l_r = np.concatenate((self.l_r[k:], new_l))
                self.c_r = np.concatenate((self.c_r[k:], new_c))
        self.last_open = times[-1]

    def find_swing(self, arr, z, is_high):
        """[D3] 序號不晚於 z - swing_n、不早於 z - swing_lookback 的 K 線中，最晚的前波高（低）；沒有則 None。"""
        n = self.params["swing_n"]
        for j in range(z - n, z - self.params["swing_lookback"] - 1, -1):
            left, right = arr[j - n:j], arr[j + 1:j + n + 1]
            if is_high:
                if arr[j] > left.max() and arr[j] > right.max():
                    return float(arr[j])
            elif arr[j] < left.min() and arr[j] < right.min():
                return float(arr[j])
        return None

    def check_zone(self, ctx, z, t, is_long, raw):
        """對已通過 D6/D8/D9 觸區/E6 的候選 Z 檢查 D5、D7、D9 未測試、D10，通過則返回開倉指令。"""
        p = self.params
        rr = ctx.round_price
        h_r, l_r, c_r = self.h_r, self.l_r, self.c_r
        ib = p["impulse_bars"]
        win = slice(z + 1, z + ib + 1)                                       # [D4] 窗口
        a = atr(raw["h"][:z + 1], raw["l"][:z + 1], raw["c"][:z + 1], p["atr_period"])   # [D2]
        if not math.isfinite(a) or a <= 0:
            return None
        thr_r = rr(p["impulse_atr"] * a)
        if is_long:
            imp_r = rr(h_r[win].max() - l_r[z])                              # [D5] 做多方向
        else:
            imp_r = rr(h_r[z] - l_r[win].min())                              # [D5] 做空方向
        if not imp_r >= thr_r:                                               # [E1]
            return None
        swing = self.find_swing(h_r if is_long else l_r, z, is_long)         # [D3]
        if swing is None:
            return None
        if is_long:
            bos_c = float(c_r[win].max())
            if not bos_c > swing:                                            # [D7] [E3]
                return None
            if not np.all(l_r[z + 2:t] > h_r[z]):                            # [D9] 未測試
                return None
            sub = h_r[z + 1:t]
        else:
            bos_c = float(c_r[win].min())
            if not bos_c < swing:                                            # [D7] [E3]
                return None
            if not np.all(h_r[z + 2:t] < l_r[z]):                            # [D9] 未測試
                return None
            sub = l_r[z + 1:t]
        # [D10] P：範圍內極值，並列取最晚
        if is_long:
            pj = len(sub) - 1 - int(np.argmax(sub[::-1]))
        else:
            pj = len(sub) - 1 - int(np.argmin(sub[::-1]))
        pi = z + 1 + pj
        moves, pullback = pi - z, t - pi
        if not pullback >= p["slow_ratio"] * moves:                          # [D10] [F1] 緩慢回踩
            return None
        p_raw = float(raw["h"][pi] if is_long else raw["l"][pi])
        p_r = float(sub[pj])
        buffer_px = p["stop_buffer"] * POINT_SIZE
        snap = {"atr": float(a), "atr_thr_r": thr_r, "impulse_r": imp_r,
                "zone_top": float(raw["h"][z]), "zone_top_r": float(h_r[z]),
                "zone_bot": float(raw["l"][z]), "zone_bot_r": float(l_r[z]),
                "swing_r": swing, "bos_close_r": bos_c, "p_extreme": p_raw, "p_extreme_r": p_r,
                "moves": moves, "pullback": pullback, "z_age": t - z,
                "high": float(raw["h"][t]), "high_r": float(h_r[t]),
                "high_prev": float(raw["h"][t - 1]), "high_prev_r": float(h_r[t - 1]),
                "low": float(raw["l"][t]), "low_r": float(l_r[t]),
                "low_prev": float(raw["l"][t - 1]), "low_prev_r": float(l_r[t - 1]),
                "close": float(raw["c"][t]), "close_r": float(c_r[t]),
                "close_prev": float(raw["c"][t - 1]), "close_prev_r": float(c_r[t - 1])}
        if is_long:
            stop = float(raw["l"][z]) - buffer_px                            # [S1] [S2]
            return Open("long", stop=stop, target=p_raw, indicators=snap, size_factor=1)   # [E5] [X1] [P1]
        stop = float(raw["h"][z]) + buffer_px                                # [S1] [S2]
        return Open("short", stop=stop, target=p_raw, indicators=snap, size_factor=1)      # [E5] [X1] [P1]

    def on_bar(self, ctx):
        p = self.params
        need = self.need
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        raw = {"o": ((b["bid_open"] + b["ask_open"]) / 2).to_numpy(),
               "h": ((b["bid_high"] + b["ask_high"]) / 2).to_numpy(),
               "l": ((b["bid_low"] + b["ask_low"]) / 2).to_numpy(),
               "c": ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()}
        times = b["open_time"].astype("int64").to_numpy()
        self.update_cache(ctx, raw["o"], raw["h"], raw["l"], raw["c"], times)
        if ctx.position is not None:                                         # [S3] [X2] 持倉不動，無其他出場
            return None
        o_r, h_r, l_r, c_r = self.o_r, self.h_r, self.l_r, self.c_r
        t = need - 1                                                         # [D1] t：剛收盤的當前 K 線
        zs = np.arange(t - p["zone_max_age"], t - p["impulse_bars"])         # [D1] 相隔根數 ∈ [impulse_bars+1, zone_max_age]
        zs1, zs2 = zs + 1, zs + 2
        long_m = ((c_r[zs] < o_r[zs]) & (c_r[zs1] > o_r[zs1])                # [E2] [D6] Z 陰線、Z+1 陽線
                  & (l_r[zs2] > h_r[zs])                                     # [E4] [D8] FVG
                  & (l_r[t] <= h_r[zs])                                      # [E5] [D9] 觸區
                  & (c_r[t] > l_r[zs]))                                      # [E6]
        short_m = ((c_r[zs] > o_r[zs]) & (c_r[zs1] < o_r[zs1])               # [E2] [D6] Z 陽線、Z+1 陰線
                   & (h_r[zs2] < l_r[zs])                                    # [E4] [D8] FVG
                   & (h_r[t] >= l_r[zs])                                     # [E5] [D9] 觸區
                   & (c_r[t] < h_r[zs]))                                     # [E6]
        cand = np.flatnonzero(long_m | short_m)
        for ci in cand[::-1]:                                                # [E7] 由最晚的 Z 起，第一個全部通過者
            z = int(zs[ci])
            cmd = self.check_zone(ctx, z, t, bool(long_m[ci]), raw)
            if cmd is not None:
                return cmd
        return None
