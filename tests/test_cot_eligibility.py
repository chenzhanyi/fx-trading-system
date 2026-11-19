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
            "entries": {"source:I01": {"status": "verified", "source_fingerprint": "fp-1",
                "source_requirement_sha256": source_sha, "requirements": REQS,
                "verification": verification}}}
    body["manifest_sha256"] = hashlib.sha256(eligibility._canonical_bytes(body)).hexdigest()
    return body


def test_source_digest_is_bound_and_only_exact_attested_manifest_unblocks(monkeypatch):
    manifest = _verified_manifest()
    monkeypatch.setattr(eligibility, "PINNED_ELIGIBILITY_MANIFEST_SHA256", manifest["manifest_sha256"])
    result = {"blocked": True, "label": "需外部數據（COT），暫不可生成", "reason": "unverified"}
    released = eligibility.apply_dependency(result, key="source:I01", fingerprint="fp-1",
                                            idea=IDEA, packet=PACKET, manifest=manifest)
    assert released["blocked"] is False
    assert released["cot_binding"]["requirements"][0]["fields"] == ("net",)
    assert released["cot_binding"]["source_requirement_sha256"] == eligibility.source_requirement_sha256(IDEA, PACKET)


def test_source_or_fingerprint_change_fails_closed(monkeypatch):
    manifest = _verified_manifest()
    monkeypatch.setattr(eligibility, "PINNED_ELIGIBILITY_MANIFEST_SHA256", manifest["manifest_sha256"])
    changed = {**IDEA, "core": {"condition": "CFTC COT must align to trade"}}
    result = {"blocked": True}
    assert eligibility.authorize("source:I01", "fp-1", changed, PACKET, manifest=manifest) is None
    assert eligibility.authorize("source:I01", "different", IDEA, PACKET, manifest=manifest) is None


def test_initial_187_reviewed_manifest_is_immutable_history_only():
    path = (eligibility.config.CONFIG_DIR / "cot" / "eligibility-history" /
            f"{eligibility.PINNED_ELIGIBILITY_MANIFEST_SHA256}.json")
    manifest = eligibility.load_manifest(path)
    assert len(manifest["entries"]) == 187
    assert all(entry["status"] == "blocked_unverified" and entry["requirements"] is None
               for entry in manifest["entries"].values())


def test_frozen_binding_uses_reviewed_historical_manifest_after_current_advances(tmp_path, monkeypatch):
    import json
    import copy

    old = _verified_manifest()
    monkeypatch.setattr(eligibility, "PINNED_ELIGIBILITY_MANIFEST_SHA256", old["manifest_sha256"])
    monkeypatch.setattr(eligibility, "REVIEWED_ELIGIBILITY_MANIFEST_SHA256S", ())
    old_binding = eligibility.authorize("source:I01", "fp-1", IDEA, PACKET, manifest=old)
    assert old_binding is not None

    current = copy.deepcopy(old)
    current["entries"]["source:I02"] = {"status": "blocked_unverified", "source_fingerprint": "fp-2",
                                          "requirements": None, "verification": None}
    current.pop("manifest_sha256", None)
    current["manifest_sha256"] = hashlib.sha256(eligibility._canonical_bytes(current)).hexdigest()
    (tmp_path / "eligibility-history").mkdir()
    (tmp_path / "eligibility-history" / f"{old['manifest_sha256']}.json").write_text(
        json.dumps(old, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "eligibility.json").write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(eligibility.config, "cot_data_dir", lambda: tmp_path)
    monkeypatch.setattr(eligibility, "PINNED_ELIGIBILITY_MANIFEST_SHA256", current["manifest_sha256"])
    monkeypatch.setattr(eligibility, "REVIEWED_ELIGIBILITY_MANIFEST_SHA256S", (old["manifest_sha256"],))
    assert eligibility.verify_binding(old_binding)

    unknown = {**old_binding, "eligibility_manifest_sha256": "e" * 64}
    assert not eligibility.verify_binding(unknown)


def test_archive_current_manifest_preserves_exact_immutable_bytes(tmp_path, monkeypatch):
    manifest = _verified_manifest()
    monkeypatch.setattr(eligibility, "PINNED_ELIGIBILITY_MANIFEST_SHA256", manifest["manifest_sha256"])
    monkeypatch.setattr(eligibility.config, "cot_data_dir", lambda: tmp_path)
    current = tmp_path / "eligibility.json"
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    current.write_bytes(raw)
    archived = eligibility.archive_current_manifest()
    assert archived == tmp_path / "eligibility-history" / f"{manifest['manifest_sha256']}.json"
    assert archived.read_bytes() == raw
    assert eligibility.archive_current_manifest() == archived
    assert archived.read_bytes() == raw
