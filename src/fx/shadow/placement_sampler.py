"""Research heartbeat samples only cached worker probes and local metadata."""
from __future__ import annotations

import math
import os
import time

from ..bridge.collection import merged_symbols
from ..compute_pool import MIB, pool_settings, probe_total_bytes, station
from ..edge.server import code_sha
from ..edge.shadow_retirement import read_optional
from ..master.adapters import served_sources
from ..master.policy import apply_live_collection, load_policy, policy_sha256
from ..strategies.loader import CODE_RE
from ..stratgen.freeze import deps_sha256
from . import assignments, edge_apply as ea, enroll, handoff, placement, placement_store
from .runner import check_registrable, journal_root, journals, load_closures


def _candidate(info, cfg, symbols, master, closures, ps, engine):
    source, symbol = info.get("source"), info.get("symbol")
    served = served_sources(master) if master.get("serve_as_source") else set()
    is_master = bool(source in served and (master.get("serve") or {}).get(symbol))
    row = {**info, "engine": engine, "session": (symbols.get(symbol) or {}).get("session"),
           "closures": [[a.isoformat(), b.isoformat()] for a, b in closures.get((source, symbol), ())],
           "quote_kind": "master" if is_master else "source",
           "policy_sha256": policy_sha256(master, symbol=symbol) if is_master else None,
           "unit_mib": ps["cost_mib"]["shadow_pipeline"]}
    if is_master:
        row["served_sources"] = sorted(served)
    return row


def candidates(root, strategies, cfg, symbols, hosts):
    """The formal scanner remains the authority. Read only existing decisions, freeze identities and journals."""
    from ..strategies.loader import open_live_cot_store
    ps = pool_settings(cfg)
    auto = enroll.auto_settings(cfg)
    state = enroll.read_state(root)
    registry = ea.read_registry(root)
    assigned, assign_rev = assignments.snapshot(root)
    master = load_policy()
    if not os.environ.get("FX_MASTER_POLICY"):
        master = apply_live_collection(master, settings=cfg)
    if set(master.get("symbols") or ()) - set(symbols):
        symbols = merged_symbols(symbols)
    closures = load_closures((cfg.get("shadow") or {}).get("closures", []))
    engine = code_sha()
    pending = {}
    for file in (root / ".edge-operations").glob("*.json"):
        op = handoff.read(root, file.stem)
        if op:
            pending[file.stem] = op
    roles = {wid: [] for wid in hosts}
    rows = []
    existing_keys = set()
    for journal in journals(root):
        pipe, status = journal.info()
        name = journal.directory.name
        entry = registry.get(name) or {}
        phase, owner = entry.get("phase"), entry.get("host")
        official = owner if phase == "edge" else "Mac"
        compute = owner if phase in ("edge", "handover") else assigned.get(name, "Mac")
        comparison = owner if phase == "parallel" else None
        for host, role in ((compute, "edge" if phase == "edge" else "formal"), (comparison, "parallel")):
            if host in roles:
                roles[host].append({"pipeline": name, "role": role, "cost_mib": ps["cost_mib"]["shadow_pipeline"]})
        second = None
        if name in state["enrolled"]:
            second, _ = enroll.second_round_gate(pipe["strategy"], pipe["version"])
        item = {k: pipe.get(k) for k in ("strategy", "version", "source", "symbol", "timeframe", "warmup_days",
                                         *placement.SHA_KEYS)}
        item.update(pipeline=name, current=official, compute=compute, parallel=comparison, eligible=False,
                    second_round=second, external_required=bool(pipe.get("cot_binding")),
                    external_sha256=status.get("cot_composite_manifest_sha256") or pipe.get("cot_composite_manifest_sha256"),
                    ledger_mib=math.ceil(journal.path.stat().st_size/MIB), reasons=["保留現有正式推進位置"])
        rows.append(_candidate(item, cfg, symbols, master, closures, ps, engine))
        existing_keys.add((item["strategy"], item["version"], item["symbol"]))
    total = len(rows)
    for decision in (state.get("decisions") or {}).values():
        code, version, symbol = (decision.get(k) for k in ("strategy", "version", "symbol"))
        if (decision.get("status") != "pending" or (code, version, symbol) in existing_keys
                or not isinstance(code, str) or not CODE_RE.fullmatch(code) or type(version) is not int
                or not symbol or (strategies / code).is_symlink()):
            continue
        name = enroll.pipeline_id(code, version, symbol)
        item = {"pipeline": name, "strategy": code, "version": version, "symbol": symbol, "current": None,
                "eligible": False, "source": auto["sources"].get(symbol), "reasons": [], "second_round": False,
                "warmup_days": (cfg.get("backtest") or {}).get("warmup_days")}
        try:
            frozen, current, checked_symbol, tf = check_registrable(strategies / code, symbols, expected_version=version)
            item.update(timeframe=tf, code_sha256=frozen["code_sha256"], sheet_sha256=frozen["sheet_sha256"],
                        deps_sha256=deps_sha256()["combined"])
            result = enroll.evaluate(strategies / code, symbols, None)
            second, reason = enroll.second_round_gate(code, version)
            item["second_round"] = second
            if checked_symbol != symbol or not result or not result["ok"] or not second:
                item["reasons"].append(reason if not second else "目前凍結版本或篩選候選身分尚待核對")
            elif not auto["enabled"] or not item["source"]:
                item["reasons"].append("自動加入未開啟或未配置品種來源")
            else:
                item["eligible"] = True
            binding = current.get("cot_binding")
            if binding:
                item["external_required"] = True
                ext = (cfg.get("screen_v2") or {}).get("second_round_cot_extension_manifest_sha256")
                if ext:
                    item["external_sha256"] = open_live_cot_store(binding, extension_manifest_sha256=ext).composite_manifest_sha256
        except (ValueError, KeyError, OSError, AttributeError, RuntimeError):
            item.update(eligible=False, reasons=["凍結版本、程式、規則單或所需資料尚待核實"])
        rows.append(_candidate(item, cfg, symbols, master, closures, ps, engine))
    dangling = set(registry) - {j["pipeline"] for j in rows if j.get("current")}
    ops = {}
    for name, op in pending.items():
        if op["step"] not in handoff.TERMINAL:
            ops.setdefault(op["entry"]["host"], []).append(name)
    ctx = {"candidates": rows, "hosts": sorted(hosts), "pipelines": total, "cap": auto["max_pipelines"],
           "registry_revision": placement.revision(registry), "assignments_revision": assign_rev,
           "operations": [{"pipeline": k, "host": v["entry"]["host"], "phase": v["entry"]["phase"], "kind": v["kind"], "step": v["step"],
                           "started_at": v["started_at"], "id": v["id"], "receipt": v.get("receipt"),
                           "archive": v.get("archive")} for k, v in sorted(pending.items())]}
    return ctx, roles, ops, not dangling


