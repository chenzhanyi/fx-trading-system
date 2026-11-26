"""Screening orchestration extracted from the batch coordinator.

All coordinator-owned state and patch points are explicit arguments.
"""
from __future__ import annotations



def screen_and_wait(
    manifest, batch, items, poll_seconds, *, one_tick=False, global_getter,
):
    dispositions, receipts = {}, []
    groups = global_getter("collections").defaultdict(list)
    family_ids = batch.get("family_ids", {})
    for item in items:
        key, code = item.get("key"), item.get("code")
        if not code or item.get("status") != "done":
            if code:
                try:
                    detail = global_getter("json_request")(
                        "/api/gen/" + global_getter("urllib").parse.quote(code))
                    item["generation_evidence"] = {k: detail.get(k) for k in
                        ("state", "state_note", "last_step_label", "symbol", "origin")}
                except Exception as exc:
                    item["generation_evidence"] = {"read_error": str(exc)[:300]}
            dispositions[key or "?"] = {"code": code, "state": item.get("status"),
                                           "reason": item.get("note") or "generation incomplete"}
            continue
        directory = global_getter("FORMAL_ROOT") / "strategies" / code
        try:
            if directory.is_symlink():
                raise RuntimeError("strategy directory is a symlink")
            state_path, freeze_path = directory / "流程狀態.json", directory / "凍結.json"
            if state_path.is_symlink() or freeze_path.is_symlink():
                raise RuntimeError("strategy metadata is a symlink")
            flow = global_getter("json").loads(state_path.read_text(encoding="utf-8"))
            frozen = global_getter("json").loads(freeze_path.read_text(encoding="utf-8"))
            origin = flow.get("origin") or {}
            current = frozen.get("current") or {}
            v2 = current.get("screen_v2") or {}
            strategy = global_getter("json_request")(
                "/api/strategies/" + global_getter("urllib").parse.quote(code))
            detail = global_getter("json_request")(
                "/api/screen/" + global_getter("urllib").parse.quote(code) + "/job")
            freeze_evidence = global_getter("verified_freeze")(code)
            if not global_getter("strategy_verified_for_screen")(strategy, freeze_evidence):
                dispositions[key] = {"code": code, "state": "held", "category": "freeze_verify_mismatch",
                                     "reason": "current freeze hash/verification evidence does not match"}
                continue
            if (origin.get("key") != key or origin.get("family_id") != family_ids.get(key)
                    or v2.get("family_id") != family_ids.get(key)
                    or origin.get("fingerprint") != batch["idea_snapshots"][key]["fingerprint"]):
                dispositions[key] = {"code": code, "state": "held", "category": "source_integrity_mismatch",
                                      "reason": "origin/family/fingerprint mismatch"}
                continue
            classification, timeframe = v2.get("classification"), strategy.get("timeframe")
            if classification not in ("A", "B") or timeframe not in ("M1", "M5", "M15", "H1", "H4", "D1"):
                dispositions[key] = {"code": code, "state": "held", "category": "classification_missing",
                                     "reason": "frozen classification/timeframe missing"}
                continue
            if detail.get("state") in ("queued", "running"):
                if detail.get("version") is not None and detail.get("version") != strategy.get("version"):
                    dispositions[key] = {"code": code, "state": "held", "category": "active_job_version_mismatch",
                                         "job_id": detail.get("id"), "reason": "existing native job is for a different version"}
                    continue
                groups["_existing"].append({"key": key, "code": code, "version": strategy.get("version"),
                    "classification": classification, "timeframe": timeframe,
                    "family_id": family_ids[key], "existing_job_id": detail.get("id"),
                    "worker_requested": detail.get("worker_requested"),
                    "existing_worker": detail.get("worker")})
                continue
            if detail.get("record_state") == "current":
                outcome = global_getter("json_request")(
                    "/api/screen/" + global_getter("urllib").parse.quote(code))
                record = outcome.get("record") or {}
                verify = (global_getter("json_request")(
                    "/api/strategies/" + global_getter("urllib").parse.quote(code)).get("verify") or {})
                stopped = record.get("stopped_at")
                category = ("A3_fail" if classification == "A" and stopped == "A3" else
                            "zero_trades" if verify.get("n_trades") == 0 else
                            "first_round_pass" if record.get("first_round_passed") is True else
                            "screen_record_present")
                dispositions[key] = {"code": code, "state": "already_screened", "job_id": detail.get("id"),
                    "category": category, "classification": classification,
                    "timeframe": timeframe, "version": strategy.get("version"),
                    "family_id": family_ids[key], "stopped_at": stopped,
                    "first_round_passed": record.get("first_round_passed"),
                    "statistical_passed": record.get("statistical_passed"),
                    "family_n": global_getter("family_n_from_record")(record), "lineage": record.get("lineage"),
                    "gates": record.get("gates"),
                    "symbol": outcome.get("symbol"), "screened_at": record.get("screened_at"),
                    "dispatch_worker": detail.get("worker"), "worker_requested": detail.get("worker_requested"),
                    "message": detail.get("message")}
                continue
            if detail.get("state") == "skipped":
                dispositions[key] = {"code": code, "state": "skipped", "category": "pregate_skipped",
                    "job_id": detail.get("id"), "reason": detail.get("message"),
                    "classification": classification, "timeframe": timeframe,
                    "version": strategy.get("version"), "family_id": family_ids[key],
                    "dispatch_worker": detail.get("worker"), "worker_requested": detail.get("worker_requested")}
                continue
            if detail.get("state") in ("error", "cancelled", "interrupted"):
                dispositions[key] = {"code": code, "state": detail.get("state"),
                    "category": "screen_error", "job_id": detail.get("id"),
                    "reason": detail.get("message"), "classification": classification,
                    "timeframe": timeframe, "family_id": family_ids[key],
                    "dispatch_worker": detail.get("worker")}
                continue
            if detail.get("eligible") is not True:
                reasons = detail.get("reasons") or []
                reason_text = " ".join(str(x) for x in reasons).lower()
                category = "family_pre_refusal" if "family" in reason_text or "家族" in reason_text else "screen_guard_refused"
                dispositions[key] = {"code": code, "state": "guarded", "category": category,
                                     "reason": reasons, "classification": classification,
                                     "timeframe": timeframe, "family_id": family_ids[key]}
                continue
            worker = global_getter("dispatch_worker")(timeframe)
            groups[worker].append({"key": key, "code": code, "version": strategy.get("version"),
                                   "symbol": strategy.get("symbol"),
                                   "classification": classification, "timeframe": timeframe,
                                   "family_id": family_ids[key]})
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            dispositions[key or code] = {"code": code, "state": "held", "reason": str(exc)[:400]}

    submitted = {}
    for worker, rows in groups.items():
        if worker == "_existing":
            submitted.update({row["code"]: row for row in rows})
            continue
        for offset in range(0, len(rows), 50):
            subset = rows[offset:offset + 50]
            if one_tick and (global_getter("PAUSE_FILE").exists() or global_getter("active_development_work")()):
                return dispositions, receipts, True
            while global_getter("PAUSE_FILE").exists() or global_getter("active_development_work")():
                if one_tick:
                    return dispositions, receipts, True
                global_getter("time").sleep(max(5, poll_seconds))
            receipt = global_getter("json_request")("/api/screen/jobs", {
                "worker": worker,
                "items": [{"code": row["code"], "version": row["version"]} for row in subset],
            })
            receipts.append({"worker": worker, "keys": [row["key"] for row in subset],
                             "jobs": receipt.get("jobs", []), "rejected": receipt.get("rejected", [])})
            accepted_codes = {job.get("code") for job in receipt.get("jobs", [])}
            rejected_codes = {item.get("code") for item in receipt.get("rejected", [])}
            for row in subset:
                if row["code"] in accepted_codes:
                    submitted[row["code"]] = row
                elif row["code"] in rejected_codes:
                    rejection = next(x for x in receipt.get("rejected", []) if x.get("code") == row["code"])
                    dispositions[row["key"]] = {"code": row["code"], "state": "screen_rejected",
                                                 "category": "screen_guard_refused",
                                                 "reason": rejection.get("reason"),
                                                 "classification": row["classification"],
                                                 "timeframe": row["timeframe"], "family_id": row["family_id"]}
    if one_tick and submitted:
        for code in list(submitted):
            detail = global_getter("json_request")("/api/screen/" + global_getter("urllib").parse.quote(code) + "/job")
            if detail.get("state") in ("queued", "running"):
                return dispositions, receipts, True
    while submitted:
        finished = []
        for code, row in submitted.items():
            detail = global_getter("json_request")("/api/screen/" + global_getter("urllib").parse.quote(code) + "/job")
            if detail.get("state") in ("queued", "running"):
                continue
            if detail.get("state") == "skipped":
                dispositions[row["key"]] = {"code": code, "job_id": detail.get("id"),
                    "state": "skipped", "category": "pregate_skipped",
                    "classification": row["classification"], "timeframe": row["timeframe"],
                    "version": row["version"], "family_id": row["family_id"],
                    "dispatch_worker": detail.get("worker"), "worker_requested": detail.get("worker_requested"),
                    "message": detail.get("message")}
                finished.append(code)
                continue
            outcome = global_getter("json_request")("/api/screen/" + global_getter("urllib").parse.quote(code))
            record = outcome.get("record") or {}
            strategy = global_getter("json_request")("/api/strategies/" + global_getter("urllib").parse.quote(code))
            stopped = record.get("stopped_at")
            if row["classification"] == "A" and stopped == "A3":
                category = "A3_fail"
            elif (strategy.get("verify") or {}).get("n_trades") == 0:
                category = "zero_trades"
            elif record.get("first_round_passed") is True:
                category = "first_round_pass"
            elif detail.get("state") == "error":
                category = "screen_error"
            else:
                category = "screen_record_present"
            dispositions[row["key"]] = {"code": code, "job_id": detail.get("id"),
                "state": detail.get("state"), "category": category,
                "classification": row["classification"], "timeframe": row["timeframe"],
                "version": row["version"],
                "family_id": row["family_id"], "stopped_at": stopped,
                "first_round_passed": record.get("first_round_passed"),
                "statistical_passed": record.get("statistical_passed"),
                "family_n": global_getter("family_n_from_record")(record), "lineage": record.get("lineage"),
                "gates": record.get("gates"),
                "symbol": outcome.get("symbol"), "screened_at": record.get("screened_at"),
                "dispatch_worker": detail.get("worker"), "worker_requested": detail.get("worker_requested"),
                "message": detail.get("message")}
            finished.append(code)
        for code in finished:
            submitted.pop(code, None)
        if submitted and one_tick:
            return dispositions, receipts, True
        if submitted:
            global_getter("time").sleep(max(5, poll_seconds))
    return (dispositions, receipts, False) if one_tick else (dispositions, receipts)
