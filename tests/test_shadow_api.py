"""Token protected web registration of isolated shadow pipelines."""
from __future__ import annotations

import http.client
import copy
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fx.data import config
from fx.stratgen.freeze import deps_sha256
from fx.stratgen.sheet import file_sha256, sheet_sha256
from fx.web.server import make_server


def _strategy(root: Path, *, frozen=True):
    d = root / "sample"
    d.mkdir(parents=True)
    sheet = d / "規則單.md"
    sheet.write_text("# Sample\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | EURUSD |\n| 判定週期 | M1 |\n")
    code = d / "strategy.py"
    code.write_text("from fx.backtest import Open\nDEFAULTS = {}\nclass Strategy:\n    def on_bar(self, ctx): return None\n")
    if frozen:
        (d / "凍結.json").write_text(json.dumps({"current": {"version": 1, "frozen_at": "2024-07-10T09:59:00Z",
                                                                  "sheet_sha256": sheet_sha256(sheet),
                                                                  "code_sha256": file_sha256(code)}}))
    return d


def _request(server, method, path, payload=None, token=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
    headers = {"Host": f"127.0.0.1:{server.server_address[1]}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-FX-Token"] = token
    conn.request(method, path, json.dumps(payload) if payload is not None else None, headers)
    response = conn.getresponse()
    result = json.loads(response.read())
    conn.close()
    return response.status, result


@pytest.fixture
def site(tmp_path, monkeypatch):
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    _strategy(strategies)
    monkeypatch.setenv("FX_SHADOW_DIR", str(tmp_path / "shadow"))
    state = tmp_path / "bridge.json"
    state.write_text(json.dumps({"running": False, "updated_at": "2024-01-01T00:00:00+00:00",
                                 "sources": {"broker-demo": {"last_seen": "2024-01-01T00:00:00+00:00",
                                                               "symbols": {"EURUSD": {"last_bar": "2024-01-01T00:00:00+00:00"}}}}}))
    srv = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data",
                      segments={"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
                                "holdout": ["2024-01-01", None]}, symbols=config.symbols(), registry={},
                      strategies_dir=strategies, gen=None, token="test-token",
                      console_opts={"roadmap_path": config.ROOT / "config" / "roadmap.yaml",
                                    "holdout_log": tmp_path / "h", "validation_log": tmp_path / "v",
                                    "cache_dir": tmp_path / "cache", "settings": config.settings(),
                                    "git_root": tmp_path, "bridge_state": state, "live_dir": tmp_path / "live"})
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.jobs.shutdown()
    srv.server_close()


def test_shadow_add_requires_token(site):
    payload = {"name": "ui-test", "strategy": "sample", "source": "broker-demo", "version": 1}
    status, out = _request(site, "POST", "/api/shadow/add", payload)
    assert status == 403 and out["error"]


def _source_backtest(site):
    run = site.app.runs_dir / "sample-run"
    run.mkdir(parents=True)
    current = json.loads((site.app.strategies_dir / "sample" / "凍結.json").read_text())["current"]
    params = {"strategy_key": "sample", "strategy_freeze": {"status": "frozen", **current}, "strategy_params": {},
              "symbol": "EURUSD", "timeframe": "M1", "start": "2019-01-01", "warmup_from": "2018-12-02",
              "deps_sha256": deps_sha256()["combined"], "day_boundary": "America/New_York 17:00",
              "sizing": "risk", "risk_pct": 1, "initial_balance": 10000, "cost_model": "data",
              "spread_floor_enabled": False, "commission_usd_per_lot": 0, "trade_through_pips": 0, "slippage_pips": 0}
    path = run / "params.json"
    path.write_text(json.dumps(params))
    return path, params


