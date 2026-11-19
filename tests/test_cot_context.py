from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.data.cot_context import (CotContextError, adapt_strategy, interval_coverage,
                                 validate_cot_evidence, _canonical_hash)
from fx.data.cot import CotStore


REQ = [{"id": "eur_noncommercial", "contract_code": "099741", "report_type": "legacy",
        "category": "noncommercial", "series": "futures_only", "fields": ["long", "short", "net"]}]


@dataclass(frozen=True)
class Observation:
    market_code: str = "099741"
    report_type: str = "legacy"
    category: str = "noncommercial"
    series: str = "futures_only"
    report_date: str = "2020-01-07"
    available_at_utc: object = pd.Timestamp("2020-01-10T20:30:00Z")
    available_after_utc: object = None
    release_precision: str = "timestamp"
    version_sha256: str = "a" * 64
    raw_row_sha256: str = "b" * 64
    source_sha256: str = "c" * 64
    source_sha256s: tuple[str, ...] = ("c" * 64,)
    base_manifest_sha256: str | None = None
    extension_manifest_sha256: str | None = None
    live_manifest_sha256: str | None = None
    composite_manifest_sha256: str | None = None
    live_release_receipt_sha256: str | None = None
    correction_evidence_sha256: str | None = None
    correction_receipt_sha256: str | None = None
    source_url: str = "https://example.invalid/cftc.csv"
    source_row: int = 20
    values: object = None
    previous_report_date: str = "2019-12-31"
    change: object = None

    def __post_init__(self):
        object.__setattr__(self, "values", {"long": 10, "short": 4, "net": 6})
        object.__setattr__(self, "long", 10)
        object.__setattr__(self, "short", 4)
        object.__setattr__(self, "spread", 2)
        object.__setattr__(self, "open_interest", 100)


class Store:
    manifest_sha256 = "d" * 64
    source_file_sha256s = ("e" * 64,)

    def __init__(self, observation=None):
        self.observation = observation or Observation()
        self.calls = []

    def as_of(self, *args, **kwargs):
        self.calls.append(("as_of", args, kwargs))
        return self.observation

    def history(self, *args, **kwargs):
        self.calls.append(("history", args, kwargs))
        return [self.observation]


class Context:
    symbol = "EURUSD"
    position = None

    def __init__(self, now):
        self.now = pd.Timestamp(now)

    def bars(self, timeframe, count):
        return (timeframe, count)


class Strategy:
    COT_REQUIREMENTS = REQ

    def on_bar(self, ctx):
        return {"now": ctx.now, "bars": ctx.bars("D1", 10), "net": ctx.cot.as_of("eur_noncommercial").values["net"]}


def test_cot_facade_uses_engine_decision_time_and_proves_source():
    store = Store()
    adapted = adapt_strategy(Strategy(), store)
    result = adapted.on_bar(Context("2020-01-10T20:31:00Z"))
    assert result["now"] == pd.Timestamp("2020-01-10T20:31:00Z")
    assert result["bars"] == ("D1", 10)
    assert result["net"] == 6
    _, args, kwargs = store.calls[0]
    assert args == ("099741", "legacy", "noncommercial", pd.Timestamp("2020-01-10T20:31:00Z"))
    assert kwargs == {"series": "futures_only"}
    evidence = adapted.evidence()
    assert evidence["schema"] == "fx-cot-use-v1"
    assert evidence["manifest_sha256"] == store.manifest_sha256
    assert evidence["source_file_sha256s"] == ["c" * 64]
    assert evidence["observations"][0]["available_at_utc"] == "2020-01-10T20:30:00Z"
    assert evidence["decision_count"] == 1 and evidence["decision_chain_sha256"]
    assert evidence["evidence_sha256"]


