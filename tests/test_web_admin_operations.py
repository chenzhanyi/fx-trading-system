import json
import shutil
import subprocess
import time
from io import BytesIO
from threading import RLock
from types import SimpleNamespace

import pytest

from fx.data import config
from fx.operations import connectivity, lifecycle
from fx.web.server import Handler, STATIC_DIR


NODE = shutil.which("node")


@pytest.fixture
def operations(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "settings", lambda: {})

    def acknowledge():
        calls.append("ack")
        return {"acknowledged_at_utc": "2026-11-27T00:00:00Z"}

    def probe(_settings):
        calls.append("probe")
        return {"ok": True, "results": []}

    monkeypatch.setattr(lifecycle, "acknowledge_notice", acknowledge)
    monkeypatch.setattr(connectivity, "run", probe)
    # No admission lock or work-lease adapter is needed for either operation.
    server = SimpleNamespace(app=object(), console=object(), jobs=None, token="test-token",
                             _admission_closed=True)
    return server, calls


def _post(path, body=None, *, token=True):
    headers = [f"POST {path} HTTP/1.1", "Host: localhost"]
    if token:
        headers.append("X-FX-Token: test-token")
    if body is not None:
        headers.extend(["Content-Type: application/json", f"Content-Length: {len(body)}"])
    return ("\r\n".join(headers) + "\r\n\r\n").encode() + (body or b"")


def _handler(server, requests):
    handler = Handler.__new__(Handler)
    handler.server = server
    handler.rfile = BytesIO(requests)
    handler.wfile = BytesIO()
    handler.close_connection = True
    handler.log_message = lambda *_: None
    return handler


@pytest.mark.parametrize("path, action", [("/api/operations/recovery/ack", "ack"),
                                          ("/api/operations/connectivity", "probe")])
def test_management_posts_consume_body_on_reused_connection(operations, path, action):
    server, calls = operations
    first = _post(path, b"{}")
    second = _post(path, b"{ }")
    handler = _handler(server, first + second)

    handler.handle_one_request()
    assert handler.rfile.tell() == len(first)
    assert not handler.close_connection
    handler.handle_one_request()
    assert handler.rfile.tell() == len(first + second)
    assert handler.wfile.getvalue().count(b"HTTP/1.1 200 OK") == 2
    assert calls == [action, action]


@pytest.mark.parametrize("path", ["/api/operations/recovery/ack", "/api/operations/connectivity"])
@pytest.mark.parametrize("body, token, status", [(None, True, 200), (b"", True, 200),
    (b"[]", True, 400), (b"null", True, 400), (b"{", True, 400),
    (b'{"unexpected":1}', True, 400), (b"{}", False, 403)])
def test_management_posts_validate_body_before_acting(operations, path, body, token, status):
    server, calls = operations
    request = _post(path, body, token=token)
    handler = _handler(server, request)
    handler.handle_one_request()

    assert handler.rfile.tell() == len(request)
    assert handler.wfile.getvalue().startswith(f"HTTP/1.1 {status} ".encode())
    assert len(calls) == (1 if status == 200 else 0)


