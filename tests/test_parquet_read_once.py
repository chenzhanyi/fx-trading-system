"""讀者與「寫暫存檔再 os.replace」的寫者並發：讀到的永遠是某一版完整檔。

12-08/09 影子 fxcm-eur-cz1 報過一次 ``OSError: Unexpected end of stream: Page was smaller (222)
than expected (229)``。寫者全是原子替換；根因在讀者：``pd.read_parquet(路徑)`` 讓 pyarrow 按路徑
打開同一檔不止一次（footer 一次、資料頁一次），寫者換檔落在其間就把舊 footer 套到新檔上。
修正＝從同一個已打開的 handle 讀（LiveStore._read_part、read_parquet_once、MasterStore._read_file）。

對照臂（按路徑讀）必須在同樣的並發下報錯，證明這個測試真照得出那個病；全在 tmp_path。
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pandas as pd

from fx.bridge.livestore import LiveStore, read_parquet_once
from fx.master.store import MasterStore

SRC = Path(__file__).resolve().parents[1] / "src"

WRITER = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    import numpy as np, pandas as pd
    from fx.bridge.livestore import atomic_write_parquet
    from fx.master.store import normalize
    path, stop = Path(sys.argv[2]), Path(sys.argv[3])
    i = 0
    while not stop.exists():
        n = 100 + i % 50
        t = pd.date_range("2026-12-09", periods=n, freq="min", tz="UTC")
        frame = normalize(pd.DataFrame({"time": t, "kind": "bar", "source": [f"s{k}" for k in range(n)],
                                        "bid_close": np.random.rand(n)}))
        atomic_write_parquet(frame, path)
        i += 1
        if i == 1:
            Path(str(path) + ".ready").write_text("1")
""")


def _race(tmp_path: Path, read, *, seconds: float, stop_on_error=False):
    path = tmp_path / "2026-12-09.parquet"
    stop = tmp_path / "stop"
    proc = subprocess.Popen([sys.executable, "-c", WRITER, str(SRC), str(path), str(stop)])
    errors, reads = [], 0
    try:
        deadline = time.time() + 30
        while not Path(str(path) + ".ready").exists():
            assert proc.poll() is None and time.time() < deadline, "寫者沒起來"
            time.sleep(0.01)
        end = time.time() + seconds
        while time.time() < end:
            try:
                frame = read(path)
                assert len(frame) >= 1
            except OSError as exc:  # pyarrow 的截斷錯誤是 OSError
                errors.append(f"{type(exc).__name__}: {exc}")
                if stop_on_error:
                    break
            reads += 1
    finally:
        stop.write_text("1")
        proc.wait(timeout=30)
    return reads, errors


def test_path_read_races_with_atomic_replace(tmp_path):
    """對照臂：按路徑讀在並發換檔下會讀到「舊 footer＋新資料」。照不出就說明本測試沒有判別力。"""
    flt = [("time", ">=", pd.Timestamp("2026-12-09 00:10", tz="UTC"))]
    reads, errors = _race(tmp_path, lambda p: pd.read_parquet(p, filters=flt), seconds=20, stop_on_error=True)
    assert errors, f"{reads} 次按路徑讀都沒撞上換檔；本測試失去判別力"
    assert "Unexpected end of stream" in errors[0] or "Page" in errors[0] or "parquet" in errors[0].lower()


def test_single_handle_readers_never_see_torn_files(tmp_path):
    flt = [("time", ">=", pd.Timestamp("2026-12-09 00:10", tz="UTC"))]
    live = LiveStore(tmp_path)
    master = MasterStore(tmp_path)
    readers = [
        lambda p: read_parquet_once(p, filters=flt),
        lambda p: live._read_part(p, pd.Timestamp("2026-12-09 00:10", tz="UTC"), None, flt),
        lambda p: master._read_file(p),
    ]
    i = 0

    def read(p):
        nonlocal i
        i += 1
        return readers[i % len(readers)](p)

    reads, errors = _race(tmp_path, read, seconds=4)
    assert reads > 100
    assert errors == []
