"""接收端：令牌與綁定檢查、HTTP 安全、時間換算、去重覆蓋、抗崩潰寫盤、缺口（週末不算）。

HTTP 層一律綁 127.0.0.1 的臨時端口；「非回環必須有令牌」只把地址的值餵給檢查函數，不真的綁。
"""
import http.client
import json
import os
import threading
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fx.bridge import httpd, livestore, protocol, timeconv
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import config

SYMS = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}
TOKEN = "t" * 24
OFF = 7200


def ts(s) -> int:
    return int(pd.Timestamp(s, tz="UTC").timestamp())


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


def env(server_t, gmt, server="Broker-Demo01"):
    return {"proto": 1, "ea": "1.0", "source": {"server": server, "company": "Broker Ltd"},
            "times": {"server": server_t, "gmt": gmt, "local": gmt + 28800}}


def bar(utc, off=OFF, live=True, price=1.1, spread=(8, 12, 9.0, 60), digits=5):
    p = round(price, digits)
    b = {"t": utc + off, "o": p, "h": round(p + 0.0002, digits), "l": round(p - 0.0001, digits), "c": p, "v": 10,
         "bf": 0 if live else 1}
    if live:
        b["off"] = off
        b["sp"] = {"c": spread[0], "max": spread[1], "avg": spread[2], "n": spread[3]}
    return b


def bars_pkt(bars, now, *, off=OFF, sym="EURUSD", digits=5, rfrom=None, server="Broker-Demo01"):
    return {**env(now + off, now, server), "sym": sym, "digits": digits, "point": 10.0 ** -digits, "spread_now": 9,
            "range": {"from": rfrom if rfrom is not None else bars[0]["t"], "to": bars[-1]["t"]}, "bars": bars}


def hello_pkt(now, syms=(("EURUSD", 5),), off=OFF, days=7):
    return {**env(now + off, now), "symbols": [{"sym": s, "digits": d, "point": 10.0 ** -d} for s, d in syms],
            "backfill_days": days}


def post(rec, kind, obj):
    return rec.handle(f"/bridge/v1/{kind}", json.dumps(obj).encode())


@pytest.fixture
def mk(tmp_path):
    def make(now, **cfg):
        c = BridgeConfig(symbol_map={"EURUSD": "EURUSD", "XAUUSD.m": "XAUUSD"}, history_check=False, **cfg)
        clock = Clock(now)
        rec = Receiver(c, SYMS, tmp_path / "live", tmp_path / "state.json", now=clock)
        return rec, clock
    return make


# ── 令牌與綁定 ───────────────────────────────────────────
@pytest.mark.parametrize("bind,token,bad", [
    ("127.0.0.1", None, False),
    ("::1", None, False),
    ("192.168.1.20", None, True),            # 局域網地址沒令牌 ⟹ 拒絕
    ("192.168.1.20", "short", True),         # 令牌太短
    ("192.168.1.20", TOKEN, False),
    ("10.0.0.5", TOKEN, False),
    ("0.0.0.0", TOKEN, True),                # 全部網卡：不許
    ("::", TOKEN, True),
    ("my-mac.local", TOKEN, True),           # 不收主機名
])
def test_check_config_bind_and_token(bind, token, bad):
    errs = httpd.check_config(bind, 8790, token, [])
    assert bool(errs) == bad, errs


@pytest.mark.parametrize("port", [80, 8770, 8801, 70000])
def test_check_config_port(port):
    assert httpd.check_config("127.0.0.1", port, None, [])


def test_check_config_allow_ips():
    assert httpd.check_config("127.0.0.1", 8790, None, ["192.168.1.0/24", "10.0.0.7"]) == []
    assert httpd.check_config("127.0.0.1", 8790, None, ["not-an-ip"])


def test_ip_allowed():
    assert httpd.ip_allowed("192.168.1.30", [])
    assert httpd.ip_allowed("192.168.1.30", ["192.168.1.0/24"])
    assert not httpd.ip_allowed("192.168.2.30", ["192.168.1.0/24"])
    assert httpd.ip_allowed("127.0.0.1", ["192.168.1.30"])          # 本機回環照收（模擬 EA、自檢）
    assert not httpd.ip_allowed("garbage", ["192.168.1.30"])


def test_load_token_sources(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    envf.write_text("OANDA_API_KEY=zzz\nFX_BRIDGE_TOKEN='from-env-file-123456'\n", encoding="utf-8")
    assert httpd.load_token({}, tmp_path, env_path=envf) == "from-env-file-123456"
    tf = tmp_path / "tok.txt"
    tf.write_text("from-token-file-123456\n", encoding="utf-8")
    assert httpd.load_token({"token_file": str(tf)}, tmp_path, env_path=envf) == "from-token-file-123456"
    monkeypatch.setenv("FX_BRIDGE_TOKEN", "from-environ-123456")
    assert httpd.load_token({"token_file": str(tf)}, tmp_path, env_path=envf) == "from-environ-123456"
    monkeypatch.delenv("FX_BRIDGE_TOKEN")
    assert httpd.load_token({}, tmp_path, env_path=tmp_path / "missing.env") is None
    with pytest.raises(httpd.ConfigError):
        httpd.load_token({"token_file": "nope.txt"}, tmp_path, env_path=envf)


@pytest.mark.parametrize("assigned", [True, False])
def test_serve_refuses_lan_bind_without_token(monkeypatch, tmp_path, assigned):
    """本機網卡和換網後的備選位址都要拒絕。不依賴測試機是否連網。"""
    from fx.bridge import bindaddr

    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: assigned and ip == "192.168.1.20")
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: "192.168.1.21")
    called = []
    monkeypatch.setattr(httpd, "make", lambda *a, **k: called.append(1))
    monkeypatch.setattr(httpd, "load_token", lambda *a, **k: None)
    monkeypatch.setattr(config, "settings", lambda: {"bridge": {"bind": "192.168.1.20", "port": 8790,
                                                                "symbol_map": {"EURUSD": "EURUSD"}}})
    with pytest.raises(SystemExit) as e:
        httpd.serve()
    assert "令牌" in str(e.value) and not called


