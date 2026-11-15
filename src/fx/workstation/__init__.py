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
                or not isinstance(entry.get("kind"), str) or not _TASK_KIND.fullmatch(entry["kind"])):
            raise ValueError("工作站任務紀錄不合法")
    return records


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
            leases[task_id] = {"kind": kind, "started_at": _now().isoformat()}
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
        if task_id not in _leases(root):
            raise RuntimeError("工作站資料傳輸缺少有效的任務紀錄")
        alias = cache.validate_alias(root, load_settings(root))
        source = root / "jobs" / task_id / f"{digest}.parquet"
        cache.publish(source, alias, digest)
    return {"sha256": digest}


def _matches_process(pid: int, created: str) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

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
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID no longer exists.
    try:
        creation, exit_time, kernel, user = [wintypes.FILETIME() for _ in range(4)]
        if not get_times(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel), ctypes.byref(user)):
            return True
        filetime = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return str(filetime) == created and wait(handle, 0) != 0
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
        return _status(root, updated)
