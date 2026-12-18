import base64
import http.client
import importlib.util
import json
from pathlib import Path
import queue
import socket
import threading
import time

import pytest

from fx.bridge import httpd, protocol, sshrelay
from fx.bridge.receiver import BridgeConfig
from fx.data import config


def _remote_module():
    path = Path(__file__).parents[1] / "mt4" / "http80_relay.py"
    spec = importlib.util.spec_from_file_location("market_http80_relay", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hello(now):
    return {"proto": 1, "ea": "1.0", "source": {"server": "Broker-Demo01", "company": "Broker Ltd"},
            "times": {"server": now, "gmt": now, "local": now},
            "symbols": [{"sym": "EURUSD", "digits": 5, "point": 0.00001}], "backfill_days": 1}


def test_remote_http_listener_exposes_only_fixed_market_posts_and_keeps_original_token():
    module = _remote_module()

    class Channel:
        def __init__(self):
            self.calls = []

        def request(self, kind, token, body, request_id):
            self.calls.append((kind, token, body, request_id))
            return 200, b'{"ok":true}'

    channel = Channel()
    server = module.LoopbackHTTPServer(channel, address=("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
        body = b'{"small":"synthetic"}'
        conn.request("POST", "/bridge/v1/bars", body=body,
                     headers={"Content-Type": "application/json", protocol.TOKEN_HEADER: "original-ea-token"})
        response = conn.getresponse()
        assert response.status == 200 and response.read() == b'{"ok":true}'
        conn.close()
        assert channel.calls == [("bars", "original-ea-token", body, 1)]

        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
        conn.request("POST", "/arbitrary/path", body=b"x", headers={"Content-Type": "application/json"})
        assert conn.getresponse().status == 404
        conn.close()
        assert len(channel.calls) == 1

        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
        conn.request("GET", "/bridge/v1/hello")
        assert conn.getresponse().status == 405
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
        conn.putrequest("POST", "/bridge/v1/bars")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(module.MAX_BODY + 1))
        conn.endheaders()
        assert conn.getresponse().status == 413
        conn.close()
        assert len(channel.calls) == 1

        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
        conn.putrequest("POST", "/bridge/v1/bars")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("X-Oversized", "x" * module.MAX_HEADER_LINE)
        conn.putheader("Content-Length", "1")
        conn.endheaders()
        assert conn.getresponse().status in (400, 431)
        conn.close()
        assert len(channel.calls) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_local_relay_forwards_only_fixed_loopback_path_and_original_token(tmp_path, monkeypatch):
    token = "market-relay-test-token-012345"
    symbols = {"EURUSD": config.symbol("EURUSD")}
    cfg = BridgeConfig(bind="127.0.0.1", symbol_map={"EURUSD": "EURUSD"}, token=token,
                       port=0, max_body_kb=64, history_check=False)
    server = httpd.make(cfg, symbols, tmp_path / "live", tmp_path / "state.json")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(sshrelay, "UPSTREAM_PORT", server.server_address[1])
    try:
        body = json.dumps(_hello(int(time.time())), separators=(",", ":")).encode()
        wire = {"v": 1, "type": "hello", "phase": "request", "id": 1, "token": token,
                "body": base64.b64encode(body).decode("ascii")}
        response = sshrelay.dispatch_request(wire)
        assert response["status"] == 200
        assert json.loads(base64.b64decode(response["body"]))["ok"] is True

        missing_token = {**wire, "id": 2, "token": None}
        assert sshrelay.dispatch_request(missing_token)["status"] == 401
        wrong_token = {**wire, "id": 3, "token": "wrong-original-token"}
        assert sshrelay.dispatch_request(wrong_token)["status"] == 401

        bad_kind = {**wire, "id": 4, "type": "status"}
        assert sshrelay.dispatch_request(bad_kind)["status"] == 400
        oversized = {**wire, "id": 5, "body": base64.b64encode(b"x" * (sshrelay.MAX_BODY + 1)).decode("ascii")}
        assert sshrelay.dispatch_request(oversized)["status"] == 400
    finally:
        server.shutdown()
        server.server_close()
        server.receiver.close()
        thread.join(timeout=2)


def test_local_relay_carries_a_full_300_bar_market_batch(tmp_path, monkeypatch):
    token = "market-relay-batch-token-012345"
    cfg = BridgeConfig(bind="127.0.0.1", symbol_map={"EURUSD": "EURUSD"}, token=token,
                       port=0, max_body_kb=512, max_bars=1000, history_check=False)
    server = httpd.make(cfg, {"EURUSD": config.symbol("EURUSD")}, tmp_path / "live", tmp_path / "state.json")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(sshrelay, "UPSTREAM_PORT", server.server_address[1])
    try:
        now = int(time.time())
        current_minute = now - now % 60
        offset = 7200
        first = current_minute - 300 * 60 + offset
        bars = [{"t": first + i * 60, "o": 1.1, "h": 1.1002, "l": 1.0998,
                 "c": 1.1001, "v": 10, "bf": 1} for i in range(300)]
        packet = {"proto": 1, "ea": "1.0", "source": {"server": "Broker-Demo01", "company": "Broker Ltd"},
                  "times": {"server": current_minute + offset, "gmt": current_minute,
                            "local": current_minute},
                  "sym": "EURUSD", "digits": 5, "point": 0.00001, "spread_now": 8,
                  "range": {"from": bars[0]["t"], "to": bars[-1]["t"]}, "bars": bars}
        body = json.dumps(packet, separators=(",", ":")).encode()
        assert len(body) < sshrelay.MAX_BODY
        wire = {"v": 1, "type": "bars", "phase": "request", "id": 1, "token": token,
                "body": base64.b64encode(body).decode("ascii")}
        response = sshrelay.dispatch_request(wire)
        assert response["status"] == 200 and json.loads(base64.b64decode(response["body"]))["ok"] is True
        source_id = "broker-demo01"
        assert server.receiver.state["sources"][source_id]["symbols"]["EURUSD"]["counts"]["backfill"] == 300
    finally:
        server.shutdown()
        server.server_close()
        server.receiver.close()
        thread.join(timeout=2)


def test_home_ssh_command_is_pinned_and_has_no_tcp_forwarding():
    from fx.shadow.hosts import Host

    host = Host("windows-mt4", "100.83.90.53", "mt4ssh", Path("/tmp/id"), Path("/tmp/known"),
                python=r"runtime\python.exe", remote_root=".fx-shadow-worker", host_key_alias="192.168.1.75")
    argv = sshrelay.build_ssh_command(host)
    assert "HostKeyAlias=192.168.1.75" in argv
    assert "-R" not in argv and "-L" not in argv and "-W" not in argv
    assert argv[-2] == host.destination
    assert argv[-1] == r"cd /d .fx-shadow-worker && runtime\python.exe -u http80_relay.py --market-protocol"


def test_local_receiver_uses_original_ea_token_and_loopback_only(monkeypatch):
    token = "correct-original-token"
    body = json.dumps(_hello(int(time.time())), separators=(",", ":")).encode()
    message = {"v": 1, "type": "hello", "phase": "request", "id": 1, "token": token,
               "body": base64.b64encode(body).decode("ascii")}
    observed = []

    class FakeResponse:
        status = 401
        def read(self, _limit):
            return b'{"ok":false,"error":"token"}'

    class FakeConnection:
        def __init__(self, host, port, timeout):
            observed.append((host, port, timeout, None))
        def request(self, method, path, *, body, headers):
            observed.append((method, path, body, headers.copy()))
        def getresponse(self):
            return FakeResponse()
        def close(self):
            pass

    monkeypatch.setattr(sshrelay.http.client, "HTTPConnection", FakeConnection)
    response = sshrelay.dispatch_request(message)
    assert response["status"] == 401
    assert observed[0][0:2] == ("127.0.0.1", 8790)
    assert observed[1][0:2] == ("POST", "/bridge/v1/hello")
    assert observed[1][3][protocol.TOKEN_HEADER] == token


@pytest.mark.parametrize("closed,lease_age", [(True, 0), (False, 1)])
def test_remote_loopback_port_is_released_on_eof_or_lease_expiry(closed, lease_age):
    module = _remote_module()

    class Channel:
        closed = threading.Event()
        last_lease = time.monotonic() - lease_age

    if closed:
        Channel.closed.set()

    result = []
    thread = threading.Thread(target=lambda: result.append(
        module.serve_loopback(Channel(), address=("127.0.0.1", 0), lease_timeout_s=0.1)), daemon=True)
    thread.start()
    thread.join(timeout=3)
    assert not thread.is_alive() and len(result) == 1
    with socket.socket() as client:
        client.settimeout(1)
        assert client.connect_ex(result[0]) != 0


def test_remote_reader_discards_a_late_response_id_and_tolerates_empty_wait(monkeypatch):
    module = _remote_module()
    channel = module.StdioChannel()
    channel.send = lambda _message: None
    channel.incoming.put({"v": 1, "type": "response", "phase": "response", "id": 1,
                          "status": 200, "body": ""})
    channel.incoming.put({"v": 1, "type": "response", "phase": "response", "id": 2,
                          "status": 200, "body": ""})
    assert channel.request("bars", None, b"{}", 2) == (200, b"")

    responses = iter([None, {"v": 1, "type": "response", "phase": "response", "id": 3,
                             "status": 200, "body": ""}])
    channel.receive = lambda _timeout: next(responses)
    assert channel.request("heartbeat", None, b"{}", 3) == (200, b"")


def test_run_once_reaps_an_ssh_child_that_ignores_stdin_close(tmp_path, monkeypatch):
    """12-06 外部審查：ssh 與中繼同一行程組，舊的 killpg(child.pid) 找不到組而靜默略過，ssh 殘留。"""
    import os
    import sys
    from types import SimpleNamespace
    pidfile = tmp_path / "child.pid"
    script = ("import json,os,signal,sys,time\n"
              f"open({str(pidfile)!r},'w').write(str(os.getpid()))\n"
              "sys.stdout.write(json.dumps({'v':%d,'type':'hello','phase':'handshake','protocol':%d})+'\\n')\n"
              "sys.stdout.flush()\n"
              "sys.stdin.readline()\n"
              "sys.stdout.write('[]\\n'); sys.stdout.flush()\n"          # 非 dict 幀 ⟹ 中繼 return 1
              "time.sleep(60)\n") % (sshrelay.VERSION, sshrelay.VERSION)
    host = SimpleNamespace(enabled=True, connect_timeout_s=1)
    monkeypatch.setattr(sshrelay, "load_hosts", lambda _s: {"windows-mt4": host})
    monkeypatch.setattr(sshrelay, "build_ssh_command", lambda _h: [sys.executable, "-c", script])
    assert sshrelay.run_once("windows-mt4") == 1
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_loopback_http_server_uses_exclusive_bind_on_windows(monkeypatch):
    import os
    from http.server import HTTPServer
    from types import SimpleNamespace

    module = _remote_module()
    assert module.LoopbackHTTPServer.allow_reuse_address is (os.name != "nt")

    calls = []

    class FakeSocket:
        def setsockopt(self, level, optname, value):
            calls.append((level, optname, value))

    monkeypatch.setattr(module, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(HTTPServer, "server_bind", lambda self: calls.append(("super_bind",)))
    fake = object.__new__(module.LoopbackHTTPServer)
    fake.socket = FakeSocket()
    module.LoopbackHTTPServer.server_bind(fake)
    expected_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
    assert calls == [(socket.SOL_SOCKET, expected_opt, 1), ("super_bind",)]


def test_relay_attaches_edge_host_only_for_v1_with_token_and_archives_by_workstation(tmp_path, monkeypatch):
    token = "market-relay-host-token-012345"
    cfg = BridgeConfig(bind="127.0.0.1", symbol_map={"EURUSD": "EURUSD"}, token=token,
                       port=0, max_body_kb=64, history_check=False)
    server = httpd.make(cfg, {"EURUSD": config.symbol("EURUSD")}, tmp_path / "live", tmp_path / "state.json")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(sshrelay, "UPSTREAM_PORT", server.server_address[1])
    try:
        now = int(time.time())
        hello = _hello(now)
        hello["source"]["server"] = "FXCM-USDDemo02"
        body = json.dumps(hello, separators=(",", ":")).encode()
        wire = {"v": 1, "type": "hello", "phase": "request", "id": 1, "token": token,
                "body": base64.b64encode(body).decode("ascii")}
        resp = sshrelay.dispatch_request(wire, edge_host="windows-mt4")
        assert resp["status"] == 200
        out = json.loads(base64.b64decode(resp["body"]))
        assert out["ok"] is True and out["source"] == "windows-mt4"
        assert set(server.receiver.state["sources"]) == {"windows-mt4"}
        assert server.receiver.state["sources"]["windows-mt4"]["server"] == "FXCM-USDDemo02"
        assert server.receiver.state["sources"]["windows-mt4"]["workstation"] == "windows-mt4"
    finally:
        server.shutdown()
        server.server_close()
        server.receiver.close()
        thread.join(timeout=2)

    # 驗證 header 條件：無令牌不附帶；v2 下單網關不附帶；v1 有令牌才附帶
    seen_headers = []

    class FakeResponse:
        status = 200

        def read(self, _limit):
            return b'{"ok":true}'

    class FakeConnection:
        def __init__(self, _host, _port, timeout):
            pass

        def request(self, _method, path, *, body, headers):
            seen_headers.append((path, headers.copy()))

        def getresponse(self):
            return FakeResponse()

        def close(self):
            pass

    monkeypatch.setattr(sshrelay.http.client, "HTTPConnection", FakeConnection)
    v1_body = json.dumps(_hello(int(time.time())), separators=(",", ":")).encode()
    for tok in (None, ""):
        wire = {"v": 1, "type": "hello", "phase": "request", "id": 1, "token": tok,
                "body": base64.b64encode(v1_body).decode("ascii")}
        assert sshrelay.dispatch_request(wire, edge_host="windows-mt4")["status"] == 200
    assert httpd.EDGE_HOST_HEADER not in seen_headers[0][1]
    assert httpd.EDGE_HOST_HEADER not in seen_headers[1][1]

    now_v2 = int(time.time())
    v2_body = json.dumps({
        "proto": 2, "ea": "1.0",
        "source": {"server": "FXCM-USDDemo02", "company": "FXCM"},
        "times": {"server": now_v2, "gmt": now_v2, "local": now_v2},
        "account": {"login": 12345, "trade_mode": "demo", "currency": "USD"},
        "boot": "boot12345678",
        "max": 1,
    }, separators=(",", ":")).encode()
    v2_wire = {"v": 1, "type": "v2_commands", "phase": "request", "id": 2, "token": "tok",
               "body": base64.b64encode(v2_body).decode("ascii")}
    assert sshrelay.dispatch_request(v2_wire, edge_host="windows-mt4")["status"] == 200
    assert seen_headers[2][0] == "/bridge/v2/commands"
    assert httpd.EDGE_HOST_HEADER not in seen_headers[2][1]


def test_run_once_forwards_host_id_as_edge_host(monkeypatch):
    import sys
    from types import SimpleNamespace

    seen = []
    script = ("import json,sys\n"
              "sys.stdout.write(json.dumps({'v':%d,'type':'hello','phase':'handshake','protocol':%d})+'\\n')\n"
              "sys.stdout.flush()\n"
              "sys.stdin.readline()\n"
              "sys.stdout.write(json.dumps({'v':%d,'type':'hello','phase':'request','id':1,'token':'t','body':''})+'\\n')\n"
              "sys.stdout.flush()\n"
              "sys.stdin.readline()\n"
              "sys.stdout.write('[]\\n')\n"
              "sys.stdout.flush()\n") % (sshrelay.VERSION, sshrelay.VERSION, sshrelay.VERSION)
    host = SimpleNamespace(id="windows-mt4", enabled=True, connect_timeout_s=1)
    monkeypatch.setattr(sshrelay, "load_hosts", lambda _s: {"windows-mt4": host})
    monkeypatch.setattr(sshrelay, "build_ssh_command", lambda _h: [sys.executable, "-c", script])
    monkeypatch.setattr(sshrelay, "dispatch_request",
                        lambda msg, *, max_bars=1000, edge_host=None: (
                            seen.append((msg["id"], edge_host))
                            or {"v": sshrelay.VERSION, "type": "response", "phase": "response",
                                "id": msg["id"], "status": 200, "body": ""}))
    assert sshrelay.run_once("windows-mt4") == 1
    assert seen == [(1, "windows-mt4")]

