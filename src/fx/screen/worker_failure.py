"""Read the evidence for a failed remote screen without changing the queue or exposing its logs."""
from __future__ import annotations

from contextlib import ExitStack
import os
import re
import stat
import threading


# _worker_payload writes one private report per attempt. Screen job IDs and remote
# attempt tags are independent, so the job's own diagnostic must confirm the reference.
_REPORT = re.compile(
    r"(?:篩選失敗：)?(?:RuntimeError: )?工作站未回傳有效回測結果（返回碼 255；"
    r"(?:工作站輸出不是有效結果|PowerShell 錯誤輸出)，診斷 \.cache/worker-diagnostics/"
    r"(screen-[0-9a-f]{12})-([0-9a-f]{8})\.txt）"
)
_SSH_TIMEOUT = re.compile(
    rb"(?:Timeout, server \S{1,255} not responding\.?|"
    rb"ssh: connect to host \S{1,255} port [0-9]{1,5}: (?:Operation|Connection) timed out|"
    rb"Connection timed out during banner exchange|Connection to \S{1,255} port [0-9]{1,5} timed out)"
)
_WORKER_LIMIT = 32 * 1024  # The writer retains 12 KiB per stream plus a short header.
_cache = {}
_cache_lock = threading.Lock()


def _reference(message):
    if isinstance(message, str):
        last = message.rstrip().rsplit("\n", 1)[-1].strip()
        match = _REPORT.fullmatch(last)
        if match:
            return match.groups()
    return None


def _directory(stack, name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _report_file(stack, cache_fd, folder, filename):
    directory = _directory(stack, folder, cache_fd)
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("invalid diagnostic file")
    stream = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
    return stream, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verified_kind(screen, worker, host, tag, attempt):
    size = screen.seek(0, os.SEEK_END)
    screen.seek(max(0, size - 2048))
    if _reference(screen.read(2048).decode("utf-8", errors="replace")) != (tag, attempt):
        return None
    header = f"host={host}\ntag={tag}\nattempt={attempt}\nreturncode=255\n\n[stdout tail]\n".encode("ascii")
    body = worker.read(_WORKER_LIMIT + 1)
    if len(body) > _WORKER_LIMIT or not body.startswith(header) or not body.endswith(b"\n"):
        return None
    # stdout can contain arbitrary text, even a copy of the stderr separator.
    _, separator, stderr = body.rpartition(b"\n\n[stderr tail]\n")
    if separator and _SSH_TIMEOUT.fullmatch(stderr.rstrip().rsplit(b"\n", 1)[-1].strip()):
        return "worker_timeout"
    return None


def worker_failure_kind(project_root, job):
    """Return an optional display-only cause corroborated by this job's own diagnostic files."""
    if job.get("state") != "error":
        return None
    ref = _reference(job.get("message"))
    jid, host = job.get("id"), job.get("worker")
    if (not ref or not isinstance(jid, str) or not re.fullmatch(r"[0-9a-f]{12}", jid)
            or job.get("diagnostic") != f".cache/screen-diagnostics/{jid}.txt"
            or not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", host)
            or host in ("auto", "local", "unknown")):
        return None
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        return None
    tag, attempt = ref
    try:
        with ExitStack() as stack:
            root = _directory(stack, project_root)
            cache = _directory(stack, ".cache", root)
            screen, screen_stamp = _report_file(stack, cache, "screen-diagnostics", f"{jid}.txt")
            worker, worker_stamp = _report_file(stack, cache, "worker-diagnostics", f"{tag}-{attempt}.txt")
            key = (jid, host, tag, attempt, screen_stamp, worker_stamp)
            # Polls reuse only the classification. Replaced, edited or removed files are rechecked.
            with _cache_lock:
                if key in _cache:
                    return _cache[key]
            kind = _verified_kind(screen, worker, host, tag, attempt)
            with _cache_lock:
                if len(_cache) >= 256:
                    _cache.pop(next(iter(_cache)))
                _cache[key] = kind
            return kind
    except (OSError, ValueError):
        return None
