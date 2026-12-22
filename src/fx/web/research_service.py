"""Local research dispatcher. Only the process holding runs/_research/owner.lock may recover."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path

from ..edge.outbox import atomic_write_json
from ..operations.admission import AdmissionClosed
from ..operations.local_service import holder, ownership, receive, send
from .api import ApiError, clean

TIMEOUT = 120
STALE = 60
CONFLICT = "研究作業已變更，請重新整理後確認"
UNCERTAIN = "尚未確認研究作業的結果，請先查看最新進度，避免重複提交"
DETAIL = {
    "missing": "研究派工尚未啟動，請從選單列啟動",
    "starting": "研究派工正在恢復作業",
    "running": "研究派工運行中",
    "stopped": "研究派工已停止，請從選單列啟動",
    "stale": "研究派工的回報已過期，請等待更新",
    "unavailable": "暫時無法連上研究派工，請稍後再試",
}
_CODE = r"[a-z][a-z0-9_]{0,47}"
_ROUTES = re.compile(
    rf"/api/(?:jobs(?:/preview|/[a-f0-9]{{8}})?|screen(?:/jobs(?:/[a-f0-9]{{12}}/cancel)?|/cache"
    rf"|/auto-dispatch|/{_CODE}/(?:job|tuning))?|optimize/{_CODE}(?:/[a-f0-9]{{12}}(?:/retry-failed|/promotion)?)?"
    r"|shadow/(?:workers|assign|deploy|rebalance))"
)


def research_route(path):
    return bool(_ROUTES.fullmatch(path))


def _address(owner):
    return Path("/tmp") / ("fx-research-" + owner) / "command"


def _directory(runs_dir):
    directory = Path(runs_dir).resolve() / "_research"
    if directory.is_symlink():
        raise ValueError("研究記錄目錄不能是連結")
    return directory


def snapshot(runs_dir):
    """Do not treat a dead owner's last running rows as current."""
    def offline(state):
        return {"available": False, "state": state, "detail": DETAIL[state]}
    try:
        directory = _directory(runs_dir)
        identity = holder(directory)
        try:
            view = json.loads((directory / "status.json").read_bytes())
        except FileNotFoundError:
            return offline("starting" if identity is not None else "missing")
        if identity is None:
            return offline("stopped")
        if not re.fullmatch(r"[a-f0-9]{32}", identity) or view["owner"] != identity:
            return offline("starting")
        if not -2 <= time.time() - view["updated_at"] < STALE:
            return offline("stale")
        if view["state"] != "running":
            return offline(view["state"])
        if (not isinstance(view["listing"]["jobs"], list)
                or type(view["listing"]["summary"]["queued"]) is not int
                or type(view["revision"]) is not int or type(view["manager_pid"]) is not int
                or not isinstance(view["active"], list) or not isinstance(view["workers"], list)
                or not {"tune", "auto", "bursts", "local_free"} <= view.keys()):
            return offline("unavailable")
        return {**view, "available": True, "detail": DETAIL["running"]}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return offline("unavailable")


_BATCH_READ = re.compile(
    rf"/api/(?:gen(?:/{_CODE})?|inbox(?:/plan)?|screen(?:/jobs|/{_CODE}(?:/job)?)"
    rf"|strategies/{_CODE}|shadow(?:/_auto|/workers)?)")
_BATCH_WRITE = {"/api/screen/jobs", "/api/inbox/plan", "/api/inbox/plan/pause",
                "/api/inbox/plan/resume", "/api/inbox/plan/cancel"}


def batch_request(runtime, path, body=None):
    """Run only the scheduler's own calls locally. Never wait on the HTTP console."""
    if not (_BATCH_READ.fullmatch(path) if body is None else path in _BATCH_WRITE):
        raise ValueError("未知的批次請求")
    try:
        reply = _execute(runtime, {"owner": runtime.research_identity, "path": path,
                                  "body": body, "method": "GET" if body is None else "POST"}, internal=True)
    except ApiError as exc:
        raise RuntimeError(f"{path} HTTP {exc.status}: {exc.message}") from None
    result = reply["data"]
    if isinstance(result, dict) and (result.get("generation_service") or {}).get("available") is False:
        raise RuntimeError("生成與收件服務尚未就緒，請待狀態更新再繼續")
    return result


