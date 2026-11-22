"""月、周、日與 COT 同向後的 H4 回調結構突破：按 strategies/yt_sqlk0wtiuw4_e1eb_i01/規則單.md 實現，規則編號見註釋。

所有 K 線結構用中間價（各欄買賣價平均），比較前用 ctx.round_price 取整；分型保留原始極值供 S2 使用。
D1 增量合成 UTC 周線與月線（D2）；全部狀態增量保存，每次判定只處理上次之後新收盤的 K 線。
"""
from __future__ import annotations

import numpy as np

from fx.backtest.strategy import Open

DEFAULTS = {"fractal_wing": 2, "stop_buffer": 0.1, "reward_multiple": 3, "position_fraction": 1.0}
# 參數表中四項均為「固定」：只接受預設值。

POINT = 0.01      # 基本信息：1 點 = 0.01 價格

COT_ID = "gold_noncommercial"


class Frame:
    """單一週期的分型與結構狀態（D3、D4；月線另有 D5 的位置記錄）。"""

    def __init__(self, wing):
        self.wing = wing
        self.window = []          # (close_ns, high_r, low_r, high_raw, low_raw)，最多 2*wing+1 根
        self.highs = []           # 分型高點 (取整值, 原值, 形成 K 線收盤 ns, 確認 ns)，只留最近兩個
        self.lows = []            # 分型低點，同上
        self.high_broken = False  # 最新高點確認後是否有收盤高於它 [D4]
        self.low_broken = False   # 最新低點確認後是否有收盤低於它 [D4]
        self.last_close_r = None
        self.last_close_raw = None
        self.up_support = None    # [D5] 多頭位置：突破後固定的支撐
        self.up_done = False      # [D5] 多頭位置的回測是否完成
        self.dn_resist = None     # [D5] 空頭位置：突破後固定的阻力
        self.dn_done = False      # [D5] 空頭位置的回測是否完成

    def position_update(self, hi_r, lo_r, cl_r):
        """[D5] 月線位置事件；須在 ingest 之前呼叫，使突破參照只取此前已確認的分型。"""
        prev = self.last_close_r
        if self.up_support is not None:
            if cl_r < self.up_support:                       # [D5] 月收盤低於支撐即取消
                self.up_support = None
                self.up_done = False
            elif lo_r <= self.up_support and cl_r >= self.up_support:   # [D5] 回測完成（突破月自身不算）
                self.up_done = True
        if self.dn_resist is not None:
            if cl_r > self.dn_resist:                        # [D5] 月收盤高於阻力即取消
                self.dn_resist = None
                self.dn_done = False
            elif hi_r >= self.dn_resist and cl_r <= self.dn_resist:     # [D5] 空頭回測完成
                self.dn_done = True
        if prev is not None and self.highs:
            level = self.highs[-1][0]
            if prev <= level and cl_r > level:               # [D5] 向上突破：替換舊記錄並重新等待回測
                self.up_support = level
                self.up_done = False
        if prev is not None and self.lows:
            level = self.lows[-1][0]
            if prev >= level and cl_r < level:               # [D5] 向下突破（鏡像）
                self.dn_resist = level
                self.dn_done = False

    def ingest(self, close_ns, hi_r, lo_r, cl_r, hi_raw, lo_raw, cl_raw):
        """收入一根新收盤 K 線：先記收盤破壞，再確認分型 [D3] [D4]。"""
        if self.highs and cl_r > self.highs[-1][0]:          # [D4] 收盤高於最新高點 ⟹ 空頭結構破壞
            self.high_broken = True
        if self.lows and cl_r < self.lows[-1][0]:            # [D4] 收盤低於最新低點 ⟹ 多頭結構破壞
            self.low_broken = True
        self.window.append((close_ns, hi_r, lo_r, hi_raw, lo_raw))
        size = self.wing * 2 + 1
        if len(self.window) > size:
            self.window = self.window[1:]
        if len(self.window) == size:
            cand = self.window[self.wing]
            others = self.window[:self.wing] + self.window[self.wing + 1:]
            c_ns, c_hi_r, c_lo_r, c_hi_raw, c_lo_raw = cand
            if all(c_hi_r > o[1] for o in others):           # [D3] 嚴格高於兩側
                self.highs.append((c_hi_r, c_hi_raw, c_ns, close_ns))
                self.highs = self.highs[-2:]
                self.high_broken = False
            if all(c_lo_r < o[2] for o in others):           # [D3] 嚴格低於兩側
                self.lows.append((c_lo_r, c_lo_raw, c_ns, close_ns))
                self.lows = self.lows[-2:]
                self.low_broken = False
        self.last_close_r = cl_r
        self.last_close_raw = cl_raw

    def bull(self):
        """[D4] 多頭：最新高、低點都高於前一個，且最新低點之後沒有收盤低於它。"""
        if len(self.highs) < 2 or len(self.lows) < 2:
            return False
        return (self.highs[-1][0] > self.highs[-2][0] and self.lows[-1][0] > self.lows[-2][0]
                and not self.low_broken)

    def bear(self):
        """[D4] 空頭：最新高、低點都低於前一個，且最新高點之後沒有收盤高於它。"""
        if len(self.highs) < 2 or len(self.lows) < 2:
            return False
        return (self.highs[-1][0] < self.highs[-2][0] and self.lows[-1][0] < self.lows[-2][0]
                and not self.high_broken)


