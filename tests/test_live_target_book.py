"""目標持倉單（實盤並軌 P1）：格式校驗、由真引擎快照推導、影子 lane 輸出口。"""
import copy
import hashlib
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

from fx.backtest import CancelOrder, Close, Modify, Open, PlaceOrder
from fx.bridge.livestore import LiveStore
from fx.data import config as data_config
from fx.live.recorder import TargetRecorder, decision_bars, targets_root
from fx.live.target_book import (TargetBookError, decode_book, derive_native, encode_book, intent_sha256,
                                 validate)
from fx.shadow.execution import ForwardExecution
from fx.shadow.journal import encode
from fx.shadow.runner import Pipeline, reconcile, register
from fx.backtest import CostModel, Sizing

from conftest import SPEC
from test_bt_fills import Script, m1
from test_shadow import frozen_strategy

H = "a" * 64
START = pd.Timestamp("2024-07-10T10:00:00Z")
U = lambda s: pd.Timestamp(f"2024-07-10 {s}", tz="UTC")  # noqa: E731


def cfg(spec=None, lots=0.1, mode="fixed"):
    return {"id": "unit-pipe", "strategy": "unit_strategy", "version": 2, "symbol": "EURUSD", "timeframe": "M1",
            "start": START, "spec": dict(spec or SPEC), "cost": {}, "initial_balance": 10000.0,
            "sizing": {"mode": mode, "lots": lots, "risk_pct": 1.0},
            "deps_sha256": H, "code_sha256": "b" * 64, "sheet_sha256": "c" * 64}


def run_to(plan, n, *, data=None, **kw):
    """真引擎：ForwardExecution 跑前 n 根 M1，返回快照。判定週期 M1 ⟹ 最後一根收盤的判定留下 pending。"""
    c = cfg(**kw)
    ex = ForwardExecution(c, Script(plan))
    d = (m1(n=30) if data is None else data).copy()
    d["time"] = pd.to_datetime(d["time"], utc=True).dt.as_unit("ns")    # 影子賬本的行情是 ns（Journal._market）
    ex.advance(d.iloc[:n].reset_index(drop=True))
    return c, ex.snapshot(), d.iloc[n - 1]["time"] + pd.Timedelta(minutes=1)


def book_for(plan, n, **kw):
    c, snap, as_of = run_to(plan, n, **kw)
    return derive_native(snap, c, seq=1, as_of_bar=as_of, valid_until=as_of + pd.Timedelta(minutes=1),
                         recorded_at=as_of), snap


# ── 推導：每種快照形態 ──────────────────────────────────
def test_flat_book_is_empty_and_valid():
    b, snap = book_for({}, 5)
    assert b["status"] == "ok" and b["positions"] == [] and b["pending"] == []
    assert b["strategy_id"] == "unit_strategy:v2" and b["engine"] == "native" and b["engine_version"] == H
    assert b["shadow"]["n_decisions"] == snap["n_decisions"] == 5
    validate(b)


def test_pending_open_becomes_entering_leg_and_keeps_leg_id_after_fill():
    plan = {U("10:03"): Open("long", stop=1.0950, target=1.1100)}
    b, snap = book_for(plan, 3)
    assert snap["pending"]["kind"] == "open"
    (leg,) = b["positions"]
    assert leg["state"] == "entering" and leg["lots"] is None and leg["entry_price"] is None
    assert (leg["leg_id"], leg["side"], leg["stop"], leg["target"]) == ("t1", "long", 1.095, 1.11)
    filled, snap2 = book_for(plan, 4)
    assert snap2["pending"] is None and snap2["position"]["trade_id"] == 1
    (leg2,) = filled["positions"]
    assert leg2["state"] == "open" and leg2["leg_id"] == "t1" and leg2["lots"] == 0.1
    assert leg2["entry_price"] == snap2["position"]["entry_price"]
    assert leg2["risk_basis"]["remaining_fraction"] == 1.0
    assert leg2["risk_basis"]["entry_stop_distance_pips"] == pytest.approx((1.1002 - 1.095) / 1e-4)


