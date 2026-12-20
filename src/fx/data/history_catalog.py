"""歷史目錄與補缺。交易品種和即時訂閱仍只使用 symbols.yaml。"""
from __future__ import annotations

import io
import os
import tempfile
import zipfile
from pathlib import Path

import pandas as pd

from . import archive, store

YEARS = tuple(range(2015, 2024))
PACKS = {
    "EURGBP.zip": ("AUDUSD", "EURGBP", "EURJPY", "EURUSD", "GBPJPY"),
    "GBPUSD.zip": ("GBPUSD", "NZDUSD", "USDCAD", "USDCHF", "USDJPY", "XAUUSD"),
}
FX_PAIRS = tuple(s for group in PACKS.values() for s in group if s != "XAUUSD")


def catalog(data_dir: Path, active: dict) -> dict:
    """只列出已載入的存檔，不把新合約設為可交易。"""
    result = dict(active)
    installed = (Path(data_dir) / "history_provenance" / "fxcm.json").is_file()
    for sym in FX_PAIRS:
        if sym not in active and (installed or store.m1_dir(data_dir, sym).is_dir()):
            yen = sym.endswith("JPY")
            result[sym] = {"history_only": True, "digits": 3 if yen else 5,
                           "oanda_instrument": sym[:3] + "_" + sym[3:],
                           "pip_size": .01 if yen else .0001,
                           "session": {"week_open": "Sun 17:00", "week_close": "Fri 17:00",
                                       "daily_break": None}}
    return result


def _publish(stage: Path, target: Path) -> bool:
    """同檔案系統上原子新增。並發寫者若已發佈則跳過，絕不覆蓋。"""
    try:
        os.link(stage, target)
    except FileExistsError:
        return False
    return True


def import_missing(root: Path, data_dir: Path, *, symbols=None, years=None, log=print) -> int:
    """只新增兩包的整份缺年 M1。整包都在時不再需要原 ZIP。"""
    count = 0
    data_dir.mkdir(parents=True, exist_ok=True)
    selected = set(symbols or (s for group in PACKS.values() for s in group))
    requested = set(years or YEARS)
    if selected.difference(*PACKS.values()) or not requested.issubset(YEARS):
        raise ValueError("只支援兩包中的品種與 2015–2023 年度")
    for name, group in PACKS.items():
        for sym in group:
            if sym not in selected:
                continue
            directory = store.m1_dir(data_dir, sym)
            if directory.parent.is_symlink() or directory.is_symlink():
                raise ValueError(f"不能經符號連結匯入 {directory}")
            missing = [year for year in sorted(requested) if not (directory / f"{year}.parquet").exists()]
            if not missing:
                continue
            if not (root / name).is_file():
                raise FileNotFoundError(f"{sym} 缺少 {missing} 年度檔。請從備份還原這些年度檔或提供 {name}")
            with zipfile.ZipFile(root / name) as zf, tempfile.TemporaryDirectory(dir=data_dir) as tmp:
                members = archive.year_members(zf, sym)
                if not set(missing) <= members.keys() or len(zf.namelist()) != len(set(zf.namelist())):
                    raise ValueError(f"{name} 內 {sym} 年份缺失或項目重複")
                stats = {}
                for year in missing:
                    raw = pd.read_parquet(io.BytesIO(zf.read(members[year])))
                    frame, st = archive.clean(raw)
                    times = frame["time"]
                    if (frame.empty or st["raw_duplicates"] or not times.dt.year.eq(year).all()
                            or times.isna().any() or not times.eq(times.dt.floor("min")).all()):
                        raise ValueError(f"{sym} {year} 分鐘資料無效")
                    stage = Path(tmp) / f"{year}.parquet"
                    frame.to_parquet(stage, index=False, engine="pyarrow", compression="zstd",
                                     use_dictionary=[*store.PRICE_COLS, "source", "volume"],
                                     column_encoding={"time": "DELTA_BINARY_PACKED"})
                    pd.testing.assert_frame_equal(frame, pd.read_parquet(stage), check_exact=True)
                    stats[str(year)] = {"archive": st}
                with store.annual_writer_lock(directory):
                    added = sum(_publish(p, directory / p.name) for p in sorted(Path(tmp).glob("*.parquet")))
                    # 只有完整新匯入才新增統計，既有年份、統計和其他資料一律不重寫。
                    if added == len(YEARS):
                        store.save_stats(Path(tmp), sym, stats)
                        _publish(store.stats_path(Path(tmp), sym), store.stats_path(data_dir, sym))
                count += added
                log(f"{sym} 新增 {added} 份年度 M1")
    return count
