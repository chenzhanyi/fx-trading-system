"""Append-only, hash-chained journal of every shadow-service write to a protected ledger.

Ruling 2026-11-23: the four protected shadow ledgers may change only through the
shadow service itself.  The shadow service records, while it still holds its
write lease *and* an exclusive journal flock, the physical state of each
protected ledger before and after the transaction.  An auditor (the batch
coordinator) then proves that a baseline state reaches the current state only
through consecutive journal entries.  Any write made by anything else leaves a
gap (an entry whose ``before`` differs from the previous ``after``, or a current
state no entry produced) and is reported as foreign.

Physical state = SHA-256 of ``ledger.sqlite3`` plus SHA-256 of
``ledger.sqlite3-wal`` where a missing and a zero-byte WAL are the same state.
Every rw connection to these files is opened by :class:`fx.shadow.journal.Journal`
inside a shadow write lease and closed (checkpointing the WAL) before the lease
ends, so physical bytes only move inside journaled transactions; read-only
(``mode=ro``) readers cannot checkpoint and do not move them.  ``-shm`` is a
shared-memory index, never content, and is ignored.

Limits (documented, not hidden): the chain proves append-only integrity, not
authorship — a deliberate forger who appends well-formed entries is out of
scope, as is a foreign write landing *inside* the shadow's own transaction
window.  The threat model is accidental writes (batch work, screening, scripts,
manual edits), which never take the journal lock nor write entries.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = "fx-shadow-ledger-write-v1"
GENESIS = "0" * 64
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
WRITER_SERVICE = "shadow-service"
PROTECTED_PIPELINES = ("fxcm-eur-cz1", "fxcm-eur-ma", "fxcm-xau-ma",
                       "auto-yt-b60b-zn-3ne-639d-i01-v1-xauusd")
# Tolerance for the coordinator's second-precision baseline timestamp.
CLOCK_SLACK = dt.timedelta(seconds=2)
_ENTRY_KEYS = {"schema", "seq", "pipeline", "kind", "files", "before", "after", "started_utc", "utc",
               "writer", "ref", "outcome", "prev_entry_sha256", "entry_sha256"}


class JournalCorrupt(RuntimeError):
    """The journal file is malformed or its hash links are broken (fail closed)."""


class JournalWriteError(RuntimeError):
    """A protected ledger changed but its journal entry could not be persisted."""


def journal_dir(project_root) -> Path:
    return Path(project_root).resolve() / "data" / "state" / "shadow-ledger-writes"


def journal_path(project_root) -> Path:
    return journal_dir(project_root) / "writes.jsonl"


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def _sha256_file(path: Path):
    if path.is_symlink():
        raise RuntimeError(f"protected ledger file is a symlink: {path}")
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_state(db_sha, wal_sha) -> dict:
    """A missing WAL and an empty WAL are the same physical state."""
    return {"db": db_sha, "wal": EMPTY_SHA256 if wal_sha in (None, EMPTY_SHA256) else wal_sha}


def ledger_state(directory) -> dict:
    directory = Path(directory)
    return normalize_state(_sha256_file(directory / "ledger.sqlite3"),
                           _sha256_file(directory / "ledger.sqlite3-wal"))


def entry_digest(entry: dict) -> str:
    body = {key: value for key, value in entry.items() if key != "entry_sha256"}
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@contextmanager
def journal_lock(project_root, *, shared=False, timeout=None):
    """Exclusive for the writer's whole transaction; shared for a consistent audit snapshot."""
    directory = journal_dir(project_root)
    directory.mkdir(parents=True, exist_ok=True)
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    with (directory / "writes.lock").open("a+") as lock:
        if timeout is None:
            fcntl.flock(lock, mode)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(lock, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("shadow ledger write journal is locked by an in-flight write")
                    time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _parse_line(raw: str, lineno: int) -> dict:
    try:
        entry = json.loads(raw)
    except ValueError as exc:
        raise JournalCorrupt(f"line {lineno}: not JSON") from exc
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS or entry.get("schema") != SCHEMA:
        raise JournalCorrupt(f"line {lineno}: unexpected schema/keys")
    for side in ("before", "after"):
        state = entry.get(side)
        if not isinstance(state, dict) or set(state) != {"db", "wal"}:
            raise JournalCorrupt(f"line {lineno}: malformed {side} state")
    if entry["pipeline"] not in PROTECTED_PIPELINES:
        raise JournalCorrupt(f"line {lineno}: unknown pipeline {entry['pipeline']!r}")
    if (entry.get("writer") or {}).get("service") != WRITER_SERVICE:
        raise JournalCorrupt(f"line {lineno}: writer is not the shadow service")
    if entry_digest(entry) != entry["entry_sha256"]:
        raise JournalCorrupt(f"line {lineno}: entry hash mismatch")
    try:
        dt.datetime.fromisoformat(entry["utc"])
    except (TypeError, ValueError) as exc:
        raise JournalCorrupt(f"line {lineno}: bad utc") from exc
    return entry


def read_journal(path) -> list[dict]:
    """Parse and verify the whole chain; raise :class:`JournalCorrupt` on any defect."""
    path = Path(path)
    if path.is_symlink():
        raise JournalCorrupt("journal is a symlink")
    if not path.exists():
        return []
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        raise JournalCorrupt("journal ends with a partial line")
    entries, prev = [], GENESIS
    for lineno, raw in enumerate(data.decode("utf-8").splitlines(), 1):
        entry = _parse_line(raw, lineno)
        if entry["prev_entry_sha256"] != prev:
            raise JournalCorrupt(f"line {lineno}: prev_entry_sha256 does not link to line {lineno - 1}")
        if entry["seq"] != len(entries) + 1:
            raise JournalCorrupt(f"line {lineno}: seq {entry['seq']} != {len(entries) + 1}")
        entries.append(entry)
        prev = entry["entry_sha256"]
    return entries


def _tail(path: Path):
    """Last verified link (seq, entry_sha256) without re-reading the whole file."""
    if not path.exists() or path.stat().st_size == 0:
        return 0, GENESIS
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        block = min(size, 65536)
        stream.seek(size - block)
        data = stream.read()
    if not data.endswith(b"\n"):
        raise JournalCorrupt("journal ends with a partial line; refusing to extend it")
    last = data.rstrip(b"\n").rsplit(b"\n", 1)[-1].decode("utf-8")
    entry = _parse_line(last, -1)
    return entry["seq"], entry["entry_sha256"]


def append_entries(project_root, rows: list[dict]) -> list[dict]:
    """Append rows (caller holds the exclusive journal lock); fsync before returning."""
    path = journal_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    created = not path.exists()
    seq, prev = _tail(path)
    written = []
    lines = []
    for row in rows:
        seq += 1
        entry = {"schema": SCHEMA, "seq": seq, **row, "prev_entry_sha256": prev}
        entry["entry_sha256"] = entry_digest(entry)
        if set(entry) != _ENTRY_KEYS:
            raise ValueError("journal row has unexpected keys")
        prev = entry["entry_sha256"]
        written.append(entry)
        lines.append(json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    with path.open("a", encoding="utf-8") as stream:
        stream.write("".join(lines))
        stream.flush()
        os.fsync(stream.fileno())
    if created:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return written


@contextmanager
def record_writes(project_root, ledger_root, pipelines, *, owner, lease_id, kind, ref=None):
    """Wrap one shadow write transaction; must be entered *inside* the write lease.

    ``lease_id`` is None when the lease is a no-op (non-official ledger root);
    then nothing is journaled.  Only protected pipelines are tracked.
    """
    names = [name for name in dict.fromkeys(pipelines) if name in PROTECTED_PIPELINES]
    if lease_id is None or not names:
        yield
        return
    from .pass_receipt import CURRENT_SOURCE_SHA256
    root = Path(ledger_root)
    with journal_lock(project_root):
        started = _utc_now()
        before = {name: ledger_state(root / name) for name in names}
        outcome = "ok"
        try:
            yield
        except BaseException as exc:
            outcome = f"error:{type(exc).__name__}"
            raise
        finally:
            try:
                after = {name: ledger_state(root / name) for name in names}
                finished = _utc_now()
                writer = {"service": WRITER_SERVICE, "pid": os.getpid(), "lease_owner": owner,
                          "lease_id": lease_id, "source_sha256": CURRENT_SOURCE_SHA256}
                rows = [{"pipeline": name, "kind": kind,
                         "files": [str(root / name / "ledger.sqlite3"), str(root / name / "ledger.sqlite3-wal")],
                         "before": before[name], "after": after[name], "started_utc": started,
                         "utc": finished, "writer": writer, "ref": ref or {}, "outcome": outcome}
                        for name in names if after[name] != before[name]]
                if rows:
                    append_entries(project_root, rows)
            except Exception as exc:  # fail closed: the auditor will see a gap
                raise JournalWriteError(f"protected ledger write could not be journaled: {exc}") from exc


def _ts(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def verify_transition(entries, pipeline, baseline, baseline_at, current) -> dict:
    """Prove ``baseline`` (at ``baseline_at``) reaches ``current`` only via shadow entries."""
    if baseline == current:
        return {"ok": True, "pipeline": pipeline, "how": "unchanged", "entries": []}
    rows = [entry for entry in entries if entry["pipeline"] == pipeline]
    t0 = _ts(baseline_at)
    window = [index for index, entry in enumerate(rows) if _ts(entry["utc"]) >= t0 - CLOCK_SLACK]
    if not window:
        return {"ok": False, "pipeline": pipeline,
                "reason": "ledger changed after baseline but the shadow service journaled no write"}
    start = window[0]
    last_reason = "baseline state is not the before-state of any shadow write after the baseline"
    for position in range(start, len(rows) + 1):
        if position > start and _ts(rows[position - 1]["utc"]) > t0 + CLOCK_SLACK:
            break
        begins = ((position < len(rows) and rows[position]["before"] == baseline)
                  or (position > 0 and rows[position - 1]["after"] == baseline))
        if not begins:
            continue
        state = baseline
        used = []
        for entry in rows[position:]:
            if entry["before"] != state:
                last_reason = (f"gap before journal seq {entry['seq']}: ledger changed between shadow "
                               "writes (a non-shadow write)")
                break
            state = entry["after"]
            used.append(entry["seq"])
        else:
            if state == current:
                return {"ok": True, "pipeline": pipeline, "how": "journal_chain", "entries": used}
            last_reason = ("current state differs from the last shadow write's after-state "
                           "(a non-shadow write after the shadow service's last write)")
    return {"ok": False, "pipeline": pipeline, "reason": last_reason}
