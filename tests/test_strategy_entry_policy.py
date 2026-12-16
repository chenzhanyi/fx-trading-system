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
