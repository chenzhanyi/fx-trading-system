from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest
import yaml

from fx.regime import service_v3
from fx.regime import service as _service_v1  # initialize its paths before ROOT is patched in a synthetic test
from fx.regime import service_v2 as _service_v2


def test_v3_allowed_reader_never_probes_out_of_window_years(tmp_path, monkeypatch):
    symbol_dir = tmp_path / "EURUSD"
    symbol_dir.mkdir()
    for year in (2014, 2015, 2020, 2021):
        (symbol_dir / f"{year}.parquet").touch()
    monkeypatch.setattr(service_v3.store, "m1_dir", lambda data_dir, symbol: symbol_dir)
    opened = []

    def fake_read(path):
        path = Path(path)
        opened.append(path.name)
        return pd.DataFrame({"time": [f"{path.stem}-01-01T00:00:00Z"]})

    monkeypatch.setattr(pd, "read_parquet", fake_read)
    frame, hashes = service_v3._read_allowed_m1("EURUSD", tmp_path)
    assert opened == ["2015.parquet", "2020.parquet"]
    assert [row["year"] for row in hashes] == [2015, 2020]
    assert frame.time.tolist() == [pd.Timestamp("2015-01-01T00:00:00Z"), pd.Timestamp("2020-01-01T00:00:00Z")]


@pytest.mark.parametrize("root", [
    Path("reports/regime/v1"), Path("reports/regime/v2"),
    Path("reports/regime/v3/child"), Path("reports/regime/v-final/child"),
])
def test_output_roots_reject_frozen_or_nested_trees(root):
    resolved = (service_v3.data_config.ROOT / root).resolve()
    with pytest.raises(ValueError):
        service_v3._assert_isolated_root(resolved)


@pytest.mark.parametrize(("version", "other"), [("v3", "v-final"), ("v-final", "v3")])
def test_version_cannot_write_into_other_version_root(tmp_path, monkeypatch, version, other):
    monkeypatch.setattr(service_v3.data_config, "ROOT", tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"schema_version": 3 if version == "v3" else 1,
                                      "ruleset_id": "test", "scope": {"symbols": ["EURUSD", "XAUUSD"],
                                      "timeframes": ["M1", "M15"], "input_years": list(range(2015, 2021)),
                                      "label_interval": {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2021-01-01T00:00:00Z"}},
                                      "output": {"directory": f"reports/regime/{version}"}, "report": {}}))
    with pytest.raises(ValueError, match="may not be written"):
        service_v3._paths(version, config, tmp_path / "reports/regime" / other)


def test_small_sample_groups_hide_win_rate_and_never_enable_ranking():
    cfg = {"report": {"minimum_group_trades": 30, "small_sample": {"label": "樣本不足"}}}
    result = {"groups": [{"trade_count": 29, "win_rate": 0.8}, {"trade_count": 30, "win_rate": 0.6}]}
    out = service_v3._apply_small_sample_rule(result, cfg)
    assert out["groups"][0]["win_rate"] is None
    assert out["groups"][0]["small_sample_label"] == "樣本不足"
    assert out["groups"][1]["win_rate"] == 0.6
    assert out["win_rate_sorting"] is False


def test_pinned_preregistration_mismatch_fails_before_price_reader(tmp_path, monkeypatch):
    source_root = service_v3.data_config.ROOT
    cfg_path = source_root / "config/regime_v3.yaml"
    doc_path = source_root / "docs/市況標記v3事前方案-2026-11-19.md"
    original_config = cfg_path.read_bytes()
    original_doc = doc_path.read_bytes()
    fake_root = tmp_path / "repo"
    (fake_root / "config").mkdir(parents=True)
    (fake_root / "docs").mkdir()
    changed_config = original_config + b"\n# modified after preregistration\n"
    (fake_root / "config/regime_v3.yaml").write_bytes(changed_config)
    (fake_root / "docs/市況標記v3事前方案-2026-11-19.md").write_bytes(original_doc)
    monkeypatch.setattr(service_v3.data_config, "ROOT", fake_root)
    monkeypatch.setattr(service_v3.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(service_v3.subprocess, "check_output", lambda *a, **k: original_config if "config/" in a[0][2] else original_doc)
    reader_called = []
    monkeypatch.setattr(service_v3, "_read_allowed_m1", lambda *a, **k: reader_called.append(True))
    with pytest.raises(RuntimeError, match="differs from committed"):
        service_v3.label_symbol("EURUSD", "M1", version="v3", config_path=fake_root / "config/regime_v3.yaml")
    assert reader_called == []


def test_verified_trade_cache_reuses_exact_result_and_rejects_tampering(tmp_path):
    identity = {"spec": "abc", "freeze": {"strategy": "frozen"}}
    calls = []

    def execute():
        calls.append(1)
        return {"trades": [{"entry_time": "2015-01-01T00:00:00Z", "pnl_usd": 3.0}], "seconds": 4.2}

    first, hit1 = service_v3._verified_trade_cache(tmp_path, "a1", identity, execute)
    second, hit2 = service_v3._verified_trade_cache(tmp_path, "a1", identity, execute)
    assert not hit1 and hit2 and calls == [1]
    assert first == second and "seconds" not in second
    path = tmp_path / "a1.json"
    data = json.loads(path.read_text())
    data["result"]["trades"].clear()
    path.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="identity/content hash"):
        service_v3._verified_trade_cache(tmp_path, "a1", identity, execute)


