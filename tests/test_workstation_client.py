import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from fx import workstation
from fx.shadow import resources


@pytest.fixture
def root(tmp_path):
    result = tmp_path / "worker"
    result.mkdir()
    return result


def _put_fixture(directory, data=b"market data"):
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(data).hexdigest() + ".parquet"
    (directory / name).write_bytes(data)
    return name


def test_default_and_explicit_resource_settings(root):
    initial = workstation.status(root)
    assert initial["resource_limits_enabled"] is False
    assert initial["data_dir"] == str(root / "cache")
    assert (initial["cpu_percent"], initial["memory_mib"]) == (5, 1024)
    assert not (root / resources.POLICY_NAME).exists()
    assert not (root / resources.WORKSTATION_NAME).exists()

    policy = root / resources.POLICY_NAME
    policy.write_text('{"enabled":false}', encoding="utf-8")
    config = workstation.configure(root, initial["data_dir"], 12, 3072)
    assert config["resource_limits_enabled"] is True
    assert resources.load_policy(root) == {"enabled": True, "cpu_percent": 12, "memory_mib": 3072}
    assert policy.read_text(encoding="utf-8") == '{"enabled":false}'


def test_move_preserves_disabled_resource_limits_with_explicit_flag(root):
    original = _put_fixture(root / "cache")
    target = root.parent / "外部測試資料 2"
    arguments = [sys.executable, "-m", "fx.workstation", "--root", str(root), "configure", "--data-dir", str(target),
                 "--cpu-percent", "7", "--memory-mib", "1536", "--limits-enabled", "false"]
    result = subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr
    status = json.loads(result.stdout)
    assert status["resource_limits_enabled"] is False
    assert (status["cpu_percent"], status["memory_mib"]) == (7, 1536)
    assert (target / original).read_bytes() == b"market data"
    assert resources.load_policy(root) == {"enabled": False, "cpu_percent": 7, "memory_mib": 1536}


def test_legacy_saved_values_still_enable_resource_limits(root):
    (root / resources.WORKSTATION_NAME).write_text('{"cpu_percent":7,"memory_mib":1536}', encoding="utf-8")
    assert resources.load_policy(root) == {"enabled": True, "cpu_percent": 7, "memory_mib": 1536}
    config = workstation.configure(root, str(root / "cache"), 7, 1536, limits_enabled=False)
    assert config["resource_limits_enabled"] is False


def test_explicit_disable_overrides_enabled_legacy_policy(root):
    (root / resources.POLICY_NAME).write_text('{"enabled":true}', encoding="utf-8")
    config = workstation.configure(root, str(root / "cache"), 7, 1536, limits_enabled=False)
    assert config["resource_limits_enabled"] is False
    assert resources.load_policy(root)["enabled"] is False


@pytest.mark.parametrize("cpu, memory", [(0, 1024), (101, 1024), (5, 10), (5, 65537), (True, 1024)])
def test_invalid_resource_settings(root, cpu, memory):
    with pytest.raises(ValueError):
        workstation.configure(root, str(root / "cache"), cpu, memory)
    assert not (root / resources.WORKSTATION_NAME).exists()


def test_invalid_or_recursive_data_directories(root):
    for invalid in ("relative", str(root), str(root / "jobs"), str(root.parent)):
        with pytest.raises(ValueError):
            workstation.configure(root, invalid, 5, 1024)
    target = root.parent / "external" / "市場資料"
    workstation.configure(root, str(target), 5, 1024)
    for invalid in (target.parent, target / "child"):
        with pytest.raises(ValueError, match="上層或下層"):
            workstation.configure(root, str(invalid), 5, 1024)
    assert workstation.status(root)["data_dir"] == str(target)


def test_directory_migration_preserves_cache_and_allows_return_to_default(root):
    name = _put_fixture(root / "cache")
    target = root.parent / "市場 資料"
    config = workstation.configure(root, str(target), 8, 1524)
    assert config["data_dir"] == str(target)
    assert config["cache_files"] == 1
    assert config["cache_bytes"] == len(b"market data")
    assert (root / "cache").resolve() == target
    assert (target / name).read_bytes() == b"market data"
    assert len(list(root.glob(f"cache-preserved-*/{name}"))) == 1

    newer = _put_fixture(target, b"more data")
    config = workstation.configure(root, str(root / "cache"), 5, 1024)
    assert config["data_dir"] == str(root / "cache")
    assert config["cache_files"] == 2
    assert (root / "cache" / newer).read_bytes() == b"more data"
    assert (target / newer).read_bytes() == b"more data"


