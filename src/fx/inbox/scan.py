"""掃描收件目錄 → 索引 `收件/_索引.json`（不入庫，隨時可刪了重建）。

步驟：
1. 遍歷收件目錄下所有 .docx / .md / .txt（跳過隱藏文件、Word 的 ~$ 鎖文件、索引自己）。
2. 增量：同一檔案的大小、修改時間與狀態變更時間都沒變，才沿用上次解析結果。
3. 每個文件取文字、解析成交接包，記內容指紋（統一後文字的 sha256）。
4. 分類：空文件（取不出文字）、`无效废料归档/` 下的、不是交接包的（例如格式說明、清單）、取不出的（壞文件）⟹ 無效；
   其餘按視頻 ID 歸組（正文鏈接優先，其次文件名；兩者都沒有就按內容指紋自成一組）。
5. 每組選一份代表：有解析出的想法 > 版本號高 > 文字多 > 路徑字典序；其餘記為重複。同一視頻不同版本想法數不同也以代表為準。
6. 代表裡的每個想法一條：視頻信息、想法字段、規則統計、可轉換度初評。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import dependencies, extract, packet, score

INDEX_VERSION = 3
# The file schema stays compatible. Cached packets must still follow the current parser.
PARSER_VERSION = 2
SUFFIXES = (".docx", ".md", ".markdown", ".txt")
ARCHIVE_DIR_NAMES = ("无效废料归档", "無效廢料歸檔")
FNAME_RE = re.compile(r"^(?:\d{1,3}_)?([A-Za-z0-9_-]{11})_v(\d+(?:\.\d+)*)\.md(?:\s*\(\d+\))?\.docx$", re.I)
VERSION_RE = re.compile(r"_v(\d+(?:\.\d+)+)")
KIND_LABEL = {"packet": "交接包", "empty": "空文件", "archived": "无效废料归档", "not_packet": "不是交接包",
              "error": "取不出文字"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _vtuple(v: str | None) -> tuple:
    try:
        return tuple(int(x) for x in (v or "").split(".")) if v else ()
    except ValueError:
        return ()


def iter_files(dirs: list[Path], skip: set[Path] = frozenset()):
    for root in dirs:
        root = Path(root)
        if not root.is_dir():
            continue
        for dp, dn, fn in os.walk(root):
            dn[:] = sorted(x for x in dn if not x.startswith("."))
            for f in sorted(fn):
                if f.startswith((".", "~$")) or not f.lower().endswith(SUFFIXES):
                    continue
                p = Path(dp) / f
                if p.is_symlink() or p.resolve() in skip:
                    continue
                yield root, p


def parse_file(p: Path) -> dict:
    """單個文件：取文字、解析、指紋。不拋異常（取不出的記 error）。"""
    rec = {"error": None, "sha": None, "text_len": 0, "packet": None}
    try:
        blocks = extract.extract(p)
    except extract.ExtractError as e:
        rec["error"] = str(e)
        return rec
    except Exception as e:                                         # noqa: BLE001 - 壞文件不影響整次掃描
        rec["error"] = f"{type(e).__name__}: {e}"
        return rec
    text = extract.blocks_to_text(blocks)
    rec["text_len"] = len(text)
    if not text.strip():
        return rec
    rec["sha"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    rec["packet"] = packet.parse(blocks)
    return rec


def file_video_id(p: Path, pk: dict | None) -> tuple[str | None, str]:
    """（視頻 ID, 出處）。正文材料段的鏈接優先，其次全文第一個 YouTube 鏈接，最後文件名。"""
    if pk:
        mat_text = " ".join(str(v) for v in (pk.get("material") or {}).values())
        ids = packet.video_ids_in(mat_text)
        if ids:
            return ids[0], "正文鏈接"
    m = FNAME_RE.match(p.name)
    if m:
        return m.group(1), "文件名"
    return None, ""


def file_version(p: Path, pk: dict | None) -> str | None:
    m = VERSION_RE.search(p.name)
    if m:
        return m.group(1)
    name = ((pk or {}).get("material") or {}).get("材料名称") or ""
    m = VERSION_RE.search(name)
    return m.group(1) if m else None


def idea_fingerprint(pk: dict, idea: dict) -> str:
    """一個想法的內容指紋：想法本身 + 材料信息 + 證據索引 + 母項規則（同包別的想法改了不影響它，除非是它的母項）。"""
    from .render import parent_ids
    pids = parent_ids(idea, pk)
    blob = {"idea": idea, "material": pk.get("material"), "evidence": pk.get("evidence"),
            "parents": [i.get("rules") for i in pk.get("ideas") or [] if i["id"] in pids]}
    return hashlib.sha256(json.dumps(blob, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def scan(dirs: list[Path], index_path: Path | None = None, *, prev: dict | None = None, lexicon: dict | None = None,
         progress=None) -> dict:
    t0 = time.monotonic()
    dirs = [Path(d).resolve() for d in dirs]
    skip = {Path(index_path).resolve()} if index_path else set()
    old = {}
    if prev and prev.get("version") == INDEX_VERSION and prev.get("parser_version") == PARSER_VERSION:
        pk_by_sha = prev.get("packets") or {}
        for f in prev.get("files") or []:
            old[f["abs"]] = (f, pk_by_sha.get(f.get("sha")) if f.get("sha") else None)
    files, packets = [], {}
    reused = parsed = 0
    all_files = list(iter_files(dirs, skip))
    for i, (root, p) in enumerate(all_files):
        try:
            st = p.stat()
        except FileNotFoundError:
            continue
        abs_ = str(p)
        hit = old.get(abs_)
        file_stat = {"dev": st.st_dev, "ino": st.st_ino, "size": st.st_size,
                     "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}
        if (hit and all(hit[0].get(k) == v for k, v in file_stat.items())
                and (hit[0].get("sha") is None or hit[1] is not None)):
            f = dict(hit[0])
            pk = hit[1]
            reused += 1
        else:
            r = parse_file(p)
            parsed += 1
            pk = r["packet"]
            f = {"abs": abs_, **file_stat, "sha": r["sha"], "error": r["error"], "text_len": r["text_len"]}
        f["rel"] = str(p.relative_to(root.parent)) if root.parent in p.parents else abs_
        # Only the parsed original can be reused. Recheck the separate Markdown on every scan.
        f.pop("repair", None)
        f.pop("repair_invalid", None)
        if pk is not None and f.get("sha"):
            packets[f["sha"]] = pk
        files.append(f)
        if progress and i % 20 == 0:
            progress(i, len(all_files))

    # 分類
    for f in files:
        p = Path(f["abs"])
        pk = packets.get(f.get("sha")) if f.get("sha") else None
        f["notes"] = []
        if f.get("error"):
            f["kind"] = "error"
        elif not f.get("sha"):
            f["kind"] = "empty"
        elif any(part in ARCHIVE_DIR_NAMES for part in p.parts):
            f["kind"] = "archived"
        elif not pk or not pk.get("is_packet") or pk.get("template"):
            f["kind"] = "not_packet"
        else:
            f["kind"] = "packet"
        vid, how = file_video_id(p, pk)
        fm = FNAME_RE.match(p.name)
        if vid and fm and fm.group(1) != vid:
            f["notes"].append(f"文件名裡的視頻 ID 是 {fm.group(1)}，正文鏈接是 {vid}，按正文")
        f["video_id"] = vid
        f["video_id_from"] = how
        f["version"] = file_version(p, pk)
        f["n_ideas"] = len(pk.get("ideas") or []) if pk else 0
        f["complete"] = bool(pk) and not pk.get("missing") and all(not i.get("missing") for i in pk.get("ideas") or [])
        f["group"] = (vid if vid else (f"doc-{f['sha'][:10]}" if f.get("sha") else None)) if f["kind"] == "packet" else None
        f["role"] = "invalid" if f["kind"] != "packet" else None

    # 歸組、選代表
    groups: dict[str, list] = {}
    for f in files:
        if f["group"]:
            groups.setdefault(f["group"], []).append(f)
    for g, fs in groups.items():
        fs.sort(key=lambda f: (-(2 if f["n_ideas"] else 1), tuple(-x for x in _vtuple(f["version"])) or (1,),
                               -f["text_len"], f["rel"]))
        rep = fs[0]
        rep["role"] = "rep"
        for f in fs[1:]:
            f["role"] = "dup"
            f["dup_of"] = rep["rel"]
            f["same_content"] = f.get("sha") == rep.get("sha")

    if any((root / ".整理稿").is_dir() for root in dirs):
        from .repair_source import apply_saved
        apply_saved(dirs, (fs[0] for fs in groups.values()), packets)

    # 想法
    ideas = []
    lex = score.merge_lexicon(lexicon)
    for g, fs in sorted(groups.items()):
        rep = fs[0]
        original = packets[rep["sha"]]
        revision = rep.get("repair")
        pk = packets[revision["markdown"]] if revision else original
        unchanged = {i["id"] for i in original["ideas"] if packet.complete(original, i)} if revision else set()
        mat = pk.get("material") or {}
        vid = rep["video_id"]
        url = f"https://www.youtube.com/watch?v={vid}" if vid else None
        dups = [{"rel": f["rel"], "version": f["version"], "n_ideas": f["n_ideas"], "same_content": f["same_content"]}
                for f in fs[1:]]
        for idea in pk.get("ideas") or []:
            repaired = bool(revision and idea["id"] not in unchanged)
            a = score.assess(pk, idea, lex)
            core = idea.get("core") or {}
            missing = list(pk.get("missing") or []) + list(idea.get("missing") or [])
            tags = list(a["tags"])
            if missing:
                tags.append("解析不完整")
            if not vid:
                tags.append("沒有視頻 ID")
            dependency = dependencies.classify_idea(idea, pk)
            ideas.append({
                "key": f"{g}:{idea['id']}", "group": g, "video_id": vid, "url": url,
                "title": mat.get("视频标题") or "", "uploader": mat.get("上传者发布者") or "",
                "duration": mat.get("视频时长") or "", "picture": mat.get("画面读取") or "",
                "coverage": mat.get("覆盖限制") or "",
                "idea_id": idea["id"], "name": idea.get("name") or "", "type": idea.get("type") or "unknown",
                "parent": idea.get("parent") or "",
                "direction": core.get("方向") or "", "timeframe": core.get("周期及用途") or "",
                "instruments": core.get("方法适用品种") or "", "demo_instruments": core.get("视频演示品种") or "",
                "rules": a["rules"], "n_questions": len(idea.get("questions") or []),
                "n_hypotheses": len([h for h in idea.get("hypotheses") or [] if (h.get("direction") or "").strip() not in ("", "无", "無")]),
                "fx_capability": (idea.get("handoff") or {}).get("FX能力与数据条件") or "",
                "version": rep["version"], "path": rep["rel"],
                "sha": revision["markdown"] if repaired else rep["sha"],
                **({"repaired": True} if repaired else {}),
                "fingerprint": idea_fingerprint(pk, idea), "complete": not missing, "missing": missing,
                "score": a["score"], "score_parts": a["parts"], "tags": tags, "instrument": a["instrument"],
                "elements": a["elements"], "symbol": score.symbol_for(idea), "n_dups": len(dups), "dups": dups,
                "siblings": [i["id"] for i in pk.get("ideas") or [] if i["id"] != idea["id"]],
                "dependency": dependency, "blocked": dependency["blocked"],
                "generation_eligible": not missing and not dependency["blocked"],
            })

    counts = {k: sum(1 for f in files if f["kind"] == k) for k in KIND_LABEL}
    counts.update({"files": len(files), "groups": len(groups),
                   "distinct_contents": len({f["sha"] for f in files if f["kind"] == "packet"}),
                   "duplicates": sum(1 for f in files if f.get("role") == "dup"),
                   "ideas": len(ideas), "ideas_main": sum(1 for i in ideas if i["type"] == "main"),
                   "ideas_incomplete": sum(1 for i in ideas if not i["complete"]),
                   "ideas_cot_blocked": sum(1 for i in ideas if i.get("blocked")),
                   "ideas_generation_eligible": sum(1 for i in ideas if i.get("generation_eligible")),
                   "parsed": parsed, "reused": reused})
    idx = {"version": INDEX_VERSION, "parser_version": PARSER_VERSION,
           "scanned_at": _now(), "duration_s": round(time.monotonic() - t0, 2),
           "dirs": [str(d) for d in dirs], "counts": counts, "files": files, "packets": packets, "ideas": ideas}
    if index_path:
        write_index(index_path, idx)
    return idx


def write_index(path: Path, idx: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_index(path: Path) -> dict | None:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("version") != INDEX_VERSION:
        return None
    # v3 indexes predate dependency labels. Recompute from their cached parsed
    # packets without reopening source files, and persist the compatible upgrade.
    changed = False
    packets = d.get("packets") or {}
    for row in d.get("ideas") or []:
        if "dependency" in row and "generation_eligible" in row:
            continue
        pk = packets.get(row.get("sha"))
        idea = next((i for i in (pk or {}).get("ideas") or [] if i.get("id") == row.get("idea_id")), None)
        result = dependencies.classify_idea(idea or {}, pk or {})
        row.update(dependency=result, blocked=result["blocked"], generation_eligible=not result["blocked"])
        changed = True
    if changed:
        count = d.setdefault("counts", {})
        count["ideas_cot_blocked"] = sum(bool(i.get("blocked")) for i in d.get("ideas") or [])
        count["ideas_generation_eligible"] = sum(bool(i.get("generation_eligible")) for i in d.get("ideas") or [])
        write_index(path, d)
    return d
