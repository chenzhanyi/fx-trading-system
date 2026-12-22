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

from ..bridge.collection import CATALOG_SPECS
from ..data import config
from ..edge.outbox import atomic_write_json
from ..operations.admission import AdmissionClosed
from ..operations.history_updates import selection
from ..shadow.hosts import load_hosts
from . import market_cache, optimize_remote as transport
from .api import ApiError

_ACTIVE = {"queued", "syncing"}
_POLL_SECONDS = 60
_RETRY_SECONDS = 300
_MAX_RETRY_SECONDS = 6 * 3600
_RECHECK_SECONDS = 7 * 86400
_RECHECK_SPACING = 86400


class _AutoSelectionChanged(Exception):
    """The workstation, subscription or permitted window changed during a transfer."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _windows(settings):
    return market_cache.MarketWindows.from_segments(settings["segments"], settings["backtest"]["warmup_days"])


def _subscriptions(data_dir, configured):
    # Opening live collection with linked history writes the same selection row as the history page.
    specs = {**{symbol: {**spec, "history_only": True} for symbol, spec in CATALOG_SPECS.items()}, **configured}
    return {symbol: row["version"] for symbol, row in selection(data_dir, specs).items()
            if row["enabled"] and specs[symbol].get("oanda_instrument")}


def _sync_hosts(settings):
    return {worker: host for worker, host in load_hosts(settings).items()
            if host.enabled and host.research_enabled}


def _auto_hosts(settings, eligible=None):
    options = settings.get("workstation_history", {})
    if not isinstance(options, dict):
        raise ValueError("工作站歷史同步設定格式錯誤")
    workers = options.get("auto_sync_workers", [])
    if not isinstance(workers, list) or any(not isinstance(worker, str) for worker in workers):
        raise ValueError("工作站自動歷史同步清單格式錯誤")
    if not workers:
        return {}
    if eligible is None:
        eligible = _sync_hosts(settings)
    return {worker: host for worker, host in eligible.items() if worker in workers}


def _still_subscribed(job, hosts, subscriptions):
    return (job["worker"] in hosts and
            all(symbol in subscriptions and job.get("selection_versions", {}).get(symbol) == subscriptions[symbol]
                for symbol in job["symbols"]))


def _updated_at(job):
    try:
        return datetime.fromisoformat(job["updated"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return 0


def _age(job, now):
    updated = _updated_at(job)
    # Compare at the same microsecond precision as the ISO receipt. A float
    # rounded up by datetime.fromtimestamp can otherwise look like a future job.
    now = datetime.fromtimestamp(now, tz=timezone.utc).timestamp()
    return now - updated if updated and updated <= now else float("inf")


def _recheck_due(job, now):
    return _age(job, now) >= _RECHECK_SECONDS


def _revision_from_sources(symbol, windows, sources):
    if not any(sources):
        return None
    payload = {"schema": 2, "symbol": symbol,
               "windows": [[warm.isoformat(), end.isoformat()] for warm, end in windows],
               "sources": sources}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _source_snapshot(data_dir, symbol, windows):
    return tuple(tuple((year, path, market_cache._identity(path))
                       for year, path in market_cache.source_files(data_dir, symbol, warm, end))
                 for warm, end in windows)


def _source_inventory(data_dir, symbol, windows, stop, snapshot=None):
    """Read each canonical window's source set once for listing and revision."""
    source_windows, files = [], {}
    if snapshot is None:
        snapshot = _source_snapshot(data_dir, symbol, windows)
    for sources in snapshot:
        entries = []
        for year, path, identity in sources:
            market_cache._stop_if_requested(stop)
            digest = market_cache._digest(path, identity)
            if market_cache._identity(path) != identity:
                raise RuntimeError("建立工作站行情清單時，本機行情檔案已變更")
            entries.append([year, digest])
            files[path] = identity[2]
        source_windows.append(entries)
    return _revision_from_sources(symbol, windows, source_windows), files


