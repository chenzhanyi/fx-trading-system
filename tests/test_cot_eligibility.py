from __future__ import annotations

import hashlib
import json

from fx.inbox import cot_eligibility as eligibility


IDEA = {"id": "I01", "core": {"condition": "CFTC COT 倉位必須同向才開倉"}, "rules": [], "parent": ""}
PACKET = {"ideas": [IDEA], "evidence": []}
REQS = [{"id": "eur_fund", "contract_code": "099741", "report_type": "tff",
         "category": "Leveraged Money", "series": "futures_only", "fields": ["net"]}]


def _verified_manifest():
    source_sha = eligibility.source_requirement_sha256(IDEA, PACKET)
    req_sha = hashlib.sha256(eligibility._canonical_bytes(REQS)).hexdigest()
    verification = {name: True for name in eligibility._REQUIRED_ATTESTATIONS}
    verification.update({"source_requirement_sha256": source_sha,
                         "cot_data_manifest_sha256": "a" * 64,
                         "requirements_sha256": req_sha})
    verification["verification_evidence_sha256"] = hashlib.sha256(
        eligibility._canonical_bytes(verification)).hexdigest()
    body = {"schema": eligibility.SCHEMA,
            "release_time_policy": eligibility.RELEASE_TIME_POLICY,
            "entries": {"source:I01": {"status": "verified", "source_fingerprint": "fp-1",
                "source_requirement_sha256": source_sha, "requirements": REQS,
                "verification": verification}}}
    body["manifest_sha256"] = hashlib.sha256(eligibility._canonical_bytes(body)).hexdigest()
    return body


def _trust_fixture(monkeypatch, *digests):
    monkeypatch.setattr(eligibility, "_reviewed_hashes", lambda **_kwargs: set(digests))


def test_source_digest_is_bound_and_only_exact_attested_manifest_unblocks(monkeypatch):
    manifest = _verified_manifest()
    _trust_fixture(monkeypatch, manifest["manifest_sha256"])
    result = {"blocked": True, "label": "需外部數據（COT），暫不可生成", "reason": "unverified"}
    released = eligibility.apply_dependency(result, key="source:I01", fingerprint="fp-1",
                                            idea=IDEA, packet=PACKET, manifest=manifest)
    assert released["blocked"] is False
    assert released["cot_binding"]["requirements"][0]["fields"] == ("net",)
    assert released["cot_binding"]["source_requirement_sha256"] == eligibility.source_requirement_sha256(IDEA, PACKET)
    assert released["cot_binding"]["release_time_policy"] == eligibility.RELEASE_TIME_POLICY


def test_new_authorization_requires_policy_but_legacy_freeze_remains_readable(monkeypatch):
    current = _verified_manifest()
    _trust_fixture(monkeypatch, current["manifest_sha256"])
    assert eligibility.authorize("source:I01", "fp-1", IDEA, PACKET, manifest=current)

    legacy = dict(current)
    legacy.pop("release_time_policy")
    legacy.pop("manifest_sha256")
    legacy["manifest_sha256"] = hashlib.sha256(eligibility._canonical_bytes(legacy)).hexdigest()
    _trust_fixture(monkeypatch, legacy["manifest_sha256"])
    assert eligibility.authorize("source:I01", "fp-1", IDEA, PACKET, manifest=legacy) is None
    old_binding = eligibility.authorize("source:I01", "fp-1", IDEA, PACKET,
        manifest=legacy, allow_legacy_release_time_policy=True)
    assert old_binding is not None and "release_time_policy" not in old_binding
    assert eligibility.verify_binding(old_binding, manifest=legacy)
    upgraded_binding = {**old_binding, "release_time_policy": eligibility.RELEASE_TIME_POLICY}
    assert not eligibility.verify_binding(upgraded_binding, manifest=legacy)


def test_unknown_release_policy_fails_closed(monkeypatch):
    manifest = _verified_manifest()
    manifest.pop("manifest_sha256")
    manifest["release_time_policy"] = "unreviewed-policy"
    manifest["manifest_sha256"] = hashlib.sha256(
        eligibility._canonical_bytes(manifest)).hexdigest()
    _trust_fixture(monkeypatch, manifest["manifest_sha256"])
    assert eligibility.authorize("source:I01", "fp-1", IDEA, PACKET,
                                 manifest=manifest) is None


