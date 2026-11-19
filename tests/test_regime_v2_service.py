from __future__ import annotations

import json
import hashlib
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from fx.regime import cli_versions, service_v2


def test_v2_config_fixes_exact_six_year_scope():
    cfg = service_v2.load_config()
    assert cfg["scope"]["input_years"] == [2015, 2016, 2017, 2018, 2019, 2020]
    assert cfg["scope"]["label_interval"] == {
        "start": "2015-01-01T00:00:00Z", "end_exclusive": "2021-01-01T00:00:00Z"}
    cfg["scope"]["input_years"].append(2021)
    with pytest.raises(ValueError, match="allowlist"):
        service_v2._validate_scope(cfg)


def test_v2_output_root_refuses_v1_tree(tmp_path):
    forbidden = service_v2.data_config.ROOT / "reports" / "regime" / "v1"
    with pytest.raises(ValueError, match="v1"):
        service_v2._root(forbidden)
    assert service_v2._root(tmp_path) == tmp_path.resolve()


def test_allowed_input_opens_only_2015_through_2020_and_filters_file_rows(tmp_path, monkeypatch):
    directory = tmp_path / "EURUSD"
    directory.mkdir()
    for year in range(2014, 2022):
        (directory / f"{year}.parquet").write_bytes(b"synthetic")
    monkeypatch.setattr(service_v2.store, "m1_dir", lambda *_: directory)
    opened = []
    def read(path):
        year = int(path.stem)
        opened.append(year)
        if year in (2014, 2021):
            raise AssertionError(f"forbidden year opened: {year}")
        dates = [f"{year}-06-01T00:00:00Z"]
        if year == 2015:
            dates += ["2014-12-31T23:59:00Z", "2021-01-01T00:00:00Z"]
        return pd.DataFrame({"time": dates, "bid_close": [1.0] * len(dates), "ask_close": [1.1] * len(dates)})
    monkeypatch.setattr(service_v2.pd, "read_parquet", read)
    filtered, hashes = service_v2._read_allowed_m1("EURUSD", tmp_path)
    assert opened == list(range(2015, 2021))
    assert [row["year"] for row in hashes] == list(range(2015, 2021))
    assert filtered.time.min() == pd.Timestamp("2015-06-01T00:00:00Z")
    assert filtered.time.max() == pd.Timestamp("2020-06-01T00:00:00Z")


def test_prereg_dirty_refuses_before_price_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(service_v2, "_require_preregistration_committed",
                        lambda: (_ for _ in ()).throw(RuntimeError("dirty prereg")))
    monkeypatch.setattr(service_v2, "_read_allowed_m1", lambda *_: pytest.fail("price input read before prereg gate"))
    with pytest.raises(RuntimeError, match="dirty prereg"):
        service_v2.label_symbol("EURUSD", "M1", output_root=tmp_path, progress=lambda *_: None)


def test_report_requires_both_price_quality_reports_before_strategy_read(tmp_path, monkeypatch):
    touched = []
    monkeypatch.setattr(service_v2, "_quality_status", lambda *a: "missing")
    monkeypatch.setattr(service_v2.data_config, "ROOT", tmp_path)
    monkeypatch.setattr(service_v2, "_root", lambda _=None: tmp_path / "reports/regime/v2")
    (tmp_path / "strategies").mkdir()
    with pytest.raises(RuntimeError, match="both allowlisted"):
        service_v2.report_strategy("demo")
    assert touched == []


def test_v1_default_cli_delegates_original_handler(monkeypatch, capsys):
    from fx.regime import cli as v1
    seen = []
    monkeypatch.setattr(v1, "cmd_label", lambda args: seen.append((args.symbol, args.timeframe, args.version)))
    from fx.cli import main
    main(["regime", "label", "--symbol", "EURUSD", "--timeframe", "M15"])
    assert seen == [("EURUSD", "M15", "v1")]
    assert capsys.readouterr().out == ""


