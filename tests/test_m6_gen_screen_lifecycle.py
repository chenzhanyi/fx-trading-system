"""Node-level regressions for generation and screen request lifecycle behavior."""
from __future__ import annotations

from m6_dom import run_dom


GEN_SETUP = r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const stamp = "2026-11-28T00:00:00Z";
const good = { settings: { provider: "codex", model: "model", effort: "low", timeout_minutes: 10,
  verify_timeout_minutes: 10, upload_max_kb: 512 }, queue: { paused: false, max_parallel: 1 }, symbols: ["EURUSD"],
  tasks: [{ code: "alpha", name: "Alpha strategy", symbol: "EURUSD", state: "running", state_label: "進行中",
    updated: stamp, current_phase: null }] };
let reads = 0, nextRead = null;
FX.get = (path) => {
  if (path !== "/api/gen") throw new Error("unexpected GET " + path);
  reads++;
  if (nextRead) { const result = nextRead; nextRead = null; return result.promise; }
  return Promise.resolve(good);
};
FX.post = async () => ({});
const view = FX.views.genList(main);
await flush();
'''


def test_gen_poll_keeps_search_selection_and_rows_and_marks_stale_data():
    run_dom("common.js", "gen.js", code=GEN_SETUP + r'''
const search = main.querySelector('input[type="search"]');
const row = main.querySelector("tbody tr");
assert.equal(row.hidden, true, "normal running jobs stay out of the attention list");
main.querySelector('button[data-tab="working"]').click();
assert.equal(row.hidden, false);
const check = row.querySelector('input[type="checkbox"]');
search.value = "alpha";
search.dispatchEvent(new Event("input"));
check.checked = true;
check.dispatchEvent(new Event("change", { bubbles: true }));
const details = main.querySelector("details.gen-import");
assert.ok(details);
details.open = true;
const paste = main.querySelector("textarea");
paste.value = "draft that must survive polling";
paste.focus();
const nodeBefore = row;
await advance(3000);
assert.equal(reads, 2);
assert.equal(main.querySelector('input[type="search"]'), search);
assert.equal(main.querySelector("tbody tr"), nodeBefore);
assert.equal(search.value, "alpha");
assert.equal(check.checked, true);
assert.equal(details.open, true);
assert.equal(paste.value, "draft that must survive polling");
assert.equal(document.activeElement, paste);
assert.ok(main.querySelector("[data-fx-time]"), "updated time is directly reformatable");

const pending = deferred();
nextRead = pending;
await advance(3000);
assert.equal(reads, 3);
pending.reject(new Error("offline"));
await flush();
const notice = main.querySelector('[role="status"]');
assert.ok(notice && text(notice).includes("生成任務讀取失敗"));
assert.ok(text(notice).includes("保留內容"));
assert.ok(text(notice).includes("最後成功載入"));
assert.equal(main.querySelector("tbody tr"), nodeBefore);
view.destroy();
''')


def test_gen_failure_before_first_read_does_not_claim_retained_data():
    run_dom("common.js", "gen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
FX.get = async () => { throw new Error("offline"); };
const main = document.getElementById("main");
FX.views.genList(main);
await flush();
assert.ok(text(main).includes("offline"));
assert.ok(!text(main).includes("保留內容"));
assert.ok(!text(main).includes("最後成功載入"));
''')


