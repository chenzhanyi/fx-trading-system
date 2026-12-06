"""下單網關 P4：組合風控真的擋下、手數按真實淨值算、單策略熔斷、決定可重算。

測試台同 P3（真網關 HTTP + 模擬下單 EA + 模擬券商，假時鐘），全部在臨時目錄；每條限制單獨觸發，
並在每種擋下的狀態下驗證減倉（全平、部分平、撤單、收緊止損）照常放行。
"""
import dataclasses
import json

import pandas as pd
import pytest

from fx.live import drill
from fx.live.cli import write_control
from fx.live.recorder import TargetRecorder
from fx.live.risk_gate import (RiskConfig, RiskConfigError, consecutive_losses, evaluate, parse_risk,
                               replay_decisions, size_base, value_per_unit)
from fx.live.routing import RoutingError, Strategy, load as load_routing
from fx.live.target_book import SCHEMA, SCHEMA_VERSION, intent_sha256, iso_utc, validate
from live_gateway_rig import Rig

PIP = 0.0001
EUR = {"pip_size": 0.0001, "contract_size": 100000, "quote_currency": "USD"}
XAU = {"pip_size": 0.01, "contract_size": 100, "quote_currency": "USD"}
USDJPY = {"pip_size": 0.01, "contract_size": 100000, "quote_currency": "JPY"}
EURJPY = {"pip_size": 0.01, "contract_size": 100000, "quote_currency": "JPY"}


# ── 測試工具 ─────────────────────────────────────────
def S(sid, pipe, magic, lots=0.01, sizing="fixed", priority=100, max_lots=None):
    return Strategy(sid, pipe, magic, True, lots, sizing, priority, max_lots)


A = "drill-demo-a"
B = "drill-demo-b"


def strategies(*extra, a_sizing="fixed", a_lots=0.01):
    out = {A: S("drill_demo_a:v1", A, 20261001, a_lots, a_sizing), B: S("drill_demo_b:v1", B, 20261002)}
    for s in extra:
        out[s.pipeline] = s
    return out


def make_rig(tmp_path, *extra, risk=None, **kw):
    ov = {"strategies": strategies(*extra, **kw)}
    if risk:
        ov["risk"] = dataclasses.replace(RiskConfig(), **risk)
    return Rig(tmp_path, overrides=ov)


def put(rig, pipe, positions=(), pending=(), *, engine="native", risk_pct=None, recorded_at=None,
        validity=pd.Timedelta(hours=2)):
    """給某管道寫一份目標（seq 緊接、判定根遞增）。"""
    sid = rig.cfg.strategies[pipe].strategy_id
    rec = TargetRecorder(rig.cfg.targets_dir)
    last = rec.last(pipe)
    seq = 1 if last is None else last["seq"] + 1
    now = rig.now()
    as_of = now.floor("min")
    if last is not None and as_of <= pd.Timestamp(last["as_of_bar"]):
        as_of = pd.Timestamp(last["as_of_bar"]) + pd.Timedelta(minutes=1)
    fx = engine == "fx_next"
    book = {
        "schema": SCHEMA, "schema_version": SCHEMA_VERSION, "strategy_id": sid, "engine": engine,
        "engine_version": "fxnext-rev-test" if fx else drill._h("drill-engine"),
        "strategy_fingerprint": None if fx else {"code_sha256": drill._h(sid), "sheet_sha256": drill._h(sid + "s")},
        "pipeline": pipe, "seq": seq, "as_of_bar": iso_utc(as_of), "valid_until": iso_utc(as_of + validity),
        "decision_timeframe": "M1", "status": "ok", "invalid_reason": None,
        "positions": list(positions), "pending": list(pending),
        "risk_basis": {"sizing": ({"mode": "risk", "lots": None, "risk_pct": risk_pct} if fx else
                                  {"mode": "fixed", "lots": 0.01, "risk_pct": None}),
                       "initial_balance": None, "pip_size": PIP, "contract_size": 100000.0, "lot_step": 0.01,
                       "min_lot": 0.01},
        "shadow": None if fx else {"balance": 0.0, "equity": 0.0, "n_closed": 0, "n_decisions": seq, "as_of": None},
        "recorded_at": iso_utc(recorded_at or now),
    }
    book["intent_sha256"] = intent_sha256(book)
    validate(book)
    return rec.append_book(book)


def L(leg, stop_pips=50, side="long", frac=1.0, symbol="EURUSD", ref=1.08, pip=PIP, stop=None):
    st = stop if stop is not None else (ref - stop_pips * pip if side == "long" else ref + stop_pips * pip)
    return drill._pos(leg, side, st, None, frac=frac, symbol=symbol)


def decisions(rig, sid=None, accepted=None):
    out = []
    for e in rig.events("risk_decision"):
        if sid and e["strategy"] != sid:
            continue
        if accepted is not None and e["data"]["decision"]["accepted"] != accepted:
            continue
        out.append(e["data"])
    return out


def refused_reasons(rig, sid, leg):
    ds = [d for d in decisions(rig, sid, accepted=False) if d["key_of"][1] == leg]
    assert ds, f"{sid} {leg} 沒有被擋下的決定"
    return ds[-1]["decision"]["reasons"]


def mine(rig, pipe):
    return sorted((o["type"], o["lots"]) for o in rig.mine(pipe))


@pytest.fixture
def tmp(tmp_path):
    return tmp_path


