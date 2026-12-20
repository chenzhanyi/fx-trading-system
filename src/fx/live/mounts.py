"""真倉掛載登記：哪些策略掛到哪個真倉帳戶（MT4 行情來源）、目前是啟用還是暫停。

這一層只管「登記」：掛載、暫停、恢復、卸下，狀態原子寫入 ``mounts.json``，每次變更追加一行到
``events.jsonl`` 留痕。它刻意不引用下單網關、路由登記表或 EA 協議——掛載不等於送單；
真正送單要另經用戶批准後，由網關的路由登記表接上（見 docs/實盤並軌設計草案-2026-11-29.md）。

資格判斷不在這裡（要讀策略庫與影子運行），由呼叫端判定後才調用 ``mount``。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 1
STATES = ("active", "paused")
ACCOUNT_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,79}")
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
ID_RE = re.compile(r"m[0-9a-f]{12}")
MAX_MOUNTS = 200


class MountError(ValueError):
    """Rejected mount operation; ``status`` mirrors the HTTP code the console should answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MountStore:
    def __init__(self, directory: Path, *, clock=_now):
        self.dir = Path(directory)
        self.path = self.dir / "mounts.json"
        self.events = self.dir / "events.jsonl"
        self._clock = clock
        self._lock = threading.Lock()

    # ── 讀 ──────────────────────────────────────────────
    def _load(self) -> dict:
        if not self.path.is_file():
            return {"schema": SCHEMA, "mounts": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise MountError(500, f"掛載記錄讀不出來：{type(e).__name__}") from None
        if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("mounts"), list):
            raise MountError(500, "掛載記錄格式不對")
        return data

    def list(self, account: str | None = None) -> list[dict]:
        with self._lock:
            rows = self._load()["mounts"]
        return [dict(r) for r in rows if account is None or r.get("account") == account]

    def get(self, mount_id: str) -> dict:
        for row in self.list():
            if row.get("id") == mount_id:
                return row
        raise MountError(404, "找不到這筆掛載")

    # ── 寫 ──────────────────────────────────────────────
    def _save(self, data: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        data["updated_at"] = self._clock()
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".mounts.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _event(self, action: str, row: dict) -> None:
        line = {"at": self._clock(), "action": action, "id": row["id"], "account": row["account"],
                "strategy": row["strategy"], "version": row.get("version"), "state": row.get("state")}
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.events.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    def mount(self, *, account: str, server: str, workstation: str | None, strategy: str, version: int,
              symbol: str, timeframe: str | None, shadow_pipelines: list[str],
              alias_accounts: set[str] | None = None) -> dict:
        if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
            raise MountError(400, "帳戶代號格式不對")
        if not isinstance(strategy, str) or not CODE_RE.fullmatch(strategy):
            raise MountError(400, "策略代號格式不對")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise MountError(400, "策略版本不對")
        with self._lock:
            data = self._load()
            rows = data["mounts"]
            equivalent = {account} | (alias_accounts or set())
            if any(r.get("account") in equivalent and r.get("strategy") == strategy for r in rows):
                raise MountError(409, "這個策略已掛在這個帳戶上")
            if len(rows) >= MAX_MOUNTS:
                raise MountError(409, "掛載數已達上限")
            now = self._clock()
            row = {"id": "m" + secrets.token_hex(6), "account": account, "server": server,
                   "workstation": workstation, "strategy": strategy, "version": version, "symbol": symbol,
                   "timeframe": timeframe, "shadow_pipelines": list(shadow_pipelines), "state": "active",
                   "mounted_at": now, "updated_at": now}
            rows.append(row)
            self._save(data)
            self._event("mount", row)
            return dict(row)

    def set_state(self, mount_id: str, state: str) -> dict:
        if state not in STATES:
            raise MountError(400, "狀態不對")
        with self._lock:
            data = self._load()
            row = next((r for r in data["mounts"] if r.get("id") == mount_id), None)
            if row is None:
                raise MountError(404, "找不到這筆掛載")
            if row.get("state") == state:
                raise MountError(409, "已是暫停狀態" if state == "paused" else "已在啟用狀態")
            row["state"], row["updated_at"] = state, self._clock()
            self._save(data)
            self._event("pause" if state == "paused" else "resume", row)
            return dict(row)

    def unmount(self, mount_id: str) -> dict:
        with self._lock:
            data = self._load()
            row = next((r for r in data["mounts"] if r.get("id") == mount_id), None)
            if row is None:
                raise MountError(404, "找不到這筆掛載")
            data["mounts"] = [r for r in data["mounts"] if r is not row]
            self._save(data)
            self._event("unmount", row)
            return dict(row)

    def history(self, account: str | None = None, limit: int = 50) -> list[dict]:
        if not self.events.is_file():
            return []
        out = []
        try:
            lines = self.events.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for raw in reversed(lines):
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if isinstance(ev, dict) and (account is None or ev.get("account") == account):
                out.append(ev)
                if len(out) >= limit:
                    break
        return out
