"""派生週期緩存：data/derived/<TF>/<SYMBOL>/<年>.parquet，可由 M1 完全重建。"""
from __future__ import annotations

import operator
import uuid
from pathlib import Path

import pandas as pd

from .._atomic import exclusive_file_lock as _exclusive_file_lock
from ..bridge.livestore import read_parquet_once
from . import derived_snapshot as snapshots, store
from .derived_snapshot import read_snapshot
from .resample import TIMEFRAMES, bucket_bounds, resample


def build(data_dir: Path, symbol: str, timeframes=TIMEFRAMES, log=print, since_year: int | None = None) -> dict:
    """由全部 M1 重算，將指定週期及年度在同一次發布中交給讀者。"""
    if not symbol or symbol in (".", "..") or "/" in symbol or "\\" in symbol:
        raise ValueError("品種必須是單一目錄名稱")
    if since_year is not None:
        since_year = operator.index(since_year)
    root = Path(data_dir) / "derived"
    timeframes = tuple(dict.fromkeys(timeframes))
    # 純增量庫的 build 只核對讀時合成的根數，不建立歷史快取。
    if any("-" in p.stem for p in store.m1_files(data_dir, symbol)) and not snapshots.current(root, symbol).staged:
        return year_counts(data_dir, symbol, timeframes)
    with _exclusive_file_lock(root / f".{symbol}.build.lock"):
        previous = snapshots.current(root, symbol)
        if previous.staged:
            snapshots.finish_publication(previous, recovering=True)
        stage = previous.control / "staged"
        snapshots.clear_stage(stage)
        # 與年度匯入共鎖，避免匯入跨年時讀到一半。只讀鎖內列出的年度底檔，
        # 之後才到的增量仍然只由 read_year 合成。
        annual_dir = store.m1_dir(data_dir, symbol)
        lock_file = annual_dir / ".writer.lock"
        annual_lock = snapshots.share_existing(lock_file) if lock_file.is_file() else store.annual_writer_lock(annual_dir)
        with annual_lock:
            sources = store.m1_files(data_dir, symbol)
            has_delta = any("-" in p.stem for p in sources)
            if not has_delta:
                if not sources:
                    raise RuntimeError(f"{symbol} 沒有 M1 數據，先導入")
                m1 = pd.concat([read_parquet_once(p) for p in sources], ignore_index=True)
                if m1.empty:
                    raise RuntimeError(f"{symbol} 沒有 M1 數據，先導入")
        if has_delta:
            return year_counts(data_dir, symbol, timeframes)
        if not timeframes:
            return {}
        snapshot = snapshots.Publication(root, symbol, uuid.uuid4().hex, {tf: {} for tf in timeframes}, since_year)
        stage.mkdir(parents=True)
        (stage / snapshots.STAGE_MARKER).touch()
        out = {}
        for tf in timeframes:
            bars = resample(m1, tf)
            directory = root / tf / symbol
            if since_year is None and directory.is_symlink():
                raise OSError(f"不能清理符號連結目錄 {directory}")
            staged = snapshot.directory(tf)
            staged.mkdir(parents=True)
            for year, part in bars.groupby(bars["open_time"].dt.year):
                if since_year is not None and int(year) < since_year:
                    continue
                part.reset_index(drop=True).to_parquet(staged / f"{year}.parquet", index=False)
            if since_year is not None:
                for old in directory.glob(snapshots.YEAR_FILES):
                    if not (staged / old.name).exists():
                        snapshots.link_or_copy(old, staged / old.name)
            snapshot.staged[tf].update({p.name: snapshots.file_record(p) for p in staged.glob(snapshots.YEAR_FILES)})
            out[tf] = len(bars)
        snapshot.save()
        snapshots.finish_publication(snapshot)
        snapshots.clear_stage(stage)
    for tf, count in out.items():
        log(f"{symbol} {tf}: {count} 根")
    return out


def affected_files(data_dir, symbol, tf, year):
    """H4、日線在下一個 UTC 年的第一天仍可能屬於上一個交易日。"""
    years = [year, year + 1] if tf in ("H4", "D1") else [year]
    return [p for p in store.m1_files(data_dir, symbol, years)
            if "-" in p.stem and (int(p.stem[:4]) == year or p.stem.endswith("-01"))]


def available_years(data_dir, symbol, tf, *, directory=None):
    if directory is None:
        return read_snapshot(data_dir, symbol,
                             lambda s: available_years(data_dir, symbol, tf, directory=s.directory(tf)))
    years = {int(p.stem) for p in directory.glob(snapshots.YEAR_FILES)}
    years.update(int(p.stem[:4]) for p in store.m1_files(data_dir, symbol) if "-" in p.stem)
    return sorted(years)


def year_counts(data_dir, symbol, timeframes=TIMEFRAMES):
    timeframes = tuple(timeframes)

    def count(snapshot):
        out = {}
        for tf in timeframes:
            directory = snapshot.directory(tf)
            years = available_years(data_dir, symbol, tf, directory=directory)
            out[tf] = sum(len(read_year(data_dir, symbol, tf, year, ["open_time"], directory=directory))
                          for year in years)
        return out
    return read_snapshot(data_dir, symbol, count)


def read_year(data_dir, symbol, tf, year, columns=None, *, directory=None):
    """從合併後的 M1 建立受影響的週期，不在原年度快取上寫入。"""
    if directory is None:
        return read_snapshot(data_dir, symbol, lambda s: read_year(data_dir, symbol, tf, year, columns,
                                                                   directory=s.directory(tf)))
    base = directory / f"{year}.parquet"
    if not affected_files(data_dir, symbol, tf, year):
        return read_parquet_once(base, columns=columns)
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
