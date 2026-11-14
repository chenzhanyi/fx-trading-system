"""規則單（strategies/<代號>/規則單.md）的解析與指紋。

只做「讀出結構」，不判對錯；對錯由 lint.py 判。格式依 docs/策略生成/規則單模板.md。
"""
from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

SECTIONS = ["基本信息", "來源", "定義", "入場", "過濾", "止損", "止盈與出場", "倉位", "參數表", "所需數據",
            "未決問題", "裁定記錄", "AI 補完記錄", "凍結記錄"]
OPTIONAL_SECTIONS = {"定義"}         # 舊版規則單沒有這一段 ⟹ 等同寫了「無」
RULE_SECTIONS = {"定義": "D", "入場": "E", "過濾": "F", "止損": "S", "止盈與出場": "X", "倉位": "P"}
PREFIX_SECTION = {v: k for k, v in RULE_SECTIONS.items()}
SOURCES = ("原文", "轉述", "AI補完", "用戶裁定")
INFO_KEYS = ["名稱", "代號", "版本", "品種", "判定週期", "類型", "狀態", "價格口徑", "點", "取整"]
Q_LEVELS = ("必答", "可照現狀")
Q_ENGINE_GAP = "引擎缺口"
Q_SUBITEMS = ("原話", "現狀", "選項")
TIMEFRAMES = ["M1", "M5", "M15", "H1", "H4", "D1"]
SHEET_NAME = "規則單.md"
CODE_NAME = "strategy.py"

RULE_RE = re.compile(r"^- \*\*([A-Z]+)(\d+)\*\*〔([^〕]*)〕\s*(.*)$")
RULE_LOOSE_RE = re.compile(r"^- \*\*([A-Z]+)(\d+)\*\*")
Q_RE = re.compile(r"^- \*\*Q(\d+)\*\*((?:〔[^〕]*〕)*)\s*(.*)$")
RECORD_RE = re.compile(r"^- \*\*(.+?)\*\*（(\d{4}-\d{2}-\d{2})）\s*(.*)$")
_RANGE_ID_RE = re.compile(r"(?<![A-Za-z0-9_])([DEFSXPQ])(\d+)\s*[–~-]\s*\1?(\d+)(?![A-Za-z0-9_])")
BACKTICK_RE = re.compile(r"`([^`]*)`")
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
NUM_RE = r"-?\d+(?:\.\d+)?"
RANGE_RE = re.compile(rf"^({NUM_RE})\s*–\s*({NUM_RE})$")
FIXED_WORD = "固定"
DELETED_MARK = "已刪除"
NONE_WORDS = {"無", "無。"}


@dataclass
class Rule:
    id: str
    prefix: str
    source: str
    text: str                       # 第一行（編號、出處之後）
    line: int
    section: str
    subs: list = field(default_factory=list)     # 縮進子項 [(行號, 文字)]，屬於這條規則
    tags: list = field(default_factory=list)     # 未決問題的標記，如 ["必答", "引擎缺口"]

    @property
    def full_text(self) -> str:
        """第一行加全部子項：含糊詞、數字、反引號檢查都看這個。"""
        return " ".join([self.text, *(t.strip().lstrip("-*").strip() for _, t in self.subs)])

    @property
    def deleted(self) -> bool:
        return self.text.strip().startswith(DELETED_MARK)


@dataclass
class Param:
    name: str
    default_raw: str
    range_raw: str
    meaning: str
    source_raw: str
    line: int


@dataclass
class DataRow:
    tf: str
    lookback: str
    purpose: str
    line: int


@dataclass
class Record:
    key: str            # 粗體裡的原文，例如「E2」「F6、F7」「參數 fast、slow」
    date: str
    text: str
    line: int

    @property
    def keys(self) -> set[str]:
        """粗體裡提到的規則編號與參數名（「F1–F3」展開成 F1、F2、F3）。"""
        head = self.key
        out = set()
        for m in _RANGE_ID_RE.finditer(head):
            a, b = int(m.group(2)), int(m.group(3))
            if a <= b <= a + 50:
                out.update(f"{m.group(1)}{i}" for i in range(a, b + 1))
        out.update(IDENT_RE.findall(head))
        return out


@dataclass
class Section:
    name: str
    line: int                       # 標題所在行（1 起算）
    body: list[tuple[int, str]] = field(default_factory=list)
    item_lines: set = field(default_factory=set)   # 屬於某個列表項（含子項）的行號

    def content(self) -> list[tuple[int, str]]:
        return [(n, s) for n, s in self.body if s.strip()]

    def says_none(self) -> bool:
        return any(s.strip() in NONE_WORDS for _, s in self.body)


