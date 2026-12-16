"""Restart at generation boundaries using a disposable worker and an in-process fake provider."""
from __future__ import annotations

import multiprocessing
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from fx.genflow import state
from fx.genflow.claude import RunResult
from fx.genflow.flow import Flow, GenConfig
from fx.inbox.drop import DropIntake
from fx.inbox.plan import PlanError, PlanManager
from fx.inbox.service import conversion_of
from fx.inbox.store import Store


KEY = "doc-0123456789:I01"
SHEET = "# 這是此次呼叫產出的測試規則單\n"


def _flow(tmp, tools=None, **settings):
    cfg = GenConfig(log_dir=str(tmp / "logs"), git_commit=False, os_sandbox=False,
                    claude_bin=str(tmp / "unused-claude"), codex_bin=str(tmp / "unused-codex"),
                    max_parallel=1, **settings)
    return Flow(tmp / "strategies", cfg=cfg, tools=tools or object(), symbols={"EURUSD": {}},
                data_dir=tmp / "data", ws_root=tmp / "work", start_workers=False)


def _source(key):
    return {"text": "# 測試材料\n收盤價越過均線。", "symbol": "EURUSD", "fingerprint": key}


def _plan(flow, tmp):
    return PlanManager(flow, Store(flow.root / "_收件庫.json"), tmp / "plan.json", _source, start_thread=False)


def _crash_worker(tmp, boundary):
    class LocalTools:
        def lint(self, directory):
            assert (directory / "規則單.md").read_text(encoding="utf-8") == SHEET
            if boundary == "artifact":
                os._exit(42)
            return {"ok": True, "open_questions": []}

    flow = _flow(tmp, LocalTools())

    def fake_call(directory, role, step, task, base, ws, log_dir, *args, **kwargs):
        assert role == "sheet"
        with (tmp / "calls").open("a", encoding="utf-8") as f:
            f.write(step + "\n")
        (log_dir / "progress.txt").write_text("測試提供方收到請求\n", encoding="utf-8")
        if boundary == "provider":
            os._exit(42)
        (ws / "strategies" / directory.name / "規則單.md").write_text(SHEET, encoding="utf-8")
        return RunResult(rc=0, outcome="ok")

    flow._call = fake_call
    if boundary == "handoff":
        def stop_after_receipt(directory, *_args):
            assert state.read(directory)["running_step"] == "impl"
            os._exit(42)
        flow._commit = stop_after_receipt
    flow.start_workers()
    flow.wait_idle(8)
    raise AssertionError("未到達指定中斷點")


def _run_to_crash(tmp, boundary):
    proc = multiprocessing.get_context("spawn").Process(target=_crash_worker, args=(tmp, boundary))
    proc.start()
    try:
        proc.join(15)
        assert proc.exitcode == 42
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        proc.close()


@pytest.mark.parametrize("boundary", ["provider", "artifact"])
def test_uncertain_step_survives_restart_without_another_call_or_a_success(tmp_path, boundary):
    first = _flow(tmp_path)
    plan = _plan(first, tmp_path)
    old_plan = plan.create([KEY], {"ruling_mode": "manual"})["plan"]
    code = old_plan["items"][0]["code"]
    plan.shutdown()
    first.shutdown()

    _run_to_crash(tmp_path, boundary)
    d = first.root / code
    assert state.read(d)["state"] == "running"
    assert (tmp_path / "calls").read_text().splitlines() == ["sheet"]
    if boundary == "artifact":
        assert (d / "規則單.md").read_text(encoding="utf-8") == SHEET

    recovered = _flow(tmp_path)
    plan = _plan(recovered, tmp_path)
    assert recovered.ai_scan() == [] and not recovered.is_active(code)
    plan.tick()
    assert plan.status()["last"]["id"] == old_plan["id"]
    assert plan.status()["last"]["counts"] == {"waiting": 1}
    assert plan.data["history"][0]["starts"] == [old_plan["items"][0]["started"]]
    st = state.read(d)
    assert st["state"] == "interrupted" and st["recovery_hold"] and not st["verify"]
    assert conversion_of(st)["outcome"] == "waiting" and not recovered.ai_will_advance(st)
    detail = recovered.detail(code)
    assert detail["state_label"] == "中斷待核實" and detail["actions"]["start"] == "sheet"
    assert detail["recovery_hold"] and "收到請求" in detail["steps"][-1]["progress_tail"]
    assert detail["steps"][-1]["finished"] is None and detail["steps"][-1]["outcome"] == "interrupted"
    assert not recovered.start([code], plan_id=old_plan["id"])["results"][code]["ok"]
    plan.shutdown()
    recovered.shutdown()

    restarted = _flow(tmp_path)
    assert state.read(d) == st and restarted.ai_scan() == []
    assert restarted.start([code])["results"][code] == {"ok": True, "step": "sheet"}
    if boundary == "artifact":
        assert (d / "規則單.md").read_text(encoding="utf-8") == SHEET
    assert (tmp_path / "calls").read_text().splitlines() == ["sheet"]
    restarted.shutdown()


