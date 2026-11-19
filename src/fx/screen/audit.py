"""Content-addressed, read-only evidence for paired screening acceptance runs.

This module deliberately has no scoring, dispatch, cache, ledger, or filesystem
side effects.  Callers pass the native result and scorer record they already
obtained; this module canonicalizes and compares their evidence.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
import math
from typing import Any

import pandas as pd


TRADE_AUDIT_SCHEMA = "fx-screen-trades-v1"
CANONICALIZATION = "sorted-json-utc-iso-v1"
CAPTURE_SCHEMA = "fx-screen-paired-capture-v1"


def _native(value: Any) -> Any:
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("audit record object keys must be strings")
        return {key: _native(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_native(item) for item in value]
    if isinstance(value, (pd.Timestamp, datetime)):
        stamp = pd.Timestamp(value)
        if stamp.tzinfo is None:
            raise ValueError("audit timestamps must include a timezone")
        return stamp.tz_convert("UTC").isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "item") and callable(value.item):
        return _native(value.item())
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("audit numeric values must be finite")
        return value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise TypeError(f"unsupported audit value: {type(value).__name__}")


def canonical_trade_records(trades: list[dict]) -> list[dict]:
    """Return full trade records in stable close-time order without dropping fields."""
    if not isinstance(trades, list) or any(not isinstance(row, dict) for row in trades):
        raise ValueError("trades must be a list of objects")
    rows = [_native(row) for row in trades]
    required = {"entry_time", "exit_time", "direction", "lots", "pnl_pips", "pnl_usd",
                "exit_reason", "entry_price", "exit_price", "initial_stop", "stop", "partial_exits"}
    for row in rows:
        missing = required - row.keys()
        missing.discard("partial_exits")
        if missing:
            raise ValueError(f"full trade audit record missing fields: {', '.join(sorted(missing))}")
        row.setdefault("partial_exits", [])
        for field in ("entry_time", "exit_time"):
            stamp = pd.Timestamp(row[field])
            if stamp.tzinfo is None or pd.isna(stamp):
                raise ValueError(f"{field} must be a valid timezone-aware timestamp")
            row[field] = stamp.tz_convert("UTC").isoformat()
        if not isinstance(row["partial_exits"], list):
            raise ValueError("partial_exits must be a list")
    rows.sort(key=lambda row: (row["exit_time"], row["entry_time"],
                               str(row.get("trade_id", ""))))
    return rows


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(_native(value), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def trade_digest(trades: list[dict]) -> tuple[list[dict], str]:
    records = canonical_trade_records(trades)
    return records, hashlib.sha256(canonical_json_bytes(records)).hexdigest()


def make_trade_audit(trades: list[dict]) -> dict:
    rows, digest = trade_digest(trades)
    return {"schema": TRADE_AUDIT_SCHEMA, "canonicalization": CANONICALIZATION,
            "trade_count": len(rows), "canonical_trades": rows, "trades_sha256": digest}


def validate_trade_audit(value: dict) -> dict:
    if not isinstance(value, dict) or value.get("schema") != TRADE_AUDIT_SCHEMA:
        raise ValueError("unsupported trade audit schema")
    if value.get("canonicalization") != CANONICALIZATION:
        raise ValueError("unsupported trade canonicalization")
    records, digest = trade_digest(value.get("canonical_trades"))
    if records != value.get("canonical_trades") or digest != value.get("trades_sha256"):
        raise ValueError("trade audit digest or canonical form mismatch")
    if value.get("trade_count") != len(records):
        raise ValueError("trade audit count mismatch")
    return value


def _semantic(value: Any) -> Any:
    """Remove run-local fields while retaining every input and gate value."""
    if isinstance(value, dict):
        return {key: _semantic(child) for key, child in sorted(value.items())
                if key not in {"seconds", "elapsed_seconds", "run_seconds", "cached", "run_id",
                               "started_at", "finished_at", "captured_at", "screened_at",
                               "host_id", "host_label", "code_dir", "data_dir", "label",
                               "cacheable", "audit_full_trades", "system_combined", "deps_combined"}}
    if isinstance(value, list):
        return [_semantic(child) for child in value]
    return _native(value)


def compare_captures(captures: dict[str, dict], *, expected_identity: dict | None = None) -> dict:
    """Compare before/after/home captures; differences are returned, never hidden."""
    roles = ("before", "after", "home")
    if set(captures) != set(roles):
        raise ValueError("captures must contain exactly before, after, and home")
    after_system = (captures["after"].get("identity") or {}).get("system_sha256")
    home_system = (captures["home"].get("identity") or {}).get("system_sha256")
    if not isinstance(after_system, str) or not after_system or after_system != home_system:
        raise ValueError("after and home system SHA256 identities differ")
    for role, capture in captures.items():
        if not isinstance(capture, dict) or capture.get("schema") != CAPTURE_SCHEMA:
            raise ValueError(f"{role} capture schema is invalid")
        if capture.get("role") != role:
            raise ValueError(f"{role} capture role label is invalid")
        identity = capture.get("identity") or {}
        if not isinstance(identity, dict) or not identity:
            raise ValueError(f"{role} capture is missing identity")
        if expected_identity and any(identity.get(key) != value for key, value in expected_identity.items()):
            raise ValueError(f"{role} capture identity differs from the expected identity")
        for run in (capture.get("runs") or {}).values():
            validate_trade_audit(run.get("trade_audit"))
        market = capture.get("market_files") or {}
        if market.get("mode") != "market_cache_only":
            raise ValueError(f"{role} capture does not prove market_cache_only mode")
        if role == "home":
            for key, home_run in (capture.get("runs") or {}).items():
                proof = home_run.get("remote_evidence")
                if not isinstance(proof, dict) or proof.get("market_cache_only") is not True:
                    raise ValueError(f"home run {key} is missing remote market-cache-only evidence")
                if proof.get("m1_bytes_uploaded") != 0 or proof.get("m1_objects_uploaded") != 0:
                    raise ValueError(f"home run {key} does not prove zero M1 upload")
                if not proof.get("worker_id"):
                    raise ValueError(f"home run {key} is missing worker identity")
                if proof.get("source") != "coordinator_transport_accounting":
                    raise ValueError(f"home run {key} has no coordinator-side transport accounting")
                expected = sorted((row["year"], row["sha256"]) for row in market.get("files", []))
                received = sorted((row["year"], row["sha256"]) for row in proof.get("market_files", []))
                if expected != received:
                    raise ValueError(f"home run {key} transport evidence differs from the market SHA manifest")
                envelope = home_run.get("raw_result_envelope")
                if (not isinstance(envelope, dict) or envelope.get("sha256") != proof.get("raw_envelope_sha256")
                        or envelope.get("manifest_sha256") != proof.get("manifest_sha256")
                        or envelope.get("result_sha256") != proof.get("result_sha256")):
                    raise ValueError(f"home run {key} has no matching raw result envelope receipt")

    def select(capture):
        runs = {}
        for key, row in sorted(capture["runs"].items()):
            result = row.get("result") or {}
            runs[key] = {"trades_sha256": row["trade_audit"]["trades_sha256"],
                         "trade_count": row["trade_audit"]["trade_count"],
                         "result": {field: value for field, value in result.items()
                                    if field not in {"seconds", "cached", "remote_evidence", "trade_audit"}}}
        identity = capture.get("identity") or {}
        stable_identity = {key: value for key, value in identity.items()
                           if key not in {"system_sha256", "project_root", "source_record_sha256"}}
        return _semantic({"identity": stable_identity,
                          "run_specs": capture.get("run_specs"),
                          "market_files": capture.get("market_files"),
                          "runs": runs,
                          "gates": capture.get("gates"),
                          "score_summary": capture.get("score_summary"),
                          "official_record_check": capture.get("official_record_check")})

    selected = {role: select(captures[role]) for role in roles}
    baseline = selected["before"]
    matches = {role: (selected[role] == baseline) for role in ("after", "home")}
    diffs = {}
    for role in roles[1:]:
        if selected[role] != baseline:
            diffs[role] = {key: {"before": baseline.get(key), "candidate": selected[role].get(key)}
                           for key in baseline if baseline.get(key) != selected[role].get(key)}
    return {"schema": "fx-screen-paired-comparison-v1", "matches_before": matches,
            "all_match": all(matches.values()), "differences": diffs,
            "capture_sha256": {role: hashlib.sha256(canonical_json_bytes(captures[role])).hexdigest()
                               for role in roles}}
