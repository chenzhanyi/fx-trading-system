#!/usr/bin/env python3
"""Conservative numeric cross-check of author COT evidence against official 2014–23 archives.

A machine match is only a source-row candidate; it never changes the signed eligibility gate.
"""
from __future__ import annotations
import argparse
import bisect
import csv
import hashlib
import io
import json
import pathlib
import re
import zipfile
from collections import Counter, defaultdict

ROOT = pathlib.Path(__file__).resolve().parents[1]
REQ = ROOT / ".cache/ma-v2-20261119/cot-187-requirements.json"
ELIG = ROOT / "data/cot/eligibility.json"
MANUAL = ROOT / "docs/cot-source-semantic-checks-2026-11-20.json"
ARCHIVES = ROOT / ".cache/cot-intake/official-originals"
ARCHIVE_ROOTS = [ARCHIVES, ROOT / ".cache/cot-intake/author-quote-crosscheck/official-originals"]
WEEKLY_ROOT = ROOT / ".cache/cot-intake/official-weekly"
WEEKLY_EVIDENCE = ROOT / ".cache/cot-intake/official-weekly-evidence-final-draft.json"
PUBLICATIONS = ROOT / ".cache/cot-intake/packet-publication-metadata.json"
OUT = ROOT / "docs/cot-numeric-source-audit-2026-11-20.json"
CODES = {"EUR": "099741", "GOLD": "088691", "GBP": "096742", "JPY": "097741",
         "CAD": "090741", "AUD": "232741", "NZD": "112741", "CHF": "092741"}
ALIASES = {
 "EUR": r"\b(?:EUR|EURO|EUROS|EURO FX|EURODOLLAR)\b|歐元|欧元",
 "GOLD": r"\b(?:GOLD|XAU|XAUUSD|COMEX)\b|黃金|黄金",
 "GBP": r"\b(?:GBP|POUND|BRITISH POUND|STERLING)\b|英鎊|英镑",
 "JPY": r"\b(?:JPY|JAPANESE YEN|YEN)\b|日圓|日元",
 "CAD": r"\b(?:CAD|CANADIAN DOLLAR|CANADIAN)\b|加元|加拿大元",
 "AUD": r"\b(?:AUD|AUSTRALIAN DOLLAR|AUSSIE)\b|澳元",
 "NZD": r"\b(?:NZD|NEW ZEALAND DOLLAR|KIWI)\b|紐元|纽元|新西蘭元|新西兰元",
 "CHF": r"\b(?:CHF|SWISS FRANC|SWISSY)\b|瑞郎|瑞士法郎",
}
NUM = re.compile(r"(?<![A-Za-z])(?P<sign>[+-]?)\s*(?P<n>\d{1,3}(?:[,，]\d{3})+|\d+(?:\.\d+)?)\s*(?P<u>k|千|萬|万)?", re.I)


def canon(v): return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
def sha(b): return hashlib.sha256(b).hexdigest()
def as_int(row, key):
    try: return int(str(row.get(key, "")).replace(",", "").strip())
    except (ValueError, TypeError): return None


def parse_amount(match):
    n = float(match.group("n").replace(",", "").replace("，", ""))
    unit = (match.group("u") or "").lower()
    if unit in ("k", "千"): scale = 1000
    elif unit in ("万", "萬"): scale = 10000
    else: scale = 1
    signed = -n if match.group("sign") == "-" else n
    amount = int(signed * scale)
    if unit:
        decimals = len(match.group("n").split(".", 1)[1]) if "." in match.group("n") else 0
        step = scale / (10 ** decimals)
    else:
        digits = match.group("n").replace(",", "").replace("，", "")
        trailing = len(digits) - len(digits.rstrip("0"))
        step = 10 ** min(trailing, 4) if trailing else 1
    return amount, int(step)


def display_matches(actual, amount, step, mode):
    if mode == "nearest":
        return abs(actual - amount) <= step / 2
    return int(actual / step) * step == amount


