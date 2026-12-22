"""Use the live view's actual controls and poller with isolated workstation reports."""

from m6_dom import run_dom


FIXTURE = r"""
FX.setTitle = () => {};
const now = 1797739200;
const items = ["EURUSD", "AUDUSD", "GBPUSD"].map((symbol) => ({
  symbol, enabled: symbol !== "GBPUSD", broker_symbol: symbol === "AUDUSD" ? "AUDUSD.m" : symbol,
  backtest_usd_ready: true, history_enabled: true,
}));
const bar = (symbol, session = "closed") => ({
  symbol, session_status: session, last_bar: now - 120, spread_now: 6, point: .00001,
  today: { bars: 1, gaps: [] },
});
const source = (id, symbols) => ({
  id, workstation: id, server: "Same-Broker-Server", state: "online",
  symbols_reported_at: now - 3, last_heartbeat: now - 3, symbols,
});
const office = source("windows-office", [bar("EURUSD"), bar("AUDUSD")]);
const home = source("windows-mt4", [bar("EURUSD"), bar("AUDUSD")]);
const route = (symbol, state = "closed") => ({ symbol, state, primary: office.id,
  current_source: state === "primary" ? office.id : null });
const live = { running: true, now, config: { stale_after_s: 30 }, sources: [office, home],
  market_feed: { routes: [route("EURUSD"), route("AUDUSD")] },
  collection: { symbols: items }, pip: { EURUSD: .0001, AUDUSD: .0001, GBPUSD: .0001 } };
let nextRead, readFailure;
FX.get = async (path) => {
  assert.equal(path, "/api/live", "collapsed chart never reads bars");
  if (nextRead) return nextRead.promise;
  if (readFailure) throw new Error("接收狀態讀取失敗");
  return structuredClone(live);
};
FX.post = async (path, body) => {
  assert.equal(path, "/api/live/collection");
  items.find((item) => item.symbol === body.symbol).enabled = body.enabled;
  return structuredClone({ ...live.collection, ...body });
};
const view = FX.views.live(main);
await flush();
const health = () => main.querySelector(".live-health");
const headline = () => text(health().querySelector(".live-result"));
const summary = (symbol) => health().querySelectorAll(".live-summary-row")
  .find((row) => text(row.querySelector("b.mono") || row) === symbol);
const setting = (symbol) => main.querySelector('.live-collection-row[data-symbol="' + symbol + '"]');
const stateText = (symbol) => text(setting(symbol).querySelector(".live-collection-state"));
const controls = main.querySelector('details[data-refresh-key="live-collection"]');
"""


def test_forwarded_symbol_report_clock_window():
    run_dom("common.js", "feed_provenance.js", "live.js", code=FIXTURE + r"""
controls.open = true;
for (const offset of [1, 5, 5.001, 6, -30, -30.001]) {
  office.symbols_reported_at = new Date(now * 1000 + offset * 1000).toISOString();
  home.symbols_reported_at = now + offset;
  await advance(5000);
  if (offset >= -30 && offset <= 5) {
    assert.equal(stateText("AUDUSD"), "已同步 · 休市");
    assert.doesNotMatch(headline(), /待確認|回報已過期/);
  } else {
    assert.match(stateText("AUDUSD"), /待確認.*品種回報已過期/);
    assert.match(headline(), /品種回報已過期/);
    assert.match(stateText("AUDUSD"), /辦公室工作站.*家用工作站/);
  }
}
live.config.received_at_max_ahead_s = 2;
office.symbols_reported_at = now + 3;
home.symbols_reported_at = now + 2;
await advance(5000);
assert.match(stateText("AUDUSD"), /辦公室工作站（品種回報已過期）/);
assert.match(stateText("AUDUSD"), /家用工作站已回報/);
view.destroy();
""")


def test_legacy_timeout_is_one_device_warning_without_hiding_a_second_terminal():
    run_dom("common.js", "feed_provenance.js", "live.js", code=FIXTURE + r"""
office.state = "offline";
live.sources.push({ ...office, id: "broker-real", server: "Broker-Real", workstation: null,
                    display_workstation: office.id, symbols: [] });
await advance(5000);
assert.equal(headline().split("辦公室工作站").length - 1, 1);
assert.doesNotMatch(text(health()), /Broker-Real/);
assert.match(headline(), /心跳逾時/);
live.sources.push({ ...office, id: "windows-office-i-spare", instance: "備用" });
await advance(5000);
assert.match(headline(), /辦公室工作站 · 備用/);
""")


