import hashlib
import json
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from fx.backtest import segments
from fx.data import config
from fx.screen import core, entry, legacy_review, remote, remote_worker, v2, v2_correlation, v2_rules, v2_second_round
from fx.screen.v2_lineage import LineageError
from screen_util import CFG, SEGS
from test_screen_remote_a9 import _a9_spec
from test_screen_v2_entry import _positive_yearly_run_many, _settings, _symbols
from test_screen_v2_second_round import _rules


def legacy_spec(tmp_path):
    spec = _a9_spec(tmp_path)
    freeze_path = Path(spec.code_dir) / "凍結.json"
    freeze = json.loads(freeze_path.read_bytes())
    metadata = freeze["current"].pop("screen_v2")
    freeze_path.write_text(json.dumps(freeze, ensure_ascii=False, indent=1))
    return spec, freeze_path, metadata


def test_qualified_a9_wire_freeze_matches_sender_and_worker_without_altering_original(tmp_path, monkeypatch):
    spec, freeze_path, metadata = legacy_spec(tmp_path)
    original = freeze_path.read_bytes()
    current = json.loads(original)["current"]
    def qualified(directory, candidate):
        assert Path(directory) == freeze_path.parent and candidate == current
        return metadata
    monkeypatch.setattr(legacy_review, "qualification_metadata", qualified)
    identity = remote_worker.frozen_identity(spec)
    bundle = tmp_path / "input.zip"
    remote._make_bundle(bundle, spec)
    worker_dir = tmp_path / "worker/strategies" / spec.code
    with zipfile.ZipFile(bundle) as archive:
        prefix = f"strategies/{spec.code}/"
        for path in archive.namelist():
            if path.startswith(prefix):
                archive.extract(path, tmp_path / "worker")
    wire = (worker_dir / "凍結.json").read_bytes()
    assert json.loads(wire)["current"] == {**current, "screen_v2": metadata}
    assert json.loads(wire)["history"] == json.loads(original)["history"]
    assert hashlib.sha256(wire).hexdigest() == identity["freeze_sha256"]
    assert identity == remote_worker.frozen_identity(replace(spec, code_dir=str(worker_dir)))
    assert identity["sheet_sha256"] == current["sheet_sha256"] and identity["code_sha256"] == current["code_sha256"]
    assert freeze_path.read_bytes() == original and not (worker_dir / legacy_review.RECEIPT_NAME).exists()
    assert remote_worker.frozen_snapshot_bytes(replace(spec, screen_authorization=None)) == original
    (worker_dir / "strategy.py").write_text("changed\n")
    with pytest.raises(ValueError, match="凍結版本不符"):
        remote_worker.frozen_identity(replace(spec, code_dir=str(worker_dir)))


def test_unqualified_legacy_cannot_run_remote_or_enter_normal_first_or_second_round(tmp_path, monkeypatch):
    spec, freeze_path, _ = legacy_spec(tmp_path)
    directory = freeze_path.parent
    current = json.loads(freeze_path.read_bytes())["current"]
    with pytest.raises(LineageError):
        legacy_review.effective_metadata(directory, current)
    with pytest.raises(ValueError, match="受控 A 類"):
        remote_worker.frozen_identity(spec)
    monkeypatch.setenv("FX_SCREEN_WORKER", "windows-test")
    assert entry._a_screen_worker([directory], {"mode": "v2"}) is None
    settings = _settings(tmp_path)
    monkeypatch.setattr(config, "settings", lambda: settings)
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, symbols=_symbols(), data_dir=tmp_path,
                        cache_dir=tmp_path / "cache", workers=1)
    monkeypatch.setattr(v2, "run_many", lambda *a, **kw: pytest.fail("Unqualified version reached market worker"))
    log = tmp_path / "validation.log"
    result = core.screen([directory], ctx=ctx, rules_submission=spec.screen_authorization["rules_submission"],
                         request_id="no-qualification", validation_log=log)
    assert not result["records"] and spec.code in result["refused"]
    assert not log.exists() and not (directory / "篩選記錄.json").exists()
    with pytest.raises(v2_second_round.SecondRoundError, match="凍結或依賴指紋"):
        v2_second_round._assert_frozen_version(directory, {"strategy_version": current["version"],
            "sheet_sha256": current["sheet_sha256"], "code_sha256": current["code_sha256"], "deps_sha256": None,
            "family_id": "a9-probe-family"})