# ── HTTP 層 ──────────────────────────────────────────────
@pytest.fixture
def server(tmp_path):
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, port=0, max_body_kb=64, history_check=False)
    srv = httpd.make(cfg, SYMS, tmp_path / "live", tmp_path / "state.json")
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    assert srv.server_address[0] == "127.0.0.1"
    yield srv
    srv.shutdown()
    srv.server_close()


def req(srv, method, path, body=b"", headers=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    h = {"Content-Type": "application/json", protocol.TOKEN_HEADER: TOKEN, **(headers or {})}
    h = {k: v for k, v in h.items() if v is not None}
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, (json.loads(data) if data else None), data


def test_http_token_and_paths(server):
    import time
    now = int(time.time())
    body = json.dumps(hello_pkt(now)).encode()
    st, out, raw = req(server, "POST", "/bridge/v1/hello", body)
    assert st == 200 and out["ok"] and "EURUSD" in out["need"]
    assert b'"need":{' in raw                      # 緊湊格式：EA 按字符串找 "need":{
    assert req(server, "POST", "/bridge/v1/hello", body, {protocol.TOKEN_HEADER: None})[0] == 401
    assert req(server, "POST", "/bridge/v1/hello", body, {protocol.TOKEN_HEADER: TOKEN + "x"})[0] == 401
    assert req(server, "GET", "/bridge/v1/hello")[0] == 404
    assert req(server, "POST", "/bridge/v1/other", body)[0] == 404
    assert req(server, "POST", "/api/status", body)[0] == 404
    assert req(server, "POST", "/bridge/v1/hello", body, {"Content-Type": "text/plain"})[0] == 415
    assert req(server, "POST", "/bridge/v1/hello", body, {"Origin": "http://evil.example"})[0] == 403
    assert req(server, "POST", "/bridge/v1/hello", b"x" * (65 * 1024))[0] == 413
    st, out, _ = req(server, "POST", "/bridge/v1/hello", b'{"proto":1')
    assert st == 400 and out["error"]
    server.receiver.write_state(force=True)        # 狀態文件寫入有 0.5 秒節流；後台線程每 5 秒會補寫
    state = json.loads(Path(server.receiver.state_path).read_text(encoding="utf-8"))
    reasons = [r["reason"] for r in state["rejects"]["recent"]]
    assert any("令牌" in r for r in reasons) and any("JSON" in r for r in reasons)


def test_extra_loopback_listener_still_requires_shared_token(tmp_path):
    cfg = BridgeConfig(bind="127.0.0.1", symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, port=8790,
                       max_body_kb=64, history_check=False)
    srv = httpd.make(cfg, SYMS, tmp_path / "live", tmp_path / "state.json", port=0)
    srv.server_close()  # free the port so the extra listener can claim it
    srv.server_address = ("192.0.2.1", srv.server_address[1])  # exercise non-loopback metadata without binding a public IP
    extra = None
    try:
        extra = httpd.bind_loopback(srv)
        assert extra is not None
        assert req(extra, "POST", "/bridge/v1/hello", b'{"proto":1}', {protocol.TOKEN_HEADER: None})[0] == 401
        assert req(extra, "POST", "/bridge/v1/hello", b'{"proto":1}', {protocol.TOKEN_HEADER: TOKEN})[0] != 401
    finally:
        if extra is not None:
            extra.shutdown()
            extra.server_close()
        srv.server_close()
        srv.receiver.close()


def test_serve_releases_main_server_if_extra_listener_start_fails(monkeypatch):
    closed = []
    class FakeReceiver:
        state = {"listen": "http://127.0.0.1:8790"}
        def close(self): closed.append("receiver")
    class FakeServer:
        receiver = FakeReceiver()
        def server_close(self): closed.append("socket")
        def stop(self): closed.append("stop")
    monkeypatch.setattr(config, "settings", lambda: {"bridge": {"bind": "127.0.0.1", "port": 8790,
                                                                  "symbol_map": {"EURUSD": "EURUSD"}}})
    monkeypatch.setattr(config, "symbols", lambda: SYMS)
    monkeypatch.setattr(config, "data_dir", lambda: Path("/tmp"))
    monkeypatch.setattr(httpd, "make", lambda *a, **k: FakeServer())
    def fail(_server):
        raise httpd.ConfigError("loopback setup failed")
    monkeypatch.setattr(httpd, "bind_loopback", fail)
    with pytest.raises(httpd.ConfigError, match="loopback setup failed"):
        httpd.serve()
    assert closed == ["stop", "socket", "receiver"]


# ── 時間換算 ─────────────────────────────────────────────
@pytest.mark.parametrize("raw,want", [(7200, 7200), (7230, 7200), (7200 - 100, 7200), (10800 + 5, 10800),
                                      (7200 + 400, None), (-18000, -18000), (20 * 3600, None)])
def test_round_offset(raw, want):
    assert timeconv.round_offset(raw)[0] == want


def test_offset_history_confirm_and_resolve():
    h = timeconv.OffsetHistory()
    a = ts("2026-03-04 10:00")
    for i in range(30):
        h.observe(7200, a + 60 * i)
    # 單根異常不改時差
    h.observe(10800, a + 1800)
    h.observe(7200, a + 1860)
    assert len(h.segments) == 1 and h.pending is None
    # 段內的補發根
    assert h.resolve(a + 600 + 7200) == (a + 600, 7200)
    # 第一次觀測之前、中間沒有夏令時切換：沿用
    assert h.resolve(a - 3 * 86400 + 7200) == (a - 3 * 86400, 7200)
    # 往前跨過美國夏令時開始（2026-03-08）……這裡在之後，往後看：
    b = ts("2026-03-10 10:00")
    assert h.resolve(b + 7200) == (None, None)            # 之後跨過了 3 月 8 日 ⟹ 判不了


def test_offset_history_dst_change_between_segments():
    h = timeconv.OffsetHistory()
    a = ts("2026-03-06 15:00")                             # 週五
    for i in range(5):
        h.observe(7200, a + 60 * i)
    b = ts("2026-03-09 08:00")                             # 下週一，美國已換夏令時
    for i in range(5):
        assert h.observe(10800, b + 60 * i) in (None, "changed")
    assert [s["off"] for s in h.segments] == [7200, 10800]
    # 兩段內的都能換算
    assert h.resolve(a + 120 + 7200) == (a + 120, 7200)
    assert h.resolve(b + 120 + 10800) == (b + 120, 10800)
    # 中間（週末之前的空檔）兩側時差不同 ⟹ 判不了
    mid = ts("2026-03-06 18:00")
    assert h.resolve(mid + 7200) == (None, None)


def test_dst_change_between():
    assert timeconv.dst_change_between(ts("2026-11-01 00:00"), ts("2026-11-02 12:00"))       # 美國 11-01 結束夏令時
    assert timeconv.dst_change_between(ts("2026-10-24 00:00"), ts("2026-10-26 00:00"))       # 歐洲 10-25
    assert not timeconv.dst_change_between(ts("2026-11-04 00:00"), ts("2026-11-11 00:00"))
    assert timeconv.dst_change_between(ts("2026-01-01"), ts("2026-07-01"))                   # 半年以上一律當有


def test_live_bars_follow_their_own_offset_and_backfill_across_change_is_quarantined(mk, tmp_path):
    a = ts("2026-03-04 10:00")                             # 週三
    rec, clock = mk(a + 3600)
    st, out = post(rec, "bars", bars_pkt([bar(a + 60 * i) for i in range(5)], a + 3600))
    assert st == 200 and out["added"] == 5
    # 時差換成 +3（模擬換季），實時根照自己的 off 換算
    b = a + 1800
    pk = bars_pkt([bar(b + 60 * i, off=10800) for i in range(4)], a + 3600, off=10800)
    assert post(rec, "bars", pk)[0] == 200
    df = rec.store.read("broker-demo01", "EURUSD")
    assert set(pd.Timestamp(x, unit="s", tz="UTC") for x in [a + 60 * i for i in range(5)] + [b + 60 * i for i in range(4)]) \
        == set(df["time"])
    src = rec.state["sources"]["broker-demo01"]
    assert [s["off"] for s in src["offset"]["segments"]] == [7200, 10800]
    # 夾在中間的補發根（a+600 … a+1200）：兩側時差不同 ⟹ 時間不確定，不進正式數據
    gap = [bar(a + 600 + 60 * i, live=False) for i in range(3)]       # 補發根只帶服務器時間（這裡按 +2 拼）
    st, out = post(rec, "bars", bars_pkt(gap, a + 3600, off=10800))
    assert st == 200 and out["uncertain"] == 3 and out["added"] == 0
    assert len(rec.store.read("broker-demo01", "EURUSD")) == 9
    assert src["symbols"]["EURUSD"]["counts"]["uncertain"] == 3
    assert rec.store.count_uncertain("broker-demo01", "EURUSD") == 3


def test_backfill_within_known_offset_is_converted(mk):
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a + 7200)
    post(rec, "bars", bars_pkt([bar(a + 3600 + 60 * i) for i in range(3)], a + 7200))
    st, out = post(rec, "bars", bars_pkt([bar(a + 60 * i, live=False) for i in range(10)], a + 7200))
    assert st == 200 and out["added"] == 10 and out["uncertain"] == 0
    df = rec.store.read("broker-demo01", "EURUSD")
    bf = df[df["backfill"]]
    assert bf["time"].min() == pd.Timestamp(a, unit="s", tz="UTC")
    assert (bf["offset_from"] == "history").all() and (bf["offset_s"] == OFF).all()


