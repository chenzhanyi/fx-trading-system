"""實盤並軌 P5：紙上對照期。

一、紙上模式（網關）：真網關 HTTP + 模擬下單 EA + 模擬券商（同 P3/P4 測試台，假時鐘，全部在臨時目錄）。
二、逐筆對照工具：合成的目標持倉單序列、lane 交易記錄與基準記錄（同事記錄格式／離線結果），全部在臨時目錄。
"""
import dataclasses
import json

import pandas as pd
import pytest

import test_live_risk_gate as rg
from fx.live import paper_compare as pc
from fx.live.paper import PAPER_TICKET_BASE, triggered
from fx.live.risk_gate import RiskConfig, replay_decisions
from fx.live.routing import RoutingError, Strategy, parse_routing
from live_gateway_rig import Rig

P = "fxn-paper"
PSID = "fxnext:paper_alpha:abc123def456"
A = rg.A


def P_S(**kw):
    return Strategy(PSID, P, 20262001, True, 0.01, "risk", 100, None, None, "paper")


def paper_rig(tmp, *extra, risk=None, send=True):
    ov = {"strategies": rg.strategies(P_S(), *extra)}
    if risk:
        ov["risk"] = dataclasses.replace(RiskConfig(), **risk)
    return Rig(tmp, overrides=ov, send=send)


def fills(rig, op=None):
    return [e["data"] for e in rig.events("paper_fill") if op is None or e["data"]["op"] == op]


@pytest.fixture
def tmp(tmp_path):
    return tmp_path


# ── 登記表 ───────────────────────────────────────────────
def test_routing_mode_defaults_live_and_rejects_unknown_and_committed_paper_entry():
    from fx.data import config
    from fx.live.routing import load
    cfg = load(config.settings())
    assert cfg.send_enabled is False                                    # 倉庫裡總開關維持關
    modes = {s.pipeline: s.mode for s in cfg.strategies.values()}
    assert modes["drill-demo-a"] == "live" and modes["drill-demo-b"] == "live"
    p = cfg.strategies["test-fxnext-h1sma-eurusd"]
    assert p.mode == "paper" and p.strategy_id == "fxnext:golden_synth_h1_sma:386c5d793525"
    assert set(cfg.paper_strategies()) == {"test-fxnext-h1sma-eurusd"}
    import yaml
    doc = yaml.safe_load(cfg.routing_path.read_text(encoding="utf-8"))
    doc["strategies"][0]["mode"] = "shadow"
    with pytest.raises(RoutingError, match="mode"):
        parse_routing(doc)
    doc["strategies"][0]["mode"] = "live"
    doc["strategies"][-1]["magic"] = doc["strategies"][0]["magic"]      # 紙上策略的 magic 也必須唯一
    with pytest.raises(RoutingError, match="重複"):
        parse_routing(doc)


def test_paper_trigger_rules():
    long_pos = {"kind": "position", "otype": 0, "side": "long", "sl": 1.07, "tp": 1.09, "price": 1.08}
    assert triggered(long_pos, 1.0805, 1.0806) is None
    assert triggered(long_pos, 1.0699, 1.0700) == ("sl", 1.0699)
    assert triggered(long_pos, 1.0900, 1.0901) == ("tp", 1.0900)
    short_pos = {"kind": "position", "otype": 1, "side": "short", "sl": 1.09, "tp": 1.07, "price": 1.08}
    assert triggered(short_pos, 1.0899, 1.0900) == ("sl", 1.0900)
    buy_stop = {"kind": "pending", "otype": 4, "side": "long", "sl": 1.07, "tp": 0.0, "price": 1.0850}
    assert triggered(buy_stop, 1.0849, 1.0849) is None and triggered(buy_stop, 1.0850, 1.0851) == ("trigger", 1.0851)


# ── 紙上模式：永不交給 EA ─────────────────────────────────
def test_paper_strategy_never_emits_ea_commands_even_with_send_enabled(tmp):
    rig = paper_rig(tmp, send=True)
    try:
        rig.run(3)
        assert rig.gw.cfg.send_enabled and not rig.gw.send_gates()      # 真倉此刻可送
        rg.put(rig, P, [rg.L("F1", 50)], engine="fx_next", risk_pct=1.0)
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        assert rig.mine(P) == [] and all(o["magic"] != 20262001 for o in rig.broker.orders.values())
        assert not [c for c in rig.gw.commands.values() if c["strategy"] == PSID]
        assert len(rig.mine(A)) == 1                                    # 真倉策略照送（證明鏈是通的）
        (f,) = fills(rig, "open")
        assert f["ticket"] > PAPER_TICKET_BASE and f["side"] == "long"
        assert f["price"] == f["quote"]["ask"]                          # 多單成交在當下賣價
        d = [e["data"] for e in rig.events("paper_decision")]
        assert d and d[-1]["decision"]["accepted"] and d[-1]["inputs"]["paper"] is True
        assert d[-1]["inputs"]["account"]["equity"] == 10000.0          # 手數按 EA 回報的真實淨值
        assert f["lots"] == d[-1]["inputs"]["intent"]["lots"] > 0.01
        assert not [e for e in rig.events("risk_decision") if e["strategy"] == PSID]
        st = rig.gw.status()["strategies"][PSID]
        assert st["mode"] == "paper" and "F1" in st["legs"] and st["converged"] is True
        # 直接叫 _issue 也被拒（防線之二）
        assert rig.gw._issue(rig.gw.cfg.strategies[P], {"action": "open", "leg_id": "F9"}) is None
        # 目標拿掉 ⟹ 紙上平倉（按買價），仍沒有指令
        rg.put(rig, P, [], engine="fx_next", risk_pct=1.0)
        rig.run(5)
        (c,) = fills(rig, "close")
        assert c["price"] == c["quote"]["bid"] and not rig.gw.paper.legs[PSID]
        assert not [x for x in rig.gw.commands.values() if x["strategy"] == PSID]
    finally:
        rig.close()


