"""Strict as-of access to verified, versioned CFTC Commitments of Traders rows."""
from __future__ import annotations

import hashlib
import json
import bisect
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping


class CotUnavailable(LookupError):
    """COT was required but a matching, timestamp-verified observation is unavailable."""

    def __init__(self, reason: str, *, market_code: str | None = None,
                 report_type: str | None = None, category: str | None = None):
        self.reason = reason
        self.market_code = market_code
        self.report_type = report_type
        self.category = category
        super().__init__(reason)


def _utc(value: str | datetime) -> datetime:
    if isinstance(value, str):
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        value = datetime.fromisoformat(text)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("COT decision/release time must be timezone-aware")
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _number(value: Any) -> int | float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not a COT numeric value")
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"invalid COT numeric value: {value!r}") from None
    if not n.is_integer():
        return n
    return int(n)


@dataclass(frozen=True)
class CotObservation:
    market_code: str
    report_type: str
    category: str
    series: str
    report_date: str
    available_at_utc: str | None
    available_after_utc: str | None
    release_precision: str
    version_sha256: str
    raw_row_sha256: str
    source_sha256: str
    source_sha256s: tuple[str, ...]
    source_url: str | None
    source_row: int | str | None
    long: int | float
    short: int | float
    spread: int | float | None
    open_interest: int | float | None
    net: int | float
    previous_report_date: str | None
    previous_version_sha256: str | None
    previous_raw_row_sha256: str | None
    change_long: int | float | None
    change_short: int | float | None
    change_net: int | float | None
    change_spread: int | float | None
    change_available: bool
    change_reason: str | None
    values: Mapping[str, Any]
    base_manifest_sha256: str | None = None
    extension_manifest_sha256: str | None = None
    live_manifest_sha256: str | None = None
    composite_manifest_sha256: str | None = None
    live_release_receipt_sha256: str | None = None
    correction_evidence_sha256: str | None = None
    correction_receipt_sha256: str | None = None


