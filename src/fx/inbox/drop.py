"""投遞資料夾自動導入：把放進投遞處的交接包搬進 `收件/`，再自動掃描並把新想法排進生成計劃。

每一輪（生成服務定時呼叫 `process_once`）：
1. 列出投遞處第一層的普通檔（跳過隱藏檔、Word 的 ~$ 鎖檔、子目錄、符號連結）。不認識的副檔名不動，只記一次。
2. 檔案要「寫完」才處理：大小和修改時間連續兩輪一樣，且修改時間離現在至少 settle_s 秒。
3. 取文字算內容指紋；重讀索引命中的收件副本，文字仍然相同才按重複件處理。
4. 否則複製到 `收件/視頻md/投遞-YYYY-MM-DD/`：先寫隱藏的暫存檔、落盤、核對 sha256 與原檔相同，再改成正式檔名；
   核對前後原檔都沒被改過，才刪投遞處原檔。任何一步不對就保留原檔（暫存檔清掉），下輪再試，最多 3 次。
5. 本輪有新檔進收件 ⟹ 重新掃描；新檔裡可生成、未導入、沒標「不做」的想法自動追加進收件生成計劃。

收件裡的檔一律不刪（導入時要按原檔核對指紋）；只刪投遞處的原檔。處理日誌逐行寫 JSON（`log_path`）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import struct
import sys
import threading
import time
import uuid
import zipfile
from collections import ChainMap
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from .._atomic import replacement_path
from . import scan

MAX_ATTEMPTS = 3
LOG_KEEP = 2000                       # 日誌超過這麼多行就只留最近的
ZIP_SUFFIX = ".zip"
ACCEPTED_SUFFIXES = (*scan.SUFFIXES, ZIP_SUFFIX)
ZIP_MAX_ENTRIES = 5000                # 單一壓縮包最多條目數
ZIP_MAX_ENTRY_BYTES = 64 * 1024 * 1024    # 單一成員解壓上限 64 MiB（防壓縮炸彈）
ZIP_MAX_TOTAL_BYTES = 1024 * 1024 * 1024  # 整包累計解壓上限 1 GiB（防壓縮炸彈）


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _stamp(st) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _unlink_delivered(src: Path, before, verified_copies) -> None:
    for path, version in verified_copies:
        try:
            unchanged = path.resolve(strict=True) == path and _stamp(path.lstat()) == version
        except (OSError, RuntimeError):
            unchanged = False
        if not unchanged:
            raise OSError(f"收件副本在刪除投遞原檔前已變動：{path.name}")
    if _stamp(src.lstat()) != _stamp(before):
        raise OSError("投遞處原檔已被更動")
    src.unlink()


def _zip_name_has_nul(info: zipfile.ZipInfo) -> bool:
    if "\x00" in info.orig_filename or "\x00" in info.filename:
        return True
    # zipfile 也可能用 Unicode Path 欄位覆寫 filename，並把該名稱的空字元截掉。
    offset = 0
    while offset + 4 <= len(info.extra):
        field, size = struct.unpack_from("<HH", info.extra, offset)
        start = offset + 4
        offset = start + size
        if field == 0x7075 and info.extra[start:start + 1] == b"\x01" and b"\x00" in info.extra[start + 5:offset]:
            # Unicode Path 第 1 版，版本及原名 CRC 佔 5 bytes。
            return True
    return False


class DropIntake:
    def __init__(self, inbox, drop_dir: Path, *, log_path: Path, subdir: str = "視頻md",
                 settle_s: float = 10.0, interval_s: float = 30.0, auto_plan: bool = True,
                 clock=time.time, start_thread: bool = True, copy=shutil.copyfile, should_run=None):
        self.inbox = inbox
        self.drop_dir = Path(drop_dir).expanduser()
        self._inbox_root = Path(inbox.directory).resolve()
        self.dest_root = self._inbox_root / subdir
        self.log_path = Path(log_path)
        self.settle_s = float(settle_s)
        self.auto_plan = bool(auto_plan)
        self.clock = clock
        self._copy = copy
        self._should_run = should_run or (lambda: True)   # 控制台靜止（準備重啟）時暫停搬移與排計劃
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._seen: dict[str, tuple] = {}            # 名稱 → 上一輪看到的檔案版本
        self._attempts: dict[str, int] = {}          # 當前檔案版本的失敗次數
        self._ignored: set[str] = set()               # 已記過「不認識」的檔名
        self._pending_path = self.log_path.with_suffix(".pending.json")
        try:
            pending = json.loads(self._pending_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pending = {"id": None, "files": []}
        if (not isinstance(pending, dict) or not isinstance(pending.get("files"), list)
                or not all(isinstance(rel, str) for rel in pending["files"])
                or pending["files"] and not isinstance(pending.get("id"), str)):
            raise ValueError("投遞待處理清單格式無效")
        self._delivery_id = pending["id"]
        self._pending_rels = set(pending["files"])
        self.last_run: str | None = None
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread = None
        try:
            self.drop_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.last_error = f"建立投遞資料夾失敗：{exc}"
        if start_thread:
            self._thread = threading.Thread(target=self._loop, args=(interval_s,), daemon=True, name="inbox-drop")
            self._thread.start()

    # ── 執行緒 ───────────────────────────────────────────
    def _loop(self, interval_s):
        while not self._stop.wait(interval_s):
            try:
                self.process_once()
            except Exception as exc:                          # noqa: BLE001 - 背景循環不能死
                self.last_error = f"{type(exc).__name__}: {exc}"
                sys.stderr.write(f"投遞資料夾處理出錯：{self.last_error}\n")

    def shutdown(self, *, timeout: float | None = None) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        return self._thread is None or not self._thread.is_alive()

    # ── 日誌 ────────────────────────────────────────────
    def _log(self, action: str, **fields):
        row = {"at": _now_iso(), "action": action, **fields}
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_lock, open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as exc:
            self.last_error = f"寫處理日誌失敗：{exc}"
        return row

    def recent(self, n: int = 30) -> list[dict]:
        with self._log_lock:
            try:
                lines = self.log_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return []
            if len(lines) > LOG_KEEP:
                try:
                    with replacement_path(self.log_path) as tmp:
                        tmp.write_text("\n".join(lines[-LOG_KEEP:]) + "\n", encoding="utf-8")
                except OSError:
                    pass
        out = []
        for line in reversed(lines[-max(n * 3, n):]):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
            if len(out) >= n:
                break
        return out

    def status(self) -> dict:
        return {"drop_dir": str(self.drop_dir), "dest_dir": str(self.dest_root), "auto_plan": self.auto_plan,
                "last_run": self.last_run, "last_error": self.last_error, "recent": self.recent()}

    # ── 一輪 ────────────────────────────────────────────
    def process_once(self) -> dict:
        if not self._should_run():
            return {"moved": [], "duplicates": [], "paused": True}
        with self._lock:
            return self._process()

    def _indexed_copies(self) -> dict[str, list[Path]]:
        index = getattr(self.inbox, "_index", None) or {}
        copies: dict[str, list[Path]] = {}
        for row in index.get("files") or ():
            sha = row.get("sha")
            ref = row.get("rel") or row.get("abs")
            if sha and ref:
                copies.setdefault(sha, []).append(self._inbox_root.parent / ref)
        return copies

    def _verified_copy(self, path: Path, expected: str, *, normalized: bool = False,
                       created_as: os.stat_result | None = None) -> tuple[Path, tuple] | None:
        """重讀收件副本，回傳通過核對的路徑與檔案版本，供刪檔前最後確認。"""
        try:
            if (not path.is_relative_to(self._inbox_root) or path.resolve(strict=True) != path
                    or path.parent == self.drop_dir.resolve()):
                return None
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or (created_as is not None and not os.path.samestat(created_as, before)):
                return None
            sha = scan.parse_file(path)["sha"] if normalized else sha256_file(path)
            version = _stamp(before)
            if sha == expected and _stamp(path.lstat()) == version:
                return path, version
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    def _verified_text_copy(self, copies: Mapping[str, list[Path]], sha: str | None) -> tuple[Path, tuple] | None:
        if sha:
            for path in copies.get(sha, ()):
                verified = self._verified_copy(path, sha, normalized=True)
                if verified:
                    return verified
        return None

    def _rollback_copies(self, created):
        for path, created_as, raw_sha in created:
            try:
                if self._verified_copy(path, raw_sha, created_as=created_as):
                    path.unlink()
            except OSError as exc:
                self._log("error", file=path.name, reason=f"回滾未完成，保留收件副本：{exc}")

    def _delivery_dir(self) -> Path:
        dest = self.dest_root / ("投遞-" + datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d"))
        if not dest.is_relative_to(self._inbox_root) or dest.resolve() != dest or dest == self.drop_dir.resolve():
            raise OSError("歸檔目錄必須是收件庫內獨立於投遞處的普通目錄")
        dest.mkdir(parents=True, exist_ok=True)
        return dest

    def _remember_copy(self, rel):
        self._remember_copies([rel])

    def _remember_copies(self, rels):
        rels_set = {r for r in rels if r}
        if not rels_set:
            return
        files = self._pending_rels | rels_set
        delivery_id = self._delivery_id or uuid.uuid4().hex
        self._pending_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._pending_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"id": delivery_id, "files": sorted(files)}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, self._pending_path)
        self._pending_rels, self._delivery_id = files, delivery_id

    def _finish_delivery(self):
        self._pending_path.unlink(missing_ok=True)
        self._pending_rels.clear()
        self._delivery_id = None

    def _process(self) -> dict:
        moved, dups = [], []
        out = {"moved": moved, "duplicates": dups}
        if self._pending_rels:
            # 保持上次投遞的識別與檔案集合，先拿到計畫回執再接下一批。
            out.update(self._scan_and_plan())
            if self._pending_rels:
                return out
        try:
            self.drop_dir.mkdir(parents=True, exist_ok=True)
            entries = sorted(os.scandir(self.drop_dir), key=lambda e: e.name)
        except OSError as exc:
            self.last_error = f"讀不到投遞資料夾：{exc}"
            return {"moved": moved, "duplicates": dups}
        now = self.clock()
        present = set()
        known = None
        for e in entries:
            name = e.name
            if name.startswith((".", "~$")) or e.is_symlink() or not e.is_file(follow_symlinks=False):
                continue
            present.add(name)
            lower = name.lower()
            if not lower.endswith(ACCEPTED_SUFFIXES):
                if name not in self._ignored:
                    self._ignored.add(name)
                    self._log("ignored", file=name, reason="不是 Word、Markdown、純文字或 .zip 壓縮包，留在投遞處不動")
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            sig = _stamp(st)
            prev, self._seen[name] = self._seen.get(name), sig
            if prev != sig:
                self._ignored.discard(name)
                self._attempts.pop(name, None)
                continue
            if (now - st.st_mtime_ns / 1e9 < self.settle_s or name in self._ignored
                    or self._attempts.get(name, 0) >= MAX_ATTEMPTS):
                continue
            if known is None:
                known = self._indexed_copies()
            if lower.endswith(ZIP_SUFFIX):
                zres = self._handle_zip(Path(e.path), st, known)
                if zres is None:
                    n = self._attempts[name] = self._attempts.get(name, 0) + 1
                    if n >= MAX_ATTEMPTS:
                        self._log("gave_up", file=name, reason=f"連續 {n} 次沒能安全解包搬入，原壓縮包留在投遞處")
                elif zres.get("action") == "ignored":
                    self._ignored.add(name)
                else:
                    moved.extend(zres["moved"])
                    dups.extend(zres["duplicates"])
                continue
            res = self._handle(Path(e.path), st, known)
            if res is None:
                n = self._attempts[name] = self._attempts.get(name, 0) + 1
                if n >= MAX_ATTEMPTS:
                    self._log("gave_up", file=name, reason=f"連續 {n} 次沒能安全搬入，原檔留在投遞處")
            elif res["action"] == "duplicate":
                dups.append(res)
            else:
                moved.append(res)
        for name in set(self._seen) - present:
            self._seen.pop(name, None)
            self._attempts.pop(name, None)
        self._ignored &= present
        if self._pending_rels:
            out.update(self._scan_and_plan())
        self.last_run = _now_iso()
        return out

    def _handle(self, src: Path, st, known: dict[str, list[Path]]) -> dict | None:
        name = src.name
        rec = scan.parse_file(src)
        text_sha = rec.get("sha")
        duplicate = self._verified_text_copy(known, text_sha)
        if duplicate:
            try:
                _unlink_delivered(src, st, [duplicate])
            except OSError as exc:
                self._log("error", file=name, reason=f"重複檔刪除失敗：{exc}")
                return None
            return self._log("duplicate", file=name, sha=text_sha, deleted=str(src),
                             reason="內容與收件裡已有的檔相同，刪除投遞處原檔")
        part = None
        try:
            raw_sha = sha256_file(src)
            dest_dir = self._delivery_dir()
            target = dest_dir / name
            stem, suffix, k = target.stem, target.suffix, 2
            while target.exists() or target.is_symlink():
                if self._verified_copy(target, raw_sha):
                    break                                    # 上一輪複製好了但沒刪成原檔
                target = dest_dir / f"{stem} ({k}){suffix}"
                k += 1
            if not target.exists():
                part = dest_dir / f".{target.name}.part"
                self._copy(src, part)
                with open(part, "rb") as f:
                    os.fsync(f.fileno())
                copy_sha = sha256_file(part)
                if copy_sha != raw_sha:
                    self._log("verify_failed", file=name, reason="複製後校驗不一致，保留投遞處原檔",
                              expected=raw_sha, got=copy_sha)
                    return None
                os.replace(part, target)
                part = None
            if sha256_file(src) != raw_sha or _stamp(src.lstat()) != _stamp(st):
                self._log("changed", file=name, reason="複製期間原檔被改動，保留原檔下輪再搬")
                return None
            verified = self._verified_copy(target, raw_sha)
            if not verified:
                raise OSError(f"歸檔覆核失敗：{target.name}")
            rel = str(target.relative_to(self._inbox_root.parent))
            self._remember_copy(rel)                    # 記下待掃描的目的檔後才可移除原檔
            _unlink_delivered(src, st, [verified])
        except OSError as exc:
            self._log("error", file=name, reason=f"搬移失敗，保留投遞處原檔：{exc}")
            return None
        finally:
            if part is not None:
                try:
                    part.unlink()
                except OSError:
                    pass
        if text_sha:
            known.setdefault(text_sha, []).append(target)
        return self._log("moved", file=name, to=str(target), rel=rel, raw_sha256=raw_sha, sha=text_sha,
                         deleted=str(src), reason="已複製並校驗一致，刪除投遞處原檔")

    def _handle_zip(self, src: Path, st, known: dict[str, list[Path]]) -> dict | None:
        """安全解包 .zip：支援任意子目錄層級的 .docx/.md/.markdown/.txt，全數校驗無遺漏後才刪除原 zip。"""
        name = src.name
        try:
            zip_raw_sha = sha256_file(src)
            zf_ctx = zipfile.ZipFile(src, "r")
        except zipfile.BadZipFile as exc:
            self._log("error", file=name, reason=f"無效或損壞的 zip 壓縮包，保留原檔：{exc}")
            return None
        except OSError as exc:
            self._log("error", file=name, reason=f"讀取 zip 壓縮包失敗，保留原檔：{exc}")
            return None

        work_dir: Path | None = None
        created_targets: list[tuple[Path, os.stat_result, str]] = []
        committed = False
        try:
            with zf_ctx as zf:
                infos = zf.infolist()
                if len(infos) > ZIP_MAX_ENTRIES:
                    self._log("error", file=name,
                              reason=f"壓縮包條目數（{len(infos)}）超過安全上限 {ZIP_MAX_ENTRIES}，保留原檔")
                    return None
                members: list[tuple[zipfile.ZipInfo, str]] = []
                declared_total = 0
                for info in infos:
                    if _zip_name_has_nul(info):
                        self._log("error", file=name, reason="壓縮包內含非法空字元檔名，保留原檔")
                        return None
                    member_name = info.filename
                    # 拒絕 UNIX symlink 條目（S_IFLNK = 0o120000）
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        self._log("error", file=name, reason=f"壓縮包內含符號連結 {member_name!r}，保留原檔")
                        return None
                    parts = [p for p in member_name.replace("\\", "/").split("/") if p and p != "."]
                    if ".." in parts or not member_name:
                        self._log("error", file=name, reason=f"壓縮包內含不安全路徑 {member_name!r}，保留原檔")
                        return None
                    if info.is_dir():
                        continue
                    if not parts:
                        self._log("error", file=name, reason=f"壓縮包內含空檔名 {member_name!r}，保留原檔")
                        return None
                    # 跳過 macOS __MACOSX、隱藏檔（.DS_Store / ._foo）與 Word 鎖檔（~$foo）
                    if "__MACOSX" in parts or any(p.startswith((".", "~$")) for p in parts):
                        continue
                    leaf = parts[-1]
                    if not leaf.lower().endswith(scan.SUFFIXES):
                        return self._log(
                            "ignored", file=name,
                            reason=f"壓縮包內含不支援的檔案（{leaf}），為防遺漏保留原壓縮包不動",
                        )
                    if info.flag_bits & 0x1:
                        self._log("error", file=name, reason=f"壓縮包內含加密檔案（{leaf}），保留原檔")
                        return None
                    if info.file_size > ZIP_MAX_ENTRY_BYTES:
                        self._log("error", file=name,
                                  reason=f"壓縮包成員 {leaf} 超過單檔安全上限，保留原檔")
                        return None
                    declared_total += max(int(info.file_size), 0)
                    if declared_total > ZIP_MAX_TOTAL_BYTES:
                        self._log("error", file=name, reason="壓縮包總解壓大小超過安全上限，保留原檔")
                        return None
                    members.append((info, leaf))

                if not members:
                    return self._log("ignored", file=name,
                                     reason="壓縮包內沒有可導入的 Word、Markdown 或純文字檔，保留原檔不動")

                dest_dir = self._delivery_dir()
                work_dir = dest_dir / f".zip-{uuid.uuid4().hex}.tmp"
                work_dir.mkdir(parents=True, exist_ok=False)

                new_copies: dict[str, list[Path]] = {}
                batch_copies = ChainMap(new_copies, known)
                duplicate_shas: set[str] = set()
                total_actual = 0
                moved_items: list[dict] = []
                dup_items: list[dict] = []
                verified_targets: list[tuple[Path, str, str]] = []  # (target, rel, raw_sha)

                for idx, (info, leaf) in enumerate(members):
                    staged = work_dir / f"{idx:05d}-{leaf}"
                    h = hashlib.sha256()
                    entry_bytes = 0
                    with zf.open(info, "r") as zsrc, open(staged, "wb") as dst_f:
                        while True:
                            chunk = zsrc.read(1 << 20)
                            if not chunk:
                                break
                            entry_bytes += len(chunk)
                            total_actual += len(chunk)
                            if entry_bytes > ZIP_MAX_ENTRY_BYTES or total_actual > ZIP_MAX_TOTAL_BYTES:
                                raise ValueError(f"解壓實際大小超過安全上限（{leaf}）")
                            h.update(chunk)
                            dst_f.write(chunk)
                        dst_f.flush()
                        os.fsync(dst_f.fileno())
                    member_raw_sha = h.hexdigest()

                    rec = scan.parse_file(staged)
                    text_sha = rec.get("sha")
                    if text_sha and (text_sha in duplicate_shas or self._verified_text_copy(batch_copies, text_sha)):
                        duplicate_shas.add(text_sha)
                        staged.unlink(missing_ok=True)
                        dup_items.append({"action": "duplicate", "file": f"{name}:{info.filename}", "sha": text_sha})
                        continue

                    target = dest_dir / leaf
                    stem, suffix, k = target.stem, target.suffix, 2
                    reused_existing = False
                    while target.exists() or target.is_symlink():
                        if self._verified_copy(target, member_raw_sha):
                            reused_existing = True
                            break
                        target = dest_dir / f"{stem} ({k}){suffix}"
                        k += 1
                    if not reused_existing:
                        part = dest_dir / f".{target.name}.{uuid.uuid4().hex[:8]}.part"
                        try:
                            self._copy(staged, part)
                            with open(part, "rb") as pf:
                                os.fsync(pf.fileno())
                            copy_sha = sha256_file(part)
                            if copy_sha != member_raw_sha:
                                self._log("verify_failed", file=f"{name}:{info.filename}",
                                          reason="壓縮包成員落盤校驗不一致，整包回滾並保留原壓縮包",
                                          expected=member_raw_sha, got=copy_sha)
                                return None
                            created_as = part.lstat()
                            os.replace(part, target)
                            created_targets.append((target, created_as, member_raw_sha))
                            part = None
                        finally:
                            if part is not None:
                                part.unlink(missing_ok=True)
                    staged.unlink(missing_ok=True)
                    rel = str(target.relative_to(self._inbox_root.parent))
                    verified_targets.append((target, rel, member_raw_sha))
                    if text_sha:
                        new_copies[text_sha] = [target, *batch_copies.get(text_sha, ())]
                    moved_items.append({"action": "moved", "file": leaf, "from_zip": name,
                                        "member": info.filename, "to": str(target), "rel": rel,
                                        "raw_sha256": member_raw_sha, "sha": text_sha})

            # 解包期間使用者可能改動收件庫。刪 ZIP 之前重讀新檔及每一種重複文字的現存副本。
            if len(moved_items) + len(dup_items) != len(members):
                raise RuntimeError("解包計數與壓縮包成員數不一致")
            if sha256_file(src) != zip_raw_sha:
                raise RuntimeError("解包期間原壓縮包內容被改動")
            verified_copies = []
            for target, _, expected_sha in verified_targets:
                verified = self._verified_copy(target, expected_sha)
                if not verified:
                    raise RuntimeError(f"歸檔覆核失敗：{target.name}")
                verified_copies.append(verified)
            for sha in duplicate_shas:
                verified = self._verified_text_copy(batch_copies, sha)
                if not verified:
                    raise RuntimeError("解包期間重複原稿的收件副本已變動")
                verified_copies.append(verified)
            if _stamp(src.lstat()) != _stamp(st):
                self._log("changed", file=name, reason="解包期間原壓縮包被改動，回滾本輪新檔並保留原壓縮包下輪再試")
                return None
            self._remember_copies([rel for _, rel, _ in verified_targets])
            committed = True
        except (zipfile.BadZipFile, RuntimeError, ValueError, OSError) as exc:
            self._log("error", file=name, reason=f"解包歸檔失敗，回滾本輪新檔並保留投遞處原壓縮包：{exc}")
            return None
        finally:
            if not committed:
                self._rollback_copies(created_targets)
            if work_dir is not None:
                shutil.rmtree(work_dir, ignore_errors=True)

        # 待掃描記錄已落盤。刪來源或寫日誌失敗時也要留下與記錄相符的收件副本。
        known.update(new_copies)
        try:
            _unlink_delivered(src, st, verified_copies)
        except OSError as exc:
            self._log("error", file=name, reason=f"投遞處壓縮包暫留，下輪重新核對：{exc}")
            return None
        summary = self._log(
            "unpacked", file=name, raw_sha256=zip_raw_sha, members=len(members),
            moved_count=len(moved_items), duplicate_count=len(dup_items),
            dest_dir=str(dest_dir.relative_to(self._inbox_root.parent)), deleted=str(src),
            reason=f"已解包核對 {len(members)} 份無遺漏（新歸檔 {len(moved_items)} 份、重複跳過 {len(dup_items)} 份），刪除投遞處原壓縮包",
        )
        return {"action": "unpacked", "moved": moved_items, "duplicates": dup_items, "summary": summary}

    def _scan_and_plan(self) -> dict:
        from .plan import PlanError
        try:
            listing = self.inbox.rescan()
        except PlanError as exc:
            self._log("scan_deferred", reason=f"掃描暫時不能進行（{exc.message}），下輪再試")
            return {"scanned": False}
        rels = self._pending_rels
        paths = {i.get("key"): i.get("path") for i in (getattr(self.inbox, "_index", None) or {}).get("ideas", [])}
        rows = [r for r in listing.get("ideas", []) if paths.get(r.get("key")) in rels]
        keys = [r["key"] for r in rows if r.get("generation_eligible") and not r.get("review_reason") and not r.get("code")
                and not r.get("repaired") and r.get("mark") != "skip"]
        skipped = [{"key": r["key"], "why": ("已導入" if r.get("code") else "標記不做" if r.get("mark") == "skip"
                                             else "整理稿等候手動生成" if r.get("repaired")
                                             else r.get("review_reason") or (r.get("dependency") or {}).get("label") or "暫不可生成")}
                   for r in rows if r["key"] not in keys]
        kinds = {f.get("rel"): f.get("kind") for f in (getattr(self.inbox, "_index", None) or {}).get("files", [])}
        not_packets = sorted(r for r in rels if kinds.get(r) not in (None, "packet"))
        self._log("scanned", files=sorted(rels), ideas=len(rows), eligible=keys, skipped=skipped,
                  not_packets=not_packets,
                  reason="新檔已進收件，重新掃描" + (f"；{len(not_packets)} 份不是交接包格式，沒有產生想法" if not_packets else ""))
        if not keys or not self.auto_plan:
            self._finish_delivery()
            return {"scanned": True, "planned": None}
        try:
            res = self.inbox.plan.enqueue(keys, delivery_id=self._delivery_id)
        except Exception as exc:                              # noqa: BLE001 - 記下來，不讓背景循環停
            self._log("plan_failed", keys=keys, reason=f"排進生成計劃失敗：{exc}")
            return {"scanned": True, "planned": None}
        self._finish_delivery()
        self._log("planned", keys=res["added"], blocked=res["blocked"], plan=res["plan"], created=res["created"],
                  reason=("新建生成計劃" if res["created"] else "追加進進行中的生成計劃"))
        return {"scanned": True, "planned": res}
