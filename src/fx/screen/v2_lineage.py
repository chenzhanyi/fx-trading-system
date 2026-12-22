"""Durable family provenance and first-round N allocation for screen v2."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .v2_rules import RulesSnapshot, canonical_hash, canonical_json

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class LineageError(ValueError):
    """Invalid, ambiguous, or immutable lineage operation."""


@dataclass(frozen=True)
class FirstRoundReservation:
    symbol: str
    family_id: str
    version_id: str
    family_n: int
    request_id: str
    request_fingerprint: str
    ruleset_id: str
    rules_hash: str
    created_at: str


@dataclass(frozen=True)
class HoldoutReservation:
    reservation_id: str
    symbol: str
    family_id: str
    version_id: str
    request_id: str
    start: str
    end_exclusive: str
    ruleset_id: str
    rules_hash: str
    created_at: str


def default_family_id(strategy_code: str) -> str:
    """Use a strategy code without its trailing _iNN version suffix."""
    return re.sub(r"_i\d+$", "", strategy_code)


def _evidence(value: Any) -> dict:
    if not isinstance(value, dict) or not value:
        raise LineageError("source_evidence must be a non-empty auditable mapping")
    refs = value.get("references")
    if not isinstance(refs, list) or not refs:
        raise LineageError("source_evidence.references must contain hashed source references")
    for ref in refs:
        if not isinstance(ref, dict) or not isinstance(ref.get("uri"), str) or not ref["uri"].strip():
            raise LineageError("each evidence reference needs a non-empty uri")
        if not isinstance(ref.get("sha256"), str) or not _SHA256.fullmatch(ref["sha256"]):
            raise LineageError("each evidence reference needs a lowercase SHA-256")
    return json.loads(canonical_json(value))


def _classification_evidence(classification: str, value: dict) -> None:
    if classification == "A":
        if value.get("fixed_parameters") is not True or value.get("no_result_driven_edits") is not True:
            raise LineageError("A classification requires fixed_parameters and no_result_driven_edits evidence")
    elif classification == "B":
        if value.get("tunable_parameters") is not True and value.get("historical_tuning") is not True:
            raise LineageError("B classification requires evidence of tunable parameters or historical tuning")
    else:
        raise LineageError("ambiguous classification cannot enter v2; use A or B with evidence")


def frozen_metadata(code: str, current: dict | None, *, check_sources=False) -> dict:
    """Read the v2 declaration. Execution validates sources at registration after pregate."""
    metadata = current.get("screen_v2") if isinstance(current, dict) else None
    if not isinstance(metadata, dict):
        raise LineageError(f"{code}：凍結版本沒有兩輪制家族、分類與來源證據，拒絕 v2 送篩")
    family, classification = metadata.get("family_id"), metadata.get("classification")
    if not isinstance(family, str) or not family.strip() or classification not in ("A", "B"):
        raise LineageError(f"{code}：凍結版本的家族或 A/B 分類無效")
    if check_sources:
        _validated_evidence(classification, metadata.get("family_source_evidence"), metadata.get("source_evidence"))
    return metadata


def _validated_evidence(classification, family_source, version_source):
    family = _evidence(family_source)
    version = _evidence(version_source or family_source)
    _classification_evidence(classification, version)
    return family, version


class LineageLedger:
    """SQLite ledger. The database path is injectable for isolated testing/deployment."""

    def __init__(self, path: str | Path, *, read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        if read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS families (
                    symbol TEXT NOT NULL, family_id TEXT NOT NULL, classification TEXT NOT NULL,
                    source_evidence TEXT NOT NULL, source_hash TEXT NOT NULL,
                    max_version_seq INTEGER NOT NULL DEFAULT 0, upgrades INTEGER NOT NULL DEFAULT 0,
                    n INTEGER, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(symbol, family_id)
                );
                CREATE TABLE IF NOT EXISTS versions (
                    symbol TEXT NOT NULL, family_id TEXT NOT NULL, version_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL, strategy_code TEXT NOT NULL, freeze_fingerprints TEXT NOT NULL,
                    upgrade_reason TEXT, tested_variant TEXT, source_evidence TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(symbol, family_id, version_id),
                    UNIQUE(symbol, family_id, sequence),
                    FOREIGN KEY(symbol, family_id) REFERENCES families(symbol, family_id)
                );
                CREATE TABLE IF NOT EXISTS first_round_reservations (
                    symbol TEXT NOT NULL, family_id TEXT NOT NULL, version_id TEXT NOT NULL,
                    request_id TEXT NOT NULL UNIQUE, request_fingerprint TEXT NOT NULL,
                    ruleset_id TEXT NOT NULL, rules_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(symbol, family_id, version_id),
                    FOREIGN KEY(symbol, family_id, version_id) REFERENCES versions(symbol, family_id, version_id)
                );
                CREATE TABLE IF NOT EXISTS upgrade_intents (
                    symbol TEXT NOT NULL, family_id TEXT NOT NULL, version_id TEXT NOT NULL,
                    rationale TEXT NOT NULL, tested_variant TEXT NOT NULL, source_evidence TEXT NOT NULL,
                    bound INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(symbol, family_id, version_id),
                    FOREIGN KEY(symbol, family_id) REFERENCES families(symbol, family_id)
                );
                CREATE TABLE IF NOT EXISTS holdout_reservations (
                    reservation_id TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL, family_id TEXT NOT NULL,
                    version_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                    start_utc TEXT NOT NULL, end_exclusive_utc TEXT NOT NULL,
                    ruleset_id TEXT NOT NULL, rules_hash TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'reserved', detail TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(symbol, family_id),
                    FOREIGN KEY(symbol, family_id, version_id) REFERENCES versions(symbol, family_id, version_id)
                );
                CREATE TABLE IF NOT EXISTS family_migrations (
                    symbol TEXT NOT NULL, family_id TEXT NOT NULL, from_version_id TEXT NOT NULL,
                    to_version_id TEXT NOT NULL, from_classification TEXT NOT NULL,
                    sealed_versions TEXT NOT NULL, validation_seen INTEGER NOT NULL DEFAULT 0,
                    detail TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(symbol, family_id, from_version_id),
                    FOREIGN KEY(symbol, family_id) REFERENCES families(symbol, family_id)
                );
                CREATE TABLE IF NOT EXISTS holdout_releases (
                    reservation_id TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL, family_id TEXT NOT NULL,
                    version_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    start_utc TEXT NOT NULL, end_exclusive_utc TEXT NOT NULL,
                    ruleset_id TEXT NOT NULL, rules_hash TEXT NOT NULL,
                    reserved_at TEXT NOT NULL, reason TEXT NOT NULL,
                    released_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        source = self.path.resolve().as_uri() + "?mode=ro" if self.read_only else self.path
        db = sqlite3.connect(source, uri=self.read_only, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
        return db

    def register_family(self, symbol: str, family_id: str, classification: str,
                        source_evidence: dict, *, version_evidence: dict | None = None,
                        strategy_code: str | None = None,
                        version_id: str | None = None, freeze_fingerprints: dict | None = None) -> dict:
        family_evidence, version_proof = _validated_evidence(classification, source_evidence, version_evidence)
        if not symbol or not family_id:
            raise LineageError("symbol and family_id are required")
        code = strategy_code or family_id
        version = version_id or code
        fingerprints = self._fingerprints(freeze_fingerprints)
        source_json = canonical_json(family_evidence)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM families WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone()
            if row:
                if row["classification"] != classification or row["source_hash"] != canonical_hash(family_evidence):
                    raise LineageError("family classification and source identity are immutable")
                old = db.execute("SELECT 1 FROM versions WHERE symbol=? AND family_id=? AND version_id=?",
                                 (symbol, family_id, version)).fetchone()
                if old is None:
                    raise LineageError("new family versions require declare_upgrade rationale before binding")
                self._ensure_version(db, symbol, family_id, version, code, fingerprints, version_proof,
                                     rationale=None, variant=None, is_upgrade=False)
            else:
                db.execute("INSERT INTO families(symbol,family_id,classification,source_evidence,source_hash) VALUES(?,?,?,?,?)",
                           (symbol, family_id, classification, source_json, canonical_hash(family_evidence)))
                self._ensure_version(db, symbol, family_id, version, code, fingerprints, version_proof,
                                     rationale=None, variant=None, is_upgrade=False)
            return self.get_family(symbol, family_id, connection=db)

    @staticmethod
    def _fingerprints(values: dict | None) -> dict:
        if not isinstance(values, dict) or not values:
            raise LineageError("freeze_fingerprints must be a non-empty mapping")
        for name, digest in values.items():
            if not isinstance(name, str) or not name or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                raise LineageError("freeze fingerprints must map names to lowercase SHA-256 values")
        return json.loads(canonical_json(values))

    @staticmethod
    def _ensure_version(db, symbol, family_id, version_id, strategy_code, fingerprints, evidence,
                        *, rationale, variant, is_upgrade):
        old = db.execute("SELECT * FROM versions WHERE symbol=? AND family_id=? AND version_id=?",
                         (symbol, family_id, version_id)).fetchone()
        fp_json, evidence_json = canonical_json(fingerprints), canonical_json(evidence)
        if old:
            if old["freeze_fingerprints"] != fp_json or old["strategy_code"] != strategy_code:
                raise LineageError("version identity/freeze fingerprints are immutable")
            return
        row = db.execute("SELECT max_version_seq,upgrades FROM families WHERE symbol=? AND family_id=?",
                         (symbol, family_id)).fetchone()
        if is_upgrade and (not isinstance(rationale, str) or not rationale.strip() or not isinstance(variant, str) or not variant.strip()):
            raise LineageError("upgrade requires a previously persisted rationale and tested_variant")
        seq = row["max_version_seq"] + 1
        db.execute("INSERT INTO versions(symbol,family_id,version_id,sequence,strategy_code,freeze_fingerprints,upgrade_reason,tested_variant,source_evidence) VALUES(?,?,?,?,?,?,?,?,?)",
                   (symbol, family_id, version_id, seq, strategy_code, fp_json, rationale, variant, evidence_json))
        db.execute("UPDATE families SET max_version_seq=? WHERE symbol=? AND family_id=?",
                   (seq, symbol, family_id))

    def declare_upgrade(self, symbol: str, family_id: str, version_id: str, rationale: str,
                        tested_variant: str, source_evidence: dict) -> dict:
        """Persist the reason and intended variant before editing the strategy."""
        if not isinstance(rationale, str) or not rationale.strip() or not isinstance(tested_variant, str) or not tested_variant.strip():
            raise LineageError("upgrade requires a rationale and tested_variant before editing")
        rationale, tested_variant = rationale.strip(), tested_variant.strip()
        evidence = _evidence(source_evidence)
        row = self.get_family(symbol, family_id)
        _classification_evidence(row["classification"], evidence)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM upgrade_intents WHERE symbol=? AND family_id=? AND version_id=?",
                          (symbol, family_id, version_id)).fetchone():
                intent = db.execute("SELECT * FROM upgrade_intents WHERE symbol=? AND family_id=? AND version_id=?",
                                    (symbol, family_id, version_id)).fetchone()
                if intent["rationale"] != rationale or intent["tested_variant"] != tested_variant or intent["source_evidence"] != canonical_json(evidence):
                    raise LineageError("upgrade intent is immutable")
                return dict(intent)
            family = db.execute("SELECT upgrades FROM families WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone()
            if db.execute("SELECT 1 FROM holdout_reservations WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone():
                raise LineageError("family cannot be upgraded after holdout reservation/use")
            if family["upgrades"] >= 2:
                raise LineageError("family has reached the two-upgrade limit")
            db.execute("INSERT INTO upgrade_intents(symbol,family_id,version_id,rationale,tested_variant,source_evidence) VALUES(?,?,?,?,?,?)",
                       (symbol, family_id, version_id, rationale, tested_variant, canonical_json(evidence)))
            db.execute("UPDATE families SET upgrades=upgrades+1 WHERE symbol=? AND family_id=?", (symbol, family_id))
            return dict(db.execute("SELECT * FROM upgrade_intents WHERE symbol=? AND family_id=? AND version_id=?",
                                   (symbol, family_id, version_id)).fetchone())

    def migrate_to_tunable(self, symbol: str, family_id: str, *, from_version_id: str, to_version_id: str,
                           strategy_code: str, freeze_fingerprints: dict, version_evidence: dict,
                           rationale: str, tested_variant: str, source_evidence: dict,
                           validation_seen: bool, detail: dict) -> dict:
        """用戶 2026-12-08 裁定：參數全固定（A 類）的家族一律轉成可調參數（B 類）路徑。

        一次交易內完成：家族分類 A→B（已由同家族另一版本轉過則沿用）；把轉換前的舊版本記為「封存歷史」
        （之後不再擋升版、也不佔第一輪三個版本的名額）；登記這次轉換的事前申報。這是流程遷移，
        不計入家族升版次數（12-06 的升版上限不變）。驗證段曾被 A1 九年評估看過整體結果的，記在 validation_seen。
        """
        if not isinstance(rationale, str) or not rationale.strip() or not isinstance(tested_variant, str) or not tested_variant.strip():
            raise LineageError("migration requires a rationale and tested_variant before editing")
        rationale, tested_variant = rationale.strip(), tested_variant.strip()
        evidence = _evidence(source_evidence)
        version_proof = _evidence(version_evidence)
        fingerprints = self._fingerprints(freeze_fingerprints)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            family = db.execute("SELECT * FROM families WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone()
            if family is None:
                raise LineageError("unknown family")
            if db.execute("SELECT 1 FROM holdout_reservations WHERE symbol=? AND family_id=?",
                          (symbol, family_id)).fetchone():
                raise LineageError("family cannot be migrated after holdout reservation/use")
            old = db.execute("SELECT * FROM family_migrations WHERE symbol=? AND family_id=? AND from_version_id=?",
                             (symbol, family_id, from_version_id)).fetchone()
            if family["classification"] == "B" and old is None and not db.execute(
                    "SELECT 1 FROM family_migrations WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone():
                raise LineageError("family is already class B without a recorded migration")
            if family["classification"] not in ("A", "B"):
                raise LineageError("unknown family classification")
            # 轉換前的版本若從未送篩（同家族另一版本送過），這裡補登記，好讓升版申報有來源版本可核對。
            self._ensure_version(db, symbol, family_id, from_version_id, strategy_code, fingerprints, version_proof,
                                 rationale=None, variant=None, is_upgrade=False)
            if old is not None:
                if old["to_version_id"] != to_version_id:
                    raise LineageError("migration target is immutable")
            else:
                if family["classification"] == "A":
                    sealed = [r["version_id"] for r in db.execute(
                        "SELECT version_id FROM versions WHERE symbol=? AND family_id=? ORDER BY sequence",
                        (symbol, family_id))]
                    db.execute("UPDATE families SET classification='B' WHERE symbol=? AND family_id=?", (symbol, family_id))
                else:
                    sealed = [from_version_id]
                db.execute("""INSERT INTO family_migrations(symbol,family_id,from_version_id,to_version_id,
                              from_classification,sealed_versions,validation_seen,detail) VALUES(?,?,?,?,?,?,?,?)""",
                           (symbol, family_id, from_version_id, to_version_id, family["classification"],
                            canonical_json(sealed), int(bool(validation_seen)), canonical_json(detail or {})))
            intent = db.execute("SELECT * FROM upgrade_intents WHERE symbol=? AND family_id=? AND version_id=?",
                                (symbol, family_id, to_version_id)).fetchone()
            if intent is not None:
                if (intent["rationale"] != rationale or intent["tested_variant"] != tested_variant
                        or intent["source_evidence"] != canonical_json(evidence)):
                    raise LineageError("upgrade intent is immutable")
            else:
                # 不遞增 families.upgrades：轉換不佔升版次數。
                db.execute("INSERT INTO upgrade_intents(symbol,family_id,version_id,rationale,tested_variant,source_evidence) VALUES(?,?,?,?,?,?)",
                           (symbol, family_id, to_version_id, rationale, tested_variant, canonical_json(evidence)))
            row = db.execute("SELECT * FROM upgrade_intents WHERE symbol=? AND family_id=? AND version_id=?",
                             (symbol, family_id, to_version_id)).fetchone()
            result = dict(row)
            result["source_evidence"] = json.loads(result["source_evidence"])
            return result

    def family_migrations(self, symbol: str, family_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM family_migrations WHERE symbol=? AND family_id=? ORDER BY created_at",
                              (symbol, family_id)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["sealed_versions"] = json.loads(item["sealed_versions"])
            item["detail"] = json.loads(item["detail"])
            item["validation_seen"] = bool(item["validation_seen"])
            out.append(item)
        return out

    def sealed_versions(self, symbol: str, family_id: str) -> set[str]:
        """轉成可調參數之前的舊版本：保留作歷史，不再擋升版、不佔第一輪名額。"""
        return {v for m in self.family_migrations(symbol, family_id) for v in m["sealed_versions"]}

    def validation_exposure(self, symbol: str, family_id: str) -> dict | None:
        """此家族的驗證段曾在 A1 九年評估中被看過整體結果時，回傳供日後判讀的標記（保留段 2024 起仍乾淨）。"""
        seen = [m for m in self.family_migrations(symbol, family_id) if m["validation_seen"]]
        if not seen:
            return None
        return {"validation_seen_in_a1_nine_year": True,
                "holdout_clean": True,
                "migrated_from": sorted(m["from_version_id"] for m in seen),
                "note": "此家族轉調參前曾以參數全固定的版本做九年整段評估，驗證段的整體結果已被看過；保留段（2024 起）未被使用。"}

    def bind_upgrade(self, symbol: str, family_id: str, version_id: str, strategy_code: str,
                     freeze_fingerprints: dict, source_evidence: dict) -> dict:
        """Bind a previously declared edit to its actual frozen artifact."""
        evidence = _evidence(source_evidence)
        fam = self.get_family(symbol, family_id)
        _classification_evidence(fam["classification"], evidence)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM holdout_reservations WHERE symbol=? AND family_id=?",
                          (symbol, family_id)).fetchone():
                raise LineageError("family cannot be upgraded after holdout reservation/use")
            intent = db.execute("SELECT * FROM upgrade_intents WHERE symbol=? AND family_id=? AND version_id=?",
                                (symbol, family_id, version_id)).fetchone()
            if intent is None:
                raise LineageError("declare_upgrade must be recorded before editing/binding the version")
            self._ensure_version(db, symbol, family_id, version_id, strategy_code,
                                 self._fingerprints(freeze_fingerprints), evidence,
                                 rationale=intent["rationale"], variant=intent["tested_variant"], is_upgrade=True)
            db.execute("UPDATE upgrade_intents SET bound=1 WHERE symbol=? AND family_id=? AND version_id=?",
                       (symbol, family_id, version_id))
            return self.get_family(symbol, family_id, connection=db)

    def upgrade_intent(self, symbol: str, family_id: str, version_id: str) -> dict | None:
        """Read the immutable pre-edit intent for one planned frozen version."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM upgrade_intents WHERE symbol=? AND family_id=? AND version_id=?",
                             (symbol, family_id, version_id)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["source_evidence"] = json.loads(result["source_evidence"])
            return result

    def reserve_first_round(self, symbol: str, family_id: str, version_id: str, request_id: str,
                            freeze_fingerprints: dict, rules_snapshot: RulesSnapshot | dict) -> FirstRoundReservation:
        if not request_id or not request_id.strip():
            raise LineageError("request_id is required")
        fingerprints = self._fingerprints(freeze_fingerprints)
        snap = rules_snapshot.as_dict() if isinstance(rules_snapshot, RulesSnapshot) else rules_snapshot
        self._validate_snapshot(snap)
        fp = canonical_hash({"symbol": symbol, "family_id": family_id, "version_id": version_id,
                             "freeze_fingerprints": fingerprints, "rules": snap})
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM holdout_reservations WHERE symbol=? AND family_id=?",
                          (symbol, family_id)).fetchone():
                raise LineageError("family is closed after holdout reservation; first-round submissions are refused")
            version = db.execute("SELECT freeze_fingerprints FROM versions WHERE symbol=? AND family_id=? AND version_id=?",
                                 (symbol, family_id, version_id)).fetchone()
            if version is None:
                raise LineageError("version must be registered with provenance before first-round reservation")
            if version["freeze_fingerprints"] != canonical_json(fingerprints):
                raise LineageError("reservation fingerprints do not match registered frozen version")
            reserved = [r[0] for r in db.execute("SELECT version_id FROM first_round_reservations WHERE symbol=? AND family_id=?",
                                                 (symbol, family_id))]
            # 轉調參前封存的舊版本（流程遷移，2026-12-08 裁定）不佔三個版本的名額。
            sealed = {v for row in db.execute("SELECT sealed_versions FROM family_migrations WHERE symbol=? AND family_id=?",
                                              (symbol, family_id)) for v in json.loads(row[0])}
            reservation_count = sum(v not in sealed for v in reserved)
            already_reserved = db.execute("SELECT 1 FROM first_round_reservations WHERE symbol=? AND family_id=? AND version_id=?",
                                          (symbol, family_id, version_id)).fetchone()
            if not already_reserved and reservation_count >= 3:
                raise LineageError("family has reached the three-version first-round limit")
            fam = db.execute("SELECT n FROM families WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone()
            if fam["n"] is None:
                current = db.execute("SELECT COALESCE(MAX(n),0)+1 FROM families WHERE symbol=?", (symbol,)).fetchone()[0]
                db.execute("UPDATE families SET n=? WHERE symbol=? AND family_id=?", (current, symbol, family_id))
            existing = db.execute("SELECT * FROM first_round_reservations WHERE symbol=? AND family_id=? AND version_id=?",
                                  (symbol, family_id, version_id)).fetchone()
            if existing:
                if existing["request_id"] != request_id or existing["request_fingerprint"] != fp:
                    raise LineageError("version already reserved; retry must reuse its request_id and inputs")
                rec = existing
            else:
                used = db.execute("SELECT * FROM first_round_reservations WHERE request_id=?", (request_id,)).fetchone()
                if used:
                    raise LineageError("request_id is already bound to a different first-round request")
                db.execute("INSERT INTO first_round_reservations(symbol,family_id,version_id,request_id,request_fingerprint,ruleset_id,rules_hash) VALUES(?,?,?,?,?,?,?)",
                           (symbol, family_id, version_id, request_id, fp, snap["ruleset_id"], snap["config_sha256"]))
                rec = db.execute("SELECT * FROM first_round_reservations WHERE symbol=? AND family_id=? AND version_id=?",
                                 (symbol, family_id, version_id)).fetchone()
            n = db.execute("SELECT n FROM families WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone()[0]
            return FirstRoundReservation(symbol, family_id, version_id, n, rec["request_id"],
                                         rec["request_fingerprint"], rec["ruleset_id"], rec["rules_hash"], rec["created_at"])

    def get_family(self, symbol: str, family_id: str, *, connection=None) -> dict:
        own = connection is None
        db = connection or self._connect()
        try:
            row = db.execute("SELECT * FROM families WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone()
            if row is None:
                raise LineageError("unknown family")
            result = dict(row)
            result["source_evidence"] = json.loads(result["source_evidence"])
            result["versions"] = []
            for version in db.execute("SELECT * FROM versions WHERE symbol=? AND family_id=? ORDER BY sequence", (symbol, family_id)):
                item = dict(version)
                item["freeze_fingerprints"] = json.loads(item["freeze_fingerprints"])
                item["source_evidence"] = json.loads(item["source_evidence"])
                result["versions"].append(item)
            return result
        finally:
            if own:
                db.close()

    def family_n(self, symbol: str, family_id: str) -> int | None:
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT n FROM families WHERE symbol=? AND family_id=?", (symbol, family_id)).fetchone()
            return None if row is None else row["n"]

    def first_round_reservation(self, symbol: str, family_id: str, version_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM first_round_reservations WHERE symbol=? AND family_id=? AND version_id=?",
                             (symbol, family_id, version_id)).fetchone()
            return None if row is None else dict(row)

    def has_strategy(self, symbol: str, strategy_code: str) -> bool:
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM versions WHERE symbol=? AND strategy_code=? LIMIT 1",
                              (symbol, strategy_code)).fetchone() is not None

    def symbols_for_family(self, family_id: str) -> list[str]:
        """Return symbols for an existing family, including cross-generation variants."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT symbol FROM families WHERE family_id=? ORDER BY symbol",
                              (family_id,)).fetchall()
            return [row["symbol"] for row in rows]

    def symbols_for_strategy_code(self, strategy_code: str) -> list[str]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT DISTINCT symbol FROM versions WHERE strategy_code=? ORDER BY symbol",
                              (strategy_code,)).fetchall()
            return [row["symbol"] for row in rows]

    def families_for_strategy_code(self, strategy_code: str) -> set[str]:
        with closing(self._connect()) as db:
            return {row[0] for row in db.execute("SELECT DISTINCT family_id FROM versions WHERE strategy_code=?",
                                                 (strategy_code,))}

    def family_has_holdout(self, symbol: str, family_id: str) -> bool:
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM holdout_reservations WHERE symbol=? AND family_id=?",
                              (symbol, family_id)).fetchone() is not None

    def has_first_round_strategy(self, symbol: str, strategy_code: str) -> bool:
        with closing(self._connect()) as db:
            return db.execute("""SELECT 1 FROM versions v JOIN first_round_reservations r
                                ON r.symbol=v.symbol AND r.family_id=v.family_id AND r.version_id=v.version_id
                                WHERE v.symbol=? AND v.strategy_code=? LIMIT 1""",
                              (symbol, strategy_code)).fetchone() is not None

    def reserve_holdout(self, symbol: str, family_id: str, version_id: str, request_id: str,
                        start_utc: str, end_exclusive_utc: str, rules_snapshot: dict) -> HoldoutReservation:
        """Durably reserve a family's sole holdout before any holdout data is read."""
        self._validate_snapshot(rules_snapshot)
        if rules_snapshot["ruleset_id"] != "two_round_v2" or not rules_snapshot["enabled"]:
            raise LineageError("holdout service requires an enabled v2 rules snapshot")
        if not request_id or not request_id.strip() or not start_utc or not end_exclusive_utc:
            raise LineageError("invalid holdout request id or UTC interval")
        try:
            start = datetime.fromisoformat(str(start_utc).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(end_exclusive_utc).replace("Z", "+00:00"))
            if start.tzinfo is None or end.tzinfo is None or not start < end:
                raise ValueError
            start = start.astimezone(timezone.utc)
        except (TypeError, ValueError):
            raise LineageError("holdout interval must be timezone-aware UTC and end after start") from None
        expected_start = rules_snapshot["config"]["intervals"]["holdout"]["start"]
        if start.isoformat().replace("+00:00", "Z") != expected_start:
            raise LineageError("holdout start must match the precommitted UTC boundary")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM versions WHERE symbol=? AND family_id=? AND version_id=?",
                          (symbol, family_id, version_id)).fetchone() is None:
                raise LineageError("holdout version is not registered in the family ledger")
            first_round = db.execute("SELECT 1 FROM first_round_reservations WHERE symbol=? AND family_id=? AND version_id=?",
                                     (symbol, family_id, version_id)).fetchone()
            if first_round is None:
                raise LineageError("family version has no first-round reservation")
            if db.execute("SELECT 1 FROM holdout_reservations WHERE symbol=? AND family_id=?",
                          (symbol, family_id)).fetchone():
                raise LineageError("family holdout is already reserved or consumed; it cannot be retried")
            reservation_id = secrets.token_urlsafe(32)
            db.execute("INSERT INTO holdout_reservations(reservation_id,symbol,family_id,version_id,request_id,start_utc,end_exclusive_utc,ruleset_id,rules_hash) VALUES(?,?,?,?,?,?,?,?,?)",
                       (reservation_id, symbol, family_id, version_id, request_id.strip(), start_utc,
                        end_exclusive_utc, rules_snapshot["ruleset_id"], rules_snapshot["config_sha256"]))
            row = db.execute("SELECT * FROM holdout_reservations WHERE reservation_id=?", (reservation_id,)).fetchone()
            return HoldoutReservation(row["reservation_id"], row["symbol"], row["family_id"], row["version_id"],
                                      row["request_id"], row["start_utc"], row["end_exclusive_utc"], row["ruleset_id"],
                                      row["rules_hash"], row["created_at"])

    def consume_holdout(self, reservation_id: str, *, symbol: str, family_id: str,
                        version_id: str, strategy_code: str) -> dict:
        """Single-use receipt check used by the common backtest guard."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM holdout_reservations WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None or row["status"] != "reserved":
                raise LineageError("holdout receipt is missing, already used, or fail-closed")
            version = db.execute("SELECT strategy_code FROM versions WHERE symbol=? AND family_id=? AND version_id=?",
                                 (symbol, family_id, version_id)).fetchone()
            if (row["symbol"], row["family_id"], row["version_id"]) != (symbol, family_id, version_id):
                raise LineageError("holdout receipt identity does not match symbol/family/version")
            if version is None or version["strategy_code"] != strategy_code:
                raise LineageError("holdout receipt strategy code does not match its frozen version")
            db.execute("UPDATE holdout_reservations SET status='consumed',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE reservation_id=?",
                       (reservation_id,))
            return dict(row)

    def fail_holdout(self, reservation_id: str, detail: str) -> None:
        """Close a reserved family after any failed/interrupted second-round attempt."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM holdout_reservations WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None:
                raise LineageError("unknown holdout reservation")
            if row["status"] in ("reserved", "consumed"):
                db.execute("UPDATE holdout_reservations SET status='failed_closed',detail=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE reservation_id=?",
                           (str(detail)[:2000], reservation_id))

    def release_holdout(self, reservation_id: str, reason: str) -> bool:
        """Release a reservation whose holdout was never read (still 'reserved', not consumed).

        Only for transient/environmental failures before the backtest guard consumed the
        receipt. The release is recorded permanently in ``holdout_releases``; a consumed or
        fail-closed reservation can never be released.
        """
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM holdout_reservations WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None or row["status"] != "reserved":
                return False
            db.execute("""INSERT INTO holdout_releases(reservation_id,symbol,family_id,version_id,request_id,
                          start_utc,end_exclusive_utc,ruleset_id,rules_hash,reserved_at,reason)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                       (row["reservation_id"], row["symbol"], row["family_id"], row["version_id"], row["request_id"],
                        row["start_utc"], row["end_exclusive_utc"], row["ruleset_id"], row["rules_hash"],
                        row["created_at"], str(reason)[:2000]))
            db.execute("DELETE FROM holdout_reservations WHERE reservation_id=? AND status='reserved'",
                       (reservation_id,))
            return True

    def holdout_releases(self, symbol: str, family_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM holdout_releases WHERE symbol=? AND family_id=? ORDER BY released_at",
                (symbol, family_id)).fetchall()]

    def holdout_reservation(self, reservation_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM holdout_reservations WHERE reservation_id=?", (reservation_id,)).fetchone()
            return None if row is None else dict(row)

    @staticmethod
    def _validate_snapshot(snap: Any) -> None:
        if not isinstance(snap, dict) or not {"ruleset_id", "config_sha256", "config", "enabled", "mode"} <= snap.keys():
            raise LineageError("a complete rules snapshot is required")
        digest = snap["config_sha256"]
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest) or canonical_hash(snap["config"]) != digest:
            raise LineageError("rules snapshot is missing a valid hash or its config hash does not match")
        if not isinstance(snap["enabled"], bool):
            raise LineageError("rules snapshot enabled must be explicit")
        wanted = ("two_round_v2", "v2") if snap["enabled"] else ("legacy_five_gate_v1", "legacy")
        if (snap["ruleset_id"], snap["mode"]) != wanted:
            raise LineageError("rules snapshot routing mode does not match its enabled flag")
