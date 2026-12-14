"""E2 Mac 端併帳器：單片、分片、分片中途重啟、重複、接不上、內容不同、identity、狀態記錄、兩種目標、重放核對。"""
import json

import pytest

from fx.edge import shadow_protocol as sp
from fx.live.recorder import TargetRecorder
from fx.shadow import edge_apply as ea

from shadow_edge_fixtures import World, dump, tamper_ledger_row


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_single_part_parallel_rows_identical_and_cursor_advances(world):
    target = world.parallel_target()
    world.register("parallel")
    world.noise(2)
    world.advance_ws("2024-07-10T10:08:00Z")
    recs = world.emit(world.bodies())
    world.noise()
    assert len(recs) == 1
    applier = world.applier()
    applier.run_once(ea.read_registry(world.root))
    assert dump(target) == dump(world.ws.path)              # 逐行相同（含 recv_time、狀態原字串）
    assert dump(target)["counts"]["trades"] == 1
    assert world.cursor()["seq"] == world.outbox.last_seq    # 非影子記錄也走過
    assert world.alarms() == {}
    assert dump(world.journal.path)["counts"]["bars"] == 4   # parallel 不動 Mac 自己的帳本
    host = applier.hosts[world.host]
    assert host.stats["applied"] == 1 and host.lanes[world.name].replay is not None