@pytest.mark.parametrize("legacy", [False, True])
def test_depleted_source_is_read_only_and_cannot_start_shadow(site, tmp_path, legacy):
    from fx.web.api import run_detail

    path, _ = _source_backtest(site)
    event = {"trade_id": 1, "balance": -5, "time": "2019-01-02T00:00:00Z", "partial_exit": False}
    old = [{"trade_id": 1, "exit_time": event["time"], "balance_after": -5},
           {"trade_id": 2, "exit_time": "2019-01-03T00:00:00Z", "balance_after": 12000}]
    summary = path.with_name("summary.json")
    summary.write_text(json.dumps({} if legacy else {"balance_depletion": event}))
    trades = path.with_name("trades.json")
    trades.write_text(json.dumps(old if legacy else old[:1]))
    original = (summary.read_bytes(), trades.read_bytes())
    detail = run_detail(site.app, "sample-run")[1]
    assert detail["legacy_balance_depletion"] == (event if legacy else None)
    status, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    assert status == 200 and not choice["eligible"] and "耗盡" in choice["reason"]
    assert original == (summary.read_bytes(), trades.read_bytes())
    assert not list((tmp_path / "shadow").glob("*/ledger.sqlite3"))


def test_shadow_from_run_uses_manual_registration_and_recovers_on_repeat(site, tmp_path):
    _source_backtest(site)
    status, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    assert status == 200 and choice["eligible"] and choice["version"] == 1
    assert not (tmp_path / "shadow" / choice["name"]).exists()
    payload = {"run_id": "sample-run", "name": choice["name"], "strategy": "sample", "source": "broker-demo", "version": 1}
    assert _request(site, "POST", "/api/shadow/add", payload)[0] == 403
    status, added = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 201 and added["config"]["source_run"] == "sample-run"
    assert added["config"]["sizing"]["risk_pct"] == 1 and added["config"]["version"] == 1
    status, again = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 200 and again["existing"] and again["id"] == added["id"]
    assert len(list((tmp_path / "shadow").glob("*/ledger.sqlite3"))) == 1

    # The original pipeline remains discoverable after the strategy advances or the feed disappears.
    freeze_path = site.app.strategies_dir / "sample" / "凍結.json"
    frozen = json.loads(freeze_path.read_text())
    frozen["current"]["version"] += 1
    freeze_path.write_text(json.dumps(frozen))
    site.console.bridge_view = lambda: {"sources": []}
    status, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    assert status == 200 and not choice["eligible"] and choice["existing_pipeline"] == added["id"]
    assert _request(site, "POST", "/api/shadow/add", payload, "test-token")[0] == 200
    for change in ({"source": "other"}, {"version": 2}, {"strategy": "other"}, {"name": "other"}):
        assert _request(site, "POST", "/api/shadow/add", {**payload, **change}, "test-token")[0] == 409
    assert len(list((tmp_path / "shadow").glob("*/ledger.sqlite3"))) == 1


def test_shadow_from_run_rechecks_saved_evidence_at_submission(site, tmp_path):
    path, params = _source_backtest(site)
    _, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    payload = {"run_id": "sample-run", "name": choice["name"], "strategy": "sample", "source": "broker-demo", "version": 1}
    assert _request(site, "POST", "/api/shadow/add", {**payload, "strategy": "another"}, "test-token")[0] == 409
    for change, reason in [
        ({"strategy_freeze": {**params["strategy_freeze"], "version": 2}}, "v2"),
        ({"strategy_freeze": {**params["strategy_freeze"], "code_sha256": "0" * 64}}, "指紋"),
        ({"strategy_freeze": {}}, "凍結版本"), ({"strategy_key": None}, "策略代號"),
        ({"strategy_params": {"x": 7}}, "回測參數"), ({"timeframe": "H4"}, "週期"),
        ({"sizing": "fixed", "lots": 1}, "倉位"), ({"initial_balance": 100}, "初始資金"),
        ({"slippage_pips": 1}, "滑點"), ({"spread_floor_enabled": True, "spread_floor_pips": 1}, "點差下限"),
        ({"commission_usd_per_lot": None}, "佣金"), ({"warmup_days": 5}, "暖機"),
        ({"warmup_days": 30, "warmup_from": "2018-12-03"}, "暖機"),
        ({"deps_sha256": None}, "引擎"), ({"deps_sha256": "0" * 64}, "引擎"),
        ({"spread_source": "fixed"}, "點差來源"), ({"spread_floor_pips": 1}, "點差下限"),
        ({"day_boundary": "UTC 00:00"}, "日界線"),
        ({"quote_digits": True}, "報價精度"), ({"quote_digits": None}, "報價精度"),
    ]:
        path.write_text(json.dumps({**params, **change}))
        status, denied = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
        message = denied["reason"] + "、".join(denied.get("differences", []))
        assert status == 200 and not denied["eligible"] and reason in message
        status, err = _request(site, "POST", "/api/shadow/add", payload, "test-token")
        assert status == 409 and err["error"] == message
    assert not list((tmp_path / "shadow").glob("*/ledger.sqlite3"))


