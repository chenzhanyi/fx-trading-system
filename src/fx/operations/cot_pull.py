"""Nonblocking, persisted coordinator for two bridge reconciliations + COT poll + home sync."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "fx-operations-pull-v1"
STEPS = ("fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync")
_SERVERS = {"fxcm_demo02": ("fxcm-usddemo02", "FXCM-USDDemo02"),
            "fxcm_real03": ("fxcm-usdreal03", "FXCM-USDReal03")}
_LOCAL_LOCK = threading.Lock()


def _root(root=None) -> Path:
    if root is not None:
        return Path(root).resolve()
    from ..data import config
    return config.ROOT.resolve()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _path(root=None) -> Path:
    return _root(root) / ".cache" / "operations" / "pull-status.json"


def _default() -> dict:
    return {"schema": SCHEMA, "state": "idle", "cycle_id": None, "requested_at_utc": None,
            "requested_by": None, "started_at_utc": None, "finished_at_utc": None,
            "last_success_utc": None, "error_summary": None, "steps": []}


def _read(root=None) -> dict:
    try:
        value = json.loads(_path(root).read_text(encoding="utf-8"))
        if isinstance(value, dict) and value.get("schema") == SCHEMA:
            return value
    except (OSError, ValueError, UnicodeError):
        pass
    return _default()


def read_pull_status(root=None) -> dict:
    """Nonblocking read of the atomically persisted cycle snapshot."""
    value = _read(root)
    if value.get("state") == "running":
        probe = _cycle_lock(_root(root))
        if probe is not None:
            fcntl.flock(probe, fcntl.LOCK_UN)
            probe.close()
            return {**value, "state": "interrupted",
                    "error_summary": "流程程序已退出；可安全重新請求"}
    return value


def _cycle_lock(root: Path):
    path = root / ".cache" / "operations" / "pull-cycle.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        stream.close()
        return None
    return stream


def _write(value: dict, root=None) -> dict:
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fd, tmp = tempfile.mkstemp(prefix=".pull-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                stream.flush(); os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
    return value


def _bridge_settings(root: Path):
    from ..data import config
    settings = config.settings()
    bridge = settings.get("bridge") or {}
    state_file = Path(bridge.get("state_file", ".cache/bridge/status.json"))
    if not state_file.is_absolute():
        state_file = root / state_file
    return state_file


def _admission_dir(root: Path) -> Path:
    from ..data import config
    configured = config.path("runs_dir") / "_operations"
    return configured if Path(root).resolve() == config.ROOT.resolve() else Path(root) / "runs" / "_operations"


def _bridge_step(root: Path, step_id: str) -> dict:
    from .bridge_reconcile import request_for_source, reconcile_root
    source_id, expected_server = _SERVERS[step_id]
    state_path = _bridge_settings(root)
    result = request_for_source(state_path, source_id, expected_server=expected_server)
    result["step_id"] = step_id
    if result.get("state") != "requested":
        return result
    deadline = time.monotonic() + 180
    receipt_path = reconcile_root(state_path) / "receipts" / f"{result['request_id']}.json"
    while time.monotonic() < deadline:
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(2)
            continue
        result["receiver_receipt"] = receipt
        result["state"] = receipt.get("state", "unknown")
        if result["state"] == "completed" and result.get("source_empty_gaps"):
            result["state"] = "partial"
            result["error_summary"] = "可回補區間已驗證完成，但仍有來源無報價分鐘"
            return result
        if result["state"] not in {"awaiting_ea_bars", "partial"}:
            return result
        if result["state"] == "completed":
            return result
        time.sleep(2)
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        result["receiver_receipt"] = receipt
        result["state"] = receipt.get("state", "partial")
    except (OSError, ValueError):
        result["state"] = "awaiting_receiver"
    result["error_summary"] = "已提交本機補缺意圖；等待來源 heartbeat 與實際連續分鐘覆蓋驗證"
    return result


def _poll_step(root: Path) -> dict:
    from ..data import config
    import sys
    scripts = str(root / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import cot_poll_live
    from ..data.cot import CotStore
    data_root = config.cot_data_dir()
    base_sha = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
    base = CotStore.from_manifest_sha(data_root, base_sha, verify_sources=True)
    live = data_root / "live" / cot_poll_live.feed_id_for_manifest_sha(base.manifest_sha256)
    result = cot_poll_live.poll_once(data_root, base_sha, live)
    state = "error" if result.get("poll_error") else (
        "partial" if result.get("rejected_or_unavailable") else "success")
    return {"state": state, "error_summary": "CFTC 有報表未能核驗或收取" if state == "partial" else None,
            "result": result}


def _sync_step(root: Path) -> dict:
    from ..data import config
    from ..shadow.hosts import load_hosts
    import sys
    scripts = str(root / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import cot_sync_live_head
    settings = config.settings()
    host = load_hosts(settings).get("windows-mt4")
    if host is None:
        raise RuntimeError("設定中沒有 windows-mt4 COT sync worker")
    data_root = config.cot_data_dir()
    base_sha = cot_sync_live_head.DEFAULT_BASE_SHA
    return cot_sync_live_head.sync_once(host=host, cot_root=data_root, base_sha=base_sha,
        receipt_log=root / ".cache" / "cot-live-sync" / "sync-receipts.jsonl")


class PullCoordinator:
    def __init__(self, root=None, step_runners: dict | None = None):
        self.root = _root(root)
        self.runners = step_runners or {"fxcm_demo02": lambda: _bridge_step(self.root, "fxcm_demo02"),
            "fxcm_real03": lambda: _bridge_step(self.root, "fxcm_real03"),
            "cot_poll": lambda: _poll_step(self.root), "home_sync": lambda: _sync_step(self.root)}

    def request(self, requested_by="console") -> dict:
        with _LOCAL_LOCK:
            cycle_lock = _cycle_lock(self.root)
            if cycle_lock is None:
                status = _read(self.root)
                return {"accepted": True, "state": "already_running", "cycle_id": status.get("cycle_id"),
                        "status": status}
            status = _read(self.root)
            cycle_id = uuid.uuid4().hex
            if status.get("state") == "running":
                status.update(state="interrupted", error_summary="前一操作行程已退出；已釋放週期鎖")
            status = {**_default(), "state": "running", "cycle_id": cycle_id,
                      "requested_at_utc": _now(), "requested_by": str(requested_by)[:80],
                      "started_at_utc": _now(),
                      "steps": [{"id": step, "state": "queued", "started_at_utc": None,
                                 "finished_at_utc": None, "result": None, "error_summary": None}
                                for step in STEPS]}
            try:
                _write(status, self.root)
            except Exception:
                fcntl.flock(cycle_lock, fcntl.LOCK_UN)
                cycle_lock.close()
                raise
            self._cycle_lock_stream = cycle_lock
            thread = threading.Thread(target=self._run, args=(cycle_id,),
                                      name=f"operations-pull-{cycle_id[:8]}", daemon=True)
            thread.start()
            return {"accepted": True, "state": "running", "cycle_id": cycle_id, "status": status}

    def _run(self, cycle_id: str):
        from .work_lease import work_lease
        status = _read(self.root)
        if status.get("cycle_id") != cycle_id:
            stream = getattr(self, "_cycle_lock_stream", None)
            if stream is not None:
                fcntl.flock(stream, fcntl.LOCK_UN)
                stream.close()
                self._cycle_lock_stream = None
            return
        steps = status.get("steps", [])
        failures = []
        from .admission import AdmissionGate, AdmissionClosed
        try:
            gate = AdmissionGate(_admission_dir(self.root))
            with gate.work_lease(f"operations-pull:{cycle_id}"):
                with work_lease(self.root, blocking=True) as acquired:
                    if not acquired:
                        failures.append("共用操作租約未取得")
                    else:
                        self._run_steps(status, steps, failures)
            status["state"] = "completed_with_errors" if failures else "completed"
            status["error_summary"] = "; ".join(failures) or None
            status["finished_at_utc"] = _now()
            if not failures:
                status["last_success_utc"] = status["finished_at_utc"]
            _write(status, self.root)
        except AdmissionClosed as exc:
            status["state"], status["error_summary"] = "quiesced", str(exc)
            status["finished_at_utc"] = _now()
            _write(status, self.root)
        finally:
            stream = getattr(self, "_cycle_lock_stream", None)
            if stream is not None:
                fcntl.flock(stream, fcntl.LOCK_UN)
                stream.close()
                self._cycle_lock_stream = None

    def _run_steps(self, status, steps, failures):
        for row in steps:
            row["state"], row["started_at_utc"] = "running", _now()
            status["steps"] = steps; _write(status, self.root)
            try:
                result = self.runners[row["id"]]()
                row["result"] = result
                row["state"] = result.get("state", "success") if isinstance(result, dict) else "success"
                if row["state"] in {"error", "rejected", "offline", "partial", "awaiting_receiver",
                                     "awaiting_ea_bars", "unknown", "identity_mismatch"}:
                    failures.append(f"{row['id']}: {row['state']}")
                    row["error_summary"] = result.get("error_summary") if isinstance(result, dict) else None
            except Exception as exc:
                row["state"] = "error"
                row["error_summary"] = f"{type(exc).__name__}: {exc}"
                failures.append(f"{row['id']}: {row['error_summary']}")
            row["finished_at_utc"] = _now()
            _write(status, self.root)


def request_pull(root=None, requested_by="console") -> dict:
    return PullCoordinator(root).request(requested_by=requested_by)
