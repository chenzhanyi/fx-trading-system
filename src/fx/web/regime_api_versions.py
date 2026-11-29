"""Read-only router for frozen and newly versioned regime artifacts."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import yaml

from ..regime.service import canonical_hash, load_config
from .regime_api import status as legacy_status

ROOT = Path(__file__).resolve().parents[3]
CONFIGS = {"v3": ROOT / "config/regime_v3.yaml", "v-final": ROOT / "config/regime_final.yaml"}
DEFAULT_CONFIG = ROOT / "config/regime_default.yaml"


_SHA_CACHE: dict[tuple[str, int, int, int], str] = {}


def _sha(path: Path) -> str:
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if key not in _SHA_CACHE:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        _SHA_CACHE[key] = digest.hexdigest()
    return _SHA_CACHE[key]


def _manifest(directory: Path, rules_hash: str, ruleset_id: str, interval: dict,
              schema_version: int, version: str, years: set[int], symbol: str,
              timeframe: str, code_hashes: dict | None, tzdb: dict | None) -> dict | None:
    path = directory / "manifest.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "invalid_manifest", "years": []}
    if (obj.get("schema_version") != schema_version or obj.get("version") != version
            or obj.get("symbol") != symbol or obj.get("timeframe") != timeframe
            or obj.get("ruleset_id") != ruleset_id or obj.get("interval") != interval
            or obj.get("rules_hash") != rules_hash or not code_hashes
            or obj.get("code_hashes") != code_hashes or obj.get("tzdb") != tzdb):
        return {"state": "stale", "rules_hash": obj.get("rules_hash"), "years": []}
    found, seen = [], set()
    for row in obj.get("output_files", []):
        year, name = row.get("year"), row.get("name")
        if not isinstance(year, int) or year not in years or year in seen or name != f"{year}.parquet":
            return {"state": "invalid_manifest", "rules_hash": obj.get("rules_hash"), "years": []}
        file = directory / name
        if (file.is_symlink() or not file.is_file() or _sha(file) != row.get("file_sha256")
                or not isinstance(row.get("rows"), int)):
            return {"state": "stale", "rules_hash": obj.get("rules_hash"), "years": []}
        seen.add(year)
        found.append(year)
    try:
        source_files = obj.get("input_m1_files")
        if (not isinstance(source_files, list)
                or any(not isinstance(x, dict) or x.get("year") not in years
                       or x.get("name") != f"{x.get('year')}.parquet" for x in source_files)
                or obj.get("input_m1_sha256") != canonical_hash(source_files)):
            return {"state": "invalid_manifest", "rules_hash": rules_hash, "years": []}
    except (TypeError, ValueError):
        return {"state": "invalid_manifest", "rules_hash": rules_hash, "years": []}
    return {"state": "ready", "rules_hash": rules_hash, "rows": obj.get("rows", 0),
            "years": sorted(found), "timeframe": obj.get("timeframe"), "symbol": obj.get("symbol")}


def _generic_status(version: str, config_file: Path, strategies_dir: str | Path | None,
                    *, output_root: str | Path | None = None) -> tuple[int, dict]:
    try:
        cfg = load_config(config_file)
    except (OSError, ValueError) as exc:
        return 500, {"error": f"無法讀取市況配置：{exc}"}
    rules_hash = canonical_hash(cfg)
    interval = cfg.get("scope", {}).get("label_interval", {})
    out = Path(output_root) if output_root is not None else ROOT / cfg.get("output", {}).get("directory", f"reports/regime/{version}")
    years = set(cfg.get("output", {}).get("years", []))
    code_hashes = None
    tzdb = None
    try:
        from ..regime.service_v3 import _code_hashes, _tzdb_fingerprint
        code_hashes, tzdb = _code_hashes(), _tzdb_fingerprint()
    except (ImportError, AttributeError, OSError):
        code_hashes, tzdb = None, None
    symbols = {}
    for symbol in cfg.get("scope", {}).get("symbols", []):
        timeframes = list(dict.fromkeys([*cfg.get("scope", {}).get("timeframes", []), "H4"]))
        symbols[symbol] = {tf: _manifest(out / symbol / tf, rules_hash, cfg.get("ruleset_id"), interval,
                                          cfg.get("schema_version"), version, years, symbol, tf, code_hashes, tzdb)
                           for tf in timeframes}
    quality_reports = {}
    quality_status = "missing"
    qdir = out / "quality"
    states = []
    for symbol in cfg.get("scope", {}).get("symbols", []):
        qpath = qdir / f"{symbol}.json"
        try:
            if qpath.is_symlink() or not qpath.is_file():
                raise ValueError("missing")
            q = json.loads(qpath.read_text(encoding="utf-8"))
            if any((symbols.get(symbol, {}).get(tf) or {}).get("state") != "ready" for tf in ("M1", "M15", "H4")):
                raise ValueError("label manifest invalid or stale")
            expected_gates = ({"future_trend_separation", "h4_median_quadrant_run", "m15_quadrant_occupancy"}
                              if version == "v3" else {"artifact_integrity"})
            if (q.get("schema_version") != cfg.get("schema_version") or q.get("version") != version
                    or q.get("ruleset_id") != cfg.get("ruleset_id") or q.get("rules_hash") != rules_hash
                    or q.get("symbol") != symbol or q.get("interval") != interval
                    or not isinstance(q.get("passed"), bool)
                    or not isinstance(q.get("gates"), dict)
                    or set(q["gates"]) != expected_gates
                    or not all(isinstance(v, bool) for v in q["gates"].values())
                    or not isinstance(q.get("gate_reasons"), dict)
                    or set(q["gate_reasons"]) != expected_gates
                    or q["passed"] != all(q["gates"].values())):
                raise ValueError("stale/invalid")
            for tf, key in (("M1", "input_m1_manifest_sha256"),
                            ("M15", "input_label_manifest_sha256"),
                            ("H4", "context_manifest_sha256")):
                mp = out / symbol / tf / "manifest.json"
                if mp.is_symlink() or not mp.is_file() or q.get(key) != hashlib.sha256(mp.read_bytes()).hexdigest():
                    raise ValueError("manifest mismatch")
            input_m1_files = json.loads((out / symbol / "M1" / "manifest.json").read_text(encoding="utf-8")).get("input_m1_files", [])
            if (q.get("tzdb") != tzdb or q.get("input_m1_sha256") != canonical_hash(input_m1_files)):
                raise ValueError("code hash mismatch")
            states.append("passed" if q["passed"] else "failed")
            quality_reports[symbol] = q
        except (OSError, ValueError, TypeError):
            states.append("missing")
    quality_status = ("passed" if states and all(s == "passed" for s in states) else
                      "failed" if "failed" in states else "missing")
    reports, stale_count, unavailable = [], 0, []
    reports_dir = out / "strategy_reports"
    strategy_root = Path(strategies_dir) if strategies_dir is not None else ROOT / "strategies"
    if reports_dir.is_dir() and not reports_dir.is_symlink():
        for path in sorted(reports_dir.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
                if (report.get("rules_hash") != rules_hash or report.get("ruleset_id") != cfg.get("ruleset_id")
                        or report.get("version") != version):
                    stale_count += 1
                    continue
                symbol, timeframe = report.get("symbol"), report.get("timeframe")
                label_manifest = out / str(symbol) / str(timeframe) / "manifest.json"
                if (symbol not in symbols or timeframe not in symbols[symbol]
                        or not symbols[symbol][timeframe] or symbols[symbol][timeframe].get("state") != "ready"
                        or report.get("label_manifest_sha256") != _sha(label_manifest)
                        or not isinstance(report.get("frozen_strategy"), dict)
                        or not isinstance(report.get("run_spec_key"), str)
                        or not re.fullmatch(r"[a-f0-9]{64}", str(report.get("trade_cache_identity_sha256", "")))):
                    stale_count += 1
                    continue
                strategy_dir = strategy_root / path.stem
                if (not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", path.stem)
                        or strategy_dir.is_symlink() or not strategy_dir.is_dir()):
                    stale_count += 1
                    continue
                try:
                    from ..screen import core as screen_core
                    from ..regime.service import _frozen_strategy_identity
                    try:
                        target = screen_core.load_target(strategy_dir)
                    except screen_core.ScreenRefused as exc:
                        unavailable.append({"strategy": path.stem, "reason": str(exc)})
                        continue
                    if _frozen_strategy_identity(target) != report.get("frozen_strategy"):
                        stale_count += 1
                        continue
                except (OSError, ValueError, RuntimeError, KeyError):
                    stale_count += 1
                    continue
                groups = []
                for group in report.get("groups", []):
                    item = dict(group)
                    enough = isinstance(item.get("trade_count"), (int, float)) and item["trade_count"] >= 30
                    item["sufficient_sample"] = enough
                    if not enough:
                        item["win_rate"] = None
                    groups.append(item)
                reports.append({"strategy": path.stem, "symbol": report.get("symbol"),
                                "timeframe": report.get("timeframe"), "range": report.get("range"),
                                "version": version, "groups": groups})
            except (OSError, ValueError, TypeError):
                continue
    return 200, {"version": version, "enabled": bool(cfg.get("enabled")),
                 "report_enabled": bool(cfg.get("report", {}).get("enabled")),
                 "ruleset_id": cfg.get("ruleset_id"), "rules_hash": rules_hash,
                 "interval": interval, "holdout": {"start": "2024-01-01T00:00:00Z", "read": False},
                 "symbols": symbols, "quality_status": quality_status,
                 "quality_reports": quality_reports, "reports": reports,
                 "stale_report_count": stale_count,
                 "unavailable_reports": unavailable,
                 "trend_retired": version == "v-final",
                 "default_version": _configured_default()}


def _configured_default() -> str:
    """Use a committed default policy; never revive trend after retirement."""
    try:
        policy = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8")) or {}
        version = policy.get("default_version")
        if policy.get("trend_retired") and version == "v-final":
            return "v-final"
        if version not in {"v3", "v-final"} or not policy.get("trend_retired"):
            return "v1"
        # A committed retirement decision is permanent. Missing artifacts stay visible
        # as unavailable v-final; they must never restore the trend-based default.
        return version
    except (OSError, ValueError, TypeError):
        pass
    return "v1"


def status(*, version: str = "default", strategies_dir: str | Path | None = None,
           config_path: str | Path | None = None, output_root: str | Path | None = None) -> tuple[int, dict]:
    """Route versions without mutating or recomputing any artifacts."""
    if version == "default":
        version = _configured_default()
    if version in {"v1", "v2"}:
        return legacy_status(version=version, strategies_dir=strategies_dir,
                             config_path=config_path, output_root=output_root)
    if version not in CONFIGS:
        return 400, {"error": "version 僅接受 default、v1、v2、v3 或 v-final"}
    cfg = Path(config_path) if config_path is not None else CONFIGS[version]
    return _generic_status(version, cfg, strategies_dir, output_root=output_root)