def test_shadow_from_run_pins_engine_at_registration(site, tmp_path, monkeypatch):
    from fx.shadow import runner
    _source_backtest(site)
    _, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    monkeypatch.setattr(runner, "deps_sha256", lambda: {"combined": "0" * 64})
    payload = {"run_id": "sample-run", "name": choice["name"], "strategy": "sample", "source": "broker-demo", "version": 1}
    status, result = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 409 and "成交引擎" in result["error"]
    assert not list((tmp_path / "shadow").glob("*/ledger.sqlite3"))


@pytest.mark.parametrize("recorded", [False, True], ids=["legacy-symbol-spec", "persisted-run-precision"])
def test_run_shadow_checks_selected_source_precision_and_recovers_existing_pipeline(site, tmp_path, monkeypatch, recorded):
    path, params = _source_backtest(site)
    # A saved four-digit run must still be usable when today's default has become five.
    digits = 4 if recorded else 5
    if recorded:
        path.write_text(json.dumps({**params, "quote_digits": digits}))
    settings = config.settings()
    overrides = {"matched-feed": {"EURUSD": digits}, "other-feed": {"EURUSD": 3}}
    settings["shadow"]["source_digits"] = overrides
    monkeypatch.setattr(config, "settings", lambda: settings)
    site.console.bridge_view = lambda: {"sources": [
        {"id": source, "symbols": [{"symbol": "EURUSD", "last_bar": "2026-12-01T00:00:00Z"}]}
        for source in overrides]}
    status, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    assert status == 200 and choice["eligible"]
    assert choice["quote_precision"] == {"digits": digits, "default_digits": 5, "recorded": recorded,
                                          "sources": {"matched-feed": digits, "other-feed": 3}}
    payload = {"run_id": "sample-run", "name": choice["name"], "strategy": "sample", "version": 1,
               "source": "matched-feed", "quote_digits": digits}
    status, err = _request(site, "POST", "/api/shadow/add", {**payload, "quote_digits": digits - 1}, "test-token")
    assert status == 409 and "精度已變更" in err["error"]
    status, err = _request(site, "POST", "/api/shadow/add", {**payload, "source": "other-feed"}, "test-token")
    assert status == 409 and "報價精度" in err["error"]
    overrides["matched-feed"]["EURUSD"] = 2
    status, err = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 409 and "報價精度" in err["error"]
    assert not list((tmp_path / "shadow").glob("*/ledger.sqlite3"))

    overrides["matched-feed"]["EURUSD"] = digits
    status, added = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 201 and added["config"]["spec"]["digits"] == digits
    overrides["matched-feed"]["EURUSD"] = 3
    status, same = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 200 and same["existing"] and same["config"] == added["config"]
    assert len(list((tmp_path / "shadow").glob("*/ledger.sqlite3"))) == 1

    # Independent native registration still uses the selected broker's precision.
    native = {"name": "manual", "source": "other-feed", "strategy": "sample", "version": 1}
    status, manual = _request(site, "POST", "/api/shadow/add", native, "test-token")
    assert status == 201 and manual["config"]["spec"]["digits"] == 3


