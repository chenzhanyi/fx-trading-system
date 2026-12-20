"""下單網關的設定（實盤並軌 P3／P4）：總開關、帳戶白名單、路由登記表（策略 → magic、手數、開關、優先序）、組合風控。

兩個來源：
- ``config/settings.yaml`` 的 ``live_gateway:``：總開關 ``send_enabled``（預設 false = 只算不送）、端口、目錄、時限；
  ``live_gateway.risk:``：P4 組合風控數值（見 risk_gate.parse_risk；不合即拒絕啟動）；
- 登記表 ``config/live_routing.yaml``：交易帳戶（服務器、帳號；帳號未填 ⟹ 一律不送）、券商品種名、
  每條策略的 magic 與開關、手數方式（P4：預設 risk＝按真實淨值算；演練管道用 fixed 固定手數）、
  同一輪搶額度的優先序 priority（小者先）、策略允許最大回撤 max_drawdown_pct（可選）、對沖探測用的兩個 magic、
  模式 mode（P5：live 真倉；paper 紙上對照期，只記不送，magic 仍須唯一）。

任何一處不合 ⟹ ``RoutingError``，網關拒絕啟動（fail closed），不猜。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..data import config as data_config
from .target_book import PIPELINE_ID, STRATEGY_ID

MAGIC_RE_MAX = 2 ** 31 - 1
DEFAULT_ROUTING = "config/live_routing.yaml"
DEFAULT_DIR = "data/live_gateway"
DEFAULT_RULES_DIR = "config/broker_rules"


class RoutingError(ValueError):
    pass


def require_mac_owner(settings: dict, server: str) -> None:
    """只有明確交還 Mac 才可啟動舊網關。工作站與歷史查詢共用 load，不能在 load 裡攔。"""
    owners = settings.get("execution_owner")
    if isinstance(owners, dict):
        matches = [v for k, v in owners.items() if isinstance(k, str) and k.casefold() == server.casefold()]
        if matches == ["mac"]:
            return
        if (len(matches) == 1 and isinstance(matches[0], str)
                and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", matches[0])):
            raise RoutingError(f"{server} 的執行權屬於工作站 {matches[0]}，Mac 不可啟動下單服務或寫入控制指令")
    raise RoutingError(f"{server} 未明確指定唯一執行者，請檢查 execution_owner，Mac 拒絕接手")


@dataclass(frozen=True)
class Strategy:
    strategy_id: str
    pipeline: str
    magic: int
    enabled: bool
    base_lots: float
    sizing: str = "risk"              # risk：真實淨值 × 單筆風險% 算手數（P4）；fixed：固定 base_lots（演練）
    priority: int = 100               # 同一輪多策略要新增風險時的裁決序（小者先；同序按目標 recorded_at、再按管道名）
    max_lots: float | None = None     # 可選：單 leg 手數上限（在券商 lot_max 之外再收緊）
    max_drawdown_pct: float | None = None   # 可選：該策略允許最大回撤（帳戶淨值%）；None ⟹ live_gateway.risk 的預設 6%
    mode: str = "live"                # live：真倉；paper：紙上對照期（P5）——照常規劃、過風控，但只記進紙上帳，永不交給 EA

    # Signed package additions only. Retain a route for all exits even when entry is blocked.
    account_binding: tuple[str, tuple[int, ...]] | None = None
    entry_cap: tuple[float, float] | None = None   # max lots, max equity risk in percentage points
    entry_hold: str | None = None
    retired_exit: bool = False  # protected entry's final, flat shadow target has been confirmed

    def binding_block(self, server, login, *, real):
        if self.account_binding is None:
            return "真倉條目尚未綁定帳戶，不新增風險" if real else None
        expected, logins = self.account_binding
        if server != expected or login not in logins:
            return "與策略綁定的伺服器或帳號不符，不新增風險"
        return None

    @property
    def paper(self) -> bool:
        return self.mode == "paper"


@dataclass(frozen=True)
class Account:
    id: str
    server: str
    login: int | None          # None = 尚未填（佔位）⟹ 一律不送
    require_demo: bool = True


@dataclass
class Timing:
    poll_s: float = 1.0               # EA 取指令間隔（寫進文檔；EA 端是輸入參數）
    book_s: float = 5.0               # EA 定時推持倉快照的間隔
    stale_book_s: float = 20.0        # 快照超過這麼久 ⟹ 不規劃、不送
    reconcile_s: float = 30.0         # 對賬週期
    command_ttl_s: float = 30.0       # 指令期限（換算成 EA 時鐘的 not_after）
    redeliver_s: float = 5.0          # 已送出未回報 ⟹ 隔這麼久重送同一 cid（EA 去重）
    unknown_grace_s: float = 5.0      # 期限過後再等這麼久才認定「不明」
    max_attempts: int = 3             # 同一動作確認未執行後最多再試幾次（每次新 cid）


@dataclass
class GatewayConfig:
    send_enabled: bool
    account: Account
    strategies: dict                  # pipeline → Strategy
    symbol_map: dict                  # 系統品種 → 券商品種
    probe_symbol: str
    probe_magics: tuple
    directory: Path
    rules_dir: Path
    targets_dir: Path
    bind: str = "127.0.0.1"
    port: int = 8791
    timing: Timing = field(default_factory=Timing)
    routing_path: Path | None = None
    risk: object = None               # risk_gate.RiskConfig（P4）；None ⟹ 用裁定的預設數值
    symbol_specs: dict = field(default_factory=dict)   # 系統品種 → config/symbols.yaml 的規格（合約、點值、計價幣）
    # E4 帳戶跟隨（只在工作站執行器內）：account 是這本帳的帳號；模擬帳戶照閘門送，真倉要 real_armed(帳號) 為真
    follow: bool = False
    real_armed: object = None         # Callable[[int], bool]；None ⟹ 真倉一律不送

    def by_magic(self) -> dict:
        return {s.magic: s for s in self.strategies.values()}

    def live_strategies(self) -> dict:
        """真倉策略（pipeline → Strategy）：真帳戶的風控、對賬、票據歸屬只看這些；紙上策略不佔也不受真帳戶額度。"""
        return {p: s for p, s in self.strategies.items() if not s.paper}

    def paper_strategies(self) -> dict:
        return {p: s for p, s in self.strategies.items() if s.paper}

    def by_strategy(self) -> dict:
        return {s.strategy_id: s for s in self.strategies.values()}

    def broker_symbol(self, sym: str) -> str | None:
        return self.symbol_map.get(sym)


def _abs(p, root) -> Path:
    p = Path(p)
    return p if p.is_absolute() else Path(root) / p


def gateway_dir(settings: dict | None = None, root=None) -> Path:
    env = os.environ.get("FX_LIVE_GATEWAY_DIR")
    if env:
        return Path(env)
    root = root or data_config.ROOT
    return _abs(((settings or {}).get("live_gateway") or {}).get("directory") or DEFAULT_DIR, root)


def targets_dir(settings: dict | None = None, root=None) -> Path:
    from .recorder import targets_root
    root = root or data_config.ROOT
    return targets_root(Path(root) / "data" / "shadow", settings)


def parse_routing(doc: dict) -> tuple[Account, dict, dict, str, tuple, float]:
    if not isinstance(doc, dict):
        raise RoutingError("登記表必須是 YAML 物件")
    accounts = doc.get("accounts") or {}
    active = doc.get("active_account")
    if active not in accounts:
        raise RoutingError("active_account 必須是 accounts 裡的一項")
    a = accounts[active] or {}
    server = a.get("server")
    if not isinstance(server, str) or not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", server):
        raise RoutingError("帳戶 server 不合法")
    login = a.get("login")
    if login is not None and (isinstance(login, bool) or not isinstance(login, int) or login <= 0):
        raise RoutingError("帳戶 login 必須是正整數或 null（未填 ⟹ 一律不送）")
    if a.get("require_demo", True) is not True:
        raise RoutingError("P3 只許模擬帳戶：require_demo 必須為 true")
    account = Account(id=str(active), server=server, login=login, require_demo=True)
    smap = doc.get("symbol_map") or {}
    if not smap or not all(isinstance(k, str) and isinstance(v, str) for k, v in smap.items()):
        raise RoutingError("symbol_map 必須是 系統品種 → 券商品種")
    base = (doc.get("lot_policy") or {}).get("base_lots", 0.01)
    if not isinstance(base, (int, float)) or isinstance(base, bool) or not 0 < base <= 0.1:
        raise RoutingError("lot_policy.base_lots 必須在 (0, 0.1]（P3 小手數）")
    probe = doc.get("probe") or {}
    probe_magics = tuple(probe.get("magics") or ())
    probe_symbol = probe.get("symbol", "EURUSD")
    if len(probe_magics) != 2 or len(set(probe_magics)) != 2 or not all(
            isinstance(m, int) and not isinstance(m, bool) and 0 < m <= MAGIC_RE_MAX for m in probe_magics):
        raise RoutingError("probe.magics 必須是兩個不同的正整數")
    if probe_symbol not in smap:
        raise RoutingError("probe.symbol 必須在 symbol_map 裡")
    strategies = {}
    magics = set(probe_magics)
    sids = set()
    for i, row in enumerate(doc.get("strategies") or []):
        w = f"strategies[{i}]"
        if not isinstance(row, dict) or set(row) - {"strategy_id", "pipeline", "magic", "enabled", "base_lots",
                                                    "sizing", "priority", "max_lots", "max_drawdown_pct", "mode"}:
            raise RoutingError(f"{w} 欄位不合法")
        sid, pipe, magic = row.get("strategy_id"), row.get("pipeline"), row.get("magic")
        if not isinstance(sid, str) or not STRATEGY_ID.fullmatch(sid):
            raise RoutingError(f"{w}.strategy_id 不合法")
        if not isinstance(pipe, str) or not PIPELINE_ID.fullmatch(pipe):
            raise RoutingError(f"{w}.pipeline 不合法")
        if isinstance(magic, bool) or not isinstance(magic, int) or not 0 < magic <= MAGIC_RE_MAX:
            raise RoutingError(f"{w}.magic 必須是正整數")
        if magic in magics:
            raise RoutingError(f"{w}.magic {magic} 重複（含探測用 magic）")
        if pipe in strategies or sid in sids:
            raise RoutingError(f"{w} 的 pipeline 或 strategy_id 重複")
        enabled = row.get("enabled", False)
        if not isinstance(enabled, bool):
            raise RoutingError(f"{w}.enabled 必須是 true/false")
        lots = row.get("base_lots", base)
        if not isinstance(lots, (int, float)) or isinstance(lots, bool) or not 0 < lots <= 0.1:
            raise RoutingError(f"{w}.base_lots 必須在 (0, 0.1]")
        sizing = row.get("sizing", "risk")
        if sizing not in ("risk", "fixed"):
            raise RoutingError(f"{w}.sizing 只能是 risk／fixed")
        prio = row.get("priority", 100)
        if isinstance(prio, bool) or not isinstance(prio, int) or not 0 <= prio <= 10000:
            raise RoutingError(f"{w}.priority 必須是 0–10000 的整數")
        max_lots = row.get("max_lots")
        if max_lots is not None and (isinstance(max_lots, bool) or not isinstance(max_lots, (int, float))
                                     or not 0 < max_lots <= 100):
            raise RoutingError(f"{w}.max_lots 必須是 (0, 100] 的數或省略")
        mdd = row.get("max_drawdown_pct")
        if mdd is not None and (isinstance(mdd, bool) or not isinstance(mdd, (int, float))
                                or not 0 < mdd <= 100):
            raise RoutingError(f"{w}.max_drawdown_pct 必須是 (0, 100] 的數或省略")
        mode = row.get("mode", "live")
        if mode not in ("live", "paper"):
            raise RoutingError(f"{w}.mode 只能是 live／paper")
        magics.add(magic)
        sids.add(sid)
        strategies[pipe] = Strategy(sid, pipe, magic, enabled, float(lots), sizing, prio,
                                    None if max_lots is None else float(max_lots),
                                    None if mdd is None else float(mdd), mode)
    return account, strategies, dict(smap), probe_symbol, probe_magics, float(base)


def load(settings: dict | None = None, *, root=None, routing_path: Path | None = None,
         overrides: dict | None = None) -> GatewayConfig:
    settings = data_config.settings() if settings is None else settings
    root = root or data_config.ROOT
    lg = dict(settings.get("live_gateway") or {})
    lg.update(overrides or {})
    path = routing_path or _abs(lg.get("routing") or DEFAULT_ROUTING, root)
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise RoutingError(f"讀不到登記表 {path}：{exc}") from exc
    account, strategies, smap, psym, pmagics, _ = parse_routing(doc)
    send = lg.get("send_enabled", False)
    if not isinstance(send, bool):
        raise RoutingError("live_gateway.send_enabled 必須是 true/false")
    timing = Timing(**{k: v for k, v in (lg.get("timing") or {}).items() if k in Timing.__dataclass_fields__})
    port = int(lg.get("port", 8791))
    from .risk_gate import RiskConfigError, parse_risk
    try:
        risk = parse_risk(lg.get("risk"))
    except RiskConfigError as exc:
        raise RoutingError(f"live_gateway.risk 不合法：{exc}") from exc
    specs = symbol_specs(doc, smap)
    return GatewayConfig(
        send_enabled=send, account=account, strategies=strategies, symbol_map=smap,
        probe_symbol=psym, probe_magics=pmagics, directory=gateway_dir(settings, root),
        rules_dir=_abs(lg.get("broker_rules_dir") or DEFAULT_RULES_DIR, root),
        targets_dir=targets_dir(settings, root), bind=str(lg.get("bind", "127.0.0.1")), port=port,
        timing=timing, routing_path=Path(path), risk=risk, symbol_specs=specs)


def symbol_specs(doc: dict, smap: dict, all_specs: dict | None = None) -> dict:
    """採集目錄只補未設定的品種。合約大小仍須由配置或 broker_contract_size 指明。"""
    specs = {}
    if all_specs is None:
        try:
            from ..bridge.collection import merged_symbols
            all_specs = {**merged_symbols(), **data_config.symbols()}
        except (OSError, ValueError):
            all_specs = {}
    for sym in smap:
        if sym in all_specs:
            specs[sym] = dict(all_specs[sym])
    # 券商實際合約大小（MODE_LOTSIZE）與研究端 config/symbols.yaml 不同時，在路由登記表覆寫：只影響網關的手數、
    # 風險與合約核對，不動回測／影子盤口徑。例：FXCM 的 XAUUSD 一手 = 1 盎司（研究端按 100）。
    for sym, size in ((doc or {}).get("broker_contract_size") or {}).items():
        if sym not in specs:
            raise RoutingError(f"broker_contract_size 的 {sym} 不在 symbol_map 裡")
        if isinstance(size, bool) or not isinstance(size, (int, float)) or not size > 0:
            raise RoutingError(f"broker_contract_size.{sym} 必須是正數")
        specs[sym]["contract_size"] = float(size)
    return specs


def host_parts(path: Path, all_specs: dict | None = None) -> dict:
    """E4 工作站：路由登記表裡**仍然有效**的部分——券商品種名、探測用品種與 magic、券商合約覆寫後的規格。
    帳戶白名單與策略段不用（帳戶跟隨 EA 當下登入的帳號；策略與路由參數來自生效中的策略包）。"""
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise RoutingError(f"讀不到登記表 {path}：{exc}") from exc
    _, _, smap, psym, pmagics, _ = parse_routing(doc)
    return {"symbol_map": smap, "probe_symbol": psym, "probe_magics": pmagics,
            "symbol_specs": symbol_specs(doc, smap, all_specs)}
