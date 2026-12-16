"""Persistent, asynchronous prewarming of registered workstation M1 caches."""
from __future__ import annotations

import fcntl
import hashlib
import json
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from ..data import config
from ..edge.outbox import atomic_write_json
from ..operations.admission import AdmissionClosed
from ..shadow.hosts import load_hosts
from . import market_cache, optimize_remote as transport
from .api import ApiError

_PHASES = ("tune", "validate")
_ACTIVE = {"queued", "syncing"}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _windows(settings):
    return [market_cache.permitted_window(settings["segments"], phase, settings["backtest"]["warmup_days"])
            for phase in _PHASES]


def _revision_from_sources(symbol, windows, sources):
    if not any(sources):
        return None
    payload = {"symbol": symbol,
               "windows": [[warm.isoformat(), end.isoformat()] for warm, end in windows],
               "sources": sources}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _source_inventory(data_dir, symbol, windows, stop):
    """Read each canonical window's source set once for listing and revision."""
    source_windows, files = [], {}
    for warm, end in windows:
        entries = []
        for year, path in market_cache.source_files(data_dir, symbol, warm, end):
            market_cache._stop_if_requested(stop)
            identity = market_cache._identity(path)
            digest = market_cache._digest(path, identity)
            if market_cache._identity(path) != identity:
                raise RuntimeError("建立工作站行情清單時，本機行情檔案已變更")
            entries.append([year, digest])
            files[path] = identity[2]
        source_windows.append(entries)
    return _revision_from_sources(symbol, windows, source_windows), files


def _objects(data_dir, symbols, windows, stop):
    objects, revisions = {}, {}
    for symbol in symbols:
        source_windows = []
        for window in windows:
            items = market_cache.market_objects(data_dir, symbol, *window, window, stop)
            source_windows.append([[item.year, item.source_sha256] for item in items])
            for item in items:
                objects[item.sha256] = item
        revisions[symbol] = _revision_from_sources(symbol, windows, source_windows)
        if revisions[symbol] is None:
            raise ValueError(f"品種 {symbol} 在工作站預同步區間沒有本機歷史資料")
    if not objects:
        raise ValueError("本機沒有選定品種與分段的歷史資料")
    return list(objects.values()), revisions


def _retain_jobs(jobs):
    """Keep the newest 100 rows plus older per-worker/symbol baselines."""
    split = max(0, len(jobs) - 100)
    keep = set(range(split, len(jobs)))
    seen_attempts, seen_successes = set(), set()
    for job in reversed(jobs[split:]):
        for symbol in job.get("symbols", ()):
            key = (job.get("worker"), symbol)
            seen_attempts.add(key)
            if job.get("state") == "done":
                seen_successes.add(key)
    for index in range(split - 1, -1, -1):
        job = jobs[index]
        retain = job.get("state") in _ACTIVE
        for symbol in job.get("symbols", ()):
            key = (job.get("worker"), symbol)
            retain |= key not in seen_attempts
            if job.get("state") == "done":
                retain |= key not in seen_successes
                seen_successes.add(key)
            seen_attempts.add(key)
        if retain:
            keep.add(index)
    return [job for index, job in enumerate(jobs) if index in keep]


def sync_host(host, objects, stop, *, progress=None):
    if not host.enabled or not host.research_enabled:
        raise ValueError(f"工作站 {host.id} 不接收研究行情預同步")
    remote = f"jobs/prewarm-{uuid.uuid4().hex[:16]}"
    client = market_cache.begin_use(host, remote, "prewarm", stop)
    try:
        market_cache.prepare_workspace(host, remote, stop, client=client)
        market_cache.stage_objects(host, remote, objects, stop, progress=progress, client=client)
    finally:
        transport._remove_workspace(host, remote)
        if client:
            market_cache.end_use(host, remote)


