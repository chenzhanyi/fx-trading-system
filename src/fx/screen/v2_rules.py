"""Immutable snapshots and validation for the inactive two-round screen rules."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[3] / "config" / "screen_v2.yaml"
LEGACY_RULESET_ID = "legacy_five_gate_v1"
CURRENT_RULES_REVISION = 2
# Revision 2 (user rulings 2026-11-23). Revision 1 snapshots carry no
# ``rules_revision`` key and keep scoring A on the nine-year development window.
A_VALIDATION_GATE_V2 = {
    "gate_id": "A5", "window": "b_validate", "requires": "A1_A2_A3_pass", "minimum_trades": 10,
    "acceptance": "min(iid_lower_bound, block_lower_bound) > 0",
    "confidence": "confidence_by_symbol_family_n",
    "validation_use": "once_per_frozen_version", "usage_log": "shared_with_B",
}


def rules_revision(config: dict[str, Any]) -> int:
    return int(config.get("rules_revision", 1)) if isinstance(config, dict) else 1


def a_first_batch_window(config: dict[str, Any]) -> str:
    """Interval name for A1-A4: ``development`` in revision 1, ``b_tune`` from revision 2."""
    return str(((config or {}).get("A") or {}).get("first_batch_window") or "development")


def a_validation_gate(config: dict[str, Any]) -> dict[str, Any] | None:
    """The class A second-batch validation gate, or None for revision 1 snapshots."""
    gate = ((config or {}).get("A") or {}).get("validation_gate")
    return dict(gate) if isinstance(gate, dict) else None


@dataclass(frozen=True)
class RulesSnapshot:
    ruleset_id: str
    enabled: bool
    config_sha256: str
    _config_json: str
    mode: str

    @property
    def config(self) -> dict[str, Any]:
        # Return a fresh tree so callers cannot mutate the captured snapshot.
        return json.loads(self._config_json)

    def as_dict(self) -> dict[str, Any]:
        return {"ruleset_id": self.ruleset_id, "enabled": self.enabled,
                "config_sha256": self.config_sha256, "mode": self.mode,
                "config": self.config}


def canonical_json(value: Any) -> str:
    """Stable JSON encoding used for both persisted snapshots and fingerprints."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def validate_rules(config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise ValueError("rules config must be a mapping")
    required = {"schema_version", "ruleset_id", "enabled", "intervals", "classification",
                "confidence_by_symbol_family_n", "family_n", "bootstrap", "A", "B", "family", "second_round"}
    missing = required - config.keys()
    if missing:
        raise ValueError(f"missing rules sections: {', '.join(sorted(missing))}")
    if config["schema_version"] != 1 or not isinstance(config["enabled"], bool):
        raise ValueError("unsupported schema_version or enabled value")
    if config["ruleset_id"] != "two_round_v2":
        raise ValueError("unexpected ruleset_id")
    revision = config.get("rules_revision", 1)
    if type(revision) is not int or revision not in (1, 2):
        raise ValueError("unsupported rules_revision")
    def section(name: str, keys: set[str]) -> dict:
        obj = config[name]
        if not isinstance(obj, dict) or not keys <= obj.keys():
            raise ValueError(f"invalid {name} section")
        return obj
    intervals = section("intervals", {"development", "b_tune", "b_validate", "holdout"})
    for name in ("development", "b_tune", "b_validate", "holdout"):
        interval = intervals[name]
        if not isinstance(interval, dict) or "start" not in interval or "end_exclusive" not in interval:
            raise ValueError(f"invalid intervals.{name}")
    expected_intervals = {
        "development": {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2024-01-01T00:00:00Z", "years": 9},
        "b_tune": {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2021-01-01T00:00:00Z", "years": 6},
        "b_validate": {"start": "2021-01-01T00:00:00Z", "end_exclusive": "2024-01-01T00:00:00Z", "years": 3},
        "holdout": {"start": "2024-01-01T00:00:00Z", "end_exclusive": None},
    }
    if intervals != expected_intervals:
        raise ValueError("UTC half-open intervals differ from the ratified periods")
    classification = {"A": "fixed_parameters_and_no_result_driven_edits",
                      "B": "any_tunable_parameter_or_historical_tuning",
                      "ambiguous_provenance": "refuse_v2_entry"}
    if config["classification"] != classification:
        raise ValueError("classification rules differ from the ratified rules")
    bootstrap = section("bootstrap", {"iid", "moving_block", "acceptance"})
    for name in ("iid", "moving_block"):
        part = bootstrap[name]
        if not part.get("enabled") or part.get("replicates") != 10000 or part.get("seed") != 20261118:
            raise ValueError(f"invalid bootstrap.{name} fixed parameters")
    if bootstrap["iid"].get("sample_size") != "n_trades_with_replacement":
        raise ValueError("unexpected IID bootstrap sample size")
    expected_block = {"enabled": True, "replicates": 10000, "seed": 20261118,
                      "order": "close_time_then_entry_time_then_stable_trade_id",
                      "overlap_interval": "entry_inclusive_exit_exclusive",
                      "simultaneous_entries": "each_trade_counts_the_full_simultaneous_open_group",
                      "zero_duration_trade_overlap": False,
                      "length": "min(n, max(5, ceil(arithmetic_mean(open_trade_count_at_each_trade_entry))))",
                      "sampling": "circular_contiguous_blocks_in_close_order",
                      "final_short_block": "continue_circularly_from_sequence_start_then_truncate_at_n_samples"}
    if bootstrap["moving_block"] != expected_block:
        raise ValueError("moving block bootstrap rules differ from the ratified rules")
    if bootstrap.get("estimand") != "existing_lot_weighted_mean_per_trade_expectancy_pips" or bootstrap.get("store_resolved_block_length_and_both_bounds") is not True:
        raise ValueError("bootstrap estimand/audit fields differ from the ratified rules")
    if bootstrap["acceptance"] != "min(iid_lower_bound, block_lower_bound) > 0":
        raise ValueError("unexpected bootstrap acceptance rule")
    if config["family"].get("maximum_upgrades") != 2 or config["family"].get("maximum_versions_entering_first_round") != 3:
        raise ValueError("family upgrade/version limits differ from the ratified rules")
    if config["family"].get("holdout_uses") != 1:
        raise ValueError("holdout family limit must be one")
    if config["A"].get("A4", {}).get("threshold") != 0.7 or config["A"]["A4"].get("comparison") != "strict_greater":
        raise ValueError("unexpected A4 correlation rule")
    if config["family"].get("identity", {}).get("identity_and_classification_immutable_after_first_round_entry") is not True:
        raise ValueError("family identity/classification must be immutable")
    if config["A"].get("A3", {}).get("removal_count") != "ceil(n_trades * 0.05)":
        raise ValueError("unexpected A3 trimming rule")
    tiers = config["confidence_by_symbol_family_n"]
    if tiers != [
        {"n_min": 1, "n_max": 20, "one_sided_confidence": 0.95},
        {"n_min": 21, "n_max": 100, "one_sided_confidence": 0.975},
        {"n_min": 101, "n_max": None, "one_sided_confidence": 0.99},
    ]:
        raise ValueError("confidence tiers differ from the ratified values")
    if config["family_n"] != {"unit": "distinct_family_per_symbol", "increment": "once_on_first_round_entry",
                              "monotonic": True, "reserve_before_scoring": True,
                              "aborted_attempts_remain_counted": True}:
        raise ValueError("family N allocation rules differ from the ratified values")
    if config["A"].get("minimum_trades") != 30 or config["A"].get("A3", {}).get("positive_years_fraction_min") != 0.60:
        raise ValueError("unexpected A sample/year thresholds")
    if config["A"].get("A3", {}).get("end_of_data_at_exclusive_end") is not True:
        raise ValueError("A3 calendar-year assignment must respect the exclusive data end")
    a2 = config["A"].get("A2", {})
    if a2.get("fixed_spread_pips") != {"EURUSD": 1.6, "XAUUSD": 53.0} or a2.get("require_positive_expectancy_under_all_three_cost_cases") is not True:
        raise ValueError("unexpected A2 cost stress rules")
    if a2.get("cases") != [
        {"name": "data_spread_plus_slippage_0_5", "mode": "data", "slippage_pips": 0.5},
        {"name": "data_spread_plus_slippage_1_0", "mode": "data", "slippage_pips": 1.0},
        {"name": "fixed_worse_spread", "mode": "fixed", "slippage_pips": 0.0},
    ]:
        raise ValueError("unexpected A2 stress cases")
    for key, expected in (("tune_minimum", 20), ("validate_minimum", 10)):
        if config["B"].get("minimum_trades_by_interval", {}).get(key) != expected:
            raise ValueError(f"unexpected B {key}")
    if config["B"].get("preserve_existing_five_gate_flow") is not True or config["B"].get("preserve_parameter_neighborhood_gate") is not True or config["B"].get("validation_use") != "once_per_frozen_version":
        raise ValueError("B legacy gate or one-use validation rules differ")
    if config["intervals"]["development"].get("start") != "2015-01-01T00:00:00Z" or config["intervals"]["development"].get("end_exclusive") != "2024-01-01T00:00:00Z":
        raise ValueError("development interval differs from the ratified UTC half-open period")
    for case in config["A"].get("A2", {}).get("cases", []):
        for val in case.values():
            if isinstance(val, float) and not math.isfinite(val):
                raise ValueError("rule numbers must be finite")
    def ensure_finite(value: Any) -> None:
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("rule numbers must be finite")
        if isinstance(value, dict):
            for child in value.values():
                ensure_finite(child)
        elif isinstance(value, list):
            for child in value:
                ensure_finite(child)
    ensure_finite(config)
    a_section = config["A"]
    new_keys = {"first_batch_window", "validation_gate"}
    if revision == 1:
        # Historical snapshots: A judged on the nine-year development window, no A5.
        if new_keys & a_section.keys() or "forbid_upgrade_after_validation_use_or_first_round_failure" in config["family"]:
            raise ValueError("revision 1 rules cannot carry revision 2 fields")
        return
    if a_section.get("first_batch_window") != "b_tune":
        raise ValueError("revision 2 class A first batch must use b_tune only")
    if a_section.get("A4", {}).get("correlation_window") != "b_tune":
        raise ValueError("revision 2 A4 correlation window must be b_tune")
    if (config.get("correlation_cohort") or {}).get("windows", {}).get("A") != "b_tune":
        raise ValueError("revision 2 class A cohort window must be b_tune")
    if a_section.get("validation_gate") != A_VALIDATION_GATE_V2:
        raise ValueError("revision 2 class A validation gate differs from the ratified rule")
    if config["family"].get("forbid_upgrade_after_validation_use_or_first_round_failure") is not True:
        raise ValueError("revision 2 must forbid upgrades after validation use or first-round failure")


def load_rules(path: str | Path | None = None) -> RulesSnapshot:
    config_path = Path(path) if path is not None else DEFAULT_CONFIG
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot load rules config {config_path}: {exc}") from exc
    validate_rules(config)
    return RulesSnapshot(config["ruleset_id"], config["enabled"], canonical_hash(config), canonical_json(config),
                         "v2" if config["enabled"] else "legacy")


def snapshot_for_submission(path: str | Path | None = None) -> RulesSnapshot:
    """Freeze routing at submission time; an inactive config routes to legacy rules."""
    snapshot = load_rules(path)
    if snapshot.enabled:
        return snapshot
    return RulesSnapshot(LEGACY_RULESET_ID, False, snapshot.config_sha256, snapshot._config_json, "legacy")


def submission_snapshot(legacy_cfg: dict[str, Any], segments: dict[str, Any],
                       path: str | Path | None = None) -> dict[str, Any]:
    """Capture v2 routing and legacy submission inputs together for a queued job."""
    if not isinstance(legacy_cfg, dict) or not isinstance(segments, dict):
        raise ValueError("legacy_cfg and segments must be mappings")
    rules = snapshot_for_submission(path).as_dict()
    payload = {"rules": rules,
               "legacy": {"config": json.loads(canonical_json(legacy_cfg)),
                          "segments": json.loads(canonical_json(segments))}}
    payload["snapshot_sha256"] = canonical_hash(payload)
    return payload
