"""Authenticated, outbound SSH inventory for Windows shadow workers.

Host entries come only from the local application settings.  SSH is pinned to
an explicitly configured known-hosts file and never falls back to interactive
password or host-key prompts.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from typing import Any

_a_screen_worker = ContextVar("a_screen_worker", default=None)


@contextmanager
def a_screen_market_cache(worker):
    """Select the registered read-only market profile for this screening request."""
    token = _a_screen_worker.set(worker)
    try:
        yield
    finally:
        _a_screen_worker.reset(token)

_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}\Z")
_USER_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
_DNS_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
# Remote values are deliberately shell-token shaped. No whitespace, expansion,
# redirection, quoting, or command separators can enter from configuration.
_REMOTE_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:\\-]+\Z")


def _host_name(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ValueError("host 須為 IPv4 位址或合法主機名稱")
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        if ":" in value:
            raise ValueError("host 僅支援 IPv4 位址或合法主機名稱") from None
        if any(not _DNS_LABEL_RE.fullmatch(label) for label in value.rstrip(".").split(".")):
            raise ValueError("host 須為 IPv4 位址或合法主機名稱")
        return value
    if parsed.version != 4:
        raise ValueError("host 僅支援 IPv4 位址或合法主機名稱")
    return value


def _host_key_alias(value: Any) -> str:
    """Validate a known-host identity, including OpenSSH's bracketed port form."""
    if isinstance(value, str):
        match = re.fullmatch(r"\[([0-9.]+)\]:(\d{1,5})", value)
        if match:
            try:
                address = ipaddress.ip_address(match.group(1))
            except ValueError:
                raise ValueError("host_key_alias 須為合法主機名稱或 [IPv4]:port") from None
            port = int(match.group(2))
            if address.version == 4 and 1 <= port <= 65535:
                return value
            raise ValueError("host_key_alias 須為合法主機名稱或 [IPv4]:port")
        if value.startswith("["):
            raise ValueError("host_key_alias 須為合法主機名稱或 [IPv4]:port")
    return _host_name(value)


def _local_file(value: Any, key: str) -> Path:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{key} 須為本機檔案路徑")
    path = Path(os.path.expandvars(value)).expanduser()
    return path.resolve(strict=False)


def _remote_path(value: Any, key: str, *, allow_absolute: bool) -> str:
    if not isinstance(value, str) or not value or not _REMOTE_TOKEN_RE.fullmatch(value):
        raise ValueError(f"{key} 含有不支援的遠端 shell 字元")
    normalized = value.replace("\\", "/")
    if not allow_absolute and (normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized)):
        raise ValueError(f"{key} 須為遠端使用者家目錄下的相對路徑")
    if any(part == ".." for part in normalized.split("/")):
        raise ValueError(f"{key} 不可包含上層目錄")
    return value


def _remote_arg(value: str) -> str:
    if not isinstance(value, str) or not value or not _REMOTE_TOKEN_RE.fullmatch(value):
        raise ValueError("SSH 遠端命令參數含有不支援的 shell 字元")
    # The whitelist excludes whitespace and shell metacharacters, so plain
    # tokens work in both cmd.exe and the POSIX shell used by scp servers.
    return value


def _remote_home(value: Any) -> str | None:
    if value is None:
        return None
    # Explicit worker homes are Windows drive-rooted paths. Keep this narrower
    # than the general python executable path accepted elsewhere.
    if not isinstance(value, str) or not _REMOTE_TOKEN_RE.fullmatch(value):
        raise ValueError("remote_home 須為安全的 Windows 絕對目錄")
    normalized = value.replace("\\", "/")
    if not re.fullmatch(r"[A-Za-z]:/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+/?", normalized):
        raise ValueError("remote_home 須為安全的 Windows 絕對目錄")
    if any(part in {".", ".."} for part in normalized[3:].split("/")):
        raise ValueError("remote_home 須為安全的 Windows 絕對目錄")
    return normalized.rstrip("/")


# Connection reuse (OpenSSH ControlMaster) is opt-in per host and per call.
# The control sockets live in a private per-user directory under the home
# directory: macOS temp paths are too long for a Unix domain socket.
MULTIPLEX_PERSIST_MAX_S = 120
_MUX_DIR_NAME = ".fxcm"
_MUX_SOCKET_MAX_LEN = 100  # sun_path is 104 bytes on macOS, 108 on Linux
_MUX_DIR_RE = re.compile(r"[A-Za-z0-9_./-]+\Z")