def test_run_shadow_form_explains_precision_and_only_submits_the_selected_matching_source():
    from m6_dom import run_dom

    run_dom("common.js", "strategies.js", code=r"""
const rows = ["five-digits", "four-digits"].map((id) => ({ id, symbols: [{ symbol: "EURUSD", last_bar: "now" }] }));
FX.get = async (path) => path === "/api/live" ? { sources: rows } : [];
const strategy = { code: "sample", symbol: "EURUSD", timeframe: "M1", freeze: { version: 1 } };
const run = { id: "sample-run", name: "test-pipeline", preferred_source: "four-digits",
  quote_precision: { recorded: false, digits: 5, default_digits: 5, sources: { "four-digits": 4 } } };
const posted = [], pending = deferred();
FX.post = (path, body) => { posted.push({ path, body }); return pending.promise; };
await FX.shadowForm(main, strategy, run);
assert.match(text(main), /舊回測未記錄報價精度，依現行 EURUSD 品種規格的 5 位小數/);
assert.match(text(main), /four-digits（4 位）/);
assert.deepEqual(main.querySelector("select").options.map((option) => option.value), ["five-digits"]);
const form = main.querySelector("form");
form.reportValidity = () => true;
form.dispatchEvent(new Event("submit", { cancelable: true }));
form.dispatchEvent(new Event("submit", { cancelable: true }));
assert.deepEqual(posted, [{ path: "/api/shadow/add", body: {
  name: "test-pipeline", strategy: "sample", source: "five-digits", version: 1, run_id: "sample-run", quote_digits: 5,
} }]);
pending.resolve({ id: "test-pipeline" });
await flush();
assert.match(text(main), /已建立/);

FX.clear(main);
await FX.shadowForm(main, strategy, { ...run, quote_precision: { ...run.quote_precision, recorded: true, digits: 3 } });
assert.match(text(main), /這筆回測記錄的報價精度為 3 位小數/);
assert.match(text(main), /目前沒有符合核對精度的行情來源/);
assert.equal(main.querySelector("button[type=submit]"), null);
FX.clear(main);
await FX.shadowForm(main, strategy);
assert.deepEqual(main.querySelector("select").options.map((option) => option.value), ["five-digits", "four-digits"]);
""")


@pytest.mark.parametrize("record, note", [
    ({"gates": {"A4": {"status": "pending_cohort"}}}, "等待同批候選裁定"),
    ({"correlation": {"status": "pending_cohort"}}, "等待同批候選裁定"),
    ({"cohort": {"status": "redundant"}}, "同批裁定為冗餘"),
    ({"passed": True}, "第一輪篩選已通過"),
    ({"passed": False}, "第一輪篩選未通過"),
])
def test_shadow_from_run_reports_current_first_round_state(site, record, note):
    _, params = _source_backtest(site)
    current = params["strategy_freeze"]
    evidence = {"code": "sample", "version": 1, "sheet_sha256": current["sheet_sha256"],
                "code_sha256": current["code_sha256"], "ruleset_id": "two_round_v2", "passed": False, **record}
    (site.app.strategies_dir / "sample" / "篩選記錄.json").write_text(json.dumps(evidence))
    status, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    assert status == 200 and choice["eligible"] and note in choice["screen_note"]


def test_workstation_heartbeat_requires_opt_in_and_stops_with_server(tmp_path, monkeypatch):
    from fx.web.server import Server

    called = threading.Event()
    monkeypatch.setattr(Server, "screen_worker_inventory", lambda _: called.set())
    for enabled in (False, True):
        srv = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", registry={},
                          strategies_dir=tmp_path / "strategies", workstation_checks=enabled)
        try:
            if enabled:
                assert called.wait(2)
            else:
                assert not called.is_set()
        finally:
            srv.server_close()
            srv.jobs.shutdown()
        assert not enabled or not srv._workstation_thread.is_alive()


def test_shadow_add_rejects_unfrozen_strategy(site, tmp_path):
    # The version still exists, but the strategy no longer matches that frozen snapshot.
    code = site.app.strategies_dir / "sample" / "strategy.py"
    code.write_text(code.read_text() + "# changed\n")
    payload = {"name": "ui-test", "strategy": "sample", "source": "broker-demo", "version": 1}
    status, out = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 409 and "須有與凍結版本一致" in out["error"]
    assert not (tmp_path / "shadow" / "ui-test").exists()


