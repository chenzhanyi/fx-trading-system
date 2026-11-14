#!/usr/bin/env python3
"""Restart a single managed relay command after transient SSH failures."""
from __future__ import annotations
import os
import signal
import subprocess
import sys
import time

child = None
stopping = False
heartbeat_stdin = False

def stop(_signum, _frame):
    global stopping
    stopping = True
    if child is not None and child.poll() is None:
        if heartbeat_stdin and child.stdin is not None:
            try:
                child.stdin.close()
            except OSError:
                pass
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            else:
                return
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try: os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            child.wait()

def main():
    global child, heartbeat_stdin
    args = sys.argv[1:]
    if args and args[0] == "--heartbeat-stdin":
        heartbeat_stdin = True
        args = args[1:]
    if args and args[0] == "--": args = args[1:]
    if not args: return 2
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        try:
            child = subprocess.Popen(args, stdin=subprocess.PIPE if heartbeat_stdin else None,
                                     start_new_session=True)
            next_heartbeat = time.monotonic()
            while not stopping and child.poll() is None:
                if heartbeat_stdin and time.monotonic() >= next_heartbeat:
                    try:
                        child.stdin.write(b"PING\n")
                        child.stdin.flush()
                    except (BrokenPipeError, OSError):
                        pass
                    next_heartbeat = time.monotonic() + 5
                time.sleep(.25)
            if stopping: stop(signal.SIGTERM, None)
        except OSError as exc:
            print(f"relay 啟動失敗：{exc}", file=sys.stderr, flush=True)
        if not stopping:
            time.sleep(10)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
