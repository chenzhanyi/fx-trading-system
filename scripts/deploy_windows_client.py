#!/usr/bin/env python3
"""Discover and install the FX Windows workstation client over pinned SSH."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fx.data import config
from fx.shadow.hosts import load_hosts, probe
from fx.stratgen.freeze import deps_sha256


# 面板來源清單同時供 edge 部署與全站比對使用，不包含任何機器設定。
PANEL_SOURCES = (
    ("apps/EdgeExec/FxExec.cs", "FxExec.cs"),
    ("apps/WindowsWorker/FxWorker.cs", "ResearchClient.cs"),
    ("apps/EdgeExec/FxExec.manifest", "FxExec.manifest"),
    ("apps/EdgeExec/build.ps1", "build.ps1"),
)
PANEL_BINARIES = ("FxExec.exe", "FxWorker.exe")


# ── 傳輸層：ssh/scp 連線層失敗（返回 255 等）的有上限重試 ─────────────────────────
# 手機熱點＋Tailscale 下連線常被重置；只有「冪等」的呼叫才重試（見每個呼叫點的 retry= 旗標與註解）。
TRANSPORT_DELAYS = (5, 15, 30, 60)          # 5 次嘗試、4 次退避（5→60 秒）
_CONN_MARKERS = ("connection reset", "timeout, server not responding", "kex_exchange_identification",
                 "connection closed", "connection timed out", "broken pipe", "lost connection",
                 "connection refused", "no route to host")


def scrub_text(text, secrets=()):
    text = text or ""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _transport_failed(result, kind):
    if result.returncode == 255:
        return True
    if kind == "scp" and result.returncode != 0:      # scp 有時把斷線報成 1
        err = (result.stderr or "").lower()
        return any(marker in err for marker in _CONN_MARKERS)
    return False


def run_transport(argv, *, timeout, retry=True, scrub=(), kind="ssh", label="遠端指令"):
    """跑一次 ssh/scp；連線層失敗（255／斷線字樣／逾時）且 retry=True 時退避重試。

    只回傳最後一次的結果（呼叫端自行檢查 returncode）；逾時用盡拋 RuntimeError。
    retry=False 用於「不冪等」的遠端指令：連線層失敗也只跑一次。
    重試提示只含返回碼與已遮蔽的 stderr 首行，不含 argv（不洩漏 EncodedCommand／令牌）。
    """
    attempts = len(TRANSPORT_DELAYS) + 1 if retry else 1
    for n in range(attempts):
        try:
            result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=timeout, check=False)
            failed = _transport_failed(result, kind)
            detail = f"返回碼 {result.returncode}"
            first = scrub_text((result.stderr or "").strip().splitlines()[0] if (result.stderr or "").strip() else "", scrub)
            if first:
                detail += f"：{first[:120]}"
        except subprocess.TimeoutExpired:
            result, failed, detail = None, True, "逾時"
        if not failed:
            return result
        if n == attempts - 1:
            if result is None:
                raise RuntimeError(f"{label} 逾時（已嘗試 {attempts} 次）")
            return result
        delay = TRANSPORT_DELAYS[n]
        print(f"[重試] {label} 連線層失敗（{detail}），{delay} 秒後第 {n + 2}/{attempts} 次嘗試", file=sys.stderr, flush=True)
        time.sleep(delay)
    raise AssertionError("unreachable")


def _run_ps(host, script, *, timeout, retry=True, label="工作站指令"):
    script = "$ProgressPreference='SilentlyContinue'; " + script
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    command = host.command("hostname")
    argv = [*command[:-1], f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"]
    return run_transport(argv, timeout=timeout, retry=retry, label=label)


_STAGE_RE = re.compile(r"\.(?:client-install|client-build)-[0-9a-f]{12}|\.fx-launcher-[0-9a-f]{32}")
_INSTALL_STAGE_RE = re.compile(r"\.client-install-[0-9a-f]{12}")
STALE_INSTALL_AGE_S = 2 * 86400


def is_install_stage_name(name):
    """嚴格匹配 .client-install-<12 位小寫十六進位>（fullmatch：尾隨換行、路徑片段、大小寫變體都不過）。"""
    return isinstance(name, str) and _INSTALL_STAGE_RE.fullmatch(name) is not None


def _assert_stage_name(stage):
    if not isinstance(stage, str) or not _STAGE_RE.fullmatch(stage):
        raise ValueError(f"不合法的暫存目錄名稱：{stage!r}")
    return stage


def install_stage_name(package_digest):
    """安裝暫存目錄名由本機 package 的 sha256 決定：斷線後重跑 push 沿用同一個目錄，才能續傳。"""
    return ".client-install-" + package_digest[:12]


OPERATOR_CMD = r"""@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-Desktop.ps1"
if errorlevel 1 pause
"""

OPERATOR_SCRIPT = r"""$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$exe = Join-Path $root 'FxWorker.exe'
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'FX Workstation Client was not found.' }
$shell = New-Object -ComObject WScript.Shell
foreach ($location in @('DesktopDirectory','Programs','Startup')) {
    $directory = [Environment]::GetFolderPath($location, 'Create')
    if (!$directory) { throw ('Windows directory not available: ' + $location) }
    $shortcut = $shell.CreateShortcut((Join-Path $directory 'FX Workstation Client.lnk'))
    $shortcut.TargetPath = $exe
    $shortcut.WorkingDirectory = $root
    $shortcut.Save()
}
Start-Process -FilePath $exe -WorkingDirectory $root
"""


def discover(host):
    script = f"""
$ErrorActionPreference = 'Stop'
$root = {host.powershell_worker_root}
$framework = Join-Path $env:WINDIR 'Microsoft.NET\\Framework64\\v4.0.30319'
$ErrorActionPreference = 'SilentlyContinue'
$sessions = @(quser.exe 2>$null | ForEach-Object {{ [string]$_ }})
$explorer = @(Get-Process explorer -ErrorAction SilentlyContinue | ForEach-Object {{ $_.SessionId }})
$release = Get-ItemPropertyValue 'HKLM:\\SOFTWARE\\Microsoft\\NET Framework Setup\\NDP\\v4\\Full' -Name Release
$cache = Get-Item -LiteralPath (Join-Path $root 'cache') -Force -ErrorAction SilentlyContinue
$task = Get-ScheduledTask -TaskName 'FX Workstation Client' -ErrorAction SilentlyContinue
[ordered]@{{
    windows_user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    root = $root
    runtime = Test-Path -LiteralPath (Join-Path $root 'runtime\\python.exe') -PathType Leaf
    csc = Test-Path -LiteralPath (Join-Path $framework 'csc.exe') -PathType Leaf
    dotnet_release = $release
    sessions = $sessions
    desktops = $explorer
    cache = [ordered]@{{exists=($null -ne $cache); link_type=$cache.LinkType; target=$cache.Target}}
    task = if ($task) {{ [ordered]@{{state=[string]$task.State; user=$task.Principal.UserId}} }} else {{ $null }}
}} | ConvertTo-Json -Depth 6 -Compress
"""
    response = _run_ps(host, script, timeout=30, label="查詢工作站")   # 唯讀 ⟹ 可重試
    if response.returncode:
        raise RuntimeError(f"{host.id} 查詢失敗（返回碼 {response.returncode}）\n{response.stderr.strip()}")
    return json.loads(response.stdout.strip().splitlines()[-1])


def discover_operator(host, account):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", account):
        raise ValueError("無效的本機 Windows 桌面帳號")
    output = _remote_result(host, f"""
