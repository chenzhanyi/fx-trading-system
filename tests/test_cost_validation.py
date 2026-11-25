import pytest

from fx.backtest import CostModel
from fx.data import config


@pytest.mark.parametrize("field", [
    "commission_usd_per_lot", "trade_through_pips", "slippage_pips", "spread_pips",
])
@pytest.mark.parametrize("value", [True, False, "1.5"])
def test_cost_model_rejects_bool_and_string_cost_values(field, value):
    with pytest.raises(ValueError, match=field):
        CostModel(**{field: value})


@pytest.mark.parametrize("value", ["true", "false", "'1.5'"])
@pytest.mark.parametrize("field", ["commission_usd_per_lot", "trade_through_pips"])
def test_settings_loader_validates_cost_values(monkeypatch, tmp_path, field, value):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.yaml").write_text(f"backtest:\n  {field}: {value}\n", encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_DIR", config_dir)
    with pytest.raises(ValueError, match=field):
        config.settings()


def test_settings_loader_keeps_legacy_settings_without_cost_keys(monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.yaml").write_text("backtest:\n  cost_model: data\n", encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_DIR", config_dir)
    loaded = config.settings()
    assert loaded["backtest"] == {"cost_model": "data"}
    assert "commission_usd_per_lot" not in loaded["backtest"]
    assert "trade_through_pips" not in loaded["backtest"]


def test_cost_model_accepts_finite_nonnegative_numeric_values():
    cost = CostModel(spread_pips=0, slippage_pips=0, commission_usd_per_lot=0,
                     trade_through_pips=0)
    assert cost.commission_usd_per_lot == 0
    assert cost.trade_through_pips == 0
