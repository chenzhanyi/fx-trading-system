"""Operator-selected re-verification through the normal detail route, queue and UI."""
from __future__ import annotations

import json
import threading

import pytest

from fx.genflow import sizing_review, state
from fx.stratgen import sheet as sheets
from m6_dom import run_dom
from test_genflow import FILES, _req, _write_sample_evidence_bundle, env, server


WINDOW = ["2020-01-01", "2021-01-01"]
ONE_PERCENT = {"mode": "risk", "risk_pct": 1}


def _draft(env, code="manual_case", requirement=None):
    d = env.imp(code, text="每次持倉依原文。")
    sheet = FILES["sheet_ok"].replace("__CODE__", code).replace("01-內置示例策略說明.md", state.ORIGINAL_NAME)
    if requirement is not None:
        sheet = sheet.replace("| 判定週期 |", f"| 校驗基礎倉位 | {requirement} |\n| 判定週期 |")
    (d / sheets.SHEET_NAME).write_text(sheet, encoding="utf-8")
    (d / sheets.CODE_NAME).write_text(FILES["code_ok"], encoding="utf-8")
    state.update(d, state="review_mismatch", verify={"passed": True, "n_trades": 12, "range": WINDOW},
                 review={"verdicts": [{"trade": "1", "verdict": "不符合", "reason": "待複審"}]})
    return d


def _post(srv, d, revision):
    return _req(srv, "POST", f"/api/gen/{d.name}/rerun", {"step": "verify", "review_revision": revision},
                {"X-FX-Token": "T0KEN"})


def test_manual_verify_http_reuses_draft_period_and_queues_only_once(server, env, monkeypatch):
    d = _draft(env)
    other = _draft(env, "other_case")
    code_before = (d / sheets.CODE_NAME).read_bytes()
    sheet_before = (d / sheets.SHEET_NAME).read_bytes()
    other_before = (other / state.STATE_NAME).read_bytes()
    status, detail = _req(server, "GET", f"/api/gen/{d.name}")
    review = detail["sizing_review"]
    assert status == 200 and review["range"] == WINDOW and review["actual"] is None
    assert review["requirement"] == "平台預設" and review["source_text"] == "每次持倉依原文。"
    assert detail["actions"]["supplement"] and "review" in detail["actions"]["rerun"]
    assert _post(server, d, None)[0] == _post(server, d, "0" * 64)[0] == 409
    entered, release = threading.Event(), threading.Event()
    verify = env.tools.verify

    def hold(*args):
        entered.set()
        assert release.wait(10)
        return verify(*args)

    monkeypatch.setattr(env.tools, "verify", hold)
    try:
        assert _post(server, d, review["revision"]) == (200, {"ok": True, "step": "verify"})
        assert entered.wait(10)
        assert _post(server, d, review["revision"])[0] == 409
        assert _req(server, "GET", f"/api/gen/{d.name}")[1]["sizing_review"] is None
    finally:
        release.set()
    assert env.flow.wait_idle(20)
    assert [c for c in env.tools.calls if c[0] == "verify"] == [("verify", d.name, *WINDOW)]
    assert [c for c in env.tools.calls if c[0] == "sample"] and not env.calls("impl") and not env.calls("sheet")
    assert (d / sheets.CODE_NAME).read_bytes() == code_before and (d / sheets.SHEET_NAME).read_bytes() == sheet_before
    assert (other / state.STATE_NAME).read_bytes() == other_before and not state.read(d)["auto_freeze"]
    assert not state.read(d).get("manual_verify_range")


@pytest.mark.parametrize("failure", ["lint", "verify", "timeout"])
def test_failed_manual_verify_with_auto_retry_keeps_draft_and_waits_for_operator(server, env, monkeypatch, failure):
    d = _draft(env)
    state.update(d, auto_retry=True, auto_retries=0)
    originals = [(path, path.read_bytes()) for path in [d / sheets.SHEET_NAME, d / sheets.CODE_NAME]]
    previous = env.flow.detail(d.name)["sizing_review"]["revision"]
    if failure == "lint":
        monkeypatch.setattr(env.tools, "lint", lambda path: {"ok": False, "errors": ["格式錯誤"]})
    else:
        env.tools.verify_result = {"passed": False, "text": "測試失敗", "checks": [],
                                   "outcome": "timeout" if failure == "timeout" else "completed"}
    assert _post(server, d, previous)[0] == 200 and env.flow.wait_idle(10)
    st = state.read(d)
    assert st["state"] == "impl_blocked" and st["last_step"] == "verify"
    assert st["steps"][-1]["manual_verify_range"] == WINDOW and st["steps"][-1]["failure_kind"] == "manual_reverify"
    assert "請人工複審" in st["state_note"] and not st.get("rerun_note") and not st.get("manual_verify_range")
    assert not env.flow.next_step(st) and not env.flow.can_auto_retry(st) and st["auto_retries"] == 0
    again = env.flow.detail(d.name)["sizing_review"]
    assert again["range"] == WINDOW and again["revision"] != previous and _post(server, d, previous)[0] == 409
    assert env.calls() == [] and all(path.read_bytes() == original for path, original in originals)
    assert all(call[2:] == tuple(WINDOW) for call in env.tools.calls if call[0] == "verify")
    env.flow.pause("測試")
    assert _post(server, d, again["revision"])[0] == 200
    assert env.flow.cancel([d.name])["results"][d.name]["was"] == "queued"
    assert env.flow.detail(d.name)["sizing_review"]["range"] == WINDOW


