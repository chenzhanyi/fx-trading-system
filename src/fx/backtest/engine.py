"""回測引擎：以 M1 為最小步，一條管道 = 一個策略 + 一個品種 + 一個判定週期。

時序（T = 判定週期某根 K 線的名義收盤時刻）：
1. 先處理 time < T 的全部 M1（成交、止損止盈），再把閘口時間設為 T、調用策略一次。
2. 指令在 time ≥ T 的第一根 M1 開盤成交/生效；開倉多按 ask_open、空按 bid_open，平倉相反。
3. 持倉期間逐根 M1 查止損止盈（成交那根起）；同根雙觸按止損；開盤已越過止損按開盤價，止盈按止盈價。
   多單止盈須 bid_high ≥ target + pip × trade_through_pips，空單須 ask_low ≤ target - pip × trade_through_pips。設為 0 即觸價，止損規則不變。
4. 數據結束仍持倉 ⟹ 以最後一根 M1 收盤強平（end_of_data）。
5. 分批平倉（Close.fraction < 1）：平掉的部分按市價平倉的規則成交，剩下的手數沿用原止損止盈；
   成交記錄仍是一筆一行，各次部分平倉記在 partial_exits 裡，盈虧、成本按全部分批合計。
6. 掛單（PlaceOrder）：在 time ≥ T 的第一根 M1 開盤生效，之後逐根 M1 判觸發：
   做多 limit 看 ask，須 ask_low ≤ price - pip × trade_through_pips，做空 limit 看 bid，須 bid_high ≥ price + pip × trade_through_pips，開盤判定使用同一門檻。
   stop 單做多看賣價、做空看買價，觸及即按掛單價成交（開盤已越過按開盤價，另加滑點），
   limit 單按掛單價成交（開盤滿足觸發門檻也按掛單價：保守），不加滑點；
   limit 單若開盤滿足穿價觸發門檻且同時越過止損，按開盤價入場，並隨即按開盤價止損。
   在一根 M1 中途成交的，同一根只查止損（碰到就按止損價平），不查止盈；從下一根起照第 3 條。
   在 M1 開盤成交的（stop 跳空、limit 開盤滿足穿價觸發門檻），這一根起照第 3 條。
commission_usd_per_lot 是每手往返佣金，按每次平倉的手數收取（含分批與數據結束強平）。
兩個判定時刻之間的 M1 用 numpy 批量掃描；策略始終只經閘口取數據。

時刻約定：exit_time 為成交所在 M1 的開盤時刻（觸及型出場在該根內，具體時刻不可知）；
end_of_data 的 exit_time 為最後一根 M1 的收盤時刻。
"""
from __future__ import annotations

import math
import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .costs import CostModel, Sizing, check_spec, floor_lots, size_lots
from .gate import M1_STEP, Gate
from .segments import HoldoutPass, check_run
from .strategy import (CancelOrder, Close, ClosedTradeView, Context, Modify, Open, OrderView, PartialExitView,
                       PlaceOrder, PositionView)

log = logging.getLogger(__name__)

PX = ("bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close")


def _stop_is_valid(direction: int, stop: float, reference: float) -> bool:
    """A long stop must be below its executable reference; a short stop above it."""
    return (float(stop) - float(reference)) * direction < 0


def _ts(ns: int) -> pd.Timestamp:
    return pd.Timestamp(int(ns), tz="UTC")


