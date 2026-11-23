"""區間突破後首次蓄勢整理待 20 期均線追上整理低點再突破整理高點：按規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from fx.backtest.strategy import Close, PlaceOrder
from fx.indicators import atr

DEFAULTS = {"ema_period": 20, "range_n": 60, "setup_max": 30, "build_min": 3, "stop_buffer_atr": 1.0,
            "atr_period": 14, "warmup_bars": 100, "order_valid_bars": 1}
RANGES = {"ema_period": (20, 20), "range_n": (50, 100), "setup_max": (10, 60), "build_min": (2, 10),
          "stop_buffer_atr": (0.25, 2.0), "atr_period": (14, 14), "warmup_bars": (100, 300),
          "order_valid_bars": (1, 1)}


class Strategy:
    title = "區間突破後首次蓄勢整理（First Pullback）"
    param_labels = {"ema_period": "均線根數（固定）", "range_n": "區間突破回看根數", "setup_max": "尋找 B 的窗口根數",
                    "build_min": "蓄勢整理最少根數", "stop_buffer_atr": "止損緩衝（ATR 倍數）",
                    "atr_period": "ATR 根數（固定）", "warmup_bars": "EMA 遞推根數",
                    "order_valid_bars": "掛單有效判定次數（固定）"}
    indicator_labels = {"close": "收盤（當前一根，原值）", "close_r": "收盤（當前一根，取整後）",
                        "close_prev": "收盤（前一根，原值）", "close_prev_r": "收盤（前一根，取整後）",
                        "ema": "EMA（當前一根，原值）", "ema_r": "EMA（當前一根，取整後）",
                        "ema_prev": "EMA（前一根，原值）", "ema_prev_r": "EMA（前一根，取整後）",
                        "bh": "整理上沿 BH（原值）", "bh_r": "整理上沿 BH（取整後）",
                        "bl": "整理下沿 BL（原值）", "bl_r": "整理下沿 BL（取整後）",
                        "n_build": "整理根數", "atr": "ATR", "stop_buffer": "止損緩衝距離",
                        "b_close": "B 收盤（原值）", "b_close_r": "B 收盤（取整後）",
                        "b_ref": "B 之前 range_n 根極值（原值）", "b_ref_r": "B 之前 range_n 根極值（取整後）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_frhe_ft4dvo_6614_i04 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool):
                raise ValueError(f"{name} 不接受布林值，收到 {v!r}")
            if isinstance(DEFAULTS[name], int):
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            else:
                v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    def chart_overlays(self) -> list[dict]:
        p = self.params
        return [{"kind": "ema", "period": p["ema_period"], "price": "mid", "label": f"EMA{p['ema_period']}"}]

    def find_b(self, flags):
        """D3：窗口內最早的突破 K 線，回傳在窗口數組中的索引；沒有則 None。"""
        hit = np.flatnonzero(flags)
        if len(hit) == 0:
            return None
        return int(hit[0])

    def consolidation(self, ext, b_idx, use_max):
        """D4：從 B 起（含）取極值 K 線 P（極值相同取最晚），回傳 P 的索引。"""
        seg = ext[b_idx:]
        k = int(np.argmax(seg[::-1])) if use_max else int(np.argmin(seg[::-1]))
        return b_idx + len(seg) - 1 - k

    def prior_trade_used(self, ctx, direction, b_close_time):
        """F2：同方向、開倉時刻晚於該 B 收盤時刻的成交或持倉是否存在。"""
        pos = ctx.position
        if pos is not None and pos.direction == direction and pos.entry_time > b_close_time:
            return True
        for t in ctx.closed_trades:
            if t.direction == direction and t.entry_time > b_close_time:
                return True
        return False

    def on_bar(self, ctx):
        p = self.params
        span = p["range_n"] + p["setup_max"]
        need = max(span, p["warmup_bars"], p["atr_period"] + 1)         # 所需數據
        b = ctx.bars(ctx.timeframe, need)
        if len(b) < need:
            return None
        mid = {f: ((b[f"bid_{f}"] + b[f"ask_{f}"]) / 2).to_numpy() for f in ("high", "low", "close")}
        hi, lo, cl = mid["high"], mid["low"], mid["close"]
        r = ctx.round_price

        # [D1] EMA：最近 warmup_bars 根上遞推，初值取最早一根收盤，係數 2/(period+1)
        alpha = 2 / (p["ema_period"] + 1)
        closes = cl[-p["warmup_bars"]:]
        ema_now = float(closes[0])
        ema_prev = ema_now
        for x in closes[1:]:
            ema_prev = ema_now
            ema_now = alpha * float(x) + (1 - alpha) * ema_now
        ema_r, ema_prev_r = r(ema_now), r(ema_prev)
        c_now, c_prev = float(cl[-1]), float(cl[-2])
        c_now_r, c_prev_r = r(c_now), r(c_prev)

        pos = ctx.position
        if pos is not None:                                             # [E9] 持倉中不發開倉或掛單指令
            snap = {"close": c_now, "close_r": c_now_r, "close_prev": c_prev, "close_prev_r": c_prev_r,
                    "ema": ema_now, "ema_r": ema_r, "ema_prev": ema_prev, "ema_prev_r": ema_prev_r}
            if pos.direction == "long" and c_now_r < ema_r:             # [X1] [X4] 收盤低於 EMA 全平
                return Close("收盤跌破均線", indicators=snap)
            if pos.direction == "short" and c_now_r > ema_r:            # [X2] [X4] 收盤高於 EMA 全平
                return Close("收盤漲破均線", indicators=snap)
            return None                                                 # [S4] 止損不移動；[X3] 無止盈

        a = atr(hi, lo, cl, p["atr_period"])                            # [D1] ATR
        if not math.isfinite(a) or a <= 0:
            return None
        buf = p["stop_buffer_atr"] * a                                  # [S3] 緩衝距離

        hi_w, lo_w, cl_w = hi[-span:], lo[-span:], cl[-span:]
        hr = np.array([r(float(x)) for x in hi_w])
        lr = np.array([r(float(x)) for x in lo_w])
        cr = np.array([r(float(x)) for x in cl_w])
        n = p["range_n"]
        # [D2] 突破：收盤價嚴格高於（低於）其前 range_n 根最高（最低）價的極值
        prior_max = sliding_window_view(hr[:-1], n).max(axis=1)
        prior_min = sliding_window_view(lr[:-1], n).min(axis=1)
        up_flags = cr[n:] > prior_max
        dn_flags = cr[n:] < prior_min
        # [D3] 窗口為最近 setup_max 根（含當前），取最早的一根為 B
        b_up = self.find_b(up_flags)
        b_dn = self.find_b(dn_flags)
        times = b["close_time"].to_numpy()[-span:]
        cands = []

        for direction, kb, flags_ref in (("long", b_up, prior_max), ("short", b_dn, prior_min)):
            if kb is None:                                              # [E1] [E5] 需存在 B
                continue
            b_idx = n + kb
            use_max = direction == "long"
            p_idx = self.consolidation(hr if use_max else lr, b_idx, use_max)   # [D4] P
            n_build = span - 1 - p_idx
            if n_build < p["build_min"]:                                # [E2] [E6] 整理根數
                continue
            bh = float(hi_w[p_idx + 1:].max())                          # [D4] 整理上沿
            bl = float(lo_w[p_idx + 1:].min())                          # [D4] 整理下沿
            bh_r, bl_r = r(bh), r(bl)
            if not (bl_r <= ema_r <= bh_r):                             # [E3] [E7] [D5] 均線追上整理
                continue
            b_time = times[b_idx]
            if self.prior_trade_used(ctx, direction, b_time):           # [F2] 同一 B 只入場一次
                continue
            ref_raw = hi_w[b_idx - n:b_idx].max() if use_max else lo_w[b_idx - n:b_idx].min()
            cands.append((b_idx, direction, bh, bl, bh_r, bl_r, n_build, float(ref_raw), float(flags_ref[kb])))

        if not cands:                                                   # [F1] 未滿足整理與均線條件不開倉
            return None
        cand = max(cands, key=lambda c: c[0])                           # [E9] 兩向同時成立取 B 較晚者
        b_idx, direction, bh, bl, bh_r, bl_r, n_build, b_ref, b_ref_r = cand
        snap = {"close": c_now, "close_r": c_now_r, "close_prev": c_prev, "close_prev_r": c_prev_r,
                "ema": ema_now, "ema_r": ema_r, "ema_prev": ema_prev, "ema_prev_r": ema_prev_r,
                "bh": bh, "bh_r": bh_r, "bl": bl, "bl_r": bl_r, "n_build": n_build, "atr": a,
                "stop_buffer": buf, "b_close": float(cl_w[b_idx]), "b_close_r": float(cr[b_idx]),
                "b_ref": b_ref, "b_ref_r": b_ref_r}
        # [X3] 掛單不帶止盈；[P1] 不帶倉位比例；[E10] 每次判定重新掛出，有效期 order_valid_bars 次判定
        if direction == "long":
            return PlaceOrder("stop", "long", price=bh, stop=bl - buf,              # [E4] [S1]
                              expire_bars=p["order_valid_bars"], indicators=snap)
        return PlaceOrder("stop", "short", price=bl, stop=bh + buf,                 # [E8] [S2]
                          expire_bars=p["order_valid_bars"], indicators=snap)