def test_directory_migration_rolls_back_on_settings_write_failure(root, monkeypatch):
    name = _put_fixture(root / "cache")
    target = root.parent / "new"
    write = workstation._write_json

    def fail_settings(path, obj):
        if path.name == resources.WORKSTATION_NAME:
            raise OSError("failed settings commit")
        return write(path, obj)

    monkeypatch.setattr(workstation, "_write_json", fail_settings)
    with pytest.raises(OSError, match="failed settings commit"):
        workstation.configure(root, str(target), 8, 1024)
    assert (root / "cache" / name).read_bytes() == b"market data"
    assert not (root / workstation.MIGRATION_FILE).exists()
    assert (root / "cache").resolve() == root / "cache"
    assert workstation.status(root)["cpu_percent"] == 5


def test_directory_migration_rejects_existing_different_file(root):
    name = _put_fixture(root / "cache")
    target = root.parent / "new"
    target.mkdir()
    (target / name).write_bytes(b"existing target")
    with pytest.raises(ValueError, match="內容不同"):
        workstation.configure(root, str(target), 8, 1024)
    assert (root / "cache" / name).read_bytes() == b"market data"
    assert (target / name).read_bytes() == b"existing target"
    assert not (root / resources.WORKSTATION_NAME).exists()


@pytest.mark.parametrize("existing", ["personal-data", "bad-digest", "subdirectory"])
def test_external_cache_acl_rejects_unrelated_existing_items(root, existing, monkeypatch):
    target = root.parent / "external cache"
    target.mkdir()
    expected_digest = hashlib.sha256(b"content").hexdigest()
    if existing == "subdirectory":
        (target / "unrelated").mkdir()
    else:
        name = "personal.txt" if existing == "personal-data" else f"{expected_digest}.parquet"
        (target / name).write_bytes(b"other content")
    monkeypatch.setattr(workstation.cache, "os", SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(workstation.cache, "_cache_acl", lambda *_a, **_kw: pytest.fail("unexpected ACL change"))
    with pytest.raises(ValueError, match="專用的空資料夾"):
        with workstation.cache.prepare_external_cache(root, root / "cache", target):
            pytest.fail("accepted unrelated files in cache destination")


def test_external_cache_acl_restores_previous_access_on_migration_failure(root, monkeypatch):
    target = root.parent / "external cache"
    old_name = _put_fixture(target)
    new_name = _put_fixture(root / "cache", b"new market data")
    calls = []
    monkeypatch.setattr(workstation.cache, "os", SimpleNamespace(name="nt", path=os.path, fsync=os.fsync))

    def acl(script, worker_root, directory, **fields):
        assert worker_root == root
        assert directory == target
        calls.append(fields)
        return "D:PAI(A;OICI;FA;;;SY)"

    monkeypatch.setattr(workstation.cache, "_cache_acl", acl)
    with pytest.raises(OSError, match="configuration write failed"):
        with workstation.cache.prepare_external_cache(root, root / "cache", target):
            assert (target / new_name).read_bytes() == b"new market data"
            raise OSError("configuration write failed")
    assert calls == [{}, {"FX_CACHE_DACL": "D:PAI(A;OICI;FA;;;SY)"}]
    assert {file.name for file in target.iterdir()} == {old_name}


def test_denied_external_cache_acl_does_not_move_live_cache(root, monkeypatch):
    name = _put_fixture(root / "cache")
    target = root.parent / "external cache"

    def denied(*_):
        raise OSError("worker account access denied")

    monkeypatch.setattr(workstation.cache, "prepare_external_cache", denied)
    with pytest.raises(OSError, match="worker account access denied"):
        workstation.configure(root, str(target), 8, 1024)
    assert (root / "cache" / name).read_bytes() == b"market data"
    assert not (root / resources.WORKSTATION_NAME).exists()
    assert not (root / workstation.MIGRATION_FILE).exists()


def test_publication_requires_lease_and_matching_content(root):
    target = root.parent / "unified cache"
    workstation.configure(root, str(target), 5, 1024)
    task = root / "jobs" / "screen-abc"
    filename = _put_fixture(task)
    digest = Path(filename).stem
    with pytest.raises(RuntimeError, match="缺少有效"):
        workstation.cache_put(root, task.name, digest)
    workstation.begin_use(root, task.name, "screen")
    (task / filename).write_bytes(b"corrupted upload")
    with pytest.raises(ValueError, match="校驗碼不符"):
        workstation.cache_put(root, task.name, digest)
    assert list(target.iterdir()) == []

    (task / filename).write_bytes(b"market data")
    workstation.cache_put(root, task.name, digest)
    assert list(target.iterdir()) == [target / filename]
    assert (target / filename).read_bytes() == b"market data"


def test_pause_does_not_interrupt_admitted_work_and_lease_blocks_configuration(root):
    workstation.begin_use(root, "screen-abc", "screen")
    paused = workstation.set_accepting(root, False)
    assert paused["accepting"] is False
    assert paused["active_tasks"][0]["id"] == "screen-abc"
    assert workstation.heartbeat(root)["accepting"] is False
    workstation.begin_use(root, "screen-abc", "screen")
    assert len(workstation.status(root)["active_tasks"]) == 1
    with pytest.raises(RuntimeError, match="仍有研究任務"):
        workstation.configure(root, str(root.parent / "new"), 8, 1024)
    workstation.end_use(root, "screen-abc")
    workstation.end_use(root, "screen-abc")
    assert workstation.status(root)["active_tasks"] == []
    assert workstation.status(root)["accepting"] is False


def test_task_lease_waits_for_in_progress_publication(root):
    task = root / "jobs" / "screen-abc"
    filename = _put_fixture(task)
    workstation.begin_use(root, task.name, "screen")
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = threading.Event()

        def finish():
            waiting.set()
            return workstation.end_use(root, task.name)

        with workstation._locked(root):
            released = pool.submit(finish)
            assert waiting.wait(1)
            time.sleep(0.1)
            assert not released.done()
            workstation.cache.publish(task / filename, root / "cache", Path(filename).stem)
        assert released.result(timeout=3) == {"id": task.name}
    assert workstation.status(root)["active_tasks"] == []


def test_configured_limits_apply_to_new_workers(root, monkeypatch):
    monkeypatch.setattr(resources, "sys", type("Sys", (), {"platform": "win32"})())
    monkeypatch.setattr(resources, "runtime_root", lambda: root)
    monkeypatch.setattr(resources, "_job", None)
    monkeypatch.setattr(resources, "_policy_enabled", None)
    monkeypatch.setattr(resources, "_check_capacity", lambda: None)
    monkeypatch.setattr(resources, "_create_job", lambda cpu, memory: (cpu, memory))
    monkeypatch.setattr(resources, "_process_cap_job", None)
    monkeypatch.setattr(resources, "_process_cap_bytes", None)
    monkeypatch.setattr(resources, "_create_process_cap_job", lambda mib: ("cap", mib))
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
                 "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS"):
        monkeypatch.setenv(name, "2")
    assert resources.configure_worker() is False
    workstation.configure(root, str(root / "cache"), 7, 1536, limits_enabled=True)
    assert resources.configure_worker() is False
    monkeypatch.setattr(resources, "_policy_enabled", None)
    assert resources.configure_worker() is True
    assert resources._job == (7, 1536)
    workstation.configure(root, str(root / "cache"), 7, 1536, limits_enabled=False)
    assert resources.configure_worker() is True
    monkeypatch.setattr(resources, "_policy_enabled", None)
    monkeypatch.setattr(resources, "_job", None)
    assert resources.configure_worker() is False


