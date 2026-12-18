"""Refresh regressions for shared status projections and ordinary shadow details."""

from m6_dom import run_dom


def test_projection_retains_details_and_reformats_time_without_a_read():
    run_dom("common.js", code=r'''
const stamp = "2026-11-27T08:30:00Z";
let requests = 0, fail = "", count = 9;
FX.get = async () => {
  requests++;
  if (fail === "endpoint") throw new Error("離線");
  return { panels: { gen: fail === "panel" ? { error: { message: "離線" } } : {
    as_of: stamp, cards: Array.from({ length: count }, (_, i) => ({ id: `g${i}`, as_of: stamp, state: "normal" })),
  } } };
};
const destroy = FX.mountProjection(main, "gen", "生成作業狀態", "#/gen");
await flush();
const detail = main.querySelector("details[data-projection-key]");
const summary = detail.querySelector("summary");
detail.open = true;
summary.focus();
const time = main.querySelector("time[data-fx-time]");
const format = FX.fmtTime;
FX.fmtTime = (value, mode) => `${format(value, mode)} ${FX.tzLabel()}`;
FX.setTz("utc");
assert.match(text(time), /UTC$/);
assert.equal(requests, 1);
assert.equal(document.activeElement, summary);

count++;
await advance(15000);
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.querySelector("summary"), summary);
assert.equal(document.activeElement, summary);
assert.equal(detail.open, true);
assert.match(text(summary), /其餘 2 項/);
const lastOk = format(Date.now() / 1000, "sec");

fail = "panel";
await advance(15000);
assert.match(text(main.querySelector('[role="status"]')), /生成作業狀態讀取失敗，以下為保留內容/);
assert.ok(text(main).includes(lastOk));
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.open, true);
assert.equal(document.activeElement, summary);

fail = "endpoint";
await advance(15000);
assert.ok([...main.querySelectorAll('[role="status"]')].some((node) => text(node).includes(lastOk)));
assert.equal(main.querySelector("details"), detail);
fail = "";
await advance(15000);
assert.doesNotMatch(text(main), /以下為保留內容/);
assert.equal(FX.tz, "utc");
destroy();
await advance(15000);
assert.equal(requests, 5);
''')


def test_frequency_pregate_is_collapsed_and_retains_state_across_refresh():
    run_dom("common.js", code=r'''
let requests = 0, fail = false;
FX.get = async () => {
  requests++;
  if (fail) return { panels: { pregate: { error: { message: "預檢來源離線" } } } };
  return { panels: {
    screen: { cards: [{ id: "screen", state: "normal" }] },
    pregate: { cards: [{ id: "pregate", state: "normal" }],
      summary: { total: 1 }, reports: [{ code: "EURUSD", projected_tune_trades: 4, threshold: 2, current: true }] },
  } };
};
const overviewPregate = FX.projectionPanel("頻率預檢", { cards: [{ id: "pregate", state: "normal" }] }, "#/screen", { compact: true });
assert.equal(overviewPregate.tagName.toLowerCase(), "section");
const destroy = FX.mountProjection(main, "screen", null, "#/screen");
await flush();
const detail = main.querySelector('details[data-projection-key="pregate"]');
assert.ok(detail);
assert.equal(detail.open, false);
assert.match(text(detail.querySelector("summary")), /頻率預檢 · 1 筆/);
assert.match(text(detail), /預估 4(?:\.0)? 筆／調參段 · 門檻 2(?:\.0)?/);
const summary = detail.querySelector("summary");
detail.open = true;
summary.focus();
await advance(15000);
assert.equal(main.querySelector('details[data-projection-key="pregate"]'), detail);
assert.equal(detail.querySelector("summary"), summary);
assert.equal(detail.open, true);
assert.equal(document.activeElement, summary);

fail = true;
await advance(15000);
assert.ok(text(main).includes("頻率預檢讀取失敗，以下為保留內容"));
assert.equal(main.querySelector('details[data-projection-key="pregate"]'), detail);
assert.equal(detail.open, true);
fail = false;
detail.open = false;
await advance(15000);
assert.equal(main.querySelector('details[data-projection-key="pregate"]'), detail);
assert.equal(detail.open, false);
assert.equal(requests, 4);
destroy();
''')


