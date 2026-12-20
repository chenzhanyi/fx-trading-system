"""下單網關 P3：真網關 ↔ 模擬下單 EA ↔ 模擬券商，離線端到端。

- 每種動作（開、加、改、部分平、全平、掛單、撤單、同品種反向）都走完一圈，帳本有全鏈路，對賬零差異；
- 故障注入（重報價、伺服器忙、丟回應、重複送達、延遲、慢回應、斷網、EA 重啟、網關重啟）⟹ 不重複下單、不漏單、收斂到目標；
- 安全閘門：總開關關、帳戶不在白名單、非模擬、探測結果非 hedging、無效／過期目標 ⟹ 不送或不加風險。
"""
import sqlite3

import pandas as pd
import pytest

from fx.live import drill
from fx.live.diff import plan as plan_diff, round_lots
from live_gateway_rig import LOGIN, Rig, write_rules

ALL_OPS = {"open", "pending", "modify", "close", "delete"}


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.close()


def _kinds(rig):
    return [(e["data"]["action"], e["data"]["leg_id"]) for e in rig.events("command")]


def _expect_after(step):
    """每一步之後模擬券商上應有的票據（magic, type, lots）。"""
    a, b = 20261001, 20261002
    return {
        0: [(a, 0, 0.02)], 1: [(a, 0, 0.02)] * 2, 2: [(a, 0, 0.02)] * 2, 3: [(a, 0, 0.01), (a, 0, 0.02)],
        4: [(a, 0, 0.01)], 5: [(a, 0, 0.01), (a, 3, 0.02), (a, 4, 0.02)], 6: [(a, 0, 0.01), (a, 3, 0.02)],
        7: [(a, 0, 0.01), (a, 3, 0.02), (b, 1, 0.01)], 8: [],
    }[step]


def _book(rig):
    return sorted((o["magic"], o["type"], o["lots"]) for o in rig.broker.orders.values())


def test_drill_round_trips_every_action_with_journal_and_zero_diff(rig):
    rig.run(3)
    for step in range(drill.N_STEPS):
        rig.emit(step)
        assert rig.settle(), f"第 {step} 步沒有收斂：{rig.gw.status()['strategies']}"
        assert _book(rig) == sorted(_expect_after(step)), step
        assert rig.gw.reconcile("test")["ok"], step
    cmds = rig.events("command")
    assert {e["data"]["action"] for e in cmds} == ALL_OPS
    assert any(e["data"]["action"] == "close" and e["data"]["lots"] == 0.01 for e in cmds)        # 部分平倉
    assert len(rig.broker.sends) == 5                                   # L1 L2 P1 P2 S1 各一次
    for e in cmds:                                                       # 每條指令：送達 → 回執 done
        assert rig.gw.commands[e["cid"]]["state"] == "done"
        assert list(rig.gw.journal.events(kind="deliver", cid=e["cid"]))
        assert list(rig.gw.journal.events(kind="result", cid=e["cid"]))
    assert any(e["data"]["ok"] for e in rig.events("reconcile"))
    assert not rig.gw.frozen
    # 部分平倉後 MT4 換票：帳本跟上新票據
    hist = {h["ticket"]: h for h in rig.broker.history}
    assert any(h["comment"].startswith("to #") for h in hist.values())
    # 同品種反向：b 的空單與 a 的多單同時存在過（步 7 的斷言已覆蓋）
    st = rig.gw.status()
    assert all(s["converged"] is not False for s in st["strategies"].values())


def test_gateway_restart_replays_journal_and_continues(rig):
    rig.run(3)
    for step in range(4):
        rig.emit(step)
        assert rig.settle()
    legs_before = {k: dict(v) for k, v in rig.gw.legs.items()}
    rig.restart_gateway()
    assert rig.gw.legs == legs_before                       # 重放帳本恢復歸屬
    assert rig.gw.reconciled_boot is None                   # 先對賬才接受目標
    for step in range(4, drill.N_STEPS):
        rig.emit(step)
        assert rig.settle()
    assert _book(rig) == [] and len(rig.broker.sends) == 5
    assert not rig.gw.frozen


