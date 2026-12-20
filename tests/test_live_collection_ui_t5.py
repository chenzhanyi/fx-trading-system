"""T5 專項測試：#/live 管理採集品種摺疊 UI、輪詢焦點保護、notRunning 支援與 #/data 聯動入口。"""
from __future__ import annotations

from fx.bridge import collection
from fx.data import config
from fx.web.api import App
from fx.web.console import Console
from m6_dom import run_dom

SEGS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"], "holdout": ["2024-01-01", None]}
BASE_SYMS = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}


def test_console_data_includes_live_collection_and_tolerates_error(tmp_path, monkeypatch):
    (tmp_path / "strategies").mkdir()
    app = App(tmp_path / "runs", tmp_path / "data", SEGS, BASE_SYMS, {}, tmp_path / "strategies")
    con = Console(
        app=app,
        roadmap_path=config.ROOT / "config" / "roadmap.yaml",
        holdout_log=tmp_path / "h",
        validation_log=tmp_path / "v",
        cache_dir=tmp_path / "cache",
        settings={"bridge": {"symbol_map": {"EURUSD": "EURUSD", "XAUUSD": "XAUUSD"}}},
        git_root=tmp_path,
        live_dir=tmp_path / "live",
        bridge_state=tmp_path / "bridge" / "status.json",
    )
    status, payload = con.data()
    assert status == 200
    assert isinstance(payload["live_collection"], dict)
    assert len(payload["live_collection"]["symbols"]) == 11
    assert payload["live_collection"]["by_symbol"]["EURUSD"]["enabled"] is True
    assert payload["live_collection"]["by_symbol"]["GBPUSD"]["enabled"] is False

    # live_collection() 內部異常不得拖垮 /api/data
    monkeypatch.setattr(con, "live_collection", lambda: (_ for _ in ()).throw(RuntimeError("corrupt file")))
    status2, payload2 = con.data()
    assert status2 == 200
    assert payload2["live_collection"] is None