def test_paper_pending_trigger_partial_close_and_stop_out_are_journaled_and_replay_identically(tmp):
    from fx.live import drill
    rig = paper_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
        pend = drill._pend("G1", "long", "stop", 1.0820, 1.0770, 1.0900)
        rg.put(rig, P, [], [pend], engine="fx_next", risk_pct=1.0)
        rig.run(5)
        assert rig.gw.paper.legs[PSID]["G1"]["kind"] == "pending"
        rig.broker.set_price("EURUSD", 1.0825)
        rig.run(4)
        assert rig.gw.paper.legs[PSID]["G1"]["kind"] == "position" and fills(rig, "trigger")
        lots = rig.gw.paper.legs[PSID]["G1"]["lots"]
        rg.put(rig, P, [rg.L("G1", stop=1.0790, frac=0.5)], engine="fx_next", risk_pct=1.0)
        rig.run(5)
        leg = rig.gw.paper.legs[PSID]["G1"]
        assert leg["sl"] == 1.079 and abs(leg["lots"] - lots / 2) < 0.011 and fills(rig, "close")
        rig.broker.set_price("EURUSD", 1.0780)                          # 觸及止損 ⟹ 按當下買價平
        rig.run(4)
        (s,) = fills(rig, "sl")
        assert s["price"] == 1.078 and "G1" not in rig.gw.paper.legs[PSID]
        trades = [t for t in rig.gw.paper.risk.trades.values() if t["strategy"] == PSID]
        assert len(trades) == 2 and all(t["pnl"] is not None for t in trades)
        before = (json.dumps(rig.gw.paper.legs, sort_keys=True), json.dumps(rig.gw.paper.closed, sort_keys=True),
                  sorted(rig.gw.paper.done), json.dumps(rig.gw.paper.risk.trades, sort_keys=True),
                  rig.gw.paper.risk.strat_peak, rig.gw.paper_status()["strategies"][PSID]["stats"]["realized"])
        rig.restart_gateway()
        after = (json.dumps(rig.gw.paper.legs, sort_keys=True), json.dumps(rig.gw.paper.closed, sort_keys=True),
                 sorted(rig.gw.paper.done), json.dumps(rig.gw.paper.risk.trades, sort_keys=True),
                 rig.gw.paper.risk.strat_peak, rig.gw.paper_status()["strategies"][PSID]["stats"]["realized"])
        assert before == after
        res = replay_decisions(rig.gw.cfg.directory / "journal.sqlite")
        assert res["ok"] and res["paper_decisions"] >= 1
        assert rig.broker.sends == []                                   # 從頭到尾沒有任何真單
    finally:
        rig.close()


def test_paper_does_not_consume_or_get_blocked_by_the_real_risk_book(tmp):
    rig = paper_rig(tmp, risk={"max_positions": 1, "max_usd_notional_x": 100.0})
    try:
        rig.run(3)
        assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
        rg.put(rig, P, [rg.L("F1", 50)], engine="fx_next", risk_pct=1.0)
        rig.run(5)
        assert "F1" in rig.gw.paper.legs[PSID]
        rg.put(rig, A, [rg.L("L1", 50)])                                # 真倉只剩 1 個名額：紙上那條不佔
        assert rig.settle()
        assert len(rig.mine(A)) == 1
        real = rig.gw.risk_status()["holding"]
        assert real["count"] == 1 and real["colleague_risk"] == 0.0
        # 紙上自己的名額已滿 ⟹ 紙上第二條被紙上風控擋；真倉滿了也不影響紙上的判斷依據
        rg.put(rig, P, [rg.L("F1", 50), rg.L("F2", 50)], engine="fx_next", risk_pct=1.0)
        rig.run(5)
        refused = [e["data"] for e in rig.events("paper_decision") if not e["data"]["decision"]["accepted"]]
        assert refused and refused[-1]["decision"]["reasons"] == ["max_positions"]
        assert refused[-1]["inputs"]["account"]["halted"] is False
        # 真帳戶全停：紙上照樣按自己的狀態判
        rig.gw.risk.halted = {"reason": "test"}
        rg.put(rig, P, [rg.L("F1", 50, frac=0.5)], engine="fx_next", risk_pct=1.0)
        rig.run(5)
        assert fills(rig, "close")
        assert rig.gw.paper.risk.halted is None
    finally:
        rig.close()


