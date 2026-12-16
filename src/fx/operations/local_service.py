"""Shared single-writer lease and bounded local JSON frames for managed services."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager

MAX_FRAME = 64 * 1024 * 1024


@contextmanager
def ownership(directory, owner, busy):
    import fcntl
    if directory.is_symlink():
        raise ValueError("不支援連結目錄")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "owner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        # Protect the gap between taking the long-lived lease and replacing
        # the crashed owner's ID. A reader must never pair the new lock with
        # the previous owner's still-fresh running snapshot.
        guard = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for attempt in range(4):
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    fcntl.flock(guard, fcntl.LOCK_UN)
                    if attempt == 3:
                        raise RuntimeError(busy) from None
                    time.sleep(.01)
            stream.truncate(0)
            stream.write(owner)
            stream.flush()
        finally:
            os.close(guard)
        yield stream.fileno()


def holder(directory):
    import fcntl
    try:
        guard = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fd = os.open("owner.lock", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=guard)
        except BlockingIOError:
            return ""  # Startup in progress, no usable identity yet.
        except FileNotFoundError:
            return None
        with os.fdopen(fd) as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return stream.read(32)
        return None
    finally:
        os.close(guard)


def send(conn, value, *, error):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(raw) >= MAX_FRAME:
        raise error(413, "這次資料量過大，請分批處理")
    conn.sendall(raw + b"\n")


def receive(conn):
    with conn.makefile("rb") as stream:
        line = stream.readline(MAX_FRAME + 1)
    if not line.endswith(b"\n"):
        raise ValueError("incomplete request")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("invalid request")
    return value
