"""Historical account simulation. Shadow execution uses the frozen matching engine directly."""
from __future__ import annotations

import math

import pandas as pd

from .costs import CostModel, Sizing
from .engine import Result, _Engine, _ts
from .segments import HoldoutPass


DEPLETION_MESSAGE = "模擬餘額已耗盡，此組不可採用。"
BALANCE_POLICY = "stop_on_nonpositive_settled_balance_v1"


def _depletion_event(time, balance, trade_id, *, partial):
    return {"time": time.isoformat() if isinstance(time, pd.Timestamp) else time,
            "balance": float(balance), "trade_id": trade_id, "partial_exit": partial}


def first_balance_depletion(trades):
    """Read direct evidence from an existing trade ledger, including earlier partial settlements."""
    if not isinstance(trades, (list, tuple)):
        return None
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        parts = trade.get("partial_exits")
        for partial in parts if isinstance(parts, (list, tuple)) else ():
            if isinstance(partial, dict):
                balance = partial.get("balance_after")
                if type(balance) in (float, int) and math.isfinite(balance) and balance <= 0:
                    return _depletion_event(partial.get("time"), balance, trade.get("trade_id"), partial=True)
        balance = trade.get("balance_after")
        if type(balance) in (float, int) and math.isfinite(balance) and balance <= 0:
            return _depletion_event(trade.get("exit_time"), balance, trade.get("trade_id"), partial=False)
    return None


class _BalanceDepleted(Exception):
    """End either the in-memory or the disk-backed event loop after the final settlement."""


class _SimulationEngine(_Engine):
    def run(self) -> Result:
        self._depletion = None
        self._evaluated_decisions = 0
        try:
            return super().run()
        except _BalanceDepleted:
            # A truncation check can request a snapshot after trading stopped. Every such
            # snapshot is the settled flat state, including at the decision that saw the loss.
            for ns in self.snap_times:
                time = _ts(ns)
                if time not in self.snapshots:
                    self.snapshots[time] = self._state()
            return Result(self.trades, self.rejects, self._state(), self.snapshots, self._params(),
                          self.balance, self._evaluated_decisions, self.orders)

    def _decide(self, time):
        self._evaluated_decisions += 1
        super()._decide(time)

    def _advance(self, end):
        super()._advance(end)
        if self._depletion is not None:
            raise _BalanceDepleted

    def _stop_trading(self, time, trade_id, *, partial):
        if self._depletion is not None:
            return
        self._depletion = _depletion_event(time, self.balance, trade_id, partial=partial)
        if self.pending is not None:
            instruction, signal_time = self.pending
            self._reject(instruction, signal_time, time, DEPLETION_MESSAGE)
            self.pending = None
        if self.order is not None:
            self._end_order("cancelled", time, note=DEPLETION_MESSAGE)

    def _partial(self, i, price, part, exit_half, signal_time, instruction):
        super()._partial(i, price, part, exit_half, signal_time, instruction)
        if self.balance <= 0:
            time = _ts(self.t[i])
            self._stop_trading(time, self.pos.trade_id, partial=True)
            # The partial exit just traded at this M1 open. Settle the remainder at that
            # same executable price, with the usual per-lot commission on both portions.
            self._close(i, price, "balance_depleted", exit_half, self.cost.slippage_pips,
                        time, extra=[], note="分批平倉後模擬餘額耗盡，結清剩餘持倉")

    def _closed_view(self, trade):
        super()._closed_view(trade)
        if self.balance <= 0:
            self._stop_trading(trade["exit_time"], trade["trade_id"], partial=False)
            trade["balance_depletion"] = self._depletion

    def _state(self):
        state = super()._state()
        if self._depletion is not None:
            state["balance_depletion"] = dict(self._depletion)
        return state


def run_backtest(m1: pd.DataFrame, strategy, *, symbol: str, spec: dict, timeframe: str,
                 start=None, end=None, cost: CostModel = CostModel(), sizing: Sizing = Sizing(),
                 initial_balance: float = 10000.0, snapshots=(), segments: dict | None = None,
                 holdout: HoldoutPass | None = None) -> Result:
    """Simulate one account until the end of the requested interval or its first nonpositive balance."""
    if not math.isfinite(initial_balance) or initial_balance <= 0:
        raise ValueError("初始資金必須為正")
    return _SimulationEngine(m1, strategy, symbol=symbol, spec=spec, timeframe=timeframe,
                             start=start, end=end, cost=cost, sizing=sizing, initial_balance=initial_balance,
                             snapshots=snapshots, segments=segments, holdout=holdout).run()
