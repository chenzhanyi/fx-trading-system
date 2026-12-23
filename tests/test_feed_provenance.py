"""Read-only feed provenance using synthetic, pre-holdout minutes and local workstation receipts."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.live.mounts import MountStore
from fx.shadow.journal import Journal
from fx.shadow.source_history import source_history
from fx.web import feed_provenance as provenance
from fx.web.live_mounts import LiveMounts
from fx.web.server import Handler

PRIMARY = "fxcm-usdreal03"
BACKUP = "fxcm-usddemo02"
START = datetime(2023, 4, 3, 12, tzinfo=timezone.utc)
SYMBOL = "EURUSD"


def at(minute):
    return (START + timedelta(minutes=minute)).isoformat()


def bars(journal, rows, cursor, *, state="current"):
    status = {"state": state, "as_of": at(cursor), "last_bar_time": at(cursor - 1)}
    with journal.connect(write=True) as db:
        db.executemany("INSERT INTO bars VALUES (?, ?)",
                       [(pd.Timestamp(at(t)).value, json.dumps({"source": source})) for t, source in rows])
        db.execute("UPDATE pipeline SET status=? WHERE id=1", (json.dumps(status),))


def lane(root, name="formal", *, rows=(), cursor=0, simulated=False, version=1, state="current"):
    journal = Journal(root / name)
    journal.create({"id": name, "strategy": "sample", "version": version, "start": at(0), "source": PRIMARY,
                    "symbol": SYMBOL, "timeframe": "H1", "simulated": simulated}, b"offline fixture")
    bars(journal, rows, cursor, state=state)
    return journal


def files(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    shadow, master, edge = [tmp_path / n for n in ("shadow", "published", "edge")]
    for key, val in (("FX_SHADOW_DIR", shadow), ("FX_MASTER_DIR", master), ("FX_EDGE_PULL_DIR", edge)):
        monkeypatch.setenv(key, str(val))
    monkeypatch.setattr(provenance, "load_policy",
                        lambda: {"symbols": [SYMBOL], "serve": {SYMBOL: True}, "priority": [PRIMARY, BACKUP]})
    monkeypatch.setattr(provenance, "load_routes", lambda: {})
    monkeypatch.setattr("fx.shadow.pause_status.load", lambda _root: {"by_pipeline": {}})
    now = START + timedelta(minutes=12, seconds=10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(provenance, "datetime", Clock)
    primary = {"id": PRIMARY, "state": "offline", "symbols": [
        {"symbol": SYMBOL, "last_bar": at(0), "session_status": "open"}]}
    bridge = {"running": True, "sources": [primary, {"id": BACKUP, "state": "online", "symbols": []}]}
    console = SimpleNamespace(settings={"bridge": {"source_workstations": {
        PRIMARY: "office", BACKUP: "home"}}}, bridge_view=lambda: bridge, live=lambda: (200, bridge),
        overview=lambda: (200, {"live": bridge}), data=lambda: (200, {}))
    server = SimpleNamespace(console=console, app=SimpleNamespace(data_dir=tmp_path, shadow_root=shadow,
                             runs_dir=tmp_path / "runs"), jobs=None, offnetwork_visibility=lambda: {})
    request = Handler.__new__(Handler)
    request.server = server
    return SimpleNamespace(bridge=bridge, primary=primary, now=now, master=master, shadow=shadow,
                           edge=edge, server=server, request=request)


def receipt(desk, host="office", **changes):
    record = {"workstation": host, "current": True, "server": "FXCM-USDDemo02", "at": at(12),
              "ea": {"last_book_at": at(12)}, **changes}
    path = desk.edge / host / "gateway" / "latest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))


def master_day(desk, rows):
    path = desk.master / SYMBOL / "m1/day/2023-04-03.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"time": pd.Timestamp(at(t)), "source": source, "kind": kind}
                  for t, source, kind in rows]).to_parquet(path, index=False)


def market(desk):
    result = provenance.market_report(desk.server)
    assert len(result["routes"]) == 1
    return result["routes"][0]


def test_first_backup_needs_no_switch_log_and_all_pages_use_adopted_minutes(desk):
    lane(desk.shadow, rows=[(-1, PRIMARY), (0, PRIMARY), (8, BACKUP), (9, BACKUP), (11, BACKUP)], cursor=12)
    receipt(desk)
    expected = market(desk)
    assert expected == {"symbol": SYMBOL, "primary": PRIMARY, "current_source": BACKUP, "last_source": BACKUP,
                        "state": "backup", "reason": "other_account", "account_source": BACKUP,
                        "last_bar_at": at(11), "takeover_at": at(8), "stopped_at": at(1),
                        "primary_last_bar_at": at(0), "basis": ["shadow"], "differing_sources": []}
    for route in ("/api/live", "/api/data", "/api/overview", "/api/projection/shadow"):
        status, body = desk.request._api("GET", route, {})
        assert status == 200 and body["market_feed"]["routes"] == [expected]
    status, detail = desk.request._api("GET", "/api/shadow/formal", {})
    assert status == 200 and detail["source_evidence"]["total_minutes"] == 4
    assert [(i["start"], i["end_exclusive"]) for i in detail["source_evidence"]["backup_intervals"]] == [
        (at(8), at(10)), (at(11), at(12))]


@pytest.mark.parametrize("changes", [{"workstation": "home"}, {"current": False}, {"at": at(0)},
                                     {"ea": {"last_book_at": at(0)}}, {"ea": {}}, {"at": at(20)}])
def test_stale_wrong_or_missing_account_cannot_explain_an_outage(desk, changes):
    # A fresh backup at another workstation never establishes what the office terminal logged into.
    receipt(desk, host="home")
    receipt(desk, **changes)
    master_day(desk, [(0, PRIMARY, "bar"), (10, BACKUP, "bar"), (11, BACKUP, "bar")])
    row = market(desk)
    assert (row["state"], row["reason"], row["account_source"], row["basis"]) == (
        "backup", "heartbeat_timeout", None, ["published"])
    desk.primary["state"] = "broker_down"
    assert market(desk)["reason"] == "broker_disconnected"


def test_missing_recent_adoption_never_promotes_receiving_backup_to_current(desk):
    receipt(desk)
    lane(desk.shadow, rows=[(0, PRIMARY), (1, BACKUP)], cursor=2)
    lane(desk.shadow, "simulated", rows=[(11, BACKUP)], cursor=12, simulated=True)
    assert market(desk)["current_source"] is None
    assert market(desk)["state"] == "stale"
    master_day(desk, [(8, BACKUP, "bar"), (9, None, "empty"), (11, PRIMARY, "bar")])
    assert (market(desk)["state"], market(desk)["takeover_at"], market(desk)["reason"]) == ("primary", None, None)
    desk.primary["symbols"][0]["session_status"] = "closed"
    assert market(desk)["state"] == "closed" and market(desk)["current_source"] is None


def test_shadow_and_published_disagreement_and_minute_selection(desk):
    receipt(desk)
    master_day(desk, [(10, PRIMARY, "bar"), (11, PRIMARY, "bar")])
    lane(desk.shadow, rows=[(10, BACKUP), (11, BACKUP)], cursor=12)
    conflict = market(desk)
    assert conflict["state"] == "conflict" and conflict["current_source"] is None
    assert {r["source"] for r in conflict["differing_sources"]} == {PRIMARY, BACKUP}
    master_day(desk, [(9, PRIMARY, "bar"), (10, BACKUP, "bar"), (11, BACKUP, "bar")])
    desk.primary.update(state="online")
    desk.primary["symbols"][0]["last_bar"] = at(11)
    view = market(desk)
    assert (view["state"], view["current_source"], view["reason"], view["stopped_at"]) == (
        "backup", BACKUP, "primary_not_selected", None)


def test_committed_sources_count_missing_split_gaps_and_never_touch_ledger(desk, tmp_path):
    j = lane(desk.shadow, rows=[(-2, BACKUP), (0, PRIMARY), (1, BACKUP), (2, BACKUP),
                                (3, None), (4, BACKUP), (6, BACKUP), (7, "third"), (8, PRIMARY)],
             cursor=8)
    frozen = tmp_path / "frozen-cost"
    frozen.write_bytes(b"untouched")
    with closing(sqlite3.connect(j.path)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE pipeline SET status=? WHERE id=1",
                       (json.dumps({"state": "current", "as_of": at(8), "last_bar_time": at(7)}),))
        writer.commit()
        before = files(tmp_path)
        history = source_history(desk.shadow, "formal")
        assert before == files(tmp_path)
    assert [(r["source"], r["minutes"]) for r in history["sources"]] == [
        (BACKUP, 4), (None, 1), (PRIMARY, 1), ("third", 1)]
    assert sum(r["share"] for r in history["sources"]) == pytest.approx(1)
    assert [(r["start"], r["end_exclusive"], r["minutes"]) for r in history["backup_intervals"]] == [
        (at(1), at(3), 2), (at(4), at(5), 1), (at(6), at(7), 1), (at(7), at(8), 1)]
    assert frozen.read_bytes() == b"untouched"
    bars(j, [], 9)
    assert source_history(desk.shadow, "formal")["total_minutes"] == 8


@pytest.mark.parametrize("passed", [False, True])
def test_strategy_qualification_uses_its_proven_pipeline_cursor_and_never_changes_verdict(desk, tmp_path, passed):
    from test_live_mounts import row

    lane(desk.shadow, rows=[(0, PRIMARY), (1, BACKUP), (2, BACKUP), (3, PRIMARY)], cursor=4)
    lane(desk.shadow, "old", rows=[(0, BACKUP)], cursor=1, version=2)
    calls = []
    proof = {"shadow_pipeline": "formal", "shadow_as_of": at(3)} if passed else None

    def qualify(code, version):
        calls.append((code, version))
        return {"passed": passed, "proof": proof, "detail": "影子門檻結論"}

    console = SimpleNamespace(strategy_dir=lambda code: code, bridge_view=lambda: desk.bridge,
                              _read_strategy=lambda *_, **__: row("sample", version=1))
    mounts = LiveMounts(console, MountStore(tmp_path / "mounts"), root=tmp_path,
                        pipelines_fn=lambda: [{"id": n, "strategy": "sample", "version": v}
                                              for n, v in (("formal", 1), ("old", 2))],
                        tradable_fn=lambda: {SYMBOL}, workstations_fn=lambda: {},
                        holdout_fn=lambda *_: {"passed": True}, shadow_fn=qualify)
    desk.server.live_mounts = mounts
    normal = mounts.strategy_view("sample")[1]
    calls.clear()
    status, enriched = desk.request._api("GET", "/api/live-mounts/strategy/sample", {})
    assert status == 200 and enriched["eligible"] is normal["eligible"] is passed
    assert calls == [("sample", 1)]
    assert enriched["reasons"] == normal["reasons"]
    assert [c["ok"] for c in enriched["checks"]] == [c["ok"] for c in normal["checks"]]
    report, = enriched["shadow_source_evidence"]["pipelines"]
    assert report["id"] == "formal" and report["total_minutes"] == (3 if passed else 4)
    assert enriched["shadow_source_evidence"]["proof_as_of"] == (at(3) if passed else None)
    assert "行情來源占比" in next(c["detail"] for c in enriched["checks"] if c["key"] == "shadow")
    assert mounts._judge_kw["shadow_fn"] is qualify

def test_console_pages_render_real_read_responses_and_keep_backup_periods_expanded(desk):
    from m6_dom import run_dom

    lane(desk.shadow, rows=[(0, PRIMARY), (10, BACKUP), (11, BACKUP)], cursor=12)
    receipt(desk)
    body = desk.request._api("GET", "/api/shadow/formal", {})[1]
    report = market(desk)
    # The three minute rows above hold only source metadata, no price is needed to render this evidence.
    run_dom("common.js", "feed_provenance.js", "overview.js", "data.js", "live.js", "shadow.js", code=r"""