def _mux_dir() -> Path | None:
    """Return the private control-socket directory, or None when unusable.

    Never raises: an unusable directory simply disables multiplexing, which
    yields exactly the argv used without it.
    """
    try:
        directory = Path.home() / _MUX_DIR_NAME
        text = str(directory)
        # ssh expands %-tokens and splits on whitespace in -o values.
        if not _MUX_DIR_RE.fullmatch(text) or len(text) + 1 + 20 > _MUX_SOCKET_MAX_LEN:
            return None
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return None
        if info.st_mode & 0o077:
            os.chmod(directory, 0o700)
            if directory.lstat().st_mode & 0o077:
                return None
        return directory
    except (OSError, RuntimeError):
        return None


def _upload_path(value: str | Path) -> str:
    if not isinstance(value, (str, Path)):
        raise ValueError("local_file 須為本機檔案路徑")
    path = str(value)
    if not path or "\x00" in path:
        raise ValueError("local_file 須為本機檔案路徑")
    return path


@dataclass(frozen=True)
class Host:
    """One configured Windows worker reachable through pinned SSH."""

    id: str
    host: str
    user: str
    identity_file: Path
    known_hosts_file: Path
    python: str = "python"
    remote_root: str = ".fx-shadow-worker"
    enabled: bool = True
    port: int = 22
    remote_home: str | None = None
    connect_timeout_s: int = 3
    multiplex_persist_s: int = 0
    host_key_alias: str | None = None
    research_enabled: bool = True
    probe_timeout_s: int = 5
    market_cache_only: bool = False
    estimated_rtt_ms: int = 0
    scp_sftp_options: tuple[str, ...] = ()
    screen_a_cache_only: bool = False

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}"

    def home_path(self, relative: str) -> str:
        """Return an SSH/SCP path relative to the configured home directory."""
        relative = _remote_path(relative, "worker path", allow_absolute=False).replace("\\", "/")
        if self.remote_home:
            return self.remote_home.replace("\\", "/") + "/" + relative
        return relative

    @property
    def powershell_home(self) -> str:
        """PowerShell expression for the SSH/SFTP home directory."""
        if self.remote_home:
            return "'" + self.remote_home.replace("/", "\\") + "'"
        return "$env:USERPROFILE"

    @property
    def powershell_worker_root(self) -> str:
        """PowerShell expression for the worker root below the home directory."""
        return f"(Join-Path {self.powershell_home} '{self.remote_root.replace('/', chr(92))}')"

    def worker_path(self, relative: str) -> str:
        """Return an SCP path below remote_root, based at SSH home."""
        relative = _remote_path(relative, "worker path", allow_absolute=False).replace("\\", "/")
        return self.home_path(f"{self.remote_root}/{relative}")

    def control_path(self) -> Path | None:
        """Control socket for this exact host configuration, or None when off/unusable."""
        if not self.multiplex_persist_s:
            return None
        directory = _mux_dir()
        if directory is None:
            return None
        # Every option that shapes the master's authentication is part of the
        # key, so a master is never shared by two differently pinned entries.
        identity = "\0".join((self.id, self.user, self.host, str(self.port),
                               str(self.identity_file), str(self.known_hosts_file),
                               self.host_key_alias or ""))
        return directory / hashlib.sha256(identity.encode()).hexdigest()[:20]

    def _mux_options(self, mux: bool) -> list[str]:
        if not mux:
            return []
        path = self.control_path()
        if path is None:
            return []
        return ["-o", "ControlMaster=auto", "-o", f"ControlPath={path}",
                "-o", f"ControlPersist={self.multiplex_persist_s}"]

    def _scp_sftp_options(self) -> list[str]:
        return [part for option in self.scp_sftp_options for part in ("-X", option)]

    def multiplexing(self) -> bool:
        """True when a ``mux=True`` request would actually reuse connections."""
        return bool(self._mux_options(True))

    def reset_master(self) -> None:
        """Forget a possibly broken control socket; the next call connects afresh.

        Sessions still running on the old master keep running; it exits after
        its ControlPersist idle time.
        """
        path = self.control_path()
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass

    def close_master(self, *, timeout: float = 5.0) -> bool:
        """Ask an existing master to exit (``ssh -O exit``); never opens a connection."""
        path = self.control_path()
        if path is None or not path.exists():
            return False
        ssh = shutil.which("ssh") or "ssh"
        try:
            completed = subprocess.run(
                [ssh, "-o", f"ControlPath={path}", "-p", str(self.port),
                 *( ["-o", f"HostKeyAlias={self.host_key_alias}"] if self.host_key_alias else [] ),
                 "-O", "exit", self.destination],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return completed.returncode == 0

    def _base_command(self, *, batch: bool, mux: bool = False) -> list[str]:
        ssh = shutil.which("ssh") or "ssh"
        return [
            ssh,
            "-T",
            "-p", str(self.port),
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.known_hosts_file}",
            "-o", "GlobalKnownHostsFile=none",
            *( ["-o", f"HostKeyAlias={self.host_key_alias}"] if self.host_key_alias else [] ),
            "-o", "IdentitiesOnly=yes",
            "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
            "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes",
            "-o", "RequestTTY=no",
            "-o", f"ConnectTimeout={self.connect_timeout_s}",
            "-o", "ServerAliveInterval=5",
            "-o", "ConnectionAttempts=1",
            "-i", str(self.identity_file),
            *( ["-o", "BatchMode=yes"] if batch else [] ),
            *self._mux_options(mux),
            self.destination,
        ]

    def command(self, *remote: str, batch: bool = True, mux: bool = False) -> list[str]:
        """Build an SSH argv for a conservative remote command and arguments.

        ``mux=True`` reuses a shared connection when the host enables it; use
        it only for short control calls, never for long computations.
        """
        if not remote:
            raise ValueError("SSH 遠端命令不可為空")
        return [*self._base_command(batch=batch, mux=mux), " ".join(_remote_arg(part) for part in remote)]

    def upload_command(self, local_file: str | Path, remote_relative_file: str, *, mux: bool = False) -> list[str]:
        """Build a pinned SCP upload into a path relative to the remote home."""
        remote = _remote_path(remote_relative_file, "remote_relative_file", allow_absolute=False).replace("\\", "/")
        if ":" in remote:
            raise ValueError("remote_relative_file 不可包含冒號")
        remote = self.home_path(remote)
        scp = shutil.which("scp") or "scp"
        return [
            scp,
            *self._scp_sftp_options(),
            "-P", str(self.port),
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.known_hosts_file}",
            "-o", "GlobalKnownHostsFile=none",
            *( ["-o", f"HostKeyAlias={self.host_key_alias}"] if self.host_key_alias else [] ),
            "-o", "IdentitiesOnly=yes",
            "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
            "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes",
            "-o", f"ConnectTimeout={self.connect_timeout_s}",
            "-o", "ServerAliveInterval=5",
            "-o", "ConnectionAttempts=1",
            "-o", "BatchMode=yes",
            *self._mux_options(mux),
            "-i", str(self.identity_file),
            _upload_path(local_file),
            f"{self.destination}:{remote}",
        ]

    def sftp_resume_command(self, *, mux: bool = False) -> list[str]:
        """Build pinned SFTP stdin-batch transport for resumable artifact uploads."""
        sftp = shutil.which("sftp") or "sftp"
        return [sftp, *self._scp_sftp_options(), "-b", "-", "-P", str(self.port),
                "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={self.known_hosts_file}",
                "-o", "GlobalKnownHostsFile=none",
                *( ["-o", f"HostKeyAlias={self.host_key_alias}"] if self.host_key_alias else [] ),
                "-o", "IdentitiesOnly=yes", "-o", "PasswordAuthentication=no",
                "-o", "KbdInteractiveAuthentication=no", "-o", "ForwardAgent=no",
                "-o", "ClearAllForwardings=yes", "-o", f"ConnectTimeout={self.connect_timeout_s}",
                "-o", "ServerAliveInterval=5", "-o", "ConnectionAttempts=1",
                "-o", "BatchMode=yes", *self._mux_options(mux), "-i", str(self.identity_file),
                self.destination]

    def download_command(self, remote_relative_file: str, local_file: str | Path, *,
                         mux: bool = False) -> list[str]:
        """Build a pinned SCP download from a path relative to the remote home."""
        remote = _remote_path(remote_relative_file, "remote_relative_file", allow_absolute=False).replace("\\", "/")
        if ":" in remote:
            raise ValueError("remote_relative_file 不可包含冒號")
        remote = self.home_path(remote)
        scp = shutil.which("scp") or "scp"
        return [
            scp,
            *self._scp_sftp_options(),
            "-P", str(self.port),
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.known_hosts_file}",
            "-o", "GlobalKnownHostsFile=none",
            *( ["-o", f"HostKeyAlias={self.host_key_alias}"] if self.host_key_alias else [] ),
            "-o", "IdentitiesOnly=yes",
            "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
            "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes",
            "-o", f"ConnectTimeout={self.connect_timeout_s}",
            "-o", "ServerAliveInterval=5",
            "-o", "ConnectionAttempts=1",
            "-o", "BatchMode=yes",
            *self._mux_options(mux),
            "-i", str(self.identity_file),
            f"{self.destination}:{remote}",
            _upload_path(local_file),
        ]

    def worker_command(self, *, mux: bool = False) -> list[str]:
        """Build the SSH argv that starts the worker from its private directory."""
        root = _remote_arg(self.remote_root)
        if self.remote_home:
            root = _remote_arg(self.remote_home.replace("/", "\\") + "\\" + self.remote_root.replace("/", "\\"))
        python = _remote_arg(self.python)
        # OpenSSH for Windows uses cmd.exe as its default remote shell. Keep the
        # only shell operators here, with all configurable tokens validated.
        remote = f"cd /d {root} && {python} -u -m fx.shadow.worker"
        return [*self._base_command(batch=True, mux=mux), remote]


