"""Isolated, preregistered v3/v-final services. Imports perform no filesystem I/O."""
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

PREREG_COMMIT = "3c85ee39eae4f849b2e76c5bef8f8ae1c307fe9a"
START = pd.Timestamp("2015-01-01T00:00:00Z")
END = pd.Timestamp("2021-01-01T00:00:00Z")
YEARS = tuple(range(2015, 2021))
SYMBOLS = ("EURUSD", "XAUUSD")


def _variant(version):
    if version in ("v3", "v-final"):
        return version
    raise ValueError("version must be v3 or v-final")


def _paths(version, config_path=None, output_root=None):
    version = _variant(version)
    cfg_path = Path(config_path) if config_path else data_config.ROOT / "config" / ("regime_v3.yaml" if version == "v3" else "regime_final.yaml")
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"{version} config must be a mapping")
    expected_root = data_config.ROOT / "reports" / "regime" / version
    root = Path(output_root).resolve() if output_root is not None else expected_root.resolve()
    other_version = "v-final" if version == "v3" else "v3"
    if root == (data_config.ROOT / "reports" / "regime" / other_version).resolve():
        raise ValueError(f"{version} artifacts may not be written to the {other_version} output tree")
    _assert_isolated_root(root)
    _validate_config(cfg, version)
    return cfg, cfg_path, root


def _assert_isolated_root(root):
    base = (data_config.ROOT / "reports" / "regime").resolve()
    for frozen in (base / "v1", base / "v2", base / "frozen_reports"):
        frozen = frozen.resolve()
        if root == frozen or root in frozen.parents or frozen in root.parents:
            raise ValueError(f"output root overlaps frozen tree: {frozen}")
    for new in (base / "v3", base / "v-final"):
        new = new.resolve()
        if root != new and (root in new.parents or new in root.parents):
            raise ValueError("output root must be exactly reports/regime/v3 or reports/regime/v-final")
    cache_tree = (base / "_trade_cache_v3_final").resolve()
    if root == cache_tree or root in cache_tree.parents or cache_tree in root.parents:
        raise ValueError("artifact root cannot overlap the verified individual-trade cache")


def _validate_config(cfg, version):
    scope = cfg.get("scope", {})
    if (cfg.get("schema_version") != (3 if version == "v3" else 1) or
            scope.get("symbols") != list(SYMBOLS) or scope.get("timeframes") != ["M1", "M15"] or
            scope.get("input_years") != list(YEARS) or
            scope.get("label_interval") != {"start": START.isoformat().replace("+00:00", "Z"), "end_exclusive": END.isoformat().replace("+00:00", "Z")}):
        raise ValueError(f"{version} scope must be EURUSD/XAUUSD M1/M15, [2015,2021), input years 2015–2020")
    if cfg.get("output", {}).get("directory") != f"reports/regime/{version}":
        raise ValueError(f"{version} output directory is immutable")
    if cfg.get("report", {}).get("holdout_access") == "allowed":
        raise ValueError("holdout access is forbidden")


def _json_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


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


def _read_allowed_m1(symbol, data_dir):
    """Open only 2015–2020 files; reject out-of-interval rows before label code."""
    if symbol not in SYMBOLS:
        raise ValueError("symbol is outside the frozen v3 allowlist")
    directory = store.m1_dir(Path(data_dir), symbol)
    paths = [directory / f"{year}.parquet" for year in YEARS if (directory / f"{year}.parquet").is_file()]
    if not paths:
        raise RuntimeError(f"{symbol}: no permitted 2015–2020 M1 parquet files")
    hashes = [{"year": int(p.stem), "name": p.name, "sha256": _sha(p)} for p in paths]
    m1 = pd.concat([pd.read_parquet(p) for p in paths], ignore_index=True)
    if "time" not in m1:
        raise ValueError("M1 input has no time column")
    m1["time"] = pd.to_datetime(m1["time"], utc=True)
    m1 = m1.loc[(m1.time >= START) & (m1.time < END)].sort_values("time", kind="stable").reset_index(drop=True)
    return m1, hashes


