"""M15 流動性清掃訂單塊 + M1 IFVG 反轉入場：按 strategies/yt_1azedmtvsju_63c0_i01/規則單.md 實現，規則編號見註釋。

速度說明：M15 設定（清掃 → 結構破壞 → 訂單塊）只在新的 M15 收盤時增量推進；
M1 數據只在存在未失效的 M15 設定時才取，並用自己的緩衝區逐根增量維護。
"""
from __future__ import annotations

import math

from fx.backtest.strategy import Open

DEFAULTS = {"swing_n": 2, "liq_lookback": 40, "bos_window": 8, "setup_ttl": 16, "fvg_lookback": 30,
            "m1_swing_n": 2, "m1_swing_lookback": 60, "sl_buffer": 2, "rr": 2.5}
RANGES = {"swing_n": (1, 5), "liq_lookback": (20, 96), "bos_window": (2, 16), "setup_ttl": (4, 32),
          "fvg_lookback": (10, 60), "m1_swing_n": (1, 5), "m1_swing_lookback": (20, 120),
          "sl_buffer": (0, 5), "rr": (2.5, 3)}
INT_PARAMS = ("swing_n", "liq_lookback", "bos_window", "setup_ttl", "fvg_lookback", "m1_swing_n",
              "m1_swing_lookback")
POINT = 0.0001          # 基本信息：點

TF_M1 = "M1"
TF_M15 = "M15"


def new_m1_buffer() -> dict:
    return {"ot": [], "ct": [], "hi": [], "lo": [], "cl": [], "hi_raw": [], "lo_raw": [], "cl_raw": [],
            "bid_cl": [], "ask_cl": []}


