import json
import threading

import pytest

from m6_dom import run_dom
from fx.web.report_files import read_reports
from fx.web.risk_view import risk_compare_reports
from fx.web.server import ApiError, Handler, RISK_COMPARE_REPORTS_PATH


def _report(equal, input_hash="input-a", config_hash="cfg-a", end_event_id=0, **extra):
    return {"equal": equal, "input_hash": input_hash, "config_hash": config_hash,
            "end_event_id": end_event_id, **extra}


def test_saved_compare_reports_classify_evidence_and_snapshot_advance(tmp_path, monkeypatch):
    folder = tmp_path / "reports" / "risk" / "compare"
    folder.mkdir(parents=True)
    (folder / "01-equal.json").write_text(json.dumps(_report(True, replayed={"state": {"config": {"version": 7}}})))
    (folder / "02-diff.json").write_text(json.dumps(_report(False, snapshot_id="snap-2", mismatch=[{"field": "state"}])))
    (folder / "03-advanced.json").write_text(json.dumps(_report(None, reason_code="SNAPSHOT_ADVANCED", message="資料已推進")))
    (folder / "04-incomplete.json").write_text(json.dumps(_report(True, input_hash=None, config_hash=None, end_event_id=None)))
    (folder / "05-no-verdict.json").write_text(json.dumps({"snapshot_id": "partial", "config_hash": "cfg", "end_event_id": 8}))
    (folder / "06-numeric.json").write_text(json.dumps(_report(1)))
    (folder / "07-unrelated.json").write_text(json.dumps({"ok": True}))
    (folder / "08-bad.json").write_text("{")
    monkeypatch.setattr("fx.web.risk_view.data_config.ROOT", tmp_path)

    status, payload = risk_compare_reports()
    assert status == 200
    rows = {row["filename"]: row for row in payload["reports"]}
    assert rows["01-equal.json"]["status_label"] == "已比對"
    assert rows["01-equal.json"]["result_label"] == "一致"
    assert rows["01-equal.json"]["config_version"] == 7
    assert rows["02-diff.json"]["status_label"] == "已比對"
    assert rows["02-diff.json"]["result_label"] == "不一致"
    assert rows["02-diff.json"]["snapshot_id"] == "snap-2"
    assert rows["02-diff.json"]["end_event_id"] == 0
    assert rows["03-advanced.json"]["status_label"] == "已推進"
    assert rows["03-advanced.json"]["result_label"] is None
    assert rows["04-incomplete.json"]["status_label"] == "證據不足"
    assert rows["04-incomplete.json"]["result_label"] is None
    assert rows["05-no-verdict.json"]["status_label"] == "證據不足"
    assert rows["05-no-verdict.json"]["result_label"] is None
    assert rows["06-numeric.json"]["status_label"] == "證據不足"
    assert rows["06-numeric.json"]["result_label"] is None
    assert "07-unrelated.json" not in rows and "08-bad.json" not in rows


def test_read_reports_rejects_symlinks_skips_bad_and_absent_is_empty(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    (target / "a.json").write_text('{"ok": true}')
    (target / "b.json").write_text("{")
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}')
    (target / "link.json").symlink_to(outside)
    (tmp_path / "alias").symlink_to(target, target_is_directory=True)
    rows = read_reports(tmp_path, ("real",), "*.json")
    assert rows == [("a.json", {"ok": True})]
    assert read_reports(tmp_path, ("absent",), "*.json") == []
    assert read_reports(tmp_path, ("alias",), "*.json") == []
    assert read_reports(tmp_path, ("..",), "*.json") == []


