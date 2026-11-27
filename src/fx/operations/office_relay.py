"""Trusted configuration and canonical SSH argv for the Office relay."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import ipaddress
import hashlib
import json
import os
from pathlib import Path
import re
from copy import deepcopy
from datetime import datetime, timezone
import stat
import tempfile

SSH_EXECUTABLE = "/usr/bin/ssh"
_PATH_CONTROL_CHARS = ("\x00", "\n", "\r")
_ENV_REF_RE = re.compile(r"\$(\w+|\{[^}]*\}?)", re.ASCII)


def _safe_absolute_path(path: object) -> bool:
    return isinstance(path, str) and path.startswith("/") and not any(ch in path for ch in _PATH_CONTROL_CHARS)


def _has_missing_env_reference(value: str) -> bool:
    for match in _ENV_REF_RE.finditer(value):
        name = match.group(1)
        if name.startswith("{"):
            if not name.endswith("}"):
                continue
            name = name[1:-1]
        if name and "=" not in name and name not in os.environ:
            return True
    return False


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
    unresolved_paths: tuple[str, ...] = ()
    path_templates: tuple[str, str] = ("", "")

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
        value = asdict(self)
        value.pop("path_templates", None)
        if not self.unresolved_paths:
            value.pop("unresolved_paths")
        return value


def canonical_office_argv(command: list[str], config: OfficeRelayConfig) -> list[str] | None:
    """Return the canonical command only for an exact canonical sequence."""
    if config.unresolved_paths:
        return None
    if command in (config.argv(), config.baseline_argv()):
        return config.argv()
    return None


def _project_root() -> Path:
    """The checkout root is derived from this trusted source file, never argv/env."""
    return Path(__file__).resolve().parents[3]


def office_relay_record_path(root: str | Path | None = None) -> Path:
    return Path(root if root is not None else _project_root()) / ".cache/service-manager/office-relay-paths.json"


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _settings_identity(cfg: OfficeRelayConfig) -> str:
    templates = cfg.path_templates
    value = {"endpoint": cfg.endpoint, "ssh_port": cfg.ssh_port,
             "host_key_alias": cfg.host_key_alias, "connect_timeout_s": cfg.connect_timeout_s,
             "bridge_port": cfg.bridge_port, "wait_host": cfg.wait_host,
             "path_templates": {"identity_file": templates[0], "known_hosts_file": templates[1]}}
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _record_payload(cfg: OfficeRelayConfig, created_at_utc: str) -> dict[str, object]:
    return {"format_version": 1, "created_at_utc": created_at_utc,
            "settings_identity": _settings_identity(cfg),
            "identity_file": cfg.identity_file, "known_hosts_file": cfg.known_hosts_file}


def _record_checksum(payload: dict[str, object]) -> str:
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def write_office_relay_record(path: str | Path, cfg: OfficeRelayConfig) -> None:
    """Persist paths derived from validated settings for later missing-env recovery."""
    if cfg.unresolved_paths:
        raise ValueError("Office relay 路徑仍有未展開變數，不能建立路徑紀錄")
    if not all(_safe_absolute_path(p) for p in (cfg.identity_file, cfg.known_hosts_file)):
        raise ValueError("Office relay 路徑紀錄含不安全路徑")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    payload = _record_payload(cfg, stamp)
    record = {**payload, "paths_checksum": _record_checksum(payload)}
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(record, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _read_office_relay_record(path: Path, cfg: OfficeRelayConfig) -> tuple[str, str]:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("unsafe record file")
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                fd = -1
                record = json.load(stream)
        finally:
            if fd >= 0:
                os.close(fd)
        payload = {k: record[k] for k in ("format_version", "created_at_utc", "settings_identity", "identity_file", "known_hosts_file")}
    except FileNotFoundError as exc:
        raise ValueError("Office relay 路徑變數未設定且沒有可信路徑紀錄，請使用系統管理工具重新安裝") from exc
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("Office relay 路徑紀錄格式無效，請使用系統管理工具重新安裝") from exc
    try:
        if not isinstance(payload["created_at_utc"], str):
            raise ValueError("invalid timestamp")
        stamp = datetime.fromisoformat(payload["created_at_utc"].replace("Z", "+00:00"))
        valid_stamp = stamp.tzinfo is not None and stamp.utcoffset() == timezone.utc.utcoffset(stamp)
    except (TypeError, ValueError):
        valid_stamp = False
    if (not isinstance(record, dict)
            or set(record) != {"format_version", "created_at_utc", "settings_identity", "identity_file", "known_hosts_file", "paths_checksum"}
            or type(payload["format_version"]) is not int or payload["format_version"] != 1 or not valid_stamp
            or payload["settings_identity"] != _settings_identity(cfg)
            or record.get("paths_checksum") != _record_checksum(payload)):
        raise ValueError("Office relay 路徑紀錄與目前設定不一致或 checksum 無效，請使用系統管理工具重新安裝")
    identity, known = payload["identity_file"], payload["known_hosts_file"]
    if not all(_safe_absolute_path(p) for p in (identity, known)):
        raise ValueError("Office relay 路徑紀錄包含不安全路徑，請使用系統管理工具重新安裝")
    return identity, known


def resolve_office_relay_config(cfg: OfficeRelayConfig, record_path: str | Path | None = None) -> OfficeRelayConfig:
    """Resolve missing template variables from the fixed trusted settings record."""
    if not cfg.unresolved_paths:
        return cfg
    path = Path(record_path) if record_path is not None else office_relay_record_path()
    identity, known = _read_office_relay_record(path, cfg)
    paths = {"identity_file": identity, "known_hosts_file": known}
    for field, actual in (("identity_file", cfg.identity_file), ("known_hosts_file", cfg.known_hosts_file)):
        if field not in cfg.unresolved_paths and actual != paths[field]:
            raise ValueError(f"Office relay {field} 與可信路徑紀錄不一致，請使用系統管理工具重新安裝")
    resolved = replace(cfg, identity_file=identity, known_hosts_file=known, unresolved_paths=())
    return resolved


def load_hosts_for_office_relay(settings: dict, *, allow_typed_fallback: bool = False):
    """Load typed worker settings, optionally tolerating unresolved ~${VAR} paths."""
    from fx.shadow.hosts import load_hosts

    try:
        return load_hosts(settings)
    except RuntimeError:
        if not allow_typed_fallback:
            raise
        raw_workers = (((settings or {}).get("shadow") or {}).get("workers") or {})
        raw_office = raw_workers.get("windows-office") if isinstance(raw_workers, dict) else None
        if not isinstance(raw_office, dict):
            raise
        replacements = {
            key for key in ("identity_file", "known_hosts_file")
            if isinstance(raw_office.get(key), str)
            and raw_office[key].startswith("~")
            and _has_missing_env_reference(raw_office[key].partition("/")[0])
        }
        if not replacements:
            raise
        retry = deepcopy(settings)
        retry_office = retry["shadow"]["workers"]["windows-office"]
        for key in replacements:
            retry_office[key] = "/"
        return load_hosts(retry)


def office_relay_config(settings: dict | None = None, *, allow_typed_fallback: bool = False) -> OfficeRelayConfig:
    """Load validated application settings and construct immutable relay config."""
    runtime_query = settings is None
    if settings is None:
        from fx.data import config
        settings = config.settings()
    bridge = settings.get("bridge") or {}
    bridge_port = bridge.get("port", 8790)
    if isinstance(bridge_port, bool) or not isinstance(bridge_port, int) or not 1 <= bridge_port <= 65535:
        raise ValueError("bridge.port 須為 1–65535 的整數")
    # expanduser() treats an unresolved leading ~${VAR} as a username and
    # raises RuntimeError. Runtime callers and the manager can opt into a
    # harmless placeholder for validation; explicit shared settings stay strict.
    hosts = load_hosts_for_office_relay(
        settings, allow_typed_fallback=(runtime_query or allow_typed_fallback))
    host = hosts.get("windows-office")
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
    unresolved_paths = tuple(
        key for key in ("identity_file", "known_hosts_file")
        if isinstance(raw_host.get(key), str)
        and _has_missing_env_reference(raw_host[key])
    )
    path_templates = (
        str(raw_host.get("identity_file", "")),
        str(raw_host.get("known_hosts_file", "")),
    )
    return OfficeRelayConfig(
        endpoint=host.destination,
        ssh_port=host.port,
        identity_file=identity,
        known_hosts_file=known_hosts,
        connect_timeout_s=host.connect_timeout_s,
        bridge_port=bridge_port,
        wait_host=wait_host,
        host_key_alias=host.host_key_alias,
        unresolved_paths=unresolved_paths,
        path_templates=path_templates,
    )
