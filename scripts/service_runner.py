#!/usr/bin/env python3
"""Restart a single managed relay command after transient SSH failures."""
from __future__ import annotations
import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time

# Isolated interpreter mode intentionally ignores PYTHONPATH; add only this
# checkout's trusted source tree for the managed relay configuration helper.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

child = None
stopping = False
heartbeat_stdin = False


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try: os.unlink(tmp)
        except FileNotFoundError: pass


def _office_command_matches(command, wait_host, wait_port, relay_config=None, record_path=None):
    """Independently compare all SSH argv and bridge wait settings to config."""
    return _office_canonical_command(command, wait_host, wait_port, relay_config, record_path) is not None


def _office_canonical_command(command, wait_host, wait_port, relay_config=None, record_path=None):
    if relay_config is None:
        from fx.operations.office_relay import office_relay_config
        relay_config = office_relay_config()
    from fx.operations.office_relay import canonical_office_argv, resolve_office_relay_config
    relay_config = resolve_office_relay_config(relay_config, record_path)
    if wait_port != relay_config.bridge_port or wait_host != relay_config.wait_host:
        return None
    return canonical_office_argv(command, relay_config)


def managed_main(argv):
    if argv == ["--managed", "--print-office-relay-config"]:
        try:
            from fx.operations.office_relay import office_relay_config, resolve_office_relay_config
            config = resolve_office_relay_config(office_relay_config())
            print(json.dumps(config.as_json_dict(), sort_keys=True))
            return 0
        except Exception as exc:
            print(f"Office relay 設定無法核實：{exc}；請使用系統管理工具重新安裝 Office relay", file=sys.stderr)
            return 78
    parser = argparse.ArgumentParser()
    parser.add_argument("--managed", action="store_true")
    parser.add_argument("--service", required=True)
    parser.add_argument("--lock-file", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--wait-host", default="127.0.0.1")
    parser.add_argument("--wait-port", type=int, default=0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        print("service_runner: 缺少服務命令", file=sys.stderr)
        return 64
    if args.service == "relay-office":
        try:
            canonical_command = _office_canonical_command(command, args.wait_host, args.wait_port)
        except Exception as exc:
            print(f"service_runner: Office relay 設定無法核實：{exc}；請使用系統管理工具重新安裝 Office relay", file=sys.stderr)
            return 78
        if canonical_command is None:
            print("service_runner: relay-office argv 或 bridge wait 設定不符合可信設定；請使用系統管理工具重新安裝 Office relay", file=sys.stderr)
            return 78
        command = canonical_command
    lock_path, state_path = Path(args.lock_file), Path(args.state_file)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = lock_path.open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # launchd must retry after a stale owner releases the lock. A successful
        # exit would make KeepAlive/SuccessfulExit stop scheduling the service.
        # Do not inspect, signal, or overwrite the current owner's receipt.
        lock.close()
        return 75  # EX_TEMPFAIL
    owner = os.getppid()
    servicehost_pid = os.environ.get("FX_SERVICEHOST_PID")
    instance_id = os.environ.get("FX_SERVICEHOST_INSTANCE_ID")

    def owner_fields():
        return {"supervisor_pid": os.getpid(), "servicehost_pid": servicehost_pid,
                "servicehost_instance_id": instance_id}

    child = None
    stopping = False
    last_success = None
    last_error = None
    def request_stop(_sig, _frame):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    started = time.time()
    _atomic_json(state_path, {"service": args.service, "state": "starting", "pid": os.getpid(),
                              **owner_fields(),
                              "parent_pid": owner, "started_at": started, "last_success_utc": last_success,
                              "error_summary": last_error})
    try:
        while not stopping and os.getppid() == owner:
            if args.wait_port and not _wait_for_port(args.wait_host, args.wait_port, owner, lambda: stopping):
                last_error = f"bridge port {args.wait_port} was not ready before startup deadline"
                _atomic_json(state_path, {"service": args.service, "state": "waiting_dependency", "pid": os.getpid(),
                                          "parent_pid": owner, "started_at": started,
                                          "last_success_utc": last_success, "error_summary": last_error})
                return 75
            try:
                child_env = os.environ.copy()
                child_env.update({"FX_MANAGER_SERVICE": args.service,
                                  "FX_MANAGER_LOCK_FILE": str(lock_path.resolve()),
                                  "FX_MANAGER_STATE_FILE": str(state_path.resolve())})
                child = subprocess.Popen(command, start_new_session=True, env=child_env)
                _atomic_json(state_path, {"service": args.service, "state": "running", "pid": os.getpid(),
                                          **owner_fields(),
                                          "child_pid": child.pid, "parent_pid": owner, "started_at": started,
                                          "last_success_utc": None, "error_summary": None})
                while child.poll() is None and not stopping and os.getppid() == owner:
                    time.sleep(.2)
                if stopping or os.getppid() != owner:
                    _stop_group(child, args.service)
                    break
                code = child.wait()
                if code == 0:
                    last_success = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    last_error = None
                else:
                    last_error = f"exit {code}"
                _atomic_json(state_path, {"service": args.service, "state": "restarting", "pid": os.getpid(),
                                          **owner_fields(),
                                          "parent_pid": owner, "started_at": started,
                                          "last_success_utc": last_success, "error_summary": last_error})
            except OSError as exc:
                last_error = str(exc)[:300]
                _atomic_json(state_path, {"service": args.service, "state": "restarting", "pid": os.getpid(),
                                          **owner_fields(),
                                          "parent_pid": owner, "started_at": started,
                                          "last_success_utc": last_success, "error_summary": last_error})
            for _ in range(50):
                if stopping or os.getppid() != owner: break
                time.sleep(.2)
    finally:
        if child is not None and child.poll() is None:
            _stop_group(child, args.service)
        _atomic_json(state_path, {"service": args.service, "state": "stopped", "pid": None,
                                  **owner_fields(),
                                  "parent_pid": owner, "stopped_at": time.time(),
                                  "last_success_utc": last_success, "error_summary": last_error})
        lock.close()
    return 0


def _stop_group(process, service):
    if process.poll() is not None:
        return
    try: os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError: pass
    # 生成程序另有供應方子程序要收回，之前需等收件操作結束；在 launchd 的 40 秒時限內收尾。
    grace_seconds = 30 if service in ("genflow", "research") else 8
    try: process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        try: os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        process.wait()


def _wait_for_port(host, port, owner, stopping, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stopping() and os.getppid() == owner:
        try:
            with socket.create_connection((str(host), int(port)), timeout=.3):
                return True
        except OSError:
            time.sleep(.25)
    return False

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
    if args and args[0] == "--managed":
        return managed_main(args)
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