def test_completed_step_hands_off_only_its_unstarted_successor(tmp_path):
    first = _flow(tmp_path)
    plan = _plan(first, tmp_path)
    old_plan = plan.create([KEY], {})["plan"]
    code = old_plan["items"][0]["code"]
    plan.shutdown()
    first.shutdown()

    _run_to_crash(tmp_path, "handoff")
    recovered = _flow(tmp_path)
    plan = _plan(recovered, tmp_path)
    assert list(recovered._queue) == [(code, "impl")]
    plan.tick()
    assert list(recovered._queue) == [(code, "impl")]
    ran = []

    def do_impl(directory):
        ran.append(directory.name)
        state.update(directory, state="skipped", running_step=None, state_note="測試完畢")

    recovered._step_impl = do_impl
    recovered.start_workers()
    try:
        assert recovered.wait_idle(5)
        assert ran == [code] and (tmp_path / "calls").read_text().splitlines() == ["sheet"]
        assert [s["step"] for s in state.read(recovered.root / code)["steps"]] == ["sheet"]
    finally:
        plan.shutdown()
        assert recovered.shutdown(timeout=5)


def test_standalone_quota_restores_original_deadline_scope_and_queued_order(tmp_path):
    profiles = {"desk": {"name": "測試", "provider": "claude", "model": "fake", "effort": "low",
                         "binary": str(tmp_path / "unused")}}
    first = _flow(tmp_path, agent_profiles=profiles)
    first._resolve_provider = lambda *_: str(tmp_path / "unused")
    first.select_agents({"sheet": "desk", "impl": None, "review": None})
    first.pause("try again in 2 hours", provider="claude", agent="desk")
    for code in ("bravo", "alpha"):
        assert first.import_items([{"code": code, "text": _source(KEY)["text"]}])["results"][0]["ok"]
        assert first.start([code])["results"][code]["ok"]
    original = (first.pause_since, first._auto_resume_at, first.pause_count)
    first.shutdown()

    recovered = _flow(tmp_path, agent_profiles=profiles)
    assert recovered.paused and recovered.pause_provider == "claude" and recovered.pause_agent == "desk"
    assert (recovered.pause_since, recovered._auto_resume_at, recovered.pause_count) == original
    assert list(recovered._queue) == [("bravo", "sheet"), ("alpha", "sheet")]
    assert recovered._auto_resume_at == datetime.fromisoformat(recovered.pause_since) + timedelta(hours=2, minutes=2)
    recovered.resume_queue()
    recovered.shutdown()
    again = _flow(tmp_path, agent_profiles=profiles)
    assert not again.paused and again.pause_count == original[2]
    again.shutdown()


@pytest.mark.parametrize("setting", ["disabled", "suspended", "paused"])
def test_legacy_quota_held_by_plan_even_after_provider_reset(tmp_path, setting):
    first = _flow(tmp_path)
    first.set_admission_check(lambda: False)
    manager = _plan(first, tmp_path)
    manager.create([KEY], {"auto_resume": setting != "disabled"})
    p = manager.data["active"]
    past = datetime.now(timezone.utc) - timedelta(hours=5)
    p["quota"] = {"active": True, "reason": "try again in 2 hours", "since": past.isoformat(),
                  "resume_at": (past + timedelta(hours=2, minutes=2)).isoformat(), "suspended": setting == "suspended"}
    if setting == "paused":
        p["state"] = "paused"
    manager._save()
    manager.shutdown()
    first.shutdown()

    for _ in range(2):
        flow = _flow(tmp_path)
        manager = _plan(flow, tmp_path)
        assert flow.paused
        with flow._cv:
            flow._maybe_auto_resume()
        manager.tick()
        assert flow.paused and not list(flow._queue)
        manager.shutdown()
        flow.shutdown()


def test_plan_gate_holds_import_until_released(tmp_path):
    flow = _flow(tmp_path)
    gate = threading.Event()
    flow.set_admission_check(gate.is_set)
    manager = _plan(flow, tmp_path)
    view = manager.create([KEY], {})["plan"]
    assert view["counts"] == {"pending": 1} and view["gate"]
    assert not state.list_dirs(flow.root) and manager.data["active"]["starts"] == []
    gate.set()
    manager.tick()
    assert len(state.list_dirs(flow.root)) == len(flow._queue) == len(manager.data["active"]["starts"]) == 1
    manager.shutdown()
    flow.shutdown()