# ── 設定 ───────────────────────────────────────────────
def test_settings_risk_block_is_the_ruled_numbers_and_bad_config_fails_closed(tmp_path):
    from fx.data import config
    cfg = load_routing(config.settings())
    r = cfg.risk
    assert (r.per_trade_risk_pct, r.max_open_risk_pct, r.daily_loss_pct, r.max_drawdown_pct, r.max_positions,
            r.max_usd_notional_x, r.stale_market_s, r.colleague_share, r.breaker_daily_loss_pct,
            r.breaker_consecutive_losses) == (1.0, 4.0, 3.0, 15.0, 4, 10.0, 180.0, 0.5, 1.5, 6)  # 美元名義 10 倍：裁定 2026-12-06
    # 寫進設定的數 = 裁定的預設；只有美元名義上限按 2026-12-06 裁定放寬到 10 倍（代碼預設仍是較緊的 3 倍）
    assert r == dataclasses.replace(parse_risk(None), max_usd_notional_x=10.0)
    assert cfg.send_enabled is False                               # 倉庫裡總開關保持關
    assert {p: s.sizing for p, s in cfg.live_strategies().items()} == {A: "fixed", B: "fixed"}
    assert {p: (s.sizing, s.mode) for p, s in cfg.paper_strategies().items()} == {
        "test-fxnext-h1sma-eurusd": ("risk", "paper")}               # P5 紙上對照：按真實淨值算手數，只記不送
    for bad in ({"per_trade_risk_pct": 0}, {"max_open_risk_pct": -1}, {"daily_loss_pct": "3"},
                {"max_drawdown_pct": 150}, {"max_positions": 4.5}, {"colleague_share": 1.5},
                {"stale_market_s": float("nan")}, {"breaker": {"consecutive_losses": 0}},
                {"breaker": {"daily": 1}}, {"risk_buffer_pips": {}}, {"unknown": 1},
                {"per_trade_risk_pct": 5, "max_open_risk_pct": 4}, {"risk_buffer_pips": {"EURUSD": -1}}):
        with pytest.raises(RiskConfigError):
            parse_risk(bad)
        with pytest.raises(RoutingError):
            load_routing(config.settings(), overrides={"risk": bad})
    assert RiskConfig().config_hash != dataclasses.replace(RiskConfig(), max_positions=5).config_hash


# ── 手數公式 ─────────────────────────────────────────
def _sz(**kw):
    s = {"mode": "risk", "fixed_lots": 0.01, "symbol": "EURUSD", "spec": EUR, "account_ccy": "USD", "quotes": {},
         "equity": 10000.0, "risk_pct": 1.0, "cap_pct": 1.0, "price": 1.0801, "stop": 1.0751,
         "buffer_price": 1.6 * PIP, "size_factor": 1.0, "lot_step": 0.01, "lot_min": 0.01, "lot_max": 50.0,
         "max_lots": None}
    s.update(kw)
    return size_base(s)


def test_sizing_eurusd_xau_and_rounding_down():
    r = _sz()                                                      # 100 / ((0.0050+0.00016)×100000) = 0.1937
    assert r["lots"] == 0.19 and r["reason"] is None and abs(r["per_lot"] - 516.0) < 1e-6
    r = _sz(symbol="XAUUSD", spec=XAU, price=2000.30, stop=1990.30, buffer_price=0.53)
    assert r["lots"] == 0.09                                       # 100 / ((10+0.53)×100) = 0.0949
    assert _sz(size_factor=0.5)["lots"] == 0.09                    # 加倉 leg：一半風險
    assert _sz(risk_pct=2.0)["lots"] == 0.19                       # fx-next 要 2% ⟹ 夾到單筆 1%
    assert _sz(max_lots=0.05)["lots"] == 0.05 and _sz(lot_max=0.1)["lots"] == 0.1
    assert _sz(mode="fixed", fixed_lots=0.02)["lots"] == 0.02
    small = _sz(equity=100.0)                                      # 0.0019 手：不進位，跳過
    assert small["lots"] == 0.0 and "低於最小手" in small["reason"]
    assert "止損" in _sz(stop=None)["reason"] and "淨值" in _sz(equity=0.0)["reason"]


def test_sizing_jpy_and_cross_conversion_paths():
    q = {"USDJPY": {"bid": 150.00, "ask": 150.01}}
    vpu, why = value_per_unit("USDJPY", USDJPY, "USD", q)
    assert why is None and abs(vpu - 100000 / 150.005) < 1e-9
    r = _sz(symbol="USDJPY", spec=USDJPY, quotes=q, price=150.01, stop=149.51, buffer_price=0.01)
    # 每手風險 = 0.51 × 100000/150.005 = 339.99 ⟹ 0.294 ⟹ 0.29
    assert r["lots"] == 0.29
    r = _sz(symbol="EURJPY", spec=EURJPY, quotes=q, price=162.00, stop=161.00, buffer_price=0.02)
    assert r["lots"] == 0.14                                       # 100 / (1.02 × 666.64) = 0.147
    gbp = {"pip_size": 0.0001, "contract_size": 100000, "quote_currency": "GBP"}
    vpu, _ = value_per_unit("EURGBP", gbp, "USD", {"GBPUSD": {"bid": 1.25, "ask": 1.25}})
    assert abs(vpu - 125000) < 1e-6                                # 計價幣在前 ⟹ 乘
    miss = _sz(symbol="USDJPY", spec=USDJPY, quotes={}, price=150.0, stop=149.5)
    assert miss["lots"] == 0.0 and "換算" in miss["reason"]       # 沒有換匯報價 ⟹ 不開，不猜