def test_future_bar_rejected_whole_packet(mk):
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a)
    # 時差報錯了（EA 說 +2，其實 K 線按 +3 走）⟹ 換算後在未來一小時
    pk = bars_pkt([bar(a - 120, off=OFF), bar(a + 3600, off=OFF)], a)
    st, out = post(rec, "bars", pk)
    assert st == 400 and "未來" in out["error"]
    assert rec.store.read("broker-demo01", "EURUSD").empty


def test_late_live_bar_counted_but_kept(mk):
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a + 3600)
    st, out = post(rec, "bars", bars_pkt([bar(a)], a + 3600))
    assert st == 200 and out["late"] == 1 and out["added"] == 1


def test_unmapped_symbol_and_digits_mismatch(mk):
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a + 600)
    st, out = post(rec, "hello", hello_pkt(a + 600, syms=(("EURUSD", 5), ("GBPUSD", 5), ("XAUUSD.m", 2))))
    assert st == 200 and "GBPUSD" in out["reject"] and set(out["need"]) == {"EURUSD", "XAUUSD.m"}
    st, out = post(rec, "bars", bars_pkt([bar(a, live=True)], a + 600, sym="GBPUSD"))
    assert st == 422 and "未映射" in out["error"]
    st, _ = post(rec, "bars", bars_pkt([bar(a, price=2000.0, digits=2)], a + 600, sym="XAUUSD.m", digits=2))
    assert st == 200                                       # 小數位不一致：照收
    ss = rec.state["sources"]["broker-demo01"]["symbols"]["XAUUSD"]
    assert ss["digits_mismatch"] and ss["digits_ea"] == 2 and ss["digits_cfg"] == 3
    assert "GBPUSD" in rec.state["unmapped"]


