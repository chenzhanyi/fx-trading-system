"""Forward MT4's Windows loopback HTTP connection to the Mac receiver."""
from __future__ import annotations

import socket
import signal
import os
import sys
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Event, Thread
import time


def copy_stream(source, destination):
    try:
        while data := source.recv(65536):
            destination.sendall(data)
    except OSError:
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class Relay(BaseRequestHandler):
    def handle(self):
        try:
            with socket.create_connection(self.server.upstream, timeout=8) as upstream:
                self.request.settimeout(20)
                reader = Thread(target=copy_stream, args=(self.request, upstream), daemon=True)
                reader.start()
                copy_stream(upstream, self.request)
        except OSError:
            return


def _heartbeat_reader(last_heartbeat, eof):
    """Update last receipt from the SSH session stdin; EOF requests shutdown."""
    pending = b""
    try:
        fd = sys.stdin.fileno()
        while True:
            chunk = os.read(fd, 1024)
            if not chunk:
                break
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if line.rstrip(b"\r") == b"PING":
                    last_heartbeat[0] = time.monotonic()
    except (OSError, ValueError):
        # Missing or closed SSH stdin is equivalent to lease loss.
        pass
    finally:
        eof.set()


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    parser.add_argument("--managed-stdin", action="store_true",
                        help="use SSH stdin heartbeats and exit when the session closes")
    parser.add_argument("--listen-port", type=int, default=80, help=argparse.SUPPRESS)
    parser.add_argument("--heartbeat-timeout-s", type=float, default=20, help=argparse.SUPPRESS)
    args = parser.parse_args()
    last_heartbeat = [time.monotonic()]
    eof = Event()
    if args.managed_stdin:
        Thread(target=_heartbeat_reader, args=(last_heartbeat, eof), daemon=True).start()
    running = [True]
    signal.signal(signal.SIGTERM, lambda *_: running.__setitem__(0, False))
    signal.signal(signal.SIGINT, lambda *_: running.__setitem__(0, False))
    with ThreadingTCPServer(("127.0.0.1", args.listen_port), Relay) as server:
        server.daemon_threads = True
        server.block_on_close = False
        server.timeout = 0.5
        server.upstream = (args.host, args.port)
        print(f"MT4 relay listening on 127.0.0.1:{args.listen_port}", flush=True)
        while running[0]:
            if args.managed_stdin and (eof.is_set() or time.monotonic() - last_heartbeat[0] > args.heartbeat_timeout_s):
                break
            server.handle_request()


if __name__ == "__main__":
    main()
