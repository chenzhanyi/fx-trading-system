from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from fx.operations.cot_pull import PullCoordinator, read_pull_status
from fx.operations.cot_schedule import (
    CORRECTIONS_URL, SCHEDULE_URL, _report_date_for_release, capture_schedule,
    parse_release_schedule,
)
from fx.operations.cot_status import verified_report_date_status

BASE = "652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580"
FAMILIES = [
    ("legacy", "futures_only", "deacmelf"), ("legacy", "futures_only", "deacmxlf"),
    ("legacy", "combined", "deacmelof"), ("legacy", "combined", "deacmxlof"),
    ("tff", "futures_only", "financial_lf"), ("tff", "combined", "financial_lof"),
    ("disaggregated", "futures_only", "other_lf"), ("disaggregated", "combined", "other_lof"),
]


def _write_release(root: Path, report_date: str, family, sequence: int):
    import hashlib
    relroot = root / "releases" / f"r{sequence}"
    relroot.mkdir(parents=True)
    report = f"official report {report_date} {family[2]}".encode()
    (relroot / "report.htm").write_bytes(report)
    receipt = {"retrieved_at_utc": "2026-11-20T10:00:00Z"}
    receipt_raw = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    (relroot / "receipt.json").write_bytes(receipt_raw)
    receipt_sha = hashlib.sha256(receipt_raw).hexdigest()
    manifest = {"report_date": report_date, "updated_local_date": "2026-11-16",
                "report_type": family[0], "series": family[1],
                "official_family": family[2], "receipt_sha256": receipt_sha,
                "observations": [{"market_code": "099741"}],
                "source_files": {"report.htm": {"sha256": hashlib.sha256(report).hexdigest(),
                                                  "url": f"https://www.cftc.gov/dea/{'options' if family[1]=='combined' else 'futures'}/{family[2]}.htm"}}}
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    (relroot / "manifest.json").write_bytes(raw)
    return {"sequence": sequence, "report_date": report_date, "report_type": family[0],
            "series": family[1], "official_family": family[2], "manifest": f"releases/r{sequence}/manifest.json",
            "manifest_sha256": hashlib.sha256(raw).hexdigest(), "receipt_sha256": receipt_sha}


def test_report_date_status_verifies_complete_set_and_legacy_url_stems(tmp_path):
    import hashlib
    from fx.data.cot_live import feed_id_for_manifest_sha
    feed = tmp_path / "live" / feed_id_for_manifest_sha(BASE)
    feed.mkdir(parents=True)
    releases = [_write_release(feed, "2026-11-10", family, n) for n, family in enumerate(FAMILIES)]
    (feed / "HEAD.json").write_text(json.dumps({"base_manifest_sha256": BASE, "releases": releases}), encoding="utf-8")
    status = verified_report_date_status(tmp_path, BASE, "2026-11-10")
    assert status["state"] == "complete"
    assert status["verified_family_count"] == 8
    assert verified_report_date_status(tmp_path, BASE, "2026-11-17")["state"] == "absent"
    partial = _write_release(feed, "2026-11-11", FAMILIES[0], 20)
    head = json.loads((feed / "HEAD.json").read_text())
    head["releases"].append(partial)
    (feed / "HEAD.json").write_text(json.dumps(head), encoding="utf-8")
    assert verified_report_date_status(tmp_path, BASE, "2026-11-11")["state"] == "partial"


def test_latest_release_orders_by_holding_date_not_append_order(tmp_path):
    from fx.data.cot_live import feed_id_for_manifest_sha
    from fx.operations.cot_status import _read_verified_latest_release
    feed = tmp_path / "live" / feed_id_for_manifest_sha(BASE)
    feed.mkdir(parents=True)
    old_append = _write_release(feed, "2026-11-10", FAMILIES[-1], 1)
    backfill = _write_release(feed, "2026-10-27", FAMILIES[0], 2)
    (feed / "HEAD.json").write_text(json.dumps({"base_manifest_sha256": BASE,
        "releases": [old_append, backfill]}), encoding="utf-8")
    latest = _read_verified_latest_release(tmp_path, BASE)
    assert latest["report_date"] == "2026-11-10"
    assert latest["latest_append_report_date"] == "2026-10-27"


