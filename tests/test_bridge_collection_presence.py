import json
from datetime import datetime, timezone

import pytest

from fx.bridge import collection
from fx.bridge.livestore import source_id
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.bridge.status import load_view
from tests.test_bridge_receiver import Clock, OFF, bar, bars_pkt, env, ts


NOW = ts("2026-03-04 10:00")
OFFICE, HOME = "windows-office", "windows-mt4"
BASE = {"EURUSD": "EURUSD", "EURUSD.m": "EURUSD", "XAUUSD": "XAUUSD"}


def start(tmp_path, clock):
    rec = Receiver(BridgeConfig(symbol_map=BASE, history_check=False), collection.CATALOG_SPECS,
                   tmp_path / "live", tmp_path / "bridge.json", now=clock)
    rec.operator_reconcile = False
    return rec


def report(rec, kind, names, *, ws=OFFICE, instance=None, server="Broker-Demo01", at=None):
    t = int(rec.now() if at is None else at)
    packet = env(t + OFF, t, server=server)
    if instance:
        packet["source"]["instance"] = instance
    if kind == "hello":
        packet.update(symbols=[{"sym": name, "digits": 5, "point": 1e-5} for name in names], backfill_days=7)
    else:
        packet.update(connected=True, queue=0, dropped=0,
                      symbols=[{"sym": name, "tick": t + OFF, "bid": 1.2, "spread": 5} for name in names])
    return rec.handle(f"/bridge/v1/{kind}", json.dumps(packet).encode(), workstation=ws, now_override=at)


def source_views(rec):
    rec.write_state(force=True)
    view = load_view(rec.state_path, collection.CATALOG_SPECS, now=rec.now(), source_workstations={})
    return {s["id"]: s for s in view["sources"]}


def aliases(source):
    return {row["symbol"]: row["broker_symbol"] for row in source["symbols"]}


def test_each_accepted_report_replaces_membership_but_keeps_bar_history(tmp_path):
    clock = Clock(NOW)
    rec = start(tmp_path, clock)
    bars = bars_pkt([bar(NOW - 120)], NOW, sym="EURUSD")
    assert rec.handle("/bridge/v1/bars", json.dumps(bars).encode(), workstation=OFFICE)[0] == 200
    assert source_views(rec)[OFFICE]["symbols"] == []
    assert source_views(rec)[OFFICE]["symbols_reported_at"] is None

    status, reply = report(rec, "hello", ["XAUUSD", "EURUSD.m", "UNKNOWN"])
    assert status == 200 and list(reply["reject"]) == ["UNKNOWN"]
    assert aliases(source_views(rec)[OFFICE]) == {"EURUSD": "EURUSD.m", "XAUUSD": "XAUUSD"}
    clock.t += 10
    assert report(rec, "heartbeat", ["EURUSD"])[0] == 200
    received = source_views(rec)[OFFICE]
    assert aliases(received) == {"EURUSD": "EURUSD"}
    assert received["symbols"][0]["last_bar"] and received["symbols_legacy"] is False

    # 整包協議校驗失敗時，前面的有效列也不能覆寫最後一次成功回報。
    clock.t += 1
    assert report(rec, "heartbeat", ["XAUUSD", "invalid symbol"])[0] == 400
    assert source_views(rec)[OFFICE]["symbols_reported_at"] == received["symbols_reported_at"]
    assert aliases(source_views(rec)[OFFICE]) == {"EURUSD": "EURUSD"}
    assert report(rec, "heartbeat", [])[0] == 200
    empty = source_views(rec)[OFFICE]
    assert empty["symbols"] == [] and empty["symbols_reported_at"] != received["symbols_reported_at"]
    assert set(rec.state["sources"][OFFICE]["symbols"]) == {"EURUSD", "XAUUSD"}
    assert len(rec.store.read(OFFICE, "EURUSD")) == 1


def test_disable_then_reenable_waits_for_a_new_report_even_across_restart(tmp_path):
    clock = Clock(NOW)
    rec = start(tmp_path, clock)
    assert report(rec, "heartbeat", ["EURUSD.m", "XAUUSD"])[0] == 200
    clock.t += 2
    collection.set_symbol(tmp_path, "XAUUSD", enabled=False, base_symbol_map=BASE, path=rec.collection_path)
    rec.periodic()
    assert aliases(source_views(rec)[OFFICE]) == {"EURUSD": "EURUSD.m"}
    clock.t += 2
    collection.set_symbol(tmp_path, "XAUUSD", enabled=True, path=rec.collection_path)
    rec = start(tmp_path, clock)
    assert aliases(source_views(rec)[OFFICE]) == {"EURUSD": "EURUSD.m"}
    # 此包原始接收時刻晚於該機最後一次回報，卻早於重新啟用。
    assert report(rec, "heartbeat", ["EURUSD.m", "XAUUSD"], at=NOW + 3)[0] == 200
    assert aliases(source_views(rec)[OFFICE]) == {"EURUSD": "EURUSD.m"}
    assert report(rec, "hello", ["EURUSD.m", "XAUUSD"], at=NOW + 4)[0] == 200
    assert aliases(source_views(rec)[OFFICE]) == {"EURUSD": "EURUSD.m", "XAUUSD": "XAUUSD"}