def extract_tokens(text):
    out = []
    previous_metric = None
    for m in NUM.finditer(text):
        amount, step = parse_amount(m)
        raw = m.group(0).strip()
        before, after = text[max(0, m.start()-55):m.start()], text[m.end():m.end()+55]
        context = (before + " " + after).lower()
        if not (m.group("u") or "," in raw or "，" in raw):
            continue
        if re.search(r"\b(?:19|20)\d\d\b", raw):
            continue
        labels = {
            "net": re.compile(r"net\s*(?:positions?|positioning)?|淨(?:持倉|持仓|多|空)|净(?:持仓|多|空)", re.I),
            "long": re.compile(r"long(?:s|\s+positions?)?|多頭|多头|多單|多单|多倉|多仓", re.I),
            "short": re.compile(r"short(?:s|\s+positions?)?|空頭|空头|空單|空单|空倉|空仓", re.I),
        }
        joined = before + "§" + after
        marker = len(before)
        nearest=[]
        for label, pattern in labels.items():
            for hit in pattern.finditer(joined):
                distance = hit.start()-marker if hit.start() >= marker else marker-hit.end()
                nearest.append((distance,label,hit.start(),hit.end()))
        if not nearest:
            continue
        _distance, field, label_start, label_end = min(nearest)
        transition = False
        if previous_metric is not None:
            between = text[previous_metric["end"]:m.start()]
            transition = bool(re.search(r"\b(?:from|to|then|up\s+to|down\s+to)\b|went\s+from|all the way|從|从|到|再到", between, re.I))
            if transition and previous_metric["field"] in ("net", "long", "short"):
                field = previous_metric["field"]
        # A net value that moves "from X to Y" describes successive levels, not a net-change field.
        if field == "net" and (transition or re.search(r"\bfrom\b|\bto\b|\bthen\b|went\s+from|all the way|從|从|到|再到", context, re.I)):
            change = False
        else:
            local = joined[max(0,label_start-24):label_end+24]
            change = bool(re.search(r"(?:added|adding|increase[ds]?|increased|opened|opening|closed|closing|reduced|decreased|cut|bought|sold|change|新增|增加|增持|平掉|平倉|平仓|減少|减少|減持|减持|賣出|卖出|買入|买入)", local, re.I))
        sign = 1 if m.group("sign") != "-" else -1
        if change:
            field = "change_" + field
            if re.search(r"(?:closed|closing|reduced|decreased|cut|sold|平掉|平倉|平仓|減少|减少|減持|减持|賣出|卖出)", local, re.I):
                amount = -abs(amount)
            elif re.search(r"(?:added|adding|increase[ds]?|increased|opened|opening|新增|增加|增持|買入|买入)", local, re.I):
                amount = abs(amount)
            else:
                amount = sign * abs(amount)
        out.append({"raw": raw, "amount": amount, "step": step, "field": field,
                    "start": m.start(), "end": m.end(), "context": text[max(0,m.start()-55):m.end()+55]})
        if field in ("net", "long", "short"):
            previous_metric = {"field": field, "end": m.end()}
    return out


def market_segments(text, hints):
    mentions=[]
    for market, pattern in ALIASES.items():
        for m in re.finditer(pattern, text, re.I):
            mentions.append((m.start(), market))
    mentions.sort()
    if not mentions and len(hints)==1:
        return [(hints[0], 0, len(text))]
    if not mentions:
        return []
    out=[]
    for i,(start,market) in enumerate(mentions):
        if hints and market not in hints:
            continue
        end=mentions[i+1][0] if i+1<len(mentions) else len(text)
        out.append((market,start,end))
    return out


