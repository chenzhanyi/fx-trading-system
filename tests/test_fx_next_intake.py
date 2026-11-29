import hashlib
import json

import pytest

from fx.external.intake import ExternalIntake, IntakeError, _canonical, _parse_manifest, _sha


HEADER = "strategy_id,symbol,direction,entry_time_utc,exit_time_utc,r,exit_reason,r_double,mfe_r,mae_r,strategy_type,timeframe,variant,source"
ROW = "s1,EURUSD,long,2018-01-01T00:00:00Z,2018-01-01T01:00:00Z,1,tp,1,1.2,-0.2,順勢追蹤,H1,作者原版,test"
TRADE = HEADER + "\n" + ROW + "\n"


def test_explicit_fx_next_import_is_repeatable_and_preserves_input_bytes(tmp_path, monkeypatch):
    content = "\ufeff" + TRADE
    raw = content.encode("utf-8")
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    payload = {"source_format": "fx-next-v1", "files": [{"name": "round.csv", "text": content}]}
    first = intake.ingest(payload)
    second = intake.ingest(payload)
    assert second == first
    assert first["research"][0]["adapter"] == "fx-next-v1"
    assert first["research"][0]["input_sha256"] == hashlib.sha256(raw).hexdigest()
    assert first["research"][0]["valid_rows"] == 1
    assert first["research"][0]["trades"][0]["usage"]["source_period_ok"] is True
    assert len(intake.list_records()) == 1
    assert (tmp_path / "data/external_intake/records" / first["id"] / "original/round.csv").read_bytes() == raw