def test_shadow_add_rejects_source_not_in_live_detail(site, tmp_path):
    payload = {"name": "ui-test", "strategy": "sample", "source": "unknown", "version": 1}
    status, out = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 400 and "來源" in out["error"]
    assert not (tmp_path / "shadow" / "ui-test").exists()


def test_shadow_add_creates_isolated_pipeline(site, tmp_path):
    payload = {"name": "ui-test", "strategy": "sample", "source": "broker-demo", "version": 1}
    status, out = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    assert status == 201 and out["id"] == "ui-test"
    saved = out["config"]
    assert saved["strategy"] == "sample" and saved["source"] == "broker-demo" and saved["version"] == 1
    assert (tmp_path / "shadow" / "ui-test" / "ledger.sqlite3").is_file()
    assert not list((tmp_path / "shadow").glob("ui-test/*live*"))


def test_offnetwork_api_uses_three_signals_and_keeps_pipeline_errors(site, tmp_path, monkeypatch):
    from fx.shadow.journal import Journal
    from fx.web import offnetwork

    cfg = copy.deepcopy(config.settings())
    cfg["shadow"]["home_network"] = {"worker_id": "windows-mt4", "source": "fxcm-usddemo02",
                                      "network": "192.168.1.0/24", "vpn_host": "100.83.90.53"}
    monkeypatch.setattr(config, "settings", lambda: cfg)
    site.shadow_workers.cached = lambda hosts: [{"id": "windows-mt4", "state": "offline", "error": "ssh_failed",
                                                   "last_checked": datetime.now(timezone.utc).isoformat()}]
    site.console.bridge_view = lambda: {"running": True, "level": "warn", "start_cmd": "python -m fx bridge",
        "attention": [], "sources": [{"id": "fxcm-usddemo02", "server": "Demo", "instance": None,
        "state": "offline", "state_label": "EA 心跳逾時", "session_status": "open", "age_s": 3600,
        "last_heartbeat": "2026-11-17T06:45:00+00:00", "offset": {"label": "UTC"}, "symbols": []}]}
    monkeypatch.setattr(offnetwork, "default_route_ipv4", lambda: "172.20.10.2")
    shadow_root = tmp_path / "shadow"
    for name, source in (("demo-pipe", "fxcm-usddemo02"), ("real-pipe", "fxcm-usdreal03")):
        j = Journal(shadow_root / name)
        j.create({"id": name, "strategy": "sample", "version": 1, "source": source,
                  "symbol": "EURUSD", "timeframe": "M1", "initial_balance": 10000,
                  "spec": {"digits": 5}}, b"strategy")
        if name == "demo-pipe":
            j.set_status({"state": "error", "error": "original runner failure", "as_of": "2026-11-17T06:45:00+00:00"})

    status, overview = _request(site, "GET", "/api/overview")
    assert status == 200 and overview["offnetwork"]["offnetwork"] is True
    assert {row["id"] for row in overview["offnetwork"]["stopped_pipelines"]} == {"demo-pipe"}
    status, rows = _request(site, "GET", "/api/shadow")
    assert status == 200
    assert {row["config"]["id"]: row["offnetwork"] for row in rows} == {"demo-pipe": True, "real-pipe": False}
    status, detail = _request(site, "GET", "/api/shadow/demo-pipe")
    assert status == 200 and detail["status"]["error"] == "original runner failure"
    assert detail["source_offline"]["stopped_at"] == detail["status"]["as_of"]


def _passed_record(strategy_dir: Path):
    cur = json.loads((strategy_dir / "凍結.json").read_text())["current"]
    (strategy_dir / "篩選記錄.json").write_text(json.dumps({
        "code": strategy_dir.name, "version": cur["version"], "sheet_sha256": cur["sheet_sha256"],
        "code_sha256": cur["code_sha256"], "passed": True}))


