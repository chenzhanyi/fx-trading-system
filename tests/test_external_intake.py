import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from fx.external.intake import ExternalIntake, IntakeError
from fx.backtest.compare_basis import compare_bases


def package(files, *, external_id="ext-1", metadata=None):
    specs = [{"name": name, "type": typ, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
             for name, typ, text in files]
    manifest = {"external_id": external_id, "source_system": "gen.js", "version": "1",
                "generated_at": "2026-11-26T00:00:00Z", "files": specs}
    manifest.update(metadata or {})
    return {"files": [{"name": name, "text": text} for name, _, text in files] +
            [{"name": "manifest.json", "text": json.dumps(manifest, ensure_ascii=False)}]}


def test_notes_package_exact_utf8_hash_and_durable_detail(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=5, max_file_bytes=10000)
    payload = package([("notes.txt", "notes", "繁體筆記\n")])
    record = intake.ingest(payload)
    assert record["status"] == "received"
    assert record["files"][0]["sha256"] == hashlib.sha256("繁體筆記\n".encode()).hexdigest()
    assert intake.get_record(record["id"]) == record
    assert intake.list_records()[0]["id"] == record["id"]
    assert (tmp_path / "data/external_intake/records" / record["id"] / "original" / "notes.txt").read_bytes() == "繁體筆記\n".encode()


def test_rule_is_prechecked_and_draft_only_with_metadata_flags_ignored(tmp_path):
    rule = """schema: engine_rule_v1
strategy: {type: sma_cross, params: {fast: 10, slow: 30}}
market: {symbol: EURUSD, timeframe: M15}
entry: {type: market, direction: long}
exit: {stop: {type: fixed_pips, value: 20}, target: {type: fixed_pips, value: 40}}
risk: {sizing: {mode: fixed, lots: 0.1}}
execution: {cost_model: fixed}
"""
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    rec = intake.ingest(package([("rule.yaml", "rule", rule)], metadata={"approved": True, "freeze_status": "frozen"}))
    assert rec["status"] == "draft"
    assert rec["rules"][0]["precheck"]["schema"] == "rule_precheck_v1"
    assert "草稿" in rec["rules"][0]["draft"]
    assert len(rec["ignored_flags"]) == 2


def test_same_package_idempotent_and_changed_content_conflicts_retaining_both(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    a = package([("n.txt", "notes", "notes")])
    first = intake.ingest(a)
    assert intake.ingest(a) == first
    changed = package([("n.txt", "notes", "changed")])
    second = intake.ingest(changed)
    assert second["status"] == "conflict" and second["conflicts_with"] == [first["id"]]
    assert len(intake.list_records()) == 2


@pytest.mark.parametrize("name", ["../x.txt", "/tmp/x", "a/b", "a\\b", "C:x.txt"])
def test_rejects_non_plain_filenames(tmp_path, name):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    with pytest.raises(IntakeError) as err:
        intake.ingest({"files": [{"name": name, "text": "x"}]})
    assert err.value.code == "invalid_filename"


def test_limits_hash_and_manifest_are_enforced(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=2, max_file_bytes=10)
    with pytest.raises(IntakeError, match="files count"):
        intake.ingest({"files": [{"name": str(i), "text": "x"} for i in range(3)]})
    with pytest.raises(IntakeError) as err:
        intake.ingest(package([("long.txt", "12345678901", "notes")]))
    assert err.value.code == "file_too_large"
    intake = ExternalIntake(tmp_path / "hash-case", max_files=2, max_file_bytes=1000)
    bad = package([("n.txt", "notes", "original")])
    bad["files"][0]["text"] = "tampered"
    with pytest.raises(IntakeError) as err:
        intake.ingest(bad)
    assert err.value.code == "hash_mismatch"


def test_sensitive_declaration_rejected_without_storing_raw_material(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    rec = intake.ingest(package([("report.json", "notes", '{"stage":"holdout","secret":"raw"}')]))
    assert rec["status"] == "rejected"
    assert rec["rejections"] and rec["files"][0]["stored"] is False
    record_dir = tmp_path / "data/external_intake/records" / rec["id"]
    assert not (record_dir / "original").exists()
    assert "raw" not in json.dumps(rec)


def test_research_rows_validate_and_comparison_stays_reference_only(tmp_path):
    csv_text = "strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r\na,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1.25\na,EURUSD,short,2026-01-02T00:00:00Z,2026-01-01T00:00:00Z,NaN\na,EURUSD,BUY,2026-01-03T00:00:00Z,2026-01-04T00:00:00Z,2\n"
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    rec = intake.ingest(package([("trades.csv", "fx-research-trades", csv_text)]))
    data = rec["research"][0]
    assert data["reference_only"] is True and data["unit"] == "R"
    assert len(data["trades"]) == 1
    assert len(rec["rejections"]) == 2
    assert [x["line"] for x in rec["rejections"]] == [3, 4]
    basis = data["comparison_basis"]
    local = {
        "start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z", "segment": None,
        "holdout": False, "data_fingerprint": {"scheme": "v1", "sha256": "abc", "rows": 10},
        "symbol": "EURUSD", "timeframe": "H1", "warmup_from": "2025-12-31T00:00:00Z",
        "day_boundary": "UTC", "cost_model": "fixed", "spread_source": "fixed", "spread_pips": 1,
        "spread_floor_enabled": False, "spread_floor_pips": None, "slippage_pips": 0,
        "commission_usd_per_lot": 0, "trade_through_pips": 0, "sizing": "fixed", "lots": 1,
        "risk_pct": None, "initial_balance": 10000, "deps_sha256": "engine", "pnl_units": ["USD", "pips"]
    }
    from fx.backtest.compare_basis import derive_comparison_basis
    local_basis = derive_comparison_basis(local)
    assert compare_bases([local_basis, local_basis])["ui"]["rank"] is True
    compared = compare_bases([basis, local_basis])
    assert compared["status"] == "reference_only" and not compared["comparable"]
    assert compared["ui"]["rank"] is False


def test_repeated_concurrent_upload_is_idempotent(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    payload = package([("n.txt", "notes", "safe")])
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(lambda _: intake.ingest(payload), range(16)))
    assert len({r["id"] for r in records}) == 1
    assert len(intake.list_records()) == 1


def test_manifest_only_change_conflicts_and_get_is_read_only(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    record = intake.ingest(package([("note.md", "notes", "keep exact bytes")]))
    changed = package([("note.md", "notes", "keep exact bytes")], metadata={"producer_note": "rev 2"})
    conflict = intake.ingest(changed)
    assert conflict["status"] == "conflict" and conflict["conflicts_with"] == [record["id"]]
    raw = tmp_path / "data/external_intake/records" / record["id"] / "original" / "note.md"
    assert raw.read_bytes() == b"keep exact bytes"
    fresh = ExternalIntake(tmp_path / "fresh", max_files=2, max_file_bytes=100)
    assert fresh.list_records() == [] and fresh.get_record("missing") is None
    assert not (tmp_path / "fresh/data/external_intake").exists()


def test_casefold_duplicate_filename_rejected(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    with pytest.raises(IntakeError) as err:
        intake.ingest({"files": [{"name": "A.md", "text": "1"}, {"name": "a.MD", "text": "2"}]})
    assert err.value.code == "duplicate_filename"


def test_research_exact_columns_optional_fields_and_physical_start_line():
    from fx.external.intake import ExternalIntake

    csv_text = (
        "strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,r_double,mfe_r,mae_r,variant,source\n"
        's1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,1.1,2,-0.5,v1,"line one\nline two"\n'
        "s1,EURUSD,buy,2026-01-02T00:00:00Z,2026-01-02T01:00:00Z,2,,,,,\n"
    )
    result, errors = ExternalIntake._research("trades.csv", csv_text)
    assert result["valid_rows"] == 1 and result["bad_rows"] == 1
    assert errors[0]["line"] == 4 and errors[0]["code"] == "invalid_direction"
    assert result["trades"][0] == {
        "strategy_id": "s1", "symbol": "EURUSD", "direction": "long",
        "entry_time_utc": "2026-01-01T00:00:00Z", "exit_time_utc": "2026-01-01T01:00:00Z",
        "r": 1.0, "r_double": 1.1, "mfe_r": 2.0, "mae_r": -0.5,
        "variant": "v1", "source": "line one\nline two",
    }


def test_research_missing_csv_columns_and_versioned_json_schema():
    from fx.external.intake import ExternalIntake

    _, errors = ExternalIntake._research("trades.csv", "strategy_id,symbol,r\na,EURUSD,1\n")
    assert errors[0]["code"] == "missing_columns"
    payload = json.dumps({"schema": "fx-research-trades_v1", "trades": [{
        "strategy_id": "s1", "symbol": "EURUSD", "direction": "short",
        "entry_time_utc": "2026-01-01T00:00:00Z", "exit_time_utc": "2026-01-01T00:30:00Z", "r": -1,
    }]})
    result, errors = ExternalIntake._research("trades.json", payload)
    assert not errors and result["trades"][0]["direction"] == "short"
    assert result["trades"][0]["exit_time_utc"] == "2026-01-01T00:30:00Z"


@pytest.mark.parametrize("filename,kind,content,metadata", [
    ("malformed.yaml", "stage-2", "not: [valid yaml", None),
    ("第二段.yaml", "rule", "not: [valid yaml", None),
    ("notes.md", "notes", "private text", {"stage": "holdout"}),
    ("trades.csv", "fx-research-trades v1", "shadow,entry\nprivate,malformed\n", None),
    ("payload.json", "notes", '{"account_id":"private","nested":"unavailable"}', None),
])
def test_blocked_declarations_are_rejected_without_interpreting_or_storing(tmp_path, filename, kind, content, metadata):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    payload = package([(filename, kind, content)], metadata=metadata)
    record = intake.ingest(payload)
    assert record["status"] == "rejected"
    assert record["rejections"]
    assert record["files"][0]["stored"] is False
    record_dir = tmp_path / "data/external_intake/records" / record["id"]
    assert not (record_dir / "original").exists()
    assert not record.get("rules") and not record.get("research")
    if metadata:
        assert "stage" not in record["manifest"]
    assert content not in (record_dir / "record.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("filename,content,row_number", [
    ("trades.csv", "strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,status\n"
                    "s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,draft\n"
                    "s2,EURUSD,long,2026-01-02T00:00:00Z,2026-01-02T01:00:00Z,1,holdout\n", 3),
    ("trades.csv", "strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,segment\n"
                    "s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,stage2\n", 2),
    ("trades.json", json.dumps({"schema": "fx-research-trades_v1", "trades": [None, {
        "strategy_id": "s1", "symbol": "EURUSD", "direction": "long",
        "entry_time_utc": "2026-01-01T00:00:00Z", "exit_time_utc": "2026-01-01T01:00:00Z",
        "r": 1, "purpose": "draft",
    }, {
        "strategy_id": "s2", "symbol": "EURUSD", "direction": "long",
        "entry_time_utc": "2026-01-02T00:00:00Z", "exit_time_utc": "2026-01-02T01:00:00Z",
        "r": 1, "label": "shadow", "meta": {"status": "holdout"},
    }]}), 3),
])
def test_research_sensitive_row_content_rejects_whole_package_before_storage(tmp_path, filename, content, row_number):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    record = intake.ingest(package([(filename, "fx-research-trades v1", content)]))
    assert record["status"] == "rejected"
    assert any(item.get("code") == "blocked_row_content" and item.get("line") == row_number
               for item in record["rejections"])
    assert not record["research"]
    assert record["files"][0]["stored"] is False
    record_dir = tmp_path / "data/external_intake/records" / record["id"]
    assert not (record_dir / "original").exists()


def test_sensitive_reupload_does_not_reuse_legacy_unrejected_receipt(tmp_path):
    from fx.external.intake import _parse_manifest

    content = ("strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,status\n"
               "s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,holdout\n")
    payload = package([("trades.csv", "fx-research-trades v1", content)])
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    files = {item["name"]: item["text"].encode() for item in payload["files"]}
    manifest_name = "manifest.json"
    manifest = _parse_manifest(manifest_name, files[manifest_name])
    declared = {item["name"]: dict(item) for item in manifest["files"]}
    intake._record(manifest, files, declared, disposition="received", rejections=[], ignored_flags=[], rules=[], research=[])

    record = intake.ingest(payload)
    assert record["status"] == "conflict" and record["disposition"] == "rejected"
    assert any(item.get("code") == "blocked_row_content" for item in record["rejections"])
    assert record["files"][0]["stored"] is False
    assert len(intake.list_records()) == 2
    assert intake.ingest(payload) == record


def test_benign_research_approval_flags_are_ignored_and_recorded(tmp_path):
    csv_text = ("strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,status\n"
                "s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,approved\n")
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    record = intake.ingest(package([("trades.csv", "fx-research-trades v1", csv_text)]))
    assert record["status"] == "received"
    assert any(flag["field"] == "trades.csv.status" and flag["effect"] == "ignored"
               for flag in record["ignored_flags"])

    json_text = json.dumps({"schema": "fx-research-trades_v1", "trades": [{
        "strategy_id": "s1", "symbol": "EURUSD", "direction": "long",
        "entry_time_utc": "2026-01-01T00:00:00Z", "exit_time_utc": "2026-01-01T01:00:00Z",
        "r": 1, "state": "approved",
    }]})
    json_record = ExternalIntake(tmp_path / "json", max_files=4, max_file_bytes=10000).ingest(
        package([("trades.json", "fx-research-trades v1", json_text)]))
    assert json_record["status"] == "received"
    assert any(flag["field"] == "trades.json[1].state" and flag["effect"] == "ignored"
               for flag in json_record["ignored_flags"])


def test_rule_draft_is_stored_in_scoped_folder_without_approval_metadata(tmp_path):
    rule = """schema: engine_rule_v1
approved: true
strategy: {type: sma_cross, params: {fast: 10, slow: 30}}
market: {symbol: EURUSD, timeframe: M15}
entry: {type: market, direction: long}
exit: {stop: {type: fixed_pips, value: 20}, target: {type: fixed_pips, value: 40}}
risk: {sizing: {mode: fixed, lots: 0.1}}
execution: {cost_model: fixed}
"""
    record = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000).ingest(
        package([("rule.yaml", "rule", rule)]))
    assert record["status"] == "draft"
    draft_path = tmp_path / "data/external_intake/records" / record["id"] / "drafts/rule.yaml/規則單.md"
    draft = draft_path.read_text(encoding="utf-8")
    assert "approved" not in draft.casefold() and "true" not in draft.casefold()


@pytest.mark.parametrize("label", ["holdout", "holdout sample"])
def test_research_json_custom_scope_label_rejects_before_persisting(tmp_path, label):
    content = json.dumps({"schema": "fx-research-trades_v1", "trades": [{
        "strategy_id": "s1", "symbol": "EURUSD", "direction": "long",
        "entry_time_utc": "2026-01-01T00:00:00Z", "exit_time_utc": "2026-01-01T01:00:00Z",
        "r": 1, "label": label,
    }]})
    record = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000).ingest(
        package([("trades.json", "fx-research-trades v1", content)]))

    assert record["status"] == "rejected"
    assert any(item.get("code") == "blocked_row_content" for item in record["rejections"])
    assert not record["research"]
    assert record["files"][0]["stored"] is False
    record_dir = tmp_path / "data/external_intake/records" / record["id"]
    assert not (record_dir / "original").exists()


def test_research_csv_overflow_scope_value_rejects_before_persisting(tmp_path):
    content = ("strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r\n"
               "s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,holdout\n")
    record = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000).ingest(
        package([("trades.csv", "fx-research-trades v1", content)]))

    assert record["status"] == "rejected"
    assert any(item.get("code") == "blocked_row_content" and item.get("line") == 2
               for item in record["rejections"])
    assert not record["research"]
    assert record["files"][0]["stored"] is False
    record_dir = tmp_path / "data/external_intake/records" / record["id"]
    assert not (record_dir / "original").exists()


@pytest.mark.parametrize("source,status", [
    ("stage-20", "received"), ("stage21", "received"), ("stage12", "received"),
    ("Stage-2", "rejected"), ("ＳＴＡＧＥ＿２", "rejected"),
])
def test_research_source_scope_detection_respects_stage_boundaries(tmp_path, source, status):
    content = ("strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,source\n"
               f"s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,{source}\n")
    record = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000).ingest(
        package([("trades.csv", "fx-research-trades v1", content)]))

    assert record["status"] == status
    if status == "received":
        assert record["research"][0]["valid_rows"] == 1
        assert record["files"][0]["stored"] is True
    else:
        assert any(item.get("code") == "blocked_row_content" for item in record["rejections"])
        assert record["files"][0]["stored"] is False
        record_dir = tmp_path / "data/external_intake/records" / record["id"]
        assert not (record_dir / "original").exists()


