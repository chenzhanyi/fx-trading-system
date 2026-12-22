"""Signed restrictions. The broker, targets, announcements, transport and clocks are disposable."""
from __future__ import annotations

import argparse
import json

import pytest

from fx.edge import package as pk
from fx.live import package_cmd, risk_gate
from fx.live.gateway import JOURNAL_FILE
from test_edge_gateway import DEMO, DEMO_SRV, REAL, REAL_SRV, MAGIC_A, rig  # noqa: F401
from test_edge_package import entry, manifest
from test_edge_package_manager import Env as Station
from test_package_cmd import Env as DeskEnv, WS

PIPE = "drill-demo-a"
SID = "drill_demo_a:v1"
BOUND = {"server": DEMO_SRV, "logins": [DEMO]}
OTHER = {"server": REAL_SRV, "logins": [REAL]}
CAP = {"max_lots": .029, "max_risk_pct": .5}


@pytest.mark.parametrize("key,value", [
    ("account_binding", None), ("account_binding", {}), ("account_binding", {**BOUND, "server": " x"}),
    ("account_binding", {**BOUND, "logins": []}), ("account_binding", {**BOUND, "logins": [True]}),
    ("account_binding", {**BOUND, "logins": [DEMO, DEMO]}), ("account_binding", {**BOUND, "test": True}),
    ("entry_cap", None), ("entry_cap", {"max_lots": .02}), ("entry_cap", {**CAP, "max_lots": 0}),
    ("entry_cap", {**CAP, "max_risk_pct": float("nan")}), ("entry_cap", {**CAP, "max_risk_pct": True}),
    ("entry_cap", {**CAP, "max_risk_pct": 101}), ("entry_cap", {**CAP, "typo": 1}),
])
def test_strict_entry_extensions(key, value):
    with pytest.raises(pk.PackageError, match=key):
        pk.validate_manifest(manifest([entry(**{key: value})]))


def test_old_exact_key_reader_refuses_each_extension():
    for limits in ({"account_binding": BOUND}, {"entry_cap": CAP}):
        item = pk.validate_manifest(manifest([entry(**limits)]))["entries"][0]
        errors = []
        # Exact old validator and old mandatory keyset, before any optional-key handling.
        assert not pk._keys(item, frozenset(entry()), "entry", errors)
        assert next(iter(limits)) in errors[0]


def test_draft_preserves_limits_by_pipeline_and_rejects_unknown_pipeline(tmp_path):
    env = DeskEnv(tmp_path)
    env.pipe("p-a", "yt_a")
    rules = {"p-a": {"account_binding": BOUND, "entry_cap": CAP}}
    args = argparse.Namespace(package_action="draft", workstation=WS, pipeline=["p-a"], account=None,
                              mode="exec", entry_rules=json.dumps(rules))
    d = package_cmd.run(args, env.ctx)
    assert d["entries"][0]["account_binding"] == BOUND
    assert d["entries"][0]["entry_cap"] == CAP
    env.desk.approve(d["id"], push=False)
    assert env.desk.manifest(1)["entries"] == d["entries"]
    with pytest.raises(package_cmd.PackageCmdError):
        env.desk.draft(["p-a"], entry_rules={"wrong": rules["p-a"]})
    args.entry_rules = '{"p-a": {}, "p-a": {}}'
    with pytest.raises(package_cmd.PackageCmdError):
        package_cmd.run(args, env.ctx)
    desk = env.desk
    desk.expected_active = lambda: 1
    next_item = desk.draft(["p-a"])["entries"][0]
    assert next_item["account_binding"] == BOUND and next_item["entry_cap"] == CAP