def test_queued_cancellation_and_restart_resume_only_original_manual_verify(env):
    d = _draft(env)
    flow = env.flow
    flow.pause("測試")
    for action in ("cancel", "restart"):
        revision = flow.detail(d.name)["sizing_review"]["revision"]
        assert flow.rerun(d.name, "verify", review_revision=revision)["ok"]
        assert state.read(d)["manual_verify_range"] == WINDOW
        if action == "cancel":
            assert flow.cancel([d.name])["results"][d.name]["was"] == "queued"
            restored = state.read(d)
            assert restored["state"] == "review_mismatch" and not restored.get("manual_verify_range")
        else:
            flow.shutdown(timeout=3)
            flow = env.start_flow()
    st = state.read(d)
    assert st["state"] == "interrupted" and st["last_step"] == "verify"
    assert flow.next_step(st) is None and not flow.is_active(d.name) and env.tools.calls == []
    flow.pause("測試")
    revision = flow.detail(d.name)["sizing_review"]["revision"]
    assert flow.rerun(d.name, "verify", review_revision=revision)["ok"]
    assert flow.cancel([d.name])["results"][d.name]["was"] == "queued"
    retry = flow.detail(d.name)["sizing_review"]
    assert retry["range"] == WINDOW
    assert flow.rerun(d.name, "verify", review_revision=retry["revision"])["ok"]
    flow.resume_queue()
    assert flow.wait_idle(20)
    assert [call for call in env.tools.calls if call[0] == "verify"] == [("verify", d.name, *WINDOW)]
    assert not state.read(d).get("manual_verify_range") and not env.calls("impl") and not env.calls("sheet")


def test_manual_verify_rejects_state_changed_after_confirmation_was_prepared(server, env, monkeypatch):
    d = _draft(env)
    old = env.flow.detail(d.name)["sizing_review"]["revision"]
    normal = env.flow._sizing_review

    def after_confirmation(directory, st):
        reviewed = normal(directory, st)
        state.update(directory, state="frozen")
        return reviewed

    monkeypatch.setattr(env.flow, "_sizing_review", after_confirmation)
    assert _post(server, d, old)[0] == 409
    monkeypatch.setattr(env.flow, "_sizing_review", normal)
    assert env.flow.detail(d.name)["sizing_review"] is None
    assert _post(server, d, old)[0] == 409
    assert not env.flow.is_active(d.name) and env.tools.calls == []


def test_missing_draft_or_prior_period_has_no_rerun(env):
    d = _draft(env)
    state.update(d, verify={"passed": True, "n_trades": 12})
    assert env.flow.detail(d.name)["sizing_review"] is None
    state.update(d, verify={"passed": True, "n_trades": 12, "range": WINDOW})
    (d / sheets.CODE_NAME).unlink()
    assert env.flow.detail(d.name)["sizing_review"] is None


def test_list_shortcut_uses_typed_sizing_only_and_reads_no_old_attachment(env, monkeypatch):
    def unexpected(*args):
        pytest.fail("the list read an individual historical attachment")
    monkeypatch.setattr(sizing_review, "_historical", unexpected)
    different = _draft(env, "different_case", "risk_pct=2")
    fixed = _draft(env, "fixed_case", "fixed_lots=0.01")
    same = _draft(env, "same_case", "risk_pct=1")
    incidental = _draft(env, "incidental_case")
    matched = _draft(env, "matched_case", "risk_pct=2")
    saved = _draft(env, "saved_case", "risk_pct=1")
    for d, old in [(matched, 2), (saved, 3)]:
        state.update(d, verify=dict(state.read(d)["verify"], verification_sizing={"mode": "risk", "risk_pct": old}))
    state.update(incidental, state="review_failed", state_note="工具逾時；倉位風險曾被提及 2%，重試抽查")
    rows = {row["code"]: row for row in env.flow.list()["tasks"]}
    assert {name for name, row in rows.items() if row["sizing_review_candidate"]} == {different.name, fixed.name, saved.name}
    assert rows[same.name]["state"] == "review_mismatch" and rows[incidental.name]["state"] == "review_failed"


