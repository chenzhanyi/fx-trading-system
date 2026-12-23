"""Single-strategy legacy decisions, normal job admission, and console navigation."""
import json
from types import SimpleNamespace

import pytest
import yaml

from fx.operations.batches import BatchOperations
from fx.screen import legacy_review, v2_rules
from fx.screen.v2_lineage import frozen_metadata
from fx.stratgen.freeze import read_freeze
from fx.web.api import ApiError
from m6_dom import run_dom
from screen_util import make_strategy
from test_screen_api_jobs import _request, idle_queue, screen_site  # noqa: F401 - isolated server/queue fixtures
from test_screen_legacy_review import archive


def test_archive_verdict_is_visible_without_a_review_or_current_screen_record(screen_site, monkeypatch):
    server, _, _ = screen_site
    root = server.app.strategies_dir
    make_strategy(root, "stopped")
    records = {}
    for code, passed, stop in [("sample", True, None), ("stopped", False, 2)]:
        current = read_freeze(root / code)["current"]
        records[code] = {**current, "code": code, "symbol": "EURUSD", "passed": passed,
                         "stopped_at": stop, "screened_at": "2026-11-15T00:00:00Z"}
    archive(root.parent, records)
    monkeypatch.setattr(legacy_review, "inspect_legacy", lambda *_: pytest.fail("catalog inspected full evidence"))
    status, data = _request(server, "GET", "/api/screen")
    assert status == 200
    for row in data["strategies"]:
        expected = records[row["code"]]
        assert row["archived"]["passed"] == expected["passed"] and row["archived"]["stopped_at"] == expected["stopped_at"]
        assert row["record_state"] == "none" and row["passed"] is False
        status, detail = _request(server, "GET", "/api/screen/" + row["code"])
        assert status == 200 and detail["record"] is None and detail["archived"] == row["archived"]
        status, refusal = _request(server, "POST", f"/api/screen/{row['code']}/job", {"version": 1}, "screen-token")
        # Ruling 2026-12-06: the archived verdict stays visible as history but no longer
        # refuses re-judgement under the two-round flow.
        assert status == 202, refusal


def test_single_strategy_review_http_guards_and_stale_evidence(screen_site, monkeypatch):
    server, _, _ = screen_site
    path = "/api/screen/sample/legacy-review"
    revision = "a" * 64
    calls = []

    def inspect(directory):
        return {"code": directory.name, "revision": revision, "status": "pending", "actions": ["review"]}

    def apply(directory, action, shown_revision, *, note):
        if shown_revision != revision:
            raise legacy_review.LegacyReviewError("來源證據已變更")
        calls.append((directory.name, action, note))
        return {**inspect(directory), "status": "review", "actions": ["close_review"]}

    monkeypatch.setattr(legacy_review, "inspect_legacy", inspect)
    monkeypatch.setattr(legacy_review, "apply_legacy", apply)
    body = {"action": "review", "revision": revision, "note": "核對兩筆成交"}
    assert _request(server, "GET", path)[1]["actions"] == ["review"]
    assert _request(server, "POST", path, body)[0] == 403
    for edits, status in [({"classification": "A"}, 400), ({"action": "qualify_A"}, 400),
                          ({"revision": 2}, 400), ({"action": "close_review", "note": "  "}, 400),
                          ({"note": "長" * 501}, 413), ({"note": "x" * 9000}, 413),
                          ({"revision": "b" * 64}, 409)]:
        assert _request(server, "POST", path, {**body, **edits}, "screen-token")[0] == status
    server._admission_closed = True
    assert _request(server, "GET", path)[0] == 200
    assert _request(server, "POST", path, body, "screen-token")[0] == 409
    server._admission_closed = False
    assert not calls
    assert _request(server, "POST", path, body, "screen-token")[1]["status"] == "review"
    assert calls == [("sample", "review", "核對兩筆成交")]
    assert _request(server, "GET", "/api/screen/missing/legacy-review")[0] == 404
    assert server.screen_jobs.listing()["summary"]["total"] == 0


