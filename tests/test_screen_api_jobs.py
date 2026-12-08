"""The browser screening endpoint dispatches a version-bound CLI job without running real screens."""
from __future__ import annotations

import http.client
import io
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fx.data import config
from fx.stratgen.sheet import file_sha256, sheet_sha256
from fx.web.optimize_manager import Optimizer
from fx.web.screen_jobs import ScreenJobManager
from fx.web.server import Server, make_server
from fx.web.worker_slots import WorkerSlots

from screen_util import freeze_now, make_strategy, mark_tuned


def test_research_auto_and_explicit_selection_never_use_shadow_only_office():
    hosts = [
        {"id": "windows-mt4", "state": "ready", "hostname": "home", "enabled": True,
         "research_enabled": True},
        {"id": "windows-office", "state": "ready", "hostname": "office", "enabled": True,
         "research_enabled": False},
    ]
    candidates, _ = ScreenJobManager._worker_options("auto", hosts)
    assert candidates == [("windows-mt4", "home")]
    candidates, reason = ScreenJobManager._worker_options("windows-office", hosts)
    assert candidates == [] and "僅供影子行情" in reason


def test_a9_auto_falls_back_to_local_only_after_home_pool_refusal(tmp_path, monkeypatch):
    import yaml
    from fx.screen import core
    from fx.screen import v2_rules

    root = tmp_path / "strategies"
    d = make_strategy(root, "a9_auto")
    frozen_path = d / "凍結.json"
    frozen_doc = json.loads(frozen_path.read_text(encoding="utf-8"))
    source_evidence = {"references": [{"uri": "idea:source", "sha256": "a" * 64}],
                       "fixed_parameters": True, "no_result_driven_edits": True}
    frozen_doc["current"]["screen_v2"] = {
        "classification": "A", "family_id": "family-a9", "source_evidence": source_evidence,
        "family_source_evidence": {"references": [{"uri": "family:source", "sha256": "b" * 64}]}}
    frozen_path.write_text(json.dumps(frozen_doc), encoding="utf-8")
    frozen = frozen_doc["current"]
    monkeypatch.setattr("fx.web.screen_jobs.strategy_snapshot",
                        lambda *_a, **_k: ("A9", {**frozen, "status": "frozen"}, None, []))
    cfg = config.settings()
    cfg["screen_v2"]["remote_a9_enabled"] = True
    monkeypatch.setattr(config, "settings", lambda: cfg)
    v2_cfg = yaml.safe_load((config.CONFIG_DIR / "screen_v2.yaml").read_text(encoding="utf-8"))
    v2_cfg["enabled"] = True
    v2_path = tmp_path / "screen_v2.yaml"
    v2_path.write_text(yaml.safe_dump(v2_cfg, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(v2_rules, "DEFAULT_CONFIG", v2_path)
    submission = core.submission_snapshot()
    job = {"id": "a9pool000001", "code": "a9_auto", "version": 1,
           "sheet_sha256": frozen["sheet_sha256"], "code_sha256": frozen["code_sha256"],
           "worker_requested": "auto", "rules_submission": submission,
           "state": "queued", "message": "等待", "progress": "等待", "worker": None,
           "worker_label": None}

    class Slots:
        def __init__(self):
            self.calls = []

        def acquire(self, worker, owner, *, job_id, probe):
            assert job_id and (probe is None if worker == "local" else probe["id"] == worker)
            self.calls.append((worker, owner))
            return worker == "local"

        def owners(self):
            return {}

        def screen_capacity(self, worker, *, probe):
            return {"free_slots": int(worker == "local"), "owner": None, "blocked": {"reason": "shadow"}}

        def release(self, *_, job_id):
            pass

    slots = Slots()
    monkeypatch.setattr(ScreenJobManager, "_run_job", lambda *_: None)
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [], worker_slots=slots)
    try:
        with manager._condition:
            manager._stopping = True
            manager._condition.notify_all()
        manager._worker.join(2)
        manager._jobs[job["id"]] = job
        manager._latest[job["code"]] = [job["id"]]
        assert submission["rules"]["mode"] == "v2"
        assert config.settings()["screen_v2"]["remote_a9_enabled"] is True
        assert manager._a9_auto_workers(job) == ("windows-mt4", "windows-office")
        # This matches the real GET /api/shadow/workers row; cache-only authority
        # comes from the trusted shadow.workers configuration, not probe output.
        host = {"id": "windows-mt4", "hostname": "home", "state": "ready",
                "enabled": True, "research_enabled": True}
        manager._hosts = [host]
        assert manager._probe_needed() is True  # local capacity wakes home-pool-refused A9 jobs
        manager._dispatch_jobs([host])
        assert slots.calls == [("windows-mt4", "screen"), ("local", "screen")]
        assert job["id"] == "a9pool000001" and job["state"] == "running" and job["worker"] == "local"
        assert "A 類工作站容量不足備援" in job["worker_label"]
        for thread in manager._workers.values():
            thread.join(2)
        slots.calls.clear()
        offline_job = {**job, "id": "a9offline0001", "state": "queued", "message": "等待",
                       "worker": None, "worker_label": None}
        manager._jobs[offline_job["id"]] = offline_job
        manager._latest[job["code"]].append(offline_job["id"])
        manager._dispatch_jobs([])
        assert slots.calls == [("local", "screen")]
        assert offline_job["state"] == "running" and offline_job["worker"] == "local"
        for thread in manager._workers.values():
            thread.join(2)
    finally:
        manager.shutdown()


@pytest.mark.parametrize(("classification", "worker", "timeframe"), [
    ("B", "auto", "H1"), ("A", "laptop", "H1"), ("A", "auto", "M1"),
])
def test_a9_pool_fallback_gate_excludes_non_a_explicit_and_m1(tmp_path, monkeypatch,
                                                              classification, worker, timeframe):
    import yaml
    from fx.screen import core
    from fx.screen import v2_rules

    root = tmp_path / "strategies"
    d = make_strategy(root, "a9_gate")
    sheet = d / "規則單.md"
    if timeframe == "M1":
        sheet.write_text(sheet.read_text(encoding="utf-8").replace("| 判定週期 | H1 |", "| 判定週期 | M1 |"),
                          encoding="utf-8")
    frozen_path = d / "凍結.json"
    frozen_doc = json.loads(frozen_path.read_text(encoding="utf-8"))
    source_evidence = {"references": [{"uri": "idea:source", "sha256": "a" * 64}],
                       "fixed_parameters": True, "no_result_driven_edits": True}
    frozen_doc["current"].update(sheet_sha256=sheet_sha256(sheet),
                                 screen_v2={"classification": classification, "family_id": "family-a9",
                                            "source_evidence": source_evidence,
                                            "family_source_evidence": {
                                                "references": [{"uri": "family:source", "sha256": "b" * 64}]}})
    frozen_path.write_text(json.dumps(frozen_doc), encoding="utf-8")
    cfg = config.settings()
    cfg["screen_v2"]["remote_a9_enabled"] = True
    monkeypatch.setattr(config, "settings", lambda: cfg)
    v2_cfg = yaml.safe_load((config.CONFIG_DIR / "screen_v2.yaml").read_text(encoding="utf-8"))
    v2_cfg["enabled"] = True
    v2_path = tmp_path / "screen_v2.yaml"
    v2_path.write_text(yaml.safe_dump(v2_cfg, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(v2_rules, "DEFAULT_CONFIG", v2_path)
    monkeypatch.setattr("fx.web.screen_jobs.strategy_snapshot",
                        lambda *_a, **_k: ("A9", {**frozen_doc["current"], "status": "frozen"}, None, []))
    manager = ScreenJobManager.__new__(ScreenJobManager)
    manager.strategies_dir = root
    job = {"worker_requested": worker, "rules_submission": core.submission_snapshot(), "code": "a9_gate",
           "version": 1, "sheet_sha256": frozen_doc["current"]["sheet_sha256"],
           "code_sha256": frozen_doc["current"]["code_sha256"]}
    assert not ScreenJobManager._a9_auto_workers(manager, job)


def _request(server, method, path, payload=None, token=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    headers = {"Host": f"127.0.0.1:{server.server_address[1]}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-FX-Token"] = token
    conn.request(method, path, json.dumps(payload) if payload is not None else None, headers)
    response = conn.getresponse()
    result = json.loads(response.read())
    conn.close()
    return response.status, result


@pytest.fixture
def screen_site(tmp_path, monkeypatch):
    root = tmp_path / "strategies"
    d = root / "sample"
    d.mkdir(parents=True)
    sheet = d / "規則單.md"
    sheet.write_text("# Sample\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | EURUSD |\n| 判定週期 | M1 |\n")
    code = d / "strategy.py"
    code.write_text("class Strategy:\n    def on_bar(self, ctx): return None\n")
    sh, cs = sheet_sha256(sheet), file_sha256(code)
    (d / "凍結.json").write_text(json.dumps({"current": {"version": 1, "date": "2026-11-14",
                                                         "frozen_at": "2026-11-14T00:00:00Z",
                                                         "sheet_sha256": sh, "code_sha256": cs}}))
    started, release = threading.Event(), threading.Event()
    monkeypatch.setattr(Server, "screen_worker_inventory", lambda _: [])

    def fake_runner(argv, env, cwd, *, on_start, on_progress):
        on_progress("門 1–2：調參段基準回測")
        on_progress('@screen-progress {"completed":0,"total":1,"worker":"local"}')
        started.set()
        release.wait(5)
        frozen = json.loads((d / "凍結.json").read_text())["current"]
        result = {"code": "sample", **{key: frozen[key] for key in ("version", "sheet_sha256", "code_sha256")},
                  "screened_at": "2026-11-14T00:00:00+00:00", "passed": False, "stopped_at": 1,
                  "gates": {"1": {"status": "fail"}}}
        (d / "篩選記錄.json").write_text(json.dumps(result))
        return 0, "篩選已完成"

    server = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data",
                         segments={"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
                                   "holdout": ["2024-01-01", None]}, symbols=config.symbols(), registry={},
                         strategies_dir=root, gen=None, token="screen-token", screen_runner=fake_runner,
                         console_opts={"roadmap_path": config.ROOT / "config" / "roadmap.yaml",
                                       "holdout_log": tmp_path / "h", "validation_log": tmp_path / "v",
                                       "cache_dir": tmp_path / "cache", "settings": config.settings(),
                                       "git_root": tmp_path, "bridge_state": tmp_path / "bridge.json",
                                       "live_dir": tmp_path / "live"})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, started, release
    release.set()
    server.shutdown()
    server.server_close()
    server.jobs.shutdown()


def test_screen_job_auth_duplicate_progress_and_current_result(screen_site):
    server, started, release = screen_site
    path = "/api/screen/sample/job"
    assert _request(server, "POST", path, {"version": 1})[0] == 403
    status, initial = _request(server, "GET", path)
    assert status == 200 and initial["state"] == "idle" and initial["eligible"] is True
    status, queued = _request(server, "POST", path, {"version": 1}, "screen-token")
    assert status == 202 and queued["state"] == "queued" and queued["id"]
    assert started.wait(3)
    status, running = _request(server, "GET", path)
    assert status == 200 and running["state"] == "running" and "門 1" in running["progress"]
    assert running["progress_detail"] == {"completed": 0, "total": 1, "worker": "local"}
    assert running["worker"] == "local" and running["worker_requested"] == "auto"
    assert running["eligible"] is False
    assert _request(server, "POST", path, {"version": 1}, "screen-token")[0] == 409
    release.set()
    for _ in range(100):
        status, done = _request(server, "GET", path)
        if done["state"] == "done":
            break
        time.sleep(0.02)
    assert done["state"] == "done" and done["record_state"] == "current"
    assert done["record_version"] == 1 and "record" not in done
    assert done["eligible"] is False
    assert _request(server, "POST", path, {"version": 1}, "screen-token")[0] == 409


def test_screen_job_rejects_wrong_version_and_bad_json(screen_site):
    server, _, _ = screen_site
    path = "/api/screen/sample/job"
    assert _request(server, "POST", path, {"version": 2}, "screen-token")[0] == 409
    assert _request(server, "POST", path, {"version": True}, "screen-token")[0] == 400
    assert _request(server, "POST", path, {"version": 1, "rerun": True}, "screen-token")[0] == 400


def _failed_attempt(server):
    path = "/api/screen/sample/job"
    original = server.screen_jobs.runner
    server.screen_jobs.runner = lambda *_args, **_kwargs: (1, "worker timed out")
    try:
        status, job = _request(server, "POST", path, {"version": 1}, "screen-token")
        assert status == 202
        for _ in range(100):
            if server.screen_jobs.get("sample")["state"] == "error":
                return job["id"]
            time.sleep(0.02)
        pytest.fail("the isolated screen did not finish")
    finally:
        server.screen_jobs.runner = original


def test_auto_switch_obeys_maintenance_then_dispatches_without_manual_submission(screen_site):
    from fx.web.server import _active_managed_work

    server, started, release = screen_site
    path, token = "/api/screen/auto-dispatch", "screen-token"
    assert _request(server, "GET", path)[1]["enabled"] is False
    assert _request(server, "POST", path, {"enabled": True})[0] == 403
    for bad in ({"enabled": "true"}, {"enabled": 1}, {"enabled": True, "worker": "local"}):
        assert _request(server, "POST", path, bad, token)[0] == 400
    server.operations_quiesce = lambda _: {}
    server.operations_release = lambda _: {}
    operations = "/api/operations/quiesce"
    status, closed = _request(server, "POST", operations, {}, token)
    assert status == 202
    assert _request(server, "POST", path, {"enabled": True}, token)[1]["state"] == "maintenance"
    assert _wait(lambda: _request(server, "GET", path)[1]["last_checked"] is not None)
    assert not started.is_set() and not server.screen_jobs.listing()["jobs"]
    assert _request(server, "POST", operations + "/release", {"token": closed["token"]}, token)[0] == 202
    assert started.wait(4)
    assert _request(server, "GET", "/api/screen/jobs")[1]["jobs"][0]["source"] == "automatic"
    assert any(j.get("kind") == "screen" and j.get("code") == "sample" for j in _active_managed_work(server))
    assert _request(server, "POST", path, {"enabled": False}, token)[1]["state"] == "disabled"
    assert server.screen_jobs.get("sample")["state"] == "running"
    release.set()
    assert _wait(lambda: server.screen_jobs.get("sample")["state"] == "done")
    assert _request(server, "GET", "/api/screen/sample/job")[1]["record_state"] == "current"
    make_strategy(server.app.strategies_dir, "another")
    assert server._auto_screen_scan([]) == []
    assert len(server.screen_jobs.listing()["jobs"]) == 1


def test_auto_reserves_unconfirmed_batch_ownership_and_active_generation(screen_site, monkeypatch):
    server, started, release = screen_site
    root = server.app.strategies_dir
    for code in ("batch_owned", "generating"):
        make_strategy(root, code)
    state_root = root.parent / ".cache"
    checkpoint = state_root / "main-batch-coordinator/checkpoint.json"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text(json.dumps({"active_batch": {"keys": ["locked"], "plan_id": "managed"}}))
    ledger = state_root / "inbox/轉換計劃.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"history": [{"id": "managed", "items": [{"key": "locked", "code": "batch_owned"}]}]}))
    monkeypatch.setattr(server.gen, "is_active", lambda code: code == "generating")
    _request(server, "POST", "/api/screen/auto-dispatch", {"enabled": True}, "screen-token")
    assert started.wait(4)
    release.set()
    assert _wait(lambda: (server.screen_jobs.get("sample") or {}).get("state") == "done")
    assert server._auto_screen_scan([]) == []
    assert not server.screen_jobs.get("batch_owned") and not server.screen_jobs.get("generating")


@pytest.fixture
def idle_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(ScreenJobManager, "_work", lambda self: None)
    hosts = [{"id": "research", "state": "ready"}, {"id": "paused", "state": "paused"},
             {"id": "offline", "state": "offline"}, {"id": "shadow", "state": "ready", "research_enabled": False},
             {"id": "low", "state": "ready", "admission": {"ok": False}}]
    slots = WorkerSlots(inventory=lambda: hosts, local_total=32768, local_free=lambda: 24576)
    manager = ScreenJobManager(tmp_path / "strategies", tmp_path / "data", state_dir=tmp_path / "_screen",
                               worker_slots=slots, worker_inventory=lambda: hosts, auto_enabled=True, cwd=tmp_path)
    yield manager, hosts
    manager.shutdown()


@pytest.mark.usefixtures("historical_class_a_screening")
@pytest.mark.parametrize("namespace", ["main", "cot-main-005-abcdef123456"])
def test_registered_batch_streams_verified_freezes_once_per_slot(idle_queue, tmp_path, monkeypatch, namespace):
    from concurrent.futures import ThreadPoolExecutor
    import yaml
    from fx.operations.batches import BatchOperations, MAIN_MANIFEST
    from fx.screen import v2_rules

    def save(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    rules = yaml.safe_load((config.CONFIG_DIR / "screen_v2.yaml").read_text())
    rules["enabled"] = True
    rule_path = tmp_path / "enabled.yaml"
    rule_path.write_text(yaml.safe_dump(rules))
    monkeypatch.setattr(v2_rules, "DEFAULT_CONFIG", rule_path)
    manager, hosts = idle_queue
    codes = ["old_freeze", "new_freeze", "wrong_source", "wrong_verify"]
    keys = ["idea-" + code for code in codes]
    families = dict(zip(keys, codes))
    fingerprints = {k: "a" * 64 for k in keys}
    batch = {"number": 1, "keys": keys, "family_ids": families, "sha256": "b" * 64,
             "idea_snapshots": {k: {"fingerprint": v} for k, v in fingerprints.items()}}
    manifest = {"coordinator_namespace": namespace, "batches": [batch]}
    digest = v2_rules.canonical_hash(manifest)
    filename = MAIN_MANIFEST if namespace == "main" else f"cot-main-batch-005-{digest[:12]}.json"
    save(tmp_path / "docs" / filename, {**manifest, "manifest_sha256": digest})
    state = tmp_path / ".cache"
    coord = state / ("main-batch-coordinator" if namespace == "main" else namespace + "-coordinator")
    save(coord / "checkpoint.json", {"manifest_sha256": digest, "active_batch": {
        "number": 1, "batch_sha256": batch["sha256"], "keys": keys, "plan_id": "p1",
        "origin_family_ids": families, "fingerprints": fingerprints}})
    plan = {"id": "p1", "state": "running", "items": []}
    ledger = state / "inbox" / "轉換計劃.json"
    dirs = []
    for key, code in zip(keys, codes):
        d = make_strategy(manager.strategies_dir, code)
        dirs.append(d)
        plan["items"].append({"key": key, "code": code, "status": "running" if code == "new_freeze" else "done"})
        path = d / "凍結.json"
        freeze = json.loads(path.read_text())
        evidence = {"references": [{"uri": "idea:fixture", "sha256": "d"*64}],
                    "fixed_parameters": True, "no_result_driven_edits": True}
        freeze["current"]["screen_v2"] = {"family_id": code, "classification": "A",
                                          "family_source_evidence": evidence, "source_evidence": evidence}
        save(path, freeze)
        save(d / "校驗記錄.json", {**freeze["current"], "passed": code != "wrong_verify"})
        save(d / "流程狀態.json", {"origin": {"key": key, "family_id": code, "plan": "p1",
                            "fingerprint": "mismatch" if code == "wrong_source" else fingerprints[key]}})
    save(ledger, {"active": plan, "history": []})

    def scan():
        return manager.submit_available(dirs, hosts, batch_members=BatchOperations.screen_members(state))

    item = [{"code": codes[0], "version": 1}]
    assert manager.submit_batch(item, only_new=True)["rejected"][0]["status"] == "deferred"
    plan["state"], plan["quota"] = "paused", {"active": True}
    save(ledger, {"active": plan, "history": []})
    assert scan() == []
    plan["state"] = "running"  # A generation quota wait consumes no research slot.
    save(ledger, {"active": plan, "history": []})
    pause = coord / "cohorts/batch-001/first-round/PAUSE"
    pause.parent.mkdir(parents=True)
    pause.touch()
    assert scan() == []
    pause.unlink()
    with ThreadPoolExecutor(max_workers=3) as pool:
        calls = [pool.submit(scan), pool.submit(scan), pool.submit(manager.submit_batch, item, only_new=True)]
        for call in calls:
            call.result()
    job, = manager.listing()["jobs"]
    assert (job["code"], job["source"], job["batch_sha256"]) == (codes[0], "automatic", batch["sha256"])
    assert scan() == []
    with manager._condition:
        manager._finish(manager._jobs[job["id"]], "skipped", "預檢未達標", "完成")
        monkeypatch.setattr("fx.web.screen_jobs.KEEP_FINISHED", 0)
        manager._save()
    assert manager.get(codes[0], 1)["id"] == job["id"]
    assert manager.submit_batch(item, only_new=True)["rejected"][0]["status"] == "skipped"
    assert scan() == []
    plan["items"][1]["status"] = "done"
    plan["state"] = "done"
    save(ledger, {"active": None, "history": [plan]})
    late, = scan()
    assert late["code"] == "new_freeze" and len(manager.listing()["jobs"]) == 2
    save(coord / "checkpoint.json", {"manifest_sha256": digest, "active_batch": None})
    with manager._condition:
        manager._save()
    assert manager.get(codes[0], 1) is None
    assert manager.submit_batch(item, only_new=True)["rejected"][0]["status"] == "skipped"


def test_auto_admits_only_idle_research_slots_and_leaves_capacity_for_manual_queue(idle_queue):
    manager, hosts = idle_queue
    root, slots = manager.strategies_dir, manager.worker_slots
    first, second, third = [make_strategy(root, code) for code in ("first", "second", "third")]
    assert slots.acquire("local", "optimize") and slots.acquire("research", "optimize")
    assert manager.submit_available([first, second], hosts) == []
    manual = manager.submit(first.name, 1, "research")
    slots.release("research", "optimize")
    assert manager.submit_available([first, second], hosts) == []
    slots.release("local", "optimize")
    receipt, = manager.submit_available([first, second, third], hosts)
    assert (receipt["code"], receipt["source"], receipt["worker_requested"]) == ("second", "automatic", "local")
    assert manager.submit_available([first, second, third], hosts) == []
    manager.cancel(manual["id"])
    receipt, = manager.submit_available([first, second, third], hosts)
    assert (receipt["code"], receipt["worker_requested"]) == ("third", "auto")
    assert manager.get("first")["state"] == "cancelled"


def test_auto_prioritizes_new_work_and_bounds_retry_across_restart_and_pruning(idle_queue, tmp_path, monkeypatch):
    manager, _ = idle_queue
    root = manager.strategies_dir
    old, new = (make_strategy(root, code) for code in ("old", "new"))
    first = manager.submit("old", 1)
    manager._finish(manager._jobs[first["id"]], "error", "工作站連線中斷", "失敗")
    fresh, = manager.submit_available([old, new], [])
    assert fresh["code"] == "new" and "retry_of" not in fresh
    manager.cancel(fresh["id"])
    retry, = manager.submit_available([old, new], [])
    assert retry["code"] == "old" and retry["retry_of"] == first["id"]
    manager._finish(manager._jobs[retry["id"]], "error", "篩選執行逾時", "失敗")
    assert manager.submit_available([old, new], []) == []
    monkeypatch.setattr("fx.web.screen_jobs.KEEP_FINISHED", 0)
    manager.set_auto_enabled(False)
    manager.shutdown()
    restored = ScreenJobManager(root, tmp_path / "data", state_dir=tmp_path / "_screen", auto_enabled=True)
    try:
        assert restored.auto_enabled is False and not restored.listing()["jobs"]
        restored.set_auto_enabled(True)
        assert restored.submit_available([old, new], []) == []
        frozen = new / "凍結.json"
        document = json.loads(frozen.read_text())
        sheet = new / "規則單.md"
        sheet.write_text(sheet.read_text() + "\n候選新版\n")
        document["current"].update(version=2, sheet_sha256=sheet_sha256(sheet))
        frozen.write_text(json.dumps(document))
        newer, = restored.submit_available([old, new], [])
        assert (newer["code"], newer["version"], newer["source"]) == ("new", 2, "automatic")
    finally:
        restored.shutdown()


@pytest.mark.usefixtures("historical_class_a_screening")
@pytest.mark.parametrize("screen_slots", [1, 2])
def test_a_idle_dispatch_fills_each_configured_slot_once(idle_queue, monkeypatch, screen_slots):
    import yaml
    from fx.screen import v2_rules
    from test_screen_v2_core_cohort import _freeze_v2

    manager, hosts = idle_queue
    cfg = config.settings()
    cfg["screen_v2"]["remote_a9_enabled"] = True
    home, office = "windows-mt4", "windows-office"
    for wid in (home, office):
        cfg["compute_pool"]["hosts"][wid]["screen_slots"] = screen_slots
    monkeypatch.setattr(config, "settings", lambda: cfg)
    rules = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    rules["enabled"] = True
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump(rules))
    hosts[:] = [_ready_research_host(wid) for wid in ("unregistered", office, home)]
    # An unregistered probe cannot grant itself cache-only research permissions.
    hosts[0]["screen_a_cache_only"] = True
    dirs = [make_strategy(manager.strategies_dir, f"eligible{i}") for i in range(2 * screen_slots + 2)]
    for directory in dirs:
        _freeze_v2(directory, directory.name, "A")
    monkeypatch.setattr(manager, "_run_job", lambda *_: None)
    assert manager.worker_slots.acquire(home, "optimize")
    assert manager.worker_slots.acquire("local", "optimize")
    first = manager.submit_available(dirs, hosts)
    assert len(first) == screen_slots
    job = manager._jobs[first[0]["id"]]
    assert [w for w, _ in manager._dispatch_options(job, hosts)[0]] == [home, office]
    assert manager.submit_available(dirs, hosts) == []
    with manager._condition:
        manager._hosts = [h.copy() for h in hosts if h["id"] != office]
        hosts[1]["state"] = "offline"
        assert not manager._probe_needed()
        hosts[1]["state"] = "ready"
        assert manager._probe_needed()
        manager._dispatch_jobs(hosts)
    assert all(manager._jobs[j["id"]]["worker"] == office for j in first)
    manager.worker_slots.release(home, "optimize")
    manager.worker_slots.release("local", "optimize")
    others = manager.submit_available(dirs, hosts)
    assert len(others) == screen_slots + 1 and not manager.submit_available(dirs, hosts)
    with manager._condition:
        manager._dispatch_jobs(hosts)
    jobs = manager.listing()["jobs"]
    assert sorted(j["worker"] for j in jobs) == sorted([home] * screen_slots + [office] * screen_slots + ["local"])
    assert len({j["code"] for j in jobs}) == 2 * screen_slots + 1
    cfg["shadow"]["workers"][office]["research_enabled"] = False
    assert manager._a9_auto_workers(job) == (home,)
    cfg["shadow"]["workers"][office]["research_enabled"] = True
    cfg["shadow"]["workers"][office]["screen_a_cache_only"] = False
    assert manager._a9_auto_workers(job) == (home,)


@pytest.mark.usefixtures("historical_class_a_screening")
def test_auto_respects_v2_evidence_tuning_validation_and_worker_constraints(idle_queue, monkeypatch):
    import yaml
    from fx.screen import core, v2_rules
    from test_screen_v2_core_cohort import _freeze_v2

    manager, _ = idle_queue
    rules = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    rules["enabled"] = True
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump(rules, allow_unicode=True))
    cfg = config.settings()
    cfg["screen_v2"]["remote_a9_enabled"] = True
    monkeypatch.setattr(config, "settings", lambda: cfg)
    home = cfg["shadow"]["home_network"]["worker_id"]
    hosts = [{"id": "another_research", "state": "ready"}, {"id": home, "state": "ready"}]
    dirs = {code: make_strategy(manager.strategies_dir, code) for code in
            ("legacy", "malformed", "unverified", "untuned", "spent", "pending", "minute", "hourly")}
    (dirs["malformed"] / "凍結.json").write_text('["broken"]')
    for code in ("unverified", "untuned", "spent", "pending", "minute", "hourly"):
        _freeze_v2(dirs[code], code, "B" if code in ("untuned", "spent", "pending") else "A")
    for code in ("untuned", "spent", "pending"):
        path = dirs[code] / "凍結.json"
        payload = json.loads(path.read_text())
        payload["current"]["screen_v2"]["source_evidence"]["tunable_parameters"] = True
        path.write_text(json.dumps(payload))
    mark_tuned(dirs["untuned"]).unlink()
    broken = dirs["unverified"] / "凍結.json"
    metadata = json.loads(broken.read_text())
    metadata["current"]["screen_v2"]["source_evidence"] = {}
    broken.write_text(json.dumps(metadata))
    log = core.validation_log_path()
    for code in ("spent", "pending"):
        frozen = json.loads((dirs[code] / "凍結.json").read_text())["current"]
        sheet_hash, code_hash = frozen["sheet_sha256"], frozen["code_sha256"]
        if code == "spent":
            log.write_text(f"time\t{code}\tv1\t{sheet_hash}\t{code_hash}\n")
        else:
            flag = core.validation_pending_path(log, code, sheet_hash, code_hash)
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.touch()
    sheet = dirs["minute"] / "規則單.md"
    sheet.write_text(sheet.read_text().replace("| 判定週期 | H1 |", "| 判定週期 | M1 |"))
    freeze_now(dirs["minute"])
    _freeze_v2(dirs["minute"], "minute", "A")
    assert manager.worker_slots.acquire("local", "optimize")
    job, = manager.submit_available(dirs.values(), hosts)
    assert job["code"] == "hourly" and job["worker_requested"] == "auto"
    queued = manager._jobs[job["id"]]
    assert manager._dispatch_options(queued, hosts)[0] == [(home, home)]
    cfg["screen_v2"]["remote_a9_enabled"] = False
    assert manager._dispatch_options(queued, hosts)[0] == [("local", "本機")]
    assert manager.submit_available(dirs.values(), hosts) == []
    manager.cancel(job["id"])
    manager.worker_slots.release("local", "optimize")
    minute, = manager.submit_available(dirs.values(), hosts)
    assert minute["code"] == "minute" and minute["worker_requested"] == "local"

    # A queued worker must not execute under a new classification on the same sheet and code.
    changed = dirs["minute"] / "凍結.json"
    payload = json.loads(changed.read_text())
    meta = payload["current"]["screen_v2"]
    meta["classification"] = "B"
    meta["source_evidence"]["tunable_parameters"] = True
    changed.write_text(json.dumps(payload))
    mark_tuned(dirs["minute"])
    queued = manager._jobs[minute["id"]]
    queued.update(state="running", worker="local")
    manager.runner = lambda *a, **kw: pytest.fail("worker ran after classification changed")
    manager._execute(queued)
    assert queued["state"] == "error" and "篩選分類已改變" in queued["message"]


@pytest.mark.parametrize("intervention", ["disable", "manual_submit"])
def test_operator_action_during_strategy_scan_prevents_automatic_admission(idle_queue, monkeypatch, intervention):
    from fx.web import screen_jobs

    manager, _ = idle_queue
    directory = make_strategy(manager.strategies_dir, "sample")
    entered, resume = threading.Event(), threading.Event()
    original = screen_jobs.strategy_snapshot
    def snapshot(*args, **kwargs):
        if threading.current_thread() is scan:
            entered.set()
            assert resume.wait(3)
        return original(*args, **kwargs)
    monkeypatch.setattr(screen_jobs, "strategy_snapshot", snapshot)
    result = []
    scan = threading.Thread(target=lambda: result.extend(manager.submit_available([directory], [])))
    scan.start()
    try:
        assert entered.wait(2)
        if intervention == "disable":
            manager.set_auto_enabled(False)
        else:
            manager.submit(directory.name, 1, "local")
    finally:
        resume.set()
        scan.join(3)
    assert not scan.is_alive() and result == []
    jobs = manager.listing()["jobs"]
    assert len(jobs) == int(intervention == "manual_submit") and not any(j.get("source") == "automatic" for j in jobs)


def test_switch_save_error_restores_the_previous_preference(idle_queue, monkeypatch):
    from fx.web.api import ApiError
    manager, _ = idle_queue
    def no_space():
        raise OSError("disk full")
    with monkeypatch.context() as patch:
        patch.setattr(manager, "_save", no_space)
        with pytest.raises(ApiError) as refused:
            manager.set_auto_enabled(False)
    assert refused.value.status == 503 and manager.auto_enabled is True


def test_auto_skips_restored_older_freeze_and_deterministic_error(idle_queue):
    manager, _ = idle_queue
    d = make_strategy(manager.strategies_dir, "restored")
    freeze = d / "凍結.json"
    document = json.loads(freeze.read_text())
    for version in (3, 1):
        document["current"]["version"] = version
        freeze.write_text(json.dumps(document))
        job = manager.submit(d.name, version)
        manager._finish(manager._jobs[job["id"]], "error", "篩選執行逾時", "失敗")
    assert manager.submit_available([d], []) == []
    document["current"]["version"] = 2
    freeze.write_text(json.dumps(document))
    assert manager.submit_available([d], []) == []
    new = make_strategy(manager.strategies_dir, "deterministic")
    failed = manager.submit(new.name, 1)
    manager._finish(manager._jobs[failed["id"]], "error", "拒絕篩選：家族證據衝突", "失敗")
    assert manager.submit_available([d, new], []) == []


def test_failed_attempt_can_be_retried_once_and_completed_result_retires_action(screen_site):
    server, started, release = screen_site
    path = "/api/screen/sample/job"
    original = _failed_attempt(server)
    action = _request(server, "GET", path)[1]["recovery"]
    assert action == {"kind": "retry", "from_version": 1, "job_id": original, "worker": "auto"}
    assert _request(server, "POST", path, {"version": 1, "retry_of": "0" * 12}, "screen-token")[0] == 409
    request = {"version": 1, "retry_of": original, "worker": "local"}
    status, retry = _request(server, "POST", path, request, "screen-token")
    assert status == 202 and retry["id"] != original and retry["retry_of"] == original
    assert started.wait(3)
    assert _request(server, "POST", path, request, "screen-token")[0] == 409
    release.set()
    for _ in range(100):
        if server.screen_jobs.get("sample")["state"] == "done":
            break
        time.sleep(0.02)
    detail = _request(server, "GET", path)[1]
    assert detail["record_state"] == "current" and detail["recovery"] is None
    assert _request(server, "POST", path, request, "screen-token")[0] == 409
    jobs = _request(server, "GET", "/api/screen/jobs")[1]["jobs"]
    assert {(j["id"], j["state"]) for j in jobs} == {(original, "error"), (retry["id"], "done")}


@pytest.mark.usefixtures("historical_class_a_screening")
def test_legacy_freeze_refused_before_queue_and_only_an_eligible_new_version_can_run(screen_site):
    import yaml
    from fx.screen import v2_rules
    from test_screen_v2_core_cohort import _freeze_v2

    server, started, release = screen_site
    path, listing = "/api/screen/sample/job", "/api/screen/jobs"
    original = _failed_attempt(server)
    rules = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    rules["enabled"] = True
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump(rules, allow_unicode=True))
    detail = _request(server, "GET", path)[1]
    assert detail["legacy_screen"] and not detail["eligible"] and detail["recovery"] is None
    assert "兩輪制" in " ".join(detail["reasons"])
    assert _request(server, "POST", path, {"version": 1}, "screen-token")[0] == 409
    status, batch = _request(server, "POST", listing, {"items": [{"code": "sample", "version": 1}]}, "screen-token")
    assert status == 202 and not batch["jobs"] and "兩輪制" in batch["rejected"][0]["reason"]
    assert _request(server, "GET", listing)[1]["summary"]["total"] == 1

    directory = server.app.strategies_dir / "sample"
    _freeze_v2(directory, "sample-family", "A")
    assert _request(server, "GET", path)[1]["recovery"]["kind"] == "review"
    assert _request(server, "POST", path, {"version": 1, "retry_of": original}, "screen-token")[0] == 409
    sheet = directory / "規則單.md"
    sheet.write_text(sheet.read_text() + "\n## v2 修訂\n使用另一組固定參數。\n")
    frozen = directory / "凍結.json"
    doc = json.loads(frozen.read_text())
    doc["current"].update(version=2, sheet_sha256=sheet_sha256(sheet))
    frozen.write_text(json.dumps(doc))
    row = _request(server, "GET", listing)[1]["strategies"][0]
    assert row["version"] == 2 and row["eligible"] and not row["legacy_screen"]
    assert row["recovery"] == {"kind": "new_version", "from_version": 1, "worker": "local"}
    assert _request(server, "POST", path, {"version": 1}, "screen-token")[0] == 409
    assert _request(server, "POST", path, {"version": 2, "retry_of": original}, "screen-token")[0] == 409
    status, submitted = _request(server, "POST", path, {"version": 2, "worker": "auto"}, "screen-token")
    assert status == 202 and submitted["version"] == 2 and submitted["worker_requested"] == "local"
    assert started.wait(3)
    release.set()
    for _ in range(100):
        if server.screen_jobs.get("sample")["state"] == "done":
            break
        time.sleep(0.02)
    detail = _request(server, "GET", path)[1]
    assert detail["record_state"] == "current" and detail["record_version"] == 2 and detail["recovery"] is None


@pytest.mark.usefixtures("historical_class_a_screening")
@pytest.mark.parametrize("used", [False, True], ids=["unconfirmed-validation", "used-validation"])
def test_validation_usage_blocks_retry_even_if_failure_button_was_already_displayed(screen_site, used):
    import yaml
    from fx.screen import core, v2_rules
    from test_screen_v2_core_cohort import _freeze_v2

    server, _, _ = screen_site
    rules = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    rules["enabled"] = True
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump(rules, allow_unicode=True))
    frozen = _freeze_v2(server.app.strategies_dir / "sample", "validation-family", "A")
    original = _failed_attempt(server)
    path = "/api/screen/sample/job"
    assert _request(server, "GET", path)[1]["recovery"]["kind"] == "retry"
    log = core.validation_log_path()
    if used:
        log.write_text("\t".join(["UTC", "sample", "v1", frozen["sheet_sha256"], frozen["code_sha256"]]) + "\n")
    else:
        pending = core.validation_pending_path(log, "sample", frozen["sheet_sha256"], frozen["code_sha256"])
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text("{}")
    detail = _request(server, "GET", path)[1]
    assert not detail["eligible"] and detail["recovery"]["kind"] == "review"
    assert "驗證" in detail["recovery"]["reason"]
    assert _request(server, "POST", path, {"version": 1, "retry_of": original}, "screen-token")[0] == 409
    assert server.screen_jobs.listing()["summary"]["total"] == 1


