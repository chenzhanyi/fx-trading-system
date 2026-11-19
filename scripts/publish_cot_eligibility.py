#!/usr/bin/env python3
"""Publish one committed, additive COT eligibility metadata release to a worker.

This deliberately bypasses the desktop/backend updater and its workstation
status smoke.  It only installs one reviewed eligibility artifact and performs
an atomic compare-and-swap of the trusted registry.  No worker code, market
data, or runtime cache is transferred.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fx.data import config
from fx.shadow.hosts import load_hosts
from fx.stratgen.freeze import deps_sha256
from fx.web.optimize_remote import _ps


REGISTRY = ROOT / "config/cot/eligibility-registry.json"
HISTORY = ROOT / "config/cot/eligibility-history"
DEFAULT_PROOF = ROOT / ".cache/chain-20261120/cot-second-wave-444f-proof-frozen.json"
DEFAULT_PROOF_SHA256 = "5e32d2607c493becc180e0dc6bd239fafdb72a9a1aa2cae87182c848c6a1d247"
DEFAULT_PREDECESSOR_SHA256 = "5007e315b3c48d696d85c6b2def256d022bb49eb547f7ef26be7cb841a817d42"
DEFAULT_CANDIDATE_SHA256 = "444f626f5d37d87fe246add08be54872d0bcdd56fd32c908b0605e1180f84918"


class ReleaseError(RuntimeError):
    pass


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _committed(path: Path) -> None:
    rel = path.relative_to(ROOT).as_posix()
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", rel], cwd=ROOT,
                             capture_output=True, text=True)
    if tracked.returncode:
        raise ReleaseError(f"發布來源未納入 Git：{rel}")
    clean = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", rel], cwd=ROOT)
    if clean.returncode:
        raise ReleaseError(f"發布來源與已提交版本不同：{rel}")


def _registry(raw: bytes) -> dict:
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("schema") != "fx-cot-eligibility-registry-v1":
        raise ReleaseError("registry schema 無效")
    body = dict(value)
    expected = body.pop("registry_sha256", None)
    if expected != _sha_bytes(_canonical(body)):
        raise ReleaseError("registry self-hash 不符")
    return value


def validate_release(*, registry_path: Path = REGISTRY, artifact_path: Path | None = None,
                     proof_path: Path = DEFAULT_PROOF, proof_sha256: str = DEFAULT_PROOF_SHA256,
                     predecessor_sha: str = DEFAULT_PREDECESSOR_SHA256,
                     candidate_sha: str = DEFAULT_CANDIDATE_SHA256) -> dict:
    """Validate a committed exact six-key additive release before contacting a worker."""
    artifact_path = artifact_path or HISTORY / f"{candidate_sha}.json"
    for path in (registry_path, artifact_path):
        _committed(path)
        if path.is_symlink() or not path.is_file():
            raise ReleaseError(f"發布檔必須是一般檔案：{path}")
    registry_raw = registry_path.read_bytes()
    registry = _registry(registry_raw)
    artifact_raw = artifact_path.read_bytes()
    artifact = json.loads(artifact_raw)
    body = dict(artifact)
    declared = body.pop("manifest_sha256", None)
    if declared != candidate_sha or _sha_bytes(_canonical(body)) != candidate_sha:
        raise ReleaseError("候選 eligibility artifact self-hash 不符")
    if artifact.get("schema") != "fx-cot-eligibility-v1":
        raise ReleaseError("候選 artifact schema 無效")
    if registry.get("current_manifest_sha256") != candidate_sha:
        raise ReleaseError("tracked registry current 未指向候選 SHA")
    reviewed = registry.get("reviewed_manifest_sha256s")
    if not isinstance(reviewed, list) or candidate_sha not in reviewed or predecessor_sha not in reviewed:
        raise ReleaseError("registry 未保留 predecessor 與 candidate reviewed SHA")
    if len(reviewed) != len(set(reviewed)):
        raise ReleaseError("registry reviewed SHA 有重複")

    predecessor_path = HISTORY / f"{predecessor_sha}.json"
    _committed(predecessor_path)
    previous_raw = predecessor_path.read_bytes()
    previous = json.loads(previous_raw)
    previous_body = dict(previous)
    previous_declared = previous_body.pop("manifest_sha256", None)
    if previous_declared != predecessor_sha or _sha_bytes(_canonical(previous_body)) != predecessor_sha:
        raise ReleaseError("predecessor artifact self-hash 不符")

    proof_raw = proof_path.read_bytes()
    if _sha_bytes(proof_raw) != proof_sha256:
        raise ReleaseError("frozen source proof bytes 與輸入 SHA 不符")
    proof = json.loads(proof_raw)
    if (not isinstance(proof.get("schema"), str)
            or not re.fullmatch(r"fx-cot-[a-z0-9-]+-(?:candidate|supplement)-v1", proof["schema"])
            or proof.get("predecessor_manifest_sha256") != predecessor_sha
            or proof.get("candidate_manifest_sha256") != candidate_sha
            or proof.get("candidate_manifest") != artifact
            or proof.get("candidate_registry_for_review_only") != registry):
        raise ReleaseError("candidate 與 frozen proof/registry 不一致")
    proof_items = proof.get("items")
    if not isinstance(proof_items, list) or not proof_items:
        raise ReleaseError("frozen proof 必須含 source-bound runtime proofs")
    changed = {key for key in previous["entries"]
               if previous["entries"][key] != artifact["entries"].get(key)}
    keys = {row.get("key") for row in proof_items}
    if len(keys) != len(proof_items) or changed != keys or set(previous["entries"]) != set(artifact["entries"]):
        raise ReleaseError("候選只能更新 frozen proof 中列出的既有 key")
    for row in proof_items:
        if not all(row.get(field) is True for field in (
                "source_archive_roundtrip", "verify_binding", "verify_source_binding",
                "native_worker_load", "cot_adapter_query")):
            raise ReleaseError(f"source-bound runtime QA 未全數通過：{row.get('key')}")
        key = row["key"]
        before = previous["entries"][key]
        after = artifact["entries"][key]
        proof_requirements = row.get("requirements")
        if isinstance(proof_requirements, dict):
            proof_requirements = [proof_requirements]
        if (before.get("status") not in {"blocked", "blocked_unverified", "pending", "unverified"}
                or after.get("status") != "verified"
                or after.get("source_fingerprint") != row.get("source_fingerprint")
                or after.get("source_requirement_sha256") != row.get("source_requirement_sha256")
                or after.get("requirements") != proof_requirements):
            raise ReleaseError(f"candidate entry is not a proof-matched additive release: {key}")
    return {"registry": registry, "registry_raw": registry_raw,
            "registry_sha256": _sha_bytes(registry_raw), "artifact": artifact,
            "artifact_raw": artifact_raw, "artifact_sha256": _sha_bytes(artifact_raw),
            "predecessor": previous, "proof": proof, "proof_raw": proof_raw,
            "proof_sha256": proof_sha256, "keys": sorted(keys)}


def _ps_quote(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        raise ValueError("unsafe PowerShell path component")
    return "'" + value + "'"


def _preflight_script(host, expected_current: str, expected_registry_file_sha: str,
                     expected_deps: str) -> str:
    comparison = (f"if ($rawHash -cne '{expected_registry_file_sha}') "
                  "{ throw 'Installed registry changed since the expected baseline' }") if expected_registry_file_sha else ""
    return f"""
