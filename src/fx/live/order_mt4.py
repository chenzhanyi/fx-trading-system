"""無介面下單 MT4（Windows 工作站 windows-mt4）：可攜副本、部署、會話（服務 mt4-order-demo）。

拓撲：mt4ssh 帳戶下的 ``%USERPROFILE%\\fx-order-mt4``（安裝目錄的可攜副本，``terminal.exe /portable``），與 Administer
桌面上原有的終端（只讀行情 EA）完全隔離。下單 EA 的 WebRequest 走本機 ``http://127.0.0.1``（relay-demo 的 http80_relay），
到 Mac 的下單網關。

SSH 一律經 ``fx.shadow.hosts.Host`` 的固定參數（釘住主機金鑰、禁止轉發、BatchMode）。遠端只跑 PowerShell：
腳本用 ``-EncodedCommand``（UTF-16LE base64，只含 base64 字元，不經 shell 解析）；資料走 **stdin**（JSON），
所以 EA 源碼、令牌、密碼都不會出現在命令列參數或日誌裡。``Host.command()`` 的字元白名單不放行這種參數，
這裡的 ``encoded_ps_argv`` 是唯一的正式出口：固定前綴 + 校驗過的 base64。

憑據（用戶 2026-11-30 決定）：把 Administer 資料目錄的 ``config\\accounts.dat`` **原樣複製**到可攜副本（只讀來源、
絕不寫回；不讀內容、不解析、不印、不上傳到 Mac；日誌只記「已複製」和 sha256 前 8 位）。啟動設定只寫 Login、Server。
保存的密碼若綁定原 Windows 帳戶而無法用（日誌出現 login … failed），改用 scripts/setup_order_mt4_credentials.py（getpass）。
"""
from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

EA_NAME = "FxOrderEA"
B64_RE = re.compile(r"[A-Za-z0-9+/=]+")
MAX_REMOTE_CMD = 30000                 # Windows 命令列上限約 32767
PS_PREFIX = "powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand "
SAFE_WIN_PATH = re.compile(r"[A-Za-z]:\\[A-Za-z0-9 _.()\\-]+")
SAFE_SUBDIR = re.compile(r"[A-Za-z0-9_.-]{1,64}")


class OrderMt4Error(ValueError):
    pass


@dataclass(frozen=True)
class OrderMt4Config:
    host: str
    install_dir: str
    source_data_dir: str
    portable_subdir: str
    login: int
    server: str
    symbol: str
    period: str
    ea_url: str
    lease_timeout_s: int = 30


def load_config(settings: dict) -> OrderMt4Config:
    d = ((settings.get("live_gateway") or {}).get("order_mt4") or {})
    try:
        cfg = OrderMt4Config(host=str(d["host"]), install_dir=str(d["install_dir"]),
                             source_data_dir=str(d["source_data_dir"]), portable_subdir=str(d["portable_subdir"]),
                             login=d["login"], server=str(d["server"]), symbol=str(d["symbol"]),
                             period=str(d.get("period", "M1")), ea_url=str(d.get("ea_url", "http://127.0.0.1")),
                             lease_timeout_s=int(d.get("lease_timeout_s", 30)))
    except KeyError as exc:
        raise OrderMt4Error(f"settings.live_gateway.order_mt4 缺 {exc}") from None
    for k in ("install_dir", "source_data_dir"):
        if not SAFE_WIN_PATH.fullmatch(getattr(cfg, k)):
            raise OrderMt4Error(f"order_mt4.{k} 不是安全的 Windows 絕對路徑")
    if not SAFE_SUBDIR.fullmatch(cfg.portable_subdir):
        raise OrderMt4Error("order_mt4.portable_subdir 只能是單層目錄名")
    if isinstance(cfg.login, bool) or not isinstance(cfg.login, int) or cfg.login <= 0:
        raise OrderMt4Error("order_mt4.login 必須是正整數")
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", cfg.server) or not re.fullmatch(r"[A-Z0-9._]{3,20}", cfg.symbol):
        raise OrderMt4Error("order_mt4.server / symbol 不合法")
    if cfg.period not in ("M1", "M5", "M15", "M30", "H1", "H4", "D1"):
        raise OrderMt4Error("order_mt4.period 不合法")
    if not re.fullmatch(r"https?://[A-Za-z0-9.:-]+", cfg.ea_url):
        raise OrderMt4Error("order_mt4.ea_url 須為 http(s)://主機[:端口]，不帶路徑")
    return cfg


