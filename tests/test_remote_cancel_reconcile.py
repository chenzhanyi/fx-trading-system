"""遠端取消未確認紀錄的自動重新確認，以及系統核心頁的模式防抖。

全部離線：SSH 由替身取代，紀錄檔放在 tmp_path，不碰真實 strategies/。
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import threading

import pytest

from fx.shadow.hosts import Host
from fx.web import optimize_remote
from test_genflow_service_ui import ORIGIN, chromium, console  # noqa: F401


NOW = dt.datetime(2026, 11, 24, 12, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def diag(tmp_path, monkeypatch):
    path = tmp_path / "svc" / "remote-cancel-uncertain.json"
    monkeypatch.setattr(optimize_remote, "_CANCEL_DIAGNOSTIC", path)
    monkeypatch.setattr(optimize_remote, "_ps", lambda *a, **k: pytest.fail("SSH must not run"))
    return path


def _host(tmp_path, host_id="windows-office"):
    return Host(id=host_id, host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")


def _write(path, pending):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"updated": "x", "pending": pending}), encoding="utf-8")


def _pending(path):
    return json.loads(path.read_text(encoding="utf-8"))["pending"]


def _entry(tag, reason="cancel_confirmed_failed", recorded_at=None, host_id="windows-office"):
    row = {"host_id": host_id, "tag": tag, "job_dir": f"jobs/{tag}-abcd1234", "reason": reason}
    if recorded_at is not None:
        row["recorded_at"] = recorded_at.isoformat()
    return row


def test_record_adds_timestamp(diag, tmp_path):
    optimize_remote._record_cancel_uncertain(_host(tmp_path), "opt-a-01", "jobs/opt-a-01-x", "cancel_in_progress")
    (row,) = _pending(diag)
    assert row["tag"] == "opt-a-01" and row["reason"] == "cancel_in_progress"
    assert dt.datetime.fromisoformat(row["recorded_at"]).tzinfo is not None


def test_reconcile_clears_confirmed_stale_entries_and_removes_workspace(diag, tmp_path):
    host = _host(tmp_path)
    _write(diag, [_entry("opt-a-01"), _entry("opt-a-02", recorded_at=NOW - dt.timedelta(hours=3))])
    calls, removed = [], []

    def cancel(h, job_dir, manifest, expected_python, *, prevent_start=False):
        calls.append((h.id, job_dir, manifest, expected_python, prevent_start))
        return True

    out = optimize_remote.reconcile_cancel_uncertain(
        load_hosts_fn=lambda: {host.id: host}, cancel_fn=cancel,
        remove_fn=lambda h, job_dir: removed.append(job_dir), now=NOW)
    assert sorted(out["cleared"]) == ["opt-a-01", "opt-a-02"]
    assert _pending(diag) == []
    assert removed == ["jobs/opt-a-01-abcd1234", "jobs/opt-a-02-abcd1234"]
    expected_py = host.worker_path("runtime/python.exe").replace("/", "\\")
    assert calls[0] == ("windows-office", "jobs/opt-a-01-abcd1234",
                        host.worker_path("jobs/opt-a-01-abcd1234/manifest.json"), expected_py, True)


def test_reconcile_keeps_unconfirmed_and_counts_attempts(diag, tmp_path):
    host = _host(tmp_path)
    _write(diag, [_entry("opt-a-01")])

    def boom(*a, **k):
        raise OSError("network down")

    for _ in range(2):
        out = optimize_remote.reconcile_cancel_uncertain(
            load_hosts_fn=lambda: {host.id: host}, cancel_fn=boom,
            remove_fn=lambda *a: pytest.fail("must not remove"), now=NOW)
        assert out["kept"] == ["opt-a-01"]
    (row,) = _pending(diag)
    assert row["attempts"] == 2 and row["last_attempt"]
    out = optimize_remote.reconcile_cancel_uncertain(
        load_hosts_fn=lambda: {host.id: host}, cancel_fn=lambda *a, **k: False,
        remove_fn=lambda *a: pytest.fail("must not remove"), now=NOW)
    assert out["kept"] == ["opt-a-01"] and _pending(diag)[0]["attempts"] == 3


def test_reconcile_skips_fresh_in_progress_active_and_unknown_host(diag, tmp_path):
    host = _host(tmp_path)
    _write(diag, [
        _entry("opt-a-01", reason="cancel_in_progress", recorded_at=NOW - dt.timedelta(minutes=2)),
        _entry("opt-a-02"),
        _entry("opt-a-03", host_id="gone-host"),
        _entry("opt-a-04", reason="cancel_in_progress", recorded_at=NOW - dt.timedelta(minutes=30)),
    ])
    seen = []
    out = optimize_remote.reconcile_cancel_uncertain(
        load_hosts_fn=lambda: {host.id: host},
        cancel_fn=lambda h, job_dir, *a, **k: seen.append(job_dir) or True,
        remove_fn=lambda *a: None, active_tags_fn=lambda: {"opt-a-02"}, now=NOW)
    assert seen == ["jobs/opt-a-04-abcd1234"]
    assert out["cleared"] == ["opt-a-04"]
    assert sorted(x["tag"] for x in _pending(diag)) == ["opt-a-01", "opt-a-02", "opt-a-03"]


def test_reconcile_does_not_clear_newer_entry_for_same_tag(diag, tmp_path):
    host = _host(tmp_path)
    _write(diag, [_entry("opt-a-01")])

    def cancel(h, job_dir, *a, **k):
        # 重新確認的同時，同一個標記的新一輪運行記下了新的取消紀錄
        optimize_remote._record_cancel_uncertain(h, "opt-a-01", "jobs/opt-a-01-new", "cancel_in_progress")
        return True

    optimize_remote.reconcile_cancel_uncertain(load_hosts_fn=lambda: {host.id: host}, cancel_fn=cancel,
                                               remove_fn=lambda *a: None, now=NOW)
    (row,) = _pending(diag)
    assert row["job_dir"] == "jobs/opt-a-01-new"


def test_reconcile_never_raises(diag, tmp_path):
    _write(diag, [_entry("opt-a-01")])

    def bad_hosts():
        raise ValueError("bad config")

    assert optimize_remote.reconcile_cancel_uncertain(load_hosts_fn=bad_hosts)["cleared"] == []
    host = _host(tmp_path)

    def bad_active():
        raise RuntimeError("x")

    out = optimize_remote.reconcile_cancel_uncertain(
        load_hosts_fn=lambda: {host.id: host}, cancel_fn=lambda *a, **k: pytest.fail("must not cancel"),
        active_tags_fn=bad_active, now=NOW)
    assert out == {"cleared": [], "kept": [], "skipped": []}
    assert len(_pending(diag)) == 1
    diag.write_text("not json", encoding="utf-8")
    assert optimize_remote.reconcile_cancel_uncertain(load_hosts_fn=lambda: {})["cleared"] == []


def test_reconcile_with_no_file_does_not_load_hosts(diag):
    assert optimize_remote.reconcile_cancel_uncertain(
        load_hosts_fn=lambda: pytest.fail("must not load"))["cleared"] == []


def test_server_reconcile_loop_runs_and_stops(monkeypatch):
    from fx.web import server as srv_mod

    calls, ran = [], threading.Event()
    monkeypatch.setattr(optimize_remote, "RECONCILE_FIRST_DELAY_S", 0.01)
    monkeypatch.setattr(optimize_remote, "RECONCILE_INTERVAL_S", 0.01)

    def fake(**kw):
        calls.append(kw)
        ran.set()
        return {}

    monkeypatch.setattr(optimize_remote, "reconcile_cancel_uncertain", fake)
    fake_server = type("S", (), {})()
    fake_server._workstation_stop = threading.Event()
    fake_server._active_optimize_tags = lambda: set()
    t = threading.Thread(target=srv_mod.Server._cancel_reconcile_loop, args=(fake_server,), daemon=True)
    t.start()
    assert ran.wait(5)
    fake_server._workstation_stop.set()
    t.join(5)
    assert not t.is_alive()
    assert calls[0]["stop"] is fake_server._workstation_stop
    assert callable(calls[0]["active_tags_fn"])


# ── 系統核心頁：模式防抖（node 跑真實的 core.js 純函式） ──────────────────────
def _run_core(tmp_path, body):
    from fx.web.server import STATIC_DIR

    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node")
    script = ("globalThis.window = { FX: { views: {}, h: () => null } };\n"
              + (STATIC_DIR / "js" / "core.js").read_text(encoding="utf-8")
              + "\nconst { derive, settleMode } = window.FX.core;\n" + body)
    p = tmp_path / "core_test.js"
    p.write_text(script, encoding="utf-8")
    r = subprocess.run([node, str(p)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_core_mode_debounce(tmp_path):
    out = _run_core(tmp_path, r"""
