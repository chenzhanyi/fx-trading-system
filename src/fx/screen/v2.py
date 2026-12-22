"""Inactive v2 screening scorer. No module-level routing or activation side effects."""
from __future__ import annotations

import copy
import math
import time
from dataclasses import replace
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import v2_bootstrap
from .runs import run_many
from .v2_rules import a_first_batch_window, a_validation_gate


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _period_exit(trade: dict, interval_end=None, *, attribute_end: bool = True) -> pd.Timestamp:
    exit_at = _utc(trade["exit_time"])
    if (attribute_end and interval_end is not None and trade.get("exit_reason") == "end_of_data" and
            exit_at == _utc(interval_end)):
        return exit_at - pd.Timedelta(nanoseconds=1)
    return exit_at


def family_confidence(family_n: int, config: dict) -> float:
    for tier in config["confidence_by_symbol_family_n"]:
        if family_n >= int(tier["n_min"]) and (tier.get("n_max") is None or family_n <= int(tier["n_max"])):
            return float(tier["one_sided_confidence"])
    raise ValueError(f"family N outside configured tiers: {family_n}")


def trade_expectancy_values(trades: list[dict], symbol_spec: dict, lots: float) -> np.ndarray:
    per_pip = float(symbol_spec["pip_size"]) * float(symbol_spec["contract_size"]) * float(lots)
    if per_pip <= 0 or not math.isfinite(per_pip):
        raise ValueError("invalid pip value for v2 expectancy")
    values = np.asarray([float(t["pnl_usd"]) / per_pip for t in trades], dtype=float)
    if not np.all(np.isfinite(values)):
        raise ValueError("trade expectancy values must be finite")
    return values


def _first_round_cost_metrics(summary, baseline_metrics: dict, symbol_spec: dict, lots: float) -> dict:
    """Add back observed costs to the existing lot-weighted net on the same closed trades."""
    from ..backtest.costs import validate_cost_value

    unknown = {"gross_expectancy_pips": None, "cost_per_trade_pips": None}
    n = baseline_metrics["n_trades"]
    if (not n or not isinstance(summary, dict) or type(summary.get("n_trades")) is not int
            or summary["n_trades"] != n):
        return unknown
    per_pip = float(symbol_spec["pip_size"]) * float(symbol_spec["contract_size"]) * lots
    try:
        total_usd = validate_cost_value(summary.get("total_usd"), "total_usd")
        cost = total_usd / n / per_pip
    except (ValueError, OverflowError):
        return unknown
    gross = baseline_metrics["expectancy_pips"] + cost
    if not math.isfinite(gross) or not math.isfinite(cost):
        return unknown
    return {"gross_expectancy_pips": gross, "cost_per_trade_pips": cost}


def stable_daily_pips(trades: list[dict], symbol_spec: dict, lots: float,
                      start, end, *, end_of_data_at_exclusive_end: bool = True) -> pd.Series:
    """UTC weekday series on [start,end), weighted by the existing screen estimand."""
    a, b = _utc(start), _utc(end)
    if not a < b:
        raise ValueError("daily series range must be a nonempty UTC half-open interval")
    days = pd.date_range(a.normalize(), (b - pd.Timedelta(nanoseconds=1)).normalize(), freq="D", tz="UTC")
    days = days[days.day_of_week < 5]
    per_pip = float(symbol_spec["pip_size"]) * float(symbol_spec["contract_size"]) * float(lots)
    if per_pip <= 0 or not math.isfinite(per_pip):
        raise ValueError("invalid pip value for v2 daily series")
    out = pd.Series(0.0, index=days, dtype=float)
    accum = {}
    for trade in trades:
        exit_at = _utc(trade["exit_time"])
        if (end_of_data_at_exclusive_end and trade.get("exit_reason") == "end_of_data" and exit_at == b):
            exit_at -= pd.Timedelta(nanoseconds=1)
        if a <= exit_at < b and exit_at.day_of_week < 5:
            day = exit_at.normalize()
            accum[day] = accum.get(day, 0.0) + float(trade["pnl_usd"]) / per_pip
    for day, value in accum.items():
        if day in out.index:
            out.loc[day] = value
    return out


