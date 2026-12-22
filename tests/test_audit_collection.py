"""動態採集設定在對帳、工作站同步、管理器與歷史更新間的一致性。"""
import io
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.bridge import collection
from fx.data import config, oanda, quality
from fx.edge import follow
from fx.edge.outbox import Outbox
from fx.edge.pull import Session
from fx.operations import bridge_reconcile, cot_pull, manager_snapshot
from fx.web import device_links
from fx.web.api import App
from fx.web.console import Console


def _console(root, specs=None):
    app = App(root / "runs", root / "data", {}, specs or {"EURUSD": config.symbol("EURUSD")}, {},
              strategies_dir=root / "strategies")
    return Console(app, settings={"oanda": {"start": "2024-01-01", "base_url": "unused"}}, cache_dir=root / "cache",
                   git_root=root, live_dir=root / "live", bridge_state=root / "bridge.json")


@pytest.mark.parametrize("when, symbols, connected, expected", [
    ("2026-12-16 14:00Z", ["EURUSD", "GBPUSD"], True, "requested"),
    ("2026-12-19 14:00Z", ["EURUSD", "GBPUSD"], False, "closed"),
    ("2026-12-16 14:00Z", ["EURUSD", "XAGUSD"], True, "unknown"),
])
def test_reconcile_catalog_sessions(tmp_path, monkeypatch, when, symbols, connected, expected):
    # 使用真正的時段計算，只固定這次檢查落在哪一分鐘。
    open_mask = quality.open_mask
    monkeypatch.setattr(quality, "open_mask", lambda times, session: open_mask(pd.DatetimeIndex([when]), session))
    stamp = datetime.now(timezone.utc).isoformat()
    records = {s: {"last_live_bar": stamp,
                   "gaps": {"g": {"start": "2026-12-15T01:00:00Z", "end": "2026-12-15T01:02:00Z",
                                  "status": "open"}}} for s in symbols}
    source = {"server": "test-server", "connected": connected, "last_seen": stamp, "symbols": records}
    path = tmp_path / "bridge.json"
    path.write_text(json.dumps({"running": True, "updated_at": stamp, "sources": {"test-station": source}}))
    result = bridge_reconcile.request_for_source(path, "test-station")
    assert result["state"] == expected
    if expected == "requested":
        assert [r["symbol"] for r in result["targets"]] == symbols
    elif expected == "closed":
        assert result["closed_symbols"] == symbols


def test_reconcile_preserves_custom_static_sessions_and_empty_source_fallback(monkeypatch):
    custom = {**config.symbol("EURUSD"), "session": {
        "week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": ["09:00", "10:00"]}}
    monkeypatch.setattr(config, "symbols", lambda: {"EURUSD": custom})
    open_mask = quality.open_mask
    at = pd.DatetimeIndex(["2026-12-16 14:30Z"])  # 紐約 09:30，僅此自訂時段休市。
    monkeypatch.setattr(quality, "open_mask", lambda times, session: open_mask(at, session))
    assert bridge_reconcile._all_closed([]) == ["EURUSD"]
    assert bridge_reconcile._all_closed(["EURUSD", "GBPUSD"]) is None
    assert bridge_reconcile._all_closed(["XAGUSD"]) is None


