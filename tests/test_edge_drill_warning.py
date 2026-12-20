"""演練退役提示使用臨時帳本與模擬 EA 快照，直接呼叫本機網關入口。"""
import json

import pandas as pd
import pytest

from conftest import SPEC
from fx.bridge import protocol_v2 as P2
from fx.edge.gateway_host import EdgeGateway
from fx.edge.outbox import Outbox
from fx.live import drill
from fx.live.recorder import TargetRecorder
from fx.live.sim_broker import Clock, SimBroker, SimLink, SimOrderEA, SimTerminal
from test_edge_gateway import FakePackages, entry, write_rules


LOGIN, SERVER, MAGIC = 101, "Test-Demo", 12001
PIPE, SID = "drill-p5-a", "drill_p5_a:v1"
HOLD = "條目已退役，不新增風險"
WARNING = f"{SID}：{HOLD}"


@pytest.fixture
def station(tmp_path):
    clock = Clock()
    broker = SimBroker(clock, login=LOGIN, server=SERVER)
    ea = SimOrderEA(SimTerminal(broker), None, clock, guard="host")
    route = {**entry("drill-demo-a", MAGIC), "pipeline": PIPE, "strategy_id": SID, "max_lots": .01,
             "role": "retiring", "retired_done": True, "account_binding": {"server": SERVER, "logins": [LOGIN]}}
    packages = FakePackages({PIPE: route})
    routing_file = tmp_path / "routing.yaml"
    routing_file.write_text(json.dumps({"active_account": "test", "accounts": {"test": {"server": SERVER}},
                                        "symbol_map": {"EURUSD": "EURUSD"}, "probe": {"magics": [13001, 13002]}}))
    write_rules(tmp_path / "rules", SERVER)
    outbox = Outbox(tmp_path / "outbox", writer=True, now=clock)
    host = EdgeGateway(tmp_path / "edge", outbox, packages, routing_file=routing_file, rules_dir=tmp_path / "rules",
                       send_enabled=False, symbols={"EURUSD": SPEC}, now=clock)
    try:
        yield host, ea
    finally:
        host.close()
        outbox.close()


def send_book(host, ea):
    ea.clock.advance(1)
    ea.b.tick()
    status, body = host.handle("/bridge/v2/book", json.dumps(ea.book("periodic")).encode())
    assert (status, body) == (200, {"ok": True})


def ready(host, ea):
    for _ in range(3):
        send_book(host, ea)
    assert host.gateways[LOGIN].ready_note() is None
    return host.gateways[LOGIN]


def test_retired_flat_drill_becomes_quiet_only_after_verification(station):
    host, ea = station
    send_book(host, ea)
    assert host.warnings() == [WARNING]
    gw = ready(host, ea)
    assert host.warnings() == []
    strategy = gw.cfg.strategies[PIPE]
    assert gw._entry_check(strategy, {"action": "open"}, None) == HOLD
    assert host.account_summary(LOGIN)["strategies"][SID]["entry_hold"] == HOLD

    ea.clock.advance(gw.cfg.timing.stale_book_s + 1)
    assert host.warnings() == [WARNING]
    ready(host, ea)
    assert host.warnings() == []
    ea.t.connected = False
    send_book(host, ea)
    assert host.warnings() == [WARNING]


def test_ordinary_and_unfinished_entries_keep_their_warning(station):
    host, ea = station
    base = host.packages.entries[PIPE]
    host.packages.entries["ordinary"] = {**base, "pipeline": "ordinary", "strategy_id": "ordinary:v1", "magic": 12002}
    host.packages.entries["drill-p5-b"] = {**base, "pipeline": "drill-p5-b", "strategy_id": "drill_p5_b:v1",
                                          "magic": 12003, "retired_done": False}
    ready(host, ea)
    assert host.warnings() == [f"drill_p5_b:v1：{HOLD}", f"ordinary:v1：{HOLD}"]


@pytest.mark.parametrize("order_type", [0, 4])
def test_live_or_pending_broker_ticket_without_ledger_leg_keeps_warning(station, order_type):
    host, ea = station
    gw = ready(host, ea)
    assert host.warnings() == []
    price = ea.b.symbols["EURUSD"]["ask"] + (.01 if order_type == 4 else 0.)
    _, err = ea.b.order_send("EURUSD", order_type, .01, price, 0, 0., 0., "unmapped", MAGIC)
    assert err == 0
    send_book(host, ea)
    assert not gw.legs.get(SID)
    assert host.warnings() == [WARNING]


@pytest.mark.parametrize("state,deliveries", [("queued", 0), ("sent", 1), ("unknown", 1), ("lost", 1)])
def test_unconfirmed_command_with_flat_snapshot_keeps_warning(station, state, deliveries):
    host, ea = station
    gw = ready(host, ea)
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(gw.commands, "c", {"strategy": SID, "state": state, "deliveries": deliveries})
        assert host.warnings() == [WARNING]


