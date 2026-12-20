"""Deferred-request coverage for M6 regime and live view lifecycles."""
from m6_dom import run_dom


def test_regime_discards_route_and_filter_responses_and_retains_last_success():
    run_dom("common.js", "regime_versions.js", code=r'''
const pending = [];
FX.get = (url) => { const d = deferred(); pending.push({ url, ...d }); return d.promise; };
const data = (version) => ({ version, enabled: true, report_enabled: true, symbols: {},
  quality_reports: {}, reports: [
    { strategy: "alpha", symbol: "EURUSD", timeframe: "H1", groups: [
      { quadrant: "volatility_high", session: "asia_only", trade_count: 40, sufficient_sample: true, weighted_expectancy_pips: 1.2 }
    ] },
    { strategy: "beta", symbol: "AUDUSD", timeframe: "M5", groups: [
      { quadrant: "volatility_high", session: "asia_only", trade_count: 25, sufficient_sample: false, weighted_expectancy_pips: 0.5 }
    ] },
    { strategy: "beta", symbol: "GBPUSD", timeframe: "M15", groups: [
      { quadrant: "volatility_high", session: "asia_only", trade_count: 60, sufficient_sample: true, weighted_expectancy_pips: 2.4 }
    ] }
  ], ruleset_id: "r1", rules_hash: "abc", interval: {} });
location.hash = "#/regime"; FX.route();
assert.equal(pending.length, 1);
pending[0].resolve(data("v1")); await flush();
assert.ok(text(main).includes("v1（九年）"));
const version = main.querySelector('select[aria-label="市況版本"]');
version.value = "v2"; version.dispatchEvent(new Event("change"));
assert.equal(pending.length, 2);
pending[1].resolve(data("v2")); await flush();
assert.ok(text(main).includes("v2（2015–2020）"));
const filter = main.querySelector('select[aria-label="策略"]');
filter.value = "beta"; filter.dispatchEvent(new Event("change"));
const symbolFilter = main.querySelector('select[aria-label="品種"]');
symbolFilter.value = "GBPUSD"; symbolFilter.dispatchEvent(new Event("change"));
const timeframeFilter = main.querySelector('select[aria-label="週期"]');
timeframeFilter.value = "M15"; timeframeFilter.dispatchEvent(new Event("change"));
assert.ok(main.querySelector(".regime-cells").textContent.includes("60 筆"), "mosaic uses the same strategy/symbol/timeframe filtered rows as the table");
assert.ok(main.querySelector(".regime-version-reports").textContent.includes("GBPUSD"));
const details = main.querySelector("details"); details.open = true; details.dispatchEvent(new Event("toggle"));
const refresh = findText(main, "button", "重新整理"); refresh.focus(); refresh.click();
assert.equal(pending.length, 3);
pending[2].resolve(data("v2")); await flush();
assert.equal(main.querySelector("details"), details, "keyed details node identity survives refresh");
assert.equal(main.querySelector('select[aria-label="策略"]').value, "beta", "filters survive refresh");
assert.equal(main.querySelector('select[aria-label="品種"]').value, "GBPUSD");
assert.equal(main.querySelector('select[aria-label="週期"]').value, "M15");
assert.equal(main.querySelector("details").open, true, "expanded report survives refresh");
assert.equal(document.activeElement.textContent, "重新整理", "refresh focus is restored");
const versionSelect = main.querySelector('select[aria-label="市況版本"]');
versionSelect.value = "v1"; versionSelect.dispatchEvent(new Event("change"));
assert.equal(pending.length, 4);
pending[3].reject(new Error("offline")); await flush();
assert.equal(main.querySelector('select[aria-label="市況版本"]').value, "v1", "failed version remains the requested version");
assert.ok(text(main).includes("v2（2015–2020）"), "failed switch retains last successful snapshot");
findText(main, "button", "重新整理").click();
assert.equal(pending.length, 5, "refresh retries the last requested version");
assert.ok(pending[4].url.includes("version=v1"));
pending[4].resolve(data("v1")); await flush();
assert.equal(main.querySelector("details"), details, "keyed details survives a version change");
findText(main, "button", "重新整理").click();
assert.equal(pending.length, 6);
pending[5].reject(new Error("offline")); await flush();
assert.ok(text(main).includes("市況標記讀取失敗"));
assert.ok(text(main).includes("最後成功載入"));
assert.ok(text(main).includes("v1（九年）"));
findText(main, "button", "重新整理").click();
assert.equal(pending.length, 7);
location.hash = "#/missing"; FX.route();
const before = text(main); pending[6].resolve(data("v3")); await flush();
assert.equal(text(main), before, "late response after actual route navigation cannot replace the page");
''');