# ── 去重與覆蓋 ───────────────────────────────────────────
def test_dedup_live_beats_backfill_in_any_order(mk):
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a + 600)
    clock.t = a + 600
    post(rec, "bars", bars_pkt([bar(a, live=False, price=1.2)], a + 600))
    clock.t += 5
    st, out = post(rec, "bars", bars_pkt([bar(a, live=True, price=1.1)], a + 605))
    assert out["replaced"] == 1                             # 實時根覆蓋補發根
    clock.t += 5
    st, out = post(rec, "bars", bars_pkt([bar(a, live=False, price=1.3)], a + 610))
    assert out["ignored"] == 1                              # 補發根不覆蓋實時根
    df = rec.store.read("broker-demo01", "EURUSD")
    assert len(df) == 1 and df["bid_close"].iloc[0] == 1.1 and not df["backfill"].iloc[0]
    clock.t += 5
    post(rec, "bars", bars_pkt([bar(a, live=True, price=1.15)], a + 615))     # 同類後到的覆蓋
    df = rec.store.read("broker-demo01", "EURUSD")
    assert df["bid_close"].iloc[0] == 1.15


def test_ask_rules(mk):
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a + 3600)
    post(rec, "bars", bars_pkt([bar(a + 600, live=False)], a + 3600))         # 同一交易日無先前樣本，不得用 spread_now
    post(rec, "bars", bars_pkt([bar(a + 1200 + 60 * i, spread=(8, 12, 10.0, 60)) for i in range(12)], a + 3600))
    post(rec, "bars", bars_pkt([bar(a + 660, live=False)], a + 3600))         # 同日實時報價不能回填歷史根
    df = rec.store.read("broker-demo01", "EURUSD").set_index("time")
    r0 = df.loc[pd.Timestamp(a + 600, unit="s", tz="UTC")]
    r1 = df.loc[pd.Timestamp(a + 660, unit="s", tz="UTC")]
    rl = df.loc[pd.Timestamp(a + 1200, unit="s", tz="UTC")]
    assert r0["ask_rule"] == r1["ask_rule"] == "missing_prior_session_spread"
    assert np.isnan(r0["ask_close"]) and np.isnan(r1["ask_close"])
    assert r0["bid_close"] == r1["bid_close"] == 1.1
    assert rl["ask_rule"] == "live_avg" and rl["spread_close"] == 8 and rl["spread_n"] == 60
    for x in (r0, r1):
        assert all(np.isnan(x[f"ask_{field}"]) for field in ("open", "high", "low", "close"))
    assert rl["ask_high"] >= max(rl["ask_open"], rl["ask_close"], rl["ask_low"])


# ── 抗崩潰寫盤 ───────────────────────────────────────────
def _rows(times, backfill=False, price=1.1):
    t = pd.to_datetime(times, utc=True)
    df = pd.DataFrame({"time": t})
    for f in ("open", "high", "low", "close"):
        df[f"bid_{f}"] = price
        df[f"ask_{f}"] = price + 0.0001
    df["ticks"] = 1
    df["backfill"] = backfill
    df["recv_time"] = pd.Timestamp("2026-03-04", tz="UTC")
    df["ask_rule"], df["offset_from"], df["point"], df["digits"] = "live_avg", "bar", 1e-5, 5
    return df


def test_crash_mid_write_keeps_old_file(tmp_path, monkeypatch):
    st = livestore.LiveStore(tmp_path)
    st.write("src", "EURUSD", _rows(["2026-03-04 10:00", "2026-03-04 10:01"]))
    f = tmp_path / "src" / "EURUSD" / "m1" / "day" / "2026-03-04.parquet"
    before = f.read_bytes()
    real = pd.DataFrame.to_parquet

    def half_then_die(self, path, *a, **k):
        Path(path).write_bytes(b"PAR1 partial")          # 寫了一半
        raise OSError("磁盤滿 / 斷電")
    monkeypatch.setattr(pd.DataFrame, "to_parquet", half_then_die)
    with pytest.raises(OSError):
        st.write("src", "EURUSD", _rows(["2026-03-04 10:02"]))
    monkeypatch.setattr(pd.DataFrame, "to_parquet", real)
    assert f.read_bytes() == before                      # 原文件完好
    assert not list(f.parent.glob(".*.tmp-*"))           # 臨時文件已清
    # 換名那一步失敗也一樣
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("rename failed")))
    with pytest.raises(OSError):
        st.write("src", "EURUSD", _rows(["2026-03-04 10:02"]))
    monkeypatch.undo()
    assert f.read_bytes() == before
    assert len(st.read("src", "EURUSD")) == 2
    # 上次崩潰留下的臨時文件，下次啟動清掉
    (f.parent / ".2026-03-04.parquet.tmp-999").write_bytes(b"junk")
    assert livestore.LiveStore(tmp_path).clean_tmp() == 1


