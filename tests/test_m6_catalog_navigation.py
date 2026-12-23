"""Read-only catalog snapshots, global pagination and foreground polling in the console."""

from m6_dom import run_dom


CONTROLLED = r'''
const reads = [];
FX.get = (path, { signal } = {}) => {
  const request = { path, signal, ...deferred() };
  reads.push(request);
  return request.promise;
};
const calls = (path) => reads.filter((read) => read.path === path);
const latest = (path) => calls(path).at(-1);
const visit = (hash) => { location.hash = hash; FX.route(); };
const visibility = (state) => {
  document.visibilityState = state;
  document.dispatchEvent(new Event("visibilitychange"));
};
const notice = () => main.querySelector(".list-read-status");
const pagePicker = () => main.querySelector(".table-pager select");
const goPage = (n) => {
  const picker = pagePicker();
  picker.focus();
  picker.value = String(n - 1);
  picker.dispatchEvent(new Event("change"));
};
const tableLinks = () => main.querySelectorAll("tbody a.strategy-table-link");
globalThis.history = { replaceState(_, __, hash) { location.hash = hash; } };
let posts = 0;
FX.post = async () => { posts++; throw new Error("unexpected command"); };
'''


STRATEGIES = r'''
const path = "/api/strategies", preview = path + "?view=preview";
const strategy = (i) => ({
  code: "s" + String(i).padStart(4, "0"), name: "策略 " + i,
  lifecycle: i % 2 ? "builtin" : "frozen", lifecycle_label: "策略",
  freeze: { status: "frozen", version: 1 }, screen: { state: "none" }, has_code: true,
});
const payload = (rows) => ({ strategies: rows, lifecycle: ["builtin", "frozen"].map((key) =>
  ({ key, label: key, n: rows.filter((r) => r.lifecycle === key).length })) });
'''


def test_focus_snapshot_stays_separate_from_diagnostic_history_and_does_not_request_lint():
    run_dom("common.js", "overview.js", "strategies.js", code=CONTROLLED + STRATEGIES + r'''
const pathFocus = path + "?view=focus";
const catalog = {strategies: [{...strategy(0), focus: {group:"screen", label:"待篩選", action:"查看篩選",
  href:"#/screen/s0000"}}, {...strategy(1), focus: {group:"other", label:"已淘汰"}}]};
visit("#/strategies");
assert.deepEqual(reads.map(r => r.path), [pathFocus]);
latest(pathFocus).resolve(catalog);
await flush();
assert.deepEqual(tableLinks().map(a => a.getAttribute("href")), ["#/strategies/s0000"]);
assert.equal(main.querySelectorAll("tbody tr")[0].querySelectorAll("td").length, 4);
visit("#/strategies?view=diagnostics");
assert.equal(tableLinks().length, 0);
latest(preview).resolve(payload([strategy(99)]));
await flush();
assert.equal(tableLinks()[0].getAttribute("href"), "#/strategies/s0099");
visit("#/strategies");
assert.equal(tableLinks()[0].getAttribute("href"), "#/strategies/s0000");
assert.equal(calls(pathFocus).length, 2);
assert.equal(calls(path).length, 0);
assert.equal(posts, 0);
''')


