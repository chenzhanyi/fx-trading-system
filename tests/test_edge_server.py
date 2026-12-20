"""工作站本機收行情：假 EA POST → 本機 Receiver 落盤 → 寄件匣有記錄；v2 回 503；狀態埠格式；執行器起停。"""
import http.client
import json
import threading
import time

import pytest

from fx.bridge import collection, httpd, protocol
from fx.bridge.livestore import source_id
from fx.bridge.receiver import STATE_VERSION, BridgeConfig
from fx.data import config
from fx.edge.outbox import Outbox, decode_body, iso
from fx.edge.runner import run
from fx.edge.server import StatusServer, build_status, make_edge_server
from fx.edge.settings import EdgeConfig, EdgeConfigError

SYMS = {"EURUSD": config.symbol("EURUSD")}
TOKEN = "edge-token-0123456789abcd"
OFF = 7200
NOW = 1765274400              # 2025-12-09 10:00 UTC（週二，交易時段內）
STATUS_KEYS = {"schema", "version", "code_sha", "pid", "started_at", "now", "listen", "sources", "outbox",
               "controller", "disk_free_mib", "warnings"}


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


def env(t):
    return {"proto": 1, "ea": "1.0", "source": {"server": "FXCM-USDReal03", "company": "FXCM"},
            "times": {"server": t + OFF, "gmt": t, "local": t + 28800}}


def hello(t):
    return {**env(t), "symbols": [{"sym": "EURUSD", "digits": 5, "point": 1e-05}], "backfill_days": 7}


def heartbeat(t):
    return {**env(t), "connected": True, "queue": 0, "dropped": 0,
            "symbols": [{"sym": "EURUSD", "tick": t + OFF, "bid": 1.1, "spread": 9}]}


