"""Workstation activity as shown on the core, screen and shadow pages."""
from m6_dom import run_dom


def test_screen_station_links_and_available_slots_follow_the_queue():
    run_dom("common.js", "screen.js", code=r'''
FX.setTitle = () => {};
FX.mountProjection = () => () => {};
const office = { id: "office", label: "辦公室", state: "busy", occupancy: "screen",
  active_screens: 2, screen_slots: 2, free_slots: 0, available: false };
const home = { id: "home", label: "家裡", state: "ready", occupancy: "screen",
  active_screens: 1, screen_slots: 2, free_slots: 1, available: true };
const old = { id: "old", label: "舊站", state: "busy", occupancy: "screen" };
const outdated = { id: "outdated", label: "待更新工作站", state: "incompatible" };
const job = (code, worker) => ({ id: code, code, version: 1, state: "running", worker });
const jobs = [job("alpha", "office"), job("beta", "office"), job("gamma", "home"), job("delta", "old")];
FX.get = async (path) => {
  if (path === "/api/screen/jobs") return { jobs, strategies: [], summary: {}, workers: [office, home, old, outdated] };
  if (path === "/api/screen/cache") return { jobs: [], symbols: [] };
  if (path === "/api/screen") return { strategies: [] };
  throw new Error("Unexpected GET " + path);
};
const view = FX.views.screenList(main, new URLSearchParams("view=tasks"));
await flush();
const card = (label) => findText(main.querySelector(".screen-worker-slots"), "strong", label).closest("li");
const links = (label) => card(label).querySelectorAll("a").map((a) => a.getAttribute("href"));
assert.deepEqual(links("辦公室"), ["#/screen/alpha", "#/screen/beta"]);
assert.match(text(card("辦公室")), /篩選 2\/2 · 可再接 0 項/);
assert.match(text(card("家裡")), /篩選 1\/2 · 可再接 1 項/);
assert.deepEqual(links("舊站"), ["#/screen/delta"]);
assert.doesNotMatch(text(card("舊站")), /可再接|undefined/);
assert.ok(findText(card("待更新工作站"), "button", "遠程更新"));
jobs[0].state = "done";
office.active_screens = 1;
office.blocked = { reason: "memory", live_free_mib: 2662, free_floor_mib: 1536, cost_mib: 1024 };
await advance(2500);
assert.deepEqual(links("辦公室"), ["#/screen/beta"]);
assert.match(text(card("辦公室")), /篩選 1\/2 · 可再接 0 項/);
assert.match(text(card("辦公室")), /新篩選需等待記憶體餘量（可用實體記憶體 2.6 GiB，每項預估 1.0 GiB）/);
office.admission = { ok: false, reason: "commit_low" };
office.admission_text = "可提交 2.0 GiB，需要 4.0 GiB";
await advance(2500);
assert.match(text(card("辦公室")), /可提交 2.0 GiB，需要 4.0 GiB/);
assert.doesNotMatch(text(card("辦公室")), /新篩選需等待記憶體餘量/);
view.destroy();
''')


def test_core_and_shadow_cards_distinguish_screen_slots_from_optimization():
    run_dom("common.js", "core.js", "shadow.js", code=r'''
FX.setTitle = () => {};
const createElement = document.createElement;
document.createElement = (tag) => {
  const el = createElement(tag);
  el.style.setProperty = (name, value) => { el.style[name] = value; };
  return el;
};
BrowserElement.prototype.getBoundingClientRect = () => ({ width: 320, height: 320 });
BrowserElement.prototype.getContext = () => ({ setTransform() {} });
const pool = [
  { id: "windows-office", shadow: 1, burst: "screen", burst_count: 2, burst_mib: 2048, screen_slots: 2 },
  { id: "windows-mt4", shadow: 0, burst: "optimize", burst_count: 1, burst_mib: 1024, screen_slots: 2,
    total_mib: 8109, live_free_mib: 2494, free_floor_mib: 1536, screen_free_floor_mib: 384 },
  { id: "old", shadow: 0, burst: "screen", burst_mib: 1024 },
];
const workers = pool.map((p) => ({ id: p.id, state: "ready", enabled: true }));
workers[1].state = "offline";
workers[2].state = "incompatible";
Object.assign(workers[0], { resource_profile: "limited", resource_limits: { cpu_percent: 50, memory_mib: 8192 } });
FX.get = async (path) => {
  if (path === "/api/shadow/workers") return { pool, workers };
  if (path === "/api/shadow") return [];
  if (path === "/api/shadow/_auto") return null;
  if (path === "/api/projection/shadow" || path === "/api/operations") return {};
  throw new Error("Unexpected GET " + path);
};
const core = FX.views.core(main);
await flush();
const coreCard = (wid) => main.querySelector(`[data-focus-key="worker:${wid}"]`);
assert.match(text(coreCard("windows-office")), /篩選 2\/2・單項 CPU ≤50%/);
assert.match(text(coreCard("windows-mt4")), /篩選 0\/2・調優 1/);
assert.match(text(coreCard("windows-mt4")), /派工未連上/);
assert.match(text(coreCard("old")), /待更新/);
assert.match(coreCard("windows-mt4").querySelector(".core-bar").getAttribute("title"), /一般保留 1\.5 GiB，篩選保留 384 MiB/);
assert.match(text(coreCard("old")), /篩選 1/);
core.destroy();
main.replaceChildren();
const shadow = FX.views.shadow(main);
await flush();
assert.match(text(main), /已由工作站獨立運行的管道仍由原站負責/);
assert.match(text(main), /變更計算指派不會搬移工作站獨立運行的影子帳本/);
const shadowCard = (wid) => findText(main, "strong", wid).closest("article");
assert.match(text(shadowCard("windows-office")), /篩選 2\/2/);
assert.match(text(shadowCard("windows-office")), /單項 CPU ≤50%/);
assert.match(text(shadowCard("windows-mt4")), /篩選 0\/2.*調優 1/);
assert.match(text(shadowCard("windows-mt4")), /派工未連上/);
assert.match(text(shadowCard("old")), /篩選 1/);
shadow.destroy();
''')


def test_optimization_labels_only_the_failed_dispatch_channel_and_prefers_ready_worker():
    run_dom("common.js", "optimize.js", code=r'''
FX.get = async () => ({ strategy: "alpha", tf: "M15", symbol: "EURUSD", timeframes: ["M15"],
  start: "2015-01-01", end: "2021-01-01", params: [], batches: [],
  workers: [{ id: "home", enabled: true, state: "offline" }, { id: "office", enabled: true, state: "ready" }] });
const panel = FX.optimizePanel("alpha", []);
main.appendChild(panel); await flush();
const select = panel.querySelector('[aria-label="執行工作站"]');
assert.match(text(select), /home · 派工未連上/);
assert.equal(select.value, "office");
panel.destroy();
''')
