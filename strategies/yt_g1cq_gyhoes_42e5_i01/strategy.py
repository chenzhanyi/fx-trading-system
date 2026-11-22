"""H4 三類回調價值區結合 H1 結構破壞順勢波段策略：按 strategies/yt_g1cq_gyhoes_42e5_i01/規則單.md 實現，規則編號見註釋。

做空用原始價格；做多把價格取負（高↔低互換）後套用同一套做空算法，這是 D8 對 D7、E5 對 E6 的鏡像，
比較全部在取整後的值上做，取負不改變嚴格／非嚴格比較的結果。
"""
from __future__ import annotations

import math

import numpy as np

from fx.backtest.strategy import Open
from fx.indicators import atr, sma

DEFAULTS = {"swing_n_h4": 2, "swing_n_h1": 2, "sr_lookback": 60, "ma_fast": 20, "ma_slow": 50,
            "zone_tol": 5, "atr_period": 14, "stop_buffer_atr": 1.0, "conservative_stop": False, "tp_rr": 2.0}
RANGES = {"swing_n_h4": (1, 4), "swing_n_h1": (1, 4), "sr_lookback": (30, 120), "ma_fast": (20, 20),
          "ma_slow": (50, 50), "zone_tol": (3, 15), "atr_period": (10, 20), "stop_buffer_atr": (0.5, 2.0),
          "tp_rr": (1.0, 3.0)}
BOOL_PARAMS = ("conservative_stop",)

POINT = 0.0001        # 基本信息「點」：1 點 = 0.0001 價格
H1_PER_H4 = 4         # 所需數據表：每根 H4 對應四根 H1


def swing_points(h, l, n):  # [D2]
    """嚴格高於（低於）左右各 n 根的最高價（最低價）即擺動高（低）點；只返回右側 n 根已收盤、已確認的點的索引。"""
    m = len(h)
    if m < 2 * n + 1:
        return np.zeros(0, dtype=int), np.zeros(0, dtype=int)
    ch, cl = h[n:m - n], l[n:m - n]
    hi_ok = np.ones(m - 2 * n, dtype=bool)
    lo_ok = np.ones(m - 2 * n, dtype=bool)
    for k in range(1, n + 1):
        hi_ok &= (ch > h[n - k:m - n - k]) & (ch > h[n + k:m - n + k])
        lo_ok &= (cl < l[n - k:m - n - k]) & (cl < l[n + k:m - n + k])
    return np.nonzero(hi_ok)[0] + n, np.nonzero(lo_ok)[0] + n


def mid_arrays(b):  # [D1]
    """中間價（買賣價平均）的最高、最低、收盤原值。"""
    return tuple(((b["bid_" + f] + b["ask_" + f]) / 2).to_numpy(dtype=float) for f in ("high", "low", "close"))


def time_ints(b, col):
    return b[col].to_numpy(dtype="datetime64[ns]").astype("int64")


def first_touch(lo_s, hi_s, top, bot):  # [D6]
    """價格範圍與價格帶有重疊（最低價不高於上沿、最高價不低於下沿）；返回最早觸及的位置及該處的帶，沒有則 -1。"""
    top_a = np.broadcast_to(top, lo_s.shape)
    bot_a = np.broadcast_to(bot, lo_s.shape)
    hit = (lo_s <= top_a) & (hi_s >= bot_a)
    if not hit.any():
        return -1, float("nan"), float("nan")
    i = int(np.argmax(hit))
    return i, float(top_a[i]), float(bot_a[i])


