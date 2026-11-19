"""Isolated, six-year v2 regime services. Importing this module performs no I/O."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pandas as pd
import yaml

from ..data import config as data_config
from ..data import store
from . import service as v1_service

DEFAULT_CONFIG = data_config.ROOT / "config" / "regime_v2.yaml"
DEFAULT_ROOT = data_config.ROOT / "reports" / "regime" / "v2"
START = pd.Timestamp("2015-01-01T00:00:00Z")
END = pd.Timestamp("2021-01-01T00:00:00Z")
YEARS = tuple(range(2015, 2021))


def load_config(path=None):
    p = Path(path) if path is not None else DEFAULT_CONFIG
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("regime v2 config must be a mapping")
    _validate_scope(cfg)
    committed_cfg = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    if _json_hash(cfg) != _json_hash(committed_cfg):
        raise ValueError("v2 runtime config must match the precommitted config/regime_v2.yaml")
    return cfg


def _validate_scope(cfg):
    scope = cfg.get("scope", {})
    if (cfg.get("schema_version") != 2 or scope.get("symbols") != ["EURUSD", "XAUUSD"] or
            scope.get("timeframes") != ["M1", "M15"] or
            scope.get("input_years") != list(YEARS) or
            scope.get("label_interval") != {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2021-01-01T00:00:00Z"}):
        raise ValueError("v2 config scope differs from the precommitted 2015–2020 allowlist")
    if cfg.get("output", {}).get("directory") != "reports/regime/v2":
        raise ValueError("v2 output directory must remain reports/regime/v2")


def _root(output_root=None):
    root = Path(output_root).resolve() if output_root is not None else DEFAULT_ROOT.resolve()
    forbidden = (data_config.ROOT / "reports" / "regime" / "v1").resolve()
    if root == forbidden or forbidden in root.parents or root in forbidden.parents:
        raise ValueError("v2 output_root may not overlap the frozen v1 output tree")
    if root != DEFAULT_ROOT.resolve() and output_root is None:
        raise ValueError("invalid v2 output root")
    return root


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _json_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _tzdb_fingerprint():
    from .labels_v2 import tzdb_fingerprint
    return {"source": "IANA zoneinfo data", "sha256": tzdb_fingerprint()}


def _read_allowed_m1(symbol, data_dir):
    """Open only allowlisted files and discard out-of-window rows before feature code."""
    if symbol not in ("EURUSD", "XAUUSD"):
        raise ValueError("symbol is outside the v2 allowlist")
    directory = store.m1_dir(Path(data_dir), symbol)
    paths = [directory / f"{year}.parquet" for year in YEARS if (directory / f"{year}.parquet").is_file()]
    if not paths:
        raise RuntimeError(f"{symbol}: no M1 parquet files in the permitted 2015–2020 years")
    frames = [pd.read_parquet(path) for path in paths]
    m1 = pd.concat(frames, ignore_index=True)
    if "time" not in m1:
        raise ValueError("M1 input has no time column")
    m1["time"] = pd.to_datetime(m1["time"], utc=True)
    # Filter before handing data to any feature/label routine.
    m1 = m1.loc[(m1.time >= START) & (m1.time < END)].sort_values("time", kind="stable").reset_index(drop=True)
    hashes = [{"year": int(p.stem), "name": p.name, "sha256": _sha(p)} for p in paths]
    return m1, hashes


def _require_preregistration_committed():
    """Refuse real input access unless the exact config and protocol are in HEAD."""
    root = data_config.ROOT
    for relative in ("config/regime_v2.yaml", "docs/市況標記v2事前方案-2026-11-19.md"):
        path = root / relative
        try:
            committed = subprocess.check_output(["git", "show", f"HEAD:{relative}"], cwd=root)
            current = path.read_bytes()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError("v2 preregistration config and document must be committed before reading prices") from exc
        if current != committed:
            raise RuntimeError(f"v2 preregistration file differs from committed HEAD: {relative}")


def _modules():
    from . import labels_v2, quality_v2
    return labels_v2, quality_v2


def _code_hashes():
    here = Path(__file__).resolve().parent
    files = {f"regime/{name}": here / name for name in
             ("labels_v2.py", "quality_v2.py", "service_v2.py", "cli_versions.py")}
    files["data/resample.py"] = here.parent / "data" / "resample.py"
    return {name: _sha(path) for name, path in files.items() if path.is_file()}


def _write_frame(path, frame):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".parquet", dir=path.parent)
    os.close(fd)
    try:
        frame.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _persist_frame(root, symbol, timeframe, frame):
    directory = root / symbol / timeframe
    files = []
    if len(frame):
        frame = frame.copy()
        frame["utc_year"] = pd.to_datetime(frame["close_time"], utc=True).dt.year
        for year, part in frame.groupby("utc_year", sort=True):
            if int(year) not in YEARS:
                raise RuntimeError("v2 labels contain a UTC year outside 2015–2020")
            path = directory / f"{int(year)}.parquet"
            data = part.drop(columns="utc_year").reset_index(drop=True)
            _write_frame(path, data)
            files.append({"year": int(year), "name": path.name, "rows": len(data), "file_sha256": _sha(path)})
    return files


def _write_manifest(root, symbol, timeframe, cfg, input_files, output_files, rows, *, context_files=None):
    manifest = {"schema_version": 2, "version": "v2", "ruleset_id": cfg["ruleset_id"],
                "rules_hash": _json_hash(cfg), "symbol": symbol, "timeframe": timeframe,
                "interval": cfg["scope"]["label_interval"], "input_m1_files": input_files,
                "code_hashes": _code_hashes(), "tzdb": _tzdb_fingerprint(),
                "output_files": output_files, "rows": int(rows),
                "output_close_time_max_exclusive": cfg["scope"]["label_interval"]["end_exclusive"]}
    if context_files is not None:
        manifest["context_files"] = context_files
    _atomic_json(root / symbol / timeframe / "manifest.json", manifest)
    return manifest


def label_symbol(symbol, timeframe, *, config_path=None, data_dir=None, output_root=None, progress=print):
    cfg = load_config(config_path)
    if not cfg.get("enabled"):
        raise RuntimeError("regime v2 labeling is inactive")
    if symbol not in cfg["scope"]["symbols"] or timeframe not in ("M1", "M15"):
        raise ValueError("symbol/timeframe is outside the v2 scope")
    root = _root(output_root)
    _require_preregistration_committed()
    base = Path(data_dir) if data_dir is not None else data_config.data_dir()
    m1, input_files = _read_allowed_m1(symbol, base)
    labels_module, _ = _modules()
    source_id = v1_service._dataset_source_id(symbol)
    context = labels_module.build_context(m1, cfg, dataset_source_id=source_id)
    context_files = _persist_frame(root, symbol, "H4", context)
    label_frame = labels_module.build_labels(m1, timeframe, cfg, dataset_source_id=source_id, context=context)
    output_files = _persist_frame(root, symbol, timeframe, label_frame)
    _write_manifest(root, symbol, "H4", cfg, input_files, context_files, len(context))
    manifest = _write_manifest(root, symbol, timeframe, cfg, input_files, output_files, len(label_frame))
    progress(f"{symbol} {timeframe} v2: wrote {len(label_frame)} labels")
    return manifest


def _read_frame(root, symbol, timeframe, cfg):
    directory = root / symbol / timeframe
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    expected_code = _code_hashes()
    if (manifest.get("schema_version") != 2 or manifest.get("version") != "v2" or
            manifest.get("symbol") != symbol or manifest.get("timeframe") != timeframe or
            manifest.get("rules_hash") != _json_hash(cfg) or manifest.get("code_hashes") != expected_code or
            manifest.get("tzdb") != _tzdb_fingerprint()):
        raise RuntimeError("v2 manifest config hash/version mismatch")
    parts = []
    seen = set()
    entries = manifest.get("output_files", [])
    for row in entries:
        year, name = row.get("year"), row.get("name")
        if year not in YEARS or year in seen or name != f"{year}.parquet":
            raise RuntimeError("v2 manifest path/year is outside the 2015–2020 allowlist")
        seen.add(year)
        file = directory / name
        if not file.is_file() or _sha(file) != row.get("file_sha256"):
            raise RuntimeError("v2 label file missing or hash mismatch")
        part = pd.read_parquet(file)
        if "close_time" not in part or (len(part) and (((pd.to_datetime(part.close_time, utc=True) < START) |
                                                         (pd.to_datetime(part.close_time, utc=True) >= END) |
                                                         (pd.to_datetime(part.close_time, utc=True).dt.year != year)).any())):
            raise RuntimeError("v2 output contains rows outside [2015, 2021)")
        parts.append(part)
    return (pd.concat(parts, ignore_index=True).sort_values("close_time", kind="stable").reset_index(drop=True)
            if parts else pd.DataFrame()), manifest


def quality_report(symbol, *, config_path=None, output_root=None):
    cfg = load_config(config_path)
    if symbol not in cfg["scope"]["symbols"]:
        raise ValueError("symbol is outside the v2 scope")
    root = _root(output_root)
    context, context_manifest = _read_frame(root, symbol, "H4", cfg)
    labels, label_manifest = _read_frame(root, symbol, "M15", cfg)
    _, m1_manifest = _read_frame(root, symbol, "M1", cfg)
    _, quality_module = _modules()
    result = quality_module.evaluate_quality(context, labels, cfg, symbol)
    gates = result.get("gates")
    reasons = result.get("gate_reasons")
    if (not isinstance(result.get("passed"), bool) or not isinstance(gates, dict) or not gates or
            any(not isinstance(value, bool) for value in gates.values()) or not isinstance(reasons, dict) or
            set(reasons) != set(gates) or any(not isinstance(value, str) for value in reasons.values()) or
            result["passed"] != all(gates.values())):
        raise RuntimeError("quality evaluator must return boolean gates and a matching reason for every gate")
    result.update({"schema_version": 2, "version": "v2", "ruleset_id": cfg["ruleset_id"], "symbol": symbol,
                   "interval": cfg["scope"]["label_interval"],
                   "rules_hash": _json_hash(cfg), "input_label_manifest_sha256": _sha(root / symbol / "M15" / "manifest.json"),
                   "input_m1_manifest_sha256": _sha(root / symbol / "M1" / "manifest.json"),
                   "context_manifest_sha256": _sha(root / symbol / "H4" / "manifest.json"),
                   "label_manifest_rules_hash": label_manifest["rules_hash"],
                   "tzdb": label_manifest.get("tzdb")})
    path = root / "quality" / f"{symbol}.json"
    _atomic_json(path, result)
    result["output_path"] = str(path)
    return result


def _quality_status(root, symbol, cfg):
    path = root / "quality" / f"{symbol}.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        _read_frame(root, symbol, "M1", cfg)
        _, label_manifest = _read_frame(root, symbol, "M15", cfg)
        _, context_manifest = _read_frame(root, symbol, "H4", cfg)
        valid = (report.get("rules_hash") == _json_hash(cfg) and
                 report.get("schema_version") == 2 and report.get("version") == "v2" and
                 report.get("ruleset_id") == cfg["ruleset_id"] and report.get("symbol") == symbol and
                 report.get("interval") == cfg["scope"]["label_interval"] and
                 report.get("input_label_manifest_sha256") == _sha(root / symbol / "M15" / "manifest.json") and
                 report.get("input_m1_manifest_sha256") == _sha(root / symbol / "M1" / "manifest.json") and
                 report.get("context_manifest_sha256") == _sha(root / symbol / "H4" / "manifest.json") and
                 label_manifest.get("rules_hash") == context_manifest.get("rules_hash") and
                 isinstance(report.get("passed"), bool) and isinstance(report.get("gates"), dict) and
                 set(report["gates"]) == {"future_trend_separation", "h4_median_quadrant_run", "m15_quadrant_occupancy"} and
                 all(isinstance(value, bool) for value in report["gates"].values()) and
                 isinstance(report.get("gate_reasons"), dict) and
                 set(report["gate_reasons"]) == set(report["gates"]) and
                 all(isinstance(value, str) for value in report["gate_reasons"].values()) and
                 report["passed"] == all(report["gates"].values()))
        return ("passed" if report.get("passed") else "failed") if valid else "missing"
    except (OSError, ValueError, KeyError, RuntimeError):
        return "missing"


def _apply_small_sample_rule(result, cfg):
    minimum = int(cfg["report"]["minimum_group_trades"])
    for group in result.get("groups", []):
        sufficient = int(group.get("trade_count", 0)) >= minimum
        group["sufficient_sample"] = sufficient
        if not sufficient:
            group["win_rate"] = None
            group["small_sample_label"] = cfg["report"]["small_sample"]["label"]
    result["small_sample_minimum"] = minimum
    result["win_rate_sorting"] = False
    return result


def report_strategy(strategy, *, config_path=None, output_root=None, progress=print):
    cfg = load_config(config_path)
    root = _root(output_root)
    # Require both price-only quality reports before opening any strategy file.
    statuses = {sym: _quality_status(root, sym, cfg) for sym in cfg["scope"]["symbols"]}
    if "missing" in statuses.values():
        raise RuntimeError("price-only v2 quality reports for both allowlisted symbols must be completed before strategy access")
    # Strategy identity is only inspected after the quality stage is complete.
    from ..strategies.loader import CODE_RE
    if not CODE_RE.fullmatch(strategy or ""):
        raise ValueError("strategy must be a single frozen strategy code")
    strategy_dir = data_config.ROOT / "strategies" / strategy
    if not strategy_dir.is_dir():
        raise ValueError("unknown strategy")
    metadata = json.loads((strategy_dir / "strategy.json").read_text(encoding="utf-8")) if (strategy_dir / "strategy.json").is_file() else {}
    symbol = metadata.get("symbol")
    # Strategy metadata formats differ; resolve target identity only after the label/quality gate.
    if symbol not in cfg["scope"]["symbols"]:
        from ..screen import core
        target = core.load_target(strategy_dir)
        symbol = target.symbol
    status = statuses[symbol]
    result = v1_service.report_strategy(strategy, config_path=cfg_path_v2(config_path), output_root=root, progress=progress)
    result = _apply_small_sample_rule(result, cfg)
    result.update({"version": "v2", "quality_status": status})
    result.pop("output_path", None)
    out = root / "strategy_reports" / f"{strategy}.json"
    _atomic_json(out, result)
    result["output_path"] = str(out)
    if status == "failed":
        progress("警告：v2 price-only quality gates failed; descriptive strategy report is still generated")
    return result


def cfg_path_v2(path):
    return path if path is not None else DEFAULT_CONFIG