def test_screen_detail_retains_detail_and_job_timestamps_independently():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
let jobReads = 0;
FX.get = async (path) => {
  if (path === "/api/screen/alpha/job") {
    jobReads++;
    if (jobReads > 1) throw new Error("queue offline");
    return { eligible: false, state: "running", started: "2026-11-28T00:00:00Z",
      progress: "已處理 71 筆", reasons: [] };
  }
  if (path === "/api/screen/alpha") return { code: "alpha", name: "Alpha", symbol: "EURUSD", timeframe: "M5",
    freeze: { status: "frozen", label: "已凍結" }, record: null, record_state: "none" };
  if (path === "/api/screen/jobs") { const error = new Error("unavailable"); error.status = 404; throw error; }
  throw new Error("unexpected GET " + path);
};
FX.post = async () => ({});
const view = FX.views.screen(main, "alpha");
await flush();
assert.ok(text(main).includes("Alpha"));
assert.ok(text(main).includes("已處理 71 筆"), "initial successful task progress is displayed");
await advance(2500);
assert.ok(text(main).includes("篩選任務讀取失敗"));
assert.ok(text(main).includes("保留"));
assert.ok(text(main).includes("最後成功載入") || text(main).includes("2026-11-28"));
assert.ok(text(main).includes("Alpha"), "last successful strategy detail remains visible");
assert.ok(text(main).includes("已處理 71 筆"), "last successful task progress remains visible after task read failure");
assert.ok(main.querySelector(".screen-job-indicator"), "last successful running task state remains visible");
assert.equal(main.querySelector("[data-fx-time]").getAttribute("data-fx-time"),
  String(Date.parse("2026-11-28T00:00:00Z") / 1000), "retained notice uses the last successful observation time");
assert.ok(!findText(main, "button", "取消"), "stale task snapshot does not expose cancel controls");
view.destroy();
''')


def test_screen_first_job_read_failure_has_no_false_retained_notice():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
FX.get = async (path) => {
  if (path === "/api/screen/alpha/job") throw new Error("queue offline");
  if (path === "/api/screen/alpha") return { code: "alpha", name: "Alpha", symbol: "EURUSD", timeframe: "M5",
    freeze: { status: "frozen", label: "已凍結" }, record: null, record_state: "none" };
  if (path === "/api/screen/jobs") { const error = new Error("unavailable"); error.status = 404; throw error; }
  throw new Error("unexpected GET " + path);
};
const view = FX.views.screen(main, "alpha");
await flush();
assert.ok(text(main).includes("目前無可保留的內容"));
assert.ok(!text(main).includes("保留 —"));
view.destroy();
''')


def test_gen_destroy_ignores_in_flight_poll_result():
    run_dom("common.js", "gen.js", code=GEN_SETUP + r'''
const pending = deferred();
nextRead = pending;
await advance(15000);
assert.equal(reads, 2);
const before = text(main);
view.destroy();
pending.resolve({ ...good, tasks: [{ ...good.tasks[0], state_label: "過期回應" }] });
await flush();
assert.equal(text(main), before);
''')


def test_screen_detail_only_applies_latest_overlapping_job_read():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const older = deferred(), newer = deferred();
let jobReads = 0;
FX.get = async (path) => {
  if (path === "/api/screen/alpha/job") {
    jobReads++;
    if (jobReads === 1) throw new Error("initial offline");
    if (jobReads === 2) return older.promise;
    if (jobReads === 3) return newer.promise;
  }
  if (path === "/api/screen/alpha") return { code: "alpha", name: "Alpha", symbol: "EURUSD", timeframe: "M5",
    freeze: { status: "frozen", label: "已凍結" }, record: null, record_state: "none" };
  if (path === "/api/screen/jobs") { const error = new Error("unavailable"); error.status = 404; throw error; }
  throw new Error("unexpected GET " + path);
};
const view = FX.views.screen(main, "alpha");
await flush();
const retry = findText(main, "button", "重試讀取狀態");
assert.ok(retry);
retry.click();
await flush();
retry.click();
await flush();
newer.resolve({ eligible: false, state: "none", reasons: [] });
await flush();
older.resolve({ eligible: false, state: "queued", id: "stale", code: "alpha", version: 1, reasons: [] });
await flush();
assert.equal(jobReads, 3);
assert.ok(!text(main).includes("排隊中"), "older queued response must not overwrite the latest job state");
assert.ok(text(main).includes("Alpha"));
view.destroy();
''')


def test_screen_latest_list_read_respects_rapid_search_and_discards_older_response():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const oldList = deferred(), newList = deferred();
const row = (code, name, version) => ({ code, name, symbol: "EURUSD", timeframe: "M5",
  freeze: { status: "frozen", label: "已凍結", version }, version, record_state: "none",
  gate_statuses: [], gate_results: {}, stop_reason: "", gates: [] });
const baseRows = [row("alpha", "Alpha", 1), row("beta", "Beta", 1)];
let listReads = 0, queueReads = 0;
FX.get = async (path) => {
  if (path === "/api/screen") {
    listReads++;
    if (listReads === 1) return { strategies: baseRows, summary_time: null };
    if (listReads === 2) return oldList.promise;
    if (listReads === 3) return newList.promise;
  }
  if (path === "/api/screen/jobs") {
    queueReads++;
    const version = queueReads === 1 ? 1 : queueReads === 2 ? 2 : 3;
    return { strategies: ["alpha", "beta"].map((code) => ({ code, version: code === "alpha" ? version : 1,
      eligible: true, reasons: [] })), jobs: [], summary: {}, workers: [] };
  }
  if (path === "/api/screen/cache") return { symbols: [], jobs: [] };
  throw new Error("unexpected GET " + path);
};
const view = FX.views.screenList(main, new URLSearchParams());
await flush();
const search = main.querySelector('input[type="search"]');
search.value = "Alpha"; search.dispatchEvent(new Event("input"));
await advance(2500); // Queue version change starts list read #2.
assert.equal(listReads, 2);
search.value = "Beta"; search.dispatchEvent(new Event("input"));
await advance(2500); // A second queue change starts the latest list read #3.
assert.equal(listReads, 3);
newList.resolve({ strategies: [row("alpha", "Alpha", 3), row("beta", "Beta", 3)], summary_time: null });
await flush();
assert.equal(search.value, "Beta");
assert.ok(text(main).includes("beta"));
oldList.resolve({ strategies: [row("alpha", "Alpha stale", 2)], summary_time: null });
await flush();
search.value = ""; search.dispatchEvent(new Event("input"));
assert.ok(text(main).includes("beta"));
assert.ok(!text(main).includes("Alpha stale"), "late earlier list response must not replace the newest list");
view.destroy();
''')