def test_screen_batch_partial_results_and_existing_record(screen_site):
    server, started, _ = screen_site
    base = server.app.strategies_dir
    old = make_strategy(base, "historical")
    hashes = json.loads((old / "凍結.json").read_text())["current"]
    (old / "篩選記錄.json").write_text(json.dumps({**hashes, "name": "歷史篩選",
                                               "screened_at": "2026-11-14T10:00:00+00:00"}))
    make_strategy(base, "unfrozen", frozen=False)
    path = "/api/screen/jobs"
    items = [{"code": code, "version": version} for code, version in (
        ("sample", 1), ("sample", 1), ("historical", 1), ("sample", 2), ("missing", 1), ("sample", False))]
    assert _request(server, "POST", path, {"items": items})[0] == 403
    assert _request(server, "POST", path, {"items": items, "worker": "unknown"}, "screen-token")[0] == 400
    status, payload = _request(server, "POST", path, {"items": items, "worker": "local"}, "screen-token")
    assert status == 202
    assert [job["code"] for job in payload["jobs"]] == ["sample"]
    assert [item["status"] for item in payload["rejected"]] == ["skipped", "skipped", "rejected", "rejected", "rejected"]
    assert started.wait(3)
    status, listing = _request(server, "GET", path)
    assert status == 200 and listing["summary"]["running"] == 1 and listing["summary"]["done"] == 1
    assert [(job["code"], job["state"]) for job in listing["jobs"]] == [("sample", "running"), ("historical", "done")]
    assert listing["jobs"][1]["source"] == "record" and listing["jobs"][1]["worker"] is None
    assert not any(s["eligible"] for s in listing["strategies"])
    status, result = _request(server, "GET", "/api/status")
    assert status == 200 and result["screen"]["running"] == 1 and result["screen"]["active"][0]["code"] == "sample"