def test_live_collection_ui_collapsed_toggle_last_guard_and_poll_draft_protection():
    run_dom("common.js", "feed_provenance.js", "live.js", code=r'''
FX.setTitle = () => {};
const stamp = "2026-12-18T01:00:00Z";
const CATALOG = [
  "EURUSD", "XAUUSD", "AUDUSD", "EURGBP", "EURJPY",
  "GBPJPY", "GBPUSD", "NZDUSD", "USDCAD", "USDCHF", "USDJPY",
];
const state = Object.fromEntries(CATALOG.map((sym) => [
  sym,
  {
    symbol: sym,
    enabled: sym === "EURUSD" || sym === "XAUUSD",
    broker_symbol: sym,
    digits: sym.endsWith("JPY") || sym === "XAUUSD" ? 3 : 5,
    pip_size: sym.endsWith("JPY") || sym === "XAUUSD" ? 0.01 : 0.0001,
    quote_currency: sym.slice(3),
    backtest_usd_ready: sym.endsWith("USD"),
    oanda_instrument: `${sym.slice(0, 3)}_${sym.slice(3)}`,
    history_enabled: sym === "EURUSD" || sym === "XAUUSD",
  },
]));

let liveReads = 0;
const posts = [];
function snapshot() {
  const symbols = CATALOG.map((sym) => ({ ...state[sym] }));
  return {
    schema: "fx-live-collection-v1",
    exists: true,
    updated_at: stamp,
    wanted_symbols: symbols.filter((s) => s.enabled).map((s) => s.broker_symbol),
    symbols_rev: "rev-" + liveReads,
    symbols,
    by_symbol: Object.fromEntries(symbols.map((s) => [s.symbol, s])),
  };
}

FX.get = async (path) => {
  if (path === "/api/live") {
    liveReads += 1;
    return {
      running: true,
      listen: "http://127.0.0.1:8790",
      started_at: stamp,
      pip: Object.fromEntries(CATALOG.map((sym) => [sym, state[sym].pip_size])),
      config: { clock_skew_warn_s: 120 },
      rejects: { count: 0, recent: [] },
      unmapped: {},
      collection: snapshot(),
      market_feed: {
        routes: [
          { symbol: "EURUSD", primary: "windows-office", state: "primary", current_source: "windows-office" },
          { symbol: "XAUUSD", primary: "windows-office", state: "primary", current_source: "windows-office" },
        ],
        partial: false,
      },
      sources: [
        {
          id: "windows-office",
          workstation: "windows-office",
          server: "FXCM-USDDemo02",
          company: "FXCM",
          ea: "1.0",
          state: "online",
          state_label: "EA 在線",
          age_s: 2,
          last_heartbeat: stamp,
          first_seen: stamp,
          server_switches: [],
          offset: { label: "UTC+2", segments: [] },
          rejects: { count: 0, recent: [] },
          symbols: [
            { symbol: "EURUSD", session_status: "open", last_bar: stamp, delay_now_s: 5, level: "ok",
              spread_now: 8, point: 0.00001, today: { bars: 10, live: 10, backfill: 0, gaps: [] }, counts: {} },
            { symbol: "XAUUSD", session_status: "open", last_bar: stamp, delay_now_s: 5, level: "ok",
              spread_now: 25, point: 0.01, today: { bars: 10, live: 10, backfill: 0, gaps: [] }, counts: {} },
          ],
        },
      ],
    };
  }
  return {};
};

FX.post = async (path, body) => {
  posts.push({ path, body });
  if (path !== "/api/live/collection") throw new Error("unexpected path: " + path);
  const row = state[body.symbol];
  assert.ok(row, "known symbol");
  let history_linked = false;
  if (body.enabled !== undefined) {
    const enabledCount = CATALOG.filter((s) => state[s].enabled).length;
    if (!body.enabled && row.enabled && enabledCount <= 1) {
      throw new Error("至少須保留一個啟用的實時採集品種");
    }
    row.enabled = body.enabled;
    if (row.enabled) {
      row.history_enabled = true;
      history_linked = true;
    }
  }
  if (body.broker_symbol !== undefined) {
    row.broker_symbol = body.broker_symbol;
  }
  return { ...snapshot(), symbol: row.symbol, enabled: row.enabled, broker_symbol: row.broker_symbol, history_linked };
};

const view = FX.views.live(main);
await flush();

// 1. 首屏預設收合「管理採集品種（已開啟 2 / 11）」且不顯示自訂券商名 input
const colDetails = main.querySelector('details[data-refresh-key="live-collection"]');
assert.ok(colDetails, "collection details panel exists");
assert.equal(colDetails.open, false, "collection panel is collapsed by default");
assert.equal(text(colDetails.querySelector("summary")), "管理採集品種（已開啟 2 / 11）");
const advDetails = main.querySelector('details[data-refresh-key="live-collection-advanced"]');
assert.ok(advDetails, "advanced broker symbol details exists");
assert.equal(advDetails.open, false, "advanced broker symbol details is collapsed by default");
const allBrokerInputs = main.querySelectorAll("input[data-broker-symbol]");
assert.equal(allBrokerInputs.length, 11);
assert.ok(allBrokerInputs.every((inp) => inp.getClientRects().length === 0),
  "broker_symbol inputs are hidden while details are collapsed");

// 非美元計價品種（如 USDJPY）附提示「僅採集與歷史（非美元計價）」
const usdjpyRow = main.querySelector('.live-collection-row[data-symbol="USDJPY"]');
assert.ok(text(usdjpyRow).includes("僅採集與歷史（非美元計價）"));

// 2. 展開並點擊開啟 GBPUSD 採集 → POST /api/live/collection，首屏摘要立刻出現 GBPUSD 待確認 等待工作站同步，反饋列提示歷史自動更新
colDetails.open = true;
const gbpRow = main.querySelector('.live-collection-row[data-symbol="GBPUSD"]');
assert.ok(text(gbpRow).includes("未開啟"));
const gbpBtn = gbpRow.querySelector("button");
assert.equal(text(gbpBtn), "開啟採集");
gbpBtn.click();
await flush();
assert.equal(posts.length, 1);
assert.deepEqual(posts[0], { path: "/api/live/collection", body: { symbol: "GBPUSD", enabled: true } });
assert.equal(colDetails.open, true, "collection panel stays open after refresh");
assert.equal(text(colDetails.querySelector("summary")), "管理採集品種（已開啟 3 / 11）");

const summaryText = text(main.querySelector(".live-health"));
assert.ok(summaryText.includes("GBPUSD"), "GBPUSD appears in top live summary table");
assert.ok(summaryText.includes("待確認 · 等待工作站同步"), "GBPUSD shows waiting for workstation sync");
const feedbackText = text(main.querySelector(".live-collection-status"));
assert.ok(feedbackText.includes("已開啟 GBPUSD 實時採集"), feedbackText);
assert.ok(feedbackText.includes("歷史數據自動更新"), feedbackText);
const gbpRowAfter = main.querySelector('.live-collection-row[data-symbol="GBPUSD"]');
assert.ok(text(gbpRowAfter).includes("待確認（等 EA 同步）"));
assert.ok(text(gbpRowAfter).includes("歷史自動更新中"));

// 3. 關閉 GBPUSD 與 XAUUSD，只剩 EURUSD 1 個啟用品種時，「停止採集」按鈕為 disabled
main.querySelector('.live-collection-row[data-symbol="GBPUSD"] button').click();
await flush();
main.querySelector('.live-collection-row[data-symbol="XAUUSD"] button').click();
await flush();
assert.equal(text(colDetails.querySelector("summary")), "管理採集品種（已開啟 1 / 11）");
const eurBtn = main.querySelector('.live-collection-row[data-symbol="EURUSD"] button');
assert.equal(text(eurBtn), "停止採集");
assert.equal(eurBtn.disabled, true, "last enabled symbol cannot be disabled");
assert.equal(eurBtn.getAttribute("title"), "至少須保留一個啟用的實時採集品種");

// 4. 在進階摺疊區編輯 broker_symbol input，5 秒背景輪詢刷新不得覆蓋未提交的輸入值與焦點
advDetails.open = true;
const gbpInput = main.querySelector('input[data-broker-symbol="GBPUSD"]');
assert.ok(gbpInput.getClientRects().length > 0, "broker_symbol input is visible when advanced details open");
gbpInput.focus();
gbpInput.value = "GBPUSD.m";
gbpInput.dispatchEvent(new Event("input", { bubbles: true }));
assert.equal(FX.isEditing(), true, "FX.isEditing() detects active broker_symbol draft editing");

const readsBeforePoll = liveReads;
await advance(5000);
assert.equal(liveReads, readsBeforePoll + 1, "5s background poll still runs");
assert.equal(main.querySelector('input[data-broker-symbol="GBPUSD"]'), gbpInput, "input DOM node survives 5s poll");
assert.equal(gbpInput.value, "GBPUSD.m", "uncommitted broker_symbol draft is not overwritten by 5s poll");
assert.equal(document.activeElement, gbpInput, "focus stays on broker_symbol input across 5s poll");
assert.equal(advDetails.open, true, "advanced details remains open across 5s poll");

// 點擊「儲存名稱」送出 POST 並更新清單中的券商名提示
const gbpSaveBtn = main.querySelector('.live-collection-adv-row[data-symbol="GBPUSD"] button');
assert.equal(text(gbpSaveBtn), "儲存名稱");
gbpSaveBtn.click();
await flush();
assert.deepEqual(posts.at(-1), { path: "/api/live/collection", body: { symbol: "GBPUSD", broker_symbol: "GBPUSD.m" } });
assert.ok(text(main.querySelector('.live-collection-row[data-symbol="GBPUSD"]')).includes("券商名 GBPUSD.m"));
assert.ok(text(main.querySelector(".live-collection-status")).includes("GBPUSD.m"));

// 5. 請求進行中按鈕顯示「處理中…」且 disabled；若請求失敗則顯示紅燈錯誤原因並恢復按鈕
const origPost = FX.post;
const inflight = deferred();
FX.post = () => inflight.promise;
const audBtn = main.querySelector('.live-collection-row[data-symbol="AUDUSD"] button');
audBtn.click();
await flush();
const busyAudBtn = main.querySelector('.live-collection-row[data-symbol="AUDUSD"] button');
assert.equal(busyAudBtn.disabled, true, "button is disabled while POST is in flight");
assert.equal(text(busyAudBtn), "處理中…");
inflight.reject(new Error("模擬寫入失敗"));
await flush();
const recoveredAudBtn = main.querySelector('.live-collection-row[data-symbol="AUDUSD"] button');
assert.equal(recoveredAudBtn.disabled, false, "button re-enables after failure");
assert.equal(text(recoveredAudBtn), "開啟採集");
const statusBar = main.querySelector(".live-collection-status");
assert.ok(statusBar.querySelector(".dot.fault"), "failure shows fault dot");
assert.ok(text(statusBar).includes("模擬寫入失敗"), text(statusBar));
FX.post = origPost;

view.destroy();
''');


