"""Describe the sources of admitted shadow minutes without replaying prices or trades."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
from pathlib import Path

import pandas as pd

from ..bridge.livestore import SOURCE_RE
from .readonly import LedgerReadError, _signature, read_committed, utc_stamp
from .runner import ID_RE

MINUTE_NS = 60_000_000_000


def _iso(ns):
    return pd.Timestamp(ns, unit="ns", tz="UTC").isoformat() if ns is not None else None


def _recorded(db, config, status, until, *, full):
    primary = config.get("source")
    result = {"id": config.get("id"), "symbol": config.get("symbol"), "strategy": config.get("strategy"),
              "version": config.get("version"), "simulated": config.get("simulated") is True,
              "configured_source": primary, "pipeline_state": status.get("state"),
              "start": config.get("start"), "as_of": status.get("as_of"), "available": False,
              "total_minutes": 0, "sources": [], "backup_intervals": [],
              "last_source": None, "last_bar_at": None, "takeover_at": None}
    if not config.get("start") or not isinstance(primary, str) or not SOURCE_RE.fullmatch(primary):
        return result
    start = utc_stamp(config["start"]).value
    if not status.get("as_of"):
        # A newly enrolled pipeline may already have warmup, but no admitted minutes.
        result["available"] = not status.get("last_bar_time") and not status.get("m1_bars")
        return result
    end = utc_stamp(status["as_of"]).value
    if until is not None:
        end = min(end, utc_stamp(until).value)
    if status.get("last_bar_time"):
        end = min(end, utc_stamp(status["last_bar_time"]).value + MINUTE_NS)
    if not full:
        # Summary pages need only the latest adoption. Most reads use the indexed tail alone.
        # For a backup, search backward only as far as the previous source, including unlabelled rows.
        latest = db.execute("SELECT time, json_extract(row, '$.source') FROM bars "
                            "WHERE time >= ? AND time < ? ORDER BY time DESC LIMIT 1", (start, end)).fetchone()
        if latest is None:
            return result
        minute, source = latest
        if type(minute) is not int or minute % MINUTE_NS:
            raise LedgerReadError("影子分鐘時間無效")
        if not isinstance(source, str) or not SOURCE_RE.fullmatch(source):
            source = None
        first = None
        if source and source != primary:
            previous = db.execute("SELECT time FROM bars WHERE time >= ? AND time < ? "
                                  "AND json_extract(row, '$.source') IS NOT ? ORDER BY time DESC LIMIT 1",
                                  (start, minute, source)).fetchone()
            first, = db.execute("SELECT min(time) FROM bars WHERE time >= ? AND time <= ?",
                                (previous[0] + MINUTE_NS if previous else start, minute)).fetchone()
        return {**result, "available": True, "last_source": source, "last_bar_at": _iso(minute),
                "takeover_at": _iso(first)}
    counts = Counter()
    intervals = []
    latest = takeover = None
    last_source = None
    # Only project the timestamp and source. The committed cursor excludes warmup and future rows.
    for minute, source in db.execute(
        "SELECT time, json_extract(row, '$.source') FROM bars WHERE time >= ? AND time < ? ORDER BY time",
        (start, end),
    ):
        if type(minute) is not int or minute % MINUTE_NS:
            raise LedgerReadError("影子分鐘時間無效")
        if not isinstance(source, str) or not SOURCE_RE.fullmatch(source):
            source = None
        counts[source] += 1
        if source and source != primary:
            if source != last_source:
                takeover = minute
            if source == last_source and latest + MINUTE_NS == minute:
                intervals[-1][2] = minute + MINUTE_NS
            else:
                intervals.append([source, minute, minute + MINUTE_NS])
        else:
            takeover = None
        last_source, latest = source, minute
    total = sum(counts.values())
    result.update(available=True, as_of=_iso(end), total_minutes=total, last_source=last_source, last_bar_at=_iso(latest),
                  takeover_at=_iso(takeover),
                  sources=[{"source": s, "minutes": n, "share": n / total}
                           for s, n in sorted(counts.items(), key=lambda item: (-item[1], item[0] or ""))],
                  backup_intervals=[{"source": s, "start": _iso(a), "end_exclusive": _iso(b),
                                     "minutes": (b - a) // MINUTE_NS} for s, a, b in intervals])
    return result


@lru_cache(maxsize=64)
def _cached(root, name, until, full, revision):
    return read_committed(root, name, lambda db, config, status: _recorded(db, config, status, until, full=full))


def source_history(root: Path, name: str, *, until: str | None = None, full: bool = True) -> dict:
    """Reuse summaries across polls until SQLite replaces the main file or changes its WAL."""
    root = Path(root)
    if not isinstance(name, str) or not ID_RE.fullmatch(name) or root.is_symlink() or (root / name).is_symlink():
        raise LedgerReadError("影子管道代號或目錄無效")
    base = root / name / "ledger.sqlite3"
    try:
        revision = tuple(_signature(base.with_name(base.name + suffix)) for suffix in ("", "-wal", "-journal"))
    except OSError as exc:
        raise LedgerReadError("無法讀取影子帳本") from exc
    return _cached(root, name, until, full, revision)
