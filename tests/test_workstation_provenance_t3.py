"""T3 專項測試：工作站來源溯源、舊退役來源接替、設備連線、真倉掛載、快照與前端呈現。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd

from fx.bridge import status as bridge_status
from fx.live.mounts import MountStore
from fx.operations import manager_snapshot as ms
from fx.shadow.journal import Journal
from fx.web import feed_provenance as provenance
from fx.web.device_links import device_view
from fx.web.live_mounts import LiveMounts, workstation_of
from m6_dom import run_dom
from tests.test_bridge_receiver import SYMS
from tests.test_live_mounts import PIPES, TRADABLE, fake_holdout, fake_shadow, row

START = datetime(2023, 4, 3, 12, tzinfo=timezone.utc)
SYMBOL = "EURUSD"


def at(minute: int) -> str:
    return (START + timedelta(minutes=minute)).isoformat()


def _make_shadow(root, name, *, configured_source, rows, cursor, state="current"):
    journal = Journal(root / name)
    journal.create({"id": name, "strategy": "sample", "version": 1, "start": at(0), "source": configured_source,
                    "symbol": SYMBOL, "timeframe": "H1", "simulated": False}, b"offline fixture")
    st = {"state": state, "as_of": at(cursor), "last_bar_time": at(cursor - 1)}
    with journal.connect(write=True) as db:
        db.executemany("INSERT INTO bars VALUES (?, ?)",
                       [(pd.Timestamp(at(t)).value, json.dumps({"source": src})) for t, src in rows])
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (json.dumps(st),))
    return journal


def _write_master_day(master_dir, rows):
    path = master_dir / SYMBOL / "m1/day/2023-04-03.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"time": pd.Timestamp(at(t)), "source": src, "kind": kind}
                  for t, src, kind in rows]).to_parquet(path, index=False)


# ── 1. status.load_view：舊退役來源自動接替與工作站中文告警 ────────────────
def test_status_load_view_supersedes_offline_legacy_sources_when_workstations_active(tmp_path):
    # 週三開市時段
    now = datetime(2026, 3, 4, 12, 0, tzinfo=timezone.utc).timestamp()
    fresh = datetime.fromtimestamp(now - 2, timezone.utc).isoformat()
    old = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()
    state = {
        "running": True,
        "updated_at": fresh,
        "config": {"stale_after_s": 30},
        "sources": {
            "windows-office": {
                "workstation": "windows-office", "server": "FXCM-USDDemo02", "connected": True,
                "last_seen": fresh, "last_heartbeat": fresh,
                "server_switches": [{"at": fresh, "from_server": "FXCM-USDReal03", "to_server": "FXCM-USDDemo02"}],
                "symbols": {"EURUSD": {"last_bar": fresh}},
            },
            "windows-mt4": {
                "workstation": "windows-mt4", "server": "FXCM-USDDemo02", "connected": True,
                "last_seen": fresh, "last_heartbeat": fresh,
                "symbols": {"EURUSD": {"last_bar": fresh}},
            },
            "fxcm-usdreal03": {
                "server": "FXCM-USDReal03", "connected": True,
                "last_seen": old, "last_heartbeat": old,
                "symbols": {"EURUSD": {"last_bar": old}},
            },
            "fxcm-usddemo02": {
                "server": "FXCM-USDDemo02", "connected": True,
                "last_seen": old, "last_heartbeat": old,
                "symbols": {"EURUSD": {"last_bar": old}},
            },
        },
    }
    p = tmp_path / "status.json"
    p.write_text(json.dumps(state), encoding="utf-8")
    ws_map = {"fxcm-usdreal03": "windows-office", "fxcm-usddemo02": "windows-mt4"}
    view = bridge_status.load_view(p, SYMS, now=now, source_workstations=ws_map)
    assert view["level"] == "ok"
    assert view["attention"] == []
    assert [s["id"] for s in view["sources"]] == ["windows-mt4", "windows-office"]
    office = next(s for s in view["sources"] if s["id"] == "windows-office")
    assert office["workstation"] == "windows-office"
    assert len(office["server_switches"]) == 1


def test_status_load_view_workstation_offline_uses_friendly_name_and_keeps_legacy_compat(tmp_path):
    now = datetime(2026, 3, 4, 12, 0, tzinfo=timezone.utc).timestamp()
    fresh = datetime.fromtimestamp(now - 2, timezone.utc).isoformat()
    old = datetime.fromtimestamp(now - 300, timezone.utc).isoformat()
    p = tmp_path / "status.json"
    p.write_text(json.dumps({
        "running": True, "updated_at": fresh, "config": {"stale_after_s": 30},
        "sources": {
            "windows-office": {
                "workstation": "windows-office", "server": "FXCM-USDDemo02", "connected": True,
                "last_seen": old, "symbols": {"EURUSD": {"last_bar": old}},
            },
        },
    }), encoding="utf-8")
    view = bridge_status.load_view(p, SYMS, now=now)
    assert view["level"] == "warn"
    assert any(a["text"] == "EA 心跳逾時：辦公室工作站" for a in view["attention"])

    # 沒有工作站心跳時保留舊來源與告警。已登記才用設備名，未登記不猜歸屬。
    p.write_text(json.dumps({
        "running": True, "updated_at": fresh, "config": {"stale_after_s": 30},
        "sources": {
            "fxcm-usdreal03": {
                "server": "FXCM-USDReal03", "connected": True,
                "last_seen": old, "symbols": {"EURUSD": {"last_bar": old}},
            },
        },
    }), encoding="utf-8")
    legacy_view = bridge_status.load_view(p, SYMS, now=now,
                                          source_workstations={"fxcm-usdreal03": "windows-office"})
    assert legacy_view["level"] == "warn"
    assert [s["id"] for s in legacy_view["sources"]] == ["fxcm-usdreal03"]
    assert [a["text"] for a in legacy_view["attention"]] == ["EA 心跳逾時：辦公室工作站"]
    assert legacy_view["sources"][0]["server"] == "FXCM-USDReal03"
    unregistered = bridge_status.load_view(p, SYMS, now=now, source_workstations={})
    assert [a["text"] for a in unregistered["attention"]] == ["EA 心跳逾時：FXCM-USDReal03"]


# ── 2. feed_provenance：工作站主備、換登模擬帳戶不假告警、影子過渡期對齊 ────
def _ws_desk(tmp_path, monkeypatch, *, office_state="online", home_state="online"):
    shadow, master, edge = [tmp_path / n for n in ("shadow", "published", "edge")]
    for key, val in (("FX_SHADOW_DIR", shadow), ("FX_MASTER_DIR", master), ("FX_EDGE_PULL_DIR", edge)):
        monkeypatch.setenv(key, str(val))
    monkeypatch.setattr(provenance, "load_policy", lambda: {
        "symbols": [SYMBOL], "serve": {SYMBOL: True},
        "priority": ["windows-office", "windows-mt4", "fxcm-usdreal03", "fxcm-usddemo02"],
        "serve_as_source": "fxcm-usdreal03", "serve_as_sources": ["windows-office"],
    })
    monkeypatch.setattr(provenance, "load_routes", lambda: {})
    now = START + timedelta(minutes=12, seconds=10)
    bridge = {
        "running": True,
        "sources": [
            {"id": "windows-office", "workstation": "windows-office", "server": "FXCM-USDDemo02",
             "state": office_state, "symbols": [
                 {"symbol": SYMBOL, "last_bar": at(11 if office_state == "online" else 0), "session_status": "open"}]},
            {"id": "windows-mt4", "workstation": "windows-mt4", "server": "FXCM-USDDemo02",
             "state": home_state, "symbols": [
                 {"symbol": SYMBOL, "last_bar": at(11), "session_status": "open"}]},
        ],
    }
    console = SimpleNamespace(
        settings={
            "bridge": {"source_workstations": {"fxcm-usdreal03": "windows-office", "fxcm-usddemo02": "windows-mt4"}},
            "edge": {"pull": {"hosts": {"windows-office": {}, "windows-mt4": {}}}},
        },
        bridge_view=lambda: bridge,
    )
    server = SimpleNamespace(console=console, app=SimpleNamespace(data_dir=tmp_path))
    return SimpleNamespace(server=server, bridge=bridge, shadow=shadow, master=master, edge=edge, now=now)


def test_feed_provenance_workstation_primary_aligns_legacy_shadow_without_conflict_or_other_account(tmp_path, monkeypatch):
    desk = _ws_desk(tmp_path, monkeypatch, office_state="online", home_state="online")
    # 辦公室工作站剛登入 Demo02，Mac published 寫 windows-office，遠端未重部署影子帳本仍記 fxcm-usddemo02
    _write_master_day(desk.master, [(10, "windows-office", "bar"), (11, "windows-office", "bar")])
    _make_shadow(desk.shadow, "formal", configured_source="fxcm-usdreal03",
                 rows=[(10, "fxcm-usddemo02"), (11, "fxcm-usddemo02")], cursor=12)
    # 即使 gateway/latest.json 回報 FXCM-USDDemo02，也不得報 other_account
    gw = desk.edge / "windows-office" / "gateway" / "latest.json"
    gw.parent.mkdir(parents=True, exist_ok=True)
    gw.write_text(json.dumps({
        "workstation": "windows-office", "current": True, "server": "FXCM-USDDemo02",
        "at": at(12), "ea": {"last_book_at": at(12)},
    }), encoding="utf-8")

    rep = provenance.market_report(desk.server, now=desk.now)
    assert len(rep["routes"]) == 1
    row = rep["routes"][0]
    assert row["state"] == "primary"
    assert row["primary"] == "windows-office"
    assert row["current_source"] == "windows-office"
    assert row["reason"] is None
    assert row["account_source"] is None
    assert row["takeover_at"] is None
    assert row["differing_sources"] == []
    assert set(row["basis"]) == {"published", "shadow"}
    assert row["unverified_sources"] == ["fxcm-usddemo02"]


def test_feed_provenance_workstation_transition_first_60s_avoids_false_backup(tmp_path, monkeypatch):
    desk = _ws_desk(tmp_path, monkeypatch, office_state="online", home_state="online")
    # 剛重啟尚未跨過新分鐘，published 與 shadow 最新一根仍是切換前寫下的舊券商代號
    _write_master_day(desk.master, [(11, "fxcm-usddemo02", "bar")])
    _make_shadow(desk.shadow, "formal", configured_source="fxcm-usdreal03",
                 rows=[(11, "fxcm-usddemo02")], cursor=12)
    row = provenance.market_report(desk.server, now=desk.now)["routes"][0]
    # Both devices report Demo02. The old server-only receipt cannot identify the workstation.
    assert row["state"] == "unknown" and row["reason"] == "unverified_device"
    assert row["current_source"] is None and row["last_source"] is None
    assert row["unverified_sources"] == ["fxcm-usddemo02"]
    # A verified station on the old source itself is stronger evidence than a shared server name.
    desk.bridge["sources"].append({"id": "fxcm-usddemo02", "server": "FXCM-USDDemo02",
                                   "workstation": "windows-office", "state": "online"})
    row = provenance.market_report(desk.server, now=desk.now)["routes"][0]
    assert row["state"] == "primary" and row["current_source"] == "windows-office"
    assert row["reason"] is None and "unverified_sources" not in row


def test_feed_provenance_workstation_real_failover_reports_backup_and_heartbeat_timeout(tmp_path, monkeypatch):
    desk = _ws_desk(tmp_path, monkeypatch, office_state="offline", home_state="online")
    _write_master_day(desk.master, [(0, "windows-office", "bar"), (10, "windows-mt4", "bar"), (11, "windows-mt4", "bar")])
    _make_shadow(desk.shadow, "formal", configured_source="fxcm-usdreal03",
                 rows=[(0, "fxcm-usdreal03"), (10, "fxcm-usddemo02"), (11, "fxcm-usddemo02")], cursor=12)
    # 就算 gateway 記錄過 Demo02，工作站模式下也報 heartbeat_timeout 而非 other_account
    gw = desk.edge / "windows-office" / "gateway" / "latest.json"
    gw.parent.mkdir(parents=True, exist_ok=True)
    gw.write_text(json.dumps({
        "workstation": "windows-office", "current": True, "server": "FXCM-USDDemo02",
        "at": at(12), "ea": {"last_book_at": at(12)},
    }), encoding="utf-8")

    row = provenance.market_report(desk.server, now=desk.now)["routes"][0]
    assert row["state"] == "backup"
    assert row["current_source"] == "windows-mt4"
    assert row["reason"] == "heartbeat_timeout"
    assert row["account_source"] is None


def test_feed_provenance_workstation_genuine_conflict_still_detected(tmp_path, monkeypatch):
    desk = _ws_desk(tmp_path, monkeypatch, office_state="online", home_state="online")
    _write_master_day(desk.master, [(11, "windows-office", "bar")])
    _make_shadow(desk.shadow, "formal", configured_source="windows-office",
                 rows=[(11, "windows-mt4")], cursor=12)
    row = provenance.market_report(desk.server, now=desk.now)["routes"][0]
    assert row["state"] == "conflict"
    assert row["current_source"] is None


# ── 3. device_links：工作站鍵合併 bridge 心跳 ───────────────────────────────
def test_legacy_quote_requires_device_evidence_and_preserves_terminal_identity():
    from fx.bridge.livestore import source_id
    host, server = "windows-office", "FXCM-USDDemo02"
    key = source_id(server)
    rows = {host: {"server": server, "workstation": host, "state": "online"}}
    # An online MT4 alone cannot identify the device behind a server-only receipt.
    assert provenance._legacy_hosts(rows, {host}, {})[key] is None
    registry = {}
    for terminal in ("east", "west"):
        rows[source_id(host, terminal)] = dict(rows[host], instance=terminal)
        registry[source_id(server, terminal)] = host
    mapping = provenance._legacy_hosts(rows, {host}, registry)
    assert {mapping[k] for k in registry} == {source_id(host, t) for t in ("east", "west")}


def test_device_links_merges_workstation_keyed_bridge_heartbeat(tmp_path):
    now = START + timedelta(minutes=12, seconds=5)
    edge = tmp_path / "edge"
    (edge / "windows-office").mkdir(parents=True)
    settings = {
        "bridge": {"heartbeat_s": 10, "source_workstations": {"fxcm-usdreal03": "windows-office"}},
        "edge": {"pull": {"hosts": {"windows-office": {}}}},
    }
    bridge = {
        "sources": [{
            "id": "windows-office", "workstation": "windows-office", "server": "FXCM-USDDemo02",
            "last_heartbeat": at(12), "connected": True, "session_status": "open",
        }],
    }
    server = SimpleNamespace(console=SimpleNamespace(git_root=tmp_path), research=None)
    res = device_view(server, settings, edge, bridge, now, lambda *_: False)
    office = next(d for d in res["devices"] if d["id"] == "windows-office")
    assert office["feed"] == "normal"
    assert office["station"] == "normal"
    assert office["interfaces"] == [{"source": "windows-office", "terminal": "", "state": "normal", "reason": "online"}]


# ── 4. live_mounts：工作站 ID 識別與舊掛載平滑去重 ──────────────────────────
def test_live_mounts_workstation_id_and_legacy_mount_dedup(tmp_path):
    assert workstation_of("windows-office", {}) == "windows-office"
    assert workstation_of("windows-office-i-abc123", {}) == "windows-office"
    assert workstation_of("windows-mt4", {}) == "windows-mt4"

    store = MountStore(tmp_path / "mounts")
    store.mount(account="fxcm-usdreal03", server="FXCM-USDReal03", workstation="windows-office",
                strategy="good", version=2, symbol="EURUSD", timeframe="H1", shadow_pipelines=["p-good"])
    console = SimpleNamespace(
        bridge_view=lambda: {"sources": [
            {"id": "windows-office", "workstation": "windows-office", "server": "FXCM-USDReal03",
             "state": "online", "state_label": "EA 在線"},
        ]},
        strategy_dir=lambda code: code,
        _read_strategy=lambda d, *_, **__: row(d),
    )
    lm = LiveMounts(console, store, root=tmp_path, pipelines_fn=lambda: PIPES,
                    tradable_fn=lambda: TRADABLE, workstations_fn=lambda: {},
                    holdout_fn=fake_holdout, shadow_fn=fake_shadow)
    accounts = lm.accounts()
    assert len(accounts) == 1
    assert accounts[0]["id"] == "windows-office"
    assert accounts[0]["workstation"] == "windows-office"
    assert accounts[0]["workstation_label"] == "辦公室工作站"
    assert accounts[0]["n_mounts"] == 1
    _, ov = lm.overview("windows-office")
    assert [m["strategy"] for m in ov["mounts"]] == ["good"]
    good_cand = next(c for c in ov["candidates"] if c["strategy"] == "good")
    assert good_cand["mounted"] is True


# ── 5. manager_snapshot：主 K 線卡頓、_pull_steps 與 _relay_source ──────────
def test_manager_snapshot_master_stall_pull_steps_and_relay_workstation(tmp_path, monkeypatch):
    # _master_stall_texts 查 priority 裡的工作站來源（直接複用專案真實 master_bars.yaml 驗證解析）
    from fx.data import config
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "master_bars.yaml").write_text(
        (config.ROOT / "config" / "master_bars.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    mdir = tmp_path / "data" / "master" / "EURUSD"
    mdir.mkdir(parents=True)
    (mdir / "status.json").write_text(json.dumps({
        "frontier": "2026-12-18T00:00:00Z", "waiting": {"reason": "等待缺口確認"},
    }), encoding="utf-8")
    monkeypatch.setenv("FX_MASTER_DIR", str(tmp_path / "data" / "master"))
    texts = ms._master_stall_texts(tmp_path, {
        "windows-office": {"symbols": {"EURUSD": {"last_bar": "2026-12-18T00:30:00Z"}}},
    })
    assert len(texts) == 1 and "主 K 線 EURUSD 停在" in texts[0]

    # _pull_steps 帶工作站 source_id 顯示工作站中文名；無 source_id 維持舊輸出
    rows = ms._pull_steps({"steps": [
        {"id": "fxcm_real03", "state": "fresh",
         "result": {"state": "fresh", "source_id": "windows-office", "source_empty_gaps": [{"minutes": 12}]}},
        {"id": "fxcm_demo02", "state": "fresh",
         "result": {"state": "fresh", "source_empty_gaps": [{"minutes": 8}]}},
    ]})
    assert "辦公室工作站：12 分鐘券商無報價，已記錄" in rows[0]["detail"]
    assert "Demo02：8 分鐘券商無報價，已記錄" in rows[1]["detail"]

    # _relay_source 直接支援工作站 key
    now = time.time()
    fresh = datetime.fromtimestamp(now - 3, timezone.utc).isoformat()
    src = ms._relay_source(
        {"windows-office": {"workstation": "windows-office", "server": "FXCM-USDDemo02",
                            "last_heartbeat": fresh, "connected": True}},
        {}, "windows-office", "FXCM-USDReal03",
    )
    assert src is not None and src["server"] == "FXCM-USDDemo02"


# ── 6. 前端 DOM：工作站友善名稱（頂欄燈、#/live、feed_provenance、#/data） ──
def test_frontend_workstation_labels_dom():
    run_dom("common.js", "feed_provenance.js", "live.js", "data.js", code=r"""