def test_identical_retry_reuses_legacy_scope_header_rejection(tmp_path):
    from fx.external.intake import _parse_manifest

    content = ("strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,segment\n"
               "s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,stage2\n")
    payload = package([("trades.csv", "fx-research-trades v1", content)])
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    files = {item["name"]: item["text"].encode() for item in payload["files"]}
    manifest = _parse_manifest("manifest.json", files["manifest.json"])
    declared = {item["name"]: dict(item) for item in manifest["files"]}
    legacy = intake._record(manifest, files, declared, disposition="rejected",
                            rejections=[{"name": "trades.csv", "reasons": ["unverified_scope_header"]}],
                            ignored_flags=[], rules=[], research=[])

    retry = intake.ingest(payload)
    assert retry == legacy
    assert retry["status"] == "rejected"
    assert retry["rejections"] == [{"name": "trades.csv", "reasons": ["unverified_scope_header"]}]
    assert len(intake.list_records()) == 1


@pytest.mark.parametrize("versioned", [True, False])
def test_research_json_safe_status_and_embedded_word_are_not_blocked(tmp_path, versioned):
    trade = {
        "strategy_id": "s1", "symbol": "EURUSD", "direction": "long",
        "entry_time_utc": "2026-01-01T00:00:00Z", "exit_time_utc": "2026-01-01T01:00:00Z",
        "r": 1, "status": "stage-20", "label": "accounting",
    }
    content = json.dumps({"schema": "fx-research-trades_v1", "trades": [trade]} if versioned else [trade])
    record = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000).ingest(
        package([("trades.json", "fx-research-trades v1", content)]))

    assert record["status"] == "received"
    assert record["research"][0]["valid_rows"] == 1
    assert record["files"][0]["stored"] is True


