"""Generation-time engine fingerprint recorded as a final Python comment."""
from __future__ import annotations

import ast
import codecs
import io
import os
import re
import tokenize
from pathlib import Path

_PREFIX = "# fx-generated-engine-sha256:"
_FOOTER = re.compile(rb"(?:^|[\r\n])" + _PREFIX.encode() + rb" ([0-9a-f]{64})(?:\r\n|\r|\n)?\Z")


def read_generation_engine(path: Path) -> str | None:
    """Read a canonical footer without importing the strategy or hashing the live engine."""
    path = Path(path)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, os.SEEK_END) - 160)
            stream.seek(offset)
            tail = stream.read(160)
    except OSError:
        return None
    # A partial first line of a large source cannot count as a standalone comment.
    tail = b"x" + tail if offset else tail.removeprefix(codecs.BOM_UTF8)
    match = _FOOTER.search(tail)
    return match[1].decode("ascii") if match else None


def stamp_generated_source(data: bytes, engine_sha: str) -> bytes:
    """Stamp newly generated UTF-8 source, retaining its BOM, line endings and ordinary comments."""
    if not re.fullmatch(r"[0-9a-f]{64}", engine_sha):
        raise ValueError("生成引擎指紋格式錯誤")
    bom = codecs.BOM_UTF8 if data.startswith(codecs.BOM_UTF8) else b""
    source = data[len(bom):]
    newline_match = re.search(rb"\r\n|\r|\n", source)
    newline = newline_match[0] if newline_match else b"\n"
    if source.rstrip(b"\r\n").endswith(b"\\"):
        # Appending even a comment can complete an invalid trailing line continuation.
        try:
            ast.parse(data)
        except (ValueError, SyntaxError):
            return data
    if _PREFIX.encode() in source:
        lines = source.splitlines(keepends=True)
        reserved = set()
        try:
            tokens = tokenize.generate_tokens(io.StringIO(source.decode("utf-8"), newline=None).readline)
            for token in tokens:
                if (token.type == tokenize.COMMENT and token.string.startswith(_PREFIX)
                        and not token.line[:token.start[1]].strip()):
                    reserved.add(token.start[0] - 1)
        except (IndentationError, tokenize.TokenError):
            return data  # Leave incomplete Python to the ordinary lint step.
        last_content = max((i for i, line in enumerate(lines) if i not in reserved and line.strip()), default=-1)
        for i in reserved:
            # Keep executable line numbers when regeneration moved an old footer into the body.
            lines[i] = lines[i][len(lines[i].rstrip(b"\r\n")):] if i < last_content else b""
        source = b"".join(lines)
    if source and not source.endswith((b"\r", b"\n")):
        source += newline
    return bom + source + f"{_PREFIX} {engine_sha}".encode("ascii") + newline