assert.equal(FX.workstationLabel("windows-office"), "辦公室工作站");
assert.equal(FX.workstationLabel("windows-mt4"), "家用工作站");
assert.equal(FX.workstationLabel("windows-office-i-abc"), "辦公室工作站");
assert.equal(FX.workstationLabel("fxcm-usdreal03"), null);
assert.equal(FX.sourceLabel({ id: "windows-office", workstation: "windows-office", server: "FXCM-USDDemo02" }, true),
  "辦公室工作站（FXCM-USDDemo02）");
assert.equal(FX.sourceLabel("fxcm-usdreal03"), "fxcm-usdreal03");
assert.equal(FX.sourceLabel({workstation: "desk-3", server: "FXCM-USDDemo02"}), "desk-3");
assert.equal(FX.sourceLabel({workstation: "desk-3", server: "FXCM-USDReal03", instance: "terminal-2"}), "desk-3 · terminal-2");

// feed_provenance 轉換工作站名稱
const feedNode = FX.marketFeed({
  routes: [{ symbol: "EURUSD", primary: "windows-office", state: "primary",
    current_source: "windows-office", last_source: "windows-office",
    last_bar_at: "2026-12-18T00:10:00Z", basis: ["published"] }],
  partial: false,
});
assert.ok(text(feedNode).includes("主來源 辦公室工作站 · 目前實際來源 辦公室工作站"));
assert.ok(text(feedNode).includes("最後採用 辦公室工作站"));

