"""Pure policy decisions used by the registered main batch coordinator."""
from __future__ import annotations

def active_gen(gen):
    queue = gen.get("queue") or {}
    return bool(queue.get("queued") or queue.get("running"))


def quota_has_capacity(quota, global_getter):
    if quota and quota.get("provider") == "claude" and quota.get("untracked") is True:
        return True
    return bool(quota and not quota.get("rate_limit_reached_type")
                and type(quota.get("used_percent")) in (int, float)
                and quota["used_percent"] < global_getter("QUOTA_USED_STOP_PERCENT"))


def coordinator_pause_reason(*, manual_pause, development_busy, model_ok, quota, global_getter):
    if manual_pause:
        return "manual_pause"
    if development_busy:
        return "development_work"
    if not model_ok:
        return "model_policy_changed"
    if not global_getter("quota_has_capacity")(quota):
        return "quota_unknown_or_below_25_percent_reserve"
    return None


def dispatch_worker(timeframe):
    if timeframe not in ("M1", "M5", "M15", "H1", "H4", "D1"):
        raise ValueError("unsupported timeframe")
    return "local" if timeframe == "M1" else "auto"


def strategy_verified_for_screen(strategy, freeze_evidence):
    verify = strategy.get("verify") or {}
    freeze = strategy.get("freeze") or {}
    return bool(freeze_evidence and freeze.get("status") == "frozen"
                and freeze.get("version") == freeze_evidence.get("version")
                and verify.get("passed") is True and verify.get("current") is True)


def checkpoint_owns_plan(active, plan):
    return bool(active and active.get("plan_id") and plan
                and plan.get("id") == active.get("plan_id"))


def may_resume_owned_plan(active, plan, quota, *, model_ok, development_busy, global_getter):
    return (global_getter("checkpoint_owns_plan")(active, plan) and active.get("paused_reason") in {
                "manual_pause", "development_work", "model_policy_changed",
                "quota_unknown_or_below_25_percent_reserve"}
            and plan.get("state") == "paused"
            and not (plan.get("quota") or {}).get("active")
            and global_getter("quota_has_capacity")(quota) and model_ok and not development_busy)


def may_auto_resume_coordinator_plan(active, plan, quota, *, model_ok, development_busy, global_getter):
    recoverable_reasons = {"development_work", "model_policy_changed",
                           "quota_unknown_or_below_25_percent_reserve"}
    reason = active.get("paused_reason")
    owner = active.get("pause_owner")
    owned_pause = owner == "coordinator" or (owner is None and reason in recoverable_reasons)
    return (owned_pause and reason in recoverable_reasons
            and global_getter("checkpoint_owns_plan")(active, plan)
            and plan.get("state") == "paused"
            and not (plan.get("quota") or {}).get("active")
            and global_getter("quota_has_capacity")(quota) and model_ok and not development_busy)


def terminal_hold_reason(final, batch, screen, global_getter):
    rows = final.get("items", [])
    item_keys = [row.get("key") for row in rows]
    missing_keys = sorted(set(batch["keys"]) - set(item_keys))
    unexpected_keys = sorted(str(key) for key in set(item_keys) - set(batch["keys"]))
    duplicates = sorted(key for key, count in global_getter("collections").Counter(item_keys).items()
                        if count > 1)
    if duplicates or missing_keys or unexpected_keys:
        return "生成項目清單與鎖定鍵集不一致", {
            "missing_keys": missing_keys, "duplicate_keys": duplicates, "unexpected_keys": unexpected_keys}
    if final.get("state") not in ("done", "failed", "skipped", "cancelled", "waiting"):
        return "生成計畫終態未知", {"last_error": final.get("last_error")}
    pending = [row.get("key") for row in rows
               if global_getter("generation_failure_category")(row) in ("未執行/仍在運行", "狀態未知")]
    if pending:
        return "有未執行或狀態未知的生成項目", {"uncompleted_items": pending}
    unverified = {key: row for key, row in screen.items()
                  if row.get("category") in ("source_integrity_mismatch", "freeze_verify_mismatch", "cohort_unverified")
                  or row.get("state") in ("held", "queued", "running")}
    if unverified:
        return "派工/來源完整性尚未核實", {"screen_items_requiring_review": sorted(unverified)}
    observed_states = {"already_screened", "done", "skipped", "guarded", "screen_rejected",
                       "error", "cancelled", "interrupted", "legacy_resolved"}
    unaccounted = [row.get("key") for row in rows if row.get("status") == "done" and
                   (not row.get("code") or (screen.get(row.get("key")) or {}).get("state") not in observed_states)]
    if unaccounted:
        return "生成完成項目缺少篩查收據", {"screen_items_requiring_review": unaccounted}
    return None, {}


def approved_agent(gen, global_getter):
    settings = gen.get("settings") or {}
    roles = settings.get("agent_roles") or {}
    agents = settings.get("agents") or {}
    chosen = {roles.get(role) for role in ("sheet", "impl", "review")}
    if len(chosen) != 1:
        return None
    agent_id = chosen.pop()
    expected = global_getter("APPROVED_GENERATION_AGENTS").get(agent_id)
    profile = agents.get(agent_id) or {}
    if (expected is None or settings.get("provider") != expected[0]
            or (profile.get("provider"), profile.get("model"), profile.get("effort")) != expected
            or profile.get("available") is not True):
        return None
    return agent_id
