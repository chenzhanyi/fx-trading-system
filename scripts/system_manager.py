#!/usr/bin/env python3
"""Per-user launchd manager for this checkout's FX services."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fx.data import config  # noqa: E402

IDS = ("console", "bridge", "shadow", "relay-demo", "relay-office")
START_ORDER = ("bridge", "relay-demo", "relay-office", "shadow", "console")
STOP_ORDER = ("console", "shadow", "relay-demo", "relay-office", "bridge")
TIMEOUT = 18


def manager_dir(root=ROOT):
    return Path(root).resolve() / ".cache" / "service-manager"


def label_for(service, root=ROOT):
    digest = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:12]
    return f"com.fxsystem.{digest}.{service.replace('-', '_')}"


def _bridge_bind(settings=None):
    """配置地址還在本機就用它，否則用當前默認路由地址。解析失敗時保留配置原值。"""
    if settings is None:
        settings = config.settings()
    raw = str((settings.get("bridge") or {}).get("bind", "127.0.0.1"))
    try:
        from fx.bridge.bindaddr import resolve_bind
        from fx.bridge.httpd import ConfigError
        ip, _note = resolve_bind(raw)
        return ip
    except (ConfigError, OSError, ValueError):
        return raw


def _relay_commands(settings):
    from fx.shadow.hosts import load_hosts
    hosts = load_hosts(settings)
    bridge = settings.get("bridge", {})
    bind, port = _bridge_bind(settings), int(bridge.get("port", 8790))
    result = {}
    demo = hosts.get("windows-mt4")
    if demo and demo.enabled:
        base = demo._base_command(batch=True)
        remote_root = demo.home_path(demo.remote_root).replace("/", "\\")
        remote = f"cd /d {remote_root} && {demo.python} -u http80_relay.py {bind} {port} --managed-stdin"
        argv = base[:-1] + ["-o", "ServerAliveCountMax=2", demo.destination, remote]
        result["relay-demo"] = [sys.executable, str(ROOT / "scripts" / "service_runner.py"), "--heartbeat-stdin", "--", *argv]
    office = hosts.get("windows-office")
    if office and office.enabled:
        base = _ssh_without_clear_all_forwardings(office._base_command(batch=True))
        # 轉接進程在 Mac 上，目標用回環。連本機局域網 IP 會被系統網絡隱私卡住，Windows 側只看到端口接通但沒有回應。
        argv = base[:-1] + ["-N", "-R", f"127.0.0.1:80:127.0.0.1:{port}", "-o", "ExitOnForwardFailure=yes",
                             "-o", "ServerAliveCountMax=2", office.destination]
        result["relay-office"] = [sys.executable, str(ROOT / "scripts" / "service_runner.py"), "--", *argv]
    return result


def _ssh_without_clear_all_forwardings(argv):
    """Drop only the option pair that otherwise disables the managed -R tunnel."""
    clean = []
    i = 0
    while i < len(argv):
        if argv[i] == "-o" and i + 1 < len(argv) and argv[i + 1] == "ClearAllForwardings=yes":
            i += 2
            continue
        clean.append(argv[i])
        i += 1
    return clean


def service_specs(root=ROOT):
    root = Path(root).resolve()
    python = root / ".venv" / "bin" / "python"
    settings = config.settings()
    specs = {
        "console": ("分析控制台", [str(python), "-u", "-m", "fx", "serve"], 8801),
        "bridge": ("MT4 橋接接收端", [str(python), "-u", "-m", "fx", "bridge"], int(settings.get("bridge", {}).get("port", 8790))),
        "shadow": ("影子賬本", [str(python), "-u", "-m", "fx", "shadow", "run"], None),
    }
    specs.update({k: ("Demo SSH 行情轉接" if k == "relay-demo" else "Office SSH 轉接", v, None)
                  for k, v in _relay_commands(settings).items()})
    return {k: specs[k] for k in IDS if k in specs}


def _launchctl(*args, timeout=5):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=timeout)


def _launch_domain():
    return f"gui/{os.getuid()}"


def _pid(service, root=ROOT):
    r = _launchctl("print", _launch_domain() + "/" + label_for(service, root))
    if r.returncode:
        return None
    match = re.search(r"\bpid\s*=\s*(\d+)", r.stdout)
    return int(match.group(1)) if match else None


def _loaded(service, root=ROOT):
    return _launchctl("print", _launch_domain() + "/" + label_for(service, root)).returncode == 0


def _health(port, service):
    if not port:
        return True, "進程存活"
    try:
        bind = _bridge_bind() if service == "bridge" else "127.0.0.1"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status" if service == "console" else f"http://{bind}:{port}/", timeout=0.7) as response:
            if service == "bridge":
                return False, "端口已回應但不是本系統橋接接收端"
            return response.status == 200, "HTTP 就緒" if response.status == 200 else f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        if service == "bridge" and exc.code == 404:
            return True, "HTTP 接收端就緒（根路徑 404 合法）"
        return False, f"HTTP {exc.code}"
    except Exception:
        return False, "健康端點未就緒"


def _describe(service, specs, root=ROOT):
    name, _, port = specs.get(service, (service, [], None))
    pid = _pid(service, root)
    if pid:
        if service.startswith("relay-"):
            return {"id": service, "name": name, "state": "running", "detail": "轉接監控運行中；遠端尚未確認", "pid": pid}
        ready, detail = _health(port, service)
        return {"id": service, "name": name, "state": "ready" if ready else "starting", "detail": detail, "pid": pid}
    # Detect occupied service ports, but never claim or stop the process.
    if port:
        try:
            bind = _bridge_bind() if service == "bridge" else "127.0.0.1"
            with socket.create_connection((bind, port), timeout=.2):
                return {"id": service, "name": name, "state": "unmanaged", "detail": "端口被非本管理器程序佔用", "pid": None}
        except OSError:
            pass
    if service == "shadow":
        lockpath = Path(root) / "data" / "shadow" / ".runner.lock"
        try:
            with lockpath.open("rb") as lock:
                try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return {"id": service, "name": name, "state": "unmanaged", "detail": "影子賬本已有未受管理的運行程序", "pid": None}
        except OSError:
            pass
    return {"id": service, "name": name, "state": "stopped", "detail": "未運行", "pid": None}


def _write_plist(service, spec, root=ROOT):
    name, command, _ = spec
    directory = manager_dir(root); directory.mkdir(parents=True, exist_ok=True)
    (directory / "logs").mkdir(exist_ok=True)
    path = directory / f"{service}.plist"
    launcher = _service_launcher()
    if not launcher.is_file():
        raise RuntimeError("局域網服務需要已安裝的外匯系統管理 App；請先 build/install，無法以 Python CLI 直接啟動")
    home = Path.home()
    path_value = ":".join((str(home / ".npm-global/bin"),
                            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS",
                            "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"))
    payload = {"Label": label_for(service, root), "ProgramArguments": [str(launcher), "--run-service", service, *command], "WorkingDirectory": str(Path(root).resolve()),
               "AssociatedBundleIdentifiers": ["local.fxmanager"],
               "EnvironmentVariables": {"PATH": path_value, "HOME": str(home), "USER": __import__("pwd").getpwuid(os.getuid()).pw_name},
               "RunAtLoad": True, "KeepAlive": False, "ExitTimeOut": 40,
               "StandardOutPath": str(directory / "logs" / f"{service}.out.log"),
               "StandardErrorPath": str(directory / "logs" / f"{service}.err.log")}
    path.write_bytes(plistlib.dumps(payload))
    return path


def _service_launcher():
    return Path.home() / "Applications" / "外匯系統管理.app" / "Contents" / "MacOS" / "SystemManager"


def _start_one(service, specs, root=ROOT):
    state = _describe(service, specs, root)
    if state["pid"] and state["state"] == "ready": return True, "已在運行並就緒"
    if state["pid"] and state["state"] == "running": return True, "轉接監控運行中；遠端尚未確認"
    if state["pid"] and state["state"] == "starting":
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            state = _describe(service, specs, root)
            if state["state"] == "ready": return True, "已在運行並就緒"
            if not state["pid"]: break
            time.sleep(.25)
        if state["pid"]: return False, "既有服務健康檢查逾時"
    if state["state"] == "unmanaged":
        return False, state["detail"]
    path = _write_plist(service, specs[service], root)
    if _loaded(service, root):
        _launchctl("bootout", _launch_domain() + "/" + label_for(service, root))
    r = _launchctl("bootstrap", _launch_domain(), str(path))
    if r.returncode and "already bootstrapped" not in r.stderr.lower():
        return False, (r.stderr or r.stdout).strip() or "launchd 啟動失敗"
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        state = _describe(service, specs, root)
        if state["pid"] and state["state"] in ("ready", "running"):
            return True, "SSH 進程已啟動；遠端行情可用性待確認" if state["state"] == "running" else "已啟動並就緒"
        if state["state"] == "unmanaged":
            return False, state["detail"]
        time.sleep(.25)
    return False, "啟動逾時；請查看服務日誌"


def _stop_one(service, specs, root=ROOT):
    pid = _pid(service, root)
    loaded = _loaded(service, root)
    if not loaded and not pid:
        if _describe(service, specs, root)["state"] == "unmanaged":
            return False, "存在未受管理的同服務程序，未停止"
        return True, "已停止"
    r = _launchctl("bootout", _launch_domain() + "/" + label_for(service, root), timeout=45)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        current = _pid(service, root)
        if not _loaded(service, root) and (not pid or current != pid):
            if not pid or not _pid_alive(pid): return True, "已停止"
        time.sleep(.2)
    return False, (r.stderr or "停止逾時；服務仍在運行").strip()


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _deps():
    checks = []
    try:
        with socket.create_connection(("127.0.0.1", 9090), timeout=.3):
            state, detail = "available", "UU 本機端口 9090 可連線；Windows 映射需另行確認"
    except OSError:
        state, detail = "unavailable", "UU 需在 Mac 9090 映射至 Windows MT4 SSH 端口；本管理器不控制 UU/Windows"
    checks.append({"id": "uu-9090", "name": "UU Windows SSH 映射", "state": state, "detail": detail})
    return checks


def _remote_pending(root):
    path = Path(root) / ".cache" / "service-manager" / "remote-cancel-uncertain.json"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        return body.get("pending") or []
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError):
        return [{"reason": "取消確認紀錄無法讀取"}]


def manage(action, target="all", root=ROOT):
    root = Path(root).resolve(); specs = service_specs(root)
    selected = list(specs) if target == "all" else ([target] if target in specs else [])
    if not selected:
        raise ValueError(f"未知服務：{target}")
    lockdir = manager_dir(root)
    if action != "status": lockdir.mkdir(parents=True, exist_ok=True)
    lockpath = lockdir / "manager.lock"
    lock = lockpath.open("rb" if action == "status" else "a") if lockpath.exists() or action != "status" else None
    if action == "status":
        if lock: lock.close()
        return _status_result(selected, specs, root)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if action != "status" else 0))
    except BlockingIOError:
        lock.close()
        services = _action_services(specs, root)
        return {"ok": False, "message": "管理器正執行另一項操作", "overall": _overall(services), "services": services,
                "busy": {"action": action, "services": selected, "state": "running"}, "dependencies": _deps()}
    try:
        ok, message = True, "狀態已更新" if action == "status" else "操作完成"
        busy = {"action": action, "services": selected, "state": "idle" if action == "status" else "running"}
        if action in ("start", "restart"):
            pending = _remote_pending(root)
            if pending and (target == "all" or "console" in selected):
                ok, message = False, "遠端取消未確認，先確認工作站"
                services = _action_services(specs, root)
                dependencies = _deps() + [{"id": "remote-cancel", "name": "遠端工作取消確認", "state": "uncertain",
                                             "detail": f"尚有 {len(pending)} 項遠端取消未確認"}]
                busy["state"] = "blocked"
                return {"ok": ok, "message": message, "overall": "degraded", "services": services,
                        "busy": busy, "dependencies": dependencies}
            if action == "restart":
                for svc in STOP_ORDER:
                    if svc in selected:
                        good, msg = _stop_one(svc, specs, root); ok &= good
                        if not good: message = f"{svc} 停止失敗：{msg}"
                if _remote_pending(root):
                    ok = False
                    message = "遠端取消未確認，先確認工作站"
            if action != "restart" or ok:
                for svc in START_ORDER:
                    if svc in selected:
                        good, msg = _start_one(svc, specs, root); ok &= good
                        if not good: message = f"{svc} 啟動失敗：{msg}"
        elif action == "stop":
            for svc in STOP_ORDER:
                if svc in selected:
                    good, msg = _stop_one(svc, specs, root); ok &= good
                    if not good: message = f"{svc} 停止失敗：{msg}"
        services = _action_services(specs, root)
        pending = _remote_pending(root)
        if action == "stop" and (target == "all" or "console" in selected) and pending:
            local_stopped = ok
            ok = False
            if local_stopped:
                message = "本機服務已停止；遠端取消未確認，先確認工作站"
            elif message == "操作完成":
                message = "服務停止操作部分失敗；遠端取消未確認，先確認工作站"
        if action != "status": busy["state"] = "idle" if ok else "partial_failure"
        overall = _overall(services)
        dependencies = _deps()
        if pending:
            overall = "degraded"
            dependencies.append({"id": "remote-cancel", "name": "遠端工作取消確認", "state": "uncertain",
                                 "detail": f"尚有 {len(pending)} 項遠端取消未確認"})
        return {"ok": bool(ok), "message": message, "overall": overall, "services": services,
                "busy": busy, "dependencies": dependencies}
    finally:
        lock.close()


def _status_result(selected, specs, root):
    services = [_describe(s, specs, root) for s in selected]
    states = {s["state"] for s in services}
    overall = ("running" if states <= {"ready", "running"} and "running" in states else
               "ready" if states <= {"ready"} else ("stopped" if states <= {"stopped"} else "degraded"))
    dependencies = _deps()
    pending = _remote_pending(root)
    if pending:
        overall = "degraded"
        dependencies.append({"id": "remote-cancel", "name": "遠端工作取消確認", "state": "uncertain",
                             "detail": f"尚有 {len(pending)} 項遠端取消未確認"})
    return {"ok": True, "message": "狀態已更新", "overall": overall, "services": services,
            "busy": {"action": "status", "services": selected, "state": "idle"}, "dependencies": dependencies}


def _action_services(specs, root):
    """Mutating action responses describe the whole system, not just its target."""
    return [_describe(service, specs, root) for service in specs]


def _overall(services):
    states = {service["state"] for service in services}
    return ("running" if states <= {"ready", "running"} and "running" in states else
            "ready" if states <= {"ready"} else ("stopped" if states <= {"stopped"} else "degraded"))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("action", choices=("status", "start", "stop", "restart"))
    parser.add_argument("target", nargs="?", default="all", choices=("all", *IDS))
    args = parser.parse_args(argv)
    try:
        result = manage(args.action, args.target)
    except Exception as exc:
        result = {"ok": False, "message": str(exc), "overall": "error", "services": [], "busy": {"state": "idle"}, "dependencies": _deps()}
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["message"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