// #/live 呈現工作站名稱、當前伺服器與切換紀錄
const stamp = "2026-12-18T00:10:00Z";
FX.setTitle = () => {};
FX.get = async (path) => {
  if (path === "/api/live") {
    return {
      running: true, listen: "http://127.0.0.1:8790", started_at: stamp,
      pip: { EURUSD: 0.0001 }, config: { clock_skew_warn_s: 120 }, rejects: { count: 0, recent: [] }, unmapped: {},
      market_feed: { routes: [{ symbol: "EURUSD", primary: "windows-office", state: "primary", current_source: "windows-office" }], partial: false },
      sources: [
        { id: "windows-office", workstation: "windows-office", server: "FXCM-USDDemo02", company: "FXCM",
          ea: "1.0", state: "online", state_label: "EA 在線", age_s: 2, last_heartbeat: stamp, first_seen: stamp,
          server_switches: [{ at: stamp, from_server: "FXCM-USDReal03", to_server: "FXCM-USDDemo02" }],
          offset: { label: "UTC+2", segments: [] }, rejects: { count: 0, recent: [] },
          symbols: [{ symbol: "EURUSD", session_status: "open", last_bar: stamp, delay_now_s: 5, level: "ok",
            spread_now: 8, point: 0.00001, today: { bars: 10, live: 10, backfill: 0, gaps: [] }, counts: {} }] },
        { id: "windows-mt4", workstation: "windows-mt4", server: "FXCM-USDDemo02", company: "FXCM",
          ea: "1.0", state: "online", state_label: "EA 在線", age_s: 3, last_heartbeat: stamp, first_seen: stamp,
          server_switches: [], offset: { label: "UTC+2", segments: [] }, rejects: { count: 0, recent: [] },
          symbols: [{ symbol: "EURUSD", session_status: "open", last_bar: stamp, delay_now_s: 5, level: "ok",
            spread_now: 9, point: 0.00001, today: { bars: 10, live: 10, backfill: 0, gaps: [] }, counts: {} }] },
      ],
    };
  }
  return {};
};
const host = document.createElement("main");
document.body.append(host);
const view = FX.views.live(host);
await flush();
const summaryText = text(host.querySelector(".live-health"));
assert.ok(summaryText.includes("辦公室工作站"), summaryText);
assert.ok(!summaryText.includes("FXCM-USDDemo02"), summaryText);
const panels = [...host.querySelectorAll(".live-source-panel")].map(text);
assert.ok(panels[0].includes("來源 · 辦公室工作站 · FXCM-USDDemo02"), panels[0]);
assert.ok(panels[0].includes("最近切換券商伺服器：FXCM-USDReal03 → FXCM-USDDemo02"), panels[0]);
assert.ok(panels[1].includes("來源 · 家用工作站 · FXCM-USDDemo02"), panels[1]);
const chartBtns = [...host.querySelectorAll(".seg-btns button")].map((b) => b.textContent);
assert.deepEqual(chartBtns, ["EURUSD · 辦公室工作站", "EURUSD · 家用工作站"]);
view.destroy();
host.remove();