class Agg:
    """[D2] 把已收盤 D1 按 UTC 日曆周／月分組，下一組第一根 D1 收盤時上一組完成。"""

    def __init__(self, mode):
        self.mode = mode
        self.key = None
        self.valid = False
        self.close_ns = None
        self.hi = None
        self.lo = None
        self.cl = None

    def group_key(self, close_ns):
        # 右邊界（含）屬於結束的分組：以收盤時間減 1 納秒歸組
        stamp = np.datetime64(close_ns - 1, "ns").astype("datetime64[us]").astype(object)
        if self.mode == "week":
            iso = stamp.isocalendar()
            return (iso[0], iso[1])
        return (stamp.year, stamp.month)

    def add(self, close_ns, hi, lo, cl):
        done = None
        key = self.group_key(close_ns)
        if self.key is None:
            self.key = key                   # [D2] 首次取得資料所屬分組捨棄
            self.valid = False
        elif key != self.key:
            if self.valid and self.hi is not None:
                done = (self.close_ns, self.hi, self.lo, self.cl)
            self.key = key
            self.valid = True
            self.hi = None
            self.lo = None
            self.cl = None
        if self.valid:
            self.hi = hi if self.hi is None else max(self.hi, hi)     # [D2] 最高取最大
            self.lo = lo if self.lo is None else min(self.lo, lo)     # [D2] 最低取最小
            self.cl = cl                                              # [D2] 收盤取最後一根
            self.close_ns = close_ns
        return done


