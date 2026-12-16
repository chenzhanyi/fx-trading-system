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

from conftest import make_m1
from fx.data import derived, store
from fx.data.resample import resample


def test_full_rebuild_keeps_old_years_until_replacements_are_complete(tmp_path):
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

def partial_write(frame, path, **kwargs):
    with Path(path).open("wb") as stream:
        stream.write(b"PAR1")
        stream.flush()
        os.fsync(stream.fileno())
    os.kill(os.getpid(), signal.SIGKILL)

pd.DataFrame.to_parquet = partial_write
derived.build(Path(sys.argv[1]), "EURUSD", ("H1",))
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-c", worker, str(tmp_path)], cwd=tmp_path,
                            env=env, timeout=60, capture_output=True)
    assert result.returncode == -signal.SIGKILL, result.stderr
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
