"""Run one assigned optimization case on a registered Windows worker."""
from __future__ import annotations

import base64
import fcntl
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile

from ..data import config
from ..edge.outbox import atomic_write_json
from ..backtest.costs import backtest_overrides_mismatch
from .. import remote_timeout as timeout_policy
from ..shadow.hosts import Host, load_hosts, run_multiplexed

_SAFE = re.compile(r"[A-Za-z0-9-]{1,32}\Z")
_DIAG_REDACT = re.compile(
    r"(?i)([\"']?(?:password|passwd|token|secret|api[_-]?key|authorization)[\"']?\s*[:=]\s*)"
    r"[\"']?[^\"'\s,;}]+[\"']?"
)
_BEARER_REDACT = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")
_ENCODED_COMMAND_RE = re.compile(r"(?i)(-EncodedCommand\s+)\S+")


class WorkerMemoryError(RuntimeError):
    def __init__(self, message: str, worker_kind: str = "out_of_memory"):
        super().__init__(message)
        self.worker_kind = worker_kind


class RemoteSSHTimeout(RuntimeError):
    """Existing transport timeout surfaced as a classifiable RuntimeError."""


class RemoteUploadTimeout(RemoteSSHTimeout):
    """SCP stalled or timed out; kept separate from SSH command timeouts."""


_TRANSIENT_DOWNLOAD_MARKERS = (
    "connection closed", "connection reset", "connection timed out", "connection timeout",
    "broken pipe", "lost connection", "ssh_exchange_identification", "client_loop: send disconnect",
    "software caused connection abort", "network is unreachable", "no route to host",
)
_PERMANENT_DOWNLOAD_MARKERS = (
    "permission denied", "authentication failed", "host key verification failed",
    "no such file", "couldn't stat", "cannot stat", "no space left on device",
    "disk quota exceeded", "failure", "file not found",
)


def _transient_download_result(result) -> bool:
    """Classify only explicit SSH/SCP transport interruptions as retryable."""
    detail = (getattr(result, "stderr", "") or "").lower()
    if any(marker in detail for marker in _PERMANENT_DOWNLOAD_MARKERS):
        return False
    return any(marker in detail for marker in _TRANSIENT_DOWNLOAD_MARKERS)


def download_result_with_retry(host: Host, remote: str, local: Path, *, timeout: int,
                               cancel_event=None, label="遠端結果下載", max_attempts=3,
                               retry_delay_s=0.25, attempts_out=None):
    """Retry retrieval of an already-produced artifact after transient transport loss.

    Each attempt is a single SCP invocation. The first uses the configured shared
    connection; after a transport failure, retries use plain SSH, avoiding nested
    multiplex retry logic. The remote worker is never invoked here; every attempt
    reads the same result path.
    """
    last_error = None
    deadline = time.monotonic() + timeout
    succeeded = False
    try:
        for attempt in range(max_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("平台已停止；遠端產物下載已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise last_error or RemoteSSHTimeout(f"{label}逾時")
            if attempts_out is not None:
                attempts_out.append(attempt + 1)
            try:
                local.unlink(missing_ok=True)
                argv = host.download_command(remote, local, mux=(attempt == 0))
                if cancel_event is None:
                    result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                            errors="replace", timeout=remaining, check=False)
                else:
                    result = _communicate_cancelable(argv, timeout=remaining, cancel_event=cancel_event,
                                                     label=label)
                if result.returncode == 0:
                    succeeded = True
                    return result
                if not _transient_download_result(result):
                    raise subprocess.CalledProcessError(result.returncode, argv,
                                                        result.stdout, result.stderr)
                last_error = subprocess.CalledProcessError(result.returncode, argv,
                                                            result.stdout, result.stderr)
            except subprocess.TimeoutExpired as exc:
                last_error = exc
            except RemoteSSHTimeout as exc:
                last_error = exc
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("平台已停止；遠端產物下載已取消")
            if attempt + 1 >= max_attempts:
                raise last_error
            if attempt == 0:
                host.reset_master()
            local.unlink(missing_ok=True)
            if retry_delay_s:
                delay = min(retry_delay_s, max(0.0, deadline - time.monotonic()))
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        raise RuntimeError("平台已停止；遠端產物下載已取消")
                else:
                    time.sleep(delay)
        raise last_error or RuntimeError("遠端產物下載失敗")
    finally:
        if not succeeded:
            local.unlink(missing_ok=True)


def _memory_error_message(payload: dict) -> str | None:
    # ``admission_refused`` is the worker's explicit pre-start refusal; ``out_of_memory``
    # covers it for older workers as well as a backtest running out of memory.
    if payload.get("kind") not in ("out_of_memory", "admission_refused"):
        return None
    detail = payload.get("error", "")
    if detail == "Windows worker compute slot is busy":
        return "辦公室計算名額已被佔用，這批已暫停；待其他計算任務結束後重試"
    if isinstance(detail, str) and detail.startswith(
            "resource policy requires at least 8 GiB free physical and 4 GiB free commit"):
        return "辦公室工作站可用實體記憶體低於 8 GiB，或可提交記憶體低於 4 GiB；這批已暫停，資源恢復後可重試"
    if isinstance(detail, str) and detail.startswith("Windows 可提交記憶體"):
        return detail
    return "Windows 工作站記憶體不足，已暫停派發這批調優。"


def _remote_settings(request: dict, segments, warm_days: int) -> dict:
    """Build the isolated worker settings from the request's captured values."""
    backtest = {
        "initial_balance": request.get("balance") or 10000.0,
        "cost_model": request.get("cost") or "data", "spread_pips": request.get("spread"),
        "slippage_pips": request.get("slippage") or 0.0,
        "sizing": request.get("sizing", "risk"),
        "risk_pct": request.get("size") if request.get("sizing") == "risk" else 1.0,
        "lots": request.get("size") if request.get("sizing") == "fixed" else 0.1,
        "warmup_days": warm_days}
    for key in ("commission_usd_per_lot", "trade_through_pips"):
        # Keep explicitly requested zeroes in the remote settings snapshot.
        if key in request:
            backtest[key] = request[key]
    return {"segments": segments, "backtest": backtest,
            "data_dir": "data", "runs_dir": "runs"}


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _diagnostic_text(value, limit: int = 12 * 1024) -> str:
    if not isinstance(value, str):
        return ""
    value = _ENCODED_COMMAND_RE.sub(r"\1<redacted>", value)
    value = _BEARER_REDACT.sub("Bearer <redacted>", value)
    value = _DIAG_REDACT.sub(r"\1<redacted>", value)
    raw = value.encode("utf-8", errors="replace")[-limit:]
    return raw.decode("utf-8", errors="replace")


def _save_worker_diagnostic(tag: str, attempt: str, result, host_id: str) -> Path:
    directory = config.ROOT / ".cache" / "worker-diagnostics"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    path = directory / f"{tag}-{attempt}.txt"
    body = (f"host={host_id}\ntag={tag}\nattempt={attempt}\nreturncode={result.returncode}\n"
            "\n[stdout tail]\n" + _diagnostic_text(getattr(result, "stdout", "")) +
            "\n\n[stderr tail]\n" + _diagnostic_text(getattr(result, "stderr", "")) + "\n")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(body)
    return path


def _worker_payload(result, *, tag: str, attempt: str, host_id: str = "unknown") -> dict:
    stdout = getattr(result, "stdout", "") or ""
    lines = stdout.splitlines() if isinstance(stdout, str) else []
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict) and ("ok" in value or "kind" in value):
            return value
    try:
        diagnostic = _save_worker_diagnostic(tag, attempt, result, host_id)
        location = diagnostic.relative_to(config.ROOT).as_posix()
        diagnostic_hint = f"診斷 {location}"
    except OSError:
        diagnostic_hint = "診斷檔無法寫入"
    output = "\n".join((stdout if isinstance(stdout, str) else "",
                         getattr(result, "stderr", "") if isinstance(getattr(result, "stderr", ""), str) else ""))
    if "CLIXML" in output or "#< CLIXML" in output:
        reason = "PowerShell 錯誤輸出"
    elif output.strip():
        reason = "工作站輸出不是有效結果"
    else:
        reason = "工作站沒有輸出結果"
    raise RuntimeError(f"工作站未回傳有效回測結果（返回碼 {result.returncode}；{reason}，{diagnostic_hint}）")