def test_process_marker_distinguishes_live_worker(root, monkeypatch):
    job = root / "jobs" / "legacy-abc"
    job.mkdir(parents=True)
    marker = {"pid": os.getpid(), "executable": str(root / "runtime" / "python.exe"),
              "manifest": str(job / "manifest.json"), "creation_filetime": "123456"}
    (job / "worker.pid.json").write_text(json.dumps(marker), encoding="utf-8")
    monkeypatch.setattr(workstation, "_matches_process", lambda pid, created: (pid, created) == (os.getpid(), "123456"))
    assert workstation.status(root)["active_tasks"] == [
        {"id": job.name, "kind": "research", "state": "running", "pid": os.getpid()}
    ]
    monkeypatch.setattr(workstation, "_matches_process", lambda *_: False)
    assert workstation.status(root)["active_tasks"] == []


def test_cmd_reports_one_json_record(root):
    command = [sys.executable, "-m", "fx.workstation", "--root", str(root)]
    for args, success in [("status", True), ("heartbeat", True), ("set-accepting false", True),
                          ("set-accepting maybe", False)]:
        result = subprocess.run(command + args.split(), capture_output=True, text=True, encoding="utf-8", timeout=15)
        assert json.loads(result.stdout)["ok"] is success
        assert (result.returncode == 0) is success
    status = workstation.status(root)
    assert status["connected"] is True
    assert status["accepting"] is False


