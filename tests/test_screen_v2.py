from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.screen import v2, v2_bootstrap


@pytest.fixture
def rules():
    config = yaml.safe_load((Path(__file__).parents[1] / "config" / "screen_v2.yaml").read_text())
    config["enabled"] = True
    return config


def trade(entry, exit, pnl, *, lots=1.0, marker=None):
    row = {"entry_time": entry, "exit_time": exit, "direction": "long", "lots": lots,
           "pnl_usd": pnl, "pnl_pips": pnl, "size_factor": 1.0, "exit_reason": "test"}
    if marker is not None:
        row["marker"] = marker
    return row


def test_block_length_counts_simultaneous_and_excludes_zero_duration():
    rows = [trade("2024-01-01T00:00Z", "2024-01-01T03:00Z", 1, marker="a"),
            trade("2024-01-01T00:00Z", "2024-01-01T04:00Z", 2, marker="b"),
            trade("2024-01-01T02:00Z", "2024-01-01T02:00Z", 3, marker="instant"),
            trade("2024-01-01T03:00Z", "2024-01-01T05:00Z", 4, marker="c")]
    # At entry: 2, 2, 3, 1 concurrent; average 2, ceil=2, min block 5 capped at n.
    assert v2_bootstrap.moving_block_length(rows) == 4


def test_block_length_uses_raw_pair_validity_independent_of_row_sort():
    valid = [trade("2024-01-01T00:00Z", "2024-01-01T10:00Z", 1),
             trade("2024-01-01T01:00Z", "2024-01-01T02:00Z", 2)]
    assert v2_bootstrap.moving_block_length(valid) == v2_bootstrap.moving_block_length(valid[::-1])
    invalid = [valid[0], trade("2024-01-02T00:00Z", "2024-01-01T00:00Z", 0)]
    with pytest.raises(ValueError, match="exit_time"):
        v2_bootstrap.moving_block_length(invalid)


def test_short_block_length_and_zero_duration():
    rows = [trade("2024-01-01T00:00Z", "2024-01-01T00:00Z", 1),
            trade("2024-01-01T01:00Z", "2024-01-01T01:00Z", 2)]
    assert v2_bootstrap.moving_block_length(rows) == 2
    with pytest.raises(ValueError, match="block length"):
        v2_bootstrap.bootstrap_bound([1.0, 2.0], confidence=.95, method="moving_block", block_length=0)


def test_bootstrap_bounds_invariant_to_input_row_order(rules):
    rows = [trade((pd.Timestamp("2024-01-01T00:00Z") + pd.Timedelta(days=i)).isoformat(),
                  (pd.Timestamp("2024-01-01T01:00Z") + pd.Timedelta(days=i)).isoformat(),
                  float((i % 7) - 2), marker=f"trade-{i}") for i in range(35)]
    spec = {"pip_size": 1.0, "contract_size": 1.0}
    a = v2.score_first_round_sample(rows, spec, 1, family_n=1, config=rules)
    permutation = list(range(len(rows)))[::-1]
    b = v2.score_first_round_sample([rows[i] for i in permutation], spec, 1, family_n=1, config=rules)
    assert a["bootstrap"] == b["bootstrap"]
    assert a["A1_passed"] == b["A1_passed"]


@pytest.mark.parametrize("n,expected", [(1, .95), (20, .95), (21, .975), (100, .975), (101, .99)])
def test_family_n_confidence_tier_boundaries(rules, n, expected):
    assert v2.family_confidence(n, rules) == expected


