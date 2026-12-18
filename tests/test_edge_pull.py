"""follow ↔ pull 經記憶體管道（不用真 SSH）：端到端、斷點續拉、重複不重轉、鏈不連續停拉、退避重連、遠端指令固定。"""
import json
import os
import threading
import time
from pathlib import Path

import pytest

from fx.bridge import httpd
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import config
from fx.edge.follow import follow, parse_in, wire
from fx.edge.outbox import Outbox, decode_body, iso, parse_iso
from fx.edge.pull import ChainAlarm, Puller, Session, build_follow_command, make_forwarder
from fx.edge.server import make_edge_server
from fx.shadow.hosts import Host

SYMS = {"EURUSD": config.symbol("EURUSD")}
TOKEN = "edge-token-0123456789abcd"
OFF = 7200


def hb_body(t, i=0):
    return json.dumps({"proto": 1, "ea": "1.0", "source": {"server": "FXCM-USDReal03", "company": "FXCM"},
                       "times": {"server": t + OFF, "gmt": t, "local": t}, "connected": True, "queue": i,
                       "dropped": 0, "symbols": [{"sym": "EURUSD", "tick": t + OFF, "bid": 1.1, "spread": 9}]}).encode()


def fill(ob, n, t0=1_765_274_400.0):
    return [ob.append("heartbeat", "/bridge/v1/heartbeat", hb_body(int(t0) + 10 * i, i), t0 + 10 * i)
            for i in range(n)]


class FakeForward:
    def __init__(self, codes=None):
        self.calls, self.codes = [], list(codes or [])

    def __call__(self, path, body, at):
        self.calls.append((path, body, at))
        return (self.codes.pop(0) if self.codes else 200), b'{"ok":true}'


def pipe_transport(outbox_dir, *, heartbeat_s=60.0, diagnostic=None):
    """open_session(from) → 在執行緒裡跑 follow，經兩對 os.pipe 連到 Session。"""
    threads = []

    def open_session(from_seq):
        in_r, in_w = os.pipe()          # Mac → 工作站 stdin
        out_r, out_w = os.pipe()        # 工作站 stdout → Mac
        fin, fout = os.fdopen(in_r, "rb"), os.fdopen(out_w, "wb")
        rd = Outbox(outbox_dir)
        th = threading.Thread(target=lambda: (follow(rd, from_seq, fin, fout, heartbeat_s=heartbeat_s,
                                                    poll_s=0.02, diagnostic=diagnostic),
                                              fout.close(), fin.close()), daemon=True)
        th.start()
        threads.append(th)

        def closer():
            th.join(5)
        return Session(os.fdopen(out_r, "rb"), os.fdopen(in_w, "wb"), closer)
    open_session.threads = threads
    return open_session


def pull_once(p, transport, **kw):
    return p.run_forever(transport, sleep=lambda s: None, silence_s=0.4, max_sessions=1, **kw)


def test_market_diagnostic_requires_recent_receiver_status(tmp_path):
    import fx.edge.follow as stream
    from fx.edge.settings import EdgeConfig
    cfg = EdgeConfig(root=tmp_path)
    assert stream._market_diagnostic(cfg) == "receiver_stopped"
    cfg.status_file.parent.mkdir()
    cfg.status_file.write_text("[]")
    assert stream._market_diagnostic(cfg) == "unknown"
    now = time.time()
    for age in (100, -50):
        cfg.status_file.write_text(json.dumps({"now": iso(now - age)}))
        assert stream._market_diagnostic(cfg) == "receiver_stopped"
    cfg.status_file.write_text(json.dumps({"now": iso(now - 1)}))
    if os.name != "nt":
        assert stream._market_diagnostic(cfg) == "listening"


def test_home_diagnostic_travels_even_when_outbox_empty(tmp_path):
    fwd = FakeForward()
    with_heartbeat = pipe_transport(tmp_path / "ws", heartbeat_s=0.08, diagnostic=lambda: "mt4_stopped")
    pull = Puller("windows-mt4", tmp_path / "mac", fwd)
    stop = threading.Event()
    timer = threading.Timer(0.16, stop.set)
    timer.start()
    try:
        assert pull.run_session(with_heartbeat(1), silence_s=2, stop=stop) == 0
        status = json.loads((pull.dir / "pull_status.json").read_text())
        assert status["market"] == "mt4_stopped" and status["market_at"]
        assert status["cursor_seq"] == 0 and not fwd.calls
        pull._market_status({"market": "normal"})
        assert "market" not in pull.status and "market_at" not in pull.status
    finally:
        timer.cancel()
        pull.close()


