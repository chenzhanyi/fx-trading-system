"""下單網關：全停新風險、全部平倉（兩步確認）與 P4 兩條遺留（券商端沒有止損、重啟後首份報價）。

測試台同 P3/P4（真網關 HTTP + 模擬下單 EA + 模擬券商，假時鐘），全部在臨時目錄。
"""
import dataclasses
import json

import pytest

import test_live_risk_gate as rg
from fx.live import drill
from fx.live.cli import request_close_all, write_control
from fx.live.risk_gate import RiskConfig, aggregate
from test_live_paper_compare import P, PSID, fills, paper_rig

A, B = rg.A, rg.B
SA, SB = "drill_demo_a:v1", "drill_demo_b:v1"
PIP = rg.PIP


@pytest.fixture
def tmp(tmp_path):
    return tmp_path


def ctl(rig, **payload):
    return write_control(rig.gw.cfg.directory, payload)


def kinds(rig, kind):
    return [e["data"] for e in rig.events(kind)]


def opens(rig, sid, leg):
    return [c for c in rig.gw.commands.values() if c["strategy"] == sid and c["action"] == "open" and c["leg_id"] == leg]


# ── 全停新風險 ───────────────────────────────────────────
def test_halt_blocks_new_risk_live_and_paper_reduce_passes_survives_restart_until_resume(tmp):
    rig = paper_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50), rg.L("L2", 50)])
        assert rig.settle()
        ctl(rig, action="halt", reason="測試全停", by="test")
        rig.run(2)
        assert rig.gw.manual_halt["reason"] == "測試全停" and kinds(rig, "manual_halt")[0]["by"] == "test"
        rg.put(rig, A, [rg.L("L1", 30), rg.L("L3", 50)])                 # L1 收緊、L2 全平、L3 新倉
        rg.put(rig, P, [rg.L("F1", 50)], engine="fx_next", risk_pct=1.0)  # 紙上新倉也擋
        rig.run(40)
        assert sorted((o["type"], o["sl"]) for o in rig.mine(A)) == [(0, round(1.08 - 30 * PIP, 5))]
        assert not opens(rig, SA, "L3") and "F1" not in rig.gw.paper.legs.get(PSID, {})
        assert any("人工全停" in n for n in rig.gw.status()["strategies"][SA]["notes"])
        st = rig.gw.status()
        assert st["halt"]["reason"] == "測試全停"
        rig.restart_gateway()                                           # 重放帳本：全停仍在
        assert rig.gw.manual_halt["reason"] == "測試全停"
        assert rig.wait_ready()
        rig.run(15)
        assert not opens(rig, SA, "L3")
        ctl(rig, action="resume", reason="測試：人工確認", strategy=None)
        rig.run(2)
        assert rig.gw.manual_halt is None and kinds(rig, "manual_resume")[0]["reason"] == "測試：人工確認"
        assert rig.settle()
        assert len(opens(rig, SA, "L3")) == 1 and "F1" in rig.gw.paper.legs[PSID]
    finally:
        rig.close()


