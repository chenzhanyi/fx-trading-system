"""Fingerprint-bound author retail-sentiment blockers.

This narrow registry prevents the COT data release from silently standing in
for a separate retail-position/sentiment feed that the author requires.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..data import config

SCHEMA = "fx-author-retail-sentiment-gates-v1"
LABEL = "需外部數據（作者散戶持倉／情緒），暫不可生成"


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _registry_path() -> Path:
    return config.CONFIG_DIR / "cot" / "retail-sentiment-dependencies.json"


def _load() -> dict:
    path = _registry_path()
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing author retail sentiment dependency registry")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise ValueError("invalid author retail sentiment dependency registry schema")
    body = dict(value)
    digest = body.pop("registry_sha256", None)
    if digest != hashlib.sha256(_canonical(body)).hexdigest():
        raise ValueError("author retail sentiment dependency registry SHA mismatch")
    items = value.get("items")
    if not isinstance(items, dict):
        raise ValueError("author retail sentiment dependency registry items must be a mapping")
    for fingerprint, entry in items.items():
        if (not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or not isinstance(entry, dict)
                or entry.get("source_fingerprint") != fingerprint
                or not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("source_requirement_sha256") or ""))
                or not all(isinstance(entry.get(name), str) and entry[name]
                           for name in ("key", "idea_id", "field_path", "evidence_excerpt", "reason", "missing_data"))):
            raise ValueError("invalid source-bound author retail dependency entry")
    return value


def classify(idea: dict, packet: dict) -> dict | None:
    """Return the independent source-bound gate for exact reviewed ideas only."""
    try:
        from .scan import idea_fingerprint
        fingerprint = idea_fingerprint(packet, idea)
        registry = _load()
    except Exception as exc:
        return {
            "blocked": True,
            "label": "外部資料依賴登記無效，暫不可生成",
            "reason": f"作者散戶情緒依賴登記無法核驗：{type(exc).__name__}",
            "source": "dependency_registry",
            "dependency_type": "dependency_registry_unavailable",
            "evidence": [],
        }
    entry = registry["items"].get(fingerprint)
    if not isinstance(entry, dict) or entry.get("idea_id") != idea.get("id"):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        return None
    try:
        from .cot_eligibility import source_requirement_sha256
        requirement_sha = source_requirement_sha256(idea, packet)
    except Exception as exc:
        return {"blocked": True, "label": "外部資料依賴登記無效，暫不可生成",
                "reason": f"散戶情緒來源需求無法核驗：{type(exc).__name__}",
                "source": "dependency_registry", "dependency_type": "dependency_registry_unavailable",
                "evidence": []}
    if entry.get("source_requirement_sha256") != requirement_sha:
        return {"blocked": True, "label": "外部資料依賴登記無效，暫不可生成",
                "reason": "散戶情緒登記的 COT 來源需求 SHA 與原文不同",
                "source": "dependency_registry", "dependency_type": "dependency_registry_unavailable",
                "source_fingerprint": fingerprint, "evidence": []}
    return {
        "blocked": True,
        "label": LABEL,
        "reason": entry["reason"],
        "source": "author_retail_sentiment_requirement",
        "dependency_type": "author_retail_sentiment",
        "source_fingerprint": fingerprint,
        "source_requirement_sha256": requirement_sha,
        "evidence": [{"field_path": entry["field_path"], "text": entry["evidence_excerpt"]}],
        "missing_data": entry["missing_data"],
    }
