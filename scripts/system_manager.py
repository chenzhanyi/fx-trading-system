#!/usr/bin/env python3
"""Per-user launchd manager for this checkout's FX services."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import urllib.error
import urllib.request
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fx.data import config  # noqa: E402

ALL_IDS = ("console", "bridge", "shadow", "relay-demo", "relay-office", "edge-pull-office", "cot-poll", "cot-sync",
           "genflow", "research", "portfolio-risk", "fxnext-live", "order-gateway", "mt4-order-demo")
# fxnext-live：實盤並軌 P2 的 fx-next lane（只記不送），與其他常駐服務一樣由選單列 App 統一管理。
# order-gateway：實盤並軌 P3 的下單網關（總開關預設關、只許 Demo 帳戶）。
# mt4-order-demo：只在 live_gateway.order_mt4.mode = headless 時納管（經 SSH 保持 Windows 上無介面下單 MT4）。
# 倉庫預設 attached：下單 EA 掛在 Administer 桌面原有的 MT4 上，不由本機管理 ⟹ 不出現在服務清單、啟停順序、健康檢查。
# edge-pull-office 轉送本機接收端 ⟹ 排在 bridge 之後；與 relay-office 互斥（工作站 80 埠只能有一個主人）。
# 批次排程先交給研究服務，影子主程序接著接管自動納入，控制台最後開放。
_ALL_START_ORDER = ("bridge", "relay-demo", "relay-office", "edge-pull-office", "cot-poll", "cot-sync",
                    "genflow", "research", "shadow", "portfolio-risk", "fxnext-live", "order-gateway", "mt4-order-demo", "console")
# Quiescence closes new submissions first; stop workers and reverse tunnels while
# the console is still available to report/rollback, and stop the console last.
_ALL_STOP_ORDER = ("shadow", "mt4-order-demo", "order-gateway", "fxnext-live", "portfolio-risk", "research", "genflow", "cot-sync", "cot-poll",
                   "edge-pull-office", "relay-office", "relay-demo", "bridge", "console")
MAC_ORDER_SERVICES = ("order-gateway", "mt4-order-demo")
OPTIONAL_IDS = (*MAC_ORDER_SERVICES, "portfolio-risk")
# Real03 工作站的 80 埠只能有一個主人：relay-office（SSH 反向轉發）與 edge-pull-office（拉取寄件匣）互斥。
EXCLUSIVE = {"relay-office": "edge-pull-office", "edge-pull-office": "relay-office"}
EXCLUSIVE_HINT = {"relay-office": "先停 Real03 工作站回傳", "edge-pull-office": "先停 Real03 行情轉接"}
EDGE_PULL_HOST = "windows-office"
EDGE_PULL_FRESH_S = 120.0


def edge_pull_autostart(settings=None) -> bool:
    """edge.pull.autostart（預設 false）；只認布林 true。讀不到一律 false。"""
    try:
        st = config.settings() if settings is None else settings
        return ((st.get("edge") or {}).get("pull") or {}).get("autostart") is True
    except Exception:
        return False


def batch_skipped(settings=None) -> tuple:
    """整批啟動只選一條辦公室行情路徑，舊 Mac 下單服務只准手動回退。"""
    relay = "relay-office" if edge_pull_autostart(settings) else "edge-pull-office"
    return (relay, *MAC_ORDER_SERVICES)


def order_mt4_mode(settings=None) -> str:
    """attached（倉庫預設）/ headless。讀不到或寫錯一律當 attached（不納管遠端程序）。"""
    try:
        st = config.settings() if settings is None else settings
        mode = ((st.get("live_gateway") or {}).get("order_mt4") or {}).get("mode", "attached")
    except Exception:
        return "attached"
    return "headless" if mode == "headless" else "attached"


def _require_mac_order_owner(settings=None):
    from fx.live import routing
    st = config.settings() if settings is None else settings
    routing.require_mac_owner(st, routing.load(st).account.server)


def _filter(ids, settings=None):
    st = config.settings() if settings is None else settings
    headless = order_mt4_mode(st) == "headless"
    owners = st.get("execution_owner")
    # 正常由工作站執行，不為每次管理器查詢載入交易引擎或解析路由表。
    mac = isinstance(owners, dict) and "mac" in owners.values()
    if mac:
        import yaml
        try:
            _require_mac_order_owner(st)
        except (ValueError, OSError, KeyError, TypeError, AttributeError, yaml.YAMLError):
            mac = False
    risk = st.get("risk_account")
    monitor = isinstance(risk, dict) and risk.get("enabled") is True
    return tuple(i for i in ids if (i not in MAC_ORDER_SERVICES or mac)
                 and (i != "portfolio-risk" or monitor)
                 and (i != "mt4-order-demo" or headless))


def service_ids(settings=None):
    return _filter(ALL_IDS, settings)


def start_order(settings=None):
    return tuple(s for s in _filter(_ALL_START_ORDER, settings) if s not in MAC_ORDER_SERVICES)


def stop_order(settings=None):
    return _filter(_ALL_STOP_ORDER, settings)


IDS = service_ids()
START_ORDER = start_order()
STOP_ORDER = stop_order()
TIMEOUT = 18
_PROCESS_TABLE = None
_PROCESS_TABLE_AT = 0.0
_PROCESS_TABLE_ROOT = None


def manager_dir(root=ROOT):
    return Path(root).resolve() / ".cache" / "service-manager"


def label_for(service, root=ROOT):
    digest = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:12]
    return f"com.fxsystem.{digest}.{service.replace('-', '_')}"


def manager_label(root=ROOT):
    return label_for("manager-ui", root)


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
    from fx.operations.office_relay import load_hosts_for_office_relay, office_relay_config
    hosts = load_hosts_for_office_relay(settings, allow_typed_fallback=True)
    result = {}
    demo = hosts.get("windows-mt4")
    if demo and demo.enabled:
        result["relay-demo"] = [sys.executable, str(ROOT / "scripts" / "bridge_ssh_relay.py"), "windows-mt4"]
    office = hosts.get("windows-office")
    if office and office.enabled:
        cfg = office_relay_config(settings, allow_typed_fallback=True)
        result["relay-office"] = cfg.argv()
    return result


def service_specs(root=ROOT):
    root = Path(root).resolve()
    python = root / ".venv" / "bin" / "python"
    settings = config.settings()
    specs = {
        "console": ("分析控制台", [str(python), "-u", "-m", "fx", "serve"], int((settings.get("console") or {}).get("port", 8801))),
        "research": ("研究派工", [str(python), "-u", "-m", "fx", "research", "serve"], None),
        "genflow": ("策略生成與收件", [str(python), "-u", "-m", "fx", "genflow", "serve"], None),
        "bridge": ("MT4 橋接接收端", [str(python), "-u", "-m", "fx", "bridge"], int(settings.get("bridge", {}).get("port", 8790))),
        "shadow": ("影子賬本", [str(python), "-u", "-m", "fx", "shadow", "run"], None),
        "cot-poll": ("CFTC 持倉報告同步", [str(python), "-u", "-m", "fx.operations.cot_service",
                                          "poll-daemon", "--interval-seconds", "900"], None),
        "cot-sync": ("COT 同步至 windows-mt4", [str(python), "-u", "-m", "fx.operations.cot_service",
                                                "sync-daemon", "--host", "windows-mt4",
                                                "--interval-seconds", "900"], None),
    }
    specs.update({k: ("Demo SSH 行情轉接" if k == "relay-demo" else "Office SSH 轉接", v, None)
                  for k, v in _relay_commands(settings).items()})
    specs["edge-pull-office"] = ("Real03 工作站回傳",
                                 [str(python), "-u", "-m", "fx", "edge", "pull", "--host", EDGE_PULL_HOST], None)
    specs["portfolio-risk"] = ("組合模擬風控", [str(python), "-u", "-m", "fx", "risk", "monitor"], None)
    specs["fxnext-live"] = ("fx-next 目標持倉單（只記不送）",
                            [str(python), "-u", "-m", "fx", "live", "fxnext", "run"], None)
    specs["order-gateway"] = ("下單網關（只許 Demo；總開關預設關）",
                              [str(python), "-u", "-m", "fx", "live", "gateway", "run"],
                              int((settings.get("live_gateway") or {}).get("port", 8791)))
    if "relay-demo" in specs and order_mt4_mode(settings) == "headless":
        specs["mt4-order-demo"] = ("Demo 無介面下單 MT4",
                                   [str(python), "-u", "-m", "fx", "live", "mt4order", "session"], None)
    return {k: specs[k] for k in service_ids(settings) if k in specs}


def _launchctl(*args, timeout=0.8):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=timeout)


def _launch_domain():
    return f"gui/{os.getuid()}"


def _pid(service, root=ROOT):
    return _launchctl_state(service, root)[1]


def _loaded(service, root=ROOT):
    return _launchctl_state(service, root)[0]


def _launchctl_state(service, root):
    """Return (loaded, pid), using None for an inconclusive launchctl probe."""
    try:
        result = _launchctl("print", _launch_domain() + "/" + label_for(service, root))
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    if result.returncode:
        detail = (result.stderr or result.stdout).lower()
        if any(line.strip().startswith(("could not find service", "service not found"))
               for line in detail.splitlines()):
            return False, None
        return None, None
    match = re.search(r"\bpid\s*=\s*(\d+)", result.stdout)
    return True, int(match.group(1)) if match else None


# 控制台忙時（例如同時有幾個狀態請求在算）/api/status 實測可到 1.6 秒；0.7 秒會把健康的控制台誤判成「啟動中」
HEALTH_TIMEOUT_S = 2.0


def _health(port, service):
    if not port:
        return True, "進程存活"
    try:
        bind = _bridge_bind() if service == "bridge" else "127.0.0.1"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status" if service == "console" else f"http://{bind}:{port}/", timeout=HEALTH_TIMEOUT_S) as response:
            if service == "bridge":
                return False, "端口已回應但不是本系統橋接接收端"
            return response.status == 200, "HTTP 就緒" if response.status == 200 else f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        if service == "bridge" and exc.code == 404:
            return True, "接收端就緒"
        return False, f"HTTP {exc.code}"
    except Exception:
        return False, "健康端點未就緒"


def _outage_pause_health(base, report, now):
    from fx.diag.edge_evidence import cursor_at
    from fx.diag.outage_drill import DAY
    from fx.edge.outbox import parse_iso
    from fx.edge.pull_drill import DIR, read_control, read_object

    directory = base / DIR
    try:
        control = read_control(directory)
        if control.get("phase") != "pause" or report.get("outage_drill_version") != 1:
            return "uncertain", "拉取仍回報演練暫停，目前的控制檔無法確認這次暫停"
        run = directory / control["id"]
        requested = parse_iso(control["requested_at"])
        fault = read_object(directory / "control_error.json", optional=True)
        if (run / "interrupted.json").exists() or (
                fault and fault.get("id") in {None, control["id"]} and parse_iso(fault["at"]) >= requested):
            return "uncertain", "斷網演練曾中斷，請核對拉取狀態"
        paused = cursor_at(run / "paused.json")
        cursor = cursor_at(base / "cursor.json")
        since = parse_iso(paused["at"])
        if (not requested <= since <= parse_iso(report["updated_at"]) <= now
                or type(report.get("cursor_seq")) is not int or report["cursor_seq"] != paused["seq"]
                or (cursor["seq"], cursor["h"]) != (paused["seq"], paused["h"])
                or not re.fullmatch(r"[a-f0-9]{64}", cursor["h"])):
            return "uncertain", "斷網演練的暫停回執與目前拉取時刻或游標不符"
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return "uncertain", "斷網演練的暫停回執無法核實"
    if now - since >= DAY:
        return "degraded", "斷網演練已滿 24 小時，總台仍暫停拉取，請核對恢復進度"
    return "drill_paused", "斷網演練中，總台已暫停拉取，工作站仍可獨立執行"


def _edge_pull_health(root=ROOT, now=None, *, diagnostics=True):
    """讀 data/edge/windows-office/ 的 alarm.json、pull_status.json、cursor.json ⟹ (state, 中文說明)。"""
    try:
        data_dir = str((((config.settings().get("edge") or {}).get("pull") or {}).get("data_dir")) or "data/edge")
    except Exception:
        data_dir = "data/edge"
    base = Path((os.environ.get("FX_EDGE_PULL_DIR") if diagnostics else None) or data_dir)
    base = (base if base.is_absolute() else Path(root) / base) / EDGE_PULL_HOST
    alarm = base / "alarm.json"
    if alarm.exists():
        reason = ""
        try:
            reason = str(json.loads(alarm.read_text(encoding="utf-8")).get("reason") or "")
        except (OSError, ValueError, AttributeError):
            pass
        return "error", "拉取已停止：" + (reason or "告警檔存在；請人工核對後刪除 alarm.json 再啟動")
    current = time.time() if now is None else now
    latest = None
    for name, key in (("pull_status.json", "last_contact"), ("cursor.json", "updated_at")):
        try:
            report = json.loads((base / name).read_text(encoding="utf-8"))
            if name == "pull_status.json":
                paused = report.get("state") == "drill_paused"
                if diagnostics and (report.get("host") not in (None, EDGE_PULL_HOST)
                                    or paused and report.get("host") != EDGE_PULL_HOST):
                    return "uncertain", "拉取回執的工作站與辦公室設定不符"
                if paused and report.get("host") == EDGE_PULL_HOST:
                    if diagnostics:
                        return _outage_pause_health(base, report, current)
                    return "waiting", "斷網演練中，總台已暫停拉取，工作站仍可獨立執行"
            value = report.get(key)
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
            latest = stamp if latest is None else max(latest, stamp)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            continue
    if latest is not None and 0 <= current - latest <= EDGE_PULL_FRESH_S:
        return "ready", "與工作站連線正常"
    return "waiting", "工作站暫時連不上，交易不受影響"


def _research_health(root, pid, unowned, *, probes=None):
    from fx.web.research_service import snapshot

    if unowned:
        return "unmanaged", unowned
    view = snapshot(_operations_root(root).parent)
    if view["available"]:
        if not pid or pid != view.get("manager_pid"):
            return "unmanaged", "研究派工程序身分不符"
        if probes is not None:
            for worker in view.get("workers", []):
                if isinstance(worker, dict) and isinstance(worker.get("id"), str):
                    probes[worker["id"]] = {key: worker.get(key) for key in ("state", "last_checked")}
        return "ready", f"執行中 {len(view['active'])} 項，篩選排隊 {view['listing']['summary']['queued']} 項"
    if pid and view["state"] in ("missing", "stopped"):
        return "starting", "等待研究派工就緒"
    return ("stopped" if view["state"] == "missing" else view["state"]), view["detail"]


def _genflow_health(root, pid, unowned):
    from fx.genflow.service import service_status

    if unowned:
        return "unmanaged", unowned
    status = service_status(Path(root) / "strategies")
    if status["available"]:
        if not pid:
            return "unmanaged", "策略生成與收件已有未受管理的程序"
        return "ready", f"執行中 {status['running']} 項，排隊中 {status['queued']} 項"
    if status["state"] in ("missing", "stopped"):
        if pid:
            return "starting", "等候策略生成與收件服務就緒"
        return "stopped", status["detail"]
    return status["state"], status["detail"]


def _describe(service, specs, root=ROOT, assume_ready=(), diagnostics=False):
    name, _, port = specs.get(service, (service, [], None))
    pid = _pid(service, root)
    unowned = _unmanaged_process(service, root, managed_pid=pid)
    if service in ("genflow", "research"):
        row = {"id": service, "name": name, "pid": pid, "unmanaged_process": unowned}
        if service == "research":
            row["workstation_probes"] = {}
            row["state"], row["detail"] = _research_health(root, pid, unowned, probes=row["workstation_probes"])
        else:
            row["state"], row["detail"] = _genflow_health(root, pid, unowned)
        return row
    if pid and service in assume_ready:
        # 呼叫方就是這個服務本身、正在回應請求：不必回頭打自己的健康端點
        return {"id": service, "name": name, "state": "ready", "detail": "HTTP 就緒", "pid": pid,
                "unmanaged_process": unowned}
    if pid:
        if service == "mt4-order-demo":
            return {"id": service, "name": name, "state": "running", "detail": "遠端會話運行中；以下單 EA 心跳為準", "pid": pid,
                    "unmanaged_process": unowned}
        if service.startswith("relay-"):
            return {"id": service, "name": name, "state": "running", "detail": "轉接監控運行中；遠端尚未確認", "pid": pid,
                    "unmanaged_process": unowned}
        if service == "edge-pull-office":
            state_name, detail = _edge_pull_health(root, diagnostics=diagnostics)
            return {"id": service, "name": name, "state": state_name, "detail": detail, "pid": pid,
                    "unmanaged_process": unowned}
        ready, detail = _health(port, service)
        return {"id": service, "name": name, "state": "ready" if ready else "starting", "detail": detail, "pid": pid,
                "unmanaged_process": unowned}
    if unowned:
        return {"id": service, "name": name, "state": "unmanaged", "detail": unowned, "pid": None}
    # Detect occupied service ports, but never claim or stop the process.
    if port:
        try:
            bind = _bridge_bind() if service == "bridge" else "127.0.0.1"
            with socket.create_connection((bind, port), timeout=.2):
                return {"id": service, "name": name, "state": "unmanaged", "detail": "端口被非本管理器程序佔用", "pid": None}
        except OSError:
            pass
    if service == "edge-pull-office" and (diagnostics or _loaded(service, root)):
        state_name, detail = _edge_pull_health(root, diagnostics=diagnostics)
        if diagnostics and state_name in ("drill_paused", "degraded", "uncertain"):
            return {"id": service, "name": name, "state": "uncertain", "detail": f"拉取程序已停止，{detail}", "pid": None}
        if state_name == "error":
            return {"id": service, "name": name, "state": "error", "detail": detail, "pid": None}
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


def _unmanaged_process(service, root=ROOT, *, managed_pid=None):
    """Report an exact unmanaged service entry point; never signal/adopt it."""
    if service not in ALL_IDS:
        return None
    try:
        lines = _process_table(root)
        if lines is None:
            return None
        root_text = str(Path(root).resolve())
        parents = {}
        parsed = []
        for line in lines:
            fields = line.strip().split(None, 3)
            if len(fields) != 4 or not fields[0].isdigit() or not fields[1].isdigit():
                continue
            pid_text, parent_text, executable, command = fields
            parents[int(pid_text)] = int(parent_text)
            parsed.append((int(pid_text), executable, command))
        def managed_descendant(pid):
            seen = set()
            current = pid
            while current and current not in seen:
                if current == managed_pid:
                    return True
                seen.add(current)
                current = parents.get(current, 0)
            return False
        for process_id, executable, command in parsed:
            pid_text = str(process_id)
            if process_id == os.getpid() or (managed_pid and managed_descendant(process_id)):
                continue
            if _is_unmanaged_service_entry(service, executable, command, root_text, process_id):
                return f"發現同目錄未受管理程序 PID {pid_text}；未接管或停止"
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


_PYTHON_SERVICE_IDS = frozenset(("console", "bridge", "shadow", "genflow", "research", "cot-poll", "cot-sync", "relay-demo", "fxnext-live",
                                  "portfolio-risk", "order-gateway", "mt4-order-demo", "edge-pull-office"))


def _is_unmanaged_service_entry(service, executable, command, root_text, pid):
    exe = Path(executable).name.lower()
    # 先用可執行檔名排除：整張進程表數百行，絕大多數不是 python/ssh，不必逐行 shlex 解析
    # （這個判斷只依賴 exe，與下面解析後的判斷完全相同，只是提前）。
    if service in _PYTHON_SERVICE_IDS:
        if not exe.startswith("python"):
            return False
    elif service == "relay-office":
        if exe != "ssh":
            return False
    else:
        return False
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return False
    if not argv:
        return False
    # ps args includes argv[0] on macOS; don't infer a Python process from
    # text embedded in a shell's `-c`, pytest filter, or another tool's args.
    argv0 = Path(argv[0]).name.lower()
    if argv0 in {exe, exe.removesuffix(".app")} or argv0.startswith("python"):
        argv = argv[1:]
    python_exe = exe.startswith("python")
    cwd_required = False
    if service in _PYTHON_SERVICE_IDS:
        if not python_exe:
            return False
        i = 0
        while i < len(argv) and argv[i] in ("-u", "-B", "-E", "-s"):
            i += 1
        if i + 1 < len(argv) and argv[i] == "-m":
            module = argv[i + 1]
            tails = argv[i + 2:]
            expected = {
                "console": ("fx", ("serve",)),
                "bridge": ("fx", ("bridge",)),
                "shadow": ("fx", ("shadow", "run")),
                "genflow": ("fx", ("genflow", "serve")),
                "research": ("fx", ("research", "serve")),
                "portfolio-risk": ("fx", ("risk", "monitor")),
                "fxnext-live": ("fx", ("live", "fxnext", "run")),
                "order-gateway": ("fx", ("live", "gateway", "run")),
                "mt4-order-demo": ("fx", ("live", "mt4order", "session")),
                "edge-pull-office": ("fx", ("edge", "pull", "--host", EDGE_PULL_HOST)),
                "cot-poll": ("fx.operations.cot_service", ("poll-daemon",)),
                "cot-sync": ("fx.operations.cot_service", ("sync-daemon", "--host", "windows-mt4")),
            }.get(service)
            if expected is None or module != expected[0] or tuple(tails[:len(expected[1])]) != expected[1]:
                return False
            cwd_required = True
        elif service in ("cot-poll", "cot-sync", "relay-demo") and i < len(argv):
            script_expected = {"cot-poll": "cot_poll_live.py", "cot-sync": "cot_sync_live_head.py",
                               "relay-demo": "bridge_ssh_relay.py"}[service]
            script = Path(argv[i])
            if script.name != script_expected:
                return False
            if service == "relay-demo" and (i + 1 >= len(argv) or argv[i + 1] != "windows-mt4"):
                return False
            if script.is_absolute():
                try:
                    script.resolve().relative_to(Path(root_text).resolve() / "scripts")
                except (ValueError, OSError):
                    return False
            else:
                if str(script) not in (f"scripts/{script_expected}", script_expected):
                    return False
                cwd_required = True
        else:
            return False
    elif service == "relay-office":
        if exe != "ssh":
            return False
        # The full dedicated remote target plus reverse-forward argv is the
        # identity; unrelated SSH commands are not service instances.
        if "fxoffice@100.86.44.110" not in argv or not any(
                arg.startswith("127.0.0.1:80:127.0.0.1:") for arg in argv):
            return False
    else:
        return False
    if cwd_required:
        cwd = _process_cwd(pid)
        if cwd is None:
            return False
        try:
            return Path(cwd).resolve() == Path(root_text).resolve()
        except OSError:
            return False
    return True


def _process_table(root=ROOT):
    global _PROCESS_TABLE, _PROCESS_TABLE_AT, _PROCESS_TABLE_ROOT
    now = time.monotonic(); resolved = str(Path(root).resolve())
    if _PROCESS_TABLE is not None and _PROCESS_TABLE_ROOT == resolved and now - _PROCESS_TABLE_AT < .25:
        return _PROCESS_TABLE
    try:
        result = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,comm=,args="], capture_output=True,
                                text=True, timeout=.35)
        if result.returncode:
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    _PROCESS_TABLE = result.stdout.splitlines()
    _PROCESS_TABLE_AT, _PROCESS_TABLE_ROOT = now, resolved
    return _PROCESS_TABLE


def _process_cwd(pid):
    try:
        result = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(int(pid)), "-d", "cwd", "-Fn"],
                                capture_output=True, text=True, timeout=.5)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if result.returncode:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("n") and len(line) > 1:
            return line[1:]
    return None


def _write_plist(service, spec, root=ROOT, *, office_prepared=None):
    name, command, _ = spec
    root = Path(root).resolve()
    office_cfg = None
    office_record = None
    office_record_from_fallback = False
    previous_office_record = None
    if service == "relay-office":
        # Keep the command, readiness probe, and durable path receipt tied to
        # one trusted settings snapshot. The supplied spec is never authority.
        if office_prepared is not None:
            office_cfg, office_record_from_fallback = office_prepared
        else:
            office_cfg, office_record_from_fallback = _prepare_office_start(root)
        from fx.operations.office_relay import office_relay_record_path, write_office_relay_record
        command = office_cfg.argv()
        office_record = office_relay_record_path(root)
    directory = manager_dir(root); directory.mkdir(parents=True, exist_ok=True)
    (directory / "logs").mkdir(exist_ok=True)
    launch_agents = _launch_agents_dir(root)
    launch_agents.mkdir(parents=True, exist_ok=True)
    path = launch_agents / f"{label_for(service, root)}.plist"
    launcher = _service_launcher()
    if not launcher.is_file():
        raise RuntimeError("局域網服務需要已安裝的外匯系統管理 App；請先 build/install，無法以 Python CLI 直接啟動")
    home = Path.home()
    path_value = ":".join((str(home / ".npm-global/bin"),
                            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS",
                            "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"))
    wrapped = _managed_command(service, command, root, office_cfg=office_cfg)
    payload = {"Label": label_for(service, root), "ProgramArguments": [str(launcher), "--run-service", service, *wrapped], "WorkingDirectory": str(Path(root).resolve()),
               "AssociatedBundleIdentifiers": ["local.fxmanager"],
               "EnvironmentVariables": {"PATH": path_value, "HOME": str(home), "USER": __import__("pwd").getpwuid(os.getuid()).pw_name},
               "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
               "ThrottleInterval": 10, "ExitTimeOut": 40, "AbandonProcessGroup": False,
               "StandardOutPath": str(directory / "logs" / f"{service}.out.log"),
               "StandardErrorPath": str(directory / "logs" / f"{service}.err.log")}
    if service == "cot-poll": payload["Nice"] = 15
    elif service == "cot-sync": payload["Nice"] = 16
    raw = plistlib.dumps(payload)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_bytes(raw)
    # For Office, publish the receipt immediately before the plist. The plist
    # itself is fully staged first, and a failed swap restores the prior entry.
    receipt_written = False
    preserve_backup = False
    try:
        if office_cfg is not None and not office_record_from_fallback:
            backup_candidate = office_record.with_name(
                office_record.name + f".{uuid.uuid4().hex}.backup")
            try:
                # Preserve the entry without reading or following a symlink.
                os.link(office_record, backup_candidate, follow_symlinks=False)
                previous_office_record = backup_candidate
            except FileNotFoundError:
                pass
            write_office_relay_record(office_record, office_cfg)
            receipt_written = True
        os.replace(tmp, path)
    except Exception:
        if office_cfg is not None and receipt_written:
            try:
                if previous_office_record is not None:
                    os.replace(previous_office_record, office_record)
                else:
                    office_record.unlink(missing_ok=True)
            except OSError as rollback_error:
                # Keep the opaque backup for manual recovery and chain the
                # rollback failure to the publication error.
                preserve_backup = True
                raise RuntimeError(
                    f"Office relay receipt rollback failed; backup retained at {previous_office_record}"
                ) from rollback_error
        raise
    finally:
        tmp.unlink(missing_ok=True)
        if previous_office_record is not None and not preserve_backup:
            previous_office_record.unlink(missing_ok=True)
    return path


def _write_manager_ui_plist(root=ROOT):
    directory = _launch_agents_dir(root); directory.mkdir(parents=True, exist_ok=True)
    launcher = _service_launcher()
    if not launcher.is_file():
        raise RuntimeError("找不到已安裝的管理 App")
    bundle = launcher.resolve().parents[2]
    if bundle.suffix != ".app" or not bundle.is_dir():
        raise RuntimeError("管理 App bundle 路徑無效")
    payload = {"Label": manager_label(root),
               "ProgramArguments": ["/usr/bin/open", "-g", str(bundle)],
               "WorkingDirectory": str(Path(root).resolve()), "RunAtLoad": True,
               "KeepAlive": False, "AssociatedBundleIdentifiers": ["local.fxmanager"],
               "StandardOutPath": str(manager_dir(root) / "logs" / "manager-ui.out.log"),
               "StandardErrorPath": str(manager_dir(root) / "logs" / "manager-ui.err.log")}
    (manager_dir(root) / "logs").mkdir(parents=True, exist_ok=True)
    path = directory / f"{manager_label(root)}.plist"
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_bytes(plistlib.dumps(payload)); os.replace(tmp, path)
    return path


def _enable_manager_ui(root=ROOT):
    path = _write_manager_ui_plist(root)
    label = _launch_domain() + "/" + manager_label(root)
    enabled = _launchctl("enable", label)
    return enabled.returncode == 0


def _disable_manager_ui(root=ROOT):
    return _launchctl("disable", _launch_domain() + "/" + manager_label(root)).returncode == 0


def _launch_agents_dir(root=ROOT):
    # Isolated tests never touch the user's real LaunchAgents directory.
    resolved = Path(root).resolve()
    if resolved != Path(ROOT).resolve():
        return manager_dir(resolved) / "LaunchAgents"
    return Path.home() / "Library" / "LaunchAgents"


def _managed_command(service, command, root=ROOT, office_cfg=None):
    root = Path(root).resolve()
    python = root / ".venv" / "bin" / "python"
    runner = root / "scripts" / "service_runner.py"
    state = manager_dir(root) / "services"
    if service == "relay-office" and office_cfg is None:
        from fx.operations.office_relay import office_relay_config
        office_cfg = office_relay_config(config.settings())
    if office_cfg is not None:
        wait_host = office_cfg.wait_host
        wait_port = office_cfg.bridge_port
    else:
        wait_settings = config.settings()
        wait_port = (int(wait_settings.get("bridge", {}).get("port", 8790))
                     if service in ("shadow", "relay-demo", "edge-pull-office") else 0)
        wait_host = _bridge_bind(wait_settings) if wait_port else "127.0.0.1"
        if service == "mt4-order-demo":       # 下單 MT4 等網關就緒才拉起
            wait_port = int((wait_settings.get("live_gateway") or {}).get("port", 8791))
            wait_host = "127.0.0.1"
    return [str(python), str(runner), "--managed", "--service", service,
            "--lock-file", str(state / f"{service}.lock"),
            "--state-file", str(state / f"{service}.json"),
            "--wait-host", wait_host, "--wait-port", str(wait_port), "--", *command]


def _service_launcher():
    return Path.home() / "Applications" / "外匯系統管理.app" / "Contents" / "MacOS" / "SystemManager"


def _service_runner_active(service, root=ROOT):
    """service_runner 在跑時持有 <state>/<service>.lock 的排他鎖；用共享鎖探測（不呼叫 launchctl），握著即在運行。"""
    path = manager_dir(root) / "services" / f"{service}.lock"
    try:
        with path.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _start_one(service, specs, root=ROOT, *, office_prepared=None):
    if service in MAC_ORDER_SERVICES:
        _require_mac_order_owner()
    state = _describe(service, specs, root)
    other = EXCLUSIVE.get(service)
    if other and not state["pid"] and _service_runner_active(other, root):
        return False, f"與 {other} 互斥（工作站 80 埠只能有一個主人）：{EXCLUSIVE_HINT[service]}"
    if state["pid"] and state["state"] == "ready": return True, "已在運行並就緒"
    if state["pid"] and state["state"] == "running": return True, "轉接監控運行中；遠端尚未確認"
    if service in ("genflow", "research") and state["pid"] and state["state"] in ("stale", "unavailable"):
        # A stale snapshot cannot authorize a start request to boot out the live job.
        return False, state["detail"]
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
    path = (_write_plist(service, specs[service], root, office_prepared=office_prepared)
            if service == "relay-office" and office_prepared is not None
            else _write_plist(service, specs[service], root))
    label = _launch_domain() + "/" + label_for(service, root)
    enabled = _launchctl("enable", label)
    if enabled.returncode:
        return False, (enabled.stderr or enabled.stdout).strip() or "launchd 無法啟用服務"
    if _loaded(service, root):
        _launchctl("bootout", label)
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


def _prepare_office_start(root):
    """Resolve Office paths before any restart stops a managed service."""
    from fx.operations.office_relay import (
        office_relay_config, office_relay_record_path, resolve_office_relay_config,
    )
    settings = config.settings()
    cfg = office_relay_config(settings, allow_typed_fallback=True)
    from_receipt = bool(cfg.unresolved_paths)
    try:
        cfg = resolve_office_relay_config(cfg, office_relay_record_path(root))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Office relay 路徑無法核實（{exc}），請補齊環境變數後重新安裝") from exc
    return cfg, from_receipt


def _research_admission(root):
    """Return an interrupted research intent only when the active gate agrees."""
    from fx.operations.admission import ResearchAdmissionGate
    gate = ResearchAdmissionGate(_operations_root(root)).local
    receipt = _managed_admission_receipt(root, scope="research")
    token = receipt["token"] if receipt else None
    if not gate.is_open() and (token is None or gate.owner_token() != token):
        raise RuntimeError("另一項維護操作仍持有受理權")
    return gate, token


def _release_research_admission(root, gate, token):
    if not gate.is_open():
        gate.release(token)
    _forget_admission_token(root, token, scope="research")


@contextmanager
def _research_stop_admission(root, running, quiesce_token):
    from fx.operations.admission import AdmissionGate
    shared = AdmissionGate(_operations_root(root))
    if quiesce_token is None and not shared.is_open():
        raise RuntimeError("另一項維護操作仍持有全域受理權")
    gate, saved = _research_admission(root)
    if quiesce_token is not None:
        if _managed_admission_token(root) != quiesce_token:
            raise RuntimeError("無法核對管理器的全域維護收條")
        shared.close(quiesce_token, timeout=_quiesce_drain_seconds())
        if saved is not None:
            _release_research_admission(root, gate, saved)
        # The enclosing operation keeps the global gate closed through its remaining stops.
        yield
        return
    if not running and saved is None:
        yield
        return
    token = saved or secrets.token_urlsafe(32)
    if saved is None:
        _remember_admission_token(root, token, "research")
    try:
        gate.close(token, timeout=_quiesce_drain_seconds())
        yield
    finally:
        _release_research_admission(root, gate, token)


def _stop_one(service, specs, root=ROOT, *, force_bootout=False, quiesce_token=None):
    if service != "research":
        return _stop_process(service, specs, root, force_bootout=force_bootout)
    from fx.web.research_service import snapshot
    pid = _pid(service, root)
    try:
        with _research_stop_admission(root, bool(pid), quiesce_token):
            if pid:
                deadline = time.monotonic() + _quiesce_drain_seconds()
                since = time.time()
                while True:
                    view = snapshot(_operations_root(root).parent)
                    if not view["available"] or view.get("manager_pid") != pid or _pid(service, root) != pid:
                        return False, "尚未核實研究派工已排空，未停止服務"
                    if view["updated_at"] > since:
                        if quiesce_token is None and "research_paused" not in view:
                            return False, "這版研究派工尚未支援單獨排空，請使用全部服務的安全停止"
                        paused = quiesce_token is not None or view.get("research_paused") is True
                        if paused and not view["active"] and not _remote_pending(root):
                            break
                    if time.monotonic() >= deadline:
                        return False, "研究工作尚未排空，未停止服務"
                    time.sleep(0.2)
            return _stop_process(service, specs, root, force_bootout=force_bootout)
    except (ValueError, OSError, RuntimeError):
        return False, "無法完成研究派工維護，請確認受理狀態後重試"


def _stop_process(service, specs, root, *, force_bootout=False):
    pid, loaded = _pid(service, root), _loaded(service, root)
    if loaded is False and not pid and not force_bootout:
        if _describe(service, specs, root)["state"] == "unmanaged":
            return False, "存在未受管理的同服務程序，未停止"
        label = _launch_domain() + "/" + label_for(service, root)
        try:
            disabled = _launchctl("disable", label)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"目前無程序，但持久停用失敗：{_launchctl_error(exc)}"
        if disabled.returncode:
            detail = (disabled.stderr or disabled.stdout).strip() or "launchd 無法記住停止狀態"
            return False, f"目前無程序，但持久停用失敗：{detail}"
        return True, "目前無程序；已持久停用"
    label = _launch_domain() + "/" + label_for(service, root)
    try:
        disabled = _launchctl("disable", label)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"無法持久停用服務：{_launchctl_error(exc)}"
    if disabled.returncode:
        return False, (disabled.stderr or disabled.stdout).strip() or "launchd 無法記住停止狀態"
    try:
        # An inconclusive print must still be actively booted out. bootout is
        # safe to retry for an already absent label; verification below decides.
        r = _launchctl("bootout", label, timeout=45)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"無法停止服務：{_launchctl_error(exc, command='bootout')}"
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        current, verified_loaded = _pid(service, root), _loaded(service, root)
        if verified_loaded is False and (not pid or current != pid):
            if not pid or not _pid_alive(pid): return True, "已停止"
        time.sleep(.2)
    return False, (r.stderr or "停止逾時；無法確認服務已停止").strip()


def _launchctl_error(exc, *, command="disable"):
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"launchctl {command} 逾時"
    return f"launchctl {command} 無法執行（{exc}）"


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _deps():
    office = (config.settings().get("shadow") or {}).get("workers", {}).get("windows-office", {})
    host = str(office.get("host", "127.0.0.1"))
    port = int(office.get("port", 22))
    endpoint = f"{host}:{port}"
    # 手機熱點經 Tailscale 中繼時延遲 0.3–2.5 秒且丟包；單次 1 秒探測會誤報（2026-11-24）。
    # 最多試兩次、每次 3 秒，任一次連上即可用。
    state, detail = "unavailable", f"Office SSH endpoint {endpoint} 暫時不可連線；管理 relay 會重試。此路徑不依賴 UU 9090。"
    for _ in range(2):
        try:
            with socket.create_connection((host, port), timeout=3):
                state, detail = "available", f"Office SSH endpoint {endpoint} 可連線；SSH 認證及行情狀態見 relay / EA 心跳"
                break
        except OSError:
            continue
    deps = [{"id": "office-ssh", "name": "Office Tailscale SSH", "state": state, "detail": detail,
             "summary": f"辦公室 SSH（{endpoint}）連不上" if state == "unavailable" else None}]
    ts = _tailscale_state()
    if ts is not None:
        deps.append(ts)
    return deps


def _tailscale_state():
    """本機 Tailscale 是否在跑：停了的話家裡、辦公室全部連不上，是最常見的總根因（菜單欄審查 2026-11-22）。"""
    import shutil
    exe = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    if not os.path.exists(exe):
        return None
    try:
        r = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=3)
        state = json.loads(r.stdout or "{}").get("BackendState") if r.stdout.strip().startswith("{") else None
        if state is None and "stopped" in (r.stdout + r.stderr).lower():
            state = "Stopped"
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"id": "tailscale", "name": "本機 Tailscale", "state": "unknown", "detail": "無法讀取 Tailscale 狀態",
                "summary": "本機 Tailscale 狀態讀不到"}
    if state == "Running":
        return {"id": "tailscale", "name": "本機 Tailscale", "state": "available", "detail": "Tailscale 已連線", "summary": None}
    return {"id": "tailscale", "name": "本機 Tailscale", "state": "unavailable",
            "detail": f"Tailscale 狀態：{state or '未知'}；家裡與辦公室工作站都會連不上",
            "summary": "本機 Tailscale 未連線（家裡、辦公室都連不上），請打開 Tailscale 連線"}


def _remote_in_flight(directory, entry):
    # A remote dispatch is journalled *before* transmission. It only becomes
    # uncertain if the caller loses the lease without getting a terminal reply.
    if not isinstance(entry, dict) or entry.get("reason") != "worker_running":
        return False
    remote = entry.get("job_dir")
    if not isinstance(remote, str) or not remote:
        return False
    lease = directory / "remote-workloads" / (hashlib.sha256(remote.encode()).hexdigest() + ".lock")
    try:
        with lease.open("r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def _remote_pending(root):
    path = Path(root) / ".cache" / "service-manager" / "remote-cancel-uncertain.json"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        pending = body.get("pending")
        if not isinstance(pending, list):
            raise ValueError("取消確認紀錄無法讀取")
        return [entry for entry in pending if not _remote_in_flight(path.parent, entry)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError):
        return [{"reason": "取消確認紀錄無法讀取"}]


class ConsoleApiError(RuntimeError):
    def __init__(self, status, payload, detail):
        super().__init__(detail)
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {}


class ConsoleUnavailable(ConnectionError):
    """Only a refused initial loopback connection proves the console is offline."""


def _safe_api_error(exc, secret=None):
    if isinstance(exc, ConsoleApiError):
        detail = exc.payload.get("error") or exc.payload.get("message")
        value = str(detail)[:240] if detail else f"HTTP {exc.status}"
    else:
        value = f"{type(exc).__name__}: 請求未確認完成"
    return value.replace(secret, "[redacted]") if secret else value


def _read_operator_json(path, *, schema=None):
    path = Path(path)
    if path.is_symlink():
        raise RuntimeError(f"狀態檔不可為 symlink：{path.name}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeError):
        raise RuntimeError(f"無法核實狀態檔：{path.name}") from None
    if not isinstance(value, dict) or (schema is not None and value.get("schema") != schema):
        raise RuntimeError(f"狀態檔格式不符：{path.name}")
    return value


def _offline_quiescence_blocker(root):
    """Fail closed when the console is down and durable work state is active."""
    pending = _remote_pending(root)
    if pending:
        return f"有 {len(pending)} 項遠端取消尚未確認"

    pull = _read_operator_json(Path(root) / ".cache/operations/pull-status.json",
                               schema="fx-operations-pull-v1")
    if pull and pull.get("state") == "running":
        return "行情補齊仍標記運行中；先確認該週期完成"
    if pull:
        steps = pull.get("steps")
        if not isinstance(steps, list):
            return "行情補齊步驟狀態不可核實"
        if any(isinstance(row, dict) and row.get("state") == "running" for row in steps):
            return "行情補齊步驟仍運行中"

    # 新服務取得流程鎖後可在自己的停止流程中收回生成工作。舊控制台未交接前仍核實原狀態檔。
    genflow_ready = False
    pid = _pid("genflow", root)
    if pid:
        unmanaged = _unmanaged_process("genflow", root, managed_pid=pid)
        genflow_ready = _genflow_health(root, pid, unmanaged)[0] == "ready"
    plan = None if genflow_ready else _read_operator_json(Path(root) / ".cache/inbox/轉換計劃.json")
    active_plan = (plan or {}).get("active")
    if active_plan is not None:
        if not isinstance(active_plan, dict):
            return "收件計劃狀態不可核實"
        if active_plan.get("state") == "running":
            return "收件計劃仍在運行；控制台離線時無法確認安全排空"
        items = active_plan.get("items", [])
        if not isinstance(items, list):
            return "收件計劃任務狀態不可核實"
        if any(isinstance(item, dict) and item.get("status") == "running" for item in items):
            return "收件計劃有正在執行的生成步驟"

    screen = _read_operator_json(Path(root) / "runs/_screen/jobs.json", schema=1)
    if screen:
        jobs = screen.get("jobs")
        if not isinstance(jobs, list):
            return "篩選任務佇列不可核實"
        if any(isinstance(job, dict) and job.get("state") == "running" for job in jobs):
            return "篩選佇列有正在執行的任務"

    strategies = Path(root) / "strategies"
    if not genflow_ready and strategies.exists():
        if strategies.is_symlink() or not strategies.is_dir():
            return "策略流程狀態目錄不可核實"
        try:
            for code_dir in strategies.iterdir():
                if code_dir.is_symlink() or not code_dir.is_dir():
                    continue
                state_path = code_dir / "流程狀態.json"
                state = _read_operator_json(state_path)
                if state and state.get("state") == "running":
                    return f"策略 {code_dir.name} 有正在執行的生成流程"
        except OSError:
            return "策略流程狀態不可核實"
    return None


def _close_local_quiescence(root, timeout=90):
    from fx.operations.admission import AdmissionGate
    root = Path(root).resolve()
    gate = AdmissionGate(_operations_root(root))
    current = gate.owner_token()
    token = _managed_admission_token(root) if current else None
    if current and token != current:
        raise RuntimeError("admission 已由非本管理器 token 關閉；不取代其 owner")
    created = not bool(token)
    token = token or secrets.token_urlsafe(32)
    try:
        gate.close(token, timeout=timeout)
        blocker = _offline_quiescence_blocker(root)
        if blocker:
            raise RuntimeError(blocker)
        _remember_admission_token(root, token, "offline-stop-all")
    except Exception:
        if created:
            try: gate.release(token)
            except Exception: pass
        raise
    return token


def _release_local_quiescence(root, token):
    from fx.operations.admission import AdmissionGate
    root = Path(root).resolve()
    AdmissionGate(_operations_root(root)).release(token)
    _forget_admission_token(root, token)


def manage(action, target="all", root=ROOT):
    root = Path(root).resolve(); specs = dict(service_specs(root))
    configured_services = set(specs)
    if target in OPTIONAL_IDS:
        if target in MAC_ORDER_SERVICES and action in ("start", "restart"):
            _require_mac_order_owner()
        elif action in ("stop", "status") and target not in specs:
            specs[target] = (target, [], None)  # 交接前已安裝的舊服務仍可單獨查、停
    selected = list(specs) if target == "all" else ([target] if target in specs else [])
    if not selected:
        raise ValueError(f"未知服務：{target}")
    lockdir = manager_dir(root)
    if action != "status": lockdir.mkdir(parents=True, exist_ok=True)
    if action == "status":
        if target == "all":
            try:
                from fx.operations.manager_snapshot import operations_snapshot
                result = operations_snapshot(root)
            except Exception:
                result = _status_result(selected, specs, root)
        else:
            result = _status_result(selected, specs, root)
        return result
    lockpath = lockdir / "manager.lock"
    lock = lockpath.open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        active = _read_manager_operation(lock)
        lock.close()
        services = _action_services(specs, root)
        return {"ok": False, "message": "管理器正執行另一項操作", "overall": _overall(services), "services": services,
                "busy": _busy_payload(active, state="running", fallback_action=action, fallback_services=selected),
                "failures": [], "dependencies": _deps()}
    try:
        _write_manager_operation(lock, action, selected, target)
    except Exception:
        _clear_manager_operation(lock)
        lock.close()
        raise
    try:
        unknown_loads = set()
        # Settings may have disabled a relay after its launchd plist was
        # installed. Include omitted jobs when the plist exists, the job is
        # loaded, or its load state is unknown; never synthesize rollback/start.
        if action in ("stop", "restart") and target == "all":
            # 舊網關可能仍由 launchd 保活，整批重啟也要清理已交接的服務，不准回復它。
            for service in (ALL_IDS if action == "stop" else OPTIONAL_IDS):
                if service in specs:
                    continue
                installed = (_launch_agents_dir(root) / f"{label_for(service, root)}.plist").is_file()
                # Unknown probe state is included; an inconclusive launchctl
                # print cannot establish that the managed job is inactive.
                if installed:
                    active = False
                else:
                    probe_loaded = _loaded(service, root)
                    pid = None if probe_loaded is True else _pid(service, root)
                    if probe_loaded is None and not pid:
                        unknown_loads.add(service)
                    active = probe_loaded is not False or bool(pid)
                if installed or active:
                    name = {"relay-office": "Office SSH 轉接", "relay-demo": "Demo SSH 行情轉接",
                                "edge-pull-office": "Real03 工作站回傳"}.get(service, service)
                    specs[service] = (name, [], None)
                    selected.append(service)
        ok, message = True, "操作完成"
        quiesce_token = None
        shadow_token = None
        local_token = None
        stopped_services = []
        stop_messages = {}
        failures = []
        busy = {"action": action, "services": selected, "state": "running"}
        current_gate_token = None
        owned_gate_token = None
        office_prepared = None

        def stop_selected(service, *, force_bootout=False):
            options = {"force_bootout": True} if force_bootout else {}
            if service == "research" and (quiesce_token or local_token):
                options["quiesce_token"] = quiesce_token or local_token
            return _stop_one(service, specs, root, **options)

        if action in ("start", "restart") and "relay-office" in selected:
            try:
                office_prepared = _prepare_office_start(root)
            except (OSError, RuntimeError, ValueError) as exc:
                result = _status_with_failure(specs, root, str(exc))
                result["busy"] = {"action": action, "services": list(selected), "state": "blocked"}
                return result
        if action in ("start", "restart") and (target == "all" or "console" in selected or "shadow" in selected):
            try:
                current_gate_token = _gate_owner_token(root)
                if current_gate_token:
                    owner_receipt = _managed_admission_receipt(root)
                    owned_gate_token = owner_receipt.get("token") if owner_receipt else None
                    if owned_gate_token != current_gate_token:
                        return _status_with_failure(specs, root,
                            "admission gate 由其他 owner 關閉；管理器不會解除或取代其 token")
                    if ("shadow" in selected and target != "all" and "console" not in selected
                            and owner_receipt.get("scope") != "shadow"):
                        return _status_with_failure(specs, root,
                            "全局 stop admission 仍關閉；請先執行 start all/console 恢復，不單獨啟動 shadow")
            except Exception as exc:
                return _status_with_failure(specs, root, f"無法核實 admission owner：{exc}")
        # New console-only maintenance cannot pause the independent owner.
        # Retain the complete old drain path on first upgrade or ambiguous ownership.
        isolated_console = False
        if target == "console":
            from fx.web.research_service import snapshot
            research = snapshot(_operations_root(root).parent)
            isolated_console = bool(research["available"] and (research.get("batches") or {}).get("running")
                                    and research.get("manager_pid") == _pid("research", root))
        drain_all = target == "all" or ("console" in selected and not isolated_console)
        pending = _remote_pending(root)
        if action == "stop" and pending and drain_all:
            services = _action_services(specs, root)
            return {"ok": False, "message": "遠端取消未確認，先確認工作站", "overall": "degraded",
                    "services": services, "busy": {"action": action, "services": selected, "state": "blocked"},
                    "failures": [], "dependencies": _deps() + [{"id": "remote-cancel", "name": "遠端工作取消確認",
                                                  "state": "uncertain", "detail": f"尚有 {len(pending)} 項遠端取消未確認"}]}
        if action in ("start", "restart"):
            pending = _remote_pending(root)
            if pending and drain_all:
                ok, message = False, "遠端取消未確認，先確認工作站"
                services = _action_services(specs, root)
                dependencies = _deps() + [{"id": "remote-cancel", "name": "遠端工作取消確認", "state": "uncertain",
                                             "detail": f"尚有 {len(pending)} 項遠端取消未確認"}]
                busy["state"] = "blocked"
                return {"ok": ok, "message": message, "overall": "degraded", "services": services,
                        "busy": busy, "dependencies": dependencies}
            if action == "start" and "research" in selected:
                try:
                    if target == "research" and _gate_owner_token(root) is not None:
                        return _status_with_failure(specs, root, "另一項維護操作仍持有全域受理權")
                    gate, saved = _research_admission(root)
                    if saved is not None:
                        _release_research_admission(root, gate, saved)
                except (OSError, ValueError, RuntimeError):
                    return _status_with_failure(specs, root, "無法核對或解除研究維護收條，請確認受理狀態後重試")
            if action == "restart":
                if drain_all:
                    if _pid("console", root):
                        if owned_gate_token:
                            quiesce_token = owned_gate_token
                        else:
                            try: quiesce_token = _request_quiesce(selected, root)
                            except Exception as exc:
                                return _status_with_failure(specs, root, f"無法安全靜止工作：{exc}")
                    elif target == "all":
                        try: local_token = _close_local_quiescence(root)
                        except Exception as exc:
                            return _status_with_failure(specs, root, f"控制台離線，無法核實安全靜止：{exc}")
                elif "shadow" in selected:
                    try: shadow_token = _close_shadow_admission(root)
                    except Exception as exc:
                        return _status_with_failure(specs, root, f"無法安全靜止影子賬本：{exc}")
                for svc in _ALL_STOP_ORDER:
                    if svc in selected:
                        was_active = bool(_pid(svc, root) or _loaded(svc, root))
                        good, msg = stop_selected(svc)
                        if not good:
                            failures.append({"service": svc, "message": msg})
                            ok = False; message = f"{svc} 停止失敗：{msg}"; break
                        stop_messages[svc] = msg
                        if was_active: stopped_services.append(svc)
                if not isolated_console and _remote_pending(root):
                    ok = False
                    message = "遠端取消未確認，先確認工作站"
            if action != "restart" or ok:
                skipped = batch_skipped() if target == "all" else ()
                for svc in _ALL_START_ORDER:
                    # 整批重啟可停用已退出設定的舊服務，不能拿僅供清理的空指令啟動它。
                    if svc in selected and svc in configured_services and svc not in skipped:
                        if svc == "relay-office" and office_prepared is not None:
                            good, msg = _start_one(svc, specs, root, office_prepared=office_prepared)
                        else:
                            good, msg = _start_one(svc, specs, root)
                        ok &= good
                        if not good: message = f"{svc} 啟動失敗：{msg}"
            elif stopped_services:
                # Restore only services this operation stopped; console remains
                # available to release the exact quiesce owner token.
                for svc in _ALL_START_ORDER:
                    if svc in stopped_services and svc in configured_services:
                        try:
                            if svc == "relay-office" and office_prepared is not None:
                                restored, detail = _start_one(svc, specs, root, office_prepared=office_prepared)
                            else:
                                restored, detail = _start_one(svc, specs, root)
                            if not restored:
                                message += f"；回復 {svc} 失敗：{detail}"
                        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                            message += f"；回復 {svc} 失敗：{exc}"
            if action == "start" and (target == "all" or "console" in selected):
                quiesce_token = quiesce_token or owned_gate_token
            if action == "start" and "shadow" in selected and target != "all" and not quiesce_token:
                receipt = _managed_admission_receipt(root)
                if receipt and receipt.get("scope") == "shadow":
                    shadow_token = owned_gate_token
            if quiesce_token and ok:
                try: _release_quiesce(quiesce_token, root)
                except Exception as exc: ok, message = False, f"服務已啟動但 admission 解除失敗：{exc}"
            if shadow_token and ok:
                try: _release_shadow_admission(root, shadow_token)
                except Exception as exc: ok, message = False, f"影子服務已啟動但 admission 解除失敗：{exc}"
            if ok and (target == "all" or "console" in selected):
                if not _enable_manager_ui(root):
                    ok, message = False, "服務已啟動，但無法啟用管理圖示登入啟動"
            if action in ("start", "restart") and any(_pid(svc, root) for svc in selected):
                try:
                    from fx.operations.lifecycle import set_armed
                    from fx.operations.manager_snapshot import operations_snapshot
                    set_armed(operations_snapshot(root), root)
                except Exception as exc:
                    ok, message = False, f"服務已啟動但 lifecycle armed 收條失敗：{exc}"
        elif action == "stop":
            if drain_all:
                if _pid("console", root):
                    try: quiesce_token = _request_quiesce(selected, root)
                    except Exception as exc:
                        return _status_with_failure(specs, root, f"無法安全靜止工作：{exc}")
                elif target == "all":
                    try: local_token = _close_local_quiescence(root)
                    except Exception as exc:
                        return _status_with_failure(specs, root, f"控制台離線，無法核實安全靜止：{exc}")
            elif "shadow" in selected:
                try: shadow_token = _close_shadow_admission(root)
                except Exception as exc:
                    return _status_with_failure(specs, root, f"無法安全靜止影子賬本：{exc}")
            for svc in _ALL_STOP_ORDER:
                if svc in selected:
                    was_active = bool(_pid(svc, root) or _loaded(svc, root))
                    good, msg = stop_selected(svc, force_bootout=svc in unknown_loads)
                    if not good:
                        failures.append({"service": svc, "message": msg})
                        ok = False; message = f"{svc} 停止失敗：{msg}"; break
                    stop_messages[svc] = msg
                    if was_active: stopped_services.append(svc)
            if not ok and stopped_services:
                for svc in _ALL_START_ORDER:
                    if svc in stopped_services and svc in configured_services:
                        try:
                            restored, detail = _start_one(svc, specs, root)
                            if not restored:
                                message += f"；回復 {svc} 失敗：{detail}"
                        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                            message += f"；回復 {svc} 失敗：{exc}"
        services = _action_services(specs, root)
        pending = _remote_pending(root)
        if action == "stop" and drain_all and pending:
            local_stopped = ok
            ok = False
            if local_stopped:
                message = "本機服務已停止；遠端取消未確認，先確認工作站"
            elif message == "操作完成":
                message = "服務停止操作部分失敗；遠端取消未確認，先確認工作站"
        if local_token:
            try:
                if _pid("console", root):
                    _release_quiesce(local_token, root)
                else:
                    _release_local_quiescence(root, local_token)
            except Exception as exc:
                ok = False
                message += f"；local admission 解除失敗；owner 收條位於 {_admission_owner_path(root)} ({_safe_api_error(exc)})"
        if action == "stop" and target == "all" and ok:
            try:
                from fx.operations.lifecycle import mark_clean
                mark_clean(root)
            except Exception as exc:
                ok = False; message = f"常駐服務已停止但 clean-stop 收條失敗：{exc}"
        if action == "stop" and ok and len(selected) == 1:
            message = stop_messages.get(selected[0], message)
        if quiesce_token and not ok:
            try: _release_quiesce(quiesce_token, root)
            except Exception as exc: message += f"；admission 仍保持關閉，owner 收條位於 {_admission_owner_path(root)} ({_safe_api_error(exc)})"
        if shadow_token and (action == "stop" or not ok):
            try: _release_shadow_admission(root, shadow_token)
            except Exception as exc: message += f"；shadow admission 仍關閉，owner 收條位於 {_admission_owner_path(root)} ({_safe_api_error(exc)})"
        overall = _overall(services)
        dependencies = _deps()
        if pending:
            overall = "degraded"
            dependencies.append({"id": "remote-cancel", "name": "遠端工作取消確認", "state": "uncertain",
                                 "detail": f"尚有 {len(pending)} 項遠端取消未確認"})
        busy["state"] = "idle" if ok else "partial_failure"
        result = {"ok": bool(ok), "message": message, "overall": overall, "services": services,
                  "busy": busy, "dependencies": dependencies}
        if action == "stop":
            result["failures"] = failures
        return result
    finally:
        _clear_manager_operation(lock)
        lock.close()


def _service_rows(selected, specs, root, assume_ready=()):
    rows = [_describe(service, specs, root, assume_ready, True) for service in selected]
    by_id = {row.get("id"): row for row in rows}
    for service, other in EXCLUSIVE.items():
        row, peer = by_id.get(service), by_id.get(other)
        if not (row and peer and peer.get("pid")):
            continue
        if row.get("pid"):
            row["conflicting_service"] = other
            if row["state"] not in {"error", "unmanaged"}:
                row["state"] = "degraded"
            row["detail"] = f"兩條互斥的辦公室路徑同時運行。{row.get('detail') or ''}"
        elif (row["state"] == "stopped" and not row.get("unmanaged_process") and not peer.get("unmanaged_process")
              and _loaded(service, root) is False):
            row.update(standby_for=other, detail=f"備用路徑已停止，目前使用「{peer['name']}」")
    return rows


def _status_result(selected, specs, root, assume_ready=()):
    services = _service_rows(selected, specs, root, assume_ready)
    overall = _overall(services)
    dependencies = _deps()
    pending = _remote_pending(root)
    if pending:
        overall = "degraded"
        dependencies.append({"id": "remote-cancel", "name": "遠端工作取消確認", "state": "uncertain",
                             "detail": f"尚有 {len(pending)} 項遠端取消未確認"})
    return {"ok": True, "message": "狀態已更新", "overall": overall, "services": services,
            "busy": _manager_busy(root), "dependencies": dependencies}


def _read_manager_operation(lock):
    if lock is None:
        return None
    try:
        path = Path(lock.name)
        sidecar = path.with_name("manager-operation.json")
        try:
            value = json.loads(sidecar.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # Older H4 lock inodes could contain stale receipts; a held lock
            # without the new sidecar is safely reported as generic busy.
            return None
        if (not isinstance(value, dict) or not isinstance(value.get("action"), str)
                or not isinstance(value.get("services"), list)
                or not all(isinstance(service, str) for service in value["services"])
                or value.get("target") is not None and not isinstance(value.get("target"), str)
                or not isinstance(value.get("pid"), int) or isinstance(value.get("pid"), bool)
                or value["pid"] <= 0):
            return None
        if not _pid_alive_or_accessible(value["pid"]):
            return None
        return value
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, OverflowError):
        return None


def _busy_payload(operation, *, state, fallback_action="status", fallback_services=()):
    action = str((operation or {}).get("action") or fallback_action)
    services = (operation or {}).get("services") or list(fallback_services)
    labels = {"start": "啟動", "stop": "停止", "restart": "重啟", "pull": "更新行情", "batch": "批次作業", "status": "查詢狀態"}
    action_label = labels.get(action, action)
    scope = "整套服務" if (operation or {}).get("target") == "all" or "all" in services else "、".join(services) or "管理作業"
    description = f"正在{action_label}{scope}" if state == "running" else "沒有管理操作進行中"
    return {"action": action, "services": services, "state": state, "description": description}


def _write_manager_operation(lock, action, services, target=None):
    path = Path(lock.name).with_name("manager-operation.json")
    payload = json.dumps({"action": action, "services": list(services), "target": target,
                          "pid": os.getpid()}, ensure_ascii=False).encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=".manager-operation-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _clear_manager_operation(lock):
    try:
        path = Path(lock.name).with_name("manager-operation.json")
        path.unlink()
    except (FileNotFoundError, OSError, AttributeError):
        pass


def _pid_alive_or_accessible(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OverflowError:
        return False
    except OSError:
        return False


def _manager_busy(root=ROOT):
    """Read current lock ownership without waiting; an unlocked stale file is idle."""
    path = manager_dir(root) / "manager.lock"
    try:
        lock = path.open("rb")
    except (FileNotFoundError, OSError):
        return _busy_payload(None, state="idle")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            operation = _read_manager_operation(lock)
            # Lock ownership is authoritative. During the brief interval before
            # the owner publishes its operation receipt, report generic busy.
            if operation is None:
                return {"action": "unknown", "services": [], "state": "running", "description": "管理器正在執行操作"}
            return _busy_payload(operation, state="running")
        finally:
            try: fcntl.flock(lock, fcntl.LOCK_UN)
            except OSError: pass
        return _busy_payload(None, state="idle")
    finally:
        lock.close()


def _action_services(specs, root):
    """Mutating action responses describe the whole system, not just its target."""
    return _service_rows(specs, specs, root)


def _overall(services):
    from fx.operations.service_health import service_overall
    return service_overall(services)


def _status_with_failure(specs, root, message):
    services = _action_services(specs, root)
    return {"ok": False, "message": message, "overall": _overall(services), "services": services,
            "busy": {"action": "quiesce", "services": list(specs), "state": "blocked"},
            "failures": [], "dependencies": _deps()}


QUIESCE_DRAIN_DEFAULT_S = 90
QUIESCE_DRAIN_MAX_S = 3600


def _quiesce_drain_seconds():
    """How long a restart waits for running work to finish (gate closed, nothing terminated).

    Default 90s. Remote tuning cases take ~10 min each and the workstations run them back to
    back, so a 90s window may never see a gap; FX_QUIESCE_DRAIN_S lets an operator wait longer.
    """
    raw = os.environ.get("FX_QUIESCE_DRAIN_S", "").strip()
    try:
        value = int(raw) if raw else QUIESCE_DRAIN_DEFAULT_S
    except ValueError:
        return QUIESCE_DRAIN_DEFAULT_S
    return max(30, min(QUIESCE_DRAIN_MAX_S, value))


def _request_quiesce(selected, root=ROOT):
    prior_owner = _gate_owner_token(root)
    owned = _managed_admission_token(root)
    if prior_owner and owned != prior_owner:
        raise RuntimeError("admission gate 已由其他 owner 關閉")
    token = owned or secrets.token_urlsafe(32)
    drain = _quiesce_drain_seconds()
    try:
        result = _http_api("POST", "/api/operations/quiesce",
                           {"reason": "service-manager", "services": selected,
                            "timeout_seconds": drain, "token": token},
                           timeout=drain + 105)
    except ConsoleApiError as exc:
        returned_token = exc.payload.get("token")
        if returned_token == token:
            try:
                _remember_admission_token(root, token, "quiesce-failure-recovery")
                _release_quiesce(token, root)
            except Exception as release_error:
                raise RuntimeError(f"quiesce 失敗，owner 收條保留於 {_admission_owner_path(root)}；控制台恢復後執行 start all：{_safe_api_error(release_error, token)}") from None
        raise RuntimeError(f"quiesce 失敗：{_safe_api_error(exc, token)}") from None
    except (OSError, TimeoutError, urllib.error.URLError) as exc:
        current = _gate_owner_token(root)
        if current == token:
            try:
                _remember_admission_token(root, token, "quiesce-timeout-recovery")
            except Exception as save_error:
                raise RuntimeError(f"quiesce 回應逾時；gate 仍關閉，收條寫入失敗：{type(save_error).__name__}") from None
            raise RuntimeError(f"quiesce 回應逾時；未停止服務。收條存於 {_admission_owner_path(root)}；控制台恢復後執行 start all 解除。") from None
        raise RuntimeError("quiesce 請求未完成；未確認服務停止") from None
    returned_token = result.get("token")
    if not result.get("ok") or returned_token != token:
        if returned_token == token:
            try: _release_quiesce(token, root)
            except Exception as exc:
                _remember_admission_token(root, token, "quiesce-failure-recovery")
                raise RuntimeError(f"quiesce 未成功且解除失敗；收條存於 {_admission_owner_path(root)}，控制台恢復後執行 start all：{_safe_api_error(exc)}") from None
        detail = str(result.get("message") or "quiesce 未確認成功")
        raise RuntimeError(detail.replace(token, "[redacted]"))
    _remember_admission_token(root, token, "console-quiesce")
    return token


def _owner_admission_token(root=ROOT):
    return _managed_admission_token(root)


def _operations_root(root):
    root = Path(root).resolve()
    if root == Path(config.ROOT).resolve():
        return Path(config.path("runs_dir")) / "_operations"
    return root / "runs" / "_operations"


def _admission_owner_path(root, *, scope=None):
    name = "research-admission-owner.json" if scope == "research" else "admission-owner.json"
    return manager_dir(root) / "services" / name


def _gate_owner_token(root):
    from fx.operations.admission import AdmissionGate
    return AdmissionGate(_operations_root(root)).owner_token()


def _managed_admission_token(root):
    """Return only a token saved by this manager and still owning the gate."""
    receipt = _managed_admission_receipt(root)
    token = receipt.get("token") if receipt else None
    try:
        return token if isinstance(token, str) and _gate_owner_token(root) == token else None
    except (OSError, RuntimeError):
        return None


def _managed_admission_receipt(root, *, scope=None):
    path = _admission_owner_path(root, scope=scope)
    try:
        if path.is_symlink(): return None
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if receipt.get("schema") != "fx-manager-admission-owner-v1": return None
        if scope is not None and receipt.get("scope") != scope: return None
        token = receipt.get("token")
        if not isinstance(token, str) or len(token) < 16: return None
        return receipt
    except (OSError, ValueError, AttributeError, RuntimeError):
        return None


def _remember_admission_token(root, token, scope):
    path = _admission_owner_path(root, scope=scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"schema": "fx-manager-admission-owner-v1", "token": token,
                   "scope": scope, "saved_at": time.time()}, stream, sort_keys=True)
        stream.flush(); os.fsync(stream.fileno())
    os.replace(tmp, path)


def _forget_admission_token(root, token, *, scope=None):
    path = _admission_owner_path(root, scope=scope)
    try:
        if not path.is_symlink():
            current = json.loads(path.read_text(encoding="utf-8"))
            if current.get("token") == token:
                path.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def _close_shadow_admission(root, timeout=30):
    """Drain complete shadow write leases before launchd can TERM the runner.

    This local token is separate from the console's HTTP quiesce token. If a
    tick does not finish within the bounded wait, release our gate again and
    refuse the stop; the runner remains alive and can finish normally.
    """
    from fx.operations.admission import AdmissionGate
    gate = AdmissionGate(_operations_root(root))
    current = gate.owner_token()
    receipt = _managed_admission_receipt(root) if current else None
    token = receipt.get("token") if receipt else None
    if current and (token != current or receipt.get("scope") != "shadow"):
        raise RuntimeError("admission gate 已由其他或全局 owner 關閉")
    created = not bool(token)
    token = token or secrets.token_urlsafe(24)
    try:
        gate.close(token, timeout=timeout)
    except Exception:
        if created:
            try:
                gate.release(token)
            except Exception:
                # Preserve fail-closed behavior if the state became unreadable
                # or ownership changed; callers must not proceed to bootout.
                pass
        raise
    try:
        _remember_admission_token(root, token, "shadow")
    except Exception:
        gate.release(token)
        raise
    return token


def _release_shadow_admission(root, token):
    from fx.operations.admission import AdmissionGate
    AdmissionGate(_operations_root(root)).release(token)
    _forget_admission_token(root, token)


def _release_quiesce(token, root=ROOT):
    try:
        result = _http_api("POST", "/api/operations/quiesce/release", {"token": token})
    except ConsoleApiError as exc:
        raise RuntimeError(f"admission release 失敗：{_safe_api_error(exc, token)}") from None
    if not result.get("ok"):
        raise RuntimeError(result.get("message") or "admission release 未確認成功")
    _forget_admission_token(root, token)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--version", dest="batch_version")
    parser.add_argument("--request-id", dest="request_id")
    parser.add_argument("--identity", dest="batch_identity")
    parser.add_argument("--offline-confirm", action="store_true")
    parser.add_argument("action", choices=("status", "overview", "start", "stop", "restart", "cot", "pull", "batch", "login-recovery",
                                           "gateway"))
    parser.add_argument("target", nargs="?", default="all")
    parser.add_argument("extra", nargs="*")
    args = parser.parse_args(argv)
    try:
        if args.action == "overview":
            try:
                result = _http_api("GET", "/api/operations")
                from fx.operations.lifecycle import observe
                observe(result)
            except (OSError, RuntimeError) as exc:
                result = manage("status", "all")
                offline = isinstance(exc, ConsoleUnavailable)
                listing = result.get("batches")
                if listing is None and offline:
                    listing = _offline_batches().listing()
                filtered = _filter_offline_batches(listing, allow_pause=offline)
                if not offline:
                    filtered["error_summary"] = "控制台批次快照讀取失敗；請刷新後確認狀態"
                result["batches"] = filtered
            # The online operations digest and the offline status snapshot share
            # the same local manager lock signal.
            result["busy"] = _manager_busy(ROOT)
            from fx.operations.manager_snapshot import present_snapshot
            result = present_snapshot(result, root=ROOT)
            result["panel_url"] = _api_base()
        elif args.action == "login-recovery":
            from fx.operations.lifecycle import record_login_recovery
            enabled = _enable_manager_ui()
            result = {"ok": enabled, "message": "登入恢復檢查完成" if enabled else "管理圖示登入項啟用失敗",
                      "recovery": record_login_recovery()}
        elif args.action == "cot":
            if args.target != "report": raise ValueError("用法：cot report")
            result = _http_api("GET", "/api/operations")
        elif args.action == "pull":
            if args.target != "all": raise ValueError("用法：pull")
            result = _http_api("POST", "/api/operations/pull", {})
        elif args.action == "gateway":
            result = gateway_control(args.target, args.extra)
        elif args.action == "batch":
            result = _batch_cli(args.target, args.extra, version=args.batch_version,
                                request_id=args.request_id, offline_confirm=args.offline_confirm,
                                identity=args.batch_identity)
        else:
            result = manage(args.action, args.target)
    except ConsoleApiError as exc:
        result = _console_error_result(exc)
        result.setdefault("overall", "error")
    except Exception as exc:
        result = {"ok": False, "message": str(exc), "overall": "error", "services": [], "busy": {"state": "idle"}, "dependencies": _deps()}
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result.get("message") or json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok", True) else 1


GATEWAY_CONTROLS = ("halt", "close-all-request", "close-all-confirm", "recovery-options", "resume", "unfreeze")


def gateway_recovery_options(directory):
    """讀網關狀態檔，列出目前可人工解除的項目（全帳戶全停、策略的連虧／最大回撤熔斷、凍結）與不能手動解除的說明。"""
    try:
        st = json.loads((Path(directory) / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "message": "讀不到網關狀態，無法列出可解除的項目；請確認下單網關在運行", "options": [], "notes": []}
    options, notes = [], []
    halt, risk = st.get("halt"), st.get("risk") or {}
    paper = st.get("paper") or {}
    parts = []
    if halt:
        parts.append(f"人工全停（{halt.get('reason') or '原因未記'}）")
    if risk.get("halted"):
        parts.append(f"回撤全停（系統單回撤 {(risk.get('halted') or {}).get('drawdown_pct')}%）")
    if parts:
        options.append({"kind": "resume", "strategy": None,
                        "label": "全帳戶：解除" + "、".join(parts)
                                 + ("；未完成的全部平倉會一併中止" if (st.get("close_all") or {}).get("in_progress") else "")})
    if risk.get("daily_locked") or paper.get("daily_locked"):
        notes.append("當日虧損鎖不能手動解除，下一個 UTC 日自動解除")
    rows = dict(st.get("strategies") or {})
    for sid, row in (paper.get("strategies") or {}).items():
        rows.setdefault(sid, row)
    for sid, row in sorted(rows.items()):
        breaker = row.get("breaker") or {}
        manual = [name for key, name in (("consecutive", "連虧熔斷"), ("drawdown", "最大回撤熔斷")) if key in breaker]
        if manual:
            options.append({"kind": "resume", "strategy": sid, "label": f"{sid}：解除{'、'.join(manual)}"})
        if "daily" in breaker:
            notes.append(f"{sid} 的日虧熔斷下一個 UTC 日自動解除")
        if row.get("frozen"):
            options.append({"kind": "unfreeze", "strategy": sid, "label": f"{sid}：解除凍結（{row['frozen']}）"})
    message = "有可解除的項目" if options else "目前沒有全停、熔斷或凍結需要人工解除"
    return {"ok": True, "message": message, "options": options, "notes": notes, "status_at": st.get("updated_at")}


def gateway_control(action, extra, *, by="menubar"):
    """選單列的下單網關控制（只寫網關控制檔，由運行中的網關記帳本並執行）：
    halt＝全停新風險；close-all-request＝全部平倉第一步（取確認碼，60 秒有效）；close-all-confirm <碼>＝第二步；
    recovery-options＝列出可解除項目；resume <原因> [策略]＝解除全帳戶全停或某策略熔斷；unfreeze <策略>＝解除凍結。"""
    from fx.live import routing
    from fx.live.cli import confirm_close_all, gateway_liveness, request_close_all, write_control
    if action not in GATEWAY_CONTROLS:
        raise ValueError("用法：gateway halt | close-all-request | close-all-confirm <確認碼> | recovery-options"
                         " | resume <原因> [策略] | unfreeze <策略>")
    settings = config.settings()
    cfg = routing.load(settings)
    if action != "recovery-options":
        routing.require_mac_owner(settings, cfg.account.server)
    directory = cfg.directory
    if action == "halt":
        if extra:
            raise ValueError("用法：gateway halt")
        write_control(directory, {"action": "halt", "reason": "選單列：暫停所有新風險", "by": by})
        return {"ok": True, "message": "已送出全停請求：所有策略停止新增風險，減倉照常；恢復用選單列「解除全停／熔斷…」"
                + gateway_liveness(directory)}
    if action == "recovery-options":
        if extra:
            raise ValueError("用法：gateway recovery-options")
        return gateway_recovery_options(directory)
    if action == "resume":
        if len(extra) not in (1, 2) or not str(extra[0]).strip():
            raise ValueError("用法：gateway resume <原因> [策略]；原因不能空白")
        reason = str(extra[0]).strip()
        if len(reason) > 200:
            raise ValueError("原因請在 200 字以內")
        strategy = extra[1] if len(extra) == 2 else None
        if strategy is not None and strategy not in cfg.by_strategy():
            raise ValueError(f"登記表裡沒有策略 {strategy}")
        write_control(directory, {"action": "resume", "reason": f"選單列：{reason}", "strategy": strategy, "by": by})
        return {"ok": True, "message": f"已送出恢復請求（{strategy or '全帳戶'}）；網關下一輪處理，回撤全停要等收到 EA 淨值。"
                                       "結果看選單列的下單網關狀態" + gateway_liveness(directory)}
    if action == "unfreeze":
        if len(extra) != 1 or extra[0] not in cfg.by_strategy():
            raise ValueError("用法：gateway unfreeze <策略>；策略必須在登記表裡")
        write_control(directory, {"action": "unfreeze", "strategy": extra[0], "by": by})
        return {"ok": True, "message": f"已送出解凍請求：{extra[0]}；網關下一輪（約 1 秒）處理" + gateway_liveness(directory)}
    if action == "close-all-request":
        if extra:
            raise ValueError("用法：gateway close-all-request")
        out = request_close_all(directory, "選單列：全部平倉", by=by)
        out["message"] = f"確認碼 {out['code']}（{out['expires_local']} 前有效）" + gateway_liveness(directory)
        return out
    if len(extra) != 1 or not str(extra[0]).isalnum():
        raise ValueError("用法：gateway close-all-confirm <確認碼>")
    return confirm_close_all(directory, str(extra[0]), by=by)


def _api_base():
    settings = config.settings()
    port = int((settings.get("console") or {}).get("port", 8801))
    return f"http://127.0.0.1:{port}"


def _http_api(method, path, body=None, *, timeout=8):
    base = _api_base()
    try:
        with urllib.request.urlopen(base + "/", timeout=1.5) as response:
            html = response.read(256 * 1024).decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            raise ConsoleUnavailable("控制台連線遭拒") from None
        raise
    except ConnectionRefusedError:
        raise ConsoleUnavailable("控制台連線遭拒") from None
    token = re.search(r'<meta\s+name="fx-token"\s+content="([^"]*)">', html)
    if not token:
        raise RuntimeError("控制台未提供本機操作 token")
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"X-FX-Token": token.group(1),
                                              "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", "replace")
        try: payload = json.loads(detail)
        except ValueError: payload = {}
        raise ConsoleApiError(exc.code, payload, f"控制台回覆 {exc.code}: {detail}") from None


def _batch_cli(action, extra, *, version=None, request_id=None, offline_confirm=False, identity=None):
    if action == "status":
        if extra: raise ValueError("用法：batch status")
        try: return _http_api("GET", "/api/batches")
        except ConsoleApiError as exc: return _console_error_result(exc)
        except ConsoleUnavailable: return _offline_batch_listing()
    if action not in ("pause", "resume", "cancel") or len(extra) != 1 or not version:
        raise ValueError("用法：batch status | batch pause|resume|cancel <批次代號> --version <畫面版本> [--request-id <收條 ID>] [--offline-confirm]")
    batch_id = extra[0]
    request_id = request_id or str(uuid.uuid4())
    if isinstance(identity, str):
        try: identity = json.loads(identity)
        except (TypeError, ValueError): raise ValueError("批次畫面身分格式無效") from None
    if identity is not None and (not isinstance(identity, dict) or set(identity) - {
            "manifest_sha256", "batch_number", "session_generation", "row_id", "round", "plan_id"}):
        raise ValueError("批次畫面身分欄位無效")
    body = {"version": version, "request_id": request_id}
    if identity: body.update(identity)
    try:
        return _http_api("POST", "/api/batches/" + quote(batch_id, safe="") + "/" + action,
                         body)
    except ConsoleApiError as exc:
        return _console_error_result(exc)
    except ConsoleUnavailable:
        if action != "pause" or not offline_confirm:
            raise RuntimeError("控制台離線。只有明確確認的暫停可走本機路徑；請加 --offline-confirm 並重新核對狀態")
        manager = _offline_batches()
        detail = manager.detail(batch_id)
        if detail.get("version") != version or detail.get("stale"):
            raise RuntimeError("離線批次版本已變更或資料過期；請刷新狀態並重新選擇操作")
        if action not in detail.get("available_actions", []):
            raise RuntimeError(detail.get("control_reason") or "目前狀態不允許暫停")
        if (detail.get("native_plan") or {}).get("id"):
            raise RuntimeError("這個批次仍連結原生計劃；離線時不能操作")
        body = {key: detail.get(key) for key in
                ("manifest_sha256", "batch_number", "session_generation", "row_id", "round")}
        body.update(version=version, request_id=request_id)
        return manager.control(batch_id, action, body)


def _offline_batches():
    from fx.operations.batches import BatchOperations
    return BatchOperations(repo_root=ROOT, state_root=ROOT / ".cache", reports_root=ROOT / "reports")


def _offline_batch_listing():
    return _filter_offline_batches(_offline_batches().listing())


def _filter_offline_batches(listing, *, allow_pause=True):
    listing = dict(listing or {})
    rows = []
    for batch in listing.get("batches") or []:
        row = {**batch}
        can_pause = (allow_pause and not row.get("stale") and "pause" in row.get("available_actions", [])
                     and not (row.get("native_plan") or {}).get("id"))
        row["available_actions"] = ["pause"] if can_pause else []
        row["control_reason"] = ("控制台離線；本機核對版本後僅允許暫停" if can_pause
                                 else row.get("control_reason") or "控制台暫時無法回應，目前不可操作")
        row["control"] = {**(row.get("control") or {}), "available": can_pause}
        rows.append(row)
    listing["batches"] = rows
    return listing


def _console_error_result(exc):
    payload = dict(exc.payload)
    payload["ok"] = False
    payload.setdefault("message", payload.get("error") or f"控制台回覆 {exc.status}")
    return payload


if __name__ == "__main__":
    raise SystemExit(main())
