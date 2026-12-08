from m6_dom import run_dom


SCREEN = r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const api = "/api/screen/alpha", path = api + "/tuning";
const freeze = {status: "frozen", version: 1, label: "已凍結 v1"};
const identity = {code: "alpha", version: 1, sheet_sha256: "a".repeat(64), code_sha256: "b".repeat(64)};
const parameters = [
  {name: "fast", default: 5, range: "3 至 9", source: "作者", min:3, max:9, is_int:true},
  {name: "slow", default: 25, range: "20 至 30", source: "規則單", min:20, max:30},
  {name: "exit_rule", default:true, range:"固定", source:"作者", adjustable:false},
];
let current = {...identity, state: "review", label: "待複審", message: "請核對 fast 與 slow 的關係",
  reviewable: true, plan: null, parameters};
let reads = 0, jobReads = 0;
const posts = [];
FX.get = async (url) => {
  if (url === path) { reads++; return current; }
  if (url === api) return {code: "alpha", freeze, record_state: "none"};
  if (url === api + "/job") {
    jobReads++;
    return {code: "alpha", version: 1, eligible: false, state: "idle", formal_tuning:current,
      reasons: ["B 類策略要先跑調優批次"]};
  }
  if (url === "/api/screen/cache") return {jobs: [], symbols: []};
  if (url === "/api/screen/jobs") return {jobs: [], workers: [], summary: {}, strategies: []};
  if (url === "/api/screen") return {strategies: [
    {code:"alpha", freeze, tune_required:"正式調優", formal_tuning:current, record_state:"none", gate_statuses:[]},
    {code:"excluded", freeze, tune_required:"無穩定值", tune_excluded:true, record_state:"none", gate_statuses:[]},
    {code:"fixed", freeze, record_state:"none", gate_statuses:[]},
  ]};
  throw new Error("unexpected GET " + url);
};
FX.post = async (url, body) => { posts.push([url, body]); };
'''


def test_pending_status_opens_formal_progress_and_registered_plan_is_read_only():
    run_dom("common.js", "screen.js", code=SCREEN + r'''
current = {...current, state:"registered", label:"已登記", message:"自動派單已關閉", reviewable:false,
  plan:{core:{fast:[3, 5, 9]}, non_core_scan:{slow:[20, 30]}, constraints:["fast < slow"]}};
location.hash = "#/screen";
FX.route();
await flush();
let link = main.querySelector('[data-tuning-code="alpha"]');
assert.equal(link.getAttribute("href"), "#/screen/alpha?view=tuning");
assert.match(text(link.parentNode), /已登記自動派單已關閉/);
assert.equal(main.querySelectorAll("[data-tuning-code]").length, 1);
assert.equal(reads, 0);
link.focus();
current = {...current, label:"等待研究名額", message:"工作站忙碌"};
await advance(30000);
link = main.querySelector('[data-tuning-code="alpha"]');
assert.match(text(link.parentNode), /等待研究名額工作站忙碌/);
assert.equal(document.activeElement, link);
// Follow the native hash anchor through the application's real route handler.
document.body.addEventListener("click", (event) => {
  const href = event.target.closest("a")?.getAttribute("href");
  if (href) { location.hash = href; FX.route(); }
});
link.click();
await flush();
const section = main.querySelector(".screen-tuning");
assert.equal(section.hidden, false);
assert.match(text(section), /工作站忙碌/);
assert.match(text(section.querySelector("details")), /核心參數 fast · 3、5、9/);
assert.match(text(section), /獨立掃描 slow · 20、30/);
assert.match(text(section), /fast < slow/);
assert.equal(section.querySelectorAll("input, button, select, textarea").length, 0);
current = {...current, state:"grid", label:"正在比較核心參數", message:"已完成 2 組"};
await advance(15000);
assert.match(text(section), /正在比較核心參數已完成 2 組/);
assert.ok(reads >= 2);
const beforeHandoff = jobReads;
current = {...current, state:"done", label:"已選參送篩", message:"已加入篩選隊列", selected_params:{fast:5}, worker:"local"};
await advance(15000);
assert.match(text(section), /選定參數 · fast=5/);
assert.ok(jobReads > beforeHandoff, "the adjacent screening task updates after a formal handoff");
assert.equal(posts.length, 0);
''')


def test_review_validates_inputs_keeps_draft_during_progress_refresh_and_submits_once():
    run_dom("common.js", "screen.js", code=SCREEN + r'''
const pending = deferred();
FX.post = async (url, body) => {
  posts.push([url, body]); await pending.promise;
  current = {...current, state:"registered", label:"已登記", message:"等待工作站", reviewable:false, plan:body};
  return current;
};
const view = FX.views.screen(main, "alpha");
await flush();
const section = main.querySelector(".screen-tuning");
assert.equal(section.hidden, false);
assert.match(text(section), /請核對 fast 與 slow 的關係/);
assert.match(text(section), /允許範圍 3 至 9 · 作者/);
const button = findText(section, "button", "確認並登記搜尋方案");
const use = (name) => section.querySelector('[aria-label="' + name + ' 的用途"]');
const values = (name) => section.querySelector('[aria-label="' + name + ' 的候選值"]');
assert.equal(use("exit_rule"), null);
assert.equal(values("slow").value, "20, 25, 30");
button.click();
assert.match(text(section), /請選擇 1 至 3 個核心參數/);
use("fast").value = "core"; use("fast").dispatchEvent(new Event("change"));
values("fast").value = "3，3";
button.click();
assert.match(text(section), /至少兩個互異的數值/);
assert.equal(posts.length, 0);
values("fast").value = "3, 15";
button.click();
assert.match(text(section), /範圍「3 至 9」內的整數/);
assert.equal(posts.length, 0);
values("fast").value = "3，5、9";
use("slow").value = "non_core_scan"; use("slow").dispatchEvent(new Event("change"));
values("slow").value = "20, 30";
section.querySelector("textarea").value = " fast < slow\n\n";
current = {...current, message:"複審候選範圍與參數關係"};
await advance(15000);
assert.equal(values("fast").value, "3，5、9");
button.click(); button.click();
assert.equal(posts.length, 1);
assert.deepEqual(JSON.parse(JSON.stringify(posts[0])), [path, {version:1, sheet_sha256:identity.sheet_sha256, code_sha256:identity.code_sha256,
  core:{fast:[3,5,9]}, non_core_scan:{slow:[20,30]}, constraints:["fast < slow"]}]);
