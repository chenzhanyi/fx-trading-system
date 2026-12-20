"""Mac 接收端的接收時刻覆寫（X-FX-Edge-Received-At）：三條守衛，以及不帶標頭時行為不變。"""
import http.client
import json
import threading
from datetime import datetime, timezone

import pytest

from fx.bridge import httpd, protocol
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import config

SYMS = {"EURUSD": config.symbol("EURUSD")}
TOKEN = "edge-token-0123456789abcd"
OFF = 7200
NOW = 1_765_000_000          # 2025-12-06 05:46:40 UTC（週六；只送心跳／hello，不涉時段）


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


def env(t):
    return {"proto": 1, "ea": "1.0", "source": {"server": "Broker-Demo01", "company": "Broker Ltd"},
            "times": {"server": t + OFF, "gmt": t, "local": t + 28800}}


def hb(t):
    return json.dumps({**env(t), "connected": True, "queue": 0, "dropped": 0,
                       "symbols": [{"sym": "EURUSD", "tick": t + OFF, "bid": 1.1, "spread": 9}]}).encode()


def hello(t):
    return json.dumps({**env(t), "symbols": [{"sym": "EURUSD", "digits": 5, "point": 1e-05}],
                       "backfill_days": 7}).encode()


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


class FakeIpServer(httpd.BridgeServer):
    """把來源地址換成局域網 IP，驗「非回環」那條守衛（不必真綁非回環地址）。"""

    def finish_request(self, request, client_address):
        self.RequestHandlerClass(request, ("192.168.1.9", client_address[1]), self)


def start(tmp_path, *, token=TOKEN, server_cls=httpd.BridgeServer, clock=None, name="mac"):
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=token, port=0, history_check=False)
    rec = Receiver(cfg, SYMS, tmp_path / name / "live", tmp_path / name / "state.json", now=clock or Clock(NOW))
    srv = server_cls(("127.0.0.1", 0), rec, cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def post(srv, path, body, headers=None, token=TOKEN):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    h = {"Content-Type": "application/json", **({protocol.TOKEN_HEADER: token} if token else {}), **(headers or {})}
    c.request("POST", path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, json.loads(data)


@pytest.fixture
def servers():
    made = []
    yield made
    for s in made:
        s.shutdown()
        s.server_close()


def test_mac_receiver_requires_token_for_local_quotes_too(tmp_path, servers):
    srv = start(tmp_path)
    servers.append(srv)
    for path in ("/bridge/v1/hello", "/bridge/v1/heartbeat", "/bridge/v1/bars"):
        assert post(srv, path, hb(NOW), token=None)[0] == 401
        assert post(srv, path, hb(NOW), token="stale-token")[0] == 401


def test_override_uses_original_receive_time(tmp_path, servers):
    srv = start(tmp_path)
    servers.append(srv)
    past = NOW - 3 * 3600                          # 斷網 3 小時後補送
    st, out = post(srv, "/bridge/v1/heartbeat", hb(past), {httpd.RECEIVED_AT_HEADER: iso(past + 0.25)})
    assert st == 200 and out["ok"]
    s = srv.receiver.state["sources"]["broker-demo01"]
    assert s["last_heartbeat"] == s["last_seen"] == iso(past)
    assert srv.receiver.now() == NOW                # 時鐘已換回
    st, _ = post(srv, "/bridge/v1/heartbeat", hb(NOW))
    assert st == 200 and srv.receiver.state["sources"]["broker-demo01"]["last_heartbeat"] == iso(NOW)


def test_override_up_to_five_seconds_ahead_ok_beyond_rejected(tmp_path, servers):
    srv = start(tmp_path)
    servers.append(srv)
    assert post(srv, "/bridge/v1/heartbeat", hb(NOW), {httpd.RECEIVED_AT_HEADER: iso(NOW + 5)})[0] == 200
    st, out = post(srv, "/bridge/v1/heartbeat", hb(NOW), {httpd.RECEIVED_AT_HEADER: iso(NOW + 6)})
    assert st == 400 and "晚於本機時鐘" in out["error"]
    for bad in ("yesterday", "2025-12-06T05:00:00", "nan"):
        st, out = post(srv, "/bridge/v1/heartbeat", hb(NOW), {httpd.RECEIVED_AT_HEADER: bad})
        assert st == 400 and "格式" in out["error"], bad


def test_override_requires_configured_and_correct_token(tmp_path, servers):
    srv = start(tmp_path, token=None)
    servers.append(srv)
    st, out = post(srv, "/bridge/v1/heartbeat", hb(NOW), {httpd.RECEIVED_AT_HEADER: iso(NOW - 60)}, token=None)
    assert st == 400 and "令牌" in out["error"]
    assert "broker-demo01" not in srv.receiver.state["sources"]          # 沒有被當成現在處理
    srv2 = start(tmp_path, name="mac2")
    servers.append(srv2)
    st, _ = post(srv2, "/bridge/v1/heartbeat", hb(NOW), {httpd.RECEIVED_AT_HEADER: iso(NOW - 60)},
                 token=TOKEN + "x")
    assert st == 401


def test_override_requires_loopback_source(tmp_path, servers):
    srv = start(tmp_path, server_cls=FakeIpServer)
    servers.append(srv)
    st, out = post(srv, "/bridge/v1/heartbeat", hb(NOW), {httpd.RECEIVED_AT_HEADER: iso(NOW - 60)})
    assert st == 400 and "回環" in out["error"]
    assert post(srv, "/bridge/v1/heartbeat", hb(NOW))[0] == 200           # 不帶標頭：照常（令牌對）


def test_without_header_behaviour_is_unchanged(tmp_path, servers):
    """不帶標頭：HTTP 回應與狀態和直接呼叫 Receiver.handle（舊入口）逐位元相同。"""
    srv = start(tmp_path)
    servers.append(srv)
    direct = Receiver(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, port=0, history_check=False),
                      SYMS, tmp_path / "d" / "live", tmp_path / "d" / "state.json", now=Clock(NOW))
    for path, body in (("/bridge/v1/hello", hello(NOW)), ("/bridge/v1/heartbeat", hb(NOW))):
        st, out = post(srv, path, body)
        st2, out2 = direct.handle(path, body, "127.0.0.1")
        assert (st, out) == (st2, json.loads(json.dumps(out2, ensure_ascii=False)))
    a = json.dumps(srv.receiver.state["sources"], sort_keys=True, default=str)
    b = json.dumps(direct.state["sources"], sort_keys=True, default=str)
    assert a == b


def test_replayed_heartbeat_does_not_consume_operator_requests(tmp_path, monkeypatch):
    calls = []
    import fx.operations.bridge_reconcile as br
    monkeypatch.setattr(br, "consume_pending", lambda rec, only_source=None: calls.append(only_source))
    rec = Receiver(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False), SYMS,
                   tmp_path / "live", tmp_path / "state.json", now=Clock(NOW))
    assert rec.handle("/bridge/v1/heartbeat", hb(NOW - 600), now_override=NOW - 600)[0] == 200
    assert calls == []
    assert rec.handle("/bridge/v1/heartbeat", hb(NOW))[0] == 200
    assert calls == ["broker-demo01"]