def test_screen_queue_restores_waiting_jobs_and_interrupts_running(tmp_path):
    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "waiting")
    make_strategy(root, "started")
    make_strategy(root, "later")
    host = {"id": "laptop", "state": "offline", "enabled": True}
    started, release, dispatched = threading.Event(), threading.Event(), []

    def runner(argv, env, cwd, *, on_start, on_progress):
        dispatched.append((argv[-1], env["FX_SCREEN_WORKER"]))
        started.set()
        release.wait(2)
        return 1, "fake failure"

    def manager():
        return ScreenJobManager(root, tmp_path / "data", state_dir=state,
                                worker_inventory=lambda: [host.copy()], runner=runner)

    first = manager()
    try:
        waiting = first.submit("waiting", 1, "laptop")
        ran = first.submit("started", 1, "local")
        assert started.wait(3)
        assert first.get("waiting")["message"] == "等待工作站 laptop 就緒"
        later = first.submit("later", 1, "laptop")
        stopped = threading.Thread(target=first.shutdown)
        stopped.start()
        for _ in range(100):
            if first.get("started")["state"] == "interrupted":
                break
            time.sleep(0.01)
        assert first.get("started")["state"] == "interrupted"
    finally:
        release.set()
        first.shutdown()
    stopped.join()
    host.update(state="ready", hostname="筆電")
    second = manager()
    try:
        for _ in range(100):
            if second.get("later")["state"] == "error":
                break
            time.sleep(0.02)
        assert dispatched == [("started", "local"), ("waiting", "laptop"), ("later", "laptop")]
        assert second.get("started")["id"] == ran["id"] and second.get("started")["state"] == "interrupted"
        assert second.get("waiting")["id"] == waiting["id"] and second.get("waiting")["worker_label"] == "筆電"
        assert second.get("later")["id"] == later["id"] and second.get("later")["state"] == "error"
    finally:
        second.shutdown()