def test_large_valid_collection_round_trips_to_workstation(tmp_path):
    payload = collection.default_payload()
    payload["updated_at"] = "2026-12-16T14:00:00Z"
    for symbol, row in payload["symbols"].items():
        row.update(enabled=True, broker_symbol=symbol + "p" * 26,
                   aliases=[f"{symbol}{n:026d}" for n in range(16)])
    payload = collection.validate_payload(payload)
    sink = io.BytesIO()
    sess = Session(io.BytesIO(), sink)
    sess.send_collection(payload)
    line = sink.getvalue()
    sess.close()
    assert 4096 < len(line) <= follow.MAX_IN
    assert follow.parse_client_msg(line)["payload"] == payload
    remote = tmp_path / "collection.json"
    outbox = Outbox(tmp_path / "outbox")
    try:
        assert follow.follow(outbox, 1, io.BytesIO(line), io.BytesIO(), collection_path=remote) == 0
        assert collection.load_payload(remote) == payload
        oversized = line[:-1] + b" " * follow.MAX_IN + b"\n"
        with pytest.raises(ValueError):
            follow.parse_client_msg(oversized)
        assert follow.follow(outbox, 1, io.BytesIO(oversized), io.BytesIO(), collection_path=remote) == 2
        assert collection.load_payload(remote) == payload
    finally:
        outbox.close()


def test_missing_history_spec_does_not_break_live_collection(tmp_path, monkeypatch):
    con = _console(tmp_path)
    monkeypatch.setattr(con, "_history_snapshot", lambda *, include=(): {})
    monkeypatch.setattr(con.history_updates, "toggle", lambda *args: pytest.fail("缺規格不可啟動歷史更新"))
    result = con.set_live_collection("GBPUSD", enabled=True)
    assert result["enabled"] and not result["history_linked"]
    assert result["by_symbol"]["GBPUSD"]["enabled"]


def test_custom_symbol_map_cannot_bypass_collection_catalog(tmp_path):
    con = _console(tmp_path)
    con.settings["bridge"] = {"symbol_map": {"CUSTOM": "CUSTOM"}}
    with pytest.raises(ValueError, match="不支援的採集品種"):
        con.set_live_collection("CUSTOM", enabled=True)


def test_renaming_live_symbol_preserves_history_preference(tmp_path):
    con = _console(tmp_path)
    con.set_live_collection("GBPUSD", enabled=True)
    con.history_updates.toggle("GBPUSD", False)
    path = con.app.data_dir / "history_updates" / "selection.json"
    before = path.read_bytes()
    renamed = con.set_live_collection("GBPUSD", broker_symbol="GBPUSD.m")
    assert renamed["broker_symbol"] == "GBPUSD.m" and renamed["enabled"]
    assert renamed["history_linked"] is False and renamed["by_symbol"]["GBPUSD"]["history_enabled"] is False
    assert path.read_bytes() == before
    assert con.set_live_collection("GBPUSD", enabled=True)["by_symbol"]["GBPUSD"]["history_enabled"] is True
    con.set_live_collection("GBPUSD", enabled=False)
    renamed = con.set_live_collection("GBPUSD", broker_symbol="GBPUSD+", disable_history=True)
    assert renamed["history_linked"] is False and renamed["by_symbol"]["GBPUSD"]["history_enabled"] is True
    disabled = con.set_live_collection("GBPUSD", enabled=False, disable_history=True)
    assert disabled["history_linked"] is True and disabled["by_symbol"]["GBPUSD"]["history_enabled"] is False


def test_history_toggle_keeps_rows_outside_the_current_catalog(tmp_path):
    con = _console(tmp_path)
    path = con.app.data_dir / "history_updates" / "selection.json"
    path.parent.mkdir(parents=True)
    legacy = {"enabled": False, "version": "old-version"}
    path.write_text(json.dumps({"RETIRED": legacy, "NZDUSD": {"enabled": True, "version": ""}}))
    assert set(con.history_symbols) == {"EURUSD"}
    con.history_updates.toggle("EURUSD", False)
    assert json.loads(path.read_text())["RETIRED"] == legacy