def sample(row, cfg, ps, roles, operations, ownership_ok, research, edge_dir, now, pcfg):
    wid = row["id"]
    st = station(wid, row, ps)
    adm = row.get("admission") or {}
    p = row.get("placement") or {}
    checked = placement.epoch(row.get("last_checked"))
    pull = read_optional(edge_dir / wid / "pull_status.json") or {}
    cursor = read_optional(edge_dir / wid / ea.CURSOR_FILE) or {}
    alarms = read_optional(edge_dir / wid / ea.ALARM_FILE)
    alarm = bool(alarms) or (edge_dir / wid / "alarm.json").exists()
    pull_seq, last_seq, applied = pull.get("cursor_seq"), pull.get("remote_last_seq"), cursor.get("seq")
    last_contact = placement.epoch(pull.get("last_contact"))
    last_merge = placement.epoch(cursor.get("updated_at"))
    linked = (row.get("state") in ("ready", "paused", "incompatible") and placement.fresh(checked, now, pcfg)
              and pull.get("state") == "connected" and placement.fresh(last_contact, now, pcfg))
    expected = {r["pipeline"] for r in roles if r["role"] in ("edge", "parallel")}
    merged = (linked and type(pull_seq) is int and type(last_seq) is int and pull_seq >= last_seq
              and (not expected or (type(applied) is int and applied >= last_seq) or (
                  type(applied) is int and last_merge and 0 <= now-last_merge <= pcfg["merge_lag_s"]))
              and not cursor.get("pending_groups"))
    # Local ownership and actual running copies must agree. A disconnected or retiring station holds its role.
    reported = {w["id"] for w in p.get("pipelines", []) if w.get("state") != "disabled"}
    ownership_ok = ownership_ok and expected == reported
    merged = merged and all(w.get("state") in ("running", "disabled") for w in p.get("pipelines", []))
    quote_known = placement.fresh(placement.epoch(p.get("edge_at")), now, pcfg) and placement.fresh(checked, now, pcfg)
    health = (linked and merged and not alarm and ownership_ok and p.get("chain_ok") and
              p.get("publisher_ok") and p.get("disk_ok") and p.get("maintenance") is False)
    return {"at": int(now), "host": wid, "checked_at": checked, "last_contact": last_contact, "last_merge": last_merge,
            "enabled": row.get("enabled") is True, "accepting": (row.get("client") or {}).get("accepting") is True,
            "admitted": row.get("state") == "ready" and adm.get("ok") is True, "linked": bool(linked),
            "quote_known": bool(quote_known), "healthy": bool(health), "merged": bool(merged), "alarm": alarm,
            "ownership_ok": ownership_ok, "handoff": operations, "roles": roles, "placement": p,
            "deps_sha256": row.get("deps_sha256"), "total_mib": st["total_mib"] if probe_total_bytes(row) else None,
            "budget_mib": st["budget_mib"], "floor_mib": max(st["free_floor_mib"], adm.get("required_physical_bytes", 0)/MIB),
            "free_mib": st["live_free_mib"], "commit_mib": (adm["commit_available_bytes"]/MIB
                if type(adm.get("commit_available_bytes")) is int else None), "commit_floor_mib": adm.get("required_commit_bytes", 0)/MIB,
            "light": st["light"], "cap": enroll.auto_settings(cfg)["max_per_worker"].get(wid),
            "research_slots": st["screen_slots"], "research": research}


def observe(service, workers):
    now = time.time()
    if now < getattr(service, "_placement_due", 0):
        return
    from ..data.config import settings
    pcfg = placement.policy()
    service._placement_due = now + pcfg["sample_s"]
    if not workers:
        return
    cfg = settings()
    root = journal_root(cfg)
    ps = pool_settings(cfg)
    context, roles, ops, owned = candidates(root, service.app.strategies_dir, cfg, service.app.symbols,
                                             [w["id"] for w in workers])
    research = service.compute_pool.placement_reservations()
    edge_dir = ea.edge_data_dir(cfg)
    samples = [sample(w, cfg, ps, roles[w["id"]], ops.get(w["id"], []), owned, research.get(w["id"], []),
                      edge_dir, now, pcfg) for w in workers]
    placement_store.record(service.app.runs_dir, context, samples, now, pcfg)
