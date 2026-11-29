import json
from io import BytesIO
from types import SimpleNamespace

import pytest


def _handler(tmp_path, payload=None, *, token="test-token"):
    from fx.web.server import Handler

    h = object.__new__(Handler)
    h.server = SimpleNamespace(token=token, external_intake_root=tmp_path)
    raw = b"" if payload is None else json.dumps(payload).encode("utf-8")
    h.headers = {"Host": "localhost", "Content-Type": "application/json", "Content-Length": str(len(raw)),
                 "X-FX-Token": token}
    h.rfile = BytesIO(raw)
    return h


def test_external_validation_post_route_requires_token_and_uses_service(tmp_path, monkeypatch):
    from fx.web.server import ApiError, Handler
    import fx.web.external_validation as service

    called = []
    monkeypatch.setattr(service, "validate", lambda server, payload: called.append(payload) or {"id": "run-1", "mode": payload["mode"]})
    h = _handler(tmp_path, {"mode": "fx-next", "tier": "double"})
    h.headers["X-FX-Token"] = "wrong"
    with pytest.raises(ApiError) as exc:
        Handler._api(h, "POST", "/api/external-validation", {})
    assert exc.value.status == 403
    assert called == []

    h = _handler(tmp_path, {"mode": "fx-next", "tier": "double"})
    status, result = Handler._api(h, "POST", "/api/external-validation", {})
    assert status == 200 and result == {"id": "run-1", "mode": "fx-next"}
    assert called == [{"mode": "fx-next", "tier": "double"}]


def test_external_validation_preview_route_authenticates_and_uses_read_only_preflight(tmp_path, monkeypatch):
    from fx.web.server import ApiError, Handler
    import fx.web.external_validation as service

    expected = {"strategies": [], "warnings": []}
    calls = []
    monkeypatch.setattr(service, "preview", lambda server, payload: calls.append(payload) or expected)
    payload = {"files": [{"path": "one/rule.yaml", "text": ""}]}
    h = _handler(tmp_path, payload)
    h.headers["X-FX-Token"] = "bad"
    with pytest.raises(ApiError) as exc:
        Handler._api(h, "POST", "/api/external-validation/preview", {})
    assert exc.value.status == 403
    h = _handler(tmp_path, payload)
    assert Handler._api(h, "POST", "/api/external-validation/preview", {}) == (200, expected)
    assert calls == [payload]


def test_folder_preview_groups_duplicate_rule_names_and_reports_profile_and_dependencies():
    import yaml
    from fx.external import fx_next_import as translator
    from fx.web.external_validation import preview

    canonical = yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True, sort_keys=False)
    result = preview(None, {"files": [
        {"path": "alpha/rule.yaml", "text": canonical},
        {"path": "alpha/dependencies.json", "text": '["strategy.py", "mystery"]'},
        {"path": "alpha/strategy.py", "text": "arbitrary plugin code"},
        {"path": "beta/rule.yaml", "text": "family: SOME_OTHER_RULE\n"},
        {"path": "notes.txt", "text": "not a rule"},
    ]})
    assert [row["path"] for row in result["strategies"]] == ["alpha/rule.yaml", "beta/rule.yaml"]
    alpha, beta = result["strategies"]
    assert alpha["ready"] is False
    assert any(item.startswith("mystery") for item in alpha["missing"])
    assert not any(row["status"] == "not-executed" for row in alpha["modules"])
    assert beta["ready"] is False and "不支援" in beta["reason"]
    assert result["warnings"]


def test_folder_preview_accepts_local_golden_without_dependency_manifest():
    import yaml
    from fx.external import fx_next_import as translator
    from fx.web.external_validation import preview
    result = preview(None, {"files": [{"path": "Golden/rule.yaml",
                                       "text": yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True)}]})
    assert result["strategies"][0]["ready"] is True
    assert result["strategies"][0]["modules"][-1]["status"] == "unknown"


def test_folder_preview_rejects_yaml_aliases_without_expanding_them():
    from fx.web.external_validation import preview
    result = preview(None, {"files": [{"path": "x/rule.yaml", "text": "a: &a [*a]\n"}]})
    assert result["strategies"][0]["ready"] is False
    assert "anchors and aliases" in result["strategies"][0]["reason"]


