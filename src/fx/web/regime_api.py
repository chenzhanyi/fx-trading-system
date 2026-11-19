"""Read-only console API for the precomputed regime-label/report artifacts."""
from __future__ import annotations

import json
import hashlib
import re
from pathlib import Path

import pandas as pd

from ..regime.service import DEFAULT_CONFIG, canonical_hash, load_config

CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
MAX_OUTPUT_END = "2024-01-01T00:00:00Z"
V2_CONFIG = Path(__file__).resolve().parents[3] / "config" / "regime_v2.yaml"


def _safe_manifest(directory: Path, expected_hash: str, allowed_years: set[int]) -> dict | None:
    path = directory / "manifest.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if obj.get("rules_hash") != expected_hash:
        return {"state": "stale", "rules_hash": obj.get("rules_hash"), "years": []}
    years = []
    seen = set()
    for row in obj.get("output_files", []):
        year, name = row.get("year"), row.get("name")
        if not isinstance(year, int) or year not in allowed_years or year in seen or name != f"{year}.parquet":
            return {"state": "invalid_manifest", "rules_hash": obj.get("rules_hash"), "years": []}
        seen.add(year)
        years.append(year)
    return {"state": "ready", "rules_hash": expected_hash, "rows": obj.get("rows", 0),
            "years": sorted(years), "timeframe": obj.get("timeframe"), "symbol": obj.get("symbol")}