def test_screen_cache_poll_after_submit_supersedes_older_snapshot():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const oldCache = deferred(), newCache = deferred();
const cached = { symbols: [{ symbol: "EURUSD", files: 2, bytes: 120 }], jobs: [] };
const syncJob = { id: "sync-new", worker: "ws-a", state: "syncing", symbols: ["EURUSD"], files_total: 0,
  bytes_total: 0, bytes_completed: 0, cache_hits: 0, bytes_uploaded: 0, files_completed: 0 };
let cacheReads = 0, posted = false;
FX.get = async (path) => {
  if (path === "/api/screen/cache") {
    cacheReads++;
    if (cacheReads === 1) return cached;
    if (cacheReads === 2) return oldCache.promise;
    if (cacheReads === 3) return newCache.promise;
    if (cacheReads === 4) throw new Error("cache offline");
  }
  if (path === "/api/screen/jobs") return { strategies: [], jobs: [], summary: {}, workers: [{ id: "ws-a", label: "工作站 A", enabled: true }] };
  if (path === "/api/screen") return { strategies: [], summary_time: null };
  throw new Error("unexpected GET " + path);
};
FX.post = async () => { posted = true; return { jobs: [syncJob] }; };
const view = FX.views.screenList(main, new URLSearchParams());
await flush();
const station = main.querySelector('input[value="ws-a"]');
const symbol = main.querySelector('input[value="EURUSD"]');
station.checked = true;
station.dispatchEvent(new Event("change", { bubbles: true }));
symbol.checked = true;
symbol.dispatchEvent(new Event("change", { bubbles: true }));
await advance(10000); // An older cache snapshot is now in flight.
assert.equal(cacheReads, 2);
const send = findText(main, "button", "預先同步歷史資料");
assert.equal(send.disabled, false, text(main));
send.click();
await flush();
assert.ok(posted);
assert.equal(cacheReads, 3);
newCache.resolve({ ...cached, jobs: [syncJob] });
await flush();
oldCache.resolve(cached);
await flush();
assert.ok(text(main).includes("syncing") || text(main).includes("同步中"));
await advance(2500);
assert.ok(cacheReads >= 4);
assert.ok(text(main).includes("最後成功載入"), "cache failure reports the successful snapshot time");
view.destroy();
''')


def test_screen_job_error_details_and_focus_survive_poll():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
let queueReads = 0;
const task = (ending) => ({ id: "job-1", code: "bad", version: 1, state: "error",
  message: "detailed error " + "x".repeat(170) + ending, finished: "2026-11-28T00:00:00Z" });
FX.get = async (path) => {
  if (path === "/api/screen/jobs") {
    queueReads++;
    if (queueReads > 2) { const error = new Error("queue offline"); error.status = 404; throw error; }
    return { strategies: [], jobs: [task(String(queueReads))], summary: { error: 1 }, workers: [] };
  }
  if (path === "/api/screen") return { strategies: [], summary_time: null };
  if (path === "/api/screen/cache") { const error = new Error("unavailable"); error.status = 404; throw error; }
  throw new Error("unexpected GET " + path);
};
const view = FX.views.screenList(main, new URLSearchParams());
await flush();
const detail = main.querySelector('li[data-job="job-1"] details[data-refresh-key]');
const link = main.querySelector('a[data-screen-task="job-1"]');
assert.ok(detail && link);
detail.open = true;
link.focus();
await advance(2500);
const refreshed = main.querySelector('li[data-job="job-1"] details[data-refresh-key]');
assert.equal(refreshed, detail, "stable details node is retained by job ID");
assert.equal(refreshed.open, true);
assert.equal(document.activeElement.dataset.screenTask, "job-1");
await advance(2500);
assert.equal(main.querySelector('li[data-job="job-1"] details[data-refresh-key]'), detail);
assert.equal(detail.open, true);
assert.ok(text(main).includes("篩選任務讀取失敗"));
assert.ok(text(main).includes("保留內容"));
assert.ok(text(main).includes("最後成功載入"));
view.destroy();
''')