def test_screen_queue_refuses_same_version_with_changed_snapshot(tmp_path):
    root, state = tmp_path / "strategies", tmp_path / "_screen"
    d = make_strategy(root, "changed")
    host = {"id": "laptop", "state": "offline", "enabled": True}
    calls = []

    def runner(*args, **kwargs):
        calls.append(args)
        raise AssertionError("changed snapshot was dispatched")

    def manager():
        return ScreenJobManager(root, tmp_path / "data", state_dir=state,
                                worker_inventory=lambda: [host.copy()], runner=runner)

    first = manager()
    try:
        first.submit("changed", 1, "laptop")
    finally:
        first.shutdown()
    code = d / "strategy.py"
    code.write_text(code.read_text() + "\n# changed\n")
    freeze_now(d)
    host["state"] = "ready"
    second = manager()
    try:
        for _ in range(100):
            if second.get("changed")["state"] == "error":
                break
            time.sleep(0.02)
        job = second.get("changed")
        assert not calls and job["state"] == "error" and "改變" in job["message"]
    finally:
        second.shutdown()


def test_screen_queue_runs_two_workers_and_waits_when_both_are_busy(tmp_path):
    root = tmp_path / "strategies"
    codes = ("alpha", "beta", "gamma")
    for code in codes:
        make_strategy(root, code)
    entered = {code: threading.Event() for code in codes}
    release = {code: threading.Event() for code in codes}
    dispatched = {}
    hosts = [{"id": wid, "state": "ready", "enabled": True} for wid in ("office", "laptop")]

    def runner(argv, env, cwd, *, on_start, on_progress):
        code = argv[-1]
        dispatched[code] = env["FX_SCREEN_WORKER"]
        entered[code].set()
        release[code].wait(5)
        return 1, "test finished"

    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: hosts, runner=runner)
    try:
        result = manager.submit_batch([{"code": code, "version": 1} for code in codes])
        assert len(result["jobs"]) == 3
        assert entered["alpha"].wait(3) and entered["beta"].wait(3)
        assert dispatched == {"alpha": "office", "beta": "laptop"}
        assert not entered["gamma"].is_set()
        assert manager.listing()["summary"]["running"] == 2
        waiting = manager.get("gamma")
        assert waiting["state"] == "queued" and "空出" in waiting["message"]
        workers = {row["id"]: row for row in manager.workers()}
        assert workers["office"]["occupancy"] == workers["laptop"]["occupancy"] == "screen"
        assert workers["local"]["available"] and not workers["auto"]["available"]
        release["alpha"].set()
        assert entered["gamma"].wait(3)
        assert dispatched["gamma"] == "office"
        assert manager.get("beta")["state"] == "running"
    finally:
        for event in release.values():
            event.set()
        manager.shutdown()


def test_two_screens_share_one_station_across_manual_batch_and_auto_admission(tmp_path):
    root = tmp_path / "strategies"
    codes = ("manual", "batched", "third")
    directories = [make_strategy(root, code) for code in codes]
    entered = {code: threading.Event() for code in codes}
    finish = {code: threading.Event() for code in codes}
    host = _ready_research_host("office")
    hosts = [host]
    settings = {"compute_pool": {"hosts": {"office": {"screen_slots": 2}}}}
    slots = WorkerSlots(settings=lambda: settings)
    probes = []

    def dispatch_inventory():
        probes.append(time.monotonic())
        return list(hosts)

    def runner(argv, env, cwd, *, on_start, on_progress):
        assert env["FX_SCREEN_WORKER"] == "office"
        entered[argv[-1]].set()
        finish[argv[-1]].wait(10)
        return 1, "test finished"

    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: hosts, dispatch_inventory=dispatch_inventory,
                               probe_interval=0.05, worker_slots=slots, runner=runner, auto_enabled=True)
    try:
        assert slots.acquire("local", "optimize")
        manager.submit("manual", 1, "office")
        assert entered["manual"].wait(3)
        worker = manager.workers()[2]
        assert (worker["screen_slots"], worker["active_screens"], worker["free_slots"]) == (2, 1, 1)
        assert worker["state"] == "ready" and worker["occupancy"] == "screen" and worker["available"]
        assert not slots.acquire("office", "optimize")
        hosts[0] = {**_ready_research_host("office"), "admission": _admission(False)}
        worker = manager.workers()[2]
        assert worker["active_screens"] == 1 and worker["free_slots"] == 0 and not worker["available"]
        assert worker["admission"]["reason"] == "commit_low"
        hosts[0] = _ready_research_host("office")

        with manager._condition:
            batch = manager.submit_batch([{"code": code, "version": 1} for code in codes[:2]], "office")
            assert [row["code"] for row in batch["jobs"]] == ["batched"]
            assert batch["rejected"][0]["status"] == "skipped"
            # The already queued batch owns the one remaining place in automatic planning.
            assert manager.submit_available(directories, hosts) == []
        assert entered["batched"].wait(3)
        assert len(probes) >= 2     # the second job arrived on a later tick, with no shared pool cache
        manager.submit("third", 1, "office")
        assert manager.get("third")["state"] == "queued" and not entered["third"].is_set()
        worker = manager.workers()[2]
        assert (worker["state"], worker["active_screens"], worker["free_slots"]) == ("busy", 2, 0)
        assert not worker["available"] and not manager.workers()[0]["available"]

        finish["batched"].set()
        assert entered["third"].wait(3) and manager.get("manual")["state"] == "running"
        assert manager.workers()[2]["active_screens"] == 2
    finally:
        for event in finish.values():
            event.set()
        manager.shutdown()
        slots.release("local", "optimize")
    assert slots.owners() == {}