def _old_lease(root, task_id, *, minutes=60, legacy=False, marker=None):
    from datetime import timedelta
    started = (workstation._now() - timedelta(minutes=minutes)).isoformat()
    leases = json.loads((root / workstation.LEASE_FILE).read_text()) if (root / workstation.LEASE_FILE).exists() else {}
    entry = {"kind": "screen", "started_at": started}
    if not legacy:
        entry["work_dir"] = f"jobs/{task_id}"
    leases[task_id] = entry
    (root / workstation.LEASE_FILE).write_text(json.dumps(leases), encoding="utf-8")
    job = root / "jobs" / task_id
    if marker is not None:
        job.mkdir(parents=True, exist_ok=True)
        (job / "worker.pid.json").write_text(json.dumps({
            "pid": 4242, "executable": str(root / "runtime" / "python.exe"),
            "manifest": str(job / "manifest.json"), "creation_filetime": "133000000000000000", **marker}),
            encoding="utf-8")
    if job.exists():
        old = time.time() - minutes * 60
        for path in (*job.iterdir(), job):
            os.utime(path, (old, old))
    return job


def _log(root):
    path = root / workstation.LEASE_LOG_FILE
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_fresh_lease_is_kept_even_without_worker(root):
    workstation.begin_use(root, "screen-new", "screen")
    lease = json.loads((root / workstation.LEASE_FILE).read_text())["screen-new"]
    assert lease["work_dir"] == "jobs/screen-new"
    result = workstation.sweep_leases(root)
    assert result["removed"] == []
    assert result["leases"][0]["verdict"] == "live" and result["leases"][0]["reason"] == "within_grace"
    assert result["grace_seconds"] == 600
    assert _log(root) == []


def test_old_lease_with_live_worker_is_kept(root, monkeypatch):
    _old_lease(root, "screen-live", marker={})
    seen = []
    monkeypatch.setattr(workstation, "_process_state", lambda pid, created: seen.append((pid, created)) or "live")
    result = workstation.sweep_leases(root)
    assert result["removed"] == [] and result["leases"][0]["verdict"] == "live"
    assert seen == [(4242, "133000000000000000")]
    assert "screen-live" in json.loads((root / workstation.LEASE_FILE).read_text())


def test_old_lease_with_exited_worker_is_removed_and_logged(root, monkeypatch):
    _old_lease(root, "screen-dead", marker={})
    monkeypatch.setattr(workstation, "_process_state", lambda *_: "dead")
    result = workstation.sweep_leases(root)
    assert result["removed"] == ["screen-dead"]
    assert json.loads((root / workstation.LEASE_FILE).read_text()) == {}
    [entry] = _log(root)
    assert entry["lease_id"] == "screen-dead" and entry["reason"] == "worker_exited" and entry["time"]


