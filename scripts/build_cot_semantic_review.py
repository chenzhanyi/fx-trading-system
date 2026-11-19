#!/usr/bin/env python3
"""Build the tracked per-key COT source-semantic review from immutable audit inputs."""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import json
import pathlib
from collections import Counter

ROOT = pathlib.Path(__file__).resolve().parents[1]
REQ = ROOT / ".cache/ma-v2-20261119/cot-187-requirements.json"
ELIG = ROOT / "data/cot/eligibility.json"
VERIFIED = ROOT / "docs/cot-source-semantic-checks-2026-11-20.json"
PUBLICATIONS = ROOT / ".cache/cot-intake/packet-publication-metadata.json"
OUT = ROOT / "docs/cot-187-semantic-review-2026-11-20.json"
MD = ROOT / "docs/cot-187-semantic-review-2026-11-20.md"
MANUAL_KEYS = {"1q2OhsZVCBU:I01", "-EmyT5j6rbg:I01"}
RUNTIME_CANDIDATES = {
    "1q2OhsZVCBU:I01": {
        "state": "candidate_not_signed",
        "author_demo_is_not_a_generic_threshold": True,
        "requirements": [{"id":"gold_noncommercial","contract_code":"088691","report_type":"legacy",
            "category":"noncommercial","series":"futures_only",
            "fields":["long","short","net","change_long","change_short"],
            "minimum_history_reports":1}],
        "decision_time_policy":"At each strategy decision, use only a verified official report for which available_at_utc, or a conservative verified available_after_utc bound, is strictly earlier than the decision timestamp. A publication/update date may support a conservative after-of-day bound when the source is not an intraday filter; do not use the report before that bound. Require exact release instant only if the source rule makes same-day/intraday timing material.",
        "source_rule_translation_candidate":{"technical_context":"XAUUSD monthly minor test at historical resistance; weekly impulse 0.382 retracement aligns with prior resistance turned support; daily green-red-green consolidation then breaks the inner red low into the confluence zone; enter long only after a 4H intraday bearish-to-bullish structure shift; target the daily M neckline.",
          "cot_filter":"Use the latest available weekly Legacy futures-only Non-Commercial gold report as a directional positioning filter: current net positioning increases, longs are added and shorts are closed. The COT report is COMEX Gold futures (088691) used as a proxy alongside XAUUSD spot/CFD price bars.",
          "explicit_numeric_threshold":None,"teaching_example_only":"The +15,000 long change, -26,600 short change, net +98k→+140k, and gross 230k long/90k short are the dated 2023-03-14 example. Do not encode these values or a minimum percentage as a general threshold.",
          "weekly_change_semantics":"CFTC change_long/change_short are the current report's week-over-week fields; report sequence/previous_report_date must be verified. One current report is sufficient for as-of fields; the CAD-style multi-row example elsewhere does not imply an eight-report gold lookback."},
        "rule_scope_note":"The rule itself is a technical setup plus a qualitative latest-week COT directional confirmation. E004's +15,000 long / -26,600 short, net 98k→140k and gross 230k/90k identify one teaching example, not a reusable threshold. Controlled generation must preserve the source's technical sequence; it cannot turn the example into a rule or loosen the qualitative condition.",
    },
    "-EmyT5j6rbg:I01": {
        "state":"candidate_not_signed",
        "author_demo_is_not_a_generic_threshold":True,
        "requirements":[
            {"id":"nzd_noncommercial","contract_code":"112741","report_type":"legacy","category":"noncommercial","series":"futures_only",
             "fields":["long","short","net","change_long","change_short"],"minimum_history_reports":1},
            {"id":"cad_noncommercial","contract_code":"090741","report_type":"legacy","category":"noncommercial","series":"futures_only",
             "fields":["long","short","net","change_long","change_short"],"minimum_history_reports":1},
        ],
        "decision_time_policy":"Use an official release only when its verified available_at_utc is strictly earlier than the decision timestamp; the decision timestamp must be strictly later than release availability. A publication date alone cannot establish intraday availability.",
        "rule_scope_note":"NZD change is one weekly report; CAD -21.2k→+10.3k endpoints are seven report intervals apart (eight report rows inclusive). The exact endpoint values are the author's dated demonstration, not a fixed general threshold. One-row data requirement only describes fields consumed per as-of lookup; the general CAD lookback/flip rule remains unsigned and must not infer an eight-report strategy lookback from these example endpoints.",
    },
}

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def canon(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()

def write_review(*, write=True):
    req = json.loads(REQ.read_text(encoding="utf-8"))
    elig = json.loads(ELIG.read_text(encoding="utf-8"))
    verified = json.loads(VERIFIED.read_text(encoding="utf-8"))
    vmap = {row["key"]: row for row in verified["items"]}
    publication_rows = json.loads(PUBLICATIONS.read_text(encoding="utf-8"))
    publications = {pathlib.Path(row["source"]).name: row for row in publication_rows}
    entries = elig["entries"]
    rows = []
    for source in req["ideas"]:
        key = source["key"]
        gate = entries.get(key)
        if gate is None:
            raise ValueError(f"eligibility is missing {key}")
        check = vmap.get(key)
        publication = publications.get(pathlib.Path(source["source_path"]).name)
        rows.append({
            "key": key,
            "source_fingerprint": source["fingerprint"],
            "source_path": source["source_path"],
            "author_publication_date": publication.get("found") if publication else None,
            "publication_date_evidence": publication.get("lines", []) if publication else [],
            "publication_time_limit":"原包只記日期時，release 當天是否先於影片發布仍待時間證據；不得把同日 COT 自動視為可用。",
            "idea_type": source["type"],
            "source_classification": source["classification"],
            "dependency_basis": source["dependency_basis"],
            "parent_cot_ids": source.get("parent_cot_ids", []),
            "candidate_markets_from_context": source.get("market_candidates_from_cot_context", []),
            "market_hints_only": source.get("market_hints_only", []),
            "candidate_report_categories": source.get("report_category_candidates", []),
            "required_fields_candidates": source.get("field_candidates", []),
            "runtime_contract_candidate": RUNTIME_CANDIDATES.get(key),
            "source_cot_evidence": source.get("cot_requirement_evidence", []),
            "parent_source_evidence": source.get("required_parent_evidence", []),
            "referenced_author_evidence": source.get("referenced_author_evidence", []),
            "author_evidence_limit": "索引摘要引文；沒有核驗原音/畫面，不視為獨立語義證明",
            "source_semantic_review": ({
                "state": "official_row_semantically_matched",
                "evidence_path": "docs/cot-source-semantic-checks-2026-11-20.json",
                "semantic_details": check["fixed_match"],
                "official_sources": check["sources"],
                "eligibility_remains_blocked": True,
                "unresolved_before_unlock": list(gate.get("missing") or []),
            } if check else {
                "state": "not_yet_individually_verified",
                "known_from_source_audit": {
                    "market_hints": source.get("market_hints_only", []),
                    "category_hints": source.get("report_category_candidates", []),
                    "field_hints": source.get("field_candidates", []),
                    "unresolved_before_unlock": source.get("unresolved_before_unlock", []),
                },
                "specific_blockers": list(gate.get("missing") or []),
                "week_semantics": "未逐份核對原句的報告日期、前一週距離與變化欄位；不可推測或配對相鄰週。",
                "eligibility_remains_blocked": True,
            }),
        })
    if len(rows) != 187 or len({x["key"] for x in rows}) != 187:
        raise ValueError("expected 187 unique source keys")
    if set(vmap) != MANUAL_KEYS:
        raise ValueError("manual source evidence set differs from the two reviewed keys")
    if any(row["source_semantic_review"]["eligibility_remains_blocked"] is not True for row in rows):
        raise ValueError("semantic review must never unlock eligibility")
    body = {
        "schema": "fx-cot-187-semantic-review-v1",
        "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "scope": {
            "source_inventory": "事前 COT 必要性盤點 187 個 key；177 main + 10 variant。",
            "review_count": 187,
            "individual_official_row_matches": 2,
            "not_yet_individually_verified": 185,
            "eligibility_state": "本輸出不簽核資格；原 eligibility.json 每筆仍為 blocked_unverified。",
            "exclusions": "不讀保留段/策略成績，不接正式服務，不解鎖生成或測試策略。",
        },
        "method": [
            "逐字引用的標籤欄位需對上官方 CFTC report category、report format/series、market code 與 as-of report date。",
            "同一個作者數列的多個數值必須在同一官方 row/相鄰週變化行一致吻合；不得逐值從不同日期、品種或類別拼接。",
            "net 僅在原文語義要求時按 long-short 重算；若作者給前後週或 change，日期須照原文距離核對。",
            "用一種一致精度慣例解釋整組文字（如向零截位或 nearest）；不得按數值挑選。",
            "檢查同週同品種的 legacy futures-only、legacy combined、disaggregated、TFF/其他報表作負控制；文字只寫泛稱時不推定類別。",
            "官方 weekly HTML、下載 receipt 與年度原始 archive SHA 記錄到逐鍵證據；資料核對與完整 eligibility 解鎖是兩道不同門。",
        ],
        "inputs": {
            "requirements_path": str(REQ.relative_to(ROOT)), "requirements_sha256": sha(REQ),
            "eligibility_path": str(ELIG.relative_to(ROOT)), "eligibility_manifest_sha256": elig["manifest_sha256"],
            "manual_checks_path": str(VERIFIED.relative_to(ROOT)), "manual_checks_sha256": sha(VERIFIED),
            "publication_metadata_path":str(PUBLICATIONS.relative_to(ROOT)),"publication_metadata_sha256":sha(PUBLICATIONS),
        },
        "summary": {
            "source_classification_counts": dict(Counter(x["source_classification"] for x in rows)),
            "dependency_basis_counts": dict(Counter(x["dependency_basis"] for x in rows)),
            "idea_type_counts": dict(Counter(x["idea_type"] for x in rows)),
            "semantic_review_counts": dict(Counter(x["source_semantic_review"]["state"] for x in rows)),
            "formal_eligibility_counts": dict(Counter(entries[x["key"]]["status"] for x in rows)),
            "market_hint_counts": dict(Counter(m for x in rows for m in x["market_hints_only"])),
            "field_hint_counts": dict(Counter(f for x in rows for f in x["required_fields_candidates"])),
            "report_category_hint_counts": dict(Counter(c for x in rows for c in x["candidate_report_categories"])),
        },
        "items": rows,
    }
    body["manifest_sha256"] = hashlib.sha256(canon(body)).hexdigest()
    lines = [
        "# COT 187 份逐鍵來源語義核對（2026-11-20）", "",
        f"盤點母數：{len(rows)} 個必要 COT key（177 main、10 variant）。已逐列核實官方數值來源 {len(MANUAL_KEYS)} 筆；另外 {len(rows)-len(MANUAL_KEYS)} 筆保留待核。所有 key 的正式資格目前仍是 `blocked_unverified`。", "",
        "## 逐鍵狀態", "",
        "| Key | 類型 | 市場提示 | 類別提示 | 欄位提示 | 語義核對 | 正式狀態/缺口 |", "|---|---|---|---|---|---|---|",
    ]
    def esc(v): return str(v).replace("|", "\\|").replace("\n", " ")
    for row in rows:
        sr = row["source_semantic_review"]
        state = "官方列已核（資格仍封鎖）" if sr["state"] == "official_row_semantically_matched" else "待逐列核對"
        gaps = sr.get("unresolved_before_unlock") or sr.get("specific_blockers") or []
        lines.append("| " + " | ".join(esc(v) for v in (
            row["key"], row["idea_type"], ", ".join(row["market_hints_only"]),
            ", ".join(row["candidate_report_categories"]), ", ".join(row["required_fields_candidates"]),
            state, "; ".join(gaps))) + " |")
    lines += ["", "## 核對規則與邊界", ""]
    lines += [f"- {rule}" for rule in body["method"]]
    lines += ["- 逐鍵 COT 原文摘錄、作者引文限制、來源分類與具體待核項在同目錄 JSON 中；JSON manifest SHA-256：`{}`。".format(body["manifest_sha256"]),
              "- 每個標示待核的 key 目前明列：報告種類/類別、官方原列與實際首次可用時間/修訂、2014 暖機覆蓋、as-of 截點與截位驗收及 freeze-worker 對照需補證；只完成部分項目時依實際未完成欄位保持阻擋。", "",
              "## 已核兩筆", "",
              "- `1q2OhsZVCBU:I01`：COMEX Gold 088691、Legacy futures-only、Non-Commercial、2023-03-14 與 2023-03-07 row/變化吻合。",
              "- `-EmyT5j6rbg:I01`：NZD 112741 相鄰週吻合；CAD 090741 的 -21.2k→+10.3k 為 2020-12-01 至 2021-01-19 多週跨度。NZD 單獨無法區分 combined；同句 CAD 數列排除 combined。",
              "- 兩筆來源 row/HTML/receipt/ZIP SHA、對照類別、日期與精度細節見 [`cot-source-semantic-checks-2026-11-20.json`](cot-source-semantic-checks-2026-11-20.json)。來源匹配不代表已完成 live provider、revision、availability、coverage、as-of 或 freeze/worker 資格。", ""]
    if write:
        OUT.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        MD.write_text("\n".join(lines), encoding="utf-8")
    return body

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="write the deterministic tracked JSON and Markdown")
    args = parser.parse_args()
    result = write_review(write=args.write)
    print(json.dumps({"json": str(OUT), "markdown": str(MD), "count": len(result["items"]),
                      "summary": result["summary"]}, ensure_ascii=False, indent=2))