def test_edge_host_override_guards_and_two_workstations_same_broker(tmp_path, servers):
    # 兩台工作站同時登入相同券商 FXCM-USDDemo02，經回環＋令牌＋X-FX-Edge-Host 分開歸檔
    srv = start(tmp_path)
    servers.append(srv)

    def pkt(server="FXCM-USDDemo02", t=NOW):
        return json.dumps({
            "proto": 1, "ea": "1.0",
            "source": {"server": server, "company": "FXCM"},
            "times": {"server": t + OFF, "gmt": t, "local": t + 28800},
            "connected": True, "queue": 0, "dropped": 0,
            "symbols": [{"sym": "EURUSD", "tick": t + OFF, "bid": 1.1, "spread": 9}],
        }).encode()

    for ws in ("windows-office", "windows-mt4"):
        st, out = post(srv, "/bridge/v1/heartbeat", pkt(), {httpd.EDGE_HOST_HEADER: ws})
        assert st == 200 and out["ok"]
    assert set(srv.receiver.state["sources"]) == {"windows-office", "windows-mt4"}
    for ws in ("windows-office", "windows-mt4"):
        src = srv.receiver.state["sources"][ws]
        assert src["server"] == "FXCM-USDDemo02"
        assert src["workstation"] == ws

    # 去空白與合法大寫/底線正規化
    st, out = post(srv, "/bridge/v1/heartbeat", pkt(), {httpd.EDGE_HOST_HEADER: "  Win_Box01  "})
    assert st == 200 and out["ok"]
    assert srv.receiver.state["sources"]["win-box01"]["workstation"] == "win-box01"

    # 非法格式（空格、路徑跳脫、空字串、過長、前導連字號、特殊字元）均 400 拒收
    for bad in ("", "   ", "bad host", "../etc", "a/b", "-lead", "_lead", "x" * 49, "!@#"):
        st, out = post(srv, "/bridge/v1/heartbeat", pkt(), {httpd.EDGE_HOST_HEADER: bad})
        assert st == 400 and "格式不合法" in out["error"], (bad, out)

    # 非回環來源 400 拒收
    lan_srv = start(tmp_path, server_cls=FakeIpServer, name="lan")
    servers.append(lan_srv)
    st, out = post(lan_srv, "/bridge/v1/heartbeat", pkt(), {httpd.EDGE_HOST_HEADER: "windows-office"})
    assert st == 400 and "回環" in out["error"]

    # 未配置共享令牌 400 拒收
    no_tok_srv = start(tmp_path, token=None, name="notok")
    servers.append(no_tok_srv)
    st, out = post(no_tok_srv, "/bridge/v1/heartbeat", pkt(), {httpd.EDGE_HOST_HEADER: "windows-office"}, token=None)
    assert st == 400 and "令牌" in out["error"]
    assert no_tok_srv.receiver.state["sources"] == {}

    # 令牌錯先 401
    st, _ = post(srv, "/bridge/v1/heartbeat", pkt(), {httpd.EDGE_HOST_HEADER: "windows-office"}, token=TOKEN + "x")
    assert st == 401

