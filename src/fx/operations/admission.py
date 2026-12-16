"""Cross-process admission gate for console-managed operations.

Call :func:`work_lease` around a bounded write/dispatch transaction. A service
quiesce closes admission under the same flock, then waits for leases to drain;
it never kills work or assumes an HTTP response means a ledger write finished.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import time
from pathlib import Path


class AdmissionClosed(RuntimeError):
    pass


class AdmissionGate:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "admission.json"
        self.lock_path = self.root / "admission.lock"

    @contextlib.contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _read(self):
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("schema") != "fx-operation-admission-v1":
                raise ValueError
            value.setdefault("active", {})
            return value
        except FileNotFoundError:
            return {"schema": "fx-operation-admission-v1", "closed": False,
                    "token": None, "active": {}}
        except (OSError, ValueError, TypeError):
            raise RuntimeError("operation admission state is unreadable; fail closed") from None

    def _write(self, state):
        tmp = self.state_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.state_path)

    @staticmethod
    def _pid_alive(pid):
        try:
            os.kill(int(pid), 0)
            return True
        except ProcessLookupError:
            return False
        except (PermissionError, ValueError, TypeError):
            return True

    def _prune_dead(self, state):
        active = state.get("active") or {}
        for key, value in list(active.items()):
            if not self._pid_alive((value or {}).get("pid")):
                active.pop(key, None)
        state["active"] = active

    def status(self):
        with self._locked():
            state = self._read()
            self._prune_dead(state)
            self._write(state)
            return {"closed": bool(state.get("closed")), "active_count": len(state["active"]),
                    "active": list(state["active"].values())}

    def is_open(self):
        """Check admission without housekeeping, writing state or exposing the owner's token."""
        with self._locked():
            return self._read().get("closed") is False

    def owner_token(self):
        """Internal recovery hook; callers must never publish this in status APIs."""
        with self._locked():
            state = self._read()
            return state.get("token") if state.get("closed") else None

    @contextlib.contextmanager
    def work_lease(self, owner: str):
        if not isinstance(owner, str) or not owner or len(owner) > 160:
            raise ValueError("invalid admission lease owner")
        lease_id = secrets.token_hex(16)
        with self._locked():
            state = self._read()
            self._prune_dead(state)
            if state.get("closed"):
                self._write(state)
                raise AdmissionClosed("operation admission is quiesced")
            state["active"][lease_id] = {"id": lease_id, "owner": owner, "pid": os.getpid(),
                                         "started_at": time.time()}
            self._write(state)
        try:
            yield lease_id
        finally:
            with self._locked():
                state = self._read()
                state.get("active", {}).pop(lease_id, None)
                self._write(state)

    def close(self, token: str, *, timeout: float = 30.0, poll: float = 0.1):
        if not isinstance(token, str) or len(token) < 16:
            raise ValueError("invalid quiesce token")
        with self._locked():
            state = self._read()
            self._prune_dead(state)
            if state.get("closed") and state.get("token") != token:
                raise RuntimeError("admission gate is owned by another quiesce token")
            state.update(closed=True, token=token, closed_at=time.time())
            self._write(state)
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._locked():
                state = self._read()
                self._prune_dead(state)
                self._write(state)
                if not state["active"]:
                    return {"closed": True, "drained": True, "active_count": 0, "token": token}
            if time.monotonic() >= deadline:
                raise RuntimeError("active operation leases are still draining; gate remains closed")
            time.sleep(max(0.01, poll))

    def release(self, token: str):
        with self._locked():
            state = self._read()
            if not state.get("closed") or state.get("token") != token:
                raise RuntimeError("quiesce token does not own the admission gate")
            self._prune_dead(state)
            state.update(closed=False, token=None, released_at=time.time())
            self._write(state)
            return {"closed": False, "released": True, "active_count": len(state["active"])}


class ResearchAdmissionGate(AdmissionGate):
    """Research work participates in both independent and whole-system drains."""

    def __init__(self, root: Path):
        super().__init__(root)
        self.local = AdmissionGate(self.root / "research")

    def is_open(self):
        return self.local.is_open() and super().is_open()

    def status(self):
        status = super().status()
        return {**status, "closed": status["closed"] or not self.local.is_open()}

    @contextlib.contextmanager
    def work_lease(self, owner: str):
        # Neither gate holds its file lock during the body. If the global
        # gate closes while entering, the local reservation is unwound too.
        with self.local.work_lease(owner), super().work_lease(owner) as lease_id:
            yield lease_id


@contextlib.contextmanager
def work_lease(root: Path, owner: str):
    """Convenience API for task managers that know the shared operation root."""
    with AdmissionGate(root).work_lease(owner) as lease_id:
        yield lease_id