def test_second_screen_uses_dispatch_probe_headroom(idle_queue, monkeypatch):
    manager, _ = idle_queue
    cfg = config.settings()
    cfg["compute_pool"]["hosts"]["research"] = {"screen_slots": 2}
    monkeypatch.setattr(config, "settings", lambda: cfg)
    for code in ("first", "second"):
        make_strategy(manager.strategies_dir, code)
    finish = threading.Event()

    def runner(*args, **kwargs):
        finish.wait(10)
        return 1, "test finished"

    manager.runner = runner
    # The cached inventory has no memory figures. This live sample only has room for one screen.
    live = _ready_research_host("research")
    live["admission"].update(physical_available_bytes=int(2.75 * GIB), required_physical_bytes=0)
    try:
        manager.submit_batch([{"code": code, "version": 1} for code in ("first", "second")], "research")
        with manager._condition:
            manager._dispatch_jobs([live])
        assert manager.get("first")["state"] == "running" and manager.get("second")["state"] == "queued"
        legacy = {"id": "research", "state": "ready"}
        with manager._condition:
            manager._hosts = [legacy]
            assert manager._probe_needed()
            manager._dispatch_jobs([legacy])
        assert manager.get("second")["state"] == "queued"
        with manager._condition:
            manager._dispatch_jobs([_ready_research_host("research")])
        assert manager.listing()["summary"]["running"] == 2
    finally:
        finish.set()


def test_screen_admission_checks_live_pause_instead_of_cached_ready(tmp_path):
    root = tmp_path / "strategies"
    make_strategy(root, "paused")
    resumed = threading.Event()
    started = threading.Event()
    ready = {"id": "office", "state": "ready", "enabled": True}

    def runner(argv, env, cwd, *, on_start, on_progress):
        assert env["FX_SCREEN_WORKER"] == "office"
        started.set()
        return 1, "test finished"

    # The live probe is throttled to every 10 s by default; shorten it so the resume is seen quickly.
    manager = ScreenJobManager(
        root, tmp_path / "data", worker_inventory=lambda: [ready],
        dispatch_inventory=lambda: [ready if resumed.is_set() else dict(ready, state="paused")], runner=runner,
        probe_interval=0.05)
    try:
        manager.submit("paused", 1, "auto")
        deadline = time.monotonic() + 3
        while "恢復接收" not in manager.get("paused")["message"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "恢復接收" in manager.get("paused")["message"]
        assert not started.is_set()
        resumed.set()
        assert started.wait(3)
    finally:
        manager.shutdown()


def test_screen_and_optimizer_share_a_worker_slot(tmp_path, monkeypatch):
    from types import SimpleNamespace

    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    slots = WorkerSlots()
    screen_started, screen_release = threading.Event(), threading.Event()
    optimizer_started, optimizer_release = threading.Event(), threading.Event()
    host = {"id": "office", "state": "ready", "enabled": True}

    def runner(*args, **kwargs):
        screen_started.set()
        screen_release.wait(5)
        return 1, "test finished"

    def run_batch(batch):
        batch["status"] = "running"
        optimizer_started.set()
        optimizer_release.wait(5)
        with optimizer.lock:
            batch["status"] = "done"
            optimizer.active.remove("office")
            slots.release("office", "optimize")

    jobs = SimpleNamespace(app=SimpleNamespace(runs_dir=tmp_path / "runs"))
    optimizer = Optimizer(jobs, worker_slots=slots)
    batch = {"created": "2026-11-14", "worker": "office", "status": "queued"}
    monkeypatch.setattr(optimizer, "_batches", lambda: [batch])
    monkeypatch.setattr(optimizer, "_run_batch", run_batch)
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host], worker_slots=slots,
                               runner=runner)
    try:
        manager.submit("sample", 1, "office")
        assert screen_started.wait(3)
        with optimizer.lock:
            optimizer._ensure_thread()
        assert not optimizer_started.wait(0.2)
        assert slots.owners() == {"office": "screen"}
        screen_release.set()
        for _ in range(100):
            if not slots.owners():
                break
            time.sleep(0.01)
        optimizer.wake.set()
        assert optimizer_started.wait(3)
        assert slots.owners() == {"office": "optimize"}
        manager.submit("sample", 1, "office")
        assert manager.get("sample")["state"] == "queued"
        assert next(row for row in manager.workers() if row["id"] == "office")["occupancy"] == "optimize"
    finally:
        screen_release.set()
        optimizer_release.set()
        manager.shutdown()
        optimizer.close()


def test_screen_shutdown_signals_running_workers_together(tmp_path, monkeypatch):
    root, state_dir = tmp_path / "strategies", tmp_path / "runs" / "_screen"
    codes = ("alpha", "beta")
    for code in codes:
        make_strategy(root, code)
    starts = {code: threading.Event() for code in codes}
    cancelled = {code: threading.Event() for code in codes}
    both_cancelling = threading.Barrier(2)
    hosts = [{"id": wid, "state": "ready", "enabled": True} for wid in ("office", "laptop")]

    def runner(argv, env, cwd, *, on_start, on_progress):
        code = argv[-1]
        on_start(code)
        starts[code].set()
        cancelled[code].wait(5)
        return 1, "test finished"

    def terminate(code):
        both_cancelling.wait(timeout=3)
        cancelled[code].set()

    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state_dir, worker_inventory=lambda: hosts,
                               runner=runner)
    monkeypatch.setattr(manager, "_terminate", terminate)
    try:
        manager.submit_batch([{"code": code, "version": 1} for code in codes])
        assert all(event.wait(3) for event in starts.values())
    finally:
        manager.shutdown()
    assert all(event.is_set() for event in cancelled.values())
    payload = json.loads((state_dir / "jobs.json").read_text())
    assert [job["state"] for job in payload["jobs"]] == ["interrupted", "interrupted"]


GIB = 1024 ** 3


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _admission(ok, *, commit=1.1, physical=16.0, reason="commit_low"):
    return {"ok": ok, "reason": None if ok else reason,
            "physical_available_bytes": int(physical * GIB), "commit_available_bytes": int(commit * GIB),
            "required_physical_bytes": 8 * GIB, "required_commit_bytes": 4 * GIB}


def _ready_research_host(wid):
    return {"id": wid, "state": "ready", "client": {"accepting": True}, "total_physical_bytes": 16 * GIB,
            "admission": _admission(True, physical=12, commit=12),
            "last_checked": datetime.now(timezone.utc).isoformat()}


@pytest.mark.parametrize("requested", ["auto", "office"])
def test_low_memory_ready_worker_keeps_job_queued_until_admission_recovers(tmp_path, requested):
    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    host = {"id": "office", "state": "ready", "enabled": True, "hostname": "辦公室", "admission": _admission(False)}
    started, dispatched = threading.Event(), []

    def runner(argv, env, cwd, *, on_start, on_progress):
        dispatched.append(env["FX_SCREEN_WORKER"])
        started.set()
        return 1, "test finished"

    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [dict(host)],
                               dispatch_inventory=lambda: [dict(host)], runner=runner, probe_interval=0.05)
    try:
        manager.submit("sample", 1, requested)
        expected = "工作站 office 已連線但記憶體餘量不足：可提交 1.1 GiB，需要 4.0 GiB"
        assert _wait(lambda: manager.get("sample")["message"] == expected)
        assert manager.get("sample")["state"] == "queued"
        # Neither an auto job nor an explicitly assigned one falls back to this machine.
        assert not started.wait(0.3) and not dispatched
        row = next(row for row in manager.workers() if row["id"] == "office")
        assert row["admission"]["ok"] is False and row["available"] is False
        assert row["admission_text"] == "記憶體餘量不足：可提交 1.1 GiB，需要 4.0 GiB"
        assert not next(row for row in manager.workers() if row["id"] == "auto")["available"]
        host["admission"] = _admission(True, commit=6.0)
        assert started.wait(3)
        assert dispatched == ["office"]
        assert manager.workers()[2]["admission_text"] == "記憶體餘量足夠：可用實體記憶體 16.0 GiB，可提交 6.0 GiB"
    finally:
        manager.shutdown()


def test_admission_text_follows_reason_and_missing_report_is_admissible(tmp_path):
    from fx.web.screen_jobs import admission_text

    physical = _admission(False, physical=3.5, commit=10.0, reason="physical_low")
    assert admission_text(physical) == "記憶體餘量不足：可用實體記憶體 3.5 GiB，需要 8.0 GiB"
    unknown = {**_admission(False), "physical_available_bytes": None, "commit_available_bytes": None,
               "reason": "memory_api_failed"}
    assert admission_text(unknown) == "記憶體餘量不足（無法取得記憶體指標）"
    assert admission_text(None) is None
    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    started = threading.Event()
    host = {"id": "office", "state": "ready", "enabled": True}
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host],
                               runner=lambda *a, **k: (started.set(), (1, "done"))[1])
    try:
        row = next(row for row in manager.workers() if row["id"] == "office")
        assert row["admission"] is None and row["admission_text"] is None and row["available"] is True
        manager.submit("sample", 1, "office")
        assert started.wait(3)
    finally:
        manager.shutdown()


def _refusing_runner(calls, *, before=None):
    def runner(argv, env, cwd, *, on_start, on_progress):
        calls.append(env["FX_SCREEN_WORKER"])
        if before:
            before()
        on_progress("門 1–2：調參段基準回測")
        on_progress('@screen-admission {"worker":"%s","reason":"工作站可用實體記憶體低於 8 GiB"}'
                    % env["FX_SCREEN_WORKER"])
        on_progress('@screen-timing {"phases":{"remote_upload":0.01,"remote_launch":0.01}}')
        return 1, "Traceback: AdmissionRefused"
    return runner


def test_admission_refusal_requeues_at_most_three_times(tmp_path, monkeypatch):
    from fx.screen import core

    monkeypatch.setattr(core, "validation_log_path", lambda override=None: tmp_path / "validation.log")
    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "sample")
    calls = []
    host = {"id": "office", "state": "ready", "enabled": True}
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, worker_inventory=lambda: [host],
                               dispatch_inventory=lambda: [host], runner=_refusing_runner(calls),
                               probe_interval=0.05)
    try:
        manager.submit("sample", 1, "office")
        assert _wait(lambda: manager.get("sample")["state"] == "error", timeout=5)
        job = manager.get("sample")
        assert calls == ["office"] * 4
        assert job["admission_requeues"] == 3
        assert "重新排隊 3 次" in job["message"] and "實體記憶體低於 8 GiB" in job["message"]
        persisted = json.loads((state / "jobs.json").read_text())["jobs"][0]
        assert persisted["admission_requeues"] == 3 and persisted["state"] == "error"
        assert persisted["timings"]["remote_upload"] == pytest.approx(0.04)
    finally:
        manager.shutdown()


