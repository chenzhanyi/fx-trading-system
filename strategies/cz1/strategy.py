"""CZ1：按 strategies/cz1/規則單.md 實現，規則編號見註釋。

結構：
- 模塊級純函數（結構點、均線方向、RSI 比值、反轉形態）只吃數組和取整函數，不碰 ctx，便於單獨測試。
- Strategy.on_bar 按規則單的順序調用它們。

緩存（只為速度，不改結果）：
- rmemo：取整的記憶表，鍵是原值，值是 ctx.round_price(原值)；同一輸入永遠同一輸出。
- h1：按「最近一根已收盤 H1 的收盤時刻」緩存只依賴 H1 的結果（D3 方向、D2 結構點）。
  同一個收盤時刻 ⟹ ctx.bars("H1", 同一根數) 交出的是同一批 K 線 ⟹ 重算結果逐值相同。
都放在實例屬性裡，只由已經交出的數據算出。
"""
from __future__ import annotations

from fx.backtest.strategy import Close, Open, round_to_digits
from fx.indicators import sma

DEFAULTS = {
    "ma_fast": 15, "ma_slow": 50, "dir_confirm": 3, "swing_lookback": 50, "h1_lookback": 120,
    "entry_rev_pips": 10, "div_rev_pips": 7, "stop_rev_pips": 30, "target_rev_pips": 30,
    "rr_base": 1.2, "rr_win": 1.0, "rr_loss": 1.5, "win_streak": 2, "loss_streak": 2,
    "shadow_mult": 2.0, "star_body_ratio": 0.3, "rev_confirm": 2,
    "rsi_n": 14, "rsi_warmup": 200, "rsi_digits": 4, "div_confirm": 1,
    "trend_ratio": 1.0, "counter_ratio": 0.3, "range_ratio": 0.3,
}
RANGES = {
    "ma_fast": (15, 15), "ma_slow": (50, 50), "dir_confirm": (3, 4), "swing_lookback": (50, 50),
    "h1_lookback": (50, 240), "entry_rev_pips": (10, 10), "div_rev_pips": (7, 7),
    "stop_rev_pips": (30, 30), "target_rev_pips": (30, 30),
    "rr_base": (1.2, 1.2), "rr_win": (1.0, 1.0), "rr_loss": (1.5, 1.5),
    "win_streak": (2, 2), "loss_streak": (2, 2), "shadow_mult": (2.0, 2.0), "star_body_ratio": (0.3, 0.3),
    "rev_confirm": (2, 3), "rsi_n": (14, 14), "rsi_warmup": (200, 200), "rsi_digits": (4, 4),
    "div_confirm": (1, 2), "trend_ratio": (1.0, 1.0), "counter_ratio": (0.3, 0.3), "range_ratio": (0.3, 0.3),
}

PIP = 0.0001            # 基本信息「點」：1 點 = 0.0001（config/symbols.yaml 的 pip_size）
PATTERN_BARS = 3        # X4/X5：形態用三根 M15（c3、c2、c1）；所需數據 M15 = rev_confirm + 3


# ── 純函數 ─────────────────────────────────────────────────────

def swing_points(hi_r, lo_r, thr_r, rnd):
    """[D2] 結構點。hi_r/lo_r：已取整的最高/最低價（從舊到新，0 起編號）；thr_r：已取整的 r × 點。

    返回按確認先後排列的 [(種類 'H'/'L', 根號, 取整後價格)]。
    """
    n = len(hi_r)
    out = []
    if n == 0:
        return out
    ch = cl = 0                       # [D2] 候選高、候選低初始取第 1 根
    state = 0                         # [D2] 0 未定，1 上行，-1 下行
    for i in range(1, n):
        if hi_r[i] > hi_r[ch]:        # [D2] 高於候選高（不含相等）就換
            ch = i
        if lo_r[i] < lo_r[cl]:        # [D2] 低於候選低（不含相等）就換
            cl = i
        if state != -1 and ch < i and rnd(hi_r[ch] - lo_r[i]) >= thr_r:      # [D2] 先判高點，含相等
            out.append(("H", ch, hi_r[ch]))
            state = -1
            ch = cl = i
        elif state != 1 and cl < i and rnd(hi_r[i] - lo_r[cl]) >= thr_r:    # [D2] 再判低點
            out.append(("L", cl, lo_r[cl]))
            state = 1
            ch = cl = i
    return out                        # [D2] 掃完仍未確認的候選不算


