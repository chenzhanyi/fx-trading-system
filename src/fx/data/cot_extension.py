"""Pinned, independent historical COT extension over a frozen base snapshot.

The extension composes verified observations for as-of queries without changing
the base manifest or the append-only live feed. It is intended for explicitly
authorized intervals beyond the base snapshot's coverage (for example a
second-round qualification); callers must pin both manifest digests.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from typing import Any

from .cot import CotStore


def _canonical_sha(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_time(value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("COT release bound must include an offset")
    return parsed


class CotExtensionStore:
    """Read-only base + historical-extension + optional live-head timeline.

    Both inputs must be independently opened CotStores with source verification
    enabled. Extension report dates must begin strictly after the base calendar
    for every report type/series, preventing an extension from silently
    replacing frozen historical rows.
    """

    def __init__(self, base_store: CotStore, extension_store: CotStore, *,
                 live_store=None,
                 expected_base_manifest_sha256: str | None = None,
                 expected_extension_manifest_sha256: str | None = None,
                 expected_live_manifest_sha256: str | None = None,
                 release_time_policy: str | None = None):
        if not isinstance(base_store, CotStore) or not isinstance(extension_store, CotStore):
            raise TypeError("COT extension needs two verified CotStore instances")
        if not base_store.verify_sources or not extension_store.verify_sources:
            raise ValueError("COT extension requires source verification on both snapshots")
        if (expected_base_manifest_sha256 is not None
                and base_store.manifest_sha256 != expected_base_manifest_sha256):
            raise ValueError("COT extension base manifest pin mismatch")
        if (expected_extension_manifest_sha256 is not None
                and extension_store.manifest_sha256 != expected_extension_manifest_sha256):
            raise ValueError("COT extension manifest pin mismatch")
        declared_base = (extension_store._manifest.get("build_info") or {}).get(
            "extension_of_base_manifest_sha256")
        if declared_base != base_store.manifest_sha256:
            raise ValueError("COT extension manifest is not bound to this frozen base SHA")
        live_view = getattr(live_store, "_view", None) if live_store is not None else None
        if live_store is not None:
            if (not isinstance(live_view, CotStore)
                    or getattr(live_store, "base_manifest_sha256", None) != base_store.manifest_sha256):
                raise ValueError("COT live head is not based on the same frozen historical manifest")
            if not live_view.verify_sources:
                raise ValueError("COT live timeline requires source verification")
            if (expected_live_manifest_sha256 is not None
                    and getattr(live_store, "live_manifest_sha256", None) != expected_live_manifest_sha256):
                raise ValueError("COT live head pin mismatch")
        elif expected_live_manifest_sha256 is not None:
            raise ValueError("a live manifest pin was supplied without a pinned live store")

        base_calendar = base_store._report_date_index
        extension_calendar = extension_store._report_date_index
        merged_calendar: dict[str, list[str]] = {}
        for key in sorted(set(base_calendar) | set(extension_calendar)):
            base_dates = tuple(base_calendar.get(key, ()))
            extension_dates = tuple(extension_calendar.get(key, ()))
            if base_dates and extension_dates and date.fromisoformat(extension_dates[0]) <= date.fromisoformat(base_dates[-1]):
                raise ValueError(f"COT extension overlaps frozen base report calendar: {key}")
            merged_calendar[key] = list(base_dates + extension_dates)
        if live_view is not None:
            for key, days in live_view._report_date_index.items():
                target = merged_calendar.setdefault(key, [])
                target.extend(day for day in days if day not in target)
                target.sort()

        sources: dict[str, dict] = {}
        source_resolver_map: dict[str, tuple[CotStore, str]] = {}

        def add_sources(prefix: str, store: CotStore) -> None:
            for original, entry in store._source_files.items():
                if not isinstance(original, str) or not isinstance(entry, dict):
                    raise ValueError("COT extension source manifest contains malformed entries")
                rel = f"{prefix}/{original}"
                sources[rel] = dict(entry)
                source_resolver_map[rel] = (store, original)

        add_sources("base", base_store)
        add_sources("extension", extension_store)
        if live_view is not None:
            for original, entry in live_view._source_files.items():
                if not isinstance(original, str) or not original.startswith("live/") or not isinstance(entry, dict):
                    continue
                rel = f"livefeed/{original}"
                sources[rel] = dict(entry)
                source_resolver_map[rel] = (live_view, original)

        live_sha = getattr(live_store, "live_manifest_sha256", None) if live_store is not None else None
        live_rows = []
        if live_view is not None:
            live_rows = [row for row in live_view._observations
                         if isinstance(row, dict) and row.get("_live_release_receipt_sha256")]
            self._verify_live_overlaps(base_store._observations + extension_store._observations,
                                      live_rows, live_view._source_files)
        base_rows = self._copy_rows(base_store._observations, "base", base_store.manifest_sha256,
                                    extension_store.manifest_sha256, live_sha)
        extension_rows = self._copy_rows(extension_store._observations, "extension",
                                          base_store.manifest_sha256,
                                          extension_store.manifest_sha256, live_sha)
        timeline_live_rows = self._copy_rows(live_rows, "livefeed", base_store.manifest_sha256,
                                             extension_store.manifest_sha256, live_sha)
        body = {
            "schema": "fx-cot-snapshot-v1",
            "requirements": {},
            "report_dates": merged_calendar,
            "source_files": sources,
            "observations": base_rows + extension_rows + timeline_live_rows,
            "build_info": {
                "kind": "independent_historical_extension",
                "base_manifest_sha256": base_store.manifest_sha256,
                "extension_manifest_sha256": extension_store.manifest_sha256,
                "live_manifest_sha256": live_sha,
            },
        }
        self.base_manifest_sha256 = base_store.manifest_sha256
        self.extension_manifest_sha256 = extension_store.manifest_sha256
        self.coverage_watermark = (extension_store._manifest.get("build_info") or {}).get(
            "official_coverage_watermark")
        if self.coverage_watermark is not None:
            watermark = self.coverage_watermark
            if (not isinstance(watermark, dict)
                    or not isinstance(watermark.get("index_sha256"), str)
                    or not isinstance(watermark.get("index_receipt_sha256"), str)
                    or not isinstance(watermark.get("observed_through_report_date"), str)
                    or not isinstance(watermark.get("retrieved_at_utc"), str)):
                raise ValueError("COT extension coverage watermark is malformed")
            if (not any(entry.get("sha256") == watermark["index_sha256"]
                        for entry in extension_store._source_files.values())
                    or not any(entry.get("sha256") == watermark["index_receipt_sha256"]
                               for entry in extension_store._source_files.values())):
                raise ValueError("COT extension coverage watermark is not pinned by source files")
            date.fromisoformat(watermark["observed_through_report_date"])
            _parse_time(watermark["retrieved_at_utc"])
        self.manifest_sha256 = self.base_manifest_sha256
        if release_time_policy is None:
            release_time_policy = getattr(base_store, "release_time_policy", None)
        if release_time_policy not in CotStore.RELEASE_TIME_POLICIES | {None}:
            raise ValueError("unsupported COT release-time policy")
        self.release_time_policy = release_time_policy
        self.composite_manifest_sha256 = _canonical_sha({
            "schema": "fx-cot-timeline-v1" if live_sha else "fx-cot-extension-composite-v1",
            "base_manifest_sha256": self.base_manifest_sha256,
            "extension_manifest_sha256": self.extension_manifest_sha256,
            **({"live_manifest_sha256": live_sha} if live_sha else {}),
        })
        self.live_manifest_sha256 = live_sha
        self.live_feed_id = getattr(live_store, "feed_id", None) if live_store is not None else None
        self._live_store = live_store
        self._source_stores = source_resolver_map

        def resolve_source(rel: str):
            try:
                store, original = source_resolver_map[rel]
            except KeyError as exc:
                raise ValueError("COT extension source is not in either pinned manifest") from exc
            # The regular CotStore verifies the bytes against its source index on
            # first read. Return its already constrained local source path.
            if store is live_view:
                resolver = getattr(store, "_source_resolver", None)
                if resolver is None:
                    raise ValueError("COT live source resolver is unavailable")
                return resolver(original)
            path = (store.root / original).resolve()
            if path != store.root and store.root not in path.parents:
                raise ValueError("COT extension source escaped its pinned root")
            return path

        self._view = CotStore(base_store.root, body, verify_sources=True,
                              allow_test_fixture=(base_store.allow_test_fixture
                                                  and extension_store.allow_test_fixture),
                              source_resolver=resolve_source,
                              release_time_policy=release_time_policy)
        # Keep the separately verified source indexes reachable to consumers.
        self._base_store = base_store
        self._extension_store = extension_store

    @staticmethod
    def _copy_rows(rows: list[dict], prefix: str, base_sha: str, extension_sha: str,
                   live_sha: str | None) -> list[dict]:
        out = []
        for original in rows:
            row = dict(original)
            for field in ("source_file", "pre_source_file", "release_evidence_file",
                          "correction_evidence_file", "correction_receipt_file"):
                value = row.get(field)
                if value is not None:
                    row[field] = f"{prefix}/{value}"
            row["_base_manifest_sha256"] = base_sha
            row["_extension_manifest_sha256"] = extension_sha
            if live_sha is not None:
                row["_live_manifest_sha256"] = live_sha
            if live_sha is not None:
                row["_composite_manifest_sha256"] = _canonical_sha({
                    "schema": "fx-cot-timeline-v1",
                    "base_manifest_sha256": base_sha,
                    "extension_manifest_sha256": extension_sha,
                    "live_manifest_sha256": live_sha,
                })
            else:
                row["_composite_manifest_sha256"] = _canonical_sha({
                    "schema": "fx-cot-extension-composite-v1",
                "base_manifest_sha256": base_sha,
                "extension_manifest_sha256": extension_sha,
            })
            out.append(row)
        return out

    @staticmethod
    def _verify_live_overlaps(extension_rows: list[dict], live_rows: list[dict],
                              live_sources: dict[str, dict]) -> None:
        """Do not treat a later fetch as proof of a changed historical value."""
        by_key: dict[tuple[str, str, str, str], list[dict]] = {}
        for row in extension_rows:
            key = (row.get("report_type"), row.get("series"), row.get("market_code"), row.get("report_date"))
            by_key.setdefault(key, []).append(row)
        for live in live_rows:
            key = (live.get("report_type"), live.get("series"), live.get("market_code"), live.get("report_date"))
            for old in by_key.get(key, ()):
                same_values = (old.get("categories") == live.get("categories")
                               and old.get("open_interest") == live.get("open_interest"))
                if same_values:
                    continue
                evidence = (
                    (live.get("correction_evidence_file"), live.get("correction_evidence_sha256")),
                    (live.get("correction_receipt_file"), live.get("correction_receipt_sha256")),
                )
                if not all(isinstance(path, str) and isinstance(digest, str)
                           and len(digest) == 64 and live_sources.get(path, {}).get("sha256") == digest
                           for path, digest in evidence):
                    raise ValueError("changed overlapping COT values need pinned official correction notice and receipt")
                prior_bound = old.get("available_at_utc") or old.get("available_after_utc")
                live_bound = live.get("available_at_utc") or live.get("available_after_utc")
                if not isinstance(prior_bound, str) or not isinstance(live_bound, str):
                    raise ValueError("changed overlapping COT values lack ordered availability bounds")
                if _parse_time(live_bound) <= _parse_time(prior_bound):
                    raise ValueError("corrected COT value is not available after the extension value")

    @property
    def source_file_sha256s(self) -> tuple[str, ...]:
        values = set(self._base_store.source_file_sha256s) | set(self._extension_store.source_file_sha256s)
        if self._live_store is not None:
            values.update(self._live_store.source_file_sha256s)
        return tuple(sorted(values))

    @property
    def _report_date_index(self):
        return self._view._report_date_index

    def as_of(self, *args, **kwargs):
        return self._view.as_of(*args, **kwargs)

    def history(self, *args, **kwargs):
        return self._view.history(*args, **kwargs)