def test_consecutive_losses_merges_partial_closes_and_honours_resume_marker():
    seg = lambda t, pnl, at, c="": {"ticket": t, "pnl": pnl, "close_utc": at, "comment": c}  # noqa: E731
    trades = [seg(1, -5, 10), seg(2, -5, 20, "to #3"), seg(3, 8, 30), seg(4, -1, 40), seg(5, -2, 50)]
    n, last = consecutive_losses(trades)
    assert n == 2 and last == [50, 5]                              # 2+3 併成一筆 +3（盈利）⟹ 斷開連虧
    trades[2]["pnl"] = 1
    assert consecutive_losses(trades)[0] == 4                      # 2+3 = −4 ⟹ 1、(2+3)、4、5 連虧
    assert consecutive_losses(trades, since=[40, 4])[0] == 1       # 人工恢復之後才算


# ── 網關：手數 ─────────────────────────────────────────
def test_risk_sized_open_uses_real_equity_and_partial_keeps_the_stored_base(tmp):
    rig = make_rig(tmp, a_sizing="risk")
    try:
        rig.run(3)
        put(rig, A, [L("L1", 50)])
        assert rig.settle()
        d = decisions(rig, "drill_demo_a:v1", accepted=True)[-1]
        ask = d["inputs"]["sizing"]["price"]                       # 開倉時的賣價（模擬報價在跳 0–2 point）
        expect = int(10000 * 0.01 / ((ask - 1.075 + 0.00016) * 1e5) * 100 + 1e-9) / 100
        assert expect in (0.18, 0.19) and mine(rig, A) == [(0, expect)]   # 10000 × 1% ÷ ((≈0.0051+0.00016)×1e5)
        assert d["decision"]["risk"] <= 100.0 and d["inputs"]["account"]["equity"] == 10000.0
        cmd = next(c for c in rig.gw.commands.values() if c["action"] == "open")
        assert cmd["base"] == expect and cmd["risk_decision"] is not None
        rig.broker.balance = 20000.0                               # 淨值變了：既有 leg 的基準不重算
        rig.run(6)
        put(rig, A, [L("L1", 50, frac=0.5)])
        assert rig.settle()
        assert mine(rig, A) == [(0, 0.09)]                         # 0.18／0.19 × 0.5 ⟹ 0.09
        assert len(decisions(rig, "drill_demo_a:v1")) == 1         # 部分平倉是減倉：不過閘門
        put(rig, A, [L("L1", 50, frac=0.5), L("X1", stop=1990.0, symbol="XAUUSD")])
        assert rig.settle()
        # XAU（FXCM 一手 = 1 盎司，live_routing.yaml broker_contract_size）：20000 × 1% ÷ ((2000.3x−1990+0.53)×1)
        # ⟹ 18.4x 手（＝研究口徑的 0.18 標準手）
        assert sorted(o["lots"] for o in rig.mine(A) if o["sym"] == "XAUUSD") in ([18.46], [18.45], [18.44])
    finally:
        rig.close()


def test_min_lot_skip_is_logged_and_nothing_sent(tmp):
    rig = make_rig(tmp, a_sizing="risk")
    try:
        rig.broker.balance = 100.0
        rig.run(3)
        put(rig, A, [L("L1", 50)])
        rig.run(20)
        assert rig.broker.sends == []
        assert any("低於最小手" in n for n in rig.gw.status()["strategies"]["drill_demo_a:v1"]["notes"])
    finally:
        rig.close()


# ── 每條限制單獨觸發 + 減倉照常 ───────────────────────────
def test_per_trade_limit_and_widen_stop_are_gated_tighten_passes(tmp):
    rig = make_rig(tmp, a_lots=10.0)                              # FXCM 黃金一手 = 1 盎司
    try:
        rig.run(3)
        put(rig, A, [L("X1", stop=1980.0, symbol="XAUUSD")])       # 10 手 × (20.3+0.53) × 1 ≈ 208 > 100
        rig.run(15)
        assert rig.broker.sends == []
        assert refused_reasons(rig, "drill_demo_a:v1", "X1") == ["single_trade_risk"]
        rig.gw.cfg.strategies[A] = S("drill_demo_a:v1", A, 20261001, 4.0)
        rig.run(10)                                                # 同一份目標，條件消失 ⟹ 照送
        assert [o["lots"] for o in rig.mine(A)] == [4.0]
        put(rig, A, [L("X1", stop=1970.0, symbol="XAUUSD")])       # 放寬到 30 美元：4 × 30.8 × 1 ≈ 123
        rig.run(15)
        assert rig.mine(A)[0]["sl"] != 1970.0
        assert refused_reasons(rig, "drill_demo_a:v1", "X1") == ["single_trade_risk"]
        put(rig, A, [L("X1", stop=1995.0, symbol="XAUUSD")])       # 收緊：不經閘門
        rig.run(15)
        assert rig.mine(A)[0]["sl"] == 1995.0
    finally:
        rig.close()


def test_total_open_risk_limit(tmp):
    rig = make_rig(tmp, a_sizing="risk", risk={"max_positions": 10, "max_usd_notional_x": 100.0})
    try:
        rig.run(3)
        legs = []
        for i in range(4):                                         # 200 點止損 ⟹ 0.04 手 ≈ 81 美元
            legs.append(L(f"L{i}", 200))
            put(rig, A, legs)
            assert rig.settle()
        assert len(rig.mine(A)) == 4
        legs.append(L("L4", 200))
        put(rig, A, legs)
        rig.run(20)
        assert len(rig.mine(A)) == 4
        assert refused_reasons(rig, "drill_demo_a:v1", "L4") == ["total_open_risk"]
        h = rig.gw.status()["risk"]["holding"]
        assert h["count"] == 4 and 3.0 < h["open_risk_pct"] <= 4.0
        put(rig, A, legs[:2])                                      # 減倉照常
        assert rig.settle()
        assert len(rig.mine(A)) == 2
    finally:
        rig.close()


