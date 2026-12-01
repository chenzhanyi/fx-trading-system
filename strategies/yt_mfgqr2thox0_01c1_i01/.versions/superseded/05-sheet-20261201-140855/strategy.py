"""動能前側 MACD 順勢剝頭皮（EURUSD M1）：按 strategies/yt_mfgqr2thox0_01c1_i01/規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Close, Open

DEFAULTS = {"fast": 12, "slow": 26, "signal": 9, "ema_short": 9, "ema_mid": 20, "max_pullbacks": 2,
            "pb_bars": 10, "move_lookback": 240, "sl_points": 12, "tp_points": 8}
FIXED = ("fast", "slow", "signal", "ema_short", "ema_mid", "max_pullbacks")   # 「固定」：只接受預設值
RANGES = {"pb_bars": (5, 20), "move_lookback": (120, 480), "sl_points": (8, 20), "tp_points": (4, 12)}
INT_PARAMS = ("pb_bars", "move_lookback")
POINT = 0.0001      # 規則單「點」：1 點 = 0.0001


def num_ok(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and bool(np.isfinite(v))


class Strategy:
    title = "動能前側 MACD 順勢剝頭皮"
    param_labels = {"fast": "MACD 快線 EMA 根數", "slow": "MACD 慢線 EMA 根數", "signal": "信號線 EMA 根數",
                    "ema_short": "均線 A 根數", "ema_mid": "均線 B 根數", "max_pullbacks": "前側最大回撤次數",
                    "pb_bars": "回撤觸及均線 A 回看根數", "move_lookback": "零軸穿越起點回看根數",
                    "sl_points": "止損距離（點）", "tp_points": "止盈距離（點）"}
    indicator_labels = {"macd": "MACD線（當前，原值）", "macd_prev": "MACD線（前一根，原值）",
                        "signal": "信號線（當前，原值）", "hist": "柱（當前，原值）", "hist_prev": "柱（前一根，原值）",
                        "close": "收盤（中間價，當前）", "close_r": "收盤（中間價，取整後）",
                        "prev_high": "前一根最高（中間價）", "prev_high_r": "前一根最高（取整後）",
                        "prev_low": "前一根最低（中間價）", "prev_low_r": "前一根最低（取整後）",
                        "ema_b": "均線 B（當前，原值）", "ema_b_r": "均線 B（當前，取整後）",
                        "ema_b_prev": "均線 B（前一根，原值）", "ema_b_prev_r": "均線 B（前一根，取整後）",
                        "touch_extreme": "觸及根最低/最高（中間價，原值）", "touch_extreme_r": "觸及根最低/最高（取整後）",
                        "touch_ema_a": "觸及根均線 A（原值）", "touch_ema_a_r": "觸及根均線 A（取整後）",
                        "pullbacks": "回撤次數", "start_age": "零軸穿越起點距當前根數"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_mfgqr2thox0_01c1_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in FIXED:
            if isinstance(p[name], bool) or not num_ok(p[name]) or p[name] != DEFAULTS[name]:
                raise ValueError(f"{name} 是固定參數，只接受 {DEFAULTS[name]}，收到 {p[name]!r}")
            p[name] = DEFAULTS[name]
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if not num_ok(v):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
            if name in INT_PARAMS:
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p
        # [D1] 所需根數與 EMA 權重（序列第一根取其收盤價，遞推係數 2 / (n + 1)；以閉式向量化計算，結果與遞推一致）
        self.need = p["move_lookback"] + 3 * p["slow"] + p["signal"]
        t = np.arange(self.need, dtype=float)
        self.ema_up = {}
        self.ema_scale = {}
        for n in {p["fast"], p["slow"], p["signal"], p["ema_short"], p["ema_mid"]}:
            a = 2.0 / (n + 1)
            self.ema_up[n] = (1.0 - a) ** (-t)
            self.ema_scale[n] = a * (1.0 - a) ** t

    def ema(self, x, n):
        """[D1] EMA：序列第一根取其值，遞推係數 2/(n+1)。"""
        x0 = x[0]
        return x0 + self.ema_scale[n] * np.cumsum((x - x0) * self.ema_up[n])

    def on_bar(self, ctx):
        p = self.params
        b = ctx.bars(ctx.timeframe, self.need)
        if len(b) < self.need:
            return None
        r = ctx.round_price
        bid_c = b["bid_close"].to_numpy()
        ask_c = b["ask_close"].to_numpy()
        c = (bid_c + ask_c) / 2                                       # [D1] 中間價收盤價
        macd = self.ema(c, p["fast"]) - self.ema(c, p["slow"])        # [D1] MACD線
        sig = self.ema(macd, p["signal"])                             # [D1] 信號線
        hist = macd - sig                                             # [D1] 柱
        h_now, h_prev = float(hist[-1]), float(hist[-2])
        c_now = float(c[-1])
        pos = ctx.position

        if pos is not None:
            # [X4] X2、X3 任一成立即平倉，同一次判定只發一條指令
            ema_b = self.ema(c, p["ema_mid"])
            eb_now, eb_prev = float(ema_b[-1]), float(ema_b[-2])
            c_r, eb_r = r(c_now), r(eb_now)
            if pos.direction == "long":
                x2 = h_now <= 0                                       # [X2] 做多：柱不高於 0
                x3 = c_r < eb_r                                       # [X3] 做多：收盤低於均線 B
            else:
                x2 = h_now >= 0                                       # [X2] 做空：柱不低於 0
                x3 = c_r > eb_r                                       # [X3] 做空：收盤高於均線 B
            if not (x2 or x3):
                return None                                           # [S2] 不移動止損價
            snap = {"macd": float(macd[-1]), "macd_prev": float(macd[-2]), "signal": float(sig[-1]),
                    "hist": h_now, "hist_prev": h_prev, "close": c_now, "close_r": c_r,
                    "ema_b": eb_now, "ema_b_r": eb_r, "ema_b_prev": eb_prev, "ema_b_prev_r": r(eb_prev)}
            return Close("X2 MACD反向交叉" if x2 else "X3 跌破均線B", indicators=snap)
        if ctx.order is not None:
            return None

        # [E1] [D3] MACD 敞開且順向：柱順向，且當前柱比前一根更向順勢方向擴大
        if h_now > 0 and h_now > h_prev:
            s = 1
        elif h_now < 0 and h_now < h_prev:
            s = -1
        else:
            return None

        # [E3] 回撤結束的觸發：收盤價越過前一根極值（不含相等）
        bid_h, ask_h = b["bid_high"].to_numpy(), b["ask_high"].to_numpy()
        bid_l, ask_l = b["bid_low"].to_numpy(), b["ask_low"].to_numpy()
        mid_h = (bid_h + ask_h) / 2
        mid_l = (bid_l + ask_l) / 2
        c_r = r(c_now)
        ph, pl = float(mid_h[-2]), float(mid_l[-2])
        ph_r, pl_r = r(ph), r(pl)
        if s == 1:
            if not c_r > ph_r:
                return None
        elif not c_r < pl_r:
            return None

        # [E4] 收盤價在均線 B 順勢一側（不含相等）
        ema_b = self.ema(c, p["ema_mid"])
        eb_now, eb_prev = float(ema_b[-1]), float(ema_b[-2])
        eb_r = r(eb_now)
        if s == 1:
            if not c_r > eb_r:
                return None
        elif not c_r < eb_r:
            return None

        # [F1] [D2] 前側：起點（最近 move_lookback 根內最近一次 MACD線穿越零軸）、同側、回撤次數
        m_s = s * macd
        if not m_s[-1] > 0:
            return None
        n = len(macd)
        cross = (m_s[1:] > 0) & (m_s[:-1] <= 0)       # cross[j] 對應第 j+1 根
        idx = np.flatnonzero(cross[-p["move_lookback"]:])
        if len(idx) == 0:
            return None
        start_i = n - p["move_lookback"] + int(idx[-1])
        h_s = s * hist
        back = (h_s[:-1] > 0) & (h_s[1:] <= 0)        # back[j] 對應第 j+1 根；起點之後一根起 → j ≥ start_i
        pb_cnt = int(np.count_nonzero(back[start_i:]))
        if pb_cnt > p["max_pullbacks"]:
            return None

        # [E2] [D4] 回撤觸及均線 A：最近 pb_bars 根內至少一根的極值（取整後）觸及該根均線 A（取整後）
        ema_a = self.ema(c, p["ema_short"])
        extreme = mid_l if s == 1 else mid_h
        touched = False
        t_ext = t_ema = 0.0
        t_ext_r = t_ema_r = 0.0
        for k in range(-p["pb_bars"], 0):
            e_r, a_r = r(float(extreme[k])), r(float(ema_a[k]))
            hit = e_r <= a_r if s == 1 else e_r >= a_r
            if hit:
                touched = True
                t_ext, t_ema, t_ext_r, t_ema_r = float(extreme[k]), float(ema_a[k]), e_r, a_r
        if not touched:
            return None

        snap = {"macd": float(macd[-1]), "macd_prev": float(macd[-2]), "signal": float(sig[-1]),
                "hist": h_now, "hist_prev": h_prev, "close": c_now, "close_r": c_r,
                "prev_high": ph, "prev_high_r": ph_r, "prev_low": pl, "prev_low_r": pl_r,
                "ema_b": eb_now, "ema_b_r": eb_r, "ema_b_prev": eb_prev, "ema_b_prev_r": r(eb_prev),
                "touch_extreme": t_ext, "touch_extreme_r": t_ext_r, "touch_ema_a": t_ema, "touch_ema_a_r": t_ema_r,
                "pullbacks": pb_cnt, "start_age": n - 1 - start_i}
        sl = p["sl_points"] * POINT
        tp = p["tp_points"] * POINT
        # [P1] 開倉指令不帶倉位比例：倉位由回測設定計算
        if s == 1:
            ref = float(ask_c[-1])                                    # 做多用賣價
            return Open("long", stop=ref - sl, target=ref + tp, indicators=snap)    # [S1] [X1]
        ref = float(bid_c[-1])                                        # 做空用買價
        return Open("short", stop=ref + sl, target=ref - tp, indicators=snap)       # [S1] [X1]