def _intake_http(handler, method, path, payload=None, *, content_type="application/json", signed=True,
                 content_length=None):
    from io import BytesIO

    raw = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.path = path
    handler.headers = {"Host": "localhost", "Content-Type": content_type,
                       "Content-Length": str(len(raw)) if content_length is None else content_length}
    if signed:
        handler.headers["X-FX-Token"] = "synthetic-test-token"
    handler.rfile = BytesIO(raw)
    response = []
    handler._send = lambda status, body, _ctype: response.append((status, json.loads(body)))
    handler._dispatch(method)
    return response[0]


def _intake_handler(tmp_path):
    from threading import RLock
    from types import SimpleNamespace

    from fx.web.server import Handler

    handler = object.__new__(Handler)
    handler.server = SimpleNamespace(
        app=None, jobs=None, inbox=None, token="synthetic-test-token", _admission_lock=RLock(),
        _admission_closed=False, external_intake_root=tmp_path,
        gen=SimpleNamespace(cfg=SimpleNamespace(upload_max_files=3, upload_max_kb=1)),
    )
    return handler


def test_api_external_intake_round_trip_without_socket(tmp_path):
    path = "/api/inbox/external"
    handler = _intake_handler(tmp_path)
    status, catalog = _intake_http(handler, "GET", path + "/capabilities")
    assert status == 200 and catalog["schema"] == "engine_capabilities_v1"
    status, listing = _intake_http(handler, "GET", path)
    assert status == 200 and listing == {"records": [], "upload_max_files": 3, "upload_max_kb": 1}

    note = "離線素材\n"
    manifest = {
        "external_id": "api-packet", "source_system": "synthetic-fixture", "version": "1",
        "generated_at": "2024-01-01T00:00:00Z",
        "files": [{"name": "notes.md", "type": "notes", "sha256": hashlib.sha256(note.encode("utf-8")).hexdigest()}],
    }
    payload = {"files": [{"name": "manifest.json", "text": json.dumps(manifest)},
                         {"name": "notes.md", "text": note}]}
    status, record = _intake_http(handler, "POST", path, payload)
    assert status == 200 and record["status"] == "received"
    assert record["manifest"]["external_id"] == "api-packet"
    assert _intake_http(handler, "GET", path + "/" + record["id"]) == (200, record)
    assert _intake_http(handler, "POST", path, payload) == (200, record)
    assert [row["id"] for row in _intake_http(handler, "GET", path)[1]["records"]] == [record["id"]]
    assert _intake_http(handler, "GET", path + "/%2e%2e%2fruns")[0] == 404
    assert not (tmp_path / "runs").exists()
    assert not (tmp_path / "strategies").exists()
    assert not (tmp_path / "data" / "shadow").exists()