def test_max_positions_counts_pending_orders(tmp):
    rig = make_rig(tmp)
    try:
        rig.run(3)
        pos = [L("L1"), L("L2"), L("L3")]
        pend = [drill._pend("P1", "long", "stop", 1.0830, 1.0780, None)]
        put(rig, A, pos, pend)
        assert rig.settle()
        assert len(rig.mine(A)) == 4
        put(rig, A, pos + [L("L4")], pend)
        rig.run(20)
        assert len(rig.mine(A)) == 4
        assert refused_reasons(rig, "drill_demo_a:v1", "L4") == ["max_positions"]
        put(rig, A, pos + [L("L4")], [])                           # 撤掉掛單 ⟹ 騰出名額，同一份目標接著開
        assert rig.settle()
        assert sorted(o["type"] for o in rig.mine(A)) == [0, 0, 0, 0]
    finally:
        rig.close()


def test_usd_same_direction_notional_cap_without_netting(tmp):
    ov = strategies(a_lots=0.3)
    ov[B] = S("drill_demo_b:v1", B, 20261002, 0.2)
    # 機制測試：釘住 3 倍上限（設定已按裁定放寬到 10 倍）
    rig = Rig(tmp, overrides={"strategies": ov, "risk": dataclasses.replace(RiskConfig(), max_usd_notional_x=3.0)})
    try:
        rig.run(3)
        put(rig, A, [L("L1", 20)])                                 # 0.3 × 108010 ≈ 32403 > 3 × 10000（美元空頭）
        rig.run(20)
        assert rig.broker.sends == []
        assert refused_reasons(rig, "drill_demo_a:v1", "L1") == ["usd_short_exposure"]
        put(rig, B, [L("S1", 20, side="short")])                   # 反方向（美元多頭）各自計算：0.2 × 108000 ≈ 21600
        rig.run(20)
        assert mine(rig, B) == [(1, 0.2)]
        rig.run(20)                                                # 已有美元多頭也不抵銷 a 的美元空頭
        assert rig.mine(A) == []
        assert refused_reasons(rig, "drill_demo_a:v1", "L1") == ["usd_short_exposure"]
    finally:
        rig.close()


def _gap(rig, low, back=1.08):
    """行情跳空穿過止損再回來（模擬券商按跳空價平倉 ⟹ 實際虧損大於止損風險）。"""
    rig.broker.set_price("EURUSD", low)
    rig.run(8)
    rig.broker.set_price("EURUSD", back)
    rig.run(8)


def loser_rig(tmp, **kw):
    """b 用 0.19 手 EURUSD 多單（單筆 ≈ 1%），跳空讓它虧大錢；a 用來驗證被擋與減倉。"""
    ov = strategies(**kw)
    ov[B] = S("drill_demo_b:v1", B, 20261002, 0.19)
    return Rig(tmp, overrides={"strategies": ov})


def test_daily_loss_lock_uses_system_pnl_and_clears_next_utc_day(tmp):
    rig = loser_rig(tmp)
    try:
        rig.run(3)
        put(rig, A, [L("S1", 50, side="short")])
        put(rig, B, [L("N1", 50)])
        assert rig.settle()
        _gap(rig, 1.0600)                                          # b 平在 1.0600：−0.0201 × 0.19 手 ≈ −382
        assert rig.events("risk_daily_lock") and rig.gw.status()["risk"]["daily_locked"]
        sy = rig.gw.status()["risk"]["system"]
        assert sy["day_change"] < -300 and sy["realized"] < -380
        put(rig, A, [L("S1", 50, side="short"), L("L2")])
        rig.run(15)
        assert refused_reasons(rig, "drill_demo_a:v1", "L2") == ["daily_loss_limit"]
        put(rig, A, [])                                            # 全平照常
        rig.run(15)
        assert rig.mine(A) == []
        start = rig.gw.risk.day
        rig.clock.advance(24 * 3600)                               # 下一個 UTC 日：起點重設
        rig.run(10)
        assert rig.gw.risk.day != start and not rig.gw.status()["risk"]["daily_locked"]
        assert rig.gw.risk.sys_day["day"] == rig.gw.risk.day
        put(rig, A, [L("L2")])
        rig.run(20)
        assert len(rig.mine(A)) == 1
    finally:
        rig.close()