def test_strategy_access_is_blocked_until_both_quality_artifacts_lock(tmp_path, monkeypatch):
    cfg_path = service_v3.data_config.ROOT / "config/regime_v3.yaml"
    cfg = yaml.safe_load(cfg_path.read_text())
    root = tmp_path / "reports/regime/v3"
    monkeypatch.setattr(service_v3, "_paths", lambda *a, **k: (cfg, cfg_path, root))
    from fx.screen import core
    calls = []
    monkeypatch.setattr(core, "load_target", lambda *a, **k: calls.append(True))
    with pytest.raises(RuntimeError, match="both symbol price-only quality reports"):
        service_v3.report_strategy("synthetic", version="v3")
    assert calls == []


def test_synthetic_label_and_quality_artifact_roundtrip(tmp_path, monkeypatch):
    source_config = service_v3.data_config.ROOT / "config/regime_v3.yaml"
    cfg = yaml.safe_load(source_config.read_text())
    count = 42 * 24 * 60
    times = pd.date_range("2015-01-01T00:00:00Z", periods=count, freq="min")
    x = pd.Series(range(count), dtype=float).to_numpy()
    mid = 1.10 * (1.0 + 0.0000004 * x + 0.0002 * pd.Series(x).map(lambda i: __import__("math").sin(i / 31)).to_numpy())
    frame = pd.DataFrame({"time": times, "volume": 1.0, "source": "synthetic-source"})
    for side, offset in (("bid", -0.00005), ("ask", 0.00005)):
        for field in ("open", "high", "low", "close"):
            frame[f"{side}_{field}"] = mid + offset
    inputs = [{"year": 2015, "name": "2015.parquet", "sha256": "a" * 64}]
    fake_root = tmp_path / "repo"
    root = fake_root / "reports/regime/v3"
    monkeypatch.setattr(service_v3.data_config, "ROOT", fake_root)
    monkeypatch.setattr(service_v3, "_paths", lambda *a, **k: (cfg, source_config, root))
    monkeypatch.setattr(service_v3, "_require_preregistration", lambda *a, **k: None)
    monkeypatch.setattr(service_v3, "_read_allowed_m1", lambda *a, **k: (frame, inputs))
    built = service_v3.label_all_timeframes("EURUSD", version="v3", config_path=source_config, progress=lambda *_: None)
    context, _ = service_v3._read_frame(root, "EURUSD", "H4", cfg, "v3")
    assert built["artifacts"].keys() == {"H4", "M1", "M15"}
    assert pd.to_numeric(context.trend_abs_t, errors="coerce").notna().any()
    baseline = {}
    for timeframe in ("M1", "M15", "H4"):
        baseline[timeframe], _ = service_v3._read_frame(root, "EURUSD", timeframe, cfg, "v3")
    # Add a v2-only scheduled-closed row; H4 comparison must filter it out.
    closed = baseline["H4"].iloc[[0]].copy()
    closed["close_time"] += pd.Timedelta(days=100)
    closed["open_time"] += pd.Timedelta(days=100)
    closed["expected_open_minutes"] = 0
    baseline["H4"] = pd.concat([baseline["H4"], closed], ignore_index=True)
    monkeypatch.setattr(_service_v2, "_read_frame", lambda _root, _symbol, tf, _cfg: (baseline[tf], {"input_m1_files": inputs}))
    monkeypatch.setattr(_service_v2, "load_config", lambda: yaml.safe_load((service_v3.data_config.CONFIG_DIR / "regime_v2.yaml").read_text()))
    report = service_v3.quality_report("EURUSD", version="v3", config_path=source_config)
    assert report["symbol"] == "EURUSD"
    assert set(report["gates"]) == {"future_trend_separation", "h4_median_quadrant_run", "m15_quadrant_occupancy"}
    assert report["input_m1_manifest_sha256"] == service_v3._sha(root / "EURUSD/M1/manifest.json")
    assert report["v2_null_comparison"]["M15"]["status"] == "matched"
    assert report["v2_null_comparison"]["H4_scheduled_open_common_keys"]["timestamp_count"] == int(context.expected_open_minutes.gt(0).sum())

    final_cfg = json.loads(json.dumps(cfg))
    final_cfg["schema_version"] = 1
    final_cfg["ruleset_id"] = "regime_labels_vfinal_volatility_session"
    final_cfg["output"]["directory"] = "reports/regime/v-final"
    final_root = fake_root / "reports/regime/v-final"
    monkeypatch.setattr(service_v3, "_paths", lambda version, *a, **k: (final_cfg if version == "v-final" else cfg,
                                                                          source_config, final_root if version == "v-final" else root))
    service_v3.label_all_timeframes("EURUSD", version="v-final", config_path=source_config, progress=lambda *_: None)
    monkeypatch.setattr(service_v3, "_modules", lambda: (_ for _ in ()).throw(AssertionError("trend evaluator must not run")))
    final_report = service_v3.quality_report("EURUSD", version="v-final", config_path=source_config)
    assert final_report["status"] == "retired_descriptive_only"
    assert final_report["gates"] == {"artifact_integrity": True}
    assert "future_metrics" not in final_report
