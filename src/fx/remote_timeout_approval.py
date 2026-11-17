"""Operator-issued, single-use approvals for longer remote calculations.

Approvals are local control records. They never change run telemetry and are
only issued by an explicit operator CLI invocation after resolving one unique,
identified telemetry run. Obtain a separate explicit approval for each remote
calculation; this module does not dispatch business work. Consumers must treat
every error or missing match as no approval.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
from typing import Iterator

from . import remote_timeout as timeout_policy

SCHEMA = 1
MAX_APPROVAL_SECONDS = timeout_policy.MAX_TIMEOUT
MIN_APPROVAL_SECONDS = timeout_policy.FALLBACK_TIMEOUT + 1
APPROVAL_TTL_SECONDS = 24 * 60 * 60
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def approval_path(root: Path) -> Path:
    """Return the approval store next to this root's timeout telemetry."""
    return timeout_policy.telemetry_path(root).with_name("remote-timeouts.approvals.json")


def _safe_text(value: object, *, limit: int = 256) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= limit
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _valid_grant(grant: object) -> bool:
    if not isinstance(grant, dict):
        return False
    if set(grant) != {"approval_id", "source_run_id", "identity", "workload", "source", "timeout_seconds",
                      "reason", "created_at", "expires_at", "consumed", "consumed_at",
                      "consumed_by_run_id"}:
        return False
    source = grant["source"]
    if (not isinstance(source, dict)
            or set(source) != {"worker_id", "strategy_key", "timeframe", "start", "end"}
            or any(value is not None and not _safe_text(value) for value in source.values())):
        return False
    if (not _safe_text(grant["approval_id"], limit=64)
            or not _safe_text(grant["source_run_id"])
            or not isinstance(grant["identity"], str) or not _HASH_RE.fullmatch(grant["identity"])
            or not isinstance(grant["workload"], str) or not _HASH_RE.fullmatch(grant["workload"])
            or type(grant["timeout_seconds"]) is not int
            or not MIN_APPROVAL_SECONDS <= grant["timeout_seconds"] <= MAX_APPROVAL_SECONDS
            or not _safe_text(grant["reason"])
            or type(grant["created_at"]) is not int or grant["created_at"] < 0
            or type(grant["expires_at"]) is not int or grant["expires_at"] <= grant["created_at"]
            or type(grant["consumed"]) is not bool):
        return False
    consumed_at = grant["consumed_at"]
    consumed_by = grant["consumed_by_run_id"]
    return ((grant["consumed"] and type(consumed_at) is int and consumed_at >= grant["created_at"]
             and _safe_text(consumed_by))
            or (not grant["consumed"] and consumed_at is None and consumed_by is None))


def _decode_store(path: Path) -> dict:
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return {"schema": SCHEMA, "grants": []}
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("approval store exceeds size limit")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ValueError("malformed approval store") from exc
    if (not isinstance(data, dict) or set(data) != {"schema", "grants"}
            or type(data.get("schema")) is not int or data["schema"] != SCHEMA
            or not isinstance(data.get("grants"), list)
            or len(data["grants"]) > 10000
            or any(not _valid_grant(grant) for grant in data["grants"])):
        raise ValueError("invalid approval store schema")
    ids = [grant["approval_id"] for grant in data["grants"]]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate approval IDs")
    return data


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0, os.SEEK_END)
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


