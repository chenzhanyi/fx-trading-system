from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cot_sync_live_head as sync
from cot_sync_live_head import build_delta_bundle
from cot_sync_live_worker import apply_bundle, inspect
from fx.data.cot import CotStore
from fx.data.cot_live import CotLiveStore, append_official_release, feed_id_for_manifest_sha


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _make_root(path: Path):
    snapshot = path / "snapshots"
    snapshot.mkdir(parents=True)
    annual, proof = b"annual source", b"release evidence"
    (path / "annual.bin").write_bytes(annual)
    (path / "release.json").write_bytes(proof)
    annual_sha, proof_sha = hashlib.sha256(annual).hexdigest(), hashlib.sha256(proof).hexdigest()
    row = {"market_code": "099741", "report_type": "legacy", "series": "futures_only",
        "report_date": "2023-11-03", "available_at_utc": "2023-11-08T20:30:00Z",
        "available_after_utc": None, "release_precision": "verified_instant",
        "categories": {"noncommercial": {"long": 100, "short": 80, "spread": 5}},
        "open_interest": 1000, "source_file": "annual.bin", "source_sha256": annual_sha,
        "release_evidence_file": "release.json", "release_evidence_sha256": proof_sha,
        "raw_row_sha256": "a" * 64, "version_sha256": "b" * 64}
    manifest = {"schema": "fx-cot-snapshot-v1", "requirements": {},
        "report_dates": {"legacy:futures_only": ["2023-11-03"]},
        "source_files": {"annual.bin": {"sha256": annual_sha, "size_bytes": len(annual)},
                         "release.json": {"sha256": proof_sha, "size_bytes": len(proof)}},
        "observations": [row]}
    raw = _json_bytes(manifest)
    digest = hashlib.sha256(raw).hexdigest()
    target = snapshot / digest
    target.mkdir()
    (target / "manifest.json").write_bytes(raw)
    return digest, CotStore.from_manifest_sha(path, digest)


def _append(live_root: Path, base: CotStore):
    report_day = "2026-11-03"
    updated_day = date(2026, 11, 10).strftime("%B %d, %Y")
    report = ("EURO FX - CHICAGO MERCANTILE EXCHANGE Code-099741\n"
              "Commitments of Traders - Futures Only, November 03, 2026\n"
              "All : 1000 150 80 5 300 250 0 550 100 90\n"
              f"Updated {updated_day}\n").encode()
    receipt = _json_bytes({"final_url": "https://www.cftc.gov/dea/futures/deacmelf.htm",
        "report_date_in_request": report_day, "retrieved_at_utc": "2026-11-13T15:30:00Z",
        "sha256": hashlib.sha256(report).hexdigest(), "bytes": len(report),
        "official_family": "deacmelf", "official_report_dates": [report_day]})
    return append_official_release(live_root, base, report, receipt, "legacy", "futures_only")


def test_delta_bundle_is_suffix_only_retryable_and_publishes_head_last(tmp_path):
    source_root, dest_root = tmp_path / "mac", tmp_path / "home"
    source_root.mkdir()
    dest_root.mkdir()
    base_sha, source_base = _make_root(source_root)
    _, dest_base = _make_root(dest_root)
    assert dest_base.manifest_sha256 == base_sha
    feed_id = feed_id_for_manifest_sha(base_sha)
    source_live = source_root / "live" / feed_id
    dest_live = dest_root / "live" / feed_id
    source_empty = CotLiveStore(source_base, source_live, _build_index=False)
    dest_empty = CotLiveStore(dest_base, dest_live, _build_index=False)
    (dest_live / "HEAD.json").write_bytes(dest_empty._head_bytes)
    assert source_empty.live_manifest_sha256 == dest_empty.live_manifest_sha256
    old_state = inspect(dest_root, base_sha, feed_id)

    appended = _append(source_live, source_base)
    bundle = tmp_path / "delta.zip"
    built = build_delta_bundle(source_root, base_sha, feed_id, old_state, bundle)
    assert built["new_release_count"] == 1
    assert built["file_count"] == 3

    old_head = (dest_live / "HEAD.json").read_bytes()
    bad = tmp_path / "bad.zip"
    bad.write_bytes(bundle.read_bytes()[:-3])
    with pytest.raises(Exception):
        apply_bundle(dest_root, bad, hashlib.sha256(bad.read_bytes()).hexdigest(),
                     base_sha, feed_id, old_state["head_sha256"], appended["head_sha256"])
    assert (dest_live / "HEAD.json").read_bytes() == old_head

    installed = apply_bundle(dest_root, bundle, built["bundle_sha256"], base_sha, feed_id,
                             old_state["head_sha256"], appended["head_sha256"])
    assert installed["head_sha256"] == appended["head_sha256"]
    assert installed["new_release_count"] == 1
    assert (dest_live / "HEAD.json").read_bytes() == (source_live / "HEAD.json").read_bytes()
    assert CotLiveStore(dest_base, dest_live, index_sha256=appended["head_sha256"],
                        _build_index=False).live_manifest_sha256 == appended["head_sha256"]

    # Repeating the exact transfer is idempotent and sends no additional suffix.
    remote_after = inspect(dest_root, base_sha, feed_id)
    again = build_delta_bundle(source_root, base_sha, feed_id, remote_after, tmp_path / "noop.zip")
    assert again["noop"] is True
    assert again["bundle_bytes"] == 0


def test_delta_builder_rejects_a_non_prefix_worker_head(tmp_path):
    root = tmp_path / "mac"
    root.mkdir()
    base_sha, base = _make_root(root)
    feed_id = feed_id_for_manifest_sha(base_sha)
    live = CotLiveStore(base, root / "live" / feed_id, _build_index=False)
    state = inspect(root, base_sha, feed_id)
    state["release_manifest_sha256s"] = ["f" * 64]
    state["sequence"] = 1
    with pytest.raises(ValueError, match="ancestor|prefix"):
        build_delta_bundle(root, base_sha, feed_id, state, tmp_path / "bad.zip")


def test_follow_records_failure_and_retries_without_exiting(tmp_path, monkeypatch):
    host = SimpleNamespace(id="windows-mt4")
    receipts = tmp_path / "receipts.jsonl"
    attempts = []

    def attempt(**_kwargs):
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise OSError("temporary SSH outage")
        row = {"schema": "fx-cot-live-sync-receipt-v1", "result": {"noop": True}, "error": None}
        sync._write_receipt(receipts, row)
        return row

    monkeypatch.setattr(sync, "_load_host", lambda _host_id: host)
    monkeypatch.setattr(sync, "sync_once", attempt)
    monkeypatch.setattr(sync, "_verified_live", lambda *_args, **_kwargs:
                        (None, SimpleNamespace(live_manifest_sha256="a" * 64)))
    sleeps = []

    def stop_after_retry(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(sync.time, "sleep", stop_after_retry)
    with pytest.raises(KeyboardInterrupt):
        sync.main(["--follow", "--cot-root", str(tmp_path), "--receipt-log", str(receipts)])
    rows = [json.loads(line) for line in receipts.read_text().splitlines()]
    assert len(attempts) == 2
    assert [row["error"] is not None for row in rows] == [True, False]
    assert all(sync.MIN_FOLLOW_INTERVAL_SECONDS - 1 <= value <= sync.MIN_FOLLOW_INTERVAL_SECONDS
               for value in sleeps)
