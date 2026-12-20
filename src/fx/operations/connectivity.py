"""一鍵連線測試（控制台系統頁）：逐項檢查本機與遠端依賴是否連得上。

只做唯讀探測：TCP／TLS 握手、本機 Tailscale 狀態、既有的工作站 SSH ping（`hosts.probe`）。
不送任何憑證到第三方（OANDA、CFTC、GitHub 只做 TLS 握手，不發 API 請求），結果只含非機密的狀態與中文說明。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import ssl
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

WORKER_NAMES = {"windows-office": "辦公室工作站（Real03）", "windows-mt4": "家裡工作站（Demo02）"}
_SSH_ERRORS = {"timeout": "SSH 逾時，對方可能關機或網路不通", "ssh_failed": "SSH 連不上或認證失敗",
               "worker_not_ready": "SSH 已通，但工作程式沒有回應", "invalid_worker_reply": "SSH 已通，工作程式回覆格式不對",
               "probe_failed": "探測失敗"}


def _row(cid, name, ok, ms, detail, group):
    return {"id": cid, "name": name, "ok": ok, "ms": None if ms is None else int(round(ms)), "detail": detail, "group": group}


def _tcp(host, port, timeout):
    start = time.monotonic()
    with socket.create_connection((host, port), timeout=timeout):
        return (time.monotonic() - start) * 1000


def _tls(host, timeout=6.0):
    start = time.monotonic()
    ctx = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host):
            return (time.monotonic() - start) * 1000


def check_tls(cid, name, host, group="外部服務"):
    if not host:
        return _row(cid, name, False, None, "服務網址無效，請檢查設定中的協定和主機名稱", group)
    try:
        return _row(cid, name, True, _tls(host), f"{host} 可連線（只做 TLS 握手）", group)
    except (OSError, ssl.SSLError) as exc:
        return _row(cid, name, False, None, f"{host} 連不上：{_net_reason(exc)}", group)
    except ValueError:
        return _row(cid, name, False, None, "TLS 主機名稱無效，請檢查服務網址", group)


def check_tcp(cid, name, host, port, good, bad, group, timeout=3.0):
    try:
        return _row(cid, name, True, _tcp(host, port, timeout), good, group)
    except OSError as exc:
        return _row(cid, name, False, None, f"{bad}：{_net_reason(exc)}", group)


def _net_reason(exc):
    text = f"{type(exc).__name__} {exc}".lower()
    if "timed out" in text or "timeout" in text:
        return "逾時"
    if "refused" in text:
        return "對方拒絕連線（服務沒在聽）"
    if "nodename" in text or "name or service" in text or "getaddrinfo" in text:
        return "網址解析失敗（DNS 或沒網）"
    if "unreachable" in text:
        return "網路不可達"
    if "certificate" in text:
        return "憑證驗證失敗"
    return type(exc).__name__


def check_tailscale():
    exe = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    if not os.path.exists(exe):
        return _row("tailscale", "本機 Tailscale", False, None, "找不到 Tailscale 程式", "本機")
    start = time.monotonic()
    try:
        r = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=4)
        body = json.loads(r.stdout) if r.stdout.strip().startswith("{") else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return _row("tailscale", "本機 Tailscale", False, None, "讀不到 Tailscale 狀態", "本機")
    ms = (time.monotonic() - start) * 1000
    state = body.get("BackendState")
    if state == "Running":
        return _row("tailscale", "本機 Tailscale", True, ms, "已連線", "本機")
    return _row("tailscale", "本機 Tailscale", False, ms,
                f"狀態 {state or '未知'}；家裡與辦公室工作站都會連不上，請打開 Tailscale", "本機")


def check_worker(host):
    from ..shadow.hosts import probe
    name = WORKER_NAMES.get(host.id, host.id)
    if not host.enabled:
        return _row(f"worker:{host.id}", name, None, None, "設定中未啟用", "工作站")
    start = time.monotonic()
    try:
        result = probe(host, timeout=min(20, getattr(host, "probe_timeout_s", 20) or 20))
    except (OSError, ValueError) as exc:
        return _row(f"worker:{host.id}", name, False, None, f"探測失敗：{type(exc).__name__}", "工作站")
    ms = (time.monotonic() - start) * 1000
    if result.get("status") == "worker_ready":
        return _row(f"worker:{host.id}", name, True, ms, f"SSH 與工作程式都正常（{host.host}）", "工作站")
    return _row(f"worker:{host.id}", name, False, ms,
                f"{_SSH_ERRORS.get(result.get('error'), '連不上')}（{host.host}）", "工作站")


def run(settings: dict) -> dict:
    """平行跑全部檢查；單項最長約 20 秒（工作站 SSH）。"""
    from ..shadow.hosts import load_hosts
    tasks = [check_tailscale]
    bridge = settings.get("bridge") or {}
    bport = int(bridge.get("port", 8790) or 8790)
    tasks.append(lambda: check_tcp("bridge", "MT4 橋接接收端", "127.0.0.1", bport,
                                   f"本機 {bport} 埠在聽", f"本機 {bport} 埠連不上", "本機", timeout=2))
    try:
        hosts = load_hosts(settings)
    except ValueError:
        hosts = {}
    for host in hosts.values():
        tasks.append(lambda h=host: check_worker(h))
    base_url = (settings.get("oanda") or {}).get("base_url") or "https://api-fxpractice.oanda.com"
    try:
        endpoint = urlparse(str(base_url))
        oanda = endpoint.hostname if endpoint.scheme in {"http", "https"} else None
    except ValueError:
        oanda = None
    tasks += [lambda: check_tls("oanda", "OANDA 行情接口", oanda),
              lambda: check_tls("cftc", "CFTC 持倉報告官網", "www.cftc.gov"),
              lambda: check_tls("github", "GitHub（代碼推送）", "github.com")]
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        results = list(pool.map(lambda f: f(), tasks))
    return {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "elapsed_ms": int((time.monotonic() - started) * 1000), "results": results,
            "ok": all(r["ok"] is not False for r in results)}
