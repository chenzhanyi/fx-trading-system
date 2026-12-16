"""派生週期緩存：data/derived/<TF>/<SYMBOL>/<年>.parquet，可由 M1 完全重建。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import store
from .cot_live import _exclusive_file_lock
from .resample import TIMEFRAMES, resample


def build(data_dir: Path, symbol: str, timeframes=TIMEFRAMES, log=print, since_year: int | None = None) -> dict:
    """由全部 M1 重算派生週期。完整重建在新年檔發布後清理舊檔，增量只覆寫指定年份起的年檔。"""
    root = Path(data_dir) / "derived"
    # 完整重建和增量可能分屬兩個進程；清理時不可碰到另一個寫者的暫存檔或剛發布的年份。
    with _exclusive_file_lock(root / f".{symbol}.build.lock"):
        m1 = store.read_m1(data_dir, symbol)
        if m1.empty:
            raise RuntimeError(f"{symbol} 沒有 M1 數據，先導入")
        out = {}
        for tf in timeframes:
            bars = resample(m1, tf)
            directory = root / tf / symbol
            if since_year is None and directory.is_symlink():
                raise OSError(f"不能清理符號連結目錄 {directory}")
            directory.mkdir(parents=True, exist_ok=True)
            obsolete = set(directory.iterdir()) if since_year is None else set()
            for year, part in bars.groupby(bars["open_time"].dt.year):
                if since_year is not None and int(year) < since_year:
                    continue
                target = directory / f"{year}.parquet"
                tmp = directory / f".{year}.parquet.tmp-{os.getpid()}"
                try:
                    part.reset_index(drop=True).to_parquet(tmp, index=False)
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
                obsolete.discard(target)
            for path in obsolete:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            out[tf] = len(bars)
            log(f"{symbol} {tf}: {len(bars)} 根")
    return out