def test_qualified_old_version_uses_normal_once_only_m1_queue(screen_site, monkeypatch):
    server, started, release = screen_site
    rules = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump({**rules, "enabled": True}, allow_unicode=True))
    metadata = {"classification": "A", "family_id": "sample-family"}
    revision = "a" * 64
    history, inspected = [], []

    def inspect(directory):
        return {"code": directory.name, "status": "qualified" if history else "pending", "revision": revision,
                "version": 1, "actions": [] if history else ["qualify"]}

    def apply(directory, action, shown_revision, *, note):
        assert action == "qualify" and shown_revision == revision
        if not history:
            history.append({**metadata, "status": "qualified"})
        return inspect(directory)

    def effective(directory, current, *, check_sources=False):
        inspected.append(directory.name)
        return metadata if history else frozen_metadata(directory.name, current, check_sources=check_sources)

    monkeypatch.setattr(legacy_review, "inspect_legacy", inspect)
    monkeypatch.setattr(legacy_review, "apply_legacy", apply)
    monkeypatch.setattr(legacy_review, "last_disposition", lambda *_: history[-1] if history else None)
    monkeypatch.setattr(legacy_review, "effective_metadata", effective)
    review, job, catalog = "/api/screen/sample/legacy-review", "/api/screen/sample/job", "/api/screen/jobs"
    token = "screen-token"
    assert _request(server, "GET", catalog)[1]["strategies"][0]["legacy_screen"]
    assert not inspected
    assert _request(server, "POST", job, {"version": 1}, token)[0] == 409
    body = {"action": "qualify", "revision": revision}
    for _ in range(2):
        assert _request(server, "POST", review, body, token)[1]["status"] == "qualified"
    assert len(history) == 1 and not started.is_set()
    inspected.clear()
    for _ in range(2):
        row = _request(server, "GET", catalog)[1]["strategies"][0]
        assert row["eligible"] and row["legacy_disposition"] == "qualified" and not row["legacy_screen"]
    assert not inspected
    detail = _request(server, "GET", job)[1]
    assert detail["eligible"] and detail["local_screen"] and inspected
    status, queued = _request(server, "POST", job, {"version": 1, "worker": "auto"}, token)
    assert status == 202 and queued["worker_requested"] == "local" and started.wait(3)
    assert _request(server, "POST", job, {"version": 1}, token)[0] == 409
    assert _request(server, "GET", catalog)[1]["summary"]["total"] == 1
    release.set()


def test_first_round_batch_review_uses_token_and_quiesce(screen_site):
    server, _, _ = screen_site
    calls = []
    def review(batch, revision):
        if revision == "stale":
            raise ValueError("批次證據已變更")
        calls.append((batch, revision))
        return {"batch": batch, "applied": revision is not None, "review_id": "shown"}
    server.batch_manager = SimpleNamespace(review_first_round=review)
    path, token = "/api/batches/main:005/first-round-review", "screen-token"
    assert _request(server, "POST", path, {})[0] == 403
    assert _request(server, "POST", path, {"classification": "A"}, token)[0] == 400
    assert _request(server, "POST", path, {}, token)[1]["applied"] is False
    assert _request(server, "POST", path, {"review_id": "stale"}, token)[0] == 409
    assert _request(server, "POST", path, {"review_id": "shown"}, token)[1]["applied"] is True
    server._admission_closed = True
    assert _request(server, "POST", path, {}, token)[0] == 409
    assert calls == [("main:005", None), ("main:005", "shown")]


