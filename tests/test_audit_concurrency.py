"""File publication and queue regressions. Every writer uses a temporary directory."""
import importlib.util
import json
import multiprocessing
import os
import stat
import sys
import zipfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pandas as pd
import pytest

from fx import _atomic, remote_timeout
from fx.bridge.livestore import LiveStore
from fx.data import archive, config, history_catalog, store
from fx.inbox import drop
from fx.master.builder import MasterBuilder
from fx.master.policy import load_policy
from fx.master.store import MasterStore
from fx.operations.batches import ConsoleBatchScheduler
from fx.web import optimize_manager
from fx.web.optimize_manager import Optimizer


def overlap(first, second, reached, release):
    """Start the second operation in the first one's read-to-publish window."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(first)
        try:
            assert reached.wait(5)
            concurrent = pool.submit(second)
            # A cooperating writer will wait for release. A lock-free one can finish here.
            wait([concurrent], timeout=.25)
        finally:
            release.set()
        return pending.result(timeout=5), concurrent.result(timeout=5)


def hold_first_replace(monkeypatch, target):
    reached, release = Event(), Event()
    replace = os.replace

    def delay(source, dest):
        if Path(dest) == target and not reached.is_set():
            reached.set()
            assert release.wait(5)
        return replace(source, dest)

    monkeypatch.setattr(os, "replace", delay)
    return reached, release


def test_recent_preserves_a_log_appended_while_trimming(tmp_path, monkeypatch):
    log = tmp_path / "drop.jsonl"
    intake = drop.DropIntake(SimpleNamespace(directory=tmp_path / "inbox"), tmp_path / "drop",
                             log_path=log, start_thread=False)
    monkeypatch.setattr(drop, "LOG_KEEP", 4)
    for i in range(5):
        intake._log("old", sequence=i)
    reached, release = hold_first_replace(monkeypatch, log)
    overlap(intake.recent, lambda: intake._log("new", sequence=5), reached, release)
    assert intake.status()["recent"][0]["sequence"] == 5
    assert [json.loads(line)["sequence"] for line in log.read_text().splitlines()] == [2, 3, 4, 5]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.fixture
def queued_optimizer(tmp_path):
    slots = SimpleNamespace(acquire=lambda *args, **kwargs: False, owners=lambda: {})
    manager = Optimizer(SimpleNamespace(app=SimpleNamespace(runs_dir=tmp_path)), worker_slots=slots)
    batch = {"id": "000000000001", "created": "2026", "status": "queued", "worker": None,
             "message": "original", "cases": [{"status": "queued"}]}
    path = manager.root / batch["id"] / "batch.json"
    path.parent.mkdir(parents=True)
    manager._write(batch)
    return manager, path


@pytest.mark.parametrize("closed", [True, False])
def test_dispatch_retries_failed_wait_message_without_publishing_to_hud(queued_optimizer, monkeypatch, closed):
    manager, path = queued_optimizer
    monkeypatch.setattr(manager, "_admission_closed", lambda: closed)
    monkeypatch.setattr(manager.wake, "wait", lambda seconds: manager.stop.set())

    def fail_write(batch):
        raise OSError("write failed")

    with monkeypatch.context() as failing:
        failing.setattr(manager, "_write", fail_write)
        manager._dispatch_batches()
    assert manager.summary()["active"][0]["message"] == json.loads(path.read_text())["message"] == "original"
    manager.stop.clear()
    manager._dispatch_batches()
    expected = optimize_manager.WAITING_FOR_ADMISSION if closed else optimize_manager.WAITING_FOR_CAPACITY
    assert manager.summary()["active"][0]["message"] == json.loads(path.read_text())["message"] == expected


def test_failed_recovery_of_running_case_preserves_the_disk_snapshot(queued_optimizer, monkeypatch):
    manager, path = queued_optimizer
    batch = json.loads(path.read_text())
    batch["cases"][0]["status"] = "running"
    manager._write(batch)

    def fail_write(batch):
        raise OSError("write failed")

    with monkeypatch.context() as failing:
        failing.setattr(manager, "_write", fail_write)
        with pytest.raises(OSError):
            manager._requeue_interrupted()
    assert manager._load_batch(path) == batch
    manager._requeue_interrupted()
    assert json.loads(path.read_text())["cases"][0]["status"] == "queued"


def test_hud_reads_a_published_dispatch_update(queued_optimizer, monkeypatch):
    manager, path = queued_optimizer
    monkeypatch.setattr(manager, "_admission_closed", lambda: True)
    monkeypatch.setattr(manager.wake, "wait", lambda seconds: manager.stop.set())
    reached, release = hold_first_replace(monkeypatch, path)
    _, observed = overlap(manager._dispatch_batches, manager.summary, reached, release)
    assert observed["active"][0]["message"] == optimize_manager.WAITING_FOR_ADMISSION


def m1_frame(minutes):
    times = pd.to_datetime([f"2026-01-02T10:{minute:02d}Z" for minute in minutes])
    return pd.DataFrame({"time": times, **{name: 1.1 for name in store.PRICE_COLS},
                         "volume": 1., "source": "test"})


def merge_minute(root, minute):
    return store.merge_write(root, "EURUSD", m1_frame([minute]))


@pytest.mark.parametrize("another_process", [False, True])
def test_overlapping_year_merges_keep_both_writers(tmp_path, monkeypatch, another_process):
    target = store.m1_dir(tmp_path, "EURUSD") / "2026.parquet"
    if another_process:
        executor = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    else:
        executor = ThreadPoolExecutor(max_workers=1)
    with executor:
        executor.submit(merge_minute, tmp_path, 0).result(timeout=30)
        reached, release = hold_first_replace(monkeypatch, target)
        first, second = overlap(lambda: merge_minute(tmp_path, 1),
                                lambda: executor.submit(merge_minute, tmp_path, 2).result(timeout=10),
                                reached, release)
    assert first == {2026: 2} and second == {2026: 3}
    assert list(store.read_m1(tmp_path, "EURUSD").time.dt.minute) == [0, 1, 2]
    assert len(store.m1_files(tmp_path, "EURUSD")) == 1


def write_archive(directory, years):
    pack = directory / "archive.zip"
    with zipfile.ZipFile(pack, "w") as stream:
        for year in years:
            frame = m1_frame([9]).drop(columns="source").rename(columns={"time": "time_utc"})
            frame["time_utc"] = pd.Timestamp(f"{year}-01-02T10:09Z")
            stream.writestr(f"EURUSD/{year}.parquet", frame.to_parquet(index=False))
    return {"archive": {"zip": pack.name, "dir": "EURUSD"}}


def test_concurrent_archive_imports_preserve_stats_for_both_years(tmp_path):
    spec = write_archive(tmp_path, [2025, 2026])
    data = tmp_path / "data"
    store.save_stats(data, "EURUSD", {"2025": {"other": 7}})
    reached, release = Event(), Event()

    def before_stats(_line):
        reached.set()
        assert release.wait(5)

    overlap(lambda: archive.import_symbol("EURUSD", spec, tmp_path, data, [2025], log=before_stats),
            lambda: archive.import_symbol("EURUSD", spec, tmp_path, data, [2026]), reached, release)
    stats = store.load_stats(data, "EURUSD")
    assert stats["2025"]["archive"]["rows"] == stats["2026"]["archive"]["rows"] == 1
    assert stats["2025"]["other"] == 7


def test_catalog_import_rechecks_whole_year_publication_after_an_inflight_merge(tmp_path, monkeypatch):
    spec = write_archive(tmp_path, [2026])
    monkeypatch.setattr(history_catalog, "PACKS", {spec["archive"]["zip"]: ("EURUSD",)})
    monkeypatch.setattr(history_catalog, "YEARS", (2026,))
    data = tmp_path / "data"
    target = store.m1_dir(data, "EURUSD") / "2026.parquet"
    reached, release = hold_first_replace(monkeypatch, target)
    _, catalog_additions = overlap(lambda: merge_minute(data, 0),
                                  lambda: history_catalog.import_missing(tmp_path, data), reached, release)
    assert catalog_additions == 0
    assert list(store.read_m1(data, "EURUSD").time.dt.minute) == [0]


def test_stats_reader_sees_old_snapshot_until_replace_and_failure_leaves_it_intact(tmp_path, monkeypatch):
    path = store.stats_path(tmp_path, "EURUSD")
    store.save_stats(tmp_path, "EURUSD", {"2025": "old"})
    path.chmod(0o640)
    new = {"2025": "old", "2026": "new"}
    reached, release = hold_first_replace(monkeypatch, path)
    _, observed = overlap(lambda: store.save_stats(tmp_path, "EURUSD", new),
                          lambda: store.load_stats(tmp_path, "EURUSD"), reached, release)
    assert observed == {"2025": "old"}
    assert store.load_stats(tmp_path, "EURUSD") == new
    assert stat.S_IMODE(path.stat().st_mode) == 0o640

    def fail_replace(*args):
        raise OSError("publication failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        store.save_stats(tmp_path, "EURUSD", {})
    assert store.load_stats(tmp_path, "EURUSD") == new
    assert list(path.parent.iterdir()) == [path]


def test_different_symbols_keep_both_heartbeat_observations(tmp_path, monkeypatch):
    policy = load_policy()
    now = pd.Timestamp("2026-12-02T10:00Z")
    policy["start_utc"] = now.isoformat()
    source = policy["priority"][0]
    live, master = LiveStore(tmp_path / "live"), MasterStore(tmp_path / "master")
    beats = [now - pd.Timedelta(seconds=10), now]
    builders = [MasterBuilder(live, master, config.symbols(), policy, heartbeats=lambda t=t: {source: [t]})
                for t in beats]
    path = master.root / "heartbeat_seen.json"
    reached, release = hold_first_replace(monkeypatch, path)
    overlap(lambda: builders[0].advance("EURUSD", now), lambda: builders[1].advance("XAUUSD", now),
            reached, release)
    assert json.loads(path.read_text())[source] == [t.value for t in beats]
    assert not list(master.root.glob("*.tmp"))


@pytest.mark.parametrize("previous", [b"", b"000000"])
def test_windows_telemetry_lock_never_appends_to_an_initialized_file(tmp_path, monkeypatch, previous):
    path = tmp_path / "remote-timeouts.lock"
    path.write_bytes(previous)
    calls = []
    windows = SimpleNamespace(LK_LOCK=1, LK_UNLCK=2,
        locking=lambda fd, mode, count: calls.append((mode, count, os.lseek(fd, 0, os.SEEK_CUR))))
    monkeypatch.setattr(_atomic, "os", SimpleNamespace(name="nt", SEEK_END=os.SEEK_END))
    monkeypatch.setitem(sys.modules, "msvcrt", windows)
    for _ in range(3):
        with remote_timeout._file_lock(path):
            assert path.read_bytes() == (previous or b"0")
    assert calls == [(windows.LK_LOCK, 1, 0), (windows.LK_UNLCK, 1, 0)] * 3


def isolated_coordinator(root):
    script = Path(__file__).resolve().parents[1] / "scripts" / "main_batch_coordinator.py"
    spec = importlib.util.spec_from_file_location("coordinator_concurrency", script)
    co = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(co)
    co.FORMAL_ROOT = root
    co.STATE_DIR = root / "state"
    co.CHECKPOINT = co.STATE_DIR / "checkpoint.json"
    co.PAUSE_FILE = co.STATE_DIR / "PAUSE"
    return co


@pytest.fixture
def coordinator(tmp_path):
    return isolated_coordinator(tmp_path)


@pytest.mark.parametrize("command", ["pause", "resume", "guard"])
def test_operator_cannot_restore_a_batch_completed_by_the_resident(coordinator, monkeypatch, command):
    co = coordinator
    plan = {"id": "owned", "state": "paused"}
    original = {"next_batch": 1, "active_batch": {"plan_id": "owned", "paused_reason": "manual_pause",
                                                   "pause_owner": "operator"}}
    completed = {"next_batch": 2, "active_batch": None, "completed": {"1": {"plan_id": "owned"}}}
    co.save_checkpoint(original)
    monkeypatch.setattr(co, "json_request", lambda route, body=None: {"plan": plan} if route == "/api/inbox/plan" else {})
    monkeypatch.setattr(co, "batch_quota", lambda batch: {"used_percent": 90 if command == "guard" else 10})
    monkeypatch.setattr(co, "active_development_work", lambda codes: [])
    monkeypatch.setattr(co, "model_policy_ok", lambda data: True)
    load = co.load_checkpoint
    reached, release = Event(), Event()
    reads = []

    def staged_load():
        value = load()
        reads.append(value)
        if len(reads) == 2:  # the operator has reread ownership, just before publishing pause fields
            reached.set()
            assert release.wait(5)
        return value

    monkeypatch.setattr(co, "load_checkpoint", staged_load)
    command_entrypoint = co.pause_entrypoint if command == "pause" else co.resume_entrypoint
    overlap(command_entrypoint, lambda: co.save_checkpoint(completed), reached, release)
    assert load() == completed
    assert not list(co.STATE_DIR.glob("*.tmp"))


def save_checkpoint_series(root, start):
    co = isolated_coordinator(root)
    for serial in range(start, start + 25):
        co.save_checkpoint({"serial": serial, "rows": [serial] * 50})
        visible = co.load_checkpoint()
        assert visible["rows"] == [visible["serial"]] * 50


def test_checkpoint_publication_handles_separate_processes(tmp_path):
    with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as workers:
        runs = [workers.submit(save_checkpoint_series, tmp_path, start) for start in (0, 25)]
        for run in runs:
            run.result(timeout=30)
    assert not list((tmp_path / "state").glob("*.tmp"))


def test_quiesce_handoff_keeps_the_operator_pause(coordinator, monkeypatch):
    co = coordinator
    co.save_checkpoint({"active_batch": {"plan_id": "owned"}})
    reached, release = Event(), Event()

    def staged_read(path, default):
        checkpoint = co.load_checkpoint()
        reached.set()
        assert release.wait(5)
        return checkpoint

    manager = SimpleNamespace(_read=staged_read)
    scheduler = SimpleNamespace(manager=manager)
    monkeypatch.setattr(co, "json_request", lambda *args: {"plan": {"id": "owned", "state": "paused"}})
    handoff, _ = overlap(lambda: ConsoleBatchScheduler._hand_pause_to_coordinator(
                            scheduler, (co.STATE_DIR, co.CHECKPOINT), "owned", "development_work"),
                         co.pause_entrypoint, reached, release)
    assert handoff == "handed_to_coordinator"
    active = co.load_checkpoint()["active_batch"]
    assert active["pause_owner"] == "operator" and active["paused_reason"] == "manual_pause"
