"""包內 exec／paper 路由切換。模擬 EA 經本機 HTTP 操作 SimBroker，帳本、寄件匣及目標全在 tmp_path。"""
import pandas as pd
import pytest

from fx.live import drill
from test_edge_gateway import DEMO, MAGIC_A, MAGIC_B, Rig


A = "drill-demo-a"
B = "drill-demo-b"
SID = drill.PIPELINES[A]


@pytest.fixture
def rig(tmp_path, request):
    r = Rig(tmp_path, modes=getattr(request, "param", ("exec", "exec")))
    try:
        assert r.wait_ready(DEMO)
        yield r
    finally:
        r.close()


def switch_mode(rig, mode):
    old = rig.gw(DEMO)
    rig.packages.entries[A]["mode"] = mode
    rig.host.tick()
    assert rig.gw(DEMO) is not old


def paper_legs(rig):
    return rig.gw(DEMO).paper.legs.get(SID, {})


def paper_entries(rig):
    return [e["data"]["leg_id"] for e in rig.gw(DEMO).journal.events(kind="paper_fill", strategy=SID)
            if e["data"]["op"] in ("open", "pending")]


def assert_remaining(rig, count):
    for summary in (rig.gw(DEMO).status(), rig.host.account_summary(DEMO)):
        strategy = summary["strategies"][SID]
        if count:
            assert strategy.get("transition") == f"切換中：還有 {count} 張實單"
            assert strategy["live_tickets"] == count
        else:
            assert "transition" not in strategy and "live_tickets" not in strategy


def poll_commands(rig):
    status, response = rig.ea._post("commands", {**rig.ea.envelope(), "max": 1})
    assert status == 200
    return response["commands"]


def fresh_books_without_polling(rig):
    # 指令有機會重送，網關也已就緒，然後才讓 EA 取指令。
    gw = rig.gw(DEMO)
    for _ in range(int(gw.cfg.timing.redeliver_s) + 1):
        rig.clock.advance(1)
        rig.demo.tick()
        assert rig.ea.send_book("periodic") == 200
        rig.host.tick()
    assert gw.ready_note() is None and not gw.send_gates()


def test_exec_position_keeps_protection_and_partial_exit_while_new_legs_go_to_paper(rig):
    rig.emit(0)
    assert rig.settle(DEMO)
    (position,) = rig.mine(rig.demo, MAGIC_A)
    ticket = position["ticket"]
    initial_stop = position["sl"]
    switch_mode(rig, "paper")
    assert rig.wait_ready(DEMO)
    assert_remaining(rig, 1)
    summary = rig.host.account_summary(DEMO)
    assert summary["foreign_tickets"] == 0
    assert [(p["ticket"], p["strategy"]) for p in summary["positions"]] == [(ticket, SID)]
    assert not rig.gw(DEMO).orphans and not paper_entries(rig)

    # 券商端原有止損被移除，同一份目標也要補回。
    assert rig.demo.order_modify(ticket, position["open_price"], 0.0, position["tp"]) == (True, 0)
    assert rig.ea.send_book("periodic") == 200
    assert rig.settle(DEMO)
    assert position["sl"] == initial_stop

    target, = rig.emit(2)  # L1 新止損止盈、L2 新進場
    rig.emit(7)            # 另一條 exec 策略開空
    assert rig.settle(DEMO)
    first = target["positions"][0]
    assert (position["sl"], position["tp"]) == (first["stop"], first["target"])
    assert set(paper_legs(rig)) == {"L2"}
    assert len(rig.mine(rig.demo, MAGIC_B)) == 1

    rig.emit(3)            # L1 減半，MT4 用新票承接餘額
    assert rig.settle(DEMO)
    (remainder,) = rig.mine(rig.demo, MAGIC_A)
    assert ticket not in rig.demo.orders
    assert remainder["lots"] == 0.01 and remainder["ticket"] != ticket
    rig.restart()
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert_remaining(rig, 1)
    assert rig.gw(DEMO).legs[SID]["L1"]["ticket"] == remainder["ticket"]

    rig.emit(5)            # L1 餘額照管、新掛單 P1、P2 只在紙上
    assert rig.settle(DEMO)
    assert {lid: leg["kind"] for lid, leg in paper_legs(rig).items()} == {"P1": "pending", "P2": "pending"}
    rig.emit(8)
    assert rig.settle(DEMO)
    rig.run(6)             # 等已實現盈虧及退場後的快照回到網關
    assert_remaining(rig, 0)
    assert not rig.demo.orders and not paper_legs(rig)
    assert [o["magic"] for o in rig.demo.sends] == [MAGIC_A, MAGIC_B]
    assert paper_entries(rig) == ["L2", "P1", "P2"]