$ErrorActionPreference='Stop'
$root={host.powershell_worker_root}
$name=$env:COMPUTERNAME+'\\{account}'
$sid=([Security.Principal.NTAccount]$name).Translate([Security.Principal.SecurityIdentifier]).Value
$profile=Get-ItemPropertyValue -LiteralPath ('HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\ProfileList\\'+$sid) -Name ProfileImagePath -ErrorAction SilentlyContinue
$acl=Get-Acl -LiteralPath $root
$rules=@($acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) | ForEach-Object {{
    [ordered]@{{sid=$_.IdentityReference.Value; rights=[string]$_.FileSystemRights; type=[string]$_.AccessControlType; inherited=$_.IsInherited; inheritance=[string]$_.InheritanceFlags}}
}})
$desktop=if ($profile) {{ Join-Path $profile 'Desktop' }} else {{ $null }}
$adminFilter = $null
if ($sid.EndsWith('-500')) {{
    $uac = Get-ItemProperty -LiteralPath 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Policies\\System'
    $property = $uac.PSObject.Properties['FilterAdministratorToken']
    if ($property) {{ $adminFilter = $property.Value }}
}}
[ordered]@{{account=$name; sid=$sid; owner=$acl.Owner; root=$root; profile=$profile; desktop=$desktop; desktop_visible=($desktop -and (Test-Path -LiteralPath $desktop -ErrorAction SilentlyContinue)); builtin_admin_filter=$adminFilter; rules=$rules}} | ConvertTo-Json -Depth 6 -Compress
""")
    return json.loads(output.splitlines()[-1])


def grant_operator(host, account):
    operator = discover_operator(host, account)
    sid = operator["sid"]
    if not re.fullmatch(r"S-1-5-21-(?:[0-9]+-){3}[0-9]+", sid):
        raise ValueError("工作站桌面帳號須為已驗證的本機使用者")
    if sid.endswith("-500") and operator["builtin_admin_filter"] in (None, 0) and any(
            rule["sid"] == "S-1-5-32-544" and rule["type"] == "Allow"
            and rule["rights"] == "FullControl" and "ContainerInherit" in rule["inheritance"]
            for rule in operator["rules"]):
        return {"explicit_acl": False, "existing_builtin_admin_access": True, "operator": operator}
    _remote_result(host, f"""