def test_system_drawdown_halt_persists_across_restart_until_manual_resume(tmp):
    rig = loser_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()                        # 重啟後先等就緒（兩份報價新鮮的快照 + 對賬）
        xau = lambda leg, stop: L(leg, stop=stop, symbol="XAUUSD")              # noqa: E731
        put(rig, A, [xau("X1", 1990.0), xau("X2", 1990.0)], [drill._pend("P1", "long", "stop", 1.0830, 1.0780, None)])
        put(rig, B, [L("N1", 50)])
        assert rig.settle()
        _gap(rig, 0.9990)                                          # b ≈ −0.0811 × 0.19 手 ≈ −1541 ≥ 15% × 10000
        assert rig.gw.risk.halted and rig.gw.risk.halted["reason"] == "max_drawdown"
        assert any("全停" in a["msg"] for a in rig.gw.alerts)
        put(rig, A, [xau("X1", 1995.0), xau("X3", 1990.0)], [])   # X1 收緊、X2 全平、P1 撤、X3 新倉
        rig.run(40)
        assert sorted((o["sym"], o["type"], o["sl"]) for o in rig.mine(A)) == [("XAUUSD", 0, 1995.0)]
        assert refused_reasons(rig, "drill_demo_a:v1", "X3")[0] == "halted"
        rig.restart_gateway()
        assert rig.gw.risk.halted is not None                      # 重啟後仍全停
        write_control(rig.gw.cfg.directory, {"action": "resume", "reason": "測試：人工確認", "strategy": None})
        rig.gw.tick()                                              # 還沒有 EA 淨值：控制檔留著
        assert list((rig.gw.cfg.directory / "control").glob("*.json"))
        rig.run(10)
        assert rig.gw.risk.halted is None
        assert rig.wait_ready()                                    # 重啟後就緒才會再判新增風險
        rig.run(3)
        res = rig.events("risk_resume")[-1]["data"]
        assert res["reason"] == "測試：人工確認" and rig.gw.risk.sys_peak["peak"] == res["system"] < -1500
        assert refused_reasons(rig, "drill_demo_a:v1", "X3") == ["daily_loss_limit"]   # 當日虧損鎖仍在
        rig.clock.advance(24 * 3600)
        put(rig, A, [xau("X1", 1995.0), xau("X3", 1990.0)])
        rig.run(30)
        assert len(rig.mine(A)) == 2
    finally:
        rig.close()


def test_manual_and_orphan_tickets_count_in_no_limit_and_never_halt(tmp):
    rig = make_rig(tmp)
    try:
        rig.broker.manual_order("EURUSD", 0, 5.0, 0)               # 人手單：5 手、沒有止損
        rig.broker.manual_order("XAUUSD", 1, 1.0, 99999)           # 孤兒單：magic 不在登記表
        rig.run(3)
        legs = [L(f"S{i}", 50, side="short") for i in range(4)]
        put(rig, A, legs)
        assert rig.settle()
        assert len(rig.mine(A)) == 4                               # 4 個名額全是系統單的
        h = rig.gw.status()["risk"]["holding"]
        assert h["count"] == 4 and h["open_risk_pct"] < 1.0 and h["usd_long_x"] < 0.5 and h["usd_short_x"] == 0
        rig.broker.set_price("EURUSD", 1.0700)                     # 人手單浮虧 ≈ −5000
        rig.broker.balance = 5000.0                                # 帳戶淨值跟著大跌
        rig.run(10)
        rig.broker.set_price("EURUSD", 1.0800)
        rig.run(5)
        assert rig.gw.risk.halted is None and not rig.gw.status()["risk"]["daily_locked"]
        assert not rig.events("risk_halt") and not rig.events("risk_daily_lock")
        um = rig.gw.status()["risk"]["unmanaged"]
        assert um["count"] == 2 and sorted(t["magic"] for t in um["tickets"]) == [0, 99999]
        assert um["usd_short_x"] > 1.0                             # 人手單曝險另列，只供參考
        put(rig, A, legs + [L("S4", 50, side="short")])
        rig.run(15)
        assert refused_reasons(rig, "drill_demo_a:v1", "S4") == ["max_positions"]   # 只因系統單自己滿了
        inp = decisions(rig, "drill_demo_a:v1", accepted=False)[-1]["inputs"]
        assert all(it.get("owner") for it in inp["items"])          # 決定的輸入裡沒有人手單、孤兒單
    finally:
        rig.close()


def test_strategy_stats_realized_floating_with_partial_close(tmp):
    rig = make_rig(tmp, a_lots=0.02)
    try:
        rig.run(3)
        put(rig, A, [L("L1", 50)])
        assert rig.settle()
        entry = rig.mine(A)[0]["open_price"]
        rig.broker.set_price("EURUSD", 1.0820)
        rig.run(6)
        put(rig, A, [L("L1", 50, frac=0.5)])                       # 平掉 0.01（獲利）
        assert rig.settle()
        part = [h for h in rig.broker.history if h["magic"] == 20261001]
        assert len(part) == 1 and part[0]["comment"].startswith("to #")
        realized = (part[0]["close_price"] - entry) * 0.01 * 1e5
        rig.broker.set_price("EURUSD", 1.0790)
        rig.run(6)
        st = rig.gw.status()["strategies"]["drill_demo_a:v1"]["stats"]
        floating = (rig.broker.symbols["EURUSD"]["bid"] - entry) * 0.01 * 1e5
        assert abs(st["realized"] - realized) < 1e-6 and abs(st["floating"] - floating) < 1e-6
        assert abs(st["equity"] - (realized + floating)) < 1e-6
        assert st["peak"] >= realized + (1.0820 - entry) * 0.01 * 1e5 - 0.5      # 峰值含浮盈
        assert st["drawdown"] > 0 and st["max_drawdown_pct"] == 6.0 and len(st["curve"]) == 1
        sy = rig.gw.status()["risk"]["system"]
        assert abs(sy["pnl"] - (realized + floating)) < 1e-6
        before = dict(st)
        rig.restart_gateway()
        rig.run(8)
        st2 = rig.gw.status()["strategies"]["drill_demo_a:v1"]["stats"]
        assert (st2["realized"], st2["peak"], st2["curve"]) == (before["realized"], before["peak"], before["curve"])
    finally:
        rig.close()


