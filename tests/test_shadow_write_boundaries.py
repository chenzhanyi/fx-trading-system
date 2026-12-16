"""A SIGKILL at each ledger statement, commit and side-file publication boundary.

The worker uses a synthetic pipeline under the test's temporary directory. SQLite's
trace callback fires for each actual row of an executemany, before SQLite executes it.
"""
from __future__ import annotations

import builtins
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from fx.backtest import CostModel, Sizing
from fx.bridge.livestore import LiveStore
from fx.bridge.receiver import STATE_VERSION
from fx.data import config
from fx.edge import shadow_protocol as protocol
from fx.edge.outbox import Outbox
from fx.shadow import edge_apply, ledger_writes
from fx.shadow.feed import ContinuousLiveStore
from fx.shadow.journal import Journal
from fx.shadow.runner import BrokerEmpty, Pipeline, journals, reconcile, register
from fx.stratgen.sheet import file_sha256

from conftest import make_m1
from test_shadow import frozen_strategy


START = pd.Timestamp("2021-06-15T10:00:00Z")
END = START + pd.Timedelta(minutes=12)
PRIMARY, BACKUP, NAME, HOST = "synthetic-primary", "synthetic-backup", "crash-fixture", "lab"
ROUTES = {"EURUSD": {"enabled": True, "mode": "failover", "primary": PRIMARY,
                     "backup": BACKUP, "grace_seconds": 0, "only_local": True}}
STRATEGY = """from fx.backtest import Close, Open, PlaceOrder

DEFAULTS = {}

class Strategy:
    def __init__(self):
        self.n = 0

    def on_bar(self, ctx):
        self.n += 1
        if self.n in (1, 2):
            return Open("long", stop=1.0)
        if self.n in (3, 5):
            return Close("exit")
        if self.n == 4:
            return PlaceOrder("stop", "long", price=1.3, stop=1.0, expire_bars=1)
        if self.n == 7:
            return Open("short", stop=1.3)
"""


def _journal(project):
    return Journal(project / "shadow" / NAME)


def _register(project):
    return register(project / "shadow", NAME, project / "shadow_fixture", PRIMARY,
                    symbols={"EURUSD": config.symbol("EURUSD")}, cost=CostModel(),
                    sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                    warmup_days=0, simulated=True, now=START)


def _tick(project, now):
    feed = ContinuousLiveStore(LiveStore(project / "live"), {"EURUSD": config.symbol("EURUSD")}, ROUTES)
    pipeline = Pipeline(_journal(project), feed, broker_empty=BrokerEmpty(project / "receiver.json"))
    try:
        pipeline.tick(now=now)
    finally:
        pipeline.close()


def _rows(project):
    with _journal(project).connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: db.execute(f"SELECT * FROM {name} ORDER BY {order}").fetchall()
                for name, order in (("pipeline", "id"), ("bars", "time"), ("ledger", "kind, seq"), ("skips", "start"))
                if name in tables}


def _events(project):
    path = _journal(project).directory / "feed_switches.jsonl"
    return path.read_bytes() if path.exists() else b""


def _apply(project):
    registry = {NAME: {"host": HOST, "phase": "edge", "since": START.isoformat()}}
    applier = edge_apply.EdgeApplier(project / "shadow", project / "mirror")
    applier.run_once(registry)
    assert not edge_apply.read_alarms(project / "mirror" / HOST)
    assert not applier._errors