def test_cot_pct_fields_are_derived_from_pinned_row_and_reject_zero_oi():
    requirement = {**REQ[0], "fields": ["pct_long", "pct_short", "pct_spreading"]}

    class Percentages(Strategy):
        COT_REQUIREMENTS = [requirement]
        def on_bar(self, ctx):
            return ctx.cot.as_of("eur_noncommercial")

    adapted = adapt_strategy(Percentages(), Store())
    adapted.on_bar(Context("2020-01-10T20:31:00Z"))
    values = adapted.evidence()["observations"][0]["required_values"]
    assert values == {"pct_long": 10.0, "pct_short": 4.0, "pct_spreading": 2.0}

    bad = Observation()
    object.__setattr__(bad, "open_interest", 0)
    with pytest.raises(CotContextError, match="OI 分母無效"):
        adapt_strategy(Percentages(), Store(bad)).on_bar(Context("2020-01-10T20:31:00Z"))


def test_cot_equal_to_decision_time_is_rejected():
    store = Store(Observation(available_at_utc=pd.Timestamp("2020-01-10T20:31:00Z")))
    adapted = adapt_strategy(Strategy(), store)
    with pytest.raises(CotContextError, match="未早於"):
        adapted.on_bar(Context("2020-01-10T20:31:00Z"))


def test_cot_missing_release_provenance_is_rejected():
    store = Store(Observation(available_at_utc=None, available_after_utc=None, release_precision="date_only"))
    adapted = adapt_strategy(Strategy(), store)
    with pytest.raises(CotContextError, match="發布時刻證據"):
        adapted.on_bar(Context("2020-01-10T20:31:00Z"))


def test_strategy_cannot_query_undeclared_market_or_category():
    class Undeclared(Strategy):
        def on_bar(self, ctx):
            return ctx.cot.as_of("gold_managed_money")

    with pytest.raises(CotContextError, match="未宣告"):
        adapt_strategy(Undeclared(), Store()).on_bar(Context("2020-01-10T20:31:00Z"))


def test_every_strategy_decision_must_consume_all_declared_requirements():
    class IgnoresCot(Strategy):
        def on_bar(self, ctx):
            return None
    with pytest.raises(CotContextError, match="未讀取所有已核准"):
        adapt_strategy(IgnoresCot(), Store()).on_bar(Context("2020-01-10T20:31:00Z"))


def test_compact_evidence_and_review_action_evidence_validate_against_binding():
    adapted = adapt_strategy(Strategy(), Store())
    adapted.on_bar(Context("2020-01-10T20:31:00Z"))
    evidence = adapted.evidence(include_actions=True)
    binding = {"cot_data_manifest_sha256": "d" * 64,
               "requirements_sha256": evidence["requirements_sha256"],
               "requirements": REQ}
    assert validate_cot_evidence(evidence, binding, require_actions=True)
    legacy_large_manifest = dict(evidence, source_file_sha256s=sorted({"c" * 64, "e" * 64}))
    legacy_large_manifest["evidence_sha256"] = _canonical_hash({
        k: v for k, v in legacy_large_manifest.items() if k != "evidence_sha256"})
    assert validate_cot_evidence(legacy_large_manifest, binding, require_actions=True)
    evidence["action_decisions"] = []
    evidence["evidence_sha256"] = _canonical_hash({k: v for k, v in evidence.items() if k != "evidence_sha256"})
    assert not validate_cot_evidence(evidence, binding, require_actions=True)


