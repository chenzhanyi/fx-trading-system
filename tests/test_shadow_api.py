"""Token protected web registration of isolated shadow pipelines."""
from __future__ import annotations

import http.client
import json
import threading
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