def test_pending_modify_applies_new_stop_and_clear_target():
    plan = {U("10:03"): Open("long", stop=1.0950, target=1.1100), U("10:05"): Modify(stop=1.0980, clear_target=True)}
    b, snap = book_for(plan, 5)
    assert snap["pending"]["kind"] == "modify" and snap["position"]["stop"] == 1.095
    (leg,) = b["positions"]
    assert leg["stop"] == 1.098 and leg["target"] is None and leg["state"] == "open"
    after, snap2 = book_for(plan, 6)
    assert snap2["position"]["stop"] == 1.098 and snap2["position"]["target"] is None
    assert after["positions"] == b["positions"][:1] or after["positions"][0]["stop"] == leg["stop"]
    assert after["intent_sha256"] == b["intent_sha256"]     # 兌現後意圖不變


def test_pending_modify_only_target():
    plan = {U("10:03"): Open("short", stop=1.1050), U("10:05"): Modify(target=1.0900)}
    b, _ = book_for(plan, 5)
    assert b["positions"][0]["target"] == 1.09 and b["positions"][0]["stop"] == 1.105


def test_pending_full_close_removes_the_leg():
    plan = {U("10:03"): Open("long", stop=1.0950), U("10:05"): Close("flat")}
    b, snap = book_for(plan, 5)
    assert snap["pending"]["kind"] == "close" and b["positions"] == []
    after, snap2 = book_for(plan, 6)
    assert snap2["position"] is None and after["positions"] == []
    assert after["intent_sha256"] == b["intent_sha256"]


@pytest.mark.parametrize("lots,fraction,spec_over,expect", [
    (0.1, 0.5, {}, 0.05),                       # 正常分批
    (0.01, 0.5, {}, 0.01),                      # 平掉的不足最小手 ⟹ 引擎拒，部位不變
    (0.1, 0.6, {"min_lot": 0.05}, None),        # 剩下的不足最小手 ⟹ 整筆全平
])
def test_pending_partial_close_follows_engine_lot_rules(lots, fraction, spec_over, expect):
    spec = {**SPEC, **spec_over}
    plan = {U("10:03"): Open("long", stop=1.0950), U("10:05"): Close("p", fraction=fraction)}
    b, snap = book_for(plan, 5, lots=lots, spec=spec)
    assert snap["pending"]["kind"] == "close" and snap["pending"]["fraction"] == fraction
    after, snap2 = book_for(plan, 6, lots=lots, spec=spec)
    real = None if snap2["position"] is None else snap2["position"]["lots"]
    assert real == expect                                    # 引擎實際結果
    got = None if not b["positions"] else b["positions"][0]["lots"]
    assert got == expect                                     # 目標事先推導一致
    if expect is not None:
        assert b["positions"][0]["risk_basis"]["remaining_fraction"] == pytest.approx(expect / lots)
        assert after["positions"][0]["lots"] == expect


def test_place_order_then_resting_then_fill_share_one_leg():
    plan = {U("10:03"): PlaceOrder("stop", "long", price=1.1010, stop=1.0950, target=1.1100, expire_bars=20)}
    over = {8: (1.1000, 1.1020, 1.1000, 1.1015)}
    data = m1(over, n=30)
    b, snap = book_for(plan, 3, data=data)
    assert snap["pending"]["kind"] == "stop" and b["positions"] == []
    (o,) = b["pending"]
    assert (o["leg_id"], o["type"], o["side"], o["price"], o["order_ref"]) == ("t1", "stop", "long", 1.101, None)
    assert o["expiry"] == {"expire_at": None, "bars_left": 20} and o["lots"] is None
    assert o["risk_basis"]["stop_distance_pips"] == pytest.approx(60)
    resting, snap2 = book_for(plan, 5, data=data)
    assert snap2["pending"] is None and snap2["order"]["order_id"] == 1
    (o2,) = resting["pending"]
    assert o2["leg_id"] == "t1" and o2["order_ref"] == 1 and o2["expiry"]["bars_left"] == snap2["order"]["bars_left"]
    filled, snap3 = book_for(plan, 10, data=data)
    assert snap3["order"] is None and snap3["position"]["trade_id"] == 1
    assert filled["pending"] == [] and filled["positions"][0]["leg_id"] == "t1"


