import importlib
import json
from pathlib import Path

life = importlib.import_module("fx.operations.lifecycle")


def test_login_recovery_deduplicates_by_boot_uuid_and_gui_asid(tmp_path, monkeypatch):
    session = {"boot_uuid": "boot-a", "asid": "100"}
    monkeypatch.setattr(life, "session_identity", lambda: dict(session))
    unknown = life.record_login_recovery(tmp_path)
    assert unknown["state"] == "unknown" and unknown["notice_needed"] is False
    life.set_armed({"services": [{"id": "bridge", "last_success_utc": "2026-11-20T00:00:00Z"}]}, tmp_path)
    # Reopening the menu app in the same login must not warn or duplicate a log.
    same = life.record_login_recovery(tmp_path)
    assert not same["notice_needed"]
    assert not life.recovery_log_path(tmp_path).exists()

    session.update(boot_uuid="boot-b", asid="200")
    recovered = life.record_login_recovery(tmp_path)
    assert recovered["state"] == "recovered" and recovered["notice_needed"] is True
    assert recovered["last_known"]["services"][0]["id"] == "bridge"
    events = life.recovery_log_path(tmp_path).read_text(encoding="utf-8").splitlines()
    assert len(events) == 1
    event = json.loads(events[0])
    assert event["previous_session"] == {"boot_uuid": "boot-a", "asid": "100"}
    assert event["current_session"] == {"boot_uuid": "boot-b", "asid": "200"}
    assert life.record_login_recovery(tmp_path)["recovered_at_utc"] == recovered["recovered_at_utc"]
    assert len(life.recovery_log_path(tmp_path).read_text(encoding="utf-8").splitlines()) == 1


def test_clean_stop_suppresses_login_recovery_notice(tmp_path, monkeypatch):
    session = {"boot_uuid": "boot-a", "asid": "100"}
    monkeypatch.setattr(life, "session_identity", lambda: dict(session))
    life.set_armed({"overall": "running"}, tmp_path)
    clean = life.mark_clean(tmp_path)
    assert clean["state"] == "clean" and clean["armed"] is False
    session.update(boot_uuid="boot-b", asid="200")
    restored = life.record_login_recovery(tmp_path)
    assert restored["notice_needed"] is False
    assert not life.recovery_log_path(tmp_path).exists()

