"""M1 統一存儲：data/m1/<SYMBOL>/<年>.parquet。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd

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


def read_m1(data_dir: Path, symbol: str, years=None) -> pd.DataFrame:
    d = m1_dir(data_dir, symbol)
    files = sorted(d.glob("[0-9][0-9][0-9][0-9].parquet"))
    if years is not None:
        files = [f for f in files if int(f.stem) in set(years)]
    if not files:
        return pd.DataFrame(columns=M1_COLS)
    return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)


def years_available(data_dir: Path, symbol: str) -> list[int]:
    return sorted(int(f.stem) for f in m1_dir(data_dir, symbol).glob("[0-9][0-9][0-9][0-9].parquet"))


def merge_write(data_dir: Path, symbol: str, df: pd.DataFrame) -> dict[int, int]:
    """按 UTC 年份併入已有文件；同一時間戳以新數據為準。返回各年寫入後的行數。"""
    df = normalize(df)
    d = m1_dir(data_dir, symbol)
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    for year, part in df.groupby(df["time"].dt.year):
        f = d / f"{year}.parquet"
        if f.exists():
            part = pd.concat([pd.read_parquet(f), part], ignore_index=True)
        part = (part.drop_duplicates("time", keep="last")
                    .sort_values("time").reset_index(drop=True))
        # 暫存檔名帶 pid：兩個寫者（oanda 同步與歸檔匯入）共用固定的 "<年>.tmp" 時，
        # 一方 rename 的可能是另一方寫到一半的檔。
        tmp = f.with_name(f".{f.name}.tmp-{os.getpid()}")
        try:
            part.to_parquet(tmp, index=False)
            tmp.replace(f)
        finally:
            tmp.unlink(missing_ok=True)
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
    p.write_text(json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
