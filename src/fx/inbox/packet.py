"""把統一後的塊序列解析成「FX视频研究想法人工交接包」的結構。

交接包的段落依次是：包頭；1. 材料与实际读取（鍵值行）；2. 证据索引（表）；3. 想法清单与关系（計數行 + 表）；
每個想法一節「4. 单个想法 I01：名稱」，下分 核心想法（鍵值）、原作者规则（表）、未定义、歧义与冲突（表）、
模型补充假设（表）、人工接入交接（鍵值）。

容錯：表格按表頭文字認列（不按位置），表頭缺了才按默認順序；數據行的編號前綴（E/I/R/Q/H）和當前表不符時按編號歸表；
鍵值行裡擠在一起的已知鍵會拆開。解析不了的字段留空，記進 missing（解析不完整），不丟整份。
"""
from __future__ import annotations

import re

# 表格：種類 → (首格表頭, 編號模式, [(字段, 表頭關鍵字…)])
TABLES = {
    "evidence": ("局部证据号", r"E\d{1,4}", [("id", ("证据号",)), ("modality", ("模态",)), ("pos", ("定位", "时间")),
                                         ("quote", ("原句", "描述")), ("limit", ("限制",))]),
    "ideas": ("局部想法号", r"I\d{1,3}", [("id", ("想法号",)), ("name", ("名称",)), ("type", ("类型",)),
                                      ("parent", ("母项", "依赖")), ("refs", ("引用", "材料"))]),
    "rules": ("规则号", r"R\d{1,4}", [("id", ("规则号",)), ("stage", ("环节",)), ("content", ("内容",)),
                                   ("level", ("定义程度", "程度")), ("evidence", ("证据",))]),
    "questions": ("问题号", r"Q\d{1,4}", [("id", ("问题号",)), ("rules", ("涉及",)), ("gap", ("缺口", "冲突")),
                                       ("impact", ("为什么", "影响")), ("next", ("建议", "下一步"))]),
    "hypotheses": ("假设号", r"H\d{1,4}", [("id", ("假设号",)), ("direction", ("研究方向", "建议")), ("diff", ("区别",)),
                                        ("cost", ("待核", "代价")), ("status", ("状态",))]),
}
ID_KIND = {"E": "evidence", "I": "ideas", "R": "rules", "Q": "questions", "H": "hypotheses"}

HEADER_KEYS = ["格式版本", "用途", "研究状态", "执行状态", "正式FX登记身份"]
MATERIAL_KEYS = ["材料名称", "本包材料标签", "原作者／链接", "视频标题", "原视频文件名", "平台与完整来源URL", "分集／分P",
                 "上传者／发布者", "原创归属核对", "来源访问情况", "实际输入", "取得方式", "视频时长", "画面读取", "音频读取",
                 "字幕／转写", "覆盖限制", "用户提供的使用范围"]
COUNT_KEYS = ["独立主想法数", "研究子问题数", "变体数"]
CORE_KEYS = ["一句话假设", "核心逻辑", "可检验问题", "方法适用品种", "视频演示品种", "方向", "周期及用途"]
HANDOFF_KEYS = ["整理建议", "材料规则缺口", "FX能力与数据条件", "进入研究规格前需技术侧完成", "原作者声称／演示结果",
                "实际研究／回测／盈利验证"]

YT_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:[^\s|]*?&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")
SEC_RE = [
    ("material", re.compile(r"^1\s*[.、．]?\s*材料与实际读取")),
    ("evidence", re.compile(r"^2\s*[.、．]?\s*证据索引")),
    ("ideas", re.compile(r"^3\s*[.、．]?\s*想法清单")),
    ("summary", re.compile(r"^5\s*[.、．]?\s*整包")),
]
IDEA_RE = re.compile(r"^(?:4(?:\s*[.、．]\s*\d+)?\s*[.、．]?\s*)?单个想法\s*[:：]?\s*(I\d{1,3})\s*[：:、．.\-—]?\s*(.*)$")
SUB_RE = [
    ("core", re.compile(r"^(?:[\d.、．]+\s*)?核心想法\s*$")),
    ("rules", re.compile(r"^(?:[\d.、．]+\s*)?原作者规则\s*$")),
    ("questions", re.compile(r"^(?:[\d.、．]+\s*)?未定义[、，,]?\s*歧义")),
    ("hypotheses", re.compile(r"^(?:[\d.、．]+\s*)?模型补充假设\s*$")),
    ("handoff", re.compile(r"^(?:[\d.、．]+\s*)?人工接入交接\s*$")),
]


def canon(k: str) -> str:
    """鍵名比較用：去空白，斜槓統一。"""
    return re.sub(r"[\s/／]", "", k or "")