def _calendar_page():
    rows = ["<html><body><h1>2026 Release Schedule</h1><table>"]
    dates = {"January": "2, 9, 16, 23, 30", "February": "6, 13, 20, 27",
             "March": "6, 13, 20, 27", "April": "3, 10, 17, 24",
             "May": "1, 8, 15, 22, 29", "June": "5, 12, 19, 26",
             "July": "3, 10, 17, 24, 31", "August": "7, 14, 21, 28",
             "September": "4, 11, 18, 25", "October": "2, 9, 16, 23, 30",
             "November": "6, 16*, 20, 30*", "December": "4, 11, 18, 28*"}
    for month, values in dates.items():
        rows.append(f"<tr><td>{month}</td><td>{values}</td></tr>")
    return "".join(rows + ["</table></body></html>"]).encode()


def test_release_calendar_parses_holiday_changes_and_dst():
    parsed = parse_release_schedule(_calendar_page(), year=2026)
    by_day = {event["scheduled_release_date"]: event for event in parsed["events"]}
    assert by_day["2026-11-16"]["holiday_delayed"] is True
    assert by_day["2026-11-20"]["scheduled_instant_utc"] == "2026-11-20T20:30:00Z"
    assert by_day["2026-07-10"]["scheduled_instant_utc"] == "2026-07-10T19:30:00Z"
    assert _report_date_for_release("2026-11-16") == "2026-11-10"
    assert _report_date_for_release("2026-11-20") == "2026-11-17"
    assert _report_date_for_release("2026-11-18") is None


def test_schedule_alert_uses_expected_report_period_and_strict_48h(tmp_path, monkeypatch):
    import fx.operations.cot_status as cot_status
    monkeypatch.setattr(cot_status, "verified_report_date_status", lambda _root, _sha, day: {
        "state": "complete" if day == "2026-11-10" else "absent",
        "verified_family_count": 8 if day == "2026-11-10" else 0,
        "required_family_count": 8})
    now_exact = datetime(2026, 11, 22, 20, 30, tzinfo=timezone.utc)  # 48h after Nov 20 event
    def fetcher(url):
        raw = _calendar_page() if url == SCHEDULE_URL else b"<html>official announcements</html>"
        return raw, url, now_exact.isoformat().replace("+00:00", "Z")
    exact = capture_schedule(tmp_path, now=now_exact, fetcher=fetcher, cot_root=tmp_path)
    assert exact["alert"]["state"] == "not_overdue"  # latest due is Nov 20, complete
    now_plus = now_exact.replace(second=1)
    def fetcher_plus(url):
        raw = _calendar_page() if url == SCHEDULE_URL else b"<html>official announcements</html>"
        return raw, url, now_plus.isoformat().replace("+00:00", "Z")
    plus = capture_schedule(tmp_path, now=now_plus, fetcher=fetcher_plus, cot_root=tmp_path)
    assert plus["alert"]["state"] == "overdue"
    assert plus["alert"]["expected_report_date"] == "2026-11-17"


def test_schedule_fetch_failure_retains_last_trusted_snapshot(tmp_path):
    now = datetime(2026, 11, 20, tzinfo=timezone.utc)
    def good(url):
        return (_calendar_page() if url == SCHEDULE_URL else b"official corrections"), url, now.isoformat().replace("+00:00", "Z")
    first = capture_schedule(tmp_path, now=now, fetcher=good, cot_root=tmp_path)
    failed = capture_schedule(tmp_path, now=now, fetcher=lambda _url: (_ for _ in ()).throw(OSError("offline")), cot_root=tmp_path)
    assert failed["state"] == "unknown"
    assert failed["last_verified_snapshot"]["schedule_source"]["sha256"] == first["schedule_source"]["sha256"]
    assert failed["alert"]["state"] == "unknown"


