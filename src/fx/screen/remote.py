"""Stage and verify one screening RunSpec on a registered Windows workstation."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile

import pandas as pd
import yaml

from ..data import config
from ..shadow.hosts import Host, load_hosts, run_multiplexed
from ..stratgen.freeze import FREEZE_NAME
from ..stratgen.sheet import CODE_NAME, SHEET_NAME
from ..web import market_cache, optimize_remote as transport
from .. import remote_timeout as timeout_policy
from .remote_worker import (a9_required_years, frozen_identity, frozen_snapshot_bytes, json_bytes,
                            pinned_identity_unchanged, validate_spec)
from .runs import RunSpec


TIMING_PREFIX = "@screen-timing "
ADMISSION_PREFIX = "@screen-admission "


# Machine codes the worker sends with ``kind == "admission_refused"`` (see optimize_worker).
ADMISSION_REASONS = frozenset({"slot_busy", "physical_low", "commit_low", "memory_api_failed", "reserve_low"})
_REASON_TEXT = {
    "slot_busy": "工作站的計算名額正被其他任務佔用",
    "physical_low": "工作站可用實體記憶體不足",
    "commit_low": "工作站可提交記憶體不足",
    "memory_api_failed": "工作站記憶體指標無法讀取",
    "reserve_low": "工作站可用實體記憶體低於 8 GiB，或可提交記憶體低於 4 GiB",
}


class AdmissionRefused(RuntimeError):
    """The worker refused this run before its backtest started (memory reserve or compute slot)."""

    reason: str | None = None


def _refusal_text(detail) -> str | None:
    if not isinstance(detail, str):
        return None
    if detail == "Windows worker compute slot is busy":
        return "工作站的計算名額正被其他任務佔用"
    if detail.startswith("resource policy requires at least 8 GiB free physical and 4 GiB free commit"):
        return "工作站可用實體記憶體低於 8 GiB，或可提交記憶體低於 4 GiB"
    if detail.startswith("Windows 可提交記憶體"):
        found = re.search(r"剩餘 (\d+) MiB", detail)
        if found:
            return f"工作站可提交記憶體剩餘 {found.group(1)} MiB，需要至少 1024 MiB"
        return "工作站可提交記憶體無法讀取（需要至少 1024 MiB）"
    return None


def admission_code(payload: dict) -> str | None:
    """The worker's explicit pre-start refusal code, or None."""
    if (isinstance(payload, dict) and payload.get("ok") is False and payload.get("kind") == "admission_refused"
            and payload.get("reason") in ADMISSION_REASONS):
        return payload["reason"]
    return None


def admission_refusal(payload: dict) -> str | None:
    """Return a screening message when the worker refused the run before its compute started.

    Current workers say so explicitly (``kind == "admission_refused"`` plus a ``reason``
    code). Older workers reported every MemoryError as ``out_of_memory``; for them only the
    fixed admission texts are recognised (fallback), so a MemoryError raised by the
    backtest itself stays a real failure and is not requeued.
    """
    if not isinstance(payload, dict):
        return None
    code = admission_code(payload)
    if code is not None:
        return _refusal_text(payload.get("error")) or _REASON_TEXT[code]
    if payload.get("kind") != "out_of_memory":
        return None
    return _refusal_text(payload.get("error"))


def _tag_not_started(exc: BaseException, spec: RunSpec) -> None:
    """Mark ``exc`` as proof this spec's remote computation never started (controller-side, pre-launch)."""
    try:
        exc.remote_not_started = (spec.code, spec.sheet_sha256, spec.code_sha256)
    except (AttributeError, TypeError):
        pass


def not_started_identity(exc: BaseException) -> tuple[str, str, str] | None:
    value = getattr(exc, "remote_not_started", None)
    return value if isinstance(value, tuple) and len(value) == 3 else None


def _emit(prefix: str, value: dict) -> None:
    # Structured lines for the web queue; the CLI child streams stdout to the controller.
    print(prefix + json.dumps(value, ensure_ascii=False, separators=(",", ":")), flush=True)