def test_dynamic_master_stall_honors_project_root_and_explicit_policy(tmp_path, monkeypatch):
    project_policy = tmp_path / "config" / "master_bars.yaml"
    project_policy.parent.mkdir()
    shutil.copyfile(config.CONFIG_DIR / "master_bars.yaml", project_policy)
    monkeypatch.delenv("FX_MASTER_POLICY", raising=False)
    monkeypatch.delenv("FX_MASTER_DIR", raising=False)
    monkeypatch.delenv("FX_DATA_DIR", raising=False)
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: {"data_dir": "prices"})
    collection.set_symbol(tmp_path / "prices", "GBPUSD", enabled=True)
    for symbol in ("EURUSD", "GBPUSD"):
        status = tmp_path / "data" / "master" / symbol / "status.json"
        status.parent.mkdir(parents=True)
        status.write_text(json.dumps({"frontier": "2026-12-16T12:10:00Z"}))
    source = {"windows-office": {"symbols": {
        s: {"last_bar": "2026-12-16T12:30:00Z"} for s in ("EURUSD", "GBPUSD")
    }}}

    def stalled():
        notes = manager_snapshot._master_stall_texts(tmp_path, source)
        return [s for s in ("EURUSD", "GBPUSD") if any(s in note for note in notes)]

    assert stalled() == ["EURUSD", "GBPUSD"]
    custom = tmp_path / "custom.yaml"
    custom.write_text(project_policy.read_text().replace("EURUSD: true", "EURUSD: false"))
    monkeypatch.setenv("FX_MASTER_POLICY", str(custom))
    assert stalled() == []
    monkeypatch.delenv("FX_MASTER_POLICY")
    collection.mac_collection_path(tmp_path / "prices").write_text("invalid")
    assert stalled() == ["EURUSD"]


@pytest.mark.parametrize("operation", ["snapshot", "tick", "quality"])
def test_history_readers_finish_consistently_during_enrollment(tmp_path, operation):
    started, released = threading.Event(), threading.Event()

    class BlockingSpec(dict):
        def get(self, key, default=None):
            if threading.current_thread().name.startswith("history-reader") and not started.is_set():
                started.set()
                assert released.wait(5)
            return super().get(key, default)

    con = _console(tmp_path, {"EURUSD": BlockingSpec(config.symbol("EURUSD"))})
    con.quality.state = "running"  # 本輪只讀選擇，不建立下載用戶端。
    work = {"snapshot": con.history_updates.snapshot, "tick": con.history_updates._tick,
            "quality": con.quality.fingerprint}[operation]
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="history-reader") as pool:
        result = pool.submit(work)
        try:
            assert started.wait(5)
            con.set_live_collection("GBPUSD", enabled=True)
        finally:
            released.set()
        first = result.result(timeout=5)
    if operation == "snapshot":
        assert set(first["symbols"]) == {"EURUSD"}
    elif operation == "quality":
        assert "GBPUSD" not in {row[0] for row in first}
    assert con.history_updates.snapshot()["symbols"]["GBPUSD"]["enabled"]
    assert "GBPUSD" in {row[0] for row in con.quality.fingerprint()}


def test_running_history_owner_and_one_click_share_dynamic_subscriptions(tmp_path, monkeypatch):
    ui, owner = _console(tmp_path), _console(tmp_path)
    ui.history_updates.toggle("EURUSD", False)
    ui.set_live_collection("GBPUSD", enabled=True)
    ui.set_live_collection("USDJPY", enabled=True)
    ui.history_updates.toggle("USDJPY", False)
    assert not (ui.app.data_dir / "history_provenance" / "fxcm.json").exists()
    assert not (ui.app.data_dir / "m1" / "GBPUSD").exists()
    calls = []

    def fetch(_client, symbol, spec, data, start, **kwargs):
        calls.append((symbol, spec["oanda_instrument"], kwargs["max_pages"]))
        return {"rows_written": 0, "last": None, "more": False}

    monkeypatch.setattr(oanda, "fetch_symbol", fetch)
    monkeypatch.setattr(config, "data_dir", lambda: ui.app.data_dir)
    monkeypatch.setattr(config, "settings", lambda: {"oanda": {"base_url": "unused", "start": "2024-01-01"}})
    monkeypatch.setattr(config, "symbols", lambda: ui.app.symbols)
    monkeypatch.setattr(config, "oanda_key", lambda: "test")
    monkeypatch.setattr(oanda, "Client", lambda *args, **kwargs: object())
    result = cot_pull._oanda_history_step(tmp_path)
    assert result["state"] == "completed" and list(result["symbols"]) == ["GBPUSD"]
    assert calls == [("GBPUSD", "GBP_USD", 1)]
    calls.clear()
    monkeypatch.setattr(owner.history_updates, "_plan", lambda: True)
    owner.history_updates._tick()
    assert calls == [("GBPUSD", "GBP_USD", 1)]
    ui.set_live_collection("GBPUSD", enabled=False)
    restored = _console(tmp_path)
    assert restored.history_updates.snapshot()["symbols"]["GBPUSD"]["enabled"]


