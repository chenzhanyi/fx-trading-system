"""每日 UTC 唯讀評估。只出版診斷報告；工作站、金鑰與人工策略包草稿匣均不接受此報告。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import logging
import os
import re
import threading
from pathlib import Path

import yaml

from ..edge.outbox import atomic_write_json
from ..edge.package import WORKSTATION_RE, validate_manifest
from ..screen.v2_rules import load_rules
from ..shadow.edge_apply import edge_data_dir, read_registry
from ..shadow.readonly import pipeline_ids, utc_stamp
from ..shadow.runner import journal_root, load_closures
from ..web.live_mounts import tradable_symbols
from .preview_draft import _events, _read, active_baseline, digest, trial_draft
from .preview_evidence import account_members, candidate_checks, check, inspect_shadow
from .preview_metrics import correlations, number
from .routing import parse_routing

NOTICE = "只供查看，不會下單"
PENDING = "建議值，未裁定"
REPORT_DIR = "auto_real_preview"
DAY_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.json")
LOG = logging.getLogger(__name__)


def reason(exc):
    if isinstance(exc, OSError):
        return "本機還沒有可讀的回傳記錄"
    if isinstance(exc, (KeyError, TypeError, AttributeError)):
        return "記錄不完整，無法核對所需欄位"
    return str(exc)


def load_policy(path):
    p = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(p, dict) or p.get("mode") != "preview_only" or p.get("status") != PENDING:
        raise ValueError("只接受標示未裁定的唯讀試算設定")
    if p["schedule_hour_utc"] != 0 or not isinstance(p["accounts"], list):
        raise ValueError("評估時刻或帳戶名單無效")
    integers = ("retry_minutes", "shadow_days", "closed_trades", "common_days", "exposure_days",
                "max_account_age_seconds", "bootstrap_replicates", "bootstrap_seed", "max_trial_per_account",
                "max_auto_per_account", "minimum_days_between_additions")
    if any(type(p[k]) is not int or p[k] < 1 for k in integers):
        raise ValueError("評估的樣本數、時間或名額設定無效")
    fractions = ("second_mean_fraction", "second_round_confidence", "max_portfolio_abs_correlation",
                 "max_member_abs_correlation")
    if (any(not 0 < number(p[k], k) <= 1 for k in fractions) or p["common_days"] < p["exposure_days"]
            or any(number(p[k], k) <= 0 for k in ("max_drawdown_pct", "trial_max_lots", "trial_max_risk_pct"))):
        raise ValueError("風險或相關性設定無效")
    seen = set()
    for a in p["accounts"]:
        ws, server, login = a["workstation"], a["server"], a["login"]
        if (not WORKSTATION_RE.fullmatch(ws) or not server or type(login) is not int or login <= 0
                or (ws, server, login) in seen or not isinstance(a["strategies"], list)
                or not isinstance(a["risk_weights"], dict)):
            raise ValueError("試算帳戶的工作站、帳號、允許策略或組合權重無效")
        seen.add((ws, server, login))
    return p


def latest_report(data_dir):
    directory = Path(data_dir) / REPORT_DIR
    files = sorted(p for p in directory.glob("*.json") if DAY_FILE.fullmatch(p.name))
    default = {"mode": "preview_only", "notice": NOTICE, "policy_status": PENDING, "candidates": [],
               "errors": [], "cutoff": None}
    if not files:
        return default
    try:
        report = _read(files[-1])
        if report["mode"] != "preview_only" or not isinstance(report["candidates"], list):
            raise ValueError
        return report
    except (OSError, KeyError, TypeError, ValueError):
        return {**default, "errors": ["最近的評估記錄不完整，等待重評"]}


def _account_list(ws, policy, edge):
    rows = {(a["server"], a["login"]): a for a in policy["accounts"] if a["workstation"] == ws}
    if ws:
        for path in (edge / ws / "gateway" / "accounts").glob("*.json"):
            a = _read(path)
            if a.get("workstation") == ws and a.get("trade_mode") == "real" and a.get("server") and type(a.get("login")) is int:
                rows.setdefault((a["server"], a["login"]), {"workstation": ws, "login": a["login"], "server": a["server"]})
    return list(rows.values()) or [{"workstation": ws, "server": None, "login": None}]


def _new_entry(root, packages, cfg, checks):
    _, routes, _, _, probe, base_lots = parse_routing(yaml.safe_load((root / "config/live_routing.yaml").read_bytes()))
    sid = f"{cfg['strategy']}:v{cfg['version']}"
    route = routes.get(cfg["id"])
    if route and route.strategy_id != sid:
        raise ValueError("既有路由對應其他策略版本")
    used = {m: ("", "") for m in probe}
    used.update({r.magic: (r.pipeline, r.strategy_id) for r in routes.values()})
    for path in packages.glob("*/pkg-*.json"):
        p = validate_manifest(_read(path))
        for item in p["entries"] + p["retiring"]:
            identity = (item["pipeline"], item["strategy_id"])
            if used.setdefault(item["magic"], identity) != identity:
                raise ValueError("歷史包與登記表的下單編號不一致")
    identity = (cfg["id"], sid)
    old = [m for m, owner in used.items() if owner == identity]
    if len(old) > 1:
        raise ValueError("此管道的歷史下單編號不唯一")
    # 沿用已公布的總台自動配號區間。這裏只是提出號碼，沒有寫入包或佔號。
    magic = old[0] if old else next((m for m in range(20263001, 20264000) if m not in used), None)
    if magic is None:
        raise ValueError("沒有可用的新下單編號")
    return {**{k: cfg[k] for k in ("strategy", "version", "symbol", "timeframe", "code_sha256", "sheet_sha256")},
            "strategy_id": sid, "pipeline": cfg["id"], "magic": magic, "mode": "paper", "special": None,
            "eligibility": {("passed" if c["key"] == "screen" else c["key"]): c["passed"] for c in checks
                            if c["key"] in {"frozen", "screen", "holdout", "shadow", "symbol"}},
            "sizing": route.sizing if route else "risk", "base_lots": route.base_lots if route else base_lots,
            "priority": route.priority if route else 100, "max_lots": route.max_lots if route else None,
            "max_drawdown_pct": route.max_drawdown_pct if route else None}


def _active_history(ws, fingerprint, cutoff, packages, edge):
    """Follow actual activations, including returns to a previously seen version."""
    known, history = set(), []
    previous, current_sha = 0, None
    for ev in _events(edge / ws / "packages/events.jsonl"):
        if ev.get("event") != "active":
            continue
        v = ev["version"]
        if type(v) is not int or v < 1:
            raise ValueError("生效包版本不合法")
        m = validate_manifest(_read(packages / ws / f"pkg-{v}.json"))
        current_sha = digest(m)
        if (m["version"] != v or m["workstation"] != ws or current_sha != ev["package_sha256"]
                or ev["workstation"] != ws or utc_stamp(ev["at"]) > cutoff
                or (v not in known and m["prev_version"] != previous)):
            raise ValueError("缺少已核實的完整生效包歷史")
        known.add(v)
        previous = v
        history.append(m)
    if current_sha != fingerprint:
        raise ValueError("歷史與生效包不符")
    return history


def _quota(account, members, fingerprint, cutoff, policy, packages, edge):
    # 一期沒有自動簽發。完整生效歷史如從未有綁到本帳號且具單策略限額的執行條目，可證實自動名額為零。
    # 只有遇到可能的試行／正常條目，才需要基準包綁定的分類資料，不能把人工與自動憑空分開。
    reviewed = account.get("allocations")
    if reviewed is None:
        ws = account["workstation"]
        for m in _active_history(ws, fingerprint, cutoff, packages, edge):
            for e in m["entries"]:
                binding = e.get("account_binding") or {}
                if (e["mode"] == "exec" and e.get("entry_cap") and binding.get("server") == account["server"]
                        and account["login"] in binding.get("logins", [])):
                    raise ValueError("需核對既有條目的試行來源及最近新增日期")
        return {"trial": 0, "automatic": 0, "days_since_addition": None}, True
    stages = reviewed["stages"]
    if (reviewed["base_sha256"] != fingerprint or set(stages) != set(members)
            or utc_stamp(reviewed["as_of"]) > cutoff or set(stages.values()) - {"manual", "trial", "normal"}):
        raise ValueError("已核准的名額記錄與生效組合不符")
    last = reviewed["last_addition"]
    elapsed = None if last is None else (cutoff - utc_stamp(last)).days
    trial, normal = list(stages.values()).count("trial"), list(stages.values()).count("normal")
    if last is None and trial + normal > 0:
        raise ValueError("缺少上一次自動新增的日期")
    return ({"trial": trial, "automatic": trial + normal, "days_since_addition": elapsed},
            trial < policy["max_trial_per_account"] and trial + normal < policy["max_auto_per_account"]
            and (elapsed is None or elapsed >= policy["minimum_days_between_additions"]))


def _compare_account(account, base, fingerprint, members, summary, cutoff, policy, shadows, sh, *, packages, edge):
    cfg = sh["cfg"]
    if cfg["id"] in members.values():
        raise ValueError("候選已屬於這個帳號的實盤組合")
    weights = account.get("risk_weights", {})
    histories, history = {}, None
    for sid, pipe in members.items():
        peer = shadows.get(pipe)
        if (not peer or not peer.get("reconciled") or peer.get("workstation") != account["workstation"]
                or f"{peer['cfg']['strategy']}:v{peer['cfg']['version']}" != sid
                or peer["cfg"]["deps_sha256"] != base["engine_deps_sha256"]):
            raise ValueError("組合成員欠缺同時段、同版本的實時影子對帳")
        signed = next((e for e in base["entries"] if e["strategy_id"] == sid), None)
        if not signed:
            # A retiring entry has no strategy hash. Require an unbroken
            # history back to the last active entry with the same identity.
            retired = next((e for e in base["retiring"] if e["strategy_id"] == sid and e["pipeline"] == pipe), None)
            if not retired:
                raise ValueError("找不到仍持倉的退役條目")
            if history is None:
                history = _active_history(account["workstation"], fingerprint, cutoff, packages, edge)
            for prior in reversed(history[:-1]):
                if retired in prior["retiring"]:
                    continue
                signed = next((e for e in prior["entries"] if all(e[k] == retired[k]
                               for k in ("strategy_id", "pipeline", "magic"))), None)
                if prior["engine_deps_sha256"] != peer["cfg"]["deps_sha256"]:
                    raise ValueError("退役前的引擎指紋不同")
                break
        if (not signed or signed["pipeline"] != pipe or any(signed[k] != peer["cfg"].get(k)
                for k in ("code_sha256", "sheet_sha256", "symbol", "timeframe"))):
            raise ValueError("組合成員與包內固定的策略指紋不同")
        histories[sid] = peer["daily"]
    actual = None
    if summary.get("daily_returns") is not None:
        daily = summary["daily_returns"]
        if (daily.get("complete") is not True or daily.get("base_sha256") != fingerprint
                or any(daily.get(k) != account[k] for k in ("workstation", "server", "login"))
                or utc_stamp(daily["end_exclusive"]) != cutoff.normalize()):
            raise ValueError("實盤日報的帳戶、版本、截點或完整性不足")
        actual = {k: daily[k] for k in ("portfolio", "members")}
    result = correlations(sh["daily"], histories, weights, days=policy["common_days"],
                          exposure_days=policy["exposure_days"], actual=actual) if sh["reconciled"] else None
    return result


def evaluate(root, settings, policy, cutoff):
    root, cutoff = Path(root), utc_stamp(cutoff)
    data = root / settings.get("data_dir", "data")
    shadow, edge = journal_root(settings), edge_data_dir(settings)
    packages = Path(os.environ.get("FX_PACKAGES_DIR") or data / "packages")
    registry = read_registry(shadow)
    closures = load_closures((settings.get("shadow") or {}).get("closures", []))
    rules = load_rules(root / "config/screen_v2.yaml").config["second_round"]["shadow"]
    tradable = tradable_symbols(root)
    report = {"mode": "preview_only", "notice": NOTICE, "policy_status": PENDING, "policy_sha256": digest(policy),
              "slot": cutoff.date().isoformat(), "cutoff": cutoff.isoformat(), "candidates": [], "errors": []}
    shadows = {}
    failures = {}
    for pipe in sorted(set(pipeline_ids(shadow)) | set(registry)):
        try:
            sh = inspect_shadow(shadow, pipe, cutoff, closures)
            where = registry.get(pipe) or {}
            sh["workstation"] = where.get("host") if where.get("phase") == "edge" and utc_stamp(where["since"]) <= cutoff else None
            shadows[pipe] = sh
        except Exception as exc:
            failures[pipe] = reason(exc)
    for pipe, sh in shadows.items():
        ws = sh["workstation"]
        try:
            checks, evidence = candidate_checks(sh, root, settings, policy, rules, tradable, cutoff)
            accounts = _account_list(ws, policy, edge)
        except Exception as exc:
            failures[pipe] = reason(exc)
            continue
        for a in accounts:
            row = _candidate_report(root, packages, edge, cutoff, policy, shadows, sh, a, checks, evidence)
            report["candidates"].append(row)
    for pipe, message in failures.items():
        sh = shadows.get(pipe) or {}
        cfg = sh.get("cfg", {})
        report["candidates"].append({"pipeline": pipe, "strategy": cfg.get("strategy", "版本待核"),
            "workstation": (registry.get(pipe) or {}).get("host"), "passed": False, "draft": None, "evidence": {},
            "request_id": digest([report["slot"], pipe, report["policy_sha256"]]),
            "checks": [check("evidence", "候選身分及完整證據", None, "同版資料齊備後逐項核對",
                             "凍結、家族與影子記錄", False, message)]})
    return report


def _candidate_report(root, packages, edge, cutoff, policy, shadows, sh, account, original_checks, evidence):
    cfg = sh["cfg"]
    pipe, sid = cfg["id"], f"{cfg['strategy']}:v{cfg['version']}"
    ws, server, login = (account[k] for k in ("workstation", "server", "login"))
    identified = {k: account[k] for k in ("workstation", "server", "login")}
    checks = list(original_checks)
    checks.append(check("allowlist", "帳戶與策略名單", sid if sid in account.get("strategies", []) else None,
                        "指定工作站、伺服器、帳戶與策略版本", "試算設定的帳戶名單", sid in account.get("strategies", [])))
    base = state = fingerprint = baseline_error = portfolio_error = None
    members = correlation = sequence = quota = draft = quota_error = draft_error = account_error = None
    quota_ok = False
    if ws:
        try:
            base, state, fingerprint = active_baseline(packages, edge, ws, cutoff)
        except (OSError, KeyError, ValueError, TypeError) as exc:
            baseline_error = reason(exc)
    checks.append(check("baseline", "生效包與工作站回執", fingerprint, "版本與內容一致，沒有其他待辦",
                        "總台整包、工作站回執與人工草稿", base is not None, baseline_error))
    if base is not None and server and login:
        try:
            members, summary = account_members(edge, account, base, state, cutoff, policy["max_account_age_seconds"])
            sequence = summary["seq"]
        except (OSError, KeyError, TypeError, ValueError) as exc:
            account_error = reason(exc)
        if members is not None:
            try:
                correlation = _compare_account(account, base, fingerprint, members, summary, cutoff, policy, shadows, sh,
                                               packages=packages, edge=edge)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                portfolio_error = reason(exc)
            try:
                quota, quota_ok = _quota(account, members, fingerprint, cutoff, policy, packages, edge)
            except (OSError, KeyError, ValueError, TypeError) as exc:
                quota_error = reason(exc)
        try:
            entry = None if any(e["pipeline"] == pipe for e in base["entries"]) else _new_entry(root, packages, cfg, checks)
            draft = trial_draft(base, fingerprint, cfg, server=server, login=login, lots=policy["trial_max_lots"],
                                risk_pct=policy["trial_max_risk_pct"], new_entry=entry)
            # 評估期間若有人改草稿／回執或基準，不發布先前試算。
            _, _, checked = active_baseline(packages, edge, ws, cutoff)
            if checked != fingerprint:
                raise ValueError("基準已變更，等待重評")
        except (OSError, KeyError, ValueError, TypeError) as exc:
            draft, draft_error = None, reason(exc)
    p = correlation["portfolio"] if correlation else None
    m = max(correlation["members"].values()) if correlation else None
    checks += [
        check("account", "帳號與實單核對", sequence, f"同一美元帳戶、{policy['max_account_age_seconds']} 秒內、無未明風險",
              "逐帳號摘要、登入回報與指令事件", sequence is not None, account_error),
        check("quota", "試算名額", quota, f"試行 < {policy['max_trial_per_account']}、自動 < {policy['max_auto_per_account']}、距前次 ≥ {policy['minimum_days_between_additions']} 日",
              "同一帳戶的生效包歷史與名額記錄", quota_ok, quota_error),
        check("common_days", "共同交易日及暴露日", {"共同日數": correlation["days"], "各條暴露日數": correlation["exposure_days"]}
              if correlation else None,
              f"{policy['common_days']} 個共同日，每條至少 {policy['exposure_days']} 個暴露日", "同版影子逐日權益與核准風險權重",
              correlation is not None, portfolio_error),
        check("portfolio_corr", "對組合絕對相關", p, f"≤ {policy['max_portfolio_abs_correlation']:g}", "共同 UTC 交易日加權組合",
              p is not None and p <= policy["max_portfolio_abs_correlation"], portfolio_error),
        check("member_corr", "對每條策略絕對相關", correlation["members"] if correlation else None,
              f"每條 ≤ {policy['max_member_abs_correlation']:g}", "共同 UTC 交易日逐條比較",
              m is not None and m <= policy["max_member_abs_correlation"], portfolio_error),
        check("draft", "單條試行草稿", bool(draft), "只改目標且整包不需特批", "生效整包的逐欄比對",
              draft is not None and not draft["other_special"], draft_error)]
    identity = {"date": cutoff.date().isoformat(), **identified, "pipeline": pipe, "strategy": sid,
                "program": cfg.get("code_sha256"), "base": fingerprint, "policy": digest(policy)}
    return {**identified, "strategy": sid, "pipeline": pipe, "symbol": cfg.get("symbol"),
            "request_id": digest(identity), "checks": checks, "passed": all(c["passed"] for c in checks),
            "evidence": {**evidence, "account_seq": sequence, "members": members, "correlation": correlation,
                         "risk_sha256": digest(base["risk"]) if base else None}, "draft": draft}


def run_due(root, settings, *, now=None):
    """服務重啟或雙重觸發以日檔及檔鎖去重。缺證當日按設定間隔重算，每次重算固定單一 UTC 截點。"""
    root = Path(root)
    policy = load_policy(root / "config/auto_real_preview.yaml")
    instant = utc_stamp(now or datetime.now(timezone.utc))
    directory = root / settings.get("data_dir", "data") / REPORT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    day_file = directory / (instant.date().isoformat() + ".json")
    with (directory / "evaluation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        prior = {}
        if day_file.exists():
            try:
                prior = _read(day_file)
            except (ValueError, OSError):
                pass
        if prior and prior.get("policy_sha256") == digest(policy):
            if (not prior.get("needs_evidence") or
                    (instant - utc_stamp(prior["cutoff"])).total_seconds() < policy["retry_minutes"] * 60):
                return prior
        try:
            report = evaluate(root, settings, policy, instant)
        except Exception as exc:
            report = {"mode": "preview_only", "notice": NOTICE, "policy_status": PENDING, "policy_sha256": digest(policy),
                      "slot": instant.date().isoformat(), "cutoff": instant.isoformat(), "candidates": [],
                      "errors": [f"評估證據讀取失敗（{exc}）"]}
        report["needs_evidence"] = bool(report["errors"] or not report["candidates"] or
            any(c["value"] is None or (c["key"] == "draft" and not c["value"])
                for row in report["candidates"] for c in row["checks"]))
        report["attempt"] = prior.get("attempt", 0) + 1
        atomic_write_json(day_file, report)
        return report


@contextmanager
def daily_worker(root, settings):
    """沿用組合巡檢程序的生命週期，個別執行緒不阻塞既有風控觀察與人工護欄。"""
    if not (Path(root) / "config/auto_real_preview.yaml").is_file():
        yield
        return
    stop = threading.Event()

    def observe():
        while not stop.is_set():
            try:
                run_due(root, settings)
            except Exception:
                LOG.exception("每日唯讀評估暫時無法出版")
            stop.wait(60)

    worker = threading.Thread(target=observe, daemon=True, name="real-preview-daily")
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=2)
