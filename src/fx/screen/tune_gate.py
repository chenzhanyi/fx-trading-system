"""B 類策略必須先經調優批次才能送篩：判斷某個凍結版本是不是「未調優的 B 類」。"""
from __future__ import annotations

import json
import re
from pathlib import Path

REASON = "B 類策略要先跑調優批次，由調優選出參數後自動送篩"
EXCLUDED_REASON = "調優沒找到穩定的參數區，第一批不合格，已排除"


def _is_class_b(code_dir: Path) -> bool:
    try:
        data = json.loads((code_dir / "凍結.json").read_text(encoding="utf-8"))
        return ((data.get("current") or {}).get("screen_v2") or {}).get("classification") == "B"
    except (OSError, ValueError, AttributeError):
        return False


def _retune_product(code_dir: Path, version) -> bool:
    """規則單裡有調優升版登記「參數調優升版 vA→v<當前版本>」。"""
    try:
        text = (code_dir / "規則單.md").read_text(encoding="utf-8")
    except OSError:
        return False
    return re.search(rf"參數調優升版 v\d+→v{int(version)}(?!\d)", text) is not None


def _tune_batch_selected(code_dir: Path, version) -> bool:
    """調優批次的執行記錄顯示：這個版本是它選出高原後（升版或維持預設）要送篩的版本。"""
    root = code_dir.parent.parent / ".cache" / "tune-batch"
    for path in sorted(root.glob("*/state.json")):
        try:
            st = json.loads(path.read_text(encoding="utf-8"))["strategies"].get(code_dir.name) or {}
        except (OSError, ValueError, KeyError, AttributeError):
            continue
        if ((st.get("plateau") or {}).get("status") == "selected"
                and (st.get("screen") or {}).get("version") == version):
            return True
    return False


def _first_batch_failed(code_dir: Path, version) -> bool:
    """調優批次已判這個版本（以批次清單裡的版本為準）第一批不合格。"""
    root = code_dir.parent.parent
    for path in sorted((root / ".cache" / "tune-batch").glob("*/state.json")):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if (state["strategies"].get(code_dir.name) or {}).get("phase") != "first_batch_fail":
                continue
            manifest = json.loads((root / state["manifest_path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
        if any(e.get("code") == code_dir.name and e.get("version") == version
               for e in manifest.get("strategies") or []):
            return True
    return False


def untuned_b_reason(code_dir: Path, version) -> str | None:
    """未過調優批次的 B 類返回拒絕原因（未調優／第一批不合格已排除）；A 類、已調優或調優批次產物返回 None。"""
    code_dir = Path(code_dir)
    if not isinstance(version, int) or isinstance(version, bool) or not _is_class_b(code_dir):
        return None
    if _retune_product(code_dir, version) or _tune_batch_selected(code_dir, version):
        return None
    return EXCLUDED_REASON if _first_batch_failed(code_dir, version) else REASON