def test_incomplete_or_contradictory_evidence_keeps_warning(station):
    host, ea = station
    gw = ready(host, ea)
    for mapping, key, value in (
        (gw.legs, SID, {"L1": {"ticket": 17}}),
        (gw.last_effect, SID, gw.book_at),
        (gw.frozen, SID, "票據未確認"),
        (gw.flatten, SID, {"reason": "收尾中"}),
        (gw.last_reconcile_result, "ok", False),
        (gw.last_reconcile_result, "boot", "previous"),
        (gw.book, "orders", [{"magic": 42}] * P2.MAX_ORDERS),
    ):
        with pytest.MonkeyPatch.context() as mp:
            mp.setitem(mapping, key, value)
            assert host.warnings() == [WARNING]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(gw, "last_reconcile", ea.clock() - gw.cfg.timing.reconcile_s - 1)
        assert host.warnings() == [WARNING]
    ea.b.manual_order("EURUSD", 0, .01, 42)
    send_book(host, ea)
    assert host.warnings() == []


def test_uncertain_accounts_and_other_warnings_stay_visible(station):
    host, ea = station
    base = host.packages.entries[PIPE]
    base["account_binding"]["logins"].append(102)
    ready(host, ea)
    assert host.warnings() == [WARNING]
    base["account_binding"]["logins"] = [102]
    ready(host, ea)
    assert host.warnings() == [f"{SID}：與策略綁定的伺服器或帳號不符，不新增風險"]
    base["account_binding"]["logins"] = [LOGIN]
    ea.t.broker.trade_mode = "real"
    gw = ready(host, ea)
    gw.rules_mode = None
    warnings = host.warnings()
    assert any("真倉未開啟" in msg for msg in warnings)
    assert any("券商規則" in msg for msg in warnings)
    host.error = "策略包狀態無法核對"
    assert WARNING in host.warnings()


def test_flat_snapshot_cannot_clear_activity_in_another_account(station):
    host, ea = station
    bound = ea.t.broker
    ea.t.broker = SimBroker(ea.clock, login=102, server=SERVER)
    send_book(host, ea)
    other = host.gateways[102]
    ea.t.broker = bound
    ready(host, ea)
    assert host.warnings() == []
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(other.commands, "c", {"strategy": SID, "state": "done", "deliveries": 1,
                                         "result": {"status": "done"}})
        assert host.warnings() == [WARNING]


def test_restart_requires_a_new_broker_snapshot(station, tmp_path):
    host, ea = station
    ready(host, ea)
    assert host.warnings() == []
    host.close()
    restored = EdgeGateway(host.root, host.outbox, host.packages, routing_file=tmp_path / "routing.yaml",
                           rules_dir=host.rules_dir, send_enabled=False, symbols=host.parts["symbol_specs"],
                           now=ea.clock)
    try:
        assert restored.warnings() == [WARNING]
        ready(restored, ea)
        assert restored.warnings() == []
        assert restored.account_summary(LOGIN)["strategies"][SID]["entry_hold"] == HOLD
    finally:
        restored.close()


def test_drill_with_fills_goes_quiet_only_after_broker_confirms_the_exit(station):
    host, ea = station
    host.send_enabled = True
    ea.link = SimLink(0, ea.clock)
    ea.link._raw = host.handle
    route = host.packages.entries[PIPE]
    route.update(role="active", retired_done=False)
    gw = ready(host, ea)
    bar = pd.Timestamp(ea.clock(), unit="s", tz="UTC").floor("min")
    until = bar + pd.Timedelta(hours=1)
    recorder = TargetRecorder(host.targets_dir)
    positions, pending = drill.script(ea.b.symbols["EURUSD"]["bid"])[0]["drill-demo-a"]
    recorder.append_book(drill.build_book(PIPE, 1, bar, until, positions, pending, strategy_id=SID))
    host.tick()
    ea.on_timer()
    assert gw.legs[SID] and ea.b.orders

    recorder.append_book(drill.build_book(PIPE, 2, bar + pd.Timedelta(minutes=1), until, [], [], strategy_id=SID))
    route.update(role="retiring", retired_done=True)
    host.tick()
    gw = ready(host, ea)
    assert host.warnings() == [WARNING]
    ea.on_timer()
    assert not gw.legs[SID] and not ea.b.orders
    assert host.warnings() == [WARNING]  # 平倉回執與快照同刻，下一份快照才覆蓋該動作。
    send_book(host, ea)
    assert host.warnings() == []
    assert [c["action"] for c in gw.commands.values()] == ["open", "close"]