def test_live_timezone_change_reformats_heartbeat_title_without_refetching_chart():
    run_dom("common.js", "live.js", code=r'''
FX.setTitle = () => {};
process.env.TZ = "Asia/Singapore";
let statusReads = 0, barsReads = 0;
const stamp = "2026-11-27T23:59:00Z";
FX.get = async path => {
  if (path === "/api/live") {
    statusReads++;
    return {running:true, sources:[{id:"s1",server:"demo",state:"online",age_s:1,last_heartbeat:stamp,first_seen:stamp,
      symbols:[{symbol:"EURUSD",last_bar:stamp,market_open:true,today:{bars:1,gap_open:1,gaps:[{start:stamp,end:"2026-11-28T00:00:00Z",minutes:1,status:"open"}]}}]}], pip:{EURUSD:0.0001}, config:{}};
  }
  barsReads++;
  return {digits:5,bars:[{time:1795823940,open:1,high:1,low:1,close:1,spread:1}]};
};
const series = () => ({setData(){},applyOptions(){},priceScale(){return {applyOptions(){}}}});
globalThis.LightweightCharts = {createChart:() => ({addCandlestickSeries:series,addHistogramSeries:series,priceScale(){return {applyOptions(){}}},timeScale(){return {fitContent(){}}},applyOptions(){},remove(){}})};
const dispose = FX.views.live(main);
await flush(); await flush();
assert.equal(statusReads, 1); assert.equal(barsReads, 0);
const chartDetails = main.querySelector('details[data-refresh-key="live-chart"]');
chartDetails.open = true;
chartDetails.dispatchEvent(new Event("toggle"));
await flush(); await flush();
assert.equal(barsReads, 1);
const heartbeat = [...main.querySelectorAll(".readout")].find(node => node.textContent.includes("最後聯繫")); assert.ok(heartbeat);
assert.match(heartbeat.getAttribute("title"), /07:59/);
const gap = [...main.querySelectorAll("span[title]")].find(node => node.getAttribute("title").includes("待 EA 補發")); assert.ok(gap);
assert.match(gap.getAttribute("title"), /07:59/);
const lastBar = [...main.querySelectorAll("[data-fx-time]")].find(node => node.getAttribute("data-fx-time-mode") === "min"); assert.ok(lastBar);
assert.match(lastBar.textContent, /07:59/);
FX.setTz("utc");
assert.match(heartbeat.getAttribute("title"), /23:59/);
assert.match(gap.getAttribute("title"), /23:59.*00:00 1 分鐘：待 EA 補發/);
assert.match(lastBar.textContent, /23:59/);
assert.equal(statusReads, 1); assert.equal(barsReads, 1);
dispose.destroy();
''')


def test_live_table_horizontal_scroll_survives_status_poll():
    run_dom("common.js", "live.js", code=r'''
FX.setTitle = () => {};
let statusReads = 0;
FX.get = async path => {
  if (path !== "/api/live") return new Promise(() => {});
  statusReads++;
  return {
    running: true,
    sources: [{
      id: "s1", server: "demo", state: "online", age_s: 1, last_heartbeat: "2026-11-27T23:59:00Z",
      symbols: [{
        symbol: "EURUSD", last_bar: "2026-11-27T23:59:00Z", market_open: true,
        today: {bars: 1, gap_open: 0, gaps: []},
      }],
    }],
    pip: {EURUSD: 0.0001}, config: {},
  };
};
const view = FX.views.live(main);
await flush(); await flush();
assert.equal(statusReads, 1);
let wrap = main.querySelector(".live-source-panel .table-wrap");
assert.ok(wrap?.isConnected);
const detached = document.createElement("div");
detached.scrollLeft = 123;
assert.equal(detached.scrollLeft, 0);
wrap.scrollLeft = 123;
assert.equal(wrap.scrollLeft, 123);
await advance(5000);
assert.equal(statusReads, 2);
const nextWrap = main.querySelector(".live-source-panel .table-wrap");
assert.ok(nextWrap && nextWrap !== wrap && nextWrap.isConnected);
assert.equal(nextWrap.scrollLeft, 123);
view.destroy();
''')


def test_shadow_auto_details_survive_polls_and_read_errors():
    run_dom("common.js", "shadow.js", code=r'''
let fail = "", skipped = 1;
FX.setTitle = () => {};
FX.get = async (path) => {
  if (path === fail) throw new Error("離線");
  if (path === "/api/shadow") return [];
  if (path === "/api/shadow/_auto") return {
    total: { count: 0, cap: 1 }, skipped: Array.from({ length: skipped }, (_, i) => ({ strategy: `s${i}` })),
  };
  if (path === "/api/projection/shadow") return { panels: {} };
  return null;
};
const view = FX.views.shadow(main);
await flush();
assert.match(text(main), /通過第二輪保留段驗證的策略才會自動加入/);
assert.match(text(main), /手動研究可在策略詳情選擇行情來源/);
const detail = main.querySelector('details[data-refresh-key="shadow-auto-skipped"]');
const summary = detail.querySelector("summary");
detail.open = true;
summary.focus();
skipped++;
await advance(5000);
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.open, true);
assert.equal(document.activeElement, summary);
assert.match(text(summary), /未加入 · 2/);

for (fail of ["/api/shadow/_auto", "/api/shadow"]) {
  await advance(5000);
  assert.equal(main.querySelector("details"), detail);
  assert.equal(detail.open, true);
  assert.equal(document.activeElement, summary);
  assert.match(text(main), /以下為保留內容（最後成功載入 /);
}
fail = "";
detail.open = false;
await advance(5000);
assert.equal(main.querySelector("details"), detail);
assert.equal(detail.open, false);
assert.doesNotMatch(text(main), /以下為保留內容/);
view.destroy();
''')
