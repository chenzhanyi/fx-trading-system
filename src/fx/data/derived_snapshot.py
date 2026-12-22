"""年度 Parquet 的批次發布。current.json 在「完整暫存」和「同步完成的原路徑」間原子切換。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .._atomic import replacement_path
from . import store
from .resample import TIMEFRAMES

YEAR_FILES = "[0-9][0-9][0-9][0-9].parquet"
STAGE_MARKER = ".fx-derived-staging"


@dataclass(frozen=True)
class Publication:
    root: Path
    symbol: str
    generation: str = ""
    staged: dict = field(default_factory=dict)
    since_year: int | None = None

    @property
    def control(self):
        return self.root / f".{self.symbol}.snapshot"

    def directory(self, tf):
        if tf == "M1":
            return store.m1_dir(self.root.parent, self.symbol)
        parent = self.control / "staged" if tf in self.staged else self.root
        return parent / tf / self.symbol

    def save(self):
        state = {"generation": self.generation, "staged": self.staged, "since_year": self.since_year}
        with replacement_path(self.control / "current.json") as tmp:
            tmp.write_text(json.dumps(state), encoding="utf-8")

    def verify(self, *, contents=False):
        for tf, manifest in self.staged.items():
            directory = self.directory(tf)
            if not directory.is_dir():
                raise FileNotFoundError(directory)
            sizes = {p.name: p.stat().st_size for p in directory.glob(YEAR_FILES)}
            if sizes != {name: record[0] for name, record in manifest.items()}:
                raise OSError(f"{self.symbol} {tf} 的暫存年度或檔案長度與發布清單不符")
            if contents:
                for name, (_, digest) in manifest.items():
                    if _digest(directory / name) != digest:
                        raise OSError(f"{self.symbol} {tf} {name} 的內容與發布清單不符")


def file_record(path):
    return [path.stat().st_size, _digest(path)]


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def current(root, symbol):
    legacy = Publication(root, symbol)
    if legacy.control.is_symlink():
        raise OSError(f"派生行情的發布目錄不可使用符號連結 {legacy.control}")
    try:
        raw = (legacy.control / "current.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return legacy
    state = json.loads(raw)
    generation, staged, since = state["generation"], state["staged"], state["since_year"]
    if (not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation) or
            not isinstance(staged, dict) or any(tf not in TIMEFRAMES for tf in staged) or
            (since is not None and type(since) is not int)):
        raise ValueError(f"{symbol} 的派生行情發布記錄無效")
    for files in staged.values():
        if not isinstance(files, dict) or (not files and since is None):
            raise ValueError(f"{symbol} 的派生行情年度清單無效")
        for name, (size, digest) in files.items():
            if (not re.fullmatch(r"[0-9]{4}\.parquet", name) or type(size) is not int
                    or size <= 0 or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                raise ValueError(f"{symbol} 的派生行情年度清單無效")
    return Publication(root, symbol, generation, staged, since)


@contextmanager
def share_existing(path):
    """讀者不建立檔案。既有年度及月增量寫者使用同一份鎖。"""
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        yield False
        return
    with stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_RLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
        yield True


class SnapshotBusy(RuntimeError):
    """整個查詢多次遇上發布。讀者可稍後重試。"""


def read_snapshot(data_dir, symbol, read, *, include_m1=False, m1_only=False):
    """跨年查詢遇發布交錯會重讀。純 M1 只依賴年度底檔和月增量，混合查詢另核對派生發布。"""
    root = Path(data_dir) / "derived"
    monthly = store.delta_dir(data_dir, symbol) / ".writer.lock"
    annual = store.m1_dir(data_dir, symbol) / ".writer.lock"
    for attempt in range(4):
        with ExitStack() as locks:
            missing = []
            if not locks.enter_context(share_existing(monthly)):
                missing.append(monthly)
            if m1_only or include_m1 or monthly.parent.is_dir():
                if not locks.enter_context(share_existing(annual)):
                    missing.append(annual)
            snapshot = Publication(root, symbol) if m1_only else current(root, symbol)

            def unchanged():
                # 新品種的第一個寫者可能才剛建立鎖；這次必須重新取得它。
                return (m1_only or snapshot == current(root, symbol)) and not any(path.exists() for path in missing)

            try:
                snapshot.verify()
                result = read(snapshot)
            except Exception:
                if unchanged():
                    raise
            else:
                if unchanged():
                    return result
        if attempt < 3:
            time.sleep(0.01 * (attempt + 1))
    raise SnapshotBusy(f"{symbol} 的行情持續更新中，請稍後重試")


def link_or_copy(source, target):
    if source.is_symlink():
        shutil.copy2(source, target)
        return
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def clear_stage(stage):
    """只回收本程式建立的暫存目錄，亦容許建立記號前被殺而留下的空目錄。"""
    if stage.is_symlink():
        raise OSError(f"派生行情暫存目錄不可使用符號連結 {stage}")
    for tmp in stage.parent.glob(".current.json.*.tmp"):
        if re.fullmatch(r"\.current\.json\.[a-f0-9]{32}\.tmp", tmp.name) and (tmp.is_symlink() or tmp.is_file()):
            tmp.unlink()
    if not stage.exists():
        return
    marker = stage / STAGE_MARKER
    if not marker.is_file():
        if any(stage.iterdir()):
            raise OSError(f"派生行情暫存位置有未識別的檔案 {stage}")
    else:
        # 記號最後才刪。在舊讀者尚佔用檔案或回收中途被殺時，下次仍能辨識及重試。
        for entry in stage.iterdir():
            if entry == marker:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        marker.unlink()
    stage.rmdir()


def finish_publication(snapshot, *, recovering=False):
    # current.json 指向完整 staged 期間，讀者不接觸正逐年同步的相容路徑。
    snapshot.verify(contents=recovering)
    for tf in snapshot.staged:
        directory = snapshot.root / tf / snapshot.symbol
        if snapshot.since_year is None and directory.is_symlink():
            raise OSError(f"不能清理符號連結目錄 {directory}")
        directory.mkdir(parents=True, exist_ok=True)
        staged = snapshot.directory(tf)
        obsolete = set(directory.glob(YEAR_FILES)) if snapshot.since_year is None else set()
        for source in staged.glob(YEAR_FILES):
            target = directory / source.name
            obsolete.discard(target)
            if snapshot.since_year is not None and int(source.stem) < snapshot.since_year:
                continue
            if target.is_file() and target.samefile(source):
                continue
            tmp = directory / f".{source.name}.publish-tmp"
            tmp.unlink(missing_ok=True)
            try:
                link_or_copy(source, tmp)
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        for path in obsolete:
            if path.is_file() or path.is_symlink():
                path.unlink(missing_ok=True)
    # 先發布已同步狀態，才可回收 staged。任一邊界中止均可由下一個寫者續做。
    Publication(snapshot.root, snapshot.symbol, snapshot.generation).save()
