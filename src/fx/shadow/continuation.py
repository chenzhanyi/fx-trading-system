"""One-time guarded replay for the 2026 Real03 shadow-feed continuation."""
from __future__ import annotations

import hashlib
import json
import os
import fcntl
import sqlite3
import shutil
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

import pandas as pd

from ..backtest.ledger import _jsonable
from ..bridge.hourly_spread import load_profile_config, profile_store_path
from .journal import encode
from .runner import Pipeline, journals, reconcile


class GapReplayRelease:
    """Pre-compare, back up, incrementally replay and post-compare the four ledgers once."""

    protected_symbols = ("XAUUSD", "EURUSD")
    target_symbols = {
        "EURUSD": ("fxcm-eur-cz1", "fxcm-eur-ma"),
        "XAUUSD": ("fxcm-xau-ma", "auto-yt-b60b-zn-3ne-639d-i01-v1-xauusd"),
    }
    target_pipeline_ids = tuple(name for names in target_symbols.values() for name in names)

    @classmethod
    def pipeline_ids_for_symbols(cls, symbols):
        selected = set(symbols)
        return tuple(name for symbol, names in cls.target_symbols.items()
                     if symbol in selected for name in names)

    def __init__(self, profile_sha256: str, *, symbols=None):
        policy, config_sha = load_profile_config()
        self.policy = policy
        self.config_sha256 = config_sha
        self.profile_sha256 = profile_sha256
        self.target_symbols_selected = tuple(self.protected_symbols if symbols is None else symbols)
        if not self.target_symbols_selected or set(self.target_symbols_selected) - set(self.protected_symbols):
            raise ValueError("invalid continuation symbol subset")
        self.target_pipeline_ids = self.pipeline_ids_for_symbols(self.target_symbols_selected)
        self.state_dir = profile_store_path(config_sha).parent
        suffix = "" if set(self.target_symbols_selected) == set(self.protected_symbols) else (
            "." + "-".join(sorted(self.target_symbols_selected)))
        self.path = self.state_dir / f"{profile_sha256}{suffix}.replay.json"
        self.backup_path = self.state_dir / "backups" / f"{profile_sha256}{suffix}"
        self._state = None
        self._restart_check = True

    def _write(self, state: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        payload = json.dumps(_jsonable(state), ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        with temp.open("x", encoding="utf-8") as stream:
            stream.write(payload + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, self.path)
        self._state = state

    @staticmethod
    def _logical_hash(journal) -> str:
        snapshot = journal.read_snapshot(limit=-1, replay=True)
        payload = {
            "config": snapshot["config"], "status": snapshot["status"],
            "trades": snapshot["trades"], "orders": snapshot["orders"], "rejects": snapshot["rejects"],
            "skips": snapshot["skips"], "market": snapshot["market"].to_dict("records"),
            "strategy_sha256": hashlib.sha256(journal.strategy_bytes()).hexdigest(),
        }
        return hashlib.sha256(encode(payload).encode("utf-8")).hexdigest()

    @staticmethod
    def _file_manifest(root: Path) -> dict[str, str]:
        manifest = {}
        for item in sorted(root.rglob("*")):
            relative = str(item.relative_to(root))
            if item.is_symlink():
                manifest[relative] = "symlink:" + os.readlink(item)
            elif item.is_file():
                manifest[relative] = hashlib.sha256(item.read_bytes()).hexdigest()
        return manifest

    @staticmethod
    def _metadata_manifest(root: Path) -> dict[str, str]:
        return {name: digest for name, digest in GapReplayRelease._file_manifest(root).items()
                if Path(name).name != "ledger.sqlite3" and not name.endswith(("-wal", "-shm"))}

    def _backup(self, root: Path) -> dict:
        source = root.resolve(strict=True)
        source_metadata = self._metadata_manifest(source)
        dest = self.backup_path / "shadow"
        manifest_path = self.backup_path / "manifest.json"
        self.backup_path.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            actual = self._file_manifest(dest)
            if (actual != manifest.get("files")
                    or source_metadata != manifest.get("source_metadata_files")):
                raise ValueError("existing shadow backup does not match its manifest")
            return {"path": str(dest), "manifest_sha256": hashlib.sha256(
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                "source_root": str(source), "reused": True}

        temp = self.backup_path.with_name(f".{self.backup_path.name}.{uuid.uuid4().hex}.tmp")
        temp.mkdir()
        try:
            def ignore_sqlite_ephemera(directory, names):
                return [name for name in names if name == "ledger.sqlite3" or name.endswith(("-wal", "-shm"))]
            shutil.copytree(source, temp / "shadow", symlinks=True, ignore=ignore_sqlite_ephemera)
            for source_db in source.rglob("ledger.sqlite3"):
                destination_db = temp / "shadow" / source_db.relative_to(source)
                destination_db.parent.mkdir(parents=True, exist_ok=True)
                source_uri = source_db.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(source_uri, uri=True)) as src_db, closing(sqlite3.connect(destination_db)) as dst_db:
                    src_db.backup(dst_db)
            copied_files = self._file_manifest(temp / "shadow")
            if self._metadata_manifest(temp / "shadow") != source_metadata:
                raise ValueError("shadow backup metadata manifest differs from source")
            manifest = {"source_root": str(source), "source_metadata_files": source_metadata,
                        "files": copied_files}
            encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            (temp / "manifest.json").write_text(encoded + "\n", encoding="utf-8")
            os.replace(temp, self.backup_path)
        except BaseException:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        return {"path": str(dest), "manifest_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
                "source_root": str(source), "reused": False}

    @staticmethod
    @contextmanager
    def _enroll_lock(root: Path):
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".auto-enroll.lock").open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    @staticmethod
    def _integrity(path: Path) -> str:
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return db.execute("PRAGMA integrity_check").fetchone()[0]

    @staticmethod
    def _compare_all(current, closures):
        output = {}
        passed = True
        for journal in current:
            cfg, _ = journal.info()
            result = reconcile(journal, closures.get((cfg["source"], cfg["symbol"]), ()))
            output[journal.directory.name] = result
            passed &= result.get("passed") is True
        return passed, output

    def _start(self, root: Path, current: list, closures: dict, cutoff: str) -> dict:
        found = {journal.directory.name: journal for journal in current}
        missing = sorted(set(self.target_pipeline_ids) - set(found))
        if missing:
            state = {"schema_version": 1, "state": "missing_ledgers", "config_sha256": self.config_sha256,
                     "profile_sha256": self.profile_sha256, "profile_path": str(profile_store_path(self.config_sha256)),
                     "cutoff_utc": cutoff, "shadow_root": str(root),
                     "resolved_shadow_root": str(root.resolve()), "missing_pipeline_ids": missing}
            self._write(state)
            return state
        current = [found[name] for name in self.target_pipeline_ids]
        for journal in current:
            cfg, _ = journal.info()
            if cfg.get("symbol") not in self.protected_symbols:
                raise ValueError("shadow ledger set contains an out-of-scope symbol")
            expected_symbol = next((symbol for symbol, names in self.target_symbols.items()
                                    if journal.directory.name in names), None)
            if (set(self.target_symbols_selected) != set(self.protected_symbols)
                    and expected_symbol is not None and cfg.get("symbol") != expected_symbol):
                raise ValueError("continuation ledger symbol does not match its fixed pipeline ID")
            if cfg.get("source") != "fxcm-usddemo02":
                raise ValueError("shadow source does not match the fixed primary route")
        before_passed, before_compare = self._compare_all(current, closures)
        state = {"schema_version": 1, "state": "precompare_failed" if not before_passed else "running",
                 "config_sha256": self.config_sha256, "profile_sha256": self.profile_sha256,
                 "profile_path": str(profile_store_path(self.config_sha256)), "cutoff_utc": cutoff,
                 "shadow_root": str(root), "resolved_shadow_root": str(root.resolve()),
                 "before_compare": before_compare, "pipelines": {}}
        if not before_passed:
            state["error"] = "pre-replay compare failed; no ledger changes were made"
            self._write(state)
            return state
        pre_hashes = {journal.directory.name: self._logical_hash(journal) for journal in current}
        try:
            state["backup"] = self._backup(root)
            backup_root = Path(state["backup"]["path"])
            for backup_ledger_path in backup_root.rglob("ledger.sqlite3"):
                if self._integrity(backup_ledger_path) != "ok":
                    raise ValueError(f"backup SQLite integrity check failed: {backup_ledger_path.parent.name}")
            for journal in current:
                backup_ledger = backup_root / journal.directory.name
                backup_journal = type(journal)(backup_ledger)
                if self._logical_hash(backup_journal) != pre_hashes[journal.directory.name]:
                    raise ValueError(f"backup logical hash mismatch: {journal.directory.name}")
        except Exception as exc:
            state["state"] = "backup_failed"
            state["error"] = f"{type(exc).__name__}: {exc}"
            self._write(state)
            return state
        for journal in current:
            state["pipelines"][journal.directory.name] = {
                "state": "pending", "pre_sha256": pre_hashes[journal.directory.name],
                "last_sha256": pre_hashes[journal.directory.name], "as_of": journal.info()[1].get("as_of")}
        self._write(state)
        return state

    def advance(self, root: Path, live, workers: dict, *, closures: dict, delay_s: float,
                broker_empty, attempt_at, incremental_bars=False,
                incremental_bars_audit_every=0) -> dict:
        cutoff = pd.to_datetime(self.policy["gap_end_exclusive_utc"], utc=True).isoformat()
        tick_horizon = cutoff
        attempt_time = pd.to_datetime(attempt_at, utc=True)
        attempt_minute = attempt_time.floor("min").isoformat()
        if set(self.target_symbols_selected) != set(self.protected_symbols) and not self.path.exists():
            # A completed historical full release already covers each subset. Reuse
            # it only when its profile, cutoff, resolved root, and target records match.
            full_path = self.state_dir / f"{self.profile_sha256}.replay.json"
            if full_path.is_file():
                legacy = json.loads(full_path.read_text(encoding="utf-8"))
                required = set(self.target_pipeline_ids)
                progress = legacy.get("pipelines") or {}
                if (legacy.get("state") == "complete"
                        and legacy.get("config_sha256") == self.config_sha256
                        and legacy.get("profile_sha256") == self.profile_sha256
                        and legacy.get("cutoff_utc") == cutoff
                        and Path(legacy.get("resolved_shadow_root", "")) == root.resolve()
                        and required <= set(progress)
                        and all(progress[name].get("state") == "caught_up" for name in required)):
                    return {**legacy, "pipelines": {name: progress[name] for name in self.target_pipeline_ids}}
        if self.path.exists():
            state = self._state or json.loads(self.path.read_text(encoding="utf-8"))
            self._state = state
            if (state.get("config_sha256") != self.config_sha256
                    or state.get("profile_sha256") != self.profile_sha256
                    or state.get("cutoff_utc") != cutoff
                    or Path(state.get("resolved_shadow_root", "")) != root.resolve()):
                return {"state": "halted", "error": "release marker scope/cutoff mismatch"}
            all_journals = list(journals(root))
        else:
            with self._enroll_lock(root):
                all_journals = list(journals(root))
                state = self._start(root, all_journals, closures, cutoff)
            self._restart_check = False
        if state["state"] != "running":
            return state

        found = {journal.directory.name: journal for journal in all_journals}
        missing = sorted(set(self.target_pipeline_ids) - set(found))
        if missing:
            state.update(state="halted", missing_pipeline_ids=missing,
                         error="required continuation ledger disappeared")
            self._write(state)
            return state
        current = [found[name] for name in self.target_pipeline_ids]
        from .execution import IncrementalAuditError
        for journal in current:
            _, committed_status = journal.info()
            diagnostic = committed_status.get("error", "")
            if isinstance(diagnostic, str) and diagnostic.startswith(IncrementalAuditError.PREFIX):
                progress = state["pipelines"].get(journal.directory.name, {})
                progress.update(state="halted", error=diagnostic)
                progress["last_sha256"] = self._logical_hash(journal)
                state.update(state="halted", error=f"{journal.directory.name}: {diagnostic}")
                self._write(state)
                return state
        if set(self.target_symbols_selected) != set(self.protected_symbols):
            for journal in current:
                cfg, _ = journal.info()
                expected = next(symbol for symbol, names in self.target_symbols.items()
                                if journal.directory.name in names)
                if cfg.get("symbol") != expected:
                    state.update(state="halted", error=(
                        f"continuation ledger symbol does not match its fixed pipeline ID: {journal.directory.name}"))
                    self._write(state)
                    return state

        if not self._restart_check and state.get("last_attempt_minute") == attempt_minute:
            return state
        if state.get("backup"):
            manifest = self.backup_path / "manifest.json"
            if (not manifest.is_file()
                    or hashlib.sha256(manifest.read_bytes().rstrip(b"\n")).hexdigest()
                    != state["backup"].get("manifest_sha256")):
                state.update(state="halted", error="shadow backup/manifest missing or changed")
                self._write(state)
                return state

        if self._restart_check:
            for journal in current:
                name = journal.directory.name
                progress = state["pipelines"].get(name)
                if progress is None:
                    state.update(state="halted", error=f"unexpected target pipeline {name}")
                    self._write(state)
                    return state
                current_hash = self._logical_hash(journal)
                expected_hash = progress.get("last_sha256", progress.get("pre_sha256"))
                if current_hash != expected_hash:
                    if progress.get("state") != "in_flight":
                        state.update(state="halted", error=f"unexpected ledger change before replay: {name}")
                        self._write(state)
                        return state
                    cfg, _ = journal.info()
                    recovered = reconcile(journal, closures.get((cfg["source"], cfg["symbol"]), ()))
                    if recovered.get("passed") is not True:
                        state.update(state="halted", error=f"in-flight replay is inconsistent: {name}",
                                     recovery_compare=recovered)
                        self._write(state)
                        return state
                    status = journal.info()[1]
                    as_of = status.get("as_of")
                    caught_up = bool(as_of and pd.Timestamp(as_of) >= pd.Timestamp(cutoff))
                    progress.update(state="caught_up" if caught_up else "pending",
                                    last_sha256=current_hash, as_of=as_of,
                                    gap=status.get("gap"), recovered_after_crash=True)
                    self._write(state)
            self._restart_check = False

        state["last_attempt_minute"] = attempt_minute
        self._write(state)
        for journal in current:
            name = journal.directory.name
            progress = state["pipelines"].get(name)
            if progress is None:
                state.update(state="halted", error=f"unexpected target pipeline {name}")
                self._write(state)
                return state
            if progress.get("state") == "caught_up":
                continue
            from .edge_apply import tick_lock
            from .handoff import blocks_mac
            with tick_lock(root, name) as held:
                if not held or blocks_mac(root, name):
                    continue
                expected_hash = progress.get("last_sha256", progress.get("pre_sha256"))
                progress.update(state="in_flight", started_at_utc=attempt_minute,
                                replay_cutoff_utc=cutoff, tick_horizon_utc=tick_horizon)
                self._write(state)
                worker = workers.get(name)
                try:
                    if worker is None:
                        worker = Pipeline(journal, live, closures=closures, delay_s=delay_s,
                                          broker_empty=broker_empty, incremental_bars=incremental_bars,
                                          incremental_bars_audit_every=incremental_bars_audit_every)
                        workers[name] = worker
                    old_status = encode(worker.status)
                    worker.tick(now=attempt_time, market_end=tick_horizon)
                except Exception as exc:
                    failed_worker = workers.pop(name, None)
                    if failed_worker is not None and hasattr(failed_worker, "close"):
                        failed_worker.close()
                    from .execution import IncrementalAuditError
                    if isinstance(exc, IncrementalAuditError):
                        _, committed_status = journal.info()
                        detail = committed_status.get("error")
                        if not isinstance(detail, str) or not detail.startswith(IncrementalAuditError.PREFIX):
                            detail = str(exc)
                        progress.update(state="halted", error=detail)
                        state.update(state="halted", error=f"{name}: {detail}")
                    else:
                        progress.update(state="retry_error", error=f"{type(exc).__name__}: {exc}")
                    progress["last_sha256"] = self._logical_hash(journal)
                    self._write(state)
                    return state
                status = journal.info()[1]
                as_of = status.get("as_of")
                caught_up = bool(as_of and pd.Timestamp(as_of) >= pd.Timestamp(cutoff))
                status_changed = encode(worker.status) != old_status
                progress.update(state="caught_up" if caught_up else "pending",
                                last_sha256=self._logical_hash(journal) if status_changed else expected_hash,
                                as_of=as_of, gap=status.get("gap"), error=None)
                self._write(state)

        if any(item["state"] != "caught_up" for item in state["pipelines"].values()):
            return state
        passed, after_compare = self._compare_all(current, closures)
        state["after_compare"] = after_compare
        for journal in current:
            status = journal.info()[1]
            progress = state["pipelines"][journal.directory.name]
            progress["after_sha256"] = self._logical_hash(journal)
            progress["as_of"] = status.get("as_of")
            progress["gap"] = status.get("gap")
        state["state"] = "complete" if passed else "postcompare_failed"
        if not passed:
            state["error"] = "post-replay compare failed; automatic replay stopped"
        state["completed_at_utc"] = attempt_minute
        self._write(state)
        return state