def test_fx_next_manifest_components_mix_mapped_and_unknown_requirements():
    import yaml
    from fx.external import fx_next_import as translator
    from fx.web.external_validation import preview
    manifest = {
        "artifact_type": "strategy_component_dependency_manifest",
        "strategy": {"family": translator.EXPECTED_RULE["family"]},
        "components": [
            {"component": "indicator.sma", "instances": ["fast", "slow"]},
            {"component": "plugin.custom_signal", "instance": "signal"},
        ],
        "implementation_modules": [{"module": "fx_engine.py", "sha256": "0" * 64}],
    }
    result = preview(None, {"files": [
        {"path": "pkg/rule.yaml", "text": yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True)},
        {"path": "pkg/組件依賴.json", "text": json.dumps(manifest)},
    ]})
    strategy = result["strategies"][0]
    assert strategy["ready"] is False
    assert any("本機無組件映射" in item for item in strategy["missing"])
    assert any(row["status"] == "mapped" for row in strategy["modules"])
    assert any(row["name"] == "plugin.custom_signal (signal)" and row["status"] == "unknown"
               for row in strategy["modules"])
    assert any(row["name"] == "fx_engine.py" and row["status"] == "source-reference"
               for row in strategy["modules"])
    assert sum(row["name"] == "fx_engine.py" for row in strategy["modules"]) == 1


def test_generic_dependency_paths_distinguish_missing_and_unmapped_present_files():
    import yaml
    from fx.external import fx_next_import as translator
    from fx.web.external_validation import preview
    result = preview(None, {"files": [
        {"path": "pkg/rule.yaml", "text": yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True)},
        {"path": "pkg/dependencies.json", "text": '["vendor/plugin.py", "vendor/not-here.py"]'},
        {"path": "pkg/vendor/plugin.py", "text": "not executed"},
    ]})
    strategy = result["strategies"][0]
    assert strategy["ready"] is False
    assert any("有檔案但無本機映射" in item for item in strategy["missing"])
    assert any("依賴檔未提供" in item for item in strategy["missing"])


def test_malformed_fx_manifest_schema_is_reported_without_aborting_preview():
    import yaml
    from fx.external import fx_next_import as translator
    from fx.web.external_validation import preview
    result = preview(None, {"files": [
        {"path": "pkg/rule.yaml", "text": yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True)},
        {"path": "pkg/組件依賴.json", "text": json.dumps({
            "artifact_type": "strategy_component_dependency_manifest", "strategy": "bad", "components": []})},
    ]})
    strategy = result["strategies"][0]
    assert strategy["ready"] is False
    assert any(row["status"] == "invalid" for row in strategy["modules"])


def test_manifest_family_mismatch_does_not_apply_foreign_component_list():
    import yaml
    from fx.external import fx_next_import as translator
    from fx.web.external_validation import preview
    result = preview(None, {"files": [
        {"path": "pkg/rule.yaml", "text": yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True)},
        {"path": "pkg/組件依賴.json", "text": json.dumps({
            "artifact_type": "strategy_component_dependency_manifest",
            "strategy": {"family": "SOME_OTHER_PACKAGE"},
            "components": [{"component": "plugin.foreign"}],
            "implementation_modules": [{"module": "foreign.py"}, {"module": "foreign.py"}],
        })},
    ]})
    strategy = result["strategies"][0]
    assert strategy["ready"] is False
    assert strategy["missing"] == ["未找到與本規則 family 相符的組件依賴清單"]
    assert any(row["status"] == "mismatch" for row in strategy["modules"])
    assert not any(row["name"] in ("plugin.foreign", "foreign.py") for row in strategy["modules"])


def test_bad_manifest_component_blocks_only_its_strategy_and_other_yaml_warns():
    import yaml
    from fx.external import fx_next_import as translator
    from fx.web.external_validation import preview
    canonical = yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True)
    manifest = {"artifact_type": "strategy_component_dependency_manifest",
                "strategy": {"family": translator.EXPECTED_RULE["family"]},
                "components": [{"component": 7, "instances": "bad"}]}
    result = preview(None, {"files": [
        {"path": "bad/rule.yaml", "text": canonical},
        {"path": "bad/組件依賴.json", "text": json.dumps(manifest)},
        {"path": "good/rule.yaml", "text": canonical},
        {"path": "notes/other.yaml", "text": "broken: [yaml"},
    ]})
    by_path = {row["path"]: row for row in result["strategies"]}
    assert by_path["bad/rule.yaml"]["ready"] is False
    assert by_path["good/rule.yaml"]["ready"] is True
    assert any("其他 YAML" in warning for warning in result["warnings"])


def test_folder_preview_applies_per_file_and_total_size_limits():
    from fx.web.external_validation import preview
    with pytest.raises(ValueError, match="大小上限"):
        preview(None, {"files": [{"path": "large.csv", "text": "x" * (256 * 1024 + 1)}]})


@pytest.mark.parametrize("path", ["../rule.yaml", "/tmp/rule.yaml", "C:/rule.yaml"])
def test_folder_preview_rejects_unsafe_paths(path):
    from fx.web.external_validation import preview
    with pytest.raises(ValueError, match="安全的相對路徑"):
        preview(None, {"files": [{"path": path, "text": ""}]})


