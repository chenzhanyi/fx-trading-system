from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing

import pytest

from fx.screen.v2_lineage import LineageError, LineageLedger
from fx.screen.v2_rules import (LEGACY_RULESET_ID, canonical_hash, load_rules,
                                snapshot_for_submission, submission_snapshot, validate_rules)


H1 = "1" * 64
H2 = "2" * 64
H3 = "3" * 64
EVIDENCE_A = {"fixed_parameters": True, "no_result_driven_edits": True,
              "references": [{"uri": "evidence://idea/alpha", "sha256": H1}]}
EVIDENCE_B = {"tunable_parameters": True,
              "references": [{"uri": "evidence://idea/beta", "sha256": H2}]}
FINGERPRINTS = {"sheet_sha256": H1, "code_sha256": H2}


def ledger(tmp_path):
    return LineageLedger(tmp_path / "lineage.sqlite3")


def register(db, *, symbol="EURUSD", family="alpha", version="v1", evidence=EVIDENCE_A,
             classification="A", fingerprints=FINGERPRINTS):
    return db.register_family(symbol, family, classification, evidence,
                              strategy_code=f"{family}_i01", version_id=version,
                              freeze_fingerprints=fingerprints)


def reserve(db, version="v1", req="job-1", fingerprints=FINGERPRINTS):
    return db.reserve_first_round("EURUSD", "alpha", version, req, fingerprints, snapshot_for_submission())


def _process_reserve(path, family, request_id, rules_snapshot):
    item = LineageLedger(path).reserve_first_round("EURUSD", family, "v1", request_id,
                                                    FINGERPRINTS, rules_snapshot)
    return item.family_n, item.request_fingerprint


def _process_reserve_args(args):
    return _process_reserve(*args)


def test_rules_snapshot_canonical_hash_and_legacy_routing():
    snap = load_rules()
    assert snap.enabled is False
    assert snap.config_sha256 == canonical_hash(snap.config)
    assert snap.config["family"]["maximum_upgrades"] == 2
    tree = snap.config
    tree["enabled"] = True
    assert load_rules().enabled is False
    legacy = snapshot_for_submission()
    assert legacy.ruleset_id == LEGACY_RULESET_ID
    assert legacy.mode == "legacy"
    assert legacy.config_sha256 == snap.config_sha256
    payload = submission_snapshot({"gates": 5}, {"dev": ["2015", "2024"]})
    digest = payload.pop("snapshot_sha256")
    assert digest == canonical_hash(payload)
    assert payload["legacy"]["config"] == {"gates": 5}


def test_rule_validation_rejects_mutated_critical_thresholds():
    rules = load_rules().config
    rules["A"]["A4"]["threshold"] = 0.8
    with pytest.raises(ValueError, match="A4"):
        validate_rules(rules)
    rules = load_rules().config
    rules["intervals"]["b_tune"]["end_exclusive"] = "2022-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="intervals"):
        validate_rules(rules)


def test_family_registration_requires_auditable_immutable_provenance(tmp_path):
    db = ledger(tmp_path)
    with pytest.raises(LineageError, match="hashed source"):
        db.register_family("EURUSD", "alpha", "A", {"fixed_parameters": True})
    register(db)
    assert db.get_family("EURUSD", "alpha")["classification"] == "A"
    with pytest.raises(LineageError, match="immutable"):
        db.register_family("EURUSD", "alpha", "B", EVIDENCE_B,
                           strategy_code="alpha_i01", version_id="v1", freeze_fingerprints=FINGERPRINTS)
    with pytest.raises(LineageError, match="immutable"):
        db.register_family("EURUSD", "alpha", "A", {**EVIDENCE_A, "references": [
            {"uri": "evidence://changed", "sha256": H3}]}, strategy_code="alpha_i01", version_id="v1",
                           freeze_fingerprints=FINGERPRINTS)


def test_upgrade_reason_precedes_binding_and_caps_are_enforced(tmp_path):
    db = ledger(tmp_path)
    register(db)
    with pytest.raises(LineageError, match="declare_upgrade"):
        db.bind_upgrade("EURUSD", "alpha", "v2", "alpha_i02", {"sheet_sha256": H2, "code_sha256": H3}, EVIDENCE_A)
    db.declare_upgrade("EURUSD", "alpha", "v2", "implementation fidelity fix", "variant with corrected entry guard", EVIDENCE_A)
    bound = db.bind_upgrade("EURUSD", "alpha", "v2", "alpha_i02", {"sheet_sha256": H2, "code_sha256": H3}, EVIDENCE_A)
    assert bound["upgrades"] == 1
    assert bound["versions"][1]["upgrade_reason"] == "implementation fidelity fix"
    db.declare_upgrade("EURUSD", "alpha", "v3", "cost/lot risk control correction", "fixed lot handling", EVIDENCE_A)
    db.bind_upgrade("EURUSD", "alpha", "v3", "alpha_i03", {"sheet_sha256": H3, "code_sha256": H1}, EVIDENCE_A)
    with pytest.raises(LineageError, match="two-upgrade"):
        db.declare_upgrade("EURUSD", "alpha", "v4", "third change", "variant four", EVIDENCE_A)
    assert db.get_family("EURUSD", "alpha")["upgrades"] == 2


