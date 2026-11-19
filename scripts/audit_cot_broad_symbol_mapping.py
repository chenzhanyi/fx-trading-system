#!/usr/bin/env python3
"""Independent, read-only source-scope and COT-leg mapping audit for 187 ideas.

The script binds the reviewed COT excerpts to the actual native inbox index and
raw source packet bytes. It distinguishes a market-scope statement from the
specific COT leg(s) used in the rule. It never changes eligibility.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

from fx.inbox import extract, packet, scan

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INDEX = Path("/Users/mac/Projects/外匯交易系統/收件/_索引.json")
DEFAULT_SEMANTIC = ROOT / "docs/cot-187-semantic-review-2026-11-20.json"
DEFAULT_GROUPING = ROOT / "docs/cot-187-contract-grouping-2026-11-20.json"
DEFAULT_OUTPUT = ROOT / "docs/cot-broad-symbol-independent-audit-2026-11-20.json"
DEFAULT_MARKDOWN = ROOT / "docs/cot-broad-symbol-independent-audit-2026-11-20.md"

CONTRACT_MARKETS = {
    "090741": "CAD", "092741": "CHF", "096742": "GBP", "097741": "JPY",
    "099741": "EUR", "112741": "NZD", "232741": "AUD", "088691": "GOLD",
}
MARKET_ALIASES = {
    "EUR": r"(?<![A-Z])EUR(?![A-Z])|欧元|歐元",
    "GBP": r"(?<![A-Z])GBP(?![A-Z])|英镑|英鎊",
    "JPY": r"(?<![A-Z])JPY(?![A-Z])|日元|日圓",
    "CAD": r"(?<![A-Z])CAD(?![A-Z])|加元",
    "AUD": r"(?<![A-Z])AUD(?![A-Z])|澳元",
    "NZD": r"(?<![A-Z])NZD(?![A-Z])|纽元|紐元|新西兰元|新西蘭元",
    "CHF": r"(?<![A-Z])CHF(?![A-Z])|瑞郎|瑞士法郎",
    "USD": r"(?<![A-Z])USD(?![A-Z])|美元",
    "GOLD": r"(?<![A-Z])GOLD(?![A-Z])|(?<![A-Z])XAU(?:USD)?(?![A-Z])|金价|金價|黄金持仓|黄金持倉|黄金多头|黄金多頭|黄金空头|黄金空頭|黄金净多|黄金淨多",
    "SILVER": r"(?<![A-Z])SILVER(?![A-Z])|(?<![A-Z])XAG(?:USD)?(?![A-Z])|白银|白銀",
}
PAIR_RE = re.compile(
    r"(?<![A-Z])\s*(EUR|GBP|JPY|CAD|AUD|NZD|CHF|USD|XAU|XAG|GOLD|SILVER)\s*/\s*"
    r"(EUR|GBP|JPY|CAD|AUD|NZD|CHF|USD|XAU|XAG|GOLD|SILVER)(?![A-Z])", re.I)
FOREX_SCOPE_RE = re.compile(
    r"主要.{0,8}(?:外汇|外匯|货币对|貨幣對|交叉)|主要外汇|主要外匯|major.{0,20}(?:forex|currency)|"
    r"foreign exchange|主要与交叉|主要與交叉|外汇主要与交叉|外匯主要與交叉|"
    r"所有.{0,8}外汇.{0,8}货币对|所有.{0,8}外匯.{0,8}貨幣對|"
    r"美元货币对|美元貨幣對|USD crosses", re.I)


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _load(path: Path) -> tuple[dict, bytes]:
    raw = path.read_bytes()
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value, raw


def _scope_text(index_idea: dict, semantic: dict) -> str:
    own = semantic.get("source_cot_evidence") or []
    rows = [item.get("text", "") for item in own if item.get("field_path") == "core/方法适用品种"]
    parent = semantic.get("parent_source_evidence") or []
    rows += [item.get("text", "") for item in parent if item.get("field_path") == "core/方法适用品种"]
    return "\n".join(rows) or str(index_idea.get("instruments") or "")


def _source_cot_text(semantic: dict) -> str:
    rows = []
    for group in (semantic.get("source_cot_evidence") or [], semantic.get("parent_source_evidence") or []):
        rows += [item.get("text", "") for item in group
                 if item.get("field_path") != "core/方法适用品種" and
                 item.get("field_path") != "core/方法适用品种"]
    return "\n".join(rows)


def _field_value(idea: dict, field_path: str):
    core_match = re.fullmatch(r"core/(.+)", field_path or "")
    if core_match:
        return (idea.get("core") or {}).get(core_match.group(1))
    rule_match = re.fullmatch(r"rules\[(\d+)\]/content", field_path or "")
    if rule_match:
        rules = idea.get("rules") or []
        idx = int(rule_match.group(1))
        return rules[idx].get("content") if idx < len(rules) else None
    return None


def _current_source_packet(path: Path) -> dict:
    blocks = extract.extract(path)
    text = extract.blocks_to_text(blocks)
    parsed = packet.parse(blocks)
    return {"text_sha256": sha(text.encode("utf-8")), "raw_container_sha256": sha(path.read_bytes()),
            "packet": parsed, "blocks": blocks}


def _effective_scope(idea: dict | None, parsed_packet: dict) -> tuple[str, str | None]:
    if not idea:
        return "", None
    core = idea.get("core") or {}
    own = str(core.get("方法适用品种") or "")
    same = re.search(r"同\s*I?(\d{1,2})", own, re.I)
    if not same:
        return own, None
    parent_id = f"I{int(same.group(1)):02d}"
    parent = next((row for row in parsed_packet.get("ideas", []) if row.get("id") == parent_id), None)
    if not parent:
        return own, None
    parent_scope = str((parent.get("core") or {}).get("方法适用品种") or "")
    if not parent_scope or parent_scope == own:
        return own, None
    return parent_scope, parent_id


def _short_cot_quote(semantic: dict, max_chars: int = 260) -> dict | None:
    rows = semantic.get("source_cot_evidence") or semantic.get("parent_source_evidence") or []
    for row in rows:
        text = row.get("text", "")
        match = re.search(r"CFTC|COT|持仓|持倉", text, re.I)
        if match:
            start = max(0, match.start() - 40)
            return {"field_path": row.get("field_path"), "excerpt": text[start:start + max_chars]}
    return None


def _pairs(text: str) -> list[list[str]]:
    output = []
    for left, right in PAIR_RE.findall(text or ""):
        def normalize(value):
            value = value.upper()
            return "GOLD" if value in {"XAU", "GOLD"} else "SILVER" if value in {"XAG", "SILVER"} else value
        pair = [normalize(left), normalize(right)]
        if pair not in output:
            output.append(pair)
    return output


def _mentioned_markets(text: str) -> list[str]:
    markets = []
    for market, pattern in MARKET_ALIASES.items():
        if re.search(pattern, text or "", re.I):
            markets.append(market)
    return markets


def _exact_source_quote(text: str) -> str:
    return (text or "").replace("\n", " ").strip()[:320]


def _leg_class(markets: list[str]) -> str:
    if len(markets) == 1:
        return "single_explicit_COT_market"
    if len(markets) == 2:
        return "two_explicit_COT_markets"
    if len(markets) > 2:
        return "multiple_explicit_COT_markets_review_needed"
    return "no_explicit_mapped_COT_market"


def _current_mapping(target: str, *, scope_forex: bool, scope_gold: bool,
                     demo_pairs: list[list[str]], source_markets: list[str],
                     source_market_unknown: list[str], explicit_role_text: str,
                     source_currency_role: str | None = None) -> dict:
    if target == "EURUSD":
        target_legs = {"base": "EUR", "quote": "USD"}
        provider = {"EUR"}
        in_scope = scope_forex or any(pair == ["EUR", "USD"] for pair in demo_pairs)
        exact_demo = any(pair == ["EUR", "USD"] for pair in demo_pairs)
        if not in_scope:
            outcome = "out_of_author_declared_scope"
            reasons = ["作者原文未把 EURUSD 納入方法適用範圍"]
        elif exact_demo and source_markets and set(source_markets).issubset(provider):
            outcome = "direct_demo_market_leg_supported"
            reasons = ["原始示範就是 EUR/USD，且所需明示 COT leg 落在已支持 EUR；這仍不代表正式資格已簽"]
        elif source_market_unknown:
            outcome = "blocked_unmapped_source_leg"
            reasons = ["原作者的 COT 市場包含本 provider 未配置的品種: " + ", ".join(source_market_unknown)]
        elif len(source_markets) >= 2:
            outcome = "broad_scope_but_current_pair_requires_missing_USD_leg"
            reasons = ["原作者以雙市場 COT 構成信號；EURUSD 要求 EUR+USD，而 provider 沒有 USD 合約，不能用示範中的其他貨幣替代"]
        elif len(source_markets) == 1 and source_markets[0] == "EUR" and (explicit_role_text or scope_forex):
            outcome = "broad_scope_single_EUR_leg_transfer_supported_manual_rule_check"
            reasons = ["來源只要求 EUR COT 單腿且作者範圍涵蓋主要/交叉外匯；EURUSD 可沿用 EUR 方向腿，不需把其他示範貨幣重標成 EUR。仍須核該鍵規則方向/計算一致，非自動資格簽核"]
        elif (len(source_markets) == 1 and source_markets[0] not in {"GOLD", "SILVER"}
              and source_currency_role == "base_currency" and scope_forex):
            outcome = "broad_scope_single_base_currency_leg_transfer_candidate_manual_sign"
            reasons = [f"來源示例把 {source_markets[0]} COT 用作 USD 對的 base-currency 訊號，且作者明示主要外匯範圍；可審核是否按同一 base 角色讀 EUR COT 用於 EURUSD。不得沿用 {source_markets[0]} 的數值/門檻而不驗證"]
        elif len(source_markets) == 1 and source_markets[0] == "EUR":
            outcome = "broad_scope_but_leg_role_ambiguous"
            reasons = ["EUR 是目標 pair 成分，但原文未證明該腿作為 base/quote 的角色可替換"]
        elif len(source_markets) == 1:
            outcome = "blocked_unrelated_demo_leg_substitution"
            reasons = [f"來源 COT 使用 {source_markets[0]}，與 EURUSD 的 EUR/USD 組成不符；禁止把來源示範腿重標為 EUR"]
        else:
            outcome = "blocked_COT_leg_contract_not_specific"
            reasons = ["來源逐鍵證據未定出可精確映射至 EURUSD 的 COT leg"]
        return {"author_scope_contains_target": in_scope, "target_pair_legs": target_legs,
                "provider_available_target_legs": sorted(provider), "missing_target_legs": ["USD"],
                "demo_pair_exact_target": exact_demo, "outcome": outcome, "reasons": reasons}

    target_legs = {"asset": "GOLD", "quote": "USD"}
    provider = {"GOLD"}
    exact_demo = any(pair == ["GOLD", "USD"] for pair in demo_pairs)
    in_scope = scope_gold or exact_demo
    if not in_scope:
        outcome = "out_of_author_declared_scope"
        reasons = ["作者原文的範圍僅涵蓋外匯貨幣對，沒有明確包含黃金/XAUUSD"]
    elif source_market_unknown:
        outcome = "blocked_unmapped_source_leg"
        reasons = ["來源明示 Silver/XAG COT，但 provider 未配置 Silver 合約；不能改讀 Gold"]
    elif exact_demo and source_markets and set(source_markets).issubset(provider):
        outcome = "direct_gold_demo_leg_supported"
        reasons = ["原始示範為 Gold/XAUUSD，且所需 COT leg 是 Gold；僅證明合約對應，不代表資格已簽"]
    elif len(source_markets) >= 2:
        outcome = "blocked_gold_pair_missing_required_leg"
        reasons = ["此規則明示雙市場 COT；XAUUSD 可對應 Gold，但 provider 沒有 USD 合約"]
    elif source_markets == ["GOLD"] and scope_gold:
        outcome = "gold_asset_scope_and_single_gold_leg_supported"
        reasons = ["作者明示黃金適用，原規則只要求 Gold COT 單腿；價格/其他條件和 eligibility 仍需另核"]
    elif len(source_markets) == 1:
        outcome = "blocked_unrelated_demo_leg_substitution"
        reasons = [f"來源 COT 使用 {source_markets[0]}，不是 XAUUSD 的 Gold 資產腿；不得改標成 Gold"]
    else:
        outcome = "blocked_COT_leg_contract_not_specific"
        reasons = ["來源逐鍵證據未定出可精確映射至 XAUUSD 的 Gold COT leg"]
    return {"author_scope_contains_target": in_scope, "target_pair_legs": target_legs,
            "provider_available_target_legs": sorted(provider), "missing_target_legs": ["USD"],
            "demo_pair_exact_target": exact_demo, "outcome": outcome, "reasons": reasons}


def build_report(index_path: Path, semantic_path: Path, grouping_path: Path) -> dict:
    index, index_raw = _load(index_path)
    semantic, semantic_raw = _load(semantic_path)
    grouping, grouping_raw = _load(grouping_path)
    if index.get("version") != 3 or not isinstance(index.get("ideas"), list):
        raise ValueError("unexpected native inbox index")
    native = {row["key"]: row for row in index["ideas"]
              if isinstance(row, dict) and isinstance(row.get("key"), str)}
    files = {row.get("rel"): row for row in index.get("files", []) if row.get("rel")}
    semantic_rows = {row["key"]: row for row in semantic.get("items", [])}
    group_rows = {row["key"]: row for row in grouping.get("items", [])}
    if not (len(semantic_rows) == len(group_rows) == 187 and set(semantic_rows) == set(group_rows)):
        raise ValueError("review/grouping keysets are not the same 187-key cohort")

    parsed_cache: dict[str, dict] = {}
    items = []
    for key in sorted(semantic_rows):
        reviewed, grouped = semantic_rows[key], group_rows[key]
        idea = native.get(key)
        if not idea:
            raise ValueError(f"native index is missing key {key}")
        fingerprint = idea.get("fingerprint")
        if fingerprint != reviewed.get("source_fingerprint") or fingerprint != grouped.get("source_fingerprint"):
            raise ValueError(f"native/source-review fingerprint mismatch for {key}")
        reqsha = grouped.get("source_requirement_sha256")
        if not reqsha:
            raise ValueError(f"source requirement digest missing for {key}")
        file_row = files.get(idea.get("path"))
        if not file_row or file_row.get("sha") != idea.get("sha") or reviewed.get("source_path") != idea.get("path"):
            raise ValueError(f"native file receipt/path mismatch for {key}")
        raw_path = Path(file_row.get("abs") or (index_path.parent / idea["path"]))
        if not raw_path.is_absolute():
            raw_path = index_path.parent / raw_path
        path_key = str(raw_path)
        if path_key not in parsed_cache:
            if raw_path.is_symlink() or not raw_path.is_file():
                parsed_cache[path_key] = {"error": "missing_or_symlink"}
            else:
                try:
                    parsed_cache[path_key] = _current_source_packet(raw_path)
                except Exception as exc:
                    parsed_cache[path_key] = {"error": type(exc).__name__}
        source_now = parsed_cache[path_key]
        parsed_packet = source_now.get("packet") or {}
        idea_id = key.rpartition(":I")[2]
        current_ideas = [row for row in parsed_packet.get("ideas", []) if row.get("id") == f"I{idea_id}"]
        if len(current_ideas) != 1:
            current_idea = None
        else:
            current_idea = current_ideas[0]
        current_fingerprint = (scan.idea_fingerprint(parsed_packet, current_idea)
                               if current_idea and parsed_packet.get("is_packet") else None)
        normalized_text_matches = source_now.get("text_sha256") == idea.get("sha") == file_row.get("sha")
        current_fingerprint_matches = current_fingerprint == fingerprint
        evidence_exact_matches = True
        for evidence_row in reviewed.get("source_cot_evidence") or []:
            if current_idea is None or _field_value(current_idea, evidence_row.get("field_path")) != evidence_row.get("text"):
                evidence_exact_matches = False
                break
        if evidence_exact_matches:
            for evidence_row in reviewed.get("parent_source_evidence") or []:
                matched = any(_field_value(parent, evidence_row.get("field_path")) == evidence_row.get("text")
                              for parent in parsed_packet.get("ideas", []))
                if not matched:
                    evidence_exact_matches = False
                    break
        native_scope = current_idea and (current_idea.get("core") or {}).get("方法适用品种")
        effective_scope, scope_parent_id = _effective_scope(current_idea, parsed_packet)
        scope_parent_quote = next(((row.get("core") or {}).get("方法适用品种")
                                   for row in parsed_packet.get("ideas", [])
                                   if row.get("id") == scope_parent_id), None)
        native_demo = current_idea and (current_idea.get("core") or {}).get("视频演示品种")
        if current_idea and (native_scope != idea.get("instruments") or native_demo != idea.get("demo_instruments")):
            raise ValueError(f"normalized source scope/demo differs from native index projection: {key}")

        scope = str(effective_scope or native_scope or _scope_text(idea, reviewed))
        cot_text = _source_cot_text(reviewed)
        evidence = reviewed.get("source_cot_evidence") or []
        evidence_sha = sha(canonical(evidence))
        if evidence_sha != grouped.get("source_cot_evidence_sha256"):
            raise ValueError(f"COT excerpt SHA mismatch for {key}")
        parent_evidence = reviewed.get("parent_source_evidence") or []
        parent_sha = sha(canonical(parent_evidence))
        if parent_sha != grouped.get("parent_cot_evidence_sha256"):
            raise ValueError(f"parent COT excerpt SHA mismatch for {key}")

        reqs = grouped.get("requirements_candidates") or []
        candidate_markets = sorted({CONTRACT_MARKETS[req["contract_code"]]
                                    for req in reqs if req.get("contract_code") in CONTRACT_MARKETS})
        unknown_contract_codes = sorted({req.get("contract_code") for req in reqs
                                         if req.get("contract_code") not in CONTRACT_MARKETS})
        grouping_demo_markets = sorted(set(grouped.get("source_demo_cot_markets") or []))
        # Candidate contracts alone are not simultaneous requirements, and
        # demonstration instrument legs alone are not COT legs. The auditable
        # overlap identifies the demonstrated market(s) that have a concrete
        # requirement candidate. Anything else remains unresolved.
        demo_pairs = _pairs(str(native_demo or ""))
        demo_instrument_markets = {market for pair in demo_pairs for market in pair}
        demo_markets = sorted(set(candidate_markets) & demo_instrument_markets)
        unmapped_demo_markets = []
        source_cot_markets = _mentioned_markets(cot_text)
        # Do not count market names listed only in the broad-scope sentence as
        # active COT legs; this comes from source COT rule/core evidence.
        source_rule_markets = [m for m in source_cot_markets if m != "USD"]
        if "SILVER" in source_cot_markets and "SILVER" not in candidate_markets:
            unmapped_demo_markets = ["SILVER"]
        scope_forex = bool(FOREX_SCOPE_RE.search(scope))
        scope_gold = bool(re.search(r"XAU|GOLD|黄金（|黃金（|黄金及|黃金及|黄金（XAU|黃金（XAU", scope, re.I))
        # Scope strings may contain the words 黄金分割 only; that is not gold-asset scope.
        if re.search(r"黄金(?:分割|比例)|黃金(?:分割|比例)", scope) and not re.search(r"XAU|GOLD|黄金（|黃金（", scope, re.I):
            scope_gold = False
        role_text = bool(re.search(r"基础货币.{0,20}计价货币|base currency.{0,50}quote currency|计价货币.{0,20}基础货币", cot_text, re.I))
        source_currency_role = None
        if len(demo_markets) == 1:
            source_market = demo_markets[0]
            if any(pair[0] == source_market and pair[1] == "USD" for pair in demo_pairs):
                source_currency_role = "base_currency"
            elif any(pair[0] == "USD" and pair[1] == source_market for pair in demo_pairs):
                source_currency_role = "quote_currency"
        index_symbol = str(idea.get("symbol") or grouped.get("index_symbol") or "")
        forex_mapping = _current_mapping("EURUSD", scope_forex=scope_forex, scope_gold=scope_gold,
                                         demo_pairs=demo_pairs, source_markets=demo_markets,
                                         source_market_unknown=unmapped_demo_markets,
                                         explicit_role_text=role_text,
                                         source_currency_role=source_currency_role)
        gold_mapping = _current_mapping("XAUUSD", scope_forex=scope_forex, scope_gold=scope_gold,
                                       demo_pairs=demo_pairs, source_markets=demo_markets,
                                       source_market_unknown=unmapped_demo_markets,
                                       explicit_role_text=role_text,
                                       source_currency_role=source_currency_role)
        forex_mapping["target_symbol_matches_native_index"] = index_symbol == "EURUSD"
        gold_mapping["target_symbol_matches_native_index"] = index_symbol == "XAUUSD"
        for mapping in (forex_mapping, gold_mapping):
            mapping["release_disposition"] = (
                "requires_source_signoff_and_runtime_proof"
                if mapping["target_symbol_matches_native_index"] else "blocked_native_symbol_mismatch")
        # Compare the independently resolved native symbol with the grouping's
        # cached symbol value. They must agree before either mapping is included.
        if index_symbol != grouped.get("index_symbol"):
            raise ValueError(f"native index current symbol mismatch for {key}")
        scope_quote = next((row.get("text", "") for row in evidence
                            if row.get("field_path") == "core/方法适用品种"), scope)
        items.append({
            "key": key,
            "idea_type": idea.get("type"),
            "source_path": idea.get("path"),
            "native_index_normalized_text_sha256": idea.get("sha"),
            "current_normalized_text_sha256": source_now.get("text_sha256"),
            "source_file_text_revalidated": bool(normalized_text_matches),
            "source_idea_fingerprint_recomputed": current_fingerprint,
            "source_idea_fingerprint_matches": bool(current_fingerprint_matches),
            "source_excerpt_fields_match_current_packet": bool(evidence_exact_matches),
            "source_raw_container_sha256_current": source_now.get("raw_container_sha256"),
            "source_packet_parse_error": source_now.get("error"),
            "source_bytes_and_semantic_evidence_verified": bool(normalized_text_matches and current_fingerprint_matches and evidence_exact_matches),
            "native_index_fingerprint": fingerprint,
            "source_requirement_sha256": reqsha,
            "source_cot_evidence_sha256": evidence_sha,
            "parent_cot_evidence_sha256": parent_sha,
            "current_index_symbol": index_symbol,
            "native_demo_instruments": native_demo,
            "native_instrument_scope": native_scope,
            "effective_instrument_scope": scope,
            "scope_inherited_from_idea_id": scope_parent_id,
            "scope_evidence_field": "core/方法适用品种" if scope_quote else "native_index/instruments",
            "scope_quote": _exact_source_quote(scope_quote),
            "scope_parent_quote": _exact_source_quote(scope_parent_quote) if scope_parent_quote else None,
            "cot_rule_quote": _short_cot_quote(reviewed),
            "cot_rule_evidence_quotes": [
                {"provenance": source_name, "field_path": row.get("field_path"),
                 "excerpt": _exact_source_quote(row.get("text", ""))[:900]}
                for source_name, rows in (("idea", reviewed.get("source_cot_evidence") or []),
                                          ("parent", reviewed.get("parent_source_evidence") or []))
                for row in rows
                if str(row.get("field_path", "")).startswith("rules[")
                and re.search(r"CFTC|COT|持仓|持倉|多单|多單|空单|空單", row.get("text", ""), re.I)
            ],
            "author_scope_classification": {
                "explicit_major_or_cross_forex": scope_forex,
                "explicit_gold_or_xau": scope_gold,
            },
            "demo_pair_tokens": demo_pairs,
            "source_single_leg_pair_role": source_currency_role,
            "source_demo_cot_markets_from_review": demo_markets,
            "grouping_demo_instrument_markets_not_assumed_COT_legs": grouping_demo_markets,
            "explicit_cot_market_mentions_recomputed": source_cot_markets,
            "source_demo_leg_count": len(demo_markets),
            "source_demo_leg_class": _leg_class(demo_markets),
            "candidate_contract_markets_not_all_simultaneous_legs": candidate_markets,
            "candidate_contracts": reqs,
            "unknown_contract_codes": unknown_contract_codes,
            "demo_leg_mapping_gaps": unmapped_demo_markets,
            "eurusd_mapping": forex_mapping,
            "xauusd_mapping": gold_mapping,
            "grouping_demo_market_crosscheck": {
                "native_index_demo_text": idea.get("demo_instruments"),
                "grouping_demo_text": grouped.get("index_demo_instruments"),
                "source_demo_markets_agree": grouped.get("index_demo_instruments") == idea.get("demo_instruments"),
                "grouping_source_cot_markets": grouped.get("source_demo_cot_markets"),
                "mapping_candidates_include_each_demo_leg": not unmapped_demo_markets,
            },
            "eligibility": "NOT_SIGNED_BY_THIS_AUDIT",
        })

    if len(items) != 187:
        raise ValueError("report did not cover 187 unique keys")
    counts = {}
    for target in ("eurusd_mapping", "xauusd_mapping"):
        bucket = {}
        for item in items:
            state = item[target]["outcome"]
            bucket[state] = bucket.get(state, 0) + 1
        counts[target] = bucket
    body = {
        "schema": "cot-broad-symbol-independent-audit-v1",
        "scope": "Independent read-only mapping audit; no eligibility changes or strategy execution.",
        "input_sha256": {
            "native_index_raw": sha(index_raw),
            "semantic_review_raw": sha(semantic_raw),
            "contract_grouping_raw": sha(grouping_raw),
        },
        "native_index": {"path": str(index_path), "version": index.get("version"),
                         "scanned_at": index.get("scanned_at"), "idea_rows": len(index["ideas"]),
                         "source_packet_files_reparsed": len(parsed_cache)},
        "policy": [
            "A broad author scope is recorded separately from the COT markets used by the actual example/rule.",
            "A requirement-candidate list is a set of possible bindings, not proof that every listed market is used simultaneously.",
            "Per-key demonstrated legs require overlap between native demo instrument(s) and concrete requirement candidates; candidate sets are not simultaneous legs. Unsupported explicit metals remain unmapped.",
            "A single non-USD leg used as the base of a USD pair can be a same-role candidate for EURUSD only when the source also expressly includes major/cross FX; each needs human confirmation of signal thresholds/direction, and source currency values are never relabeled.",
            "A hypothetical same-role mapping is not a current release candidate unless target_symbol_matches_native_index is true; the formal index symbol and fingerprint govern.",
            "Current provider pair coverage is EUR for EURUSD and GOLD for XAUUSD; no USD COT contract or Silver contract is configured.",
            "No fixed AUD/NZD/CAD/GBP/JPY/CHF demo leg is relabeled to EUR, USD, or GOLD. Broad scope alone never signs eligibility.",
            "A pair requiring both base and quote COT legs cannot be declared executable for EURUSD/XAUUSD while USD is unavailable.",
        ],
        "summary": {"reviewed_keys": len(items),
                    "current_symbol_counts": {symbol: sum(1 for item in items if item["current_index_symbol"] == symbol)
                                              for symbol in ("EURUSD", "XAUUSD")},
                    "source_leg_classes": {cls: sum(1 for item in items if item["source_demo_leg_class"] == cls)
                                           for cls in ("single_explicit_COT_market", "two_explicit_COT_markets",
                                                       "multiple_explicit_COT_markets_review_needed",
                                                       "no_explicit_mapped_COT_market")},
                    "outcomes": counts,
                    "author_generalisability_is_not_trade_eligibility": True,
                    "source_text_verified_keys": sum(1 for item in items if item["source_bytes_and_semantic_evidence_verified"]),
                    "source_text_or_excerpt_mismatch_keys": sum(1 for item in items if not item["source_bytes_and_semantic_evidence_verified"]),
                    "no_registry_or_eligibility_write": True},
        "items": items,
    }
    body["report_sha256"] = sha(canonical(body))
    return body


def markdown(report: dict) -> str:
    summary = report["summary"]
    lines = ["# COT broad-scope / target-leg independent audit (2026-11-20)", "",
             "Read-only cross-check against the formal native inbox index and original packet SHA receipts. This report does not approve eligibility.", "",
             f"- Keys: {summary['reviewed_keys']} (native index raw SHA `{report['input_sha256']['native_index_raw']}`).",
             f"- Native symbols: {summary['current_symbol_counts']}.",
             f"- Explicit source demo COT legs: {summary['source_leg_classes']}.",
             "- COT provider target coverage: EURUSD→EUR only; XAUUSD→GOLD only. USD and Silver are unavailable.",
             "- Mapping outcomes are detailed per key in the JSON; broad-scope text is not a signed per-key market substitution.", "",
             "## Per-key source-to-target mapping", "",
             "| Key | Index symbol | Source demo | Scope | Source COT legs | EURUSD outcome | XAUUSD outcome | Fingerprint |",
             "|---|---|---|---|---|---|---|---|"]
    for item in report["items"]:
        scope = item["author_scope_classification"]
        scope_label = ("FX+Gold" if scope["explicit_major_or_cross_forex"] and scope["explicit_gold_or_xau"] else
                       "FX" if scope["explicit_major_or_cross_forex"] else
                       "Gold" if scope["explicit_gold_or_xau"] else "other/unclear")
        legs = ",".join(item["source_demo_cot_markets_from_review"]) or "unmapped/none"
        demo = (item.get("native_demo_instruments") or "").replace("|", "/")
        lines.append(f"| {item['key']} | {item['current_index_symbol']} | {demo[:80]} | {scope_label} | {legs} ({item['source_demo_leg_class']}) | {item['eurusd_mapping']['outcome']} | {item['xauusd_mapping']['outcome']} | `{item['native_index_fingerprint'][:12]}…` |")
    lines += ["", f"Report SHA-256: `{report['report_sha256']}`", ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--semantic-review", type=Path, default=DEFAULT_SEMANTIC)
    parser.add_argument("--grouping", type=Path, default=DEFAULT_GROUPING)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--markdown", type=Path, default=DEFAULT_MARKDOWN)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)
    report = build_report(args.index, args.semantic_review, args.grouping)
    rendered = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.check_only:
        old = json.loads(args.output.read_text(encoding="utf-8")) if args.output.is_file() else None
        if old != report:
            raise SystemExit("independent mapping report differs; rerun without --check-only to rebuild")
        print(report["report_sha256"])
        return
    args.output.write_text(rendered, encoding="utf-8")
    args.markdown.write_text(markdown(report), encoding="utf-8")
    print(report["report_sha256"])


if __name__ == "__main__":
    main()
