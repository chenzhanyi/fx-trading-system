"""跨平台的獨占檔案鎖（POSIX flock / Windows msvcrt.locking），非阻塞。"""
from __future__ import annotations

import os
from pathlib import Path


class LockHeld(RuntimeError):
    """鎖已被別的進程（或同進程另一個持有者）拿著。"""


class FileLock:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._f = None

    def acquire(self, *, note: str | None = None) -> "FileLock":
        if self._f is not None:
            raise LockHeld(f"{self.path} 已由本物件持有")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as e:
                    raise LockHeld(f"{self.path} 已被別的進程鎖住") from e
            else:
                import fcntl
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as e:
                    raise LockHeld(f"{self.path} 已被別的進程鎖住") from e
        except BaseException:
            f.close()
            raise
        self._f = f
        if note is not None:
            # 鎖的是第 0 個位元組；內容只是給人看的 PID 標記（Windows 上鎖住的位元組不可寫，所以寫在旁檔）
            try:
                self.path.with_name(self.path.name + ".pid").write_text(note, encoding="utf-8")
            except OSError:
                pass
        return self

    def release(self):
        f, self._f = self._f, None
        if f is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()
