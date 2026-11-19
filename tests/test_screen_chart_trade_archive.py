import hashlib
import json

import pytest

from fx.screen.chart_compat import COMPACT_CANONICALIZATION, COMPACT_TRADE_SCHEMA, _canonical, manifest_sha256
from fx.screen.chart_trade_archive import (
    SOURCE_COMPATIBILITY_ARTIFACT,
    load_archived_trades,
    make_archive_entry,
    make_archive_manifest,
    make_trade_blob,
    publish_archive,
)
from scripts.archive_screen_chart_trades import read_cache_spec_header


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _receipt(rows):
    raw = _canonical(rows)
    return {
        "code": "legacy_01", "version": 1, "code_sha256": "1" * 64,
        "sheet_sha256": "2" * 64, "freeze_sha256": "3" * 64,
        "old_system_sha256": "4" * 64, "new_system_sha256": "5" * 64,
        "period": {"id": "tune", "start": "2020-01-01T00:00:00Z",
                    "end_exclusive": "2021-01-01T00:00:00Z"},
        "market_files": [{"year": 2020, "status": "present", "sha256": "6" * 64}],
        "trade_schema": COMPACT_TRADE_SCHEMA,
        "trade_canonicalization": COMPACT_CANONICALIZATION,
        "trades_sha256": _sha(raw), "trade_count": len(rows),
    }


def _rows():
    return [{"entry_time": "2020-02-01T00:00:00+00:00",
             "exit_time": "2020-02-02T00:00:00+00:00", "direction": "long",
             "lots": 1.0, "size_factor": 1.0, "pnl_pips": 2.0, "pnl_usd": 20.0,
             "n_partials": 0, "exit_reason": "target"}]


def _make_manifest_and_blobs(receipt, entry, blob):
    source = {"schema": "fx-screen-chart-compat-v1", "entries": [receipt]}
    source["manifest_sha256"] = manifest_sha256(source)
    source_raw = _canonical(source)
    compat_sha = source["manifest_sha256"]
    archive = make_archive_manifest(compat_sha, [entry], source_manifest_raw=source_raw)
    return archive, {entry["artifact"]: blob, SOURCE_COMPATIBILITY_ARTIFACT: source_raw}, compat_sha


def test_archived_blob_is_durable_pinned_and_exact(tmp_path):
    rows = _rows()
    receipt = _receipt(rows)
    blob, canonical = make_trade_blob(rows, receipt)
    entry = make_archive_entry(receipt, record_sha256="7" * 64,
                               source_cache_sha256="8" * 64, source_spec_sha256="9" * 64,
                               artifact="trades/legacy_01.json", artifact_sha256=_sha(blob),
                               lots=1.0, initial_balance=10000.0)
    manifest, blobs, compat_sha = _make_manifest_and_blobs(receipt, entry, blob)
    root = publish_archive(tmp_path, manifest, blobs)
    actual = load_archived_trades(root, archive_manifest_sha256=manifest["manifest_sha256"],
                                  compatibility_manifest_sha256=compat_sha, code="legacy_01",
                                  expected_identity={"freeze_sha256": "3" * 64,
                                                     "period": receipt["period"]})
    assert actual == canonical


def test_archive_fails_closed_for_wrong_compatibility_or_modified_blob(tmp_path):
    rows = _rows()
    receipt = _receipt(rows)
    blob, _ = make_trade_blob(rows, receipt)
    entry = make_archive_entry(receipt, record_sha256="7" * 64,
                               source_cache_sha256="8" * 64, source_spec_sha256="9" * 64,
                               artifact="trades/legacy_01.json", artifact_sha256=_sha(blob),
                               lots=1.0, initial_balance=10000.0)
    manifest, blobs, compat_sha = _make_manifest_and_blobs(receipt, entry, blob)
    root = publish_archive(tmp_path, manifest, blobs)
    with pytest.raises(ValueError, match="another compatibility"):
        load_archived_trades(root, archive_manifest_sha256=manifest["manifest_sha256"],
                             compatibility_manifest_sha256="b" * 64, code="legacy_01")
    (root / entry["artifact"]).write_bytes(blob + b" ")
    with pytest.raises(ValueError, match="blob SHA"):
        load_archived_trades(root, archive_manifest_sha256=manifest["manifest_sha256"],
                             compatibility_manifest_sha256=compat_sha, code="legacy_01")


def test_archive_rejects_2024_interval_or_trade(tmp_path):
    rows = _rows()
    future_receipt = _receipt(rows)
    future_receipt["period"]["end_exclusive"] = "2024-01-02T00:00:00Z"
    with pytest.raises(ValueError, match="before 2024"):
        make_trade_blob(rows, future_receipt)
    receipt = _receipt(rows)
    future = [dict(rows[0], exit_time="2024-01-01T00:00:00+00:00")]
    receipt["trades_sha256"] = _sha(_canonical(future))
    with pytest.raises(ValueError, match="outside"):
        make_trade_blob(future, receipt)


def test_publish_is_idempotent_but_does_not_overwrite_blob(tmp_path):
    receipt = _receipt(_rows())
    blob, _ = make_trade_blob(_rows(), receipt)
    entry = make_archive_entry(receipt, record_sha256="7" * 64,
                               source_cache_sha256="8" * 64, source_spec_sha256="9" * 64,
                               artifact="trades/legacy_01.json", artifact_sha256=_sha(blob),
                               lots=1.0, initial_balance=10000.0)
    manifest, blobs, _ = _make_manifest_and_blobs(receipt, entry, blob)
    first = publish_archive(tmp_path, manifest, blobs)
    assert publish_archive(tmp_path, manifest, blobs) == first
    with pytest.raises(ValueError, match="blob set/SHA"):
        publish_archive(tmp_path, manifest, {entry["artifact"]: b"different"})


def test_future_cache_header_reader_never_decodes_result_bytes(tmp_path):
    path = tmp_path / "future-cache.json"
    spec = {"code": "future", "start": "2024-01-01T00:00:00+00:00",
            "end": "2025-01-01T00:00:00+00:00"}
    prefix = b'{"spec": ' + json.dumps(spec, separators=(",", ":")).encode("utf-8")
    path.write_bytes(prefix + b', "result": \xff\xff very large future trades not to inspect}')
    assert read_cache_spec_header(path) == spec
