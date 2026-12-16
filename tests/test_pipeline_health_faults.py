"""各板塊的離線故障注入。所有行情、來源檔與帳本都在記憶體或 tmp_path。"""
import errno
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import quality, store
from fx.edge.outbox import EVENT_RECOVERED, Outbox
from fx.edge.pull import Puller, Transient
from fx.genflow import state
from fx.inbox.scan import parse_file
from fx.live.journal import Journal
from fx.live.risk_gate import evaluate, replay_decisions
from fx.master.builder import MasterBuilder
from fx.master.policy import POLICY_PATH, load_policy, validate
from fx.master.store import MasterStore
from fx.operations.manager_snapshot import present_snapshot
from fx.regime.labels_v3 import build_labels
from fx.screen.v2_bootstrap import bootstrap_bound

from scripts import benchmark_pipeline_health as bench


def test_bridge_rejects_duplicate_timestamp_then_replays_packet_once(tmp_path):
    recv = Receiver(BridgeConfig(symbol_map={bench.SYMBOL: bench.SYMBOL}), {bench.SYMBOL: bench.SPEC},
                    tmp_path / "live", tmp_path / "state.json", now=lambda: bench.START.timestamp() + 120)
    body = bench.packet(2)
    malformed = json.loads(body)
    malformed["bars"][1]["t"] = malformed["bars"][0]["t"]
    assert recv.handle("/bridge/v1/bars", json.dumps(malformed).encode())[0] == 400
    assert recv.store.read("synthetic", bench.SYMBOL).empty
    for _ in range(2):
        assert recv.handle("/bridge/v1/bars", body)[0] == 200
    rows = recv.store.read("synthetic", bench.SYMBOL)
    assert list(rows["time"]) == [bench.START, bench.START + pd.Timedelta(minutes=1)]


def test_edge_restart_drops_partial_line_and_records_recovery_only_once(tmp_path):
    moment = bench.START.timestamp()
    writer = Outbox(tmp_path, writer=True, now=lambda: moment)
    try:
        original = writer.append("bars", "/bridge/v1/bars", bench.packet(1), moment)
    finally:
        writer.close()
    path, = tmp_path.glob("outbox-*.jsonl")
    with path.open("ab") as handle:
        handle.write(b'{"seq":2')
    assert Outbox(tmp_path).read(1) == [original]
    for _ in range(2):
        restarted = Outbox(tmp_path, writer=True, now=lambda: moment)
        try:
            assert restarted.verify()["ok"]
            kept, recovered = restarted.read(1)
            assert kept == original and recovered["kind"] == EVENT_RECOVERED
            assert recovered["seq"] == 2 and recovered["prev"] == kept["h"]
        finally:
            restarted.close()


def test_lost_bridge_reply_replays_through_edge_to_master_quality(tmp_path):
    now = bench.START.timestamp() + 3 * 60
    out = Outbox(tmp_path / "station", writer=True, now=lambda: now)
    try:
        out.append("bars", "/bridge/v1/bars", bench.packet(3), now)
        record, = out.read(1)
        recv = Receiver(BridgeConfig(symbol_map={bench.SYMBOL: bench.SYMBOL}), {bench.SYMBOL: bench.SPEC},
                        tmp_path / "live", tmp_path / "bridge-state.json", now=lambda: now)

        def forward(path, body, at):
            return recv.handle(path, body, now_override=at)

        def lose_reply(path, body, at):
            assert forward(path, body, at)[0] == 200
            raise Transient("synthetic lost reply")

        interrupted = Puller("synthetic", tmp_path / "mac", lose_reply, now=lambda: now)
        try:
            with pytest.raises(Transient):
                interrupted.handle(record)
            assert interrupted.cursor["seq"] == 0 and interrupted.mirror.last_seq == 1
        finally:
            interrupted.close()

        resumed = Puller("synthetic", tmp_path / "mac", forward, now=lambda: now)
        try:
            assert resumed.handle(record)
            assert not resumed.handle(record)
            assert out.ack(resumed.cursor["seq"]) == 1
        finally:
            resumed.close()
    finally:
        out.close()

    policy = validate(dict(load_policy(POLICY_PATH), priority=["synthetic"], source_digits={},
                           start_utc=bench.START.isoformat(), serve_as_source="synthetic"))
    master = MasterStore(tmp_path / "master")
    builder = MasterBuilder(recv.store, master, {bench.SYMBOL: bench.SPEC}, policy)
    builder.advance(bench.SYMBOL, now=pd.Timestamp(now + 4, unit="s", tz="UTC"))
    published = master.read(bench.SYMBOL)
    assert published["source"].tolist() == ["synthetic"] * 3
    assert published["bid_close"].tolist() == [1.1] * 3
    assert master.verify_chain(bench.SYMBOL)["ok"]
    report = quality.year_stats(published, bench.SPEC, 1)
    assert (report["rows"], report["duplicates"], report["gaps"]) == (3, 0, 0)