def _execute(runtime, request, *, internal=False):
    """Reuse the same validation as HTTP. No arbitrary paths, headers or method names cross the socket."""
    from .server import Handler
    path, method = request["path"], request["method"]
    if not (internal or research_route(path)) or method not in ("GET", "POST"):
        raise ApiError(404, "沒有這項研究作業")

    class LocalRequest(Handler):
        def __init__(self):
            self.server = runtime
            self.headers = {"Idempotency-Key": request.get("key")}

        def _check_token(self):
            # HTTP authenticates before forwarding. The service only accepts local owner requests.
            if request["owner"] != runtime.research_identity:
                raise ApiError(409, CONFLICT)

        def _read_json(self, limit, **kwargs):
            body = request.get("body")
            if len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) > limit:
                raise ApiError(413, "提交的內容過大")
            return body

    status, data = LocalRequest()._api(method, path, {})
    return {"status": status, "data": clean(data)}


class Dispatcher:
    def __init__(self, runtime, directory, identity, stop):
        self.runtime, self.directory, self.identity, self.stop = runtime, directory, identity, stop
        runtime.research_identity = identity
        self._changes = threading.Lock()
        self.revision = 0
        self.receipts = directory / "receipts"
        if self.receipts.is_symlink():
            raise ValueError("收據目錄不能是連結")
        self.receipts.mkdir(mode=0o700, exist_ok=True)

    def publish(self):
        from .server import _active_managed_work
        started = time.time()  # A drain must observe a snapshot begun after the gate closed.
        service = self.runtime
        service._admission_closed = not service.admission_gate.is_open()
        listing = service.screen_jobs.listing()
        active = _active_managed_work(service)
        try:
            bursts = service.compute_pool.bursts()
        except (OSError, ValueError):
            bursts = None
            if not any(job.get("state") == "read_error" for job in active):
                active.append({"kind": "remote", "state": "read_error"})
        snapshot = {"owner": self.identity, "pid": os.getpid(), "state": "running",
                    "manager_pid": int(os.environ.get("FX_SERVICEHOST_PID") or os.getpid()),
                    "updated_at": started, "revision": self.revision, "active": active,
                    "research_paused": not service.admission_gate.local.is_open(),
                    "listing": listing, "tune": service.optimizer.summary(),
                    "workers": service._pool_inventory(), "bursts": bursts,
                    "local_free": service.compute_pool.local_free(), "auto": service.auto_screen_status()}
        if getattr(service, "batch_scheduler", None):
            snapshot["batches"] = service.batch_scheduler.status()
        atomic_write_json(self.directory / "status.json", clean(snapshot))

    def handle(self, request):
        if request.get("owner") != self.identity or self.stop.is_set():
            raise ApiError(409, CONFLICT)
        if request.get("method") == "GET":
            revision = self.revision
            return {**_execute(self.runtime, request), "revision": revision}
        if request.get("method") != "POST" or not research_route(request.get("path", "")):
            raise ApiError(404, "沒有這項研究作業")
        rid = request.get("id")
        if not isinstance(rid, str) or not re.fullmatch(r"[a-f0-9]{32}", rid):
            raise ApiError(400, "請重新提交研究作業")
        digest = hashlib.sha256(json.dumps([request["path"], request.get("body"), request.get("key")],
                                           sort_keys=True, allow_nan=False).encode()).hexdigest()
        path = self.receipts / (rid + ".json")
        with self._changes:
            # A lost reply may be looked up by ID. A crash between intent and receipt must never
            # cause another submission. Queue recovery owns reconciliation of accepted jobs.
            if path.exists():
                previous = json.loads(path.read_bytes())
                if previous["digest"] != digest:
                    raise ApiError(409, CONFLICT)
                if "reply" not in previous:
                    raise ApiError(409, UNCERTAIN)
                return {**previous["reply"], "revision": self.revision}
            deadline = request.get("deadline")
            if (self.stop.is_set() or request.get("revision") != self.revision
                    or type(deadline) not in (float, int) or not math.isfinite(deadline)
                    or not 0 < deadline - time.monotonic() <= TIMEOUT):
                raise ApiError(409, CONFLICT)
            cancel = request["path"].endswith("/cancel") or (
                request["path"] == "/api/screen/auto-dispatch" and request.get("body") == {"enabled": False})
            gate = self.runtime.admission_gate
            with nullcontext() if cancel else gate.work_lease("research:" + rid):
                atomic_write_json(path, {"digest": digest})
                try:
                    reply = _execute(self.runtime, request)
                except ApiError as exc:
                    reply = {"status": exc.status, "error": exc.message}
                self.revision += 1
                atomic_write_json(path, {"digest": digest, "reply": reply})
                return {**reply, "revision": self.revision}

    def respond(self, conn, slots):
        try:
            with conn:
                conn.settimeout(5)
                try:
                    reply = self.handle(receive(conn))
                except ApiError as exc:
                    reply = {"status": exc.status, "error": exc.message}
                except AdmissionClosed:
                    reply = {"status": 409, "error": "正在安全停止服務，暫不接受新工作"}
                except Exception as exc:
                    print(f"研究作業未完成（{type(exc).__name__}）", flush=True)
                    reply = {"status": 503, "error": UNCERTAIN}
                try:
                    send(conn, reply, error=ApiError)
                except (OSError, ApiError, ValueError):
                    pass
        finally:
            slots.release()

    def listen(self, listener):
        # Reads must remain responsive while a write is still validating a strategy.
        slots = threading.BoundedSemaphore(12)
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="research-client") as pool:
            next_update = 0
            published = -1
            while not self.stop.is_set():
                if time.monotonic() >= next_update or self.revision != published:
                    published = self.revision
                    self.publish()
                    next_update = time.monotonic() + 2
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                if slots.acquire(blocking=False):
                    pool.submit(self.respond, conn, slots)
                else:
                    conn.close()


