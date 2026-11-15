"""Install a prebuilt Windows worker runtime over the configured SSH connection."""
from __future__ import annotations

import base64
import re
import subprocess
import tempfile
import zipfile
import json
from pathlib import Path

from ..data.config import ROOT
from .hosts import Host, probe
from .transfer import sha256_file, split_file


def _write_deterministic(archive: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o600 << 16
    archive.writestr(info, data)


def deploy(host: Host, runtime: Path, wheels: Path) -> dict:
    if not host.enabled:
        raise ValueError("工作站已停用")
    if host.python != r"runtime\python.exe":
        raise ValueError("此部署方式使用 runtime\\python.exe")
    if not re.fullmatch(r"\.fx-shadow-worker(?:-[a-z0-9-]+)?", host.remote_root):
        raise ValueError("部署目錄須為使用者目錄下專用的 .fx-shadow-worker 資料夾")
    if not runtime.is_file() or not wheels.is_dir():
        raise ValueError("請提供 Windows 嵌入式 Python ZIP 和 wheel 目錄")
    wheel_files = sorted(wheels.glob("*.whl"))
    if not wheel_files:
        raise ValueError("wheel 目錄沒有套件")
    with tempfile.TemporaryDirectory(prefix="fx-shadow-deploy-") as tmp:
        bundle = Path(tmp) / "worker.zip"
        with zipfile.ZipFile(runtime) as embedded, zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as z:
            for item in embedded.infolist():
                if item.is_dir():
                    continue
                name = Path(item.filename)
                if name.name != item.filename or "\\" in item.filename or ":" in item.filename:
                    raise ValueError("嵌入式 Python ZIP 有非預期路徑")
                data = embedded.read(item)
                if item.filename.endswith("._pth"):
                    data = b"python314.zip\n.\nLib\\site-packages\n..\\src\n"
                _write_deterministic(z, "runtime/" + item.filename, data)
            seen = set()
            for wheel_path in wheel_files:
                with zipfile.ZipFile(wheel_path) as wheel:
                    for item in wheel.infolist():
                        name = Path(item.filename)
                        if item.is_dir() or name.parts[0].endswith(".data"):
                            continue
                        if name.is_absolute() or ".." in name.parts or "\\" in item.filename or ":" in item.filename:
                            raise ValueError("wheel 有非預期路徑")
                        if item.filename in seen:
                            raise ValueError("wheel 含有重複檔案")
                        seen.add(item.filename)
                        _write_deterministic(z, "runtime/Lib/site-packages/" + item.filename, wheel.read(item))
            for p in sorted((ROOT / "src" / "fx").rglob("*.py")):
                _write_deterministic(z, p.relative_to(ROOT).as_posix(), p.read_bytes())
        digest = sha256_file(bundle)
        remote_zip = f"fx-shadow-{digest[:16]}.zip"
        chunk_dir = Path(tmp) / "chunks"
        chunk_dir.mkdir()
        chunks = split_file(bundle, chunk_dir)
        remote_dir = f".fx-shadow-transfer-{digest[:16]}"
        manifest = chunk_dir / "manifest.json"
        manifest.write_text(json.dumps([{"name": f"{i:06d}.part", "sha256": h}
                                        for i, (_, h) in enumerate(chunks)], separators=(",", ":")))
        mkdir_script = f"$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; New-Item -ItemType Directory -Force -Path (Join-Path {host.powershell_home} '{remote_dir}') | Out-Null"
        mkdir_encoded = base64.b64encode(mkdir_script.encode("utf-16-le")).decode("ascii")
        subprocess.run([*host.command("hostname")[:-1], "powershell -NoProfile -NonInteractive -EncodedCommand " + mkdir_encoded], check=True, timeout=30, capture_output=True, encoding="utf-8", errors="replace")
        subprocess.run(host.upload_command(manifest, f"{remote_dir}/manifest.json"), check=True, timeout=30,
                       capture_output=True, encoding="utf-8", errors="replace")
        # Ask the remote PowerShell to report only chunks whose content hash is valid.
        check_script = f"""
$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; $d=Join-Path {host.powershell_home} '{remote_dir}'; $manifest=Get-Content -Raw -LiteralPath (Join-Path $d 'manifest.json') | ConvertFrom-Json; $ok=@()
foreach($entry in $manifest) {{ $f=Join-Path $d $entry.name; if((Test-Path -LiteralPath $f) -and ( (Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant() -eq $entry.sha256)) {{$ok += [int]($entry.name.Substring(0,6))}} }}
ConvertTo-Json -Compress -InputObject @($ok)
"""
        encoded_check = base64.b64encode(check_script.encode("utf-16-le")).decode("ascii")
        check = subprocess.run([*host.command("hostname")[:-1], "powershell -NoProfile -NonInteractive -EncodedCommand " + encoded_check], check=True, timeout=30, capture_output=True, encoding="utf-8", errors="replace")
        try:
            parsed = json.loads((getattr(check, "stdout", "") or "").strip() or "[]")
            present = set(parsed if isinstance(parsed, list) else [parsed])
        except (ValueError, TypeError):
            present = set()
        for index, (chunk, _) in enumerate(chunks):
            if index in present:
                continue
            remote_chunk = f"{remote_dir}/{index:06d}.part"
            for attempt in range(3):
                try:
                    subprocess.run(host.upload_command(chunk, remote_chunk), check=True, timeout=120,
                                   capture_output=True, encoding="utf-8", errors="replace")
                    break
                except (subprocess.SubprocessError, OSError):
                    if attempt == 2:
                        raise
            if (index + 1) % 8 == 0 or index + 1 == len(chunks):
                print(f"部署分塊上傳 {index + 1}/{len(chunks)}")
        # Inputs are a validated relative directory and a digest-derived file name.
        script = f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = {host.powershell_worker_root}
foreach ($name in @('FxWorker.exe','workstation.json','cache-use.json')) {{
    if (Test-Path -LiteralPath (Join-Path $root $name)) {{ exit 69 }}
}}
$zip = Join-Path {host.powershell_home} '{remote_zip}'
$chunkDir = Join-Path {host.powershell_home} '{remote_dir}'
$manifest = Get-Content -Raw -LiteralPath (Join-Path $chunkDir 'manifest.json') | ConvertFrom-Json
$out = [IO.File]::Open($zip, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::None)
try {{ foreach($entry in $manifest) {{ $part=Join-Path $chunkDir $entry.name; if((Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash.ToLowerInvariant() -ne $entry.sha256) {{ throw 'Chunk checksum mismatch' }}; $partStream=[IO.File]::OpenRead($part); try {{$partStream.CopyTo($out)}} finally {{$partStream.Dispose()}} }} }} finally {{$out.Dispose()}}
$stage = $root + '-' + [Guid]::NewGuid().ToString('N')
if ((Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne '{digest}') {{ throw 'Worker package checksum mismatch' }}
Expand-Archive -LiteralPath $zip -DestinationPath $stage
if (Test-Path -LiteralPath (Join-Path $root 'resource-policy.json')) {{ Copy-Item -LiteralPath (Join-Path $root 'resource-policy.json') -Destination (Join-Path $stage 'resource-policy.json') -Force }}
& (Join-Path $stage 'runtime\\python.exe') -c "from fx.shadow.resources import configure_worker; configure_worker(); import fx.shadow.worker, pandas, numpy, pyarrow, yaml"
if ($LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }}
$previous = $root + '-previous-' + [Guid]::NewGuid().ToString('N')
if (Test-Path -LiteralPath $root) {{ Move-Item -LiteralPath $root -Destination $previous }}
try {{ Move-Item -LiteralPath $stage -Destination $root }}
catch {{
    if (Test-Path -LiteralPath $previous) {{ Move-Item -LiteralPath $previous -Destination $root }}
    throw
}}
Remove-Item -LiteralPath $zip
Remove-Item -LiteralPath $chunkDir -Recurse -Force
"""
        command = "powershell -NoProfile -NonInteractive -EncodedCommand " + base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        try:
            subprocess.run([*host.command("hostname")[:-1], command], check=True, timeout=180, capture_output=True,
                           encoding="utf-8", errors="replace")
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 69:
                raise ValueError("工作站已安裝桌面客戶端，請使用 deploy_windows_client.py 原地更新以保留快取及設定") from None
            raise
    result = probe(host, timeout=12)
    from ..stratgen.freeze import deps_sha256
    if (result["status"] != "worker_ready" or result.get("platform") != "Windows"
            or result.get("deps_sha256") != deps_sha256()["combined"]):
        raise ValueError("已傳送工作程式，但工作站握手失敗")
    return result