def test_status_turns_old_schedule_unknown_after_48h(tmp_path):
    from datetime import timedelta
    from fx.operations.cot_status import read_status, update_status
    old = datetime.now(timezone.utc) - timedelta(hours=50)
    def fetcher(url):
        raw = _calendar_page() if url == SCHEDULE_URL else b"official corrections"
        return raw, url, old.isoformat(timespec="seconds").replace("+00:00", "Z")
    snapshot = capture_schedule(tmp_path, now=old, fetcher=fetcher, cot_root=tmp_path)
    assert snapshot["state"] == "current"
    update_status({"schedule": snapshot}, tmp_path)
    reread = read_status(tmp_path)["schedule"]
    assert reread["state"] == "stale"
    assert reread["alert"]["state"] == "unknown"


def test_pull_cycle_lock_prevents_duplicate_and_steps_continue(tmp_path):
    entered, release = threading.Event(), threading.Event()
    called = []
    def runner(step):
        def run():
            called.append(step)
            if step == "fxcm_demo02":
                entered.set(); release.wait(2)
            if step == "fxcm_real03":
                raise RuntimeError("fixture failure")
            return {"state": "success", "step": step}
        return run
    runners = {name: runner(name) for name in ("fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync", "oanda_history")}
    first = PullCoordinator(tmp_path, runners).request()
    assert entered.wait(1)
    second = PullCoordinator(tmp_path, runners).request()
    assert second["cycle_id"] == first["cycle_id"]
    assert second["state"] == "already_running"
    assert read_pull_status(tmp_path)["state"] == "running"
    release.set()
    deadline = time.time() + 5
    while time.time() < deadline and read_pull_status(tmp_path)["state"] == "running":
        time.sleep(.02)
    final = read_pull_status(tmp_path)
    assert final["state"] == "completed_with_errors"
    assert called == ["fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync", "oanda_history"]
    assert [step["id"] for step in final["steps"]] == ["fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync", "oanda_history"]
    assert final["steps"][1]["state"] == "error"
    assert final["last_success_utc"] is None


def test_pull_request_from_second_process_reuses_active_cycle(tmp_path):
    from fx.operations.cot_pull import _cycle_lock, _default, _write
    active = {**_default(), "state": "running", "cycle_id": "cycle-held-by-parent"}
    _write(active, tmp_path)
    lock = _cycle_lock(tmp_path)
    try:
        code = ("import json,sys; from fx.operations.cot_pull import request_pull; "
                "print(json.dumps(request_pull(sys.argv[1])))")
        env = {**os.environ, "PYTHONPATH": str(Path.cwd() / "src")}
        proc = subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                              text=True, capture_output=True, env=env, check=True)
        result = json.loads(proc.stdout)
        assert result["state"] == "already_running"
        assert result["cycle_id"] == "cycle-held-by-parent"
        assert read_pull_status(tmp_path)["state"] == "running"
    finally:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def test_pull_respects_quiesce_and_does_not_run_steps(tmp_path):
    from fx.operations.admission import AdmissionGate
    gate = AdmissionGate(tmp_path / "runs" / "_operations")
    token = "test-quiesce-token-0001"
    gate.close(token)
    called = []
    runners = {name: (lambda name=name: called.append(name) or {"state": "success"})
               for name in ("fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync")}
    request = PullCoordinator(tmp_path, runners).request()
    deadline = time.time() + 3
    while time.time() < deadline and read_pull_status(tmp_path)["state"] == "running":
        time.sleep(.02)
    assert read_pull_status(tmp_path)["state"] == "quiesced"
    assert called == []
    gate.release(token)


def test_cot_daemon_waits_for_admission_reopen_then_keeps_normal_interval(tmp_path, monkeypatch):
    from fx.operations import cot_service
    from fx.operations.admission import AdmissionGate
    gate = AdmissionGate(tmp_path / "runs" / "_operations")
    token = "daemon-quiesce-token-0001"
    gate.close(token)
    results = iter([{"state": "waiting_for_admission", "retryable_admission_closed": True},
                    {"state": "success"}])
    monkeypatch.setattr(cot_service, "_service_cycle", lambda *_args: next(results))

    class StopAfterResume:
        def __init__(self):
            self.waits = []

        def wait(self, seconds):
            self.waits.append(seconds)
            if len(self.waits) == 1:
                gate.release(token)
                return False
            return True

    stop = StopAfterResume()
    result = cot_service.daemon("cot-poll", interval_seconds=900, root=tmp_path,
                                stop_event=stop)
    assert result["state"] == "success"
    assert stop.waits == [cot_service.ADMISSION_RETRY_SECONDS, 900]


