"""Conservative per-workload timeout policy and local run telemetry.

Only fully verified successful runs are estimator samples. Workload fingerprints are
exact: this deliberately avoids calendar based decision-count guesses and extrapolation.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Iterator
import zipfile

FALLBACK_TIMEOUT = 3600
MAX_TIMEOUT = 14400
MIN_SAMPLES = 3
SCHEMA = 1


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def fingerprint(value) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def zip_fingerprint(path: Path) -> str:
    """Hash sorted archive entry names and bytes, excluding nondeterministic ZIP metadata."""
    with zipfile.ZipFile(path) as archive:
        rows = [(item.filename, hashlib.sha256(archive.read(item)).hexdigest())
                for item in sorted(archive.infolist(), key=lambda item: item.filename)
                if not item.is_dir()]
    return fingerprint(rows)


def context_identity(worker: str, context: dict | None) -> str | None:
    """Fingerprint only stable, required deployed worker identity fields."""
    required = ("python", "implementation", "platform", "runtime_sha256", "resource_policy",
                "executable", "package_versions", "data_path", "cache_path")
    if (not isinstance(worker, str) or not worker or not isinstance(context, dict)
            or any(not context.get(key) for key in required)
            or not isinstance(context.get("resource_policy"), dict)):
        return None
    policy = context["resource_policy"]
    if (type(policy.get("enabled")) is not bool
            or type(policy.get("process_memory_mib")) is not int
            or (policy["enabled"] and (type(policy.get("cpu_percent")) is not int
                                       or type(policy.get("memory_mib")) is not int
                                       or not 1 <= policy["cpu_percent"] <= 100
                                       or not 256 <= policy["memory_mib"] <= 65536))
            or not 256 <= policy["process_memory_mib"] <= 65536):
        return None
    versions = context.get("package_versions")
    if not isinstance(versions, dict) or any(not isinstance(versions.get(name), str) or not versions[name]
                                             for name in ("numpy", "pandas", "pyarrow", "PyYAML")):
        return None
    def absolute_path(value):
        return isinstance(value, str) and (value.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", value))
    if not all(absolute_path(context.get(name)) for name in ("executable", "data_path", "cache_path")):
        return None
    return fingerprint({"worker": worker, **{key: context[key] for key in required}})


def _positive(value) -> bool:
    if type(value) not in (int, float) or value <= 0:
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _valid_row(row) -> bool:
    if not isinstance(row, dict) or row.get("schema") != SCHEMA:
        return False
    if row.get("status") != "success":
        return True  # valid diagnostic row, never a training sample
    return (isinstance(row.get("run_id"), str) and bool(row.get("run_id"))
            and type(row.get("timeout_seconds")) is int
            and FALLBACK_TIMEOUT <= row["timeout_seconds"] <= MAX_TIMEOUT
            and type(row.get("capped")) is bool and type(row.get("identity_match")) is bool
            and (row.get("identity") is None or isinstance(row.get("identity"), str))
            and (row.get("workload") is None or isinstance(row.get("workload"), str))
            and (row.get("n_decisions") is None or (type(row["n_decisions"]) is int and row["n_decisions"] >= 0))
            and (row.get("compute_seconds") is None or _positive(row["compute_seconds"]))
            and (row.get("launch_seconds") is None or _positive(row["launch_seconds"])))


def _eligible(row) -> bool:
    return (row.get("status") == "success" and row.get("capped") is False
            and row.get("identity_match") is True and isinstance(row.get("identity"), str)
            and isinstance(row.get("workload"), str) and isinstance(row.get("run_id"), str)
            and type(row.get("n_decisions")) is int and row["n_decisions"] > 0
            and _positive(row.get("compute_seconds")) and _positive(row.get("launch_seconds"))
            and FALLBACK_TIMEOUT <= row.get("timeout_seconds", 0) <= MAX_TIMEOUT)


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Cross-process advisory lock for append and read/decision snapshots."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def read_rows(path: Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    try:
        with _file_lock(path.with_suffix(path.suffix + ".lock")):
            # Tolerate partial final writes and malformed/old records by dropping rows.
            # Bound damage and startup cost if this diagnostic log grows unexpectedly.
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size - 16 * 1024 * 1024))
                payload = stream.read(16 * 1024 * 1024)
            lines = payload.decode("utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            continue
        if _valid_row(row):
            rows.append(row)
    return rows


def append_row(path: Path, row: dict) -> None:
    """Best-effort persistence: the backtest result must not depend on telemetry."""
    row = {"schema": SCHEMA, **row}
    if not _valid_row(row):
        return
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded = _canonical(row) + b"\n"
        with _file_lock(path.with_suffix(path.suffix + ".lock")):
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.write(fd, encoded)
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError:
        return


def append_run(path: Path, *, run_id: str, identity: str | None, workload: str | None,
               decision: dict, status: str, stage: str, n_decisions=None, compute_seconds=None,
               launch_seconds=None, error_kind=None, details=None, cleanup_failed=False,
               approval_id=None) -> None:
    """Record telemetry without allowing diagnostics to affect the run outcome."""
    try:
        row_details = dict(details) if isinstance(details, dict) else {}
        approval_status = (decision or {}).get("approval_status") if isinstance(decision, dict) else None
        if isinstance(approval_status, str):
            row_details["approval_status"] = approval_status
        else:
            row_details.setdefault("approval_status", "none")
        append_row(path, make_row(run_id=run_id, identity=identity, workload=workload,
            decision=decision, status=status, stage=stage, n_decisions=n_decisions,
            compute_seconds=compute_seconds, launch_seconds=launch_seconds,
            error_kind=error_kind, details=row_details, cleanup_failed=cleanup_failed,
            approval_id=approval_id))
    except Exception:
        return


def decide(path: Path, identity: str | None, workload: str | None,
           estimated_decisions: int | None, *, estimated_rtt_ms: int = 0) -> dict:
    """Return a timeout using exact matching samples; all incomplete cases use 1h."""
    if (isinstance(estimated_rtt_ms, bool) or not isinstance(estimated_rtt_ms, int)
            or not 0 <= estimated_rtt_ms <= 5000):
        raise ValueError("estimated_rtt_ms must be an integer from 0 to 5000")
    decision = {"timeout_seconds": FALLBACK_TIMEOUT, "sample_count": 0,
                "estimated_decisions": estimated_decisions if type(estimated_decisions) is int else None,
                "estimated_compute": None, "estimated_launch": None, "raw_timeout": None,
                "estimated_rtt_ms": estimated_rtt_ms, "reason": "identity_missing", "capped": False}
    if not identity or not workload:
        return decision
    if type(estimated_decisions) is not int or estimated_decisions <= 0:
        decision["reason"] = "decision_count_unknown"
        return decision
    samples_by_run = {}
    for row in read_rows(path):
        if (_eligible(row) and row.get("identity") == identity
                and row.get("workload") == workload and row.get("run_id")):
            details = row.get("details") or {}
            # A positive reserve was subtracted from the launch sample and is added
            # once below. Old gross-launch samples are not comparable to that model.
            if estimated_rtt_ms:
                if (details.get("estimated_rtt_ms") != estimated_rtt_ms
                        or details.get("launch_rtt_subtracted") is not True):
                    continue
            elif details.get("estimated_rtt_ms", 0) != 0:
                continue
            samples_by_run[row["run_id"]] = row
    samples = list(samples_by_run.values())
    decision["sample_count"] = len(samples)
    if len(samples) < MIN_SAMPLES:
        decision["reason"] = "insufficient_samples"
        return decision
    # Exact workload keys require equal counts. If old/malformed telemetry violates that,
    # fall back rather than guessing which count applies.
    counts = {row["n_decisions"] for row in samples}
    if counts != {estimated_decisions}:
        decision["reason"] = "workload_domain_mismatch"
        return decision
    try:
        compute_rate = max(row["compute_seconds"] / row["n_decisions"] for row in samples)
        launch = max(row["launch_seconds"] for row in samples)
        estimate = compute_rate * estimated_decisions
        raw_value = 2 * estimate + launch + estimated_rtt_ms / 1000 + 120
        if not math.isfinite(raw_value):
            raise OverflowError
        raw = math.ceil(raw_value)
    except (OverflowError, ValueError, ZeroDivisionError):
        decision["reason"] = "estimate_overflow"
        return decision
    decision.update(estimated_compute=estimate, estimated_launch=launch, raw_timeout=raw)
    if raw > MAX_TIMEOUT:
        decision.update(timeout_seconds=MAX_TIMEOUT, reason="calibrated_capped", capped=True)
    else:
        decision.update(timeout_seconds=max(FALLBACK_TIMEOUT, raw), reason="calibrated")
    return decision


def telemetry_path(root: Path) -> Path:
    return Path(root) / ".cache" / "remote-timeouts.jsonl"


def consume_approval(store: Path, identity: str | None, workload: str | None, run_id: str,
                     decision: dict) -> dict:
    """Apply a matching one-shot approval best-effort; never block dispatch on its store."""
    decision = dict(decision)
    try:
        from .remote_timeout_approval import consume_with_status
        approval_store = Path(store).with_name("remote-timeouts.approvals.json")
        approved, status = consume_with_status(approval_store, identity, workload, run_id)
        decision["approval_status"] = status
        if (isinstance(approved, dict) and type(approved.get("timeout_seconds")) is int
                and FALLBACK_TIMEOUT <= approved["timeout_seconds"] <= MAX_TIMEOUT
                and isinstance(approved.get("approval_id"), str)):
            decision.update(timeout_seconds=approved["timeout_seconds"], reason="approved_once",
                            capped=False, approval_id=approved["approval_id"])
        elif status.startswith("error:"):
            print(f"遠端逾時核准未能領用（{status[6:]}），沿用原逾時", flush=True)
    except Exception as exc:
        decision["approval_status"] = f"error:{type(exc).__name__}"
        print(f"遠端逾時核准未能領用（{type(exc).__name__}），沿用原逾時", flush=True)
    return decision


def estimated_decisions(path: Path, identity: str | None, workload: str | None) -> int | None:
    """Reuse a decision count only when exact-workload samples agree unanimously."""
    if not identity or not workload:
        return None
    rows = {}
    for row in read_rows(path):
        if (_eligible(row) and row.get("identity") == identity
                and row.get("workload") == workload and row.get("run_id")
                and type(row.get("n_decisions")) is int and row["n_decisions"] > 0):
            rows[row["run_id"]] = row["n_decisions"]
    values = set(rows.values())
    return next(iter(values)) if len(rows) >= MIN_SAMPLES and len(values) == 1 else None


def make_row(*, run_id: str, identity: str | None, workload: str | None, decision: dict,
             status: str, stage: str, n_decisions=None, compute_seconds=None,
             launch_seconds=None, error_kind=None, details: dict | None = None,
             cleanup_failed=False, approval_id=None) -> dict:
    actual_valid = (type(n_decisions) is int and n_decisions > 0 and _positive(compute_seconds)
                    and _positive(launch_seconds))
    ratio = None
    if actual_valid and _positive(decision.get("estimated_compute")):
        ratio = compute_seconds / decision["estimated_compute"]
    allowed = {"worker_id", "strategy_key", "strategy_sha256", "freeze_sha256", "timeframe",
               "start", "end", "resource_policy", "data_layout_sha256", "admission_status",
               "approval_status", "transfer_measurement", "result_download_state",
               "result_download_attempts",
               "data_objects_total", "data_bytes_required", "data_cache_hit_objects", "data_cache_hit_bytes",
               "data_objects_uploaded", "data_bytes_uploaded", "artifact_bytes_uploaded",
               "data_cache_missing_objects", "data_cache_missing_bytes",
               "result_bytes_downloaded", "transfer_bytes_completed", "transfer_bytes_unknown",
               "estimated_rtt_ms", "launch_rtt_subtracted", "measured_launch_seconds",
               "artifact_upload_failure", "artifact_upload_returncode",
               "artifact_upload_attempts", "artifact_upload_resumptions",
               "artifact_wire_bytes_upper_bound"}
    safe_details = {}
    for key, value in (details or {}).items():
        if key not in allowed:
            continue
        if key == "resource_policy" and isinstance(value, dict):
            safe_details[key] = {name: value.get(name) for name in
                                 ("enabled", "cpu_percent", "memory_mib", "process_memory_mib")}
        elif isinstance(value, str) and len(value) <= 256:
            safe_details[key] = value
        elif key in {"data_objects_total", "data_bytes_required", "data_cache_hit_objects", "data_cache_hit_bytes",
                     "data_cache_missing_objects", "data_cache_missing_bytes",
                     "data_objects_uploaded", "data_bytes_uploaded", "artifact_bytes_uploaded",
                     "artifact_upload_attempts", "artifact_upload_resumptions",
                     "artifact_wire_bytes_upper_bound",
                     "result_download_attempts",
                     "result_bytes_downloaded", "transfer_bytes_completed", "transfer_bytes_unknown"} \
                and type(value) is int and value >= 0:
            safe_details[key] = value
        elif key == "estimated_rtt_ms" and type(value) is int and 0 <= value <= 5000:
            safe_details[key] = value
        elif key == "launch_rtt_subtracted" and type(value) is bool:
            safe_details[key] = value
        elif key == "measured_launch_seconds" and type(value) in (int, float) and _positive(value):
            safe_details[key] = value
        elif key == "artifact_upload_failure" and value in {
                "remote_disk_full", "permission_denied", "connection_timeout", "remote_path_error",
                "sftp_failure", "scp_failure", "transfer_timeout"}:
            safe_details[key] = value
        elif key == "artifact_upload_returncode" and type(value) is int and 1 <= value <= 255:
            safe_details[key] = value
    return {"at": int(time.time()), "run_id": run_id, "identity": identity,
            "workload": workload, "sample_count": decision.get("sample_count", 0),
            "estimated_decisions": decision.get("estimated_decisions"),
            "estimated_compute": decision.get("estimated_compute"),
            "estimated_launch": decision.get("estimated_launch"),
            "estimated_rtt_ms": decision.get("estimated_rtt_ms", 0),
            "raw_timeout": decision.get("raw_timeout"),
            "timeout_seconds": decision.get("timeout_seconds", FALLBACK_TIMEOUT),
            "reason": decision.get("reason"), "capped": decision.get("capped", False),
            "identity_match": decision.get("identity_match", identity is not None), "status": status, "stage": stage,
            "cleanup_failed": bool(cleanup_failed),
            "approval_id": (approval_id if isinstance(approval_id, str) and len(approval_id) <= 100 else None),
            "n_decisions": n_decisions if type(n_decisions) is int else None,
            "compute_seconds": compute_seconds if _positive(compute_seconds) else None,
            "launch_seconds": launch_seconds if _positive(launch_seconds) else None,
            "estimate_actual_ratio": ratio, "error_kind": error_kind if error_kind in {
                "admission_refused", "cancelled", "ssh_timeout", "memory_error",
                "predicted_over_cap", "failed", "preflight_failed"} else None,
            "details": safe_details}