def _kv_split(line: str, known: list[str]) -> list[tuple[str, str]]:
    """一行可能擠了好幾個已知鍵（Word 段內換行丟失時）：按已知鍵的位置切開。否則按第一個冒號切。"""
    pats = sorted({re.escape(k).replace("／", "[／/]") for k in known}, key=len, reverse=True)
    rx = re.compile(r"(" + "|".join(pats) + r")\s*[：:]") if pats else None
    hits = list(rx.finditer(line)) if rx else []
    if hits and hits[0].start() == 0:
        out = []
        for i, m in enumerate(hits):
            end = hits[i + 1].start() if i + 1 < len(hits) else len(line)
            out.append((m.group(1), line[m.end():end].strip()))
        return out
    m = re.match(r"^([^：:]{1,30}?)\s*[：:]\s*(.*)$", line)
    if m and not re.match(r"^(https?|E\d|R\d|Q\d|I\d)$", m.group(1)):
        return [(m.group(1).strip(), m.group(2).strip())]
    return []


def level_of(s: str) -> str:
    s = s or ""
    if "冲突" in s:
        return "conflict"
    if "部分" in s:
        return "partial"
    if "未定义" in s or "未明确" in s:
        return "undefined"
    if "明确" in s:
        return "clear"
    return "unknown"


def _col_map(head: list[str], fields) -> list[str | None]:
    cols: list[str | None] = [None] * len(head)
    for fname, keys in fields:
        for i, h in enumerate(head):
            if cols[i] is None and any(k in h for k in keys):
                cols[i] = fname
                break
    return cols


def _default_map(kind: str, n: int) -> list[str | None]:
    f = [x[0] for x in TABLES[kind][2]]
    return (f + [None] * n)[:n]


