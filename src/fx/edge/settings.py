"""edge 段設定：config/settings.yaml 的 `edge:`，工作站上可再疊一份本機覆寫檔。

覆寫檔（預設 config/edge.local.yaml，或環境變數 FX_EDGE_CONFIG 指定）是一個 YAML 映射，
可含 `edge:`、`bridge:`、`shadow:` 三段，按鍵淺層覆蓋同名段（例如工作站上改埠、改 symbol_map、改令牌檔；
shadow 段給工作站影子進程的 closures／增量選項，工作站上沒有 settings.yaml）。
環境變數 FX_EDGE_ROOT 可覆蓋 edge.root（測試與臨時演練用）。
"""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_OVERRIDE = "config/edge.local.yaml"
OVERRIDE_SECTIONS = ("edge", "bridge", "shadow")
WORKSTATION_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}")     # 與 fx.shadow.hosts、fx.edge.package 相同


class EdgeConfigError(Exception):
    pass


def merged_settings(base: dict | None = None, root: Path | None = None) -> dict:
    """settings.yaml ＋ 本機覆寫檔（只覆蓋 edge / bridge / shadow 三段）。"""
    from ..data import config
    if base is not None:
        st = dict(base)
    else:
        try:
            st = dict(config.settings())
        except FileNotFoundError:           # 工作站上沒有 config/settings.yaml：以空字典為底，全靠覆寫檔
            st = {}
    root = Path(root) if root is not None else config.ROOT
    rel = os.environ.get("FX_EDGE_CONFIG") or (st.get("edge") or {}).get("local_override") or DEFAULT_OVERRIDE
    p = Path(rel)
    p = p if p.is_absolute() else root / p
    if p.is_file():
        try:
            over = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise EdgeConfigError(f"本機覆寫檔 {p} 不是合法 YAML：{e}") from None
        if not isinstance(over, dict):
            raise EdgeConfigError(f"本機覆寫檔 {p} 必須是映射")
        for sec in OVERRIDE_SECTIONS:
            if sec in over:
                if not isinstance(over[sec], dict):
                    raise EdgeConfigError(f"本機覆寫檔 {p} 的 {sec} 段必須是映射")
                st[sec] = {**(st.get(sec) or {}), **over[sec]}
    return st