def test_screen_history_is_folded_and_recovery_buttons_send_the_visible_version_only():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
FX.refreshStatus = () => {};
const retry = { code: "timeout", version: 1, eligible: true, recovery: { kind: "retry", job_id: "b001", worker: "local" } };
const newer = { code: "remade", version: 2, eligible: true, recovery: { kind: "new_version", from_version: 1, worker: "auto" } };
const strategies = [retry, newer, { code: "legacy", version: 1, state: "error", eligible: true },
  { code: "fixed", version: 1, record_state: "current", record_version: 1, eligible: false }];
const job = (id, code, state) => ({ id, code, state, version: 1, message: "診斷 " + id });
const jobs = [job("b001", "timeout", "error"), job("c001", "remade", "error"),
  job("d001", "legacy", "error"), job("d002", "legacy", "error"),
  job("e002", "fixed", "done"), job("e001", "fixed", "error")];
jobs[2].message = "拒絕篩選 legacy：凍結版本沒有兩輪制家族、分類與來源證據，拒絕 v2 送篩";
const posts = [], pending = deferred();
FX.get = async (path) => {
  if (path === "/api/screen/jobs") return { jobs, strategies, summary: {}, workers: [] };
  if (path === "/api/screen") return { strategies: [] };
  if (path === "/api/screen/cache") return { jobs: [], symbols: [] };
  throw new Error("unexpected GET " + path);
};
FX.post = async (path, body) => {
  posts.push([path, body]);
  if (body.retry_of) { await pending.promise; retry.recovery = null; }
  else newer.recovery = null;
  return { state: "queued" };
};
const view = FX.views.screenList(main, new URLSearchParams("view=tasks"));
await flush();
const history = main.querySelector(".screen-task-history");
assert.ok(history && !history.open);
assert.equal(history.querySelectorAll("details.screen-attempt-group").length, 4);
assert.ok(text(history).includes("舊版缺少兩輪制資料（2 筆）"));
assert.ok(text(history).includes("已恢復（2 筆）"));
assert.equal(main.querySelectorAll("button[data-screen-recovery]").length, 2);
const sameVersion = findText(main, "button", "重試篩選 v1");
sameVersion.click();
sameVersion.click();
assert.equal(sameVersion.disabled, true);
assert.deepEqual(posts, [["/api/screen/timeout/job", { version: 1, worker: "local", retry_of: "b001" }]]);
pending.resolve(); await flush();
findText(main, "button", "送篩新版 v2").click(); await flush();
assert.deepEqual(posts[1], ["/api/screen/remade/job", { version: 2, worker: "auto" }]);
assert.equal(main.querySelectorAll("button[data-screen-recovery]").length, 0);
view.destroy();
''')


def test_auto_screen_switch_confirms_server_preference_across_polls_and_reverts_failed_write():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
let auto = { enabled: false, state: "disabled" }, fail = false;
const pending = deferred(), posts = [];
FX.get = async (path) => {
  if (path === "/api/screen/jobs") return { jobs: [], summary: {}, workers: [], strategies: [], auto_dispatch: auto };
  if (path === "/api/screen") return { strategies: [] };
  if (path === "/api/screen/cache") return { jobs: [], symbols: [] };
  throw new Error("unexpected GET " + path);
};
FX.post = async (path, body) => {
  posts.push([path, body]);
  if (fail) throw new Error("無法儲存");
  await pending.promise;
  return auto = { enabled: body.enabled, state: "maintenance" };
};
const view = FX.views.screenList(main, new URLSearchParams("view=tasks"));
await flush();
const control = main.querySelector('input[role="switch"]');
assert.ok(!control.checked && !control.disabled);
control.checked = true; control.dispatchEvent(new Event("change"));
assert.ok(control.disabled);
await advance(2500);
assert.ok(control.checked && control.disabled);
pending.resolve(); await flush();
assert.ok(control.checked && !control.disabled);
assert.ok(text(main).includes("維護排空中"));
fail = true;
control.checked = false; control.dispatchEvent(new Event("change")); await flush();
assert.ok(control.checked && !control.disabled);
assert.ok(text(main).includes("自動派單設定未能確認"));
assert.deepEqual(posts, [["/api/screen/auto-dispatch", { enabled: true }], ["/api/screen/auto-dispatch", { enabled: false }]]);
view.destroy();
''')