def test_follow_pull_end_to_end_mirror_cursor_ack(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    recs = fill(ob, 5)
    fwd = FakeForward()
    p = Puller("windows-office", tmp_path / "mac", fwd)
    assert pull_once(p, pipe_transport(tmp_path / "ws")) == 0
    assert [c[1] for c in fwd.calls] == [decode_body(r) for r in recs]
    assert [c[0] for c in fwd.calls] == ["/bridge/v1/heartbeat"] * 5
    assert [c[2] for c in fwd.calls] == [parse_iso(r["at"]) for r in recs]   # 帶工作站原始接收時刻
    cur = json.loads((tmp_path / "mac" / "windows-office" / "cursor.json").read_text())
    assert cur["seq"] == 5 and cur["h"] == recs[-1]["h"]
    assert ob.acked()["acked_seq"] == 5 and ob.acked()["last_contact"]
    src = sorted((tmp_path / "ws").glob("outbox-*.jsonl"))
    mir = sorted((tmp_path / "mac" / "windows-office" / "outbox").glob("outbox-*.jsonl"))
    assert [m.name for m in mir] == [s.name for s in src]
    assert [m.read_bytes() for m in mir] == [s.read_bytes() for s in src]    # 原樣鏡像
    status = json.loads((tmp_path / "mac" / "windows-office" / "pull_status.json").read_text())
    assert status["cursor_seq"] == 5 and status["forwarded"] == 5
    p.close()


def test_resume_from_cursor_and_duplicates_not_forwarded(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    first = fill(ob, 3)
    fwd = FakeForward()
    p = Puller("h1", tmp_path / "mac", fwd)
    pull_once(p, pipe_transport(tmp_path / "ws"))
    p.close()
    assert len(fwd.calls) == 3
    more = [ob.append("heartbeat", "/bridge/v1/heartbeat", hb_body(1_765_280_000 + i), 1_765_280_000.0 + i)
            for i in range(4)]
    fwd2 = FakeForward()
    p = Puller("h1", tmp_path / "mac", fwd2)              # 重開（游標從檔案讀）
    assert p.cursor["seq"] == 3
    pull_once(p, pipe_transport(tmp_path / "ws"))
    assert [c[1] for c in fwd2.calls] == [decode_body(r) for r in more]   # 只轉送新的 4 筆
    # 重複記錄（例如重連後對方重送）：不轉送
    n = len(fwd2.calls)
    for r in first + more:
        assert p.handle(dict(r)) is False
    assert len(fwd2.calls) == n and p.stats["duplicates"] == 7
    # 同 seq 但 h 不同（前綴被改寫）⟹ 告警
    forged = dict(more[-1])
    forged["h"] = "f" * 64
    with pytest.raises(ChainAlarm):
        p.handle(forged)
    p.close()


def test_chain_discontinuity_stops_pull_without_overwrite(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    fill(ob, 3)
    fwd = FakeForward()
    p = Puller("h1", tmp_path / "mac", fwd)
    pull_once(p, pipe_transport(tmp_path / "ws"))
    p.close()
    cur_before = (tmp_path / "mac" / "h1" / "cursor.json").read_bytes()
    mirror_before = [m.read_bytes() for m in sorted((tmp_path / "mac" / "h1" / "outbox").glob("*.jsonl"))]
    # 工作站的寄件匣被換成另一條鏈（例如重建）：seq 4 的 prev 接不上 Mac 的游標
    ob.close()
    other = tmp_path / "ws2"
    ob2 = Outbox(other, writer=True)
    fill(ob2, 6, t0=1_765_300_000.0)
    fwd2 = FakeForward()
    p = Puller("h1", tmp_path / "mac", fwd2)
    assert pull_once(p, pipe_transport(other)) == 2
    assert fwd2.calls == []
    alarm = json.loads((tmp_path / "mac" / "h1" / "alarm.json").read_text())
    assert "接不上" in alarm["reason"] and alarm["cursor_seq"] == 3
    assert (tmp_path / "mac" / "h1" / "cursor.json").read_bytes() == cur_before
    assert [m.read_bytes() for m in sorted((tmp_path / "mac" / "h1" / "outbox").glob("*.jsonl"))] == mirror_before
    assert json.loads((tmp_path / "mac" / "h1" / "pull_status.json").read_text())["state"] == "alarm"
    assert pull_once(p, pipe_transport(other)) == 2          # 告警檔在 ⟹ 不再拉
    p.close()


def test_remote_shorter_than_cursor_alarms(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    fill(ob, 2)
    p = Puller("h1", tmp_path / "mac", FakeForward())
    p.cursor = {"seq": 5, "h": "a" * 64}                    # Mac 已拉到 5，工作站卻只有 2（被截尾）
    assert pull_once(p, pipe_transport(tmp_path / "ws")) == 2
    assert "截尾" in json.loads((tmp_path / "mac" / "h1" / "alarm.json").read_text())["reason"]
    p.close()


def test_transient_receiver_error_retries_without_advancing(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    recs = fill(ob, 3)
    fwd = FakeForward(codes=[200, 503])                     # 第 2 筆 Mac 接收端暫時不可用
    p = Puller("h1", tmp_path / "mac", fwd)
    sleeps = []
    rc = p.run_forever(pipe_transport(tmp_path / "ws"), sleep=sleeps.append, silence_s=0.4, max_sessions=2)
    assert rc == 0
    assert [c[1] for c in fwd.calls] == [decode_body(recs[0]), decode_body(recs[1]),
                                         decode_body(recs[1]), decode_body(recs[2])]
    assert p.cursor["seq"] == 3 and sleeps[:1] == [1.0]
    p.close()


def test_stop_codes_and_content_rejects(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    fill(ob, 3)
    p = Puller("h1", tmp_path / "mac", FakeForward(codes=[422, 200, 401]))
    assert pull_once(p, pipe_transport(tmp_path / "ws")) == 3          # 401 設定問題 ⟹ 停拉
    assert p.cursor["seq"] == 2 and p.stats["rejected"] == 1
    rej = (tmp_path / "mac" / "h1" / "rejected.jsonl").read_text().splitlines()
    assert json.loads(rej[0])["seq"] == 1
    p.close()


def test_events_are_mirrored_but_not_forwarded(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    fill(ob, 1)
    ob.close()
    seg = sorted((tmp_path / "ws").glob("outbox-*.jsonl"))[0]
    with open(seg, "ab") as f:
        f.write(b'{"at":"2025')                               # 殘行 ⟹ 重開時記一筆 outbox_recovered
    ob = Outbox(tmp_path / "ws", writer=True)
    fwd = FakeForward()
    p = Puller("h1", tmp_path / "mac", fwd)
    pull_once(p, pipe_transport(tmp_path / "ws"))
    assert len(fwd.calls) == 1 and p.cursor["seq"] == 2 and p.stats["events"] == 1
    ev = json.loads((tmp_path / "mac" / "h1" / "events.jsonl").read_text().splitlines()[0])
    assert ev["kind"] == "outbox_recovered"
    p.close()


def test_single_puller_per_host(tmp_path):
    from fx.edge.pull import PullError
    p = Puller("h1", tmp_path, FakeForward())
    with pytest.raises(PullError):
        Puller("h1", tmp_path, FakeForward())
    p.close()


def test_follow_protocol_guards(tmp_path):
    ob = Outbox(tmp_path / "ws", writer=True)
    fill(ob, 2)
    with pytest.raises(ValueError):
        parse_in(b'{"type":"ack","v":1,"seq":1,"x":1}\n')
    with pytest.raises(ValueError):
        parse_in(b'{"type":"ack","v":2,"seq":1}\n')
    with pytest.raises(ValueError):
        parse_in(b'{"type":"ack","v":1,"seq":"1"}\n')
    assert parse_in(b'{"type":"ack","v":1,"seq":1}\n') == 1
    # ack 超過已送出的 ⟹ error 行並結束（碼 2）
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    fin, fout = os.fdopen(in_r, "rb"), os.fdopen(out_w, "wb")
    rd = Outbox(tmp_path / "ws")
    res = {}
    th = threading.Thread(target=lambda: res.setdefault("rc", follow(rd, 2, fin, fout, heartbeat_s=0.05,
                                                                     poll_s=0.02)))
    th.start()
    w, r = os.fdopen(in_w, "wb"), os.fdopen(out_r, "rb")
    hello = json.loads(r.readline())
    assert hello == {"type": "hello", "v": 1, "from": 2, "last_seq": 2, "acked_seq": 0,
                     "max_line": hello["max_line"]}
    assert json.loads(r.readline())["rec"]["seq"] == 2
    hb = json.loads(r.readline())
    assert hb["type"] == "hb" and hb["last_seq"] == 2
    w.write(wire({"type": "ack", "v": 1, "seq": 9}))
    w.flush()
    while True:
        m = json.loads(r.readline())
        if m["type"] == "error":
            break
    assert "超過" in m["error"]
    th.join(5)
    assert res["rc"] == 2 and ob.acked()["acked_seq"] == 0
    w.close()
    r.close()


def test_follow_command_is_pinned(tmp_path):
    key = tmp_path / "id"
    key.write_text("x")
    host = Host("windows-office", "10.0.0.5", "fx", key, key, python="runtime\\python.exe",
                remote_root=".fx-shadow-worker", remote_home="C:/Users/fx")
    argv = build_follow_command(host, ".fx-shadow-worker", 42)
    assert argv[-1] == "cd /d C:\\Users\\fx\\.fx-shadow-worker && runtime\\python.exe -u -m fx.edge outbox follow --from 42"
    assert argv[-2] == "fx@10.0.0.5" and "BatchMode=yes" in argv
    for bad in ("42; del *", 0, -1, 1.5, True):
        with pytest.raises(ValueError):
            build_follow_command(host, ".fx-shadow-worker", bad)
    with pytest.raises(ValueError):
        build_follow_command(host, ".fx & calc", 1)


def test_full_chain_fake_ea_to_mac_receiver_with_original_times(tmp_path):
    """假 EA → 工作站 edge 伺服器（本機 Receiver＋寄件匣）→ follow ↔ pull → Mac 接收端（真 HTTP，臨時埠）。
    Mac 斷開期間的心跳以工作站接收時刻入帳；行情零缺、零重複。"""
    import http.client
    from fx.bridge import protocol

    class Clock:
        def __init__(self, t):
            self.t = float(t)

        def __call__(self):
            return self.t
    t0 = 1765274400                      # 週二 10:00 UTC
    ws_clock, mac_clock = Clock(t0), Clock(t0 + 4 * 3600)       # Mac 在 4 小時後才拉到
    ob = Outbox(tmp_path / "ws" / "outbox", writer=True, now=ws_clock)
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, history_check=False)
    edge = make_edge_server(cfg, SYMS, tmp_path / "ws" / "live", tmp_path / "ws" / "state.json", ob, port=0,
                            now=ws_clock)
    mac = httpd.make(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, port=0, history_check=False),
                     SYMS, tmp_path / "mac" / "live", tmp_path / "mac" / "state.json", now=mac_clock)
    for s in (edge, mac):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        def post(obj, path):
            c = http.client.HTTPConnection("127.0.0.1", edge.server_address[1], timeout=10)
            c.request("POST", path, body=json.dumps(obj).encode(),
                      headers={"Content-Type": "application/json", protocol.TOKEN_HEADER: TOKEN})
            r = c.getresponse()
            out = json.loads(r.read())
            c.close()
            assert r.status == 200, out
            return out
        envl = lambda t: {"proto": 1, "ea": "1.0", "source": {"server": "FXCM-USDReal03", "company": "FXCM"},  # noqa: E731
                          "times": {"server": t + OFF, "gmt": t, "local": t}}
        post({**envl(t0), "symbols": [{"sym": "EURUSD", "digits": 5, "point": 1e-05}], "backfill_days": 7},
             "/bridge/v1/hello")
        for k in range(30):                               # 30 分鐘：每分鐘一根實時根＋一次心跳
            t = t0 + 60 * (k + 1)
            ws_clock.t = t + 1
            m = t - 60
            post({**envl(t), "sym": "EURUSD", "digits": 5, "point": 1e-05, "spread_now": 9,
                  "range": {"from": m + OFF, "to": m + OFF},
                  "bars": [{"t": m + OFF, "o": 1.1, "h": 1.1002, "l": 1.0999, "c": 1.1001, "v": 10, "bf": 0,
                            "off": OFF, "sp": {"c": 8, "max": 12, "avg": 9.0, "n": 60}}]}, "/bridge/v1/bars")
            post({**envl(t), "connected": True, "queue": 0, "dropped": 0,
                  "symbols": [{"sym": "EURUSD", "tick": t + OFF, "bid": 1.1, "spread": 9}]}, "/bridge/v1/heartbeat")
        assert ob.last_seq == 61
        fwd = make_forwarder(mac.server_address[1], TOKEN, now=mac_clock)
        p = Puller("windows-office", tmp_path / "mac" / "edge", fwd)
        assert pull_once(p, pipe_transport(tmp_path / "ws" / "outbox")) == 0
        p.close()
        assert p.cursor["seq"] == 61 and p.stats["forwarded"] == 61 and p.stats["rejected"] == 0
        a = edge.receiver.store.read("fxcm-usdreal03", "EURUSD")
        b = mac.receiver.store.read("fxcm-usdreal03", "EURUSD")
        assert len(b) == 30 and not b["time"].duplicated().any()
        assert list(a["time"]) == list(b["time"]) and list(a["bid_close"]) == list(b["bid_close"])
        assert (b["recv_time"] == a["recv_time"]).all()              # 以工作站接收時刻落盤
        s = mac.receiver.state["sources"]["fxcm-usdreal03"]
        last_at = ob.read(61, 1)[0]["at"]
        assert s["last_heartbeat"] == iso(parse_iso(last_at)).split(".")[0] + "+00:00"
        assert mac.receiver.state["sources"]["fxcm-usdreal03"]["symbols"]["EURUSD"]["counts"]["late"] == 0
        # 再拉一次：沒有新記錄 ⟹ 不重複轉送
        p = Puller("windows-office", tmp_path / "mac" / "edge", fwd)
        pull_once(p, pipe_transport(tmp_path / "ws" / "outbox"))
        p.close()
        assert p.stats["forwarded"] == 0 and len(mac.receiver.store.read("fxcm-usdreal03", "EURUSD")) == 30
    finally:
        for s in (edge, mac):
            s.shutdown()
            s.server_close()
        ob.close()


def test_ssh_transport_reaps_child_after_kill(monkeypatch):
    import io
    import subprocess
    from fx.edge import pull as pull_mod

    events = []

    class StubChild:
        def __init__(self):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO()
            self._alive = True

        def poll(self):
            return None if self._alive else -9

        def terminate(self):
            events.append("terminate")

        def kill(self):
            events.append("kill")

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if len([e for e in events if e[0] == "wait"]) == 1:
                raise subprocess.TimeoutExpired(cmd="ssh", timeout=timeout)
            self._alive = False
            return -9

    stub = StubChild()
    monkeypatch.setattr(pull_mod, "build_follow_command", lambda *_a, **_k: ["ssh", "dummy"])
    monkeypatch.setattr(pull_mod.subprocess, "Popen", lambda *_a, **_k: stub)

    session = pull_mod.ssh_transport(object(), ".fx-shadow-worker")(1)
    session.close()
    assert events == ["terminate", ("wait", 5), "kill", ("wait", 5)]
    assert stub.poll() == -9


def test_forwarder_edge_host_end_to_end_separates_two_workstations_on_same_broker(tmp_path):
    """兩台工作站（同券商 FXCM-USDDemo02）各自經 EdgeServer(workstation) → follow ↔ Puller →
    make_forwarder(..., edge_host=...) 送往同一台 Mac 接收端，Mac 端按工作站分開歸檔。"""
    import http.client
    from fx.bridge import protocol

    class Clock:
        def __init__(self, t):
            self.t = float(t)

        def __call__(self):
            return self.t

    t0 = 1765274400
    ws_clock, mac_clock = Clock(t0), Clock(t0 + 600)
    mac = httpd.make(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, port=0, history_check=False),
                     SYMS, tmp_path / "mac" / "live", tmp_path / "mac" / "state.json", now=mac_clock)
    threading.Thread(target=mac.serve_forever, daemon=True).start()
    edges, outboxes = {}, {}
    try:
        for ws, price in (("windows-office", 1.101), ("windows-mt4", 1.102)):
            ob = Outbox(tmp_path / ws / "outbox", writer=True, now=ws_clock)
            outboxes[ws] = ob
            cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, history_check=False)
            srv = make_edge_server(cfg, SYMS, tmp_path / ws / "live", tmp_path / ws / "state.json", ob,
                                   port=0, now=ws_clock, workstation=ws)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            edges[ws] = srv

            def post_ws(obj, path, port=srv.server_address[1]):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                c.request("POST", path, body=json.dumps(obj).encode(),
                          headers={"Content-Type": "application/json", protocol.TOKEN_HEADER: TOKEN})
                r = c.getresponse()
                out = json.loads(r.read())
                c.close()
                assert r.status == 200, out

            envl = {"proto": 1, "ea": "1.0", "source": {"server": "FXCM-USDDemo02", "company": "FXCM"},
                    "times": {"server": t0 + 60 + OFF, "gmt": t0 + 60, "local": t0 + 60}}
            post_ws({**envl, "symbols": [{"sym": "EURUSD", "digits": 5, "point": 1e-05}], "backfill_days": 7},
                    "/bridge/v1/hello")
            post_ws({**envl, "sym": "EURUSD", "digits": 5, "point": 1e-05, "spread_now": 9,
                     "range": {"from": t0 + OFF, "to": t0 + OFF},
                     "bars": [{"t": t0 + OFF, "o": price, "h": price + 0.0002, "l": price - 0.0001,
                               "c": price, "v": 10, "bf": 0, "off": OFF,
                               "sp": {"c": 8, "max": 12, "avg": 9.0, "n": 60}}]},
                    "/bridge/v1/bars")
            fwd = make_forwarder(mac.server_address[1], TOKEN, now=mac_clock, edge_host=ws)
            p = Puller(ws, tmp_path / "mac" / "edge", fwd)
            try:
                assert pull_once(p, pipe_transport(tmp_path / ws / "outbox")) == 0
                assert p.stats["forwarded"] == 2 and p.stats["rejected"] == 0
            finally:
                p.close()

        assert set(mac.receiver.state["sources"]) == {"windows-office", "windows-mt4"}
        assert mac.receiver.store.read("windows-office", "EURUSD").iloc[0]["bid_close"] == pytest.approx(1.101)
        assert mac.receiver.store.read("windows-mt4", "EURUSD").iloc[0]["bid_close"] == pytest.approx(1.102)
        for ws in ("windows-office", "windows-mt4"):
            assert mac.receiver.state["sources"][ws]["workstation"] == ws
            assert mac.receiver.state["sources"][ws]["server"] == "FXCM-USDDemo02"
    finally:
        for s in list(edges.values()) + [mac]:
            s.shutdown()
            s.server_close()
        for ob in outboxes.values():
            ob.close()


def test_pull_main_passes_host_id_as_edge_host(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import config
    from fx.edge import pull as pull_mod
    from fx.edge import settings as edge_settings
    from fx.shadow import hosts as hosts_mod

    seen = {}
    monkeypatch.setattr(edge_settings, "merged_settings", lambda: {
        "bridge": {"port": 8790},
        "edge": {"pull": {"data_dir": str(tmp_path / "edge")}},
    })
    monkeypatch.setattr(hosts_mod, "load_hosts", lambda _st: {
        "windows-office": SimpleNamespace(id="windows-office", enabled=True, remote_root=".fx")
    })
    monkeypatch.setattr(httpd, "load_token", lambda *_a, **_k: TOKEN)
    monkeypatch.setattr(config, "ROOT", tmp_path)

    def fake_make_forwarder(port, token, **kw):
        seen["port"] = port
        seen["token"] = token
        seen["kw"] = kw
        return FakeForward()

    class StubPuller:
        def __init__(self, host_id, data_dir, fwd):
            seen["puller"] = (host_id, data_dir)
            self.cursor = {"seq": 0}
            self.dir = data_dir / host_id
            self.receiver = None

        def run_forever(self, transport, *, stop, max_sessions):
            seen["max_sessions"] = max_sessions
            return 0

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(pull_mod, "make_forwarder", fake_make_forwarder)
    monkeypatch.setattr(pull_mod, "Puller", StubPuller)
    monkeypatch.setattr(pull_mod, "ssh_transport", lambda *_a: "transport")

    assert pull_mod.main("windows-office", max_sessions=1) == 0
    assert seen["port"] == 8790 and seen["token"] == TOKEN
    assert seen["kw"] == {"edge_host": "windows-office"}
    assert seen["closed"] is True

