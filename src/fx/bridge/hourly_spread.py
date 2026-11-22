"""Fixed, retrospective UTC weekday/hour spread estimates for outage backfills.

Profiles are derived from one source/symbol's real-time M1 observations. The
first qualifying unique minutes in each UTC weekday/hour bucket are pinned in an
immutable data-state snapshot once every required bucket is covered.
"""
from __future__ import annotations

import hashlib
import math
import json
import os
import tempfile
from pathlib import Path
from typing import Mapping

import numpy as np
import pandas as pd
import yaml

from ..data.quality import open_mask
from ..data import config as data_config
from .spread import ASK_COLUMNS

PROFILE_SCHEMA = 1
PROFILE_METHOD = "retrospective_fixed_utc_hour_median"
# Schema 2 (user ruling 2026-11-22): per bucket Real03 → Demo02 × factor → fixed worse spread.
PROFILE_SCHEMA_V2 = 2
PROFILE_METHOD_V2 = "retrospective_gap_estimate_real03_demo02_fixed"
ESTIMATE_SOURCES = ("real03", "demo02_scaled", "fixed_worse")
GAP_ESTIMATE_RULES = {"real03": "gap_estimate_real03_median",
                      "demo02_scaled": "gap_estimate_demo02_scaled",
                      "fixed_worse": "gap_estimate_fixed_worse"}
# Every ask_rule written from a frozen gap profile (feed marks these rows' provenance).
GAP_PROFILE_RULES = frozenset({PROFILE_METHOD, *GAP_ESTIMATE_RULES.values()})
PROFILE_CONFIG = Path(__file__).resolve().parents[3] / "config" / "real03_gap_spread_v2.yaml"
PROFILE_CONFIG_V1 = Path(__file__).resolve().parents[3] / "config" / "real03_gap_spread.yaml"
PROFILE_STORE = data_config.data_dir() / "state" / "real03-gap-spread"
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEKDAY_INDEX = {name: index for index, name in enumerate(WEEKDAY_NAMES)}


def load_profile_config(path: Path | None = None) -> tuple[dict, str]:
    """Load the precommitted Q1 config and return it with its exact byte hash."""
    path = PROFILE_CONFIG if path is None else Path(path)
    payload = path.read_bytes()
    cfg = yaml.safe_load(payload)
    required = {"schema_version", "source", "symbols", "gap_start_utc", "gap_end_exclusive_utc",
                "observations_start_utc", "bucket_timezone", "bucket", "minimum_unique_live_minutes",
                "statistic", "sample_selection", "release"}
    if not isinstance(cfg, dict) or not required.issubset(cfg) or cfg["schema_version"] not in (1, 2):
        raise ValueError("Real03 gap spread config schema invalid")
    if cfg["bucket_timezone"] != "UTC" or cfg["bucket"] != "weekday_hour":
        raise ValueError("only UTC weekday/hour profiles are supported")
    if cfg["statistic"] != "median_spread_avg_points" or cfg["sample_selection"] != "first_qualifying_minutes_in_time_order":
        raise ValueError("unsupported Real03 gap spread estimation rule")
    if cfg["release"] != "all_required_buckets_for_both_symbols":
        raise ValueError("unsupported Real03 gap spread release rule")
    if not isinstance(cfg["symbols"], list) or len(set(cfg["symbols"])) != len(cfg["symbols"]):
        raise ValueError("symbols must be a unique list")
    if int(cfg["minimum_unique_live_minutes"]) != 30:
        raise ValueError("Q1 requires exactly 30 unique live minutes per bucket")
    start = _utc(cfg["gap_start_utc"])
    end = _utc(cfg["gap_end_exclusive_utc"])
    observations = _utc(cfg["observations_start_utc"])
    if not start < end or observations < start:
        raise ValueError("gap/observation interval invalid")
    if cfg["schema_version"] == 2:
        _check_v2_config(cfg)
    return cfg, hashlib.sha256(payload).hexdigest()


V2_DEMO02_RULE = {
    "window_end": "gap_start_exclusive",
    "minimum_unique_live_minutes": 30,
    "statistic": "median_spread_avg_points",
    "sample_selection": "all_qualifying_minutes_in_window",
}
V2_FACTOR_RULE = {
    "rule": "max_1_median_real03_over_demo02_calibration_buckets",
    "calibration_buckets": "real03_and_demo02_both_at_least_minimum",
    "minimum_factor": 1.0,
    "no_calibration_buckets": "skip_demo02_use_fixed_worse",
}


def _check_v2_config(cfg: dict) -> None:
    """Strict schema-2 checks: a malformed precommitted rule is an error, never a fallback."""
    if cfg.get("bucket_estimate_order") != list(ESTIMATE_SOURCES):
        raise ValueError("schema 2 bucket_estimate_order must be real03, demo02_scaled, fixed_worse")
    demo = cfg.get("demo02")
    if not isinstance(demo, dict) or not isinstance(demo.get("source"), str) or not demo["source"]:
        raise ValueError("schema 2 demo02 block invalid")
    if demo["source"] == cfg["source"]:
        raise ValueError("schema 2 demo02 source must differ from the Real03 source")
    days = demo.get("window_days_before_gap")
    if isinstance(days, bool) or not isinstance(days, int) or days != 28:
        raise ValueError("schema 2 demo02 window must be exactly 28 days before the gap")
    if any(demo.get(key) != value for key, value in V2_DEMO02_RULE.items()):
        raise ValueError("schema 2 demo02 estimation rule unsupported")
    factor = demo.get("demo_to_real_factor")
    if not isinstance(factor, dict) or any(factor.get(key) != value for key, value in V2_FACTOR_RULE.items()):
        raise ValueError("schema 2 demo_to_real_factor rule unsupported")
    fixed = cfg.get("fixed_worse")
    if not isinstance(fixed, dict) or fixed.get("unit") != "pips" or not isinstance(fixed.get("pips"), dict):
        raise ValueError("schema 2 fixed_worse block invalid")
    if set(fixed["pips"]) != set(cfg["symbols"]):
        raise ValueError("schema 2 fixed_worse pips must cover exactly the configured symbols")
    for symbol, value in fixed["pips"].items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value) or value <= 0:
            raise ValueError(f"schema 2 fixed_worse pips invalid: {symbol}")


