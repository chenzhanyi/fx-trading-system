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
    if any("-" in p.stem for p in store.m1_files(data_dir, symbol)):
        # 有增量時由讀取端合成。只驗證各週期概況，
        # 不得汙染歷史快取或使同一增量在兩處持久化。
        return {tf: sum(len(read_year(data_dir, symbol, tf, y, ["open_time"]))
                        for y in available_years(data_dir, symbol, tf)) for tf in timeframes}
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


def affected_files(data_dir, symbol, tf, year):
    """H4、日線在下一個 UTC 年的第一天仍可能屬於上一個交易日。"""
    years = [year, year + 1] if tf in ("H4", "D1") else [year]
    return [p for p in store.m1_files(data_dir, symbol, years)
            if "-" in p.stem and (int(p.stem[:4]) == year or p.stem.endswith("-01"))]


def available_years(data_dir, symbol, tf):
    directory = Path(data_dir) / "derived" / tf / symbol
    years = {int(p.stem) for p in directory.glob("[0-9][0-9][0-9][0-9].parquet")}
    years.update(int(p.stem[:4]) for p in store.m1_files(data_dir, symbol) if "-" in p.stem)
    return sorted(years)


def read_year(data_dir, symbol, tf, year, columns=None):
    """從合併後的 M1 建立受影響的週期，不在原年度快取上寫入。"""
    import pandas as pd
    from .resample import bucket_bounds

    base = Path(data_dir) / "derived" / tf / symbol / f"{year}.parquet"
    if not affected_files(data_dir, symbol, tf, year):
        return pd.read_parquet(base, columns=columns)
    metadata = columns is not None and set(columns) <= {"open_time", "source"}
    cols = ["time", "source"] if metadata else None
    m1 = store.read_m1(data_dir, symbol, [year], columns=cols)
    if tf in ("H4", "D1"):
        # 讀到下一年第一日即可，禁止把後續資料帶入本年。
        stop = pd.Timestamp(year=year + 1, month=1, day=2, tz="UTC")
        next_files = [p for p in store.m1_files(data_dir, symbol, [year + 1])
                      if "-" not in p.stem or p.stem.endswith("-01")]
        if next_files:
            extra = store.merge_parts(next_files, cols, filters=[("time", "<", stop)])
            if not extra.empty:
                m1 = extra if m1.empty else pd.concat([m1, extra], ignore_index=True).sort_values("time", kind="stable")
    if metadata:
        opened = bucket_bounds(m1.time, tf)[0]
        if columns == ["open_time"]:
            result = pd.DataFrame({"open_time": opened.unique()})
        else:
            group = m1.source.groupby(opened)
            first = group.first()
            result = first.where(group.nunique() == 1, "mixed").rename_axis("open_time").reset_index()
    else:
        result = resample(m1, tf)
    result = result[result.open_time.dt.year == year].reset_index(drop=True)
    return result if columns is None else result[columns]