def run(runs_dir, stop, *, workstation_checks=False, auto_screen=False, batches=False, history=False, **options):
    from .server import make_server
    identity = uuid.uuid4().hex
    directory = _directory(runs_dir)
    with ownership(directory, identity, "已有研究派工服務持有這個作業目錄") as fd, ExitStack() as cleanup:
        def publish(state):
            atomic_write_json(directory / "status.json",
                              {"owner": identity, "state": state, "updated_at": time.time()})
        publish("starting")
        cleanup.callback(publish, "stopped")
        address = _address(identity)
        address.parent.mkdir(mode=0o700)
        cleanup.callback(address.parent.rmdir)
        cleanup.callback(address.unlink, missing_ok=True)
        listener = cleanup.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(address))
        listener.listen(16)
        listener.settimeout(0.2)
        runtime = make_server(0, runs_dir=runs_dir, research_owner_fd=fd, workstation_checks=workstation_checks,
                              auto_screen=auto_screen, **options)
        cleanup.callback(runtime.jobs.shutdown)
        def close_owner():
            try:
                runtime.server_close()
            finally:
                if batches and getattr(runtime, "batch_scheduler", None):
                    runtime.batch_scheduler.coordinator.managed_request = None
        cleanup.callback(close_owner)
        dispatcher = Dispatcher(runtime, directory, identity, stop)
        if batches:
            from .server import configure_batches
            configure_batches(runtime, owner=True)
        if history:
            # 正式研究服務持有獨佔鎖。切換頁面或重啟控制台不影響下載。
            updates = runtime.console.history_updates
            updates.start(runtime.admission_gate)
            cleanup.callback(updates.close)
            runtime.market_prewarm.start_auto()
            cleanup.callback(runtime.market_prewarm.request_stop)
        dispatcher.listen(listener)


def serve():
    from ..data import config
    from .server import _close_ssh_masters
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        run(config.path("runs_dir"), stop, workstation_checks=True, batches=True, history=True,
            auto_screen=(config.settings().get("console") or {}).get("auto_screen") is True)
    finally:
        _close_ssh_masters()


class ResearchClient:
    """No workers, probes or recovery. Reads never create a service directory."""
    def __init__(self, runs_dir):
        self.runs_dir = runs_dir

    def snapshot(self):
        return snapshot(self.runs_dir)

    def listing(self):
        view = self.snapshot()
        if not view["available"]:
            raise ApiError(503, view["detail"])
        return view["listing"]

    def cached(self, hosts):
        return self.snapshot().get("workers", [])

    def request(self, method, path, *, body=None, key=None, expected=None, request_id=None):
        view = self.snapshot()
        if not view["available"]:
            raise ApiError(503, view["detail"])
        owner = view["owner"]
        version = expected or f"{owner}.{view['revision']}"
        if not isinstance(version, str) or not re.fullmatch(owner + r"\.[0-9]{1,16}", version):
            raise ApiError(409, CONFLICT)
        req = {"owner": owner, "revision": int(version.split(".")[1]), "method": method,
               "path": path, "body": body, "key": key, "deadline": time.monotonic() + TIMEOUT,
               "id": request_id or uuid.uuid4().hex}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(TIMEOUT)
                conn.connect(str(_address(owner)))
                send(conn, req, error=ApiError)
                reply = receive(conn)
        except (OSError, ValueError, RecursionError):
            raise ApiError(503, UNCERTAIN if method == "POST" else DETAIL["unavailable"]) from None
        if "error" in reply:
            raise ApiError(reply["status"], reply["error"])
        result = reply["data"]
        if isinstance(result, dict):
            result["research_version"] = f"{owner}.{reply['revision']}"
        return reply["status"], result

    def forward(self, handler, method, path):
        if method == "GET":
            return self.request(method, path)
        handler._check_token()
        return self.request(method, path, body=handler._read_json(65_536),
                            key=handler.headers.get("Idempotency-Key"),
                            request_id=handler.headers.get("X-Research-Request"),
                            expected=handler.headers.get("X-Research-Version"))