@pytest.mark.parametrize("path", ["/api/operations/recovery/ack", "/api/operations/connectivity"])
def test_management_posts_consume_rejected_content_type_body(operations, path):
    server, calls = operations
    body = b"{}"
    request = (f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
               "X-FX-Token: test-token\r\nContent-Type: text/plain\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    handler = _handler(server, request)

    handler.handle_one_request()

    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 415 ")
    assert handler.rfile.tell() == len(request)
    assert calls == []


@pytest.mark.parametrize("path", ["/api/operations/recovery/ack", "/api/operations/connectivity"])
def test_management_posts_consume_reasonably_sized_oversize_body(operations, path):
    server, calls = operations
    body = b"x" * 5000
    request = (f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
               "X-FX-Token: test-token\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    handler = _handler(server, request)

    handler.handle_one_request()

    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 413 ")
    assert handler.rfile.tell() == len(request)
    assert calls == []


@pytest.mark.parametrize("path", ["/api/operations/recovery/ack", "/api/operations/connectivity"])
def test_management_posts_consume_65537_byte_body_before_413(operations, path):
    server, calls = operations
    body = b"x" * 65537
    request = _post(path, body)
    handler = _handler(server, request)

    handler.handle_one_request()

    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 413 ")
    assert handler.rfile.tell() == len(request)
    assert handler.close_connection
    assert calls == []


@pytest.mark.parametrize("path", ["/api/operations/recovery/ack", "/api/operations/connectivity"])
def test_management_posts_reject_transfer_encoding_presence_without_consuming_body(
        operations, path):
    server, calls = operations
    body = b"x" * 65537
    headers = (f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
               "X-FX-Token: test-token\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\n"
               "Transfer-Encoding:   \r\nTransfer-Encoding: chunked\r\n\r\n").encode()
    request = headers + body
    handler = _handler(server, request)

    handler.handle_one_request()

    response = handler.wfile.getvalue()
    assert response.startswith(b"HTTP/1.1 400 ")
    assert json.loads(response.split(b"\r\n\r\n", 1)[1]) == {"error": "請求長度格式不對"}
    assert handler.rfile.tell() == len(headers)
    assert handler.rfile.tell() < len(request)
    assert handler.close_connection
    assert calls == []


@pytest.mark.parametrize("path", ["/api/operations/recovery/ack", "/api/operations/connectivity"])
@pytest.mark.parametrize("clock_step, expected_drain", [(0.0, 1024 * 1024), (0.5, 0)])
def test_management_posts_bound_huge_body_drain_and_restore_timeout(
        operations, path, monkeypatch, clock_step, expected_drain):
    from fx.web import server as web_server

    server, calls = operations
    header = (f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
              "X-FX-Token: test-token\r\nContent-Type: application/json\r\n"
              "Content-Length: 536870912\r\n\r\n").encode()

    class Stream:
        def __init__(self, prefix):
            self.prefix = BytesIO(prefix)
            self.drained = 0
        def readline(self, size=-1):
            return self.prefix.readline(size)
        def read1(self, size):
            assert size <= 8192
            assert self.drained + size <= web_server.MANAGEMENT_DRAIN_CAP
            self.drained += size
            return b"x" * size

    class Connection:
        def __init__(self):
            self.timeout = 17
            self.timeouts = []
        def gettimeout(self):
            return self.timeout
        def settimeout(self, value):
            self.timeout = value
            self.timeouts.append(value)

    handler = _handler(server, header)
    handler.rfile = Stream(header)
    handler.connection = Connection()
    # A deterministic clock verifies the loop has a deadline check on every read.
    now = [0.0]
    def clock():
        now[0] += clock_step
        return now[0]
    monkeypatch.setattr(web_server, "time", SimpleNamespace(monotonic=clock))

    handler.handle_one_request()

    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 413 ")
    if expected_drain:
        assert handler.rfile.drained == expected_drain
    else:
        assert 0 < handler.rfile.drained <= 32768
    assert handler.connection.timeout == 17
    assert handler.connection.timeouts[-1] == 17
    assert all(timeout <= web_server.MANAGEMENT_DRAIN_DEADLINE_S for timeout in handler.connection.timeouts[:-1])
    if not expected_drain:
        assert handler.connection.timeouts[-4:-1] == [1.5, 1.0, 0.5]
    assert handler.close_connection
    assert calls == []


def test_management_post_consumes_body_before_host_rejection(operations):
    server, calls = operations
    body = b"{}"
    request = ("POST /api/operations/recovery/ack HTTP/1.1\r\nHost: example.com\r\n"
               "X-FX-Token: test-token\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    handler = _handler(server, request)

    handler.handle_one_request()

    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 403 ")
    assert handler.rfile.tell() == len(request)
    assert calls == []


def test_management_post_with_ambiguous_framing_is_not_consumed(operations):
    server, calls = operations
    body = b"{}"
    request = ("POST /api/operations/connectivity HTTP/1.1\r\nHost: localhost\r\n"
               "X-FX-Token: test-token\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\nTransfer-Encoding: chunked\r\n\r\n").encode() + body
    handler = _handler(server, request)

    handler.handle_one_request()

    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 400 ")
    assert handler.rfile.tell() < len(request)
    assert handler.close_connection
    assert calls == []


def test_management_post_rejects_duplicate_content_length_even_when_first_is_zero(operations):
    server, calls = operations
    request = ("POST /api/operations/recovery/ack HTTP/1.1\r\nHost: localhost\r\n"
               "X-FX-Token: test-token\r\nContent-Type: application/json\r\n"
               "Content-Length: 0\r\nContent-Length: 2\r\n\r\n{}").encode()
    handler = _handler(server, request)

    handler.handle_one_request()

    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 400 ")
    assert handler.rfile.tell() < len(request)
    assert handler.close_connection
    assert calls == []


def test_management_prebuffer_does_not_leak_into_next_keepalive_post(operations):
    server, _ = operations
    first = _post("/api/operations/recovery/ack", b"{}")
    second = _post("/api/test", b'{"ordinary":true}')
    handler = _handler(server, first + second)
    handler._is_projection = lambda path: path == "/api/test"
    handler._api = lambda method, path, _q: (
        200, handler._read_json(4096, allow_empty=(path == "/api/operations/recovery/ack")))

    handler.handle_one_request()
    handler.handle_one_request()

    assert handler.rfile.tell() == len(first + second)
    assert handler.wfile.getvalue().count(b"HTTP/1.1 200 OK") == 2


def test_batch_partial_failure_preserves_receipt_in_conflict_response(operations):
    server, _ = operations
    receipt = {"request_id": "pause-1", "completed_steps": ["write_flag"],
               "failed_step": "native_pause", "pending_steps": ["native_pause", "save_generation"]}
    result = {"ok": False, "message": "已寫入暫停旗標，原生計劃暫停失敗", "receipt": receipt}
    server.batch_manager = SimpleNamespace(control=lambda *_: result)
    server._admission_lock = RLock()
    handler = _handler(server, _post("/api/batches/main:001/pause",
                                    b'{"version":"v1","request_id":"pause-1"}'))
    handler._json = lambda status, obj: setattr(handler, "response", (status, obj))
    handler.handle_one_request()

    assert handler.response == (409, {**result, "error": result["message"]})


def test_expired_http_batch_resume_writes_no_admission_lease(tmp_path):
    from test_operations_batches import _body, _ops
    from fx.operations.admission import AdmissionGate

    manager = _ops(tmp_path, quota={"remaining_percent": 80})
    initial = manager.detail("main:001")
    paused = manager.control("main:001", "pause", _body(initial))["batch"]
    body = _body(paused)
    control_dir = tmp_path / "state/main-batch-coordinator/cohorts/batch-001/first-round"
    before = {path: path.read_bytes() for path in control_dir.rglob("*") if path.is_file()}
    manager.clock = lambda: time.time() + 2 * 86400
    gate = AdmissionGate(tmp_path / "operations")
    writes = _spy_gate_writes(gate)
    server = SimpleNamespace(app=object(), console=object(), jobs=None, token="test-token",
        batch_manager=manager, _admission_closed=False, _admission_lock=RLock(), admission_gate=gate)
    handler = _handler(server, _post("/api/batches/main:001/resume",
                                     json.dumps(body).encode()))
    handler._json = lambda status, obj: setattr(handler, "response", (status, obj))
    handler.handle_one_request()

    assert handler.response[0] == 409
    assert "過期" in handler.response[1]["error"]
    assert writes == []
    assert {path: path.read_bytes() for path in before} == before
    assert (control_dir / "PAUSE").read_bytes() == before[control_dir / "PAUSE"]
    assert not gate.lock_path.exists()
    assert not gate.state_path.exists()


def test_http_pause_rejects_non_object_coordinator_control_without_writes(tmp_path):
    from test_operations_batches import _ops

    manager = _ops(tmp_path)
    coordinator = tmp_path / "state/main-batch-coordinator"
    (coordinator / "control.json").write_text("[]", encoding="utf-8")
    version = manager.detail("main:001")["version"]
    before = {path: path.read_bytes() for path in coordinator.rglob("*") if path.is_file()}
    writes = []
    original_write = manager._atomic_control_write

    def capture_write(path, data):
        writes.append((path, dict(data)))
        return original_write(path, data)

    manager._atomic_control_write = capture_write
    server = SimpleNamespace(app=object(), console=object(), jobs=None, token="test-token",
        batch_manager=manager, _admission_closed=False, _admission_lock=RLock())
    handler = _handler(server, _post("/api/batches/main:001/pause",
                                     json.dumps({"version": version, "request_id": "bad-control"}).encode()))
    handler._json = lambda status, obj: setattr(handler, "response", (status, obj))
    handler.handle_one_request()

    assert handler.response[0] == 409
    after = {path: path.read_bytes() for path in coordinator.rglob("*") if path.is_file()}
    assert after == before
    assert writes == []


def test_valid_http_batch_resume_uses_real_admission_lease(tmp_path):
    from test_operations_batches import _body, _ops
    from fx.operations.admission import AdmissionGate

    manager = _ops(tmp_path, quota={"remaining_percent": 80})
    original = manager.detail("main:001")
    paused = manager.control("main:001", "pause", _body(original))["batch"]
    body = _body(paused)
    gate = AdmissionGate(tmp_path / "operations")
    writes = _spy_gate_writes(gate)
    server = SimpleNamespace(app=object(), console=object(), jobs=None, token="test-token",
        batch_manager=manager, _admission_closed=False, _admission_lock=RLock(), admission_gate=gate)
    handler = _handler(server, _post("/api/batches/main:001/resume", json.dumps(body).encode()))
    handler._json = lambda status, obj: setattr(handler, "response", (status, obj))
    handler.handle_one_request()

    assert handler.response[0] == 202
    assert len(writes) == 2
    assert writes[0]["active"]
    assert writes[1]["active"] == {}


@pytest.mark.parametrize("mismatch", ["version", "action"])
def test_native_receipt_identity_conflict_returns_http_409_without_writes(tmp_path, mismatch):
    from test_operations_batches import _body, _ops
    from fx.operations.admission import AdmissionGate

    native_calls = []
    manager = _ops(tmp_path, native={"id": "native-http-conflict", "state": "running",
                                    "updated_at": time.time(), "counts": {"running": 1, "pending": 29}})
    row = next(r for r in manager.listing()["batches"] if r["kind"] == "native")
    body = _body(row)
    created = manager.control(row["id"], "pause", body)
    assert created["receipt"]["state"] == "complete"
    manager.native_action = lambda action, plan_id: native_calls.append((action, plan_id))
    state_root = tmp_path / "state"
    before = {path: path.read_bytes() for path in state_root.rglob("*") if path.is_file()}
    atomic_writes = []
    original_write = manager._atomic_control_write

    def capture_write(path, data):
        atomic_writes.append(path)
        return original_write(path, data)

    manager._atomic_control_write = capture_write
    gate = AdmissionGate(tmp_path / "operations")
    gate_writes = _spy_gate_writes(gate)
    server = SimpleNamespace(app=object(), console=object(), jobs=None, token="test-token",
        batch_manager=manager, _admission_closed=False, _admission_lock=RLock(), admission_gate=gate)
    if mismatch == "version":
        body["version"] = "0" * 64
        action = "pause"
    else:
        action = "resume"
    handler = _handler(server, _post(f"/api/batches/{row['id']}/{action}", json.dumps(body).encode()))
    handler._json = lambda status, obj: setattr(handler, "response", (status, obj))
    handler.handle_one_request()

    expected = "request_id 已用於不同批次身分、版本或動作，request_id conflict"
    assert handler.response == (409, {"error": expected})
    assert "identity/version/action conflict" not in handler.response[1]["error"]
    assert {path: path.read_bytes() for path in state_root.rglob("*") if path.is_file()} == before
    assert atomic_writes == []
    assert gate_writes == []
    assert not gate.lock_path.exists()
    assert not gate.state_path.exists()
    assert native_calls == []


def _spy_gate_writes(gate):
    writes = []
    original_write = gate._write

    def capture(state):
        writes.append(dict(state))
        return original_write(state)

    gate._write = capture
    return writes


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_system_controls_refresh_and_retry_only_the_displayed_receipt(tmp_path):
    from test_console import DOM_SHIM

    sources = [DOM_SHIM]
    for name in ("common.js", "system.js"):
        sources.append((STATIC_DIR / "js" / name).read_text(encoding="utf-8"))
    sources.append(r"""
const assert = require("node:assert/strict");
El_.prototype.addEventListener = function (name, fn) { this[name] = fn; };
globalThis.confirm = () => true;
let requestSequence = 0;
Object.defineProperty(globalThis, "crypto", {value: {randomUUID: () => `request-${++requestSequence}`}});
const active = {id: "main:001", state: "running", round: "first", version: "v1",
  stale: false, available_actions: ["pause"]};
const stale = {id: "main:002", state: "running", round: "first", version: "old",
  stale: true, available_actions: ["pause", "resume", "cancel"], control_reason: "批次資料已過期"};
const receipt = {request_id: "request-1", requested_version: "v1", action: "pause",
  batch_id: active.id, round: "first", state: "partial", retry_eligible: true,
  completed_steps: ["control_marker"], failed_step: "native_pause", pending_steps: ["native_pause", "save_generation"]};
const posts = [];
let snapshot = active, reads = 0, failFirst;
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
FX.get = async () => { reads++; return {batches: {batches: [snapshot, stale]}}; };
FX.post = (path, body) => {
  posts.push([path, body]);
  if (posts.length === 1) return new Promise((_, reject) => { failFirst = reject; });
  if (posts.length === 3) {
    snapshot = {...snapshot, version: "v4"};
    return Promise.reject(Object.assign(new Error("批次狀態已變更，請刷新後重新選擇"), {status: 409}));
  }
  snapshot = {...active, state: "paused", version: "v3", available_actions: ["resume"],
    control_receipt: {...receipt, state: "complete", retry_eligible: false, failed_step: null, pending_steps: [],
      completed_steps: ["control_marker", "native_pause", "save_generation"]}};
  return Promise.resolve({ok: true, message: "已完成", receipt: snapshot.control_receipt});
};
function walk(node) { return [node, ...(node.childNodes || []).flatMap(walk)]; }
function content(node) { return walk(node).filter(n => n.nodeType === 3).map(n => n.data).join(""); }
const main = document.createElement("main");
function button(label) { return walk(main).find(n => n.tagName === "button" && content(n) === label); }
(async () => {
  const view = FX.views.system(main);
  try {
    await new Promise(setImmediate);
    assert.equal(walk(main).filter(n => n.tagName === "button" && content(n) === "暫停").length, 1);
    assert.match(content(main), /批次資料已過期/);
    assert.equal(button("取消"), undefined);
    const pause = button("暫停");
    const first = pause.click();
    await pause.click();
    assert.equal(posts.length, 1);
    snapshot = {...active, state: "paused", version: "v2", available_actions: [], control_receipt: receipt};
    failFirst(Object.assign(new Error("部分完成"), {status: 409, body: {message: "部分完成", receipt}}));
    await first;
    assert.equal(reads, 2);
    assert.equal(button("暫停"), undefined);
    assert.match(content(main), /已完成/);
    assert.match(content(main), /失敗步驟/);
    assert.match(content(main), /待/);
    await button("續做未完成步驟").click();
    assert.deepEqual(posts, Array(2).fill(["/api/batches/main%3A001/pause", {version: "v1", request_id: "request-1"}]));
    assert.equal(reads, 3);
    assert.equal(button("續做未完成步驟"), undefined);
    assert.ok(button("續跑"));
    await button("續跑").click();
    assert.equal(reads, 4);
    assert.deepEqual(posts[2], ["/api/batches/main%3A001/resume", {version: "v3", request_id: "request-2"}]);
    assert.match(content(main), /批次狀態已變更，請刷新後重新選擇/);
  } finally { view(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
    script = tmp_path / "system_controls.js"
    script.write_text("\n".join(sources), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_partial_batch_receipt_survives_refresh_without_batch_row(tmp_path):
    from test_console import DOM_SHIM

    sources = [DOM_SHIM]
    for name in ("common.js", "system.js"):
        sources.append((STATIC_DIR / "js" / name).read_text(encoding="utf-8"))
    sources.append(r"""
const assert = require("node:assert/strict");
El_.prototype.addEventListener = function (name, fn) { this[name] = fn; };
globalThis.confirm = () => true;
Object.defineProperty(globalThis, "crypto", {value: {randomUUID: () => "original-id"}});
let snapshot = {id:"native:sample", state:"running", round:"native", version:"v1", available_actions:["cancel"]};
let rejectPost, resolveRetry, postArgs, postCount=0;
FX.setTitle = FX.load = () => {}; FX.mountProjection = () => () => {};
FX.get = async () => ({batches:{batches: snapshot ? [snapshot] : []}});
FX.post = (path, body) => { postArgs=[path,body]; postCount++; return new Promise((resolve,reject) => { if(postCount===1) rejectPost=reject; else resolveRetry=resolve; }); };
function walk(n){return [n,...(n.childNodes||[]).flatMap(walk)]}
function text(n){return walk(n).filter(x=>x.nodeType===3).map(x=>x.data).join("")}
const main=document.createElement("main"), view=FX.views.system(main);
function button(label){return walk(main).find(n=>n.tagName==="button"&&text(n)===label)}
(async()=>{ try {
  await new Promise(setImmediate);
  const request=button("取消").click(); await new Promise(setImmediate);
  snapshot=null;
  rejectPost(Object.assign(new Error("已部分套用"),{status:409,body:{message:"原生計劃已取消，控制世代待保存",receipt:{request_id:"original-id",retry_eligible:true,completed_steps:["control_marker","native_pause"],failed_step:"save_generation",pending_steps:["save_generation"]}}}));
  await request;
  await new Promise(resolve=>setTimeout(resolve,0));
  assert.match(text(main),/原生計劃已取消，控制世代待保存/);
  assert.match(text(main),/已完成：批次旗標、暫停原生計劃/);
  assert.match(text(main),/失敗步驟：保存控制世代/);
  assert.match(text(main),/待處理：保存控制世代/);
  assert.equal(walk(main).some(n=>n.tagName==="article"&&text(n).includes("native:sample")),false);
  assert.ok(walk(main).some(n=>n.attrs?.role==="alert"));
  const retry=button("續做未完成步驟"); assert.ok(retry);
  const retryRequest=retry.click(); await new Promise(setImmediate);
  assert.deepEqual(postArgs,["/api/batches/native%3Asample/cancel",{version:"v1",request_id:"original-id"}]);
  resolveRetry({ok:true,receipt:{request_id:"original-id",retry_eligible:false,completed_steps:["control_marker","native_pause","save_generation"],pending_steps:[]}});
  await retryRequest;
  assert.equal(button("續做未完成步驟"),undefined);
  assert.doesNotMatch(text(main),/原生計劃已取消，控制世代待保存/);
  assert.equal(walk(main).some(n=>n.attrs?.["data-request-id"]==="original-id"),false);
} finally { view(); }
})().catch(e=>{console.error(e);process.exitCode=1});
""")
    script = tmp_path / "batch_receipt_survives.js"
    script.write_text("\n".join(sources), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(NODE is None, reason="沒有 node")
@pytest.mark.parametrize("variant", ["complete", "stale", "ineligible", "missing", "unavailable", "no_version"])
def test_refreshed_batch_receipt_disables_retry_and_stale_handler(tmp_path, variant):
    from test_console import DOM_SHIM

    shim = DOM_SHIM.replace("add: (c) => {}, toggle: () => {}, contains: () => false",
                            "add: (c) => { this.attrs.class = ((this.attrs.class || '') + ' ' + c).trim(); }, toggle: () => {}, contains: () => false")
    sources = [shim]
    for name in ("common.js", "system.js"):
        sources.append((STATIC_DIR / "js" / name).read_text(encoding="utf-8"))
    sources.append(r"""
const assert = require("node:assert/strict");
El_.prototype.addEventListener = function (name, fn) { this[name] = fn; };
globalThis.confirm = () => true;
Object.defineProperty(globalThis, "crypto", {value: {randomUUID: () => "request-1"}});
const variant = process.argv[2];
const receipt = {request_id:"request-1", requested_version:"v1", action:"pause", batch_id:"main:001", round:"first",
  state:"partial", retry_eligible:true, completed_steps:["control_marker"], failed_step:"native_pause", pending_steps:["native_pause"]};
let snapshot = {id:"main:001", state:"running", round:"first", version:"v1", stale:false, available_actions:["pause"], control_receipt:receipt};
let posts=0;
FX.setTitle=FX.load=()=>{}; FX.mountProjection=()=>()=>{};
FX.get=async()=>({batches:{batches:[snapshot]}});
FX.post=async()=>{ posts++; snapshot = {...snapshot, stale:variant==="stale", control_reason:variant==="stale"?"批次資料已過期，無法續做":"",
  ...(variant==="no_version"?{version:null}:{}), ...(variant==="unavailable"?{control:{available:false}}:{}),
  control_receipt:variant==="missing"?null:{...receipt,
  state:variant==="complete"?"complete":"partial", retry_eligible:!["ineligible","complete"].includes(variant), failed_step:null,
  pending_steps:variant==="complete"?[]:["native_pause"]}};
 return {ok:true, message:"已處理", receipt}; };
function walk(n){return [n,...(n.childNodes||[]).flatMap(walk)]}
function text(n){return walk(n).filter(x=>x.nodeType===3).map(x=>x.data).join("")}
const main=document.createElement("main"), view=FX.views.system(main);
function button(label){return walk(main).find(n=>n.tagName==="button"&&text(n)===label)}
(async()=>{try{
 await new Promise(setImmediate);
 const oldRetry=button("續做未完成步驟"); assert.ok(oldRetry);
 const batch=walk(main).find(n=>n.tagName==="article"&&text(n).includes("main:001")); assert.ok(batch);
 assert.equal(walk(batch).filter(n=>String(n.attrs?.class||"").split(/\s+/).includes("operation-actions")).length,1);
 assert.equal(button("暫停"),undefined);
 assert.equal(button("取消"),undefined);
 await oldRetry.click(); await new Promise(setImmediate);
 if(["unavailable","no_version"].includes(variant)) {
   const currentRetry=button("續做未完成步驟"); assert.ok(currentRetry); assert.equal(currentRetry.disabled,true);
   assert.match(text(main),variant==="unavailable"?/目前批次控制不可用/:/目前批次缺少版本資訊/);
 } else if(variant==="missing") {
   assert.equal(button("續做未完成步驟"),undefined);
   assert.doesNotMatch(text(main),/續做未完成步驟/);
 } else {
   assert.equal(button("續做未完成步驟"),undefined);
   assert.match(text(main), variant==="stale"?/批次資料已過期，無法續做/:variant==="complete"?/此收條已完成，無需續做/:/此收條目前不可續做/);
 }
 if(variant==="stale") { assert.equal(button("續跑"),undefined); assert.equal(button("取消"),undefined); }
 await oldRetry.click();
 assert.equal(posts,1);
}finally{view()}})().catch(e=>{console.error(e);process.exitCode=1});
""")
    script = tmp_path / f"receipt_refresh_{variant}.js"
    script.write_text("\n".join(sources), encoding="utf-8")
    result = subprocess.run([NODE, str(script), variant], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_new_successful_refresh_replaces_different_batch_receipt(tmp_path):
    from test_console import DOM_SHIM

    sources = [DOM_SHIM]
    for name in ("common.js", "system.js"):
        sources.append((STATIC_DIR / "js" / name).read_text(encoding="utf-8"))
    sources.append(r"""
const assert = require("node:assert/strict");
El_.prototype.addEventListener = function (name, fn) { this[name] = fn; };
globalThis.confirm = () => true;
Object.defineProperty(globalThis, "crypto", {value: {randomUUID: () => "generated"}});
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push({fn, ms}); return timers.length; };
globalThis.clearTimeout = () => {};
const oldReceipt = {request_id:"old-id", requested_version:"old-v", action:"pause", batch_id:"main:001", round:"first",
  state:"partial", retry_eligible:true, completed_steps:["control_marker"], pending_steps:["native_pause"]};
const unrelatedReceipt = {...oldReceipt, request_id:"other-id", batch_id:"main:002", requested_version:"other-v", action:"cancel"};
const newReceipt = {...oldReceipt, request_id:"new-id", requested_version:"new-v", action:"resume", pending_steps:["native_resume"]};
const rows = (receipt) => [
  {id:"main:001", short_name:"Target", state:"running", round:"first", version:"current-v", available_actions:[], control_receipt:receipt},
  {id:"main:002", short_name:"Other", state:"running", round:"first", version:"other-current", available_actions:[], control_receipt:unrelatedReceipt}
];
let snapshot = {batches:{batches:rows(oldReceipt)}}, reads=0;
const posts=[];
FX.setTitle=FX.load=()=>{}; FX.mountProjection=()=>()=>{};
FX.get=async()=>{ reads++; return snapshot; };
FX.post=async(path,body)=>{posts.push([path,body]); return {ok:true,receipt:{request_id:"new-id",retry_eligible:false,pending_steps:[]}};};
function walk(n){return [n,...(n.childNodes||[]).flatMap(walk)]}
function text(n){return walk(n).filter(x=>x.nodeType===3).map(x=>x.data).join("")}
const main=document.createElement("main"), view=FX.views.system(main);
function card(id){return walk(main).find(n=>n.attrs?.["data-request-id"]===id)}
function retry(id){return walk(card(id)||document.createElement("none")).find(n=>n.tagName==="button"&&text(n)==="續做未完成步驟")}
(async()=>{try{
  await new Promise(setImmediate);
  const oldButton=retry("old-id"); assert.ok(oldButton);
  assert.ok(card("other-id"));
  const refreshTimer=timers.findLast(t=>t.ms===20000); assert.ok(refreshTimer);
  snapshot={batches:{batches:rows(newReceipt)}};
  refreshTimer.fn();
  await new Promise(setImmediate); await new Promise(setImmediate);
  assert.equal(reads,2);
  assert.equal(card("old-id"),undefined);
  assert.ok(card("new-id"));
  assert.ok(card("other-id"));
  await oldButton.click();
  assert.deepEqual(posts,[]);
  await retry("new-id").click();
  assert.deepEqual(posts,[["/api/batches/main%3A001/resume",{version:"new-v",request_id:"new-id"}]]);
}finally{view()}})().catch(e=>{console.error(e);process.exitCode=1});
""")
    script = tmp_path / "receipt_replaced_on_refresh.js"
    script.write_text("\n".join(sources), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_system_service_status_classes_are_semantically_distinct(tmp_path):
    from test_console import DOM_SHIM

    shim = DOM_SHIM.replace("add: (c) => {}, toggle: () => {}, contains: () => false",
                            "add: (c) => { this.attrs.class = ((this.attrs.class || '') + ' ' + c).trim(); }, toggle: () => {}, contains: () => false")
    sources = [shim]
    for name in ("common.js", "system.js"):
        sources.append((STATIC_DIR / "js" / name).read_text(encoding="utf-8"))
    sources.append(r"""
const assert = require("node:assert/strict");
El_.prototype.addEventListener = function (name, fn) { this[name] = fn; };
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
FX.get = async () => ({services:[
  {id:"genflow", name:"策略生成與收件", state:"ready", detail:"執行中 1 項，排隊中 2 項"},
  {id:"research", name:"研究派工", state:"ready", detail:"執行中 2 項，篩選排隊 3 項"},
  {id:"stopped-service", name:"已停止服務", state:"stopped"},
  {id:"disabled-service", name:"未啟用服務", state:"disabled"},
  {id:"failed-service", name:"失敗服務", state:"failed"},
  {id:"stale-service", name:"過期服務", state:"stale"},
  {id:"running-service", name:"執行中服務", state:"running"},
  {id:"normal-service", name:"正常服務", state:"normal"},
  {id:"degraded-service", name:"部分異常服務", state:"degraded"},
  {id:"unknown-service", name:"未知服務", state:"mystery_state", error_summary:"FUTURE_DIAGNOSTIC_CODE"}
], batches:[
  {id:"main:001",short_name:"研究批次",state:"halted",phase:"phase_future",completed:1,total:2,available_actions:[]},
  {id:"main:002",short_name:"原生生成批次",state:"running",phase:"generation",completed:1,total:2,available_actions:[]}
]});
FX.post = async () => ({});
function walk(n){return [n,...(n.childNodes||[]).flatMap(walk)];}
function text(n){return walk(n).filter(x=>x.nodeType===3).map(x=>x.data).join("");}
const main=document.createElement("main"), dispose=FX.views.system(main);
(async()=>{try{
 await new Promise(setImmediate);
 const rows=walk(main).filter(n=>n.attrs?.class==="operation-card");
 const badgeFor=(name)=>{
   const row=rows.find(n=>text(n).includes(name)); assert.ok(row, `missing ${name}`);
   return walk(row).find(n=>String(n.attrs?.class||"").includes("badge"));
 };
 assert.ok(walk(main).some(n=>n.attrs?.class==="plate" && text(n)==="受控服務"));
 assert.ok(rows.some(n=>text(n).includes("研究派工") && text(n).includes("篩選排隊 3 項")));
 const genflow=rows.find(n=>text(n).includes("策略生成與收件"));
 assert.ok(genflow); assert.match(text(genflow),/執行中 1 項，排隊中 2 項/);
 assert.match(badgeFor("策略生成與收件").attrs.class,/ok/);
 assert.match(badgeFor("已停止服務").attrs.class,/idle/);
 assert.match(badgeFor("未啟用服務").attrs.class,/idle/);
 assert.match(badgeFor("失敗服務").attrs.class,/fault/);
 assert.match(badgeFor("過期服務").attrs.class,/fault/);
 assert.match(badgeFor("執行中服務").attrs.class,/ok/);
 assert.match(badgeFor("正常服務").attrs.class,/ok/);
 assert.match(badgeFor("部分異常服務").attrs.class,/warn/);
 assert.match(badgeFor("未知服務").attrs.class,/unknown/);
 assert.doesNotMatch(text(main),/mystery_state/);
 assert.match(text(main),/未知/);
 assert.match(text(main),/FUTURE_DIAGNOSTIC_CODE/);
 const batch=walk(main).find(n=>n.attrs?.class==="operation-batch" && text(n).includes("研究批次")); assert.ok(batch, "missing halted batch");
 assert.match(text(batch),/已停止待處理/);
 assert.doesNotMatch(text(batch),/已停入場/);
 assert.match(text(batch),/phase_future/);
 const generationBatch=walk(main).find(n=>n.attrs?.class==="operation-batch" && text(n).includes("原生生成批次")); assert.ok(generationBatch);
 assert.match(text(generationBatch),/策略生成/);
}finally{dispose();}})().catch(e=>{console.error(e);process.exitCode=1});
""")
    script = tmp_path / "system_service_status.js"
    script.write_text("\n".join(sources), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_pending_batch_retry_is_disabled_when_authoritative_refresh_fails(tmp_path):
    from test_console import DOM_SHIM

    shim = DOM_SHIM.replace("add: (c) => {}, toggle: () => {}, contains: () => false",
                            "add: (c) => { this.attrs.class = ((this.attrs.class || '') + ' ' + c).trim(); }, toggle: () => {}, contains: () => false")
    sources = [shim]
    for name in ("common.js", "system.js"):
        sources.append((STATIC_DIR / "js" / name).read_text(encoding="utf-8"))
    sources.append(r"""
const assert = require("node:assert/strict");
El_.prototype.addEventListener = function (name, fn) { this[name] = fn; };
globalThis.confirm = () => true;
Object.defineProperty(globalThis, "crypto", {value:{randomUUID:()=>"retry-id"}});
const snapshot={id:"main:orphan",state:"running",round:"first",version:"v1",stale:false,available_actions:["pause"]};
let reads=0, posted=0;
FX.setTitle=FX.load=()=>{}; FX.mountProjection=()=>()=>{};
FX.get=async()=>{if(++reads===1)return {batches:{batches:[snapshot]}}; throw new Error("refresh unavailable");};
FX.post=async()=>{posted++;return {message:"部分完成",receipt:{request_id:"retry-id",retry_eligible:true,
  completed_steps:["control_marker"],failed_step:"native_pause",pending_steps:["native_pause"]}};};
function walk(n){return [n,...(n.childNodes||[]).flatMap(walk)];}
function text(n){return walk(n).filter(x=>x.nodeType===3).map(x=>x.data).join("");}
const main=document.createElement("main"),dispose=FX.views.system(main);
(async()=>{try{
 await new Promise(setImmediate);
 const pause=walk(main).find(n=>n.tagName==="button"&&text(n)==="暫停"); assert.ok(pause);
 await pause.click();
 const receipt=walk(main).find(n=>n.attrs?.["data-request-id"]==="retry-id"); assert.ok(receipt);
 const retry=walk(receipt).find(n=>n.tagName==="button"&&text(n)==="續做未完成步驟"); assert.ok(retry);
 assert.equal(retry.disabled,true);
 assert.match(text(receipt),/刷新完成前無法續做/);
 assert.equal(posted,1);
 const batch=walk(main).find(n=>n.tagName==="article"&&text(n).includes("main:orphan")); assert.ok(batch);
 assert.equal(walk(batch).filter(n=>String(n.attrs?.class||"").split(/\s+/).includes("operation-actions")).length,1);
 assert.equal(walk(batch).some(n=>n.tagName==="button"&&text(n)==="暫停"),false);
}finally{dispose();}})().catch(e=>{console.error(e);process.exitCode=1});
""")
    script = tmp_path / "pending_retry_refresh_failure.js"
    script.write_text("\n".join(sources), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_batch_controls_disable_after_poll_refresh_failure(tmp_path):
    from test_console import DOM_SHIM

    sources = [DOM_SHIM]
    for name in ("common.js", "system.js"):
        sources.append((STATIC_DIR / "js" / name).read_text(encoding="utf-8"))
    sources.append(r"""
const assert = require("node:assert/strict");
El_.prototype.addEventListener = function (name, fn) { this[name] = fn; };
Object.defineProperty(globalThis, "crypto", {value:{randomUUID:()=>"poll-request"}});
const timers=[];
globalThis.setTimeout=(fn,ms)=>{timers.push({fn,ms});return timers.length;};
globalThis.clearTimeout=()=>{};
const snapshot={batches:{batches:[{id:"main:001",state:"running",round:"first",version:"v1",available_actions:["pause"]}]}};
let reads=0; const posts=[];
FX.setTitle=FX.load=()=>{}; FX.mountProjection=()=>()=>{};
FX.get=async()=>{if(++reads===2)throw new Error("poll unavailable");return snapshot;};
FX.post=async(path,body)=>{posts.push([path,body]);return {ok:true};};
function walk(n){return [n,...(n.childNodes||[]).flatMap(walk)];}
function text(n){return walk(n).filter(x=>x.nodeType===3).map(x=>x.data).join("");}
const main=document.createElement("main"),dispose=FX.views.system(main);
(async()=>{try{
 await new Promise(setImmediate);
 const oldPause=walk(main).find(n=>n.tagName==="button"&&text(n)==="暫停"); assert.ok(oldPause);
 const poll=timers.findLast(t=>t.ms===20000); assert.ok(poll); poll.fn();
 await new Promise(setImmediate); await new Promise(setImmediate);
 assert.equal(reads,2);
 const batch=walk(main).find(n=>n.tagName==="article"&&text(n).includes("main:001")); assert.ok(batch);
 assert.equal(walk(batch).some(n=>n.tagName==="button"&&["暫停","續跑","取消"].includes(text(n))),false);
 assert.ok(walk(main).some(n=>n.attrs?.role==="status"&&text(n).includes("保留的是上次成功讀取的狀態")));
 await oldPause.click(); assert.deepEqual(posts,[]);
 const recovery=timers.findLast(t=>t.ms===20000); assert.ok(recovery); recovery.fn();
 await new Promise(setImmediate); await new Promise(setImmediate);
 assert.equal(reads,3);
 const recoveredBatch=walk(main).find(n=>n.tagName==="article"&&text(n).includes("main:001")); assert.ok(recoveredBatch);
 assert.ok(walk(recoveredBatch).some(n=>n.tagName==="button"&&text(n)==="暫停"));
}finally{dispose();}})().catch(e=>{console.error(e);process.exitCode=1});
""")
    script = tmp_path / "batch_poll_refresh_failure.js"
    script.write_text("\n".join(sources), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("closed", [False, True])
def test_assistant_query_holds_no_work_lease_and_answers_during_drain(tmp_path, monkeypatch, closed):
    """審查 2026-12-06：助手是只讀查詢，模型呼叫不可佔准入工作租約，排空時也不被拒。"""
    from fx.operations.admission import AdmissionGate
    from fx.web import core_assistant

    gate = AdmissionGate(tmp_path / "operations")
    writes = _spy_gate_writes(gate)
    seen = []

    def reply(handler, request):
        seen.append(gate.lock_path.exists() or gate.state_path.exists())
        return {"answer": "ok", "proposal": None}

    monkeypatch.setattr(core_assistant, "reply", reply)
    server = SimpleNamespace(app=object(), console=object(), jobs=None, token="test-token",
                             _admission_closed=closed, _admission_lock=RLock(), admission_gate=gate)
    handler = _handler(server, _post("/api/operations/assistant", json.dumps({"question": "狀態？"}).encode()))
    handler._json = lambda status, obj: setattr(handler, "response", (status, obj))
    handler.handle_one_request()
    assert handler.response == (200, {"answer": "ok", "proposal": None})
    assert writes == [] and seen == [False]


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_embedded_workbench_form_confirms_writes_once_and_skips_read_only(tmp_path):
    """審查 2026-12-06：內嵌管理表單的預覽／只讀 POST 不彈確認；頁面已確認的操作不再確認第二次；不重複輪詢頂欄。"""
    from test_console import DOM_SHIM

    prelude = r"""
globalThis.parent = { FX: { confirmCoreAction: async (...a) => { reviews.push(a[1]); return true; } } };
const reviews = [];
globalThis.confirm = () => true;
"""
    tail = r"""
const assert = require("node:assert/strict");
globalThis.location.search = "?core-workbench=1";
const posts = [];
globalThis.fetch = async (path) => { posts.push(path); return { ok: true, json: async () => ({}) }; };
(async () => {
  assert.equal(FX.inWorkbench(), true);
  await FX.post("/api/jobs/preview", {});
  await FX.post("/api/operations/connectivity", {});
  assert.deepEqual(reviews, []);
  assert.equal(window.confirm("取消？"), true);
  await FX.post("/api/gen/cancel", { codes: ["a"] });
  assert.deepEqual(reviews, []);
  await FX.post("/api/gen/start", { codes: ["a"] });
  assert.deepEqual(reviews, ["/api/gen/start"]);
  const before = posts.length;
  await FX.refreshStatus();
  assert.equal(posts.length, before);
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    script = tmp_path / "workbench.js"
    # location.search is read when FX.post runs; the confirm wrapper is installed at load, so set it first.
    script.write_text("\n".join([DOM_SHIM, prelude, 'globalThis.location.search = "?core-workbench=1";',
                                 (STATIC_DIR / "js" / "common.js").read_text(encoding="utf-8"), tail]),
                      encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "ok" in result.stdout


@pytest.mark.parametrize("result, status", [({"id": "0123456789ab", "status": "queued"}, 202), (None, 409)])
def test_optimize_retry_failed_cases_route_is_token_checked(tmp_path, result, status):
    from fx.operations.admission import AdmissionGate

    calls = []

    class Optimizer:
        def retry_failed_cases(self, code, batch_id, client_ref):
            calls.append((code, batch_id, client_ref))
            return result

    gate = AdmissionGate(tmp_path / "operations")
    server = SimpleNamespace(app=SimpleNamespace(), console=object(), jobs=None, token="test-token",
                             optimizer=Optimizer(), _admission_closed=False, _admission_lock=RLock(),
                             admission_gate=gate)
    path = "/api/optimize/demo_code/0123456789ab/retry-failed"
    body = json.dumps({"client_ref": "tb-0123456789ab-demo_code-grid"}).encode()
    denied = _handler(server, _post(path, body, token=False))
    denied._json = lambda s, obj: setattr(denied, "response", (s, obj))
    denied.handle_one_request()
    assert denied.response[0] == 403 and calls == []
    handler = _handler(server, _post(path, body))
    handler._json = lambda s, obj: setattr(handler, "response", (s, obj))
    handler.handle_one_request()
    assert handler.response[0] == status
    assert calls == [("demo_code", "0123456789ab", "tb-0123456789ab-demo_code-grid")]
