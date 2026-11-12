"""模擬 EA 端到端：真的 HTTP（127.0.0.1 臨時端口）+ 按 EA 工作方式運行的模擬器。

接收端的時鐘跟著模擬器的虛擬時鐘走（加速重放），所以不依賴測試運行的日期，也不會有「未來的根」。
"""
import threading

import pandas as pd
import pytest

from conftest import random_walk_m1
from fx.bridge import httpd, sim
from fx.bridge.receiver import BridgeConfig
from fx.data import config

SYMS = {"EURUSD": config.symbol("EURUSD")}
TOKEN = "e2e-token-0123456789"
START = pd.Timestamp("2026-03-03 06:00", tz="UTC")       # 週二；美國夏令時（03-08）之前
HOURS = 3


def ts(x):
    return int(pd.Timestamp(x).timestamp())


@pytest.fixture
def env(tmp_path):
    holder = {"ea": None}

    def clock():
        ea = holder["ea"]
        return (ea.v if ea else ts(START)) + 5

    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD"}, token=TOKEN, port=0, history_check=False, backfill_days=1)
    srv = httpd.make(cfg, SYMS, tmp_path / "live", tmp_path / "state.json", now=clock)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    df = random_walk_m1(start="2026-03-01", days=4, seed=3, gap_frac=0.0)
    data = sim.prepare(df, 0, 5)
    yield {"srv": srv, "holder": holder, "data": data, "url": f"http://127.0.0.1:{srv.server_address[1]}"}
    srv.shutdown()
    srv.server_close()


def run(env, faults=None, offset_switch=None, token=TOKEN):
    ea = sim.SimEA(sim.Transport(env["url"], token), [sim.SimSymbol("EURUSD", "EURUSD", 5, env["data"])],
                   backfill_days=1, faults=faults or sim.Faults(), offset_switch=offset_switch, heartbeat_s=30)
    env["holder"]["ea"] = ea
    stats = ea.run(ts(START), ts(START) + HOURS * 3600, speed=0)
    env["srv"].receiver.periodic()
    return ea, stats


def stored(env):
    return env["srv"].receiver.store.read("sim-broker-demo", "EURUSD")


def expected(env, end_offset_s=0):
    d = env["data"]
    lo = START - pd.Timedelta(days=1)
    hi = START + pd.Timedelta(hours=HOURS) + pd.Timedelta(seconds=end_offset_s)
    return d[(d["time"] >= lo) & (d["time"] + pd.Timedelta(minutes=1) <= hi)]


def check_complete(env):
    got = stored(env)
    want = expected(env)
    assert not got["time"].duplicated().any()
    assert set(want["time"]) <= set(got["time"]), len(set(want["time"]) - set(got["time"]))
    m = got.set_index("time").loc[want["time"]]
    assert (m["bid_close"].to_numpy() == want["bid_close"].to_numpy()).all()       # 價格原樣、時間對得上
    return got


def test_normal(env):
    ea, st = run(env)
    got = check_complete(env)
    assert st["failed"] == 0 and st["rejected"] == 0
    live = got[~got["backfill"]]
    assert len(live) >= HOURS * 60 - 2                     # 重放期間收盤的都是實時根
    assert (live["time"] >= START).all() and (got[got["backfill"]]["time"] < START + pd.Timedelta(minutes=1)).all()
    assert (live["spread_n"] == 60).all() and (live["offset_s"] == 7200).all()
    s = env["srv"].receiver.state["sources"]["sim-broker-demo"]
    assert s["offset"]["current_label"] == "UTC+2"
    assert s["symbols"]["EURUSD"]["today"]["gap_open"] == 0


def test_disconnect_then_backfill(env):
    a = ts(START) + 3600
    ea, st = run(env, sim.Faults(disconnect=[(a, a + 25 * 60)]))
    got = check_complete(env)
    assert st["failed"] > 0 and st["hello"] >= 2
    window = got[(got["time"] >= pd.Timestamp(a, unit="s", tz="UTC")) & (got["time"] < pd.Timestamp(a + 1500, unit="s", tz="UTC"))]
    assert len(window) >= 24 and (~window["backfill"]).all()      # 斷線期間的根靠隊列補上，仍是實時根（帶點差）


