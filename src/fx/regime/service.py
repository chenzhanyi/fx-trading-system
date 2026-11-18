"""Guarded filesystem services for regime labels; no work occurs on import."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

import pandas as pd
import yaml

from ..data import config as data_config
from ..data import store
from .labels import build_labels
from .report import build_report, report_window

DEFAULT_CONFIG = data_config.ROOT / "config" / "regime.yaml"


def load_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path is not None else DEFAULT_CONFIG
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("regime config must be a mapping")
    return data


def canonical_hash(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _dataset_source_id(symbol: str) -> str:
    """Stable fallback identity for legacy M1 files without a row source column."""
    symbols = data_config.symbols()
    spec = symbols.get(symbol, {})
    archive = spec.get("archive") or {}
    name = str(archive.get("zip") or archive.get("dir") or f"configured:{symbol}")
    return f"archive:{name}"


def _atomic_json(path: Path, value: dict) -> None:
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


def _atomic_parquet(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".parquet", dir=path.parent)
    os.close(fd)
    try:
        frame.to_parquet(tmp, index=False)
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def semantic_sha256(frame: pd.DataFrame) -> str:
    ordered = frame.sort_values("close_time", kind="stable").reset_index(drop=True)
    payload = ordered.to_json(orient="records", date_format="iso", date_unit="ns", double_precision=15,
                              force_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _code_hashes() -> dict[str, str]:
    here = Path(__file__).resolve().parent
    return {name: sha256_file(here / name) for name in ("labels.py", "report.py", "service.py", "cli.py")}


def label_symbol(symbol: str, timeframe: str, *, config_path: str | Path | None = None,
                 data_dir: str | Path | None = None, output_root: str | Path | None = None,
                 progress=print) -> dict:
    """Build and atomically persist one symbol/timeframe. Requires separately enabled config.

    Input paths are an exact year allowlist derived from the locked [2015, 2024) scope plus
    2014 warmup. This service has no argument that can move the output end into holdout.
    """
    cfg = load_config(config_path)
    if not cfg.get("enabled", False):
        raise RuntimeError("regime labeling is inactive; review and explicitly activate config/regime.yaml first")
    if symbol not in cfg["scope"]["symbols"] or timeframe not in cfg["scope"]["timeframes"]:
        raise ValueError("symbol/timeframe is outside the precommitted regime scope")
    scope_start = pd.Timestamp(cfg["scope"]["label_interval"]["start"])
    scope_end = pd.Timestamp(cfg["scope"]["label_interval"]["end_exclusive"])
    if (scope_start.tzinfo is None or scope_end.tzinfo is None or
            scope_start != pd.Timestamp("2015-01-01T00:00:00Z") or
            scope_end > pd.Timestamp("2024-01-01T00:00:00Z")):
        raise ValueError("label input/output interval must start at 2015 and end no later than 2024-01-01 UTC")
    base = Path(data_dir) if data_dir is not None else data_config.data_dir()
    root = Path(output_root) if output_root is not None else data_config.ROOT / cfg["output"]["directory"]
    start_year = scope_start.year
    end_year = scope_end.year
    allowed_years = list(range(start_year - 1, end_year))
    m1_root = store.m1_dir(base, symbol)
    files = [m1_root / f"{year}.parquet" for year in allowed_years if (m1_root / f"{year}.parquet").is_file()]
    if not files:
        raise RuntimeError(f"{symbol}: no M1 files in the permitted warmup/label years")
    input_hashes = [{"year": int(path.stem), "name": path.name, "sha256": sha256_file(path)} for path in files]
    m1 = pd.concat([pd.read_parquet(path) for path in files], ignore_index=True)
    labels = build_labels(m1, timeframe, config=cfg, dataset_source_id=_dataset_source_id(symbol))

    config_hash = canonical_hash(cfg)
    code_hashes = _code_hashes()
    symbol_root = root / symbol / timeframe
    output_files = []
    if not labels.empty:
        labels["utc_year"] = pd.to_datetime(labels["close_time"], utc=True).dt.year
        for year, part in labels.groupby("utc_year", sort=True):
            out_path = symbol_root / f"{int(year)}.parquet"
            data = part.drop(columns=["utc_year"]).reset_index(drop=True)
            _atomic_parquet(out_path, data)
            output_files.append({"year": int(year), "name": out_path.name, "rows": len(data),
                                 "semantic_sha256": semantic_sha256(data), "file_sha256": sha256_file(out_path)})
    manifest = {"schema_version": 1, "ruleset_id": cfg["ruleset_id"], "rules_hash": config_hash,
                "symbol": symbol, "timeframe": timeframe,
                "interval": cfg["scope"]["label_interval"], "input_m1_files": input_hashes,
                "code_hashes": code_hashes, "output_files": output_files,
                "rows": int(len(labels)),
                "output_close_time_max_exclusive": cfg["scope"]["label_interval"]["end_exclusive"]}
    _atomic_json(symbol_root / "manifest.json", manifest)
    progress(f"{symbol} {timeframe}: wrote {len(labels)} labels across {len(output_files)} UTC-year partitions")
    return manifest


def read_labels(symbol: str, timeframe: str, *, config: dict, output_root: str | Path | None = None) -> pd.DataFrame:
    scope_start = pd.Timestamp(config["scope"]["label_interval"]["start"])
    scope_end = pd.Timestamp(config["scope"]["label_interval"]["end_exclusive"])
    if (scope_start.tzinfo is None or scope_end.tzinfo is None or
            scope_start != pd.Timestamp("2015-01-01T00:00:00Z") or
            scope_end > pd.Timestamp("2024-01-01T00:00:00Z")):
        raise ValueError("label read interval must start at 2015 and end no later than 2024-01-01 UTC")
    root = Path(output_root) if output_root is not None else data_config.ROOT / config["output"]["directory"]
    directory = root / symbol / timeframe
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"regime labels not found: {symbol}/{timeframe}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = canonical_hash(config)
    if manifest.get("rules_hash") != expected:
        raise RuntimeError("regime label rules hash differs from current config")
    start_year = pd.Timestamp(config["scope"]["label_interval"]["start"]).year
    end_year = pd.Timestamp(config["scope"]["label_interval"]["end_exclusive"]).year
    allowed_years = set(range(start_year, end_year))
    parts = []
    seen_years = set()
    for row in manifest.get("output_files", []):
        year = row.get("year")
        name = row.get("name")
        if (not isinstance(year, int) or year not in allowed_years or year in seen_years or
                name != f"{year}.parquet"):
            raise RuntimeError("regime manifest contains a path or year outside the configured output range")
        seen_years.add(year)
        path = directory / name
        if not path.is_file() or sha256_file(path) != row.get("file_sha256"):
            raise RuntimeError(f"regime label file missing or hash mismatch: {name}")
        part = pd.read_parquet(path)
        if "close_time" not in part or (len(part) and
                (pd.to_datetime(part["close_time"], utc=True).dt.year != year).any()):
            raise RuntimeError(f"regime label partition has rows outside its declared UTC year: {name}")
        parts.append(part)
    if not parts:
        from .labels import LABEL_COLUMNS
        return pd.DataFrame(columns=LABEL_COLUMNS)
    labels = pd.concat(parts, ignore_index=True)
    end = pd.Timestamp(config["scope"]["label_interval"]["end_exclusive"])
    if (pd.to_datetime(labels["close_time"], utc=True) >= end).any():
        raise RuntimeError("stored regime labels contain a close_time at or beyond the exclusive end")
    return labels.sort_values("close_time", kind="stable").reset_index(drop=True)


def _frozen_strategy_identity(target) -> dict:
    """Bind a report to the current frozen strategy and its dependency snapshot."""
    freeze_path = Path(target.dir) / "凍結.json"
    if freeze_path.is_symlink() or not freeze_path.is_file():
        raise RuntimeError("strategy freeze record is missing or is a symlink")
    try:
        payload = json.loads(freeze_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("strategy freeze record is invalid") from exc
    current = payload.get("current") if isinstance(payload, dict) else None
    if (not isinstance(current, dict) or current.get("version") != target.version or
            current.get("sheet_sha256") != target.sheet_sha256 or
            current.get("code_sha256") != target.code_sha256):
        raise RuntimeError("strategy freeze identity differs from loaded target")
    deps = (current.get("deps_confirmed") or {}).get("deps") or current.get("deps")
    dep_hash = deps.get("combined") if isinstance(deps, dict) else None
    if not isinstance(dep_hash, str) or not dep_hash:
        raise RuntimeError("strategy freeze record has no dependency fingerprint")
    return {"version": int(target.version), "sheet_sha256": target.sheet_sha256,
            "code_sha256": target.code_sha256, "deps_sha256": dep_hash}


def report_strategy(strategy: str, *, config_path: str | Path | None = None,
                    output_root: str | Path | None = None, progress=print) -> dict:
    """Freeze-checked, fixed-period default-cost report; refuses before market access if inactive."""
    cfg = load_config(config_path)
    if not cfg.get("enabled", False) or not cfg.get("report", {}).get("enabled", False):
        raise RuntimeError("regime reporting is inactive; no labels or strategy data were read")
    from ..screen.v2_rules import snapshot_for_submission
    snapshot = snapshot_for_submission()
    active = snapshot.enabled and snapshot.ruleset_id == "two_round_v2"
    from ..screen import core
    from ..screen.runs import execute
    from ..strategies.loader import CODE_RE

    if not CODE_RE.fullmatch(strategy):
        raise ValueError("strategy must be a single frozen strategy code")
    target = core.load_target(data_config.ROOT / "strategies" / strategy)
    if target.symbol not in cfg["scope"]["symbols"] or target.timeframe not in cfg["scope"]["timeframes"]:
        raise ValueError("strategy symbol/timeframe has no configured regime labels")
    record = core.read_record(target.dir)
    freeze_identity = _frozen_strategy_identity(target)
    v2_a_record = bool(
        active and isinstance(record, dict) and record.get("ruleset_id") == "two_round_v2" and
        record.get("rules_hash") == snapshot.config_sha256 and
        record.get("version") == target.version and
        record.get("sheet_sha256") == target.sheet_sha256 and
        record.get("code_sha256") == target.code_sha256 and
        record.get("lineage", {}).get("classification") == "A" and
        record.get("first_round_passed") is True
    )
    start, end = report_window(cfg, v2_active=v2_a_record,
                               active_ruleset_id="two_round_v2" if v2_a_record else None,
                               classification="A" if v2_a_record else None)
    labels_root = Path(output_root) if output_root is not None else data_config.ROOT / cfg["output"]["directory"]
    labels = read_labels(target.symbol, target.timeframe, config=cfg, output_root=labels_root)
    manifest_path = labels_root / target.symbol / target.timeframe / "manifest.json"
    manifest_hash = sha256_file(manifest_path)
    context = core.make_ctx(progress=progress)
    context.ranges["tune"] = (start, end)
    spec = core._spec(context, target, "tune", target.defaults, "data", None, 0.0,
                      "regime report tune-only", cacheable=True)
    # execute uses the usual frozen RunSpec and only loads the configured pre-holdout interval.
    trades_result = execute(spec)
    latest_target = core.load_target(target.dir, expected_version=target.version,
                                     expected_fingerprint=(target.sheet_sha256, target.code_sha256))
    if _frozen_strategy_identity(latest_target) != freeze_identity:
        raise RuntimeError("strategy version, freeze hashes, or dependencies changed during report execution")
    for trade in trades_result["trades"]:
        exit_time = pd.Timestamp(trade["exit_time"])
        exit_time = exit_time.tz_localize("UTC") if exit_time.tzinfo is None else exit_time.tz_convert("UTC")
        if exit_time > end or (exit_time == end and trade.get("exit_reason") != "end_of_data"):
            raise RuntimeError("strategy report trade exits beyond the permitted half-open interval")
        if exit_time == end and trade.get("exit_reason") != "end_of_data":
            raise RuntimeError("only end_of_data may exit exactly at the exclusive report boundary")
    result = build_report(trades_result["trades"], labels, strategy=strategy,
                          symbol=target.symbol, timeframe=target.timeframe,
                          symbol_spec=context.symbols[target.symbol], lots=float(context.cfg["lots"]),
                          start=start, end=end)
    result["ruleset_id"] = cfg["ruleset_id"]
    result["rules_hash"] = canonical_hash(cfg)
    result["screen_ruleset_id"] = snapshot.ruleset_id
    result["screen_rules_hash"] = snapshot.config_sha256
    result["result_source"] = "frozen_default_cost_tune_backtest"
    result["run_spec_key"] = spec.key()
    result["frozen_strategy"] = freeze_identity
    result["label_manifest_sha256"] = manifest_hash
    output = labels_root
    out_path = output / "strategy_reports" / f"{strategy}.json"
    _atomic_json(out_path, result)
    result["output_path"] = str(out_path)
    progress(f"{strategy}: regime report wrote {out_path}")
    return result
