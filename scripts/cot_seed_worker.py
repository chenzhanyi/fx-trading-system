#!/usr/bin/env python3
"""首次把 COT 快取種子裝到一台 Windows 工作站（2026-11-22，辦公室工作站開放研究時新增）。

內容與家裡工作站 `cache/cot` 相同的一組不可變檔案：CURRENT.json、live/、pre-*/，以及
現行資格清單用到的 snapshots/<sha>（base、warmup、延伸段）。不含 release-evidence 與
official-originals（那是重建證據用的原件，工作站的自檢與 COT 運行都不讀）。

流程：在 COT 共用工作租約下打包（避免與每週拉取同時寫 live）→ 寫逐檔 SHA 清單 → SFTP 可續傳上傳
→ 遠端解到暫存目錄、核對壓縮檔與逐檔 SHA → 目標 `cache\\cot` 不存在時一次改名就位。
目標已存在就拒絕（不覆蓋）；任何一步失敗都不會留下半套 `cache\\cot`。之後的增量由 cot-sync 服務負責。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from fx.data import config  # noqa: E402
from fx.shadow.hosts import load_hosts  # noqa: E402

APPROVED = ("windows-office",)          # 家裡工作站已有快取；新增目標須明確列入


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def required_paths(cot_root: Path) -> list[Path]:
    """現行資格清單需要的快照＋即時資料＋前置資料，與 deploy 的 backend 自檢所讀範圍一致。"""
    from fx.inbox import cot_eligibility as eligibility
    from fx.strategies.loader import REVIEWED_SHADOW_COT_EXTENSION_SHA256
    registry = eligibility._read_registry()
    active = eligibility.load_manifest(expected_sha256=registry["current_manifest_sha256"])
    verified = [e for e in active["entries"].values() if e.get("status") == "verified"]
    shas = {e["verification"]["cot_data_manifest_sha256"] for e in verified}
    shas |= {e["verification"].get("cot_warmup_manifest_sha256") for e in verified
             if e["verification"].get("cot_warmup_manifest_sha256")}
    shas.add(REVIEWED_SHADOW_COT_EXTENSION_SHA256)
    feeds = {eligibility._live_feed_id(e["verification"]["cot_data_manifest_sha256"]) for e in verified}
    dirs = [cot_root / "snapshots" / s for s in sorted(shas)] + [cot_root / "live" / f for f in sorted(feeds)]
    dirs += sorted(p for p in cot_root.glob("pre-*") if p.is_dir())
    files = [cot_root / "CURRENT.json"]
    for d in dirs:
        if d.is_symlink() or not d.is_dir():
            raise RuntimeError(f"本機 COT 目錄缺少或不安全：{d.relative_to(cot_root)}")
        files += sorted(p for p in d.rglob("*") if p.is_file() and not p.is_symlink() and p.name != ".lock")
    return files


def build_bundle(cot_root: Path, out: Path) -> dict:
    files = required_paths(cot_root)
    manifest = []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path in files:
            rel = path.relative_to(cot_root).as_posix()
            info = zipfile.ZipInfo(rel, (2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, path.read_bytes())
            manifest.append({"path": rel, "sha256": _sha(path), "size": path.stat().st_size})
        z.writestr(zipfile.ZipInfo("SEED-MANIFEST.json", (2020, 1, 1, 0, 0, 0)),
                   json.dumps({"schema": "fx-worker-cot-seed-v1", "files": manifest},
                              ensure_ascii=False, sort_keys=True))
    return {"files": len(manifest), "bytes": sum(m["size"] for m in manifest), "bundle_bytes": out.stat().st_size,
            "bundle_sha256": _sha(out)}


def _remote(host, script: str, timeout: int) -> str:
    from cot_sync_live_head import _run
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return _run([*host.command("hostname")[:-1], "powershell -NoProfile -NonInteractive -EncodedCommand " + encoded],
                timeout=timeout)


def _upload_chunked(host, bundle: Path, remote_dir: str, tmp: Path) -> None:
    """分塊上傳（慢速 Tailscale 中繼上單一大檔容易逾時）：已在遠端且 SHA 正確的塊跳過，每塊重試 3 次。"""
    import subprocess
    from fx.shadow.transfer import split_file
    chunk_dir = tmp / "chunks"
    chunk_dir.mkdir()
    chunks = split_file(bundle, chunk_dir)
    manifest = chunk_dir / "manifest.json"
    manifest.write_text(json.dumps([{"name": c.name, "sha256": h} for c, h in chunks]), encoding="utf-8")
    _remote(host, f"New-Item -ItemType Directory -Force -Path (Join-Path {host.powershell_worker_root} '{remote_dir}') | Out-Null", 120)
    subprocess.run(host.upload_command(manifest, f"{host.remote_root}/{remote_dir}/manifest.json"),
                   check=True, timeout=120, capture_output=True)
    present = set(json.loads(_remote(host, f"""
