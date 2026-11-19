from __future__ import annotations

import json
import hashlib
from pathlib import Path

import yaml

from fx.regime.service import canonical_hash, load_config
from fx.web.regime_api import status


def test_regime_status_is_read_only_and_reports_artifact_coverage(tmp_path):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    cfg = load_config()
    cfg["enabled"] = False
    cfg.setdefault("report", {})["enabled"] = False
    config_file = repo / "config" / "regime.yaml"
    config_file.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    output = tmp_path / "outputs"
    manifest_dir = output / "EURUSD" / "M1"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(json.dumps({
        "rules_hash": canonical_hash(cfg), "symbol": "EURUSD", "timeframe": "M1", "rows": 42,
        "output_files": [{"year": 2015, "name": "2015.parquet"},
                         {"year": 2023, "name": "2023.parquet"}],
    }), encoding="utf-8")
    reports_dir = output / "strategy_reports"
    reports_dir.mkdir()
    (reports_dir / "fixture_1.json").write_text(json.dumps({
        "rules_hash": canonical_hash(cfg),
        "symbol": "EURUSD", "timeframe": "M1", "range": ["2015-01-01T00:00:00Z", "2021-01-01T00:00:00Z"],
        "trade_count": 5, "groups": [],
    }), encoding="utf-8")
    (reports_dir / "old_report.json").write_text(json.dumps({
        "rules_hash": "old-hash", "range": ["2015-01-01T00:00:00Z", "2021-01-01T00:00:00Z"],
    }), encoding="utf-8")
    (reports_dir / "holdout.json").write_text(json.dumps({
        "rules_hash": canonical_hash(cfg),
        "range": ["2015-01-01T00:00:00Z", "2025-01-01T00:00:00Z"],
    }), encoding="utf-8")

    code, body = status(config_path=config_file, output_root=output)
    assert code == 200
    assert body["enabled"] is False
    assert body["report_enabled"] is False
    assert body["holdout"]["read"] is False
    assert body["symbols"]["EURUSD"]["M1"]["years"] == [2015, 2023]
    assert [row["strategy"] for row in body["reports"]] == ["fixture_1"]
    assert body["stale_report_count"] == 1


def test_regime_status_refuses_config_that_extends_past_exclusive_end(tmp_path):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    cfg = load_config()
    cfg["scope"]["label_interval"]["end_exclusive"] = "2025-01-01T00:00:00Z"
    config_file = repo / "config" / "regime.yaml"
    config_file.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    code, body = status(config_path=config_file, output_root=tmp_path / "output")
    assert code == 409
    assert "超出 2024" in body["error"]


def test_regime_version_allowlist_and_v2_six_year_scope(tmp_path):
    code, body = status(version="v9")
    assert code == 400
    assert "v1 或 v2" in body["error"]

    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    cfg = load_config(Path(__file__).parents[1] / "config" / "regime_v2.yaml")
    config_file = repo / "config" / "regime_v2.yaml"
    config_file.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    output = tmp_path / "outputs"
    manifest_dir = output / "EURUSD" / "M1"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(json.dumps({
        "rules_hash": canonical_hash(cfg), "symbol": "EURUSD", "timeframe": "M1", "rows": 12,
        "output_files": [{"year": y, "name": f"{y}.parquet"} for y in range(2015, 2022)],
    }), encoding="utf-8")
    code, body = status(version="v2", config_path=config_file, output_root=output)
    assert code == 200
    assert body["version"] == "v2"
    assert body["interval"]["end_exclusive"] == "2021-01-01T00:00:00Z"
    assert body["symbols"]["EURUSD"]["M1"]["state"] == "invalid_manifest"
    assert body["quality_status"] == "missing"


def test_regime_small_sample_masking_is_read_only_at_29_and_30(tmp_path):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    cfg = load_config()
    config_file = repo / "config" / "regime.yaml"
    config_file.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    output = tmp_path / "outputs"
    reports_dir = output / "strategy_reports"
    reports_dir.mkdir(parents=True)
    raw_groups = [
        {"quadrant": "trend_strong_volatility_high", "trade_count": 29, "win_rate": 0.9},
        {"quadrant": "trend_weak_volatility_low", "trade_count": 30, "win_rate": 0.6},
    ]
    report_path = reports_dir / "fixture_1.json"
    report_path.write_text(json.dumps({
        "rules_hash": canonical_hash(cfg), "symbol": "EURUSD", "timeframe": "M1",
        "range": ["2015-01-01T00:00:00Z", "2021-01-01T00:00:00Z"], "groups": raw_groups,
    }), encoding="utf-8")

    code, body = status(config_path=config_file, output_root=output)
    assert code == 200
    groups = body["reports"][0]["groups"]
    assert groups[0]["sufficient_sample"] is False and groups[0]["win_rate"] is None
    assert groups[1]["sufficient_sample"] is True and groups[1]["win_rate"] == 0.6
    assert json.loads(report_path.read_text(encoding="utf-8"))["groups"] == raw_groups


def test_v2_quality_requires_per_symbol_range_gates_and_bound_manifests(tmp_path):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    cfg = load_config(Path(__file__).parents[1] / "config" / "regime_v2.yaml")
    config_file = repo / "config" / "regime_v2.yaml"
    config_file.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    output = tmp_path / "outputs"
    quality_dir = output / "quality"
    quality_dir.mkdir(parents=True)
    for symbol in cfg["scope"]["symbols"]:
        hashes = {}
        for timeframe in ("M1", "M15", "H4"):
            manifest_dir = output / symbol / timeframe
            manifest_dir.mkdir(parents=True)
            raw = json.dumps({"symbol": symbol, "timeframe": timeframe}, separators=(",", ":")).encode()
            (manifest_dir / "manifest.json").write_bytes(raw)
            hashes[timeframe] = hashlib.sha256(raw).hexdigest()
        quality = {
            "schema_version": 2, "version": "v2", "ruleset_id": cfg["ruleset_id"], "rules_hash": canonical_hash(cfg),
            "symbol": symbol, "interval": cfg["scope"]["label_interval"],
            "passed": True, "gates": {"trend": True, "segments": True, "occupancy": True},
            "input_m1_manifest_sha256": hashes["M1"], "input_label_manifest_sha256": hashes["M15"],
            "context_manifest_sha256": hashes["H4"],
            "future_metrics": {"strong_count": 240, "weak_count": 260, "strong_mean": 0.3,
                               "weak_mean": 0.2, "mean_ratio": 1.5, "mean_difference": 0.1},
            "segment_length": {"median_bars": 3, "all_run_lengths_bars": [1, 2, 3]},
            "quadrant_occupancy": {"nonnull_count": 900, "fractions": {q: 0.25 for q in cfg["quadrants"]["labels"]}},
        }
        (quality_dir / f"{symbol}.json").write_text(json.dumps(quality), encoding="utf-8")

    code, body = status(version="v2", config_path=config_file, output_root=output)
    assert code == 200 and body["quality_status"] == "passed"
    summary = body["quality_reports"]["EURUSD"]
    assert summary["future_metrics"]["mean_ratio"] == 1.5
    assert summary["h4_median_quadrant_run_bars"] == 3
    assert summary["quadrant_occupancy"]["trend_strong_volatility_high"] == 0.25
    assert "all_run_lengths_bars" not in summary
    (quality_dir / "EURUSD.json").write_text(json.dumps({"schema_version": 2, "rules_hash": canonical_hash(cfg)}), encoding="utf-8")
    code, body = status(version="v2", config_path=config_file, output_root=output)
    assert code == 200 and body["quality_status"] == "missing"
