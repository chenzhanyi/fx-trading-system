"""已登記家族另建代號，須先核對確切升版申報、原稿及尚未使用的資格。"""
import hashlib
import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.data import config
from fx.genflow import state
from fx.genflow.flow import FlowError
from fx.genflow.regeneration import preview, regenerate
from fx.inbox.service import Inbox
from fx.screen import core
from fx.screen.v2_lineage import LineageLedger
from fx.screen.v2_upgrade import declare_upgrade, validate_registered_upgrade
from fx.stratgen.freeze import FreezeRefused, current_hashes, freeze
from screen_util import CODE, SHEET
from test_inbox_ingest import _packet_text, _scan_inbox
from test_screen_v2_upgrade import _git_commit
from test_strategy_regeneration import env, snapshot  # noqa: F401


def candidate(directory, version=1):
    """Supply only the completed lint/verify/review fixture. Use the real freeze and lineage binding."""
    sheet = SHEET.format(code=directory.name, extra="").replace("已凍結", "草稿")
    (directory / "規則單.md").write_text(sheet.replace("| 版本 | 1 |", f"| 版本 | {version} |"))
    (directory / "strategy.py").write_text(CODE)
    sh, ch = current_hashes(directory)
    record = dict(passed=True, code=directory.name, version=version, sheet_sha256=sh, code_sha256=ch)
    (directory / "校驗記錄.json").write_text(json.dumps(record))
    state.update(directory, state="freezable", verify=record, review={"verdicts": [{"verdict": "符合"}]})
    return SimpleNamespace(errors=[], open_questions=[], has_code=True, sheet_sha256=sh, code_sha256=ch, version=version)


@pytest.fixture
def register(env, monkeypatch, request):
    monkeypatch.setattr(config, "ROOT", env.repo)

    def create(mode="manual", *, older_view=False):
        parent = env.root / "alpha"
        family = "shared_research"
        info = {"origin": {"family_id": family}, "code": parent.name, "filename": "alpha.md"}
        if mode == "inbox":
            location, _, index = _scan_inbox(env.repo, _packet_text())
            inbox = Inbox(env.flow, directory=location, plan_path=env.repo / "plan.json")
            request.addfinalizer(inbox.shutdown)
            row = index["ideas"][0]
            info["source_ref"] = {"key": row["key"], "fingerprint": row["fingerprint"]}
        else:
            info.update(text="Price crosses its moving average.\r\n", symbol="EURUSD")
        assert env.flow.import_items([info])["results"][0]["ok"]
        if older_view:
            primary = parent / state.SOURCE_DIR / state.ORIGINAL_NAME
            previous = b"Original prepared by an earlier renderer.\n"
            primary.write_bytes(previous)
            capture = state.read(parent)["source_capture"]
            state.update(parent, source_capture={**capture, "prepared_sha256": hashlib.sha256(previous).hexdigest(),
                                                 "prepared_size_bytes": len(previous)})
        record = freeze(parent, lint_report=candidate(parent))
        meta = record["screen_v2"]
        ledger = LineageLedger(config.settings()["screen_v2"]["family_ledger"])
        # The family may carry supporting evidence in addition to its original-idea reference.
        evidence = {**meta["family_source_evidence"], "references": [
            *meta["family_source_evidence"]["references"], {"uri": "registration:source-note", "sha256": "a" * 64}]}
        ledger.register_family("EURUSD", family, meta["classification"], evidence,
                               version_evidence=meta["source_evidence"], strategy_code=parent.name,
                               version_id="alpha:v1", freeze_fingerprints={k: record[k] for k in ("sheet_sha256", "code_sha256")})
        _git_commit(env.repo, "strategies/alpha")
        return ledger, parent, evidence
    return create


def declare(parent, target, *, commit=True):
    result = declare_upgrade(parent, symbol="EURUSD", rationale="分別核對原稿的實作", tested_variant="重新實現原規則",
                             version_id=target)
    if commit:
        path = result["source_evidence"]["upgrade_declaration"]["reason_doc"]
        _git_commit(parent.parent.parent, path)
    return result


def submit(flow, parent):
    plan = preview(flow, parent.name)
    assert plan["blocked_reason"] is None
    result = regenerate(flow, parent.name, {"revision": plan["revision"]})
    assert result["queued"] and result["code"] == plan["new_code"]
    return parent.parent / result["code"]