def test_quiesced_cot_cycle_is_waiting_state_and_preserves_last_real_error(tmp_path, monkeypatch):
    from fx.operations import cot_service
    from fx.operations.admission import AdmissionGate
    from fx.operations.cot_status import read_status, update_status
    gate = AdmissionGate(tmp_path / "runs" / "_operations")
    gate.close("cycle-quiesce-token-0001")
    update_status({"poll": {"state": "error", "error_summary": "verified prior failure",
                             "last_attempt_utc": "2026-11-19T00:00:00Z"}}, tmp_path)
    monkeypatch.setattr(cot_service, "_run_poll_once",
                        lambda *_args: (_ for _ in ()).throw(AssertionError("must not run under quiesce")))
    result = cot_service._service_cycle(tmp_path, "cot-poll")
    assert result["state"] == "waiting_for_admission"
    assert "error_summary" not in result
    assert result["last_error"]["error_summary"] == "verified prior failure"
    saved = read_status(tmp_path)["poll"]
    assert saved["state"] == "waiting_for_admission"
    assert "error_summary" not in saved
    assert saved["last_error"]["state"] == "error"
    gate.release("cycle-quiesce-token-0001")


def test_poll_lock_skip_is_busy_and_does_not_advance_success_timestamp(tmp_path, monkeypatch):
    from fx.operations import cot_service
    from fx.operations.cot_status import read_status, update_status

    update_status({"poll": {"state": "success", "last_success_utc": "2026-11-19T12:00:00Z"}},
                  tmp_path)
    monkeypatch.setattr(cot_service, "_run_poll_once",
                        lambda _root: {"skipped": "another COT poll instance is active"})
    monkeypatch.setattr(cot_service, "refresh_release_status",
                        lambda **_kwargs: pytest.fail("busy skip is not a poll success"))
    result = cot_service.poll_once_and_refresh(tmp_path, began=1790000000)
    assert result["state"] == "busy"
    assert result["retryable_lease_contention"] is True
    assert result["last_success_utc"] == "2026-11-19T12:00:00Z"
    assert read_status(tmp_path)["poll"]["state"] == "busy"
    assert read_status(tmp_path)["poll"]["last_success_utc"] == "2026-11-19T12:00:00Z"


def test_persistent_service_cli_requires_manager_owned_supervisor(tmp_path, monkeypatch, capsys):
    from fx.operations import cot_service

    monkeypatch.setattr(cot_service, "_root", lambda: tmp_path)
    monkeypatch.setattr(cot_service, "_manager_supervisor_valid", lambda *_args: False)
    with pytest.raises(SystemExit) as exc:
        cot_service.main(["poll-daemon", "--interval-seconds", "900"])
    assert exc.value.code == 2
    assert "scripts/system_manager.py start cot-poll" in capsys.readouterr().err


def test_manager_supervisor_receipt_and_held_lock_are_verified(tmp_path, monkeypatch):
    import fcntl
    from fx.operations import cot_service

    root = tmp_path
    service = "cot-poll"
    state_dir = root / ".cache" / "service-manager" / "services"
    state_dir.mkdir(parents=True)
    lock_path = state_dir / f"{service}.lock"
    lock_path.touch()
    lock = lock_path.open("a+")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    (state_dir / f"{service}.json").write_text(json.dumps({
        "service": service, "state": "running", "child_pid": 5100,
        "supervisor_pid": 4100}), encoding="utf-8")
    monkeypatch.setenv("FX_MANAGER_SERVICE", service)
    monkeypatch.setenv("FX_MANAGER_LOCK_FILE", str(lock_path))
    monkeypatch.setenv("FX_MANAGER_STATE_FILE", str(state_dir / f"{service}.json"))
    monkeypatch.setattr(cot_service.os, "getpid", lambda: 5100)
    monkeypatch.setattr(cot_service.os, "getppid", lambda: 4100)
    try:
        assert cot_service._manager_supervisor_valid(root, service)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _bridge_status(tmp_path, *, gaps=None, symbols=None, source_id="fxcm-usddemo02",
                   server="FXCM-USDDemo02", last_seen=None):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    state = {"running": True, "updated_at": now,
             "config": {"stale_after_s": 30, "heartbeat_s": 10},
             "sources": {source_id: {"server": server, "instance": None, "connected": True,
                 "last_seen": last_seen or now,
                 "symbols": symbols if symbols is not None else {"EURUSD": {
                     "last_live_bar": now, "counts": {"backfill": 0},
                     "gaps": gaps or {}}}}}}
    path = tmp_path / "bridge" / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return path, state


