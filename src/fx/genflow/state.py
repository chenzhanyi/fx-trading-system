"""流程狀態文件 `strategies/<代號>/流程狀態.json`（入庫）與導入。

生成服務依這些記錄恢復佇列、辨認尚待核實的步驟。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

STATE_NAME = "流程狀態.json"
SOURCE_DIR = "來源"
ORIGINAL_NAME = "01-原始說明.md"
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
TEXT_SUFFIXES = (".md", ".markdown", ".txt")

STEPS = {"sheet": "寫規則單", "ruling": "併入裁定", "impl": "寫實現", "verify": "重新校驗", "review": "抽查", "freeze": "凍結",
         "tunable": "轉調參"}
RUNNING_LABEL = {"sheet": "寫規則單中", "ruling": "併入裁定中", "impl": "寫實現中", "review": "抽查中", "freeze": "凍結中",
                 "tunable": "轉調參中"}
STATE_LABEL = {
    "imported": "已導入", "queued": "排隊中", "running": "運行中",
    "sheet_failed": "規則單未通過", "awaiting_ruling": "等裁定", "engine_gap": "引擎做不到",
    "impl_blocked": "實現受阻", "impl_failed": "實現未通過", "zero_trades": "校驗區間無成交",
    "review_mismatch": "抽查不符", "review_failed": "抽查沒有結論", "review_unclear": "抽查發現規則含糊",
    "freezable": "可凍結", "frozen": "已凍結",
    "interrupted": "中斷", "cancelled": "已取消", "quota": "額度用盡，可稍後重試", "error": "出錯",
    "skipped": "跳過（引擎做不到）", "eliminated": "已淘汰",
    # 用戶 2026-12-08 裁定：參數全固定的已凍結策略要先轉成可調參數版本
    "tunable_failed": "轉調參未通過",
}
# 未決問題怎麼處理：manual 等用戶逐題裁定（原有行為）；ai 用戶已批量授權 AI 補完（收件庫導入的默認）
RULING_MODES = {"manual": "等我裁定", "ai": "AI 補完"}
ROLES = ("sheet", "impl", "review")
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


def review_freeze_issue(st: dict | None) -> str | None:
    """Return why a genflow-managed task lacks review approval for freezing.

    Hand-authored strategies have no flow state and remain governed by stratgen's
    lint/verify gates. A generated task must have a complete, affirmative review;
    a verified zero-trade interval is the intentional no-sample exception.
    """
    if not isinstance(st, dict):
        return None
    state = st.get("state")
    if state == "eliminated":
        return "已淘汰，不能凍結；要精調請手動重跑"
    if state in ("review_failed", "review_mismatch", "review_unclear"):
        return "抽查尚未通過，不能凍結"
    review = st.get("review")
    if not isinstance(review, dict):
        return "生成流程尚無抽查結論，不能凍結"
    verify = st.get("verify")
    if verify is not None and not isinstance(verify, dict):
        return "流程校驗記錄格式無效，不能確認凍結資格"
    verify = verify or {}
    sizing_issue = ("抽查與校驗的基礎倉位記錄不一致，請重新校驗並抽查"
                    if review.get("verification_sizing") != verify.get("verification_sizing") else None)
    n = verify.get("n_trades")
    if verify.get("passed") is True and isinstance(n, (int, float)) and not isinstance(n, bool) and n == 0:
        if review.get("skipped") is True:
            return sizing_issue
        return "零成交流程抽查狀態無效，不能凍結"
    verdicts = review.get("verdicts")
    if isinstance(verdicts, list) and verdicts and all(
            isinstance(v, dict) and v.get("verdict") == "符合" for v in verdicts):
        return sizing_issue
    if isinstance(verdicts, list) and any(isinstance(v, dict) and v.get("verdict") == "不符合" for v in verdicts):
        return "抽查有成交不符合規則單，不能凍結"
    if isinstance(verdicts, list) and any(isinstance(v, dict) and v.get("verdict") == "算不出來" for v in verdicts):
        return "抽查有成交算不出來，不能凍結"
    return "抽查結論缺少有效且完整的符合判定，不能凍結"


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
    if s == "interrupted" and st.get("recovery_hold"):
        return "中斷待核實"
    if s == "skipped" and st.get("data_gap"):
        return "跳過（缺少必要資料）"
    if s == "engine_gap":
        if st.get("data_gap"):
            return "缺少必要資料，等裁定"
        if (st.get("steps") or [{}])[-1].get("failure_kind") == "unconfirmed_data_gap":
            return "資料需求待人工確認"
    if s == "running":
        return RUNNING_LABEL.get(st.get("running_step"), "運行中")
    if s == "error":
        steps = st.get("steps")
        if isinstance(steps, list) and steps and isinstance(steps[-1], dict) and steps[-1].get("failure_kind") == "tool_blocked":
            return "生成工具受阻"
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
           filename: str | None, reserved: set[str] = frozenset(), ruling_mode: str = "manual",
           models: dict | None = None, auto_retry: bool = False, origin: dict | None = None,
           source_capture: dict | None = None) -> Path:
    """建 strategies/<代號>/來源/01-原始說明.md 與流程狀態文件。重名拒絕。"""
    if not CODE_RE.fullmatch(code or ""):
        raise ImportError_(f"代號「{code}」不合法：只能用小寫英文、數字、底線，英文開頭，最多 48 個字符")
    if code in reserved:
        raise ImportError_(f"代號「{code}」與系統內置的策略重名")
    root = Path(root)
    d = root / code
    if d.exists():
        raise ImportError_(f"代號「{code}」已經有了，請換一個")
    st = {"code": code, "title": title_from_text(text, code), "symbol": symbol, "tf_hint": tf_hint or None,
          "auto_freeze": bool(auto_freeze), "source_file": filename or "（粘貼的文本）",
          "created": now_iso(), "state": "imported", "state_note": "", "last_step": None,
          "steps": [], "lint": None, "verify": None, "blocked_issues": [], "review": None,
          "ruling_mode": ruling_mode if ruling_mode in RULING_MODES else "manual", "models": models or {},
          "auto_retry": bool(auto_retry), "auto_retries": 0, "ai_fill_rounds": 0}
    if origin:
        st["origin"] = origin
    if source_capture:
        st["source_capture"] = source_capture
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".import-", dir=root) as staging:
        pending = Path(staging) / code
        (pending / SOURCE_DIR).mkdir(parents=True)
        (pending / SOURCE_DIR / ORIGINAL_NAME).write_text(text, encoding="utf-8")
        write(pending, st)
        try:
            pending.rename(d)
        except OSError:
            if d.exists() or d.is_symlink():
                raise ImportError_(f"代號「{code}」已經有了，請換一個") from None
            raise
    return d


def list_dirs(root: Path) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if CODE_RE.fullmatch(p.name) and not p.is_symlink()
                  and p.is_dir() and not (p / STATE_NAME).is_symlink() and (p / STATE_NAME).is_file())
