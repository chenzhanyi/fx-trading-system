"""分析平台的「策略篩選」頁：只讀篩選記錄；驗證段的數字只在門 5 跑過後給。"""
from __future__ import annotations

import http.client
import json
import threading

import pytest

from fx.data import config
from fx.screen.core import legacy_submission_snapshot, make_ctx, screen
from fx.web import api
from fx.web.api import ApiError, App
from fx.web.server import make_server

from screen_util import CFG, EDGE, FLAT, SEGS, edit_file, make_data, make_strategy


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("screen_web")
    make_data(tmp / "edge", EDGE)
    make_data(tmp / "flat", FLAT)
    root = tmp / "strategies"
    for c in ("good_a", "good_b", "loser", "never", "zz_changed"):
        make_strategy(root, c)
    make_strategy(root, "draft", frozen=False)

    def go(data, codes, summary):
        ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=data, cache_dir=tmp / "cache", workers=1, progress=lambda *_: None)
        screen([root / c for c in codes], ctx=ctx, validation_log=tmp / "v.log",
               summary_path=(root / "_篩選總表.json") if summary else None,
               rules_submission=legacy_submission_snapshot(cfg=CFG, segments=SEGS))
    go(tmp / "edge", ["good_a", "good_b", "zz_changed"], True)
    go(tmp / "flat", ["loser"], False)
    edit_file(root / "zz_changed" / "strategy.py", 'title = "測試優勢策略"', 'title = "改過"')
    app = App(runs_dir=tmp / "runs", data_dir=tmp, segments=SEGS, symbols=config.symbols(), registry={},
              strategies_dir=root)
    return app


def test_list(site):
    st, body = api.screen_list(site)
    rows = {r["code"]: r for r in body["strategies"]}
    assert set(rows) == {"good_a", "good_b", "loser", "never", "zz_changed", "draft"}
    assert rows["good_a"]["gates"] == ["pass"] * 5 and rows["good_a"]["correlation"]["label"] == "保留"
    assert "與 good_a 高度相關" in rows["good_b"]["correlation"]["label"]
    assert rows["loser"]["gates"] == ["pass", "fail", "unchecked", "unchecked", "unchecked"]
    assert rows["never"]["gates"] == ["not_run"] * 5 and rows["never"]["record_state"] == "none"
    assert rows["zz_changed"]["record_state"] == "stale" and rows["zz_changed"]["freeze"]["status"] == "mismatch"
    assert rows["zz_changed"]["correlation"] is None
    assert rows["draft"]["freeze"]["status"] == "unfrozen" and rows["draft"]["name"].startswith("測試優勢策略")


def test_detail_hides_validation_unless_run(site):
    _, good = api.screen_detail(site, "good_a")
    g5 = good["record"]["gates"]["5"]
    assert g5["status"] == "pass" and g5["n_trades"] == 21 and "validate" in good["record"]["ranges"]
    assert good["record"]["gates"]["4"]["neighbors"] and len(good["record"]["gates"]["3"]["tiers"]) == 3
    _, lose = api.screen_detail(site, "loser")
    assert lose["record"]["gates"]["5"] == {"id": 5, "name": "驗證段", "status": "unchecked"}
    assert "validate" not in lose["record"]["ranges"]
    _, never = api.screen_detail(site, "never")
    assert never["record"] is None


def test_v2_screen_api_keeps_a_gates_without_legacy_gate5(tmp_path):
    root = tmp_path / "strategies"
    d = make_strategy(root, "a_probe")
    current = json.loads((d / "凍結.json").read_text(encoding="utf-8"))["current"]
    record = {**current, "code": "a_probe", "name": "A fixture", "symbol": "EURUSD", "timeframe": "M1",
              "passed": False, "first_round_passed": False, "candidate_passed": True,
              "ruleset_id": "two_round_v2", "rules_hash": "a" * 64, "family_id": "a_probe", "family_n": 1,
              "correlation": {"status": "pending_cohort"}, "ranges": {"development": ["2015-01-01", "2024-01-01"]},
              "gates": {"A1": {"status": "pass", "n_trades": 36,
                                "bootstrap": {"sample_size": 36, "iid_lower_bound": 1.0,
                                              "moving_block_lower_bound": 0.9, "lower_bound": 0.9}},
                        "A4": {"status": "pending_cohort"}}}
    (d / "篩選記錄.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SEGS,
              symbols=config.symbols(), registry={}, strategies_dir=root)
    status, detail = api.screen_detail(app, "a_probe")
    assert status == 200
    assert set(detail["record"]["gates"]) == {"A1", "A4"}
    assert detail["record"]["gates"]["A4"]["status"] == "pending_cohort"
    status, listing = api.screen_list(app)
    row = next(item for item in listing["strategies"] if item["code"] == "a_probe")
    assert row["gate_results"]["A1"]["status"] == "pass"
    assert row["gate_results"]["A4"]["status"] == "pending_cohort"
    assert row["cohort_status"] == "pending_cohort"