def test_bridge_reconcile_distinguishes_identity_offline_stale_and_source_empty(tmp_path, monkeypatch):
    from fx.data import quality
    monkeypatch.setattr(quality, "open_mask", lambda times, session: [True] * len(times))
    from fx.operations.bridge_reconcile import request_for_source
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    state_path, _ = _bridge_status(tmp_path, last_seen="2020-01-01T00:00:00Z")
    result = request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")
    assert result["state"] == "offline"
    state_path, _ = _bridge_status(tmp_path, server="Other Server")
    assert request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")["state"] == "identity_mismatch"
    state_path, state = _bridge_status(tmp_path, source_id="fxcm-usddemo02-i-aa", server="FXCM-USDDemo02")
    state["sources"]["fxcm-usddemo02-i-bb"] = state["sources"]["fxcm-usddemo02-i-aa"]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    ambiguous = request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")
    assert ambiguous["state"] == "ambiguous"
    gap = {"g1": {"start": "2026-11-20T00:00:00Z", "end": "2026-11-20T00:02:00Z",
                   "status": "source_empty", "asked": 0}}
    state_path, _ = _bridge_status(tmp_path, gaps=gap)
    source_empty = request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")
    assert source_empty["state"] == "partial"
    assert len(source_empty["source_empty_gaps"]) == 1
    stale_symbol = {"EURUSD": {"last_live_bar": "2020-01-01T00:00:00Z", "counts": {}, "gaps": {}}}
    state_path, _ = _bridge_status(tmp_path, symbols=stale_symbol)
    assert request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")["state"] == "partial"


def test_bridge_reconcile_requires_every_symbol_contiguous_before_completed(tmp_path, monkeypatch):
    from fx.data import quality
    monkeypatch.setattr(quality, "open_mask", lambda times, session: [True] * len(times))
    from fx.operations.bridge_reconcile import request_for_source, reconcile_root, consume_pending, observe_backfill
    t0, t1 = "2026-11-20T00:00:00Z", "2026-11-20T00:02:00Z"
    sym_records = {}
    for sym in ("EURUSD", "XAUUSD"):
        sym_records[sym] = {"last_live_bar": datetime.now(timezone.utc).isoformat(),
            "counts": {"backfill": 0}, "gaps": {"g": {"start": t0, "end": t1,
            "status": "open", "asked": 5}}}
    state_path, saved = _bridge_status(tmp_path, symbols=sym_records)
    request = request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")
    assert request["state"] == "requested" and request["target_count"] == 2

    class Store:
        full = {"EURUSD"}
        def read(self, source, symbol, start=None, end=None):
            if symbol not in self.full:
                return pd.DataFrame({"time": []})
            return pd.DataFrame({"time": pd.date_range(start, end, freq="min", inclusive="left")})
    class Receiver:
        symbols = {"EURUSD": {"session": {}}, "XAUUSD": {"session": {}}}
        cfg = type("Cfg", (), {"heartbeat_s": 10})()
        now = staticmethod(time.time)
        store = Store()
        state = saved
        def _sym(self, src, sym): return self.state["sources"][src]["symbols"][sym]
        def _refresh_symbol(self, src, sym, now): pass
    receiver = Receiver()
    receiver.state_path = state_path
    receipt = consume_pending(receiver, only_source="fxcm-usddemo02")[0]
    assert receipt["state"] == "awaiting_ea_bars"
    partial = observe_backfill(receiver, "fxcm-usddemo02", "EURUSD", 0, 1, [])[0]
    assert partial["state"] == "partial"
    assert partial["targets_accepted"][0]["contiguous_complete"] is True
    assert partial["targets_accepted"][1]["contiguous_complete"] is False
    receiver.store.full.add("XAUUSD")
    complete = observe_backfill(receiver, "fxcm-usddemo02", "XAUUSD", 0, 1, [])[0]
    assert complete["state"] == "completed"
    assert all(row["contiguous_complete"] for row in complete["targets_accepted"])


