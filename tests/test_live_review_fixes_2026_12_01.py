"""代碼審查 2026-12-01（一、要先修 1、3–9 與幾條輕項）：下單網關的修正，每條一個「修之前會紅」的測試。

測試台同 P3/P4（真網關 HTTP + 模擬下單 EA + 模擬券商，假時鐘），全部在臨時目錄。
"""
import json

import pytest

import test_live_risk_gate as rg
from fx.bridge import protocol_v2 as P2
from fx.live import diff, drill
from fx.live.cli import confirm_close_all, write_control
from fx.live.gateway import cid_for
from fx.live.journal import Journal
from fx.live.sim_broker import ERR_INVALID_STOPS, Clock, SimBroker, SimLink, SimOrderEA, SimTerminal
from fx.live.target_book import TargetBookError, intent_sha256, validate
from test_live_paper_compare import P, PSID, paper_rig

A, B = rg.A, rg.B
SA, SB = "drill_demo_a:v1", "drill_demo_b:v1"
PIP = rg.PIP
ERR_MARKET_CLOSED = 132


@pytest.fixture
def tmp(tmp_path):
    return tmp_path


def kinds(rig, kind):
    return [e["data"] for e in rig.events(kind)]


def cmds(rig, sid, leg=None, action=None):
    return [c for c in rig.gw.commands.values() if c["strategy"] == sid and (leg is None or c["leg_id"] == leg)
            and (action is None or c["action"] == action)]


def open_three(rig):
    rig.run(3)
    assert rig.wait_ready()
    rg.put(rig, A, [rg.L("L1", 50), rg.L("L2", 50), rg.L("L3", 50)])
    assert rig.settle()
    return sorted(o["ticket"] for o in rig.mine(A))


# ── 1. 被拒的第一個動作不再卡住後面的動作 ───────────────────────────
def test_close_all_skips_rejected_ticket_closes_the_rest_and_retries_it_with_backoff(tmp):
    rig = rg.make_rig(tmp)
    try:
        tickets = open_three(rig)
        rig.broker.reject_tickets[tickets[0]] = ERR_MARKET_CLOSED       # 第一張被券商拒（休市）
        ok, _ = rig.gw.close_all_request("123456", rig.clock() + 60, "測試", by="test")
        assert ok and rig.gw.close_all_confirm("123456", by="test")[0]
        rig.run(25)
        assert [o["ticket"] for o in rig.mine(A)] == [tickets[0]]       # 修之前：120 秒後仍剩 3 張
        assert any("後用新指令再試" in n for n in rig.gw.notes[SA])
        rig.broker.reject_tickets.clear()                                 # 恢復開市：退避時間到了用新 cid 再試
        rig.run(60)
        assert rig.mine(A) == [] and SA not in rig.gw.flatten
        closes = cmds(rig, SA, action="close")
        first = [c for c in closes if c["ticket"] == tickets[0]]
        assert [c["state"] for c in first] == ["rejected", "done"] and first[1]["seq"].endswith("-r1")
    finally:
        rig.close()


def test_normal_diff_rejected_first_reduce_does_not_block_the_next_reduce(tmp):
    rig = rg.make_rig(tmp)
    try:
        tickets = open_three(rig)
        rig.broker.reject_tickets[tickets[0]] = ERR_MARKET_CLOSED
        rg.put(rig, A, [rg.L("L3", 50)])                                  # L1、L2 全平；L1 被拒
        rig.run(30)
        left = sorted(o["ticket"] for o in rig.mine(A))
        assert left == [tickets[0], tickets[2]]                           # 修之前：L2 等下一版目標才平
        assert any("已被券商拒絕" in n for n in rig.gw.notes[SA])
    finally:
        rig.close()


