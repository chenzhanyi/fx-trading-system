"""`fx package keygen|draft|approve|push|rollback|status|arm-real|disarm-real`：E3 策略包的總台（Mac）端（設計 §12.3、§12.5）。

流程：
- ``keygen``：產生 Ed25519 金鑰。私鑰（32 位元組種子的 hex 一行）只在 Mac 的 ``.cache/secrets/``（目錄 0700、
  檔 0600），絕不印出；公鑰（hex 一行）另存同名 ``.pub``，由 ``scripts/deploy_edge.py push`` 推到工作站
  ``.edge/secret/package_ed25519.pub``。
- ``draft --workstation W``：條目＝該工作站已掛載且啟用的策略（``data/live_mounts``）＋ ``--pipeline`` 直接指定的
  工作站影子管道（演練用）。每條：
  * 影子管道必須在 ``data/shadow/_edge.json`` 登記為 W 的 edge 階段；條目的代號、版本、指紋、品種、周期取自
    Mac 本機這條管道的帳本 config（edge 階段由併帳器寫，與工作站逐行相同）；
  * 路由參數：上一版已有這條管道 ⟹ 沿用它的 magic（保留與復活都不得換號）；路由登記表有同 strategy_id ⟹ 用它的
    magic／sizing／base_lots／max_lots／priority／max_drawdown_pct；否則按預設、magic 從保留區間自動配號（避開
    路由登記表、探測用、所有已簽策略包用過的 magic）；mode 預設 paper（``--mode exec`` 送單）；
  * 資格五條（已凍結／首輪合格／第二輪保留段驗證通過／影子達上線資格／品種）用掛載頁同一套 ``web.live_mounts.judge``，
    另要求管道跑的版本就是目前凍結的版本；
  * 上一版有、這一版沒有的條目自動列進 retiring；上一版已在退役、工作站還沒回報退役完畢的照列。
- ``approve <草稿>``：資格全過 ⟹ kind=review；有不過的必須 ``--special 理由``。版本號＝已簽／工作站見過的最大版本
  +1，prev_version＝目前應生效的版本（本機推送紀錄扣掉工作站拒收的）。簽名後存 ``pkg-<v>.json/.sig``、記
  ``approvals.jsonl``，預設接著推送（``--no-push`` 只簽不推）。
- ``push <v>``：上傳到工作站 ``.edge/packages/inbox/``：``pkg-<v>.json`` → ``pkg-<v>.sig``（各自核對 sha256），
  最後放空檔 ``pkg-<v>.ready``。
- ``rollback --workstation W``：取工作站回報的生效版本 N 與它的上一版 M，簽發控制單 ``{"action":"rollback",
  "from":N,"to":M}``，同法推送（``ctl-<UTC戳>-<N>-<M>.json/.sig/.ready``）。
- ``status``：已推送版本、工作站回報的生效版本與各條狀態、最近事件、目標單核對結果。
- ``arm-real --host W --login N``／``disarm-real``（E4 真倉閘門）：簽發 ``{"action":"arm_real"|"disarm_real",
  "login":N}`` 控制單，同法推送（``ctl-<UTC戳>-arm-<N>``／``-disarm-<N>``）。工作站只在 MT4 登入的真倉帳號
  等於 N、且最近一份是開啟時才對真倉送單；撤銷後照算照記、不送。**開啟前必須問用戶**（指令列要 ``--yes``）。
- ``draft --mode exec``（E4）：條目 mode 為 exec（送到工作站當下登入的帳戶；模擬帳戶直接送，真倉要另行開啟）；
  預設 paper（只走紙上帳）。

包、控制單、核准與推送紀錄都在 ``data/packages/<工作站>/``（FX_PACKAGES_DIR 可改根目錄）。這裡不碰下單網關、
不改 config/live_routing.yaml（只讀）。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..edge import ed25519
from ..edge import package as pk

KEY_ENV = "FX_PACKAGE_KEY"
DIR_ENV = "FX_PACKAGES_DIR"
KEY_REL = ".cache/secrets/package_ed25519.key"
PUB_REMOTE = ".edge/secret/package_ed25519.pub"
INBOX_REMOTE = ".edge/packages/inbox"
MAGIC_RANGE = (20263001, 20263999)            # 策略包自動配號的保留區間（路由登記表的演練 2026100x、fx-next 2026200x、探測 2026990x 之外）
DEFAULT_PRIORITY = 100
DRAFT_RE = re.compile(r"d\d{8}T\d{6}Z-[0-9a-f]{6}")
PKG_RE = re.compile(r"pkg-([1-9][0-9]{0,8})\.json")
STATUS_LABELS = {"active": "生效中", "pending": "待生效", "retiring": "退役中", "retired": "已退役"}


class PackageCmdError(ValueError):
    """操作被拒（中文原因）；status 是控制台要回的 HTTP 碼。"""

    def __init__(self, reasons, status: int = 409):
        self.reasons = [reasons] if isinstance(reasons, str) else [str(r) for r in reasons]
        self.status = status
        super().__init__("；".join(self.reasons))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ── 金鑰 ─────────────────────────────────────────────────
def packages_dir(data_dir: Path | None = None) -> Path:
    """總台策略包目錄：FX_PACKAGES_DIR > <data_dir>/packages；設定缺 data_dir（測試換了假設定）⟹ 退回 <專案根>/data。"""
    env = os.environ.get(DIR_ENV)
    if env:
        return Path(env)
    if data_dir is None:
        from ..data import config
        try:
            data_dir = config.data_dir()
        except (KeyError, TypeError, ValueError):
            data_dir = config.ROOT / "data"
    return Path(data_dir) / "packages"


def key_path(root: Path | None = None) -> Path:
    env = os.environ.get(KEY_ENV)
    if env:
        return Path(env)
    from ..data import config
    return Path(root or config.ROOT) / KEY_REL


def pub_path(key_file: Path) -> Path:
    return Path(key_file).with_suffix(".pub")


def _write_exclusive(path: Path, data: bytes, mode: int = 0o644, *, replace: bool = False):
    """先寫暫存檔（O_EXCL、指定權限）、fsync，再換上；replace=False 時目標已存在就拒絕。"""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        if replace:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)                 # 目標已存在 ⟹ FileExistsError，不覆蓋
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def keygen(key_file: Path, *, force: bool = False) -> str:
    """產生金鑰；回公鑰 hex（私鑰不回、不印）。已存在且沒 force ⟹ 拒絕。"""
    key_file = Path(key_file)
    if key_file.exists() and not force:
        raise PackageCmdError(f"金鑰已存在（{key_file}）；要換新金鑰請加 --force，並重新推公鑰到工作站", 409)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(key_file.parent, 0o700)
    secret, public = ed25519.generate_keypair()
    _write_exclusive(key_file, secret.hex().encode("ascii") + b"\n", 0o600, replace=True)
    _write_exclusive(pub_path(key_file), public.hex().encode("ascii") + b"\n", 0o644, replace=True)
    return public.hex()


def load_secret(key_file: Path) -> bytes:
    key_file = Path(key_file)
    try:
        text = key_file.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        raise PackageCmdError("還沒有簽名金鑰：先執行 fx package keygen，並用 deploy_edge push 把公鑰推到工作站",
                              409) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise PackageCmdError(f"簽名金鑰讀不出來：{type(exc).__name__}", 500) from None
    if os.name == "posix" and key_file.stat().st_mode & 0o077:
        raise PackageCmdError("簽名金鑰的權限太寬（應為 0600）；請修正後再簽", 409)
    try:
        secret = bytes.fromhex(text)
    except ValueError:
        secret = b""
    if len(secret) != ed25519.SECRET_LEN:
        raise PackageCmdError("簽名金鑰格式不對（應為 32 位元組的 hex 一行）", 500)
    return secret


def public_hex(key_file: Path) -> str | None:
    """本機私鑰對應的公鑰 hex；還沒有金鑰 ⟹ None。"""
    if not Path(key_file).exists():
        return None
    return ed25519.public_key(load_secret(key_file)).hex()


# ── 檔案小工具 ───────────────────────────────────────────
def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, obj: dict):
    from ..edge.outbox import atomic_write_json
    atomic_write_json(Path(path), obj)


def _append_jsonl(path: Path, obj: dict):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _read_jsonl(path: Path) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return []
    out = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


@contextmanager
def _locked(directory: Path):
    import fcntl
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


# ── 環境 ─────────────────────────────────────────────────
@dataclass
class Context:
    packages_dir: Path
    shadow_root: Path
    edge_dir: Path
    mounts_dir: Path
    routing_path: Path
    key_file: Path
    risk: dict
    source_workstations: dict
    judge_fn: Callable[[str], dict]           # 策略代號 → web.live_mounts.judge 的結果
    tradable_fn: Callable[[], set]
    deps_fn: Callable[[], str]
    remote_factory: Callable[[str], object] | None = None
    clock: Callable[[], str] = field(default=_now_iso)


def default_judge(settings: dict):
    """CLI 用：與掛載頁同一套資格判斷（讀策略庫一行 + Mac 影子管道 + 可交易品種）。"""
    from ..data import config
    from ..web.api import App
    from ..web.console import Console
    from ..web.live_mounts import judge, shadow_pipelines, tradable_symbols
    cache = {}

    def fn(code: str) -> dict:
        if "console" not in cache:
            app = App(runs_dir=config.path("runs_dir"), data_dir=config.data_dir(), segments=settings["segments"],
                      symbols=config.symbols(), registry={})
            cache["console"] = Console(app, gen=None, settings=settings)
            cache["pipelines"] = shadow_pipelines()
            cache["tradable"] = tradable_symbols(config.ROOT)
        con = cache["console"]
        return judge(con._read_strategy(con.strategy_dir(code), {}, lint_mode="skip"), cache["pipelines"],
                     cache["tradable"])
    return fn


def context_from_settings(settings: dict | None = None, *, data_dir: Path | None = None, judge_fn=None,
                          tradable_fn=None, remote_factory=None, mounts_dir: Path | None = None) -> Context:
    from ..data import config
    from ..shadow.edge_apply import edge_data_dir
    from ..shadow.runner import journal_root
    from .routing import DEFAULT_ROUTING, _abs
    settings = config.settings() if settings is None else settings
    data_dir = Path(data_dir or config.data_dir())
    lg = settings.get("live_gateway") or {}
    if judge_fn is None:
        judge_fn = default_judge(settings)
    if tradable_fn is None:
        from ..web.live_mounts import tradable_symbols
        tradable_fn = lambda: tradable_symbols(config.ROOT)                       # noqa: E731
    if remote_factory is None:
        from ..shadow.edge_cmd import ssh_remote
        remote_factory = lambda host: ssh_remote(settings, host)                # noqa: E731

    def deps():
        from ..stratgen.freeze import deps_sha256
        return deps_sha256()["combined"]
    sw = (settings.get("bridge") or {}).get("source_workstations") or {}
    return Context(
        packages_dir=packages_dir(data_dir),
        shadow_root=journal_root(settings), edge_dir=edge_data_dir(settings),
        mounts_dir=Path(mounts_dir or os.environ.get("FX_LIVE_MOUNTS_DIR") or data_dir / "live_mounts"),
        routing_path=_abs(lg.get("routing") or DEFAULT_ROUTING, config.ROOT), key_file=key_path(),
        risk=dict(lg.get("risk") or {}), source_workstations=dict(sw) if isinstance(sw, dict) else {},
        judge_fn=judge_fn, tradable_fn=tradable_fn, deps_fn=deps, remote_factory=remote_factory)


def workstations(ctx: Context) -> list[str]:
    """有策略包、有 edge 登記或有回傳狀態的工作站（排序）。"""
    from ..shadow.edge_apply import RegistryError, read_registry
    out = set()
    if ctx.packages_dir.is_dir():
        out.update(p.name for p in ctx.packages_dir.iterdir() if p.is_dir() and pk.WORKSTATION_RE.fullmatch(p.name))
    try:
        out.update(e["host"] for e in read_registry(ctx.shadow_root).values())
    except RegistryError:
        pass
    if ctx.edge_dir.is_dir():
        out.update(p.parent.parent.name for p in ctx.edge_dir.glob("*/packages/state.json"))
    return sorted(out)


# ── 每工作站 ─────────────────────────────────────────────
class Desk:
    def __init__(self, ctx: Context, workstation: str):
        if not isinstance(workstation, str) or not pk.WORKSTATION_RE.fullmatch(workstation):
            raise PackageCmdError("工作站代號不對", 400)
        self.ctx, self.ws = ctx, workstation
        self.dir = Path(ctx.packages_dir) / workstation
        self.mirror_dir = Path(ctx.edge_dir) / workstation / "packages"

    # 讀
    def signed_versions(self) -> list[int]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in self.dir.iterdir():
            m = PKG_RE.fullmatch(p.name)
            if m and (self.dir / f"pkg-{m.group(1)}.sig").is_file():
                out.append(int(m.group(1)))
        return sorted(out)

    def package_bytes(self, version: int) -> tuple[bytes, bytes]:
        try:
            return ((self.dir / f"pkg-{version}.json").read_bytes(), (self.dir / f"pkg-{version}.sig").read_bytes())
        except FileNotFoundError:
            raise PackageCmdError(f"本機沒有已簽的 v{version}", 404) from None

    def manifest(self, version: int) -> dict:
        data, _ = self.package_bytes(version)
        return json.loads(data.decode("utf-8"))

    def reported(self) -> dict:
        """工作站經回傳鏡像回報的狀態（package_mirror 寫的 state.json）；還沒有 ⟹ {}。"""
        return _read_json(self.mirror_dir / "state.json")

    def pushes(self) -> list[dict]:
        return _read_jsonl(self.dir / "pushes.jsonl")

    def approvals(self) -> list[dict]:
        return _read_jsonl(self.dir / "approvals.jsonl")

    def expected_active(self) -> int:
        """總台認為目前應生效的版本：照推送紀錄依序走（包 ⟹ 該版；退回 ⟹ to），工作站拒收的包不算。
        工作站正在生效／待生效的版本必定已受理過：它名下的拒收只是重送被擋（或重簽前的舊件），仍算數。"""
        st = self.reported()
        rejected = {int(v) for v in (st.get("rejected") or {}) if str(v).isdigit()}
        rejected -= {st.get("active_version"), st.get("staged_version")}
        expected = 0
        for p in self.pushes():
            if p.get("kind") == "package" and isinstance(p.get("version"), int) and p["version"] not in rejected:
                expected = p["version"]
            elif p.get("kind") == "control" and p.get("from") == expected and isinstance(p.get("to"), int):
                expected = p["to"]
        reported = st.get("active_version")
        if not expected and isinstance(reported, int) and reported > 0:
            expected = reported                          # 沒有本機推送紀錄（例如換了 Mac）⟹ 信工作站
        return expected

    def next_version(self) -> int:
        st = self.reported()
        seen = [v for v in (st.get("max_seen_version"), st.get("active_version")) if isinstance(v, int)]
        return max([0, *self.signed_versions(), *seen]) + 1

    def routing(self) -> tuple[dict, set, tuple, float]:
        """(strategy_id → 登記, 已用 magic, 探測 magic, 預設基準手數)。只讀。"""
        import yaml

        from .routing import RoutingError, parse_routing
        try:
            doc = yaml.safe_load(Path(self.ctx.routing_path).read_text(encoding="utf-8"))
            _, strategies, _, _, probe, base = parse_routing(doc)
        except (OSError, yaml.YAMLError, RoutingError) as exc:
            raise PackageCmdError(f"路由登記表讀不懂：{exc}", 500) from None
        by_sid = {s.strategy_id: s for s in strategies.values()}
        return by_sid, {s.magic for s in strategies.values()}, tuple(probe), base

    def edge_pipelines(self) -> dict:
        from ..shadow.edge_apply import RegistryError, read_registry
        try:
            reg = read_registry(self.ctx.shadow_root)
        except RegistryError as exc:
            raise PackageCmdError(f"影子上工作站的登記讀不懂：{exc}", 500) from None
        return {name: e for name, e in reg.items() if e["host"] == self.ws and e["phase"] == "edge"}

    def pipeline_config(self, name: str) -> dict:
        from ..shadow.journal import Journal
        journal = Journal(Path(self.ctx.shadow_root) / name)
        if not journal.path.is_file():
            raise PackageCmdError(f"Mac 上沒有管道 {name} 的帳本", 409)
        return journal.info()[0]

    def all_package_magics(self) -> dict:
        """所有工作站已簽策略包用過的 magic → 管道（含退役條目）。"""
        out = {}
        root = Path(self.ctx.packages_dir)
        if not root.is_dir():
            return out
        for path in sorted(root.glob("*/pkg-*.json")):
            try:
                m = json.loads(path.read_text(encoding="utf-8"))
                items = list(m.get("entries") or []) + list(m.get("retiring") or [])
            except (OSError, ValueError, AttributeError):
                continue
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("magic"), int):
                    out.setdefault(item["magic"], (path.parent.name, item.get("pipeline")))
        return out

    # 草稿
    def _eligibility(self, cfg: dict) -> tuple[dict, list[str]]:
        code, version = cfg.get("strategy"), cfg.get("version")
        try:
            j = self.ctx.judge_fn(code)
        except Exception as exc:                          # noqa: BLE001 — 策略讀不出來：每一條都算不過
            reason = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            return {k: False for k in pk.ELIGIBILITY_KEYS}, [f"策略 {code} 讀不出來：{reason}"]
        checks = {c["key"]: bool(c["ok"]) for c in j.get("checks") or []}
        same = j.get("version") == version
        tradable = self.ctx.tradable_fn()
        elig = {"frozen": checks.get("frozen", False) and same, "passed": checks.get("screen", False),
                "shadow": checks.get("shadow", False) and same, "symbol": cfg.get("symbol") in tradable,
                "holdout": checks.get("holdout", False) and same}
        reasons = [r for r in j.get("reasons") or [] if "真倉交易" not in r]
        if not same:
            reasons.append(f"影子管道跑的是 v{version}，策略目前凍結的是 v{j.get('version')}")
        if not elig["symbol"]:
            reasons.append(f"品種 {cfg.get('symbol')} 不在真倉可交易品種裡")
        return elig, reasons

    def _account(self, account, mounts_used) -> str:
        accounts = {m["account"] for m in mounts_used}
        if account:
            if accounts - {account}:
                raise PackageCmdError(f"掛載的帳戶是 {sorted(accounts)}，與指定的 {account} 不同", 409)
            return account
        if len(accounts) == 1:
            return accounts.pop()
        if len(accounts) > 1:
            raise PackageCmdError(f"這個工作站上掛了不只一個帳戶 {sorted(accounts)}，請指定帳戶", 409)
        cands = sorted(k for k, v in self.ctx.source_workstations.items() if v == self.ws)
        gv = self.gateway_view()
        live_acct = None
        if isinstance(gv, dict) and gv.get("current") is True and isinstance(gv.get("server"), str) and gv["server"].strip():
            from ..bridge.livestore import source_id
            live_acct = source_id(gv["server"])
        if len(cands) > 1:
            raise PackageCmdError("找不到這個工作站對應的真倉帳戶，請指定帳戶", 409)
        if len(cands) == 1:
            if live_acct and cands[0] != live_acct and not cands[0].startswith(live_acct + "-"):
                raise PackageCmdError(
                    f"工作站當下登入的帳戶（{live_acct}）與靜態設定（{cands[0]}）不同，請明確指定帳戶",
                    409,
                )
            return cands[0]
        if live_acct and pk.ACCOUNT_RE.fullmatch(live_acct):
            return live_acct
        raise PackageCmdError("找不到這個工作站對應的真倉帳戶，請指定帳戶", 409)

    def draft(self, pipelines=(), *, account: str | None = None, mode: str = "paper",
              entry_rules: dict | None = None) -> dict:
        from .mounts import MountStore
        if mode not in pk.MODES:
            raise PackageCmdError(f"mode 只能是 {'/'.join(pk.MODES)}", 400)
        problems = []
        edge = self.edge_pipelines()
        configs = {}
        for name in edge:
            try:
                configs[name] = self.pipeline_config(name)
            except PackageCmdError as exc:
                configs[name] = None
                if name in pipelines:
                    problems.extend(exc.reasons)
        if entry_rules is None:
            entry_rules = {}
        if not isinstance(entry_rules, dict) or not all(
                isinstance(name, str) and isinstance(rules, dict) and rules and rules.keys() <= pk.ENTRY_LIMIT_KEYS
                for name, rules in entry_rules.items()):
            raise PackageCmdError("請按管道指定帳戶綁定與入場上限", 400)
        chosen: dict[str, str] = {}                        # 管道 → 來源說明
        for name in pipelines:
            if name not in edge:
                problems.append(f"管道 {name} 不在這個工作站上（要先切到工作站推進）")
            elif configs.get(name) is not None:
                chosen[name] = "指定管道"
        covered = {configs[n]["strategy"] for n in chosen}
        mounts_used = []
        for m in MountStore(self.ctx.mounts_dir).list():
            if m.get("workstation") != self.ws or m.get("state") != "active" or m.get("strategy") in covered:
                continue
            hits = sorted(n for n, c in configs.items() if c is not None and c.get("strategy") == m["strategy"]
                          and c.get("version") == m["version"])
            if len(hits) > 1:
                preferred = [n for n in hits if n in (m.get("shadow_pipelines") or [])]
                hits = preferred if len(preferred) == 1 else hits
            if not hits:
                problems.append(f"已掛載的 {m['strategy']} v{m['version']} 在這個工作站上沒有影子管道")
            elif len(hits) > 1:
                problems.append(f"已掛載的 {m['strategy']} v{m['version']} 對應多條管道 {hits}，請指定管道")
            else:
                chosen[hits[0]] = f"掛載 {m['id']}"
                mounts_used.append(m)
        prev = self.expected_active()
        old = self.manifest(prev) if prev else None
        if not chosen and old is None:
            problems.append("沒有可打包的條目：這個工作站沒有已啟用的掛載，也沒有指定管道")
        if problems:
            raise PackageCmdError(problems)
        acct = self._account(account, mounts_used)

        by_sid, routing_magics, probe, base_lots = self.routing()
        deps = self.ctx.deps_fn()
        old_items = {} if old is None else {i["pipeline"]: i for i in old["entries"] + old["retiring"]}
        used = dict(self.all_package_magics())
        taken = set(routing_magics) | set(probe)
        entries, notes = [], {}
        allocated = set()
        for name in sorted(chosen):
            cfg = configs[name]
            sid = f"{cfg['strategy']}:v{int(cfg['version'])}"
            if cfg.get("deps_sha256") != deps:
                problems.append(f"管道 {name} 的成交引擎指紋與本機目前程式碼不同")
            if cfg.get("id") != name:
                problems.append(f"管道 {name} 的帳本 config id 不符")
            route = by_sid.get(sid)
            prior = old_items.get(name)
            if prior is not None and prior["strategy_id"] == sid:
                magic, origin = prior["magic"], "上一版"
            elif route is not None:
                magic, origin = route.magic, "路由登記表"
            else:
                magic, origin = None, "自動配號"
            if magic is not None:
                owner = used.get(magic)
                if (owner is not None and owner[1] != name) or magic in allocated:
                    problems.append(f"管道 {name} 的 magic {magic} 已被 {owner[1] if owner else '其他條目'} 用過")
            else:
                magic = next((n for n in range(MAGIC_RANGE[0], MAGIC_RANGE[1] + 1)
                              if n not in taken and n not in used and n not in allocated), None)
                if magic is None:
                    problems.append("自動配號的 magic 用完了")
                    continue
            allocated.add(magic)
            # Retiring records only carry identity. Follow the active lineage,
            # never a rejected or merely signed package, when reviving a route.
            source = old
            while prior and "since_version" in prior and prior["strategy_id"] == sid:
                previous = source["prev_version"]
                if not 0 < previous < source["version"]:
                    raise PackageCmdError(f"無法核實管道 {name} 退役前的限制", 409)
                source = self.manifest(previous)
                prior = next((i for i in source["entries"] + source["retiring"] if i["pipeline"] == name), None)
                if not prior or prior["strategy_id"] != sid:
                    raise PackageCmdError(f"管道 {name} 退役前的身分不符", 409)
            limits = {k: prior[k] for k in pk.ENTRY_LIMIT_KEYS
                      if prior and prior["strategy_id"] == sid and k in prior}
            limits.update(entry_rules.get(name, {}))
            elig, reasons = self._eligibility(cfg)
            entries.append({
                "strategy_id": sid, "strategy": cfg["strategy"], "version": int(cfg["version"]), "pipeline": name,
                "code_sha256": cfg.get("code_sha256"), "sheet_sha256": cfg.get("sheet_sha256"),
                "symbol": cfg.get("symbol"), "timeframe": cfg.get("timeframe"), "magic": magic,
                "sizing": route.sizing if route else "risk",
                "base_lots": route.base_lots if route else base_lots,
                "max_lots": route.max_lots if route else None,
                "priority": route.priority if route else DEFAULT_PRIORITY,
                "max_drawdown_pct": route.max_drawdown_pct if route else None,
                "mode": mode, "eligibility": elig, "special": None, **limits})
            notes[name] = {"source": chosen[name], "magic_from": origin, "reasons": reasons}
        if entry_rules.keys() - chosen.keys():
            problems.append("限制指定了不在草稿中的管道")
        retiring = []
        if old is not None:
            reported = (self.reported().get("entries") or {})
            for e in old["entries"]:
                if e["pipeline"] not in chosen:
                    retiring.append({"strategy_id": e["strategy_id"], "pipeline": e["pipeline"], "magic": e["magic"],
                                     "since_version": None})           # 核准時填本版版本號
            for r in old["retiring"]:
                done = (reported.get(r["pipeline"]) or {}).get("status") == "retired"
                if r["pipeline"] not in chosen and not done:
                    retiring.append(dict(r))
        if problems:
            raise PackageCmdError(problems)
        draft = {"schema": "fx.package_draft", "v": 1,
                 "id": f"d{_stamp()}-{secrets.token_hex(3)}", "workstation": self.ws, "account": acct,
                 "created_at": self.ctx.clock(), "prev_version": prev, "engine_deps_sha256": deps,
                 "risk": dict(self.ctx.risk), "reserved_magics": sorted(probe), "entries": entries,
                 "retiring": sorted(retiring, key=lambda r: r["pipeline"]), "notes": notes,
                 "eligible_all": all(all(e["eligibility"].values()) for e in entries), "approved": None}
        self._dry_run(draft, version=self.next_version())
        with _locked(self.dir):
            (self.dir / "drafts").mkdir(parents=True, exist_ok=True)
            _write_exclusive(self.dir / "drafts" / f"{draft['id']}.json",
                             json.dumps(draft, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8"))
        return draft

    def _manifest_from(self, draft: dict, *, version: int, approval: dict, special: str | None) -> dict:
        entries = []
        for e in draft["entries"]:
            e = dict(e)
            if not all(e["eligibility"].values()):
                e["special"] = special
            entries.append(e)
        retiring = [{**r, "since_version": version if r.get("since_version") is None else r["since_version"]}
                    for r in draft["retiring"]]
        return pk.build_manifest(
            workstation=draft["workstation"], account=draft["account"], version=version,
            prev_version=draft["prev_version"], engine_deps_sha256=draft["engine_deps_sha256"],
            approval=approval, risk=draft["risk"], entries=entries, retiring=retiring,
            created_at=self.ctx.clock(), reserved_magics=draft["reserved_magics"])

    def _dry_run(self, draft: dict, *, version: int):
        """草稿當下就照正式規則組一份（不簽、不存），結構問題在草稿時就報出來。"""
        approval = {"kind": "special", "by": "user", "at": self.ctx.clock(), "note": "草稿檢查"}
        try:
            m = self._manifest_from(draft, version=version, approval=approval, special="草稿檢查")
            if draft["prev_version"]:
                pk.plan_transition(self.manifest(draft["prev_version"]), m, strict=True)
        except pk.PackageError as exc:
            raise PackageCmdError(exc.reasons) from None

    def drafts(self, limit: int = 20) -> list[dict]:
        d = self.dir / "drafts"
        if not d.is_dir():
            return []
        out = [_read_json(p) for p in sorted(d.glob("d*.json"), reverse=True)[:limit]]
        return [x for x in out if x.get("id")]

    def load_draft(self, draft_id: str) -> dict:
        if not isinstance(draft_id, str) or not DRAFT_RE.fullmatch(draft_id):
            raise PackageCmdError("草稿編號格式不對", 400)
        draft = _read_json(self.dir / "drafts" / f"{draft_id}.json")
        if not draft:
            raise PackageCmdError("找不到這份草稿", 404)
        if draft.get("workstation") != self.ws:
            raise PackageCmdError("草稿不是這個工作站的", 409)
        return draft

    # 核准
    def approve(self, draft_id: str, *, special: str | None = None, by: str = "user", push: bool = True,
                note: str | None = None) -> dict:
        special = special.strip() if isinstance(special, str) else None
        special = special or None
        if special is not None and len(special) > pk.TEXT_MAX:
            raise PackageCmdError(f"特批理由太長（上限 {pk.TEXT_MAX} 字）", 400)
        secret = load_secret(self.ctx.key_file)
        with _locked(self.dir):
            draft = self.load_draft(draft_id)
            if draft.get("approved"):
                raise PackageCmdError(f"這份草稿已核准為 v{draft['approved'].get('version')}", 409)
            prev = self.expected_active()
            if prev != draft["prev_version"]:
                raise PackageCmdError(f"草稿是照 v{draft['prev_version']} 做的，現在應生效的是 v{prev}；請重新建立草稿")
            for e in draft["entries"]:
                elig, _ = self._eligibility({"strategy": e["strategy"], "version": e["version"],
                                             "symbol": e["symbol"]})
                if elig != e["eligibility"]:
                    raise PackageCmdError(f"{e['strategy_id']} 的資格與草稿時不同；請重新建立草稿")
            failing = [e["strategy_id"] for e in draft["entries"] if not all(e["eligibility"].values())]
            if failing and not special:
                raise PackageCmdError(f"資格不全（{'、'.join(failing)}），必須填特批理由", 409)
            kind = "special" if failing else "review"
            approval = {"kind": kind, "by": by, "at": self.ctx.clock(), "note": special or note or None}
            version = self.next_version()
            try:
                manifest = self._manifest_from(draft, version=version, approval=approval, special=special)
                if draft["prev_version"]:
                    pk.plan_transition(self.manifest(draft["prev_version"]), manifest, strict=True)
                data = pk.encode_manifest(manifest)
                sig = pk.sign_manifest(secret, manifest)
                pk.verify_signed(ed25519.public_key(secret), data, sig, reserved_magics=draft["reserved_magics"])
            except pk.PackageError as exc:
                raise PackageCmdError(exc.reasons) from None
            try:
                _write_exclusive(self.dir / f"pkg-{version}.json", data)
                _write_exclusive(self.dir / f"pkg-{version}.sig", sig)
            except FileExistsError:
                raise PackageCmdError(f"v{version} 已存在（同時有另一次核准？）請重試", 409) from None
            sha = pk.package_sha256(data)
            _append_jsonl(self.dir / "approvals.jsonl", {
                "at": approval["at"], "by": by, "kind": kind, "note": approval["note"], "version": version,
                "package_sha256": sha, "draft": draft_id, "workstation": self.ws})
            draft["approved"] = {"version": version, "at": approval["at"], "package_sha256": sha, "kind": kind}
            _write_exclusive(self.dir / "drafts" / f"{draft_id}.json",
                             json.dumps(draft, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8"),
                             replace=True)
        out = {"workstation": self.ws, "version": version, "prev_version": draft["prev_version"], "kind": kind,
               "package_sha256": sha, "pushed": False}
        if push:
            out["push"] = self.push(version)
            out["pushed"] = True
        return out

    # 推送
    def _remote(self):
        if self.ctx.remote_factory is None:
            raise PackageCmdError("沒有設定工作站連線", 500)
        return self.ctx.remote_factory(self.ws)

    def _upload(self, remote, files: list[tuple[Path, str]], ready: str):
        """依序上傳、各自核對 sha256，全部對上才放就緒標記（.ready 一定最後）。"""
        import hashlib
        remote.mkdir(INBOX_REMOTE)
        for local, rel in files:
            remote.upload(local, rel)
            want = hashlib.sha256(Path(local).read_bytes()).hexdigest()
            got = remote.sha256(rel)
            if got != want:
                raise PackageCmdError(f"上傳後核對不符：{Path(rel).name}（未放就緒標記，工作站不會處理）", 502)
        remote.put_empty(ready)

    def push(self, version: int) -> dict:
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise PackageCmdError("版本號不對", 400)
        data, sig = self.package_bytes(version)
        pub = public_hex(self.ctx.key_file)
        if pub is None:
            raise PackageCmdError("還沒有簽名金鑰，無法自我核驗後推送", 409)
        try:
            m = pk.verify_signed(bytes.fromhex(pub), data, sig)
        except pk.PackageError as exc:
            raise PackageCmdError(["本機的包驗簽不過（被改過或換過金鑰），不推送", *exc.reasons]) from None
        if m["workstation"] != self.ws:
            raise PackageCmdError("包不是這個工作站的", 409)
        name = f"pkg-{version}"
        remote = self._remote()
        self._upload(remote, [(self.dir / f"{name}.json", f"{INBOX_REMOTE}/{name}.json"),
                              (self.dir / f"{name}.sig", f"{INBOX_REMOTE}/{name}.sig")],
                     f"{INBOX_REMOTE}/{name}.ready")
        rec = {"at": self.ctx.clock(), "kind": "package", "version": version, "prev_version": m["prev_version"],
               "package_sha256": pk.package_sha256(data), "workstation": self.ws}
        _append_jsonl(self.dir / "pushes.jsonl", rec)
        return rec

    def rollback(self, *, push: bool = True) -> dict:
        secret = load_secret(self.ctx.key_file)
        st = self.reported()
        cur = st.get("active_version")
        if not isinstance(cur, int) or cur < 1:
            raise PackageCmdError("工作站還沒有回報生效中的版本，無法退回", 409)
        if st.get("staged_version"):
            raise PackageCmdError(f"工作站還有待生效的 v{st['staged_version']}，等它生效或被拒後再退回", 409)
        to = self.manifest(cur)["prev_version"]
        if to < 1:
            raise PackageCmdError(f"v{cur} 是第一版，沒有上一版可退", 409)
        self.package_bytes(to)                                  # 上一版本機也必須在
        with _locked(self.dir):
            try:
                control = pk.build_control(workstation=self.ws, from_version=cur, to_version=to,
                                           issued_at=self.ctx.clock())
                data = pk.encode_control(control)
                sig = pk.sign_control(secret, control)
                pk.verify_control(ed25519.public_key(secret), data, sig)
            except pk.PackageError as exc:
                raise PackageCmdError(exc.reasons) from None
            name = f"ctl-{_stamp()}-{cur}-{to}"
            try:
                _write_exclusive(self.dir / f"{name}.json", data)
                _write_exclusive(self.dir / f"{name}.sig", sig)
            except FileExistsError:
                raise PackageCmdError("同一秒內已簽過一份退回控制單，請稍後再試", 409) from None
        out = {"workstation": self.ws, "name": name, "from": cur, "to": to, "pushed": False}
        if push:
            self._upload(self._remote(), [(self.dir / f"{name}.json", f"{INBOX_REMOTE}/{name}.json"),
                                          (self.dir / f"{name}.sig", f"{INBOX_REMOTE}/{name}.sig")],
                         f"{INBOX_REMOTE}/{name}.ready")
            _append_jsonl(self.dir / "pushes.jsonl", {"at": self.ctx.clock(), "kind": "control", "name": name,
                                                       "from": cur, "to": to, "workstation": self.ws})
            out["pushed"] = True
        return out

    def arm_real(self, login: int, *, arm: bool = True, push: bool = True) -> dict:
        """E4 真倉閘門：簽發開啟（arm）／撤銷（disarm）某個真倉帳號送單的控制單並推送。"""
        if isinstance(login, bool) or not isinstance(login, int) or not 0 < login <= pk.LOGIN_MAX:
            raise PackageCmdError("帳號必須是正整數", 400)
        secret = load_secret(self.ctx.key_file)
        word = "arm" if arm else "disarm"
        with _locked(self.dir):
            try:
                control = pk.build_arm_control(workstation=self.ws, login=login, arm=arm, issued_at=self.ctx.clock())
                data = pk.encode_control(control)
                sig = pk.sign_control(secret, control)
                pk.verify_control(ed25519.public_key(secret), data, sig)
            except pk.PackageError as exc:
                raise PackageCmdError(exc.reasons) from None
            name = f"ctl-{_stamp()}-{word}-{login}"
            try:
                _write_exclusive(self.dir / f"{name}.json", data)
                _write_exclusive(self.dir / f"{name}.sig", sig)
            except FileExistsError:
                raise PackageCmdError("同一秒內已簽過一份同樣的控制單，請稍後再試", 409) from None
        out = {"workstation": self.ws, "name": name, "action": control["action"], "login": login,
               "issued_at": control["issued_at"], "pushed": False}
        if push:
            self._upload(self._remote(), [(self.dir / f"{name}.json", f"{INBOX_REMOTE}/{name}.json"),
                                          (self.dir / f"{name}.sig", f"{INBOX_REMOTE}/{name}.sig")],
                         f"{INBOX_REMOTE}/{name}.ready")
            _append_jsonl(self.dir / "pushes.jsonl", {"at": self.ctx.clock(), "kind": "real_arm", "name": name,
                                                       "action": control["action"], "login": login,
                                                       "workstation": self.ws})
            out["pushed"] = True
        return out

    # E4 驗收演練（§13.3；scripts/p5_edge_acceptance.py）
    def drill_package(self, drill_entries: list[dict], *, note: str, push: bool = True) -> dict:
        """以目前應生效的版本為底，**只換 drill- 演練條目**：非演練條目、風控數值、引擎指紋原樣沿用上一版；
        上一版的演練條目不在 drill_entries 裡 ⟹ 進退役（工作站會自動補空目標清倉）。特批（note）簽名後推送。"""
        note = note.strip() if isinstance(note, str) else ""
        if not note or len(note) > pk.TEXT_MAX:
            raise PackageCmdError("演練包必須寫特批理由", 400)
        bad = [e.get("pipeline") for e in drill_entries if not pk.is_drill(e.get("pipeline"))]
        if bad:
            raise PackageCmdError(f"只許演練條目（{pk.DRILL_PREFIX} 管道）：{bad}", 400)
        secret = load_secret(self.ctx.key_file)
        _, routing_magics, probe, _ = self.routing()
        with _locked(self.dir):
            prev = self.expected_active()
            if prev < 1:
                raise PackageCmdError("這個工作站還沒有生效中的策略包，演練包要以它為底", 409)
            old = self.manifest(prev)
            version = self.next_version()
            new_pipes = {e["pipeline"] for e in drill_entries}
            used = self.all_package_magics()
            problems = []
            for e in drill_entries:
                owner = used.get(e["magic"])
                if (owner is not None and owner[1] != e["pipeline"]) or e["magic"] in routing_magics:
                    problems.append(f"演練管道 {e['pipeline']} 的 magic {e['magic']} 已被別的條目或路由登記表用過")
            reported = self.reported().get("entries") or {}
            retiring = []
            for e in old["entries"]:
                if pk.is_drill(e["pipeline"]) and e["pipeline"] not in new_pipes:
                    retiring.append({"strategy_id": e["strategy_id"], "pipeline": e["pipeline"], "magic": e["magic"],
                                     "since_version": version})
            for r in old["retiring"]:
                done = (reported.get(r["pipeline"]) or {}).get("status") == "retired"
                if r["pipeline"] not in new_pipes and not done:
                    retiring.append(dict(r))
            entries = [e for e in old["entries"] if not pk.is_drill(e["pipeline"])] + [dict(e) for e in drill_entries]
            approval = {"kind": "special", "by": "user", "at": self.ctx.clock(), "note": note}
            if problems:
                raise PackageCmdError(problems)
            try:
                manifest = pk.build_manifest(
                    workstation=self.ws, account=old["account"], version=version, prev_version=prev,
                    engine_deps_sha256=old["engine_deps_sha256"], approval=approval, risk=old["risk"],
                    entries=sorted(entries, key=lambda e: e["pipeline"]),
                    retiring=sorted(retiring, key=lambda r: r["pipeline"]), created_at=self.ctx.clock(),
                    reserved_magics=probe)
                pk.plan_transition(old, manifest, strict=True)
                data = pk.encode_manifest(manifest)
                sig = pk.sign_manifest(secret, manifest)
                pk.verify_signed(ed25519.public_key(secret), data, sig, reserved_magics=probe)
            except pk.PackageError as exc:
                raise PackageCmdError(exc.reasons) from None
            try:
                _write_exclusive(self.dir / f"pkg-{version}.json", data)
                _write_exclusive(self.dir / f"pkg-{version}.sig", sig)
            except FileExistsError:
                raise PackageCmdError(f"v{version} 已存在（同時有另一次核准？）請重試", 409) from None
            sha = pk.package_sha256(data)
            _append_jsonl(self.dir / "approvals.jsonl", {
                "at": approval["at"], "by": "user", "kind": "special", "note": note, "version": version,
                "package_sha256": sha, "draft": None, "drill": sorted(new_pipes), "workstation": self.ws})
        out = {"workstation": self.ws, "version": version, "prev_version": prev, "package_sha256": sha,
               "drill": sorted(new_pipes), "retiring": [r["pipeline"] for r in manifest["retiring"]], "pushed": False}
        if push:
            out["push"] = self.push(version)
            out["pushed"] = True
        return out

    def drill_book(self, pipeline: str, positions: list, pending: list, *, valid_s: int = 3600,
                   push: bool = True) -> dict:
        """簽發一份演練目標控制單（只給 drill- 演練條目）並推送；工作站照包內條目組成目標單。"""
        secret = load_secret(self.ctx.key_file)
        with _locked(self.dir):
            try:
                control = pk.build_drill_control(workstation=self.ws, pipeline=pipeline, positions=positions,
                                                 pending=pending, valid_s=valid_s, issued_at=self.ctx.clock())
                data = pk.encode_control(control)
                sig = pk.sign_control(secret, control)
                pk.verify_control(ed25519.public_key(secret), data, sig)
            except pk.PackageError as exc:
                raise PackageCmdError(exc.reasons) from None
            name = f"ctl-{_stamp()}-{secrets.token_hex(2)}-{pipeline}"
            try:
                _write_exclusive(self.dir / f"{name}.json", data)
                _write_exclusive(self.dir / f"{name}.sig", sig)
            except FileExistsError:
                raise PackageCmdError("控制單檔名撞了，請重試", 409) from None
        out = {"workstation": self.ws, "name": name, "pipeline": pipeline, "issued_at": control["issued_at"],
               "positions": len(positions), "pending": len(pending), "pushed": False}
        if push:
            self._upload(self._remote(), [(self.dir / f"{name}.json", f"{INBOX_REMOTE}/{name}.json"),
                                          (self.dir / f"{name}.sig", f"{INBOX_REMOTE}/{name}.sig")],
                         f"{INBOX_REMOTE}/{name}.ready")
            _append_jsonl(self.dir / "pushes.jsonl", {"at": self.ctx.clock(), "kind": "drill_book", "name": name,
                                                       "pipeline": pipeline, "workstation": self.ws})
            out["pushed"] = True
        return out

    # 狀態
    def status(self, *, events: int = 20) -> dict:
        st = self.reported()
        checks = _read_json(self.mirror_dir / "checks.json")
        pushes = self.pushes()
        pushed = [p["version"] for p in pushes if p.get("kind") == "package"]
        entries = []
        for name, e in sorted((st.get("entries") or {}).items()):
            entries.append({"pipeline": name, **{k: e.get(k) for k in ("strategy_id", "magic", "version", "at")},
                            "status": e.get("status"),
                            "status_label": STATUS_LABELS.get(e.get("status"), e.get("status") or "未知")})
        recent = _read_jsonl(self.mirror_dir / "events.jsonl")[-events:][::-1]
        return {"workstation": self.ws, "pushed_version": max(pushed) if pushed else None,
                "expected_version": self.expected_active(), "signed_versions": self.signed_versions(),
                "reported": {k: st.get(k) for k in ("active_version", "staged_version", "max_seen_version",
                                                    "updated_at")},
                "rejected": st.get("rejected") or {}, "alerts": st.get("alerts") or [],
                "entries": entries, "events": recent,
                "checks": {"pipelines": checks.get("pipelines") or {}, "mismatches": (checks.get("mismatches") or [])[-20:],
                           "pending": len(checks.get("pending") or [])},
                "last_push": pushes[-1] if pushes else None,
                "real_arm": st.get("real_arm") or {}, "gateway": self.gateway_view()}

    def gateway_view(self) -> dict | None:
        """E4：工作站下單網關回傳的當下帳戶摘要（edge pull 寫的 gateway/latest.json）；還沒有 ⟹ None。"""
        d = _read_json(Path(self.ctx.edge_dir) / self.ws / "gateway" / "latest.json")
        return d or None


# ── CLI ──────────────────────────────────────────────────
def add_args(parser):
    sub = parser.add_subparsers(dest="package_action", required=True)
    kg = sub.add_parser("keygen", help="產生簽名金鑰（私鑰只在本機；已存在就拒絕）")
    kg.add_argument("--force", action="store_true", help="覆蓋既有金鑰（之後要重新推公鑰到工作站）")
    dr = sub.add_parser("draft", help="由已掛載的策略（或指定管道）產生策略包草稿")
    dr.add_argument("--workstation", required=True)
    dr.add_argument("--pipeline", action="append", default=[], help="直接指定工作站影子管道（可重複；演練用）")
    dr.add_argument("--account", help="真倉帳戶（掛載或設定能唯一確定時可省略）")
    dr.add_argument("--entry-rules", help="各管道的帳戶綁定及完整入場上限（JSON 物件，省略時保留原限制）")
    dr.add_argument("--mode", choices=pk.MODES, default="paper",
                    help="paper：只走紙上帳（預設）；exec：送到工作站當下登入的帳戶（真倉要另行 arm-real）")
    ap = sub.add_parser("approve", help="核准草稿：簽名、配版本號，預設接著推送")
    ap.add_argument("draft")
    ap.add_argument("--workstation", help="草稿所屬工作站（省略 ⟹ 從草稿檔找）")
    ap.add_argument("--special", help="特批理由（資格不全時必填）")
    ap.add_argument("--no-push", action="store_true", help="只簽不推")
    pu = sub.add_parser("push", help="重推已簽好的包")
    pu.add_argument("version", type=int)
    pu.add_argument("--workstation", required=True)
    rb = sub.add_parser("rollback", help="退回上一版（簽發控制單並推送）")
    rb.add_argument("--workstation", required=True)
    st = sub.add_parser("status", help="已推送版本、工作站回報的狀態、最近事件、目標單核對")
    st.add_argument("--workstation")
    for name, what in (("arm-real", "開啟某個真倉帳號的送單（簽發並推送控制單；必須先問過用戶）"),
                       ("disarm-real", "撤銷某個真倉帳號的送單（之後照算照記、不送）")):
        ar = sub.add_parser(name, help=what)
        ar.add_argument("--host", "--workstation", dest="workstation", required=True)
        ar.add_argument("--login", type=int, required=True, help="真倉帳號（MT4 AccountNumber）")
        ar.add_argument("--no-push", action="store_true", help="只簽不推")
        if name == "arm-real":
            ar.add_argument("--yes", action="store_true", help="確認用戶已同意開啟真倉送單")


def _find_draft_ws(ctx: Context, draft_id: str) -> str:
    if not DRAFT_RE.fullmatch(draft_id or ""):
        raise PackageCmdError("草稿編號格式不對", 400)
    hits = sorted(p.parent.parent.name for p in Path(ctx.packages_dir).glob(f"*/drafts/{draft_id}.json"))
    if len(hits) != 1:
        raise PackageCmdError("找不到這份草稿" if not hits else "多個工作站有同名草稿，請指定工作站", 404)
    return hits[0]


def run(args, ctx: Context) -> dict:
    act = args.package_action
    if act == "keygen":
        public = keygen(ctx.key_file, force=args.force)
        return {"key_file": str(ctx.key_file), "public_key": public,
                "next": "用 scripts/deploy_edge.py --host <工作站> push 把公鑰推上去"}
    if act == "draft":
        rules = {}
        if getattr(args, "entry_rules", None) is not None:
            try:
                rules = json.loads(args.entry_rules, object_pairs_hook=pk._no_dup_pairs)
                if not isinstance(rules, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                raise PackageCmdError("請提供按管道區分、欄位不重複的限制清單", 400) from None
        return Desk(ctx, args.workstation).draft(args.pipeline, account=args.account,
                                                 mode=getattr(args, "mode", "paper"), entry_rules=rules)
    if act == "approve":
        ws = args.workstation or _find_draft_ws(ctx, args.draft)
        return Desk(ctx, ws).approve(args.draft, special=args.special, push=not args.no_push)
    if act == "push":
        return Desk(ctx, args.workstation).push(args.version)
    if act == "rollback":
        return Desk(ctx, args.workstation).rollback()
    if act in ("arm-real", "disarm-real"):
        arm = act == "arm-real"
        if arm and not getattr(args, "yes", False):
            raise PackageCmdError("開啟真倉送單會對真實帳戶下單：確認用戶已同意後加 --yes 再執行", 400)
        return Desk(ctx, args.workstation).arm_real(args.login, arm=arm, push=not args.no_push)
    if act == "status":
        names = [args.workstation] if args.workstation else workstations(ctx)
        return {"workstations": [Desk(ctx, w).status() for w in names]}
    raise PackageCmdError("沒有這個動作", 400)


def command(args):
    try:
        out = run(args, context_from_settings())
    except PackageCmdError as exc:
        sys.exit("策略包：" + "；".join(exc.reasons))
    except RuntimeError as exc:                     # 遠端（SSH）失敗
        sys.exit(f"策略包：{exc}")
    print(json.dumps(out, ensure_ascii=False, indent=2))
