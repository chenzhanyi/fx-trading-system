"""Screening orchestration extracted from the batch coordinator.

All coordinator-owned state and patch points are explicit arguments.
"""
from __future__ import annotations


def source_matches(origin, key, family, fingerprint, plan_id=None):
    return bool(key and family and fingerprint and origin.get("key") == key
                and origin.get("family_id") == family and origin.get("fingerprint") == fingerprint
                and (plan_id is None or origin.get("plan") == plan_id))


def legacy_batch_outcome(directory, current, key, family, fingerprint):
    """Read the operator's decision for this exact legacy freeze and registered source."""
    from fx.screen.legacy_review import effective_metadata, validated_disposition

    receipt = validated_disposition(directory, current)
    row = {"code": directory.name, "version": current.get("version"), "family_id": family,
           "state": "held", "category": "legacy_review_pending", "first_round_passed": False}
    if not receipt:
        return None, {**row, "reason": "舊版尚無與目前凍結和證據相符的處置收據"}
    if (receipt.get("code") != directory.name or receipt.get("family_id") != family
            or receipt.get("source_key") != key or receipt.get("source_fingerprint") != fingerprint
            or any(receipt.get(k) != current.get(k) for k in ("version", "code_sha256", "sheet_sha256"))):
        return None, {**row, "category": "source_integrity_mismatch", "reason": "舊版處置與批次鎖定來源或版本不符"}
    row["legacy_disposition"] = receipt
    status = receipt["status"]
    if status == "qualified":
        meta = effective_metadata(directory, current, check_sources=True)
        if meta.get("family_id") == family and meta.get("classification") in ("A", "B"):
            return meta, row
        return None, {**row, "category": "source_integrity_mismatch", "reason": "舊版資格收據與批次家族不符"}
    if status in ("deferred", "closed", "preserved"):
        row.update(state="legacy_resolved", category="legacy_" + status)
    row["reason"] = receipt.get("reason") or "等待人工複核"
    return None, row


def legacy_job_observed(detail, version):
    return (detail.get("version") == version and not detail.get("auto_retry_pending")
            and (detail.get("state") in ("idle", "skipped", "error", "cancelled", "interrupted")
                 or (detail.get("state") == "done" and detail.get("record_state") == "current")))


def owns_retuning_freeze(tuning, frozen, family):
    """Match the running retune's registered original, including the window just after its upgrade."""
    from fx.screen.batch_state import valid_digest

    source = tuning.get("source_freeze")
    current = frozen.get("current") or {}
    if not isinstance(source, dict) or tuning.get("state") != "retune":
        return False
    version = source.get("version")
    hashes = ("sheet_sha256", "code_sha256")
    if (type(version) is not int or version < 1 or type(current.get("version")) is not int
            or current["version"] not in (version, version + 1) or not all(valid_digest(source.get(k)) for k in hashes)):
        return False
    metadata = current.get("screen_v2") or {}
    if metadata.get("classification") != "B" or metadata.get("family_id") != family:
        return False
    originals = (current,) if current["version"] == version else frozen.get("history", [])
    return any(isinstance(old, dict) and old.get("version") == version
               and all(old.get(k) == source[k] for k in hashes)
               and (old.get("screen_v2") or {}).get("classification") == "B"
               and (old.get("screen_v2") or {}).get("family_id") == family
               for old in originals)


