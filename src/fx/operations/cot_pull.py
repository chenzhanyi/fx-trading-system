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
STEPS = ("fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync", "oanda_history")
_WORKSTATIONS = {"fxcm_demo02": "windows-mt4", "fxcm_real03": "windows-office"}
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
    ws = _WORKSTATIONS[step_id]
    legacy_source_id, legacy_server = _SERVERS[step_id]
    state_path = _bridge_settings(root)
    sources = {}
    try:
        state = json.loads(Path(state_path).read_text(encoding="utf-8"))
        if isinstance(state, dict) and isinstance(state.get("sources"), dict):
            sources = state["sources"]
    except (OSError, ValueError):
        pass
    has_ws = any(k == ws or k.startswith(ws + "-i-") for k in sources)
    has_legacy = any(k == legacy_source_id or k.startswith(legacy_source_id + "-i-") for k in sources)
    if has_ws or (not has_legacy and bool(sources)):
        result = request_for_source(state_path, ws, expected_server=None)
    else:
        result = request_for_source(state_path, legacy_source_id, expected_server=legacy_server)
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
    from .cot_service import poll_once_and_refresh
    result = poll_once_and_refresh(root)
    return {**result, "error_summary": result["poll"].get("error_summary")}


def _sync_step(root: Path) -> dict:
    from .cot_service import sync_once_and_refresh
    return sync_once_and_refresh(root, "windows-mt4")


def _oanda_history_step(root: Path) -> dict:
    """歷史庫按已開啟的品種各續傳一頁 M1，剩餘頁和缺口由背景繼續。

    實時庫（data/live）仍不進回測歷史；這裡只是把以前要在終端機跑的
    fetch-oanda + build-derived 併入一鍵拉取。
    """
    from ..data import config, derived, oanda, store
    from ..data.history_catalog import catalog
    from .history_updates import linked_history_specs, selection, publish
    st = config.settings()["oanda"]
    client = oanda.Client(st["base_url"], config.oanda_key(),
                          timeout=st.get("timeout_s", 30), retries=st.get("retries", 4))
    data_dir = config.data_dir()
    symbols, failures = {}, []
    specs = linked_history_specs(data_dir, catalog(data_dir, config.symbols()))
    rows = selection(data_dir, specs)
    for sym, spec in specs.items():
        if not rows[sym]["enabled"]:
            continue
        try:
            before = oanda.last_oanda_time(data_dir, sym)
            got = oanda.fetch_symbol(client, sym, spec, data_dir, st["start"],
                                     page_size=st.get("page_size", 5000), log=lambda *_: None,
                                     max_pages=1, publish=lambda frame: publish(
                                         data_dir, sym, spec, rows[sym]["version"], frame))
            row = {"before": None if before is None else str(before), "last": got["last"],
                   "rows_written": got["rows_written"]}
            if got["rows_written"] and not any("-" in f.stem for f in store.m1_files(data_dir, sym)):
                since = int(before.year) if before is not None else None
                derived.build(data_dir, sym, log=lambda *_: None, since_year=since)
                row["derived_since_year"] = since
            symbols[sym] = row
        except Exception as exc:  # noqa: BLE001 - one symbol's failure must not hide the other
            failures.append(f"{sym}：{type(exc).__name__}: {str(exc)[:160]}")
            symbols[sym] = {"error": str(exc)[:200]}
    return {"state": "completed" if not failures else "failed", "symbols": symbols,
            "error_summary": "；".join(failures) or None}


class PullCoordinator:
    def __init__(self, root=None, step_runners: dict | None = None):
        self.root = _root(root)
        self.runners = step_runners or {"fxcm_demo02": lambda: _bridge_step(self.root, "fxcm_demo02"),
            "fxcm_real03": lambda: _bridge_step(self.root, "fxcm_real03"),
            "cot_poll": lambda: _poll_step(self.root), "home_sync": lambda: _sync_step(self.root),
            "oanda_history": lambda: _oanda_history_step(self.root)}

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
                row["state"] = result.get("state", "unknown") if isinstance(result, dict) else "unknown"
                # fresh / closed：來源已確認不需補數（新鮮或休市），不是失敗
                if row["state"] not in {"success", "completed", "fresh", "closed"}:
                    failures.append(f"{row['id']}: {row['state']}")
                    row["error_summary"] = ((result.get("error_summary") or result.get("reason") or
                                              result.get("detail")) if isinstance(result, dict) else None)
                    if not row["error_summary"]:
                        row["error_summary"] = f"步驟回傳非成功狀態：{row['state']}"
            except Exception as exc:
                row["state"] = "error"
                row["error_summary"] = f"{type(exc).__name__}: {exc}"
                failures.append(f"{row['id']}: {row['error_summary']}")
            row["finished_at_utc"] = _now()
            _write(status, self.root)


def request_pull(root=None, requested_by="console") -> dict:
    return PullCoordinator(root).request(requested_by=requested_by)
