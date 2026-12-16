"""`fx shadow edge seed|retire|status`：假的遠端（不連工作站）。"""
import hashlib
import json
import shutil
import sqlite3
from argparse import Namespace
from contextlib import closing
from pathlib import Path

import pytest

from fx.edge import shadow_protocol as sp
from fx.shadow import cli, edge_apply as ea, edge_cmd

from shadow_edge_fixtures import World, dump


class FakeRemote(edge_cmd.Remote):
    """工作站根放在臨時目錄；記下每個動作的順序。"""

    def __init__(self, base: Path, *, fail_on=None, on_upload=None):
        self.base = Path(base)
        self.base.mkdir(parents=True, exist_ok=True)
        self.ops = []
        self.fail_on = fail_on
        self.on_upload = on_upload

    def _p(self, rel):
        return self.base / rel

    def _op(self, *op):
        self.ops.append(op)
        if self.fail_on and op[:2] == self.fail_on:
            raise RuntimeError(f"假的遠端失敗：{op}")

    def exists(self, rel):
        return self._p(rel).exists()

    def read(self, rel):
        path = self._p(rel)
        return path.read_bytes() if path.is_file() else None

    def mkdir(self, rel):
        self._op("mkdir", rel)
        self._p(rel).mkdir(parents=True, exist_ok=True)

    def upload(self, local, rel):
        self._op("upload", rel)
        if self.on_upload:
            self.on_upload(rel)
        shutil.copyfile(local, self._p(rel))

    def sha256(self, rel):
        path = self._p(rel)
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None

    def put_empty(self, rel):
        self._op("put_empty", rel)
        self._p(rel).write_bytes(b"")

    def rename(self, rel, new_name):
        self._op("rename", rel, new_name)
        self._p(rel).rename(self._p(rel).parent / new_name)

    def extract_zip(self, rel_zip, rel_dest):
        import zipfile
        self._op("extract_zip", rel_zip, rel_dest)
        with zipfile.ZipFile(self._p(rel_zip)) as zf:
            zf.extractall(self._p(rel_dest))
        self._p(rel_zip).unlink()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _journal_mode(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA journal_mode").fetchone()[0]


def test_seed_parallel_uploads_ledger_then_published_then_ready(world, tmp_path):
    remote = FakeRemote(tmp_path / "remote")
    result = edge_cmd.seed(world.root, world.data_dir, world.name, world.host, "parallel", remote, out=lambda *_: None)
    rdir = f".edge/shadow/{world.name}"
    from fx.shadow import handoff
    op = handoff.read(world.root, world.name)
    stage = f".edge/shadow/staging-{op['id']}"
    assert [x for x in remote.ops if x[0] in ("upload", "put_empty")] == [
        ("upload", f"{stage}/_ledger.zip"), ("upload", f"{stage}/published.json"), ("put_empty", f"{rdir}/.ready")]
    published = json.loads((remote.base / rdir / "published.json").read_text(encoding="utf-8"))
    assert set(published) == {"v", "base", "config_sha256", "strategy_sha256", "status_sha256", "status_at"}
    with sp.connect_ro(world.journal.path) as db:
        assert published == {"v": 1, "base": sp.counts(db), **sp.identity(db),
                             "status_sha256": hashlib.sha256(sp.status_text(db).encode("utf-8")).hexdigest(),
                             "status_at": None}
    assert set(published["base"]) == {"bars", "trades", "orders", "rejects", "skips"}
    remote_ledger = remote.base / rdir / "ledger.sqlite3"
    assert _journal_mode(remote_ledger) == "delete"
    assert dump(remote_ledger) == dump(world.journal.path)
    local = ea.parallel_dir(world.data_dir, world.host, world.name) / "ledger.sqlite3"
    assert dump(local) == dump(remote_ledger)                 # 併帳目標的起點與工作站相同
    entry = ea.read_registry(world.root)[world.name]
    assert entry["host"] == world.host and entry["phase"] == "parallel" and entry["since"] == result["since"]


def test_seed_edge_holds_handover_and_tick_lock_during_snapshot(world, tmp_path, monkeypatch):
    seen = {}
    real_snapshot = ea.snapshot_ledger

    def snapshot(src, dst):
        seen["phase_at_snapshot"] = ea.read_registry(world.root)[world.name]["phase"]
        with ea.tick_lock(world.root, world.name) as held:      # Mac 主循環此刻拿不到鎖
            seen["mac_could_tick"] = held
        return real_snapshot(src, dst)

    def on_upload(rel):
        seen.setdefault("phase_at_upload", ea.read_registry(world.root)[world.name]["phase"])

    monkeypatch.setattr(ea, "snapshot_ledger", snapshot)
    remote = FakeRemote(tmp_path / "remote", on_upload=on_upload)
    edge_cmd.seed(world.root, world.data_dir, world.name, world.host, "edge", remote, out=lambda *_: None)
    assert seen == {"phase_at_snapshot": "handover", "mac_could_tick": False, "phase_at_upload": "handover"}
    assert ea.read_registry(world.root)[world.name]["phase"] == "edge"
    assert remote.ops[-1] == ("put_empty", f".edge/shadow/{world.name}/.ready")
    assert not ea.parallel_dir(world.data_dir, world.host, world.name).exists()


def test_handover_stops_mac_ticks(world, tmp_path):
    """交接中（以及之後的 edge）Mac 主循環不推進；登記刪掉就接回。"""
    world.register("handover")
    before = dump(world.journal.path)
    assert cli._run(world.root, world.live, once=True, poll_seconds=1, closures={}, delay_s=0) == 0
    assert dump(world.journal.path) == before
    world.register("edge")
    assert cli._run(world.root, world.live, once=True, poll_seconds=1, closures={}, delay_s=0) == 0
    assert dump(world.journal.path) == before
    ea.update_registry(world.root, lambda reg: {})
    assert cli._run(world.root, world.live, once=True, poll_seconds=1, closures={}, delay_s=0) == 0
    assert dump(world.journal.path)["counts"]["bars"] > before["counts"]["bars"]


def test_seed_refuses_existing_ready_even_when_forced(world, tmp_path):
    remote = FakeRemote(tmp_path / "remote")
    rdir = remote.base / ".edge" / "shadow" / world.name
    rdir.mkdir(parents=True)
    (rdir / ".ready").write_bytes(b"")
    with pytest.raises(ValueError, match="已有就緒"):
        edge_cmd.seed(world.root, world.data_dir, world.name, world.host, "parallel", remote, out=lambda *_: None)
    assert ea.read_registry(world.root) == {} and remote.ops == []
    with pytest.raises(ValueError, match="已有就緒"):
        edge_cmd.seed(world.root, world.data_dir, world.name, world.host, "parallel", remote, force=True)
    assert remote.ops == [] and (rdir / ".ready").exists()


def test_seed_refuses_already_registered(world, tmp_path):
    world.register("parallel")
    with pytest.raises(ValueError, match="先 retire"):
        edge_cmd.seed(world.root, world.data_dir, world.name, world.host, "edge", FakeRemote(tmp_path / "r"),
                      out=lambda *_: None)


@pytest.mark.parametrize("phase", ["parallel", "edge"])
def test_seed_failure_rolls_back_registration_and_never_marks_ready(world, tmp_path, phase):
    rdir = f".edge/shadow/{world.name}"
    def interrupt(rel):
        if rel.endswith("/published.json"):
            raise RuntimeError("上傳中斷")
    remote = FakeRemote(tmp_path / "remote", on_upload=interrupt)
    with pytest.raises(RuntimeError):
        edge_cmd.seed(world.root, world.data_dir, world.name, world.host, phase, remote, out=lambda *_: None)
    assert ea.read_registry(world.root) == {}                 # edge：交接中也退回 ⟹ Mac 接回推進
    assert not (remote.base / rdir / ".ready").exists()


def _seed_edge(world, tmp_path):
    remote = FakeRemote(tmp_path / "remote")
    edge_cmd.seed(world.root, world.data_dir, world.name, world.host, "edge", remote, out=lambda *_: None)
    return remote


def _publish(remote, world, base):
    path = remote.base / ".edge" / "shadow" / world.name / "published.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**data, "base": base}), encoding="utf-8")


def test_retire_waits_until_applied_then_hands_back(world, tmp_path):
    remote = _seed_edge(world, tmp_path)
    from types import SimpleNamespace
    from fx.edge.publisher import Publisher
    from fx.edge.shadow_lane import ShadowLane
    from fx.shadow.journal import Journal
    from fx.shadow.runner import Pipeline
    remote_shadow = remote.base / ".edge/shadow"
    remote_ledger = Journal(remote_shadow / world.name)
    Pipeline(remote_ledger, world.ws_live).tick(now="2024-07-10T10:08:00Z")
    lane = ShadowLane(remote_shadow, SimpleNamespace(routes={}))
    pub = Publisher(remote_shadow, world.outbox, now=lambda: world.t)
    polls = []
    def sleep(_):
        polls.append(1)
        assert len(polls) <= 2
        lane.step()                                               # 等上輪確實離開
        pub.run_once()                                            # 尾筆及獨立的退役序號
        if len(polls) == 2:
            world.applier().run_once(ea.read_registry(world.root))   # Mac 落後一輪
    result = edge_cmd.retire(world.root, world.data_dir, world.name, remote, poll=0, sleep=sleep,
                             out=lambda *_: None)
    assert polls and result["caught_up"] is True
    assert ea.read_registry(world.root) == {}
    retire_ops = remote.ops[remote.ops.index(("put_empty", f".edge/shadow/{world.name}/.ready")) + 1:]
    assert retire_ops[0] == ("upload", f".edge/shadow/{world.name}/disabled")      # 先停用
    assert retire_ops[-1][0] == "rename" and retire_ops[-1][2].startswith("retired-")  # 最後改名
    assert not (remote.base / ".edge" / "shadow" / world.name).exists()
    assert dump(world.journal.path) == dump(remote_shadow / result["remote_renamed"] / "ledger.sqlite3")


def test_retire_times_out_without_touching_registration(world, tmp_path):
    remote = _seed_edge(world, tmp_path)
    _publish(remote, world, {**world.published, "bars": world.published["bars"] + 5})
    clock = iter(range(0, 10_000, 100))
    with pytest.raises(TimeoutError):
        edge_cmd.retire(world.root, world.data_dir, world.name, remote, timeout=300, poll=0,
                        sleep=lambda _: None, clock=lambda: next(clock), out=lambda *_: None)
    assert ea.read_registry(world.root)[world.name]["phase"] == "edge"
    clock = iter(range(0, 10_000, 100))
    with pytest.raises(TimeoutError):
        edge_cmd.retire(world.root, world.data_dir, world.name, remote, timeout=300, poll=0, force=True,
                        sleep=lambda _: None, clock=lambda: next(clock), out=lambda *_: None)
    assert ea.read_registry(world.root)[world.name]["phase"] == "edge"


def test_status_compares_parallel_ignoring_recv_time(tmp_path):
    world = World(tmp_path, ws_recv_shift=2)                  # 工作站收到時刻不同
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:10:00Z")
    world.emit(world.bodies())
    world.applier().run_once(ea.read_registry(world.root))
    from fx.shadow.runner import Pipeline
    Pipeline(world.journal, world.live).tick(now="2024-07-10T10:12:00Z")    # Mac 自己跑得更前
    report = edge_cmd.status(world.root, world.data_dir)[world.name]
    assert report["phase"] == "parallel" and report["alarm"] is None
    assert report["applied"] == dump(target)["counts"]
    cmp = report["compare"]
    assert cmp["equal"] is True and cmp["bars"]["compared"] == dump(target)["counts"]["bars"]
    # 改一根 K 線的價格 ⟹ 回報第一個差異
    with closing(sqlite3.connect(target)) as db, db:
        t, row = db.execute("SELECT time, row FROM bars ORDER BY time LIMIT 1 OFFSET 5").fetchone()
        data = json.loads(row)
        data["bid_close"] = 9.9
        db.execute("UPDATE bars SET row = ? WHERE time = ?", (json.dumps(data), t))
    cmp = edge_cmd.status(world.root, world.data_dir)[world.name]["compare"]
    assert cmp["equal"] is False and cmp["bars"]["first_diff"]["field"] == "bid_close"
    assert cmp["bars"]["first_diff"]["edge"] == 9.9


def test_status_reports_ledger_row_difference(tmp_path):
    world = World(tmp_path)
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:10:00Z")
    world.emit(world.bodies())
    world.applier(verify=False).run_once(ea.read_registry(world.root))
    from fx.shadow.runner import Pipeline
    Pipeline(world.journal, world.live).tick(now="2024-07-10T10:10:00Z")
    from shadow_edge_fixtures import tamper_ledger_row
    tamper_ledger_row(target, seq=0)
    cmp = edge_cmd.status(world.root, world.data_dir)[world.name]["compare"]
    assert cmp["ledger"]["first_diff"]["kind"] == "trades" and cmp["ledger"]["first_diff"]["seq"] == 0


def test_cli_parses_edge_subcommands():
    import argparse
    parser = argparse.ArgumentParser()
    cli.add_args(parser)
    args = parser.parse_args(["edge", "seed", "p1", "--host", "windows-office", "--phase", "edge"])
    assert (args.shadow_action, args.edge_action, args.name, args.host, args.phase) == \
        ("edge", "seed", "p1", "windows-office", "edge")
    assert parser.parse_args(["edge", "retire", "p1"]).edge_action == "retire"
    assert parser.parse_args(["edge", "status"]).name is None


def test_command_uses_injected_remote(world, tmp_path, capsys):
    remote = FakeRemote(tmp_path / "remote")
    settings = {"edge": {"pull": {"data_dir": str(world.data_dir)}}}
    args = Namespace(edge_action="seed", name=world.name, host=world.host, phase="parallel", force=False,
                     lock_timeout=5.0)
    edge_cmd.command(args, world.root, settings, remote_factory=lambda host: remote)
    assert ea.read_registry(world.root)[world.name]["phase"] == "parallel"
    edge_cmd.command(Namespace(edge_action="status", name=None), world.root, settings)
    assert json.loads(capsys.readouterr().out.split("\n", 1)[1])[world.name]["phase"] == "parallel"