@pytest.fixture(scope="module")
def scenarios(tmp_path_factory):
    root = tmp_path_factory.mktemp("shadow-boundaries")
    genesis = root / "genesis"
    genesis.mkdir()
    strategy = frozen_strategy(genesis)
    code = strategy / "strategy.py"
    code.write_text(STRATEGY, encoding="utf-8")
    freeze = strategy / "凍結.json"
    frozen = json.loads(freeze.read_text(encoding="utf-8"))
    frozen["current"].update(frozen_at=START.isoformat(), code_sha256=file_sha256(code))
    freeze.write_text(json.dumps(frozen), encoding="utf-8")

    seed = shutil.copytree(genesis, root / "seed")
    _register(seed)
    missing = {4, 8}
    ranges = [[int(START.timestamp()) + m * 60, int(START.timestamp()) + (m + 1) * 60] for m in sorted(missing)]
    sources = {s: {"symbols": {"EURUSD": {"source_empty": ranges}}} for s in (PRIMARY, BACKUP)}
    (seed / "receiver.json").write_text(json.dumps({"version": STATE_VERSION, "sources": sources}))
    times = pd.date_range(START, periods=12, freq="min")
    quotes = make_m1(times)
    quotes = quotes.rename(columns={"volume": "ticks"}).assign(backfill=False, recv_time=times + pd.Timedelta(minutes=1))
    backup_minutes = {2, 5}
    primary_minutes = set(range(12)) - backup_minutes - missing
    for source, minutes in ((PRIMARY, primary_minutes), (BACKUP, backup_minutes)):
        LiveStore(seed / "live").write(source, "EURUSD", quotes.iloc[sorted(minutes)])
    _tick(seed, START + pd.Timedelta(minutes=1))
    with _journal(seed).connect(write=True) as db:
        db.execute("DROP TABLE skips")  # schema of ledgers created before broker-empty support
    control = shutil.copytree(seed, root / "control")
    _tick(control, END)
    expected = _rows(control)
    assert len(expected["bars"]) == 10 and len(expected["skips"]) == 2
    assert Counter(row[0] for row in expected["ledger"]) == {"trades": 1, "orders": 1, "rejects": 2}
    assert len(_events(control).splitlines()) == 4 and reconcile(_journal(control))["passed"]

    source = _journal(control)
    baseline = edge_apply.published_for(_journal(seed).path)["base"]
    delta = protocol.snapshot_delta(source.path, baseline)
    bodies = protocol.commit_bodies(NAME, baseline, delta, max_bars=2)
    with closing(Outbox(seed / "mirror" / HOST / "outbox", writer=True)) as outbox:
        for body in bodies:
            last = outbox.append(protocol.KIND_COMMIT, NAME, body, END.timestamp())
    return genesis, seed, control, last


def _sql_boundary(sql):
    statement = sql.strip()
    for prefix, tag in (("INSERT INTO bars", "bar"), ("CREATE TABLE IF NOT EXISTS skips", "skips-ddl"),
                        ("INSERT INTO skips", "skip"), ("UPDATE pipeline SET status", "status"),
                        ("PRAGMA journal_mode = WAL", "wal-mode"), ("CREATE TABLE pipeline", "pipeline-ddl"),
                        ("CREATE TABLE bars", "bars-ddl"),
                        ("CREATE TABLE ledger", "ledger-ddl"), ("INSERT INTO pipeline", "genesis-row"),
                        ("COMMIT", "commit")):
        if statement.startswith(prefix):
            return tag
    if statement.startswith("INSERT INTO ledger"):
        return statement.split("'")[1]  # kind in SQLite's expanded INSERT
    return None