def test_signed_binding_waits_for_its_own_effective_bar_and_survives_restart(tmp_path):
    s = Station(tmp_path)
    s.tick("10:05")
    old = s.entry("pa", 20270001, account_binding=BOUND, mode="exec", entry_cap=CAP)
    s.push(s.manifest(1, 0, [old]))
    s.run("10:05:30")
    assert s.pm.routing_entries() == {}
    s.run("10:06:02")
    s.push(s.manifest(2, 1, [{**old, "account_binding": OTHER}]))
    s.run("10:06:20")
    assert s.pm.routing_entries()["pa"]["account_binding"] == BOUND
    s.pm = s.manager()
    assert s.pm.routing_entries()["pa"]["account_binding"] == BOUND
    s.run("10:07:02")
    assert s.pm.routing_entries()["pa"]["account_binding"] == OTHER
    s.push(s.manifest(3, 2, [], retiring=[s.retiring("pa", 20270001, 3)]))
    s.run("10:07:30")
    s.run("10:08:02")
    retired = s.pm.routing_entries()["pa"]
    assert retired["role"] == "retiring" and retired["account_binding"] == OTHER
    s.push(s.manifest(4, 3, [old]))
    s.run("10:08:20")
    s.pm = s.manager()
    assert s.pm.routing_entries()["pa"]["account_binding"] == OTHER
    s.run("10:09:02")
    assert s.pm.routing_entries()["pa"]["account_binding"] == BOUND


def change(rig, **fields):
    rig.packages.entries[PIPE].update(fields)
    rig.host.tick()
    assert rig.wait_ready(DEMO)


@pytest.mark.parametrize("binding", [{"server": DEMO_SRV, "logins": [REAL]},
                                      {"server": REAL_SRV, "logins": [DEMO]}])
def test_mismatch_blocks_new_orders_and_survives_restart(rig, binding):
    change(rig, account_binding=binding)
    rig.emit(0)
    rig.run(12)
    rig.restart()
    rig.run(15)
    assert not rig.demo.sends and not rig.gw(DEMO).commands
    assert any("綁定" in msg for msg in rig.host.warnings())


def test_block_does_not_interfere_with_live_tighten_partial_exit_and_paper_transition(rig):
    change(rig, account_binding=BOUND)
    rig.emit(0)
    assert rig.settle(DEMO)
    ticket = rig.mine(rig.demo, MAGIC_A)[0]["ticket"]
    change(rig, account_binding=OTHER)
    for step in (1, 2, 3):
        rig.emit(step)
        rig.run(12)
    assert len(rig.demo.sends) == 1
    pos, = rig.mine(rig.demo, MAGIC_A)
    assert pos["lots"] == .01 and pos["sl"] == 1.077
    assert rig.gw(DEMO).owns_order(SID, ticket)
    change(rig, mode="paper")
    rig.restart()
    rig.emit(8)
    rig.run(18)
    assert not rig.mine(rig.demo, MAGIC_A)
    change(rig, mode="exec")
    rig.emit(0)
    rig.run(12)
    assert len(rig.demo.sends) == 1


def test_original_account_resumes_after_bound_strategy_sees_another_armed_account(rig):
    change(rig, account_binding=BOUND)
    rig.packages.armed.add(REAL)
    rig.emit(0)
    assert rig.settle(DEMO)
    ticket = rig.mine(rig.demo, MAGIC_A)[0]["ticket"]
    rig.switch(rig.real)
    rig.run(15)
    rig.restart()
    rig.run(15)
    assert not rig.real.sends and ticket in rig.demo.orders
    rig.emit(8)
    rig.switch(rig.demo)
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert not rig.demo.orders and not rig.real.orders


@pytest.mark.parametrize("mode", ["fixed", "risk"])
@pytest.mark.parametrize("cap,expected", [({"max_lots": .035, "max_risk_pct": 1.}, .03),
                                          ({"max_lots": .1, "max_risk_pct": .1}, .01),
                                          ({"max_lots": .009, "max_risk_pct": 1.}, None),
                                          ({"max_lots": .1, "max_risk_pct": .001}, None)])
def test_lot_and_equity_ceiling_take_the_lower_floor(rig, cap, expected, mode):
    change(rig, entry_cap=cap, sizing=mode, base_lots=.1)
    rig.emit(0)
    rig.run(10)
    orders = rig.mine(rig.demo, MAGIC_A)
    assert [row["lots"] for row in orders] == ([] if expected is None else [expected])
    if expected is not None:
        decisions = risk_gate.replay_decisions(rig.gw(DEMO).cfg.directory / JOURNAL_FILE)
        assert decisions["ok"] and decisions["decisions"] > 0