# 細項排序、分頁及格式檢查的原有行為由「查看完整進度與技術檢查」入口提供。
def test_strategy_revisit_preserves_global_sort_and_filter_and_discards_departed_reads():
    run_dom("common.js", "overview.js", "strategies.js", code=CONTROLLED + STRATEGIES + r'''
const rows = Array.from({ length: 1003 }, (_, i) => strategy(i));
visit("#/strategies?view=diagnostics");
assert.match(text(notice()), /讀取中/);
latest(preview).reject(new Error("初次離線"));
await flush();
assert.match(text(notice()), /更新失敗：初次離線/);
assert.doesNotMatch(text(notice()), /上次成功/);
notice().querySelector("button").click();
latest(preview).resolve(payload(rows));  // Older servers return a complete catalog here.
await flush();
assert.equal(calls(path).length, 0);
assert.equal(tableLinks().length, 50);
assert.equal(pagePicker().options.length, 21);
assert.equal(tableLinks()[0].getAttribute("href"), "#/strategies/s0000");
findText(main, "button.grid-sort", "策略").click();
assert.equal(tableLinks()[0].getAttribute("href"), "#/strategies/s1002");
main.querySelector('[data-filter-key="frozen"]').click();
assert.equal(location.hash, "#/strategies?lifecycle=frozen");
assert.equal(pagePicker().options.length, 11);
goPage(11);
assert.deepEqual(tableLinks().map((link) => link.getAttribute("href")), ["#/strategies/s0002", "#/strategies/s0000"]);

visit("#/strategies/s0002");
assert.ok(latest(path + "/s0002"));
assert.ok(main.querySelector(".loading"));
assert.equal(main.querySelector("form,button"), null, "detail actions wait for their own endpoint");
await advance(10000);
visit("#/strategies?lifecycle=frozen");
assert.equal(pagePicker().value, "10");
assert.equal(tableLinks().length, 2);
assert.match(text(notice()), /上次成功更新.*更新中/);
assert.ok(text(notice()).includes(FX.fmtTime(startTime / 1000, "sec")));
const retired = latest(path);
visit("#/strategies/s0002");
assert.ok(retired.signal.aborted);
visit("#/strategies?lifecycle=frozen");
assert.equal(calls(preview).length, 2);
assert.equal(calls(path).length, 2);
const link = tableLinks()[0];
link.focus();
const wrap = main.querySelector(".table-wrap");
wrap.scrollLeft = 93;
// Removing the first sorted strategy moves the focused row onto the preceding page.
latest(path).resolve(payload(rows.slice(0, -1).map((row) => ({ ...row, name: "新 " + row.code }))));
await flush();
assert.equal(document.activeElement.getAttribute("href"), "#/strategies/s0002");
assert.match(text(document.activeElement), /新 s0002/);
assert.equal(pagePicker().value, "9");
assert.equal(main.querySelector(".table-wrap").scrollLeft, 93);
assert.equal(main.querySelector('th[aria-sort]').getAttribute("aria-sort"), "descending");
retired.resolve(payload([]));
await flush();
assert.equal(tableLinks().length, 50);
assert.ok(text(notice()).includes(FX.fmtTime(Date.now() / 1000, "sec")));
visit("#/strategies?lifecycle=frozen");
assert.match(text(tableLinks().at(-1)), /新 s0002/);
latest(path).reject(new Error("暫時離線"));
await flush();
assert.match(text(notice()), /上次成功更新.*更新失敗：暫時離線/);
assert.equal(tableLinks().length, 50);
notice().querySelector("button").click();
latest(path).resolve(payload([]));
await flush();
assert.match(text(main), /還沒有策略/);
assert.equal(pagePicker(), null);
visit("#/strategies?view=diagnostics");
assert.match(text(main), /還沒有策略/);
assert.match(text(notice()), /更新中/);
assert.equal(posts, 0);
for (const commandPath of ["/api/gen", "/api/screen/jobs", "/api/strategies/s0002", "/api/runs?all=1"]) {
  assert.throws(() => FX.mountReadView(commandPath, notice(), () => {}));
}
''')