@pytest.mark.parametrize("iid,block,expected", [(.1, 0.0, False), (.1, -.1, False), (.1, .1, True)])
def test_a1_requires_n_and_both_ci_bounds_positive(monkeypatch, rules, iid, block, expected):
    monkeypatch.setattr(v2_bootstrap, "bootstrap_summary", lambda *_a, **_k: {
        "confidence": .95, "replicates": 10_000, "seed": 20261118,
        "iid_lower_bound": iid, "moving_block_lower_bound": block,
        "lower_bound": min(iid, block), "block_length": 5, "n_trades": 30})
    rows = [trade("2020-01-01T00:00Z", "2020-01-01T01:00Z", 1, marker=f"a{i}") for i in range(30)]
    scored = v2.score_first_round_sample(rows, {"pip_size": 1, "contract_size": 1}, 1,
                                         family_n=1, config=rules)
    assert scored["A1_passed"] is expected
    assert scored["bootstrap"]["lower_bound"] == min(iid, block)


def test_a1_fails_below_30_even_when_ci_is_positive(monkeypatch, rules):
    monkeypatch.setattr(v2_bootstrap, "bootstrap_summary", lambda *_a, **_k: {
        "iid_lower_bound": 1.0, "moving_block_lower_bound": 1.0, "lower_bound": 1.0,
        "block_length": 5, "n_trades": 29})
    rows = [trade("2020-01-01T00:00Z", "2020-01-01T01:00Z", 1, marker=f"a{i}") for i in range(29)]
    assert not v2.score_first_round_sample(rows, {"pip_size": 1, "contract_size": 1}, 1,
                                           family_n=1, config=rules)["A1_passed"]


def test_bootstrap_rejects_invalid_values_and_timestamps():
    with pytest.raises(ValueError, match="finite one-dimensional"):
        v2_bootstrap.bootstrap_bound([1.0, float("nan")], confidence=.95)
    with pytest.raises(ValueError, match="timestamps"):
        v2_bootstrap.bootstrap_summary([trade("NaT", "2024-01-01T00:00Z", 1)], [1.0], confidence=.95,
                                       replicates=10)


def test_a3_ceil_trim_and_stable_best_year_order():
    rows = []
    # 21 trades => ceil(5%) removes 2. Best-year tie resolves to earlier year.
    for year in (2020, 2021, 2022):
        for i in range(7):
            pnl = 100.0 if i == 0 else 1.0
            rows.append(trade(f"{year}-01-{i + 1:02d}T00:00Z", f"{year}-01-{i + 1:02d}T01:00Z", pnl,
                              marker=f"{year}-{i}"))
    values = np.asarray([row["pnl_usd"] for row in rows], dtype=float)
    out = v2.a3_stability(rows, values)
    assert out["removed_best_trade_count"] == 2
    assert out["best_profit_year"] == 2020
    assert out["years_with_trades"] == 3


def test_a3_exact_60_percent_passes_but_below_60_fails():
    def sample(pnls):
        rows = [trade(f"{year}-01-01T00:00Z", f"{year}-01-01T01:00Z", pnl, marker=str(year))
                for year, pnl in zip(range(2015, 2015 + len(pnls)), pnls)]
        return v2.a3_stability(rows, np.asarray(pnls, dtype=float))
    exact = sample([1, 1, 1, -.1, -.1])
    below = sample([1, 1, -.1, -.1, -.1])
    assert exact["positive_years_fraction"] == .6
    assert exact["passed"] is True
    assert below["positive_years_fraction"] == .4
    assert below["passed"] is False


def test_a3_rejects_when_best_year_or_top_five_percent_carries_result():
    by_year = [trade(f"{year}-01-01T00:00Z", f"{year}-01-01T01:00Z", pnl, marker=f"y{year}")
               for year, pnl in zip(range(2015, 2020), [100, -1, -1, -1, -1])]
    year_score = v2.a3_stability(by_year, np.asarray([t["pnl_usd"] for t in by_year], dtype=float))
    assert year_score["after_best_profit_year_expectancy_pips"] == -1
    many = [trade("2019-06-01T00:00Z", f"2019-06-{(i % 28) + 1:02d}T01:00Z",
                  100 if i < 5 else -1, marker=f"trim-{i}") for i in range(100)]
    trade_score = v2.a3_stability(many, np.asarray([t["pnl_usd"] for t in many], dtype=float))
    assert trade_score["removed_best_trade_count"] == 5
    assert trade_score["after_best_trade_trim_expectancy_pips"] == -1


