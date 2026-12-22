"""A full derived rebuild must keep every published year readable during a crash."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, current_thread

import pandas as pd
import pytest

from conftest import SYNTH_SEGMENTS, make_m1
from fx.data import derived, derived_snapshot, quality, store
from fx.data.resample import resample
from fx.web import api
from fx.web.console import DataInventory


def _worker(root, code, *args):
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-c", code, str(root), *args], cwd=root,
                            env=env, timeout=60, capture_output=True)
    assert result.returncode == -signal.SIGKILL, result.stderr


@pytest.mark.parametrize("kill_at", [1, 2])
def test_full_rebuild_keeps_old_years_until_replacements_are_complete(tmp_path, kill_at):
    times = pd.to_datetime(["2018-06-05T10:00Z", "2019-06-05T10:00Z", "2020-06-05T10:00Z"])
    raw = make_m1(times)
    store.merge_write(tmp_path, "EURUSD", raw)
    derived.build(tmp_path, "EURUSD", ("H1",))
    directory = tmp_path / "derived" / "H1" / "EURUSD"
    old = {path.name: path.read_bytes() for path in directory.glob("*.parquet")}
    assert len(old) == 3
    # The next full build should remove 2018 and publish changed 2019 and 2020.
    (store.m1_dir(tmp_path, "EURUSD") / "2018.parquet").unlink()
    store.merge_write(tmp_path, "EURUSD", raw.iloc[1:].assign(volume=99))
    worker = """
import os, signal, sys
from pathlib import Path
import pandas as pd
from fx.data import derived

write = pd.DataFrame.to_parquet
calls = 0
def partial_write(frame, path, **kwargs):
    global calls
    calls += 1
    if calls < int(sys.argv[2]):
        return write(frame, path, **kwargs)
    with Path(path).open("wb") as stream:
        stream.write(b"PAR1")
        stream.flush()
        os.fsync(stream.fileno())
    os.kill(os.getpid(), signal.SIGKILL)