def test_family_identity_evidence_is_stable_while_version_evidence_changes(tmp_path):
    db = ledger(tmp_path)
    family_source = {"references": [{"uri": "original-idea:alpha", "sha256": H1}]}
    v1_evidence = {"fixed_parameters": True, "no_result_driven_edits": True,
                   "references": [{"uri": "rule-sheet:alpha/v1", "sha256": H2}]}
    db.register_family("EURUSD", "alpha", "A", family_source, version_evidence=v1_evidence,
                       strategy_code="alpha_i01", version_id="v1", freeze_fingerprints=FINGERPRINTS)
    before = db.get_family("EURUSD", "alpha")["source_hash"]
    v2_evidence = {"fixed_parameters": True, "no_result_driven_edits": True,
                   "references": [{"uri": "rule-sheet:alpha/v2", "sha256": H3}]}
    db.declare_upgrade("EURUSD", "alpha", "v2", "implementation fidelity correction", "fix stop handling", v2_evidence)
    db.bind_upgrade("EURUSD", "alpha", "v2", "alpha_i02", {"sheet_sha256": H2, "code_sha256": H3}, v2_evidence)
    after = db.get_family("EURUSD", "alpha")
    assert after["source_hash"] == before
    assert after["versions"][1]["source_evidence"] == v2_evidence


def test_family_n_is_distinct_family_per_symbol_and_request_is_bound(tmp_path):
    db = ledger(tmp_path)
    register(db)
    first = reserve(db)
    assert first.family_n == 1
    assert reserve(db).request_fingerprint == first.request_fingerprint
    with pytest.raises(LineageError, match="request_id and inputs"):
        reserve(db, req="different-job")
    register(db, family="beta", version="b1", evidence=EVIDENCE_B, classification="B")
    second = db.reserve_first_round("EURUSD", "beta", "b1", "job-beta", FINGERPRINTS, snapshot_for_submission())
    assert second.family_n == 2
    register(db, symbol="XAUUSD", family="alpha", version="a1")
    third = db.reserve_first_round("XAUUSD", "alpha", "a1", "job-xau", FINGERPRINTS, snapshot_for_submission())
    assert third.family_n == 1


def test_restart_request_identity_and_reuse_across_versions(tmp_path):
    db = ledger(tmp_path)
    register(db)
    first = reserve(db, req="persistent-job")
    restarted = LineageLedger(db.path)
    assert restarted.reserve_first_round("EURUSD", "alpha", "v1", "persistent-job",
                                         FINGERPRINTS, snapshot_for_submission()) == first
    db.declare_upgrade("EURUSD", "alpha", "v2", "correct implementation fidelity", "fixed boundary", EVIDENCE_A)
    fingerprints2 = {"sheet_sha256": H2, "code_sha256": H3}
    db.bind_upgrade("EURUSD", "alpha", "v2", "alpha_i02", fingerprints2, EVIDENCE_A)
    with pytest.raises(LineageError, match="request_id"):
        db.reserve_first_round("EURUSD", "alpha", "v2", "persistent-job", fingerprints2, snapshot_for_submission())


def test_snapshot_requires_explicit_false_mode_and_matching_config_hash(tmp_path):
    db = ledger(tmp_path)
    register(db)
    snap = load_rules().as_dict()
    for invalid in ({"ruleset_id": "legacy_five_gate_v1", "config_sha256": "0" * 64},
                    {**snap, "enabled": None},
                    {**snap, "config": {**snap["config"], "enabled": True}}):
        with pytest.raises(LineageError, match="snapshot"):
            db.reserve_first_round("EURUSD", "alpha", "v1", "bad-snapshot", FINGERPRINTS, invalid)


