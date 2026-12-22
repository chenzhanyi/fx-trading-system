"""python -m fx strategy freeze，以及回測時記錄的凍結狀態。

凍結.json：
  {"code": 代號, "current": 最近一次凍結, "history": [每次凍結，舊的在前]}
  每次凍結記：version、date、frozen_at、sheet_sha256（規則單指紋，見 sheet.normalized_text）、
  code_sha256（strategy.py 原始字節）、rule_ids（當時規則單上用過的全部編號）、verify_time。
  可選 deps_confirmed：凍結之後系統代碼改過、verify 在凍結時的區間上確認成交逐筆不變時記下
  {deps, verify_time, trades_sha256, changed}；之後「系統代碼改過」的比較以它為準。版本與凍結指紋不動。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .sheet import (CODE_NAME, SHEET_NAME, file_sha256, normalized_text, parse, set_status_and_freeze_log,
                    param_range, sheet_sha256)
from ..screen.v2_lineage import default_family_id
from .sizing import verification_sizing_issue

FREEZE_NAME = "凍結.json"
VERIFY_NAME = "校驗記錄.json"
_READ_VERIFY = object()


class FreezeRefused(Exception):
    pass


# 凍結指紋只蓋規則單和 strategy.py。策略的成交還依賴下面這些系統代碼；凍結時記下它們的指紋，
# 並記下校驗區間上的成交指紋，之後「依賴變了」至少看得見（lint 警告、verify 對照成交）。
DEP_FILES = ["src/fx/indicators.py", "src/fx/backtest/strategy.py", "src/fx/backtest/engine.py",
             "src/fx/backtest/gate.py", "src/fx/backtest/costs.py", "src/fx/data/resample.py"]
SIMULATION_FILE = "src/fx/backtest/simulation.py"


def deps_sha256() -> dict:
    from ..data.config import ROOT
    files = {f: file_sha256(ROOT / f) for f in DEP_FILES}
    combined = hashlib.sha256("".join(f"{k}={v}\n" for k, v in files.items()).encode()).hexdigest()
    return {"files": files, "combined": combined}


def verification_deps_sha256() -> dict:
    """回測多一層模擬結算規則。保留工作站、影子與執行包共用的撮合引擎 combined。"""
    from ..data.config import ROOT
    return {**deps_sha256(), "simulation_sha256": file_sha256(ROOT / SIMULATION_FILE)}


def simulation_unverified(deps: dict | None) -> bool:
    """舊版只記錄了引擎指紋。提示在原區間重驗，不能推定既有成交已改變。"""
    return bool(isinstance(deps, dict) and deps.get("files") and "simulation_sha256" not in deps)


def changed_deps(old: dict | None, new: dict | None = None) -> list[str]:
    """凍結時記的依賴指紋與現在相比，改過的文件；舊凍結記錄沒有這一項 ⟹ 空列表（無從比較）。"""
    if not old or "files" not in old:
        return []
    simulation_recorded = "simulation_sha256" in old
    new = new or (verification_deps_sha256() if simulation_recorded else deps_sha256())
    changed = [f for f in set(old["files"]) | set(new["files"])
               if old["files"].get(f) != new["files"].get(f)]
    if simulation_recorded and old["simulation_sha256"] != new.get("simulation_sha256"):
        changed.append(SIMULATION_FILE)
    return sorted(changed)


def effective_deps(cur: dict | None) -> dict | None:
    """「系統代碼改過沒有」的比較基準：最近一次確認過的指紋，沒有就用凍結時的。"""
    cur = cur or {}
    conf = cur.get("deps_confirmed") or {}
    return conf.get("deps") or cur.get("deps")


def confirm_deps(code_dir: Path, verify_record: dict, *, changed: list[str]) -> None:
    """verify 全部通過且成交與凍結時逐筆相同：把現在的系統代碼指紋記為已確認（只動 凍結.json 的這一項）。"""
    p = Path(code_dir) / FREEZE_NAME
    fz = json.loads(p.read_text(encoding="utf-8"))
    cur = fz["current"]
    if verify_record.get("trades_sha256") != cur.get("trades_sha256"):
        raise RuntimeError("內部錯誤：成交指紋與凍結時不同，不能確認系統代碼指紋")
    conf = {"deps": verify_record["deps"], "verify_time": verify_record["time"],
            "trades_sha256": verify_record["trades_sha256"], "changed": list(changed)}
    cur["deps_confirmed"] = conf
    hist = fz.get("history") or []
    if hist and hist[-1].get("version") == cur.get("version") and hist[-1].get("code_sha256") == cur.get("code_sha256"):
        hist[-1]["deps_confirmed"] = conf
    p.write_text(json.dumps(fz, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def same_range(a: dict | None, b: dict | None) -> bool:
    return bool(a and b) and a.get("start") == b.get("start") and a.get("end") == b.get("end")


def trades_conflict(cur: dict, verification: dict | None) -> bool:
    """只有同一份規則、實現和校驗區間的成交才可相互否定。"""
    return bool(verification and cur.get("trades_sha256") and verification.get("trades_sha256")
                and all(verification.get(k) == cur.get(k) for k in ("sheet_sha256", "code_sha256"))
                and same_range(verification.get("data_range"), cur.get("data_range"))
                and verification["trades_sha256"] != cur["trades_sha256"])


def read_freeze(code_dir: Path) -> dict | None:
    p = Path(code_dir) / FREEZE_NAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {"corrupt": True}


def read_verify(code_dir: Path) -> dict | None:
    p = Path(code_dir) / VERIFY_NAME
    if not p.is_file():
        return None
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        return rec if isinstance(rec, dict) else None
    except ValueError:
        return None


def current_hashes(code_dir: Path) -> tuple[str | None, str | None]:
    code_dir = Path(code_dir)
    s = code_dir / SHEET_NAME
    c = code_dir / CODE_NAME
    return (sheet_sha256(s) if s.is_file() else None, file_sha256(c) if c.is_file() else None)


def freeze_status(code_dir: Path) -> dict:
    """回測時寫進 params.json 的凍結狀態。status：frozen / unfrozen / mismatch。"""
    sh, cs = current_hashes(code_dir)
    fz = read_freeze(code_dir)
    cur = (fz or {}).get("current")
    out = {"sheet_sha256": sh, "code_sha256": cs}
    if not cur:
        return {"status": "unfrozen", "label": "未凍結", "version": None, **out}
    v = cur.get("version")
    if cur.get("sheet_sha256") == sh and cur.get("code_sha256") == cs:
        deps = effective_deps(cur)
        dc = changed_deps(deps)
        label = f"已凍結 v{v}" + ("（凍結後系統代碼改過，成交待 verify 確認）" if dc else "")
        if simulation_unverified(deps):
            out["simulation_unverified"] = True
            if trades_conflict(cur, read_verify(code_dir)):
                # 同區間已重驗且成交真的不同，不能再以舊版缺少證據為由放行。
                out["trades_conflict"] = True
                dc.append(SIMULATION_FILE)
                label = f"已凍結 v{v}（重驗成交與凍結時不同，須升版）"
            elif not dc:
                label += "（回測結算規則待重驗）"
        return {"status": "frozen", "label": label, "version": v, "deps_changed": dc, **out}
    return {"status": "mismatch", "label": f"與凍結版本 v{v} 不一致", "version": v, **out}


def freeze_eligibility(code_dir: Path, *, lint_report=None, _verify_record=_READ_VERIFY) -> dict:
    """Describe the same ordinary guards enforced by freeze(), without writing files."""
    from .lint import lint
    from ..genflow import state as gen_state

    code_dir = Path(code_dir)
    reasons = []
    managed_state = None
    state_path = code_dir / gen_state.STATE_NAME
    if state_path.exists() or state_path.is_symlink():
        if state_path.is_symlink() or not state_path.is_file():
            reasons.append("流程狀態檔不是一般檔案，不能確認抽查結論")
        else:
            managed_state = gen_state.read(code_dir)
            if managed_state is None:
                reasons.append("流程狀態檔無法讀取，不能確認抽查結論")
            elif (issue := gen_state.review_freeze_issue(managed_state)):
                reasons.append(issue)
    rep = lint_report or lint(code_dir)
    if rep.errors:
        reasons.append(f"lint 有 {len(rep.errors)} 個錯誤，先運行 python -m fx strategy lint {code_dir.name} 改掉")
    if rep.open_questions:
        reasons.append("未決問題還沒清空：" + "、".join(rep.open_questions))
    if not rep.has_code:
        reasons.append("還沒有 strategy.py")
    sh, cs = rep.sheet_sha256, rep.code_sha256
    vr = read_verify(code_dir) if _verify_record is _READ_VERIFY else _verify_record
    if vr is None:
        reasons.append(f"沒有校驗記錄，先運行 python -m fx strategy verify {code_dir.name}")
    else:
        if vr.get("sheet_sha256") != sh or vr.get("code_sha256") != cs:
            reasons.append("校驗記錄對應的不是當前的規則單和 strategy.py（之後改過），請重新 verify")
        if not vr.get("passed"):
            bad = [c["name"] for c in vr.get("checks", []) if not c.get("passed")]
            reasons.append("校驗記錄沒有全部通過" + (f"：{'、'.join(bad)}" if bad else ""))
        elif isinstance(deps := vr.get("deps"), dict) and (simulation_unverified(deps) or changed_deps(deps)):
            reasons.append("校驗尚未確認目前的回測規則，請先重新 verify")
    fz = read_freeze(code_dir) or {}
    if fz.get("corrupt"):
        reasons.append(f"{FREEZE_NAME} 讀不出來，請人工檢查")
        fz = {}
    cur = fz.get("current")
    if cur and cur.get("sheet_sha256") == sh and cur.get("code_sha256") == cs:
        reasons.append(f"已經凍結為 v{cur.get('version')}，文件沒有改動，不需要重複凍結")
    elif cur and rep.version is not None and rep.version <= int(cur.get("version") or 0):
        reasons.append(f"已凍結過 v{cur.get('version')}；改動後要先把版本號加一")
    if not reasons:
        records = [vr, managed_state.get("verify")] if managed_state is not None else [vr]
        for record in records:
            if issue := verification_sizing_issue(code_dir, record):
                reasons.append(issue)
                break
    return {"eligible": not reasons, "reasons": reasons, "version": rep.version,
            "sheet_sha256": sh, "code_sha256": cs}


def freeze(code_dir: Path, *, lint_report=None, today: str | None = None) -> dict:
    """條件都滿足就寫凍結.json 並更新規則單的狀態與凍結記錄；否則拋 FreezeRefused（列出全部原因）。"""
    from .lint import lint

    code_dir = Path(code_dir)
    rep = lint_report or lint(code_dir)
    vr = read_verify(code_dir)
    eligibility = freeze_eligibility(code_dir, lint_report=rep, _verify_record=vr)
    reasons = eligibility["reasons"]
    sh, cs = rep.sheet_sha256, rep.code_sha256
    fz = read_freeze(code_dir) or {}
    if fz.get("corrupt"):
        fz = {}
    cur = fz.get("current")
    if reasons:
        raise FreezeRefused(reasons)

    sheet = parse(code_dir / SHEET_NAME)
    now = datetime.now(timezone.utc)
    rec = {"version": rep.version, "date": today or now.date().isoformat(),
           "frozen_at": now.isoformat(timespec="microseconds"), "sheet_sha256": sh, "code_sha256": cs,
           "rule_ids": sorted({r.id for r in sheet.rules} | {q.id for q in sheet.questions}
                              | {r.key for r in sheet.rulings}),
           "verify_time": vr.get("time"),
           # 依賴與成交指紋：見 DEP_FILES 上方說明
           "deps": vr.get("deps"), "trades_sha256": vr.get("trades_sha256"),
           "data_range": vr.get("data_range")}
    if "verification_sizing" in vr:
        rec["verification_sizing"] = vr["verification_sizing"]
    source_code = (code_dir / CODE_NAME).read_text(encoding="utf-8")
    has_cot_declaration = "COT_REQUIREMENTS" in source_code
    has_cot_access = ".cot." in source_code or "ctx.cot" in source_code
    from ..genflow import state as gen_state
    intake_state = gen_state.read(code_dir) or {}
    intake_capture = intake_state.get("source_capture") or {}
    intake_origin = intake_state.get("origin") or {}
    intake_binding = intake_capture.get("cot_binding") or intake_origin.get("cot_binding")
    if intake_binding is not None and not (has_cot_declaration or has_cot_access):
        raise FreezeRefused(["收件來源已核准 COT，但 strategy.py 沒宣告或使用 COT；拒絕以略過外部條件凍結"])
    if has_cot_declaration or has_cot_access or intake_binding is not None:
        try:
            from ..strategies.loader import load_module
            from ..data.cot_context import normalize_requirements, validate_cot_evidence
            from ..inbox.cot_eligibility import verify_binding, verify_source_binding
            binding = intake_binding
            strategy = load_module(code_dir).Strategy
            declarations = getattr(strategy, "COT_REQUIREMENTS", None)
            if declarations is None:
                raise FreezeRefused(["strategy.py 使用 COT，但沒有宣告 COT_REQUIREMENTS"])
            if (not isinstance(binding, dict) or not verify_binding(binding)
                    or not verify_source_binding(code_dir, binding)):
                raise FreezeRefused(["策略要求 COT，但沒有目前程式核准的來源逐鍵資料綁定"])
            declared = [dict(item) for item in normalize_requirements(declarations)]
            approved = [dict(item) for item in normalize_requirements(binding.get("requirements"))]
            canonical = lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True,
                                                  separators=(",", ":"), allow_nan=False)
            if canonical(declared) != canonical(approved):
                raise FreezeRefused(["strategy.py 的 COT_REQUIREMENTS 與來源逐鍵核准契約不同"])
            if not validate_cot_evidence(vr.get("cot_evidence"), binding):
                raise FreezeRefused(["校驗沒有有效且逐決策使用全部核准 COT 的證據"])
            rec["cot_binding"] = binding
            rec["cot_verify_evidence_sha256"] = vr["cot_evidence"]["evidence_sha256"]
        except FreezeRefused:
            raise
        except Exception as exc:
            raise FreezeRefused([f"COT 凍結契約核驗失敗：{exc}"]) from None
    v2 = _build_v2_provenance(code_dir, sheet, sh, cs)
    if isinstance(cur, dict) and "screen_v2" not in cur:
        from ..screen.legacy_review import successor_metadata
        from ..screen.v2_lineage import LineageError
        try:
            v2 = successor_metadata(code_dir, fz, v2, sheet.info_value("品種"))
        except (LineageError, OSError, ValueError) as exc:
            raise FreezeRefused([str(exc)]) from exc
    if v2 is None and isinstance(cur, dict):
        # An already registered v2 lineage may not silently lose its provenance
        # on a later freeze and thereby fall back to the legacy holdout path.
        from ..data import config as data_config
        ledger_value = (data_config.settings().get("screen_v2") or {}).get("family_ledger")
        ledger_path = Path(ledger_value) if isinstance(ledger_value, str) and ledger_value.strip() else None
        if ledger_path is not None and not ledger_path.is_absolute():
            ledger_path = data_config.ROOT / ledger_path
        if ledger_path is not None and ledger_path.is_file():
            from ..screen.v2_lineage import LineageLedger
            ledger = LineageLedger(ledger_path)
            registered = bool(ledger.symbols_for_strategy_code(code_dir.name))
            old_meta = cur.get("screen_v2")
            if isinstance(old_meta, dict) and old_meta.get("family_id"):
                registered = registered or bool(ledger.symbols_for_family(old_meta["family_id"]))
            if registered:
                raise FreezeRefused(["此策略已屬於兩輪制家族，但目前生成記錄不足以驗證來源分類；拒絕以legacy方式升版凍結"])
    if v2 is not None:
        rec["screen_v2"] = v2
        # Once this strategy belongs to a durable v2 family, every later frozen
        # version must be backed by a reason declared while the old freeze was clean.
        # First freezes (or ordinary legacy freezes) do not create lineage state here.
        try:
            from ..data import config as data_config
            ledger_value = (data_config.settings().get("screen_v2") or {}).get("family_ledger")
            ledger_path = Path(ledger_value) if isinstance(ledger_value, str) and ledger_value.strip() else None
            if ledger_path is not None and not ledger_path.is_absolute():
                ledger_path = data_config.ROOT / ledger_path
            if ledger_path is not None and ledger_path.is_file():
                from ..screen.v2_lineage import LineageLedger
                ledger = LineageLedger(ledger_path)
                family_symbols = ledger.symbols_for_family(v2["family_id"])
                if family_symbols:
                    from ..screen.v2_upgrade import bind_frozen_version
                    for family_symbol in family_symbols:
                        bind_frozen_version(code_dir, family_symbol, rec, ledger_path=ledger_path)
        except Exception as exc:
            # Upgrade failures are policy failures, not a reason to silently write a
            # v2-tagged freeze without its immutable lineage binding.
            from ..screen.v2_lineage import LineageError
            if isinstance(exc, (LineageError,)):
                raise FreezeRefused([str(exc)]) from exc
            raise
    hist = list(fz.get("history", [])) + [rec]
    out = {"code": code_dir.name, "current": rec, "history": hist}
    log = [f"- v{h['version']}（{h['date']}）凍結。規則單指紋 `{h['sheet_sha256'][:16]}…`，"
           f"strategy.py 指紋 `{h['code_sha256'][:16]}…`，完整值見 {FREEZE_NAME}。" for h in hist]
    p = code_dir / SHEET_NAME
    new_text = set_status_and_freeze_log(p.read_text(encoding="utf-8"), "已凍結", log)
    if hashlib.sha256(normalized_text(new_text).encode("utf-8")).hexdigest() != sh:
        raise RuntimeError("內部錯誤：寫凍結記錄會改變規則單指紋，未寫入任何文件")
    (code_dir / FREEZE_NAME).write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    p.write_text(new_text, encoding="utf-8")
    return rec


def _ai_never_ran(step: dict) -> bool:
    """額度用盡或限流、且 AI 一個 token 都沒讀寫的失敗步驟（沒有產生任何輸出或文件改動）。"""
    if step.get("outcome") not in ("error", "quota") or not step.get("finished"):
        return False
    from ..genflow.claude import QUOTA_RE
    if not QUOTA_RE.search(str(step.get("message") or "")):
        return False
    calls = step.get("calls") or []
    usages = [c.get("usage") or {} for c in calls if isinstance(c, dict)] or [step.get("usage") or {}]
    if any(isinstance(c, dict) and c.get("outcome") == "ok" for c in calls):
        return False
    return all(int(u.get("input_tokens") or 0) == 0 and int(u.get("output_tokens") or 0) == 0 for u in usages)


def _build_v2_provenance(code_dir: Path, sheet, sheet_hash: str, code_hash: str) -> dict | None:
    """Derive v2 provenance from real source/artifact hashes and controlled generation records.

    Old/imported strategies without enough evidence remain ordinary legacy freezes; they are
    never backfilled or guessed into a v2 family.
    """
    from ..data.config import ROOT, path as configured_path
    from ..genflow import state as gen_state

    code_dir = Path(code_dir)
    st = gen_state.read(code_dir)
    param_tuning = []
    for param in sheet.params:
        value_range = param_range(param)
        if value_range is None or value_range[0] != value_range[1]:
            if param.range_raw.strip() != "固定":
                param_tuning.append(param)
    origin = (st or {}).get("origin") or {}
    optimizer_root = configured_path("runs_dir") / "_optimization"
    optimizer_history = _optimization_history(code_dir.name, ROOT, optimizer_root)
    state_optimizer = (st or {}).get("optimization_history")
    if not optimizer_history and state_optimizer:
        optimizer_history = state_optimizer
    if not optimizer_history and isinstance(origin, dict):
        optimizer_history = origin.get("optimization_history") or origin.get("tuning_history")
    steps = (st or {}).get("steps") or []
    step_names = [str(x.get("step", "")) for x in steps if isinstance(x, dict)]
    historical = bool(optimizer_history)
    classification = "B" if param_tuning or historical else None
    if classification is None and st:
        verify = st.get("verify") or {}
        review = st.get("review") or {}
        verdicts = review.get("verdicts") or []
        verify_record = read_verify(code_dir) or {}
        verified_current = (verify_record.get("passed") is True
                            and verify_record.get("sheet_sha256") == sheet_hash
                            and verify_record.get("code_sha256") == code_hash)
        # 2026-11-23 用戶裁定：額度用盡／限流而 AI 根本沒運行（輸入輸出 token 皆 0）的失敗步驟不產生任何改動，
        # 不算「結果驅動的修改」，不計入一次走完的判定；其他失敗照舊使 A 類不成立。
        step_events = [x for x in steps if isinstance(x, dict) and x.get("step") in ("sheet", "ruling", "impl", "verify", "review")
                       and not _ai_never_ran(x)]
        successful = all(x.get("finished") and x.get("outcome") == "ok" for x in step_events)
        required = {"sheet", "impl", "review"} <= set(step_names)
        first_impl = next((i for i, x in enumerate(steps) if isinstance(x, dict) and x.get("step") == "impl"), None)
        sheet_events = [(i, x) for i, x in enumerate(steps) if isinstance(x, dict) and x.get("step") == "sheet"]
        before_results = first_impl is not None and all(i < first_impl for i, _ in sheet_events)
        # On older states without artifact fingerprints, accept only a complete one-way
        # generation where all rulesheet work preceded the first implementation/backtest.
        # New states may also contain later sheet steps when their hashes prove the rules stayed
        # unchanged after implementation results existed.
        after_impl = [(i, x) for i, x in sheet_events if first_impl is not None and i > first_impl]
        if after_impl:
            initial_impl = steps[first_impl].get("artifact_fingerprints") or {}
            original_sheet_hash = initial_impl.get("sheet_sha256")
            original_params_hash = initial_impl.get("params_sha256")
            before_results = bool(original_sheet_hash and original_params_hash) and all(
                (x.get("artifact_fingerprints") or {}).get("sheet_sha256") == original_sheet_hash
                and (x.get("artifact_fingerprints") or {}).get("params_sha256") == original_params_hash
                for _, x in after_impl)
        controlled = (required and successful and before_results and verified_current
                      and verify.get("passed") is True and isinstance(verdicts, list) and verdicts
                      and all(isinstance(v, dict) and v.get("verdict") == "符合" for v in verdicts))
        if controlled:
            classification = "A"
    registered_family = None
    if isinstance(origin, dict) and origin.get("regeneration_source"):
        from ..genflow.flow_support import FlowError
        from ..genflow.regeneration import registered_copy_source
        try:
            target = None if (code_dir / FREEZE_NAME).is_file() else f"{code_dir.name}:v{sheet.version}"
            registered_family = registered_copy_source(code_dir, st, target=target)
        except (FlowError, OSError, ValueError) as exc:
            raise FreezeRefused([str(exc)]) from exc
    if classification is None:
        if registered_family:
            raise FreezeRefused(["重新生成的版本缺少兩輪制分類證據，請核對本版的參數、校驗與抽查紀錄"])
        return None

    refs: list[dict] = []
    def add_ref(path: Path, label: str) -> None:
        if not path.is_file() or path.is_symlink():
            return
        try:
            uri = path.resolve().relative_to(ROOT.resolve()).as_posix()
        except ValueError:
            uri = path.resolve().as_uri()
        refs.append({"uri": f"{label}:{uri}", "sha256": file_sha256(path)})

    add_ref(code_dir / SHEET_NAME, "rule-sheet")
    add_ref(code_dir / CODE_NAME, "strategy")
    add_ref(code_dir / gen_state.STATE_NAME, "generation-state")
    from ..genflow.source_capture import capture_identity, original_idea_reference
    if original := original_idea_reference(code_dir):
        refs.append(original)
    add_ref(code_dir / VERIFY_NAME, "verify-record")
    family_refs = [ref for ref in refs if ref["uri"].startswith("original-idea:")]
    if not refs or not family_refs:
        return None
    evidence: dict = {"references": refs,
                      "basis": "tunable_parameter_ranges_or_matching_optimizer_history" if classification == "B"
                      else "fixed_parameter_controlled_generation_with_passed_verify_and_review_and_no_optimizer_record",
                      "controlled_steps": step_names}
    if classification == "A":
        evidence.update({"fixed_parameters": True, "no_result_driven_edits": True,
                         "optimizer_history": {"matching_batches": [],
                                                "source_root": optimizer_root.resolve().as_uri()},
                         "workflow_audit": {"verify_passed": True, "review_all_passed": True,
                                            "complete_successful_pipeline": True,
                                            "all_rulesheet_work_preceded_first_implementation_or_hash_unchanged_after": True,
                                            "implementation_retries_allowed": True,
                                            "verify_record_matches_current_artifact_hashes": True}})
    else:
        evidence.update({"tunable_parameters": bool(param_tuning), "historical_tuning": bool(historical),
                         "tunable_parameter_names": [p.name for p in param_tuning],
                         "optimizer_history": optimizer_history})
        # 2026-12-08 裁定：參數全固定的舊版轉成可調參數。轉換資訊（含原版是否已看過驗證段）隨這一版的來源證據保存。
        migration = (st or {}).get("tunable_migration")
        if isinstance(migration, dict) and migration.get("sheet_sha256") == sheet_hash \
                and migration.get("code_sha256") == code_hash:
            evidence["a_to_b_migration"] = migration
    explicit_family = (st or {}).get("family_id")
    if not explicit_family and isinstance(origin, dict):
        explicit_family = origin.get("family_id") or origin.get("parent_family_id")
    family_id = explicit_family or default_family_id(code_dir.name)
    if not isinstance(family_id, str) or not family_id.strip():
        return None
    family_evidence = {"references": family_refs,
                       "source_type": "generated_original_idea",
                       "family_id": family_id.strip()}
    if registered_family:
        if registered_family["family_id"] != family_id.strip():
            raise FreezeRefused(["重新生成版本與已登記的家族代號不同，請核對來源"])
        if registered_family["classification"] != classification:
            raise FreezeRefused(["重新生成版本的 A/B 分類與已登記家族不同，請核對本版規則與分類證據"])
        if original_input := capture_identity(st.get("source_capture")):
            evidence["original_input"] = original_input
        family_evidence = registered_family["source_evidence"]
    return {"family_id": family_id.strip(), "classification": classification,
            "family_source_evidence": family_evidence,
            "source_evidence": evidence, "source_evidence_sha256": hashlib.sha256(
                json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}


def _optimization_history(strategy_code: str, root: Path, optimization_root: Path) -> list[dict]:
    """Read optimizer batch identity only; never inspect or use performance values."""
    history = []
    try:
        batch_files = Path(optimization_root).glob("*/batch.json")
    except OSError:
        return []
    for path in sorted(batch_files):
        try:
            raw = path.read_bytes()
            batch = json.loads(raw)
        except (OSError, ValueError):
            continue
        if not isinstance(batch, dict) or batch.get("strategy") != strategy_code:
            continue
        # Keep only provenance fields; in particular, do not read case metrics or selected params.
        history.append({"batch_id": path.parent.name, "version": batch.get("version"),
                        "created": batch.get("created"), "sha256": hashlib.sha256(raw).hexdigest(),
                        "uri": path.resolve().as_uri()})
    return history
