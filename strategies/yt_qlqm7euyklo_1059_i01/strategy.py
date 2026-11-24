"""流動性清掃後反向公允價值缺口（IFVG）V 型反轉：按 strategies/yt_qlqm7euyklo_1059_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Close, Modify, Open
from fx.indicators import atr

DEFAULTS = {"liq_lookback": 24, "inv_window": 6, "body_ratio": 0.6, "atr_period": 14,
            "stop_buffer_atr": 0.5, "be_fraction": 0.5, "max_trades_per_day": 2, "day_start_hour": 17}
RANGES = {"liq_lookback": (12, 48), "inv_window": (3, 12), "body_ratio": (0.5, 0.8), "atr_period": (10, 20),
          "stop_buffer_atr": (0, 1), "be_fraction": (0.3, 0.7),
          "max_trades_per_day": (2, 2), "day_start_hour": (17, 17)}
FIXED = ("max_trades_per_day", "day_start_hour")
INT_PARAMS = ("liq_lookback", "inv_window", "atr_period", "max_trades_per_day", "day_start_hour")
NY_TZ = "America/New_York"
FLOAT_EPS = float(np.finfo(float).eps)      # 只用來吸收「實體 ≥ 比例 × 全幅」乘法的浮點噪聲


class Strategy:
    title = "流動性清掃後反向公允價值缺口（IFVG）V 型反轉"
    param_labels = {"liq_lookback": "前期高低點取的 M15 根數", "inv_window": "G 與 C 最多相隔的 M5 根數",
                    "body_ratio": "強力 K 線實體佔全幅最低比例", "atr_period": "ATR 的 M5 根數",
                    "stop_buffer_atr": "止損緩衝（ATR 倍數）", "be_fraction": "保本觸發位比例",
                    "max_trades_per_day": "每交易日最多開倉筆數（固定）", "day_start_hour": "交易日起點紐約鐘點（固定）"}
    indicator_labels = {"c_close": "C 收盤（中間價，原值）", "c_close_r": "C 收盤（取整後）",
                        "gap_lo": "缺口下沿（取整後）", "gap_hi": "缺口上沿（取整後）",
                        "atr": "ATR", "target": "止盈價（前期高低點）", "stop": "止損價"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_qlqm7euyklo_1059_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            if name in FIXED and v != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}")
            p[name] = v
        self.params = p
        # 以下是跨 K 線狀態，只由已看到的數據算出
        self.zone_lo = None          # [X4] 開倉時記下的缺口下沿（取整後）
        self.zone_hi = None          # [X4] 開倉時記下的缺口上沿（取整後）
        self.be_trigger = None       # [S3] 保本觸發價
        self.be_armed = False        # [S3] 已觸發、等待發改單
        self.be_done = False         # [S2] 已移到入場價，之後不再移動

    # ------------------------------------------------------------------ 輔助
    def day_key(self, ts):
        """[D5] 交易日編號：紐約時間，鐘點不早於 day_start_hour 的算下一個日曆日。"""
        t = ts if ts.tzinfo is not None else ts.tz_localize("UTC")
        w = t.tz_convert(NY_TZ)                                          # [D5] 紐約時間
        return w.toordinal() + (1 if w.hour >= self.params["day_start_hour"] else 0)

    def trades_today(self, ctx):
        """[F1] 本交易日內已有開倉成交的筆數（已平倉成交記錄）。"""
        today = self.day_key(ctx.now)
        n = 0
        for tr in reversed(ctx.closed_trades):
            key = self.day_key(tr.entry_time)
            if key == today:
                n += 1
            elif key < today:
                break
        return n

    def liquidity(self, m15, h15, l15, t):
        """[D2] 以時刻 t 為 T：收盤時間不晚於 t 的最近 liq_lookback 根 M15 的（最高價最大值，最低價最小值）。"""
        liq = self.params["liq_lookback"]
        cnt = int((m15["close_time"] <= t).to_numpy().sum())
        if cnt < liq:
            return None
        return float(h15[cnt - liq:cnt].max()), float(l15[cnt - liq:cnt].min())

    def is_strong(self, r, o, h, l, c, i, bullish):
        """[D4] 第 i 根（中間價，取整後比較）是否為強力陽線（bullish）或強力陰線。"""
        oo, hh, ll, cc = r(o[i]), r(h[i]), r(l[i]), r(c[i])
        rng = hh - ll
        if not rng > 0:
            return False
        if abs(cc - oo) < self.params["body_ratio"] * rng - FLOAT_EPS:
            return False
        return cc > oo if bullish else cc < oo

    # ------------------------------------------------------------------ 主流程
    def on_bar(self, ctx):
        p = self.params
        need = max(p["atr_period"] + 1, p["inv_window"] + 1 + 2)         # 所需數據：M5 回看根數
        b = ctx.bars("M5", need)
        if len(b) < need:
            return None
        pos = ctx.position
        if pos is not None:                                              # [E3] 持倉中不開新倉，只管理持倉
            return self.manage(ctx, pos, b)
        return self.find_entry(ctx, b, need)

    def manage(self, ctx, pos, b):
        p = self.params
        r = ctx.round_price
        if self.zone_lo is None or self.zone_hi is None or self.be_trigger is None:
            return None
        if b["open_time"].iloc[-1] < pos.entry_time:                     # [X3] 只看入場成交後開盤的 K 線
            return None
        mid_close = float((b["bid_close"].iloc[-1] + b["ask_close"].iloc[-1]) / 2)
        mc_r = r(mid_close)
        long_side = pos.direction == "long"
        snap = {"close": mid_close, "close_r": mc_r, "gap_lo": self.zone_lo, "gap_lo_r": r(self.zone_lo),
                "gap_hi": self.zone_hi, "gap_hi_r": r(self.zone_hi)}
        # [X3] [X4] 反向收盤失效離場：做多收盤低於缺口下沿，做空收盤高於缺口上沿（嚴格，取整後）
        if long_side and mc_r < r(self.zone_lo):
            return Close("IFVG 反向收盤失效", indicators=snap)
        if (not long_side) and mc_r > r(self.zone_hi):
            return Close("IFVG 反向收盤失效", indicators=snap)
        if self.be_done:                                                 # [S2] 保本只移一次
            return None
        if long_side:
            ext = float(b["bid_high"].iloc[-1])                          # [S3] 做多用買價最高價
            cls = float(b["bid_close"].iloc[-1])
            if not self.be_armed and r(ext) >= r(self.be_trigger):       # [S3] 觸發
                self.be_armed = True
            ok_side = r(cls) > r(pos.entry_price)                        # [S3] 買價收盤高於入場價才可移動
        else:
            ext = float(b["ask_low"].iloc[-1])                           # [S3] 做空用賣價最低價
            cls = float(b["ask_close"].iloc[-1])
            if not self.be_armed and r(ext) <= r(self.be_trigger):       # [S3] 觸發
                self.be_armed = True
            ok_side = r(cls) < r(pos.entry_price)                        # [S3] 賣價收盤低於入場價才可移動
        if self.be_armed and ok_side:
            self.be_done = True
            return Modify(stop=pos.entry_price)                          # [S2] [S3] 止損移到入場價，止盈不變
        return None

    def find_entry(self, ctx, b, need):
        p = self.params
        r = ctx.round_price
        o = ((b["bid_open"].to_numpy() + b["ask_open"].to_numpy()) / 2)
        h = ((b["bid_high"].to_numpy() + b["ask_high"].to_numpy()) / 2)
        l = ((b["bid_low"].to_numpy() + b["ask_low"].to_numpy()) / 2)
        c = ((b["bid_close"].to_numpy() + b["ask_close"].to_numpy()) / 2)
        c_o, c_c = r(o[-1]), r(c[-1])
        if c_c > c_o:
            long_side = True
        elif c_c < c_o:
            long_side = False
        else:
            return None
        if not self.is_strong(r, o, h, l, c, -1, long_side):             # [D4] [E2] [E5] C 是強力 K 線
            return None
        m15 = None
        h15 = l15 = None
        found = None
        for k in range(1, p["inv_window"] + 1):                          # [D6] k 由小到大
            ig, ib, ia = -1 - k, -2 - k, -1 - k - 2                      # G、B、A 的位置
            a_h, a_l, g_h, g_l = r(h[ia]), r(l[ia]), r(h[ig]), r(l[ig])
            if long_side:
                if not a_l > g_h:                                        # [D1] [E1] 下跌缺口
                    continue
                lo, hi = g_h, a_l
            else:
                if not a_h < g_l:                                        # [D1] [E4] 上升缺口
                    continue
                lo, hi = a_h, g_l
            if not self.is_strong(r, o, h, l, c, ib, not long_side):     # [E2] [E5] B 是反向強力 K 線
                continue
            c_close_r = r(c[-1])
            if long_side:
                if not c_close_r > hi:                                   # [E2] C 收盤高於上沿
                    continue
            else:
                if not c_close_r < lo:                                   # [E5] C 收盤低於下沿
                    continue
            between = c[ig + 1:-1]                                       # G 之後、C 之前的收盤價
            if len(between) > 0:
                if long_side and not r(between.max()) <= hi:             # [E2] 之前都未收盤越過上沿
                    continue
                if (not long_side) and not r(between.min()) >= lo:       # [E5] 之前都未收盤跌破下沿
                    continue
            if m15 is None:
                m15 = ctx.bars("M15", p["liq_lookback"] + p["inv_window"])
                h15 = ((m15["bid_high"].to_numpy() + m15["ask_high"].to_numpy()) / 2)
                l15 = ((m15["bid_low"].to_numpy() + m15["ask_low"].to_numpy()) / 2)
            t_a = b["open_time"].iloc[ia]
            sweep = self.liquidity(m15, h15, l15, t_a)                   # [D2] 以 A 的開盤時刻為 T
            if sweep is None:
                continue
            prior_hi, prior_lo = sweep
            if long_side:
                ext = float(l[ia:ig + 1].min())
                if not r(ext) < r(prior_lo):                             # [E1] 先掃了前期低點
                    continue
            else:
                ext = float(h[ia:ig + 1].max())
                if not r(ext) > r(prior_hi):                             # [E4] 先掃了前期高點
                    continue
            found = (k, ia, lo, hi, ext, prior_hi, prior_lo)
            break
        if found is None:
            return None
        k, ia, lo, hi, ext, sw_hi, sw_lo = found

        # [F1] 每個交易日最多開倉 max_trades_per_day 筆
        if self.trades_today(ctx) >= p["max_trades_per_day"]:
            return None
        # [F2] [X1] [X2] 目標價位：以 C 收盤時刻為 T 的前期高點／低點，須在入場方向一側
        tgt = self.liquidity(m15, h15, l15, b["close_time"].iloc[-1])
        if tgt is None:
            return None
        tgt_hi, tgt_lo = tgt
        if long_side:
            target, extra = tgt_hi, tgt_lo
            if not r(target) > r(c[-1]):
                return None
        else:
            target, extra = tgt_lo, tgt_hi
            if not r(target) < r(c[-1]):
                return None
        # [S1] [D3] 初始止損：A 到 C 的極值外加 stop_buffer_atr × ATR
        a = atr(h, l, c, p["atr_period"])
        if not math.isfinite(a) or a <= 0:
            return None
        if long_side:
            extreme = float(l[ia:].min())
            stop = extreme - p["stop_buffer_atr"] * a
        else:
            extreme = float(h[ia:].max())
            stop = extreme + p["stop_buffer_atr"] * a
        # [S3] 保本觸發價：C 收盤價與止盈價之間 be_fraction 位置
        trigger = float(c[-1]) + p["be_fraction"] * (target - float(c[-1]))
        self.zone_lo, self.zone_hi = lo, hi                              # [X4] 開倉時記下缺口上下沿
        self.be_trigger = trigger
        self.be_armed = False
        self.be_done = False
        snap = {"k": k,
                "c_close": float(c[-1]), "c_close_r": r(c[-1]), "c_open": float(o[-1]), "c_open_r": r(o[-1]),
                "c_high": float(h[-1]), "c_high_r": r(h[-1]), "c_low": float(l[-1]), "c_low_r": r(l[-1]),
                "b_close": float(c[-1 - k - 1]), "b_close_r": r(c[-1 - k - 1]),
                "b_open": float(o[-1 - k - 1]), "b_open_r": r(o[-1 - k - 1]),
                "b_high": float(h[-1 - k - 1]), "b_high_r": r(h[-1 - k - 1]),
                "b_low": float(l[-1 - k - 1]), "b_low_r": r(l[-1 - k - 1]),
                "a_high": float(h[ia]), "a_high_r": r(h[ia]), "a_low": float(l[ia]), "a_low_r": r(l[ia]),
                "g_high": float(h[-1 - k]), "g_high_r": r(h[-1 - k]),
                "g_low": float(l[-1 - k]), "g_low_r": r(l[-1 - k]),
                "gap_lo": lo, "gap_hi": hi,
                "sweep_extreme": ext, "sweep_extreme_r": r(ext),
                "prior_high_at_a": sw_hi, "prior_high_at_a_r": r(sw_hi),
                "prior_low_at_a": sw_lo, "prior_low_at_a_r": r(sw_lo),
                "target": target, "target_r": r(target), "other_liquidity": extra,
                "atr": a, "stop_extreme": extreme, "stop": stop, "be_trigger": trigger}
        if k > 1:
            btw = c[-1 - k + 1:-1]
            snap["between_close_max"] = float(btw.max())
            snap["between_close_max_r"] = r(btw.max())
            snap["between_close_min"] = float(btw.min())
            snap["between_close_min_r"] = r(btw.min())
        direction = "long" if long_side else "short"
        # [E3] 收線市價入場；[P1] [P2] 倉位比例為 1（用預設 size_factor）
        return Open(direction, stop=stop, target=target, indicators=snap)