$ErrorActionPreference='Stop'; $d=Join-Path {host.powershell_worker_root} '{remote_dir}'; $ok=@()
foreach($e in (Get-Content -Raw -LiteralPath (Join-Path $d 'manifest.json') | ConvertFrom-Json)) {{ $f=Join-Path $d $e.name
  if((Test-Path -LiteralPath $f) -and ((Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant() -eq $e.sha256)) {{ $ok += $e.name }} }}
ConvertTo-Json -Compress -InputObject @($ok)""", 300) or "[]"))
    for index, (chunk, _) in enumerate(chunks):
        if chunk.name in present:
            continue
        for attempt in range(6):
            try:
                subprocess.run(host.upload_command(chunk, f"{host.remote_root}/{remote_dir}/{chunk.name}"),
                               check=True, timeout=180, capture_output=True)
                break
            except (subprocess.SubprocessError, OSError):
                if attempt == 5:
                    raise
                import time
                time.sleep(10 * (attempt + 1))
        print(f"上傳 {index + 1}/{len(chunks)}", flush=True)


def install(host, bundle: Path, info: dict, tmp: Path) -> str:
    name = f"cot-seed-{info['bundle_sha256'][:16]}"
    _upload_chunked(host, bundle, name, tmp)
    return _remote(host, f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = {host.powershell_worker_root}
$parts = Join-Path $root '{name}'
$zip = Join-Path $root '{name}.zip'
$out = [IO.File]::Open($zip, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::None)
try {{ foreach($e in (Get-Content -Raw -LiteralPath (Join-Path $parts 'manifest.json') | ConvertFrom-Json)) {{ $part=Join-Path $parts $e.name
  if((Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash.ToLowerInvariant() -ne $e.sha256) {{ throw 'chunk checksum mismatch' }}
  $in=[IO.File]::OpenRead($part); try {{ $in.CopyTo($out) }} finally {{ $in.Dispose() }} }} }} finally {{ $out.Dispose() }}
$target = Join-Path $root 'cache\\cot'
if (Test-Path -LiteralPath $target) {{ throw 'cache\\cot already exists; refusing to overwrite' }}
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne '{info['bundle_sha256']}') {{ throw 'seed bundle checksum mismatch' }}
$stage = Join-Path $root ('cache\\cs-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))   # 短名：Windows Server 2016 路徑上限 260 字元
try {{
    Expand-Archive -LiteralPath $zip -DestinationPath $stage
    $m = Get-Content -Raw -LiteralPath (Join-Path $stage 'SEED-MANIFEST.json') | ConvertFrom-Json
    $n = 0
    foreach ($f in $m.files) {{
        $p = Join-Path $stage ($f.path -replace '/', '\\')
        if ((Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLowerInvariant() -ne $f.sha256) {{ throw ('file checksum mismatch: ' + $f.path) }}
        $n++
    }}
    if ($n -ne {info['files']}) {{ throw 'seed file count mismatch' }}
    Remove-Item -LiteralPath (Join-Path $stage 'SEED-MANIFEST.json')
    Move-Item -LiteralPath $stage -Destination $target
}} catch {{
    if (Test-Path -LiteralPath $stage) {{ Remove-Item -LiteralPath $stage -Recurse -Force }}
    throw
}} finally {{
    Remove-Item -LiteralPath $zip -ErrorAction SilentlyContinue
}}
Remove-Item -LiteralPath $parts -Recurse -Force -ErrorAction SilentlyContinue
Write-Output ('installed ' + $n + ' files')
""", timeout=1800)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=APPROVED)
    parser.add_argument("--dry-run", action="store_true", help="只打包並列出大小，不上傳")
    args = parser.parse_args(argv)
    host = load_hosts(config.settings())[args.host]
    if not host.enabled or not host.research_enabled:
        raise SystemExit(f"{args.host} 未啟用研究運算，不裝 COT 快取")
    from fx.operations.work_lease import work_lease
    cot_root = config.cot_data_dir()
    with tempfile.TemporaryDirectory(prefix="cot-seed-", dir=ROOT / ".cache") as tmp:
        bundle = Path(tmp) / "seed.zip"
        with work_lease(ROOT, blocking=True):
            info = build_bundle(cot_root, bundle)
        print(json.dumps(info, ensure_ascii=False))
        if args.dry_run:
            return 0
        print(install(host, bundle, info, Path(tmp)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
