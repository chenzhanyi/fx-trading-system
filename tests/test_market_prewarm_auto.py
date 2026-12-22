"""Exercise the research owner's history subscription loop with local temporary files."""
import json
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.bridge.collection import CATALOG_SPECS
from fx.data import config
from fx.operations.admission import AdmissionGate
from fx.operations.history_updates import HistoryUpdates, publish, selection
from fx.web import market_prewarm as prewarm
from fx.web.console import Console


@pytest.fixture
def world(tmp_path, monkeypatch, m1_factory):
    data = tmp_path / "data"
    segments = {"tune": ["2020-01-01", "2021-01-01"], "validate": ["2021-01-01", "2022-01-01"],
                "holdout": ["2022-01-01", None]}
    workers = ["office", "home", "disabled", "shadow"]
    settings = {"backtest": {"warmup_days": 0}, "segments": segments,
                "workstation_history": {"auto_sync_workers": workers}}
    hosts = {name: SimpleNamespace(id=name, enabled=name != "disabled", research_enabled=name != "shadow")
             for name in [*workers, "other"]}
    configured = {s: CATALOG_SPECS[s] for s in ("EURUSD", "XAUUSD")}
    specs = {**{s: {**spec, "history_only": True} for s, spec in CATALOG_SPECS.items()}, **configured}
    console = SimpleNamespace(app=SimpleNamespace(data_dir=data), settings=settings, history_symbols=specs,
                              _history_snapshot=lambda **kw: specs)
    console.history_updates = HistoryUpdates(console)
    console.live_collection = lambda: Console.live_collection(console)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(config, "symbols", lambda: configured)
    monkeypatch.setattr(prewarm, "load_hosts", lambda _: hosts)
    calls, cache, failures = [], set(), set()

    def sync(host, objects, stop, *, progress):
        symbols = tuple(sorted({o.symbol for o in objects}))
        calls.append((host.id, symbols))
        if any(s in failures for s in symbols):
            raise RuntimeError("測試連線失敗")
        for obj in objects:
            times = pd.read_parquet(obj.path, columns=["time"]).time
            assert times.lt(pd.Timestamp("2022-01-01", tz="UTC")).all()
            key = host.id, obj.sha256
            progress(obj, key in cache)
            cache.add(key)

    monkeypatch.setattr(prewarm, "sync_host", sync)

    def write(symbol, year=2020, volume=1.0):
        path = data / "m1" / symbol / f"{year}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        m1_factory([f"{year}-06-01"], volume=volume).to_parquet(path, index=False)

    def append(symbol, year):
        row = selection(data, specs)[symbol]
        return publish(data, symbol, specs[symbol], row["version"], m1_factory([f"{year}-06-02"]))

    with (tmp_path / "research.lock").open("a") as owner, ExitStack() as cleanup:
        def manager(*, research=True, gate=None):
            result = prewarm.MarketPrewarm(data, state_dir=tmp_path / "queue",
                                           owner_fd=owner.fileno() if research else None, admission=gate)
            cleanup.callback(result.shutdown)
            return result

        yield SimpleNamespace(data=data, root=tmp_path, workers=workers, manager=manager, write=write, append=append,
                              history=console.history_updates, calls=calls, cache=cache, failures=failures,
                              live=lambda symbol: Console.set_live_collection(console, symbol, enabled=True))


def _idle(manager):
    until = time.monotonic() + 3
    while manager.active_jobs() and time.monotonic() < until:
        time.sleep(.005)
    assert not manager.active_jobs()


def _tick(manager):
    manager._poll_auto()
    _idle(manager)