const report = { routes: [MARKET], partial: false }, detail = DETAIL;
detail.config.spec = { digits: 5 }; detail.config.initial_balance = 1000;
const live = { running:true, config:{}, sources:[], rejects:{}, settings:{}, market_feed:report };
const overview = { now:detail.status.as_of, attention:[], roadmap:{stages:[]}, data:{}, segments:{},
  gen:{enabled:false}, strategies:{total:0,lifecycle:["passed","eliminated","frozen"].map(key=>({key,label:key,n:0}))},
  usage:{holdout:{count:0},validation:{count:0}}, recent:{runs:[],screens:[],gen:[]}, live, market_feed:report };
const routes = { "/api/overview": overview, "/api/projection/overview":{panels:{}},
  "/api/live":live, "/api/data":{segments:{},inventory:{},commands:[],market_feed:report},
  "/api/data/spread-reports":{reports:[]}, "/api/data/quality":{state:"idle",result:null},
  "/api/shadow":[detail], "/api/shadow/formal":detail, "/api/projection/shadow":{panels:{},market_feed:report},
  "/api/shadow/_auto":null, "/api/shadow/workers":null };
let posted = 0;
FX.setTitle = () => {}; FX.post = async () => { posted++; };
FX.get = async path => routes[path];
for (const [page, name] of [["overview"], ["data"], ["live"], ["shadow"], ["shadow","formal"]]) {
  const host = document.createElement("main"); document.body.append(host);
  const view = FX.views[page](host, name);
  await flush();
  const panel = host.querySelector(".market-feed-status");
  assert.ok(panel, page + " " + text(host));
  assert.match(text(panel), /備援接手/);
  assert.match(text(panel), /目前實際來源 fxcm-usddemo02/);
  assert.match(text(panel), /工作站回報的券商伺服器與原來源不同/);
  assert.doesNotMatch(text(panel), /登入了別的帳戶/);
  assert.ok(text(panel).includes("主來源停供起點 " + FX.fmtTime(report.routes[0].stopped_at)));
  assert.equal(panel.querySelector(".badge.warn").textContent, "備援接手");
  if (name) {
    const history = host.querySelector(".shadow-source-history");
    assert.match(text(history), /fxcm-usddemo02 · 66.7%（2 根）/);
    const dates = history.querySelector("details");
    dates.open = true;
    assert.ok(text(dates).includes(FX.fmtTime(detail.source_evidence.backup_intervals[0].end_exclusive)));
    await advance(6000); await flush();
    assert.equal(host.querySelector(".shadow-source-history details").open, true);
  }
  view.destroy(); host.remove();
}
assert.equal(posted, 0);
""".replace("MARKET", json.dumps(report)).replace("DETAIL", json.dumps(body)))


def test_data_receipt_filters_unconfigured_future_and_separates_adoption(desk, monkeypatch):
    lane(desk.shadow, rows=[(8, PRIMARY)], cursor=9)
    desk.bridge["sources"].append({"id": "unknown", "symbols": [{"symbol": SYMBOL, "last_bar": at(11)}]})
    desk.bridge["sources"][1]["symbols"] = [{"symbol": SYMBOL, "last_bar": at(10)},
                                           {"symbol": SYMBOL, "last_bar": at(12)}]
    monkeypatch.setattr(provenance, "_drill_paused", lambda *args: True)
    current = provenance.data_report(desk.server)
    assert current["market_feed"] == provenance.market_report(desk.server)
    r = current["receipts"][SYMBOL]
    assert r == {"received_close": at(11), "adopted_close": at(9), "drill_paused": False,
                 "by_source": {PRIMARY: at(1), BACKUP: at(11)}}
    late = provenance.data_report(desk.server, now=START + timedelta(hours=1))
    assert late["receipts"][SYMBOL]["drill_paused"] is True


def test_data_receipt_does_not_trust_a_stale_pause_marker(desk):
    directory = desk.edge / "office"
    directory.mkdir(parents=True)
    (directory / "pull_status.json").write_text(json.dumps(
        {"host": "office", "outage_drill_version": 1, "state": "drill_paused", "cursor_seq": 1}))
    assert not provenance.data_report(desk.server)["receipts"][SYMBOL]["drill_paused"]


def test_data_links_use_separate_fresh_station_and_broker_evidence(desk, monkeypatch):
    workers = [{"id": "office", "state": "ready", "last_checked": at(12)},
               {"id": "home", "state": "ready", "last_checked": at(12)}]
    desk.server.research = SimpleNamespace(snapshot=lambda: {"available": True, "workers": workers})
    monkeypatch.setattr(provenance, "_drill_paused", lambda edge, host, now: host == "office")
    desk.bridge["sources"][1].update(state="offline", session_status="open")
    links = provenance.data_report(desk.server)["connections"]
    assert [(i["id"], i["station"], i["feed"]) for i in links["devices"]] == [
        ("office", "normal", "paused"), ("home", "normal", "unknown")]
    workers[0]["last_checked"] = at(0)
    workers[1]["state"] = "offline"
    desk.bridge["sources"][1]["session_status"] = "closed"
    links = provenance.data_report(desk.server)["connections"]
    assert [i["station"] for i in links["devices"]] == ["unknown", "error"]


def test_dispatch_timeout_keeps_heartbeat_evidence_local_to_the_reporting_device(desk):
    workers = [{"id": host, "state": "offline", "error": "ssh_failed", "last_checked": at(12)}
               for host in ("office", "home")]
    desk.server.research = SimpleNamespace(snapshot=lambda: {"available": True, "workers": workers})
    desk.bridge["sources"] = [
        {"id": host, "workstation": host, "server": "Same-Demo", "last_heartbeat": at(minute), "connected": True}
        for host, minute in (("office", 11), ("home", 12))]

    def evidence(now):
        rows = provenance.data_report(desk.server, now=now)["connections"]["devices"]
        return {r["id"]: (r["station"], r["interfaces"][0]["reason"]) for r in rows}

    assert evidence(desk.now) == {"office": ("error", "expired"), "home": ("error", "online")}
    desk.bridge["sources"][1]["connected"] = False
    assert evidence(desk.now)["home"] == ("error", "broker_down")
    assert evidence(desk.now + timedelta(seconds=21))["home"] == ("error", "expired")


@pytest.mark.parametrize("market, expected", [
    ("receiver_stopped", "receiver_stopped"), ("mt4_stopped", "mt4_stopped"),
    ("listening", "waiting_ea"), ("unknown", "unknown"), ("normal", "unknown"), ("reconnecting", "unknown"),
])
def test_home_receiver_distinguishes_station_receiver_and_mt4(desk, market, expected):
    desk.server.console.settings["edge"] = {"pull": {"hosts": {"home": {"market_only": True}}}}
    worker = {"id": "home", "state": "ready", "last_checked": at(12)}
    desk.server.research = SimpleNamespace(snapshot=lambda: {"available": True, "workers": [worker]})
    directory = desk.edge / "home"
    directory.mkdir(parents=True)
    report = {"host": "home", "state": "connected", "market_at": at(12), "market": market}

    def row(**changes):
        (directory / "pull_status.json").write_text(json.dumps({**report, **changes}))
        links = provenance.data_report(desk.server)["connections"]["devices"]
        home = next(d for d in links if d["id"] == "home")
        assert home["station"] == "normal" and not home["interfaces"]
        return home["feed"]

    assert row() == expected
    assert row(host="office") == "unknown"
    assert row(market_at=at(10)) == "unknown"
    assert row(market_at=at(13)) == "unknown"
    assert row(state="backoff") == "unknown"
    assert row(state="backoff", updated_at=at(12)) == "link_down"
    assert row(state="backoff", updated_at=at(10)) == "unknown"
    (directory / "alarm.json").write_text("{}")
    assert row() == "error"


def test_reconnecting_requires_recent_contact_and_active_backoff(desk):
    desk.server.console.settings["edge"] = {"pull": {"hosts": {"home": {}}}}
    directory = desk.edge / "home"
    directory.mkdir(parents=True)
    recent = (desk.now - timedelta(seconds=60)).isoformat()
    report = {"host": "home", "state": "backoff", "updated_at": at(12), "last_contact": recent}

    def feed(**changes):
        (directory / "pull_status.json").write_text(json.dumps({**report, **changes}))
        rows = provenance.data_report(desk.server)["connections"]["devices"]
        return next(r["feed"] for r in rows if r["id"] == "home")

    assert feed() == "reconnecting"
    assert feed(host="office") == "unknown"
    assert feed(updated_at=at(11)) == "unknown"
    assert feed(updated_at=at(13)) == "unknown"
    assert feed(state="alarm") == feed(state="stopped") == "link_down"
    for contact in (None, "invalid", at(11), desk.now.isoformat(), at(13)):
        assert feed(last_contact=contact) == "link_down"


def test_pull_contact_proves_only_the_reporting_device_is_online(desk):
    desk.server.console.settings["edge"] = {"pull": {"hosts": {"home": {}, "office": {}}}}
    workers = [{"id": host, "state": "offline", "last_checked": at(12)} for host in ("home", "office")]
    desk.server.research = SimpleNamespace(snapshot=lambda: {"available": True, "workers": workers})
    directory = desk.edge / "home"
    directory.mkdir(parents=True)
    report = {"host": "home", "state": "connected", "updated_at": at(12), "last_contact": at(12)}

    def online(**changes):
        (directory / "pull_status.json").write_text(json.dumps({**report, **changes}))
        rows = provenance.data_report(desk.server)["connections"]["devices"]
        assert all(r["station"] == "error" for r in rows)  # 派工資格不變
        return [(r["id"], r["feed"]) for r in rows if r.get("pull_connected")]

    assert online() == [("home", "unknown")]
    assert not online(host="office")
    assert not online(updated_at=at(13))
    assert not online(last_contact=at(11))
    assert not online(last_contact=desk.now.isoformat())
    assert not online(state="backoff")
    assert not online(state="alarm")
    desk.bridge["sources"] = [{"id": "home", "last_heartbeat": at(11), "connected": True}]
    assert online(market="listening", market_at=at(12)) == [("home", "error")]


def test_device_link_replaces_previous_login_and_keeps_devices_separate(desk, tmp_path, monkeypatch):
    import base64
    from fx.bridge import sshrelay
    from fx.data import config
    from fx.edge import outbox

    desk.server.console.git_root = tmp_path
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(sshrelay, "time", SimpleNamespace(time=lambda: desk.now.timestamp()))
    edge = desk.edge / "office"
    (edge / "outbox").mkdir(parents=True)
    desk.server.console.settings["edge"] = {"pull": {"hosts": {"office": {}}}}
    def body(server, up, terminal=""):
        return base64.b64encode(json.dumps({"source": {"server": server, "instance": terminal},
                                            "connected": up}).encode()).decode()
    def record(seq, prev, server, up):
        row = {"seq": seq, "prev": prev, "kind": "heartbeat", "path": "/bridge/v1/heartbeat",
               "at": at(12), "body": body(server, up)}
        row["h"] = outbox.record_hash(prev, row)
        return row
    previous = record(1, outbox.GENESIS, "Old-Demo", False)
    latest = record(2, previous["h"], "Broker-Real", True)
    path = edge / "outbox" / "outbox-20230403.jsonl"
    path.write_bytes(outbox.encode_line(previous) + outbox.encode_line(latest))
    outbox.atomic_write_json(edge / "cursor.json", {"h": latest["h"], "seq": 2})
    def read(now=None):
        devices = provenance.data_report(desk.server, now=now)["connections"]["devices"]
        assert [d["id"] for d in devices] == ["office", "home"]
        return devices

    sshrelay._record_market_heartbeat("home", {"body": body("Previous-Demo", True), "token": "not-for-display"})
    sshrelay._record_market_heartbeat("home", {"body": body("Broker-Real", False)})
    office, home = read()
    assert [d["feed"] for d in (office, home)] == ["normal", "error"]
    for d in (office, home):
        assert [i["source"] for i in d["interfaces"]] == ["broker-real"]
        assert "not-for-display" not in json.dumps(d)
    sshrelay._record_market_heartbeat("home", {"body": body("Other-Real", True, "second")})
    assert read()[1]["feed"] == "partial"
    sshrelay._record_market_heartbeat("home", {"body": body("Broker-Real", True)})
    assert read()[1]["feed"] == "normal"
    assert read(desk.now + timedelta(minutes=2))[1]["feed"] == "error"
    path.write_bytes(path.read_bytes().replace(latest["h"].encode(), b"0" * 64))
    assert read()[0]["feed"] == "unknown"


def test_reused_server_name_never_assigns_an_unbound_device(desk):
    from fx.bridge.livestore import source_id

    desk.server.console.settings["bridge"]["terminal_workstations"] = {"terminal-a": "office"}
    entry = {"instance": "terminal-a", "connected": False, "server": "FXCM-USDDemo02",
             "id": source_id("FXCM-USDDemo02", "terminal-a"), "last_heartbeat": at(11)}
    desk.bridge["sources"].append(entry)
    assert [r["feed"] for r in provenance.data_report(desk.server)["connections"]["devices"]] == ["error", "unknown"]
    desk.bridge["sources"].append(dict(entry, server="FXCM-USDReal03", id=source_id("FXCM-USDReal03", "terminal-a"),
                                      last_heartbeat=at(12), connected=True))
    devices = provenance.data_report(desk.server)["connections"]["devices"]
    assert [r["feed"] for r in devices] == ["normal", "unknown"]
    assert len(devices[0]["interfaces"]) == 1


@pytest.mark.parametrize("sid", ["office", "office-i-abcdef012345", PRIMARY, PRIMARY + "-i-abcdef012345"])
def test_collection_without_strategy_or_master(desk, sid):
    desk.server.console.history_symbols = {"AUDUSD": {}, "NZDUSD": {}}
    desk.primary.update(id=sid, state="online", connected=True, last_heartbeat=at(12), symbols=[
        {"symbol": "AUDUSD", "session_status": "open", "last_live_bar": at(11)},
        {"symbol": "GBPUSD", "session_status": "closed", "last_live_bar": at(0)},
        {"symbol": "USDJPY", "session_status": "open", "last_bar": at(11)}])
    report = provenance.data_report(desk.server)
    assert "AUDUSD" not in report["receipts"]
    assert report["collection_state"] == {"AUDUSD": "receiving", "GBPUSD": "closed",
                                           "USDJPY": "unknown", "NZDUSD": "unknown"}


@pytest.mark.parametrize("running,source,item", [
    (False, {}, {}), (True, {"connected": False}, {}), (True, {"state": "offline"}, {}),
    (True, {"last_heartbeat": at(11)}, {}), (True, {"last_heartbeat": None}, {}),
    (True, {"id": "unregistered"}, {}), (True, {"ea": "sim-1.0"}, {}),
    (True, {"server": "Sim-Broker-Demo"}, {}), (True, {}, {"last_live_bar": at(12)}),
    (True, {}, {"last_live_bar": at(10)}), (True, {}, {"session_status": "unknown"}),
    (True, {}, {"last_live_bar": None, "last_bar": at(11)}),
    (True, {}, {"history_check": {"suspect_shift": True}}),
])
def test_collection_requires_current_live_evidence(desk, running, source, item):
    desk.bridge["running"] = running
    desk.server.console.settings["bridge"]["live_max_delay_s"] = 60
    desk.primary.update(state="online", connected=True, last_heartbeat=at(12), symbols=[
        {"symbol": "AUDUSD", "session_status": "open", "last_live_bar": at(11), **item}])
    desk.primary.update(source)
    assert provenance.data_report(desk.server)["collection_state"]["AUDUSD"] == "unknown"


@pytest.mark.parametrize("offset, fresh", [(1, True), (5, True), (5.001, False), (6, False),
                                           (-30, True), (-31, False)])
def test_collection_heartbeat_clock_window(desk, offset, fresh):
    heartbeat = (desk.now + timedelta(seconds=offset)).isoformat()
    desk.primary.update(id="office", state="online", connected=True, last_heartbeat=heartbeat, symbols=[
        {"symbol": "AUDUSD", "session_status": "open", "last_live_bar": at(11)},
        {"symbol": "GBPUSD", "session_status": "closed"},
        {"symbol": "USDJPY", "session_status": "open", "last_live_bar": at(12)}])
    states = provenance.data_report(desk.server)["collection_state"]
    assert states["AUDUSD"] == ("receiving" if fresh else "unknown")
    assert states["GBPUSD"] == ("closed" if fresh else "unknown")
    assert states["USDJPY"] == "unknown"  # 本分鐘還沒收盤


def test_forwarded_clock_window_does_not_apply_to_account_books(desk):
    receipt(desk, ea={"last_book_at": (desk.now + timedelta(seconds=1)).isoformat()})
    assert provenance._account_server(desk.edge, "office", desk.now, 30) is None


def test_collection_uses_registered_terminal_and_freshest_valid_source(desk):
    from fx.bridge.livestore import source_id

    desk.server.console.settings["bridge"]["terminal_workstations"] = {"terminal-a": "office"}
    desk.primary.update(state="online", connected=True, last_heartbeat=at(12), symbols=[
        {"symbol": "AUDUSD", "session_status": "open", "last_live_bar": at(0)}])
    terminal = {"id": source_id("Another-Broker", "terminal-a"), "instance": "terminal-a",
                "server": "Another-Broker", "state": "online", "connected": True, "last_heartbeat": at(12),
                "symbols": [{"symbol": "AUDUSD", "session_status": "open", "last_live_bar": at(11)}]}
    desk.bridge["sources"].insert(0, terminal)
    assert provenance.data_report(desk.server)["collection_state"]["AUDUSD"] == "receiving"
    terminal["instance"] = "unregistered"
    assert provenance.data_report(desk.server)["collection_state"]["AUDUSD"] == "unknown"
