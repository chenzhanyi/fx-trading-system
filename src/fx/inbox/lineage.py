"""Deterministic family identity for an exact native Inbox idea key."""
from __future__ import annotations

import hashlib
import re


def family_id_for_key(key: str) -> str:
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}:I\d{2}", key):
        raise ValueError("invalid Inbox idea key")
    # Keep the explicit I number visible so siblings in one packet cannot collapse.
    readable = key.replace(":", "_").lower()
    suffix = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"main_{readable}_{suffix}"
