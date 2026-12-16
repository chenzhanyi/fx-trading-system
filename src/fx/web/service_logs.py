"""Bounded excerpts from the launchd logs displayed in the local service inspector."""
import os
from pathlib import Path
import re
import stat

from .api import ApiError

# Only services exposed by this console have a log viewer. Never accept a client-supplied path.
SERVICES = frozenset(("console", "bridge", "shadow", "relay-demo", "relay-office", "edge-pull-office",
                      "cot-poll", "cot-sync", "genflow", "research", "portfolio-risk", "fxnext-live", "order-gateway", "mt4-order-demo"))
SENSITIVE = re.compile(
    r"(?i)authorization|cookie|bearer\s|private key|(?:password|passwd|secret|token|api[_-]?key)\b"
    r"|://[^/\s]+:[^/\s]+@|\b(?:sk-|gh[pousr]_)[a-zA-Z0-9_-]{12,}|^[A-Za-z0-9+/=]{48,}$"
)


def _tail(directory, filename):
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return {"state": "missing", "lines": [], "updated": None}
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("invalid log")
        offset = max(0, info.st_size - 16384)
        stream.seek(offset)
        lines = stream.read(16384).decode("utf-8", "replace").splitlines()
        if offset:
            lines = lines[1:]
        cleaned = ["［敏感內容已隱去］" if SENSITIVE.search(line.strip()) else line[:700]
                   for line in lines[-18:]]
        return {"state": "ok", "updated": info.st_mtime, "lines": cleaned}


def service_logs(project, service):
    if service not in SERVICES:
        raise ApiError(404, "找不到此服務")
    root = Path(project).resolve()
    folder = root / ".cache/service-manager/logs"
    if folder.resolve() != folder:
        raise ApiError(503, "服務日誌目錄無法讀取")
    streams = {}
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        fd = None
    except OSError:
        raise ApiError(503, "服務日誌目錄無法讀取") from None
    try:
        for name in ("err", "out"):
            try:
                streams[name] = (_tail(fd, f"{service}.{name}.log") if fd is not None
                                 else {"state": "missing", "lines": [], "updated": None})
            except OSError:
                streams[name] = {"state": "unavailable", "lines": [], "updated": None}
    finally:
        if fd is not None:
            os.close(fd)
    return {"service": service, "streams": streams}