def _require_preregistration(version, config_path):
    """Fail closed before price access if preregistration/config is not committed and pushed."""
    root = data_config.ROOT
    if version == "v3":
        files = ("config/regime_v3.yaml", "docs/市況標記v3事前方案-2026-11-19.md")
        try:
            subprocess.run(["git", "merge-base", "--is-ancestor", PREREG_COMMIT, "HEAD"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "merge-base", "--is-ancestor", PREREG_COMMIT, "origin/main"], cwd=root, check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError("pinned v3 preregistration commit must be an ancestor of HEAD and origin/main before price access") from exc
    else:
        files = ("config/regime_final.yaml", "docs/regime_final_retirement.md")
        try:
            subprocess.run(["git", "merge-base", "--is-ancestor", "HEAD", "origin/main"], cwd=root, check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError("v-final retirement config/document must be pushed to origin/main before price access") from exc
    for relative in files:
        try:
            commit = PREREG_COMMIT if version == "v3" else "HEAD"
            committed = subprocess.check_output(["git", "show", f"{commit}:{relative}"], cwd=root)
            current = (root / relative).read_bytes()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"preregistration file must be committed before price access: {relative}") from exc
        if committed != current:
            raise RuntimeError(f"preregistration file differs from committed HEAD: {relative}")
    if Path(config_path).resolve() != (root / files[0]).resolve():
        raise RuntimeError("runtime config must be the committed, pinned version config")


def _source_id(symbol):
    from . import service as v1_service
    return v1_service._dataset_source_id(symbol)


def _modules():
    from . import labels_v3, quality_v3
    return labels_v3, quality_v3


def _tzdb_fingerprint():
    from .labels_v2 import tzdb_fingerprint
    return {"source": "IANA zoneinfo data", "sha256": tzdb_fingerprint()}


def _code_hashes():
    here = Path(__file__).resolve().parent
    names = ("labels_v3.py", "quality_v3.py", "calendar_v3.py", "service_v3.py", "cli_all_versions.py",
             "labels_v2.py", "service.py", "report.py")
    files = {f"regime/{n}": here / n for n in names}
    files["data/resample.py"] = here.parent / "data" / "resample.py"
    return {name: _sha(path) for name, path in files.items() if path.is_file()}


def _persist_frame(root, symbol, timeframe, frame):
    files = []
    if len(frame):
        data = frame.copy()
        data["utc_year"] = pd.to_datetime(data["close_time"], utc=True).dt.year
        for year, part in data.groupby("utc_year", sort=True):
            if int(year) not in YEARS:
                raise RuntimeError("v3/v-final output contains a UTC year outside 2015–2020")
            path = root / symbol / timeframe / f"{int(year)}.parquet"
            part = part.drop(columns="utc_year").reset_index(drop=True)
            _write_frame(path, part)
            files.append({"year": int(year), "name": path.name, "rows": len(part), "file_sha256": _sha(path)})
    return files


def _manifest(root, symbol, timeframe, cfg, version, input_files, outputs, rows):
    manifest = {"schema_version": cfg["schema_version"], "version": version, "ruleset_id": cfg["ruleset_id"],
                "rules_hash": _json_hash(cfg), "symbol": symbol, "timeframe": timeframe,
                "interval": cfg["scope"]["label_interval"], "input_m1_files": input_files,
                "input_m1_sha256": _json_hash(input_files), "code_hashes": _code_hashes(), "tzdb": _tzdb_fingerprint(),
                "output_files": outputs, "rows": int(rows), "output_close_time_max_exclusive": END.isoformat().replace("+00:00", "Z")}
    path = root / symbol / timeframe / "manifest.json"
    _atomic_json(path, manifest)
    return manifest


def label_symbol(symbol, timeframe, *, version="v3", config_path=None, data_dir=None, output_root=None, progress=print):
    version = _variant(version)
    cfg, cfg_path, root = _paths(version, config_path, output_root)
    if not cfg.get("enabled"):
        raise RuntimeError(f"{version} labeling is inactive")
    if symbol not in SYMBOLS or timeframe not in ("M1", "M15"):
        raise ValueError("symbol/timeframe is outside the frozen scope")
    _require_preregistration(version, cfg_path)
    base = Path(data_dir) if data_dir is not None else data_config.data_dir()
    m1, inputs = _read_allowed_m1(symbol, base)
    labels_module, _ = _modules()
    mode = "v3" if version == "v3" else "v-final"
    context = labels_module.build_context(m1, cfg, dataset_source_id=_source_id(symbol), symbol=symbol, mode=mode)
    context_files = _persist_frame(root, symbol, "H4", context)
    frame = labels_module.build_labels(m1, timeframe, cfg, dataset_source_id=_source_id(symbol), context=context,
                                       symbol=symbol, mode=mode)
    outputs = _persist_frame(root, symbol, timeframe, frame)
    _manifest(root, symbol, "H4", cfg, version, inputs, context_files, len(context))
    result = _manifest(root, symbol, timeframe, cfg, version, inputs, outputs, len(frame))
    progress(f"{symbol} {timeframe} {version}: wrote {len(frame)} labels")
    return result


def label_all_timeframes(symbol, *, version="v3", config_path=None, data_dir=None, output_root=None, progress=print):
    """Read one allowlisted M1 set once and deterministically write H4, M1 and M15 artifacts."""
    version = _variant(version)
    cfg, cfg_path, root = _paths(version, config_path, output_root)
    if not cfg.get("enabled"):
        raise RuntimeError(f"{version} labeling is inactive")
    if symbol not in SYMBOLS:
        raise ValueError("symbol is outside the frozen scope")
    _require_preregistration(version, cfg_path)
    m1, inputs = _read_allowed_m1(symbol, Path(data_dir) if data_dir is not None else data_config.data_dir())
    labels_module, _ = _modules()
    mode = version
    context = labels_module.build_context(m1, cfg, dataset_source_id=_source_id(symbol), symbol=symbol, mode=mode)
    results = {"H4": _persist_frame(root, symbol, "H4", context)}
    _manifest(root, symbol, "H4", cfg, version, inputs, results["H4"], len(context))
    for timeframe in ("M1", "M15"):
        frame = labels_module.build_labels(m1, timeframe, cfg, dataset_source_id=_source_id(symbol),
                                           context=context, symbol=symbol, mode=mode)
        results[timeframe] = _persist_frame(root, symbol, timeframe, frame)
        _manifest(root, symbol, timeframe, cfg, version, inputs, results[timeframe], len(frame))
        progress(f"{symbol} {timeframe} {version}: wrote {len(frame)} labels")
    return {"version": version, "symbol": symbol, "artifacts": results}


def _read_frame(root, symbol, timeframe, cfg, version):
    directory = root / symbol / timeframe
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if (manifest.get("version") != version or manifest.get("symbol") != symbol or manifest.get("timeframe") != timeframe or
            manifest.get("rules_hash") != _json_hash(cfg) or manifest.get("code_hashes") != _code_hashes() or
            manifest.get("tzdb") != _tzdb_fingerprint()):
        raise RuntimeError("manifest version/config/code/tzdb mismatch")
    parts, seen = [], set()
    for row in manifest.get("output_files", []):
        year, name = row.get("year"), row.get("name")
        if year not in YEARS or year in seen or name != f"{year}.parquet":
            raise RuntimeError("manifest output year/path is outside the allowlist")
        seen.add(year)
        path = directory / name
        if not path.is_file() or _sha(path) != row.get("file_sha256"):
            raise RuntimeError("manifest output missing or hash mismatch")
        part = pd.read_parquet(path)
        times = pd.to_datetime(part.close_time, utc=True)
        if len(part) and ((times < START).any() or (times >= END).any() or (times.dt.year != year).any()):
            raise RuntimeError("label file contains rows outside [2015,2021)")
        parts.append(part)
    frame = pd.concat(parts, ignore_index=True).sort_values("close_time", kind="stable").reset_index(drop=True) if parts else pd.DataFrame()
    return frame, manifest


def quality_report(symbol, *, version="v3", config_path=None, output_root=None):
    version = _variant(version)
    cfg, _, root = _paths(version, config_path, output_root)
    if symbol not in SYMBOLS:
        raise ValueError("symbol is outside the frozen scope")
    context, cm = _read_frame(root, symbol, "H4", cfg, version)
    labels, lm = _read_frame(root, symbol, "M15", cfg, version)
    _, m1m = _read_frame(root, symbol, "M1", cfg, version)
    if version == "v3":
        _, quality_module = _modules()
        result = quality_module.evaluate_quality(context, labels, cfg, symbol)
    else:
        quadrants = labels.quadrant.dropna() if len(labels) and "quadrant" in labels else pd.Series(dtype=object)
        counts = {str(k): int(v) for k, v in quadrants.value_counts().sort_index().items()}
        result = {"status": "retired_descriptive_only", "passed": True,
                  "gates": {"artifact_integrity": True}, "gate_reasons": {"artifact_integrity": "all versioned manifests and input hashes validated"},
                  "trend_evaluation": "permanently_retired", "quadrant_occupancy": counts,
                  "nonnull_count": int(len(quadrants)), "null_count": int(labels.quadrant.isna().sum()) if len(labels) else 0,
                  "strategy_performance_read": False}
    _attach_v2_null_comparison(result, root, symbol, cfg, cm, lm, m1m, version)
    result.update({"schema_version": cfg["schema_version"], "version": version, "ruleset_id": cfg["ruleset_id"],
                   "symbol": symbol, "interval": cfg["scope"]["label_interval"], "rules_hash": _json_hash(cfg),
                   "input_label_manifest_sha256": _sha(root / symbol / "M15" / "manifest.json"),
                   "input_m1_manifest_sha256": _sha(root / symbol / "M1" / "manifest.json"),
                   "context_manifest_sha256": _sha(root / symbol / "H4" / "manifest.json"),
                   "input_m1_sha256": lm.get("input_m1_sha256"), "tzdb": lm.get("tzdb")})
    out = root / "quality" / f"{symbol}.json"
    _atomic_json(out, result)
    result["output_path"] = str(out)
    return result


def _attach_v2_null_comparison(result, root, symbol, cfg, context_manifest, primary_manifest, m1_manifest, version):
    """Compare frozen v2 null rates only when original six-year input hashes match exactly."""
    expected = _json_hash(primary_manifest.get("input_m1_files"))
    if (not primary_manifest.get("input_m1_files") or expected != _json_hash(m1_manifest.get("input_m1_files")) or
            expected != _json_hash(context_manifest.get("input_m1_files"))):
        raise RuntimeError("M1/M15 input hashes differ; cannot perform the preregistered null-rate comparison")
    v2_root = data_config.ROOT / "reports" / "regime" / "v2"
    comparisons = {}
    for timeframe in ("M1", "M15"):
        try:
            from . import service_v2
            v2_frame, v2_manifest = service_v2._read_frame(v2_root, symbol, timeframe, service_v2.load_config())
            new_frame, _ = _read_frame(root, symbol, timeframe, cfg, version)
        except (OSError, ValueError, KeyError, RuntimeError, TypeError) as exc:
            comparisons[timeframe] = {"status": "unavailable_frozen_v2_artifact", "reason": str(exc)}
            continue
        same = _json_hash(v2_manifest.get("input_m1_files")) == expected
        if not same:
            comparisons[timeframe] = {"status": "input_hash_mismatch", "v2_input_m1_sha256": v2_manifest.get("input_m1_sha256"),
                                      "primary_input_m1_sha256": expected}
            continue
        if not {"close_time", "quadrant"} <= set(v2_frame) or not {"close_time", "quadrant"} <= set(new_frame):
            comparisons[timeframe] = {"status": "invalid_label_schema"}
            continue
        left = v2_frame[["close_time", "quadrant"]].copy()
        right = new_frame[["close_time", "quadrant"]].copy()
        left.close_time = pd.to_datetime(left.close_time, utc=True)
        right.close_time = pd.to_datetime(right.close_time, utc=True)
        joined = left.merge(right, on="close_time", how="inner", suffixes=("_v2", "_new"), validate="one_to_one")
        comparisons[timeframe] = {"status": "matched", "timestamp_count": int(len(joined)),
                                  "v2_null_count": int(joined.quadrant_v2.isna().sum()),
                                  "new_null_count": int(joined.quadrant_new.isna().sum()),
                                  "v2_null_fraction": float(joined.quadrant_v2.isna().mean()) if len(joined) else None,
                                  "new_null_fraction": float(joined.quadrant_new.isna().mean()) if len(joined) else None,
                                  "input_m1_sha256": expected}
    try:
        from . import service_v2
        v2h4, v2hm = service_v2._read_frame(v2_root, symbol, "H4", service_v2.load_config())
        newh4, _ = _read_frame(root, symbol, "H4", cfg, version)
        if _json_hash(v2hm.get("input_m1_files")) == expected:
            if "expected_open_minutes" in newh4:
                newh4 = newh4.loc[pd.to_numeric(newh4.expected_open_minutes, errors="coerce").gt(0)]
            if "expected_open_minutes" in v2h4:
                v2h4 = v2h4.loc[pd.to_numeric(v2h4.expected_open_minutes, errors="coerce").gt(0)]
            a = v2h4[["open_time", "close_time", "quadrant"]].copy()
            b = newh4[["open_time", "close_time", "quadrant"]].copy()
            for side in (a, b):
                side.open_time = pd.to_datetime(side.open_time, utc=True)
                side.close_time = pd.to_datetime(side.close_time, utc=True)
            common = a.merge(b, on=["open_time", "close_time"], how="inner", suffixes=("_v2", "_new"), validate="one_to_one")
            comparisons["H4_scheduled_open_common_keys"] = {"status": "matched", "timestamp_count": int(len(common)),
                "v2_null_count": int(common.quadrant_v2.isna().sum()), "new_null_count": int(common.quadrant_new.isna().sum()),
                "v2_null_fraction": float(common.quadrant_v2.isna().mean()) if len(common) else None,
                "new_null_fraction": float(common.quadrant_new.isna().mean()) if len(common) else None}
            if symbol == "XAUUSD":
                opens = pd.to_datetime(common.open_time, utc=True)
                first = common.loc[opens.dt.tz_convert("America/New_York").dt.hour.eq(17)]
                comparisons["XAUUSD_NY_17_first_H4"] = {"status": "matched", "timestamp_count": int(len(first)),
                    "v2_null_count": int(first.quadrant_v2.isna().sum()), "new_null_count": int(first.quadrant_new.isna().sum()),
                    "v2_null_fraction": float(first.quadrant_v2.isna().mean()) if len(first) else None,
                    "new_null_fraction": float(first.quadrant_new.isna().mean()) if len(first) else None}
        else:
            comparisons["H4_scheduled_open_common_keys"] = {"status": "input_hash_mismatch"}
    except (OSError, ValueError, KeyError, RuntimeError, TypeError):
        comparisons["H4_scheduled_open_common_keys"] = {"status": "unavailable_frozen_v2_artifact"}
    result["v2_null_comparison"] = comparisons
    result["primary_null_comparison_timeframe"] = "M15"


def _quality_status(root, symbol, cfg, version):
    path = root / "quality" / f"{symbol}.json"
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        for tf in ("M1", "M15", "H4"):
            _read_frame(root, symbol, tf, cfg, version)
        expected_gates = ({"future_trend_separation", "h4_median_quadrant_run", "m15_quadrant_occupancy"}
                          if version == "v3" else {"artifact_integrity"})
        gates = r.get("gates")
        input_hash = _json_hash(json.loads((root / symbol / "M1" / "manifest.json").read_text(encoding="utf-8")).get("input_m1_files"))
        same_inputs = all(_json_hash(json.loads((root / symbol / tf / "manifest.json").read_text(encoding="utf-8")).get("input_m1_files")) == input_hash
                          for tf in ("M15", "H4"))
        return bool(r.get("version") == version and r.get("symbol") == symbol and r.get("interval") == cfg["scope"]["label_interval"] and
                    r.get("schema_version") == cfg["schema_version"] and same_inputs and
                    r.get("rules_hash") == _json_hash(cfg) and isinstance(r.get("passed"), bool) and
                    isinstance(gates, dict) and set(gates) == expected_gates and all(isinstance(x, bool) for x in gates.values()) and
                    isinstance(r.get("gate_reasons"), dict) and set(r["gate_reasons"]) == expected_gates and
                    r["passed"] == all(gates.values()) and
                    r.get("input_label_manifest_sha256") == _sha(root / symbol / "M15" / "manifest.json") and
                    r.get("input_m1_manifest_sha256") == _sha(root / symbol / "M1" / "manifest.json") and
                    r.get("context_manifest_sha256") == _sha(root / symbol / "H4" / "manifest.json") and isinstance(r.get("passed"), bool))
    except (OSError, ValueError, KeyError, RuntimeError, TypeError):
        return False


def _apply_small_sample_rule(result, cfg):
    minimum = int(cfg["report"]["minimum_group_trades"])
    for group in result.get("groups", []):
        enough = int(group.get("trade_count", 0)) >= minimum
        group["sufficient_sample"] = enough
        if not enough:
            group["win_rate"] = None
            group["small_sample_label"] = cfg["report"]["small_sample"]["label"]
            group["style"] = cfg["report"]["small_sample"].get("style", "gray")
            group["display_win_rate"] = False
    result.update({"small_sample_minimum": minimum, "win_rate_sorting": False,
                   "small_sample_style": cfg["report"]["small_sample"].get("style", "gray"),
                   "display_win_rate_for_small_samples": False})
    return result


def _verified_trade_cache(cache_root, cache_key, identity, execute_fn):
    """Return full deterministic trades from an identity-checked immutable cache, or execute once."""
    path = Path(cache_root) / f"{cache_key}.json"
    if path.is_file():
        cached = json.loads(path.read_text(encoding="utf-8"))
        result = cached.get("result")
        if (cached.get("identity") != identity or not isinstance(result, dict) or
                cached.get("result_sha256") != _json_hash(result)):
            raise RuntimeError("individual trade cache identity/content hash mismatch")
        return result, True
    result = execute_fn()
    result = {k: v for k, v in result.items() if k != "seconds"}
    payload = {"identity": identity, "result": result, "result_sha256": _json_hash(result)}
    _atomic_json(path, payload)
    return result, False


def report_strategy(strategy, *, version="v3", config_path=None, output_root=None, progress=print):
    """Generate strategy report only after both symbol price-only quality artifacts validate."""
    version = _variant(version)
    cfg, _, root = _paths(version, config_path, output_root)
    statuses = {sym: _quality_status(root, sym, cfg, version) for sym in SYMBOLS}
    if not all(statuses.values()):
        raise RuntimeError("both symbol price-only quality reports must be complete and hash-valid before strategy access")
    from ..strategies.loader import CODE_RE
    from ..screen import core
    from ..screen import runs as screen_runs
    execute = screen_runs.execute
    from . import report as report_module
    from . import service as v1_service
    if not CODE_RE.fullmatch(strategy or ""):
        raise ValueError("strategy must be a single strategy code")
    target = core.load_target(data_config.ROOT / "strategies" / strategy)
    if target.symbol not in SYMBOLS or target.timeframe not in ("M1", "M15"):
        raise ValueError("strategy symbol/timeframe has no labels in this report")
    labels, label_manifest = _read_frame(root, target.symbol, target.timeframe, cfg, version)
    start, end = START, END
    freeze_identity = v1_service._frozen_strategy_identity(target)
    context = core.make_ctx(progress=progress)
    context.ranges["tune"] = (start, end)
    context.warmup_days = 0  # 2015 is the only permitted warmup; don't probe 2014.
    spec = core._spec(context, target, "tune", target.defaults, "data", None, 0.0,
                      f"{version} regime report tune-only", cacheable=True)
    input_identity = {"inputs": label_manifest.get("input_m1_files"), "freeze": freeze_identity,
                      "run_spec": spec.key(), "dependencies": spec.deps_combined,
                      "strategy_code": spec.code_sha256, "runner": __import__("fx.screen.runs", fromlist=["RUNNER_SHA"]).RUNNER_SHA}
    cache_key = _json_hash(input_identity)
    cache_root = data_config.ROOT / "reports" / "regime" / "_trade_cache_v3_final"
    cache_path = cache_root / f"{cache_key}.json"
    # The labels' import manifest is not sufficient for report identity: rehash each allowed
    # source file now, without ever probing 2014 or 2021.
    input_dir = store.m1_dir(data_config.data_dir(), target.symbol)
    live_inputs = [{"year": year, "name": f"{year}.parquet", "sha256": _sha(input_dir / f"{year}.parquet")}
                   for year in YEARS if (input_dir / f"{year}.parquet").is_file()]
    if _json_hash(live_inputs) != _json_hash(label_manifest.get("input_m1_files")):
        raise RuntimeError("current six-year M1 inputs differ from the inputs used to create labels")
    input_identity["inputs"] = live_inputs
    cache_key = _json_hash(input_identity)
    cache_path = cache_root / f"{cache_key}.json"
    def execute_checked():
        # RunSpec's shared M1 cache uses file size/mtime; service identity also has byte hashes,
        # so discard any process-local stale frame before the first uncached execution.
        screen_runs._M1_CACHE.clear()
        value = execute(spec)
        latest = core.load_target(target.dir, expected_version=target.version,
                                  expected_fingerprint=(target.sheet_sha256, target.code_sha256))
        if v1_service._frozen_strategy_identity(latest) != freeze_identity:
            raise RuntimeError("strategy version/freeze/dependency identity changed during execution")
        return value

    trades_result, cache_hit = _verified_trade_cache(cache_root, cache_key, input_identity, execute_checked)
    for trade in trades_result["trades"]:
        exit_time = pd.Timestamp(trade["exit_time"])
        exit_time = exit_time.tz_localize("UTC") if exit_time.tzinfo is None else exit_time.tz_convert("UTC")
        if exit_time > end or (exit_time == end and trade.get("exit_reason") != "end_of_data"):
            raise RuntimeError("trade exit is outside the permitted half-open report interval")
    result = report_module.build_report(trades_result["trades"], labels, strategy=strategy,
                                        symbol=target.symbol, timeframe=target.timeframe,
                                        symbol_spec=context.symbols[target.symbol], lots=float(context.cfg["lots"]),
                                        start=start, end=end)
    result = _apply_small_sample_rule(result, cfg)
    quality_obj = json.loads((root / "quality" / f"{target.symbol}.json").read_text())
    result.update({"version": version, "quality_status": (quality_obj.get("status") if version == "v-final" else ("passed" if quality_obj.get("passed") else "failed")),
                   "ruleset_id": cfg["ruleset_id"], "rules_hash": _json_hash(cfg),
                   "result_source": "frozen_default_cost_tune_backtest",
                   "trade_cache_policy": "reuse only on exact run spec, freeze, six-year input, dependency, code, and runner hash match",
                   "run_spec_key": spec.key(), "trade_cache_identity_sha256": cache_key,
                   "frozen_strategy": freeze_identity, "label_manifest_sha256": _sha(root / target.symbol / target.timeframe / "manifest.json"),
                   "window_policy": "fixed_2015_2020_no_2014_warmup"})
    out = root / "strategy_reports" / f"{strategy}.json"
    _atomic_json(out, result)
    result["output_path"] = str(out)
    return result