def ma_direction(close, fast_n, slow_n, confirm, rnd, prefix):
    """[D3] 均線方向：1 多頭、-1 空頭、0 沒有方向；連同快照返回。close 是中間價收盤（原值）。"""
    snap = {}
    if len(close) < slow_n + confirm - 1:           # [D3] 已收盤 K 線不足：沒有方向
        return 0, snap
    f, s = sma(close, fast_n), sma(close, slow_n)
    up = down = True
    for j in range(confirm):
        idx = len(close) - 1 - j
        c_r, f_r, s_r = rnd(close[idx]), rnd(f[idx]), rnd(s[idx])
        tag = "" if j == 0 else f"_prev{j}"
        snap.update({f"{prefix}_close{tag}": float(close[idx]), f"{prefix}_close{tag}_r": c_r,
                     f"{prefix}_fast{tag}": float(f[idx]), f"{prefix}_fast{tag}_r": f_r,
                     f"{prefix}_slow{tag}": float(s[idx]), f"{prefix}_slow{tag}_r": s_r})
        up = up and c_r > f_r and c_r > s_r                 # [D3] 多頭：每根收盤高於快、慢線
        down = down and c_r < f_r and c_r < s_r             # [D3] 空頭：每根收盤低於快、慢線
    lf, ls = snap[f"{prefix}_fast_r"], snap[f"{prefix}_slow_r"]
    if up and lf > ls:                                      # [D3] 最後一根快線高於慢線
        return 1, snap
    if down and lf < ls:                                    # [D3] 最後一根快線低於慢線
        return -1, snap
    return 0, snap


def rsi_q(close, n):
    """[X7] Wilder RSI 的比值 Q = 平均漲幅 ÷（平均漲幅 + 平均跌幅），逐根；算不出來的位置為 None。

    窗口第 1 根（下標 0）沒有差值；第一個平均是下標 1..n 這 n 個差的簡單平均，落在下標 n。
    """
    m = len(close)
    q = [None] * m
    if m < n + 1:
        return q
    gains = [0.0] * m
    losses = [0.0] * m
    for j in range(1, m):
        d = float(close[j]) - float(close[j - 1])
        gains[j] = d if d > 0 else 0.0                       # [X7] 漲幅，負數記 0
        losses[j] = -d if d < 0 else 0.0                     # [X7] 跌幅取絕對值，正數記 0
    ag = sum(gains[1:n + 1]) / n                             # [X7] 第一個平均：前 rsi_n 個差的簡單平均
    al = sum(losses[1:n + 1]) / n
    q[n] = qratio(ag, al)
    for j in range(n + 1, m):
        ag = (ag * (n - 1) + gains[j]) / n                   # [X7] Wilder 平滑
        al = (al * (n - 1) + losses[j]) / n
        q[j] = qratio(ag, al)
    return q


def qratio(ag, al):
    if ag == 0 and al == 0:                                  # [X7] 都為 0 時 Q 記為 1
        return 1.0
    return ag / (ag + al)


def candle_parts(o, h, l, c, rnd):
    """[X4] 實體、上影線、下影線（輸入已取整；差值再取整）。"""
    return rnd(abs(c - o)), rnd(h - max(o, c)), rnd(min(o, c) - l)


def reversal_patterns(c3, c2, c1, bearish, shadow_mult, star_ratio, rnd):
    """[X4] c3/c2/c1 = (開, 高, 低, 收)，都已取整。返回 (成立的形態名列表, 明細)。

    bearish=True 看「看跌形態」（多單用），False 看「看漲形態」（空單用）。
    由價格算出的值（實體、影線、倍數 × 實體、(開 + 收) ÷ 2）比較前都取整（基本信息「取整」）。
    """
    o3, _, _, k3 = c3
    o2, _, _, k2 = c2
    o1, h1, l1, k1 = c1
    b3, _, _ = candle_parts(*c3, rnd)
    b2, _, _ = candle_parts(*c2, rnd)
    b1, up1, lo1 = candle_parts(*c1, rnd)
    shadow_need = rnd(shadow_mult * b1)
    star_need = rnd(star_ratio * b3)
    mid3 = rnd((o3 + k3) / 2)
    info = {"c1_body_r": b1, "c1_upper_r": up1, "c1_lower_r": lo1, "c2_body_r": b2, "c3_body_r": b3,
            "shadow_need_r": shadow_need, "star_need_r": star_need, "c3_mid_r": mid3}
    names = []
    if bearish:
        if k2 > o2 and k1 < o1 and k1 < o2 and o1 > k2:                     # [X4] 看跌吞沒
            names.append("看跌吞沒")
        if b1 > 0 and up1 >= shadow_need and lo1 <= b1:                     # [X4] 流星
            names.append("流星")
        if k3 > o3 and b2 < star_need and k1 < o1 and k1 < mid3:            # [X4] 黃昏之星
            names.append("黃昏之星")
    else:
        if k2 < o2 and k1 > o1 and k1 > o2 and o1 < k2:                     # [X4] 看漲吞沒
            names.append("看漲吞沒")
        if b1 > 0 and lo1 >= shadow_need and up1 <= b1:                     # [X4] 錘子
            names.append("錘子")
        if k3 < o3 and b2 < star_need and k1 > o1 and k1 > mid3:            # [X4] 早晨之星
            names.append("早晨之星")
    return names, info