def test_queue_resume_survives_before_plan_observes_it(tmp_path):
    first = _flow(tmp_path)
    first.set_admission_check(lambda: False)
    manager = _plan(first, tmp_path)
    manager.create([KEY], {"auto_resume": False})
    first.pause("quota")
    manager.tick()
    assert manager.status()["plan"]["quota"]["active"]
    first.resume_queue()
    manager.shutdown()
    first.shutdown()

    recovered = _flow(tmp_path)
    recovered.set_admission_check(lambda: False)
    manager = _plan(recovered, tmp_path)
    assert not recovered.paused
    manager.tick()
    assert not manager.status()["plan"]["quota"]["active"] and recovered.pause_count == 1
    manager.shutdown()
    recovered.shutdown()


def test_shutdown_returns_only_after_writer_and_scanner_exit(tmp_path):
    flow = _flow(tmp_path, ai_scan_interval_s=3600)
    entered, release = threading.Event(), threading.Event()

    def step(directory):
        entered.set()
        assert release.wait(5)
        state.update(directory, state="cancelled", running_step=None)

    flow._step_sheet = step
    flow.import_items([{"code": "writer", "text": _source(KEY)["text"]}])
    flow.start(["writer"])
    flow.start_workers()
    try:
        assert entered.wait(3)
        assert not flow.shutdown(timeout=0.01)
    finally:
        release.set()
    assert flow.shutdown(timeout=3) and not any(t.is_alive() for t in flow._threads)


@pytest.mark.parametrize("after_enqueue", [False, True])
def test_moved_file_survives_restart_and_acknowledged_plan_stays_cancelled(tmp_path, after_enqueue):
    class Crash(BaseException):
        pass

    class Catalog:
        def __init__(self, flow):
            self.directory = tmp_path / "收件"
            self._index = {}
            self.plan = _plan(flow, tmp_path)

        def rescan(self):
            path, = self.directory.rglob("*.md")
            rel = str(path.relative_to(self.directory.parent))
            self._index = {"ideas": [{"key": KEY, "path": rel}], "files": [{"kind": "packet", "rel": rel}]}
            return {"ideas": [{"key": KEY, "generation_eligible": True}]}

    def intake(catalog):
        return DropIntake(catalog, tmp_path / "投遞", log_path=tmp_path / "drop.jsonl", settle_s=0,
                          clock=lambda: time.time() + 1, start_thread=False)

    def stop():
        raise Crash

    first = _flow(tmp_path)
    first.set_admission_check(lambda: False)
    catalog = Catalog(first)
    drop = intake(catalog)
    src = drop.drop_dir / "送件.md"
    src.write_text("# 臨時收件", encoding="utf-8")
    drop.process_once()
    if after_enqueue:
        drop._finish_delivery = stop
    else:
        drop._scan_and_plan = stop
    with pytest.raises(Crash):
        drop.process_once()
    assert not src.exists() and drop._pending_path.exists()
    if after_enqueue:
        cancelled_id = catalog.plan.status()["plan"]["id"]
        catalog.plan.cancel(expected_id=cancelled_id)
    drop.shutdown()
    catalog.plan.shutdown()
    first.shutdown()

    flow = _flow(tmp_path)
    flow.set_admission_check(lambda: False)
    catalog = Catalog(flow)
    drop = intake(catalog)
    result = drop.process_once()
    assert result["moved"] == [] and not drop._pending_path.exists()
    if after_enqueue:
        assert result["planned"]["plan"] == cancelled_id and not result["planned"]["added"]
        assert catalog.plan.status()["plan"] is None and catalog.plan.status()["last"]["state"] == "cancelled"
    else:
        assert result["planned"]["added"] == [KEY] and catalog.plan.status()["plan"]["total"] == 1
    drop.shutdown()
    catalog.plan.shutdown()
    flow.shutdown()


def test_unreadable_plan_never_becomes_an_empty_plan(tmp_path):
    flow = _flow(tmp_path)
    path = tmp_path / "plan.json"
    path.write_bytes(b"{bad")
    with pytest.raises(PlanError, match="無法讀取"):
        _plan(flow, tmp_path)
    assert path.read_bytes() == b"{bad"
    flow.shutdown()