def test_v2_redundant_detail_exposes_statistical_and_replacement_evidence(tmp_path):
    root = tmp_path / "strategies"
    d = make_strategy(root, "a_redundant")
    current = json.loads((d / "凍結.json").read_text(encoding="utf-8"))["current"]
    lineage = {"family_id": "a_redundant", "classification": "A", "family_n": 1,
               "reservation_id": "reservation-1"}
    reason = "冗餘（被 a_anchor 取代；相關係數 0.82）"
    record = {**current, "code": "a_redundant", "name": "Redundant fixture", "symbol": "XAUUSD",
              "timeframe": "M1", "passed": False, "statistical_passed": True,
              "candidate_passed": False, "first_round_passed": False,
              "ruleset_id": "two_round_v2", "rules_hash": "b" * 64, "family_id": "a_redundant",
              "lineage": lineage, "cohort": {"status": "redundant", "candidate": False,
                  "reason": reason, "selected_by": "a_anchor", "pearson": 0.82},
              "ranges": {"development": ["2015-01-01", "2024-01-01"]},
              "gates": {"A1": {"status": "pass"}, "A4": {"status": "redundant", "reason": reason}}}
    (d / "篩選記錄.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SEGS,
              symbols=config.symbols(), registry={}, strategies_dir=root)

    status, detail = api.screen_detail(app, "a_redundant")

    assert status == 200
    assert detail["record"]["statistical_passed"] is True
    assert detail["record"]["candidate_passed"] is False
    assert detail["record"]["lineage"] == lineage
    assert detail["record"]["cohort"]["reason"] == reason


@pytest.mark.parametrize("bad,status", [("../x", 400), ("Bad", 400), ("nope", 404)])
def test_detail_bad_code(site, bad, status):
    with pytest.raises(ApiError) as e:
        api.screen_detail(site, bad)
    assert e.value.status == status


def test_http_routes_and_no_trigger(site):
    srv = make_server(0, runs_dir=site.runs_dir, data_dir=site.data_dir, segments=SEGS, symbols=config.symbols(),
                      registry={}, strategies_dir=site.strategies_dir)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        def req(method, path):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request(method, path, body=b"{}" if method == "POST" else None,
                      headers={"Content-Type": "application/json"} if method == "POST" else {})
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")
        assert req("GET", "/api/screen")[0] == 200
        st, body = req("GET", "/api/screen/good_a")
        assert st == 200 and body["record"]["passed"]
        st, chart = req("GET", "/api/screen/good_a/chart")
        assert st == 200 and chart["code"] == "good_a" and chart["available"] is False
        assert chart["warnings"] == ["無法確認凍結版本與實際計算完全一致，圖表不可用。"]
        assert "holdout" not in json.dumps(chart).lower() and "validate" not in json.dumps(chart).lower()
        assert req("GET", "/api/screen/..%2Fx")[0] == 400
        assert req("POST", "/api/screen")[0] == 405           # 平台不觸發篩選
    finally:
        srv.shutdown()
        srv.server_close()


