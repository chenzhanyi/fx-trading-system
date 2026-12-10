"""Deterministic coordinator for the single portfolio simulation account.

The coordinator reads shadow journals but never writes to them. Account inputs (including
wall clock observations and operator controls) are stored before their outputs so replay has
the exact facts that were available to the live process.
"""
from __future__ import annotations

import datetime as dt
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import fcntl
import zlib
import pandas as pd
from pathlib import Path

from ..backtest.costs import floor_lots
from .config import Config, digest, time_ns
from .store import (Store, encode, has_table, pack_source_event, text_hash, unpack_source_event,
                    validate_database_path)


MANUAL_MODES = ("allow", "reduce_only", "halted")


def _now_ns(now=None):
    if now is None:
        return int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000_000)
    if isinstance(now, int):
        return now
    if isinstance(now, dt.datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return int(now.timestamp() * 1_000_000_000)
    if isinstance(now, str):
        return time_ns(now)
    raise TypeError("now must be UTC ISO time, aware datetime, or nanoseconds")


class Account:
    """One simulated portfolio account, serialized by SQLite BEGIN IMMEDIATE."""

    # 每推進這麼多個來源事件存一個重放檢查點（約一天的 60 秒巡檢）；只保留最近幾個。
    CHECKPOINT_EVERY = 1440
    CHECKPOINT_KEEP = 3
    _CHECKPOINT_TABLES = ("state", "cursors", "reservations", "decisions", "fills")
    _APPEND_ONLY_TABLES = ("signals", "market_bars")

    def __init__(self, cfg, database, journals, *, pause=None, capture_pause=None, fault=None, read_only=False,
                 protected_roots=()):
        self.cfg = cfg if isinstance(cfg, Config) else (
            Config.from_settings(cfg) if isinstance(cfg, dict) and "risk_account" in cfg else Config.from_dict(cfg))
        if not self.cfg.enabled:
            raise ValueError("portfolio risk account is disabled")
        self.database = validate_database_path(database, protected_roots, inspect_schema=False)
        self.protected_roots = tuple(protected_roots)
        self.journals = journals if callable(journals) else tuple(journals)
        self.pause = pause
        self._capture_pause = capture_pause
        self.fault = fault
        self.read_only = read_only
        self._pending_cfg = None
        self._guard_shadow_paths()
        if read_only:
            validate_database_path(self.database, self.protected_roots, inspect_schema=True)
            if not self.database.is_file():
                raise FileNotFoundError(self.database)
            self.store = None
            with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
                pinned = self._pinned_state(db)
            self._adopt_pinned_config(pinned)
            self._source_effective_ns = self._origin_effective_ns(pinned)
            return
        self.store = Store(self.database, protected_roots=self.protected_roots)
        with self.store.transaction() as db:
            pinned = self._pinned_state(db)
            self._adopt_pinned_config(pinned)
            db.execute("INSERT OR IGNORE INTO state VALUES('config_hash',?)", (encode(self.cfg.config_hash),))
            db.execute("INSERT OR IGNORE INTO state VALUES('config',?)", (encode(self.cfg.normalized()),))
            self._source_effective_ns = self._origin_effective_ns(self._pinned_state(db))
            db.execute("INSERT OR IGNORE INTO state VALUES('equity',?)", (encode(self.cfg.initial_balance),))
            db.execute("INSERT OR IGNORE INTO state VALUES('realized_equity',?)", (encode(self.cfg.initial_balance),))
            db.execute("INSERT OR IGNORE INTO state VALUES('peak_equity',?)", (encode(self.cfg.initial_balance),))
            db.execute("INSERT OR IGNORE INTO state VALUES('drawdown_reference',?)", (encode(self.cfg.initial_balance),))
            db.execute("INSERT OR IGNORE INTO state VALUES('day_start_equity',?)", (encode(self.cfg.initial_balance),))
            db.execute("INSERT OR IGNORE INTO state VALUES('day',?)", (encode(None),))
            db.execute("INSERT OR IGNORE INTO state VALUES('halted','false')")
            db.execute("INSERT OR IGNORE INTO state VALUES('included','{}')")
            db.execute("INSERT OR IGNORE INTO state VALUES('membership_since','{}')")
            db.execute("INSERT OR IGNORE INTO state VALUES('positions','{}')")
            db.execute("INSERT OR IGNORE INTO state VALUES('orders','{}')")
            db.execute("INSERT OR IGNORE INTO state VALUES('blocked_signals','{}')")
            db.execute("INSERT OR IGNORE INTO state VALUES('ready','false')")
            db.execute("INSERT OR IGNORE INTO state VALUES('snapshot_complete','false')")
            db.execute("INSERT OR IGNORE INTO state VALUES('last_input_ns','0')")

    @staticmethod
    def _pinned_state(db):
        return {k: json.loads(v) for k, v in db.execute(
            "SELECT key,value FROM state WHERE key IN ('config','config_hash','config_history')")}

    @staticmethod
    def _history_entry(cfg, applied_ns):
        return {"version": cfg.version, "config_hash": cfg.config_hash, "effective_from": cfg.effective_from,
                "applied_ns": applied_ns}

    def _adopt_pinned_config(self, pinned):
        """Keep the persisted configuration; a newer version waits for its effective time.

        A changed configuration must carry a higher version. It is applied by an explicit
        config_migration input at the first account input at or after its effective_from,
        so earlier decisions keep the configuration they were made under (replay included).
        """
        stored_hash = pinned.get("config_hash")
        if stored_hash is None or stored_hash == self.cfg.config_hash:
            return
        try:
            stored = Config.from_dict(pinned.get("config"))
        except (TypeError, ValueError) as exc:
            raise ValueError("account configuration is pinned; persisted configuration is unreadable") from exc
        if stored.config_hash != stored_hash:
            raise ValueError("account configuration is pinned; persisted configuration does not match its hash")
        if self.cfg.version <= stored.version:
            raise ValueError("account configuration is pinned; create an explicit versioned config migration "
                             f"（風控設定已變更，version 須大於帳戶現用的 {stored.version}，並設定 effective_from）")
        if self.cfg.initial_balance != stored.initial_balance:
            raise ValueError("account configuration is pinned; initial_balance cannot change after the account started")
        self._pending_cfg, self.cfg = self.cfg, stored

    def _origin_effective_ns(self, pinned):
        """Source filtering and default membership stay anchored to the account's first configuration."""
        history = pinned.get("config_history")
        if isinstance(history, list) and history and isinstance(history[0], dict):
            return time_ns(history[0]["effective_from"])
        stored = pinned.get("config")
        if isinstance(stored, dict) and stored.get("effective_from"):
            return time_ns(stored["effective_from"])
        return self.cfg.effective_ns

    def _migrate_config(self, db, payload, at):
        """Apply one persisted config_migration input (live and replay share this path)."""
        current = json.loads(db.execute("SELECT value FROM state WHERE key='config_hash'").fetchone()[0])
        if payload.get("from_hash") != current:
            raise ValueError("config migration does not follow the persisted account configuration")
        new = Config.from_dict(payload["config"])
        if new.config_hash != payload.get("to_hash"):
            raise ValueError("config migration payload does not match its configuration hash")
        # 配置版本史只在第一次遷移時建立（未遷移的帳戶狀態與舊版逐鍵相同）：
        # 第一項是帳戶開始時的配置，之後每次遷移追加一項（含實際生效的輸入時刻）。
        row = db.execute("SELECT value FROM state WHERE key='config_history'").fetchone()
        history = json.loads(row[0]) if row else [self._history_entry(self.cfg, None)]
        history.append(self._history_entry(new, int(at)))
        self._set(db, "config_history", history)
        self._set(db, "config", new.normalized())
        self._set(db, "config_hash", new.config_hash)
        self.cfg = new
        if self._pending_cfg is not None and self._pending_cfg.config_hash == new.config_hash:
            self._pending_cfg = None

    def _apply_pending_config(self, at):
        pending = self._pending_cfg
        if pending is None or getattr(self, "_replaying", False) or int(at) < pending.effective_ns:
            return
        payload = {"from_hash": self.cfg.config_hash, "from_version": self.cfg.version,
                   "from_config": self.cfg.normalized(),
                   "to_hash": pending.config_hash, "to_version": pending.version, "config": pending.normalized()}
        with self.store.transaction() as db:
            db.execute("INSERT INTO account_events(at_ns,kind,payload,input_hash) VALUES(?,?,?,?)",
                       (int(at), "config_migration", encode(payload), digest(["config_migration", payload, int(at)])))
            self._migrate_config(db, payload, int(at))

    def _guard_shadow_paths(self):
        """Never let the account database alias or live under a shadow journal directory."""
        paths = []
        js = self.journals() if callable(self.journals) else self.journals
        for journal in js:
            p = getattr(journal, "path", None)
            if p is not None:
                paths.append(Path(p).expanduser().resolve())
                paths.append(Path(p).expanduser().resolve().parent)
        for p in paths:
            try:
                if self.database == p or self.database.is_relative_to(p):
                    raise ValueError("組合帳戶資料庫不可位於策略影子賬本路徑內")
                if self.database.exists() and p.exists() and os.path.samefile(self.database, p):
                    raise ValueError("組合帳戶資料庫不可與策略影子賬本共用檔案")
            except OSError:
                pass

    def _channels(self):
        return list(self.journals() if callable(self.journals) else self.journals)

    def _pause_for_read(self):
        return self._capture_pause() if self._capture_pause is not None else self.pause

    def _lock(self):
        self.database.parent.mkdir(parents=True, exist_ok=True)
        return (self.database.with_suffix(self.database.suffix + ".lock")).open("a+")

    def _state(self, db):
        return {k: json.loads(v) for k, v in db.execute("SELECT key,value FROM state")}

    def _state_snapshot(self):
        with sqlite3.connect(f"file:{self.database}?mode=ro", uri=True) as db:
            return {k: json.loads(v) for k, v in db.execute("SELECT key,value FROM state")}

    def _load_replay_inputs(self, db, *, use_checkpoint=False):
        end_event_id = int(db.execute("SELECT COALESCE(MAX(id),0) FROM account_events").fetchone()[0])
        checkpoint = None
        if use_checkpoint and has_table(db, "replay_checkpoints"):
            row = db.execute("SELECT event_id,body,body_hash FROM replay_checkpoints WHERE event_id<=? "
                             "ORDER BY event_id DESC LIMIT 1", (end_event_id,)).fetchone()
            if row is not None:
                text = zlib.decompress(row[1]).decode("utf-8")
                if text_hash(text) != row[2]:
                    raise ValueError(f"replay checkpoint {row[0]} is corrupt")
                checkpoint = {"event_id": int(row[0]), "body": json.loads(text), "body_hash": row[2],
                              "source": self.database}
        start = checkpoint["event_id"] if checkpoint else 0
        inputs = db.execute("SELECT id,at_ns,kind,payload,input_hash FROM account_events WHERE id>? AND id<=? "
                            "ORDER BY id", (start, end_event_id)).fetchall()
        cutovers = db.execute("SELECT id,at_ns,kind,payload,input_hash FROM account_events "
                              "WHERE kind='legacy_quote_cutover' AND id<=? ORDER BY id", (end_event_id,)).fetchall()
        first_migration = db.execute("SELECT payload FROM account_events WHERE kind='config_migration' AND id<=? "
                                     "ORDER BY id LIMIT 1", (end_event_id,)).fetchone()
        decisions = db.execute("SELECT decision_id,channel,signal_id,event_ns,config_hash,input_hash,pre_risk,post_risk,first_reason,reasons,phase,payload FROM decisions").fetchall()
        reservations = {r[0]: r for r in db.execute(
            "SELECT decision_id,channel,signal_id,state,payload,created_ns FROM reservations")}
        return {"end_event_id": end_event_id, "inputs": inputs, "cutovers": cutovers, "checkpoint": checkpoint,
                "initial_config": json.loads(first_migration[0])["from_config"] if first_migration else None,
                "decisions_for_replay": decisions, "reservations_for_replay": reservations}

    def _read_compare_snapshot(self, *, use_checkpoint=True):
        """Capture replay inputs and live checkpoint in one read transaction."""
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            snapshot = self._load_replay_inputs(db, use_checkpoint=use_checkpoint)
            snapshot["status"] = Store.read_snapshot(db)
        stored_hash = snapshot["status"]["state"].get("config_hash")
        snapshot["config_hash"] = json.loads(stored_hash) if stored_hash is not None else self.cfg.config_hash
        if snapshot["config_hash"] != self.cfg.config_hash:
            raise ValueError("configured account hash does not match persisted account")
        return snapshot

    def _set(self, db, key, value):
        db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, encode(value)))

    def status(self):
        if self.store is None:
            with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                snap = Store.read_snapshot(db)
        else:
            snap = self.store.read()
        stored_hash = snap["state"].get("config_hash")
        if stored_hash is not None and json.loads(stored_hash) != self.cfg.config_hash:
            raise ValueError("configured account hash does not match persisted account")
        return {"account_id": "portfolio-1", "config_hash": self.cfg.config_hash,
                "state": {k: json.loads(v) for k, v in snap["state"].items()},
                "cursors": {k: json.loads(v) for k, v in snap["cursors"].items()},
                "decisions": snap["decisions"], "fills": snap["fills"], "reservations": snap["reservations"]}

    @staticmethod
    def _decode_observation_event(payload):
        """Read current account-event envelopes and legacy list payloads."""
        if isinstance(payload, list):
            # Historical events omit the revaluation marker and retain their
            # original risk calculation during replay.
            return payload, None, None, False
        if isinstance(payload, dict) and isinstance(payload.get("observations"), list):
            recovery = payload.get("account_recovery_decision_ns")
            if recovery is not None and (isinstance(recovery, bool) or not isinstance(recovery, int)):
                raise ValueError("invalid account recovery timestamp in source observation")
            lagged = payload.get("account_lagged")
            if lagged is not None and not isinstance(lagged, bool):
                raise ValueError("invalid account lag flag in source observation")
            revalue = payload.get("account_revalue_existing_usd", False)
            if not isinstance(revalue, bool):
                raise ValueError("invalid exposure revaluation flag in source observation")
            return payload["observations"], recovery, lagged, revalue
        raise ValueError("invalid source observation event payload")

    def _drain_pending_observation(self):
        """Finish the last durable observation before accepting a later input.

        The source sample is read from account_events, never from the live journals,
        so controls and advance share the exact same recovery and replay ordering.
        Caller holds the account file lock.
        """
        pending_id = self._state_snapshot().get("pending_source_event_id")
        if pending_id is not None:
            with closing(sqlite3.connect(self.database)) as db:
                pending = db.execute(
                    "SELECT at_ns,payload,input_hash FROM account_events WHERE id=? AND kind='source_observation'",
                    (int(pending_id),)).fetchone()
                if pending is None:
                    raise ValueError(f"pending source event {pending_id} is missing or invalid")
                try:
                    payload = unpack_source_event(db, json.loads(pending[1]))
                except (TypeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"pending source observation {pending_id} is invalid") from exc
            try:
                if digest(payload) != pending[2]:
                    raise ValueError("pending source observation hash mismatch")
                legacy_pending = not (isinstance(payload, dict) and payload.get("quote_validation_version") == 2)
                if not getattr(self, "_replaying", False) and legacy_pending:
                    self._record_legacy_cutover(int(pending_id), int(pending[0]))
                observations, recovery_ns, account_lagged, revalue = self._decode_observation_event(payload)
                if legacy_pending and not getattr(self, "_replaying", False):
                    revalue = True
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError(f"pending source observation {pending_id} is invalid") from exc
            self._advance_observations(observations, int(pending[0]),
                                       event_id=int(pending_id), account_recovery_ns=recovery_ns,
                                       account_lagged=account_lagged,
                                       revalue_existing_usd=revalue)

    def _record_legacy_cutover(self, source_event_id, at):
        """Durably record the live-upgrade boundary before draining a legacy event."""
        with sqlite3.connect(self.database) as db:
            rows = db.execute("SELECT decision_id FROM decisions ORDER BY decision_id").fetchall()
            exists = db.execute("SELECT payload FROM account_events WHERE kind='legacy_quote_cutover'").fetchall()
        for (raw,) in exists:
            try:
                if json.loads(raw).get("source_event_id") == source_event_id:
                    return
            except (TypeError, AttributeError, json.JSONDecodeError):
                continue
        payload = {"source_event_id": source_event_id,
                   "valuation_ns": int(self._state_snapshot().get("valuation_ns", -1)),
                   "decision_ids": [r[0] for r in rows]}
        snapshot = self._state_snapshot()
        payload["threshold_state"] = {key: snapshot.get(key) for key in
                                      ("peak_equity", "drawdown_reference", "day", "day_start_equity",
                                       "daily_locked", "halted")}
        with self.store.transaction() as db:
            db.execute("INSERT INTO account_events(at_ns,kind,payload,input_hash) VALUES(?,?,?,?)",
                       (int(at), "legacy_quote_cutover", encode(payload),
                        digest(["legacy_quote_cutover", payload, int(at)])))

    def _control(self, kind, payload, now=None, *, expected_revision=None):
        if self.read_only:
            raise PermissionError("read-only account")
        lock = self._lock()
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            at = _now_ns(now)
            state_now = self._state_snapshot()
            if kind == "manual_mode":
                if payload.get("mode") not in MANUAL_MODES:
                    raise ValueError("未知的組合模擬護欄")
                if expected_revision is not None and expected_revision != state_now.get("manual_revision", 0):
                    raise ValueError("護欄狀態已更新，請重新確認")
                if state_now.get("manual_mode", "allow") == payload["mode"]:
                    return self.status()
            if at < int(state_now.get("last_input_ns", state_now.get("last_observation_now", 0)) or 0):
                raise ValueError("account controls must use a monotonic UTC timestamp")
            self._drain_pending_observation()
            self._apply_pending_config(at)
            if kind in ("include", "exclude") and not getattr(self, "_replaying", False):
                channel = str(payload["channel"])
                included_now = self._state_snapshot().get("included", {})
                known_exclusion = kind == "exclude" and channel in included_now
                if not known_exclusion:
                    channel_objects = {
                        str(getattr(j, "pipeline_id", getattr(getattr(j, "directory", None), "name", ""))): j
                        for j in self._channels()}
                    matching = channel_objects.get(channel)
                    # Inclusion always requires a live source, even when repeated.
                    if matching is None:
                        raise ValueError(f"unknown account channel: {channel}")
                    if kind == "include" and not included_now.get(channel, False):
                        from .source import read_pipeline
                        pause = self._pause_for_read()
                        observation = read_pipeline(matching, cursor=None, effective_ns=self._source_effective_ns)
                        if observation.get("paused") or (pause and pause(observation, observation.get("config"))):
                            raise ValueError("paused channel cannot be included")
            if kind == "resume":
                # Resume retains its pre-existing outbox recovery fallback even when
                # there was no pending source observation to drain.
                self._recover(at)
                with sqlite3.connect(self.database) as check_db:
                    pending = check_db.execute("SELECT COUNT(*) FROM decisions WHERE phase!='acknowledged'").fetchone()[0]
                    unknown = check_db.execute("SELECT COUNT(*) FROM reservations WHERE state='unknown'").fetchone()[0]
                if pending or unknown:
                    raise ValueError("cannot resume until account state and all active sources are consistent")
            with self.store.transaction() as db:
                db.execute("INSERT INTO account_events(at_ns,kind,payload,input_hash) VALUES(?,?,?,?)",
                           (at, kind, encode(payload), digest([kind, payload, at])))
                s = self._state(db)
                if kind == "manual_mode":
                    s["manual_mode"] = payload["mode"]
                    s["manual_revision"] = s.get("manual_revision", 0) + 1
                    s["manual_changed_ns"] = at
                elif kind == "halt":
                    s["halted"] = True
                elif kind == "resume":
                # Explicit re-arm: retain lifetime peak as audit evidence, but anchor the active
                # drawdown reference at current equity. Daily lock remains until next UTC day.
                    if s.get("halted"):
                        s["halted"] = False
                        s["drawdown_reference"] = s["equity"]
                        s["resume_anchor"] = s["equity"]
                elif kind in ("include", "exclude"):
                    members = s.get("included", {})
                    channel = str(payload["channel"])
                    was_included = bool(members.get(channel, False))
                    members[channel] = kind == "include"
                    s["included"] = members
                    since = s.get("membership_since", {})
                    # Repeating include is idempotent: it must not make already
                    # observed signals appear to predate channel membership.
                    if kind == "include" and not was_included:
                        since[channel] = at
                    s["membership_since"] = since
                for key, value in s.items():
                    self._set(db, key, value)
                self._set(db, "last_input_ns", at)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
        return self.status()

    def halt(self, *, now=None):
        return self._control("halt", {}, now)

    def manual_mode(self, mode, expected_revision, *, now=None):
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("缺少有效的護欄版本")
        return self._control("manual_mode", {"mode": mode}, now, expected_revision=expected_revision)

    def resume(self, *, now=None):
        return self._control("resume", {}, now)

    def include(self, channel, *, now=None):
        return self._control("include", {"channel": str(channel)}, now)

    def exclude(self, channel, *, now=None):
        return self._control("exclude", {"channel": str(channel)}, now)

    def _observe(self, now):
        from .source import read_pipeline
        results = []
        channels = self._channels()
        # One validated receipt and route snapshot applies to every source in this observation.
        pause = self._pause_for_read()
        for journal in channels:
            # Source is sampled once for each advance. Persist the complete sample before using it.
            channel_guess = str(getattr(journal, "pipeline_id", getattr(getattr(journal, "directory", None), "name", getattr(journal, "id", journal))))
            cursors = self.store.read()["cursors"]
            cursor = json.loads(cursors[channel_guess]) if channel_guess in cursors else None
            try:
                obs = read_pipeline(journal, cursor=cursor, effective_ns=self._source_effective_ns)
            except Exception as exc:
                obs = {"id": channel_guess, "config": {}, "status": {"state": "error", "error": str(exc)},
                       "as_of_ns": None, "cursor": cursor or {}, "signals": [], "bars": [], "skips": [],
                       "paused": False}
            channel = str(obs.get("id", channel_guess))
            paused = bool(pause(obs, obs.get("config")) if pause else obs.get("paused", False))
            obs["paused"] = paused
            results.append(obs)
        results.sort(key=lambda o: str(o["id"]))
        # Persist the recovery clock with this exact observation for deterministic replay.
        with closing(sqlite3.connect(self.database)) as db:
            prior_set_row = db.execute(
                "SELECT at_ns,payload FROM account_events WHERE kind='source_observation' AND at_ns<=? "
                "ORDER BY id DESC LIMIT 1", (now,)).fetchone()
            prior_payload = unpack_source_event(db, json.loads(prior_set_row[1])) if prior_set_row else None
        prior_account_lagged = False
        if prior_set_row:
            prior_observations, _, prior_lag_flag, _ = self._decode_observation_event(prior_payload)
            if isinstance(prior_payload, dict):
                # Current envelopes carry the authoritative flag. Older envelopes
                # without it retain their historical non-lagged interpretation.
                prior_account_lagged = prior_lag_flag is True
            else:
                prior_members = self._state_snapshot().get("included", {})
                prior_account_lagged = self._has_lagging_source(
                    prior_observations, prior_members,
                    (int(prior_set_row[0]) // 60_000_000_000) * 60_000_000_000)
        included = self._state_snapshot().get("included", {})
        included_now = {str(o["id"]): bool(included.get(str(o["id"]), not o.get("paused"))
                                             and not o.get("paused"))
                        for o in results}
        for channel, yes in included.items():
            if yes:
                included_now.setdefault(str(channel), True)
        horizon_ns = (int(now) // 60_000_000_000) * 60_000_000_000
        account_lagged = self._has_lagging_source(results, included_now, horizon_ns)
        account_recovery_ns = int(now) if prior_account_lagged and not account_lagged else None
        event_payload = {"observations": results, "account_lagged": account_lagged,
                         "account_recovery_decision_ns": account_recovery_ns,
                         "account_revalue_existing_usd": True,
                         "quote_validation_version": 2}
        # Persist the complete sampled set and all cursor advances before making any decision.
        with self.store.transaction() as db:
            # 完整樣本按內容存一份（未變就不重存）；事件與 observations 只記引用。
            stored_event = pack_source_event(db, event_payload)
            for index, obs in enumerate(results):
                channel = str(obs["id"])
                body_hash = digest(obs)
                db.execute("INSERT OR IGNORE INTO observations(at_ns,channel,kind,payload,input_hash) VALUES(?,?,?,?,?)",
                           (now, channel, "source",
                            encode({"observations_ref": stored_event["observations_ref"], "index": index}), body_hash))
                self._set(db, "last_observation_now", now)
                self._set(db, "observation_hash", body_hash)
                db.execute("INSERT OR REPLACE INTO cursors VALUES(?,?)", (channel, encode(obs.get("cursor", {}))))
                for signal in obs.get("signals", []):
                    db.execute("INSERT OR IGNORE INTO signals VALUES(?,?,?,?)",
                               (channel, str(signal["id"]), int(signal.get("event_ns", signal.get("signal_ns", 0))), encode(signal)))
                for bar in obs.get("bars", []):
                    close_ns = int(bar.get("close_ns", int(bar.get("time_ns", 0)) + 60_000_000_000))
                    db.execute("INSERT OR IGNORE INTO market_bars VALUES(?,?,?,?,?)",
                               (channel, close_ns, bar.get("recv_ns"), encode(bar), digest(bar)))
            event = db.execute("INSERT INTO account_events(at_ns,kind,payload,input_hash) VALUES(?,?,?,?)",
                               (now, "source_observation", encode(stored_event), digest(event_payload)))
            self._set(db, "pending_source_event_id", int(event.lastrowid))
            # Persist the sample time even for an empty observation set. Keep the
            # historical last_observation_now behavior tied to actual observations.
            self._set(db, "last_input_ns", now)
        return event_payload

    def advance(self, now=None, *, state_only=False):
        """Observe all current channels and process closed events in canonical order."""
        if self.read_only:
            raise PermissionError("read-only account")
        lock = self._lock()
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            at = _now_ns(now)
            previous = int(self._state_snapshot().get("last_input_ns", 0) or 0)
            if at < previous:
                raise ValueError("advance timestamps must be monotonic UTC")
            self._drain_pending_observation()
            self._apply_pending_config(at)
            observation_event = self._observe(at)
            observations, recovery_ns, account_lagged, revalue = self._decode_observation_event(observation_event)
            current_pending_id = self._state_snapshot().get("pending_source_event_id")
            return self._advance_observations(observations, at, event_id=current_pending_id,
                                              account_recovery_ns=recovery_ns,
                                              account_lagged=account_lagged,
                                              revalue_existing_usd=revalue, state_only=state_only)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

    def _advance_observations(self, observations, at, *, event_id=None,
                              account_recovery_ns=None, account_lagged=None,
                              revalue_existing_usd=False, state_only=False):
        # Insert signals idempotently first. The unique channel/id key also makes a retry safe.
        with self.store.transaction() as db:
            s = self._state(db)
            members = s.get("included", {})
            membership_since = s.get("membership_since", {})
            was_started = bool(s.get("snapshot_complete", False))
            known = {str(o["id"]): o for o in observations}
            for channel, obs in known.items():
                if channel not in members:
                    members[channel] = not bool(obs.get("paused"))
                    membership_since[channel] = at if was_started else self._source_effective_ns
                for signal in obs.get("signals", []):
                    sid = str(signal["id"])
                    db.execute("INSERT OR IGNORE INTO signals VALUES(?,?,?,?)",
                               (channel, sid, int(signal.get("event_ns", signal.get("signal_ns", 0))), encode(signal)))
                for bar in obs.get("bars", []):
                    close_ns = int(bar.get("close_ns", int(bar.get("time_ns", 0)) + 60_000_000_000))
                    db.execute("INSERT OR IGNORE INTO market_bars VALUES(?,?,?,?,?)",
                               (channel, close_ns, bar.get("recv_ns"), encode(bar), digest(bar)))
                if obs.get("paused"):
                    members[channel] = False
            self._set(db, "included", members)
            self._set(db, "membership_since", membership_since)
            self._set(db, "last_input_ns", at)
            ready = all(c in known and not known[c].get("paused")
                        and not known[c].get("status", {}).get("error")
                        for c, yes in members.items() if yes)
            ready = ready and account_lagged is not True
            self._set(db, "ready", ready)
            for channel, obs in known.items():
                self._set(db, "last_observation_now", at)
                self._set(db, "observation_hash", digest(obs))
                db.execute("INSERT OR REPLACE INTO cursors VALUES(?,?)", (channel, encode(obs.get("cursor", {}))))
        # Recover any committed reservation/fill phase before considering new risk.
        self._recover(at)
        rows = []
        decided_signals = set()
        with sqlite3.connect(self.database) as db:
            valuation_ns = int(self._state_snapshot().get("valuation_ns", -1))
            # Include every signal in any pending timestamp group so an
            # acknowledged parent keeps its original sequence position.
            query = """SELECT s.channel,s.signal_id,s.event_ns,s.payload,d.signal_id
                       FROM signals s LEFT JOIN decisions d
                         ON d.channel=s.channel AND d.signal_id=s.signal_id
                       WHERE s.event_ns>=? OR d.signal_id IS NULL OR s.event_ns IN (
                         SELECT pending.event_ns FROM signals pending
                         LEFT JOIN decisions pd ON pd.channel=pending.channel
                           AND pd.signal_id=pending.signal_id
                         WHERE pd.signal_id IS NULL)
                       ORDER BY s.event_ns,s.channel,s.signal_id"""
            for channel, sid, event_ns, payload, decision_id in db.execute(query, (valuation_ns,)):
                if event_ns is not None:
                    rows.append((event_ns, channel, sid, json.loads(payload)))
                    if decision_id is not None:
                        decided_signals.add((channel, sid))
        prio = {x: i for i, x in enumerate(self.cfg.priority)}
        by_channel = {str(x["id"]): x for x in observations}
        with sqlite3.connect(self.database) as db:
            valuation_ns = int(self._state_snapshot().get("valuation_ns", -1))
            bar_times = {int(t) for (t,) in db.execute(
                "SELECT DISTINCT close_ns FROM market_bars WHERE close_ns>?", (valuation_ns,))}
        times = sorted(bar_times | {int(r[0]) for r in rows})
        rows_by_time = {}
        for row in rows:
            rows_by_time.setdefault(int(row[0]), []).append(row)
        recovery_observation_hash = digest(observations)
        membership = self._state_snapshot().get("included", {})
        active_ids = [c for c, yes in membership.items() if yes]
        for event_ns in times:
            # The coordinator is an ordered event processor. Do not let a later
            # close (or its exits) change account state while an earlier close
            # still lacks confirmation from any included source. On recovery the
            # retained groups are replayed in this same order from valuation_ns.
            timestamp_covered = (account_lagged is not True or not active_ids) and all(
                self._channel_ready(by_channel.get(c), event_ns) for c in active_ids)
            if not timestamp_covered:
                pending = self._state_snapshot().get("blocked_signals", {})
                for row in rows:
                    if (int(row[0]) >= event_ns and (row[1], row[2]) not in decided_signals
                            and row[3].get("kind") in ("entry", "order_place")):
                        pending.setdefault(f"{row[1]}:{row[2]}", {
                            "channel": row[1], "event_ns": int(row[0]),
                            "reason": "recovery_pending", "observation_hash": recovery_observation_hash})
                with self.store.transaction() as db:
                    self._set(db, "blocked_signals", pending)
                break
            self._process_timestamp(event_ns, rows_by_time.get(event_ns, []), by_channel, at,
                                    account_recovery_ns, prio, decided_signals, active_ids,
                                    revalue_existing_usd)
        with self.store.transaction() as db:
            current_state = self._state(db)
            included_ids = [c for c, yes in current_state.get("included", {}).items() if yes]
            latest_now = int(current_state.get("last_observation_now", at) or at)
            source_ready = bool(included_ids) and all(
                c in by_channel and not by_channel[c].get("paused")
                and not by_channel[c].get("status", {}).get("error")
                and (by_channel[c].get("status", {}).get("state") == "current"
                     or self._confirmed_closed(by_channel[c], latest_now))
                for c in included_ids)
            self._set(db, "ready", source_ready and account_lagged is not True
                      and not bool(current_state.get("blocked_signals")))
            self._set(db, "snapshot_complete", True)
            if event_id is not None and current_state.get("pending_source_event_id") == event_id:
                db.execute("DELETE FROM state WHERE key='pending_source_event_id'")
                if not getattr(self, "_replaying", False):
                    self._maybe_checkpoint(db, int(event_id), int(at))
        return {"state": self._state_snapshot()} if state_only else self.status()

    def _process_timestamp(self, event_ns, batch, by_channel, at, account_recovery_ns,
                           prio, decided_signals, active_ids, revalue_existing_usd=False):
        membership = self._state_snapshot().get("included", {})
        # Coverage is guaranteed by the ordered advance loop; valuation still
        # needs an active source, though reductions need no valuation.
        ready = bool(active_ids)
        confirming_recv = []
        with sqlite3.connect(self.database) as db:
            for channel in active_ids:
                found = db.execute("SELECT recv_ns FROM market_bars WHERE channel=? AND close_ns=?",
                                   (channel, event_ns)).fetchone()
                if found and found[0] is not None:
                    confirming_recv.append(int(found[0]))
        synchronized_clock = max([event_ns, *confirming_recv])
        candidates = {(r[1], r[2]): r for r in batch if r[3].get("kind") in ("entry", "order_place")}
        blocked = self._state_snapshot().get("blocked_signals", {})
        deferred_in_group = any(f"{r[1]}:{r[2]}" in blocked for r in candidates.values())
        recovered_clock = max([int(o.get("recovered_decision_ns", 0) or 0)
                               for o in by_channel.values()] or [0])
        mark_clock = max(int(synchronized_clock), int(account_recovery_ns or 0), recovered_clock,
                         int(at if deferred_in_group else 0))
        for channel_obs in by_channel.values():
            channel_obs["effective_decision_ns"] = mark_clock
        by_order = {(r[1], str(r[3].get("order_id"))): r for r in candidates.values()
                    if r[3].get("kind") == "order_place"}
        by_trade = {(r[1], str(r[3].get("trade_id"))): r for r in candidates.values()
                    if r[3].get("kind") == "entry"}
        dependent, parent = {}, {}
        for r in batch:
            sig = r[3]
            p = None
            if sig.get("kind") == "entry":
                oid = (sig.get("source_row") or {}).get("entry_order", {}).get("order_id")
                linked = by_order.get((r[1], str(oid))) if oid is not None else None
                if linked: p = linked
            elif sig.get("kind") in ("partial", "exit", "modify"):
                p = by_trade.get((r[1], str(sig.get("trade_id"))))
                if p and p[3].get("kind") == "entry":
                    oid = (p[3].get("source_row") or {}).get("entry_order", {}).get("order_id")
                    p = by_order.get((r[1], str(oid)), p) if oid is not None else p
            elif sig.get("kind") == "order_release" and sig.get("reason") != "filled":
                p = by_order.get((r[1], str(sig.get("order_id"))))
            if p:
                parent[(r[1], r[2])] = (p[1], p[2])
                dependent.setdefault((p[1], p[2]), []).append(r)

        def order_key(r):
            return (prio.get(r[1], len(prio)), r[1], int(r[3].get("sequence", 0)), r[2])

        roots = [r for r in candidates.values() if (r[1], r[2]) not in parent]
        # An acknowledged parent could only have reached risk evaluation after
        # this close was marked. Recover that durable readiness without marking
        # its newly opened position again before an undecided dependent exit.
        valuation_ready = int(self._state_snapshot().get("valuation_ns", -1)) >= event_ns

        def process_row(r):
            _, channel, sid, signal = r
            if (channel, sid) in decided_signals:
                return
            obs = by_channel.get(channel, {})
            obs["account_ready"] = ready
            obs["valuation_ready"] = valuation_ready
            obs["synchronized_decision_ns"] = synchronized_clock
            active = membership.get(channel, False)
            joined = int(self._state_snapshot().get("membership_since", {}).get(channel, self._source_effective_ns))
            if event_ns < joined and signal.get("kind") not in ("partial", "exit", "modify", "order_release"):
                self._record_excluded(channel, sid, signal, event_ns, at)
                return
            if not active and signal.get("kind") not in ("partial", "exit", "modify", "order_release"):
                self._record_excluded(channel, sid, signal, event_ns, at)
                return
            if signal.get("kind") == "order_release" and signal.get("reason") == "filled":
                # Entry event performs the one-time reservation-to-position conversion.
                return
            self._process(channel, sid, signal, obs, event_ns, at,
                          account_recovery_ns=account_recovery_ns, observations=by_channel,
                          revalue_existing_usd=revalue_existing_usd)

        reductions = [r for r in batch if (r[1], r[2]) not in parent
                      and r[3].get("kind") in ("partial", "exit", "modify", "order_release")]
        for r in sorted(reductions, key=order_key):
            process_row(r)

        def process_root(root_row):
            root_id = (root_row[1], root_row[2])
            process_row(root_row)
            children = sorted(dependent.get(root_id, []),
                              key=lambda r: (0 if r[3].get("kind") == "entry" else 1, order_key(r)))
            for child in children:
                process_row(child)
                for grandchild in sorted(dependent.get((child[1], child[2]), []), key=order_key):
                    process_row(grandchild)

        roots.sort(key=order_key)
        # Resume any timestamp group whose root decision was committed before a
        # crash. Finish its durable children before the close mark or a competing
        # candidate can change the holdings snapshot/order of risk checks.
        continued_roots = [r for r in roots if (r[1], r[2]) in decided_signals]
        continued_ids = {(r[1], r[2]) for r in continued_roots}
        for root_row in continued_roots:
            process_root(root_row)
        # Apply/reapply the bar close after realized exits and terminal orders.
        # This refreshes peaks after a recovered child exit at an already-marked
        # timestamp, while never marking its transient pre-exit position.
        marked_ready = self._mark_positions(event_ns, by_channel, ready, decision_ns=mark_clock)
        valuation_ready = valuation_ready or marked_ready
        if not valuation_ready and ready:
            valuation_ready = int(self._state_snapshot().get("valuation_ns", -1)) >= event_ns

        # New risk is decided in canonical priority order. Its dependent
        # fills (including same-close exits) are applied before the next
        # root and before a new mark, avoiding a transient peak on a trade
        # that opened and closed within this bar.
        for root_row in roots:
            if (root_row[1], root_row[2]) not in continued_ids:
                process_root(root_row)
                valuation_ready = self._mark_positions(event_ns, by_channel, ready, decision_ns=mark_clock)
        others = [r for r in batch if (r[1], r[2]) not in parent
                  and r[3].get("kind") not in ("partial", "exit", "modify", "order_release", "entry", "order_place")]
        for r in sorted(others, key=order_key):
            process_row(r)

    def _mark_positions(self, event_ns, observations, ready, *, decision_ns=None):
        """Mark every open position at one exact UTC close using its bid/ask close pair."""
        legacy_cutoff = getattr(self, "_legacy_valuation_cutoff_ns", None)
        legacy_valuation = bool(getattr(self, "_legacy_valuation_mode", False)
                                and (legacy_cutoff is None or int(event_ns) < int(legacy_cutoff)))
        cutoff = getattr(self, "_legacy_valuation_cutoff_ns", None)
        seed = getattr(self, "_legacy_cutover_seed", None)
        if (seed and not getattr(self, "_legacy_cutover_seeded", False)
                and cutoff is not None and int(event_ns) >= int(cutoff)):
            with self.store.transaction() as db:
                state_row = self._state(db)
                state_row.update(seed)
                for key, value in state_row.items():
                    self._set(db, key, value)
            self._legacy_cutover_seeded = True
        state = self._state_snapshot()
        if not ready:
            return False
        if event_ns < int(state.get("valuation_ns", -1)):
            return True
        positions = state.get("positions", {})
        if not positions:
            with self.store.transaction() as db:
                s = self._state(db)
                s["marks"] = {}
                s["unrealized_usd"] = 0.0
                s["equity"] = float(s.get("realized_equity", self.cfg.initial_balance))
                s["valuation_ns"] = event_ns
                day = dt.datetime.fromtimestamp(event_ns / 1e9, tz=dt.timezone.utc).date().isoformat()
                if s.get("day") != day:
                    s["day"] = day
                    s["day_start_equity"] = s["equity"]
                    s["daily_locked"] = False
                if s["equity"] <= s["day_start_equity"] * (1-self.cfg.daily_loss_pct/100):
                    s["daily_locked"] = True
                s["peak_equity"] = max(float(s.get("peak_equity", self.cfg.initial_balance)), s["equity"])
                if not s.get("halted"):
                    s["drawdown_reference"] = max(float(s.get("drawdown_reference", self.cfg.initial_balance)), s["equity"])
                if (s["drawdown_reference"]-s["equity"])/s["drawdown_reference"] >= self.cfg.max_drawdown_pct/100:
                    s["halted"] = True
                for key, value in s.items():
                    self._set(db, key, value)
            return True
        proposed = {}
        decision_ns = int(event_ns if decision_ns is None else decision_ns)
        quote_ready = True
        for key, position in positions.items():
            channel = position.get("channel")
            with sqlite3.connect(self.database) as db:
                found = db.execute("SELECT payload FROM market_bars WHERE channel=? AND close_ns=?",
                                   (channel, event_ns)).fetchone()
            bar = json.loads(found[0]) if found else None
            if not bar:
                old = state.get("marks", {}).get(key)
                obs = observations.get(channel, {})
                closed = self._confirmed_closed(obs, event_ns)
                excluded = not self._state_snapshot().get("included", {}).get(channel, False)
                if legacy_valuation:
                    if old and (closed or excluded):
                        proposed[key] = {**old, "valuation_ns": event_ns, "carried": True,
                                         "carry_reason": "closed" if closed else "excluded"}
                        continue
                    return False
                if closed or excluded:
                    with sqlite3.connect(self.database) as db:
                        prior = db.execute("SELECT payload FROM market_bars WHERE channel=? AND close_ns<? "
                                           "ORDER BY close_ns DESC LIMIT 1", (channel, event_ns)).fetchone()
                    bar = json.loads(prior[0]) if prior else None
                    if bar is None and old and (old.get("status") == "usable" or old.get("last_usable")):
                        proposed[key] = {**old, "valuation_ns": event_ns, "carried": True,
                                         "carry_reason": "closed" if closed else "excluded"}
                        continue
                if bar is None:
                    quote_ready = False
                    old = self._migrate_legacy_mark(position, old, event_ns,
                                                    int(state.get("valuation_ns", event_ns)), decision_ns)
                    proposed[key] = self._unavailable_mark(old, position, event_ns, "missing", decision_ns)
                    continue
            if legacy_valuation:
                try:
                    bid, ask = float(bar.get("bid_close")), float(bar.get("ask_close"))
                    if not (bid > 0 and ask >= bid):
                        return False
                    quote_reason = None
                except (TypeError, ValueError):
                    return False
            else:
                bid, ask, quote_reason = self._validated_quote(bar, decision_ns)
            if quote_reason:
                quote_ready = False
                old = state.get("marks", {}).get(key)
                old = self._migrate_legacy_mark(position, old, event_ns,
                                                int(state.get("valuation_ns", event_ns)), decision_ns)
                proposed[key] = self._unavailable_mark(old, position, event_ns, quote_reason, decision_ns)
                continue
            if position.get("contract_size") is None:
                return False
            contract = float(position["contract_size"])
            entry = float(position.get("entry") or position.get("entry_price") or 0)
            lots = float(position.get("lots") or 0)
            if not entry or not lots:
                return False
            is_long = position.get("direction") == "long"
            mark = bid if is_long else ask
            unrealized = ((mark - entry) if is_long else (entry - mark)) * lots * contract
            mark_ns = int(bar.get("close_ns", event_ns))
            proposed[key] = {"time_ns": mark_ns, "bid": bid, "ask": ask, "price": mark,
                             "unrealized_usd": unrealized, "source": bar.get("source"),
                             "backfill": bar.get("backfill"), "recv_time": bar.get("recv_time"),
                             "valuation_ns": event_ns, "quote_recv_ns": bar.get("recv_ns"), "carried": False,
                             "ask_provenance": bar.get("ask_provenance"),
                             "ask_profile_sha256": bar.get("ask_profile_sha256")}
            if not legacy_valuation:
                proposed[key]["status"] = "usable"
                proposed[key]["last_usable"] = {"time_ns": mark_ns, "price": mark,
                                                  "recv_ns": bar.get("recv_ns"), "bid": bid, "ask": ask}
        with self.store.transaction() as db:
            s = self._state(db)
            s["marks"] = proposed
            realized = float(s.get("realized_equity", self.cfg.initial_balance))
            unrealized = sum(float(m["unrealized_usd"]) for m in proposed.values())
            s["unrealized_usd"] = unrealized
            s["equity"] = realized + unrealized
            s["valuation_ns"] = event_ns
            day = dt.datetime.fromtimestamp(event_ns / 1e9, tz=dt.timezone.utc).date().isoformat()
            if s.get("day") != day:
                s["day"] = day
                s["day_start_equity"] = s["equity"]
                s["daily_locked"] = False
            if s["equity"] <= s["day_start_equity"] * (1 - self.cfg.daily_loss_pct / 100):
                s["daily_locked"] = True
            s["peak_equity"] = max(float(s.get("peak_equity", self.cfg.initial_balance)), s["equity"])
            if not s.get("halted"):
                s["drawdown_reference"] = max(float(s.get("drawdown_reference", self.cfg.initial_balance)), s["equity"])
            if (s["drawdown_reference"] - s["equity"]) / s["drawdown_reference"] >= self.cfg.max_drawdown_pct / 100:
                s["halted"] = True
            for key, value in s.items():
                self._set(db, key, value)
        return quote_ready

    def _unavailable_mark(self, old, position, event_ns, reason, decision_ns=None):
        old = old or {}
        mark = dict(old if (old.get("status") == "usable" or old.get("last_usable")) else {})
        last_good = mark.get("last_usable") if mark.get("status") != "usable" else None
        if last_good:
            mark["price"] = last_good.get("price")
            mark["time_ns"] = last_good.get("time_ns")
        if not mark.get("price") or (mark.get("status") != "usable" and not last_good):
            mark["price"] = float(position.get("entry") or position.get("entry_price") or 0)
        entry = float(position.get("entry") or position.get("entry_price") or 0)
        lots = float(position.get("lots") or 0)
        contract = float(position.get("contract_size") or 0)
        price = float(mark.get("price") or entry)
        is_long = position.get("direction") == "long"
        mark["unrealized_usd"] = ((price - entry) if is_long else (entry - price)) * lots * contract
        mark.update({"valuation_ns": event_ns, "carried": True, "status": "unavailable",
                     "quote_reason": reason})
        mark.setdefault("time_ns", None)
        mark.setdefault("quote_recv_ns", None)
        retained = mark.get("last_usable") or mark
        if retained.get("bid") is not None and retained.get("ask") is not None:
            recv = retained.get("recv_ns", mark.get("quote_recv_ns"))
            reason_now = self._validated_quote({"bid_close": retained.get("bid"),
                                                "ask_close": retained.get("ask"),
                                                "recv_ns": recv, "reliable": True},
                                               int(event_ns if decision_ns is None else decision_ns))[2]
            mark["retained_quote_status"] = reason_now or "usable"
        else:
            mark["retained_quote_status"] = "missing"
        return mark

    def _migrate_legacy_mark(self, position, old, event_ns, before_ns, decision_ns):
        """Bootstrap a last usable mark from raw history when legacy state has no quality tag."""
        if not old or "status" in old or old.get("last_usable"):
            return old
        channel = position.get("channel")
        if not channel:
            return old
        limit = min(int(before_ns), int(event_ns) - 1)
        start = int(position.get("event_ns", position.get("signal_ns", 0)) or 0)
        with sqlite3.connect(self.database) as db:
            rows = db.execute("SELECT close_ns,payload FROM market_bars WHERE channel=? AND close_ns>=? "
                              "AND close_ns<=? ORDER BY close_ns DESC", (channel, start, limit)).fetchall()
        for close_ns, payload in rows:
            bar = json.loads(payload)
            try:
                recv_ns = int(bar.get("recv_ns"))
            except (TypeError, ValueError):
                continue
            if recv_ns > int(decision_ns):
                continue
            # Establish validity at the quote's original close, then preserve the mark.
            bid, ask, reason = self._validated_quote(bar, max(int(close_ns), recv_ns))
            if reason:
                continue
            price = bid if position.get("direction") == "long" else ask
            entry = float(position.get("entry") or position.get("entry_price") or 0)
            lots = float(position.get("lots") or 0)
            contract = float(position.get("contract_size") or 0)
            is_long = position.get("direction") == "long"
            unrealized = ((price - entry) if is_long else (entry - price)) * lots * contract
            return {"time_ns": int(close_ns), "price": price, "bid": bid, "ask": ask,
                    "quote_recv_ns": recv_ns, "unrealized_usd": unrealized,
                    "status": "usable", "last_usable": {"time_ns": int(close_ns), "price": price,
                    "recv_ns": recv_ns, "bid": bid, "ask": ask}}
        return None

    def _validated_quote(self, bar, decision_ns):
        """Single quote predicate for decision, position and reservation valuation."""
        from .rules import quote_is_stale
        if not bar:
            return None, None, "missing"
        if bar.get("bid_close") is None or bar.get("ask_close") is None or bar.get("recv_ns") is None:
            return None, None, "missing"
        try:
            if isinstance(bar.get("bid_close"), bool) or isinstance(bar.get("ask_close"), bool):
                raise ValueError("boolean quote")
            if isinstance(bar.get("recv_ns"), bool) or not isinstance(bar.get("recv_ns"), int):
                raise ValueError("invalid receive timestamp")
            bid, ask = self._quote_pair(bar)
            recv_ns = bar.get("recv_ns")
            # Preserve the source contract: an omitted flag is trusted for
            # legacy rows, while any present value is interpreted by truthiness.
            if not bool(bar.get("reliable", True)):
                return None, None, "unreliable"
            if int(recv_ns) > int(decision_ns):
                return None, None, "unreliable"
            if quote_is_stale(int(decision_ns), int(recv_ns), self.cfg.stale_minutes):
                return None, None, "stale"
            return bid, ask, None
        except (TypeError, ValueError, OverflowError):
            return None, None, "unreliable"

    @staticmethod
    def _confirmed_closed(obs, event_ns):
        if obs.get("status", {}).get("state") != "closed" or obs.get("as_of_ns") is None:
            return False
        asof = int(obs["as_of_ns"])
        if asof >= event_ns:
            return True
        session = (obs.get("config", {}).get("spec") or {}).get("session")
        if not session:
            return False
        try:
            from ..shadow.runner import _first_expected
            start = pd.Timestamp(asof, unit="ns", tz="UTC")
            end = pd.Timestamp(event_ns, unit="ns", tz="UTC")
            closures = tuple(obs.get("config", {}).get("closures", ()))
            return _first_expected(start, end, session, closures) is None
        except (TypeError, ValueError, KeyError):
            return False

    def _channel_ready(self, obs, event_ns):
        """Whether one source confirms an event instant using its watermark/skip data."""
        if not obs or obs.get("paused"):
            return False
        status = obs.get("status", {})
        if status.get("error") or status.get("state") in {
                "gap", "stale", "error", "waiting", "paused"}:
            return False
        asof = obs.get("as_of_ns")
        if asof is not None and int(asof) >= int(event_ns):
            return True
        if self._confirmed_closed(obs, int(event_ns)):
            return True
        return any(int(sk.get("start_ns", 0)) <= int(event_ns) <= int(sk.get("end_ns", -1))
                   for sk in obs.get("skips", []))

    def _has_lagging_source(self, observations, included, horizon_ns):
        """Apply the same per-channel watermark test used before processing a batch."""
        by_channel = {str(o.get("id")): o for o in observations}
        active_ids = [str(c) for c, yes in included.items() if yes]
        if not included:
            active_ids = [str(o["id"]) for o in observations if not o.get("paused")]
        if any(channel not in by_channel for channel in active_ids):
            return True
        for channel in active_ids:
            obs = by_channel[channel]
            if obs.get("paused"):
                continue
            if self._channel_ready(obs, horizon_ns):
                continue
            return True
        return False

    def _record_excluded(self, channel, sid, signal, event_ns, at, *, reason="channel_excluded"):
        did = hashlib.sha256(f"portfolio-1:{channel}:{sid}".encode()).hexdigest()
        body = {"accepted": False, "reason": reason, "reasons": [reason],
                "signal": signal, "config_hash": self.cfg.config_hash, "at_ns": at}
        with self.store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (did, channel, sid, event_ns, self.cfg.config_hash, digest(signal), "{}", "{}",
                        reason, encode([reason]), "acknowledged", encode(body)))
            if signal.get("kind") == "entry":
                order_id = (signal.get("source_row") or {}).get("entry_order", {}).get("order_id")
                if order_id is not None:
                    orders = self._state(db).get("orders", {})
                    linked = orders.pop(f"{channel}:{order_id}", None)
                    if linked and linked.get("reservation_decision"):
                        db.execute("UPDATE reservations SET state='released' WHERE decision_id=?",
                                   (linked["reservation_decision"],))
                    self._set(db, "orders", orders)
            blocked = self._state(db).get("blocked_signals", {})
            blocked.pop(f"{channel}:{sid}", None)
            self._set(db, "blocked_signals", blocked)

    def _decision_exists(self, channel, sid):
        with sqlite3.connect(self.database) as db:
            return db.execute("SELECT 1 FROM decisions WHERE channel=? AND signal_id=?",
                              (channel, sid)).fetchone() is not None

    def _recover(self, at):
        # Outbox phase 1 is the durable reservation; phase 2 is the idempotent local receipt;
        # phase 3 acknowledges that receipt and finalizes the reservation.
        with sqlite3.connect(self.database) as db:
            todo = db.execute("SELECT decision_id,channel,signal_id,event_ns,payload,phase FROM decisions WHERE phase!='acknowledged' ORDER BY event_ns,channel,signal_id").fetchall()
        for did, channel, sid, event_ns, payload, phase in todo:
            d = json.loads(payload)
            d["decision_id"] = did
            if phase == "reserved":
                self._fault("before_fill", did)
                with self.store.transaction() as db:
                    if d.get("accepted"):
                        trade_id = str(d["signal"].get("trade_id") or sid)
                        fill_kind = str(d["signal"].get("kind", "entry"))
                        if fill_kind in {"entry", "partial", "exit"}:
                            fill_id = hashlib.sha256(f"{channel}:{sid}:fill".encode()).hexdigest()
                            db.execute("INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?,?)",
                                       (fill_id, channel, trade_id, did, event_ns, fill_kind, encode(d)))
                    db.execute("UPDATE decisions SET phase='filled' WHERE decision_id=?", (did,))
                self._fault("after_fill", did)
                phase = "filled"
            if phase == "filled":
                self._fault("before_ack", did)
                with self.store.transaction() as db:
                    if d.get("accepted"):
                        self._apply_accepted(db, d, channel, sid)
                    db.execute("UPDATE decisions SET phase='acknowledged' WHERE decision_id=?", (did,))
                    fill_kind = d.get("signal", {}).get("kind")
                    reservation_state = "open" if d.get("accepted") and fill_kind == "order_place" else (
                        "consumed" if d.get("accepted") else "released")
                    db.execute("UPDATE reservations SET state=? WHERE decision_id=?", (reservation_state, did))
                    if not d.get("accepted") and fill_kind == "entry" and d.get("linked_order_id"):
                        state = self._state(db)
                        orders = state.get("orders", {})
                        linked = orders.pop(f"{channel}:{d['linked_order_id']}", None)
                        if linked and linked.get("reservation_decision"):
                            db.execute("UPDATE reservations SET state='released' WHERE decision_id=?",
                                       (linked["reservation_decision"],))
                        self._set(db, "orders", orders)
                    state = self._state(db)
                    held = self._holdings(state.get("positions", {}), state.get("orders", {}))
                    post = {"equity": state.get("equity"), "day_start_equity": state.get("day_start_equity"),
                            "peak_equity": state.get("drawdown_reference", state.get("peak_equity")),
                            "halted": state.get("halted"), "daily_locked": state.get("daily_locked"),
                            "holdings": vars(held)}
                    db.execute("UPDATE decisions SET post_risk=? WHERE decision_id=?", (encode(post), did))
                self._fault("after_ack", did)

    def _apply_accepted(self, db, d, channel, sid):
        """Apply the simulated economic effect in the same commit as ACK."""
        signal = d["signal"]
        kind = signal.get("kind", "entry")
        positions = self._state(db).get("positions", {})
        orders = self._state(db).get("orders", {})
        trade = str(signal.get("trade_id") or sid)
        intent_kind = {"entry": "open", "order_place": "open", "partial": "reduce", "exit": "reduce",
                       "order_release": "release", "modify": "protective"}.get(kind, "open")
        sizing = d.get("sizing") if isinstance(d.get("sizing"), dict) else None
        partial_ratio = None
        if intent_kind == "open":
            row = signal.get("source_row") or {}
            linked = d.get("linked_order_id") if kind == "entry" else None
            reserved = orders.pop(f"{channel}:{linked}", None) if linked is not None else None
            # 按共用資金換算的開倉：帳戶持有的是換算後手數，另記管道手數與換算比例，
            # 之後的部分平倉、平倉與盈虧都按同一比例落到帳戶上。
            account_size = ({"lots": sizing["account_lots"], "pipeline_lots": sizing["pipeline_lots"],
                             "lot_scale": sizing["lot_scale"]} if sizing else {})
            if kind == "order_place":
                key = str(signal.get("order_id") or trade)
                short = signal.get("direction") == "long"
                orders[f"{channel}:{key}"] = {**signal, "channel": channel,
                    "risk_usd": d.get("risk_usd", 0), "usd_notional": d.get("usd_notional", 0),
                    "usd_short": d.get("usd_notional", 0) if short else 0,
                    "usd_long": d.get("usd_notional", 0) if not short else 0,
                    "reservation_decision": d.get("decision_id"), **account_size}
            else:
                short = signal.get("direction") == "long"
                positions[f"{channel}:{trade}"] = {**signal, "channel": channel,
                    "risk_usd": d.get("risk_usd", 0),
                    "usd_short": d.get("usd_notional", 0) if short else 0,
                    "usd_long": d.get("usd_notional", 0) if not short else 0, **account_size}
                if reserved and reserved.get("reservation_decision"):
                    db.execute("UPDATE reservations SET state='consumed' WHERE decision_id=?",
                               (reserved["reservation_decision"],))
        elif intent_kind in ("reduce", "release"):
            key = f"{channel}:{signal.get('order_id') if kind == 'order_release' else trade}"
            if intent_kind == "release":
                released = orders.pop(key, None)
                if released and released.get("reservation_decision"):
                    db.execute("UPDATE reservations SET state='released' WHERE decision_id=?",
                               (released["reservation_decision"],))
            elif kind == "exit":
                positions.pop(key, None)
            elif key in positions:
                current = float(positions[key].get("lots", 0))
                if "lot_scale" in positions[key]:
                    # 管道減了 x% 的手數，帳戶就減同樣 x%（按開倉時的換算比例）。
                    pipeline_now = float(positions[key].get("pipeline_lots") or 0)
                    pipeline_after = max(0.0, round(pipeline_now - float(signal.get("lots", 0) or 0), 10))
                    remaining = pipeline_after * float(positions[key]["lot_scale"]) if pipeline_after > 0 else 0.0
                    positions[key]["pipeline_lots"] = pipeline_after
                    partial_ratio = remaining / current if current else 0.0
                else:
                    remaining = max(0.0, current - float(signal.get("lots", 0) or 0))
                positions[key]["lots"] = remaining
                fraction = remaining/current if current else 0.0
                for field in ("risk_usd", "usd_long", "usd_short"):
                    positions[key][field] = float(positions[key].get(field, 0)) * fraction
                if remaining == 0:
                    positions.pop(key, None)
        elif intent_kind == "protective":
            key = f"{channel}:{trade}"
            if key in positions:
                field = signal.get("field")
                if field == "stop" and signal.get("new") is not None:
                    stop = float(signal["new"])
                    entry = float(positions[key].get("entry") or positions[key].get("entry_price") or 0)
                    if entry > 0 and stop > 0:
                        positions[key]["stop"] = stop
                        pip = float(positions[key].get("pip_size") or 0)
                        contract = float(positions[key].get("contract_size") or 0)
                        buffer = float(self.cfg.risk_buffer_pips.get(positions[key].get("symbol"), 0))
                        distance = max(0.0, entry-stop) if positions[key].get("direction") == "long" else max(0.0, stop-entry)
                        positions[key]["risk_usd"] = (distance + buffer*pip) * float(positions[key].get("lots", 0)) * contract
                elif field in ("target", "clear_target"):
                    positions[key]["target"] = None if field == "clear_target" else signal.get("new")
        s = self._state(db)
        marks = s.get("marks", {})
        for key in list(marks):
            if key not in positions:
                marks.pop(key, None)
            elif key == f"{channel}:{signal.get('trade_id')}" and kind == "partial" and partial_ratio is not None:
                marks[key]["unrealized_usd"] *= partial_ratio
            elif key == f"{channel}:{signal.get('trade_id')}" and kind == "partial":
                current_lots = float(positions[key].get("lots", 0) or 0)
                if current_lots >= 0:
                    marks[key]["unrealized_usd"] *= current_lots / (current_lots + float(signal.get("lots", 0) or 0))
        s["marks"] = marks
        s["unrealized_usd"] = sum(float(m.get("unrealized_usd", 0)) for m in marks.values())
        s["equity"] = float(s.get("realized_equity", self.cfg.initial_balance)) + s["unrealized_usd"]
        s["positions"], s["orders"] = positions, orders
        for key, value in s.items():
            self._set(db, key, value)
        # Realized legs and calendar boundaries are part of the same acknowledged effect.
        pnl = float(signal.get("pnl_usd", 0) or 0)
        scaled_pnl = kind in ("partial", "exit") and sizing is not None and "account_pnl_usd" in sizing
        if scaled_pnl:
            pnl = float(sizing["account_pnl_usd"] or 0)
        if kind in ("partial", "exit") and pnl:
            fill = db.execute("SELECT payload FROM fills WHERE decision_id=? AND kind=?",
                              (d.get("decision_id"), kind)).fetchone()
            if fill:
                receipt = json.loads(fill[0])
                receipt["pnl_usd"] = pnl
                if scaled_pnl:
                    receipt["pipeline_pnl_usd"] = float(signal.get("pnl_usd", 0) or 0)
                receipt["signal_input_hash"] = signal.get("input_hash")
                db.execute("UPDATE fills SET payload=? WHERE decision_id=? AND kind=?",
                           (encode(receipt), d.get("decision_id"), kind))
                s = self._state(db)
                s["realized_equity"] = float(s.get("realized_equity", self.cfg.initial_balance)) + pnl
                s["equity"] = s["realized_equity"] + float(s.get("unrealized_usd", 0.0))
                for key, value in s.items():
                    self._set(db, key, value)

    def _maybe_checkpoint(self, db, event_id, at):
        """Persist the complete account state after a fully processed source event.

        Mutable tables are copied; append-only tables (signals, market_bars) are pinned by
        their rowid boundary and row count. compare() replays from the latest checkpoint.
        """
        last = int(db.execute("SELECT COALESCE(MAX(event_id),0) FROM replay_checkpoints").fetchone()[0])
        if event_id - last < int(self.CHECKPOINT_EVERY):
            return
        if int(db.execute("SELECT COALESCE(MAX(id),0) FROM account_events").fetchone()[0]) != event_id:
            return
        body = {"format": 1, "event_id": event_id,
                "tables": {t: [list(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")]
                           for t in self._CHECKPOINT_TABLES},
                "append_only": {t: list(db.execute(f"SELECT COALESCE(MAX(rowid),0),COUNT(*) FROM {t}").fetchone())
                                for t in self._APPEND_ONLY_TABLES}}
        text = encode(body)
        db.execute("INSERT OR REPLACE INTO replay_checkpoints(event_id,at_ns,config_hash,body,body_hash) "
                   "VALUES(?,?,?,?,?)", (event_id, at, self.cfg.config_hash, zlib.compress(text.encode("utf-8"), 6),
                                         text_hash(text)))
        db.execute("DELETE FROM replay_checkpoints WHERE event_id NOT IN "
                   "(SELECT event_id FROM replay_checkpoints ORDER BY event_id DESC LIMIT ?)",
                   (int(self.CHECKPOINT_KEEP),))

    def _seed_from_checkpoint(self, checkpoint):
        """Load a checkpoint into this (fresh, replay) database; append-only rows come from the source DB."""
        body = checkpoint["body"]
        conn = sqlite3.connect(self.database.as_uri(), uri=True, isolation_level=None)
        try:
            conn.execute("ATTACH DATABASE ? AS src", (checkpoint["source"].as_uri() + "?mode=ro",))
            conn.execute("BEGIN IMMEDIATE")
            for table in self._CHECKPOINT_TABLES:
                conn.execute(f"DELETE FROM main.{table}")
                for row in body["tables"][table]:
                    conn.execute(f"INSERT INTO main.{table} VALUES({','.join('?' * len(row))})", row)
            for table in self._APPEND_ONLY_TABLES:
                max_rowid, count = body["append_only"][table]
                conn.execute(f"DELETE FROM main.{table}")
                conn.execute(f"INSERT INTO main.{table} SELECT * FROM src.{table} WHERE rowid<=? ORDER BY rowid",
                             (int(max_rowid),))
                copied = conn.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0]
                if copied != int(count):
                    raise ValueError(f"replay checkpoint {checkpoint['event_id']} no longer matches {table}")
            conn.execute("COMMIT")
            conn.execute("DETACH DATABASE src")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        with closing(sqlite3.connect(self.database)) as db:
            pinned = self._pinned_state(db)
        self.cfg = Config.from_dict(pinned["config"])
        self._source_effective_ns = self._origin_effective_ns(pinned)

    def _fault(self, label, decision_id):
        if self.fault:
            self.fault(label, decision_id)

    def _restore_recorded_decision(self, channel, sid, at):
        """Replay a durable historical outcome without rejudging it under new rules."""
        recorded = getattr(self, "_historical_decisions", {}).get((str(channel), str(sid)))
        if not recorded:
            return False
        row, reservation = recorded
        did, ch, signal_id, event_ns, config_hash, input_hash, pre, post, first, reasons, phase, payload = row
        replay_row = (did, ch, signal_id, event_ns, config_hash, input_hash, pre, post, first, reasons,
                      "reserved", payload)
        with self.store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", replay_row)
            if reservation:
                db.execute("INSERT OR IGNORE INTO reservations VALUES(?,?,?,?,?,?)", reservation)
            state = self._state(db)
            blocked = state.get("blocked_signals", {})
            if f"{ch}:{signal_id}" in blocked:
                blocked.pop(f"{ch}:{signal_id}", None)
                self._set(db, "blocked_signals", blocked)
        self._recover(at)
        with self.store.transaction() as db:
            db.execute("UPDATE decisions SET config_hash=?,input_hash=?,pre_risk=?,post_risk=?,first_reason=?,reasons=?,phase=?,payload=? WHERE decision_id=?",
                       (config_hash, input_hash, pre, post, first, reasons, phase, payload, did))
        return True

    def _pipeline_balance(self, channel, signal, event_ns, initial, kind):
        """The pipeline's own simulated balance when it sized this signal.

        Rebuilt from the account's copy of the pipeline's realized legs (append-only signals
        table, identical in live and replay): initial funds plus every partial/exit pnl that
        was realized before the signal. An entry excludes its own trade's legs; a pending
        order counts legs strictly before placement, matching how its size was estimated.
        """
        own_trade = str(signal.get("trade_id")) if kind == "entry" else None
        total = float(initial)
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute("SELECT event_ns,payload FROM signals WHERE channel=? AND event_ns<=? "
                              "AND (signal_id LIKE 'trade:%:exit' OR signal_id LIKE 'trade:%:partial:%') "
                              "ORDER BY event_ns,signal_id", (channel, int(event_ns))).fetchall()
        for leg_ns, raw in rows:
            leg = json.loads(raw)
            if leg.get("kind") not in ("partial", "exit"):
                continue
            if kind == "order_place" and int(leg_ns) >= int(event_ns):
                continue
            if own_trade is not None and str(leg.get("trade_id")) == own_trade:
                continue
            total += float(leg.get("pnl_usd", 0) or 0)
        return total

    def _shared_equity_size(self, channel, signal, obs, equity, event_ns, kind):
        """Size an opening signal on the shared account equity (config sizing: shared_equity).

        Returns (record, reject_code). A pipeline sizing by risk percentage gets
        lots × account equity ÷ its own balance at the signal, floored to its lot step;
        a fixed-lot pipeline keeps its lots. Below the minimum lot is a rejection, never rounded up.
        """
        import math
        source_cfg = obs.get("config") or {}
        pipeline_sizing = source_cfg.get("sizing") if isinstance(source_cfg.get("sizing"), dict) else {}
        spec = source_cfg.get("spec") if isinstance(source_cfg.get("spec"), dict) else {}
        mode = pipeline_sizing.get("mode")
        pipeline_lots = signal.get("lots")
        record = {"mode": "shared_equity", "pipeline_mode": mode, "pipeline_lots": pipeline_lots}
        if mode == "fixed":
            record.update(account_lots=pipeline_lots, lot_scale=1.0)
            return record, None
        if mode != "risk":
            return record, "sizing_unavailable"
        try:
            lots = float(pipeline_lots)
            initial = float(source_cfg["initial_balance"])
            step, min_lot = float(spec["lot_step"]), float(spec["min_lot"])
            account_equity = float(equity)
        except (KeyError, TypeError, ValueError, OverflowError):
            return record, "sizing_unavailable"
        if not all(math.isfinite(v) for v in (lots, initial, step, min_lot, account_equity)) \
                or lots <= 0 or initial <= 0 or step <= 0 or min_lot < 0 or account_equity <= 0:
            return record, "sizing_unavailable"
        balance = self._pipeline_balance(channel, signal, event_ns, initial, kind)
        if not math.isfinite(balance) or balance <= 0:
            record["pipeline_balance"] = balance
            return record, "sizing_unavailable"
        account_lots = floor_lots(lots * account_equity / balance, step)
        record.update(pipeline_balance=balance, account_equity=account_equity,
                      account_lots=account_lots, lot_scale=account_lots / lots)
        if account_lots < min_lot - 1e-12:
            return record, "below_min_lot"
        return record, None

    def _process(self, channel, sid, signal, obs, event_ns, at, *, account_recovery_ns=None,
                 observations=None, revalue_existing_usd=False):
        from .rules import Decision, Holding, Intent, Market, RiskState, decide

        state = self._state_snapshot()
        positions = state.get("positions", {})
        orders = state.get("orders", {})
        equity = float(state.get("equity", self.cfg.initial_balance))
        peak = float(state.get("drawdown_reference", state.get("peak_equity", equity)))
        day_start = float(state.get("day_start_equity", equity))
        halted = bool(state.get("halted", False))
        prior_day = state.get("day")
        kind = signal.get("kind", "entry")
        legacy_allowlist = getattr(self, "_historical_decision_allowlist", None)
        if (getattr(self, "_replaying", False) and getattr(self, "_legacy_valuation_mode", False)
                and (legacy_allowlist is None or hashlib.sha256(f"portfolio-1:{channel}:{sid}".encode()).hexdigest()
                     in legacy_allowlist)
                and self._restore_recorded_decision(channel, sid, at)):
            return
        if kind == "reject_evidence":
            self._record_excluded(channel, sid, signal, event_ns, at, reason="source_rejected")
            return
        blocked = state.get("blocked_signals", {})
        blocked_key = f"{channel}:{sid}"
        was_blocked = blocked_key in blocked
        row = signal.get("source_row") or {}
        linked_order = (row.get("entry_order") or {}).get("order_id") if kind == "entry" else None
        risk_orders = dict(orders)
        if linked_order is not None:
            risk_orders.pop(f"{channel}:{linked_order}", None)
        if kind in ("partial", "exit", "modify") and f"{channel}:{signal.get('trade_id')}" not in positions:
            with sqlite3.connect(self.database) as db:
                pending = db.execute("SELECT payload FROM signals WHERE channel=?", (channel,)).fetchall()
                prior_entries = [json.loads(x[0]) for x in pending
                                 if json.loads(x[0]).get("kind") == "entry"
                                 and str(json.loads(x[0]).get("trade_id")) == str(signal.get("trade_id"))]
                unresolved = any(self._decision_exists(channel, e.get("id")) is False for e in prior_entries)
            if unresolved:
                return
            self._record_excluded(channel, sid, signal, event_ns, at, reason="position_unavailable")
            return
        if kind == "entry" and linked_order is not None and f"{channel}:{linked_order}" not in orders:
            self._record_excluded(channel, sid, signal, event_ns, at, reason="source_order_unreserved")
            return
        quote_clock = max(int(event_ns), int(obs.get("effective_decision_ns",
                                                    obs.get("synchronized_decision_ns", event_ns))))
        if revalue_existing_usd:
            holdings, holdings_mark_ready, affected_quotes = self._revalue_holdings(
                positions, risk_orders, event_ns=event_ns, observations=observations,
                state=state, decision_ns=quote_clock)
        else:
            holdings = self._holdings(positions, risk_orders)
            holdings_mark_ready = True
            affected_quotes = []
        intent_kind = {"entry":"open", "order_place":"open", "partial":"reduce", "exit":"reduce",
                       "order_release":"release", "modify":"protective"}.get(kind, "open")
        price = signal.get("entry")
        source_cfg = obs.get("config", {})
        spec = source_cfg.get("spec", {})
        contract_size = signal.get("contract_size", spec.get("contract_size", spec.get("contract_size_units")))
        pip_size = signal.get("pip_size", spec.get("pip_size"))
        intent_lots = signal.get("lots", 0)
        sizing_record = sizing_reject = None
        if intent_kind == "open" and self.cfg.sizing == "shared_equity":
            sizing_record, sizing_reject = self._shared_equity_size(channel, signal, obs, equity, event_ns, kind)
            if sizing_reject is None:
                intent_lots = sizing_record["account_lots"]
        elif intent_kind == "reduce":
            held = positions.get(f"{channel}:{signal.get('trade_id')}") or {}
            if "lot_scale" in held:
                # 持倉是按共用資金換算開的：減倉手數與已實現盈虧按同一比例落到帳戶。
                scale = float(held["lot_scale"])
                pipeline_lots = float(signal.get("lots", 0) or 0)
                pipeline_pnl = float(signal.get("pnl_usd", 0) or 0)
                sizing_record = {"mode": "shared_equity", "pipeline_lots": pipeline_lots,
                                 "account_lots": (float(held.get("lots") or 0) if kind == "exit"
                                                  else pipeline_lots * scale),
                                 "lot_scale": scale, "pipeline_pnl_usd": pipeline_pnl,
                                 "account_pnl_usd": pipeline_pnl * scale}
        intent = Intent(intent_kind, signal.get("symbol"), signal.get("direction"), price,
                        signal.get("stop"), intent_lots, contract_size,
                        pip_size, event_ns if linked_order is not None else int(signal.get("signal_ns") or event_ns),
                        None if signal.get("expiry_ns") is None else int(signal["expiry_ns"]))
        # Select an exact bar-close mark; its receiver timestamp is the freshness evidence.
        # Closed source bars retain the bid/ask OHLC fields and full row for audit evidence.
        with sqlite3.connect(self.database) as db:
            found = db.execute("SELECT payload FROM market_bars WHERE channel=? AND close_ns=?",
                               (channel, event_ns)).fetchone()
        exact = json.loads(found[0]) if found else None
        mark = {}
        if exact:
            mark = {"recv_ns": exact.get("recv_ns"), "source": exact.get("source", exact.get("source_kind")),
                    "quality": exact.get("quality"), "bar": exact}
        recv_ns = int(mark["recv_ns"]) if mark.get("recv_ns") is not None else None
        decision_ns = quote_clock
        if exact:
            bid, ask, quote_reason = self._validated_quote(exact, decision_ns)
            mark.update({"reliable": quote_reason not in ("unreliable", "missing"), "quote_reason": quote_reason,
                         "bid": bid, "ask": ask})
        if was_blocked:
            blocked.pop(blocked_key, None)
        # Risk limits are evaluated on the signal's place in the event timeline.
        # Recovery time is evidence only for freshness/expiry of a deferred entry.
        day = dt.datetime.fromtimestamp(event_ns / 1e9, tz=dt.timezone.utc).date().isoformat()
        if prior_day != day:
            day_start = equity
        market = Market(decision_ns, recv_ns, bool(mark.get("reliable", False)),
                        bool(exact is not None and obs.get("account_ready", False)
                             and obs.get("valuation_ready", False) and not obs.get("paused", False)),
                             tuple(affected_quotes), mark.get("quote_reason"))
        recovery_ready = bool(obs.get("account_ready", False)) or intent_kind != "open"
        daily_locked = bool(state.get("daily_locked", False)) if prior_day == day else False
        risk_state = RiskState(equity, day_start, peak, halted, daily_locked,
                               holdings, recovery_ready, state.get("manual_mode", "allow"))
        decision = decide(risk_state, intent, market, self.cfg)
        if sizing_reject is not None:
            decision = Decision(False, sizing_reject, (sizing_reject,))
        # Staleness / TTL are evaluated against the recorded instant. Previously blocked entries
        # are revisited at recovery wall time; source event time stays immutable.
        did = hashlib.sha256(f"portfolio-1:{channel}:{sid}".encode()).hexdigest()
        observation_hash = digest([signal.get("input_hash"), mark, affected_quotes])
        decision_signal = {k: v for k, v in signal.items() if k != "source_row"}
        body = {"accepted": decision.accepted, "reason": decision.reason, "reasons": list(decision.reasons),
                "risk_usd": decision.risk_usd, "usd_notional": decision.usd_notional,
                "signal": decision_signal, "linked_order_id": linked_order,
                "market": mark, "affected_quotes": affected_quotes,
                "observation_hash": observation_hash,
                "config_hash": self.cfg.config_hash, "decision_ns": decision_ns}
        if sizing_record is not None:
            body["sizing"] = sizing_record
        pre = self._risk_snapshot(risk_state)
        self._fault("before_reservation", did)
        with self.store.transaction() as db:
            self._set(db, "blocked_signals", blocked)
            if intent_kind == "open" and decision.accepted:
                db.execute("INSERT OR IGNORE INTO reservations VALUES(?,?,?,?,?,?)",
                           (did, channel, sid, "unknown", encode(body), at))
            db.execute("INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (did, channel, sid, event_ns, self.cfg.config_hash, observation_hash, encode(pre), encode(pre),
                        decision.reason, encode(list(decision.reasons)), "reserved", encode(body)))
        self._fault("after_reservation", did)
        self._recover(at)
        # ACK applies all economic output atomically in _recover().

    @staticmethod
    def _holdings(positions, orders):
        from .rules import Holding
        items = list(positions.values()) + list(orders.values())
        return Holding(len(items), sum(float(x.get("risk_usd", 0)) for x in items),
                       sum(float(x.get("usd_long", 0)) for x in items),
                       sum(float(x.get("usd_short", 0)) for x in items))

    def _revalue_holdings(self, positions, orders, *, event_ns, observations, state, decision_ns=None):
        from .rules import Holding
        items = [(key, x, True) for key, x in positions.items()]
        items += [(key, x, False) for key, x in orders.items()]
        marks_ready = True
        affected_quotes = []
        decision_ns = int(event_ns if decision_ns is None else decision_ns)
        usd_long = usd_short = 0.0
        with sqlite3.connect(self.database) as db:
            for key, item, is_position in items:
                channel = item.get("channel")
                if not channel:
                    marks_ready = False
                    affected_quotes.append({"owner": None, "symbol": item.get("symbol"),
                                            "reason": "missing", "key": key,
                                            "kind": "position" if is_position else "reservation"})
                    continue
                row = db.execute("SELECT payload FROM market_bars WHERE channel=? AND close_ns=?",
                                 (channel, int(event_ns))).fetchone()
                mark_price = None
                bar = json.loads(row[0]) if row else None
                if bar is None:
                    excluded = not state.get("included", {}).get(channel, False)
                    closed = self._confirmed_closed(observations.get(channel, {}), int(event_ns))
                    if not (excluded or closed):
                        marks_ready = False
                        affected_quotes.append({"owner": channel, "symbol": item.get("symbol"),
                                                "reason": "missing", "key": key,
                                                "kind": "position" if is_position else "reservation",
                                                "close_ns": None, "recv_ns": None})
                        continue
                    prior = db.execute("SELECT payload FROM market_bars WHERE channel=? AND close_ns<? "
                                       "ORDER BY close_ns DESC LIMIT 1",
                                       (channel, int(event_ns))).fetchone()
                    bar = json.loads(prior[0]) if prior else None
                quote_reason = "missing" if bar is None else None
                if bar is not None:
                    bid, ask, quote_reason = self._validated_quote(bar, decision_ns)
                    if quote_reason is None:
                        mark_price = bid if item.get("direction") == "long" else ask
                if quote_reason:
                    marks_ready = False
                    affected_quotes.append({"owner": channel, "symbol": item.get("symbol"),
                                            "reason": quote_reason, "key": key,
                                            "kind": "position" if is_position else "reservation",
                                            "close_ns": bar.get("close_ns") if bar else None,
                                            "recv_ns": bar.get("recv_ns") if bar else None})
                    if is_position:
                        old = state.get("marks", {}).get(key) or {}
                        last_good = old.get("last_usable", {}) if old.get("status") != "usable" else old
                        mark_price = last_good.get("price") or item.get("entry") or item.get("entry_price")
                    else:
                        # Reservation's prior price is not a current valuation.
                        continue
                if mark_price is None:
                    marks_ready = False
                    affected_quotes.append({"owner": channel, "symbol": item.get("symbol"),
                                            "reason": "missing", "key": key,
                                            "kind": "position" if is_position else "reservation",
                                            "close_ns": bar.get("close_ns") if bar else None,
                                            "recv_ns": bar.get("recv_ns") if bar else None})
                    continue
                try:
                    contract = float(item.get("contract_size") or 0)
                    lots = float(item.get("lots") or 0)
                    mark_price = float(mark_price)
                    if mark_price <= 0 or contract <= 0 or lots <= 0:
                        marks_ready = False
                        affected_quotes.append({"owner": channel, "symbol": item.get("symbol"),
                                                "reason": "unreliable", "key": key,
                                                "kind": "position" if is_position else "reservation"})
                        continue
                    notional = mark_price * contract * lots
                    usd_long += notional if item.get("direction") == "short" else 0.0
                    usd_short += notional if item.get("direction") == "long" else 0.0
                except (KeyError, TypeError, ValueError):
                    marks_ready = False
                    affected_quotes.append({"owner": channel, "symbol": item.get("symbol"),
                                            "reason": "unreliable", "key": key,
                                            "kind": "position" if is_position else "reservation",
                                            "close_ns": bar.get("close_ns") if bar else None,
                                            "recv_ns": bar.get("recv_ns") if bar else None})
                    continue
        affected_quotes.sort(key=lambda x: (str(x.get("owner", "")), str(x.get("symbol", "")),
                                            str(x.get("kind", "")), str(x.get("key", "")), str(x.get("reason", ""))))
        holding = Holding(len(items), sum(float(x.get("risk_usd", 0)) for _, x, _ in items),
                          usd_long, usd_short)
        return holding, marks_ready, affected_quotes

    @staticmethod
    def _quote_pair(bar):
        """Extract the same validated bid/ask pair for equity and exposure marks."""
        if isinstance(bar.get("bid_close"), bool) or isinstance(bar.get("ask_close"), bool):
            raise ValueError("boolean quote")
        bid = float(bar.get("bid_close"))
        ask = float(bar.get("ask_close"))
        import math
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > 0 and ask >= bid):
            raise ValueError("invalid bid/ask quote")
        return bid, ask

    @staticmethod
    def _risk_snapshot(state):
        return {"equity": state.equity, "day_start_equity": state.day_start_equity,
                "peak_equity": state.peak_equity, "halted": state.halted,
                "daily_locked": state.daily_locked, "holdings": vars(state.holdings),
                **({"manual_mode": state.manual_mode} if state.manual_mode != "allow" else {})}

    def replay(self, path, now=None, *, _snapshot=None):
        """Rebuild recorded source inputs from zero into a temporary account database."""
        temp = validate_database_path(path, self.protected_roots)
        if temp.exists():
            raise FileExistsError(f"replay target already exists: {temp}")
        if temp == self.database or temp == self.database.with_suffix(self.database.suffix + ".lock"):
            raise ValueError("replay target aliases live account storage")
        if _snapshot is None:
            with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as source_db:
                source_db.execute("BEGIN")
                snapshot = self._load_replay_inputs(source_db)
        else:
            snapshot = _snapshot
        checkpoint = snapshot.get("checkpoint")
        initial = snapshot.get("initial_config")
        start_cfg = Config.from_dict(initial) if initial and not checkpoint else self.cfg
        other = Account(start_cfg, temp, self.journals, pause=self.pause, capture_pause=self._capture_pause,
                        fault=self.fault, protected_roots=self.protected_roots)
        other._replaying = True
        if checkpoint:
            other._seed_from_checkpoint(checkpoint)
        inputs = snapshot["inputs"]
        decisions = snapshot["decisions_for_replay"]
        reservations = snapshot["reservations_for_replay"]
        other._historical_decisions = {(str(r[1]), str(r[2])): (r, reservations.get(r[0])) for r in decisions}
        cutovers = {}
        for _event_id, _at, _kind, raw, _hash in snapshot.get("cutovers", inputs):
            if _kind == "legacy_quote_cutover":
                marker = json.loads(raw)
                cutovers[int(marker["source_event_id"])] = marker
        blob_db = closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True))
        with blob_db as samples:
            self._replay_inputs(other, inputs, cutovers, samples)
        return other.status()

    def _replay_inputs(self, other, inputs, cutovers, samples):
        # Replay only persisted inputs; no source read or fresh pause decision is made.
        for source_event_id, at, kind, payload, expected_hash in inputs:
            data = json.loads(payload)
            if kind == "source_observation":
                data = unpack_source_event(samples, data)
            actual_hash = digest(data) if kind == "source_observation" else digest([kind, data, int(at)])
            if actual_hash != expected_hash:
                raise ValueError(f"persisted account input corruption at event {kind}@{at}")
            if kind == "source_observation":
                marker = cutovers.get(int(source_event_id))
                other._legacy_valuation_mode = not (isinstance(data, dict)
                                                    and data.get("quote_validation_version") == 2)
                other._legacy_valuation_cutoff_ns = (int(marker.get("valuation_ns", -1))
                                                     if marker else None)
                other._historical_decision_allowlist = (set(marker.get("decision_ids", []))
                                                         if marker else None)
                other._legacy_cutover_seed = (marker.get("threshold_state") if marker else None)
                other._legacy_cutover_seeded = False
                observations, recovery_ns, account_lagged, revalue = other._decode_observation_event(data)
                if marker:
                    revalue = True
                other._advance_observations(observations, int(at),
                                            account_recovery_ns=recovery_ns,
                                            account_lagged=account_lagged,
                                            revalue_existing_usd=revalue)
                other._legacy_valuation_mode = False
                other._legacy_valuation_cutoff_ns = None
                other._historical_decision_allowlist = None
                other._legacy_cutover_seed = None
                other._legacy_cutover_seeded = False
            elif kind == "legacy_quote_cutover":
                continue
            elif kind == "config_migration":
                with other.store.transaction() as db:
                    other._migrate_config(db, data, int(at))
            else:
                other._control(kind, data, int(at))

    def compare(self, path, now=None, *, full=False):
        # Pin both input and checkpoint rows to one SQLite read cut.  In WAL mode
        # this read transaction remains stable while replay runs in its own DB.
        # Default: replay from the latest stored checkpoint; full=True replays from the first event.
        snapshot = self._read_compare_snapshot(use_checkpoint=not full)
        end_event_id = snapshot["end_event_id"]
        rows = [[int(row[0]), int(row[1]), row[2], row[3], row[4]] for row in snapshot["inputs"]]
        checkpoint = snapshot.get("checkpoint")
        input_hash = digest([checkpoint["body_hash"], rows]) if checkpoint else digest(rows)
        status = snapshot["status"]
        config_hash = snapshot["config_hash"]
        metadata = {"end_event_id": end_event_id, "input_hash": input_hash,
                    "config_hash": config_hash,
                    "checkpoint_event_id": checkpoint["event_id"] if checkpoint else None}
        replayed = self.replay(path, now, _snapshot=snapshot)
        # A new event after the pinned cut makes this comparison stale, even if
        # the old checkpoint happens to match.
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            latest_event_id = int(db.execute("SELECT COALESCE(MAX(id),0) FROM account_events").fetchone()[0])
            advanced = latest_event_id > end_event_id or Store.read_snapshot(db) != status
        if advanced:
            return {"equal": None, "mismatch": [], "replayed": replayed,
                    **metadata, "latest_event_id": latest_event_id,
                    "reason_code": "SNAPSHOT_ADVANCED",
                    "message": "資料已推進，請對同一快照比較"}
        current = {"account_id": "portfolio-1", "config_hash": config_hash,
                   "state": {k: json.loads(v) for k, v in status["state"].items()},
                   "cursors": {k: json.loads(v) for k, v in status["cursors"].items()},
                   "decisions": status["decisions"], "fills": status["fills"],
                   "reservations": status["reservations"]}
        fields = ("state", "cursors", "decisions", "fills", "reservations")
        mismatch = [{"field": key, "expected": current[key], "actual": replayed[key]}
                    for key in fields if replayed[key] != current[key]]
        if mismatch:
            # Report focused field paths for first divergent serialized row as well.
            for item in mismatch:
                if item["field"] in ("state", "cursors"):
                    exp, act = item.pop("expected"), item.pop("actual")
                    item["differences"] = [{"key": k, "expected": exp.get(k), "actual": act.get(k)}
                                           for k in sorted(set(exp) | set(act)) if exp.get(k) != act.get(k)]
                    continue
                if item["field"] in ("decisions", "fills", "reservations"):
                    expected, actual = item["expected"], item["actual"]
                    limit = max(len(expected), len(actual))
                    for i in range(limit):
                        a = expected[i] if i < len(expected) else None
                        b = actual[i] if i < len(actual) else None
                        if a != b:
                            item["first_difference"] = {"index": i, "expected": a, "actual": b,
                                                         "expected_count": len(expected), "actual_count": len(actual)}
                            break
        return {"equal": not mismatch, "mismatch": mismatch, "replayed": replayed,
                **metadata, "latest_event_id": latest_event_id,
                "reason_code": None, "message": None}


__all__ = ["Account"]