def test_screen_sync_poll_prunes_removed_choices_before_submission():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
let cacheReads = 0, workerReads = 0, posted = null;
FX.get = async (path) => {
  if (path === "/api/screen/cache") {
    cacheReads++;
    const symbols = cacheReads === 1
      ? [{ symbol: "EURUSD", files: 3, bytes: 300 }, { symbol: "GBPUSD", files: 2, bytes: 200 }]
      : [{ symbol: "GBPUSD", files: 2, bytes: 200 }];
    return { symbols, jobs: [] };
  }
  if (path === "/api/screen/jobs") {
    workerReads++;
    const workers = workerReads === 1 ? ["ws-a", "ws-b"] : ["ws-b"];
    return { strategies: [], jobs: [], summary: {}, workers: workers.map((id) => ({ id, label: id, enabled: true })) };
  }
  if (path === "/api/screen") return { strategies: [], summary_time: null };
  throw new Error("unexpected GET " + path);
};
FX.post = async (_path, request) => { posted = request; return { jobs: [] }; };
const view = FX.views.screenList(main, new URLSearchParams());
await flush();
const pick = (value) => main.querySelector(`input[value="${value}"]`);
for (const value of ["ws-a", "ws-b", "EURUSD"]) {
  const input = pick(value); input.checked = true; input.dispatchEvent(new Event("change", { bubbles: true }));
}
await advance(10000);
assert.ok(cacheReads >= 2);
assert.ok(workerReads >= 2);
assert.equal(pick("EURUSD"), null);
assert.equal(pick("ws-a"), null);
assert.equal(pick("ws-b").checked, true, "valid station selection remains selected");
assert.ok(text(main).includes("請勾選工作站及要同步的品種。"));
const send = findText(main, "button", "預先同步歷史資料");
assert.equal(send.disabled, true, "removed selected symbol leaves no eligible POST");
pick("GBPUSD").checked = true; pick("GBPUSD").dispatchEvent(new Event("change", { bubbles: true }));
assert.equal(send.disabled, false);
send.click(); await flush();
assert.deepEqual(posted, { workers: ["ws-b"], symbols: ["GBPUSD"] });
view.destroy();
''')


def test_screen_sync_error_details_and_summary_focus_survive_progress_poll():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
let cacheReads = 0;
const failed = (ending) => ({ id: "failed-task", worker: "ws-a", state: "error", symbols: ["EURUSD"],
  message: "detailed sync failure " + "x".repeat(170) + ending });
const active = (bytes) => ({ id: "active-task", worker: "ws-b", state: "syncing", symbols: ["GBPUSD"],
  files_total: 2, files_completed: 1, bytes_total: 200, bytes_completed: bytes, cache_hits: 0, bytes_uploaded: 100 });
FX.get = async (path) => {
  if (path === "/api/screen/cache") {
    cacheReads++;
    return { symbols: [], jobs: [failed(String(cacheReads)), active(cacheReads * 50)] };
  }
  if (path === "/api/screen/jobs") return { strategies: [], jobs: [], summary: {}, workers: [] };
  if (path === "/api/screen") return { strategies: [], summary_time: null };
  throw new Error("unexpected GET " + path);
};
const view = FX.views.screenList(main, new URLSearchParams());
await flush();
const details = main.querySelector('.screen-cache-jobs details[data-refresh-key="screen-sync-failed-task-error"]');
const summary = details?.querySelector("summary");
assert.ok(details && summary);
details.open = true;
summary.focus();
await advance(2500);
const refreshed = main.querySelector('.screen-cache-jobs details[data-refresh-key="screen-sync-failed-task-error"]');
assert.equal(refreshed.open, true);
assert.equal(document.activeElement.dataset.focusKey, "screen-sync-failed-task-summary");
refreshed.open = false;
summary.focus();
await advance(2500);
assert.equal(main.querySelector('.screen-cache-jobs details[data-refresh-key="screen-sync-failed-task-error"]').open, false);
assert.equal(document.activeElement.dataset.focusKey, "screen-sync-failed-task-summary");
const history = main.querySelector('.screen-cache-jobs details[data-refresh-key="screen-sync-history-ws-a"]');
const historySummary = history?.querySelector("summary");
assert.ok(history && historySummary);
history.open = true; historySummary.focus();
await advance(2500);
const refreshedHistory = main.querySelector('.screen-cache-jobs details[data-refresh-key="screen-sync-history-ws-a"]');
assert.equal(refreshedHistory, history, "station history node is retained by worker ID");
assert.equal(refreshedHistory.open, true);
assert.equal(document.activeElement.dataset.focusKey, "screen-sync-history-ws-a-summary");
view.destroy();
''')


