"""掛單成交重錨、分批止盈：真網關 ↔ 模擬下單 EA ↔ 模擬券商（演練第 9～11 步，Demo02 驗收走同一串目標）。

- 第 9 步：買入停損掛單成交後，止損止盈按實際成交價（含滑點）重錨，風險距離不變；放寬方向也不過風控、凍結時照送；
- 第 10 步：兩段分批各一張票、各自止盈；第一段在自己的券商止盈出場（註釋被 MT4 截到 31 字，不靠它判），另一段不受影響、不重開；兩段的已平倉記錄帶同一 group；
- 重發同一份目標（新 seq）、網關重啟：掛單、分批的各段都不重複下單；
- 沒有這些能力的目標：補差動作與以前逐位元組相同（另見 test_live_pending_tranche.py 的雜湊不變測試）。
"""
import pytest

from fx.live import drill
from live_gateway_rig import Rig

PIP = 0.0001
A = 20261001


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.close()


def _mine(rig):
    return sorted(rig.mine(), key=lambda o: o["ticket"])


def _fill_p3(rig, slip_pips):
    """把 P3（買入停損）觸發，並把成交價改成掛單價 + slip（模擬券商滑點）。"""
    (o,) = [o for o in rig.broker.orders.values() if o["type"] == 4]
    price = o["open_price"]
    rig.broker.set_price("EURUSD", price - 0.5 * PIP, price + 0.5 * PIP)      # 賣價越過掛單價 ⟹ 觸發
    o = rig.broker.orders[o["ticket"]]
    assert o["type"] == 0
    o["open_price"] = round(price + slip_pips * PIP, 5)
    return o["ticket"], price


@pytest.mark.parametrize("slip", [-2.0, 1.5, 0.0])
def test_step9_pending_stop_fills_then_sl_tp_reanchored_to_actual_fill(rig, slip):
    rig.run(3)
    rig.emit(9)
    assert rig.settle()
    (o,) = _mine(rig)
    assert o["type"] == 4 and o["lots"] == 0.02
    assert abs((o["open_price"] - o["sl"]) - 20 * PIP) < 1e-9 and abs((o["tp"] - o["open_price"]) - 40 * PIP) < 1e-9
    ticket, order_price = _fill_p3(rig, slip)
    assert rig.settle()
    o = rig.broker.orders[ticket]
    fill = o["open_price"]
    assert abs((fill - o["sl"]) - 20 * PIP) < 1e-9, (fill, o["sl"])          # 止損＝實際成交價 − 20 點
    assert abs((o["tp"] - fill) - 40 * PIP) < 1e-9, (fill, o["tp"])
    re = [e["data"] for e in rig.events("command") if e["data"]["action"] == "reanchor"]
    fills = [e["data"] for e in rig.events("fill")]
    assert fills and fills[-1]["order_price"] == order_price and fills[-1]["anchor"]["stop_distance"] == 20 * PIP
    if slip:
        assert len(re) == 1 and re[0]["op"] == "modify" and re[0]["risk"] == "reanchor"
        assert re[0]["reanchor"]["fill"] == fill and re[0]["reanchor"]["from_sl"] == round(order_price - 20 * PIP, 5)
        assert not [e for e in rig.events("risk_decision") if e["data"]["key_of"][2] == "reanchor"]   # 不過組合閘門
    else:
        assert re == []
    assert len(rig.broker.sends) == 1 and rig.gw.reconcile("test")["ok"] and not rig.gw.frozen


def test_reanchor_is_sent_even_when_frozen_and_widening(rig):
    rig.run(3)
    rig.emit(9)
    assert rig.settle()
    rig.gw.freeze("drill_demo_a:v1", "測試：凍結新風險")
    ticket, price = _fill_p3(rig, -3.0)                    # 成交價較低 ⟹ 止損往下（放寬方向）
    assert rig.settle()
    o = rig.broker.orders[ticket]
    assert abs(o["sl"] - round(price - 23 * PIP, 5)) < 1e-9
    assert any(e["data"]["action"] == "reanchor" for e in rig.events("command"))


def test_step9_repeated_target_and_gateway_restart_never_duplicate_the_pending(rig):
    rig.run(3)
    rig.emit(9)
    assert rig.settle()
    rig.emit(9)                                             # 同一意圖、新 seq
    rig.restart_gateway()
    assert rig.settle()
    rig.emit(9)
    assert rig.settle()
    assert len(rig.broker.sends) == 1 and len(_mine(rig)) == 1
    ticket, _ = _fill_p3(rig, 1.0)
    assert rig.settle()
    rig.restart_gateway()                                   # 重錨後重啟：重放帳本，不再改、不再開
    rig.emit(9)
    assert rig.settle()
    assert len(rig.broker.sends) == 1
    assert len([e for e in rig.events("command") if e["data"]["action"] == "reanchor"]) == 1