def test_strategy_max_drawdown_breaker_trips_resumes_and_survives_restart(tmp):
    rig = make_rig(tmp, a_lots=0.19)
    rig.gw.cfg.strategies[A] = dataclasses.replace(rig.gw.cfg.strategies[A], max_drawdown_pct=0.5)
    try:
        rig.run(3)
        put(rig, A, [L("L1", 50)])
        assert rig.settle()
        rig.broker.set_price("EURUSD", 1.0770)                     # 浮虧 ≈ −0.0031 × 0.19 手 ≈ −59 ≥ 0.5% × 10000
        rig.run(8)
        trips = [e for e in rig.events("breaker_trip") if e["data"]["rule"] == "drawdown"]
        assert len(trips) == 1 and trips[0]["strategy"] == "drill_demo_a:v1"
        assert rig.gw.risk.breaker_reason("drill_demo_b:v1") is None
        rig.gw.cfg.strategies[A] = dataclasses.replace(rig.gw.cfg.strategies[A], base_lots=0.01)
        put(rig, A, [L("L1", 40), L("L3", 50)])                    # 收緊照放，新倉擋
        rig.run(15)
        assert [o["sl"] for o in rig.mine(A)] == [round(1.08 - 40 * PIP, 5)]
        assert refused_reasons(rig, "drill_demo_a:v1", "L3") == ["breaker_drawdown"]
        rig.restart_gateway()
        rig.run(8)
        assert rig.gw.risk.breaker_reason("drill_demo_a:v1") == "breaker_drawdown"
        # 回撤熔斷要有自己的告警文字（曾落入連虧分支讀 data["losses"] ⟹ KeyError 打斷該輪）
        assert any(e["strategy"] == "drill_demo_a:v1" and "策略回撤達上限" in e["data"]["msg"] for e in rig.events("alert"))
        ok, msg = rig.gw.resume("測試：回撤檢討後恢復", "drill_demo_a:v1")
        assert ok and "drawdown" in msg                       # 解除清單不是空的
        st = rig.gw.status()["strategies"]["drill_demo_a:v1"]["stats"]
        assert abs(st["peak"] - st["equity"]) < 1.0 and st["drawdown"] < 1.0    # 峰值重設為當下權益
        rig.run(20)
        assert len(rig.mine(A)) == 2 and rig.gw.risk.breaker_reason("drill_demo_a:v1") is None
    finally:
        rig.close()


def test_stale_market_blocks_new_risk_and_retries_when_quotes_move(tmp):
    rig = make_rig(tmp)
    try:
        rig.run(3)
        put(rig, A, [L("L1")])
        assert rig.settle()
        rig.ticking = False                                        # 報價不跳
        rig.run(185)
        put(rig, A, [L("L1"), L("L2")])
        rig.run(10)
        assert len(rig.mine(A)) == 1
        assert refused_reasons(rig, "drill_demo_a:v1", "L2") == ["market_stale"]
        assert rig.gw.status()["risk"]["quotes"]["EURUSD"]["unchanged_s"] > 180
        put(rig, A, [L("L2")])                                     # 拿掉 L1：全平照常
        rig.run(15)
        assert rig.mine(A) == []
        rig.ticking = True
        assert rig.settle()                                        # 行情恢復 ⟹ 同一份目標接著開
        assert len(rig.mine(A)) == 1
    finally:
        rig.close()


def test_colleague_strategies_share_half_of_the_open_risk_budget(tmp):
    fxn = S("fxnext:alpha:v1", "fxn-alpha", 20262001, sizing="risk")
    rig = make_rig(tmp, fxn)
    try:
        rig.run(3)
        legs = []
        for i in range(2):                                         # 目標 risk_pct 2 ⟹ 夾到 1%；200 點 ⟹ 0.04 手
            legs.append(L(f"F{i}", 200))
            put(rig, "fxn-alpha", legs, engine="fx_next", risk_pct=2.0)
            assert rig.settle()
        assert [o["lots"] for o in rig.mine("fxn-alpha")] == [0.04, 0.04]
        legs.append(L("F2", 200))
        put(rig, "fxn-alpha", legs, engine="fx_next", risk_pct=2.0)
        rig.run(20)
        assert len(rig.mine("fxn-alpha")) == 2
        assert refused_reasons(rig, "fxnext:alpha:v1", "F2") == ["colleague_cap"]   # 243 > 4% × 一半 = 200
        put(rig, B, [L("N1")])                                     # 我方策略不受同事上限影響
        rig.run(20)
        assert len(rig.mine(B)) == 1
    finally:
        rig.close()


# ── 單策略熔斷 ───────────────────────────────────────
def _stop_out(rig, low):
    rig.broker.set_price("EURUSD", low)
    rig.run(10)
    rig.broker.set_price("EURUSD", 1.08)
    rig.run(10)