def test_screen_sync_station_cards_merge_history_by_worker_across_poll_and_reopen():
    """Station progress is one visible card per worker, independent of task history."""
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const workers = [
  { id: "ws-a", label: "同名工作站", enabled: true },
  { id: "ws-b", label: "同名工作站", enabled: true },
  ...Array.from({ length: 7 }, (_, i) => ({ id: `ws-extra-${i}`, label: `額外 ${i}`, enabled: true })),
  { id: "ws-wait", label: "尚未同步站", enabled: true },
];
const manifest = ["EURUSD", "GBPUSD"].map((symbol) => ({ symbol, files: 1, bytes: 100, revision: "r4" }));
const partialFail = { id: "a-partial", worker: "ws-a", state: "error", symbols: ["EURUSD"],
  message: "EURUSD 失敗", updated: "2026-12-03T03:00:00Z" };
const twoSymbolsSuccess = { id: "a-success", worker: "ws-a", state: "done", symbols: ["EURUSD", "GBPUSD"],
  verified_revisions: { EURUSD: "r4", GBPUSD: "r4" }, updated: "2026-12-03T02:00:00Z" };
const oldFailure = { id: "b-old", worker: "ws-b", state: "error", symbols: ["GBPUSD"], message: "舊失敗",
  updated: "2026-12-03T01:00:00Z" };
const newSuccess = { id: "b-new", worker: "ws-b", state: "done", symbols: ["EURUSD", "GBPUSD"],
  verified_revisions: { EURUSD: "r4", GBPUSD: "r4" }, updated: "2026-12-03T02:00:00Z" };
