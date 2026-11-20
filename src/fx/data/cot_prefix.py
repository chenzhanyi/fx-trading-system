"""Requirement-scoped, lazily loaded historical COT warmup prefix.

The main frozen snapshot remains authoritative for report values and identity.
This adapter consults a separately pinned prefix only when a frozen requirement
cannot obtain its requested history from the main timeline.
"""
from __future__ import annotations

from types import MappingProxyType


class _WarmupObservation:
    __slots__ = ("_observation", "_overrides")

    def __init__(self, observation, **overrides):
        object.__setattr__(self, "_observation", observation)
        object.__setattr__(self, "_overrides", MappingProxyType(overrides))

    def __getattr__(self, name):
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._observation, name)

    def __setattr__(self, _name, _value):
        raise AttributeError("COT observation is immutable")


class CotWarmupStore:
    """Overlay an explicitly authorized prefix without changing frozen identities."""

    def __init__(self, main_store, prefix_manifest_sha256: str, requirements, prefix_loader):
        if (not isinstance(prefix_manifest_sha256, str) or len(prefix_manifest_sha256) != 64
                or any(char not in "0123456789abcdef" for char in prefix_manifest_sha256)):
            raise ValueError("COT warmup prefix needs an immutable manifest SHA")
        self._main = main_store
        self.release_time_policy = getattr(main_store, "release_time_policy", None)
        self._prefix_sha = prefix_manifest_sha256
        self._prefix_loader = prefix_loader
        self._prefix = None
        self._allowed = {}
        for req in requirements:
            fields = set(req.get("fields") or ())
            minimum = int(req.get("minimum_history_reports", 1))
            if minimum > 1 or any(field.startswith("change_") for field in fields):
                key = (req["contract_code"], req["report_type"], req["category"], req["series"])
                self._allowed[key] = {"minimum": minimum,
                                      "needs_change": any(field.startswith("change_") for field in fields)}
        self.manifest_sha256 = getattr(main_store, "manifest_sha256", None)
        self.base_manifest_sha256 = (getattr(main_store, "base_manifest_sha256", None)
                                     or self.manifest_sha256)
        self.extension_manifest_sha256 = getattr(main_store, "extension_manifest_sha256", None)
        self.live_manifest_sha256 = getattr(main_store, "live_manifest_sha256", None)
        self.composite_manifest_sha256 = getattr(main_store, "composite_manifest_sha256", None)
        self.live_feed_id = (getattr(main_store, "live_feed_id", None)
                             or getattr(main_store, "feed_id", None))
        self.feed_id = self.live_feed_id
        self._view = getattr(main_store, "_view", main_store)

    def _is_allowed(self, key) -> bool:
        return key in self._allowed

    def _open_prefix(self):
        if self._prefix is None:
            prefix = self._prefix_loader(self._prefix_sha)
            if (self.release_time_policy is not None
                    and getattr(prefix, "release_time_policy", None) != self.release_time_policy):
                prefix = prefix.with_release_time_policy(self.release_time_policy)
            if getattr(prefix, "manifest_sha256", None) != self._prefix_sha:
                raise ValueError("COT warmup prefix manifest SHA mismatch")
            self._check_calendar(prefix)
            self._prefix = prefix
        return self._prefix

    def _check_calendar(self, prefix):
        prefix_view = getattr(prefix, "_view", prefix)
        main_view = self._view
        prefix_calendar = getattr(prefix_view, "_report_date_index", None)
        main_calendar = getattr(main_view, "_report_date_index", None)
        if not isinstance(prefix_calendar, dict) or not isinstance(main_calendar, dict):
            raise ValueError("COT warmup/main store lacks a pinned report calendar")
        for key in set(prefix_calendar) & set(main_calendar):
            before, after = prefix_calendar[key], main_calendar[key]
            if before and after and before[-1] >= after[0]:
                raise ValueError(f"COT warmup prefix overlaps main history calendar: {key}")

    def _identity(self, row, *, prefix=False, previous=None):
        overrides = {}
        if prefix:
            overrides.update(base_manifest_sha256=self.base_manifest_sha256,
                             extension_manifest_sha256=self.extension_manifest_sha256,
                             live_manifest_sha256=self.live_manifest_sha256,
                             composite_manifest_sha256=self.composite_manifest_sha256,
                             warmup_manifest_sha256=self._prefix_sha)
        if previous is not None:
            previous_sources = tuple(getattr(previous, "source_sha256s", ()) or ())
            sources = set(getattr(row, "source_sha256s", ()) or ()) | set(previous_sources)
            long, short = getattr(row, "long", None), getattr(row, "short", None)
            prev_long, prev_short = getattr(previous, "long", None), getattr(previous, "short", None)
            spread, prev_spread = getattr(row, "spread", None), getattr(previous, "spread", None)
            change_long = long - prev_long if long is not None and prev_long is not None else None
            change_short = short - prev_short if short is not None and prev_short is not None else None
            change_net = ((long - short) - (prev_long - prev_short)
                          if None not in (long, short, prev_long, prev_short) else None)
            change_spread = spread - prev_spread if spread is not None and prev_spread is not None else None
            overrides.update(previous_report_date=previous.report_date,
                previous_version_sha256=previous.version_sha256,
                previous_raw_row_sha256=previous.raw_row_sha256,
                change_long=change_long, change_short=change_short, change_net=change_net,
                change_spread=change_spread,
                change_available=change_long is not None and change_short is not None,
                change_reason=None if change_long is not None and change_short is not None else
                    "previous report is present but required position fields are missing",
                source_sha256s=tuple(sorted(sources)),
                warmup_manifest_sha256=self._prefix_sha)
        return _WarmupObservation(row, **overrides) if overrides else row

    def as_of(self, contract_code, report_type, category, decision_time, *, series="futures_only"):
        from .cot import CotUnavailable
        key = (contract_code, report_type, category, series)
        try:
            observation = self._main.as_of(contract_code, report_type, category,
                                           decision_time, series=series)
        except CotUnavailable:
            if not self._is_allowed(key):
                raise
            prefix = self._open_prefix()
            rows = prefix.history(contract_code, report_type, category, decision_time,
                                  series=series, count=1)
            if not rows:
                raise
            return self._identity(rows[-1], prefix=True)
        if not self._is_allowed(key) or getattr(observation, "previous_report_date", None) is not None:
            return observation
        prefix = self._open_prefix()
        previous_rows = prefix.history(contract_code, report_type, category, decision_time,
                                       series=series, count=1)
        if not previous_rows or previous_rows[-1].report_date >= observation.report_date:
            return observation
        previous = self._identity(previous_rows[-1], prefix=True)
        return self._identity(observation, previous=previous)

    def history(self, contract_code, report_type, category, decision_time, *, series="futures_only", count=None):
        rows = tuple(self._main.history(contract_code, report_type, category,
                                        decision_time, series=series, count=count))
        key = (contract_code, report_type, category, series)
        policy = self._allowed.get(key) or {}
        minimum = policy.get("minimum", 1)
        bridge_change = bool(rows and policy.get("needs_change")
                             and getattr(rows[0], "previous_report_date", None) is None)
        if (not self._is_allowed(key) or count is None
                or (len(rows) >= count and not bridge_change) or count < minimum):
            return rows
        prefix = self._open_prefix()
        if bridge_change and len(rows) >= count:
            prefix_rows = tuple(prefix.history(contract_code, report_type, category,
                decision_time, series=series, count=1))
            if (prefix_rows and prefix_rows[-1].report_date < rows[0].report_date):
                prior = self._identity(prefix_rows[-1], prefix=True)
                return (self._identity(rows[0], previous=prior), *rows[1:])
            return rows
        prefix_rows = tuple(prefix.history(contract_code, report_type, category,
                                           decision_time, series=series,
                                           count=max(1, count - len(rows))))
        if not prefix_rows:
            return rows
        if not rows:
            return tuple(self._identity(row, prefix=True) for row in prefix_rows[-count:])
        if prefix_rows[-1].report_date >= rows[0].report_date:
            raise ValueError("COT warmup observations overlap or follow the base history")
        prefix_rows = tuple(self._identity(row, prefix=True) for row in prefix_rows)
        first = rows[0]
        if first.previous_report_date not in (None, prefix_rows[-1].report_date):
            raise ValueError("COT main first row points to a different previous report than warmup")
        rows = (self._identity(first, previous=prefix_rows[-1]), *rows[1:])
        return (*prefix_rows, *rows)