def _objects(data_dir, symbols, policy, stop):
    objects, revisions = {}, {}
    for symbol in symbols:
        windows = policy.for_symbol(data_dir, symbol)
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
    checked_workers = {j["worker"] for j in jobs[split:] if j.get("recheck")}
    for job in reversed(jobs[split:]):
        for symbol in job.get("symbols", ()):
            key = (job.get("worker"), symbol)
            seen_attempts.add(key)
            if job.get("state") == "done":
                seen_successes.add(key)
    for index in range(split - 1, -1, -1):
        job = jobs[index]
        retain = job.get("state") in _ACTIVE
        if job.get("recheck"):
            retain |= job["worker"] not in checked_workers
            checked_workers.add(job["worker"])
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
        try:
            allowed = _auto_hosts(config.settings()).get(host.id)
        except (OSError, ValueError, TypeError):
            allowed = None
        market_cache.stage_objects(host, remote, objects, stop, progress=progress, client=client,
                                   prewarm=allowed is not None and host == allowed)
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
        self._auto_wake = threading.Event()
        self._threads = {}
        self._auto_stops = {}
        self._inventory_cache = {}
        self._auto_error = None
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
                                if job.get("trigger") == "auto":
                                    job["retry_after"] = time.time() + _MAX_RETRY_SECONDS
                            else:
                                job.update(state="queued", message="等待核對已同步的檔案", updated=_now())
                self._save()
                # The production history scheduler revalidates recovered subscriptions before replay.
                pending = [job for job in self._jobs if job["state"] == "queued" and job.get("trigger") != "auto"]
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
            if job.get("trigger") == "auto" and values.get("state") == "error":
                values["retry_after"] = time.time() + job.get("retry_delay", _RETRY_SECONDS)
            job.update(values, updated=_now())
            self._save()

    def listing(self):
        with self._lock:
            jobs = [dict(job) for job in reversed(self._jobs)]
        # Derive freshness on the owner clock. Never persist a transient UI verdict.
        now = time.time()
        for job in jobs:
            if job["state"] == "done" and _recheck_due(job, now):
                job["recheck_due"] = True
        symbols = []
        value = {"symbols": symbols, "jobs": jobs, "sync_workers": [], "auto_sync_workers": [], "auto_symbols": []}
        if self._auto_error:
            value["auto_error"] = self._auto_error
        try:
            settings = config.settings()
            windows = _windows(settings)
            try:
                eligible = _sync_hosts(settings)
                value["sync_workers"] = list(eligible)
                value["auto_sync_workers"] = list(_auto_hosts(settings, eligible))
            except (OSError, TypeError, ValueError):
                value["auto_error"] = "無法讀取自動同步工作站設定"
            configured = config.symbols()
            try:
                selected = _subscriptions(self.data_dir, configured)
            except (OSError, TypeError, ValueError):
                selected = {}
                value["auto_error"] = "無法讀取歷史品種訂閱"
            value["auto_symbols"] = list(selected)
            for symbol in dict.fromkeys((*configured, *selected)):
                revision, files = _source_inventory(self.data_dir, symbol,
                                                    windows.for_symbol(self.data_dir, symbol), self._stop)
                symbols.append({"symbol": symbol, "files": len(files), "bytes": sum(files.values()),
                                **({"selection_version": selected[symbol]} if symbol in selected else {}),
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
            try:
                subscriptions = _subscriptions(self.data_dir, configured)
            except (OSError, TypeError, ValueError):
                if any(s not in configured for s in symbols):
                    raise
                subscriptions = {}
        except (OSError, TypeError, ValueError, KeyError) as exc:
            raise ApiError(503, f"無法讀取工作站歷史資料設定（{type(exc).__name__}）") from None
        if any(worker not in hosts or not hosts[worker].enabled for worker in stations):
            raise ApiError(400, "請選擇已啟用並登記的 Windows 工作站")
        if any(not hosts[worker].research_enabled for worker in stations):
            raise ApiError(400, "辦公室工作站僅供影子行情運行，不接收研究行情預同步")
        if any(symbol not in configured and symbol not in subscriptions for symbol in symbols):
            raise ApiError(400, "請選擇已設定的歷史資料品種")
        with self._lock:
            if self._stop.is_set():
                raise ApiError(503, "平台正在停止")
            if any(job["state"] in _ACTIVE and job["worker"] in stations for job in self._jobs):
                raise ApiError(409, "選擇的工作站已有歷史資料同步任務")
            return {"jobs": self._enqueue(hosts, windows, [(w, symbols, {}) for w in stations], subscriptions)}

    def _enqueue(self, hosts, windows, requests, subscriptions):
        """Persist the whole submission under the caller's lock before starting any worker."""
        now = _now()
        jobs = [{"id": uuid.uuid4().hex[:12], "worker": worker, "symbols": list(symbols),
                 "selection_versions": {s: subscriptions[s] for s in symbols if s in subscriptions},
                 "state": "queued", "files_total": 0, "files_completed": 0, "cache_hits": 0,
                 "bytes_total": 0, "bytes_completed": 0, "bytes_uploaded": 0,
                 "message": "等待建立行情清單", "created": now, "updated": now, **metadata}
                for worker, symbols, metadata in requests]
        previous = self._jobs
        self._jobs = _retain_jobs(previous + jobs)
        try:
            self._save()
        except OSError:
            self._jobs = previous
            raise ApiError(503, "歷史資料同步記錄無法寫入") from None
        for job in jobs:
            self._start(hosts[job["worker"]], windows, job)
        return [dict(job) for job in jobs]

    def start_auto(self):
        """Only the research owner starts this loop, alongside historical downloads."""
        with self._lock:
            if self.owner_fd is None or self._stop.is_set():
                raise RuntimeError("自動工作站同步需要運行中的研究服務")
            if "auto" in self._threads:
                return
            thread = threading.Thread(target=self._auto_loop, name="market-prewarm-auto", daemon=True)
            thread.start()
            self._threads["auto"] = thread

    def _auto_loop(self):
        try:
            while not self._stop.is_set():
                self._auto_wake.clear()
                try:
                    self._auto_error = self._poll_auto()
                except AdmissionClosed:
                    pass
                except Exception as exc:
                    self._auto_error = f"自動歷史同步待重試（{type(exc).__name__}）"
                if not self._stop.is_set():
                    self._auto_wake.wait(_POLL_SECONDS)
        finally:
            self._finished("auto")

    def _auto_revision(self, symbol, policy):
        # A large archive with many monthly supplements can outgrow the file digest LRU.
        # On idle ticks only stat the sources inside the permitted windows.
        windows = policy.for_symbol(self.data_dir, symbol)
        sources = _source_snapshot(self.data_dir, symbol, windows)
        signature = tuple(windows), sources
        cached = self._inventory_cache.get(symbol)
        if cached is None or cached[0] != signature:
            revision, _ = _source_inventory(self.data_dir, symbol, windows, self._stop, sources)
            self._inventory_cache[symbol] = signature, revision
        return self._inventory_cache[symbol][1]

    def _next_auto(self, worker, revisions, subscriptions, now):
        recent = [job for job in reversed(self._jobs) if job["worker"] == worker]
        if any(j["state"] in _ACTIVE for j in recent):
            return
        attempts, successes = {}, {}
        for job in recent:
            for symbol in job.get("symbols", ()):
                attempts.setdefault(symbol, job)
                if job["state"] == "done":
                    successes.setdefault(symbol, job)
        ordered = sorted(revisions, key=lambda s: _updated_at(attempts.get(s, {})))
        due, stale = [], []
        for symbol in ordered:
            job = attempts.get(symbol, {})
            same_subscription = job.get("selection_versions", {}).get(symbol, "") == subscriptions[symbol]
            if (same_subscription and job.get("retry_after", 0) > now
                    and _age(job, now) != float("inf")):
                continue
            if (job.get("state") == "done" and same_subscription
                    and job.get("verified_revisions", {}).get(symbol) == revisions[symbol]):
                if _recheck_due(job, now):
                    stale.append(symbol)
                continue
            previous = successes.get(symbol, {}).get("verified_revisions", {}).get(symbol)
            priority = 0 if previous and previous != revisions[symbol] else 1
            due.append((priority, symbol))
        if due:
            _, symbol = min(due, key=lambda row: row[0])
            previous = attempts.get(symbol, {})
            delay = _RETRY_SECONDS
            if previous.get("retry_after"):
                delay = min(2 * previous.get("retry_delay", delay), _MAX_RETRY_SECONDS)
            return worker, [symbol], {"trigger": "auto", "retry_delay": delay}
        # Catch cache eviction or workstation replacement without contacting idle workers every tick.
        if stale and not any(j.get("recheck") and _age(j, now) < _RECHECK_SPACING for j in recent):
            return worker, stale[:1], {"trigger": "auto", "recheck": True}

    def _poll_auto(self):
        if self.owner_fd is None or self._stop.is_set():
            return
        try:
            settings = config.settings()
            hosts = _auto_hosts(settings)
            subscribed = _subscriptions(self.data_dir, config.symbols())
            windows = _windows(settings)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError):
            with self._lock:
                for stop in self._auto_stops.values():
                    stop.set()
            raise
        gate_open = self.admission is None or self.admission.is_open()
        with self._lock:
            if self._stop.is_set():
                return
            for job in self._jobs:
                if job.get("trigger") != "auto" or job["state"] not in _ACTIVE:
                    continue
                if not _still_subscribed(job, hosts, subscribed):
                    stop = self._auto_stops.get(job["id"])
                    if stop is not None:
                        stop.set()
                    else:
                        self._changed(job, state="cancelled", message="工作站或品種已移出自動同步")
                elif not gate_open:
                    # Relinquish active transfers during managed maintenance. Only the
                    # private staging file survives, never a partial entry in the cache.
                    stop = self._auto_stops.get(job["id"])
                    if stop is not None:
                        stop.set()
                elif job["id"] not in self._threads:
                    self._start(hosts[job["worker"]], windows, job)
            busy = {job["worker"] for job in self._jobs if job["state"] in _ACTIVE}
        if not gate_open or not hosts.keys() - busy:
            return
        revisions, unavailable = {}, []
        for symbol in subscribed:
            market_cache._stop_if_requested(self._stop)
            try:
                revision = self._auto_revision(symbol, windows)
            except (OSError, RuntimeError, ValueError):
                unavailable.append(symbol)
                continue
            if revision:
                revisions[symbol] = revision
        with self._lock:
            if self._stop.is_set():
                return
            now = time.time()
            requests = [r for worker in hosts if (r := self._next_auto(worker, revisions, subscribed, now))]
            if requests:
                with self.admission.work_lease("research-prewarm-auto") if self.admission else nullcontext():
                    self._enqueue(hosts, windows, requests, subscribed)
        if unavailable:
            return f"本機歷史資料待重新核對（{'、'.join(unavailable)}）"

    def _start(self, host, windows, job):
        if job.get("trigger") == "auto":
            self._auto_stops[job["id"]] = threading.Event()
        thread = threading.Thread(target=self._run, args=(host, windows, job),
                                  name=f"prewarm-{job['worker']}", daemon=True)
        self._threads[job["id"]] = thread
        try:
            thread.start()
        except RuntimeError:
            self._threads.pop(job["id"], None)
            self._auto_stops.pop(job["id"], None)
            self._changed(job, state="error", message="無法啟動工作站歷史資料同步")

    def _run(self, host, windows, job):
        stop = self._auto_stops.get(job["id"], self._stop)
        automatic = job.get("trigger") == "auto"

        def current_auto_host():
            settings = config.settings()
            hosts = _auto_hosts(settings)
            if (not _still_subscribed(job, hosts, _subscriptions(self.data_dir, config.symbols()))
                    or _windows(settings) != windows):
                raise _AutoSelectionChanged
            return hosts[job["worker"]]

        def pause_or_cancel():
            if self.admission is not None and not self.admission.is_open():
                return "queued", "等待研究服務恢復後續傳"
            return "cancelled", "工作站或品種已移出自動同步"

        def count(item, hit, *, uploaded_bytes=None):
            # Cache-only staging reports an explicit miss as None before it
            # raises with the complete missing-object list. A missing object
            # was checked, but it is neither complete, uploaded, nor a cache hit.
            if hit is None:
                return
            if uploaded_bytes is None:
                uploaded_bytes = 0 if hit else item.size
            self._changed(job, files_completed=job["files_completed"] + 1,
                          bytes_completed=job["bytes_completed"] + item.size,
                          bytes_uploaded=job["bytes_uploaded"] + uploaded_bytes,
                          cache_hits=job["cache_hits"] + int(hit))
            if automatic and current_auto_host() != host:
                raise _AutoSelectionChanged

        try:
            while not stop.is_set():
                try:
                    with self.admission.work_lease("research-prewarm:" + job["id"]) if self.admission else nullcontext():
                        self._changed(job, state="syncing", files_completed=0, bytes_completed=0, bytes_uploaded=0,
                                      cache_hits=0, message="正在建立行情清單")
                        break
                except AdmissionClosed:
                    stop.wait(0.5)
            else:
                if not self._stop.is_set():
                    state, message = pause_or_cancel()
                    self._changed(job, state=state, message=message)
                return
            objects, revisions = _objects(self.data_dir, job["symbols"], windows, stop)
            if automatic:
                host = current_auto_host()
            market_cache._stop_if_requested(stop)
            self._changed(job, files_total=len(objects), bytes_total=sum(item.size for item in objects),
                          message="正在核對與同步工作站行情")
            sync_host(host, objects, stop, progress=count)
            for symbol, expected in revisions.items():
                current, _ = _source_inventory(self.data_dir, symbol, windows.for_symbol(self.data_dir, symbol), stop)
                if current != expected:
                    raise RuntimeError("同步期間本機行情來源已變更，請重新同步")
            self._changed(job, state="done", message="工作站歷史資料已同步",
                          verified_revisions=revisions)
        except _AutoSelectionChanged:
            self._changed(job, state="cancelled", message="自動同步設定或歷史訂閱已變更")
        except Exception as exc:
            state = "interrupted" if self._stop.is_set() else "error"
            message = "平台停止，同步已中斷，可重新提交" if self._stop.is_set() else (
                transport._diagnostic_text(str(exc), 500))
            if self._stop.is_set() and self.owner_fd is not None:
                state, message = "queued", "服務停止，重新啟動後核對已同步的檔案"
            elif stop.is_set() and not self._stop.is_set():
                state, message = pause_or_cancel()
            self._changed(job, state=state, message=message)
        finally:
            self._finished(job["id"])

    def _finished(self, thread_id):
        with self._lock:
            self._threads.pop(thread_id, None)
            self._auto_stops.pop(thread_id, None)
            self._auto_wake.set()
            if self._stop.is_set() and not self._threads:
                self._owner.close()

    def request_stop(self):
        with self._lock:
            self._stop.set()
            self._auto_wake.set()
            for stop in self._auto_stops.values():
                stop.set()

    def shutdown(self):
        self.request_stop()
        with self._lock:
            threads = list(self._threads.values())
            if not threads:
                self._owner.close()
        deadline = time.monotonic() + 5
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
