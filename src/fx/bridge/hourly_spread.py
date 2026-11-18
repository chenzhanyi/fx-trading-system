"""Fixed, retrospective UTC weekday/hour spread estimates for outage backfills.

Profiles are derived from one source/symbol's real-time M1 observations. The
first qualifying unique minutes in each UTC weekday/hour bucket are pinned in an
immutable data-state snapshot once every required bucket is covered.
"""
from __future__ import annotations

import hashlib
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
PROFILE_CONFIG = Path(__file__).resolve().parents[3] / "config" / "real03_gap_spread.yaml"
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
    if not isinstance(cfg, dict) or not required.issubset(cfg) or cfg["schema_version"] != 1:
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
    return cfg, hashlib.sha256(payload).hexdigest()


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


def _finite_spread_rows(frame: pd.DataFrame, symbol: str, config: dict, session: dict) -> pd.DataFrame:
    required = {"time", "backfill", "spread_avg", "spread_n", "ask_rule", "point", "digits"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"Real03 spread samples missing columns: {', '.join(sorted(missing))}")
    d = frame.copy()
    d["time"] = pd.to_datetime(d["time"], utc=True, errors="coerce")
    if "source" in d and not d["source"].dropna().astype(str).eq(str(config["source"])).all():
        raise ValueError("spread frame contains a different source")
    if "symbol" in d and not d["symbol"].dropna().astype(str).eq(symbol).all():
        raise ValueError("spread frame symbol metadata mismatch")
    times = d["time"]
    exact_minute = times.notna() & times.eq(times.dt.floor("min"))
    in_observation = times.ge(_utc(config["observations_start_utc"]))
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


def profile_readiness(frames_by_symbol: Mapping[str, pd.DataFrame], *, config: dict,
                      sessions_by_symbol: Mapping[str, dict]) -> dict:
    """Pure aggregate readiness; all configured symbols and buckets must pass."""
    symbols = {}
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


def _validate_frozen_profile(profile: dict, *, config: dict, config_sha256: str) -> dict:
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
        out.iat[pos, col["ask_spread_pts"]] = spread
        out.iat[pos, col["ask_reference_n"]] = 30
        out.iat[pos, col["ask_reference_sessions"]] = len({s["time_utc"][:10] for s in estimate["samples"]})
        out.iat[pos, col["ask_reference_bucket"]] = key
        out.iat[pos, col["ask_observation_start_utc"]] = estimate["sample_first_utc"]
        out.iat[pos, col["ask_observation_end_utc"]] = estimate["sample_last_utc"]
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
        out.iat[pos, col["ask_rule"]] = PROFILE_METHOD
        for field, ask_col in zip(("open", "high", "low", "close"), ASK_COLUMNS):
            bid = pd.to_numeric(pd.Series([out.iloc[pos][f"bid_{field}"]]), errors="coerce").iloc[0]
            out.iat[pos, col[ask_col]] = round(float(bid) + spread * point, digits) if np.isfinite(bid) else np.nan
    return out