def _parsed_payload(stdout):
    for line in reversed((stdout or "").splitlines()):
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict) and ("ok" in value or "kind" in value):
            return value
    return None


def _worker_context(host: Host, remote: str) -> dict:
    """Short read-only identity query against the deployed runtime and uploaded worker."""
    root = remote.replace("/", "\\")
    script = ("$ErrorActionPreference='Stop'; $workerRoot=" + host.powershell_worker_root + "; "
              f"$root=Join-Path $workerRoot '{root}'; $py=Join-Path $workerRoot 'runtime\\python.exe'; "
              "$reply=& $py (Join-Path $root 'optimize_worker.py') --context --workspace-root $workerRoot; "
              "if ($LASTEXITCODE -ne 0) { throw 'worker context query failed' }; $reply")
    result = _ps(host, script, check=False, timeout=20, mux=True)
    payload = _parsed_payload(result.stdout)
    context = payload.get("context") if result.returncode == 0 and isinstance(payload, dict) and payload.get("ok") is True else None
    if timeout_policy.context_identity(host.id, context) is None:
        raise RuntimeError("worker context query failed")
    return context


def _ps(host: Host, script: str, timeout: int = 3600, *, check=True, cancel_event=None,
        on_cancel=None, mux=False) -> subprocess.CompletedProcess:
    """Run a fixed PowerShell template on the worker.

    ``mux=True`` is only for short control calls (lease, workspace, cache
    checks, cleanup). The long computation launch must stay unmultiplexed so
    its connection and cancellation are exactly as before.
    """
    script = "$ProgressPreference='SilentlyContinue'; " + script
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")

    def build(use_mux):
        # EncodedCommand is generated here from a fixed PowerShell template.
        # Host.command validates normal shell tokens; encoded payloads are
        # appended to its pinned SSH transport, as in shadow.deploy.
        command = host.command("hostname", mux=True) if use_mux else host.command("hostname")
        return [*command[:-1], f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"]

    try:
        if mux:
            def once(argv):
                if cancel_event is not None:
                    return _communicate_cancelable(argv, timeout=timeout, cancel_event=cancel_event,
                                                   on_cancel=on_cancel, label="遠端工作站指令")
                return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", timeout=timeout, check=False)
            result = run_multiplexed(host, build, once)
            if check and result.returncode:
                raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
            return result
        argv = build(False)
        if cancel_event is not None:
            result = _communicate_cancelable(argv, timeout=timeout, cancel_event=cancel_event,
                                             on_cancel=on_cancel, label="遠端工作站指令")
            if check and result.returncode:
                raise subprocess.CalledProcessError(result.returncode, argv, result.stdout, result.stderr)
            return result
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=check)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"遠端工作站指令失敗（返回碼 {exc.returncode}）") from None
    except subprocess.TimeoutExpired as exc:
        raise RemoteSSHTimeout(f"遠端工作站通訊失敗：{type(exc).__name__}") from None
    except OSError as exc:
        raise RuntimeError(f"遠端工作站通訊失敗：{type(exc).__name__}") from None