def test_multi_part_collected_then_written_once(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:12:00Z")
    bodies = world.bodies(max_bars=3)
    assert len(bodies) >= 3
    world.emit(bodies[:1])
    world.noise()                                             # 分片之間夾別的記錄
    world.emit(bodies[1:])
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == dump(world.ws.path)


def test_restart_mid_group_rebuilds_buffer_from_cursor(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:12:00Z")
    bodies = world.bodies(max_bars=3)
    before = dump(target)
    first = world.emit(bodies[:2])
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == before                             # 未收齊不寫
    assert world.cursor()["seq"] == first[0]["seq"] - 1       # 游標停在該組第一片之前
    world.emit(bodies[2:])
    world.applier().run_once(ea.read_registry(world.root))   # 新的併帳器＝重啟，從游標重建緩衝
    assert dump(target) == dump(world.ws.path)
    assert world.cursor()["seq"] == world.outbox.last_seq


def test_part_zero_again_discards_old_buffer(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:12:00Z")
    bodies = world.bodies(max_bars=3)
    world.emit(bodies[:2])                                    # 發佈器在組中途崩潰
    world.emit(bodies)                                        # 重來：從 part 0 起重發整組
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == dump(world.ws.path)
    assert world.alarms() == {}


def test_duplicate_group_is_skipped(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:08:00Z")
    bodies = world.bodies()
    world.emit(bodies)
    world.emit(bodies)                                        # 崩潰在「已寫寄件匣、未記 published」之間
    applier = world.applier()
    applier.run_once(ea.read_registry(world.root))
    assert dump(target) == dump(world.ws.path)
    assert applier.hosts[world.host].stats["duplicates"] == 1 and world.alarms() == {}


def test_gap_halts_pipeline_without_overwrite(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:08:00Z")
    world.bodies()                                            # 第一組沒進寄件匣
    world.advance_ws("2024-07-10T10:12:00Z")
    world.emit(world.bodies())
    before = dump(target)
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == before
    assert "接不上" in world.alarms()[world.name]["reason"]
    # 停止併帳：之後的記錄略過，告警保留最早原因
    world.advance_ws("2024-07-10T10:14:00Z")
    world.emit(world.bodies())
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == before and "接不上" in world.alarms()[world.name]["reason"]


def test_different_content_halts(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:08:00Z")
    base = dict(world.published)
    bodies = world.bodies()
    world.emit(bodies)
    world.applier().run_once(ea.read_registry(world.root))
    obj = json.loads(bodies[0])
    obj["bars"][0][1] = obj["bars"][0][1].replace('"bid_close": 1.1', '"bid_close": 1.2')
    assert obj["base"] == base
    world.emit([sp._dump(obj)])                               # 同一 base、內容被改的重發
    after_first = dump(target)
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == after_first
    assert "內容不同" in world.alarms()[world.name]["reason"]


def test_identity_mismatch_halts(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:08:00Z")
    obj = json.loads(world.bodies()[0])
    obj["strategy_sha256"] = "0" * 64
    world.emit([sp._dump(obj)])
    before = dump(target)
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == before
    assert "雜湊" in world.alarms()[world.name]["reason"]


def test_status_record_written_only_when_counts_equal_base(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:08:00Z")
    world.emit(world.bodies())
    # 工作站只改了狀態（例如 current→closed）
    with sp.connect_ro(world.ws.path) as db:
        status = json.loads(sp.status_text(db))
    world.ws.set_status({**status, "state": "closed"})
    status_body = world.status_body()
    world.emit([status_body], kind=sp.KIND_STATUS)
    world.applier().run_once(ea.read_registry(world.root))
    assert json.loads(dump(target)["status"])["state"] == "closed"
    assert dump(target) == dump(world.ws.path)
    # 舊狀態記錄（base 小於目前行數）⟹ 略過，不倒退
    world.advance_ws("2024-07-10T10:12:00Z")
    world.emit(world.bodies())
    world.emit([status_body], kind=sp.KIND_STATUS)
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == dump(world.ws.path) and world.alarms() == {}


def test_edge_target_writes_mac_ledger_and_records_targets(world, tmp_path):
    world.register("edge")
    targets = TargetRecorder(tmp_path / "live_targets")
    world.advance_ws("2024-07-10T10:12:00Z")
    world.emit(world.bodies(max_bars=2))
    world.applier(targets=targets).run_once(ea.read_registry(world.root))
    assert dump(world.journal.path) == dump(world.ws.path)
    lines = targets.path(world.name).read_text(encoding="utf-8").splitlines()
    assert lines and json.loads(lines[-1])["shadow"]["n_decisions"] == \
        json.loads(dump(world.ws.path)["status"])["execution"]["n_decisions"]


def test_edge_target_goes_through_write_lease_and_journal(world, tmp_path, monkeypatch):
    """權威在工作站時，寫 Mac 帳本與 tick 同一做法：寫租約＋受保護帳本寫入紀錄。"""
    from fx.shadow import cli
    calls = []
    real_lease, real_journaled = cli._shadow_write_lease, cli._journaled

    def lease(owner, root=None):
        calls.append(("lease", owner))
        return real_lease(owner, root)

    def journaled(root, pipelines, owner, lease_id, kind, ref=None):
        calls.append(("journal", tuple(pipelines), kind))
        return real_journaled(root, pipelines, owner, lease_id, kind, ref)

    monkeypatch.setattr(cli, "_shadow_write_lease", lease)
    monkeypatch.setattr(cli, "_journaled", journaled)
    world.register("edge")
    world.advance_ws("2024-07-10T10:08:00Z")
    world.emit(world.bodies())
    world.applier().run_once(ea.read_registry(world.root))
    assert ("lease", f"shadow-edge-apply:{world.name}") in calls
    assert ("journal", (world.name,), "edge-apply") in calls
    assert dump(world.journal.path) == dump(world.ws.path)


def test_replay_verify_catches_tampered_ledger(world):
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:08:00Z")
    tamper_ledger_row(world.ws.path)                          # 工作站帳本的成交被改（引擎不一致的替身）
    world.emit(world.bodies())
    before = dump(target)
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == before                             # 不寫入
    assert ea.VERIFY_MISMATCH in world.alarms()[world.name]["reason"]


def test_without_verify_the_tampered_rows_would_pass(world, tmp_path):
    """對照臂：同樣的竄改，關掉核對就照寫——抓到它的是重放核對，不是別的檢查。"""
    target = world.parallel_target()
    world.register("parallel")
    world.advance_ws("2024-07-10T10:08:00Z")
    tamper_ledger_row(world.ws.path)
    world.emit(world.bodies())
    world.applier(verify=False).run_once(ea.read_registry(world.root))
    assert dump(target) == dump(world.ws.path) and world.alarms() == {}


def test_replay_verify_advances_incrementally_across_groups(world, monkeypatch):
    """之後的組只用新增 K 線推進：不再整段重建執行器。"""
    from fx.shadow import runner
    target = world.parallel_target()
    world.register("parallel")
    applier = world.applier()
    world.advance_ws("2024-07-10T10:06:00Z")
    world.emit(world.bodies())
    applier.run_once(ea.read_registry(world.root))
    monkeypatch.setattr(runner, "_new_execution", lambda *a, **k: pytest.fail("整段重建了執行器"))
    for now in ("2024-07-10T10:08:00Z", "2024-07-10T10:10:00Z", "2024-07-10T10:13:00Z"):
        world.advance_ws(now)
        world.emit(world.bodies())
        applier.run_once(ea.read_registry(world.root))
    assert dump(target) == dump(world.ws.path) and world.alarms() == {}


def test_handover_blocks_without_losing_records_then_edge_applies(world):
    world.register("handover")
    world.advance_ws("2024-07-10T10:08:00Z")
    world.noise()
    recs = world.emit(world.bodies())
    before = dump(world.journal.path)
    applier = world.applier()
    applier.run_once(ea.read_registry(world.root))
    assert dump(world.journal.path) == before
    assert world.cursor()["seq"] == recs[0]["seq"] - 1        # 游標不越過交接中的記錄
    world.register("edge")
    applier.run_once(ea.read_registry(world.root))
    assert dump(world.journal.path) == dump(world.ws.path)


def test_unregistered_and_other_host_records_are_skipped(world):
    target = world.parallel_target()
    world.advance_ws("2024-07-10T10:08:00Z")
    world.emit(world.bodies())
    ea.update_registry(world.root, lambda reg: {"other": {"host": world.host, "phase": "parallel",
                                                          "since": "2026-12-14T00:00:00Z"}})
    before = dump(target)
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(target) == before and world.cursor()["seq"] == world.outbox.last_seq


def test_seed_lock_held_blocks_this_round(world):
    world.register("edge")
    world.advance_ws("2024-07-10T10:08:00Z")
    recs = world.emit(world.bodies())
    before = dump(world.journal.path)
    with ea.tick_lock(world.root, world.name) as held:
        assert held
        world.applier().run_once(ea.read_registry(world.root))
    assert dump(world.journal.path) == before and world.cursor()["seq"] == recs[0]["seq"] - 1
    world.applier().run_once(ea.read_registry(world.root))
    assert dump(world.journal.path) == dump(world.ws.path)


@pytest.mark.parametrize("bad", [
    {"p1": {"host": "ws1", "phase": "edge"}},
    {"p1": {"host": "ws1", "phase": "remote", "since": "2026-12-14T00:00:00Z"}},
    {"p1": {"host": "ws1", "phase": "edge", "since": "昨天"}},
    {"P1!": {"host": "ws1", "phase": "edge", "since": "2026-12-14T00:00:00Z"}},
    {"p1": {"host": "ws1", "phase": "edge", "since": "2026-12-14T00:00:00Z", "extra": 1}},
    [],
])
def test_registry_format_errors_are_reported_not_guessed(tmp_path, bad):
    (tmp_path / ea.REGISTRY).write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ea.RegistryError):
        ea.read_registry(tmp_path)


def test_registry_missing_is_empty_and_roundtrips(tmp_path):
    assert ea.read_registry(tmp_path) == {}
    entry = {"host": "ws1", "phase": "parallel", "since": "2026-12-14T00:00:00Z"}
    ea.update_registry(tmp_path, lambda reg: {**reg, "p1": entry})
    assert ea.read_registry(tmp_path) == {"p1": entry}
    ea.update_registry(tmp_path, lambda reg: {})
    assert not (tmp_path / ea.REGISTRY).exists()
