"""掛單、分批止盈、加倉的表達（單元）：引擎狀態 → 目標持倉單 → 補差 → 風控 → 紙上帳 → 逐筆對照。

工作端 evaluate 結果用手寫字典（欄位同 fx_next_live_worker.py）；端到端（真引擎、真 lane、逐分鐘重放對離線回測）
見 test_fx_next_pending_e2e.py（slow），網關＋模擬券商見 test_live_pending_tranche_gateway.py。
"""
import json

import pandas as pd
import pytest

from fx.data import config
from fx.live.diff import plan
from fx.live.fx_next_map import aligned, build_book, order_leg_id
from fx.live.fx_next_registry import FxNextPipelineSpec, sha256_file
from fx.live.paper import PaperBook
from fx.live.paper_compare import lane_trades
from fx.live.risk_gate import evaluate, parse_risk
from fx.live.target_book import TargetBookError, intent_sha256, validate

M = lambda s: int(pd.Timestamp(s).timestamp() // 60)  # noqa: E731
RULE = config.ROOT / "config" / "fx_next_rules" / "golden_synth_h1_sma_eurusd.yaml"
SYM = config.symbols()["EURUSD"]
SI = {"EURUSD": {"sym": "EURUSD", "digits": 5, "point": 0.00001, "bid": 1.1000, "ask": 1.1001, "lot_step": 0.01,
                 "lot_min": 0.01, "lot_max": 50.0}}
MAP = {"EURUSD": "EURUSD"}


def _spec(**kw):
    base = dict(id="test-unit", test=True, strategy="unit_rule", rule=RULE, rule_sha256=sha256_file(RULE),
                version="GOLDEN_SYNTH_H1_SMA-BASE", symbol="EURUSD", source="unit-src", timeframe="H1",
                go_live=pd.Timestamp("2025-12-07T22:00:00Z"), warmup_days=3, risk_pct=1.0,
                upstream_revision="a" * 40, lock_sha256="b" * 64)
    base.update(kw)
    return FxNextPipelineSpec(**base)


def _fill(sd="0.002", targets=(("target_r", 0, "1.0", "0.003"),), tfs=()):
    return {"stop_distance": sd, "targets": [{"kind": k, "index": i, "fraction": f, "distance": d}
                                             for k, i, f, d in targets], "atr_timeframes": list(tfs)}


def _order(side="long", price=1.105, fill=None, **kw):
    o = {"side": side, "type": "stop", "price": price, "basis_min": M("2025-12-08T00:00Z"),
         "active_from": M("2025-12-08T00:00Z"), "cancel_from": M("2025-12-08T20:00Z"), "oco": True,
         "fill": fill or _fill()}
    o.update(kw)
    return o


def _pos(**kw):
    p = {"side": "long", "entry_min": M("2025-12-08T10:00Z"), "entry_price": "1.1", "stop": "1.098",
         "initial_stop": "1.098", "one_r": "0.002", "remaining": "1", "seq": 1, "concurrency": 1, "no_stop": False,
         "pyr_size": "1.0", "exits_done": 0, "pyramid_add_pending": False, "legs": [],
         "targets": [{"kind": "target_r", "index": 0, "fraction": "1.0", "trigger": "1.103"}],
         "exit_targets": [{"kind": "target_r", "index": 0, "fraction": "1.0"}], "done": [],
         "origin": {"kind": "market"}}
    p.update(kw)
    return p


def _ev(**kw):
    e = {"positions": [], "pending": [], "stop_close_confirm": False, "engine_gap": False, "expr_errors": {},
         "entry_orders": [], "entry_orders_unmappable": None, "plan_error": None, "through": M("2025-12-08T11:00Z")}
    e.update(kw)
    return e


def _book(ev, seq=1, as_of="2025-12-08T11:00Z", tf="H1"):
    return build_book(ev, spec=_spec(timeframe=tf), symbol_spec=SYM, seq=seq, as_of_bar=pd.Timestamp(as_of),
                      valid_until=pd.Timestamp(as_of) + pd.Timedelta(hours=1), recorded_at=pd.Timestamp.now(tz="UTC"),
                      engine_version="fx-next@x", fingerprint=None)[0]


# ── 對應：掛單 ─────────────────────────────────────────
def test_entry_order_maps_to_anchored_pending_leg_with_expiry_and_oco():
    book = _book(_ev(entry_orders=[_order(), _order(side="short", price=1.095)]))
    assert book["status"] == "ok" and book["positions"] == []
    a, b = book["pending"]
    assert a["leg_id"] == order_leg_id(M("2025-12-08T00:00Z"), "long") == "20251208T0000Z-L-o"
    assert a["type"] == "stop" and a["price"] == 1.105
    assert a["stop"] == pytest.approx(1.103) and a["target"] == pytest.approx(1.108)
    assert a["expiry"] == {"expire_at": "2025-12-08T20:00:00+00:00", "bars_left": None}
    assert a["risk_basis"]["anchor"] == {"stop_distance": 0.002, "target_distance": 0.003}
    assert a["risk_basis"]["oco"] is True and "active_from" not in a["risk_basis"]
    assert b["stop"] == pytest.approx(1.097) and b["target"] == pytest.approx(1.092)


def test_entry_order_not_yet_active_carries_active_from():
    book = _book(_ev(entry_orders=[_order(active_from=M("2025-12-08T13:00Z"))]))
    assert book["pending"][0]["risk_basis"]["active_from"] == "2025-12-08T13:00:00+00:00"


def test_filled_order_keeps_leg_id_and_anchor_until_stop_moves():
    origin = {"kind": "level", "basis_min": M("2025-12-08T00:00Z")}
    filled = _pos(entry_price="1.1052", stop="1.1032", initial_stop="1.1032", origin=origin,
                  targets=[{"kind": "target_r", "index": 0, "fraction": "1.0", "trigger": "1.1082"}])
    (leg,) = _book(_ev(positions=[filled]))["positions"]
    assert leg["leg_id"] == "20251208T0000Z-L-o"                     # 與掛單時同一個 leg
    assert leg["risk_basis"]["anchor"] == {"stop_distance": pytest.approx(0.002), "target_distance": pytest.approx(0.003)}
    moved = dict(filled, stop="1.1052")                               # 保本 ⟹ 止損改用引擎的絕對價
    (leg,) = _book(_ev(positions=[moved]))["positions"]
    assert leg["risk_basis"]["anchor"] == {"stop_distance": None, "target_distance": pytest.approx(0.003)}
    market = _pos()                                                   # 市價入場：沒有 anchor（舊行為）
    assert "anchor" not in _book(_ev(positions=[market]))["positions"][0]["risk_basis"]


@pytest.mark.parametrize("ev, text", [
    (_ev(entry_orders=[_order(fill={"unsupported": "止蝕類型 swing 要在成交那一分鐘才算得出"})]), "swing"),
    (_ev(entry_orders=[_order(fill=_fill(tfs=["M15"]))]), "不對齊"),
    (_ev(entry_orders_unmappable="掛單入場用了附加條件（filters）在觸價那一分鐘求值，券商掛單表達不了"), "附加條件"),
    (_ev(plan_error="KeyError: x"), "讀取掛單"),
    (_ev(entry_orders=[_order(fill=_fill(targets=(("target_r", 0, "1.0", "0.003"),
                                                  ("target_distance", 1, "1.0", "0.004"))))]), "全平止盈"),
    (_ev(pending=[{"side": "long", "price": "1.2"}], entry_orders=None), "掛單"),
])
def test_unexpressible_pending_stays_invalid_with_reason(ev, text):
    if ev.get("entry_orders") is None:
        ev.pop("entry_orders")
    book = _book(ev)
    assert book["status"] == "invalid" and text in book["invalid_reason"], book["invalid_reason"]
    assert book["positions"] is None and book["pending"] is None


def test_engine_would_reject_fill_so_order_is_not_placed():
    book = _book(_ev(entry_orders=[_order(fill={"skip": "盈虧比不足（引擎不入場）"}), _order(side="short", price=1.095)]))
    assert [leg["side"] for leg in book["pending"]] == ["short"]


def test_atr_alignment_rule():
    assert aligned("H1", "H1") and aligned("H4", "H1") and aligned("D1", "H1") and aligned("D1", "M15")
    assert not aligned("M15", "H1") and not aligned("D1", "H4") and not aligned("H4", "D1") and aligned("D1", "D1")


# ── 對應：分批止盈 ─────────────────────────────────────
PARTIAL = [{"kind": "partial", "index": 0, "fraction": "0.5"}, {"kind": "target_r", "index": 1, "fraction": "1.0"}]


def test_partial_targets_split_into_tranches_with_own_tp():
    p = _pos(exit_targets=PARTIAL, targets=[{"kind": "partial", "index": 0, "fraction": "0.5", "trigger": "1.102"},
                                            {"kind": "target_r", "index": 1, "fraction": "1.0", "trigger": "1.106"}])
    x0, r = _book(_ev(positions=[p]))["positions"]
    assert (x0["leg_id"], r["leg_id"]) == ("20251208T1000Z-L-1:x0", "20251208T1000Z-L-1:r")
    assert (x0["target"], r["target"]) == (1.102, 1.106) and x0["stop"] == r["stop"] == 1.098
    assert x0["risk_basis"]["tranche"] == {"group": "20251208T1000Z-L-1", "fraction": 0.5, "index": 0}
    assert r["risk_basis"]["tranche"] == {"group": "20251208T1000Z-L-1", "fraction": 0.5, "index": None}
    assert x0["risk_basis"]["remaining_fraction"] == r["risk_basis"]["remaining_fraction"] == 1.0
    done = _pos(exit_targets=PARTIAL, remaining="0.5", done=[0], stop="1.1",
                targets=[{"kind": "target_r", "index": 1, "fraction": "1.0", "trigger": "1.106"}])
    (r2,) = _book(_ev(positions=[done]))["positions"]
    assert r2["leg_id"] == r["leg_id"] and r2["stop"] == 1.1                # 止損移動套到餘下的段


def test_tranche_tp_is_capped_by_a_nearer_full_target():
    p = _pos(exit_targets=PARTIAL, targets=[{"kind": "partial", "index": 0, "fraction": "0.5", "trigger": "1.108"},
                                            {"kind": "target_r", "index": 1, "fraction": "1.0", "trigger": "1.104"}])
    x0, r = _book(_ev(positions=[p]))["positions"]
    assert x0["target"] == r["target"] == 1.104


@pytest.mark.parametrize("pos, text", [
    (_pos(exit_targets=[{"kind": "partial", "index": 0, "fraction": "0.7"},
                        {"kind": "partial", "index": 1, "fraction": "0.6"}]), "超過 1"),
    (_pos(exit_targets=PARTIAL, remaining="0.7"), "對不上"),
])
def test_inconsistent_partials_are_invalid(pos, text):
    book = _book(_ev(positions=[pos]))
    assert book["status"] == "invalid" and text in book["invalid_reason"]


def test_pending_order_with_partial_becomes_tranche_pending_legs():
    fill = _fill(targets=(("partial", 0, "0.5", "0.002"), ("target_r", 1, "1.0", "0.004")))
    x0, r = _book(_ev(entry_orders=[_order(fill=fill)]))["pending"]
    assert (x0["leg_id"], r["leg_id"]) == ("20251208T0000Z-L-o:x0", "20251208T0000Z-L-o:r")
    assert x0["target"] == pytest.approx(1.107) and r["target"] == pytest.approx(1.109)
    assert x0["risk_basis"]["anchor"]["target_distance"] == pytest.approx(0.002)


# ── 對應：加倉 ─────────────────────────────────────────
def _next(**kw):
    n = {"mode": "stop_order", "seq": 2, "price": "1.102", "est_price": "1.102", "size": "1.0", "stop_mode": "own",
         "expire_min": M("2025-12-12T22:00Z"), "best_stop": "1.098", "fill": _fill(sd="0.0015", targets=())}
    n.update(kw)
    return n


def test_pyramid_stop_order_adds_are_pending_legs_with_parent():
    p = _pos(pyramid_next=[_next(), _next(seq=3, price="1.104", est_price="1.104")])
    book = _book(_ev(positions=[p]))
    a, b = book["pending"]
    assert (a["leg_id"], b["leg_id"]) == ("20251208T1000Z-L-1.p2", "20251208T1000Z-L-1.p3")
    assert a["risk_basis"]["parent"] == "20251208T1000Z-L-1" and a["stop"] == pytest.approx(1.1005)
    assert a["expiry"]["expire_at"] == "2025-12-12T22:00:00+00:00" and a["target"] is None
    filled = _pos(legs=[_pos(entry_min=M("2025-12-08T10:30Z"), entry_price="1.102", stop="1.1005",
                             initial_stop="1.1005", seq=2, origin={"kind": "pyramid_stop_order"}, targets=[],
                             exit_targets=[])])
    leg = _book(_ev(positions=[filled]))["positions"][1]
    assert leg["leg_id"] == "20251208T1000Z-L-1.p2" and leg["risk_basis"]["anchor"]["stop_distance"] == pytest.approx(0.0015)


def test_pyramid_unified_uses_group_stop_when_better_and_skip_stops_the_chain():
    p = _pos(pyramid_next=[_next(stop_mode="unified", best_stop="1.101"), _next(seq=3, fill={"skip": "上限"}),
                           _next(seq=4)])
    (a,) = _book(_ev(positions=[p]))["pending"]
    assert a["stop"] == 1.101 and a["leg_id"].endswith(".p2")           # 第 3 次引擎不加 ⟹ 第 4 次也不列
    assert "anchor" not in a["risk_basis"]                            # 取全組止損 ⟹ 絕對價、沒有目標距離


def test_pyramid_next_open_is_an_entering_position():
    p = _pos(pyramid_add_pending=True, pyramid_next=[_next(mode="next_open", price=None, est_price="1.1021")])
    book = _book(_ev(positions=[p]))
    leg = book["positions"][1]
    assert leg["state"] == "entering" and leg["leg_id"].endswith(".p2") and leg["risk_basis"]["parent"]
    assert leg["stop"] == pytest.approx(1.1006) and book["pending"] == []


# ── 目標持倉單格式 ─────────────────────────────────────
def test_optional_keys_validated_and_books_without_them_hash_unchanged():
    plain = _book(_ev(positions=[_pos()]))
    raw = json.loads(json.dumps(plain))
    assert set(raw["positions"][0]["risk_basis"]) == {"size_factor", "entry_lots", "remaining_fraction",
                                                       "entry_stop_distance_pips", "stop_distance_pips"}
    assert intent_sha256(raw) == plain["intent_sha256"]
    bad = json.loads(json.dumps(_book(_ev(entry_orders=[_order()]))))
    for mutate, text in ((lambda rb: rb.update(anchor={"stop_distance": None, "target_distance": None}), "至少"),
                         (lambda rb: rb.update(anchor={"stop_distance": -1, "target_distance": None}), "正數"),
                         (lambda rb: rb.update(oco="yes"), "oco"),
                         (lambda rb: rb.update(active_from="soon"), "active_from"),
                         (lambda rb: rb.update(tranche={"group": "g", "fraction": 1.5, "index": 0}), "fraction"),
                         (lambda rb: rb.update(unknown=1), "未知欄位")):
        b = json.loads(json.dumps(bad))
        mutate(b["pending"][0]["risk_basis"])
        b["intent_sha256"] = intent_sha256(b)
        with pytest.raises(TargetBookError, match=text):
            validate(b)


# ── 補差 ───────────────────────────────────────────────
def _target(positions=(), pending=(), engine="fx_next"):
    return {"engine": engine, "positions": list(positions), "pending": list(pending)}


def _pl(lid, side="long", **rb):
    return {"leg_id": lid, "symbol": "EURUSD", "side": side, "type": "stop", "price": 1.1010, "lots": None,
            "stop": 1.0990, "target": 1.1040, "expiry": {"expire_at": None, "bars_left": None}, "order_ref": None,
            "risk_basis": {"size_factor": 1.0, "stop_distance_pips": 20.0,
                           "anchor": {"stop_distance": 0.002, "target_distance": 0.003}, **rb}}


def _cur(kind="pending", price=1.1010, sl=1.0990, tp=1.1040, **kw):
    c = {"ticket": 7, "kind": kind, "sym": "EURUSD", "side": "long", "otype": 4 if kind == "pending" else 0,
         "lots": 1.0, "price": price, "sl": sl, "tp": tp, "base": 1.0,
         "anchor": {"stop_distance": 0.002, "target_distance": 0.003}}
    c.update(kw)
    return c


def test_filled_pending_is_reanchored_to_actual_fill_even_when_widening_and_frozen():
    acts, notes = plan(_target(pending=[_pl("P")]), {"P": _cur("position", price=1.1004)}, set(), SI, MAP, 1.0,
                       frozen=True)
    (a,) = acts
    assert a["action"] == "reanchor" and a["op"] == "modify" and a["risk"] == "reanchor"
    assert (a["sl"], a["tp"]) == (1.0984, 1.1034)
    assert a["reanchor"]["fill"] == 1.1004 and a["reanchor"]["from_sl"] == 1.0990
    assert any("重錨" in n for n in notes)
    acts, _ = plan(_target(pending=[_pl("P")]), {"P": _cur("position", price=1.1004, sl=1.0984, tp=1.1034)}, set(),
                   SI, MAP, 1.0, frozen=False)
    assert acts == []                                                 # 已重錨：冪等


def test_reanchor_with_changed_distance_is_an_ordinary_modify():
    cur = _cur("position", price=1.1004, anchor={"stop_distance": 0.0015, "target_distance": 0.003})
    (a,) = plan(_target(pending=[_pl("P")]), {"P": cur}, set(), SI, MAP, 1.0, frozen=False)[0]
    assert a["action"] == "modify" and a["risk"] == "widen"


def test_crossed_anchored_pending_opens_at_market_with_quote_relative_stops():
    leg = _pl("P", oco=True)
    leg["price"] = 1.1000                                              # 賣價 1.1001 已越過買入停損價
    (a,) = plan(_target(pending=[leg]), {}, set(), SI, MAP, 1.0, frozen=False)[0]
    assert a["action"] == "open" and a["leg_id"] == "P" and (a["sl"], a["tp"]) == (1.0981, 1.1031)


def test_oco_fill_drops_the_other_order_and_expiry_and_active_from_apply_to_fx_next():
    legs = {"L": _cur("position", price=1.1010, sl=1.099, tp=1.104), "S": _cur(ticket=8, side="short", otype=5)}
    acts, _ = plan(_target(pending=[_pl("L", oco=True), _pl("S", side="short", oco=True)]), legs, set(), SI, MAP,
                   1.0, frozen=False)
    assert [(a["action"], a["leg_id"]) for a in acts] == [("delete", "S")]
    exp = _pl("E")
    exp["expiry"]["expire_at"] = "2025-12-08T20:00:00+00:00"
    now = pd.Timestamp("2025-12-08T20:00:01Z").timestamp()
    acts, _ = plan(_target(pending=[exp]), {"E": _cur()}, set(), SI, MAP, 1.0, frozen=False, now=now)
    assert [(a["action"], a["leg_id"]) for a in acts] == [("delete", "E")]
    acts, _ = plan(_target(pending=[exp], engine="native"), {"E": _cur()}, set(), SI, MAP, 1.0, frozen=False, now=now)
    assert acts == []                                                 # 我方引擎的掛單不由網關按到期撤
    late = _pl("A", active_from="2025-12-08T21:00:00+00:00")
    acts, notes = plan(_target(pending=[late]), {}, set(), SI, MAP, 1.0, frozen=False, now=now)
    assert acts == [] and any("先不掛" in n for n in notes)


def test_parent_gone_drops_pending_add_and_closes_filled_add():
    add_p = _pl("M.p3", parent="M")
    add_pos = {"leg_id": "M.p2", "symbol": "EURUSD", "side": "long", "state": "open", "lots": None, "stop": 1.099,
               "target": None, "entry_time": "2025-12-08T10:30:00+00:00", "entry_price": 1.102,
               "risk_basis": {"size_factor": 1.0, "entry_lots": None, "remaining_fraction": 1.0,
                              "entry_stop_distance_pips": 15.0, "stop_distance_pips": 15.0, "parent": "M"}}
    legs = {"M.p2": _cur("position", price=1.102, sl=1.099, tp=0.0, anchor=None), "M.p3": _cur(ticket=9)}
    acts, notes = plan(_target(positions=[add_pos], pending=[add_p]), legs, {"M:x0", "M:r"}, SI, MAP, 1.0,
                       frozen=False)
    assert sorted((a["action"], a["leg_id"]) for a in acts) == [("close", "M.p2"), ("delete", "M.p3")]
    acts, _ = plan(_target(positions=[add_pos], pending=[add_p]), {**legs, "M:r": _cur("position", ticket=3)},
                   {"M:x0"}, SI, MAP, 1.0, frozen=False)
    assert not [a for a in acts if a["leg_id"].startswith("M.p")]   # 主倉還有一段在 ⟹ 照常


def _tr(lid, frac, index, tp):
    return {"leg_id": lid, "symbol": "EURUSD", "side": "long", "state": "entering", "lots": None, "stop": 1.098,
            "target": tp, "entry_time": None, "entry_price": None,
            "risk_basis": {"size_factor": 1.0, "entry_lots": None, "remaining_fraction": 1.0,
                           "entry_stop_distance_pips": None, "stop_distance_pips": None,
                           "tranche": {"group": "G", "fraction": frac, "index": index}}}


def test_tranches_sized_as_one_position_and_fail_closed_below_min_lot():
    legs = [_tr("G:x0", 0.3, 0, 1.102), _tr("G:r", 0.7, None, None)]
    acts, _ = plan(_target(positions=legs), {}, set(), SI, MAP, 0.1, frozen=False)
    assert [(a["leg_id"], a["lots"], a["group"], a["group_lots"]) for a in acts] == [
        ("G:x0", 0.03, "G", 0.1), ("G:r", 0.07, "G", 0.1)]
    acts, notes = plan(_target(positions=legs), {}, set(), SI, MAP, 0.02, frozen=False)
    assert acts == [] and any("整筆不開" in n and "不併段" in n for n in notes)
    # 一段已開：另一段照自己的手數補開，整筆合計只剩未開的那段
    acts, _ = plan(_target(positions=legs), {"G:x0": _cur("position", lots=0.03, base=0.03, anchor=None,
                                                         sl=1.098, tp=1.102)}, set(), SI, MAP, 0.1, frozen=False)
    assert [(a["leg_id"], a["lots"], a["group_lots"]) for a in acts] == [("G:r", 0.07, 0.07)]


# ── 風控：分批整筆 ─────────────────────────────────────
def _inp(items, intent_group=None, lots=0.1, fracs=None):
    cfg = parse_risk(None).normalized()
    from fx.live.risk_gate import digest
    sizing = None
    if fracs is not None:
        sizing = {"mode": "fixed", "fixed_lots": 0.1, "size_factor": 1.0, "lot_step": 0.01, "lot_min": 0.01,
                  "lot_max": 50.0, "max_lots": None, "frac": fracs[0], "tranche_fracs": fracs}
    return {"v": 2, "cfg": cfg, "cfg_hash": digest(cfg), "sizing": sizing,
            "intent": {"symbol": "EURUSD", "direction": "long", "price": 1.1, "stop": 1.098, "lots": lots,
                       **({"group": intent_group} if intent_group else {})},
            "account": {"currency": "USD", "equity": 100000.0, "balance": 100000.0, "day_start_equity": 100000.0,
                        "drawdown_ref": 100000.0, "halted": False, "daily_locked": False},
            "items": items, "quotes": {"EURUSD": {"bid": 1.1, "ask": 1.1001}},
            "specs": {"EURUSD": dict(SYM, quote_currency="USD")},
            "market": {"decision_ns": 10**18, "recv_ns": 10**18, "book_age_s": 0.1},
            "strategy": {"id": "s", "engine": None, "breaker": None, "stats": {}},
            "system": {"realized": {}, "day_system": None, "day_equity": None, "peak": None, "peak_equity": None}}


def test_risk_counts_a_tranche_group_once_and_checks_group_sizing():
    it = {"sym": "EURUSD", "side": "long", "kind": "position", "lots": 0.03, "entry": 1.1, "sl": 1.098,
          "mark": 1.1, "owner": "s"}
    three = [dict(it, ref=f"#{n}") for n in range(3)]
    full = evaluate(_inp(three + [dict(it, ref="#9", group="s/G")]))
    assert not full["accepted"] and "max_positions" in full["reasons"]     # 4 個倉位 + 1 > 4
    same = evaluate(_inp(three + [dict(it, ref="#9", group="s/G")], intent_group="s/G", lots=0.07))
    assert "max_positions" not in same["reasons"]                          # 同組第二段：不另佔名額
    ok = evaluate(_inp([], intent_group="s/G", lots=0.1, fracs=[0.3, 0.7]))
    assert ok["accepted"], ok
    bad = evaluate(_inp([], intent_group="s/G", lots=0.09, fracs=[0.3, 0.7]))
    assert "sizing_mismatch" in bad["reasons"]


# ── 紙上帳 ─────────────────────────────────────────────
def test_paper_book_reanchor_and_group_on_closed_segments():
    pb = PaperBook(parse_risk(None))
    base = {"sym": "EURUSD", "side": "long", "type": 0, "lots": 0.05, "magic": 1, "server_time": 100}
    pb.apply("s", {**base, "op": "open", "leg_id": "G:x0", "ticket": 900000001, "price": 1.1, "sl": 1.098, "tp": 1.102,
                   "group": "G", "anchor": {"stop_distance": 0.002, "target_distance": 0.002}}, 1.0)
    pb.apply("s", {**base, "op": "reanchor", "leg_id": "G:x0", "sl": 1.0981, "tp": 1.1021, "order_price": 0.0}, 2.0)
    leg = pb.legs["s"]["G:x0"]
    assert (leg["sl"], leg["tp"], leg["group"]) == (1.0981, 1.1021, "G")
    pb.apply("s", {**base, "op": "tp", "leg_id": "G:x0", "price": 1.1021}, 3.0)
    assert pb.closed[-1]["group"] == "s/G" and "G:x0" in pb.retired["s"]


# ── 逐筆對照：分批併回一筆、加倉計次、掛單不算交易 ──────────────
def test_lane_trades_merge_tranches_and_count_adds():
    spec = _spec()

    def book(seq, as_of, ev):
        return _book(ev, seq=seq, as_of=as_of)
    p = _pos(exit_targets=PARTIAL, targets=[{"kind": "partial", "index": 0, "fraction": "0.5", "trigger": "1.102"},
                                            {"kind": "target_r", "index": 1, "fraction": "1.0", "trigger": "1.106"}])
    leg2 = _pos(entry_min=M("2025-12-08T10:30Z"), entry_price="1.102", seq=2, targets=[], exit_targets=[],
                origin={"kind": "pyramid_stop_order"})
    books = [book(1, "2025-12-08T10:00Z", _ev(entry_orders=[_order()])),
             book(2, "2025-12-08T11:00Z", _ev(positions=[p])),
             book(3, "2025-12-08T12:00Z", _ev(positions=[dict(p, legs=[leg2])])),
             book(4, "2025-12-08T13:00Z", _ev(positions=[dict(p, remaining="0.5", done=[0], legs=[leg2],
                                                              targets=[p["targets"][1]])])),
             book(5, "2025-12-08T14:00Z", _ev())]
    trades, invalid, _ = lane_trades(books, spec.go_live)
    assert invalid == [] and list(trades) == ["20251208T1000Z-L-1"]
    tr = trades["20251208T1000Z-L-1"]
    assert tr["pyramid"] == {"20251208T1000Z-L-1.p2"} and tr["fractions"] == [1.0, 0.5]
    assert tr["targets"] == [1.106] and tr["exit_bar"] == pd.Timestamp("2025-12-08T14:00Z")