def test_admission_refusal_requeue_message_and_success_after_recovery(tmp_path, monkeypatch):
    from fx.screen import core

    monkeypatch.setattr(core, "validation_log_path", lambda override=None: tmp_path / "validation.log")
    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    calls, release = [], threading.Event()
    refuse = _refusing_runner(calls)

    def runner(argv, env, cwd, *, on_start, on_progress):
        if not calls:
            return refuse(argv, env, cwd, on_start=on_start, on_progress=on_progress)
        calls.append(env["FX_SCREEN_WORKER"])
        release.wait(5)
        return 1, "second attempt finished"

    host = _ready_research_host("office")
    settings = {"compute_pool": {"hosts": {"office": {"screen_slots": 2}}}}
    slots = WorkerSlots(settings=lambda: settings, inventory=lambda: [host])
    companion = "0123456789ab"
    assert slots.acquire("office", "screen", job_id=companion)
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host],
                               dispatch_inventory=lambda: [host], worker_slots=slots, runner=runner, probe_interval=0.3)
    try:
        manager.submit("sample", 1, "office")
        assert _wait(lambda: manager.get("sample")["admission_requeues"] == 1)
        job = manager.get("sample")
        assert job["state"] == "queued" and job["worker"] is None
        assert slots.screen_capacity("office")["active_screens"] == 1
        assert "已重新排隊（第 1/3 次）" in job["message"]
        assert _wait(lambda: len(calls) == 2)
        assert manager.get("sample")["state"] == "running" and calls == ["office", "office"]
        assert slots.screen_capacity("office")["active_screens"] == 2
    finally:
        release.set()
        manager.shutdown()
        slots.release("office", "screen", job_id=companion)
    assert slots.owners() == {}


def test_admission_refusal_after_validation_marker_is_not_requeued(tmp_path, monkeypatch):
    from fx.screen import core

    log = tmp_path / "validation.log"
    monkeypatch.setattr(core, "validation_log_path", lambda override=None: log)
    root = tmp_path / "strategies"
    d = make_strategy(root, "sample")
    hashes = json.loads((d / "凍結.json").read_text())["current"]
    marker = core.validation_pending_path(log, "sample", hashes["sheet_sha256"], hashes["code_sha256"])

    def mark():
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()

    calls = []
    host = {"id": "office", "state": "ready", "enabled": True}
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host],
                               dispatch_inventory=lambda: [host], runner=_refusing_runner(calls, before=mark),
                               probe_interval=0.05)
    try:
        manager.submit("sample", 1, "office")
        assert _wait(lambda: manager.get("sample")["state"] == "error")
        job = manager.get("sample")
        assert calls == ["office"] and job["admission_requeues"] == 0
        assert "驗證段保護記錄已建立" in job["message"]
        assert marker.is_file()
    finally:
        manager.shutdown()


def test_admission_line_from_local_run_is_ignored(tmp_path):
    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    calls = []
    manager = ScreenJobManager(root, tmp_path / "data", runner=_refusing_runner(calls))
    try:
        manager.submit("sample", 1, "local")
        assert _wait(lambda: manager.get("sample")["state"] == "error")
        assert calls == ["local"] and manager.get("sample")["admission_requeues"] == 0
    finally:
        manager.shutdown()


def test_cancel_queued_refuse_running_and_resubmit(screen_site):
    server, started, release = screen_site
    make_strategy(server.app.strategies_dir, "other")
    status, _ = _request(server, "POST", "/api/screen/sample/job", {"version": 1, "worker": "local"}, "screen-token")
    assert status == 202 and started.wait(3)
    status, queued = _request(server, "POST", "/api/screen/other/job", {"version": 1, "worker": "local"}, "screen-token")
    assert status == 202 and queued["state"] == "queued"
    running_id = _request(server, "GET", "/api/screen/sample/job")[1]["id"]
    cancel = "/api/screen/jobs/{}/cancel"
    assert _request(server, "POST", cancel.format(queued["id"]), {})[0] == 403
    status, refused = _request(server, "POST", cancel.format(running_id), {}, "screen-token")
    assert status == 409 and "運行" in refused["error"]
    assert _request(server, "POST", cancel.format("0" * 12), {}, "screen-token")[0] == 404
    status, cancelled = _request(server, "POST", cancel.format(queued["id"]), {}, "screen-token")
    assert status == 200 and cancelled["state"] == "cancelled" and cancelled["finished"]
    assert _request(server, "POST", cancel.format(queued["id"]), {}, "screen-token")[0] == 409
    status, listing = _request(server, "GET", "/api/screen/jobs")
    assert listing["summary"]["cancelled"] == 1 and listing["summary"]["queued"] == 0
    detail = _request(server, "GET", "/api/screen/other/job")[1]
    assert detail["state"] == "cancelled" and detail["eligible"] is True
    status, again = _request(server, "POST", "/api/screen/other/job", {"version": 1, "worker": "local"}, "screen-token")
    assert status == 202 and again["state"] == "queued" and again["id"] != queued["id"]
    assert server.screen_jobs.worker_slots.owners() == {"local": "screen"}


def test_cancelled_job_survives_restart_and_holds_no_slot(tmp_path):
    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "waiting")
    host = {"id": "laptop", "state": "offline", "enabled": True}
    slots = WorkerSlots()

    def manager():
        return ScreenJobManager(root, tmp_path / "data", state_dir=state, worker_inventory=lambda: [dict(host)],
                                worker_slots=slots, runner=lambda *a, **k: pytest.fail("cancelled job ran"))

    first = manager()
    try:
        job = first.submit("waiting", 1, "laptop")
        assert first.cancel(job["id"])["state"] == "cancelled"
        assert not first.active_for("waiting") and not slots.owners()
    finally:
        first.shutdown()
    host["state"] = "ready"
    second = manager()
    try:
        restored = second.get("waiting")
        assert restored["state"] == "cancelled" and restored["id"] == job["id"]
        assert second.listing()["summary"]["cancelled"] == 1
        assert not second.active_for("waiting")
        time.sleep(0.2)
        assert not slots.owners()
    finally:
        second.shutdown()


def _assert_consistent(timings):
    assert timings["total"] >= 0 and "queue_wait" in timings
    parts = sum(value for key, value in timings.items() if key != "total")
    assert abs(parts - timings["total"]) <= 1.0


def test_timings_recorded_for_local_and_remote_runs(tmp_path, monkeypatch):
    from fx.screen import core

    monkeypatch.setattr(core, "validation_log_path", lambda override=None: tmp_path / "validation.log")
    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "here")
    make_strategy(root, "there")

    def runner(argv, env, cwd, *, on_start, on_progress):
        on_progress("門 1–2：調參段基準回測")
        if env["FX_SCREEN_WORKER"] != "local":
            on_progress('@screen-timing {"phases":{"remote_pack":0.01,"remote_upload":0.02,"remote_compute":0.03}}')
            on_progress("門 3：成本加重")
            on_progress('@screen-timing {"phases":{"remote_upload":0.01,"remote_compute":0.02,"bogus":5}}')
        time.sleep(0.1)
        return 1, "finished"

    host = {"id": "office", "state": "ready", "enabled": True}
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, worker_inventory=lambda: [host],
                               runner=runner)
    try:
        manager.submit("here", 1, "local")
        manager.submit("there", 1, "office")
        assert _wait(lambda: all(manager.get(code)["state"] == "error" for code in ("here", "there")))
        local, remote_job = manager.get("here")["timings"], manager.get("there")
        _assert_consistent(local)
        assert local["total"] >= 0.1 and local["other"] >= 0.09
        timings = remote_job["timings"]
        _assert_consistent(timings)
        assert timings["remote_upload"] == pytest.approx(0.03) and timings["remote_compute"] == pytest.approx(0.05)
        assert "bogus" not in timings
        assert remote_job["timings_by_gate"] == [
            {"gate": "門 1–2", "phases": {"remote_pack": 0.01, "remote_upload": 0.02, "remote_compute": 0.03}},
            {"gate": "門 3", "phases": {"remote_upload": 0.01, "remote_compute": 0.02}}]
        persisted = {job["code"]: job for job in json.loads((state / "jobs.json").read_text())["jobs"]}
        assert persisted["there"]["timings"] == timings
    finally:
        manager.shutdown()


def test_live_probe_is_skipped_while_slots_are_owned_and_throttled(tmp_path):
    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    slots = WorkerSlots()
    assert slots.acquire("office", "optimize")
    probes, started = [], threading.Event()
    host = {"id": "office", "state": "ready", "enabled": True}

    def probe():
        probes.append(time.monotonic())
        return [host]

    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host], dispatch_inventory=probe,
                               worker_slots=slots, runner=lambda *a, **k: (started.set(), (1, "done"))[1],
                               probe_interval=0.2)
    try:
        manager.submit("sample", 1, "office")
        assert _wait(lambda: "空出" in manager.get("sample")["message"])
        time.sleep(0.8)
        assert len(probes) == 1          # the only candidate stays owned: no further SSH probes
        slots.release("office", "optimize")
        with manager._condition:
            manager._condition.notify_all()
        assert started.wait(2)
        assert len(probes) == 2
    finally:
        manager.shutdown()


def test_live_probe_defaults_to_ten_second_spacing(tmp_path):
    from fx.web.screen_jobs import PROBE_INTERVAL

    assert PROBE_INTERVAL == 10.0
    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    probes = []
    host = {"id": "office", "state": "offline", "enabled": True}
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host],
                               dispatch_inventory=lambda: (probes.append(1), [host])[1],
                               runner=lambda *a, **k: pytest.fail("offline worker dispatched"))
    try:
        assert manager.probe_interval == PROBE_INTERVAL
        manager.submit("sample", 1, "office")
        assert _wait(lambda: probes)
        time.sleep(2.5)                  # the old loop probed every ~2 s
        assert len(probes) == 1
    finally:
        manager.shutdown()


def test_waiting_message_refreshes_from_cached_inventory_without_probing(tmp_path):
    root = tmp_path / "strategies"
    make_strategy(root, "first")
    make_strategy(root, "second")
    probes, started, release = [], threading.Event(), threading.Event()
    host = {"id": "office", "state": "ready", "enabled": True}

    def runner(argv, env, cwd, *, on_start, on_progress):
        started.set()
        release.wait(5)
        return 1, "done"

    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host],
                               dispatch_inventory=lambda: (probes.append(1), [host])[1], runner=runner,
                               probe_interval=0.05)
    try:
        manager.submit("first", 1, "office")
        assert started.wait(3)
        count = len(probes)
        manager.submit("second", 1, "office")    # the only candidate slot is owned: no live probe
        assert _wait(lambda: manager.get("second")["message"] == "等待工作站 office 空出運算位置")
        assert manager.get("second")["progress"] == "等待工作站 office 空出運算位置"
        time.sleep(0.3)
        assert len(probes) == count
    finally:
        release.set()
        manager.shutdown()


def test_busy_workstation_keeps_its_last_known_hostname(tmp_path):
    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    rows = [{"id": "office", "host": "127.0.0.1", "state": "ready", "enabled": True,
             "hostname": "DESKTOP-RF65F5L"}]
    started, release = threading.Event(), threading.Event()

    def runner(argv, env, cwd, *, on_start, on_progress):
        started.set()
        release.wait(5)
        return 1, "done"

    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [dict(row) for row in rows],
                               runner=runner)
    try:
        label = lambda: next(row for row in manager.workers() if row["id"] == "office")["label"]
        assert label() == "DESKTOP-RF65F5L"
        manager.submit("sample", 1, "office")
        assert started.wait(3) and manager.get("sample")["worker_label"] == "DESKTOP-RF65F5L"
        # Busy: the probe gets no worker reply and falls back to the SSH address, or reports nothing.
        rows[0] = {"id": "office", "host": "127.0.0.1", "state": "ssh_online", "enabled": True,
                   "hostname": "127.0.0.1"}
        assert label() == "DESKTOP-RF65F5L"
        rows[0] = {"id": "office", "host": "127.0.0.1", "state": "offline", "enabled": True}
        assert label() == "DESKTOP-RF65F5L"
    finally:
        release.set()
        manager.shutdown()