def test_previous_manifest_sizing_is_bound_to_sample_draft_and_payload_with_cache(env, monkeypatch):
    d = _draft(env, requirement="risk_pct=2")
    sample = d / "抽查" / "抽查-v1-20261112-120000.md"
    sample.parent.mkdir(exist_ok=True)
    hashes = {"sheet_sha256": sheets.sheet_sha256(d / sheets.SHEET_NAME), "code_sha256": sheets.file_sha256(d / sheets.CODE_NAME)}
    code_hash = hashes["code_sha256"]
    sheet_hash = hashes["sheet_sha256"]
    sample.write_text(f"| 規則單指紋 | `{sheet_hash}` |\n| strategy.py 指紋 | `{code_hash}` |\n`{sample.with_suffix('.json').name}`\n", encoding="utf-8")
    _write_sample_evidence_bundle(sample)
    receipt = dict(hashes, code=d.name, symbol="EURUSD", passed=True, n_trades=12,
                   data_range={"start": WINDOW[0], "end": WINDOW[1]})
    (d / "校驗記錄.json").write_text(json.dumps(receipt), encoding="utf-8")
    state.update(d, review={"sample": sample.name, "verdicts": []})
    manifest = sample.with_suffix(".json")
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["platform_context"] = {"sizing": dict(ONE_PERCENT, lots=8)}
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    normal = sizing_review.validate_manifest
    reads = []

    def counted(path):
        reads.append(path)
        return normal(path)

    monkeypatch.setattr(sizing_review, "validate_manifest", counted)
    previous = lambda: env.flow.detail(d.name)["sizing_review"]
    first = previous()
    assert first["actual"] == ONE_PERCENT and first["requirement"] == "risk_pct=2"
    assert "出處未標明" in first["source"] and "抽樣附件" in first["evidence"]
    assert previous()["revision"] == first["revision"] and reads == [sample]
    payload["platform_context"]["sizing"]["risk_pct"] = 3
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    assert previous()["actual"] == {"mode": "risk", "risk_pct": 3} and len(reads) == 2
    npz = sample.with_suffix(".npz")
    original = npz.read_bytes()
    npz.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    assert previous()["actual"] is None and len(reads) == 3
    npz.write_bytes(original)
    payload["end_exclusive"] = "2022-01-01"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    assert previous()["actual"] is None
    receipt["verification_sizing"] = {"mode": "fixed", "lots": 0.1}
    (d / "校驗記錄.json").write_text(json.dumps(receipt), encoding="utf-8")
    recent = previous()
    assert recent["actual"] == {"mode": "fixed", "lots": 0.1} and recent["evidence"] == "校驗記錄.json"
    state.update(d, verify=dict(state.read(d)["verify"], verification_sizing=ONE_PERCENT))
    conflict = previous()
    assert conflict["actual"] is None and "不一致" in conflict["evidence"]


def test_panel_cancel_rearm_and_double_click_only_send_one_confirmed_request():
    run_dom("common.js", "gen.js", code=r'''
      FX.setTitle = () => {};
      location.hash = "#/gen/alpha?review=sizing";
      const review = {requirement: "risk_pct=2", source: "P1〔原文〕", actual: null, evidence: "舊檔未記載",
        range: ["2020-01-01", "2021-01-01"], rules: [], revision: "a".repeat(64), source_text: "原文要求"};
      const detail = { code: "alpha", state: "review_mismatch", state_label: "等候複審", auto_freeze: true,
        actions: {rerun: [], supplement: true}, steps: [], sizing_review: review };
      FX.get = async () => detail;
      const pending = deferred(), posts = [];
      FX.post = (path, body) => { posts.push({path, body}); return pending.promise; };
      const page = FX.views.gen(main, "alpha");
      await flush();
      const button = (label) => findText(main, "button", label);
      const card = main.querySelector('[data-refresh-key="gen-sizing-review"]');
      assert.ok(card.open && text(card).includes("上次實際校驗　未知") && text(card).includes("每筆風險 2%"));
      let scrolled = false;
      main.querySelector("[data-sizing-supplement]").scrollIntoView = () => { scrolled = true; };
      button("補充裁定").click();
      assert.ok(scrolled);
      assert.equal(button("確認重新校驗"), undefined);
      button("按原規則單重新校驗").click();
      const cancelled = button("確認重新校驗");
      assert.ok(text(card).includes("alpha") && text(card).includes("自動凍結") && text(card).includes("零成交時略過抽查"));
      button("取消").click();
      assert.equal(button("確認重新校驗"), undefined);
      cancelled.click();
      assert.equal(posts.length, 0);
      button("按原規則單重新校驗").click();
      const confirm = button("確認重新校驗");
      confirm.click(); confirm.click();
      assert.deepEqual(posts, [{path: "/api/gen/alpha/rerun", body: {step: "verify", review_revision: "a".repeat(64)}}]);
      assert.ok(text(card).includes("正在送出"));
      detail.sizing_review = null; detail.state = "queued";
      pending.resolve({ok:true}); await flush();
      assert.equal(button("按原規則單重新校驗"), undefined);
      page.destroy();
      detail.sizing_review = review; detail.state = "review_mismatch"; detail.auto_freeze = false;
      const manual = FX.views.gen(main, "alpha"); await flush();
      assert.ok(text(main).includes("通過後留待人工凍結"));
      manual.destroy();
    ''')
