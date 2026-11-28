import json
from pathlib import Path
from types import SimpleNamespace

from fx.web import spread_view
from fx.web.server import Handler
from m6_dom import run_dom


def _report():
    return {
        "symbol": "EURUSD", "pip_size": 0.0001, "years": [2023, 2024], "live_source": None,
        "session_applied": True, "spread_definition": "(ask_close - bid_close) / pip_size",
        "hour_definition": "UTC hour", "comparison_rule": "ratio greater than 2 or below 0.5",
        "archive": [{"source": "archive", "year": 2023, "spread_n": 100, "spread_median": 1.0}],
        "archive_pooled_median": 1.0, "archive_baseline_status": "available",
        "live": [{"source": "feed-a", "year": 2024, "spread_n": 50, "spread_median": 2.5}],
        "comparison": [{"source": "feed-a", "year": 2024, "group_median": 2.5,
                        "archive_pooled_median": 1.0, "ratio": 2.5, "different": True,
                        "comparison_status": "compared"}], "hints": [],
    }


def test_projection_keeps_only_actual_report_envelopes(monkeypatch):
    report = _report()
    monkeypatch.setattr(spread_view.config, "ROOT", Path("/project"))
    monkeypatch.setattr(spread_view, "read_reports", lambda *args: [
        ("EURUSD-spread.json", report), ("not-related.json", report),
        ("bad-spread.json", {"symbol": "GBPUSD"}),
    ])
    status, payload = spread_view.spread_reports()
    assert status == 200
    assert payload == {"reports": [{**report, "filename": "EURUSD-spread.json"}]}
    malformed = {**report, "years": "bad"}
    assert not spread_view._valid(malformed)


def test_report_http_route_reads_fixture_and_post_bypasses_admission(tmp_path, monkeypatch):
    report = _report()
    report_dir = tmp_path / "reports" / "spread"
    report_dir.mkdir(parents=True)
    (report_dir / "EURUSD-spread.json").write_text(json.dumps(report), encoding="utf-8")
    (report_dir / "unrelated.json").write_text(json.dumps(report), encoding="utf-8")
    (report_dir / "bad-spread.json").write_text('{"symbol":"GBPUSD"}', encoding="utf-8")
    before = {p.name: p.read_bytes() for p in report_dir.iterdir()}
    monkeypatch.setattr(spread_view.config, "ROOT", tmp_path)
    handler = object.__new__(Handler)
    # Intentionally has no admission lock/gate fields: POST must be rejected before admission.
    handler.server = SimpleNamespace()
    handler.path = "/api/data/spread-reports"
    handler._host_ok = lambda: True
    result = []
    handler._json = lambda status, payload: result.append((status, payload))
    handler._dispatch("GET")
    assert result == [(200, {"reports": [{**report, "filename": "EURUSD-spread.json"}]})]
    result.clear()
    handler._dispatch("POST")
    assert result == [(405, {"error": "點差報告頁面只接受讀取請求"})]
    assert {p.name: p.read_bytes() for p in report_dir.iterdir()} == before


def test_spread_report_panel_renders_comparison_and_empty_instructions():
    run_dom("common.js", "data.js", code=r'''
FX.setTitle = () => {};
FX.get = async path => {
  if (path === "/api/data") return new Promise(() => {});
  if (path === "/api/data/quality") return new Promise(() => {});
  if (path === "/api/data/spread-reports") return {reports: [{
    filename:"EURUSD-spread.json",symbol:"EURUSD",pip_size:0.0001,
    spread_definition:"(ask_close - bid_close) / pip_size",comparison_rule:"比值大於 2 標記差異",
    archive_baseline_status:"available",archive_pooled_median:1,
    archive:[{source:"archive",year:2023,n:100,spread_median:1}],
    live:[{source:"feed-a",year:2024,spread_n:50,spread_median:2.5}],
    comparison:[{source:"feed-a",year:2024,group_median:2.5,ratio:2.5,different:true,comparison_status:"compared"}],hints:[]
  }]};
  throw new Error(path);
};
const view = FX.views.data(main);
await flush();
assert.match(main.textContent, /跨來源點差報告/);
assert.match(main.textContent, /EURUSD-spread.json/);
assert.match(main.textContent, /已比較/);
assert.match(main.textContent, /50/);
const reportTables = main.querySelectorAll("section.panel").find(panel => panel.textContent.includes("跨來源點差報告")).querySelectorAll("table");
assert.ok(reportTables.length >= 3);
assert.ok(reportTables.flatMap(table => table.querySelectorAll("th")).every(th => !th.classList.contains("hide-narrow")));
view.destroy();
FX.get = async path => path === "/api/data/spread-reports" ? {reports:[]} : new Promise(() => {});
const empty = document.createElement("main"); document.body.append(empty);
FX.views.data(empty);
await flush();
assert.match(empty.textContent, /fx data spread-report --symbol EURUSD/);
assert.match(empty.textContent, /reports\/spread/);
''')


def test_data_page_keeps_reports_read_only_until_quality_recalculation():
    run_dom("common.js", "data.js", code=r'''
FX.setTitle = () => {};
const calls = [];
const report = {filename:"EURUSD-spread.json",symbol:"EURUSD",years:[2023],live_source:null,
  session_applied:true,spread_definition:"(ask_close - bid_close) / pip_size",comparison_rule:"strict ratio > 2 or < 0.5",
  archive_baseline_status:"available",archive_pooled_median:1,
  archive:[{source:"archive",year:2023,spread_n:100,spread_median:1}],
  live:[{source:"feed-a",year:2024,spread_n:50,spread_median:2.00001}],
  comparison:[{source:"feed-a",year:2024,group_median:2.00001,ratio:2.00001,different:true,comparison_status:"compared"}],hints:[]};
const quality = {state:"idle",computed_at:"2026-11-28T00:00:00Z",result:{gap_minutes:60,
  symbols:{EURUSD:{pip_size:0.0001,years:{},segments:{}}}}};
FX.get = async path => { calls.push(["GET",path]);
  if (path === "/api/data") return {segments:{tune:["2020-01-01","2022-01-01"],validate:["2022-01-01","2024-01-01"],holdout:["2024-01-01",null]},inventory:{},symbols:{},timeframes:[],commands:[]};
  if (path === "/api/data/quality") return quality;
  if (path === "/api/data/spread-reports") return {reports:[report]};
  if (path === "/api/status") return {};
  throw new Error(path);
};
FX.post = async (path, body) => { calls.push(["POST",path,body]); return {}; };
FX.refreshStatus = () => FX.get("/api/status");
const view = FX.views.data(main);
await flush();
assert.deepEqual(calls, [["GET","/api/data/spread-reports"],["GET","/api/data"],["GET","/api/data/quality"]]);
assert.match(main.textContent, /2\.00001/);
assert.match(main.textContent, /點差樣本數/);
const recalc = findText(main, "button", "重新計算");
assert.ok(recalc);
recalc.click();
await flush();
assert.deepEqual(calls.slice(3), [["POST","/api/data/quality",{}],["GET","/api/status"],["GET","/api/data/quality"]]);
assert.match(main.textContent, /EURUSD-spread\.json/);
view.destroy();
''')