@pytest.mark.parametrize("limit,expected", [(.019, []), (.039, [.01, .01]), (.04, [.02, .02])])
def test_complete_tranche_entry_rounded_once_before_splitting(rig, limit, expected):
    change(rig, base_lots=.1, entry_cap={**CAP, "max_lots": limit})
    rig.emit(10)
    if expected:
        assert rig.settle(DEMO)
    else:
        rig.run(30)
    legs = rig.gw(DEMO).legs.get(SID, {})
    assert sorted(v["lots"] for lid, v in legs.items() if lid.startswith("L3:")) == expected
    if not expected:
        assert any("整筆不開" in note for note in rig.gw(DEMO).notes[SID])


@pytest.mark.parametrize("stage", ["binding", "cap", "retiring"])
def test_pending_queue_rechecked_on_delivery_before_the_next_tick(rig, stage):
    change(rig, account_binding=BOUND)
    rig.emit(0)
    rig.host.tick()
    old, = rig.gw(DEMO).commands.values()
    assert old["state"] == "queued"
    update = {"binding": {"account_binding": OTHER}, "cap": {"entry_cap": {**CAP, "max_lots": .005}},
              "retiring": {"role": "retiring"}}[stage]
    rig.packages.entries[PIPE].update(update)
    status, result = rig.ea._post("commands", {**rig.ea.envelope(), "max": 1})
    assert status == 200 and result["commands"] == []
    rig.run(15)
    assert not rig.demo.orders and rig.gw(DEMO).commands[old["cid"]]["state"] == "cancelled"


def test_pending_fills_before_withdrawal_position_is_still_managed(rig):
    change(rig, account_binding=BOUND)
    rig.emit(9)
    assert rig.settle(DEMO)
    pending, = rig.mine(rig.demo, MAGIC_A)
    price = pending["open_price"]
    rig.packages.entries[PIPE]["account_binding"] = OTHER
    rig.demo.set_price("EURUSD", price - .00005, price + .00005)
    assert rig.demo.orders[pending["ticket"]]["type"] == 0
    rig.run(16)
    rig.emit(11)
    rig.run(14)
    assert not rig.mine(rig.demo, MAGIC_A) and len(rig.demo.sends) == 1


def test_legacy_demo_matches_pre_change_actions_then_replays_without_reissuing(rig):
    # Captured with the exact unextended package on c3ee4ea0 using this same simulator.
    expected = [("open", "L1", .02, 1.075), ("open", "L2", .02, 1.075), ("modify", "L1", 0., 1.077),
                ("close", "L1", .01, 0.), ("close", "L2", .02, 0.), ("pending", "P1", .02, 1.078),
                ("pending", "P2", .02, 1.088), ("delete", "P1", 0., 0.), ("open", "S1", .01, 1.085),
                ("close", "L1", .01, 0.), ("close", "S1", .01, 0.), ("delete", "P2", 0., 0.)]
    assert rig.wait_ready(DEMO)
    for step in range(9):
        rig.emit(step)
        assert rig.settle(DEMO)
    ids = list(rig.gw(DEMO).commands)
    rig.restart()
    assert rig.wait_ready(DEMO)
    restored = rig.gw(DEMO)
    assert list(restored.commands) == ids
    assert [(c["action"], c["leg_id"], c["lots"], c["sl"]) for c in restored.commands.values()
            if c["state"] == "done"] == expected
    assert risk_gate.replay_decisions(restored.cfg.directory / JOURNAL_FILE)["ok"]


def test_draft_reviving_retired_pipeline_keeps_signed_restrictions(tmp_path):
    env = DeskEnv(tmp_path)
    env.pipe("p-a", "yt_a")
    env.pipe("p-b", "yt_b")
    desk = env.desk
    policy = {"account_binding": BOUND, "entry_cap": CAP}
    initial = desk.draft(["p-a", "p-b"], entry_rules={"p-a": policy})
    desk.approve(initial["id"])  # fake workstation only
    desk.approve(desk.draft(["p-b"])["id"])
    revived = desk.draft(["p-a", "p-b"])["entries"][0]
    assert all(revived[k] == v for k, v in policy.items())


