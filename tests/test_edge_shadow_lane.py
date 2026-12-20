"""E2 工作站影子進程：真 Journal 小管道跑幾輪帳本前進、disabled 後停、壞管道退避不擋好管道；
單實例鎖、父進程看守、停止檔；看管器退避重啟；執行器 enabled=false 不起子進程、enabled=true 端到端進寄件匣。"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

from fx.backtest import CostModel, Sizing
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.edge import shadow_lane
from fx.edge import shadow_protocol as sp
from fx.edge.filelock import FileLock
from fx.edge.outbox import Outbox, decode_body
from fx.edge.publisher import PUBLISHED, status_sha256
from fx.edge.runner import run
from fx.edge.settings import EdgeConfig, EdgeConfigError
from fx.edge.shadow_lane import ParentWatch, ShadowLane, Supervisor
from fx.shadow.compose import build_feed
from fx.shadow.journal import Journal
from fx.shadow.runner import Pipeline, register

from test_bt_fills import m1
from test_shadow import frozen_strategy

SPEC = config.symbol("EURUSD")
START = pd.Timestamp("2024-07-10T10:02:00Z")
TOKEN = "edge-token-0123456789abcd"


class Clock:
    def __init__(self, t):
        self.t = pd.Timestamp(t)

    def __call__(self):
        return self.t


def stream(n=12):
    data = m1(n=n, start="2024-07-10T10:00:00")
    return data.rename(columns={"volume": "ticks"}).assign(backfill=False,
                                                           recv_time=data["time"] + pd.Timedelta(minutes=1))


def seed(root: Path, strategy: Path, name: str, *, ready=True) -> Journal:
    j = register(root, name, strategy, "sim", symbols={"EURUSD": SPEC}, cost=CostModel(),
                 sizing=Sizing("fixed", lots=0.1), initial_balance=10000, warmup_days=1, now=START, simulated=True)
    if ready:
        (j.directory / ".ready").write_text("")
    return j


def feed_for(live_dir: Path, tmp_path: Path):
    return build_feed({}, live_dir, tmp_path / "state.json", routes={}, policy_path=tmp_path / "no-policy.yaml")


def bars_count(j: Journal) -> int:
    with sp.connect_ro(j.path) as db:
        return sp.counts(db)["bars"]


def test_lane_advances_ledgers_and_stops_on_disabled(tmp_path):
    strategy = frozen_strategy(tmp_path)
    root = tmp_path / "edge" / "shadow"
    live = LiveStore(tmp_path / "live")
    good = seed(root, strategy, "good")
    seed(root, strategy, "not-ready", ready=False)
    data = stream()
    live.write("sim", "EURUSD", data.iloc[:6])
    clock = Clock("2024-07-10T10:06:00Z")
    status_file = tmp_path / "edge" / "state" / "shadow_status.json"
    lane = ShadowLane(root, feed_for(tmp_path / "live", tmp_path), status_file=status_file, clock=clock,
                      log=lambda m: None)
    lane.step()
    first = bars_count(good)
    assert first > 0
    s = json.loads(status_file.read_text())
    assert set(s["pipelines"]) == {"good"}
    g = s["pipelines"]["good"]
    assert g["state"] == "running" and g["error"] is None and g["ticks"] == 1
    assert g["last_bar_time"] == "2024-07-10T10:05:00+00:00" and g["as_of"]
    assert g["trades"] == len(good.read_snapshot(limit=-1)["trades"])
    assert g["last_tick_at"] and g["last_ok_at"]

    live.write("sim", "EURUSD", data.iloc[6:10])
    clock.t = pd.Timestamp("2024-07-10T10:10:00Z")
    lane.step()
    second = bars_count(good)
    assert second > first
    assert lane.status()["pipelines"]["good"]["ticks"] == 2
    # 與 Mac 端在同一份帳本上重建一次核對（重放 ⟹ 持倉、成交一致）
    Pipeline(good, LiveStore(tmp_path / "live")).close()

    (good.directory / "disabled").write_text("")
    live.write("sim", "EURUSD", data.iloc[10:12])
    clock.t = pd.Timestamp("2024-07-10T10:12:00Z")
    lane.step()
    assert bars_count(good) == second and "good" not in lane.workers
    assert lane.status()["pipelines"]["good"]["state"] == "disabled"

    (good.directory / "disabled").unlink()             # 重新啟用：下一輪重建並接著跑
    lane.step()
    assert bars_count(good) > second
    lane.close()


def test_broken_pipeline_backs_off_without_blocking_others(tmp_path):
    strategy = frozen_strategy(tmp_path)
    root = tmp_path / "shadow"
    live = LiveStore(tmp_path / "live")
    live.write("sim", "EURUSD", stream(8))
    good, bad = seed(root, strategy, "good"), seed(root, strategy, "bad")
    p = Pipeline(bad, live)
    p.tick(now="2024-07-10T10:06:00Z")
    p.close()
    _, status = bad.info()
    tampered = json.loads(json.dumps(status))
    tampered["execution"]["balance"] = tampered["execution"].get("balance", 0) + 1
    bad.set_status(tampered)                              # 帳本狀態與重放不符 ⟹ 建構時核對失敗

    mono = [1000.0]
    logs = []
    lane = ShadowLane(root, feed_for(tmp_path / "live", tmp_path), clock=Clock("2024-07-10T10:08:00Z"),
                      mono=lambda: mono[0], log=logs.append)
    lane.step()
    st = lane.status()["pipelines"]
    assert st["good"]["state"] == "running" and bars_count(good) > 0
    assert st["bad"]["state"] == "error" and "重放" in st["bad"]["error"] and st["bad"]["retry_in_s"] == 5
    assert bad.info()[1]["state"] == "error" and "重放" in bad.info()[1]["error"]   # 照 Mac：錯誤寫進帳本狀態
    assert any("bad" in m for m in logs)
    calls = []
    real = lane.pipeline_factory
    lane.pipeline_factory = lambda j, *a, **k: calls.append(j.directory.name) or real(j, *a, **k)
    mono[0] += 2
    lane.step()                                           # 退避中：不重建
    assert calls == []
    mono[0] += 4
    lane.step()                                           # 到期重試，仍失敗 ⟹ 退避加倍
    assert calls == ["bad"] and lane.status()["pipelines"]["bad"]["retry_in_s"] == 10
    assert lane.status()["pipelines"]["bad"]["fails"] == 2
    lane.close()


def test_main_single_instance_stop_file_and_status(tmp_path, monkeypatch):
    ecfg = EdgeConfig(root=tmp_path / "edge", shadow_poll_seconds=0.05)
    held = FileLock(ecfg.shadow_lock_file).acquire()
    try:
        assert shadow_lane.main(ecfg, {}, once=True) == shadow_lane.EXIT_LOCKED
    finally:
        held.release()
    assert shadow_lane.main(ecfg, {}, once=True) == 0
    assert json.loads(ecfg.shadow_status_file.read_text())["pipelines"] == {}
    stop = threading.Event()
    rc = {}
    t = threading.Thread(target=lambda: rc.setdefault("rc", shadow_lane.main(ecfg, {}, stop=stop)), daemon=True)
    t.start()
    deadline = time.time() + 20
    while not ecfg.shadow_lock_file.with_name("shadow.lock.pid").exists() and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.2)
    ecfg.shadow_stop_file.write_text("stop")
    t.join(20)
    assert rc.get("rc") == 0 and not ecfg.shadow_stop_file.exists()


def test_main_exits_when_parent_gone(tmp_path):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    ecfg = EdgeConfig(root=tmp_path / "edge", shadow_poll_seconds=0.05)
    rc = {}
    t = threading.Thread(target=lambda: rc.setdefault("rc", shadow_lane.main(ecfg, {}, parent_pid=dead.pid)),
                         daemon=True)
    t.start()
    t.join(30)
    assert rc.get("rc") == 0


def test_parent_watch_posix():
    assert ParentWatch(None).alive() is True
    assert ParentWatch(os.getppid()).alive() is True
    assert ParentWatch(os.getpid()).alive() is True


def test_settings_shadow_section(tmp_path):
    c = EdgeConfig.from_settings({"edge": {}}, tmp_path)
    assert (c.shadow_enabled, c.shadow_poll_seconds, c.shadow_publish_every_s) == (False, 5.0, 3.0)
    c = EdgeConfig.from_settings({"edge": {"shadow": {"enabled": True, "poll_seconds": 2, "publish_every_s": 1}}},
                                 tmp_path)
    assert (c.shadow_enabled, c.shadow_poll_seconds, c.shadow_publish_every_s) == (True, 2.0, 1.0)
    assert c.shadow_dir == c.root / "shadow" and c.master_dir == c.root / "master"
    for bad in ({"enabled": "yes"}, {"poll_seconds": 0}, {"publish_every_s": True}, "on"):
        with pytest.raises(EdgeConfigError):
            EdgeConfig.from_settings({"edge": {"shadow": bad}}, tmp_path)


class FakeProc:
    n = 0

    def __init__(self, argv, **kw):
        FakeProc.n += 1
        self.pid, self.argv, self.kw, self.rc = 4000 + FakeProc.n, argv, kw, None
        self.terminated = self.killed = False

    def poll(self):
        return self.rc

    def wait(self, timeout=None):
        if self.rc is None:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.rc

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed, self.rc = True, -9


def test_supervisor_backoff_restart_and_stop(tmp_path):
    mono = [0.0]
    procs = []
    sup = Supervisor(["x"], stop_file=tmp_path / "run" / "shadow-stop", mono=lambda: mono[0],
                     popen=lambda argv, **kw: procs.append(FakeProc(argv, **kw)) or procs[-1])
    sup.poll()
    assert len(procs) == 1 and sup.summary()["running"] and procs[0].kw["stdin"] == subprocess.DEVNULL
    procs[0].rc = 1
    mono[0] = 1
    sup.poll()                                           # 死了 ⟹ 5 秒後重啟
    assert sup.summary()["last_exit"] == 1 and sup.summary()["next_start_in_s"] == 5
    mono[0] = 3
    sup.poll()
    assert len(procs) == 1
    mono[0] = 6
    sup.poll()
    assert len(procs) == 2
    procs[1].rc = 1
    mono[0] = 7
    sup.poll()
    assert sup.summary()["next_start_in_s"] == 10        # 連續失敗 ⟹ 倍增
    delays = []
    for _ in range(4):                                   # 10 → 20 → 40 → 60（封頂）→ 60
        mono[0] = sup.next_start
        sup.poll()                                       # 到期重啟
        procs[-1].rc = 1
        mono[0] += 1
        sup.poll()                                       # 只跑了 1 秒就死
        delays.append(sup.next_start - mono[0])
    assert delays == [20, 40, 60, 60]
    mono[0] = sup.next_start
    sup.poll()
    mono[0] += 61                                        # 跑超過 60 秒算穩定過 ⟹ 從 5 秒重新算
    procs[-1].rc = 1
    sup.poll()
    assert sup.next_start - mono[0] == 5
    mono[0] += 5
    sup.poll()
    live = procs[-1]
    sup.stop(timeout=0.01)                               # 不理 SIGTERM ⟹ 10 秒（這裡縮短）後 kill
    assert live.terminated and live.killed and (tmp_path / "run" / "shadow-stop").exists()
    assert sup.summary()["running"] is False and sup.summary()["restarts"] == len(procs) - 1


# ── 執行器整合 ─────────────────────────────────────────
ST = {"bridge": {"symbol_map": {"EURUSD": "EURUSD"}}}
SYMS = {"EURUSD": SPEC}


def _start_runner(ecfg, tmp_path, stop):
    ready, rc = {}, {}
    t = threading.Thread(target=lambda: rc.setdefault("rc", run(
        ecfg, ST, symbols=SYMS, project_root=tmp_path, stop=stop,
        on_ready=lambda e, s: ready.setdefault("up", True))), daemon=True)
    t.start()
    deadline = time.time() + 10
    while "up" not in ready and "rc" not in rc and time.time() < deadline:
        time.sleep(0.02)
    return t, ready, rc


def test_runner_disabled_starts_no_child_and_status_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)

    def no_spawn(*a, **k):
        raise AssertionError("shadow disabled 時不該起子進程")
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.05, periodic_every_s=0.1)
    assert ecfg.shadow_enabled is False
    stop = threading.Event()
    t, ready, rc = _start_runner(ecfg, tmp_path, stop)
    try:
        assert ready.get("up")
        deadline = time.time() + 10
        while not ecfg.status_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(1.3)                                  # 跨過一次控制檢查（CONTROL_CHECK_S=1）
        d = json.loads(ecfg.status_file.read_text())
        assert "shadow" not in d
    finally:
        stop.set()
        t.join(10)
    assert rc.get("rc") == 0
    assert not ecfg.shadow_dir.exists() and not ecfg.shadow_status_file.exists()


def test_runner_enabled_end_to_end_child_ledger_publisher_outbox(tmp_path, monkeypatch):
    """真子進程：執行器起 `python -m fx.edge shadow` → 影子進程推進 seed 的管道 → 發佈器寫寄件匣；停執行器 ⟹ 子進程退出。"""
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    ecfg = EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.1, periodic_every_s=0.2,
                      shadow_enabled=True, shadow_poll_seconds=0.3, shadow_publish_every_s=0.2)
    strategy = frozen_strategy(tmp_path)
    j = seed(ecfg.shadow_dir, strategy, "pipe-e2e", ready=False)
    LiveStore(ecfg.live_dir).write("sim", "EURUSD", stream(8))
    with sp.connect_ro(j.path) as db:
        ident, counts, text = sp.identity(db), sp.counts(db), sp.status_text(db)
    (j.directory / PUBLISHED).write_text(json.dumps({"v": 1, "base": counts, **ident,
                                                     "status_sha256": status_sha256(text), "status_at": None}))
    (j.directory / ".ready").write_text("")
    stop = threading.Event()
    t, ready, rc = _start_runner(ecfg, tmp_path, stop)
    child_pid = None
    try:
        assert ready.get("up")
        deadline = time.time() + 90
        got = []
        commits = 0
        while time.time() < deadline:
            try:
                d = json.loads(ecfg.status_file.read_text())
                child_pid = (d.get("shadow") or {}).get("process", {}).get("pid") or child_pid
                publisher = (d.get("shadow") or {}).get("publisher") or {}
                commits = publisher.get("pipelines", {}).get("pipe-e2e", {}).get("commits", 0)
            except (OSError, ValueError):
                pass
            ob = Outbox(ecfg.outbox_dir, writer=False)
            got = [r for r in ob.read(1, 50) if r["kind"] == sp.KIND_COMMIT]
            # 寄件匣先落盤，執行器再於下一次狀態刷新公布提交數。兩份證據都要等到。
            if got and commits >= 1:
                break
            time.sleep(0.2)
        assert got, (ecfg.shadow_status_file.read_text() if ecfg.shadow_status_file.exists() else "no lane status")
        body = sp.parse_body(sp.KIND_COMMIT, decode_body(got[0]))
        assert got[0]["path"] == "pipe-e2e" and body["final"] and len(body["bars"]) > 0
        assert json.loads((j.directory / PUBLISHED).read_text())["base"]["bars"] == len(body["bars"])
        d = json.loads(ecfg.status_file.read_text())
        assert d["shadow"]["process"]["running"] and d["shadow"]["publisher"]["pipelines"]["pipe-e2e"]["commits"] >= 1
        assert d["shadow"]["lane"]["pipelines"]["pipe-e2e"]["state"] == "running"
    finally:
        stop.set()
        t.join(30)
    assert rc.get("rc") == 0
    if child_pid:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            try:
                os.waitpid(child_pid, os.WNOHANG)
            except ChildProcessError:
                break
            time.sleep(0.1)
        else:
            pytest.fail("執行器停了，影子子進程還在")
