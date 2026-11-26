"""Durable, append-only storage for the independent portfolio simulation account."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
CREATE TABLE IF NOT EXISTS account_events(
 id INTEGER PRIMARY KEY, at_ns INTEGER NOT NULL, kind TEXT NOT NULL,
 payload TEXT NOT NULL, input_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations(
 id INTEGER PRIMARY KEY, at_ns INTEGER NOT NULL, channel TEXT NOT NULL,
 kind TEXT NOT NULL, payload TEXT NOT NULL, input_hash TEXT NOT NULL,
 UNIQUE(at_ns,channel,kind));
CREATE TABLE IF NOT EXISTS signals(
 channel TEXT NOT NULL, signal_id TEXT NOT NULL, event_ns INTEGER NOT NULL,
 payload TEXT NOT NULL, PRIMARY KEY(channel,signal_id));
CREATE TABLE IF NOT EXISTS market_bars(
 channel TEXT NOT NULL, close_ns INTEGER NOT NULL, recv_ns INTEGER,
 payload TEXT NOT NULL, input_hash TEXT NOT NULL,
 PRIMARY KEY(channel,close_ns));
CREATE TABLE IF NOT EXISTS reservations(
 decision_id TEXT PRIMARY KEY, channel TEXT NOT NULL, signal_id TEXT NOT NULL,
 state TEXT NOT NULL, payload TEXT NOT NULL, created_ns INTEGER NOT NULL,
 UNIQUE(channel,signal_id));
CREATE TABLE IF NOT EXISTS decisions(
 decision_id TEXT PRIMARY KEY, channel TEXT NOT NULL, signal_id TEXT NOT NULL,
 event_ns INTEGER NOT NULL, config_hash TEXT NOT NULL, input_hash TEXT NOT NULL,
 pre_risk TEXT NOT NULL, post_risk TEXT NOT NULL, first_reason TEXT,
 reasons TEXT NOT NULL, phase TEXT NOT NULL, payload TEXT NOT NULL,
 UNIQUE(channel,signal_id));
CREATE TABLE IF NOT EXISTS fills(
 fill_id TEXT PRIMARY KEY, channel TEXT NOT NULL, trade_id TEXT NOT NULL,
 decision_id TEXT, event_ns INTEGER NOT NULL, kind TEXT NOT NULL,
 payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cursors(channel TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


class Store:
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.executescript(SCHEMA)
            row = db.execute("SELECT value FROM state WHERE key='account_id'").fetchone()
            if row is None:
                db.execute("INSERT INTO state VALUES ('account_id',?)", (encode("portfolio-1"),))

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def read(self):
        db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        try:
            db.execute("BEGIN")
            return {
                "state": dict(db.execute("SELECT key,value FROM state")),
                "cursors": dict(db.execute("SELECT channel,value FROM cursors")),
                "decisions": db.execute("SELECT decision_id,channel,signal_id,event_ns,phase,first_reason,reasons,payload,config_hash,input_hash FROM decisions ORDER BY event_ns,channel,signal_id").fetchall(),
                "fills": db.execute("SELECT fill_id,channel,trade_id,event_ns,kind,payload FROM fills ORDER BY event_ns,fill_id").fetchall(),
                "reservations": db.execute("SELECT r.decision_id,r.channel,r.signal_id,r.state,r.payload FROM reservations r JOIN decisions d USING(decision_id) ORDER BY d.event_ns,r.channel,r.signal_id").fetchall(),
            }
        finally:
            db.close()


__all__ = ["Store", "encode"]
