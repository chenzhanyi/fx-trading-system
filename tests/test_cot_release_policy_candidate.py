import hashlib
import importlib.util
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "build_cot_release_policy_candidate", ROOT / "scripts/build_cot_release_policy_candidate.py")
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)

PREDECESSOR_REVIEWED = [
    "4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285",
    "9c6af5d82c5c5f4b8ffea27e705ee9bcc5c2ff0552372c79b851e07077cfeed7",
    "5007e315b3c48d696d85c6b2def256d022bb49eb547f7ef26be7cb841a817d42",
    "444f626f5d37d87fe246add08be54872d0bcdd56fd32c908b0605e1180f84918",
    builder.PREDECESSOR,
]


def _write_registry(path, *, current=builder.PREDECESSOR, reviewed=None):
    body = {"schema": builder.REGISTRY_SCHEMA,
            "current_manifest_sha256": current,
            "reviewed_manifest_sha256s": list(reviewed or PREDECESSOR_REVIEWED)}
    body["registry_sha256"] = hashlib.sha256(builder.canonical(body)).hexdigest()
    path.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    return body


def test_candidate_changes_only_top_level_release_policy_and_proposes_registry(tmp_path):
    predecessor_path = ROOT / "config/cot/eligibility-history" / f"{builder.PREDECESSOR}.json"
    predecessor = json.loads(predecessor_path.read_text(encoding="utf-8"))
    candidate = builder.build(predecessor_path)

    assert candidate["release_time_policy"] == "ny_next_session_open_v1"
    assert candidate["entries"] == predecessor["entries"]
    assert candidate["schema"] == predecessor["schema"]
    body = dict(candidate)
    digest = body.pop("manifest_sha256")
    assert digest == "5fa0be17beed6365612ded989e815539e799de277165a6965e3a69b833d011fe"
    assert hashlib.sha256(builder.canonical(body)).hexdigest() == digest

    registry_path = tmp_path / "predecessor-registry.json"
    registry_before = _write_registry(registry_path)
    registry_after = builder.build_registry(registry_path, digest)
    assert registry_after["current_manifest_sha256"] == digest
    assert registry_after["reviewed_manifest_sha256s"] == [*PREDECESSOR_REVIEWED, digest]
    assert registry_after["registry_sha256"] == "483f438476ccee9d87991e32a9e49489f0b5c97a9a540d5456a433efae401260"
    assert registry_before["current_manifest_sha256"] == builder.PREDECESSOR
    assert registry_after["schema"] == registry_before["schema"]
    assert len(registry_after["reviewed_manifest_sha256s"]) == 6


def test_candidate_refuses_changed_predecessor(tmp_path):
    source = tmp_path / "wrong.json"
    source.write_text(json.dumps({"manifest_sha256": "0" * 64}), encoding="utf-8")
    try:
        builder.build(source)
    except ValueError as exc:
        assert "fixed 2165 predecessor" in str(exc)
    else:
        raise AssertionError("unexpected source accepted")


def test_registry_builder_is_idempotent_after_candidate_activation(tmp_path):
    candidate_path = ROOT / "config/cot/eligibility-history" / (
        "5fa0be17beed6365612ded989e815539e799de277165a6965e3a69b833d011fe.json")
    candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    predecessor_path = tmp_path / "predecessor-registry.json"
    _write_registry(predecessor_path)
    registry = builder.build_registry(predecessor_path, candidate["manifest_sha256"])
    active = tmp_path / "active-registry.json"
    _write_registry(active, current=registry["current_manifest_sha256"],
                    reviewed=registry["reviewed_manifest_sha256s"])
    rebuilt = builder.build_registry(active, candidate["manifest_sha256"])
    assert rebuilt == registry


def test_tracked_candidate_does_not_change_active_registry_file():
    candidate_path = ROOT / "config/cot/eligibility-history" / (
        "5fa0be17beed6365612ded989e815539e799de277165a6965e3a69b833d011fe.json")
    candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    assert candidate["manifest_sha256"] == "5fa0be17beed6365612ded989e815539e799de277165a6965e3a69b833d011fe"
    assert candidate["manifest_sha256"] not in PREDECESSOR_REVIEWED
