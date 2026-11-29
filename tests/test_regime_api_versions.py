from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml

from fx.regime.service import canonical_hash
from fx.regime import service_v3
from fx.web import regime_api_versions as api


def _artifacts(tmp_path: Path, version="v3"):
    source_cfg = Path(__file__).parents[1] / "config" / ("regime_v3.yaml" if version == "v3" else "regime_final.yaml")
    cfg = yaml.safe_load(source_cfg.read_text(encoding="utf-8"))
    config = tmp_path / f"{version}.yaml"
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    root = tmp_path / "artifacts"
    data_files = [{"year": 2015, "name": "2015.parquet", "sha256": "a" * 64}]
    for symbol in cfg["scope"]["symbols"]:
        for tf in ("M1", "M15", "H4"):
            folder = root / symbol / tf
            folder.mkdir(parents=True)
            output = folder / "2015.parquet"
            output.write_bytes(b"synthetic fixture only")
            raw = {
                "schema_version": cfg["schema_version"], "version": version,
                "ruleset_id": cfg["ruleset_id"], "rules_hash": canonical_hash(cfg),
                "symbol": symbol, "timeframe": tf, "interval": cfg["scope"]["label_interval"],
                "input_m1_files": data_files,
                "input_m1_sha256": canonical_hash(data_files),
                "code_hashes": service_v3._code_hashes(), "tzdb": service_v3._tzdb_fingerprint(),
                "output_files": [{"year": 2015, "name": "2015.parquet", "rows": 1,
                                  "file_sha256": hashlib.sha256(output.read_bytes()).hexdigest()}],
                "rows": 1,
            }
            (folder / "manifest.json").write_text(json.dumps(raw), encoding="utf-8")
    return config, root, cfg


def test_default_before_retirement_remains_v1(tmp_path, monkeypatch):
    policy = tmp_path / "default.yaml"
    policy.write_text("default_version: v3\ntrend_retired: false\n")
    monkeypatch.setattr(api, "DEFAULT_CONFIG", policy)
    assert api._configured_default() == "v1"


def test_permanent_retirement_keeps_vfinal_default_even_when_artifacts_missing(tmp_path, monkeypatch):
    policy = tmp_path / "default.yaml"
    missing_config = tmp_path / "missing-regime-final.yaml"
    policy.write_text("default_version: v-final\ntrend_retired: true\ndecision: synthetic fixture\n")
    monkeypatch.setattr(api, "DEFAULT_CONFIG", policy)
    monkeypatch.setattr(api, "CONFIGS", {"v3": tmp_path / "v3.yaml", "v-final": missing_config})
    assert api._configured_default() == "v-final"
    code, body = api.status(version="default")
    assert code == 500
    assert missing_config.name in body["error"]


def test_new_version_status_rejects_missing_or_corrupt_output_hash(tmp_path):
    config, root, cfg = _artifacts(tmp_path)
    code, body = api.status(version="v3", config_path=config, output_root=root)
    assert code == 200
    assert body["symbols"]["EURUSD"]["M1"]["state"] == "ready"
    target = root / "EURUSD" / "M1" / "2015.parquet"
    target.write_bytes(b"changed synthetic fixture")
    code, body = api.status(version="v3", config_path=config, output_root=root)
    assert code == 200
    assert body["symbols"]["EURUSD"]["M1"]["state"] == "stale"


def test_new_version_status_rejects_manifest_code_hash_drift(tmp_path):
    config, root, _ = _artifacts(tmp_path)
    manifest = root / "EURUSD" / "M1" / "manifest.json"
    doc = json.loads(manifest.read_text())
    doc["code_hashes"] = {"wrong": "hash"}
    manifest.write_text(json.dumps(doc))
    code, body = api.status(version="v3", config_path=config, output_root=root)
    assert code == 200
    assert body["symbols"]["EURUSD"]["M1"]["state"] == "stale"


def test_quality_status_requires_all_bound_manifests_to_be_current(tmp_path):
    config, root, cfg = _artifacts(tmp_path)
    qdir = root / "quality"
    qdir.mkdir()
    for symbol in cfg["scope"]["symbols"]:
        hashes = {tf: hashlib.sha256((root / symbol / tf / "manifest.json").read_bytes()).hexdigest()
                  for tf in ("M1", "M15", "H4")}
        data = {
            "schema_version": cfg["schema_version"], "version": "v3", "ruleset_id": cfg["ruleset_id"],
            "rules_hash": canonical_hash(cfg), "symbol": symbol, "interval": cfg["scope"]["label_interval"],
            "passed": True,
            "gates": {"future_trend_separation": True, "h4_median_quadrant_run": True,
                      "m15_quadrant_occupancy": True},
            "gate_reasons": {"future_trend_separation": "fixture", "h4_median_quadrant_run": "fixture",
                             "m15_quadrant_occupancy": "fixture"},
            "input_m1_manifest_sha256": hashes["M1"], "input_label_manifest_sha256": hashes["M15"],
            "context_manifest_sha256": hashes["H4"], "input_m1_sha256": canonical_hash([{"year": 2015,
                "name": "2015.parquet", "sha256": "a" * 64}]), "tzdb": service_v3._tzdb_fingerprint(),
            "future_metrics": {"mean_ratio": 1.2, "mann_whitney_auc": 0.6, "strong_count": 240, "weak_count": 220},
            "segment_length": {"median_bars": 3},
            "v2_null_comparison": {"M15": {"status": "matched", "timestamp_count": 2,
                "v2_null_count": 1, "new_null_count": 0, "v2_null_fraction": .5, "new_null_fraction": 0}},
        }
        (qdir / f"{symbol}.json").write_text(json.dumps(data), encoding="utf-8")
    code, body = api.status(version="v3", config_path=config, output_root=root)
    assert code == 200 and body["quality_status"] == "passed"
    bad = root / "EURUSD" / "H4" / "manifest.json"
    manifest = json.loads(bad.read_text())
    manifest["code_hashes"] = {"changed": "synthetic"}
    bad.write_text(json.dumps(manifest), encoding="utf-8")
    code, body = api.status(version="v3", config_path=config, output_root=root)
    assert code == 200 and body["quality_status"] == "missing"
    assert "EURUSD" not in body["quality_reports"]


def test_unqualified_strategy_is_marked_unavailable_not_500(tmp_path, monkeypatch):
    from fx.screen import core as screen_core
    config, root, cfg = _artifacts(tmp_path)
    symbol = cfg["scope"]["symbols"][0]
    tf = cfg["scope"]["timeframes"][0]
    sdir = tmp_path / "strategies"
    (sdir / "bad_one").mkdir(parents=True)
    reports = root / "strategy_reports"
    reports.mkdir()
    manifest = root / symbol / tf / "manifest.json"
    (reports / "bad_one.json").write_text(json.dumps({
        "rules_hash": canonical_hash(cfg), "ruleset_id": cfg["ruleset_id"], "version": "v3",
        "symbol": symbol, "timeframe": tf,
        "label_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "frozen_strategy": {}, "run_spec_key": "k", "trade_cache_identity_sha256": "a" * 64,
        "groups": []}), encoding="utf-8")

    def refuse(*a, **k):
        raise screen_core.ScreenRefused("凍結後依賴代碼已改動")
    monkeypatch.setattr(screen_core, "load_target", refuse)
    code, body = api.status(version="v3", config_path=config, output_root=root, strategies_dir=sdir)
    assert code == 200
    assert body["unavailable_reports"] == [{"strategy": "bad_one", "reason": "凍結後依賴代碼已改動"}]
    assert body["reports"] == []