// #/data 工作站來源 quote() 與 stepLabels
const dataHost = document.createElement("main");
document.body.append(dataHost);
FX.get = async (path) => {
  if (path === "/api/data") {
    return {
      symbols: { EURUSD: { pip_size: 0.0001 } }, timeframes: ["M1"], segments: {}, commands: [],
      market_feed: { routes: [{ symbol: "EURUSD", primary: "windows-office", state: "primary", current_source: "windows-office" }], partial: false },
      coverage: { EURUSD: { state: "latest", last_closed: stamp } },
      inventory: { EURUSD: { M1: { files: 1, years: [2026], rows: 100, sources: {}, segments: {} } } },
      pull: { state: "completed", steps: [{ id: "fxcm_demo02", state: "fresh" }, { id: "fxcm_real03", state: "fresh" }] },
    };
  }
  if (path === "/api/data/quality") return { state: "idle", stale: false, result: { symbols: { EURUSD: { years: { "2026": { rows: 100 } }, segments: {}, pip_size: 0.0001, issues: [] } } } };
  if (path === "/api/data/spread-reports") return { reports: [] };
  return {};
};
const dView = FX.views.data(dataHost);
await flush(); await flush();
assert.ok(text(dataHost).includes("辦公室工作站"), text(dataHost));
assert.ok(text(dataHost).includes("家用工作站 · 已是最新"), text(dataHost));
assert.ok(text(dataHost).includes("辦公室工作站 · 已是最新"), text(dataHost));
dView.destroy();
dataHost.remove();
""")
