"""規則單的未決問題 → 作答表單；用戶的答案 → 裁定文件（用戶原話逐字保存）。"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from ..stratgen.sheet import Q_ENGINE_GAP, SHEET_NAME, parse

OPT_RE = re.compile(r"[（(]([a-zA-Z]|[ivx]{1,4}|\d{1,2})[)）]\s*")
KEEP = "keep"            # 照現狀
FREE = "free"            # 只填自由文字
GAP_KEEP = "gap_keep"    # 引擎缺口：保留要求，等引擎支持
MAX_TEXT = 4000


def _sub(q, key: str) -> str:
    vals = []
    on = False
    for _, s in q.subs:
        t = s.strip().lstrip("-*").strip()
        m = re.match(r"^(原話|現狀|選項)\s*[:：]\s*(.*)$", t)
        if m:
            on = m.group(1) == key
            if on:
                vals.append(m.group(2))
        elif on:
            vals.append(t)
    return "\n".join(v for v in vals if v).strip()


def split_options(text: str) -> list[dict]:
    """「(a) …；(b) …」→ [{"key": "a", "text": "…"}]。拆不開就整段當一個選項。"""
    if not text:
        return []
    ms = list(OPT_RE.finditer(text))
    if len(ms) < 2:
        return [{"key": "1", "text": text.strip()}]
    out = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        body = text[m.end():end].strip().rstrip("；;。，,").strip()
        out.append({"key": m.group(1), "text": body})
    return out


def open_questions(code_dir: Path) -> list[dict]:
    p = Path(code_dir) / SHEET_NAME
    if not p.is_file():
        return []
    try:
        sh = parse(p)
    except Exception:                                 # 壞規則單：lint 會報，這裡給空
        return []
    out = []
    for q in sh.questions:
        out.append({"id": q.id, "required": "必答" in q.tags, "keepable": "可照現狀" in q.tags,
                    "engine_gap": Q_ENGINE_GAP in q.tags, "text": q.text,
                    "quote": _sub(q, "原話"), "current": _sub(q, "現狀"),
                    "options": split_options(_sub(q, "選項"))})
    return out


class RulingError(Exception):
    pass


def check_answers(questions: list[dict], answers: dict) -> dict:
    """答案：{Q1: {"choice": "a" | "keep" | "free" | "gap_keep", "text": "用戶原話"}}。必答題必須有答案。"""
    if not isinstance(answers, dict):
        raise RulingError("答案格式不對")
    by_id = {q["id"]: q for q in questions}
    clean = {}
    for qid, a in answers.items():
        if qid not in by_id:
            raise RulingError(f"規則單裡沒有未決問題 {qid}（規則單可能已經改過，請刷新）")
        if not isinstance(a, dict):
            raise RulingError(f"{qid} 的答案格式不對")
        choice = a.get("choice") or ""
        text = a.get("text") or ""
        if not isinstance(choice, str) or not isinstance(text, str):
            raise RulingError(f"{qid} 的答案格式不對")
        if len(text) > MAX_TEXT:
            raise RulingError(f"{qid} 的文字太長（上限 {MAX_TEXT} 字）")
        q = by_id[qid]
        keys = {o["key"] for o in q["options"]}
        if choice == "" and not text.strip():
            continue
        if choice not in keys | {KEEP, FREE, GAP_KEEP, ""}:
            raise RulingError(f"{qid} 沒有選項 {choice}")
        if choice == GAP_KEEP and not q["engine_gap"]:
            raise RulingError(f"{qid} 不是引擎缺口問題")
        if choice in (FREE, "") and not text.strip():
            raise RulingError(f"{qid} 選了自己填寫，但沒有寫內容")
        clean[qid] = {"choice": choice or FREE, "text": text}
    missing = [q["id"] for q in questions if q["required"] and q["id"] not in clean]
    if missing:
        raise RulingError("必答題還沒有回答：" + "、".join(missing))
    if not clean:
        raise RulingError("沒有任何答案")
    return clean


def gap_unresolved(questions: list[dict], answers: dict) -> list[str]:
    """引擎缺口問題裡，用戶選擇「保留要求」的，或沒有作答的 ⟹ 引擎做不到，流程停下。"""
    out = []
    for q in questions:
        if q["engine_gap"]:
            a = answers.get(q["id"])
            if a is None or a["choice"] == GAP_KEEP:
                out.append(q["id"])
    return out


def ruling_markdown(questions: list[dict], answers: dict, when: datetime | None = None,
                    extra_issues: list[str] | None = None, issues_heading: str | None = None) -> str:
    when = when or datetime.now(timezone.utc)
    by_id = {q["id"]: q for q in questions}
    L = [f"# 用戶裁定（{when:%Y-%m-%d %H:%M} UTC）", "",
         "由分析平台「策略生成」頁收集。每題的「用戶原話」是用戶在頁面上填寫的文字，逐字保存、未經改寫；"
         "「選擇」是用戶在頁面上點選的選項，選項文字照抄自規則單當時的未決問題。", ""]
    if extra_issues:
        L += [f"## {issues_heading or '實現時停下來報告的問題（供參考）'}", ""] + [f"- {x}" for x in extra_issues] + [""]
    for qid, a in answers.items():
        q = by_id.get(qid, {"text": "", "options": [], "current": ""})
        L.append(f"## {qid}　{q['text']}")
        L.append("")
        if a["choice"] == KEEP:
            L.append(f"- 選擇：照現狀（規則單當時的現狀：{q.get('current') or '—'}）")
        elif a["choice"] == GAP_KEEP:
            L.append("- 選擇：保留這條要求，等引擎以後支持（這次不往下做）")
        elif a["choice"] == FREE:
            L.append("- 選擇：沒有點選選項，只寫了文字")
        else:
            opt = next((o for o in q["options"] if o["key"] == a["choice"]), None)
            L.append(f"- 選擇：({a['choice']}) {opt['text'] if opt else ''}")
        if a["text"].strip():
            L.append("- 用戶原話：")
            L.append("")
            L += ["  > " + line for line in a["text"].split("\n")]
        L.append("")
    return "\n".join(L).rstrip() + "\n"


def write_ruling(code_dir: Path, text: str, when: datetime | None = None) -> Path:
    when = when or datetime.now(timezone.utc)
    src = Path(code_dir) / "來源"
    src.mkdir(parents=True, exist_ok=True)
    p = src / f"裁定-{when:%Y%m%d-%H%M%S}.md"
    n = 1
    while p.exists():
        n += 1
        p = src / f"裁定-{when:%Y%m%d-%H%M%S}-{n}.md"
    p.write_text(text, encoding="utf-8")
    return p