def bars(t, n=3):
    m0 = (t // 60) * 60 - 60 * n
    bs = [{"t": m0 + 60 * i + OFF, "o": 1.1, "h": 1.1002, "l": 1.0999, "c": 1.1001, "v": 10, "bf": 0, "off": OFF,
           "sp": {"c": 8, "max": 12, "avg": 9.0, "n": 60}} for i in range(n)]
    return {**env(t), "sym": "EURUSD", "digits": 5, "point": 1e-05, "spread_now": 9,
            "range": {"from": bs[0]["t"], "to": bs[-1]["t"]}, "bars": bs}


def post(port, path, obj, headers=None, token=TOKEN):
    body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Content-Type": "application/json", **({protocol.TOKEN_HEADER: token} if token else {}), **(headers or {})}
    c.request("POST", path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, json.loads(data), body


def get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, json.loads(data)


@pytest.fixture
def edge(tmp_path):
    ob = Outbox(tmp_path / "outbox", writer=True, now=Clock(NOW))
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, history_check=False)
    srv = make_edge_server(cfg, SYMS, tmp_path / "live", tmp_path / "state" / "bridge.json", ob, port=0,
                           now=Clock(NOW))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, ob
    srv.shutdown()
    srv.server_close()
    ob.close()


def test_fake_ea_to_local_receiver_to_outbox(edge):
    srv, ob = edge
    port = srv.server_address[1]
    assert srv.server_address[0] == "127.0.0.1"
    sent = []
    for path, obj in (("/bridge/v1/hello", hello(NOW)), ("/bridge/v1/bars", bars(NOW)),
                      ("/bridge/v1/heartbeat", heartbeat(NOW))):
        st, out, body = post(port, path, obj)
        assert st == 200 and out["ok"], out
        sent.append((path, body))
    # 回補協商在本機完成：hello 的回應就是本機 Receiver 的回應
    stored = srv.receiver.store.read("fxcm-usdreal03", "EURUSD")
    assert len(stored) == 3 and not stored["backfill"].any()
    recs = ob.read(1, 10)
    assert [(r["kind"], r["path"]) for r in recs] == [("hello", "/bridge/v1/hello"), ("bars", "/bridge/v1/bars"),
                                                      ("heartbeat", "/bridge/v1/heartbeat")]
    assert [decode_body(r) for r in recs] == [b for _, b in sent]           # 原始請求體原樣保存
    assert all(r["at"].startswith("2025-12-09T10:00:00") for r in recs)    # 本機接收時刻


@pytest.mark.parametrize("token", [None, "old-chart-setting", TOKEN])
def test_local_device_quotes_need_no_preset_and_are_forwarded(edge, token):
    srv, ob = edge
    srv.receiver.workstation = "windows-office"
    port = srv.server_address[1]
    for path, packet in (("hello", hello(NOW)), ("heartbeat", heartbeat(NOW)), ("bars", bars(NOW))):
        status, reply, _ = post(port, f"/bridge/v1/{path}", packet, token=token)
        assert status == 200 and reply["ok"]
    assert [r["kind"] for r in ob.read(1, 10)] == ["hello", "heartbeat", "bars"]
    assert len(srv.receiver.store.read("windows-office", "EURUSD")) == 3
    assert srv.cfg.token == TOKEN
    for path in ("/bridge/v2/book", "/bridge/v2/commands", "/bridge/v2/results"):
        assert post(port, path, {"proto": 2}, token=None)[0] == 401
        assert post(port, path, {"proto": 2}, token="old-chart-setting")[0] == 401
        assert post(port, path, {"proto": 2})[0] == 503
    assert ob.last_seq == 3


def test_local_quotes_do_not_accept_proxy_browser_or_identity_overrides(edge):
    srv, ob = edge
    srv.receiver.workstation = "windows-mt4"
    port = srv.server_address[1]
    path = "/bridge/v1/heartbeat"
    for headers in ({"Host": "unrelated.invalid"}, {"Forwarded": "for=127.0.0.1"},
                    {"X-Forwarded-For": "127.0.0.1"}, {"Via": "1.1 example"}):
        assert post(port, path, heartbeat(NOW), headers, token=None)[0] == 401
    assert post(port, path, heartbeat(NOW), {"Origin": "http://example.invalid"}, token=None)[0] == 403
    for key, value in ((httpd.EDGE_HOST_HEADER, "windows-office"),
                       (httpd.RECEIVED_AT_HEADER, "2025-12-09T09:59:00+00:00")):
        assert post(port, path, heartbeat(NOW), {key: value}, token=None)[0] == 400
    assert post(port, path, b"{}", token=None)[0] == 400
    assert ob.last_seq == 0


def test_workstation_does_not_trust_an_external_peer_with_local_host_header(edge, monkeypatch):
    srv, ob = edge
    srv.receiver.workstation = "windows-office"

    def external_peer(request, client_address):
        srv.RequestHandlerClass(request, ("192.0.2.1", client_address[1]), srv)

    monkeypatch.setattr(srv, "finish_request", external_peer)
    assert post(srv.server_address[1], "/bridge/v1/hello", hello(NOW), token=None)[0] == 401
    assert not ob.last_seq


def test_rejected_requests_are_not_appended(edge):
    srv, ob = edge
    port = srv.server_address[1]
    assert post(port, "/bridge/v1/heartbeat", heartbeat(NOW), token="wrong-token-xxxxxxxxxx")[0] == 401
    assert post(port, "/bridge/v1/heartbeat", heartbeat(NOW), {"Origin": "http://x"})[0] == 403
    assert post(port, "/bridge/v1/heartbeat", b'{"proto":1')[0] == 400
    bad = heartbeat(NOW)
    bad["source"]["server"] = ""
    assert post(port, "/bridge/v1/heartbeat", bad)[0] == 400
    st, out, _ = post(port, "/bridge/v1/heartbeat", heartbeat(NOW - 60),
                      {httpd.RECEIVED_AT_HEADER: "2025-12-09T09:59:00+00:00"})
    assert st == 400 and "不接受" in out["error"]                         # 工作站本機不接受時間覆寫
    assert post(port, "/bridge/v1/other", heartbeat(NOW))[0] == 404
    assert ob.last_seq == 0 and ob.read(1, 10) == []


def test_v2_paths_return_503(edge):
    srv, ob = edge
    port = srv.server_address[1]
    for path in ("/bridge/v2/commands", "/bridge/v2/results", "/bridge/v2/book"):
        st, out, _ = post(port, path, {"proto": 2})
        assert st == 503 and out == {"ok": False, "error": "本機下單尚未啟用"}
    assert post(port, "/bridge/v2/commands", {"proto": 2}, token="wrong-token-xxxxxxxxxx")[0] == 401
    assert ob.last_seq == 0


def test_outbox_failure_answers_503_so_ea_resends(edge):
    srv, ob = edge
    ob.broken = "測試：鏈損壞"
    st, out, _ = post(srv.server_address[1], "/bridge/v1/heartbeat", heartbeat(NOW))
    assert st == 503 and "寄件匣" in out["error"]
    assert srv.outbox_errors == 1


def test_status_json_shape_and_no_secrets(edge, tmp_path):
    srv, ob = edge
    port = srv.server_address[1]
    post(port, "/bridge/v1/hello", hello(NOW))
    post(port, "/bridge/v1/bars", bars(NOW))
    ob.ack(1)

    def provider():
        return build_status(started_at=NOW - 100, now=NOW, listen={"mt4": f"127.0.0.1:{port}", "status": "x"},
                            rec=srv.receiver, outbox=ob, disk_root=tmp_path, edge_srv=srv)
    ss = StatusServer(("127.0.0.1", 0), provider)
    threading.Thread(target=ss.serve_forever, daemon=True).start()
    try:
        st, d = get(ss.server_address[1], "/edge/v1/status")
        assert st == 200 and set(d) == STATUS_KEYS
        assert d["schema"] == 1 and d["listen"]["mt4"] == f"127.0.0.1:{port}"
        assert d["outbox"] == {"last_seq": 2, "last_at": d["outbox"]["last_at"], "segments": 1,
                               "bytes": d["outbox"]["bytes"], "unacked": 1}
        assert d["outbox"]["bytes"] > 0 and d["controller"]["acked_seq"] == 1
        assert d["controller"]["last_contact"]
        src = d["sources"][0]
        assert set(src) == {"source", "server", "last_seen", "last_bars", "symbols"}
        assert src["source"] == "fxcm-usdreal03" and src["server"] == "FXCM-USDReal03"
        assert src["symbols"][0]["symbol"] == "EURUSD" and src["symbols"][0]["last_bar"]
        assert set(src["symbols"][0]) == {"symbol", "last_bar", "gaps_open"}
        assert isinstance(d["warnings"], list) and isinstance(d["disk_free_mib"], int)
        assert TOKEN not in json.dumps(d, ensure_ascii=False)
        assert get(ss.server_address[1], "/other")[0] == 404
    finally:
        ss.shutdown()
        ss.server_close()


def test_fxexec_filters_only_superseded_local_sources(edge, tmp_path):
    srv, ob = edge
    rec = srv.receiver
    rec.workstation = "windows-mt4"
    broker = "FXCM-USDDemo02"
    old = source_id(broker)
    other = source_id(broker, "other-terminal")
    stale = {"server": broker, "last_seen": iso(NOW - 3600)}
    sources = rec.state["sources"]
    sources.update({
        old: dict(stale), other: {**stale, "instance": "other-terminal"},
        "windows-office": {**stale, "workstation": "windows-office"},
        "other-broker": {**stale, "server": "Other-Broker"},
    })

    def view():
        result = build_status(started_at=NOW - 5, now=NOW, listen={}, rec=rec, outbox=ob,
                              disk_root=tmp_path, disk_warn_mib=0, extra_warnings=["獨立告警"])
        assert "獨立告警" in result["warnings"]
        return {s["source"] for s in result["sources"]}, result["warnings"]

    assert view()[0] == set(sources)  # 只設定工作站、還沒有心跳，不算接替
    packet = heartbeat(NOW)
    packet["source"]["server"] = broker
    assert post(srv.server_address[1], "/bridge/v1/heartbeat", packet)[0] == 200
    before = json.dumps(rec.state, sort_keys=True)
    visible, warnings = view()
    assert visible == {"windows-mt4", other, "other-broker", "windows-office"}
    assert f"來源 {old} 超過 30 秒沒有聯繫" not in warnings
    for key in (other, "windows-office", "other-broker"):
        assert f"來源 {key} 超過 30 秒沒有聯繫" in warnings
    assert json.dumps(rec.state, sort_keys=True) == before

    # 新舊來源仍同時送行情，或工作站本身斷線，都不能掩蓋。
    sources[old]["last_seen"] = iso(NOW - 30)
    assert view()[0] == set(sources)
    sources[old]["last_seen"] = iso(NOW - 31)
    sources["windows-mt4"]["last_seen"] = iso(NOW - 31)
    visible, warnings = view()
    assert visible == set(sources)
    assert "來源 windows-mt4 超過 30 秒沒有聯繫" in warnings


def test_offline_device_has_one_alarm_and_preserves_all_legacy_records(edge, tmp_path):
    srv, ob = edge
    rec = srv.receiver
    rec.workstation = "windows-office"
    sources = rec.state["sources"]
    for server in ("Broker-Demo", "Broker-Real"):
        sources[source_id(server)] = {"server": server, "last_seen": iso(NOW - 3600)}
    spare = source_id("Broker-Demo", "spare")
    sources[spare] = {"server": "Broker-Demo", "instance": "spare", "last_seen": iso(NOW - 80)}
    for has_device_record in (False, True):
        if has_device_record:
            sources[rec.workstation] = {"workstation": rec.workstation, "last_seen": iso(NOW - 31)}
        status = build_status(started_at=NOW - 5, now=NOW, listen={}, rec=rec, outbox=ob,
                              disk_root=tmp_path, disk_warn_mib=0)
        assert {row["source"] for row in status["sources"]} == set(sources)
        assert sorted(status["warnings"]) == sorted(["來源 windows-office 超過 30 秒沒有聯繫",
                                                     f"來源 {spare} 超過 30 秒沒有聯繫"])


def test_fxexec_matches_terminal_across_broker_switch(edge, tmp_path):
    srv, ob = edge
    rec = srv.receiver
    rec.workstation = "windows-mt4"
    old = source_id("FXCM-USDDemo02", "A")
    rec.state["sources"][old] = {"server": "FXCM-USDDemo02", "instance": "A", "last_seen": iso(NOW - 50)}
    for broker in ("FXCM-USDDemo02", "FXCM-USDReal03"):
        packet = heartbeat(NOW)
        packet["source"].update(server=broker, instance="A")
        assert post(srv.server_address[1], "/bridge/v1/heartbeat", packet)[0] == 200
    result = build_status(started_at=NOW, now=NOW, listen={}, rec=rec, outbox=ob, disk_root=tmp_path)
    assert [s["source"] for s in result["sources"]] == [source_id("windows-mt4", "A")]
    assert not any(old in w for w in result["warnings"])
    assert old in rec.state["sources"]


def test_device_replaces_pre_migration_login_history_only_with_continuity(edge, tmp_path):
    srv, ob = edge
    rec = srv.receiver
    rec.workstation = "branch-one"
    prior, latest = "Broker-Real", "Broker-Demo"
    sources = rec.state["sources"]
    sources.update({
        source_id(prior): {"server": prior, "last_seen": iso(NOW - 1010), "symbols": {"EURUSD": {}}},
        source_id(latest): {"server": latest, "first_seen": iso(NOW - 1000), "last_seen": iso(NOW - 250),
                            "symbols": {"EURUSD": {}}},
        "branch-one": {"server": latest, "workstation": "branch-one", "connected": True,
                       "last_seen": iso(NOW - 3), "symbols": {"EURUSD": {}}},
    })

    def view():
        before = json.dumps(sources, sort_keys=True)
        report = build_status(started_at=NOW - 200, now=NOW, listen={}, rec=rec, outbox=ob,
                              disk_root=tmp_path, disk_warn_mib=0)
        assert report["workstation"] == "branch-one"
        assert before == json.dumps(sources, sort_keys=True)
        return [s["source"] for s in report["sources"]], report["warnings"]

    assert view() == (["branch-one"], [])
    successor = sources[source_id(latest)]
    successor.update(first_seen=iso(NOW - 3600), last_hello=iso(NOW - 999))
    assert view() == (["branch-one"], [])
    del successor["last_hello"]
    successor["first_seen"] = iso(NOW - 1000)
    for change in ({"first_seen": iso(NOW - 1011)}, {"first_seen": iso(NOW - 900)}, {"first_seen": None},
                   {"instance": "another"}, {"workstation": "branch-two"}):
        old = sources[source_id(latest)]
        sources[source_id(latest)] = {**old, **change}
        assert source_id(prior) in view()[0]
        sources[source_id(latest)] = old
    sources[source_id(prior)]["symbols"]["EURUSD"]["gaps"] = {"test": {"status": "open"}}
    assert source_id(prior) in view()[0]
    sources["branch-one"]["last_seen"] = iso(NOW - 90)
    assert "來源 branch-one 超過 30 秒沒有聯繫" in view()[1]


def test_panel_tracks_selected_symbols_separately_from_local_heartbeat(edge, tmp_path):
    srv, ob = edge
    rec = srv.receiver
    rec.workstation = "branch-one"

    def view(now=NOW):
        return build_status(started_at=NOW - 200, now=now, listen={}, rec=rec, outbox=ob, disk_root=tmp_path)

    def select(enabled):
        return collection.set_symbol(tmp_path, "AUDUSD", enabled=enabled,
                                     base_symbol_map=rec.cfg.symbol_map, path=rec.collection_path)

    port = srv.server_address[1]
    assert post(port, "/bridge/v1/heartbeat", heartbeat(NOW))[0] == 200
    active = select(True)
    report = view()
    assert report["symbols_rev"] == active["symbols_rev"]
    assert report["collection_symbols"] == ["EURUSD", "AUDUSD"]
    assert [row["symbol"] for row in report["sources"][0]["symbols"]] == ["EURUSD"]
    pulse = heartbeat(NOW)
    pulse["symbols"].append({**pulse["symbols"][0], "sym": "AUDUSD"})
    assert post(port, "/bridge/v1/heartbeat", pulse)[0] == 200
    source = view()["sources"][0]
    assert source["report_fresh"] and source["connected"]
    assert {row["symbol"] for row in source["symbols"]} == {"EURUSD", "AUDUSD"}
    assert not view(NOW + 31)["sources"][0]["report_fresh"]
    select(False)
    report = view()
    assert report["collection_symbols"] == ["EURUSD"]
    assert [row["symbol"] for row in report["sources"][0]["symbols"]] == ["EURUSD"]
    assert "AUDUSD" in rec.state["sources"]["branch-one"]["symbols"]
    assert post(port, "/bridge/v1/heartbeat", heartbeat(NOW))[0] == 200
    select(True)
    assert [row["symbol"] for row in view()["sources"][0]["symbols"]] == ["EURUSD"]


def test_settings_only_loopback_and_local_override(tmp_path, monkeypatch):
    with pytest.raises(EdgeConfigError):
        EdgeConfig.from_settings({"edge": {"bind": "0.0.0.0"}}, tmp_path)
    with pytest.raises(EdgeConfigError):
        EdgeConfig.from_settings({"edge": {"bind": "192.168.1.5"}}, tmp_path)
    from fx.edge.settings import merged_settings
    ov = tmp_path / "edge.local.yaml"
    ov.write_text("edge:\n  mt4_port: 8080\nbridge:\n  symbol_map: {EURUSD.m: EURUSD}\n", encoding="utf-8")
    monkeypatch.setenv("FX_EDGE_CONFIG", str(ov))
    st = merged_settings({"edge": {"mt4_port": 80, "retention_days": 9}, "bridge": {"port": 8790}}, tmp_path)
    assert st["edge"] == {"mt4_port": 8080, "retention_days": 9}
    assert st["bridge"] == {"port": 8790, "symbol_map": {"EURUSD.m": "EURUSD"}}
    monkeypatch.setenv("FX_EDGE_ROOT", str(tmp_path / "wsroot"))
    c = EdgeConfig.from_settings(st, tmp_path)
    assert c.root == tmp_path / "wsroot" and c.outbox_dir == tmp_path / "wsroot" / "outbox"


def test_runner_single_instance_status_file_and_clean_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.1, periodic_every_s=0.2)
    st = {"bridge": {"symbol_map": {"EURUSD": "EURUSD"}}}
    stop = threading.Event()
    ready = {}
    t = threading.Thread(target=lambda: ready.setdefault("rc", run(
        ecfg, st, symbols=SYMS, project_root=tmp_path, stop=stop,
        on_ready=lambda e, s: ready.update(mt4=e.server_address[1], status=s.server_address[1]))), daemon=True)
    t.start()
    deadline = time.time() + 10
    while "status" not in ready and time.time() < deadline:
        time.sleep(0.02)
    assert "status" in ready
    try:
        assert run(ecfg, st, symbols=SYMS, project_root=tmp_path, stop=threading.Event()) == 3   # 單實例
        st_code, out, _ = post(ready["mt4"], "/bridge/v1/hello", hello(int(time.time())))
        assert st_code == 200 and out["ok"]
        sc, d = get(ready["status"], "/edge/v1/status")
        assert sc == 200 and set(d) == STATUS_KEYS and d["outbox"]["last_seq"] == 1
        while not ecfg.status_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        f = json.loads(ecfg.status_file.read_text(encoding="utf-8"))
        assert set(f) == STATUS_KEYS
        assert TOKEN not in ecfg.status_file.read_text(encoding="utf-8")
    finally:
        stop.set()
        t.join(10)
    assert ready.get("rc") == 0
    ob = Outbox(ecfg.outbox_dir, writer=True)                # 寫者鎖已釋放
    assert ob.last_seq == 1
    ob.close()


