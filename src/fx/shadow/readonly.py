"""Read committed shadow journal evidence without touching SQLite files in its directory."""
from __future__ import annotations

import json
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from .runner import ID_RE


class LedgerReadError(ValueError):
    """A selected pipeline has no readable, consistent journal snapshot."""


def pipeline_ids(shadow_root: Path) -> list[str]:
    root = Path(shadow_root)
    if root.is_symlink():
        raise LedgerReadError("影子目錄是符號連結")
    try:
        found = []
        for directory in root.iterdir():
            if not ID_RE.fullmatch(directory.name) or directory.is_symlink() or not directory.is_dir():
                continue
            path = directory / "ledger.sqlite3"
            if not path.is_symlink() and path.is_file():
                found.append(directory.name)
        return sorted(found)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise LedgerReadError("無法列出影子管道") from exc


def utc_stamp(value) -> pd.Timestamp:
    """Require an explicit timezone. The report compares instants, including offset input."""
    if value is None or isinstance(value, (float, int)):
        raise ValueError("時間缺少時區")
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("時間缺少時區")
    return stamp.tz_convert("UTC")


def _signature(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise LedgerReadError("影子帳本檔案須為一般檔案")
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _read_rows(path, pipeline_id, reader, *, immutable):
    uri = path.resolve().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        saved = db.execute("SELECT config, status FROM pipeline WHERE id=1").fetchone()
        if saved is None:
            raise LedgerReadError("影子帳本缺少管道設定")
        config = json.loads(saved[0])
        if not isinstance(config, dict) or config.get("id", pipeline_id) != pipeline_id:
            raise LedgerReadError("影子帳本的管道代號不符")
        status = json.loads(saved[1])
        if not isinstance(status, dict):
            raise LedgerReadError("影子帳本的狀態無效")
        return reader(db, config, status)


def read_pipeline(shadow_root: Path, pipeline_id: str, *, include_trades: bool = False) -> dict:
    def summary(db, config, status):
        latest, = db.execute("SELECT max(time) FROM bars").fetchone()
        if latest is not None and type(latest) is not int:
            raise LedgerReadError("影子帳本的行情時間無效")
        trades = []
        if include_trades:
            trades = [json.loads(row) for row, in db.execute(
                "SELECT row FROM ledger WHERE kind='trades' ORDER BY seq")]
        return {
            "id": pipeline_id,
            "start": utc_stamp(config["start"]).isoformat() if config.get("start") is not None else None,
            "latest_bar": pd.Timestamp(latest, unit="ns", tz="UTC").isoformat() if latest is not None else None,
            "symbol": config.get("symbol"),
            "state": status.get("state"),
            "trades": trades,
        }
    return read_committed(shadow_root, pipeline_id, summary)


def read_committed(shadow_root: Path, pipeline_id: str, reader) -> dict:
    """Read one SQLite snapshot. bars.time is the UTC opening instant of the recorded minute.

    Without a WAL, immutable mode avoids creating -wal and -shm for idle WAL databases.
    With committed WAL frames, SQLite recovers a private main+WAL copy. Opening the
    original in mode=ro could still create or rewrite its shared-memory index.
    """
    if not isinstance(pipeline_id, str) or not ID_RE.fullmatch(pipeline_id):
        raise LedgerReadError("影子管道代號無效")
    root = Path(shadow_root)
    directory = root / pipeline_id
    path = directory / "ledger.sqlite3"
    wal = path.with_name(path.name + "-wal")
    rollback = path.with_name(path.name + "-journal")
    try:
        for _ in range(2):
            if root.is_symlink() or directory.is_symlink():
                raise LedgerReadError("影子目錄是符號連結")
            before = _signature(path), _signature(wal), _signature(rollback)
            if before[0] is None:
                raise LedgerReadError("找不到影子帳本")
            if before[2] and before[2][-1]:
                raise LedgerReadError("影子帳本正在回復，請稍後重試")
            if before[1] and before[1][-1]:
                with TemporaryDirectory(prefix="fx-shadow-read-") as work:
                    replica = Path(work) / path.name
                    shutil.copyfile(path, replica)
                    shutil.copyfile(wal, replica.with_name(wal.name))
                    if before != (_signature(path), _signature(wal), _signature(rollback)):
                        continue
                    return _read_rows(replica, pipeline_id, reader, immutable=False)
            result = _read_rows(path, pipeline_id, reader, immutable=True)
            if before == (_signature(path), _signature(wal), _signature(rollback)):
                return result
        raise LedgerReadError("讀取期間影子帳本有更新，請稍後重試")
    except LedgerReadError:
        raise
    except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError) as exc:
        raise LedgerReadError("無法讀取影子帳本") from exc
