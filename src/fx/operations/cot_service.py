"""Separate low-frequency COT poll/sync services sharing one maintenance lease."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .cot_status import read_status, refresh_release_status, update_status
from .cot_schedule import capture_schedule
from .work_lease import work_lease

DEFAULT_BASE_SHA = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
LEASE_RETRY_DELAYS_SECONDS = (15, 30, 45)
ADMISSION_RETRY_SECONDS = 5


def _root() -> Path:
    from ..data import config
    return config.ROOT.resolve()


def _operation_root(root: Path) -> Path:
    return root / ".cache" / "operations"


def _admission_root(root: Path) -> Path:
    from ..data import config
    configured = config.path("runs_dir") / "_operations"
    return configured if Path(root).resolve() == config.ROOT.resolve() else Path(root) / "runs" / "_operations"


@contextmanager
def _singleton(root: Path, service: str):
    path = _operation_root(root) / f"{service}.daemon.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"{service} daemon is already active") from None
        stream.seek(0); stream.truncate()
        stream.write(json.dumps({"pid": os.getpid(), "started_at_utc": time.time()})); stream.flush()
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _run_poll_once(root: Path) -> dict:
    from ..data import config
    data_root = config.cot_data_dir()
    import sys
    scripts = str(root / "scripts")
    if scripts not in sys.path: sys.path.insert(0, scripts)
    import cot_poll_live
    live_root = data_root / "live" / cot_poll_live.feed_id_for_manifest_sha(DEFAULT_BASE_SHA)
    # poll_once verifies the pinned base once immediately before ingest. Do not
    # verify the complete immutable source corpus here as well (it is >1 GiB).
    return cot_poll_live.poll_once(data_root, DEFAULT_BASE_SHA, live_root)


def poll_once_and_refresh(root: Path, *, began: float | None = None) -> dict:
    """Run one already-leased poll and refresh every operator-visible receipt.

    Callers must hold the shared COT work lease (the daemon cycle does; the
    ordered console pull does too). Keeping this operation separate from lease
    acquisition prevents nested-lock deadlocks while making a manual pull
    immediately visible in status and the manager UI.
    """
    from ..data import config
    began = time.time() if began is None else began
    try:
        result = _run_poll_once(root)
    except Exception as exc:
        result = {"poll_error": type(exc).__name__, "reason": str(exc)}
    if result.get("skipped") == "another COT poll instance is active":
        old = read_status(root).get("poll", {})
        busy = {"state": "busy", "last_attempt_utc": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(began)),
            "last_success_utc": old.get("last_success_utc"),
            "retryable_lease_contention": True,
            "error_summary": "另一個 COT poll instance 正在執行",
            "last_result": result}
        saved = update_status({"poll": busy}, root)
        return {**busy, "status": saved}
    try:
        refreshed = refresh_release_status(root, base_sha=DEFAULT_BASE_SHA,
                                           cot_root=config.cot_data_dir())
        release = refreshed.get("latest_verified_release") if isinstance(refreshed, dict) else None
    except Exception as exc:
        release = read_status(root).get("latest_verified_release")
        result.setdefault("release_status_error", f"{type(exc).__name__}: {exc}")
    try:
        schedule = capture_schedule(root, cot_root=config.cot_data_dir(), base_sha=DEFAULT_BASE_SHA)
    except Exception as exc:
        schedule = read_status(root).get("schedule")
        result.setdefault("schedule_status_error", f"{type(exc).__name__}: {exc}")
    partial = bool(result.get("rejected_or_unavailable") or result.get("release_status_error")
                   or result.get("schedule_status_error"))
    poll_state = "error" if result.get("poll_error") else "partial" if partial else "success"
    old = read_status(root).get("poll", {})
    poll_status = {"state": poll_state,
        "last_attempt_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(began)),
        "last_success_utc": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                              if poll_state == "success" else old.get("last_success_utc")),
        "duration_seconds": round(time.time() - began, 2),
        "error_summary": result.get("reason") or
                         ("CFTC 報告／發布收據／官方排期有未核驗項目" if partial else None),
        "last_result": result}
    saved = update_status({"poll": poll_status, "latest_verified_release": release,
                           "schedule": schedule}, root)
    return {"state": poll_state, "result": result, "poll": poll_status,
            "latest_verified_release": release, "schedule": schedule,
            "status_updated_at_utc": saved.get("updated_at_utc")}


SYNC_SECONDARY_HOSTS = ("windows-office",)   # 主目標（家裡）之後順帶同步的工作站；失敗只記「部分完成」


def _run_sync_once(root: Path, host_id: str) -> dict:
    if host_id not in ("windows-mt4", *SYNC_SECONDARY_HOSTS):
        raise ValueError("COT sync is restricted to approved workers")
    from ..data import config
    from ..shadow.hosts import load_hosts
    import sys
    scripts = str(root / "scripts")
    if scripts not in sys.path: sys.path.insert(0, scripts)
    import cot_sync_live_head
    host = load_hosts(config.settings()).get(host_id)
    if host is None:
        raise RuntimeError(f"configured host {host_id} is unavailable")
    return cot_sync_live_head.sync_once(host=host, cot_root=config.cot_data_dir(),
        base_sha=DEFAULT_BASE_SHA,
        receipt_log=root / ".cache" / "cot-live-sync" / "sync-receipts.jsonl")


def _secondary_ready(host_id: str) -> bool:
    """次要目標須已啟用研究、且已裝好 COT 種子（cot_seed_worker.py）；未裝就跳過，不算失敗。"""
    from ..data import config
    from ..shadow.hosts import load_hosts
    host = load_hosts(config.settings()).get(host_id)
    return bool(host and host.enabled and host.research_enabled
                and host_id in (config.settings().get("cot_sync") or {}).get("seeded_hosts", []))


def sync_once_and_refresh(root: Path, host_id: str = "windows-mt4") -> dict:
    """Run a sync already protected by the shared work lease and persist status."""
    try:
        result = _run_sync_once(root, host_id)
        sync_status = {"state": "success", "last_success_utc": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "error_summary": None, "result": result}
    except Exception as exc:
        previous = read_status(root).get("sync", {})
        sync_status = {"state": "error", "last_success_utc": previous.get("last_success_utc"),
                       "error_summary": f"{type(exc).__name__}: {exc}"}
    # 次要目標（辦公室）：主目標成功後才同步；它失敗不改寫主目標的成功時間，只把整體標成部分完成
    secondary = {}
    if sync_status["state"] == "success":
        for extra in SYNC_SECONDARY_HOSTS:
            if extra == host_id or not _secondary_ready(extra):
                continue
            try:
                secondary[extra] = {"state": "success", "result": _run_sync_once(root, extra)}
            except Exception as exc:
                secondary[extra] = {"state": "error", "error_summary": f"{type(exc).__name__}: {exc}"}
        failed = [h for h, r in secondary.items() if r["state"] != "success"]
        if failed:
            sync_status = {**sync_status, "state": "partial",
                           "error_summary": "辦公室工作站 COT 同步失敗：" + secondary[failed[0]]["error_summary"]}
    if secondary:
        sync_status["secondary"] = secondary
    update_status({"sync": sync_status}, root)
    return {**sync_status, "error_summary": sync_status.get("error_summary")}


def _service_cycle(root: Path, service: str, host_id: str | None = None) -> dict:
    from ..data import config
    began = time.time()
    try:
        from .admission import AdmissionGate, AdmissionClosed
        gate = AdmissionGate(_admission_root(root))
        with gate.work_lease(f"{service}:{host_id or 'local'}"):
            with work_lease(root, blocking=False) as acquired:
                if not acquired:
                    busy = {"state": "busy", "last_attempt_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(began)),
                            "error_summary": "另一個 COT／維護流程持有共用工作租約",
                            "retryable_lease_contention": True}
                    if service == "cot-poll":
                        busy["last_success_utc"] = read_status(root).get("poll", {}).get("last_success_utc")
                    else:
                        busy["last_success_utc"] = read_status(root).get("sync", {}).get("last_success_utc")
                    key = "poll" if service == "cot-poll" else "sync"
                    saved = update_status({key: busy}, root)
                    return {**busy, "status": saved}
                if service == "cot-poll":
                    return poll_once_and_refresh(root, began=began)
                return sync_once_and_refresh(root, host_id or "windows-mt4")
    except AdmissionClosed as exc:
        key = "poll" if service == "cot-poll" else "sync"
        previous = read_status(root).get(key, {})
        last_error = previous.get("last_error")
        if previous.get("state") in ("error", "partial") and previous.get("error_summary"):
            last_error = {"state": previous.get("state"),
                          "last_attempt_utc": previous.get("last_attempt_utc"),
                          "error_summary": previous.get("error_summary")}
        stopped = {"state": "waiting_for_admission", "last_attempt_utc": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(began)), "last_success_utc": previous.get("last_success_utc"),
            "retryable_admission_closed": True, "last_error": last_error,
            "wait_reason": str(exc)}
        saved = update_status({key: stopped}, root)
        return {**stopped, "status": saved}
    except Exception as exc:
        err = {"state": "error", "last_attempt_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(began)),
               "error_summary": f"{type(exc).__name__}: {exc}", "duration_seconds": round(time.time() - began, 2)}
        if service == "cot-poll":
            err["last_success_utc"] = read_status(root).get("poll", {}).get("last_success_utc")
            return update_status({"poll": err}, root)
        err["last_success_utc"] = read_status(root).get("sync", {}).get("last_success_utc")
        return update_status({"sync": err}, root)


def _wait_for_admission_open(root: Path, *, stop_event=None,
                             interval_seconds: float = ADMISSION_RETRY_SECONDS) -> bool:
    """Poll only the local gate; return once reopened or when shutdown is requested."""
    from .admission import AdmissionGate
    gate = AdmissionGate(_admission_root(root))
    while gate.status().get("closed"):
        if stop_event is not None:
            if stop_event.wait(max(0.1, interval_seconds)):
                return False
        else:
            time.sleep(max(0.1, interval_seconds))
    return True


def _manager_supervisor_valid(root: Path, service: str, *, wait_seconds: float = 2.0) -> bool:
    """Require the signed service-runner receipt and its held singleton lock."""
    expected_dir = (Path(root).resolve() / ".cache" / "service-manager" / "services")
    expected_lock = expected_dir / f"{service}.lock"
    expected_state = expected_dir / f"{service}.json"
    if (os.environ.get("FX_MANAGER_SERVICE") != service
            or os.environ.get("FX_MANAGER_LOCK_FILE") != str(expected_lock)
            or os.environ.get("FX_MANAGER_STATE_FILE") != str(expected_state)):
        return False
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            state = json.loads(expected_state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if (state.get("service") == service and state.get("state") == "running"
                and state.get("child_pid") == os.getpid()
                and state.get("supervisor_pid") == os.getppid()):
            try:
                expected_lock.parent.mkdir(parents=True, exist_ok=True)
                with expected_lock.open("a+") as stream:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return True
                    else:
                        fcntl.flock(stream, fcntl.LOCK_UN)
            except OSError:
                return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def daemon(service: str, *, interval_seconds: int = 900, host_id: str = "windows-mt4",
           root: Path | None = None, stop_event=None, once: bool = False):
    if interval_seconds < 300:
        raise ValueError("daemon interval must be at least 300 seconds")
    root = Path(root or _root()).resolve()
    if not once and root == _root().resolve() and not _manager_supervisor_valid(root, service):
        raise RuntimeError("正式 COT 常駐只能由管理 App／service_runner 啟動；請用 scripts/system_manager.py start")
    with _singleton(root, service):
        while True:
            result = _service_cycle(root, service, host_id)
            print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
            if once:
                return result
            if result.get("retryable_admission_closed"):
                if _wait_for_admission_open(root, stop_event=stop_event):
                    continue
                return result
            for delay in LEASE_RETRY_DELAYS_SECONDS:
                if not result.get("retryable_lease_contention"):
                    break
                stopped = (stop_event.wait(delay) if stop_event is not None else
                           (time.sleep(delay) or False))
                if stopped:
                    return result
                result = _service_cycle(root, service, host_id)
                print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
            if stop_event is not None and stop_event.wait(interval_seconds):
                return result
            if stop_event is None:
                time.sleep(interval_seconds)


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("poll-daemon", "sync-daemon"):
        command = sub.add_parser(name)
        command.add_argument("--interval-seconds", type=int, default=900)
        command.add_argument("--once", action="store_true")
        if name == "sync-daemon":
            command.add_argument("--host", choices=("windows-mt4",), default="windows-mt4")
    args = parser.parse_args(argv)
    service = "cot-poll" if args.command == "poll-daemon" else "cot-sync"
    if not args.once and not _manager_supervisor_valid(Path(_root()).resolve(), service):
        parser.error(f"正式 COT 常駐只能由管理 App 啟動；請執行 scripts/system_manager.py start {service}")
    daemon(service, interval_seconds=args.interval_seconds,
           host_id=getattr(args, "host", "windows-mt4"), once=args.once)


if __name__ == "__main__":
    main()