def test_armed_poll_cannot_use_old_demo_snapshot_without_binding(rig):
    change(rig)
    rig.emit(0)
    rig.host.tick()
    gw = rig.gw(DEMO)
    queued, = gw.commands.values()
    assert queued["state"] == "queued"
    rig.packages.armed.add(DEMO)
    request = rig.ea.envelope()
    request["account"]["trade_mode"] = "real"
    assert gw.handle_obj("commands", {**request, "max": 1})["commands"] == []
    assert queued["state"] == "cancelled" and not rig.demo.sends


def test_issue_rechecks_an_earlier_plan_and_mismatch_cancels_broker_pending(rig):
    change(rig, account_binding=BOUND)
    rig.emit(9)
    assert rig.settle(DEMO)
    assert rig.mine(rig.demo, MAGIC_A)
    original, = [c for c in rig.gw(DEMO).commands.values() if c["action"] == "pending"]
    change(rig, account_binding=OTHER)
    gw = rig.gw(DEMO)
    assert gw._issue(gw.cfg.by_strategy()[SID], original, seq=123456) is None
    rig.run(20)
    assert not rig.mine(rig.demo, MAGIC_A)
    assert len(rig.demo.sends) == 1


def test_widen_cannot_bypass_cap_and_tighter_stop_is_exempt(rig):
    change(rig, account_binding=BOUND, entry_cap={"max_lots": .1, "max_risk_pct": 1.})
    rig.emit(0)
    assert rig.settle(DEMO)
    gw = rig.gw(DEMO)
    lid, = gw.legs[SID]
    held = gw.legs[SID][lid]
    modify = dict(leg_id=lid, action="modify", ticket=held["ticket"], sym=held["sym"],
                  sl=.1, price=0., lots=0., risk="widen")
    assert gw._entry_check(gw.cfg.by_strategy()[SID], modify, 5)
    assert not gw._entry_check(gw.cfg.by_strategy()[SID], {**modify, "risk": "tighten", "sl": 1.077}, 5)


def test_unreadable_package_holds_new_risk_but_does_not_hide_an_exit(rig, monkeypatch):
    from fx.edge.package_manager import ManagerError

    change(rig, account_binding=BOUND)
    rig.emit(0)
    assert rig.settle(DEMO)

    def broken():
        raise ManagerError("cannot load active package")

    monkeypatch.setattr(rig.packages, "routing_entries", broken)
    rig.emit(8)
    rig.run(15)
    assert rig.gw(DEMO).route_unavailable and not rig.mine(rig.demo, MAGIC_A)
    rig.emit(0)
    rig.run(15)
    assert len(rig.demo.sends) == 1


def test_other_account_pending_with_same_magic_is_not_ours(rig):
    change(rig, account_binding=BOUND)
    rig.packages.armed.add(REAL)
    price = rig.real.symbols["EURUSD"]["ask"] + .01
    foreign, err = rig.real.order_send("EURUSD", 4, .02, price, 0, price - .01, 0., "other", MAGIC_A)
    assert not err
    rig.switch(rig.real)
    rig.run(15)
    assert foreign in rig.real.orders
    rig.restart()
    rig.run(15)
    assert foreign in rig.real.orders and not rig.gw(REAL).commands


@pytest.mark.parametrize("mode", ["retired", "dropped", "missed", "revived"])
def test_away_account_retires_only_its_claimed_ticket_even_after_expiry(rig, mode):
    change(rig, account_binding=BOUND)
    rig.emit(0)
    assert rig.settle(DEMO)
    claimed, = rig.mine(rig.demo, MAGIC_A)
    rig.switch(rig.real)
    rig.run(8)
    rig.packages.entries[PIPE].update(role="retiring", retired_done=True)
    if mode != "missed":
        rig.host.tick()
    if mode in ("dropped", "missed"):
        del rig.packages.entries[PIPE]
    if mode == "missed":
        rig.packages.completed_exits = lambda: {PIPE: {"strategy_id": SID, "magic": MAGIC_A}}
    if mode == "revived":
        rig.packages.entries[PIPE].update(role="active", retired_done=False)
    rig.clock.advance(3 * 3600)  # Last target was valid for two hours.
    other = rig.demo.manual_order("EURUSD", 1, .01, MAGIC_A)
    rig.restart()
    rig.run(10)
    rig.switch(rig.demo)
    rig.run(20)
    assert claimed["ticket"] not in rig.demo.orders and other in rig.demo.orders
    assert not rig.real.orders and len(rig.demo.sends) == 1