def test_partial_strategy_results_keep_filters_and_paging_and_defer_lint_order():
    run_dom("common.js", "overview.js", "strategies.js", code=CONTROLLED + STRATEGIES + r'''
const rows = Array.from({ length: 120 }, (_, i) => ({ ...strategy(i), lint: i === 1 ? null :
  { ok: i % 7 === 0, freezable: true, n_errors: i % 7 === 0 ? 0 : 1 } }));
const partial = { ...payload(rows.map((r, i) => i % 3 ? r : { ...r, lint: null, lint_pending: true })), lint_pending: true };
const lint = (code) => text(main.querySelector('tr[data-list-row="' + code + '"]').querySelectorAll("td")[4]);
visit("#/strategies?view=diagnostics");
assert.equal(calls(preview).length, 1);
assert.equal(calls(path).length, 0);
latest(preview).resolve(partial);
await flush();
assert.equal(calls(path).length, 1);
assert.equal(tableLinks().length, 50);
assert.equal(lint("s0000"), "待更新");
assert.equal(lint("s0001"), "—");   // No sheet is different from a pending check.
assert.equal(lint("s0002"), "1 錯");
assert.match(text(notice()), /清單預覽讀取於.*格式檢查更新中/);
assert.doesNotMatch(text(notice()), /上次成功更新/);
assert.equal(main.querySelector(".loading"), null);

findText(main, ".grid-sort", "格式檢查").click();
assert.equal(main.querySelector("th[aria-sort]"), null);
assert.equal(text(document.activeElement), "格式檢查（排序待更新）");
FX.setTz("utc");
assert.equal(text(document.activeElement), "格式檢查（排序待更新）");
assert.match(text(notice()), /UTC.*格式檢查更新中/);
assert.equal(calls(path).length, 1);
main.querySelector('[data-filter-key="frozen"]').click();
goPage(2);
await advance(5000);
latest(path).reject(new Error("後端忙碌"));
await flush();
assert.match(text(notice()), /清單預覽讀取於.*格式檢查更新失敗：後端忙碌/);
assert.ok(text(notice()).includes(FX.fmtTime(startTime / 1000, "sec")));
assert.equal(tableLinks().length, 10);
assert.equal(text(main.querySelector('button[data-filter-key="frozen"]')).includes("60"), true);
notice().querySelector("button").click();
assert.equal(calls(preview).length, 1);
assert.equal(calls(path).length, 2);
assert.match(text(notice()), /格式檢查更新中/);
main.querySelector('[data-focus-key="strategies:sort:lint"]').focus();
latest(path).resolve(payload(rows));
await flush();
const ordered = rows.filter((r) => r.lifecycle === "frozen").sort((a, b) => Number(b.lint.ok) - Number(a.lint.ok));
assert.equal(pagePicker().value, "1");
assert.deepEqual(tableLinks().map((a) => a.getAttribute("href")), ordered.slice(50).map((r) => "#/strategies/" + r.code));
assert.equal(main.querySelector("th[aria-sort]").getAttribute("aria-sort"), "ascending");
assert.equal(text(document.activeElement), "格式檢查");
assert.doesNotMatch(text(main), /清單預覽|排序待更新|格式檢查更新中/);
assert.ok(text(notice()).includes(FX.fmtTime(Date.now() / 1000, "sec")));
visit("#/strategies?lifecycle=frozen");
assert.equal(tableLinks().length, 10);
assert.match(text(notice()), /上次成功更新.*更新中/);
assert.equal(calls(preview).length, 1);
assert.equal(calls(path).length, 3);
assert.equal(posts, 0);
''')


def test_abandoned_strategy_preview_is_never_promoted_and_resume_fetches_full_results():
    run_dom("common.js", "overview.js", "strategies.js", code=CONTROLLED + STRATEGIES + r'''
const partial = { ...payload([{ ...strategy(1), lint_pending: true, lint: null }]), lint_pending: true };
visit("#/strategies?view=diagnostics");
latest(preview).resolve(partial);
await flush();
findText(main, ".grid-sort", "格式檢查").click();
const left = latest(path);
visit("#/strategies/s0001");
assert.ok(left.signal.aborted);
assert.equal(main.querySelector("form,button"), null);
visit("#/strategies?view=diagnostics");
assert.equal(calls(preview).length, 2);
assert.equal(tableLinks().length, 0);
left.resolve(payload([strategy(99)]));
await flush();
assert.equal(tableLinks().length, 0);
latest(preview).resolve(partial);
await flush();
assert.equal(main.querySelector("th[aria-sort]"), null);
assert.ok(findText(main, ".grid-sort", "格式檢查（排序待更新）"));
const background = latest(path);
visibility("hidden");
assert.ok(background.signal.aborted);
await advance(60000);
assert.equal(calls(path).length, 2);
visibility("visible");
assert.equal(calls(preview).length, 2);
assert.equal(calls(path).length, 3);
latest(path).resolve(partial);   // Even a malformed full response must not mark lint complete.
background.resolve(payload([strategy(88)]));
await flush();
assert.match(text(notice()), /清單預覽讀取於.*更新失敗/);
assert.equal(tableLinks()[0].getAttribute("href"), "#/strategies/s0001");
assert.match(text(main), /排序待更新/);
notice().querySelector("button").click();
latest(path).resolve(payload([]));
await flush();
assert.match(text(main), /還沒有策略/);
assert.doesNotMatch(text(notice()), /預覽|更新失敗/);
visit("#/strategies?view=diagnostics");
assert.match(text(main), /還沒有策略/);
assert.equal(calls(preview).length, 2);
assert.equal(posts, 0);
''')


