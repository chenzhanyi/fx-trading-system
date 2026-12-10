"""Per-symbol, read-only continuous M1 views for shadow pipelines."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from ..bridge.livestore import PRICE_COLS, SOURCE_RE, LiveStore
from ..bridge.hourly_spread import (GAP_PROFILE_RULES, PROFILE_METHOD, apply_frozen_profile, demo02_window,
                                    freeze_profile, load_frozen_profile, load_profile_config,
                                    make_frozen_profile, profile_store_path, profile_readiness)


FEED_CONFIG = Path(__file__).resolve().parents[3] / "config" / "shadow_feed_merge.yaml"
QUOTE_COLUMNS = tuple(PRICE_COLS)
ASK_QUOTE_COLUMNS = tuple(f"ask_{part}" for part in ("open", "high", "low", "close"))
ASK_METHOD_COLUMNS = ("ask_spread_pts", "ask_reference_n", "ask_reference_sessions")


def load_routes(path: Path | None = None) -> dict:
    path = FEED_CONFIG if path is None else Path(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("symbols"), dict):
        raise ValueError("shadow feed merge config must contain schema_version 1 and a symbols map")
    routes = {}
    for symbol, route in raw["symbols"].items():
        if not isinstance(route, dict) or not isinstance(route.get("enabled"), bool):
            raise ValueError(f"invalid shadow feed route for {symbol}")
        if not isinstance(route.get("mode"), str) or route.get("mode") not in ("merged", "paused", "failover"):
            raise ValueError(f"invalid shadow feed mode for {symbol}")
        if route.get("mode") == "failover":
            for field in ("primary", "backup"):
                value = route.get(field)
                if not isinstance(value, str) or not SOURCE_RE.fullmatch(value):
                    raise ValueError(f"invalid shadow feed route for {symbol}: {field} must be a valid LiveStore source ID")
            if route["primary"] == route["backup"]:
                raise ValueError(f"invalid shadow feed route for {symbol}: primary and backup must differ")
            grace = route.get("grace_seconds")
            finite_grace = False
            if not isinstance(grace, bool) and isinstance(grace, (int, float)):
                try:
                    finite_grace = bool(np.isfinite(float(grace)))
                except (OverflowError, ValueError):
                    pass
            if not finite_grace or grace < 0:
                raise ValueError(f"invalid shadow feed route for {symbol}: grace_seconds must be finite and nonnegative")
            stale = route.get("backup_stale_seconds")
            if stale is not None:
                finite_stale = False
                if not isinstance(stale, bool) and isinstance(stale, (int, float)):
                    try:
                        finite_stale = bool(np.isfinite(float(stale)))
                    except (OverflowError, ValueError):
                        pass
                if not finite_stale or stale < grace:
                    raise ValueError(f"invalid shadow feed route for {symbol}: backup_stale_seconds must be "
                                     "finite and at least grace_seconds")
            if not isinstance(route.get("only_local"), bool):
                raise ValueError(f"invalid shadow feed route for {symbol}: only_local must be a boolean")
        routes[symbol] = route
    return routes


def route_pauses(route: dict | None) -> bool:
    return bool(route and route.get("mode") == "paused")


class GapSpreadReleaseGate:
    """Fail-closed readiness gate for the outage-specific, two-symbol spread profile."""

    protected_symbols = ("XAUUSD", "EURUSD")

    def __init__(self, live: LiveStore, symbol_specs: dict, config_path: Path | None = None):
        self.live = live
        self.symbol_specs = symbol_specs
        self.config_path = config_path
        self.refresh_interval_s = 60.0
        self._last_evaluated_monotonic = 0.0
        self._cached_report = None

    def evaluate(self, now=None) -> dict:
        if now is None and self._cached_report is not None:
            import time
            if time.monotonic() - self._last_evaluated_monotonic < self.refresh_interval_s:
                if self._cached_report.get("ready"):
                    try:
                        policy, config_sha = load_profile_config(self.config_path)
                        profile = load_frozen_profile(profile_store_path(config_sha), config=policy,
                                                     config_sha256=config_sha)
                        return self._cached_report
                    except Exception as exc:
                        return {"ready": False,
                                "symbols": {symbol: {"ready": False} for symbol in self.protected_symbols},
                                "error": f"{type(exc).__name__}: {exc}"}
                return self._cached_report
        report = self._evaluate(now)
        if now is None:
            import time
            self._last_evaluated_monotonic = time.monotonic()
            self._cached_report = report
        return report

    def readiness(self, policy: dict, cutoff) -> dict:
        """Pure readiness from the raw source stores; never writes a profile."""
        frames = {symbol: self.live.read(policy["source"], symbol,
                                         start=_utc(policy["observations_start_utc"]), end=cutoff)
                  for symbol in policy["symbols"]}
        sessions = {symbol: self.symbol_specs[symbol]["session"] for symbol in policy["symbols"]}
        if policy.get("schema_version") != 2:
            return profile_readiness(frames, config=policy, sessions_by_symbol=sessions)
        # Schema 2: Demo02 pre-gap observations are optional evidence. An
        # unreadable Demo02 store falls through to the fixed worse spread;
        # a Real03 read failure above still fails the whole gate closed.
        window_start, window_end = demo02_window(policy)
        demo_frames, demo_errors = {}, {}
        for symbol in policy["symbols"]:
            try:
                demo_frames[symbol] = self.live.read(policy["demo02"]["source"], symbol,
                                                     start=window_start, end=window_end)
            except Exception as exc:
                demo_errors[symbol] = f"{type(exc).__name__}: {exc}"
        return profile_readiness(frames, config=policy, sessions_by_symbol=sessions,
                                 demo_frames_by_symbol=demo_frames, demo_errors_by_symbol=demo_errors)

    def preview(self, now=None) -> dict:
        """Dry run: the readiness the next pass would freeze, without writing anything."""
        policy, config_sha = load_profile_config(self.config_path)
        cutoff = _utc(now if now is not None else pd.Timestamp.now(tz="UTC")).floor("min")
        readiness = self.readiness(policy, cutoff)
        return {**readiness, "config_sha256": config_sha, "profile_path": str(profile_store_path(config_sha)),
                "profile_exists": profile_store_path(config_sha).exists(), "evaluated_at_utc": cutoff.isoformat()}

    def _evaluate(self, now=None) -> dict:
        try:
            policy, config_sha = load_profile_config(self.config_path)
            if set(policy["symbols"]) != set(self.protected_symbols):
                raise ValueError("gap-spread gate must cover XAUUSD and EURUSD")
            cache_path = profile_store_path(config_sha)
            cutoff = _utc(now if now is not None else pd.Timestamp.now(tz="UTC")).floor("min")
            if cache_path.exists():
                profile = load_frozen_profile(cache_path, config=policy, config_sha256=config_sha)
                return {"ready": True, "symbols": {symbol: {"ready": True}
                        for symbol in self.protected_symbols}, "profile_sha256": profile["profile_sha256"],
                        "profile_path": str(cache_path), "config_sha256": config_sha,
                        "evaluated_at_utc": cutoff.isoformat(), "frozen": True}
            readiness = self.readiness(policy, cutoff)
            if not readiness["ready"]:
                return {**readiness, "profile_path": str(cache_path), "config_sha256": config_sha,
                        "evaluated_at_utc": cutoff.isoformat(), "frozen": False}
            candidate = make_frozen_profile(readiness, config=policy, config_sha256=config_sha)
            profile = freeze_profile(cache_path, candidate, config=policy, config_sha256=config_sha)
            return {"ready": True, "symbols": {symbol: {"ready": True}
                    for symbol in self.protected_symbols}, "profile_sha256": profile["profile_sha256"],
                    "profile_path": str(cache_path), "config_sha256": config_sha,
                    "evaluated_at_utc": cutoff.isoformat(), "frozen": True}
        except Exception as exc:
            return {"ready": False,
                    "symbols": {symbol: {"ready": False, "error": f"{type(exc).__name__}: {exc}"}
                                for symbol in self.protected_symbols},
                    "error": f"{type(exc).__name__}: {exc}", "frozen": False}


def _finite_quotes(frame: pd.DataFrame) -> pd.Series:
    if frame.empty:
        return pd.Series([], dtype=bool, index=frame.index)
    return pd.Series(np.isfinite(frame.loc[:, QUOTE_COLUMNS].to_numpy(dtype=float)).all(axis=1),
                     index=frame.index)


def _utc(value):
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


class ContinuousLiveStore:
    """Overlay fallback whole bars after a fixed UTC cutover, without writing either source."""

    def __init__(self, live: LiveStore, symbols: dict, routes: dict | None = None):
        self.live = live
        self.symbols = symbols
        self.routes = load_routes() if routes is None else routes

    def _apply_gap_profile(self, donor: pd.DataFrame, symbol: str) -> pd.DataFrame:
        policy, config_sha = load_profile_config()
        if symbol not in policy["symbols"] or donor.empty:
            return donor
        target = donor["backfill"].fillna(False).astype(bool)
        target &= donor["time"].ge(_utc(policy["gap_start_utc"]))
        target &= donor["time"].lt(_utc(policy["gap_end_exclusive_utc"]))
        if not target.any():
            return donor
        path = profile_store_path(config_sha)
        if not path.exists():
            return donor
        profile = load_frozen_profile(path, config=policy, config_sha256=config_sha)
        donor = apply_frozen_profile(donor, symbol, profile, config=policy, config_sha256=config_sha,
                                     session=self.symbols[symbol]["session"])
        profile_rows = donor["ask_rule"].isin(GAP_PROFILE_RULES)
        # Schema-2 rows are estimated costs (Real03 hour median, scaled Demo02 or
        # fixed worse spread); ask_rule carries the source, ask_profile_sha256 the snapshot.
        donor.loc[profile_rows, "ask_provenance"] = "frozen_gap_profile"
        donor.loc[profile_rows & donor["ask_rule"].ne(PROFILE_METHOD),
                  "ask_provenance"] = "frozen_gap_profile_estimated_cost"
        return donor

    def sources_for(self, source: str, symbol: str) -> tuple[str, ...]:
        route = self.routes.get(symbol)
        if route and route.get("enabled") and route.get("mode") == "failover" and source == route["primary"]:
            return (route["primary"], route["backup"])
        if route and route.get("enabled") and route.get("mode") == "merged" and source == route["primary"]:
            return (route["primary"], route["fallback"]["source"])
        return (source,)

    def route_for(self, symbol: str) -> dict | None:
        return self.routes.get(symbol)

    def read(self, source: str, symbol: str, start=None, end=None, now=None) -> pd.DataFrame:
        """Read a continuous view; failover rows wait until minute close plus grace.

        Pass ``now=None`` for replay/tests to expose eligible backup bars immediately.
        """
        route = self.routes.get(symbol)
        if (route and route.get("enabled") and route.get("mode") == "failover"
                and source == route["primary"]):
            return self._read_failover(route, symbol, start, end, now)
        if not (route and route.get("enabled") and route.get("mode") == "merged"
                and source == route["primary"]):
            return self.live.read(source, symbol, start=start, end=end)
        if not hasattr(self.live, "read_canonical"):
            raise RuntimeError("shadow feed merge requires LiveStore.read_canonical for ask reconstruction")

        primary_source = route["primary"]
        fallback_source = route["fallback"]["source"]
        fallback_start = _utc(route["fallback"]["start_utc_inclusive"])
        session = self.symbols[symbol]["session"]
        primary = self.live.read_canonical(primary_source, symbol, session, start=start, end=end)
        donor_start = fallback_start if start is None else max(fallback_start, _utc(start))
        donor_end = end
        donor = self.live.read_canonical(fallback_source, symbol, session, start=donor_start, end=donor_end)

        primary = primary.copy()
        donor = donor.copy()
        primary["source"] = primary_source
        donor["source"] = fallback_source
        donor = donor.loc[donor["time"] >= fallback_start]
        # Keep the pre-approved outage replay input source-stable. A later
        # primary backfill must not replace the donor bars (or fill donor
        # omissions) inside this exact frozen Real03 gap window.
        gap_policy, _ = load_profile_config()
        if (symbol in gap_policy["symbols"] and primary_source == "fxcm-usddemo02"
                and fallback_source == "fxcm-usdreal03" and not primary.empty):
            gap_start = _utc(gap_policy["gap_start_utc"])
            gap_end = _utc(gap_policy["gap_end_exclusive_utc"])
            fixed_gap = primary["time"].ge(gap_start) & primary["time"].lt(gap_end)
            primary = primary.loc[~fixed_gap].copy()
        primary["ask_provenance"] = "canonical_source_view"
        donor["ask_provenance"] = "canonical_source_view"
        donor = self._apply_gap_profile(donor, symbol)

        # An optional, explicitly bounded compatibility mode can preserve old
        # persisted asks. It is disabled by default and never applies to new
        # packets or non-backfill rows.
        legacy = route.get("legacy_snapshot", {})
        if legacy.get("enabled"):
            cutoff = legacy.get("recv_time_exclusive_before")
            accepted = set(legacy.get("accepted_original_ask_rules", ()))
            if not cutoff or not accepted:
                raise ValueError("legacy snapshot requires an exclusive recv_time bound and accepted ask rules")
            if not hasattr(self.live, "read"):
                raise RuntimeError("legacy snapshot requires raw LiveStore.read access")
            raw = self.live.read(fallback_source, symbol, start=donor_start, end=donor_end).copy()
            required = {"time", "recv_time", "backfill", "ask_rule", *ASK_QUOTE_COLUMNS}
            if not required.issubset(raw.columns):
                raise ValueError("raw fallback rows lack columns required for bounded legacy asks")
            raw["time"] = pd.to_datetime(raw["time"], utc=True)
            raw["recv_time"] = pd.to_datetime(raw["recv_time"], utc=True)
            cutoff = _utc(cutoff)
            eligible = (raw["time"] >= fallback_start) & (raw["recv_time"] < cutoff)
            eligible &= raw["backfill"].fillna(False).astype(bool)
            eligible &= raw["ask_rule"].isin(accepted)
            eligible &= _finite_quotes(raw)
            required_method = {"point", "digits", *ASK_METHOD_COLUMNS}
            if not required_method.issubset(raw.columns):
                raise ValueError("raw fallback rows lack complete ask method metadata")
            method = raw.loc[:, ["point", "digits", *ASK_METHOD_COLUMNS]].apply(pd.to_numeric, errors="coerce")
            method_values = method.to_numpy(dtype=float, na_value=np.nan)
            method_finite = np.isfinite(method_values).all(axis=1)
            points = method["point"].to_numpy(dtype=float, na_value=np.nan)
            digits = method["digits"].to_numpy(dtype=float, na_value=np.nan)
            spread_pts = method["ask_spread_pts"].to_numpy(dtype=float, na_value=np.nan)
            reference_n = method["ask_reference_n"].to_numpy(dtype=float, na_value=np.nan)
            reference_sessions = method["ask_reference_sessions"].to_numpy(dtype=float, na_value=np.nan)
            method_finite &= (points > 0) & (spread_pts >= 0) & (digits >= 0) & (digits <= 12)
            method_finite &= np.isclose(digits, np.round(digits))
            method_finite &= (reference_n >= 0) & np.isclose(reference_n, np.round(reference_n))
            method_finite &= (reference_sessions >= 0) & np.isclose(reference_sessions, np.round(reference_sessions))
            method_finite &= reference_sessions <= reference_n
            rules = raw["ask_rule"].astype(str).to_numpy()
            method_finite &= (((rules == "fill_spread_now") & (reference_n == 0) & (reference_sessions == 0))
                              | ((rules == "fill_recent_median") & (reference_n > 0)
                                 & (reference_sessions > 0)))
            safe_digits = np.where(np.isfinite(digits) & (digits >= 0) & (digits <= 12), digits, 0).astype(int)
            expected_asks = np.column_stack([
                np.asarray([round(float(bid) + float(spread) * float(point), int(digit))
                            for bid, spread, point, digit in zip(
                                pd.to_numeric(raw[f"bid_{field}"], errors="coerce").to_numpy(dtype=float),
                                spread_pts, points, safe_digits)], dtype=float)
                for field in ("open", "high", "low", "close")
            ])
            actual_asks = raw.loc[:, ASK_QUOTE_COLUMNS].to_numpy(dtype=float, na_value=np.nan)
            quote_step = np.power(10.0, -digits)
            tolerance = np.maximum((quote_step * 1e-6)[:, None],
                                   np.finfo(float).eps * np.maximum(np.abs(expected_asks), 1.0) * 4)
            method_finite &= np.isclose(actual_asks, expected_asks, rtol=0,
                                        atol=tolerance).all(axis=1)
            eligible &= method_finite
            legacy_rows = raw.loc[eligible].copy()
            if not legacy_rows.empty:
                # Only repair missing canonical asks, and carry the matching
                # original method metadata with the original ask OHLC.
                original = legacy_rows.set_index("time")
                donor = donor.set_index("time")
                ix = donor.index.intersection(original.index)
                canonical_asks = donor.loc[ix, ASK_QUOTE_COLUMNS].to_numpy(dtype=float, na_value=np.nan)
                needs_legacy = ~np.isfinite(canonical_asks).all(axis=1)
                ix = ix[needs_legacy]
                for column in (*ASK_QUOTE_COLUMNS, *ASK_METHOD_COLUMNS, "ask_rule"):
                    donor.loc[ix, column] = original.loc[ix, column]
                donor.loc[ix, "ask_provenance"] = str(legacy.get("provenance", "legacy_snapshot_original_ask"))
                donor = donor.reset_index()

        # Keep missing-ask source rows as blocking evidence. Pipeline filters them
        # before execution and passes their timestamps as non-skippable gaps.
        primary["_quote_valid"] = _finite_quotes(primary)
        donor["_quote_valid"] = _finite_quotes(donor)
        primary["_source_priority"] = 1
        donor["_source_priority"] = 0
        combined = pd.concat([donor, primary], ignore_index=True, sort=False)
        if combined.empty:
            return combined.drop(columns=["_source_priority", "_quote_valid"], errors="ignore")
        combined = (combined.sort_values(["time", "_quote_valid", "_source_priority", "recv_time"], kind="stable")
                    .drop_duplicates("time", keep="last")
                    .drop(columns=["_source_priority", "_quote_valid"])
                    .sort_values("time", kind="stable").reset_index(drop=True))
        if start is not None:
            combined = combined.loc[combined["time"] >= _utc(start)]
        if end is not None:
            combined = combined.loc[combined["time"] < _utc(end)]
        return combined.reset_index(drop=True)

    def _read_failover(self, route: dict, symbol: str, start=None, end=None, now=None) -> pd.DataFrame:
        """Select whole raw M1 bars, switching to backup only after its grace."""
        primary_id, backup_id = route["primary"], route["backup"]
        now = None if now is None else _utc(now)
        closed_before = None if now is None else now.floor("min")
        read_end = end if closed_before is None or end is None else max(_utc(end), closed_before)
        primary_raw = self.live.read(primary_id, symbol, start=start, end=read_end).copy()
        if not primary_raw.empty:
            aligned = primary_raw["time"].dt.floor("min").eq(primary_raw["time"])
            primary_aligned = primary_raw.loc[aligned].copy()
            finite = _finite_quotes(primary_aligned)
            output_mask = (primary_aligned["time"] < _utc(end)
                           if end is not None else pd.Series(True, index=primary_aligned.index))
            primary = primary_aligned.loc[finite & output_mask].copy()
            invalid_primary = primary_aligned.loc[~finite & output_mask].copy()
        else:
            primary_aligned = primary_raw
            finite = pd.Series([], dtype=bool, index=primary_raw.index)
            primary = primary_raw
            invalid_primary = primary_raw
        backup = self.live.read(backup_id, symbol, start=start, end=end).copy()
        # LiveStore.read guarantees UTC normalized, unique M1 timestamps. Keep
        # only complete finite bid/ask bars; selection doesn't alter the inputs.
        invalid_backup = backup.iloc[0:0].copy()
        if not backup.empty:
            backup_aligned = backup["time"].dt.floor("min").eq(backup["time"])
            backup_valid = _finite_quotes(backup) & backup_aligned
            invalid_backup = backup.loc[backup_aligned & ~backup_valid].copy()
            backup = backup.loc[backup_valid].copy()
        primary["source"] = primary_id
        backup["source"] = backup_id
        unmatched_backup = backup.loc[~backup["time"].isin(primary["time"])]
        # Invalid backup rows for minutes with no valid bar from either source are
        # blocking evidence too (same rule as invalid primary rows), once released.
        invalid_backup["source"] = backup_id
        invalid_backup = invalid_backup.loc[~invalid_backup["time"].isin(primary["time"])
                                            & ~invalid_backup["time"].isin(backup["time"])
                                            & ~invalid_backup["time"].isin(invalid_primary["time"])]
        if now is None:
            # Explicitly omitted time means a replay/test view with no wait.
            eligible_backup = unmatched_backup
            blocked_backup = invalid_backup
            waiting = None
        else:
            # Later-valid evidence is independent of the requested output end:
            # The runner may cap that end for this pass, while a later closed
            # primary bar can still release an older backup bar.
            if not primary_aligned.empty:
                evidence_valid = finite & primary_aligned["time"].lt(closed_before)
                evidence_times = primary_aligned.loc[evidence_valid, "time"]
            else:
                evidence_times = pd.Series([], dtype="datetime64[ns, UTC]")
            elapsed = (now - unmatched_backup["time"] - pd.Timedelta(minutes=1)).dt.total_seconds()
            qualifies = elapsed.ge(route["grace_seconds"])
            if not evidence_times.empty:
                qualifies |= unmatched_backup["time"].lt(evidence_times.max())
            eligible_backup = unmatched_backup.loc[qualifies].copy()
            pending = unmatched_backup.loc[~qualifies]
            invalid_elapsed = (now - invalid_backup["time"] - pd.Timedelta(minutes=1)).dt.total_seconds()
            invalid_released = invalid_elapsed.ge(route["grace_seconds"])
            if not evidence_times.empty:
                invalid_released |= invalid_backup["time"].lt(evidence_times.max())
            blocked_backup = invalid_backup.loc[invalid_released].copy()
            pending_times = pd.concat([pending["time"], invalid_backup.loc[~invalid_released, "time"]])
            waiting = pending_times.min() if not pending_times.empty else None
        # Preserve invalid aligned primary rows as blocked evidence only when
        # there is no backup candidate for that minute. If a candidate exists
        # but is still inside grace, keep the established waiting behavior.
        blocked = invalid_primary.loc[
            ~invalid_primary["time"].isin(backup["time"])
        ].copy()
        blocked["source"] = primary_id
        combined = pd.concat([eligible_backup, primary, blocked, blocked_backup], ignore_index=True, sort=False)
        if not combined.empty:
            combined = (combined.sort_values("time", kind="stable")
                        .drop_duplicates("time", keep="last")
                        .reset_index(drop=True))
        if waiting is not None:
            combined.attrs["failover_waiting_since"] = _utc(waiting)
        return combined
