"""從舊倉庫的歷史包 zip 直接讀 M1（不解壓、不在舊倉庫寫任何東西）。"""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from . import store

RAW_COLS = ["time_utc", *store.PRICE_COLS, "volume"]


def filler_mask(raw: pd.DataFrame) -> pd.Series:
    """休市填平行：volume=0 且買賣兩側高低相等。"""
    return ((raw["volume"] == 0)
            & (raw["bid_high"] == raw["bid_low"])
            & (raw["ask_high"] == raw["ask_low"]))


def clean(raw: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """原始年份表 → 統一格式。返回 (數據, 統計)。"""
    missing = [c for c in RAW_COLS if c not in raw.columns]
    if missing:
        raise ValueError(f"歷史包欄位不符，缺 {missing}，實際 {list(raw.columns)}")
    t = pd.to_datetime(raw["time_utc"], utc=True)
    fill = filler_mask(raw)
    stats = {
        "raw_rows": int(len(raw)),
        "filler_dropped": int(fill.sum()),
        "raw_duplicates": int(t.duplicated().sum()),
        "raw_non_increasing": int((t.diff() <= pd.Timedelta(0)).sum()),
        "zero_volume_kept": int(((raw["volume"] == 0) & ~fill).sum()),
    }
    kept = raw.loc[~fill.to_numpy()].copy()
    kept["time"] = t[~fill.to_numpy()]
    kept["source"] = "archive"
    kept = (store.normalize(kept).drop_duplicates("time", keep="last")
            .sort_values("time").reset_index(drop=True))
    stats["rows"] = int(len(kept))
    return kept, stats


def year_members(zf: zipfile.ZipFile, sym_dir: str) -> dict[int, str]:
    """zip 內 <目錄>/<年>.parquet；忽略 resampled/ 等子目錄。"""
    pat = re.compile(rf"^{re.escape(sym_dir)}/(\d{{4}})\.parquet$")
    out = {}
    for n in zf.namelist():
        m = pat.match(n)
        if m:
            out[int(m.group(1))] = n
    return out


def import_symbol(symbol: str, spec: dict, archive_root: Path, data_dir: Path,
                  years=None, log=print) -> dict:
    zpath = Path(archive_root) / spec["archive"]["zip"]
    if not zpath.exists():
        raise FileNotFoundError(f"找不到歷史包 {zpath}")
    # Verify the old stats can be read before publishing any bars.
    store.load_stats(data_dir, symbol)
    imported = {}
    with zipfile.ZipFile(zpath) as zf:      # 只讀
        members = year_members(zf, spec["archive"]["dir"])
        if not members:
            raise ValueError(f"{zpath.name} 內沒有 {spec['archive']['dir']}/<年>.parquet")
        for year in sorted(members):
            if years is not None and year not in years:
                continue
            raw = pq.read_table(io.BytesIO(zf.read(members[year]))).to_pandas()
            df, st = clean(raw)
            bad_year = (df["time"].dt.year != year).sum()
            if bad_year:
                st["rows_outside_year"] = int(bad_year)
            store.merge_write(data_dir, symbol, df)
            imported[str(year)] = st
            log(f"{symbol} {year}: 原始 {st['raw_rows']} 行，剔除填平 {st['filler_dropped']}，入庫 {st['rows']}")
    with store.annual_writer_lock(store.m1_dir(data_dir, symbol)):
        stats = store.load_stats(data_dir, symbol)
        for year, st in imported.items():
            stats.setdefault(year, {})["archive"] = st
        store.save_stats(data_dir, symbol, stats)
    return stats
