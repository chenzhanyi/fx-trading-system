"""無介面下單 MT4（Windows 工作站 windows-mt4）：可攜副本、部署、會話（服務 mt4-order-demo）。

拓撲：mt4ssh 帳戶下的 ``%USERPROFILE%\\fx-order-mt4``（安裝目錄的可攜副本，``terminal.exe /portable``），與 Administer
桌面上原有的終端（只讀行情 EA）完全隔離。下單 EA 的 WebRequest 走本機 ``http://127.0.0.1``（relay-demo 的 http80_relay），
到 Mac 的下單網關。

遠端呼叫的規則（2026-11-30 在 windows-mt4 實測後定）：
- **不用 stdin**：mt4ssh 的 OpenSSH 會話裡，PowerShell 讀 stdin 會卡死（``[Console]::In``、``OpenStandardInput``），
  ``$input`` 要等 EOF 才給。所以每次遠端呼叫的 stdin 都是 DEVNULL。
- **腳本與資料都走檔案**：``Host.upload_command`` 把 .ps1 與資料檔上傳到 ``.fx-shadow-worker/order-mt4/tmp/``（相對家目錄），
  再執行 ``powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <路徑> -參數 值``（參數全部過
  ``Host.command`` 的字元白名單）。含令牌或密碼的資料檔：Mac 端暫存在 0700 的臨時目錄、上傳後立即刪；遠端腳本讀完
  第一件事就刪；tmp 目錄的權限收緊為只有 mt4ssh。
- **斷線不會殺遠端程序**（實測）：會話改成「租約檔 + 看門狗」。start.ps1 用 Start-Process 拉起 terminal.exe 與看門狗
  （兩者脫離 SSH），記 pid 檔；Mac 端每 keepalive_s 秒經一次短 SSH 跑 keepalive.ps1 更新租約時間並讀回存活狀態；
  看門狗發現租約超過 lease_timeout_s 沒更新就結束 terminal 並自我結束；Mac 端停服務時主動跑 stop.ps1。
  啟動前先清掉同路徑的舊 terminal 與舊看門狗，所以任何情況下都不會殘留。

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
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

EA_NAME = "FxOrderEA"
REMOTE_TMP = ".fx-shadow-worker/order-mt4/tmp"          # 相對 mt4ssh 家目錄（scp 用正斜線）
SAFE_WIN_PATH = re.compile(r"[A-Za-z]:\\[A-Za-z0-9 _.()\\-]+")
SAFE_SUBDIR = re.compile(r"[A-Za-z0-9_.-]{1,64}")
SCRIPT_NAME = re.compile(r"[a-z]+\.ps1")
DATA_NAME = re.compile(r"data-[0-9a-f]{16}\.json")
PS_EXE = ("powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File")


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
    lease_timeout_s: int = 45
    keepalive_s: int = 10


def load_config(settings: dict) -> OrderMt4Config:
    d = ((settings.get("live_gateway") or {}).get("order_mt4") or {})
    try:
        cfg = OrderMt4Config(host=str(d["host"]), install_dir=str(d["install_dir"]),
                             source_data_dir=str(d["source_data_dir"]), portable_subdir=str(d["portable_subdir"]),
                             login=d["login"], server=str(d["server"]), symbol=str(d["symbol"]),
                             period=str(d.get("period", "M1")), ea_url=str(d.get("ea_url", "http://127.0.0.1")),
                             lease_timeout_s=int(d.get("lease_timeout_s", 45)),
                             keepalive_s=int(d.get("keepalive_s", 10)))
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
    if not 3 <= cfg.keepalive_s * 3 <= cfg.lease_timeout_s <= 600:
        raise OrderMt4Error("order_mt4.lease_timeout_s 至少是 keepalive_s 的 3 倍（容許丟兩次保活）")
    if not re.fullmatch(r"https?://[A-Za-z0-9.:-]+", cfg.ea_url):
        raise OrderMt4Error("order_mt4.ea_url 須為 http(s)://主機[:端口]，不帶路徑")
    return cfg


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



# ── 遠端腳本（UTF-8 帶 BOM 上傳，Windows PowerShell 5.1 才認得中文）────────────
# 共用開頭：輸出改 UTF-8（無控制台時可能失敗，忽略）；狀態目錄 = 腳本目錄旁的 state\。
PS_HEAD = r"""
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$base = Split-Path -Parent $PSScriptRoot
$state = Join-Path $base 'state'
New-Item -ItemType Directory -Force -Path $state | Out-Null
function Say([string]$m) { Write-Output $m }
function ReadData([string]$f) {
  $t = [IO.File]::ReadAllText($f, [Text.Encoding]::UTF8)
  Remove-Item -LiteralPath $f -Force
  return ($t | ConvertFrom-Json)
}
function PidOf([string]$name) {
  $f = Join-Path $state $name
  if (Test-Path -LiteralPath $f) { return [int](Get-Content -LiteralPath $f -Raw).Trim() }
  return 0
}
function Alive([int]$id) { return ($id -gt 0) -and ($null -ne (Get-Process -Id $id -ErrorAction SilentlyContinue)) }
"""

LOCKDIR_PS = PS_HEAD + r"""
# tmp 與 state 只給 mt4ssh（含之後新建的檔案）。上傳的檔案由 Mac 端逐個 icacls /reset 改回繼承這裡的權限。
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
# 只改目錄本身，不加 /T：/T 會把已上傳、靠繼承取得權限的 .ps1 剝成空 DACL（(OI)(CI) 不適用於檔案，補不回去）。
foreach ($d in @($PSScriptRoot, $state)) { & icacls $d /inheritance:r /grant:r ($me + ':(OI)(CI)F') /Q | Out-Null }
# 目錄內既有檔案改回繼承目錄的新權限。
Get-ChildItem -LiteralPath $PSScriptRoot -File -ErrorAction SilentlyContinue | ForEach-Object { & icacls $_.FullName /reset /Q | Out-Null }
Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'data-*.json' -ErrorAction SilentlyContinue | Remove-Item -Force
Say 'FXLOCK ok'
"""

DEPLOY_PS = PS_HEAD + r"""
$p = ReadData $args[0]
function DSay([string]$m) { Write-Output ('FXDEPLOY ' + $m) }
$dry = [bool]$p.dry_run
$root = Join-Path $env:USERPROFILE $p.portable_subdir
DSay ('root=' + $root + ' dry_run=' + $dry)
if (-not (Test-Path -LiteralPath (Join-Path $p.install_dir 'terminal.exe'))) { throw ('no terminal.exe in install_dir: ' + $p.install_dir) }
if (-not (Test-Path -LiteralPath (Join-Path $p.install_dir 'metaeditor.exe'))) { throw ('no metaeditor.exe in install_dir: ' + $p.install_dir) }
$running = @(Get-Process terminal -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq (Join-Path $root 'terminal.exe') })
if ($running.Count -gt 0 -and -not $dry) { throw 'portable terminal.exe is running: stop mt4-order-demo first' }
DSay ('portable terminal running=' + $running.Count)
# 1. 可攜副本：頂層檔案 + config、MQL4、Sounds、templates（不碰原安裝、不碰 Administer 的資料目錄）
if (-not (Test-Path -LiteralPath (Join-Path $root 'terminal.exe')) -or $p.refresh_install) {
  DSay ('copy install ' + $p.install_dir + ' -> ' + $root)
  if (-not $dry) {
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    Get-ChildItem -LiteralPath $p.install_dir -File | Copy-Item -Destination $root -Force
    foreach ($d in @('config', 'MQL4', 'Sounds', 'templates')) {
      $src = Join-Path $p.install_dir $d
      if (Test-Path -LiteralPath $src) { Copy-Item -LiteralPath $src -Destination $root -Recurse -Force }
    }
  }
} else { DSay 'install copy present (use --refresh-install to recopy)' }
# 2. 憑據：accounts.dat 原樣複製（只讀來源；不讀內容；只記 sha 前 8 位）
# 新版 MT4（build 14xx）把保存的帳戶存在 config\accounts.ini（加密），舊版是 accounts.dat；有哪個抄哪個。
# servers.ini / server.ini 是伺服器清單（不含憑據），可攜副本沒有它就找不到 Demo02 伺服器。
if ($p.copy_accounts) {
  $found = $false
  foreach ($name in @('accounts.dat', 'accounts.ini', 'servers.ini', 'server.ini')) {
    $acc = Join-Path $p.source_data_dir ('config\' + $name)
    $dst = Join-Path $root ('config\' + $name)
    if (-not (Test-Path -LiteralPath $acc)) { continue }
    if ($name -like 'accounts.*') { $found = $true }
    if ((Test-Path -LiteralPath $dst) -and -not $p.refresh_accounts) { DSay ($name + ' present sha8=' + (Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.Substring(0,8).ToLower()); continue }
    if (-not $dry) {
      New-Item -ItemType Directory -Force -Path (Join-Path $root 'config') | Out-Null
      Copy-Item -LiteralPath $acc -Destination $dst -Force
      DSay ($name + ' copied sha8=' + (Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash.Substring(0,8).ToLower())
    } else { DSay ('would copy ' + $name) }
  }
  if (-not $found) { DSay 'saved accounts not found in source data dir (fallback: setup_order_mt4_credentials.py)' }
}
# 3. EA 源碼、參數預設、啟動設定（不含密碼）
$mq4 = Join-Path $root ('MQL4\Experts\' + $p.ea_name + '.mq4')
$ex4 = Join-Path $root ('MQL4\Experts\' + $p.ea_name + '.ex4')
$set = Join-Path $root ('MQL4\Presets\' + $p.ea_name + '.set')
$ini = Join-Path $root 'config\fxorder-start.ini'
$eaBytes = [Convert]::FromBase64String($p.ea_b64)
$sha = [BitConverter]::ToString((New-Object Security.Cryptography.SHA256Managed).ComputeHash($eaBytes)).Replace('-','').Substring(0,8).ToLower()
DSay ('ea source sha8=' + $sha + ' bytes=' + $eaBytes.Length)
if ($dry) { DSay 'would write mq4, preset, start ini and compile'; DSay 'DRYRUN-OK'; exit 0 }
foreach ($d in @((Split-Path $mq4), (Split-Path $set), (Split-Path $ini))) { New-Item -ItemType Directory -Force -Path $d | Out-Null }
[IO.File]::WriteAllBytes($mq4, $eaBytes)
[IO.File]::WriteAllText($set, $p.preset, [Text.Encoding]::ASCII)
$existing = $null
if (Test-Path -LiteralPath $ini) { $existing = @(Get-Content -LiteralPath $ini -Encoding Default | Where-Object { $_ -like 'Password=*' }) }
$text = $p.start_ini
if ($existing -and $existing.Count -gt 0) { $text = $text.Replace("[Common]`r`n", "[Common]`r`n" + $existing[0] + "`r`n"); DSay 'kept existing Password line (fallback credentials)' }
[IO.File]::WriteAllText($ini, $text, [Text.Encoding]::Default)
DSay 'wrote mq4, preset, start ini'
# 4. 編譯（可攜副本裡的 metaeditor，/portable 讓 include 找副本自己的 MQL4）
$log = Join-Path $root ('MQL4\Experts\' + $p.ea_name + '.compile.log')
if (Test-Path -LiteralPath $log) { Remove-Item -LiteralPath $log -Force }
$before = if (Test-Path -LiteralPath $ex4) { (Get-Item -LiteralPath $ex4).LastWriteTimeUtc } else { [datetime]::MinValue }
$me = Join-Path $root 'metaeditor.exe'
$proc = Start-Process -FilePath $me -ArgumentList @('/portable', ('/compile:"' + $mq4 + '"'), ('/log:"' + $log + '"')) -WorkingDirectory $root -PassThru -Wait
$raw = if (Test-Path -LiteralPath $log) { [IO.File]::ReadAllBytes($log) } else { @() }
if ($raw.Length -ge 2 -and $raw[0] -eq 0xFF -and $raw[1] -eq 0xFE) { $lines = Get-Content -LiteralPath $log -Encoding Unicode } elseif ($raw.Length -gt 0) { $lines = Get-Content -LiteralPath $log -Encoding Default } else { $lines = @() }
foreach ($l in $lines) { DSay ('log ' + $l) }
$result = ($lines | Where-Object { $_ -match '(\d+)\s+error' } | Select-Object -Last 1)
$ok = $false
if ($result -match '(\d+)\s+error') { $ok = ([int]$Matches[1] -eq 0) }
$after = if (Test-Path -LiteralPath $ex4) { (Get-Item -LiteralPath $ex4).LastWriteTimeUtc } else { [datetime]::MinValue }
if ($ok -and $after -gt $before) { DSay 'COMPILE-OK'; exit 0 }
DSay ('COMPILE-FAILED exit=' + $proc.ExitCode); exit 4
"""

CREDENTIAL_PS = PS_HEAD + r"""
$p = ReadData $args[0]
$root = Join-Path $env:USERPROFILE $p.portable_subdir
$ini = Join-Path $root 'config\fxorder-start.ini'
if (-not (Test-Path -LiteralPath $ini)) { throw 'run deploy_order_mt4.py first (no start ini)' }
$lines = @(Get-Content -LiteralPath $ini -Encoding Default | Where-Object { $_ -notlike 'Password=*' })
if ($p.remove) { $out = $lines } else {
  $out = @()
  foreach ($l in $lines) { $out += $l; if ($l -eq '[Common]') { $out += ('Password=' + $p.password) } }
}
$p = $null
[IO.File]::WriteAllText($ini, (($out -join "`r`n") + "`r`n"), [Text.Encoding]::Default)
$out = $null
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls $ini /inheritance:r /grant:r ($me + ':F') | Out-Null
Say 'FXCRED done'
"""

# 會話腳本的參數：-Subdir <副本目錄名> -LeaseS <秒>
STOP_BODY = r"""
function StopAll([string]$why) {
  $exe = Join-Path (Join-Path $env:USERPROFILE $Subdir) 'terminal.exe'
  $killed = @()
  $wd = PidOf 'watchdog.pid'
  if ((Alive $wd) -and ((Get-Process -Id $wd).ProcessName -eq 'powershell')) { Stop-Process -Id $wd -Force; $killed += ('watchdog=' + $wd) }
  Get-Process terminal -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe } | ForEach-Object { Stop-Process -Id $_.Id -Force; $killed += ('terminal=' + $_.Id) }
  foreach ($f in @('lease.txt', 'terminal.pid', 'watchdog.pid')) { Remove-Item -LiteralPath (Join-Path $state $f) -Force -ErrorAction SilentlyContinue }
  Say ('FXSTOP ' + $why + ' ' + ($killed -join ','))
}
"""

START_PS = r"""param([string]$Subdir, [int]$LeaseS)
""" + PS_HEAD + STOP_BODY + r"""
StopAll 'before-start'
$root = Join-Path $env:USERPROFILE $Subdir
$exe = Join-Path $root 'terminal.exe'
$ini = Join-Path $root 'config\fxorder-start.ini'
if (-not (Test-Path -LiteralPath $exe)) { Say 'FXSTART missing terminal.exe (run deploy)'; exit 5 }
[IO.File]::WriteAllText((Join-Path $state 'lease.txt'), [string][DateTime]::UtcNow.Ticks)
$t = Start-Process -FilePath $exe -ArgumentList @('/portable', ('"' + $ini + '"')) -WorkingDirectory $root -PassThru
[IO.File]::WriteAllText((Join-Path $state 'terminal.pid'), [string]$t.Id)
$wdArgs = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', ('"' + (Join-Path $PSScriptRoot 'watchdog.ps1') + '"'), '-Subdir', $Subdir, '-LeaseS', $LeaseS, '-TerminalPid', $t.Id)
$w = Start-Process -FilePath 'powershell.exe' -ArgumentList $wdArgs -WindowStyle Hidden -PassThru
[IO.File]::WriteAllText((Join-Path $state 'watchdog.pid'), [string]$w.Id)
Say ('FXSTART terminal=' + $t.Id + ' watchdog=' + $w.Id + ' session=' + $t.SessionId)
"""

WATCHDOG_PS = r"""param([string]$Subdir, [int]$LeaseS, [int]$TerminalPid)
""" + PS_HEAD + STOP_BODY + r"""
$log = Join-Path $state 'watchdog.log'
function Log([string]$m) { Add-Content -LiteralPath $log -Value ((Get-Date).ToUniversalTime().ToString('s') + 'Z ' + $m) }
Log ('start pid=' + $PID + ' terminal=' + $TerminalPid + ' lease=' + $LeaseS)
while ($true) {
  Start-Sleep -Seconds 5
  if ((PidOf 'watchdog.pid') -ne $PID) { Log 'replaced by a newer watchdog; exit'; exit 0 }
  if (-not (Alive $TerminalPid)) { Log 'terminal exited; exit'; Remove-Item -LiteralPath (Join-Path $state 'watchdog.pid') -Force -ErrorAction SilentlyContinue; exit 0 }
  $lf = Join-Path $state 'lease.txt'
  $age = 1e9
  if (Test-Path -LiteralPath $lf) { $age = ([DateTime]::UtcNow.Ticks - [long](Get-Content -LiteralPath $lf -Raw).Trim()) / 1e7 }
  if ($age -gt $LeaseS) {
    Log ('lease expired age=' + [int]$age + 's; stopping terminal')
    Stop-Process -Id $TerminalPid -Force -ErrorAction SilentlyContinue
    foreach ($f in @('lease.txt', 'terminal.pid', 'watchdog.pid')) { Remove-Item -LiteralPath (Join-Path $state $f) -Force -ErrorAction SilentlyContinue }
    exit 0
  }
}
"""

KEEPALIVE_PS = r"""param([string]$Subdir)
""" + PS_HEAD + r"""
$tp = PidOf 'terminal.pid'
$wp = PidOf 'watchdog.pid'
$ta = Alive $tp
$wa = Alive $wp
$lf = Join-Path $state 'lease.txt'
if ($ta -and $wa) { [IO.File]::WriteAllText($lf, [string][DateTime]::UtcNow.Ticks) }
$o = [ordered]@{ terminal_pid = $tp; terminal_alive = $ta; watchdog_pid = $wp; watchdog_alive = $wa; renewed = ($ta -and $wa) }
Say ('FXKEEP ' + ($o | ConvertTo-Json -Compress))
"""

STOP_PS = r"""param([string]$Subdir)
""" + PS_HEAD + STOP_BODY + r"""
StopAll 'stop'
"""

SCRIPTS = {"lockdir.ps1": LOCKDIR_PS, "deploy.ps1": DEPLOY_PS, "credential.ps1": CREDENTIAL_PS,
           "start.ps1": START_PS, "watchdog.ps1": WATCHDOG_PS, "keepalive.ps1": KEEPALIVE_PS, "stop.ps1": STOP_PS}
SESSION_SCRIPTS = ("lockdir.ps1", "start.ps1", "watchdog.ps1", "keepalive.ps1", "stop.ps1")


# ── 遠端呼叫（stdin 一律 DEVNULL）──────────────────────
def _run_subprocess(argv, timeout):
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


class Remote:
    """一台 Windows 工作站上的 order-mt4 目錄。``run(argv, timeout) -> (rc, 輸出)`` 可注入（測試用）；
    預設實現的 stdin 是 DEVNULL，任何呼叫都不寫 stdin。"""

    def __init__(self, host, *, run=_run_subprocess):
        self.host = host
        self.run = run

    @property
    def win_tmp(self) -> str:
        base = (self.host.remote_home.replace("/", "\\") + "\\") if self.host.remote_home else ""
        return base + REMOTE_TMP.replace("/", "\\")

    def _call(self, argv, timeout):
        rc, out = self.run(argv, timeout)
        return rc, out

    def mkdir(self, timeout=60):
        return self._call(self.host.command("if", "not", "exist", self.win_tmp, "mkdir", self.win_tmp), timeout)

    def upload_text(self, name: str, text: str, *, bom=True, mux=False, timeout=120):
        if not (SCRIPT_NAME.fullmatch(name) or DATA_NAME.fullmatch(name)):
            raise OrderMt4Error(f"遠端檔名不合法：{name}")
        with tempfile.TemporaryDirectory(prefix="fx-order-mt4-") as d:          # 0700；離開即刪
            path = Path(d) / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(text.encode("utf-8-sig" if bom else "utf-8"))
            rc, out = self._call(self.host.upload_command(path, f"{REMOTE_TMP}/{name}", mux=mux), timeout)
        if rc != 0:
            return rc, out
        return self.reset_acl(name, mux=mux)

    def reset_acl(self, name: str, *, mux=False, timeout=60):
        """上傳後必做：Windows OpenSSH 的 scp 按本機 POSIX mode 設 ACL，0600 換算成「空 DACL」（誰都讀不了），
        而且蓋掉了目錄繼承（11-30 實測）。``icacls <檔> /reset`` 把**這一個檔**改回繼承 tmp 目錄的權限
        （tmp 已由 lockdir.ps1 收緊為只給 mt4ssh）；mt4ssh 是檔案擁有者，空 DACL 下仍可改權限。
        只重設單一檔案，不對目錄用 /reset /T——那會連 tmp 自身被收緊的權限一起還原成繼承家目錄。
        不選「本機改 0644 上傳」：那樣遠端會得到所有人可讀的 ACL，含令牌的資料檔在重設前就暴露了。"""
        if not (SCRIPT_NAME.fullmatch(name) or DATA_NAME.fullmatch(name)):
            raise OrderMt4Error(f"遠端檔名不合法：{name}")
        rc, out = self._call(self.host.command("icacls", f"{self.win_tmp}\\{name}", "/reset", "/Q", mux=mux), timeout)
        return rc, out if rc == 0 else f"重設 {name} 權限失敗：{out}"

    def ps(self, name: str, *args: str, mux=False, timeout=120):
        if not SCRIPT_NAME.fullmatch(name):
            raise OrderMt4Error(f"腳本名不合法：{name}")
        return self._call(self.host.command(*PS_EXE, f"{self.win_tmp}\\{name}", *args, mux=mux), timeout)

    def install(self, names, *, timeout=120):
        """建目錄、上傳腳本、收緊權限。任一步失敗即拋錯。"""
        rc, out = self.mkdir()
        if rc not in (0, 1):
            raise OrderMt4Error(f"建遠端目錄失敗（{rc}）：{redact(out)[-300:]}")
        for n in names:
            rc, out = self.upload_text(n, SCRIPTS[n], timeout=timeout)
            if rc != 0:
                raise OrderMt4Error(f"上傳 {n} 失敗（{rc}）：{redact(out)[-300:]}")
        rc, out = self.ps("lockdir.ps1", timeout=timeout)
        if rc != 0 or "FXLOCK ok" not in out:
            raise OrderMt4Error(f"收緊遠端權限失敗（{rc}）：{redact(out)[-300:]}")

    def run_with_data(self, script: str, data: dict, *, timeout=600) -> tuple[int, str]:
        """上傳資料檔（可能含令牌或密碼）→ 執行腳本（腳本讀完即刪）。資料檔名隨機。"""
        name = f"data-{os.urandom(8).hex()}.json"
        rc, out = self.upload_text(name, json.dumps(data), bom=False)
        if rc != 0:
            return rc, out
        return self.ps(script, f"{self.win_tmp}\\{name}", timeout=timeout)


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


def _write_status(state: dict):
    p = _status_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    state = {**state, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def parse_keepalive(out: str) -> dict | None:
    m = re.search(r"FXKEEP (\{.*\})", out)
    if not m:
        return None
    try:
        d = json.loads(m.group(1))
    except ValueError:
        return None
    return d if isinstance(d, dict) and {"terminal_alive", "watchdog_alive", "renewed"} <= set(d) else None


class Session:
    """Mac 端的會話循環：啟動 → 每 keepalive_s 秒保活 → 收到停止就跑 stop.ps1。

    退出碼：0 = 正常停止（已在遠端結束 terminal 與看門狗）；1 = 遠端 terminal 不在了或啟動失敗（launchd 重拉，
    重拉時 start.ps1 先清舊進程）。"""

    def __init__(self, cfg: OrderMt4Config, remote: Remote, *, now=time.time, wait=None, write_status=_write_status):
        self.cfg, self.remote, self.now = cfg, remote, now
        self.stop_event = threading.Event()
        self.wait = wait or self.stop_event.wait
        self.write_status = write_status
        self.state = {"state": "starting", "pid": os.getpid(), "terminal_pid": None, "watchdog_pid": None,
                      "last_keepalive_ok_at": None, "keepalive_failures": 0, "last_error": None}

    def _status(self, **kw):
        self.state.update(kw)
        self.write_status(self.state)

    def stop(self, *_):
        self.stop_event.set()

    def start(self) -> bool:
        self.remote.install(SESSION_SCRIPTS)
        rc, out = self.remote.ps("start.ps1", "-Subdir", self.cfg.portable_subdir, "-LeaseS",
                                 str(int(self.cfg.lease_timeout_s)), timeout=120)
        m = re.search(r"FXSTART terminal=(\d+) watchdog=(\d+)", out)
        print(redact(out.strip()), flush=True)
        if rc != 0 or not m:
            self._status(state="start_failed", last_error=redact(out)[-300:])
            return False
        self._status(state="running", terminal_pid=int(m.group(1)), watchdog_pid=int(m.group(2)),
                     last_keepalive_ok_at=_iso(self.now()), keepalive_failures=0)
        return True

    def keepalive(self) -> bool | None:
        """True = 續租成功；False = 遠端 terminal 已不在（需要重拉）；None = 這次 SSH 失敗（看門狗兜底）。"""
        try:
            rc, out = self.remote.ps("keepalive.ps1", "-Subdir", self.cfg.portable_subdir, mux=True, timeout=30)
        except (subprocess.TimeoutExpired, OSError) as exc:
            rc, out = 255, f"{type(exc).__name__}"
        d = parse_keepalive(out) if rc == 0 else None
        if d is None:
            n = self.state["keepalive_failures"] + 1
            self._status(keepalive_failures=n, last_error=f"保活 SSH 失敗（{rc}）")
            if n == 1 or n % 6 == 0:
                print(f"保活失敗 {n} 次（rc={rc}）；看門狗在 {self.cfg.lease_timeout_s} 秒無租約後結束遠端 terminal",
                      flush=True)
            return None
        if not d["renewed"]:
            self._status(state="remote_down", last_error=f"遠端 terminal 存活={d['terminal_alive']}、"
                                                         f"看門狗存活={d['watchdog_alive']}")
            return False
        self._status(state="running", terminal_pid=d["terminal_pid"], watchdog_pid=d["watchdog_pid"],
                     last_keepalive_ok_at=_iso(self.now()), keepalive_failures=0, last_error=None)
        return True

    def shutdown(self):
        try:
            rc, out = self.remote.ps("stop.ps1", "-Subdir", self.cfg.portable_subdir, timeout=60)
        except (subprocess.TimeoutExpired, OSError) as exc:
            rc, out = 255, type(exc).__name__
        print(redact(out.strip()), flush=True)
        ok = rc == 0 and "FXSTOP" in out
        self._status(state="stopped" if ok else "stop_failed",
                     last_error=None if ok else f"停止腳本失敗（{rc}）；看門狗將在 {self.cfg.lease_timeout_s} 秒後兜底")
        return ok

    def run(self) -> int:
        try:
            if not self.start():
                self.shutdown()
                return 1
        except OrderMt4Error as exc:
            self._status(state="start_failed", last_error=str(exc))
            print(f"啟動失敗：{exc}", flush=True)
            return 1
        while not self.wait(self.cfg.keepalive_s):
            if self.stop_event.is_set():
                break
            if self.keepalive() is False:
                self.shutdown()                       # 清掉殘餘（看門狗或 terminal 只剩一個時）
                return 1
        self.shutdown()
        return 0


def run_session() -> int:
    from ..data import config
    from ..shadow.hosts import load_hosts
    from . import routing
    st = config.settings()
    routing.require_mac_owner(st, routing.load(st).account.server)
    cfg = load_config(st)
    host = load_hosts(st).get(cfg.host)
    if host is None or not host.enabled:
        raise OrderMt4Error(f"工作站 {cfg.host} 未設定或停用")
    sess = Session(cfg, Remote(host))
    old_term, old_int = signal.signal(signal.SIGTERM, sess.stop), signal.signal(signal.SIGINT, sess.stop)
    try:
        return sess.run()
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)


def main_session() -> int:
    try:
        return run_session()
    except (OrderMt4Error, OSError, ValueError) as exc:
        sys.stderr.write(f"下單 MT4 會話：{exc}\n")
        return 1