def test_place_order_expire_at_is_utc_iso():
    plan = {U("10:03"): PlaceOrder("limit", "short", price=1.1050, stop=1.1100,
                                    expire_at=pd.Timestamp("2024-07-10T12:00:00Z"))}
    b, _ = book_for(plan, 3)
    assert b["pending"][0]["expiry"] == {"expire_at": "2024-07-10T12:00:00+00:00", "bars_left": None}
    assert b["pending"][0]["type"] == "limit" and b["pending"][0]["target"] is None


def test_pending_cancel_removes_resting_order():
    plan = {U("10:03"): PlaceOrder("stop", "long", price=1.1200, stop=1.0950),
            U("10:06"): CancelOrder("nah")}
    b, snap = book_for(plan, 6)
    assert snap["pending"]["kind"] == "cancel" and snap["order"] is not None
    assert b["pending"] == [] and b["positions"] == []
    after, snap2 = book_for(plan, 7)
    assert snap2["order"] is None and after["pending"] == []


def test_pending_open_replaces_resting_order():
    plan = {U("10:03"): PlaceOrder("stop", "long", price=1.1200, stop=1.0950),
            U("10:06"): Open("short", stop=1.1050)}
    b, snap = book_for(plan, 6)
    assert snap["order"] is not None and snap["pending"]["kind"] == "open"
    assert b["pending"] == [] and b["positions"][0]["side"] == "short" and b["positions"][0]["leg_id"] == "t1"
    _, snap2 = book_for(plan, 7)
    assert snap2["order"] is None and snap2["position"]["direction"] == "short"


def test_leg_id_counts_closed_trades():
    plan = {U("10:03"): Open("long", stop=1.0950), U("10:05"): Close("x"), U("10:07"): Open("short", stop=1.1050)}
    b, snap = book_for(plan, 7)
    assert snap["n_closed"] == 1 and b["positions"][0]["leg_id"] == "t2"
    after, snap2 = book_for(plan, 8)
    assert snap2["position"]["trade_id"] == 2 and after["positions"][0]["leg_id"] == "t2"


def test_snapshot_json_form_gives_same_book():
    plan = {U("10:03"): Open("long", stop=1.0950, target=1.1100)}
    c, snap, as_of = run_to(plan, 4)
    kw = dict(seq=3, as_of_bar=as_of, valid_until=as_of + pd.Timedelta(minutes=1), recorded_at=as_of)
    assert derive_native(snap, c, **kw) == derive_native(json.loads(encode(snap)), c, **kw)


# ── 推導：對不上就整份 invalid，不猜 ───────────────────────
def _invalid(snap, as_of="2024-07-10T10:05:00Z"):
    b = derive_native(snap, cfg(), seq=1, as_of_bar=as_of, valid_until="2024-07-10T10:06:00Z",
                      recorded_at=as_of)
    assert b["status"] == "invalid" and b["positions"] is None and b["pending"] is None
    validate(b)
    return b["invalid_reason"]


def _base_snaps():
    plan = {U("10:03"): Open("long", stop=1.0950), U("10:05"): Modify(stop=1.0980)}
    _, with_pending, _ = run_to(plan, 5)
    _, with_order, _ = run_to({U("10:03"): PlaceOrder("stop", "long", price=1.1200, stop=1.0950)}, 5)
    return with_pending, with_order


def test_unmappable_snapshots_are_marked_invalid():
    with_pending, with_order = _base_snaps()
    both = copy.deepcopy(with_pending)
    both["pending"] = None
    both["order"] = with_order["order"]
    assert "並存" in _invalid(both)
    assert "信號時刻" in _invalid(with_pending, as_of="2024-07-10T10:04:00Z")
    weird = copy.deepcopy(with_pending)
    weird["pending"]["kind"] = "hedge"
    assert "未知" in _invalid(weird)
    orphan = copy.deepcopy(with_pending)
    orphan["position"] = None
    assert "沒有持倉" in _invalid(orphan)
    no_count = copy.deepcopy(with_pending)
    del no_count["n_closed"]
    assert "n_closed" in _invalid(no_count)
    cancel = copy.deepcopy(with_order)
    cancel["order"] = None
    cancel["pending"] = {"kind": "cancel", "signal_time": "2024-07-10T10:05:00+00:00", "reason": ""}
    assert "撤單" in _invalid(cancel)


# ── 校驗 ───────────────────────────────────────────────
def good_book():
    b, _ = book_for({U("10:03"): Open("long", stop=1.0950, target=1.1100)}, 4)
    return b