# ── 故障矩陣 ─────────────────────────────────────────
def _inject(rig, fault):
    L, b = rig.link, rig.broker
    if fault == "requote_retried":
        b.faults["requote"] = 2
    elif fault == "busy_retried":
        b.faults["busy"] = 2
    elif fault == "drop_commands_response":
        L.drop_response["commands"] = 1
    elif fault == "drop_results_response":
        L.drop_response["results"] = 2
    elif fault == "duplicate_all":
        L.duplicate.update(commands=1, results=1, book=1)
    elif fault == "delay_commands":
        L.delay_request["commands"] = 3.0
    elif fault == "slow_commands_past_not_after":
        L.slow_response["commands"] = 40.0
    elif fault == "drop_book":
        L.drop_response["book"] = 3


FAULTS = ["requote_retried", "busy_retried", "drop_commands_response", "drop_results_response", "duplicate_all",
          "delay_commands", "slow_commands_past_not_after", "drop_book"]


@pytest.mark.parametrize("fault", FAULTS)
def test_fault_injection_no_duplicates_no_losses(rig, fault):
    rig.run(3)
    assert rig.wait_ready()                                  # 重啟後就緒（兩份新鮮快照）再注入，故障才落在首條指令上
    rig.emit(0)
    rig.run(1)
    _inject(rig, fault)
    assert rig.settle(200), fault
    assert _book(rig) == [(20261001, 0, 0.02)], fault
    assert len(rig.broker.sends) == 1, fault
    for step in range(1, drill.N_STEPS):
        rig.emit(step)
        if step == 3:
            _inject(rig, fault)                              # 部分平倉途中再來一次
        assert rig.settle(200), (fault, step)
        assert _book(rig) == sorted(_expect_after(step)), (fault, step)
    assert len(rig.broker.sends) == 5, fault
    assert rig.gw.reconcile("test")["ok"] and not rig.gw.frozen, fault
    # 故障確實發生過（防假綠）
    log = [x[1] for x in rig.link.log]
    states = [c["state"] for c in rig.gw.commands.values()]
    expect = {"drop_commands_response": "dropped" in log, "drop_results_response": "dropped" in log,
              "drop_book": "dropped" in log, "duplicate_all": "duplicate" in log,
              "slow_commands_past_not_after": "expired" in states,
              "requote_retried": rig.ea.executions >= 1 and rig.broker.faults["requote"] == 0,
              "busy_retried": rig.broker.faults["busy"] == 0, "delay_commands": True}
    assert expect[fault], (fault, log[-20:], states)


def test_partition_after_delivery_resolves_unknown_and_retries_once(rig):
    rig.run(3)
    assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
    rig.emit(0)
    rig.run(1)                                    # 網關讀到目標、排好指令
    rig.link.drop_response["commands"] = 1        # 指令已送達網關記為已送，但 EA 沒收到
    rig.run(1)
    rig.link.partition = True                     # 隨後斷網 60 秒：期限過去 ⟹ 不明
    rig.run(60)
    assert any(c["state"] == "unknown" for c in rig.gw.commands.values())
    assert rig.broker.sends == []
    rig.link.partition = False
    assert rig.settle()
    states = sorted(c["state"] for c in rig.gw.commands.values())
    assert states == ["done", "lost"]             # 確認未執行 ⟹ 新 cid 重試一次
    assert len(rig.broker.sends) == 1 and _book(rig) == [(20261001, 0, 0.02)]


def test_ea_crash_after_ordersend_resolved_from_done_file(rig):
    rig.run(3)
    assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
    rig.emit(0)
    rig.link.drop_response["results"] = 1
    rig.link.partition = True
    rig.run(1)
    rig.link.partition = False
    # 讓 EA 執行（取指令成功）但回執、快照都丟了，接著 EA 重啟（記憶體丟、檔案在）
    rig.link.drop_response.update(results=5, book=5)
    rig.ea.on_timer()
    assert len(rig.broker.sends) == 1
    rig.restart_ea()
    rig.link.drop_response.clear()
    assert rig.settle()
    assert len(rig.broker.sends) == 1 and _book(rig) == [(20261001, 0, 0.02)]
    assert any(e["data"].get("resolved_from_book") for e in rig.events("result")) or \
        all(c["state"] == "done" for c in rig.gw.commands.values())