def test_run_filters_use_recorded_identity_when_registry_resolves_a_different_strategy():
    run_dom("common.js", "list.js", code=CONTROLLED + r'''
visit("#/runs?strategy=retired");
latest("/api/runs").resolve({ runs: [
  { run_id: "old", strategy_key: "current", strategy_title: "新版", recorded_strategy_key: "retired", freeze: { status: "frozen", version: 1 } },
  { run_id: "new", strategy_key: "current", strategy_title: "新版", recorded_strategy_key: "current", freeze: { status: "frozen", version: 2 } }
] });
await flush();
assert.deepEqual(tableLinks().map((link) => link.getAttribute("href")), ["#/run/old"]);
assert.doesNotMatch(text(tableLinks()[0]), /新版/);
assert.equal(tableLinks()[0].getAttribute("aria-label"), "打開回測：retired，v1");
const strategy = main.querySelector('select[aria-label="策略"]');
strategy.value = "current";
strategy.dispatchEvent(new Event("change"));
assert.deepEqual(tableLinks().map((link) => link.getAttribute("href")), ["#/run/new"]);
assert.equal(tableLinks()[0].getAttribute("aria-label"), "打開回測：新版，current · v2");
''')


def test_run_selection_filters_and_focus_survive_meta_fresh_rows_and_removed_results():
    run_dom("common.js", "list.js", code=CONTROLLED + r'''
const path = "/api/runs";
const rows = Array.from({ length: 1001 }, (_, i) => ({
  run_id: "run-" + i, ran_at: startTime / 1000 + i, n_trades: i, symbol: i % 2 ? "EURUSD" : "AUDUSD",
  strategy_key: "a", strategy_title: "run " + i, timeframe: "M5",
}));
visit("#/runs");
latest("/api/jobs").resolve({ jobs: [] });
latest(path).resolve({ runs: rows });
await flush();
const symbol = main.querySelector('select[aria-label="品種"]');
symbol.focus();
symbol.value = "EURUSD";
symbol.dispatchEvent(new Event("change"));
assert.equal(location.hash, "#/runs?symbol=EURUSD");
findText(main, ".grid-sort", "筆數").click();
assert.equal(main.querySelector("th[aria-sort]").getAttribute("aria-sort"), "descending");
goPage(10);
assert.equal(tableLinks().length, 50);
assert.equal(text(tableLinks()[0]), "run 99");
const pick = (root, id) => {
  const input = root.querySelector('[data-focus-key="select:run-' + id + '"]');
  input.checked = true; input.focus(); input.dispatchEvent(new Event("change"));
};
pick(main, 99);
pick(main, 97);
const compare = main.querySelector(".runs-filters button");
assert.equal(compare.disabled, false);
latest("/api/meta").resolve({ strategies: [{ key: "a", params: {} }] });
await flush();
assert.equal(pagePicker().value, "9");
assert.equal(document.activeElement.getAttribute("data-focus-key"), "select:run-97");
assert.equal(document.activeElement.checked, true);
assert.equal(main.querySelector('select[aria-label="品種"]'), symbol);
visibility("hidden");
await advance(45000);
visibility("visible");
assert.equal(calls(path).length, 2);
assert.match(text(notice()), /上次成功更新.*更新中/);
latest(path).resolve({ runs: rows.filter((row) => row.run_id !== "run-99") });
await flush();
assert.equal(compare.disabled, true);
assert.equal(text(compare), "對比所選（1）");
assert.equal(pagePicker().value, "9");
assert.equal(tableLinks().length, 49);
assert.equal(document.activeElement.getAttribute("data-focus-key"), "select:run-97");

visit("#/runs?symbol=EURUSD");
assert.equal(tableLinks().length, 49);
const select = main.querySelector('select[aria-label="品種"]');
select.focus();
latest(path).resolve({ runs: rows.filter((row) => row.symbol === "AUDUSD") });
await flush();
assert.match(text(main), /沒有符合過濾條件的回測/);
assert.equal(select.value, "EURUSD");
assert.equal(document.activeElement, select);
select.value = "";
select.dispatchEvent(new Event("change"));
assert.equal(tableLinks().length, 50);
assert.equal(pagePicker().value, "0");
const other = FX.sortableTable([{ key: "n", label: "全部" }], rows.map((r) => ({ n: r.n_trades })));
assert.equal(other.querySelectorAll("tbody tr").length, 1001);
assert.equal(other.querySelector(".table-pager"), null);
assert.equal(posts, 0);
''')


