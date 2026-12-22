"""真倉頁的後端：列真倉帳戶（真倉工作站上的 MT4 行情來源）、已掛載策略、可掛載策略，並處理掛載／暫停／恢復／卸下。

資格規則（掛載與恢復時都在後端重判，頁面上的按鈕狀態只是提示；打包草稿用同一套）：
1. 已凍結、凍結後規則單／實現／系統代碼都沒改；
2. 當前凍結版本已通過首輪篩選（策略庫「首輪合格／五道門全過」；或舊制通過且已裁定保留舊判）；
3. 當前凍結版本已在它的家族裡通過第二輪保留段驗證（權威記錄見 fx.screen.v2_holdout_status）；
4. 當前凍結版本的實時影子達到影子資格（config/screen_v2.yaml second_round.shadow：加入滿 3 個月、
   20 筆平倉、重放對帳全過、期望值不低於首輪較嚴下界；判定見 fx.screen.v2_second_round.shadow_qualification）
   ——不是「有影子在跑」就算；
5. 品種在真倉可交易的品種表裡（config/live_routing.yaml 的 symbol_map，只讀）。

生命週期是一條直線（2026-12-16 裁定）：首輪篩選 → 相關性去重 → 第二輪保留段驗證 → 影子運行（第二輪通過才
加入）→ 掛載資格（本模組：第 3、4 條）→ 策略包核准與簽名 → 工作站執行。第 2 條在兩輪制下只代表首輪合格，
所以必須有第 3 條。

舊制通過（五道門、已篩 16 份「維持原判」）：按 11-18 裁定，維持原判只保留它的篩選結論（第 2 條照算），
新規則不回頭重判它；但舊制從未讀過保留段、也進不了第二輪（第二輪只收兩輪制首輪合格的記錄），
也沒有首輪較嚴下界可判影子資格，所以第 3、4 條不通過——要上真倉須升版本走兩輪制，或在打包時特批並寫理由。

掛載選單列出券商伺服器名帶 Real、不帶 Demo 的 MT4 終端。舊 API 的 account 欄是掛載來源代號，不是數字登入帳號。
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
    if not isinstance(source_id, str) or not source_id:
        return None
    table = source_workstations() if table is None else table
    known_ws = set(WORKSTATION_LABELS) | set(table.values())
    if source_id in known_ws:
        return source_id
    for ws in sorted(known_ws, key=len, reverse=True):
        if source_id.startswith(ws + "-i-"):
            return ws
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


def second_round(code, version) -> dict:
    """預設的第二輪結論來源（只讀家族帳本與第二輪審計記錄）。"""
    from ..screen.v2_holdout_status import second_round_verdict
    return second_round_verdict(code, version)


def shadow_ready(code, version) -> dict:
    """預設的影子資格來源（只讀策略庫與影子帳本；門檻讀 second_round.shadow）。"""
    from ..screen.v2_second_round import shadow_qualification
    out = shadow_qualification(code)
    proof = out.get("proof") or {}
    if out.get("passed") and proof.get("version") != version:
        return {"passed": False, "detail": f"影子資格是 v{proof.get('version')} 的，不是 v{version}"}
    return out


def _call(fn, code, version, what):
    try:
        out = fn(code, version)
    except Exception as exc:                               # noqa: BLE001 — 讀不出來就算不通過
        return {"passed": False, "detail": f"{what}讀不出來：{type(exc).__name__}"}
    return out if isinstance(out, dict) else {"passed": False, "detail": f"{what}結果格式不對"}


def judge(row: dict, pipelines: list[dict], tradable: set[str], *, holdout_fn=None, shadow_fn=None) -> dict:
    """策略庫的一行 + 影子管道 + 可交易品種 + 第二輪結論 + 影子資格 ⟹ 資格與逐條檢查。

    holdout_fn / shadow_fn(code, version) -> {"passed", "detail", ...}；省略 ⟹ 讀正式記錄
    （second_round／shadow_ready）。checks 的順序就是生命週期直線上的順序。"""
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
    r2 = _call(holdout_fn or second_round, code, version, "第二輪記錄") if frozen_ok else None
    holdout_ok = bool(r2 and r2.get("passed") is True)
    if r2 is None:
        holdout_detail = "未凍結或凍結後有改動，沒有可驗證的版本"
    elif holdout_ok:
        holdout_detail = r2.get("detail") or "第二輪保留段驗證通過"
    elif legacy_ok:
        holdout_detail = "舊制通過（維持原判），未經第二輪保留段驗證"
    else:
        holdout_detail = r2.get("detail") or "尚未通過第二輪保留段驗證"
    if not shadows:
        sq, shadow_detail = None, "沒有當前版本的影子運行"
    elif not frozen_ok:
        sq, shadow_detail = None, "未凍結或凍結後有改動，無法判影子資格"
    else:
        sq = _call(shadow_fn or shadow_ready, code, version, "影子資格")
        shadow_detail = ("、".join(shadows) + "：" + (sq.get("detail") or ("影子資格達標" if sq.get("passed") is True
                                                                       else "影子資格未達標")))
    shadow_ok = bool(sq and sq.get("passed") is True)
    checks = [
        {"key": "frozen", "label": "已凍結且之後沒有改動", "ok": frozen_ok,
         "detail": f"凍結 v{version}" if frozen_ok else (fz.get("label") or "未凍結")},
        {"key": "screen", "label": "當前版本通過首輪篩選", "ok": passed_ok or legacy_ok,
         "detail": "已通過" if passed_ok else "舊制通過、已保留舊判" if legacy_ok
         else (row.get("lifecycle_label") or "未通過")},
        {"key": "holdout", "label": "當前版本通過第二輪保留段驗證", "ok": holdout_ok, "detail": holdout_detail},
        {"key": "shadow", "label": "當前版本的影子達到上線資格", "ok": shadow_ok, "detail": shadow_detail},
        {"key": "symbol", "label": "品種可在真倉交易", "ok": bool(symbol) and symbol in tradable,
         "detail": symbol or "未知品種"},
    ]
    reasons = [f"{c['label']}：{c['detail']}" for c in checks if not c["ok"]]
    return {"strategy": code, "name": row.get("name"), "version": version, "symbol": symbol,
            "timeframe": row.get("timeframe"), "eligible": not reasons, "checks": checks,
            "reasons": reasons, "shadow_pipelines": shadows}


class LiveMounts:
    def __init__(self, console, store: MountStore, *, root: Path, pipelines_fn=shadow_pipelines,
                 tradable_fn=None, workstations_fn=source_workstations, holdout_fn=None, shadow_fn=None):
        self.console = console
        self.store = store
        self._judge_kw = {"holdout_fn": holdout_fn, "shadow_fn": shadow_fn}
        self.root = Path(root)
        self._pipelines = pipelines_fn
        self._tradable = tradable_fn or (lambda: tradable_symbols(self.root))
        self._workstations = workstations_fn

    # ── 帳戶 ────────────────────────────────────────────
    def _accounts_with_aliases(self) -> tuple[list[dict], dict[str, str]]:
        from ..bridge.livestore import source_id as make_source_id
        try:
            sources = self.console.bridge_view().get("sources") or []
        except Exception:
            sources = []
        out, seen, aliases = [], set(), {}
        mounts = self.store.list()
        # 伺服器名稱可以跨設備重複，舊掛載只有在登記與設備證據一致時才接到新代號。
        legacy_hosts = {}
        for entry in [*sources, *mounts]:
            name = entry.get("account") or entry.get("id")
            if name and entry.get("workstation"):
                legacy_hosts.setdefault(name, set()).add(entry["workstation"])
        table = self._workstations()
        for s in sources:
            sid, server = s.get("id"), s.get("server")
            if not sid or not is_real_server(server) or sid in seen:
                continue
            seen.add(sid)
            ws = s.get("workstation") or workstation_of(sid, table)
            out.append({"id": sid, "server": server, "workstation": ws, "instance": s.get("instance"),
                        "workstation_label": WORKSTATION_LABELS.get(ws, "未登記的工作站"),
                        "state": s.get("state"), "state_label": s.get("state_label"), "known": True})
            instance = s.get("instance")
            if ws and sid == make_source_id(ws, instance) and server:
                legacy_id = make_source_id(server, instance)
                owners = set(legacy_hosts.get(legacy_id, ()))
                if table.get(legacy_id):
                    owners.add(table[legacy_id])
                if legacy_id != sid and owners == {ws}:
                    aliases[legacy_id] = sid
        # 換名交接時舊來源可能仍在同一份快照內，只保留現用的工作站入口。
        out = [a for a in out if a["id"] not in aliases]
        for m in mounts:                         # 已有掛載但行情來源目前不在名單上的帳戶也要能看到
            acc_id = m["account"]
            if acc_id not in seen and acc_id not in aliases:
                seen.add(acc_id)
                ws = m.get("workstation")
                out.append({"id": acc_id, "server": m.get("server"), "workstation": ws,
                            "workstation_label": WORKSTATION_LABELS.get(ws, "未登記的工作站"),
                            "state": "unknown", "state_label": "目前沒有這個終端的行情", "known": False})
        counts = {}
        for m in mounts:
            target = aliases.get(m["account"], m["account"])
            counts[target] = counts.get(target, 0) + 1
        for a in out:
            a["n_mounts"] = counts.get(a["id"], 0)
        return out, aliases

    def accounts(self) -> list[dict]:
        return self._accounts_with_aliases()[0]

    def _account(self, account_id, accounts) -> dict:
        if not isinstance(account_id, str):
            raise ApiError(400, "請先選擇真倉終端")
        acc = next((a for a in accounts if a["id"] == account_id and a["known"]), None)
        if acc is None:
            raise ApiError(400, "請選擇可掛載的真倉終端")
        if not is_real_server(acc.get("server")):            # accounts() 已過濾；再判一次，防日後改動漏掉
            raise ApiError(400, "請選擇可掛載的真倉終端")
        return acc

    # ── 資格 ────────────────────────────────────────────
    def _row(self, code: str) -> dict:
        d = self.console.strategy_dir(code)                 # 代號不合／不存在 ⟹ ApiError 400/404
        return self.console._read_strategy(d, {}, lint_mode="skip")

    def eligibility(self, code: str, *, pipelines=None, tradable=None, aliases=None) -> dict:
        pipelines = self._pipelines() if pipelines is None else pipelines
        tradable = self._tradable() if tradable is None else tradable
        out = judge(self._row(code), pipelines, tradable, **self._judge_kw)
        if aliases is None:
            _, aliases = self._accounts_with_aliases()
        out["mounted_on"] = [{"id": m["id"], "account": aliases.get(m["account"], m["account"]),
                              "state": m["state"], "version": m["version"]}
                             for m in self.store.list() if m["strategy"] == code]
        return out

    def strategy_view(self, code: str) -> tuple[int, dict]:
        accounts, aliases = self._accounts_with_aliases()
        out = self.eligibility(code, aliases=aliases)
        out["accounts"] = accounts
        return 200, out

    def overview(self, account: str | None = None) -> tuple[int, dict]:
        pipelines, tradable = self._pipelines(), self._tradable()
        accounts, aliases = self._accounts_with_aliases()
        match_accounts = None if account is None else ({account} | {k for k, v in aliases.items() if v == account})
        all_mounts = self.store.list()
        selected_mounts = all_mounts if match_accounts is None else [m for m in all_mounts if m["account"] in match_accounts]
        mounts = []
        for m in selected_mounts:
            try:
                now = judge(self._row(m["strategy"]), pipelines, tradable, **self._judge_kw)
            except ApiError as e:
                now = {"eligible": False, "reasons": [e.message], "version": None}
            drift = now.get("version") != m["version"]
            mounts.append({**m, "eligible_now": now["eligible"] and not drift,
                           "issues": ([f"策略已升到 v{now.get('version')}，掛載的是 v{m['version']}"] if drift
                                      and now.get("version") else []) + now["reasons"]})
        mounted = {(aliases.get(m["account"], m["account"]), m["strategy"]) for m in all_mounts}
        candidates = []
        for code in sorted({p["strategy"] for p in pipelines if p.get("strategy")}):
            try:
                j = judge(self._row(code), pipelines, tradable, **self._judge_kw)
            except ApiError:
                continue
            if j["eligible"]:
                j["mounted"] = account is not None and (account, code) in mounted
                candidates.append(j)
        if match_accounts is None or len(match_accounts) == 1:
            history = self.store.history(account, limit=30)
        else:
            history = [e for e in self.store.history(None, limit=300) if e.get("account") in match_accounts][:30]
        return 200, {"accounts": accounts, "account": account, "mounts": mounts, "candidates": candidates,
                     "history": history, "tradable": sorted(tradable)}

    # ── 寫 ──────────────────────────────────────────────
    def mount(self, body) -> tuple[int, dict]:
        if not isinstance(body, dict):
            raise ApiError(400, "請求格式不對")
        accounts, aliases = self._accounts_with_aliases()
        acc = self._account(body.get("account"), accounts)
        code = body.get("strategy")
        if not isinstance(code, str):
            raise ApiError(400, "請先選擇策略")
        j = self.eligibility(code, aliases=aliases)
        if not j["eligible"]:
            raise ApiError(409, "這個策略還不能掛到真倉：" + "；".join(j["reasons"]))
        try:
            row = self.store.mount(account=acc["id"], server=acc["server"], workstation=acc["workstation"],
                                   strategy=code, version=j["version"], symbol=j["symbol"],
                                   timeframe=j["timeframe"], shadow_pipelines=j["shadow_pipelines"],
                                   alias_accounts={k for k, v in aliases.items() if v == acc["id"]})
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
                j = judge(self._row(m["strategy"]), self._pipelines(), self._tradable(), **self._judge_kw)
                if j["version"] != m["version"]:
                    raise ApiError(409, f"策略已升到 v{j['version']}，請卸下後重新掛載")
                if not j["eligible"]:
                    raise ApiError(409, "這個策略目前不合資格，不能恢復：" + "；".join(j["reasons"]))
                return 200, {"mount": self.store.set_state(mount_id, "active")}
        except MountError as e:
            raise ApiError(e.status, str(e)) from None
        raise ApiError(404, "沒有這個操作")