def test_disconnect_longer_than_queue_falls_back_to_backfill(env):
    a = ts(START) + 3600
    ea = sim.SimEA(sim.Transport(env["url"], TOKEN), [sim.SimSymbol("EURUSD", "EURUSD", 5, env["data"])],
                   backfill_days=1, queue_max=10, heartbeat_s=30, faults=sim.Faults(disconnect=[(a, a + 30 * 60)]))
    env["holder"]["ea"] = ea
    ea.run(ts(START), ts(START) + HOURS * 3600, speed=0)
    got = check_complete(env)
    w = got[(got["time"] >= pd.Timestamp(a, unit="s", tz="UTC")) & (got["time"] < pd.Timestamp(a + 1800, unit="s", tz="UTC"))]
    assert w["backfill"].sum() >= 15 and ea.dropped >= 15      # 隊列溢出的根按補發根補上
    assert w[w["backfill"]]["spread_close"].isna().all()


def test_shuffle_dup_and_bad_packets(env):
    ea, st = run(env, sim.Faults(shuffle=0.2, dup=0.2, bad=0.1, seed=7))
    got = check_complete(env)
    assert st["shuffled"] > 3 and st["dup"] > 3 and st["bad"] > 3
    rec = env["srv"].receiver
    assert rec.state["rejects"]["count"] >= st["bad"]
    c = rec.state["sources"]["sim-broker-demo"]["symbols"]["EURUSD"]["counts"]
    assert c["replaced"] > 0                                     # 重複的包被去重（同類後到的覆蓋）
    assert not got["time"].duplicated().any()


def test_wrong_token_never_writes(env):
    ea, st = run(env, token="wrong-token-xxxxxxxxxx")
    assert stored(env).empty and st["failed"] > 0 and st["bars_packets"] == 0


def test_offset_switch_while_connected(env):
    sw = ts(START) + 90 * 60
    ea, st = run(env, offset_switch=(sw, 10800))
    got = check_complete(env)                                     # UTC 時間全部對得上
    segs = env["srv"].receiver.state["sources"]["sim-broker-demo"]["offset"]["segments"]
    assert [s["off"] for s in segs] == [7200, 10800]


def test_offset_switch_during_disconnect_marks_uncertain(env):
    a = ts(START) + 80 * 60
    ea = sim.SimEA(sim.Transport(env["url"], TOKEN), [sim.SimSymbol("EURUSD", "EURUSD", 5, env["data"])],
                   backfill_days=1, queue_max=5, heartbeat_s=30, offset_switch=(a + 600, 10800),
                   faults=sim.Faults(disconnect=[(a, a + 40 * 60)]))
    env["holder"]["ea"] = ea
    ea.run(ts(START), ts(START) + HOURS * 3600, speed=0)
    rec = env["srv"].receiver
    c = rec.state["sources"]["sim-broker-demo"]["symbols"]["EURUSD"]["counts"]
    assert c["uncertain"] > 0
    got = stored(env)
    # 寫進正式數據的根，時間一律正確（與原始數據同一時刻價格相同）
    d = env["data"].set_index("time")
    assert (got.set_index("time")["bid_close"] == d.loc[got["time"], "bid_close"].to_numpy()).all()


def test_sim_refuses_2024_history(tmp_path, monkeypatch):
    from fx.data import store
    with pytest.raises(ValueError):
        sim.load_history(tmp_path, "EURUSD", pd.Timestamp("2023-12-30", tz="UTC"), pd.Timestamp("2024-01-02", tz="UTC"))
    seen = []
    monkeypatch.setattr(store, "read_m1", lambda d, s, years=None: seen.append(list(years)) or pd.DataFrame())
    sim.load_history(tmp_path, "EURUSD", pd.Timestamp("2023-12-25", tz="UTC"), pd.Timestamp("2024-01-01", tz="UTC"))
    assert seen == [[2023]]
    # 自動選的週數：映射回去的歷史一定早於 2024 年
    now = pd.Timestamp("2026-11-11 12:00", tz="UTC")
    w = sim.week_shift(now, 3)
    assert now - pd.Timedelta(weeks=w) < sim.HIST_LIMIT
    assert (now - pd.Timedelta(weeks=w)).day_of_week == now.day_of_week