class MarketPrewarm:
    def __init__(self, data_dir: Path, *, state_dir: Path, owner_fd=None, admission=None):
        self.data_dir = Path(data_dir)
        self.state_file = Path(state_dir) / "jobs.json"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._threads = {}
        self._jobs = []
        self.owner_fd = owner_fd
        self.admission = admission
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self._owner = self.state_file.with_suffix(".lock").open("a")
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.state_file.is_file():
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                if raw.get("schema") != 1 or not isinstance(raw.get("jobs"), list):
                    raise ValueError("工作站歷史資料同步記錄格式不符")
                self._jobs = raw["jobs"]
                for job in self._jobs:
                    if job["state"] in _ACTIVE:
                        if self.owner_fd is None:
                            job.update(state="interrupted", message="平台重啟，同步已中斷，可重新提交", updated=_now())
                        else:
                            if job["state"] == "syncing":
                                job["interruptions"] = job.get("interruptions", 0) + 1
                            if job.get("interruptions", 0) >= 3:
                                job.update(state="interrupted", message="歷史資料同步已連續中斷三次，請先核對工作站")
                            else:
                                job.update(state="queued", message="等待核對已同步的檔案", updated=_now())
                self._save()
                pending = [job for job in self._jobs if job["state"] == "queued"]
                if pending:
                    settings = config.settings()
                    hosts, windows = load_hosts(settings), _windows(settings)
                    with self._lock:
                        for job in pending:
                            host = hosts.get(job["worker"])
                            if host is None or not host.enabled or not host.research_enabled:
                                self._changed(job, state="error", message="原工作站已停用或不再接收研究工作")
                                continue
                            self._start(host, windows, job)
        except BlockingIOError:
            self._owner.close()
            raise RuntimeError("工作站歷史資料同步已由另一個平台管理") from None
        except BaseException:
            self._owner.close()
            raise

    def _save(self):
        atomic_write_json(self.state_file, {"schema": 1, "jobs": self._jobs})

    def _changed(self, job, **values):
        with self._lock:
            job.update(values, updated=_now())
            self._save()

    def listing(self):
        with self._lock:
            jobs = [dict(job) for job in reversed(self._jobs)]
        symbols = []
        value = {"symbols": symbols, "jobs": jobs}
        try:
            windows = _windows(config.settings())
            for symbol in config.symbols():
                revision, files = _source_inventory(self.data_dir, symbol, windows, self._stop)
                symbols.append({"symbol": symbol, "files": len(files), "bytes": sum(files.values()),
                                **({"revision": revision} if revision else {})})
        except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
            value["config_error"] = f"無法讀取工作站歷史資料設定（{type(exc).__name__}）"
        return value

    def active_jobs(self):
        """Quiescence only needs job states; never hash the market inventory here."""
        with self._lock:
            return [dict(job) for job in self._jobs if job["state"] in _ACTIVE]

    def submit(self, body):
        if not isinstance(body, dict) or set(body) != {"workers", "symbols"}:
            raise ApiError(400, "請選擇工作站和歷史資料品種")
        stations, symbols = body["workers"], body["symbols"]
        for values, limit, label in ((stations, 8, "工作站"), (symbols, 16, "品種")):
            if (not isinstance(values, list) or not 1 <= len(values) <= limit
                    or any(not isinstance(item, str) for item in values) or len(set(values)) != len(values)):
                raise ApiError(400, f"請選擇 1–{limit} 個不同的{label}")
        try:
            settings = config.settings()
            hosts = load_hosts(settings)
            windows = _windows(settings)
            configured = config.symbols()
        except (OSError, TypeError, ValueError, KeyError) as exc:
            raise ApiError(503, f"無法讀取工作站歷史資料設定（{type(exc).__name__}）") from None
        if any(worker not in hosts or not hosts[worker].enabled for worker in stations):
            raise ApiError(400, "請選擇已啟用並登記的 Windows 工作站")
        if any(not hosts[worker].research_enabled for worker in stations):
            raise ApiError(400, "辦公室工作站僅供影子行情運行，不接收研究行情預同步")
        if any(symbol not in configured for symbol in symbols):
            raise ApiError(400, "請選擇已設定的歷史資料品種")
        with self._lock:
            if self._stop.is_set():
                raise ApiError(503, "平台正在停止")
            if any(job["state"] in _ACTIVE and job["worker"] in stations for job in self._jobs):
                raise ApiError(409, "選擇的工作站已有歷史資料同步任務")
            now = _now()
            jobs = [{"id": uuid.uuid4().hex[:12], "worker": worker, "symbols": list(symbols),
                     "state": "queued", "files_total": 0, "files_completed": 0, "cache_hits": 0,
                     "bytes_total": 0, "bytes_completed": 0, "bytes_uploaded": 0,
                     "message": "等待建立行情清單", "created": now, "updated": now} for worker in stations]
            previous = self._jobs
            self._jobs = _retain_jobs(previous + jobs)
            try:
                self._save()
            except OSError:
                self._jobs = previous
                raise ApiError(503, "歷史資料同步記錄無法寫入") from None
            for job in jobs:
                self._start(hosts[job["worker"]], windows, job)
            return {"jobs": [dict(job) for job in jobs]}

    def _start(self, host, windows, job):
        thread = threading.Thread(target=self._run, args=(host, windows, job),
                                  name=f"prewarm-{job['worker']}", daemon=True)
        self._threads[job["id"]] = thread
        try:
            thread.start()
        except RuntimeError:
            self._threads.pop(job["id"], None)
            self._changed(job, state="error", message="無法啟動工作站歷史資料同步")

    def _run(self, host, windows, job):
        def count(item, hit):
            # Cache-only staging reports an explicit miss as None before it
            # raises with the complete missing-object list. A missing object
            # was checked, but it is neither complete, uploaded, nor a cache hit.
            if hit is None:
                return
            self._changed(job, files_completed=job["files_completed"] + 1,
                          bytes_completed=job["bytes_completed"] + item.size,
                          bytes_uploaded=job["bytes_uploaded"] + (0 if hit else item.size),
                          cache_hits=job["cache_hits"] + int(hit))

        try:
            while not self._stop.is_set():
                try:
                    with self.admission.work_lease("research-prewarm:" + job["id"]) if self.admission else nullcontext():
                        self._changed(job, state="syncing", files_completed=0, bytes_completed=0, bytes_uploaded=0,
                                      cache_hits=0, message="正在建立行情清單")
                        break
                except AdmissionClosed:
                    self._stop.wait(0.5)
            else:
                return
            objects, revisions = _objects(self.data_dir, job["symbols"], windows, self._stop)
            self._changed(job, files_total=len(objects), bytes_total=sum(item.size for item in objects),
                          message="正在核對與同步工作站行情")
            sync_host(host, objects, self._stop, progress=count)
            for symbol, expected in revisions.items():
                current, _ = _source_inventory(self.data_dir, symbol, windows, self._stop)
                if current != expected:
                    raise RuntimeError("同步期間本機行情來源已變更，請重新同步")
            self._changed(job, state="done", message="工作站歷史資料已同步",
                          verified_revisions=revisions)
        except Exception as exc:
            state = "interrupted" if self._stop.is_set() else "error"
            message = "平台停止，同步已中斷，可重新提交" if self._stop.is_set() else (
                transport._diagnostic_text(str(exc), 500))
            if self._stop.is_set() and self.owner_fd is not None:
                state, message = "queued", "服務停止，重新啟動後核對已同步的檔案"
            self._changed(job, state=state, message=message)
        finally:
            with self._lock:
                self._threads.pop(job["id"], None)
                if self._stop.is_set() and not self._threads:
                    self._owner.close()

    def shutdown(self):
        with self._lock:
            self._stop.set()
            threads = list(self._threads.values())
            if not threads:
                self._owner.close()
        deadline = time.monotonic() + 5
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