$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; $python=Join-Path $root 'runtime\\python.exe'
$registry=Join-Path $root 'config\\cot\\eligibility-registry.json'
if (!(Test-Path -LiteralPath $python -PathType Leaf) -or !(Test-Path -LiteralPath $registry -PathType Leaf)) {{ throw 'COT metadata/backend is not installed' }}
$rawHash=(Get-FileHash -LiteralPath $registry -Algorithm SHA256).Hash.ToLowerInvariant()
{comparison}
Push-Location $root
try {{
 $state=& $python -B -c "import json,pathlib; p=pathlib.Path('config/cot/eligibility-registry.json'); d=json.loads(p.read_text(encoding='utf-8')); print(json.dumps(d,separators=(',',':')))"
 if ($LASTEXITCODE -ne 0) {{ throw 'Cannot read installed COT registry' }}
 $r=$state | ConvertFrom-Json
 if ($r.current_manifest_sha256 -cne '{expected_current}') {{ throw 'Installed eligibility current SHA is not expected predecessor' }}
 if (!($r.reviewed_manifest_sha256s -contains '{expected_current}')) {{ throw 'Installed registry does not review predecessor' }}
 $deps=& $python -B -c "from fx.stratgen.freeze import deps_sha256; print(deps_sha256()['combined'])"
 if ($LASTEXITCODE -ne 0 -or $deps -cne '{expected_deps}') {{ throw 'Installed worker source fingerprint differs' }}
 [ordered]@{{current_manifest_sha256=$r.current_manifest_sha256; registry_file_sha256=$rawHash; source_sha256=$deps; root=$root}} | ConvertTo-Json -Compress
}} finally {{ Pop-Location }}
"""


def _apply_script(host, *, operation_id: str, predecessor_sha: str, candidate_sha: str,
                  expected_before_file_sha: str, artifact_sha: str, registry_sha: str,
                  deps_sha: str) -> str:
    op = _ps_quote(operation_id)
    return f"""
