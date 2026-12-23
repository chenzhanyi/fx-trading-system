"""Verified Markdown revisions. The selected original remains the source of identity and provenance."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from . import extract, packet
from .ingest import read_original
from .repair_document import RepairRefused, apply_reply

FOLDER = ".整理稿"
CHANGED = "原稿已變更，請重新掃描收件後再整理。"


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def text_sha(blocks: list) -> str:
    return digest(extract.blocks_to_text(blocks).encode("utf-8"))


def source_id(rep: dict) -> str:
    # A new scan of a replaced file invalidates buttons and pending requests from the old view.
    fields = ("rel", "sha", "group", "dev", "ino", "size", "mtime_ns", "ctime_ns")
    return digest(json.dumps([rep.get(k) for k in fields]).encode())


def read_input(directory: Path, rep: dict) -> tuple[bytes, list]:
    path = Path(rep["abs"])
    if path != directory.parent / rep["rel"] or path.suffix.lower() not in (".md", ".docx", ".markdown", ".txt"):
        raise RepairRefused(CHANGED)
    raw = read_original(directory, path)
    st = path.stat()
    if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) != tuple(
            rep.get(k) for k in ("dev", "ino", "size", "mtime_ns", "ctime_ns")):
        raise RepairRefused(CHANGED)
    blocks = extract.extract_bytes(raw, path.suffix)
    if text_sha(blocks) != rep["sha"]:
        raise RepairRefused(CHANGED)
    return raw, blocks


def reviewed_packet(original: list, markdown: bytes) -> dict:
    """Do not promote a partially repaired packet, or change any previously valid sibling."""
    from .scan import idea_fingerprint

    before = packet.parse(original)
    after = packet.parse(extract.extract_bytes(markdown, ".md"))
    items = {i["id"]: i for i in after["ideas"]}
    if (not after["is_packet"] or after.get("template") or not items or len(items) != len(after["ideas"])
            or not all(packet.complete(after, idea) for idea in items.values())):
        raise RepairRefused("整理後仍有欄位無法核實，請補齊原稿再掃描。")
    # Restoring a table's missing delimiters may reveal previously unreadable evidence rows.
    # Every *existing* row must still be present verbatim, in order and with a unique ID.
    evidence = iter(after["evidence"])
    if (before["material"] != after["material"]
            or len({e["id"] for e in after["evidence"]}) != len(after["evidence"])
            or any(row not in evidence for row in before["evidence"])
            or any(v is not None and after["counts"].get(k) != v for k, v in before["counts"].items())
            or not {i["id"] for i in before["ideas"]} <= items.keys()):
        raise RepairRefused("整理前後的來源、證據或想法編號不同，請核對原稿。")
    for old in before["ideas"]:
        if (packet.complete(before, old)
                and idea_fingerprint(before, old) != idea_fingerprint(after, items[old["id"]])):
            raise RepairRefused("整理會改到同一份文件裡已核實的想法，請先核對原稿。")
    return after


def replay(raw: bytes, blocks: list, revision: dict) -> tuple[bytes, dict]:
    """Rebuild from the exact original and approved local choices, never from free-form model text."""
    if (not isinstance(revision, dict) or set(revision) != {"source", "markdown", "apply"}
            or revision["source"] != digest(raw)):
        raise RepairRefused(CHANGED)
    markdown = apply_reply(blocks, json.dumps({"apply": revision.get("apply")}))
    if digest(markdown) != revision.get("markdown"):
        raise RepairRefused("無法核對整理稿，請重新掃描收件。")
    return markdown, reviewed_packet(blocks, markdown)


def _location(root: Path, rep: dict, raw: bytes) -> Path:
    # Persist across moves of the project tree and ordinary re-scans, never across source edits.
    return root / FOLDER / digest(rep["rel"].encode() + b"\0" + digest(raw).encode())


def publish(root: Path, rep: dict, raw: bytes, markdown: bytes, revision: dict) -> Path:
    dest = _location(root, rep, raw)
    dest.parent.mkdir(mode=0o700, exist_ok=True)
    if dest.parent.resolve() != dest.parent or dest.is_symlink() or dest.exists():
        raise RepairRefused("整理稿位置已變更，請先重新掃描收件。")
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp)
        (stage / "整理稿.md").write_bytes(markdown)
        (stage / "核對.json").write_text(json.dumps(revision), encoding="utf-8")
        os.rename(stage, dest)
    return dest


def load_revision(root: Path, rep: dict, raw: bytes, blocks: list) -> tuple[dict, dict] | None:
    path = _location(root, rep, raw)
    if not path.is_dir():
        return None
    meta = read_original(root, path / "核對.json")
    if len(meta) > 64 * 1024:
        raise RepairRefused("整理紀錄過大，請核對文件。")
    revision = json.loads(meta)
    markdown, parsed = replay(raw, blocks, revision)
    if read_original(root, path / "整理稿.md") != markdown:
        raise RepairRefused("整理稿已被修改，請重新掃描收件。")
    return revision, parsed


def apply_saved(roots: list[Path], reps, packets: dict):
    """Called after representative selection. Revisions cannot compete for a group or duplicate it."""
    active = [r for r in roots if (r / FOLDER).is_dir() and not (r / FOLDER).is_symlink()]
    if not active:
        return
    for rep in reps:
        if rep["complete"] and rep["n_ideas"]:
            continue
        root = next((r for r in active if Path(rep["abs"]).is_relative_to(r)), None)
        if root is None:
            continue
        try:
            saved = load_revision(root, rep, *read_input(root, rep))
        except (ValueError, OSError, extract.ExtractError, RecursionError):
            # Invalid/untrusted sidecars must never make the original eligible.
            rep["repair_invalid"] = True
            continue
        if saved:
            revision, parsed = saved
            rep.update(repair=revision, complete=True, n_ideas=len(parsed["ideas"]))
            packets[revision["markdown"]] = parsed