def rehash(b):
    b["intent_sha256"] = intent_sha256(b)
    return b


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(extra=1),
    lambda b: b.pop("valid_until"),
    lambda b: b.update(seq=0),
    lambda b: b.update(seq=True),
    lambda b: b.update(engine="mt4"),
    lambda b: b.update(engine_version="365690eca8"),
    lambda b: b.update(strategy_id="unit_strategy"),
    lambda b: b.update(as_of_bar="2024-07-10T10:04:00"),
    lambda b: b.update(as_of_bar="2024-07-10T18:04:00+08:00"),
    lambda b: b.update(valid_until=b["as_of_bar"]),
    lambda b: b.update(status="maybe"),
    lambda b: b.update(status="invalid", invalid_reason="x"),                 # invalid 卻帶列表
    lambda b: b.update(invalid_reason="x"),
    lambda b: b["positions"][0].update(side="buy"),
    lambda b: b["positions"][0].update(lots=0),
    lambda b: b["positions"][0].update(lots=float("nan")),
    lambda b: b["positions"][0].update(stop=None),
    lambda b: b["positions"][0].update(state="entering"),                     # 待入場卻帶入場價
    lambda b: b["positions"][0].update(entry_price=None),
    lambda b: b["positions"][0].update(unknown=True),
    lambda b: b["positions"][0]["risk_basis"].update(remaining_fraction=1.5),
    lambda b: b["positions"].append(dict(b["positions"][0])),                 # leg_id 重複
    lambda b: b["pending"].append({"leg_id": "t9", "symbol": "EURUSD", "side": "long", "type": "stop",
                                   "price": 1.1, "lots": None, "stop": 1.2, "target": None,
                                   "expiry": {"expire_at": None, "bars_left": None}, "order_ref": None,
                                   "risk_basis": {"size_factor": 1.0, "stop_distance_pips": 10.0}}),
    lambda b: b["risk_basis"]["sizing"].update(mode="martingale"),
    lambda b: b["shadow"].update(n_decisions=-1),
    lambda b: b["positions"][0].update(side="short", stop=1.2, target=-1.0),   # 空單負止盈（12-06 外部審查）
    lambda b: b["positions"][0].update(leg_id=["t1"]),                         # 不可雜湊的 leg_id 不得拋 TypeError
])
def test_validator_rejects_malformed_books(mutate):
    b = good_book()
    validate(b)
    mutate(b)
    try:
        rehash(b)                       # 讓失敗只來自被改的那一處，而不是雜湊
    except ValueError:
        pass                            # NaN 無法規範編碼
    with pytest.raises(TargetBookError):
        validate(b)