def test_two_workstations_prioritize_revisions_and_follow_live_subscriptions(world):
    world.write("EURUSD")
    world.write("EURUSD", 2021)
    world.write("XAUUSD", 2022)  # Only the holdout year is installed.
    world.write("AUDUSD")  # Local archive exists before the operator adds it.
    manager = world.manager()
    _tick(manager)
    assert sorted(world.calls) == [("home", ("EURUSD",)), ("office", ("EURUSD",))]
    view = manager.listing()
    assert view["sync_workers"] == ["office", "home", "other"]
    assert view["auto_sync_workers"] == ["office", "home"]
    assert set(view["auto_symbols"]) == {"XAUUSD", "EURUSD"}
    assert all(job["trigger"] == "auto" and job["state"] == "done" for job in view["jobs"])
    world.write("EURUSD", 2022)
    _tick(manager)
    assert len(world.calls) == 2

    assert world.live("AUDUSD")["history_linked"]
    assert world.append("EURUSD", 2021) == 1
    _tick(manager)
    assert sorted(world.calls[2:]) == [("home", ("EURUSD",)), ("office", ("EURUSD",))]
    assert all(job["cache_hits"] == 1 for job in manager.listing()["jobs"][:2])
    _tick(manager)
    assert sorted(world.calls[4:]) == [("home", ("AUDUSD",)), ("office", ("AUDUSD",))]
    assert {row["symbol"] for row in manager.listing()["symbols"]} == {"EURUSD", "XAUUSD", "AUDUSD"}
    _tick(manager)
    assert len(world.calls) == 6

    cached = world.cache.copy()
    world.history.toggle("AUDUSD", False)
    world.write("AUDUSD", volume=7)
    _tick(manager)
    assert len(world.calls) == 6 and world.cache == cached
    assert "AUDUSD" not in manager.listing()["auto_symbols"]
    world.history.toggle("AUDUSD", True)
    before = manager.listing()
    previous = next(job for job in before["jobs"] if job["symbols"] == ["AUDUSD"])
    current = next(item for item in before["symbols"] if item["symbol"] == "AUDUSD")
    assert current["selection_version"] != previous["selection_versions"]["AUDUSD"]
    _tick(manager)
    assert sorted(world.calls[6:]) == [("home", ("AUDUSD",)), ("office", ("AUDUSD",))]

    world.history.toggle("EURUSD", False)
    manager.submit({"workers": ["other"], "symbols": ["EURUSD", "AUDUSD"]})
    _idle(manager)
    assert world.calls[-1] == ("other", ("AUDUSD", "EURUSD"))


def test_new_selection_waits_for_local_history_and_revocation_stops_transfer(world, monkeypatch):
    world.workers[:] = ["home"]
    world.live("NZDUSD")
    manager = world.manager()
    _tick(manager)
    assert not world.calls
    assert world.append("NZDUSD", 2020) == 1
    _tick(manager)
    cached = world.cache.copy()
    assert world.calls == [("home", ("NZDUSD",))]
    assert world.append("NZDUSD", 2021) == 1
    entered = threading.Event()

    def transferring(host, objects, stop, *, progress):
        entered.set()
        assert stop.wait(3)
        raise RuntimeError("取消同步")

    monkeypatch.setattr(prewarm, "sync_host", transferring)
    manager._poll_auto()
    assert entered.wait(2)
    world.history.toggle("NZDUSD", False)
    _tick(manager)
    assert manager.listing()["jobs"][0]["state"] == "cancelled"
    assert world.cache == cached
    _tick(manager)
    assert len(manager.listing()["jobs"]) == 2


def test_subscription_is_checked_between_objects_before_next_poll(world, monkeypatch):
    world.write("EURUSD")
    world.write("EURUSD", 2021)
    world.workers[:] = ["home"]
    sent = []

    def sync(host, objects, stop, *, progress):
        for obj in objects:
            sent.append(obj.year)
            world.history.toggle("EURUSD", False)
            progress(obj, False)

    monkeypatch.setattr(prewarm, "sync_host", sync)
    manager = world.manager()
    _tick(manager)
    job, = manager.listing()["jobs"]
    assert sent == [2020]
    assert job["state"] == "cancelled" and job["files_completed"] == 1


def test_unreadable_local_archive_allows_other_subscriptions_to_sync(world, monkeypatch):
    world.write("EURUSD")
    world.write("XAUUSD")
    world.workers[:] = ["office"]
    manager = world.manager()
    revision = manager._auto_revision

    def changing(symbol, windows):
        if symbol == "EURUSD":
            raise OSError("source replaced")
        return revision(symbol, windows)

    monkeypatch.setattr(manager, "_auto_revision", changing)
    assert "EURUSD" in manager._poll_auto()
    _idle(manager)
    assert world.calls == [("office", ("XAUUSD",))]


def test_legacy_success_and_manual_only_configured_symbols_survive_bad_selection(world):
    world.workers[:] = ["home"]
    world.write("EURUSD")
    manager = world.manager()
    manager.submit({"workers": ["home"], "symbols": ["EURUSD"]})
    _idle(manager)
    saved, = manager.listing()["jobs"]
    manager.shutdown()
    saved.pop("selection_versions")
    (world.root / "queue" / "jobs.json").write_text(json.dumps({"schema": 1, "jobs": [saved]}))
    recovered = world.manager()
    _tick(recovered)
    assert len(world.calls) == 1
    selection_path = world.data / "history_updates" / "selection.json"
    selection_path.parent.mkdir(exist_ok=True)
    selection_path.write_text("invalid")
    assert "auto_error" in recovered.listing()
    recovered.submit({"workers": ["home"], "symbols": ["EURUSD"]})
    _idle(recovered)
    assert len(world.calls) == 2


