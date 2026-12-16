"""在記憶體中複製已生效的策略包。回傳對照證據；不產生可由打包流程領取的檔案。"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path

from ..edge.package import canonical, validate_manifest
from ..shadow.readonly import utc_stamp
from .preview_metrics import positive


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _read(path):
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("回傳資料格式不完整")
    return value


def _events(path):
    with path.open("rb") as stream:
        for line in stream:
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("事件資料格式不完整")
                yield row


def active_baseline(packages: Path, edge: Path, workstation: str, cutoff) -> tuple[dict, dict, str]:
    """本機整包的原始位元組雜湊、工作站的生效回執、鏡像條目及人工草稿必須對得上。"""
    local, mirror = packages / workstation, edge / workstation / "packages"
    state = _read(mirror / "state.json")
    version = state.get("active_version")
    if (state.get("workstation") != workstation or type(version) is not int or version < 1
            or "staged_version" not in state or state["staged_version"] is not None
            or utc_stamp(state["updated_at"]) > cutoff):
        raise ValueError("基準尚未核實，或工作站有待生效的變更")
    for path in (local / "drafts").glob("*.json"):
        if not _read(path).get("approved"):
            raise ValueError("已有待人工處理的草稿")
    raw = (local / f"pkg-{version}.json").read_bytes()
    package = validate_manifest(json.loads(raw))
    fingerprint = hashlib.sha256(raw).hexdigest()
    active = None
    acknowledged = set()
    for event in _events(mirror / "events.jsonl"):
        if event.get("event") == "active":
            active = event
            acknowledged.add(event.get("version"))
        elif event.get("event") in ("staged", "rolled_back"):
            active = None
    for path in local.glob("pkg-*.json"):
        other = int(path.stem.removeprefix("pkg-"))
        if other > version and other not in acknowledged and str(other) not in state.get("rejected", {}):
            raise ValueError("總台另有較新版本，須先核對")
    if (not active or active.get("version") != version or active.get("workstation") != workstation
            or utc_stamp(active["at"]) > cutoff or active.get("package_sha256") != fingerprint
            or package["version"] != version or package["workstation"] != workstation
            or digest(package) != fingerprint):
        raise ValueError("本機整包與工作站生效回執的版本或指紋不符")
    statuses = state["entries"]
    expected = {e["pipeline"] for e in package["entries"] + package["retiring"]}
    if not isinstance(statuses, dict) or any(s.get("status") != "retired" for p, s in statuses.items()
                                              if p not in expected):
        raise ValueError("回報含有未核對的執行條目")
    for group in ("entries", "retiring"):
        for entry in package[group]:
            row = statuses.get(entry["pipeline"]) or {}
            allowed = {"active"} if group == "entries" else {"retiring", "retired"}
            if (row.get("status") not in allowed or row.get("strategy_id") != entry["strategy_id"]
                    or row.get("magic") != entry["magic"]):
                raise ValueError("生效回報的策略、狀態或下單編號不符")
    return package, state, fingerprint


def verify_diff(base: dict, proposed: dict, target: str) -> dict:
    """獨立對照兩份整包。逐欄對照包含所有未識別的新增欄位，亦檢查陣列次序。"""
    proof, changes = [], []
    if base.keys() != proposed.keys():
        raise ValueError("整包欄位不同")

    def compare(path, old, new, *, change_allowed=False, added=False):
        same = not added and canonical(old) == canonical(new)
        if not same and not change_allowed:
            raise ValueError(f"草稿修改了其他欄位 {path}")
        item = {"field": path, "same": same, "before_sha256": None if added else digest(old),
                "after_sha256": digest(new)}
        proof.append(item)
        if not same:
            changes.append({"field": path, "before": old, "after": new})

    for field in base:
        if field != "entries":
            compare(field, base[field], proposed[field])
    old_order = [e["pipeline"] for e in base["entries"]]
    new_order = [e["pipeline"] for e in proposed["entries"]]
    expected_order = old_order if target in old_order else [*old_order, target]
    if new_order != expected_order or new_order.count(target) != 1:
        raise ValueError("條目遺失、重複或順序改動")
    all_entries = proposed["entries"] + proposed["retiring"]
    if len({e["magic"] for e in all_entries}) != len(all_entries):
        raise ValueError("草稿含有重複的下單編號")
    if len({e["strategy_id"] for e in all_entries}) != len(all_entries):
        raise ValueError("同版策略不能重複加入另一條管道")
    compare("entries.order", old_order, new_order, change_allowed=target not in old_order)
    for index, new in enumerate(proposed["entries"]):
        pipe = new["pipeline"]
        old = base["entries"][index] if index < len(old_order) else {}
        if not old.keys() <= new.keys():
            raise ValueError("草稿移除了既有欄位")
        for field in new:
            permitted = pipe == target and (not old or field in {"mode", "account_binding", "entry_cap"})
            compare(f"{pipe}.{field}", old.get(field), new[field], change_allowed=permitted, added=field not in old)
    return {"changes": changes, "fields": proof}


def trial_draft(base, fingerprint, candidate, *, server, login, lots, risk_pct, new_entry=None) -> dict:
    """只作小額試行預覽。保留基準包較嚴的綁定與限額；新增條目一律附在末尾。"""
    if digest(base) != fingerprint:
        raise ValueError("基準指紋已改動，請重評")
    if not server or type(login) is not int or login <= 0:
        raise ValueError("缺少帳戶綁定")
    target = candidate["id"]
    if target.startswith("drill-") or any(r["pipeline"] == target for r in base["retiring"]):
        raise ValueError("演練或退役中的管道不作試行草稿")
    proposed = deepcopy(base)
    items = proposed["entries"]
    entry = next((e for e in items if e["pipeline"] == target), None)
    if entry is None:
        if not new_entry:
            raise ValueError("缺少新條目的路由資料")
        entry = deepcopy(new_entry)
        items.append(entry)
    if (entry["pipeline"] != target or entry.get("mode") != "paper"
            or any(entry.get(k) != candidate.get(k) for k in
                   ("strategy", "version", "code_sha256", "sheet_sha256", "symbol", "timeframe"))
            or candidate.get("deps_sha256") != base["engine_deps_sha256"]):
        raise ValueError("條目非候選的同版紙上策略，或程式指紋不符")
    binding, cap = entry.get("account_binding"), entry.get("entry_cap") or {}
    if binding is not None and (binding.get("server") != server or login not in binding.get("logins", [])):
        raise ValueError("現有帳戶綁定不含此帳戶")
    lots, risk_pct = positive(lots, "試行手數"), positive(risk_pct, "試行風險")
    entry.update(mode="exec", account_binding={"server": server, "logins": [login]},
                 entry_cap={"max_lots": min(lots, positive(cap.get("max_lots", lots), "現有限額")),
                            "max_risk_pct": min(risk_pct, positive(cap.get("max_risk_pct", risk_pct), "現有風險"))})
    checks = verify_diff(base, proposed, target)
    special = [e["pipeline"] for e in proposed["entries"] if e.get("special")
               or set(e.get("eligibility", {})) != {"frozen", "passed", "shadow", "symbol", "holdout"}
               or not all(v is True for v in e["eligibility"].values())]
    # 沒有新版本、核准資料或簽名。報告只保存差異與核對明細，人工草稿匣不能領取這份試算。
    return {"base_version": base["version"], "base_sha256": fingerprint, "preview_sha256": digest(proposed),
            "risk_sha256": digest(base["risk"]), "other_special": special, **checks}
