"""Preserve a frozen strategy before returning a manually edited draft sheet."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

from ..stratgen.freeze import read_freeze
from ..stratgen.sheet import CODE_NAME, SHEET_NAME, file_sha256, sheet_sha256

_ARCHIVE_FILES = (SHEET_NAME, CODE_NAME, "凍結.json", "校驗記錄.json")


def _section(text: str, name: str) -> tuple[int, int] | None:
    lines = text.replace("\r\n", "\n").splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.rstrip("\r\n") == f"## {name}"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return start, end


def _replace_section(lines: list[str], span: tuple[int, int], replacement: list[str]) -> list[str]:
    return lines[:span[0]] + replacement + lines[span[1]:]


def _prepare_draft(original: str, edited: str, version: int) -> str:
    if not isinstance(edited, str):
        raise ValueError("編輯後規則單必須是文字")
    lines = edited.replace("\r\n", "\n").splitlines(keepends=True)
    # Preserve the system-owned frozen history exactly as it appeared in the verified original.
    old_lines = original.replace("\r\n", "\n").splitlines(keepends=True)
    old_freeze = _section(original, "凍結記錄")
    new_freeze = _section(edited, "凍結記錄")
    if old_freeze is None:
        raise ValueError("目前規則單缺少「凍結記錄」段落")
    replacement = old_lines[old_freeze[0]:old_freeze[1]]
    if new_freeze:
        lines = _replace_section(lines, new_freeze, replacement)
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.extend(["\n", *replacement])
    info = _section("".join(lines), "基本信息")
    if info is None:
        raise ValueError("規則單缺少「基本信息」段落")
    start, end = info
    version_rows = [i for i in range(start + 1, end) if re.match(r"^\s*\|\s*版本\s*\|", lines[i])]
    status_rows = [i for i in range(start + 1, end) if re.match(r"^\s*\|\s*狀態\s*\|", lines[i])]
    if len(version_rows) != 1 or len(status_rows) != 1:
        raise ValueError("基本信息須各有且只有一行「版本」與「狀態」表格")
    for i, key, val in ((version_rows[0], "版本", str(version)), (status_rows[0], "狀態", "草稿")):
        row = lines[i].rstrip("\r\n").strip()
        if not (row.startswith("|") and row.endswith("|") and row.count("|") >= 3):
            raise ValueError(f"「{key}」不是有效的表格行")
        ending = "\n" if lines[i].endswith("\n") else ""
        lines[i] = f"| {key} | {val} |{ending}"
    result = "".join(lines)
    return result


def _archive(d: Path, version: int) -> None:
    versions = d / ".versions"
    if versions.is_symlink():
        raise ValueError("版本封存目錄 .versions 不可為符號連結")
    versions.mkdir(exist_ok=True)
    if not versions.is_dir():
        raise ValueError(".versions 不是目錄")
    dest = versions / f"v{version}" / d.name
    parent = dest.parent
    if parent.is_symlink():
        raise ValueError("版本封存目錄不可為符號連結")
    sources: dict[str, bytes] = {}
    for name in _ARCHIVE_FILES:
        p = d / name
        if p.is_symlink() or not p.is_file():
            raise ValueError(f"凍結版本缺少一般檔案或檔案為符號連結：{name}")
        sources[name] = p.read_bytes()
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink() or not dest.is_dir():
            raise ValueError(f"版本封存位置不是一般目錄：{dest}")
        for name, content in sources.items():
            p = dest / name
            if p.is_symlink() or not p.is_file() or p.read_bytes() != content:
                raise ValueError(f"既有 v{version} 封存內容不一致：{name}")
        extras = {p.name for p in dest.iterdir()} - set(sources)
        if extras:
            raise ValueError(f"既有 v{version} 封存含有未預期檔案：{', '.join(sorted(extras))}")
        return
    parent.mkdir(exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=f".{d.name}.tmp-", dir=parent))
    try:
        for name, content in sources.items():
            (temp / name).write_bytes(content)
        # Verify the bytes before making the archive visible.
        for name, content in sources.items():
            if (temp / name).read_bytes() != content:
                raise OSError(f"封存驗證失敗：{name}")
        os.replace(temp, dest)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def draft_sheet(d: Path, original: str, edited: str, version: int) -> str:
    """Validate the frozen state, archive it as vN, and return a vN+1 草稿 sheet.

    This function deliberately does not write any current strategy files.
    """
    d = Path(d)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("新版本號必須是正整數")
    sheet_path = d / SHEET_NAME
    if sheet_path.is_symlink() or not sheet_path.is_file():
        raise ValueError("目前規則單不是一般檔案")
    actual = sheet_path.read_text(encoding="utf-8")
    if actual != original:
        raise ValueError("規則單已被其他操作修改，請重新載入後再編輯")
    fz = read_freeze(d)
    cur = (fz or {}).get("current") if isinstance(fz, dict) else None
    if not cur or fz.get("corrupt"):
        raise ValueError("找不到有效的凍結記錄，不能建立修復草稿")
    frozen_version = cur.get("version")
    try:
        frozen_version = int(frozen_version)
    except (ValueError, TypeError):
        raise ValueError("凍結記錄的版本號無效") from None
    if version != frozen_version + 1:
        raise ValueError(f"新版本必須是凍結版本 v{frozen_version} 的下一版（v{frozen_version + 1}）")
    try:
        sheet_version = int(re.search(r"(?m)^\|\s*版本\s*\|\s*(\d+)\s*\|\s*$", original).group(1))
    except (AttributeError, ValueError):
        raise ValueError("目前規則單的版本表格無效") from None
    if sheet_version != frozen_version:
        raise ValueError("規則單版本與凍結記錄不一致")
    code_path = d / CODE_NAME
    if code_path.is_symlink() or not code_path.is_file():
        raise ValueError("目前 strategy.py 不是一般檔案")
    if cur.get("sheet_sha256") != sheet_sha256(sheet_path) or cur.get("code_sha256") != file_sha256(code_path):
        raise ValueError(f"目前檔案與凍結版本 v{frozen_version} 不一致，拒絕覆寫")
    draft = _prepare_draft(original, edited, version)
    _archive(d, frozen_version)
    return draft