def test_source_or_fingerprint_change_fails_closed(monkeypatch):
    manifest = _verified_manifest()
    _trust_fixture(monkeypatch, manifest["manifest_sha256"])
    changed = {**IDEA, "core": {"condition": "CFTC COT must align to trade"}}
    result = {"blocked": True}
    assert eligibility.authorize("source:I01", "fp-1", changed, PACKET, manifest=manifest) is None
    assert eligibility.authorize("source:I01", "different", IDEA, PACKET, manifest=manifest) is None


def test_source_binding_comparison_survives_json_tuple_to_list_roundtrip():
    original = {"requirements": [{"id": "x", "fields": ("long", "short")}],
                "nested": {"pin": "a" * 64}}
    archived = json.loads(json.dumps(original))
    assert original != archived
    assert eligibility._same_binding(archived, original)
    assert not eligibility._same_binding({**archived, "nested": {"pin": "b" * 64}}, original)


def test_initial_187_reviewed_manifest_is_immutable_history_only():
    digest = "9c6af5d82c5c5f4b8ffea27e705ee9bcc5c2ff0552372c79b851e07077cfeed7"
    path = eligibility.config.CONFIG_DIR / "cot" / "eligibility-history" / f"{digest}.json"
    manifest = eligibility.load_manifest(path)
    assert len(manifest["entries"]) == 187
    assert all(entry["status"] == "blocked_unverified" and entry["requirements"] is None
               for entry in manifest["entries"].values())