def test_failures_back_off_across_restart_and_allow_other_symbols(world, monkeypatch):
    world.workers[:] = ["home"]
    for symbol in ("EURUSD", "XAUUSD"):
        world.write(symbol)
    world.failures.add("EURUSD")
    manager = world.manager()
    _tick(manager)
    failed, = manager.listing()["jobs"]
    assert failed["state"] == "error" and failed["retry_after"] > time.time()
    _tick(manager)
    assert world.calls == [("home", ("EURUSD",)), ("home", ("XAUUSD",))]
    manager.shutdown()
    restarted = world.manager()
    _tick(restarted)
    assert len(world.calls) == 2
    fake_time = SimpleNamespace(time=lambda: failed["retry_after"] + 1, monotonic=time.monotonic)
    monkeypatch.setattr(prewarm, "time", fake_time)
    _tick(restarted)
    latest = restarted.listing()["jobs"][0]
    assert latest["state"] == "error"
    assert latest["retry_delay"] == 2 * failed["retry_delay"]


def test_restart_resumes_same_job_and_revalidates_removed_subscription(world, monkeypatch):
    world.workers[:] = ["home"]
    world.write("AUDUSD")
    world.history.toggle("AUDUSD", True)
    entered = threading.Event()
    sync = prewarm.sync_host

    def incomplete(host, objects, stop, *, progress):
        entered.set()
        assert stop.wait(3)
        raise RuntimeError("停止")

    monkeypatch.setattr(prewarm, "sync_host", incomplete)
    manager = world.manager()
    manager._poll_auto()
    assert entered.wait(2)
    manager.shutdown()
    job, = manager.listing()["jobs"]
    assert job["state"] == "queued"

    monkeypatch.setattr(prewarm, "sync_host", sync)
    gate = AdmissionGate(world.root / "admission")
    gate.close("a" * 16)
    restarted = world.manager(gate=gate)
    restarted._poll_auto()
    assert restarted.active_jobs()[0]["id"] == job["id"] and not world.calls
    gate.release("a" * 16)
    _tick(restarted)
    finished, = restarted.listing()["jobs"]
    assert finished["id"] == job["id"] and finished["state"] == "done"
    restarted.shutdown()
    world.history.toggle("AUDUSD", False)
    # Simulate an unexpected process exit after it wrote the transfer state.
    finished["state"] = "syncing"
    (world.root / "queue" / "jobs.json").write_text(json.dumps({"schema": 1, "jobs": [finished]}))
    removed = world.manager()
    _tick(removed)
    assert removed.listing()["jobs"][0]["state"] == "cancelled"
    assert world.calls == [("home", ("AUDUSD",))]


def test_closed_admission_no_scheduler_in_console_and_prompt_owner_wake(world, monkeypatch):
    for symbol in ("EURUSD", "XAUUSD"):
        world.write(symbol)
    world.workers[:] = ["home"]
    console = world.manager(research=False)
    _tick(console)
    with pytest.raises(RuntimeError, match="研究服務"):
        console.start_auto()
    assert not world.calls
    console.shutdown()
    gate = AdmissionGate(world.root / "admission")
    gate.close("b" * 16)
    owner = world.manager(gate=gate)
    owner._poll_auto()
    assert not owner.active_jobs() and not world.calls
    gate.release("b" * 16)
    monkeypatch.setattr(prewarm, "_POLL_SECONDS", 3600)
    owner.start_auto()
    owner.start_auto()
    until = time.monotonic() + 3
    while len(world.calls) < 2 and time.monotonic() < until:
        time.sleep(.005)
    _idle(owner)
    assert world.calls == [("home", ("EURUSD",)), ("home", ("XAUUSD",))]
    owner.shutdown()
    assert not owner._threads


def test_managed_maintenance_pauses_inflight_auto_transfers_and_reuses_the_job(world, monkeypatch):
    world.workers[:] = ["home"]
    world.write("EURUSD")
    gate = AdmissionGate(world.root / "admission")
    manager = world.manager(gate=gate)
    entered = threading.Event()
    transfer = prewarm.sync_host

    def wait_for_maintenance(host, objects, stop, *, progress):
        entered.set()
        assert stop.wait(3)
        raise RuntimeError("中止傳輸")

    monkeypatch.setattr(prewarm, "sync_host", wait_for_maintenance)
    manager._poll_auto()
    assert entered.wait(2)
    job_id = manager.active_jobs()[0]["id"]
    gate.close("c" * 16)
    manager._poll_auto()
    until = time.monotonic() + 3
    while job_id in manager._threads and time.monotonic() < until:
        time.sleep(.005)
    job, = manager.listing()["jobs"]
    assert job["id"] == job_id and job["state"] == "queued" and not world.calls
    monkeypatch.setattr(prewarm, "sync_host", transfer)
    gate.release("c" * 16)
    _tick(manager)
    job, = manager.listing()["jobs"]
    assert job["id"] == job_id and job["state"] == "done"