def test_validator_rejects_tampered_intent_and_encodes_canonically():
    b = good_book()
    line = encode_book(b)
    assert "\n" not in line and decode_book(line) == b
    assert line == json.dumps(b, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    b["positions"][0]["stop"] = 1.09
    with pytest.raises(TargetBookError, match="intent_sha256"):
        validate(b)
    with pytest.raises(TargetBookError):
        validate("not a dict")


def test_intent_hash_ignores_bar_seq_and_shadow_numbers():
    b = good_book()
    other = dict(b, seq=9, as_of_bar="2024-07-10T11:00:00+00:00", valid_until="2024-07-10T11:01:00+00:00",
                 shadow={**b["shadow"], "equity": 1.0})
    assert intent_sha256(other) == b["intent_sha256"]


def test_fx_next_style_book_validates_without_native_blocks():
    b = good_book()
    b.update(engine="fx_next", engine_version="upstream-rev:lock-abc", strategy_id="fxnext:breakout:3",
             strategy_fingerprint=None, shadow=None, pipeline="fxnext-breakout")
    b["positions"].append({**b["positions"][0], "leg_id": "add-2", "lots": 0.05})   # 加倉 = 新 leg
    validate(rehash(b))


# ── 記錄器 ─────────────────────────────────────────────
def test_decision_bars_match_engine_timetable():
    times = pd.Series(pd.date_range("2024-07-10T10:00Z", "2024-07-10T13:59Z", freq="min"))
    end = times.iloc[-1] + pd.Timedelta(minutes=1)
    assert decision_bars(times, "M15", START, end) == (pd.Timestamp("2024-07-10T14:00Z"),
                                                        pd.Timestamp("2024-07-10T14:15Z"))
    assert decision_bars(times.iloc[:-1], "M15", START, end - pd.Timedelta(minutes=1))[0] == \
        pd.Timestamp("2024-07-10T13:45Z")
    assert decision_bars(times, "M1", START, end) == (end, end + pd.Timedelta(minutes=1))
    assert decision_bars(times, "H1", pd.Timestamp("2024-07-10T13:30Z"), end)[0] is None   # 沒有完整判定根
    # H4 / D1 按紐約交易日（夏令時：紐約 17:00 = UTC 21:00）
    days = pd.Series(pd.date_range("2024-07-08T21:00Z", "2024-07-10T01:59Z", freq="min"))
    e = days.iloc[-1] + pd.Timedelta(minutes=1)
    assert decision_bars(days, "H4", days.iloc[0], e) == (pd.Timestamp("2024-07-10T01:00Z"),
                                                          pd.Timestamp("2024-07-10T05:00Z"))
    assert decision_bars(days, "D1", days.iloc[0], e) == (pd.Timestamp("2024-07-09T21:00Z"),
                                                          pd.Timestamp("2024-07-10T21:00Z"))


def _status_market(plan, n):
    c, snap, _ = run_to(plan, n)
    market = m1(n=30).iloc[:n].reset_index(drop=True)
    market["time"] = market["time"].dt.as_unit("ns")
    return c, {"execution": json.loads(encode(snap)), "as_of": (market["time"].iloc[-1]
                                                              + pd.Timedelta(minutes=1)).isoformat()}, market


def test_recorder_emits_per_decision_and_on_intent_change_only(tmp_path):
    plan = {U("10:03"): Open("long", stop=1.0950)}
    rec = TargetRecorder(tmp_path, clock=lambda: START)
    c, st, mk = _status_market(plan, 3)
    first = rec.record(c, st, mk)
    assert first["seq"] == 1 and first["positions"][0]["state"] == "entering"
    assert rec.record(c, st, mk) is None                    # 同一狀態不重記
    c, st2, mk2 = _status_market(plan, 4)
    second = rec.record(c, st2, mk2)
    assert second["seq"] == 2 and second["positions"][0]["state"] == "open"
    lines = rec.path("unit-pipe").read_text().splitlines()
    assert [decode_book(x)["seq"] for x in lines] == [1, 2]
    # 重啟：新記錄器從檔案接續，不重複
    again = TargetRecorder(tmp_path, clock=lambda: START)
    assert again.record(c, st2, mk2) is None
    c, st3, mk3 = _status_market(plan, 5)
    assert again.record(c, st3, mk3)["seq"] == 3


def test_recorder_truncates_torn_tail_and_continues_seq(tmp_path):
    plan = {U("10:03"): Open("long", stop=1.0950)}
    rec = TargetRecorder(tmp_path, clock=lambda: START)
    c, st, mk = _status_market(plan, 3)
    rec.record(c, st, mk)
    path = rec.path("unit-pipe")
    with path.open("ab") as f:
        f.write(b'{"schema":"fx.target_bo')                  # 寫到一半崩潰
    c, st2, mk2 = _status_market(plan, 4)
    book = TargetRecorder(tmp_path, clock=lambda: START).record(c, st2, mk2)
    assert book["seq"] == 2
    assert [decode_book(x)["seq"] for x in path.read_text().splitlines()] == [1, 2]


def test_recorder_refuses_corrupt_complete_line(tmp_path):
    plan = {U("10:03"): Open("long", stop=1.0950)}
    rec = TargetRecorder(tmp_path, clock=lambda: START)
    c, st, mk = _status_market(plan, 3)
    path = rec.path("unit-pipe")
    path.parent.mkdir(parents=True)
    path.write_text('{"seq": 5}\n')
    with pytest.raises(TargetBookError):
        rec.record(c, st, mk)
    assert path.read_text() == '{"seq": 5}\n'


def test_targets_root_follows_shadow_root(tmp_path, monkeypatch):
    monkeypatch.delenv("FX_LIVE_TARGETS_DIR", raising=False)
    assert targets_root(tmp_path / "shadow") == tmp_path / "live_targets"
    assert targets_root(data_config.ROOT / "data/shadow") == data_config.ROOT / "data/live_targets"
    assert targets_root(tmp_path, {"live_targets": {"directory": "x/y"}}) == data_config.ROOT / "x/y"
    monkeypatch.setenv("FX_LIVE_TARGETS_DIR", str(tmp_path / "env"))
    assert targets_root(tmp_path / "shadow") == tmp_path / "env"


# ── 影子 lane 輸出口 ──────────────────────────────────
def _tree_sha(directory: Path):
    return {p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(directory.rglob("*")) if p.is_file()}


def _lane(tmp_path, tag, strategy, targets):
    root = tmp_path / tag / "shadow"
    live = LiveStore(tmp_path / tag / "live")
    journal = register(root, "lane", strategy, "sim", symbols={"EURUSD": data_config.symbol("EURUSD")},
                       cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                       warmup_days=1, now=pd.Timestamp("2024-07-10T10:02:00Z"), simulated=True)
    data = m1(n=9, start="2024-07-10T10:00:00")
    stream = data.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=1))
    return journal, live, stream