def test_strategy_daily_loss_breaker_pauses_only_that_strategy_and_resets_next_day(tmp):
    rig = make_rig(tmp, a_lots=0.19)
    try:
        rig.run(3)
        for leg in ("L1", "L2"):                                   # 每次止損 ≈ −116 美元；兩次 ≥ 1.5% × 10000
            put(rig, A, [L(leg, 50)])
            assert rig.settle()
            _stop_out(rig, 1.0740)
        trips = [e for e in rig.events("breaker_trip") if e["data"]["rule"] == "daily"]
        assert len(trips) == 1 and trips[0]["strategy"] == "drill_demo_a:v1"
        put(rig, A, [L("L3", 50)])
        put(rig, B, [L("N1", 50)])
        rig.run(20)
        assert rig.mine(A) == [] and len(rig.mine(B)) == 1        # 只停 a
        assert refused_reasons(rig, "drill_demo_a:v1", "L3") == ["breaker_daily"]
        assert "daily" in rig.gw.status()["strategies"]["drill_demo_a:v1"]["breaker"]
        rig.clock.advance(24 * 3600)
        rig.run(10)
        assert not rig.gw.risk.breakers.get("drill_demo_a:v1")
        put(rig, A, [L("L3", 50)])
        assert rig.settle()
        assert len(rig.mine(A)) == 1
    finally:
        rig.close()


def test_strategy_daily_breaker_counts_floating_loss(tmp):
    """單策略日虧熔斷要計浮虧（12-06 外部審查）：扛著浮虧、沒有任何已平倉虧損也要觸發。"""
    rig = make_rig(tmp, a_lots=0.4, risk={"per_trade_risk_pct": 10.0, "max_usd_notional_x": 100.0})
    try:
        rig.run(3)
        put(rig, A, [L("L1", 80)])                                   # 80 點止損，不讓它止損出場
        assert rig.settle()
        rig.broker.set_price("EURUSD", 1.0760)                       # 浮虧 ≈ 0.4 手 × 40 點 ≈ 160 美元 ≥ 1.5%
        rig.run(10)
        trips = [e for e in rig.events("breaker_trip") if e["data"]["rule"] == "daily"]
        assert len(trips) == 1 and trips[0]["data"]["realized"] == 0 and trips[0]["data"]["floating_loss"] < 0
        assert len(rig.mine(A)) == 1                                 # 熔斷只停新風險，不平倉
        put(rig, A, [L("L1", 80), L("L2", 80)])
        rig.run(15)
        assert "breaker_daily" in refused_reasons(rig, "drill_demo_a:v1", "L2")
    finally:
        rig.close()


def test_consecutive_loss_breaker_needs_manual_resume_and_survives_restart(tmp):
    rig = make_rig(tmp)
    try:
        rig.run(3)
        for i in range(6):
            put(rig, A, [L(f"L{i}", 50)])
            assert rig.settle()
            _stop_out(rig, 1.0740)
        assert rig.gw.risk.breaker_reason("drill_demo_a:v1") == "breaker_consecutive"
        rig.restart_gateway()
        rig.run(8)
        assert rig.gw.risk.breaker_reason("drill_demo_a:v1") == "breaker_consecutive"
        put(rig, A, [L("L6", 50)])
        rig.run(15)
        assert rig.mine(A) == [] and refused_reasons(rig, "drill_demo_a:v1", "L6") == ["breaker_consecutive"]
        ok, msg = rig.gw.resume("", "drill_demo_a:v1")
        assert not ok                                              # 必須附原因
        ok, msg = rig.gw.resume("測試：檢討後恢復", "drill_demo_a:v1")
        assert ok and rig.gw.risk.breaker_reason("drill_demo_a:v1") is None
        assert rig.settle()
        assert len(rig.mine(A)) == 1                               # 同一份目標接著開
        rig.run(10)
        assert rig.gw.risk.breaker_reason("drill_demo_a:v1") is None   # 之前的虧損不再計入
    finally:
        rig.close()


# ── 優先序、重算、重啟 ───────────────────────────────────
def test_priority_then_recorded_at_decides_who_gets_the_last_slot(tmp):
    x = S("p4_x:v1", "p4-x", 20263001, priority=20)
    y = S("p4_y:v1", "p4-y", 20263002, priority=10)
    z = S("p4_z:v1", "p4-z", 20263003, priority=10)
    rig = make_rig(tmp, x, y, z, risk={"max_positions": 1})
    try:
        rig.run(3)
        t0 = rig.now()
        put(rig, "p4-x", [L("X1")], recorded_at=t0 - pd.Timedelta(seconds=30))     # 最早，但優先序低
        put(rig, "p4-z", [L("Z1")], recorded_at=t0 - pd.Timedelta(seconds=10))
        put(rig, "p4-y", [L("Y1")], recorded_at=t0 - pd.Timedelta(seconds=20))     # 同序 10，較早 ⟹ 先
        rig.run(20)
        assert len(rig.mine("p4-y")) == 1 and rig.mine("p4-x") == [] and rig.mine("p4-z") == []
        assert refused_reasons(rig, "p4_z:v1", "Z1") == ["max_positions"]
        assert refused_reasons(rig, "p4_x:v1", "X1") == ["max_positions"]
        first = rig.events("risk_decision")
        firsts = [e["strategy"] for e in first if e["strategy"] in ("p4_x:v1", "p4_y:v1", "p4_z:v1")][:3]
        assert firsts == ["p4_y:v1", "p4_z:v1", "p4_x:v1"]
        order = [p for p, _ in rig.gw.ordered_strategies() if p.startswith("p4")]
        assert order == ["p4-y", "p4-z", "p4-x"]
    finally:
        rig.close()