def test_overview_status_and_projections_only_poll_in_foreground():
    run_dom("common.js", "overview.js", code=CONTROLLED + r'''
const summary = "/api/overview", panels = "/api/projection/overview", status = "/api/status";
FX.livePanel = () => FX.h("div");
const data = (stamp, name) => ({
  now: stamp, attention: [], roadmap: { stages: [] }, data: {}, segments: {}, gen: { enabled: false },
  strategies: { total: 0, lifecycle: ["passed", "eliminated", "frozen"].map((key) => ({ key, label: key, n: 0 })) },
  usage: { holdout: { count: 0 }, validation: { count: 0 } },
  recent: { runs: [{ run_id: "one", strategy_title: name }], screens: [], gen: [] },
});
const stamp = "2026-11-24T01:02:03Z";
visit("#/");
FX.refreshStatus(); FX.refreshStatus();
assert.equal(calls(status).length, 1);
latest(status).resolve({ gen: {} });
latest(summary).resolve(data(stamp, "上次結果"));
latest(panels).resolve({ panels: {} });
await flush();
assert.ok(text(notice()).includes(FX.fmtTime(stamp, "sec")));
FX.setTz("utc");
assert.equal(calls(summary).length, 1);
assert.equal(calls(panels).length, 1);
assert.match(text(notice()), /2026-11-24 01:02:03（UTC）/);
visit("#/");
assert.match(text(main), /上次結果/);
assert.match(text(notice()), /上次成功更新.*更新中/);
assert.equal(calls(summary).length, 2);
const oldOverview = latest(summary), oldPanel = latest(panels);
visibility("hidden");
assert.ok(oldOverview.signal.aborted && oldPanel.signal.aborted);
await advance(90000);
assert.equal(calls(status).length, 1);
assert.equal(calls(summary).length, 2);
assert.equal(calls(panels).length, 2);
visibility("visible");
assert.equal(calls(status).length, 2);
assert.equal(calls(summary).length, 3);
assert.equal(calls(panels).length, 3);
document.dispatchEvent(new Event("visibilitychange"));
assert.equal(calls(summary).length, 3);
const recent = main.querySelector('a[href="#/run/one"]');
recent.focus();
latest(summary).resolve(data("2026-11-28T00:01:30Z", "最新結果"));
latest(panels).reject(new Error("投影離線"));
await flush();
assert.equal(text(document.activeElement), "最新結果");
oldOverview.resolve(data(stamp, "不應出現"));
oldPanel.resolve({ panels: {} });
await flush();
assert.match(text(main), /最新結果/);
assert.doesNotMatch(text(main), /不應出現/);
assert.match(text(main), /作業狀態讀取失敗：投影離線/);
await advance(30000);
latest(summary).reject(new Error("總覽離線"));
await flush();
assert.match(text(notice()), /上次成功更新.*00:01:30.*更新失敗：總覽離線/);
assert.match(text(main), /最新結果/);
assert.equal(posts, 0);
''')