def a3_stability(trades: list[dict], values, *, interval_end=None,
                 end_of_data_at_exclusive_end: bool = True) -> dict:
    """A3 calendar-year and best-year/best-trade trimming using USD PnL ordering."""
    v = np.asarray(values, dtype=float)
    if v.ndim != 1 or len(trades) != len(v):
        raise ValueError("trades and expectation values must have equal length")
    if not np.all(np.isfinite(v)):
        raise ValueError("A3 expectancy values must be finite")
    by_year: dict[int, list[int]] = {}
    for i, trade in enumerate(trades):
        by_year.setdefault(_period_exit(trade, interval_end, attribute_end=end_of_data_at_exclusive_end).year, []).append(i)
    year_rows = []
    for year, indexes in sorted(by_year.items()):
        ev = v[indexes]
        usd = [float(trades[i]["pnl_usd"]) for i in indexes]
        year_rows.append({"year": year, "n_trades": len(indexes), "expectancy_pips": float(ev.mean()),
                          "total_profit_usd": float(sum(usd)), "positive": float(ev.mean()) > 0})
    n_years = len(year_rows)
    pos_fraction = (sum(1 for y in year_rows if y["positive"]) / n_years) if n_years else 0.0
    best_year = sorted(year_rows, key=lambda r: (-r["total_profit_usd"], r["year"]))[0] if year_rows else None
    remaining_year = [i for i, t in enumerate(trades) if best_year is not None and
                      _period_exit(t, interval_end, attribute_end=end_of_data_at_exclusive_end).year != best_year["year"]]
    after_best_year = float(v[remaining_year].mean()) if remaining_year else None
    # Full content hash is the deterministic tie-breaker required for equal USD outcomes.
    ids = v2_bootstrap.stable_trade_ids(trades)
    remove_n = max(1, math.ceil(len(trades) * 0.05)) if trades else 0
    top_order = sorted(range(len(trades)), key=lambda i: (-float(trades[i]["pnl_usd"]), ids[i]))
    removed = set(top_order[:remove_n])
    survivors = [i for i in range(len(trades)) if i not in removed]
    after_best_trades = float(v[survivors].mean()) if survivors else None
    return {"positive_years_fraction": pos_fraction, "positive_years": sum(1 for y in year_rows if y["positive"]),
            "years_with_trades": n_years, "years": year_rows,
            "best_profit_year": best_year["year"] if best_year else None,
            "after_best_profit_year_expectancy_pips": after_best_year,
            "removed_best_trade_count": remove_n, "removed_best_trade_ids": [ids[i] for i in top_order[:remove_n]],
            "after_best_trade_trim_expectancy_pips": after_best_trades,
            "passed": (pos_fraction >= 0.60 and after_best_year is not None and after_best_year > 0 and
                       after_best_trades is not None and after_best_trades > 0)}


def score_first_round_sample(trades: list[dict], symbol_spec: dict, lots: float, *, family_n: int,
                             config: dict, interval_end=None) -> dict:
    """Pure A1/A3 statistics for the default-cost first-round sample."""
    values = trade_expectancy_values(trades, symbol_spec, lots)
    confidence = family_confidence(family_n, config)
    boot = v2_bootstrap.bootstrap_summary(trades, values, confidence=confidence,
                                          replicates=int(config["bootstrap"]["iid"]["replicates"]),
                                          seed=int(config["bootstrap"]["iid"]["seed"]))
    minimum = int(config["A"]["minimum_trades"])
    a3 = a3_stability(trades, values, interval_end=interval_end,
                       end_of_data_at_exclusive_end=bool(config["A"]["A3"].get("end_of_data_at_exclusive_end", True)))
    return {"n_trades": len(trades), "family_n": family_n, "confidence": confidence,
            "expectancy_pips": float(values.mean()) if len(values) else None,
            "bootstrap": boot,
            "A1_passed": len(trades) >= minimum and boot["lower_bound"] is not None and boot["lower_bound"] > 0,
            "A3": a3}


def apply_correlation_dedupe(candidates: list[dict], series: dict[str, pd.Series], threshold: float = 0.7):
    """Adapter to the legacy deterministic dedupe ordering; caller chooses the cohort."""
    from .corr import dedupe
    from .v2_correlation import A4_CORRELATION_TOLERANCE
    return dedupe(candidates, series, threshold, tolerance=A4_CORRELATION_TOLERANCE)