def test_live_shadow_evidence_binds_feed_head_and_selected_receipt():
    class LiveObservation(Observation):
        base_manifest_sha256 = "d" * 64
        live_manifest_sha256 = "f" * 64
        composite_manifest_sha256 = "1" * 64
        live_release_receipt_sha256 = "2" * 64

    class LiveStore(Store):
        base_manifest_sha256 = "d" * 64
        live_manifest_sha256 = "f" * 64
        composite_manifest_sha256 = "1" * 64
        feed_id = "3" * 64

        def __init__(self):
            super().__init__(LiveObservation(base_manifest_sha256="d" * 64,
                                             live_manifest_sha256="f" * 64,
                                             composite_manifest_sha256="1" * 64,
                                             live_release_receipt_sha256="2" * 64))

    adapted = adapt_strategy(Strategy(), LiveStore())
    adapted.on_bar(Context("2020-01-10T20:31:00Z"))
    evidence = adapted.evidence()
    binding = {"cot_data_manifest_sha256": "d" * 64, "cot_live_feed_id": "3" * 64,
               "requirements_sha256": evidence["requirements_sha256"], "requirements": REQ}
    assert validate_cot_evidence(evidence, binding, require_live=True,
                                 expected_live_manifest_sha256="f" * 64,
                                 expected_composite_manifest_sha256="1" * 64)
    assert evidence["observations"][0]["live_release_receipt_sha256"] == "2" * 64
    assert not validate_cot_evidence(evidence, binding, require_live=True,
                                     expected_live_manifest_sha256="e" * 64)
    evidence["observations"][0]["live_release_receipt_sha256"] = "4" * 64
    assert not validate_cot_evidence(evidence, binding, require_live=True)


def test_second_round_evidence_pins_extension_together_with_live_head():
    extension_sha = "5" * 64

    class ExtensionObservation(Observation):
        base_manifest_sha256 = "d" * 64
        extension_manifest_sha256 = extension_sha
        live_manifest_sha256 = "f" * 64
        composite_manifest_sha256 = "1" * 64
        live_release_receipt_sha256 = "2" * 64

    class ExtensionStore(Store):
        base_manifest_sha256 = "d" * 64
        extension_manifest_sha256 = extension_sha
        live_manifest_sha256 = "f" * 64
        composite_manifest_sha256 = "1" * 64
        feed_id = "3" * 64

        def __init__(self):
            super().__init__(ExtensionObservation(base_manifest_sha256="d" * 64,
                extension_manifest_sha256=extension_sha, live_manifest_sha256="f" * 64,
                composite_manifest_sha256="1" * 64, live_release_receipt_sha256="2" * 64))

    adapted = adapt_strategy(Strategy(), ExtensionStore())
    adapted.on_bar(Context("2024-03-10T20:31:00Z"))
    evidence = adapted.evidence(include_actions=True)
    binding = {"cot_data_manifest_sha256": "d" * 64, "cot_live_feed_id": "3" * 64,
               "requirements_sha256": evidence["requirements_sha256"], "requirements": REQ}
    assert validate_cot_evidence(evidence, binding, require_actions=True, require_live=True,
        expected_extension_manifest_sha256=extension_sha,
        expected_live_manifest_sha256="f" * 64,
        expected_composite_manifest_sha256="1" * 64)
    assert not validate_cot_evidence(evidence, binding, require_actions=True, require_live=True,
        expected_extension_manifest_sha256="6" * 64,
        expected_live_manifest_sha256="f" * 64,
        expected_composite_manifest_sha256="1" * 64)


def test_history_is_count_bounded_and_decision_time_is_bound_internally():
    class History(Strategy):
        def on_bar(self, ctx):
            return ctx.cot.history("eur_noncommercial", lookback_reports=4)

    store = Store()
    adapted = adapt_strategy(History(), store)
    assert len(adapted.on_bar(Context("2020-01-10T20:31:00Z"))) == 1
    _, args, kwargs = store.calls[0]
    assert args[-1] == pd.Timestamp("2020-01-10T20:31:00Z")
    assert kwargs == {"series": "futures_only", "count": 4}
    class TooMany(Strategy):
        def on_bar(self, ctx):
            return ctx.cot.history("eur_noncommercial", lookback_reports=521)
    with pytest.raises(CotContextError, match="1–520"):
        adapt_strategy(TooMany(), store).on_bar(Context("2020-01-10T20:31:00Z"))


