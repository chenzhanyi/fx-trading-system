"""Evidence for a documented replacement of the protected paper ledgers."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from fx.shadow.journal import Journal
from fx.shadow.ledger_writes import ledger_state, normalize_state, verify_transition


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def frozen_pipeline(directory):
    # Opening SQLite in immutable mode cannot checkpoint or create a live WAL.
    uri = (directory / "ledger.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        config, strategy = db.execute("SELECT config, strategy FROM pipeline WHERE id=1").fetchone()
    return json.loads(config), strategy


def verify_rebuild(ledger_root, names, before, finished, current, entries, states):
    start, end = (datetime.fromisoformat(s["at_utc"]) for s in (before, finished))
    paths = []
    for path in (ledger_root / "_archive").glob("rebuild-*/archive.json"):
        manifest = json.loads(path.read_bytes())
        if start < datetime.fromisoformat(manifest["archived_at"]) < end:
            paths.append((path, manifest))
    require(len(paths) == 1, "批次期間須有一份可核對的帳本重建封存。")
    path, manifest = paths[0]
    archive_time = datetime.fromisoformat(manifest["archived_at"])
    archive = {row["name"]: row for row in manifest["pipelines"]}
    require(set(archive) == set(names) and manifest.get("reason"), "封存未涵蓋四本帳或缺少重建原因。")
    snapshots = [states(snapshot) for snapshot in (before, finished, current)]
    require(all(set(s) == set(names) for s in snapshots), "批前、結案或目前的帳本快照不完整。")
    evidence = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name in names:
            old_dir = path.parent / name
            rows = [e for e in entries if e["pipeline"] == name]
            old = [e for e in rows if datetime.fromisoformat(e["utc"]) < archive_time]
            new = rows[len(old):]
            require(old and new and old + new == rows, f"{name} 缺少重建前後的寫入紀錄。")
            archived = ledger_state(old_dir)
            declared = normalize_state(archive[name]["ledger_sha256"], archive[name]["wal_sha256"])
            require(archived == declared == old[-1]["after"], f"{name} 封存檔未接上舊帳末筆寫入。")
            old_chain = verify_transition(old, name, snapshots[0][name], before["at_utc"], archived)
            require(old_chain["ok"], f"{name} 批前基線無法接到封存。")
            old_window = [e for e in old if datetime.fromisoformat(e["utc"]) >= start]
            require(all(a["after"] == b["before"] for a, b in zip(old_window, old_window[1:])),
                    f"{name} 舊帳在封存前另有不連續寫入。")
            config, strategy = frozen_pipeline(ledger_root / name)
            previous, old_strategy = frozen_pipeline(old_dir)
            allowed_changes = {"deps_sha256", "source", "start"}
            require(config["id"] == name
                    and strategy == old_strategy and hashlib.sha256(strategy).hexdigest() == config["code_sha256"]
                    and all(config.get(k) == previous.get(k) for k in (set(config) | set(previous)) - allowed_changes),
                    f"{name} 重建後的紙上策略、版本或交易設定不符。")
            fresh = Path(tmp) / name
            Journal(fresh).create(config, strategy)
            genesis = ledger_state(fresh)
            require(genesis == new[0]["before"], f"{name} 重建副本與新帳第一筆寫入前的雜湊不同。")
            # Check every link, even if endpoints happen to be byte-for-byte identical.
            for left, right in zip(new, new[1:]):
                require(left["after"] == right["before"], f"{name} 新帳有額外的不連續寫入。")
            at_close = [e for e in new if datetime.fromisoformat(e["utc"]).replace(microsecond=0) <= end]
            require(at_close and at_close[-1]["after"] == snapshots[1][name]
                    and new[-1]["after"] == snapshots[2][name], f"{name} 新帳未接到結案或目前快照。")
            evidence[name] = {"archived": archived, "recreated_genesis": genesis,
                              "last_old_seq": old[-1]["seq"], "first_new_seq": new[0]["seq"],
                              "reported_seq": at_close[-1]["seq"], "current_seq": new[-1]["seq"],
                              "engine_before": previous["deps_sha256"], "engine_after": config["deps_sha256"],
                              "feed_before": previous["source"], "feed_after": config["source"]}
    return {"archive": str(path), "archive_sha256": sha256_file(path), "reason": manifest["reason"],
            "pipelines": evidence}


def released_screen_rows(root, report):
    """Resolve only missing strategy files covered by a matching archived release."""
    updates = {}
    store = json.loads((root / "strategies/_收件庫.json").read_bytes())["ideas"]
    items = {item["key"]: item for item in report["items"]}
    verified = {}
    for key, row in report["screen"].items():
        if row.get("state") != "held":
            continue
        code = row.get("code") or ""
        strategy = root / "strategies" / code
        if (not code or Path(code).name != code or strategy.exists() or items[key].get("code") != code
                or items[key].get("status") != "done" or str(strategy / "流程狀態.json") not in row.get("reason", "")
                or "[Errno 2]" not in row.get("reason", "")):
            continue
        saved = store.get(key) or {}
        receipts = [r for r in saved.get("released", []) if r.get("code") == code
                    and r.get("plan") == report.get("plan_id") and r.get("imported_at") == items[key].get("added")
                    and r.get("released_at") and report["started_at"] <= r["released_at"] <= report["finished_at"]]
        if len(receipts) != 1 or saved.get("code"):
            continue
        receipt = receipts[0]
        tar = (root / receipt["archive"]).resolve()
        require(tar.parent == (root / ".cache/archive").resolve() and tar.name.endswith(".tar.gz"),
                "退回收據的封存路徑不符。")
        if tar not in verified:
            metadata = json.loads(tar.with_name(tar.name.removesuffix(".tar.gz") + ".manifest.json").read_bytes())
            require((root / metadata["tar"]).resolve() == tar and sha256_file(tar) == metadata["tar_sha256"],
                    "退回策略的封存檔雜湊不符。")
            verified[tar] = metadata
        metadata = verified[tar]
        require(metadata["strategies"].get(code) == key, "退回收據與封存策略不符。")
        updates[key] = {"code": code, "state": "skipped", "category": "released_before_screen",
                        "reason": receipt["reason"], "release": receipt,
                        "archive_sha256": metadata["tar_sha256"], "original_screen": row}
    return updates


def inspect(report, batch, *, root, ledger_root, names, snapshot, states):
    from fx.shadow.ledger_writes import journal_lock, journal_path, read_journal
    require(report["keys"] == batch["keys"] and set(report["screen"]) == set(batch["keys"])
            and len(report["items"]) == len(batch["keys"]), "報告項目或篩選收據與固定批次清單不符。")
    with journal_lock(root, shared=True, timeout=15):
        current = snapshot(ledger_root)
        entries = read_journal(journal_path(root))
    proof = verify_rebuild(ledger_root, names, report["old_ledgers_before"],
                           report["old_ledgers_after"], current, entries, states)
    updates = released_screen_rows(root, report)
    # New shadow writes may advance the current tip while the operator reads the preview.
    # Bind confirmation to the sealed report, the archive, each bridge and the releases.
    bridges = {name: {k: v for k, v in row.items() if k != "current_seq"}
               for name, row in proof["pipelines"].items()}
    content = json.dumps([report, proof["archive_sha256"], bridges, updates], sort_keys=True).encode()
    return current, entries, proof, updates, hashlib.sha256(content).hexdigest()