class Strategy:
    title = "H4 三類回調價值區結合 H1 結構破壞順勢波段"
    param_labels = {"swing_n_h4": "H4 擺動點左右根數", "swing_n_h1": "H1 擺動點左右根數",
                    "sr_lookback": "水平位 H4 回看根數", "ma_fast": "H4 快均線根數", "ma_slow": "H4 慢均線根數",
                    "zone_tol": "價值區半寬（點）", "atr_period": "H1 ATR 根數",
                    "stop_buffer_atr": "止損緩衝（ATR 倍數）", "conservative_stop": "保守止損",
                    "tp_rr": "止盈倍數（風險距離）"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_g1cq_gyhoes_42e5_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name in BOOL_PARAMS:
            if not isinstance(p[name], bool):
                raise ValueError(f"{name} 只能是 True/False，收到 {p[name]!r}")
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數值，收到 {v!r}")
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
        # 已收盤 K 線的取整結果緩存（鍵為開盤時刻）：只由已經看到的數據算出，免得每次判定重複取整
        self.cache4 = {}
        self.cache1 = {}

    def round_cols(self, ctx, cache, keys, cols):
        """[D1] 逐根按 ctx.round_price 取整，已算過的 K 線直接取緩存。"""
        rows = []
        for i, key in enumerate(keys.tolist()):
            v = cache.get(key)
            if v is None:
                v = tuple(ctx.round_price(float(c[i])) for c in cols)
                cache[key] = v
            rows.append(v)
        arr = np.array(rows, dtype=float)
        return [arr[:, j] for j in range(len(cols))]

    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price
        if ctx.position is not None or ctx.order is not None:       # [X1] 入場後只由止損、止盈平倉；持倉或掛單時不新開
            return None

        # ---- H4：趨勢 ----
        n4, n1 = p["swing_n_h4"], p["swing_n_h1"]
        need4 = p["sr_lookback"] + p["ma_slow"] + 2 * n4
        b4 = ctx.bars("H4", need4)
        if len(b4) < need4:
            return None
        t4o, t4c = time_ints(b4, "open_time"), time_ints(b4, "close_time")
        raw4h, raw4l, raw4c = mid_arrays(b4)
        hi4, lo4 = self.round_cols(ctx, self.cache4, t4o, (raw4h, raw4l))
        sh, sl = swing_points(hi4, lo4, n4)                         # [D2]
        if len(sh) < 2 or len(sl) < 2:                              # [D3] 擺動點不足
            return None
        h_now, h_prev, l_now, l_prev = hi4[sh[-1]], hi4[sh[-2]], lo4[sl[-1]], lo4[sl[-2]]
        down = h_now < h_prev and l_now < l_prev                    # [D3] 下降趨勢
        up = h_now > h_prev and l_now > l_prev                      # [D3] 上升趨勢
        if not (down or up):
            return None
        # [E2] 下降趨勢只做空；[E1] 上升趨勢只做多
        sign = 1 if down else -1
        direction = "short" if down else "long"
        if sign == 1:
            h4t, l4t, sh4t, sl4t = hi4, lo4, sh, sl
        else:
            h4t, l4t, sh4t, sl4t = -lo4, -hi4, sl, sh                # 鏡像：擺動高低點互換
        s_idx = int(sl4t[-1])
        t0 = t4c[s_idx]                                             # [D4] 回調起點 T0

        # ---- H1：結構破壞 ----
        need1 = p["sr_lookback"] * H1_PER_H4 + 2 * n1 + p["atr_period"] + 1
        b1 = ctx.bars("H1", need1)
        if len(b1) < need1:
            return None
        t1 = time_ints(b1, "open_time")
        raw1h, raw1l, raw1c = mid_arrays(b1)
        hi1, lo1, cl1 = self.round_cols(ctx, self.cache1, t1, (raw1h, raw1l, raw1c))
        if sign == 1:
            h1t, l1t, c1t = hi1, lo1, cl1
        else:
            h1t, l1t, c1t = -lo1, -hi1, -cl1
        ih, il = swing_points(h1t, l1t, n1)                         # [D2]
        if len(ih) < 2 + 1:                                         # [D7]/[D8] 序列不成立
            return None
        ic, ib, ia = int(ih[-1]), int(ih[-2]), int(ih[-2 - 1])         # [D7] 高點丙、乙、甲（做多為低點丙、乙、甲，D8）
        lows_b = il[(il > ib) & (il < ic)]
        lows_a = il[(il > ia) & (il < ib)]
        if len(lows_b) == 0 or len(lows_a) == 0:
            return None
        jb = int(lows_b[np.argmin(l1t[lows_b])])                    # [D7] 低點乙（做多為高點乙，D8）
        ja = int(lows_a[np.argmin(l1t[lows_a])])                    # [D7] 低點甲（做多為高點甲，D8）
        # [E4] 做空以 H1 結構破壞入場（[E3] 做多為其鏡像）；[E6] 做空觸發算法（[E5] 做多為其鏡像）
        if not h1t[ib] > h1t[ia]:                                   # [E6] 高點乙高於高點甲（E5：低點乙低於低點甲）
            return None
        if not l1t[jb] > l1t[ja]:                                   # [E6] 低點乙高於低點甲（E5：高點乙低於高點甲）
            return None
        if not h1t[ic] < h1t[ib]:                                   # [E6] 高點丙低於高點乙（E5：低點丙高於低點乙）
            return None
        if not c1t[-1] < l1t[jb]:                                   # [E6] 當前收盤跌破低點乙（E5：突破高點乙）
            return None
        prior = c1t[ic + 1:-1]
        if not bool(np.all(prior >= l1t[jb])):                      # [E6] 只在第一次收盤跌破時觸發
            return None

        # ---- 價值區：回調窗口內的觸及 ----
        # [D4] 回調窗口：開盤時刻不早於 T0 的全部已收盤 H1；[F3] 高點乙（做多為低點乙）所在 K 線不早於 T0
        j0 = int(np.searchsorted(t1, t0, side="left"))
        if ib < j0:                                                 # [F3]
            return None
        seg = slice(j0, ib + 1)                                     # [F3] 觸及線不晚於高點乙所在 K 線
        lo_s, hi_s, open_s = lo1[seg], hi1[seg], t1[seg]
        tolp = p["zone_tol"] * POINT                                # [D5] 價值區半寬
        found = []                                                  # (位置, 上沿, 下沿)
        flags = {}

        # [D5] 水平位：最近 sr_lookback 根 H4 內、開盤早於 T0 所在 H4 K 線的全部已確認擺動高低點價格
        first_h4 = len(t4o) - p["sr_lookback"]
        centers = [sign * h4t[i] for i in sh4t if first_h4 <= i < s_idx]
        centers += [sign * l4t[i] for i in sl4t if first_h4 <= i < s_idx]
        best_h = (-1, float("nan"), float("nan"))
        for c in centers:
            cand = first_touch(lo_s, hi_s, r(c + tolp), r(c - tolp))
            if cand[0] >= 0 and (best_h[0] < 0 or cand[0] < best_h[0]):
                best_h = cand
        flags["zone_h"] = 1 if best_h[0] >= 0 else 0
        if best_h[0] >= 0:
            found.append(best_h)

        # [D5] 均線位：取開盤時刻前已收盤的最後一根 H4 上的 ma_fast、ma_slow 簡單均線
        idx4 = np.searchsorted(t4c, open_s, side="right") - 1
        best_m = (-1, float("nan"), float("nan"))
        for name in ("ma_fast", "ma_slow"):
            ser = sma(raw4c, p[name])
            top_a = np.full(len(open_s), np.nan)
            bot_a = np.full(len(open_s), np.nan)
            for k in np.unique(idx4):
                if k < 0 or not math.isfinite(ser[k]):
                    continue
                c = r(float(ser[k]))
                msk = idx4 == k
                top_a[msk] = r(c + tolp)
                bot_a[msk] = r(c - tolp)
            cand = first_touch(lo_s, hi_s, top_a, bot_a)
            if cand[0] >= 0 and (best_m[0] < 0 or cand[0] < best_m[0]):
                best_m = cand
        flags["zone_ma"] = 1 if best_m[0] >= 0 else 0
        if best_m[0] >= 0:
            found.append(best_m)

        # [D5] 趨勢線位：T0 所在 H4 K 線之前最近兩個同向擺動點（甲較早、乙較晚），乙須比甲更低（做多為更高）
        best_t = (-1, float("nan"), float("nan"))
        pre = [int(i) for i in sh4t if i < s_idx]
        if len(pre) >= 2:
            ya, yb = pre[-2], pre[-1]
            pa, pb = h4t[ya], h4t[yb]
            if pb < pa:
                ta, tb = int(t4o[ya]), int(t4o[yb])
                line = pa + (pb - pa) * (open_s - ta).astype(float) / float(tb - ta)
                top_a = np.empty(len(open_s))
                bot_a = np.empty(len(open_s))
                for k in range(len(open_s)):
                    c = r(float(sign * line[k]))
                    top_a[k] = r(c + tolp)
                    bot_a[k] = r(c - tolp)
                best_t = first_touch(lo_s, hi_s, top_a, bot_a)
        flags["zone_tl"] = 1 if best_t[0] >= 0 else 0
        if best_t[0] >= 0:
            found.append(best_t)

        # [F1] 回調必須先進入三類價值區之一；[F2] 回調窗口內至少一根已收盤 H1 觸及某個價值區
        if not found:
            return None
        touch = min(found, key=lambda x: x[0])
        touch_i = j0 + touch[0]

        # ---- 止損、止盈 ----
        a = atr(raw1h, raw1l, raw1c, p["atr_period"])               # [D9] H1 平均真實波幅
        if not math.isfinite(a):
            return None
        buf = p["stop_buffer_atr"] * a
        if p["conservative_stop"]:                                  # [S3] [S4] 保守止損：價格高於高點乙（做多為低於低點乙）的最近 H4 擺動點
            base = None
            for i in sh4t[::-1]:
                if h4t[i] > h1t[ib]:
                    base = h4t[i]
                    break
            if base is None:                                        # [S4] 找不到則不開倉
                return None
        else:                                                       # [S1] [S2] 標準止損：高點乙（做多為低點乙）外側
            base = h1t[ib]
        stop = r(sign * (base + buf))                               # [S2]/[S4] 外側加 stop_buffer_atr × ATR；[S5] 開倉時一次定下
        ref = float(raw1c[-1])                                      # [X2] 參考價：信號 K 線中間價收盤價
        risk = abs(ref - stop)
        if not risk > 0:
            return None
        target = r(ref - sign * p["tp_rr"] * risk)                  # [X2] 止盈 = 參考價 ∓ tp_rr × 風險距離

        # 核對快照：只記錄，不參與判斷。鍵名 a/b/c 對應甲/乙/丙；主序列做空為高點、做多為低點
        pk, sk = ("high", "low") if sign == 1 else ("low", "high")
        raw_t = (raw1h, raw1l) if sign == 1 else (-raw1l, -raw1h)
        snap = {
            "hi4_last": float(raw4h[sh[-1]]), "hi4_last_r": float(h_now),
            "hi4_prev": float(raw4h[sh[-2]]), "hi4_prev_r": float(h_prev),
            "lo4_last": float(raw4l[sl[-1]]), "lo4_last_r": float(l_now),
            "lo4_prev": float(raw4l[sl[-2]]), "lo4_prev_r": float(l_prev),
            "t0": int(t0),
            pk + "_a": float(sign * raw_t[0][ia]), pk + "_a_r": float(sign * h1t[ia]),
            pk + "_b": float(sign * raw_t[0][ib]), pk + "_b_r": float(sign * h1t[ib]),
            pk + "_c": float(sign * raw_t[0][ic]), pk + "_c_r": float(sign * h1t[ic]),
            sk + "_a": float(sign * raw_t[1][ja]), sk + "_a_r": float(sign * l1t[ja]),
            sk + "_b": float(sign * raw_t[1][jb]), sk + "_b_r": float(sign * l1t[jb]),
            "close": float(raw1c[-1]), "close_r": float(cl1[-1]),
            "close_prev": float(raw1c[-2]), "close_prev_r": float(cl1[-2]),
            "touch_low_r": float(lo1[touch_i]), "touch_high_r": float(hi1[touch_i]),
            "touch_top_r": touch[1], "touch_bot_r": touch[2], "touch_time": int(t1[touch_i]),
            "atr": float(a), "base_r": float(sign * base), "stop": stop, "target": target,
        }
        if len(prior) > 0:
            snap["close_since_c_r"] = float(sign * prior.min())
        snap.update(flags)
        # [P1] 倉位比例取預設值 1，倉位由回測設定計算
        return Open(direction, stop=stop, target=target, indicators=snap)
