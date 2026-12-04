"""Persistent, order-independent v2 correlation cohorts.

The caller supplies already-scored candidates and their frozen daily series. This
module never loads market data or reruns a strategy. Cohort publication is atomic;
second-round callers use the same file lock while checking/reserving eligibility.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pandas as pd

from .corr import dedupe, pearson

SYMBOL_RE = re.compile(r"[A-Z0-9]{3,12}")
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
CLASSIFICATIONS = {"A", "B"}
LEGACY_ANCHOR = "yt_b60b_zn_3ne_639d_i01"
A4_CORRELATION_TOLERANCE = 1e-9
DEFAULT_COHORT_DIR = "data/screen_v2/cohorts"
_LOCKS = threading.local()


class CorrelationCohortError(RuntimeError):
    """A cohort cannot be safely finalized or current candidacy proven."""


def _identity(symbol: str, classification: str) -> tuple[str, str]:
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol):
        raise ValueError("invalid cohort symbol")
    if classification not in CLASSIFICATIONS:
        raise ValueError("cohort classification must be A or B")
    return symbol, classification


def _root(cohort_dir: str | Path | None) -> Path:
    if cohort_dir is not None:
        return Path(cohort_dir).expanduser().resolve()
    from ..data.config import ROOT
    return (ROOT / DEFAULT_COHORT_DIR).resolve()


def _held_locks() -> dict:
    held = getattr(_LOCKS, "held", None)
    if held is None:
        held = _LOCKS.held = {}
    return held


@contextmanager
def cohort_lock(symbol: str, classification: str, *, cohort_dir: str | Path | None = None) -> Iterator[None]:
    """Exclusive cross-process lock shared by full-cohort rebuild and second round."""
    symbol, classification = _identity(symbol, classification)
    import fcntl

    root = _root(cohort_dir)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / f".{symbol}-{classification}.lock"
    if lock_path.is_symlink():
        raise CorrelationCohortError("cohort lock path cannot be a symlink")
    key = str(lock_path)
    held = _held_locks()
    existing = held.get(key)
    if existing is not None:
        existing["depth"] += 1
        try:
            yield
        finally:
            existing["depth"] -= 1
        return
    with lock_path.open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        held[key] = {"stream": stream, "depth": 1}
        try:
            yield
        finally:
            held.pop(key, None)
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    if pd.isna(t):
        raise ValueError("cohort window endpoints cannot be NaT")
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _window_bounds(window, classification: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    if isinstance(window, dict):
        start = window.get("start")
        end = window.get("end_exclusive", window.get("end"))
    elif isinstance(window, (list, tuple)) and len(window) == 2:
        start, end = window
    else:
        raise ValueError("window must be {start,end_exclusive} or a two-item range")
    a, b = _utc(start), _utc(end)
    if not a < b:
        raise ValueError("cohort window must be a nonempty UTC half-open interval")
    nine = (pd.Timestamp("2015-01-01T00:00:00Z"), pd.Timestamp("2024-01-01T00:00:00Z"))
    six = (pd.Timestamp("2015-01-01T00:00:00Z"), pd.Timestamp("2021-01-01T00:00:00Z"))
    # A: rules revision 1 used the nine-year development window; revision 2 uses b_tune.
    expected = {"A": (nine, six), "B": (six,)}[classification]
    if (a, b) not in expected:
        raise ValueError(f"{classification} cohort window must be its precommitted UTC half-open interval")
    return a, b


def _series_payload(series, a: pd.Timestamp, b: pd.Timestamp, *, label: str) -> tuple[pd.Series, str]:
    if isinstance(series, pd.Series):
        raw = series.to_dict()
        start, end = a, b
    elif isinstance(series, dict):
        start, end = series.get("start", series.get("series_start")), series.get("end_exclusive", series.get("series_end_exclusive"))
        raw = series.get("daily", series.get("values"))
        if start is None or end is None:
            # A plain date-to-value mapping is accepted only when carried by a caller
            # that has already bound it to the requested range.
            if raw is None:
                raw = {k: v for k, v in series.items() if k not in {"code", "source"}}
            start, end = a, b
        if raw is None:
            raise ValueError(f"{label} daily series is missing")
    else:
        raise ValueError(f"{label} series must be a pandas Series or mapping")
    if _utc(start) != a or _utc(end) != b:
        raise ValueError(f"{label} daily series interval differs from the cohort window")
    days = pd.date_range(a.normalize(), (b - pd.Timedelta(nanoseconds=1)).normalize(), freq="D", tz="UTC")
    days = days[days.day_of_week < 5]
    indexed = {}
    for raw_day, raw_value in raw.items():
        day = _utc(raw_day).normalize()
        if day < a.normalize() or day >= b.normalize() or day.day_of_week >= 5:
            # Weekend/extra-period values must not silently affect Pearson.
            if float(raw_value) != 0.0:
                raise ValueError(f"{label} has a nonzero value outside the compared weekday window")
            continue
        value = float(raw_value)
        if not math.isfinite(value):
            raise ValueError(f"{label} daily series contains a non-finite value")
        indexed[day] = indexed.get(day, 0.0) + value
    aligned = pd.Series([indexed.get(day, 0.0) for day in days], index=days, dtype="float64")
    canonical = {day.strftime("%Y-%m-%d"): float(value) for day, value in aligned.items()}
    series_hash = hashlib.sha256(_json(canonical).encode("utf-8")).hexdigest()
    return aligned, series_hash


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _as_candidates(records) -> list[dict]:
    if isinstance(records, dict):
        rows = []
        for code, value in records.items():
            if not isinstance(value, dict):
                raise ValueError("each cohort record must be a mapping")
            row = dict(value)
            row.setdefault("code", code)
            rows.append(row)
        return rows
    if isinstance(records, (list, tuple)):
        if not all(isinstance(row, dict) for row in records):
            raise ValueError("cohort records must be mappings")
        return [dict(row) for row in records]
    raise ValueError("records must be a mapping or list of mappings")


def _required_text(record: dict, field: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"cohort member requires nonempty {field}")
    return value


def _normalize_members(records, symbol: str, classification: str, a: pd.Timestamp, b: pd.Timestamp):
    candidates = _as_candidates(records)
    codes = [row.get("code") for row in candidates]
    if len(codes) != len(set(codes)):
        raise ValueError("cohort contains duplicate strategy codes")
    members = []
    series_by_code = {}
    for row in candidates:
        code = row.get("code")
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            raise ValueError("cohort member has invalid strategy code")
        member_symbol = row.get("symbol", symbol)
        if member_symbol != symbol:
            raise ValueError(f"{code} belongs to a different symbol")
        member_class = row.get("classification")
        if member_class is not None and member_class != classification:
            raise ValueError(f"{code} classification is inconsistent")
        stat_pass = row.get("statistical_passed")
        if not isinstance(stat_pass, bool):
            raise ValueError(f"{code} requires boolean statistical_passed")
        member = {"code": code,
                  "version_id": _required_text(row, "version_id"),
                  "family_id": _required_text(row, "family_id"),
                  "sheet_sha256": _required_text(row, "sheet_sha256"),
                  "code_sha256": _required_text(row, "code_sha256"),
                  "statistical_passed": stat_pass,
                  "candidate": False,
                  "status": "statistical_fail" if not stat_pass else "pending",
                  "reason": str(row.get("reason") or ("統計門未通過" if not stat_pass else "")),
                  "selected_by": None}
        if stat_pass:
            ratio = row.get("ratio")
            if ratio is not None:
                ratio = float(ratio)
                if not math.isfinite(ratio) or not 0.0 <= ratio <= 1.0:
                    raise ValueError(f"{code} ratio must be between zero and one, or null")
            n_trades = int(row.get("n_trades", -1))
            if n_trades < 0:
                raise ValueError(f"{code} n_trades must be nonnegative")
            series, series_hash = _series_payload(row.get("series"), a, b, label=code)
            member["series_sha256"] = series_hash
            member["_ratio"] = ratio
            member["_n_trades"] = n_trades
            series_by_code[code] = series
        members.append(member)
    members.sort(key=lambda item: item["code"])
    return members, series_by_code


def _anchor_series(anchor, symbol: str, a: pd.Timestamp, b: pd.Timestamp):
    if symbol != "XAUUSD":
        if anchor is not None:
            raise ValueError("the fixed legacy anchor is XAUUSD-only")
        return None
    if anchor is None:
        raise CorrelationCohortError("XAUUSD cohort requires the fixed legacy anchor's comparable daily series")
    if anchor.get("code") != LEGACY_ANCHOR:
        raise ValueError("XAUUSD anchor must be the configured fixed legacy strategy")
    series, series_hash = _series_payload(anchor, a, b, label="legacy anchor")
    return {"code": LEGACY_ANCHOR, "series": series, "series_sha256": series_hash,
            "source": str(anchor.get("source") or "provided_frozen_record")}


def _finalize_locked(symbol: str, classification: str, records, *, rules_hash: str,
                     window, anchor, threshold: float):
    if not isinstance(rules_hash, str) or not rules_hash.strip():
        raise ValueError("rules_hash is required")
    a, b = _window_bounds(window, classification)
    members, series_by_code = _normalize_members(records, symbol, classification, a, b)
    stat_members = [m for m in members if m["statistical_passed"]]
    anchor_data = _anchor_series(anchor, symbol, a, b) if stat_members else None
    if threshold != 0.7:
        raise ValueError("v2 A4 threshold is fixed at 0.7")

    candidates = [{"code": m["code"], "ratio": m["_ratio"], "n_trades": m["_n_trades"]}
                  for m in stat_members]
    series = {code: series_by_code[code] for code in series_by_code}
    anchor_corr = {}
    eligible = []
    if anchor_data is not None:
        for member in stat_members:
            corr = pearson(series[member["code"]], anchor_data["series"])
            anchor_corr[member["code"]] = corr
            if corr is not None and corr > threshold + A4_CORRELATION_TOLERANCE:
                member["status"] = "redundant"
                member["candidate"] = False
                member["reason"] = f"冗餘（被 {LEGACY_ANCHOR} 取代；相關係數 {corr:.6f}）"
                member["selected_by"] = LEGACY_ANCHOR
            else:
                eligible.append(member)
    else:
        eligible = list(stat_members)

    eligible_candidates = [{"code": m["code"], "ratio": m["_ratio"], "n_trades": m["_n_trades"]}
                           for m in eligible]
    conclusions, matrix = dedupe(eligible_candidates, series, threshold,
                                tolerance=A4_CORRELATION_TOLERANCE)
    correlations = {}
    for member in eligible:
        code = member["code"]
        result = conclusions[code]
        if result["kept"]:
            member["candidate"] = True
            member["status"] = "candidate"
            member["reason"] = "通過同品種同類別相關性去重"
            member["selected_by"] = None
        else:
            member["candidate"] = False
            member["status"] = "redundant"
            member["reason"] = f"冗餘（被 {result['with']} 取代；相關係數 {result['corr']:.6f}）"
            member["selected_by"] = result["with"]
        correlations[code] = {"with": result["with"], "pearson": result["corr"]}
    anchor_correlations = {code: value for code, value in sorted(anchor_corr.items())}
    for code, value in anchor_correlations.items():
        if value is not None and value > threshold + A4_CORRELATION_TOLERANCE:
            correlations[code] = {"with": LEGACY_ANCHOR, "pearson": value}

    # Keep internal priority and full daily arrays out of the public artifact.
    public_members = []
    for member in members:
        public_members.append({key: value for key, value in member.items() if not key.startswith("_")})
    artifact = {"schema_version": 1,
                "symbol": symbol,
                "classification": classification,
                "rules_hash": rules_hash,
                "window": {"start": a.isoformat(), "end_exclusive": b.isoformat()},
                "threshold": threshold,
                "fixed_anchor": ({"code": LEGACY_ANCHOR, "series_sha256": anchor_data["series_sha256"],
                                  "source": anchor_data["source"]} if anchor_data else None),
                "members": public_members,
                "anchor_correlations": anchor_correlations,
                "correlations": {code: correlations[code] for code in sorted(correlations)},
                "correlation_matrix": {code: {peer: matrix[code][peer] for peer in sorted(matrix[code])}
                                       for code in sorted(matrix)}}
    artifact["cohort_id"] = hashlib.sha256(_json(artifact).encode("utf-8")).hexdigest()
    return artifact


def _atomic_json(path: Path, payload: dict) -> None:
    _atomic_text(path, json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n")


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _locked_artifact_path(symbol, classification, cohort_dir):
    symbol, classification = _identity(symbol, classification)
    root = _root(cohort_dir)
    lock_key = str(root / f".{symbol}-{classification}.lock")
    if lock_key not in _held_locks():
        raise CorrelationCohortError("finalize_cohort_locked requires cohort_lock to be held")
    path = root / f"{symbol}-{classification}.json"
    if path.is_symlink():
        raise CorrelationCohortError("cohort artifact path cannot be a symlink")
    return path


def prepare_cohort_locked(symbol, classification, records, *, rules_hash, window, anchor=None,
                          threshold=0.7, cohort_dir=None):
    """Check the inputs and compute the complete candidate list before publishing any class."""
    _locked_artifact_path(symbol, classification, cohort_dir)
    return _finalize_locked(symbol, classification, records, rules_hash=rules_hash,
                            window=window, anchor=anchor, threshold=float(threshold))


def publish_cohort_locked(artifact, *, cohort_dir):
    path = _locked_artifact_path(artifact["symbol"], artifact["classification"], cohort_dir)
    if _read_json(path) != artifact:
        _atomic_json(path, artifact)


def finalize_cohort_locked(symbol: str, classification: str, records, *, rules_hash: str, window,
                           anchor: dict | None = None, threshold: float = 0.7,
                           cohort_dir: str | Path | None = None,
                           strategies_dir: str | Path | None = None) -> dict:
    """Publish while caller holds :func:`cohort_lock` across collection and pointer writes."""
    artifact = prepare_cohort_locked(symbol, classification, records, rules_hash=rules_hash,
                                     window=window, anchor=anchor, threshold=threshold, cohort_dir=cohort_dir)
    publish_cohort_locked(artifact, cohort_dir=cohort_dir)
    return artifact


def finalize_cohort(symbol: str, classification: str, records, *, rules_hash: str, window,
                    anchor: dict | None = None, threshold: float = 0.7,
                    cohort_dir: str | Path | None = None,
                    strategies_dir: str | Path | None = None) -> dict:
    """Recompute the supplied same-symbol/class cohort and atomically publish it.

    `strategies_dir` is accepted for caller compatibility; strategy directories are
    not read or written here. Caller persists cohort pointers after the artifact.
    """
    symbol, classification = _identity(symbol, classification)
    root = _root(cohort_dir)
    with cohort_lock(symbol, classification, cohort_dir=root):
        return finalize_cohort_locked(symbol, classification, records, rules_hash=rules_hash,
                                      window=window, anchor=anchor, threshold=threshold,
                                      cohort_dir=root, strategies_dir=strategies_dir)


def _read_json(path: Path):
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _artifact_integrity(cohort: dict) -> bool:
    if cohort.get("schema_version") != 1:
        return False
    cohort_id = cohort.get("cohort_id")
    if not isinstance(cohort_id, str) or not cohort_id:
        return False
    content = dict(cohort)
    content.pop("cohort_id", None)
    try:
        return hashlib.sha256(_json(content).encode("utf-8")).hexdigest() == cohort_id
    except (TypeError, ValueError):
        return False


def _strategy_record_path(strategy_code: str, strategies_dir: str | Path | None) -> Path:
    strategy_root = Path(strategies_dir) if strategies_dir is not None else None
    if strategy_root is None:
        from ..data.config import ROOT
        strategy_root = ROOT / "strategies"
    return strategy_root.resolve() / strategy_code / "篩選記錄.json"


def _class_from_record(record: dict) -> str | None:
    lineage = record.get("lineage") or {}
    return (lineage.get("classification") or record.get("classification") or
            (record.get("cohort") or {}).get("classification"))


def _is_current_candidate_locked(strategy_code: str, symbol: str, family_id: str,
                                 version_id: str, rules_hash: str, classification: str,
                                 *, strategies_dir: str | Path | None, cohort_dir: str | Path | None):
    record_path = _strategy_record_path(strategy_code, strategies_dir)
    code_dir = record_path.parent
    if code_dir.is_symlink() or not code_dir.is_dir() or record_path.is_symlink():
        return False, "strategy_directory_missing_or_symlink"
    record = _read_json(record_path)
    if not isinstance(record, dict):
        return False, "screen_record_missing_or_invalid"
    from . import batch_state
    if batch_state.cohort_publisher(code_dir.parent.parent / ".cache", _root(cohort_dir), symbol, classification):
        return False, "batch_publication_incomplete"
    if _class_from_record(record) != classification:
        return False, "classification_changed"
    cohort_path = _root(cohort_dir) / f"{symbol}-{classification}.json"
    cohort = _read_json(cohort_path)
    if not isinstance(cohort, dict):
        return False, "cohort_artifact_missing_or_invalid"
    if not _artifact_integrity(cohort):
        return False, "cohort_artifact_hash_mismatch"
    if cohort.get("symbol") != symbol or cohort.get("classification") != classification:
        return False, "cohort_identity_mismatch"
    if cohort.get("rules_hash") != rules_hash or record.get("rules_hash") != rules_hash:
        return False, "rules_hash_mismatch"
    if record.get("ruleset_id") != "two_round_v2":
        return False, "not_a_v2_record"
    if record.get("symbol") != symbol:
        return False, "symbol_mismatch"
    lineage = record.get("lineage") or {}
    recorded_family = record.get("family_id") or lineage.get("family_id")
    if recorded_family != family_id:
        return False, "family_mismatch"
    expected_version_id = f"{strategy_code}:v{record.get('version')}"
    if version_id != expected_version_id:
        return False, "version_mismatch"
    cohort_pointer = record.get("cohort")
    if (not isinstance(cohort_pointer, dict) or cohort_pointer.get("cohort_id") != cohort.get("cohort_id") or
            cohort_pointer.get("rules_hash") != rules_hash or cohort_pointer.get("symbol") != symbol or
            cohort_pointer.get("classification") != classification):
        return False, "cohort_pointer_stale"
    if cohort_pointer.get("status") != "candidate" or cohort_pointer.get("candidate") is not True:
        return False, "record_not_current_candidate"
    member = next((m for m in cohort.get("members", []) if m.get("code") == strategy_code), None)
    if not isinstance(member, dict):
        return False, "member_missing_from_cohort"
    fingerprints = (record.get("version"), record.get("sheet_sha256"), record.get("code_sha256"))
    member_fingerprints = (member.get("version_id"), member.get("sheet_sha256"), member.get("code_sha256"))
    if member_fingerprints[0] != version_id or fingerprints[1:] != member_fingerprints[1:]:
        return False, "frozen_fingerprint_mismatch"
    if member.get("family_id") != family_id or member.get("statistical_passed") is not True:
        return False, "member_not_statistically_qualified"
    if member.get("candidate") is not True or member.get("status") != "candidate":
        return False, member.get("reason") or "member_redundant"
    from . import v2_rules
    snapshot = record.get("rules_snapshot")
    config = (snapshot.get("rules_config") if isinstance(snapshot, dict) else None) or record.get("config")
    if isinstance(config, dict) and config.get("ruleset_id") == "two_round_v2":
        try:
            if v2_rules.canonical_hash(config) != rules_hash:
                return False, "rules_snapshot_hash_mismatch"
        except (TypeError, ValueError):
            return False, "rules_snapshot_hash_mismatch"
    elif classification == "A" and batch_state.valid_digest(rules_hash):
        # A missing historical snapshot can only be reconstructed from the exact original hash.
        try:
            installed = v2_rules.load_rules()
        except (OSError, ValueError):
            installed = None
        config = installed.config if installed and installed.config_sha256 == rules_hash else None
    else:
        config = None
    if config is not None:
        from .core import ScreenRefused, _v2_statistical_passed
        try:
            if not _v2_statistical_passed(record, classification, config):
                return False, "statistical_gates_unverified"
        except (ScreenRefused, AttributeError, TypeError):
            return False, "statistical_gates_unverified"
    from .legacy_review import record_qualification_matches
    if not record_qualification_matches(code_dir, record):
        return False, "legacy_qualification_unverified"
    return True, "current_candidate"


def is_current_candidate_locked(strategy_code: str, symbol: str, family_id: str, version_id: str,
                                rules_hash: str, *, strategies_dir: str | Path | None = None,
                                cohort_dir: str | Path | None = None) -> tuple[bool, str]:
    """Check current eligibility while caller already holds the matching cohort lock."""
    if not isinstance(strategy_code, str) or not CODE_RE.fullmatch(strategy_code):
        return False, "invalid_strategy_code"
    try:
        _identity(symbol, "A")
    except ValueError:
        return False, "invalid_symbol"
    if not all(isinstance(x, str) and x for x in (family_id, version_id, rules_hash)):
        return False, "missing_identity"
    record_path = _strategy_record_path(strategy_code, strategies_dir)
    record = _read_json(record_path)
    if not isinstance(record, dict):
        return False, "screen_record_missing_or_invalid"
    classification = _class_from_record(record)
    if classification not in CLASSIFICATIONS:
        return False, "classification_missing"
    lock_key = str(_root(cohort_dir) / f".{symbol}-{classification}.lock")
    if lock_key not in _held_locks():
        return False, "cohort_lock_not_held"
    return _is_current_candidate_locked(strategy_code, symbol, family_id, version_id, rules_hash,
                                        classification, strategies_dir=strategies_dir, cohort_dir=cohort_dir)


def is_current_candidate(strategy_code: str, symbol: str, family_id: str, version_id: str, rules_hash: str,
                         *, strategies_dir: str | Path | None = None,
                         cohort_dir: str | Path | None = None) -> tuple[bool, str]:
    """Prove a frozen strategy is still a candidate in the latest matching cohort."""
    if not isinstance(strategy_code, str) or not CODE_RE.fullmatch(strategy_code):
        return False, "invalid_strategy_code"
    record_path = _strategy_record_path(strategy_code, strategies_dir)
    record = _read_json(record_path)
    if not isinstance(record, dict):
        return False, "screen_record_missing_or_invalid"
    classification = _class_from_record(record)
    if classification not in CLASSIFICATIONS:
        return False, "classification_missing"
    with cohort_lock(symbol, classification, cohort_dir=cohort_dir):
        return _is_current_candidate_locked(strategy_code, symbol, family_id, version_id, rules_hash,
                                            classification, strategies_dir=strategies_dir,
                                            cohort_dir=cohort_dir)