def test_daily_series_is_half_open_and_utc_weekdays():
    rows = [trade("2024-01-01T00:00Z", "2024-01-01T12:00Z", 4),
            trade("2024-01-02T00:00Z", "2024-01-02T12:00Z", 9),
            trade("2024-01-06T00:00Z", "2024-01-06T12:00Z", 10)]
    series = v2.stable_daily_pips(rows, {"pip_size": 1, "contract_size": 1}, 1,
                                  "2024-01-01T00:00Z", "2024-01-02T00:00Z")
    assert list(series.index) == [pd.Timestamp("2024-01-01T00:00Z")]
    assert series.iloc[0] == 4


def test_end_of_data_at_exclusive_boundary_is_attributed_to_last_included_year():
    end = "2024-01-01T00:00:00Z"
    forced = trade("2023-12-31T23:00:00Z", end, 5, marker="forced")
    forced["exit_reason"] = "end_of_data"
    regular = trade("2023-12-31T23:00:00Z", end, 5, marker="regular")
    values = np.asarray([5.0, 5.0])
    scored = v2.a3_stability([forced, regular], values, interval_end=end)
    # Only the explicit forced-end exit is moved to the last included day/year.
    assert scored["years_with_trades"] == 2
    spec = {"pip_size": 1, "contract_size": 1}
    daily_end = "2020-01-01T00:00:00Z"
    forced["exit_time"] = daily_end
    daily = v2.stable_daily_pips([forced], spec, 1, "2019-01-01T00:00Z", daily_end)
    assert pd.Timestamp("2019-12-31T00:00:00Z") in daily.index
    assert daily.loc[pd.Timestamp("2019-12-31T00:00:00Z")] == 5
    forced["exit_time"] = "2024-01-01T00:00:00Z"
    weekend = v2.stable_daily_pips([forced], spec, 1, "2023-01-01T00:00Z", "2024-01-01T00:00Z")
    assert all(day.day_of_week < 5 for day in weekend.index)
    assert float(weekend.sum()) == 0.0


def test_a4_adapter_uses_strict_greater_and_existing_priority():
    days = pd.date_range("2024-01-01", periods=4, freq="D", tz="UTC")
    base = np.array([-1.0, 1.0, -1.0, 1.0])
    orthogonal = np.array([1.0, 1.0, -1.0, -1.0])
    # Exactly .7 must remain; a perfectly correlated later candidate is removed.
    almost = .7 * base + np.sqrt(.51) * orthogonal
    candidates = [{"code": "a", "ratio": .8, "n_trades": 10},
                  {"code": "b", "ratio": .7, "n_trades": 10},
                  {"code": "c", "ratio": .1, "n_trades": 10}]
    conclusions, _ = v2.apply_correlation_dedupe(
        candidates, {"a": pd.Series(base, index=days), "b": pd.Series(almost, index=days),
                    "c": pd.Series(base, index=days)}, threshold=.7)
    assert conclusions["a"]["kept"] is True
    assert conclusions["b"]["kept"] is True
    assert conclusions["c"]["kept"] is False


def _fake_context():
    ranges = {"development": (pd.Timestamp("2015-01-01", tz="UTC"), pd.Timestamp("2024-01-01", tz="UTC")),
              "tune": (pd.Timestamp("2015-01-01", tz="UTC"), pd.Timestamp("2021-01-01", tz="UTC")),
              "validate": (pd.Timestamp("2021-01-01", tz="UTC"), pd.Timestamp("2024-01-01", tz="UTC"))}
    return SimpleNamespace(cfg={"lots": 1.0, "neighbor_float_frac": .1, "neighbor_min_positive_ratio": .7},
                           ranges=ranges, symbols={"EURUSD": {"pip_size": 1.0, "contract_size": 1.0}},
                           segments={}, workers=1, cache_dir=None, warmup_days=0, initial_balance=10000,
                           data_dir=Path("/tmp/fake-market"), system={"combined": "sys", "deps_combined": "deps"},
                           progress=lambda *_: None)


