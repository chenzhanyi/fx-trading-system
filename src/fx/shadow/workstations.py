"""Console view of configured workstations and their last SSH probe."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

from ..stratgen.freeze import deps_sha256
from ..data.config import ROOT
from .deploy import deploy
from .hosts import probe


class Workstations:
    def __init__(self):
        self._lock = Lock()
        self._entries = {}
        self._deployments = {}

    @staticmethod
    def package(settings):
        cfg = (settings.get("shadow") or {}).get("worker_package") or {}
        runtime = ROOT / cfg.get("runtime", ".cache/shadow-worker/python-embed.zip")
        wheels = ROOT / cfg.get("wheels", ".cache/shadow-worker/wheels")
        return runtime, wheels

    def install(self, host, settings):
        runtime, wheels = self.package(settings)
        if not host.enabled or not runtime.is_file() or not wheels.is_dir():
            raise ValueError("工作站未啟用或本機未準備 Windows 安裝包")
        with self._lock:
            if any(row["state"] == "installing" for row in self._deployments.values()):
                raise ValueError("已有工作站正在安裝")
            self._deployments[host.id] = {"state": "installing"}
            Thread(target=self._install, args=(host, runtime, wheels), daemon=True).start()

    def _install(self, host, runtime: Path, wheels: Path):
        row = {"state": "installed"}
        try:
            deploy(host, runtime, wheels)
        except Exception as exc:
            row = {"state": "failed", "error": type(exc).__name__}
        with self._lock:
            self._deployments[host.id] = row
            self._entries.pop(host, None)

    def list(self, hosts) -> list[dict]:
        rows = []
        with self._lock:
            for name, host in hosts.items():
                if not host.enabled:
                    rows.append({"id": name, "host": host.host, "enabled": False, "state": "disabled"})
                    continue
                previous, due, busy = self._entries.get(host, ({}, 0, False))
                if not busy and monotonic() >= due:
                    self._entries[host] = previous, due, True
                    Thread(target=self._check, args=(host,), daemon=True).start()
                rows.append({"id": name, "host": host.host, "enabled": True, "state": "checking", **previous,
                             "deployment": self._deployments.get(name)})
        return rows

    def _check(self, host):
        try:
            result = probe(host)
            state = result["status"]
            if state == "worker_ready":
                state = "ready" if (result.get("platform") == "Windows" and
                                    result.get("deps_sha256") == deps_sha256()["combined"]) else "incompatible"
            row = {"state": state, "hostname": result.get("host") or host.host, "error": result.get("error")}
            if result.get("resource_profile") == "light":
                row["resource_profile"] = "light"
        except (OSError, ValueError, KeyError):
            row = {"state": "offline", "error": "probe_failed"}
        row["last_checked"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            self._entries[host] = row, monotonic() + 15, False
