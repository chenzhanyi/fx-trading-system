"""E2 測試共用：一個真影子帳本（Mac）＋ 由它 seed 出的「工作站」帳本，增量經協定 v1 包成寄件匣記錄寫進鏡像。

全部在臨時目錄；不碰 data/ 真目錄。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from fx.backtest import CostModel, Sizing
from fx.bridge.livestore import LiveStore
from fx.data import config
from fx.edge import shadow_protocol as sp
from fx.edge.outbox import Outbox
from fx.shadow import edge_apply as ea
from fx.shadow.journal import Journal
from fx.shadow.runner import Pipeline, register

from test_bt_fills import m1
from test_shadow import frozen_strategy

START = pd.Timestamp("2024-07-10T10:02:00Z")


def stream(n=16, recv_shift=1):
    data = m1(n=n, start="2024-07-10T10:00:00")
    return data.rename(columns={"volume": "ticks"}).assign(
        backfill=False, recv_time=data["time"] + pd.Timedelta(minutes=recv_shift))


def dump(path: Path) -> dict:
    with sp.connect_ro(path) as db:
        return {"bars": db.execute("SELECT time, row FROM bars ORDER BY time").fetchall(),
                "ledger": db.execute("SELECT kind, seq, row FROM ledger ORDER BY kind, seq").fetchall(),
                "skips": db.execute("SELECT start, end, row FROM skips ORDER BY start").fetchall(),
                "status": sp.status_text(db), "counts": sp.counts(db)}


class World:
    def __init__(self, tmp: Path, *, name="p1", host="ws1", mac_until="2024-07-10T10:04:00Z", ws_recv_shift=1):
        self.tmp, self.name, self.host = Path(tmp), name, host
        self.root = self.tmp / "shadow"
        self.data_dir = self.tmp / "edge"
        strategy = frozen_strategy(self.tmp)
        self.journal = register(self.root, name, strategy, "sim", symbols={"EURUSD": config.symbol("EURUSD")},
                                cost=CostModel(), sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                                warmup_days=1, now=START, simulated=True)
        self.live = LiveStore(self.tmp / "live")
        self.live.write("sim", "EURUSD", stream())
        Pipeline(self.journal, self.live).tick(now=mac_until)
        self.ws_live = LiveStore(self.tmp / "ws-live")
        self.ws_live.write("sim", "EURUSD", stream(recv_shift=ws_recv_shift))
        self.ws_dir = self.tmp / "ws" / name
        ea.snapshot_ledger(self.journal.path, self.ws_dir / "ledger.sqlite3")
        self.ws = Journal(self.ws_dir)
        self.ws_pipeline = None
        with sp.connect_ro(self.ws.path) as db:
            self.published = sp.counts(db)
        self.outbox = Outbox(self.data_dir / host / "outbox", writer=True)
        self.t = 1_765_274_400.0

    # 工作站
    def advance_ws(self, now):
        if self.ws_pipeline is None:
            self.ws_pipeline = Pipeline(self.ws, self.ws_live)
        self.ws_pipeline.tick(now=now)

    def bodies(self, **kw):
        """上次發佈之後的增量 → 協定 v1 分片（並記住發佈到哪裡）。"""
        base = dict(self.published)
        delta = sp.snapshot_delta(self.ws.path, base)
        bodies = sp.commit_bodies(self.name, base, delta, **kw)
        self.published = delta["counts"]
        return bodies

    def status_body(self):
        with sp.connect_ro(self.ws.path) as db:
            return sp.status_body(self.name, sp.counts(db), sp.identity(db), sp.status_text(db))

    def emit(self, bodies, kind=sp.KIND_COMMIT, path=None):
        recs = []
        for body in bodies:
            recs.append(self.outbox.append(kind, path or self.name, body, self.t))
            self.t += 1
        return recs

    def noise(self, n=1):
        return [self.outbox.append("heartbeat", "/bridge/v1/heartbeat", b"{}", self._tick()) for _ in range(n)]

    def _tick(self):
        self.t += 1
        return self.t

    # Mac
    def register(self, phase, since="2026-12-14T00:00:00Z"):
        ea.update_registry(self.root, lambda reg: {**reg, self.name: {"host": self.host, "phase": phase,
                                                                       "since": since}})

    def parallel_target(self) -> Path:
        path = ea.parallel_dir(self.data_dir, self.host, self.name) / "ledger.sqlite3"
        if not path.exists():
            ea.snapshot_ledger(self.journal.path, path)
        return path

    def applier(self, **kw):
        return ea.EdgeApplier(self.root, self.data_dir, **kw)

    def alarms(self):
        return ea.read_alarms(self.data_dir / self.host)

    def cursor(self):
        path = self.data_dir / self.host / ea.CURSOR_FILE
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"seq": 0}


def tamper_ledger_row(path: Path, kind="trades", seq=None, field="lots", value=0.7):
    with closing(sqlite3.connect(path)) as db, db:
        if seq is None:
            seq = db.execute("SELECT MAX(seq) FROM ledger WHERE kind = ?", (kind,)).fetchone()[0]
        row = json.loads(db.execute("SELECT row FROM ledger WHERE kind = ? AND seq = ?", (kind, seq)).fetchone()[0])
        row[field] = value
        from fx.shadow.journal import encode
        db.execute("UPDATE ledger SET row = ? WHERE kind = ? AND seq = ?", (encode(row), kind, seq))
