#!/usr/bin/env python3
"""Incrementally synchronize the trusted Mac COT live HEAD to one home worker.

Only immutable release directories missing from the worker's verified HEAD
prefix are sent. Historical COT snapshots, market data, and worker journals are
never included. ``--follow`` retries transport failures on a fixed interval.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fx.data import config
from fx.data.cot import CotStore
from fx.data.cot_live import CotLiveStore, _canonical, _exclusive_file_lock, feed_id_for_manifest_sha
from fx.shadow.hosts import load_hosts


DEFAULT_BASE_SHA = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
REMOTE_SYNC_HELPER = "cot_sync_live_worker.py"
MIN_FOLLOW_INTERVAL_SECONDS = 900


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _safe_rel(text: str) -> PurePosixPath:
    p = PurePosixPath(text)
    if p.is_absolute() or not p.parts or any(part in {"", ".", ".."} for part in p.parts):
        raise ValueError("unsafe relative path in immutable COT release")
    if p.parts[0].lower() in {"m1", "market", "market-data", "ohlc"}:
        raise ValueError("market data is never part of a COT live delta")
    return p


def _verified_live(root: Path, base_sha: str, feed_id: str, *, head_sha: str | None = None):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("local COT root may not be a symlink")
    root = root.resolve()
    base = CotStore.from_manifest_sha(root, base_sha, verify_sources=True)
    live_root = root / "live" / feed_id
    if live_root.is_symlink():
        raise ValueError("local COT live feed may not be a symlink")
    return base, CotLiveStore(base, live_root, index_sha256=head_sha, _build_index=False)


def build_delta_bundle(root: Path, base_sha: str, feed_id: str, remote_state: dict,
                       bundle_path: Path) -> dict:
    """Build a deterministic, suffix-only archive from a verified ancestor HEAD."""
    if (remote_state.get("base_manifest_sha256") != base_sha
            or remote_state.get("feed_id") != feed_id
            or not re.fullmatch(r"[0-9a-f]{64}", str(remote_state.get("head_sha256", "")))):
        raise ValueError("worker COT state does not match the approved base/feed identity")
    base, local = _verified_live(root, base_sha, feed_id)
    local_head = local._head
    local_releases = local_head["releases"]
    remote_ids = remote_state.get("release_manifest_sha256s")
    if (not isinstance(remote_ids, list) or len(remote_ids) > len(local_releases)
            or remote_state.get("sequence") != len(remote_ids)):
        raise ValueError("worker HEAD is not an ancestor of the current Mac HEAD")
    expected_prefix = [item["manifest_sha256"] for item in local_releases[:len(remote_ids)]]
    if remote_ids != expected_prefix:
        raise ValueError("worker HEAD release sequence is not a prefix of the Mac live feed")
    from_head_sha = remote_state["head_sha256"]
    if len(remote_ids) == len(local_releases):
        if from_head_sha != local.live_manifest_sha256:
            raise ValueError("equal release counts have different live HEAD identities")
        return {"noop": True, "head_sha256": local.live_manifest_sha256,
                "sequence": len(local_releases), "new_release_count": 0,
                "bundle_sha256": None, "bundle_bytes": 0}

    new_releases = local_releases[len(remote_ids):]
    source_payloads: dict[str, bytes] = {}
    inventory = []
    for descriptor in new_releases:
        manifest_rel = _safe_rel(descriptor["manifest"])
        if len(manifest_rel.parts) != 3 or manifest_rel.parts[0] != "releases":
            raise ValueError("release manifest path is outside the expected immutable layout")
        release_id = descriptor["manifest_sha256"]
        if manifest_rel.parts[1] != release_id:
            raise ValueError("release directory does not match its manifest SHA")
        release_dir = root / "live" / feed_id / "releases" / release_id
        if release_dir.is_symlink() or not release_dir.is_dir():
            raise ValueError("Mac COT release directory is missing or unsafe")
        manifest_path = release_dir / "manifest.json"
        if manifest_path.is_symlink():
            raise ValueError("COT release manifest may not be a symlink")
        manifest_raw = manifest_path.read_bytes()
        if _sha(manifest_raw) != release_id:
            raise ValueError("Mac COT release manifest failed its pinned SHA")
        release = json.loads(manifest_raw)
        if (release.get("schema") != "fx-cot-live-release-v1"
                or release.get("report_date") != descriptor.get("report_date")
                or release.get("report_type") != descriptor.get("report_type")
                or release.get("series") != descriptor.get("series")
                or release.get("receipt_sha256") != descriptor.get("receipt_sha256")):
            raise ValueError("Mac COT release manifest differs from its HEAD descriptor")
        members = {f"releases/{release_id}/manifest.json": manifest_raw}
        source_files = release.get("source_files")
        if not isinstance(source_files, dict) or not source_files:
            raise ValueError("COT release does not list its source receipt files")
        for relative, entry in sorted(source_files.items()):
            safe = _safe_rel(relative)
            source = release_dir.joinpath(*safe.parts)
            if source.is_symlink() or not source.is_file():
                raise ValueError(f"pinned COT release source is absent or unsafe: {relative}")
            raw = source.read_bytes()
            if len(raw) != entry.get("size_bytes") or _sha(raw) != entry.get("sha256"):
                raise ValueError(f"pinned COT release source failed SHA/size: {relative}")
            members[f"releases/{release_id}/{safe.as_posix()}"] = raw
        for path, raw in sorted(members.items()):
            source_payloads[path] = raw
            inventory.append({"path": path, "sha256": _sha(raw), "size_bytes": len(raw)})

    target_head_raw = local._head_bytes
    target_head_sha = local.live_manifest_sha256
    metadata = {
        "schema": "fx-cot-live-sync-bundle-v1",
        "base_manifest_sha256": base_sha,
        "feed_id": feed_id,
        "from_head_sha256": from_head_sha,
        "target_head_sha256": target_head_sha,
        "new_release_manifest_sha256s": [item["manifest_sha256"] for item in new_releases],
        "files": inventory,
    }
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(bundle_path, "w") as archive:
        entries = {"bundle.json": _canonical(metadata), "HEAD.json": target_head_raw, **source_payloads}
        for name, raw in sorted(entries.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, raw)
    bundle_raw = bundle_path.read_bytes()
    return {"noop": False, "from_head_sha256": from_head_sha,
            "head_sha256": target_head_sha, "sequence": len(local_releases),
            "new_release_count": len(new_releases), "bundle_sha256": _sha(bundle_raw),
            "bundle_bytes": len(bundle_raw), "file_count": len(inventory)}


def _decode(raw: bytes) -> str:
    """遠端 Windows 的輸出：我們自己的 JSON 是 UTF-8；系統／PowerShell 的錯誤訊息常是 GBK（中文 Windows）。

    舊版用 text=True 一律按 UTF-8 解，遇到 GBK 錯誤訊息就拋 UnicodeDecodeError，
    真正的遠端錯誤反而被蓋掉（菜單欄審查 2026-11-22）。
    """
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _run(command, *, input_text=None, timeout=60):
    try:
        proc = subprocess.run(command, input=None if input_text is None else input_text.encode("utf-8"),
                              capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"remote COT sync command failed: {type(exc).__name__}") from exc
    stdout, stderr = _decode(proc.stdout or b""), _decode(proc.stderr or b"")
    if proc.returncode:
        details = "\n".join(x.strip() for x in (stdout, stderr) if x.strip())
        raise RuntimeError(f"remote COT sync command returned {proc.returncode}: {details[-2000:]}")
    return stdout.strip()


def _remote_head(host, feed_id: str) -> dict:
    # The no-op/read-only preflight is available before the receiver helper is
    # installed. The authenticated SSH channel returns only HEAD/identity JSON.
    live = f"{host.remote_root}\\cache\\cot\\live\\{feed_id}"
    head_path = f"{live}\\HEAD.json"
    identity_path = f"{live}\\IDENTITY.json"
    args = ("powershell.exe", "-NoProfile", "-NonInteractive", "-Command")
    head_text = _run(host.command(*args, "Get-Content", "-LiteralPath", head_path, "-Raw"), timeout=60)
    identity_text = _run(host.command(*args, "Get-Content", "-LiteralPath", identity_path, "-Raw"), timeout=60)
    head = json.loads(head_text)
    identity = json.loads(identity_text)
    if (not isinstance(head, dict) or head.get("schema") != "fx-cot-live-head-v1"
            or not isinstance(head.get("releases"), list)
            or head.get("sequence") != len(head["releases"])
            or identity.get("base_manifest_sha256") != head.get("base_manifest_sha256")
            or identity.get("feed_id") != feed_id):
        raise ValueError("remote COT HEAD/identity readback is malformed or inconsistent")
    canonical_head = _canonical(head)
    head_sha = _sha(canonical_head)
    return {"schema": "fx-cot-live-sync-state-v1", "host_id": host.id,
            "base_manifest_sha256": head["base_manifest_sha256"], "feed_id": feed_id,
            "head_sha256": head_sha, "sequence": head["sequence"],
            "release_manifest_sha256s": [row.get("manifest_sha256") for row in head["releases"]],
            "remote_head_bytes_sha256": head_sha, "readback": "ssh_get_content_head_and_identity"}


def _remote_python(host) -> str:
    """設定裡的 python 是相對工作程式目錄的路徑（runtime\\python.exe）；SSH 登入時目錄是使用者家目錄，
    不先 cd 就要把它接在 remote_root 下，否則 Windows 報「系統找不到指定的路徑」。
    舊版只有在家裡 HEAD 落後、真的要傳增量時才會走到這裡，所以一直沒被照出來（菜單欄審查 2026-11-22）。"""
    python = str(host.python)
    if re.match(r"^[A-Za-z]:[\\/]", python) or python.startswith(("\\", "/")):
        return python
    return f"{host.remote_root}\\{python}"


def _remote_receiver(host, helper_name: str, action: str, args: list[str], *, timeout=120):
    worker_script = f"{host.remote_root}\\{helper_name}"
    command = host.command(_remote_python(host), worker_script, action, *args)
    output = _run(command, timeout=timeout)
    try:
        result = json.loads(output.splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError("worker COT receiver returned invalid JSON") from None
    if not isinstance(result, dict) or result.get("error"):
        raise RuntimeError(f"worker COT receiver refused request: {result}")
    return result


def _sftp_upload_resumable(host, local_file: Path, remote_relative: str):
    local = str(local_file.resolve())
    if any(ch in local + remote_relative for ch in "\r\n\x00"):
        raise ValueError("sync path contains a line break")
    # SFTP batch quotes are independent from the remote shell; local paths are
    # generated in .cache and the remote name is fixed under the trusted worker.
    local_arg = '"' + local.replace("\\", "\\\\").replace('"', '\\"') + '"'
    remote_arg = '"' + remote_relative.replace('"', '\\"') + '"'
    try:
        return _run(host.sftp_resume_command(), input_text=f"reput {local_arg} {remote_arg}\n", timeout=900)
    except RuntimeError as exc:
        # reput 只能接續已存在的半截檔；第一次上傳遠端還沒有檔案（"stat remote: No such file"），
        # 改用 put 從頭傳（菜單欄審查 2026-11-22）。其他錯誤照樣拋出。
        if "No such file" not in str(exc):
            raise
        return _run(host.sftp_resume_command(), input_text=f"put {local_arg} {remote_arg}\n", timeout=900)


def _sftp_remove(host, remote_relative: str):
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", remote_relative):
        raise ValueError("unsafe remote cleanup path")
    return _run(host.sftp_resume_command(), input_text=f"rm {remote_relative}\n", timeout=60)


def _make_record(received: dict, local_head: str, *, result: dict | None = None,
                 error: str | None = None) -> dict:
    return {"schema": "fx-cot-live-sync-receipt-v1", "at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": received.get("host_id") or "windows-mt4", "local_head_sha256": local_head,
            "remote_before_head_sha256": received.get("head_sha256"),
            "result": result, "error": error,
            "transfer": {"cot_release_files_only": True, "market_data_uploaded": False}}


def _write_receipt(path: Path, record: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())


# 允許的同步目標：家裡工作站（市場快取唯讀）與辦公室工作站（2026-11-22 開放研究運算後加入）。
COT_SYNC_HOSTS = ("windows-mt4", "windows-office")


def sync_once(*, host, cot_root: Path, base_sha: str, receipt_log: Path) -> dict:
    if (host.id not in COT_SYNC_HOSTS or not host.enabled or not host.research_enabled
            or (host.id == "windows-mt4" and not host.market_cache_only)):
        raise ValueError("COT sync is restricted to the approved research-enabled workers")
    feed_id = feed_id_for_manifest_sha(base_sha)
    local_base, local = _verified_live(cot_root, base_sha, feed_id)
    local_head_sha = local.live_manifest_sha256
    lock_path = receipt_log.parent / f"{feed_id}.{host.id}.lock"
    with _exclusive_file_lock(lock_path):
        remote = _remote_head(host, feed_id)
        if remote["base_manifest_sha256"] != base_sha:
            raise ValueError("home COT feed is pinned to a different historical base")
        if remote["head_sha256"] == local_head_sha:
            result = {"noop": True, "head_sha256": local_head_sha,
                      "sequence": len(local._head["releases"]), "bundle_bytes_uploaded": 0,
                      "release_count_uploaded": 0}
            record = _make_record(remote, local_head_sha, result=result)
            _write_receipt(receipt_log, record)
            return record

        # For an actual delta, the receiving helper performs full file/SHA and
        # append-prefix validation before any HEAD update.
        with tempfile.TemporaryDirectory(prefix="cot-live-sync-", dir=receipt_log.parent) as temp:
            temp_root = Path(temp)
            bundle_path = temp_root / "delta.zip"
            built = build_delta_bundle(cot_root, base_sha, feed_id, remote, bundle_path)
            helper_source = ROOT / "scripts" / REMOTE_SYNC_HELPER
            helper_sha = _sha(helper_source.read_bytes())
            helper_name = f"cot_sync_live_worker_{helper_sha[:16]}.py"
            subprocess.run(host.upload_command(helper_source, f"{host.remote_root}/{helper_name}"),
                           capture_output=True, check=True, timeout=90)
            # Re-read state using the validator installed on the worker; it must
            # agree with the initial HEAD before creating a staging path.
            checked = _remote_receiver(host, helper_name, "inspect",
                [f"{host.remote_root}\\cache\\cot", base_sha, feed_id])
            if checked.get("head_sha256") != remote["head_sha256"]:
                raise ValueError("home COT HEAD changed between readback and validated inspect")
            prepared = _remote_receiver(host, helper_name, "prepare",
                [f"{host.remote_root}\\cache\\cot", base_sha, feed_id, built["head_sha256"]])
            remote_bundle = prepared.get("staging_relative")
            if not isinstance(remote_bundle, str) or not remote_bundle.startswith(f".sync/{feed_id}/"):
                raise ValueError("worker prepared an unexpected COT sync staging path")
            remote_bundle = f"{host.remote_root}/cache/cot/{remote_bundle}"
            try:
                _sftp_upload_resumable(host, bundle_path, remote_bundle)
            except Exception:
                # Keep a partial SFTP object; the next invocation uses `reput`
                # to resume it from the last transferred byte.
                raise
            try:
                installed = _remote_receiver(host, helper_name, "install", [
                    f"{host.remote_root}\\cache\\cot", remote_bundle, built["bundle_sha256"],
                    base_sha, feed_id, remote["head_sha256"], built["head_sha256"]], timeout=900)
            except Exception:
                # Upload completed but validation/install failed. Remove this
                # complete artifact so a retry starts clean; release files are
                # immutable and HEAD remains the old value until atomic publish.
                try:
                    _sftp_remove(host, remote_bundle)
                except Exception:
                    pass
                raise
            if installed.get("head_sha256") != built["head_sha256"]:
                raise ValueError("home COT sync installed a different HEAD than the Mac source")
            result = {**installed, "noop": False, "bundle_sha256": built["bundle_sha256"],
                      "bundle_bytes_uploaded": built["bundle_bytes"],
                      "release_count_uploaded": built["new_release_count"],
                      "file_count_uploaded": built["file_count"],
                      "helper_sha256": helper_sha}
            record = _make_record(remote, built["head_sha256"], result=result)
            _write_receipt(receipt_log, record)
            return record


def _load_host(host_id: str):
    host = load_hosts(config.settings()).get(host_id)
    if host is None:
        raise ValueError(f"configured worker {host_id!r} does not exist")
    return host


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="synchronize once")
    mode.add_argument("--follow", action="store_true", help="keep checking and retry failures")
    parser.add_argument("--host", default="windows-mt4", choices=COT_SYNC_HOSTS,
                        help="COT sync destination")
    parser.add_argument("--base-sha", default=DEFAULT_BASE_SHA)
    parser.add_argument("--cot-root", type=Path, default=config.cot_data_dir())
    parser.add_argument("--receipt-log", type=Path,
                        default=ROOT / ".cache" / "cot-live-sync" / "sync-receipts.jsonl")
    parser.add_argument("--interval-seconds", type=int, default=MIN_FOLLOW_INTERVAL_SECONDS)
    args = parser.parse_args(argv)
    if args.follow:
        parser.error("持續同步請從管理 App 啟動，或執行：python scripts/system_manager.py start cot-sync")
    host = _load_host(args.host)
    if args.once:
        record = sync_once(host=host, cot_root=args.cot_root, base_sha=args.base_sha,
                           receipt_log=args.receipt_log)
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0
    while True:
        started = time.monotonic()
        try:
            record = sync_once(host=host, cot_root=args.cot_root, base_sha=args.base_sha,
                               receipt_log=args.receipt_log)
            print(json.dumps(record, ensure_ascii=False, separators=(",", ":")), flush=True)
        except Exception as exc:
            try:
                _, current = _verified_live(args.cot_root, args.base_sha,
                                            feed_id_for_manifest_sha(args.base_sha))
                record = _make_record({}, current.live_manifest_sha256,
                    error=f"{type(exc).__name__}: {exc}")
                _write_receipt(args.receipt_log, record)
            except Exception:
                print(json.dumps({"error": f"{type(exc).__name__}: {exc}"},
                                 ensure_ascii=False), file=sys.stderr, flush=True)
            else:
                print(json.dumps(record, ensure_ascii=False, separators=(",", ":")),
                      file=sys.stderr, flush=True)
        wait = max(0, args.interval_seconds - (time.monotonic() - started))
        time.sleep(wait)


if __name__ == "__main__":
    raise SystemExit(main())