def test_external_validation_records_reload_mode_tier_and_utc_trade_times(tmp_path):
    from fx.web.external_validation import _persist, get_validation, list_validations

    server = SimpleNamespace(external_intake_root=tmp_path)
    record = {"id": "12a34bc5-6789-4abc-8def-0123456789ab", "created_at": "2026-11-29T00:00:00+00:00",
              "mode": "fx-next", "tier": "double", "symbol": "EURUSD", "timeframe": "H1",
              "segment": "custom", "trade_count": 1, "net_r_total": 1.234567,
              "trades": [{"entry_time": __import__("pandas").Timestamp("2020-01-05T22:00:00Z"),
                          "exit_time": __import__("pandas").Timestamp("2020-01-06T02:00:00Z"), "net_r": 1.234567}]}
    _persist(server, record)
    listed = list_validations(server)
    assert listed == [{key: record.get(key) for key in ("id", "created_at", "status", "mode", "tier", "symbol", "timeframe", "segment", "source_name", "source_path", "trade_count", "net_r_total")}]
    loaded = get_validation(server, record["id"])
    assert loaded["mode"] == "fx-next" and loaded["tier"] == "double"
    assert loaded["trades"][0]["entry_time"] == "2020-01-05T22:00:00+00:00"
    assert loaded.get("source_name") is None and loaded.get("source_path") is None


def test_external_validation_saves_display_only_source_provenance(tmp_path, monkeypatch):
    import pandas as pd
    from fx.web import external_validation as service

    server = SimpleNamespace(
        app=SimpleNamespace(data_dir=tmp_path, symbols={"EURUSD": {"contract_size": 100000}}, segments={}),
        external_intake_root=tmp_path,
    )
    monkeypatch.setattr(service, "_load_strategy", lambda _: (object(), "a" * 64, "reviewed-profile"))
    monkeypatch.setattr(service, "_resolve_interval", lambda app, payload: (
        "tune", pd.Timestamp("2020-01-02T00:00:00Z"), pd.Timestamp("2020-01-03T00:00:00Z")))
    monkeypatch.setattr(service.store, "read_m1", lambda *args, **kwargs: pd.DataFrame({
        "time": pd.to_datetime(["2020-01-01T00:00:00Z", "2020-01-02T00:00:00Z"])}))
    import fx.data.config as config
    monkeypatch.setattr(config, "settings", lambda: {"backtest": {}})
    monkeypatch.setattr(service, "run_backtest", lambda *args, **kwargs: SimpleNamespace(
        trades=[], params={}, rejects=[], balance=10000, n_decisions=0))

    result = service.validate(server, {"rule_yaml": "reviewed rule", "source_name": "  EURUSD rule.yaml  ",
                                       "source_path": "策略\\EURUSD rule.yaml"})
    assert result["source_name"] == "EURUSD rule.yaml"
    assert result["source_path"] == "策略/EURUSD rule.yaml"
    assert service.get_validation(server, result["id"])["source_path"] == "策略/EURUSD rule.yaml"
    listed = service.list_validations(server)
    assert listed[0]["source_name"] == "EURUSD rule.yaml"
    assert listed[0]["source_path"] == "策略/EURUSD rule.yaml"


@pytest.mark.parametrize("source_path", ["../rule.yaml", "/tmp/rule.yaml", "C:/rule.yaml", "a//rule.yaml", "a/./rule.yaml"])
def test_external_validation_rejects_unsafe_source_path_before_strategy_load(source_path, monkeypatch):
    from fx.web import external_validation as service

    monkeypatch.setattr(service, "_load_strategy", lambda _: pytest.fail("invalid provenance must fail first"))
    with pytest.raises(ValueError, match="source_path 必須是安全的相對路徑"):
        service.validate(SimpleNamespace(), {"rule_yaml": "unused", "source_path": source_path})


def test_external_validation_keeps_source_name_as_display_text():
    from fx.web.external_validation import _source_metadata

    assert _source_metadata({"source_name": "SMA5/20 · EUR/USD"}) == {"source_name": "SMA5/20 · EUR/USD"}
    with pytest.raises(ValueError, match="source_name 必須是有效文字"):
        _source_metadata({"source_name": "bad\nname"})


def test_external_rule_uses_fixed_translator_and_rejects_unrecognized_python():
    import yaml

    from fx.external import fx_next_import as translator
    from fx.web.external_validation import _load_strategy

    rule_text = yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True, sort_keys=False)
    strategy, digest, profile = _load_strategy(rule_text)
    assert strategy.__class__.__name__ == "Strategy"
    assert len(digest) == 64 and profile == translator.PROFILE_ID
    with pytest.raises(ValueError, match="outside the reviewed canonical profile"):
        _load_strategy("import os\nos.system('touch /tmp/not-executed')\n")