def test_dropped_retirement_receipt_survives_station_restart_until_revival(tmp_path):
    s = Station(tmp_path)
    s.tick("10:05")
    item = s.entry("pa", 20270001, account_binding=BOUND, mode="exec")
    s.push(s.manifest(1, 0, [item]))
    s.run("10:05:30")
    s.run("10:06:02")
    s.push(s.manifest(2, 1, [], retiring=[s.retiring("pa", 20270001, 2)]))
    s.run("10:06:20")
    s.run("10:07:02")
    s.tick("10:26")
    s.run("10:26:05")
    assert s.pm.routing_entries()["pa"]["retired_done"]
    s.push(s.manifest(3, 2, []))
    s.run("10:26:10")
    s.run("10:27:02")
    s.pm = s.manager()
    assert not s.pm.routing_entries()
    assert s.pm.completed_exits() == {"pa": {"strategy_id": item["strategy_id"], "magic": item["magic"]}}
    s.push(s.manifest(4, 3, [item]))
    s.run("10:27:10")
    s.run("10:28:02")
    assert not s.pm.completed_exits()


def test_same_login_on_another_server_never_overwrites_account_identity(rig):
    change(rig, account_binding=BOUND)
    rig.emit(0)
    assert rig.settle(DEMO)
    held, = rig.mine(rig.demo, MAGIC_A)
    rig.real.login = DEMO
    rig.packages.armed.add(DEMO)
    rig.switch(rig.real)
    rig.run(10)
    assert rig.host.accounts[DEMO]["trade_mode"] == "demo"
    assert rig.host.accounts[DEMO]["server"] == DEMO_SRV
    assert not rig.real.sends and held["ticket"] in rig.demo.orders
    rig.switch(rig.demo)
    rig.emit(8)
    rig.run(20)
    assert not rig.mine(rig.demo, MAGIC_A)


def test_cold_fatal_package_recovers_only_claimed_position_from_account_journal(rig):
    change(rig, account_binding=BOUND)
    rig.emit(0)
    assert rig.settle(DEMO)
    rig.packages.fatal = "無法驗包"
    rig.packages.entries.clear()
    rig.restart()
    rig.emit(1)
    rig.run(15)
    assert rig.gw(DEMO).route_unavailable and len(rig.demo.sends) == 1
    rig.emit(8)
    rig.run(15)
    assert not rig.mine(rig.demo, MAGIC_A)


def test_current_broker_stop_and_all_unopened_tranches_count_against_cap(rig):
    change(rig, account_binding=BOUND, entry_cap={"max_lots": .07, "max_risk_pct": 1.})
    rig.emit(0)
    assert rig.settle(DEMO)
    gw = rig.gw(DEMO)
    strategy = gw.cfg.by_strategy()[SID]
    held = gw.legs[SID]["L1"]
    held["group"] = "batch"
    broker, = [o for o in gw.book["orders"] if o["ticket"] == held["ticket"]]
    first = next(c for c in gw.commands.values() if c["action"] == "open")
    planned = {**first, "group": "batch", "leg_id": "next", "group_lots": .02, "lots": .01,
               "group_split": {"next": .01, "last": .01}}
    assert not gw._entry_check(strategy, planned, 22)
    broker["sl"] = .1
    assert gw._entry_check(strategy, planned, 22)
    broker["sl"] = held["sl"]
    broker["lots"] = held["lots"] = .06
    assert gw._entry_check(strategy, planned, 22)


def test_signed_entry_cannot_borrow_permission_from_another_pipeline():
    previous = entry(account_binding=BOUND)
    old = manifest([previous])
    new = manifest([{**previous, "pipeline": "replacement", "magic": previous["magic"] + 1}])
    new["retiring"] = [{**{k: previous[k] for k in ("pipeline", "strategy_id", "magic")}, "since_version": 2}]
    with pytest.raises(pk.PackageError, match="管道"):
        pk.plan_transition(old, new)


def test_lower_cap_withdraws_existing_pending_order_before_fill(rig):
    change(rig, account_binding=BOUND, entry_cap=CAP)
    rig.emit(9)
    assert rig.settle(DEMO)
    pending, = rig.mine(rig.demo, MAGIC_A)
    assert pending["lots"] == .02
    change(rig, entry_cap={**CAP, "max_lots": .005})
    rig.run(12)
    assert not rig.mine(rig.demo, MAGIC_A) and len(rig.demo.sends) == 1


