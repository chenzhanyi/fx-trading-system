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
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fx.data import config
from fx.shadow.hosts import load_hosts, probe
from fx.stratgen.freeze import deps_sha256
from fx.web.optimize_remote import _ps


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
    response = _ps(host, script, timeout=30, check=False)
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
[ordered]@{{launcher=(Join-Path $dir 'Start.cmd'); target=$target; created=(!$existing); operator_sid='{sid}'}} | ConvertTo-Json -Compress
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
$root = {host.powershell_worker_root}
$script = Join-Path $root '{stage}\\launcher.ps1'
if ((Get-FileHash -LiteralPath $script -Algorithm SHA256).Hash -ine '{digest}') {{ throw 'Launcher script checksum mismatch' }}
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $script
exit $LASTEXITCODE
""")
    finally:
        _remove_stage(host, stage)
    return json.loads(output.splitlines()[-1])


def _remote_result(host, script, *, timeout=45):
    result = _ps(host, script, timeout=timeout, check=False)
    if result.returncode:
        output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
        raise RuntimeError(f"{host.id} 工作站指令失敗（返回碼 {result.returncode}）\n{output}")
    return result.stdout.strip()


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


def _package(path, *, install, backend_only=False):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if not backend_only:
            for name in ("FxWorker.cs", "FxWorker.manifest", "build.ps1"):
                archive.write(ROOT / "apps" / "WindowsWorker" / name, f"app/{name}")
        if install:
            if not backend_only:
                archive.writestr("desktop/Install-Desktop.cmd", OPERATOR_CMD.replace("\n", "\r\n"))
                archive.writestr("desktop/Install-Desktop.ps1", OPERATOR_SCRIPT)
            sources = (_backend_sources() if backend_only else
                       [*sorted((ROOT / "src" / "fx" / "workstation").rglob("*.py")),
                        ROOT / "src" / "fx" / "shadow" / "resources.py",
                        ROOT / "src" / "fx" / "shadow" / "worker.py"])
            if not any(p.name == "__main__.py" for p in sources):
                raise RuntimeError("工作站客戶端程式尚未完成")
            for source in sources:
                archive.write(source, source.relative_to(ROOT).as_posix())
            if backend_only:
                archived = []
                for digest, source in _reviewed_eligibility_artifacts():
                    name = f"config/cot/eligibility-history/{digest}.json"
                    archive.write(source, name)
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
                archive.writestr("backend-manifest.json",
                                 json.dumps(body, ensure_ascii=False, sort_keys=True,
                                            separators=(",", ":")) + "\n")


def _upload_once(host, file, remote, timeout=600):
    import time
    for attempt in range(5):
        try:
            subprocess.run(host.upload_command(file, remote), capture_output=True, check=True, timeout=timeout)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 4:
                raise
            time.sleep(10 * (attempt + 1))


def _upload(host, file, stage):
    """上傳到 stage；大於 192 KB 時切成 128 KB 分塊逐塊重試，遠端核對 SHA 後合併（2026-11-22：
    出差手機熱點到家裡的直連會丟包，單一 scp 傳幾百 KB 就被 ServerAlive 斷開）。"""
    file = Path(file)
    remote = f"{host.remote_root}/{stage}/{file.name}"
    size = file.stat().st_size
    if size <= 192 * 1024:
        _upload_once(host, file, remote)
        return
    chunk_size = 128 * 1024
    parts = []
    with tempfile.TemporaryDirectory(prefix="fx-upload-chunks-") as tmp, file.open("rb") as source:
        index = 0
        while block := source.read(chunk_size):
            part = Path(tmp) / f"{file.name}.{index:05d}.part"
            part.write_bytes(block)
            parts.append((part.name, hashlib.sha256(block).hexdigest()))
            _upload_once(host, part, f"{host.remote_root}/{stage}/{part.name}", timeout=300)
            index += 1
    listing = ",".join(f"@('{name}','{digest}')" for name, digest in parts)
    _remote_result(host, f"""
$ErrorActionPreference = 'Stop'
$dir = Join-Path {host.powershell_worker_root} '{stage}'
$target = Join-Path $dir '{file.name}'
$out = [IO.File]::Open($target, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::None)
try {{ foreach ($p in @({listing})) {{ $f = Join-Path $dir $p[0]
    if ((Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant() -ne $p[1]) {{ throw ('chunk checksum mismatch: ' + $p[0]) }}
    $in = [IO.File]::OpenRead($f); try {{ $in.CopyTo($out) }} finally {{ $in.Dispose() }}; Remove-Item -LiteralPath $f }} }} finally {{ $out.Dispose() }}
if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant() -ne '{_sha256(file)}') {{ throw 'uploaded file checksum mismatch' }}
""", timeout=300)


def _stage_client(host, stage, *, install, backend_only=False):
    with tempfile.TemporaryDirectory(prefix="fx-workstation-client-") as tmp:
        bundle = Path(tmp) / "package.zip"
        _package(bundle, install=install, backend_only=backend_only)
        _upload(host, bundle, stage)
        digest = _sha256(bundle)
    extract = f"""
