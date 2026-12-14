"""E2 接進 Mac 主循環、拉取端只計數、控制台告警。"""
import json
import os
import signal

import pytest

from fx.edge import shadow_protocol as sp
from fx.edge.outbox import Outbox
from fx.edge.pull import Puller
from fx.operations import manager_snapshot as ms
from fx.shadow import cli, edge_apply as ea

from shadow_edge_fixtures import World, dump


class FakePipeline:
    instances = []

    def __init__(self, journal, *_a, **kw):
        self.name = journal.directory.name
        self.host = kw.get("host")
        self.targets = kw.get("targets")
        self.ticks = 0
        self.closed = False
        FakePipeline.instances.append(self)

    def tick(self):
        self.ticks += 1

    def close(self):
        self.closed = True


@pytest.fixture
def fake_pipelines(monkeypatch):
    FakePipeline.instances = []
    monkeypatch.setattr(cli, "Pipeline", FakePipeline)
    return FakePipeline.instances


def _two_journals(tmp_path):
    from fx.shadow.journal import Journal
    root = tmp_path / "shadow"
    for name in ("p1", "p2"):
        Journal(root / name).create({"id": name, "symbol": "EURUSD", "source": "sim"}, b"{}")
    return root


def _run_once(root, **kw):
    return cli._run(root, object(), once=True, poll_seconds=1, closures={}, delay_s=0, **kw)


def test_edge_pipeline_is_not_ticked_others_are(tmp_path, fake_pipelines):
    root = _two_journals(tmp_path)
    ea.update_registry(root, lambda reg: {"p1": {"host": "ws1", "phase": "edge", "since": "2026-12-14T00:00:00Z"}})
    assert _run_once(root) == 0
    assert [(p.name, p.ticks) for p in fake_pipelines] == [("p2", 1)]


def test_parallel_pipeline_keeps_ticking(tmp_path, fake_pipelines):
    root = _two_journals(tmp_path)
    ea.update_registry(root, lambda reg: {"p1": {"host": "ws1", "phase": "parallel",
                                                 "since": "2026-12-14T00:00:00Z"}})
    assert _run_once(root) == 0
    assert sorted((p.name, p.ticks) for p in fake_pipelines) == [("p1", 1), ("p2", 1)]


def test_no_registry_behaves_as_before_and_applier_not_called(tmp_path, fake_pipelines):
    root = _two_journals(tmp_path)

    class Applier:
        def run_once(self, registry):
            pytest.fail("沒有登記時不該跑併帳")

    assert _run_once(root, edge_apply=Applier()) == 0
    assert sorted((p.name, p.ticks) for p in fake_pipelines) == [("p1", 1), ("p2", 1)]


def test_malformed_registry_ticks_nothing(tmp_path, fake_pipelines):
    root = _two_journals(tmp_path)
    (root / ea.REGISTRY).write_text('{"p1": {"host": "ws1"}}', encoding="utf-8")
    assert _run_once(root) == 1
    assert fake_pipelines == []


def test_applier_failure_does_not_affect_main_loop(tmp_path, fake_pipelines, capsys):
    root = _two_journals(tmp_path)
    ea.update_registry(root, lambda reg: {"p1": {"host": "ws1", "phase": "edge", "since": "2026-12-14T00:00:00Z"}})
    calls = []

    class Applier:
        def run_once(self, registry):
            calls.append(dict(registry))
            raise RuntimeError("鏡像壞了")

    assert _run_once(root, edge_apply=Applier()) == 0
    assert calls and [(p.name, p.ticks) for p in fake_pipelines] == [("p2", 1)]
    assert "工作站影子併帳失敗" in capsys.readouterr().err


def test_switch_to_edge_closes_existing_worker(tmp_path, fake_pipelines):
    root = _two_journals(tmp_path)
    ea.update_registry(root, lambda reg: {"other": {"host": "ws1", "phase": "parallel",
                                                    "since": "2026-12-14T00:00:00Z"}})
    rounds = []

    class Applier:
        def run_once(self, registry):
            rounds.append(1)
            if len(rounds) == 1:
                ea.update_registry(root, lambda reg: {**reg, "p1": {"host": "ws1", "phase": "edge",
                                                                     "since": "2026-12-14T00:00:00Z"}})
            else:
                os.kill(os.getpid(), signal.SIGTERM)

    assert cli._run(root, object(), once=False, poll_seconds=0.01, closures={}, delay_s=0,
                    edge_apply=Applier()) is None
    p1 = [p for p in fake_pipelines if p.name == "p1"]
    assert len(p1) == 1 and p1[0].ticks == 1 and p1[0].closed
    assert [p.ticks for p in fake_pipelines if p.name == "p2"] == [2]


def test_tick_lock_held_by_seed_skips_pipeline_this_round(tmp_path, fake_pipelines):
    root = _two_journals(tmp_path)
    with ea.tick_lock(root, "p1") as held:
        assert held
        assert _run_once(root) == 0
    assert [(p.name, p.ticks) for p in fake_pipelines] == [("p2", 1)]


