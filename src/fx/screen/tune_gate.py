"""B 類策略必須先經調優批次才能送篩：判斷某個凍結版本是不是「未調優的 B 類」。"""
from __future__ import annotations

import json
import subprocess
from functools import cache, partial
from pathlib import Path

REASON = "B 類策略要先跑調優批次，由調優選出參數後自動送篩"
EXCLUDED_REASON = "調優沒找到穩定的參數區，第一批不合格，已排除"


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _is_class_b(code_dir: Path) -> bool:
    try:
        data = json.loads((code_dir / "凍結.json").read_text(encoding="utf-8"))
        return ((data.get("current") or {}).get("screen_v2") or {}).get("classification") == "B"
    except (OSError, ValueError, AttributeError):
        return False


def _committed(root: Path, rel) -> bool:
    """批次清單是倉庫裡已提交的檔案（git ls-files 認得）；讀不到 git 一律當未提交。"""
    if not isinstance(rel, str) or not rel:
        return False
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", "--", rel],
                             capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


def _retune_product(code_dir: Path, version, read_json) -> bool:
    """這個版本是調優批次升版的產物：某份批次執行記錄裡該策略的 retune.to_version 等於它，
    且該批次的清單檔已提交。人手 `fx strategy retune`（只在規則單留字樣）不算。"""
    root = code_dir.parent.parent
    for path in sorted((root / ".cache" / "tune-batch").glob("*/state.json")):
        try:
            state = read_json(path)
            st = state["strategies"].get(code_dir.name) or {}
            if (st.get("retune") or {}).get("to_version") != version:
                continue
            if _committed(root, state.get("manifest_path")):
                return True
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
    return False


def _tune_batch_selected(code_dir: Path, version, read_json) -> bool:
    """調優批次的執行記錄顯示：這個版本是它選出高原後（升版或維持預設）要送篩的版本。"""
    root = code_dir.parent.parent / ".cache" / "tune-batch"
    for path in sorted(root.glob("*/state.json")):
        try:
            st = read_json(path)["strategies"].get(code_dir.name) or {}
        except (OSError, ValueError, KeyError, AttributeError):
            continue
        if ((st.get("plateau") or {}).get("status") == "selected"
                and (st.get("screen") or {}).get("version") == version):
            return True
    return False


def _first_batch_failed(code_dir: Path, version, read_json) -> bool:
    """調優批次已判這個版本（以批次清單裡的版本為準）第一批不合格。"""
    root = code_dir.parent.parent
    for path in sorted((root / ".cache" / "tune-batch").glob("*/state.json")):
        try:
            state = read_json(path)
            if (state["strategies"].get(code_dir.name) or {}).get("phase") != "first_batch_fail":
                continue
            manifest = read_json(root / state["manifest_path"])
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
        if any(e.get("code") == code_dir.name and e.get("version") == version
               for e in manifest.get("strategies") or []):
            return True
    return False


def _untuned_b_reason(code_dir: Path, version, *, read_json) -> str | None:
    code_dir = Path(code_dir)
    if not isinstance(version, int) or isinstance(version, bool) or not _is_class_b(code_dir):
        return None
    if _retune_product(code_dir, version, read_json) or _tune_batch_selected(code_dir, version, read_json):
        return None
    return EXCLUDED_REASON if _first_batch_failed(code_dir, version, read_json) else REASON


def untuned_b_reason(code_dir: Path, version) -> str | None:
    """未過調優批次的 B 類返回拒絕原因（未調優／第一批不合格已排除）；A 類、已調優或調優批次產物返回 None。"""
    return _untuned_b_reason(code_dir, version, read_json=_read_json)


def list_tune_reason_reader():
    """每次篩選列表請求共用其批次記錄及清單的解碼結果。"""
    return partial(_untuned_b_reason, read_json=cache(_read_json))