def _killed_worker(project: Path, operation: str, point: str):
    """Install observers on real SQLite writes, file publication and the switch-log stream."""
    counts = Counter()

    def hit(tag):
        counts[tag] += 1
        if f"{tag}-{counts[tag]}" == point:
            os.kill(os.getpid(), signal.SIGKILL)

    def observe(sql):
        if tag := _sql_boundary(sql):
            hit(tag)

    real_connect, real_sqlite = Journal.connect, sqlite3.connect

    @contextmanager
    def connect(journal, *, write=False):
        with real_connect(journal, write=write) as db:
            if write:
                db.set_trace_callback(observe)
            yield db
        if write:
            hit("committed")

    def sqlite_connect(database, *args, **kwargs):
        db = real_sqlite(database, *args, **kwargs)
        if operation == "register" and Path(database).name == "ledger.sqlite3":
            db.set_trace_callback(observe)
        return db

    real_open, real_replace, real_rename, real_unlink = Path.open, os.replace, Path.rename, Path.unlink
    real_builtin_open = builtins.open

    @contextmanager
    def observed_stream(stream, file_tag):
        with stream:
            class Stream:
                def write(self, value):
                    if file_tag == "audit":
                        hit("before-audit-line")
                    partial = {"audit": "partial-audit", "switch-temp": "partial-stage", "cursor-temp": "partial-cursor"}
                    if file_tag in partial and point == partial[file_tag] + "-1":
                        stream.write(value[:max(1, len(value) // 2)])
                        stream.flush()
                        os.fsync(stream.fileno())
                        hit(partial[file_tag])
                    if file_tag == "switch-log" and point == "partial-log-1":
                        # A complete line followed by half a second line reaches disk.
                        if counts["switch-line"] == 1:
                            stream.write(value[:len(value) // 2])
                            stream.flush()
                            os.fsync(stream.fileno())
                            hit("partial-log")
                    result = stream.write(value)
                    if file_tag == "switch-log":
                        stream.flush()
                        hit("switch-line")
                    return result

                def __getattr__(self, key):
                    return getattr(stream, key)

            yield Stream()
        hit(file_tag + "-closed")

    def open_path(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if path.name == "writes.jsonl" and mode == "a":
            return observed_stream(stream, "audit")
        if path.name == "feed_switches.jsonl" and mode == "a+b":
            return observed_stream(stream, "switch-log")
        if path.name == "feed_switches.pending.tmp" and mode == "w":
            return observed_stream(stream, "switch-temp")
        return stream

    def builtin_open(path, mode="r", *args, **kwargs):
        stream = real_builtin_open(path, mode, *args, **kwargs)
        if mode == "wb" and isinstance(path, Path) and path.name.startswith("." + edge_apply.CURSOR_FILE + "."):
            return observed_stream(stream, "cursor-temp")
        return stream

    def replace(source, target, *args, **kwargs):
        name = Path(target).name
        tag = {edge_apply.CURSOR_FILE: "cursor", "feed_switches.pending.json": "switch-stage"}.get(name)
        if tag:
            hit("before-" + tag)
        result = real_replace(source, target, *args, **kwargs)
        if tag:
            hit("after-" + tag)
        return result

    def rename(path, target):
        if operation == "register" and path.name == NAME:
            hit("before-genesis-publish")
            result = real_rename(path, target)
            hit("after-genesis-publish")
            return result
        return real_rename(path, target)

    def unlink(path, *args, **kwargs):
        result = real_unlink(path, *args, **kwargs)
        if path.name == "feed_switches.pending.json":
            hit("stage-removed")
        return result

    with (
        patch.object(Journal, "connect", connect), patch.object(sqlite3, "connect", sqlite_connect),
        patch.object(Path, "open", open_path), patch.object(Path, "rename", rename),
        patch.object(Path, "unlink", unlink), patch.object(os, "replace", replace),
        patch.object(builtins, "open", builtin_open),
    ):
        if operation == "register":
            _register(project)
        elif operation == "protected":
            name = ledger_writes.PROTECTED_PIPELINES[0]
            with ledger_writes.record_writes(project, project / "shadow", [name], owner="fixture",
                                            lease_id="synthetic-lease", kind="tick"):
                Journal(project / "shadow" / name).set_status({"state": "committed"})
        elif operation == "apply":
            _apply(project)
        else:
            _tick(project, END if operation == "tick" else END + pd.Timedelta(minutes=10))
    raise AssertionError(f"{operation}/{point} did not fire; observed {dict(counts)}")


def _kill(project, mode, point):
    src = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, PYTHONPATH=str(src))
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(project), mode, point],
                            cwd=project, env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == -signal.SIGKILL, result.stderr


# All nine new bars, both gap records and every kind/sequence added in this poll.
SQL_POINTS = [
    *(f"bar-{i}" for i in range(1, 10)), "skips-ddl-1", "skip-1", "skip-2",
    "trades-1", "orders-1", "rejects-1", "rejects-2", "status-1", "commit-1", "committed-1",
]
CURSOR_POINTS = ["partial-cursor-1", "before-cursor-1", "after-cursor-1"]
SWITCH_POINTS = [
    "partial-stage-1", "switch-temp-closed-1", "before-switch-stage-1", "after-switch-stage-1",
    "switch-line-1", "partial-log-1", "switch-line-2", "switch-line-3", "switch-line-4",
    "switch-log-closed-1", "stage-removed-1",
]


@pytest.mark.parametrize(("mode", "point"), [
    *(("tick", p) for p in SQL_POINTS + SWITCH_POINTS),
    *(("apply", p) for p in SQL_POINTS + CURSOR_POINTS),
])
def test_kill_each_poll_and_mirror_boundary(tmp_path, scenarios, mode, point):
    _, seed, control, last = scenarios
    project = shutil.copytree(seed, tmp_path / "project")
    before, after = _rows(project), _rows(control)
    _kill(project, mode, point)
    committed = point.startswith("switch-line-") or point in {
        "committed-1", "partial-log-1", "switch-log-closed-1", "stage-removed-1", *CURSOR_POINTS,
    }
    assert _rows(project) == (after if committed else before)
    if mode == "tick":
        for _ in range(2):
            _tick(project, END)
            assert _rows(project) == after
            assert _events(project) == _events(control)
            assert not (_journal(project).directory / "feed_switches.pending.json").exists()
    else:
        cursor = project / "mirror" / HOST / edge_apply.CURSOR_FILE
        assert cursor.exists() == (point == "after-cursor-1")
        for _ in range(2):
            _apply(project)
            assert _rows(project) == after
            pos = json.loads(cursor.read_bytes())
            assert (pos["seq"], pos["h"]) == (last["seq"], last["h"])
    assert reconcile(_journal(project))["passed"]


@pytest.mark.parametrize(("mode", "point"), [
    *(("status-only", p) for p in ("status-1", "commit-1", "committed-1")),
    *(("apply", p) for p in ["status-1", "commit-1", "committed-1", *CURSOR_POINTS]),
])
def test_kill_status_only_writes(tmp_path, scenarios, mode, point):
    _, _, control, _ = scenarios
    project = shutil.copytree(control, tmp_path / "project")
    before = _rows(project)
    now = END + pd.Timedelta(minutes=10)
    _tick(project, now)
    after = _rows(project)
    assert after != before
    victim = shutil.copytree(control, tmp_path / "victim")
    if mode == "apply":
        with _journal(project).connect() as db:
            body = protocol.status_body(NAME, protocol.counts(db), protocol.identity(db), protocol.status_text(db))
        with closing(Outbox(victim / "mirror" / HOST / "outbox", writer=True)) as outbox:
            last = outbox.append(protocol.KIND_STATUS, NAME, body, now.timestamp())
    _kill(victim, mode, point)
    assert _rows(victim) == (after if point in ["committed-1", *CURSOR_POINTS] else before)
    for _ in range(2):
        if mode == "status-only":
            _tick(victim, now)
        else:
            _apply(victim)
            cursor = json.loads((victim / "mirror" / HOST / edge_apply.CURSOR_FILE).read_bytes())
            assert (cursor["seq"], cursor["h"]) == (last["seq"], last["h"])
        assert _rows(victim) == after


@pytest.mark.parametrize("point", ["wal-mode-1", "pipeline-ddl-1", "bars-ddl-1", "ledger-ddl-1", "skips-ddl-1",
                                   "genesis-row-1", "commit-1", "before-genesis-publish-1",
                                   "after-genesis-publish-1"])
def test_kill_registration_publishes_only_a_complete_genesis(tmp_path, scenarios, point):
    genesis = scenarios[0]
    project = shutil.copytree(genesis, tmp_path / "project")
    control = shutil.copytree(genesis, tmp_path / "control")
    _register(control)
    _kill(project, "register", point)
    visible = [item.directory.name for item in journals(project / "shadow")]
    assert visible == ([NAME] if point == "after-genesis-publish-1" else [])
    if not visible:
        _register(project)
    assert _rows(project) == _rows(control)


@pytest.mark.parametrize("point", ["before-audit-line-1", "partial-audit-1", "audit-closed-1"])
def test_protected_ledger_requires_complete_write_evidence(tmp_path, point):
    name = ledger_writes.PROTECTED_PIPELINES[0]
    journal = Journal(tmp_path / "shadow" / name)
    journal.create({"id": name}, b"synthetic strategy")
    before = ledger_writes.ledger_state(journal.directory)
    _kill(tmp_path, "protected", point)
    assert journal.info()[1] == {"state": "committed"}
    after = ledger_writes.ledger_state(journal.directory)
    assert before != after
    path = ledger_writes.journal_path(tmp_path)
    if point == "partial-audit-1":
        with pytest.raises(ledger_writes.JournalCorrupt, match="partial line"):
            ledger_writes.read_journal(path)
    else:
        entries = ledger_writes.read_journal(path)
        proof = ledger_writes.verify_transition(entries, name, before, START.isoformat(), after)
        assert proof["ok"] == (point == "audit-closed-1")


if __name__ == "__main__":
    _killed_worker(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
