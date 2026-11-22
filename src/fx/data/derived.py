"""派生週期緩存：data/derived/<TF>/<SYMBOL>/<年>.parquet，可由 M1 完全重建。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import store
from .resample import TIMEFRAMES, resample


def build(data_dir: Path, symbol: str, timeframes=TIMEFRAMES, log=print, since_year: int | None = None) -> dict:
    """由全部 M1 重算派生週期。

    since_year=None：整體重建（刪掉舊文件）。給 since_year：只覆寫該年起的年檔，
    每個檔案寫到暫存檔再原子替換，讀者看到的不是舊檔就是新檔（控制台計劃 P0-3，
    一鍵拉取時正在運行的頁面與篩選不會撞上「目錄被刪掉」的空窗）。
    """
    m1 = store.read_m1(data_dir, symbol)
    if m1.empty:
        raise RuntimeError(f"{symbol} 沒有 M1 數據，先導入")
    out = {}
    for tf in timeframes:
        bars = resample(m1, tf)
        d = Path(data_dir) / "derived" / tf / symbol
        if since_year is None:
            if d.exists():
                shutil.rmtree(d)        # 整體重建，不留舊文件
            d.mkdir(parents=True)
        else:
            d.mkdir(parents=True, exist_ok=True)
        for year, part in bars.groupby(bars["open_time"].dt.year):
            if since_year is not None and int(year) < since_year:
                continue
            target = d / f"{year}.parquet"
            tmp = d / f".{year}.parquet.tmp-{os.getpid()}"
            part.reset_index(drop=True).to_parquet(tmp, index=False)
            os.replace(tmp, target)
        out[tf] = len(bars)
        log(f"{symbol} {tf}: {len(bars)} 根")
    return out
