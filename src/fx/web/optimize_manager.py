"""Persistent queue for comparing a frozen strategy on the tuning segment."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .. import remote_timeout
from ..backtest.segments import segment_range
from ..backtest.costs import backtest_overrides_mismatch
from ..data.config import settings
from ..data.store import m1_dir
from ..shadow.hosts import load_hosts, probe
from ..stratgen.freeze import freeze_status
from ..stratgen.sheet import param_range, parse
from ..strategies.loader import CODE_RE, StrategyLoadError, load_module
from .api import ApiError, _file_stat_signature, clean
from .jobs import OPTIMIZE_TFS, validate
from .optimize import MANUAL_DEEP_MAX_CASES, MAX_CASES, make_cases
from .optimize_remote import RemoteUploadError, WorkerMemoryError

BATCH_RE = re.compile(r"[a-f0-9]{12}")
CLIENT_REF_RE = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
# 篩選口徑（2026-11-23 篩選改進計劃）：固定 screen.lots 手、數據點差、滑點 0，與篩選門 1–2 的基準回測同一口徑；
# 每組另記按 fx.screen.core.metrics 算的點數成績（不複製公式）。美元成績照舊記在 summary。
BASES = ("usd", "screen")
STRATEGY_FILES = ("規則單.md", "strategy.py", "凍結.json")
METRICS = ("n_trades", "net_pnl_usd", "max_drawdown_pct", "expectancy_usd", "win_rate")
WAITING_FOR_WORKER = "等待 Windows 工作站就緒"
CONTRACT_KIND = "contract"


class CaseContractError(RuntimeError):
    """The case no longer matches its registered freeze, window, market data or cost basis."""
WAITING_FOR_ACCEPTANCE = "Windows 工作站暫停接收研究任務"
WAITING_FOR_CAPACITY = "等待工作站空出運算位置（影子運行優先）"
# 控制台停止前排空期間不開始新的調優案例；案例保持排隊，解除後自動接續。
WAITING_FOR_ADMISSION = "控制台維護中，暫不開始新的調優案例；維護結束後自動繼續"


class Optimizer:
    def __init__(self, jobs, *, worker_slots=None, admission=None):
        from .worker_slots import WorkerSlots

        self.jobs, self.app = jobs, jobs.app
        self.service_owned = getattr(self.app, "research_owner_fd", None) is not None
        self.worker_slots = worker_slots if worker_slots is not None else WorkerSlots()
        # Console admission gate (operations.admission.AdmissionGate). Every case start takes
        # a bounded work lease; a closed gate leaves the case queued instead of starting it.
        self.admission = admission
        self.root = self.app.runs_dir / "_optimization"
        self._batch_cache: dict[Path, tuple[tuple, object]] = {}
        self._batch_cache_lock = threading.Lock()
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = None
        self.active = set()
        self.batch_threads = set()

    def close(self):
        self.stop.set()
        self.wake.set()
        # Stop dispatch first, then give active workers time to cancel their
        # bounded local/remote transports. Never join while holding self.lock.
        current = threading.current_thread()
        dispatch = self.thread
        if dispatch is not None and dispatch is not current:
            dispatch.join(timeout=2)
        with self.lock:
            running = list(self.batch_threads)
        deadline = time.monotonic() + 18
        for thread in running:
            if thread is not current:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        # Batch files are the durable queue. Requeue only interrupted work;
        # completed and failed cases are historical results and stay intact.
        if self.root.is_dir():
            with self._dispatch_lease() as owned:
                if owned:
                    self._requeue_interrupted()

    def _requeue_interrupted(self, *, crash=False):
        with self.lock:
            for batch in self._batches():
                changed = False
                held = None
                for case in batch.get("cases", []):
                    if case.get("status") == "running":
                        if crash:
                            tag = f"opt-{batch['id']}-{case['id']}"
                            if not self.jobs.completed_run(tag, case.get("request") or {}, "optimize"):
                                case["interruptions"] = case.get("interruptions", 0) + 1
                                if not case.get("supervised"):
                                    # An old console never passed its lock to the local subprocess
                                    # and did not journal remote launches. Its pid alone is not proof.
                                    held = "舊平台工作是否停止仍待核對，請先查看原案例結果"
                                elif case["interruptions"] >= 3:
                                    held = "同一調優案例已連續中斷三次，請先查看原案例結果"
                        case.update(status="queued", message="平台已停止，任務中斷；重啟後會繼續")
                        changed = True
                if changed or batch.get("status") == "running":
                    batch.update(status="paused" if held else "queued", message=held or "平台已停止，未完成項目已排回隊列")
                    self._write(batch)

    def start(self):
        with self.lock:
            if self.root.is_dir():
                self._ensure_thread()

    def _strategy(self, code):
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            raise ApiError(404, "找不到策略")
        directory = self.app.strategies_dir / code
        if directory.is_symlink() or any((directory / name).is_symlink() for name in STRATEGY_FILES):
            raise ApiError(409, "請選擇具有一般檔案的凍結策略")
        frozen = freeze_status(directory)
        if frozen["status"] != "frozen" or frozen.get("deps_changed"):
            raise ApiError(409, "請先確認策略已凍結且校驗紀錄對應目前版本")
        try:
            sheet = parse(directory / STRATEGY_FILES[0])
            module = load_module(directory)
        except (ValueError, OSError, StrategyLoadError) as exc:
            raise ApiError(400, str(exc)) from None
        base_tf = sheet.info_value("判定週期")
        if base_tf not in OPTIMIZE_TFS:
            raise ApiError(400, "策略的判定週期不支援回測")
        allowed = getattr(module, "TUNING_TIMEFRAMES", ())
        if not isinstance(allowed, (list, tuple)) or any(tf not in OPTIMIZE_TFS for tf in allowed):
            raise ApiError(400, "策略宣告的 TUNING_TIMEFRAMES 無效")
        timeframes = list(dict.fromkeys([base_tf, *allowed]))
        ranges = {p.name: param_range(p) for p in sheet.params}
        params = []
        for name, default in module.DEFAULTS.items():
            if isinstance(default, bool):
                values = list(dict.fromkeys(ranges.get(name) or [default]))
                if not all(type(x) is bool for x in values) or default not in values:
                    raise ApiError(400, f"{name} 的開關選項無效")
                params.append({"name": name, "default": default, "choices": values, "fixed": len(values) == 1})
            elif type(default) in (int, float):
                lo, hi = ranges.get(name) or (default, default)
                params.append({"name": name, "default": default, "lo": lo, "hi": hi,
                               "is_int": type(default) is int, "fixed": lo == hi})
            else:
                raise ApiError(400, f"{name} 的參數類型暫不支援調優")
        return directory, module.Strategy, frozen, {
            "strategy": code, "symbol": self.app.check_symbol(sheet.info_value("品種")),
            "tf": base_tf, "timeframes": timeframes, "params": params,
        }

    def _batches(self):
        if not self.root.is_dir():
            return
        present = set()
        for path in self.root.glob("*/batch.json"):
            if BATCH_RE.fullmatch(path.parent.name):
                present.add(path)
                try:
                    yield self._load_batch(path)
                except (OSError, ValueError):
                    continue
        with self._batch_cache_lock:
            for gone in set(self._batch_cache) - present:
                del self._batch_cache[gone]

    def _load_batch(self, path: Path):
        """batch.json 按檔案簽名快取。派發迴圈每 5 秒掃一遍全部批次（上百份、合計十幾 MB）；
        共用的 App.load_json 只留 64 份且滿了整個清空，批次一多就每輪全部重新解析。
        語義與 App.load_json 相同：簽名不變回傳同一物件；寫回檔案後簽名改變即重讀。"""
        signature = _file_stat_signature(path.stat())
        with self._batch_cache_lock:
            hit = self._batch_cache.get(path)
            if hit is not None and hit[0] == signature:
                return hit[1]
        obj = clean(json.loads(path.read_text(encoding="utf-8")))
        with self._batch_cache_lock:
            self._batch_cache[path] = (signature, obj)
        return obj

    def occupied_workers(self) -> set[str]:
        """Stations already assigned a queued, running, or paused optimization."""
        with self.lock:
            return {b.get("worker") or "local" for b in self._batches()
                    if b.get("status") in ("queued", "running", "paused")}

    def summary(self):
        """HUD 用的輕量摘要：執行中與排隊中的調優批次。讀檔失敗時回零，不拋錯。"""
        empty = {"running": 0, "queued": 0, "active": []}
        try:
            rows = [b for b in self._batches() if b.get("status") in ("queued", "running", "paused")]
            rows.sort(key=lambda b: str(b.get("created", "")))
            active = []
            for b in rows:
                cases = b.get("cases") or []
                active.append({
                    "id": b.get("id"), "strategy": b.get("strategy"), "name": b.get("strategy"),
                    "version": b.get("version"), "status": b.get("status"),
                    "worker": b.get("worker"),
                    "cases_done": sum(c.get("status") in ("done", "failed") for c in cases),
                    "cases_total": len(cases), "message": b.get("message"),
                })
            return clean({"running": sum(a["status"] == "running" for a in active),
                          "queued": sum(a["status"] != "running" for a in active), "active": active})
        except Exception:
            return empty

    def _ensure_thread(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._dispatch, daemon=True, name="optimizer")
            self.thread.start()

    def describe(self, code, workers=()):
        _, _, frozen, info = self._strategy(code)
        start, end = segment_range(self.app.segments, "tune")
        with self.lock:
            self._ensure_thread()
            batches = sorted((b for b in self._batches() if b["strategy"] == code),
                             key=lambda b: b["created"], reverse=True)
        return {**info, "version": frozen["version"], "sheet_sha256": frozen["sheet_sha256"],
                "code_sha256": frozen["code_sha256"], "start": str(start.date()), "end": str(end.date()),
                "max_cases": MAX_CASES, "manual_deep_max_cases": MANUAL_DEEP_MAX_CASES, "workers": list(workers),
                "batches": [self._public(b, include_cases=False) for b in batches]}

    def _write(self, batch):
        path = self.root / batch["id"] / "batch.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(batch, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        os.replace(tmp, path)

    def _market_files(self, request):
        start = pd.Timestamp(request["start"]) - pd.Timedelta(days=request["warmup_days"])
        last = pd.Timestamp(request["end"]) - pd.Timedelta(minutes=1)
        directory = m1_dir(self.app.data_dir, request["symbol"])
        files = {}
        for year in range(start.year, last.year + 1):
            try:
                stat = (directory / f"{year}.parquet").stat()
            except FileNotFoundError:
                continue
            files[str(year)] = [stat.st_size, stat.st_mtime_ns]
        return files

    def _batch_hashes(self, batch):
        keys = ("sheet_sha256", "code_sha256")
        if any(k in batch for k in keys):
            return {k: batch.get(k) for k in keys}
        # Earlier batches kept the immutable strategy copy without duplicating its hashes in batch.json.
        directory = self.root / batch["id"] / "strategies" / batch["strategy"]
        if not directory.is_dir():
            return {}
        frozen = freeze_status(directory)
        if frozen["status"] == "frozen" and frozen["version"] == batch.get("version"):
            return {k: frozen[k] for k in keys}
        return {}

    def _public(self, batch, *, include_cases=True):
        out = {k: v for k, v in batch.items() if k not in {"cases", "market_files"}}
        if batch.get("client_ref"):
            out.update(self._batch_hashes(batch))
        out["total"] = len(batch["cases"])
        out["completed"] = sum(c["status"] in ("done", "failed") for c in batch["cases"])
        out["failed"] = sum(c["status"] == "failed" for c in batch["cases"])
        out["can_retry_memory"] = bool(batch["worker"] and batch["status"] in ("failed", "done", "paused")
                                       and any(Optimizer._memory_failure(c) for c in batch["cases"]))
        if include_cases:
            out["cases"] = [
                {**{k: v for k, v in c.items() if k != "request"},
                 "message": "Windows 工作站記憶體不足"
                 if Optimizer._memory_failure(c) and not c.get("error_kind") else c["message"]}
                for c in batch["cases"]
            ]
        return clean(out)

    @staticmethod
    def _memory_failure(case):
        return case["status"] == "failed" and (
            case.get("error_kind") == "out_of_memory" or "MemoryError:" in case.get("message", "")
        )

    def retry_memory(self, code, batch_id):
        with self.lock:
            self.get(code, batch_id)
            path = self.root / batch_id / "batch.json"
            batch = json.loads(path.read_text(encoding="utf-8"))
            if not self._public(batch, include_cases=False)["can_retry_memory"]:
                raise ApiError(409, "目前沒有可重試的記憶體不足任務")
            if batch["status"] != "paused" and sum(
                b["status"] in ("queued", "running", "paused") for b in self._batches()
            ) >= 16:
                raise ApiError(409, "調優隊列已滿")
            for case in batch["cases"]:
                if self._memory_failure(case):
                    case.update(status="queued", message="")
                    case.pop("error_kind", None)
            batch.update(status="queued", message="")
            self._write(batch)
            self.wake.set()
            return self._public(batch)

    def retry_failed_cases(self, code, batch_id, client_ref):
        """Requeue transient failed candidates of one finished formal grid (memory, remote crash).

        Contract violations are never requeued. Returns None when nothing can be retried.
        """
        if (not isinstance(code, str) or not CODE_RE.fullmatch(code)
                or not isinstance(batch_id, str) or not BATCH_RE.fullmatch(batch_id)
                or not isinstance(client_ref, str) or not re.fullmatch(
                    rf"tb-[0-9a-f]{{12}}-{re.escape(code)}-(?:grid|scan-[A-Za-z_][A-Za-z0-9_]*)", client_ref)):
            return None
        with self.lock:
            path = self.root / batch_id / "batch.json"
            try:
                if path.is_symlink() or path.parent.is_symlink():
                    return None
                batch = json.loads(path.read_text(encoding="utf-8"))
                if (batch["id"] != batch_id or batch["strategy"] != code or batch.get("client_ref") != client_ref
                        or batch.get("basis") != "screen" or batch.get("mode") != "manual"
                        or batch["status"] not in ("done", "failed")):
                    return None
                failed = [c for c in batch["cases"] if c["status"] == "failed"]
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return None
            if not failed or any(c.get("error_kind") == CONTRACT_KIND for c in failed):
                return None
            if self.stop.is_set() or sum(
                    b.get("status") in ("queued", "running", "paused") for b in self._batches()) >= 16:
                raise ApiError(409, "調優隊列已滿，稍後重試暫時失敗的候選")
            for case in failed:
                case.update(status="queued", message="")
                case.pop("error_kind", None)
            batch["case_retries"] = int(batch.get("case_retries") or 0) + 1
            batch.update(status="queued", message="暫時失敗的候選已排回隊列重試")
            self._write(batch)
            self._ensure_thread()
            self.wake.set()
            return self._public(batch)

    def _unstarted_upload_evidence(self, batch):
        """Prove that every original case failed before any remote worker was launched."""
        code, worker = batch["strategy"], batch["worker"]
        prefix = f"opt-{batch['id']}-"
        cases = batch["cases"]
        if not isinstance(cases, list) or not 1 <= len(cases) <= MAX_CASES:
            return None
        first = cases[0]["request"]
        shared = {k: v for k, v in first.items() if k != "params"}
        created = datetime.fromisoformat(batch["created"])
        if created.tzinfo is None:
            return None
        earliest, latest = int(created.timestamp()), int(time.time())
        tune_start, tune_end = (str(t.date()) for t in segment_range(self.app.segments, "tune"))
        market = batch.get("market_files")
        sheet = parse(self.app.strategies_dir / code / STRATEGY_FILES[0])
        if ((batch["start"], batch["end"]) != (tune_start, tune_end)
                or (first["start"], first["end"]) != (tune_start, tune_end)
                or first["symbol"] not in self.app.symbols or first["symbol"] != sheet.info_value("品種")
                or first["tf"] != sheet.info_value("判定週期") or first["tf"] not in OPTIMIZE_TFS
                or type(first["warmup_days"]) is not int or first["warmup_days"] < 0
                or not isinstance(market, dict) or not market or self._market_files(first) != market
                or first["strategy"] != code or first["cost"] != "data" or first["slippage"] != 0
                or first["sizing"] != "fixed" or first["size"] != batch["lots"]
                or first["spread"] is not None or first.get("base_run") is not None
                or any(first[k] != 0 for k in ("commission_usd_per_lot", "trade_through_pips"))):
            return None
        expected_message = str(RemoteUploadError(255, "connection_timeout"))
        expected = {}
        for index, case in enumerate(cases, 1):
            request = case["request"]
            if (case["id"] != f"{index:02}" or case["baseline"] is not (index == 1)
                    or case["status"] != "failed" or case["message"] != expected_message or case.get("error_kind")
                    or case["run_id"] is not None or case["summary"] is not None
                    or case.get("pips") is not None or case.get("costs") is not None
                    or case["tf"] != first["tf"] or not isinstance(case["params"], dict)
                    or json.dumps(case["params"], sort_keys=True) != json.dumps(request["params"], sort_keys=True)
                    or {k: v for k, v in request.items() if k != "params"} != shared):
                return None
            expected[prefix + case["id"]] = case
        # Even a partial result directory or an unsettled cancellation contradicts a safe retry.
        if any(self.app.runs_dir.glob(f"*_{prefix}*")):
            return None
        cache = self.app.strategies_dir.parent / ".cache"
        diagnostic = cache / "service-manager" / "remote-cancel-uncertain.json"
        if diagnostic.exists():
            pending = json.loads(diagnostic.read_text(encoding="utf-8"))["pending"]
            if not isinstance(pending, list) or any(p["tag"].startswith(prefix) for p in pending):
                return None

        path = remote_timeout.telemetry_path(self.app.strategies_dir.parent)
        found = {}
        tag_bytes = prefix.encode()
        # The estimator's bounded tail drops malformed rows. Recovery needs the entire history
        # so a second dispatch or an unreadable record bearing this tag cannot be overlooked.
        with path.open("rb") as stream, remote_timeout._file_lock(path.with_suffix(path.suffix + ".lock")):
            for line in stream:
                if tag_bytes not in line:
                    continue
                row = json.loads(line)
                tag = row["run_id"]
                if not tag.startswith(prefix):
                    continue
                details = row["details"]
                if (tag not in expected or tag in found or type(row["schema"]) is not int
                        or row["schema"] != remote_timeout.SCHEMA or row["reason"] != "preflight_failed"
                        or row["status"] != "scp_upload_failure" or row["stage"] != "preflight"
                        or row["identity_match"] is not False or row.get("error_kind") not in (None, "scp_upload_failure")
                        or details["worker_id"] != worker or details["strategy_key"] != code
                        or details["artifact_upload_failure"] != "connection_timeout"
                        or type(details["artifact_upload_returncode"]) is not int or details["artifact_upload_returncode"] != 255
                        or type(details["artifact_bytes_uploaded"]) is not int or details["artifact_bytes_uploaded"] != 0
                        or details["result_download_state"] != "not_started"
                        or any(details.get(k, 0) != 0 for k in ("result_bytes_downloaded", "result_download_attempts"))
                        or any(row[k] is not None for k in ("compute_seconds", "launch_seconds", "n_decisions",
                                                           "identity", "workload"))
                        or type(row["at"]) is not int or not earliest <= row["at"] <= latest):
                    return None
                found[tag] = {"id": expected[tag]["id"], "tag": tag, "message": expected[tag]["message"],
                              "at": row["at"], "status": row["status"], "stage": row["stage"],
                              "cleanup_failed": row.get("cleanup_failed"),
                              "details": {k: details[k] for k in (
                                  "worker_id", "strategy_key", "artifact_upload_failure", "artifact_upload_returncode",
                                  "artifact_bytes_uploaded", "result_download_state")}}
        return [found[tag] for tag in expected] if found.keys() == expected.keys() else None

    def retry_unstarted_uploads(self, code, batch_id, client_ref):
        """Resume the grid whose registered manifest and local permission the formal runner just verified."""
        if (not isinstance(code, str) or not CODE_RE.fullmatch(code)
                or not isinstance(batch_id, str) or not BATCH_RE.fullmatch(batch_id)
                or not isinstance(client_ref, str) or not re.fullmatch(
                    rf"tb-[0-9a-f]{{12}}-{re.escape(code)}-(?:grid|scan-[A-Za-z_][A-Za-z0-9_]*)", client_ref)):
            return None
        with self.lock, ExitStack() as held:
            path = self.root / batch_id / "batch.json"
            try:
                # The frozen copy has a stable inode across atomic replacements of batch.json.
                # A second manager adopting the same receipt must see the first manager's write.
                snapshot = path.parent / "strategies" / code / "凍結.json"
                if path.is_symlink() or path.parent.is_symlink() or snapshot.is_symlink():
                    return None
                lock = held.enter_context(snapshot.open("rb"))
                fcntl.flock(lock, fcntl.LOCK_EX)
                batch = json.loads(path.read_text(encoding="utf-8"))
                if (batch["id"] != batch_id or batch["strategy"] != code or batch.get("client_ref") != client_ref
                        or batch.get("basis") != "screen" or batch.get("mode") != "manual"):
                    return None
                identity = {"version": batch["version"], **self._batch_hashes(batch)}
                if (type(identity["version"]) is not int or identity["version"] < 1
                        or any(not re.fullmatch("[a-f0-9]{64}", identity[k]) for k in ("sheet_sha256", "code_sha256"))):
                    return None
                receipt = batch.get("upload_recovery")
                if receipt is not None:
                    if (batch["worker"] is None and receipt["kind"] == "unstarted_scp_uploads"
                            and receipt["batch_id"] == batch_id and receipt["client_ref"] == client_ref
                            and receipt["identity"] == identity and receipt["to_worker"] == "local"
                            and isinstance(receipt["from_worker"], str) and receipt["from_worker"] not in ("", "local")
                            and [e["id"] for e in receipt["cases"]] == [c["id"] for c in batch["cases"]]):
                        return self._public(batch)
                    return None
                if (batch["status"] != "failed" or not isinstance(batch["worker"], str)
                        or batch["worker"] in ("", "local")):
                    return None
                for directory in (self.app.strategies_dir / code, path.parent / "strategies" / code):
                    if directory.is_symlink() or any((directory / name).is_symlink() for name in STRATEGY_FILES):
                        return None
                    frozen = freeze_status(directory)
                    if (frozen["status"] != "frozen" or frozen.get("deps_changed")
                            or any(frozen.get(k) != v for k, v in identity.items())):
                        return None
                evidence = self._unstarted_upload_evidence(batch)
                if not evidence:
                    return None
                batches = list(self._batches())
                if [b["id"] for b in batches if b.get("client_ref") == client_ref] != [batch_id]:
                    return None
            except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                return None
            busy = [b for b in batches if b.get("status") in ("queued", "running", "paused")]
            if (self.stop.is_set() or None in self.active or len(busy) >= 16 or any(not b.get("worker") for b in busy)
                    or not self.worker_slots.can_start("local", "optimize")):
                raise ApiError(409, "調優隊列已滿，等待本機安全接續原網格")
            batch["upload_recovery"] = {
                "kind": "unstarted_scp_uploads", "at": datetime.now(timezone.utc).isoformat(),
                "batch_id": batch_id, "client_ref": client_ref, "identity": identity,
                "from_worker": batch["worker"], "to_worker": "local", "cases": evidence,
            }
            for case in batch["cases"]:
                case.update(status="queued", message="")
            batch.update(identity, worker=None, status="queued", message="遠端傳檔逾時，原網格已轉入本機隊列")
            self._write(batch)
            self._ensure_thread()
            self.wake.set()
            return self._public(batch)

    def get(self, code, batch_id):
        if not BATCH_RE.fullmatch(batch_id):
            raise ApiError(404, "找不到調優批次")
        with self.lock:
            try:
                batch = self.app.load_json(self.root / batch_id / "batch.json")
            except FileNotFoundError:
                raise ApiError(404, "找不到調優批次") from None
            if batch["strategy"] != code:
                raise ApiError(404, "找不到調優批次")
            self._ensure_thread()
            return self._public(batch)

    @staticmethod
    def _check_expected_freeze(body, frozen):
        if "expected_version" in body:
            version = body["expected_version"]
            if type(version) is not int or version < 1:
                raise ApiError(400, "預期凍結版本須為正整數")
            if version != frozen["version"]:
                raise ApiError(409, "凍結版本與調優登記不符")
        keys = ("sheet_sha256", "code_sha256")
        if any("expected_" + k in body for k in keys):
            if not all(isinstance(body.get("expected_" + k), str)
                       and re.fullmatch("[0-9a-f]{64}", body["expected_" + k]) for k in keys):
                raise ApiError(400, "預期凍結指紋須包含規則單與策略的 SHA-256")
            if any(body["expected_" + k] != frozen[k] for k in keys):
                raise ApiError(409, "凍結指紋與調優登記不符")

    def _same_submission(self, prior, new):
        fields = ("strategy", "version", "basis", "mode", "start", "end")
        if new["mode"] == "manual_deep":
            fields += ("worker",)
        def grid(batch):
            return {(case["tf"], tuple(sorted(case["params"].items())), bool(case.get("baseline")))
                    for case in batch["cases"]}
        return (all(prior.get(k) == new[k] for k in fields)
                and self._batch_hashes(prior) == self._batch_hashes(new) and grid(prior) == grid(new))

    def submit(self, code, body):
        if not isinstance(body, dict):
            raise ApiError(400, "請求格式不對")
        worker = body.get("worker")
        hosts = load_hosts(settings())
        if worker is not None and (not isinstance(worker, str) or worker not in hosts or not hosts[worker].enabled):
            raise ApiError(400, "請選擇已登記的工作站")
        if worker is not None and not getattr(hosts[worker], "research_enabled", True):
            raise ApiError(400, "此工作站僅供影子行情運行，不接收研究回測或調優")
        directory, factory, frozen, info = self._strategy(code)
        self._check_expected_freeze(body, frozen)
        start, end = segment_range(self.app.segments, "tune")
        for key in ("start", "end"):
            if not isinstance(body.get(key), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", body[key]):
                raise ApiError(400, "請輸入有效的調參起訖日期")
        try:
            a, b = (pd.Timestamp(body[k], tz="UTC") for k in ("start", "end"))
        except ValueError:
            raise ApiError(400, "請輸入有效的調參起訖日期") from None
        if not start <= a < b <= end:
            raise ApiError(400, "參數調優只使用調參段")
        basis = body.get("basis", "usd")
        if basis not in BASES:
            raise ApiError(400, "basis 只能是 usd 或 screen")
        client_ref = body.get("client_ref")
        if client_ref is not None and (not isinstance(client_ref, str) or not CLIENT_REF_RE.fullmatch(client_ref)):
            raise ApiError(400, "client_ref 格式不對")
        deep = body.get("mode") == "manual_deep"
        if deep:
            if basis != "usd":
                raise ApiError(400, "手動深度只適用於探索回測")
            if not client_ref or client_ref.startswith("tb-"):
                raise ApiError(400, "手動深度需要獨立的研究 client_ref")
            if not all("expected_" + k in body for k in ("version", "sheet_sha256", "code_sha256")):
                raise ApiError(400, "手動深度需要目前的凍結版本、規則單與策略指紋")
        lots = None
        if basis == "screen":
            if body.get("mode", "manual") != "manual":
                raise ApiError(400, "篩選口徑只接受事前登記的手動網格")
            if body.get("timeframes", [info["tf"]]) != [info["tf"]]:
                raise ApiError(400, "篩選口徑只在策略宣告的判定週期上調參")
            categorical = {p["name"] for p in info["params"] if "choices" in p}
            values = body.get("values")
            if isinstance(values, dict) and categorical & set(values):
                raise ApiError(400, "類別型參數（開關、出場方式切換等）不調")
            lots = self._screen_lots()
        cases = make_cases(info["params"], info["timeframes"], info["tf"], body)
        # 事前登記的固定參數網格（核心為空）：只以凍結預設值回測一次（2026-12-08 裁定）。
        baseline_only = (basis == "screen" and body.get("values") == {} and isinstance(client_ref, str)
                         and re.fullmatch(rf"tb-[0-9a-f]{{12}}-{re.escape(code)}-grid", client_ref) is not None)
        if len(cases) < 2 and not baseline_only:
            raise ApiError(400, "至少選一個與基準不同的可調組合")
        bt = settings()["backtest"]
        batch_id = uuid.uuid4().hex[:12]
        for idx, case in enumerate(cases, 1):
            case.update(id=f"{idx:02}", status="queued", run_id=None, summary=None, message="")
            form = {"strategy": code, "symbol": info["symbol"], "tf": case["tf"],
                    "start": body["start"], "end": body["end"], "params": case["params"],
                    "cost": bt["cost_model"], "spread": bt.get("spread_pips"), "slippage": bt.get("slippage_pips"),
                    "balance": bt["initial_balance"], "sizing": bt["sizing"],
                    "risk": bt.get("risk_pct"), "lots": bt.get("lots")}
            if basis == "screen":
                form.update(cost="data", spread=None, slippage=0.0, sizing="fixed", risk=None, lots=lots)
            for cost_key in ("commission_usd_per_lot", "trade_through_pips"):
                form[cost_key] = 0.0 if basis == "screen" else bt.get(cost_key, 0.0)
            try:
                case["request"] = validate(self.app, form, strategy_factory=factory, allowed_timeframes=OPTIMIZE_TFS)
                case["request"]["warmup_days"] = bt["warmup_days"]
            except ApiError as exc:
                if deep:
                    raise ApiError(400, f"第 {idx} 組未通過策略參數檢查：{exc.message}") from None
                if case["baseline"]:
                    raise
                case.update(status="failed", message=exc.message)
        if not baseline_only and not any(case["status"] == "queued" and not case["baseline"] for case in cases):
            raise ApiError(400, "候選組合均未通過策略參數檢查")
        batch = {"id": batch_id, "strategy": code, "version": frozen["version"], "worker": worker,
                 "sheet_sha256": frozen["sheet_sha256"], "code_sha256": frozen["code_sha256"],
                 "mode": body.get("mode", "manual"), "status": "queued",
                 "created": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                 "start": body["start"], "end": body["end"], "cases": cases, "message": "",
                 "basis": basis, "lots": lots, "client_ref": client_ref,
                 "market_files": self._market_files(cases[0]["request"])}
        with self.lock, ExitStack() as held:
            if client_ref is not None:
                # Deep research and registered grids both adopt an earlier submit after a lost reply.
                self.root.mkdir(parents=True, exist_ok=True)
                lock = held.enter_context((self.root / ".manual-deep-submit.lock").open("a+b"))
                fcntl.flock(lock, fcntl.LOCK_EX)
            batches = list(self._batches())
            if client_ref is not None:
                matching = [b for b in batches if b.get("client_ref") == client_ref and b.get("strategy") == code]
                if matching:
                    if len(matching) != 1 or not self._same_submission(matching[0], batch):
                        raise ApiError(409, "client_ref 已用於不同或重複的調優批次")
                    return self._public(matching[0])
            if sum(b["status"] in ("queued", "running", "paused") for b in batches) >= 16:
                raise ApiError(409, "調優隊列已滿")
            target = self.root / batch_id / "strategies" / code
            target.mkdir(parents=True)
            try:
                for name in STRATEGY_FILES:
                    (target / name).write_bytes((directory / name).read_bytes())
                snapshot = freeze_status(target)
                if snapshot != frozen:
                    raise ApiError(409, "策略版本已變更，請重新載入後再送出")
                self._write(batch)
            except (ApiError, OSError, ValueError):
                shutil.rmtree(self.root / batch_id)
                raise
            self._ensure_thread()
            self.wake.set()
            return self._public(batch)

    @contextmanager
    def _dispatch_lease(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".dispatch.lock").open("a+b") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def _dispatch(self):
        while not self.stop.is_set():
            if next(iter(self._batches()), None) is not None:
                with self._dispatch_lease() as owned:
                    if owned:
                        try:
                            if self.service_owned:
                                self._requeue_interrupted(crash=True)
                            self._dispatch_batches()
                        finally:
                            # Keep the lease until every station has stopped writing its case.
                            with self.lock:
                                active = list(self.batch_threads)
                            for thread in active:
                                thread.join()
                            self._requeue_interrupted()
                        return
            self.wake.wait(5)
            self.wake.clear()

    def _admission_lease(self, owner):
        if self.admission is None:
            return contextlib.nullcontext()
        return self.admission.work_lease(owner[:160])

    def _admission_closed(self):
        """Cheap pre-check so a closed gate does not spawn batch threads (or probe stations)."""
        if self.admission is None:
            return False
        try:
            return bool(self.admission.status()["closed"])
        except RuntimeError:
            return True                    # unreadable admission state fails closed

    def admission_released(self):
        self.wake.set()

    def _hold_for_admission(self, batch):
        """Leave the batch and its unstarted cases queued until the gate is released."""
        with self.lock:
            batch.update(status="queued", message=WAITING_FOR_ADMISSION)
            for case in batch["cases"]:
                if case["status"] == "running":
                    case["status"] = "queued"
            self._write(batch)

    def _dispatch_batches(self):
        while not self.stop.is_set():
            closed = None                  # read the gate only when a batch could start
            with self.lock:
                batches = sorted(self._batches(), key=lambda b: b["created"])
                for batch in batches:
                    worker = batch["worker"]
                    if batch["status"] not in ("queued", "running") or worker in self.active:
                        continue
                    if closed is None:
                        closed = self._admission_closed()
                    if closed:
                        if batch["status"] == "queued" and batch.get("message") != WAITING_FOR_ADMISSION:
                            batch["message"] = WAITING_FOR_ADMISSION
                            try:
                                self._write(batch)
                            except OSError:
                                pass
                        continue
                    reservation_id = "optimize:" + batch["id"] if self.service_owned else None
                    if not self.worker_slots.acquire(worker or "local", "optimize", job_id=reservation_id):
                        # Held by another burst job, or the shadow pipelines there leave no room.
                        if (batch["status"] == "queued" and "id" in batch
                                and (worker or "local") not in self.worker_slots.owners()
                                and batch.get("message") != WAITING_FOR_CAPACITY):
                            batch["message"] = WAITING_FOR_CAPACITY
                            try:
                                self._write(batch)
                            except OSError:
                                pass
                        continue
                    self.active.add(worker)
                    thread = threading.Thread(target=self._run_batch, args=(batch,), daemon=True)
                    self.batch_threads.add(thread)
                    try:
                        thread.start()
                    except RuntimeError:
                        self.active.discard(worker)
                        self.batch_threads.discard(thread)
                        self.worker_slots.release(worker or "local", "optimize", job_id=reservation_id)
                        raise
            self.wake.wait(5)
            self.wake.clear()

    def _run_batch(self, batch):
        # Batch-local copy avoids mutating objects cached by the console.
        batch = json.loads(json.dumps(batch))
        worker = batch["worker"]
        try:
            host = load_hosts(settings()).get(worker) if worker else None
            if host is not None and not getattr(host, "research_enabled", True):
                batch.update(status="paused", message="此工作站僅供影子行情運行；請選擇家裡工作站或本機")
                with self.lock:
                    self._write(batch)
                return
            if worker:
                readiness = probe(host, mux=True) if host is not None else {}
                waiting = None
                if readiness.get("status") != "worker_ready":
                    waiting = WAITING_FOR_WORKER
                elif (readiness.get("client") or {}).get("accepting") is False:
                    waiting = WAITING_FOR_ACCEPTANCE
                if waiting:
                    if batch["message"] != waiting or batch["status"] != "queued":
                        self._wait_for_worker(batch, waiting)
                    return
            batch.update(status="running", message="")
            for case in batch["cases"]:
                if self.stop.is_set() or case["status"] in ("done", "failed"):
                    continue
                # Starting a case is admitted under the console gate. Once marked running the
                # case is visible to the stop drain, which waits for it; a closed gate leaves
                # this and every later case queued (local and remote alike).
                try:
                    with self._admission_lease(f"optimize-case:{batch['id']}-{case['id']}"):
                        with self.lock:
                            case["status"] = "running"
                            if self.service_owned:
                                case["supervised"] = True
                            self._write(batch)
                except RuntimeError:       # AdmissionClosed, or unreadable gate state (fails closed)
                    self._hold_for_admission(batch)
                    return
                try:
                    root = self.root / batch["id"] / "strategies"
                    snapshot = freeze_status(root / batch["strategy"])
                    if snapshot["status"] != "frozen" or snapshot.get("deps_changed"):
                        raise CaseContractError("凍結快照或引擎版本已變更，請重新校驗策略後再送出")
                    request = case["request"]
                    # Older persisted optimize batches predate these fields;
                    # their historical effective cost was zero.
                    if batch.get("basis") == "screen":
                        request["commission_usd_per_lot"] = 0.0
                        request["trade_through_pips"] = 0.0
                        with self.lock:
                            self._write(batch)
                    else:
                        request.setdefault("commission_usd_per_lot", 0.0)
                        request.setdefault("trade_through_pips", 0.0)
                    start, end = segment_range(self.app.segments, "tune")
                    if not start <= pd.Timestamp(request["start"], tz="UTC") < pd.Timestamp(request["end"], tz="UTC") <= end:
                        raise CaseContractError("調參段設定已變更，請在目前調參段內重新送出")
                    market_files = batch.get("market_files")
                    if market_files is not None and self._market_files(request) != market_files:
                        raise CaseContractError("調參行情已更新，請用同一份行情重新送出整批調優")
                    tag = f"opt-{batch['id']}-{case['id']}"
                    run_id = (self.jobs.completed_run(tag, request, "optimize") if self.service_owned
                              else self.jobs._find_run("", tag))
                    if run_id and not (self.app.run_dir(run_id) / "summary.json").is_file():
                        run_id = None
                    if run_id:
                        params = json.loads((self.app.run_dir(run_id) / "params.json").read_text(encoding="utf-8"))
                        mismatch = backtest_overrides_mismatch(params, request)
                        if mismatch:
                            case["message"] = f"同標籤既有結果成本不符（{mismatch}），重新執行"
                            run_id = None
                    if run_id is None and host:
                        from .optimize_remote import run_remote
                        run_id = run_remote(host, case["request"], root, self.app, tag, cancel_event=self.stop)
                    elif run_id is None:
                        jid = None
                        while True:
                            try:
                                jid = self.jobs.submit_validated(case["request"], strategy_root=root, tag=tag,
                                                                 entrypoint="optimize")["id"]
                                break
                            except ApiError as exc:
                                if exc.status != 429 or self.stop.wait(0.25):
                                    raise
                        while not self.stop.wait(0.5):
                            job = self.jobs.get(jid)
                            if job["status"] == "failed":
                                raise RuntimeError(job["message"])
                            if job["status"] == "done":
                                break
                        else:
                            return
                        run_id = job["run_id"]
                    if self.stop.is_set():
                        case.update(status="queued", message="平台已停止，任務中斷；重啟後會繼續")
                        batch.update(status="queued", message="平台已停止，未完成項目已排回隊列")
                        with self.lock:
                            self._write(batch)
                        return
                    params = json.loads((self.app.run_dir(run_id) / "params.json").read_text(encoding="utf-8"))
                    mismatch = backtest_overrides_mismatch(params, request)
                    if mismatch:
                        raise CaseContractError(f"結果成本與請求不符（{mismatch}），未接受此案例")
                    summary = self.app.load_json(self.app.run_dir(run_id) / "summary.json")
                    if not isinstance(summary, dict):
                        raise CaseContractError("結果 summary 格式不正確，未接受此案例")
                    if market_files is not None and self._market_files(request) != market_files:
                        raise CaseContractError("調參行情已更新，請用同一份行情重新送出整批調優")
                    metrics = {k: summary.get(k) for k in METRICS}
                    if metrics["n_trades"] == 0:
                        metrics.update(net_pnl_usd=0, max_drawdown_pct=0)
                    pips = None
                    if batch.get("basis") == "screen":
                        pips = clean(self._pip_metrics(run_id, request["symbol"], batch["lots"], summary))
                    case.update(status="done", run_id=run_id, summary=clean(metrics))
                    if pips is not None:
                        case["pips"] = pips
                    if batch.get("basis") == "screen":
                        case["costs"] = {"commission_usd_per_lot": request.get("commission_usd_per_lot", 0.0),
                                         "trade_through_pips": request.get("trade_through_pips", 0.0)}
                except WorkerMemoryError as exc:
                    with self.lock:
                        case.update(status="failed", error_kind="out_of_memory", message=str(exc))
                        batch.update(status="paused", message=str(exc))
                        self._write(batch)
                    return
                except (OSError, ValueError, RuntimeError, ApiError, subprocess.SubprocessError) as exc:
                    if host and self.service_owned:
                        from .optimize_remote import pending_remote_reservations
                        if (worker, "optimize", "optimize:" + batch["id"]) in pending_remote_reservations():
                            self._wait_for_worker(batch, "正在核對工作站是否已停止計算，確認後續跑")
                            return
                    if self.stop.is_set():
                        case.update(status="queued", message="平台已停止，任務中斷；重啟後會繼續")
                        batch.update(status="queued", message="平台已停止，未完成項目已排回隊列")
                        with self.lock:
                            self._write(batch)
                        return
                    if host and probe(host, mux=True)["status"] != "worker_ready":
                        self._wait_for_worker(batch)
                        return
                    case.update(status="failed", message=str(exc)[-500:])
                    if isinstance(exc, CaseContractError):
                        case["error_kind"] = CONTRACT_KIND
                with self.lock:
                    self._write(batch)
            if not self.stop.is_set():
                batch["status"] = "done" if any(c["status"] == "done" for c in batch["cases"]) else "failed"
                with self.lock:
                    self._write(batch)
        finally:
            with self.lock:
                if worker in self.active:
                    self.active.remove(worker)
                    reservation_id = "optimize:" + batch["id"] if self.service_owned else None
                    self.worker_slots.release(worker or "local", "optimize", job_id=reservation_id)
                self.batch_threads.discard(threading.current_thread())

    @staticmethod
    def _screen_lots() -> float:
        lots = (settings().get("screen") or {}).get("lots")
        if isinstance(lots, bool) or not isinstance(lots, (int, float)) or not 0 < float(lots) <= 100:
            raise ApiError(500, "settings.yaml 的 screen.lots 無效")
        return float(lots)

    def _pip_metrics(self, run_id, symbol, lots, summary):
        """篩選口徑的點數成績：直接調用篩選用的 fx.screen.core.metrics（同一函數、同一手數）。"""
        from ..screen.core import metrics as screen_metrics

        trades = self.app.load_json(self.app.run_dir(run_id) / "trades.json")
        result = {"trades": [{"pnl_usd": float(t["pnl_usd"]), "pnl_pips": float(t["pnl_pips"]),
                              "size_factor": float(t.get("size_factor", 1.0)),
                              "n_partials": len(t.get("partial_exits") or ())} for t in trades],
                  "n_rejects": summary.get("n_rejects", 0)}
        return screen_metrics(result, self.app.symbols[symbol], float(lots))

    def _wait_for_worker(self, batch, message=WAITING_FOR_WORKER):
        with self.lock:
            batch.update(status="queued", message=message)
            for case in batch["cases"]:
                if case["status"] == "running":
                    case["status"] = "queued"
            self._write(batch)