@pytest.mark.parametrize("mode", ["manual", "inbox"])
@pytest.mark.parametrize("older_view", [False, True], ids=["same-copy", "reprocessed-archive"])
def test_declared_regeneration_freezes_with_immutable_family_and_its_own_copy(env, register, mode, older_view):
    ledger, parent, evidence = register(mode, older_view=older_view)
    target = "alpha_rg1:v1"
    declare(parent, target)
    parent_before = snapshot(parent)
    child = submit(env.flow, parent)
    proof = freeze(child, lint_report=candidate(child))["screen_v2"]
    assert proof["family_id"] == "shared_research" and proof["family_source_evidence"] == evidence
    refs = [r for r in proof["source_evidence"]["references"] if r["uri"].startswith("original-idea:")]
    assert len(refs) == 1 and f"/{child.name}/" in refs[0]["uri"]
    assert older_view == (refs[0]["sha256"] != evidence["references"][0]["sha256"])
    intent = ledger.upgrade_intent("EURUSD", "shared_research", target)
    assert intent["bound"] == 1 and intent["rationale"] == "分別核對原稿的實作"
    assert validate_registered_upgrade(child, "EURUSD")["from_version_id"] == "alpha:v1"
    assert ledger.family_n("EURUSD", "shared_research") is None
    assert snapshot(parent) == parent_before
    assert env.calls() == []


def test_next_generation_keeps_the_founders_reference_and_counts_each_declaration_once(env, register):
    ledger, parent, evidence = register()
    for _ in range(2):
        plan = preview(env.flow, parent.name)
        assert "申報升版理由" in plan["blocked_reason"]
        declare(parent, f"{plan['new_code']}:v1")
        child = submit(env.flow, parent)
        assert freeze(child, lint_report=candidate(child))["screen_v2"]["family_source_evidence"] == evidence
        _git_commit(env.repo, f"strategies/{child.name}")
        parent = child
    blocked = preview(env.flow, parent.name)
    assert "兩次升版額度已用完" in blocked["blocked_reason"]
    with pytest.raises(FlowError, match="額度已用完"):
        regenerate(env.flow, parent.name, {"revision": blocked["revision"]})
    assert ledger.get_family("EURUSD", "shared_research")["upgrades"] == 2
    assert not (env.root / blocked["new_code"]).exists()


def test_missing_uncommitted_and_stale_intents_cannot_create_a_task(env, register):
    ledger, parent, _ = register()
    initial = preview(env.flow, parent.name)
    assert "--version-id alpha_rg1:v1" in initial["blocked_reason"]
    with pytest.raises(FlowError, match="申報升版理由"):
        regenerate(env.flow, parent.name, {"revision": initial["revision"]})
    assert ledger.get_family("EURUSD", "shared_research")["upgrades"] == 0
    reason = declare(parent, "alpha_rg1:v1", commit=False)["source_evidence"]["upgrade_declaration"]["reason_doc"]
    plan = preview(env.flow, parent.name)
    assert "尚未提交" in plan["blocked_reason"]
    with pytest.raises(FlowError, match="尚未提交"):
        regenerate(env.flow, parent.name, {"revision": plan["revision"]})
    _git_commit(env.repo, reason)
    plan = preview(env.flow, parent.name)
    assert not plan["blocked_reason"]
    record = json.loads((parent / "凍結.json").read_text())["current"]
    (parent / "篩選記錄.json").write_text(json.dumps({**record, "code": parent.name, "gates": {"1": {"status": "fail"}}}))
    with pytest.raises(FlowError, match="第一輪不合格"):
        regenerate(env.flow, parent.name, {"revision": plan["revision"]})
    assert not (env.root / plan["new_code"]).exists() and env.calls() == []


def test_validation_pending_after_submission_stops_recovered_worker_before_model_call(env, register):
    _, parent, _ = register()
    declare(parent, "alpha_rg1:v1")
    child = submit(env.flow, parent)
    pending = core.validation_pending_path(config.path("validation_log"), parent.name, *current_hashes(parent))
    pending.parent.mkdir(parents=True)
    pending.touch()
    env.flow.shutdown()
    env.start_flow()
    assert env.flow.wait_idle(15)
    task = state.read(child)
    assert task["state"] == "error" and "已動用驗證段" in task["state_note"]
    assert env.calls() == []


@pytest.mark.parametrize("reserve_holdout", [False, True], ids=["first-round-pending", "holdout"])
def test_new_reservation_invalidates_confirmed_preview(env, register, reserve_holdout):
    from fx.screen.v2_rules import RulesSnapshot, canonical_hash, canonical_json, load_rules, snapshot_for_submission

    ledger, parent, _ = register()
    declare(parent, "alpha_rg1:v1")
    view = preview(env.flow, parent.name)
    assert not view["blocked_reason"]
    sh, ch = current_hashes(parent)
    ledger.reserve_first_round("EURUSD", "shared_research", "alpha:v1", "first",
                               {"sheet_sha256": sh, "code_sha256": ch}, snapshot_for_submission())
    if reserve_holdout:
        rules = load_rules().config
        snap = RulesSnapshot("two_round_v2", True, canonical_hash(rules), canonical_json(rules), "v2")
        ledger.reserve_holdout("EURUSD", "shared_research", "alpha:v1", "holdout", rules["intervals"]["holdout"]["start"],
                               "2026-11-19T00:00:00Z", snap.as_dict())
    reason = "保留段預約" if reserve_holdout else "已進入第一輪"
    with pytest.raises(FlowError, match=reason):
        regenerate(env.flow, parent.name, {"revision": view["revision"]})
    assert not (env.root / view["new_code"]).exists()
    assert ledger.upgrade_intent("EURUSD", "shared_research", "alpha_rg1:v1")["bound"] == 0