def test_progress_lines_are_persisted_at_most_once_per_second(tmp_path, monkeypatch):
    from fx.web import screen_jobs

    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "sample")
    emitted, release = threading.Event(), threading.Event()

    def runner(argv, env, cwd, *, on_start, on_progress):
        for index in range(50):
            on_progress(f"    完成：第 {index} 項")
        emitted.set()
        release.wait(5)
        return 1, "fake failure"

    saves = []
    real_save = screen_jobs.ScreenJobManager._save
    monkeypatch.setattr(screen_jobs.ScreenJobManager, "_save",
                        lambda self: (saves.append(time.monotonic()), real_save(self))[1])
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, runner=runner)
    try:
        manager.submit("sample", 1, "local")
        assert emitted.wait(3)
        assert len(saves) <= 3        # submit + running transition + at most one progress save
        persisted = lambda: json.loads((state / "jobs.json").read_text())["jobs"][0]
        # The last line is flushed after the interval, without another progress line.
        assert _wait(lambda: persisted()["progress"] == "    完成：第 49 項", timeout=3)
        before = len(saves)
        release.set()
        # A state transition is persisted immediately, not throttled.
        assert _wait(lambda: persisted()["state"] == "error", timeout=3)
        assert len(saves) == before + 1
    finally:
        release.set()
        manager.shutdown()


def test_jobs_file_keeps_active_jobs_and_newest_200_finished(tmp_path):
    from fx.web.screen_jobs import KEEP_FINISHED

    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "sample")
    state.mkdir()
    base = {"code": "sample", "name": "sample", "version": 1, "progress": "完成", "progress_detail": None,
            "worker_requested": "local", "worker": "local", "worker_label": "本機", "started": None,
            "sheet_sha256": "a" * 64, "code_sha256": "b" * 64}
    jobs = [{**base, "id": f"{index:012x}", "state": ("done", "error", "cancelled", "interrupted")[index % 4],
             "message": "x", "created": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00",
             "updated": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00",
             "finished": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00"} for index in range(230)]
    queued = {**base, "id": "f" * 12, "state": "queued", "message": "已排入策略篩選", "progress": "等待啟動",
              "worker_requested": "office", "worker": None, "worker_label": None,
              "created": "2025-01-01T00:00:00+00:00", "updated": "2025-01-01T00:00:00+00:00", "finished": None}
    (state / "jobs.json").write_text(json.dumps({"schema": 1, "jobs": [queued, *jobs]}))
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, worker_inventory=list,
                               runner=lambda *a, **k: pytest.fail("ran a job"))
    try:
        persisted = json.loads((state / "jobs.json").read_text())["jobs"]
        assert KEEP_FINISHED == 200 and len(persisted) == 201
        kept = {job["id"] for job in persisted}
        assert "f" * 12 in kept                                    # the old queued job is never pruned
        assert kept == {"f" * 12} | {f"{index:012x}" for index in range(30, 230)}
        assert manager.listing()["summary"]["total"] == 201
        assert manager.get("sample")["id"] == f"{229:012x}"
    finally:
        manager.shutdown()


def test_screen_failure_keeps_full_remote_traceback_in_diagnostic(screen_site, monkeypatch):
    from fx.web import screen_jobs

    server, _, _ = screen_site
    lines = ['Traceback (most recent call last):', '  File "worker.py", line 12, in run']
    lines.extend(f"diagnostic line {index:03d} payload={'x' * 100}" for index in range(45))
    lines.append("RuntimeError: remote failure token=supersecret")
    full_output = "\n".join(lines) + "\n"

    class FakeProcess:
        pid = 4321
        stdout = io.StringIO(full_output)

        @staticmethod
        def wait():
            return 1

    monkeypatch.setattr(screen_jobs.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    captured = []

    def runner(argv, env, cwd, *, on_start, on_progress):
        result = screen_jobs._run_screen(argv, env, cwd, on_start=on_start, on_progress=on_progress)
        captured.append(result[1])
        return result

    server.screen_jobs.runner = runner
    submitted = server.screen_jobs.submit("sample", 1, "local")
    assert _wait(lambda: server.screen_jobs.get("sample")["state"] == "error")
    detail = server.screen_jobs.get("sample")
    listed = server.screen_jobs.listing()["jobs"]
    failed = next(job for job in listed if job["id"] == submitted["id"])
    assert "Traceback" not in detail["message"] and "supersecret" not in detail["message"]
    assert detail["diagnostic"] and detail["diagnostic"] == failed["diagnostic"]
    diagnostic = config.ROOT / detail["diagnostic"]
    saved = diagnostic.read_text(encoding="utf-8")
    assert saved.startswith(lines[0] + "\n" + lines[1])
    assert lines[-2] in saved and "RuntimeError: remote failure" in saved
    assert "token=<redacted>" in saved and "supersecret" not in saved
    assert len(saved.splitlines()) > 30 and len(saved) > 3000
    assert captured[0].spool.closed


def test_screen_ordinary_exception_is_readable_and_historical_stack_is_migrated(tmp_path):
    from fx.web.screen_jobs import ScreenJobManager

    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "sample")
    state.mkdir()
    stack = 'Traceback (most recent call last):\n  File "old.py", line 1\nValueError: old failure\n'
    old = {"code": "sample", "name": "sample", "version": 1, "progress": "發生錯誤",
           "progress_detail": None, "worker_requested": "local", "worker": "local", "worker_label": "本機",
           "started": None, "sheet_sha256": "a" * 64, "code_sha256": "b" * 64, "id": "a" * 12,
           "state": "error", "message": stack, "created": "2026-11-16T00:00:00+00:00",
           "updated": "2026-11-16T00:00:00+00:00", "finished": "2026-11-16T00:00:00+00:00"}
    (state / "jobs.json").write_text(json.dumps({"schema": 1, "jobs": [old]}))
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state,
                               cwd=tmp_path,
                               runner=lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("ordinary failure")))
    try:
        migrated = manager.get("sample")
        assert "Traceback" not in migrated["message"] and migrated["diagnostic"]
        assert (tmp_path / migrated["diagnostic"]).read_text(encoding="utf-8") == stack
        submitted = manager.submit("sample", 1, "local")
        assert _wait(lambda: manager.get("sample")["state"] == "error")
        failed = manager.get("sample")
        assert "ValueError: ordinary failure" in (tmp_path / failed["diagnostic"]).read_text(encoding="utf-8")
        assert "Traceback" not in failed["message"] and "ordinary failure" in failed["message"]
    finally:
        manager.shutdown()


def test_screen_diagnostic_write_failure_does_not_hide_readable_error(tmp_path, monkeypatch):
    from fx.web.screen_jobs import ScreenJobManager

    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=tmp_path / "_screen", cwd=tmp_path,
                               runner=lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("known failure")))
    monkeypatch.setattr(manager, "_save_diagnostic", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    try:
        manager.submit("sample", 1, "local")
        assert _wait(lambda: manager.get("sample")["state"] == "error")
        failed = manager.get("sample")
        assert "known failure" in failed["message"] and failed.get("diagnostic") is None
        assert "Traceback" not in failed["message"]
    finally:
        manager.shutdown()


def test_historical_stack_survives_failed_migration_and_retries(tmp_path, monkeypatch):
    from fx.web.screen_jobs import ScreenJobManager

    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "sample")
    state.mkdir()
    original = 'Traceback (most recent call last):\n  File "historic.py", line 4\nValueError: preserve me\n'
    entry = {"code": "sample", "name": "sample", "version": 1, "progress": "發生錯誤",
             "progress_detail": None, "worker_requested": "local", "worker": "local", "worker_label": "本機",
             "started": None, "sheet_sha256": "a" * 64, "code_sha256": "b" * 64, "id": "b" * 12,
             "state": "error", "message": original, "created": "2026-11-16T00:00:00+00:00",
             "updated": "2026-11-16T00:00:00+00:00", "finished": "2026-11-16T00:00:00+00:00"}
    jobs_file = state / "jobs.json"
    jobs_file.write_text(json.dumps({"schema": 1, "jobs": [entry]}))
    monkeypatch.setattr(ScreenJobManager, "_save_diagnostic", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, cwd=tmp_path,
                               runner=lambda *args, **kwargs: pytest.fail("historical job must not run"))
    try:
        public = manager.get("sample")
        assert "Traceback" not in public["message"] and public.get("diagnostic") is None
        assert json.loads(jobs_file.read_text())["jobs"][0]["message"] == original
    finally:
        manager.shutdown()

    monkeypatch.undo()
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, cwd=tmp_path,
                               runner=lambda *args, **kwargs: pytest.fail("historical job must not run"))
    try:
        public = manager.get("sample")
        assert public["diagnostic"]
        assert (tmp_path / public["diagnostic"]).read_text(encoding="utf-8") == original
        assert "Traceback" not in json.loads(jobs_file.read_text())["jobs"][0]["message"]
    finally:
        manager.shutdown()


def test_screen_spool_closes_after_success_and_remote_requeue(tmp_path, monkeypatch):
    from fx.web import screen_jobs
    from fx.web.screen_jobs import ScreenJobManager

    make_strategy(tmp_path / "strategies", "sample")
    fz = {"version": 1, "sheet_sha256": "a" * 64, "code_sha256": "b" * 64}
    monkeypatch.setattr(screen_jobs, "strategy_snapshot", lambda *args, **kwargs: ("sample", fz, {}, []))
    states = iter(("stale", "current"))
    monkeypatch.setattr(screen_jobs, "_record_state", lambda *args: next(states))
    manager = ScreenJobManager(tmp_path / "strategies", tmp_path / "data", cwd=tmp_path,
                               runner=lambda *args, **kwargs: pytest.fail("direct _execute runner expected"))
    try:
        def job(worker):
            return {"id": "c" * 12, "code": "sample", "version": 1,
                    "sheet_sha256": "a" * 64, "code_sha256": "b" * 64, "worker": worker,
                    "state": "running", "admission_requeues": 0}

        success_output = screen_jobs._ScreenOutput("ok", tempfile.SpooledTemporaryFile(mode="w+t"))
        success_output.spool.write("ok\n")
        manager.runner = lambda *args, **kwargs: (0, success_output)
        manager._execute(job("local"))
        assert success_output.spool.closed

        retry_output = screen_jobs._ScreenOutput("worker busy", tempfile.SpooledTemporaryFile(mode="w+t"))
        retry_output.spool.write("worker busy\n")
        monkeypatch.setattr(screen_jobs, "_record_state", lambda *args: "stale")
        manager._runinfo["c" * 12] = {"admission": "busy"}
        manager.runner = lambda *args, **kwargs: (1, retry_output)
        assert manager._execute(job("office")) == "busy"
        assert retry_output.spool.closed
    finally:
        manager.shutdown()


def test_screen_failure_summary_redacts_sensitive_fields():
    from fx.web.screen_jobs import _failure_message

    assert "supersecret" not in _failure_message("RuntimeError: token=supersecret")
    assert "open-sesame" not in _failure_message("Traceback (most recent call last):\nValueError: password=open-sesame")


def test_screen_failure_summary_preserves_start_after_redaction():
    from fx.web.screen_jobs import _failure_message

    message = _failure_message("", "ValueError: bad password=x x")
    assert message.startswith("ValueError: bad")
    assert "password=<redacted>" in message


