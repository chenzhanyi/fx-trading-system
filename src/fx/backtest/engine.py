"""回測引擎：以 M1 為最小步，一條管道 = 一個策略 + 一個品種 + 一個判定週期。

時序（T = 判定週期某根 K 線的名義收盤時刻）：
1. 先處理 time < T 的全部 M1（成交、止損止盈），再把閘口時間設為 T、調用策略一次。
2. 指令在 time ≥ T 的第一根 M1 開盤成交/生效；開倉多按 ask_open、空按 bid_open，平倉相反。
3. 持倉期間逐根 M1 查止損止盈（成交那根起）；同根雙觸按止損；開盤已越過止損按開盤價，止盈按止盈價。
4. 數據結束仍持倉 ⟹ 以最後一根 M1 收盤強平（end_of_data）。
兩個判定時刻之間的 M1 用 numpy 批量掃描；策略始終只經閘口取數據。

時刻約定：exit_time 為成交所在 M1 的開盤時刻（觸及型出場在該根內，具體時刻不可知）；
end_of_data 的 exit_time 為最後一根 M1 的收盤時刻。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .costs import CostModel, Sizing, check_spec, floor_lots, size_lots
from .gate import M1_STEP, Gate
from .segments import HoldoutPass, check_run
from .strategy import Close, Context, Modify, Open, PositionView

PX = ("bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close")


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


class _Engine:
    def __init__(self, m1, strategy, *, symbol, spec, timeframe, start, end, cost, sizing,
                 initial_balance, snapshots, segments=None, holdout=None):
        check_spec(symbol, spec)
        self.symbol, self.spec, self.tf = symbol, spec, timeframe
        self.strategy, self.cost, self.sizing = strategy, cost, sizing
        self.pip = float(spec["pip_size"])
        self.contract = float(spec["contract_size"])
        self.slip = cost.slippage_pips * self.pip

        m1 = m1.copy()
        m1["time"] = pd.to_datetime(m1["time"], utc=True).dt.as_unit("ns")
        m1 = m1.sort_values("time", kind="stable").reset_index(drop=True)
        if end is not None:
            end = _utc(end)
            m1 = m1[m1["time"] + M1_STEP <= end].reset_index(drop=True)
        if m1.empty:
            raise ValueError("回測區間內沒有 M1 數據")
        self.end = end if end is not None else m1["time"].iloc[-1] + M1_STEP
        self.start = _utc(start) if start is not None else m1["time"].iloc[0]
        # 保留段守衛：實際回測區間 [start, end) 觸及保留段而沒有顯式放行 ⟹ HoldoutError
        self.holdout_used = check_run(segments, self.start, self.end, holdout,
                                      symbol=symbol, timeframe=timeframe)
        m1 = cost.apply(m1, self.pip)

        self.t = m1["time"].to_numpy("datetime64[ns]").view("int64")
        (self.bo, self.bh, self.bl, self.bc,
         self.ao, self.ah, self.al, self.ac) = (m1[c].to_numpy("float64") for c in PX)
        self.gate = Gate(m1)
        del m1                                       # 引擎只留數組；完整表只在閘口內

        closes = self.gate._closes(timeframe)
        sel = (closes["open_time"] >= self.start) & (closes["close_time"] <= self.end)
        self.decisions = closes.loc[sel, "close_time"].to_numpy("datetime64[ns]").view("int64")
        self.snap_times = sorted({_utc(s).value for s in snapshots})

        self.cursor = int(np.searchsorted(self.t, self.start.value, side="left"))
        self.balance = float(initial_balance)
        self.initial_balance = float(initial_balance)
        self.pos: _Pos | None = None
        self.pending: tuple | None = None            # (指令, 信號時刻)
        self.trades: list[dict] = []
        self.rejects: list[dict] = []
        self.snapshots: dict = {}
        self.n_trades = 0

    # ── 主循環 ──────────────────────────────────────────
    def run(self) -> Result:
        events = [(int(d), 0) for d in self.decisions] + [(s, 1) for s in self.snap_times]
        events.sort()
        for ns, kind in events:
            self._advance(int(np.searchsorted(self.t, ns, side="left")))
            self.gate._set_now(_ts(ns))
            if kind == 0:
                self._decide(_ts(ns))
            else:
                self.snapshots[_ts(ns)] = self._state()
        self._advance(len(self.t))
        final = self._state()
        if self.pos is not None:
            last = len(self.t) - 1
            p = self.pos
            px = float(self.bc[last] if p.dir > 0 else self.ac[last])
            half = (self.ac[last] - self.bc[last]) / 2 / self.pip
            self._close(last, px, "end_of_data", half, 0.0, _ts(self.t[last]) + M1_STEP,
                        extra=None, full_last=True)
        return Result(self.trades, self.rejects, final, self.snapshots, self._params(),
                      self.balance, len(self.decisions))

    def _advance(self, j: int) -> None:
        """處理 [cursor, j) 的 M1。"""
        i = self.cursor
        if i >= j:
            return
        if self.pending is not None:
            self._fill_pending(i)
        if self.pos is not None:
            self._scan(i, j)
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
                                p.lots, p.stop, p.target, diff / self.pip)
        ctx = Context(self.gate, self.symbol, self.tf, view, self.balance + upnl_usd,
                      self.spec.get("digits"))
        ins = self.strategy.on_bar(ctx)
        if ins is None:
            return
        if not isinstance(ins, (Open, Modify, Close)):
            raise TypeError(f"策略返回了未知指令 {ins!r}")
        why = None
        if self.pending is not None:
            why = "已有待成交指令"
        elif isinstance(ins, Open) and self.pos is not None:
            why = "已有持倉"
        elif not isinstance(ins, Open) and self.pos is None:
            why = "無持倉"
        if why:
            self._reject(ins, T, None, why)
        else:
            self.pending = (ins, T)

    def _reject(self, ins, T, bar_time, why) -> None:
        r = {"signal_time": T, "bar_time": bar_time, "kind": type(ins).__name__.lower(),
             "direction": getattr(ins, "direction", None), "reason": why}
        self.rejects.append(r)

    # ── 成交 ────────────────────────────────────────────
    def _fill_pending(self, i: int) -> None:
        ins, T = self.pending
        self.pending = None
        bar_time = _ts(self.t[i])
        half = float((self.ao[i] - self.bo[i]) / 2 / self.pip)
        if isinstance(ins, Open):
            d = 1 if ins.direction == "long" else -1
            price = float(self.ao[i] + self.slip if d > 0 else self.bo[i] - self.slip)
            stop, tgt = float(ins.stop), (None if ins.target is None else float(ins.target))
            if (stop - price) * d >= 0:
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
                            dict(ins.indicators), half, self.cost.slippage_pips, size_factor=sf)
        elif isinstance(ins, Modify):
            p = self.pos
            for name, new in (("stop", ins.stop), ("target", ins.target)):
                if new is None:
                    continue
                old = getattr(p, name)
                setattr(p, name, float(new))
                p.modifications.append({"signal_time": T, "time": bar_time, "field": name,
                                        "old": old, "new": float(new)})
        else:
            p = self.pos
            price = float(self.bo[i] - self.slip if p.dir > 0 else self.ao[i] + self.slip)
            self._close(i, price, "signal_close", half, self.cost.slippage_pips, bar_time,
                        extra=[], note=ins.reason, exit_signal_time=T, exit_indicators=dict(ins.indicators))

    def _scan(self, i: int, j: int) -> None:
        """批量查 [i, j) 內第一根觸及止損或止盈的 M1。"""
        p = self.pos
        if p.dir > 0:
            sl = self.bl[i:j] <= p.stop
            tp = self.bh[i:j] >= p.target if p.target is not None else None
        else:
            sl = self.ah[i:j] >= p.stop
            tp = self.al[i:j] <= p.target if p.target is not None else None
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
               full_last=False, note="", exit_signal_time=None, exit_indicators=None) -> None:
        p = self.pos
        if full_last:
            mfe, mae = self._excursion(p.entry_i, idx + 1, [])
        else:
            op = self.bo[idx] if p.dir > 0 else self.ao[idx]
            mfe, mae = self._excursion(p.entry_i, idx, [op, *extra])
        price, exit_half = float(price), float(exit_half)
        diff = (price - p.entry_price) * p.dir
        money_per_pip = self.pip * self.contract * p.lots
        pnl_usd = diff * self.contract * p.lots
        slip_pips = p.entry_slip_pips + exit_slip
        cost_pips = p.entry_spread_pips + exit_half + slip_pips
        self.balance += pnl_usd
        self.trades.append({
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
            "slippage_usd": slip_pips * money_per_pip, "cost_usd": cost_pips * money_per_pip,
            "pnl_pips": diff / self.pip, "pnl_usd": pnl_usd, "mfe_pips": mfe, "mae_pips": mae,
            "balance_after": self.balance,
        })
        self.pos = None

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
        pend = None
        if self.pending is not None:
            ins, T = self.pending
            pend = {"kind": type(ins).__name__.lower(), "signal_time": T, **ins.__dict__}
        return {"balance": self.balance, "position": pos, "pending": pend}

    def _params(self) -> dict:
        return {
            "symbol": self.symbol, "timeframe": self.tf, "start": self.start, "end": self.end,
            "cost_model": self.cost.mode, "spread_pips": self.cost.spread_pips,
            "slippage_pips": self.cost.slippage_pips, "sizing": self.sizing.mode,
            "lots": self.sizing.lots if self.sizing.mode == "fixed" else None,
            "risk_pct": self.sizing.risk_pct if self.sizing.mode == "risk" else None,
            "initial_balance": self.initial_balance,
            "strategy": type(self.strategy).__name__,
            "strategy_params": dict(getattr(self.strategy, "params", {}) or {}),
        }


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
