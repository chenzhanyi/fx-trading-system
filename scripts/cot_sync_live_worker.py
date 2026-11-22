#!/usr/bin/env python3
"""Trusted Windows-side installer for append-only COT live-head deltas.

This small helper is uploaded by the coordinator only when a real delta exists.
It accepts immutable, SHA-pinned release directories and writes HEAD last under
the same lock used by the COT poller. It never downloads or receives market data.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from fx.data.cot import CotStore
from fx.data.cot_live import (CotLiveStore, _atomic_replace, _canonical,
                              _exclusive_file_lock, feed_id_for_manifest_sha)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _safe_relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("COT sync archive contains an unsafe relative path")
    return path


def _safe_root(root: str | Path) -> Path:
    path = Path(root).resolve()
    if path.is_symlink() or not path.is_dir():
        raise ValueError("trusted worker COT root is missing or a symlink")
    for child in (path / "snapshots", path / "live"):
        if child.is_symlink():
            raise ValueError("trusted worker COT root contains a symlink")
    return path


def inspect(root: str | Path, base_sha: str, feed_id: str) -> dict:
    root = _safe_root(root)
    if feed_id != feed_id_for_manifest_sha(base_sha):
        raise ValueError("COT sync feed id does not match the pinned base manifest")
    base = CotStore.from_manifest_sha(root, base_sha, verify_sources=True)
    live_root = root / "live" / feed_id
    if live_root.is_symlink() or not live_root.is_dir():
        raise ValueError("canonical worker COT live feed is absent")
    if (live_root / "HEAD.json").is_symlink() or (live_root / "IDENTITY.json").is_symlink():
        raise ValueError("canonical worker COT live feed contains a symlink")
    store = CotLiveStore(base, live_root, _build_index=False)
    return {"schema": "fx-cot-live-sync-state-v1", "base_manifest_sha256": base_sha,
            "feed_id": feed_id, "head_sha256": store.live_manifest_sha256,
            "sequence": store._head["sequence"],
            "release_manifest_sha256s": [row["manifest_sha256"] for row in store._head["releases"]]}


def prepare(root: str | Path, base_sha: str, feed_id: str, target_head_sha: str) -> dict:
    state = inspect(root, base_sha, feed_id)
    if len(target_head_sha) != 64 or any(ch not in "0123456789abcdef" for ch in target_head_sha):
        raise ValueError("COT sync target HEAD SHA is malformed")
    sync_root = Path(root).resolve() / ".sync" / feed_id
    if sync_root.is_symlink():
        raise ValueError("COT sync staging directory must not be a symlink")
    sync_root.mkdir(parents=True, exist_ok=True)
    return {**state, "staging_relative": f".sync/{feed_id}/{target_head_sha}.zip"}


def _read_bundle(bundle_path: Path, bundle_sha256: str, root: Path,
                 base_sha: str, feed_id: str, from_head_sha: str, target_head_sha: str):
    raw_bundle = bundle_path.read_bytes()
    if _sha(raw_bundle) != bundle_sha256:
        raise ValueError("COT delta bundle SHA-256 mismatch")
    with zipfile.ZipFile(bundle_path) as archive:
        names = archive.namelist()
        if (len(names) != len(set(names)) or "bundle.json" not in names or "HEAD.json" not in names):
            raise ValueError("COT delta bundle file list is malformed")
        for name in names:
            _safe_relative(name)
        meta = json.loads(archive.read("bundle.json"))
        candidate_head_raw = archive.read("HEAD.json")
        if (not isinstance(meta, dict) or meta.get("schema") != "fx-cot-live-sync-bundle-v1"
                or meta.get("base_manifest_sha256") != base_sha or meta.get("feed_id") != feed_id
                or meta.get("from_head_sha256") != from_head_sha
                or meta.get("target_head_sha256") != target_head_sha
                or _sha(candidate_head_raw) != target_head_sha):
            raise ValueError("COT delta bundle identity or target HEAD does not match the request")
        candidate_head = json.loads(candidate_head_raw)
        if (_canonical(candidate_head) != candidate_head_raw
                or candidate_head.get("schema") != "fx-cot-live-head-v1"
                or candidate_head.get("base_manifest_sha256") != base_sha
                or candidate_head.get("sequence") != len(candidate_head.get("releases", []))):
            raise ValueError("COT delta candidate HEAD is not canonical or has the wrong base")
        files = meta.get("files")
        new_ids = meta.get("new_release_manifest_sha256s")
        if not isinstance(files, list) or not isinstance(new_ids, list):
            raise ValueError("COT delta bundle inventory is invalid")
        expected_names = {"bundle.json", "HEAD.json"}
        payloads = {}
        for entry in files:
            if (not isinstance(entry, dict) or not isinstance(entry.get("path"), str)
                    or not isinstance(entry.get("sha256"), str)
                    or type(entry.get("size_bytes")) is not int):
                raise ValueError("COT delta bundle file entry is invalid")
            rel = _safe_relative(entry["path"])
            if not rel.parts[0] == "releases" or len(rel.parts) < 3:
                raise ValueError("COT delta bundle contains a file outside release directories")
            member = rel.as_posix()
            if member in expected_names:
                raise ValueError("COT delta bundle repeats a member")
            payload = archive.read(member)
            if len(payload) != entry["size_bytes"] or _sha(payload) != entry["sha256"]:
                raise ValueError(f"COT delta bundle source SHA/size mismatch: {member}")
            payloads[member] = payload
            expected_names.add(member)
        if set(names) != expected_names:
            raise ValueError("COT delta bundle has unlisted or absent files")
        live_root = root / "live" / feed_id
        active = CotLiveStore(CotStore.from_manifest_sha(root, base_sha), live_root,
                              _build_index=False)
        if active.live_manifest_sha256 != from_head_sha:
            if active.live_manifest_sha256 == target_head_sha:
                return {"noop": True, "head_sha256": target_head_sha,
                        "sequence": active._head["sequence"]}, None, None, None
            raise ValueError("worker live HEAD moved since this COT sync was prepared")
        current_count = len(active._head["releases"])
        if candidate_head["releases"][:current_count] != active._head["releases"]:
            raise ValueError("COT candidate HEAD is not an exact descendant of the worker HEAD")
        expected_new = [item["manifest_sha256"] for item in candidate_head["releases"][current_count:]]
        if new_ids != expected_new or not expected_new:
            raise ValueError("COT delta release list differs from the target HEAD suffix")
        release_map = {item["manifest_sha256"]: item for item in candidate_head["releases"]}
        by_release = {}
        for member, payload in payloads.items():
            rel = PurePosixPath(member)
            release_sha = rel.parts[1]
            if release_sha not in expected_new:
                raise ValueError("COT delta contains a release outside the target HEAD suffix")
            by_release.setdefault(release_sha, {})[PurePosixPath(*rel.parts[2:]).as_posix()] = payload
        for release_sha in expected_new:
            members = by_release.get(release_sha, {})
            manifest_raw = members.get("manifest.json")
            descriptor = release_map[release_sha]
            if manifest_raw is None or _sha(manifest_raw) != release_sha:
                raise ValueError("COT delta release manifest is absent or has the wrong SHA")
            release = json.loads(manifest_raw)
            source_files = release.get("source_files")
            if not isinstance(source_files, dict):
                raise ValueError("COT delta release has no source-file inventory")
            if set(members) != set(source_files) | {"manifest.json"}:
                raise ValueError("COT delta release files differ from its immutable manifest")
            for rel, entry in source_files.items():
                rel_path = _safe_relative(rel)
                data = members[rel_path.as_posix()]
                if (_sha(data) != entry.get("sha256") or len(data) != entry.get("size_bytes")):
                    raise ValueError("COT delta report/receipt source file failed its pinned SHA")
            if (release.get("schema") != "fx-cot-live-release-v1"
                    or release.get("receipt_sha256") != descriptor.get("receipt_sha256")
                    or release.get("report_date") != descriptor.get("report_date")):
                raise ValueError("COT delta descriptor differs from its release manifest")
        return {"noop": False, "head_sha256": target_head_sha,
                "sequence": candidate_head["sequence"], "new_release_count": len(expected_new)}, \
            candidate_head_raw, payloads, expected_new


def _verify_existing_release(directory: Path, expected_files: dict[str, bytes]) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("existing COT release path is not a normal directory")
    actual = {item.relative_to(directory).as_posix() for item in directory.rglob("*") if item.is_file()}
    if actual != set(expected_files):
        raise ValueError("existing immutable COT release has a different file list")
    for rel, expected in expected_files.items():
        path = directory / Path(*PurePosixPath(rel).parts)
        if path.is_symlink() or path.read_bytes() != expected:
            raise ValueError("existing immutable COT release has different bytes")


def _validate_candidate(base: CotStore, live_root: Path, head_raw: bytes,
                        head_sha: str) -> None:
    head = json.loads(head_raw)
    verify_root = Path(tempfile.mkdtemp(prefix=".cot-head-verify-", dir=live_root))
    try:
        for descriptor in head["releases"]:
            rel = _safe_relative(descriptor["manifest"])
            source = (live_root / Path(*rel.parts)).resolve()
            if live_root.resolve() not in source.parents or source.is_symlink():
                raise ValueError("COT candidate manifest escaped its live feed")
            raw = source.read_bytes()
            if _sha(raw) != descriptor["manifest_sha256"]:
                raise ValueError("COT candidate release manifest SHA mismatch")
            target = verify_root / Path(*rel.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        (verify_root / "HEAD.json").write_bytes(head_raw)
        verifier = CotLiveStore(base, verify_root, index_sha256=head_sha, _build_index=False)
        if verifier.live_manifest_sha256 != head_sha or verifier._head_bytes != head_raw:
            raise ValueError("COT target HEAD failed full append-prefix validation")
    finally:
        shutil.rmtree(verify_root, ignore_errors=True)


def apply_bundle(root: str | Path, bundle_path: str | Path, bundle_sha256: str,
                 base_sha: str, feed_id: str, from_head_sha: str,
                 target_head_sha: str) -> dict:
    root = _safe_root(root)
    live_root = root / "live" / feed_id
    if live_root.is_symlink() or not live_root.is_dir():
        raise ValueError("canonical worker COT live feed is absent")
    base = CotStore.from_manifest_sha(root, base_sha, verify_sources=True)
    outcome, candidate_raw, payloads, new_ids = _read_bundle(
        Path(bundle_path), bundle_sha256, root, base_sha, feed_id, from_head_sha, target_head_sha)
    if outcome.get("noop"):
        return outcome

    stage_root = Path(tempfile.mkdtemp(prefix=".cot-sync-stage-", dir=live_root))
    try:
        by_release = {}
        for member, raw in payloads.items():
            rel = _safe_relative(member)
            release_id = rel.parts[1]
            relative = PurePosixPath(*rel.parts[2:])
            target = stage_root / release_id / Path(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            by_release.setdefault(release_id, {})[relative.as_posix()] = raw
        releases_root = live_root / "releases"
        if releases_root.is_symlink():
            raise ValueError("worker COT releases directory must not be a symlink")
        releases_root.mkdir(parents=True, exist_ok=True)
        for release_id in new_ids:
            staged = stage_root / release_id
            final = releases_root / release_id
            if final.exists():
                _verify_existing_release(final, by_release[release_id])
            else:
                os.replace(staged, final)
        _validate_candidate(base, live_root, candidate_raw, target_head_sha)
        with _exclusive_file_lock(live_root / ".append.lock"):
            active = CotLiveStore(base, live_root, _build_index=False)
            if active.live_manifest_sha256 == target_head_sha:
                return {"noop": True, "head_sha256": target_head_sha,
                        "sequence": active._head["sequence"]}
            if active.live_manifest_sha256 != from_head_sha:
                raise ValueError("worker COT HEAD advanced during transfer; keep it and retry from its new prefix")
            _atomic_replace(live_root / "HEAD.json", candidate_raw)
        active = CotLiveStore(base, live_root, index_sha256=target_head_sha, _build_index=False)
        if active.live_manifest_sha256 != target_head_sha:
            raise ValueError("worker COT HEAD did not retain the requested exact bytes")
        return {"noop": False, "head_sha256": target_head_sha,
                "sequence": active._head["sequence"], "new_release_count": len(new_ids)}
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def worker_main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("inspect", "prepare"):
        item = sub.add_parser(name)
        item.add_argument("root")
        item.add_argument("base_sha")
        item.add_argument("feed_id")
        if name == "prepare":
            item.add_argument("target_head_sha")
    install = sub.add_parser("install")
    install.add_argument("root")
    install.add_argument("bundle")
    install.add_argument("bundle_sha")
    install.add_argument("base_sha")
    install.add_argument("feed_id")
    install.add_argument("from_head_sha")
    install.add_argument("target_head_sha")
    args = parser.parse_args(argv)
    try:
        worker_root = Path(__file__).resolve().parent
        root_path = _safe_root(args.root if args.action != "install" else args.root)
        expected_root = (worker_root / "cache" / "cot").resolve()
        if root_path != expected_root:
            raise ValueError("worker COT sync may only access its trusted root/cache/cot")
        if args.action == "inspect":
            result = inspect(args.root, args.base_sha, args.feed_id)
        elif args.action == "prepare":
            result = prepare(args.root, args.base_sha, args.feed_id, args.target_head_sha)
        else:
            bundle_path = Path(args.bundle).resolve()
            sync_root = expected_root / ".sync" / args.feed_id
            if sync_root not in bundle_path.parents or bundle_path.is_symlink():
                raise ValueError("COT delta bundle path is outside its trusted staging directory")
            result = apply_bundle(args.root, bundle_path, args.bundle_sha, args.base_sha,
                                  args.feed_id, args.from_head_sha, args.target_head_sha)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return 0
    except Exception as exc:
        import traceback
        # 附上最後幾層呼叫位置，否則像 PermissionError 這類只給路徑的錯誤無從定位（2026-11-22）
        frames = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_tb(exc.__traceback__)[-4:]]
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}", "where": frames},
                         sort_keys=True, separators=(",", ":")), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(worker_main())