def run_multiplexed(host: Host, build, run, *, retry_codes=(255,)):
    """Run ``build(mux)`` through ``run``, retrying once without reuse on transport failure.

    ``build(True)`` may equal ``build(False)`` (host setting off): then it runs
    once, exactly as before. Otherwise a multiplexed attempt that exits with a
    code in ``retry_codes`` (``None`` = any non-zero, for scp, which reports a
    lost connection as 1) drops the control socket and runs once more without
    multiplexing. Exceptions (timeouts, cancellation) are never retried.
    """
    argv = build(True)
    if argv == build(False):
        return run(argv)
    result = run(argv)
    code = result.returncode
    if not code or (retry_codes is not None and code not in retry_codes):
        return result
    host.reset_master()
    return run(build(False))


def close_masters(hosts) -> int:
    """Close every live control master for the given hosts; returns how many closed."""
    values = hosts.values() if isinstance(hosts, dict) else hosts
    return sum(1 for host in values if host.close_master())


def load_hosts(settings: dict) -> dict[str, Host]:
    """Load and validate ``shadow.workers`` without opening network connections."""
    if not isinstance(settings, dict):
        raise ValueError("設定須為映射")
    shadow = settings.get("shadow") or {}
    if not isinstance(shadow, dict):
        raise ValueError("shadow 須為映射")
    workers = shadow.get("workers", {})
    if not isinstance(workers, dict):
        raise ValueError("shadow.workers 須為主機代號映射")
    result: dict[str, Host] = {}
    for host_id, entry in workers.items():
        if not isinstance(host_id, str) or not _ID_RE.fullmatch(host_id):
            raise ValueError("shadow.workers 主機代號格式錯誤")
        if not isinstance(entry, dict):
            raise ValueError(f"shadow.workers.{host_id} 須為映射")
        try:
            hostname = _host_name(entry["host"])
            user = entry["user"]
            if not isinstance(user, str) or not _USER_RE.fullmatch(user):
                raise ValueError("user 須為合法 SSH 使用者名稱")
            identity = _local_file(entry["identity_file"], "identity_file")
            known_hosts = _local_file(entry["known_hosts_file"], "known_hosts_file")
            py = _remote_path(entry.get("python", "python"), "python", allow_absolute=True)
            root = _remote_path(entry.get("remote_root", ".fx-shadow-worker"), "remote_root", allow_absolute=False)
            remote_home = _remote_home(entry.get("remote_home"))
            connect_timeout_s = entry.get("connect_timeout_s", 3)
            if (isinstance(connect_timeout_s, bool) or not isinstance(connect_timeout_s, int)
                    or not 1 <= connect_timeout_s <= 60):
                raise ValueError("connect_timeout_s 須為 1–60 的整數")
            enabled = entry.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError("enabled 須為布林值")
            port = entry.get("port", 22)
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ValueError("port 須為 1–65535 的整數")
            multiplex = entry.get("multiplex_persist_s", 0)
            if (isinstance(multiplex, bool) or not isinstance(multiplex, int)
                    or not 0 <= multiplex <= MULTIPLEX_PERSIST_MAX_S):
                raise ValueError(f"multiplex_persist_s 須為 0–{MULTIPLEX_PERSIST_MAX_S} 的整數")
            host_key_alias = entry.get("host_key_alias")
            if host_key_alias is not None:
                host_key_alias = _host_key_alias(host_key_alias)
            research_enabled = entry.get("research_enabled", True)
            if not isinstance(research_enabled, bool):
                raise ValueError("research_enabled 須為布林值")
            probe_timeout_s = entry.get("probe_timeout_s", 5)
            if (isinstance(probe_timeout_s, bool) or not isinstance(probe_timeout_s, int)
                    or not 1 <= probe_timeout_s <= 60):
                raise ValueError("probe_timeout_s 須為 1–60 的整數")
            market_cache_only = entry.get("market_cache_only", False)
            if not isinstance(market_cache_only, bool):
                raise ValueError("market_cache_only 須為布林值")
            screen_a_cache_only = entry.get("screen_a_cache_only", False)
            if not isinstance(screen_a_cache_only, bool):
                raise ValueError("screen_a_cache_only 須為布林值")
            if screen_a_cache_only and _a_screen_worker.get() == host_id:
                market_cache_only = True
            estimated_rtt_ms = entry.get("estimated_rtt_ms", 0)
            if (isinstance(estimated_rtt_ms, bool) or not isinstance(estimated_rtt_ms, int)
                    or not 0 <= estimated_rtt_ms <= 5000):
                raise ValueError("estimated_rtt_ms 須為 0–5000 的整數")
            raw_sftp_options = entry.get("scp_sftp_options", [])
            if (not isinstance(raw_sftp_options, list) or len(raw_sftp_options) > 4
                    or any(not isinstance(option, str) for option in raw_sftp_options)):
                raise ValueError("scp_sftp_options 須為最多4個字串的清單")
            sftp_options = []
            for option in raw_sftp_options:
                match = re.fullmatch(r"(nrequests|buffer)=(\d+)", option)
                if not match or any(x.startswith(match.group(1) + "=") for x in sftp_options):
                    raise ValueError("scp_sftp_options 僅接受不重複的 nrequests / buffer")
                number = int(match.group(2))
                if ((match.group(1) == "nrequests" and not 1 <= number <= 64)
                        or (match.group(1) == "buffer" and not 4096 <= number <= 262144)):
                    raise ValueError("scp_sftp_options 數值超出安全範圍")
                sftp_options.append(option)
        except KeyError as exc:
            raise ValueError(f"shadow.workers.{host_id} 缺少必要欄位 {exc.args[0]}") from None
        except (TypeError, ValueError) as exc:
            raise ValueError(f"shadow.workers.{host_id}: {exc}") from None
        result[host_id] = Host(host_id, hostname, user, identity, known_hosts, py, root, enabled, port,
                               remote_home, connect_timeout_s, multiplex, host_key_alias, research_enabled,
                               probe_timeout_s, market_cache_only, estimated_rtt_ms, tuple(sftp_options),
                               screen_a_cache_only=screen_a_cache_only)
    return result