def test_step10_two_tranches_first_closes_at_its_own_broker_tp(rig):
    rig.run(3)
    rig.emit(9)
    assert rig.settle()
    _fill_p3(rig, 0.0)
    assert rig.settle()
    rig.emit(10)
    assert rig.settle()
    rig.restart_gateway()                                   # 分批開好後重啟＋重發同一份：不重複下單
    rig.emit(10)
    assert rig.settle()
    mine = _mine(rig)
    l3 = [o for o in mine if o["ticket"] not in {rig.gw.legs["drill_demo_a:v1"]["P3"]["ticket"]}]
    assert len(l3) == 2 and all(o["lots"] == 0.01 and o["type"] == 0 for o in l3)      # 整筆 0.02 拆兩段
    legs = rig.gw.legs["drill_demo_a:v1"]
    x0, r = legs["L3:x0"], legs["L3:r"]
    assert x0["group"] == r["group"] == "L3"
    bx = rig.broker.orders[x0["ticket"]]
    br = rig.broker.orders[r["ticket"]]
    assert abs((bx["tp"] - bx["open_price"]) - 3 * PIP) < 1e-9 and br["tp"] == 0.0
    assert abs((bx["open_price"] - bx["sl"]) - 20 * PIP) < 1e-9 and abs((br["open_price"] - br["sl"]) - 20 * PIP) < 1e-9
    # 組合風控：整筆只判一次（意圖手數 0.02、帶 group），第二段沿用
    decs = [e["data"] for e in rig.events("risk_decision") if e["data"]["key_of"][1].startswith("L3")]
    assert len(decs) == 1 and decs[0]["inputs"]["intent"]["lots"] == 0.02
    assert decs[0]["inputs"]["intent"]["group"] == "drill_demo_a:v1/L3"
    # 第一段在自己的止盈出場
    rig.broker.set_price("EURUSD", bx["tp"] + 0.2 * PIP)
    assert x0["ticket"] not in rig.broker.orders and r["ticket"] in rig.broker.orders
    rig.run(35)
    assert rig.settle()
    assert "L3:x0" in rig.gw.retired["drill_demo_a:v1"] and "L3:r" in rig.gw.legs["drill_demo_a:v1"]
    assert r["ticket"] in rig.broker.orders and len(rig.broker.sends) == 3            # 不重開
    closed = [e["data"] for e in rig.events("trade_closed") if e["data"]["ticket"] == x0["ticket"]]
    assert closed and closed[0]["group"] == "drill_demo_a:v1/L3" and closed[0]["close_price"] >= bx["tp"]
    rig.emit(10)                                            # 重發同一份：已退役的段不重開
    assert rig.settle()
    assert len(rig.broker.sends) == 3
    rig.emit(11)
    assert rig.settle()
    assert _mine(rig) == [] and rig.gw.reconcile("test")["ok"] and not rig.gw.frozen


def test_tranche_below_min_lot_fails_closed_never_merged(tmp_path):
    import dataclasses
    rig = Rig(tmp_path)
    try:
        cfg = rig.cfg
        a = cfg.strategies["drill-demo-a"]
        rig.stop_gateway()
        rig.cfg = dataclasses.replace(cfg, strategies={**cfg.strategies,
                                                       "drill-demo-a": dataclasses.replace(a, base_lots=0.01)})
        rig._start_gateway(port=rig.port)
        rig.run(3)
        rig.emit(10)                                        # 0.01 × 0.5 = 0.005 ⟹ 低於最小手
        rig.run(20)
        legs = rig.gw.legs.get("drill_demo_a:v1", {})
        assert "L3:x0" not in legs and "L3:r" not in legs and len(rig.broker.sends) == 1     # 只有 P3（不分批）
        notes = rig.gw.status()["strategies"]["drill_demo_a:v1"]["notes"]
        assert any("整筆不開" in n and "不併段" in n for n in notes), notes
    finally:
        rig.close()


