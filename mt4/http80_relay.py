"""Loopback-only MT4 market relay using a fixed SSH stdio message protocol.

This Windows helper accepts only the fixed FX bridge POST paths on 127.0.0.1:80:
the three v1 market paths (read-only EA) and the three v2 order paths (order EA, live P3).
Requests cross the already-authenticated SSH session as bounded JSON messages;
the Mac endpoint maps them to its fixed 127.0.0.1:8790 receiver.  It is not a
general TCP, HTTP proxy, or configurable destination forwarder.
"""
from __future__ import annotations

import base64
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import queue
import socket
import sys
import threading
import time

VERSION = 1
MAX_BODY = 512 * 1024
MAX_WIRE = 768 * 1024
MAX_TOKEN = 512
LEASE_TIMEOUT_S = 20
HTTP_TIMEOUT_S = 15
PATH_KIND = {
    "/bridge/v1/hello": "hello",
    "/bridge/v1/bars": "bars",
    "/bridge/v1/heartbeat": "heartbeat",
    "/bridge/v2/commands": "v2_commands",
    "/bridge/v2/results": "v2_results",
    "/bridge/v2/book": "v2_book",
}
MAX_HEADER_LINE = 8192
MAX_HEADER_TOTAL = 32 * 1024


def _wire_write(stream, lock, message):
    data = (json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > MAX_WIRE:
        raise ValueError("wire_message_too_large")
    with lock:
        stream.write(data)
        stream.flush()


class StdioChannel:
    """Single-reader binary channel with request-id response matching."""

    def __init__(self):
        self.incoming = queue.Queue()
        self.write_lock = threading.Lock()
        self.last_lease = time.monotonic()
        self.closed = threading.Event()
        self.reader = threading.Thread(target=self._read, name="market-stdio-reader", daemon=True)
        self._eof = object()

    def start(self):
        self.reader.start()

    def _read(self):
        try:
            while True:
                line = sys.stdin.buffer.readline(MAX_WIRE + 1)
                if not line:
                    break
                if len(line) > MAX_WIRE or not line.endswith(b"\n"):
                    self.incoming.put(ValueError("wire_line_too_large"))
                    break
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.incoming.put(ValueError("invalid_wire_json"))
                    break
                if (isinstance(message, dict) and message.get("v") == VERSION
                        and message.get("type") == "heartbeat" and message.get("phase") == "lease"):
                    self.last_lease = time.monotonic()
                    continue
                self.incoming.put(message)
        except (OSError, ValueError) as exc:
            self.incoming.put(exc)
        finally:
            self.closed.set()
            self.incoming.put(self._eof)

    def send(self, message):
        _wire_write(sys.stdout.buffer, self.write_lock, message)

    def receive(self, timeout):
        try:
            message = self.incoming.get(timeout=timeout)
        except queue.Empty:
            return None
        if message is self._eof:
            raise EOFError("market_channel_closed")
        if isinstance(message, Exception):
            raise message
        if not isinstance(message, dict):
            raise ValueError("invalid_wire_message")
        return message

    def request(self, kind, token, body, request_id):
        self.send({"v": VERSION, "type": kind, "phase": "request", "id": request_id,
                   "token": token, "body": base64.b64encode(body).decode("ascii")})
        deadline = time.monotonic() + HTTP_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("market_response_timeout")
            reply = self.receive(remaining)
            if reply is None:
                continue
            if (reply.get("v") != VERSION or reply.get("type") != "response"
                    or reply.get("phase") != "response"):
                raise ValueError("unexpected_market_response")
            if type(reply.get("id")) is int and reply["id"] < request_id:
                continue
            if reply.get("id") != request_id:
                raise ValueError("unexpected_market_response_id")
            status = reply.get("status")
            encoded = reply.get("body")
            if type(status) is not int or not 100 <= status <= 599 or not isinstance(encoded, str):
                raise ValueError("invalid_market_response")
            response = base64.b64decode(encoded, validate=True)
            if len(response) > MAX_BODY:
                raise ValueError("market_response_too_large")
            return status, response


class BoundedHeaderReader:
    """Cap request line and aggregate headers without changing process globals."""

    def __init__(self, stream):
        self.stream = stream
        self.total = 0

    def readline(self, size=-1):
        available = MAX_HEADER_TOTAL - self.total
        if available <= 0:
            raise http.client.LineTooLong("request headers too large")
        limit = MAX_HEADER_LINE + 1 if size < 0 else min(size, MAX_HEADER_LINE + 1)
        limit = min(limit, available + 1)
        line = self.stream.readline(limit)
        self.total += len(line)
        if len(line) > MAX_HEADER_LINE or self.total > MAX_HEADER_TOTAL:
            raise http.client.LineTooLong("request header line too large")
        return line


class LoopbackHTTPServer(HTTPServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        super().server_bind()

    def __init__(self, channel, address=("127.0.0.1", 80)):
        self.channel = channel
        self.request_id = 0
        super().__init__(address, RelayHandler)
        self.timeout = 1


class RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(HTTP_TIMEOUT_S)
        super().setup()
        self._stream_rfile = self.rfile
        self.rfile = BoundedHeaderReader(self._stream_rfile)

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            self.rfile = self._stream_rfile

    def log_message(self, _format, *_args):
        # Do not print EA request headers, body, or shared token.
        return

    def _reply(self, status, body):
        body = body[:MAX_BODY]
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass
        self.close_connection = True

    def do_POST(self):
        kind = PATH_KIND.get(self.path)
        if kind is None:
            self._reply(404, b'{"ok":false,"error":"not_found"}')
            return
        lengths = self.headers.get_all("Content-Length", [])
        content_types = self.headers.get_all("Content-Type", [])
        encodings = self.headers.get_all("Transfer-Encoding", [])
        tokens = self.headers.get_all("X-FX-Bridge-Token", [])
        if len(lengths) != 1 or len(content_types) != 1 or encodings or len(tokens) > 1:
            self._reply(400, b'{"ok":false,"error":"invalid_headers"}')
            return
        if content_types[0].split(";", 1)[0].strip().lower() != "application/json":
            self._reply(415, b'{"ok":false,"error":"content_type_required"}')
            return
        try:
            size = int(lengths[0])
        except ValueError:
            size = -1
        if size < 0:
            self._reply(400, b'{"ok":false,"error":"invalid_content_length"}')
            return
        if size > MAX_BODY:
            self._reply(413, b'{"ok":false,"error":"body_too_large"}')
            return
        try:
            body = self.rfile.read(size)
        except (OSError, socket.timeout):
            self._reply(400, b'{"ok":false,"error":"body_read_failed"}')
            return
        if len(body) != size:
            self._reply(400, b'{"ok":false,"error":"incomplete_body"}')
            return
        token = tokens[0] if tokens else None
        if token is not None and (len(token) > MAX_TOKEN or any(ord(ch) < 32 or ord(ch) == 127 for ch in token)):
            self._reply(400, b'{"ok":false,"error":"invalid_token_header"}')
            return
        try:
            self.server.request_id += 1
            status, response = self.server.channel.request(kind, token, body, self.server.request_id)
            self._reply(status, response)
        except (EOFError, OSError, ValueError, TimeoutError):
            self._reply(502, b'{"ok":false,"error":"market_relay_unavailable"}')

    def do_GET(self):
        self._reply(405, b'{"ok":false,"error":"method_not_allowed"}')

    def do_PUT(self):
        self._reply(405, b'{"ok":false,"error":"method_not_allowed"}')

    def do_DELETE(self):
        self._reply(405, b'{"ok":false,"error":"method_not_allowed"}')


def serve_loopback(channel, *, address=("127.0.0.1", 80), lease_timeout_s=LEASE_TIMEOUT_S):
    server = LoopbackHTTPServer(channel, address=address)
    stop = threading.Event()

    def watchdog():
        while not stop.wait(0.5):
            if channel.closed.is_set() or time.monotonic() - channel.last_lease > lease_timeout_s:
                server.shutdown()
                return

    watch = threading.Thread(target=watchdog, name="market-relay-lease", daemon=True)
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                               name="market-loopback-http", daemon=True)
    watch.start()
    serving.start()
    try:
        while serving.is_alive():
            serving.join(0.5)
        return server.server_address
    finally:
        stop.set()
        server.server_close()
        serving.join(timeout=2)


def run():
    channel = StdioChannel()
    channel.start()
    channel.send({"v": VERSION, "type": "hello", "phase": "handshake", "protocol": VERSION})
    ready = channel.receive(30)
    if ready is None or ready != {"v": VERSION, "type": "hello", "phase": "ready", "protocol": VERSION}:
        raise RuntimeError("market_protocol_handshake_failed")
    channel.last_lease = time.monotonic()
    serve_loopback(channel)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market-protocol", action="store_true")
    args = parser.parse_args(argv)
    if not args.market_protocol:
        parser.error("only --market-protocol is supported")
    try:
        run()
    except (EOFError, OSError, RuntimeError, ValueError, TimeoutError) as exc:
        print(f"market relay stopped: {type(exc).__name__}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