@dataclass
class Sheet:
    path: Path
    text: str
    title: tuple[int, str] | None
    sections: list[Section]
    info: dict                      # 項目 → (行號, 內容)
    rules: list[Rule]
    bad_rule_lines: list[tuple[int, str, str]]   # (行號, 段落, 原文)
    params: list[Param]
    bad_param_lines: list[tuple[int, str]]
    data_rows: list[DataRow]
    bad_data_lines: list[tuple[int, str]]
    questions: list[Rule]
    bad_question_lines: list[tuple[int, str]]
    rulings: list[Record]
    bad_ruling_lines: list[tuple[int, str]]
    ai_notes: list[Record]
    bad_ai_lines: list[tuple[int, str]]

    def section(self, name: str) -> Section | None:
        return next((s for s in self.sections if s.name == name), None)

    @property
    def active_rules(self) -> list[Rule]:
        return [r for r in self.rules if not r.deleted]

    @property
    def deleted_ids(self) -> set[str]:
        return {r.id for r in self.rules if r.deleted}

    def info_value(self, key: str) -> str | None:
        v = self.info.get(key)
        return None if v is None else v[1]

    @property
    def version(self) -> int | None:
        v = self.info_value("版本")
        return int(v) if v is not None and re.fullmatch(r"\d+", v) else None

    def param_map(self) -> dict[str, Param]:
        out = {}
        for p in self.params:
            out.setdefault(p.name, p)
        return out


def table_rows(lines: list[tuple[int, str]]) -> list[tuple[int, list[str]]]:
    """Markdown 表格的數據行（跳過表頭和分隔行）。"""
    rows, seen_sep = [], False
    for n, s in lines:
        t = s.strip()
        if not t.startswith("|"):
            continue
        cells = [c.strip() for c in t.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c) and cells:
            seen_sep = True
            continue
        if not seen_sep:
            continue                       # 表頭
        rows.append((n, cells))
    return rows


def parse_number(s: str):
    s = s.strip()
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return None


def param_default(p) -> bool | int | float | None:
    raw = p.default_raw.strip()
    if raw in ("true", "false"):
        return raw == "true"
    return parse_number(raw)


def param_range(p) -> tuple | None:
    """允許範圍 → (最小, 最大)；「固定」⟹ (預設值, 預設值)；格式不對 ⟹ None。"""
    raw = p.range_raw.strip()
    v = param_default(p)
    if raw == FIXED_WORD:
        return None if v is None else (v, v)
    if isinstance(v, bool):
        return (False, True) if raw == "false–true" else None
    m = RANGE_RE.match(raw)
    return (parse_number(m.group(1)), parse_number(m.group(2))) if m else None


def strip_source(s: str) -> str | None:
    m = re.fullmatch(r"〔([^〕]*)〕", s.strip())
    return m.group(1) if m else None


def list_items(sc: Section):
    """段落裡頂格的「- 」列表項及其縮進子項：[(行號, 文字, [(行號, 子項文字)])]。

    子項 = 列表項之後縮進的非空行（中間可隔空行）；遇到頂格的非空行就結束。
    """
    items, cur = [], None
    for n, s in sc.body:
        if s.startswith("- "):
            cur = (n, s, [])
            items.append(cur)
            sc.item_lines.add(n)
        elif not s.strip():
            continue
        elif s[:1] in (" ", "\t") and cur is not None:
            cur[2].append((n, s))
            sc.item_lines.add(n)
        else:
            cur = None
    return items