def test_authorized_consecutive_report_requirement_rejects_short_or_gapped_history():
    requirement = {**REQ[0], "minimum_history_reports": 4}

    class RequiresFour(Strategy):
        COT_REQUIREMENTS = [requirement]

        def on_bar(self, ctx):
            return ctx.cot.history("eur_noncommercial", lookback_reports=4)

    with pytest.raises(CotContextError, match="尚未取得作者要求的連續 4 份"):
        adapt_strategy(RequiresFour(), Store()).on_bar(Context("2020-01-10T20:31:00Z"))

    dates = ["2019-12-10", "2019-12-17", "2019-12-24", "2019-12-31"]
    rows = [Observation(report_date=day,
                        previous_report_date=(dates[index - 1] if index else "2019-12-03"))
            for index, day in enumerate(dates)]

    class FullHistoryStore(Store):
        def history(self, *args, **kwargs):
            return rows

    assert len(adapt_strategy(RequiresFour(), FullHistoryStore()).on_bar(
        Context("2020-01-10T20:31:00Z"))) == 4
    rows[2] = Observation(report_date=dates[2], previous_report_date="2019-12-18")
    with pytest.raises(CotContextError, match="報告序列不連續"):
        adapt_strategy(RequiresFour(), FullHistoryStore()).on_bar(Context("2020-01-10T20:31:00Z"))


def test_as_of_read_cannot_satisfy_minimum_history_requirement():
    requirement = {**REQ[0], "minimum_history_reports": 52}

    class AsOfOnly(Strategy):
        COT_REQUIREMENTS = [requirement]
        def on_bar(self, ctx):
            return ctx.cot.as_of("eur_noncommercial")

    with pytest.raises(CotContextError, match="未核實作者要求的連續歷史報告"):
        adapt_strategy(AsOfOnly(), Store()).on_bar(Context("2020-01-10T20:31:00Z"))


def test_history_decision_chain_covers_earlier_rows_and_previous_versions():
    requirement = [{**REQ[0], "minimum_history_reports": 2}]

    class HistoryStrategy:
        COT_REQUIREMENTS = requirement
        def on_bar(self, ctx):
            return ctx.cot.history("eur_noncommercial", lookback_reports=2)

    def run(earlier_version):
        rows = [
            SimpleNamespace(market_code="099741", report_type="legacy", category="noncommercial",
                series="futures_only", report_date="2019-12-24",
                available_at_utc=pd.Timestamp("2020-01-01T00:00:00Z"), available_after_utc=None,
                release_precision="timestamp", version_sha256=earlier_version, raw_row_sha256="1" * 64,
                source_sha256="2" * 64, source_sha256s=("2" * 64,), source_url="https://example.invalid",
                source_row=1, values={"long": 10, "short": 4, "net": 6}, previous_report_date="2019-12-17"),
            SimpleNamespace(market_code="099741", report_type="legacy", category="noncommercial",
                series="futures_only", report_date="2019-12-31",
                available_at_utc=pd.Timestamp("2020-01-08T00:00:00Z"), available_after_utc=None,
                release_precision="timestamp", version_sha256="3" * 64, raw_row_sha256="4" * 64,
                source_sha256="5" * 64, source_sha256s=("2" * 64, "5" * 64), source_url="https://example.invalid",
                source_row=2, values={"long": 10, "short": 4, "net": 6}, previous_report_date="2019-12-24",
                previous_version_sha256=earlier_version, previous_raw_row_sha256="1" * 64),
        ]
        class HistoryStore(Store):
            def history(self, *_args, **_kwargs):
                return rows
        strategy = adapt_strategy(HistoryStrategy(), HistoryStore())
        strategy.on_bar(Context("2020-01-10T20:31:00Z"))
        return strategy.evidence()

    original = run("a" * 64)
    revised = run("b" * 64)
    assert original["observations"][-1]["version_sha256"] == revised["observations"][-1]["version_sha256"]
    assert original["decision_chain_sha256"] != revised["decision_chain_sha256"]


def test_invalid_frozen_requirements_or_unpinned_store_fail_closed():
    class BadCode(Strategy):
        COT_REQUIREMENTS = [{**REQ[0], "contract_code": "EURUSD"}]
    with pytest.raises(CotContextError, match="六位"):
        adapt_strategy(BadCode(), Store())

    class NoStore(Strategy):
        pass
    with pytest.raises(CotContextError, match="沒有已核實"):
        adapt_strategy(NoStore(), None)

    class NoManifest(Store):
        manifest_sha256 = "not-a-sha"
    with pytest.raises(CotContextError, match="manifest SHA"):
        adapt_strategy(Strategy(), NoManifest())


