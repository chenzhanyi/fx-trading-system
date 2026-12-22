"""控制台的實時數據接口：/api/live、/api/live/bars、頂欄狀態、總覽卡片與提醒；與回測 K 線接口分開。"""
from __future__ import annotations

import http.client
import json
import threading
import time

import pandas as pd
import pytest

from fx.bridge.httpd import RECEIVED_AT_MAX_AHEAD_S
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import config
from fx.web.server import make_server

SEGS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"], "holdout": ["2024-01-01", None]}
SYMS = {"EURUSD": config.symbol("EURUSD")}
OFF = 7200


def _pkt(now, bars):
    return {"proto": 1, "ea": "1.0", "source": {"server": "Broker-Demo01", "company": "Broker Ltd"},
            "times": {"server": now + OFF, "gmt": now, "local": now}, "sym": "EURUSD", "digits": 5, "point": 1e-5,
            "spread_now": 9, "range": {"from": bars[0]["t"], "to": bars[-1]["t"]}, "bars": bars}


def _bar(utc, i):
    p = round(1.1 + i * 1e-5, 5)
    return {"t": utc + OFF, "o": p, "h": p, "l": p, "c": p, "v": 3, "bf": 0, "off": OFF,
            "sp": {"c": 8, "max": 10, "avg": 8.5, "n": 60}}


@pytest.fixture
def site(tmp_path):
    state, live = tmp_path / "bridge" / "status.json", tmp_path / "live"
    srv = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SEGS, symbols=SYMS,
                      registry={}, strategies_dir=tmp_path / "strategies", gen=None, token="tok",
                      console_opts={"roadmap_path": config.ROOT / "config" / "roadmap.yaml", "holdout_log": tmp_path / "h",
                                    "validation_log": tmp_path / "v", "cache_dir": tmp_path / "cache", "settings": {},
                                    "git_root": tmp_path, "bridge_state": state, "live_dir": live})
    (tmp_path / "strategies").mkdir()
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield {"srv": srv, "state": state, "live": live}
    srv.shutdown()
    srv.jobs.shutdown()
    srv.server_close()


def get(srv, path):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    c.request("GET", path, headers={"Host": f"127.0.0.1:{srv.server_address[1]}"})
    r = c.getresponse()
    b = r.read()
    c.close()
    return r.status, json.loads(b)


def test_not_running(site):
    st, v = get(site["srv"], "/api/live")
    assert st == 200 and not v["running"] and v["level"] == "off" and v["start_cmd"] == "python -m fx bridge"
    assert any("python -m fx bridge" == c["cmd"] for c in v["commands"])
    st, s = get(site["srv"], "/api/status")
    assert s["bridge"]["level"] == "off"
    st, o = get(site["srv"], "/api/overview")
    assert not o["live"]["running"]
    assert not [a for a in o["attention"] if a["href"] == "#/live"]      # 接收端未啟動不算異常


def test_running_with_data(site, monkeypatch):
    now = int(pd.Timestamp("2026-11-13 12:00", tz="UTC").timestamp())
    monkeypatch.setattr("fx.bridge.status.time", type("Clock", (), {"time": staticmethod(lambda: now)}))
    monkeypatch.setattr("fx.web.console._now", lambda: pd.Timestamp(now, unit="s", tz="UTC").to_pydatetime())
    rec = Receiver(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False), SYMS,
                   site["live"], site["state"], now=lambda: now)
    st, out = rec.handle("/bridge/v1/bars", json.dumps(_pkt(now, [_bar(now - 600 + 60 * i, i) for i in range(9)])).encode())
    assert st == 200, out
    rec.write_state(force=True)
    st, v = get(site["srv"], "/api/live")
    assert v["running"] and v["sources"][0]["id"] == "broker-demo01" and v["sources"][0]["state"] == "online"
    assert v["config"]["received_at_max_ahead_s"] == RECEIVED_AT_MAX_AHEAD_S
    sym = v["sources"][0]["symbols"][0]
    assert sym["symbol"] == "EURUSD" and sym["today"]["spread_close_median"] == 8
    st, s = get(site["srv"], "/api/status")
    assert s["bridge"]["level"] == "ok"
    st, b = get(site["srv"], "/api/live/bars?source=broker-demo01&symbol=EURUSD&minutes=120")
    assert st == 200 and len(b["bars"]) == 9 and b["price"] == "bid" and b["bars"][0]["spread"] == 8
    # 斷線：狀態文件新鮮、EA 很久沒聯繫 ⟹ 提醒
    js = json.loads(site["state"].read_text(encoding="utf-8"))
    js["sources"]["broker-demo01"]["last_seen"] = pd.Timestamp(now - 3600, unit="s", tz="UTC").isoformat()
    site["state"].write_text(json.dumps(js), encoding="utf-8")
    st, o = get(site["srv"], "/api/overview")
    assert o["live"]["level"] == "warn"
    assert any(a["href"] == "#/live" and "心跳逾時" in a["text"] for a in o["attention"])


