"""Lost replies and crash boundaries in existing manual commands, on independent synthetic ledgers."""
import json
from types import SimpleNamespace

import pytest

from fx.edge import shadow_retirement as sr
from fx.edge.outbox import atomic_write_json
from fx.edge.publisher import Publisher
from fx.edge.shadow_lane import ShadowLane
from fx.shadow import cli, edge_apply as ea, edge_cmd as cmd, handoff
from fx.shadow.journal import Journal
from fx.shadow.runner import Pipeline
from shadow_edge_fixtures import World, dump
from test_shadow_edge_cmd import FakeRemote


def test_seed_intent_precedes_first_remote_write_lost_ready_recovers_without_reupload(tmp_path):
    w = World(tmp_path)
    seen = []
    class Lost(FakeRemote):
        def mkdir(self, rel):
            op = handoff.read(w.root, w.name)
            assert op["step"] == "uploading" and op["snapshot_sha256"]
            seen.append(op["id"])
            return super().mkdir(rel)
        def put_empty(self, rel):
            super().put_empty(rel)
            raise OSError("reply lost")
    remote = Lost(tmp_path/"fake")
    with pytest.raises(OSError):
        cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", remote)
    op = handoff.read(w.root, w.name)
    assert op["step"] == "arming" and seen == [op["id"]]
    # Reproduce the old controller's rollback: neither the writer nor the applier
    # may interpret a missing registry row as permission to advance past this operation.
    ea.update_registry(w.root, lambda _: {})
    assert cli._edge_owned_now(w.root, w.name)
    before = dump(w.journal.path)
    cli._run(w.root, w.live, once=True, poll_seconds=1, closures={}, delay_s=0)
    assert dump(w.journal.path) == before
    w.advance_ws("2024-07-10T10:08:00Z")
    w.emit(w.bodies())
    host = ea.HostApplier(w.applier(), w.host)
    host.run_once({})
    assert host.pos[0] == 0
    old_ops = list(remote.ops)
    result = cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", remote)
    assert remote.ops == old_ops and ea.read_registry(w.root)[w.name]["since"] == result["since"]
    assert handoff.read(w.root, w.name)["id"] == op["id"]
    host.run_once(ea.read_registry(w.root))
    assert dump(w.journal.path) == dump(w.ws.path)


def test_seed_interrupted_during_first_staging_write_can_prove_never_armed(tmp_path):
    w = World(tmp_path)
    class Interrupted(FakeRemote):
        def mkdir(self, rel):
            super().mkdir(rel)
            raise RuntimeError("response lost")
    remote = Interrupted(tmp_path/"fake")
    with pytest.raises(RuntimeError):
        cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", remote)
    assert handoff.read(w.root, w.name)["step"] == "aborted"
    assert not cli._edge_owned_now(w.root, w.name)
    assert not list(remote.base.rglob(".ready"))


@pytest.mark.parametrize("fault", ["running", "inflight", "unknown_marker", "missing_dir", "mac_parts",
                                   "mac_seq", "wrong_hash", "no_replay", "tail_status", "same_counts_wrong_row"])