def fixed_worse_points(pips: float, pip_size: float, point: float) -> float:
    """Convert screening's fixed spread (pips) into the profile's spread_avg unit (points)."""
    pips, pip_size, point = float(pips), float(pip_size), float(point)
    if not all(np.isfinite(v) and v > 0 for v in (pips, pip_size, point)):
        raise ValueError("fixed worse spread conversion inputs invalid")
    return round(pips * pip_size / point, 6)


def profile_store_path(config_sha256: str) -> Path:
    """Return the deterministic persistent data-state location for one config."""
    if len(config_sha256) != 64 or any(c not in "0123456789abcdef" for c in config_sha256):
        raise ValueError("config sha256 invalid")
    return PROFILE_STORE / f"{config_sha256}.json"


def _utc(value) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _bucket_key(day: int, hour: int) -> str:
    return f"{WEEKDAY_NAMES[day]}/{hour:02d}"


def _parse_bucket_key(key: str) -> tuple[int, int]:
    weekday_name, hour_s = key.split("/")
    return WEEKDAY_INDEX[weekday_name], int(hour_s)


def required_gap_buckets(config: dict, session: dict) -> dict[str, int]:
    start, end = _utc(config["gap_start_utc"]), _utc(config["gap_end_exclusive_utc"])
    first = start.floor("min")
    minutes = pd.date_range(first, end, freq="min", inclusive="left")
    minutes = minutes[(minutes >= start) & (minutes < end)]
    if not len(minutes):
        return {}
    open_minutes = minutes[open_mask(minutes, session)]
    return {_bucket_key(int(day), int(hour)): int(count) for (day, hour), count in
            pd.DataFrame({"day": open_minutes.day_of_week, "hour": open_minutes.hour})
            .value_counts(sort=False).items()}


def _finite_spread_rows(frame: pd.DataFrame, symbol: str, config: dict, session: dict, *,
                        source: str | None = None, start=None, end=None) -> pd.DataFrame:
    """Qualifying unique live minutes in [start, end) (default: Real03 after observations start)."""
    source = config["source"] if source is None else source
    start = _utc(config["observations_start_utc"]) if start is None else _utc(start)
    required = {"time", "backfill", "spread_avg", "spread_n", "ask_rule", "point", "digits"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"{source} spread samples missing columns: {', '.join(sorted(missing))}")
    d = frame.copy()
    d["time"] = pd.to_datetime(d["time"], utc=True, errors="coerce")
    if "source" in d and not d["source"].dropna().astype(str).eq(str(source)).all():
        raise ValueError("spread frame contains a different source")
    if "symbol" in d and not d["symbol"].dropna().astype(str).eq(symbol).all():
        raise ValueError("spread frame symbol metadata mismatch")
    times = d["time"]
    exact_minute = times.notna() & times.eq(times.dt.floor("min"))
    in_observation = times.ge(start)
    if end is not None:
        in_observation &= times.lt(_utc(end))
    candidate = exact_minute & in_observation
    positions = candidate.to_numpy().nonzero()[0]
    if len(positions):
        candidate_open = open_mask(pd.DatetimeIndex(times.iloc[positions]), session)
        candidate.iloc[positions[~candidate_open]] = False
    d = d.loc[candidate].copy()
    if "recv_time" in d:
        d["recv_time"] = pd.to_datetime(d["recv_time"], utc=True, errors="coerce")
    else:
        d["recv_time"] = d["time"]
    d["_live_priority"] = (~d["backfill"].fillna(True).astype(bool)).astype(int)
    # Resolve duplicate minute rows before validating their provenance. A
    # real-time row beats a backfill row; within the same class latest recv_time
    # wins, matching LiveStore's authoritative minute selection.
    candidate_rows = len(d)
    d = (d.sort_values(["time", "_live_priority", "recv_time"], kind="mergesort")
         .drop_duplicates("time", keep="last"))
    duplicate_minutes_dropped = candidate_rows - len(d)
    d = d.loc[d["_live_priority"] == 1].copy()
    d["spread_avg"] = pd.to_numeric(d["spread_avg"], errors="coerce")
    d["spread_n"] = pd.to_numeric(d["spread_n"], errors="coerce")
    d["point"] = pd.to_numeric(d["point"], errors="coerce")
    d["digits"] = pd.to_numeric(d["digits"], errors="coerce")
    d["_rule_ok"] = d["ask_rule"].astype(str).eq("live_avg")
    d["_n_ok"] = (np.isfinite(d["spread_n"].to_numpy(dtype=float, na_value=np.nan))
                   & (d["spread_n"] >= 1) & (d["spread_n"] % 1 == 0))
    d["_spread_ok"] = (np.isfinite(d["spread_avg"].to_numpy(dtype=float, na_value=np.nan))
                       & (d["spread_avg"] >= 0))
    d["_unit_ok"] = (np.isfinite(d["point"].to_numpy(dtype=float, na_value=np.nan))
                     & np.isfinite(d["digits"].to_numpy(dtype=float, na_value=np.nan))
                     & (d["point"] > 0) & (d["digits"] >= 0) & (d["digits"] <= 12)
                     & (d["digits"] % 1 == 0)
                     & np.isclose(d["point"], np.power(10.0, -d["digits"]), rtol=0, atol=1e-12))
    rejected = {
        "ask_rule_not_live_avg": int((~d["_rule_ok"]).sum()),
        "no_measured_spread_samples": int((~d["_n_ok"]).sum()),
        "invalid_spread_avg": int((~d["_spread_ok"]).sum()),
        "invalid_point_or_digits": int((~d["_unit_ok"]).sum()),
    }
    accepted = d["_rule_ok"] & d["_n_ok"] & d["_spread_ok"] & d["_unit_ok"]
    cols = ["time", "spread_avg", "point", "digits"]
    samples = d.loc[accepted, cols].copy()
    samples["weekday"] = samples["time"].dt.day_of_week.astype(int)
    samples["hour"] = samples["time"].dt.hour.astype(int)
    samples = samples.sort_values("time", kind="mergesort").reset_index(drop=True)
    samples.attrs["observed_point_digits"] = {
        f"{float(point):.12g}|{int(digit)}": int(count)
        for (point, digit), count in samples.groupby(["point", "digits"], dropna=False).size().items()
    }
    samples.attrs["rejected_observations"] = rejected
    samples.attrs["duplicate_minutes_dropped"] = int(duplicate_minutes_dropped)
    return samples


