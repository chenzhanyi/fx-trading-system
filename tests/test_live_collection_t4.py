"""T4 專項測試：動態採集品種狀態庫、Receiver 熱載入、follow↔pull 能力協商、主 K 線擴充與 Web API 歷史聯動。"""
from __future__ import annotations

import http.client
import json
import os
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

from fx.backtest import costs
from fx.bridge import collection, protocol
from fx.bridge.livestore import LiveStore
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import config
from fx.data.history_catalog import FX_PAIRS
from fx.edge.follow import COLLECTION_CAP, follow, parse_in, wire
from fx.edge.outbox import Outbox
from fx.edge.pull import Puller, Session
from fx.edge.server import make_edge_server
from fx.master.adapters import MasterLiveStore, wrap
from fx.master.builder import MasterBuilder
from fx.master.policy import expand_policy_symbols, load_policy, policy_sha256
from fx.master.store import MasterStore
from fx.web.server import TOKEN_HEADER, make_server

SEGS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"], "holdout": ["2024-01-01", None]}
BASE_SYMS = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}
TOKEN = "edge-token-t4-0123456789"
OFF = 7200


class Clock:
    def __init__(self, t: float):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


def _env(t: int, server: str = "FXCM-USDDemo02") -> dict:
    return {
        "proto": 1,
        "ea": "1.0",
        "source": {"server": server, "company": "FXCM"},
        "times": {"server": t + OFF, "gmt": t, "local": t + 28800},
    }


def _hello(t: int, syms=(("EURUSD", 5), ("XAUUSD", 2)), server: str = "FXCM-USDDemo02") -> dict:
    return {
        **_env(t, server=server),
        "symbols": [{"sym": s, "digits": d, "point": 10.0 ** -d} for s, d in syms],
        "backfill_days": 7,
    }


def _hb(t: int, syms=(("EURUSD", 1.1, 8),), server: str = "FXCM-USDDemo02") -> dict:
    return {
        **_env(t, server=server),
        "connected": True,
        "queue": 0,
        "dropped": 0,
        "symbols": [{"sym": s, "tick": t + OFF, "bid": bid, "spread": sp} for s, bid, sp in syms],
    }


