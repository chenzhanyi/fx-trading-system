"""Narrow, evidence-bound authorization for chart-only replay across screen builds.

This does not relax RunSpec cache keys or screening dispatch. A receipt authorizes
one frozen code/sheet, one pre-2024 interval, one before/after system pair and the
same M1 byte files; the replay must then reproduce the stored full-trade digest.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .audit import validate_trade_audit


SCHEMA = "fx-screen-chart-compat-v1"
COMPACT_TRADE_SCHEMA = "fx-screen-compact-trades-v1"
COMPACT_CANONICALIZATION = "exit-entry-tradeid-sorted-json-utc-v1"
PINNED_MANIFEST_SHA256 = "4ac7a4ef49cb4938f2e1d6a0f078923e12a5d0def9b13a835f44bff7db45ed3d"
_CHART_CUTOFF = "2024-01-01T00:00:00Z"


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _utc(value) -> str:
    import pandas as pd
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("chart compatibility timestamps must be timezone-aware")
    return stamp.tz_convert("UTC").isoformat().replace("+00:00", "Z")


def _validate_period(spec, period: dict) -> None:
    import pandas as pd
    if not isinstance(period, dict) or not period.get("start") or not period.get("end_exclusive"):
        raise ValueError("chart compatibility period is incomplete")
    start, end = _utc(period["start"]), _utc(period["end_exclusive"])
    spec_start, spec_end = _utc(spec.start), _utc(spec.end)
    if start != spec_start or end != spec_end:
        raise ValueError("chart compatibility period must exactly match the RunSpec interval")
    if pd.Timestamp(start) >= pd.Timestamp(end) or pd.Timestamp(end) > pd.Timestamp(_CHART_CUTOFF):
        raise ValueError("chart compatibility interval must end by 2024-01-01T00:00:00Z")


def _market_files(spec) -> list[dict]:
    import pandas as pd
    start, end = _utc(spec.start), _utc(spec.end)
    if pd.Timestamp(start) >= pd.Timestamp(end) or pd.Timestamp(end) > pd.Timestamp(_CHART_CUTOFF):
        raise ValueError("chart compatibility RunSpec cannot read market data at or after 2024")
    years = tuple(int(year) for year in spec.data_years())
    if any(year >= 2024 for year in years):
        raise ValueError("chart compatibility market file access is capped before 2024")
    root = Path(spec.data_dir) / "m1" / spec.symbol
    out = []
    for year in years:
        path = root / f"{year}.parquet"
        try:
            digest = _sha(path.read_bytes())
        except OSError:
            out.append({"year": year, "status": "missing", "sha256": None})
            continue
        out.append({"year": year, "status": "present", "sha256": digest})
    return out


def manifest_sha256(manifest: dict) -> str:
    body = dict(manifest)
    body.pop("manifest_sha256", None)
    return _sha(_canonical(body))


def make_manifest(entries: list[dict]) -> dict:
    body = {"schema": SCHEMA, "entries": entries}
    return {**body, "manifest_sha256": manifest_sha256(body)}


def make_entry(*, code: str, record: dict, period: dict, freeze_path: Path, spec,
               old_system_sha256: str, new_system_sha256: str,
               baseline_trade_audit: dict, baseline_cache_sha256: str | None = None) -> dict:
    """Seal one recorded full-trade baseline; future replay must reproduce it exactly."""
    if (isinstance(baseline_trade_audit, dict)
            and baseline_trade_audit.get("schema") == "fx-screen-trades-v1"):
        baseline = validate_trade_audit(baseline_trade_audit)
        trade_sha, trade_count = baseline["trades_sha256"], baseline["trade_count"]
        trade_schema, canonicalization = baseline["schema"], baseline["canonicalization"]
    else:
        compact = baseline_trade_audit.get("trades") if isinstance(baseline_trade_audit, dict) else baseline_trade_audit
        rows = canonical_compact_trades(compact)
        trade_sha, trade_count = _sha(_canonical(rows)), len(rows)
        trade_schema, canonicalization = COMPACT_TRADE_SCHEMA, COMPACT_CANONICALIZATION
    _validate_period(spec, period)
    market_files = _market_files(spec)
    if not market_files or not any(item["status"] == "present" for item in market_files):
        raise ValueError("compatibility proof requires SHA-verified M1 files for every warmup year")
    if not isinstance(old_system_sha256, str) or len(old_system_sha256) != 64:
        raise ValueError("old system SHA-256 is invalid")
    if not isinstance(new_system_sha256, str) or len(new_system_sha256) != 64:
        raise ValueError("new system SHA-256 is invalid")
    if baseline_cache_sha256 is not None and (not isinstance(baseline_cache_sha256, str)
            or len(baseline_cache_sha256) != 64 or any(c not in "0123456789abcdef" for c in baseline_cache_sha256)):
        raise ValueError("baseline cache SHA-256 is invalid")
    return {"code": code, "version": record.get("version"),
            "code_sha256": record.get("code_sha256"), "sheet_sha256": record.get("sheet_sha256"),
            "freeze_sha256": _sha(Path(freeze_path).read_bytes()),
            "old_system_sha256": old_system_sha256, "new_system_sha256": new_system_sha256,
            "period": {"id": period["id"], "start": period["start"],
                       "end_exclusive": period["end_exclusive"]},
            "market_files": market_files, "trades_sha256": trade_sha,
            "trade_count": trade_count, "trade_schema": trade_schema,
            "trade_canonicalization": canonicalization,
            "baseline_cache_sha256": baseline_cache_sha256}


def replay_receipt(app, code: str, record: dict, target, period: dict, freeze_path: Path,
                   spec, current_system_sha256: str) -> dict | None:
    """Return the one exact receipt authorizing this replay, or fail closed."""
    if not isinstance(PINNED_MANIFEST_SHA256, str) or len(PINNED_MANIFEST_SHA256) != 64:
        return None
    from ..data import config as data_config

    path = Path(getattr(app, "chart_compat_path", data_config.CONFIG_DIR / "screen-chart-compatibility.json"))
    if path.is_symlink() or not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    digest = manifest_sha256(manifest) if isinstance(manifest, dict) else None
    if (not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA
            or manifest.get("manifest_sha256") != digest
            or digest != PINNED_MANIFEST_SHA256 or not isinstance(manifest.get("entries"), list)):
        return None
    try:
        freeze_sha = _sha(freeze_path.read_bytes())
        old_system = (record.get("system_sha256") or {}).get("combined")
        expected_period = {"id": period["id"], "start": period["start"],
                           "end_exclusive": period["end_exclusive"]}
        _validate_period(spec, period)
        market_files = _market_files(spec)
    except (OSError, KeyError, TypeError, ValueError):
        return None
    if not market_files or not any(item["status"] == "present" for item in market_files):
        return None
    candidates = [entry for entry in manifest["entries"] if isinstance(entry, dict)
                  and entry.get("code") == code
                  and entry.get("version") == record.get("version")
                  and entry.get("code_sha256") == record.get("code_sha256")
                  and entry.get("sheet_sha256") == record.get("sheet_sha256")
                  and entry.get("freeze_sha256") == freeze_sha
                  and entry.get("old_system_sha256") == old_system
                  and entry.get("new_system_sha256") == current_system_sha256
                  and entry.get("period") == expected_period
                  and entry.get("market_files") == market_files]
    return candidates[0] if len(candidates) == 1 else None


def verify_replay(result: dict, receipt: dict) -> bool:
    """Require a canonical full or compact trade result identical to the baseline."""
    if receipt.get("trade_schema") == "fx-screen-trades-v1":
        audit = result.get("trade_audit") if isinstance(result, dict) else None
        try:
            validate_trade_audit(audit)
        except (TypeError, ValueError):
            return False
        actual_sha, actual_count = audit["trades_sha256"], audit["trade_count"]
    elif receipt.get("trade_schema") == COMPACT_TRADE_SCHEMA:
        try:
            rows = canonical_compact_trades(result.get("trades"))
        except (TypeError, ValueError):
            return False
        actual_sha, actual_count = _sha(_canonical(rows)), len(rows)
    else:
        return False
    return actual_sha == receipt.get("trades_sha256") and actual_count == receipt.get("trade_count")


def canonical_compact_trades(trades: list[dict]) -> list[dict]:
    """Canonicalize the exact compact result fields emitted by `runs.execute`."""
    import pandas as pd
    import math

    fields = ("entry_time", "exit_time", "direction", "lots", "size_factor", "pnl_pips",
              "pnl_usd", "n_partials", "exit_reason")
    if not isinstance(trades, list) or any(not isinstance(row, dict) or set(row) != set(fields) for row in trades):
        raise ValueError("compact trade result has unexpected or missing fields")
    rows = []
    for source in trades:
        row = dict(source)
        for field in ("entry_time", "exit_time"):
            stamp = pd.Timestamp(row[field])
            if pd.isna(stamp) or stamp.tzinfo is None:
                raise ValueError("compact trade timestamps must be timezone-aware")
            row[field] = stamp.tz_convert("UTC").isoformat()
        for field in ("lots", "size_factor", "pnl_pips", "pnl_usd"):
            value = float(row[field])
            if not math.isfinite(value):
                raise ValueError("compact trade numeric values must be finite")
            row[field] = value
        if type(row["n_partials"]) is not int or not isinstance(row["direction"], str) or not isinstance(row["exit_reason"], str):
            raise ValueError("compact trade labels/count are invalid")
        rows.append(row)
    rows.sort(key=lambda row: (row["exit_time"], row["entry_time"], str(row.get("trade_id", ""))))
    return rows