def build_real03_gap_spread_profile(frame: pd.DataFrame, symbol: str, *, config: dict,
                                    session: dict) -> dict:
    """Pure readiness/profile calculation for one Real03 symbol.

    No output is persisted. Each required open UTC weekday/hour bucket records
    its qualifying count. Covered buckets pin the earliest 30 unique samples.
    """
    if symbol not in config["symbols"]:
        raise ValueError(f"symbol {symbol} is not in the precommitted gap scope")
    n_required = int(config["minimum_unique_live_minutes"])
    required = required_gap_buckets(config, session)
    samples = _finite_spread_rows(frame, symbol, config, session)
    rejected = samples.attrs.get("rejected_observations", {})
    profile = {}
    coverage = {}
    missing = []
    for key, open_minutes in sorted(required.items()):
        day, hour = _parse_bucket_key(key)
        bucket_rows = samples.loc[(samples["weekday"] == day) & (samples["hour"] == hour)]
        available = int(len(bucket_rows))
        bucket_units = {
            f"{float(point):.12g}|{int(digit)}": int(count)
            for (point, digit), count in bucket_rows.groupby(["point", "digits"], dropna=False).size().items()
        }
        unit_consistent = (available >= n_required
                           and bucket_rows.head(n_required)["point"].nunique() == 1
                           and bucket_rows.head(n_required)["digits"].nunique() == 1)
        coverage[key] = {"open_minutes_in_gap": open_minutes, "unique_live_samples": available,
                         "point_digits_sample_counts": bucket_units,
                         "required_samples": n_required, "point_unit_consistent": bool(unit_consistent),
                         "covered": available >= n_required and unit_consistent}
        if available < n_required or not unit_consistent:
            missing.append(key)
            continue
        selected = bucket_rows.head(n_required)
        sample_records = [{"time_utc": row.time.isoformat(), "spread_avg_points": float(row.spread_avg),
                           "point": float(row.point), "digits": int(row.digits)}
                          for row in selected.itertuples(index=False)]
        encoded = json.dumps(sample_records, sort_keys=True, separators=(",", ":"), allow_nan=False)
        profile[key] = {
            "weekday": day, "weekday_name": WEEKDAY_NAMES[day], "hour_utc": hour,
            "point": float(selected["point"].iloc[0]), "digits": int(selected["digits"].iloc[0]),
            "spread_avg_points_median": float(np.median(selected["spread_avg"].to_numpy(dtype=float))),
            "sample_count": n_required,
            "sample_first_utc": selected["time"].iloc[0].isoformat(),
            "sample_last_utc": selected["time"].iloc[-1].isoformat(),
            "samples_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            "samples": sample_records,
        }
    return {"symbol": symbol, "source": config["source"], "ready": not missing,
            "required_bucket_count": len(required), "covered_bucket_count": len(profile),
            "missing_buckets": missing, "required_buckets": sorted(required),
            "coverage": coverage, "rejected_observations": rejected,
            "observed_point_digits": samples.attrs.get("observed_point_digits", {}),
            "duplicate_minutes_dropped": samples.attrs.get("duplicate_minutes_dropped", 0),
            "buckets": profile}


def _sample_records(rows: pd.DataFrame) -> list[dict]:
    return [{"time_utc": row.time.isoformat(), "spread_avg_points": float(row.spread_avg),
             "point": float(row.point), "digits": int(row.digits)} for row in rows.itertuples(index=False)]


def _samples_sha256(records: list[dict]) -> str:
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _real03_bucket_estimates(samples: pd.DataFrame, n_required: int) -> dict[str, pd.DataFrame]:
    """Schema-1 rule on every weekday/hour: earliest n unique minutes, one consistent unit."""
    out = {}
    for (day, hour), rows in samples.groupby(["weekday", "hour"], sort=True):
        head = rows.head(n_required)
        if len(rows) >= n_required and head["point"].nunique() == 1 and head["digits"].nunique() == 1:
            out[_bucket_key(int(day), int(hour))] = head
    return out


def _demo02_bucket_estimates(samples: pd.DataFrame, n_required: int, point: float,
                             digits: int) -> dict[str, pd.DataFrame]:
    """All qualifying window minutes of a bucket, only when every one has the Real03 unit."""
    out = {}
    for (day, hour), rows in samples.groupby(["weekday", "hour"], sort=True):
        same_unit = (np.isclose(rows["point"].to_numpy(dtype=float), point, rtol=0, atol=1e-12).all()
                     and (rows["digits"].astype(int) == int(digits)).all())
        if len(rows) >= n_required and same_unit:
            out[_bucket_key(int(day), int(hour))] = rows
    return out


