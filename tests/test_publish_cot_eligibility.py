import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import publish_cot_eligibility as publisher
from fx.shadow.hosts import Host


def _release_fixture(tmp_path, monkeypatch):
    proof = json.loads(publisher.DEFAULT_PROOF.read_text(encoding="utf-8"))
    registry = tmp_path / "eligibility-registry.json"
    registry.write_text(json.dumps(proof["candidate_registry_for_review_only"]), encoding="utf-8")
    artifact = tmp_path / f"{publisher.DEFAULT_CANDIDATE_SHA256}.json"
    artifact.write_text(json.dumps(proof["candidate_manifest"]), encoding="utf-8")
    history = tmp_path / "history"
    history.mkdir()
    predecessor = publisher.HISTORY / f"{publisher.DEFAULT_PREDECESSOR_SHA256}.json"
    (history / predecessor.name).write_bytes(predecessor.read_bytes())
    monkeypatch.setattr(publisher, "HISTORY", history)
    monkeypatch.setattr(publisher, "_committed", lambda _path: None)
    return registry, artifact, publisher.DEFAULT_PROOF


def test_tracked_release_transition_is_exactly_proof_matched_keys(tmp_path, monkeypatch):
    registry, artifact, proof = _release_fixture(tmp_path, monkeypatch)
    release = publisher.validate_release(registry_path=registry, artifact_path=artifact,
                                         proof_path=proof)

    assert release["proof_sha256"] == publisher.DEFAULT_PROOF_SHA256
    assert release["keys"] == [
        "2-C4q4z0-u0:I01", "3TOFss0zypw:I01", "9m-y9_vZT1A:I01",
        "S0p9d3K468M:I01", "UxRkxjd7X-0:I01", "hHDOFJgdexE:I01",
    ]
    assert release["registry"]["current_manifest_sha256"] == publisher.DEFAULT_CANDIDATE_SHA256
    assert publisher.DEFAULT_PREDECESSOR_SHA256 in release["registry"]["reviewed_manifest_sha256s"]
    assert len(release["predecessor"]["entries"]) == len(release["artifact"]["entries"]) == 187


def test_release_supports_seventeen_key_supplement_without_six_key_assumptions(tmp_path, monkeypatch):
    receipt = json.loads((ROOT / "docs/cot-final-source-bound-acceptance-2026-11-20.json").read_text())
    candidate_sha = receipt["candidate_manifest_sha256"]
    predecessor_sha = receipt["predecessor_manifest_sha256"]
    proof = {
        "schema": "fx-cot-final-source-bound-supplement-v1",
        "candidate_manifest_sha256": candidate_sha,
        "predecessor_manifest_sha256": predecessor_sha,
        "candidate_manifest": json.loads((ROOT / "config/cot/eligibility-history" /
                                           f"{candidate_sha}.json").read_text()),
        "candidate_registry_for_review_only": json.loads(
            (ROOT / "config/cot/eligibility-registry.json").read_text()),
        "items": receipt["items"],
    }
    proof_path = tmp_path / "proof.json"
    proof_path.write_text(json.dumps(proof), encoding="utf-8")
    proof_raw = proof_path.read_bytes()
    registry = tmp_path / "eligibility-registry.json"
    registry.write_text(json.dumps(proof["candidate_registry_for_review_only"]), encoding="utf-8")
    artifact = tmp_path / f"{proof['candidate_manifest_sha256']}.json"
    artifact.write_text(json.dumps(proof["candidate_manifest"]), encoding="utf-8")
    history = tmp_path / "history"
    history.mkdir()
    old = publisher.HISTORY / f"{proof['predecessor_manifest_sha256']}.json"
    (history / old.name).write_bytes(old.read_bytes())
    monkeypatch.setattr(publisher, "HISTORY", history)
    monkeypatch.setattr(publisher, "_committed", lambda _path: None)

    release = publisher.validate_release(
        registry_path=registry, artifact_path=artifact, proof_path=proof_path,
        proof_sha256=publisher._sha_bytes(proof_raw),
        predecessor_sha=predecessor_sha, candidate_sha=candidate_sha)

    assert len(release["keys"]) == 17
    assert len(release["predecessor"]["entries"]) == len(release["artifact"]["entries"]) == 187


def test_release_rejects_changed_frozen_proof_bytes(tmp_path, monkeypatch):
    registry, artifact, _proof = _release_fixture(tmp_path, monkeypatch)
    proof = tmp_path / "proof.json"
    proof.write_bytes(publisher.DEFAULT_PROOF.read_bytes() + b" ")

    with pytest.raises(publisher.ReleaseError, match="proof bytes"):
        publisher.validate_release(registry_path=registry, artifact_path=artifact, proof_path=proof)


def test_release_rejects_uncommitted_registry_source(monkeypatch):
    checked = []

    def only_registry_rejected(path):
        checked.append(path)
        if path == publisher.REGISTRY:
            raise publisher.ReleaseError("uncommitted")

    monkeypatch.setattr(publisher, "_committed", only_registry_rejected)
    with pytest.raises(publisher.ReleaseError, match="uncommitted"):
        publisher.validate_release()
    assert checked[0] == publisher.REGISTRY


def test_apply_script_performs_predecessor_cas_then_atomic_install_and_readback():
    host = Host(id="windows-mt4", host="192.0.2.1", user="worker",
                identity_file=Path("id"), known_hosts_file=Path("known"))
    script = publisher._apply_script(
        host, operation_id="cot-eligibility-test", predecessor_sha="a" * 64,
        candidate_sha="b" * 64, expected_before_file_sha="c" * 64,
        artifact_sha="d" * 64, registry_sha="e" * 64, deps_sha="f" * 64)

    assert "eligibility-registry.release.lock" in script
    assert "Registry compare-and-swap baseline changed" in script
    assert "Registry changed before atomic replacement" in script
    assert "Candidate registry drops a reviewed SHA" in script
    assert "[IO.File]::Move($tmpArtifact,$artifact)" in script
    assert "[IO.File]::Replace($casTemp,$registry" in script
    assert "e.load_manifest(expected_sha256='bbbbbbbb" in script
    assert "e.load_manifest(expected_sha256='aaaaaaaa" in script
    assert "workstation --root" not in script
    assert "market" not in script.lower()
