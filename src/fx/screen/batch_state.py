"""Persistent first-round batch cancellation, shared by workers and the coordinator."""
from __future__ import annotations

import json
from functools import lru_cache
import re
from pathlib import Path


def valid_digest(digest):
    return isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None


def _directory(state_root, digest):
    if not valid_digest(digest):
        raise ValueError("首輪批次摘要無法核對")
    return Path(state_root) / "screen-batches" / digest


def batch_lock(state_root, digest):
    from .core import _file_lock
    return _file_lock(_directory(state_root, digest) / "batch.lock")


def _read(path, default):
    if path.is_symlink():
        raise ValueError("首輪批次狀態指向符號連結")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _identity(path):
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=64)
def _checkpoint_batches(path, identity):
    if not identity:
        return ()
    try:
        checkpoint = _read(path, {})
    except (ValueError, OSError):
        return ()
    if not isinstance(checkpoint, dict):
        return ()
    active = checkpoint.get("active_batch")
    completed = checkpoint.get("completed")
    entries = dict(completed) if isinstance(completed, dict) else {}
    if isinstance(active, dict) and type(active.get("number")) is int:
        entries[str(active["number"])] = active
    cancelled = checkpoint.get("cancelled_batches")
    if not isinstance(cancelled, (dict, list)):
        cancelled = {}
    return tuple((number, entry["batch_sha256"], entry.get("plan_id"), number in cancelled)
                 for number, entry in entries.items() if isinstance(entry, dict) and str(number).isdigit()
                 and valid_digest(entry.get("batch_sha256")))


@lru_cache(maxsize=16)
def _cancelled_plans(path, identity):
    if not identity:
        return frozenset()
    book = _read(path, {})
    return frozenset(p["id"] for p in [book.get("active"), *(book.get("history") or [])]
                     if isinstance(p, dict) and p.get("state") == "cancelled" and p.get("id"))


def cancellation_requested(state_root, digest):
    """Legacy state is cached by file identity; a new receipt, marker or replacement is visible immediately."""
    if not valid_digest(digest):
        return False
    if (_directory(state_root, digest) / "cancelled.json").is_file():
        return True
    plan_ids = set()
    for path in Path(state_root).glob("*-coordinator/checkpoint.json"):
        for number, batch, plan, cancelled in _checkpoint_batches(path, _identity(path)):
            if batch == digest:
                marker = path.parent / "cohorts" / f"batch-{int(number):03d}" / "first-round" / "CANCEL"
                if cancelled or marker.is_file():
                    return True
                if plan:
                    plan_ids.add(plan)
    if plan_ids:
        path = Path(state_root) / "inbox" / "轉換計劃.json"
        return not plan_ids.isdisjoint(_cancelled_plans(path, _identity(path)))
    return False


@lru_cache(maxsize=64)
def _publication(path, identity):
    return _read(path, {}) if identity else {}


def publication(state_root, digest):
    if not valid_digest(digest):
        return {}
    path = _directory(state_root, digest) / "publication.json"
    return _publication(path, _identity(path))


def save_publication(state_root, digest, receipt):
    from .v2_correlation import _atomic_json
    _atomic_json(_directory(state_root, digest) / "publication.json", receipt)


def cohort_publisher(state_root, cohort_dir, symbol, kind):
    """Identify a partially published transaction, including its independently scored peers."""
    path = cohort_dir / f".{symbol}-{kind}.batch.json"
    owner = _publication(path, _identity(path)).get("batch_sha256")
    return owner if valid_digest(owner) and publication(state_root, owner).get("state") == "publishing" else None


def own_cohort(cohort_dir, symbol, kind, digest):
    from .v2_correlation import _atomic_json
    path = cohort_dir / f".{symbol}-{kind}.batch.json"
    if _publication(path, _identity(path)).get("batch_sha256") != digest:
        _atomic_json(path, {"batch_sha256": digest})


def remember_cancellation(state_root, digest, versions, *, seal=False):
    """Caller holds batch_lock. Never drop an identity recorded by an earlier attempt."""
    from .v2_correlation import _atomic_json
    path = _directory(state_root, digest) / "cancelled.json"
    existing = _read(path, {})
    members = dict(existing.get("members") or {})
    if not existing.get("members_sealed"):
        members.update({code: identity for code, identity in versions.items() if code not in members})
    value = {"batch_sha256": digest, "members": members, "members_sealed": bool(seal or existing.get("members_sealed"))}
    if existing != value:
        _atomic_json(path, value)
    return members


def archived_cancelled_members(state_root):
    members = {}
    for path in (Path(state_root) / "screen-batches").glob("*/cancelled.json"):
        value = _read(path, {})
        if valid_digest(value.get("batch_sha256")) and value["batch_sha256"] == path.parent.name:
            for code, version in value.get("members", {}).items():
                members.setdefault(code, []).append(version)
    return members


def mark_cancelled(record, digest):
    """Keep statistical gates, lineage and validation evidence for the original score."""
    record.pop("pending_batch_sha256", None)
    record["cancelled_batch_sha256"] = digest
    record["passed"] = record["first_round_passed"] = record["candidate_passed"] = False
    outcome = {"status": "batch_cancelled", "candidate": False, "reason": "批次已取消，首輪統計已保留"}
    record["cohort"] = outcome
    kind = (record.get("lineage") or {}).get("classification")
    if kind in ("A", "B"):
        record["gates"]["A4" if kind == "A" else "correlation"] = dict(outcome)
        if kind == "B":
            record["correlation"] = dict(outcome)
    return record


def member_cancelled(member, frozen):
    if not member:
        return False
    if member.get("cancelled"):
        return True
    return any(isinstance(identity, dict) and all(identity.get(k) == frozen.get(k)
               for k in ("version", "sheet_sha256", "code_sha256"))
               for identity in member.get("cancelled_versions", ()))
