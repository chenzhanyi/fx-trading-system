"""Offline evidence shared by the shadow lane, publisher and Mac. No station transport."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import shadow_protocol as sp
from .outbox import atomic_write_json

STOPPED = "retire_stopped.json"
RECEIPT = "retire_receipt.json"
SEED_ID = "seed_operation"
OP_ID = re.compile(r"[0-9a-f]{32}")


def read_optional(path):
    try:
        return json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        return None


def request_id(directory):
    try:
        value = (directory / "disabled").read_bytes().decode("ascii")
    except (FileNotFoundError, UnicodeError):
        return None
    return value if OP_ID.fullmatch(value) else None


def acknowledge_stopped(directory):
    """Called by the sole lane after the previous tick closed, for directories excluded this round."""
    rid = request_id(directory)
    if rid and read_optional(directory / STOPPED) != {"operation": rid}:
        atomic_write_json(directory / STOPPED, {"operation": rid})


def ledger_proof(path):
    """Digest logical rows, including a pending simulation position, in one SQLite read transaction."""
    digest = hashlib.sha256()
    with sp.connect_ro(path) as db:
        db.execute("BEGIN")
        proof = {"base": sp.counts(db), **sp.identity(db),
                 "status_sha256": sp._sha(sp.status_text(db))}
        for table, sql in (
            ("bars", "SELECT time, row FROM bars ORDER BY time"),
            ("ledger", "SELECT kind, seq, row FROM ledger ORDER BY kind, seq"),
            ("skips", "SELECT start, end, row FROM skips ORDER BY start"),
        ):
            digest.update(table.encode() + b"\n")
            if table != "skips" or sp._has_skips(db):
                for row in db.execute(sql):
                    digest.update(sp._dump(row) + b"\n")
    return {**proof, "rows_sha256": digest.hexdigest()}


def finalize(directory, outbox, now):
    """Append a terminal status on the same verified chain as the final fragments.

    Persist its starting sequence before append so a lost response never emits a second marker.
    If pruning overtook an interrupted attempt its identity cannot be proven; leave the exit pending.
    """
    rid = request_id(directory)
    if not rid or read_optional(directory / STOPPED) != {"operation": rid}:
        return
    if (directory / "publish_inflight.json").exists() or outbox.broken:
        return
    path = directory / RECEIPT
    receipt = read_optional(path)
    if receipt and receipt.get("operation") == rid and "seq" in receipt:
        return
    if not receipt or receipt.get("operation") != rid:
        receipt = {"operation": rid, "pipeline": directory.name, "after": outbox.last_seq}
        atomic_write_json(path, receipt)
    proof = ledger_proof(directory / "ledger.sqlite3")
    pub = read_optional(directory / "published.json")
    if not pub or any(pub.get(k) != v for k, v in proof.items() if k != "rows_sha256"):
        return
    with sp.connect_ro(directory / "ledger.sqlite3") as db:
        status = sp.status_text(db)
    body = {**json.loads(sp.status_body(directory.name, proof["base"], proof, status)),
            "retirement": {"operation": rid, "rows_sha256": proof["rows_sha256"]}}
    raw = sp._dump(body)
    seq = receipt["after"] + 1
    while seq <= outbox.last_seq:
        batch = outbox.read(seq, 64)
        if not batch or batch[0]["seq"] != seq:
            raise ValueError("無法核實先前退役尾筆的序號")
        from .outbox import decode_body
        for record in batch:
            if record["kind"] == sp.KIND_STATUS and record["path"] == directory.name and decode_body(record) == raw:
                break
        else:
            seq = batch[-1]["seq"] + 1
            continue
        break
    else:
        record = outbox.append(sp.KIND_STATUS, directory.name, raw, now())
    atomic_write_json(path, {**receipt, "seq": record["seq"], "h": record["h"], "proof": proof})