def test_generation_resume_requires_a_new_read_and_keeps_the_open_draft():
    run_dom("common.js", "gen.js", code=CONTROLLED + r'''
const path = "/api/gen";
const data = {
  settings: { provider: "codex", effort: "low", timeout_minutes: 10, upload_max_kb: 512 },
  queue: { paused: false, max_parallel: 1 }, symbols: ["EURUSD"],
  tasks: [{ code: "alpha", name: "Alpha", symbol: "EURUSD", state: "running", state_label: "進行中" }],
};
visit("#/gen");
latest(path).resolve(data);
await flush();
main.querySelector('button[data-tab="working"]').click();
const draft = main.querySelector("textarea");
main.querySelector("details.gen-import").open = true;
draft.value = "保留這份草稿"; draft.focus();
const check = main.querySelector('tbody input[type="checkbox"]');
check.checked = true; check.dispatchEvent(new Event("change"));
const start = findText(main, "button", "啟動／繼續所選");
await advance(3000);
const old = latest(path);
visibility("hidden");
await advance(90000);
assert.equal(calls(path).length, 2);
visibility("visible");
assert.equal(calls(path).length, 3);
assert.equal(start.parentNode.inert, true);
start.click();
assert.equal(posts, 0);
latest(path).reject(new Error("離線"));
old.resolve(data);
await flush();
assert.equal(start.parentNode.inert, true);
assert.match(text(main), /生成任務讀取失敗/);
assert.equal(document.activeElement, draft);
await advance(15000);
latest(path).resolve(data);
await flush();
assert.equal(start.parentNode.inert, false);
assert.equal(start.disabled, false);
assert.equal(check.checked, true);
assert.equal(draft.value, "保留這份草稿");
assert.equal(document.activeElement, draft);
assert.equal(posts, 0);
''')


def test_screen_resume_rechecks_eligibility_before_enabling_submit():
    run_dom("common.js", "screen.js", code=CONTROLLED + r'''
const path = "/api/screen/jobs";
const queue = (eligible) => ({
  strategies: [{ code: "alpha", version: 1, eligible, reasons: [] }], jobs: [], workers: [], summary: {},
});
visit("#/screen");
latest("/api/screen").resolve({ strategies: [{ code: "alpha", name: "Alpha", symbol: "EURUSD", timeframe: "M5",
  freeze: { status: "frozen", label: "已凍結", version: 1 }, version: 1, record_state: "none",
  gate_statuses: [], gate_results: {}, gates: [] }] });
latest(path).resolve(queue(true));
await flush();
const check = main.querySelector('[data-screen-code="alpha"]');
check.checked = true; check.dispatchEvent(new Event("change"));
const submit = findText(main, "button", "加入篩選隊列");
assert.equal(submit.disabled, false);
await advance(2500);
const old = latest(path);
visibility("hidden");
await advance(90000);
assert.equal(calls(path).length, 2);
visibility("visible");
assert.equal(calls(path).length, 3);
assert.equal(submit.disabled, true);
assert.equal(check.checked, true);
submit.click();
latest(path).reject(new Error("離線"));
old.resolve(queue(true));
await flush();
assert.match(text(main), /篩選任務讀取失敗/);
assert.equal(submit.disabled, true);
await advance(2500);
latest(path).resolve(queue(false));
await flush();
assert.match(text(main), /已取消勾選 alpha/);
assert.equal(submit.disabled, true);
assert.equal(posts, 0);
''')