# ── PowerShell 安全出口 ────────────────────────────────
def ps_quote(value: str) -> str:
    """PowerShell 單引號字面量；拒絕控制字元。"""
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise OrderMt4Error("PowerShell 參數含控制字元")
    return "'" + value.replace("'", "''") + "'"


def encode_ps(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def encoded_ps_argv(host, script: str, *, mux: bool = False, keepalive: bool = False) -> list[str]:
    """SSH argv：固定 PowerShell 前綴 + -EncodedCommand <base64>。資料請走 stdin。"""
    b64 = encode_ps(script)
    if not B64_RE.fullmatch(b64):
        raise OrderMt4Error("編碼後含非 base64 字元")
    remote = PS_PREFIX + b64
    if len(remote) > MAX_REMOTE_CMD:
        raise OrderMt4Error(f"遠端命令過長（{len(remote)}）：大資料請改走 stdin")
    base = host._base_command(batch=True, mux=mux)
    extra = ["-o", "ServerAliveCountMax=2"] if keepalive else []
    return [*base[:-1], *extra, base[-1], remote]


# ── 檔案內容 ──────────────────────────────────────────
def start_ini(cfg: OrderMt4Config) -> str:
    """terminal.exe /portable <ini> 的啟動設定；不含密碼（用複製來的 accounts.dat 登入）。"""
    return "\r\n".join([
        "[Common]", f"Login={cfg.login}", f"Server={cfg.server}", "KeepPrivate=1", "NewsEnable=0",
        "[Experts]", "AllowLiveTrading=1", "AllowDllImport=0", "Enabled=1", "Account=0", "Profile=0",
        # MT4 啟動設定是否認 WebRequest 白名單鍵未經證實（MT5 有）；部署第二個驗證點（見安裝說明）。
        "WebRequest=1", f"WebRequestUrl={cfg.ea_url}",
        "[StartUp]", f"Expert={EA_NAME}", f"ExpertParameters={EA_NAME}.set", f"Symbol={cfg.symbol}",
        f"Period={cfg.period}", ""])


def preset(cfg: OrderMt4Config, token: str, symbols: str = "EURUSD,XAUUSD") -> str:
    if any(c in token for c in "\r\n=") or not token:
        raise OrderMt4Error("令牌為空或含不許的字元")
    return "\r\n".join([f"InpUrl={cfg.ea_url}", f"InpToken={token}", f"InpLogin={cfg.login}",
                        f"InpServer={cfg.server}", f"InpSymbols={symbols}", "InpSlippage=3", "InpMaxRetries=3",
                        "InpBookSec=5", "InpTimeoutMs=5000", "InpVerbose=false", ""])


# ── 遠端腳本 ──────────────────────────────────────────
DEPLOY_PS = r"""
$ErrorActionPreference = 'Stop'
$p = [Console]::In.ReadToEnd() | ConvertFrom-Json
function Say([string]$m) { Write-Output ('FXDEPLOY ' + $m) }
$dry = [bool]$p.dry_run
$root = Join-Path $env:USERPROFILE $p.portable_subdir
Say ('root=' + $root + ' dry_run=' + $dry)
if (-not (Test-Path -LiteralPath (Join-Path $p.install_dir 'terminal.exe'))) { throw ('安裝目錄沒有 terminal.exe：' + $p.install_dir) }
if (-not (Test-Path -LiteralPath (Join-Path $p.install_dir 'metaeditor.exe'))) { throw ('安裝目錄沒有 metaeditor.exe：' + $p.install_dir) }
$running = @(Get-Process terminal -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq (Join-Path $root 'terminal.exe') })
if ($running.Count -gt 0 -and -not $dry) { throw '可攜副本的 terminal.exe 正在運行：先在選單列停 mt4-order-demo' }
# 1. 可攜副本：頂層檔案 + config、MQL4、Sounds、templates（不碰原安裝、不碰 Administer 的資料目錄）
if (-not (Test-Path -LiteralPath (Join-Path $root 'terminal.exe')) -or $p.refresh_install) {
  Say ('copy install ' + $p.install_dir + ' -> ' + $root)
  if (-not $dry) {
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    Get-ChildItem -LiteralPath $p.install_dir -File | Copy-Item -Destination $root -Force
    foreach ($d in @('config', 'MQL4', 'Sounds', 'templates')) {
      $src = Join-Path $p.install_dir $d
      if (Test-Path -LiteralPath $src) { Copy-Item -LiteralPath $src -Destination $root -Recurse -Force }
    }
  }
} else { Say 'install copy present (use --refresh-install to recopy)' }
# 2. 憑據：accounts.dat 原樣複製（只讀來源；不讀內容；只記 sha 前 8 位）
$acc = Join-Path $p.source_data_dir 'config\accounts.dat'
$dst = Join-Path $root 'config\accounts.dat'
if ($p.copy_accounts) {
  if (-not (Test-Path -LiteralPath $acc)) { Say 'accounts.dat not found in source data dir (fallback: setup_order_mt4_credentials.py)' }
  elseif ((Test-Path -LiteralPath $dst) -and -not $p.refresh_accounts) { Say ('accounts.dat present sha8=' + (Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.Substring(0,8).ToLower()) }
  else {
    if (-not $dry) {
      New-Item -ItemType Directory -Force -Path (Join-Path $root 'config') | Out-Null
      Copy-Item -LiteralPath $acc -Destination $dst -Force
      Say ('accounts.dat copied sha8=' + (Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.Substring(0,8).ToLower())
    } else { Say 'would copy accounts.dat' }
  }
}
# 3. EA 源碼、參數預設、啟動設定（不含密碼）
$mq4 = Join-Path $root ('MQL4\Experts\' + $p.ea_name + '.mq4')
$ex4 = Join-Path $root ('MQL4\Experts\' + $p.ea_name + '.ex4')
$set = Join-Path $root ('MQL4\Presets\' + $p.ea_name + '.set')
$ini = Join-Path $root 'config\fxorder-start.ini'
$eaBytes = [Convert]::FromBase64String($p.ea_b64)
$sha = [BitConverter]::ToString((New-Object Security.Cryptography.SHA256Managed).ComputeHash($eaBytes)).Replace('-','').Substring(0,8).ToLower()
Say ('ea source sha8=' + $sha + ' bytes=' + $eaBytes.Length)
if ($dry) { Say 'would write mq4, preset, start ini and compile'; Say 'DRYRUN-OK'; exit 0 }
foreach ($d in @((Split-Path $mq4), (Split-Path $set), (Split-Path $ini))) { New-Item -ItemType Directory -Force -Path $d | Out-Null }
[IO.File]::WriteAllBytes($mq4, $eaBytes)
[IO.File]::WriteAllText($set, $p.preset, [Text.Encoding]::ASCII)
$existing = $null
if (Test-Path -LiteralPath $ini) { $existing = @(Get-Content -LiteralPath $ini -Encoding Default | Where-Object { $_ -like 'Password=*' }) }
$text = $p.start_ini
if ($existing -and $existing.Count -gt 0) { $text = $text.Replace("[Common]`r`n", "[Common]`r`n" + $existing[0] + "`r`n"); Say 'kept existing Password line (fallback credentials)' }
[IO.File]::WriteAllText($ini, $text, [Text.Encoding]::Default)
Say 'wrote mq4, preset, start ini'
# 4. 編譯（可攜副本裡的 metaeditor，/portable 讓 include 找副本自己的 MQL4）
$log = Join-Path $root ('MQL4\Experts\' + $p.ea_name + '.compile.log')
if (Test-Path -LiteralPath $log) { Remove-Item -LiteralPath $log -Force }
$before = if (Test-Path -LiteralPath $ex4) { (Get-Item -LiteralPath $ex4).LastWriteTimeUtc } else { [datetime]::MinValue }
$me = Join-Path $root 'metaeditor.exe'
$proc = Start-Process -FilePath $me -ArgumentList @('/portable', ('/compile:"' + $mq4 + '"'), ('/log:"' + $log + '"')) -WorkingDirectory $root -PassThru -Wait
$raw = if (Test-Path -LiteralPath $log) { [IO.File]::ReadAllBytes($log) } else { @() }
if ($raw.Length -ge 2 -and $raw[0] -eq 0xFF -and $raw[1] -eq 0xFE) { $lines = Get-Content -LiteralPath $log -Encoding Unicode } elseif ($raw.Length -gt 0) { $lines = Get-Content -LiteralPath $log -Encoding Default } else { $lines = @() }
foreach ($l in $lines) { Say ('log ' + $l) }
$result = ($lines | Where-Object { $_ -match '(\d+)\s+error' } | Select-Object -Last 1)
$ok = $false
if ($result -match '(\d+)\s+error') { $ok = ([int]$Matches[1] -eq 0) }
$after = if (Test-Path -LiteralPath $ex4) { (Get-Item -LiteralPath $ex4).LastWriteTimeUtc } else { [datetime]::MinValue }
if ($ok -and $after -gt $before) { Say 'COMPILE-OK'; exit 0 }
Say ('COMPILE-FAILED exit=' + $proc.ExitCode); exit 4
"""

CREDENTIAL_PS = r"""
$ErrorActionPreference = 'Stop'
$p = [Console]::In.ReadLine() | ConvertFrom-Json
$root = Join-Path $env:USERPROFILE $p.portable_subdir
$ini = Join-Path $root 'config\fxorder-start.ini'
if (-not (Test-Path -LiteralPath $ini)) { throw '先跑 deploy_order_mt4.py 生成啟動設定' }
$lines = @(Get-Content -LiteralPath $ini -Encoding Default | Where-Object { $_ -notlike 'Password=*' })
if ($p.remove) { $out = $lines } else {
  $out = @()
  foreach ($l in $lines) { $out += $l; if ($l -eq '[Common]') { $out += ('Password=' + $p.password) } }
}
[IO.File]::WriteAllText($ini, (($out -join "`r`n") + "`r`n"), [Text.Encoding]::Default)
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls $ini /inheritance:r /grant:r ($me + ':F') | Out-Null
if ($p.remove) { Write-Output 'FXCRED removed' } else { Write-Output 'FXCRED written' }
"""


def session_ps(cfg: OrderMt4Config) -> str:
    sub = ps_quote(cfg.portable_subdir)
    return r"""
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:USERPROFILE SUBDIR
$exe = Join-Path $root 'terminal.exe'
$ini = Join-Path $root 'config\fxorder-start.ini'
if (-not (Test-Path -LiteralPath $exe)) { Write-Output 'FXSESSION missing terminal.exe (run deploy)'; exit 5 }
Get-Process terminal -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe } | ForEach-Object { Write-Output ('FXSESSION killing stale ' + $_.Id); Stop-Process -Id $_.Id -Force }
$proc = Start-Process -FilePath $exe -ArgumentList @('/portable', ('"' + $ini + '"')) -WorkingDirectory $root -PassThru
Write-Output ('FXSESSION started ' + $proc.Id + ' session=' + $proc.SessionId)
$reader = [Console]::In
$task = $reader.ReadLineAsync()
$last = Get-Date
$logDir = Join-Path $root 'logs'
$pos = @{}
$reason = 'eof'
while ($true) {
  if ($proc.HasExited) { Write-Output ('FXSESSION terminal exited ' + $proc.ExitCode); exit 3 }
  if ($task.Wait(1000)) {
    if ($task.Result -eq $null) { $reason = 'eof'; break }
    $last = Get-Date
    $task = $reader.ReadLineAsync()
  } elseif (((Get-Date) - $last).TotalSeconds -gt LEASE) { $reason = 'lease timeout'; break }
  $f = Join-Path $logDir ((Get-Date).ToString('yyyyMMdd') + '.log')
  if (Test-Path -LiteralPath $f) {
    $all = @(Get-Content -LiteralPath $f -Encoding Default)
    $start = if ($pos.ContainsKey($f)) { $pos[$f] } else { 0 }
    for ($i = $start; $i -lt $all.Count; $i++) {
      if ($all[$i] -match '(?i)login|authoriz|failed|FxOrderEA|expert|webrequest|4060') { Write-Output ('FXLOG ' + $all[$i]) }
    }
    $pos[$f] = $all.Count
  }
}
Write-Output ('FXSESSION stopping (' + $reason + ')')
Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
exit 0
""".replace("SUBDIR", sub).replace("LEASE", str(int(cfg.lease_timeout_s)))


def deploy_payload(cfg: OrderMt4Config, *, ea_source: bytes, token: str, dry_run: bool, refresh_install=False,
                   copy_accounts=True, refresh_accounts=False) -> dict:
    return {"install_dir": cfg.install_dir, "source_data_dir": cfg.source_data_dir,
            "portable_subdir": cfg.portable_subdir, "ea_name": EA_NAME,
            "ea_b64": base64.b64encode(ea_source).decode("ascii"), "preset": preset(cfg, token),
            "start_ini": start_ini(cfg), "dry_run": dry_run, "refresh_install": refresh_install,
            "copy_accounts": copy_accounts, "refresh_accounts": refresh_accounts}


def redact(line: str) -> str:
    """遠端輸出進日誌前去掉任何像密碼或令牌的東西。"""
    return re.sub(r"(?i)(password|inptoken|token)\s*[=:].*", r"\1=<redacted>", line)


# ── 會話（服務 mt4-order-demo）────────────────────────
def _status_path() -> Path:
    from ..data import config
    from .routing import gateway_dir
    return gateway_dir(config.settings()) / "mt4order.json"


def _write_status(**kw):
    p = _status_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    kw["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(kw, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def run_session(*, lease_period_s: float = 5.0) -> int:
    """經 SSH 在遠端拉起可攜 terminal.exe 並保持會話。stdin 每 5 秒一行租約；Mac 端停服務 ⟹ stdin EOF ⟹
    遠端腳本結束 terminal.exe（不依賴 Windows OpenSSH 斷線時是否殺子進程）；租約斷超過 lease_timeout_s 也結束。
    退出碼非 0 ⟹ launchd 依服務設定重啟（與 relay-demo 相同）。"""
    from ..data import config
    from ..shadow.hosts import load_hosts
    st = config.settings()
    cfg = load_config(st)
    host = load_hosts(st).get(cfg.host)
    if host is None or not host.enabled:
        raise OrderMt4Error(f"工作站 {cfg.host} 未設定或停用")
    argv = encoded_ps_argv(host, session_ps(cfg), keepalive=True)
    child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             bufsize=0, start_new_session=False)
    stopping = threading.Event()
    state = {"state": "connecting", "pid": os.getpid(), "remote_pid": None, "last_line": None, "login": None}
    _write_status(**state)

    def stop(_s=None, _f=None):
        stopping.set()
        try:
            child.stdin.close()               # 遠端讀到 EOF ⟹ 結束 terminal.exe
        except OSError:
            pass

    old_term, old_int = signal.signal(signal.SIGTERM, stop), signal.signal(signal.SIGINT, stop)

    def lease():
        while not stopping.wait(lease_period_s):
            try:
                child.stdin.write(b"lease\n")
                child.stdin.flush()
            except (OSError, ValueError):
                return

    threading.Thread(target=lease, daemon=True).start()
    try:
        for raw in iter(child.stdout.readline, b""):
            line = redact(raw.decode("utf-8", "replace").rstrip())
            print(line, flush=True)
            state["last_line"] = line[:300]
            m = re.search(r"FXSESSION started (\d+)", line)
            if m:
                state.update(state="running", remote_pid=int(m.group(1)))
            if re.search(r"(?i)login.*failed|authoriz\w* failed|invalid account", line):
                state["login"] = "failed"
            elif re.search(r"(?i)authorized on|login.*success", line):
                state["login"] = "ok"
            _write_status(**state)
        rc = child.wait()
    finally:
        stop()
        deadline = time.time() + 10
        while child.poll() is None and time.time() < deadline:
            time.sleep(0.2)
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
    state.update(state="stopped" if stopping.is_set() else "ended", exit=rc)
    _write_status(**state)
    return 0 if stopping.is_set() else (rc or 1)


def main_session() -> int:
    try:
        return run_session()
    except (OrderMt4Error, OSError, ValueError) as exc:
        sys.stderr.write(f"下單 MT4 會話：{exc}\n")
        return 1
