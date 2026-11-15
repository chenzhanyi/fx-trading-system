"""Verify and link one immutable cached workstation market object."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path


def link_verified(cache: Path, target: Path, digest: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("cached market file checksum is invalid")
    source = cache / f"{digest}.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    checksum = hashlib.sha256()
    try:
        os.link(source, target)
    except OSError:
        # Some Windows filesystems disallow hardlinks. Verify while copying.
        with source.open("rb") as stream, target.open("xb") as out:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
                out.write(block)
    else:
        with target.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
    if checksum.hexdigest() != digest:
        target.unlink()
        raise ValueError("cached market file checksum mismatch")