def test_auto_enroll_endpoint_scans_and_listing_tags(site, tmp_path, monkeypatch):
    import copy

    real = config.settings()

    def fake_settings():
        cfg = copy.deepcopy(real)
        cfg["shadow"]["auto_enroll"] = {"enabled": True, "max_pipelines": 5, "sources": {"EURUSD": "broker-demo"},
                                        "max_per_worker": {"local": 2}}
        return cfg

    monkeypatch.setattr(config, "settings", fake_settings)
    from fx.shadow import enroll
    # 自動加入要求第二輪通過（另有專門測試）；這裡驗端點與列表標記，當作第二輪已通過。
    monkeypatch.setattr(enroll, "second_round_gate", lambda code, version: (True, "第二輪保留段驗證通過"))
    site.auto_enroll_inventory = lambda: []          # no workstation probes in tests
    assert site.auto_enroller is None                # test servers never start the background scan
    status, out = _request(site, "POST", "/api/shadow/_auto", {})
    assert status == 403
    status, out = _request(site, "GET", "/api/shadow/_auto")
    assert status == 200 and out["enabled"] is True and out["total"] == {"count": 0, "cap": 5}
    _passed_record(site.app.strategies_dir / "sample")
    status, out = _request(site, "POST", "/api/shadow/_auto", {}, "test-token")
    assert status == 200 and out["auto"] == ["auto-sample-v1-eurusd"] and out["workers"]["local"]["count"] == 1
    status, rows = _request(site, "GET", "/api/shadow")
    assert status == 200 and rows[0]["auto"] is True and rows[0]["newer_version"] is None
    log = (tmp_path / "shadow" / "_auto_enroll.log.jsonl").read_text().splitlines()
    assert [json.loads(line)["event"] for line in log] == ["enrolled"]


def test_rebalance_preview_apply_and_stale_plan(site, tmp_path, monkeypatch):
    import copy

    from fx.shadow.assignments import read_assignments
    from fx.shadow.journal import Journal

    real = config.settings()
    worker = {"host": "192.0.2.10", "user": "shadow", "identity_file": str(tmp_path / "private"),
              "known_hosts_file": str(tmp_path / "known"), "enabled": True}

    def fake_settings():
        cfg = copy.deepcopy(real)
        cfg["shadow"]["workers"] = {"w1": dict(worker), "w2": dict(worker, host="192.0.2.11")}
        cfg["compute_pool"] = {"reserve_mib": 0, "cost_mib": {"shadow_pipeline": 500},
                               "hosts": {"local": {"memory_mib": 4000}, "w1": {"memory_mib": 4000},
                                         "w2": {"memory_mib": 4000}}}
        return cfg

    monkeypatch.setattr(config, "settings", fake_settings)
    rows = [{"id": "w1", "state": "offline"}, {"id": "w2", "state": "ready"}]
    site.screen_worker_inventory = lambda: rows
    site.compute_pool._inventory = lambda: rows
    root = tmp_path / "shadow"
    for name in ("pa", "pb"):
        Journal(root / name).create({"id": name}, b"")
    (root / "_assignments.json").write_text(json.dumps({"pa": "w1", "pb": "w1"}))
    from fx.shadow.assignments import assignments_revision
    initial_revision = assignments_revision({"pa": "w1", "pb": "w1"})
    status, _ = _request(site, "POST", "/api/shadow/rebalance", {"apply": False})
    assert status == 403
    status, plan = _request(site, "POST", "/api/shadow/rebalance", {"apply": False}, "test-token")
    assert status == 200 and plan["applied"] is False
    assert [(m["pipeline"], m["from"], m["to"]) for m in plan["moves"]] == [("pa", "w1", "w2"), ("pb", "w1", "w2")]
    assert {s["id"]: s["shadow"] for s in plan["stations"]} == {"local": 0, "w1": 0, "w2": 2}
    assert read_assignments(root) == {"pa": "w1", "pb": "w1"}           # preview changes nothing
    status, out = _request(site, "POST", "/api/shadow/rebalance", {"apply": True, "plan_id": "0" * 16,
        "assignment_revision": initial_revision}, "test-token")
    assert status == 409 and read_assignments(root) == {"pa": "w1", "pb": "w1"}
    status, out = _request(site, "POST", "/api/shadow/rebalance", {"apply": True, "plan_id": plan["plan_id"],
                           "assignment_revision": plan["assignment_revision"]},
                           "test-token")
    assert status == 200 and out["applied"] is True
    assert read_assignments(root) == {"pa": "w2", "pb": "w2"}
    status, again = _request(site, "POST", "/api/shadow/rebalance", {"apply": False}, "test-token")
    assert status == 200 and again["moves"] == []
    status, _ = _request(site, "POST", "/api/shadow/rebalance", {"apply": True}, "test-token")
    assert status == 400
    monkeypatch.setattr(site.shadow_workers, "list", lambda hosts: rows)
    status, workers = _request(site, "GET", "/api/shadow/workers")
    pool = {s["id"]: s for s in workers["pool"]}
    assert status == 200 and pool["w2"]["shadow"] == 2 and pool["w2"]["budget_mib"] == 4000
    assert workers["pool_error"] is None


