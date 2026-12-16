"""Local service for the simulated portfolio. Only its owner applies Web guard requests."""
from __future__ import annotations

import fcntl
import json
import math
import signal
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from ..edge.outbox import atomic_write_json
from .cli import _database_target
from .monitor import PortfolioMonitor, empty_snapshot, monitor_config, validate_guard_change


OBSERVE_SECONDS = 60.0
STALE_SECONDS = 180.0
COMMAND_SECONDS = 15.0
POLL_SECONDS = 0.25
OFFLINE = "組合模擬監測尚未啟動或已停止"
STALE = "組合模擬監測的回報已過期，請等候最新巡檢"
UNCERTAIN = "尚未收到護欄操作結果，請重新查看目前模式及版本後再決定"


class PortfolioUnavailable(ValueError):
    """The service cannot currently confirm a status or control request."""


def _directory(settings, root, cfg):
    db, _ = _database_target(SimpleNamespace(database=None, shadow_dir=None), cfg, settings, Path(root))
    directory = db.with_name(db.name + ".monitor")
    if directory.is_symlink():
        raise ValueError("組合模擬監測目錄不可使用符號連結")
    return directory


def _read(path):
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    return value if isinstance(value, dict) else {}


@contextmanager
def _lease(path, identity, *, create=False):
    # Keep this inode in place: replacing a flock file leaves its old owner locked separately.
    with path.open("a+" if create else "r+", encoding="ascii") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stream.seek(0)
        stream.truncate()
        stream.write(identity)
        stream.flush()
        yield


def _holder(path):
    """A marker left by a crashed process has no live flock and is never accepted."""
    try:
        with path.open("r", encoding="ascii") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return stream.read(32)
    except FileNotFoundError:
        pass
    return None


def _publish(directory, owner, snapshot):
    atomic_write_json(directory / "status.json", {
        "owner": owner, "updated_at": time.time(), "snapshot": snapshot,
    })


def _process_request(directory, owner, monitor, previous):
    try:
        request = _read(directory / "request.json")
    except (ValueError, UnicodeError):
        return previous
    request_id = request.get("id")
    if not request_id or request_id == previous or request.get("owner") != owner:
        return previous
    expires = request.get("expires")
    if (type(expires) not in (int, float) or not math.isfinite(expires) or time.monotonic() >= expires
            or _holder(directory / "control.lock") != request_id):
        return request_id

    response = {"id": request_id, "owner": owner}
    try:
        snapshot = monitor.change(request.get("mode"), request.get("revision"))
    except ValueError as exc:
        response["error"] = str(exc)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        response["unavailable"] = f"組合模擬護欄暫時無法更新。{exc}"
    else:
        _publish(directory, owner, snapshot)
        response["snapshot"] = snapshot
    atomic_write_json(directory / "response.json", response)
    return request_id


def run(settings, root, stop, *, interval=OBSERVE_SECONDS, poll=POLL_SECONDS):
    monitor = PortfolioMonitor(settings, root)
    if monitor.config_error:
        raise ValueError(monitor.config_error)
    if not monitor.cfg.enabled:
        return
    directory = _directory(settings, root, monitor.cfg)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    from ..live.auto_preview import daily_worker
    owner = uuid.uuid4().hex
    try:
        with _lease(directory / "owner.lock", owner, create=True), daily_worker(root, settings):
            (directory / "control.lock").touch(mode=0o600, exist_ok=True)
            _publish(directory, owner, monitor.snapshot)
            next_observe = 0.0
            previous = None
            try:
                while not stop.is_set():
                    if time.monotonic() >= next_observe:
                        _publish(directory, owner, monitor.observe())
                        next_observe = time.monotonic() + interval
                    if stop.is_set():
                        break
                    previous = _process_request(directory, owner, monitor, previous)
                    stop.wait(max(0, min(poll, next_observe - time.monotonic())))
            finally:
                _publish(directory, owner, empty_snapshot(True, OFFLINE))
    except BlockingIOError:
        raise ValueError("此組合帳戶已有監測服務執行中") from None


def serve(settings, root):
    stop = threading.Event()

    def request_stop(*_):
        stop.set()

    old = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        run(settings, root, stop)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


class PortfolioClient:
    """Read the last publication; relay explicit controls to the live owner of this database."""

    def __init__(self, settings, root):
        cfg, self.config_error = monitor_config(settings)
        self.enabled = cfg is not None and cfg.enabled
        self.directory = None
        if self.enabled:
            try:
                self.directory = _directory(settings, root, cfg)
            except (OSError, ValueError) as exc:
                self.config_error = f"組合模擬設定無法使用。{exc}"

    def _current(self):
        if self.directory is None:
            raise PortfolioUnavailable(self.config_error or "組合模擬帳戶已停用")
        try:
            state = _read(self.directory / "status.json")
            owner = _holder(self.directory / "owner.lock")
        except (OSError, ValueError) as exc:
            raise PortfolioUnavailable("暫時無法讀取組合模擬監測回報") from exc
        if not owner or owner != state.get("owner"):
            raise PortfolioUnavailable(OFFLINE)
        updated = state.get("updated_at")
        if type(updated) not in (int, float) or not 0 <= time.time() - updated <= STALE_SECONDS:
            raise PortfolioUnavailable(STALE)
        snapshot = state.get("snapshot")
        if not isinstance(snapshot, dict) or snapshot.get("enabled") is not True:
            raise PortfolioUnavailable("組合模擬監測回報不完整")
        return owner, snapshot

    @property
    def snapshot(self):
        if self.directory is None:
            return empty_snapshot(self.enabled, self.config_error)
        try:
            return self._current()[1]
        except PortfolioUnavailable as exc:
            return empty_snapshot(self.enabled, str(exc))

    def change(self, mode, revision):
        owner, snapshot = self._current()
        validate_guard_change(snapshot, mode, revision)
        request_id = uuid.uuid4().hex
        try:
            with _lease(self.directory / "control.lock", request_id):
                if _holder(self.directory / "owner.lock") != owner:
                    raise PortfolioUnavailable(OFFLINE)
                deadline = time.monotonic() + COMMAND_SECONDS
                request = self.directory / "request.json"
                atomic_write_json(request, {"id": request_id, "owner": owner, "mode": mode,
                                            "revision": revision, "expires": deadline})
                try:
                    while time.monotonic() < deadline:
                        response = _read(self.directory / "response.json")
                        if response.get("id") == request_id and response.get("owner") == owner:
                            if "error" in response:
                                raise ValueError(response["error"])
                            if "unavailable" in response:
                                raise PortfolioUnavailable(response["unavailable"])
                            if isinstance(response.get("snapshot"), dict):
                                return response["snapshot"]
                            raise PortfolioUnavailable(UNCERTAIN)
                        if _holder(self.directory / "owner.lock") != owner:
                            break
                        time.sleep(0.05)
                finally:
                    request.unlink(missing_ok=True)
        except BlockingIOError:
            raise ValueError("另一個護欄操作正在處理，請稍後重新查看版本") from None
        except OSError as exc:
            raise PortfolioUnavailable(UNCERTAIN) from exc
        raise PortfolioUnavailable(UNCERTAIN)
