import zipfile

import pandas as pd
import pytest

from fx.data import history_catalog as catalog, store


def test_only_whole_missing_files_are_added(tmp_path, monkeypatch):
    target = tmp_path / "data"
    directory = store.m1_dir(target, "USDJPY")
    directory.mkdir(parents=True)
    existing = directory / "2015.parquet"
    existing.write_bytes(b"existing")
    stats = directory / "import_stats.json"
    stats.write_bytes(b"stats")
    monkeypatch.setattr(catalog, "PACKS", {"a.zip": ["USDJPY"]})
    monkeypatch.setattr(catalog, "YEARS", (2015, 2016))
    raw = pd.DataFrame({"time_utc": [pd.Timestamp("2016-02-02", tz="UTC")],
                        **{name: [1.2] for name in store.PRICE_COLS}, "volume": [3.]})
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as z:
        z.writestr("USDJPY/2015.parquet", b"must not open")
        z.writestr("USDJPY/2016.parquet", raw.to_parquet(index=False))
    assert catalog.import_missing(tmp_path, target) == 1
    assert catalog.import_missing(tmp_path / "no_source", target) == 0
    assert stats.read_bytes() == b"stats" and existing.read_bytes() == b"existing"
    assert not catalog._publish(directory / "2016.parquet", existing)
    assert existing.read_bytes() == b"existing"
    assert store.read_m1(target, "USDJPY", [2016]).source.tolist() == ["archive"]
    active = {"EURUSD": {}}
    result = catalog.catalog(target, active)
    assert result["USDJPY"]["history_only"] and result["USDJPY"]["pip_size"] == .01
    assert active == {"EURUSD": {}}
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as z:
        z.writestr("USDJPY/2015.parquet", raw.to_parquet(index=False))
        z.writestr("USDJPY/2016.parquet", raw.to_parquet(index=False))
    with pytest.raises(ValueError):
        catalog.import_missing(tmp_path, tmp_path / "empty")
    assert not list((tmp_path / "empty").rglob("*.parquet"))


def test_catalog_is_limited_to_history_and_explicit_rebuild(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx import cli

    monkeypatch.setattr(cli.config, "data_dir", lambda: tmp_path)
    active = {"EURUSD": {}, "XAUUSD": {}}
    monkeypatch.setattr(cli.config, "symbols", lambda: active)
    store.m1_dir(tmp_path, "USDCHF").mkdir(parents=True)
    for cmd in ("fetch-oanda", "build-derived"):
        assert cli._symbols(SimpleNamespace(cmd=cmd, symbols=[])) == active
    assert "USDCHF" in cli._symbols(SimpleNamespace(cmd="quality-report", symbols=[]))
    assert cli._symbols(SimpleNamespace(cmd="build-derived", symbols=["USDCHF"]))["USDCHF"]["history_only"]
    with pytest.raises(SystemExit):
        cli._symbols(SimpleNamespace(cmd="fetch-oanda", symbols=["USDCHF"]))
    (tmp_path / "history_provenance").mkdir()
    (tmp_path / "history_provenance" / "fxcm.json").write_text("{}")
    assert len(catalog.catalog(tmp_path, active)) == 11
    with pytest.raises(FileNotFoundError):
        catalog.import_missing(tmp_path / "no_zip", tmp_path, symbols=["USDCHF"], years=[2016])
