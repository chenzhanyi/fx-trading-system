"""Small, resumable content-addressed file transfer helpers."""
from __future__ import annotations

import hashlib
from pathlib import Path

CHUNK_SIZE = 1024 * 1024


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(block)
    return digest.hexdigest()


def split_file(path: Path, directory: Path) -> list[tuple[Path, str]]:
    """Write deterministic numbered chunks and return their hashes."""
    chunks: list[tuple[Path, str]] = []
    with path.open("rb") as source:
        index = 0
        while block := source.read(CHUNK_SIZE):
            chunk = directory / f"{index:06d}.part"
            chunk.write_bytes(block)
            chunks.append((chunk, hashlib.sha256(block).hexdigest()))
            index += 1
    return chunks