def _fake_target(code, params=None):
    return SimpleNamespace(code=code, dir=Path(f"/tmp/{code}"), name=code, version=1, symbol="EURUSD",
                           timeframe="M1", sheet_sha256="sheet", code_sha256="code", defaults={},
                           params=params or [])


def _fake_run_many(specs, **_kwargs):
    out = []
    for spec in specs:
        start, end = pd.Timestamp(spec.start), pd.Timestamp(spec.end)
        years = list(range(start.year, (end - pd.Timedelta(nanoseconds=1)).year + 1))
        trades = []
        for year in years:
            for i in range(5):
                entry = pd.Timestamp(year=year, month=1, day=2 + i, tz="UTC")
                trades.append({"entry_time": entry.isoformat(), "exit_time": (entry + pd.Timedelta(hours=1)).isoformat(),
                               "direction": "long", "lots": 1.0, "size_factor": 1.0,
                               "pnl_pips": 1.0 + (i % 3), "pnl_usd": 1.0 + (i % 3),
                               "n_partials": 0, "exit_reason": "target"})
        out.append({"trades": trades, "n_rejects": 0, "seconds": 0.0})
    return out


def _fake_run_count(*, tune_n, validate_n):
    def run(specs, **_kwargs):
        out = []
        for spec in specs:
            start, end = pd.Timestamp(spec.start), pd.Timestamp(spec.end)
            n = validate_n if start.year >= 2021 else tune_n
            trades = []
            for i in range(n):
                entry = start + pd.Timedelta(days=i + 1)
                trades.append({"entry_time": entry.isoformat(), "exit_time": (entry + pd.Timedelta(hours=1)).isoformat(),
                               "direction": "long", "lots": 1.0, "size_factor": 1.0,
                               "pnl_pips": 1.0 + i % 3, "pnl_usd": 1.0 + i % 3,
                               "n_partials": 0, "exit_reason": "target"})
            out.append({"trades": trades, "n_rejects": 0, "seconds": 0.0})
        return out
    return run


def _revision1(rules):
    """The pre-2026-11-23 rules (A on the nine-year development window, no A5)."""
    import copy
    old = copy.deepcopy(rules)
    old.pop("rules_revision", None)
    old["A"].pop("first_batch_window")
    old["A"].pop("validation_gate")
    old["A"]["A4"]["correlation_window"] = "development"
    old["correlation_cohort"]["windows"]["A"] = "development"
    old["family"].pop("forbid_upgrade_after_validation_use_or_first_round_failure")
    return old


def _run_a(rules, code, *, run_many_fn=_fake_run_many, authorize=None, decision=True):
    calls = []

    def runner(specs, **kw):
        calls.extend(specs)
        return run_many_fn(specs, **kw)
    outcome = v2.screen_v2([_fake_target(code)], _fake_context(), config=rules, family_n={code: 1},
                           ruleset_snapshot={"ruleset_id": "two_round_v2", "config_sha256": "hash", "config": rules},
                           classifications={code: "A"}, family_ids={code: "family-a"},
                           run_many_fn=runner, authorize_validation_fn=authorize,
                           a4_decisions={code: {"status": "pass", "kept": True}} if decision else None)
    return outcome[code][0], calls


def _admit_all(candidates):
    return {t.code for t in candidates}