def test_concurrent_same_family_reservation_is_idempotent(tmp_path):
    db = ledger(tmp_path)
    register(db)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: reserve(db), range(8)))
    assert {x.family_n for x in results} == {1}
    assert len({x.request_fingerprint for x in results}) == 1
    with closing(db._connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM first_round_reservations").fetchone()[0] == 1


def test_multiprocess_same_and_distinct_family_allocations_are_atomic(tmp_path):
    db = ledger(tmp_path)
    register(db, family="alpha", version="v1")
    register(db, family="beta", version="v1", evidence=EVIDENCE_B, classification="B")
    register(db, family="gamma", version="v1", evidence=EVIDENCE_B, classification="B")
    snapshot = snapshot_for_submission().as_dict()
    with ProcessPoolExecutor(max_workers=6) as pool:
        same = list(pool.map(_process_reserve_args,
                             [(str(db.path), "alpha", "proc-alpha", snapshot)] * 6))
    assert {item[0] for item in same} == {1}
    with ProcessPoolExecutor(max_workers=2) as pool:
        distinct = list(pool.map(_process_reserve_args,
                                 [(str(db.path), family, f"proc-{family}", snapshot)
                                  for family in ("beta", "gamma")]))
    assert {item[0] for item in distinct} == {2, 3}


def test_versions_require_upgrade_and_only_three_can_enter_first_round(tmp_path):
    db = ledger(tmp_path)
    register(db)
    with pytest.raises(LineageError, match="declare_upgrade"):
        db.register_family("EURUSD", "alpha", "A", EVIDENCE_A, strategy_code="alpha_i02",
                           version_id="v2", freeze_fingerprints={"sheet_sha256": H2, "code_sha256": H3})
    db.reserve_first_round("EURUSD", "alpha", "v1", "job-v1", FINGERPRINTS, snapshot_for_submission())
    for i, (version, code, fingerprints) in enumerate([
        ("v2", "alpha_i02", {"sheet_sha256": H2, "code_sha256": H3}),
        ("v3", "alpha_i03", {"sheet_sha256": H3, "code_sha256": H1}),
    ], start=2):
        db.declare_upgrade("EURUSD", "alpha", version, f"valid change {i}", f"variant {i}", EVIDENCE_A)
        db.bind_upgrade("EURUSD", "alpha", version, code, fingerprints, EVIDENCE_A)
        db.reserve_first_round("EURUSD", "alpha", version, f"job-{version}", fingerprints, snapshot_for_submission())
    with closing(db._connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM first_round_reservations WHERE symbol='EURUSD' AND family_id='alpha'").fetchone()[0] == 3
    assert db.family_n("EURUSD", "alpha") == 1
    with pytest.raises(LineageError, match="two-upgrade"):
        db.declare_upgrade("EURUSD", "alpha", "v4", "third change", "variant four", EVIDENCE_A)


def test_holdout_reservation_is_single_use_fail_closed_and_blocks_upgrade(tmp_path):
    db = ledger(tmp_path)
    register(db)
    db.reserve_first_round("EURUSD", "alpha", "v1", "screen-request", FINGERPRINTS, snapshot_for_submission())
    cfg = load_rules().config
    cfg["enabled"] = True
    rules = {"ruleset_id": "two_round_v2", "enabled": True, "mode": "v2",
             "config": cfg, "config_sha256": canonical_hash(cfg)}
    reservation = db.reserve_holdout("EURUSD", "alpha", "v1", "holdout-request",
                                     "2024-01-01T00:00:00Z", "2026-11-19T00:00:00Z", rules)
    assert db.holdout_reservation(reservation.reservation_id)["status"] == "reserved"
    with pytest.raises(LineageError, match="already reserved"):
        db.reserve_holdout("EURUSD", "alpha", "v1", "retry", reservation.start,
                           reservation.end_exclusive, rules)
    with pytest.raises(LineageError, match="after holdout"):
        db.declare_upgrade("EURUSD", "alpha", "v2", "implementation correction", "variant", EVIDENCE_A)
    db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                       version_id="v1", strategy_code="alpha_i01")
    assert db.holdout_reservation(reservation.reservation_id)["status"] == "consumed"
    with pytest.raises(LineageError, match="already used"):
        db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                           version_id="v1", strategy_code="alpha_i01")


def test_failed_holdout_cannot_be_reserved_again_after_restart(tmp_path):
    db = ledger(tmp_path)
    register(db)
    db.reserve_first_round("EURUSD", "alpha", "v1", "screen-request", FINGERPRINTS, snapshot_for_submission())
    cfg = load_rules().config
    cfg["enabled"] = True
    rules = {"ruleset_id": "two_round_v2", "enabled": True, "mode": "v2",
             "config": cfg, "config_sha256": canonical_hash(cfg)}
    reservation = db.reserve_holdout("EURUSD", "alpha", "v1", "holdout-request",
                                     "2024-01-01T00:00:00Z", "2026-11-19T00:00:00Z", rules)
    LineageLedger(db.path).fail_holdout(reservation.reservation_id, "synthetic interruption")
    assert LineageLedger(db.path).holdout_reservation(reservation.reservation_id)["status"] == "failed_closed"
    with pytest.raises(LineageError, match="already reserved"):
        LineageLedger(db.path).reserve_holdout("EURUSD", "alpha", "v1", "retry", reservation.start,
                                               reservation.end_exclusive, rules)
