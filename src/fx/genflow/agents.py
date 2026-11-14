"""Validation helpers for locally configured GenFlow agent profiles.

Profiles select one of the existing Claude/Codex adapters. They cannot supply
adapter flags or alter the strategy sandbox.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import state as stt

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+:/@-]{0,127}")
_PROVIDERS = {"claude", "codex"}
_EFFORTS = {"low", "medium", "high", "xhigh"}


def load_profiles(raw) -> dict[str, dict[str, str]]:
    """Validate ``gen.agent_profiles`` and return normalized public fields.

    Each profile requires a safe ID, display name, supported provider, binary,
    model, and effort. The binary is a command/path string; resolving it to an
    executable is intentionally the caller's responsibility.
    """
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise stt.ImportError_("agent_profiles 格式不對")
    out: dict[str, dict[str, str]] = {}
    for profile_id, value in raw.items():
        if not isinstance(profile_id, str) or not _ID_RE.fullmatch(profile_id):
            raise stt.ImportError_("代理 ID 格式不對")
        if not isinstance(value, dict):
            raise stt.ImportError_(f"代理 {profile_id} 設置格式不對")
        name, provider, binary, model, effort = (value.get(k) for k in
                                                  ("name", "provider", "binary", "model", "effort"))
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or any(ord(c) < 32 for c in name):
            raise stt.ImportError_(f"代理 {profile_id} 名稱不對")
        if not isinstance(provider, str) or provider not in _PROVIDERS:
            raise stt.ImportError_(f"代理 {profile_id} provider 只能是 claude 或 codex")
        if (not isinstance(binary, str) or any(not c.isprintable() for c in binary)
                or not (Path(binary).is_absolute() or _VALUE_RE.fullmatch(binary))):
            raise stt.ImportError_(f"代理 {profile_id} binary 格式不對")
        if not isinstance(model, str) or not _VALUE_RE.fullmatch(model):
            raise stt.ImportError_(f"代理 {profile_id} model 格式不對")
        allowed_efforts = _EFFORTS if provider == "codex" else (_EFFORTS - {"xhigh"})
        if not isinstance(effort, str) or effort not in allowed_efforts:
            allowed = "low、medium、high、xhigh" if provider == "codex" else "low、medium、high"
            raise stt.ImportError_(f"代理 {profile_id} effort 只能是 {allowed}")
        out[profile_id] = {"name": name.strip(), "provider": provider, "binary": binary,
                           "model": model, "effort": effort}
    return out