@pytest.mark.parametrize("q", ["source=..%2F..&symbol=EURUSD", "source=broker-demo01&symbol=../x", "source=A&symbol=EURUSD",
                               "source=broker-demo01&symbol=EURUSD&minutes=abc", "symbol=EURUSD"])
def test_live_bars_rejects_bad_params(site, q):
    st, out = get(site["srv"], "/api/live/bars?" + q)
    assert st == 400 and out["error"]


def test_live_bars_unknown_source_404(site):
    assert get(site["srv"], "/api/live/bars?source=nobody&symbol=EURUSD")[0] == 404


def test_empty_live_bars_preserve_zero_digits(site, monkeypatch):
    (site["live"] / "office").mkdir(parents=True)
    monkeypatch.setitem(site["srv"].console.app.symbols, "EURUSD", {"digits": 0})
    status, data = get(site["srv"], "/api/live/bars?source=office&symbol=EURUSD")
    assert status == 200 and not data["bars"] and data["digits"] == 0


def test_live_bars_http_remains_valid_when_backfill_ask_is_missing(site, monkeypatch):
    now = int(pd.Timestamp("2026-11-13 12:00", tz="UTC").timestamp())
    monkeypatch.setattr("fx.web.console._now", lambda: pd.Timestamp(now, unit="s", tz="UTC").to_pydatetime())
    rec = Receiver(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False), SYMS,
                   site["live"], site["state"], now=lambda: now)
    packet = _pkt(now, [{"t": now - 600 + OFF, "o": 1.1, "h": 1.1002, "l": 1.0999,
                        "c": 1.1001, "v": 3, "bf": 1}])
    st, result = rec.handle("/bridge/v1/bars", json.dumps(packet).encode())
    assert st == 200, result
    stored = rec.store.read("broker-demo01", "EURUSD").iloc[0]
    assert stored["ask_rule"] == "missing_prior_session_spread"
    assert pd.isna(stored["ask_close"]) and stored["bid_close"] == 1.1001

    st, body = get(site["srv"], "/api/live/bars?source=broker-demo01&symbol=EURUSD&minutes=120")
    assert st == 200 and body["price"] == "bid"
    assert body["bars"] == [{"time": now - 600, "open": 1.1, "high": 1.1002,
                              "low": 1.0999, "close": 1.1001, "spread": None, "backfill": True}]


def test_backtest_bars_api_never_reads_live_dir(site):
    """回測的 K 線接口只讀 data/m1 與 data/derived：實時數據有、歷史沒有的時段，它一根也不給。"""
    now = int(time.time()) // 60 * 60
    rec = Receiver(BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, history_check=False), SYMS, site["live"], site["state"])
    rec.handle("/bridge/v1/bars", json.dumps(_pkt(now, [_bar(now - 300 + 60 * i, i) for i in range(3)])).encode())
    st, out = get(site["srv"], f"/api/bars?symbol=EURUSD&tf=M1&from={now - 3600}&to={now}")
    assert not out.get("bars")
    import inspect
    from fx.web import bars as bars_mod
    assert "live" not in inspect.getsource(bars_mod)
