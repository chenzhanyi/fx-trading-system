"""Mac-side durable intent and chain evidence for existing manual seed/retire commands."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from ..edge import shadow_protocol as sp
from ..edge import shadow_retirement as sr
from ..edge.outbox import atomic_write_json, decode_body
from . import edge_apply as ea

TERMINAL = {"seeded", "aborted", "retired"}


def path(root, name):
    from .runner import ID_RE
    if not ID_RE.fullmatch(name):
        raise ValueError("影子管道代號不合法")
    return Path(root) / ".edge-operations" / f"{name}.json"


def locked(root, name):
    return ea._flock(path(root, name).with_suffix(".lock"))


def read(root, name):
    try:
        op = json.loads(path(root, name).read_bytes())
    except FileNotFoundError:
        return None
    if (not isinstance(op, dict) or op.get("pipeline") != name
            or not isinstance(op.get("id"), str) or not sr.OP_ID.fullmatch(op["id"])
            or op.get("kind") not in {"seed", "retire"}
            or op.get("step") not in TERMINAL | {"prepared", "uploading", "arming", "stopping", "archiving"}):
        raise ValueError("交接記錄無法核對")
    ea.validate_registry({name: op.get("entry")})
    steps = ({"prepared", "uploading", "arming", "seeded", "aborted"} if op["kind"] == "seed" else
             {"stopping", "archiving", "retired"})
    if op["step"] not in steps or op["entry"]["phase"] == "handover":
        raise ValueError("unexpected handoff stage")
    return op


def pending(root, name):
    try:
        op = read(root, name)
        return bool(op and op["step"] not in TERMINAL)
    except (ValueError, OSError):
        return True


def blocks_mac(root, name):
    """Keep the original Mac ledger moving during a transfer of an independent comparison copy."""
    try:
        op = read(root, name)
        if (op and op["step"] not in TERMINAL and
                (op["entry"]["phase"] != "parallel" or op["step"] == "arming")):
            return True
        return ea.edge_owned(ea.read_registry(root).get(name))
    except (OSError, ValueError, KeyError, TypeError):
        return True


def start(root, name, kind, entry, step):
    op = {"id": uuid.uuid4().hex, "pipeline": name, "kind": kind, "entry": entry,
          "started_at": ea.now_iso(), "step": step}
    return save(root, op)


def save(root, op, **fields):
    new = {**op, **fields}
    p = path(root, new["pipeline"])
    atomic_write_json(p, new)
    if new["step"] in TERMINAL:
        atomic_write_json(p.parent / "history" / (new["id"] + ".json"), new)
    return new


def set_registration(root, op, value):
    name, entry = op["pipeline"], op["entry"]
    def update(reg):
        current = reg.get(name)
        if current is not None and current not in (entry, {**entry, "phase": "handover"}):
            raise ValueError("管道歸屬已變更，請核對交接記錄")
        if value is None:
            reg.pop(name, None)
        else:
            reg[name] = value
        return reg
    ea.update_registry(root, update)


def verify_seed(remote, rdir, op):
    """A reply to .ready may be lost after the station has already advanced its ledger."""
    if remote.read(f"{rdir}/{sr.SEED_ID}") != op["id"].encode() or not remote.exists(f"{rdir}/.ready"):
        return False
    pub = json.loads(remote.read(f"{rdir}/published.json") or b"null")
    original = op.get("published") or {}
    return (isinstance(pub, dict) and not remote.exists(f"{rdir}/disabled")
            and all(pub.get(k) == original.get(k) and pub.get(k) for k in ("strategy_sha256", "config_sha256"))
            and all(pub["base"][k] >= original["base"][k] for k in sp.COUNT_KEYS))


def verified_tail(host_dir, name, entry, receipt, ledger):
    """Bind the exact pipeline marker to the durable applier cursor, with no pending parts or alarms."""
    seq = receipt.get("seq")
    if type(seq) is not int or seq < 1 or not ledger.is_file():
        return False
    cursor = sr.read_optional(host_dir / ea.CURSOR_FILE)
    if (not isinstance(cursor, dict) or type(cursor.get("seq")) is not int or cursor["seq"] < seq
            or cursor.get("pending_groups") != []):
        return False
    alarms = sr.read_optional(host_dir / ea.ALARM_FILE)
    if (alarms is not None and (not isinstance(alarms, dict) or ea.active_alarm(alarms, name, entry))
            or (host_dir / "alarm.json").exists()):
        return False
    if sr.read_optional(host_dir / "retire-verified" / (name + ".json")) != {
            "operation": receipt.get("operation"), "entry": entry, "seq": seq, "h": receipt.get("h")}:
        return False
    proof = sr.ledger_proof(ledger)
    if receipt.get("proof") != proof:
        return False
    reader = ea.MirrorReader(host_dir / "outbox")
    pos, last_hash = seq - 1, None
    while pos < cursor["seq"]:
        batch = reader.read(pos, min(cursor["seq"] - pos, 128))
        if not batch:
            return False
        for rec, where in batch:
            if rec["seq"] != pos + 1 or (last_hash is not None and rec["prev"] != last_hash):
                return False
            if rec["seq"] == seq:
                if (rec["h"] != receipt.get("h") or rec["path"] != name or rec["kind"] != sp.KIND_STATUS):
                    return False
                body = sp.parse_body(rec["kind"], decode_body(rec))
                if (body["pipeline"] != name or body.get("retirement") != {
                        "operation": receipt["operation"], "rows_sha256": proof["rows_sha256"]}
                        or body["base"] != proof["base"] or sp._sha(body["status"]) != proof["status_sha256"]
                        or any(body[k] != proof[k] for k in ("config_sha256", "strategy_sha256"))):
                    return False
            pos, last_hash = rec["seq"], rec["h"]
            reader.hint = (where[0], where[1], pos + 1)
    return last_hash == cursor.get("h")


def retire_receipt(remote, directory, op, host_dir, ledger):
    rid = op["id"]
    if (remote.read(f"{directory}/disabled") != rid.encode() or remote.exists(f"{directory}/publish_inflight.json")
            or json.loads(remote.read(f"{directory}/{sr.STOPPED}") or b"null") != {"operation": rid}):
        return None
    receipt = json.loads(remote.read(f"{directory}/{sr.RECEIPT}") or b"null")
    if (not isinstance(receipt, dict) or receipt.get("operation") != rid
            or receipt.get("pipeline") != op["pipeline"] or not isinstance(receipt.get("proof"), dict)):
        return None
    pub = json.loads(remote.read(f"{directory}/published.json") or b"null")
    if (not isinstance(pub, dict) or any(receipt["proof"].get(k) != pub.get(k) for k in
            ("base", "status_sha256", "config_sha256", "strategy_sha256"))):
        return None
    return receipt if verified_tail(host_dir, op["pipeline"], op["entry"], receipt, ledger) else None
