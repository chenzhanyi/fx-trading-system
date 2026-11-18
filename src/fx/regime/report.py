"""Join strategy trades to price-only regime labels and summarize each group."""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np
import pandas as pd


def report_window(config: dict, *, v2_active: bool = False, active_ruleset_id: str | None = None,
                  classification: str | None = None):
    if v2_active:
        expected = config["report"]["after_screen_v2_activation"]["require_active_ruleset"]
        if active_ruleset_id != expected or classification != "A":
            raise ValueError(f"nine-year regime report requires a matching active {expected} A record")
        window = config["report"]["after_screen_v2_activation"]
    else:
        window = config["report"]["initial_window"]
    return pd.Timestamp(window["start"]), pd.Timestamp(window["end_exclusive"])


def _trade_ids(trades: list[dict]) -> list[str]:
    encoded = [json.dumps(t, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
               for t in trades]
    counts: dict[str, int] = {}
    result = []
    for row in encoded:
        digest = hashlib.sha256(row.encode("utf-8")).hexdigest()
        occurrence = counts.get(digest, 0)
        counts[digest] = occurrence + 1
        result.append(f"{digest}:{occurrence:08d}")
    return result


def build_report(trades: list[dict], labels: pd.DataFrame, *, strategy: str, symbol: str,
                 timeframe: str, symbol_spec: dict, lots: float, start, end) -> dict:
    """Pure per-strategy report. Unlabeled trades remain in an explicit group."""
    a, b = pd.Timestamp(start), pd.Timestamp(end)
    a = a.tz_localize("UTC") if a.tzinfo is None else a.tz_convert("UTC")
    b = b.tz_localize("UTC") if b.tzinfo is None else b.tz_convert("UTC")
    if not a < b:
        raise ValueError("report period must be a nonempty UTC half-open interval")
    frame = pd.DataFrame(trades).copy()
    required = {"entry_time", "exit_time", "pnl_usd"}
    if frame.empty:
        return {"strategy": strategy, "symbol": symbol, "timeframe": timeframe,
                "range": [a.isoformat(), b.isoformat()], "trade_count": 0, "groups": [],
                "reconciliation": {"trades_in_window": 0, "trades_in_groups": 0,
                                   "unlabeled_trades": 0}}
    if not required <= set(frame.columns):
        raise ValueError(f"trade records missing fields {sorted(required - set(frame.columns))}")
    # Recent parquet engines may materialize trade timestamps at microsecond
    # resolution while label CSVs arrive at nanosecond resolution. merge_asof
    # requires matching datetime dtypes, so normalize both sides explicitly.
    frame["entry_time"] = pd.to_datetime(frame["entry_time"], utc=True).dt.as_unit("ns")
    frame["exit_time"] = pd.to_datetime(frame["exit_time"], utc=True).dt.as_unit("ns")
    frame = frame.loc[(frame["entry_time"] >= a) & (frame["entry_time"] < b)].copy()
    if "exit_reason" not in frame:
        raise ValueError("trade records missing exit_reason for exclusive-end validation")
    invalid_exits = (frame["exit_time"] > b) | ((frame["exit_time"] == b) & frame["exit_reason"].ne("end_of_data"))
    if invalid_exits.any():
        raise ValueError("trade exit is outside the permitted half-open report interval")
    if frame.empty:
        return {"strategy": strategy, "symbol": symbol, "timeframe": timeframe,
                "range": [a.isoformat(), b.isoformat()], "trade_count": 0, "groups": [],
                "reconciliation": {"trades_in_window": 0, "trades_in_groups": 0}}
    frame["_trade_id"] = _trade_ids(frame.drop(columns=[]).to_dict("records"))
    frame = frame.sort_values(["entry_time", "exit_time", "_trade_id"], kind="stable")

    label_columns = ["close_time", "quadrant", "session", "quality_reason"]
    missing = set(label_columns) - set(labels.columns)
    if missing:
        raise ValueError(f"label records missing fields {sorted(missing)}")
    right = labels[label_columns].copy()
    right["close_time"] = pd.to_datetime(right["close_time"], utc=True).dt.as_unit("ns")
    right = right.loc[(right["close_time"] >= a) & (right["close_time"] < b)]
    right = right.sort_values("close_time", kind="stable")
    if right.empty:
        joined = frame.copy()
        joined["close_time"] = pd.NaT
        joined["quadrant"] = None
        joined["session"] = None
        joined["quality_reason"] = None
    else:
        joined = pd.merge_asof(frame, right, left_on="entry_time", right_on="close_time", direction="backward",
                               allow_exact_matches=True)
    # merge_asof uses the exact latest completed bar even if that row has null labels;
    # nulls are not skipped in favor of an older regime.
    joined["quadrant"] = joined["quadrant"].fillna("unlabeled")
    joined["session"] = joined["session"].fillna("unknown")
    per_pip = float(symbol_spec["pip_size"]) * float(symbol_spec["contract_size"]) * float(lots)
    if per_pip <= 0 or not math.isfinite(per_pip):
        raise ValueError("invalid fixed-lot pip value")
    joined["weighted_pips"] = pd.to_numeric(joined["pnl_usd"], errors="coerce") / per_pip
    if not np.isfinite(joined["weighted_pips"].to_numpy(dtype=float)).all():
        raise ValueError("trade PnL must be finite")
    joined["win"] = joined["weighted_pips"] > 0
    rows = []
    for (quadrant, session), group in joined.groupby(["quadrant", "session"], dropna=False, sort=True):
        group = group.sort_values(["exit_time", "entry_time", "_trade_id"], kind="stable")
        curve = group["weighted_pips"].to_numpy(dtype=float).cumsum()
        peaks = np.maximum.accumulate(np.r_[0.0, curve])[1:]
        max_dd = float(np.max(peaks - curve)) if len(curve) else 0.0
        rows.append({"quadrant": str(quadrant), "session": str(session), "trade_count": int(len(group)),
                     "win_rate": float(group["win"].mean()),
                     "weighted_expectancy_pips": float(group["weighted_pips"].mean()),
                     "max_drawdown_pips": max_dd})
    return {"strategy": strategy, "symbol": symbol, "timeframe": timeframe,
            "range": [a.isoformat(), b.isoformat()], "trade_count": int(len(joined)), "groups": rows,
            "reconciliation": {"trades_in_window": int(len(frame)),
                               "trades_in_groups": int(sum(r["trade_count"] for r in rows)),
                               "unlabeled_trades": int((joined["quadrant"] == "unlabeled").sum())}}
