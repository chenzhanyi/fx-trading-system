"""Pure identity and evidence matching helpers for native shadow pipelines."""
from __future__ import annotations

import pathlib


def family_n_from_record(record):
    """Prefer the compatibility root field, falling back to the v2 lineage receipt."""
    if record.get("family_n") is not None:
        return record["family_n"]
    return (record.get("lineage") or {}).get("family_n")


def decision_for_candidate(rows, candidate):
    for row in rows:
        if (row.get("strategy") == candidate.get("code")
                and row.get("version") == candidate.get("version")
                and row.get("symbol") == candidate.get("symbol")):
            return row
    return None


def match_shadow_evidence(candidates, pipelines, auto_view, workers, *, observed_at=None,
                         decision_for_candidate_fn=None):
    """Match read-only native shadow state on the full strategy/version/symbol identity."""
    auto_ids = set(auto_view.get("auto") or [])
    pending = auto_view.get("pending") or []
    skipped = auto_view.get("skipped") or []
    assignments = workers.get("assignments") or {}
    out = {}
    for candidate in candidates:
        key = candidate["key"]
        matches = [row for row in pipelines
                   if isinstance(row.get("config"), dict)
                   and row["config"].get("strategy") == candidate.get("code")
                   and row["config"].get("version") == candidate.get("version")
                   and row["config"].get("symbol") == candidate.get("symbol")]
        other_symbols = [row.get("config", {}) for row in pipelines
                         if isinstance(row.get("config"), dict)
                         and row["config"].get("strategy") == candidate.get("code")
                         and row["config"].get("version") == candidate.get("version")
                         and row["config"].get("symbol") != candidate.get("symbol")]
        if len(matches) > 1:
            out[key] = {**candidate, "state": "identity_ambiguous", "matching_pipeline_count": len(matches),
                        "observed_at": observed_at}
            continue
        if matches:
            row = matches[0]
            config, status = row["config"], row.get("status") or {}
            pipeline_id = config.get("id")
            is_auto = pipeline_id in auto_ids or row.get("auto") is True
            location = assignments.get(pipeline_id) or status.get("executor") or "local"
            out[key] = {**candidate,
                "state": "auto_enrolled" if is_auto else "existing_pipeline",
                "pipeline_id": pipeline_id, "pipeline_auto": is_auto,
                "configured_market_source": config.get("source"),
                "observed_market_source": status.get("last_bar_source"),
                "observed_source_counts": status.get("sources_admitted"),
                "calculation_location": location, "executor": status.get("executor"),
                "pipeline_state": status.get("state"), "pipeline_as_of": status.get("as_of"),
                "assignment": assignments.get(pipeline_id),
                "other_symbol_pipelines": [{"id": x.get("id"), "symbol": x.get("symbol")}
                                           for x in other_symbols],
                "observed_at": observed_at}
            continue
        decision_fn = decision_for_candidate_fn or decision_for_candidate
        decision = (decision_fn(pending, candidate) or decision_fn(skipped, candidate))
        out[key] = {**candidate,
            "state": decision.get("status") if decision else "awaiting_native_scan",
            "reason": decision.get("reason") if decision else None,
            "configured_source": (auto_view.get("sources") or {}).get(candidate.get("symbol")),
            "last_native_scan": auto_view.get("last_scan"),
            "auto_enrollment_enabled": auto_view.get("enabled"),
            "other_symbol_pipelines": [{"id": x.get("id"), "symbol": x.get("symbol")}
                                       for x in other_symbols],
            "observed_at": observed_at}
    return out


def shadow_candidates_from_screen(screen):
    return [{"key": key, "code": row.get("code"), "version": row.get("version"),
             "symbol": row.get("symbol"), "classification": row.get("classification"),
             "timeframe": row.get("timeframe"), "screened_at": row.get("screened_at")}
            for key, row in screen.items()
            if row.get("category") == "first_round_pass" and row.get("first_round_passed") is True
            and row.get("code") and isinstance(row.get("version"), int) and row.get("symbol")]


def wait_for_shadow_evidence(screen, *, timeout_seconds=65, poll_seconds=5, ledger_baseline=None,
                             shadow_root=None, shadow_candidates_from_screen,
                             configured_shadow_root, json_request, now,
                             match_shadow_evidence, snapshot_shadow_pipeline_sha, snapshot_old_ledgers,
                             check_old_ledger_integrity, time_module):
    """Observe the native 60-second auto-enroller; this only issues GET requests."""
    candidates = shadow_candidates_from_screen(screen)
    if not candidates:
        return {}
    shadow_root = pathlib.Path(shadow_root or configured_shadow_root())
    deadline = time_module.monotonic() + timeout_seconds
    evidence = {}
    while True:
        auto_view = json_request("/api/shadow/_auto")
        pipelines = json_request("/api/shadow")
        workers = json_request("/api/shadow/workers")
        evidence = match_shadow_evidence(candidates, pipelines, auto_view, workers, observed_at=now())
        if auto_view.get("enabled") is False:
            for row in evidence.values():
                if row.get("state") == "awaiting_native_scan":
                    row["state"] = "native_auto_disabled"
                    row["reason"] = auto_view.get("error") or "原生自動加入目前停用"
            return evidence
        baseline_hashes = (ledger_baseline or {}).get("sha256", {})
        for row in evidence.values():
            if row.get("state") in ("auto_enrolled", "existing_pipeline") \
                    and not (row.get("new_pipeline_sha_observation") or {}).get("stable"):
                observation = snapshot_shadow_pipeline_sha(row.get("pipeline_id"), shadow_root,
                                                           observed_at=now())
                if observation.get("stable"):
                    row["new_pipeline_sha_observation"] = observation
                    row.pop("new_pipeline_sha_error", None)
                else:
                    row["new_pipeline_sha_error"] = observation.get("reason")
            if row.get("state") == "auto_enrolled" and "old_ledger_sha_at_observation" not in row:
                observed = snapshot_old_ledgers()
                observed_hashes = observed.get("sha256", {})
                changes = sorted(path for path in set(baseline_hashes) | set(observed_hashes)
                                 if baseline_hashes.get(path) != observed_hashes.get(path))
                row["old_ledger_sha_at_observation"] = observed
                row["old_ledger_unchanged_at_observation"] = not changes
                foreign = []
                if changes:
                    integrity = check_old_ledger_integrity(ledger_baseline, observed)
                    row["old_ledger_integrity_at_observation"] = integrity
                    foreign = integrity["foreign_files"]
                # Only writes not made by the shadow service count as changes (ruling 2026-11-23).
                row["old_ledger_changed_files_at_observation"] = foreign
        terminal = {"auto_enrolled", "existing_pipeline", "skipped", "identity_ambiguous"}
        sha_stable = lambda row: row.get("state") not in ("auto_enrolled", "existing_pipeline") \
            or (row.get("new_pipeline_sha_observation") or {}).get("stable") is True
        if all(row.get("state") in terminal and sha_stable(row) for row in evidence.values()):
            return evidence
        remaining = deadline - time_module.monotonic()
        if remaining <= 0:
            for row in evidence.values():
                if row.get("state") in ("pending", "awaiting_native_scan"):
                    row["native_decision_status"] = row.get("state")
                    row["state"] = "bounded_wait_elapsed"
                elif not sha_stable(row):
                    row["new_pipeline_sha_status"] = "bounded_wait_without_stable_hash"
            return evidence
        time_module.sleep(min(poll_seconds, remaining))
