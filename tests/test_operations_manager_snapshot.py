import json

from fx.operations import manager_snapshot


def _bridge_state(root, *, source=None):
    path = root / "bridge-status.json"
    path.write_text(json.dumps({
        "updated_at": "2026-11-20T12:00:00Z",
        "running": True,
        "config": {"stale_after_s": 90},
        "sources": source or {},
    }), encoding="utf-8")
    return path


def test_authenticated_fresh_connected_heartbeat_marks_relay_ready(tmp_path, monkeypatch):
    now = manager_snapshot.datetime.now(manager_snapshot.timezone.utc).timestamp()
    seen = manager_snapshot.datetime.fromtimestamp(now - 10, manager_snapshot.timezone.utc).isoformat()
    state = _bridge_state(tmp_path, source={"fxcm-usddemo02": {
        "last_seen": seen, "connected": True, "server": "FXCM-USDDemo02"}})
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: {"bridge": {"state_file": str(state)}})
    rows = [{"id": "relay-demo", "state": "running", "pid": 123,
             "detail": "轉接監控運行中；遠端尚未確認"}]

    receipts = manager_snapshot._attach_success_receipts(tmp_path, rows, {})

    assert rows[0]["state"] == "ready"
    assert "FXCM-USDDemo02 已連線" in rows[0]["detail"]
    assert rows[0]["heartbeat_state"] == "fresh_connected"
    assert rows[0]["last_success_utc"] == seen
    assert "fxcm-usddemo02" in receipts["sources"]


def test_stale_offline_and_stopped_relays_are_not_reported_ready(tmp_path, monkeypatch):
    now = manager_snapshot.datetime.now(manager_snapshot.timezone.utc).timestamp()
    stale = manager_snapshot.datetime.fromtimestamp(now - 300, manager_snapshot.timezone.utc).isoformat()
    fresh = manager_snapshot.datetime.fromtimestamp(now - 5, manager_snapshot.timezone.utc).isoformat()
    state = _bridge_state(tmp_path, source={
        "fxcm-usddemo02": {"last_seen": stale, "connected": True},
        "fxcm-usdreal03": {"last_seen": fresh, "connected": False},
    })
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: {"bridge": {"state_file": str(state)}})
    rows = [
        {"id": "relay-demo", "state": "running", "pid": 123},
        {"id": "relay-office", "state": "running", "pid": 456},
        {"id": "relay-office", "state": "stopped", "pid": None},
        {"id": "relay-demo", "state": "running", "pid": 789},
    ]
    # The last demo row uses a missing source fixture to verify offline handling.
    _attach = manager_snapshot._attach_success_receipts
    _attach(tmp_path, rows[:3], {})
    state.write_text(json.dumps({"running": True, "config": {"stale_after_s": 90},
                                 "sources": {"fxcm-usdreal03": {"last_seen": fresh,
                                                                   "connected": False}}}), encoding="utf-8")
    _attach(tmp_path, rows[3:], {})

    assert rows[0]["state"] == "stale"
    assert rows[1]["state"] == "degraded" and "connected=false" in rows[1]["error_summary"]
    assert rows[2]["state"] == "stopped"
    assert rows[3]["state"] == "offline"


def test_overall_is_recomputed_from_enriched_relay_states():
    snapshot = {"overall": "degraded", "dependencies": [], "services": [
        {"id": "relay-demo", "state": "ready"}, {"id": "bridge", "state": "ready"}]}
    manager_snapshot._recalculate_overall(snapshot)
    assert snapshot["overall"] == "ready"

    snapshot["services"][0]["state"] = "stale"
    manager_snapshot._recalculate_overall(snapshot)
    assert snapshot["overall"] == "degraded"

