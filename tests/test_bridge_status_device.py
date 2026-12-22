import json
from datetime import datetime, timedelta, timezone

import pytest

from fx.bridge.livestore import source_id
from fx.bridge.status import load_view


NOW = datetime(2026, 3, 4, 12, tzinfo=timezone.utc)
FRESH = (NOW - timedelta(seconds=2)).isoformat()
STALE = (NOW - timedelta(minutes=5)).isoformat()
OFFICE = "windows-office"
HOME = "windows-mt4"
DEMO = "Broker-Demo01"
REAL = "Broker-Real01"


def _row(seen, *, server=DEMO, **fields):
    return {"server": server, "last_seen": seen, "connected": True, **fields}


def _view(tmp_path, sources, mapping, *, running=True):
    path = tmp_path / "status.json"
    raw = json.dumps({"running": running, "updated_at": FRESH, "config": {"stale_after_s": 30},
                      "sources": sources})
    path.write_text(raw, encoding="utf-8")
    view = load_view(path, {}, now=NOW.timestamp(), source_workstations=mapping)
    assert path.read_text(encoding="utf-8") == raw
    return view


@pytest.mark.parametrize("offset, active", [(1, True), (5, True), (5.001, False), (6, False),
                                            (-30, True), (-31, False)])
def test_legacy_replacement_respects_forwarded_clock_window(tmp_path, offset, active):
    seen = (NOW + timedelta(seconds=offset)).isoformat()
    old_id = source_id(REAL)
    view = _view(tmp_path, {OFFICE: _row(seen, workstation=OFFICE), old_id: _row(STALE, server=REAL)},
                 {old_id: OFFICE})
    ids = {s["id"] for s in view["sources"]}
    assert ids == ({OFFICE} if active else {OFFICE, old_id})
    if active:
        assert view["level"] == "ok" and not view["attention"]


@pytest.mark.parametrize("mapping", [{}, {source_id(DEMO): HOME}])
def test_shared_broker_cannot_replace_unregistered_or_other_devices_source(tmp_path, mapping):
    old_id = source_id(DEMO)
    view = _view(tmp_path, {OFFICE: _row(FRESH, workstation=OFFICE), old_id: _row(STALE)}, mapping)
    assert {s["id"]: s["state"] for s in view["sources"]} == {OFFICE: "online", old_id: "offline"}
    assert view["level"] == "warn"
    label = "家用工作站" if mapping else DEMO
    assert [a["text"] for a in view["attention"]] == [f"EA 心跳逾時：{label}"]


@pytest.mark.parametrize("running, seen, expected", [(True, STALE, "offline"), (False, FRESH, "stopped")])
def test_expired_station_or_stopped_receiver_preserves_legacy_source(tmp_path, running, seen, expected):
    old_id = source_id(REAL)
    view = _view(tmp_path, {HOME: _row(seen, workstation=HOME), old_id: _row(STALE, server=REAL)},
                 {old_id: HOME}, running=running)
    assert {s["id"]: s["state"] for s in view["sources"]} == {HOME: expected, old_id: expected}
    legacy = next(s for s in view["sources"] if s["id"] == old_id)
    assert legacy["workstation"] is None
    if running:
        assert legacy["display_workstation"] == HOME
        assert [a["text"] for a in view["attention"]] == ["EA 心跳逾時：家用工作站"]


def test_account_switch_retires_only_matching_terminals_on_the_registered_device(tmp_path):
    chart = "chart-1"
    spare = "chart-2"
    active_chart = source_id(OFFICE, chart)
    old_default = source_id(REAL)
    old_spare = source_id(REAL, spare)
    old_unidentified = source_id(REAL, "unidentified")
    view = _view(tmp_path, {
        OFFICE: _row(FRESH, workstation=OFFICE),
        active_chart: _row(FRESH, workstation=OFFICE, instance=chart),
        old_default: _row(STALE, server=REAL),
        source_id(REAL, chart): _row(STALE, server=REAL, instance=chart),
        old_spare: _row(STALE, server=REAL, instance=spare),
        old_unidentified: _row(STALE, server=REAL),
    }, {old_default: OFFICE})
    assert {s["id"]: s["state"] for s in view["sources"]} == {
        OFFICE: "online", active_chart: "online", old_spare: "offline", old_unidentified: "offline"}
    assert len(view["attention"]) == 2
    assert any(spare in a["text"] for a in view["attention"])


def test_exact_terminal_registration_overrides_shared_server_registration(tmp_path):
    name = "chart-1"
    office_terminal = source_id(OFFICE, name)
    home_terminal = source_id(HOME, name)
    legacy_terminal = source_id(DEMO, name)
    view = _view(tmp_path, {
        office_terminal: _row(FRESH, workstation=OFFICE, instance=name),
        home_terminal: _row(STALE, workstation=HOME, instance=name),
        legacy_terminal: _row(STALE, instance=name),
    }, {source_id(DEMO): OFFICE, legacy_terminal: HOME})
    assert {s["id"]: s["state"] for s in view["sources"]} == {
        office_terminal: "online", home_terminal: "offline", legacy_terminal: "offline"}
    assert any(f"家用工作站／{name}" in a["text"] for a in view["attention"])


def test_unknown_age_and_unregistered_server_with_similar_name_stay_visible(tmp_path):
    old_id = source_id(REAL)
    other_server = f"{REAL}-Other"
    other_id = source_id(other_server)
    view = _view(tmp_path, {
        HOME: _row(FRESH, workstation=HOME),
        old_id: _row(None, server=REAL),
        other_id: _row(STALE, server=other_server),
    }, {old_id: HOME})
    assert {s["id"] for s in view["sources"]} == {HOME, old_id, other_id}