def test_interval_coverage_refuses_pre_start_staleness_and_calendar_gaps():
    class CoverageStore:
        base_manifest_sha256 = "d" * 64
        live_manifest_sha256 = "e" * 64
        composite_manifest_sha256 = "f" * 64

        def __init__(self, dates):
            self._view = type("View", (), {"_report_date_index": {"legacy:futures_only": tuple(dates)}})()
            self.rows = [Observation(report_date=day, version_sha256=f"{index + 1:064x}")
                         for index, day in enumerate(dates)]
            self.rows = [Observation(report_date=row.report_date,
                version_sha256=row.version_sha256, available_at_utc=pd.Timestamp("2024-01-01T00:00:00Z"))
                for row in self.rows]
            self.start_row = Observation(report_date="2023-12-26")
            self.end_row = self.rows[-1]

        def as_of(self, _code, _type, _category, decision, *, series):
            return self.start_row if pd.Timestamp(decision) < pd.Timestamp("2024-01-15T00:00:00Z") else self.end_row

        def history(self, *_args, **_kwargs):
            return tuple(self.rows)

    start, end = "2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"
    calendar = ["2023-12-26", "2024-01-02", "2024-01-09", "2024-01-16", "2024-01-23"]
    proof = interval_coverage(CoverageStore(calendar), REQ, start, end)
    assert proof["schema"] == "fx-cot-interval-coverage-v1"
    assert proof["requirements"][0]["covered_report_dates"] == calendar[1:]
    assert proof["live_manifest_sha256"] == "e" * 64
    assert proof["coverage_sha256"]

    stale = CoverageStore(calendar)
    stale.end_row = stale.start_row
    with pytest.raises(CotContextError, match="沒有新發布報告"):
        interval_coverage(stale, REQ, start, end)

    gapped = CoverageStore(calendar)
    gapped.rows = gapped.rows[:-1]
    with pytest.raises(CotContextError, match="缺報"):
        interval_coverage(gapped, REQ, start, end)

    fresh = {"schema": "fx-cot-index-proof-v1", "index_sha256": "a" * 64,
             "receipt_sha256": "b" * 64, "retrieved_at_utc": "2024-01-31T12:00:00Z",
             "preflight_started_utc": "2024-01-31T11:59:00Z", "checked_at_utc": "2024-01-31T12:01:00Z",
             "report_dates": [*calendar[1:], "2024-01-30"]}
    with pytest.raises(CotContextError, match="新鮮目錄已列出的報期"):
        interval_coverage(CoverageStore(calendar), REQ, start, end, coverage_index=fresh)

    stale = {**fresh, "retrieved_at_utc": "2024-01-01T00:00:00Z"}
    with pytest.raises(CotContextError, match="新鮮度證據無效"):
        interval_coverage(CoverageStore(calendar), REQ, start, end, coverage_index=stale)