def test_runner_startup_warnings_survive_periodic_outbox_prune(tmp_path, monkeypatch):
    import fx.edge.package_manager as pm_mod

    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    prune_calls = []
    orig_prune = Outbox.prune

    def tracked_prune(self):
        res = orig_prune(self)
        prune_calls.append(res)
        return res

    monkeypatch.setattr(Outbox, "prune", tracked_prune)
    monkeypatch.setattr(pm_mod, "from_config", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("模擬包初始化失敗")))

    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.05, periodic_every_s=0.05,
                      packages_enabled=True, gateway_enabled=True, workstation="windows-office")
    st = {"bridge": {"symbol_map": {"EURUSD": "EURUSD"}}}
    stop, ready = threading.Event(), {}
    t = threading.Thread(target=lambda: ready.setdefault("rc", run(
        ecfg, st, symbols=SYMS, project_root=tmp_path, stop=stop,
        on_ready=lambda e, s: ready.update(mt4=e.server_address[1], status=s.server_address[1]))), daemon=True)
    t.start()
    deadline = time.time() + 10
    while ("status" not in ready or len(prune_calls) < 2) and time.time() < deadline:
        time.sleep(0.03)
    assert "status" in ready and len(prune_calls) >= 2
    try:
        sc, d = get(ready["status"], "/edge/v1/status")
        assert sc == 200
        assert any("模擬包初始化失敗" in w for w in d["warnings"]), d["warnings"]
        assert any("本機下單網關沒有啟動" in w for w in d["warnings"]), d["warnings"]
        assert d["packages"]["error"] == "包管理器沒有啟動（見 warnings）"
        assert d["gateway"]["error"] == "本機下單網關沒有啟動（見 warnings）"
    finally:
        stop.set()
        t.join(10)
    assert ready.get("rc") == 0