@pytest.mark.parametrize("marker,state,reason", [
    ({}, "unknown", "worker_unverifiable"),
    ({"creation_filetime": ""}, "dead", "invalid_worker_marker"),
    ({"pid": "4242"}, "dead", "invalid_worker_marker"),
    ({"manifest": "C:/elsewhere/manifest.json"}, "dead", "worker_identity_mismatch"),
])
def test_unknown_liveness_is_never_removed(root, monkeypatch, marker, state, reason):
    _old_lease(root, "screen-unsure", marker=marker)
    monkeypatch.setattr(workstation, "_process_state", lambda *_: state)
    for _ in range(2):
        result = workstation.sweep_leases(root)
        assert result["removed"] == []
        assert (result["leases"][0]["verdict"], result["leases"][0]["reason"]) == ("unknown", reason)
    assert list(json.loads((root / workstation.LEASE_FILE).read_text())) == ["screen-unsure"]
    assert _log(root) == []


def test_recent_transfer_activity_keeps_old_lease(root):
    job = _old_lease(root, "prewarm-busy")
    job.mkdir(parents=True)
    (job / "upload.part").write_bytes(b"x")
    result = workstation.sweep_leases(root)
    assert result["removed"] == [] and result["leases"][0]["reason"] == "within_grace"
    os.utime(job / "upload.part", (time.time() - 3600,) * 2)
    os.utime(job, (time.time() - 3600,) * 2)
    assert workstation.sweep_leases(root)["removed"] == ["prewarm-busy"]
    assert _log(root)[0]["reason"] == "no_worker"


def test_old_format_lease_is_read_and_swept(root):
    workstation.begin_use(root, "screen-fresh", "screen")
    _old_lease(root, "screen-legacy", legacy=True)
    leases = json.loads((root / workstation.LEASE_FILE).read_text())
    assert "work_dir" not in leases["screen-legacy"]
    assert {task["id"] for task in workstation.status(root)["active_tasks"]} == {"screen-fresh"}
    assert _log(root)[0] == {**_log(root)[0], "lease_id": "screen-legacy", "reason": "work_dir_missing"}


def test_configure_succeeds_after_stale_lease_is_swept(root, monkeypatch):
    _old_lease(root, "screen-orphan", marker={})
    monkeypatch.setattr(workstation, "_process_state", lambda *_: "dead")
    result = workstation.configure(root, str(root / "cache"), 5, 1024)
    assert result["active_tasks"] == []
    assert [entry["lease_id"] for entry in _log(root)] == ["screen-orphan"]


def test_refused_end_use_ages_out_after_worker_exits(root, monkeypatch):
    job = root / "jobs" / "screen-run"
    workstation.begin_use(root, job.name, "screen")
    job.mkdir(parents=True)
    (job / "worker.pid.json").write_text(json.dumps({
        "pid": 4242, "executable": str(root / "runtime" / "python.exe"),
        "manifest": str(job / "manifest.json"), "creation_filetime": "1"}), encoding="utf-8")
    monkeypatch.setattr(workstation, "_process_state", lambda *_: "live")
    with pytest.raises(RuntimeError, match="仍在執行"):
        workstation.end_use(root, job.name)
    monkeypatch.setattr(workstation, "_process_state", lambda *_: "dead")
    assert workstation.sweep_leases(root)["removed"] == []  # still within grace
    from datetime import timedelta
    later = workstation._now() + timedelta(minutes=11)
    monkeypatch.setattr(workstation, "_now", lambda: later)
    assert workstation.sweep_leases(root)["removed"] == [job.name]


def test_cli_sweep_leases_reports_one_json_record(root):
    _old_lease(root, "screen-gone", legacy=True)
    workstation.begin_use(root, "screen-keep", "screen")
    command = [sys.executable, "-m", "fx.workstation", "--root", str(root), "sweep-leases"]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0
    [line] = result.stdout.splitlines()
    record = json.loads(line)
    assert record["ok"] is True and record["removed"] == ["screen-gone"]
    assert {item["id"]: item["verdict"] for item in record["leases"]} == {"screen-gone": "stale", "screen-keep": "live"}