@pytest.mark.usefixtures("historical_class_a_screening")
def test_queued_screen_keeps_submission_rules_across_active_config_switch(tmp_path, monkeypatch):
    """A queued subprocess must use its submitted snapshot, while later jobs capture new rules."""
    import hashlib
    import yaml

    from fx.screen import core, v2_rules
    from fx.web.screen_jobs import strategy_snapshot as real_strategy_snapshot
    from fx.data import config

    strategies = tmp_path / "strategies"
    make_strategy(strategies, "legacy_job")
    from test_screen_v2_core_cohort import _freeze_v2
    _freeze_v2(make_strategy(strategies, "v2_job"), "switch-family", "A")
    v2_config_path = tmp_path / "screen_v2.yaml"
    rules_config = yaml.safe_load((config.ROOT / "config" / "screen_v2.yaml").read_text(encoding="utf-8"))
    rules_config["enabled"] = False
    v2_config_path.write_text(yaml.safe_dump(rules_config, allow_unicode=True, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(v2_rules, "DEFAULT_CONFIG", v2_config_path)
    legacy_snapshot = core.submission_snapshot()
    assert legacy_snapshot["rules"]["mode"] == "legacy"
    monkeypatch.setattr(ScreenJobManager, "_work", lambda self: None)
    completed = set()
    calls = []

    def strategy_state(root, code, **kwargs):
        _, frozen, _, reasons = real_strategy_snapshot(root, code, **kwargs)
        return code, frozen, {"code": code}, reasons

    monkeypatch.setattr("fx.web.screen_jobs.strategy_snapshot", strategy_state)
    monkeypatch.setattr("fx.web.screen_jobs._record_state",
                        lambda record, frozen: "current" if isinstance(record, dict)
                        and record.get("code") in completed else "stale")

    def runner(argv, env, cwd, *, on_start, on_progress):
        snapshot_path = Path(argv[argv.index("--_submission-snapshot-file") + 1])
        claimed_sha = argv[argv.index("--_submission-snapshot-file-sha256") + 1]
        body = snapshot_path.read_bytes()
        assert hashlib.sha256(body).hexdigest() == claimed_sha
        snapshot = json.loads(body)
        core.validate_submission_snapshot(snapshot)
        code = argv[-1]
        calls.append((code, snapshot, claimed_sha, argv))
        completed.add(code)
        return 0, "done"

    manager = ScreenJobManager(strategies, tmp_path / "data", cwd=tmp_path, runner=runner)
    try:
        legacy_job = manager.submit("legacy_job", 1)
        assert manager._jobs[legacy_job["id"]]["rules_submission"] == legacy_snapshot

        # Change the active config file while the first job waits in the queue.
        rules_config["enabled"] = True
        v2_config_path.write_text(yaml.safe_dump(rules_config, allow_unicode=True, sort_keys=False), encoding="utf-8")
        v2_snapshot = core.submission_snapshot()
        assert v2_snapshot["rules"]["mode"] == "v2"
        new_job = manager.submit("v2_job", 1)
        assert manager._jobs[new_job["id"]]["rules_submission"] == v2_snapshot

        for queued in (legacy_job, new_job):
            job = manager._jobs[queued["id"]]
            job.update(state="running", worker="local")
            manager._execute(job)

        assert [call[0] for call in calls] == ["legacy_job", "v2_job"]
        assert [call[1]["rules"]["mode"] for call in calls] == ["legacy", "v2"]
        assert calls[0][1]["rules"]["config_sha256"] == legacy_snapshot["rules"]["config_sha256"]
        assert calls[1][1]["rules"]["config_sha256"] == v2_snapshot["rules"]["config_sha256"]
        assert all(call[2] == hashlib.sha256(json.dumps(
            call[1], ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False).encode("utf-8")).hexdigest() for call in calls)
        assert all(call[1]["snapshot_sha256"] == v2_rules.canonical_hash(
            {key: value for key, value in call[1].items() if key != "snapshot_sha256"}) for call in calls)
        for _, _, _, argv in calls:
            assert "--_submission-snapshot-file" in argv
            assert "--_submission-snapshot-file-sha256" in argv
            assert "--_submission-request-id" in argv
    finally:
        manager.shutdown()


def test_screen_failure_summary_does_not_misclassify_timeout_in_traceback_source():
    from fx.web.screen_jobs import _failure_message

    trace = ('Traceback (most recent call last):\n'
             '  File "transport.py", line 10, in _ps\n'
             '    run(command, timeout=3)\n'
             'ConnectionRefusedError: refused')
    message = _failure_message(trace)
    assert message.startswith("篩選失敗：ConnectionRefusedError: refused")
    assert "逾時" not in message


def test_screen_output_tail_redacts_secret_before_tail_truncation(monkeypatch):
    from fx.web import screen_jobs

    class FakeProcess:
        pid = 4323
        stdout = io.StringIO("ValueError: password=" + ("z" * 2000) + "\n")

        @staticmethod
        def wait():
            return 1

    monkeypatch.setattr(screen_jobs.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    _, output = screen_jobs._run_screen([], {}, ".", on_start=lambda proc: None,
                                        on_progress=lambda value: None)
    try:
        assert "password=<redacted>" in str(output)
        assert "z" * 20 not in str(output)
    finally:
        output.close()


def test_old_multiline_plain_error_is_migrated_and_redacted(tmp_path):
    from fx.web.screen_jobs import ScreenJobManager

    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "sample")
    state.mkdir()
    original = "legacy command output password=x x\n" + ("details " * 50)
    old = {"code": "sample", "name": "sample", "version": 1, "progress": "發生錯誤",
           "progress_detail": None, "worker_requested": "local", "worker": "local", "worker_label": "本機",
           "started": None, "sheet_sha256": "a" * 64, "code_sha256": "b" * 64, "id": "c" * 12,
           "state": "error", "message": original, "created": "2026-11-16T00:00:00+00:00",
           "updated": "2026-11-16T00:00:00+00:00", "finished": "2026-11-16T00:00:00+00:00"}
    (state / "jobs.json").write_text(json.dumps({"schema": 1, "jobs": [old]}))
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, cwd=tmp_path,
                               runner=lambda *args, **kwargs: pytest.fail("historical job must not run"))
    try:
        job = manager.get("sample")
        assert job["diagnostic"]
        assert "\n" not in job["message"] and len(job["message"]) <= 280
        assert "x x" not in job["message"]
        assert "password=<redacted>" in (tmp_path / job["diagnostic"]).read_text(encoding="utf-8")
        persisted = json.loads((state / "jobs.json").read_text())["jobs"][0]
        assert "\n" not in persisted["message"] and "x x" not in persisted["message"]
    finally:
        manager.shutdown()


def test_screen_diagnostics_are_bounded_and_pruned_with_job(tmp_path):
    from fx.web.screen_jobs import KEEP_FINISHED, ScreenJobManager, _run_screen

    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "sample")
    state.mkdir()
    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state, cwd=tmp_path,
                               runner=lambda *args, **kwargs: pytest.fail("must not run"))
    try:
        class FakeProcess:
            pid = 4322
            stdout = io.StringIO("head marker\n" + ("中" * (2 * 1024 * 1024 // 3))
                                 + " password=hunter2\ntail marker\n")

            @staticmethod
            def wait():
                return 1

        from fx.web import screen_jobs
        original_popen = screen_jobs.subprocess.Popen
        screen_jobs.subprocess.Popen = lambda *args, **kwargs: FakeProcess()
        try:
            _, output = _run_screen([], {}, str(tmp_path), on_start=lambda proc: None, on_progress=lambda value: None)
        finally:
            screen_jobs.subprocess.Popen = original_popen
        assert output.spool.seek(0, os.SEEK_END) <= screen_jobs.MAX_DIAGNOSTIC_BYTES
        assert output.spool.seek(0, os.SEEK_SET) == 0
        job = {"id": "d" * 12}
        relative = manager._save_diagnostic(job, output)
        path = tmp_path / relative
        assert path.stat().st_size <= screen_jobs.MAX_DIAGNOSTIC_BYTES
        saved = path.read_bytes().decode("utf-8", errors="strict")
        assert "head marker" in saved and "tail marker" in saved
        assert "...[diagnostic truncated; head and tail retained]..." in saved
        assert "hunter2" not in saved and "password=<redacted>" in saved
        output.close()

        # Seed the persisted history beyond its retention window; only our exact owned file is removed.
        for index in range(KEEP_FINISHED + 1):
            jid = f"{index:012x}"
            entry = {"id": jid, "code": "sample", "state": "done", "finished": f"2026-01-01T00:{index:03d}:00+00:00",
                     "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:00:00+00:00",
                     "message": "done", "diagnostic": f".cache/screen-diagnostics/{jid}.txt"}
            manager._remember(entry)
            owned = tmp_path / entry["diagnostic"]
            owned.parent.mkdir(parents=True, exist_ok=True)
            owned.write_text("diagnostic")
        assert manager._prune()
        assert not (tmp_path / ".cache/screen-diagnostics/000000000000.txt").exists()
        assert (tmp_path / ".cache/screen-diagnostics/000000000001.txt").exists()
    finally:
        manager.shutdown()


def test_status_reports_tuning_summary(screen_site):
    server, _, _ = screen_site
    status, result = _request(server, "GET", "/api/status")
    assert status == 200 and result["tune"] == {"running": 0, "queued": 0, "active": []}

    def batch(bid, created, state, cases):
        d = server.optimizer.root / bid
        d.mkdir(parents=True)
        (d / "batch.json").write_text(json.dumps({
            "id": bid, "strategy": "sample", "status": state, "worker": "local", "message": "x",
            "created": created, "cases": [{"status": c} for c in cases]}))

    batch("a" * 12, "2026-11-24T02:00:00+00:00", "queued", ["queued"])
    batch("b" * 12, "2026-11-24T01:00:00+00:00", "running", ["done", "failed", "running", "queued"])
    batch("c" * 12, "2026-11-24T00:00:00+00:00", "done", ["done"])
    (server.optimizer.root / ("d" * 12)).mkdir()
    (server.optimizer.root / ("d" * 12) / "batch.json").write_text("{broken")
    status, result = _request(server, "GET", "/api/status")
    tune = result["tune"]
    assert status == 200 and tune["running"] == 1 and tune["queued"] == 1
    assert [(a["status"], a["cases_done"], a["cases_total"]) for a in tune["active"]] == [
        ("running", 2, 4), ("queued", 0, 1)]
    assert tune["active"][0]["name"] == "sample"


def test_queued_screen_job_waits_for_admission_and_starts_after_release(screen_site):
    """2026-12-09: a job queued before the stop closed the gate must stay queued, not start."""
    from fx.web.screen_jobs import WAITING_FOR_ADMISSION
    from fx.web.server import _active_managed_work

    server, started, release = screen_site
    token = "g" * 32
    server.admission_gate.close(token, timeout=1)
    # Admitted just before the close (e.g. a dispatch racing the stop): only the queue start is left.
    job = server.screen_jobs.submit("sample", 1, "local")
    assert _wait(lambda: server.screen_jobs.get("sample")["message"] == WAITING_FOR_ADMISSION)
    assert not started.wait(2.5)
    held = server.screen_jobs.get("sample")
    assert held["id"] == job["id"] and held["state"] == "queued"
    # The drain waits only for running work; the durable queued job resumes after restart.
    assert not [row for row in _active_managed_work(server) if row["kind"] == "screen"]
    assert not server.admission_gate.status()["active"]
    server.admission_gate.release(token)                 # no explicit wake: the queue's poll resumes it
    assert started.wait(5)
    assert server.screen_jobs.get("sample")["state"] == "running"
    assert [row["state"] for row in _active_managed_work(server) if row["kind"] == "screen"] == ["running"]
    release.set()
    assert _wait(lambda: server.screen_jobs.get("sample")["state"] == "done")
