"""採集目錄只補上已選路由的行情規格，不替券商猜合約或放寬明確指定的品種表。"""
from types import SimpleNamespace

import pytest

from fx.bridge.collection import CATALOG_SPECS
from fx.data import config
from fx.edge import package_manager as pm
from fx.live import routing


def test_catalog_package_manager_session_and_explicit_table(tmp_path):
    cfg = SimpleNamespace(root=tmp_path, workstation="test")
    manager = pm.from_config(cfg, None)
    assert manager._session("GBPUSD") == CATALOG_SPECS["GBPUSD"]["session"]
    assert manager._session("XAUUSD") == config.symbols()["XAUUSD"]["session"]
    with pytest.raises(pm.pk.PackageError):
        manager._session("FOOBAR")
    custom = {"TEST": {"session": {"week_close": "Fri 11:00"}}}
    manager = pm.from_config(cfg, None, symbols=custom)
    assert manager._session("TEST") == custom["TEST"]["session"]
    with pytest.raises(pm.pk.PackageError):
        manager._session("GBPUSD")


def test_catalog_gateway_specs_require_mapping_and_explicit_contract():
    mapping = {"GBPUSD": "GBPUSD.a", "EURUSD": "EURUSD", "XAUUSD": "GOLD"}
    before = config.symbols()
    specs = routing.symbol_specs({}, mapping)
    assert set(specs) == set(mapping) and "contract_size" not in specs["GBPUSD"]
    assert specs["GBPUSD"]["pip_size"] == 0.0001 and specs["GBPUSD"]["digits"] == 5
    for symbol in ("EURUSD", "XAUUSD"):
        assert specs[symbol] == before[symbol]
    override = {"broker_contract_size": {"GBPUSD": 100000}}
    assert routing.symbol_specs(override, mapping)["GBPUSD"]["contract_size"] == 100000.0
    assert "contract_size" not in CATALOG_SPECS["GBPUSD"]
    with pytest.raises(routing.RoutingError):
        routing.symbol_specs(override, mapping, all_specs={})
    with pytest.raises(routing.RoutingError):
        routing.symbol_specs(override, {"EURUSD": "EURUSD"})
    with pytest.raises(routing.RoutingError):
        routing.symbol_specs({"broker_contract_size": {"FOOBAR": 1}}, {"FOOBAR": "FOOBAR"})
