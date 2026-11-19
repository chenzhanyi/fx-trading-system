"""Trusted raw-source capture and content-addressed archival for strategy intake."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path


class IngestError(ValueError):
    pass


def safe_suffix(filename: str | None) -> str:
    suffix = Path(filename or "").suffix.lower()
    return suffix if suffix in {".docx", ".md", ".markdown", ".txt"} else ".txt"


class SourceArchive:
    """Write exact source bytes under a SHA-256 name, outside strategy workspaces."""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def put(self, raw: bytes, *, filename: str | None = None) -> dict:
        if not isinstance(raw, bytes):
            raise TypeError("raw source must be bytes")
        digest = hashlib.sha256(raw).hexdigest()
        suffix = safe_suffix(filename)
        directory = self.root / digest[:2]
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink() or directory.resolve().parent != self.root:
            raise IngestError("原文封存目錄不安全")
        destination = directory / f"{digest}{suffix}"
        fd, temp_name = tempfile.mkstemp(prefix=f".{digest}.", suffix=".tmp", dir=directory)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb", closefd=True) as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            try:
                # Same-directory hard-link publication is atomic and fails if a
                # prior immutable object already owns this content-addressed name.
                os.link(temp, destination, follow_symlinks=False)
            except FileExistsError:
                if destination.is_symlink() or not destination.is_file():
                    raise IngestError("原文封存目標不是普通文件") from None
                existing = destination.read_bytes()
                if hashlib.sha256(existing).hexdigest() != digest or existing != raw:
                    raise IngestError("同 SHA 封存檔內容不一致")
        finally:
            temp.unlink(missing_ok=True)
        return {"sha256": digest, "size_bytes": len(raw),
                "archive_ref": destination.relative_to(self.root).as_posix(),
                "filename": Path(filename).name if filename else None,
                "suffix": suffix}

    def verify(self, receipt: dict) -> bytes:
        if not isinstance(receipt, dict):
            raise IngestError("原文封存收據格式不對")
        digest, ref, suffix = receipt.get("sha256"), receipt.get("archive_ref"), receipt.get("suffix")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise IngestError("原文封存 SHA 格式不對")
        if suffix not in {".docx", ".md", ".markdown", ".txt"}:
            raise IngestError("原文封存副檔名格式不對")
        path = self.root / digest[:2] / f"{digest}{suffix}"
        if ref != path.relative_to(self.root).as_posix():
            raise IngestError("原文封存引用不是 canonical path")
        if path.is_symlink() or path.resolve().parent != (self.root / digest[:2]).resolve():
            raise IngestError("原文封存路徑越界")
        try:
            mode = path.stat().st_mode
            raw = path.read_bytes()
        except OSError:
            raise IngestError("找不到封存的原文") from None
        if not stat.S_ISREG(mode) or len(raw) != receipt.get("size_bytes") or hashlib.sha256(raw).hexdigest() != digest:
            raise IngestError("封存原文與 SHA/大小不一致")
        return raw
