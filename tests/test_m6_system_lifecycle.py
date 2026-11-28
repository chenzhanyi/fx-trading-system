from m6_dom import run_dom


def test_pull_pending_stays_locked_across_poll_until_terminal_snapshot():
    run_dom("common.js", "system.js", code=r'''
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
let pullState = "idle", reads = 0, posts = 0;
const request = deferred();
FX.get = async (path) => { reads++; return path === "/api/operations" ? {pull:{state:pullState}, batches:{batches:[]}} : {}; };
FX.post = () => { posts++; return request.promise; };
const dispose = FX.views.system(main);
await flush();
let button = findText(main, "button", "執行補齊"); assert.ok(button, main.textContent);
button.click(); await flush();
assert.equal(button.disabled, true);
assert.ok(findText(main, '[role="status"]', "已送出行情補齊要求，正在確認受理狀態。"));
pullState = "running"; await advance(20000);
assert.equal(posts, 1); assert.equal(reads, 2);
button = findText(main, "button", "補齊進行中"); assert.ok(button, main.textContent); assert.equal(button.disabled, true);
request.resolve({accepted:true, state:"running"}); await flush();
assert.ok(findText(main, '[role="status"]', "行情補齊已受理，正在執行。"));
pullState = "complete"; await advance(20000);
button = findText(main, "button", "執行補齊"); assert.ok(button); assert.equal(button.disabled, false);
assert.equal(posts, 1);
dispose();
''')


def test_batch_pause_retains_focus_across_operations_poll():
    run_dom("common.js", "system.js", code=r'''
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
let reads = 0, posts = 0;
const batch = {id:"batch-1", round:1, state:"running", version:"v1", available_actions:["pause"], counts:{completed:0,total:2}};
FX.get = async path => { if (path !== "/api/operations") return {}; reads++; return {batches:{batches:[batch]}}; };
FX.post = async () => { posts++; return {}; };
const dispose = FX.views.system(main);
await flush();
let button = findText(main, "button", "暫停"); assert.ok(button);
button.focus(); assert.equal(document.activeElement, button);
await advance(20000);
button = findText(main, "button", "暫停");
assert.equal(reads, 2); assert.ok(button); assert.equal(document.activeElement, button);
assert.equal(button.getAttribute("data-focus-key"), "system-batch:batch-1:pause");
assert.equal(posts, 0);
dispose();
''')


def test_recovery_rejection_keeps_target_enabled_and_reports_accessibly():
    run_dom("common.js", "system.js", code=r'''
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
FX.get = async path => path === "/api/operations" ? {recovery:{notice_needed:true, message:"待確認"}, batches:{batches:[]}} : {};
let posts = 0;
FX.post = async () => { posts++; throw Object.assign(new Error("服務暫時拒絕"), {status:503}); };
const dispose = FX.views.system(main);
await flush();
const button = findText(main, "button", "我已確認"); assert.ok(button);
button.click(); await flush();
assert.equal(posts, 1);
assert.equal(button.disabled, false);
assert.ok(findText(main, '[role="alert"]', "確認要求遭拒：服務暫時拒絕"));
const current = findText(main, "button", "我已確認");
assert.ok(current); assert.equal(current.disabled, false);
dispose();
''')


def test_operations_source_failure_retains_snapshot_time_and_explains_staleness():
    run_dom("common.js", "system.js", code=r'''
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
let reads = 0;
FX.get = async path => {
  if (path !== "/api/operations") return {};
  if (++reads === 1) return {pull:{state:"running"}, recovery:{notice_needed:true, recovered_at_utc:"2026-11-27T23:40:00Z"}, batches:{batches:[]}};
  throw new Error("snapshot offline");
};
const dispose = FX.views.system(main);
await flush();
assert.ok(findText(main, "button", "補齊進行中"));
const time = main.querySelector("[data-fx-time]"); assert.ok(time);
FX.tz = "utc"; document.dispatchEvent(new Event("fx-tz"));
assert.equal(time.textContent, FX.fmtTime(Number(time.getAttribute("data-fx-time")), time.getAttribute("data-fx-time-mode")));
await advance(20000);
assert.equal(reads, 2);
assert.ok(main.textContent.includes("受控作業讀取失敗"));
assert.ok(main.textContent.includes("以下為保留內容"));
assert.ok(main.textContent.includes("00:00"));
assert.ok(findText(main, "button", "補齊進行中"));
dispose();
''')


def test_connectivity_pending_control_and_result_survive_operations_redraw():
    run_dom("common.js", "system.js", code=r'''
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
const probe = deferred();
let reads = 0;
FX.get = async path => { reads++; return path === "/api/operations" ? {batches:{batches:[]}} : {}; };
FX.post = () => probe.promise;
const dispose = FX.views.system(main);
await flush();
let button = findText(main, "button", "測試全部連線"); assert.ok(button);
button.click(); await flush();
assert.equal(button.disabled, true);
assert.ok(findText(main, '[role="status"]', "連線測試進行中。"));
await advance(20000);
assert.equal(reads, 2);
button = findText(main, "button", "測試全部連線"); assert.ok(button); assert.equal(button.disabled, true);
probe.resolve({ok:true, checked_at:"2026-11-28T00:00:05Z", elapsed_ms:1000, results:[]}); await flush();
assert.equal(button.disabled, false);
assert.ok(main.textContent.includes("全部連得上"));
assert.ok(findText(main, '[role="status"]', "連線測試已完成：全部連得上。"));
dispose();
''')


def test_stale_idle_poll_does_not_clear_inflight_pull_or_reschedule_duplicate_polls():
    run_dom("common.js", "system.js", code=r'''
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
const staleRead = deferred(), post = deferred();
let reads = 0, posts = 0, state = "idle";
FX.get = async path => {
  if (path !== "/api/operations") return {};
  reads++;
  if (reads === 2) return staleRead.promise;
  return {pull:{state}, batches:{batches:[]}};
};
FX.post = () => { posts++; return post.promise; };
const dispose = FX.views.system(main);
await flush();
await advance(20000); // Poll 2 begins before the click and retains the old idle view.
let button = findText(main, "button", "執行補齊"); assert.ok(button, main.textContent);
button.click(); await flush();
staleRead.resolve({pull:{state:"idle"}, batches:{batches:[]}}); await flush();
button = findText(main, "button", "補齊進行中"); assert.ok(button); assert.equal(button.disabled, true);
state = "running"; post.resolve({accepted:true,state:"running"}); await flush();
assert.equal(posts, 1);
button = findText(main, "button", "補齊進行中"); assert.ok(button, main.textContent); assert.equal(button.disabled, true);
assert.equal([...timers.values()].filter(t => t.time > Date.now()).length, 1);
dispose();
''')


def test_pull_timeout_alert_remains_after_a_successful_poll():
    run_dom("common.js", "system.js", code=r'''
FX.setTitle = FX.load = () => {};
FX.mountProjection = () => () => {};
let reads = 0;
FX.get = async path => path === "/api/operations" ? (++reads, {pull:{state:"idle"},batches:{batches:[]}}) : {};
FX.post = async () => { throw Object.assign(new Error("request timed out"), {status:504}); };
const dispose = FX.views.system(main);
await flush();
findText(main, "button", "執行補齊").click(); await flush();
assert.ok(findText(main, '[role="alert"]', "行情補齊要求逾時：request timed out"));
await advance(20000);
assert.equal(reads, 3);
assert.ok(findText(main, '[role="alert"]', "行情補齊要求逾時：request timed out"));
dispose();
''')
