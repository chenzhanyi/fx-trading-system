"""Pinned SSH stdio relay for the fixed MT4 bridge messages.

v1 market kinds (hello/bars/heartbeat) go to the market receiver on 127.0.0.1:8790, unchanged.
v2 order kinds (v2_commands/v2_results/v2_book, the order EA of live P3) go to the order gateway on
127.0.0.1:8791 (settings live_gateway.port); they are validated with fx.bridge.protocol_v2 first.
"""
from __future__ import annotations

import base64
import http.client
import json
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time

from ..data import config
from ..shadow.hosts import _remote_arg, load_hosts
from . import protocol, protocol_v2
from .httpd import EDGE_HOST_HEADER

VERSION = 1
MAX_BODY = 512 * 1024
MAX_WIRE = 768 * 1024
UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 8790
UPSTREAM_TIMEOUT_S = 8
LEASE_PERIOD_S = 5
PATHS = {"hello": "/bridge/v1/hello", "bars": "/bridge/v1/bars",
         "heartbeat": "/bridge/v1/heartbeat"}
V2_PATHS = {"v2_commands": "/bridge/v2/commands", "v2_results": "/bridge/v2/results",
            "v2_book": "/bridge/v2/book"}
GATEWAY_PORT = 8791
ALL_KINDS = {**PATHS, **V2_PATHS}