def parse(path: Path) -> Sheet:
    path = Path(path)
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    lines = text.split("\n")
    title, sections, cur = None, [], None
    in_code = False
    for i, s in enumerate(lines, 1):
        if s.strip().startswith("```"):
            in_code = not in_code
        if not in_code and s.startswith("## "):
            cur = Section(s[3:].strip(), i)
            sections.append(cur)
            continue
        if not in_code and s.startswith("# ") and title is None and cur is None:
            title = (i, s[2:].strip())
            continue
        if cur is not None:
            cur.body.append((i, s))

    def sec(name):
        return next((x for x in sections if x.name == name), None)

    info = {}
    if sec("基本信息"):
        for n, cells in table_rows(sec("基本信息").body):
            if len(cells) >= 2:
                info.setdefault(cells[0], (n, cells[1]))

    rules, bad_rules = [], []
    for name in RULE_SECTIONS:
        sc = sec(name)
        if sc is None:
            continue
        for n, s, subs in list_items(sc):
            m = RULE_RE.match(s)
            if m:
                rules.append(Rule(m.group(1) + m.group(2), m.group(1), m.group(3), m.group(4).strip(), n, name,
                                  subs))
            else:
                bad_rules.append((n, name, s))

    params, bad_params = [], []
    if sec("參數表"):
        for n, cells in table_rows(sec("參數表").body):
            if len(cells) != 5:
                bad_params.append((n, "|".join(cells)))
                continue
            params.append(Param(cells[0], cells[1], cells[2], cells[3], cells[4], n))

    data_rows, bad_data = [], []
    if sec("所需數據"):
        for n, cells in table_rows(sec("所需數據").body):
            if len(cells) != 3:
                bad_data.append((n, "|".join(cells)))
                continue
            data_rows.append(DataRow(cells[0], cells[1].strip().strip("`").strip(), cells[2], n))

    questions, bad_q = [], []
    if sec("未決問題"):
        for n, s, subs in list_items(sec("未決問題")):
            m = Q_RE.match(s)
            if m:
                tags = re.findall(r"〔([^〕]*)〕", m.group(2))
                questions.append(Rule("Q" + m.group(1), "Q", "", m.group(3).strip(), n, "未決問題", subs, tags))
            else:
                bad_q.append((n, s))

    def records(name):
        out, bad = [], []
        if sec(name):
            for n, s, subs in list_items(sec(name)):
                m = RECORD_RE.match(s)
                if m:
                    text = " ".join([m.group(3).strip(), *(t.strip() for _, t in subs)])
                    out.append(Record(m.group(1), m.group(2), text, n))
                else:
                    bad.append((n, s))
        return out, bad

    rulings, bad_r = records("裁定記錄")
    ai_notes, bad_ai = records("AI 補完記錄")
    return Sheet(path, text, title, sections, info, rules, bad_rules, params, bad_params, data_rows,
                 bad_data, questions, bad_q, rulings, bad_r, ai_notes, bad_ai)


# ── 回看根數表達式 ────────────────────────────────────────
_ALLOWED_FUNCS = {"max": max, "min": min}


def lookback_names(expr: str) -> set[str]:
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return set()
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id not in _ALLOWED_FUNCS}


def eval_lookback(expr: str, params: dict) -> int:
    """回看根數：整數，或只含參數名、整數、+ - * //、max/min 的表達式。出錯拋 ValueError（中文）。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        raise ValueError(f"回看根數「{expr}」不是合法的表達式") from None

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and type(n.value) is int:
            return n.value
        if isinstance(n, ast.Name):
            if n.id not in params:
                raise ValueError(f"回看根數裡的 {n.id} 不在參數表裡")
            return params[n.id]
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv)):
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Add):
                return a + b
            if isinstance(n.op, ast.Sub):
                return a - b
            if isinstance(n.op, ast.Mult):
                return a * b
            if b == 0:
                raise ValueError(f"回看根數「{expr}」除以 0")
            return a // b
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _ALLOWED_FUNCS
                and n.args and not n.keywords):
            return _ALLOWED_FUNCS[n.func.id](ev(a) for a in n.args)
        raise ValueError(f"回看根數「{expr}」只能用參數名、整數、+ - * //、max()、min()")

    v = ev(tree)
    if isinstance(v, float):
        if not v.is_integer():
            raise ValueError(f"回看根數「{expr}」算出來不是整數（{v}）")
        v = int(v)
    if v < 1:
        raise ValueError(f"回看根數「{expr}」算出來小於 1（{v}）")
    return int(v)


# ── 指紋 ────────────────────────────────────────────────
def normalized_text(text: str) -> str:
    """規則單指紋所依據的文本：「狀態」一格清空、「凍結記錄」段落正文去掉。

    這兩處由 freeze 寫入；排除它們，凍結動作本身才不會改變指紋。其他任何改動（含版本號）都會改變指紋。
    """
    out, skip = [], False
    for s in text.replace("\r\n", "\n").split("\n"):
        if s.startswith("## "):
            skip = s[3:].strip() == "凍結記錄"
            out.append(s)
            continue
        if skip:
            continue
        if re.match(r"^\|\s*狀態\s*\|", s):
            s = "| 狀態 | |"
        out.append(s)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"


def sheet_sha256(path: Path) -> str:
    return hashlib.sha256(normalized_text(Path(path).read_text(encoding="utf-8")).encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def set_status_and_freeze_log(text: str, status: str, log_lines: list[str]) -> str:
    """改「狀態」一格與「凍結記錄」段落正文，其他文字不動。"""
    out, skip, done_log = [], False, False
    lines = text.replace("\r\n", "\n").split("\n")
    for s in lines:
        if s.startswith("## "):
            if skip:
                out.append("")
            skip = s[3:].strip() == "凍結記錄"
            out.append(s)
            if skip:
                out.append("")
                out.extend(log_lines)
                done_log = True
            continue
        if skip:
            continue
        if re.match(r"^\|\s*狀態\s*\|", s):
            s = f"| 狀態 | {status} |"
        out.append(s)
    if not done_log:
        out += ["", "## 凍結記錄", "", *log_lines]
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"