def test_tranche_groups_count_as_one_position_and_one_trade():
    from fx.live.risk_gate import aggregate, consecutive_losses, parse_risk
    cfg = parse_risk(None).normalized()
    specs = {"EURUSD": {"contract_size": 100000.0, "quote_currency": "USD", "pip_size": 0.0001}}
    base = {"sym": "EURUSD", "side": "long", "kind": "position", "lots": 0.01, "entry": 1.1, "sl": 1.098,
            "mark": 1.1, "owner": "s"}
    inp = {"cfg": cfg, "specs": specs, "quotes": {}, "account": {"currency": "USD", "equity": 10000.0},
           "items": [{**base, "ref": "#1", "group": "s/G"}, {**base, "ref": "#2", "group": "s/G"},
                     {**base, "ref": "#3"}]}
    h = aggregate(inp)
    assert h["count"] == 2 and h["groups"] == ["s/G"]
    assert h["open_risk"] == pytest.approx(3 * (0.002 + 1.6 * 0.0001) * 0.01 * 100000)
    seg = lambda t, utc, pnl, **kw: {"ticket": t, "close_utc": utc, "pnl": pnl, "comment": "", **kw}  # noqa: E731
    # 兩段同組：一段止盈 +5、另一段止損 −8 ⟹ 一筆虧損；與另一筆獨立虧損合計連虧 2（不是 3）
    n, _ = consecutive_losses([seg(1, 100, 5.0, group="s/G"), seg(2, 200, -8.0, group="s/G"), seg(3, 300, -1.0)])
    assert n == 2
    n, _ = consecutive_losses([seg(1, 100, -5.0, group="s/G"), seg(2, 200, 8.0, group="s/G")])
    assert n == 0


# ── 紙上帳（P5）：同一套補差與風控，成交在紙上 ─────────────────────
def test_paper_mode_pending_trigger_reanchor_and_tranche_tp_replay_identically(tmp_path):
    import json

    import test_live_risk_gate as rg
    from fx.live.risk_gate import replay_decisions
    from test_live_paper_compare import P, PSID, fills, paper_rig
    rig = paper_rig(tmp_path)
    try:
        rig.run(3)
        assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
        anchor = drill._anchor(60, 40)                        # 止損寬一點：紙上手數不會頂到美元曝險上限
        pend = drill._pend("O1", "long", "stop", 1.0820, 1.0760, 1.0860, anchor=anchor, oco=True)
        other = drill._pend("O2", "short", "stop", 1.0770, 1.0830, 1.0730, anchor=anchor, oco=True)
        rg.put(rig, P, [], [pend, other], engine="fx_next", risk_pct=1.0)
        rig.run(5)
        assert {k: v["kind"] for k, v in rig.gw.paper.legs[PSID].items()} == {"O1": "pending", "O2": "pending"}
        rig.broker.set_price("EURUSD", 1.0823, 1.0826)           # 紙上觸發在當下賣價 1.0826（掛單價 1.0820）
        rig.run(5)
        leg = rig.gw.paper.legs[PSID]["O1"]
        assert leg["kind"] == "position" and leg["price"] == 1.0826
        assert leg["sl"] == round(1.0826 - 60 * PIP, 5) and leg["tp"] == round(1.0826 + 40 * PIP, 5)   # 重錨
        assert fills(rig, "reanchor") and "O2" not in rig.gw.paper.legs[PSID]                         # oco 撤另一張
        # 分批：兩段各自止盈
        t1 = drill._pos("T:x0", "long", 1.0766, 1.0836, anchor=drill._anchor(60, 10),
                        tranche={"group": "T", "fraction": 0.5, "index": 0})
        t2 = drill._pos("T:r", "long", 1.0766, None, anchor=drill._anchor(60, None),
                        tranche={"group": "T", "fraction": 0.5, "index": None})
        rg.put(rig, P, [t1, t2], [], engine="fx_next", risk_pct=1.0)      # O1 不再列 ⟹ 先平，再開分批
        rig.run(5)
        legs = rig.gw.paper.legs[PSID]
        assert legs["T:x0"]["group"] == legs["T:r"]["group"] == "T" and legs["T:x0"]["lots"] == legs["T:r"]["lots"]
        decs = [e["data"] for e in rig.events("paper_decision") if e["data"]["key_of"][1].startswith("T")]
        assert len(decs) == 1 and decs[0]["inputs"]["intent"]["group"] == f"{PSID}/T"
        rig.broker.set_price("EURUSD", legs["T:x0"]["tp"] + 0.0001)
        rig.run(5)
        assert "T:x0" not in rig.gw.paper.legs[PSID] and "T:r" in rig.gw.paper.legs[PSID]
        tp = [f for f in fills(rig, "tp") if f["leg_id"] == "T:x0"]
        assert tp and rig.gw.paper.closed[-1]["group"] == f"{PSID}/T"
        before = (json.dumps(rig.gw.paper.legs, sort_keys=True), json.dumps(rig.gw.paper.closed, sort_keys=True),
                  sorted(rig.gw.paper.done), json.dumps(rig.gw.paper.risk.trades, sort_keys=True))
        rig.restart_gateway()
        after = (json.dumps(rig.gw.paper.legs, sort_keys=True), json.dumps(rig.gw.paper.closed, sort_keys=True),
                 sorted(rig.gw.paper.done), json.dumps(rig.gw.paper.risk.trades, sort_keys=True))
        assert before == after
        assert replay_decisions(rig.gw.cfg.directory / "journal.sqlite")["ok"]
        assert rig.broker.sends == []
    finally:
        rig.close()
