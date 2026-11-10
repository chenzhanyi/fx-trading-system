"""派生週期緩存：data/derived/<TF>/<SYMBOL>/<年>.parquet，可由 M1 完全重建。"""
from __future__ import annotations

import shutil
from pathlib import Path

from . import store
from .resample import TIMEFRAMES, resample


def build(data_dir: Path, symbol: str, timeframes=TIMEFRAMES, log=print) -> dict:
    m1 = store.read_m1(data_dir, symbol)
    if m1.empty:
        raise RuntimeError(f"{symbol} 沒有 M1 數據，先導入")
    out = {}
    for tf in timeframes:
        bars = resample(m1, tf)
        d = Path(data_dir) / "derived" / tf / symbol
        if d.exists():
            shutil.rmtree(d)        # 整體重建，不留舊文件
        d.mkdir(parents=True)
        for year, part in bars.groupby(bars["open_time"].dt.year):
            part.reset_index(drop=True).to_parquet(d / f"{year}.parquet", index=False)
        out[tf] = len(bars)
        log(f"{symbol} {tf}: {len(bars)} 根")
    return out