def test_live_status_failure_retains_snapshot_and_refresh_cadence():
    run_dom("common.js", "live.js", code=r'''
const pending = [];
FX.get = (url) => { const d = deferred(); pending.push({ url, ...d }); return d.promise; };
const view = FX.views.live(main);
assert.equal(pending.length, 1);
pending[0].resolve({ running: false, exists: true, stopped_at: "2026-11-27T23:50:00Z",
  updated_at: "2026-11-27T23:50:00Z", commands: [], settings: { bind_active: false, bind: "127.0.0.1", port: 0, symbol_map: {} }, sources: [] });
await flush();
const snapshot = text(main);
assert.ok(snapshot.includes("接收端未啟動"));
await advance(5000);
assert.equal(pending.length, 2, "status refresh keeps the existing five second cadence");
pending[1].reject(new Error("read failed")); await flush();
assert.ok(text(main).includes("實時狀態讀取失敗"));
assert.ok(text(main).includes("最後成功載入"));
assert.ok(text(main).includes("接收端未啟動"));
document.hidden = true;
document.dispatchEvent(new Event("visibilitychange"));
await advance(30000);
assert.equal(pending.length, 2, "hidden tab pauses status polling");
document.hidden = false;
document.dispatchEvent(new Event("visibilitychange"));
assert.equal(pending.length, 3, "visible tab resumes status polling immediately");
pending[2].resolve({ running: false, exists: true, stopped_at: "2026-11-27T23:50:00Z",
  updated_at: "2026-11-27T23:50:00Z", commands: [], settings: { bind_active: false, bind: "127.0.0.1", port: 0, symbol_map: {} }, sources: [] });
await flush();
view.destroy(); await advance(30000);
assert.equal(pending.length, 3, "destroy cancels later status requests");
''');


