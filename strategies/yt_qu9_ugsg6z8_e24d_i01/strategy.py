"""動能K線反推未測試訂單塊（Unmitigated OB）回撤限價策略：按 規則單.md 實現，規則編號見註釋。"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import PlaceOrder

DEFAULTS = {"atr_period": 14, "atr_mult": 2, "scan_bars": 5, "sweep_lookback": 3,
            "sl_buffer": 3, "tp_lookback": 96, "valid_bars": 96}
RANGES = {"atr_period": (5, 30), "atr_mult": (1, 3), "scan_bars": (1, 20), "sweep_lookback": (1, 10),
          "sl_buffer": (1, 10), "tp_lookback": (32, 480), "valid_bars": (16, 480)}
POINT = 0.0001      # 基本信息：點 = 0.0001


class Strategy:
    title = "動能K線反推未測試訂單塊回撤限價"
    param_labels = {"atr_period": "ATR 根數", "atr_mult": "動能K線實體與 ATR 的最小倍數",
                    "scan_bars": "候選動能K線回掃根數", "sweep_lookback": "極值條件回看根數",
                    "sl_buffer": "止損緩衝（點）", "tp_lookback": "止盈回看根數", "valid_bars": "掛單有效判定次數"}
    indicator_labels = {"atr": "ATR（m 之前）", "body": "動能K線實體（原值）", "body_r": "動能K線實體（取整後）",
                        "thr": "實體門檻（原值）", "thr_r": "實體門檻（取整後）",
                        "m_open_r": "m 開盤（取整後）", "m_close_r": "m 收盤（取整後）",
                        "ob_open_r": "OB 開盤（取整後）", "ob_close_r": "OB 收盤（取整後）",
                        "ob_high": "OB 高點（原值）", "ob_high_r": "OB 高點（取整後）",
                        "ob_low": "OB 低點（原值）", "ob_low_r": "OB 低點（取整後）",
                        "sweep_ext": "OB 之前回看K線的極值（原值）", "sweep_ext_r": "OB 之前回看K線的極值（取整後）",
                        "buf_ext": "緩衝K線相關價（原值）", "buf_ext_r": "緩衝K線相關價（取整後）",
                        "touch_ext": "m 後一根至 c 的最近 OB 一側極值（原值）",
                        "touch_ext_r": "m 後一根至 c 的最近 OB 一側極值（取整後）",
                        "tp": "止盈價（原值）", "tp_r": "止盈價（取整後）", "sl": "止損價（原值）",
                        "sl_r": "止損價（取整後）", "m_age": "m 距 c 的根數"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_qu9_ugsg6z8_e24d_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
            if isinstance(DEFAULTS[name], int) and name != "atr_mult":
                if float(v) != int(v):
                    raise ValueError(f"{name} 必須是整數，收到 {v}")
                v = int(v)
            if not lo <= v <= hi:
                raise ValueError(f"{name}={v} 不在允許範圍 {lo}–{hi} 內")
            p[name] = v
        self.params = p

    def on_bar(self, ctx):
        p = self.params
        # [E4] 有掛單或持倉期間不產生新信號（掛單過期由 expire_bars 交給引擎撤銷）
        # [S2] 持倉期間不改單；[X2] 除止損與止盈外沒有其他出場（沒有時間平倉、沒有時段限制）
        if ctx.position is not None or ctx.order is not None:
            return None
        # 回看根數（規則單「所需數據」）
        need = max(p["tp_lookback"], p["scan_bars"] + max(p["atr_period"], p["sweep_lookback"]) + 3)
        b = ctx.bars(ctx.timeframe, need)
        n = len(b)
        if n < need:
            return None
        r = ctx.round_price
        # [D1] 只用判定週期已收盤K線的中間價，c 是最後一根
        op = ((b["bid_open"] + b["ask_open"]) / 2).to_numpy()
        hi = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy()
        lo = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy()
        cl = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        # [D2] 真實波幅（tr[i] 用 i-1 根收盤價；第 0 根沒有前收盤）
        tr = np.full(n, np.nan)
        tr[1:] = np.maximum(hi[1:] - lo[1:], np.maximum(np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])))

        # [E3] 候選 m 取最新（編號最大）的一個：k = c 往前第 k 根，k 從 1 起
        for k in range(1, p["scan_bars"] + 1):
            mi = n - 1 - k
            ob = mi - 1
            if mi - p["atr_period"] < 1 or ob - p["sweep_lookback"] < 0:
                break
            # [D3] 動能K線方向與實體
            m_open_r, m_close_r = r(op[mi]), r(cl[mi])
            if m_close_r == m_open_r:
                continue
            up = m_close_r > m_open_r                                   # [E1] 向上對應做多
            a = float(tr[mi - p["atr_period"]:mi].mean())               # [D2] m 之前 atr_period 根的簡單平均
            body = abs(cl[mi] - op[mi])
            thr = p["atr_mult"] * a
            body_r, thr_r = r(body), r(thr)
            if not body_r >= thr_r:                                     # [D3]
                continue
            # [E2] OB 是 m 的前一根，且方向與 m 相反
            ob_open_r, ob_close_r = r(op[ob]), r(cl[ob])
            if up and not ob_close_r < ob_open_r:
                continue
            if not up and not ob_close_r > ob_open_r:
                continue
            ob_high, ob_low = float(hi[ob]), float(lo[ob])
            ob_high_r, ob_low_r = r(ob_high), r(ob_low)
            # [F1] OB 為局部極值：OB 之前 sweep_lookback 根（不含 OB）沒有刺穿
            sw = slice(ob - p["sweep_lookback"], ob)
            if up:
                sweep_ext = float(lo[sw].min())
                sweep_ext_r = r(sweep_ext)
                f1 = not sweep_ext_r < ob_low_r
            else:
                sweep_ext = float(hi[sw].max())
                sweep_ext_r = r(sweep_ext)
                f1 = not sweep_ext_r > ob_high_r
            # [F2] 緩衝K線（m 的後一根）與 OB 之間留有缺口
            if up:
                buf_ext = float(lo[mi + 1])
                buf_ext_r = r(buf_ext)
                f2 = buf_ext_r > ob_high_r
            else:
                buf_ext = float(hi[mi + 1])
                buf_ext_r = r(buf_ext)
                f2 = buf_ext_r < ob_low_r
            # [F3] 從 m 的後一根到 c 都沒有碰觸 OB
            if up:
                touch_ext = float(lo[mi + 1:].min())
                touch_ext_r = r(touch_ext)
                f3 = touch_ext_r > ob_high_r
            else:
                touch_ext = float(hi[mi + 1:].max())
                touch_ext_r = r(touch_ext)
                f3 = touch_ext_r < ob_low_r
            if not (f1 and f2 and f3):                                  # [F4] 缺一則該 OB 無效
                continue

            # [S1] 初始止損：OB 極值之外留 sl_buffer 點，發單時算定
            # [X1] 止盈：c 及之前共 tp_lookback 根的最高價最大值／最低價最小值，發單時算定
            if up:
                sl = ob_low - p["sl_buffer"] * POINT
                tp = float(hi[-p["tp_lookback"]:].max())
            else:
                sl = ob_high + p["sl_buffer"] * POINT
                tp = float(lo[-p["tp_lookback"]:].min())
            sl_r, tp_r = r(sl), r(tp)
            snap = {"atr": a, "body": float(body), "body_r": body_r, "thr": float(thr), "thr_r": thr_r,
                    "m_open_r": m_open_r, "m_close_r": m_close_r, "ob_open_r": ob_open_r,
                    "ob_close_r": ob_close_r, "ob_high": ob_high, "ob_high_r": ob_high_r,
                    "ob_low": ob_low, "ob_low_r": ob_low_r, "sweep_ext": sweep_ext,
                    "sweep_ext_r": sweep_ext_r, "buf_ext": buf_ext, "buf_ext_r": buf_ext_r,
                    "touch_ext": touch_ext, "touch_ext_r": touch_ext_r, "tp": tp, "tp_r": tp_r,
                    "sl": float(sl), "sl_r": sl_r, "m_age": k}
            # [E3] 回撤限價單：做多掛 OB 高點、做空掛 OB 低點；[E4] 有效期 valid_bars 次判定；
            # [P1] 使用全部基礎倉位（size_factor 為 1）
            if up:
                return PlaceOrder("limit", "long", price=ob_high_r, stop=sl_r, target=tp_r,
                                  size_factor=1, expire_bars=p["valid_bars"], indicators=snap)
            return PlaceOrder("limit", "short", price=ob_low_r, stop=sl_r, target=tp_r,
                              size_factor=1, expire_bars=p["valid_bars"], indicators=snap)
        return None