def test_frozen_binding_uses_reviewed_historical_manifest_after_current_advances(tmp_path, monkeypatch):
    import json
    import copy

    old = _verified_manifest()
    _trust_fixture(monkeypatch, old["manifest_sha256"])
    old_binding = eligibility.authorize("source:I01", "fp-1", IDEA, PACKET, manifest=old)
    assert old_binding is not None

    current = copy.deepcopy(old)
    current["entries"]["source:I02"] = {"status": "blocked_unverified", "source_fingerprint": "fp-2",
                                          "requirements": None, "verification": None}
    current.pop("manifest_sha256", None)
    current["manifest_sha256"] = hashlib.sha256(eligibility._canonical_bytes(current)).hexdigest()
    (tmp_path / "eligibility-history").mkdir()
    history = tmp_path / "eligibility-history"
    (history / f"{old['manifest_sha256']}.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    (history / f"{current['manifest_sha256']}.json").write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(eligibility.config, "cot_data_dir", lambda: tmp_path)
    monkeypatch.setattr(eligibility, "current_eligibility_manifest_sha256",
                        lambda **_kwargs: current["manifest_sha256"])
    _trust_fixture(monkeypatch, current["manifest_sha256"], old["manifest_sha256"])
    assert eligibility.verify_binding(old_binding)

    unknown = {**old_binding, "eligibility_manifest_sha256": "e" * 64}
    assert not eligibility.verify_binding(unknown)


def test_binding_carries_pinned_warmup_only_for_explicit_history_requirements(monkeypatch):
    manifest = _verified_manifest()
    entry = manifest["entries"]["source:I01"]
    requirement = {**REQS[0], "minimum_history_reports": 52}
    entry["requirements"] = [requirement]
    verification = entry["verification"]
    verification["requirements_sha256"] = hashlib.sha256(
        eligibility._canonical_bytes([requirement])).hexdigest()
    verification["cot_warmup_manifest_sha256"] = "7" * 64
    verification["cot_warmup_requirement_ids"] = [requirement["id"]]
    verification["historical_warmup_prefix"] = True
    verification["verification_evidence_sha256"] = hashlib.sha256(
        eligibility._canonical_bytes({k: v for k, v in verification.items()
                                      if k != "verification_evidence_sha256"})).hexdigest()
    manifest.pop("manifest_sha256", None)
    manifest["manifest_sha256"] = hashlib.sha256(eligibility._canonical_bytes(manifest)).hexdigest()
    _trust_fixture(monkeypatch, manifest["manifest_sha256"])

    binding = eligibility.authorize("source:I01", "fp-1", IDEA, PACKET, manifest=manifest)
    assert binding["cot_warmup_manifest_sha256"] == "7" * 64
    assert eligibility.verify_binding(binding, manifest=manifest)
    malformed = {**binding, "cot_warmup_requirement_ids": []}
    assert not eligibility.verify_binding(malformed, manifest=manifest)


def test_archive_current_manifest_preserves_exact_immutable_bytes(tmp_path, monkeypatch):
    manifest = _verified_manifest()
    _trust_fixture(monkeypatch, manifest["manifest_sha256"])
    monkeypatch.setattr(eligibility, "current_eligibility_manifest_sha256",
                        lambda **_kwargs: manifest["manifest_sha256"])
    monkeypatch.setattr(eligibility.config, "cot_data_dir", lambda: tmp_path)
    current = tmp_path / "eligibility.json"
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    current.write_bytes(raw)
    archived = eligibility.archive_current_manifest()
    assert archived == tmp_path / "eligibility-history" / f"{manifest['manifest_sha256']}.json"
    assert archived.read_bytes() == raw
    assert eligibility.archive_current_manifest() == archived
    assert archived.read_bytes() == raw


def test_three_source_review_manifest_pins_actual_warmup_prefix_contract():
    digest = "4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285"
    path = (eligibility.config.CONFIG_DIR / "cot" / "eligibility-history" / f"{digest}.json")
    manifest = eligibility.load_manifest(path)
    # This immutable release remains valid as a historical artifact after an
    # additive current manifest supersedes it.
    assert digest in eligibility._read_registry()["reviewed_manifest_sha256s"]
    assert manifest["manifest_sha256"] == digest
    verified = {key: entry for key, entry in manifest["entries"].items()
                if entry["status"] == "verified"}
    assert set(verified) == {"1q2OhsZVCBU:I01", "cV7jNJ9pOAw:I01", "i0obul0-TtM:I01"}
    for key in ("1q2OhsZVCBU:I01", "i0obul0-TtM:I01"):
        verification = verified[key]["verification"]
        assert verification["cot_warmup_manifest_sha256"] == (
            "afe25dc81cddf58d71c5d9a22c04fdde54d61f9ed4d0dc9d912fc11492c8774e")
        assert verification["cot_warmup_requirement_ids"] == ["gold_noncommercial"]
        assert verification["historical_warmup_prefix"] is True
        binding = eligibility.authorize(
            key, verified[key]["source_fingerprint"],
            {"id": "I01", "core": {"condition": "CFTC COT"}, "rules": [], "parent": ""},
            {"ideas": [], "evidence": []}, manifest=manifest)
        # The test manifest is pinned structurally; source-specific authorization
        # still requires the exact source text and is covered by isolated intake.
        assert binding is None
    assert verified["cV7jNJ9pOAw:I01"]["verification"].get("cot_warmup_manifest_sha256") is None
    assert len(manifest["entries"]) == 187 and len(verified) == 3


def test_tracked_registry_adds_reviewed_artifact_without_code_constant_update(tmp_path, monkeypatch):
    config_root = tmp_path / "config"
    history = config_root / "cot" / "eligibility-history"
    history.mkdir(parents=True)
    manifest = _verified_manifest()
    digest = manifest["manifest_sha256"]
    (history / f"{digest}.json").write_text(json.dumps(manifest), encoding="utf-8")
    registry_body = {"schema": eligibility.REGISTRY_SCHEMA,
                     "current_manifest_sha256": digest,
                     "reviewed_manifest_sha256s": [digest]}
    registry_body["registry_sha256"] = hashlib.sha256(
        eligibility._canonical_bytes(registry_body)).hexdigest()
    registry_path = config_root / "cot" / "eligibility-registry.json"
    registry_path.write_text(json.dumps(registry_body), encoding="utf-8")
    monkeypatch.setattr(eligibility.config, "CONFIG_DIR", config_root)
    monkeypatch.setattr(eligibility.config, "cot_data_dir", lambda: tmp_path / "data")

    # Module-level compatibility constants remain at their shipped values;
    # authorization follows the reviewed registry contents at runtime.
    assert eligibility.current_eligibility_manifest_sha256() == digest
    assert eligibility.reviewed_eligibility_manifest_sha256s() == (digest,)
    assert eligibility.load_manifest(expected_sha256=digest)["manifest_sha256"] == digest
    assert eligibility.verify_binding(
        eligibility.authorize("source:I01", "fp-1", IDEA, PACKET,
                              manifest=manifest))

    registry_body["current_manifest_sha256"] = "e" * 64
    registry_path.write_text(json.dumps(registry_body), encoding="utf-8")
    with __import__("pytest").raises(eligibility.CotEligibilityError, match="registry SHA"):
        eligibility.current_eligibility_manifest_sha256()