# ── 批次篩選表：篩選、全選（node 跑真實的 screen.js，不碰真實數據） ──────────────
def _run_node(tmp_path, body, rows=None, queue=None):
    import shutil
    import subprocess

    from test_console import DOM_SHIM, STATIC_DIR

    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node")
    script = DOM_SHIM + r"""
const handlers = new Map();
El_.prototype.addEventListener = function (type, fn) { handlers.set(this, Object.assign(handlers.get(this) || {}, { [type]: fn })); };
Node.prototype.querySelector = () => null; Node.prototype.querySelectorAll = () => [];
El_.prototype.focus = function () {}; Object.defineProperty(El_.prototype, "dataset", { get() { return this._ds || (this._ds = {}); } });
El_.prototype.append = function (...cs) { for (const c of cs) this.appendChild(typeof c === "string" ? document.createTextNode(c) : c); };
globalThis.requestAnimationFrame = () => 0;
""" + "\n".join((STATIC_DIR / "js" / name).read_text(encoding="utf-8")
                for name in ("common.js", "market_sync.js", "screen.js")) + f"""
const ROWS = {json.dumps(rows or [], ensure_ascii=False)}, QUEUE = {json.dumps(queue or {}, ensure_ascii=False)};
const T = FX.screenTable;
FX.setTitle = () => {{}}; FX.go = () => {{}};
const tick = () => new Promise((r) => setTimeout(r, 30));
const text = (n) => n.nodeType === 3 ? n.data : (n.childNodes || []).map(text).join("|");
const all = (n, f, out = []) => {{ if (f(n)) out.push(n); for (const c of n.childNodes || []) all(c, f, out); return out; }};
const fire = (el, type) => handlers.get(el)[type]();
const out = {{}};
(async () => {{
{body}
  console.log(JSON.stringify(out));
  process.exit(0);
}})();
"""
    p = tmp_path / "t.js"
    p.write_text(script, encoding="utf-8")
    r = subprocess.run([node, str(p)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def _row(code, freeze="frozen", state="none", passed=False, symbol="EURUSD", tf="M15", gates=None, name=""):
    return {"code": code, "name": name or code, "symbol": symbol, "timeframe": tf, "version": 1,
            "freeze": {"status": freeze, "label": freeze, "version": 1}, "record_state": state, "passed": passed,
            "gates": gates or ["not_run"] * 5, "correlation": None, "screened_at": None, "stopped_at": None}


MIXED = [_row("a_todo"), _row("b_todo", symbol="XAUUSD", tf="H4"), _row("c_stale", state="stale", gates=["pass"] * 2 + ["not_run"] * 3),
         _row("d_fail", state="current", gates=["pass", "fail"] + ["unchecked"] * 3),
         _row("e_pass", state="current", passed=True, gates=["pass"] * 5), _row("f_draft", freeze="unfrozen", name="草稿")]


def test_batch_table_filter_counts_and_logic(tmp_path):
    out = _run_node(tmp_path, r"""
  out.counts = T.statusCounts(ROWS, { status: "all" });
  out.byStatus = Object.fromEntries(T.STATUS_FILTERS.map(([k]) => [k, T.filterRows(ROWS, { status: k }).map((r) => r.code)]));
  out.xau = T.statusCounts(ROWS, { symbol: "XAUUSD" });
  out.search = T.filterRows(ROWS, { status: "all", q: " 草稿 " }).map((r) => r.code);
  out.tf = T.filterRows(ROWS, { status: "todo", timeframe: "H4" }).map((r) => r.code);
  out.gates = ROWS.map(T.passedGates);
  out.candidateGateCount = T.passedGates({ gate_statuses: ["pass", "pass", "pass", "pass", "pass", "candidate"] });
  out.gateStatusLabels = [T.statusText("candidate"), T.statusText("statistical_fail")];
  out.correlationGateName = T.v2GateName("correlation");
  const old = { ...ROWS[0], eligible: false, legacy_screen: true };
  out.legacyFilter = ["todo", "legacy"].map((status) => T.filterRows([old], { status }).length);
""", rows=MIXED)
    assert out["counts"] == {"all": 6, "todo": 2, "stale": 1, "failed": 1, "passed": 1, "unfrozen": 1,
                             "pending": 0, "redundant": 0, "tune": 0, "excluded": 0, "legacy": 0,
                             "batch_cancelled": 0, "convert": 0}
    assert out["legacyFilter"] == [0, 1]
    assert out["byStatus"]["todo"] == ["a_todo", "b_todo"]          # frozen + no record for the current version only
    assert out["byStatus"]["stale"] == ["c_stale"] and out["byStatus"]["unfrozen"] == ["f_draft"]
    assert out["byStatus"]["failed"] == ["d_fail"] and out["byStatus"]["passed"] == ["e_pass"]
    assert out["xau"]["all"] == 1 and out["xau"]["todo"] == 1       # counts follow the symbol filter
    assert out["search"] == ["f_draft"] and out["tf"] == ["b_todo"]
    assert out["gates"] == [0, 0, 2, 1, 5, 0]
    assert out["candidateGateCount"] == 6
    assert out["gateStatusLabels"] == ["候選", "統計未通過"]
    assert out["correlationGateName"] == "相關性去重"


@pytest.mark.usefixtures("historical_class_a_screening")
def test_batch_table_filters_the_saved_cancelled_score_separately(tmp_path):
    from types import SimpleNamespace
    from fx.screen import core
    from fx.web.api import screen_list
    from test_screen_batch_adjudication import BATCH, scored
    from test_screen_v2_core_cohort import _v2_snapshot

    strategies = tmp_path / "strategies"
    directory, _ = scored(strategies, "cancelled_score", _v2_snapshot()["rules"])
    core.cancel_batch_scores(strategies, BATCH, [directory.name])
    current = screen_list(SimpleNamespace(strategies_dir=strategies))[1]["strategies"][0]
    assert current["record_state"] == "current" and current["cohort_status"] == "batch_cancelled"
    out = _run_node(tmp_path, r"""
  out.before = T.statusCounts(ROWS.slice(0, -1), {});
  out.after = T.statusCounts(ROWS, {});
  const cancelled = ROWS.slice(-1);
  out.filters = T.STATUS_FILTERS.map(([k]) => k).filter((k) => T.filterRows(cancelled, { status: k }).length);
""", rows=[*MIXED, current])
    assert out["after"] == {**out["before"], "all": out["before"]["all"] + 1, "batch_cancelled": 1}
    assert out["filters"] == ["all", "batch_cancelled"]


def test_batch_table_select_all_visible_eligible_and_cap(tmp_path):
    out = _run_node(tmp_path, r"""
  const items = (n) => Array.from({ length: n }, (_, i) => ({ code: "s" + i, version: 1, valid: i % 10 !== 9 }));
  const small = [{ code: "x", version: 1, valid: true }, { code: "y", version: 1, valid: false }, { code: "z", version: 2, valid: true }];
  out.small = T.planSelectAll(small, new Map(), 50);
  out.capped = T.planSelectAll(items(80), new Map(), 50);
  out.cappedAdd = out.capped.add.length;
  out.cappedFirst = out.capped.add[0][0]; out.cappedLast = out.capped.add[49][0];
  const have = new Map(small.filter((i) => i.valid).map((i) => [i.code, i.version]));
  out.clear = T.planSelectAll(small, new Map([...have, ["hidden", 1]]), 50);
  out.full = T.planSelectAll(items(3), new Map(Array.from({ length: 50 }, (_, i) => ["other" + i, 1])), 50);
  out.fullPartial = T.planSelectAll(items(3), new Map([...Array.from({ length: 49 }, (_, i) => ["other" + i, 1]), ["s0", 1]]), 50);
""")
    assert out["small"] == {"action": "select", "add": [["x", 1], ["z", 2]], "skipped": 0}
    assert out["cappedAdd"] == 50 and (out["cappedFirst"], out["cappedLast"]) == ("s0", "s54")   # s9, s19, ... skipped as ineligible
    assert out["capped"]["skipped"] == 72 - 50
    assert out["clear"] == {"action": "clear", "codes": ["x", "z"], "skipped": 0}                  # hidden selection untouched
    assert out["full"]["add"] == [] and out["full"]["skipped"] == 3
    assert out["fullPartial"]["action"] == "clear" and out["fullPartial"]["codes"] == ["s0"]


def test_batch_table_view_select_all_filter_and_hidden_selection(tmp_path):
    rows = [_row(f"t{i:02d}", symbol="EURUSD" if i < 60 else "XAUUSD") for i in range(70)] + [_row("zz_draft", freeze="unfrozen")]
    queue = {"strategies": [{"code": r["code"], "version": 1, "eligible": r["freeze"]["status"] == "frozen", "reasons": ["請先凍結"]}
                            for r in rows], "jobs": [], "summary": {}, "workers": []}
    out = _run_node(tmp_path, r"""
  const paths = { "/api/screen": { strategies: ROWS, summary_time: null }, "/api/screen/jobs": QUEUE };
  FX.get = async (path) => paths[path] || { jobs: [], workers: [], symbols: [] };
  const main = document.createElement("main");
  const view = FX.views.screenList(main, new URLSearchParams());
  await tick();
  const header = all(main, (n) => n.tagName === "input" && n.attrs["aria-label"] && n.attrs["aria-label"].startsWith("全選"))[0];
  const rowBoxes = () => all(main, (n) => n.tagName === "input" && n.attrs["data-screen-code"]);
  const status = () => ({ nodeType: 3, data: all(main, (n) => n.tagName === "span" && (n.textContent || "").startsWith("已勾選"))[0].textContent });
  const field = (label) => all(main, (n) => n.tagName === "select" && n.attrs["aria-label"] === label)[0];
  out.rows0 = rowBoxes().length;
  header.checked = true; fire(header, "change"); await tick();
  out.after1 = text(status());
  out.checkedBoxes = rowBoxes().filter((b) => b.checked).length;
  out.disabledDraft = rowBoxes().find((b) => b.attrs["data-screen-code"] === "zz_draft").checked;
  const sym = field("品種"); sym.value = "XAUUSD"; fire(sym, "change"); await tick();
  out.filtered = rowBoxes().length;
  out.after2 = text(status());
  out.statusOptions = text(field("狀態"));
  const search = all(main, (n) => n.tagName === "input" && n.attrs.type === "search")[0];
  search.value = "nomatch"; fire(search, "input"); await tick();
  out.empty = text(main).includes("沒有符合目前篩選的策略");
  out.afterEmpty = text(status());
  view.destroy();
""", rows=rows, queue=queue)
    assert out["rows0"] == 71 and out["checkedBoxes"] == 50
    assert "已勾選 50 項" in out["after1"] and "另有 20 項沒有勾選" in out["after1"] and "每批最多 50 項" in out["after1"]
    assert out["disabledDraft"] is False
    assert out["filtered"] == 10 and "其中 50 項不在目前篩選中" in out["after2"]       # 50 kept even though hidden
    assert "可篩選（已凍結、未篩選）（10）" in out["statusOptions"]
    assert out["empty"] is True and "已勾選 50 項（其中 50 項不在目前篩選中）" in out["afterEmpty"]
    for page in (out["after1"], out["statusOptions"]):
        assert "/api/" not in page


def test_cache_form_keeps_symbol_checked_when_initial_station_request_resolves(tmp_path):
    out = _run_node(tmp_path, r"""
  let resolveQueue;
  const queuePending = new Promise((resolve) => { resolveQueue = resolve; });
  let posted = null;
  FX.get = async (path) => {
    if (path === "/api/screen/cache") return { symbols: [{ symbol: "EURUSD", files: 2, bytes: 120 }], jobs: [] };
    if (path === "/api/screen/jobs") return queuePending;
    if (path === "/api/screen") return { strategies: [], summary_time: null };
    return { jobs: [], workers: [], symbols: [] };
  };
  FX.post = async (path, payload) => { posted = { path, payload }; return { jobs: [] }; };
  const main = document.createElement("main");
  El_.prototype.hasAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); };
  El_.prototype.removeAttribute = function (name) { delete this.attrs[name]; };
  Object.defineProperty(El_.prototype, "value", { get() { return this.attrs.value; }, set(v) { this.attrs.value = v; } });
  Object.defineProperty(El_.prototype, "parentElement", { get() { return this.parentNode?.nodeType === 1 ? this.parentNode : null; } });
  Node_.prototype.querySelectorAll = function (selector) {
    const match = selector === "input" ? (n) => n.tagName === "input"
      : selector === "[data-user-editing=true]" ? (n) => n.attrs?.["data-user-editing"] === "true" : () => false;
    return all(this, match).filter((n) => n !== this);
  };
  document.getElementById = (id) => id === "main" ? main : null;
  const view = FX.views.screenList(main, new URLSearchParams());
  await tick();
  const symbol = all(main, (n) => n.tagName === "input" && n.attrs.value === "EURUSD")[0];
  out.symbolAvailableBeforeStations = Boolean(symbol);
  symbol.checked = true; fire(symbol, "change");
  out.editingBeforeStations = FX.isEditing();
  resolveQueue({ strategies: [], jobs: [], summary: {}, workers: [{ id: "ws-a", label: "工作站 A", enabled: true }] });
  await tick();
  const station = all(main, (n) => n.tagName === "input" && n.attrs.value === "ws-a")[0];
  const renderedSymbol = all(main, (n) => n.tagName === "input" && n.attrs.value === "EURUSD")[0];
  out.symbolStillChecked = renderedSymbol.checked;
  out.stationAvailable = Boolean(station);
  if (station) {
    station.checked = true; fire(station, "change");
    const send = all(main, (n) => n.tagName === "button" && text(n).includes("預先同步歷史資料"))[0];
    out.submitEnabled = !send.disabled;
    fire(send, "click"); await tick();
    out.posted = posted;
  }
  view.destroy();
""")
    assert out["symbolAvailableBeforeStations"] is True
    assert out["editingBeforeStations"] is True
    assert out["symbolStillChecked"] is True
    assert out["stationAvailable"] is True and out["submitEnabled"] is True
    assert out["posted"] == {"path": "/api/screen/cache", "payload": {"workers": ["ws-a"], "symbols": ["EURUSD"]}}