def demo02_window(config: dict) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Demo02 observation window [gap_start - N days, gap_start)."""
    gap_start = _utc(config["gap_start_utc"])
    return gap_start - pd.Timedelta(days=int(config["demo02"]["window_days_before_gap"])), gap_start


def _factor_from_ratios(ratios: list[float]) -> tuple[float, float]:
    raw = float(np.median(np.asarray(ratios, dtype=float)))
    return raw, max(1.0, raw)


def build_gap_spread_profile_v2(frame: pd.DataFrame, symbol: str, *, config: dict, session: dict,
                                demo_frame: pd.DataFrame | None, demo_error: str | None = None,
                                pip_size: float | None = None) -> dict:
    """Pure schema-2 calculation for one symbol: each required bucket gets real03,
    demo02_scaled or fixed_worse. Raises when Real03's own quote unit cannot be
    established (the fixed fallback must be expressed in that unit)."""
    if config.get("schema_version") != 2:
        raise ValueError("schema 2 builder requires a schema 2 config")
    if symbol not in config["symbols"]:
        raise ValueError(f"symbol {symbol} is not in the precommitted gap scope")
    n_required = int(config["minimum_unique_live_minutes"])
    required = required_gap_buckets(config, session)
    pip_size = float(data_config.symbol(symbol)["pip_size"] if pip_size is None else pip_size)
    real = _finite_spread_rows(frame, symbol, config, session)
    units = sorted({(float(p), int(d)) for p, d in zip(real["point"], real["digits"])})
    if len(units) != 1:
        raise ValueError(f"{config['source']} quote unit for {symbol} undetermined: {units}")
    point, digits = units[0]
    real_estimates = _real03_bucket_estimates(real, n_required)

    window_start, window_end = demo02_window(config)
    demo_cfg = config["demo02"]
    demo_info = {"source": demo_cfg["source"], "window_start_utc": window_start.isoformat(),
                 "window_end_exclusive_utc": window_end.isoformat(), "status": "ok", "error": None,
                 "qualifying_minutes": 0, "rejected_observations": {}}
    demo_estimates: dict[str, pd.DataFrame] = {}
    if demo_frame is None:
        demo_info.update(status="unavailable", error=demo_error or "Demo02 frame not provided")
    else:
        try:
            demo = _finite_spread_rows(demo_frame, symbol, config, session, source=demo_cfg["source"],
                                       start=window_start, end=window_end)
            demo_info["qualifying_minutes"] = int(len(demo))
            demo_info["rejected_observations"] = demo.attrs.get("rejected_observations", {})
            demo_estimates = _demo02_bucket_estimates(demo, n_required, point, digits)
        except Exception as exc:  # unreadable/invalid Demo02 ⟹ fall through to fixed_worse
            demo_info.update(status="unavailable", error=f"{type(exc).__name__}: {exc}")

    calibration = {}
    for key in sorted(set(real_estimates) & set(demo_estimates)):
        real_median = float(np.median(real_estimates[key]["spread_avg"].to_numpy(dtype=float)))
        demo_median = float(np.median(demo_estimates[key]["spread_avg"].to_numpy(dtype=float)))
        if not demo_median > 0:
            continue  # a zero Demo02 median gives no finite ratio
        calibration[key] = {"real03_median": real_median, "real03_n": int(len(real_estimates[key])),
                            "real03_samples_sha256": _samples_sha256(_sample_records(real_estimates[key])),
                            "demo02_median": demo_median, "demo02_n": int(len(demo_estimates[key])),
                            "demo02_samples_sha256": _samples_sha256(_sample_records(demo_estimates[key])),
                            "ratio": real_median / demo_median}
    if calibration:
        raw, factor = _factor_from_ratios([item["ratio"] for item in calibration.values()])
        factor_info = {"status": "applied", "value": factor, "raw_median_ratio": raw,
                       "calibration_bucket_count": len(calibration), "calibration": calibration}
    else:
        factor = None
        factor_info = {"status": "demo02_unavailable" if demo_info["status"] != "ok" else "no_calibration_buckets",
                       "value": None, "raw_median_ratio": None, "calibration_bucket_count": 0,
                       "calibration": {}}

    fixed_pips = float(config["fixed_worse"]["pips"][symbol])
    fixed_points = fixed_worse_points(fixed_pips, pip_size, point)
    buckets, coverage = {}, {}
    for key, open_minutes in sorted(required.items()):
        day, hour = _parse_bucket_key(key)
        base = {"weekday": day, "weekday_name": WEEKDAY_NAMES[day], "hour_utc": hour,
                "point": point, "digits": digits}
        if key in real_estimates:
            rows = real_estimates[key]
            records = _sample_records(rows)
            bucket = {**base, "estimate_source": "real03",
                      "spread_avg_points_median": float(np.median(rows["spread_avg"].to_numpy(dtype=float))),
                      "sample_count": len(records), "sample_first_utc": records[0]["time_utc"],
                      "sample_last_utc": records[-1]["time_utc"], "samples_sha256": _samples_sha256(records),
                      "samples": records}
        elif factor is not None and key in demo_estimates:
            rows = demo_estimates[key]
            records = _sample_records(rows)
            demo_median = float(np.median(rows["spread_avg"].to_numpy(dtype=float)))
            bucket = {**base, "estimate_source": "demo02_scaled",
                      "demo02_spread_avg_points_median": demo_median, "demo_to_real_factor": factor,
                      "spread_avg_points_median": demo_median * factor,
                      "sample_count": len(records), "sample_first_utc": records[0]["time_utc"],
                      "sample_last_utc": records[-1]["time_utc"], "samples_sha256": _samples_sha256(records),
                      "samples": records}
        else:
            bucket = {**base, "estimate_source": "fixed_worse", "fixed_spread_pips": fixed_pips,
                      "pip_size": pip_size, "spread_avg_points_median": fixed_points,
                      "sample_count": 0, "sample_first_utc": None, "sample_last_utc": None,
                      "samples_sha256": _samples_sha256([]), "samples": []}
        buckets[key] = bucket
        coverage[key] = {"open_minutes_in_gap": open_minutes, "estimate_source": bucket["estimate_source"],
                         "real03_unique_live_samples": int(((real["weekday"] == day) & (real["hour"] == hour)).sum()),
                         "demo02_qualifying_samples": int(len(demo_estimates[key])) if key in demo_estimates else 0,
                         "covered": True}
    counts = {name: sum(b["estimate_source"] == name for b in buckets.values()) for name in ESTIMATE_SOURCES}
    return {"symbol": symbol, "source": config["source"], "ready": True,
            "required_bucket_count": len(required), "covered_bucket_count": len(buckets),
            "missing_buckets": [], "required_buckets": sorted(required), "coverage": coverage,
            "reference_point": point, "reference_digits": digits, "pip_size": pip_size,
            "fixed_worse_points": fixed_points, "demo02": demo_info, "demo_to_real_factor": factor_info,
            "estimate_source_counts": counts,
            "rejected_observations": real.attrs.get("rejected_observations", {}),
            "buckets": buckets}


def profile_readiness(frames_by_symbol: Mapping[str, pd.DataFrame], *, config: dict,
                      sessions_by_symbol: Mapping[str, dict],
                      demo_frames_by_symbol: Mapping[str, pd.DataFrame] | None = None,
                      demo_errors_by_symbol: Mapping[str, str] | None = None) -> dict:
    """Pure aggregate readiness; all configured symbols and buckets must pass."""
    symbols = {}
    if config.get("schema_version") == 2:
        demo_frames = demo_frames_by_symbol or {}
        demo_errors = demo_errors_by_symbol or {}
        for symbol in config["symbols"]:
            if symbol not in frames_by_symbol or symbol not in sessions_by_symbol:
                symbols[symbol] = {"symbol": symbol, "source": config["source"], "ready": False,
                                   "required_bucket_count": 0, "covered_bucket_count": 0,
                                   "missing_buckets": ["symbol_or_session_missing"], "required_buckets": [],
                                   "coverage": {}, "buckets": {}}
                continue
            symbols[symbol] = build_gap_spread_profile_v2(
                frames_by_symbol[symbol], symbol, config=config, session=sessions_by_symbol[symbol],
                demo_frame=demo_frames.get(symbol), demo_error=demo_errors.get(symbol))
        return {"source": config["source"], "ready": all(symbols[s]["ready"] for s in config["symbols"]),
                "symbols": symbols}
    for symbol in config["symbols"]:
        if symbol not in frames_by_symbol or symbol not in sessions_by_symbol:
            symbols[symbol] = {"symbol": symbol, "source": config["source"], "ready": False,
                               "required_bucket_count": 0, "covered_bucket_count": 0,
                               "missing_buckets": ["symbol_or_session_missing"], "required_buckets": [],
                               "coverage": {}, "buckets": {}}
            continue
        symbols[symbol] = build_real03_gap_spread_profile(frames_by_symbol[symbol], symbol,
                                                         config=config, session=sessions_by_symbol[symbol])
    return {"source": config["source"], "ready": all(symbols[s]["ready"] for s in config["symbols"]),
            "symbols": symbols}


def make_frozen_profile(readiness: dict, *, config: dict, config_sha256: str) -> dict:
    """Purely construct a frozen snapshot; refuses incomplete coverage."""
    if config.get("schema_version") == 2:
        return _make_frozen_profile_v2(readiness, config=config, config_sha256=config_sha256)
    if (not readiness.get("ready") or set(readiness.get("symbols", {})) != set(config["symbols"])
            or any(not readiness["symbols"][symbol].get("ready")
                   or readiness["symbols"][symbol].get("missing_buckets")
                   or set(readiness["symbols"][symbol].get("required_buckets", []))
                   != set(readiness["symbols"][symbol].get("coverage", {}))
                   or set(readiness["symbols"][symbol].get("required_buckets", []))
                   != set(readiness["symbols"][symbol].get("buckets", {}))
                   or not all(bucket.get("covered") for bucket in readiness["symbols"][symbol]["coverage"].values())
                   for symbol in config["symbols"])):
        raise ValueError("Real03 gap spread profile is not complete across both symbols")
    payload = {"schema_version": PROFILE_SCHEMA, "config_sha256": config_sha256,
               "source": config["source"], "symbols": list(config["symbols"]),
               "gap_start_utc": config["gap_start_utc"], "gap_end_exclusive_utc": config["gap_end_exclusive_utc"],
               "observations_start_utc": config["observations_start_utc"],
               "bucket_timezone": "UTC", "bucket": "weekday_hour", "minimum_unique_live_minutes": 30,
               "method": PROFILE_METHOD,
               "profiles": {symbol: readiness["symbols"][symbol]["buckets"] for symbol in config["symbols"]},
               "required_buckets": {symbol: readiness["symbols"][symbol]["required_buckets"]
                                    for symbol in config["symbols"]}}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    payload["profile_sha256"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return payload


SYMBOL_META_KEYS = ("reference_point", "reference_digits", "pip_size", "fixed_worse_points", "demo02",
                    "demo_to_real_factor", "estimate_source_counts")


def _v2_scope(config: dict) -> dict:
    return {"gap_start_utc": config["gap_start_utc"], "gap_end_exclusive_utc": config["gap_end_exclusive_utc"],
            "observations_start_utc": config["observations_start_utc"],
            "bucket_timezone": "UTC", "bucket": "weekday_hour", "minimum_unique_live_minutes": 30,
            "method": PROFILE_METHOD_V2, "bucket_estimate_order": list(ESTIMATE_SOURCES),
            "demo02_rule": dict(config["demo02"]), "fixed_worse_rule": dict(config["fixed_worse"])}


def _make_frozen_profile_v2(readiness: dict, *, config: dict, config_sha256: str) -> dict:
    if (not readiness.get("ready") or set(readiness.get("symbols", {})) != set(config["symbols"])
            or any(not readiness["symbols"][symbol].get("ready")
                   or readiness["symbols"][symbol].get("missing_buckets")
                   or set(readiness["symbols"][symbol].get("required_buckets", []))
                   != set(readiness["symbols"][symbol].get("buckets", {}))
                   for symbol in config["symbols"])):
        raise ValueError("Real03 gap spread profile is not complete across both symbols")
    payload = {"schema_version": PROFILE_SCHEMA_V2, "config_sha256": config_sha256,
               "source": config["source"], "symbols": list(config["symbols"]), **_v2_scope(config),
               "profiles": {symbol: readiness["symbols"][symbol]["buckets"] for symbol in config["symbols"]},
               "required_buckets": {symbol: readiness["symbols"][symbol]["required_buckets"]
                                    for symbol in config["symbols"]},
               "symbol_meta": {symbol: {key: readiness["symbols"][symbol][key] for key in SYMBOL_META_KEYS}
                               for symbol in config["symbols"]}}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    payload["profile_sha256"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return payload


def _check_samples(samples, *, day: int, hour: int, lo: pd.Timestamp, hi: pd.Timestamp | None,
                   point: float, digits: int, label: str) -> list[float]:
    if not isinstance(samples, list) or not samples:
        raise ValueError(f"frozen profile samples invalid: {label}")
    moments = [_utc(item["time_utc"]) for item in samples]
    values = [float(item["spread_avg_points"]) for item in samples]
    if (moments != sorted(moments) or len(set(moments)) != len(moments)
            or any(m < lo or (hi is not None and m >= hi) or m.day_of_week != day or m.hour != hour
                   or m.second or m.microsecond or m.nanosecond for m in moments)
            or any(not np.isfinite(v) or v < 0 for v in values)
            or any(float(item["point"]) != point or int(item["digits"]) != digits for item in samples)):
        raise ValueError(f"frozen profile samples invalid: {label}")
    return values


def _validate_frozen_profile_v2(profile: dict, *, config: dict, config_sha256: str) -> dict:
    if profile.get("schema_version") != PROFILE_SCHEMA_V2 or profile.get("config_sha256") != config_sha256:
        raise ValueError("frozen Real03 profile does not match config/schema")
    if profile.get("source") != config["source"] or profile.get("symbols") != list(config["symbols"]):
        raise ValueError("frozen Real03 profile source/symbol scope mismatch")
    if any(profile.get(key) != value for key, value in _v2_scope(config).items()):
        raise ValueError("frozen Real03 profile parameters do not match config")
    base = dict(profile)
    digest = base.pop("profile_sha256", None)
    encoded = json.dumps(base, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if digest != hashlib.sha256(encoded.encode("utf-8")).hexdigest():
        raise ValueError("frozen Real03 profile hash mismatch")
    observations = _utc(config["observations_start_utc"])
    demo_lo, demo_hi = demo02_window(config)
    for symbol in config["symbols"]:
        buckets = profile.get("profiles", {}).get(symbol)
        required = profile.get("required_buckets", {}).get(symbol)
        meta = profile.get("symbol_meta", {}).get(symbol)
        expected = set(required_gap_buckets(config, data_config.symbol(symbol)["session"]))
        if (not isinstance(buckets, dict) or not isinstance(required, list) or not isinstance(meta, dict)
                or set(required) != expected or set(buckets) != expected or len(required) != len(set(required))):
            raise ValueError(f"frozen profile bucket coverage incomplete: {symbol}")
        point, digits = float(meta["reference_point"]), int(meta["reference_digits"])
        pip_size = float(data_config.symbol(symbol)["pip_size"])
        if (not np.isfinite(point) or point <= 0 or digits < 0 or digits > 12
                or not np.isclose(point, 10.0 ** -digits, rtol=0, atol=1e-12)
                or float(meta["pip_size"]) != pip_size
                or float(meta["fixed_worse_points"]) != fixed_worse_points(
                    config["fixed_worse"]["pips"][symbol], pip_size, point)):
            raise ValueError(f"frozen profile unit metadata invalid: {symbol}")
        factor_info = meta["demo_to_real_factor"]
        factor = factor_info.get("value")
        calibration = factor_info.get("calibration", {})
        if factor is not None:
            ratios = []
            for key, item in calibration.items():
                if (int(item["real03_n"]) < 30 or int(item["demo02_n"]) < 30
                        or not float(item["demo02_median"]) > 0
                        or float(item["ratio"]) != float(item["real03_median"]) / float(item["demo02_median"])):
                    raise ValueError(f"frozen profile calibration invalid: {symbol}/{key}")
                ratios.append(float(item["ratio"]))
            if (not ratios or factor_info.get("status") != "applied"
                    or int(factor_info["calibration_bucket_count"]) != len(ratios)
                    or (float(factor_info["raw_median_ratio"]), float(factor)) != _factor_from_ratios(ratios)
                    or float(factor) < 1.0):
                raise ValueError(f"frozen profile demo_to_real_factor invalid: {symbol}")
        elif calibration or factor_info.get("status") == "applied":
            raise ValueError(f"frozen profile demo_to_real_factor invalid: {symbol}")
        counts = {name: 0 for name in ESTIMATE_SOURCES}
        for key, bucket in buckets.items():
            day, hour = _parse_bucket_key(key)
            label = f"{symbol}/{key}"
            source = bucket.get("estimate_source")
            if (source not in ESTIMATE_SOURCES or bucket.get("weekday") != day
                    or bucket.get("weekday_name") != WEEKDAY_NAMES[day] or bucket.get("hour_utc") != hour
                    or float(bucket.get("point")) != point or int(bucket.get("digits")) != digits):
                raise ValueError(f"frozen profile sample metadata invalid: {label}")
            counts[source] += 1
            samples = bucket.get("samples")
            if bucket.get("samples_sha256") != _samples_sha256(samples if isinstance(samples, list) else []):
                raise ValueError(f"frozen profile sample hash invalid: {label}")
            estimate = float(bucket.get("spread_avg_points_median"))
            if source == "fixed_worse":
                if (samples != [] or int(bucket.get("sample_count", -1)) != 0
                        or float(bucket.get("fixed_spread_pips")) != float(config["fixed_worse"]["pips"][symbol])
                        or float(bucket.get("pip_size")) != pip_size
                        or estimate != float(meta["fixed_worse_points"])):
                    raise ValueError(f"frozen profile estimate metadata invalid: {label}")
                continue
            if source == "real03":
                values = _check_samples(samples, day=day, hour=hour, lo=observations, hi=None,
                                        point=point, digits=digits, label=label)
                ok = len(values) == 30 and estimate == float(np.median(values))
            else:
                values = _check_samples(samples, day=day, hour=hour, lo=demo_lo, hi=demo_hi,
                                        point=point, digits=digits, label=label)
                demo_median = float(np.median(values))
                ok = (factor is not None and len(values) >= 30
                      and float(bucket.get("demo_to_real_factor")) == float(factor)
                      and float(bucket.get("demo02_spread_avg_points_median")) == demo_median
                      and estimate == demo_median * float(factor))
            if (not ok or int(bucket.get("sample_count", -1)) != len(values)
                    or bucket.get("sample_first_utc") != samples[0]["time_utc"]
                    or bucket.get("sample_last_utc") != samples[-1]["time_utc"]):
                raise ValueError(f"frozen profile estimate metadata invalid: {label}")
        if meta.get("estimate_source_counts") != counts:
            raise ValueError(f"frozen profile source counts invalid: {symbol}")
    return profile


def _validate_frozen_profile(profile: dict, *, config: dict, config_sha256: str) -> dict:
    if config.get("schema_version") == 2:
        return _validate_frozen_profile_v2(profile, config=config, config_sha256=config_sha256)
    if profile.get("schema_version") != PROFILE_SCHEMA or profile.get("config_sha256") != config_sha256:
        raise ValueError("frozen Real03 profile does not match config/schema")
    if profile.get("source") != config["source"] or profile.get("symbols") != list(config["symbols"]):
        raise ValueError("frozen Real03 profile source/symbol scope mismatch")
    expected_scope = {
        "gap_start_utc": config["gap_start_utc"],
        "gap_end_exclusive_utc": config["gap_end_exclusive_utc"],
        "observations_start_utc": config["observations_start_utc"],
        "bucket_timezone": "UTC", "bucket": "weekday_hour",
        "minimum_unique_live_minutes": 30, "method": PROFILE_METHOD,
    }
    if any(profile.get(key) != value for key, value in expected_scope.items()):
        raise ValueError("frozen Real03 profile parameters do not match config")
    base = dict(profile)
    digest = base.pop("profile_sha256", None)
    encoded = json.dumps(base, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if digest != hashlib.sha256(encoded.encode("utf-8")).hexdigest():
        raise ValueError("frozen Real03 profile hash mismatch")
    for symbol in config["symbols"]:
        buckets = profile.get("profiles", {}).get(symbol)
        required = profile.get("required_buckets", {}).get(symbol)
        expected = set(required_gap_buckets(config, data_config.symbol(symbol)["session"]))
        if (not isinstance(buckets, dict) or not isinstance(required, list)
                or set(required) != expected or set(buckets) != expected):
            raise ValueError(f"frozen profile bucket coverage incomplete: {symbol}")
        if len(required) != len(set(required)):
            raise ValueError(f"frozen profile duplicate required bucket: {symbol}")
        for key, bucket in buckets.items():
            day, hour = _parse_bucket_key(key)
            samples = bucket.get("samples")
            if (bucket.get("weekday") != day or bucket.get("weekday_name") != WEEKDAY_NAMES[day]
                    or bucket.get("hour_utc") != hour
                    or int(bucket.get("sample_count", 0)) != 30 or not isinstance(samples, list)
                    or len(samples) != 30):
                raise ValueError(f"frozen profile sample metadata invalid: {symbol}/{key}")
            moments = [_utc(item["time_utc"]) for item in samples]
            values = [float(item["spread_avg_points"]) for item in samples]
            points = [float(item["point"]) for item in samples]
            digits_values = [int(item["digits"]) for item in samples]
            if (moments != sorted(moments) or len(set(moments)) != 30
                    or any(moment < _utc(config["observations_start_utc"])
                           or moment.day_of_week != day or moment.hour != hour
                           or moment.second or moment.microsecond or moment.nanosecond for moment in moments)
                    or any(not np.isfinite(value) or value < 0 for value in values)
                    or any(not np.isfinite(point) or point <= 0 for point in points)
                    or any(digit < 0 or digit > 12 for digit in digits_values)
                    or len(set(points)) != 1 or len(set(digits_values)) != 1
                    or not np.isclose(points[0], 10.0 ** -digits_values[0], rtol=0, atol=1e-12)):
                raise ValueError(f"frozen profile samples invalid: {symbol}/{key}")
            encoded_samples = json.dumps(samples, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if bucket.get("samples_sha256") != hashlib.sha256(encoded_samples.encode("utf-8")).hexdigest():
                raise ValueError(f"frozen profile sample hash invalid: {symbol}/{key}")
            if (float(bucket.get("spread_avg_points_median")) != float(np.median(values))
                    or float(bucket.get("point")) != points[0]
                    or int(bucket.get("digits")) != digits_values[0]
                    or bucket.get("sample_first_utc") != moments[0].isoformat()
                    or bucket.get("sample_last_utc") != moments[-1].isoformat()):
                raise ValueError(f"frozen profile estimate metadata invalid: {symbol}/{key}")
    return profile


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_durable(path: Path) -> None:
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir()
        _fsync_directory(directory.parent)


def freeze_profile(path: Path, profile: dict, *, config: dict, config_sha256: str) -> dict:
    """Publish once with fsynced temp + atomic no-replace hard-link creation."""
    path = Path(path)
    _validate_frozen_profile(profile, config=config, config_sha256=config_sha256)
    _mkdir_durable(path.parent)
    if path.is_symlink():
        raise ValueError("frozen profile path may not be a symlink")
    payload = json.dumps(profile, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=path.parent)
    tmp_path = Path(tmp_name)
    published = False
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Same-directory hard-link creation atomically publishes the fully
            # synced file and cannot replace a concurrently created snapshot.
            os.link(tmp_path, path, follow_symlinks=False)
            published = True
            _fsync_directory(path.parent)
        except FileExistsError:
            return load_frozen_profile(path, config=config, config_sha256=config_sha256)
    finally:
        tmp_path.unlink(missing_ok=True)
        _fsync_directory(path.parent)
    if not published:
        raise RuntimeError("profile publication did not create or reuse a snapshot")
    return profile


def load_frozen_profile(path: Path, *, config: dict, config_sha256: str) -> dict:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("frozen profile must be a regular non-symlink file")
    profile = json.loads(path.read_text(encoding="utf-8"))
    return _validate_frozen_profile(profile, config=config, config_sha256=config_sha256)


def apply_frozen_profile(frame: pd.DataFrame, symbol: str, profile: dict, *, config: dict,
                         config_sha256: str, session: dict) -> pd.DataFrame:
    """Return a copied target-range view with the pinned UTC bucket estimates."""
    _validate_frozen_profile(profile, config=config, config_sha256=config_sha256)
    if symbol not in config["symbols"]:
        raise ValueError(f"symbol {symbol} is not in profile scope")
    out = frame.copy(deep=True)
    if out.empty:
        return out
    for col in (*ASK_COLUMNS, "ask_spread_pts", "ask_reference_n", "ask_reference_sessions"):
        if col not in out:
            out[col] = np.nan if col in (*ASK_COLUMNS, "ask_spread_pts") else 0
    for col in ("ask_rule", "ask_reference_bucket", "ask_observation_start_utc",
                "ask_observation_end_utc", "ask_profile_sha256"):
        if col not in out:
            out[col] = "" if col != "ask_profile_sha256" else ""
    if "source" not in out:
        out["source"] = config["source"]
    elif not out["source"].dropna().astype(str).eq(str(config["source"])).all():
        raise ValueError("target rows contain a different source")
    else:
        out["source"] = out["source"].fillna(config["source"])

    times = pd.to_datetime(out["time"], utc=True, errors="coerce")
    start, end = _utc(config["gap_start_utc"]), _utc(config["gap_end_exclusive_utc"])
    in_gap = times.ge(start) & times.lt(end)
    backfill = out["backfill"].fillna(False).astype(bool)
    target_positions = np.flatnonzero((in_gap & backfill & times.notna()).to_numpy())
    if not target_positions.size:
        return out
    open_target = open_mask(pd.DatetimeIndex(times.iloc[target_positions]), session)
    buckets = profile["profiles"][symbol]
    col = {name: out.columns.get_loc(name) for name in out.columns}
    for pos, is_open in zip(target_positions, open_target):
        if not is_open:
            out.iat[pos, col["ask_rule"]] = "missing_prior_session_spread"
            out.iat[pos, col["ask_spread_pts"]] = np.nan
            out.iat[pos, col["ask_reference_n"]] = 0
            out.iat[pos, col["ask_reference_sessions"]] = 0
            for name in ASK_COLUMNS:
                out.iat[pos, col[name]] = np.nan
            continue
        t = times.iloc[pos]
        key = _bucket_key(int(t.day_of_week), int(t.hour))
        estimate = buckets.get(key)
        if estimate is None:
            out.iat[pos, col["ask_rule"]] = "missing_retrospective_profile_bucket"
            out.iat[pos, col["ask_spread_pts"]] = np.nan
            out.iat[pos, col["ask_reference_n"]] = 0
            out.iat[pos, col["ask_reference_sessions"]] = 0
            for name in ASK_COLUMNS:
                out.iat[pos, col[name]] = np.nan
            continue
        spread = float(estimate["spread_avg_points_median"])
        point = pd.to_numeric(pd.Series([out.iloc[pos].get("point")]), errors="coerce").iloc[0]
        digits_value = pd.to_numeric(pd.Series([out.iloc[pos].get("digits")]), errors="coerce").iloc[0]
        estimate_source = estimate.get("estimate_source")
        rule = PROFILE_METHOD if estimate_source is None else GAP_ESTIMATE_RULES[estimate_source]
        out.iat[pos, col["ask_spread_pts"]] = spread
        out.iat[pos, col["ask_reference_n"]] = int(estimate["sample_count"])
        out.iat[pos, col["ask_reference_sessions"]] = len({s["time_utc"][:10] for s in estimate["samples"]})
        # Schema 2 records the per-bucket estimate source in the bucket label too.
        out.iat[pos, col["ask_reference_bucket"]] = key if estimate_source is None else f"{key}|{estimate_source}"
        out.iat[pos, col["ask_observation_start_utc"]] = estimate["sample_first_utc"] or ""
        out.iat[pos, col["ask_observation_end_utc"]] = estimate["sample_last_utc"] or ""
        out.iat[pos, col["ask_profile_sha256"]] = profile["profile_sha256"]
        unit_matches = (np.isfinite(point) and np.isfinite(digits_value)
                        and digits_value == int(digits_value)
                        and int(digits_value) == int(estimate["digits"])
                        and np.isclose(point, float(estimate["point"]), rtol=0, atol=1e-12)
                        and np.isclose(point, 10.0 ** -int(digits_value), rtol=0, atol=1e-12))
        if not unit_matches:
            out.iat[pos, col["ask_rule"]] = "missing_retrospective_profile_unit_mismatch"
            out.iat[pos, col["ask_spread_pts"]] = np.nan
            out.iat[pos, col["ask_reference_n"]] = 0
            out.iat[pos, col["ask_reference_sessions"]] = 0
            for name in ASK_COLUMNS:
                out.iat[pos, col[name]] = np.nan
            continue
        digits = int(digits_value)
        out.iat[pos, col["ask_rule"]] = rule
        applied = spread
        if estimate_source is not None:
            # Schema 2（2026-11-22 裁定）：估計點差向上取整到整數 point，誤差只往偏保守一側
            applied = float(math.ceil(spread - 1e-9))
            out.iat[pos, col["ask_spread_pts"]] = applied
        for field, ask_col in zip(("open", "high", "low", "close"), ASK_COLUMNS):
            bid = pd.to_numeric(pd.Series([out.iloc[pos][f"bid_{field}"]]), errors="coerce").iloc[0]
            out.iat[pos, col[ask_col]] = round(float(bid) + applied * point, digits) if np.isfinite(bid) else np.nan
    return out
