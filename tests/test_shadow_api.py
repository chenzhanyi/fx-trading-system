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