def test_rebalance_revision_mismatch_and_atomic_write_failure_preserve_bytes(tmp_path, monkeypatch):
    from fx.shadow import assignments
    from fx.shadow.journal import Journal
    from types import SimpleNamespace

    root = tmp_path / "shadow"
    Journal(root / "pa").create({"id": "pa"}, b"")
    Journal(root / "pb").create({"id": "pb"}, b"")
    path = root / "_assignments.json"
    path.write_text('{"pa": "w1", "pb": "w1"}\n')
    original = path.read_bytes()
    hosts = {"w1": SimpleNamespace(enabled=True), "w2": SimpleNamespace(enabled=True)}
    revision = assignments.assignments_revision({"pa": "w1", "pb": "w1"})

    def plan(second_worker):
        return lambda *_: {"plan_id": "plan", "moves": [
            {"pipeline": "pa", "to": "w2"}, {"pipeline": "pb", "to": second_worker}]}

    with pytest.raises(assignments.AssignmentConflict):
        assignments.apply_rebalance(root, hosts, "0" * 64, "plan", plan("w2"))
    assert path.read_bytes() == original
    with pytest.raises(assignments.AssignmentConflict, match="unknown"):
        assignments.apply_rebalance(root, hosts, revision, "plan", plan("unknown"))
    assert path.read_bytes() == original

    real_replace = assignments.os.replace
    reads = []
    read = assignments.read_assignments
    monkeypatch.setattr(assignments, "read_assignments", lambda directory: reads.append(directory) or read(directory))

    def fail_replace(source, target):
        if Path(target) == path:
            raise OSError("injected replace failure")
        return real_replace(source, target)

    monkeypatch.setattr(assignments.os, "replace", fail_replace)
    with pytest.raises(OSError, match="injected"):
        assignments.apply_rebalance(root, hosts, revision, "plan", plan("w2"))
    assert path.read_bytes() == original
    assert reads == [root]


