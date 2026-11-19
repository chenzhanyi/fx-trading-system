import hashlib
import json

from fx.inbox import cot_eligibility, dependencies, retail_dependency, scan
from fx.inbox.plan import PlanError, PlanManager
from fx.inbox.service import Inbox


def _packet():
    idea = {"id": "I01", "name": "COT and retail sentiment filter", "type": "main", "parent": "",
            "core": {"logic": "COT is required and wait until retail positioning turns short before entry."},
            "rules": [], "questions": [], "handoff": {}}
    packet = {"ideas": [idea], "evidence": [], "material": {"视频标题": "Test"}}
    return idea, packet


def _registry(path, idea, packet):
    fingerprint = scan.idea_fingerprint(packet, idea)
    requirement_sha = cot_eligibility.source_requirement_sha256(idea, packet)
    item = {"key": "test-video:I01", "idea_id": idea["id"],
            "source_fingerprint": fingerprint, "source_requirement_sha256": requirement_sha,
            "field_path": "core/logic", "evidence_excerpt": "wait until retail positioning turns short",
            "reason": "The author requires an independent retail-position signal.",
            "missing_data": "No verified retail feed is available."}
    body = {"schema": retail_dependency.SCHEMA, "items": {fingerprint: item},
            "policy": "source-bound test fixture"}
    body["registry_sha256"] = hashlib.sha256(json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()).hexdigest()
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return fingerprint, requirement_sha


def test_source_bound_retail_gate_survives_verified_cot_release_and_disables_sampling(tmp_path, monkeypatch):
    idea, packet = _packet()
    registry_path = tmp_path / "retail.json"
    fingerprint, requirement_sha = _registry(registry_path, idea, packet)
    monkeypatch.setattr(retail_dependency, "_registry_path", lambda: registry_path)
    retail_result = retail_dependency.classify(idea, packet)
    assert retail_result["blocked"] is True
    assert retail_result["dependency_type"] == "author_retail_sentiment"
    assert retail_result["source_fingerprint"] == fingerprint
    assert retail_result["source_requirement_sha256"] == requirement_sha

    # Simulate a valid COT manifest releasing its own data leg. The service
    # must still apply the independent source-fingerprint retail gate.
    monkeypatch.setattr(cot_eligibility, "apply_dependency",
                        lambda result, **_kwargs: {**result, "blocked": False, "label": None})
    monkeypatch.setattr(dependencies, "classify_idea", lambda *_args: {
        "blocked": True, "label": dependencies.COT_LABEL,
        "source": "idea_and_required_parents", "evidence": ["COT entry condition"]})
    key = "test-video:I01"
    row = {"key": key, "sha": "packet-sha", "idea_id": idea["id"],
           "fingerprint": fingerprint, "dependency": {
               "blocked": True, "label": dependencies.COT_LABEL,
               "source": "idea_and_required_parents"}}
    index = {"packets": {"packet-sha": packet}}
    result = Inbox._dependency(index, row, manifest={"verified": True})
    assert result["blocked"] is True
    assert result["label"] == retail_dependency.LABEL
    # The same gate must survive a COT release in resolve_source's path,
    # where the freshly classified COT result has already been unblocked.
    released_cot = {"blocked": False, "label": None, "cot_binding": {"verified": True}}
    assert Inbox._retail_gate(released_cot, idea, packet, required=True)["label"] == retail_dependency.LABEL

    inbox_row = {**row, "type": "main", "symbol": "EURUSD", "title": "title",
                 "name": "name", "instrument": "fx", "score": 50, "tags": [],
                 "complete": True, "n_questions": 0, "elements": {},
                 "blocked": True, "generation_eligible": True}
    qualified = Inbox._qualified_row(index, inbox_row, {}, manifest={"verified": True})
    assert qualified["generation_eligible"] is False
    assert qualified["sampling_eligible"] is False


def test_direct_plan_queue_cannot_start_retail_gated_source(tmp_path, monkeypatch):
    idea, packet = _packet()
    registry_path = tmp_path / "retail.json"
    fingerprint, _ = _registry(registry_path, idea, packet)
    monkeypatch.setattr(retail_dependency, "_registry_path", lambda: registry_path)
    monkeypatch.setattr(cot_eligibility, "apply_dependency",
                        lambda result, **_kwargs: {**result, "blocked": False, "label": None})
    monkeypatch.setattr(dependencies, "classify_idea", lambda *_args: {
        "blocked": True, "label": dependencies.COT_LABEL,
        "source": "idea_and_required_parents", "evidence": ["COT entry condition"]})
    key = "test-video:I01"
    row = {"key": key, "sha": "packet-sha", "idea_id": idea["id"],
           "fingerprint": fingerprint, "dependency": {
               "blocked": True, "label": dependencies.COT_LABEL,
               "source": "idea_and_required_parents"}}
    index = {"packets": {"packet-sha": packet}}

    class Flow:
        class cfg:
            max_parallel = 1
        paused = False
        root = None
        provider = "test"
        def __init__(self): self.started = []
        def start(self, codes):
            self.started.extend(codes)
            return {"results": {code: {"ok": True} for code in codes}}

    class Store:
        def read(self): return {"ideas": {}}

    manager = PlanManager(Flow(), Store(), tmp_path / "plan.json",
                          lambda _key: {"text": "source", "dependency": Inbox._dependency(
                              index, row, manifest={"verified": True})}, start_thread=False)
    manager.check_settings = lambda settings, count: {"max_items": count}
    try:
        try:
            manager.create([key], {})
        except PlanError as exc:
            assert exc.status == 409
            assert "已拒絕 1 個" in exc.message
        else:
            raise AssertionError("retail-gated source entered the plan queue")
        assert manager.data["active"] is None
    finally:
        manager.shutdown()


def test_retirement_gate_is_fingerprint_specific_and_invalid_registry_fails_closed(tmp_path, monkeypatch):
    idea, packet = _packet()
    registry_path = tmp_path / "retail.json"
    fingerprint, _ = _registry(registry_path, idea, packet)
    monkeypatch.setattr(retail_dependency, "_registry_path", lambda: registry_path)
    assert retail_dependency.classify(idea, packet)["source_fingerprint"] == fingerprint

    changed = {**idea, "core": {"logic": "COT is required but no retail feed condition remains."}}
    changed_packet = {**packet, "ideas": [changed]}
    assert retail_dependency.classify(changed, changed_packet) is None

    registry_path.write_text("{}", encoding="utf-8")
    error = retail_dependency.classify(idea, packet)
    assert error["blocked"] is True
    assert error["dependency_type"] == "dependency_registry_unavailable"