def test_cost_addback_matches_long_short_and_partial_fill_ledger(m1_factory):
    from conftest import SPEC
    from fx.backtest import Close, CostModel, Open, Sizing
    from fx.screen import core, runs
    from test_bt_fills import run

    times = pd.date_range("2020-01-06T10:00Z", periods=31, freq="min")
    mids = np.full(len(times), 1.1000)
    mids[[10, 15, 20, 25]] = [1.1010, 1.1004, 1.1008, 1.1002]
    spreads = np.full(len(times), 2.0)
    spreads[[10, 15, 20]] = [4.0, 1.0, 3.0]
    market = m1_factory(times, mids=mids, spread=spreads * SPEC["pip_size"])
    plan = {times[5]: Open("long", stop=1.08, size_factor=0.5),
            times[10]: Close(fraction=0.5), times[15]: Close(),
            times[20]: Open("short", stop=1.13), times[25]: Close()}
    lots = 0.2
    ledger = run(market, plan, sizing=Sizing("fixed", lots=lots),
                 cost=CostModel(slippage_pips=0.25, commission_usd_per_lot=5)).trades
    assert [t["direction"] for t in ledger] == ["long", "short"]
    assert [t["lots"] for t in ledger] == pytest.approx([0.1, 0.2])
    assert len(ledger[0]["partial_exits"]) == 1
    assert [t["spread_cost_usd"] for t in ledger] == pytest.approx([2.25, 5.0])
    assert [t["slippage_usd"] for t in ledger] == pytest.approx([0.5, 1.0])
    assert [t["commission_usd"] for t in ledger] == pytest.approx([0.5, 1.0])
    costs = runs._closed_trade_costs(ledger)
    assert costs == pytest.approx({"n_trades": 2, "total_usd": 10.25})

    rows = [dict(t, n_partials=len(t.get("partial_exits", []))) for t in ledger]
    metrics = core.metrics({"trades": rows}, SPEC, lots)
    observed = v2._first_round_cost_metrics(costs, metrics, SPEC, lots)
    # Gross midpoint moves: half-size long averaged over exits (+10, +4), full-size short +6.
    assert observed["gross_expectancy_pips"] == pytest.approx((0.5 * (10 + 4) / 2 + 6) / 2)
    assert observed["cost_per_trade_pips"] == pytest.approx(10.25 / (2.0 * 2))
    assert observed["gross_expectancy_pips"] - observed["cost_per_trade_pips"] == pytest.approx(metrics["expectancy_pips"])


@pytest.mark.parametrize("classification", ["A", "B"])
def test_only_first_round_baseline_requests_and_records_realized_costs(rules, classification):
    calls = []
    def runner(specs, **kwargs):
        results = _fake_run_many(specs, **kwargs)
        for spec, result in zip(specs, results):
            calls.append(spec)
            n = len(result["trades"])
            result["closed_trade_costs"] = {"n_trades": n, "total_usd": n * (2 if spec.include_trade_costs else 100)}
        return results

    ctx = _fake_context()
    ctx.symbols["EURUSD"] = {"pip_size": 0.0001, "contract_size": 100000}
    ctx.cfg["lots"] = 0.5
    rec, _ = v2.screen_v2([_fake_target("s")], ctx, config=rules, family_n=1,
                           ruleset_snapshot={"config": rules}, classifications={"s": classification},
                           run_many_fn=runner, authorize_validation_fn=_admit_all)["s"]
    assert len(calls) > 1
    assert [s.label for s in calls if s.include_trade_costs] == ["s v2 first-round baseline"]
    first = rec["round1"]
    assert first["cost_per_trade_pips"] == pytest.approx(2 / 5)
    assert first["gross_expectancy_pips"] == pytest.approx(first["expectancy_pips"] + 2 / 5)


@pytest.mark.parametrize("bad", [{}, {"cost_usd": None}, {"cost_usd": float("nan")}, {"cost_usd": -1},
                                 {"cost_usd": float("inf")}, {"cost_usd": True}, {"cost_usd": "3"}])
def test_any_trade_without_valid_recorded_cost_makes_whole_sample_unknown(bad):
    from fx.screen import runs
    assert runs._closed_trade_costs([{"cost_usd": 3}, bad]) is None


