"""Test historical data prewarm, phase safety, and atomically published cache objects."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

from fx.data import config
from fx.data.cache_files import link_verified
from fx.shadow.hosts import Host
from fx.web import market_cache, market_prewarm, optimize_remote
from fx.web.api import ApiError

from screen_util import EDGE, make_data


def _host(tmp, name):
    return Host(name, f"{name}.example", "worker", tmp / "id", tmp / "known")


def _wait(manager, count=2):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        jobs = manager.listing()["jobs"][:count]
        if len(jobs) == count and all(job["state"] not in {"queued", "syncing"} for job in jobs):
            return jobs
        time.sleep(0.01)
    pytest.fail(f"Jobs did not finish: {manager.listing()['jobs']}")


def test_canonical_phase_objects_match_prewarm_and_exclude_holdout(tmp_path, monkeypatch):
    monkeypatch.setattr(market_cache.config, "ROOT", tmp_path)
    data = tmp_path / "data"
    make_data(data, EDGE, start="2020-12-28", end="2021-01-08")
    seg = {"tune": ["2020-12-29", "2020-12-31"], "validate": ["2020-12-31", "2021-01-04"],
           "holdout": ["2021-01-04", None]}
    stop = threading.Event()
    windows = [market_cache.permitted_window(seg, phase, 1) for phase in ("tune", "validate")]
    for window in windows:
        warm, limit = window
        narrow = warm + pd.Timedelta(hours=1), limit - pd.Timedelta(hours=1)
        full = market_cache.market_objects(data, "EURUSD", warm, limit, window, stop)
        objects = market_cache.market_objects(data, "EURUSD", *narrow, window, stop)
        assert objects == full
        for item in objects:
            times = pd.read_parquet(item.path)["time"]
            assert times.min() >= warm
            assert times.max() + pd.Timedelta(minutes=1) <= limit
    source = data / "m1" / "EURUSD" / "2021.parquet"
    original = market_cache.market_objects(data, "EURUSD", *windows[1], windows[1], stop)
    altered = pd.read_parquet(original[1].path)
    altered["volume"] *= 3
    altered.to_parquet(original[1].path, index=False)
    rebuilt = market_cache.market_objects(data, "EURUSD", *windows[1], windows[1], stop)
    assert rebuilt == original
    frame = pd.read_parquet(source)
    frame["volume"] *= 2
    frame.to_parquet(source, index=False)
    changed = market_cache.market_objects(data, "EURUSD", *windows[1], windows[1], stop)
    assert changed[1].sha256 != original[1].sha256


def test_validation_resolves_283_days_and_both_stations_reuse_the_prewarmed_year(tmp_path, monkeypatch, m1_factory):
    from fx.screen import core, remote
    from screen_util import CFG, make_strategy

    data = tmp_path / "data"
    symbol_dir = data / "m1" / "EURUSD"
    symbol_dir.mkdir(parents=True)
    full_year = symbol_dir / "2020.parquet"
    m1_factory(["2020-01-15", "2020-03-25", "2020-12-30"]).to_parquet(full_year, index=False)
    m1_factory(["2021-01-04"]).to_parquet(symbol_dir / "2021.parquet", index=False)
    rule = "## 所需數據\n\n| 週期 | 回看根數 | 用途 |\n|---|---|---|\n| D1 | 2 | 趨勢 |\n"
    code = make_strategy(tmp_path / "strategies", extra=rule)
    segments = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2022-01-01"],
                "holdout": ["2022-01-01", None]}
    ctx = core.make_ctx(cfg=CFG, segments=segments, data_dir=data, cache_dir=tmp_path / "cache")
    target = core.load_target(code, ctx.symbols)
    spec = core._spec(ctx, target, "validate", target.defaults, "data", None, 0, "驗證段", cacheable=False)
    assert spec.warmup_days == 283
    settings = {"segments": segments, "backtest": {"warmup_days": 30}}
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "settings", lambda: settings)
    policy = market_prewarm._windows(settings)
    sync, _ = market_prewarm._objects(data, [spec.symbol], policy, threading.Event())
    cache = {item.sha256 for item in sync}
    assert hashlib.sha256(full_year.read_bytes()).hexdigest() in cache
    checks = []
    def verify(host, items, stop):
        assert all(item.sha256 in cache for item in items)
        assert {item.year for item in items} == {2020, 2021}
        assert next(item for item in items if item.year == 2020).path == full_year
        checks.append(host.id)
        return cache
    monkeypatch.setattr(market_cache, "_existing", verify)
    monkeypatch.setattr(remote, "assigned_host", lambda worker: _host(tmp_path, worker))
    monkeypatch.setattr(optimize_remote, "_upload", lambda *_args, **_kw: pytest.fail("preflight uploaded M1"))
    for station in ("home", "office"):
        remote.preflight_validation(station, [spec])
    assert checks == ["home", "office"]
    assert not (tmp_path / ".cache" / "workstation-market" / "warmups").exists()


def test_raw_year_with_out_of_year_rows_is_filtered_before_sync(tmp_path, monkeypatch, m1_factory):
    data = tmp_path / "data"
    root = data / "m1" / "EURUSD"
    root.mkdir(parents=True)
    source = root / "2020.parquet"
    frame = m1_factory(["2020-01-02", "2020-12-31", "2022-01-01"])
    frame.to_parquet(source, index=False)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    segments = {"tune": ["2020-01-01", "2021-01-01"], "validate": ["2021-01-01", "2022-01-01"],
                "holdout": ["2022-01-01", None]}
    policy = market_cache.MarketWindows.from_segments(segments, 0)
    objects, _ = market_prewarm._objects(data, ["EURUSD"], policy, threading.Event())
    item, = objects
    assert item.path != source
    pd.testing.assert_frame_equal(pd.read_parquet(item.path), frame.iloc[:2])


def test_prewarm_two_hosts_and_reuses_cache(tmp_path, monkeypatch):
    hosts = {name: _host(tmp_path, name) for name in ("office", "mt4")}
    data = tmp_path / "data"
    make_data(data, EDGE, start="2020-12-28", end="2021-01-08")
    segments = {"tune": ["2020-12-29", "2020-12-31"], "validate": ["2020-12-31", "2021-01-04"],
                "holdout": ["2021-01-04", None]}
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "settings", lambda: {"backtest": {"warmup_days": 1}, "segments": segments})
    monkeypatch.setattr(config, "symbols", lambda: {"EURUSD": {}})
    monkeypatch.setattr(market_prewarm, "load_hosts", lambda _: hosts)
    barrier = threading.Barrier(2)
    remote_objects = {name: {} for name in hosts}
    uploads = []
    workspaces = {}

    def ps(host, command, **options):
        if "'begin-use'" in command:
            return subprocess.CompletedProcess([], 0, "legacy-worker\n", "")
        if "foreach ($digest" in command:
            barrier.wait(timeout=3)
            candidates = remote_objects[host.id]
            return subprocess.CompletedProcess([], 0, "\n".join(candidates), "")
        if "[IO.File]::Move" in command:
            # Nothing is visible in the content-addressed cache before publication.
            name, body = workspaces.pop(host.id)
            assert hashlib.sha256(body).hexdigest() == name
            remote_objects[host.id][name] = body
        return subprocess.CompletedProcess([], 0, "", "")

    def upload(host, path, destination, *args, **kwargs):
        assert "/jobs/prewarm-" in destination
        name = Path(destination).stem
        uploads.append((host.id, name))
        workspaces[host.id] = name, path.read_bytes()

    monkeypatch.setattr(optimize_remote, "_ps", ps)
    monkeypatch.setattr(optimize_remote, "_upload", upload)
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *_args, **_kwargs: None)
    manager = market_prewarm.MarketPrewarm(data, state_dir=tmp_path / "state")
    with pytest.raises(RuntimeError, match="另一個平台"):
        market_prewarm.MarketPrewarm(data, state_dir=tmp_path / "state")
    request = {"workers": list(hosts), "symbols": ["EURUSD"]}
    listed_symbol = manager.listing()["symbols"][0]
    assert listed_symbol["files"] == 2
    listed_revision = listed_symbol["revision"]
    assert len(manager.submit(request)["jobs"]) == 2
    cold = _wait(manager)
    assert all(job["state"] == "done" and job["files_completed"] == job["files_total"] == 2
               and job["cache_hits"] == 0 and job["bytes_uploaded"] > 0 for job in cold), cold
    assert all(job["verified_revisions"] == {"EURUSD": listed_revision} for job in cold)
    assert len(uploads) == 4
    manager.submit(request)
    warm = _wait(manager)
    assert all(job["state"] == "done" and job["cache_hits"] == job["files_total"] == 2
               and job["bytes_uploaded"] == 0 for job in warm), warm
    assert all(job["verified_revisions"] == {"EURUSD": listed_revision} for job in warm)
    assert len(uploads) == 4
    manager.shutdown()
    recovered = market_prewarm.MarketPrewarm(data, state_dir=tmp_path / "state")
    assert recovered.listing()["jobs"][:2] == warm
    with pytest.raises(ApiError):
        recovered.submit({"workers": ["../../tmp"], "symbols": ["EURUSD"]})
    with pytest.raises(ApiError):
        recovered.submit({"workers": ["office"], "symbols": ["../../tmp"]})
    recovered.shutdown()


def test_interrupted_job_visible_after_restart(tmp_path):
    job = {"state": "syncing", "worker": "office"}
    (tmp_path / "jobs.json").write_text(json.dumps({"schema": 1, "jobs": [job]}))
    manager = market_prewarm.MarketPrewarm(tmp_path / "data", state_dir=tmp_path)
    assert manager.listing()["jobs"][0]["state"] == "interrupted"
    manager.shutdown()


def test_source_revision_tracks_content_and_source_set(tmp_path):
    data = tmp_path / "data"
    make_data(data, EDGE, start="2020-12-28", end="2021-01-08")
    windows = [(pd.Timestamp("2020-12-29", tz="UTC"), pd.Timestamp("2021-01-04", tz="UTC"))]
    stop = threading.Event()
    first, first_files = market_prewarm._source_inventory(data, "EURUSD", windows, stop)
    assert market_prewarm._source_inventory(
        data, "EURUSD", [(windows[0][0] - pd.Timedelta(days=1), windows[0][1])], stop)[0] != first
    source = data / "m1" / "EURUSD" / "2020.parquet"
    frame = pd.read_parquet(source)
    frame["volume"] += 1
    frame.to_parquet(source, index=False)
    changed, _ = market_prewarm._source_inventory(data, "EURUSD", windows, stop)
    assert changed != first
    extra = source.with_name("2021.parquet")
    extra.write_bytes(source.read_bytes())
    added, _ = market_prewarm._source_inventory(data, "EURUSD", windows, stop)
    assert added != changed
    extra.unlink()
    removed, _ = market_prewarm._source_inventory(data, "EURUSD", windows, stop)
    assert removed != added
    assert len(first_files) == 2


def test_identical_symbol_sources_keep_separate_revisions(tmp_path):
    data = tmp_path / "data"
    make_data(data, EDGE, start="2020-12-28", end="2021-01-08")
    eur = data / "m1" / "EURUSD"
    gbp = data / "m1" / "GBPUSD"
    gbp.mkdir(parents=True)
    for source in eur.glob("*.parquet"):
        (gbp / source.name).write_bytes(source.read_bytes())
    windows = [(pd.Timestamp("2020-12-29", tz="UTC"), pd.Timestamp("2021-01-04", tz="UTC"))]
    policy = market_cache.MarketWindows(tuple(windows), (windows[0][1], None))
    objects, revisions = market_prewarm._objects(data, ["EURUSD", "GBPUSD"], policy, threading.Event())
    assert len(objects) < 6  # Identical remote payloads are deduplicated.
    assert set(revisions) == {"EURUSD", "GBPUSD"}
    assert revisions["EURUSD"] != revisions["GBPUSD"]
    assert revisions["EURUSD"] == market_prewarm._source_inventory(
        data, "EURUSD", windows, threading.Event())[0]
    assert revisions["GBPUSD"] == market_prewarm._source_inventory(
        data, "GBPUSD", windows, threading.Event())[0]


def test_prewarm_rejects_selected_symbol_with_no_local_sources(tmp_path):
    data = tmp_path / "data"
    make_data(data, EDGE, start="2020-12-28", end="2021-01-08")
    windows = [(pd.Timestamp("2020-12-29", tz="UTC"), pd.Timestamp("2021-01-04", tz="UTC"))]
    with pytest.raises(ValueError, match="GBPUSD.*沒有本機歷史資料"):
        policy = market_cache.MarketWindows(tuple(windows), (windows[0][1], None))
        market_prewarm._objects(data, ["EURUSD", "GBPUSD"], policy, threading.Event())


def test_done_job_records_only_stable_nonempty_source_revisions(tmp_path, monkeypatch):
    host = _host(tmp_path, "office")
    obj = market_cache.MarketObject("EURUSD", 2020, tmp_path / "source", 5, "a" * 64, "b" * 64)
    monkeypatch.setattr(market_prewarm, "_objects", lambda *_args: ([obj], {"EURUSD": "before"}))
    monkeypatch.setattr(market_prewarm, "sync_host", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(market_prewarm, "_source_inventory", lambda *_args, **_kwargs: ("after", {}))
    manager = market_prewarm.MarketPrewarm(tmp_path / "data", state_dir=tmp_path / "state")
    job = {"id": "test", "worker": "office", "symbols": ["EURUSD"], "state": "queued",
           "files_completed": 0, "bytes_completed": 0, "bytes_uploaded": 0, "cache_hits": 0}
    try:
        policy = market_cache.MarketWindows((), (pd.Timestamp("2024-01-01", tz="UTC"), None))
        manager._run(host, policy, job)
        assert job["state"] == "error"
        assert "verified_revisions" not in job
    finally:
        manager.shutdown()


def test_job_retention_keeps_recent_history_and_old_success_baselines(tmp_path):
    jobs = [{"id": "quiet-success", "worker": "quiet", "symbols": ["EURUSD"], "state": "done"},
            {"id": "quiet-error", "worker": "quiet", "symbols": ["EURUSD"], "state": "error"}]
    jobs += [{"id": f"busy-{i}", "worker": "busy", "symbols": ["EURUSD"], "state": "done"}
             for i in range(105)]
    retained = market_prewarm._retain_jobs(jobs)
    assert retained[:2] == jobs[:2]
    assert retained[2:] == jobs[-100:]
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "jobs.json").write_text(json.dumps({"schema": 1, "jobs": retained}))
    manager = market_prewarm.MarketPrewarm(tmp_path / "data", state_dir=state_dir)
    try:
        assert [job["id"] for job in manager.listing()["jobs"]] == [
            job["id"] for job in reversed(retained)]
    finally:
        manager.shutdown()


def test_worker_links_verified_data_and_refuses_corrupt_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    body = b"m1 object"
    digest = hashlib.sha256(body).hexdigest()
    source = cache / f"{digest}.parquet"
    source.write_bytes(body)
    target = tmp_path / "job" / "linked.parquet"
    link_verified(cache, target, digest)
    assert target.stat().st_ino == source.stat().st_ino
    target.unlink()
    monkeypatch.setattr(os, "link", lambda *_: (_ for _ in ()).throw(OSError("links unavailable")))
    link_verified(cache, target, digest)
    assert target.read_bytes() == body
    target.unlink()
    source.write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum mismatch"):
        link_verified(cache, target, digest)
    assert not target.exists()


def test_cache_checks_bound_windows_powershell_command_length(tmp_path, monkeypatch):
    import base64
    import re

    monkeypatch.setattr(config, "ROOT", tmp_path)
    objects = [market_cache.MarketObject("EURUSD", 2015, tmp_path, 0, f"{i:064x}", f"{i:064x}")
               for i in range(45)]
    groups = []

    def ps(_, script, **options):
        argv = base64.b64encode(script.encode("utf-16-le"))
        assert len(argv) < 8000
        hashes = re.findall(r"'([a-f0-9]{64})'", script)
        groups.append(len(hashes))
        return subprocess.CompletedProcess([], 0, "\n".join(hashes), "")

    monkeypatch.setattr(optimize_remote, "_ps", ps)
    monkeypatch.setattr(optimize_remote, "_upload", lambda *a, **kw: pytest.fail("cached object uploaded"))
    market_cache.stage_objects(_host(tmp_path, "office"), "jobs/test", objects, threading.Event())
    assert groups == [20, 20, 5]


def test_cache_only_worker_reports_missing_objects_without_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    host = Host("home", "worker.example", "worker", tmp_path / "id", tmp_path / "known",
                market_cache_only=True)
    good = market_cache.MarketObject("EURUSD", 2020, tmp_path / "good.parquet", 100,
                                     "a" * 64, "b" * 64)
    missing = market_cache.MarketObject("EURUSD", 2021, tmp_path / "missing.parquet", 250,
                                        "c" * 64, "d" * 64)
    monkeypatch.setattr(market_cache, "_existing", lambda _host, items, _stop: {good.sha256})
    monkeypatch.setattr(optimize_remote, "_upload", lambda *a, **k: pytest.fail("cache-only uploaded M1"))
    observed = []
    with pytest.raises(RuntimeError, match=r"EURUSD/2021.*250 bytes.*禁止上傳 M1"):
        market_cache.stage_objects(host, "jobs/cache-only", [good, missing], threading.Event(),
                                   progress=lambda item, hit: observed.append((item.year, hit)))
    assert observed == [(2020, True), (2021, None)]


def test_cache_only_worker_reuses_all_verified_objects_without_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    host = Host("home", "worker.example", "worker", tmp_path / "id", tmp_path / "known",
                market_cache_only=True)
    obj = market_cache.MarketObject("XAUUSD", 2020, tmp_path / "gold.parquet", 100,
                                    "a" * 64, "b" * 64)
    monkeypatch.setattr(market_cache, "_existing", lambda *_a: {obj.sha256})
    monkeypatch.setattr(optimize_remote, "_upload", lambda *a, **k: pytest.fail("cache-only uploaded M1"))
    observed = []
    market_cache.stage_objects(host, "jobs/cache-only", [obj], threading.Event(),
                               progress=lambda item, hit: observed.append((item.year, hit)))
    assert observed == [(2020, True)]


@pytest.mark.parametrize("station", ["windows-mt4", "windows-office"])
def test_dedicated_prewarm_only_publishes_missing_objects_and_keeps_jobs_cache_only(station, tmp_path, monkeypatch):
    from fx.shadow.hosts import load_hosts

    host = load_hosts(config.settings())[station]
    assert host.market_cache_only and station in market_prewarm._auto_hosts(config.settings())
    monkeypatch.setattr(config, "ROOT", tmp_path)
    stop = threading.Event()
    good = market_cache.MarketObject("AUDUSD", 2019, tmp_path / "a", 100, "a" * 64, "a" * 64)
    missing = market_cache.MarketObject("AUDUSD", 2020, tmp_path / "b", 300, "b" * 64, "b" * 64)
    mem = {good.sha256}
    calls = []
    monkeypatch.setattr(market_cache, "_existing", lambda *_: set(mem))
    monkeypatch.setattr(market_cache, "begin_use", lambda *_: True)
    monkeypatch.setattr(market_cache, "end_use", lambda *_: None)
    monkeypatch.setattr(market_cache, "prepare_workspace", lambda *a, **kw: None)
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *_: None)
    def put(station, action, remote, digest, **kwargs):
        assert action == "cache-put" and remote.startswith("jobs/prewarm-")
        mem.add(digest)
        return True
    monkeypatch.setattr(market_cache, "_client_command", put)
    monkeypatch.setattr(market_cache, "_prewarm_upload", lambda h, remote, item, stop: calls.append(item.path))
    monkeypatch.setattr(market_cache, "_transfer_lock", lambda *_: pytest.fail("唯讀派工不應等同步鎖"))
    with pytest.raises(RuntimeError, match="禁止上傳"):
        market_cache.stage_objects(host, "jobs/screen-one", [good, missing], stop)
    with pytest.raises(ValueError):
        market_cache.stage_objects(host, "jobs/opt-one", [missing], stop, prewarm=True)
    from contextlib import nullcontext
    monkeypatch.setattr(market_cache, "_transfer_lock", lambda *_: nullcontext())
    for _ in range(2):
        market_prewarm.sync_host(host, [good, missing], stop)
    assert calls == [missing.path] and host.market_cache_only
    market_cache.stage_objects(host, "jobs/screen-two", [good, missing], stop)
    assert calls == [missing.path]


@pytest.mark.parametrize("home", [None, "C:/Users/fxoffice"])
@pytest.mark.parametrize("first,expected", [
    (b"ab", "reput"), (b"bad", "put"), (b"abcdef", None), (b"", "put"),
])
def test_prewarm_resumes_only_verified_prefix_across_jobs(first, expected, home, tmp_path, monkeypatch):
    host = Host("office", "office.example", "worker", tmp_path / "id", tmp_path / "known", remote_home=home)
    path = tmp_path / "2020.parquet"
    path.write_bytes(b"abcdef")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    item = market_cache.MarketObject("AUDUSD", 2020, path, 6, digest, digest)
    partial = first
    attempts = []

    def inspect(h, script, **kwargs):
        assert f".prewarm-{digest}.part" in script and "Get-FileHash" in script
        assert "transfer.active" in script and "[IO.File]::Move" in script
        reply = "empty" if not partial else f"{len(partial)} {hashlib.sha256(partial).hexdigest()}"
        return subprocess.CompletedProcess([], 0, "ready" if partial == path.read_bytes() else reply, "")

    def send(argv, *, input_data, **kwargs):
        nonlocal partial
        assert "ControlMaster=auto" not in argv and f".prewarm-{digest}.part" in input_data
        root = f"/{home}/" if home else ""
        assert f'"{root}.fx-shadow-worker/.prewarm-{digest}.part"' in input_data
        attempts.append(input_data.split()[0])
        if len(attempts) == 1:
            partial = b"abcd"
            raise optimize_remote.RemoteSSHTimeout("timeout")
        partial = path.read_bytes()
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(optimize_remote, "_ps", inspect)
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", send)
    uploaded = market_cache._prewarm_upload(host, "jobs/prewarm-0123456789abcdef", item, threading.Event())
    assert attempts == ([expected, "reput"] if expected else [])
    assert uploaded == (0 if expected is None else item.size - (len(first) if expected == "reput" else 0))


def test_cache_only_prewarm_submit_reports_missing_object_without_counting_it_complete(tmp_path, monkeypatch):
    host = Host("home", "worker.example", "worker", tmp_path / "id", tmp_path / "known",
                market_cache_only=True)
    objects = [
        market_cache.MarketObject("EURUSD", 2020, tmp_path / "hit-a.parquet", 100,
                                  "a" * 64, "b" * 64),
        market_cache.MarketObject("EURUSD", 2021, tmp_path / "missing.parquet", 250,
                                  "c" * 64, "d" * 64),
        market_cache.MarketObject("EURUSD", 2022, tmp_path / "hit-b.parquet", 300,
                                  "e" * 64, "f" * 64),
    ]
    segments = {"tune": ["2020-12-29", "2020-12-31"],
                "validate": ["2020-12-31", "2021-01-04"],
                "holdout": ["2021-01-04", None]}
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "settings", lambda: {"backtest": {"warmup_days": 1}, "segments": segments})
    monkeypatch.setattr(config, "symbols", lambda: {"EURUSD": {}})
    monkeypatch.setattr(market_prewarm, "load_hosts", lambda _: {"home": host})
    monkeypatch.setattr(market_prewarm, "_objects", lambda *_args: (objects, {"EURUSD": "revision"}))
    monkeypatch.setattr(market_cache, "begin_use", lambda *_args: False)
    monkeypatch.setattr(market_cache, "prepare_workspace", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(market_cache, "_existing", lambda _host, _objects, _stop:
                        {objects[0].sha256, objects[2].sha256})
    monkeypatch.setattr(optimize_remote, "_upload", lambda *a, **k: pytest.fail("cache-only uploaded M1"))
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *_args, **_kwargs: None)

    manager = market_prewarm.MarketPrewarm(tmp_path / "data", state_dir=tmp_path / "state")
    try:
        submitted = manager.submit({"workers": ["home"], "symbols": ["EURUSD"]})
        assert len(submitted["jobs"]) == 1
        job = _wait(manager, count=1)[0]
        assert job["state"] == "error"
        assert "工作站行情快取缺少 1 份（EURUSD/2021，共 250 bytes）" in job["message"]
        assert job["files_total"] == 3
        assert job["files_completed"] == 2
        assert job["cache_hits"] == 2
        assert job["bytes_total"] == 650
        assert job["bytes_completed"] == 400
        assert job["bytes_uploaded"] == 0
    finally:
        manager.shutdown()


@pytest.mark.parametrize("prefix_size", [0, 40, 100])
def test_sync_reports_only_the_bytes_added_to_a_verified_partial(tmp_path, monkeypatch, prefix_size):
    from contextlib import nullcontext

    host = _host(tmp_path, "home")
    source = tmp_path / "source.parquet"
    source.write_bytes(b"x" * 100)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    item = market_cache.MarketObject("EURUSD", 2020, source, 100, digest, digest)
    settings = {"backtest": {"warmup_days": 0}, "segments": {
        "tune": ["2020-01-01", "2021-01-01"], "validate": ["2021-01-01", "2022-01-01"],
        "holdout": ["2022-01-01", None]}, "workstation_history": {"auto_sync_workers": ["home"]}}
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(config, "symbols", lambda: {"EURUSD": {}})
    monkeypatch.setattr(market_prewarm, "load_hosts", lambda _: {"home": host})
    monkeypatch.setattr(market_prewarm, "_objects", lambda *args: ([item], {"EURUSD": "rev"}))
    monkeypatch.setattr(market_prewarm, "_source_inventory", lambda *args: ("rev", {source: 100}))
    monkeypatch.setattr(market_cache, "begin_use", lambda *args: True)
    monkeypatch.setattr(market_cache, "prepare_workspace", lambda *args, **kw: None)
    monkeypatch.setattr(market_cache, "_existing", lambda *args: set())
    monkeypatch.setattr(market_cache, "_transfer_lock", lambda *args: nullcontext())
    monkeypatch.setattr(market_cache, "_client_command", lambda *args, **kw: True)
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *args: None)
    partial = source.read_bytes()[:prefix_size]
    sends = []
    def inspect(*args, **kw):
        result = "ready" if len(partial) == 100 else (
            f"{len(partial)} {hashlib.sha256(partial).hexdigest()}" if partial else "empty")
        return subprocess.CompletedProcess([], 0, result, "")
    def send(*args, input_data, **kw):
        nonlocal partial
        sends.append(input_data.split()[0])
        partial = source.read_bytes()
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(optimize_remote, "_ps", inspect)
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", send)
    manager = market_prewarm.MarketPrewarm(tmp_path / "data", state_dir=tmp_path / "queue")
    try:
        manager.submit({"workers": ["home"], "symbols": ["EURUSD"]})
        job, = _wait(manager, count=1)
        assert job["state"] == "done" and job["files_completed"] == 1
        assert job["bytes_completed"] == 100 and job["bytes_uploaded"] == 100 - prefix_size
        assert sends == ({0: ["put"], 40: ["reput"], 100: []})[prefix_size]
    finally:
        manager.shutdown()


def test_installed_client_publishes_under_job_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    host = _host(tmp_path, "office")
    stop = threading.Event()
    digest = "f" * 64
    obj = market_cache.MarketObject("EURUSD", 2020, tmp_path / "source.parquet", 5, digest, digest)
    steps = []

    def run(_, script, **options):
        if "'begin-use'" in script:
            assert "'prewarm-test' 'prewarm'" in script
            steps.append("lease")
        elif "New-Item" in script:
            assert "'cache'" not in script
            steps.append("workspace")
        elif "Get-FileHash" in script:
            return subprocess.CompletedProcess([], 0, "", "")
        elif "'cache-put'" in script:
            assert f"'prewarm-test' '{digest}'" in script
            steps.append("cache-put")
        elif "'end-use'" in script:
            steps.append("end")
        else:
            pytest.fail(script)
        return subprocess.CompletedProcess([], 0, '{"ok":true}', "")

    monkeypatch.setattr(optimize_remote, "_ps", run)
    monkeypatch.setattr(optimize_remote, "_upload", lambda *args, **kwargs: steps.append("upload"))
    client = market_cache.begin_use(host, "jobs/prewarm-test", "prewarm", stop)
    assert client
    market_cache.prepare_workspace(host, "jobs/prewarm-test", stop, client=client)
    market_cache.stage_objects(host, "jobs/prewarm-test", [obj], stop, client=client)
    market_cache.end_use(host, "jobs/prewarm-test")
    assert steps == ["lease", "workspace", "upload", "cache-put", "end"]
