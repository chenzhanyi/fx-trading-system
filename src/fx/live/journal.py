"""下單網關帳本：SQLite，只追加（觸發器禁止 UPDATE / DELETE）。

每一個會改變網關狀態的事件先寫進這裡（commit + fsync），再生效；網關重啟時按 id 順序重放全部事件即恢復狀態
（目標→計劃→指令→送達→回執→成交／平倉→對賬→凍結）。

meta 表另存 ``cid_salt``：每本帳本第一次打開時產生一次的隨機鹽，網關的指令 cid 把它算進去
（帳本重置後新指令的 cid 不會與 EA 已處理清單裡的舊 cid 撞上）。已發出的指令的 cid 照記在帳本裡，不重算。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds")


class Journal:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at REAL NOT NULL, at_utc TEXT NOT NULL, kind TEXT NOT NULL,
                strategy TEXT, cid TEXT, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_cid ON events(cid);
            CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
                BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
                BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
        """)
        row = self.db.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
        if row is None:
            self.db.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        elif int(row[0]) != SCHEMA_VERSION:
            raise RuntimeError(f"帳本版本 {row[0]} 與程式 {SCHEMA_VERSION} 不符")
        self.db.execute("INSERT OR IGNORE INTO meta VALUES ('cid_salt', ?)", (secrets.token_hex(8),))
        self.cid_salt = self.db.execute("SELECT v FROM meta WHERE k='cid_salt'").fetchone()[0]

    def append(self, at: float, kind: str, strategy: str | None, cid: str | None, data: dict) -> int:
        text = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.lock:
            cur = self.db.execute("INSERT INTO events (at, at_utc, kind, strategy, cid, data) VALUES (?,?,?,?,?,?)",
                                  (at, iso(at), kind, strategy, cid, text))
            return int(cur.lastrowid)

    def events(self, *, kind: str | None = None, strategy: str | None = None, cid: str | None = None):
        q, args = "SELECT id, at, kind, strategy, cid, data FROM events", []
        cond = []
        for col, val in (("kind", kind), ("strategy", strategy), ("cid", cid)):
            if val is not None:
                cond.append(f"{col}=?")
                args.append(val)
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY id"
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        for i, at, k, s, c, d in rows:
            yield {"id": i, "at": at, "kind": k, "strategy": s, "cid": c, "data": json.loads(d)}

    def events_after(self, after_id: int, limit: int = 500) -> list[dict]:
        """id 大於 after_id 的事件（按 id，最多 limit 筆）：工作站把帳本增量送回總台用。"""
        with self.lock:
            rows = self.db.execute("SELECT id, at, kind, strategy, cid, data FROM events WHERE id > ? ORDER BY id "
                                   "LIMIT ?", (int(after_id), int(limit))).fetchall()
        return [{"id": i, "at": at, "kind": k, "strategy": s, "cid": c, "data": json.loads(d)}
                for i, at, k, s, c, d in rows]

    def count(self, kind: str | None = None) -> int:
        with self.lock:
            if kind is None:
                return self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            return self.db.execute("SELECT COUNT(*) FROM events WHERE kind=?", (kind,)).fetchone()[0]

    def close(self):
        with self.lock:
            self.db.close()