TICKS = ("2024-07-10T10:04:00Z", "2024-07-10T10:05:00Z", "2024-07-10T10:06:00Z", "2024-07-10T10:07:00Z",
         "2024-07-10T10:09:00Z")


def _drive(journal, live, stream, targets, ticks=TICKS):
    pipe = Pipeline(journal, live, targets=targets)
    for now in ticks:
        live.write("sim", "EURUSD", stream[stream["time"] < pd.Timestamp(now)])
        pipe.tick(now=now)
    return pipe


def test_lane_output_leaves_journal_byte_identical(tmp_path):
    strategy = frozen_strategy(tmp_path)
    jw, lw, sw = _lane(tmp_path, "with", strategy, None)
    jn, ln, sn = _lane(tmp_path, "without", strategy, None)
    rec = TargetRecorder(tmp_path / "with" / "live_targets", clock=lambda: START)
    pw = _drive(jw, lw, sw, rec)
    _drive(jn, ln, sn, None)
    assert _tree_sha(jw.directory) == _tree_sha(jn.directory)            # 賬本目錄逐位元組相同、無多餘檔案
    assert encode(jw.read_snapshot(limit=-1)) == encode(jn.read_snapshot(limit=-1))
    assert reconcile(jw)["passed"] is True and pw.target_error is None
    books = [decode_book(x) for x in rec.path("lane").read_text().splitlines()]
    assert [b["seq"] for b in books] == list(range(1, len(books) + 1)) and len(books) >= 4
    final = jw.read_snapshot(limit=-1)["status"]["execution"]
    last = books[-1]
    assert last["shadow"]["n_decisions"] == final["n_decisions"]
    assert last["positions"][0]["side"] == final["position"]["direction"] == "short"
    assert last["positions"][0]["leg_id"] == f"t{final['position']['trade_id']}"
    # 分批平倉那一根的目標已是平掉一半後的手數
    partial = [b for b in books if b["positions"] and b["positions"][0]["lots"] == 0.05]
    assert partial and partial[0]["positions"][0]["risk_basis"]["remaining_fraction"] == 0.5
    assert not (tmp_path / "with" / "shadow" / "lane" / "targets.jsonl").exists()


def test_target_writer_failure_never_touches_the_shadow_run(tmp_path, capsys):
    strategy = frozen_strategy(tmp_path)
    jw, lw, sw = _lane(tmp_path, "with", strategy, None)
    jn, ln, sn = _lane(tmp_path, "without", strategy, None)

    class Broken:
        def record(self, *a):
            raise OSError("disk full")

    pw = _drive(jw, lw, sw, Broken())
    _drive(jn, ln, sn, None)
    assert pw.target_error == "OSError: disk full"
    assert "目標持倉單未記錄" in capsys.readouterr().err
    assert _tree_sha(jw.directory) == _tree_sha(jn.directory)
    assert reconcile(jw)["passed"] is True