class _Laps:
    """Consecutive wall-clock phases measured with the monotonic clock."""

    def __init__(self):
        self.phases: dict[str, float] = {}
        self._mark = time.monotonic()

    def lap(self, name: str) -> float:
        now = time.monotonic()
        elapsed = now - self._mark
        self._mark = now
        self.phases[name] = self.phases.get(name, 0.0) + elapsed
        return elapsed


def assigned_host(worker: str) -> Host:
    host = load_hosts(config.settings()).get(worker)
    if host is None or not host.enabled or not host.research_enabled:
        raise ValueError(f"篩選工作站 {worker!r} 未啟用或未登記")
    return host


@contextmanager
def cancellation():
    """Give the coordinator time to stop the owned Windows process on shutdown."""
    stop = threading.Event()
    if threading.current_thread() is not threading.main_thread():
        yield stop
        return
    previous = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, lambda *_: stop.set())
        yield stop
        _check_cancelled(stop)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _check_cancelled(stop):
    if stop.is_set():
        raise RuntimeError("篩選工作已取消")


def _make_bundle(bundle: Path, spec: RunSpec) -> None:
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("config/settings.yaml", yaml.safe_dump({
            "data_dir": "data",
            "segments": spec.segments,
            "screen_v2": {"remote_a9_enabled": spec.screen_authorization is not None},
        }))
        zf.writestr("config/symbols.yaml", yaml.safe_dump({spec.symbol: spec.spec}))
        if spec.screen_authorization is not None:
            zf.write(config.ROOT / "config" / "screen_v2.yaml", "config/screen_v2.yaml")
        freeze_path = Path(spec.code_dir) / FREEZE_NAME
        if freeze_path.is_symlink() or not freeze_path.is_file():
            raise ValueError("遠端篩選快照須使用一般檔案")
        frozen_bytes = frozen_snapshot_bytes(spec)
        freeze_record = json.loads(frozen_bytes)
        cot_binding = ((freeze_record.get("current") or {}).get("cot_binding")
                       if isinstance(freeze_record, dict) else None)
        if cot_binding is not None:
            from ..data.cot import CotStore
            snapshot_root = config.cot_data_dir()
            store = CotStore.from_manifest_sha(snapshot_root, cot_binding.get("cot_data_manifest_sha256"),
                                               release_time_policy=cot_binding.get("release_time_policy"))
            if store.manifest_sha256 != cot_binding.get("cot_data_manifest_sha256"):
                raise ValueError("遠端派工取消：本機 COT snapshot 與凍結來源授權 SHA 不符")
            from ..inbox import cot_eligibility
            load_manifest = cot_eligibility.load_manifest
            verify_source_binding = cot_eligibility.verify_source_binding
            eligibility = load_manifest(expected_sha256=cot_binding.get("eligibility_manifest_sha256"))
            eligibility_sha = eligibility.get("manifest_sha256")
            if not isinstance(eligibility_sha, str):
                raise ValueError("遠端派工取消：凍結的 COT 資格索引缺少 SHA")
            eligibility_bytes = json.dumps(eligibility, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":"), allow_nan=False).encode("utf-8")
            if hashlib.sha256(json.dumps({k: v for k, v in eligibility.items()
                    if k != "manifest_sha256"}, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest() != eligibility_sha:
                raise ValueError("遠端派工取消：凍結的 COT 資格索引 SHA 核驗失敗")
            registry = config.CONFIG_DIR / "cot" / "eligibility-registry.json"
            if registry.is_symlink() or not registry.is_file():
                raise ValueError("遠端派工取消：缺少 tracked COT eligibility registry")
            if eligibility_sha not in cot_eligibility.reviewed_eligibility_manifest_sha256s():
                raise ValueError("遠端派工取消：凍結的 COT 資格 SHA 不在 reviewed registry")
            zf.write(registry, "config/cot/eligibility-registry.json")
            zf.writestr(f"config/cot/eligibility-history/{eligibility_sha}.json", eligibility_bytes)
            state_path = Path(spec.code_dir) / "流程狀態.json"
            if state_path.is_symlink() or not state_path.is_file() or not verify_source_binding(
                    Path(spec.code_dir), cot_binding):
                raise ValueError("遠端派工取消：收件原件與凍結 COT 綁定無法核實")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            capture = state.get("source_capture") or {}
            archive_receipt = capture.get("archive")
            from ..inbox.ingest import SourceArchive
            raw_source = SourceArchive(config.data_dir() / "source_archive").verify(archive_receipt)
            zf.write(state_path, f"strategies/{spec.code}/流程狀態.json")
            zf.writestr(f"data/source_archive/{archive_receipt['archive_ref']}", raw_source)
        for source in sorted((config.ROOT / "src" / "fx").rglob("*.py")):
            zf.write(source, source.relative_to(config.ROOT).as_posix())
        zf.writestr(f"strategies/{spec.code}/{FREEZE_NAME}", frozen_bytes)
        for name in (SHEET_NAME, CODE_NAME):
            source = Path(spec.code_dir) / name
            if source.is_symlink() or not source.is_file():
                raise ValueError("遠端篩選快照須使用一般檔案")
            zf.write(source, f"strategies/{spec.code}/{name}")


def _cancel_compute(host: Host, tag: str, remote: str) -> bool:
    try:
        transport._record_cancel_uncertain(host, tag, remote, "cancel_in_progress")
    except OSError:
        pass
    confirmed = transport._cancel_remote(host, remote, host.worker_path(f"{remote}/manifest.json"),
                                         host.worker_path("runtime/python.exe"), prevent_start=True)
    try:
        if confirmed:
            transport._clear_cancel_uncertain(tag, remote)
        else:
            transport._record_cancel_uncertain(host, tag, remote, "cancel_confirmed_failed")
    except OSError:
        pass
    return confirmed


def _read_result(path: Path, payload: dict, manifest_sha: str, *, spec: RunSpec | None = None) -> dict:
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != payload.get("result_sha256"):
        raise ValueError("Windows 工作站篩選結果指紋不符")
    envelope = json.loads(body)
    if envelope.get("manifest_sha256") != manifest_sha:
        raise ValueError("Windows 工作站篩選結果與派發工作不符")
    result = envelope["result"]
    for key in ("n_rejects", "n_decisions"):
        if type(result.get(key)) is not int or result[key] < 0:
            raise ValueError("Windows 工作站篩選結果計數無效")
    if type(result.get("seconds")) not in (int, float) or not math.isfinite(result["seconds"]) or result["seconds"] < 0:
        raise ValueError("Windows 工作站篩選結果耗時無效")
    trades = result.get("trades")
    if not isinstance(trades, list):
        raise ValueError("Windows 工作站篩選結果缺少交易資料")
    for trade in trades:
        for key in ("lots", "size_factor", "pnl_pips", "pnl_usd"):
            if type(trade.get(key)) not in (int, float) or not math.isfinite(trade[key]):
                raise ValueError("Windows 工作站篩選結果交易欄位無效")
        if type(trade.get("n_partials")) is not int or trade["n_partials"] < 0:
            raise ValueError("Windows 工作站篩選結果分批次數無效")
        if trade.get("direction") not in ("long", "short") or not isinstance(trade.get("exit_reason"), str):
            raise ValueError("Windows 工作站篩選結果交易方向或出場原因無效")
        if any(pd.isna(pd.Timestamp(trade.get(key))) for key in ("entry_time", "exit_time")):
            raise ValueError("Windows 工作站篩選結果交易時間無效")
    if spec is not None and spec.audit_full_trades:
        from collections import Counter
        from .audit import canonical_json_bytes, validate_trade_audit
        audit = validate_trade_audit(result.get("trade_audit"))
        full = audit["canonical_trades"]
        if len(full) != len(trades):
            raise ValueError("Windows 工作站完整交易證據筆數與篩選結果不符")

        def projection(row):
            return {"entry_time": pd.Timestamp(row["entry_time"]).tz_convert("UTC").isoformat(),
                    "exit_time": pd.Timestamp(row["exit_time"]).tz_convert("UTC").isoformat(),
                    "direction": row["direction"], "lots": float(row["lots"]),
                    "size_factor": float(row.get("size_factor", 1.0)),
                    "pnl_pips": float(row["pnl_pips"]), "pnl_usd": float(row["pnl_usd"]),
                    "n_partials": len(row.get("partial_exits") or ()),
                    "exit_reason": row["exit_reason"]}

        compact = [projection(row) for row in full]
        if (Counter(canonical_json_bytes(row) for row in compact)
                != Counter(canonical_json_bytes(row) for row in trades)):
            raise ValueError("Windows 工作站完整交易證據與篩選結果不一致")
    elif "trade_audit" in result:
        raise ValueError("Windows 工作站非驗收工作不應回傳完整交易證據")
    if spec is not None:
        try:
            frozen = json.loads((Path(spec.code_dir) / FREEZE_NAME).read_text(encoding="utf-8"))
            binding = (frozen.get("current") or {}).get("cot_binding")
        except (OSError, ValueError, TypeError):
            binding = None
        cot_evidence = result.get("cot_evidence")
        if binding is None:
            if cot_evidence is not None:
                raise ValueError("Windows 工作站回傳了凍結未授權的 COT 使用資料")
        else:
            from ..data.cot_context import validate_cot_evidence
            if not validate_cot_evidence(cot_evidence, binding):
                raise ValueError("Windows 工作站 COT 逐決策證據無效或與凍結契約不符")
    return result


def run_remote(host: Host, spec: RunSpec, *, cancel_event: threading.Event) -> dict:
    """Return verified compact results for exactly the supplied RunSpec."""
    laps = _Laps()
    telemetry = {"run_id": uuid.uuid4().hex, "decision": {"timeout_seconds": 3600, "reason": "preflight_failed"},
                 "status": "failed", "stage": "prepare", "error_kind": "failed",
                 "details": {"transfer_measurement": "unavailable_before_market_manifest"}}
    # ``launched`` turns True immediately before the only command that can start the worker.
    # Only a failure strictly before that point proves the remote computation never started;
    # nothing the worker replies after launch counts (strategy code shares its process and
    # could forge the reply), not even an explicit pre-start refusal code.
    proof = {"launched": False}
    try:
        result = _run_remote(host, spec, cancel_event, laps, proof, telemetry)
        telemetry["status"] = "success"
        telemetry["error_kind"] = "predicted_over_cap" if telemetry["decision"].get("capped") else None
        telemetry["stage"] = "complete"
        return result
    except BaseException as exc:
        if isinstance(exc, AdmissionRefused):
            telemetry["error_kind"] = "admission_refused"
        elif isinstance(exc, transport.RemoteUploadError):
            telemetry["error_kind"] = "scp_upload_failure"
            telemetry["details"].update(artifact_upload_failure=exc.failure_kind,
                                        artifact_upload_returncode=exc.returncode)
        elif isinstance(exc, transport.RemoteUploadTimeout):
            telemetry["error_kind"] = "scp_upload_timeout"
            telemetry["details"].update(artifact_upload_failure="transfer_timeout")
        elif cancel_event.is_set():
            telemetry["error_kind"] = "cancelled"
        elif isinstance(exc, (transport.RemoteSSHTimeout, subprocess.TimeoutExpired, TimeoutError)):
            telemetry["error_kind"] = "ssh_timeout"
        elif isinstance(exc, MemoryError):
            telemetry["error_kind"] = "memory_error"
        if telemetry["status"] != "success" and telemetry["error_kind"] != "predicted_over_cap":
            telemetry["status"] = telemetry["error_kind"]
        if not proof["launched"]:
            _tag_not_started(exc, spec)
        raise
    finally:
        laps.lap("remote_cleanup")
        d = telemetry.get("decision") or {"timeout_seconds": 3600, "reason": "identity_missing"}
        try:
            timeout_policy.append_run(timeout_policy.telemetry_path(config.ROOT),
                run_id=telemetry["run_id"], identity=telemetry.get("identity"), workload=telemetry.get("workload"),
                decision=d, status=telemetry.get("status", "failed"), stage=telemetry.get("stage", "prepare"),
                n_decisions=telemetry.get("n_decisions"), compute_seconds=telemetry.get("compute_seconds"),
                launch_seconds=telemetry.get("launch_seconds"), error_kind=telemetry.get("error_kind"),
                details=telemetry.get("details"), cleanup_failed=telemetry.get("cleanup_failed", False),
                approval_id=telemetry.get("approval_id"))
        except Exception:
            pass
        _emit(TIMING_PREFIX, {"phases": {k: round(v, 3) for k, v in laps.phases.items()}})


def _end_use(host: Host, remote: str) -> None:
    # The verified result (or the original error) wins over a lease that could not be
    # released; the workstation's stale-lease sweep removes the lease later.
    try:
        market_cache.end_use(host, remote)
    except Exception as exc:  # noqa: BLE001 - cleanup must never replace the outcome
        detail = str(exc)[:200] or type(exc).__name__
        print(f"警告：工作站 {host.id} 的任務租約未能解除（{detail}）；"
              "不影響本次結果，工作站會稍後自動清理過期租約", flush=True)


def _assigned_files(spec, settings, warm, end, stop):
    days = settings.get("backtest", {}).get("warmup_days", spec.warmup_days)
    policy = market_cache.MarketWindows.from_segments(settings["segments"], days)
    files = policy.assigned(spec.data_dir, spec.symbol, warm, end, stop)
    if spec.screen_authorization is not None:
        missing_years = sorted(a9_required_years(spec) - {item.year for item in files})
        if missing_years:
            raise ValueError(f"A9 本機缺少 A 類第一批區間的正式行情年度：{missing_years}")
    if not files:
        raise ValueError(f"本機沒有 {spec.symbol} 遠端篩選所需的 M1 數據")
    return files


def preflight_validation(worker, specs):
    """Verify only the approved candidates' exact files before reserving gate 5."""
    if not specs:
        return
    host = assigned_host(worker)
    settings = config.settings()
    files = []
    with cancellation() as stop:
        for spec in specs:
            if spec.cacheable or spec.screen_authorization is not None:
                raise ValueError("工作站驗證預檢須使用已獲准的驗證區間")
            warm, end = validate_spec(spec, settings["segments"], config.symbols())
            files.extend(_assigned_files(spec, settings, warm, end, stop))
        market_cache.require_cached(host, files, stop)


def _run_remote(host: Host, spec: RunSpec, cancel_event: threading.Event, laps: _Laps, proof: dict,
                telemetry: dict) -> dict:
    _check_cancelled(cancel_event)
    if not isinstance(host, Host) or assigned_host(host.id) != host:
        raise ValueError("遠端篩選工作站未啟用或未登記")
    settings = config.settings()
    a9 = spec.screen_authorization is not None
    if spec.audit_artifact_path is not None and not spec.audit_full_trades:
        raise ValueError("只有完整逐筆驗收工作可保存遠端 envelope")
    if a9:
        warm, end = validate_spec(spec, settings["segments"], config.symbols(),
                                  a9_enabled=(settings.get("screen_v2") or {}).get("remote_a9_enabled") is True)
    else:
        warm, end = validate_spec(spec, settings["segments"], config.symbols())
    if a9 and not host.market_cache_only:
        raise ValueError("A9 只允許市場快取唯讀工作站，禁止上傳 M1")
    freeze = frozen_identity(spec)
    initial_data = spec.data_fingerprint()
    request = {k: v for k, v in asdict(spec).items()
               if k not in {"code_dir", "data_dir", "label", "audit_artifact_path"}}
    tag, attempt = "screen-" + uuid.uuid4().hex[:12], uuid.uuid4().hex[:8]
    remote = f"jobs/{tag}-{attempt}"
    remote_relative = f"{host.remote_root}/{remote}"
    laps.lap("remote_prepare")
    with tempfile.TemporaryDirectory(prefix="fx-screen-remote-") as tmp_dir:
        tmp = Path(tmp_dir)
        files = _assigned_files(spec, settings, warm, end, cancel_event)
        transfer = market_cache.PayloadTransferAccounting(files)
        estimated_rtt_ms = getattr(host, "estimated_rtt_ms", 0)

        def record_staged(item, cache_hit):
            transfer.record_data(item, cache_hit)
            telemetry["details"].update(transfer.snapshot())

        telemetry["details"].update({"worker_id": host.id, "strategy_key": spec.code,
                                    "transfer_measurement": "partial_until_dispatch_complete",
                                    "estimated_rtt_ms": estimated_rtt_ms,
                                    **transfer.snapshot()})
        bundle = tmp / "input.zip"
        _make_bundle(bundle, spec)
        manifest = tmp / "manifest.json"
        manifest.write_bytes(json_bytes({"protocol": "screen-v1", "request": request, "freeze": freeze,
                                         "bundle_sha256": transport._hash_file(bundle),
                                         "data_files": [item.manifest_item() for item in files]}))
        manifest_sha = transport._hash_file(manifest)
        bootstrap = Path(transport.__file__).with_name("optimize_worker.py")
        artifact_paths = (bundle, manifest, bootstrap)
        workspace = remote.replace("/", "\\")
        remove_job = True
        cancel_requested = False

        def stop_compute():
            nonlocal remove_job, cancel_requested
            cancel_requested = True
            remove_job = False
            remove_job = _cancel_compute(host, tag, remote)
            return remove_job

        _check_cancelled(cancel_event)
        laps.lap("remote_pack")
        client = market_cache.begin_use(host, remote, "screen", cancel_event)
        try:
            market_cache.prepare_workspace(host, remote, cancel_event, client=client)
            market_cache.stage_objects(host, remote, files, cancel_event, progress=record_staged,
                                       client=client, cache_only=True)
            transfer.plan_artifact_uploads(artifact_paths)
            telemetry["details"].update(transfer.snapshot())
            artifact_state = {}
            for path in artifact_paths:
                transport.upload_research_artifact(
                    host, path, f"{remote_relative}/{path.name}", 300,
                    cancel_event=cancel_event, transfer=transfer,
                    telemetry_details=telemetry["details"], mux=True,
                    artifact_state=artifact_state)
            telemetry["stage"] = "preflight"
            try:
                context = transport._worker_context(host, remote)
            except Exception:
                context = None
            identity, workload, layout_hash = None, None, None
            decision = {"timeout_seconds": 3600, "reason": "preparation_failed",
                        "estimated_rtt_ms": estimated_rtt_ms}
            try:
                identity = timeout_policy.context_identity(host.id, context)
                workload = timeout_policy.fingerprint({"request": request,
                    "freeze": freeze, "data_files": [item.manifest_item() for item in files],
                    "data_layout": "m1/<symbol>/<year>.parquet", "local_data_path": str(Path(spec.data_dir).resolve()),
                    "bundle_entries": timeout_policy.zip_fingerprint(bundle)})
                store = timeout_policy.telemetry_path(config.ROOT)
                expected_decisions = timeout_policy.estimated_decisions(store, identity, workload)
                decision = timeout_policy.decide(store, identity, workload, expected_decisions,
                                                 estimated_rtt_ms=estimated_rtt_ms)
                layout_hash = timeout_policy.fingerprint({"data_files": [item.manifest_item() for item in files],
                    "remote_data_path": context.get("data_path") if context else None,
                    "cache_path": context.get("cache_path") if context else None})
            except Exception as exc:
                identity = workload = None
                decision = {"timeout_seconds": 3600, "reason": "preparation_failed",
                            "estimated_rtt_ms": estimated_rtt_ms}
                print(f"遠端逾時校準不可用，使用 3600 秒預設值（{type(exc).__name__}）", flush=True)
            context_info = context if isinstance(context, dict) else {}
            telemetry.update(identity=identity, workload=workload, decision=decision, stage="worker",
                details={"worker_id": host.id, "strategy_key": spec.code,
                         "strategy_sha256": freeze.get("code_sha256"), "freeze_sha256": freeze.get("freeze_sha256"),
                         "timeframe": spec.timeframe, "start": spec.start, "end": spec.end,
                         "estimated_rtt_ms": estimated_rtt_ms,
                         "resource_policy": context_info.get("resource_policy"),
                         "data_layout_sha256": layout_hash, **transfer.snapshot()})
            start = (f"$ErrorActionPreference='Stop'; $wr={host.powershell_worker_root}; "
                     f"$p=Join-Path $wr '{workspace}'; $py=Join-Path $wr 'runtime\\python.exe'; "
                     "if (!(Test-Path -LiteralPath $py)) { throw 'Screen worker runtime is missing' }; "
                     "& $py (Join-Path $p 'optimize_worker.py') (Join-Path $p 'manifest.json') "
                     f"--screen-manifest-sha256 '{manifest_sha}'; exit $LASTEXITCODE")
            laps.lap("remote_upload")
            _check_cancelled(cancel_event)
            decision = timeout_policy.consume_approval(timeout_policy.telemetry_path(config.ROOT),
                                                       identity, workload, telemetry["run_id"], decision)
            telemetry["decision"] = decision
            telemetry["approval_id"] = decision.get("approval_id")
            proof["launched"] = True
            # The long computation keeps its own, unmultiplexed connection.
            reservation_id = os.environ.get("FX_RESEARCH_SCREEN_JOB")
            response = transport.run_owned_compute(host, tag, remote, reservation_id, lambda stop: transport._ps(
                host, start, timeout=decision["timeout_seconds"], check=False, cancel_event=cancel_event,
                on_cancel=stop), stop_compute)
            remote_call = laps.lap("remote_launch")
            payload = transport._parsed_payload(response.stdout)
            if payload is None:
                if reservation_id is None:
                    stop_compute()
                payload = transport._worker_payload(response, tag=tag, attempt=attempt, host_id=host.id)
            refused = admission_refusal(payload)
            if refused:
                # The queue may requeue this (it still checks the gate-5 marker), but a reply
                # received after launch is never proof the computation did not start.
                _emit(ADMISSION_PREFIX, {"worker": host.id, "reason": refused})
                error = AdmissionRefused(f"工作站 {host.id} 拒絕開始篩選：{refused}")
                error.reason = admission_code(payload)
                raise error
            if payload.get("ok") is not True or response.returncode:
                if payload.get("kind") == "out_of_memory":
                    telemetry["error_kind"] = "memory_error"
                raise RuntimeError(str(payload.get("error") or "Windows 工作站篩選失敗")[:500])
            if payload.get("manifest_sha256") != manifest_sha:
                raise ValueError("Windows 工作站篩選回覆與派發工作不符")
            if not isinstance(payload.get("result_sha256"), str) or not re.fullmatch("[0-9a-f]{64}", payload["result_sha256"]):
                raise ValueError("Windows 工作站篩選未回傳結果指紋")
            output = tmp / "result.json"
            laps.lap("remote_verify")
            telemetry["stage"] = "download"
            transfer.start_result_download()
            telemetry["details"]["result_download_state"] = "unknown"
            telemetry["details"].update(transfer.snapshot())
            try:
                download_attempts = []
                try:
                    transport.download_result_with_retry(
                        host, f"{remote_relative}/result.json", output, timeout=120,
                        cancel_event=cancel_event, label="遠端篩選結果下載",
                        attempts_out=download_attempts)
                finally:
                    telemetry["details"]["result_download_attempts"] = len(download_attempts)
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f"Windows 工作站篩選結果下載失敗（{type(exc).__name__}）") from None
            transfer.record_result_download(output.stat().st_size)
            telemetry["details"].update(transfer.snapshot())
            laps.lap("remote_download")
            telemetry["stage"] = "verify"
            result = (_read_result(output, payload, manifest_sha, spec=spec)
                      if spec.audit_full_trades else _read_result(output, payload, manifest_sha))
            raw_envelope = output.read_bytes() if spec.audit_full_trades else None
            if a9 or spec.audit_full_trades:
                if transfer.data_bytes_uploaded or transfer.data_objects_uploaded:
                    if a9:
                        raise RuntimeError("A9 市場快取唯讀派工發現 M1 上傳記錄")
                result_sha256 = hashlib.sha256(raw_envelope).hexdigest() if raw_envelope is not None else None
                result = {**result, "remote_evidence": {
                    "worker_id": host.id,
                    "market_cache_only": bool(host.market_cache_only),
                    "market_files": [{"symbol": item.symbol, "year": item.year,
                                      "sha256": item.sha256, "source_sha256": item.source_sha256}
                                     for item in files],
                    "m1_bytes_uploaded": transfer.data_bytes_uploaded,
                    "m1_objects_uploaded": transfer.data_objects_uploaded,
                    "artifact_bytes_uploaded": transfer.artifact_bytes_uploaded,
                    "source": "coordinator_transport_accounting",
                    **({"manifest_sha256": manifest_sha, "result_sha256": payload["result_sha256"],
                        "raw_envelope_sha256": result_sha256, "raw_envelope_bytes": len(raw_envelope)}
                       if raw_envelope is not None else {}),
                }}
            telemetry["details"]["transfer_measurement"] = "complete"
            # Split the blocking remote call into the worker-reported compute time and the rest
            # (SSH launch, interpreter start, staging checks); no extra round trip is made.
            compute = min(float(result["seconds"]), remote_call)
            gross_launch = max(0.001, remote_call - compute)
            launch_for_estimate = max(0.001, gross_launch - estimated_rtt_ms / 1000)
            laps.phases["remote_launch"] -= compute
            laps.phases["remote_compute"] = laps.phases.get("remote_compute", 0.0) + compute
            telemetry.update(compute_seconds=compute, launch_seconds=launch_for_estimate)
            telemetry["details"].update({"estimated_rtt_ms": estimated_rtt_ms,
                                         "launch_rtt_subtracted": estimated_rtt_ms > 0,
                                         "measured_launch_seconds": gross_launch})
            # Compare with the identity pinned at submission; never rerun the environment-
            # dependent qualification evidence after the (single-use) segment was computed.
            if spec.data_fingerprint() != initial_data or not pinned_identity_unchanged(spec, freeze):
                raise ValueError("篩選期間本機行情資料或凍結版本已變更")
            _check_cancelled(cancel_event)
            if spec.audit_artifact_path is not None:
                audit_path = Path(spec.audit_artifact_path)
                with audit_path.open("xb") as stream:
                    stream.write(raw_envelope)
            actual_context = payload.get("worker_context")
            try:
                actual_identity = timeout_policy.context_identity(host.id, actual_context)
            except Exception:
                actual_identity = None
            actual_info = actual_context if isinstance(actual_context, dict) else {}
            identity_match = (identity is not None and actual_identity == identity
                              and actual_info.get("resource_applied") is True)
            telemetry["identity_match"] = identity_match
            telemetry["details"]["admission_status"] = "admitted" if actual_info.get("resource_applied") else "unknown"
            telemetry.update(n_decisions=result["n_decisions"], compute_seconds=compute,
                             launch_seconds=max(0.001, remote_call - compute), stage="verified")
            decision["identity_match"] = identity_match
            laps.lap("remote_verify")
            return result
        finally:
            if remove_job:
                active_exception = sys.exc_info()[0] is not None
                try:
                    transport._remove_workspace(host, remote, keep_cancel_sentinel=cancel_requested)
                    if client:
                        _end_use(host, remote)
                except Exception as exc:
                    if active_exception:
                        telemetry["cleanup_failed"] = True
                        print(f"遠端工作清理失敗（{type(exc).__name__}），保留原始結果", flush=True)
                    else:
                        telemetry["stage"] = "cleanup"
                        raise