def formal_tuning_outcome(detail, code, version, classification, paused):
    """Return a pending flag or a terminal disposition for this freeze's formal tuning."""
    if classification != "B" or "formal_tuning" not in detail:
        return False, None
    tuning = detail["formal_tuning"] or {}
    state = tuning.get("state") if isinstance(tuning, dict) else None
    if state == "done":
        if detail.get("auto_retry_pending"):
            return True, None
        if detail.get("state") not in ("error", "interrupted", "cancelled"):
            return False, None
        return False, {"code": code, "version": version, "classification": "B",
                       "state": "held", "category": "screen_error", "job_id": detail.get("id"),
                       "reason": detail.get("message") or "已選參版本的正式篩選作業未完成"}
    if state in ("waiting", "pending", "grid", "scan", "mark", "retune", "screen",
                 "paused", "manual", "auto_off", "review"):
        return True, None
    if state == "held" and detail.get("record_state") != "current" and paused():
        # Older consoles use 'held' for a paused batch as well as for evidence requiring review.
        return True, None
    row = {"code": code, "version": version, "classification": "B",
           "reason": (tuning.get("message") if isinstance(tuning, dict) else None) or "無法核對正式調優狀態"}
    if state == "first_batch_fail":
        return False, {**row, "state": "guarded", "category": "tuning_first_batch_fail", "first_round_passed": False}
    return False, {**row, "state": "held", "category": "tuning_requires_attention"}