@pytest.mark.parametrize("damage", ["missing", "truncated", "different"])
def test_cold_account_identity_cannot_be_reassigned_by_another_server(rig, damage):
    change(rig, account_binding=BOUND)
    rig.emit(0)
    assert rig.settle(DEMO)
    original, = rig.mine(rig.demo, MAGIC_A)
    meta = rig.root / "gateway" / str(DEMO) / "account.json"
    if damage == "missing":
        meta.unlink()
    elif damage == "truncated":
        meta.write_bytes(b"{")
    else:
        meta.write_text(json.dumps({"login": DEMO, "server": REAL_SRV, "trade_mode": "real"}))
    rig.real.login = DEMO
    rig.packages.armed.add(DEMO)
    rig.switch(rig.real)
    rig.restart()
    rig.run(10)
    assert not rig.real.sends
    assert rig.host.accounts[DEMO]["server"] == DEMO_SRV
    assert all(e["data"]["account"] == {"login": DEMO, "server": DEMO_SRV}
               for e in rig.gw(DEMO).journal.events(kind="gateway_start"))
    assert not list(e for e in rig.gw(DEMO).journal.events(kind="book") if e["data"]["server"] != DEMO_SRV)
    rig.switch(rig.demo)
    rig.emit(8)
    rig.run(20)
    assert original["ticket"] not in rig.demo.orders


def test_retirement_after_rollback_uses_last_active_binding(tmp_path):
    s = Station(tmp_path)
    s.tick("10:05")
    item = s.entry("pa", 20270001, account_binding=BOUND, mode="exec")
    s.push(s.manifest(1, 0, [item]))
    s.run("10:05:30")
    s.run("10:06:02")
    s.push(s.manifest(2, 1, [{**item, "account_binding": OTHER, "mode": "paper"}]))
    s.run("10:06:20")
    s.run("10:07:02")
    s.push_ctl(pk.build_control(workstation="windows-office", from_version=2, to_version=1,
                                issued_at="2024-07-10T10:07:10+00:00"), "ctl-back")
    s.run("10:07:20")
    s.run("10:08:02")
    assert s.pm.routing_entries()["pa"]["account_binding"] == BOUND
    s.push(s.manifest(3, 1, [], retiring=[s.retiring("pa", 20270001, 3)]))
    s.run("10:08:20")
    s.run("10:09:02")
    routes = s.manager().routing_entries()
    assert routes["pa"]["role"] == "retiring"
    assert routes["pa"]["account_binding"] == BOUND
    assert routes["pa"]["mode"] == "exec"


def test_ambiguous_journal_is_quarantined_without_affecting_other_accounts(rig):
    assert rig.wait_ready(DEMO)
    gw = rig.gw(DEMO)
    gw.journal.append(rig.clock(), "gateway_start", None, None,
                      {"account": {"login": DEMO, "server": REAL_SRV}})
    rig.restart()
    assert DEMO not in rig.host.gateways
    assert any(str(DEMO) in m for m in rig.host.warnings())
    body = json.dumps({**rig.ea.envelope(), "max": 1}).encode()
    from fx.bridge import protocol_v2
    path = next(k for k, v in protocol_v2.PATHS.items() if v == "commands")
    assert rig.host.handle(path, body)[0] == 503
    rig.switch(rig.real)
    rig.run(8)
    assert rig.host.accounts[REAL]["server"] == REAL_SRV
    assert not rig.demo.sends and not rig.real.sends