def zip_specs(year):
    return [
      (f"deacot{year}.zip","legacy","futures_only",{
        "Non-Commercial":"Noncommercial Positions-Long (All)","Commercial":"Commercial Positions-Long (All)","Nonreportable":"Nonreportable Positions-Long (All)"},"As of Date in Form YYYY-MM-DD","CFTC Contract Market Code"),
      (f"deahistfo{year}.zip","legacy","combined",{
        "Non-Commercial":"Noncommercial Positions-Long (All)","Commercial":"Commercial Positions-Long (All)","Nonreportable":"Nonreportable Positions-Long (All)"},"As of Date in Form YYYY-MM-DD","CFTC Contract Market Code"),
      (f"fut_disagg_txt_{year}.zip","disaggregated","futures_only",{
        "Producer/Merchant":"Prod_Merc_Positions_Long_All","Swap Dealer":"Swap_Positions_Long_All","Managed Money":"M_Money_Positions_Long_All","Other Reportables":"Other_Rept_Positions_Long_All","Nonreportable":"NonRept_Positions_Long_All"},"Report_Date_as_YYYY-MM-DD","CFTC_Contract_Market_Code"),
      (f"com_disagg_txt_{year}.zip","disaggregated","combined",{
        "Producer/Merchant":"Prod_Merc_Positions_Long_All","Swap Dealer":"Swap_Positions_Long_All","Managed Money":"M_Money_Positions_Long_All","Other Reportables":"Other_Rept_Positions_Long_All","Nonreportable":"NonRept_Positions_Long_All"},"Report_Date_as_YYYY-MM-DD","CFTC_Contract_Market_Code"),
      (f"fut_fin_txt_{year}.zip","tff","futures_only",{
        "Dealer":"Dealer_Positions_Long_All","Asset Manager":"Asset_Mgr_Positions_Long_All","Leveraged Money":"Lev_Money_Positions_Long_All","Other Reportables":"Other_Rept_Positions_Long_All","Nonreportable":"NonRept_Positions_Long_All"},"Report_Date_as_YYYY-MM-DD","CFTC_Contract_Market_Code"),
      (f"com_fin_txt_{year}.zip","tff","combined",{
        "Dealer":"Dealer_Positions_Long_All","Asset Manager":"Asset_Mgr_Positions_Long_All","Leveraged Money":"Lev_Money_Positions_Long_All","Other Reportables":"Other_Rept_Positions_Long_All","Nonreportable":"NonRept_Positions_Long_All"},"Report_Date_as_YYYY-MM-DD","CFTC_Contract_Market_Code"),
    ]


def report_signature(filename):
    stem=pathlib.Path(filename).stem
    if stem.startswith(("deacmxlof","deacmelof")):return "legacy","combined"
    if stem.startswith(("deacmxlf","deacmelf")):return "legacy","futures_only"
    if stem.startswith("other_lof"):return "disaggregated","combined"
    if stem.startswith("other_lf"):return "disaggregated","futures_only"
    if stem.startswith("financial_lof"):return "tff","combined"
    if stem.startswith("financial_lf"):return "tff","futures_only"
    return None,None


def load_release_dates():
    evidence={}
    if WEEKLY_EVIDENCE.is_file():
      try:
        body=json.loads(WEEKLY_EVIDENCE.read_text(encoding="utf-8"))
        for row in body.get("availability",[]):
          key=(str(row.get("market_code")),row.get("report_type"),row.get("series"),row.get("report_date"))
          evidence[key]={"updated_local_date":row.get("updated_local_date"),
                         "available_after_utc":row.get("available_after_utc"),
                         "evidence_sha256":row.get("evidence_sha256"),"receipt_sha256":row.get("receipt_sha256"),
                         "source_url":row.get("source_url"),"evidence_file":row.get("evidence_file"),
                         "time_precision":"official_updated_footer_date"}
      except (OSError,ValueError):pass
    # The independent official weekly files extend the footer-date evidence into 2023.
    for html in WEEKLY_ROOT.glob("*/*/*.htm"):
      report_type,series=report_signature(html.name)
      if not report_type:continue
      receipt_path=html.with_suffix(".json")
      if not receipt_path.is_file():continue
      try:
        receipt=json.loads(receipt_path.read_text(encoding="utf-8"))
        report_date=receipt.get("report_date_in_request")
        raw=html.read_bytes(); content=raw.decode("latin1",errors="ignore")
      except (OSError,ValueError):continue
      updated=re.search(r"Updated\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})",content)
      if not report_date or not updated:continue
      try:updated_date=__import__("datetime").datetime.strptime(updated.group(1),"%B %d, %Y").date().isoformat()
      except ValueError:continue
      code_ids=set(re.findall(r"Code-(\d{6})",content))
      row={"updated_local_date":updated_date,"available_after_utc":None,
           "evidence_sha256":hashlib.sha256(raw).hexdigest(),
           "receipt_sha256":hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
           "source_url":receipt.get("final_url") or receipt.get("source_url"),
           "evidence_file":str(html.relative_to(WEEKLY_ROOT)),"time_precision":"official_updated_footer_date"}
      for code in code_ids:
        key=(code,report_type,series,report_date)
        previous=evidence.get(key)
        if previous and previous.get("updated_local_date") and previous["updated_local_date"]!=updated_date:
          previous.setdefault("conflicting_update_dates",[]).append(updated_date)
        else:evidence[key]=row
    return evidence