const ok = { services: [{ id: "a", state: "ready" }], dependencies: [{ id: "d", state: "available" }] };
const depBad = { services: [{ id: "a", state: "ready" }], dependencies: [{ id: "d", state: "uncertain" }] };
const svcBad = { services: [{ id: "a", state: "stopped" }], dependencies: [] };
const seq = (steps) => { let hold = null; return steps.map(([ops, unreach, tick]) => {
  hold = settleMode(hold, derive({}, ops, unreach), tick); return hold.mode; }); };
console.log(JSON.stringify({
  warnOnce: seq([[ok, false, true], [depBad, false, true], [ok, false, true]]),
  warnTwice: seq([[depBad, false, true], [depBad, false, true], [ok, false, true]]),
  warnNonPollDoesNotCount: seq([[depBad, false, true], [depBad, false, false], [depBad, false, false]]),
  unreachOnce: seq([[ok, false, true], [null, true, true], [ok, false, true]]),
  unreachTwice: seq([[null, true, true], [null, true, true]]),
  serviceImmediate: seq([[svcBad, false, true], [ok, false, true]]),
  critToWarnImmediate: seq([[svcBad, false, true], [depBad, false, true]]),
  stability: derive({}, depBad, false).stability,
}));
""")
    assert out["warnOnce"] == ["normal", "normal", "normal"]
    assert out["warnTwice"] == ["normal", "warning", "normal"]
    assert out["warnNonPollDoesNotCount"] == ["normal", "normal", "normal"]
    assert out["unreachOnce"] == ["normal", "normal", "normal"]
    assert out["unreachTwice"] == ["normal", "critical"]
    assert out["serviceImmediate"] == ["critical", "normal"]
    assert out["critToWarnImmediate"] == ["critical", "warning"]
    assert out["stability"] == 50


def test_core_tune_bar_messages_and_load(tmp_path):
    out = _run_core(tmp_path, r"""