def test_compaction_crash_between_steps_is_idempotent(tmp_path, monkeypatch):
    st = livestore.LiveStore(tmp_path)
    st.write("src", "EURUSD", _rows([f"2026-03-0{d} 10:00" for d in (2, 3, 4)]))
    st.write("src", "EURUSD", _rows(["2026-03-09 10:00"]))
    want = st.read("src", "EURUSD")
    real_unlink = Path.unlink
    calls = []

    def die_on_unlink(self, *a, **k):
        calls.append(self)
        raise OSError("崩潰：年文件已換好，分片還沒刪")
    monkeypatch.setattr(Path, "unlink", die_on_unlink)
    with pytest.raises(OSError):
        st.compact("src", "EURUSD", today="2026-03-09")
    monkeypatch.setattr(Path, "unlink", real_unlink)
    d = tmp_path / "src" / "EURUSD" / "m1"
    assert (d / "2026.parquet").exists() and (d / "day" / "2026-03-02.parquet").exists()
    pd.testing.assert_frame_equal(st.read("src", "EURUSD"), want)       # 重複的根被去重
    assert st.compact("src", "EURUSD", today="2026-03-09") == ["2026-03-02", "2026-03-03", "2026-03-04"]
    assert sorted(p.stem for p in (d / "day").glob("*.parquet")) == ["2026-03-09"]
    pd.testing.assert_frame_equal(st.read("src", "EURUSD"), want)


def test_normal_writes_do_not_touch_year_file(tmp_path):
    st = livestore.LiveStore(tmp_path)
    st.write("src", "EURUSD", _rows(["2026-03-02 10:00"]))
    st.compact("src", "EURUSD", today="2026-03-09")
    y = tmp_path / "src" / "EURUSD" / "m1" / "2026.parquet"
    m0 = y.stat().st_mtime_ns
    for i in range(5):
        st.write("src", "EURUSD", _rows([f"2026-03-09 10:0{i}"]))
    assert y.stat().st_mtime_ns == m0
    # 遲到的補發根落在已合併的日子：與年文件裡的實時根比較，不覆蓋
    st.write("src", "EURUSD", _rows(["2026-03-02 10:00"], backfill=True, price=9.9))
    assert st.read("src", "EURUSD", start="2026-03-01").set_index("time").loc[pd.Timestamp("2026-03-02 10:00", tz="UTC"), "bid_close"] == 1.1


def test_bounded_read_keeps_archived_days_after_late_backfill(tmp_path):
    st = livestore.LiveStore(tmp_path)
    st.write("src", "EURUSD", _rows(["2026-03-02 10:00", "2026-03-03 10:00", "2026-03-04 10:00"]))
    assert st.compact("src", "EURUSD", today="2026-03-09") == ["2026-03-02", "2026-03-03", "2026-03-04"]
    st.write("src", "EURUSD", _rows(["2026-03-02 10:01"], backfill=True))
    actual = st.read("src", "EURUSD", start="2026-03-02 10:00", end="2026-03-04 10:00")
    assert actual["time"].tolist() == list(pd.to_datetime(
        ["2026-03-02 10:00", "2026-03-02 10:01", "2026-03-03 10:00"], utc=True))


def test_source_id():
    assert livestore.source_id("ICMarkets-Demo04") == "icmarkets-demo04"
    assert livestore.source_id("Broker Ltd. (Live 3)") == "broker-ltd-live-3"
    assert livestore.source_id("../../etc") == "etc"
    assert livestore.source_id("") == "unknown"
    assert livestore.source_id("Broker-Demo01") == "broker-demo01"
    assert livestore.source_id("Broker-Demo01", "office-rf65f5l") != "broker-demo01"
    assert livestore.source_id("Broker-Demo01", "office-rf65f5l") != livestore.source_id("Broker-Demo01", "home-pc")
    assert livestore.source_id("A" * 48 + "-server1", "office-rf65f5l") != \
        livestore.source_id("A" * 48 + "-server2", "office-rf65f5l")


def test_same_server_instances_have_separate_live_stores(tmp_path):
    now = ts("2026-11-13T12:00:00Z")
    rec, _ = (lambda c: (Receiver(c, SYMS, tmp_path / "live", tmp_path / "state.json", now=lambda: now), None))(
        BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False))
    utc = now - 120
    for instance, price in ((None, 1.1), ("office-rf65f5l", 1.2)):
        packet = bars_pkt([bar(utc, price=price)], now)
        if instance:
            packet["source"]["instance"] = instance
        assert post(rec, "bars", packet)[0] == 200
    primary = livestore.source_id("Broker-Demo01")
    backup = livestore.source_id("Broker-Demo01", "office-rf65f5l")
    assert primary != backup
    a = livestore.LiveStore(tmp_path / "live").read(primary, "EURUSD")
    b = livestore.LiveStore(tmp_path / "live").read(backup, "EURUSD")
    assert a.iloc[0]["bid_close"] == pytest.approx(1.1)
    assert b.iloc[0]["bid_close"] == pytest.approx(1.2)
    assert rec.state["sources"][backup]["instance"] == "office-rf65f5l"
    with pytest.raises(ValueError):
        livestore.LiveStore(Path("/tmp")).sym_dir("../x", "EURUSD")


