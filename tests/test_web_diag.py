"""進程內診斷：忙執行緒的 CPU 秒數與堆疊歸屬正確，閒執行緒不被算成忙。"""
import sys
import threading

import pytest

from fx.web import diag


def _spin(stop):
    x = 0
    while not stop.is_set():
        x += 1


def test_busy_thread_is_attributed():
    stop = threading.Event()
    busy = threading.Thread(target=_spin, args=(stop,), name="diag-busy", daemon=True)
    idle = threading.Thread(target=stop.wait, name="diag-idle", daemon=True)
    busy.start(); idle.start()
    try:
        out = diag.sample(seconds=1.5, interval=0.01)
    finally:
        stop.set(); busy.join(); idle.join()
    rows = {r["thread"]: r for r in out["threads"]}
    assert rows["diag-busy"]["active_share"] > 0.8
    assert rows["diag-idle"]["active_share"] < 0.2
    assert any("_spin" in s["stack"] for s in rows["diag-busy"]["top_stacks"])
    if sys.platform == "darwin":
        assert rows["diag-busy"]["cpu_s"] > 0.3
        assert (rows["diag-idle"]["cpu_s"] or 0) < 0.1
        assert out["process_cpu_s"] >= rows["diag-busy"]["cpu_s"]


def test_seconds_are_clamped():
    out = diag.sample(seconds=0, interval=0.5)
    assert 0.9 <= out["seconds"] < 3


@pytest.mark.skipif(sys.platform != "darwin", reason="Mach 只在 macOS")
def test_mach_cpu_covers_current_thread():
    cpu = diag._mach_thread_cpu()
    assert cpu and threading.get_native_id() in cpu