@pytest.mark.parametrize("lose_files", [False, True])
def test_ea_restart_redelivery_never_double_opens(rig, lose_files):
    rig.run(3)
    assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
    rig.emit(0)
    rig.run(1)
    rig.link.drop_response.update(results=10, book=10)
    rig.ea.on_timer()                              # 執行了，網關沒收到任何回報
    assert len(rig.broker.sends) == 1
    rig.restart_ea(lose_files=lose_files)          # lose_files：連 MQL4/Files 都丟（只剩訂單註釋可查）
    rig.link.drop_response.clear()
    rig.run(6)                                     # 期限內網關重送同一 cid
    assert len(rig.broker.sends) == 1
    assert rig.settle()
    assert len(rig.broker.sends) == 1 and _book(rig) == [(20261001, 0, 0.02)]
    assert not rig.gw.frozen


def test_gateway_restart_with_command_in_flight(rig):
    rig.run(3)
    assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
    rig.emit(0)
    rig.run(1)
    rig.link.drop_response["results"] = 1
    rig.link.drop_response["book"] = 1
    rig.run(1)
    assert len(rig.broker.sends) == 1
    rig.restart_gateway()
    assert rig.settle()
    assert len(rig.broker.sends) == 1 and _book(rig) == [(20261001, 0, 0.02)]


def test_persistent_requote_is_rejected_not_retried_until_next_target(rig):
    rig.run(3)
    rig.broker.faults["requote"] = 100
    rig.emit(0)
    rig.run(20)
    cmds = list(rig.gw.commands.values())
    assert len(cmds) == 1 and cmds[0]["state"] == "rejected" and cmds[0]["result"]["err"] == 138
    assert any("138" in a["msg"] for a in rig.gw.alerts)
    rig.broker.faults["requote"] = 0
    rig.run(20)
    assert len(rig.gw.commands) == 1               # 同一版目標不再試
    rig.emit(0)                                    # 下一份目標（新 seq）
    assert rig.settle()
    assert _book(rig) == [(20261001, 0, 0.02)]


def test_modify_invalid_stops_preserves_error_and_original_stop(rig):
    rig.run(3)
    for step in (0, 1):
        rig.emit(step)
        assert rig.settle()
    stops = {ticket: o["sl"] for ticket, o in rig.broker.orders.items()}
    rig.broker.symbols["EURUSD"]["stop_level"] = 400  # 40 pips：原止損距離 50，收緊至 30 會被拒
    rig.emit(2)
    rig.run(20)
    rig.broker.symbols["EURUSD"]["stop_level"] = 10
    rig.run(20)  # 恢復後同一版目標也不重送
    assert _kinds(rig) == [("open", "L1"), ("open", "L2"), ("modify", "L1")]
    (cmd,) = [c for c in rig.gw.commands.values() if c["action"] == "modify"]
    assert cmd["state"] == "rejected" and cmd["result"]["err"] == 130
    assert cmd["sl"] > stops[cmd["ticket"]] > 0
    assert {ticket: o["sl"] for ticket, o in rig.broker.orders.items()} == stops
    assert len(list(rig.gw.journal.events(kind="deliver", cid=cmd["cid"]))) == 1
    (event,) = rig.gw.journal.events(kind="result", cid=cmd["cid"])
    assert event["data"]["result"] == cmd["result"]


def test_stop_level_violation_reported_verbatim(tmp_path):
    rig = Rig(tmp_path, stop_level=10000)
    try:
        rig.run(3)
        rig.emit(0)
        rig.run(10)
        (cmd,) = rig.gw.commands.values()
        assert cmd["state"] == "rejected" and cmd["result"]["err"] == 130
        assert rig.broker.orders == {}
    finally:
        rig.close()


# ── 安全 ───────────────────────────────────────────
@pytest.mark.parametrize("kw,reason", [
    ({"send": False}, "總開關"),
    ({"login": None}, "帳號未填"),
    ({"broker_login": 11111111}, "不在白名單"),
    ({"trade_mode": "real"}, "不是模擬帳戶"),
    ({"rules": "netting"}, "淨額"),
    ({"rules": None}, "探測"),
])
def test_safety_gates_send_nothing(tmp_path, kw, reason):
    rig = Rig(tmp_path, **kw)
    try:
        rig.run(3)
        rig.emit(0)
        rig.run(40)
        assert rig.broker.sends == []
        assert not rig.events("deliver")
        assert any(reason in r for r in rig.gw.gate_reasons), rig.gw.gate_reasons
        if kw.get("send") is False:
            plans = rig.events("plan")
            assert plans and plans[-1]["data"]["dry"] and plans[-1]["data"]["actions"][0]["action"] == "open"
    finally:
        rig.close()