$ErrorActionPreference='Stop'
$root={host.powershell_worker_root}
$current=([Security.Principal.NTAccount]($env:COMPUTERNAME+'\\{account}')).Translate([Security.Principal.SecurityIdentifier]).Value
if ($current -ne '{sid}') {{ throw 'Desktop operator SID changed during validation' }}
icacls.exe $root /grant '*{sid}:(OI)(CI)M'
exit $LASTEXITCODE
""")
    operator = discover_operator(host, account)
    if not any(rule["sid"] == sid and rule["type"] == "Allow" and "Modify" in rule["rights"]
               and "ContainerInherit" in rule["inheritance"] and "ObjectInherit" in rule["inheritance"]
               for rule in operator["rules"]):
        raise RuntimeError("工作站安裝目錄未回報預期的桌面帳號權限")
    return {"explicit_acl": True, "operator": operator}


def _launcher_script(host, sid, stage):
    return f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$root = {host.powershell_worker_root}
foreach ($name in @('Install-Desktop.cmd', 'Install-Desktop.ps1', 'FxWorker.exe')) {{
    if (!(Test-Path -LiteralPath (Join-Path $root $name) -PathType Leaf)) {{ throw "Missing $name in $root" }}
}}
$target = Join-Path $root 'Install-Desktop.cmd'
if ($target -notmatch '^[A-Za-z]:\\\\[A-Za-z0-9_. \\\\-]+$') {{ throw 'Unsupported desktop setup path' }}
$parent = Get-Item -LiteralPath 'C:\\' -Force
if (!$parent.PSIsContainer -or ($parent.Attributes -band 'ReparsePoint')) {{ throw 'Invalid C drive root' }}
$dir = Join-Path $parent.FullName 'FXWorkstation'
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
$rights = @{{'S-1-5-18'='FullControl'; 'S-1-5-32-544'='FullControl'; '{sid}'='ReadAndExecute'}}
$rights[$owner.Value] = 'FullControl'
$acl = New-Object Security.AccessControl.DirectorySecurity
$acl.SetOwner($owner)
$acl.SetAccessRuleProtection($true, $false)
foreach ($id in $rights.Keys) {{
    $principal = [Security.Principal.SecurityIdentifier]$id
    $rule = New-Object Security.AccessControl.FileSystemAccessRule($principal, $rights[$id], 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    $acl.AddAccessRule($rule)
}}
$encoding = [Text.Encoding]::ASCII
$exe = Join-Path $root 'FxWorker.exe'
$cmd = @"
@echo off
setlocal DisableDelayedExpansion
if /i "%~1"=="--check" goto check
call "$target"
exit /b %errorlevel%
:check
if not exist "$target" exit /b 2
if not exist "$root\\Install-Desktop.ps1" exit /b 2
if not exist "$exe" exit /b 2
echo %COMPUTERNAME%
echo $target
echo $exe
exit /b 0
"@
$cmd = $cmd.Replace("`r`n", "`n").Replace("`n", "`r`n") + "`r`n"
$files = @{{'.fx-workstation-launcher'="FX Workstation Launcher 1`r`n"; 'Start.cmd'=$cmd}}
$existing = Get-Item -LiteralPath $dir -Force -ErrorAction SilentlyContinue
if (!$existing) {{
    $stage = Join-Path $parent.FullName '{stage}'
    New-Item -ItemType Directory -Path $stage | Out-Null
    try {{
        Set-Acl -LiteralPath $stage -AclObject $acl
        if (Get-ChildItem -LiteralPath $stage -Force) {{ throw 'Launcher stage must be empty' }}
        foreach ($name in $files.Keys) {{ [IO.File]::WriteAllBytes((Join-Path $stage $name), $encoding.GetBytes($files[$name])) }}
        [IO.Directory]::Move($stage, $dir)
    }} finally {{
        if (Test-Path -LiteralPath $stage) {{
            foreach ($name in $files.Keys) {{
                $file = Join-Path $stage $name
                if (Test-Path -LiteralPath $file -PathType Leaf) {{ Remove-Item -LiteralPath $file -Force }}
            }}
            [IO.Directory]::Delete($stage)
        }}
    }}
}}
$entry = Get-Item -LiteralPath $dir -Force
if (!$entry.PSIsContainer -or ($entry.Attributes -band 'ReparsePoint')) {{ throw 'Unexpected launcher directory type' }}
$actualAcl = Get-Acl -LiteralPath $dir
$identityType = [Security.Principal.SecurityIdentifier]
$rules = @($actualAcl.GetAccessRules($true, $true, $identityType))
if (!$actualAcl.AreAccessRulesProtected -or $actualAcl.GetOwner($identityType).Value -ne $owner.Value -or $rules.Count -ne $rights.Count) {{
    throw 'Unexpected launcher directory permissions'
}}
foreach ($rule in $rules) {{
    $id = $rule.IdentityReference.Value
    $expectedRule = @($acl.GetAccessRules($true, $false, $identityType) | Where-Object {{ $_.IdentityReference.Value -eq $id }})
    if ($expectedRule.Count -ne 1 -or $rule.IsInherited -or $rule.AccessControlType -ne 'Allow' -or
        $rule.FileSystemRights -ne $expectedRule[0].FileSystemRights -or
        $rule.InheritanceFlags -ne $expectedRule[0].InheritanceFlags -or $rule.PropagationFlags -ne 'None') {{
        throw 'Unexpected launcher directory access rule'
    }}
}}
foreach ($name in $files.Keys) {{
    $file = Get-Item -LiteralPath (Join-Path $dir $name) -Force
    if ($file.PSIsContainer -or ($file.Attributes -band 'ReparsePoint')) {{ throw "Unexpected launcher file type: $name" }}
    $actual = [Convert]::ToBase64String([IO.File]::ReadAllBytes($file.FullName))
    $expected = [Convert]::ToBase64String($encoding.GetBytes($files[$name]))
    if ($actual -cne $expected) {{ throw "Unexpected launcher file contents: $name" }}
}}
$panel = Join-Path $root 'FxExec.exe'
$panelLink = $null
if ((Test-Path -LiteralPath $panel -PathType Leaf) -and
    (Test-Path -LiteralPath (Join-Path $root 'config/edge.local.yaml') -PathType Leaf) -and
    (Get-Item -LiteralPath $panel).VersionInfo.ProductName -eq 'FX Integrated Workstation') {{
    $panelLink = Join-Path $dir '外匯工作站.lnk'
    $shell = New-Object -ComObject WScript.Shell
    if (!(Test-Path -LiteralPath $panelLink)) {{
        $shortcut = $shell.CreateShortcut($panelLink)
        $shortcut.TargetPath = $panel
        $shortcut.WorkingDirectory = $root
        $shortcut.Description = '外匯工作站 · 行情總覽與研究任務'
        $shortcut.IconLocation = $panel + ',0'
        $shortcut.Save()
    }}
    $entry = Get-Item -LiteralPath $panelLink -Force
    if ($entry.PSIsContainer -or ($entry.Attributes -band 'ReparsePoint')) {{ throw 'Invalid panel shortcut' }}
    $shortcut = $shell.CreateShortcut($panelLink)
    if ($shortcut.TargetPath -ne $panel -or $shortcut.WorkingDirectory -ne $root -or $shortcut.Arguments) {{
        throw 'Unexpected panel shortcut, left unchanged'
    }}
}}
[ordered]@{{launcher=(Join-Path $dir 'Start.cmd'); panel=$panelLink; target=$target; created=(!$existing); operator_sid='{sid}'}} | ConvertTo-Json -Compress
"""


