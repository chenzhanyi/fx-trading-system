"""One SQLite journal per pipeline. A poll commits quotes and all ledger changes together."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pandas as pd

from ..backtest.ledger import _jsonable
from .execution import BAR_COLUMNS, bar_row


def encode(value):
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True)


# Minute ranges passed over because the receiver had confirmed the broker never quoted them
# ("source_empty"). Added after the first ledgers were written: old ledgers get the table on their
# first skip (CREATE TABLE IF NOT EXISTS inside that commit) and read as "no skips" until then.
SKIPS_DDL = ("CREATE TABLE IF NOT EXISTS skips (start INTEGER PRIMARY KEY, end INTEGER NOT NULL, "
             "row TEXT NOT NULL)")


class Journal:
    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "ledger.sqlite3"

    @contextmanager
    def connect(self, *, write=False):
        uri = self.path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            yield db

    def create(self, config, strategy_bytes: bytes):
        self.directory.mkdir(parents=True, exist_ok=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE pipeline (id INTEGER PRIMARY KEY CHECK (id = 1), config TEXT NOT NULL,
                                       strategy BLOB NOT NULL, status TEXT NOT NULL);
                CREATE TABLE bars (time INTEGER PRIMARY KEY, row TEXT NOT NULL);
                CREATE TABLE ledger (kind TEXT NOT NULL, seq INTEGER NOT NULL, row TEXT NOT NULL,
                                     PRIMARY KEY (kind, seq));
            """)
            db.execute(SKIPS_DDL)
            db.execute("INSERT INTO pipeline VALUES (1, ?, ?, ?)",
                       (encode(config), strategy_bytes, encode({"state": "waiting", "as_of": None})))

    def info(self):
        with self.connect() as db:
            config, status = db.execute("SELECT config, status FROM pipeline WHERE id = 1").fetchone()
        return json.loads(config), json.loads(status)

    def strategy_bytes(self):
        with self.connect() as db:
            return db.execute("SELECT strategy FROM pipeline WHERE id = 1").fetchone()[0]

    @staticmethod
    def _market(db):
        rows = [json.loads(row) for (row,) in db.execute("SELECT row FROM bars ORDER BY time")]
        market = pd.DataFrame(rows, columns=BAR_COLUMNS)
        for name in ("time", "recv_time"):
            # Journal rows can mix second-precision broker-empty corrections
            # and fractional-second receiver timestamps. Pandas 3/4 no longer
            # reliably infers mixed ISO8601 precision without this explicit mode.
            market[name] = pd.to_datetime(market[name], utc=True, format="mixed").dt.as_unit("ns")
        return market

    def commit(self, market, status, ledgers, offsets, skips=()):
        with self.connect(write=True) as db:
            db.executemany("INSERT INTO bars VALUES (?, ?)",
                           ((row["time"].value, encode(bar_row(row))) for row in market.to_dict("records")))
            if skips:
                db.execute(SKIPS_DDL)
                db.executemany("INSERT INTO skips VALUES (?, ?, ?)",
                               ((pd.Timestamp(row["start"]).value, pd.Timestamp(row["end"]).value, encode(row))
                                for row in skips))
            for kind, items in ledgers.items():
                offset = offsets[kind]
                db.executemany("INSERT INTO ledger VALUES (?, ?, ?)",
                               ((kind, i, encode(row)) for i, row in enumerate(items[offset:], offset)))
            db.execute("UPDATE pipeline SET status = ? WHERE id = 1", (encode(status),))

    def set_status(self, status):
        with self.connect(write=True) as db:
            db.execute("UPDATE pipeline SET status = ? WHERE id = 1", (encode(status),))

    @staticmethod
    def _ledgers(db, limit):
        return {
            kind: [json.loads(row) for (row,) in reversed(db.execute(
                "SELECT row FROM ledger WHERE kind = ? ORDER BY seq DESC LIMIT ?", (kind, limit)).fetchall())]
            for kind in ("trades", "orders", "rejects")
        }

    @staticmethod
    def _skips(db, limit):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'skips'").fetchone() is None:
            return []
        return [json.loads(row) for (row,) in reversed(db.execute(
            "SELECT row FROM skips ORDER BY start DESC LIMIT ?", (limit,)).fetchall())]

    def read_snapshot(self, *, limit=50, replay=False):
        with self.connect() as db:
            db.execute("BEGIN")
            config, status = db.execute("SELECT config, status FROM pipeline WHERE id = 1").fetchone()
            out = {"config": json.loads(config), "status": json.loads(status), **self._ledgers(db, limit),
                   "skips": self._skips(db, limit)}
            if replay:
                out["market"] = self._market(db)
            return out
