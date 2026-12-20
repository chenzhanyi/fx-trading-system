"""試跑品種（2026-12-08 用戶：K 線驅動的想法可手動選品種）與非外匯原文跳過後的自動重寫。全部在 tmp。"""
from __future__ import annotations

from pathlib import Path

import pytest

from fx.data import config
from fx.genflow import state as stt
from fx.genflow.flow import Flow, GenConfig
from fx.inbox.plan import PlanError
from fx.inbox.service import Inbox
from fx.inbox.store import Store, code_for
from test_inbox_ingest import _flow, _packet_text, _scan_inbox


def test_variant_codes_are_stable_suffixed_and_reserved(tmp_path):
    store = Store(tmp_path / "s.json")
    key = "AbCdEfGhIjK:I01"
    xau = store.assign_code(key, set(), symbol="XAUUSD")
    assert xau == code_for(key) + "_xau"
    assert store.assign_code(key, set(), symbol="XAUUSD") == xau
    assert store.assign_code(key, set()) == code_for(key)               # 原代號不受影響
    assert store.taken_codes()[xau] == key
    store.record_import(key, code=xau, fingerprint="f" * 64, plan="p", source_path="x", symbol="XAUUSD")
    rec = store.read()["ideas"][key]
    assert rec["variants"]["XAUUSD"]["imported_at"] and "imported_at" not in rec


def _inbox(tmp_path):
    flow = _flow(tmp_path)
    directory, _, index = _scan_inbox(tmp_path, _packet_text(multi_timeframe=False))
    inbox = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    inbox.plan.shutdown()
    return flow, inbox, index["ideas"][0]


def test_all_symbols_mode_generates_one_strategy_per_symbol(tmp_path):
    flow, inbox, row = _inbox(tmp_path)
    try:
        assert row["symbol"] == "EURUSD"
        res = inbox.create([row["key"]], {"symbol_mode": "all", "parallel": 1})
        items = res["plan"]["items"]
        assert sorted(it["symbol"] for it in items) == sorted(flow.symbols)
        flow.cfg.max_parallel = 2
        inbox.plan.data["active"]["settings"]["parallel"] = 2
        inbox.plan.tick()
        plan = inbox.plan.status()["plan"]
        codes = {it["symbol"]: it["code"] for it in plan["items"]}
        assert codes["EURUSD"] == code_for(row["key"]) and codes["XAUUSD"] == code_for(row["key"]) + "_xau"
        for sym, code in codes.items():
            st = stt.read(flow.root / code)
            assert st["symbol"] == sym and st["origin"]["key"] == row["key"]
        assert stt.read(flow.root / codes["XAUUSD"])["origin"]["symbol_from"] == "EURUSD"
        listed = next(i for i in inbox.list()["ideas"] if i["key"] == row["key"])
        assert listed["code"] == codes["EURUSD"] and listed["variants"] == {"XAUUSD": codes["XAUUSD"]}

        # 再建一個只跑 XAUUSD 的計劃：已有試跑版本 ⟹ 跳過，不重複導入
        inbox.plan.cancel()
        again = inbox.create([row["key"]], {"symbol_mode": "XAUUSD"})["plan"]
        assert again["counts"] == {"skipped": 1}
    finally:
        inbox.shutdown()
        flow.shutdown()


def test_single_symbol_override_and_validation(tmp_path):
    flow, inbox, row = _inbox(tmp_path)
    try:
        with pytest.raises(PlanError):
            inbox.create([row["key"]], {"symbol_mode": "BTCUSD"})
        with pytest.raises(PlanError):
            inbox.resolve_source({"key": row["key"], "fingerprint": row["fingerprint"], "symbol": "BTCUSD"})
        inbox.create([row["key"]], {"symbol_mode": "XAUUSD"})
        inbox.plan.tick()
        (item,) = inbox.plan.status()["plan"]["items"]
        assert item["code"].endswith("_xau") and stt.read(flow.root / item["code"])["symbol"] == "XAUUSD"
        assert not (flow.root / code_for(row["key"])).exists()
    finally:
        inbox.shutdown()
        flow.shutdown()


def _ai_flow(tmp_path: Path) -> Flow:
    cfg = GenConfig(max_parallel=1, log_dir=str(tmp_path / "logs"), git_commit=False, os_sandbox=False,
                    model="opus", effort="low", ai_autopilot=True)
    return Flow(tmp_path / "strategies", cfg=cfg, symbols=config.symbols(), data_dir=tmp_path / "data",
                ws_root=tmp_path / "ws", start_workers=False, git=False)


@pytest.mark.parametrize(("note", "due"), [
    ("引擎做不到，已跳過：EURUSD 單品種引擎無法取得三條美股指數以計算各自的 39 週均線", True),
    ("引擎做不到，已跳過：原文要求逐根成交量計算 VWAP", False),
])
def test_non_forex_skip_is_rewritten_once_in_ai_mode(tmp_path, note, due):
    flow = _ai_flow(tmp_path)
    try:
        d = stt.create(flow.root, code="port_me", text="原文", symbol="EURUSD", tf_hint=None, auto_freeze=True,
                       filename=None, ruling_mode="ai")
        stt.update(d, state="skipped", state_note=note)
        assert flow.ai_will_advance(stt.read(d), d) is due
        flow.ai_scan()
        st = stt.read(d)
        if not due:
            assert st["state"] == "skipped"
            return
        assert st["state"] == "queued" and st["queued_step"] == "sheet" and st["market_port_retry"] is True
        # 重寫後又被跳過：不再自動重來
        flow.cancel(["port_me"])
        stt.update(d, state="skipped", state_note=note)
        assert flow.ai_will_advance(stt.read(d), d) is False
    finally:
        flow.shutdown()



@pytest.mark.parametrize("existing", [False, True])
def test_variant_code_collision_uses_full_symbol_then_unique_suffix(tmp_path, existing):
    store = Store(tmp_path / "s.json")
    key = "AbCdEfGhIjK:I01"
    base = code_for(key)
    first = store.assign_code(key, set(), symbol="USDJPY")
    dirs = {first} if existing else set()
    second = store.assign_code(key, dirs, symbol="USDCAD")
    assert (first, second) == (base + "_usd", base + "_usdcad")
    blocked = base + "_usdchf"
    third = store.assign_code(key, {blocked}, symbol="USDCHF")
    assert third not in {first, second, blocked} and len(third) <= 48
    for symbol, code in [("USDJPY", first), ("USDCAD", second), ("USDCHF", third)]:
        assert Store(store.path).assign_code(key, {code}, symbol=symbol) == code
    assert store.assign_code(key, set()) == base