const recentEurOnly = Array.from({ length: 6 }, (_, i) => ({ id: `b-eur-${i}`, worker: "ws-b", state: "done",
  symbols: ["EURUSD"], verified_revisions: { EURUSD: "r4" }, updated: `2026-12-03T02:0${6 - i}:00Z` }));
const manyJobs = Array.from({ length: 7 }, (_, i) => ({ id: `extra-${i}`, worker: `ws-extra-${i}`,
  state: i === 6 ? "syncing" : "done", symbols: ["EURUSD"],
  ...(i === 0 || i === 6 ? {} : { verified_revisions: { EURUSD: "r4" } }) }));
let cacheReads = 0, postBody = null;
const snapshot = { symbols: manifest, jobs: [...recentEurOnly, newSuccess, oldFailure,
  partialFail, twoSymbolsSuccess, ...manyJobs] };
FX.get = async (path) => {
  if (path === "/api/screen/cache") { cacheReads++; return snapshot; }
  if (path === "/api/screen/jobs") return { strategies: [], jobs: [], summary: {}, workers };
  if (path === "/api/screen") return { strategies: [], summary_time: null };
  throw new Error("unexpected GET " + path);
};
let submitted = 0;
FX.post = async (_path, body) => {
  postBody = body; submitted++;
  if (submitted === 1) {
    const added = { id: "a-repeat", worker: "ws-a", state: "done", symbols: ["EURUSD"],
      verified_revisions: { EURUSD: "r4" }, updated: "2026-12-03T05:00:00Z" };
    snapshot.jobs.unshift(added);
    return { jobs: [added] };
  }
  const added = { id: "a-repeat-2", worker: "ws-a", state: "done", symbols: ["EURUSD", "GBPUSD"],
    verified_revisions: { EURUSD: "r4", GBPUSD: "r4" }, updated: "2026-12-03T06:00:00Z" };
  snapshot.jobs.unshift(added);
  return { jobs: [added] };
};

const cards = () => main.querySelectorAll(".screen-cache-jobs [data-worker]");
const stationCard = (id) => main.querySelector(`.screen-cache-jobs [data-worker="${id}"]`);
const symbolRow = (card, symbol) => Array.from(card.querySelectorAll(".screen-cache-symbol"))
  .find((row) => text(row).startsWith(symbol));
const headStatus = (card) => text(card.querySelector(".screen-cache-card-head .badge"));
const view = FX.views.screenList(main, new URLSearchParams());
await flush();
assert.equal(cards().length, 10, "each station ID, including same-label stations, has one card; unselected stations remain visible: " + text(main));
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-a"]').length, 1);
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-b"]').length, 1);
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-wait"]').length, 1);
assert.ok(text(main).includes("已完成") && text(main).includes("失敗") && text(main).includes("同步中"));
assert.ok(text(main).includes("EURUSD") && text(main).includes("GBPUSD"));
for (const id of ["ws-a", "ws-b"]) {
  const choice = main.querySelector(`input[value="${id}"]`);
  assert.equal(choice.value, id, "selection still submits the stable worker ID");
  assert.equal(text(choice.parentElement), `同名工作站（${id}）`, "duplicate station choices are distinguishable");
  assert.equal(text(stationCard(id).querySelector(".screen-cache-card-head strong")), `同名工作站（${id}）`,
    "duplicate station cards are distinguishable");
}
assert.equal(text(stationCard("ws-wait").querySelector(".screen-cache-card-head strong")), "尚未同步站",
  "unique station labels remain concise");
const aCard = stationCard("ws-a");
assert.ok(text(aCard).includes("EURUSD") && text(aCard).includes("GBPUSD"));
assert.ok(text(symbolRow(aCard, "EURUSD")).includes("同步失敗"));
assert.ok(text(symbolRow(aCard, "GBPUSD")).includes("上次核對一致"),
  "the successful GBPUSD verification remains green when EURUSD retry fails");
const bCard = stationCard("ws-b");
assert.ok(text(symbolRow(bCard, "GBPUSD")).includes("上次核對一致") && headStatus(bCard) === "已核對一致",
  "new success supersedes the older same-symbol failure and keeps the station green");
