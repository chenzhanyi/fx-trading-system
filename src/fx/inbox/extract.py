"""從收件文件取文字：.docx（只讀 zip 裡的 word/document.xml）、.md、.txt。只用標準庫。

輸出統一成「塊」的序列：`["p", 文本]`（一行段落）或 `["row", [格, 格, …]]`（一行表格）。
- Word 的真表格按行取，每格內多段用換行連起來；段落內的換行（w:br）拆成多行。
- 有的交接包是把 Markdown 原樣貼進 Word（或本來就是 .md）：`| a | b |` 行轉成表格行，`#`、`**`、`- ` 這類記號去掉。
- 還有一種是表格被攤平成「一行一格」的流（表頭幾行，然後每行數據的各格依次各佔一行）：
  認出已知表頭後按列數切分還原成表格行；切不齊的地方停下，剩下的照段落留著。

防護：docx 是 zip——條目數、document.xml 解壓後大小、壓縮比都有上限，超過就拒絕；含 DOCTYPE / ENTITY 聲明的
XML 拒絕解析（Word 正常文件沒有，擋實體膨脹）。XML 裡的標準實體（&amp; 之類）照常解開。
"""
from __future__ import annotations

import re
import zipfile
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DOC_XML = "word/document.xml"

MAX_XML_BYTES = 30 * 1024 * 1024          # document.xml 解壓後上限
MAX_ENTRIES = 5000                        # zip 條目數上限
MAX_RATIO = 200                           # document.xml 壓縮比上限（正常 Word 約 5–15）
MAX_TEXT_BYTES = 5 * 1024 * 1024          # .md / .txt 文件上限


class ExtractError(Exception):
    pass


# ── docx ───────────────────────────────────────────────
def _para_text(p) -> str:
    out = []
    for el in p.iter():
        t = el.tag
        if t == W + "t":
            out.append(el.text or "")
        elif t == W + "tab":
            out.append("\t")
        elif t in (W + "br", W + "cr"):
            out.append("\n")
        elif t == W + "noBreakHyphen":
            out.append("-")
    return "".join(out)


def _walk(el, out: list):
    for ch in el:
        if ch.tag == W + "p":
            out.append(["p", _para_text(ch)])
        elif ch.tag == W + "tbl":
            for tr in ch.findall(W + "tr"):
                cells = []
                for tc in tr.findall(W + "tc"):
                    cells.append("\n".join(_para_text(p) for p in tc.iter(W + "p")).strip())
                out.append(["row", cells])
        elif ch.tag in (W + "sectPr",):
            continue
        else:
            _walk(ch, out)


def read_docx_xml(path: Path | bytes, *, max_xml_bytes: int = MAX_XML_BYTES, max_entries: int = MAX_ENTRIES) -> bytes:
    try:
        zf = zipfile.ZipFile(BytesIO(path) if isinstance(path, bytes) else path)
    except (zipfile.BadZipFile, OSError) as e:
        raise ExtractError(f"不是有效的 Word 文件（zip 打不開：{type(e).__name__}）") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ExtractError(f"zip 條目過多（{len(infos)} 個，上限 {max_entries}）")
        info = next((i for i in infos if i.filename == DOC_XML), None)
        if info is None:
            raise ExtractError("不是 Word 文檔（缺 word/document.xml）")
        if info.file_size > max_xml_bytes:
            raise ExtractError(f"正文解壓後過大（{info.file_size // 1024 // 1024} MB）")
        if info.compress_size and info.file_size / max(1, info.compress_size) > MAX_RATIO and info.file_size > 1_000_000:
            raise ExtractError("正文壓縮比異常（疑似 zip 炸彈）")
        try:
            with zf.open(info) as f:
                data = f.read(max_xml_bytes + 1)
        except (zipfile.BadZipFile, OSError, RuntimeError, EOFError) as e:
            raise ExtractError(f"正文讀不出來（{type(e).__name__}）") from None
        if len(data) > max_xml_bytes:
            raise ExtractError("正文解壓後過大")
    return data


def _docx_blocks_from_xml(data: bytes) -> list:
    head = data[:4096]
    if b"<!DOCTYPE" in head or b"<!ENTITY" in data:
        raise ExtractError("正文 XML 帶實體聲明，拒絕解析")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ExtractError(f"正文 XML 解析失敗（{e}）") from None
    body = root.find(W + "body")
    out: list = []
    if body is not None:
        _walk(body, out)
    return out


def docx_blocks(path: Path, **kw) -> list:
    return _docx_blocks_from_xml(read_docx_xml(path, **kw))


def docx_blocks_bytes(raw: bytes, **kw) -> list:
    return _docx_blocks_from_xml(read_docx_xml(raw, **kw))


def text_file_blocks(path: Path, max_bytes: int = MAX_TEXT_BYTES) -> list:
    st = path.stat()
    if st.st_size > max_bytes:
        raise ExtractError(f"文件過大（{st.st_size // 1024} KB）")
    raw = path.read_bytes()
    return text_bytes_blocks(raw, max_bytes=max_bytes)


