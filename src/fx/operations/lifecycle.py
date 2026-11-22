"""Durable clean-stop and login-recovery record for the local manager UI."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from datetime import datetime, timezone

SCHEMA = "fx-manager-recovery-v1"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _root(root=None):
    if root is not None:
        return Path(root).resolve()
    from ..data import config
    return config.ROOT.resolve()


def lifecycle_path(root=None):
    return _root(root) / ".cache" / "service-manager" / "lifecycle.json"


def recovery_log_path(root=None):
    return _root(root) / ".cache" / "service-manager" / "recovery.jsonl"


def session_identity():
    boot_uuid = None
    asid = None
    try:
        result = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], capture_output=True,
                                text=True, timeout=.5)
        if result.returncode == 0:
            boot_uuid = result.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        uid = os.getuid()
        result = subprocess.run(["/bin/launchctl", "print", f"gui/{uid}"], capture_output=True,
                                text=True, timeout=.5)
        if result.returncode == 0:
            match = re.search(r"\basid\s*=\s*(\d+)", result.stdout)
            asid = match.group(1) if match else None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"boot_uuid": boot_uuid, "asid": asid}


def _default():
    return {"schema": SCHEMA, "state": "unknown", "armed": False,
            "notice_needed": False, "message": "", "armed_at_utc": None,
            "recovered_at_utc": None, "previous_session": None,
            "current_session": None, "last_known": None,
            "log_path": str(recovery_log_path())}


def read_recovery(root=None):
    path = lifecycle_path(root)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict) and value.get("schema") == SCHEMA:
            value["log_path"] = str(recovery_log_path(root))
            return value
    except (OSError, ValueError, TypeError, UnicodeError):
        pass
    value = _default(); value["log_path"] = str(recovery_log_path(root))
    return value


def set_armed(last_known: dict | None = None, root=None):
    return _mutate(root, lambda value: {
        **value, "state": "recovered" if value.get("notice_needed") else "armed",
        "armed": True, "armed_at_utc": _now(), "last_known": _compact(last_known) or value.get("last_known"),
        "message": value.get("message", ""), "current_session": session_identity()})


def observe(last_known: dict, root=None):
    """Refresh compact receipt data from the native manager, never from status GET."""
    def change(value):
        if not value.get("armed"):
            return value
        return {**value, "last_known": _compact(last_known)}
    return _mutate(root, change)


def _compact(snapshot):
    if not isinstance(snapshot, dict): return None
    services = []
    for row in snapshot.get("services", []):
        if isinstance(row, dict):
            services.append({key: row.get(key) for key in
                             ("id", "state", "last_success_utc", "success_meaning", "heartbeat_state")})
    cot = snapshot.get("cot_report") or {}
    release = cot.get("latest_verified_release") or {}
    def selected(source, keys):
        return {key: source.get(key) for key in keys if source.get(key) is not None}
    return {"observed_at_utc": _now(), "services": services,
            "market_receipts": snapshot.get("market_receipts") or {},
            "cot": {"poll": selected(cot.get("poll") or {}, ("state", "last_success_utc", "last_attempt_utc")),
                    "sync": selected(cot.get("sync") or {}, ("state", "last_success_utc", "last_attempt_utc")),
                    "latest_release": selected(release, ("report_date", "updated_local_date", "release_precision",
                        "release_time_status", "receipt_time_utc", "effective_availability_lower_bound_utc"))}}


def mark_clean(root=None):
    return _mutate(root, lambda value: {**value, "state": "clean", "armed": False,
        "notice_needed": False, "message": "", "clean_stopped_at_utc": _now(),
        "current_session": session_identity()})


def record_login_recovery(root=None):
    path = lifecycle_path(root); path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = _read_unlocked(path, root)
        current = session_identity()
        previous = value.get("current_session")
        changed = bool(previous and current.get("boot_uuid") and current.get("asid") and
                       (previous.get("boot_uuid"), previous.get("asid")) !=
                       (current.get("boot_uuid"), current.get("asid")))
        event = None
        if value.get("armed") and changed:
            recovered = _now()
            message = "上次運行未記錄成功的全停；請檢查登入期間的行情與服務空窗。"
            value.update(state="recovered", notice_needed=True, message=message,
                         previous_session=previous, current_session=current,
                         recovered_at_utc=recovered)
            event = {"schema": SCHEMA, "event": "unclean-session-recovery",
                     "recovered_at_utc": recovered, "previous_session": previous,
                     "current_session": current, "armed_at_utc": value.get("armed_at_utc"),
                     "last_known": value.get("last_known"), "message": message}
        elif not value.get("armed"):
            value["current_session"] = current
        _write_unlocked(path, value, root)
        if event is not None:
            with recovery_log_path(root).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
                stream.flush(); os.fsync(stream.fileno())
        return {**value, "log_path": str(recovery_log_path(root))}


def _mutate(root, change):
    path = lifecycle_path(root); path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = change(_read_unlocked(path, root))
        _write_unlocked(path, value, root)
        return {**value, "log_path": str(recovery_log_path(root))}


def _read_unlocked(path, root):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict) and value.get("schema") == SCHEMA:
            return value
    except (OSError, ValueError, TypeError, UnicodeError):
        pass
    value = _default(); value["log_path"] = str(recovery_log_path(root))
    return value


def _write_unlocked(path, value, root):
    value = {**value, "schema": SCHEMA, "log_path": str(recovery_log_path(root))}
    fd, tmp = tempfile.mkstemp(prefix=".manager-life-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def acknowledge_notice(root=None):
    """操作員在控制台按「我已確認」：只清除提示，不改變目前是否已武裝（armed）。"""
    return _mutate(root, lambda value: {**value, "notice_needed": False,
        "state": "armed" if value.get("armed") else value.get("state", "unknown"),
        "acknowledged_at_utc": _now()})