pending.resolve();
await flush();
assert.equal(section.querySelector("fieldset"), null);
assert.match(text(section), /等待工作站/);
assert.match(text(section.querySelector("details")), /fast < slow/);
view.destroy();
''')


def test_conflicting_registration_reloads_the_current_version_before_further_edits():
    run_dom("common.js", "screen.js", code=SCREEN + r'''
current = {...current, plan:{core:{fast:[3,5,9]}, non_core_scan:{}, constraints:[]}};
FX.post = async (url, body) => {
  posts.push([url, body]);
  current = {...current, version:2, code_sha256:"c".repeat(64), state:"registered",
    reviewable:false, label:"新版已登記", message:"請查看新版搜尋方案"};
  throw Object.assign(new Error("凍結版本已更新"), {status:409});
};
const view = FX.views.screen(main, "alpha", new URLSearchParams("view=tuning"));
await flush();
findText(main, "button", "確認並登記搜尋方案").click();
await flush();
const section = main.querySelector(".screen-tuning");
assert.equal(posts.length, 1);
assert.match(text(section), /凍結 v2 · 新版已登記/);
assert.match(text(section), /凍結版本已更新/);
assert.equal(section.querySelector("fieldset"), null);
view.destroy();
''')


def test_unresolved_source_shows_the_frozen_evidence_without_a_registration_button():
    run_dom("common.js", "screen.js", code=SCREEN + r'''
current.parameters[0] = {...current.parameters[0], adjustable:false, range:"作者未載明", issue:"fast 的允許範圍不明"};
const view = FX.views.screen(main, "alpha");
await flush();
const section = main.querySelector(".screen-tuning");
assert.match(text(section), /fast 的允許範圍不明/); assert.match(text(section), /作者未載明/);
assert.equal(findText(section, "a", "查看凍結規則單").getAttribute("href"), "#/strategies/alpha");
assert.equal(section.querySelector("fieldset"), null);
assert.equal(posts.length, 0);
view.destroy();
''')


def test_strategy_exploration_links_to_screening_and_keeps_its_backtest_request():
    run_dom("common.js", "optimize.js", code=r'''
BrowserElement.prototype.reportValidity = () => true;
const api = "/api/optimize/alpha", posts = [];
const ordinary = {id:"aaaaaaaaaaaa", strategy:"alpha", status:"done", basis:"usd", mode:"auto", cases:[]};
const formal = {...ordinary, id:"bbbbbbbbbbbb", mode:"manual", basis:"screen"};
FX.get = async (url) => {
  if (url === api) return {strategy:"alpha", tf:"M15", symbol:"EURUSD", timeframes:["M15"],
    params:[{name:"fast",default:5,lo:3,hi:9,is_int:true}], start:"2015-01-01",end:"2021-01-01",
    workers:[], batches:[ordinary, formal]};
  if (url.startsWith(api + "/")) return ordinary;
  throw new Error("unexpected GET " + url);
};
FX.post = async (url, body) => { posts.push([url,body]); return ordinary; };
const panel = FX.optimizePanel("alpha", []);
main.appendChild(panel); await flush();
assert.match(text(panel), /探索性參數回測/);
assert.equal(findText(panel, "a", "策略篩選詳情").getAttribute("href"), "#/screen/alpha");
assert.match(text(panel.querySelector(".optimize-history")), /探索回測（美元）/);
assert.match(text(panel.querySelector(".optimize-history")), /篩選口徑回測（固定手數）/);
findText(panel, "button", "比較候選參數").click(); await flush();
assert.deepEqual(posts, [[api,{mode:"auto", start:"2015-01-01", end:"2021-01-01", worker:null}]]);
panel.destroy();
''')


def test_fixed_parameter_plan_says_it_runs_the_frozen_defaults():
    run_dom("common.js", "screen.js", code=SCREEN + r'''
current = {...current, state:"grid", label:"等待調優空位", message:"無可調參數，已登記以凍結預設值回測一次",
  reviewable:false, parameters:[], selected_params:null, plan:{core:{}, non_core_scan:{}, constraints:[]}};
location.hash = "#/screen/alpha?view=tuning";
FX.route();
await flush();
const section = main.querySelector(".screen-tuning");
assert.equal(section.hidden, false);
assert.match(text(section.querySelector("details")), /無可調參數，以凍結預設值回測/);
assert.doesNotMatch(text(section), /選定參數/);
current = {...current, state:"screen", label:"送篩中", message:"無可調參數，以凍結預設值回測合格", selected_params:{}};
await advance(15000);
assert.doesNotMatch(text(section), /選定參數/);
assert.equal(posts.length, 0);
''')