def test_plain_strategy_mode_and_sizing_wait_for_effective_bar(tmp_path):
    s = Station(tmp_path)
    s.tick("10:05")
    base = s.entry("pa", 20270001, mode="paper", base_lots=0.01, max_lots=0.02, sizing="fixed")
    s.push(s.manifest(1, 0, [base]))
    s.run("10:05:30")
    assert s.pm.routing_entries() == {}
    s.run("10:06:02")
    assert s.pm.routing_entries()["pa"]["mode"] == "paper"

    upgraded = s.entry("pa", 20270001, mode="exec", base_lots=0.05, max_lots=0.1, sizing="risk")
    s.push(s.manifest(2, 1, [upgraded]))
    s.run("10:06:20")
    before = s.pm.routing_entries()["pa"]
    assert (before["mode"], before["base_lots"], before["max_lots"], before["sizing"]) == ("paper", 0.01, 0.02, "fixed")
    s.pm = s.manager()
    reloaded = s.pm.routing_entries()["pa"]
    assert (reloaded["mode"], reloaded["base_lots"], reloaded["max_lots"], reloaded["sizing"]) == ("paper", 0.01, 0.02, "fixed")
    s.run("10:07:02")
    after = s.pm.routing_entries()["pa"]
    assert (after["mode"], after["base_lots"], after["max_lots"], after["sizing"]) == ("exec", 0.05, 0.1, "risk")

    # 切回 paper 後退役，再以 exec 復活：到 effective_at 前不許提前變成 exec
    s.push(s.manifest(3, 2, [s.entry("pa", 20270001, mode="paper", base_lots=0.02, max_lots=0.03)]))
    s.run("10:07:20")
    s.run("10:08:02")
    s.push(s.manifest(4, 3, [], retiring=[s.retiring("pa", 20270001, 4)]))
    s.run("10:08:20")
    s.run("10:09:02")
    assert s.pm.routing_entries()["pa"]["role"] == "retiring"
    assert s.pm.routing_entries()["pa"]["mode"] == "paper"

    s.push(s.manifest(5, 4, [s.entry("pa", 20270001, mode="exec", base_lots=0.08, max_lots=0.12)]))
    s.run("10:09:20")
    s.pm = s.manager()
    reviving = s.pm.routing_entries()["pa"]
    assert reviving["role"] == "retiring" and reviving["mode"] == "paper" and reviving["base_lots"] == 0.02
    s.run("10:10:02")
    revived = s.pm.routing_entries()["pa"]
    assert revived["role"] == "active" and revived["mode"] == "exec" and revived["base_lots"] == 0.08


def test_same_number_server_conflict_rejects_receipts_and_masks_old_account_until_reconciled(rig, tmp_path):
    from fx.operations.manager_snapshot import gateway_alert_texts
    from fx.web.packages import gateway_view

    change(rig, account_binding=BOUND)
    rig.emit(0)
    assert rig.settle(DEMO)
    original = rig.gw(DEMO)
    cid = next(iter(original.commands))
    held, = rig.mine(rig.demo, MAGIC_A)
    rig.real.login = DEMO
    rig.packages.armed.add(DEMO)
    rig.switch(rig.real)
    rig.run(10)

    def request(kind, msg):
        return rig.host.handle("/bridge/v2/" + kind, json.dumps({**rig.ea.envelope(), **msg}).encode())

    assert request("commands", {"max": 1}) == (200, {"ok": True, "commands": []})
    receipt = dict(cid=cid, op="open", status="done", err=0, msg="", ticket=12345, rest_ticket=0,
                   price=1.1, lots=0.02, at=int(rig.clock()))
    assert request("results", {"results": [receipt]}) == (200, {"ok": True, "acked": []})
    assert original.commands[cid]["result"]["ticket"] == held["ticket"]
    assert not rig.real.orders and not rig.real.sends

    mirror = tmp_path / "mirror" / WS / "gateway"
    mirror.mkdir(parents=True)
    latest = mirror / "latest.json"
    for _ in range(2):
        raw = rig.host.account_summary(DEMO)
        latest.write_text(json.dumps(raw))
        status = gateway_view(raw)
        assert status["send_state"] == "account_conflict" and status["trade_mode"] is None
        assert status["equity"] is None and status["positions"] is None and status["armed"] is None
        assert any("券商伺服器" in line for line in gateway_alert_texts(mirror.parent.parent))
        rig.restart()
        rig.run(10)

    rig.switch(rig.demo)
    rig.run(15)
    raw = rig.host.account_summary(DEMO)
    latest.write_text(json.dumps(raw))
    assert gateway_view(raw)["send_state"] == "sending"
    assert not gateway_alert_texts(mirror.parent.parent)
    assert len(rig.demo.sends) == 1 and not rig.real.sends
