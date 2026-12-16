"""讀取離線包匯入憑證，只在記憶體核對原始年度檔和舊 UTC 週期。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import pandas as pd

from fx.data import archive, config, store
from fx.data.history_catalog import PACKS, YEARS
from fx.data.resample import AGG


def digest(frame: pd.DataFrame) -> str:
    h = hashlib.sha256(pd.DatetimeIndex(frame.time_utc).as_unit("ns").asi8.tobytes())
    for key in [*store.PRICE_COLS, "volume"]:
        h.update(frame[key].to_numpy(dtype="float64").tobytes())
    return h.hexdigest()


def restore(m1: pd.DataFrame, spans: pd.DataFrame) -> pd.DataFrame:
    """零成交填平行只供還原舊格式，不可寫入研究庫或當成新報價。"""
    quotes = m1.rename(columns={"time": "time_utc"})[archive.RAW_COLS]
    spans = spans.reset_index(drop=True)
    padding = spans.loc[spans.index.repeat(spans["repeat"])].copy()
    padding["time_utc"] += pd.to_timedelta(padding.groupby(level=0).cumcount(), unit="min")
    return pd.concat([quotes, padding[archive.RAW_COLS]], ignore_index=True).sort_values("time_utc")


def verify(data: Path, full: bool) -> tuple[int, int]:
    root = data / "history_provenance"
    manifest = json.loads((root / "fxcm.json").read_text())
    expected = {f"{s}/{y}.parquet" for symbols in PACKS.values() for s in symbols for y in YEARS}
    if set(manifest["raw"]) != expected or len(manifest["cache"]) != sum(p["cache"] for p in manifest["packs"].values()):
        raise ValueError("離線憑證缺少品種、年份或舊快取")
    padding = root / "padding.parquet"
    if hashlib.sha256(padding.read_bytes()).hexdigest() != manifest["padding_sha256"]:
        raise ValueError("填平還原資訊有變")
    spans = pd.read_parquet(padding)
    checked = set()
    for path, record in manifest["raw"].items():
        symbol, year = path.split("/")
        year = int(year[:4])
        # 憑證只對原包核驗。後續缺口回補另存增量，絕不混入原始憑證。
        m1 = pd.read_parquet(store.m1_dir(data, symbol) / f"{year}.parquet")
        pad = spans[(spans.symbol == symbol) & (spans.year == year)]
        raw = restore(m1, pad)
        if not m1.source.eq("archive").all() or digest(raw) != record["digest"]:
            raise ValueError(f"{path} 與原始報價或填平資訊不一致")
        if full:
            for tf in ("5m", "15m", "1h", "4h", "1d"):
                name = f"{symbol}/resampled/{tf}/{year}.parquet"
                if name in manifest["cache"]:
                    # 這裡重現舊包的 UTC 分桶。現行 H4 和 D1 則按紐約收盤。
                    bucket = {"5m": "5min", "15m": "15min", "1d": "1D"}.get(tf, tf)
                    frame = raw.resample(bucket, on="time_utc").agg(AGG).reset_index()
                    if digest(frame) != manifest["cache"][name]["digest"]:
                        raise ValueError(f"{name} 與舊合成檔不一致")
                    checked.add(name)
    if full and checked != set(manifest["cache"]):
        raise ValueError("舊合成檔未全部核對")
    return len(manifest["raw"]), len(checked)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="同時重建並核對原包中的 UTC 週期快取")
    years, caches = verify(config.data_dir(), parser.parse_args().full)
    print(f"與匯入憑證相符，已核對 {years} 份年度檔和 {caches} 份舊週期快取。")