def test_fx_next_sidecar_claim_must_match_exact_trade_bytes(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    payload = {"source_format": "fx-next-v1", "files": [
        {"name": "round.csv", "text": "a,b\n1,2\n"},
        {"name": "round-manifest.json", "text": json.dumps({"format": "fx-round-trades-manifest", "version": 1, "trades_sha256": "0" * 64})},
    ]}
    with pytest.raises(IntakeError, match="trades_sha256"):
        intake.ingest(payload)
    assert intake.list_records() == []
    assert not (tmp_path / "data/external_intake/records").exists()


def test_fx_next_sidecar_provenance_is_visible_without_trusting_claims(tmp_path, monkeypatch):
    trade = TRADE
    native = {"format": "fx-round-trades-manifest", "version": 1,
              "trades_sha256": hashlib.sha256(trade.encode()).hexdigest(),
              "periods": {"validate": "claim"}, "status": "approved", "run_id": "r-1"}
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    record = intake.ingest({"source_format": "fx-next-v1", "files": [
        {"name": "round.csv", "text": trade},
        {"name": "manifest.json", "text": json.dumps(native)},
    ]})
    research = record["research"][0]
    assert "status" not in research["source_manifest"]
    assert any(flag["field"] == "round.csv.provenance.status" for flag in record["ignored_flags"])
    assert research["adapter"] == "fx-next-v1"
    assert len(research["normalized_sha256"]) == 64
    assert record["disposition"] == "received"
    record_dir = tmp_path / "data/external_intake/records" / record["id"]
    assert (record_dir / "original/manifest.json").read_bytes() == json.dumps(native).encode()


def _legacy_payload(files, *, source_system="fx-next"):
    declared = [{"name": name, "type": typ, "sha256": _sha(data)} for name, typ, data in files]
    manifest = {"external_id": "legacy-round", "source_system": source_system, "version": "1",
                "generated_at": "2020-01-01T00:00:00Z", "files": declared}
    entries = [{"name": name, "text": data.decode("utf-8")} for name, _, data in files]
    entries.append({"name": "manifest.json", "text": _canonical(manifest).decode("utf-8")})
    return {"files": entries}


def test_legacy_fx_next_source_system_adapts_multiple_trades_and_preserves_json_array(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=6, max_file_bytes=10000)
    array = json.dumps([{"strategy_id": "s1", "symbol": "EURUSD", "direction": "long",
                         "entry_time_utc": "2018-01-01T00:00:00Z", "exit_time_utc": "2018-01-01T01:00:00Z",
                         "r": 1, "strategy_type": "順勢追蹤", "variant": "作者原版"}], ensure_ascii=False).encode()
    record = intake.ingest(_legacy_payload([
        ("one.csv", "fx-research-trades v1", TRADE.encode()),
        ("two.json", "fx-research-trades v1", array),
    ]))
    groups = [item for item in record["research"] if item.get("adapter") == "fx-next-v1"]
    assert len(groups) == 1
    assert groups[0]["name"] == "one.csv" and groups[0]["valid_rows"] == 1
    local = next(group for group in record["research"] if group["name"] == "two.json")
    assert "adapter" not in local and local["valid_rows"] == 1


@pytest.mark.parametrize("local_json", [
    [{"strategy_id": "s1", "symbol": "EURUSD", "direction": "long",
      "entry_time_utc": "2018-01-01T00:00:00Z", "exit_time_utc": "2018-01-01T01:00:00Z", "r": 1}],
    {"schema": "fx-research-trades_v1", "trades": [{"strategy_id": "s1", "symbol": "EURUSD",
      "direction": "long", "entry_time_utc": "2018-01-01T00:00:00Z",
      "exit_time_utc": "2018-01-01T01:00:00Z", "r": 1}]},
])
def test_legacy_fx_next_source_system_preserves_local_json_callers(tmp_path, local_json):
    intake = ExternalIntake(tmp_path, max_files=3, max_file_bytes=10000)
    payload = _legacy_payload([("local.json", "fx-research-trades v1",
                                json.dumps(local_json).encode())])
    record = intake.ingest(payload)
    assert len(record["research"]) == 1
    assert record["research"][0]["valid_rows"] == 1
    assert "adapter" not in record["research"][0]


@pytest.mark.parametrize("payload_json", [
    [{"strategy_id": "s1"}],
    {"trades": [{"strategy_id": "s1"}]},
    {"format": "unknown", "version": 1, "trades": []},
    {"schema": "fx-research-trades_v1", "trades": []},
])
def test_explicit_fx_next_rejects_non_native_json_formats(tmp_path, payload_json):
    intake = ExternalIntake(tmp_path, max_files=3, max_file_bytes=10000)
    record = intake.ingest({"source_format": "fx-next-v1", "files": [
        {"name": "round.json", "text": json.dumps(payload_json)},
    ]})
    group = record["research"][0]
    assert group["adapter"] == "fx-next-v1"
    assert group["valid_rows"] == 0
    assert any(item["code"] == "invalid_file" for item in record["rejections"])


def test_legacy_fx_next_sidecar_hash_matches_one_file_and_orphan_is_rejected(tmp_path):
    trade = TRADE.encode()
    sidecar = json.dumps({"format": "fx-round-trades-manifest", "version": 1,
                          "trades_sha256": _sha(trade)}).encode()
    intake = ExternalIntake(tmp_path / "linked", max_files=5, max_file_bytes=10000)
    linked = intake.ingest(_legacy_payload([
        ("round.csv", "fx-research-trades v1", trade),
        ("anything.json", "fx-round-trades-manifest", sidecar),
    ]))
    assert linked["research"][0]["valid_rows"] == 1
    with pytest.raises(IntakeError, match="orphan"):
        ExternalIntake(tmp_path / "orphan", max_files=4, max_file_bytes=10000).ingest(_legacy_payload([
            ("anything.json", "fx-round-trades-manifest", sidecar),
        ], source_system="other"))


def test_adapter_receipt_reimport_and_policy_change_reassess_without_stale_dedup(tmp_path):
    periods_a = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"], "holdout": ["2024-01-01", None]}
    periods_b = {"tune": ["2015-01-01", "2017-01-01"], "validate": ["2017-01-01", "2021-01-01"], "holdout": ["2021-01-01", None]}
    intake_a = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000, segments=periods_a)
    payload = {"source_format": "fx-next-v1", "files": [{"name": "round.csv", "text": TRADE}]}
    first = intake_a.ingest(payload)
    again = intake_a.ingest(payload)
    assert again["id"] == first["id"]
    intake_b = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000, segments=periods_b)
    reassessed = intake_b.ingest(payload)
    assert reassessed["id"] != first["id"]
    assert reassessed["research"][0]["trades"][0]["usage"]["entry_segment"] == "validation"
    assert len(intake_b.list_records()) == 2


def test_identical_pre_adapter_receipt_is_preserved_and_adapter_retry_creates_new_detail(tmp_path):
    intake = ExternalIntake(tmp_path, max_files=4, max_file_bytes=10000)
    payload = _legacy_payload([("round.csv", "fx-research-trades v1", TRADE.encode())])
    files = {entry["name"]: entry["text"].encode() for entry in payload["files"]}
    manifest_name = "manifest.json"
    manifest = _parse_manifest(manifest_name, files[manifest_name])
    declared = {entry["name"]: entry for entry in manifest["files"]}
    legacy = intake._record(manifest, files, declared, disposition="received", rejections=[], ignored_flags=[],
                            rules=[], research=[{"name": "round.csv", "trades": [], "valid_rows": 0}])
    retried = intake.ingest(payload)
    assert retried["id"] != legacy["id"]
    assert intake.get_record(legacy["id"])["research"][0]["valid_rows"] == 0
    assert retried["research"][0]["valid_rows"] == 1
