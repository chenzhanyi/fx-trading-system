"""Integration boundaries for the J.A.R.V.I.S. workspace."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fx.risk.account import Account
from fx.risk.config import Config
from fx.risk.monitor import PortfolioMonitor
from fx.risk.rules import Intent, Market, RiskState, decide
from fx.web import core_assistant as assistant
from fx.web.api import ApiError
from fx.web.service_logs import service_logs
from fx.web.server import Handler


@pytest.mark.parametrize("values,reason", [
    ({"enabled": False, "spread_fallback_pips": {"EURUSD": 1.6}}, "risk_buffer_pips"),
    ({"enabled": True, "max_positions": -1}, "max_positions"),
])
def test_invalid_portfolio_settings_leave_console_running_and_explain_disabled_controls(tmp_path, monkeypatch, values, reason):
    import sys
    from fx.data import config
    from fx.operations import batches
    from fx.web import server

    database = tmp_path / "portfolio.sqlite3"
    settings = {"risk_account": {**values, "database": str(database)}}
    srv = MagicMock()
    srv.server_address = ("127.0.0.1", 0)
    srv.gen = srv.inbox = None
    srv.token = "unit-token"
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "settings", lambda: settings)
    monkeypatch.setattr(server, "make_server", lambda *a, **kw: srv)
    monkeypatch.setattr(batches, "BatchOperations", MagicMock())
    monkeypatch.setattr(batches, "ConsoleBatchScheduler", MagicMock())
    monkeypatch.setitem(sys.modules, "main_batch_coordinator", SimpleNamespace(read_quota=lambda: None))
    monkeypatch.setattr(sys, "path", [str(tmp_path / "scripts"), *sys.path])
    monkeypatch.setattr(server.signal, "signal", lambda *a: None)
    monkeypatch.setattr(server, "_close_ssh_masters", lambda: None)
    server.serve(0)
    srv.serve_forever.assert_called_once_with()

    monitor = srv.portfolio_monitor
    from fx.risk.service import PortfolioClient
    assert isinstance(monitor, PortfolioClient) and not hasattr(monitor, "observe")
    assert monitor.snapshot["error"] == monitor.config_error
    handler = Handler.__new__(Handler)
    handler.server = srv
    handler.headers = {"X-FX-Token": srv.token}
    status, snap = handler._api("GET", "/api/operations/shadow-guard", {})
    assert status == 200 and snap["enabled"] is False and snap["revision"] is None and reason in snap["error"]
    for path in ("/api/risk/account", "/api/risk/account/decision/d-1"):
        with pytest.raises(ApiError) as error:
            handler._api("GET", path, {})
        assert error.value.status == 503 and error.value.message == snap["error"]
    handler._read_json = lambda limit: {"mode": "halted", "revision": 0}
    with pytest.raises(ApiError) as error:
        handler._api("POST", "/api/operations/shadow-guard", {})
    assert error.value.status == 503 and error.value.message == snap["error"]
    assert not database.exists() and not database.with_name(database.name + ".monitor").exists()


@pytest.mark.parametrize("mode", ["reduce_only", "halted"])
def test_manual_guard_rejects_entries_and_preserves_exits(mode):
    cfg = Config.from_dict({"enabled": True})
    entry = Intent("open", "EURUSD", "long", 1.1, 1.099, .01, 100000, .0001, 100)
    market = Market(100, 100)
    normal = RiskState(10000, 10000, 10000)
    assert decide(normal, entry, market, cfg).accepted
    guarded = replace(normal, manual_mode=mode)
    assert "manual_" + mode in decide(guarded, entry, market, cfg).reasons
    for kind in ("reduce", "release", "protective", "stop", "take_profit"):
        assert decide(guarded, replace(entry, kind=kind), market, cfg).accepted
    assert not decide(replace(normal, halted=True), entry, market, cfg).accepted


def test_guard_single_revision_survives_race_restart_and_replay(tmp_path):
    cfg = Config.from_dict({"enabled": True, "effective_from": "2026-11-26T00:00:00Z"})
    path = tmp_path / "sim.sqlite3"
    acct = Account(cfg, path, [])
    def try_mode(value):
        try:
            return acct.manual_mode(value, 0, now="2026-11-26T01:00:00Z")["state"]["manual_mode"]
        except ValueError:
            return None
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(try_mode, ["reduce_only", "halted"]))
    mode, = [r for r in results if r]
    resumed = Account(cfg, path, [])
    result = resumed.advance(now="2026-11-26T01:01:00Z", state_only=True)
    assert set(result) == {"state"} and result["state"]["manual_mode"] == mode
    assert resumed.manual_mode(mode, 1, now="2026-11-26T01:02:00Z")["state"]["manual_revision"] == 1
    resumed.halt(now="2026-11-26T01:03:00Z")
    state = resumed.manual_mode("allow", 1, now="2026-11-26T01:04:00Z")["state"]
    assert state["manual_revision"] == 2 and state["halted"]
    assert resumed.compare(tmp_path / "replay.sqlite3")["equal"]
    with pytest.raises(ValueError):
        resumed.manual_mode("allow", True)


def test_monitor_reads_one_fresh_pause_snapshot_and_requires_reinclusion(tmp_path, monkeypatch):
    from fx.shadow import feed, pass_receipt, pause_status
    from fx.shadow.journal import Journal

    shadow = tmp_path / "shadow"
    now = datetime.now(timezone.utc).isoformat()
    settings = {"risk_account": {"enabled": True, "effective_from": now, "database": "account.sqlite3"},
                "shadow": {"directory": str(shadow)}}
    for name, symbol in (("receipt", "EURUSD"), ("route", "XAUUSD")):
        journal = Journal(shadow / name)
        journal.create({"id": name, "symbol": symbol, "initial_balance": 10000}, b"")
        journal.set_status({"state": "current", "as_of": now})
    receipt = tmp_path / pause_status.RECEIPT
    receipt.parent.mkdir(parents=True)
    evidence = {"schema": pass_receipt.RECEIPT_SCHEMA, "source_sha256": pass_receipt.CURRENT_SOURCE_SHA256,
                "ledger_root": str(shadow), "last_inspection_utc": now}
    def write_receipt(state, reasons):
        receipt.write_text(json.dumps({**evidence, "inspection_state": state, "pending_reasons": reasons}))

    monkeypatch.setenv("FX_SHADOW_DIR", str(shadow))
    route_mode = "merged"
    snapshots = []
    def load_routes():
        snapshots.append(route_mode)
        return {"XAUUSD": {"enabled": True, "mode": route_mode}}
    monkeypatch.setattr(feed, "load_routes", load_routes)
    write_receipt("ok", [])
    monitor = PortfolioMonitor(settings, tmp_path)
    assert monitor.observe()["included"] == {"receipt": True, "route": True}
    write_receipt("waiting", ["receipt：等待同步"])
    route_mode = "paused"
    assert monitor.observe()["included"] == {"receipt": False, "route": False}
    route_mode = "merged"
    write_receipt("ok", [])
    assert monitor.observe()["included"] == {"receipt": False, "route": False}
    assert snapshots == ["merged", "paused", "merged"]
    monitor.account.include("route")
    assert monitor.observe()["included"] == {"receipt": False, "route": True}
    assert monitor.account.compare(tmp_path / "replay.sqlite3")["equal"]


def test_log_stream_is_bounded_and_sensitive_records_are_hidden(tmp_path):
    logs = tmp_path / ".cache/service-manager/logs"
    logs.mkdir(parents=True)
    (logs / "console.out.log").write_text("line\n" * 90 + "Authorization: private\nreal last line\n")
    (logs / "console.err.log").symlink_to(logs / "console.out.log")
    streams = service_logs(tmp_path, "console")["streams"]
    assert streams["err"]["state"] == "unavailable"
    assert len(streams["out"]["lines"]) == 18
    assert streams["out"]["lines"][-1] == "real last line"
    assert "private" not in json.dumps(streams)
    with pytest.raises(ApiError):
        service_logs(tmp_path, "../console")
    assert service_logs(tmp_path, "edge-pull-office")["streams"]["out"]["state"] == "missing"
    (logs / "genflow.out.log").write_text("已讀取收件計畫\n")
    assert service_logs(tmp_path, "genflow")["streams"]["out"]["lines"] == ["已讀取收件計畫"]


def test_model_prepares_canonical_request_without_executing(monkeypatch):
    handler = SimpleNamespace(server=SimpleNamespace(portfolio_monitor=SimpleNamespace(
        snapshot={"enabled": True, "revision": 9, "mode": "allow"}), inbox=None),
        _api=lambda method, path, query: (200, [] if path == "/api/shadow" else {}))
    proposal = {"answer": "請核對模擬護欄", "action": "guard", "target": "", "value": "halted"}
    monkeypatch.setattr(assistant, "_model", lambda *_: proposal)
    result = assistant.reply(handler, {"question": "暫停模擬新入場"})
    assert result["proposal"]["body"] == {"mode": "halted", "revision": 9}
    assert result["proposal"]["path"] == "/api/operations/shadow-guard"
    proposal.update(action="form", target="strategy", value="alpha")
    assert assistant.reply(handler, {"question": "編輯策略"})["proposal"]["href"] == "#/strategies/alpha"
    proposal.update(action="open", target="https://elsewhere", value="")
    assert assistant.reply(handler, {"question": "導航"})["proposal"] is None
    proposal.update(action="undefined-operation")
    with pytest.raises(ApiError):
        assistant.reply(handler, {"question": "操作"})
    with pytest.raises(ApiError):
        assistant.reply(handler, {"question": "test", "path": "/api/anything"})


def test_assistant_rechecks_the_guard_snapshot_seen_by_the_model(monkeypatch):
    monitor = SimpleNamespace(snapshot={"enabled": True, "revision": 3, "mode": "reduce_only", "error": None})
    handler = SimpleNamespace(server=SimpleNamespace(portfolio_monitor=monitor, inbox=None),
                              _api=lambda *_: (200, {}))
    def model(question, history, facts):
        assert facts["portfolio"]["revision"] == 3
        monitor.snapshot = {**monitor.snapshot, "mode": "halted", "revision": 4}
        return {"answer": "恢復只減倉的帳戶", "action": "guard", "target": "", "value": "allow"}
    monkeypatch.setattr(assistant, "_model", model)
    reply = assistant.reply(handler, {"question": "恢復人工護欄"})
    assert reply["proposal"] is None and "重新查詢" in reply["answer"]

    monitor.snapshot = {"enabled": True, "mode": "reduce_only", "revision": 5, "error": "巡檢錯誤"}
    proposal = {"answer": "請確認人工護欄", "action": "guard", "target": "", "value": "allow"}
    monkeypatch.setattr(assistant, "_model", lambda *_: proposal)
    assert assistant.reply(handler, {"question": "解除限制"})["proposal"] is None
    proposal["value"] = "halted"
    assert assistant.reply(handler, {"question": "停入場"})["proposal"]["body"] == {"mode": "halted", "revision": 5}


def test_shadow_eligibility_query_and_whole_catalog_enrollment_are_distinct(monkeypatch):
    def read(method, path, query):
        assert method == "GET"
        if path == "/api/shadow/_auto":
            return 200, {"last_scan": "2026-12-04", "pending": [{"strategy": "alpha", "reason": "容量不足"}]}
        return 200, [] if path == "/api/shadow" else {}
    handler = SimpleNamespace(server=SimpleNamespace(portfolio_monitor=None, inbox=None), _api=read)
    action = {"answer": "上次掃描等待容量", "action": "shadow_scan", "target": "", "value": ""}
    def model(question, history, facts):
        assert facts["shadow_enrollment"]["pending"] == [{"strategy": "alpha", "reason": "容量不足"}]
        return action
    monkeypatch.setattr(assistant, "_model", model)
    assert assistant.reply(handler, {"question": "查詢 alpha 影子資格"})["proposal"] == {
        "kind": "open", "href": "#/shadow"}
    action.update(action="shadow_enroll", target="alpha")
    assert assistant.reply(handler, {"question": "加入 alpha 影子"})["proposal"] is None
    action["target"] = "all"
    for query in ("查詢哪些影子策略符合納入資格", "列出所有策略自動納入的情形", "加入 alpha 影子"):
        assert assistant.reply(handler, {"question": query})["proposal"] is None
    confirm = assistant.reply(handler, {"question": "整個策略庫自動納入影子並指派"})["proposal"]
    assert (confirm["kind"], confirm["target"], confirm["path"], confirm["body"]) == (
        "confirm", "all", "/api/shadow/_auto", {})
    assert all(word in confirm["label"] for word in ("整個策略庫", "建立", "指派"))


@pytest.mark.parametrize("path", ["/api/operations/assistant", "/api/operations/shadow-guard"])
def test_core_write_routes_require_console_token(path):
    handler = Handler.__new__(Handler)
    handler.server = SimpleNamespace(console=object(), portfolio_monitor=object(), token="console-test")
    handler.headers = {}
    with pytest.raises(ApiError) as error:
        handler._console("POST", path)
    assert error.value.status == 403