def launcher(host, account):
    sid = discover_operator(host, account)["sid"]
    if not re.fullmatch(r"S-1-5-21-(?:[0-9]+-){3}[0-9]+", sid):
        raise ValueError("工作站桌面帳號須為已驗證的本機使用者")
    stage = ".fx-launcher-" + uuid.uuid4().hex
    _create_stage(host, stage)
    try:
        with tempfile.TemporaryDirectory(prefix="fx-workstation-launcher-") as tmp:
            script = Path(tmp) / "launcher.ps1"
            script.write_text(_launcher_script(host, sid, stage), encoding="utf-8-sig")
            _upload(host, script, stage)
            digest = _sha256(script)
        output = _remote_result(host, f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$root = {host.powershell_worker_root}
$script = Join-Path $root '{stage}\\launcher.ps1'
if ((Get-FileHash -LiteralPath $script -Algorithm SHA256).Hash -ine '{digest}') {{ throw 'Launcher script checksum mismatch' }}
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $script
exit $LASTEXITCODE
""")
    finally:
        _remove_stage(host, stage)
    return json.loads(output.splitlines()[-1])


def _remote_result(host, script, *, timeout=45, retry=True):
    """跑固定 PowerShell 模板。retry=True（預設）只限冪等模板：唯讀、或重跑結果相同（見各呼叫點）。"""
    result = _run_ps(host, script, timeout=timeout, retry=retry)
    if result.returncode:
        output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
        raise RuntimeError(f"{host.id} 工作站指令失敗（返回碼 {result.returncode}）\n{output}")
    return result.stdout.strip()


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def panel_inventory(host):
    """核對磁碟上的共用程式。登入桌面可能仍持有換版前的視窗。"""
    names = [name for _, name in PANEL_SOURCES] + list(PANEL_BINARIES)
    files = ",".join(f"'{name}'" for name in names)
    raw = _remote_result(host, rf"""
$ErrorActionPreference = 'Stop'
$root = {host.powershell_worker_root}
$hashes = @{{}}
foreach ($name in @({files})) {{
    $path = Join-Path $root $name
    if (Test-Path -LiteralPath $path -PathType Leaf) {{
        $hashes[$name] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
    }}
}}
$exe = Join-Path $root 'FxExec.exe'
$link = 'C:\FXWorkstation\外匯工作站.lnk'
$shortcutOK = $false
if (Test-Path -LiteralPath $link -PathType Leaf) {{
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
    $shortcutOK = ($shortcut.TargetPath -eq $exe -and $shortcut.WorkingDirectory -eq $root -and !$shortcut.Arguments)
}}
$integrated = ($hashes['FxExec.exe'] -and (Get-Item -LiteralPath $exe).VersionInfo.ProductName -eq 'FX Integrated Workstation' -and
               (Test-Path -LiteralPath (Join-Path $root 'config\edge.local.yaml') -PathType Leaf))
$desktop = @(Get-Process -Name FxExec,FxWorker -ErrorAction SilentlyContinue | Where-Object {{ $_.SessionId -gt 0 }} |
             ForEach-Object {{ $_.Name }})
@{{hashes=$hashes; shortcut=$shortcutOK; integrated=$integrated; desktop=$desktop}} | ConvertTo-Json -Compress -Depth 3
""")
    return json.loads(raw.splitlines()[-1])


def check_panel_versions(hosts):
    """所有指定站都要有可核實的面板、相同的兩個執行檔和目前的共用來源。"""
    sources = {name: _sha256(ROOT / src) for src, name in PANEL_SOURCES}
    reports, pairs = {}, set()
    for host in hosts:
        try:
            data = panel_inventory(host)
            hashes = data["hashes"]
            if not isinstance(hashes, dict):
                raise ValueError("工作站未回報檔案核對結果")
            mismatch = [name for name, digest in sources.items() if hashes.get(name) != digest]
            pair = tuple(hashes.get(name) for name in PANEL_BINARIES)
            binaries_ok = all(isinstance(h, str) and re.fullmatch(r"[a-f0-9]{64}", h) for h in pair)
            if binaries_ok:
                pairs.add(pair)
            reports[host.id] = {
                "installed": binaries_ok and not mismatch and data["integrated"] is True and data["shortcut"] is True,
                "source_mismatch": mismatch, "shortcut": data["shortcut"], "integrated": data["integrated"],
                "binaries": dict(zip(PANEL_BINARIES, pair)), "desktop": data["desktop"],
            }
        except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
            reports[host.id] = {"installed": False, "error": type(exc).__name__}
    return {"same_installation": len(pairs) == 1 and all(r["installed"] for r in reports.values()), "hosts": reports}


def _backend_sources():
    """Files needed by the COT-aware worker; never include worker caches or market data."""
    sources = set((ROOT / "src" / "fx" / "workstation").rglob("*.py"))
    sources.update({
        ROOT / "src/fx/shadow/resources.py",
        ROOT / "src/fx/shadow/worker.py",
        ROOT / "src/fx/shadow/runner.py",
        ROOT / "src/fx/strategies/loader.py",
        ROOT / "src/fx/genflow/state.py",
        ROOT / "src/fx/stratgen/freeze.py",
        ROOT / "src/fx/stratgen/sheet.py",
        ROOT / "src/fx/screen/v2_lineage.py",
        ROOT / "src/fx/screen/v2_rules.py",
    })
    # These packages are loaded transitively by the COT source-binding verifier.
    sources.update((ROOT / "src" / "fx" / "data").glob("*.py"))
    # 引擎本體（DEP_FILES 及其相依）也要一起更新：只送上面幾個檔時，工作站的回測引擎停在舊版，
    # 依賴指紋（deps_sha256）與 Mac 不符 ⟹ 永遠「待更新」。整個 src/fx 的 .py 一起送（只有代碼，不含數據／快取／設定）。
    sources.update(p for p in (ROOT / "src" / "fx").rglob("*.py") if "__pycache__" not in p.parts)
    sources.update((ROOT / "src" / "fx" / "inbox").glob("*.py"))
    sources.add(ROOT / "config" / "cot" / "eligibility-registry.json")
    return sorted(path for path in sources if path.is_file())


def _reviewed_eligibility_artifacts():
    from fx.inbox import cot_eligibility

    hashes = sorted({cot_eligibility.current_eligibility_manifest_sha256(),
                     *cot_eligibility.reviewed_eligibility_manifest_sha256s()})
    artifacts = []
    for digest in hashes:
        path = ROOT / "config" / "cot" / "eligibility-history" / f"{digest}.json"
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"缺少已核准的不可變 COT eligibility artifact：{path}")
        manifest = cot_eligibility.load_manifest(expected_sha256=digest)
        if manifest.get("manifest_sha256") != digest:
            raise RuntimeError(f"COT eligibility artifact SHA 名稱不符：{path}")
        artifacts.append((digest, path))
    return artifacts


_ZIP_EPOCH = (2020, 1, 1, 0, 0, 0)


def _zadd(archive, name, data):
    """固定時間戳與權限：同樣內容的 package 位元組完全相同 ⟹ sha256（及安裝目錄名）穩定，斷線後可續傳。"""
    info = zipfile.ZipInfo(name, _ZIP_EPOCH)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    archive.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)


def _package(path, *, install, backend_only=False):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if not backend_only:
            for name in ("FxWorker.cs", "FxWorker.manifest", "build.ps1"):
                _zadd(archive, f"app/{name}", (ROOT / "apps" / "WindowsWorker" / name).read_bytes())
        if install:
            if not backend_only:
                _zadd(archive, "desktop/Install-Desktop.cmd", OPERATOR_CMD.replace("\n", "\r\n"))
                _zadd(archive, "desktop/Install-Desktop.ps1", OPERATOR_SCRIPT)
            sources = (_backend_sources() if backend_only else
                       [*sorted((ROOT / "src" / "fx" / "workstation").rglob("*.py")),
                        ROOT / "src" / "fx" / "shadow" / "resources.py",
                        ROOT / "src" / "fx" / "shadow" / "worker.py"])
            if not any(p.name == "__main__.py" for p in sources):
                raise RuntimeError("工作站客戶端程式尚未完成")
            for source in sources:
                _zadd(archive, source.relative_to(ROOT).as_posix(), source.read_bytes())
            if backend_only:
                archived = []
                for digest, source in _reviewed_eligibility_artifacts():
                    name = f"config/cot/eligibility-history/{digest}.json"
                    _zadd(archive, name, source.read_bytes())
                    archived.append({"path": name, "sha256": _sha256(source)})
                body = {
                    "schema": "fx-windows-cot-backend-package-v1",
                    "sources": [{"path": source.relative_to(ROOT).as_posix(),
                                 "sha256": _sha256(source)} for source in sources],
                    "eligibility_artifacts": archived,
                    "prerequisites": {"worker_cot_root": "cache/cot",
                                      "second_round_extension_manifest_sha256":
                                          "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"},
                    "excluded": ["data/", "cache/", "market data", "worker journals", "settings.yaml"],
                }
                _zadd(archive, "backend-manifest.json",
                      json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")


def _upload_once(host, file, remote, timeout=600):
    """單檔 scp。冪等（覆寫同一路徑）⟹ 連線層失敗可重試；每塊各自重試，失敗只重傳該塊。"""
    result = run_transport(host.upload_command(file, remote), timeout=timeout, kind="scp",
                           label=f"上傳 {Path(file).name}")
    if result.returncode:
        err = (result.stderr or "").strip().splitlines()
        raise RuntimeError(f"{host.id} 上傳 {Path(file).name} 失敗（返回碼 {result.returncode}）"
                           + (f"：{err[-1][:200]}" if err else ""))


_FILE_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}")
CHUNK_SIZE = 128 * 1024


def _remote_chunk_state(host, stage, name):
    """唯讀：遠端暫存目錄裡已有哪些 <name>.NNNNN.part（含 sha256），以及整檔 <name> 的 sha256（鍵 __final__）。"""
    if not _FILE_NAME_RE.fullmatch(name):
        raise ValueError(f"不合法的檔名：{name!r}")
    output = _remote_result(host, f"""
$ErrorActionPreference = 'Stop'
$dir = Join-Path {host.powershell_worker_root} '{_assert_stage_name(stage)}'
$o = [ordered]@{{}}
foreach ($f in @(Get-ChildItem -LiteralPath $dir -File -Filter '{name}.*.part' -ErrorAction SilentlyContinue)) {{
    $o[$f.Name] = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
}}
$t = Join-Path $dir '{name}'
if (Test-Path -LiteralPath $t -PathType Leaf) {{ $o['__final__'] = (Get-FileHash -LiteralPath $t -Algorithm SHA256).Hash.ToLowerInvariant() }}
$o | ConvertTo-Json -Compress
""", timeout=60)
    state = json.loads(output.splitlines()[-1]) if output else {}
    return state if isinstance(state, dict) else {}


def _upload(host, file, stage):
    """上傳到 stage；大於 192 KB 時切成 128 KB 分塊，上傳前先問遠端已有哪些塊（含 sha256），
    只傳缺的或不符的；每塊各自重試。最後遠端核對 SHA 後合併（合併指令冪等：整檔已就緒則跳過）。
    （2026-11-22：出差手機熱點到家裡的直連會丟包，單一 scp 傳幾百 KB 就被 ServerAlive 斷開。）"""
    _assert_stage_name(stage)
    file = Path(file)
    remote = f"{host.remote_root}/{stage}/{file.name}"
    size = file.stat().st_size
    if size <= 192 * 1024:
        _upload_once(host, file, remote)
        return
    whole = _sha256(file)
    state = _remote_chunk_state(host, stage, file.name)
    if state.get("__final__") == whole:
        return                                         # 整檔已在遠端（上次只差後續步驟）
    parts = []
    with tempfile.TemporaryDirectory(prefix="fx-upload-chunks-") as tmp, file.open("rb") as source:
        index = 0
        while block := source.read(CHUNK_SIZE):
            part = Path(tmp) / f"{file.name}.{index:05d}.part"
            digest = hashlib.sha256(block).hexdigest()
            parts.append((part.name, digest))
            if state.get(part.name) != digest:
                part.write_bytes(block)
                _upload_once(host, part, f"{host.remote_root}/{stage}/{part.name}", timeout=300)
                part.unlink()
            index += 1
    listing = ",".join(f"@('{name}','{digest}')" for name, digest in parts)
    _remote_result(host, f"""
$ErrorActionPreference = 'Stop'
$dir = Join-Path {host.powershell_worker_root} '{stage}'
$target = Join-Path $dir '{file.name}'
$want = '{whole}'
$parts = @({listing})
function Get-Sha([string]$path) {{ (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() }}
if (!((Test-Path -LiteralPath $target -PathType Leaf) -and (Get-Sha $target) -eq $want)) {{
    $tmp = $target + '.merge'
    $out = [IO.File]::Open($tmp, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {{ foreach ($p in $parts) {{ $f = Join-Path $dir $p[0]
        if ((Get-Sha $f) -ne $p[1]) {{ throw ('chunk checksum mismatch: ' + $p[0]) }}
        $in = [IO.File]::OpenRead($f); try {{ $in.CopyTo($out) }} finally {{ $in.Dispose() }} }} }} finally {{ $out.Dispose() }}
    if ((Get-Sha $tmp) -ne $want) {{ Remove-Item -LiteralPath $tmp -Force; throw 'uploaded file checksum mismatch' }}
    Move-Item -LiteralPath $tmp -Destination $target -Force
}}
foreach ($p in $parts) {{ $f = Join-Path $dir $p[0]; if (Test-Path -LiteralPath $f) {{ Remove-Item -LiteralPath $f -Force }} }}
""", timeout=300)           # 冪等：整檔已就緒則只清塊；重跑結果相同


def _build_bundle(tmp, *, install, backend_only=False):
    bundle = Path(tmp) / "package.zip"
    _package(bundle, install=install, backend_only=backend_only)
    return bundle, _sha256(bundle)


def _stage_client(host, stage, bundle, digest, *, install, backend_only=False):
    _upload(host, bundle, stage)
    # 冪等：先清掉上次（可能中斷的）解壓目錄再解壓；編譯覆寫同一輸出 ⟹ 整段可重試。
    extract = f"""
$ErrorActionPreference = 'Stop'
$root = {host.powershell_worker_root}
$stage = Join-Path $root '{stage}'
$bundle = Join-Path $stage 'package.zip'
if ((Get-FileHash -LiteralPath $bundle -Algorithm SHA256).Hash -ine '{digest}') {{ throw 'Package checksum mismatch' }}
$package = Join-Path $stage 'package'
if (Test-Path -LiteralPath $package) {{ Remove-Item -LiteralPath $package -Recurse -Force }}
Expand-Archive -LiteralPath $bundle -DestinationPath $package
"""
    if backend_only:
        _remote_result(host, extract)
        return None
    return _remote_result(host, extract + """
$exe = Join-Path $stage 'FxWorker.exe'
$build = Join-Path $package 'app\\build.ps1'
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $build -OutputPath $exe
if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Client build failed' }
(Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLowerInvariant()
""", timeout=90).splitlines()[-1]


def _create_stage(host, stage):
    # -Force：目錄已存在也成功（冪等），不清空內容 ⟹ 續傳時保留已傳的塊
    _remote_result(host, f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; "
                   f"New-Item -ItemType Directory -Force -Path (Join-Path $root '{_assert_stage_name(stage)}') | Out-Null")


def _remove_stage(host, stage):
    # 冪等：不存在即成功；拒絕刪除 reparse point（符號連結／junction）；路徑固定在 remote_root 之下
    _remote_result(host, f"""$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}
$p = Join-Path $root '{_assert_stage_name(stage)}'
$i = Get-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue
if ($i) {{
    if ($i.Attributes -band 'ReparsePoint') {{ throw 'refusing to remove a reparse point' }}
    Remove-Item -LiteralPath $p -Recurse -Force
}}""")


def stale_install_stages(listing, keep, *, now_age_limit=STALE_INSTALL_AGE_S):
    """從遠端回報的目錄清單挑出可刪的舊安裝暫存：名稱嚴格匹配、不是當前、超過 2 天、不是 reparse point。"""
    doomed = []
    for entry in listing if isinstance(listing, list) else []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        age = entry.get("age_s")
        if (is_install_stage_name(name) and name != keep and entry.get("reparse") is False
                and isinstance(age, (int, float)) and not isinstance(age, bool) and age >= now_age_limit):
            doomed.append(name)
    return doomed


def cleanup_stale_stages(host, keep):
    """清掉 remote_root 下超過 2 天、且不是當前安裝的 .client-install-*。盡力而為：回傳 (已刪, 警告)。"""
    removed, warnings = [], []
    try:
        output = _remote_result(host, f"""
$ErrorActionPreference = 'Stop'
$root = {host.powershell_worker_root}
$now = (Get-Date).ToUniversalTime()
$o = @()
foreach ($d in @(Get-ChildItem -LiteralPath $root -Directory -Force -Filter '.client-install-*' -ErrorAction SilentlyContinue)) {{
    $o += [ordered]@{{ name = $d.Name; age_s = [int]($now - $d.LastWriteTimeUtc).TotalSeconds; reparse = [bool]($d.Attributes -band 'ReparsePoint') }}
}}
ConvertTo-Json -InputObject @($o) -Compress
""", timeout=45)
        listing = json.loads(output.splitlines()[-1]) if output else []
    except (RuntimeError, ValueError) as exc:
        return removed, [f"舊暫存清單讀取失敗：{exc}"]
    for name in stale_install_stages(listing, keep):
        try:
            _remove_stage(host, name)
            removed.append(name)
        except (RuntimeError, ValueError) as exc:
            warnings.append(f"{name} 清除失敗：{str(exc).splitlines()[0][:160]}")
    return removed, warnings


def _backend_readiness_code():
    """Read-only import, fingerprint, registry, and pinned-cache readiness check."""
    return '''
import json
import fx.shadow.worker
from fx.stratgen.freeze import deps_sha256
from fx.strategies.loader import REVIEWED_SHADOW_COT_EXTENSION_SHA256, peek_live_cot_head_sha256
from fx.data.cot import CotStore
from fx.data.cot_context import validate_cot_evidence
from fx.data.cot_live import CotLiveStore
from fx.data.cot_extension import CotExtensionStore
from fx.data.cot_prefix import CotWarmupStore
from fx.data.cot_index import verify_current_reports_proof
from fx.data import config
from fx.inbox import cot_eligibility as eligibility

registry = eligibility._read_registry()
reviewed = tuple(registry["reviewed_manifest_sha256s"])
active_sha = registry["current_manifest_sha256"]
active = eligibility.load_manifest(expected_sha256=active_sha)
# Verify every code-reviewed registry artifact, but only require data pins used
# by the active eligibility manifest to be installed on this worker.
reviewed_artifacts = [eligibility.load_manifest(expected_sha256=sha) for sha in reviewed]
root = config.cot_data_dir()
if root.is_symlink() or not root.is_dir():
    raise RuntimeError("worker COT cache root is absent or unsafe")
verified = [entry for entry in active["entries"].values() if entry.get("status") == "verified"]
base_shas = sorted({entry["verification"]["cot_data_manifest_sha256"] for entry in verified})
bases = [CotStore.from_manifest_sha(root, sha) for sha in base_shas]
warmup_shas = sorted({entry["verification"].get("cot_warmup_manifest_sha256") for entry in verified
                      if entry["verification"].get("cot_warmup_manifest_sha256")})
warmups = [CotStore.from_manifest_sha(root, sha) for sha in warmup_shas]
extension = CotStore.from_manifest_sha(root, REVIEWED_SHADOW_COT_EXTENSION_SHA256)
live_heads = [peek_live_cot_head_sha256({
    "cot_data_manifest_sha256": sha,
    "cot_live_feed_id": eligibility._live_feed_id(sha),
}) for sha in base_shas]
print(json.dumps({
    "ok": bool(active and extension and (bases or not verified)),
    "deps": deps_sha256()["combined"],
    "registry_sha256": registry["registry_sha256"],
    "active_eligibility_sha256": active_sha,
    "reviewed_eligibility_count": len(reviewed_artifacts),
    "base_manifest_sha256s": [store.manifest_sha256 for store in bases],
    "warmup_manifest_sha256s": [store.manifest_sha256 for store in warmups],
    "extension_manifest_sha256": extension.manifest_sha256,
    "live_head_sha256s": live_heads,
}, separators=(",", ":")))
'''


def build(host):
    stage = ".client-build-" + uuid.uuid4().hex[:12]
    _create_stage(host, stage)
    try:
        with tempfile.TemporaryDirectory(prefix="fx-workstation-client-") as tmp:
            bundle, digest = _build_bundle(tmp, install=False)
            return {"build_sha256": _stage_client(host, stage, bundle, digest, install=False)}
    finally:
        _remove_stage(host, stage)


def _install_script(digest, expected_deps, *, owner_shortcuts, backend_only=False):
    # The script is uploaded as a file because cmd.exe limits encoded commands.
    backend_smoke_b64 = base64.b64encode(_backend_readiness_code().encode("utf-8")).decode("ascii")
    return rf"""
param([string]$WorkerRoot)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$stage = $PSScriptRoot
$pkg = Join-Path $stage 'package'
$exe = Join-Path $stage 'FxWorker.exe'
$targetExe = Join-Path $WorkerRoot 'FxWorker.exe'
$python = Join-Path $WorkerRoot 'runtime\python.exe'
$backendOnly = {'$true' if backend_only else '$false'}
if ($backendOnly) {{
    if (!(Test-Path -LiteralPath $targetExe -PathType Leaf)) {{ throw 'The desktop client is not installed' }}
}} elseif ((Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ine '{digest}') {{
    throw 'Client checksum mismatch'
}}
$changes = New-Object System.Collections.ArrayList
function Install-File([string]$from, [string]$to) {{
    $dir = Split-Path -Parent $to
    [IO.Directory]::CreateDirectory($dir) | Out-Null
    $temp = Join-Path $dir ('.fx-install-' + [Guid]::NewGuid().ToString('N'))
    $backup = $null
    try {{
        [IO.File]::Copy($from, $temp)
        if ([IO.File]::Exists($to)) {{
            $backup = Join-Path $stage ('backup-' + $changes.Count)
            [IO.File]::Replace($temp, $to, $backup)
        }} else {{
            [IO.File]::Move($temp, $to)
        }}
        $changes.Add(@{{target=$to; backup=$backup}}) | Out-Null
    }} finally {{
        if ([IO.File]::Exists($temp)) {{ [IO.File]::Delete($temp) }}
    }}
}}
$status = $null
$backendReadiness = $null
$smoke = $null
try {{
    $src = Join-Path $pkg 'src'
    foreach ($file in (Get-ChildItem -LiteralPath $src -File -Recurse)) {{
        $relative = $file.FullName.Substring($pkg.Length + 1)
        Install-File $file.FullName (Join-Path $WorkerRoot $relative)
    }}
    $cfg = Join-Path $pkg 'config'
    if (Test-Path -LiteralPath $cfg -PathType Container) {{
        foreach ($file in (Get-ChildItem -LiteralPath $cfg -File -Recurse)) {{
            $relative = $file.FullName.Substring($pkg.Length + 1)
            Install-File $file.FullName (Join-Path $WorkerRoot $relative)
        }}
    }}
    Push-Location -LiteralPath $WorkerRoot
    try {{
        if ($backendOnly) {{
            $env:FX_COT_DATA_DIR = Join-Path $WorkerRoot 'cache\cot'
            $smokeCode = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{backend_smoke_b64}'))
            $env:PYTHONPATH = Join-Path $WorkerRoot 'src'
            $smokePath = Join-Path $stage 'backend-readiness.py'
            [IO.File]::WriteAllText($smokePath, $smokeCode, (New-Object Text.UTF8Encoding($false)))
        }} else {{
            $smokeCode = 'import fx.shadow.worker; from fx.stratgen.freeze import deps_sha256; print(deps_sha256()[''combined''])'
        }}
        if ($backendOnly) {{
            $readinessRaw = & $python -B $smokePath 2>&1 | Out-String
            $readinessExit = $LASTEXITCODE
            $backendReadiness = $null
            try {{ $backendReadiness = ($readinessRaw.Trim() -split "`n")[-1] | ConvertFrom-Json }} catch {{ }}
            if ($readinessExit -ne 0 -or $null -eq $backendReadiness -or $backendReadiness.ok -ne $true -or $backendReadiness.deps -cne '{expected_deps}') {{
                $tail = ($readinessRaw.Trim() -split "`n" | Select-Object -Last 12) -join "`n"
                throw ('Backend COT readiness check failed (exit ' + $readinessExit + ', expected deps {expected_deps}):' + "`n" + $tail)
            }}
        }} else {{
            $deps = & $python -B -c $smokeCode
            if ($LASTEXITCODE -ne 0 -or $deps -cne '{expected_deps}') {{ throw 'Worker dependency fingerprint mismatch' }}
            $status = & $python -B -m fx.workstation --root $WorkerRoot status | ConvertFrom-Json
            if ($LASTEXITCODE -ne 0 -or $status.ok -ne $true) {{ throw 'Client status check failed' }}
        }}
    }} finally {{
        Pop-Location
    }}
    if (!$backendOnly) {{
    $report = Join-Path $stage 'smoke.json'
    $screenshot = Join-Path $stage 'smoke.png'
    $smokeArgs = '--root "' + $WorkerRoot + '" --smoke-test --report "' + $report + '" --screenshot "' + $screenshot + '"'
    $smokeProcess = Start-Process -FilePath $exe -WorkingDirectory $WorkerRoot -ArgumentList $smokeArgs -PassThru
    if (!$smokeProcess.WaitForExit(35000)) {{
        $smokeProcess.Kill()
        throw 'Client GUI smoke test timed out'
    }}
    if (Test-Path -LiteralPath $report) {{ $smoke = Get-Content -Raw -Encoding UTF8 -LiteralPath $report | ConvertFrom-Json }}
    if ($smokeProcess.ExitCode -ne 0 -or $smoke.ok -ne $true) {{ throw ('Client GUI smoke test failed: ' + $smoke.error) }}
    Install-File $exe $targetExe
    if ((Get-FileHash -LiteralPath $targetExe -Algorithm SHA256).Hash -ine '{digest}') {{ throw 'Installed client checksum mismatch' }}
    $desktopFiles = Join-Path $pkg 'desktop'
    foreach ($file in (Get-ChildItem -LiteralPath $desktopFiles -File)) {{
        Install-File $file.FullName (Join-Path $WorkerRoot $file.Name)
    }}
    }}
}} catch {{
    $problem = $_
    $rollbackError = $false
    for ($i=$changes.Count-1; $i -ge 0; $i--) {{
        $change = $changes[$i]
        try {{
            if ($change.backup) {{ [IO.File]::Replace($change.backup, $change.target, ($change.backup + '.discard')) }}
            else {{ [IO.File]::Delete($change.target) }}
        }} catch {{ $rollbackError = $true; Write-Warning $_ }}
    }}
    if ($rollbackError) {{ throw ('Automatic rollback incomplete. Backups retained at ' + $stage + '. ' + $problem) }}
    throw $problem
}}

if ($backendOnly) {{
    [ordered]@{{backend_updated=$true; exe=$targetExe; sha256=(Get-FileHash -LiteralPath $targetExe -Algorithm SHA256).Hash.ToLowerInvariant(); readiness=$backendReadiness}} |
        ConvertTo-Json -Depth 6 -Compress
    exit 0
}}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskName = 'FX Workstation Client'
$shortcuts = @()
$notes = @()
if ({'$true' if owner_shortcuts else '$false'}) {{
foreach ($location in @('DesktopDirectory', 'Programs')) {{
    try {{
        $shell = New-Object -ComObject WScript.Shell
        $destination = [Environment]::GetFolderPath($location, 'Create')
        if (!$destination) {{ throw 'User shortcut directory unavailable' }}
        $shortcut = $shell.CreateShortcut((Join-Path $destination ($taskName + '.lnk')))
        $shortcut.TargetPath = $targetExe
        $shortcut.WorkingDirectory = $WorkerRoot
        $shortcut.Save()
        $shortcuts += $location
    }} catch {{ $notes += ($location + ': ' + $_.Exception.Message) }}
}}

$started = $false
$sessions = @()
$startup = $null
try {{
    $action = New-ScheduledTaskAction -Execute $targetExe -WorkingDirectory $WorkerRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
    $principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    $startup = 'interactive_task'
    Start-ScheduledTask -TaskName $taskName
    Start-Sleep -Seconds 2
    $sessions = @(Get-Process -Name 'FxWorker' -ErrorAction SilentlyContinue |
        Where-Object {{ $_.SessionId -gt 0 -and $_.Path -ieq $targetExe }} |
        ForEach-Object {{ $_.SessionId }})
    $started = ((Get-ScheduledTask -TaskName $taskName).State -eq 'Running' -and $sessions.Count -gt 0)
}} catch {{ $notes += ('Task Scheduler: ' + $_.Exception.Message) }}
if (!$startup) {{
    try {{
        $shell = New-Object -ComObject WScript.Shell
        $destination = [Environment]::GetFolderPath('Startup', 'Create')
        if (!$destination) {{ throw 'User startup directory unavailable' }}
        $shortcut = $shell.CreateShortcut((Join-Path $destination ($taskName + '.lnk')))
        $shortcut.TargetPath = $targetExe
        $shortcut.WorkingDirectory = $WorkerRoot
        $shortcut.Save()
        $startup = 'startup_shortcut'
    }} catch {{ $notes += ('Startup: ' + $_.Exception.Message) }}
}}
}} else {{
    $started = $false
    $sessions = @()
    $startup = 'operator_setup'
}}
[ordered]@{{
    exe = $targetExe
    desktop_setup = Join-Path $WorkerRoot 'Install-Desktop.cmd'
    sha256 = '{digest}'
    user = $identity
    shortcuts = $shortcuts
    startup = $startup
    interactive_running = $started
    interactive_sessions = $sessions
    smoke = $smoke
    notes = $notes
}} | ConvertTo-Json -Depth 6 -Compress
"""


def _install_invocation(host, stage, script_digest):
    """執行 install.ps1 的遠端模板（★不冪等 ⟹ 不做傳輸層重試，retry=False）。

    續跑保護：成功時把結果 JSON 寫進 install-result-<腳本摘要>.json；同一暫存目錄再跑時若標記已在，
    直接回放結果而不重裝（連線在安裝完成後才斷＝不重複安裝）。上次未完成而留下的 backup-* 先搬進
    retained-*，免得這次安裝覆寫掉可能還需要的還原資料。"""
    marker = f"install-result-{script_digest[:16]}.json"
    return f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$root = {host.powershell_worker_root}
$stage = Join-Path $root '{stage}'
$script = Join-Path $stage 'install.ps1'
$marker = Join-Path $stage '{marker}'
if (Test-Path -LiteralPath $marker -PathType Leaf) {{ [IO.File]::ReadAllText($marker).Trim(); exit 0 }}
if ((Get-FileHash -LiteralPath $script -Algorithm SHA256).Hash -ine '{script_digest}') {{ throw 'Install script checksum mismatch' }}
$old = @(Get-ChildItem -LiteralPath $stage -File -Filter 'backup-*' -ErrorAction SilentlyContinue)
if ($old.Count -gt 0) {{
    $keep = Join-Path $stage ('retained-' + [DateTime]::UtcNow.ToString('yyyyMMddHHmmss'))
    New-Item -ItemType Directory -Path $keep | Out-Null
    $old | Move-Item -Destination $keep
}}
$lines = @(& powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $script -WorkerRoot $root)
$code = $LASTEXITCODE
$lines | ForEach-Object {{ $_ }}
if ($code -eq 0) {{
    $last = @($lines | Where-Object {{ "$_".Trim() }} | Select-Object -Last 1)
    if ($last.Count -eq 1) {{ [IO.File]::WriteAllText($marker, [string]$last[0], (New-Object Text.UTF8Encoding($false))) }}
}}
exit $code
"""


def install(host, *, owner_shortcuts=True, backend_only=False):
    with tempfile.TemporaryDirectory(prefix="fx-workstation-client-") as tmp:
        bundle, bundle_digest = _build_bundle(tmp, install=True, backend_only=backend_only)
        stage = install_stage_name(bundle_digest)      # 由 package sha256 決定 ⟹ 重跑沿用同一目錄、續傳
        _create_stage(host, stage)
        try:
            executable_digest = _stage_client(host, stage, bundle, bundle_digest, install=True,
                                              backend_only=backend_only)
            script = Path(tmp) / "install.ps1"
            script.write_text(_install_script(executable_digest, deps_sha256()["combined"],
                                              owner_shortcuts=owner_shortcuts, backend_only=backend_only),
                              encoding="utf-8-sig")
            _upload(host, script, stage)
            script_digest = _sha256(script)
            output = _remote_result(host, _install_invocation(host, stage, script_digest),
                                    timeout=120, retry=False)
            result = json.loads(output.splitlines()[-1])
            result["probe"] = (_informational_probe(host) if backend_only
                                else probe(host, timeout=12))
            if not backend_only:
                saved = ROOT / ".cache" / "windows-client" / host.id
                saved.mkdir(parents=True, exist_ok=True)
                for name in ("smoke.json", "smoke.png"):
                    destination = saved / name
                    # 下載只寫本機檔（覆寫）⟹ 冪等，可重試
                    got = run_transport(host.download_command(f"{host.remote_root}/{stage}/{name}", destination),
                                        timeout=30, kind="scp", label=f"下載 {name}")
                    if got.returncode:
                        raise RuntimeError(f"{host.id} 下載 {name} 失敗（返回碼 {got.returncode}）")
                    result[name] = str(destination)
        except Exception:
            # 失敗一律保留暫存目錄：下次 push 以同一 package 摘要找回它、只補傳缺塊；過期的由清理收掉
            print(f"{host.id} 暫存和還原資料保留在 {host.remote_root}/{stage}（重跑會續傳）", file=sys.stderr)
            raise
    # 成功後的清理只是盡力而為：失敗只警告，不讓整個安裝變失敗
    try:
        _remove_stage(host, stage)
    except (RuntimeError, ValueError) as exc:
        print(f"[警告] {host.id} 暫存目錄 {stage} 清除失敗：{str(exc).splitlines()[0][:160]}", file=sys.stderr)
    removed, warnings = cleanup_stale_stages(host, stage)
    if removed:
        print(f"[清理] {host.id} 已刪除超過 2 天的舊安裝暫存 {len(removed)} 個", file=sys.stderr)
    for warning in warnings:
        print(f"[警告] {host.id} {warning}", file=sys.stderr)
    return result


def _informational_probe(host):
    """Collect optional host reachability without making it an install gate."""
    try:
        return probe(host, timeout=12)
    except Exception as exc:
        return {"ok": False, "informational": True,
                "error": f"{type(exc).__name__}: {exc}"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["discover", "operator", "build", "install", "update-backend", "grant-operator", "launcher", "check-ui"])
    parser.add_argument("host", nargs="+")
    parser.add_argument("--desktop-account")
    args = parser.parse_args(argv)
    if args.action in {"operator", "grant-operator", "launcher"} and not args.desktop_account:
        parser.error(f"{args.action} 需要 --desktop-account")
    inventory = load_hosts(config.settings())
    hosts = []
    for name in dict.fromkeys(args.host):
        host = inventory.get(name)
        if host is None or not host.enabled:
            parser.error(f"工作站 {name} 未啟用或未登記")
        hosts.append(host)
    if args.action == "check-ui":
        result = check_panel_versions(hosts)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["same_installation"] else 1
    for host in hosts:
        action = {"discover": discover, "operator": lambda host: discover_operator(host, args.desktop_account),
                  "grant-operator": lambda host: grant_operator(host, args.desktop_account), "build": build,
                  "launcher": lambda host: launcher(host, args.desktop_account),
                  "update-backend": lambda host: install(host, backend_only=True),
                  "install": lambda host: install(host, owner_shortcuts=args.desktop_account is None)}[args.action]
        print(json.dumps({"host": host.id, **action(host)}, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    sys.exit(main())