def apply_a4_decisions(outcomes: dict[str, tuple[dict, dict | None]], decisions: dict[str, dict]) -> None:
    """Finalize pending A4 decisions in place after the cohort owner computes deduplication."""
    for code, decision in decisions.items():
        if code not in outcomes:
            continue
        rec, _ = outcomes[code]
        if rec.get("lineage", {}).get("classification") != "A":
            continue
        rec["gates"]["A4"] = dict(decision)
        failed = any(g.get("status") == "fail" for g in rec["gates"].values())
        pending = any(g.get("status") == "pending_cohort" for g in rec["gates"].values())
        rec["passed"] = not failed and not pending and all(g.get("status") == "pass" for g in rec["gates"].values())
        rec["first_round_passed"] = rec["passed"]


def _expectancy_ci(trades: list[dict], symbol_spec: dict, lots: float, family_n: int, config: dict,
                   *, interval_end=None) -> dict:
    return score_first_round_sample(trades, symbol_spec, lots, family_n=family_n, config=config,
                                    interval_end=interval_end)


def _confidence_n(code: str, symbol: str, family_n, reservation) -> int:
    if reservation is not None:
        return int(_get(reservation, "family_n"))
    if isinstance(family_n, int):
        return family_n
    if code in (family_n or {}):
        return int(family_n[code])
    if symbol in (family_n or {}):
        return int(family_n[symbol])
    raise ValueError(f"missing pre-reserved family N for {code}/{symbol}")


def _status(status: str, **details) -> dict:
    return {"status": status, **details}


def _cost_specs(core, ctx, target, interval: str, config: dict):
    out = []
    a2 = config["A"]["A2"]
    for tier in a2["cases"]:
        spread = None
        if tier["mode"] == "fixed":
            spread = a2["fixed_spread_pips"].get(target.symbol)
            if spread is None:
                raise ValueError(f"v2 fixed spread missing for {target.symbol}")
        out.append((tier, core._spec(ctx, target, interval, target.defaults, tier["mode"], spread,
                                    float(tier["slippage_pips"]), tier["name"])))
    return out


def _snapshot_fields(snapshot):
    return {"ruleset_id": _get(snapshot, "ruleset_id", "two_round_v2"),
            "rules_hash": _get(snapshot, "config_sha256", _get(snapshot, "rules_hash")),
            "rules_mode": _get(snapshot, "mode", "v2"),
            "rules_config": _get(snapshot, "config")}