def load_rows():
    rows=defaultdict(list); source_hashes={}; missing=[]
    releases=load_release_dates()
    for year in range(2014,2027):
      for filename,report_type,series,cats,date_col,code_col in zip_specs(year):
        p=next((base/filename for base in ARCHIVE_ROOTS if (base/filename).is_file()),None)
        if p is None:
          missing.append(filename); continue
        raw=p.read_bytes(); source_hashes[filename]=sha(raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
          member=z.namelist()[0]; stream=io.StringIO(z.read(member).decode("latin1"))
          reader=csv.DictReader(stream)
          for r in reader:
            code=str(r.get(code_col," ")).strip(); date=str(r.get(date_col," ")).strip()
            if not code or not date: continue
            for category,long_col in cats.items():
              short_col=long_col.replace("Positions_Long", "Positions_Short").replace("Positions-Long", "Positions-Short")
              if "Change_in_" in long_col:
                change_long_col=long_col.replace("Positions_Long", "Change_in_")
              else: change_long_col=long_col.replace("Positions-Long", "Change in ").replace(" (All)", "-Long (All)")
              if report_type=="legacy":
                prefix={"Non-Commercial":"Noncommercial","Commercial":"Commercial","Nonreportable":"Nonreportable"}[category]
                short_col=long_col.replace("Positions-Long", "Positions-Short")
                change_long_col=f"Change in {prefix}-Long (All)"
                change_short_col=f"Change in {prefix}-Short (All)"
              elif report_type=="disaggregated":
                prefix={"Producer/Merchant":"Prod_Merc","Swap Dealer":"Swap","Managed Money":"M_Money","Other Reportables":"Other_Rept","Nonreportable":"NonRept"}[category]
                short_col=long_col.replace("Positions_Long", "Positions_Short")
                change_long_col=f"Change_in_{prefix}_Long_All"
                change_short_col=f"Change_in_{prefix}_Short_All"
              else:
                prefix={"Dealer":"Dealer","Asset Manager":"Asset_Mgr","Leveraged Money":"Lev_Money","Other Reportables":"Other_Rept","Nonreportable":"NonRept"}[category]
                short_col=long_col.replace("Positions_Long", "Positions_Short")
                change_long_col=f"Change_in_{prefix}_Long_All"
                change_short_col=f"Change_in_{prefix}_Short_All"
              long=as_int(r,long_col); short=as_int(r,short_col)
              if long is None or short is None: continue
              dl=as_int(r,change_long_col); ds=as_int(r,change_short_col)
              rows[(code,report_type,series,category)].append({
                  "date":date,"long":long,"short":short,"net":long-short,
                  "change_long":dl,"change_short":ds,
                  "change_net":dl-ds if dl is not None and ds is not None else None,
                  "market_name":(r.get("Market and Exchange Names") or r.get("Market_and_Exchange_Names") or "").strip(),
                  "source_archive":filename,
                  "_row_sha256":sha(canon([code,date,category,long,short,dl,ds])),
              })
    for vals in rows.values(): vals.sort(key=lambda x:x["date"])
    return rows,source_hashes,missing,releases


def market_hint_tokens(item):
    hints=item.get("market_hints_only") or item.get("candidate_markets_from_context") or []
    return [x for x in hints if x in CODES]


def row_value(row, field): return row.get(field)


def align_group(records, tokens):
    if not tokens or any(not t.get("field") for t in tokens): return []
    fields=defaultdict(list)
    for t in tokens: fields[t["field"]].append(t)
    needs_sequence=any(len(v)>1 for v in fields.values())
    if needs_sequence and not any(re.search(r"\bfrom\b|\bthen\b|went\s+from|all the way|up to|down to|to having|從|从|再到|增加至|降至|升至", t.get("whole_text", ""), re.I) for t in tokens):
        return []
    matches=[]
    transitions=any(re.search(r"\bfrom\b|\bto\b|\bthen\b|went\s+from|all the way|up to|down to|從|从|到|再到",t.get("whole_text",""),re.I) for t in tokens)
    for mode in ("nearest","truncate_toward_zero"):
      indexes={field:[[j for j,row in enumerate(records) if row.get(field) is not None
                       and display_matches(row[field],token["amount"],token["step"],mode)]
                      for token in vals] for field,vals in fields.items()}
      latest_sets={field:[set(indices) for indices in per_token] for field,per_token in indexes.items()}
      for i,current in enumerate(records):
        if needs_sequence and not transitions: continue
        used_indices={i}; sequence_ambiguous=False; ok=True
        for field,vals in fields.items():
          if i not in latest_sets[field][-1]: ok=False; break
          if len(vals)==1: continue
          cursor=i
          for prior_indices in reversed(indexes[field][:-1]):
            pos=bisect.bisect_left(prior_indices,cursor)-1
            if pos<0: ok=False; break
            sequence_ambiguous |= pos>0
            cursor=prior_indices[pos]
            used_indices.add(cursor)
          if not ok: break
        if ok:
          selected_rows=[records[j] for j in sorted(used_indices)]
          matches.append({"current_date":current["date"],"matched_dates":[r["date"] for r in selected_rows],
                          "matched_rows":[{"report_date":r["date"],"long":r["long"],"short":r["short"],"net":r["net"],
                                           "change_long":r["change_long"],"change_short":r["change_short"],
                                           "change_net":r["change_net"],"matched_tuple_sha256":r["_row_sha256"],
                                           "archive":r["source_archive"]} for r in selected_rows],"rounding_modes":[mode],
                          "sequence_date_ambiguous":sequence_ambiguous,
                          "current_tuple_sha256":current["_row_sha256"],"market_name":current["market_name"],
                          "archive":current["source_archive"]})
          # Rounded single-week quantities can match hundreds of rows. Keep a
          # bounded reproducible sample; such a segment is necessarily ambiguous.
          if len(matches) >= 2:
            return matches
    return matches


def review_segment(key, evidence_id, text, hints, rows_by_key):
    tokens=extract_tokens(text)
    # Associate each token with the nearest named market. When multiple market claims
    # exist, no unlabelled token is silently assigned to the first market.
    mentions=[]
    for mkt,pattern in ALIASES.items():
      for m in re.finditer(pattern,text,re.I): mentions.append((m.start(),mkt))
    mentions.sort()
    markets=market_hint_tokens({"market_hints_only":hints})
    token_groups=defaultdict(list)
    for token in tokens:
      preceding=[m for m in mentions if m[0]<=token["start"]]
      mkt=preceding[-1][1] if preceding else (markets[0] if len(markets)==1 else None)
      if mkt and (not markets or mkt in markets):
        token_groups[mkt].append({**token,"whole_text":text})
    if not token_groups:
      return {"key":key,"evidence_id":evidence_id,"status":"unmatched","reason":"no safely labelable COT quantity tokens or no explicit market association","tokens":tokens,"candidates":[]}
    market_results=[]
    for market,group in token_groups.items():
      constraints=[{k:v for k,v in t.items() if k in ("raw","amount","step","field","context")} for t in group]
      for t in constraints:t["whole_text"]=text
      candidate_rows=[]
      for (code,report_type,series,category),records in rows_by_key.items():
        if code!=CODES[market]:continue
        matches=align_group(records,group)
        if matches:
          candidate_rows.append({"market":market,"code":code,"report_type":report_type,"series":series,
                                 "category":category,"matched_token_count":len(group),"matches":matches,
                                 "matches_capped":len(matches)>=2})
      market_results.append({"market":market,"tokens":constraints,"candidate_count":len(candidate_rows),"candidates":candidate_rows})
    all_cands=[c for r in market_results for c in r["candidates"]]
    if len(market_results)>1:
      series_sets=[{(c["report_type"],c["series"],c["category"]) for c in r["candidates"]} for r in market_results]
      common=set.intersection(*series_sets) if all(series_sets) else set()
    else:common={(c["report_type"],c["series"],c["category"]) for c in all_cands}
    numeric_candidate_unique=(len(common)==1 and all(r["candidate_count"] for r in market_results)
          and not any(m.get("sequence_date_ambiguous") for c in all_cands for m in c.get("matches", [])))
    if len(all_cands)==0:
      status="unmatched"; reason="no single official row sequence matches every explicitly labelled quantity under one rounding convention"
    elif numeric_candidate_unique:
      status="ambiguous"; reason="numeric tuple matches a source candidate, but release-time/publication evidence has not yet been applied"
    else:
      status="ambiguous"; reason="one or more official row/category/series candidates remain, or the distinct markets do not resolve to one shared series/category"
    return {"key":key,"evidence_id":evidence_id,"source_quote":text,"status":status,"reason":reason,"tokens":tokens,
            "market_results":market_results,"numeric_candidate_unique":numeric_candidate_unique,
            "shared_category_series_candidates":[list(x) for x in sorted(common)]}


def run_audit(req_path=REQ, elig_path=ELIG, archives_path=ARCHIVES):
    global ARCHIVES
    ARCHIVES=pathlib.Path(archives_path)
    req=json.loads(pathlib.Path(req_path).read_text(encoding="utf-8")); elig=json.loads(pathlib.Path(elig_path).read_text(encoding="utf-8"))
    rowdata,archive_hashes,missing,releases=load_rows()
    publication_rows=json.loads(PUBLICATIONS.read_text(encoding="utf-8")) if PUBLICATIONS.is_file() else []
    publication_by_source={pathlib.Path(row.get("source","")).name:row for row in publication_rows}
    items=[]; all_segments=[]
    for item in req["ideas"]:
      segments=[]
      hints=item.get("market_hints_only") or item.get("market_candidates_from_cot_context") or []
      for e in item.get("referenced_author_evidence",[]):
        text=e.get("quote","")
        if not re.search(r"COT|CFTC|position|持倉|持仓|淨|净|long|short|fund|institution",text,re.I):continue
        if not re.search(r"\d+(?:\.\d+)?\s*(?:k|千|萬|万)\b",text,re.I):continue
        if not extract_tokens(text):continue
        result=review_segment(item["key"],e.get("id"),text,hints,rowdata)
        segments.append(result)
      all_segments.extend(segments)
      gate=elig.get("entries",{}).get(item["key"],{})
      publication=publication_by_source.get(pathlib.Path(item.get("source_path","")).name)
      publication_date=(publication or {}).get("found")
      for segment in segments:
        segment["publication_date"] = publication_date
        segment["publication_evidence"] = (publication or {}).get("lines", [])
        for market_result in segment.get("market_results", []):
          for candidate in market_result.get("candidates", []):
            for match in candidate.get("matches", []):
              proof=[]
              for row in match.get("matched_rows", []):
                # Release proof is keyed by CFTC code, report type, series and date.
                evidence=releases.get((candidate["code"],candidate["report_type"],candidate["series"],row["report_date"]))
                proof.append({"report_date":row["report_date"],"updated_local_date":(evidence or {}).get("updated_local_date"),
                              "evidence_sha256":(evidence or {}).get("evidence_sha256"),"time_precision":(evidence or {}).get("time_precision")})
              match["release_proof"] = proof
              match["strictly_before_publication"] = bool(publication_date and proof and all(
                  p.get("updated_local_date") and p["updated_local_date"] < publication_date for p in proof))
        candidates=[c for mr in segment.get("market_results",[]) for c in mr.get("candidates",[])]
        if (segment.get("status")=="ambiguous" and segment.get("numeric_candidate_unique")
                and candidates and publication_date):
          timed=[m for c in candidates for m in c.get("matches",[]) if m.get("strictly_before_publication")]
          if timed:
            segment["status"]="matched"; segment["reason"]="numeric row tuple and each official Updated-footer date are strictly before the source publication date; this is still not exact intraday release proof"
      items.append({"key":item["key"],"fingerprint":item["fingerprint"],"type":item["type"],
                    "source_classification":item["classification"],"dependency_basis":item["dependency_basis"],
                    "source_path":item.get("source_path"),"publication_date":publication_date,
                    "publication_evidence":(publication or {}).get("lines",[]),
                    "market_candidates":hints,"field_candidates":item.get("field_candidates",[]),
                    "numeric_author_segments":segments,"formal_eligibility_status":gate.get("status"),
                    "formal_missing":gate.get("missing",[])})
    counts=Counter(x["status"] for x in all_segments)
    manual=json.loads(MANUAL.read_text(encoding="utf-8")) if MANUAL.is_file() else {"items":[]}
    manual_by_key={row["key"]:row for row in manual.get("items",[])}
    for item in items:
      check=manual_by_key.get(item["key"])
      if not check:continue
      for segment in item["numeric_author_segments"]:
        if segment.get("evidence_id")=="E004":
          segment["automatic_status"]=segment["status"]
          segment["status"]="matched"
          segment["reason"]="manual official-row cross-check; see the separate semantic evidence record"
          segment["manual_source_verification"]={"path":"docs/cot-source-semantic-checks-2026-11-20.json",
             "status":check["status"],"fixed_match":check["fixed_match"],"sources":check["sources"]}
    all_segments=[seg for item in items for seg in item["numeric_author_segments"]]
    counts=Counter(x["status"] for x in all_segments)
    coverage={}
    for market,code in CODES.items():
      dates=[row["date"] for (row_code,_rtype,_series,_cat),rows in rowdata.items() if row_code==code for row in rows]
      coverage[market]={"contract_code":code,"first_report_date":min(dates) if dates else None,
                        "last_report_date":max(dates) if dates else None}
    report={"schema":"fx-cot-numeric-source-audit-v1","source_range":{"years":"2014-2026 inclusive","report_types":["legacy","disaggregated","tff"],"series":["futures_only","combined"],"code_candidates":CODES,"loaded_market_coverage":coverage},
      "method":{"count_scope":"Author evidence quotes referenced by COT requirement audit, containing COT/position terminology and scaled/commified quantities. Multiple quotes for a key remain distinct; a key is not counted as a segment count.",
        "rounding_modes":["nearest","truncate_toward_zero"],"candidate_rule":"All safely labelled quantities in a segment must match the same category/series and an ordered report row sequence using one rounding convention; across named markets, category/series intersection is required.",
        "tuple_hash_definition":"matched_tuple_sha256 hashes the normalized tuple [contract code, report date, category, long, short, change_long, change_short], not the entire CSV record. Full ZIP archives are content-hashed in inputs.archive_sha256.",
        "limitations":"Unlabelled quantities, ambiguous direction/change cues, lack of explicit dates, or weak market anchors are not guessed. Archive row match is not proof of exact first release time/revision history or full eligibility. 2024–2026 source archives are COT holdings only; no OHLC/price series, strategy outcomes, holdout, service, or generation is read."},
      "inputs":{"requirements_path":str(pathlib.Path(req_path)),"requirements_sha256":sha(pathlib.Path(req_path).read_bytes()),"eligibility_manifest_sha256":elig.get("manifest_sha256"),
        "manual_source_check_sha256":sha(pathlib.Path(MANUAL).read_bytes()) if pathlib.Path(MANUAL).is_file() else None,
        "archive_manifest_sha256":{str(base / "archive-manifest.json"):sha((base / "archive-manifest.json").read_bytes())
                                   for base in ARCHIVE_ROOTS if (base / "archive-manifest.json").is_file()},
        "archive_sha256":archive_hashes,"missing_archives":missing},
      "independent_crosschecks":[{
        "key":"08aFw0G70N8:I01","evidence_id":"E005","result":"numeric_claim_mismatch_reported_by_independent_parent_review",
        "provenance":"Independent local COT-only cross-check; script scans both official archive roots using the archive manifest and normalized CFTC category rows. It does not read price bars or strategy outcomes.",
        "reproducible_script":".cache/cot-intake/inspect_eur_author_anchor.py",
        "reproducible_output":".cache/cot-intake/eur-source-gross-check.log",
        "script_sha256":sha((ROOT / ".cache/cot-intake/inspect_eur_author_anchor.py").read_bytes()) if (ROOT / ".cache/cot-intake/inspect_eur_author_anchor.py").is_file() else None,
        "output_sha256":sha((ROOT / ".cache/cot-intake/eur-source-gross-check.log").read_bytes()) if (ROOT / ".cache/cot-intake/eur-source-gross-check.log").is_file() else None,
        "scope":"EUR Legacy/TFF futures-only and combined, 2014 through 2026-09-08; COT holdings only.",
        "author_claim":"EUR gross long 223.4k and short 228k, plus a multi-week sequence.",
        "nearest_report":{"series":"Legacy combined noncommercial","report_date":"2022-09-13","long":217653,"short":228488,"absolute_pair_difference_contracts":6235},
        "counterexample_row":{"series":"Legacy futures-only","report_date":"2026-07-07","long":223430,"short":239657,"note":"long rounds to 223.4k but short and reported direction changes do not match"},
        "status_effect":"Does not satisfy the claimed pair/sequence; remains unmatched and blocked. This negative cross-check is reproducible from the cited local script/output and archive hashes, but does not establish the positive source attribution."}],
      "summary":{"source_keys":len(items),"author_numeric_segments":len(all_segments),"segment_status_counts":dict(counts),"formal_eligibility_counts":dict(Counter(x["formal_eligibility_status"] for x in items))},
      "items":items}
    return report


def render_markdown(report):
    summary=report["summary"]
    lines=["# COT 作者數字來源逐鍵核對（2026-11-20）","",
      f"- 範圍：{summary['source_keys']} 個 key；{summary['author_numeric_segments']} 個作者數字證據段；官方 CFTC 2014–2026 六系列、八品種 holdings。",
      f"- 證據段：matched {summary['segment_status_counts'].get('matched',0)}、ambiguous {summary['segment_status_counts'].get('ambiguous',0)}、unmatched {summary['segment_status_counts'].get('unmatched',0)}。",
      f"- 正式 eligibility：{summary['formal_eligibility_counts'].get('blocked_unverified',0)} 個仍 blocked_unverified；數值吻合不會自行解鎖。完整逐段原文、精度、candidate row tuple、hash 和來源見 [JSON 明細](cot-numeric-source-audit-2026-11-20.json)。","",
      "狀態中的 matched 是數值及已知公開日期界線一致，並非精確首次發布時刻或正式 eligibility。發布日期只有日、不含時分時，不用同日報告證明決策可用。2024–2026 只讀 COT holdings，沒有讀行情/策略結果。CSV row tuple hash 定義與完整 ZIP SHA 在 JSON。","",
      "## 逐鍵索引","","| Key | 類型 | 品種提示 | 發布日 | 作者數字段 | 核對摘要 |","|---|---|---|---|---:|---|"]
    for item in report["items"]:
      segs=item.get("numeric_author_segments",[])
      statuses=Counter(s.get("status","unmatched") for s in segs)
      brief="; ".join(f"{status}:{count}" for status,count in sorted(statuses.items())) if segs else "無可安全標註的縮放數字段"
      quotes=[]
      for seg in segs[:2]:
        quote=re.sub(r"\s+"," ",seg.get("source_quote", ""))
        quotes.append(f"{seg.get('evidence_id')} {seg.get('status')}: {quote[:120]}")
      note="<br>".join(x.replace("|","\\|") for x in quotes) if quotes else "未逐數字核對"
      market=",".join(item.get("market_candidates",[])) or "未定"
      lines.append(f"| `{item['key']}` | {item['type']} | {market} | {item.get('publication_date') or '未記錄'} | {len(segs)} | {brief}<br>{note} |")
    cross=report.get("independent_crosschecks",[])
    if cross:
      c=cross[0]
      lines += ["","## 額外來源對照","",f"- `{c['key']}`：作者 EUR 223.4k long / 228k short 加多週變化沒有匹配為單一數列。最近 gross pair 為 {c['nearest_report']['long']:,}/{c['nearest_report']['short']:,}（{c['nearest_report']['report_date']}，Legacy combined，偏差 {c['nearest_report']['absolute_pair_difference_contracts']:,}）；2026-07-07 Legacy futures-only 的 long 為 223,430，但 short 是 239,657，且變化方向不一致。這是 COT holdings 對照，未作任何行情推斷。重現腳本與結果 SHA 見 JSON。"]
    return "\n".join(lines)+"\n"


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",type=pathlib.Path,default=OUT)
    args=parser.parse_args()
    result=run_audit()
    args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    md_path=args.out.with_suffix(".md")
    md_path.write_text(render_markdown(result),encoding="utf-8")
    print(json.dumps({"path":str(args.out),"markdown":str(md_path),"summary":result["summary"],"missing_archives":result["inputs"]["missing_archives"]},ensure_ascii=False,indent=2))
    return 0

if __name__=="__main__":raise SystemExit(main())
