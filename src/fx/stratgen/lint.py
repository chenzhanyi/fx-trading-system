"""python -m fx strategy lint：查規則單（對照模板寫法規定）+ 靜態查 strategy.py。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..data.config import CONFIG_DIR
from . import codecheck
from .sizing import SizingError, sheet_sizing
from .sheet import (CODE_NAME, FIXED_WORD, INFO_KEYS, NONE_WORDS, OPTIONAL_SECTIONS, PREFIX_SECTION,
                    Q_ENGINE_GAP, Q_LEVELS, Q_SUBITEMS, RULE_LOOSE_RE, _RANGE_ID_RE, param_default, param_range,
                    RULE_SECTIONS, SECTIONS, SHEET_NAME, SOURCES, TIMEFRAMES, BACKTICK_RE, IDENT_RE,
                    eval_lookback, file_sha256, lookback_names, parse, parse_number, sheet_sha256,
                    strip_source)

VAGUE_FILE = CONFIG_DIR / "含糊詞表.txt"

CHECKS = {
    "S01": "段落齊全、順序與模板一致",
    "S02": "基本信息各項齊全且取值合法",
    "S03": "代號與目錄名一致",
    "S04": "規則行格式與出處標記",
    "S05": "編號前綴與所在段落相符、編號不重複",
    "S06": "入場、止損、止盈與出場各至少一條",
    "S07": "入場段寫明做多／做空各需哪幾條",
    "S08": "規則正文沒有含糊詞",
    "S09": "規則正文的可調數字都用參數名",
    "S10": "規則正文反引號裡的名字都在參數表",
    "S11": "參數表每個參數都被規則或所需數據引用",
    "S12": "參數表格式（名稱、預設值、允許範圍、出處）",
    "S13": "所需數據（週期、回看根數）",
    "S14": "未決問題",
    "S15": "標〔AI補完〕的規則和參數都有補完記錄",
    "S16": "標〔用戶裁定〕的規則和參數都有裁定記錄",
    "S17": "來源材料",
    "S18": "狀態與凍結記錄一致",
    "S19": "全文不用 pip、point、小點、微點等別的點數單位（模板寫法規定第 11 條）",
    "S20": "參數表至少有一個可調的數字參數（調參是每個策略必經的一步）",
    "C00": "strategy.py 能解析，有 Strategy 類和 DEFAULTS",
    "C01": "規則編號與代碼標註一一對應",
    "C02": "DEFAULTS 與參數表逐項相同",
    "C03": "不訪問以底線開頭的屬性",
    "C04": "不用禁用的內置函數",
    "C05": "import 只用白名單",
    "C06": "不用系統時間和隨機數",
    "C07": "不讀寫文件",
    "C08": "DEFAULTS 之外沒有可調的字面數字",
    "C09": "只用系統 prompt 列出的 ctx 屬性",
    "C10": "點值與最小報價單位按品種從系統取，不寫死",
}
CODE_CHECKS = [k for k in CHECKS if k.startswith("C")]

# 規則正文裡不算「可調數字」的：0、1、2 這樣的結構性小整數（「第 1 根」「前 2 根」）。
# 週期名（M15、H4）、規則編號（E1）、反引號裡的內容先剔除再找數字。
STRUCTURAL_INTS = {0, 1, 2}
NO_TUNABLE_MSG = ("參數表沒有任何可調參數：數字門檻與開關都要給允許範圍（作者原值當預設值，範圍依參數含義合理給出）；"
                  "只有改了就不再是同一個想法的結構性常數才寫「固定」")
_NUM_IN_TEXT = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?%?(?![A-Za-z0-9_])")
_ID_IN_TEXT = re.compile(r"(?<![A-Za-z0-9_])[DEFSXPQ]\d+(?![A-Za-z0-9_])")
_SOURCES_TEXT = "〔原文〕〔轉述〕〔AI補完〕〔用戶裁定〕"


def ids_in(text: str) -> set[str]:
    """文字裡提到的規則編號（「F1–F7」這種範圍會展開）。"""
    out = set(_ID_IN_TEXT.findall(text))
    for m in _RANGE_ID_RE.finditer(text):
        a, b = int(m.group(2)), int(m.group(3))
        if a <= b <= a + 50:
            out.update(f"{m.group(1)}{i}" for i in range(a, b + 1))
    return out
_TF_IN_TEXT = re.compile(r"(?<![A-Za-z0-9_])(?:M1|M5|M15|M30|H1|H4|D1|W1|MN1)(?![A-Za-z0-9_])")
_ENUM_IN_TEXT = re.compile(r"[(（]\s*\d+\s*[)）]|第\s*\d+(?:\s*[、,，]\s*\d+)*\s*條")   # 條目序號 (1)、引用「第 4 條」
_ALLOWED_IN_BACKTICKS = {"max", "min", "abs", *TIMEFRAMES}
_PATH_SPAN = re.compile(r"^[^\s]*/[^\s]*$|^[^\s]+\.(md|ya?ml|py|json|txt|csv)$")   # 反引號裡的文件路徑不當參數


@dataclass
class Issue:
    level: str          # error / warning
    check: str
    msg: str
    where: str = ""     # 例：「規則單第 12 行（E1）」「strategy.py 第 30 行」

    def as_dict(self):
        return {"level": self.level, "check": self.check, "check_title": CHECKS.get(self.check, ""),
                "message": self.msg, "where": self.where}


@dataclass
class LintReport:
    code: str
    issues: list[Issue] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)
    skipped: dict = field(default_factory=dict)          # 檢查 → 跳過原因
    open_questions: list[str] = field(default_factory=list)
    question_levels: dict = field(default_factory=dict)     # 必答 / 可照現狀 / 引擎缺口 → [Q 編號]
    has_code: bool = False
    freeze: dict | None = None
    sheet_sha256: str | None = None
    code_sha256: str | None = None
    version: int | None = None

    @property
    def errors(self):
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self):
        return [i for i in self.issues if i.level == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def freezable(self) -> bool:
        return self.ok and not self.open_questions and self.has_code

    def passed(self) -> list[str]:
        bad = {i.check for i in self.issues}
        return [c for c in self.ran if c not in bad]

    def not_freezable_reasons(self) -> list[str]:
        out = []
        if self.errors:
            out.append("有錯誤")
        if self.open_questions:
            out.append("未決問題未清空（" + "、".join(self.open_questions) + "）")
        if not self.has_code:
            out.append("還沒有 strategy.py")
        return out

    def as_dict(self) -> dict:
        return {"code": self.code, "ok": self.ok, "freezable": self.freezable,
                "not_freezable_reasons": [] if self.freezable else self.not_freezable_reasons(),
                "errors": [i.as_dict() for i in self.errors],
                "warnings": [i.as_dict() for i in self.warnings],
                "passed": [{"check": c, "title": CHECKS[c]} for c in self.passed()],
                "skipped": [{"check": c, "title": CHECKS[c], "reason": r} for c, r in self.skipped.items()],
                "open_questions": self.open_questions, "question_levels": self.question_levels,
                "has_code": self.has_code,
                "version": self.version, "sheet_sha256": self.sheet_sha256, "code_sha256": self.code_sha256,
                "freeze": self.freeze}


def vague_words(path: Path = VAGUE_FILE) -> list[str]:
    words = []
    for s in Path(path).read_text(encoding="utf-8").splitlines():
        s = s.strip()
        if s and not s.startswith("#") and s not in words:
            words.append(s)
    return words


def _symbols() -> dict:
    from ..data import config
    return config.symbols()


def lint(code_dir: Path, *, symbols: dict | None = None, vague: list[str] | None = None) -> LintReport:
    code_dir = Path(code_dir)
    rep = LintReport(code_dir.name)
    sheet_path = code_dir / SHEET_NAME
    I = lambda lvl, c, m, w="": rep.issues.append(Issue(lvl, c, m, w))     # noqa: E741,E731
    if not sheet_path.is_file():
        I("error", "S01", f"找不到 {SHEET_NAME}", str(code_dir))
        rep.ran = ["S01"]
        return rep
    sh = parse(sheet_path)
    rep.sheet_sha256 = sheet_sha256(sheet_path)
    rep.version = sh.version
    code_path = code_dir / CODE_NAME
    rep.has_code = code_path.is_file()
    if rep.has_code:
        rep.code_sha256 = file_sha256(code_path)
    symbols = _symbols() if symbols is None else symbols
    vague = vague_words() if vague is None else vague

    def at(line, rid=None):
        return f"規則單第 {line} 行" + (f"（{rid}）" if rid else "")

    rep.ran = [k for k in CHECKS if k.startswith("S")]

    # S01 段落
    names = [s.name for s in sh.sections]
    if sh.title is None:
        I("error", "S01", "缺第一行的策略名稱標題（「# 名稱」）")
    for n in SECTIONS:
        if n not in names and n not in OPTIONAL_SECTIONS:
            I("error", "S01", f"缺段落「## {n}」")
    for n in names:
        if n not in SECTIONS:
            I("warning", "S01", f"模板裡沒有段落「## {n}」", at(sh.section(n).line))
    dup = {n for n in names if names.count(n) > 1}
    for n in sorted(dup):
        I("error", "S01", f"段落「## {n}」出現了不止一次")
    present = [n for n in names if n in SECTIONS]
    if not dup and present != [n for n in SECTIONS if n in present]:
        I("error", "S01", "段落順序與模板不同，應為：" + "、".join(SECTIONS))

    # S02 基本信息
    for k in INFO_KEYS:
        if k not in sh.info:
            I("error", "S02", f"基本信息缺「{k}」")
            continue
        line, v = sh.info[k]
        if not v:
            I("error", "S02", f"基本信息「{k}」沒填", at(line))
        elif k == "版本" and not re.fullmatch(r"[1-9]\d*", v):
            I("error", "S02", f"版本應為正整數，現在是「{v}」", at(line))
        elif k == "品種" and v not in symbols:
            I("error", "S02", f"品種「{v}」不在 config/symbols.yaml（可選 {'、'.join(symbols)}）", at(line))
        elif k == "判定週期" and v not in TIMEFRAMES:
            I("error", "S02", f"判定週期「{v}」不對，可選 {'、'.join(TIMEFRAMES)}", at(line))
        elif k == "類型" and v not in ("日內", "波段", "未指定"):
            I("error", "S02", f"類型只能寫「日內」「波段」或「未指定」，現在是「{v}」", at(line))
        elif k == "取整" and sh.info_value("品種") in symbols:
            want = symbols[sh.info_value("品種")].get("digits")
            got = [int(x) for x in re.findall(r"(\d+)\s*位", v)]
            if not got:
                I("error", "S02", f"「取整」要寫明小數位數，例如「按 {want} 位小數四捨五入，恰好一半進位」", at(line))
            elif want is not None and got[0] != int(want):
                I("error", "S02", f"「取整」寫的是 {got[0]} 位，config/symbols.yaml 裡 {sh.info_value('品種')} 的 digits 是 {want}",
                  at(line))
        elif k == "點" and sh.info_value("品種") in symbols:
            pip = symbols[sh.info_value("品種")].get("pip_size")
            nums = [parse_number(x) for x in re.findall(r"\d+(?:\.\d+)?", v)]
            if pip is not None and not any(x is not None and float(x) == float(pip) for x in nums):
                I("warning", "S02", f"「點」沒寫出 {sh.info_value('品種')} 的點值 {pip}（config/symbols.yaml 的 pip_size）",
                  at(line))
        elif k == "狀態" and v not in ("草稿", "已凍結"):
            I("error", "S02", f"狀態只能寫「草稿」或「已凍結」，現在是「{v}」", at(line))
        elif k == "代號" and not re.fullmatch(r"[a-z][a-z0-9_]*", v):
            I("error", "S02", f"代號只能用小寫英文、數字、底線（英文開頭），現在是「{v}」", at(line))

    try:
        sheet_sizing(sh, spec=symbols.get(sh.info_value("品種")))
    except SizingError as exc:
        I("error", "S02", str(exc), at(exc.line))

    # S03 代號
    cv = sh.info_value("代號")
    if cv is not None and cv != code_dir.name:
        I("error", "S03", f"代號「{cv}」與目錄名「{code_dir.name}」不一致", at(sh.info["代號"][0]))
    elif cv is None:
        rep.skipped["S03"] = "基本信息沒有代號"

    # S04 規則行格式與出處
    for line, sec, s in sh.bad_rule_lines:
        m = RULE_LOOSE_RE.match(s)
        if m and "〔" not in s[m.end():m.end() + 2]:
            I("error", "S04", f"規則 {m.group(1)}{m.group(2)} 缺出處標記，格式應為「- **{m.group(1)}{m.group(2)}**〔原文〕規則內容」",
              at(line))
        else:
            I("error", "S04", f"「{sec}」段裡這一行不是規則格式（應為「- **E1**〔原文〕規則內容」）：{s[:40]}", at(line))
    for r in sh.rules:
        if r.source not in SOURCES:
            I("error", "S04", f"出處「〔{r.source}〕」不對，只能是{_SOURCES_TEXT}", at(r.line, r.id))
        if not r.text:
            I("error", "S04", "規則內容是空的", at(r.line, r.id))
    for line, s in sh.bad_question_lines:
        I("error", "S04", f"未決問題格式應為「- **Q1**〔必答〕問題…」：{s[:40]}", at(line))
    for line, s in sh.bad_ruling_lines:
        I("error", "S04", f"裁定記錄格式應為「- **Q1**（2026-01-31）用戶裁定：…」：{s[:40]}", at(line))
    for line, s in sh.bad_ai_lines:
        I("error", "S04", f"AI 補完記錄格式應為「- **E2**（2026-01-31）補了什麼…」：{s[:40]}", at(line))

    # S05 前綴與段落、重複
    seen = {}
    for r in sh.rules + sh.questions:
        want = RULE_SECTIONS.get(r.section, "Q")
        if r.prefix != want:
            right = PREFIX_SECTION.get(r.prefix, "未決問題" if r.prefix == "Q" else None)
            hint = f"，{r.prefix} 開頭的應放在「{right}」段" if right else f"，「{r.section}」段的編號應以 {want} 開頭"
            I("error", "S05", f"編號 {r.id} 放錯段落{hint}", at(r.line, r.id))
        if r.id in seen:
            I("error", "S05", f"編號 {r.id} 重複（第 {seen[r.id]} 行已用過）", at(r.line, r.id))
        else:
            seen[r.id] = r.line
    resolved_q = {rec.key for rec in sh.rulings}
    for q in sh.questions:
        if q.id in resolved_q:
            I("error", "S05", f"{q.id} 已在裁定記錄裡，應從未決問題移走", at(q.line, q.id))

    # S06 條數
    act = sh.active_rules
    for pre, sec in (("E", "入場"), ("S", "止損"), ("X", "止盈與出場")):
        if not any(r.prefix == pre and r.section == sec for r in act):
            I("error", "S06", f"「{sec}」段至少要有一條規則（{pre}1…）")
    for sec in ("定義", "過濾", "倉位"):
        sc = sh.section(sec)
        if sc and not any(r.section == sec for r in sh.rules) and not sc.says_none():
            I("error", "S06", f"「{sec}」段沒有規則，也沒寫「無」", at(sc.line))

    # S07 做多／做空組合
    sc = sh.section("入場")
    if sc:
        combo = [(n, s) for n, s in sc.body
                 if n not in sc.item_lines and ("做多" in s or "做空" in s)]
        if not combo:
            I("error", "S07", "入場段沒寫做多和做空各需要哪幾條同時成立（例如「做多：E1、E2 同時成立。」）",
              at(sc.line))
        ids_all = {r.id for r in sh.rules}
        used = set()
        for n, s in combo:
            for rid in sorted(x for x in ids_in(s) if x[0] in "EF"):
                used.add(rid)
                if rid not in ids_all:
                    I("error", "S07", f"組合說明引用了不存在的 {rid}", at(n))
                elif rid in sh.deleted_ids:
                    I("error", "S07", f"組合說明引用了已刪除的 {rid}", at(n))
        cited = {}                                  # 被別的規則按編號引用（如「按 E2 找結構點」）也不算遺漏
        for r in act:
            for x in ids_in(r.full_text) - {r.id}:
                cited.setdefault(x, r.id)
        for r in act:
            if r.prefix in "EF" and combo and r.id not in used and r.id not in cited:
                I("warning", "S07", f"{r.id} 既沒有出現在做多／做空的組合說明裡，也沒有被別的規則引用",
                  at(r.line, r.id))

    # S08 含糊詞；S09 數字；S10 反引號名字
    pmap = sh.param_map()
    referenced: set[str] = set()
    for r in act:
        plain = BACKTICK_RE.sub(" ", r.full_text)
        hits = [w for w in vague if w in plain]
        if hits:
            I("error", "S08", f"規則正文有含糊詞「{'」「'.join(hits)}」；請給出數字或參數名", at(r.line, r.id))
        t = _ENUM_IN_TEXT.sub(" ", _TF_IN_TEXT.sub(" ", _ID_IN_TEXT.sub(" ", plain)))
        for tok in dict.fromkeys(m.group(0) for m in _NUM_IN_TEXT.finditer(t)):
            v = parse_number(tok.rstrip("%"))
            if tok.endswith("%") or not (isinstance(v, int) and v in STRUCTURAL_INTS):
                I("warning", "S09", f"正文直接寫了數字「{tok}」；可調的數字應進參數表、正文用反引號引用參數名",
                  at(r.line, r.id))
        for span in BACKTICK_RE.findall(r.full_text):
            if _PATH_SPAN.match(span.strip()):
                continue
            for name in IDENT_RE.findall(span):
                if name in _ALLOWED_IN_BACKTICKS:
                    continue
                if name not in pmap:
                    I("error", "S10", f"反引號裡的 `{name}` 不在參數表裡", at(r.line, r.id))
                else:
                    referenced.add(name)

    # S12 參數表
    sc = sh.section("參數表")
    if sc is not None and not sh.params and not sc.says_none():
        I("warning", "S12", "參數表是空的", at(sc.line))
    for line, s in sh.bad_param_lines:
        I("error", "S12", f"參數表這一行不是五欄（名稱｜預設值｜允許範圍｜含義｜出處）：{s[:40]}", at(line))
    names_seen = set()
    for p in sh.params:
        w = at(p.line, p.name)
        if not re.fullmatch(r"[a-z][a-z0-9_]*", p.name):
            I("error", "S12", f"參數名「{p.name}」只能用小寫英文、數字、底線（英文開頭）", w)
        if p.name in names_seen:
            I("error", "S12", f"參數 {p.name} 重複", w)
        names_seen.add(p.name)
        dv = param_default(p)
        if dv is None:
            I("error", "S12", f"{p.name} 的預設值「{p.default_raw}」不是數字或 true/false", w)
        rg = param_range(p)
        if isinstance(dv, bool) and rg is None:
            I("error", "S12", f"{p.name} 的開關範圍應寫成「false–true」或「{FIXED_WORD}」", w)
        elif rg is None and p.range_raw.strip() != FIXED_WORD:
            I("error", "S12", f"{p.name} 的允許範圍「{p.range_raw}」格式不對，應寫成「最小–最大」（中間是長橫「–」，"
                              f"例如 5–20），或寫「{FIXED_WORD}」", w)
        elif rg is not None:
            lo, hi = rg
            if lo > hi:
                I("error", "S12", f"{p.name} 的允許範圍最小值大於最大值", w)
            if dv is not None:
                if not lo <= dv <= hi:
                    I("error", "S12", f"{p.name} 的預設值 {dv} 不在允許範圍 {p.range_raw} 內", w)
                if isinstance(dv, int) and not (isinstance(lo, int) and isinstance(hi, int)):
                    I("error", "S12", f"{p.name} 的預設值是整數，允許範圍兩端也要寫整數", w)
        if not p.meaning:
            I("error", "S12", f"{p.name} 沒寫含義", w)
        src = strip_source(p.source_raw)
        if src is None:
            I("error", "S12", f"{p.name} 的出處「{p.source_raw}」格式不對，應寫{_SOURCES_TEXT}之一", w)
        elif src not in SOURCES:
            I("error", "S12", f"{p.name} 的出處「〔{src}〕」不對，只能是{_SOURCES_TEXT}", w)

    # S20 至少一個可調的數字參數（用戶 2026-12-08 裁定：調參是每個策略必經的一步，取消參數全固定的直評路徑）。
    # 只對草稿報錯：已凍結的舊版本由轉調參流程另行升版，不因這條規則變成格式錯誤。
    tunable = [p for p in sh.params
               if not isinstance(param_default(p), bool) and isinstance(param_default(p), (int, float))
               and (rg := param_range(p)) is not None and rg[0] < rg[1]]
    if sh.section("參數表") is not None and not tunable and not sh.bad_param_lines:
        level = "warning" if (sh.info_value("狀態") or "").strip() == "已凍結" else "error"
        I(level, "S20", NO_TUNABLE_MSG, at(sh.section("參數表").line))

    # S13 所需數據
    sc = sh.section("所需數據")
    if sc is not None and not sh.data_rows:
        I("error", "S13", "所需數據沒有任何一行（週期｜回看根數｜用途）", at(sc.line))
    for line, s in sh.bad_data_lines:
        I("error", "S13", f"所需數據這一行不是三欄（週期｜回看根數｜用途）：{s[:40]}", at(line))
    defaults = {p.name: parse_number(p.default_raw) for p in sh.params if parse_number(p.default_raw) is not None}
    for d in sh.data_rows:
        if d.tf not in TIMEFRAMES:
            I("error", "S13", f"所需數據的週期「{d.tf}」不對，可選 {'、'.join(TIMEFRAMES)}", at(d.line))
        for n in lookback_names(d.lookback):
            if n in pmap:
                referenced.add(n)
        for span in BACKTICK_RE.findall(d.purpose):
            referenced.update(x for x in IDENT_RE.findall(span) if x in pmap)
        try:
            eval_lookback(d.lookback, defaults)
        except ValueError as e:
            I("error", "S13", str(e), at(d.line))
    tf = sh.info_value("判定週期")
    if tf in TIMEFRAMES and sh.data_rows and tf not in {d.tf for d in sh.data_rows}:
        I("warning", "S13", f"所需數據裡沒有判定週期 {tf}", at(sc.line) if sc else "")

    # S11 參數都被引用
    for p in sh.params:
        if p.name not in referenced:
            I("error", "S11", f"參數 {p.name} 沒有被任何規則或所需數據引用", at(p.line, p.name))

    # S14 未決問題
    sc = sh.section("未決問題")
    if sc is not None:
        if sh.questions:
            rep.open_questions = [q.id for q in sh.questions]
            rep.question_levels = {k: [] for k in (*Q_LEVELS, Q_ENGINE_GAP)}
        for q in sh.questions:
            w = at(q.line, q.id)
            levels = [t for t in q.tags if t in Q_LEVELS]
            other = [t for t in q.tags if t not in Q_LEVELS and t != Q_ENGINE_GAP]
            if len(levels) != 1:
                I("error", "S14", f"{q.id} 要標且只標一個〔必答〕或〔可照現狀〕"
                                  f"（現在是 {''.join('〔' + t + '〕' for t in q.tags) or '沒有標記'}）", w)
            else:
                rep.question_levels[levels[0]].append(q.id)
            if Q_ENGINE_GAP in q.tags:
                rep.question_levels[Q_ENGINE_GAP].append(q.id)
            for t in other:
                I("error", "S14", f"{q.id} 的標記〔{t}〕不認得，只能是〔必答〕〔可照現狀〕〔引擎缺口〕", w)
            if not q.text:
                I("error", "S14", f"{q.id} 沒寫問題是什麼", w)
            heads = [re.sub(r"^[-*]\s*", "", t.strip()) for _, t in q.subs]
            for k in Q_SUBITEMS:
                if not any(h.startswith(k) for h in heads):
                    I("error", "S14", f"{q.id} 缺子項「{k}：…」（未決問題下面要有原話、現狀、選項三個子項）", w)
        if not sh.questions and not sc.says_none():
            I("error", "S14", "未決問題段沒有問題，也沒寫「無」", at(sc.line))

    # S15 / S16 記錄對應
    for name, src, records, check in (("AI 補完記錄", "AI補完", sh.ai_notes, "S15"),
                                      ("裁定記錄", "用戶裁定", sh.rulings, "S16")):
        sc = sh.section(name)
        if sc is not None and not records and not sc.says_none():
            I("error", check, f"「{name}」段沒有記錄，也沒寫「無」", at(sc.line))
        if check == "S15":
            keys = set().union(*(r.keys for r in records)) if records else set()
            covered = lambda key: key in keys                                   # noqa: E731
        else:
            blob = " ".join(r.text for r in records)
            covered = lambda key: re.search(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])", blob)  # noqa: E731
        for r in sh.rules:
            if r.source == src and not covered(r.id):
                I("error", check, f"{r.id} 標了〔{src}〕，但「{name}」裡沒有對應條目", at(r.line, r.id))
        for p in sh.params:
            if strip_source(p.source_raw) == src and not covered(p.name):
                I("error", check, f"參數 {p.name} 標了〔{src}〕，但「{name}」裡沒有對應條目", at(p.line, p.name))
        if check == "S15":
            known = {r.id for r in sh.rules}
            for rec in records:
                if (rec.keys & set(pmap)) and not rec.key.lstrip().startswith("參數"):
                    I("warning", check, f"補完記錄「{rec.key}」提到了參數，參數的補完記錄要以「參數」開頭"
                                        f"（例如「- **參數 fast、slow**（日期）…」）", at(rec.line))
                for k in sorted(x for x in rec.keys if re.fullmatch(r"[DEFSXP]\d+", x) and x not in known):
                    I("warning", check, f"補完記錄提到的 {k} 在規則裡找不到", at(rec.line))
        else:
            for rec in records:
                if not re.match(r"Q\d+", rec.key):
                    I("error", check, f"裁定記錄應以未決問題編號開頭（- **Q1**（日期）…），現在是 {rec.key}", at(rec.line))

    # S17 來源
    src_dir = code_dir / "來源"
    if not src_dir.is_dir() or not any(p for p in src_dir.iterdir() if not p.name.startswith(".")):
        I("warning", "S17", "來源/ 目錄不存在或是空的；原始材料應放在這裡（只增不改）")
    sc = sh.section("來源")
    if sc is not None and not sc.content():
        I("error", "S17", "「來源」段是空的", at(sc.line))
    elif sc is not None:
        long = [n for n, s in sc.content() if not s.lstrip().startswith(("-", "|", "*"))
                and len(re.sub(r"\s", "", s)) > 200]
        for n in long:
            I("warning", "S17", "思路概述超過 200 字", at(n))

    # S18 凍結一致性
    _check_freeze(rep, sh, code_dir, I, at)

    # S19 別的點數單位
    for line, word in other_unit_hits(sheet_path.read_text(encoding="utf-8")):
        I("error", "S19", f"出現了「{word}」：全文的點只用基本信息裡定義的「點」，不許用 pip、pips、point、points、"
          "小點、微點（模板寫法規定第 11 條）", at(line))

    # 代碼
    if rep.has_code:
        rep.ran += CODE_CHECKS
        active_ids = {r.id for r in act}
        tparams = None if any(i.check == "S12" and i.level == "error" for i in rep.issues) \
            else codecheck.table_params(sh.params)
        if tparams is None:
            rep.skipped["C02"] = "參數表本身有錯，先改參數表"
        for f in codecheck.check_code(code_path.read_text(encoding="utf-8-sig"), sheet_ids=active_ids,
                                      deleted_ids=sh.deleted_ids, params=tparams,
                                      cot_bound=has_cot_binding(code_dir)):
            I(f.level, f.check, f.msg, f"strategy.py 第 {f.line} 行" if f.line else "strategy.py")
    else:
        for c in CODE_CHECKS:
            rep.skipped[c] = "還沒有 strategy.py"
    return rep


def has_cot_binding(code_dir: Path) -> bool:
    """任務目錄有沒有已核准的 COT 契約：凍結記錄的 current.cot_binding，或流程狀態的收件綁定。

    這裡只決定 lint 是否放行 ctx.cot；綁定本身的核實（資格清單、封存原件、宣告逐鍵相同）在 loader／verify／凍結。
    """
    code_dir = Path(code_dir)
    for name, pick in (("凍結.json", lambda d: (d.get("current") or {}).get("cot_binding")),
                       ("流程狀態.json", lambda d: ((d.get("source_capture") or {}).get("cot_binding")
                                                 or (d.get("origin") or {}).get("cot_binding")))):
        p = code_dir / name
        try:
            if p.is_file() and not p.is_symlink():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(pick(data), dict):
                    return True
        except (OSError, ValueError, UnicodeError, AttributeError):
            continue
    return False


_OTHER_UNIT_RE = re.compile(r"(?<![A-Za-z0-9_])(?:pips?|points?)(?![A-Za-z0-9_])|小點|微點", re.I)


def other_unit_hits(text: str) -> list[tuple[int, str]]:
    """規則單裡別的點數單位：(行號, 原詞)。反引號裡的內容（參數名，如 `entry_rev_pips`）和
    參數表第一欄（名稱）不算；英文按獨立詞、大小寫不敏感（entry_rev_pips 這種帶底線的名字本身也不會命中）。"""
    out = []
    section = None
    for n, raw in enumerate(text.splitlines(), 1):
        if raw.startswith("## "):
            section = raw[3:].strip()
        line = BACKTICK_RE.sub(" ", raw)
        if section == "參數表" and line.lstrip().startswith("|"):
            cells = line.strip().strip("|").split("|")
            line = "|".join(cells[1:])
        for m in _OTHER_UNIT_RE.finditer(line):
            out.append((n, m.group(0)))
    return out


def _check_freeze(rep: LintReport, sh, code_dir: Path, I, at):
    from .freeze import read_freeze
    status_line = sh.info.get("狀態", (None, None))
    status = status_line[1]
    sw = at(status_line[0]) if status_line[0] else ""
    fz = read_freeze(code_dir)
    cur = fz.get("current") if fz else None
    if not cur:
        rep.freeze = {"status": "unfrozen", "label": "未凍結"}
        if status == "已凍結":
            I("error", "S18", "狀態寫「已凍結」，但沒有凍結記錄（凍結.json）；凍結只能由 freeze 命令做", sw)
        return
    same = (cur.get("sheet_sha256") == rep.sheet_sha256
            and cur.get("code_sha256") == (rep.code_sha256 if rep.has_code else None))
    v0 = cur.get("version")
    used_ids = set()
    for h in fz.get("history", []):
        used_ids.update(h.get("rule_ids", []))
    have = {r.id for r in sh.rules} | {q.id for q in sh.questions} | {rec.key for rec in sh.rulings}
    for rid in sorted(used_ids - have):
        I("error", "S18", f"編號 {rid} 在已凍結的版本裡用過，不能拿掉；規則要刪就留編號並寫「已刪除」")
    if same:
        from .freeze import changed_deps, effective_deps, read_verify, same_range
        rep.freeze = {"status": "frozen", "version": v0, "label": f"已凍結 v{v0}"}
        if status != "已凍結":
            I("error", "S18", f"文件與凍結版本 v{v0} 一致，狀態應寫「已凍結」", sw)
        dc = changed_deps(effective_deps(cur))
        vr = read_verify(code_dir) or {}
        if (cur.get("trades_sha256") and vr.get("trades_sha256") and vr.get("sheet_sha256") == rep.sheet_sha256
                and vr.get("code_sha256") == rep.code_sha256 and same_range(vr.get("data_range"), cur.get("data_range"))
                and vr["trades_sha256"] != cur["trades_sha256"]):
            rep.freeze["label"] = f"已凍結 v{v0}，但成交與凍結時不同"
            I("error", "S18", f"最近一次 verify 的成交與凍結 v{v0} 時不同，而規則單和 strategy.py 都沒改："
                              f"策略依賴的系統代碼改了（{'、'.join(dc) or '無從比較'}）。須升版本重新校驗、凍結")
        elif dc:
            rep.freeze["label"] = f"已凍結 v{v0}（凍結後系統代碼改過）"
            I("warning", "S18", f"凍結 v{v0} 之後，策略依賴的系統代碼改過：{'、'.join(dc)}。"
                                f"請跑 verify 確認成交與凍結時相同（用凍結時的區間；通過後這條警告自動消失，版本不變）")
        return
    changed = []
    if cur.get("sheet_sha256") != rep.sheet_sha256:
        changed.append("規則單")
    if cur.get("code_sha256") != (rep.code_sha256 if rep.has_code else None):
        changed.append("strategy.py")
    v = rep.version
    if v == v0:
        rep.freeze = {"status": "mismatch", "version": v0, "label": f"與凍結版本 v{v0} 不一致"}
        I("error", "S18", f"與凍結版本不一致（{'、'.join(changed)}改過），改動須升版本："
                          f"把基本信息的版本改成 {v0 + 1}、狀態改成「草稿」，再重新 verify 和 freeze")
    elif v is not None and v0 is not None and v == v0 + 1:
        rep.freeze = {"status": "mismatch", "version": v0, "label": f"新版本 v{v} 草稿（已凍結的是 v{v0}）"}
        if status != "草稿":
            I("error", "S18", f"v{v} 還沒凍結，狀態應寫「草稿」", sw)
    else:
        rep.freeze = {"status": "mismatch", "version": v0, "label": f"與凍結版本 v{v0} 不一致"}
        I("error", "S18", f"版本號應為 {v0}（未改動）或 {v0 + 1}（升版本），現在是 {v}")


# ── 輸出 ────────────────────────────────────────────────
def render(rep: LintReport) -> str:
    out = [f"策略 {rep.code} 的檢查結果" + (f"（規則單 v{rep.version}）" if rep.version else "")]
    if not rep.has_code:
        out.append("還沒有 strategy.py：只查了規則單。")
    out.append("")
    out.append(f"錯誤（{len(rep.errors)}）")
    for i in rep.errors:
        out.append(f"  ✗ {i.where + '：' if i.where else ''}{i.msg}")
    if not rep.errors:
        out.append("  無")
    out.append(f"警告（{len(rep.warnings)}）")
    for i in rep.warnings:
        out.append(f"  ! {i.where + '：' if i.where else ''}{i.msg}")
    if not rep.warnings:
        out.append("  無")
    passed = rep.passed()
    out.append(f"通過（{len(passed)}）")
    for c in passed:
        out.append(f"  ✓ {CHECKS[c]}")
    if rep.skipped:
        out.append(f"未查（{len(rep.skipped)}）")
        for c, why in rep.skipped.items():
            out.append(f"  - {CHECKS[c]}：{why}")
    out.append("")
    if rep.open_questions:
        ql = rep.question_levels
        out.append(f"未決問題 {len(rep.open_questions)} 個：必答 {len(ql.get('必答', []))} 個"
                   f"（{'、'.join(ql.get('必答', [])) or '無'}），可照現狀 {len(ql.get('可照現狀', []))} 個"
                   f"（{'、'.join(ql.get('可照現狀', [])) or '無'}）；其中引擎缺口 {len(ql.get('引擎缺口', []))} 個"
                   f"（{'、'.join(ql.get('引擎缺口', [])) or '無'}）")
    if rep.freeze:
        out.append(f"凍結狀態：{rep.freeze['label']}")
    if not rep.ok:
        out.append(f"結論：不通過（{len(rep.errors)} 個錯誤）")
    elif rep.freezable:
        out.append("結論：通過" + ("（可凍結）" if rep.freeze is None or rep.freeze.get("status") != "frozen" else ""))
    else:
        out.append("結論：通過，但不可凍結——" + "；".join(rep.not_freezable_reasons()))
    return "\n".join(out)


def render_json(rep: LintReport) -> str:
    return json.dumps(rep.as_dict(), ensure_ascii=False, indent=1)
