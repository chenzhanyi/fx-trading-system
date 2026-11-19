"""Generation dependencies that are not available to the current FX engine."""
from __future__ import annotations

import re

COT_LABEL = "需外部數據（COT），暫不可生成"

# Include common spellings and data-source aliases, while requiring strategy-use
# context so a passing mention or a quoted market statistic is not itself a block.
_COT = re.compile(
    r"(?<![A-Za-z0-9_])(?:COT|CFTC|commitments?\s+of\s+traders?|traders?\s+in\s+financial\s+futures|"
    r"non[- ]commercial(?:\s+(?:net\s+)?position(?:ing|s)?)?|noncommercial(?:\s+(?:net\s+)?position(?:ing|s)?)?)(?![A-Za-z0-9_])"
    r"|非商業(?:淨)?持倉|非商业(?:净)?持仓|交易者(?:持倉|持仓)(?:報告|报告)|持倉報告|持仓报告|"
    r"淨持倉|净持仓|淨多(?:頭|头)?|净多(?:头)?|淨空(?:頭|头)?|净空(?:头)?",
    re.I,
)
_OPTIONAL = re.compile(r"可選|可选|選擇性|选择性|optional|非必要|僅供參考|仅供参考|只作參考|只作参考|對照用|对照用|不作為必要|不作为必要|not\s+required", re.I)
_NEGATED = re.compile(
    r"(?:不使用|不用|不看|不依賴|不依赖|無需|无需|不需要|不採用|不采用|忽略|排除)\s*(?:任何)?\s*(?:COT|CFTC|非商業|非商业|非商業淨持倉|非商业净持仓|交易者持倉報告|交易者持仓报告|持倉報告|持仓报告|淨持倉|净持仓)"
    r"|(?:COT|CFTC|非商業淨持倉|非商业净持仓|交易者持倉報告|交易者持仓报告|持倉報告|持仓报告|淨持倉|净持仓)\s*(?:不使用|不用|不看|不依賴|不依赖|無需|无需|不需要|不作為.{0,4}條件|不作为.{0,4}条件)"
    r"|\b(?:do\s+not|does\s+not|don't|doesn't|never|without|ignore|exclude|not\s+use)\b[^。；;]{0,28}\b(?:COT|CFTC|commitments?\s+of\s+traders?|non[- ]commercial|noncommercial)\b",
    re.I,
)
_ACTION = re.compile(
    r"必須|必须|需要|依賴|依赖|根據|根据|基於|基于|以.{0,12}為|以.{0,12}为|"
    r"條件|条件|過濾|过滤|篩選|筛选|確認|确认|判斷|判断|方向|同向|反向|觸發|触发|入場|入场|"
    r"交易|開倉|开仓|建倉|建仓|做多|做空|才能|後才|后才|公布後|公布后|發布後|发布后|"
    r"強弱|强弱|轉強|转强|轉弱|转弱|趨勢|趋势|極值|极值|偏多|偏空|多頭|多头|空頭|空头|"
    r"利多|利空|一致|共振|驅動|驱动|支持|支撑|回補|回补|獲利了結|获利了结|"
    r"only\s+if|only\s+after|must|require(?:s|d)?|depend(?:s|ent)?\s+on|based\s+on|filter|screen|confirm|align|trigger|entry|open\s+(?:a\s+)?position|establish(?:ing)?\s+(?:a\s+)?position|trade\s+only|bullish|bearish|stronger|weaker|strength|weakness|trend|direction|extreme|profit[- ]taking|report\s+release",
    re.I,
)
_SENTENCE = re.compile(r"[^。！？!?；;\n]+(?:[。！？!?；;]|$)")


def _sentences(text: str):
    for line in (text or "").splitlines():
        for match in _SENTENCE.finditer(line):
            value = match.group(0).strip(" \t-•>|`")
            if value:
                yield value


def _match(text: str, *, rule_context: bool = False) -> str | None:
    for sentence in _sentences(text):
        # Separate clauses so an optional comparison in one clause cannot mask
        # a required data condition in another, nor make an incidental mention required.
        clauses = re.split(r"[，,；;]|\b(?:but|rather\s+than|whereas|while|however)\b|但|但是|然而|而非|不過|不过", sentence, flags=re.I)
        for clause in clauses:
            if not _COT.search(clause) or _OPTIONAL.search(clause) or _NEGATED.search(clause):
                continue
            if _ACTION.search(clause):
                return clause[:260]
    return None