def streaks(results):
    """[F7] 從最近一筆往回數：返回 (連勝筆數, 連敗筆數)。"""
    if not results:
        return 0, 0
    last_win = results[-1] > 0
    n = 0
    for r in reversed(results):
        if (r > 0) != last_win or r == 0:
            break
        n += 1
    return (n, 0) if last_win else (0, n)


def mid(df, field):
    """中間價：（買價 + 賣價）÷ 2（基本信息「價格口徑」）。"""
    return (df[f"bid_{field}"].to_numpy(float) + df[f"ask_{field}"].to_numpy(float)) / 2


def iso(t):
    return t.isoformat()


# ── 策略 ───────────────────────────────────────────────────────

class Strategy:
    title = "CZ1"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"cz1 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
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
        # 所需數據（規則單「所需數據」表）
        self.n_m5 = p["swing_lookback"] + p["rsi_warmup"]
        self.n_m15 = p["rev_confirm"] + PATTERN_BARS
        self.n_h1 = max(p["ma_slow"] + p["dir_confirm"] - 1, p["h1_lookback"])
        self.n_h4 = p["ma_slow"] + p["dir_confirm"] - 1
        # [F8] 權益記錄：E 與每筆結果
        self.eq_mark = None
        self.results = []
        # [X8] 背離確認計數（按開倉成交時刻區分每一筆持倉）
        self.hold_key = None
        self.div_count = 0
        # 緩存
        self.rmemo = {}
        self.h1_key = None
        self.h1_dir = 0
        self.h1_snap = {}
        self.h1_arr = None
        self.h1_swings = {}

    # 取整（記憶表）
    def rnd_fn(self, ctx):
        memo = self.rmemo

        def rnd(x):
            x = float(x)
            v = memo.get(x)
            if v is None:
                v = ctx.round_price(x)
                memo[x] = v
            return v
        return rnd

    def on_bar(self, ctx):
        p = self.params
        rnd = self.rnd_fn(ctx)
        pos = ctx.position

        if pos is None:                                              # [F8] 只在空倉時記
            if self.eq_mark is not None and ctx.equity != self.eq_mark:
                self.results.append(ctx.equity - self.eq_mark)       # [F8] 一筆結果 = 權益 − E
            self.eq_mark = ctx.equity                                # [F8] E 設為當前權益
            return self.entry(ctx, rnd)
        return self.exits(ctx, rnd, pos)                             # [F1] 持倉中只判出場

    # ── H1（按最近一根已收盤 H1 的收盤時刻緩存）──────────────────
    def h1_state(self, ctx, rnd):
        b = ctx.bars("H1", self.n_h1)
        if len(b) == 0:
            return b, 0
        key = b["close_time"].iloc[-1]
        if key != self.h1_key:
            p = self.params
            self.h1_key = key
            self.h1_dir, self.h1_snap = ma_direction(mid(b, "close"), p["ma_fast"], p["ma_slow"],   # [E2] [D3]
                                                     p["dir_confirm"], rnd, "h1")
            self.h1_arr = None
            self.h1_swings = {}
        return b, self.h1_dir

    def h1_points(self, b, r, rnd):
        """[D1] [D2] H1 最近 h1_lookback 根上的結構點（門檻 r 點），按 r 緩存在同一根 H1 內。"""
        if self.h1_arr is None:
            w = b.iloc[-self.params["h1_lookback"]:]                    # [D1] H1 只看最近 h1_lookback 根
            hi, lo = mid(w, "high"), mid(w, "low")
            self.h1_arr = (hi, lo, [rnd(x) for x in hi], [rnd(x) for x in lo], list(w["open_time"]))
        if r not in self.h1_swings:
            _, _, hi_r, lo_r, _ = self.h1_arr
            self.h1_swings[r] = swing_points(hi_r, lo_r, rnd(r * PIP), rnd)
        return self.h1_swings[r]

    # ── 入場 ──────────────────────────────────────────────────────
    def entry(self, ctx, rnd):
        p = self.params
        h1, d = self.h1_state(ctx, rnd)
        if d == 0:                                                   # [E2] H1 沒有方向不開倉
            return None
        m5 = ctx.bars("M5", self.n_m5)
        if len(m5) < self.n_m5:                                      # [F1] 數據不足不開倉
            return None

        # [E5] 最近 swing_lookback 根 M5 上的趨勢線
        w = m5.iloc[-p["swing_lookback"]:]                           # [D1] M5 只看最近 swing_lookback 根
        hi, lo, cl = mid(w, "high"), mid(w, "low"), mid(w, "close")
        hi_r, lo_r = [rnd(x) for x in hi], [rnd(x) for x in lo]
        pts = swing_points(hi_r, lo_r, rnd(p["entry_rev_pips"] * PIP), rnd)    # [E5] [D2]
        want = "H" if d > 0 else "L"                                 # [E1] H1 多只等做多，空只等做空
        sel = [x for x in pts if x[0] == want]
        if len(sel) < 2:                                             # [E5] 結構點不足兩個
            return None
        (_, a, pa), (_, bb, pb) = sel[-2], sel[-1]
        if d > 0 and not pa > pb:                                    # [E3] [E5] 遞降高點
            return None
        if d < 0 and not pa < pb:                                    # [E4] [E5] 遞升低點
            return None
        k = len(w) - 1
        slope = (pb - pa) / (bb - a)
        line, line_prev = pb + slope * (k - bb), pb + slope * (k - 1 - bb)      # [E5] L(k)、L(k−1)
        line_r, line_prev_r = rnd(line), rnd(line_prev)
        c_r, cp_r = rnd(cl[k]), rnd(cl[k - 1])
        if d > 0:
            trig = c_r > line_r and cp_r <= line_prev_r              # [E3] [E5] 向上突破
        else:
            trig = c_r < line_r and cp_r >= line_prev_r              # [E4] [E5] 向下突破
        if not trig:
            return None

        # [F1] 其餘週期的數據是否足夠
        if len(h1) < self.n_h1:
            return None
        if len(ctx.bars("M15", self.n_m15)) < self.n_m15:
            return None
        h4 = ctx.bars("H4", self.n_h4)
        if len(h4) < self.n_h4:
            return None

        ref, ref_r = float(cl[k]), c_r                               # [D4] 參考價 = 信號 K 線中間價收盤
        snap = dict(self.h1_snap)
        snap.update({
            "h1_dir": d, "h1_time": iso(h1["open_time"].iloc[-1]),
            "close": float(cl[k]), "close_r": c_r, "close_prev": float(cl[k - 1]), "close_prev_r": cp_r,
            "line": float(line), "line_r": line_r, "line_prev": float(line_prev), "line_prev_r": line_prev_r,
            "tl_a_pos": a + 1, "tl_a_time": iso(w["open_time"].iloc[a]),
            "tl_a": float(hi[a] if d > 0 else lo[a]), "tl_a_r": pa,
            "tl_b_pos": bb + 1, "tl_b_time": iso(w["open_time"].iloc[bb]),
            "tl_b": float(hi[bb] if d > 0 else lo[bb]), "tl_b_r": pb,
            "ref": ref, "ref_r": ref_r,
        })

        stop_pts = self.h1_points(h1, p["stop_rev_pips"], rnd)       # [S1] [S2]
        hi1, lo1, _, _, t1 = self.h1_arr
        if d > 0:   # [S2] 低於參考價的結構低點中最低的；同價取較晚
            cand = [(x[2], x[1]) for x in stop_pts if x[0] == "L" and x[2] < ref_r]
            pick = min(cand, key=lambda z: (z[0], -z[1])) if cand else None
        else:       # [S2] 高於參考價的結構高點中最高的；同價取較晚
            cand = [(x[2], x[1]) for x in stop_pts if x[0] == "H" and x[2] > ref_r]
            pick = max(cand, key=lambda z: (z[0], z[1])) if cand else None
        if pick is None:                                             # [S3] 找不到止損結構點不開倉
            return None
        s_r, s_i = pick
        stop = float(lo1[s_i] if d > 0 else hi1[s_i])                # [S2] 止損價 = 那根 H1 中間價最低/最高的原值
        snap.update({"stop_point": stop, "stop_point_r": s_r, "stop_point_time": iso(t1[s_i])})

        tgt_pts = self.h1_points(h1, p["target_rev_pips"], rnd)      # [F2] [F3]
        if d > 0:   # [F3] 高於參考價的結構高點中最高的；同價取較晚
            cand = [(x[2], x[1]) for x in tgt_pts if x[0] == "H" and x[2] > ref_r]
            pick = max(cand, key=lambda z: (z[0], z[1])) if cand else None
        else:       # [F3] 低於參考價的結構低點中最低的；同價取較晚
            cand = [(x[2], x[1]) for x in tgt_pts if x[0] == "L" and x[2] < ref_r]
            pick = min(cand, key=lambda z: (z[0], -z[1])) if cand else None
        if pick is None:                                             # [F3] 找不到止盈參考不開倉
            return None
        t_r, t_i = pick
        snap.update({"target_ref": float(hi1[t_i] if d > 0 else lo1[t_i]), "target_ref_r": t_r,
                     "target_ref_time": iso(t1[t_i])})

        # [F5] [F6] [F7] 門檻隨連勝連敗浮動
        wins, losses = streaks(self.results)
        if losses >= p["loss_streak"]:
            need_rr = p["rr_loss"]
        elif wins >= p["win_streak"]:
            need_rr = p["rr_win"]
        else:
            need_rr = p["rr_base"]
        # [F4] 距離與比較（兩邊取整後比較，含相等）
        if d > 0:
            tp_dist, sl_dist = rnd(t_r - ref_r), rnd(ref_r - s_r)
        else:
            tp_dist, sl_dist = rnd(ref_r - t_r), rnd(s_r - ref_r)
        need_r = rnd(need_rr * sl_dist)
        snap.update({"tp_dist_r": tp_dist, "sl_dist_r": sl_dist, "rr_need_dist_r": need_r,
                     "rr": tp_dist / sl_dist, "rr_threshold": need_rr,
                     "win_streak_n": wins, "loss_streak_n": losses, "n_results": len(self.results)})
        if not tp_dist >= need_r:                                    # [F2] [F4] 盈虧比不夠不開倉
            return None

        # [P2] [P3] 倉位比例按 H4 與 H1 的方向關係
        d4, s4 = ma_direction(mid(h4, "close"), p["ma_fast"], p["ma_slow"], p["dir_confirm"], rnd, "h4")
        if d4 == 0:
            sf = p["range_ratio"]
        elif d4 == d:
            sf = p["trend_ratio"]
        else:
            sf = p["counter_ratio"]
        snap.update(s4)
        snap.update({"h4_dir": d4, "h4_time": iso(h4["open_time"].iloc[-1]), "size_factor": sf})
        # [P1] 基礎倉位由回測設定；[X1] 不設止盈；[S4] 開倉後止損不移動（本策略從不發改單）
        return Open("long" if d > 0 else "short", stop=stop, target=None, indicators=snap, size_factor=sf)

    # ── 出場 ──────────────────────────────────────────────────────
    def exits(self, ctx, rnd, pos):
        p = self.params
        long_ = pos.direction == "long"
        if pos.entry_time != self.hold_key:                          # [X8] 新的一筆持倉：計數從 0 起
            self.hold_key = pos.entry_time
            self.div_count = 0

        # [X6] [X7] 背離
        div_ok, dsnap = self.divergence(ctx, rnd, pos, long_)
        self.div_count = self.div_count + 1 if div_ok else 0         # [X8] 成立加 1，不成立歸 0
        div_exit = self.div_count >= p["div_confirm"] + 1            # [X8]

        # [X2] [X4] [X5] 反轉形態
        rev_names, rsnap = self.reversal(ctx, rnd, pos, long_)

        if not rev_names and not div_exit:
            return None                                              # [S4] 不改止損；[X1] 其餘交給止損
        reasons = []
        snap = {"div_count": self.div_count, "entry_time": iso(pos.entry_time)}
        if rev_names:
            reasons.append("反轉形態：" + "、".join(rev_names))
            snap.update(rsnap)
        if div_exit:
            reasons.append("RSI 背離")
            snap.update(dsnap)
        return Close("；".join(reasons), indicators=snap)            # [X3] [X8] 同次只發一條平倉

    def divergence(self, ctx, rnd, pos, long_):
        """[X7] 本次判定背離是否成立。"""
        p = self.params
        m5 = ctx.bars("M5", self.n_m5)
        if len(m5) < self.n_m5:
            return False, {}
        cl = mid(m5, "close")
        q = rsi_q(cl, p["rsi_n"])                                    # [X7] 在整個窗口上算
        off = len(m5) - p["swing_lookback"]
        w = m5.iloc[off:]
        hi, lo = mid(w, "high"), mid(w, "low")
        pts = swing_points([rnd(x) for x in hi], [rnd(x) for x in lo],
                           rnd(p["div_rev_pips"] * PIP), rnd)        # [X7] [D2] 最後 swing_lookback 根
        sel = [x for x in pts if x[0] == ("H" if long_ else "L")]
        if len(sel) < 2:                                             # [X7] 結構點不足兩個
            return False, {}
        (_, a, pa), (_, b, pb) = sel[-2], sel[-1]
        qa, qb = q[off + a], q[off + b]
        if qa is None or qb is None:                                 # [X7] RSI 還算不出來
            return False, {}
        qa_r, qb_r = round_to_digits(qa, p["rsi_digits"]), round_to_digits(qb, p["rsi_digits"])
        b_close = w["close_time"].iloc[b]
        if long_:   # [X7] 頂背離：價創高、Q 走低
            ok = pb > pa and qb_r < qa_r and b_close > pos.entry_time
        else:       # [X7] 底背離：價創低、Q 走高
            ok = pb < pa and qb_r > qa_r and b_close > pos.entry_time
        snap = {"div_a_time": iso(w["open_time"].iloc[a]), "div_a": float(hi[a] if long_ else lo[a]),
                "div_a_r": pa, "div_b_time": iso(w["open_time"].iloc[b]),
                "div_b": float(hi[b] if long_ else lo[b]), "div_b_r": pb,
                "div_b_close_time": iso(b_close),
                "q_a": float(qa), "q_a_r": qa_r, "q_b": float(qb), "q_b_r": qb_r}
        return ok, snap

    def reversal(self, ctx, rnd, pos, long_):
        """[X5] 形態 + 開倉後完成 + 確認根逐根收得更不利。"""
        p = self.params
        m15 = ctx.bars("M15", self.n_m15)
        if len(m15) < self.n_m15:
            return [], {}
        o, h, l, c = (mid(m15, f) for f in ("open", "high", "low", "close"))
        bars = [(rnd(o[j]), rnd(h[j]), rnd(l[j]), rnd(c[j])) for j in range(len(m15))]
        c3, c2, c1 = bars[0], bars[1], bars[2]                      # [X5] 最舊三根作 c3、c2、c1
        names, info = reversal_patterns(c3, c2, c1, long_, p["shadow_mult"], p["star_body_ratio"], rnd)
        if not names:
            return [], {}
        c1_close = m15["close_time"].iloc[PATTERN_BARS - 1]
        if not c1_close > pos.entry_time:                            # [X5] c1 收盤晚於開倉成交（相等不算）
            return [], {}
        prev = c1[-1]
        for j in range(PATTERN_BARS, len(bars)):                    # [X5] 確認根
            cur = bars[j][-1]
            if long_ and not cur < prev:
                return [], {}
            if not long_ and not cur > prev:
                return [], {}
            prev = cur
        snap = {"pattern": "、".join(names), "c1_close_time": iso(c1_close)}
        snap.update(info)
        labels = ["c3", "c2", "c1"] + [f"conf{j - PATTERN_BARS + 1}" for j in range(PATTERN_BARS, len(bars))]
        for j, name in enumerate(labels):
            snap[f"{name}_time"] = iso(m15["open_time"].iloc[j])
            for f, raw, rv in zip(("open", "high", "low", "close"), (o[j], h[j], l[j], c[j]), bars[j]):
                snap[f"{name}_{f}"] = float(raw)
                snap[f"{name}_{f}_r"] = rv
        return names, snap