def test_recheck_uses_the_receipts_precision_without_extending_the_window():
    now = 1797865561.0000007
    stamp = datetime.fromtimestamp(now, tz=timezone.utc)
    assert stamp.timestamp() > now
    job = {"updated": stamp.isoformat()}
    assert not prewarm._recheck_due(job, now)
    assert prewarm._recheck_due(job, stamp.timestamp() - 0.000001)
    assert not prewarm._recheck_due(job, stamp.timestamp() + 7 * 86400 - 0.000001)
    assert prewarm._recheck_due(job, stamp.timestamp() + 7 * 86400)


def test_far_apart_remote_drift_checks_repair_one_symbol_per_worker(world, monkeypatch):
    for symbol in ("EURUSD", "XAUUSD"):
        world.write(symbol)
    world.workers[:] = ["home"]
    manager = world.manager()
    _tick(manager)
    _tick(manager)
    now = time.time() + 8 * 86400
    monkeypatch.setattr(prewarm, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    monkeypatch.setattr(prewarm, "_now", lambda: datetime.fromtimestamp(now, tz=timezone.utc).isoformat())
    world.cache.clear()
    assert all(job.get("recheck_due") for job in manager.listing()["jobs"])
    assert not any("recheck_due" in job for job in manager._jobs)
    _tick(manager)
    checked = manager.listing()["jobs"][0]
    assert not checked.get("recheck_due")
    assert checked["recheck"] is True and checked["bytes_uploaded"] > 0
    _tick(manager)
    assert len(world.calls) == 3


def test_future_recheck_after_owner_clock_rollback_is_reissued_once(world, monkeypatch):
    world.workers[:] = ["home"]
    world.write("EURUSD")
    manager = world.manager()
    _tick(manager)
    manager._jobs[-1]["recheck"] = True
    now = time.time() - 20 * 86400
    monkeypatch.setattr(prewarm, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    monkeypatch.setattr(prewarm, "_now", lambda: datetime.fromtimestamp(now, tz=timezone.utc).isoformat())
    assert manager.listing()["jobs"][0]["recheck_due"]
    _tick(manager)
    checked = manager.listing()["jobs"][0]
    assert checked["recheck"] and not checked.get("recheck_due")
    _tick(manager)
    assert world.calls == [("home", ("EURUSD",))] * 2


def test_early_warmup_changes_auto_and_manual_prewarm_after_restart(world):
    world.workers[:] = ["home"]
    for year in (2017, 2018, 2019, 2020):
        world.write("EURUSD", year)
    manager = world.manager()
    _tick(manager)
    initial, = manager.listing()["jobs"]
    assert initial["files_total"] == 1
    policy = prewarm._windows(config.settings())
    warm, end = pd.Timestamp("2018-05-01", tz="UTC"), pd.Timestamp("2021-01-01", tz="UTC")
    requested = policy.assigned(world.data, "EURUSD", warm, end, threading.Event())
    assert [item.year for item in requested] == [2018, 2019, 2020]
    assert not all(("home", item.sha256) in world.cache for item in requested)
    assert policy.for_symbol(world.data, "EURUSD")[0][0] == warm
    assert policy.for_symbol(world.data, "XAUUSD") == policy.periods
    assert policy.for_symbol(world.root / "other-data", "EURUSD") == policy.periods
    with pytest.raises(ValueError, match="保留段"):
        policy.assigned(world.data, "EURUSD", warm - pd.Timedelta(days=365),
                        pd.Timestamp("2022-01-02", tz="UTC"), threading.Event())
    assert policy.for_symbol(world.data, "EURUSD")[0][0] == warm
    assert manager.listing()["symbols"][0]["revision"] != initial["verified_revisions"]["EURUSD"]
    manager.shutdown()
    restarted = world.manager()
    _tick(restarted)
    synced = restarted.listing()["jobs"][0]
    assert synced["state"] == "done" and synced["trigger"] == "auto" and synced["files_total"] == 3
    assert all(("home", item.sha256) in world.cache for item in requested)
    restarted.submit({"workers": ["home"], "symbols": ["EURUSD"]})
    _idle(restarted)
    manual = restarted.listing()["jobs"][0]
    assert manual["state"] == "done" and manual["cache_hits"] == 3 and manual["bytes_uploaded"] == 0
    assert manual["verified_revisions"] == synced["verified_revisions"]