@pytest.mark.usefixtures("historical_class_a_screening")
def test_waiting_batch_requires_same_frozen_member_when_queued_and_run(idle_queue, monkeypatch):
    from test_screen_v2_core_cohort import _freeze_v2

    manager, _ = idle_queue
    rules = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump({**rules, "enabled": True}, allow_unicode=True))
    d = make_strategy(manager.strategies_dir, "held")
    _freeze_v2(d, "held-family", "A")
    freeze = read_freeze(d)["current"]
    identity = {key: freeze[key] for key in ("version", "code_sha256", "sheet_sha256")}
    member = {"plan": "original", "key": "held-key", "family": "held-family", "fingerprint": "c" * 64,
              "ready": True, "batch": "d" * 64, "review_freeze": identity}
    roster = {d.name: member}
    monkeypatch.setattr(BatchOperations, "screen_members", lambda root: roster)
    origin = {"plan": "original", "key": "held-key", "family_id": "held-family", "fingerprint": "c" * 64}
    (d / "流程狀態.json").write_text(json.dumps({"origin": origin}))
    (d / "校驗記錄.json").write_text(json.dumps({**identity, "passed": True}))
    for change in ({"ready": False}, {"plan": "other"}, {"review_freeze": {**identity, "version": 2}}):
        roster[d.name] = {**member, **change}
        with pytest.raises(ApiError, match="待覆核批次") as exc:
            manager.submit(d.name, 1)
        assert exc.value.status == 409 and not manager.listing()["jobs"]
    roster[d.name] = member
    queued = manager.submit(d.name, 1)
    assert queued["batch_sha256"] == member["batch"]
    job = manager._jobs[queued["id"]]
    job.update(state="running", worker="local")
    # A job accepted before a restart retains the original batch/target and cannot become standalone.
    roster.clear()
    manager.runner = lambda *a, **k: pytest.fail("lost its waiting batch but reached execution")
    manager._execute(job)
    assert job["state"] == "error" and "待覆核批次" in job["message"]


def test_legacy_rows_deep_link_and_do_not_fetch_evidence_while_polling():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {}; FX.mountProjection = () => () => {};
let disposition = "deferred", evidenceReads = 0, lifecycleReads = 0;
FX.get = async (path) => {
  if (path === "/api/screen/_lifecycle") {
    lifecycleReads++;
    return { total: 0, omitted: 0, stages: ["first","correlation","second","shadow","mount","package","execution"]
      .map(key => ({ key, label: key, count: 0, rows: [] })) };
  }
  if (path === "/api/screen/jobs") return { jobs: [], workers: [], summary: {},
    strategies: [{ code: "alpha", version: 1, eligible: false, legacy_screen: true, legacy_disposition: disposition }] };
  if (path === "/api/screen") return { strategies: [{ code: "alpha", freeze: { version: 1, status: "frozen" },
    record_state: "none", gate_statuses: [], gate_results: {} }, { code: "gold", record_state: "none",
    freeze: { version: 1, status: "frozen" }, archived: { passed: true }, gate_results: {}, gate_statuses: [] }] };
  if (path === "/api/screen/cache") return { jobs: [], symbols: [] };
  evidenceReads++; throw new Error("unexpected " + path);
};
const view = FX.views.screenList(main);
await flush();
const link = main.querySelector('a[data-legacy-code="alpha"]');
assert.equal(link.getAttribute("href"), "#/screen/alpha?view=legacy");
assert.match(link.getAttribute("aria-label"), /alpha v1/);
assert.match(text(main), /舊版資格待核對/);
assert.doesNotMatch(text(main), /上次處置|舊制通過/);
findText(main, "button", "進階欄位").click();
assert.match(text(main), /上次處置 · 已暫緩/); assert.match(text(main), /未開始/);
assert.match(text(main), /舊制通過本版新制未開始/);
assert.equal(FX.screenTable.filterRows([{ record_state:"none", passed:false, archived:{passed:true} }], {status:"passed"}).length, 0);
const historical = {code:"gold", freeze:{version:1,status:"frozen"}, record_state:"none", archived:{passed:true}};
const qualified = {...historical, code:"new", legacy_screen:false, legacy_disposition:"qualified", eligible:true};
assert.deepEqual(FX.screenTable.filterRows([historical, qualified], {status:"todo"}).map(r => r.code), ["new"]);
assert.equal(text(main).includes("0/0"), false);
main.querySelector('a[data-legacy-code="alpha"]').focus();
disposition = "review"; await advance(2500);
assert.match(text(main), /上次處置 · 待人工複核/);
assert.equal(document.activeElement.getAttribute("data-legacy-code"), "alpha");
assert.equal(evidenceReads, 0);
assert.equal(lifecycleReads, 1);
view.destroy();
''')


def test_detail_shows_sealed_verdict_before_requesting_legacy_review():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
let evidenceReads = 0;
FX.get = async (url) => {
  if (url === "/api/screen/old") return {code:"old", freeze:{version:1,status:"frozen"},
    record_state:"none",record:null,archived:{passed:false,stopped_at:2,screened_at:"2026-11-15T00:00:00Z"}};
  if (url.endsWith("/job")) return {version:1,eligible:false,state:"idle",legacy_screen:true,reasons:[]};
  if (url === "/api/screen/jobs") return {workers:[]};
  evidenceReads++; throw new Error("unexpected " + url);
};
const view = FX.views.screen(main, "old"); await flush();
assert.match(text(main), /舊制停在門 2/); assert.match(text(main), /本版新制未開始/);
assert.equal(text(main).includes("目前沒有篩選結果"), false);
assert.equal(main.querySelector(".screen-legacy").hidden, false);
assert.equal(findText(main, "button", "開始篩選"), undefined);
assert.equal(evidenceReads, 0); view.destroy();
''')