def test_foreground_generation_read_failure_locks_actions_until_recovery():
    run_dom("common.js", "gen.js", code=CONTROLLED + r'''
const path = "/api/gen";
const data = {
  settings: { provider: "codex", effort: "low", timeout_minutes: 10, upload_max_kb: 512 },
  queue: { paused: false, max_parallel: 1 }, symbols: ["EURUSD"],
  tasks: [{ code: "alpha", name: "Alpha", symbol: "EURUSD", state: "running", state_label: "進行中" }],
};
visit("#/gen");
latest(path).resolve(data);
await flush();
main.querySelector('button[data-tab="working"]').click();
const check = main.querySelector('tbody input[type="checkbox"]');
check.checked = true; check.dispatchEvent(new Event("change"));
const start = findText(main, "button", "啟動／繼續所選");
main.querySelector("details.gen-import").open = true;
const draft = main.querySelector("textarea");
draft.value = "已加入的內容"; draft.dispatchEvent(new Event("input"));
findText(main, "button", "加入粘貼的文字").click();
draft.value = "正在編輯的新內容"; draft.focus();
const submitImport = findText(main, "button", "導入");
assert.equal(submitImport.disabled, false);
await advance(3000);
latest(path).reject(new Error("前景讀取失敗"));
await flush();
assert.match(text(main), /生成任務讀取失敗/);
assert.equal(start.parentNode.inert, true);
assert.equal(submitImport.parentNode.inert, true);
start.click(); submitImport.click();
await flush();
assert.equal(posts, 0);
assert.equal(check.checked, true);
assert.equal(draft.value, "正在編輯的新內容");
assert.equal(document.activeElement, draft);
await advance(15000);
latest(path).resolve(data);
await flush();
assert.equal(start.parentNode.inert, false);
assert.equal(submitImport.parentNode.inert, false);
assert.equal(submitImport.disabled, false);
assert.equal(check.checked, true);
assert.equal(draft.value, "正在編輯的新內容");
const sent = [];
FX.post = async (url, body) => { sent.push([url, body]); return {}; };
start.click(); await flush();
assert.deepEqual(sent, [["/api/gen/start", {codes: ["alpha"]}]]);
''')


def test_history_sync_requires_current_workers_and_keeps_valid_draft_choices():
    run_dom("common.js", "screen.js", code=CONTROLLED + r'''
const path = "/api/screen/jobs", cache = "/api/screen/cache";
const roster = (ids) => ({ strategies: [], jobs: [], summary: {},
  workers: ids.map((id) => ({ id, label: id, enabled: true })) });
const manifest = { jobs: [], symbols: [{ symbol: "EURUSD", files: 1, bytes: 10 }] };
visit("#/screen");
latest("/api/screen").resolve({ strategies: [], summary_time: null });
latest(cache).resolve(manifest);
latest(path).resolve(roster(["ws-a", "ws-b"]));
await flush();
const input = (value) => main.querySelector('input[value="' + value + '"]');
for (const id of ["ws-a", "ws-b", "EURUSD"]) {
  input(id).checked = true; input(id).dispatchEvent(new Event("change"));
}
const send = findText(main, "button", "預先同步歷史資料");
assert.equal(send.disabled, false);
visibility("hidden");
assert.equal(send.disabled, true);
await advance(10000);
latest(cache).resolve(manifest);
await flush();
visibility("visible");
send.dispatchEvent(new Event("click"));
assert.equal(send.disabled, true);
assert.equal(posts, 0, "a successful cache refresh alone cannot authorize a station");
assert.equal(input("ws-a").checked, true);
assert.equal(input("EURUSD").checked, true);
latest(path).resolve(roster(["ws-a", "ws-b"]));
await flush();
assert.equal(send.disabled, false);

await advance(2500);
latest(path).reject(new Error("工作站離線"));
await flush();
assert.equal(send.disabled, true);
assert.equal(input("ws-b").checked, true);
send.dispatchEvent(new Event("click"));
assert.equal(posts, 0);
await advance(2500);
latest(path).resolve(roster(["ws-b"]));
await flush();
assert.equal(input("ws-a"), null);
assert.equal(input("ws-b").checked, true);
assert.equal(input("EURUSD").checked, true);
assert.equal(send.disabled, false);

// A good station list still needs a successful cache/manifest read.
await advance(5000);
latest(cache).reject(new Error("同步品種離線"));
latest(path).resolve(roster(["ws-b"]));
await flush();
assert.equal(send.disabled, true);
send.dispatchEvent(new Event("click"));
assert.equal(posts, 0);
await advance(10000);
latest(cache).resolve(manifest);
latest(path).resolve(roster(["ws-b"]));
await flush();
const sent = [];
FX.post = async (url, body) => { sent.push([url, body]); return { jobs: [] }; };
send.click(); await flush();
assert.deepEqual(sent, [[cache, { workers: ["ws-b"], symbols: ["EURUSD"] }]]);
''')