class Strategy:
    title = "月周日與 COT 同向後的 H4 回調結構突破"
    param_labels = {"fractal_wing": "分型左右根數（固定）", "stop_buffer": "止損外移（點，固定）",
                    "reward_multiple": "止盈倍數（固定）", "position_fraction": "倉位比例（固定）"}
    indicator_labels = {"close": "H4 信號收盤（中間價，原值）", "close_r": "H4 信號收盤（取整後）",
                        "close_prev": "H4 前一根收盤（原值）", "close_prev_r": "H4 前一根收盤（取整後）",
                        "ref": "觸發參照價（原值）", "ref_r": "觸發參照價（取整後）",
                        "stop_ref": "止損參照分型（原值）", "stop": "初始止損", "stop_r": "初始止損（取整後）",
                        "entry_ref": "參考入場價（可成交側收盤）", "entry_ref_r": "參考入場價（取整後）",
                        "risk": "參考風險", "target": "止盈價",
                        "cot_change_long": "COT change_long", "cot_change_short": "COT change_short"}

    # 與 COT_REQUIREMENTS.json 的 requirements 逐鍵相同
    COT_REQUIREMENTS = [
        {"id": "gold_noncommercial", "contract_code": "088691", "report_type": "legacy",
         "category": "noncommercial", "series": "futures_only",
         "fields": ["long", "short", "net", "change_long", "change_short", "change_net"],
         "minimum_history_reports": 2},
    ]

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"yt_sqlk0wtiuw4_e1eb_i01 沒有參數 {sorted(unknown)}")
        p = {**DEFAULTS, **params}
        for name, default in DEFAULTS.items():
            v = p[name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != default:
                raise ValueError(f"{name} 是固定參數，只接受 {default}，收到 {v!r}")
            p[name] = default
        self.params = p
        self.cot_min = self.COT_REQUIREMENTS[0]["minimum_history_reports"]
        self.frame_h4 = Frame(p["fractal_wing"])
        self.frame_d1 = Frame(p["fractal_wing"])
        self.frame_w = Frame(p["fractal_wing"])
        self.frame_m = Frame(p["fractal_wing"])
        self.agg_w = Agg("week")
        self.agg_m = Agg("month")
        self.last_d1_ns = None
        self.last_h4_ns = None
        self.long_state = None            # [D6] 做多待觸發狀態
        self.short_state = None           # [D6] 做空待觸發狀態
        self.last_long_trigger_ns = None
        self.last_short_trigger_ns = None

    def update_d1(self, r, d1):
        """[D1] [D2] 先更新新收盤的 D1 及已完成的周線、月線。"""
        times = d1["close_time"].tolist()
        hi = ((d1["bid_high"] + d1["ask_high"]) / 2).to_numpy()
        lo = ((d1["bid_low"] + d1["ask_low"]) / 2).to_numpy()
        cl = ((d1["bid_close"] + d1["ask_close"]) / 2).to_numpy()
        for i in range(len(times)):
            ns = times[i].value
            if self.last_d1_ns is not None and ns <= self.last_d1_ns:
                continue
            self.last_d1_ns = ns
            h, l, c = float(hi[i]), float(lo[i]), float(cl[i])
            self.frame_d1.ingest(ns, r(h), r(l), r(c), h, l, c)
            done = self.agg_w.add(ns, h, l, c)
            if done is not None:
                wn, wh, wl, wc = done
                self.frame_w.ingest(wn, r(wh), r(wl), r(wc), wh, wl, wc)
            done = self.agg_m.add(ns, h, l, c)
            if done is not None:
                mn, mh, ml, mc = done
                self.frame_m.position_update(r(mh), r(ml), r(mc))      # [D5]
                self.frame_m.ingest(mn, r(mh), r(ml), r(mc), mh, ml, mc)

    def snapshot_frames(self):
        snap = {}
        for tag, fr in (("m", self.frame_m), ("w", self.frame_w), ("d", self.frame_d1)):
            if len(fr.highs) >= 2 and len(fr.lows) >= 2:
                snap[f"{tag}_hi"] = float(fr.highs[-1][1])
                snap[f"{tag}_hi_r"] = fr.highs[-1][0]
                snap[f"{tag}_hi_prev_r"] = fr.highs[-2][0]
                snap[f"{tag}_lo"] = float(fr.lows[-1][1])
                snap[f"{tag}_lo_r"] = fr.lows[-1][0]
                snap[f"{tag}_lo_prev"] = float(fr.lows[-2][1])
                snap[f"{tag}_lo_prev_r"] = fr.lows[-2][0]
                snap[f"{tag}_hi_prev"] = float(fr.highs[-2][1])
        if self.frame_m.up_support is not None:
            snap["m_support_r"] = self.frame_m.up_support
        if self.frame_m.dn_resist is not None:
            snap["m_resist_r"] = self.frame_m.dn_resist
        return snap

    def on_bar(self, ctx):
        p = self.params
        r = ctx.round_price
        # [D7] 每次判定都讀契約 requirement；取最近一份已可用報告的 change_long / change_short
        reports = ctx.cot.history(COT_ID, lookback_reports=self.cot_min)
        cot_long = False
        cot_short = False
        chg_long = None
        chg_short = None
        if len(reports) >= self.cot_min:                              # [D7] 少於最少報告數兩方向均不成立
            latest = reports[-1]
            chg_long, chg_short = latest.change_long, latest.change_short
            if chg_long is not None and chg_short is not None:
                cot_long = chg_long > 0 and chg_short < 0             # [D7] 多頭：長倉增加且短倉減少
                cot_short = chg_long < 0 and chg_short > 0            # [D7] 空頭：長倉減少且短倉增加

        need = p["fractal_wing"] * 2 + 2                              # 所需數據：回看根數
        self.update_d1(r, ctx.bars("D1", need))                       # [D1] D1 先於 H4 更新

        # [F2] [F1] [F3] [F4] 月、周、日結構 + 月線位置 + COT 同向
        f2_long = (self.frame_m.bull() and self.frame_w.bull() and self.frame_d1.bull()
                   and self.frame_m.up_done and cot_long)
        f2_short = (self.frame_m.bear() and self.frame_w.bear() and self.frame_d1.bear()
                    and self.frame_m.dn_done and cot_short)

        h4 = ctx.bars("H4", need)
        times = h4["close_time"].tolist()
        new_idx = [i for i in range(len(times))
                   if self.last_h4_ns is None or times[i].value > self.last_h4_ns]
        if not new_idx:
            return None
        bid_hi, ask_hi = h4["bid_high"].to_numpy(), h4["ask_high"].to_numpy()
        bid_lo, ask_lo = h4["bid_low"].to_numpy(), h4["ask_low"].to_numpy()
        bid_cl, ask_cl = h4["bid_close"].to_numpy(), h4["ask_close"].to_numpy()
        fh = self.frame_h4
        for i in new_idx[:-1]:
            h, l, c = float((bid_hi[i] + ask_hi[i]) / 2), float((bid_lo[i] + ask_lo[i]) / 2), float((bid_cl[i] + ask_cl[i]) / 2)
            fh.ingest(times[i].value, r(h), r(l), r(c), h, l, c)
        i = new_idx[-1]
        ns = times[i].value
        h, l = float((bid_hi[i] + ask_hi[i]) / 2), float((bid_lo[i] + ask_lo[i]) / 2)
        c = float((bid_cl[i] + ask_cl[i]) / 2)
        cl_r = r(c)
        prev_r, prev_raw = fh.last_close_r, fh.last_close_raw

        # [D6] 同方向 F2 不再成立即取消該方向狀態
        if not f2_long:
            self.long_state = None
        if not f2_short:
            self.short_state = None

        signal = None
        if prev_r is not None:
            ls = self.long_state
            if ls is not None and cl_r > ls["ref_r"] and prev_r <= ls["ref_r"]:       # [E3] 嚴格突破、前一根不高於
                self.long_state = None                                                # [D6] 狀態首次觸發即消耗
                self.last_long_trigger_ns = ns
                signal = ("long", ls)
            ss = self.short_state
            if ss is not None and cl_r < ss["ref_r"] and prev_r >= ss["ref_r"]:       # [E4] 嚴格跌破、前一根不低於
                self.short_state = None                                               # [D6]
                self.last_short_trigger_ns = ns
                signal = ("short", ss)

        instruction = None
        if signal is not None and ctx.position is None and ctx.order is None:         # [E3] [E4] 空倉且無掛單才開倉
            direction, st = signal
            buffer_price = p["stop_buffer"] * POINT                                   # [S1] 結構止損（分支見 S2）
            if direction == "long":
                entry_ref = float(ask_cl[i])                                          # [X1] 賣價收盤
                stop = st["stop_raw"] - buffer_price                                  # [S2]
                ok = r(stop) < r(entry_ref)                                           # [S2] 止損低於信號賣價收盤
                risk = entry_ref - stop                                               # [X1]
                target = entry_ref + p["reward_multiple"] * risk
            else:
                entry_ref = float(bid_cl[i])                                          # [X1] 買價收盤
                stop = st["stop_raw"] + buffer_price                                  # [S2]
                ok = r(stop) > r(entry_ref)                                           # [S2] 止損高於信號買價收盤
                risk = stop - entry_ref                                               # [X1]
                target = entry_ref - p["reward_multiple"] * risk
            if ok and risk > 0 and target > 0:                                        # [X1] 風險為正、止盈價為正
                snap = {"close": c, "close_r": cl_r, "close_prev": float(prev_raw), "close_prev_r": prev_r,
                        "ref": st["ref_raw"], "ref_r": st["ref_r"], "stop_ref": st["stop_raw"],
                        "stop": stop, "stop_r": r(stop), "entry_ref": entry_ref, "entry_ref_r": r(entry_ref),
                        "risk": risk, "target": target}
                if chg_long is not None and chg_short is not None:
                    snap["cot_change_long"] = float(chg_long)
                    snap["cot_change_short"] = float(chg_short)
                snap.update(self.snapshot_frames())
                instruction = Open(direction, stop=stop, target=target, indicators=snap,
                                   size_factor=p["position_fraction"])                # [P1] [S3] [X2]

        fh.ingest(ns, r(h), r(l), cl_r, h, l, c)                  # [D6] 之後才確認本次新分型
        self.last_h4_ns = ns

        # [D6] 判定結束：更新參照或建立待觸發狀態
        # [E1] 做多：先有 H4 反向下跌回調（高、低點逐次降低），之後才由 E3 的突破入場
        # [E2] 做空：先有 H4 反向上升回調（高、低點逐次升高），之後才由 E4 的跌破入場
        if len(fh.highs) >= 2 and len(fh.lows) >= 2:
            hi_new, hi_old = fh.highs[-1], fh.highs[-2]
            lo_new, lo_old = fh.lows[-1], fh.lows[-2]
            if f2_long:
                if self.long_state is not None:
                    self.long_state = {"ref_r": hi_new[0], "ref_raw": hi_new[1], "stop_raw": lo_new[1]}
                elif hi_new[0] < hi_old[0] and lo_new[0] < lo_old[0] and (
                        self.last_long_trigger_ns is None
                        or (hi_new[2] > self.last_long_trigger_ns and lo_new[2] > self.last_long_trigger_ns)):
                    self.long_state = {"ref_r": hi_new[0], "ref_raw": hi_new[1], "stop_raw": lo_new[1]}
            if f2_short:
                if self.short_state is not None:
                    self.short_state = {"ref_r": lo_new[0], "ref_raw": lo_new[1], "stop_raw": hi_new[1]}
                elif hi_new[0] > hi_old[0] and lo_new[0] > lo_old[0] and (
                        self.last_short_trigger_ns is None
                        or (hi_new[2] > self.last_short_trigger_ns and lo_new[2] > self.last_short_trigger_ns)):
                    self.short_state = {"ref_r": lo_new[0], "ref_raw": lo_new[1], "stop_raw": hi_new[1]}
        return instruction