def test_api_external_intake_post_guards_without_socket(tmp_path):
    path = "/api/inbox/external"
    handler = _intake_handler(tmp_path)

    assert _intake_http(handler, "POST", path, {}, signed=False)[0] == 403
    assert _intake_http(handler, "POST", path, {}, content_type="text/plain")[0] == 415
    assert _intake_http(handler, "POST", path, {}, content_length="bad")[0] == 400
    assert _intake_http(handler, "POST", path, {"files": [], "padding": "x" * 80_000})[0] == 413
    status, body = _intake_http(handler, "POST", path, {"files": [{"name": "../runs/params.json", "text": "x"}]})
    assert status == 400 and body["error"] and body["code"]
    handler.server._admission_closed = True
    assert _intake_http(handler, "POST", path, {})[0] == 409
    assert _intake_http(handler, "GET", path)[1]["records"] == []
    assert not (tmp_path / "runs").exists()


def test_api_external_intake_detail_combines_rule_and_research(tmp_path):
    path = "/api/inbox/external"
    handler = _intake_handler(tmp_path)
    rule = """schema: engine_rule_v1
market: {symbol: EURUSD, timeframe: M15}
entry: {type: market, direction: long}
exit: {stop: {type: price, value: 1.05}}
"""
    trades = ("strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r\n"
              "local-reference,EURUSD,long,2024-01-01T00:00:00Z,2024-01-01T00:30:00Z,1.25\n")
    payload = package([("rule.yaml", "rule", rule), ("trades.csv", "fx-research-trades v1", trades)])
    status, record = _intake_http(handler, "POST", path, payload)
    assert status == 200 and record["status"] == "draft"
    assert record["rules"][0]["precheck"]["rule_invalid"] == []
    research = record["research"][0]
    assert research["trades"][0]["r"] == 1.25
    assert research["comparison_basis"]["status"] == "reference_only"
    assert _intake_http(handler, "GET", path + "/" + record["id"]) == (200, record)


@pytest.mark.parametrize("marker", ["留出", "階段二", "第二階段", "第2段", "第２段", "阶段二", "第二阶段", "保留段", "影子"])
def test_row_scan_covers_all_cjk_block_words(tmp_path, marker):
    content = ("strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,source\n"
               f"s1,EURUSD,long,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,1,{marker}\n")
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    record = intake.ingest(package([("trades.csv", "fx-research-trades v1", content)]))
    assert record["disposition"] == "rejected"
    assert any(item.get("code") == "blocked_row_content" for item in record["rejections"])