def test_ea_guard_refuses_wrong_account_even_if_gateway_would_send(tmp_path):
    rig = Rig(tmp_path)
    try:
        rig.ea.inp_login = 99999999                 # EA 輸入的帳號與實際不符 ⟹ EA 不取指令
        rig.run(3)
        rig.emit(0)
        rig.run(30)
        assert rig.broker.sends == []
        assert "EA 自身帳戶守衛未通過" in rig.gw.gate_reasons
    finally:
        rig.close()


def test_invalid_target_holds_everything(rig):
    rig.run(3)
    rig.emit(0)
    assert rig.settle()
    drill.emit_invalid(rig.cfg.targets_dir, "drill-demo-a", now=rig.now())
    rig.run(30)
    assert _book(rig) == [(20261001, 0, 0.02)]                    # 無效 ≠ 全平
    assert "目標無效" in rig.gw.status()["strategies"]["drill_demo_a:v1"]["hold"]


def test_expired_target_takes_no_new_action(rig):
    rig.run(3)
    rig.emit(0, validity=pd.Timedelta(seconds=60))
    rig.link.partition = True
    rig.run(90)                                     # EA 不在線期間目標過期
    rig.link.partition = False
    rig.run(30)
    assert rig.broker.sends == []
    assert "已過期" in rig.gw.status()["strategies"]["drill_demo_a:v1"]["hold"]


def test_unexpected_ticket_with_our_magic_freezes_new_risk_but_allows_reduce(rig):
    rig.run(3)
    rig.emit(0)
    assert rig.settle()
    rig.broker.manual_order("EURUSD", 1, 0.01, 20261001)        # 有人用了我們的 magic
    rig.run(35)                                                  # 週期對賬
    assert "drill_demo_a:v1" in rig.gw.frozen
    rig.emit(1)                                                  # 加倉 = 新風險 ⟹ 不送
    rig.run(20)
    assert len(rig.broker.sends) == 1
    rig.emit(8)                                                  # 全平 = 減倉 ⟹ 放行（只動帳本裡的票）
    rig.run(30)
    magics = sorted((o["magic"], o["comment"]) for o in rig.broker.orders.values())
    assert magics == [(20261001, "manual")]                      # 不認識的票只報告、不動
    rig.gw.unfreeze("drill_demo_a:v1")
    assert "drill_demo_a:v1" not in rig.gw.frozen


def test_orphan_ticket_reported_not_touched(rig):
    rig.broker.manual_order("EURUSD", 0, 0.01, 0)
    rig.run(3)
    rig.emit(0)
    assert rig.settle()
    assert [o["magic"] for o in rig.gw.orphans] == [0]
    assert any("孤兒" in a["msg"] for a in rig.gw.alerts)
    assert len(rig.broker.orders) == 2 and not rig.gw.frozen


def test_broker_stop_loss_retires_leg_and_never_reopens(rig):
    rig.run(3)
    rig.emit(0)
    assert rig.settle()
    rig.broker.set_price("EURUSD", 1.0740)                       # 觸發 L1 止損
    rig.run(40)
    assert rig.broker.orders == {}
    assert "L1" in rig.gw.retired["drill_demo_a:v1"]
    assert len(rig.broker.sends) == 1                            # 目標仍列著 L1 也不重開
    assert rig.gw.last_reconcile_result["ok"]


def test_pending_fill_at_broker_becomes_position(rig):
    rig.run(3)
    for step in range(6):
        rig.emit(step)
        assert rig.settle()
    rig.broker.set_price("EURUSD", 1.0835)                       # 觸發 P1 買入停損
    rig.run(35)
    legs = rig.gw.legs["drill_demo_a:v1"]
    assert legs["P1"]["kind"] == "position"
    assert any(e["kind"] == "fill" for e in rig.gw.journal.events(kind="fill"))
    assert not rig.gw.frozen


