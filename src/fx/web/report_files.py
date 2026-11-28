"""Read saved JSON reports from a fixed, read-only report directory."""
from __future__ import annotations

import fnmatch
import json
import os
import stat


def read_reports(root, parts, pattern):
    """Yield (filename, object) from a safely traversed report directory.

    Symlinked path components and files are rejected. Individual invalid or unreadable
    reports are skipped so one bad artifact cannot hide the rest of the report list.
    """
    if not parts or any(not isinstance(part, str) or part in ("", ".", "..") or "/" in part for part in parts):
        return []
    flags_dir = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags_file = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = None
    try:
        root_path = os.path.abspath(os.fspath(root))
        fd = os.open(os.path.sep, flags_dir)
        for part in (*[p for p in root_path.split(os.path.sep) if p], *parts):
            next_fd = os.open(part, flags_dir, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        names = sorted(os.listdir(fd))
        result = []
        for name in names:
            if not fnmatch.fnmatchcase(name, pattern) or not name.endswith(".json"):
                continue
            try:
                file_fd = os.open(name, flags_file, dir_fd=fd)
                try:
                    if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                        continue
                    with os.fdopen(file_fd, "r", encoding="utf-8") as stream:
                        file_fd = -1
                        value = json.load(stream)
                    if isinstance(value, dict):
                        result.append((name, value))
                finally:
                    if file_fd >= 0:
                        os.close(file_fd)
            except (OSError, UnicodeError, ValueError, RecursionError):
                continue
        return result
    except (OSError, TypeError, ValueError):
        return []
    finally:
        if fd is not None:
            os.close(fd)