def test_operator_remove_lease_needs_force_for_damaged_pid_file_and_logs(root, monkeypatch):
    job = _old_lease(root, "screen-corrupt")
    job.mkdir(parents=True)
    (job / "worker.pid.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        workstation.end_use(root, "screen-corrupt")             # the defect: end_use cannot release it
    assert workstation.sweep_leases(root)["leases"][0]["verdict"] == "unknown"
    with pytest.raises(RuntimeError, match="--force"):
        workstation.remove_lease(root, "screen-corrupt")
    assert "screen-corrupt" in json.loads((root / workstation.LEASE_FILE).read_text()) and _log(root) == []
    result = workstation.remove_lease(root, "screen-corrupt", True)
    assert result == {"removed": "screen-corrupt", "verdict": "unknown", "reason": "unreadable_work_dir",
                      "forced": True}
    assert json.loads((root / workstation.LEASE_FILE).read_text()) == {}
    [entry] = _log(root)
    assert entry == {**entry, "lease_id": "screen-corrupt", "action": "operator_remove", "forced": True,
                     "verdict": "unknown"}


def test_operator_remove_lease_refuses_live_worker_even_with_force(root, monkeypatch):
    _old_lease(root, "screen-live", marker={})
    monkeypatch.setattr(workstation, "_process_state", lambda *_: "live")
    with pytest.raises(RuntimeError, match="執行中"):
        workstation.remove_lease(root, "screen-live", True)
    # A damaged-looking marker that still names a live process with this task's identity.
    _old_lease(root, "screen-odd", marker={"creation_filetime": 133000000000000000})
    with pytest.raises(RuntimeError, match="執行中"):
        workstation.remove_lease(root, "screen-odd", True)
    assert set(json.loads((root / workstation.LEASE_FILE).read_text())) == {"screen-live", "screen-odd"}
    assert _log(root) == []


def test_operator_remove_lease_cli_stale_without_force(root, monkeypatch):
    _old_lease(root, "screen-gone")
    env = {**os.environ, "PYTHONPATH": str(Path(workstation.__file__).resolve().parents[2])}
    completed = subprocess.run([sys.executable, "-m", "fx.workstation", "--root", str(root), "remove-lease",
                                "screen-gone"], capture_output=True, encoding="utf-8", env=env, timeout=30)
    assert completed.returncode == 0, completed.stdout
    assert json.loads(completed.stdout)["verdict"] == "stale"
    assert json.loads((root / workstation.LEASE_FILE).read_text()) == {}
    assert _log(root)[0]["action"] == "operator_remove" and _log(root)[0]["forced"] is False
    missing = subprocess.run([sys.executable, "-m", "fx.workstation", "--root", str(root), "remove-lease",
                              "screen-gone", "--force"], capture_output=True, encoding="utf-8", env=env, timeout=30)
    assert missing.returncode == 1 and json.loads(missing.stdout)["ok"] is False


# --- status is read-only, non-blocking, and never walks the cache ---------------------------------

@pytest.fixture
def launches(monkeypatch):
    calls = []
    monkeypatch.setattr(workstation, "_launch_usage_refresh", lambda root: calls.append(root))
    return calls


def test_status_does_not_wait_for_a_writer_holding_the_lock(root, launches):
    workstation.begin_use(root, "screen-abc", "screen")
    with ThreadPoolExecutor(max_workers=8) as pool, workstation._locked(root):
        started = time.monotonic()
        futures = [pool.submit(lambda: (workstation.status(root), time.monotonic())) for _ in range(8)]
        results = [future.result(timeout=5) for future in futures]
    assert all(done - started < 1 for _, done in results)
    assert all(result["active_tasks"][0]["id"] == "screen-abc" for result, _ in results)


def test_concurrent_cli_status_calls_succeed_while_a_writer_holds_the_lock(root):
    workstation.begin_use(root, "screen-abc", "screen")
    command = [sys.executable, "-m", "fx.workstation", "--root", str(root), "status"]
    with workstation._locked(root):
        started = time.monotonic()
        processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
                     for _ in range(6)]
        outputs = [process.communicate(timeout=30) for process in processes]
        elapsed = time.monotonic() - started
    assert [process.returncode for process in processes] == [0] * 6, outputs
    assert all(json.loads(out)["ok"] is True for out, _ in outputs)
    assert elapsed < 15  # interpreter start-up dominates; the old code failed after its 4 s wait