def test_bridge_reconcile_weekend_offline_source_is_closed_not_offline(tmp_path, monkeypatch):
    """休市時 MT4 斷線是常態：品種全部休市 ⟹ 記「closed」（不需補數），不記 offline 故障；開市時照舊 offline。"""
    from fx.data import quality
    from fx.operations.bridge_reconcile import request_for_source
    state_path, state = _bridge_status(tmp_path)
    state["sources"]["fxcm-usddemo02"]["connected"] = False
    state_path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(quality, "open_mask", lambda times, session: [False] * len(times))
    closed = request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")
    assert closed["state"] == "closed" and closed["closed_symbols"] == ["EURUSD"]
    monkeypatch.setattr(quality, "open_mask", lambda times, session: [True] * len(times))
    assert request_for_source(state_path, "fxcm-usddemo02", expected_server="FXCM-USDDemo02")["state"] == "offline"


def test_bridge_reconcile_workstation_accepts_any_server_and_locks_snapshot_until_consume(tmp_path, monkeypatch):
    from fx.data import quality
    from fx.operations.bridge_reconcile import consume_pending, reconcile_root, request_for_source

    monkeypatch.setattr(quality, "open_mask", lambda times, session: [True] * len(times))

    # 1. windows-office 登入 FXCM-USDDemo02（非 Real03），無缺口 ⟹ fresh
    state_path, _ = _bridge_status(tmp_path / "fresh", source_id="windows-office", server="FXCM-USDDemo02")
    fresh = request_for_source(state_path, "windows-office", expected_server=None)
    assert fresh["state"] == "fresh" and fresh["source_id"] == "windows-office"

    # 2. 有缺口 ⟹ requested，簽名請求快照當下 server（FXCM-USDDemo02），consume_pending 驗簽通過
    t0, t1 = "2026-11-20T00:00:00Z", "2026-11-20T00:02:00Z"
    gap = {"g": {"start": t0, "end": t1, "status": "open", "asked": 2}}
    state_path, saved = _bridge_status(tmp_path / "gap", source_id="windows-office",
                                       server="FXCM-USDDemo02", gaps=gap)
    req = request_for_source(state_path, "windows-office", expected_server=None)
    assert req["state"] == "requested" and req["source_id"] == "windows-office"
    req_file = reconcile_root(state_path) / "requests" / f"{req['request_id']}.json"
    assert json.loads(req_file.read_text(encoding="utf-8"))["expected_server"] == "FXCM-USDDemo02"

    class Receiver:
        symbols = {"EURUSD": {"session": {}}}
        cfg = type("Cfg", (), {"heartbeat_s": 10})()
        now = staticmethod(time.time)

        def __init__(self, path, state):
            self.state_path = path
            self.state = state

        def _sym(self, src, sym):
            return self.state["sources"][src]["symbols"][sym]

        def _refresh_symbol(self, src, sym, now):
            pass

    ok_receipt = consume_pending(Receiver(state_path, saved), only_source="windows-office")[0]
    assert ok_receipt["state"] == "awaiting_ea_bars"
    assert len(ok_receipt["targets_accepted"]) == 1

    # 3. 消費前工作站中途換成別的 server ⟹ consume_pending 拒絕
    state_path2, saved2 = _bridge_status(tmp_path / "switched", source_id="windows-office",
                                         server="FXCM-USDDemo02", gaps=gap)
    req2 = request_for_source(state_path2, "windows-office", expected_server=None)
    assert req2["state"] == "requested"
    saved2["sources"]["windows-office"]["server"] = "FXCM-USDReal03"
    rejected = consume_pending(Receiver(state_path2, saved2), only_source="windows-office")[0]
    assert rejected["state"] == "rejected"
    assert "source identity changed" in rejected["error_summary"]