# ── 對照工具 ─────────────────────────────────────────────
TF = "H1"
GO = pd.Timestamp("2026-11-30T00:00:00Z")


def _book(seq, as_of, positions, status="ok", reason=None):
    return {"seq": seq, "as_of_bar": pd.Timestamp(as_of).isoformat(), "status": status, "invalid_reason": reason,
            "positions": None if status != "ok" else positions, "pending": None if status != "ok" else [],
            "strategy_id": PSID, "pipeline": P}


def _leg(entry, side="long", seq=1, stop=1.0750, target=1.0900, price=1.0800, add=None):
    from fx.live.fx_next_map import leg_id
    t = pd.Timestamp(entry)
    lid = leg_id(int(t.timestamp() // 60), side, seq) + (f".p{add}" if add else "")
    return {"leg_id": lid, "symbol": "EURUSD", "side": side, "state": "open", "lots": None, "stop": stop,
            "target": target, "entry_time": t.isoformat(), "entry_price": price,
            "risk_basis": {"size_factor": 1.0, "entry_lots": None, "remaining_fraction": 1.0,
                           "entry_stop_distance_pips": round(abs(price - 1.0750) / 0.0001, 6),
                           "stop_distance_pips": 50.0}}


def _ref(entry, side="long", seq=1, entry_price=1.0800, exit_time="2026-11-30T05:30:00Z", exit_price=1.0750,
         reason="止蝕", adds=0):
    return {"entry_time": pd.Timestamp(entry), "side": side, "seq": seq, "entry_price": entry_price,
            "initial_stop": 1.0750, "exit_time": pd.Timestamp(exit_time), "exit_price": exit_price,
            "exit_reasons": [reason], "pyramid_adds": adds, "quote_source": None}


def _scenario():
    """一筆多單：01:00 判定、01:01 入場；03:00 起止損移到 1.0780；05:30 止損出場。"""
    e = "2026-11-30T01:01:00Z"
    books = [_book(1, "2026-11-30T01:00", [_leg(e)]),
             _book(2, "2026-11-30T02:00", [_leg(e)]),
             _book(3, "2026-11-30T03:00", [_leg(e, stop=1.0780)]),
             _book(4, "2026-11-30T04:00", [_leg(e, stop=1.0780)]),
             _book(5, "2026-11-30T05:00", [_leg(e, stop=1.0780)]),
             _book(6, "2026-11-30T06:00", [])]
    lane_rows = {pc.row_key(pd.Timestamp(e), "long", 1): {"exit_time": pd.Timestamp("2026-11-30T05:30:00Z"),
                                                            "exit_price": 1.0780, "exit_reasons": ["移動止蝕"]}}
    through = {pd.Timestamp(f"2026-11-30T0{h}:00Z"): pd.Timestamp(f"2026-11-30T0{h}:01Z") for h in range(1, 7)}
    spread = lambda t: 0.00012                                          # noqa: E731
    return books, lane_rows, through, spread


def _compare(tmp, books, lane_rows, refs, *, now="2026-11-30T07:00:00Z", start=GO, paper=()):
    through, spread = _scenario()[2:]
    return pc.compare(pipeline=P, strategy_id=PSID, timeframe=TF, pip=0.0001, start=start, now=pd.Timestamp(now),
                      books=books, lane_exits=lane_rows, through_of=through, spread_at=spread, reference=refs,
                      reference_meta={"kind": "offline"}, paper_fills=list(paper), out_dir=tmp / "cmp")


def test_compare_identical_trade_matches_and_reports_paper_slippage(tmp):
    books, lane_rows, _, _ = _scenario()
    ref = _ref("2026-11-30T01:01:00Z", exit_price=1.0780, reason="移動止蝕")
    paper = [{"op": "open", "leg_id": books[0]["positions"][0]["leg_id"], "price": 1.0802, "side": "long",
              "quote": {"bid": 1.0801, "ask": 1.0802}, "signal_price": 1.0800}]
    rep = _compare(tmp, books, lane_rows, [ref], paper=paper)
    s = rep["summary"]
    assert s["trades_compared"] == 1 and s["matched"] == 1 and s["mismatches"] == 0 and s["unexplained"] == 0
    rows = [json.loads(x) for x in (tmp / "cmp" / "trades.jsonl").read_text(encoding="utf-8").splitlines()]
    (row,) = rows
    assert row["lane"]["signal_bar"] == "2026-11-30T01:00:00+00:00" and row["lane"]["stop_changes"] == 1
    assert row["paper"]["entry_slippage_pips"] == pytest.approx(2.0)
    assert s["paper"]["fills"] == 1 and not s["pass"]                   # 只過了 7 小時、1 筆：未達標
    assert json.loads((tmp / "cmp" / "report.json").read_text(encoding="utf-8"))["summary"] == s


def test_compare_flags_each_category_and_keeps_human_explanations(tmp):
    books, lane_rows, _, _ = _scenario()
    e = "2026-11-30T01:01:00Z"
    books = books[:3] + [_book(4, "2026-11-30T04:00", None, status="invalid", reason="有 1 張未成交掛單")] + books[4:]
    refs = [_ref(e, entry_price=1.0810, exit_price=1.0780, reason="移動止蝕", adds=1),   # 入場價差 > 點差、加倉次數不同
            _ref("2026-11-30T03:01:00Z", side="short", exit_time="2026-11-30T04:30:00Z", exit_price=1.0790)]
    rows_missing = {}                                                   # lane 交易記錄缺 ⟹ 出場價缺資料
    rep = _compare(tmp, books, rows_missing, refs)
    cats = {(m["check"], m["category"]) for m in rep["mismatches"]}
    assert ("entry_price", "未解釋") in cats
    assert ("pyramid_adds", "無法表達") in cats                       # 持倉期間有無效目標（例如加倉未成交）
    assert ("exit_price", "缺資料") in cats
    assert ("book", "無法表達") in cats
    assert ("presence", "未解釋") in cats                               # 基準有、lane 沒有的一筆
    assert rep["summary"]["unexplained"] == len(rep["mismatches"])
    # 人工說明寫進 explanations.json；重跑保留，且只計未說明的
    path = tmp / "cmp" / "explanations.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    mid = next(m["id"] for m in rep["mismatches"] if m["check"] == "entry_price")
    doc["items"][mid]["explanation"] = "基準報價源不同，差 1 點"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    rep2 = _compare(tmp, books, rows_missing, refs)
    again = next(m for m in rep2["mismatches"] if m["id"] == mid)
    assert again["explained"] and again["explanation"] == "基準報價源不同，差 1 點"
    assert rep2["summary"]["unexplained"] == rep["summary"]["unexplained"] - 1
    assert json.loads(path.read_text(encoding="utf-8"))["items"][mid]["explanation"] == "基準報價源不同，差 1 點"


def test_compare_quote_source_difference_is_auto_explained_only_when_declared(tmp):
    books, lane_rows, _, _ = _scenario()
    ref = _ref("2026-11-30T01:01:00Z", entry_price=1.0810, exit_price=1.0780, reason="移動止蝕")
    ref["quote_source"] = "OANDA"
    rep = _compare(tmp, books, lane_rows, [ref])
    (m,) = rep["mismatches"]
    assert m["category"] == "行情源不同" and m["explained"] and rep["summary"]["unexplained"] == 0


@pytest.mark.parametrize("days,trades,unexplained,ok", [
    (28, 1, 0, True), (27, 19, 0, False), (3, 20, 0, True), (40, 25, 1, False), (30, 0, 0, False)])
def test_pass_rule_four_weeks_or_twenty_trades_and_zero_unexplained(days, trades, unexplained, ok):
    got, reasons = pc.pass_status(days, trades, unexplained)
    assert got is ok and (ok or reasons)


def _quiet_days(books, through, days):
    """在情境之後每天補一份空倉的有效目標（判定根 06:00），已對照區間延到第 days 天。"""
    books, through = list(books), dict(through)
    for d in range(1, days + 1):
        t = pd.Timestamp("2026-11-30T06:00Z") + pd.Timedelta(days=d)
        books.append(_book(books[-1]["seq"] + 1, t, []))
        through[t] = t + pd.Timedelta(minutes=1)
    return books, through


def _cmp(tmp, books, lane_rows, through, refs, now, paper=(), exec_allow_pips=2.0):
    return pc.compare(pipeline=P, strategy_id=PSID, timeframe=TF, pip=0.0001, start=GO, now=pd.Timestamp(now),
                      books=books, lane_exits=lane_rows, through_of=through, spread_at=lambda t: 0.00012,
                      reference=refs, reference_meta={"kind": "offline"}, paper_fills=list(paper),
                      out_dir=tmp / "cmp", exec_allow_pips=exec_allow_pips)


def test_compare_pass_after_four_weeks_of_compared_period_with_one_matching_trade(tmp):
    books, lane_rows, through, _ = _scenario()
    ref = _ref("2026-11-30T01:01:00Z", exit_price=1.0780, reason="移動止蝕")
    # 牆上時鐘滿 4 週、但最後一份有效目標仍在第 0 天 ⟹ 已對照區間不足，不通過
    rep = _compare(tmp, books, lane_rows, [ref], now="2026-12-28T01:00:00Z")
    s = rep["summary"]
    assert s["days_elapsed"] >= 28 and s["days_compared"] == 0 and s["pass"] is False
    assert any("已對照區間" in r for r in s["pass_reasons"])
    books2, through2 = _quiet_days(books, through, 28)
    rep = _cmp(tmp, books2, lane_rows, through2, [ref], "2026-12-28T08:00:00Z")
    assert rep["summary"]["days_compared"] >= 28 and rep["summary"]["pass"] is True


def test_reference_readers_shadow_ledger_and_trades_csv(tmp):
    cols = ["家族", "版本", "品種", "交易日", "方向", "入場時間", "入場價", "初始止蝕價", "1R價格", "出場1時間",
            "出場1價", "出場1比例", "出場1原因", "出場2時間", "出場2價", "出場2比例", "出場2原因", "持倉編號"]
    row = dict(zip(cols, ["F", "V1", "EURUSD", "2026-11-30", "long", "2026-11-30T01:01:00Z", "1.08000", "1.07500",
                          "0.00500", "2026-11-30T05:30:00Z", "1.07800", "1", "移動止蝕", "", "", "", "", "1"]))
    other = dict(row, 品種="XAUUSD")
    ref_dir = tmp / "reference"
    ref_dir.mkdir()
    import csv
    with open(ref_dir / "trades.csv", "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerow(row)
        w.writerow(other)
    got = pc.read_reference_dir(ref_dir, symbol="EURUSD", version=None)
    assert len(got["trades"]) == 1 and got["trades"][0]["exit_price"] == 1.078
    (ref_dir / "trades.csv").unlink()
    lines = [{"kind": "trade", "strategy_id": "x", "intent_id": "i1", "track": "福匯", "status": "暫定",
              "quote_source": "fxcm", "symbol": "EURUSD", "trade": dict(row, 出場1價="1.07700")},
             {"kind": "trade", "strategy_id": "x", "intent_id": "i1", "track": "福匯", "status": "正式",
              "quote_source": "fxcm", "symbol": "EURUSD", "trade": row},
             {"kind": "trade", "strategy_id": "x", "intent_id": "i2", "track": "OANDA", "status": "正式",
              "quote_source": "oanda", "symbol": "EURUSD", "trade": dict(row, 入場時間="2026-11-30T02:01:00Z")}]
    (ref_dir / "shadow_trades.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
                                                 encoding="utf-8")
    got = pc.read_reference_dir(ref_dir, symbol="EURUSD", version=None)
    assert len(got["trades"]) == 1                                      # 同一意圖取正式；有福匯軌就不取 OANDA 軌
    assert got["trades"][0]["exit_price"] == 1.078 and got["trades"][0]["quote_source"] == "fxcm"


def test_registry_compare_block_is_validated(tmp_path):
    import yaml
    from fx.live.fx_next_registry import load_registry
    src = yaml.safe_load((pc.config.CONFIG_DIR / "fx_next_live.yaml").read_text(encoding="utf-8"))
    (spec,) = [s for s in load_registry() if s.id == "test-fxnext-h1sma-eurusd"]
    assert spec.compare == {"start_utc": pd.Timestamp("2026-11-29T22:00:00Z"), "reference": "offline"}
    entry = src["pipelines"][0]
    for bad in ({"start_utc": "2026-11-29T22:00:00"}, {"start_utc": "2026-11-29T22:00:00Z", "reference": "x"},
                {"start_utc": "2026-11-29T21:00:00Z", "reference": "offline"}, {"reference": "offline"},
                {"start_utc": "2026-11-29T22:00:00Z", "reference": "offline", "extra": 1}):
        p = tmp_path / "reg.yaml"
        p.write_text(yaml.safe_dump({"schema_version": 1, "pipelines": [dict(entry, compare=bad)]},
                                    allow_unicode=True), encoding="utf-8")
        (s,) = load_registry(p)
        assert s.problem and "compare" in s.problem
    p.write_text(yaml.safe_dump({"schema_version": 1, "pipelines": [{k: v for k, v in entry.items()
                                                                      if k != "compare"}]}, allow_unicode=True),
                 encoding="utf-8")
    (s,) = load_registry(p)
    assert s.problem is None and s.compare is None


def test_lane_runs_compare_at_most_hourly_after_new_books(tmp_path, monkeypatch):
    calls = []
    spec = type("Spec", (), {"id": "p1", "problem": None,
                             "compare": {"start_utc": GO, "reference": "offline"}})()
    monkeypatch.setattr(pc, "run_pipeline", lambda s, settings=None: calls.append(s.id) or {"summary": {}})
    monkeypatch.setattr(pc, "compare_dir", lambda pid, settings=None: tmp_path / pid)
    sched = pc.Scheduler()
    t0 = pd.Timestamp("2026-11-30T03:00:00Z")
    assert sched.maybe_run(spec, t0, last_seq=3, settings={}) is True
    assert sched.wait(10)
    assert sched.maybe_run(spec, t0 + pd.Timedelta(minutes=30), last_seq=4, settings={}) is False   # 不到一小時
    assert sched.maybe_run(spec, t0 + pd.Timedelta(minutes=61), last_seq=4, settings={}) is True
    assert sched.wait(10)
    assert sched.maybe_run(spec, t0 + pd.Timedelta(minutes=200), last_seq=4, settings={}) is False  # 沒有新判定根
    nocmp = type("Spec", (), {"id": "p2", "problem": None, "compare": None})()
    assert sched.maybe_run(nocmp, t0, last_seq=9, settings={}) is False
    early = type("Spec", (), {"id": "p3", "problem": None,
                              "compare": {"start_utc": t0 + pd.Timedelta(days=1), "reference": "offline"}})()
    assert sched.maybe_run(early, t0, last_seq=9, settings={}) is False
    assert calls == ["p1", "p1"]


def test_real_ticket_with_paper_magic_is_only_reported_never_touched(tmp):
    rig = paper_rig(tmp)
    try:
        rig.run(3)
        t = rig.broker.manual_order("EURUSD", 0, 0.01, 20262001, "manual")
        rg.put(rig, P, [], engine="fx_next", risk_pct=1.0)              # 紙上目標：空倉
        rig.run(40)                                                     # 跨過一次定期對賬
        assert t in rig.broker.orders and rig.broker.sends == []        # 沒有被平
        assert PSID not in rig.gw.frozen
        assert [o["ticket"] for o in rig.gw.orphans] == [t]             # 按孤兒只報告
        assert rig.gw.risk_status()["holding"]["count"] == 0            # 也不計真帳戶額度
    finally:
        rig.close()


def _now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def test_menu_snapshot_shows_compare_status_in_plain_words(tmp_path, monkeypatch):
    from fx.operations import manager_snapshot as ms
    lane = tmp_path / "lane"
    (lane / "test-fxnext-h1sma-eurusd").mkdir(parents=True)
    (lane / "lane.json").write_text(json.dumps({"wall_clock": _now_iso(),
                                                "pipelines": ["test-fxnext-h1sma-eurusd"]}), encoding="utf-8")
    monkeypatch.setenv("FX_FXNEXT_LIVE_DIR", str(lane))
    monkeypatch.setenv("FX_LIVE_COMPARE_DIR", str(tmp_path / "cmp"))
    row = {"id": "fxnext-live", "detail": None}
    ms._enrich_fxnext(row)
    assert "尚未產生結果" in row["detail"]
    books, lane_rows, through, spread = _scenario()
    pc.compare(pipeline="test-fxnext-h1sma-eurusd", strategy_id=PSID, timeframe=TF, pip=0.0001, start=GO,
               now=pd.Timestamp("2026-11-30T07:00Z"), books=books, lane_exits=lane_rows, through_of=through,
               spread_at=spread, reference=[_ref("2026-11-30T01:01:00Z", exit_price=1.0780, reason="移動止蝕")],
               reference_meta={"kind": "offline"}, paper_fills=[],
               out_dir=pc.compare_dir("test-fxnext-h1sma-eurusd"))
    row = {"id": "fxnext-live", "detail": None}
    ms._enrich_fxnext(row)
    (c,) = row["paper_compare"]
    assert c["trades_compared"] == 1 and c["pass"] is False
    text = ms._service_detail(dict(row, state="ready"))
    assert "紙上對照：第 0 天，已比 1 筆、一致 1 筆" in text
    assert "/" not in text and "§" not in text and "json" not in text.lower()


# ── 代碼審查 12-01 第 2、14、15 條 ──────────────────────────
def _invalid_run(first_seq, start, n, through):
    out = []
    for k in range(n):
        t = pd.Timestamp(start) + pd.Timedelta(hours=k)
        out.append(_book(first_seq + k, t, None, status="invalid", reason="重算結果與已記交易 X 不同"))
        through[t] = t + pd.Timedelta(minutes=1)
    return out


def test_invalid_span_explanation_covers_only_the_span_it_was_written_for(tmp):
    """審查探針：無效段說明一次後段落長到 700 份、基準在那期間還有 15 筆 ⟹ 以前會 pass=True。"""
    books, lane_rows, through, _ = _scenario()
    ref = [_ref("2026-11-30T01:01:00Z", exit_price=1.0780, reason="移動止蝕")]
    r1 = _cmp(tmp, books + _invalid_run(7, "2026-11-30T07:00Z", 2, through), lane_rows, through, ref,
              "2026-11-30T10:00:00Z")
    (m,) = [m for m in r1["mismatches"] if m["check"] == "book"]
    assert m["id"] == "book:seq7-8" and not m["explained"]
    path = tmp / "cmp" / "explanations.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["items"]["book:seq7-8"]["explanation"] = "數據補洞一次"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    again = _cmp(tmp, books + _invalid_run(7, "2026-11-30T07:00Z", 2, through), lane_rows, through, ref,
                 "2026-11-30T11:00:00Z")
    assert all(m["explained"] for m in again["mismatches"] if m["check"] == "book")
    # 30 天後：無效段長到 700 份；基準在那期間又有 15 筆
    refs2 = ref + [_ref(str(pd.Timestamp("2026-12-02T01:01Z") + pd.Timedelta(days=d)),
                        exit_time=str(pd.Timestamp("2026-12-02T05:00Z") + pd.Timedelta(days=d))) for d in range(15)]
    r2 = _cmp(tmp, books + _invalid_run(7, "2026-11-30T07:00Z", 700, through), lane_rows, through, refs2,
              "2026-12-30T10:00:00Z")
    s = r2["summary"]
    spans = {m["id"]: m["explained"] for m in r2["mismatches"] if m["check"] == "book"}
    assert spans == {"book:seq7-8": True, "book:seq9-706": False}         # 延長的部分是新的一條、未說明
    assert s["after_horizon_mismatched"] == 15 and s["trades_compared"] == 1
    assert s["days_compared"] == 0 and s["days_elapsed"] == 30
    assert s["invalid_books"] == 700 and s["invalid_spans_unexplained"] == 1
    assert s["unexplained"] == 16 and s["pass"] is False
    # 說明了延長段之後，仍有 15 筆 lane 無效期間的基準交易未說明
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["items"]["book:seq9-706"]["explanation"] = "引擎改版重算不同"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    r3 = _cmp(tmp, books + _invalid_run(7, "2026-11-30T07:00Z", 700, through), lane_rows, through, refs2,
              "2026-12-30T11:00:00Z")
    assert r3["summary"]["invalid_spans_unexplained"] == 0 and r3["summary"]["unexplained"] == 15
    assert not r3["summary"]["pass"]


def test_explanation_binds_to_the_values_it_was_written_for(tmp):
    books, lane_rows, through, _ = _scenario()
    ref = _ref("2026-11-30T01:01:00Z", entry_price=1.0810, exit_price=1.0780, reason="移動止蝕")
    rep = _cmp(tmp, books, lane_rows, through, [ref], "2026-11-30T07:00:00Z")
    (m,) = rep["mismatches"]
    path = tmp / "cmp" / "explanations.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["items"][m["id"]]["explanation"] = "基準報價源不同，差 1 點"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    ok = _cmp(tmp, books, lane_rows, through, [ref], "2026-11-30T08:00:00Z")
    assert ok["mismatches"][0]["explained"] and ok["summary"]["unexplained"] == 0
    # 基準數值變了（同一筆、同一檢查項）⟹ 舊說明不再算數
    moved = dict(ref, entry_price=1.0850)
    stale = _cmp(tmp, books, lane_rows, through, [moved], "2026-11-30T09:00:00Z")
    (m2,) = stale["mismatches"]
    assert m2["id"] == m["id"] and m2["explanation_stale"] and not m2["explained"]
    assert stale["summary"]["unexplained"] == 1 and stale["summary"]["stale_explanations"] == 1
    # 改寫說明 ⟹ 綁定最近一次對照的數值
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["items"][m["id"]]["explanation"] = "基準報價源不同，差 5 點（已核對）"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    again = _cmp(tmp, books, lane_rows, through, [moved], "2026-11-30T10:00:00Z")
    assert again["mismatches"][0]["explained"] and again["summary"]["unexplained"] == 0


def test_reference_trades_after_last_valid_book_are_not_dropped(tmp):
    books, lane_rows, through, _ = _scenario()
    ref = _ref("2026-11-30T01:01:00Z", exit_price=1.0780, reason="移動止蝕")
    inv = _invalid_run(7, "2026-11-30T07:00Z", 3, through)              # 07:00–09:00 無效
    during = _ref("2026-11-30T08:01:00Z", exit_time="2026-11-30T08:30:00Z")
    later = _ref("2026-11-30T12:01:00Z", exit_time="2026-11-30T12:30:00Z")   # lane 還沒走到
    rep = _cmp(tmp, books + inv, lane_rows, through, [ref, during, later], "2026-11-30T13:00:00Z")
    s = rep["summary"]
    assert rep["through_utc"] == "2026-11-30T06:01:00+00:00"
    pres = {m["trade"]: m for m in rep["mismatches"] if m["check"] == "presence"}
    assert set(pres) == {pc.row_key(during["entry_time"], "long", 1)}
    assert pres[pc.row_key(during["entry_time"], "long", 1)]["category"] == "無法表達"
    assert s["after_horizon_mismatched"] == 1 and s["after_horizon_pending"] == 1
    assert s["trades_compared"] == 1 and s["open_not_compared"] == 0
    rows = [json.loads(x) for x in (tmp / "cmp" / "trades.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["key"] for r in rows if r["after_horizon"]} == {pc.row_key(during["entry_time"], "long", 1),
                                                                 pc.row_key(later["entry_time"], "long", 1)}


def test_same_main_leg_reappearing_keeps_both_trades(tmp):
    e = "2026-11-30T01:01:00Z"
    books = [_book(1, "2026-11-30T01:00", [_leg(e)]), _book(2, "2026-11-30T02:00", []),
             _book(3, "2026-11-30T03:00", [_leg(e, stop=1.0760)]), _book(4, "2026-11-30T04:00", [])]
    lane, _, _ = pc.lane_trades(books, GO)
    assert len(lane) == 2
    exits = sorted(str(t["exit_bar"]) for t in lane.values())
    assert exits == ["2026-11-30 02:00:00+00:00", "2026-11-30 04:00:00+00:00"]
    assert sorted(t["stops"][-1] for t in lane.values()) == [1.0750, 1.0760]


def test_paper_fill_outside_spread_plus_allowance_is_an_execution_mismatch(tmp):
    books, lane_rows, through, _ = _scenario()
    ref = _ref("2026-11-30T01:01:00Z", exit_price=1.0780, reason="移動止蝕")
    lid = books[0]["positions"][0]["leg_id"]
    q = {"bid": 1.0829, "ask": 1.0830}
    paper = [{"op": "open", "leg_id": lid, "price": 1.0830, "side": "long", "quote": q, "signal_price": 1.0800},
             {"op": "sl", "leg_id": lid, "price": 1.0781, "side": "long", "quote": {"bid": 1.0781, "ask": 1.0782}}]
    rep = _cmp(tmp, books, lane_rows, through, [ref], "2026-11-30T07:00:00Z", paper=paper)
    (m,) = rep["mismatches"]
    assert m["check"] == "exec_entry" and m["category"] == "執行偏差" and not m["explained"]
    assert rep["summary"]["by_category"]["執行偏差"] == 1 and rep["summary"]["unexplained"] == 1
    row = json.loads((tmp / "cmp" / "trades.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["checks"]["exec_exit"]["ok"] is True                    # 出場差 1 點 ≤ 點差 1 點＋容差 2 點


def test_stop_moved_intrabar_between_books_is_an_execution_path_mismatch(tmp):
    """引擎在兩份目標之間把止損移到保本並在那裡出場；最後一份目標的止損仍是 1.0750（券商端看不到那次移動）。"""
    e = "2026-11-30T01:01:00Z"
    books = [_book(1, "2026-11-30T01:00", [_leg(e)]), _book(2, "2026-11-30T02:00", [_leg(e)]),
             _book(3, "2026-11-30T03:00", [])]
    lane_rows = {pc.row_key(pd.Timestamp(e), "long", 1): {"exit_time": pd.Timestamp("2026-11-30T02:40:00Z"),
                                                            "exit_price": 1.0800, "exit_reasons": ["保本止蝕"]}}
    _, _, through, _ = _scenario()
    ref = _ref(e, exit_time="2026-11-30T02:40:00Z", exit_price=1.0800, reason="保本止蝕")
    rep = _cmp(tmp, books, lane_rows, through, [ref], "2026-11-30T07:00:00Z")
    (m,) = rep["mismatches"]
    assert m["check"] == "exit_path" and m["category"] == "執行偏差" and "盤中移動" in m["detail"]
    # 跳空越過止損（出場價較差）：券商端同樣會發生，不算
    lane_rows[pc.row_key(pd.Timestamp(e), "long", 1)].update(exit_price=1.0740, exit_reasons=["止蝕"])
    gap = _cmp(tmp, books, lane_rows, through, [dict(ref, exit_price=1.0740, exit_reasons=["止蝕"])],
               "2026-11-30T08:00:00Z")
    assert not [m for m in gap["mismatches"] if m["check"] == "exit_path"]


def test_scheduler_runs_compare_in_background_without_overlap(tmp_path, monkeypatch):
    import threading
    gate, started, calls = threading.Event(), threading.Event(), []

    def slow(spec, settings=None):
        calls.append(spec.id)
        started.set()
        assert gate.wait(10)
    monkeypatch.setattr(pc, "run_pipeline", slow)
    monkeypatch.setattr(pc, "compare_dir", lambda pid, settings=None: tmp_path / pid)
    mk = lambda pid: type("Spec", (), {"id": pid, "problem": None,                      # noqa: E731
                                       "compare": {"start_utc": GO, "reference": "offline"}})()
    sched = pc.Scheduler()
    t0 = pd.Timestamp("2026-11-30T03:00:00Z")
    assert sched.maybe_run(mk("p1"), t0, last_seq=3, settings={}) is True    # 立刻返回，對照仍在跑
    assert started.wait(5) and sched.busy
    # 上一個沒跑完：同一條、別條都不排（不重疊）
    assert sched.maybe_run(mk("p1"), t0 + pd.Timedelta(hours=2), last_seq=9, settings={}) is False
    assert sched.maybe_run(mk("p2"), t0, last_seq=9, settings={}) is False
    gate.set()
    assert sched.wait(10) and not sched.busy
    assert sched.maybe_run(mk("p2"), t0, last_seq=9, settings={}) is True
    assert sched.wait(10) and calls == ["p1", "p2"]