def _wire(message: dict) -> bytes:
    line = (json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(line) > MAX_WIRE:
        raise ValueError("relay protocol message too large")
    return line


def build_ssh_command(host) -> list[str]:
    """Build a pinned remote command; no forwarding flags or caller destination."""
    root = _remote_arg(host.home_path(host.remote_root).replace("/", "\\"))
    python = _remote_arg(host.python)
    remote = f"cd /d {root} && {python} -u http80_relay.py --market-protocol"
    base = host._base_command(batch=True)
    return [*base[:-1], "-o", "ServerAliveCountMax=2", host.destination, remote]


def _decode_request(message: dict, max_bars: int) -> tuple[int, str, str | None, bytes]:
    if set(message) != {"v", "type", "phase", "id", "token", "body"}:
        raise ValueError("unexpected relay request fields")
    kind = message.get("type")
    request_id = message.get("id")
    if (message.get("v") != VERSION or message.get("phase") != "request"
            or kind not in ALL_KINDS or type(request_id) is not int or request_id < 1):
        raise ValueError("invalid relay request envelope")
    token = message.get("token")
    if token is not None and (not isinstance(token, str) or len(token) > 512
                              or any(ord(ch) < 32 or ord(ch) == 127 for ch in token)):
        raise ValueError("invalid bridge token header")
    encoded = message.get("body")
    if not isinstance(encoded, str) or len(encoded) > (MAX_BODY * 4 // 3 + 8):
        raise ValueError("invalid relay request body")
    body = base64.b64decode(encoded, validate=True)
    if len(body) > MAX_BODY:
        raise ValueError("relay request body too large")
    obj = protocol.parse_json(body)
    if kind in V2_PATHS:
        protocol_v2.validate(V2_PATHS[kind].rsplit("/", 1)[1], obj)
    else:
        protocol.validate(kind, obj, max_bars=max_bars)
    return request_id, kind, token, body


def _post_local(kind: str, token: str | None, body: bytes, *, edge_host: str | None = None) -> tuple[int, bytes]:
    """Call only the fixed loopback bridge receiver, forwarding the original token."""
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers[protocol.TOKEN_HEADER] = token
    if edge_host and token and kind in PATHS:
        headers[EDGE_HOST_HEADER] = edge_host
    port = GATEWAY_PORT if kind in V2_PATHS else UPSTREAM_PORT
    connection = http.client.HTTPConnection(UPSTREAM_HOST, port, timeout=UPSTREAM_TIMEOUT_S)
    try:
        connection.request("POST", ALL_KINDS[kind], body=body, headers=headers)
        response = connection.getresponse()
        payload = response.read(MAX_BODY + 1)
        if len(payload) > MAX_BODY:
            return 502, b'{"ok":false,"error":"response_too_large"}'
        return int(response.status), payload
    except (OSError, http.client.HTTPException, TimeoutError):
        return 502, b'{"ok":false,"error":"receiver_unavailable"}'
    finally:
        connection.close()


def dispatch_request(message: dict, *, max_bars: int = 1000, edge_host: str | None = None) -> dict:
    """Validate one fixed market message and return a bounded wire response."""
    try:
        request_id, kind, token, body = _decode_request(message, max_bars)
    except (ValueError, protocol.ProtocolError) as exc:
        status = getattr(exc, "status", 400)
        payload = json.dumps({"ok": False, "error": str(getattr(exc, "reason", "invalid_market_message"))},
                             separators=(",", ":")).encode("utf-8")
        return {"v": VERSION, "type": "response", "phase": "response",
                "id": message.get("id") if type(message.get("id")) is int else 0,
                "status": status, "body": base64.b64encode(payload).decode("ascii")}
    status, payload = _post_local(kind, token, body, edge_host=edge_host)
    return {"v": VERSION, "type": "response", "phase": "response", "id": request_id,
            "status": status, "body": base64.b64encode(payload).decode("ascii")}


def _read_line(pipe, timeout: float) -> bytes | None:
    ready, _, _ = select.select([pipe], [], [], timeout)
    if not ready:
        return None
    line = pipe.readline(MAX_WIRE + 1)
    if not line:
        raise EOFError("worker SSH session closed")
    if len(line) > MAX_WIRE or not line.endswith(b"\n"):
        raise ValueError("invalid worker protocol frame")
    return line


def _send(pipe, lock, message):
    line = _wire(message)
    with lock:
        pipe.write(line)
        pipe.flush()


def _record_market_heartbeat(host_id, message):
    """只記錄本機已受理的 v1 心跳。以轉接端的工作站及實例為鍵，換帳戶覆蓋舊狀態。"""
    from ..edge.outbox import atomic_write_json, iso
    from .livestore import source_id

    obj = protocol.parse_json(base64.b64decode(message["body"], validate=True))
    src = obj["source"]
    terminal = src.get("instance") or ""
    path = config.ROOT / ".cache" / "bridge" / "devices" / host_id / "heartbeat.json"
    if path.parent.is_symlink() or path.is_symlink():
        return
    data = {"host": host_id, "terminals": {}}
    if path.is_file():
        previous = json.loads(path.read_text())
        if previous.get("host") == host_id and isinstance(previous.get("terminals"), dict):
            data["terminals"] = previous["terminals"]
    data["terminals"][terminal] = {"source": source_id(src["server"], terminal),
                                   "at": iso(time.time()), "connected": obj["connected"]}
    atomic_write_json(path, data)


def run_once(host_id: str = "windows-mt4") -> int:
    if host_id != "windows-mt4":
        raise ValueError("only the configured home market worker is supported")
    host = load_hosts(config.settings()).get(host_id)
    if host is None or not host.enabled:
        raise RuntimeError("home market worker is unavailable")
    argv = build_ssh_command(host)
    # The relay command is itself the session leader under service_runner. Keep
    # ssh in its process group so either managed shutdown can reap the tree.
    child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=None, bufsize=0, start_new_session=False)
    stopping = threading.Event()
    lease_error = threading.Event()
    write_lock = threading.Lock()

    def stop_child(_signum=None, _frame=None):
        stopping.set()
        if child.poll() is None:
            try:
                child.terminate()                 # 只停 ssh；本行程收到信號後由 finally 收尾（12-06 外部審查）
            except ProcessLookupError:
                pass

    old_term = signal.signal(signal.SIGTERM, stop_child)
    old_int = signal.signal(signal.SIGINT, stop_child)
    try:
        raw = _read_line(child.stdout, max(30, host.connect_timeout_s + 20))
        if raw is None:
            raise TimeoutError("market protocol handshake timed out")
        hello = json.loads(raw)
        if hello != {"v": VERSION, "type": "hello", "phase": "handshake", "protocol": VERSION}:
            raise RuntimeError("worker market protocol handshake failed")
        _send(child.stdin, write_lock,
              {"v": VERSION, "type": "hello", "phase": "ready", "protocol": VERSION})

        def lease_loop():
            while not stopping.wait(LEASE_PERIOD_S):
                try:
                    _send(child.stdin, write_lock,
                          {"v": VERSION, "type": "heartbeat", "phase": "lease", "at": int(time.time())})
                except (OSError, ValueError):
                    lease_error.set()
                    return

        lease = threading.Thread(target=lease_loop, name="market-relay-lease", daemon=True)
        lease.start()
        settings = config.settings()
        max_bars = int((settings.get("bridge") or {}).get("max_bars", 1000))
        global GATEWAY_PORT
        GATEWAY_PORT = int((settings.get("live_gateway") or {}).get("port", GATEWAY_PORT))
        while not stopping.is_set() and not lease_error.is_set():
            if child.poll() is not None:
                return child.returncode or 1
            raw = _read_line(child.stdout, 0.5)
            if raw is None:
                continue
            try:
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("invalid worker message")
                kind = message.get("type")
                if kind not in ALL_KINDS:
                    raise ValueError("unsupported market message")
                reply = dispatch_request(message, max_bars=max_bars, edge_host=getattr(host, "id", None) or host_id)
                _send(child.stdin, write_lock, reply)
                if kind == "heartbeat" and reply["status"] == 200:
                    try:
                        _record_market_heartbeat(host_id, message)
                    except Exception:  # 顯示用心跳不可干擾轉送，也不記錄封包內容。
                        pass
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                sys.stderr.write(f"market relay rejected worker frame: {type(exc).__name__}\n")
                return 1
        return 0 if stopping.is_set() else 1
    finally:
        stopping.set()
        try:
            child.stdin.close()
        except OSError:
            pass
        if child.poll() is None:
            # ssh 與本行程同一行程組，child.pid 不是組號：killpg(child.pid) 找不到組而靜默略過，ssh 會殘留
            try:
                child.terminate()
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                child.wait(timeout=2)
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host_id", choices=("windows-mt4",))
    args = parser.parse_args(argv)
    try:
        return run_once(args.host_id)
    except (OSError, EOFError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"market relay session ended: {type(exc).__name__}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