def test_compare_reports_route_is_get_only_and_does_not_admit_post(tmp_path, monkeypatch):
    folder = tmp_path / "reports" / "risk" / "compare"
    folder.mkdir(parents=True)
    (folder / "saved.json").write_text(json.dumps(_report(True)))
    monkeypatch.setattr("fx.web.risk_view.data_config.ROOT", tmp_path)
    monkeypatch.setattr("fx.web.risk_view.risk_account", lambda **_kw: (_ for _ in ()).throw(AssertionError("Account must not be read")))
    from fx.risk.account import Account
    for method in ("compare", "replay", "advance", "halt", "resume"):
        monkeypatch.setattr(Account, method, lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Account operation called")))
    original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    handler = object.__new__(Handler)
    handler.headers = {"Host": "127.0.0.1"}
    handler.path = RISK_COMPARE_REPORTS_PATH
    replies = []
    handler._json = lambda status, obj: replies.append((status, obj))
    class Sentinel:
        def work_lease(self, *_args, **_kwargs):
            raise AssertionError("GET-only report route must not acquire a work lease")
    class Server:
        _admission_lock = threading.RLock()
        _admission_closed = False
        admission_gate = Sentinel()
    handler.server = Server()
    handler._dispatch("POST")
    assert replies[-1][0] == 405
    handler._dispatch("GET")
    assert replies[-1] == (200, {"reports": [
        {"filename": "saved.json", "status": "compared", "status_label": "已比對", "equal": True,
         "result_label": "一致", "reason_code": None, "message": None, "version": None,
         "config_version": None, "snapshot_id": "input-a", "input_hash": "input-a",
         "config_hash": "cfg-a", "end_event_id": 0, "latest_event_id": None,
         "mismatch_count": 0, "mismatch_fields": []}
    ]})
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()} == original


def test_compare_report_dom_shows_all_three_states_and_saved_evidence():
    run_dom("common.js", "risk.js", code=r'''
const fixtureRows = [
  { filename: "a.json", status: "compared", status_label: "已比對", equal: true, version: "r1", config_version: 3,
    snapshot_id: "snapshot-a", input_hash: "hash-a", config_hash: "cfg-a", end_event_id: 0, mismatch_count: 0 },
  { filename: "b.json", status: "compared", status_label: "已比對", equal: false, version: "r2", snapshot_id: "snapshot-b",
    config_hash: "cfg-b", end_event_id: 4, mismatch_count: 1, mismatch_fields: ["state"] },
  { filename: "c.json", status: "advanced", status_label: "已推進", reason_code: "SNAPSHOT_ADVANCED", version: "r3",
    message: "資料已推進", snapshot_id: "snapshot-c", config_hash: "cfg-c", end_event_id: 2, latest_event_id: 3 },
  { filename: "d.json", status: "insufficient", status_label: "證據不足", equal: true },
];
FX.setTitle = () => {};
const requested = [];
FX.get = async (path) => { requested.push(path); return path === "/api/risk/account/compare-reports" ? { reports: fixtureRows } : {
  account: { state: "disabled", label: "已合併但停用" }, snapshot: {}, decisions: { items: [], page: 1, pages: 0, total: 0 },
}; };
FX.post = () => { throw new Error("risk report view must not POST"); };
FX.num = (x) => String(x);
FX.fmtTime = () => "time";
FX.reasonLabel = (x) => x;
const root = document.createElement("main");
FX.views.risk(root);
await new Promise(setImmediate);
const allText = (node) => node.textContent || "";
const text = allText(root);
assert.ok(text.includes("已比對") && text.includes("一致") && text.includes("不一致"));
assert.ok(text.includes("證據不足") && text.includes("已推進"));
assert.ok(text.includes("snapshot-a") && text.includes("快照截止事件") && text.includes("0"));
assert.ok(text.includes("風控設定版本") && text.includes("3"));
assert.ok(text.includes("快照之後資料已推進，報告可能不再對應目前帳本"));
assert.ok(!text.includes("SNAPSHOT_ADVANCED"));
assert.ok(requested.includes("/api/risk/account/compare-reports"));
assert.ok(requested.some((path) => path.startsWith("/api/risk/account?")));
''')


@pytest.mark.parametrize("saved_report,filename,version,cutoff,status_label", [
    (None, None, None, None, None),
    ({"ok": True}, None, None, None, None),
    ({"equal": True, "mismatch": [], "end_event_id": 17,
      "replayed": {"state": {"config": {"version": 7}}}}, "completed.json", 7, 17, "證據不足"),
    ({"config_version": 0, "end_event_id": 0}, "metadata.json", 0, 0, "證據不足"),
    ({"reason_code": "SNAPSHOT_ADVANCED", "latest_event_id": 18, "end_event_id": 17,
      "config_version": 7}, "advanced-incomplete.json", 7, 17, "已推進・證據不足"),
    ({"reason_code": "SNAPSHOT_ADVANCED", "latest_event_id": 18, "end_event_id": 17,
      "config_version": 7, "input_hash": "input", "config_hash": "config"},
     "advanced-complete.json", 7, 17, "已推進"),
], ids=["empty-directory", "unrecognizable-json", "incomplete-compare", "metadata-only-zero",
       "advanced-incomplete", "advanced-complete"])