pd.DataFrame.to_parquet = partial_write
derived.build(Path(sys.argv[1]), "EURUSD", ("H1",))
"""
    _worker(tmp_path, worker, str(kill_at))
    assert {p.name: p.read_bytes() for p in directory.glob("*.parquet")} == old

    derived.build(tmp_path, "EURUSD", ("H1",))
    assert sorted(p.name for p in directory.glob("*.parquet")) == ["2019.parquet", "2020.parquet"]
    expected = resample(store.read_m1(tmp_path, "EURUSD"), "H1")
    rebuilt = pd.concat([pd.read_parquet(p) for p in sorted(directory.glob("*.parquet"))], ignore_index=True)
    pd.testing.assert_frame_equal(rebuilt, expected.reset_index(drop=True))


def test_full_and_incremental_rebuilds_publish_in_the_order_they_read(tmp_path, monkeypatch):
    raw = make_m1(pd.to_datetime(["2020-06-05T10:00Z"]))
    store.merge_write(tmp_path, "EURUSD", raw)
    full_in_write, incremental_at_lock, release_full = Event(), Event(), Event()
    lock = derived._exclusive_file_lock
    to_parquet = pd.DataFrame.to_parquet

    @contextmanager
    def observe_lock(path):
        if current_thread().name.startswith("incremental"):
            incremental_at_lock.set()
        with lock(path):
            yield

    def pause_full(frame, path, **kwargs):
        if current_thread().name.startswith("full"):
            full_in_write.set()
            assert release_full.wait(15)
        return to_parquet(frame, path, **kwargs)

    monkeypatch.setattr(derived, "_exclusive_file_lock", observe_lock)
    monkeypatch.setattr(pd.DataFrame, "to_parquet", pause_full)
    with ThreadPoolExecutor(1, thread_name_prefix="full") as full_pool, \
            ThreadPoolExecutor(1, thread_name_prefix="incremental") as increment_pool:
        full = full_pool.submit(derived.build, tmp_path, "EURUSD", ("H1",))
        try:
            assert full_in_write.wait(15)
            store.merge_write(tmp_path, "EURUSD", raw.assign(volume=22))
            later = increment_pool.submit(derived.build, tmp_path, "EURUSD", ("H1",), since_year=2020)
            assert incremental_at_lock.wait(15)
        finally:
            release_full.set()
        assert full.result(timeout=15) == later.result(timeout=15) == {"H1": 1}
    frame = pd.read_parquet(tmp_path / "derived" / "H1" / "EURUSD" / "2020.parquet")
    assert frame["volume"].tolist() == [22]


def _legacy_then_new_inputs(root):
    """The old version is plain annual files from before any publication metadata existed."""
    old = store.normalize(make_m1([f"{year}-06-05T10:00Z" for year in (2018, 2019, 2020)],
                                  mids=[1] * 3, source="old"))
    store.merge_write(root, "EURUSD", old)
    for tf in ("H1", "H4"):
        directory = root / "derived" / tf / "EURUSD"
        directory.mkdir(parents=True)
        bars = resample(old, tf)
        for year, part in bars.groupby(bars.open_time.dt.year):
            part.reset_index(drop=True).to_parquet(directory / f"{year}.parquet", index=False)
    (store.m1_dir(root, "EURUSD") / "2018.parquet").unlink()
    new = store.normalize(make_m1([f"{year}-06-05T10:00Z" for year in (2019, 2020, 2021, 2022)],
                                  mids=[2] * 4, source="new"))
    store.merge_write(root, "EURUSD", new)
    return old, new


def _app(root):
    return api.App(root / "runs", root, SYNTH_SEGMENTS, {"EURUSD": {"digits": 5}}, {}, strategies_dir=root)


def _window(app, tf="H1"):
    query = {"symbol": "EURUSD", "tf": tf, "from": int(pd.Timestamp("2017-01-01", tz="UTC").timestamp()),
             "to": int(pd.Timestamp("2023-01-01", tz="UTC").timestamp())}
    status, out = api.bars(app, query)
    assert status == 200
    return out


def _assert_window(window, raw, tf="H1"):
    expected = resample(raw, tf)
    assert window["t"] == [int(t.timestamp()) for t in expected.open_time]
    assert window["data_start"] == window["t"][0]
    assert window["bo"] == expected.bid_open.round(6).tolist()


def test_build_reads_unlocked_readonly_annual_directory_without_writing_to_it(tmp_path):
    base = store.m1_dir(tmp_path, "EURUSD")
    base.mkdir(parents=True)
    raw = store.normalize(make_m1(["2020-06-05T10:00Z"]))
    raw.to_parquet(base / "2020.parquet", index=False)
    base.chmod(0o555)
    try:
        assert derived.build(tmp_path, "EURUSD", ("H1",)) == {"H1": 1}
        _assert_window(_window(_app(tmp_path)), raw)
        assert {p.name for p in base.iterdir()} == {"2020.parquet"}
    finally:
        base.chmod(0o755)


def test_first_annual_writer_during_unlocked_build_retries_all_years(tmp_path, monkeypatch):
    times = ["2019-06-05T10:00Z", "2020-06-05T10:00Z"]
    store.merge_write(tmp_path, "EURUSD", make_m1(times, mids=[1, 1]))
    lock = store.m1_dir(tmp_path, "EURUSD") / ".writer.lock"
    lock.unlink()
    updated = store.normalize(make_m1(times, mids=[2, 2]))
    original = derived.read_parquet_once

    def replace_after_first(*args, **kwargs):
        data = original(*args, **kwargs)
        if not lock.exists():
            store.merge_write(tmp_path, "EURUSD", updated)
        return data

    monkeypatch.setattr(derived, "read_parquet_once", replace_after_first)
    derived.build(tmp_path, "EURUSD", ("H1",))
    _assert_window(_window(_app(tmp_path)), updated)


@pytest.mark.parametrize("damage", ["manifest", "staged_file"])
def test_m1_chart_with_delta_does_not_require_healthy_derived_publication(tmp_path, monkeypatch, damage):
    _, raw = _legacy_then_new_inputs(tmp_path)
    def stop(*args):
        raise InterruptedError
    monkeypatch.setattr(derived_snapshot, "finish_publication", stop)
    with pytest.raises(InterruptedError):
        derived.build(tmp_path, "EURUSD", ("H1",))
    control = tmp_path / "derived" / ".EURUSD.snapshot"
    if damage == "manifest":
        (control / "current.json").write_text("{")
    else:
        (control / "staged" / "H1" / "EURUSD" / "2020.parquet").unlink()
    extra = make_m1(["2022-06-05T10:01Z"])
    store.append_missing(tmp_path, "EURUSD", extra)
    app = _app(tmp_path)
    window = _window(app, "M1")
    assert window["data_start"] == app.bars.data_start("M1", "EURUSD")
    assert window["t"] == [int(t.timestamp()) for t in [*raw.time, *extra.time]]
    with pytest.raises((ValueError, OSError)):
        app.bars.data_start("H1", "EURUSD")


def test_killed_while_syncing_plain_paths_keeps_whole_publication_and_recovers(tmp_path):
    old, new = _legacy_then_new_inputs(tmp_path)
    app, inventory = _app(tmp_path), DataInventory(tmp_path, {"EURUSD": {}}, {})
    _assert_window(_window(app), old)  # Warm the old reader caches.
    assert inventory.summary()["EURUSD"]["H1"]["sources"] == {"old": 3}
    notes = tmp_path / "derived" / "H1" / "EURUSD" / "local-notes"
    notes.mkdir()
    (notes / "keep.txt").write_text("local")
    worker = """
