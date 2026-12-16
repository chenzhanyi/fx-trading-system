"""One generation owner per strategies root. The console never constructs or recovers a queue.

The published heartbeat and the live flock must agree. A private Unix socket carries one
bounded JSON request per connection. A lost acknowledgement never causes a write retry.
"""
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
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from ..edge.outbox import atomic_write_json
from ..inbox.plan import PlanError
from ..operations.admission import AdmissionClosed, AdmissionGate
from . import endpoint, state
from .endpoint import PLAN
from .flow import Flow, FlowError, GenConfig

HEARTBEAT = 2.0
STALE_SECONDS = 60.0
TIMEOUT = 45.0
MAX_FRAME = 64 * 1024 * 1024
CHANGED = "工作狀態已改變，請重新查看後再操作"
UNCERTAIN = "尚未收到操作結果，請先重新查看工作進度，避免重複提交"
DETAIL = {
    "running": "策略生成與收件服務運行中",
    "starting": "策略生成與收件服務正在啟動，請稍候",
    "missing": "策略生成與收件服務尚未啟動，請從選單列啟動",
    "stopped": "策略生成與收件服務已停止，請從選單列啟動",
    "stale": "策略生成與收件服務的狀態已過期，請等候最新回報",
    "unavailable": "策略生成與收件服務暫時無法連線，請稍後再試",
}


def _directory(root):
    path = Path(root).resolve() / ".genflow-service"
    if path.is_symlink():
        raise ValueError("不支援連結目錄")
    return path


def _address(owner):
    # macOS sockaddr_un is short, even when the checkout or temporary test root is long.
    return Path("/tmp") / ("fx-gen-" + owner) / "command"


@contextmanager
def _ownership(directory, owner):
    import fcntl
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "owner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("已有策略生成與收件服務使用這個流程目錄") from None
        stream.truncate(0)
        stream.write(owner)
        stream.flush()
        yield stream.fileno()