def _save_store(path: Path, data: dict) -> None:
    """Atomically replace and durably flush the approval file; errors propagate."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(data, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        if os.name != "nt":
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _read_source_row(root: Path, run_id: str) -> dict:
    if not _safe_text(run_id):
        raise ValueError("run ID must be nonempty plain text up to 256 characters")
    matches = [row for row in timeout_policy.read_rows(timeout_policy.telemetry_path(root))
               if row.get("run_id") == run_id]
    if len(matches) != 1:
        raise ValueError("run ID must resolve to exactly one identified telemetry row")
    row = matches[0]
    details = row.get("details") if isinstance(row.get("details"), dict) else {}
    required_details = ("worker_id", "strategy_key", "timeframe", "start", "end")
    if (row.get("status") not in {"success", "failed", "ssh_timeout", "cancelled",
                                   "admission_refused", "memory_error", "preflight_failed"}
            or row.get("identity_match") is not True
            or not isinstance(row.get("identity"), str) or not _HASH_RE.fullmatch(row["identity"])
            or not isinstance(row.get("workload"), str) or not _HASH_RE.fullmatch(row["workload"])
            or any(not _safe_text(details.get(key)) for key in required_details)):
        raise ValueError("telemetry row has invalid identity metadata")
    return row


def approve(root: Path, *, run_id: str, timeout_seconds: int, reason: str) -> dict:
    """Issue one 24-hour approval sourced from one uniquely identified telemetry row."""
    if type(timeout_seconds) is not int or not MIN_APPROVAL_SECONDS <= timeout_seconds <= MAX_APPROVAL_SECONDS:
        raise ValueError(f"timeout must be an integer from {MIN_APPROVAL_SECONDS} to {MAX_APPROVAL_SECONDS}")
    if not _safe_text(reason):
        raise ValueError("reason must be nonempty plain text up to 256 characters")
    source = _read_source_row(Path(root), run_id)
    now = int(time.time())
    details = source.get("details") if isinstance(source.get("details"), dict) else {}
    source_metadata = {key: details.get(key) if isinstance(details.get(key), str) else None
                       for key in ("worker_id", "strategy_key", "timeframe", "start", "end")}
    grant = {"approval_id": secrets.token_hex(16), "source_run_id": run_id,
             "identity": source["identity"], "workload": source["workload"],
             "source": source_metadata,
             "timeout_seconds": timeout_seconds, "reason": reason.strip(),
             "created_at": now, "expires_at": now + APPROVAL_TTL_SECONDS,
             "consumed": False, "consumed_at": None, "consumed_by_run_id": None}
    if not _valid_grant(grant):
        raise ValueError("invalid approval metadata")
    store = approval_path(root)
    with _file_lock(store.with_suffix(store.suffix + ".lock")):
        data = _decode_store(store)
        now = int(time.time())
        if any(g["identity"] == grant["identity"] and g["workload"] == grant["workload"]
               and not g["consumed"] and g["expires_at"] > now for g in data["grants"]):
            raise ValueError("an active approval already exists for this identity and workload; revoke it first")
        data["grants"].append(grant)
        _save_store(store, data)
    return {key: grant[key] for key in ("approval_id", "source_run_id", "identity", "workload", "source",
                                         "timeout_seconds", "reason", "created_at", "expires_at")}


def preview(root: Path, *, run_id: str, timeout_seconds: int, reason: str) -> dict:
    """Validate and show an approval candidate without writing any approval state."""
    if type(timeout_seconds) is not int or not MIN_APPROVAL_SECONDS <= timeout_seconds <= MAX_APPROVAL_SECONDS:
        raise ValueError(f"timeout must be an integer from {MIN_APPROVAL_SECONDS} to {MAX_APPROVAL_SECONDS}")
    if not _safe_text(reason):
        raise ValueError("reason must be nonempty plain text up to 256 characters")
    row = _read_source_row(Path(root), run_id)
    details = row.get("details") if isinstance(row.get("details"), dict) else {}
    return {"source_run_id": run_id, "identity": row["identity"], "workload": row["workload"],
            "source": {key: details.get(key) if isinstance(details.get(key), str) else None
                       for key in ("worker_id", "strategy_key", "timeframe", "start", "end")},
            "timeout_seconds": timeout_seconds, "reason": reason.strip(),
            "expires_in_seconds": APPROVAL_TTL_SECONDS}


def consume_with_status(store: Path, identity: str, workload: str,
                        run_id: str) -> tuple[dict | None, str]:
    """Atomically claim a grant and report ``none``, ``matched``, or an error class."""
    if (not isinstance(identity, str) or not _HASH_RE.fullmatch(identity)
            or not isinstance(workload, str) or not _HASH_RE.fullmatch(workload)
            or not _safe_text(run_id)):
        return None, "none"
    store = Path(store)
    try:
        with _file_lock(store.with_suffix(store.suffix + ".lock")):
            data = _decode_store(store)
            now = int(time.time())
            if any(g["identity"] == identity and g["workload"] == workload
                   and g["consumed_by_run_id"] == run_id for g in data["grants"]):
                return None, "none"
            matches = [g for g in data["grants"] if g["identity"] == identity
                       and g["workload"] == workload and not g["consumed"] and g["expires_at"] > now]
            if not matches:
                return None, "none"
            if len(matches) != 1:
                return None, "error:AmbiguousApproval"
            grant = matches[0]
            grant["consumed"] = True
            grant["consumed_at"] = now
            grant["consumed_by_run_id"] = run_id
            _save_store(store, data)
            return {"approval_id": grant["approval_id"], "timeout_seconds": grant["timeout_seconds"],
                    "source_run_id": grant["source_run_id"], "consumed_by_run_id": run_id,
                    "identity": grant["identity"],
                    "workload": grant["workload"], "source": grant["source"], "reason": grant["reason"],
                    "expires_at": grant["expires_at"]}, "matched"
    except Exception as exc:
        return None, f"error:{type(exc).__name__}"


def consume(store: Path, identity: str, workload: str, run_id: str) -> dict | None:
    """Compatibility wrapper; all errors fail closed and return no permission."""
    grant, _status = consume_with_status(store, identity, workload, run_id)
    return grant


def list_approvals(store: Path) -> list[dict]:
    """Read approval metadata; malformed stores raise instead of being rewritten."""
    store = Path(store)
    with _file_lock(store.with_suffix(store.suffix + ".lock")):
        return [dict(grant) for grant in _decode_store(store)["grants"]]


def revoke(store: Path, approval_id: str) -> bool:
    """Revoke a live unused approval. Used approvals cannot be restored or reused."""
    if not _safe_text(approval_id, limit=64):
        return False
    store = Path(store)
    try:
        with _file_lock(store.with_suffix(store.suffix + ".lock")):
            data = _decode_store(store)
            found = next((grant for grant in data["grants"] if grant["approval_id"] == approval_id), None)
            if found is None or found["consumed"] or found["expires_at"] <= int(time.time()):
                return False
            data["grants"].remove(found)
            _save_store(store, data)
            return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Issue or inspect single-use remote timeout approvals")
    sub = parser.add_subparsers(dest="command", required=True)
    issue = sub.add_parser("approve", help="explicitly approve one longer calculation")
    issue.add_argument("--run-id", required=True, help="existing uniquely identified telemetry run ID")
    issue.add_argument("--seconds", required=True, type=int, help="approved timeout (3601..14400 seconds)")
    issue.add_argument("--reason", required=True, help="operator approval reference")
    preview_parser = sub.add_parser("preview", help="inspect a candidate without issuing permission")
    preview_parser.add_argument("--run-id", required=True, help="existing uniquely identified telemetry run ID")
    preview_parser.add_argument("--seconds", required=True, type=int, help="candidate timeout (3601..14400 seconds)")
    preview_parser.add_argument("--reason", required=True, help="operator approval reference")
    sub.add_parser("list", help="list stored approval metadata")
    revoke_parser = sub.add_parser("revoke", help="revoke an unused approval")
    revoke_parser.add_argument("approval_id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    from .data import config
    store = approval_path(config.ROOT)
    try:
        if args.command == "approve":
            result = approve(config.ROOT, run_id=args.run_id,
                             timeout_seconds=args.seconds, reason=args.reason)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        elif args.command == "preview":
            result = preview(config.ROOT, run_id=args.run_id,
                             timeout_seconds=args.seconds, reason=args.reason)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        elif args.command == "list":
            print(json.dumps(list_approvals(store), ensure_ascii=False, sort_keys=True))
        else:
            removed = revoke(store, args.approval_id)
            print("revoked" if removed else "not revoked")
            return 0 if removed else 1
    except (OSError, ValueError) as exc:
        print(f"approval failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
