"""Shared content-addressed M1 cache for pinned Windows workstation transfers."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pandas as pd

from .._atomic import replacement_path
from ..backtest.segments import overlaps_holdout, segment_range
from ..data import config, store
from ..data.cache_files import clip_m1, timestamps_within

_CHECK_CHUNK = 20


@dataclass(frozen=True)
class MarketObject:
    symbol: str
    year: int
    path: Path
    size: int
    sha256: str
    source_sha256: str

    def manifest_item(self) -> dict:
        return {"symbol": self.symbol, "year": self.year, "sha256": self.sha256,
                "source_sha256": self.source_sha256}


class PayloadTransferAccounting:
    """Small per-dispatch payload ledger; unresolved bytes never become an implied zero."""

    def __init__(self, objects):
        self.data_objects_total = len(objects)
        self.data_bytes_required = sum(int(item.size) for item in objects)
        self.data_cache_hit_objects = 0
        self.data_cache_hit_bytes = 0
        self.data_objects_uploaded = 0
        self.data_bytes_uploaded = 0
        self.data_cache_missing_objects = 0
        self.data_cache_missing_bytes = 0
        self.artifact_bytes_uploaded = 0
        self._upload_unresolved = self.data_bytes_required
        self.result_bytes_downloaded = None
        self.result_download_state = "not_started"

    def record_data(self, item: MarketObject, cache_hit: bool):
        size = int(item.size)
        self._upload_unresolved = max(0, self._upload_unresolved - size)
        if cache_hit is None:
            self.data_cache_missing_objects += 1
            self.data_cache_missing_bytes += size
            return
        if cache_hit:
            self.data_cache_hit_objects += 1
            self.data_cache_hit_bytes += size
        else:
            self.data_objects_uploaded += 1
            self.data_bytes_uploaded += size

    def plan_artifact_uploads(self, paths):
        sizes = [Path(path).stat().st_size for path in paths]
        self._upload_unresolved += sum(sizes)
        return sizes

    def record_artifact_upload(self, size: int):
        size = int(size)
        self.artifact_bytes_uploaded += size
        self._upload_unresolved = max(0, self._upload_unresolved - size)

    def start_result_download(self):
        self.result_download_state = "unknown"

    def record_result_download(self, size: int):
        self.result_bytes_downloaded = int(size)
        self.result_download_state = "complete"

    def snapshot(self) -> dict:
        return {"data_objects_total": self.data_objects_total,
                "data_bytes_required": self.data_bytes_required,
                "data_cache_hit_objects": self.data_cache_hit_objects,
                "data_cache_hit_bytes": self.data_cache_hit_bytes,
                "data_objects_uploaded": self.data_objects_uploaded,
                "data_bytes_uploaded": self.data_bytes_uploaded,
                "data_cache_missing_objects": self.data_cache_missing_objects,
                "data_cache_missing_bytes": self.data_cache_missing_bytes,
                "artifact_bytes_uploaded": self.artifact_bytes_uploaded,
                "result_bytes_downloaded": self.result_bytes_downloaded,
                "result_download_state": self.result_download_state,
                "transfer_bytes_completed": self.data_bytes_uploaded + self.artifact_bytes_uploaded
                                           + (self.result_bytes_downloaded or 0),
                "transfer_bytes_unknown": self._upload_unresolved}


def _stop_if_requested(stop):
    if stop.is_set():
        raise RuntimeError("工作站資料同步已停止")


def permitted_window(segments, phase, warmup_days, *, warm=None):
    if type(warmup_days) is not int or warmup_days < 0:
        raise ValueError("工作站歷史資料暖機天數不合法")
    start, end = segment_range(segments, phase)
    if end is None or not start < end:
        raise ValueError(f"工作站歷史資料分段 {phase} 的區間不完整")
    first = start - pd.Timedelta(days=warmup_days)
    if warm is not None:
        first = min(first, warm)
    if overlaps_holdout(segments, first, end):
        raise ValueError(f"工作站歷史資料分段 {phase} 或暖機觸及保留段")
    return first, end


def _merge_windows(windows):
    merged = []
    for first, limit in sorted(windows):
        if merged and first <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(limit, merged[-1][1])
        else:
            merged.append((first, limit))
    return tuple(merged)


def _check_symbol(symbol):
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,31}", symbol):
        raise ValueError("歷史資料品種代號不合法")


@dataclass(frozen=True)
class MarketWindows:
    """Contiguous permitted periods. Gaps and the configured holdout stay fenced."""
    periods: tuple
    holdout: tuple

    @classmethod
    def from_segments(cls, segments, warmup_days):
        windows = [permitted_window(segments, phase, warmup_days) for phase in ("tune", "validate")]
        return cls(_merge_windows(windows), segment_range(segments, "holdout"))

    def for_symbol(self, data_dir, symbol, *, required=None, stop=None):
        # Assigned lookbacks outside the usual windows must be discoverable by the
        # independent sync process. Pin just the earliest authorized start for
        # this source, symbol and split. Ordinary jobs never write a request.
        _check_symbol(symbol)
        scope = json.dumps([str(Path(data_dir).resolve()), symbol, self.periods, self.holdout], default=str)
        root = config.ROOT / ".cache" / "workstation-market" / "warmups"
        key = hashlib.sha256(scope.encode()).hexdigest()
        windows = []
        for i, (first, limit) in enumerate(self.periods):
            path = root / f"{key}-{i}.json"

            def current_start():
                try:
                    saved = pd.Timestamp(json.loads(path.read_text(encoding="utf-8")))
                except FileNotFoundError:
                    return first
                if (saved.tzinfo is None or saved > first
                        or overlaps_holdout({"holdout": self.holdout}, saved, limit)):
                    raise ValueError("工作站暖機需求與允許區間不符")
                return saved

            lower = current_start()
            if required is not None:
                warm, end = required
                if first < end <= limit and warm < lower:
                    if overlaps_holdout({"holdout": self.holdout}, warm, limit):
                        raise ValueError("工作站歷史資料暖機觸及保留段")
                    with _exclusive(path.with_suffix(".lock"), stop):
                        lower = current_start()
                        if warm < lower:
                            with replacement_path(path) as tmp:
                                tmp.write_text(json.dumps(warm.isoformat()), encoding="utf-8")
                            lower = warm
            windows.append((lower, limit))
        return _merge_windows(windows)

    def assigned(self, data_dir, symbol, warm, end, stop):
        if not warm < end or overlaps_holdout({"holdout": self.holdout}, warm, end):
            raise ValueError("工作站歷史資料區間無效或觸及保留段")
        windows = self.for_symbol(data_dir, symbol, required=(warm, end), stop=stop)
        for first, limit in windows:
            if first <= warm < end <= limit:
                return market_objects(data_dir, symbol, warm, end, (first, limit), stop)
        raise ValueError("工作站歷史資料區間超出允許範圍")


def source_files(data_dir, symbol, warm, end):
    _check_symbol(symbol)
    last = end - pd.Timedelta(minutes=1)
    result = []
    for year in range(warm.year, last.year + 1):
        parts = tuple(store.m1_files(data_dir, symbol, [year]))
        if parts:
            result.append((year, parts[0] if len(parts) == 1 else parts))
    return result


def _identity(path) -> tuple:
    if isinstance(path, tuple):
        identities = tuple(_identity(p) for p in path)
        return ("merged", identities, sum(i[2] for i in identities))
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=256)
def _digest(path, identity: tuple) -> str:
    if isinstance(path, tuple):
        return hashlib.sha256("".join(_digest(p, i) for p, i in zip(path, identity[1])).encode()).hexdigest()
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    if _identity(path) != identity:
        raise RuntimeError("建立工作站行情清單時，本機行情檔案已變更")
    return checksum.hexdigest()


def _clip(source, target, start, end, stop):
    if isinstance(source, tuple):
        _stop_if_requested(stop)
        frame = store.merge_parts(source, filters=[("time", ">=", start),
                                                   ("time", "<=", end - pd.Timedelta(minutes=1))])
        frame.to_parquet(target, index=False, compression="zstd")
        return
    clip_m1(source, target, start, end, check=lambda: _stop_if_requested(stop))


@contextmanager
def _exclusive(lock_path, stop):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as stream:
        while True:
            _stop_if_requested(stop)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                stop.wait(0.2)
        yield


def _cached_slice(source, identity, source_sha, lower, upper, stop):
    key = hashlib.sha256(f"m1-v1/{source_sha}/{lower.isoformat()}/{upper.isoformat()}".encode()).hexdigest()
    directory = config.ROOT / ".cache" / "workstation-market" / "slices"
    path = directory / f"{key}.parquet"
    sidecar = path.with_suffix(".sha256")
    with _exclusive(path.with_suffix(".lock"), stop):
        if path.is_file() and sidecar.is_file():
            chosen = _identity(path)
            digest = _digest(path, chosen)
            if sidecar.read_text(encoding="ascii", errors="replace").strip() == digest:
                return path, chosen[2], digest
        fd, name = tempfile.mkstemp(dir=directory, suffix=".tmp")
        os.close(fd)
        staged = Path(name)
        staged_sidecar = staged.with_suffix(".sha256")
        try:
            _clip(source, staged, lower, upper, stop)
            if _identity(source) != identity:
                raise RuntimeError("切分工作站行情時，本機行情檔案已變更")
            chosen = _identity(staged)
            digest = _digest(staged, chosen)
            staged_sidecar.write_text(digest, encoding="ascii")
            staged.replace(path)
            staged_sidecar.replace(sidecar)
            return path, chosen[2], digest
        finally:
            staged.unlink(missing_ok=True)
            staged_sidecar.unlink(missing_ok=True)


@lru_cache(maxsize=256)
def _within_year(source, identity, first, limit):
    return timestamps_within(source, first, limit)


def market_objects(data_dir, symbol, warm, end, permitted, stop) -> list[MarketObject]:
    """Choose the same yearly objects for prewarm and narrower assigned jobs."""
    first, limit = permitted
    if warm < first or end > limit:
        raise ValueError("工作站歷史資料區間超出允許範圍")
    objects = []
    for year, source in source_files(data_dir, symbol, warm, end):
        _stop_if_requested(stop)
        identity = _identity(source)
        source_sha = _digest(source, identity)
        year_start = pd.Timestamp(year=year, month=1, day=1, tz="UTC")
        next_year = year_start + pd.offsets.YearBegin()
        lower, upper = max(first, year_start), min(limit, next_year)
        path, size, digest = source, identity[2], source_sha
        if (isinstance(source, tuple) or lower > year_start or upper < next_year
                or not _within_year(source, identity, year_start, next_year)):
            path, size, digest = _cached_slice(source, identity, source_sha, lower, upper, stop)
        if _identity(source) != identity:
            raise RuntimeError("建立工作站行情清單時，本機行情檔案已變更")
        objects.append(MarketObject(symbol, year, path, size, digest, source_sha))
    return objects


def _transfer_lock(host, stop):
    """Serialize cache publication with jobs started in other CLI processes."""
    root = config.ROOT / ".cache" / "workstation-market" / "locks"
    identity = f"{host.destination}/{host.port}/{host.remote_home}/{host.remote_root}"
    key = hashlib.sha256(identity.casefold().encode()).hexdigest()
    return _exclusive(root / f"{key}.lock", stop)


def _client_command(host, action, remote, *args, stop=None, timeout=30):
    from . import optimize_remote as transport

    job = remote.removeprefix("jobs/")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", job) or remote != f"jobs/{job}":
        raise ValueError("工作站任務目錄格式不合法")
    if any(not re.fullmatch(r"[A-Za-z0-9-]{1,64}", part) for part in (action, *args)):
        raise ValueError("工作站快取指令參數格式不合法")
    command = " ".join(f"'{arg}'" for arg in (action, job, *args))
    script = (f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; "
              "if (!(Test-Path -LiteralPath (Join-Path $root 'FxWorker.exe'))) { "
              "Write-Output 'legacy-worker'; exit 0 }; "
              "[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false); "
              "$py=Join-Path $root 'runtime\\python.exe'; "
              f"& $py -m fx.workstation --root $root {command}; exit $LASTEXITCODE")
    result = transport._ps(host, script, check=False, timeout=timeout, cancel_event=stop, mux=True)
    if result.returncode == 0 and result.stdout.strip() == "legacy-worker":
        return False
    payload = transport._parsed_payload(result.stdout)
    if result.returncode or not payload or payload.get("ok") is not True:
        detail = transport._diagnostic_text((payload or {}).get("error", "未收到工作站確認"), 250)
        raise RuntimeError(f"工作站 {host.id} 無法處理資料快取（{job}）：{detail}")
    return True


def begin_use(host, remote, kind, stop):
    return _client_command(host, "begin-use", remote, kind, stop=stop)


def end_use(host, remote):
    _client_command(host, "end-use", remote)


def prepare_workspace(host, remote, stop, *, client):
    from . import optimize_remote as transport

    script = (f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; "
              f"$p=Join-Path $root '{remote.replace('/', chr(92))}'; "
              "New-Item -ItemType Directory -Force -Path $p | Out-Null; ")
    if not client:
        script += ("$c=Join-Path $root 'cache'; if (!(Test-Path -LiteralPath $c -PathType Container)) { "
                   "New-Item -ItemType Directory -Force -Path $c | Out-Null }")
    transport._ps(host, script, timeout=30, cancel_event=stop, mux=True)


def _existing(host, objects, stop) -> set[str]:
    from . import optimize_remote as transport

    names = ",".join(f"'{item.sha256}'" for item in objects)
    script = (f"$ErrorActionPreference='Stop'; $root={host.powershell_worker_root}; "
              f"foreach ($digest in @({names})) {{ "
              "$p=Join-Path $root ('cache\\'+$digest+'.parquet'); "
              "if ((Test-Path -LiteralPath $p -PathType Leaf) -and "
              "((Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash -ieq $digest)) { "
              "Write-Output $digest } }")
    response = transport._ps(host, script, timeout=120, cancel_event=stop, mux=True)
    return {line.strip() for line in response.stdout.splitlines() if re.fullmatch("[a-f0-9]{64}", line.strip())}


def _prewarm_upload(host, remote, item, stop):
    """Keep incomplete transfers outside the cache and disposable job directory.

    Only a prefix of this exact object may be resumed. A new job can recover
    after a service restart without ever exposing a partial Parquet to readers.
    The caller holds the per-station publication lock.
    """
    from . import optimize_remote as transport

    digest = item.sha256
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or not re.fullmatch(r"jobs/prewarm-[0-9a-f]{16}", remote):
        raise ValueError("歷史同步檔案或目錄格式不合法")
    name = f".prewarm-{digest}.part"
    partial = host.worker_path(name)
    # OpenSSH sftp resolves C:/... relative to the session's current directory.
    # An explicitly configured Windows drive must be rooted as /C:/... here.
    if re.match(r"^[A-Za-z]:/", partial):
        partial = "/" + partial
    directory = remote.replace("/", "\\")
    # Keep the active job lease fresh even on slow links. The staging file
    # survives cleanup of this particular job, and is moved only after SHA verification.
    check = (f"$ErrorActionPreference='Stop'; $r={host.powershell_worker_root}; "
             f"$job=Join-Path $r '{directory}'; $p=Join-Path $r '{name}'; "
             "[IO.File]::WriteAllText((Join-Path $job 'transfer.active'),''); "
             "if (!(Test-Path -LiteralPath $p)) { Write-Output 'empty'; exit 0 }; "
             "$f=Get-Item -Force -LiteralPath $p; "
             "if ($f.PSIsContainer -or ($f.Attributes -band [IO.FileAttributes]::ReparsePoint)) { exit 5 }; "
             "if (!$f.Length) { Write-Output 'empty'; exit 0 }; "
             "$sum=(Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLowerInvariant(); "
             f"if ($sum -eq '{digest}' -and $f.Length -eq {int(item.size)}) {{ "
             f"[IO.File]::Move($p,(Join-Path $job '{digest}.parquet')); Write-Output 'ready' "
             "} else { Write-Output ($f.Length.ToString()+' '+$sum) }")
    previous = initial_offset = None
    for attempt in range(13):
        _stop_if_requested(stop)
        reply = transport._ps(host, check, timeout=60, cancel_event=stop, mux=True).stdout.strip()
        if reply == "ready":
            return 0 if initial_offset is None else item.size - initial_offset
        offset = 0
        if reply != "empty":
            match = re.fullmatch(r"(\d+) ([0-9a-f]{64})", reply)
            if not match:
                raise RuntimeError("未收到工作站的續傳檔案核對結果")
            length = int(match[1])
            if 0 < length < item.size:
                with item.path.open("rb") as source:
                    if hashlib.sha256(source.read(length)).hexdigest() == match[2]:
                        offset = length
        if attempt == 12 or (previous is not None and offset <= previous):
            raise RuntimeError("行情檔傳輸未完成，已保留可核對的部分供下次續傳")
        if initial_offset is None:
            initial_offset = offset
        previous = offset
        command = "reput" if offset else "put"
        batch = f"{command} {transport._sftp_quote(str(item.path))} {transport._sftp_quote(partial)}\nquit\n"
        try:
            # Keep the control connection responsive to work and health probes.
            result = transport._communicate_cancelable(host.sftp_resume_command(mux=False),
                                                       timeout=240, cancel_event=stop, label="行情檔續傳",
                                                       input_data=batch)
        except transport.RemoteSSHTimeout:
            continue
        if result.returncode:
            raise transport.RemoteUploadError(result.returncode, transport._scp_failure_kind(result.stderr))


def _verified_objects(host, objects, stop):
    existing = set()
    # Windows OpenSSH's UTF-16/base64 PowerShell commands must fit cmd.exe.
    for offset in range(0, len(objects), _CHECK_CHUNK):
        existing.update(_existing(host, objects[offset:offset + _CHECK_CHUNK], stop))
    return existing


def require_cached(host, objects, stop, *, progress=None):
    """Check the exact content hashes without creating a remote job or sending market data."""
    unique = list({item.sha256: item for item in objects}.values())
    existing = _verified_objects(host, unique, stop)
    missing = []
    for item in unique:
        _stop_if_requested(stop)
        hit = item.sha256 in existing
        if not hit:
            missing.append(item)
        if progress is not None:
            progress(item, True if hit else None)
    if missing:
        missing_label = ", ".join(f"{item.symbol}/{item.year}" for item in missing)
        missing_bytes = sum(int(item.size) for item in missing)
        raise RuntimeError(f"工作站行情快取缺少 {len(missing)} 份（{missing_label}，共 {missing_bytes} bytes）；"
                           "研究派工禁止上傳 M1，請先核對工作站歷史資料同步狀態")


def stage_objects(host, remote, objects, stop, *, progress=None, client=False, prewarm=False, cache_only=False):
    """Check hashes in bounded groups and atomically publish missing objects."""
    from . import optimize_remote as transport

    if prewarm and not re.fullmatch(r"jobs/prewarm-[0-9a-f]{16}", remote):
        raise ValueError("歷史同步只能使用獨立的預同步目錄")
    # Cache-only readers see only atomically published objects and recheck SHA.
    # A slow upload must not block research that uses unrelated, complete files.
    if cache_only or (getattr(host, "market_cache_only", False) and not prewarm):
        return require_cached(host, objects, stop, progress=progress)
    unique = list({item.sha256: item for item in objects}.values())
    if not unique:
        return
    with _transfer_lock(host, stop):
        existing = _verified_objects(host, unique, stop)
        worker_root = host.powershell_worker_root
        # Report the verified hits first, before the first slow transfer.
        for item in (sorted(unique, key=lambda obj: obj.sha256 not in existing) if prewarm else unique):
            _stop_if_requested(stop)
            digest = item.sha256
            hit = digest in existing
            uploaded = 0
            if not hit:
                upload = f"{remote}/{digest}.parquet"
                if prewarm:
                    uploaded = _prewarm_upload(host, remote, item, stop)
                else:
                    transport._upload(host, item.path, f"{host.remote_root}/{upload}", 600, cancel_event=stop, mux=True)
                if client:
                    if not _client_command(host, "cache-put", remote, digest, stop=stop, timeout=600):
                        raise RuntimeError("工作站客戶端在資料同步期間已移除")
                else:
                    operation = (f"$ErrorActionPreference='Stop'; $root={worker_root}; "
                                 f"$s=Join-Path $root '{upload.replace('/', chr(92))}'; "
                                 f"$p=Join-Path $root 'cache\\{digest}.parquet'; "
                                 f"if ((Get-FileHash -LiteralPath $s -Algorithm SHA256).Hash -ine '{digest}') {{ exit 4 }}; "
                                 "if (Test-Path -LiteralPath $p) { [IO.File]::Replace($s,$p,$null) } "
                                 "else { [IO.File]::Move($s,$p) }")
                    transport._ps(host, operation, timeout=60, cancel_event=stop, mux=True)
            if progress is not None:
                if prewarm:
                    progress(item, hit, uploaded_bytes=uploaded)
                else:
                    progress(item, hit)