def test_live_requests_bars_once_per_selection_and_discards_old_response():
    run_dom("common.js", "live.js", code=r'''
let createdCharts = 0, chartInstances = [];
globalThis.getComputedStyle = () => ({ getPropertyValue: () => "#888" });
globalThis.LightweightCharts = { createChart: () => {
  createdCharts += 1;
  const series = () => ({ setData(data) { this.data = data; }, applyOptions() {}, priceScale() { return { applyOptions() {} }; } });
  const candle = series(), spread = series(), flags = series();
  const chart = { addCandlestickSeries: (options) => Object.assign(candle, { options }),
    addHistogramSeries: (options) => options.priceScaleId === "spread" ? spread : flags,
    applyOptions(options) { this.applied = (this.applied || 0) + 1; this.lastOptions = options; },
    priceScale: () => ({ applyOptions() {} }), timeScale: () => ({ fitContent() {} }), remove() {},
    _series: [candle, spread, flags] };
  chartInstances.push(chart); return chart;
} };
const pending = [];
FX.get = (url) => { const d = deferred(); pending.push({ url, ...d }); return d.promise; };
const view = FX.views.live(main);
const symbol = (name) => ({ symbol: name, session_status: "open", last_bar: "2026-11-27T23:59:00Z",
  today: { bars: 1, live: 1, backfill: 0, gaps: [] }, counts: {}, level: "ok" });
const source = (id, sym) => ({ id, server: "Demo", state: "online", state_label: "EA 在線", symbols: [symbol(sym)],
  rejects: { count: 0, recent: [] }, offset: { segments: [] }, age_s: 1, clock_skew_s: 0, config: {} });
pending[0].resolve({ running: true, sources: [source("s1", "EURUSD"), source("s2", "GBPUSD")], rejects: { count: 0, recent: [] }, unmapped: {}, listen: "127.0.0.1",
  started_at: "2026-11-27T23:00:00Z", pip: { EURUSD: 0.0001, GBPUSD: 0.0001 }, config: { clock_skew_warn_s: 120 } });
await flush();
assert.equal(pending.length, 1, "collapsed chart does not fetch bars before expansion");
const chartDetails = main.querySelector('details[data-refresh-key="live-chart"]');
const diagDetails = main.querySelector('details[data-refresh-key="live-diagnostics"]');
assert.equal(chartDetails.open, false);
assert.equal(diagDetails.open, false);
chartDetails.open = true;
chartDetails.dispatchEvent(new Event("toggle"));
await flush();
assert.equal(pending.length, 2, "expanding chart starts one bars request");
assert.ok(pending[1].url.includes("symbol=EURUSD"));
const buttons = main.querySelectorAll(".seg-btns button");
assert.equal(buttons.length, 2);
buttons[1].click();
assert.equal(pending.length, 3, "changing selection starts exactly one request");
assert.ok(pending[2].url.includes("symbol=GBPUSD"));
await advance(1000);
pending[2].resolve({ digits: 5, bars: [{ time: 2, open: 1, high: 1, low: 1, close: 1, spread: 2 },
  { time: 3, open: 2, high: 2, low: 1, close: 1, spread: null, backfill: true }] }); await flush();
assert.equal(createdCharts, 1);
const [candles, spread, flags] = chartInstances[0]._series;
assert.equal(candles.options.upColor, "#ffffff");
assert.equal(candles.options.downColor, "#000000");
assert.equal(candles.data[1].color, undefined);
assert.equal(candles.data[1].wickColor, undefined);
assert.deepEqual(spread.data, [{ time: 2, value: 2 }]);
assert.deepEqual(flags.data, [{ time: 3, value: 1 }]);
assert.ok(text(main).includes("GBPUSD"));
const callsBeforeTimezoneChange = pending.length;
FX.setTz(FX.tz === "utc" ? "local" : "utc"); await flush();
assert.equal(pending.length, callsBeforeTimezoneChange, "timezone change does not fetch status or bars");
assert.equal(chartInstances[0].applied, 1, "chart localization and tick formatter update in place");
assert.equal(chartInstances[0].lastOptions.timeScale.tickMarkFormatter, FX.tickFormatter);
pending[1].resolve({ digits: 5, bars: [{ time: 1, open: 1, high: 1, low: 1, close: 1, spread: 2 }] }); await flush();
assert.equal(chartInstances[0]._series[0].data[0].time, 2, "late response after current chart draw cannot replace the selected source");
await advance(5000);
assert.ok(pending[3].url === "/api/live");
pending[3].resolve({ running: true, sources: [source("s1", "EURUSD"), { ...source("s2", "GBPUSD"), state: "offline" }],
  rejects: { count: 0, recent: [] }, unmapped: {}, listen: "127.0.0.1", started_at: "2026-11-27T23:00:00Z",
  pip: { EURUSD: 0.0001, GBPUSD: 0.0001 }, config: { clock_skew_warn_s: 120 } }); await flush();
assert.ok(text(main).includes("EA 心跳逾時；圖表顯示已保存資料"), "offline source is labeled as retained bars rather than current feed");
await advance(25000);
const barCalls = pending.filter((item) => item.url.includes("/api/live/bars"));
assert.equal(barCalls.length, 3, "only the current selection schedules the next 30 second read");
assert.ok(barCalls[2].url.includes("source=s2&symbol=GBPUSD"));
barCalls[2].reject(new Error("bars unavailable")); await flush();
assert.ok(text(main).includes("圖表保留"));
assert.equal(chartInstances[0]._series[0].data[0].time, 2, "bars failure retains the successful chart");
chartDetails.open = false;
chartDetails.dispatchEvent(new Event("toggle"));
const barCallsBeforeHide = pending.filter((item) => item.url.includes("/api/live/bars")).length;
await advance(35000);
assert.equal(pending.filter((item) => item.url.includes("/api/live/bars")).length, barCallsBeforeHide, "collapsing chart stops further bar polling");
view.destroy();
''');