def test_symbol_not_tradeable_sends_nothing_and_says_why(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rig.broker.symbols["EURUSD"]["trade_allowed"] = False
        rig.run(6)                                                        # 讓網關先看到這份快照
        rg.put(rig, A, [rg.L("L1", 50)])
        rig.run(20)
        assert not cmds(rig, SA) and rig.broker.sends == []               # 修之前：照送（真券商必拒）
        assert any("不允許交易" in n for n in rig.gw.notes[SA])
    finally:
        rig.close()


# ── 3. 止損改成 0 永遠不是收緊 ────────────────────────────────────
def test_stop_to_zero_is_widen_for_both_sides_and_target_book_rejects_zero_stop():
    assert diff._sl_class("short", 1.09, 0.0, 1e-5) == "widen"           # 修之前：空單判「收緊」
    assert diff._sl_class("long", 1.07, 0.0, 1e-5) == "widen"
    assert diff._sl_class("long", 0.0, 1.07, 1e-5) == "tighten"
    si = {"EURUSD": {"sym": "EURUSD", "digits": 5, "point": 1e-5, "bid": 1.08, "ask": 1.0801, "lot_step": 0.01,
                     "lot_min": 0.01, "lot_max": 50.0}}
    leg = drill._pos("S1", "short", 1.09, None)
    leg["stop"] = 0.0
    cur = {"S1": {"ticket": 7, "kind": "position", "sym": "EURUSD", "side": "short", "otype": 1, "lots": 0.01,
                  "price": 1.08, "sl": 1.09, "tp": 0.0}}
    acts, notes = diff.plan({"positions": [leg], "pending": []}, cur, set(), si, {"EURUSD": "EURUSD"}, 0.01, True)
    assert acts == [] and any("凍結" in n for n in notes)               # 凍結時不撤空單止損
    with pytest.raises(TargetBookError, match="stop"):
        validate(rg_book_with_stop(0.0))


def rg_book_with_stop(stop):
    from fx.live.drill import build_book
    import pandas as pd
    now = pd.Timestamp("2026-12-01T10:00Z")
    pos = drill._pos("L1", "long", 1.07, None)
    pos["stop"] = stop
    book = build_book("drill-demo-a", 1, now, now + pd.Timedelta(hours=1), [pos], [], recorded_at=now)
    book["intent_sha256"] = intent_sha256(book)
    return book


# ── 4. 排隊中的新增風險指令：交給 EA 前重查 ───────────────────────────
def test_queued_open_is_cancelled_not_delivered_after_manual_halt(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        rig.gw.tick()                                                     # 規劃並排隊（EA 還沒取）
        queued = cmds(rig, SA, "L1", "open")
        assert [c["state"] for c in queued] == ["queued"]
        rig.gw.halt("排隊期間全停", by="test")
        rig.run(10)
        assert rig.broker.sends == []                                     # 修之前：全停後照樣送出開倉
        assert rig.gw.commands[queued[0]["cid"]]["state"] == "cancelled"
        assert kinds(rig, "cancel")[0]["reason"].startswith("人工全停")
        ok, _ = rig.gw.resume("測試：恢復", None)
        assert ok and rig.settle()
        assert len(rig.mine(A)) == 1 and SA not in rig.gw.frozen            # 取消不算一次嘗試，不凍結
    finally:
        rig.close()


# ── 5. 分批同組：每段重查、手數照放行時記下的 ─────────────────────────
def tranche_legs():
    t1 = drill._pos("T:x0", "long", 1.0750, 1.0850, tranche={"group": "T", "fraction": 0.5, "index": 0})
    t2 = drill._pos("T:r", "long", 1.0750, None, tranche={"group": "T", "fraction": 0.5, "index": None})
    return [t1, t2]


def run_until_first_tranche(rig):
    for _ in range(30):
        rig.run(1)
        if "T:x0" in rig.gw.legs.get(SA, {}):
            break
    assert "T:x0" in rig.gw.legs[SA] and "T:r" not in rig.gw.legs[SA]


def test_later_tranche_blocked_when_daily_lock_trips_after_first(tmp):
    rig = rg.make_rig(tmp, a_lots=0.02)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, tranche_legs())
        run_until_first_tranche(rig)
        rig.gw._emit("risk_daily_lock", None, None, {"day": rig.gw.risk.day, "system": -1.0, "day_system": 0.0,
                                                     "day_equity": 10000.0, "equity": 9999.0, "loss_pct": 3.0})
        rig.run(20)
        assert "T:r" not in rig.gw.legs[SA] and len(rig.mine(A)) == 1   # 修之前：第二段照開
        assert any("當日虧損鎖" in n and "其餘各段不再開" in n for n in rig.gw.notes[SA])
    finally:
        rig.close()


def test_later_tranche_uses_approved_split_not_recomputed_lots(tmp):
    rig = rg.make_rig(tmp, a_sizing="risk")
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, tranche_legs())
        run_until_first_tranche(rig)
        first = rig.gw.legs[SA]["T:x0"]["lots"]
        rig.broker.balance *= 2                                           # 淨值翻倍：重算的手數會翻倍
        assert rig.settle()
        assert rig.gw.legs[SA]["T:r"]["lots"] == first                    # 修之前：第二段按新淨值重算
        dec = [d for d in rg.decisions(rig, SA, accepted=True) if d.get("group_split")]
        assert dec and dec[0]["group_split"] == {"T:x0": first, "T:r": first}
    finally:
        rig.close()