@pytest.mark.parametrize("record_case", ["qualified", "missing_freeze", "damaged_receipt"])
@pytest.mark.parametrize("enabled", [True, False])
def test_holdout_seal_before_first_round_ledger_exists(tmp_path, monkeypatch, record_case, enabled):
    spec, freeze_path, _ = legacy_spec(tmp_path)
    directory = freeze_path.parent
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "settings", lambda: {"screen_v2": {"family_ledger": str(tmp_path / "absent.sqlite")}})
    monkeypatch.setattr(v2_rules, "snapshot_for_submission", lambda: _rules(enabled))
    if record_case == "damaged_receipt":
        (directory / legacy_review.RECEIPT_NAME).write_text("{")
    else:
        # This test covers consumers of the operator history. The assessment suite checks how it is issued.
        basis = "b"*64
        row = {"code": directory.name, "action": "qualify", "status": "qualified", "version": 1,
               "basis": basis, "revision": legacy_review._revision(basis, None), "previous": None}
        row["sha256"] = v2_rules.canonical_hash(row)
        (directory / legacy_review.RECEIPT_NAME).write_text(json.dumps(
            {"code": directory.name, "schema": 1, "history": [row]}))
        if record_case == "missing_freeze":
            freeze_path.unlink()
    meta = segments._v2_strategy_metadata(spec.code)
    assert segments.requires_v2_holdout_receipt("EURUSD", spec.code, metadata=meta, active=enabled)
    log = tmp_path / "holdout.log"
    with pytest.raises(segments.HoldoutError):
        segments.check_run({"holdout": ["2024-01-01", None]}, "2024-01-01", "2024-01-02",
                           segments.HoldoutPass(spec.code, log_path=log), symbol="EURUSD", timeframe="H1")
    assert not log.exists() and not (tmp_path / "absent.sqlite").exists()


@pytest.mark.parametrize("classification", ["A", "B"])
def test_native_freeze_keeps_its_own_metadata_and_wire_identity(tmp_path, monkeypatch, classification):
    spec = _a9_spec(tmp_path)
    path = Path(spec.code_dir) / "凍結.json"
    document = json.loads(path.read_bytes())
    meta = document["current"]["screen_v2"]
    meta["classification"] = classification
    if classification == "B":
        meta["source_evidence"] = {**meta["family_source_evidence"], "tunable_parameters": True}
    path.write_text(json.dumps(document, ensure_ascii=False, indent=3))
    monkeypatch.setattr(legacy_review, "qualification_metadata",
                        lambda *a: pytest.fail("Native freeze consulted legacy qualification"))
    monkeypatch.setenv("FX_SCREEN_WORKER", "windows-test")
    assert legacy_review.effective_metadata(path.parent, document["current"]) == meta
    assert entry._a_screen_worker([path.parent], {"mode": "v2"}) == ("windows-test" if classification == "A" else None)
    assert remote_worker.frozen_snapshot_bytes(spec) == path.read_bytes()
    if classification == "B":
        with pytest.raises(ValueError, match="受控 A 類"):
            remote_worker.frozen_identity(spec)
    normal = spec if classification == "A" else replace(spec, screen_authorization=None)
    assert remote_worker.frozen_identity(normal)["freeze_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.usefixtures("historical_class_a_screening")
@pytest.mark.parametrize("receipt_state", ["deleted", "corrupt"])
def test_missing_legacy_qualification_cannot_reuse_a_prior_winning_score(tmp_path, monkeypatch, receipt_state):
    spec, freeze_path, metadata = legacy_spec(tmp_path)
    directory = freeze_path.parent
    settings = _settings(tmp_path)
    monkeypatch.setattr(config, "settings", lambda: settings)
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, symbols=_symbols(), data_dir=tmp_path,
                        cache_dir=tmp_path / "cache", workers=1, progress=lambda *_: None)
    options = {"ctx": ctx, "rules_submission": spec.screen_authorization["rules_submission"],
               "request_id": "legacy-qualified", "validation_log": tmp_path / "validation.log"}
    identity = (spec.code, "EURUSD", metadata["family_id"], f"{spec.code}:v1",
                options["rules_submission"]["rules"]["config_sha256"])
    candidate_paths = dict(strategies_dir=directory.parent, cohort_dir=tmp_path / "cohorts")
    with monkeypatch.context() as approved:
        approved.setattr(legacy_review, "qualification_metadata", lambda *args: metadata)
        approved.setattr(v2, "run_many", _positive_yearly_run_many)
        scored = core.screen([directory], **options)["records"][spec.code]
        assert scored["legacy_qualification_sha256"] == v2_rules.canonical_hash(metadata)
        assert scored["first_round_passed"] is True
        assert v2_correlation.is_current_candidate(*identity, **candidate_paths)[0]
    if receipt_state == "corrupt":
        (directory / legacy_review.RECEIPT_NAME).write_text("{")
    else:
        assert not (directory / legacy_review.RECEIPT_NAME).exists()
    original_score = (directory / "篩選記錄.json").read_bytes()
    validation = options["validation_log"].read_bytes()
    monkeypatch.setattr(v2, "run_many", lambda *a, **kw: pytest.fail("Cached legacy score was dispatched again"))
    assert not v2_correlation.is_current_candidate(*identity, **candidate_paths)[0]
    result = core.screen([directory], **options)
    assert not result["records"].get(spec.code, {}).get("first_round_passed")
    assert spec.code in result["refused"]
    assert options["validation_log"].read_bytes() == validation
    assert (directory / "篩選記錄.json").read_bytes() == original_score