class Strategy:
    title = "M15 流動性清掃訂單塊 + M1 IFVG 反轉入場"

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_1azedmtvsju_63c0_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, (lo, hi) in RANGES.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{name} 必須是數字，收到 {v!r}")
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

        # 所需數據（規則單「所需數據」表）
        self.m15_cap = p["liq_lookback"] + 2 * p["swing_n"] + p["bos_window"] + p["setup_ttl"] + 2
        self.m1_cap = p["fvg_lookback"] + p["m1_swing_lookback"] + 2 * p["m1_swing_n"] + 2 + 1

        # M15 增量狀態
        self.m15 = {"op": [], "hi": [], "lo": [], "cl": [], "hi_raw": [], "lo_raw": [], "ct": []}
        self.m15_base = 0                 # m15 緩衝區第 0 根的絕對序號
        self.m15_last_close = None        # 最後處理的 M15 收盤時刻
        self.m15_step = None              # M15 相鄰收盤時刻的最小間隔（由已見數據得出）
        self.m15_next_check = None        # 此時刻之前不必再取 M15
        self.swing_highs = []             # (絕對序號, 取整後最高價)，已確認的 M15 擺動高點
        self.swing_lows = []
        self.pending = []                 # 已有清掃 K 線 S、等待結構破壞的候選
        self.setups = []                  # 尚未失效的設定（已有 B）

        # M1 緩衝區（只在有設定時維護）
        self.m1 = new_m1_buffer()

    # ------------------------------------------------------------------ M15
    def update_m15(self, ctx):
        if self.m15_last_close is None:
            b = ctx.bars(TF_M15, self.m15_cap)
        elif self.m15_next_check is not None and ctx.now < self.m15_next_check:
            return
        else:
            b = ctx.bars(TF_M15, 2)
        if len(b) == 0:
            return
        cts = b["close_time"].tolist()
        mid_o = ((b["bid_open"] + b["ask_open"]) / 2).to_numpy().tolist()
        mid_h = ((b["bid_high"] + b["ask_high"]) / 2).to_numpy().tolist()
        mid_l = ((b["bid_low"] + b["ask_low"]) / 2).to_numpy().tolist()
        mid_c = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy().tolist()
        for i in range(len(cts)):
            if self.m15_last_close is not None and cts[i] <= self.m15_last_close:
                continue
            if self.m15_last_close is not None:
                gap = cts[i] - self.m15_last_close
                if self.m15_step is None or gap < self.m15_step:
                    self.m15_step = gap
            self.m15_last_close = cts[i]
            self.feed_m15(ctx, mid_o[i], mid_h[i], mid_l[i], mid_c[i], cts[i])
        if self.m15_last_close is not None and self.m15_step is not None:
            self.m15_next_check = self.m15_last_close + self.m15_step

    def feed_m15(self, ctx, o, h, l, c, ct):
        """處理一根新收盤的 M15。價格一律中間價；比較用取整後的值 [D1]。"""
        r = ctx.round_price                 # [D1] 價格用中間價，比較前按 round_price 取整
        m = self.m15
        m["op"].append(r(o))
        m["hi"].append(r(h))
        m["lo"].append(r(l))
        m["cl"].append(r(c))
        m["hi_raw"].append(h)
        m["lo_raw"].append(l)
        m["ct"].append(ct)
        j = self.m15_base + len(m["hi"]) - 1
        self.update_setups(j)
        self.detect_sweep(j)
        self.resolve_pending(j)
        self.confirm_swings(j)
        if len(m["hi"]) > 2 * self.m15_cap:
            drop = len(m["hi"]) - self.m15_cap
            for key in m:
                del m[key][:drop]
            self.m15_base += drop

    def confirm_swings(self, j):
        """[D2] 第 j 根收盤後，確認第 j - swing_n 根是否為 M15 擺動高/低點。"""
        sn = self.params["swing_n"]
        m = self.m15
        k = j - sn
        kl = k - self.m15_base
        if kl - sn >= 0:                                 # [D2] 左右各 swing_n 根，右側都已收盤才確認
            hi, lo = m["hi"], m["lo"]
            if hi[kl] > max(hi[kl - sn:kl]) and hi[kl] > max(hi[kl + 1:kl + sn + 1]):
                self.swing_highs.append((k, hi[kl]))
            if lo[kl] < min(lo[kl - sn:kl]) and lo[kl] < min(lo[kl + 1:kl + sn + 1]):
                self.swing_lows.append((k, lo[kl]))
        earliest = j + 1 - self.params["liq_lookback"]
        while self.swing_highs and self.swing_highs[0][0] < earliest:
            del self.swing_highs[0]
        while self.swing_lows and self.swing_lows[0][0] < earliest:
            del self.swing_lows[0]

    def detect_sweep(self, j):
        """[D3][D4] 第 j 根作為清掃 K 線 S：找被掃擺動點與結構擺動點。確認用的擺動點都在 S 之前已確認。"""
        p = self.params
        m = self.m15
        base = self.m15_base
        sl = j - base
        hi, lo = m["hi"], m["lo"]
        # [D3] 做空設定：被掃高點 H
        for k, v in reversed(self.swing_highs):
            if j - k > p["liq_lookback"]:
                break
            between = hi[k - base + 1:sl]
            if (not between or max(between) <= v) and hi[sl] > v:
                # 結構低點 L：最近一個已確認 M15 擺動低點
                if self.swing_lows and j - self.swing_lows[-1][0] <= p["liq_lookback"]:
                    self.pending.append({"side": "short", "S": j, "h": k, "level": self.swing_lows[-1][1]})
                break
        # [D4] 做多設定：被掃低點
        for k, v in reversed(self.swing_lows):
            if j - k > p["liq_lookback"]:
                break
            between = lo[k - base + 1:sl]
            if (not between or min(between) >= v) and lo[sl] < v:
                if self.swing_highs and j - self.swing_highs[-1][0] <= p["liq_lookback"]:
                    self.pending.append({"side": "long", "S": j, "h": k, "level": self.swing_highs[-1][1]})
                break

    def resolve_pending(self, j):
        """[D3][D4] 破壞 K 線 B：從 S 起到 S 之後第 bos_window 根（含）內，第一根收盤越過結構點的 M15。"""
        cl = self.m15["cl"][j - self.m15_base]
        keep = []
        for pend in self.pending:
            broke = cl < pend["level"] if pend["side"] == "short" else cl > pend["level"]
            if broke:
                self.make_setup(pend, j)
            elif j < pend["S"] + self.params["bos_window"]:
                keep.append(pend)
        self.pending = keep

    def make_setup(self, pend, j):
        """[D3][D4] 由 S、B 找 P，再向前找訂單塊 OB。"""
        m = self.m15
        base = self.m15_base
        hi, lo, op, cl = m["hi"], m["lo"], m["op"], m["cl"]
        s_loc, b_loc, h_loc = pend["S"] - base, j - base, pend["h"] - base
        best = s_loc
        ob = None
        if pend["side"] == "short":
            for i in range(s_loc + 1, b_loc + 1):
                if hi[i] > hi[best]:                     # 並列取最早
                    best = i
            for i in range(best, h_loc - 1, -1):
                if cl[i] > op[i]:                        # 陽線
                    ob = i
                    break
        else:
            for i in range(s_loc + 1, b_loc + 1):
                if lo[i] < lo[best]:
                    best = i
            for i in range(best, h_loc - 1, -1):
                if cl[i] < op[i]:                        # 陰線
                    ob = i
                    break
        if ob is None:
            return
        self.setups.append({"side": pend["side"], "S": pend["S"], "B": j, "b_close": m["ct"][b_loc],
                            "ob_hi": hi[ob], "ob_lo": lo[ob], "ob_hi_raw": m["hi_raw"][ob],
                            "ob_lo_raw": m["lo_raw"][ob], "level": pend["level"]})

    def update_setups(self, j):
        """[D5] 設定存續：(1) B 之後不超過 setup_ttl 根；(2) B 之後沒有收盤越過訂單塊遠端。"""
        cl = self.m15["cl"][j - self.m15_base]
        alive = []
        for s in self.setups:
            if j - s["B"] > self.params["setup_ttl"]:
                continue
            if s["side"] == "short" and cl > s["ob_hi"]:
                continue
            if s["side"] == "long" and cl < s["ob_lo"]:
                continue
            alive.append(s)
        self.setups = alive

    # ------------------------------------------------------------------ M1
    def fill_m1(self, ctx, b, first):
        r = ctx.round_price
        m = self.m1
        ots = b["open_time"].tolist()
        cts = b["close_time"].tolist()
        bid_h = b["bid_high"].to_numpy().tolist()
        ask_h = b["ask_high"].to_numpy().tolist()
        bid_l = b["bid_low"].to_numpy().tolist()
        ask_l = b["ask_low"].to_numpy().tolist()
        bid_c = b["bid_close"].to_numpy().tolist()
        ask_c = b["ask_close"].to_numpy().tolist()
        for i in range(first, len(cts)):                 # [D1] M1 同樣用中間價並取整
            h = (bid_h[i] + ask_h[i]) / 2
            l = (bid_l[i] + ask_l[i]) / 2
            c = (bid_c[i] + ask_c[i]) / 2
            m["ot"].append(ots[i])
            m["ct"].append(cts[i])
            m["hi"].append(r(h))
            m["lo"].append(r(l))
            m["cl"].append(r(c))
            m["hi_raw"].append(h)
            m["lo_raw"].append(l)
            m["cl_raw"].append(c)
            m["bid_cl"].append(bid_c[i])
            m["ask_cl"].append(ask_c[i])
        if len(m["ct"]) > self.m1_cap:
            drop = len(m["ct"]) - self.m1_cap
            for key in m:
                del m[key][:drop]

    def sync_m1(self, ctx):
        """讓 M1 緩衝區的最後一根就是剛收盤的 T；不連續時整段重建。回傳數據是否足夠。"""
        m = self.m1
        if m["ct"]:
            b = ctx.bars(TF_M1, 2)
            cts = b["close_time"].tolist()
            if len(cts) == 2 and cts[0] == m["ct"][-1]:
                self.fill_m1(ctx, b, 1)
                return len(m["ct"]) >= self.m1_cap
            if len(cts) >= 1 and cts[-1] == m["ct"][-1]:
                return len(m["ct"]) >= self.m1_cap
        b = ctx.bars(TF_M1, self.m1_cap)
        self.m1 = new_m1_buffer()
        self.fill_m1(ctx, b, 0)
        return len(self.m1["ct"]) >= self.m1_cap

    def find_trigger(self, setup, side):
        """[E2]（做多）/[E4]（做空）：在 M1 緩衝區上找 T 的 IFVG 觸發，回傳 FVG 資訊或 None。[D6]"""
        m = self.m1
        hi, lo, cl = m["hi"], m["lo"], m["cl"]
        t = len(cl) - 1
        first = max(t - self.params["fvg_lookback"], 2)
        for c in range(t - 1, first - 1, -1):               # c 最晚者優先
            a = c - 2
            if m["ot"][a] < setup["b_close"]:               # a 的開盤不早於 B 的收盤；更早的 a 更不行
                break
            if side == "long":                              # [D6] 三根 M1 缺口
                # 看跌 FVG：c 的最高價低於 a 的最低價
                if not hi[c] < lo[a]:
                    continue
                upper, lower = lo[a], hi[c]
                upper_raw, lower_raw = m["lo_raw"][a], m["hi_raw"][c]
                if not (upper >= setup["ob_lo"] and lower <= setup["ob_hi"]):     # 與 OB 重疊
                    continue
                if not cl[t] > upper:                                              # T 收盤高於缺口上沿
                    continue
                between = cl[c + 1:t]
                if between and max(between) > upper:                               # T 是第一根突破者
                    continue
                between_ext = max(between) if between else None
                between_raw = m["cl_raw"][c + 1 + between.index(between_ext)] if between else None
            else:
                # 看漲 FVG：c 的最低價高於 a 的最高價
                if not lo[c] > hi[a]:
                    continue
                lower, upper = hi[a], lo[c]
                lower_raw, upper_raw = m["hi_raw"][a], m["lo_raw"][c]
                if not (lower <= setup["ob_hi"] and upper >= setup["ob_lo"]):
                    continue
                if not cl[t] < lower:                                              # T 收盤低於缺口下沿
                    continue
                between = cl[c + 1:t]
                if between and min(between) < lower:
                    continue
                between_ext = min(between) if between else None
                between_raw = m["cl_raw"][c + 1 + between.index(between_ext)] if between else None
            return {"c": c, "a": a, "upper": upper, "lower": lower, "upper_raw": upper_raw,
                    "lower_raw": lower_raw, "between": between_ext, "between_raw": between_raw}
        return None

    def find_stop_swing(self, side):
        """[S2][D7] T 之前、距 T 不超過 m1_swing_lookback 根內，已確認且越過 T 收盤的最近 M1 擺動點。"""
        m = self.m1
        hi, lo, cl = m["hi"], m["lo"], m["cl"]
        t = len(cl) - 1
        sn = self.params["m1_swing_n"]
        for k in range(t - sn, t - self.params["m1_swing_lookback"] - 1, -1):
            if k - sn < 0:
                break
            if side == "short":                         # [D7] M1 擺動點：左右各 m1_swing_n 根
                v = hi[k]
                if v > cl[t] and v > max(hi[k - sn:k]) and v > max(hi[k + 1:k + sn + 1]):
                    return k
            else:
                v = lo[k]
                if v < cl[t] and v < min(lo[k - sn:k]) and v < min(lo[k + 1:k + sn + 1]):
                    return k
        return None

    # ------------------------------------------------------------------ 判定
    def on_bar(self, ctx):
        p = self.params
        self.update_m15(ctx)
        # [E5] 已有持倉時不開新倉；[S3] 開倉後止損不移動、[X2] 沒有其他出場規則，所以持倉中什麼都不發
        if ctx.position is not None:
            return None
        if not self.setups:
            return None

        # [D5] (3) 自 B 的收盤時刻起沒有開過倉；同方向多個有效設定取 B 最晚者，B 相同取 S 最晚者
        trades = ctx.closed_trades
        last_entry = trades[-1].entry_time if trades else None
        chosen = {}
        for s in self.setups:
            if last_entry is not None and last_entry >= s["b_close"]:
                continue
            cur = chosen.get(s["side"])
            if cur is None or (s["B"], s["S"]) > (cur["B"], cur["S"]):
                chosen[s["side"]] = s
        if not chosen:
            return None

        if not self.sync_m1(ctx):
            return None

        trig = {}
        for side, setup in chosen.items():            # [E1] 做多設定 / [E3] 做空設定 已由 chosen 給出
            fvg = self.find_trigger(setup, side)      # [E2] 做多觸發 / [E4] 做空觸發
            if fvg is not None:
                trig[side] = (setup, fvg)
        if len(trig) != 1:                            # [E5] 沒有觸發；或多空同時觸發時不開倉
            return None
        side = next(iter(trig))
        setup, fvg = trig[side]

        m = self.m1
        t = len(m["cl"]) - 1
        k = self.find_stop_swing(side)                # [S1][S2]
        if k is None:                                 # [S2] 找不到擺動點不開倉
            return None
        buffer = p["sl_buffer"] * POINT
        if side == "short":
            swing_raw, swing_r = m["hi_raw"][k], m["hi"][k]
            stop = swing_raw + buffer                 # [S2] 止損價不取整
            ref = m["bid_cl"][t]                      # [X1] 做空參考入場價：買價收盤
            risk = stop - ref
            if risk <= 0:                             # [S2] 止損須在虧損一側
                return None
            target = ref - p["rr"] * risk             # [X1]
        else:
            swing_raw, swing_r = m["lo_raw"][k], m["lo"][k]
            stop = swing_raw - buffer
            ref = m["ask_cl"][t]                      # [X1] 做多參考入場價：賣價收盤
            risk = ref - stop
            if risk <= 0:
                return None
            target = ref + p["rr"] * risk

        # 核對快照：只記錄，不參與判斷
        snap = {
            "close": m["cl_raw"][t], "close_r": m["cl"][t],
            "close_prev": m["cl_raw"][t - 1], "close_prev_r": m["cl"][t - 1],
            "fvg_upper": fvg["upper_raw"], "fvg_upper_r": fvg["upper"],
            "fvg_lower": fvg["lower_raw"], "fvg_lower_r": fvg["lower"],
            "between_close": fvg["between_raw"], "between_close_r": fvg["between"],
            "fvg_a_back": t - fvg["a"], "fvg_c_back": t - fvg["c"],
            "fvg_a_open": str(m["ot"][fvg["a"]]),
            "ob_hi": setup["ob_hi_raw"], "ob_hi_r": setup["ob_hi"],
            "ob_lo": setup["ob_lo_raw"], "ob_lo_r": setup["ob_lo"],
            "b_close_time": str(setup["b_close"]),
            "structure_level_r": setup["level"],
            "swing_stop_ref": swing_raw, "swing_stop_ref_r": swing_r,
            "stop": stop, "ref_entry": ref, "risk": risk, "target": target,
        }
        # [P1] 開倉指令不帶手數，也不傳 size_factor：倉位由回測設定計算
        # [E5] 觸發那根 M1 收盤時市價開倉，帶 [S1] 止損與 [X1] 止盈
        return Open(side, stop=stop, target=target, indicators=snap)