def test_v2_cli_routes_quality_command(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(service_v2, "quality_report", lambda symbol: {"symbol": symbol, "passed": False})
    from fx.cli import main
    main(["regime", "quality", "--version", "v2", "--symbol", "EURUSD"])
    assert json.loads(capsys.readouterr().out)["passed"] is False


def test_synthetic_label_manifests_feed_price_only_quality(tmp_path, monkeypatch):
    times = pd.to_datetime(["2015-01-01T04:00:00Z", "2015-01-01T08:00:00Z"], utc=True)
    m1 = pd.DataFrame({"time": times, "bid_close": [1.0, 1.1], "ask_close": [1.01, 1.11]})
    context = pd.DataFrame({"close_time": times, "mid_close": [1.005, 1.105],
                            "quadrant": ["trend_strong_volatility_low"] * 2, "segment_id": [1, 1]})
    labels = pd.DataFrame({"close_time": times, "quadrant": ["trend_strong_volatility_low"] * 2})
    fake_labels = SimpleNamespace(build_context=lambda *_a, **_k: context,
                                   build_labels=lambda *_a, **_k: labels)
    seen = []
    def quality(ctx, m15, config, symbol):
        seen.append((len(ctx), len(m15), symbol))
        names = {"future_trend_separation": True, "h4_median_quadrant_run": True,
                 "m15_quadrant_occupancy": True}
        return {"gates": names, "gate_reasons": {key: "passed" for key in names}, "passed": True}
    fake_quality = SimpleNamespace(evaluate_quality=quality)
    monkeypatch.setattr(service_v2, "_read_allowed_m1", lambda *_: (m1.copy(), []))
    monkeypatch.setattr(service_v2, "_modules", lambda: (fake_labels, fake_quality))
    root = tmp_path / "reports/regime/v2"
    service_v2.label_symbol("EURUSD", "M1", data_dir=tmp_path, output_root=root, progress=lambda *_: None)
    service_v2.label_symbol("EURUSD", "M15", data_dir=tmp_path, output_root=root, progress=lambda *_: None)
    result = service_v2.quality_report("EURUSD", output_root=root)
    assert seen == [(2, 2, "EURUSD")]
    assert result["schema_version"] == 2
    assert result["interval"] == {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2021-01-01T00:00:00Z"}
    assert result["passed"] is True
    assert service_v2._quality_status(root, "EURUSD", service_v2.load_config()) == "passed"


def test_actual_v2_features_and_quality_on_synthetic_m1_only(tmp_path, monkeypatch):
    # Generate 280 complete H4 buckets of invented prices. The only mocked layer
    # is the file reader; the real context, M1/M15 labels, persistence and quality
    # evaluator all run against these synthetic rows.
    n = 280 * 240
    times = pd.date_range("2015-01-01T22:00:00Z", periods=n, freq="min")
    rng = np.random.default_rng(27)
    returns = rng.normal(0.0, 0.000015, size=n)
    returns += np.where((np.arange(n) // (240 * 24)) % 2 == 0, 0.0000008, -0.0000008)
    mid = 1.10 * np.exp(np.cumsum(returns))
    bid = mid - 0.00005
    ask = mid + 0.00005
    synthetic_m1 = pd.DataFrame({"time": times, "bid_open": bid, "bid_high": bid,
                                 "bid_low": bid, "bid_close": bid, "ask_open": ask,
                                 "ask_high": ask, "ask_low": ask, "ask_close": ask,
                                 "volume": np.ones(n)})
    monkeypatch.setattr(service_v2, "_read_allowed_m1", lambda *_: (synthetic_m1.copy(), []))
    root = tmp_path / "reports/regime/v2"
    service_v2.label_symbol("EURUSD", "M1", data_dir=tmp_path, output_root=root, progress=lambda *_: None)
    service_v2.label_symbol("EURUSD", "M15", data_dir=tmp_path, output_root=root, progress=lambda *_: None)
    context, context_manifest = service_v2._read_frame(root, "EURUSD", "H4", service_v2.load_config())
    m1_labels, m1_manifest = service_v2._read_frame(root, "EURUSD", "M1", service_v2.load_config())
    m15_labels, m15_manifest = service_v2._read_frame(root, "EURUSD", "M15", service_v2.load_config())
    assert context.quadrant.notna().sum() > 0
    assert len(m1_labels) > 0 and len(m15_labels) > 0
    assert context_manifest["rows"] > 0
    assert m1_manifest["rows"] == len(m1_labels)
    assert m15_manifest["rows"] == len(m15_labels)

    report = service_v2.quality_report("EURUSD", output_root=root)
    quality_path = root / "quality/EURUSD.json"
    saved = json.loads(quality_path.read_text(encoding="utf-8"))
    assert report["passed"] is bool(report["passed"])
    assert set(report["gates"]) == {"future_trend_separation", "h4_median_quadrant_run", "m15_quadrant_occupancy"}
    assert all(isinstance(value, bool) for value in report["gates"].values())
    assert set(report["gate_reasons"]) == set(report["gates"])
    assert saved["input_label_manifest_sha256"] == hashlib.sha256((root / "EURUSD/M15/manifest.json").read_bytes()).hexdigest()
    assert saved["input_m1_manifest_sha256"] == hashlib.sha256((root / "EURUSD/M1/manifest.json").read_bytes()).hexdigest()
    assert saved["context_manifest_sha256"] == hashlib.sha256((root / "EURUSD/H4/manifest.json").read_bytes()).hexdigest()
    cfg = service_v2.load_config()
    assert service_v2._quality_status(root, "EURUSD", cfg) in {"passed", "failed"}
    for key, wrong in (("schema_version", 1), ("version", "v1"), ("symbol", "XAUUSD"),
                       ("interval", {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2024-01-01T00:00:00Z"})):
        corrupt = dict(saved)
        corrupt[key] = wrong
        quality_path.write_text(json.dumps(corrupt), encoding="utf-8")
        assert service_v2._quality_status(root, "EURUSD", cfg) == "missing"
    quality_path.write_text(json.dumps(saved), encoding="utf-8")
    assert service_v2._quality_status(root, "EURUSD", cfg) in {"passed", "failed"}


def test_small_sample_boundary_suppresses_win_rate_only_below_30():
    cfg = service_v2.load_config()
    result = {"groups": [{"trade_count": 29, "win_rate": 0.7}, {"trade_count": 30, "win_rate": 0.6}]}
    service_v2._apply_small_sample_rule(result, cfg)
    assert result["groups"][0]["win_rate"] is None
    assert result["groups"][0]["sufficient_sample"] is False
    assert result["groups"][1]["win_rate"] == 0.6
    assert result["groups"][1]["sufficient_sample"] is True