def text_bytes_blocks(raw: bytes, max_bytes: int = MAX_TEXT_BYTES) -> list:
    if len(raw) > max_bytes:
        raise ExtractError(f"文件過大（{len(raw) // 1024} KB）")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ExtractError("不是文本文件（編碼認不出）")
    return [["p", text]]


# ── 統一 ───────────────────────────────────────────────
_MD_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+\))\s+")
_HEAD = re.compile(r"^\s*#{1,6}\s*")


def _strip_md(s: str) -> str:
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    s = _HEAD.sub("", s)
    s = _BULLET.sub("", s)
    s = s.replace("**", "").replace("__", "")
    s = re.sub(r"\\([|*_#`\[\]()>~-])", r"\1", s)      # Markdown 轉義
    return s.strip()


def _md_cells(line: str) -> list[str]:
    t = line.strip()
    if t.startswith("|"):
        t = t[1:]
    if t.endswith("|") and not t.endswith("\\|"):
        t = t[:-1]
    cells = re.split(r"(?<!\\)\|", t)
    return [_strip_md(c) for c in cells]


def normalize(blocks: list) -> list:
    """段落拆行、去 Markdown 記號、Markdown 表格行轉成表格行、攤平的表格還原。空行去掉。"""
    out: list = []
    for kind, val in blocks:
        if kind == "row":
            out.append(["row", ["\n".join(x for x in (_strip_md(y) for y in str(c).split("\n")) if x) for c in val]])
            continue
        for line in str(val).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            if not line.strip():
                continue
            if line.strip().startswith("|") and line.strip().count("|") >= 2:
                if _MD_SEP.match(line):
                    continue
                out.append(["row", _md_cells(line)])
                continue
            s = _strip_md(line)
            if s and s not in ("FX_MANUAL_IMPORT_BEGIN", "FX_MANUAL_IMPORT_END", "---", "***"):
                out.append(["p", s])
    return regroup_flow_tables(out)


# 已知表格：首格表頭 → (數據行首格的模式)
TABLE_IDS = {"局部证据号": r"E\d{1,4}", "局部想法号": r"(?:I\d{1,3}(?:[-－][VQ]\d{1,3})?|Q_SUB\d{1,3}|S\d{1,3})", "规则号": r"R\d{1,4}",
             "问题号": r"Q\d{1,4}", "假设号": r"H\d{1,4}"}


def regroup_flow_tables(blocks: list) -> list:
    """「一行一格」的流：表頭首格單獨成段 ⟹ 往後收表頭各格（直到出現數據行編號），再按列數切。"""
    out: list = []
    i, n = 0, len(blocks)
    while i < n:
        kind, val = blocks[i]
        key = val.strip() if kind == "p" else None
        if key in TABLE_IDS:
            idre = re.compile(r"^" + TABLE_IDS[key] + r"\b")
            head = [key]
            j = i + 1
            while j < n and blocks[j][0] == "p" and not idre.match(blocks[j][1]) and len(head) < 8 and len(blocks[j][1]) <= 40:
                head.append(blocks[j][1])
                j += 1
            ncol = len(head)
            rows = []
            while ncol >= 2 and j < n and blocks[j][0] == "p" and idre.match(blocks[j][1]):
                cells = [blocks[j][1]]
                k = j + 1
                while k < n and len(cells) < ncol and blocks[k][0] == "p" and not idre.match(blocks[k][1]) \
                        and not _section_like(blocks[k][1]):
                    cells.append(blocks[k][1])
                    k += 1
                rows.append(cells + [""] * (ncol - len(cells)))
                j = k
            if rows:
                out.append(["row", head])
                out.extend(["row", r] for r in rows)
                i = j
                continue
        out.append([kind, val])
        i += 1
    return out


def _section_like(s: str) -> bool:
    return bool(re.match(r"^(?:\d+[.、．]\s*)*(材料与实际读取|证据索引|想法清单|单个想法|整包|核心想法$|原作者规则$|未定义|模型补充假设$|人工接入交接$)", s))


def blocks_to_text(blocks: list) -> str:
    lines = []
    for kind, val in blocks:
        lines.append(" | ".join(c.replace("\n", " ") for c in val) if kind == "row" else val)
    return "\n".join(lines)


def extract(path: Path, **kw) -> list:
    """按後綴取文字並統一。取不出來拋 ExtractError。"""
    path = Path(path)
    suf = path.suffix.lower()
    if suf == ".docx":
        raw = docx_blocks(path, **kw)
    elif suf in (".md", ".txt", ".markdown"):
        raw = text_file_blocks(path)
    else:
        raise ExtractError("不支持的文件類型")
    return normalize(raw)


def extract_bytes(raw: bytes, suffix: str, **kw) -> list:
    """與 extract(path) 同樣解析，但直接從單次讀取的原始 bytes 解析。"""
    suf = str(suffix).lower()
    if suf == ".docx":
        blocks = docx_blocks_bytes(raw, **kw)
    elif suf in (".md", ".txt", ".markdown"):
        blocks = text_bytes_blocks(raw)
    else:
        raise ExtractError("不支持的文件類型")
    return normalize(blocks)
