"""真倉頁的後端：列真倉帳戶（真倉工作站上的 MT4 行情來源）、已掛載策略、可掛載策略，並處理掛載／暫停／恢復／卸下。

資格規則（掛載與恢復時都在後端重判，頁面上的按鈕狀態只是提示）：
1. 已凍結、凍結後規則單／實現／系統代碼都沒改；
2. 當前凍結版本已通過篩選（策略庫「首輪合格／五道門全過」；或舊制通過且已裁定保留舊判）；
3. 當前凍結版本已有影子運行管道；
4. 品種在真倉可交易的品種表裡（config/live_routing.yaml 的 symbol_map，只讀）。

帳戶只收「真倉」：行情來源回報的券商服務器名帶 Real、不帶 Demo。
這裡只登記掛載，不引用下單網關，不改路由登記表，不會對真倉送任何指令。
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from ..live.mounts import ID_RE, MountError, MountStore
from .api import ApiError

MOUNTS_PATH = "/api/live-mounts"
ACTION_PATH = re.compile(re.escape(MOUNTS_PATH) + r"/(m[0-9a-f]{12})/(pause|resume|unmount)")
WORKSTATION_LABELS = {"windows-office": "辦公室工作站", "windows-mt4": "家裡工作站"}


def is_real_server(server) -> bool:
    s = str(server or "").lower()
    return "real" in s and "demo" not in s


def source_workstations() -> dict[str, str]:
    """行情來源 → 工作站：讀 settings.yaml 的 bridge.source_workstations；讀不到 ⟹ 空（頁面標「未登記的工作站」）。"""
    from ..data import config
    try:
        table = (config.settings().get("bridge") or {}).get("source_workstations") or {}
    except Exception:
        return {}
    return {str(k): str(v) for k, v in table.items()} if isinstance(table, dict) else {}


def workstation_of(source_id: str, table: dict[str, str] | None = None) -> str | None:
    table = source_workstations() if table is None else table
    for prefix in sorted(table, key=len, reverse=True):     # 長前綴優先
        if source_id == prefix or source_id.startswith(prefix + "-"):
            return table[prefix]
    return None


def tradable_symbols(root: Path) -> set[str]:
    """真倉可交易品種：只讀路由登記表的 symbol_map；讀不到 ⟹ 空集（一律不合資格）。"""
    try:
        data = yaml.safe_load((root / "config" / "live_routing.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return set()
    sm = data.get("symbol_map") if isinstance(data, dict) else None
    return {str(k) for k in sm} if isinstance(sm, dict) else set()


def shadow_pipelines() -> list[dict]:
    from ..shadow.runner import journal_root, journals
    out = []
    for j in journals(journal_root()):
        try:
            cfg, _ = j.info()
        except Exception:                                  # 單條管道讀不出來不拖垮整頁
            continue
        out.append({"id": cfg.get("id"), "strategy": cfg.get("strategy"), "version": cfg.get("version"),
                    "source": cfg.get("source"), "symbol": cfg.get("symbol")})
    return out


def judge(row: dict, pipelines: list[dict], tradable: set[str]) -> dict:
    """純函式：策略庫的一行 + 影子管道 + 可交易品種 ⟹ 資格與逐條檢查。"""
    code = row.get("code")
    fz = row.get("freeze") or {}
    version = fz.get("version")
    frozen_ok = (fz.get("status") == "frozen" and not row.get("load_error") and not (fz.get("deps_changed") or []))
    passed_ok = row.get("lifecycle") == "passed"
    sc = row.get("screen") or {}
    arch = sc.get("archived") or {}
    legacy_ok = (not passed_ok and row.get("lifecycle") == "historical" and arch.get("passed") is True
                 and version is not None and arch.get("version") == version
                 and sc.get("legacy_disposition") == "preserved")
    shadows = [p["id"] for p in pipelines
               if p.get("strategy") == code and version is not None and p.get("version") == version]
    symbol = row.get("symbol")
    checks = [
        {"key": "frozen", "label": "已凍結且之後沒有改動", "ok": frozen_ok,
         "detail": f"凍結 v{version}" if frozen_ok else (fz.get("label") or "未凍結")},
        {"key": "screen", "label": "當前版本通過篩選", "ok": passed_ok or legacy_ok,
         "detail": "已通過" if passed_ok else "舊制通過、已保留舊判" if legacy_ok
         else (row.get("lifecycle_label") or "未通過")},
        {"key": "shadow", "label": "當前版本已在影子運行", "ok": bool(shadows),
         "detail": "、".join(shadows) if shadows else "沒有當前版本的影子運行"},
        {"key": "symbol", "label": "品種可在真倉交易", "ok": bool(symbol) and symbol in tradable,
         "detail": symbol or "未知品種"},
    ]
    reasons = [f"{c['label']}：{c['detail']}" for c in checks if not c["ok"]]
    return {"strategy": code, "name": row.get("name"), "version": version, "symbol": symbol,
            "timeframe": row.get("timeframe"), "eligible": not reasons, "checks": checks,
            "reasons": reasons, "shadow_pipelines": shadows}


class LiveMounts:
    def __init__(self, console, store: MountStore, *, root: Path, pipelines_fn=shadow_pipelines,
                 tradable_fn=None, workstations_fn=source_workstations):
        self.console = console
        self.store = store
        self.root = Path(root)
        self._pipelines = pipelines_fn
        self._tradable = tradable_fn or (lambda: tradable_symbols(self.root))
        self._workstations = workstations_fn

    # ── 帳戶 ────────────────────────────────────────────
    def accounts(self) -> list[dict]:
        try:
            sources = self.console.bridge_view().get("sources") or []
        except Exception:
            sources = []
        out, seen = [], set()
        table = self._workstations()
        for s in sources:
            sid, server = s.get("id"), s.get("server")
            if not sid or not is_real_server(server) or sid in seen:
                continue
            seen.add(sid)
            ws = workstation_of(sid, table)
            out.append({"id": sid, "server": server, "workstation": ws,
                        "workstation_label": WORKSTATION_LABELS.get(ws, "未登記的工作站"),
                        "state": s.get("state"), "state_label": s.get("state_label"), "known": True})
        for m in self.store.list():                         # 已有掛載但行情來源目前不在名單上的帳戶也要能看到
            if m["account"] not in seen:
                seen.add(m["account"])
                ws = m.get("workstation")
                out.append({"id": m["account"], "server": m.get("server"), "workstation": ws,
                            "workstation_label": WORKSTATION_LABELS.get(ws, "未登記的工作站"),
                            "state": "unknown", "state_label": "目前沒有這個帳戶的行情", "known": False})
        counts = {}
        for m in self.store.list():
            counts[m["account"]] = counts.get(m["account"], 0) + 1
        for a in out:
            a["n_mounts"] = counts.get(a["id"], 0)
        return out

    def _account(self, account_id) -> dict:
        if not isinstance(account_id, str):
            raise ApiError(400, "請先選擇真倉帳戶")
        acc = next((a for a in self.accounts() if a["id"] == account_id and a["known"]), None)
        if acc is None:
            raise ApiError(400, "這不是可掛載的真倉帳戶")
        if not is_real_server(acc.get("server")):            # accounts() 已過濾；再判一次，防日後改動漏掉
            raise ApiError(400, "這不是可掛載的真倉帳戶")
        return acc

    # ── 資格 ────────────────────────────────────────────
    def _row(self, code: str) -> dict:
        d = self.console.strategy_dir(code)                 # 代號不合／不存在 ⟹ ApiError 400/404
        return self.console._read_strategy(d, {}, lint_mode="skip")

    def eligibility(self, code: str, *, pipelines=None, tradable=None) -> dict:
        pipelines = self._pipelines() if pipelines is None else pipelines
        tradable = self._tradable() if tradable is None else tradable
        out = judge(self._row(code), pipelines, tradable)
        out["mounted_on"] = [{"id": m["id"], "account": m["account"], "state": m["state"], "version": m["version"]}
                             for m in self.store.list() if m["strategy"] == code]
        return out

    def strategy_view(self, code: str) -> tuple[int, dict]:
        out = self.eligibility(code)
        out["accounts"] = self.accounts()
        return 200, out

    def overview(self, account: str | None = None) -> tuple[int, dict]:
        pipelines, tradable = self._pipelines(), self._tradable()
        accounts = self.accounts()
        mounts = []
        for m in self.store.list(account):
            try:
                now = judge(self._row(m["strategy"]), pipelines, tradable)
            except ApiError as e:
                now = {"eligible": False, "reasons": [e.message], "version": None}
            drift = now.get("version") != m["version"]
            mounts.append({**m, "eligible_now": now["eligible"] and not drift,
                           "issues": ([f"策略已升到 v{now.get('version')}，掛載的是 v{m['version']}"] if drift
                                      and now.get("version") else []) + now["reasons"]})
        mounted = {(m["account"], m["strategy"]) for m in self.store.list()}
        candidates = []
        for code in sorted({p["strategy"] for p in pipelines if p.get("strategy")}):
            try:
                j = judge(self._row(code), pipelines, tradable)
            except ApiError:
                continue
            if j["eligible"]:
                j["mounted"] = account is not None and (account, code) in mounted
                candidates.append(j)
        return 200, {"accounts": accounts, "account": account, "mounts": mounts, "candidates": candidates,
                     "history": self.store.history(account, limit=30), "tradable": sorted(tradable)}

    # ── 寫 ──────────────────────────────────────────────
    def mount(self, body) -> tuple[int, dict]:
        if not isinstance(body, dict):
            raise ApiError(400, "請求格式不對")
        acc = self._account(body.get("account"))
        code = body.get("strategy")
        if not isinstance(code, str):
            raise ApiError(400, "請先選擇策略")
        j = self.eligibility(code)
        if not j["eligible"]:
            raise ApiError(409, "這個策略還不能掛到真倉：" + "；".join(j["reasons"]))
        try:
            row = self.store.mount(account=acc["id"], server=acc["server"], workstation=acc["workstation"],
                                   strategy=code, version=j["version"], symbol=j["symbol"],
                                   timeframe=j["timeframe"], shadow_pipelines=j["shadow_pipelines"])
        except MountError as e:
            raise ApiError(e.status, str(e)) from None
        return 200, {"mount": row}

    def action(self, mount_id: str, action: str) -> tuple[int, dict]:
        if not ID_RE.fullmatch(mount_id or ""):
            raise ApiError(400, "掛載編號格式不對")
        try:
            if action == "unmount":
                return 200, {"mount": self.store.unmount(mount_id)}
            if action == "pause":
                return 200, {"mount": self.store.set_state(mount_id, "paused")}
            if action == "resume":
                m = self.store.get(mount_id)
                j = judge(self._row(m["strategy"]), self._pipelines(), self._tradable())
                if j["version"] != m["version"]:
                    raise ApiError(409, f"策略已升到 v{j['version']}，請卸下後重新掛載")
                if not j["eligible"]:
                    raise ApiError(409, "這個策略目前不合資格，不能恢復：" + "；".join(j["reasons"]))
                return 200, {"mount": self.store.set_state(mount_id, "active")}
        except MountError as e:
            raise ApiError(e.status, str(e)) from None
        raise ApiError(404, "沒有這個操作")
