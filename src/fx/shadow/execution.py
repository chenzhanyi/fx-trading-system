"""Advance the shared execution engine without closing positions at each poll."""
from __future__ import annotations

import pandas as pd

from ..backtest import CostModel, Sizing
from ..backtest.engine import PX, _Engine
from ..backtest.gate import M1_STEP

BAR_COLUMNS = ("time", *PX, "volume", "source", "backfill", "recv_time", "ask_rule",
               "ask_spread_pts", "ask_reference_n", "ask_reference_sessions", "point", "digits",
               "ask_provenance", "ask_reference_bucket", "ask_observation_start_utc",
               "ask_observation_end_utc", "ask_profile_sha256")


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