# ── 缺口 ─────────────────────────────────────────────────
def test_weekend_is_not_a_gap_but_session_minutes_are(mk):
    fri = ts("2026-03-06 21:50")                           # 紐約週五 16:50（冬令時 UTC−5）
    rec, clock = mk(ts("2026-03-08 22:10"))
    live = [bar(fri + 60 * i) for i in range(10)]          # 到週五 17:00 收市
    sun = ts("2026-03-08 21:00")                           # 美國已換夏令時：紐約週日 17:00 = UTC 21:00
    live2 = [bar(sun + 60 * i, off=10800) for i in range(10) if i not in (4, 5)]   # 開市後缺 2 分鐘
    clock.t = fri + 700
    post(rec, "bars", bars_pkt(live, fri + 700))
    clock.t = sun + 700
    st, out = post(rec, "bars", bars_pkt(live2[:4], sun + 700, off=10800))
    st, out = post(rec, "bars", bars_pkt(live2[4:], sun + 700, off=10800, rfrom=live2[4]["t"]))
    gaps = rec.state["sources"]["broker-demo01"]["symbols"]["EURUSD"]["gaps"]
    assert len(gaps) == 1, gaps                            # 週末一整段不算缺口
    g = next(iter(gaps.values()))
    assert g["minutes"] == 2 and g["status"] == "open" and g["start"].startswith("2026-03-08T21:04")
    # 告訴 EA 從缺口補（服務器時間）
    assert out["need"]["EURUSD"] == sun + 240 + 10800
    # EA 補發時宣稱覆蓋了這段、但歷史裡也沒有 ⟹ 標成 MT4 本身沒有，不再要
    clock.t += 30
    st, out = post(rec, "bars", bars_pkt([live2[4]], sun + 730, off=10800, rfrom=sun + 240 + 10800))
    g = next(iter(rec.state["sources"]["broker-demo01"]["symbols"]["EURUSD"]["gaps"].values()))
    assert g["status"] == "source_empty" and out["need"] == {}


def test_gold_daily_break_not_a_gap(mk):
    a = ts("2026-03-04 21:55")                             # 紐約 16:55；黃金 17:00–18:00 休市
    rec, clock = mk(a + 3 * 3600)
    rows = [bar(a + 60 * i, price=2000.0, digits=2) for i in range(5)] + \
           [bar(a + 3900 + 60 * i, price=2000.0, digits=2) for i in range(5)]
    post(rec, "bars", bars_pkt(rows, a + 3 * 3600, sym="XAUUSD.m", digits=2))
    assert rec.state["sources"]["broker-demo01"]["symbols"]["XAUUSD"]["gaps"] == {}


def test_hello_need_after_disconnect(mk):
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a + 3600)
    post(rec, "bars", bars_pkt([bar(a + 60 * i) for i in range(5)], a + 600))
    st, out = post(rec, "hello", hello_pkt(a + 3600))
    assert out["need"]["EURUSD"] == a + 300 + OFF          # 最後一根之後
    rec2, _ = mk(a + 3600)                                 # 重啟接收端：從狀態文件和磁盤接著來
    st, out = post(rec2, "hello", hello_pkt(a + 3600))
    assert out["need"]["EURUSD"] == a + 300 + OFF


def test_state_file_and_status_view(mk, tmp_path):
    from fx.bridge.status import load_view, render_text
    a = ts("2026-03-04 10:00")
    rec, clock = mk(a + 120)
    post(rec, "hello", hello_pkt(a + 120))
    post(rec, "bars", bars_pkt([bar(a)], a + 120))
    hb = {**env(a + 125 + OFF, a + 125), "connected": True, "queue": 0, "dropped": 0,
          "symbols": [{"sym": "EURUSD", "tick": a + 124 + OFF, "bid": 1.1, "spread": 9}]}
    assert post(rec, "heartbeat", hb)[0] == 200
    rec.write_state(force=True)
    v = load_view(tmp_path / "state.json", SYMS, now=a + 130)
    assert v["running"] and v["level"] == "ok" and v["sources"][0]["state"] == "online"
    assert v["sources"][0]["offset"]["label"] == "UTC+2"
    assert "EURUSD" in render_text(v)
    # 接收端還在跑（狀態文件新鮮），但 EA 30 秒沒聯繫 ⟹ 斷線
    rec.state["updated_at"] = pd.Timestamp(a + 165, unit="s", tz="UTC").isoformat()
    Path(tmp_path / "state.json").write_text(json.dumps(rec.state), encoding="utf-8")
    v = load_view(tmp_path / "state.json", SYMS, now=a + 170)
    assert v["sources"][0]["state"] == "offline" and v["level"] == "warn"
    assert any("心跳逾時" in x["text"] for x in v["attention"])
    rec.close()
    v = load_view(tmp_path / "state.json", SYMS, now=a + 171)
    assert not v["running"] and v["level"] == "off" and v["attention"] == []      # 接收端沒在跑不算異常
    assert v["sources"][0]["state"] == "stopped"
    assert load_view(tmp_path / "nope.json", SYMS)["level"] == "off"