$ErrorActionPreference = 'Stop'
$root = {host.powershell_worker_root}
$stage = Join-Path $root '{stage}'
$bundle = Join-Path $stage 'package.zip'
if ((Get-FileHash -LiteralPath $bundle -Algorithm SHA256).Hash -ine '{digest}') {{ throw 'Package checksum mismatch' }}
$package = Join-Path $stage 'package'
Expand-Archive -LiteralPath $bundle -DestinationPath $package
"""
    if backend_only:
        _remote_result(host, extract)
        return None
    return _remote_result(host, extract + """
$exe = Join-Path $stage 'FxWorker.exe'
$build = Join-Path $package 'app\\build.ps1'
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $build -OutputPath $exe
if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $exe -PathType Leaf)) {{ throw 'Client build failed' }}
(Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLowerInvariant()
""", timeout=90).splitlines()[-1]


def _create_stage(host, stage):
    _remote_result(host, f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; "
                   f"New-Item -ItemType Directory -Path (Join-Path $root '{stage}') | Out-Null")


def _remove_stage(host, stage):
    _remote_result(host, f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; "
                   f"Remove-Item -LiteralPath (Join-Path $root '{stage}') -Recurse -Force")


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
        return {"build_sha256": _stage_client(host, stage, install=False)}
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


def install(host, *, owner_shortcuts=True, backend_only=False):
    stage = ".client-install-" + uuid.uuid4().hex[:12]
    _create_stage(host, stage)
    invoked = False
    try:
        executable_digest = _stage_client(host, stage, install=True, backend_only=backend_only)
        with tempfile.TemporaryDirectory(prefix="fx-workstation-install-") as tmp:
            script = Path(tmp) / "install.ps1"
            script.write_text(_install_script(executable_digest, deps_sha256()["combined"],
                                              owner_shortcuts=owner_shortcuts, backend_only=backend_only),
                              encoding="utf-8-sig")
            _upload(host, script, stage)
            script_digest = _sha256(script)
        invoked = True
        output = _remote_result(host, f"""
$ErrorActionPreference = 'Stop'
$root = {host.powershell_worker_root}
$script = Join-Path $root '{stage}\\install.ps1'
if ((Get-FileHash -LiteralPath $script -Algorithm SHA256).Hash -ine '{script_digest}') {{ throw 'Install script checksum mismatch' }}
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $script -WorkerRoot $root
exit $LASTEXITCODE
""", timeout=120)
        result = json.loads(output.splitlines()[-1])
        result["probe"] = (_informational_probe(host) if backend_only
                            else probe(host, timeout=12))
        if not backend_only:
            saved = ROOT / ".cache" / "windows-client" / host.id
            saved.mkdir(parents=True, exist_ok=True)
            for name in ("smoke.json", "smoke.png"):
                destination = saved / name
                subprocess.run(host.download_command(f"{host.remote_root}/{stage}/{name}", destination),
                               capture_output=True, check=True, timeout=30)
                result[name] = str(destination)
    except Exception:
        if not invoked:
            _remove_stage(host, stage)
        else:
            print(f"{host.id} 暫存和還原資料保留在 {host.remote_root}/{stage}", file=sys.stderr)
        raise
    _remove_stage(host, stage)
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
    parser.add_argument("action", choices=["discover", "operator", "build", "install", "update-backend", "grant-operator", "launcher"])
    parser.add_argument("host", nargs="+")
    parser.add_argument("--desktop-account")
    args = parser.parse_args(argv)
    if args.action in {"operator", "grant-operator", "launcher"} and not args.desktop_account:
        parser.error(f"{args.action} 需要 --desktop-account")
    inventory = load_hosts(config.settings())
    for name in args.host:
        host = inventory.get(name)
        if host is None or not host.enabled:
            parser.error(f"工作站 {name} 未啟用或未登記")
        action = {"discover": discover, "operator": lambda host: discover_operator(host, args.desktop_account),
                  "grant-operator": lambda host: grant_operator(host, args.desktop_account), "build": build,
                  "launcher": lambda host: launcher(host, args.desktop_account),
                  "update-backend": lambda host: install(host, backend_only=True),
                  "install": lambda host: install(host, owner_shortcuts=args.desktop_account is None)}[args.action]
        print(json.dumps({"host": name, **action(host)}, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
