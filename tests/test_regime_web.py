from __future__ import annotations

import json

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
