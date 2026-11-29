import copy
import json
from pathlib import Path

import pytest
import yaml

from fx.external import fx_next_import as translator


def write_rule(path, rule=None, raw=None):
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump(rule or copy.deepcopy(translator.EXPECTED_RULE), allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def test_profile_accepts_yaml_formatting_and_preserves_identity(tmp_path):
    rule = copy.deepcopy(translator.EXPECTED_RULE)
    rule["family"] = "RENAMED_SYNTH_FAMILY"
    rule["title"] = "Reviewed alternate display name"
    rule["source"]["version"] = "fixture-1"
    source = write_rule(tmp_path / "rule.yaml", rule)
    output = tmp_path / "fx_next_h1_sma"
    translator.translate(source, output)
    evidence = json.loads((output / "evidence.json").read_text(encoding="utf-8"))
    assert evidence["upstream_identity"]["family"] == "RENAMED_SYNTH_FAMILY"
    assert evidence["upstream_identity"]["source"]["version"] == "fixture-1"
    strategy = (output / "strategy.py").read_text(encoding="utf-8")
    assert "Reviewed alternate display name" in strategy
    assert 'RelativeOpen("long", stop_distance=distance, target_distance=p["rr"] * distance' in strategy
    assert 'RelativeOpen("short", stop_distance=distance, target_distance=p["rr"] * distance' in strategy
    assert "from fx.external.fx_next_fill import RelativeOpen" in strategy
    assert "fx-next compatible backend ONLY" in strategy and 'backend = "fx-next"' in strategy
    assert evidence["backend"] == "fx-next" and evidence["local_engine_compatible"] is False
    assert "src/fx/external/fx_next_fill.py" in evidence["local_dependencies"]
    sheet = (output / "規則單.md").read_text(encoding="utf-8")
    assert "| 撮合後端 | 只能在 fx-next 相容後端執行" in sheet
    assert "**Q1**（2026-11-29）用戶裁定：" in sheet
    assert "Q2" in sheet
    assert evidence["resolved_open_questions"] == ["Q1"]
    assert evidence["unresolved_open_questions_block_freeze"] == ["Q2"]
    assert any("cost model" in item and "tick-rounded" in item for item in evidence["known_gaps"])
    assert "0.2-pip slippage" in evidence["verification_context"]["benchmark_comparison"]


def test_rejects_changed_parameter_and_unknown_external_filter(tmp_path):
    rule = copy.deepcopy(translator.EXPECTED_RULE)
    rule["features"]["f5"]["length"] = 6
    path = write_rule(tmp_path / "parameter.yaml", rule)
    with pytest.raises(ValueError, match="features.f5.length"):
        translator.translate(path, tmp_path / "parameter-output")

    rule = copy.deepcopy(translator.EXPECTED_RULE)
    rule["entry"]["filters"] = {"plugin": "unknown", "library_version": "4.2", "def_hash": "abc123"}
    path = write_rule(tmp_path / "plugin.yaml", rule)
    with pytest.raises(ValueError) as error:
        translator.translate(path, tmp_path / "plugin-output")
    message = str(error.value)
    assert "entry.filters" in message and "4.2" in message and "abc123" in message


def test_rejects_duplicate_keys_aliases_and_output_overwrite(tmp_path):
    duplicate = write_rule(tmp_path / "duplicate.yaml", raw="family: a\nfamily: b\n")
    with pytest.raises(ValueError, match="duplicate YAML mapping key"):
        translator.translate(duplicate, tmp_path / "duplicate-output")

    aliases = write_rule(tmp_path / "aliases.yaml", raw="x: &a [1]\ny: *a\n")
    with pytest.raises(ValueError, match="anchors and aliases"):
        translator.translate(aliases, tmp_path / "aliases-output")

    valid = write_rule(tmp_path / "valid.yaml")
    output = tmp_path / "fx_next_h1_sma"
    translator.translate(valid, output)
    with pytest.raises(FileExistsError):
        translator.translate(valid, output)


@pytest.mark.parametrize("mutate", [
    lambda rule: rule.update(versions=[]),
    lambda rule: rule.update(versions={"axes": {"V": {"BASE": {}}}}),
    lambda rule: rule.update(features=["malformed"]),
    lambda rule: rule.update(entry=["malformed"]),
])
def test_malformed_profile_shapes_are_rejected_cleanly(tmp_path, mutate):
    rule = copy.deepcopy(translator.EXPECTED_RULE)
    mutate(rule)
    path = write_rule(tmp_path / "malformed.yaml", rule)
    with pytest.raises(ValueError):
        translator.translate(path, tmp_path / "bad-draft")


def test_mixed_yaml_key_types_do_not_escape_error_reporting(tmp_path):
    path = write_rule(tmp_path / "mixed.yaml", raw="family: F\n1: value\n")
    with pytest.raises(ValueError):
        translator.translate(path, tmp_path / "mixed-draft")


def test_output_basename_must_match_sheet_code(tmp_path):
    path = write_rule(tmp_path / "valid.yaml")
    with pytest.raises(ValueError, match="basename must be fx_next_h1_sma"):
        translator.translate(path, tmp_path / "wrong_name")


def test_scripts_shell_reexports_core_and_cli_runs(tmp_path):
    import subprocess
    import sys
    from scripts import import_fx_next_strategy as shell

    assert shell.translate is translator.translate and shell.EXPECTED_RULE is translator.EXPECTED_RULE
    for name in ("UniqueLoader", "_components", "_is_profile", "_normalize_yaml_keys", "_shape_differences", "PROFILE_ID"):
        assert getattr(shell, name) is getattr(translator, name)
    rule = write_rule(tmp_path / "rule.yaml")
    output = tmp_path / "fx_next_h1_sma"
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run([sys.executable, str(root / "scripts" / "import_fx_next_strategy.py"),
                           "--rule", str(rule), "--output", str(output)],
                          capture_output=True, text=True, cwd=tmp_path, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert (output / "strategy.py").is_file()


def test_translated_strategy_runs_only_on_fx_next_backend(tmp_path):
    import importlib.util
    from fx.backtest import CostModel, Sizing, run_backtest
    from fx.external.fx_next_fill import run_fx_next_backtest
    from conftest import SPEC, SYNTH_SEGMENTS, random_walk_m1

    output = translator.translate(write_rule(tmp_path / "rule.yaml"), tmp_path / "fx_next_h1_sma")
    spec = importlib.util.spec_from_file_location("_fx_next_translated_test", output / "strategy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data = random_walk_m1(start="2020-03-02", days=20, seed=3)
    kw = dict(symbol="EURUSD", spec=SPEC, timeframe="H1", segments=SYNTH_SEGMENTS, sizing=Sizing("fixed", lots=0.1))
    res = run_fx_next_backtest(data, module.Strategy(), cost=CostModel(mode="data", spread_floor_pips=2.0), **kw)
    assert res.trades, "fixture should produce at least one SMA cross"
    for t in res.trades:
        d = 1 if t["direction"] == "long" else -1
        risk = (t["entry_price"] - t["initial_stop"]) * d
        assert risk > 0 and t["initial_target"] is not None
        assert (t["initial_target"] - t["entry_price"]) * d == pytest.approx(2.0 * risk)
    with pytest.raises(TypeError, match="未知指令"):
        run_backtest(data, module.Strategy(), **kw)
