"""Console view of configured workstations and their last SSH probe."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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
        if not host.enabled:
            raise ValueError("工作站未啟用")
        with self._lock:
            client = bool(self._entries.get(host, ({},))[0].get("client"))
            if any(row["state"] == "installing" for row in self._deployments.values()):
                raise ValueError("已有工作站正在安裝或更新")
            if client:
                # 已裝桌面客戶端：原地「只更新後端」（整個 src/fx 代碼＋COT 就緒檢查，失敗自動還原）
                self._deployments[host.id] = {"state": "installing", "mode": "update-backend",
                                              "started_at": datetime.now(timezone.utc).isoformat()}
                Thread(target=self._update_backend, args=(host,), daemon=True).start()
                return
            runtime, wheels = self.package(settings)
            if not runtime.is_file() or not wheels.is_dir():
                raise ValueError("本機未準備 Windows 安裝包")
            self._deployments[host.id] = {"state": "installing"}
            Thread(target=self._install, args=(host, runtime, wheels), daemon=True).start()

    def _update_backend(self, host):
        import subprocess
        import sys
        started = self._deployments.get(host.id, {}).get("started_at")
        row = {"state": "installed", "mode": "update-backend", "started_at": started}
        try:
            r = subprocess.run([sys.executable, str(ROOT / "scripts" / "deploy_windows_client.py"),
                                "update-backend", host.id], cwd=ROOT, capture_output=True, timeout=900)
            if r.returncode != 0:
                text = (r.stdout + r.stderr).decode("utf-8", "replace")
                lines = [l for l in text.splitlines() if l.strip() and "post-quantum" not in l
                         and "store now" not in l and "be upgraded" not in l]
                row = {"state": "failed", "mode": "update-backend", "started_at": started,
                       "error": "\n".join(lines[-6:])[-600:] or f"返回碼 {r.returncode}"}
        except Exception as exc:  # noqa: BLE001
            row = {"state": "failed", "mode": "update-backend", "started_at": started,
                   "error": f"{type(exc).__name__}: {exc}"[:600]}
        row["finished_at"] = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._deployments[host.id] = row
            self._entries.pop(host, None)          # 下一次列表即重新探測，看指紋是否已一致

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
                    rows.append({"id": name, "host": host.host, "enabled": False,
                                 "research_enabled": host.research_enabled, "state": "disabled"})
                    continue
                previous, due, busy = self._entries.get(host, ({}, 0, False))
                if not busy and monotonic() >= due:
                    self._entries[host] = previous, due, True
                    Thread(target=self._check, args=(host,), daemon=True).start()
                row = {"id": name, "host": host.host, "enabled": True,
                       "research_enabled": host.research_enabled, "state": "checking", **previous,
                       "deployment": self._deployments.get(name)}
                # 檢查更新：探測到的引擎指紋與本機不同（incompatible）⟹ 可遠程更新
                row["update_available"] = row.get("state") == "incompatible"
                rows.append(row)
        return rows

    def installing(self) -> list[str]:
        """Accepted manual installs outlive the HTTP request and must drain before shutdown."""
        with self._lock:
            return sorted(name for name, row in self._deployments.items() if row["state"] == "installing")

    def cached(self, hosts) -> list[dict]:
        """The last probe result of each host, without starting any probe (for the compute ledger)."""
        rows = []
        with self._lock:
            for name, host in hosts.items():
                if not host.enabled:
                    rows.append({"id": name, "host": host.host, "enabled": False,
                                 "research_enabled": host.research_enabled, "state": "disabled"})
                    continue
                previous = self._entries.get(host, ({},))[0]
                rows.append({"id": name, "host": host.host, "enabled": True,
                             "research_enabled": host.research_enabled, "state": "checking", **previous})
        return rows

    @staticmethod
    def _probe(host, mux=False):
        if not host.enabled:
            return {"id": host.id, "host": host.host, "enabled": False,
                    "research_enabled": host.research_enabled, "state": "disabled"}
        try:
            result = probe(host, timeout=getattr(host, "probe_timeout_s", 5), mux=mux)
            state = result["status"]
            if state == "worker_ready":
                state = "ready" if (result.get("platform") == "Windows" and
                                    result.get("deps_sha256") == deps_sha256()["combined"]) else "incompatible"
            row = {"state": state, "hostname": result.get("host") or host.host, "error": result.get("error")}
            if result.get("resource_profile") in ("light", "limited"):
                row["resource_profile"] = result["resource_profile"]
                row["resource_limits"] = result.get("resource_limits")
            if "client" in result:
                row["client"] = result["client"]
            for key in ("total_physical_bytes", "process_memory_limit_bytes", "deps_sha256", "placement"):
                if key in result:
                    row[key] = result[key]
            if isinstance(result.get("admission"), dict):
                row["admission"] = result["admission"]
        except (OSError, ValueError, KeyError):
            row = {"state": "offline", "error": "probe_failed"}
        row["last_checked"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return {"id": host.id, "host": host.host, "enabled": True,
                "research_enabled": host.research_enabled, **row}

    def dispatch_inventory(self, hosts):
        """Check live admission without holding either scheduler's lock."""
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(lambda host: self._probe(host, mux=True), hosts.values()))

    def _check(self, host):
        row = self._probe(host)
        with self._lock:
            self._entries[host] = row, monotonic() + 15, False
