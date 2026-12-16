"""P5 的傳輸故障只注入到假工作站。"""
from pathlib import Path
from types import SimpleNamespace
import json
import subprocess

import pytest

from test_edge_drill import SimOps, World, acc_mod as p5
import deploy_edge


class Transport(p5.RemoteOps):
    def __init__(self):
        super().__init__(SimpleNamespace(powershell_worker_root="'mock'"))
        self.clock = 0.0

    def monotonic(self):
        return self.clock

    def now(self):
        return self.clock + 1700000000

    def sleep(self, seconds):
        self.clock += seconds


def test_status_transport_uses_one_deadline_and_does_not_retry_business_failures(monkeypatch):
    ops = Transport()
    calls, out = [], []

    def status(host, script, *, timeout, retry):
        calls.append((ops.clock, timeout, retry))
        if len(calls) == 1:
            raise RuntimeError("遠端指令 逾時（已嘗試 1 次）")
        return subprocess.CompletedProcess([], 255 if ops.clock < 180 else 0, '{"packages":{}}', '')

    monkeypatch.setattr(deploy_edge, "remote_ps", status)
    acc = p5.Acceptance(ops, None, out=out.append, outage_timeout=210)
    assert acc.poll() == {"packages": {}}
    assert len(calls) > 5 and 180 <= ops.clock < 210
    assert all(not retry and 0 < timeout <= 210 - t for t, timeout, retry in calls)
    assert len(out) == 2 and "UTC" in out[0] and "恢復" in out[-1]
    monkeypatch.setattr(deploy_edge, "remote_ps", lambda *a, **kw: subprocess.CompletedProcess([], 2, '', ''))
    with pytest.raises(p5.Fail, match="返回碼 2"):
        acc.poll()
    assert len(out) == 2


def test_intermittent_reads_share_the_polling_budget(monkeypatch):
    ops = Transport()
    calls = []
    def status(**kwargs):
        calls.append(ops.clock)
        if len(calls) % 2:
            raise subprocess.TimeoutExpired([], 1)
        return {"packages": {}}
    monkeypatch.setattr(ops, "status", status)
    acc = p5.Acceptance(ops, None, outage_timeout=5)
    with pytest.raises(p5.Disconnected):
        acc.wait("不滿足", lambda: False, timeout=90, every=1)
    assert ops.clock == 7  # 兩次正常輪詢的間隔合計兩秒，斷線總計五秒。


@pytest.mark.parametrize("held", [True, False])
def test_restart_action_rechecks_flag_before_retrying(monkeypatch, held):
    ops = Transport()
    calls = []
    def control(host, script, *, timeout, retry):
        assert not retry
        if "drill-status" in script:
            calls.append("read")
            return subprocess.CompletedProcess([], 0, json.dumps({"packages": {}, "held": not held}), "")
        calls.append("write")
        return subprocess.CompletedProcess([], 255 if len(calls) == 1 else 0, "", "")
    monkeypatch.setattr(deploy_edge, "remote_ps", control)
    p5.Acceptance(ops, None)._set_hold(held)
    assert calls == ["write", "read", "write"]


@pytest.fixture
def simulation(tmp_path):
    w = World(tmp_path)
    try:
        w.base_v1()
        yield w
    finally:
        w.close()


@pytest.mark.parametrize("delivered", [True, False])
def test_lost_ready_reply_keeps_package_version_and_only_resigns_undelivered_controls(
        simulation, monkeypatch, delivered):
    w = simulation
    acc = p5.Acceptance(SimOps(w), w.desk)
    acc.poll()
    original = w.remote.put_empty
    attempts = {"pkg": [], "ctl": []}

    def interrupt(rel):
        name = Path(rel).stem
        group = attempts[name[:3]]
        group.append(name)
        if len(group) == 1:
            if delivered:
                original(rel)
            raise ConnectionResetError("ack lost")
        original(rel)

    monkeypatch.setattr(w.remote, "put_empty", interrupt)
    result = acc._package([p5.drill_entry(p) for p in p5.PIPES], p5.NOTE)
    acc.wait("演練可用", lambda: acc.strat(p5.A).get("mode") == "live" and acc.sendable(), timeout=300)
    assert result["version"] == 2 and w.desk.signed_versions() == [1, 2]
    assert attempts["pkg"] == ["pkg-2"] * (1 if delivered else 2)
    assert w.desk.expected_active() == 2
    res = acc.issue(p5.A, [])
    assert len(attempts["ctl"]) == (1 if delivered else 2)
    if not delivered:
        first, second = attempts["ctl"]
        assert first != second
        earlier = json.loads((w.desk.dir / f"{first}.json").read_bytes())["issued_at"]
        assert p5.pk.parse_utc(earlier) < p5.pk.parse_utc(res["issued_at"])
    assert w.pm.state["drill"][p5.A]["file"] == res["name"]
    assert len([r for r in w.desk.pushes() if r["kind"] == "drill_book"]) == 1
    assert acc.cleanup()
    assert w.pm.state["active_version"] == 3


def test_ambiguous_ready_rename_is_not_retried_without_positive_withdrawal():
    ops = Transport()
    ops.remote = SimpleNamespace(withdrawn=lambda: False)
    acc = p5.Acceptance(ops, None, outage_timeout=9)
    window = acc.window()
    writes = []
    def attempt():
        writes.append(ops.clock)
        raise ConnectionError()
    with pytest.raises(p5.Disconnected):
        window.write(attempt, lambda: {"inbox_ready": []}, lambda pkg: acc._not_delivered(window, pkg, "pkg-2"))
    assert writes == [0] and ops.clock == 9


def test_separate_cleanup_reconstructs_missing_push_receipt(simulation, monkeypatch):
    w = simulation
    put = w.remote.put_empty
    def interrupted(path):
        put(path)
        raise ConnectionError("after publish")
    with monkeypatch.context() as env:
        env.setattr(w.remote, "put_empty", interrupted)
        with pytest.raises(ConnectionError):
            w.desk.drill_package([p5.drill_entry(p) for p in p5.PIPES], note=p5.NOTE)
    assert w.desk.expected_active() == 1
    w.run(40)
    assert p5.Acceptance(SimOps(w), w.desk).cleanup()
    assert w.pm.state["active_version"] == 3
    assert w.desk.manifest(3)["prev_version"] == 2
    assert [r["version"] for r in w.desk.pushes() if r.get("kind") == "package"].count(2) == 1


def test_timed_remote_only_publishes_by_one_use_marker(monkeypatch):
    ops = Transport()
    ops.host.remote_root = "worker"
    remote = p5.TimedRemote(ops, "worker")
    calls = []
    def ps(script, timeout=None):
        calls.append(script)
        if "Rename-Item" in script:
            raise TimeoutError("lost")
        return "yes"
    monkeypatch.setattr(remote, "_ps", ps)
    with pytest.raises(TimeoutError):
        remote.put_empty(".edge/packages/inbox/pkg-2.ready")
    assert remote.publishing.endswith(".ready") is False
    assert remote.publishing.split(".")[-1] in calls[0] and "Rename-Item" in calls[1]
    assert remote.withdrawn() and "Move(" in calls[2]
    assert remote.publishing is None