def test_exec_pending_moves_to_paper_only_after_broker_cancellation(rig):
    rig.emit(9)
    assert rig.settle(DEMO)
    (pending,) = rig.mine(rig.demo, MAGIC_A)
    assert pending["type"] == 4
    switch_mode(rig, "paper")
    fresh_books_without_polling(rig)
    assert_remaining(rig, 1)
    assert pending["ticket"] in rig.demo.orders and not paper_entries(rig)

    assert rig.settle(DEMO)
    assert not rig.demo.orders
    assert paper_legs(rig)["P3"]["kind"] == "pending"
    paper_ticket = paper_legs(rig)["P3"]["ticket"]
    assert paper_ticket != pending["ticket"]
    rig.restart()
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert_remaining(rig, 0)
    assert paper_legs(rig)["P3"]["ticket"] == paper_ticket
    rig.demo.set_price("EURUSD", pending["open_price"])
    rig.run(7)
    assert paper_legs(rig)["P3"]["kind"] == "position"
    assert paper_entries(rig) == ["P3"] and len(rig.demo.sends) == 1


def test_pending_fills_before_cancellation_is_executed_and_keeps_real_protection(rig):
    rig.emit(9)
    assert rig.settle(DEMO)
    (pending,) = rig.mine(rig.demo, MAGIC_A)
    ticket, price = pending["ticket"], pending["open_price"]
    switch_mode(rig, "paper")
    fresh_books_without_polling(rig)
    (cancel,) = poll_commands(rig)
    assert (cancel["op"], cancel["ticket"]) == ("delete", ticket)

    rig.demo.set_price("EURUSD", price)
    assert pending["type"] == 0
    pending["open_price"] = round(price + 0.00015, 5)  # 模擬掛單滑點
    result = rig.ea.execute(cancel)
    assert result["status"] == "rejected"
    rig.ea.unacked.append(result)
    rig.ea.flush_results()
    assert rig.ea.send_book("action") == 200
    assert rig.settle(DEMO)
    assert_remaining(rig, 1)
    assert pending["sl"] == round(pending["open_price"] - 20 * drill.PIP, 5)
    assert pending["tp"] == round(pending["open_price"] + 40 * drill.PIP, 5)
    rig.demo.set_price("EURUSD", pending["tp"])
    rig.run(10)
    assert ticket not in rig.demo.orders
    assert_remaining(rig, 0)
    rig.emit(9)            # 目標仍帶同一個 P3，新序號不能複製剛退場的實單
    rig.restart()
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert not paper_entries(rig) and len(rig.demo.sends) == 1


@pytest.mark.parametrize("rig", [("paper", "paper")], indirect=True)
def test_promote_only_new_entries_and_allow_reuse_after_target_removes_old_ids(rig):
    rig.emit(5)            # 紙上持倉 L1，紙上掛單 P1、P2
    assert rig.settle(DEMO)
    assert set(paper_legs(rig)) == {"L1", "P1", "P2"}
    switch_mode(rig, "exec")
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    rig.emit(5)            # 同一批 leg，新序號
    rig.emit(7)            # 混合模式下，仍留紙上的另一策略照常開倉
    assert rig.settle(DEMO)
    rig.restart()
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert not rig.demo.sends
    assert rig.gw(DEMO).paper.legs[drill.PIPELINES[B]]["S1"]["kind"] == "position"

    rig.emit(1)            # L1 仍在、P1/P2 已離開目標、新 L2 可以開實單
    assert rig.settle(DEMO)
    assert set(rig.gw(DEMO).legs[SID]) == {"L2"}
    rig.emit(5)            # P1/P2 再出現，這回是新掛單
    assert rig.settle(DEMO)
    assert set(rig.gw(DEMO).legs[SID]) == {"P1", "P2"}
    assert sorted(o["type"] for o in rig.demo.orders.values()) == [3, 4]
    rig.emit(11)           # 舊 L1 也離開目標
    assert rig.settle(DEMO)
    assert not rig.demo.orders
    rig.emit(0)
    assert rig.settle(DEMO)
    assert set(rig.gw(DEMO).legs[SID]) == {"L1"}
    assert len(rig.demo.sends) == 4
    assert all(o["magic"] == MAGIC_A for o in rig.demo.sends)


