"""影子帳本回傳協定 v1（設計：docs/工作站自治執行設計草案-2026-12-13.md §10.3）。

工作站發佈器與 Mac 併帳器共用這一份：讀帳本增量、切片、編碼、解碼、原樣寫入。
傳的是 sqlite 裡原始存的字串，兩邊帳本因此逐行相同。

本模組只用標準庫（工作站與 Mac 都能 import，不碰 fcntl、pandas）。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

VERSION = 1
# v2（2026-12-14，斷網錯過）：K 線列可以帶 "network_outage": true。行仍是 sqlite 原字串、格式不變；
# 只有這組增量裡有帶旗標的 K 線才標 v2，其餘照舊 v1（逐位元組與舊版相同）。
# 舊 Mac（只認 v1）遇到 v2 ⟹ 「協定版本不對」停止併帳，不會讀進旗標卻在重放時丟掉它；
# 新 Mac 兩版都收，但 v1 記錄裡出現旗標 ⟹ 拒收（不該存在的組合）。
VERSION_OUTAGE = 2
ACCEPTED_VERSIONS = (VERSION, VERSION_OUTAGE)
OUTAGE_KEY = "network_outage"
KIND_COMMIT = "shadow_commit"
KIND_STATUS = "shadow_status"
KINDS = (KIND_COMMIT, KIND_STATUS)
LEDGER_KINDS = ("trades", "orders", "rejects")
COUNT_KEYS = ("bars", *LEDGER_KINDS, "skips")
MAX_CHUNK_BARS = 400
MAX_BODY_BYTES = 600_000          # 寄件匣單行上限 1.2 MB；base64 膨脹 4/3，再留信封餘量
SKIPS_DDL = ("CREATE TABLE IF NOT EXISTS skips (start INTEGER PRIMARY KEY, end INTEGER NOT NULL, "
             "row TEXT NOT NULL)")


class ProtocolError(ValueError):
    pass


def _sha(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def connect_ro(path: Path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True))


def _has_skips(db) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skips'").fetchone() is not None


def counts(db) -> dict:
    out = {"bars": db.execute("SELECT COUNT(*) FROM bars").fetchone()[0]}
    for kind in LEDGER_KINDS:
        out[kind] = db.execute("SELECT COUNT(*) FROM ledger WHERE kind = ?", (kind,)).fetchone()[0]
    out["skips"] = db.execute("SELECT COUNT(*) FROM skips").fetchone()[0] if _has_skips(db) else 0
    return out


def identity(db) -> dict:
    """config 與策略位元組的雜湊：兩邊不同 ⟹ 不是同一條管道，拒絕併帳。"""
    config, strategy = db.execute("SELECT config, strategy FROM pipeline WHERE id = 1").fetchone()
    return {"config_sha256": _sha(config), "strategy_sha256": _sha(bytes(strategy))}


def status_text(db) -> str:
    return db.execute("SELECT status FROM pipeline WHERE id = 1").fetchone()[0]


def read_delta(db, base: dict) -> dict:
    """在同一讀交易裡取 base 之後新增的原始行。呼叫方負責 BEGIN（快照一致）。"""
    _check_counts(base)
    bars = [list(r) for r in db.execute(
        "SELECT time, row FROM bars ORDER BY time LIMIT -1 OFFSET ?", (base["bars"],))]
    ledger = []
    for kind in LEDGER_KINDS:
        ledger += [[kind, seq, row] for seq, row in db.execute(
            "SELECT seq, row FROM ledger WHERE kind = ? AND seq >= ? ORDER BY seq", (kind, base[kind]))]
    skips = ([list(r) for r in db.execute(
        "SELECT start, end, row FROM skips ORDER BY start LIMIT -1 OFFSET ?", (base["skips"],))]
        if _has_skips(db) else [])
    return {"bars": bars, "ledger": ledger, "skips": skips, "status": status_text(db),
            "counts": counts(db), **identity(db)}


def snapshot_delta(path: Path, base: dict) -> dict:
    with connect_ro(path) as db:
        db.execute("BEGIN")
        return read_delta(db, base)


def _check_counts(base) -> dict:
    if not isinstance(base, dict) or set(base) != set(COUNT_KEYS) or any(
            isinstance(base[k], bool) or not isinstance(base[k], int) or base[k] < 0 for k in COUNT_KEYS):
        raise ProtocolError(f"base 行數格式不對：{base!r}")
    return base


def bar_has_outage(row: str) -> bool:
    """一行 K 線（sqlite 原字串）是否帶斷網旗標。先比子字串，命中才解析。"""
    if OUTAGE_KEY not in row:
        return False
    try:
        data = json.loads(row)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get(OUTAGE_KEY) is True


def version_for(bars: list) -> int:
    return VERSION_OUTAGE if any(bar_has_outage(row) for _, row in bars) else VERSION


def _dump(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def commit_bodies(pipeline: str, base: dict, delta: dict, *, max_bars: int = MAX_CHUNK_BARS,
                  max_bytes: int = MAX_BODY_BYTES) -> list[bytes]:
    """把一組增量切成若干片；帳務、略過段與狀態只放最後一片。沒有新行 ⟹ []。"""
    _check_counts(base)
    if not (delta["bars"] or delta["ledger"] or delta["skips"]):
        return []
    head = {"v": version_for(delta["bars"]), "pipeline": pipeline, "config_sha256": delta["config_sha256"],
            "strategy_sha256": delta["strategy_sha256"], "base": base}
    tail = {"ledger": delta["ledger"], "skips": delta["skips"], "status": delta["status"]}
    empty_tail = {"ledger": [], "skips": [], "status": None}
    bars = delta["bars"]
    groups, i = [], 0                       # 先按根數與位元組上限切 K 線（都當非最後片量）
    while i < len(bars):
        n = min(max_bars, len(bars) - i)
        while len(_dump({**head, "part": 0, "final": False, "bars": bars[i:i + n], **empty_tail})) > max_bytes:
            if n <= 1:
                raise ProtocolError(f"{pipeline}：單根 K 線超過 {max_bytes} 位元組")
            n //= 2
        groups.append(bars[i:i + n])
        i += n
    last_bars = groups.pop() if groups else []
    final = {**head, "final": True, "bars": last_bars, **tail}
    if last_bars and len(_dump({**final, "part": len(groups)})) > max_bytes:
        groups.append(last_bars)            # 最後一組連帳務放不下：K 線單獨一片，帳務另起一片
        final = {**final, "bars": []}
    chunks = [_dump({**head, "part": k, "final": False, "bars": g, **empty_tail}) for k, g in enumerate(groups)]
    raw = _dump({**final, "part": len(groups)})
    if len(raw) > max_bytes:
        raise ProtocolError(f"{pipeline}：帳務片超過 {max_bytes} 位元組")
    return [*chunks, raw]


def status_body(pipeline: str, base: dict, delta_or_identity: dict, status: str) -> bytes:
    _check_counts(base)
    return _dump({"v": VERSION, "pipeline": pipeline, "config_sha256": delta_or_identity["config_sha256"],
                  "strategy_sha256": delta_or_identity["strategy_sha256"], "base": base, "status": status})


def parse_body(kind: str, body: bytes) -> dict:
    if kind not in KINDS:
        raise ProtocolError(f"不是影子記錄：{kind}")
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError(f"記錄不是合法 JSON：{exc}") from None
    if not isinstance(obj, dict) or type(obj.get("v")) is not int or obj.get("v") not in ACCEPTED_VERSIONS:
        raise ProtocolError(f"協定版本不對（收到 v{obj.get('v') if isinstance(obj, dict) else '?'}，"
                            f"本機只認 {'／'.join(f'v{v}' for v in ACCEPTED_VERSIONS)}；請先更新這一端）")
    for key in ("pipeline", "config_sha256", "strategy_sha256"):
        if not isinstance(obj.get(key), str):
            raise ProtocolError(f"缺 {key}")
    _check_counts(obj.get("base"))
    if not isinstance(obj.get("status"), (str, type(None))):
        raise ProtocolError("status 必須是字串")
    if kind == KIND_STATUS:
        if not isinstance(obj["status"], str):
            raise ProtocolError("狀態記錄缺 status")
        return obj
    if type(obj.get("part")) is not int or obj["part"] < 0 or type(obj.get("final")) is not bool:
        raise ProtocolError("part / final 格式不對")
    rows_ok = (all(isinstance(r, list) and len(r) == 2 and type(r[0]) is int and isinstance(r[1], str)
                   for r in obj.get("bars", ()))
               and all(isinstance(r, list) and len(r) == 3 and r[0] in LEDGER_KINDS and type(r[1]) is int
                       and isinstance(r[2], str) for r in obj.get("ledger", ()))
               and all(isinstance(r, list) and len(r) == 3 and type(r[0]) is int and type(r[1]) is int
                       and isinstance(r[2], str) for r in obj.get("skips", ())))
    if not rows_ok or not all(isinstance(obj.get(k), list) for k in ("bars", "ledger", "skips")):
        raise ProtocolError("行格式不對")
    if obj["final"] != isinstance(obj["status"], str):
        raise ProtocolError("只有最後一片帶 status")
    if obj["v"] == VERSION and any(bar_has_outage(row) for _, row in obj["bars"]):
        raise ProtocolError("v1 記錄裡的 K 線帶斷網旗標（應為 v2）")
    return obj


def expected_after(base: dict, bars: list, ledger: list, skips: list) -> dict:
    out = dict(base)
    out["bars"] += len(bars)
    out["skips"] += len(skips)
    for kind, seq, _ in ledger:
        out[kind] += 1
    return out


def check_continuity(base: dict, ledger: list):
    """帳務行的 seq 必須從 base 接續、各自連號。"""
    nxt = {kind: base[kind] for kind in LEDGER_KINDS}
    for kind, seq, _ in ledger:
        if seq != nxt[kind]:
            raise ProtocolError(f"{kind} seq {seq} 接不上（應為 {nxt[kind]}）")
        nxt[kind] += 1


def write_rows(db, bars: list, ledger: list, skips: list, status: str | None):
    """原樣寫入（呼叫方包交易並先核對 base 與 counts(db) 相同）。"""
    db.executemany("INSERT INTO bars VALUES (?, ?)", ((t, row) for t, row in bars))
    if skips:
        db.execute(SKIPS_DDL)
        db.executemany("INSERT INTO skips VALUES (?, ?, ?)", ((a, b, row) for a, b, row in skips))
    db.executemany("INSERT INTO ledger VALUES (?, ?, ?)", ((k, s, row) for k, s, row in ledger))
    if status is not None:
        db.execute("UPDATE pipeline SET status = ? WHERE id = 1", (status,))


def rows_match(db, base: dict, bars: list, ledger: list, skips: list) -> bool:
    """重複判定：這組行是否已原樣存在於 base 起的位置。"""
    have_bars = [list(r) for r in db.execute(
        "SELECT time, row FROM bars ORDER BY time LIMIT ? OFFSET ?", (len(bars), base["bars"]))]
    if have_bars != [list(r) for r in bars]:
        return False
    for kind, seq, row in ledger:
        got = db.execute("SELECT row FROM ledger WHERE kind = ? AND seq = ?", (kind, seq)).fetchone()
        if got is None or got[0] != row:
            return False
    if skips:
        if not _has_skips(db):
            return False
        have = [list(r) for r in db.execute(
            "SELECT start, end, row FROM skips ORDER BY start LIMIT ? OFFSET ?", (len(skips), base["skips"]))]
        if have != [list(r) for r in skips]:
            return False
    return True
