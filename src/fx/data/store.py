"""M1 統一存儲：data/m1/<SYMBOL>/<年>.parquet。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd

from .._atomic import exclusive_file_lock, replacement_path
from ..bridge.livestore import read_parquet_once

PRICE_COLS = [f"{side}_{f}" for side in ("bid", "ask") for f in ("open", "high", "low", "close")]
M1_COLS = ["time", *PRICE_COLS, "volume", "source"]


def normalize(df: pd.DataFrame) -> pd.DataFrame:
    """整理成統一欄位與型別：time 為 UTC、價格與 volume 為 float64。"""
    out = df[M1_COLS].copy()
    out["time"] = pd.to_datetime(out["time"], utc=True).dt.as_unit("ns")
    for c in [*PRICE_COLS, "volume"]:
        out[c] = out[c].astype("float64")
    out["source"] = out["source"].astype(str)
    return out.reset_index(drop=True)


def m1_dir(data_dir: Path, symbol: str) -> Path:
    return Path(data_dir) / "m1" / symbol


def annual_writer_lock(directory: Path):
    return exclusive_file_lock(directory / ".writer.lock")


def delta_dir(data_dir: Path, symbol: str) -> Path:
    return Path(data_dir) / "history_updates" / "m1" / symbol


def m1_files(data_dir: Path, symbol: str, years=None) -> list[Path]:
    """年度底檔與每月增量。只讀取明確選中的 UTC 年份。"""
    wanted = None if years is None else set(years)
    files = list(m1_dir(data_dir, symbol).glob("[0-9][0-9][0-9][0-9].parquet"))
    files.extend(delta_dir(data_dir, symbol).glob("[0-9][0-9][0-9][0-9]-[01][0-9].parquet"))
    return sorted((p for p in files if wanted is None or int(p.stem[:4]) in wanted),
                  key=lambda p: p.stem)


def merge_parts(files, columns=None, *, filters=None) -> pd.DataFrame:
    """底檔優先，保留底檔內原有的異常供品質檢查。"""
    cols = None if columns is None else list(dict.fromkeys(["time", *columns]))
    parts = [read_parquet_once(p, columns=cols, filters=filters) for p in files]
    if not parts:
        return pd.DataFrame(columns=columns or M1_COLS)
    if len(parts) == 1:
        result = parts[0]
    else:
        base, extra = parts[0], pd.concat(parts[1:], ignore_index=True)
        extra = extra[~extra.time.isin(base.time)].drop_duplicates("time")
        if base.empty:
            result = extra
        elif extra.empty:
            result = base
        else:
            result = pd.concat([base, extra], ignore_index=True)
        if not result.time.is_monotonic_increasing:
            result = result.sort_values("time", kind="stable").reset_index(drop=True)
    return result if columns is None else result[columns]


def read_m1(data_dir: Path, symbol: str, years=None, *, columns=None) -> pd.DataFrame:
    grouped = {}
    for p in m1_files(data_dir, symbol, years):
        grouped.setdefault(p.stem[:4], []).append(p)
    if not grouped:
        return pd.DataFrame(columns=columns or M1_COLS)
    return pd.concat([merge_parts(files, columns) for files in grouped.values()], ignore_index=True)


def years_available(data_dir: Path, symbol: str) -> list[int]:
    return sorted({int(f.stem[:4]) for f in m1_files(data_dir, symbol)})


def append_missing(data_dir: Path, symbol: str, frame: pd.DataFrame) -> int:
    """只插入先前不存在的整根 M1。每月小檔原子發佈，重放和跨來源重試都不改舊值。"""
    if frame.empty:
        return 0
    frame = normalize(frame)
    if frame.time.isna().any() or not frame.time.eq(frame.time.dt.floor("min")).all():
        raise ValueError("增量時間未對齊分鐘")
    directory = delta_dir(data_dir, symbol)
    if any(p.is_symlink() for p in (directory, directory.parent, directory.parent.parent)):
        raise ValueError("增量目錄不可使用符號連結")
    inserted = 0
    with exclusive_file_lock(directory / ".writer.lock"):
        for month, part in frame.groupby(frame.time.dt.strftime("%Y-%m")):
            target = directory / f"{month}.parquet"
            base = m1_dir(data_dir, symbol) / f"{month[:4]}.parquet"
            if base.is_file():
                part = part[~part.time.isin(read_parquet_once(base, columns=["time"]).time)]
            if target.is_symlink():
                raise ValueError("增量檔不可使用符號連結")
            old = pd.read_parquet(target) if target.exists() else None
            if old is not None:
                part = part[~part.time.isin(old.time)]
            part = part.drop_duplicates("time")
            if part.empty:
                continue
            inserted += len(part)
            combined = pd.concat([old, part], ignore_index=True) if old is not None else part
            tmp = target.with_suffix(f".tmp-{os.getpid()}")
            try:
                combined.sort_values("time").to_parquet(tmp, index=False, compression="zstd")
                with tmp.open("rb") as stream:
                    os.fsync(stream.fileno())
                tmp.replace(target)
            finally:
                tmp.unlink(missing_ok=True)
    return inserted


def merge_write(data_dir: Path, symbol: str, df: pd.DataFrame) -> dict[int, int]:
    """按 UTC 年份併入已有文件；同一時間戳以新數據為準。返回各年寫入後的行數。"""
    df = normalize(df)
    d = m1_dir(data_dir, symbol)
    out = {}
    with annual_writer_lock(d):
        for year, part in df.groupby(df["time"].dt.year):
            f = d / f"{year}.parquet"
            if f.exists():
                part = pd.concat([pd.read_parquet(f), part], ignore_index=True)
            part = (part.drop_duplicates("time", keep="last")
                        .sort_values("time").reset_index(drop=True))
            with replacement_path(f) as tmp:
                part.to_parquet(tmp, index=False)
            out[int(year)] = len(part)
    return out


def stats_path(data_dir: Path, symbol: str) -> Path:
    return m1_dir(data_dir, symbol) / "import_stats.json"


def load_stats(data_dir: Path, symbol: str) -> dict:
    p = stats_path(data_dir, symbol)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_stats(data_dir: Path, symbol: str, stats: dict) -> None:
    p = stats_path(data_dir, symbol)
    p.parent.mkdir(parents=True, exist_ok=True)
    with replacement_path(p) as tmp:
        tmp.write_text(json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