def status(*, config_path: str | Path | None = None, output_root: str | Path | None = None,
           strategies_dir: str | Path | None = None, version: str = "v1") -> tuple[int, dict]:
    """Summarize existing artifacts only; this endpoint never computes labels or backtests."""
    if version not in {"v1", "v2"}:
        return 400, {"error": "version 僅接受 v1 或 v2"}
    config_file = (Path(config_path) if config_path is not None else
                   (V2_CONFIG if version == "v2" else DEFAULT_CONFIG))
    try:
        config = load_config(config_file)
    except (OSError, ValueError) as exc:
        return 500, {"error": f"無法讀取市況配置：{exc}"}
    interval = config.get("scope", {}).get("label_interval", {})
    end = interval.get("end_exclusive")
    try:
        end_ts = pd.Timestamp(end)
        end_ts = end_ts.tz_localize("UTC") if end_ts.tzinfo is None else end_ts.tz_convert("UTC")
        start_ts = pd.Timestamp(interval.get("start"))
        start_ts = start_ts.tz_localize("UTC") if start_ts.tzinfo is None else start_ts.tz_convert("UTC")
    except (TypeError, ValueError):
        return 409, {"error": "市況配置的標籤日期無效，拒絕讀取"}
    if end is None or end_ts > pd.Timestamp(MAX_OUTPUT_END) or start_ts != pd.Timestamp("2015-01-01T00:00:00Z"):
        return 409, {"error": "市況輸出範圍超出 2024-01-01 UTC，拒絕讀取"}
    if version == "v2" and end_ts != pd.Timestamp("2021-01-01T00:00:00Z"):
        return 409, {"error": "v2 市況輸出僅允許 2015–2020 六年範圍"}
    root = Path(output_root) if output_root is not None else config_file.parent.parent / config["output"]["directory"]
    rules_hash = canonical_hash(config)
    start_year = int(str(interval["start"])[:4])
    end_year = int(str(end)[:4])
    allowed_years = set(range(start_year, end_year))
    symbols = {}
    for symbol in config.get("scope", {}).get("symbols", []):
        symbols[symbol] = {}
        for timeframe in config.get("scope", {}).get("timeframes", []):
            symbols[symbol][timeframe] = _safe_manifest(root / symbol / timeframe, rules_hash, allowed_years)

    reports = []
    stale_report_count = 0
    reports_dir = root / "strategy_reports"
    quality_status = "not_applicable"
    quality_reports = {}
    if version == "v2":
        # Acceptance is based on a matching, finalized quality artifact. Missing or
        # stale evidence remains pending; a failed artifact can never be presented as accepted.
        states = []
        quality_dir = root / "quality"
        for symbol in config.get("scope", {}).get("symbols", []):
            quality_file = quality_dir / f"{symbol}.json"
            try:
                if quality_file.is_symlink() or not quality_file.is_file():
                    raise ValueError("missing")
                quality = json.loads(quality_file.read_text(encoding="utf-8"))
                expected_interval = config.get("scope", {}).get("label_interval")
                actual_interval = quality.get("interval")
                gates = quality.get("gates")
                valid_gates = (isinstance(gates, dict) and bool(gates)
                               and all(isinstance(value, bool) for value in gates.values()))
                if (quality.get("schema_version") != 2 or quality.get("version") != "v2"
                        or quality.get("ruleset_id") != config.get("ruleset_id")
                        or quality.get("rules_hash") != rules_hash or quality.get("symbol") != symbol
                        or actual_interval != expected_interval or not isinstance(quality.get("passed"), bool)
                        or not valid_gates or quality["passed"] != all(gates.values())):
                    raise ValueError("stale/invalid")
                # A completed quality report must bind all three input manifests by raw-byte hash.
                for tf, field in (("M1", "input_m1_manifest_sha256"),
                                  ("M15", "input_label_manifest_sha256"),
                                  ("H4", "context_manifest_sha256")):
                    manifest_path = root / symbol / tf / "manifest.json"
                    if manifest_path.is_symlink() or not manifest_path.is_file():
                        raise ValueError("missing manifest")
                    expected_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
                    if quality.get(field) != expected_digest:
                        raise ValueError("manifest mismatch")
                future = quality.get("future_metrics", {})
                segment = quality.get("segment_length", {})
                occupancy = quality.get("quadrant_occupancy", {})
                fractions = occupancy.get("fractions", {}) if isinstance(occupancy, dict) else {}
                expected_quadrants = config.get("quadrants", {}).get("labels", [])
                if (not isinstance(future, dict) or not isinstance(segment, dict)
                        or not isinstance(fractions, dict)
                        or any(q not in fractions for q in expected_quadrants)):
                    raise ValueError("missing quality metrics")
                states.append("passed" if quality["passed"] else "failed")
                quality_reports[symbol] = {
                    "symbol": symbol, "passed": quality["passed"], "gates": dict(gates),
                    "future_metrics": {k: future.get(k) for k in
                                       ("strong_count", "weak_count", "strong_mean", "weak_mean", "mean_ratio", "mean_difference")},
                    "h4_median_quadrant_run_bars": segment.get("median_bars"),
                    "quadrant_occupancy": {q: fractions.get(q) for q in expected_quadrants},
                    "nonnull_quadrant_count": occupancy.get("nonnull_count"),
                }
            except (OSError, ValueError, TypeError):
                quality_reports.pop(symbol, None)
                states.append("missing")
        quality_status = ("passed" if states and all(s == "passed" for s in states) else
                          "failed" if "failed" in states else "missing")
    strategy_root = Path(strategies_dir) if strategies_dir is not None else None
    if reports_dir.is_dir() and not reports_dir.is_symlink():
        for path in sorted(reports_dir.glob("*.json")):
            code = path.stem
            if not CODE_RE.fullmatch(code) or path.is_symlink():
                continue
            if strategy_root is not None and (strategy_root / code).is_symlink():
                continue
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
                if report.get("rules_hash") != rules_hash:
                    stale_report_count += 1
                    continue
                if version == "v2" and report.get("version") != "v2":
                    continue
                report_range = report.get("range")
                if not isinstance(report_range, list) or len(report_range) != 2:
                    continue
                report_start, report_end = (pd.Timestamp(v) for v in report_range)
                report_start = report_start.tz_localize("UTC") if report_start.tzinfo is None else report_start.tz_convert("UTC")
                report_end = report_end.tz_localize("UTC") if report_end.tzinfo is None else report_end.tz_convert("UTC")
                if report_start < start_ts or report_start >= report_end or report_end > end_ts:
                    continue
                groups = []
                for group in report.get("groups", []):
                    item = dict(group)
                    count = item.get("trade_count", 0)
                    enough = isinstance(count, (int, float)) and count >= 30
                    item["sufficient_sample"] = enough
                    if not enough:
                        item["win_rate"] = None
                    groups.append(item)
                reports.append({"strategy": code, "symbol": report.get("symbol"),
                                "timeframe": report.get("timeframe"), "range": report.get("range"),
                                "version": version, "quality_status": quality_status,
                                "trade_count": report.get("trade_count"), "groups": groups})
            except (OSError, ValueError, TypeError, IndexError):
                continue
    return 200, {"version": version, "quality_status": quality_status,
                 "quality_reports": quality_reports,
                 "enabled": bool(config.get("enabled")),
                 "report_enabled": bool(config.get("report", {}).get("enabled")),
                 "ruleset_id": config.get("ruleset_id"), "rules_hash": rules_hash,
                 "interval": interval, "holdout": {"start": MAX_OUTPUT_END, "read": False},
                 "symbols": symbols, "reports": reports, "stale_report_count": stale_report_count}