def test_bridge_status_reports_market_closure_separately(tmp_path):
    from fx.bridge.status import load_view

    state_path = tmp_path / "status.json"
    # Friday 17:00 New York (22:00 UTC in March): both configured markets close.
    now = ts("2026-03-06 22:00")
    state = {"running": True, "updated_at": pd.Timestamp(now, unit="s", tz="UTC").isoformat(),
             "config": {"stale_after_s": 30},
             "sources": {"demo": {"last_seen": pd.Timestamp(now - 90, unit="s", tz="UTC").isoformat(),
                                    "connected": True,
                                    "symbols": {"EURUSD": {"last_bar": None}, "XAUUSD": {"last_bar": None}}}}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    view = load_view(state_path, SYMS, now=now)
    source = view["sources"][0]
    assert source["session_status"] == "closed"
    assert {x["session_status"] for x in source["symbols"]} == {"closed"}
    assert source["state"] == "offline" and view["level"] == "closed"
    assert any("心跳逾時" in a["text"] for a in view["attention"])
    assert not any(a["level"] == "warn" for a in view["attention"])

    # At the XAU daily break EURUSD is open, so the source is not considered closed.
    now = ts("2026-03-04 22:30")  # Wednesday 17:30 New York
    state["updated_at"] = pd.Timestamp(now, unit="s", tz="UTC").isoformat()
    state["sources"]["demo"]["last_seen"] = pd.Timestamp(now - 90, unit="s", tz="UTC").isoformat()
    state_path.write_text(json.dumps(state), encoding="utf-8")
    view = load_view(state_path, SYMS, now=now)
    source = view["sources"][0]
    by_symbol = {x["symbol"]: x["session_status"] for x in source["symbols"]}
    assert by_symbol == {"EURUSD": "open", "XAUUSD": "closed"}
    assert source["session_status"] == "open" and view["level"] == "warn"

    state["running"] = False
    state["updated_at"] = pd.Timestamp(ts("2026-03-06 22:00"), unit="s", tz="UTC").isoformat()
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert load_view(state_path, SYMS, now=ts("2026-03-06 22:00"))["level"] == "off"


def test_two_workstations_same_broker_and_instances_archive_separately(tmp_path):
    now = ts("2026-03-04 10:30")
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False)
    rec = Receiver(cfg, SYMS, tmp_path / "live", tmp_path / "state.json", now=lambda: now)
    utc = now - 120

    for ws, price in (("windows-office", 1.11), ("windows-mt4", 1.12)):
        pkt = bars_pkt([bar(utc, price=price)], now, server="FXCM-USDDemo02")
        st, out = rec.handle("/bridge/v1/bars", json.dumps(pkt).encode(), workstation=ws)
        assert st == 200 and out["added"] == 1

    # 同工作站額外終端帶 instance 時仍分開落盤
    pkt_inst = bars_pkt([bar(utc, price=1.13)], now, server="FXCM-USDDemo02")
    pkt_inst["source"]["instance"] = "term2"
    st, _ = rec.handle("/bridge/v1/bars", json.dumps(pkt_inst).encode(), workstation="windows-office")
    assert st == 200

    inst_sid = livestore.source_id("windows-office", "term2")
    assert set(rec.state["sources"]) == {"windows-office", "windows-mt4", inst_sid}
    assert (tmp_path / "live" / "windows-office" / "EURUSD").is_dir()
    assert (tmp_path / "live" / "windows-mt4" / "EURUSD").is_dir()
    assert rec.store.read("windows-office", "EURUSD").iloc[0]["bid_close"] == pytest.approx(1.11)
    assert rec.store.read("windows-mt4", "EURUSD").iloc[0]["bid_close"] == pytest.approx(1.12)
    assert rec.store.read(inst_sid, "EURUSD").iloc[0]["bid_close"] == pytest.approx(1.13)
    assert rec.state["sources"]["windows-office"]["server"] == "FXCM-USDDemo02"
    assert rec.state["sources"]["windows-office"]["workstation"] == "windows-office"
    assert rec.state["sources"]["windows-mt4"]["server"] == "FXCM-USDDemo02"
    assert rec.state["sources"]["windows-mt4"]["workstation"] == "windows-mt4"
    assert rec.state["sources"][inst_sid]["instance"] == "term2"
    assert rec.state["sources"][inst_sid]["workstation"] == "windows-office"

    # ProtocolError（例如未映射品種）拒收計入對應工作站來源
    bad_pkt = bars_pkt([bar(utc)], now, sym="GBPUSD", server="FXCM-USDDemo02")
    st, _ = rec.handle("/bridge/v1/bars", json.dumps(bad_pkt).encode(), workstation="windows-office")
    assert st == 422
    assert rec.state["sources"]["windows-office"]["rejects"]["count"] == 1
    assert rec.state["sources"]["windows-office"]["bars_reject_streak"] == 1
    assert rec.state["sources"]["windows-mt4"]["rejects"]["count"] == 0