def test_changes_follow_selection_and_each_workstation_report_even_while_closed():
    run_dom("common.js", "feed_provenance.js", "live.js", code=FIXTURE + r"""
assert.equal(controls.open, false);
assert.match(headline(), /市場休市/);
controls.open = true;
office.symbols[1].today.gap_open = 9;
live.market_feed.routes[1].state = "conflict";
live.config.symbol_map = { "AU-old": "AUDUSD" };
live.unmapped = { "AUDUSD.m": { count: 4 }, "AU-old": { count: 1 } };
await advance(5000);
assert.match(headline(), /行情異常/);
assert.match(text(summary("AUDUSD")), /待補 9 處/);

// After the save succeeds, even a slow status read must not revive old reports or alerts.
nextRead = deferred();
setting("AUDUSD").querySelector("button").click();
await flush();
assert.equal(summary("AUDUSD"), undefined);
assert.doesNotMatch(text(health()), /行情異常|待補 9 處|有未映射品種/);
assert.doesNotMatch(text(main.querySelector(".market-feed-status")), /AUDUSD|來源記錄不同/);
assert.ok(main.querySelectorAll(".seg-btns button").every((b) => !text(b).includes("AUDUSD")));
assert.equal(stateText("AUDUSD"), "未開啟");
nextRead.resolve(structuredClone(live));
nextRead = null;
await flush();
assert.equal(summary("AUDUSD"), undefined, "the previous workstation manifest still contains AUDUSD");
assert.equal(setting("EURUSD").querySelector("button").disabled, true);

// The office EA picks up GBPUSD. The home EA still reports only EURUSD.
office.symbols.push(bar("GBPUSD"));
live.market_feed.routes.push(route("GBPUSD"));
setting("GBPUSD").querySelector("button").click();
await flush();
assert.match(headline(), /採集品種待同步/);
assert.match(headline(), /休市/);
assert.match(text(summary("GBPUSD")), /辦公室工作站/);
assert.match(text(summary("GBPUSD")), /家用工作站待同步/);
assert.match(stateText("GBPUSD"), /辦公室工作站已回報.*家用工作站待同步/);
assert.doesNotMatch(stateText("GBPUSD"), /採集中/);
assert.ok(!text(summary("EURUSD")).includes("待同步"));

home.symbols.push(bar("GBPUSD"));
await advance(5000);
assert.match(headline(), /市場休市/);
assert.doesNotMatch(text(health()), /待同步/);
assert.equal(stateText("GBPUSD"), "已同步 · 休市");
assert.equal(controls.open, true);
view.destroy();
""")


def test_pending_and_unconfirmed_are_distinct_per_terminal_and_do_not_hide_other_warnings():
    run_dom("common.js", "feed_provenance.js", "live.js", code=FIXTURE + r"""
controls.open = true;
const second = { ...home, id: "windows-mt4-i-second", instance: "第二終端", symbols: [bar("EURUSD")] };
live.sources.push(second);
await advance(5000);
assert.match(stateText("AUDUSD"), /家用工作站 · 第二終端待同步/);
assert.match(text(summary("AUDUSD")), /家用工作站 · 第二終端待同步/);
assert.doesNotMatch(stateText("EURUSD"), /待同步/);

live.market_feed.routes[0].state = "conflict";
await advance(5000);
assert.match(headline(), /行情異常/);
assert.match(text(summary("AUDUSD")), /第二終端待同步/);
live.market_feed.routes[0].state = "closed";
office.symbols[0].today.gap_open = 1;
await advance(5000);
assert.match(headline(), /有待補缺口/);
office.symbols[0].today.gap_open = 0;
live.unmapped = { "unexpected.pair": { count: 1 } };
await advance(5000);
assert.match(headline(), /有未映射品種/);
live.unmapped = {};

for (const [change, reason] of [
  [{ state: "offline" }, "EA 心跳逾時"],
  [{ state: "broker_down" }, "券商未連上"],
  [{ symbols_reported_at: now - 31 }, "品種回報已過期"],
  [{ symbols_reported_at: now + 60 }, "品種回報已過期"],
  [{ symbols_reported_at: null }, "尚無品種回報"],
  [{ symbols_legacy: true }, "尚無品種回報"],
]) {
  Object.assign(second, { state: "online", symbols_reported_at: now, symbols_legacy: false }, change);
  await advance(5000);
  for (const symbol of ["AUDUSD", "EURUSD"]) {
    const state = stateText(symbol);
    assert.ok(state.includes(reason) && state.includes("待確認") && state.includes("第二終端"), state);
    assert.doesNotMatch(state, /採集中|待同步/);
  }
  assert.ok(headline().includes(reason), headline());
}

live.sources = [];
await advance(5000);
assert.match(stateText("EURUSD"), /待確認.*等待 EA 連線/);
assert.ok(summary("AUDUSD"), "show selected symbols before any workstation is online");
assert.doesNotMatch(text(health()), /辦公室工作站|家用工作站|無缺口|無需操作/);
live.running = false;
live.sources = [office];
await advance(5000);
assert.match(stateText("EURUSD"), /待確認.*接收端未啟動/);
assert.doesNotMatch(text(summary("EURUSD")), /採集中|無缺口/);

live.running = true;
office.symbols.forEach((row) => { row.session_status = "open"; });
await advance(5000);
assert.equal(stateText("EURUSD"), "採集中");
readFailure = true;
await advance(5000);
assert.match(headline(), /採集待確認/);
assert.match(stateText("EURUSD"), /待確認.*讀取失敗/);
readFailure = false;
await advance(5000);
assert.equal(stateText("EURUSD"), "採集中");
office.symbols[0] = { symbol: "EURUSD", session_status: "open" };
await advance(5000);
assert.match(headline(), /等待報價/);
assert.equal(stateText("EURUSD"), "已同步 · 等待報價");
assert.doesNotMatch(text(summary("EURUSD")), /無缺口/);
view.destroy();
""")