def test_status_uses_cached_usage_and_never_walks(root, monkeypatch, launches):
    name = _put_fixture(root / "cache")
    walk = workstation.cache.usage
    monkeypatch.setattr(workstation.cache, "usage", lambda *_: pytest.fail("status walked the cache"))
    first = workstation.status(root)
    assert (first["cache_files"], first["cache_bytes"], first["cache_usage_age_seconds"]) == (None, None, None)
    assert launches == [root]

    monkeypatch.setattr(workstation.cache, "usage", walk)
    assert workstation.refresh_usage(root)["recorded"] is True
    assert not (root / workstation.USAGE_CLAIM_FILE).exists()
    monkeypatch.setattr(workstation.cache, "usage", lambda *_: pytest.fail("status walked the cache"))
    fresh = workstation.status(root)
    assert (fresh["cache_files"], fresh["cache_bytes"]) == (1, len(b"market data"))
    assert fresh["cache_usage_age_seconds"] < 5 and launches == [root]

    # A publication adjusts the cached figures under the writer's own lock.
    task = root / "jobs" / "prewarm-a"
    other = _put_fixture(task, b"other market data")
    workstation.begin_use(root, task.name, "prewarm")
    workstation.cache_put(root, task.name, Path(other).stem)
    workstation.cache_put(root, task.name, Path(other).stem)  # re-publishing the same file adds nothing
    assert (workstation.status(root)["cache_files"], workstation.status(root)["cache_bytes"]) == (
        2, len(b"market data") + len(b"other market data"))
    assert (root / "cache" / name).exists()

    # Old figures are still shown (with their age) while a background refresh is requested.
    from datetime import timedelta
    record = json.loads((root / workstation.USAGE_FILE).read_text(encoding="utf-8"))
    record["computed_at"] = (workstation._now() - timedelta(hours=2)).isoformat()
    (root / workstation.USAGE_FILE).write_text(json.dumps(record), encoding="utf-8")
    old = workstation.status(root)
    assert old["cache_files"] == 2 and old["cache_usage_age_seconds"] >= 7200 and len(launches) == 2

    # Figures for another data directory are never reported.
    record["data_dir"] = str(root.parent / "elsewhere")
    (root / workstation.USAGE_FILE).write_text(json.dumps(record), encoding="utf-8")
    assert workstation.status(root)["cache_files"] is None and len(launches) == 3


def test_refresh_discards_its_walk_when_a_writer_changed_the_figures(root, monkeypatch):
    _put_fixture(root / "cache")
    workstation.refresh_usage(root)
    walk = workstation.cache.usage

    def racing_walk(directory):
        with workstation._locked(root):
            workstation._adjust_usage(root, root / "cache", 1, 5)
        return walk(directory)

    monkeypatch.setattr(workstation.cache, "usage", racing_walk)
    assert workstation.refresh_usage(root)["recorded"] is False
    record = json.loads((root / workstation.USAGE_FILE).read_text(encoding="utf-8"))
    assert (record["files"], record["bytes"]) == (2, len(b"market data") + 5)


