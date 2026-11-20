"""Source and ledger binding for manager-visible shadow pass receipts."""
from __future__ import annotations

import hashlib
from pathlib import Path


RECEIPT_SCHEMA = "fx-shadow-safe-pass-v2"


def configured_ledger_root(project_root, settings) -> Path:
    """Resolve the configured ledger, deliberately ignoring FX_SHADOW_DIR."""
    project = Path(project_root).resolve()
    raw = Path((settings.get("shadow") or {}).get("directory", "data/shadow"))
    return (raw if raw.is_absolute() else project / raw).resolve()


def source_sha256() -> str:
    """Bind a pass receipt to the runner and recorder implementation in use."""
    package = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for name in ("cli.py", "runner.py", "pass_receipt.py"):
        data = (package / name).read_bytes()
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


# A running daemon keeps the version it actually imported. Updating the source
# files on disk does not let an old process mint a receipt for the new version.
CURRENT_SOURCE_SHA256 = source_sha256()


def validated_receipt(payload, expected_ledger_root) -> dict:
    """Return receipt only when its schema, ledger and current source all match."""
    if not isinstance(payload, dict) or payload.get("schema") != RECEIPT_SCHEMA:
        return {}
    try:
        actual = Path(payload["ledger_root"]).resolve(strict=False)
        expected = Path(expected_ledger_root).resolve(strict=False)
    except (KeyError, TypeError, OSError):
        return {}
    if actual != expected or payload.get("source_sha256") != CURRENT_SOURCE_SHA256:
        return {}
    if not isinstance(payload.get("last_inspection_utc"), str):
        return {}
    return payload
