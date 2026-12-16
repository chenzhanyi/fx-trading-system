#!/usr/bin/env python3
"""Build a reproducible, read-only COT contract grouping for the 187-key audit.

This produces a review aid, not an eligibility manifest.  It never changes
source packets, COT data, or runtime authorization state.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REVIEW = ROOT / "docs/cot-187-semantic-review-2026-11-20.json"
BASELINE = ROOT / "data/cot/eligibility.json"
PINNED_REGISTRY = ROOT / "config/cot/eligibility-registry.json"
AUTHOR_TOOL = ROOT / "docs/COT作者工具欄位核對-2026-11-20.json"
PCT_TOOL = ROOT / "docs/COT作者工具當期百分比核對-2026-11-20.json"
WEEK52_TOOL = ROOT / "docs/COT作者工具52週新低核對-2026-11-20.json"
PLATFORM = ROOT / ".cache/chain-20261120/cot-eight-legacy-53.json"
FORMAL_INDEX = Path("/Users/mac/Projects/外匯交易系統/收件/_索引.json")
FORMAL_STORE = Path("/Users/mac/Projects/外匯交易系統/strategies/_收件庫.json")
OUTPUT = ROOT / "docs/cot-187-contract-grouping-2026-11-20.json"
MARKDOWN = ROOT / "docs/cot-187-contract-grouping-2026-11-20.md"

CONTRACTS = {
    "EUR": "099741", "GBP": "096742", "JPY": "097741", "CAD": "090741",
    "AUD": "232741", "NZD": "112741", "CHF": "092741", "GOLD": "088691",
}
MARKET_NAMES = {
    "EUR": r"(?<![A-Z])EUR(?![A-Z])|欧元|歐元", "GBP": r"(?<![A-Z])GBP(?![A-Z])|英镑|英鎊",
    "JPY": r"(?<![A-Z])JPY(?![A-Z])|日元|日圓", "CAD": r"(?<![A-Z])CAD(?![A-Z])|加元",
    "AUD": r"(?<![A-Z])AUD(?![A-Z])|澳元", "NZD": r"(?<![A-Z])NZD(?![A-Z])|纽元|紐元",
    "CHF": r"(?<![A-Z])CHF(?![A-Z])|瑞郎", "GOLD": r"(?<![A-Z])GOLD(?![A-Z])|XAU|金价|金價|黄金(?:持仓|持倉|市场|市場|品种|品種|多头|多頭|空头|空頭|净多|淨多|净空|淨空|（Gold|（XAU|\(Gold|\(XAU)",
}
PAIR_RE = re.compile(r"(?<![A-Z])(EUR|GBP|JPY|CAD|AUD|NZD|CHF|XAU|GOLD)\s*/\s*(USD|EUR|GBP|JPY|CAD|AUD|NZD|CHF|XAU|GOLD)(?![A-Z])", re.I)


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(value) -> str:
    return hashlib.sha256(value).hexdigest()


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def pair_markets(text: str) -> list[str]:
    output = []
    for left, right in PAIR_RE.findall(text):
        for raw in (left.upper(), right.upper()):
            market = "GOLD" if raw in {"XAU", "GOLD"} else raw
            if market != "USD" and market not in output:
                output.append(market)
    return output


def requirement_fields(row: dict, texts: str) -> list[str]:
    hints = set(row.get("required_fields_candidates") or [])
    fields = ["long", "short"]
    if "net-position/extreme" in hints or re.search(r"净持仓|淨持倉|net\s*position|净空|淨空|净多|淨多", texts, re.I):
        fields.append("net")
    if "week-over-week changes" in hints or re.search(r"新增|加多|加空|平多|平空|变化|變化|change|delta|週增|周增", texts, re.I):
        fields += ["change_long", "change_short", "change_net"]
    if "open-interest percentages" in hints:
        fields += ["pct_long", "pct_short"]
    if "open interest" in hints:
        fields.append("open_interest")
    # Keep field order stable and avoid duplicating hints from prose.
    return list(dict.fromkeys(fields))


def history_requirement(texts: str) -> tuple[int, list[str]]:
    lower = texts.lower()
    blockers: list[str] = []
    if re.search(r"52\s*[- ]?week\s*(?:median|percentile|range)|52周(?:中位|中值|分位|区间|區間)|52週(?:中位|中值|分位|範圍|區間)", lower, re.I):
        blockers.append("52-week median/range/percentile formula is not evidenced by the author tool contract")
    if re.search(r"percentile|分位数|分位數|百分位", lower, re.I) and not re.search(r"open[- ]interest|open interest|持仓占比|持倉占比", lower, re.I):
        blockers.append("non-OI percentile formula requires source-specific definition")
    if re.search(r"52\s*[- ]?week\s*(?:high|low|extreme)|52周(?:高|低|极值|極值)|52週(?:高|低|極值)", lower, re.I):
        return 53, blockers
    changes = re.findall(r"(?:连续|連續|最近|前|過去|过去)\s*(\d{1,2})\s*(?:周|週|期|报告|報告)", texts)
    n = max([int(x) for x in changes] or [1])
    if n > 1 and re.search(r"COT|CFTC|持仓|持倉", texts, re.I):
        return max(2, n + 1), blockers
    return 2 if re.search(r"change_|变化|變化|新增|加多|加空|平多|平空|周增|週增", texts, re.I) else 1, blockers


def build_item(row: dict, baseline_entry: dict, index_entry: dict, signed_entry: dict | None,
               store_entry: dict | None) -> dict:
    own = row.get("source_cot_evidence") or []
    parent = row.get("parent_source_evidence") or []
    evidence_text = "\n".join(item.get("text", "") for item in [*own, *parent])
    non_asset_gold_terms = list(dict.fromkeys(re.findall(r"黄金(?:比例|分割|看涨位置|看漲位置|区|區|入场|入場)|黃金(?:比例|分割|看漲位置|看涨位置|區|区|入場|入场)", evidence_text)))
    gold_asset_explicit = bool(re.search(MARKET_NAMES["GOLD"], evidence_text, re.I))
    methods = [item.get("text", "") for item in [*own, *parent]
               if "方法适用品种" in item.get("field_path", "") or "方法適用品種" in item.get("field_path", "")]
    raw_markets = list(dict.fromkeys(row.get("candidate_markets_from_context") or []))
    markets = raw_markets.copy()
    if "GOLD" in markets and not gold_asset_explicit:
        markets.remove("GOLD")
    method_pairs = pair_markets("\n".join(methods))
    declared_demo = index_entry.get("demo_instruments") or ""
    demo_markets = pair_markets(declared_demo)
    source_pairs = pair_markets(evidence_text)
    direct_markets = [market for market, pattern in MARKET_NAMES.items()
                      if re.search(pattern, evidence_text, re.I)]

    # A declared demonstration pair resolves broad scope only when the source
    # context itself does not explicitly require a larger currency set.
    mapping_basis = "semantic-review market hints"
    selected = markets.copy()
    if len(markets) > 2:
        if re.search(r"只要其组成货币|只要其組成貨幣|composition currency|any pair", "\n".join(methods), re.I):
            selected = markets.copy()
            mapping_basis = "source explicitly generalizes the method to its named CFTC currency universe"
        elif method_pairs:
            selected = method_pairs
            mapping_basis = "explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s)"
        elif source_pairs:
            selected = source_pairs
            mapping_basis = "explicit source COT instrument-pair references"
        elif direct_markets:
            selected = direct_markets
            mapping_basis = "currencies named in source COT excerpts"
        elif demo_markets:
            selected = demo_markets
            mapping_basis = "no named COT currency in this key; use its fingerprint-matched explicit source demo instrument"
    elif not markets:
        if method_pairs:
            selected = method_pairs
            mapping_basis = "explicit method-applicability/demo pair"
        elif direct_markets:
            selected = direct_markets
            mapping_basis = "currencies named in source COT excerpts"
        elif demo_markets:
            selected = demo_markets
            mapping_basis = "no named COT currency in this key; use its fingerprint-matched explicit source demo instrument"

    fields = requirement_fields(row, evidence_text)
    minimum_rows, blockers = history_requirement(evidence_text)
    if "silver" in evidence_text.lower() or "白银" in evidence_text or "白銀" in evidence_text:
        blockers.append("source COT condition names Silver; no reviewed Silver contract mapping is configured")
    if re.search(r"S\s*&\s*P\s*500|S&P\s*500|标普500|標普500|E-mini S&P", evidence_text, re.I):
        blockers.append("source COT condition names S&P 500; it is outside the eight reviewed currency/Gold contract mappings")
    if not selected:
        blockers.append("no unique currency/commodity COT market can be bound from the key or its declared parent")
    unsupported = sorted(set(selected) - set(CONTRACTS))
    if unsupported:
        blockers.append("unsupported COT market(s): " + ", ".join(unsupported))
    if len(selected) > 2 and not (method_pairs or source_pairs or re.search(r"只要其组成货币|只要其組成貨幣|composition currency|any pair", "\n".join(methods), re.I)):
        blockers.append("more than two COT markets remain without an explicit instrument pair")

    # Known semantics that have a verified cross-source or exact author-tool
    # contract are intentionally not blocked by a generic 52-week keyword.
    key = row["key"]
    if key == "r0-lcrT_Exw:I01":
        blockers = [item for item in blockers if "52-week median/range/percentile" not in item and "percentile formula" not in item]
        selected, fields, minimum_rows = ["EUR"], ["long", "short", "net", "change_long", "change_short", "pct_short"], 53
        mapping_basis = "exact EUR 099741 row plus author 52-week short/OI high proof; retail sentiment remains a separate non-COT dependency"
    elif key == "TNaYVvI3zJo:I01":
        blockers = [item for item in blockers if "52-week median/range/percentile" not in item and "percentile formula" not in item]
        minimum_rows = 53
        mapping_basis = "AUD 232741 is explicit; net-low history is current plus prior 52 reports"
    if key == "08aFw0G70N8:I01":
        blockers.append("author's EUR gross-position sequence has no unique exact cross-source match; four-week sequence also conflicts")
    if key == "8y8jHXKVXPg:I01":
        blockers.append("52-week median/50% formula remains undefined")
    if key in {"H4pl_u5zD24:I01", "jNwl1bhSqO8:I01"}:
        blockers.append("52-week range phrase has no defined threshold/comparison formula")
    if key == "VjG0bAmxc-4:I01":
        blockers.append("80th percentile formula/source is not defined")
    if key == "roEPMK1kbzU:I01":
        blockers.append("author's cited Silver COT leg has no configured/runtime contract mapping")
    if key == "xSTDRrkuP1Y:I01":
        # The source/index row explicitly identifies EUR/USD as its demo pair;
        # absence of a repeated currency token inside the summarized COT rule
        # is not sufficient reason to leave its contract market unknown.
        blockers = [item for item in blockers if item != "no unique currency/commodity COT market can be bound from the key or its declared parent"]

    if row.get("idea_type") == "variant" and row.get("parent_cot_ids"):
        parent_hint = row.get("parent_cot_ids")
        mapping_basis += "; parent lineage exists: " + ",".join(parent_hint)

    index_symbol = index_entry.get("symbol")
    if index_symbol == "EURUSD":
        current_symbol_cot_markets = ["EUR"]
    elif index_symbol == "XAUUSD":
        current_symbol_cot_markets = ["GOLD"]
    else:
        current_symbol_cot_markets = []
    source_markets = [market for market in selected if market in CONTRACTS]
    source_demo = declared_demo
    if source_markets == current_symbol_cot_markets:
        alignment = "exact_current_symbol_cot_legs"
    elif set(source_markets) & set(current_symbol_cot_markets):
        alignment = "partial_current_symbol_cot_legs"
    else:
        alignment = "different_from_current_symbol_cot_legs"
    demo_symbol_matches = bool(demo_markets and set(demo_markets) == set(current_symbol_cot_markets))
    declared_scope = "\n".join(methods)
    broad_scope = bool(re.search(r"主要.*(?:交叉|貨幣對|货币对)|所有.*CFTC|只要其组成货币|只要其組成貨幣|major.*cross|all.*CFTC", declared_scope, re.I))
    if alignment == "exact_current_symbol_cot_legs":
        execution_note = "current index symbol's COT leg(s) exactly match candidate source contract; normal generation still verifies strategy semantics and other data needs"
    elif broad_scope:
        execution_note = "source declares broad market scope; generation may bind only the actual index symbol's COT leg(s) if the rule is truly generic, must preserve any unavailable leg and stop if required; never substitute the source demo's unrelated currency"
    else:
        execution_note = "source COT market differs from current index symbol; keep original condition and mark current-symbol execution unavailable unless normal generation proves the original wording permits rebinding"

    requirements = []
    for market in selected:
        if market not in CONTRACTS:
            continue
        requirements.append({
            "id": f"{market.lower()}_legacy_futures_only_noncommercial",
            "contract_code": CONTRACTS[market], "report_type": "legacy",
            "category": "noncommercial", "series": "futures_only",
            "fields": fields, "minimum_history_reports": minimum_rows,
        })
    current_eligibility_status = "blocked_or_unverified"
    if signed_entry and signed_entry.get("status") == "verified":
        # Preserve current signed requirements exactly; this audit must not
        # silently rewrite already-authorized source semantics.
        requirements = [dict(req) for req in signed_entry.get("requirements", [])]
        current_eligibility_status = "verified_in_current_pinned_manifest"
    release_status = "candidate_cot_contract" if requirements and not blockers else "needs_source_or_contract_review"
    return {
        "key": key,
        "idea_type": row.get("idea_type"),
        "source_fingerprint": row.get("source_fingerprint"),
        "source_requirement_sha256": baseline_entry.get("source_requirement_sha256"),
        "current_eligibility_status": current_eligibility_status,
        "formal_store_state": "already_imported" if store_entry else ("unimported_main" if row.get("idea_type") == "main" else "variant_excluded_from_main_queue"),
        "formal_store_code": store_entry.get("code") if store_entry else None,
        "index_symbol": index_symbol,
        "index_demo_instruments": source_demo,
        "source_demo_cot_markets": demo_markets,
        "current_symbol_cot_markets": current_symbol_cot_markets,
        "source_market_vs_current_symbol": alignment,
        "source_demo_matches_current_symbol": demo_symbol_matches,
        "declared_instrument_scope": declared_scope,
        "declares_broad_scope": broad_scope,
        "current_symbol_execution_note": execution_note,
        "source_path": row.get("source_path"),
        "parent_keys": row.get("parent_cot_ids") or [],
        "context_market_hints": raw_markets,
        "filtered_context_market_hints": markets,
        "gold_context_hint_filtered_as_non_asset": "GOLD" in raw_markets and not gold_asset_explicit,
        "method_pair_market_candidates": method_pairs,
        "source_cot_market_mentions": direct_markets,
        "explicit_gold_asset_in_source_cot_evidence": gold_asset_explicit,
        "golden_ratio_or_entry_phrases_excluded_as_non_asset": non_asset_gold_terms,
        "explicit_gold_evidence_by_source_field": [
            {"field_path": evidence.get("field_path"), "excerpt": evidence.get("text", "")[:700]}
            for evidence in [*own, *parent]
            if re.search(MARKET_NAMES["GOLD"], evidence.get("text", ""), re.I)
        ],
        "contract_mapping_basis": mapping_basis,
        "requirements_candidates": requirements,
        "eligibility_decision": release_status,
        "formal_generation_eligibility": "not_assessed_by_COT_contract_audit",
        "specific_blockers": list(dict.fromkeys(blockers)),
        "review_evidence_fields": [item.get("field_path") for item in [*own, *parent]],
        "source_cot_evidence_sha256": sha(canonical(own)),
        "parent_cot_evidence_sha256": sha(canonical(parent)),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--markdown", type=Path, default=MARKDOWN)
    args = parser.parse_args()

    review = load_json(REVIEW)
    baseline = load_json(BASELINE)
    registry = load_json(PINNED_REGISTRY)
    pinned_path = ROOT / "config/cot/eligibility-history" / f"{registry['current_manifest_sha256']}.json"
    signed_manifest = load_json(pinned_path)
    if signed_manifest.get("manifest_sha256") != registry["current_manifest_sha256"]:
        raise RuntimeError("current pinned eligibility artifact and registry differ")
    formal_index = load_json(FORMAL_INDEX)
    formal_store = load_json(FORMAL_STORE)
    rows = {row["key"]: row for row in review["items"]}
    entries = baseline["entries"]
    index_rows = {row["key"]: row for row in formal_index.get("ideas", [])}
    if len(rows) != 187 or len(entries) != 187 or set(rows) != set(entries) or not set(rows).issubset(index_rows):
        raise RuntimeError("source review, eligibility baseline and formal index must bind the same 187 unique keys")
    for key, row in rows.items():
        if row.get("source_fingerprint") != entries[key].get("source_fingerprint"):
            raise RuntimeError(f"source fingerprint differs between reviewed source and eligibility baseline: {key}")
        if row.get("source_fingerprint") != index_rows[key].get("fingerprint"):
            raise RuntimeError(f"source fingerprint differs between reviewed source and formal index: {key}")
    signed_entries = signed_manifest.get("entries", {})
    store_ideas = formal_store.get("ideas", {})
    items = [build_item(rows[key], entries[key], index_rows[key], signed_entries.get(key), store_ideas.get(key)) for key in sorted(rows)]
    verified = [item for item in items if item["eligibility_decision"] == "candidate_cot_contract"]
    gold_fx_context = [item for item in items
                       if "GOLD" in item["context_market_hints"]
                       and any(market != "GOLD" for market in item["context_market_hints"])]
    summary = {
        "reviewed_keys": len(items),
        "idea_type_counts": {kind: sum(item["idea_type"] == kind for item in items) for kind in ("main", "variant")},
        "formal_store_state_counts": {
            state: sum(item["formal_store_state"] == state for item in items)
            for state in ("already_imported", "unimported_main", "variant_excluded_from_main_queue")
        },
        "supplemental_main_candidates_unimported": sum(
            item["idea_type"] == "main" and item["formal_store_state"] == "unimported_main"
            and item["eligibility_decision"] == "candidate_cot_contract" for item in items),
        "supplemental_exact_symbol_main_candidates_unimported": sum(
            item["idea_type"] == "main" and item["formal_store_state"] == "unimported_main"
            and item["eligibility_decision"] == "candidate_cot_contract"
            and item["source_market_vs_current_symbol"] == "exact_current_symbol_cot_legs" for item in items),
        "candidate_cot_contract_count": len(verified),
        "already_signed_current_count": sum(item["current_eligibility_status"] == "verified_in_current_pinned_manifest" for item in verified),
        "additional_source_contract_candidates": sum(item["eligibility_decision"] == "candidate_cot_contract" and item["current_eligibility_status"] != "verified_in_current_pinned_manifest" for item in items),
        "needs_source_or_contract_review_count": len(items) - len(verified),
        "current_symbol_leg_alignment_counts": {
            name: sum(item["source_market_vs_current_symbol"] == name for item in verified)
            for name in ("exact_current_symbol_cot_legs", "partial_current_symbol_cot_legs", "different_from_current_symbol_cot_legs")
        },
        "additional_exact_current_symbol_contract_candidates": sum(
            item["eligibility_decision"] == "candidate_cot_contract"
            and item["source_market_vs_current_symbol"] == "exact_current_symbol_cot_legs"
            and item["current_eligibility_status"] != "verified_in_current_pinned_manifest"
            for item in items),
        "source_demo_exact_symbol_match_count": sum(item["source_demo_matches_current_symbol"] for item in items),
        "raw_gold_and_fx_context_count": len(gold_fx_context),
        "raw_gold_and_fx_with_explicit_gold_asset_evidence": sum(item["explicit_gold_asset_in_source_cot_evidence"] for item in gold_fx_context),
        "eligible_dual_gold_and_fx_contract_count": sum(
            item["eligibility_decision"] == "candidate_cot_contract"
            and len(item["requirements_candidates"]) > 1
            and "088691" in {req["contract_code"] for req in item["requirements_candidates"]}
            for item in gold_fx_context),
        "unique_market_hint_buckets": {
            str(n): sum(len(set(row.get("candidate_markets_from_context") or [])) == n for row in rows.values())
            for n in sorted({len(set(row.get("candidate_markets_from_context") or [])) for row in rows.values()})
        },
        "field_hint_counts_overlap": {
            hint: sum(hint in row.get("required_fields_candidates", []) for row in rows.values())
            for hint in sorted({hint for row in rows.values() for hint in row.get("required_fields_candidates", [])})
        },
        "decision_counts": {
            name: sum(item["eligibility_decision"] == name for item in items)
            for name in ("candidate_cot_contract", "needs_source_or_contract_review")
        },
        "known_special_cases": {
            "r0-lcrT_Exw:I01": "COT fields/mapping supported; preserve separate Retail 85/14 input requirement during normal generation review",
            "TNaYVvI3zJo:I01": "AUD 52-week net extreme requires 53 total reports",
            "08aFw0G70N8:I01": "conflicting author EUR sequence; blocked",
            "8y8jHXKVXPg:I01": "undefined 52-week median formula; blocked",
            "H4pl_u5zD24:I01": "undefined 52-week range threshold; blocked",
            "jNwl1bhSqO8:I01": "undefined 52-week range threshold; blocked",
            "VjG0bAmxc-4:I01": "undefined 80th-percentile formula; blocked",
            "roEPMK1kbzU:I01": "Silver contract unsupported; blocked",
            "xSTDRrkuP1Y:I01": "no contract currency/pair in reviewed source fields; blocked",
        },
        "evidence_inputs": {
            str(path): sha(path.read_bytes())
            for path in (REVIEW, BASELINE, PINNED_REGISTRY, pinned_path, AUTHOR_TOOL, PCT_TOOL, WEEK52_TOOL, PLATFORM, FORMAL_INDEX, FORMAL_STORE)
        },
        "policy": [
            "This report is a source/contract review aid; it does not install eligibility or authorize generation.",
            "The same-author tool's verified Legacy futures-only Noncommercial mapping is shared platform evidence, not a per-key requirement for matching a demonstration number.",
            "Currency-market context hints and field hints are overlapping evidence; the report includes mutually exclusive market-count buckets separately.",
            "COT data-contract availability and compatibility with the key's current native index symbol are separate results; never trade one pair while reading an unrelated pair's COT legs.",
            "A COT contract candidate does not claim that non-COT dependencies, price support, or trading rules pass normal generation review.",
            "minimum_history_reports counts total rows including current report; current plus prior 52 weeks is 53 rows.",
        ],
        "items": items,
    }
    body_sha = sha(canonical(summary))
    output = {"schema": "cot-187-contract-grouping-v1", "index_scanned_at_utc": formal_index.get("scanned_at"),
              "source_review_manifest_sha256": review["manifest_sha256"], "baseline_eligibility_manifest_sha256": baseline["manifest_sha256"],
              "report_sha256": body_sha, **summary}
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = ["# COT 187 鍵來源／合約分組", "", "此報告是逐鍵合約審閱輸入，不會更動 eligibility 或授權生成。", "",
             f"- 鍵數：{len(items)}（main {summary['idea_type_counts']['main']}、variant {summary['idea_type_counts']['variant']}）",
             f"- COT 合約資料候選：{len(verified)}；仍需來源/合約複核：{len(items)-len(verified)}",
             f"- 已在 current pinned manifest 核准：{summary['already_signed_current_count']}；新增來源合約候選：{summary['additional_source_contract_candidates']}（不代表已簽或可生成）",
             f"- 新增且 source COT 腿與目前 EURUSD/XAUUSD 精確對齊：{summary['additional_exact_current_symbol_contract_candidates']}",
             f"- 正式收件庫狀態：已導入 main {summary['formal_store_state_counts']['already_imported']}，未導入 main {summary['formal_store_state_counts']['unimported_main']}，variants 排除 {summary['formal_store_state_counts']['variant_excluded_from_main_queue']}；未導入 main 中 COT 候選 {summary['supplemental_main_candidates_unimported']}、精確對齊 {summary['supplemental_exact_symbol_main_candidates_unimported']}",
             f"- 合約腿與 native symbol 完全一致 {summary['current_symbol_leg_alignment_counts']['exact_current_symbol_cot_legs']}；部分重疊 {summary['current_symbol_leg_alignment_counts']['partial_current_symbol_cot_legs']}；無重疊 {summary['current_symbol_leg_alignment_counts']['different_from_current_symbol_cot_legs']}",
             f"- raw market hints 含 GOLD+FX：{summary['raw_gold_and_fx_context_count']}；原 COT evidence 明確涉及商品金：{summary['raw_gold_and_fx_with_explicit_gold_asset_evidence']}；可綁雙金幣種 COT 合約候選：{summary['eligible_dual_gold_and_fx_contract_count']}",
             f"- Report SHA-256：`{body_sha}`", "", "## 互斥市場提示分桶", ""]
    for n, count in summary["unique_market_hint_buckets"].items():
        lines.append(f"- {n} 個 distinct market hints：{count}")
    lines += ["", "## 逐鍵結果", "", "| Key | Type | Store | Native symbol | Source COT market | Current symbol COT leg | Fields | Min rows | Data candidate | Pinned | Match | Note |", "|---|---|---|---|---|---|---|---:|---|---|---|---|"]
    for item in items:
        reqs = item["requirements_candidates"]
        markets = ", ".join(req["id"].split("_legacy")[0].upper() for req in reqs) or "—"
        fields = ", ".join(reqs[0]["fields"]) if reqs else "—"
        rows_needed = max((req.get("minimum_history_reports", 1) for req in reqs), default=0)
        why = "; ".join(item["specific_blockers"] or [item["contract_mapping_basis"]])
        current = ", ".join(item["current_symbol_cot_markets"]) or "—"
        lines.append(f"| `{item['key']}` | {item['idea_type']} | {item['formal_store_state']} | {item['index_symbol']} | {markets} | {current} | {fields} | {rows_needed} | {item['eligibility_decision']} | {item['current_eligibility_status']} | {item['source_market_vs_current_symbol']} | {why.replace('|', '/')} |")
    args.markdown.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