def test_background_refresh_runs_detached_once(root, monkeypatch):
    _put_fixture(root / "cache")
    workstation._launch_usage_refresh(root)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not (root / workstation.USAGE_FILE).exists():
        time.sleep(0.1)
    while time.monotonic() < deadline and (root / workstation.USAGE_CLAIM_FILE).exists():
        time.sleep(0.1)
    record = json.loads((root / workstation.USAGE_FILE).read_text(encoding="utf-8"))
    assert (record["files"], record["data_dir"]) == (1, str(root / "cache"))
    assert not (root / workstation.USAGE_CLAIM_FILE).exists()

    # A fresh claim (a refresh already running) prevents a second process.
    (root / workstation.USAGE_CLAIM_FILE).touch()
    monkeypatch.setattr(workstation.subprocess, "Popen", lambda *a, **k: pytest.fail("second refresher"))
    workstation._launch_usage_refresh(root)
    # An abandoned claim expires.
    old = time.time() - workstation.USAGE_CLAIM_EXPIRY_SECONDS - 5
    os.utime(root / workstation.USAGE_CLAIM_FILE, (old, old))
    spawned = []
    monkeypatch.setattr(workstation.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    workstation._launch_usage_refresh(root)
    assert len(spawned) == 1


# --- dead or unverifiable workers are never shown as running --------------------------------------

def _lease_with_marker(root, task_id, minutes):
    job = _old_lease(root, task_id, minutes=minutes, marker={})
    return job


@pytest.mark.parametrize("process,minutes,expected", [
    ("live", 60 * 24 * 9, "running"),
    ("dead", 1, "lost"),
    ("dead", 60 * 24 * 9, None),          # stale: hidden even when the sweep cannot run
    ("unknown", 60 * 24 * 9, "unverified"),
])
def test_task_state_follows_worker_liveness(root, monkeypatch, launches, process, minutes, expected):
    _lease_with_marker(root, "screen-x", minutes)
    monkeypatch.setattr(workstation, "_process_state", lambda *_: process)
    with workstation._locked(root):            # a writer is busy: status takes the read-only path
        tasks = workstation.status(root)["active_tasks"]
    assert [task["state"] for task in tasks] == ([expected] if expected else [])
    if expected == "running":
        assert tasks[0]["pid"] == 4242
    assert "screen-x" in json.loads((root / workstation.LEASE_FILE).read_text())  # read-only: nothing removed
    assert _log(root) == []


def test_marker_without_lease_is_running_only_when_verified(root, monkeypatch, launches):
    job = root / "jobs" / "optimize-a"
    job.mkdir(parents=True)
    (job / "worker.pid.json").write_text(json.dumps({
        "pid": 4242, "executable": str(root / "runtime" / "python.exe"),
        "manifest": str(job / "manifest.json"), "creation_filetime": "1"}), encoding="utf-8")
    monkeypatch.setattr(workstation, "_process_state", lambda *_: "unknown")
    assert [task["state"] for task in workstation.status(root)["active_tasks"]] == ["unverified"]
    old = time.time() - workstation.LEASE_GRACE_SECONDS - 60
    os.utime(job / "worker.pid.json", (old, old))
    assert workstation.status(root)["active_tasks"] == []
    monkeypatch.setattr(workstation, "_process_state", lambda *_: "dead")
    assert workstation.status(root)["active_tasks"] == []


def _snapshot_entry(pointer_size, pid, created, next_entry):
    size = 0x58 if pointer_size == 8 else 0x48
    entry = bytearray(size)
    import struct
    struct.pack_into("<I", entry, 0, next_entry)
    struct.pack_into("<q", entry, 0x20, created)
    struct.pack_into("<Q" if pointer_size == 8 else "<I", entry, 0x50 if pointer_size == 8 else 0x44, pid)
    return bytes(entry)


@pytest.mark.parametrize("pointer_size", [8, 4])
def test_process_snapshot_parser(pointer_size):
    first = _snapshot_entry(pointer_size, 0, 0, 0)
    second = _snapshot_entry(pointer_size, 4242, 133000000000000000, 0)
    data = _snapshot_entry(pointer_size, 0, 0, len(first)) + second
    assert workstation._parse_process_snapshot(data, pointer_size) == {0: 0, 4242: 133000000000000000}
    with pytest.raises(ValueError):
        workstation._parse_process_snapshot(data[:len(first) + 8], pointer_size)


def test_snapshot_state_detects_pid_reuse(monkeypatch):
    def state(pid, created):
        monkeypatch.setattr(workstation, "_snapshot_memo", None)
        return workstation._snapshot_state(pid, created)

    monkeypatch.setattr(workstation, "_process_snapshot", lambda: {4242: 133000000000000000})
    assert state(4242, "133000000000000000") == "live"
    assert state(4242, "133000000000000001") == "dead"   # PID reused by another process
    assert state(4343, "133000000000000000") == "dead"   # process gone

    def broken():
        raise OSError("denied")

    monkeypatch.setattr(workstation, "_process_snapshot", broken)
    assert state(4242, "133000000000000000") == "unknown"
    # Within one status call the system-wide list is queried once.
    calls = []
    monkeypatch.setattr(workstation, "_process_snapshot", lambda: calls.append(1) or {1: 5})
    monkeypatch.setattr(workstation, "_snapshot_memo", None)
    assert [workstation._snapshot_state(1, "5") for _ in range(3)] == ["live"] * 3 and calls == [1]
