"""Deep exploration uses the existing tuning queue, with its own bounded manual grid."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from fx.data import config
from fx.web.api import ApiError, App
from fx.web.jobs import JobManager
from fx.web.optimize import make_cases
from fx.web.optimize_manager import Optimizer
from m6_dom import run_dom
from screen_util import freeze_now, make_strategy
from stratgen_util import SYNTH_TUNE


@pytest.fixture
def research(tmp_path, monkeypatch):
    # Test the real planner and persisted queue. A dispatcher would execute these research jobs.
    monkeypatch.setattr(Optimizer, "_ensure_thread", lambda self: None)
    directory = make_strategy(tmp_path / "strategies", frozen=False)
    path = directory / "strategy.py"
    source = path.read_text().replace('        self.params = p', '''
        if p["entry_hour"] == 22 and p["stop_pips"] == 50:
            raise ValueError("incompatible stop")
        self.params = p''')
    path.write_text(source)
    freeze_now(directory)
    app = App(tmp_path / "runs", tmp_path / "data", SYNTH_TUNE, config.symbols(), {}, strategies_dir=directory.parent)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    schema = queue.describe(directory.name)
    body = {"mode": "manual_deep", "basis": "usd", "client_ref": "deep-research-1",
            "start": schema["start"], "end": schema["end"],
            **{"expected_" + k: schema[k] for k in ("version", "sheet_sha256", "code_sha256")}}
    yield directory.name, queue, body
    queue.close()
    jobs.shutdown()


def test_deep_grid_count_includes_one_baseline_and_respects_ceiling(research):
    code, queue, body = research
    schema = queue.describe(code)
    assert (schema["max_cases"], schema["manual_deep_max_cases"]) == (32, 256)
    # Eight hours x four stops. The base hour is absent, so the frozen baseline is one extra case.
    separate = {"entry_hour": list(range(9, 17)), "stop_pips": [10, 12, 14, 16, 16]}
    first = queue.submit(code, {**body, "values": separate})
    assert first["total"] == 33 and first["cases"][0]["baseline"]
    for extra in ({"mode": "manual"}, {"mode": "manual", "basis": "screen"}):
        with pytest.raises(ApiError, match="32"):
            queue.submit(code, {**body, **extra, "values": separate})
    with pytest.raises(ApiError, match="探索回測"):
        queue.submit(code, {**body, "basis": "screen", "values": separate})
    auto = make_cases(schema["params"], ["H1", "H4", "D1"], "H1", {"mode": "auto"}, max_cases=256)
    assert len(auto) <= 32

    axes = {"entry_hour": list(range(1, 17)), "stop_pips": list(range(8, 24))}
    batch = queue.submit(code, {**body, "client_ref": "deep-at-cap", "values": axes})
    expected_ids = [f"{n:02}" for n in range(1, 257)]
    assert batch["total"] == 256 and [c["id"] for c in batch["cases"]] == expected_ids
    assert [c["id"] for c in queue.get(code, batch["id"])["cases"]] == expected_ids
    assert sum(c["baseline"] for c in batch["cases"]) == 1
    with pytest.raises(ApiError, match="256"):
        queue.submit(code, {**body, "values": {**axes, "stop_pips": list(range(21, 37))}})
    assert len(list(queue._batches())) == 2


def test_lost_ack_concurrent_resubmits_and_restart_adopt_the_same_64_cases(research):
    code, queue, body = research
    body["values"] = {"entry_hour": list(range(1, 9)), "stop_pips": list(range(15, 23))}
    replacement = Optimizer(queue.jobs)
    start = Barrier(2)

    def submit(manager):
        start.wait(timeout=5)
        return manager.submit(code, body)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(submit, [queue, replacement])
        assert a["id"] == b["id"] and a["total"] == 64
        reordered = {name: list(reversed(axis)) for name, axis in body["values"].items()}
        assert replacement.submit(code, {**body, "values": reordered})["id"] == a["id"]
        with pytest.raises(ApiError, match="client_ref"):
            queue.submit(code, {**body, "values": {"entry_hour": [1, 2]}})
        assert len(list(queue._batches())) == 1
        saved = json.loads((queue.root / a["id"] / "batch.json").read_text())
        assert all(c["status"] == "queued" and c["request"]["warmup_days"] > 0 for c in saved["cases"])
    finally:
        replacement.close()


@pytest.mark.parametrize(("overrides", "remove", "message"), [
    ({}, "client_ref", "client_ref"), ({}, "expected_version", "凍結版本"),
    ({"client_ref": "tb-signed-grid"}, None, "client_ref"),
    ({"expected_version": 2}, None, "凍結版本"), ({"expected_code_sha256": "0" * 64}, None, "指紋"),
    ({"end": "2026-01-01"}, None, "調參段"),
    ({"values": {"entry_hour": [8, 22], "stop_pips": [20, 50]}}, None, "incompatible stop"),
])
def test_deep_request_rejections_do_not_queue_a_partial_batch(research, overrides, remove, message):
    code, queue, default = research
    body = {**default, "values": {"entry_hour": [7, 8]}, **overrides}
    if remove:
        del body[remove]
    with pytest.raises(ApiError, match=message):
        queue.submit(code, body)
    assert not list(queue._batches())


def test_deep_panel_previews_and_recovers_a_lost_response_after_reload():
    run_dom("common.js", "optimize.js", code=r'''
BrowserElement.prototype.reportValidity = () => true;
const records = new Map(), storage = new Map(), posts = [], promotions = [];
globalThis.sessionStorage = {getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v)};
const api = "/api/optimize/test", code = "test", id = "123456789abc";
const schema = {strategy:code, version:4, sheet_sha256:"a".repeat(64), code_sha256:"b".repeat(64),
  max_cases:32, manual_deep_max_cases:256, start:"2017-01-01", end:"2018-01-01", tf:"H1", timeframes:["H1","H4"],
  params:[{name:"fast", default:1, lo:1, hi:300, is_int:true}], symbol:"EURUSD", batches:[], workers:[]};
FX.get = async url => url === api ? schema : [...records.values()][0];
FX.post = async (url, body) => {
  assert.equal(url, api); posts.push(body);
  if (!records.has(body.client_ref)) {
    records.set(body.client_ref, {id, mode:"manual_deep", basis:"usd", status:"done", total:64, completed:64,
      cases:[{id:"100", status:"done", baseline:false, params:{fast:32}, summary:{n_trades:1}}]});
    throw new Error("response lost");
  }
  return records.get(body.client_ref);
};
FX.researchPromotionAction = (c,b,row) => {
  promotions.push([c,b.id,row.id]); return FX.h("button", null, "送審此參數");
};
location.hash = "#/strategies/test?view=manual-deep";
async function open() {
  const panel = FX.optimizePanel(code, []); main.appendChild(panel); await flush();
  assert.equal(findText(panel,"button","手動深度").getAttribute("aria-pressed"), "true");
  return panel;
}
function enter(panel, values) {
  const input = panel.querySelector('[aria-label="fast 候選值"]');
  input.value = values.join(","); input.dispatchEvent(new Event("input"));
}
let panel = await open();
const vals = Array.from({length:32}, (_,i) => i + 1);
enter(panel, [1,1,...vals]);
assert.match(text(panel), /含基準共 64 組 \/ 256/);
findText(panel,"button","手動候選").click();
assert.match(text(panel), /含基準共 64 組 \/ 32/);
assert.equal(findText(panel,"button","比較候選參數").disabled, true);
findText(panel,"button","手動深度").click();
let send = findText(panel,"button","提交 64 組深度回測");
send.click(); send.click(); await flush();
assert.equal(posts.length,1); assert.match(text(panel), /response lost/);
panel.destroy(); main.replaceChildren();
panel = await open(); enter(panel,[...vals].reverse());
findText(panel,"button","提交 64 組深度回測").click(); await flush();
assert.equal(records.size,1); assert.equal(posts.length,2);
assert.match(posts[0].client_ref,/^deep-/); assert.equal(posts[0].client_ref,posts[1].client_ref);
assert.deepEqual([posts[1].mode,posts[1].basis,posts[1].expected_version,posts[1].expected_sheet_sha256,posts[1].expected_code_sha256],
  ["manual_deep","usd",4,schema.sheet_sha256,schema.code_sha256]);
assert.deepEqual(promotions, [[code,id,"100"]]);
enter(panel,Array.from({length:129},(_,i)=>i+1));
assert.match(text(panel), /含基準共 258 組 \/ 256/);
assert.equal(findText(panel,"button","提交 258 組深度回測").disabled, true);
panel.destroy();
''')