def test_demotion_cancels_unfetched_open_before_first_delivery(rig):
    rig.emit(0)
    rig.host.tick()
    cmd, = rig.gw(DEMO).commands.values()
    assert cmd["state"] == "queued"
    switch_mode(rig, "paper")
    fresh_books_without_polling(rig)
    assert poll_commands(rig) == []
    assert rig.settle(DEMO)
    cmd = rig.gw(DEMO).commands[cmd["cid"]]
    assert cmd["state"] == "cancelled" and cmd["deliveries"] == 0
    assert not rig.demo.sends and paper_entries(rig) == ["L1"]


@pytest.mark.parametrize("executed", [True, False], ids=["filled", "undelivered"])
def test_demotion_waits_for_in_flight_open_without_redelivering_or_copying_it(rig, executed):
    rig.emit(0)
    rig.host.tick()
    (cmd,) = poll_commands(rig)
    assert cmd["op"] == "open"
    result = rig.ea.execute(cmd) if executed else None  # 回執未送出／EA 沒收到指令
    switch_mode(rig, "paper")
    fresh_books_without_polling(rig)
    assert poll_commands(rig) == []
    assert not paper_entries(rig)

    if executed:
        assert result["status"] == "done"
        rig.ea.unacked.append(result)
        rig.ea.flush_results()
        assert rig.ea.send_book("action") == 200
        assert rig.settle(DEMO)
        assert_remaining(rig, 1)
        assert rig.gw(DEMO).legs[SID]["L1"]["ticket"] == result["ticket"]
        rig.emit(8)
        assert rig.settle(DEMO)
        assert not rig.demo.orders and len(rig.demo.sends) == 1
        assert not paper_entries(rig)
    else:
        # 只有逾期後收到的券商快照才足以證明這次沒有成交。
        timing = rig.gw(DEMO).cfg.timing
        rig.run(int(timing.command_ttl_s + timing.unknown_grace_s + timing.book_s + 1))
        assert not rig.demo.sends and paper_entries(rig) == ["L1"]
        assert rig.gw(DEMO).commands[cmd["cid"]]["state"] == "lost"


@pytest.mark.parametrize("reply", [True, False], ids=["late-reply", "late-book"])
def test_late_fill_after_incomplete_snapshot_marked_order_lost_resumes_live_management(rig, reply):
    rig.emit(0)
    rig.host.tick()
    (cmd,) = poll_commands(rig)
    result = rig.ea.execute(cmd)
    assert result["status"] == "done"
    ticket = result["ticket"]
    switch_mode(rig, "paper")

    # 模擬過期後回來的第一份快照尚缺這筆成交，稍後才收到完整回執。
    gw = rig.gw(DEMO)
    cmd_state = gw.commands[cmd["cid"]]
    rig.clock.advance(cmd_state["deadline"] + gw.cfg.timing.unknown_grace_s + 1 - rig.clock())
    rig.host.tick()
    assert cmd_state["state"] == "unknown"
    incomplete = {**rig.ea.book("periodic"), "orders": [], "done": []}
    status, _ = rig.ea._post("book", incomplete)
    assert status == 200 and cmd_state["state"] == "lost"

    if reply:
        rig.ea.unacked.append(result)
        rig.ea.flush_results()
    assert rig.ea.send_book("action") == 200
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert_remaining(rig, 1)
    assert gw.legs[SID]["L1"]["ticket"] == ticket
    assert not paper_entries(rig)
    rig.restart()
    assert rig.wait_ready(DEMO)
    rig.emit(8)
    assert rig.settle(DEMO)
    assert not rig.demo.orders and len(rig.demo.sends) == 1


@pytest.mark.parametrize("dry", [False, True])
def test_close_all_respects_both_books_and_never_claims_foreign_ticket(rig, dry):
    rig.emit(0)
    assert rig.settle(DEMO)
    ticket = rig.gw(DEMO).legs[SID]["L1"]["ticket"]
    switch_mode(rig, "paper")
    foreign = rig.demo.manual_order("EURUSD", 1, 0.05, MAGIC_A)
    rig.emit(1)
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert set(paper_legs(rig)) == {"L2"}
    if dry:
        rig.send = False
        rig.restart()
        assert rig.wait_ready(DEMO)
    gw = rig.gw(DEMO)
    assert gw.close_all_preview()["live"] == {SID: [ticket]}
    assert rig.host.account_summary(DEMO)["foreign_tickets"] == 1
    assert [o["ticket"] for o in gw.orphans] == [foreign]
    assert {i["ref"] for i in gw._holding_items(None, gw._quotes())} == {f"#{ticket}"}
    assert foreign not in gw.stopless
    assert gw.close_all_request("123456", rig.clock() + 60, "模擬")[0]
    assert gw.close_all_confirm("123456")[0]
    gw.tick()
    assert not paper_legs(rig)
    assert (SID in gw.flatten) is not dry
    rig.run(15)
    assert SID not in gw.flatten
    assert (ticket in rig.demo.orders) is dry
    assert foreign in rig.demo.orders
    assert all(c["ticket"] != foreign for c in gw.commands.values())
    if dry:
        rig.send = True
        rig.restart()
        assert rig.wait_ready(DEMO)
        assert ticket in rig.demo.orders
    else:
        assert ticket in gw.risk.trades and foreign not in gw.risk.trades
        assert gw.risk_status()["system"]["realized"] == gw.risk.trades[ticket]["pnl"]