def test_live_collection_ui_works_when_receiver_not_running():
    run_dom("common.js", "live.js", code=r'''
FX.setTitle = () => {};
const items = [
  { symbol: "EURUSD", enabled: true, broker_symbol: "EURUSD", backtest_usd_ready: true, history_enabled: true },
  { symbol: "XAUUSD", enabled: true, broker_symbol: "XAUUSD", backtest_usd_ready: true, history_enabled: true },
  { symbol: "AUDUSD", enabled: false, broker_symbol: "AUDUSD", backtest_usd_ready: true, history_enabled: false },
];
const posts = [];
FX.get = async (path) => {
  if (path !== "/api/live") return {};
  return {
    running: false,
    exists: false,
    commands: [],
    settings: { bind_active: false, bind: "127.0.0.1", port: 8790, symbol_map: {} },
    sources: [],
    collection: {
      schema: "fx-live-collection-v1",
      exists: false,
      wanted_symbols: items.filter((i) => i.enabled).map((i) => i.broker_symbol),
      symbols_rev: "rev0",
      symbols: items.map((i) => ({ ...i })),
      by_symbol: Object.fromEntries(items.map((i) => [i.symbol, { ...i }])),
    },
  };
};
FX.post = async (path, body) => {
  posts.push({ path, body });
  const target = items.find((i) => i.symbol === body.symbol);
  target.enabled = body.enabled;
  if (target.enabled) target.history_enabled = true;
  return { symbol: target.symbol, enabled: target.enabled, broker_symbol: target.broker_symbol, history_linked: target.enabled };
};

const view = FX.views.live(main);
await flush();
assert.ok(text(main.querySelector(".live-health")).includes("接收端未啟動"));
const colDetails = main.querySelector('details[data-refresh-key="live-collection"]');
assert.ok(colDetails, "collection management panel is present even when receiver is stopped");
assert.equal(colDetails.open, false);
assert.equal(text(colDetails.querySelector("summary")), "管理採集品種（已開啟 2 / 3）");

colDetails.open = true;
const audBtn = main.querySelector('.live-collection-row[data-symbol="AUDUSD"] button');
assert.equal(text(audBtn), "開啟採集");
audBtn.click();
await flush();
assert.deepEqual(posts, [{ path: "/api/live/collection", body: { symbol: "AUDUSD", enabled: true } }]);
assert.equal(text(colDetails.querySelector("summary")), "管理採集品種（已開啟 3 / 3）");
assert.ok(text(main.querySelector(".live-collection-status")).includes("已開啟 AUDUSD 實時採集"));
view.destroy();
''');