def screen_and_wait(
    manifest, batch, items, poll_seconds, *, one_tick=False, plan_id=None, global_getter,
):
    dispositions, receipts, qualifications = {}, [], {}
    waiting = {}
    items_by_key = {}
    groups = global_getter("collections").defaultdict(list)
    family_ids = batch.get("family_ids", {})
    controls = global_getter("cohort_control_dir")(batch)
    def cancelled():
        return (controls / "CANCEL").exists()
    def paused():
        return global_getter("PAUSE_FILE").exists() or (controls / "PAUSE").exists()
    def stopped():
        return (dispositions, receipts, False) if one_tick else (dispositions, receipts)
    for item in items:
        if cancelled():
            return stopped()
        key, code = item.get("key"), item.get("code")
        items_by_key[key] = item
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
            detail = global_getter("json_request")(
                "/api/screen/" + global_getter("urllib").parse.quote(code) + "/job")
            fingerprint = batch["idea_snapshots"][key]["fingerprint"]
            if (not source_matches(origin, key, family_ids.get(key), fingerprint, plan_id)
                    or (v2.get("family_id") and v2["family_id"] != family_ids.get(key))):
                dispositions[key] = {"code": code, "state": "held", "category": "source_integrity_mismatch",
                                      "reason": "origin/family/fingerprint mismatch"}
                continue
            tuning = detail.get("formal_tuning")
            if isinstance(tuning, dict) and tuning.get("retune_in_progress") is True:
                if detail.get("code") == code and owns_retuning_freeze(tuning, frozen, family_ids[key]):
                    waiting[key] = item
                else:
                    dispositions[key] = {"code": code, "state": "held", "category": "freeze_verify_mismatch",
                                         "reason": "調優執行中的來源凍結與本批次版本、指紋或家族不符"}
                continue
            strategy = global_getter("json_request")(
                "/api/strategies/" + global_getter("urllib").parse.quote(code))
            freeze_evidence = global_getter("verified_freeze")(code)
            if not global_getter("strategy_verified_for_screen")(strategy, freeze_evidence):
                dispositions[key] = {"code": code, "state": "held", "category": "freeze_verify_mismatch",
                                     "reason": "current freeze hash/verification evidence does not match"}
                continue
            if current.get("screen_v2") is None:
                v2, legacy = legacy_batch_outcome(directory, current, key, family_ids[key], fingerprint)
                if v2 is None:
                    if not legacy_job_observed(detail, current.get("version")):
                        legacy.update(state="held", category="dispatch_pending", reason="此版本仍有篩選任務待確認")
                    dispositions[key] = legacy
                    continue
                qualifications[key] = legacy["legacy_disposition"]
            classification, timeframe = v2.get("classification"), strategy.get("timeframe")
            if (not v2.get("family_id") or classification not in ("A", "B")
                    or timeframe not in ("M1", "M5", "M15", "H1", "H4", "D1")):
                dispositions[key] = {"code": code, "state": "held", "category": "classification_missing",
                                     "reason": "frozen family/classification/timeframe missing"}
                continue
            pending, decision = formal_tuning_outcome(detail, code, strategy.get("version"), classification, paused)
            if decision:
                dispositions[key] = decision
                continue
            if pending or detail.get("auto_retry_pending"):
                waiting[key] = item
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
                stop_gate = record.get("stopped_at")
                category = ("A3_fail" if classification == "A" and stop_gate == "A3" else
                            "zero_trades" if verify.get("n_trades") == 0 else
                            "first_round_pass" if record.get("first_round_passed") is True else
                            "screen_record_present")
                dispositions[key] = {"code": code, "state": "already_screened", "job_id": detail.get("id"),
                    "category": category, "classification": classification,
                    "timeframe": timeframe, "version": strategy.get("version"),
                    "family_id": family_ids[key], "stopped_at": stop_gate,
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
                if detail.get("eligible") is not False or not reasons:
                    dispositions[key] = {"code": code, "state": "held", "category": "dispatch_unobserved",
                                         "reason": "尚未取得當前版本的篩選或守門收據"}
                    continue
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
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
            dispositions[key or code] = {"code": code, "state": "held", "reason": str(exc)[:400]}

    submitted = {}
    for worker, rows in groups.items():
        if worker == "_existing":
            submitted.update({row["code"]: row for row in rows})
            continue
        for offset in range(0, len(rows), 50):
            subset = rows[offset:offset + 50]
            while paused() or global_getter("active_development_work")():
                if cancelled():
                    return stopped()
                if one_tick:
                    return dispositions, receipts, True
                global_getter("time").sleep(max(5, poll_seconds))
            if cancelled():
                return stopped()
            receipt = global_getter("json_request")("/api/screen/jobs", {
                "worker": worker, "only_new": True,
                "items": [{"code": row["code"], "version": row["version"]} for row in subset],
            })
            if receipt.get("jobs") or any(r.get("status") != "deferred" for r in receipt.get("rejected", [])):
                receipts.append({"worker": worker, "keys": [row["key"] for row in subset],
                                 "jobs": receipt.get("jobs", []), "rejected": receipt.get("rejected", [])})
            accepted_codes = {job.get("code") for job in receipt.get("jobs", [])}
            rejected_codes = {item.get("code") for item in receipt.get("rejected", [])}
            for row in subset:
                if row["code"] in accepted_codes:
                    submitted[row["code"]] = row
                elif row["code"] in rejected_codes:
                    rejection = next(x for x in receipt.get("rejected", []) if x.get("code") == row["code"])
                    if rejection.get("status") == "deferred":
                        waiting[row["key"]] = items_by_key[row["key"]]
                        continue
                    if rejection.get("status") == "skipped":
                        latest = global_getter("json_request")(
                            "/api/screen/" + global_getter("urllib").parse.quote(row["code"]) + "/job")
                        if latest.get("version") == row["version"] and (latest.get("id") or
                                (latest.get("record_state") == "current" and latest.get("record_version") == row["version"])):
                            submitted[row["code"]] = row
                            continue
                        dispositions[row["key"]] = {"code": row["code"], "state": "held",
                            "reason": "existing first-round receipt does not match the requested version"}
                        continue
                    dispositions[row["key"]] = {"code": row["code"], "state": "screen_rejected",
                                                 "category": "screen_guard_refused",
                                                 "reason": rejection.get("reason"),
                                                 "classification": row["classification"],
                                                 "timeframe": row["timeframe"], "family_id": row["family_id"]}
    while submitted:
        if cancelled():
            return stopped()
        finished = []
        for code, row in submitted.items():
            detail = global_getter("json_request")("/api/screen/" + global_getter("urllib").parse.quote(code) + "/job")
            if detail.get("version") is not None and detail["version"] != row["version"]:
                dispositions[row["key"]] = {"code": code, "state": "held", "reason": "first-round version changed"}
                finished.append(code)
                continue
            pending, decision = formal_tuning_outcome(detail, code, row["version"], row["classification"], paused)
            if pending or decision:
                if pending:
                    waiting[row["key"]] = items_by_key[row["key"]]
                else:
                    dispositions[row["key"]] = decision
                finished.append(code)
                continue
            if detail.get("state") in ("queued", "running") or detail.get("auto_retry_pending"):
                continue
            if detail.get("state") == "done" and detail.get("record_state") != "current":
                dispositions[row["key"]] = {"code": code, "state": "held", "job_id": detail.get("id"),
                                            "reason": "completed receipt has no matching current first-round record"}
                finished.append(code)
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
            stop_gate = record.get("stopped_at")
            if row["classification"] == "A" and stop_gate == "A3":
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
                "family_id": row["family_id"], "stopped_at": stop_gate,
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
    for key, qualification in qualifications.items():
        if key in dispositions:
            dispositions[key]["legacy_disposition"] = qualification
    if one_tick:
        return dispositions, receipts, bool(waiting)
    # Leave other frozen members free to start. Re-read sources and freeze identity on every
    # pass, since plateau selection can have committed the next version in the meantime.
    while waiting and not cancelled():
        global_getter("time").sleep(max(5, poll_seconds))
        resolved, new_receipts, pending = screen_and_wait(
            manifest, batch, list(waiting.values()), poll_seconds, one_tick=True,
            plan_id=plan_id, global_getter=global_getter)
        dispositions.update(resolved)
        receipts.extend(new_receipts)
        if not pending:
            break
        for key in resolved:
            waiting.pop(key, None)
    return dispositions, receipts


def cancelled_batch_results(strategies_dir, digest, items, *, plan_id=None):
    from fx.screen.core import cancel_batch_scores

    records = cancel_batch_scores(strategies_dir, digest, [item.get("code") for item in items], plan_id=plan_id)
    dispositions = {}
    for item in items:
        code = item.get("code")
        row = {"code": code, "state": "cancelled", "category": "batch_cancelled", "first_round_passed": False,
               "reason": "批次已取消，此批次不再裁定候選"}
        record = records.get(code)
        if record:
            row.update({key: record.get(key) for key in ("version", "family_id", "family_n", "symbol", "timeframe",
                       "statistical_passed", "stopped_at", "lineage", "gates", "screened_at")})
            row["classification"] = (record.get("lineage") or {}).get("classification")
            if record.get("cancelled_batch_sha256") == digest:
                row["reason"] = record["cohort"]["reason"]
            else:
                passed = bool(record.get("first_round_passed"))
                row.update(state="already_screened", first_round_passed=passed,
                           category="first_round_pass" if passed else "screen_record_present",
                           reason="收到取消前，整批首輪裁定已發布")
        dispositions[item.get("key") or "?"] = row
    return dispositions


def withhold_batch_passes(dispositions):
    for row in dispositions.values():
        if row.get("first_round_passed"):
            row["first_round_passed"] = False
            row["category"] = "cohort_unverified"


def finalize_batch_results(strategies_dir, batch_sha256, dispositions):
    """Adjudicate the batch; return "cohort_busy" (rows untouched) when another batch is
    still publishing the same cohort, so the caller retries on a later round."""
    from fx.screen.core import ScreenRefused, finalize_batch_cohorts
    from fx.screen.v2_correlation import CorrelationCohortError

    scored = [row for row in dispositions.values() if row.get("state") in ("done", "already_screened")]
    versions = {row["code"]: row["version"] for row in scored}
    try:
        records = finalize_batch_cohorts(strategies_dir, batch_sha256, versions)
        if any(not (record := records.get(row["code"])) or row["version"] != record.get("version")
               for row in scored):
            raise ScreenRefused("同批裁定缺少與凍結版本一致的結果")
    except BlockingIOError:
        return "cohort_busy"
    except (ScreenRefused, CorrelationCohortError) as exc:
        for row in scored:
            row.update(state="held", category="cohort_unverified", first_round_passed=False, reason=str(exc))
        return
    for row in scored:
        record = records[row["code"]]
        for key in ("first_round_passed", "statistical_passed", "stopped_at", "gates"):
            row[key] = record.get(key)
        if row["first_round_passed"]:
            row["category"] = "first_round_pass"
        elif row.get("category") == "first_round_pass":
            row["category"] = "screen_record_present"
