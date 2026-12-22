"""Read settled-balance evidence for a single optimization case without changing old receipts."""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path

import pandas as pd

from ..backtest.simulation import first_balance_depletion
from .api import RUN_ID_RE, _file_stat_signature


@lru_cache(maxsize=512)
def _legacy_depletion(run, tag, code, symbol, timeframe, start, end, n_trades, params_stat, trades_stat):
    # File identities are part of the cache key. Only the event is retained between requests.
    params = json.loads((run / "params.json").read_bytes())
    if (not isinstance(params, dict) or params.get("run_id") != run.name or params.get("tag") != tag
            or params.get("strategy_key") != code or params.get("timeframe") != timeframe
            or params.get("symbol") != symbol or params.get("holdout") is not False
            or params.get("segment") not in (None, "tune") or params.get("entrypoint") != "optimize"
            or pd.to_datetime(params.get("start"), utc=True) != pd.to_datetime(start, utc=True)
            or pd.to_datetime(params.get("end"), utc=True) != pd.to_datetime(end, utc=True)):
        return None
    trades = json.loads((run / "trades.json").read_bytes())
    if (not isinstance(trades, list) or len(trades) != n_trades
            or _file_stat_signature((run / "params.json").stat()) != params_stat
            or _file_stat_signature((run / "trades.json").stat()) != trades_stat):
        return None
    return first_balance_depletion(trades)


def case_depletion(runs_dir, batch, case):
    """Old runs need a matching original ledger. A rounded drawdown does not prove insolvency."""
    summary = case.get("summary") or {}
    if case.get("status") != "done" or not isinstance(summary, dict):
        return None
    if "balance_depletion" in summary:
        return summary["balance_depletion"]
    run_id = case.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        return None
    run = Path(runs_dir) / run_id
    params, trades = run / "params.json", run / "trades.json"
    try:
        if params.resolve() != params or trades.resolve() != trades:
            return None
        request = case["request"]
        event = _legacy_depletion(run, f"opt-{batch['id']}-{case['id']}", batch["strategy"],
                                  request["symbol"], case["tf"], batch["start"], batch["end"],
                                  summary["n_trades"], _file_stat_signature(params.stat()),
                                  _file_stat_signature(trades.stat()))
        return dict(event) if event is not None else None
    except (KeyError, OSError, ValueError, TypeError, OverflowError):
        return None
