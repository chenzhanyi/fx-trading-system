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
    receipt = json.loads((ROOT / "docs/cot-additional-source-bound-worker-acceptance-2026-11-20.json").read_text())
    predecessor_sha = receipt["predecessor_manifest_sha256"]
    candidate_sha = receipt["candidate_manifest_sha256"]
    candidate_manifest = json.loads((ROOT / "config/cot/eligibility-history" /
                                     f"{candidate_sha}.json").read_text())
    predecessor_manifest = json.loads((ROOT / "config/cot/eligibility-history" /
                                       f"{predecessor_sha}.json").read_text())
    current_registry = json.loads((ROOT / "config/cot/eligibility-registry.json").read_text())
    digests = current_registry["reviewed_manifest_sha256s"]
    candidate_registry = {"schema": "fx-cot-eligibility-registry-v1",
                          "current_manifest_sha256": candidate_sha,
                          "reviewed_manifest_sha256s": digests[:digests.index(candidate_sha) + 1]}
    candidate_registry["registry_sha256"] = publisher._sha_bytes(
        publisher._canonical(candidate_registry))
    proof = {"schema": "fx-cot-initial-source-candidate-v1",
             "predecessor_manifest_sha256": predecessor_sha,
             "candidate_manifest_sha256": candidate_sha,
             "candidate_manifest": candidate_manifest,
             "candidate_registry_for_review_only": candidate_registry,
             "items": receipt["items"]}
    proof_path = tmp_path / "proof.json"
    proof_path.write_text(json.dumps(proof), encoding="utf-8")
    registry = tmp_path / "eligibility-registry.json"
    registry.write_text(json.dumps(candidate_registry), encoding="utf-8")
    artifact = tmp_path / f"{candidate_sha}.json"
    artifact.write_text(json.dumps(candidate_manifest), encoding="utf-8")
    history = tmp_path / "history"
    history.mkdir()
    predecessor = ROOT / "config/cot/eligibility-history" / f"{predecessor_sha}.json"
    (history / predecessor.name).write_bytes(predecessor.read_bytes())
    monkeypatch.setattr(publisher, "HISTORY", history)
    monkeypatch.setattr(publisher, "_committed", lambda _path: None)
    return {"registry": registry, "artifact": artifact, "proof": proof_path,
            "proof_sha256": publisher._sha_bytes(proof_path.read_bytes()),
            "predecessor_sha": predecessor_sha, "candidate_sha": candidate_sha,
            "predecessor": predecessor_manifest, "candidate": candidate_manifest,
            "registry_payload": candidate_registry}


def _historical_registry_for_2165():
    """Immutable pre-policy registry context for the 17-key 2165 acceptance proof."""
    registry = {
        "schema": "fx-cot-eligibility-registry-v1",
        "current_manifest_sha256": "2165af0a8a97248d8cf501acf75ad7ff2271941df5de1bd84d8ecea222bfd501",
        "reviewed_manifest_sha256s": [
            "4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285",
            "9c6af5d82c5c5f4b8ffea27e705ee9bcc5c2ff0552372c79b851e07077cfeed7",
            "5007e315b3c48d696d85c6b2def256d022bb49eb547f7ef26be7cb841a817d42",
            "444f626f5d37d87fe246add08be54872d0bcdd56fd32c908b0605e1180f84918",
            "2165af0a8a97248d8cf501acf75ad7ff2271941df5de1bd84d8ecea222bfd501",
        ],
    }
    registry["registry_sha256"] = publisher._sha_bytes(publisher._canonical(registry))
    return registry


def test_tracked_release_transition_is_exactly_proof_matched_keys(tmp_path, monkeypatch):
    fixture = _release_fixture(tmp_path, monkeypatch)
    release = publisher.validate_release(
        registry_path=fixture["registry"], artifact_path=fixture["artifact"],
        proof_path=fixture["proof"], proof_sha256=fixture["proof_sha256"],
        predecessor_sha=fixture["predecessor_sha"], candidate_sha=fixture["candidate_sha"])

    assert release["proof_sha256"] == fixture["proof_sha256"]
    assert len(release["keys"]) == 31
    assert release["registry"]["current_manifest_sha256"] == fixture["candidate_sha"]
    assert fixture["predecessor_sha"] in release["registry"]["reviewed_manifest_sha256s"]
    assert len(release["predecessor"]["entries"]) == len(release["artifact"]["entries"]) == 187


def test_release_supports_seventeen_key_supplement_without_six_key_assumptions(tmp_path, monkeypatch):
    receipt = json.loads((ROOT / "docs/cot-final-source-bound-acceptance-2026-11-20.json").read_text())
    candidate_sha = receipt["candidate_manifest_sha256"]
    predecessor_sha = receipt["predecessor_manifest_sha256"]
    assert candidate_sha == "2165af0a8a97248d8cf501acf75ad7ff2271941df5de1bd84d8ecea222bfd501"
    assert predecessor_sha == "444f626f5d37d87fe246add08be54872d0bcdd56fd32c908b0605e1180f84918"
    historical_registry = _historical_registry_for_2165()
    assert historical_registry["registry_sha256"] == "318086be4106c99244d0cbcb661bc96807908c403fe072bde3c5f2620551d177"
    proof = {
        "schema": "fx-cot-final-source-bound-supplement-v1",
        "candidate_manifest_sha256": candidate_sha,
        "predecessor_manifest_sha256": predecessor_sha,
        "candidate_manifest": json.loads((ROOT / "config/cot/eligibility-history" /
                                           f"{candidate_sha}.json").read_text()),
        "candidate_registry_for_review_only": historical_registry,
        "items": receipt["items"],
    }
    proof_path = tmp_path / "proof.json"
    proof_path.write_text(json.dumps(proof), encoding="utf-8")
    proof_raw = proof_path.read_bytes()
    registry = tmp_path / "eligibility-registry.json"
    registry.write_text(json.dumps(historical_registry), encoding="utf-8")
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
    fixture = _release_fixture(tmp_path, monkeypatch)
    fixture["proof"].write_bytes(fixture["proof"].read_bytes() + b" ")

    with pytest.raises(publisher.ReleaseError, match="proof bytes"):
        publisher.validate_release(
            registry_path=fixture["registry"], artifact_path=fixture["artifact"],
            proof_path=fixture["proof"], proof_sha256=fixture["proof_sha256"],
            predecessor_sha=fixture["predecessor_sha"], candidate_sha=fixture["candidate_sha"])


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