def test_crash_between_commit_and_target_write_is_backfilled_on_restart(tmp_path, monkeypatch):
    strategy = frozen_strategy(tmp_path)
    journal, live, stream = _lane(tmp_path, "crash", strategy, None)
    rec = TargetRecorder(tmp_path / "targets", clock=lambda: START)
    pipe = _drive(journal, live, stream, rec, TICKS[:2])
    seq_before = rec.last("lane")["seq"]
    real_append = TargetRecorder._append

    def torn(self, pipeline, line):                         # 寫了一半就「崩潰」
        with self.path(pipeline).open("ab") as f:
            f.write(line[:20].encode())
        raise KeyboardInterrupt
    monkeypatch.setattr(TargetRecorder, "_append", torn)
    live.write("sim", "EURUSD", stream[stream["time"] < pd.Timestamp(TICKS[2])])
    with pytest.raises(KeyboardInterrupt):
        pipe.tick(now=TICKS[2])
    committed = journal.info()[1]["execution"]                 # 影子已提交
    monkeypatch.setattr(TargetRecorder, "_append", real_append)
    rec2 = TargetRecorder(tmp_path / "targets", clock=lambda: START)
    Pipeline(journal, live, targets=rec2)                      # 重啟：補記
    books = [decode_book(x) for x in rec2.path("lane").read_text().splitlines()]
    assert books[-1]["seq"] == seq_before + 1 and books[-1]["shadow"]["n_decisions"] == committed["n_decisions"]
    Pipeline(journal, live, targets=TargetRecorder(tmp_path / "targets", clock=lambda: START))
    assert len(rec2.path("lane").read_text().splitlines()) == len(books)   # 再重啟不重複
    pipe2 = Pipeline(journal, live, targets=TargetRecorder(tmp_path / "targets", clock=lambda: START))
    live.write("sim", "EURUSD", stream)
    pipe2.tick(now=TICKS[-1])
    seqs = [decode_book(x)["seq"] for x in rec2.path("lane").read_text().splitlines()]
    assert seqs == list(range(1, len(seqs) + 1)) and seqs[-1] > books[-1]["seq"]


def test_remote_worker_snapshot_feeds_targets(tmp_path, monkeypatch):
    from fx.shadow import runner

    class LocalWorker:
        id = "test-worker"
        enabled = True

        def worker_command(self):
            return [sys.executable, "-u", "-m", "fx.shadow.worker"]

    strategy = frozen_strategy(tmp_path)
    journal, live, stream = _lane(tmp_path, "remote", strategy, None)
    live.write("sim", "EURUSD", stream)
    rec = TargetRecorder(tmp_path / "targets", clock=lambda: START)
    monkeypatch.setattr(runner, "_new_execution", lambda *a: pytest.fail("Mac 不應執行"))
    remote = Pipeline(journal, live, host=LocalWorker(), targets=rec)
    try:
        remote.tick(now="2024-07-10T10:05:00Z")
        remote.tick(now="2024-07-10T10:07:00Z")
        assert journal.info()[1]["executor"] == "test-worker"
    finally:
        remote.close()
    books = [decode_book(x) for x in rec.path("lane").read_text().splitlines()]
    state = journal.info()[1]["execution"]
    assert [b["seq"] for b in books] == [1, 2]
    assert books[-1]["shadow"]["n_decisions"] == state["n_decisions"]
    cfg_, _ = journal.info()
    again = derive_native(state, cfg_, seq=books[-1]["seq"], as_of_bar=books[-1]["as_of_bar"],
                          valid_until=books[-1]["valid_until"], recorded_at=START,
                          shadow_as_of=journal.info()[1]["as_of"])
    assert again["intent_sha256"] == books[-1]["intent_sha256"] and again["status"] == "ok"


# ── 代碼審查 12-01 輕項：撞名、判定根單調、接續重放後立刻補記 ───────────
def _fx_next_book(seq=1, as_of="2026-11-30T01:00:00Z", pipeline="dup"):
    from fx.live.fx_next_map import build_book
    from fx.live.fx_next_registry import FxNextPipelineSpec
    rule = data_config.ROOT / "config" / "fx_next_rules" / "golden_synth_h1_sma_eurusd.yaml"
    spec = FxNextPipelineSpec(pipeline, True, "unit_rule", rule, "a" * 64, "V", "EURUSD", "src", "H1",
                              pd.Timestamp("2026-11-29T22:00Z"), 3, 1.0, "a" * 40, "b" * 64)
    book, _ = build_book(None, spec=spec, symbol_spec=data_config.symbols()["EURUSD"], seq=seq,
                         as_of_bar=pd.Timestamp(as_of), valid_until=pd.Timestamp(as_of) + pd.Timedelta(hours=1),
                         recorded_at=START, engine_version="fx-next@x", fingerprint=None, invalid_reason="測試")
    return book


