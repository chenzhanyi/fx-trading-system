"""流程狀態文件 `strategies/<代號>/流程狀態.json`（入庫）與導入。

狀態全部在文件裡：平台重啟後從文件恢復，運行中的步驟標「中斷」。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

STATE_NAME = "流程狀態.json"
SOURCE_DIR = "來源"
ORIGINAL_NAME = "01-原始說明.md"
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
TEXT_SUFFIXES = (".md", ".markdown", ".txt")

STEPS = {"sheet": "寫規則單", "ruling": "併入裁定", "impl": "寫實現", "review": "抽查", "freeze": "凍結"}
RUNNING_LABEL = {"sheet": "寫規則單中", "ruling": "併入裁定中", "impl": "寫實現中", "review": "抽查中", "freeze": "凍結中"}
STATE_LABEL = {
    "imported": "已導入", "queued": "排隊中", "running": "運行中",
    "sheet_failed": "規則單未通過", "awaiting_ruling": "等裁定", "engine_gap": "引擎做不到",
    "impl_blocked": "實現受阻", "impl_failed": "實現未通過", "zero_trades": "零成交，需查原因",
    "review_mismatch": "抽查不符", "review_failed": "抽查沒有結論",
    "freezable": "可凍結", "frozen": "已凍結",
    "interrupted": "中斷", "cancelled": "已取消", "quota": "額度用盡，可稍後重試", "error": "出錯",
}
ACTIVE = {"queued", "running"}
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def lock_for(code_dir: Path) -> threading.Lock:
    k = str(Path(code_dir).resolve())
    with _locks_guard:
        return _locks.setdefault(k, threading.Lock())


def read(code_dir: Path) -> dict | None:
    p = Path(code_dir) / STATE_NAME
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def write(code_dir: Path, st: dict) -> None:
    st["updated"] = now_iso()
    p = Path(code_dir) / STATE_NAME
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def update(code_dir: Path, **kw) -> dict:
    with lock_for(code_dir):
        st = read(code_dir) or {}
        st.update(kw)
        write(code_dir, st)
        return st


def label(st: dict) -> str:
    s = st.get("state")
    if s == "running":
        return RUNNING_LABEL.get(st.get("running_step"), "運行中")
    return STATE_LABEL.get(s, s or "—")


# ── 導入 ───────────────────────────────────────────────
class ImportError_(Exception):
    pass


def code_from_filename(name: str, taken: set[str], today: datetime | None = None) -> str:
    """文件名 → 代號：小寫英文數字底線；生成不出來（例如中文文件名）⟹ s<日期>_<序號>。"""
    stem = re.sub(r"\.(md|markdown|txt)$", "", (name or "").strip(), flags=re.I)
    c = re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_")
    c = re.sub(r"_+", "_", c)
    if c and not c[0].isalpha():
        c = "s_" + c
    c = c[:40]
    if CODE_RE.fullmatch(c or "") and len(re.sub(r"[^a-z]", "", c)) >= 2:
        return c
    d = (today or datetime.now(timezone.utc)).strftime("%Y%m%d")
    n = 1
    while f"s{d}_{n}" in taken:
        n += 1
    return f"s{d}_{n}"


def check_text(raw: str, max_bytes: int) -> str:
    if not isinstance(raw, str):
        raise ImportError_("內容不是文本")
    if len(raw.encode("utf-8")) > max_bytes:
        raise ImportError_(f"內容超過 {max_bytes // 1024} KB 上限")
    if "\x00" in raw:
        raise ImportError_("內容不是文本（含二進制字符）")
    bad = sum(1 for ch in raw if ord(ch) < 32 and ch not in "\n\r\t")
    if bad > 0:
        raise ImportError_("內容不是純文本（含控制字符）")
    if not raw.strip():
        raise ImportError_("內容是空的")
    return raw.replace("\r\n", "\n")


def title_from_text(text: str, fallback: str) -> str:
    for line in text.split("\n"):
        t = line.strip().lstrip("#").strip()
        if t:
            return t[:60]
    return fallback


def create(root: Path, *, code: str, text: str, symbol: str, tf_hint: str | None, auto_freeze: bool,
           filename: str | None, reserved: set[str] = frozenset()) -> Path:
    """建 strategies/<代號>/來源/01-原始說明.md 與流程狀態文件。重名拒絕。"""
    if not CODE_RE.fullmatch(code or ""):
        raise ImportError_(f"代號「{code}」不合法：只能用小寫英文、數字、底線，英文開頭，最多 48 個字符")
    if code in reserved:
        raise ImportError_(f"代號「{code}」與系統內置的策略重名")
    root = Path(root)
    d = root / code
    if d.exists():
        raise ImportError_(f"代號「{code}」已經有了，請換一個")
    (d / SOURCE_DIR).mkdir(parents=True)
    (d / SOURCE_DIR / ORIGINAL_NAME).write_text(text, encoding="utf-8")
    st = {"code": code, "title": title_from_text(text, code), "symbol": symbol, "tf_hint": tf_hint or None,
          "auto_freeze": bool(auto_freeze), "source_file": filename or "（粘貼的文本）",
          "created": now_iso(), "state": "imported", "state_note": "", "last_step": None,
          "steps": [], "lint": None, "verify": None, "blocked_issues": [], "review": None}
    write(d, st)
    return d


def list_dirs(root: Path) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and CODE_RE.fullmatch(p.name) and (p / STATE_NAME).is_file())