_ADMISSION_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")


def _admission(value: Any) -> dict[str, Any] | None:
    """Validate the worker's memory admission verdict; drop it when malformed."""
    if not isinstance(value, dict) or type(value.get("ok")) is not bool:
        return None
    reason = value.get("reason")
    if reason is not None and (not isinstance(reason, str) or not _ADMISSION_REASON_RE.fullmatch(reason)):
        return None
    if value["ok"] == (reason is not None):
        return None
    result: dict[str, Any] = {"ok": value["ok"], "reason": reason}
    for key in ("physical_available_bytes", "commit_available_bytes"):
        number = value.get(key)
        if number is not None and (type(number) is not int or number < 0):
            return None
        result[key] = number
    for key in ("required_physical_bytes", "required_commit_bytes"):
        number = value.get(key)
        if type(number) is not int or number < 0:
            return None
        result[key] = number
    return result


def probe(host: Host, *, timeout: float | None = None, mux: bool = False) -> dict[str, Any]:
    """Probe SSH and the worker protocol, returning only non-secret metadata.

    ``mux=True`` (dispatch readiness checks) reuses a shared connection when
    the host enables it, retrying once without it on an SSH failure.
    """
    timeout = host.probe_timeout_s if timeout is None else timeout
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 60:
        raise ValueError("probe timeout 須介於 0 與 60 秒")
    if not host.enabled:
        return {"id": host.id, "status": "disabled"}
    payload = json.dumps({"op": "ping", "controller": True}, separators=(",", ":")) + "\n"
    try:
        if mux:
            deadline = time.monotonic() + timeout

            def _run(argv):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                return subprocess.run(argv, input=payload, text=True, capture_output=True,
                                      timeout=left, check=False)
            completed = run_multiplexed(host, lambda m: host.worker_command(mux=m), _run)
        else:
            completed = subprocess.run(
                host.worker_command(), input=payload, text=True, capture_output=True,
                timeout=timeout, check=False,
            )
    except subprocess.TimeoutExpired:
        return {"id": host.id, "status": "offline", "error": "timeout"}
    except OSError as exc:
        # Do not return exception text: it may include local paths or arguments.
        return {"id": host.id, "status": "offline", "error": type(exc).__name__}
    if completed.returncode == 255:
        return {"id": host.id, "status": "offline", "error": "ssh_failed"}
    if completed.returncode:
        return {"id": host.id, "status": "ssh_online", "error": "worker_not_ready"}
    try:
        reply = json.loads(completed.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"id": host.id, "status": "ssh_online", "error": "invalid_worker_reply"}
    if not isinstance(reply, dict):
        return {"id": host.id, "status": "ssh_online", "error": "worker_not_ready"}
    admission = _admission(reply.get("admission"))
    if reply.get("ok") is not True or reply.get("protocol") != 1:
        result = {"id": host.id, "status": "ssh_online", "error": "worker_not_ready"}
        if admission is not None:
            result["admission"] = admission
        return result
    platform = reply.get("platform")
    remote_host = reply.get("host")
    if not isinstance(remote_host, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,253}", remote_host):
        remote_host = None
    fingerprint = reply.get("deps_sha256")
    if not isinstance(platform, str) or not re.fullmatch(r"[A-Za-z0-9_. -]{1,80}", platform):
        platform = None
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        fingerprint = None
    result = {
        "id": host.id,
        "status": "worker_ready",
        "host": remote_host,
        "platform": platform,
        "deps_sha256": fingerprint,
    }
    if isinstance(reply.get("placement"), dict):
        from ..edge.shadow_resources import public_observation
        result["placement"] = public_observation(reply["placement"])
    if reply.get("resource_policy") == "enabled" and reply.get("resource_limits_applied") is True:
        # 舊版工作程式沒有 exclusive 欄位 ⟹ 視為獨佔（light，同時一項）；明確 False ⟹ 有上限但可並行
        result["resource_profile"] = "limited" if reply.get("exclusive") is False else "light"
        limits = reply.get("resource_limits")
        if isinstance(limits, dict):
            rate, memory = limits.get("cpu_rate"), limits.get("job_memory_limit")
            if (type(rate) is int and 100 <= rate <= 10000 and rate % 100 == 0
                    and type(memory) is int and 256 * 1024**2 <= memory <= 65536 * 1024**2
                    and memory % 1024**2 == 0):
                result["resource_limits"] = {"cpu_percent": rate // 100, "memory_mib": memory // 1024**2}
    if admission is not None:
        result["admission"] = admission
    # Optional numbers from newer workers; absent or malformed (old worker) means no key.
    for key, floor in (("total_physical_bytes", 1), ("process_memory_limit_bytes", 1)):
        number = reply.get(key)
        if type(number) is int and floor <= number < 1 << 50:
            result[key] = number
    client = reply.get("client")
    if isinstance(client, dict) and isinstance(client.get("accepting"), bool):
        result["client"] = {"accepting": client["accepting"]}
        seen = client.get("controller_last_seen")
        if isinstance(seen, str) and len(seen) <= 40:
            try:
                timestamp = datetime.fromisoformat(seen)
                if timestamp.tzinfo is not None:
                    result["client"]["controller_last_seen"] = timestamp.isoformat()
            except ValueError:
                pass
    return result