def test_latest_list_is_scoped_to_workstation_and_terminal_with_original_receive_time(tmp_path):
    clock = Clock(NOW + 3)
    rec = start(tmp_path, clock)
    assert report(rec, "heartbeat", ["EURUSD"], ws=HOME, at=NOW)[0] == 200
    assert report(rec, "heartbeat", ["XAUUSD"], instance="second", at=NOW)[0] == 200
    assert report(rec, "heartbeat", ["EURUSD"], at=NOW + 0.25)[0] == 200
    assert report(rec, "hello", ["XAUUSD"], server="Broker-Real", at=NOW + 0.75)[0] == 200

    # 同一秒內較舊的心跳不能把來源切回舊券商或讓上一份名單復活。
    assert report(rec, "heartbeat", ["EURUSD"], at=NOW + 0.3)[0] == 200
    sources = source_views(rec)
    assert aliases(sources[OFFICE]) == {"XAUUSD": "XAUUSD"} and sources[OFFICE]["server"] == "Broker-Real"
    assert aliases(sources[HOME]) == {"EURUSD": "EURUSD"}
    assert aliases(sources[source_id(OFFICE, "second")]) == {"XAUUSD": "XAUUSD"}
    assert datetime.fromisoformat(sources[OFFICE]["symbols_reported_at"]).timestamp() == NOW + 0.75
    assert len(sources[OFFICE]["server_switches"]) == 1
    # 接受換登入後的 bars，但該包不提供新的完整採集名單。
    packet = bars_pkt([bar(NOW - 120)], NOW + 3, server="Broker-Demo02")
    assert rec.handle("/bridge/v1/bars", json.dumps(packet).encode(), workstation=OFFICE)[0] == 200
    switched = source_views(rec)[OFFICE]
    assert switched["symbols"] == [] and switched["symbols_reported_at"] is None
    assert report(rec, "heartbeat", ["XAUUSD"], server="Broker-Real", at=NOW + 2)[0] == 200
    assert source_views(rec)[OFFICE]["symbols"] == []


def test_rejected_or_replayed_bars_cannot_clear_a_newer_login_report(tmp_path):
    clock = Clock(NOW + 2.75)
    rec = start(tmp_path, clock)
    assert report(rec, "hello", ["EURUSD.m"], server="Broker-Real", at=NOW + 0.75)[0] == 200
    invalid = bars_pkt([bar(NOW + 3600)], NOW + 2, server="Broker-Demo01")
    assert rec.handle("/bridge/v1/bars", json.dumps(invalid).encode(), workstation=OFFICE)[0] == 400
    past = bars_pkt([bar(NOW - 120)], NOW, server="Broker-Demo01")
    st, result = rec.handle("/bridge/v1/bars", json.dumps(past).encode(), workstation=OFFICE, now_override=NOW + 0.5)
    assert st == 200 and result["added"] == 1
    source = source_views(rec)[OFFICE]
    assert aliases(source) == {"EURUSD": "EURUSD.m"}
    assert source["server"] == "Broker-Real" and source["server_switches"] == []
    assert len(rec.store.read(OFFICE, "EURUSD")) == 1

    latest = bars_pkt([bar(NOW - 60)], NOW + 2, server="Broker-Demo02")
    assert rec.handle("/bridge/v1/bars", json.dumps(latest).encode(), workstation=OFFICE)[0] == 200
    # 換登入後若先到 bars，過去同一秒的心跳仍不得補成新帳戶名單。
    assert report(rec, "heartbeat", ["EURUSD.m"], server="Broker-Real", at=NOW + 2.5)[0] == 200
    source = source_views(rec)[OFFICE]
    assert source["symbols"] == [] and source["server"] == "Broker-Demo02"


def test_remapped_alias_cannot_be_reinterpreted_as_another_reported_symbol():
    source = {"reported_symbols": {"old": "EURUSD", "eur.m": "EURUSD", "usd.m": "XAUUSD"},
              "symbols_reported_at": datetime.fromtimestamp(NOW, timezone.utc).isoformat(),
              "symbols": {"EURUSD": {"broker_symbol": "old"}, "XAUUSD": {"broker_symbol": "usd.m"}}}
    rows = collection.reported_symbol_rows(source, {"old": "XAUUSD", "eur.m": "EURUSD"})
    assert rows == {"EURUSD": {"broker_symbol": "eur.m"}}
    assert source["symbols"]["EURUSD"] == {"broker_symbol": "old"}


def test_broker_only_bars_client_retains_diagnostics_but_cannot_confirm_a_subscription(tmp_path):
    clock = Clock(NOW)
    rec = start(tmp_path, clock)
    for name in ("EURUSD.m", "XAUUSD"):
        packet = bars_pkt([bar(NOW - 120)], NOW, sym=name)
        assert rec.handle("/bridge/v1/bars", json.dumps(packet).encode())[0] == 200
    collection.set_symbol(tmp_path, "XAUUSD", enabled=False, base_symbol_map=BASE, path=rec.collection_path)
    rec.periodic()
    source = source_views(rec)["broker-demo01"]
    assert aliases(source) == {"EURUSD": "EURUSD.m"}
    assert source["symbols_legacy"] is True and source["symbols_reported_at"] is None
    clock.t += 1
    assert report(rec, "heartbeat", [], ws=None)[0] == 200
    source = source_views(rec)["broker-demo01"]
    assert not source["symbols_legacy"] and source["symbols"] == []


@pytest.mark.parametrize(("cfg", "legacy"), [
    ({}, True),
    ({"symbol_map": BASE}, True),
    ({"symbols_rev": "previous"}, True),
    ({"symbols_rev": "previous", "symbol_map": BASE}, False),
])
def test_legacy_status_rows_identified_without_claiming_new_confirmation(tmp_path, cfg, legacy):
    path = tmp_path / "legacy.json"
    stamp = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
    path.write_text(json.dumps({"running": True, "updated_at": stamp, "config": cfg,
                                "sources": {OFFICE: {"symbols": {"EURUSD": {"last_bar": stamp}}}}}))
    source, = load_view(path, {}, now=NOW, source_workstations={})["sources"]
    assert source["symbols_legacy"] is legacy and source["symbols_reported_at"] is None
    assert [row["symbol"] for row in source["symbols"]] == (["EURUSD"] if legacy else [])