def test_interval_coverage_requires_current_moving_page_to_match_pinned_timeline():
    from fx.data.cot_context import _canonical_hash

    class CoverageStore:
        base_manifest_sha256 = "d" * 64
        extension_manifest_sha256 = "e" * 64
        live_manifest_sha256 = "f" * 64
        composite_manifest_sha256 = "1" * 64

        def __init__(self):
            self._view = type("View", (), {"_report_date_index": {
                "legacy:futures_only": ("2023-12-26", "2024-01-02")}})()
            self.start_row = Observation(report_date="2023-12-26")
            self.end_row = Observation(report_date="2024-01-02", raw_row_sha256="b" * 64,
                available_at_utc=pd.Timestamp("2024-01-05T20:00:00Z"))

        def as_of(self, _code, _report_type, _category, decision, *, series):
            return self.start_row if pd.Timestamp(decision) < pd.Timestamp("2024-01-06T00:00:00Z") else self.end_row

        def history(self, *_args, **_kwargs):
            return (self.start_row, self.end_row)

    pages = []
    families = (("legacy", "futures_only", "cme"), ("legacy", "futures_only", "comex"),
        ("legacy", "combined", "cme"), ("legacy", "combined", "comex"),
        ("tff", "futures_only", "financial"), ("tff", "combined", "financial"),
        ("disaggregated", "futures_only", "other"), ("disaggregated", "combined", "other"))
    for report_type, series, family in families:
        records = ([{"market_code": "099741", "raw_row_sha256": "b" * 64}]
                   if (report_type, series, family) == ("legacy", "futures_only", "cme") else [])
        pages.append({"report_type": report_type, "series": series, "official_family": family,
            "report_date": "2024-01-02", "report_sha256": "2" * 64,
            "receipt_sha256": "3" * 64, "records": records})
    moving = {"schema": "fx-cot-moving-reports-proof-v1", "reports": pages}
    moving["proof_sha256"] = _canonical_hash(moving)
    store = CoverageStore()
    result = interval_coverage(store, REQ, "2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z",
                               moving_reports=moving)
    assert result["requirements"][0]["moving_report"]["report_date"] == "2024-01-02"

    changed = json.loads(json.dumps(moving))
    changed_page = next(row for row in changed["reports"] if row["official_family"] == "cme"
                        and row["report_type"] == "legacy" and row["series"] == "futures_only")
    changed_page["records"][0]["raw_row_sha256"] = "0" * 64
    changed["proof_sha256"] = _canonical_hash({"schema": changed["schema"], "reports": changed["reports"]})
    with pytest.raises(CotContextError, match="先完成 canonical poll"):
        interval_coverage(store, REQ, "2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z",
                          moving_reports=changed)


def test_cot_store_combined_series_and_delta_field_aliases(tmp_path):
    source = b"pinned synthetic CFTC source"
    (tmp_path / "annual.csv").write_bytes(source)
    source_sha = hashlib.sha256(source).hexdigest()

    def row(report_date, available, long, short):
        value = {"market_code": "099741", "report_type": "legacy", "series": "combined",
                 "report_date": report_date, "available_at_utc": available, "available_after_utc": None,
                 "release_precision": "instant", "version_sha256": "c" * 64,
                 "raw_row_sha256": "b" * 64, "source_sha256": source_sha,
                 "source_file": "annual.csv", "source_row": 10,
                 "categories": {"noncommercial": {"long": long, "short": short, "spread": 5}},
                 "open_interest": 1000}
        return value

    manifest = {"schema": "fx-cot-snapshot-v1",
                "requirements": {"eur_noncommercial": {"market_code": "099741", "report_type": "legacy",
                    "category": "noncommercial", "series": "combined"}},
                "report_dates": {"legacy:combined": ["2023-01-03", "2023-01-10"]},
                "source_files": {"annual.csv": {"sha256": source_sha}},
                "observations": [row("2023-01-03", "2023-01-06T20:30:00Z", 100, 80),
                                 row("2023-01-10", "2023-01-13T20:30:00Z", 125, 75)]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    requirements = [{**REQ[0], "series": "combined",
                     "fields": ["change_long", "change_short", "change_spreading"]}]
    class DeltaStrategy:
        COT_REQUIREMENTS = requirements
        def on_bar(self, ctx):
            obs = ctx.cot.as_of("eur_noncommercial")
            return obs.change_long, obs.change_short, obs.change_spread, obs.previous_report_date

    store = CotStore(tmp_path)
    adapted = adapt_strategy(DeltaStrategy(), store)
    assert adapted.on_bar(Context("2023-01-14T00:00:00Z")) == (25, -5, 0, "2023-01-03")
    evidence = adapted.evidence()
    assert evidence["observations"][0]["series"] == "combined"
    assert evidence["observations"][0]["available_at_utc"] == "2023-01-13T20:30:00Z"