@pytest.mark.parametrize("offset,connected,state,reason", [
    (1, True, "normal", "online"), (5, False, "error", "broker_down"),
    (60, True, "unknown", "unverified"),
])
def test_device_view_handles_workstation_clock_skew(tmp_path, offset, connected, state, reason):
    now = datetime(2026, 12, 16, 14, tzinfo=timezone.utc)
    host = "windows-office"
    edge = tmp_path / "edge"
    directory = edge / host
    outbox = Outbox(directory / "outbox", writer=True)
    try:
        hb = {"source": {"server": "test-server", "instance": "mt4"}, "connected": connected}
        rec = outbox.append("heartbeat", "/bridge/v1/heartbeat", json.dumps(hb).encode(), now.timestamp() + offset)
    finally:
        outbox.close()
    (directory / "cursor.json").write_text(json.dumps({"seq": rec["seq"], "h": rec["h"]}))
    bridge = {"sources": [{"id": host, "workstation": host, "instance": "mt4",
                           "last_heartbeat": now.isoformat(), "connected": True}]}
    result = device_links.device_view(SimpleNamespace(), {"edge": {"pull": {"hosts": {host: {}}}}},
                                      edge, bridge, now, lambda *_: False)
    station = result["devices"][0]
    assert station["feed"] == state
    assert [(i["state"], i["reason"]) for i in station["interfaces"]] == [(state, reason)]


@pytest.mark.parametrize("change,expected", [
    ({}, "normal"), ({"clock_skew_s": 0}, "unknown"), ({"connected": False}, "unknown"),
    ({"ea": "1.03"}, "unknown"), ({"server": "other"}, "unknown"),
    ({"symbols_reported_at": None}, "unknown"),
])
def test_same_workstation_heartbeat_uses_controller_time_only_with_matching_evidence(tmp_path, change, expected):
    now = datetime(2026, 12, 20, 9, 21, 9, 400000, tzinfo=timezone.utc)
    host = "windows-office"
    directory = tmp_path / host
    packet = {"source": {"server": "test-server"}, "connected": True, "ea": "1.04",
              "times": {"gmt": int(now.timestamp()) + 8}}
    box = Outbox(directory / "outbox", writer=True)
    try:
        rec = box.append("heartbeat", "/bridge/v1/heartbeat", json.dumps(packet).encode(), now.timestamp() + 8)
    finally:
        box.close()
    (directory / "cursor.json").write_text(json.dumps({"seq": rec["seq"], "h": rec["h"]}))
    source = {"id": host, "workstation": host, "server": "test-server", "ea": "1.04",
              "last_heartbeat": now.isoformat(timespec="seconds"), "symbols_reported_at": now.isoformat(),
              "clock_skew_s": 7, "connected": True, **change}
    row = device_links.device_view(SimpleNamespace(), {"edge": {"pull": {"hosts": {host: {}}}}},
                                   tmp_path, {"sources": [source]}, now, lambda *_: False)["devices"][0]
    assert row["feed"] == expected
    if expected == "normal":
        assert row["interfaces"] == [{"source": host, "terminal": "", "state": "normal", "reason": "online"}]