def test_retire_requires_stopped_final_complete_group_and_verified_sequence(tmp_path, fault):
    w = World(tmp_path)
    remote = FakeRemote(tmp_path/"fake")
    cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", remote)
    root = remote.base / cmd.EDGE_SHADOW
    d = root / w.name
    lane = ShadowLane(root, SimpleNamespace(routes={}))
    pub = Publisher(root, w.outbox, now=lambda: w.t)
    original = ea.read_registry(w.root)
    if fault == "missing_dir":
        d.rename(d.with_name("lost"))
        with pytest.raises(ValueError, match="保留"):
            cmd.retire(w.root, w.data_dir, w.name, remote)
        assert ea.read_registry(w.root) == original
        return
    # Begin the real command to obtain its actual challenge, pausing after the first poll.
    with pytest.raises(TimeoutError):
        cmd.retire(w.root, w.data_dir, w.name, remote, timeout=0)
    if fault != "running":
        lane.step()
    if fault == "inflight":
        (d / "publish_inflight.json").write_text("{}")
    pub.run_once()
    w.applier(verify=fault != "no_replay").run_once(original)
    if fault == "unknown_marker":
        (d / sr.STOPPED).write_text(json.dumps({"operation": "0"*32}))
    elif fault in ("mac_parts", "mac_seq", "wrong_hash"):
        path = w.data_dir / w.host / ea.CURSOR_FILE
        cx = json.loads(path.read_bytes())
        if fault == "mac_parts":
            cx["pending_groups"] = [w.name]
        elif fault == "mac_seq":
            cx["seq"] -= 1
        else:
            cx["h"] = "0"*64
        atomic_write_json(path, cx)
    elif fault == "tail_status":
        w.journal.set_status({"tail": "different"})
    elif fault == "same_counts_wrong_row":
        with w.journal.connect(write=True) as db:
            db.execute("UPDATE bars SET row='{}' WHERE time=(SELECT MIN(time) FROM bars)")
    with pytest.raises(TimeoutError):
        cmd.retire(w.root, w.data_dir, w.name, remote, force=True, timeout=0)
    assert ea.read_registry(w.root) == original and handoff.pending(w.root, w.name)
    assert d.is_dir() and (d / ".ready").exists()


def test_archive_lost_reply_rechecks_receipt_and_keeps_one_owner(tmp_path):
    w = World(tmp_path)
    class LostRename(FakeRemote):
        def rename(self, rel, new_name):
            super().rename(rel, new_name)
            if new_name.startswith("retired-"):
                raise OSError("archive reply lost")
    remote = LostRename(tmp_path/"fake")
    cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", remote)
    remote_shadow = remote.base / cmd.EDGE_SHADOW
    journal = Journal(remote_shadow/w.name)
    Pipeline(journal, w.ws_live).tick(now="2024-07-10T10:08:00Z")
    with pytest.raises(TimeoutError):
        cmd.retire(w.root, w.data_dir, w.name, remote, timeout=0)
    ShadowLane(remote_shadow, SimpleNamespace(routes={})).step()
    pub = Publisher(remote_shadow, w.outbox, now=lambda: w.t, max_bars=1)
    pub.run_once()
    original = ea.read_registry(w.root)
    w.applier().run_once(original)
    with pytest.raises(OSError):
        cmd.retire(w.root, w.data_dir, w.name, remote, timeout=0)
    assert ea.read_registry(w.root) == original
    op = handoff.read(w.root, w.name)
    assert op["step"] == "archiving"
    # Even if an old controller had cleared the registry, the Mac is still fenced.
    ea.update_registry(w.root, lambda _: {})
    assert cli._edge_owned_now(w.root, w.name)
    result = cmd.retire(w.root, w.data_dir, w.name, remote, timeout=0)
    assert result["remote_renamed"] == op["archive"] and not handoff.pending(w.root, w.name)
    assert dump(w.journal.path) == dump(remote_shadow/op["archive"]/"ledger.sqlite3")


def test_publisher_recovers_marker_append_before_receipt_write_idempotently(tmp_path, monkeypatch):
    w = World(tmp_path)
    remote = FakeRemote(tmp_path/"fake")
    cmd.seed(w.root, w.data_dir, w.name, w.host, "edge", remote)
    with pytest.raises(TimeoutError):
        cmd.retire(w.root, w.data_dir, w.name, remote, timeout=0)
    root = remote.base / cmd.EDGE_SHADOW
    ShadowLane(root, SimpleNamespace(routes={})).step()
    pub = Publisher(root, w.outbox, now=lambda: w.t)
    write = sr.atomic_write_json
    def interrupted(path, data):
        if path.name == sr.RECEIPT and "seq" in data:
            raise OSError("cannot write receipt yet")
        return write(path, data)
    monkeypatch.setattr(sr, "atomic_write_json", interrupted)
    pub.run_once()
    assert w.outbox.last_seq == 1
    w.noise()
    monkeypatch.setattr(sr, "atomic_write_json", write)
    Publisher(root, w.outbox, now=lambda: w.t).run_once()
    assert w.outbox.last_seq == 2
    w.applier().run_once(ea.read_registry(w.root))
    result = cmd.retire(w.root, w.data_dir, w.name, remote, timeout=0)
    assert result["receipt"]["seq"] == 1