def _structured_match(text: str) -> str | None:
    """Detect COT as part of an idea's structured strategy rule/core description.

    Idea core and rule fields are strategy-bearing fields. Their compressed prose
    often puts the COT condition and the entry clause in separate semicolon
    fragments; require both within the field, but do not treat a bare position
    statistic as a dependency.
    """
    if not _COT.search(text or "") or not _ACTION.search(text or ""):
        return None
    # Explicitly optional / non-use language around the sole COT mention wins.
    hits = []
    for sentence in _sentences(text):
        for clause in re.split(r"[，,；;]|\b(?:but|rather\s+than|whereas|while|however)\b|但|但是|然而|而非|不過|不过", sentence, flags=re.I):
            if _COT.search(clause):
                if _OPTIONAL.search(clause) or _NEGATED.search(clause):
                    continue
                if _ACTION.search(clause):
                    return clause[:260]
                hits.append(clause.strip())
    if hits:
        # Structured core/rules describe this idea's own conditions; a COT fact
        # and a trading action within that same field express the compressed link.
        return hits[0][:260]
    return None


def classify_manual(text: str) -> dict:
    """Classify free-form manual instructions/specifications for required COT use."""
    matched = _match(str(text or ""))
    blocked = matched is not None
    return {
        "blocked": blocked,
        "label": COT_LABEL if blocked else None,
        "reason": f"策略條件依賴 COT／持倉報告：{matched}" if matched else "未識別到必要 COT 外部數據依賴",
        "source": "manual_text",
        "evidence": [matched] if matched else [],
    }


def _idea_texts(idea: dict, *, inherited: bool = False):
    """Yield the idea's actual core and author rules, never handoff-only context."""
    for field, value in (idea.get("core") or {}).items():
        if value:
            yield (f"核心想法/{field}", str(value), False)
    for rule in idea.get("rules") or []:
        for field in ("stage", "content", "evidence"):
            value = rule.get(field)
            if value:
                yield (f"原作者規則/{rule.get('id') or '?'}", str(value), True)


def classify_idea(idea: dict, packet: dict) -> dict:
    """Classify an idea and required parent rules, excluding unrelated siblings."""
    ideas = {row.get("id"): row for row in (packet or {}).get("ideas") or [] if isinstance(row, dict)}
    relevant = [(idea, False)]
    seen = {idea.get("id")}
    # Parent chain is part of the child strategy's semantics. Traverse transitively.
    cursor = 0
    while cursor < len(relevant):
        current = relevant[cursor][0]
        cursor += 1
        for parent_id in re.findall(r"I\d{1,3}", str(current.get("parent") or "")):
            if parent_id not in seen and parent_id in ideas:
                seen.add(parent_id)
                relevant.append((ideas[parent_id], True))

    evidence_by_id = {str(e.get("id") or ""): e for e in (packet or {}).get("evidence") or [] if isinstance(e, dict)}
    evidence_hits = []
    for current, inherited in relevant:
        for label, value, rule_context in _idea_texts(current):
            hit = _structured_match(value) if label.startswith(("核心想法", "原作者規則")) else _match(value, rule_context=rule_context)
            if hit:
                evidence_hits.append({"source": f"{'母項/' if inherited else ''}{label}", "text": hit})
            # Follow only evidence refs attached to this idea/rule, and count them
            # only if the evidence itself describes use rather than COT data alone.
            for eid in re.findall(r"E\d{1,4}", value):
                ev = evidence_by_id.get(eid)
                if not ev:
                    continue
                quote = " ".join(str(ev.get(k) or "") for k in ("quote", "limit"))
                hit_ev = _match(quote)
                if hit_ev:
                    evidence_hits.append({"source": f"{'母項/' if inherited else ''}證據{eid}", "text": hit_ev})

    # A strategy title that joins COT with its trading method is a direct
    # dependency declaration even when the compressed title omits a verb.
    name = str(idea.get("name") or "")
    title_hit = _match(name)
    if not title_hit:
        # A strategy-specific title that explicitly joins COT to its model is
        # itself a dependency declaration; a passing title without a method cue
        # remains context-only.
        for title_clause in re.split(r"[，,；;]|\b(?:but|rather\s+than|whereas|while|however)\b|但|但是|然而|而非|不過|不过", name, flags=re.I):
            if (_COT.search(title_clause) and not _OPTIONAL.search(title_clause) and not _NEGATED.search(title_clause)
                    and re.search(r"策略|strategy|交易模型|交易系統|交易系统|過濾|过滤|同向|反向|強弱|强弱|共振|驅動|驱动", title_clause, re.I)):
                title_hit = title_clause[:260]
                break
    if title_hit:
        evidence_hits.append({"source": "想法名稱", "text": title_hit})

    blocked = bool(evidence_hits)
    return {
        "blocked": blocked,
        "label": COT_LABEL if blocked else None,
        "reason": f"想法或必要母項的交易條件依賴 COT／持倉報告：{evidence_hits[0]['text']}" if blocked else "未識別到必要 COT 外部數據依賴",
        "source": "idea_and_required_parents",
        "evidence": evidence_hits[:8],
    }