def test_missing_mismatched_empty_or_zero_cost_evidence(rules):
    from fx.screen import runs

    def first_round(n, summary):
        def runner(specs, **kwargs):
            results = _fake_run_count(tune_n=n, validate_n=0)(specs, **kwargs)
            if summary is not None:
                results[0]["closed_trade_costs"] = summary
            return results
        rec, _ = v2.screen_v2([_fake_target("s")], _fake_context(), config=rules, family_n=1,
                               ruleset_snapshot={"config": rules}, classifications={"s": "B"},
                               run_many_fn=runner)["s"]
        return rec["round1"]

    for summary in (None, {"total_usd": 2}, {"n_trades": 1}, {"n_trades": 2, "total_usd": 2},
                    {"n_trades": True, "total_usd": 2}, {"n_trades": 1, "total_usd": -2}):
        first = first_round(1, summary)
        assert first["expectancy_pips"] == 1
        assert first["gross_expectancy_pips"] is first["cost_per_trade_pips"] is None
    assert runs._closed_trade_costs([]) is None
    empty = first_round(0, {"n_trades": 0, "total_usd": 0})
    assert empty["expectancy_pips"] is empty["gross_expectancy_pips"] is empty["cost_per_trade_pips"] is None
    free = first_round(1, runs._closed_trade_costs([{"cost_usd": 0}]))
    assert free["gross_expectancy_pips"] == free["expectancy_pips"] == 1
    assert free["cost_per_trade_pips"] == 0


@pytest.mark.parametrize("classification,gate", [("A", "A1"), ("B", "1")])
def test_depleted_run_cannot_pass_a_positive_first_batch_score(rules, classification, gate):
    event = {"balance": -1, "trade_id": 1, "time": "2019-03-01T09:01:00+00:00", "partial_exit": False}

    def runner(specs, **kwargs):
        return [dict(row, balance_depletion=event) for row in _fake_run_many(specs, **kwargs)]

    result = v2.screen_v2([_fake_target("s")], _fake_context(), config=rules, family_n={"s": 1},
                          ruleset_snapshot={"ruleset_id": "two_round_v2", "config_sha256": "hash", "config": rules},
                          classifications={"s": classification}, family_ids={"s": "family"},
                          run_many_fn=runner)
    scored = result["s"][0]["gates"][gate]
    assert scored["expectancy_pips"] > 0 and scored["status"] == "fail"
    assert scored["balance_depletion"] == event


def _tune_years_then_validate(validate_n, *, pnl=None):
    """Passing six-year first batch; `validate_n` validation trades (optional pnl override)."""
    def run(specs, **kw):
        out = []
        for spec in specs:
            if spec.cacheable:
                out.extend(_fake_run_many([spec], **kw))
                continue
            result = _fake_run_count(tune_n=0, validate_n=validate_n)([spec], **kw)[0]
            if pnl is not None:
                for i, row in enumerate(result["trades"]):
                    row["pnl_usd"] = row["pnl_pips"] = pnl(i)
            out.append(result)
        return out
    return run


def test_screen_v2_a_path_runs_a1_a2_a3_on_tune_then_a5_on_validation(rules):
    rec, calls = _run_a(rules, "a1", authorize=_admit_all)
    assert rec["gates"]["A1"]["threshold_trades"] == 30
    assert rec["gates"]["A1"]["bootstrap"]["lower_bound"] == min(
        rec["gates"]["A1"]["bootstrap"]["iid_lower_bound"],
        rec["gates"]["A1"]["bootstrap"]["moving_block_lower_bound"])
    assert rec["gates"]["A2"]["status"] == "pass"
    assert rec["gates"]["A3"]["status"] == "pass"
    assert rec["round1"]["lower_bound"] > 0
    assert rec["round1"]["expectancy_lots"] == 1.0
    assert rec["round1"]["symbol_spec"]["pip_size"] == 1.0
    # Rules revision 2: every first-batch run (A1-A3 base + three A2 cost cases) stays
    # inside b_tune; only the single non-cacheable A5 run touches b_validate.
    first_batch = [spec for spec in calls if spec.cacheable]
    assert len(first_batch) == 4
    assert all(spec.start.startswith("2015-01-01") and spec.end.startswith("2021-01-01") for spec in first_batch)
    validation = [spec for spec in calls if not spec.cacheable]
    assert [(spec.start[:10], spec.end[:10]) for spec in validation] == [("2021-01-01", "2024-01-01")]
    assert rec["gates"]["A5"]["status"] == "pass"
    assert rec["gates"]["A5"]["threshold_trades"] == 10
    assert rec["gates"]["A5"]["n_trades"] == 15
    assert rec["gates"]["A5"]["bootstrap"]["lower_bound"] > 0
    assert rec["validation_use"] == {"range": ["2021-01-01T00:00:00+00:00", "2024-01-01T00:00:00+00:00"],
                                     "passed": True}
    assert rec["gates"]["A4"]["status"] == "pass" and rec["passed"] is True
    assert set(rec["ranges"]) == {"tune", "validate"}
    assert rec["correlation_series"]["start"].startswith("2015-01-01")
    assert rec["correlation_series"]["end_exclusive"].startswith("2021-01-01")
    assert "5" not in rec["gates"]