class CotStore:
    """Read-only COT snapshot store. Unknown release time never becomes usable."""

    @classmethod
    def from_current(cls, root: str | Path, *, verify_sources: bool = True):
        """Open the immutable snapshot named by CURRENT.json and verify its manifest digest."""
        root = Path(root).resolve()
        try:
            current = json.loads((root / "CURRENT.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError) as exc:
            raise ValueError("COT CURRENT.json is unreadable") from exc
        if not isinstance(current, dict) or current.get("schema") != "fx-cot-active-snapshot-v1":
            raise ValueError("unsupported COT active snapshot pointer")
        rel = current.get("manifest")
        digest = current.get("snapshot_sha256")
        if (not isinstance(rel, str) or Path(rel).is_absolute() or ".." in Path(rel).parts
                or not isinstance(digest, str) or len(digest) != 64
                or any(ch not in "0123456789abcdef" for ch in digest)):
            raise ValueError("COT active snapshot pointer is invalid")
        store = cls(root, rel, verify_sources=verify_sources)
        if store.manifest_sha256 != digest:
            raise ValueError("COT active snapshot manifest SHA-256 mismatch")
        return store

    @classmethod
    def from_manifest_sha(cls, root: str | Path, digest: str, *, verify_sources: bool = True):
        """Open the immutable historical snapshot named by a frozen manifest SHA."""
        if (not isinstance(digest, str) or len(digest) != 64
                or any(ch not in "0123456789abcdef" for ch in digest)):
            raise ValueError("COT snapshot SHA-256 is invalid")
        root = Path(root).resolve()
        relative = Path("snapshots") / digest / "manifest.json"
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError("pinned COT historical snapshot is absent from the local cache")
        store = cls(root, relative, verify_sources=verify_sources)
        if store.manifest_sha256 != digest:
            raise ValueError("pinned COT historical snapshot manifest SHA-256 mismatch")
        return store

    def __init__(self, root: str | Path, manifest: str | Path | dict = "manifest.json", *, verify_sources: bool = True,
                 allow_test_fixture: bool = False, source_resolver=None):
        self.root = Path(root).resolve()
        if isinstance(manifest, dict):
            self._manifest = manifest
            self._manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
        else:
            manifest_path = Path(manifest)
            if not manifest_path.is_absolute():
                manifest_path = self.root / manifest_path
            manifest_path = manifest_path.resolve()
            if manifest_path != self.root and self.root not in manifest_path.parents:
                raise ValueError("COT manifest path escaped the pinned COT data root")
            try:
                self._manifest_bytes = manifest_path.read_bytes()
                self._manifest = json.loads(self._manifest_bytes)
            except (OSError, ValueError, UnicodeError) as exc:
                raise ValueError("COT manifest is unreadable") from exc
        if not isinstance(self._manifest, dict) or self._manifest.get("schema") != "fx-cot-snapshot-v1":
            raise ValueError("unsupported COT snapshot schema")
        self.manifest_sha256 = hashlib.sha256(self._manifest_bytes).hexdigest()
        self._source_files = self._manifest.get("source_files", {})
        self._verified_source_paths: set[str] = set()
        self.verify_sources = bool(verify_sources)
        self.allow_test_fixture = bool(allow_test_fixture)
        self._source_resolver = source_resolver
        rows = self._manifest.get("observations")
        if not isinstance(rows, list):
            raise ValueError("COT manifest observations must be a list")
        self._observations = rows
        self._report_dates = self._manifest.get("report_dates", {})
        self._report_date_index = {
            key: tuple(sorted(value)) for key, value in self._report_dates.items()
            if isinstance(value, list) and all(isinstance(day, str) for day in value)
        }
        self._requirements = self._manifest.get("requirements", {})
        # Build a compact per-contract index once.  The public API is queried once
        # per strategy bar, so walking the full multi-market source snapshot on
        # every M1 bar is prohibitively expensive.
        self._by_key: dict[tuple[str, str, str, str], dict[str, list[tuple[datetime, dict]]]] = {}
        self._release_events: dict[tuple[str, str, str], tuple[datetime, ...]] = {}
        self._categories_by_key: dict[tuple[str, str, str], set[str]] = {}
        self._unknown_by_key: set[tuple[str, str, str]] = set()
        self._window_cache: dict[tuple[tuple[str, str, str], int], dict[str, dict]] = {}
        self._selection_cache: dict[tuple[tuple[str, str, str], str, int],
                                    tuple[dict, dict[str, tuple[datetime, dict]]]] = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("categories"), dict):
                continue
            available = self._availability(row)
            key3 = (row.get("market_code"), row.get("report_type"), row.get("series"))
            if all(isinstance(item, str) for item in key3):
                self._categories_by_key.setdefault(key3, set()).update(row["categories"])
                if available is None:
                    self._unknown_by_key.add(key3)
            if available is None or not isinstance(row.get("report_date"), str):
                continue
            try:
                date.fromisoformat(row["report_date"])
            except ValueError:
                continue
            key = (row.get("market_code"), row.get("report_type"), row.get("series"))
            if any(not isinstance(item, str) for item in key):
                continue
            self._by_key.setdefault(key, {}).setdefault(row["report_date"], []).append((available[0], row))
        release_moments: dict[tuple[str, str, str], set[datetime]] = {}
        for key, reports in self._by_key.items():
            for versions in reports.values():
                versions.sort(key=lambda item: item[0])
            release_moments.setdefault(key[:3], set()).update(
                moment for versions in reports.values() for moment, _ in versions)
        self._release_events = {key: tuple(sorted(moments)) for key, moments in release_moments.items()}

    @property
    def source_file_sha256s(self) -> tuple[str, ...]:
        values = set()
        for entry in self._source_files.values():
            if isinstance(entry, dict) and isinstance(entry.get("sha256"), str):
                values.add(entry["sha256"])
        return tuple(sorted(values))

    def as_of(self, contract_code: str, report_type: str, category: str,
              decision_time: str | datetime, *, series: str = "futures_only") -> CotObservation:
        decision = _utc(decision_time)
        self._validate_key(contract_code, report_type, category, series)
        key = (contract_code, report_type, series)
        events = self._release_events.get(key, ())
        window = bisect.bisect_left(events, decision)  # strict available_at < decision_time
        selection_key = (key, category, window)
        selection = self._selection_cache.get(selection_key)
        if selection is None:
            snapshot = self._eligible_snapshot(key, window)
            eligible_by_date = {d: (self._availability(row)[0], row) for d, row in snapshot.items()
                                if category in row["categories"]}
            if eligible_by_date:
                current_date = max(eligible_by_date, key=date.fromisoformat)
                selection = (eligible_by_date[current_date][1], eligible_by_date)
                self._selection_cache[selection_key] = selection
        if selection is None:
            known_categories = self._categories_by_key.get(key, set())
            if category in known_categories and key in self._unknown_by_key:
                reason = "matching COT rows have no verified public-availability bound before the decision time"
            elif category in known_categories:
                reason = "no matching COT report version was available before the decision time"
            else:
                reason = "no matching COT contract/report/category/series row exists"
            raise CotUnavailable(reason, market_code=contract_code, report_type=report_type, category=category)
        current_row, eligible = selection
        return self._observation(current_row, contract_code, report_type, category, series,
                                 decision, eligible)

    def history(self, contract_code: str, report_type: str, category: str,
                decision_time: str | datetime, *, series: str = "futures_only",
                count: int | None = None) -> tuple[CotObservation, ...]:
        decision = _utc(decision_time)
        self._validate_key(contract_code, report_type, category, series)
        if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 1):
            raise ValueError("count must be a positive report count")
        key = (contract_code, report_type, series)
        events = self._release_events.get(key, ())
        window = bisect.bisect_left(events, decision)
        snapshot = self._eligible_snapshot(key, window)
        by_date = {d: (self._availability(row)[0], row) for d, row in snapshot.items()
                   if category in row["categories"]}
        report_dates = sorted(by_date, key=date.fromisoformat)
        all_by_date = by_date
        if count is not None:
            report_dates = report_dates[-count:]
        out = []
        for report_date in report_dates:
            out.append(self._observation(by_date[report_date][1], contract_code, report_type,
                                         category, series, decision, all_by_date))
        return tuple(out)

    def _eligible_snapshot(self, key: tuple[str, str, str], window: int) -> dict[str, dict]:
        """Latest available version per report date for a fixed release-time window."""
        cache_key = (key, window)
        cached = self._window_cache.get(cache_key)
        if cached is not None:
            return cached
        decision_cutoff = self._release_events.get(key, ())[window - 1] if window else None
        reports = self._by_key.get(key)
        if not reports or decision_cutoff is None:
            snapshot: dict[str, dict] = {}
        else:
            snapshot = {}
            for report_date, versions in reports.items():
                position = bisect.bisect_right(tuple(entry[0] for entry in versions), decision_cutoff) - 1
                if position >= 0:
                    snapshot[report_date] = versions[position][1]
        self._window_cache[cache_key] = snapshot
        return snapshot

    def _observation(self, row: dict, market_code: str, report_type: str, category: str,
                     series: str, decision: datetime,
                     eligible_by_date: dict[str, tuple[datetime, dict]]) -> CotObservation:
        availability = self._availability(row)
        if availability is None:
            raise CotUnavailable("selected COT row has unknown release time")
        available, precision = availability
        category_row = row["categories"][category]
        long, short = _number(category_row.get("long")), _number(category_row.get("short"))
        if long is None or short is None:
            raise CotUnavailable("required COT long/short field is missing", market_code=market_code,
                                 report_type=report_type, category=category)
        net = long - short
        current_report_date = row["report_date"]
        previous_report_date = self._previous_report_date(report_type, series, current_report_date)
        previous = eligible_by_date.get(previous_report_date) if previous_report_date else None
        previous_category = ((previous[1].get("categories") or {}).get(category) if previous else None)
        if previous_category and previous_report_date:
            prev_long, prev_short = _number(previous_category.get("long")), _number(previous_category.get("short"))
            prev_spread = _number(previous_category.get("spread"))
            change_long = long - prev_long if prev_long is not None else None
            change_short = short - prev_short if prev_short is not None else None
            change_net = net - (prev_long - prev_short) if prev_long is not None and prev_short is not None else None
            spread = _number(category_row.get("spread"))
            change_spread = spread - prev_spread if spread is not None and prev_spread is not None else None
            change_available = change_long is not None and change_short is not None
            change_reason = None if change_available else "previous report is present but required position fields are missing"
        else:
            spread = _number(category_row.get("spread"))
            change_long = change_short = change_net = change_spread = None
            change_available = False
            change_reason = ("previous global report date has no matching contract/category row" if previous_report_date
                             else "no preceding global report date in the pinned release calendar")
        source_sha = str(row.get("source_sha256") or "")
        source_refs = [row]
        if previous is not None:
            # Changes are only auditable when the prior release row is itself
            # verified from its pinned sources; include its source hashes too.
            self._verify_source_file(previous[1])
            source_refs.append(previous[1])
        sources = tuple(sorted({value for source_row in source_refs
                                for value in (source_row.get("source_sha256"),
                                              source_row.get("pre_source_sha256"),
                                              source_row.get("release_evidence_sha256"),
                                              source_row.get("correction_evidence_sha256"),
                                              source_row.get("correction_receipt_sha256"))
                                if isinstance(value, str) and value}))
        self._verify_source_file(row)
        values = MappingProxyType(dict(category_row))
        return CotObservation(
            market_code=market_code, report_type=report_type, category=category, series=series,
            report_date=current_report_date, available_at_utc=row.get("available_at_utc"),
            available_after_utc=row.get("available_after_utc"), release_precision=precision,
            version_sha256=str(row.get("version_sha256") or ""), raw_row_sha256=str(row.get("raw_row_sha256") or ""),
            source_sha256=source_sha, source_sha256s=sources, source_url=row.get("source_url"),
            source_row=row.get("source_row"), long=long, short=short, spread=spread,
            open_interest=_number(row.get("open_interest")), net=net,
            previous_report_date=previous_report_date, change_long=change_long, change_short=change_short,
            previous_version_sha256=(str(previous[1].get("version_sha256") or "") if previous else None),
            previous_raw_row_sha256=(str(previous[1].get("raw_row_sha256") or "") if previous else None),
            change_net=change_net, change_spread=change_spread, change_available=change_available,
            change_reason=change_reason, values=values,
            base_manifest_sha256=row.get("_base_manifest_sha256", self.manifest_sha256),
            extension_manifest_sha256=row.get("_extension_manifest_sha256"),
            live_manifest_sha256=row.get("_live_manifest_sha256"),
            composite_manifest_sha256=row.get("_composite_manifest_sha256", self.manifest_sha256),
            live_release_receipt_sha256=row.get("_live_release_receipt_sha256"),
            correction_evidence_sha256=row.get("correction_evidence_sha256"),
            correction_receipt_sha256=row.get("correction_receipt_sha256"))

    def _previous_report_date(self, report_type: str, series: str, current: str) -> str | None:
        key = f"{report_type}:{series}"
        dates = self._report_date_index.get(key, ())
        position = bisect.bisect_left(dates, current) - 1
        return dates[position] if position >= 0 else None

    @staticmethod
    def _availability(row: dict) -> tuple[datetime, str] | None:
        exact = row.get("available_at_utc")
        if isinstance(exact, str) and exact:
            return _utc(exact), row.get("release_precision") or "instant"
        upper = row.get("available_after_utc")
        if isinstance(upper, str) and upper:
            return _utc(upper), row.get("release_precision") or "date_bound"
        return None

    def _validate_key(self, code: str, report_type: str, category: str, series: str) -> None:
        if not isinstance(code, str) or not code.isdigit() or len(code) != 6:
            raise ValueError("COT contract code must be the exact six-digit CFTC code")
        if report_type not in {"legacy", "disaggregated", "tff"}:
            raise ValueError("unsupported COT report type")
        if series not in {"futures_only", "combined"}:
            raise ValueError("series must be futures_only or combined")
        key = (code, report_type, series)
        if category not in self._categories_by_key.get(key, set()):
            raise CotUnavailable("requested COT key has no reconciled rows in the pinned data snapshot",
                                 market_code=code, report_type=report_type, category=category)

    def _verify_source_file(self, row: dict) -> None:
        if not self.verify_sources:
            return
        raw_sha = row.get("raw_row_sha256")
        version_sha = row.get("version_sha256")
        refs = [(row.get("source_file"), row.get("source_sha256")),
                (row.get("pre_source_file"), row.get("pre_source_sha256")),
                (row.get("release_evidence_file"), row.get("release_evidence_sha256")),
                (row.get("correction_evidence_file"), row.get("correction_evidence_sha256")),
                (row.get("correction_receipt_file"), row.get("correction_receipt_sha256"))]
        refs = [(rel, expected) for rel, expected in refs if rel is not None or expected is not None]
        missing = not (refs and all(isinstance(rel, str) and isinstance(expected, str)
                                    for rel, expected in refs)
                       and isinstance(raw_sha, str) and isinstance(version_sha, str))
        if missing:
            if self.allow_test_fixture:
                return
            raise CotUnavailable("COT observation is missing raw-row, version, or source-file SHA evidence")
        for name, value in (("raw row", raw_sha), ("version", version_sha),
                            *(("source", expected) for _, expected in refs)):
            if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
                raise CotUnavailable(f"COT {name} SHA-256 evidence is malformed")
        for rel, expected in refs:
            entry = self._source_files.get(rel) if isinstance(self._source_files, dict) else None
            if not isinstance(entry, dict) or entry.get("sha256") != expected:
                raise CotUnavailable("COT source file is absent from the pinned source manifest")
            if self._source_resolver is None:
                safe_path = (self.root / rel).resolve()
                if safe_path != self.root and self.root not in safe_path.parents:
                    raise CotUnavailable("COT source path escaped the pinned snapshot")
            else:
                try:
                    safe_path = Path(self._source_resolver(rel)).resolve()
                except Exception as exc:
                    raise CotUnavailable("COT pinned source resolver rejected the source path") from exc
            if rel in self._verified_source_paths:
                continue
            try:
                actual_digest = hashlib.sha256(safe_path.read_bytes()).hexdigest()
            except OSError as exc:
                raise CotUnavailable("pinned COT source file is missing") from exc
            if actual_digest != expected:
                raise CotUnavailable("pinned COT source file SHA-256 mismatch")
            self._verified_source_paths.add(rel)