@pytest.mark.parametrize("changed", ["parent", "child"])
def test_relocated_reference_alone_cannot_authorize_changed_source(env, register, changed):
    ledger, parent, _ = register("inbox")
    declare(parent, "alpha_rg1:v1")
    child = submit(env.flow, parent)
    report = candidate(child)
    directory = parent if changed == "parent" else child
    changed_bytes = b"Another rule, from another source."
    (directory / state.SOURCE_DIR / state.ORIGINAL_NAME).write_bytes(changed_bytes)
    capture = state.read(directory)["source_capture"]
    state.update(directory, source_capture={**capture, "prepared_sha256": hashlib.sha256(changed_bytes).hexdigest(),
                                            "prepared_size_bytes": len(changed_bytes)})
    with pytest.raises(FreezeRefused, match="原件|原稿"):
        freeze(child, lint_report=report)
    assert not (child / "凍結.json").exists()
    assert ledger.upgrade_intent("EURUSD", "shared_research", "alpha_rg1:v1")["bound"] == 0


def test_preview_does_not_create_ledger_or_mutate_committed_wal(env, register):
    env.imp("other")
    path = Path(config.settings()["screen_v2"]["family_ledger"])
    assert preview(env.flow, "other")["blocked_reason"] is None
    assert not path.exists()
    ledger, parent, _ = register()
    with closing(ledger._connect()) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE families SET upgrades=2 WHERE family_id='shared_research'")
        assert path.with_name(path.name + "-wal").stat().st_size > 0
        before = list(writer.iterdump())
        assert "兩次升版額度已用完" in preview(env.flow, parent.name)["blocked_reason"]
        assert list(writer.iterdump()) == before
    assert not core._validation_lock_dir(config.path("validation_log")).exists()


def test_cannot_substitute_another_archive_behind_the_unchanged_registered_file(env, register):
    _, parent, _ = register()
    declare(parent, "alpha_rg1:v1")
    other = env.imp("other", text="A different original input.")
    replacement = state.read(other)["source_capture"]
    actual = state.read(parent)["source_capture"]
    state.update(parent, source_capture={**replacement, "prepared_sha256": actual["prepared_sha256"],
                                         "prepared_size_bytes": actual["prepared_size_bytes"]})
    plan = preview(env.flow, parent.name)
    assert "封存身分" in plan["blocked_reason"]
    with pytest.raises(FlowError, match="封存身分"):
        regenerate(env.flow, parent.name, {"revision": plan["revision"]})
    assert not (env.root / plan["new_code"]).exists()


def test_declared_target_from_another_registered_parent_is_refused(env, register):
    _, parent, _ = register()
    declare(parent, "alpha_rg1:v1")
    first = submit(env.flow, parent)
    freeze(first, lint_report=candidate(first))
    _git_commit(env.repo, f"strategies/{first.name}")
    declare(parent, f"{first.name}_rg1:v1")
    plan = preview(env.flow, first.name)
    assert "其他原策略或版本" in plan["blocked_reason"]
    assert not (env.root / plan["new_code"]).exists()


def test_first_registered_version_can_itself_have_an_unregistered_regeneration_parent(env, monkeypatch):
    monkeypatch.setattr(config, "ROOT", env.repo)
    parent = env.imp("first_idea")
    child = submit(env.flow, parent)
    record = freeze(child, lint_report=candidate(child))
    original = record["screen_v2"]
    ledger = LineageLedger(config.settings()["screen_v2"]["family_ledger"])
    ledger.register_family("EURUSD", original["family_id"], "B", original["family_source_evidence"],
                           version_evidence=original["source_evidence"], strategy_code=child.name,
                           version_id=f"{child.name}:v1", freeze_fingerprints={k: record[k] for k in ("sheet_sha256", "code_sha256")})
    _git_commit(env.repo, f"strategies/{child.name}")
    declare(child, f"{child.name}:v2")
    next_version = freeze(child, lint_report=candidate(child, 2))
    assert next_version["screen_v2"]["family_source_evidence"] == original["family_source_evidence"]
    assert ledger.upgrade_intent("EURUSD", original["family_id"], f"{child.name}:v2")["bound"] == 1