def test_data_page_links_to_live_collection_without_breaking_history_switch():
    run_dom("common.js", "feed_provenance.js", "data.js", code=r'''
FX.setTitle = () => {};
const stamp = "2026-12-18T01:00:00Z";
const trackingState = {
  EURUSD: { enabled: true, can_update: true, state: "watching" },
  GBPUSD: { enabled: false, can_update: true, state: "offline" },
};
const posts = [];
FX.get = async (path) => {
  if (path === "/api/data") {
    return {
      symbols: {
        EURUSD: { pip_size: 0.0001, history_only: false },
        GBPUSD: { pip_size: 0.0001, history_only: true },
      },
      timeframes: ["M1"],
      segments: {},
      commands: [],
      market_feed: { routes: [{symbol: "EURUSD", state: "primary", current_source: "windows-office"}], partial: false },
      connections: { devices: [] },
      tracking: { oanda: "normal", running: true, symbols: {
        EURUSD: { ...trackingState.EURUSD },
        GBPUSD: { ...trackingState.GBPUSD },
      } },
      live_collection: {
        symbols: [
          { symbol: "EURUSD", enabled: true, broker_symbol: "EURUSD" },
          { symbol: "GBPUSD", enabled: false, broker_symbol: "GBPUSD" },
        ],
        by_symbol: {
          EURUSD: { symbol: "EURUSD", enabled: true, broker_symbol: "EURUSD" },
          GBPUSD: { symbol: "GBPUSD", enabled: false, broker_symbol: "GBPUSD" },
        },
      },
      coverage: {
        EURUSD: { state: "latest", last_closed: stamp },
        GBPUSD: { state: "archived", first_year: 2015, last_year: 2023 },
      },
      inventory: {
        EURUSD: { M1: { files: 1, years: [2026], rows: 100, sources: { oanda: 100 }, last_source: "oanda", segments: {} } },
        GBPUSD: { M1: { files: 1, years: [2023], rows: 100, sources: { archive: 100 }, last_source: "archive", segments: {} } },
      },
      pull: { state: "completed", steps: [] },
    };
  }
  if (path === "/api/data/quality") {
    return {
      state: "idle",
      stale: false,
      result: {
        symbols: {
          EURUSD: { years: { "2026": { rows: 100 } }, segments: {}, pip_size: 0.0001, issues: [] },
          GBPUSD: { years: { "2023": { rows: 100 } }, segments: {}, pip_size: 0.0001, issues: [] },
        },
      },
    };
  }
  if (path === "/api/data/spread-reports") return { reports: [] };
  return {};
};
FX.post = async (path, body) => {
  posts.push({ path, body });
  if (path === "/api/data/tracking") {
    trackingState[body.symbol].enabled = body.enabled;
    trackingState[body.symbol].state = body.enabled ? "queued" : "offline";
    return { symbol: body.symbol, enabled: body.enabled };
  }
  return {};
};

const view = FX.views.data(main);
await flush(); await flush();

// 1. #/data 顯示跳往 #/live 的「管理實時採集品種 →」連結
const liveLink = main.querySelector('a.history-live-manage[href="#/live"]');
assert.ok(liveLink, "data page has jump link to #/live");
assert.equal(text(liveLink), "管理實時採集品種 →");

// 2. 已開啟實時採集的 EURUSD 顯示極簡「實時採集中」標記
const eurArticle = main.querySelector('article.history-row[aria-label="EURUSD"]');
assert.ok(eurArticle && text(eurArticle).includes("實時採集中"));

// 3. 既有歷史切換按鈕（aria-label 與功能）完全不受影響
const addBtn = main.querySelector('button[aria-label="GBPUSD 加入自動更新"]');
assert.ok(addBtn, "existing GBPUSD history switch button retains aria-label");
addBtn.click();
await flush(); await flush();
assert.deepEqual(posts, [{ path: "/api/data/tracking", body: { symbol: "GBPUSD", enabled: true } }]);
const removeBtn = main.querySelector('button[aria-label="GBPUSD 移至離線"]');
assert.ok(removeBtn, "GBPUSD moved to active history updates cleanly");

view.destroy();
''');