def _validation_server(tmp_path, monkeypatch, strategy):
    import pandas as pd
    from fx.web import external_validation as service
    import fx.data.config as config

    server = SimpleNamespace(
        app=SimpleNamespace(data_dir=tmp_path, symbols={"EURUSD": {"contract_size": 100000}}, segments={}),
        external_intake_root=tmp_path,
    )
    monkeypatch.setattr(service, "_load_strategy", lambda _: (strategy, "a" * 64, "reviewed-profile"))
    monkeypatch.setattr(service, "_resolve_interval", lambda app, payload: (
        "tune", pd.Timestamp("2020-01-02T00:00:00Z"), pd.Timestamp("2020-01-03T00:00:00Z")))
    monkeypatch.setattr(service.store, "read_m1", lambda *args, **kwargs: pd.DataFrame({
        "time": pd.to_datetime(["2020-01-01T00:00:00Z", "2020-01-02T00:00:00Z"])}))
    monkeypatch.setattr(config, "settings", lambda: {"backtest": {}})
    return service, server


def test_fx_next_mode_uses_separate_backend_and_local_uses_run_backtest(tmp_path, monkeypatch):
    service, server = _validation_server(tmp_path, monkeypatch, object())
    calls = []
    fake = lambda name: (lambda *args, **kwargs: calls.append((name, kwargs)) or SimpleNamespace(
        trades=[], params={}, rejects=[], balance=10000, n_decisions=0))
    monkeypatch.setattr(service, "run_backtest", fake("local"))
    monkeypatch.setattr(service, "run_fx_next_backtest", fake("fx-next"))
    service.validate(server, {"rule_yaml": "x", "mode": "fx-next", "tier": "double"})
    service.validate(server, {"rule_yaml": "x", "mode": "local"})
    assert [name for name, _ in calls] == ["fx-next", "local"]
    fx_kwargs, local_kwargs = calls[0][1], calls[1][1]
    assert fx_kwargs["fx_next_tier"] == "double"
    assert fx_kwargs["cost"].mode == "data" and fx_kwargs["cost"].spread_floor_pips == 2.0
    assert "fx_next_tier" not in local_kwargs and "fill_mode" not in local_kwargs


def test_local_mode_refuses_fx_next_only_translated_strategy(tmp_path, monkeypatch):
    strategy = SimpleNamespace(backend="fx-next")
    service, server = _validation_server(tmp_path, monkeypatch, strategy)
    monkeypatch.setattr(service, "run_backtest", lambda *a, **k: pytest.fail("local engine must not run it"))
    with pytest.raises(ValueError, match="只能在 fx-next 相容後端執行"):
        service.validate(server, {"rule_yaml": "x", "mode": "local"})


def test_external_validation_does_not_import_scripts_package():
    import pathlib
    source = pathlib.Path(__file__).resolve().parents[1].joinpath("src/fx/web/external_validation.py").read_text(encoding="utf-8")
    assert "scripts" not in source.replace("transcripts", "")


def test_real_translated_strategy_runs_end_to_end_on_fx_next_backend(tmp_path, monkeypatch):
    import yaml
    from conftest import random_walk_m1
    from fx.external import fx_next_import as translator
    from fx.web import external_validation as service
    import fx.data.config as config
    import pandas as pd

    data = random_walk_m1(start="2020-03-02", days=20, seed=3)
    from conftest import SPEC, SYNTH_SEGMENTS
    server = SimpleNamespace(app=SimpleNamespace(data_dir=tmp_path, symbols={"EURUSD": SPEC}, segments=SYNTH_SEGMENTS),
                             external_intake_root=tmp_path)
    monkeypatch.setattr(service, "_resolve_interval", lambda app, payload: (
        "tune", pd.Timestamp("2020-03-04T00:00:00Z"), pd.Timestamp("2020-03-20T00:00:00Z")))
    monkeypatch.setattr(service.store, "read_m1", lambda *args, **kwargs: data)
    monkeypatch.setattr(config, "settings", lambda: {"backtest": {"sizing": "fixed", "lots": 0.1}})
    rule = yaml.safe_dump(translator.EXPECTED_RULE, allow_unicode=True, sort_keys=False)
    record = service.validate(server, {"rule_yaml": rule, "mode": "fx-next", "tier": "normal"})
    assert record["mode"] == "fx-next" and record["params"]["fill_mode"] == "fx-next"
    assert record["trade_count"] > 0
    assert all(row["slippage_pips"] == pytest.approx(0.4) for row in record["trades"])
    with pytest.raises(ValueError, match="只能在 fx-next 相容後端執行"):
        service.validate(server, {"rule_yaml": rule, "mode": "local"})
