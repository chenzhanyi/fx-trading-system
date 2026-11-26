"""Advance the shared execution engine without closing positions at each poll."""
from __future__ import annotations

import numbers

import pandas as pd

from ..backtest import CostModel, Sizing
from ..backtest.engine import PX, _Engine
from ..backtest.gate import M1_STEP

BAR_COLUMNS = ("time", *PX, "volume", "source", "backfill", "recv_time", "ask_rule",
               "ask_spread_pts", "ask_reference_n", "ask_reference_sessions", "point", "digits",
               "ask_provenance", "ask_reference_bucket", "ask_observation_start_utc",
               "ask_observation_end_utc", "ask_profile_sha256")


class IncrementalAuditError(RuntimeError):
    """Fail closed when the incremental path differs from the reference engine."""

    PREFIX = "incremental_bars_audit_mismatch:"

    def __init__(self, detail):
        super().__init__(f"{self.PREFIX} {detail}")


def incremental_options(config):
    """Read strict opt-in settings without coercing malformed config values."""
    enabled = config.get("incremental_bars", False)
    every = config.get("incremental_bars_audit_every", 0)
    if type(enabled) is not bool:
        raise ValueError("incremental_bars 必須為布林值")
    if isinstance(every, bool) or not isinstance(every, numbers.Integral) or every < 0:
        raise ValueError("incremental_bars_audit_every 必須為非負整數")
    return enabled, int(every)


def make_execution(config, strategy):
    enabled, audit_every = incremental_options(config)
    if enabled:
        from .incremental import IncrementalExecution
        rounds = config.get("incremental_bars_audit_rounds", 0)
        if isinstance(rounds, bool) or not isinstance(rounds, numbers.Integral) or rounds < 0:
            raise ValueError("incremental_bars_audit_rounds 必須為非負整數")
        return IncrementalExecution(config, strategy, audit_every=audit_every,
                                    audit_rounds=int(rounds))
    return ForwardExecution(config, strategy)


class ForwardExecution(_Engine):
    def __init__(self, config, strategy):
        self._init_execution(strategy, config["symbol"], config["spec"], config["timeframe"],
                             pd.Timestamp(config["start"]), CostModel(**config["cost"]),
                             Sizing(**config["sizing"]), config["initial_balance"])
        self.cursor = 0
        self.end = self.start
        self.n_decisions = 0

    def advance(self, market: pd.DataFrame):
        """market contains the unchanged input prefix and the newly admitted closed bars."""
        end = market["time"].iloc[-1] + M1_STEP
        if end <= self.end:
            raise ValueError("影子行情必須推進")
        previous_end = self.end
        self._set_market(market, end)
        if previous_end == self.start:
            self.cursor = int(market["time"].searchsorted(self.start))
        closes = self.gate._closes(self.tf)
        mask = ((closes["open_time"] >= self.start) & (closes["close_time"] > previous_end)
                & (closes["close_time"] <= end))
        decisions = closes.loc[mask, "close_time"].astype("int64").to_numpy()
        self._process(decisions)
        self.n_decisions += len(decisions)

    def snapshot(self):
        state = self._state()
        equity = self.balance
        if self.pos is not None:
            p = self.pos
            mark = self.bc[self.cursor - 1] if p.dir > 0 else self.ac[self.cursor - 1]
            equity += float((mark - p.entry_price) * p.dir * self.contract * p.lots)
        return {**state, "equity": equity, "n_decisions": self.n_decisions}

    def ledgers(self):
        return {"trades": self.trades, "orders": self.orders, "rejects": self.rejects}