def test_legacy_detail_keeps_note_reloads_conflict_and_only_submits_visible_actions():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {}; FX.refreshStatus = () => {};
const path = "/api/screen/alpha/legacy-review", busy = deferred();
let reads = 0, posts = 0;
let receipt = { code: "alpha", version: 1, revision: "a".repeat(64), category: "unproven",
  actions: ["review"], status: "pending", trade_count: 2, evidence: { source_key: "old/original" } };
const fail = (status, message) => Object.assign(new Error(message), { status });
FX.get = async (url) => {
  if (url === path) { reads++; return receipt; }
  if (url.endsWith("/job")) return { eligible: false, code: "alpha", state: "idle", version: 1, legacy_screen: true, reasons: [] };
  if (url === "/api/screen/alpha") return {code:"alpha",name:"原策略",freeze:{status:"frozen",version:1},record_state:"none"};
  if (url === "/api/screen/jobs") return {workers:[]};
  throw new Error("unexpected " + url);
};
FX.post = async (url, body) => {
  assert.equal(url, path);
  posts++;
  if (posts === 1) { await busy.promise; throw fail(413, "過長"); }
  if (posts === 2) {
    receipt = {...receipt, revision:"b".repeat(64), status:"review", actions:["close_review"]};
    throw fail(409, "另一位使用者已轉人工");
  }
  assert.equal(body.revision, "b".repeat(64));
  assert.equal(body.action, "close_review"); assert.equal(body.note, "原始來源未能核實兩輪制分類");
  return receipt = {...receipt, status:"closed", actions:["reopen"], history:[{status:"closed",note:body.note}]};
};
const view = FX.views.screen(main, "alpha", new URLSearchParams("view=legacy")); await flush();
assert.equal(reads, 1); assert.match(text(main), /2 筆/);
assert.equal(findText(main, "button", "依證據補辦資格"), undefined);
const memo = main.querySelector("textarea"), review = findText(main, "button", "轉人工複核");
memo.value = "原始來源未能核實兩輪制分類";
review.click(); review.click(); assert.equal(posts, 1);
busy.resolve(); await flush();
assert.match(text(main), /500 字後重試/); assert.equal(memo.value, "原始來源未能核實兩輪制分類");
review.click(); await flush();
assert.equal(reads, 2); assert.match(text(main), /另一位使用者已轉人工/);
const close = findText(main, "button", "記錄結論並結案");
assert.equal(close.disabled, false);
memo.value = " "; memo.dispatchEvent(new Event("input")); assert.equal(close.disabled, true);
memo.value = "原始來源未能核實兩輪制分類"; memo.dispatchEvent(new Event("input")); close.click(); await flush();
assert.match(text(main), /人工複核已結案/); assert.match(text(main), /原始來源未能核實兩輪制分類/);
assert.equal(findText(main, "button", "重開人工複核").disabled, true);
assert.equal(posts, 3); view.destroy();
''')