def test_edge_handler_rejects_edge_host_override(edge):
    srv, ob = edge
    st, out, _ = post(srv.server_address[1], "/bridge/v1/heartbeat", heartbeat(NOW),
                      {httpd.EDGE_HOST_HEADER: "windows-office"})
    assert st == 400 and "不接受工作站來源覆寫" in out["error"]
    assert ob.last_seq == 0 and ob.read(1, 10) == []


def test_make_edge_server_workstation_and_runner_archive(tmp_path, monkeypatch):
    # 1) make_edge_server(..., workstation="windows-office") 按工作站標識落盤並在狀態埠回報
    ob = Outbox(tmp_path / "m" / "outbox", writer=True, now=Clock(NOW))
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, history_check=False)
    srv = make_edge_server(cfg, SYMS, tmp_path / "m" / "live", tmp_path / "m" / "bridge.json", ob,
                           port=0, now=Clock(NOW), workstation="windows-office")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ss = StatusServer(("127.0.0.1", 0), lambda: build_status(
        started_at=NOW - 10, now=NOW, listen={"mt4": "x", "status": "y"},
        rec=srv.receiver, outbox=ob, disk_root=tmp_path, edge_srv=srv))
    threading.Thread(target=ss.serve_forever, daemon=True).start()
    try:
        assert post(srv.server_address[1], "/bridge/v1/hello", hello(NOW))[0] == 200
        assert post(srv.server_address[1], "/bridge/v1/bars", bars(NOW))[0] == 200
        assert len(srv.receiver.store.read("windows-office", "EURUSD")) == 3
        assert set(srv.receiver.state["sources"]) == {"windows-office"}
        src_meta = srv.receiver.state["sources"]["windows-office"]
        assert src_meta["workstation"] == "windows-office" and src_meta["server"] == "FXCM-USDReal03"
        sc, status = get(ss.server_address[1], "/edge/v1/status")
        assert sc == 200 and status["sources"][0]["source"] == "windows-office"
        assert status["sources"][0]["server"] == "FXCM-USDReal03"
    finally:
        ss.shutdown()
        ss.server_close()
        srv.shutdown()
        srv.server_close()
        srv.receiver.close()
        ob.close()

    # 2) runner.run 將 ecfg.workstation 傳給 make_edge_server
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.1,
                      periodic_every_s=0.2, workstation="windows-office")
    # 模擬從券商鍵升級到設備鍵。真實狀態保留舊來源，面板的兩個讀取入口均略過它。
    old = "fxcm-usdreal03"
    ecfg.bridge_state.parent.mkdir(parents=True)
    ecfg.bridge_state.write_text(json.dumps({"version": STATE_VERSION, "sources": {
        old: {"server": "FXCM-USDReal03", "last_seen": iso(time.time() - 3600), "symbols": {}},
    }}), encoding="utf-8")
    st_cfg = {"bridge": {"symbol_map": {"EURUSD": "EURUSD"}}}
    stop, ready = threading.Event(), {}
    t = threading.Thread(target=lambda: ready.setdefault("rc", run(
        ecfg, st_cfg, symbols=SYMS, project_root=tmp_path, stop=stop,
        on_ready=lambda e, s: ready.update(mt4=e.server_address[1], status=s.server_address[1]))), daemon=True)
    t.start()
    deadline = time.time() + 10
    while "status" not in ready and time.time() < deadline:
        time.sleep(0.02)
    assert "status" in ready
    try:
        assert get(ready["status"], "/edge/v1/status")[1]["sources"][0]["source"] == old
        assert post(ready["mt4"], "/bridge/v1/hello", hello(int(time.time())))[0] == 200
        sc, d = get(ready["status"], "/edge/v1/status")
        assert sc == 200 and [s["source"] for s in d["sources"]] == ["windows-office"]
        assert not any(old in w for w in d["warnings"])
        while time.time() < deadline:
            if ecfg.status_file.exists():
                disk = json.loads(ecfg.status_file.read_text(encoding="utf-8"))
                if disk["sources"] == d["sources"]:
                    assert not any(old in w for w in disk["warnings"])
                    break
            time.sleep(0.05)
        else:
            pytest.fail("edge_status.json 未更新為工作站來源")
    finally:
        stop.set()
        t.join(10)
    assert ready.get("rc") == 0
    bridge_state = json.loads(ecfg.bridge_state.read_text(encoding="utf-8"))
    assert bridge_state["sources"]["windows-office"]["workstation"] == "windows-office"
    assert old in bridge_state["sources"]