# ── 6. 策略層恢復只重設真的觸發了的熔斷 ─────────────────────────────
def test_strategy_resume_resets_only_the_tripped_breaker(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        gw = rig.gw
        gw._emit("strategy_peak", SA, None, {"peak": 100.0, "equity": 10000.0, "previous": None})
        gw._emit("breaker_trip", SA, None, {"rule": "consecutive", "losses": 6, "last": None})
        ok, msg = gw.resume("只解連虧", SA)
        assert ok and "峰值不動" in msg
        assert gw.risk.strat_peak[SA]["peak"] == 100.0                     # 修之前：峰值被重設為當下權益（0）
        gw.risk.streak_since[SA] = [5, 5]
        gw._emit("breaker_trip", SA, None, {"rule": "drawdown", "equity_curve": 0.0, "peak": 100.0,
                                            "peak_equity": 10000.0, "limit_pct": 1.0, "drawdown_pct": 1.0})
        ok, msg = gw.resume("只解回撤", SA)
        assert ok and "連虧計數不動" in msg and gw.risk.breaker_reason(SA) is None
        assert gw.risk.streak_since[SA] == [5, 5]                          # 修之前：連虧計數起點也被改
        assert gw.risk.strat_peak[SA]["peak"] == 0.0
        ev = kinds(rig, "risk_resume")
        assert ev[0]["cleared"] == ["consecutive"] and "peak" not in ev[0] and "since" in ev[0]
        assert ev[1]["cleared"] == ["drawdown"] and "since" not in ev[1] and ev[1]["previous_peak"]["peak"] == 100.0
    finally:
        rig.close()


# ── 7. 帳戶身份不符的快照不對賬、不更新風控、停送 ─────────────────────
def test_book_from_other_account_does_not_reconcile_or_touch_risk(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        legs = json.dumps(rig.gw.legs, sort_keys=True)
        equity = rig.gw.risk.last_equity
        saved = dict(rig.broker.orders)
        rig.broker.login, rig.broker.orders, rig.broker.balance = 11111111, {}, 50.0     # MT4 換登到別的帳戶
        rig.run(40)
        assert not rig.gw.frozen and json.dumps(rig.gw.legs, sort_keys=True) == legs      # 修之前：退役 leg、凍結
        assert rig.gw.risk.last_equity == equity
        assert any("帳戶身份不符" in g for g in rig.gw.send_gates())
        assert kinds(rig, "book_rejected")
        rig.broker.login, rig.broker.orders, rig.broker.balance = rg_login(), saved, 10000.0
        rig.run(15)
        assert rig.gw.identity_block is None and rig.gw.reconcile("test")["ok"]
    finally:
        rig.close()


def rg_login():
    from live_gateway_rig import LOGIN
    return LOGIN


# ── 8. 合約大小核對；券商實際盈虧 ────────────────────────────────
def test_old_ea_without_contract_size_blocks_live_new_risk_but_not_paper(tmp):
    rig = paper_rig(tmp)
    try:
        rig.ea.legacy = True
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        rg.put(rig, P, [rg.L("F1", 50)], engine="fx_next", risk_pct=1.0)
        rig.run(20)
        assert rig.broker.sends == [] and not cmds(rig, SA)                # 修之前：照開
        assert any("合約大小" in n for n in rig.gw.notes[SA])
        assert "F1" in rig.gw.paper.legs[PSID]                             # 紙上照常
        assert any("合約大小" in n for e in rig.events("plan") if e["strategy"] == PSID for n in e["data"]["notes"])
        assert kinds(rig, "contract_check")[0]["issues"]
        rig.ea.legacy = False                                              # 換上 2.01 版 EA
        assert rig.settle()
        assert len(rig.mine(A)) == 1
    finally:
        rig.close()


def test_contract_size_mismatch_blocks_live_new_risk(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.broker.contract["EURUSD"] = 10000.0
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        rig.run(20)
        assert rig.broker.sends == []
        assert "不符" in rig.gw.contract_issues["EURUSD"]
    finally:
        rig.close()


def test_realized_pnl_uses_broker_profit_swap_commission_when_present(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.broker.swap, rig.broker.commission_per_lot = -1.25, 3.5
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        rg.put(rig, A, [])
        assert rig.settle()
        h = rig.broker.history[-1]
        rec = kinds(rig, "trade_closed")[-1]
        assert rec["pnl"] == pytest.approx(h["profit"] - 1.25 - 0.07)       # 修之前：只有價差估算
        assert rec["pnl_source"] == "broker" and rec["pnl_price"] == pytest.approx(h["profit"])
    finally:
        rig.close()


def test_old_ea_closed_records_fall_back_to_price_math_and_validate():
    clock = Clock()
    broker = SimBroker(clock)
    ea = SimOrderEA(SimTerminal(broker), SimLink(1, clock), clock)
    ea.legacy = True
    t, _ = broker.order_send("EURUSD", 0, 0.01, broker.symbols["EURUSD"]["ask"], 3, 1.07, 1.09, "x", 5)
    broker.order_close(t, 0.01, broker.symbols["EURUSD"]["bid"], 3)
    book = ea.book("periodic")
    P2.validate("book", book)
    assert "profit" not in book["closed"][0] and "lot_size" not in book["symbols"][0]
    ea.legacy = False
    book = ea.book("periodic")
    P2.validate("book", book)
    assert book["symbols"][0]["lot_size"] == 100000.0 and "commission" in book["closed"][0]
    from fx.live.risk_gate import broker_pnl
    assert broker_pnl({"profit": 1.0}) is None and broker_pnl({"profit": 1.0, "swap": -0.5, "commission": -0.2}) == 0.3
    bad = json.loads(json.dumps(book))
    bad["symbols"][0]["lot_size"] = -1.0
    with pytest.raises(P2.ProtocolError):
        P2.validate("book", bad)


# ── 9. 補不上止損：越過 ⟹ 平倉；沒越過 ⟹ 凍結告警 ─────────────────────
def test_unplaceable_stop_beyond_price_closes_position(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        bid = rig.broker.symbols["EURUSD"]["bid"]
        rg.put(rig, A, [rg.L("L1", stop=bid + 5 * PIP)])                  # 目標止損已在現價之上（多單）：券商拒 130
        rig.run(20)
        ev = kinds(rig, "stop_unplaceable")
        assert ev and ev[0]["escalation"] == "close" and ev[0]["err"] == ERR_INVALID_STOPS
        assert rig.mine(A) == []                                          # 修之前：沒有止損的持倉一直留著
    finally:
        rig.close()


def test_unplaceable_stop_not_beyond_freezes_strategy(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        bid = rig.broker.symbols["EURUSD"]["bid"]
        rg.put(rig, A, [rg.L("L1", stop=round(bid - 0.5 * PIP, 5))])     # 在最小止損距離（1 點）內：拒 130，但沒越過
        rig.run(20)
        ev = kinds(rig, "stop_unplaceable")
        assert ev and ev[0]["escalation"] == "freeze"
        assert SA in rig.gw.frozen and len(rig.mine(A)) == 1               # 修之前：不凍結、不告警
    finally:
        rig.close()


# ── 輕項 ──────────────────────────────────────────────────
def test_partial_close_without_rest_ticket_keeps_leg_and_reconcile_maps_rest(tmp):
    rig = rg.make_rig(tmp, a_lots=0.02)
    try:
        rig.broker.rest_format = "partial of {t}"                          # 券商註釋不是 from #…：EA 找不到剩餘票
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        rg.put(rig, A, [rg.L("L1", 50, frac=0.5)])
        assert rig.settle()
        rig.run(35)                                                       # 週期對賬認領剩餘票
        leg = rig.gw.legs[SA]["L1"]
        assert leg["lots"] == 0.01 and leg["ticket"] == rig.mine(A)[0]["ticket"]   # 修之前：leg 退役、凍結
        assert "L1" not in rig.gw.retired.get(SA, set()) and SA not in rig.gw.frozen
    finally:
        rig.close()


def test_same_leg_on_two_live_tickets_freezes_instead_of_rebinding(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        leg = rig.gw.legs[SA]["L1"]
        twin = rig.broker.manual_order("EURUSD", 0, 0.01, rig.cfg.strategies[A].magic, comment=leg["cid"] + "x")
        rig.run(40)
        assert SA in rig.gw.frozen and "兩張活票" in rig.gw.frozen[SA]       # 修之前：來回改綁，不凍結
        assert rig.gw.legs[SA]["L1"]["ticket"] == leg["ticket"] != twin
    finally:
        rig.close()


def test_control_file_that_is_json_but_not_object_is_quarantined(tmp):
    rig = rg.make_rig(tmp)
    try:
        d = rig.gw.cfg.directory / "control"
        d.mkdir(parents=True, exist_ok=True)
        (d / "x.json").write_text("[1, 2]", encoding="utf-8")
        rig.gw.tick()                                                     # 修之前：AttributeError，每輪都報錯
        assert not (d / "x.json").exists() and list((d / "bad").iterdir())
        assert any("不是 JSON 物件" in a["msg"] for a in rig.gw.alerts)
    finally:
        rig.close()


def test_resume_control_file_expires_without_ea_equity(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.gw._emit("breaker_trip", SA, None, {"rule": "consecutive", "losses": 6, "last": None})
        p = write_control(rig.gw.cfg.directory, {"action": "resume", "reason": "測試", "strategy": SA})
        rig.gw.tick()
        assert p.exists()                                                  # 還沒有 EA 淨值：留著
        rig.clock.advance(601)
        rig.gw.tick()
        assert not p.exists() and any("恢復請求過期" in a["msg"] for a in rig.gw.alerts)   # 修之前：一直留著
        assert rig.gw.risk.breaker_reason(SA) == "breaker_consecutive"
    finally:
        rig.close()


def test_cid_has_per_journal_salt_persisted_and_old_formula_kept(tmp):
    j1, j2 = Journal(tmp / "a.sqlite"), Journal(tmp / "b.sqlite")
    try:
        assert j1.cid_salt != j2.cid_salt
        s1 = j1.cid_salt
    finally:
        j1.close()
        j2.close()
    j1 = Journal(tmp / "a.sqlite")
    try:
        assert j1.cid_salt == s1                                           # 重開同一本帳本：鹽不變
    finally:
        j1.close()
    assert cid_for("s", 1, "L1", "open", 0) != cid_for("s", 1, "L1", "open", 0, s1)
    assert cid_for("s", 1, "L1", "open", 0, "a") != cid_for("s", 1, "L1", "open", 0, "b")
    rig = rg.make_rig(tmp / "rig")
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        c = cmds(rig, SA, "L1", "open")[0]
        assert c["cid"] == cid_for(SA, c["seq"], "L1", "open", 0, rig.gw.journal.cid_salt)
        rig.restart_gateway()
        assert rig.gw.commands[c["cid"]]["state"] == "done"                # 已發的指令照帳本，不重算
    finally:
        rig.close()


def test_close_all_cli_waits_and_matches_its_own_confirm_code(tmp):
    import time
    from fx.live.journal import iso
    (tmp / "status.json").write_text(json.dumps({"alerts": [
        {"at": iso(time.time() + 5), "msg": "全部平倉：開始平倉（確認碼 999999）"}]}), encoding="utf-8")
    out = confirm_close_all(tmp, "123456", wait_s=1.0)
    assert not out["ok"] and out.get("pending")                            # 修之前：認了別的確認碼的結果
    assert "仍可能在確認碼期限內執行" in out["message"]
    (tmp / "status.json").write_text(json.dumps({"alerts": [
        {"at": iso(time.time() + 5), "msg": "全部平倉：開始平倉（確認碼 123456）"}]}), encoding="utf-8")
    assert confirm_close_all(tmp, "123456", wait_s=1.0)["ok"]


def test_paper_fills_only_risk_evaluated_new_risk_actions(tmp):
    rig = paper_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        book = rg.put(rig, P, [rg.L("F1", 200), rg.L("F2", 200)], engine="fx_next", risk_pct=1.0)
        rig.gw.paper.done.add((PSID, book["seq"], "F1", "open"))           # F1 記為已成交（快照還沒反映）
        rig.run(5)
        f2 = [e for e in rig.events("paper_fill") if e["data"]["leg_id"] == "F2"]
        assert f2
        decided = [e for e in rig.events("paper_decision") if e["data"]["key_of"][1] == "F2"]
        assert decided and decided[0]["id"] < f2[0]["id"]                  # 修之前：F2 沒經評估就成交
        assert f2[0]["data"]["risk_decision"] == decided[0]["id"]
    finally:
        rig.close()


def test_ea_rescans_comment_before_retrying_an_ambiguous_open():
    clock = Clock()
    broker = SimBroker(clock)
    ea = SimOrderEA(SimTerminal(broker), SimLink(1, clock), clock)
    broker.faults["ghost"] = 1                                             # 單已下，但回報伺服器忙
    r = ea.execute({"cid": "0123456789abcdef", "op": "open", "sym": "EURUSD", "type": 0, "lots": 0.01, "price": 0.0,
                    "sl": 1.07, "tp": 0.0, "magic": 5, "comment": "fx2:0123456789abcdef:aa", "ticket": 0,
                    "not_after": int(clock()) + 30})
    assert r["status"] == "done" and len(broker.sends) == 1                # 修之前：重試下出第二張
    src = (rg_root() / "mt4" / "FxOrderEA.mq4").read_text(encoding="utf-8-sig")
    assert "重試前發現訂單註釋已有此 cid" in src and "MODE_LOTSIZE" in src and "OrderCommission()" in src


def rg_root():
    from fx.data.config import ROOT
    return ROOT