def _utc(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


@dataclass
class Result:
    trades: list[dict]
    rejects: list[dict]
    final_state: dict                 # 數據結束時、強平之前的狀態
    snapshots: dict                   # {時刻: 狀態}
    params: dict
    balance: float
    n_decisions: int = 0
    orders: list = field(default_factory=list)   # 結束了的掛單（成交、撤銷、過期、被替換、被拒、數據結束）


@dataclass
class _Pos:
    trade_id: int
    dir: int
    signal_time: pd.Timestamp
    entry_i: int
    entry_time: pd.Timestamp
    entry_price: float
    lots: float
    stop: float
    target: float | None
    initial_stop: float
    initial_target: float | None
    indicators: dict
    entry_spread_pips: float
    entry_slip_pips: float
    modifications: list = field(default_factory=list)
    size_factor: float = 1.0
    entry_lots: float = 0.0                       # 開倉手數（lots 是部分平倉後剩下的）
    partials: list = field(default_factory=list)  # 部分平倉記錄
    entry_order: dict | None = None               # 由掛單成交時的掛單信息
    intrabar: bool = False                        # 掛單在一根 M1 中途成交


@dataclass
class _Order:
    order_id: int
    ins: PlaceOrder
    signal_time: pd.Timestamp
    placed_time: pd.Timestamp
    expire_ns: int | None
    bars_left: int | None


class _Engine:
    def __init__(self, m1, strategy, *, symbol, spec, timeframe, start, end, cost, sizing,
                 initial_balance, snapshots, segments=None, holdout=None):
        m1 = m1.copy()
        m1["time"] = pd.to_datetime(m1["time"], utc=True).dt.as_unit("ns")
        m1 = m1.sort_values("time", kind="stable").reset_index(drop=True)
        if end is not None:
            end = _utc(end)
            m1 = m1[m1["time"] + M1_STEP <= end].reset_index(drop=True)
        if m1.empty:
            raise ValueError("回測區間內沒有 M1 數據")
        end = end if end is not None else m1["time"].iloc[-1] + M1_STEP
        start = _utc(start) if start is not None else m1["time"].iloc[0]
        # 保留段守衛：實際回測區間 [start, end) 觸及保留段而沒有顯式放行 ⟹ HoldoutError
        self.holdout_used = check_run(segments, start, end, holdout,
                                      symbol=symbol, timeframe=timeframe)
        self._init_execution(strategy, symbol, spec, timeframe, start, cost, sizing, initial_balance)
        self._set_market(m1, end)
        closes = self.gate._closes(timeframe)
        sel = (closes["open_time"] >= self.start) & (closes["close_time"] <= self.end)
        self.decisions = closes.loc[sel, "close_time"].to_numpy("datetime64[ns]").view("int64")
        self.snap_times = sorted({_utc(s).value for s in snapshots})
        self.cursor = int(np.searchsorted(self.t, self.start.value, side="left"))

    def _init_execution(self, strategy, symbol, spec, timeframe, start, cost, sizing, initial_balance):
        check_spec(symbol, spec)
        self.symbol, self.spec, self.tf, self.start = symbol, spec, timeframe, start
        self.strategy, self.cost, self.sizing = strategy, cost, sizing
        self.pip = float(spec["pip_size"])
        self.contract = float(spec["contract_size"])
        self.slip = cost.slippage_pips * self.pip
        self.thr = self.pip * cost.trade_through_pips if cost.trade_through_pips else 0.0
        self.balance = float(initial_balance)
        self.initial_balance = float(initial_balance)
        self.pos: _Pos | None = None
        self.pending: tuple | None = None            # (指令, 信號時刻)
        self.trades: list[dict] = []
        self.rejects: list[dict] = []
        self.snapshots: dict = {}
        self.n_trades = 0
        self.order: _Order | None = None             # 生效中的掛單
        self.orders: list[dict] = []
        self.n_orders = 0
        self.closed_views: tuple = ()

    def _through_level(self, level: float, above: bool) -> float:
        """Normalize a positive-through boundary: round to known digits, else apply 1e-6 pip epsilon."""
        digits = self.spec.get("digits")
        if digits is not None:
            return round(float(level), int(digits))
        eps = self.pip * 1e-6
        return float(level) - eps if above else float(level) + eps

    def _set_market(self, m1: pd.DataFrame, end: pd.Timestamp):
        m1 = self.cost.apply(m1, self.pip)
        self.end = end
        self.t = m1["time"].to_numpy("datetime64[ns]").view("int64")
        (self.bo, self.bh, self.bl, self.bc,
         self.ao, self.ah, self.al, self.ac) = (m1[c].to_numpy("float64") for c in PX)
        self.gate = Gate(m1)

    # ── 主循環 ──────────────────────────────────────────
    def _process(self, decisions, snap_times=()):
        events = [(int(d), 0) for d in decisions] + [(s, 1) for s in snap_times]
        events.sort()
        for ns, kind in events:
            self._advance(int(np.searchsorted(self.t, ns, side="left")))
            if self.order is not None:
                self._expire_due(int(ns), kind == 0)
            self.gate._set_now(_ts(ns))
            if kind == 0:
                self._decide(_ts(ns))
            else:
                self.snapshots[_ts(ns)] = self._state()
        self._advance(len(self.t))
        if self.order is not None:
            self._expire_due(int(self.end.value), False)

    def run(self) -> Result:
        self._process(self.decisions, self.snap_times)
        final = self._state()
        if self.order is not None:
            self._end_order("end_of_data", self.end, note="數據結束時仍未成交")
        if self.pos is not None:
            last = len(self.t) - 1
            p = self.pos
            px = float(self.bc[last] if p.dir > 0 else self.ac[last])
            half = (self.ac[last] - self.bc[last]) / 2 / self.pip
            self._close(last, px, "end_of_data", half, 0.0, _ts(self.t[last]) + M1_STEP,
                        extra=None, full_last=True)
        return Result(self.trades, self.rejects, final, self.snapshots, self._params(),
                      self.balance, len(self.decisions), self.orders)

    def _advance(self, j: int) -> None:
        """處理 [cursor, j) 的 M1。"""
        i = self.cursor
        if i >= j:
            return
        if self.pending is not None:
            self._fill_pending(i)
        if self.pos is not None:
            self._scan(i, j)
        elif self.order is not None:
            self._scan_order(i, j)
        self.cursor = j

    # ── 判定 ────────────────────────────────────────────
    def _decide(self, T: pd.Timestamp) -> None:
        view, upnl_usd = None, 0.0
        if self.pos is not None:
            p = self.pos
            k = self.cursor - 1
            mark = self.bc[k] if p.dir > 0 else self.ac[k]
            diff = float((mark - p.entry_price) * p.dir)
            upnl_usd = diff * self.contract * p.lots
            view = PositionView("long" if p.dir > 0 else "short", p.entry_time, p.entry_price,
                                p.lots, p.stop, p.target, diff / self.pip, p.entry_lots,
                                tuple(PartialExitView(x["time"], x["price"], x["lots"], x["pnl_pips"], x["pnl_usd"])
                                      for x in p.partials))
        oview = None
        if self.order is not None:
            o = self.order
            oi = o.ins
            oview = OrderView(oi.kind, oi.direction, float(oi.price), float(oi.stop),
                              None if oi.target is None else float(oi.target), float(oi.size_factor),
                              o.signal_time, oi.expire_at, o.bars_left)
        ctx = Context(self.gate, self.symbol, self.tf, view, self.balance + upnl_usd,
                      self.spec.get("digits"), self.closed_views, oview)
        ins = self.strategy.on_bar(ctx)
        if ins is None:
            return
        if not isinstance(ins, (Open, Modify, Close, PlaceOrder, CancelOrder)):
            raise TypeError(f"策略返回了未知指令 {ins!r}")
        why = None
        if self.pending is not None:
            why = "已有待成交指令"
        elif isinstance(ins, (Open, PlaceOrder)) and self.pos is not None:
            why = "已有持倉"
        elif isinstance(ins, CancelOrder):
            if self.order is None:
                why = "沒有掛單"
        elif not isinstance(ins, (Open, PlaceOrder)) and self.pos is None:
            why = "無持倉"
        if why:
            self._reject(ins, T, None, why)
        else:
            self.pending = (ins, T)

    KIND = {PlaceOrder: "order", CancelOrder: "cancel"}

    def _reject(self, ins, T, bar_time, why) -> None:
        r = {"signal_time": T, "bar_time": bar_time, "kind": self.KIND.get(type(ins), type(ins).__name__.lower()),
             "direction": getattr(ins, "direction", None), "reason": why}
        self.rejects.append(r)

    # ── 成交 ────────────────────────────────────────────
    def _fill_pending(self, i: int) -> None:
        ins, T = self.pending
        self.pending = None
        bar_time = _ts(self.t[i])
        half = float((self.ao[i] - self.bo[i]) / 2 / self.pip)
        if isinstance(ins, (PlaceOrder, CancelOrder)):
            return self._order_instruction(ins, T, i)
        if isinstance(ins, Open):
            if self.order is not None:
                self._end_order("replaced", bar_time, note="被市價開倉指令替換", signal_time=T)
            d = 1 if ins.direction == "long" else -1
            price = float(self.ao[i] + self.slip if d > 0 else self.bo[i] - self.slip)
            stop, tgt = float(ins.stop), (None if ins.target is None else float(ins.target))
            if not _stop_is_valid(d, stop, price):
                return self._reject(ins, T, bar_time, f"止損 {stop} 不在成交價 {price} 的虧損一側")
            if tgt is not None and (tgt - price) * d <= 0:
                return self._reject(ins, T, bar_time, f"止盈 {tgt} 不在成交價 {price} 的盈利一側")
            lots, why = size_lots(self.sizing, self.spec, self.balance, price, stop)
            if why:
                return self._reject(ins, T, bar_time, why)
            sf = float(ins.size_factor)
            if sf != 1.0:                            # 默認 1.0 時一步都不多做，保證舊結果逐筆不變
                base = lots
                lots = floor_lots(base * sf, float(self.spec["lot_step"]))
                if lots < float(self.spec["min_lot"]) - 1e-12:
                    return self._reject(ins, T, bar_time,
                                        f"按倉位比例 {sf} 縮小後手數 {lots}（基礎 {base} 手）低於最小手 "
                                        f"{self.spec['min_lot']}，不開倉")
            self.n_trades += 1
            self.pos = _Pos(self.n_trades, d, T, i, bar_time, price, lots, stop, tgt, stop, tgt,
                            dict(ins.indicators), half, self.cost.slippage_pips, size_factor=sf, entry_lots=lots)
        elif isinstance(ins, Modify):
            p = self.pos
            for name, new in (("stop", ins.stop), ("target", ins.target)):
                if new is None:
                    continue
                old = getattr(p, name)
                if name == "stop":
                    # Position exits execute at bid for longs and ask for shorts.
                    reference = float(self.bo[i] if p.dir > 0 else self.ao[i])
                    if not _stop_is_valid(p.dir, float(new), reference):
                        log.warning("Ignoring invalid stop modification for %s position: stop=%s reference=%s; preserving %s",
                                    "long" if p.dir > 0 else "short", new, reference, old)
                        continue
                setattr(p, name, float(new))
                p.modifications.append({"signal_time": T, "time": bar_time, "field": name,
                                        "old": old, "new": float(new)})
            if ins.clear_target and p.target is not None:
                p.modifications.append({"signal_time": T, "time": bar_time, "field": "target",
                                        "old": p.target, "new": None})
                p.target = None
        else:
            p = self.pos
            price = float(self.bo[i] - self.slip if p.dir > 0 else self.ao[i] + self.slip)
            frac = float(ins.fraction)
            if frac != 1.0:                          # 默認全平時一步都不多做，保證舊結果逐筆不變
                step, mn = float(self.spec["lot_step"]), float(self.spec["min_lot"])
                part = floor_lots(p.lots * frac, step)
                if part < mn - 1e-12:
                    return self._reject(ins, T, bar_time,
                                        f"分批平倉比例 {frac} × 當前 {p.lots} 手 = {part} 手（按步長向下取整），"
                                        f"低於最小手 {mn}，不平倉")
                rest = round(p.lots - part, 10)
                if rest >= mn - 1e-12:
                    return self._partial(i, price, part, half, T, ins)
                # 剩下的不足最小手 ⟹ 整筆全平（記下要求的比例）
            self._close(i, price, "signal_close", half, self.cost.slippage_pips, bar_time,
                        extra=[], note=ins.reason, exit_signal_time=T, exit_indicators=dict(ins.indicators),
                        fraction=frac if frac != 1.0 else None)

    def _scan(self, i: int, j: int) -> None:
        """批量查 [i, j) 內第一根觸及止損或止盈的 M1。"""
        p = self.pos
        if p.dir > 0:
            sl = self.bl[i:j] <= p.stop
            if p.target is None:
                tp = None
            elif self.thr:
                tp = self.bh[i:j] >= self._through_level(p.target + self.thr, True)
            else:
                tp = self.bh[i:j] >= p.target
        else:
            sl = self.ah[i:j] >= p.stop
            if p.target is None:
                tp = None
            elif self.thr:
                tp = self.al[i:j] <= self._through_level(p.target - self.thr, False)
            else:
                tp = self.al[i:j] <= p.target
        hit = sl if tp is None else (sl | tp)
        if not hit.any():
            return
        k = int(np.argmax(hit))
        idx = i + k
        if sl[k]:
            reason = "both_stop" if (tp is not None and tp[k]) else "stop"
            op = self.bo[idx] if p.dir > 0 else self.ao[idx]
            if (p.stop - op) * p.dir >= 0:           # 開盤已越過止損：按開盤價
                trig = op
                half = (self.ao[idx] - self.bo[idx]) / 2 / self.pip
            else:
                trig = p.stop
                half = ((self.al[idx] - self.bl[idx]) if p.dir > 0
                        else (self.ah[idx] - self.bh[idx])) / 2 / self.pip
            price = trig - self.slip * p.dir
            slip = self.cost.slippage_pips
        else:
            reason, trig, price, slip = "target", p.target, p.target, 0.0
            half = ((self.ah[idx] - self.bh[idx]) if p.dir > 0
                    else (self.al[idx] - self.bl[idx])) / 2 / self.pip
        self._close(idx, price, reason, half, slip, _ts(self.t[idx]), extra=[trig])

    # ── 平倉與記帳 ──────────────────────────────────────
    # ── 掛單 ────────────────────────────────────────────
    def _order_instruction(self, ins, T, i) -> None:
        bar_time = _ts(self.t[i])
        if isinstance(ins, CancelOrder):
            if self.order is None:
                return self._reject(ins, T, bar_time, "沒有掛單（生效前已過期）")
            return self._end_order("cancelled", bar_time, note=ins.reason, signal_time=T)
        exp = None if ins.expire_at is None else int(ins.expire_at.value)
        if exp is not None and exp < self.t[i] + M1_STEP.value:
            return self._reject(ins, T, bar_time, f"有效期 {ins.expire_at} 在掛單生效（{bar_time}）之前已過")
        if self.order is not None:
            self._end_order("replaced", bar_time, note="被新掛單替換", signal_time=T)
        self.n_orders += 1
        self.order = _Order(self.n_orders, ins, T, bar_time, exp, ins.expire_bars)

    def _order_record(self, o: _Order) -> dict:
        oi = o.ins
        return {"order_id": o.order_id, "kind": oi.kind, "direction": oi.direction, "price": float(oi.price),
                "stop": float(oi.stop), "target": None if oi.target is None else float(oi.target),
                "size_factor": float(oi.size_factor), "signal_time": o.signal_time, "placed_time": o.placed_time,
                "expire_at": oi.expire_at, "expire_bars": oi.expire_bars, "bars_left": o.bars_left,
                "indicators": dict(oi.indicators)}

    def _end_order(self, status, end_time, *, note="", signal_time=None, trade_id=None) -> None:
        """status：filled / cancelled / replaced / expired / rejected / end_of_data。"""
        rec = self._order_record(self.order)
        rec.update({"status": status, "end_time": end_time, "end_signal_time": signal_time,
                    "note": note, "trade_id": trade_id})
        self.orders.append(rec)
        self.order = None

    def _expire_due(self, ns: int, decision: bool) -> None:
        """判定或快照時刻 ns：有效期到了的掛單撤銷；判定時刻另按 expire_bars 倒數。"""
        o = self.order
        if o.expire_ns is not None and o.expire_ns <= ns:
            return self._end_order("expired", _ts(o.expire_ns), note="到有效期")
        if decision and o.bars_left is not None and o.signal_time.value < ns:
            o.bars_left -= 1
            if o.bars_left <= 0:
                self._end_order("expired", _ts(ns), note=f"經過 {o.ins.expire_bars} 次判定仍未成交")

    def _scan_order(self, i: int, j: int) -> None:
        """[i, j) 內找第一根觸發掛單的 M1；有效期只覆蓋收盤不晚於 expire_at 的 M1。"""
        o, oi = self.order, self.order.ins
        jj = j
        if o.expire_ns is not None:
            jj = max(i, min(j, int(np.searchsorted(self.t, o.expire_ns - M1_STEP.value, side="right"))))
        px = float(oi.price)
        long = oi.direction == "long"
        if jj > i:
            if oi.kind == "stop":
                hit = self.ah[i:jj] >= px if long else self.bl[i:jj] <= px
            elif self.thr:
                hit = (self.al[i:jj] <= self._through_level(px - self.thr, False) if long
                       else self.bh[i:jj] >= self._through_level(px + self.thr, True))
            else:
                hit = self.al[i:jj] <= px if long else self.bh[i:jj] >= px
            if hit.any():
                return self._fill_order(i + int(np.argmax(hit)), j)
        if jj < j:
            self._end_order("expired", _ts(o.expire_ns), note="到有效期")

    def _fill_order(self, k: int, j: int) -> None:
        o, oi = self.order, self.order.ins
        d = 1 if oi.direction == "long" else -1
        px = float(oi.price)
        bar_time = _ts(self.t[k])
        through_stop = False
        if oi.kind == "stop":
            op = float(self.ao[k] if d > 0 else self.bo[k])
            at_open = (op - px) * d >= 0                # 開盤已越過掛單價：按開盤價
            trig = op if at_open else px
            price = trig + self.slip * d
            slip = self.cost.slippage_pips
            if at_open:
                half = (self.ao[k] - self.bo[k]) / 2 / self.pip
            else:
                half = ((self.ah[k] - self.bh[k]) if d > 0 else (self.al[k] - self.bl[k])) / 2 / self.pip
        else:
            op = float(self.ao[k] if d > 0 else self.bo[k])
            if self.thr:
                trigger = px - self.thr * d
                trigger = self._through_level(trigger, d < 0)
                at_open = (trigger - op) * d >= 0      # 開盤已優於穿價後掛單價：仍按掛單價（保守）
            else:
                at_open = (px - op) * d >= 0            # 開盤已優於掛單價：仍按掛單價（保守）
            price, slip = px, 0.0
            through_stop = at_open and (float(oi.stop) - op) * d >= 0
            if through_stop:                            # 開盤同時越過掛單價和止損：按開盤價入場（隨即按開盤價止損）
                price = op
            if at_open:
                half = (self.ao[k] - self.bo[k]) / 2 / self.pip
            else:
                half = ((self.al[k] - self.bl[k]) if d > 0 else (self.ah[k] - self.bh[k])) / 2 / self.pip
        half = float(half)
        stop, tgt = float(oi.stop), (None if oi.target is None else float(oi.target))
        why = None
        through = through_stop
        if not _stop_is_valid(d, stop, price) and not through:
            why = f"止損 {stop} 不在成交價 {price} 的虧損一側"
        elif tgt is not None and (tgt - price) * d <= 0:
            why = f"止盈 {tgt} 不在成交價 {price} 的盈利一側"
        lots = 0.0
        if why is None:                                 # 開盤越過止損時按掛單價與止損的距離算手數（成交價已在止損外側）
            lots, why = size_lots(self.sizing, self.spec, self.balance, px if through else price, stop)
        sf = float(oi.size_factor)
        if why is None and sf != 1.0:
            base = lots
            lots = floor_lots(base * sf, float(self.spec["lot_step"]))
            if lots < float(self.spec["min_lot"]) - 1e-12:
                why = (f"按倉位比例 {sf} 縮小後手數 {lots}（基礎 {base} 手）低於最小手 "
                       f"{self.spec['min_lot']}，不開倉")
        if why is not None:
            self._reject(oi, o.signal_time, bar_time, "掛單觸發但不開倉：" + why)
            return self._end_order("rejected", bar_time, note=why)
        self.n_trades += 1
        info = {"order_id": o.order_id, "kind": oi.kind, "price": px, "signal_time": o.signal_time,
                "placed_time": o.placed_time, "expire_at": oi.expire_at, "expire_bars": oi.expire_bars,
                "filled_at_open": bool(at_open)}
        self.pos = _Pos(self.n_trades, d, o.signal_time, k, bar_time, float(price), lots, stop, tgt, stop, tgt,
                        dict(oi.indicators), half, slip, size_factor=sf, entry_lots=lots, entry_order=info,
                        intrabar=not at_open)
        self._end_order("filled", bar_time, trade_id=self.n_trades)
        if at_open:
            return self._scan(k, j)
        # 中途成交：這一根只查止損（不知道止損是在成交前還是成交後碰到的，按碰到算：保守），不查止盈
        p = self.pos
        sl = self.bl[k] <= p.stop if d > 0 else self.ah[k] >= p.stop
        if sl:
            hf = ((self.al[k] - self.bl[k]) if d > 0 else (self.ah[k] - self.bh[k])) / 2 / self.pip
            return self._close(k, p.stop - self.slip * d, "stop", hf, self.cost.slippage_pips, bar_time,
                               extra=[p.stop])
        if k + 1 < j:
            self._scan(k + 1, j)

    # ── 平倉與記帳 ──────────────────────────────────────
    def _partial(self, i, price, part, exit_half, T, ins) -> None:
        """部分平倉：按市價平倉的規則成交 part 手，剩下的照舊持有。"""
        p = self.pos
        price, exit_half = float(price), float(exit_half)
        slip = self.cost.slippage_pips
        diff = (price - p.entry_price) * p.dir
        pnl_usd = diff * self.contract * part
        pnl_pips = diff / self.pip
        mpp = self.pip * self.contract * part
        cost_pips = p.entry_spread_pips + p.entry_slip_pips + exit_half + slip
        cost_usd = cost_pips * mpp
        commission = 0.0
        if self.cost.commission_usd_per_lot > 0:
            commission = self.cost.commission_usd_per_lot * part
            commission_pips = commission / mpp
            pnl_usd -= commission
            pnl_pips -= commission_pips
            cost_pips += commission_pips
            cost_usd += commission
        self.balance += pnl_usd
        lots_after = round(p.lots - part, 10)
        rec = {
            "signal_time": T, "time": _ts(self.t[i]), "price": price, "lots": part, "lots_after": lots_after,
            "fraction": float(ins.fraction), "note": ins.reason, "indicators": dict(ins.indicators),
            "exit_spread_pips": exit_half, "exit_slippage_pips": slip,
            "pnl_pips": pnl_pips, "pnl_usd": pnl_usd,
            # 這一部分分攤到的成本：入場點差與滑點按手數分攤 + 這次出場的點差與滑點
            "cost_usd": cost_usd,
            "balance_after": self.balance,
        }
        if self.cost.commission_usd_per_lot > 0:
            rec["cost_pips"] = cost_pips
            rec["commission_usd"] = commission
        p.partials.append(rec)
        p.lots = lots_after

    def _excursion(self, a: int, b: int, extra: list[float]) -> tuple[float, float]:
        """[a, b) 整根 + extra 價位上的最大有利/不利幅度（點，按出場一側報價）。"""
        p = self.pos
        hi = self.bh if p.dir > 0 else self.ah
        lo = self.bl if p.dir > 0 else self.al
        highs, lows = [float(x) for x in extra], [float(x) for x in extra]
        if b > a:
            highs.append(float(hi[a:b].max()))
            lows.append(float(lo[a:b].min()))
        if not highs:
            return 0.0, 0.0
        if p.dir > 0:
            fav, adv = max(highs) - p.entry_price, p.entry_price - min(lows)
        else:
            fav, adv = p.entry_price - min(lows), max(highs) - p.entry_price
        return float(fav / self.pip), float(adv / self.pip)

    def _close(self, idx, price, reason, exit_half, exit_slip, exit_time, *, extra,
               full_last=False, note="", exit_signal_time=None, exit_indicators=None, fraction=None) -> None:
        p = self.pos
        if full_last:
            mfe, mae = self._excursion(p.entry_i, idx + 1, [])
        else:
            op = self.bo[idx] if p.dir > 0 else self.ao[idx]
            if p.intrabar and idx == p.entry_i:      # 掛單中途成交的那一根就出場：起點是成交價，不是開盤
                op = p.entry_price
            mfe, mae = self._excursion(p.entry_i, idx, [op, *extra])
        if p.partials or fraction is not None or p.entry_order is not None:
            return self._close_ext(p, price, reason, exit_half, exit_slip, exit_time, mfe, mae, note,
                                   exit_signal_time, exit_indicators, fraction)
        price, exit_half = float(price), float(exit_half)
        diff = (price - p.entry_price) * p.dir
        money_per_pip = self.pip * self.contract * p.lots
        pnl_usd = diff * self.contract * p.lots
        pnl_pips = diff / self.pip
        slip_pips = p.entry_slip_pips + exit_slip
        cost_pips = p.entry_spread_pips + exit_half + slip_pips
        cost_usd = cost_pips * money_per_pip
        commission = 0.0
        if self.cost.commission_usd_per_lot > 0:
            commission = self.cost.commission_usd_per_lot * p.lots
            commission_pips = commission / money_per_pip
            pnl_usd -= commission
            pnl_pips -= commission_pips
            cost_pips += commission_pips
            cost_usd += commission
        self.balance += pnl_usd
        rec = {
            "trade_id": p.trade_id, "symbol": self.symbol, "direction": "long" if p.dir > 0 else "short",
            "signal_time": p.signal_time, "entry_time": p.entry_time, "entry_price": p.entry_price,
            "lots": p.lots, "size_factor": p.size_factor, "initial_stop": p.initial_stop, "initial_target": p.initial_target,
            "stop": p.stop, "target": p.target, "modifications": [dict(m) for m in p.modifications],
            "exit_signal_time": exit_signal_time, "exit_time": exit_time, "exit_price": float(price),
            "exit_reason": reason, "exit_note": note, "indicators": p.indicators,
            "exit_indicators": dict(exit_indicators or {}), "regime": None,
            "entry_spread_pips": p.entry_spread_pips, "exit_spread_pips": float(exit_half),
            "slippage_pips": slip_pips, "cost_pips": cost_pips,
            "spread_cost_usd": (p.entry_spread_pips + exit_half) * money_per_pip,
            "slippage_usd": slip_pips * money_per_pip, "cost_usd": cost_usd,
            "pnl_pips": pnl_pips, "pnl_usd": pnl_usd, "mfe_pips": mfe, "mae_pips": mae,
            "balance_after": self.balance,
        }
        if self.cost.commission_usd_per_lot > 0:
            rec["commission_usd"] = commission
        self.trades.append(rec)
        self._closed_view(self.trades[-1])
        self.pos = None

    def _close_ext(self, p, price, reason, exit_half, exit_slip, exit_time, mfe, mae, note, exit_signal_time,
                   exit_indicators, fraction) -> None:
        """用了新能力（分批平倉、掛單入場）的平倉記帳。盈虧、成本按全部分批合計；點數按開倉手數加權。"""
        price, exit_half = float(price), float(exit_half)
        diff = (price - p.entry_price) * p.dir
        last_usd = diff * self.contract * p.lots
        last_commission = 0.0
        if self.cost.commission_usd_per_lot > 0:
            last_commission = self.cost.commission_usd_per_lot * p.lots
            last_usd -= last_commission
        self.balance += last_usd
        L0 = p.entry_lots
        legs = [(x["lots"], x["price"], x["exit_spread_pips"], x["exit_slippage_pips"], x["pnl_usd"])
                for x in p.partials] + [(p.lots, price, exit_half, float(exit_slip), last_usd)]
        mpp = self.pip * self.contract * L0
        pnl_usd = sum(x[4] for x in legs)
        commission_usd = sum(x.get("commission_usd", 0.0) for x in p.partials) + last_commission
        exit_spread = sum(x[0] * x[2] for x in legs) / L0      # 按手數加權
        exit_slip_w = sum(x[0] * x[3] for x in legs) / L0
        slip_pips = p.entry_slip_pips + exit_slip_w
        cost_pips = p.entry_spread_pips + exit_spread + slip_pips
        pnl_pips = pnl_usd / mpp
        cost_usd = cost_pips * mpp
        if commission_usd > 0:
            cost_pips += commission_usd / mpp
            cost_usd += commission_usd
        rec = {
            "trade_id": p.trade_id, "symbol": self.symbol, "direction": "long" if p.dir > 0 else "short",
            "signal_time": p.signal_time, "entry_time": p.entry_time, "entry_price": p.entry_price,
            "lots": L0, "size_factor": p.size_factor, "initial_stop": p.initial_stop, "initial_target": p.initial_target,
            "stop": p.stop, "target": p.target, "modifications": [dict(m) for m in p.modifications],
            "exit_signal_time": exit_signal_time, "exit_time": exit_time, "exit_price": price,
            "exit_reason": reason, "exit_note": note, "indicators": p.indicators,
            "exit_indicators": dict(exit_indicators or {}), "regime": None,
            "entry_spread_pips": p.entry_spread_pips, "exit_spread_pips": exit_spread,
            "slippage_pips": slip_pips, "cost_pips": cost_pips,
            "spread_cost_usd": (p.entry_spread_pips + exit_spread) * mpp,
            "slippage_usd": slip_pips * mpp,
            "cost_usd": cost_usd,
            "pnl_pips": pnl_pips, "pnl_usd": pnl_usd, "mfe_pips": mfe, "mae_pips": mae,
            "balance_after": self.balance,
        }
        if self.cost.commission_usd_per_lot > 0:
            rec["commission_usd"] = commission_usd
        if p.partials:
            rec["exit_lots"] = p.lots
            rec["avg_exit_price"] = sum(x[0] * x[1] for x in legs) / L0
            rec["partial_exits"] = [dict(x) for x in p.partials]
        if fraction is not None:
            rec["exit_fraction"] = fraction           # 要求分批、但剩下的不足最小手 ⟹ 整筆全平
        if p.entry_order is not None:
            rec["entry_order"] = dict(p.entry_order)
        self.trades.append(rec)
        self._closed_view(rec)
        self.pos = None

    def _closed_view(self, t: dict) -> None:
        v = ClosedTradeView(t["trade_id"], t["direction"], t["signal_time"], t["entry_time"], t["entry_price"],
                            t["exit_time"], t["exit_price"], t["lots"], t["exit_reason"], t["pnl_pips"], t["pnl_usd"],
                            tuple(PartialExitView(x["time"], x["price"], x["lots"], x["pnl_pips"], x["pnl_usd"])
                                  for x in t.get("partial_exits", ())))
        self.closed_views = self.closed_views + (v,)

    def _state(self) -> dict:
        pos = None
        if self.pos is not None:
            p = self.pos
            mfe, mae = self._excursion(p.entry_i, self.cursor, [])
            pos = {"trade_id": p.trade_id, "direction": "long" if p.dir > 0 else "short",
                   "signal_time": p.signal_time, "entry_time": p.entry_time,
                   "entry_price": p.entry_price, "lots": p.lots, "size_factor": p.size_factor,
                   "stop": p.stop, "target": p.target,
                   "initial_stop": p.initial_stop, "initial_target": p.initial_target,
                   "modifications": [dict(m) for m in p.modifications],
                   "indicators": dict(p.indicators), "mfe_pips": mfe, "mae_pips": mae}
            if p.partials:
                pos["entry_lots"] = p.entry_lots
                pos["partial_exits"] = [dict(x) for x in p.partials]
            if p.entry_order is not None:
                pos["entry_order"] = dict(p.entry_order)
        pend = None
        if self.pending is not None:
            ins, T = self.pending
            fields = dict(ins.__dict__)
            for k, dflt in (("fraction", 1.0), ("clear_target", False)):   # 新欄位取默認值時不列，舊狀態逐值不變
                if k in fields and fields[k] == dflt and type(fields[k]) is type(dflt):
                    del fields[k]
            pend = {"kind": self.KIND.get(type(ins), type(ins).__name__.lower()), "signal_time": T, **fields}
        order = None if self.order is None else self._order_record(self.order)
        return {"balance": self.balance, "position": pos, "pending": pend, "order": order,
                "n_closed": len(self.trades)}

    def _params(self) -> dict:
        params = {
            "symbol": self.symbol, "timeframe": self.tf, "start": self.start, "end": self.end,
            "cost_model": self.cost.mode, "spread_pips": self.cost.spread_pips,
            "slippage_pips": self.cost.slippage_pips, "sizing": self.sizing.mode,
            "lots": self.sizing.lots if self.sizing.mode == "fixed" else None,
            "risk_pct": self.sizing.risk_pct if self.sizing.mode == "risk" else None,
            "initial_balance": self.initial_balance,
            "strategy": type(self.strategy).__name__,
            "strategy_params": dict(getattr(self.strategy, "params", {}) or {}),
        }
        # Keep legacy parameter serialization stable when the new costs are disabled.
        if self.cost.commission_usd_per_lot > 0:
            params["commission_usd_per_lot"] = self.cost.commission_usd_per_lot
        if self.cost.trade_through_pips > 0:
            params["trade_through_pips"] = self.cost.trade_through_pips
        return params


def run_backtest(m1: pd.DataFrame, strategy, *, symbol: str, spec: dict, timeframe: str,
                 start=None, end=None, cost: CostModel = CostModel(), sizing: Sizing = Sizing(),
                 initial_balance: float = 10000.0, snapshots=(), segments: dict | None = None,
                 holdout: HoldoutPass | None = None) -> Result:
    """跑一條管道。start 之前的數據只供閘口暖機；end 之後的數據先被丟棄。

    snapshots：額外記錄這些時刻的狀態（處理完 time < 該時刻的 M1 與不晚於它的判定之後）。
    segments：數據分段，默認讀 config/settings.yaml。
    holdout：實際區間 [start, end) 觸及保留段時必須給 HoldoutPass，否則拋 HoldoutError；
      放行會追加一行保留段使用記錄。
    """
    if not math.isfinite(initial_balance) or initial_balance <= 0:
        raise ValueError("初始資金必須為正")
    return _Engine(m1, strategy, symbol=symbol, spec=spec, timeframe=timeframe, start=start,
                   end=end, cost=cost, sizing=sizing, initial_balance=initial_balance,
                   snapshots=snapshots, segments=segments, holdout=holdout).run()