def test_halt_and_drawdown_halt_resume_together_and_strategy_resume_does_not_lift_halt(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rig.gw._emit("breaker_trip", SA, None, {"rule": "consecutive", "losses": 6, "last": None})
        ok, _ = rig.gw.halt("測試", by="test")
        assert ok and rig.gw.halt("再一次", by="test")[0] and len(kinds(rig, "manual_halt")) == 1   # 冪等
        ok, msg = rig.gw.resume("只解策略", SA)
        assert ok and rig.gw.manual_halt is not None                    # 解策略熔斷不動人工全停
        rig.gw._emit("risk_halt", None, None, {"reason": "max_drawdown", "drawdown_pct": 16.0})
        ok, msg = rig.gw.resume("全部恢復")
        assert ok and rig.gw.manual_halt is None and rig.gw.risk.halted is None
        assert "解除人工全停" in msg and "峰值重設" in msg
        assert rig.gw.resume("沒有全停")[0] is False
        assert rig.gw.halt("  ")[0] is False
    finally:
        rig.close()


# ── 全部平倉 ─────────────────────────────────────────────
def _setup_book(rig):
    rig.run(3)
    assert rig.wait_ready()
    rg.put(rig, A, [rg.L("L1", 50), rg.L("L2", 50)], [drill._pend("P1", "long", "stop", 1.0830, 1.0780, None)])
    rg.put(rig, B, [rg.L("N1", 50, side="short")])
    rg.put(rig, P, [rg.L("F1", 50)], engine="fx_next", risk_pct=1.0)
    assert rig.settle()
    rig.broker.manual_order("EURUSD", 0, 0.05, 0)                    # 人手單
    rig.broker.manual_order("EURUSD", 1, 0.03, 777)                  # 孤兒單（不明 magic）
    rig.broker.manual_order("EURUSD", 1, 0.01, 20261002)             # 帶 B 的 magic、不在帳本（B 會被凍結）
    rig.run(35)
    assert SB in rig.gw.frozen and "F1" in rig.gw.paper.legs[PSID]


def test_close_all_two_step_closes_only_system_tickets_flattens_paper_and_never_reopens(tmp):
    rig = paper_rig(tmp)
    try:
        _setup_book(rig)
        seq_a = rig.gw.targets[SA]["seq"]
        sends = len(rig.broker.sends)
        ctl(rig, action="close_all_confirm", code="000000")            # 沒有請求的碼 ⟹ 拒
        rig.run(1)
        assert kinds(rig, "close_all_rejected")[0]["why"] == "沒有這個確認碼" and rig.gw.manual_halt is None
        out = request_close_all(rig.gw.cfg.directory, "測試全平", now=rig.clock())
        ctl(rig, action="close_all_confirm", code=out["code"])        # 同一輪讀到請求與確認：請求先
        rig.run(1)
        assert kinds(rig, "close_all_request")[0]["code"] == out["code"]
        conf = kinds(rig, "close_all_confirm")[0]
        assert conf["dry"] is False and conf["superseded"][SA] == seq_a
        assert conf["flatten"] == sorted([SA, SB, PSID]) and conf["paper"] == [PSID]
        assert len(conf["would_close"]["live"][SA]) == 3 and len(conf["would_close"]["live"][SB]) == 2
        assert rig.gw.manual_halt["source"] == "close_all"
        rig.run(60)
        left = sorted((o["magic"], o["comment"]) for o in rig.broker.orders.values())
        assert left == [(0, "manual"), (777, "manual")]                 # 人手單、孤兒單不動
        assert len(rig.broker.sends) == sends                           # 只平不開
        done = {e["strategy"] for e in rig.events("close_all_done")}
        assert {SA, SB, PSID} <= done and not rig.gw.flatten
        assert not rig.gw.paper.legs.get(PSID) and any(f.get("close_all") for f in fills(rig, "close"))
        cmds = [c for c in rig.gw.commands.values() if str(c["seq"]).startswith("closeall-")]
        assert {c["action"] for c in cmds} == {"close", "delete"} and all(c["state"] == "done" for c in cmds)
        assert all(c["magic"] in (20261001, 20261002) for c in cmds)
        # 舊目標被取代：留著它也不重開；全停中來的新目標也不開
        rig.run(20)
        assert rig.mine(A) == [] and rig.gw.status()["strategies"][SA]["hold"].startswith("目標 seq")
        rg.put(rig, A, [rg.L("L5", 50)])
        rig.run(20)
        assert not opens(rig, SA, "L5")
        # 重啟：重放即恢復，不重做；同一確認碼再確認 ⟹ 冪等
        n_cmds = len(rig.gw.commands)
        rig.restart_gateway()
        assert rig.gw.manual_halt is not None and not rig.gw.flatten and rig.gw.superseded[SA] == seq_a
        ctl(rig, action="close_all_confirm", code=out["code"])
        rig.run(10)
        assert len(kinds(rig, "close_all_confirm")) == 1 and len(rig.gw.commands) == n_cmds
        assert any("已確認過" in a["msg"] for a in rig.gw.alerts)
        # resume 之後只認更新的目標：L5 開，舊目標的 L1/L2 不回來
        assert rig.gw.resume("測試：恢復")[0]
        assert rig.settle()
        assert [c["leg_id"] for c in rig.gw.commands.values() if c["strategy"] == SA and c["action"] == "open"
                and c["state"] == "done"].count("L5") == 1
        assert len(rig.mine(A)) == 1
    finally:
        rig.close()


def test_close_all_expired_code_does_nothing(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        out = request_close_all(rig.gw.cfg.directory, "測試", now=rig.clock())
        rig.run(2)
        rig.clock.advance(61)
        ctl(rig, action="close_all_confirm", code=out["code"])
        rig.run(2)
        assert kinds(rig, "close_all_rejected")[-1]["why"] == "已過期"
        assert not kinds(rig, "close_all_confirm") and rig.gw.manual_halt is None and len(rig.mine(A)) == 1
    finally:
        rig.close()


def test_close_all_with_send_disabled_records_dry_and_sends_nothing(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        rig.gw.cfg = dataclasses.replace(rig.gw.cfg, send_enabled=False)
        out = request_close_all(rig.gw.cfg.directory, "測試", now=rig.clock())
        rig.run(1)
        ok, msg = rig.gw.close_all_confirm(out["code"], by="test")
        assert ok and "只算不送" in msg and "未送出" in msg
        conf = kinds(rig, "close_all_confirm")[0]
        assert conf["dry"] is True and conf["flatten"] == [] and len(conf["would_close"]["live"][SA]) == 1
        rig.run(30)
        assert len(rig.mine(A)) == 1 and rig.gw.manual_halt is not None
        assert not [c for c in rig.gw.commands.values() if str(c["seq"]).startswith("closeall-")]
    finally:
        rig.close()


def test_close_all_works_while_frozen_drawdown_halted_and_breaker_tripped(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)], [drill._pend("P1", "long", "stop", 1.0830, 1.0780, None)])
        assert rig.settle()
        rig.gw.freeze(SA, "測試")
        rig.gw._emit("breaker_trip", SA, None, {"rule": "consecutive", "losses": 6, "last": None})
        rig.gw._emit("risk_halt", None, None, {"reason": "max_drawdown", "drawdown_pct": 16.0})
        rig.ticking = False                                            # 行情陳舊也照平
        out = request_close_all(rig.gw.cfg.directory, "測試", now=rig.clock())
        rig.run(1)
        assert rig.gw.close_all_confirm(out["code"])[0]
        rig.run(40)
        assert rig.mine(A) == [] and SA not in rig.gw.flatten
    finally:
        rig.close()


def test_cli_and_menubar_controls_write_requests_for_the_running_gateway(tmp, monkeypatch, capsys):
    rig = rg.make_rig(tmp)
    try:
        monkeypatch.setattr("fx.live.routing.load", lambda *a, **k: rig.gw.cfg)
        from fx.data import config
        settings = dict(config.settings(), execution_owner={rig.gw.cfg.account.server: "mac"})
        monkeypatch.setattr(config, "settings", lambda: settings)
        from fx.cli import main as fx_main
        fx_main(["live", "gateway", "close-all", "--reason", "命令列測試", "--json"])
        out = json.loads(capsys.readouterr().out)
        assert len(out["code"]) == 6 and out["code"].isdigit() and out["expires_at"] > 0
        fx_main(["live", "gateway", "halt", "--reason", "命令列全停"])
        assert "已寫全停請求" in capsys.readouterr().out
        import importlib.util
        import sys
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("sm_test", Path(__file__).resolve().parents[1] / "scripts" /
                                                      "system_manager.py")
        sm = importlib.util.module_from_spec(spec)
        sys.modules["sm_test"] = sm
        spec.loader.exec_module(sm)
        r = sm.gateway_control("close-all-request", [])
        assert r["ok"] and len(r["code"]) == 6
        assert sm.gateway_control("halt", [])["ok"]
        with pytest.raises(ValueError):
            sm.gateway_control("close-all-confirm", ["../x"])
        with pytest.raises(ValueError):
            sm.gateway_control("open-everything", [])
        reqs = [json.loads(p.read_text(encoding="utf-8")) for p in (rig.gw.cfg.directory / "control").glob("*.json")]
        assert sorted(r["action"] for r in reqs) == ["close_all_request", "close_all_request", "halt", "halt"]
        assert {r["by"] for r in reqs} == {"cli", "menubar"}
    finally:
        rig.close()


def test_control_file_that_cannot_be_deleted_is_processed_once(tmp, monkeypatch):
    """處理完卻刪不掉（權限、被鎖）的控制檔：只處理一次、告警一次，不每輪重跑（第三輪審查 #2）。"""
    rig = rg.make_rig(tmp)
    try:
        calls = []
        real_halt = rig.gw.halt
        monkeypatch.setattr(rig.gw, "halt", lambda *a, **k: calls.append(1) or real_halt(*a, **k))
        path = ctl(rig, action="halt", reason="刪不掉", by="test")
        import pathlib
        real_unlink = pathlib.Path.unlink

        def unlink(self, *a, **k):
            if self.name == pathlib.Path(path).name:
                raise PermissionError("locked")
            return real_unlink(self, *a, **k)
        monkeypatch.setattr(pathlib.Path, "unlink", unlink)
        for _ in range(3):
            rig.gw._read_controls()
        assert len(calls) == 1 and pathlib.Path(path).exists()
        assert sum("刪不掉" in a["msg"] and "控制檔" in a["msg"] for a in rig.gw.alerts) == 1
    finally:
        rig.close()


# ── P4 遺留 A：券商端沒有止損的系統票據 ─────────────────────────
def test_stopless_system_ticket_resends_target_stop_immediately_without_freezing(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        (o,) = rig.mine(A)
        want = o["sl"]
        rig.broker.orders[o["ticket"]]["sl"] = 0.0                     # 例如補止損失敗、被人手刪掉
        rig.run(8)
        assert rig.broker.orders[o["ticket"]]["sl"] == want            # 下一份快照就對賬並補送
        assert any(e["data"]["why"] == "stop_missing" for e in rig.events("reconcile"))
        assert SA not in rig.gw.frozen
        assert any(c["action"] == "modify" and c["sl"] == want for c in rig.gw.commands.values())
    finally:
        rig.close()


def test_stopless_ticket_counts_at_least_cap_or_target_stop_and_alerts_after_a_cycle(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        (o,) = rig.mine(A)
        rig.gw.cfg = dataclasses.replace(rig.gw.cfg, send_enabled=False)   # 補送不出去 ⟹ 一直沒有止損
        rig.broker.orders[o["ticket"]]["sl"] = 0.0
        rig.run(8)
        items = rig.gw._holding_items(None, rig.gw._quotes())
        (it,) = [x for x in items if x["ref"] == f"#{o['ticket']}"]
        assert it["sl"] == 0.0 and it["target_sl"] == round(1.08 - 50 * PIP, 5)
        h = rig.gw.risk_status()["holding"]
        assert h["open_risk"] >= 0.01 * rig.broker.balance - 1e-6 and f"#{o['ticket']}" in h["stopless"]
        assert not kinds(rig, "stopless_ticket")
        rig.run(35)                                                    # 超過一個對賬週期仍沒有止損 ⟹ 告警
        (ev,) = kinds(rig, "stopless_ticket")
        assert ev["ticket"] == o["ticket"] and any("沒有止損" in a["msg"] for a in rig.gw.alerts)
        assert rig.gw.status()["stopless"][0]["ticket"] == o["ticket"]
    finally:
        rig.close()


def test_stopless_risk_is_max_of_cap_and_target_stop_distance():
    EUR = rg.EUR
    base = {"cfg": RiskConfig().normalized(), "quotes": {"EURUSD": {"bid": 1.08, "ask": 1.0801}},
            "specs": {"EURUSD": EUR}, "account": {"currency": "USD", "equity": 10000.0}}

    def risk(**it):
        item = {"ref": "#1", "sym": "EURUSD", "side": "long", "kind": "position", "lots": 1.0, "entry": 1.08,
                "sl": 0.0, "mark": 1.08, **it}
        return aggregate({**base, "items": [item]})["open_risk"]
    assert risk() == 100.0                                             # 沒有止損、沒有目標止損：單筆上限 1%
    assert risk(target_sl=1.075) == round((0.005 + 1.6 * PIP) * 100000, 6)   # 目標止損距離較大 ⟹ 取它
    assert risk(lots=0.01, target_sl=1.075) == 100.0                   # 目標止損距離較小 ⟹ 仍按上限
    assert risk(side="short", target_sl=1.085) == round((0.005 + 1.6 * PIP) * 100000, 6)
    assert risk(target_sl=1.09) == 100.0                               # 目標止損在錯側（已鎖利）⟹ 上限


# ── P4 遺留 B：重啟／重連後的首份報價 ──────────────────────────
def test_after_restart_new_risk_waits_for_two_fresh_books_reduce_passes_at_once(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        assert kinds(rig, "risk_ready")[0]["why"] == "gateway_start"
        rg.put(rig, A, [rg.L("L1", 50), rg.L("L2", 50)])
        assert rig.settle()
        rig.restart_gateway()
        n_ready = len(kinds(rig, "risk_ready"))
        rig.ticking = False                                            # 報價凍住：首份報價不算新鮮
        rg.put(rig, A, [rg.L("L1", 50), rg.L("L3", 50)])               # L2 全平（減倉）、L3 新倉
        rig.run(30)
        assert len(rig.mine(A)) == 1 and not opens(rig, SA, "L3")       # 減倉立刻放行；新倉等就緒
        st = rig.gw.status()
        assert st["ready"]["ready"] is False and "尚未就緒" in st["ready"]["note"]
        assert any("尚未就緒" in n for n in st["strategies"][SA]["notes"])
        assert len(kinds(rig, "risk_ready")) == n_ready and kinds(rig, "risk_wait")
        rig.ticking = True
        assert rig.settle()
        ready = kinds(rig, "risk_ready")[n_ready:]
        assert len(ready) == 1 and ready[0]["fresh_books"] >= 2 and ready[0]["why"] == "gateway_start"
        assert len(opens(rig, SA, "L3")) == 1 and len(rig.mine(A)) == 2
    finally:
        rig.close()


def test_ea_reconnect_resets_readiness(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rig.restart_ea()                                               # EA 重啟 ⟹ 新 boot ⟹ 重新等
        rig.ticking = False
        rig.run(12)
        assert rig.gw.ready_note() is not None and kinds(rig, "risk_wait")[-1]["why"] == "ea_reconnect"
        rig.ticking = True
        assert rig.wait_ready()
        assert kinds(rig, "risk_ready")[-1]["why"] == "ea_reconnect"
    finally:
        rig.close()


# ── 12-06 外部審查：帳本票據在券商端消失（止損觸發）⟹ 下一份快照就對賬，不等 30 秒週期 ─────────
def test_ticket_gone_at_broker_reconciles_on_next_book(tmp):
    rig = rg.make_rig(tmp)
    try:
        rig.run(3)
        assert rig.wait_ready()
        rg.put(rig, A, [rg.L("L1", 50)])
        assert rig.settle()
        (o,) = rig.mine(A)
        sym = o["sym"]
        assert o["sl"] and o["type"] == 0
        rig.broker.set_price(sym, o["sl"] - 0.001)                      # 多單止損觸發
        assert not rig.mine(A)
        rig.run(4)                                                      # 遠少於 reconcile_s
        assert any(e["data"]["why"] == "ticket_gone" for e in rig.events("reconcile"))
        assert not rig.gw.legs.get(SA)
        assert SA not in rig.gw.frozen
    finally:
        rig.close()


def _load_sm():
    import importlib.util
    import sys
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("sm_recovery_test", Path(__file__).resolve().parents[1] / "scripts" /
                                                  "system_manager.py")
    sm = importlib.util.module_from_spec(spec)
    sys.modules["sm_recovery_test"] = sm
    spec.loader.exec_module(sm)
    return sm


def test_menubar_recovery_lists_and_writes_resume_and_unfreeze(tmp, monkeypatch):
    """選單列「解除全停／熔斷…」：列出可解除項目；resume／unfreeze 寫控制檔，網關照原路徑記帳本。"""
    rig = rg.make_rig(tmp)
    try:
        monkeypatch.setattr("fx.live.routing.load", lambda *a, **k: rig.gw.cfg)
        from fx.data import config
        settings = dict(config.settings(), execution_owner={rig.gw.cfg.account.server: "mac"})
        monkeypatch.setattr(config, "settings", lambda: settings)
        sm = _load_sm()
        directory = rig.gw.cfg.directory
        (directory / "status.json").write_text(json.dumps({
            "updated_at": "2026-12-07T00:00:00Z",
            "halt": {"reason": "選單列：暫停所有新風險"},
            "risk": {"halted": None, "daily_locked": True},
            "close_all": {"in_progress": []},
            "strategies": {SA: {"breaker": {"consecutive": {"losses": 6}, "daily": {"pct": 1.6}}, "frozen": None},
                           SB: {"breaker": None, "frozen": "對賬不一致"}},
            "paper": {"strategies": {}}}, ensure_ascii=False), encoding="utf-8")
        out = sm.gateway_control("recovery-options", [])
        kinds = [(o["kind"], o["strategy"]) for o in out["options"]]
        assert kinds == [("resume", None), ("resume", SA), ("unfreeze", SB)]
        assert "人工全停" in out["options"][0]["label"] and "連虧熔斷" in out["options"][1]["label"]
        assert any("當日虧損鎖" in n for n in out["notes"]) and any("日虧熔斷" in n for n in out["notes"])

        assert sm.gateway_control("resume", ["測試恢復"])["ok"]
        assert sm.gateway_control("resume", ["測試恢復", SA])["ok"]
        assert sm.gateway_control("unfreeze", [SB])["ok"]
        for bad in (("resume", [" "]), ("resume", []), ("resume", ["x", "沒有這條"]), ("unfreeze", ["沒有這條"]),
                    ("unfreeze", []), ("recovery-options", ["x"])):
            with pytest.raises(ValueError):
                sm.gateway_control(*bad)
        reqs = sorted((json.loads(p.read_text(encoding="utf-8")) for p in (directory / "control").glob("*.json")),
                      key=lambda r: (r["action"], str(r.get("strategy"))))
        assert [(r["action"], r.get("strategy")) for r in reqs] == [("resume", None), ("resume", SA), ("unfreeze", SB)]
        assert all(r["by"] == "menubar" for r in reqs) and reqs[0]["reason"] == "選單列：測試恢復"

        # 網關照常讀這些控制檔：先全停、凍結 SB，再處理選單列寫的恢復與解凍
        assert rig.gw.halt("先全停", by="test")[0]
        rig.gw.freeze(SB, "測試凍結")
        rig.gw._read_controls()
        assert rig.gw.manual_halt is None and SB not in rig.gw.frozen
    finally:
        rig.close()


def test_recovery_options_without_status_file_reports_not_ok(tmp, monkeypatch):
    rig = rg.make_rig(tmp)
    try:
        monkeypatch.setattr("fx.live.routing.load", lambda *a, **k: rig.gw.cfg)
        sm = _load_sm()
        (rig.gw.cfg.directory / "status.json").unlink(missing_ok=True)
        out = sm.gateway_control("recovery-options", [])
        assert out["ok"] is False and out["options"] == []
    finally:
        rig.close()
