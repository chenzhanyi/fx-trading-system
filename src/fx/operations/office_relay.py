"""Trusted configuration and canonical SSH argv for the Office relay."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import ipaddress
from pathlib import Path

SSH_EXECUTABLE = "/usr/bin/ssh"
_PATH_CONTROL_CHARS = ("\x00", "\n", "\r")


def _safe_absolute_path(path: object) -> bool:
    return isinstance(path, str) and path.startswith("/") and not any(ch in path for ch in _PATH_CONTROL_CHARS)


@dataclass(frozen=True)
class OfficeRelayConfig:
    endpoint: str
    ssh_port: int
    identity_file: str
    known_hosts_file: str
    connect_timeout_s: int
    bridge_port: int
    wait_host: str
    host_key_alias: str | None = None

    def argv(self) -> list[str]:
        """Build the one supported direct Tailscale reverse-forward command."""
        return self._argv(include_config_sandbox=True)

    def baseline_argv(self) -> list[str]:
        """Build the exact command emitted by the pre-H4 plist generator."""
        return self._argv(include_config_sandbox=False)

    def _argv(self, *, include_config_sandbox: bool) -> list[str]:
        args = [SSH_EXECUTABLE]
        for label, path in (("identity_file", self.identity_file), ("known_hosts_file", self.known_hosts_file)):
            # Paths are individual argv values, so spaces are safe and were
            # accepted by the original plist generator. Keep option-like,
            # relative, and line-breaking values out of the trusted command.
            if not _safe_absolute_path(path):
                raise ValueError(f"Office SSH {label} 必須是安全的絕對路徑")
        if include_config_sandbox:
            args += ["-F", "/dev/null"]
        args += [
            "-T", "-p", str(self.ssh_port),
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.known_hosts_file}",
            "-o", "GlobalKnownHostsFile=none",
        ]
        if self.host_key_alias:
            args += ["-o", f"HostKeyAlias={self.host_key_alias}"]
        args += [
            "-o", "IdentitiesOnly=yes",
            "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
            "-o", "ForwardAgent=no",
            "-o", "RequestTTY=no",
            "-o", f"ConnectTimeout={self.connect_timeout_s}",
            "-o", "ServerAliveInterval=5",
            "-o", "ConnectionAttempts=1",
            "-i", self.identity_file,
            "-o", "BatchMode=yes",
            "-N", "-R", f"127.0.0.1:80:127.0.0.1:{self.bridge_port}",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveCountMax=2",
            self.endpoint,
        ]
        return args

    def as_json_dict(self) -> dict[str, object]:
        return asdict(self)


def office_relay_config(settings: dict | None = None) -> OfficeRelayConfig:
    """Load validated application settings and construct immutable relay config."""
    if settings is None:
        from fx.data import config
        settings = config.settings()
    from fx.shadow.hosts import load_hosts

    bridge = settings.get("bridge") or {}
    bridge_port = bridge.get("port", 8790)
    if isinstance(bridge_port, bool) or not isinstance(bridge_port, int) or not 1 <= bridge_port <= 65535:
        raise ValueError("bridge.port 須為 1–65535 的整數")
    host = load_hosts(settings).get("windows-office")
    if host is None or not host.enabled:
        raise ValueError("Office SSH relay 未啟用")
    raw_host = (((settings or {}).get("shadow") or {}).get("workers") or {}).get("windows-office") or {}
    for key in ("identity_file", "known_hosts_file"):
        raw_path = raw_host.get(key)
        if isinstance(raw_path, str) and (raw_path.startswith("-") or any(ch in raw_path for ch in _PATH_CONTROL_CHARS)):
            raise ValueError(f"Office SSH {key} 含不安全的開頭或控制字元")
    raw_bind = str(bridge.get("bind", "127.0.0.1"))
    try:
        from fx.bridge.bindaddr import resolve_bind
        from fx.bridge.httpd import ConfigError
        wait_host, _note = resolve_bind(raw_bind)
    except (ConfigError, OSError, ValueError):
        wait_host = raw_bind
    if not wait_host or any(ch.isspace() or ord(ch) < 32 for ch in wait_host):
        raise ValueError("bridge.bind 無效")
    try:
        wait_ip = ipaddress.ip_address(wait_host)
    except ValueError as exc:
        raise ValueError("bridge.bind 必須解析為本機 IP 位址") from exc
    if wait_ip.is_unspecified or wait_ip.is_multicast or wait_ip.is_reserved:
        raise ValueError("bridge.bind 不是可連線的本機 IP 位址")
    # Settings parsing validates endpoint, pinned files, port, alias and timeout.
    identity = str(Path(host.identity_file).expanduser().resolve())
    known_hosts = str(Path(host.known_hosts_file).expanduser().resolve())
    if any(not _safe_absolute_path(path) for path in (identity, known_hosts)):
        raise ValueError("Office SSH identity_file / known_hosts_file 不可含 NUL 或換行")
    return OfficeRelayConfig(
        endpoint=host.destination,
        ssh_port=host.port,
        identity_file=identity,
        known_hosts_file=known_hosts,
        connect_timeout_s=host.connect_timeout_s,
        bridge_port=bridge_port,
        wait_host=wait_host,
        host_key_alias=host.host_key_alias,
    )
