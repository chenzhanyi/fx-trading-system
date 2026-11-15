"""Local Windows worker settings, task activity, and controller contact."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import tempfile
import time
from uuid import uuid4

from ..shadow.resources import (
    DEFAULT_CPU_PERCENT, DEFAULT_MEMORY_MIB, WORKSTATION_NAME, load_policy,
    load_settings, runtime_root, validate_limits,
)
from . import cache


VERSION = "1.0.0"
HEARTBEAT_FILE = "controller-seen.json"
LEASE_FILE = "cache-use.json"
MIGRATION_FILE = "cache-migration.json"
LOCK_FILE = "workstation.lock"
LEASE_LOG_FILE = "lease-sweep.log"
LEASE_GRACE_SECONDS = 10 * 60
_TASK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
_TASK_KIND = re.compile(r"[a-z][a-z0-9-]{0,39}")
_SHARING_ERRORS = {5, 32, 33}


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write_json(path: Path, obj: dict) -> None:
    fd, temp_path = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
    temporary = Path(temp_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(obj, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        deadline = time.monotonic() + 1
        while True:
            try:
                os.replace(temporary, path)
                break
            except OSError as exc:
                # A separate controller probe or worker may be reading the current file.
                if getattr(exc, "winerror", None) not in _SHARING_ERRORS or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _locked(root: Path, timeout: float = 4):
    root.mkdir(parents=True, exist_ok=True)
    with (root / LOCK_FILE).open("a+b") as handle:
        handle.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise RuntimeError("工作站正在更新設定或發布資料，請稍後重試") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def heartbeat(root: Path | None = None) -> dict:
    root = root or runtime_root()
    settings = load_settings(root)
    last_seen = _now().isoformat()
    _write_json(root / HEARTBEAT_FILE, {"last_seen": last_seen})
    return {"accepting": settings.get("accepting", True), "controller_last_seen": last_seen}


def _controller_contact(root: Path) -> tuple[str | None, bool]:
    try:
        seen = _read_json(root / HEARTBEAT_FILE, {}).get("last_seen")
        value = datetime.fromisoformat(seen.replace("Z", "+00:00"))
        elapsed = (_now() - value).total_seconds()
        return value.isoformat(), 0 <= elapsed <= 60
    except (ValueError, AttributeError, TypeError):
        return None, False


def _check_id(task_id: str) -> None:
    if not _TASK_ID.fullmatch(task_id):
        raise ValueError("工作站任務識別碼不合法")


def _leases(root: Path) -> dict:
    records = _read_json(root / LEASE_FILE, {})
    if not isinstance(records, dict):
        raise ValueError("工作站任務紀錄不合法")
    for task_id, entry in records.items():
        _check_id(task_id)
        if (not isinstance(entry, dict) or not isinstance(entry.get("started_at"), str)
                or not isinstance(entry.get("kind"), str) or not _TASK_KIND.fullmatch(entry["kind"])
                or not isinstance(entry.get("work_dir", _work_dir(task_id)), str)
                or not isinstance(entry.get("touched_at", ""), str)):
            raise ValueError("工作站任務紀錄不合法")
    return records


def _work_dir(task_id: str) -> str:
    return f"jobs/{task_id}"


def begin_use(root: Path, task_id: str, kind: str) -> dict:
    _check_id(task_id)
    if not _TASK_KIND.fullmatch(kind):
        raise ValueError("工作站任務類型不合法")
    with _locked(root, timeout=20):
        settings = load_settings(root)
        _recover_migration(root, settings)
        cache.validate_alias(root, settings)
        leases = _leases(root)
        existing = leases.get(task_id)
        if existing is not None:
            if existing["kind"] != kind:
                raise ValueError("相同工作站任務識別碼已用於不同類型")
        else:
            # The worker later publishes pid + creation time in <work_dir>/worker.pid.json;
            # together these are the identity the stale-lease sweep checks.
            leases[task_id] = {"kind": kind, "started_at": _now().isoformat(), "work_dir": _work_dir(task_id)}
            _write_json(root / LEASE_FILE, leases)
    return {"id": task_id}


def end_use(root: Path, task_id: str) -> dict:
    _check_id(task_id)
    with _locked(root, timeout=20):
        leases = _leases(root)
        if task_id in leases:
            if _active_pid(root, root / "jobs" / task_id):
                raise RuntimeError("工作站任務仍在執行，無法釋放")
            del leases[task_id]
            _write_json(root / LEASE_FILE, leases)
    return {"id": task_id}


def cache_put(root: Path, task_id: str, digest: str) -> dict:
    _check_id(task_id)
    if not cache.DIGEST.fullmatch(digest):
        raise ValueError("工作站行情校驗碼不合法")
    with _locked(root, timeout=20):
        leases = _leases(root)
        if task_id not in leases:
            raise RuntimeError("工作站資料傳輸缺少有效的任務紀錄")
        alias = cache.validate_alias(root, load_settings(root))
        source = root / "jobs" / task_id / f"{digest}.parquet"
        cache.publish(source, alias, digest)
        # Controller activity keeps a long transfer from looking idle to the sweep.
        leases[task_id] = {**leases[task_id], "touched_at": _now().isoformat()}
        _write_json(root / LEASE_FILE, leases)
    return {"sha256": digest}


def _matches_process(pid: int, created: str) -> bool:
    return _process_state(pid, created) != "dead"


def _process_state(pid: int, created: str) -> str:
    """Return "live", "dead" or "unknown" for the worker identified by pid + creation time."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "dead"
        except PermissionError:
            return "unknown"
        return "live"

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    get_times = kernel32.GetProcessTimes
    times_pointer = ctypes.POINTER(wintypes.FILETIME)
    get_times.argtypes = (wintypes.HANDLE, times_pointer, times_pointer, times_pointer, times_pointer)
    get_times.restype = wintypes.BOOL
    wait = kernel32.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    close = kernel32.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    handle = open_process(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER: PID no longer exists. Anything else (e.g. access denied) is unknown.
        return "dead" if ctypes.get_last_error() == 87 else "unknown"
    try:
        creation, exit_time, kernel, user = [wintypes.FILETIME() for _ in range(4)]
        if not get_times(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel), ctypes.byref(user)):
            return "unknown"
        filetime = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return "live" if str(filetime) == created and wait(handle, 0) != 0 else "dead"
    finally:
        close(handle)