def screen_v2(targets: list, ctx, *, config: dict, family_n, ruleset_snapshot,
              classifications: dict[str, str] | None = None, family_ids: dict[str, str] | None = None,
              reservations: dict | None = None, ctx_by_class: dict[str, object] | None = None,
              run_many_fn=None, authorize_validation_fn=None,
              progress=print, a4_decisions: dict | None = None) -> dict:
    """Run v2 A/B first-round scoring with injected snapshot, N ledger, and runner.

    `ctx_by_class` carries per-class ranges and segment maps frozen at submission; an optional
    ``"A_validation"`` entry is the context used for the class A second-batch (A5) run. The
    `authorize_validation_fn(candidates)` callback runs only after B gate 4 / A gates A1-A3 and
    before any validation RunSpec is built. The function never reads/writes validation_usage.log; successful
    real gate-5 use is returned as `validation_use` for integration to append atomically.
    `a4_decisions` is supplied by the cohort-owning integration layer; absent decisions remain
    pending and cannot make a record eligible for automatic shadow enrollment.
    """
    from . import core

    runner = run_many_fn or run_many
    P = progress or ctx.progress
    classifications = classifications or {}
    family_ids = family_ids or {}
    reservations = reservations or {}
    ctx_by_class = ctx_by_class or {}
    a4_decisions = a4_decisions or {}
    snapshot = _snapshot_fields(ruleset_snapshot)
    outcomes = {}
    elapsed = {t.code: time.perf_counter() for t in targets}
    base_results = {}
    runs_seconds = {t.code: 0.0 for t in targets}

    def admit_validation(target, label: str) -> None:
        if authorize_validation_fn is None:
            raise RuntimeError(f"{label} requires an integration admission callback")
        authorized = authorize_validation_fn([target])
        if target.code not in (authorized or set()):
            from .core import ScreenRefused
            raise ScreenRefused(f"{target.code}：此凍結版本的驗證段已用過或正在使用（每個版本只能用一次），"
                                "未計算驗證段；請勿重送同一版本")

    def validation_gate(target, vctx, n_family, minimum: int, label: str) -> dict:
        if "validate" not in vctx.ranges:
            raise ValueError("submission snapshot missing frozen validate range")
        result = run([core._spec(vctx, target, "validate", target.defaults, "data", None, 0.0,
                                 label, cacheable=False)])[0]
        m = core.metrics(result, vctx.symbols[target.symbol], float(vctx.cfg["lots"]))
        val_ci = _expectancy_ci(result["trades"], vctx.symbols[target.symbol], float(vctx.cfg["lots"]), n_family, config,
                                interval_end=vctx.ranges["validate"][1])
        lower_bound = val_ci["bootstrap"]["lower_bound"]
        ok = not m.get("balance_depletion") and m["n_trades"] >= minimum and lower_bound is not None and lower_bound > 0
        ran_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return {"status": "pass" if ok else "fail", **m, "confidence": val_ci["confidence"],
                "bootstrap": val_ci["bootstrap"], "threshold_trades": minimum,
                "threshold_lower_bound": 0.0, "ran_at": ran_at, "reused": False,
                "validation_use": {"range": [vctx.ranges["validate"][0].isoformat(),
                                             vctx.ranges["validate"][1].isoformat()],
                                   "passed": ok}}

    a_window = "tune" if a_first_batch_window(config) == "b_tune" else "development"
    a_gate5 = a_validation_gate(config)

    def run(specs):
        if not specs:
            return []
        results = runner(specs, workers=ctx.workers, cache_dir=ctx.cache_dir, progress=P)
        if len(results) != len(specs):
            raise RuntimeError(f"runner returned {len(results)} results for {len(specs)} runs")
        for spec, result in zip(specs, results):
            # fake runners may omit cache metadata, but the persisted result always includes it.
            result.setdefault("cached", False)
            if not result["cached"]:
                runs_seconds[spec.code] += float(result.get("seconds") or 0.0)
        return results

    for target in targets:
        code = target.code
        reservation = reservations.get(code)
        reserved_rules_hash = _get(reservation, "rules_hash")
        reserved_ruleset_id = _get(reservation, "ruleset_id")
        if reservation is not None and (reserved_rules_hash != snapshot["rules_hash"] or
                                        reserved_ruleset_id != snapshot["ruleset_id"]):
            raise RuntimeError(f"{code}: lineage reservation does not match submitted rules snapshot")
        kind = classifications.get(code, _get(reservation, "classification"))
        if kind not in ("A", "B"):
            raise ValueError(f"missing or invalid frozen v2 classification for {code}")
        n_family = _confidence_n(code, target.symbol, family_n, reservation)
        target_ctx = ctx_by_class.get(kind, ctx)
        interval = a_window if kind == "A" else "tune"
        if interval not in target_ctx.ranges:
            raise ValueError(f"submission snapshot missing frozen {interval} range")
        rec_gates = {}
        base_spec = replace(core._spec(target_ctx, target, interval, target.defaults, "data", None, 0.0,
                                       "v2 first-round baseline"), include_trade_costs=True)
        base = run([base_spec])[0]
        base_results[code] = base
        base_metrics = core.metrics(base, base_spec.spec, base_spec.lots)
        ci = _expectancy_ci(base["trades"], base_spec.spec, base_spec.lots, n_family, config,
                            interval_end=target_ctx.ranges[interval][1])
        common_metric = {**base_metrics, "confidence": ci["confidence"], "bootstrap": ci["bootstrap"],
                         "family_n": n_family}
        if kind == "A":
            a1_passed = ci["A1_passed"] and not base_metrics.get("balance_depletion")
            rec_gates["A1"] = _status("pass" if a1_passed else "fail", **common_metric,
                                         threshold_trades=int(config["A"]["minimum_trades"]),
                                         threshold_lower_bound=0.0)
            if a1_passed:
                cost_specs = _cost_specs(core, target_ctx, target, interval, config)
                cost_results = run([spec for _, spec in cost_specs])
                cost_rows = []
                for (tier, _), result in zip(cost_specs, cost_results):
                    m = core.metrics(result, target_ctx.symbols[target.symbol], float(target_ctx.cfg["lots"]))
                    cost_rows.append({**tier, "metrics": m, "passed": core.positive_expectancy(m)})
                rec_gates["A2"] = _status("pass" if all(row["passed"] for row in cost_rows) else "fail",
                                           cases=cost_rows)
                if rec_gates["A2"]["status"] == "pass":
                    rec_gates["A3"] = _status("pass" if ci["A3"]["passed"] else "fail", **ci["A3"])
                else:
                    rec_gates["A3"] = _status("not_reached", computed=ci["A3"])
            else:
                rec_gates["A2"] = _status("not_reached")
                rec_gates["A3"] = _status("not_reached", computed=ci["A3"])
            first_batch_ok = (a1_passed and rec_gates["A2"]["status"] == "pass"
                              and rec_gates["A3"]["status"] == "pass")
            if a_gate5 is not None:
                # Revision 2 second batch: validation segment, once per frozen version, only
                # after the tune-only A1-A3 pass. Holdout stays untouched until round two.
                gid = str(a_gate5.get("gate_id") or "A5")
                if first_batch_ok:
                    admit_validation(target, "A validation gate")
                    vctx = ctx_by_class.get("A_validation", target_ctx)
                    rec_gates[gid] = validation_gate(target, vctx, n_family, int(a_gate5["minimum_trades"]),
                                                     "v2 A validation")
                    first_batch_ok = rec_gates[gid]["status"] == "pass"
                else:
                    rec_gates[gid] = _status("not_reached")
            if first_batch_ok:
                decision = a4_decisions.get(code)
                rec_gates["A4"] = dict(decision) if decision is not None else _status("pending_cohort")
            else:
                rec_gates["A4"] = _status("not_reached")
        else:
            min_tune = int(config["B"]["minimum_trades_by_interval"]["tune_minimum"])
            lower_bound = ci["bootstrap"]["lower_bound"]
            g1ok = (not base_metrics.get("balance_depletion") and base_metrics["n_trades"] >= min_tune
                    and lower_bound is not None and lower_bound > 0)
            rec_gates["1"] = _status("pass" if g1ok else "fail",
                                     **{**common_metric, "threshold_trades": min_tune, "threshold_lower_bound": 0.0})
            g2ok = core.positive_expectancy(base_metrics)
            rec_gates["2"] = _status("pass" if rec_gates["1"]["status"] == "pass" and g2ok else
                                     ("fail" if rec_gates["1"]["status"] == "pass" else "not_reached"),
                                     expectancy_pips=base_metrics["expectancy_pips"], threshold=0.0)
            if rec_gates["2"]["status"] == "pass":
                cost_specs = _cost_specs(core, target_ctx, target, "tune", config)
                cost_results = run([spec for _, spec in cost_specs])
                cost_rows = []
                for (tier, _), result in zip(cost_specs, cost_results):
                    m = core.metrics(result, target_ctx.symbols[target.symbol], float(target_ctx.cfg["lots"]))
                    cost_rows.append({**tier, "metrics": m, "passed": core.positive_expectancy(m)})
                rec_gates["3"] = _status("pass" if all(row["passed"] for row in cost_rows) else "fail", tiers=cost_rows)
            else:
                rec_gates["3"] = _status("not_reached")
            if rec_gates["3"]["status"] == "pass":
                neighbors, skipped = core.neighbors(target.params, float(target_ctx.cfg["neighbor_float_frac"]))
                specs = [core._spec(target_ctx, target, "tune", {**target.defaults, n["param"]: n["value"]},
                                    "data", None, 0.0, f"v2 neighbor {n['param']}={n['value']}") for n in neighbors]
                results = run(specs)
                rows = []
                base_e = base_metrics["expectancy_pips"]
                for neighbor, result in zip(neighbors, results):
                    m = core.metrics(result, target_ctx.symbols[target.symbol], float(target_ctx.cfg["lots"]))
                    e = m["expectancy_pips"]
                    rows.append({**neighbor, "metrics": m, "positive": core.positive_expectancy(m),
                                 "below_floor": e is not None and e < -base_e})
                if not rows:
                    g4 = {"status": "pass", "ratio": None, "neighbors": [], "skipped": skipped,
                          "note": "no adjustable parameters; preserved existing gate-4 behavior"}
                else:
                    ratio = sum(row["positive"] for row in rows) / len(rows)
                    ok = ratio >= float(target_ctx.cfg["neighbor_min_positive_ratio"]) and not any(r["below_floor"] for r in rows)
                    g4 = {"status": "pass" if ok else "fail", "ratio": ratio, "neighbors": rows, "skipped": skipped,
                          "threshold_ratio": float(target_ctx.cfg["neighbor_min_positive_ratio"])}
                rec_gates["4"] = g4
            else:
                rec_gates["4"] = _status("not_reached")
            if rec_gates["4"]["status"] == "pass":
                admit_validation(target, "B gate 5")
                min_val = int(config["B"]["minimum_trades_by_interval"]["validate_minimum"])
                rec_gates["5"] = validation_gate(target, target_ctx, n_family, min_val, "v2 validation")
            else:
                rec_gates["5"] = _status("not_reached")
            # Existing correlation stage for B is explicitly separate from A's nine-year rule.
            rec_gates["A4"] = _status("not_applicable")

        if kind == "A":
            gate_statuses = [g.get("status") for g in rec_gates.values()]
            passed = all(s == "pass" for s in gate_statuses)
        else:
            passed = all(rec_gates[str(i)]["status"] == "pass" for i in range(1, 6))
            # The statistical gates establish a candidate only. Batch/correlation policy is
            # not finalized here, so B cannot be marked eligible for automatic shadow entry.
            rec_gates["correlation"] = _status("pending_cohort")
        range_keys = ("development",) if kind == "A" and a_window == "development" else ("tune", "validate")
        range_obj = {k: [a.isoformat(), b.isoformat()] for k, (a, b) in target_ctx.ranges.items()
                     if k in range_keys}
        lineage = {"family_id": family_ids.get(code, _get(reservation, "family_id")),
                   "classification": kind, "family_n": n_family,
                   "ruleset_id": snapshot["ruleset_id"], "rules_hash": snapshot["rules_hash"],
                   "request_fingerprint": _get(reservation, "request_fingerprint")}
        series_start, series_end = target_ctx.ranges[interval]
        daily_series = stable_daily_pips(base["trades"], target_ctx.symbols[target.symbol],
                                         float(target_ctx.cfg["lots"]), series_start, series_end,
                                         end_of_data_at_exclusive_end=bool(config["A"]["A3"].get("end_of_data_at_exclusive_end", True)))
        rec = {"code": code, "name": target.name, "version": target.version,
               "sheet_sha256": target.sheet_sha256, "code_sha256": target.code_sha256,
               "symbol": target.symbol, "timeframe": target.timeframe, "screened_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "elapsed_seconds": round(time.perf_counter() - elapsed[code], 1),
               "run_seconds": round(runs_seconds[code], 1), "passed": passed, "first_round_passed": passed,
               "ruleset_id": snapshot["ruleset_id"], "rules_hash": snapshot["rules_hash"],
               "system_sha256": target_ctx.system,
               "stopped_at": next((k for k, g in rec_gates.items() if g.get("status") in ("fail", "pending_cohort")), None),
               "ranges": range_obj,
               "weighting": "每筆點數 × 實際開倉手數 ÷ 固定手數（沿用既有篩選 estimand）",
               "correlation_series": {"start": series_start.isoformat(), "end_exclusive": series_end.isoformat(),
                                      "unit": "weighted_expectancy_pips_by_utc_close_date",
                                      "daily": {day.isoformat(): float(value) for day, value in daily_series.items()}},
               "config": config, "rules_snapshot": snapshot, "lineage": lineage,
               "round1": {"expectancy_pips": common_metric["expectancy_pips"],
                          **_first_round_cost_metrics(base.get("closed_trade_costs"), base_metrics,
                                                      base_spec.spec, base_spec.lots),
                          "expectancy_lots": float(target_ctx.cfg["lots"]),
                          "symbol_spec": copy.deepcopy(target_ctx.symbols[target.symbol]),
                          "confidence": common_metric["confidence"], "lower_bound": ci["bootstrap"]["lower_bound"],
                          "iid_lower_bound": ci["bootstrap"]["iid_lower_bound"],
                          "moving_block_lower_bound": ci["bootstrap"]["moving_block_lower_bound"],
                          "family_n": n_family, "sample_size": common_metric["n_trades"],
                          "bootstrap": ci["bootstrap"]},
               "gates": rec_gates}
        if kind == "B":
            rec["candidate_passed"] = passed
            rec["passed"] = False
            rec["first_round_passed"] = False
            rec["correlation"] = dict(rec_gates["correlation"])
        for gid in ("5", str((a_gate5 or {}).get("gate_id") or "A5")):
            if gid in rec_gates and "validation_use" in rec_gates[gid]:
                rec["validation_use"] = rec_gates[gid]["validation_use"]
        outcomes[code] = (rec, base_results[code])
    return outcomes