def _bars(t: int, *, sym: str, digits: int = 5, price: float = 1.25, n: int = 3,
          server: str = "FXCM-USDDemo02") -> dict:
    point = 10.0 ** -digits
    m0 = (t // 60) * 60 - 60 * n
    bs = []
    for i in range(n):
        p = round(price + i * point, digits)
        bs.append({
            "t": m0 + 60 * i + OFF,
            "o": p,
            "h": round(p + 2 * point, digits),
            "l": round(p - point, digits),
            "c": p,
            "v": 10,
            "bf": 0,
            "off": OFF,
            "sp": {"c": 10, "max": 12, "avg": 10.0, "n": 60},
        })
    return {
        **_env(t, server=server),
        "sym": sym,
        "digits": digits,
        "point": point,
        "spread_now": 10,
        "range": {"from": bs[0]["t"], "to": bs[-1]["t"]},
        "bars": bs,
    }


# ── 1. 11 品種目錄、校驗與跨平台規則 ───────────────────────────────────
def test_catalog_specs_validation_and_cross_platform_guard(tmp_path):
    expected_11 = ("EURUSD", "XAUUSD", *sorted(s for s in FX_PAIRS if s != "EURUSD"))
    assert collection.CATALOG_SYMBOLS == expected_11
    assert len(collection.CATALOG_SPECS) == 11

    # 跨平台鐵律：collection.py 與 follow.py 不可 import fcntl（且不載入 pandas）
    import ast
    for mod_path in (
        Path(collection.__file__),
        Path(__file__).resolve().parents[1] / "src" / "fx" / "edge" / "follow.py",
    ):
        tree = ast.parse(mod_path.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert "fcntl" not in imported, f"{mod_path} must not import fcntl"
        assert "pandas" not in imported, f"{mod_path} must not import pandas"

    # JPY 與非 JPY 規格 & backtest_usd_ready
    for sym in ("USDJPY", "EURJPY", "GBPJPY"):
        spec = collection.CATALOG_SPECS[sym]
        assert spec["digits"] == 3 and spec["pip_size"] == 0.01
        assert spec["source_digits_allow"] == [2, 3]
        assert spec["quote_currency"] == "JPY" and spec["backtest_usd_ready"] is False
    for sym in ("AUDUSD", "GBPUSD", "NZDUSD", "USDCAD", "USDCHF", "EURGBP"):
        spec = collection.CATALOG_SPECS[sym]
        assert spec["digits"] == 5 and spec["pip_size"] == 0.0001
        assert spec["source_digits_allow"] == [4, 5]
        assert spec["backtest_usd_ready"] is (sym.endswith("USD"))

    # 非美元計價品種不影響既有 costs.check_spec（仍拒絕）
    jpy_full = {**collection.CATALOG_SPECS["USDJPY"], "contract_size": 100000, "min_lot": 0.01, "lot_step": 0.01}
    with pytest.raises(NotImplementedError):
        costs.check_spec("USDJPY", jpy_full)
    costs.check_spec("EURUSD", config.symbol("EURUSD"))

    # 預設狀態：EURUSD / XAUUSD 啟用，其餘 9 個關閉
    snap0 = collection.snapshot(tmp_path)
    assert snap0["exists"] is False
    assert snap0["wanted_symbols"] == ["EURUSD", "XAUUSD"]
    assert snap0["by_symbol"]["EURUSD"]["enabled"] is True
    assert snap0["by_symbol"]["XAUUSD"]["enabled"] is True
    assert snap0["by_symbol"]["GBPUSD"]["enabled"] is False
    assert snap0["by_symbol"]["USDJPY"]["backtest_usd_ready"] is False

    # 禁止關掉最後 1 個啟用品種
    collection.set_symbol(tmp_path, "XAUUSD", enabled=False)
    with pytest.raises(ValueError, match="至少須保留一個啟用的實時採集品種"):
        collection.set_symbol(tmp_path, "EURUSD", enabled=False)

    # 禁止未知品種或非法字元 broker_symbol
    with pytest.raises(ValueError):
        collection.set_symbol(tmp_path, "BTCUSD", enabled=True)
    for bad_brk in ("", "GBP USD", "../GBPUSD", "A" * 33, "GBP$USD"):
        with pytest.raises(ValueError):
            collection.set_symbol(tmp_path, "GBPUSD", enabled=True, broker_symbol=bad_brk)

    # 禁止兩個已啟用品種 broker_symbol 衝突
    with pytest.raises(ValueError, match="衝突"):
        collection.set_symbol(tmp_path, "GBPUSD", enabled=True, broker_symbol="EURUSD")

    # stat 快取零磁碟讀取驗證
    path = collection.mac_collection_path(tmp_path)
    cache = collection.CollectionCache(path, base_symbol_map={"EURUSD": "EURUSD"}, base_symbols=BASE_SYMS)
    v1 = cache.get()
    assert cache.reads == 1
    assert cache.get() == v1 and cache.reads == 1      # 未改檔 ⟹ 0 磁碟讀取
    collection.set_symbol(tmp_path, "GBPUSD", enabled=True)
    v2 = cache.get()
    assert cache.reads == 2 and "GBPUSD" in v2[2] and v2[3] != v1[3]


# ── 2. Receiver 零重啟熱載入與 wanted_symbols / symbols_rev ─────────────
def test_receiver_hot_reload_without_restart(tmp_path):
    now = int(pd.Timestamp("2026-12-16 10:00", tz="UTC").timestamp())
    clock = Clock(now)
    data_dir = tmp_path / "data"
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD", "XAUUSD": "XAUUSD"}, history_check=False)
    rec = Receiver(cfg, BASE_SYMS, tmp_path / "live", tmp_path / "state.json",
                   hist_data_dir=data_dir, now=clock, workstation="windows-office")

    # 初始尚未有 live_collection.json：只收 EURUSD / XAUUSD，拒收 GBPUSD
    st, hb0 = rec.handle("/bridge/v1/heartbeat", json.dumps(_hb(now)).encode())
    assert st == 200
    assert hb0["wanted_symbols"] == ["EURUSD", "XAUUSD"]
    rev0 = hb0["symbols_rev"]
    assert isinstance(rev0, str) and len(rev0) == 12

    st, rej = rec.handle("/bridge/v1/bars", json.dumps(_bars(now, sym="GBPUSD", digits=5, price=1.27)).encode())
    assert st == 422 and not rej["ok"]

    # 不重啟 Receiver，直接寫入 live_collection.json 開啟 GBPUSD（帶自訂 broker_symbol="GBPUSD.m"）
    collection.set_symbol(data_dir, "GBPUSD", enabled=True, broker_symbol="GBPUSD.m")

    # 下一次 heartbeat 與 hello 立即帶出 GBPUSD.m 與新 symbols_rev
    st, hb1 = rec.handle("/bridge/v1/heartbeat", json.dumps(_hb(now + 10)).encode())
    assert st == 200
    assert hb1["wanted_symbols"] == ["EURUSD", "XAUUSD", "GBPUSD.m"]
    assert hb1["symbols_rev"] != rev0

    st, hel1 = rec.handle(
        "/bridge/v1/hello",
        json.dumps(_hello(now + 15, syms=(("EURUSD", 5), ("GBPUSD.m", 5)))).encode(),
    )
    assert st == 200
    assert hel1["wanted_symbols"] == ["EURUSD", "XAUUSD", "GBPUSD.m"]
    assert hel1["symbols_rev"] == hb1["symbols_rev"]
    assert "GBPUSD.m" in hel1["need"] and "GBPUSD.m" not in hel1["reject"]

    # /bridge/v1/bars 立即收受 GBPUSD.m 並以系統品種 GBPUSD 落盤
    st, out = rec.handle("/bridge/v1/bars", json.dumps(_bars(now + 60, sym="GBPUSD.m", digits=5, price=1.27)).encode())
    assert st == 200 and out["added"] == 3, out
    stored = rec.store.read("windows-office", "GBPUSD")
    assert len(stored) == 3

    # 關閉 GBPUSD：立刻拒收並更新 wanted_symbols / symbols_rev
    collection.set_symbol(data_dir, "GBPUSD", enabled=False)
    st, hb2 = rec.handle("/bridge/v1/heartbeat", json.dumps(_hb(now + 70)).encode())
    assert st == 200
    assert hb2["wanted_symbols"] == ["EURUSD", "XAUUSD"]
    assert hb2["symbols_rev"] == rev0
    st, rej2 = rec.handle("/bridge/v1/bars", json.dumps(_bars(now + 120, sym="GBPUSD.m", digits=5, price=1.27)).encode())
    assert st == 422 and not rej2["ok"]


# ── 3. follow ↔ Puller 能力協商與向後相容 ──────────────────────────────
def test_follow_pull_capability_negotiation_and_legacy_compat(tmp_path):
    now = int(pd.Timestamp("2026-12-16 10:00", tz="UTC").timestamp())
    ws_root = tmp_path / "ws"
    ws_outbox = ws_root / "outbox"
    ws_state = ws_root / "state" / "bridge_status.json"
    ws_col = ws_state.parent / "live_collection.json"
    mac_data = tmp_path / "mac_data"
    mac_col = collection.mac_collection_path(mac_data)

    # 先在 Mac 側開啟 GBPUSD
    collection.set_symbol(mac_data, "GBPUSD", enabled=True)

    ob = Outbox(ws_outbox, writer=True, now=Clock(now))
    ob.append("heartbeat", "/bridge/v1/heartbeat", json.dumps(_hb(now)).encode(), float(now))

    # 起一台工作站 EdgeServer（Receiver 讀 <ws>/state/live_collection.json）
    edge_cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD", "XAUUSD": "XAUUSD"}, token=TOKEN, history_check=False)
    edge = make_edge_server(edge_cfg, BASE_SYMS, ws_root / "live", ws_state, ob, port=0,
                            now=Clock(now), workstation="windows-office")

    # Case A：新版 follow 宣告 caps=["collection_v1"] → Puller 自動把 live_collection.json 同步到工作站
    def new_transport(from_seq: int) -> Session:
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        fin, fout = os.fdopen(in_r, "rb"), os.fdopen(out_w, "wb")
        rd = Outbox(ws_outbox)
        th = threading.Thread(
            target=lambda: (
                follow(rd, from_seq, fin, fout, heartbeat_s=0.05, poll_s=0.02, collection_path=ws_col),
                fout.close(),
                fin.close(),
            ),
            daemon=True,
        )
        th.start()
        return Session(os.fdopen(out_r, "rb"), os.fdopen(in_w, "wb"), lambda: th.join(5))

    fwd_calls = []

    def fake_fwd(path, body, at):
        fwd_calls.append((path, body, at))
        return 200, b'{"ok":true}'

    p = Puller("windows-office", tmp_path / "mac_edge", fake_fwd, collection_path=mac_col)
    stop = threading.Event()
    # 跑一個短會話：握手即推送 collection，收到 hb 後再結束
    sess = new_transport(1)
    timer = threading.Timer(0.2, stop.set)
    timer.start()
    try:
        p.run_session(sess, silence_s=2.0, stop=stop)
    finally:
        timer.cancel()
        p.close()

    assert ws_col.is_file()
    ws_payload = json.loads(ws_col.read_text(encoding="utf-8"))
    assert ws_payload["symbols"]["GBPUSD"]["enabled"] is True

    # 工作站 EdgeServer 立刻熱載入：下一次心跳回傳含 GBPUSD 的 wanted_symbols，並收受 GBPUSD bars！
    st, hb_reply = edge.receiver.handle("/bridge/v1/heartbeat", json.dumps(_hb(now + 10)).encode())
    assert st == 200 and "GBPUSD" in hb_reply["wanted_symbols"]
    st, bar_reply = edge.receiver.handle(
        "/bridge/v1/bars",
        json.dumps(_bars(now + 60, sym="GBPUSD", digits=5, price=1.27)).encode(),
    )
    assert st == 200 and bar_reply["added"] == 3
    edge.receiver.close()
    edge.server_close()

    # Case B：模擬舊版工作站 follow（hello 無 caps，且 stdin 嚴格使用只認 ack 的 parse_in）
    legacy_outbox = tmp_path / "legacy_ws" / "outbox"
    ob2 = Outbox(legacy_outbox, writer=True, now=Clock(now))
    ob2.append("heartbeat", "/bridge/v1/heartbeat", json.dumps(_hb(now)).encode(), float(now))
    ob2.append("heartbeat", "/bridge/v1/heartbeat", json.dumps(_hb(now + 10)).encode(), float(now + 10))
    legacy_received = []
    legacy_errors = []

    def legacy_follow(from_seq: int, fin, fout):
        rd = Outbox(legacy_outbox)
        # 舊版 hello：沒有 caps 欄位！
        fout.write(wire({"type": "hello", "v": 1, "from": from_seq, "last_seq": rd.tail_seq(),
                         "acked_seq": 0, "max_line": 1_200_512}))
        fout.flush()
        for r in rd.read(from_seq, 10):
            fout.write(wire({"type": "rec", "v": 1, "rec": r}))
            fout.flush()
            line = fin.readline()
            legacy_received.append(line)
            try:
                seq = parse_in(line)     # 若收到 collection 訊息必定報 ValueError！
                rd.ack(seq)
            except ValueError as exc:
                legacy_errors.append(str(exc))
                fout.write(wire({"type": "error", "v": 1, "error": str(exc)}))
                fout.flush()
                return
        fout.write(wire({"type": "hb", "v": 1, "at": "2026-12-16T10:00:20+00:00", "last_seq": 2, "acked_seq": 2}))
        fout.flush()
        line = fin.readline()
        if line:
            legacy_received.append(line)
            try:
                rd.ack(parse_in(line))
            except ValueError as exc:
                legacy_errors.append(str(exc))

    def legacy_transport(from_seq: int) -> Session:
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        fin, fout = os.fdopen(in_r, "rb"), os.fdopen(out_w, "wb")
        th = threading.Thread(target=lambda: (legacy_follow(from_seq, fin, fout), fout.close(), fin.close()),
                              daemon=True)
        th.start()
        return Session(os.fdopen(out_r, "rb"), os.fdopen(in_w, "wb"), lambda: th.join(5))

    p_legacy = Puller("windows-legacy", tmp_path / "mac_edge_legacy", fake_fwd, collection_path=mac_col)
    try:
        rc = p_legacy.run_forever(legacy_transport, sleep=lambda _: None, silence_s=1.0, max_sessions=1)
        assert rc == 0
        assert p_legacy.cursor["seq"] == 2
        assert legacy_errors == []
        assert all(json.loads(line)["type"] == "ack" for line in legacy_received)
    finally:
        p_legacy.close()
        ob.close()
        ob2.close()

    # Case C：惡意 collection 載荷（含非目錄品種）被 follow 拒絕且不寫檔
    bad_col = tmp_path / "bad_ws" / "live_collection.json"
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    fin, fout = os.fdopen(in_r, "rb"), os.fdopen(out_w, "wb")
    res = {}
    th = threading.Thread(
        target=lambda: res.setdefault(
            "rc",
            follow(Outbox(ws_outbox), 1, fin, fout, heartbeat_s=0.05, poll_s=0.02, collection_path=bad_col),
        ),
        daemon=True,
    )
    th.start()
    w, r = os.fdopen(in_w, "wb"), os.fdopen(out_r, "rb")
    hello_msg = json.loads(r.readline())
    assert hello_msg["caps"] == [COLLECTION_CAP]
    w.write(wire({"type": "collection", "v": 1, "payload": {"schema": collection.SCHEMA,
                                                            "symbols": {"EVIL": {"enabled": True}}}}))
    w.flush()
    err_msg = None
    for _ in range(10):
        m = json.loads(r.readline())
        if m["type"] == "error":
            err_msg = m
            break
    th.join(5)
    w.close()
    r.close()
    assert err_msg is not None and res["rc"] == 2 and not bad_col.exists()


# ── 4. 主 K 線動態擴充與指紋保護 ───────────────────────────────────────
def test_master_policy_dynamic_expand_and_builder_usdjpy(tmp_path):
    base_pol = load_policy()
    base_sha = policy_sha256(base_pol)

    # 預設只有 EURUSD/XAUUSD 時原樣回傳，指紋完全不變
    same = expand_policy_symbols(base_pol, ["EURUSD", "XAUUSD"])
    assert same is base_pol
    assert policy_sha256(same) == base_sha

    # 啟用 USDJPY 後自動補齊 JPY 規格與 serve[USDJPY] = True
    expanded = expand_policy_symbols(base_pol, ["EURUSD", "XAUUSD", "USDJPY"])
    assert "USDJPY" in expanded["symbols"]
    assert expanded["ask_estimate"]["fixed_spread_pips"]["USDJPY"] == 2.0
    assert expanded["cross_check"]["max_dev_pips"]["USDJPY"] == 8.0
    assert expanded["cross_check"]["max_spread_pips"]["USDJPY"] == 40.0
    assert expanded["source_digits"]["windows-office"]["USDJPY"] == [2, 3]
    assert expanded["serve"]["USDJPY"] is True

    # MasterBuilder 可正常為 USDJPY 建造主 K 線
    t0 = pd.Timestamp("2026-12-16 10:00", tz="UTC")
    pol = {**expanded, "start_utc": t0.isoformat()}
    live = LiveStore(tmp_path / "live")
    rows = []
    for i in range(4):
        bar_t = t0 + pd.Timedelta(minutes=i)
        recv_t = bar_t + pd.Timedelta(seconds=61)
        p = round(153.100 + i * 0.005, 3)
        rows.append({
            "time": bar_t,
            "bid_open": p, "bid_high": round(p + 0.010, 3), "bid_low": round(p - 0.005, 3), "bid_close": p,
            "ask_open": round(p + 0.015, 3), "ask_high": round(p + 0.025, 3),
            "ask_low": round(p + 0.010, 3), "ask_close": round(p + 0.015, 3),
            "ticks": 20, "spread_close": 15.0, "spread_max": 18.0, "spread_avg": 15.0, "spread_n": 30,
            "backfill": False, "ask_rule": "live_avg", "ask_spread_pts": 15.0,
            "ask_reference_n": 0, "ask_reference_sessions": 0,
            "point": 0.001, "digits": 3, "recv_time": recv_t, "offset_s": 7200,
            "offset_from": "bar", "time_server": int(bar_t.timestamp()) + 7200,
        })
    live.write("windows-office", "USDJPY", pd.DataFrame(rows))
    mstore = MasterStore(tmp_path / "master")
    builder = MasterBuilder(live, mstore, collection.merged_symbols(BASE_SYMS), pol,
                            clock=lambda: t0 + pd.Timedelta(minutes=10))
    st = builder.advance("USDJPY")
    assert st["published_last_pass"] >= 4
    built = mstore.read("USDJPY", kinds=("bar",))
    assert len(built) == 4 and (built["source"] == "windows-office").all()

    # adapters.wrap：有 data_dir/live_collection.json 時自動擴充；顯式自訂 policy_path 時保持純淨不偷讀
    data_dir = tmp_path / "data_wrap"
    collection.set_symbol(data_dir, "USDJPY", enabled=True)
    wrapped, _ = wrap(live, None, live, BASE_SYMS,
                      settings={"master": {"dir": str(tmp_path / "master2")}}, data_dir=data_dir)
    assert isinstance(wrapped, MasterLiveStore)
    assert "USDJPY" in wrapped.policy["symbols"]
    assert "USDJPY" in wrapped.builder.symbols


# ── 5. Web API (/api/live/collection) 與 HistoryUpdates 自動聯動 ───────
def test_web_api_collection_and_history_autolink(tmp_path, monkeypatch):
    now = int(pd.Timestamp("2026-12-16 12:00", tz="UTC").timestamp())
    monkeypatch.setattr("fx.bridge.status.time", type("Clock", (), {"time": staticmethod(lambda: now)}))
    monkeypatch.setattr("fx.web.console._now", lambda: pd.Timestamp(now, unit="s", tz="UTC").to_pydatetime())

    data_dir = tmp_path / "data"
    state_path = tmp_path / "bridge" / "status.json"
    live_dir = tmp_path / "live"
    (tmp_path / "strategies").mkdir()
    srv = make_server(
        0,
        runs_dir=tmp_path / "runs",
        data_dir=data_dir,
        segments=SEGS,
        symbols=BASE_SYMS,
        registry={},
        strategies_dir=tmp_path / "strategies",
        gen=None,
        token="csrf-tok-t4",
        console_opts={
            "roadmap_path": config.ROOT / "config" / "roadmap.yaml",
            "holdout_log": tmp_path / "h",
            "validation_log": tmp_path / "v",
            "cache_dir": tmp_path / "cache",
            "settings": {"bridge": {"symbol_map": {"EURUSD": "EURUSD", "XAUUSD": "XAUUSD"}}},
            "git_root": tmp_path,
            "bridge_state": state_path,
            "live_dir": live_dir,
        },
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    def req(method: str, path: str, body: dict | None = None, token: str | None = None):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=15)
        headers = {"Host": f"127.0.0.1:{srv.server_address[1]}"}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers[TOKEN_HEADER] = token
        c.request(method, path, body=raw, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data)

    try:
        # GET /api/live/collection 初始 11 品種
        st, col0 = req("GET", "/api/live/collection")
        assert st == 200
        assert len(col0["symbols"]) == 11
        assert col0["wanted_symbols"] == ["EURUSD", "XAUUSD"]
        assert col0["by_symbol"]["AUDUSD"]["enabled"] is False

        # POST 缺 CSRF token → 403
        st, _ = req("POST", "/api/live/collection", {"symbol": "AUDUSD", "enabled": True})
        assert st == 403

        # POST 帶正確 CSRF token 啟用 AUDUSD → live_collection.json 與 history_updates/selection.json 同步開啟
        st, res = req("POST", "/api/live/collection", {"symbol": "AUDUSD", "enabled": True}, token="csrf-tok-t4")
        assert st == 200, res
        assert res["symbol"] == "AUDUSD" and res["enabled"] is True and res["history_linked"] is True
        assert "AUDUSD" in res["wanted_symbols"]
        assert res["by_symbol"]["AUDUSD"]["history_enabled"] is True

        col_disk = json.loads((data_dir / "history_updates" / "live_collection.json").read_text(encoding="utf-8"))
        sel_disk = json.loads((data_dir / "history_updates" / "selection.json").read_text(encoding="utf-8"))
        assert col_disk["symbols"]["AUDUSD"]["enabled"] is True
        assert sel_disk["AUDUSD"]["enabled"] is True

        # 寫入 AUDUSD 實時 K 線後，/api/live 與 /api/live/bars 立即可查詢 AUDUSD
        rec = Receiver(
            BridgeConfig(symbol_map={"EURUSD": "EURUSD", "XAUUSD": "XAUUSD"}, history_check=False),
            BASE_SYMS,
            live_dir,
            state_path,
            hist_data_dir=data_dir,
            now=Clock(now),
            workstation="windows-office",
        )
        st_b, out_b = rec.handle("/bridge/v1/bars", json.dumps(_bars(now, sym="AUDUSD", digits=5, price=0.65)).encode())
        assert st_b == 200, out_b
        rec.write_state(force=True)

        st, live_v = req("GET", "/api/live")
        assert st == 200
        assert live_v["pip"]["AUDUSD"] == 0.0001
        assert "AUDUSD" in live_v["collection"]["wanted_symbols"]

        st, bars_v = req("GET", "/api/live/bars?source=windows-office&symbol=AUDUSD&minutes=120")
        assert st == 200 and len(bars_v["bars"]) == 3 and bars_v["digits"] == 5

        # 關閉實時採集 AUDUSD，預設保留歷史更新不動
        st, off1 = req("POST", "/api/live/collection", {"symbol": "AUDUSD", "enabled": False}, token="csrf-tok-t4")
        assert st == 200 and off1["enabled"] is False and off1["history_linked"] is False
        sel_after = json.loads((data_dir / "history_updates" / "selection.json").read_text(encoding="utf-8"))
        assert sel_after["AUDUSD"]["enabled"] is True

        # 顯式帶 disable_history=True 才同步關歷史
        st, off2 = req(
            "POST",
            "/api/live/collection",
            {"symbol": "AUDUSD", "enabled": False, "disable_history": True},
            token="csrf-tok-t4",
        )
        assert st == 200 and off2["history_linked"] is True
        sel_after2 = json.loads((data_dir / "history_updates" / "selection.json").read_text(encoding="utf-8"))
        assert sel_after2["AUDUSD"]["enabled"] is False

        # 從歷史頁提升品種，接收端也應立即取得訂閱；暫報只供查看。
        from fx.data import store
        from fx.operations.history_updates import publish, selection
        srv.console.settings["bridge"]["source_workstations"] = {"fxcm-usddemo02": "windows-office"}
        path = "/api/data/tracking"
        token = "csrf-tok-t4"
        subscribed = {"symbol": "AUDUSD", "enabled": True}
        assert req("POST", path, subscribed)[0] == 403
        assert req("POST", path, subscribed, token)[0] == 200
        assert "AUDUSD" in rec.handle("/bridge/v1/heartbeat", json.dumps(_hb(now)).encode())[1]["wanted_symbols"]
        recent = "/api/data/recent?symbol=AUDUSD"
        assert req("GET", recent)[0] == 403
        assert req("GET", recent + "&end=1600000000", token=token)[0] == 400
        assert req("GET", "/api/data/recent?symbol=BAD", token=token)[0] == 400
        st, first = req("GET", recent, token=token)
        assert st == 200 and len(first["bars"]) == 3 and all(b["provisional"] for b in first["bars"]), first
        assert store.read_m1(data_dir, "AUDUSD").empty
        specs = srv.console.history_symbols
        version = selection(data_dir, specs)["AUDUSD"]["version"]
        quote = rec.store.read("windows-office", "AUDUSD").iloc[[-1]].copy()
        quote["volume"], quote["source"] = 5.0, "oanda"
        assert publish(data_dir, "AUDUSD", specs["AUDUSD"], version, quote) == 1
        st, second = req("GET", recent, token=token)
        assert st == 200 and [b["provisional"] for b in second["bars"]] == [True, True, False]
        assert second["bars"][-1]["source"] == "oanda"
        assert store.read_m1(data_dir, "AUDUSD").source.tolist() == ["oanda"]
        assert req("POST", path, {**subscribed, "enabled": False}, token)[0] == 200
        assert req("GET", "/api/live/collection")[1]["by_symbol"]["AUDUSD"]["enabled"] is True
    finally:
        srv.shutdown()
        srv.jobs.shutdown()
        srv.server_close()