def test_cancel_old_pending_on_invalid_target_and_back_off_after_rejection(rig):
    rig.emit(9)
    assert rig.settle(DEMO)
    ticket = rig.gw(DEMO).legs[SID]["P3"]["ticket"]
    rig.demo.reject_tickets[ticket] = 132
    drill.emit_invalid(rig.root / "live_targets", A, now=pd.Timestamp(rig.clock(), unit="s", tz="UTC"))
    rig.host.tick()
    switch_mode(rig, "paper")
    rig.run(15)
    assert [c["state"] for c in rig.gw(DEMO).commands.values() if c["action"] == "delete"] == ["rejected"]
    assert not paper_legs(rig)
    rig.demo.reject_tickets.clear()
    rig.run(40)
    assert not rig.demo.orders and not paper_legs(rig)
    assert_remaining(rig, 0)


@pytest.mark.parametrize("rig", [("paper", "exec")], indirect=True)
def test_invalid_target_between_paper_exit_and_promotion_does_not_enable_old_entry(rig):
    rig.emit(0)
    assert rig.settle(DEMO)
    rig.demo.set_price("EURUSD", paper_legs(rig)["L1"]["tp"])
    rig.run(10)
    assert not paper_legs(rig)
    drill.emit_invalid(rig.root / "live_targets", A, now=pd.Timestamp(rig.clock(), unit="s", tz="UTC"))
    rig.host.tick()
    switch_mode(rig, "exec")
    rig.emit(0)
    assert rig.wait_ready(DEMO) and rig.settle(DEMO)
    assert not rig.demo.sends
    rig.emit(1)
    assert rig.settle(DEMO)
    assert set(rig.gw(DEMO).legs[SID]) == {"L2"}


@pytest.mark.parametrize("sent", [False, True])
def test_quick_roundtrip_does_not_resurrect_pre_switch_command(rig, sent):
    rig.emit(0)
    rig.host.tick()
    if sent:
        assert len(poll_commands(rig)) == 1
    switch_mode(rig, "paper")
    switch_mode(rig, "exec")
    fresh_books_without_polling(rig)
    assert not poll_commands(rig)
    rig.run(80)
    assert not rig.demo.sends


@pytest.mark.parametrize("beyond", [True, False])
def test_stop_rejection_still_escalates_during_switch(rig, beyond):
    rig.emit(0)
    assert rig.settle(DEMO)
    switch_mode(rig, "paper")
    assert rig.wait_ready(DEMO)
    bid = rig.demo.symbols["EURUSD"]["bid"]
    # 第 0 步的止損為 ref_price - 50 點。分別放在已越過和離現價太近的位置。
    drill.emit(rig.root / "live_targets", 0, ref_price=bid + (55 if beyond else 49.5) * drill.PIP,
               now=pd.Timestamp(rig.clock(), unit="s", tz="UTC"))
    rig.run(20)
    gw = rig.gw(DEMO)
    ev, = gw.journal.events(kind="stop_unplaceable", strategy=SID)
    assert ev["data"]["escalation"] == ("close" if beyond else "freeze")
    assert (SID in gw.frozen) is not beyond
    assert bool(rig.demo.orders) is not beyond


def test_missing_ticket_without_close_history_does_not_complete_switch(rig):
    rig.emit(0)
    assert rig.settle(DEMO)
    switch_mode(rig, "paper")
    assert rig.ea._post("book", {**rig.ea.book("periodic"), "orders": [], "closed": []})[0] == 200
    assert_remaining(rig, 1)
    assert SID in rig.gw(DEMO).frozen
    assert rig.wait_ready(DEMO)
    rig.emit(8)
    assert rig.settle(DEMO)
    assert not rig.demo.orders
    assert_remaining(rig, 0)