def _shadow_inputs(pipeline="dup"):
    t = pd.date_range("2026-11-30T00:00Z", "2026-11-30T03:00Z", freq="min", inclusive="left")
    return ({"id": pipeline, "timeframe": "H1", "start": pd.Timestamp("2026-11-30T00:00Z")},
            {"execution": {"n_decisions": 1}}, pd.DataFrame({"time": t}))


def test_shadow_record_refuses_a_pipeline_written_by_fx_next(tmp_path):
    from fx.live.recorder import PipelineCollision
    rec = TargetRecorder(tmp_path / "targets", clock=lambda: START)
    rec.append_book(_fx_next_book())
    before = rec.path("dup").read_bytes()
    with pytest.raises(PipelineCollision, match="撞名"):
        rec.record(*_shadow_inputs())
    assert rec.path("dup").read_bytes() == before


def test_fx_next_append_refuses_a_pipeline_written_by_the_shadow(tmp_path):
    from fx.live.recorder import PipelineCollision
    rec = TargetRecorder(tmp_path / "targets", clock=lambda: START)
    rec._last["dup"] = {"engine": "native", "seq": 4, "as_of_bar": "2026-11-29T00:00:00+00:00"}
    with pytest.raises(PipelineCollision, match="native"):
        rec.append_book(_fx_next_book(seq=5))
    assert not rec.path("dup").exists()


def test_shadow_record_refuses_a_decision_bar_earlier_than_the_last_book(tmp_path):
    rec = TargetRecorder(tmp_path / "targets", clock=lambda: START)
    rec._last["dup"] = {"engine": "native", "seq": 4, "as_of_bar": "2026-12-01T00:00:00+00:00",
                        "shadow": None, "intent_sha256": "x"}
    with pytest.raises(ValueError, match="倒退"):
        rec.record(*_shadow_inputs())
    assert not rec.path("dup").exists()


def test_worker_built_by_gap_replay_backfills_targets_as_soon_as_they_are_attached(tmp_path, monkeypatch):
    import contextlib
    from fx.shadow import cli, continuation

    recorded = []

    class Worker:
        host, targets = None, None

        def _record_targets(self):
            recorded.append(self.targets)

        def tick(self):
            pass

        def close(self):
            pass

    class Release:
        protected_symbols = ("XAUUSD",)
        target_pipeline_ids = ("gold",)

        def __init__(self, profile_sha, symbols=()):
            self.profile_sha256, self.path = profile_sha, tmp_path / "receipt"

        @staticmethod
        def pipeline_ids_for_symbols(symbols):
            return ("gold",)

        def advance(self, root, live, workers, **kw):
            workers.setdefault("gold", Worker())             # 接續重放建的 worker：不帶 targets
            return {"state": "complete"}

    class Gate:
        protected_symbols = ("XAUUSD",)

        @staticmethod
        def evaluate():
            return {"ready": True, "profile_sha256": "p" * 64}

    class Journal:
        directory = tmp_path / "gold"

        @staticmethod
        def info():
            return {"id": "gold", "symbol": "XAUUSD", "source": "s"}, {}

    monkeypatch.setattr(continuation, "GapReplayRelease", Release)
    monkeypatch.setattr(cli, "journals", lambda root: [Journal()])
    monkeypatch.setattr(cli, "_shadow_write_lease", lambda *a, **k: contextlib.nullcontext("lease"))
    monkeypatch.setattr(cli, "_journaled", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(cli, "_record_shadow_pass", lambda *a, **k: None)
    monkeypatch.setattr(cli, "Pipeline", lambda *a, **k: pytest.fail("應沿用接續重放建的 worker"))
    targets = object()
    rc = cli._run(tmp_path / "shadow", object(), once=True, poll_seconds=1, closures={}, delay_s=0,
                  gap_release_gate=Gate(), targets=targets)
    assert rc == 0 and recorded == [targets]             # 接上目標當下就按已提交狀態補記一份
