"""把統一後的塊序列解析成「FX视频研究想法人工交接包」的結構。

交接包的段落依次是：包頭；1. 材料与实际读取（鍵值行）；2. 证据索引（表）；3. 想法清单与关系（計數行 + 表）；
每個想法一節「4. 单个想法 I01：名稱」，下分 核心想法（鍵值）、原作者规则（表）、未定义、歧义与冲突（表）、
模型补充假设（表）、人工接入交接（鍵值）。

容錯：表格按表頭文字認列（不按位置），表頭缺了才按默認順序；數據行的編號前綴（E/I/R/Q/H）和當前表不符時按編號歸表；
鍵值行裡擠在一起的已知鍵會拆開。解析不了的字段留空，記進 missing（解析不完整），不丟整份。
"""
from __future__ import annotations

import re
from collections import Counter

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
COUNT_LABELS = ("主想法", "研究子問題", "變體")
CORE_KEYS = ["一句话假设", "核心逻辑", "可检验问题", "方法适用品种", "视频演示品种", "方向", "周期及用途"]
HANDOFF_KEYS = ["整理建议", "材料规则缺口", "FX能力与数据条件", "进入研究规格前需技术侧完成", "原作者声称／演示结果",
                "实际研究／回测／盈利验证"]

YT_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:[^\s|]*?&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")
# Word 可能在原章號前再加大綱編號。章號不決定想法歸屬，正文只按獨立想法號切分。
HEADING_PREFIX = re.compile(r"^(?:\d{1,4}\s*[.、．]\s*)+(?:\d{1,4}\s+)?|^\d{1,4}\s*")
SEC_RE = [
    ("material", re.compile(r"^材料与实际读取")),
    ("evidence", re.compile(r"^证据索引")),
    ("ideas", re.compile(r"^想法清单")),
    ("summary", re.compile(r"^整包(?:人工交接|交接|摘要|小结|总结|$)")),
]
IDEA_RE = re.compile(r"^单个想法\s*[:：]?\s*(I\d{1,3})(?![A-Za-z0-9_]|[-－][A-Za-z]\d)\s*[：:、．.\-—]?\s*(.*)$")
EXTRA_ID = re.compile(r"(?:I\d{1,3}[-－][VQ]\d{1,3}|Q_SUB\d{1,3}|S\d{1,3})")
IDEA_REF = re.compile(r"(?<![A-Za-z0-9_])I\d{1,3}(?![A-Za-z0-9_])")
SUB_RE = [
    ("core", re.compile(r"^(?:[\d.、．]+\s*)?核心想法\s*$")),
    ("rules", re.compile(r"^原作者规则(?:[（(][^）)]*[）)])?\s*$")),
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


def _separate_shared_notes(pk: dict) -> None:
    """多策略共用尾段只存一份，避免把整包的假設、規則缺口套給最後一個想法。"""
    items = pk["ideas"]
    if len(items) < 2 or any(i["handoff"] for i in items[:-1]) or not items[-1]["handoff"]:
        return
    if not all(_type_of(r["type"]) == "main" for r in pk["ideas_table"]):
        return
    last = items[-1]
    ids = {i["id"] for i in items}
    stated = pk["summary"].get("材料与想法计数", "")
    refs = set(IDEA_REF.findall(stated + "\n" + "\n".join(last["handoff"].values())))
    if not ids.issubset(refs):
        return
    shared = pk["shared"] = {"handoff": last["handoff"], "questions": [], "hypotheses": []}
    last["handoff"] = {}
    by_id = {i["id"]: i for i in items}
    for key in ("questions", "hypotheses"):
        rows, last[key] = last[key], []
        for row in rows:
            owners = set(IDEA_REF.findall(" ".join(row.values())))
            owner = by_id.get(next(iter(owners))) if len(owners) == 1 else None
            (owner or shared)[key].append(row)


def _check_counts(pk: dict) -> None:
    """按清單列的類型核對。附屬列有自己的編號，但不會單獨送入策略生成。"""
    rows = pk["ideas_table"] + pk.get("variant_rows", []) + pk.get("subquestion_rows", [])
    counts = Counter(_type_of(row["type"]) for row in rows)
    pk["parsed_counts"] = {key: counts[kind] for key, kind in zip(COUNT_KEYS, ("main", "sub", "variant"))}
    if counts["unknown"]:
        pk["missing"].append("清單內有無法辨識的想法類型")
    standalone = {r["id"] for r in pk["ideas_table"]}
    for row in pk.get("variant_rows", []) + pk.get("subquestion_rows", []):
        parent = IDEA_REF.match(row["id"])
        if parent and parent.group() not in standalone:
            pk["missing"].append(f"清單內 {row['id']} 找不到對應主項")
    for key, label in zip(COUNT_KEYS, COUNT_LABELS):
        declared = pk["counts"].get(key)
        if declared is None:
            pk["missing"].append(f"原稿未寫明{label}數量")
        elif declared != pk["parsed_counts"][key]:
            pk["missing"].append(f"{label}數量不符，原稿標示 {declared} 個，清單列出 {pk['parsed_counts'][key]} 個")


def _check_parents(items: list) -> None:
    """A variant cannot use a missing, incomplete or cyclic chain of parent rules."""
    verified = set()
    pending = {i["id"]: i for i in items if not i["missing"]}
    while pending:
        ready = {key for key, i in pending.items() if set(IDEA_REF.findall(i["parent"])) <= verified}
        if not ready:
            for i in pending.values():
                i["missing"].append("依賴的母項不完整或無法核實")
            break
        for key in ready:
            verified.add(key)
            pending.pop(key)


def parse(blocks: list) -> dict:
    pk = {"header": {}, "material": {}, "evidence": [], "counts": {}, "ideas_table": [], "ideas": [], "summary": {},
          "warnings": [], "missing": [], "is_packet": False, "template": False}
    sec = "header"
    idea = None
    sub = None
    table_kind, table_map, table_ncol = None, None, 0
    seen_secs = set()
    body_ids = set()
    table_ids = set()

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
            heading = HEADING_PREFIX.sub("", line)
            hit = next((name for name, rx in SEC_RE if rx.match(heading)), None)
            if hit:
                sec, sub, idea = hit, None, None
                seen_secs.add(hit)
                table_kind = None
                continue
            m = IDEA_RE.match(heading)
            if m:
                if m.group(1) in body_ids:
                    pk["missing"].append(f"{m.group(1)} 的正文編號重複")
                    sec, sub, idea, table_kind = "unknown", None, None, None
                    continue
                body_ids.add(m.group(1))
                idea = {"id": m.group(1), "name": m.group(2).strip(), "core": {}, "rules": [], "questions": [],
                        "hypotheses": [], "handoff": {}, "extra": [], "missing": []}
                pk["ideas"].append(idea)
                sec, sub, table_kind = "idea", None, None
                seen_secs.add("idea")
                continue
            if heading.startswith("单个想法"):
                pk["missing"].append("有一段正文無法確認想法編號")
                sec, sub, idea, table_kind = "unknown", None, None, None
                continue
            if sec == "idea":
                s = next((name for name, rx in SUB_RE if rx.match(heading)), None)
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
        extra = sec == "ideas" and EXTRA_ID.fullmatch(first)
        m = re.match(r"^([EIRQH])\d+", first)
        if not m and not extra:
            if sec == "header" or sec == "material":
                for c in cells:
                    for k, v in _kv_split(c, MATERIAL_KEYS if sec == "material" else HEADER_KEYS):
                        (pk["material"] if sec == "material" else pk["header"]).setdefault(canon(k) if sec == "material" else k, v)
            continue
        k_by_id = "ideas" if extra else ID_KIND[m.group(1)]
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
        if k_by_id == "ideas":
            if first in table_ids:
                pk["missing"].append(f"清單內 {first} 的編號重複")
                continue
            table_ids.add(first)
        if k_by_id == "ideas" and not re.fullmatch(r"I\d{1,3}", rec.get("id") or ""):
            subtype = _type_of(rec["type"])
            expected_type = "variant" if re.search(r"[-－]V\d", first) else "sub"
            if not extra or subtype != expected_type:
                pk["missing"].append(f"清單內 {first} 的類型或編號無法確認")
                continue
            pk["warnings"].append(f"{first} 為附屬項目，未單獨列為想法")
            pk.setdefault("variant_rows" if subtype == "variant" else "subquestion_rows", []).append(rec)
            continue
        dest = target(k_by_id)
        if dest is None:
            pk["warnings"].append(f"{first} 出現在任何想法小節之前，無處歸屬，已略過")
            continue
        dest.append(rec)

    # ── 收尾：合併想法表與想法小節、檢查完整性 ──
    by_table = {r["id"]: r for r in pk["ideas_table"] if r.get("id")}
    _separate_shared_notes(pk)
    seen = set()
    for it in pk["ideas"]:
        t = by_table.get(it["id"]) or {}
        it["type"] = _type_of(t.get("type", ""))
        it["type_raw"] = t.get("type", "")
        it["parent"] = t.get("parent", "")
        # 清單的「母項及依賴」也可能只是在描述兩個獨立主策略互補。
        if it["type"] == "main" and re.match(r"^[与與和]\s*I\d+", it["parent"]) and not re.search(
                r"依赖|依賴|共用|共享|承接|沿用", it["parent"]):
            it["parent"] = ""
        it["refs"] = t.get("refs", "")
        if not it["name"]:
            it["name"] = t.get("name", "")
        if not t:
            it["missing"].append("想法清單表裡沒有這一項（類型、母項未知）")
        if not it["rules"]:
            it["missing"].append("原作者規則表")
        elif len({r["id"] for r in it["rules"]}) != len(it["rules"]):
            it["missing"].append("規則編號重複，可能混入其他想法")
        elif any(not r["content"] for r in it["rules"]):
            it["missing"].append("部分規則缺少內容")
        else:
            # 原稿中的 |公式| 有時已把 Word 表格的內容、定義程度、證據號擠錯欄。
            # 不猜測遺失的公式，也不把合法的「未定義」當作解析錯誤。
            for rule in it["rules"]:
                if rule["level"] and level_of(rule["level"]) == "unknown":
                    it["missing"].append(f"{rule['id']} 定義程度欄內容異常，請核對原稿的規則表")
                    break
        if not it["core"].get("一句话假设") and not it["core"].get("核心逻辑"):
            it["missing"].append("核心想法")
        if not it["handoff"] and not pk.get("shared"):
            it["missing"].append("人工接入交接")
        seen.add(it["id"])
    for iid, t in by_table.items():
        if iid not in seen:
            pk["ideas"].append({"id": iid, "name": t.get("name", ""), "type": _type_of(t.get("type", "")),
                                "type_raw": t.get("type", ""), "parent": t.get("parent", ""), "refs": t.get("refs", ""),
                                "core": {}, "rules": [], "questions": [], "hypotheses": [], "handoff": {}, "extra": [],
                                "missing": ["想法正文（只在想法清單表裡出現）"]})
    pk["ideas"].sort(key=lambda x: int(x["id"][1:]))
    _check_parents(pk["ideas"])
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
        if "ideas" in seen_secs:
            _check_counts(pk)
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


def review_reason(row: dict) -> str:
    """One concise reason for readers and queue guards. Keep the full findings on the detail page."""
    if row.get("complete") is True and not row.get("missing"):
        return ""
    issues = row.get("missing") or []
    if not issues:
        return "尚未核實原稿，請重新掃描"
    return {
        "原作者規則表": "找不到這個想法的規則表",
        "人工接入交接": "找不到這個想法的交接說明",
        "核心想法": "缺少核心邏輯",
        "想法正文（只在想法清單表裡出現）": "清單有名稱，找不到對應正文",
        "清單內有無法辨識的想法類型": "想法類型無法辨識，請核對原稿的清單欄位",
    }.get(issues[0], issues[0])