const { buildMessages, tuneBar } = window.FX.core;
const tune = { running: 1, queued: 1, active: [
  { strategy: "s1", name: "s1", status: "running", cases_done: 12, cases_total: 27 },
  { strategy: "s2", name: "s2", status: "queued", cases_done: 0, cases_total: 5 }] };
const paused = { strategy: "s3", status: "paused", cases_done: 1, cases_total: 4 };
const mixed = { ...tune, active: [...tune.active, paused] };
const onlyPaused = { running: 0, queued: 0, active: [paused] };
console.log(JSON.stringify({
  bar: tuneBar(tune), idle: tuneBar(null), onlyQueued: tuneBar({ running: 0, queued: 2, active: [] }),
  pausedBar: tuneBar(onlyPaused), mixedBar: tuneBar(mixed), pausedLoad: derive({ tune: onlyPaused }, null, false).load,
  msgs: buildMessages({ tune: mixed }, null, false),
  loadOn: derive({ tune }, null, false).load, loadOff: derive({}, null, false).load,
}));
""")
    assert out["bar"][1] == "執行 1・排隊 1（12/27）" and abs(out["bar"][0] - 12 / 27) < 1e-9
    assert out["idle"] == [0, "執行 0・排隊 0"] and out["onlyQueued"][0] == 0.1
    assert out["mixedBar"] == [out["bar"][0], "執行 1・排隊 1（12/27）・暫停 1"]
    assert out["pausedBar"] == [0, "執行 0・排隊 0・暫停 1"] and out["pausedLoad"] == 0
    assert out["msgs"] == ["「調優 s1：12/27 組」", "「調優 s2：排隊中」", "「調優 s3：已暫停」"]
    assert out["loadOn"] == pytest.approx(0.4) and out["loadOff"] == 0


def test_paused_tuning_event_opens_the_matching_research_status(console):
    from playwright.sync_api import expect

    page, reads, _, writes = console
    reads["/api/status"] = {"tune": {"running": 0, "queued": 0, "active": [
        {"strategy": "alpha", "name": "策略甲", "status": "paused", "cases_done": 1, "cases_total": 5}]}}
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(ORIGIN + "/#/core")
    expect(page.get_by_text("執行 0・排隊 0・暫停 1", exact=True)).to_be_visible()
    page.locator(".core-sub-btn").click()
    event = page.locator(".core-event-item.warning").filter(has_text="調優 策略甲")
    expect(event.locator(".core-event-detail")).to_have_text("已暫停")
    event.get_by_role("button", name="開啟工作台").click()
    modal = page.locator(".core-modal")
    expect(modal.locator('[data-focus-key="research-stage:tune"]')).to_contain_text("運行 0・排隊 0・暫停 1")
    expect(modal.locator(".core-mod-list li")).to_have_text("策略甲：已暫停")
    assert writes == []