def test_inbox_shutdown_waits_for_active_plan_and_drop_threads(tmp_path, monkeypatch):
    flow = _flow(tmp_path)
    plan_busy, drop_busy, release = threading.Event(), threading.Event(), threading.Event()

    def block_plan(self):
        plan_busy.set()
        release.wait(5)

    def block_drop():
        drop_busy.set()
        release.wait(5)
        return False

    monkeypatch.setattr(PlanManager, "tick", block_plan)
    plan = PlanManager(flow, None, tmp_path / "plan.json", None, tick_s=0.01)
    from types import SimpleNamespace
    drop = DropIntake(SimpleNamespace(directory=tmp_path / "收件"), tmp_path / "投遞",
                      log_path=tmp_path / "drop.jsonl", interval_s=0.01, should_run=block_drop)
    try:
        assert plan_busy.wait(2) and drop_busy.wait(2)
        assert not plan.shutdown(timeout=0.01) and not drop.shutdown(timeout=0.01)
    finally:
        release.set()
    assert plan.shutdown(timeout=2) and drop.shutdown(timeout=2)
    flow.shutdown()


def _lost_service(tmp):
    import subprocess
    import sys
    from fx.genflow import service, worker_process

    # A separate, quiet process acts like a provider that has received a request
    # and has not finished yet. It cannot access the service lock descriptor.
    command = """
import os, signal, sys, time
from pathlib import Path
try:
    os.fstat(int(sys.argv[1]))
except OSError:
    pass
else:
    sys.exit(2)
signal.signal(signal.SIGTERM, lambda *_: Path('closing').touch())
Path('received').touch()
time.sleep(8)
Path('late-write').touch()
"""
    with service._ownership(tmp / "lease", "a" * 32) as fd:
        worker_process.bind_owner(fd)
        proc = worker_process.launch([sys.executable, "-I", "-c", command, str(fd)], cwd=tmp,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 6
        while not (tmp / "received").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        os._exit(42)


def test_silent_child_holds_lease_until_service_crash_cleanup(tmp_path):
    from fx.genflow import service

    proc = multiprocessing.get_context("spawn").Process(target=_lost_service, args=(tmp_path,))
    proc.start()
    try:
        proc.join(12)
        assert proc.exitcode == 42
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        proc.close()
    directory = tmp_path / "lease"
    deadline = time.monotonic() + 6
    while not (tmp_path / "closing").exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    with pytest.raises(RuntimeError, match="已有"):
        with service._ownership(directory, "b" * 32):
            pytest.fail("舊的呼叫尚未退出就取得生成權")
    while service._holder(directory) is not None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    with service._ownership(directory, "b" * 32):
        assert not (tmp_path / "late-write").exists()


def test_ai_task_resumes_same_step_after_crash_and_stops_after_repeated_interruptions(tmp_path):
    """用戶 12-08：生成流程不等人。AI 補完任務被服務重啟打斷 ⟹ 自動從同一步續跑；同一步連續中斷 3 次才停下核實。"""
    first = _flow(tmp_path, ai_autopilot=True)
    plan = _plan(first, tmp_path)
    code = plan.create([KEY], {"ruling_mode": "ai"})["plan"]["items"][0]["code"]
    plan.shutdown()
    first.shutdown()
    d = first.root / code
    for n in (1, 2, 3):
        _run_to_crash(tmp_path, "provider")
        assert (tmp_path / "calls").read_text().splitlines() == ["sheet"] * n
        flow = _flow(tmp_path, ai_autopilot=True)
        st = state.read(d)
        assert st["state"] == "interrupted" and bool(st["recovery_hold"]) is (n == 3)
        if n < 3:
            assert conversion_of(st)["outcome"] != "waiting" and flow.ai_will_advance(st)
            assert flow.ai_scan() == [code] and flow.is_active(code)
            assert state.read(d)["queued_step"] == "sheet"
            flow.shutdown()
    assert not flow.ai_will_advance(st) and flow.ai_scan() == []
    assert flow.detail(code)["state_label"] == "中斷待核實"
    assert flow.start([code])["results"][code] == {"ok": True, "step": "sheet"}
    flow.shutdown()


def test_ai_task_stopped_gracefully_is_resumed_by_plan(tmp_path):
    first = _flow(tmp_path, ai_autopilot=True)
    plan = _plan(first, tmp_path)
    code = plan.create([KEY], {"ruling_mode": "ai"})["plan"]["items"][0]["code"]
    d = first.root / code
    state.update(d, state="running", running_step="sheet", queued_step=None, last_step="sheet")
    rec, _ = first._new_step(d, "sheet")
    first._finish_step(d, rec, state="interrupted", note="平台關閉")
    st = state.read(d)
    assert st["recovery_hold"] is False and st["steps"][-1]["outcome"] == "interrupted"
    plan.shutdown()
    first.shutdown()
    second = _flow(tmp_path, ai_autopilot=True)
    plan = _plan(second, tmp_path)
    plan.tick()
    assert second.is_active(code) and plan.status()["plan"]["counts"] == {"running": 1}
    plan.shutdown()
    second.shutdown()