def test_compare_report_http_and_dom_projection(tmp_path, monkeypatch, saved_report, filename, version, cutoff, status_label):
    folder = tmp_path / "reports" / "risk" / "compare"
    folder.mkdir(parents=True)
    if saved_report is not None:
        name = filename or "unrelated.json"
        (folder / name).write_text(json.dumps(saved_report))
    monkeypatch.setattr("fx.web.risk_view.data_config.ROOT", tmp_path)

    handler = object.__new__(Handler)
    handler.headers = {"Host": "127.0.0.1"}
    handler.path = RISK_COMPARE_REPORTS_PATH
    replies = []
    handler._json = lambda status, obj: replies.append((status, obj))

    class Server:
        _admission_lock = threading.RLock()
        _admission_closed = False

    handler.server = Server()
    handler._dispatch("GET")
    api_status, api_payload = replies[-1]
    assert api_status == 200
    if filename is None:
        assert api_payload == {"reports": []}
    else:
        assert len(api_payload["reports"]) == 1
        row = api_payload["reports"][0]
        assert row["filename"] == filename
        assert row["config_version"] == version
        assert row["end_event_id"] == cutoff
        assert row["status_label"] == status_label
        assert row["status"] == ("advanced" if status_label.startswith("已推進") else "insufficient")
        if status_label.startswith("已推進"):
            assert row["latest_event_id"] == 18

    # Feed the exact HTTP payload into the page's GET stub so projection and
    # rendering are checked together against the same saved report response.
    api_json = json.dumps(api_payload, ensure_ascii=False)
    run_dom("common.js", "risk.js", code=f'''
const apiPayload = {api_json};
FX.setTitle = () => {{}};
FX.get = async (path) => path === "/api/risk/account/compare-reports" ? apiPayload : {{
  account: {{ state: "disabled", label: "已合併但停用" }}, snapshot: {{}},
  decisions: {{ items: [], page: 1, pages: 0, total: 0 }},
}};
FX.post = () => {{ throw new Error("risk report view must not POST"); }};
FX.num = (x) => String(x);
FX.fmtTime = () => "time";
FX.reasonLabel = (x) => x;
const root = document.createElement("main");
FX.views.risk(root);
await new Promise(setImmediate);
const row = root.querySelector(".risk-compare-row");
const expectedFilename = {json.dumps(filename, ensure_ascii=False)};
if (expectedFilename !== null) {{
  assert.ok(row, "saved report should render a row");
  const values = Object.fromEntries(row.querySelectorAll("dt").map((dt) => [dt.textContent, dt.nextSibling.textContent]));
  assert.equal(values["風控設定版本"], String({json.dumps(version)}));
  assert.equal(values["快照截止事件"], String({json.dumps(cutoff)}));
  assert.ok(row.textContent.includes(expectedFilename));
  assert.equal(row.querySelector(".risk-compare-title .badge").textContent, {json.dumps(status_label, ensure_ascii=False)});
  const advancedWarnings = row.querySelectorAll(".risk-compare-advanced");
  assert.equal(advancedWarnings.length, {1 if status_label and status_label.startswith("已推進") else 0});
  if (expectedFilename.startsWith("advanced-")) {{
    assert.equal(values["比對結束時的最新事件"], "18");
  }}
  if (expectedFilename === "advanced-complete.json") {{
    assert.ok(!row.textContent.includes("證據不足"));
  }}
  if (expectedFilename === "completed.json" || expectedFilename === "metadata.json") {{
    assert.ok(!row.textContent.includes("已推進"));
  }}
  assert.ok(!root.textContent.includes("目前沒有已保存的比對報告"));
}} else {{
  assert.ok(root.textContent.includes("目前沒有已保存的比對報告"));
  assert.equal(root.querySelectorAll(".risk-compare-row").length, 0);
}}
''')