def test_journal_is_append_only(rig):
    rig.run(3)
    db = sqlite3.connect(str(rig.cfg.directory / "journal.sqlite"))
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("UPDATE events SET kind='x'")
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("DELETE FROM events")
    db.close()


# ── 探測 ───────────────────────────────────────────
@pytest.mark.parametrize("hedging,fifo,mode", [(True, False, "hedging"), (False, True, "netting"),
                                               (True, True, "netting")])
def test_probe_detects_hedging_and_fifo_and_cleans_up(tmp_path, hedging, fifo, mode):
    rig = Rig(tmp_path, hedging=hedging, fifo=fifo, rules=None, probe=True)
    try:
        for _ in range(200):
            rig.run(1)
            if rig.gw.probe.finished:
                break
        p = rig.gw.probe
        assert p.finished and p.result_mode == mode, p.summary()
        assert rig.broker.orders == {} and p.result["cleanup_ok"]
        assert p.result["hedging_allowed"] is hedging
        assert p.result["fifo_enforced"] is fifo
        assert (rig.cfg.rules_dir / "FXCM-USDDemo02.json").exists()
        assert all(s["lots"] == 0.01 for s in rig.broker.sends)
    finally:
        rig.close()


def test_probe_result_selects_gateway_mode(tmp_path):
    write_rules(tmp_path / "rules", "netting")
    rig = Rig(tmp_path, rules=None)
    try:
        rig.run(3)
        rig.emit(0)
        rig.run(20)
        assert rig.broker.sends == [] and any("淨額" in r for r in rig.gw.gate_reasons)
    finally:
        rig.close()


# ── 差異函數 ─────────────────────────────────────────
SI = {"EURUSD": {"digits": 5, "point": 0.00001, "lot_step": 0.01, "lot_min": 0.01}}


def _target(positions=(), pending=()):
    return {"positions": list(positions), "pending": list(pending)}


def test_diff_partial_below_min_lot_is_skipped_and_logged():
    leg = drill._pos("L1", "long", 1.075, 1.09, frac=0.5)
    cur = {"L1": {"ticket": 1, "kind": "position", "sym": "EURUSD", "side": "long", "lots": 0.01, "price": 1.08,
                  "sl": 1.075, "tp": 1.09}}
    actions, notes = plan_diff(_target([leg]), cur, set(), SI, {"EURUSD": "EURUSD"}, 0.01, False)
    assert actions == [] and any("部分平倉跳過" in n for n in notes)


def test_diff_sl_widen_is_flagged_and_blocked_when_frozen():
    leg = drill._pos("L1", "long", 1.070, 1.09)
    cur = {"L1": {"ticket": 1, "kind": "position", "sym": "EURUSD", "side": "long", "lots": 0.01, "price": 1.08,
                  "sl": 1.075, "tp": 1.09}}
    actions, notes = plan_diff(_target([leg]), cur, set(), SI, {"EURUSD": "EURUSD"}, 0.01, False)
    assert actions[0]["risk"] == "widen" and any("放寬" in n for n in notes)
    actions, notes = plan_diff(_target([leg]), cur, set(), SI, {"EURUSD": "EURUSD"}, 0.01, True)
    assert actions == []
    tighter = drill._pos("L1", "long", 1.078, 1.09)
    actions, _ = plan_diff(_target([tighter]), cur, set(), SI, {"EURUSD": "EURUSD"}, 0.01, True)
    assert actions[0]["risk"] == "tighten"


def test_diff_reduce_first_and_same_target_is_zero_diff():
    cur = {"X": {"ticket": 9, "kind": "pending", "sym": "EURUSD", "side": "long", "lots": 0.01, "price": 1.09,
                 "sl": 1.08, "tp": 0.0}}
    actions, _ = plan_diff(_target([drill._pos("L1", "long", 1.075, None)]), cur, set(), SI, {"EURUSD": "EURUSD"},
                           0.01, False)
    assert [a["action"] for a in actions] == ["delete", "open"]
    assert round_lots(0.0299999, 0.01) == 0.02 and round_lots(0.03, 0.01) == 0.03
