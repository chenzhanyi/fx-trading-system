import io
import zipfile

import pandas as pd
import pytest

from fx.data import archive, store


def _raw():
    t = pd.date_range("2023-06-02 20:57", periods=6, freq="1min", tz="UTC")
    df = pd.DataFrame({
        "time_utc": t,
        "bid_open":  [1.1, 1.2, 1.3, 1.3, 1.3, 1.3],
        "bid_high":  [1.2, 1.3, 1.4, 1.3, 1.3, 1.35],
        "bid_low":   [1.0, 1.1, 1.2, 1.3, 1.3, 1.25],
        "bid_close": [1.2, 1.3, 1.3, 1.3, 1.3, 1.3],
        "volume":    [3.5, 2.0, 1.0, 0.0, 0.0, 0.0],
    })
    for f in ("open", "high", "low", "close"):
        df[f"ask_{f}"] = df[f"bid_{f}"] + 0.0002
    return df[archive.RAW_COLS]


def test_filler_rows_dropped_and_counted():
    df, st = archive.clean(_raw())
    # 第 4、5 行是填平（volume=0 且高低相等）；第 6 行 volume=0 但有波動，保留並計數
    assert st["filler_dropped"] == 2
    assert st["zero_volume_kept"] == 1
    assert st["rows"] == 4
    assert list(df["time"].dt.strftime("%H:%M")) == ["20:57", "20:58", "20:59", "21:02"]
    assert (df["source"] == "archive").all()
    assert list(df.columns) == store.M1_COLS


def test_flat_but_traded_row_kept():
    raw = _raw()
    raw.loc[0, ["bid_high", "bid_low", "ask_high", "ask_low"]] = [1.1, 1.1, 1.1002, 1.1002]
    df, st = archive.clean(raw)
    assert st["filler_dropped"] == 2          # volume>0 的平行不算填平
    assert df["time"].iloc[0] == raw["time_utc"].iloc[0]


def test_raw_duplicates_counted_and_removed():
    raw = pd.concat([_raw(), _raw().iloc[[1]]], ignore_index=True)
    df, st = archive.clean(raw)
    assert st["raw_duplicates"] == 1
    assert st["raw_non_increasing"] == 1
    assert df["time"].is_unique and df["time"].is_monotonic_increasing


def test_missing_columns_raise():
    with pytest.raises(ValueError):
        archive.clean(_raw().drop(columns=["ask_close"]))


def test_import_from_zip_ignores_resampled(tmp_path):
    zpath = tmp_path / "PACK.zip"
    buf = io.BytesIO()
    _raw().to_parquet(buf, index=False)
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("EURUSD/2023.parquet", buf.getvalue())
        zf.writestr("EURUSD/resampled/15m/2023.parquet", b"not parquet")
    spec = {"archive": {"zip": "PACK.zip", "dir": "EURUSD"}}
    data = tmp_path / "data"
    stats = archive.import_symbol("EURUSD", spec, tmp_path, data, log=lambda *_: None)
    assert stats["2023"]["archive"]["filler_dropped"] == 2
    assert len(pd.read_parquet(data / "m1" / "EURUSD" / "2023.parquet")) == 4
    # 重跑不重複
    archive.import_symbol("EURUSD", spec, tmp_path, data, log=lambda *_: None)
    assert len(pd.read_parquet(data / "m1" / "EURUSD" / "2023.parquet")) == 4