def test_every_decision_replays_identically_from_the_journal(tmp, capsys):
    rig = make_rig(tmp, a_sizing="risk", risk={"max_usd_notional_x": 3.0})    # 釘住 3 倍，讓 L2 被名義上限擋下
    try:
        rig.run(3)
        put(rig, A, [L("L1", 50)])
        assert rig.settle()
        put(rig, A, [L("L1", 50), L("L2", 20)])                    # 美元名義超限 ⟹ 擋
        rig.run(15)
        rig.ticking = False
        rig.run(185)
        put(rig, B, [L("N1")])                                     # 行情陳舊 ⟹ 擋
        rig.run(10)
        path = rig.gw.cfg.directory / "journal.sqlite"
        res = replay_decisions(path)
        assert res["ok"] and res["decisions"] >= 3 and res["refused"] >= 2
        d = decisions(rig, accepted=True)[0]
        changed = json.loads(json.dumps(d["inputs"]))
        changed["account"]["equity"] = 50.0                        # 輸入不同 ⟹ 結果不同（防假綠）
        assert evaluate(changed) != d["decision"]
        assert d["inputs"]["system"]["realized"] and "stats" in d["inputs"]["strategy"]   # 新輸入也落帳本
        changed = json.loads(json.dumps(d["inputs"]))               # 系統單虧損由輸入自己算出（不只看旗標）
        sid = changed["strategy"]["id"]
        changed["system"]["realized"][sid] = -1600.0
        got = evaluate(changed)["reasons"]
        assert "daily_loss_limit" in got and "max_drawdown" in got and "breaker_drawdown" in got
        changed["system"]["realized"][sid] = -350.0                 # 3.5%：日虧到線、回撤未到；策略 6% 未到
        assert evaluate(changed)["reasons"] == ["daily_loss_limit"]
        changed = json.loads(json.dumps(d["inputs"]))
        changed["cfg"]["max_positions"] = 0
        assert "config_mismatch" in evaluate(changed)["reasons"]
        from fx.cli import main as fx_main
        with pytest.raises(SystemExit) as ex:
            fx_main(["live", "gateway", "replay-decisions", "--journal", str(path)])
        assert ex.value.code == 0 and "重算不一致 0 筆" in capsys.readouterr().out
    finally:
        rig.close()


def test_risk_state_is_restored_by_journal_replay_on_restart(tmp):
    rig = make_rig(tmp)
    try:
        rig.run(3)
        put(rig, A, [L("L1")])
        assert rig.settle()
        rig.broker.balance = 10300.0
        rig.run(8)
        rig.broker.balance = 9950.0
        rig.run(8)
        r = rig.gw.risk
        before = (r.day, r.day_start_equity, r.drawdown_ref, r.lifetime_peak, r.halted, r.daily_locked,
                  sorted(r.baseline), dict(r.trades), dict(r.last_decision))
        rig.restart_gateway()
        r = rig.gw.risk
        assert (r.day, r.day_start_equity, r.drawdown_ref, r.lifetime_peak, r.halted, r.daily_locked,
                sorted(r.baseline), dict(r.trades), dict(r.last_decision)) == before
        assert r.drawdown_ref == 10300.0 and r.day_start_equity == 10000.0
    finally:
        rig.close()


def test_reduce_only_passes_while_halted_frozen_stale_and_breaker_all_at_once(tmp):
    rig = make_rig(tmp)
    try:
        rig.run(3)
        put(rig, A, [L("L1", 50), L("L2", 50)], [drill._pend("P1", "long", "stop", 1.0830, 1.0780, None)])
        assert rig.settle()
        rig.gw.freeze("drill_demo_a:v1", "測試")
        rig.gw._emit("breaker_trip", "drill_demo_a:v1", None, {"rule": "consecutive", "losses": 6, "last": None})
        rig.gw._emit("risk_halt", None, None, {"reason": "max_drawdown", "drawdown_pct": 16.0})
        rig.ticking = False
        rig.run(190)
        assert rig.gw.risk.halted and rig.gw.risk.breaker_reason("drill_demo_a:v1")
        put(rig, A, [L("L1", 30), L("L9")], [])
        rig.run(40)
        assert sorted((o["type"], o["sl"]) for o in rig.mine(A)) == [(0, round(1.08 - 30 * PIP, 5))]
        assert not any(c["action"] == "open" and c["leg_id"] == "L9" for c in rig.gw.commands.values())
    finally:
        rig.close()


def test_status_and_menu_bar_show_halt_and_breakers(tmp, monkeypatch):
    rig = make_rig(tmp)
    try:
        rig.run(3)
        rig.gw._emit("breaker_trip", "drill_demo_b:v1", None, {"rule": "consecutive", "losses": 6, "last": None})
        rig.gw._emit("risk_halt", None, None, {"reason": "max_drawdown", "drawdown_pct": 16.0})
        rig.broker.manual_order("EURUSD", 0, 0.5, 0)
        rig.run(8)
        rig.gw.write_status(force=True)
        st = json.loads((rig.gw.cfg.directory / "status.json").read_text(encoding="utf-8"))
        assert st["risk"]["halted"] and st["risk"]["config_hash"] == rig.cfg.risk.config_hash
        assert "consecutive" in st["strategies"]["drill_demo_b:v1"]["breaker"]
        from fx.operations import manager_snapshot as ms
        monkeypatch.setattr("fx.live.routing.gateway_dir", lambda *a, **k: rig.gw.cfg.directory)
        row = {"id": "order-gateway"}
        ms._enrich_order(row)
        assert "組合風控全停" in row["error_summary"] and "連虧熔斷" in row["error_summary"]
        assert any(x.startswith("drill_demo_a:v1：已實現") for x in row["strategy_stats"])
        assert "人手單／孤兒單 1 張" in row["detail"]
        assert st["strategies"]["drill_demo_a:v1"]["stats"]["max_drawdown_pct"] == 6.0
    finally:
        rig.close()
