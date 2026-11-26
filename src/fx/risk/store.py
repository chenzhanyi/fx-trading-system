"""Durable, append-only storage for the independent portfolio simulation account."""
from __future__ import annotations

import json
import os
import sqlite3
import shutil
from tempfile import TemporaryDirectory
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


SHADOW_TABLES = {"pipeline", "bars", "ledger"}


def validate_database_path(path, protected_roots=(), *, inspect_schema=True):
    """Reject protected SQLite files before opening any writable connection."""
    raw = Path(path).expanduser()
    if raw.name == "ledger.sqlite3":
        raise ValueError("組合帳戶資料庫不可使用影子賬本檔名 ledger.sqlite3")
    resolved = raw.parent.resolve() / raw.name
    if raw.is_symlink() or resolved.is_symlink():
        raise ValueError("組合帳戶資料庫不可為符號連結")
    resolved = resolved.resolve()
    roots = set(protected_roots or ())
    # Store is also used directly outside the CLI. Protect the configured and
    # environment-selected roots from the tracked settings.yaml in that case.
    try:
        from ..data import config as data_config
        settings = data_config.settings()
        configured = Path((settings.get("shadow") or {}).get("directory", "data/shadow"))
        roots.add(configured if configured.is_absolute() else data_config.ROOT / configured)
        selected = Path(os.environ.get("FX_SHADOW_DIR") or configured)
        roots.add(selected if selected.is_absolute() else data_config.ROOT / selected)
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError("無法核驗設定的影子賬本路徑，拒絕開啟組合帳戶資料庫") from exc
    for root in roots:
        protected = Path(root).expanduser().resolve()
        if resolved == protected or resolved.is_relative_to(protected):
            raise ValueError("組合帳戶資料庫不可位於設定的影子賬本目錄內")
    if inspect_schema and resolved.exists():
        if not resolved.is_file():
            raise ValueError("組合帳戶資料庫路徑不是一般檔案")
        try:
            wal = Path(str(resolved) + "-wal")
            def signature(file_path):
                try:
                    stat = file_path.stat()
                    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)
                except FileNotFoundError:
                    return None
            source_signature = (signature(resolved), signature(wal))
            if wal.exists() and wal.stat().st_size:
                # SQLite may rewrite -shm on a read-only open. Inspect a private
                # byte-for-byte snapshot of main+WAL instead, excluding SHM.
                with TemporaryDirectory(prefix="fx-risk-schema-") as temp:
                    snapshot = Path(temp) / resolved.name
                    shutil.copyfile(resolved, snapshot)
                    shutil.copyfile(wal, Path(str(snapshot) + "-wal"))
                    db = sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)
                    try:
                        tables = {str(row[0]).casefold() for row in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'")}
                    finally:
                        db.close()
            else:
                db = sqlite3.connect(resolved.as_uri() + "?mode=ro&immutable=1", uri=True)
                try:
                    tables = {str(row[0]).casefold() for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                finally:
                    db.close()
            if (signature(resolved), signature(wal)) != source_signature:
                raise ValueError("策略影子賬本在安全核驗期間有變動，拒絕開啟")
        except sqlite3.Error as exc:
            raise ValueError("組合帳戶資料庫不是可讀取的 SQLite 檔案") from exc
        if tables.intersection(SHADOW_TABLES):
            raise ValueError("拒絕把策略影子賬本當作組合帳戶資料庫")
    return resolved


class Store:
    def __init__(self, path, *, protected_roots=()):
        self.path = validate_database_path(path, protected_roots)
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

    @staticmethod
    def read_snapshot(db):
        return {
            "state": dict(db.execute("SELECT key,value FROM state")),
            "cursors": dict(db.execute("SELECT channel,value FROM cursors")),
            "decisions": db.execute("SELECT decision_id,channel,signal_id,event_ns,phase,first_reason,reasons,payload,config_hash,input_hash FROM decisions ORDER BY event_ns,channel,signal_id").fetchall(),
            "fills": db.execute("SELECT fill_id,channel,trade_id,event_ns,kind,payload FROM fills ORDER BY event_ns,fill_id").fetchall(),
            "reservations": db.execute("SELECT r.decision_id,r.channel,r.signal_id,r.state,r.payload FROM reservations r JOIN decisions d USING(decision_id) ORDER BY d.event_ns,r.channel,r.signal_id").fetchall(),
        }

    def read(self):
        from contextlib import closing
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            return self.read_snapshot(db)


__all__ = ["Store", "encode", "validate_database_path"]