def test_data_enospc_preserves_published_year_and_retry_appends(tmp_path, monkeypatch):
    original = bench.bars(4)[store.M1_COLS]
    store.merge_write(tmp_path, bench.SYMBOL, original.iloc[:2])
    path = store.m1_dir(tmp_path, bench.SYMBOL) / "2021.parquet"
    before = path.read_bytes()

    def disk_full(frame, dest, **kwargs):
        if hasattr(dest, "write"):
            dest.write(b"incomplete parquet")
        else:
            Path(dest).write_bytes(b"incomplete parquet")
        raise OSError(errno.ENOSPC, "synthetic full disk")

    with monkeypatch.context() as fault:
        fault.setattr(pd.DataFrame, "to_parquet", disk_full)
        with pytest.raises(OSError) as exc:
            store.merge_write(tmp_path, bench.SYMBOL, original.iloc[2:])
        assert exc.value.errno == errno.ENOSPC
    assert path.read_bytes() == before
    store.merge_write(tmp_path, bench.SYMBOL, original.iloc[2:])
    pd.testing.assert_frame_equal(store.read_m1(tmp_path, bench.SYMBOL), store.normalize(original))


def test_screen_refuses_nonfinite_value_and_seeded_rerun_is_reproducible():
    values = [0.5, -0.5, 1.5, 2.5]
    args = {"confidence": .95, "replicates": 250, "seed": 5}
    baseline = bootstrap_bound(values, **args)
    with pytest.raises(ValueError, match="finite"):
        bootstrap_bound([*values, np.nan], **args)
    assert bootstrap_bound(values, **args) == baseline


def test_regime_refuses_duplicate_minutes():
    frame = bench.bars(12, start=pd.Timestamp("2020-02-04T22:00:00Z"))[store.M1_COLS]
    config = {"scope": {"label_interval": {"start": "2015-01-01", "end_exclusive": "2021-01-01"}},
              "calendar": {"sessions": {bench.SYMBOL: bench.SESSION}}}
    with pytest.raises(ValueError, match="duplicate M1 timestamp"):
        build_labels(pd.concat([frame, frame.head(1)]), "M15", config, symbol=bench.SYMBOL)


def test_bad_inbox_file_is_local_to_that_file(tmp_path):
    corrupt = tmp_path / "broken.docx"
    corrupt.write_bytes(b"incomplete attachment")
    valid = tmp_path / "idea.md"
    valid.write_text("FX视频研究想法人工交接包\n单个想法 I1 合成規則", encoding="utf-8")
    assert parse_file(corrupt)["error"]
    item = parse_file(valid)
    assert item["error"] is None and item["packet"]["ideas"][0]["id"] == "I1"


def test_generation_failed_replace_preserves_previous_state_until_retry(tmp_path, monkeypatch):
    task = state.create(tmp_path, code="fixture", text="合成規則", symbol=bench.SYMBOL, tf_hint="M5",
                        auto_freeze=False, filename="idea.md")
    initial = (task / state.STATE_NAME).read_bytes()

    def fail_replace(*args):
        raise OSError(errno.ENOSPC, "synthetic full disk")

    with monkeypatch.context() as fault:
        fault.setattr(state.os, "replace", fail_replace)
        with pytest.raises(OSError):
            state.update(task, state="queued")
    assert (task / state.STATE_NAME).read_bytes() == initial
    assert state.update(task, state="queued")["state"] == state.read(task)["state"] == "queued"


def test_operations_reports_incomplete_pull_and_recovers_view(tmp_path):
    raw = {"pull": {"state": "partial", "steps": [{"id": "example", "state": "partial"}]}}
    assert present_snapshot(raw, root=tmp_path)["manager_digest"]["pull"]["level"] == "attention"
    raw["pull"] = {"state": "success", "steps": [
        {"id": name, "state": "success", "result": {"state": "success"}}
        for name in ("fxcm_demo02", "fxcm_real03", "cot_poll", "home_sync")]}
    assert present_snapshot(raw, root=tmp_path)["manager_digest"]["pull"]["level"] == "normal"


def test_execution_replay_detects_wrong_decision_without_writing(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    inp = bench.execution_input()
    inp["market"]["recv_ns"] -= 600_000_000_000
    refused = evaluate(inp)
    assert refused["reasons"] == ["market_stale"]
    journal = Journal(path)
    try:
        for decision in (refused, dict(refused, accepted=True, reasons=[])):
            journal.append(bench.START.timestamp(), "paper_decision", "synthetic", None,
                           {"inputs": inp, "decision": decision})
    finally:
        journal.close()
    before = path.read_bytes()
    result = replay_decisions(path)
    assert not result["ok"] and result["decisions"] == 2
    assert [row["id"] for row in result["mismatches"]] == [2]
    assert path.read_bytes() == before