def test_real_run_applies_edge_records(tmp_path):
    """端到端（臨時目錄）：edge 管道 Mac 不推進，主循環的併帳把工作站的行併進 Mac 帳本。"""
    world = World(tmp_path)
    world.register("edge")
    world.advance_ws("2024-07-10T10:10:00Z")
    world.emit(world.bodies(max_bars=2))
    applier = world.applier()
    assert cli._run(world.root, world.live, once=True, poll_seconds=1, closures={}, delay_s=0,
                    edge_apply=applier) == 0
    assert dump(world.journal.path) == dump(world.ws.path)


# ── 拉取端 ───────────────────────────────────────────────
class FakeForward:
    def __init__(self):
        self.calls = []

    def __call__(self, path, body, at):
        self.calls.append(path)
        return 200, b"{}"


def test_pull_counts_shadow_records_without_forwarding_or_events(tmp_path):
    ob = Outbox(tmp_path / "ws" / "outbox", writer=True)
    base = {k: 0 for k in sp.COUNT_KEYS}
    body = sp.status_body("p1", base, {"config_sha256": "a" * 64, "strategy_sha256": "b" * 64}, "{}")
    recs = [ob.append(sp.KIND_COMMIT, "p1", body, 1_765_274_400.0),
            ob.append(sp.KIND_STATUS, "p1", body, 1_765_274_401.0),
            ob.append("outbox_recovered", "", b"{}", 1_765_274_402.0)]
    fwd = FakeForward()
    p = Puller("h1", tmp_path / "mac", fwd)
    try:
        for rec in recs:
            assert p.handle(rec) is True
    finally:
        p.close()
    assert fwd.calls == []
    assert p.stats["shadow"] == 2 and p.stats["events"] == 1
    events = (tmp_path / "mac" / "h1" / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["kind"] for line in events] == ["outbox_recovered"]
    mirrored = b"".join(path.read_bytes() for path in sorted((tmp_path / "mac" / "h1" / "outbox").glob("outbox-*")))
    assert mirrored.count(b"\n") == 3                         # 鏡像照存，併帳器從這裡讀
    assert p.cursor["seq"] == 3


# ── 控制台 ───────────────────────────────────────────────
def test_console_marks_shadow_attention_on_edge_alarm(tmp_path, monkeypatch):
    monkeypatch.setattr(ms, "system_settings", lambda: {})
    monkeypatch.delenv("FX_EDGE_PULL_DIR", raising=False)
    row = {"id": "shadow", "detail": "運行中"}
    ms._note_edge_shadow_alarm(row, tmp_path)
    assert "problem_level" not in row
    host = tmp_path / "data" / "edge" / "windows-office"
    entry = {"host": "windows-office", "phase": "edge", "since": "2026-12-14T00:00:00Z"}
    ea.write_alarm(host, "fxcm-eur-ma", entry, f"{ea.VERIFY_MISMATCH}：trades 第 3 行不同", seq=42)
    ms._note_edge_shadow_alarm(row, tmp_path)
    assert row["problem_level"] == "attention"
    assert "fxcm-eur-ma" in row["error_summary"] and ea.VERIFY_MISMATCH in row["error_summary"]
    assert row["detail"].startswith("運行中；工作站影子 fxcm-eur-ma")


def test_alarm_keeps_earliest_reason_within_one_registration(tmp_path):
    entry = {"host": "h", "phase": "edge", "since": "2026-12-14T00:00:00Z"}
    ea.write_alarm(tmp_path, "p1", entry, "第一個原因")
    ea.write_alarm(tmp_path, "p1", entry, "第二個原因")
    assert ea.read_alarms(tmp_path)["p1"]["reason"] == "第一個原因"
    ea.write_alarm(tmp_path, "p1", {**entry, "since": "2026-12-15T00:00:00Z"}, "重新 seed 後")
    assert ea.read_alarms(tmp_path)["p1"]["reason"] == "重新 seed 後"
    ea.clear_alarm(tmp_path, "p1")
    assert ea.read_alarms(tmp_path) == {}


def test_registry_rechecked_inside_tick_lock(tmp_path, fake_pipelines, monkeypatch):
    """競態：本輪開頭讀登記時還沒交接，seed 在拿鎖前改成 handover ⟹ 拿到鎖後再讀一次，不推。"""
    root = _two_journals(tmp_path)
    ea.update_registry(root, lambda reg: {"p1": {"host": "ws1", "phase": "handover",
                                                 "since": "2026-12-14T00:00:00Z"}})
    reads = []
    real = cli.read_edge_registry

    def stale_first(path):
        reads.append(1)
        return {} if len(reads) == 1 else real(path)

    monkeypatch.setattr(cli, "read_edge_registry", stale_first)
    assert _run_once(root) == 0
    assert [(p.name, p.ticks) for p in fake_pipelines] == [("p2", 1)]