def test_workstation_broker_switch_reanchors_offset_and_keeps_continuous_store(tmp_path):
    t0 = ts("2026-03-04 10:00")
    clock = Clock(t0 + 600)
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False)
    rec = Receiver(cfg, SYMS, tmp_path / "live", tmp_path / "state.json", now=clock)

    # 先登入 FXCM-USDReal03（UTC+2 = 7200），累積實時段與時差變化歷史
    st, out = rec.handle(
        "/bridge/v1/bars",
        json.dumps(bars_pkt([bar(t0 + 60 * i, off=7200, price=1.10) for i in range(5)],
                            int(clock()), off=7200, server="FXCM-USDReal03")).encode(),
        workstation="windows-office",
    )
    assert st == 200 and out["added"] == 5
    # 模擬先前記錄過一次時差變化，切換後應保留 changes 歷史
    rec.state["sources"]["windows-office"]["offset"]["changes"] = [
        {"at": "2026-03-01T00:00:00+00:00", "to": 7200, "label": "UTC+2"}
    ]
    assert rec.state["sources"]["windows-office"]["offset"]["current"] == 7200

    # 切換登入 OtherBroker-Live01（UTC+0 = 0）
    clock.t = t0 + 1800
    # 1) hello 觸發伺服器切換紀錄並重錨 offset，need 不沿用舊時差 7200
    hello_other = {
        "proto": 1, "ea": "1.0",
        "source": {"server": "OtherBroker-Live01", "company": "Other Broker"},
        "times": {"server": int(clock()), "gmt": int(clock()), "local": int(clock()) + 28800},
        "symbols": [{"sym": "EURUSD", "digits": 5, "point": 1e-05}],
        "backfill_days": 7,
    }
    st, out = rec.handle("/bridge/v1/hello", json.dumps(hello_other).encode(), workstation="windows-office")
    assert st == 200 and out["source"] == "windows-office"
    assert out["need"]["EURUSD"] == t0 + 300        # 用 UTC+0（不是 +7200）算 need！
    src = rec.state["sources"]["windows-office"]
    assert src["server"] == "OtherBroker-Live01"
    assert src["offset"]["segments"] == []
    assert src["offset"]["pending"] is None
    assert "current" not in src["offset"] and "current_label" not in src["offset"]
    assert len(src["offset"]["changes"]) == 1       # 原 changes 歷史保留
    assert len(src["server_switches"]) == 1
    assert src["server_switches"][0]["from_server"] == "FXCM-USDReal03"
    assert src["server_switches"][0]["to_server"] == "OtherBroker-Live01"
    assert src["server_switches"][0]["company"] == "Other Broker"

    # 2) 新券商補發根（bf=1）直接按新包頭錨點 UTC+0 解算，不誤用舊的 UTC+2
    bf_bars = [bar(t0 + 60 * i, off=0, live=False, price=1.20) for i in range(5, 8)]
    bf_pkt = {**env(int(clock()), int(clock()), server="OtherBroker-Live01"),
              "source": {"server": "OtherBroker-Live01", "company": "Other Broker"},
              "sym": "EURUSD", "digits": 5, "point": 1e-05, "spread_now": 9,
              "range": {"from": bf_bars[0]["t"], "to": bf_bars[-1]["t"]}, "bars": bf_bars}
    st, out = rec.handle("/bridge/v1/bars", json.dumps(bf_pkt).encode(), workstation="windows-office")
    assert st == 200 and out["added"] == 3 and out["uncertain"] == 0

    # 3) 新券商第一根實時根（bf=0, off=0）立即建立 UTC+0 時差分段（無需等 3 根確認）
    live_bar = bar(t0 + 600, off=0, live=True, price=1.21)
    live_pkt = {**env(int(clock()), int(clock()), server="OtherBroker-Live01"),
                "source": {"server": "OtherBroker-Live01", "company": "Other Broker"},
                "sym": "EURUSD", "digits": 5, "point": 1e-05, "spread_now": 9,
                "range": {"from": live_bar["t"], "to": live_bar["t"]}, "bars": [live_bar]}
    st, out = rec.handle("/bridge/v1/bars", json.dumps(live_pkt).encode(), workstation="windows-office")
    assert st == 200 and out["added"] == 1
    assert src["offset"]["current"] == 0 and src["offset"]["current_label"] == "UTC+0"
    assert [s["off"] for s in src["offset"]["segments"]] == [0]

    # 兩家券商的 K 線連續寫在同一個 live_dir/windows-office/EURUSD 下，且 UTC 時間與補發時差全部正確
    df = rec.store.read("windows-office", "EURUSD").sort_values("time").reset_index(drop=True)
    assert len(df) == 9
    assert list(df["offset_s"]) == [7200] * 5 + [0] * 4
    assert df.loc[5:7, "time"].tolist() == [pd.Timestamp(t0 + 60 * i, unit="s", tz="UTC") for i in range(5, 8)]

    # 4) 再切一次到無可靠錨點（週末 TimeCurrent 停住）的新券商時，補發根進 uncertain 而不是錯用 UTC+0
    clock.t = t0 + 2400
    wk_bf = [bar(t0 + 900, off=0, live=False)]
    wk_pkt = {
        "proto": 1, "ea": "1.0",
        "source": {"server": "ThirdBroker-Live", "company": "Third"},
        "times": {"server": int(clock()) - 450, "gmt": int(clock()), "local": int(clock())},
        "sym": "EURUSD", "digits": 5, "point": 1e-05, "spread_now": 9,
        "range": {"from": wk_bf[0]["t"], "to": wk_bf[0]["t"]}, "bars": wk_bf,
    }
    st, out = rec.handle("/bridge/v1/bars", json.dumps(wk_pkt).encode(), workstation="windows-office")
    assert st == 200 and out["uncertain"] == 1 and out["added"] == 0
    assert len(src["server_switches"]) == 2
    assert src["server_switches"][0]["from_server"] == "OtherBroker-Live01"
    assert src["server_switches"][0]["to_server"] == "ThirdBroker-Live"