def _int(v, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise EdgeConfigError(f"edge.{name} 應為 {lo}–{hi} 的整數，收到 {v!r}")
    return v


@dataclass
class EdgeConfig:
    root: Path
    bind: str = "127.0.0.1"
    mt4_port: int = 80
    status_port: int = 8795
    retention_days: int = 30
    status_every_s: float = 2.0
    periodic_every_s: float = 5.0
    token_file: str | None = None
    disk_warn_mib: int = 1024
    controller_warn_s: int = 900
    pull: dict = field(default_factory=dict)
    shadow_enabled: bool = False          # edge.shadow.enabled：E2 影子進程＋發佈器（預設關）
    shadow_poll_seconds: float = 5.0      # edge.shadow.poll_seconds：影子進程每輪間隔
    shadow_publish_every_s: float = 3.0   # edge.shadow.publish_every_s：發佈器間隔（執行器主循環內）
    packages_enabled: bool = False        # edge.packages.enabled：E3 包管理器（預設關）
    packages_every_s: float = 5.0         # edge.packages.every_s：包管理器間隔（執行器主循環內）
    workstation: str | None = None        # edge.workstation：本機工作站 id（策略包的 workstation 必須等於它）
    gateway_enabled: bool = False         # edge.gateway.enabled：E4 本機下單網關（預設關；關 ⟹ v2 照舊回 503）
    gateway_send_enabled: bool = False    # edge.gateway.send_enabled：工作站總開關（預設 false = 只算不送）
    gateway_every_s: float = 1.0          # edge.gateway.every_s：網關週期工作間隔（執行器主循環內）
    gateway_summary_every_s: float = 60.0  # edge.gateway.summary_every_s：當下帳戶摘要至少多久回傳一次

    @property
    def live_dir(self) -> Path:
        return self.root / "live"

    @property
    def bridge_state(self) -> Path:
        return self.root / "state" / "bridge_status.json"

    @property
    def status_file(self) -> Path:
        return self.root / "state" / "edge_status.json"

    @property
    def outbox_dir(self) -> Path:
        return self.root / "outbox"

    @property
    def hold_file(self) -> Path:
        return self.root / "run" / "hold"

    @property
    def stop_file(self) -> Path:
        return self.root / "run" / "stop-request"

    @property
    def lock_file(self) -> Path:
        return self.root / "run" / "edge.lock"

    @property
    def shadow_dir(self) -> Path:
        return self.root / "shadow"

    @property
    def master_dir(self) -> Path:
        return self.root / "master"

    @property
    def shadow_status_file(self) -> Path:
        return self.root / "state" / "shadow_status.json"

    @property
    def shadow_lock_file(self) -> Path:
        return self.root / "run" / "shadow.lock"

    @property
    def shadow_stop_file(self) -> Path:
        return self.root / "run" / "shadow-stop"

    @property
    def packages_dir(self) -> Path:
        return self.root / "packages"

    @property
    def packages_inbox(self) -> Path:
        return self.packages_dir / "inbox"

    @property
    def packages_processed(self) -> Path:
        return self.packages_dir / "processed"

    @property
    def packages_store(self) -> Path:
        return self.packages_dir / "store"

    @property
    def packages_state_file(self) -> Path:
        return self.packages_dir / "state.json"

    @property
    def package_pubkey_file(self) -> Path:
        return self.root / "secret" / "package_ed25519.pub"

    @property
    def gateway_dir(self) -> Path:
        return self.root / "gateway"

    @property
    def live_targets_dir(self) -> Path:
        return self.root / "live_targets"

    @classmethod
    def from_settings(cls, st: dict, project_root: Path) -> "EdgeConfig":
        e = dict(st.get("edge") or {})
        r = Path(os.environ.get("FX_EDGE_ROOT") or e.get("root") or ".edge")
        r = r if r.is_absolute() else Path(project_root) / r
        bind = str(e.get("bind", "127.0.0.1"))
        try:
            if not ipaddress.ip_address(bind).is_loopback:
                raise EdgeConfigError(f"edge.bind 只許回環地址（127.0.0.1 / ::1），收到 {bind!r}")
        except ValueError:
            raise EdgeConfigError(f"edge.bind 必須是 IP 地址，收到 {bind!r}") from None
        cfg = cls(root=r, bind=bind,
                  mt4_port=_int(e.get("mt4_port", 80), "mt4_port", 0, 65535),
                  status_port=_int(e.get("status_port", 8795), "status_port", 0, 65535),
                  retention_days=_int(e.get("retention_days", 30), "retention_days", 1, 3650),
                  token_file=e.get("token_file"),
                  disk_warn_mib=_int(e.get("disk_warn_mib", 1024), "disk_warn_mib", 0, 10**7),
                  controller_warn_s=_int(e.get("controller_warn_s", 900), "controller_warn_s", 10, 10**7),
                  pull=dict(e.get("pull") or {}))
        for k in ("status_every_s", "periodic_every_s"):
            if e.get(k) is not None:
                v = float(e[k])
                if not 0.05 <= v <= 300:
                    raise EdgeConfigError(f"edge.{k} 應在 0.05–300 秒")
                setattr(cfg, k, v)
        sh = e.get("shadow")
        if sh is not None:
            if not isinstance(sh, dict):
                raise EdgeConfigError("edge.shadow 必須是映射")
            enabled = sh.get("enabled", False)
            if not isinstance(enabled, bool):
                raise EdgeConfigError(f"edge.shadow.enabled 應為布林，收到 {enabled!r}")
            cfg.shadow_enabled = enabled
            for k, attr in (("poll_seconds", "shadow_poll_seconds"), ("publish_every_s", "shadow_publish_every_s")):
                if sh.get(k) is not None:
                    v = sh[k]
                    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.05 <= float(v) <= 300:
                        raise EdgeConfigError(f"edge.shadow.{k} 應在 0.05–300 秒，收到 {v!r}")
                    setattr(cfg, attr, float(v))
        pkgs = e.get("packages")
        if pkgs is not None:
            if not isinstance(pkgs, dict):
                raise EdgeConfigError("edge.packages 必須是映射")
            enabled = pkgs.get("enabled", False)
            if not isinstance(enabled, bool):
                raise EdgeConfigError(f"edge.packages.enabled 應為布林，收到 {enabled!r}")
            cfg.packages_enabled = enabled
            if pkgs.get("every_s") is not None:
                v = pkgs["every_s"]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.05 <= float(v) <= 300:
                    raise EdgeConfigError(f"edge.packages.every_s 應在 0.05–300 秒，收到 {v!r}")
                cfg.packages_every_s = float(v)
        gw = e.get("gateway")
        if gw is not None:
            if not isinstance(gw, dict):
                raise EdgeConfigError("edge.gateway 必須是映射")
            unknown = set(gw) - {"enabled", "send_enabled", "every_s", "summary_every_s"}
            if unknown:
                raise EdgeConfigError(f"edge.gateway 有不認識的鍵 {sorted(unknown)}")
            for k, attr in (("enabled", "gateway_enabled"), ("send_enabled", "gateway_send_enabled")):
                v = gw.get(k, False)
                if not isinstance(v, bool):
                    raise EdgeConfigError(f"edge.gateway.{k} 應為布林，收到 {v!r}")
                setattr(cfg, attr, v)
            for k, attr, lo, hi in (("every_s", "gateway_every_s", 0.05, 30),
                                    ("summary_every_s", "gateway_summary_every_s", 5, 3600)):
                if gw.get(k) is not None:
                    v = gw[k]
                    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= float(v) <= hi:
                        raise EdgeConfigError(f"edge.gateway.{k} 應在 {lo}–{hi} 秒，收到 {v!r}")
                    setattr(cfg, attr, float(v))
            if cfg.gateway_enabled and not cfg.packages_enabled:
                raise EdgeConfigError("edge.gateway.enabled 需要 edge.packages.enabled（策略與路由參數來自策略包）")
        ws = e.get("workstation")
        if ws is not None:
            if not isinstance(ws, str) or not WORKSTATION_RE.fullmatch(ws):
                raise EdgeConfigError(f"edge.workstation 不合法：{ws!r}")
            cfg.workstation = ws
        if cfg.mt4_port and cfg.mt4_port == cfg.status_port:
            raise EdgeConfigError("edge.mt4_port 與 edge.status_port 不能相同")
        return cfg


def load(project_root: Path | None = None) -> tuple[EdgeConfig, dict]:
    """回傳 (EdgeConfig, 合併後的 settings)。"""
    from ..data import config
    root = Path(project_root) if project_root is not None else config.ROOT
    st = merged_settings(root=root)
    return EdgeConfig.from_settings(st, root), st