def test_revision1_a_path_keeps_nine_year_window_without_validation_gate(rules):
    old = _revision1(rules)
    from fx.screen import v2_rules
    v2_rules.validate_rules(old)
    rec, calls = _run_a(old, "a_old", authorize=None)
    assert all(spec.cacheable and spec.end.startswith("2024-01-01") for spec in calls)
    assert "A5" not in rec["gates"] and "validation_use" not in rec
    assert set(rec["ranges"]) == {"development"}
    assert rec["passed"] is True


@pytest.mark.parametrize("validate_n,status", [(9, "fail"), (10, "pass")])
def test_a5_minimum_ten_trades_on_validation(rules, validate_n, status):
    rec, _ = _run_a(rules, f"a5-n{validate_n}", authorize=_admit_all,
                    run_many_fn=_tune_years_then_validate(validate_n))
    assert rec["gates"]["A1"]["status"] == "pass"
    assert rec["gates"]["A5"]["status"] == status
    assert rec["gates"]["A5"]["n_trades"] == validate_n
    assert rec["validation_use"]["passed"] is (status == "pass")
    if status == "fail":
        assert rec["passed"] is False and rec["stopped_at"] == "A5"
        assert rec["gates"]["A4"]["status"] == "not_reached"


def test_a5_fails_when_validation_lower_bound_not_positive(rules):
    rec, _ = _run_a(rules, "a5-negative", authorize=_admit_all,
                    run_many_fn=_tune_years_then_validate(20, pnl=lambda i: -1.0 if i % 2 else 0.5))
    assert rec["gates"]["A5"]["n_trades"] == 20
    assert rec["gates"]["A5"]["bootstrap"]["lower_bound"] <= 0
    assert rec["gates"]["A5"]["status"] == "fail" and rec["passed"] is False


def test_a5_not_reached_and_no_validation_run_when_first_batch_fails(rules):
    admitted = []
    rec, calls = _run_a(rules, "a-thin", authorize=lambda c: admitted.extend(c) or {t.code for t in c},
                        run_many_fn=_fake_run_count(tune_n=29, validate_n=50))
    assert rec["gates"]["A1"]["status"] == "fail"
    assert rec["gates"]["A5"]["status"] == "not_reached"
    assert admitted == [] and all(spec.cacheable for spec in calls)
    assert "validation_use" not in rec


def test_a5_refuses_cleanly_when_validation_already_used(rules):
    from fx.screen.core import ScreenRefused
    with pytest.raises(ScreenRefused, match="驗證段已用過"):
        _run_a(rules, "a-used", authorize=lambda _c: set())


def test_screen_v2_b_fails_closed_before_validation_without_authorization(rules):
    calls = []
    def fake(specs, **kw):
        calls.extend(specs)
        return _fake_run_many(specs, **kw)
    with pytest.raises(RuntimeError, match="admission callback"):
        v2.screen_v2([_fake_target("b1")], _fake_context(), config=rules, family_n={"b1": 1},
                     ruleset_snapshot={"ruleset_id": "two_round_v2", "config_sha256": "hash"},
                     classifications={"b1": "B"}, run_many_fn=fake)
    assert all("validation" not in spec.label for spec in calls)