def test_manual_assignment_uses_expected_old_value_cas_409(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import config
    from fx.shadow.journal import Journal
    from fx.web.api import ApiError
    from fx.web.server import Handler
    from fx.shadow import hosts as shadow_hosts, runner as shadow_runner

    root = tmp_path / "shadow"
    Journal(root / "cas-pipe").create({"id": "cas-pipe"}, b"")
    (root / "_assignments.json").write_text('{"cas-pipe": "w1"}\n')
    monkeypatch.setattr(config, "settings", lambda: {})
    monkeypatch.setattr(shadow_runner, "journal_root", lambda _cfg: root)
    monkeypatch.setattr(shadow_hosts, "load_hosts", lambda _cfg: {"w1": SimpleNamespace(enabled=True)})
    handler = object.__new__(Handler)
    handler.server = SimpleNamespace(token="test-token", app=None, jobs=None)
    handler._check_token = lambda: None
    handler._read_json = lambda _limit: {"pipeline": "cas-pipe", "worker": None, "expected_worker": "w2"}
    with pytest.raises(ApiError) as exc:
        handler._api("POST", "/api/shadow/assign", {})
    assert exc.value.status == 409
    assert (root / "_assignments.json").read_text() == '{"cas-pipe": "w1"}\n'


def test_shadow_preview_runs_strategy_code_only_with_the_page_token(site, monkeypatch):
    from fx.web import run_shadow
    calls = []
    monkeypatch.setattr(run_shadow, "preview", lambda *a, **k: calls.append(a) or {})
    assert _request(site, "GET", "/api/runs/sample-run/shadow")[0] == 403
    assert _request(site, "GET", "/api/runs/sample-run/shadow", token="wrong")[0] == 403
    assert calls == []


def _replace_market(site, tmp_path, symbol):
    directory = site.app.strategies_dir / "sample"
    sheet, frozen = directory / "規則單.md", directory / "凍結.json"
    sheet.write_text(sheet.read_text().replace("EURUSD", symbol))
    doc = json.loads(frozen.read_text())
    doc["current"]["sheet_sha256"] = sheet_sha256(sheet)
    frozen.write_text(json.dumps(doc))
    bridge = tmp_path / "bridge.json"
    bridge.write_text(bridge.read_text().replace("EURUSD", symbol))
    return directory


@pytest.mark.parametrize("symbol", ["GBPUSD", "USDJPY", "FOOBAR"])
def test_catalog_shadow_preview_and_registration(site, tmp_path, symbol):
    _replace_market(site, tmp_path, symbol)
    path, params = _source_backtest(site)
    path.write_text(json.dumps({**params, "symbol": symbol}))
    status, choice = _request(site, "GET", "/api/runs/sample-run/shadow", token="test-token")
    assert status == 200 and choice["eligible"] == (symbol == "GBPUSD"), choice
    payload = {"name": "manual", "strategy": "sample", "source": "broker-demo", "version": 1}
    status, added = _request(site, "POST", "/api/shadow/add", payload, "test-token")
    if symbol != "GBPUSD":
        assert status == 409 and not (tmp_path / "shadow" / "manual").exists()
        return
    assert status == 201 and added["config"]["symbol"] == symbol, added
    spec = added["config"]["spec"]
    assert spec["contract_size"] == 100000 and spec["lot_step"] == spec["min_lot"] == 0.01
    assert spec["session"] and spec["pip_size"] == 0.0001
    assert "archive" not in spec


@pytest.mark.parametrize("entry", ["console", "service", "cli"])
def test_catalog_shadow_other_entrypoints(site, tmp_path, monkeypatch, entry):
    from types import SimpleNamespace
    from fx.shadow import cli, enroll, enrollment_service
    from fx.shadow.runner import journals
    from fx.strategies import loader

    directory = _replace_market(site, tmp_path, "GBPUSD")
    _passed_record(directory)
    monkeypatch.setattr(loader, "STRATEGIES_DIR", directory.parent)
    monkeypatch.setenv("FX_BRIDGE_STATE", str(tmp_path / "bridge.json"))
    cfg = copy.deepcopy(config.settings())
    cfg["shadow"]["auto_enroll"] = {"enabled": True, "max_pipelines": 5, "sources": {"GBPUSD": "broker-demo"},
                                    "max_per_worker": {"local": 2}}
    monkeypatch.setattr(config, "settings", lambda: cfg)
    monkeypatch.setattr(enroll, "second_round_gate", lambda code, version: (True, "第二輪保留段驗證通過"))
    site.auto_enroll_inventory = lambda: []
    root = tmp_path / "shadow"
    if entry == "console":
        assert site.auto_enroll_scan()["auto"] == ["auto-sample-v1-gbpusd"]
    elif entry == "service":
        result = enrollment_service.scan_once(root, cfg, {"workers": [], "bursts": {}, "local_free": 2})
        assert result["auto"] == ["auto-sample-v1-gbpusd"]
    else:
        cli._add(SimpleNamespace(strategy="sample", name="trial", source="broker-demo", simulated=True, lots=None,
                                 risk=None, balance=None, warmup_days=None, slippage=None), root, cfg)
    assert [j.info()[0]["symbol"] for j in journals(root)] == ["GBPUSD"]