def test_cot_pull_bridge_step_prefers_workstation_and_falls_back_to_legacy(tmp_path, monkeypatch):
    from fx.data import quality
    from fx.operations import cot_pull
    from fx.operations.bridge_reconcile import consume_pending, observe_backfill

    monkeypatch.setattr(quality, "open_mask", lambda times, session: [True] * len(times))

    # 1. windows-office 登入 FXCM-USDDemo02：fxcm_real03 步驟優先對 windows-office 對帳成功
    state_path, _ = _bridge_status(tmp_path / "ws_only", source_id="windows-office", server="FXCM-USDDemo02")
    monkeypatch.setattr(cot_pull, "_bridge_settings", lambda _root: state_path)
    res_ws = cot_pull._bridge_step(tmp_path, "fxcm_real03")
    assert res_ws["step_id"] == "fxcm_real03"
    assert res_ws["source_id"] == "windows-office"
    assert res_ws["state"] == "fresh"

    # 2. 同時存在 windows-office 與舊源 fxcm-usdreal03：優先工作站
    state_path_both, state_both = _bridge_status(tmp_path / "both", source_id="windows-office",
                                                 server="FXCM-USDDemo02")
    state_both["sources"]["fxcm-usdreal03"] = {
        **state_both["sources"]["windows-office"], "server": "FXCM-USDReal03"}
    state_path_both.write_text(json.dumps(state_both), encoding="utf-8")
    monkeypatch.setattr(cot_pull, "_bridge_settings", lambda _root: state_path_both)
    res_both = cot_pull._bridge_step(tmp_path, "fxcm_real03")
    assert res_both["source_id"] == "windows-office" and res_both["state"] == "fresh"

    # 3. 舊環境只有 fxcm-usdreal03：正常回退舊來源與舊 server 驗證
    state_path_legacy, _ = _bridge_status(tmp_path / "legacy", source_id="fxcm-usdreal03",
                                          server="FXCM-USDReal03")
    monkeypatch.setattr(cot_pull, "_bridge_settings", lambda _root: state_path_legacy)
    res_legacy = cot_pull._bridge_step(tmp_path, "fxcm_real03")
    assert res_legacy["step_id"] == "fxcm_real03"
    assert res_legacy["source_id"] == "fxcm-usdreal03"
    assert res_legacy["state"] == "fresh"

    # 4. 工作站有缺口：_bridge_step 建單 -> receiver consume_pending -> observe_backfill 完成
    t0, t1 = "2026-11-20T00:00:00Z", "2026-11-20T00:02:00Z"
    gap = {"g": {"start": t0, "end": t1, "status": "open", "asked": 1}}
    state_path_gap, saved_gap = _bridge_status(tmp_path / "ws_gap", source_id="windows-office",
                                               server="FXCM-USDDemo02", gaps=gap)
    monkeypatch.setattr(cot_pull, "_bridge_settings", lambda _root: state_path_gap)

    class Store:
        def read(self, source, symbol, start=None, end=None):
            return pd.DataFrame({"time": pd.date_range(start, end, freq="min", inclusive="left")})

    class Receiver:
        symbols = {"EURUSD": {"session": {}}}
        cfg = type("Cfg", (), {"heartbeat_s": 10})()
        now = staticmethod(time.time)
        store = Store()
        state_path = state_path_gap
        state = saved_gap

        def _sym(self, src, sym):
            return self.state["sources"][src]["symbols"][sym]

        def _refresh_symbol(self, src, sym, now):
            pass

    receiver = Receiver()
    step = {"n": 0}

    def fake_sleep(_s):
        step["n"] += 1
        if step["n"] == 1:
            consume_pending(receiver, only_source="windows-office")
        elif step["n"] == 2:
            observe_backfill(receiver, "windows-office", "EURUSD", 0, 1, [])

    monkeypatch.setattr(cot_pull.time, "sleep", fake_sleep)
    res_gap = cot_pull._bridge_step(tmp_path, "fxcm_real03")
    assert res_gap["step_id"] == "fxcm_real03"
    assert res_gap["source_id"] == "windows-office"
    assert res_gap["state"] == "completed"
    assert res_gap["receiver_receipt"]["state"] == "completed"