def test_screen_v2_b_uses_20_10_and_both_ci_bounds_after_admission(rules):
    outcome = v2.screen_v2([_fake_target("b2")], _fake_context(), config=rules, family_n={"b2": 1},
                           ruleset_snapshot={"ruleset_id": "two_round_v2", "config_sha256": "hash"},
                           classifications={"b2": "B"}, run_many_fn=_fake_run_many,
                           authorize_validation_fn=lambda candidates: {t.code for t in candidates})
    rec, _ = outcome["b2"]
    assert rec["gates"]["1"]["threshold_trades"] == 20
    assert rec["gates"]["1"]["n_trades"] == 30
    assert rec["gates"]["1"]["bootstrap"]["lower_bound"] == min(
        rec["gates"]["1"]["bootstrap"]["iid_lower_bound"],
        rec["gates"]["1"]["bootstrap"]["moving_block_lower_bound"])
    assert rec["gates"]["5"]["threshold_trades"] == 10
    assert rec["gates"]["5"]["n_trades"] == 15
    assert rec["gates"]["5"]["status"] == "pass"
    assert rec["validation_use"]["range"] == ["2021-01-01T00:00:00+00:00", "2024-01-01T00:00:00+00:00"]


@pytest.mark.parametrize("tune_n,validate_n,gate1,gate5", [
    (19, 10, "fail", "not_reached"),
    (20, 9, "pass", "fail"),
    (20, 10, "pass", "pass"),
])
def test_b_minimum_trade_boundaries(rules, tune_n, validate_n, gate1, gate5):
    outcome = v2.screen_v2([_fake_target("b-boundary")], _fake_context(), config=rules,
                           family_n={"b-boundary": 1},
                           ruleset_snapshot={"ruleset_id": "two_round_v2", "config_sha256": "hash"},
                           classifications={"b-boundary": "B"},
                           run_many_fn=_fake_run_count(tune_n=tune_n, validate_n=validate_n),
                           authorize_validation_fn=lambda candidates: {t.code for t in candidates})
    gates = outcome["b-boundary"][0]["gates"]
    assert gates["1"]["status"] == gate1
    assert gates["1"]["n_trades"] == tune_n
    assert gates["5"]["status"] == gate5
    if validate_n < 10:
        assert gates["5"]["n_trades"] == validate_n


def test_rules_revision2_shape_is_enforced(rules):
    import copy
    from fx.screen import v2_rules
    v2_rules.validate_rules(rules)
    assert v2_rules.rules_revision(rules) == 2 and v2_rules.a_first_batch_window(rules) == "b_tune"
    assert rules["A"]["minimum_trades"] == 30
    for mutate in (lambda c: c["A"].__setitem__("first_batch_window", "development"),
                   lambda c: c["A"]["A4"].__setitem__("correlation_window", "development"),
                   lambda c: c["correlation_cohort"]["windows"].__setitem__("A", "development"),
                   lambda c: c["A"]["validation_gate"].__setitem__("minimum_trades", 9),
                   lambda c: c["A"].pop("validation_gate"),
                   lambda c: c["family"].pop("forbid_upgrade_after_validation_use_or_first_round_failure"),
                   lambda c: c.__setitem__("rules_revision", 3)):
        bad = copy.deepcopy(rules)
        mutate(bad)
        with pytest.raises(ValueError):
            v2_rules.validate_rules(bad)
    # Revision 1 snapshots stay valid but may not mix in revision 2 fields.
    old = _revision1(rules)
    v2_rules.validate_rules(old)
    mixed = copy.deepcopy(old)
    mixed["A"]["validation_gate"] = rules["A"]["validation_gate"]
    with pytest.raises(ValueError, match="revision 1"):
        v2_rules.validate_rules(mixed)