import os, signal, sys
from pathlib import Path
from fx.data import derived

root = Path(sys.argv[1])
replace = os.replace
def cut(source, target):
    replace(source, target)
    if Path(target).parent == root / "derived" / "H1" / "EURUSD":
        os.kill(os.getpid(), signal.SIGKILL)
os.replace = cut
derived.build(root, "EURUSD", ("H1", "H4"))
"""
    _worker(tmp_path, worker)
    assert (notes.parent / "2018.parquet").exists()  # The compatibility directory is still mid-sync.
    for tf in ("H1", "H4"):
        _assert_window(_window(app, tf), new, tf)
        assert inventory.summary()["EURUSD"][tf]["sources"] == {"new": 4}
    counts = quality.derived_summary(tmp_path, ["EURUSD"])["EURUSD"]
    assert counts["H1"] == counts["H4"] == 4

    # Even a different timeframe's incremental build completes the interrupted publication first.
    derived.build(tmp_path, "EURUSD", ("M15",), since_year=2022)
    for tf in ("H1", "H4"):
        directory = tmp_path / "derived" / tf / "EURUSD"
        frames = [pd.read_parquet(p) for p in sorted(directory.glob("*.parquet"))]
        pd.testing.assert_frame_equal(pd.concat(frames, ignore_index=True), resample(new, tf))
    assert (notes / "keep.txt").read_text() == "local"
    assert not (tmp_path / "derived" / ".EURUSD.snapshot" / "staged").exists()


@pytest.mark.parametrize("reader", ["bars", "inventory", "quality"])
def test_concurrent_publication_between_year_reads_retries_whole_request(tmp_path, monkeypatch, reader):
    _, new = _legacy_then_new_inputs(tmp_path)
    first, resume = Event(), Event()
    app, inventory = _app(tmp_path), DataInventory(tmp_path, {"EURUSD": {}}, {})
    if reader == "bars":
        owner, method = app.bars, "_load_year"
        def query():
            return _window(app)
    elif reader == "inventory":
        owner, method = inventory, "_file_summary"
        def query():
            return inventory.summary()["EURUSD"]
    else:
        owner, method = derived, "read_year"
        def query():
            return quality.derived_summary(tmp_path, ["EURUSD"])["EURUSD"]
    original = getattr(owner, method)

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        if reader == "inventory" and args[1] != "H1":
            return result
        if current_thread().name.startswith("reader") and not first.is_set():
            first.set()
            assert resume.wait(15)
        return result

    monkeypatch.setattr(owner, method, pause)
    with ThreadPoolExecutor(1, thread_name_prefix="reader") as pool:
        future = pool.submit(query)
        try:
            assert first.wait(15)
            derived.build(tmp_path, "EURUSD", ("H1", "H4"))
        finally:
            resume.set()
        result = future.result(timeout=15)
    if reader == "bars":
        _assert_window(result, new)
    elif reader == "inventory":
        assert result["H1"]["sources"] == result["H4"]["sources"] == {"new": 4}
        assert result["H1"]["years"] == [2019, 2020, 2021, 2022]
    else:
        assert result["H1"] == result["H4"] == 4


@pytest.mark.parametrize("damage", ["missing", "same_size"])
def test_recovery_checks_every_staged_year_before_changing_any_plain_files(tmp_path, monkeypatch, damage):
    _legacy_then_new_inputs(tmp_path)
    raw = {p: p.read_bytes() for p in (tmp_path / "derived").glob("*/*/*.parquet")}
    def stop(*args):
        raise InterruptedError
    with monkeypatch.context() as patch:
        patch.setattr(derived_snapshot, "finish_publication", stop)
        with pytest.raises(InterruptedError):
            derived.build(tmp_path, "EURUSD", ("H1", "H4"))
    target = tmp_path / "derived" / ".EURUSD.snapshot" / "staged" / "H4" / "EURUSD" / "2020.parquet"
    if damage == "missing":
        target.unlink()
    else:
        data = target.read_bytes()
        target.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(OSError, match="發布清單不符"):
        derived.build(tmp_path, "EURUSD", ("H1",))
    assert {p: p.read_bytes() for p in (tmp_path / "derived").glob("*/*/*.parquet")} == raw


def test_first_monthly_overlay_created_between_year_reads_retries_window(tmp_path, monkeypatch):
    base = make_m1(["2019-06-05T10:00Z", "2020-06-05T10:00Z"])
    extra = make_m1(["2019-06-05T11:00Z", "2020-06-05T11:00Z"])
    store.merge_write(tmp_path, "EURUSD", base)
    derived.build(tmp_path, "EURUSD", ("H1",))
    app = _app(tmp_path)
    first, resume = Event(), Event()
    load = app.bars._load_year

    def pause(*args, **kwargs):
        result = load(*args, **kwargs)
        if not first.is_set():
            first.set()
            assert resume.wait(15)
        return result

    monkeypatch.setattr(app.bars, "_load_year", pause)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(_window, app)
        try:
            assert first.wait(15)
            assert store.append_missing(tmp_path, "EURUSD", extra) == 2
        finally:
            resume.set()
        _assert_window(future.result(timeout=15), pd.concat([base, extra], ignore_index=True))


def test_active_overlay_reader_waits_for_both_months_of_same_write(tmp_path, monkeypatch):
    base = make_m1(["2019-06-05T10:00Z", "2020-06-05T10:00Z"])
    early = make_m1(["2019-06-05T11:00Z"])
    late = make_m1(["2019-06-05T12:00Z", "2020-06-05T12:00Z"])
    store.merge_write(tmp_path, "EURUSD", base)
    derived.build(tmp_path, "EURUSD", ("H1",))
    assert store.append_missing(tmp_path, "EURUSD", early) == 1
    app = _app(tmp_path)
    _assert_window(_window(app), pd.concat([base, early], ignore_index=True))
    first_month, reader_at_lock, release = Event(), Event(), Event()
    delta = store.delta_dir(tmp_path, "EURUSD")
    replace, share = os.replace, derived_snapshot.share_existing

    def pause(src, dst):
        replace(src, dst)
        if Path(dst) == delta / "2019-06.parquet":
            first_month.set()
            assert release.wait(15)

    @contextmanager
    def observe(path):
        if path == delta / ".writer.lock":
            reader_at_lock.set()
        with share(path) as held:
            yield held

    monkeypatch.setattr(os, "replace", pause)
    monkeypatch.setattr(derived_snapshot, "share_existing", observe)
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(store.append_missing, tmp_path, "EURUSD", late)
        try:
            assert first_month.wait(15)
            reader = pool.submit(_window, app)
            assert reader_at_lock.wait(15)
            assert not reader.done()
        finally:
            release.set()
        assert writer.result(timeout=15) == 2
        _assert_window(reader.result(timeout=15), pd.concat([base, early, late], ignore_index=True))


@pytest.mark.parametrize("entry", ["data", "bars", "inventory"])
def test_continuous_republication_returns_a_retryable_error_after_four_attempts(tmp_path, monkeypatch, entry):
    calls = []
    current = derived_snapshot.current
    def changing(root, symbol):
        from dataclasses import replace
        calls.append(None)
        return replace(current(root, symbol), generation=str(len(calls)))
    monkeypatch.setattr(derived_snapshot, "current", changing)
    if entry == "data":
        with pytest.raises(derived_snapshot.SnapshotBusy, match="持續更新"):
            derived.read_snapshot(tmp_path, "EURUSD", lambda view: view.generation)
    else:
        with pytest.raises(api.ApiError, match="持續更新") as error:
            if entry == "bars":
                _window(_app(tmp_path))
            else:
                DataInventory(tmp_path, {"EURUSD": {}}, {}).summary()
        assert error.value.status == 503
    assert len(calls) == 8


def test_interrupted_incremental_preserves_all_untouched_legacy_years(tmp_path, monkeypatch):
    old, new = _legacy_then_new_inputs(tmp_path)
    directory = tmp_path / "derived" / "H1" / "EURUSD"
    untouched = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in
                 (directory / "2018.parquet", directory / "2019.parquet")}
    def stop(*_args):
        raise InterruptedError
    with monkeypatch.context() as patch:
        patch.setattr(derived_snapshot, "finish_publication", stop)
        with pytest.raises(InterruptedError):
            derived.build(tmp_path, "EURUSD", ("H1",), since_year=2020)
    expected = pd.concat([old[old.time.dt.year < 2020], new[new.time.dt.year >= 2020]], ignore_index=True)
    _assert_window(_window(_app(tmp_path)), expected)
    derived.build(tmp_path, "EURUSD", ("M15",), since_year=2022)
    _assert_window(_window(_app(tmp_path)), expected)
    assert all((path.read_bytes(), path.stat().st_mtime_ns) == original for path, original in untouched.items())


def test_unknown_staging_contents_are_preserved(tmp_path):
    _legacy_then_new_inputs(tmp_path)
    stage = tmp_path / "derived" / ".EURUSD.snapshot" / "staged"
    stage.mkdir(parents=True)
    note = stage / "local-notes"
    note.write_text("keep")
    with pytest.raises(OSError, match="未識別"):
        derived.build(tmp_path, "EURUSD", ("H1",))
    assert note.read_text() == "keep"


def test_interrupted_stage_cleanup_can_resume_after_flat_files_are_published(tmp_path, monkeypatch):
    _, new = _legacy_then_new_inputs(tmp_path)
    def stop(directory):
        next(directory.rglob("*.parquet")).unlink()
        raise InterruptedError
    with monkeypatch.context() as patch:
        patch.setattr(derived_snapshot.shutil, "rmtree", stop)
        with pytest.raises(InterruptedError):
            derived.build(tmp_path, "EURUSD", ("H1", "H4"))
    _assert_window(_window(_app(tmp_path)), new)
    derived.build(tmp_path, "EURUSD", ("M5",))
    assert not (tmp_path / "derived" / ".EURUSD.snapshot" / "staged").exists()


def test_warm_readers_reuse_files_and_refresh_equal_size_equal_mtime_replacements(tmp_path, monkeypatch):
    times = ["2019-06-05T10:00Z", "2020-06-05T10:00Z"]
    old = make_m1(times, mids=[1, 1], source="old")
    new = make_m1(times, mids=[2, 2], source="new")
    store.merge_write(tmp_path, "EURUSD", old)
    derived.build(tmp_path, "EURUSD", ("H1",))
    directory = tmp_path / "derived" / "H1" / "EURUSD"
    originals = {p: p.stat() for p in directory.glob("*.parquet")}
    app, inventory = _app(tmp_path), DataInventory(tmp_path, {"EURUSD": {}}, {})
    _assert_window(_window(app), old)
    summary = inventory.summary()
    def unexpected_read(*_args, **_kwargs):
        pytest.fail("a warm year was reread")
    with monkeypatch.context() as patch:
        patch.setattr(pd, "read_parquet", unexpected_read)
        _assert_window(_window(app), old)
        assert inventory.summary() == summary
    store.merge_write(tmp_path, "EURUSD", new)
    derived.build(tmp_path, "EURUSD", ("H1",))
    for path, stamp in originals.items():
        assert path.stat().st_size == stamp.st_size
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    _assert_window(_window(app), new)
    assert inventory.summary()["EURUSD"]["H1"]["sources"] == {"new": 2}