def _active_pid(root: Path, job: Path) -> int | None:
    marker = _read_json(job / "worker.pid.json", None)
    if marker is None:
        return None
    if not isinstance(marker, dict) or type(marker.get("pid")) is not int or not 0 < marker["pid"] <= 0xffffffff:
        raise ValueError("工作站程序紀錄不合法")
    if (not isinstance(marker.get("executable"), str) or not isinstance(marker.get("manifest"), str)
            or Path(marker["executable"]).resolve() != (root / "runtime" / "python.exe").resolve()
            or Path(marker["manifest"]).resolve() != (job / "manifest.json").resolve()):
        return None
    if _matches_process(marker["pid"], marker.get("creation_filetime", "")):
        return marker["pid"]
    return None


def _parse_time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def _lease_verdict(root: Path, task_id: str, lease: dict, now: datetime) -> dict:
    """Judge one lease as live / stale / unknown. Only "stale" may ever be removed.

    Stale requires both: the lease and its work directory have been idle longer than
    LEASE_GRACE_SECONDS, and no live worker matches the identity the remote cancel
    path verifies (worker.pid.json: pid + creation time + manifest + executable).
    """
    def verdict(value, reason):
        return {"id": task_id, "kind": lease.get("kind"), "started_at": lease.get("started_at"),
                "verdict": value, "reason": reason}

    work_dir = lease.get("work_dir", _work_dir(task_id))
    if work_dir != _work_dir(task_id):
        return verdict("unknown", "work_dir_mismatch")
    started = _parse_time(lease.get("started_at"))
    if started is None or ("touched_at" in lease and _parse_time(lease["touched_at"]) is None):
        return verdict("unknown", "invalid_time")
    last = max(started, _parse_time(lease.get("touched_at")) or started)
    job = root / work_dir
    marker_path = job / "worker.pid.json"
    try:
        if job.is_dir():
            # Transfers land in the work directory; recent writes mean a controller is still active.
            for path in (job, *job.iterdir()):
                last = max(last, datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
        marker = _read_json(marker_path, None)
    except (OSError, ValueError):
        return verdict("unknown", "unreadable_work_dir")
    if marker is not None:
        if (not isinstance(marker, dict) or type(marker.get("pid")) is not int
                or not 0 < marker["pid"] <= 0xffffffff
                or not isinstance(marker.get("executable"), str) or not isinstance(marker.get("manifest"), str)
                or not isinstance(marker.get("creation_filetime"), str)
                or not marker["creation_filetime"].isdigit() or int(marker["creation_filetime"]) <= 0):
            return verdict("unknown", "invalid_worker_marker")
        try:
            same = (Path(marker["executable"]).resolve() == (root / "runtime" / "python.exe").resolve()
                    and Path(marker["manifest"]).resolve() == (job / "manifest.json").resolve())
        except (OSError, ValueError):
            same = False
        if not same:
            return verdict("unknown", "worker_identity_mismatch")
        state = _process_state(marker["pid"], marker["creation_filetime"])
        if state == "live":
            return verdict("live", "worker_running")
        if state != "dead":
            return verdict("unknown", "worker_unverifiable")
    idle = (now - last).total_seconds()
    if idle < LEASE_GRACE_SECONDS:
        return verdict("live", "within_grace")
    if marker is not None:
        return verdict("stale", "worker_exited")
    return verdict("stale", "no_worker" if job.is_dir() else "work_dir_missing")


def _append_lease_log(root: Path, records: list[dict], now: datetime) -> None:
    with (root / LEASE_LOG_FILE).open("a", encoding="utf-8") as stream:
        for record in records:
            entry = {"time": now.isoformat(), "lease_id": record["id"], "kind": record["kind"],
                     "started_at": record["started_at"], "reason": record["reason"]}
            for key in ("action", "verdict", "forced"):
                if key in record:
                    entry[key] = record[key]
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _sweep_leases(root: Path) -> dict:
    """Remove stale leases (caller holds the workstation lock); log before removing."""
    now = _now()
    leases = _leases(root)
    verdicts = [_lease_verdict(root, task_id, lease, now) for task_id, lease in leases.items()]
    stale = [item for item in verdicts if item["verdict"] == "stale"]
    if stale:
        _append_lease_log(root, stale, now)
        for item in stale:
            del leases[item["id"]]
        _write_json(root / LEASE_FILE, leases)
    return {"leases": verdicts, "removed": [item["id"] for item in stale]}


def _sweep_quietly(root: Path) -> None:
    # Automatic sweeps never break status or settings; an unlogged removal never happens.
    try:
        _sweep_leases(root)
    except OSError:
        pass


def sweep_leases(root: Path) -> dict:
    with _locked(root, timeout=20):
        settings = load_settings(root)
        _recover_migration(root, settings)
        result = _sweep_leases(root)
    return {**result, "grace_seconds": LEASE_GRACE_SECONDS}


def _marker_process_live(root: Path, task_id: str) -> bool:
    """Best effort for a damaged worker.pid.json: is a process with its pid + creation time alive?

    Only a marker whose executable and manifest still name this task can match; anything
    unreadable counts as "no match found" (the operator's --force covers that case).
    """
    job = root / _work_dir(task_id)
    try:
        marker = _read_json(job / "worker.pid.json", None)
    except (OSError, ValueError):
        return False
    if not isinstance(marker, dict):
        return False
    pid, created = marker.get("pid"), marker.get("creation_filetime")
    if type(pid) is not int or not 0 < pid <= 0xffffffff or not isinstance(created, (str, int)):
        return False
    try:
        if (Path(str(marker.get("executable"))).resolve() != (root / "runtime" / "python.exe").resolve()
                or Path(str(marker.get("manifest"))).resolve() != (job / "manifest.json").resolve()):
            return False
    except (OSError, ValueError):
        return False
    return _process_state(pid, str(created)) == "live"


def remove_lease(root: Path, task_id: str, force: bool = False) -> dict:
    """Operator-invoked removal of one lease; never called automatically.

    Refuses while a live worker matching the lease is found. A "stale" lease is removed as
    the sweep would; "live" (within grace, no worker found) and "unknown" verdicts (e.g. a
    damaged worker.pid.json) require ``force``. Every removal is logged first.
    """
    _check_id(task_id)
    if type(force) is not bool:
        raise ValueError("--force 必須為布林值")
    with _locked(root, timeout=20):
        leases = _leases(root)
        lease = leases.get(task_id)
        if lease is None:
            raise ValueError(f"工作站沒有任務紀錄 {task_id}")
        now = _now()
        judged = _lease_verdict(root, task_id, lease, now)
        if judged["reason"] == "worker_running" or _marker_process_live(root, task_id):
            raise RuntimeError(f"工作站任務 {task_id} 仍有執行中的程序，拒絕移除")
        if judged["verdict"] != "stale" and not force:
            raise RuntimeError(f"工作站任務 {task_id} 的判定為 {judged['verdict']}（{judged['reason']}），"
                               "確認沒有程序仍在使用後，加 --force 才會移除")
        record = {**judged, "action": "operator_remove", "forced": force}
        _append_lease_log(root, [record], now)
        del leases[task_id]
        _write_json(root / LEASE_FILE, leases)
    return {"removed": task_id, "verdict": judged["verdict"], "reason": judged["reason"], "forced": force}


def _active_tasks(root: Path) -> list[dict]:
    tasks = {task_id: {"id": task_id, "state": "assigned", **record}
             for task_id, record in _leases(root).items()}
    for marker in sorted((root / "jobs").glob("*/worker.pid.json")):
        directory = marker.parent
        pid = _active_pid(root, directory)
        if pid is not None:
            task = tasks.setdefault(directory.name, {"id": directory.name, "kind": "research"})
            task.update(state="running", pid=pid)
    return list(tasks.values())


def _recover_migration(root: Path, settings: dict) -> None:
    record_path = root / MIGRATION_FILE
    record = _read_json(record_path, None)
    if record is None:
        return
    token = record["token"]
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("工作站資料搬移紀錄不合法")
    alias = root / "cache"
    prepared = root / f"cache-preparing-{token}"
    backup = root / f"cache-preserved-{token}"
    if settings.get("data_dir") == record["data_dir"]:
        cache.validate_alias(root, settings)
        if cache.exists(backup) and cache.is_link(backup.lstat()):
            cache.remove_junction(backup)
    elif cache.exists(backup):
        if cache.exists(alias):
            if cache.exists(prepared):
                raise OSError("無法還原工作站資料目錄，快取目錄有衝突")
            alias.rename(prepared)
        backup.rename(alias)
    elif not record["had_alias"] and cache.exists(alias) and not cache.exists(prepared):
        alias.rename(prepared)
    if cache.exists(prepared):
        if cache.is_link(prepared.lstat()):
            cache.remove_junction(prepared)
        else:
            shutil.rmtree(prepared)
    record_path.unlink()


def _migrate(root: Path, old: dict, new: dict, destination: Path) -> None:
    alias = cache.validate_alias(root, old)
    old_destination = Path(old.get("data_dir", str(alias)))
    if old_destination == destination:
        alias.mkdir(exist_ok=True)
        _write_json(root / WORKSTATION_NAME, new)
        return
    if old_destination.is_relative_to(destination) or destination.is_relative_to(old_destination):
        raise ValueError("新的資料目錄不能位於目前資料目錄的上層或下層")

    token = uuid4().hex
    prepared = root / f"cache-preparing-{token}"
    backup = root / f"cache-preserved-{token}"
    had_alias = cache.exists(alias)
    _write_json(root / MIGRATION_FILE, {"token": token, "data_dir": str(destination), "had_alias": had_alias})
    try:
        transfer = (cache.copy_cache(alias, prepared) if destination == alias
                    else cache.prepare_external_cache(root, alias, destination))
        with transfer:
            if destination != alias:
                cache.make_junction(prepared, destination)
            if had_alias:
                alias.rename(backup)
            prepared.rename(alias)
            _write_json(root / WORKSTATION_NAME, new)
    finally:
        _recover_migration(root, load_settings(root))


def _status(root: Path, settings: dict) -> dict:
    alias = cache.validate_alias(root, settings)
    data_dir = Path(settings.get("data_dir", str(alias)))
    policy = load_policy(root)
    last_seen, connected = _controller_contact(root)
    cache_files, cache_bytes = cache.usage(data_dir)
    return {"accepting": settings.get("accepting", True), "data_dir": str(data_dir),
            "cpu_percent": policy.get("cpu_percent", DEFAULT_CPU_PERCENT),
            "memory_mib": policy.get("memory_mib", DEFAULT_MEMORY_MIB),
            "resource_limits_enabled": policy["enabled"], "controller_last_seen": last_seen,
            "connected": connected, "active_tasks": _active_tasks(root), "cache_files": cache_files,
            "cache_bytes": cache_bytes, "hostname": socket.gethostname(), "version": VERSION}


def status(root: Path) -> dict:
    with _locked(root):
        settings = load_settings(root)
        _recover_migration(root, settings)
        _sweep_quietly(root)
        return _status(root, settings)


def configure(root: Path, data_dir: str, cpu_percent: int, memory_mib: int,
              limits_enabled: bool | None = None) -> dict:
    validate_limits(cpu_percent, memory_mib)
    if limits_enabled is not None and type(limits_enabled) is not bool:
        raise ValueError("資源上限的啟用狀態必須為布林值")
    destination = cache.select_directory(root, data_dir)
    with _locked(root):
        settings = load_settings(root)
        _recover_migration(root, settings)
        load_policy(root)
        _sweep_quietly(root)
        if _active_tasks(root):
            raise RuntimeError("工作站仍有研究任務或資料傳輸紀錄，請等任務結束並確認清理後再儲存")
        updated = {**settings, "data_dir": str(destination), "cpu_percent": cpu_percent,
                   "memory_mib": memory_mib, "limits_enabled": True if limits_enabled is None else limits_enabled}
        _migrate(root, settings, updated, destination)
        return _status(root, updated)


def set_accepting(root: Path, accepting: bool) -> dict:
    if type(accepting) is not bool:
        raise ValueError("工作站接收狀態必須為布林值")
    with _locked(root):
        settings = load_settings(root)
        _recover_migration(root, settings)
        updated = {**settings, "accepting": accepting}
        _write_json(root / WORKSTATION_NAME, updated)
        _sweep_quietly(root)
        return _status(root, updated)