def _communicate_cancelable(argv, *, timeout, cancel_event, on_cancel=None, label="遠端工作站指令",
                            input_data=None):
    """Capture output while polling cancellation and enforce a wall-clock bound."""
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("平台已停止，遠端計算尚未啟動")
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", start_new_session=True)
    deadline = time.monotonic() + timeout
    pending_input = input_data
    while True:
        if cancel_event is not None and cancel_event.is_set():
            if on_cancel:
                confirmed = on_cancel()
            else:
                confirmed = None
            try:
                proc.terminate()
                out, err = proc.communicate(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try: proc.kill()
                except OSError: pass
                out, err = proc.communicate()
            state = ("遠端取消已確認" if confirmed is True else
                     "遠端取消未能確認" if confirmed is False else "本地傳輸已停止")
            raise RuntimeError("平台已停止；" + state)
        left = deadline - time.monotonic()
        if left <= 0:
            if on_cancel:
                confirmed = on_cancel()
            else:
                confirmed = None
            try: proc.kill()
            except OSError: pass
            out, err = proc.communicate()
            state = ("遠端已確認停止" if confirmed is True else
                     "遠端停止未確認" if confirmed is False else "遠端計算狀態未知")
            raise RemoteSSHTimeout(f"{label}逾時（{state}）")
        try:
            if pending_input is None:
                out, err = proc.communicate(timeout=min(0.25, left))
            else:
                out, err = proc.communicate(input=pending_input, timeout=min(0.25, left))
            pending_input = None
            return subprocess.CompletedProcess(argv, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            pending_input = None
            continue


class RemoteUploadError(RuntimeError):
    """Sanitized SCP failure metadata for queue telemetry; never includes raw paths/stderr."""

    def __init__(self, returncode: int, failure_kind: str):
        self.returncode = int(returncode)
        self.failure_kind = failure_kind
        super().__init__(f"遠端工作站傳檔失敗（SCP rc={self.returncode}, type={failure_kind}）")


def _scp_failure_kind(stderr: str | None) -> str:
    message = (stderr or "").casefold()
    if "no space left" in message or "disk full" in message:
        return "remote_disk_full"
    if "permission denied" in message or "access denied" in message:
        return "permission_denied"
    if "timed out" in message or "timeout" in message:
        return "connection_timeout"
    if "no such file" in message or "couldn't stat" in message or "cannot stat" in message:
        return "remote_path_error"
    if "subsystem request failed" in message or "sftp" in message or "connection closed" in message:
        return "sftp_failure"
    return "scp_failure"


def _upload(host: Host, path: Path, remote: str, timeout: int, *, cancel_event=None, mux=False) -> None:
    try:
        if mux:
            def once(argv):
                if cancel_event is None:
                    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                          errors="replace", check=False, timeout=timeout)
                return _communicate_cancelable(argv, timeout=timeout, cancel_event=cancel_event,
                                               label="遠端傳檔")
            # Re-uploading the same file is idempotent: retry any scp failure once.
            result = run_multiplexed(host, lambda m: host.upload_command(path, remote, mux=m), once,
                                     retry_codes=None)
            if result.returncode:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("平台已停止；本地續傳已取消")
                raise RemoteUploadError(result.returncode, _scp_failure_kind(result.stderr))
        elif cancel_event is None:
            result = subprocess.run(host.upload_command(path, remote), capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", check=False, timeout=timeout)
            if result.returncode:
                raise RemoteUploadError(result.returncode, _scp_failure_kind(result.stderr))
        else:
            result = _communicate_cancelable(host.upload_command(path, remote), timeout=timeout,
                                             cancel_event=cancel_event, label="遠端傳檔")
            if result.returncode:
                raise RemoteUploadError(result.returncode, _scp_failure_kind(result.stderr))
    except RemoteUploadError:
        raise
    except RemoteSSHTimeout:
        raise RemoteUploadTimeout("遠端SCP傳檔逾時") from None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise RuntimeError(f"遠端工作站傳檔失敗：{type(exc).__name__}") from None


def _sftp_quote(value: str) -> str:
    """Quote one SFTP batch path without allowing batch-command injection."""
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError("SFTP path contains invalid control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _upload_resumable(host: Host, path: Path, remote: str, timeout: int, *, cancel_event=None,
                      mux=False, max_attempts=3, retry_delay_s=1.0, attempts_out=None) -> int:
    """Resume a unique job artifact with SFTP reput, then verify remote size and SHA-256.

    The return value is the verified logical payload size. Physical bytes retransmitted
    across interrupted SSH sessions are intentionally not estimated.
    """
    local_size = path.stat().st_size
    local_sha = _hash_file(path)
    remote = remote.replace("\\", "/")
    worker_root = host.remote_root.replace("\\", "/").strip("/")
    prefix = worker_root + "/jobs/"
    if host.id != "windows-mt4" or not remote.startswith(prefix) or ".." in remote.split("/"):
        raise ValueError("resumable uploads are restricted to this home worker's unique jobs path")
    relative_to_worker = remote[len(worker_root) + 1:]
    if len(relative_to_worker.split("/")) < 3:
        raise ValueError("resumable uploads require a unique job directory")
    # SFTP paths are relative to the authenticated home, matching Host.upload_command.
    last_error = None
    for attempt in range(max_attempts):
        if attempts_out is not None:
            attempts_out.append(attempt + 1)
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("平台已停止，遠端計算尚未啟動")
        try:
            script_path = relative_to_worker.replace("/", "\\")
            remote_file = f"(Join-Path {host.powershell_worker_root} '{script_path}')"
            exists_script = ("$ErrorActionPreference='Stop'; $exists=Test-Path -LiteralPath "
                             f"{remote_file}; [ordered]@{{exists=[bool]$exists}} | ConvertTo-Json -Compress")
            state_result = _ps(host, exists_script, timeout=min(timeout, 30), mux=True)
            state_payload = json.loads(state_result.stdout.strip().splitlines()[-1])
            exists = state_payload.get("exists")
            if type(exists) is not bool:
                raise RemoteUploadError(1, "remote_verification_failed")
            if attempt == 0 and exists:
                raise RemoteUploadError(1, "remote_verification_failed")
            command = "reput" if exists else "put"
            batch = f"{command} {_sftp_quote(str(path))} {_sftp_quote(host.home_path(remote))}\nquit\n"
            def once(argv):
                return _communicate_cancelable(argv, timeout=timeout, cancel_event=cancel_event,
                                               label="SFTP續傳", input_data=batch)
            result = once(host.sftp_resume_command(mux=mux))
            if result.returncode:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("平台已停止；本地續傳已取消")
                host.reset_master()
                raise RemoteUploadError(result.returncode, _scp_failure_kind(result.stderr))
            script = ("$ErrorActionPreference='Stop'; $f=Join-Path " + host.powershell_worker_root +
                      f" '{script_path}'; $i=Get-Item -LiteralPath $f; "
                      "$h=Get-FileHash -LiteralPath $f -Algorithm SHA256; "
                      "[ordered]@{length=$i.Length;sha256=$h.Hash.ToLowerInvariant()} | "
                      "ConvertTo-Json -Compress")
            checked = _ps(host, script, timeout=min(timeout, 60), mux=True)
            payload = json.loads(checked.stdout.strip().splitlines()[-1])
            if int(payload.get("length", -1)) == local_size and payload.get("sha256") == local_sha:
                return local_size
            raise RemoteUploadError(1, "remote_verification_failed")
        except (RemoteUploadError, RemoteUploadTimeout, RemoteSSHTimeout, RuntimeError) as exc:
            last_error = exc
            if isinstance(exc, RemoteUploadError) and exc.failure_kind == "remote_verification_failed":
                raise
            if cancel_event is not None and cancel_event.is_set():
                raise
            if attempt + 1 >= max_attempts:
                raise
            if retry_delay_s:
                deadline = time.monotonic() + retry_delay_s
                while time.monotonic() < deadline:
                    if cancel_event is not None and cancel_event.wait(min(0.1, deadline-time.monotonic())):
                        raise RuntimeError("平台已停止；本地續傳已取消")
                    if cancel_event is None:
                        time.sleep(min(0.1, deadline-time.monotonic()))
    raise last_error or RuntimeError("SFTP續傳失敗")


def upload_research_artifact(host: Host, path: Path, remote: str, timeout: int, *,
                             cancel_event, transfer, telemetry_details, mux=True,
                             artifact_state=None) -> int:
    """Shared artifact upload policy/accounting for optimize and screen dispatches."""
    state = artifact_state if artifact_state is not None else {}
    size = path.stat().st_size
    if host.id == "windows-mt4":
        attempts = []
        try:
            verified_size = _upload_resumable(host, path, remote, timeout,
                                              cancel_event=cancel_event, mux=mux,
                                              attempts_out=attempts)
        finally:
            count = len(attempts)
            state["attempts"] = state.get("attempts", 0) + count
            state["resumptions"] = state.get("resumptions", 0) + max(0, count - 1)
            state["wire_bytes_upper_bound"] = (state.get("wire_bytes_upper_bound", 0)
                                                + count * size)
            telemetry_details.update(
                artifact_upload_attempts=state["attempts"],
                artifact_upload_resumptions=state["resumptions"],
                artifact_wire_bytes_upper_bound=state["wire_bytes_upper_bound"])
        if verified_size != size:
            raise RemoteUploadError(1, "remote_verification_failed")
    else:
        _upload(host, path, remote, timeout, cancel_event=cancel_event, mux=mux)
    transfer.record_artifact_upload(size)
    telemetry_details.update(transfer.snapshot())
    return size


def _remove_workspace(host: Host, remote: str, *, keep_cancel_sentinel=False) -> None:
    relative = remote.replace("/", "\\")
    cleanup = f"$p=Join-Path {host.powershell_worker_root} '{relative}'; "
    if keep_cancel_sentinel:
        cleanup += ("Get-ChildItem -LiteralPath $p -Force -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.Name -ne 'cancel.requested' } | "
                    "ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force "
                    "-ErrorAction SilentlyContinue }")
    else:
        cleanup += ("if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Recurse -Force "
                    "-ErrorAction Stop }; if (Test-Path -LiteralPath $p) { throw 'workspace cleanup incomplete' }")
    _ps(host, cleanup, timeout=60, mux=True)


_CANCEL_DIAGNOSTIC = config.ROOT / ".cache" / "service-manager" / "remote-cancel-uncertain.json"


def _mutate_cancel_diagnostic(mutate, *, create=False):
    """Apply ``mutate(pending) -> pending`` under the diagnostic flock."""
    if not create and not _CANCEL_DIAGNOSTIC.exists():
        return
    _CANCEL_DIAGNOSTIC.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _CANCEL_DIAGNOSTIC.with_suffix(".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = mutate(_pending_cancel_entries())
        atomic_write_json(_CANCEL_DIAGNOSTIC, {"updated": _utc_now().isoformat(), "pending": pending})


def _utc_now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc)


def _record_cancel_uncertain(host, tag, remote, reason, reservation_id=None):
    entry = {"host_id": host.id, "tag": tag, "job_dir": remote, "reason": reason,
             "recorded_at": _utc_now().isoformat()}
    if reservation_id is not None:
        entry["reservation_id"] = reservation_id

    def record(pending):
        for row in pending:
            if (row["host_id"], row["tag"], row["job_dir"]) == (host.id, tag, remote):
                row.update(entry)
                return pending
        return [*pending, entry]

    _mutate_cancel_diagnostic(record, create=True)


def _clear_cancel_uncertain(tag, job_dir=None):
    """Remove the entry for ``tag``; with ``job_dir`` only when it still names that workspace."""
    _mutate_cancel_diagnostic(lambda pending: [
        x for x in pending
        if not (x.get("tag") == tag and (job_dir is None or x.get("job_dir") == job_dir))])


# A cancel still marked in progress is left to its own thread for this long.
CANCEL_IN_PROGRESS_GRACE_S = 600
RECONCILE_INTERVAL_S = 300
RECONCILE_FIRST_DELAY_S = 30


def _pending_cancel_entries(path=None):
    try:
        value = json.loads((path or _CANCEL_DIAGNOSTIC).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    pending = value.get("pending") if isinstance(value, dict) else None
    if not isinstance(pending, list) or not all(isinstance(row, dict)
            and all(isinstance(row.get(k), str) and row[k] for k in ("host_id", "tag", "job_dir"))
            and ("reservation_id" not in row or isinstance(row["reservation_id"], str))
            and re.fullmatch(r"jobs/[A-Za-z0-9_-]+", row["job_dir"]) for row in pending):
        raise ValueError("遠端工作收據無法核對")
    return pending


def pending_remote_reservations():
    """Outstanding durable reservations, including ones inherited from the old console."""
    return [(row["host_id"], "screen" if row["tag"].startswith("screen-") else "optimize",
             row.get("reservation_id") or "remote:" + row["job_dir"]) for row in _pending_cancel_entries()]


def _attempt_lock_path(remote):
    return _CANCEL_DIAGNOSTIC.parent / "remote-workloads" / (hashlib.sha256(remote.encode()).hexdigest() + ".lock")


@contextmanager
def _attempt_lease(remote):
    path = _attempt_lock_path(remote)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            if not any(row["job_dir"] == remote for row in _pending_cancel_entries()):
                path.unlink(missing_ok=True)


def run_owned_compute(host, tag, remote, reservation_id, send, cancel):
    """Persist the exact workspace before sending. Only an exit response or verified stop releases it."""
    if reservation_id is None:
        return send(cancel)
    with _attempt_lease(remote) as owned:
        if not owned:
            raise RuntimeError("同一遠端工作已在執行")
        _record_cancel_uncertain(host, tag, remote, "worker_running", reservation_id)
        attempted = False

        def request_cancel():
            nonlocal attempted
            attempted = True
            return cancel()

        try:
            response = send(request_cancel)
            payload = _parsed_payload(response.stdout)
            if isinstance(payload, dict) and type(payload.get("ok")) is bool and response.returncode != 255:
                _clear_cancel_uncertain(tag, remote)
            elif not attempted:
                request_cancel()
            return response
        except BaseException:
            if not attempted:
                request_cancel()
            raise


def _entry_age_s(entry, now):
    import datetime
    try:
        recorded = datetime.datetime.fromisoformat(str(entry["recorded_at"]))
    except (KeyError, TypeError, ValueError):
        return None  # entries written before timestamps existed are treated as stale
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=datetime.timezone.utc)
    return (now - recorded).total_seconds()


def reconcile_cancel_uncertain(*, load_hosts_fn=None, cancel_fn=None, remove_fn=None,
                               active_tags_fn=None, now=None, stop=None):
    """Re-confirm stale "remote cancel unconfirmed" entries and clear the confirmed ones.

    Idempotent: ``_cancel_remote`` exits 0 when no matching process is running.
    Never raises; returns a summary dict ``{"cleared": [...], "kept": [...], "skipped": [...]}``.
    No lock is held while talking to a workstation.
    """
    summary = {"cleared": [], "kept": [], "skipped": []}
    try:
        entries = _pending_cancel_entries()
        if not entries:
            return summary
        now = now or _utc_now()
        cancel_fn = cancel_fn or _cancel_remote
        remove_fn = remove_fn or (lambda host, job_dir: _remove_workspace(host, job_dir, keep_cancel_sentinel=True))
        if load_hosts_fn is None:
            load_hosts_fn = lambda: load_hosts(config.settings())
        hosts = load_hosts_fn()
        try:
            active = set(active_tags_fn() or ()) if active_tags_fn is not None else set()
        except Exception:
            return summary  # cannot tell what is live: do nothing this round
        for entry in entries:
            if stop is not None and stop.is_set():
                break
            tag, job_dir = entry.get("tag"), entry.get("job_dir")
            if not isinstance(tag, str) or not isinstance(job_dir, str) or not job_dir:
                summary["skipped"].append(tag)
                continue
            age = _entry_age_s(entry, now)
            if not entry.get("reservation_id") and (tag in active or (entry.get("reason") == "cancel_in_progress"
                                  and age is not None and age < CANCEL_IN_PROGRESS_GRACE_S)):
                summary["skipped"].append(tag)
                continue
            host = hosts.get(entry.get("host_id"))
            if host is None:
                summary["skipped"].append(tag)
                continue
            with _attempt_lease(job_dir) as owned:
                if not owned or not any(row["job_dir"] == job_dir and row["tag"] == tag
                                        for row in _pending_cancel_entries()):
                    summary["skipped"].append(tag)
                    continue
                try:
                    expected_python = str(Path(host.worker_path("runtime/python.exe"))).replace("/", "\\")
                    confirmed = bool(cancel_fn(host, job_dir, host.worker_path(f"{job_dir}/manifest.json"),
                                               expected_python, prevent_start=True))
                except Exception:
                    confirmed = False
            if not confirmed:
                attempted = _utc_now().isoformat()

                def bump(pending, tag=tag, job_dir=job_dir, attempted=attempted):
                    for x in pending:
                        if x.get("tag") == tag and x.get("job_dir") == job_dir:
                            x["attempts"] = int(x.get("attempts") or 0) + 1
                            x["last_attempt"] = attempted
                    return pending
                try:
                    _mutate_cancel_diagnostic(bump)
                except OSError:
                    pass
                summary["kept"].append(tag)
                continue
            try:
                remove_fn(host, job_dir)
            except Exception:
                pass  # leftover workspace is harmless; the process is confirmed gone
            try:
                _clear_cancel_uncertain(tag, job_dir)
                _attempt_lock_path(job_dir).unlink(missing_ok=True)
                summary["cleared"].append(tag)
            except OSError:
                summary["kept"].append(tag)
    except Exception:
        pass
    return summary


def _cancel_remote(host, remote, manifest_path, expected_python, *, prevent_start=False):
    # PowerShell validates all three identities before stopping anything.
    esc = lambda s: str(s).replace("'", "''")
    rel = remote.replace("/", "\\")
    # The screen worker publishes its owner marker before checking this
    # sentinel. Even when no PID has appeared, it cannot start a backtest.
    before_marker = ("New-Item -ItemType Directory -Force -Path $job | Out-Null; "
                     "New-Item -ItemType File -Force -Path (Join-Path $job 'cancel.requested') | Out-Null; "
                     "if (!(Test-Path -LiteralPath $f)) { exit 0 }; " if prevent_start else
                     "if (!(Test-Path -LiteralPath $f)) { exit 3 }; ")
    script = ("$ErrorActionPreference='Stop'; $wr=" + host.powershell_worker_root + "; $job=Join-Path $wr '" + esc(rel) + "'; "
              "$f=Join-Path $job 'worker.pid.json'; $manifest=[IO.Path]::GetFullPath((Join-Path $job 'manifest.json')); "
              "$exe=[IO.Path]::GetFullPath((Join-Path $wr 'runtime\\python.exe')); "
              + before_marker + "$r=Get-Content -Raw -LiteralPath $f | ConvertFrom-Json; "
              "if ([IO.Path]::GetFullPath($r.manifest) -ine $manifest -or [IO.Path]::GetFullPath($r.executable) -ine $exe) { exit 4 }; "
              "if (!$r.creation_filetime) { exit 4 }; [Int64]$created=0; if (![Int64]::TryParse([string]$r.creation_filetime,[ref]$created) -or $created -le 0) { exit 4 }; "
              "$gp=Get-Process -Id ([int]$r.pid) -ErrorAction SilentlyContinue; if (!$gp) { exit 0 }; "
              "if (!$gp.Path -or $gp.Path -ine $exe -or [Int64]($gp.StartTime.ToUniversalTime().ToFileTimeUtc()) -ne $created) { exit 4 }; "
              "try { $p=Get-CimInstance Win32_Process -Filter ('ProcessId='+[int]$r.pid) -ErrorAction Stop; "
              "if ($p.CommandLine -and $p.CommandLine -notlike ('*'+$manifest+'*')) { exit 4 } } catch { }; "
              "Stop-Process -Id ([int]$r.pid) -Force; Start-Sleep -Milliseconds 250; "
              "for ($i=0; $i -lt 20; $i++) { if (!(Get-Process -Id ([int]$r.pid) -ErrorAction SilentlyContinue)) { exit 0 }; Start-Sleep -Milliseconds 250 }; "
              "if (Get-Process -Id ([int]$r.pid) -ErrorAction SilentlyContinue) { exit 5 } else { exit 0 }")
    try:
        result = _ps(host, script, timeout=12, check=False)
        return result.returncode == 0
    except Exception:
        return False


def run_remote(host: Host, request: dict, strategy_root: Path, app, tag: str, *, cancel_event=None) -> str:
    telemetry = {"run_id": tag, "decision": {"timeout_seconds": 3600, "reason": "preflight_failed"},
                 "stage": "preflight", "status": "failed", "error_kind": "failed",
                 "details": {"transfer_measurement": "unavailable_before_market_manifest"}}
    try:
        result = _run_remote(host, request, strategy_root, app, tag, cancel_event=cancel_event,
                             telemetry=telemetry)
        telemetry["status"] = "success"
        telemetry["error_kind"] = None
        telemetry["stage"] = "complete"
        return result
    except BaseException as exc:
        if isinstance(exc, WorkerMemoryError):
            telemetry["error_kind"] = ("admission_refused" if exc.worker_kind == "admission_refused"
                                        else "memory_error")
        elif isinstance(exc, RemoteUploadError):
            telemetry["error_kind"] = "scp_upload_failure"
            telemetry["details"].update(artifact_upload_failure=exc.failure_kind,
                                        artifact_upload_returncode=exc.returncode)
        elif isinstance(exc, RemoteUploadTimeout):
            telemetry["error_kind"] = "scp_upload_timeout"
            telemetry["details"].update(artifact_upload_failure="transfer_timeout")
        elif cancel_event is not None and cancel_event.is_set():
            telemetry["error_kind"] = "cancelled"
        elif isinstance(exc, (RemoteSSHTimeout, subprocess.TimeoutExpired, TimeoutError)):
            telemetry["error_kind"] = "ssh_timeout"
        elif isinstance(exc, MemoryError):
            telemetry["error_kind"] = "memory_error"
        else:
            telemetry["error_kind"] = telemetry.get("error_kind") or "failed"
        if telemetry["status"] != "success":
            telemetry["status"] = telemetry["error_kind"]
        raise
    finally:
        decision = telemetry.get("decision") or {"timeout_seconds": 3600, "reason": "identity_missing"}
        try:
            timeout_policy.append_run(timeout_policy.telemetry_path(config.ROOT),
                run_id=tag, identity=telemetry.get("identity"), workload=telemetry.get("workload"),
                decision=decision, status=telemetry.get("status", "failed"), stage=telemetry.get("stage", "preflight"),
                n_decisions=telemetry.get("n_decisions"), compute_seconds=telemetry.get("compute_seconds"),
                launch_seconds=telemetry.get("launch_seconds"), error_kind=telemetry.get("error_kind"),
                details=telemetry.get("details"), cleanup_failed=telemetry.get("cleanup_failed", False),
                approval_id=telemetry.get("approval_id"))
        except Exception:
            pass


def _run_remote(host: Host, request: dict, strategy_root: Path, app, tag: str, *, cancel_event=None,
                telemetry: dict) -> str:
    """Stage only the assigned M1 years and frozen strategy, execute, verify and promote.

    The host must be the Host object loaded from the application's registered
    worker inventory. No caller-supplied command text is ever sent to SSH.
    """
    if not isinstance(host, Host) or not host.enabled or not host.research_enabled:
        raise ValueError("遠端工作站未啟用或未登記")
    if cancel_event is None:
        cancel_event = threading.Event()
    if cancel_event.is_set():
        raise RuntimeError("平台已停止，遠端計算尚未啟動")
    if load_hosts(config.settings()).get(host.id) != host:
        raise ValueError("遠端工作站不在目前設定的登記清單中")
    if not isinstance(tag, str) or not _SAFE.fullmatch(tag):
        raise ValueError("遠端工作標記格式不正確")
    if not isinstance(request, dict):
        raise ValueError("遠端回測請求格式不正確")
    strategy = request.get("strategy")
    symbol = request.get("symbol")
    if not isinstance(strategy, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", strategy):
        raise ValueError("策略代號格式不正確")
    if not isinstance(symbol, str) or symbol not in app.symbols:
        raise ValueError("回測品種不在設定中")
    if request.get("holdout"):
        raise ValueError("遠端優化不允許使用保留段")
    if request.get("segment") is not None:
        raise ValueError("遠端優化須使用調參段內的明確區間")
    code_dir = Path(strategy_root).resolve() / strategy
    if not code_dir.is_dir() or not (code_dir / "strategy.py").is_file():
        raise ValueError("找不到已凍結策略快照")
    from ..strategies.loader import load_class
    expected_strategy_params = load_class(code_dir)(**(request.get("params") or {})).params
    # Work out precisely which year files are required without opening them as
    # tables. This keeps the Mac from materializing historical price frames.
    import pandas as pd
    from ..backtest.segments import segment_range
    from . import market_cache
    start, end = request.get("start"), request.get("end")
    if start is None or end is None:
        raise ValueError("遠端回測須指定完整區間")
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    if start.tzinfo is None: start = start.tz_localize("UTC")
    else: start = start.tz_convert("UTC")
    if end.tzinfo is None: end = end.tz_localize("UTC")
    else: end = end.tz_convert("UTC")
    tune_start, tune_end = (pd.Timestamp(x) for x in segment_range(app.segments, "tune"))
    tune_start = tune_start.tz_localize("UTC") if tune_start.tzinfo is None else tune_start.tz_convert("UTC")
    tune_end = tune_end.tz_localize("UTC") if tune_end.tzinfo is None else tune_end.tz_convert("UTC")
    if not tune_start <= start < end <= tune_end:
        raise ValueError("遠端優化只允許調參段日期")
    warm_days = request.get("warmup_days", 30)
    if type(warm_days) is not int or warm_days < 0:
        raise ValueError("遠端優化暖機天數不合法")
    warm = start - pd.Timedelta(days=warm_days)
    configured_days = config.settings()["backtest"]["warmup_days"]
    policy = market_cache.MarketWindows.from_segments(app.segments, configured_days)
    files = policy.assigned(app.data_dir, symbol, warm, end, cancel_event)
    if not files:
        raise ValueError(f"本機沒有 {symbol} 回測區間所需的 M1 數據")
    transfer = market_cache.PayloadTransferAccounting(files)

    def record_staged(item, cache_hit):
        transfer.record_data(item, cache_hit)
        telemetry["details"].update(transfer.snapshot())

    telemetry["details"].update({"worker_id": host.id, "strategy_key": strategy,
                                 "transfer_measurement": "partial_until_dispatch_complete",
                                 "estimated_rtt_ms": getattr(host, "estimated_rtt_ms", 0),
                                 **transfer.snapshot()})

    with tempfile.TemporaryDirectory(prefix="fx-opt-remote-") as td, ExitStack() as cleanup:
        cancel_state = {"uncertain": False, "requested": False}
        bundle = Path(td) / "input.zip"
        manifest = Path(td) / "manifest.json"
        settings = _remote_settings(request, app.segments, warm_days)
        with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("config/settings.yaml", __import__("yaml").safe_dump(settings, allow_unicode=True))
            zf.writestr("config/symbols.yaml", __import__("yaml").safe_dump({symbol: app.symbols[symbol]}, allow_unicode=True))
            # Stage the exact local Python sources used for dependency
            # fingerprints and import them before the workstation package.
            for p in sorted((config.ROOT / "src" / "fx").rglob("*.py")):
                zf.write(p, p.relative_to(config.ROOT).as_posix())
            for name in ("規則單.md", "strategy.py", "凍結.json"):
                path = code_dir / name
                if path.is_symlink():
                    raise ValueError("遠端回測快照須使用一般檔案")
                zf.write(path, f"strategies/{strategy}/{name}")
        data_files = [item.manifest_item() for item in files]
        # Each attempt has its own remote workspace. The case tag is stable so
        # the queue can recover a result that was already promoted locally.
        attempt = uuid.uuid4().hex[:8]
        manifest.write_text(json.dumps({"tag": tag, "request": request,
                           "data_files": data_files},
                           ensure_ascii=False, allow_nan=False), encoding="utf-8")
        worker = Path(__file__).with_name("optimize_worker.py")
        artifact_paths = (bundle, manifest, worker)
        remote = f"jobs/{tag}-{attempt}"
        remote_home_relative = f"{host.remote_root}/{remote}"
        if cancel_event.is_set():
            raise RuntimeError("平台已停止，遠端計算尚未啟動")
        client = market_cache.begin_use(host, remote, "optimize", cancel_event)

        def cleanup_job():
            if not cancel_state["uncertain"]:
                active_exception = sys.exc_info()[0] is not None
                try:
                    _remove_workspace(host, remote, keep_cancel_sentinel=cancel_state["requested"])
                    if client:
                        market_cache.end_use(host, remote)
                except Exception:
                    if active_exception:
                        telemetry["cleanup_failed"] = True
                        return
                    else:
                        telemetry["stage"] = "cleanup"
                    raise

        cleanup.callback(cleanup_job)
        market_cache.prepare_workspace(host, remote, cancel_event, client=client)
        market_cache.stage_objects(host, remote, files, cancel_event, progress=record_staged,
                                   client=client, cache_only=True)
        transfer.plan_artifact_uploads(artifact_paths)
        telemetry["details"].update(transfer.snapshot())
        artifact_state = {}
        for path, timeout in ((bundle, 300), (manifest, 60), (worker, 60)):
            upload_research_artifact(host, path, f"{remote_home_relative}/{path.name}", timeout,
                                     cancel_event=cancel_event, transfer=transfer,
                                     telemetry_details=telemetry["details"], mux=True,
                                     artifact_state=artifact_state)
        try:
            context = _worker_context(host, remote)
        except Exception:
            context = None
        identity, workload, decision, layout_hash = None, None, {"timeout_seconds": 3600, "reason": "preparation_failed"}, None
        strategy_identity = {}
        try:
            identity = timeout_policy.context_identity(host.id, context)
            for name in ("strategy.py", "規則單.md", "凍結.json"):
                path = code_dir / name
                if not path.is_file() or path.is_symlink():
                    identity = None
                    break
                strategy_identity[name] = _hash_file(path)
            bundle_entries = timeout_policy.zip_fingerprint(bundle)
            workload = timeout_policy.fingerprint({"request": request, "data_files": data_files,
                "data_layout": "m1/<symbol>/<year>.parquet", "local_data_path": str(Path(app.data_dir).resolve()),
                "bundle_entries": bundle_entries})
            store = timeout_policy.telemetry_path(config.ROOT)
            expected_decisions = timeout_policy.estimated_decisions(store, identity, workload)
            estimated_rtt_ms = getattr(host, "estimated_rtt_ms", 0)
            decision = timeout_policy.decide(store, identity, workload, expected_decisions,
                                             estimated_rtt_ms=estimated_rtt_ms)
            layout_hash = timeout_policy.fingerprint({"data_files": data_files,
                "remote_data_path": context.get("data_path") if context else None,
                "cache_path": context.get("cache_path") if context else None})
        except Exception as exc:
            identity = workload = None
            decision = {"timeout_seconds": 3600, "reason": "preparation_failed",
                        "estimated_rtt_ms": getattr(host, "estimated_rtt_ms", 0)}
            print(f"遠端逾時校準不可用，使用 3600 秒預設值（{type(exc).__name__}）", flush=True)
        context_info = context if isinstance(context, dict) else {}
        telemetry.update(identity=identity, workload=workload, decision=decision, stage="worker", error_kind="failed")
        telemetry["details"].update({
            "strategy_sha256": strategy_identity.get("strategy.py"),
            "freeze_sha256": strategy_identity.get("凍結.json"),
            "timeframe": request.get("tf"), "start": request.get("start"), "end": request.get("end"),
            "estimated_rtt_ms": getattr(host, "estimated_rtt_ms", 0),
            "resource_policy": context_info.get("resource_policy"),
            "data_layout_sha256": layout_hash, **transfer.snapshot()})
        run_script = ("$ErrorActionPreference='Stop'; $workerRoot=" + host.powershell_worker_root + "; $root=Join-Path $workerRoot '" +
                      remote.replace("/", "\\") + "'; $py=Join-Path $workerRoot 'runtime\\python.exe'; "
                      "if (!(Test-Path -LiteralPath $py)) { $py='" + host.python + "' }; "
                      "& $py (Join-Path $root 'optimize_worker.py') (Join-Path $root 'manifest.json'); exit $LASTEXITCODE")
        def cancel_compute():
            py_expected = str(Path(host.worker_path("runtime/python.exe"))).replace("/", "\\")
            cancel_state["requested"] = True
            cancel_state["uncertain"] = True
            try:
                _record_cancel_uncertain(host, tag, remote, "cancel_in_progress")
            except OSError:
                # Attempt the bounded remote cancellation even if diagnostics
                # cannot be persisted; never let a local disk error strand it.
                pass
            confirmed = _cancel_remote(host, remote, host.worker_path(f"{remote}/manifest.json"), py_expected,
                                       prevent_start=True)
            if confirmed:
                cancel_state["uncertain"] = False
                try:
                    _clear_cancel_uncertain(tag, remote)
                except OSError:
                    pass
            else:
                try:
                    _record_cancel_uncertain(host, tag, remote, "cancel_confirmed_failed")
                except OSError:
                    pass
            return confirmed

        # The long computation keeps its own, unmultiplexed connection.
        if cancel_event.is_set():
            raise RuntimeError("平台已停止，遠端計算尚未啟動")
        decision = timeout_policy.consume_approval(timeout_policy.telemetry_path(config.ROOT),
                                                   identity, workload, tag, decision)
        telemetry["decision"] = decision
        telemetry["approval_id"] = decision.get("approval_id")
        remote_started = time.monotonic()
        reservation_id = None
        if getattr(app, "research_owner_fd", None) is not None:
            batch_case = re.fullmatch(r"opt-([0-9a-f]{12})-[0-9]+", tag)
            reservation_id = "optimize:" + (batch_case[1] if batch_case else tag)
        result = run_owned_compute(host, tag, remote, reservation_id, lambda stop: _ps(
            host, run_script, check=False, timeout=decision["timeout_seconds"], cancel_event=cancel_event,
            on_cancel=stop), cancel_compute)
        remote_call = time.monotonic() - remote_started
        telemetry["stage"] = "verify"
        payload = _parsed_payload(result.stdout)
        if reservation_id is None and result.returncode and (payload is None or result.returncode not in (0, 1)):
            # SSH can disappear while the Windows process keeps running. Ask
            # the identity-checked cancellation endpoint before reporting a
            # plain transport failure.
            cancel_compute()
        if payload is None:
            payload = _worker_payload(result, tag=tag, attempt=attempt, host_id=host.id)
        memory_error = _memory_error_message(payload)
        if memory_error and payload.get("ok") is False and result.returncode == 1:
            raise WorkerMemoryError(memory_error, payload.get("kind", "out_of_memory"))
        if payload.get("ok") is not True or result.returncode:
            raise RuntimeError(str(payload.get("error") or "Windows 工作站回測執行失敗")[:500])
        run_id = payload.get("run_id")
        actual_context = payload.get("worker_context")
        try:
            actual_identity = timeout_policy.context_identity(host.id, actual_context)
        except Exception:
            actual_identity = None
        actual_info = actual_context if isinstance(actual_context, dict) else {}
        telemetry["identity_match"] = (actual_identity is not None and actual_identity == identity
                                        and actual_info.get("resource_applied") is True)
        telemetry["details"]["admission_status"] = "admitted" if actual_info.get("resource_applied") else "unknown"
        if (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id)
                or ".." in run_id):
            raise ValueError("Windows worker 回傳的 run_id 格式不正確")
        if not run_id.endswith("_" + tag):
            raise ValueError("遠端回測編號與本次工作標記不符")
        runs_root = Path(app.runs_dir)
        runs_root.mkdir(parents=True, exist_ok=True)
        staged = Path(tempfile.mkdtemp(prefix=".remote-transfer-", dir=runs_root))
        archive = staged / "result.zip"
        telemetry["stage"] = "download"
        transfer.start_result_download()
        telemetry["details"]["result_download_state"] = "unknown"
        telemetry["details"].update(transfer.snapshot())
        try:
            try:
                download_attempts = []
                download_result_with_retry(host, f"{remote_home_relative}/result.zip", archive,
                                           timeout=3600, cancel_event=cancel_event,
                                           label="遠端產物下載", attempts_out=download_attempts)
                transfer.record_result_download(archive.stat().st_size)
                telemetry["details"].update(transfer.snapshot())
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
                raise RuntimeError(f"遠端回測產物下載失敗：{type(exc).__name__}") from None
            finally:
                telemetry["details"]["result_download_attempts"] = len(download_attempts)
            with zipfile.ZipFile(archive) as zf:
                for info in zf.infolist():
                    name = Path(info.filename)
                    if name.is_absolute() or not name.parts or name.parts[0] != run_id or ".." in name.parts or "\\" in info.filename:
                        raise ValueError("回測產物含有不安全路徑")
                zf.extractall(staged)
            telemetry["stage"] = "verify"
            artifact = staged / run_id
            required = ("params.json", "summary.json", "trades.json", "rejects.json")
            if not artifact.is_dir() or any(not (artifact / f).is_file() for f in required):
                raise ValueError("遠端回測產物缺少必要檔案")
            params = json.loads((artifact / "params.json").read_text(encoding="utf-8"))
            summary = json.loads((artifact / "summary.json").read_text(encoding="utf-8"))
            mismatch = backtest_overrides_mismatch(params, request)
            if mismatch:
                raise ValueError(f"遠端回測產物成本不符：{mismatch}")
            if not isinstance(summary, dict):
                raise ValueError("遠端回測產物 summary 格式不正確")
            actual_start = pd.Timestamp(params.get("start"))
            actual_end = pd.Timestamp(params.get("end"))
            freeze = json.loads((code_dir / "凍結.json").read_text(encoding="utf-8"))
            frozen_cur = freeze.get("current") or {}
            expected_hashes = {"sheet_sha256": frozen_cur.get("sheet_sha256"),
                               "code_sha256": frozen_cur.get("code_sha256")}
            recorded_freeze = params.get("strategy_freeze") or {}
            if (params.get("run_id") != run_id or params.get("strategy_key") != strategy
                    or params.get("symbol") != symbol or params.get("timeframe") != request.get("tf")
                    or actual_start != start or actual_end != end
                    or params.get("tag") != tag or params.get("segment") is not None
                    or params.get("strategy_params") != expected_strategy_params
                    or recorded_freeze.get("version") != frozen_cur.get("version")
                    or recorded_freeze.get("sheet_sha256") != expected_hashes["sheet_sha256"]
                    or recorded_freeze.get("code_sha256") != expected_hashes["code_sha256"]):
                raise ValueError("遠端回測產物與派發工作不符")
            n_decisions = summary.get("n_decisions")
            load_seconds, run_seconds = params.get("load_seconds"), params.get("run_seconds")
            try:
                telemetry_valid = (type(n_decisions) is int and n_decisions >= 0
                        and all(type(x) in (int, float) and __import__("math").isfinite(x) and x >= 0
                                for x in (load_seconds, run_seconds)))
            except (OverflowError, TypeError, ValueError):
                telemetry_valid = False
            if telemetry_valid:
                try:
                    compute_seconds = float(load_seconds + run_seconds)
                    if not __import__("math").isfinite(compute_seconds):
                        raise ValueError("nonfinite telemetry")
                    measured_launch = max(0.001, remote_call - compute_seconds)
                    estimated_rtt_ms = getattr(host, "estimated_rtt_ms", 0)
                    launch_seconds = max(0.001, measured_launch - estimated_rtt_ms / 1000)
                    telemetry.update(n_decisions=n_decisions, compute_seconds=compute_seconds,
                                     launch_seconds=launch_seconds)
                    telemetry["details"].update({"estimated_rtt_ms": estimated_rtt_ms,
                        "launch_rtt_subtracted": estimated_rtt_ms > 0,
                        "measured_launch_seconds": measured_launch})
                except (OverflowError, ValueError):
                    telemetry_valid = False
            if not telemetry_valid:
                telemetry.update(n_decisions=None, compute_seconds=None, launch_seconds=None)
            telemetry["stage"] = "promote"
            destination = runs_root / run_id
            if destination.exists():
                raise FileExistsError(f"本機已有相同回測編號 {run_id}")
            os.replace(artifact, destination)
        finally:
            shutil.rmtree(staged, ignore_errors=True)
        _clear_cancel_uncertain(tag, remote)
        telemetry["details"]["transfer_measurement"] = "complete"
        if decision.get("capped"):
            telemetry["error_kind"] = "predicted_over_cap"
        elif not telemetry.get("identity_match"):
            telemetry["identity_match"] = False
        decision["identity_match"] = telemetry.get("identity_match", False)
        return run_id