param([string]$Stage)
$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; $python=Join-Path $root 'runtime\\python.exe'
$cfg=Join-Path $root 'config\\cot'; $registry=Join-Path $cfg 'eligibility-registry.json'
$history=Join-Path $cfg 'eligibility-history'; $artifact=Join-Path $history '{candidate_sha}.json'
$recovery=Join-Path (Join-Path $root 'cache\\cot-release-recovery') {op}
foreach ($path in @($root,$cfg,$registry,$history)) {{
 if (Test-Path -LiteralPath $path) {{ $item=Get-Item -LiteralPath $path -Force; if ($item.Attributes -band 'ReparsePoint') {{ throw "Refusing reparse point: $path" }} }}
}}
[IO.Directory]::CreateDirectory($history) | Out-Null; [IO.Directory]::CreateDirectory($recovery) | Out-Null
$lock=Join-Path $cfg 'eligibility-registry.release.lock'; $lockStream=$null
try {{
 try {{ $lockStream=[IO.File]::Open($lock,[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None) }}
 catch {{ throw 'Registry release lock is busy; no files changed' }}
 if (!(Test-Path -LiteralPath $registry -PathType Leaf)) {{ throw 'Installed registry missing' }}
 $before=(Get-FileHash -LiteralPath $registry -Algorithm SHA256).Hash.ToLowerInvariant()
 if ($before -cne '{expected_before_file_sha}') {{ throw 'Registry compare-and-swap baseline changed' }}
 $state=& $python -B -c "import json,pathlib; d=json.loads(pathlib.Path(r'$registry').read_text(encoding='utf-8')); print(json.dumps(d,separators=(',',':')))"
 if ($LASTEXITCODE -ne 0) {{ throw 'Cannot parse installed registry' }}
 $r=$state | ConvertFrom-Json
 if ($r.current_manifest_sha256 -cne '{predecessor_sha}' -or !($r.reviewed_manifest_sha256s -contains '{predecessor_sha}')) {{ throw 'Installed predecessor SHA differs' }}
 $stageArtifact=Join-Path $Stage 'candidate.json'; $stageRegistry=Join-Path $Stage 'registry.json'
 if ((Get-FileHash -LiteralPath $stageArtifact -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{artifact_sha}') {{ throw 'Staged artifact hash mismatch' }}
 if ((Get-FileHash -LiteralPath $stageRegistry -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{registry_sha}') {{ throw 'Staged registry hash mismatch' }}
 $newState=Get-Content -Raw -Encoding UTF8 -LiteralPath $stageRegistry | ConvertFrom-Json
 if ($newState.current_manifest_sha256 -cne '{candidate_sha}') {{ throw 'Candidate registry current SHA mismatch' }}
 foreach ($oldDigest in $r.reviewed_manifest_sha256s) {{ if (!($newState.reviewed_manifest_sha256s -contains $oldDigest)) {{ throw 'Candidate registry drops a reviewed SHA' }} }}
 if (Test-Path -LiteralPath $artifact) {{
   if ((Get-FileHash -LiteralPath $artifact -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{artifact_sha}') {{ throw 'Immutable artifact path already has different bytes' }}
 }} else {{
   $tmpArtifact=Join-Path $history ('.{candidate_sha}.'+[Guid]::NewGuid().ToString('N')+'.tmp')
   [IO.File]::Copy($stageArtifact,$tmpArtifact)
   if ((Get-FileHash -LiteralPath $tmpArtifact -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{artifact_sha}') {{ throw 'Copied artifact hash mismatch' }}
   try {{ [IO.File]::Move($tmpArtifact,$artifact) }} catch {{ if (!(Test-Path -LiteralPath $artifact) -or (Get-FileHash -LiteralPath $artifact -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{artifact_sha}') {{ throw }} }}
 }}
 $recoveryRegistry=Join-Path $recovery 'eligibility-registry.before.json'
 [IO.File]::Copy($registry,$recoveryRegistry,$false)
 $candidate=Join-Path $recovery 'eligibility-registry.candidate.json'
 [IO.File]::Copy($stageRegistry,$candidate,$false)
 if ((Get-FileHash -LiteralPath $recoveryRegistry -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{expected_before_file_sha}') {{ throw 'Recovery copy hash mismatch' }}
 if ((Get-FileHash -LiteralPath $candidate -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{registry_sha}') {{ throw 'Recovery candidate hash mismatch' }}
 $casTemp=Join-Path $cfg ('.eligibility-registry.'+[Guid]::NewGuid().ToString('N')+'.tmp')
 [IO.File]::Copy($candidate,$casTemp)
 if ((Get-FileHash -LiteralPath $registry -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{expected_before_file_sha}') {{ throw 'Registry changed before atomic replacement' }}
 try {{ [IO.File]::Replace($casTemp,$registry,(Join-Path $recovery 'eligibility-registry.replaced-backup.json')) }} finally {{ if (Test-Path -LiteralPath $casTemp) {{ Remove-Item -LiteralPath $casTemp -Force }} }}
 $installed=$false
 try {{
   if ((Get-FileHash -LiteralPath $registry -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{registry_sha}') {{ throw 'Installed registry readback SHA mismatch' }}
   Push-Location $root
   try {{
 $env:FX_COT_DATA_DIR=Join-Path $root 'cache\\cot'
     $smoke=& $python -B -c "from fx.inbox import cot_eligibility as e; import pathlib,json; p=pathlib.Path(r'$registry'); n=e.load_manifest(expected_sha256='{candidate_sha}',registry_path=p); o=e.load_manifest(expected_sha256='{predecessor_sha}',registry_path=p); print(json.dumps({{'current':e.current_eligibility_manifest_sha256(registry_path=p),'new_entries':len(n['entries']),'old_entries':len(o['entries']),'predecessor':'{predecessor_sha}'}},separators=(',',':')))"
     if ($LASTEXITCODE -ne 0) {{ throw 'Native load_manifest readback failed' }}
     $deps=& $python -B -c "from fx.stratgen.freeze import deps_sha256; print(deps_sha256()['combined'])"
     if ($LASTEXITCODE -ne 0 -or $deps -cne '{deps_sha}') {{ throw 'Worker source fingerprint changed during release' }}
   }} finally {{ Pop-Location }}
   $installed=$true
   $reread=$smoke | ConvertFrom-Json
   if ($reread.current -cne '{candidate_sha}' -or $reread.predecessor -cne '{predecessor_sha}' -or $reread.new_entries -ne $reread.old_entries) {{ throw 'Native registry readback did not preserve history' }}
 }} catch {{
   $problem=$_
   if ((Get-FileHash -LiteralPath $registry -Algorithm SHA256).Hash.ToLowerInvariant() -eq '{registry_sha}') {{
     $rollback=Join-Path $cfg ('.eligibility-registry.rollback.'+[Guid]::NewGuid().ToString('N')+'.tmp')
     [IO.File]::Copy($recoveryRegistry,$rollback)
     [IO.File]::Replace($rollback,$registry,(Join-Path $recovery 'eligibility-registry.failed-candidate.json'))
   }}
   throw $problem
 }}
 [ordered]@{{installed=$true; predecessor='{predecessor_sha}'; current='{candidate_sha}'; artifact_sha256='{artifact_sha}'; registry_sha256='{registry_sha}'; worker_source_sha256='{deps_sha}'; recovery_directory=$recovery; artifact=$artifact; smoke=$smoke}} | ConvertTo-Json -Depth 5 -Compress
}} finally {{ if ($lockStream) {{ $lockStream.Dispose(); Remove-Item -LiteralPath $lock -Force -ErrorAction SilentlyContinue }} }}
"""


def publish(host_name: str, *, output: Path, expected_current: str,
            candidate_sha: str, proof_path: Path, proof_sha256: str,
            artifact_path: Path | None = None) -> dict:
    validated = validate_release(artifact_path=artifact_path, proof_path=proof_path,
                                 proof_sha256=proof_sha256, predecessor_sha=expected_current,
                                 candidate_sha=candidate_sha)
    host = load_hosts(config.settings()).get(host_name)
    if host is None or not host.enabled or not host.research_enabled:
        raise ReleaseError(f"未啟用的 research worker：{host_name}")
    expected_deps = deps_sha256()["combined"]
    # Read-only preflight: inspect only the already-installed registry and code fingerprint.
    # Avoid workstation / client status calls, which contend with the running worker service.
    first = _ps(host, _preflight_script(host, expected_current, "", expected_deps),
                timeout=30, check=False)
    if first.returncode:
        raise ReleaseError(f"worker preflight failed: {first.stderr.strip()} {first.stdout.strip()}")
    state = json.loads(first.stdout.strip().splitlines()[-1])
    # The initial read obtains the actual raw registry file SHA, then repeat a strict preflight
    # with that value so an intervening update fails before any upload/write.
    raw_sha = state["registry_file_sha256"]
    check = _ps(host, _preflight_script(host, expected_current, raw_sha, expected_deps),
                timeout=30, check=False)
    if check.returncode:
        raise ReleaseError(f"worker second preflight failed: {check.stderr.strip()} {check.stdout.strip()}")
    state = json.loads(check.stdout.strip().splitlines()[-1])
    operation = "cot-eligibility-" + uuid.uuid4().hex
    stage = ".fx-cot-release-" + uuid.uuid4().hex[:16]
    _ps(host, f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; New-Item -ItemType Directory -Path (Join-Path $root '{stage}') | Out-Null",
        timeout=30, check=True)
    try:
        with tempfile.TemporaryDirectory(prefix="cot-eligibility-release-") as tmp:
            temp = Path(tmp)
            files = [("candidate.json", validated["artifact_raw"]),
                     ("registry.json", validated["registry_raw"])]
            from deploy_windows_client import _upload
            for name, raw in files:
                local = temp / name
                local.write_bytes(raw)
                _upload(host, local, stage)
            script = temp / "apply.ps1"
            script.write_text(_apply_script(
                host, operation_id=operation, predecessor_sha=expected_current,
                candidate_sha=candidate_sha, expected_before_file_sha=raw_sha,
                artifact_sha=validated["artifact_sha256"], registry_sha=validated["registry_sha256"],
                deps_sha=expected_deps), encoding="utf-8-sig")
            _upload(host, script, stage)
            script_sha = _sha_bytes(script.read_bytes())
        applied = _ps(host, f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; $s=Join-Path $root '{stage}\\apply.ps1'; if ((Get-FileHash -LiteralPath $s -Algorithm SHA256).Hash.ToLowerInvariant() -cne '{script_sha}') {{ throw 'publisher script checksum mismatch' }}; powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $s -Stage (Join-Path $root '{stage}'); exit $LASTEXITCODE",
                      timeout=90, check=False)
        if applied.returncode:
            raise ReleaseError(f"worker CAS failed; staging retained at {host.remote_root}/{stage}: {applied.stderr.strip()} {applied.stdout.strip()}")
        result = json.loads(applied.stdout.strip().splitlines()[-1])
        result["preflight"] = state
        result["operation_id"] = operation
        result["stage"] = stage
        result["host"] = host_name
        # Deliberately retain the stage and remote recovery copy as an auditable release receipt.
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                          encoding="utf-8")
        return result
    except Exception:
        # Preserve staged materials and any recovery copy for non-destructive diagnosis.
        raise


def reread_worker_provider(host_name: str, *, proof_path: Path, proof_sha256: str,
                           release_receipt: Path, local_reference: Path,
                           local_reference_sha256: str, output: Path,
                           candidate_sha: str | None = None) -> dict:
    """Re-query the installed worker's native provider and compare six proof rows."""
    proof_raw = proof_path.read_bytes()
    if _sha_bytes(proof_raw) != proof_sha256:
        raise ReleaseError("provider reread proof bytes do not match pinned SHA")
    if _sha_bytes(local_reference.read_bytes()) != local_reference_sha256:
        raise ReleaseError("local provider reference bytes changed")
    release = json.loads(release_receipt.read_text(encoding="utf-8"))
    candidate_sha = candidate_sha or release.get("current")
    if release.get("current") != candidate_sha or release.get("host") != host_name:
        raise ReleaseError("release receipt does not identify the installed candidate/worker")
    stage = release.get("stage")
    if not isinstance(stage, str) or not re.fullmatch(r"\.fx-cot-release-[0-9a-f]{16}", stage):
        raise ReleaseError("release receipt has an invalid staging path")
    host = load_hosts(config.settings()).get(host_name)
    if host is None or not host.enabled or not host.research_enabled:
        raise ReleaseError(f"unavailable research worker: {host_name}")
    deps = release.get("worker_source_sha256")
    state = _ps(host, _preflight_script(host, candidate_sha, release["registry_sha256"], deps),
                timeout=30, check=False)
    if state.returncode:
        raise ReleaseError(f"worker provider preflight failed: {state.stderr.strip()} {state.stdout.strip()}")
    remote_stage = stage
    with tempfile.TemporaryDirectory(prefix="cot-worker-reread-") as tmp:
        local_dir = Path(tmp)
        proof_file = local_dir / "proof.json"
        proof_file.write_bytes(proof_raw)
        verifier_file = local_dir / "verify_cot_provider_evidence.py"
        verifier_file.write_bytes((ROOT / "scripts/verify_cot_provider_evidence.py").read_bytes())
        from deploy_windows_client import _upload
        _upload(host, proof_file, remote_stage)
        _upload(host, verifier_file, remote_stage)
    root = host.powershell_worker_root
    script = f"""
$ErrorActionPreference='Stop'; $root={root}; $python=Join-Path $root 'runtime\\python.exe'; $stageDir=Join-Path $root '{remote_stage}'
$verifier=Join-Path $stageDir 'verify_cot_provider_evidence.py'; $proof=Join-Path $stageDir 'proof.json'; $resultPath=Join-Path $stageDir 'provider-reread.json'
$env:PYTHONPATH=Join-Path $root 'src'; $env:FX_COT_DATA_DIR=Join-Path $root 'cache\\cot'
Push-Location $root
try {{
 & $python -B $verifier $proof --cot-root (Join-Path $root 'cache\\cot') --registry (Join-Path $root 'config\\cot\\eligibility-registry.json') --manifest (Join-Path $root 'config\\cot\\eligibility-history\\{candidate_sha}.json') --output $resultPath
 if ($LASTEXITCODE -ne 0) {{ throw 'Native provider reread failed' }}
 $raw=[IO.File]::ReadAllText($resultPath,[Text.Encoding]::UTF8)
 [ordered]@{{result_sha256=(Get-FileHash -LiteralPath $resultPath -Algorithm SHA256).Hash.ToLowerInvariant(); result=$raw}} | ConvertTo-Json -Compress
}} finally {{ Pop-Location }}
"""
    reread = _ps(host, script, timeout=90, check=False)
    if reread.returncode:
        raise ReleaseError(f"worker COT provider reread failed; artifacts retained at {host.remote_root}/{stage}: {reread.stderr.strip()} {reread.stdout.strip()}")
    envelope = json.loads(reread.stdout.strip().splitlines()[-1])
    remote_report = json.loads(envelope["result"])
    reference = json.loads(local_reference.read_text(encoding="utf-8"))
    if (remote_report.get("schema") != "fx-cot-provider-reread-v1"
            or remote_report.get("input_sha256") != reference.get("input_sha256")
            or remote_report.get("eligibility_manifest_sha256") != candidate_sha
            or remote_report.get("passed") != reference.get("passed")
            or remote_report.get("total") != reference.get("total")
            or _canonical(remote_report.get("items")) != _canonical(reference.get("items"))):
        raise ReleaseError("worker provider rows/decision chains differ from the frozen Mac reread")
    result = {
        "schema": "fx-cot-worker-provider-reread-acceptance-v1", "host": host_name,
        "proof_sha256": proof_sha256, "local_reference_sha256": local_reference_sha256,
        "remote_result_sha256": envelope["result_sha256"],
        "input_sha256": remote_report["input_sha256"], "passed": remote_report["passed"],
        "total": remote_report["total"], "items": remote_report["items"],
        "worker_source_sha256": deps, "registry_sha256": release["registry_sha256"],
        "candidate_manifest_sha256": candidate_sha, "stage": stage,
        "equality": "all per-key row evidence and decision-chain SHA match Mac reference",
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                      encoding="utf-8")
    return result


def _sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="windows-mt4")
    parser.add_argument("--predecessor-sha", default=DEFAULT_PREDECESSOR_SHA256)
    parser.add_argument("--candidate-sha", default=DEFAULT_CANDIDATE_SHA256)
    parser.add_argument("--proof", type=Path, default=DEFAULT_PROOF)
    parser.add_argument("--proof-sha256", default=DEFAULT_PROOF_SHA256)
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--reread-only", action="store_true",
                        help="repeat the frozen provider proof against an already-installed worker")
    parser.add_argument("--release-receipt", type=Path)
    parser.add_argument("--local-reference", type=Path)
    parser.add_argument("--local-reference-sha256")
    parser.add_argument("--output", type=Path, default=ROOT / ".cache/chain-20261120/cot-eligibility-444f-home-release.json")
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args(argv)
    if args.reread_only:
        if not args.release_receipt or not args.local_reference or not args.local_reference_sha256:
            parser.error("--reread-only requires --release-receipt, --local-reference and --local-reference-sha256")
        print(json.dumps(reread_worker_provider(
            args.host, proof_path=args.proof, proof_sha256=args.proof_sha256,
            release_receipt=args.release_receipt, local_reference=args.local_reference,
            local_reference_sha256=args.local_reference_sha256, output=args.output),
            ensure_ascii=False, indent=2))
        return
    validated = validate_release(artifact_path=args.artifact, proof_path=args.proof,
                                 proof_sha256=args.proof_sha256,
                                 predecessor_sha=args.predecessor_sha,
                                 candidate_sha=args.candidate_sha)
    if args.validate_only:
        print(json.dumps({"candidate": args.candidate_sha, "predecessor": args.predecessor_sha,
                          "registry_sha256": _sha_bytes(validated["registry_raw"]),
                          "artifact_sha256": _sha_bytes(validated["artifact_raw"]),
                          "proof_sha256": args.proof_sha256, "keys": validated["keys"]},
                         ensure_ascii=False, indent=2))
        return
    print(json.dumps(publish(args.host, output=args.output, expected_current=args.predecessor_sha,
                             candidate_sha=args.candidate_sha, proof_path=args.proof,
                             proof_sha256=args.proof_sha256, artifact_path=args.artifact),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