assert.equal(symbolRow(bCard, "GBPUSD").querySelector("[data-fx-time]").getAttribute("data-fx-time"),
  String(Date.parse("2026-12-03T02:00:00Z") / 1000),
  "GBPUSD retains its verification time even when six newer single-symbol jobs precede it");
assert.ok(text(symbolRow(main.querySelector('.screen-cache-jobs [data-worker="ws-extra-0"]'), "EURUSD")).includes("待重新核對"),
  "a legacy successful record without verified_revisions does not report green");

// The actual controls still select a station and symbol and submit those IDs.
for (const value of ["ws-a", "EURUSD"]) {
  const input = main.querySelector(`input[value="${value}"]`);
  assert.ok(input, `choice ${value} is rendered`);
  input.checked = true; input.dispatchEvent(new Event("change", { bubbles: true }));
}
findText(main, "button", "預先同步歷史資料").click();
await flush();
assert.deepEqual(postBody, { workers: ["ws-a"], symbols: ["EURUSD"] });
assert.equal(cards().length, 10, "posting a new task updates the existing station card");
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-a"]').length, 1);
assert.equal(stationCard("ws-a"), aCard, "POST updates the existing station card node");
assert.equal(stationCard("ws-b"), bCard, "unmodified station card retains its node across POST");

// Submit again to the same station; the returned job joins its existing card.
const stationPick = main.querySelector('input[value="ws-a"]');
const symbolPick = main.querySelector('input[value="GBPUSD"]');
stationPick.checked = true; stationPick.dispatchEvent(new Event("change", { bubbles: true }));
symbolPick.checked = true; symbolPick.dispatchEvent(new Event("change", { bubbles: true }));
findText(main, "button", "預先同步歷史資料").click(); await flush();
assert.deepEqual(postBody, { workers: ["ws-a"], symbols: ["EURUSD", "GBPUSD"] });
assert.equal(cards().length, 10);
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-a"]').length, 1);
assert.equal(stationCard("ws-a"), aCard, "a repeated POST reuses the same station card node");
assert.equal(stationCard("ws-b"), bCard);
assert.equal(headStatus(stationCard("ws-a")), "已核對一致", "latest success makes the station green despite old failure in history");
assert.ok(text(symbolRow(stationCard("ws-a"), "EURUSD")).includes("上次核對一致"));
assert.ok(text(symbolRow(stationCard("ws-a"), "GBPUSD")).includes("上次核對一致"));
assert.ok(text(stationCard("ws-a")).includes("EURUSD 失敗"), "old failure remains available in station history");

await advance(2500);
assert.equal(cards().length, 10, "polling keeps one card per station");
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-a"]').length, 1);
assert.equal(stationCard("ws-a"), aCard, "polling preserves the station card node");
assert.equal(stationCard("ws-b"), bCard, "polling preserves the other station card node");
// A successful record without revision evidence cannot imply current consistency.
manifest[0].revision = "r5";
await advance(2500);
assert.ok(text(symbolRow(stationCard("ws-a"), "EURUSD")).includes("本機資料已變更／待核對"),
  "a newer local revision invalidates the prior successful verification");
assert.notEqual(headStatus(stationCard("ws-a")), "已核對一致",
  "one still-green symbol cannot make the whole station green after a local revision changes");
manifest[0].revision = "r4";
await advance(2500);
assert.ok(text(symbolRow(stationCard("ws-a"), "EURUSD")).includes("上次核對一致"),
  "EURUSD is green again before checking the missing GBPUSD source");
manifest[1].files = 0;
await advance(2500);
assert.ok(text(symbolRow(stationCard("ws-a"), "GBPUSD")).includes("本機無來源檔"),
  "a configured symbol without local source files remains visible as missing");
assert.notEqual(headStatus(stationCard("ws-a")), "已核對一致", "another green symbol cannot hide a missing local source");
view.destroy();

// A fresh page load folds the same historical task records to the same cards.
main.replaceChildren();
const reopened = FX.views.screenList(main, new URLSearchParams());
await flush();
assert.equal(cards().length, 10);
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-a"]').length, 1);
assert.equal(main.querySelectorAll('.screen-cache-jobs [data-worker="ws-b"]').length, 1);
reopened.destroy();
''')