def _holder(directory):
    import fcntl
    try:
        fd = os.open(directory / "owner.lock", os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return stream.read(32)
    return None


def _status(name, snapshot=None):
    snapshot = snapshot or {}
    return {"state": name, "available": name == "running", "detail": DETAIL[name],
            "running": len(snapshot.get("running") or []), "queued": len(snapshot.get("queued") or []),
            "updated_at": snapshot.get("updated_at")}


def _current(root):
    try:
        directory = _directory(root)
        owner = _holder(directory)
        try:
            snap = json.loads((directory / "status.json").read_bytes())
        except FileNotFoundError:
            return {}, _status("starting" if owner is not None else "missing")
        if not isinstance(snap, dict):
            raise ValueError
        if owner is None:
            return snap, _status("stopped", snap)
        if not re.fullmatch("[0-9a-f]{32}", owner) or snap.get("owner") != owner:
            return {}, _status("starting")
        stamp = snap.get("updated_at")
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or not -2 <= time.time() - stamp < STALE_SECONDS:
            return snap, _status("stale", snap)
        if not all(isinstance(snap.get(k), list) and all(isinstance(c, str) for c in snap[k])
                   for k in ("queued", "running")):
            return {}, _status("unavailable")
        name = snap.get("state")
        return snap, _status(name if name in DETAIL else "unavailable", snap)
    except (OSError, TypeError, ValueError, RecursionError):
        return {}, _status("unavailable")


def service_status(root):
    """Read-only health check for the menu app and console. Never creates directories."""
    return _current(root)[1]


def _write(conn, value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(raw) > MAX_FRAME:
        raise FlowError(413, "這次資料量過大，請分批處理")
    conn.sendall(raw + b"\n")


def _read(conn):
    with conn.makefile("rb") as stream:
        line = stream.readline(MAX_FRAME + 1)
    if not line.endswith(b"\n"):
        raise ValueError("incomplete request")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("invalid request")
    return value


def _version(st):
    last = (st.get("steps") or [{}])[-1]
    revision = hashlib.sha256(json.dumps(st, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:24]
    return {"state": st.get("state"), "step": st.get("running_step") or st.get("queued_step") or st.get("last_step"),
            "number": last.get("n"), "plan_id": st.get("retry_plan_id"), "revision": revision}


class _Owner:
    def __init__(self, identity, flow, inbox, drop, gate, stop):
        self.identity, self.flow, self.inbox, self.drop = identity, flow, inbox, drop
        self.gate, self.stop = gate, stop
        self.plan_revision = 0
        flow.task_version = _version

    def publish(self, phase="running"):
        with self.flow._cv:
            data = {"state": phase, "owner": self.identity, "updated_at": time.time(),
                    "provider": self.flow.provider, "running": sorted(self.flow._running),
                    "queued": [code for code, _ in self.flow._queue]}
        atomic_write_json(_directory(self.flow.root) / "status.json", data)

    def _expected(self):
        # Always take plan before flow, as in PlanManager.tick. Exclude unrelated workers' progress.
        plan = self.inbox.plan.data.get("active") or {}
        history = self.inbox.plan.data.get("history") or [{}]
        return {"owner": self.identity,
                "plan": {"id": plan.get("id"), "state": plan.get("state"), "last": history[0].get("id"),
                         "revision": self.plan_revision,
                         "quota": bool((plan.get("quota") or {}).get("active"))},
                "queue": {"paused": self.flow.paused, "since": self.flow.pause_since,
                          "count": self.flow.pause_count, "provider": self.flow.provider,
                          "roles": dict(self.flow.agent_roles)}}

    def view(self, path, key):
        if path == "projection":
            from ..web.projection_pages import generation_task_rows
            return {"tasks": generation_task_rows(self.flow.root, self.flow)}
        if path == PLAN:
            with self.inbox.plan._lock, self.flow._cv:
                result = endpoint.view(self.flow, self.inbox, self.drop, path)
                expected = self._expected()
        else:
            with self.inbox.plan._lock, self.flow._cv:
                expected = self._expected()
            result = endpoint.view(self.flow, self.inbox, self.drop, path, key)
        if path == "/api/gen":
            expected["tasks"] = {r["code"]: r.pop("_expected") for r in result["tasks"]}
        elif match := endpoint.DETAIL.fullmatch(path):
            if match[2]:
                # Manual repairs already compare all file contents under the queue lock.
                expected["repair"] = result["revision"]
            expected["tasks"] = {match[1]: result.pop("_expected")}
        return {**result, "expected": expected}

    def _check(self, path, body, expected):
        current = self._expected()
        if not isinstance(expected, dict) or expected.get("owner") != self.identity:
            raise FlowError(409, CHANGED)
        if path.startswith(PLAN) and expected.get("plan") != current["plan"]:
            raise FlowError(409, CHANGED)
        # A manual resume may also clear quota. Do not start new work with an unreviewed provider.
        checks_queue = path in (PLAN, PLAN + "/resume") or (
            path.startswith("/api/gen/") and path != "/api/gen/cancel")
        if checks_queue and expected.get("queue") != current["queue"]:
            raise FlowError(409, CHANGED)
        codes = []
        if path in ("/api/gen/start", "/api/gen/cancel"):
            codes = body.get("codes")
            if not isinstance(codes, list) or not codes or not all(isinstance(c, str) for c in codes):
                raise FlowError(400, "請先選擇生成任務")
        elif match := endpoint.ACTION.fullmatch(path):
            if match[2] == "repair":
                if not body.get("revision") or expected.get("repair") != body["revision"]:
                    raise FlowError(409, CHANGED)
            codes = [match[1]]
        targets = expected.get("tasks")
        for code in codes:
            st = state.read(self.flow.code_dir(code))
            if not st or not isinstance(targets, dict) or targets.get(code) != _version(st):
                raise FlowError(409, CHANGED)
        return current["plan"]["id"]

    def handle(self, request):
        path, action = request.get("path"), request.get("action")
        if not isinstance(path, str) or request.get("owner") != self.identity or self.stop.is_set():
            raise FlowError(409, CHANGED)
        if action == "read":
            return self.view(path, request.get("key"))
        if action != "change" or not isinstance(request.get("body"), dict):
            raise FlowError(400, "無法識別這項操作")
        body = dict(request["body"])
        expected = body.pop("expected", None)
        safe = path in (PLAN + "/pause", PLAN + "/cancel", "/api/gen/cancel")
        # Batch quiesce can restore its own pause before the gate opens. Workers still check the gate.
        restoring = path == PLAN + "/resume" and request.get("restore") is True
        lease = nullcontext() if safe or restoring else self.gate.work_lease("genflow:command")
        with lease, self.inbox.plan._lock, self.flow._cv:
            plan_id = self._check(path, body, expected)
            deadline = request.get("deadline")
            if (self.stop.is_set() or type(deadline) not in (float, int)
                    or not 0 < deadline - time.monotonic() <= TIMEOUT):
                raise FlowError(409, CHANGED)
            result = endpoint.change(self.flow, self.inbox, path, body, plan_id=plan_id)
            if path.startswith(PLAN + "/"):
                self.plan_revision += 1  # A pause followed by a resume invalidates the old running view.
            if path in ("/api/gen/provider", "/api/gen/agents"):
                result = {**result, "expected": self._expected()}
            return result

    def serve(self, listener):
        self.publish()
        next_update = time.monotonic() + HEARTBEAT
        while not self.stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                if time.monotonic() >= next_update:
                    self.publish()
                    next_update = time.monotonic() + HEARTBEAT
                continue
            with conn:
                conn.settimeout(5)
                try:
                    request = _read(conn)
                    result = self.handle(request)
                    reply = {"result": result}
                except (PlanError, FlowError) as exc:
                    reply = {"status": exc.status, "error": exc.message}
                except AdmissionClosed:
                    reply = {"status": 409, "error": "正在準備停止服務，請稍後再試"}
                except Exception as exc:
                    # No uploads, credentials or private paths in logs or responses.
                    print(f"生成與收件請求未完成（{type(exc).__name__}）", flush=True)
                    reply = {"status": 503, "error": UNCERTAIN}
                self.publish()
                next_update = time.monotonic() + HEARTBEAT
                try:
                    _write(conn, reply)
                except (OSError, ValueError, FlowError):
                    pass  # The client reconciles against a fresh read. Never replay a command.


def run(root, stop, *, runs_dir, inbox_dir, plan_path, drop_cfg=None, flow_options=None):
    """Hold the lease across recovery, dispatch and shutdown of every writer."""
    from ..inbox.drop import DropIntake
    from ..inbox.service import Inbox

    root = Path(root).resolve()
    identity = uuid.uuid4().hex
    directory = _directory(root)
    with _ownership(directory, identity) as owner_fd, ExitStack() as cleanup:
        atomic_write_json(directory / "status.json",
                          {"owner": identity, "state": "starting", "updated_at": time.time()})
        address = _address(identity)
        address.parent.mkdir(mode=0o700)
        cleanup.callback(address.parent.rmdir)
        cleanup.callback(address.unlink, missing_ok=True)
        listener = cleanup.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(address))
        listener.listen(16)
        listener.settimeout(0.25)
        gate = AdmissionGate(Path(runs_dir) / "_operations")

        def allowed():
            return not stop.is_set() and gate.is_open()

        flow = Flow(root, start_workers=False, stop_event=stop, **(flow_options or {}))
        flow.owner_fd = owner_fd
        cleanup.callback(flow.shutdown)
        flow.set_admission_check(allowed)
        inbox = Inbox(flow, directory=inbox_dir, plan_path=plan_path)
        cleanup.callback(inbox.shutdown)
        flow.start_workers()
        drop = None
        if drop_cfg and drop_cfg.get("enabled", True) and drop_cfg.get("dir"):
            drop = DropIntake(inbox, Path(str(drop_cfg["dir"])).expanduser(),
                              log_path=Path(plan_path).parent / "投遞日誌.jsonl",
                              subdir=str(drop_cfg.get("subdir") or "視頻md"),
                              settle_s=float(drop_cfg.get("settle_seconds", 10)),
                              interval_s=float(drop_cfg.get("interval_seconds", 30)),
                              auto_plan=drop_cfg.get("auto_plan", True) is True, should_run=allowed)
            cleanup.callback(drop.shutdown)
        owner = _Owner(identity, flow, inbox, drop, gate, stop)
        try:
            owner.serve(listener)
        finally:
            stop.set()
            owner.publish("stopped")


def serve():
    from ..data import config
    from ..strategies import BUILTIN
    from ..strategies.loader import STRATEGIES_DIR

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    run(STRATEGIES_DIR, stop, runs_dir=config.path("runs_dir"), inbox_dir=config.ROOT / "收件",
        plan_path=config.ROOT / ".cache" / "inbox" / "轉換計劃.json",
        drop_cfg=(config.settings().get("inbox") or {}).get("drop"),
        flow_options={"reserved": set(BUILTIN), "symbols": config.symbols(), "data_dir": config.data_dir()})


class GenerationClient:
    """Web adapter. No recovery, worker, provider calls or edits to the workflow tree."""

    def __init__(self, root, cfg=None):
        from ..data import config
        self.root = Path(root).resolve()
        self.cfg = cfg or GenConfig.from_settings(config.settings().get("gen"))
        self._last = {}

    @property
    def provider(self):
        return _current(self.root)[0].get("provider", self.cfg.provider)

    def health(self):
        return service_status(self.root)

    def is_active(self, code):
        snap, status = _current(self.root)
        if status["available"]:
            return code in snap["running"] or code in snap["queued"]
        # When offline only an already frozen workflow is known to be finished.
        directory = self.root / code
        return (directory / state.STATE_NAME).exists() and (state.read(directory) or {}).get("state") != "frozen"

    @staticmethod
    def _exchange(owner, path, *, body=None, key=None, restore=False):
        request = {"action": "read" if body is None else "change", "owner": owner, "path": path,
                   "body": body, "key": key, "restore": restore, "deadline": time.monotonic() + TIMEOUT}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(TIMEOUT)
            conn.connect(str(_address(owner)))
            _write(conn, request)
            reply = _read(conn)
        if "error" in reply:
            raise FlowError(reply["status"], reply["error"])
        return reply["result"]

    def read(self, path, key=None):
        snap, health = _current(self.root)
        if health["available"]:
            try:
                result = self._exchange(snap["owner"], path, key=key)
            except (OSError, ValueError, KeyError):
                health = _status("unavailable", snap)
            else:
                # The capture belongs to this process and this owner. Never cache file contents.
                if path in ("/api/gen", "summary", "/api/inbox", PLAN, "/api/inbox/summary"):
                    self._last[path] = result
                return {**result, "generation_service": health}
        empty = {
            "/api/gen": {"tasks": [], "queue": {"running": {}, "queued": []}, "settings": {}, "symbols": []},
            "summary": {"tasks": [], "queue": {}}, "projection": {"tasks": []},
            "/api/inbox": {"ideas": [], "counts": {}, "marks": [], "screen_list": [], "symbols": []},
            "/api/inbox/summary": {"counts": {}}, PLAN: {"plan": None, "last": None},
            "/api/inbox/drop": {"enabled": False},
        }
        if path not in empty:
            raise FlowError(503, health["detail"])
        return {**self._last.get(path, empty[path]), "expected": None, "generation_service": health}

    def change(self, path, body, *, restore=False):
        snap, health = _current(self.root)
        if not health["available"]:
            raise FlowError(503, health["detail"])
        try:
            return self._exchange(snap["owner"], path, body=body, restore=restore)
        except (OSError, ValueError, KeyError):
            raise FlowError(503, UNCERTAIN) from None

    def list(self):
        return self.read("/api/gen")

    def summary(self):
        return self.read("/api/inbox/summary")

    def status_snapshot(self):
        return self.read("summary")

    def projection(self):
        return self.read("projection")

    def plan_for_resume(self):
        """Distinguish an empty active plan from an unreachable owner. Never use a cached plan."""
        result = self.read(PLAN)
        if not result["generation_service"]["available"]:
            return False, None
        return True, result.get("plan")

    def native_plan(self):
        result = self.read(PLAN)
        health = result["generation_service"]
        if not health["available"]:
            if health["state"] in ("missing", "stopped"):
                return None
            raise RuntimeError(health["detail"])
        return result.get("plan")

    def native_action(self, action, plan_id):
        result = self.read(PLAN)
        plan = result.get("plan")
        if not result.get("expected") or not plan or plan["id"] != plan_id:
            raise RuntimeError(CHANGED)
        states = {"pause": ("running",), "resume": ("paused",), "cancel": ("running", "paused")}
        if plan["state"] not in states[action]:
            return {"ok": True, "state": plan["state"]}
        return self.change(PLAN + "/" + action, {"expected": result["expected"]}, restore=action == "resume")
