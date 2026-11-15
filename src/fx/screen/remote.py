"""Stage and verify one screening RunSpec on a registered Windows workstation."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import uuid
import zipfile

import pandas as pd
import yaml

from ..data import config
from ..shadow.hosts import Host, load_hosts
from ..stratgen.freeze import FREEZE_NAME
from ..stratgen.sheet import CODE_NAME, SHEET_NAME
from ..web import market_cache, optimize_remote as transport
from .remote_worker import frozen_identity, json_bytes, validate_spec
from .runs import RunSpec


def assigned_host(worker: str) -> Host:
    host = load_hosts(config.settings()).get(worker)
    if host is None or not host.enabled:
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
        zf.writestr("config/settings.yaml", yaml.safe_dump({"segments": spec.segments}))
        zf.writestr("config/symbols.yaml", yaml.safe_dump({spec.symbol: spec.spec}))
        for source in sorted((config.ROOT / "src" / "fx").rglob("*.py")):
            zf.write(source, source.relative_to(config.ROOT).as_posix())
        for name in (SHEET_NAME, CODE_NAME, FREEZE_NAME):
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
            transport._clear_cancel_uncertain(tag)
        else:
            transport._record_cancel_uncertain(host, tag, remote, "cancel_confirmed_failed")
    except OSError:
        pass
    return confirmed


def _read_result(path: Path, payload: dict, manifest_sha: str) -> dict:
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
    return result


def run_remote(host: Host, spec: RunSpec, *, cancel_event: threading.Event) -> dict:
    """Return verified compact results for exactly the supplied RunSpec."""
    _check_cancelled(cancel_event)
    if not isinstance(host, Host) or assigned_host(host.id) != host:
        raise ValueError("遠端篩選工作站未啟用或未登記")
    settings = config.settings()
    warm, end = validate_spec(spec, settings["segments"], config.symbols())
    phase = "tune" if spec.cacheable else "validate"
    permitted = market_cache.permitted_window(spec.segments, phase,
                                              settings.get("backtest", {}).get("warmup_days", spec.warmup_days),
                                              warm=warm)
    freeze = frozen_identity(spec)
    initial_data = spec.data_fingerprint()
    request = {k: v for k, v in asdict(spec).items() if k not in {"code_dir", "data_dir", "label"}}
    tag, attempt = "screen-" + uuid.uuid4().hex[:12], uuid.uuid4().hex[:8]
    remote = f"jobs/{tag}-{attempt}"
    remote_relative = f"{host.remote_root}/{remote}"
    with tempfile.TemporaryDirectory(prefix="fx-screen-remote-") as tmp_dir:
        tmp = Path(tmp_dir)
        files = market_cache.market_objects(spec.data_dir, spec.symbol, warm, end, permitted, cancel_event)
        if not files:
            raise ValueError(f"本機沒有 {spec.symbol} 遠端篩選所需的 M1 數據")
        bundle = tmp / "input.zip"
        _make_bundle(bundle, spec)
        manifest = tmp / "manifest.json"
        manifest.write_bytes(json_bytes({"protocol": "screen-v1", "request": request, "freeze": freeze,
                                         "bundle_sha256": transport._hash_file(bundle),
                                         "data_files": [item.manifest_item() for item in files]}))
        manifest_sha = transport._hash_file(manifest)
        bootstrap = Path(transport.__file__).with_name("optimize_worker.py")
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
        client = market_cache.begin_use(host, remote, "screen", cancel_event)
        try:
            market_cache.prepare_workspace(host, remote, cancel_event, client=client)
            market_cache.stage_objects(host, remote, files, cancel_event, client=client)
            for path in (bundle, manifest, bootstrap):
                transport._upload(host, path, f"{remote_relative}/{path.name}", 300, cancel_event=cancel_event)
            start = (f"$ErrorActionPreference='Stop'; $wr={host.powershell_worker_root}; "
                     f"$p=Join-Path $wr '{workspace}'; $py=Join-Path $wr 'runtime\\python.exe'; "
                     "if (!(Test-Path -LiteralPath $py)) { throw 'Screen worker runtime is missing' }; "
                     "& $py (Join-Path $p 'optimize_worker.py') (Join-Path $p 'manifest.json') "
                     f"--screen-manifest-sha256 '{manifest_sha}'; exit $LASTEXITCODE")
            response = transport._ps(host, start, timeout=3600, check=False, cancel_event=cancel_event,
                                     on_cancel=stop_compute)
            payload = transport._parsed_payload(response.stdout)
            if payload is None:
                stop_compute()
                payload = transport._worker_payload(response, tag=tag, attempt=attempt, host_id=host.id)
            if payload.get("ok") is not True or response.returncode:
                raise RuntimeError(str(payload.get("error") or "Windows 工作站篩選失敗")[:500])
            if payload.get("manifest_sha256") != manifest_sha:
                raise ValueError("Windows 工作站篩選回覆與派發工作不符")
            if not isinstance(payload.get("result_sha256"), str) or not re.fullmatch("[0-9a-f]{64}", payload["result_sha256"]):
                raise ValueError("Windows 工作站篩選未回傳結果指紋")
            output = tmp / "result.json"
            download = host.download_command(f"{remote_relative}/result.json", output)
            try:
                received = transport._communicate_cancelable(download, timeout=120, cancel_event=cancel_event,
                                                               label="遠端篩選結果下載")
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f"Windows 工作站篩選結果下載失敗（{type(exc).__name__}）") from None
            if received.returncode:
                raise RuntimeError(f"Windows 工作站篩選結果下載失敗（返回碼 {received.returncode}）")
            result = _read_result(output, payload, manifest_sha)
            if spec.data_fingerprint() != initial_data or frozen_identity(spec) != freeze:
                raise ValueError("篩選期間本機行情資料或凍結版本已變更")
            _check_cancelled(cancel_event)
            return result
        finally:
            if remove_job:
                transport._remove_workspace(host, remote, keep_cancel_sentinel=cancel_requested)
                if client:
                    market_cache.end_use(host, remote)