def video_ids_in(text: str) -> list[str]:
    seen = []
    for m in YT_RE.finditer(text or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def parse(blocks: list) -> dict:
    pk = {"header": {}, "material": {}, "evidence": [], "counts": {}, "ideas_table": [], "ideas": [], "summary": {},
          "warnings": [], "missing": [], "is_packet": False, "template": False}
    sec = "header"
    idea = None
    sub = None
    table_kind, table_map, table_ncol = None, None, 0
    seen_secs = set()

    def target(kind):
        if kind == "evidence":
            return pk["evidence"]
        if kind == "ideas":
            return pk["ideas_table"]
        if idea is None:
            return None
        return idea[kind]

    for kind, val in blocks:
        if kind == "p":
            line = val.strip()
            if "FX视频研究想法人工交接包" in line or "格式版本" in line and "FX_VIDEO_IDEA" in line:
                pk["is_packet"] = True
            hit = next((name for name, rx in SEC_RE if rx.match(line)), None)
            if hit:
                sec, sub, idea = hit, None, None
                seen_secs.add(hit)
                table_kind = None
                continue
            m = IDEA_RE.match(line)
            if m:
                idea = {"id": m.group(1), "name": m.group(2).strip(), "core": {}, "rules": [], "questions": [],
                        "hypotheses": [], "handoff": {}, "extra": [], "missing": []}
                pk["ideas"].append(idea)
                sec, sub, table_kind = "idea", None, None
                seen_secs.add("idea")
                continue
            if sec == "idea":
                s = next((name for name, rx in SUB_RE if rx.match(line)), None)
                if s:
                    sub, table_kind = s, None
                    continue
            if sec == "header":
                for k, v in _kv_split(line, HEADER_KEYS):
                    pk["header"].setdefault(k, v)
            elif sec == "material":
                for k, v in _kv_split(line, MATERIAL_KEYS):
                    pk["material"].setdefault(canon(k), v)
            elif sec == "summary":
                for k, v in _kv_split(line, []):
                    pk["summary"].setdefault(canon(k), v)
            elif sec == "ideas":
                for k in COUNT_KEYS:
                    mm = re.search(re.escape(k) + r"\s*[：:]\s*(\d*)", line)
                    if mm:
                        pk["counts"][k] = int(mm.group(1)) if mm.group(1) else None
            elif sec == "idea" and idea is not None:
                if sub in ("core", "handoff", None):
                    keys = CORE_KEYS if sub in ("core", None) else HANDOFF_KEYS
                    pairs = _kv_split(line, keys)
                    dest = idea["handoff"] if sub == "handoff" else idea["core"]
                    if pairs:
                        for k, v in pairs:
                            ck = canon(k)
                            if ck in dest:
                                dest[ck] += "\n" + v
                            else:
                                dest[ck] = v
                    elif dest:                      # 續行：接到上一個鍵
                        last = list(dest)[-1]
                        dest[last] += "\n" + line
                    else:
                        idea["extra"].append(line)
                else:
                    idea["extra"].append(line)
            continue

        # 表格行
        cells = [c.strip() for c in val]
        if not any(cells):
            continue
        first = cells[0]
        hk = next((k for k, t in TABLES.items() if first.startswith(t[0]) or (t[0] in first and len(first) <= 12)), None)
        if hk:
            table_kind, table_ncol = hk, len(cells)
            table_map = _col_map(cells, TABLES[hk][2])
            if "id" not in table_map:
                table_map = _default_map(hk, len(cells))
            continue
        m = re.match(r"^([EIRQH])\d+", first)
        if not m:
            if sec == "header" or sec == "material":
                for c in cells:
                    for k, v in _kv_split(c, MATERIAL_KEYS if sec == "material" else HEADER_KEYS):
                        (pk["material"] if sec == "material" else pk["header"]).setdefault(canon(k) if sec == "material" else k, v)
            continue
        k_by_id = ID_KIND[m.group(1)]
        if table_kind != k_by_id:
            pk["warnings"].append(f"{first} 不在對應的表下（表頭缺失或錯位），按編號歸到{TABLES[k_by_id][0]}表")
            use_map = _default_map(k_by_id, len(cells))
        else:
            use_map = table_map
            if len(cells) != table_ncol:
                pk["warnings"].append(f"{first} 這一行有 {len(cells)} 格，表頭是 {table_ncol} 格")
        if len(use_map) < len(cells):
            use_map = use_map + [None] * (len(cells) - len(use_map))
        rec = {f: "" for f, _ in TABLES[k_by_id][2]}
        for c, f in zip(cells, use_map):
            if f and not rec.get(f):
                rec[f] = c
        if k_by_id == "ideas" and not re.fullmatch(r"I\d{1,3}", rec.get("id") or ""):
            # 例如 `I01-V01`：母項正文裡附帶的變體，沒有自己的想法小節，也不符合想法號格式；
            # 不立成獨立想法（策略代號、收件鍵都只認 I+數字），只留警告與原行供人工查看。
            pk["warnings"].append(f"{first} 不是獨立想法號（母項內的變體），未單獨列為想法")
            pk.setdefault("variant_rows", []).append(rec)
            continue
        dest = target(k_by_id)
        if dest is None:
            pk["warnings"].append(f"{first} 出現在任何想法小節之前，無處歸屬，已略過")
            continue
        dest.append(rec)

    # ── 收尾：合併想法表與想法小節、檢查完整性 ──
    by_table = {r["id"]: r for r in pk["ideas_table"] if r.get("id")}
    seen = set()
    for it in pk["ideas"]:
        t = by_table.get(it["id"]) or {}
        it["type"] = _type_of(t.get("type", ""))
        it["type_raw"] = t.get("type", "")
        it["parent"] = t.get("parent", "")
        it["refs"] = t.get("refs", "")
        if not it["name"]:
            it["name"] = t.get("name", "")
        if not t:
            it["missing"].append("想法清單表裡沒有這一項（類型、母項未知）")
        if not it["rules"]:
            it["missing"].append("原作者規則表")
        if not it["core"].get("一句话假设") and not it["core"].get("核心逻辑"):
            it["missing"].append("核心想法")
        if not it["handoff"]:
            it["missing"].append("人工接入交接")
        seen.add(it["id"])
    for iid, t in by_table.items():
        if iid not in seen:
            pk["ideas"].append({"id": iid, "name": t.get("name", ""), "type": _type_of(t.get("type", "")),
                                "type_raw": t.get("type", ""), "parent": t.get("parent", ""), "refs": t.get("refs", ""),
                                "core": {}, "rules": [], "questions": [], "hypotheses": [], "handoff": {}, "extra": [],
                                "missing": ["想法正文（只在想法清單表裡出現）"]})
    pk["ideas"].sort(key=lambda x: int(x["id"][1:]))
    if not pk["is_packet"] and (seen_secs & {"material", "ideas"}):
        pk["is_packet"] = True
    holders = sum(1 for v in pk["material"].values() if re.match(r"^\[.*\]$", v or ""))
    if holders >= 3:                                # 交接包的格式說明（模板），不是一份交接包
        pk["template"] = True
    if pk["is_packet"]:
        if "material" not in seen_secs:
            pk["missing"].append("材料與實際讀取")
        if "ideas" not in seen_secs:
            pk["missing"].append("想法清單與關係")
        declared = [v for v in pk["counts"].values() if isinstance(v, int)]
        if len(declared) == len(COUNT_KEYS) and sum(declared) != len(pk["ideas"]):
            pk["missing"].append(f"聲明 {sum(declared)} 個想法，實際解析到 {len(pk['ideas'])} 個（文件可能被截斷）")
        elif len(declared) < len(COUNT_KEYS) and "ideas" in seen_secs:
            pk["missing"].append("想法計數行不完整（文件可能被截斷）")
    return pk


def _type_of(s: str) -> str:
    s = s or ""
    if "子问题" in s:
        return "sub"
    if "变体" in s:
        return "variant"
    if "主想法" in s or "独立" in s:
        return "main"
    return "unknown"


TYPE_LABEL = {"main": "獨立主想法", "sub": "研究子問題", "variant": "變體", "unknown": "類型不明"}


def complete(pk: dict, idea: dict | None = None) -> bool:
    return not pk.get("missing") and (idea is None or not idea.get("missing"))
