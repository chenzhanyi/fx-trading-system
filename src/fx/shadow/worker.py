"""Portable JSONL worker for replaying a frozen shadow strategy.

The process handles one pipeline session. Requests and responses are one JSON
object per line; all diagnostics go to stderr so stdout remains machine-readable.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import platform
import re
import socket
import sys
import tempfile
from pathlib import Path

from .resources import ComputeSlot, configure_worker, check_capacity_if_enabled, diagnostics, load_policy

_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_WORKER_ROOT_RE = re.compile(r"\.fx-shadow-worker(?:-[a-z0-9-]+)?")
_execution = None
_market = None
_name = None
_session_slot = None
_cot_binding = None
_cot_config = None


def _strict_loads(line: str):
    def invalid(value):
        raise ValueError(f"non-finite JSON number: {value}")
    return json.loads(line, parse_constant=invalid)


def _market_frame(rows):
    import pandas as pd
    from .execution import BAR_COLUMNS
    if not isinstance(rows, list):
        raise ValueError("market must be a list of rows")
    frame = pd.DataFrame(rows, columns=BAR_COLUMNS)
    if len(frame.columns) != len(BAR_COLUMNS):
        raise ValueError("market rows have invalid columns")
    for field in ("time", "recv_time"):
        frame[field] = pd.to_datetime(frame[field], utc=True).dt.as_unit("ns")
    return frame


def _counts(execution):
    return {kind: len(items) for kind, items in execution.ledgers().items()}


def _set_worker_cot_cache(binding):
    """Resolve COT only for a COT-bound request, under the trusted worker root."""
    if binding is None:
        return None
    import os
    root = Path.cwd().resolve()
    if not _WORKER_ROOT_RE.fullmatch(root.name):
        raise ValueError("COT worker must run from its private .fx-shadow-worker root")
    cache_root, cot_root = root / "cache", root / "cache" / "cot"
    if cache_root.is_symlink() or cot_root.is_symlink():
        raise ValueError("worker COT cache path must not be a symlink")
    os.environ["FX_COT_DATA_DIR"] = str(cot_root)
    return cot_root


def _cot_evidence(execution, binding, config=None):
    if binding is None:
        return None
    from ..data.cot_context import validate_cot_evidence
    evidence_fn = getattr(getattr(execution, "strategy", None), "cot_evidence", None)
    evidence = evidence_fn() if callable(evidence_fn) else None
    if evidence is None and getattr(execution, "n_decisions", 0) == 0:
        return None
    config = config or {}
    if not validate_cot_evidence(
            evidence, binding, require_live=binding.get("cot_live_feed_id") is not None,
            expected_live_manifest_sha256=config.get("cot_live_manifest_sha256"),
            expected_extension_manifest_sha256=config.get("cot_extension_manifest_sha256"),
            expected_composite_manifest_sha256=config.get("cot_composite_manifest_sha256")):
        raise ValueError("shadow COT evidence does not match frozen binding")
    return evidence


def _init(request):
    global _execution, _market, _name, _session_slot
    if _execution is not None:
        raise ValueError("this worker session is already initialized")
    configure_worker()
    _session_slot = ComputeSlot()
    _session_slot.__enter__()
    try:
        return _init_compute(request)
    except BaseException:
        _session_slot.__exit__(None, None, None)
        _session_slot = None
        raise


def _init_compute(request):
    global _execution, _market, _name, _cot_binding, _cot_config
    from ..stratgen.freeze import deps_sha256
    from ..strategies.loader import CODE_RE, load_class, open_live_cot_store
    from .execution import make_execution
    from .journal import encode
    config = request.get("config")
    if not isinstance(config, dict):
        raise ValueError("config must be an object")
    _set_worker_cot_cache(config.get("cot_binding"))
    name = config.get("id")
    if not isinstance(name, str) or not _ID_RE.fullmatch(name):
        raise ValueError("invalid pipeline name")
    if request.get("name", name) != name:
        raise ValueError("pipeline name does not match config id")
    strategy_name = config.get("strategy")
    if not isinstance(strategy_name, str) or not CODE_RE.fullmatch(strategy_name):
        raise ValueError("invalid strategy name")
    current_deps = deps_sha256()["combined"]
    if config.get("deps_sha256") != current_deps:
        raise ValueError("engine dependency digest does not match pipeline")
    encoded = request.get("strategy")
    if not isinstance(encoded, str):
        raise ValueError("strategy must be base64 text")
    try:
        strategy_bytes = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error):
        raise ValueError("strategy is not valid base64") from None
    if hashlib.sha256(strategy_bytes).hexdigest() != config.get("code_sha256"):
        raise ValueError("strategy digest does not match pipeline")

    with tempfile.TemporaryDirectory(prefix="fx-shadow-worker-") as work:
        code_dir = Path(work) / strategy_name
        code_dir.mkdir()
        (code_dir / "strategy.py").write_bytes(strategy_bytes)
        # Strategy code is user supplied; never let its prints corrupt protocol stdout.
        with contextlib.redirect_stdout(sys.stderr):
            binding = config.get("cot_binding")
            cot_store = (open_live_cot_store(binding, index_sha256=config.get("cot_live_manifest_sha256"),
                        extension_manifest_sha256=config.get("cot_extension_manifest_sha256"))
                         if binding is not None else None)
            strategy_class = load_class(code_dir, cot_binding=binding, cot_store=cot_store)
            execution = make_execution(config, strategy_class())
    market = _market_frame(request.get("market", []))
    if not market.empty:
        with contextlib.redirect_stdout(sys.stderr):
            if config.get("incremental_bars", False):
                execution.advance(market, replay=True)
            else:
                execution.advance(market)
    _execution, _market, _name = execution, market, name
    _cot_binding = config.get("cot_binding")
    _cot_config = config
    return {"execution": json.loads(encode(execution.snapshot())), "counts": _counts(execution),
            "cot_evidence": _cot_evidence(execution, _cot_binding, _cot_config),
            "ledger_sha256": {kind: hashlib.sha256(encode(rows).encode("utf-8")).hexdigest()
                              for kind, rows in execution.ledgers().items()}}


def _advance(request):
    configure_worker()
    check_capacity_if_enabled()
    return _advance_compute(request)


def _advance_compute(request):
    global _market
    import pandas as pd
    from .journal import encode
    if _execution is None:
        raise ValueError("worker session is not initialized")
    if request.get("name", _name) != _name:
        raise ValueError("pipeline name does not match initialized session")
    rows = request.get("market")
    appended = _market_frame(rows)
    if appended.empty:
        raise ValueError("advance requires at least one appended market row")
    previous = _counts(_execution)
    combined = pd.concat([_market, appended], ignore_index=True)
    with contextlib.redirect_stdout(sys.stderr):
        _execution.advance(combined)
    all_ledgers = _execution.ledgers()
    deltas = {kind: json.loads(encode(items[previous[kind]:])) for kind, items in all_ledgers.items()}
    _market = combined
    return {"execution": json.loads(encode(_execution.snapshot())), "counts": _counts(_execution),
            "cot_evidence": _cot_evidence(_execution, _cot_binding, _cot_config),
            "ledgers": deltas}


def dispatch(request):
    if not isinstance(request, dict):
        raise ValueError("request must be a JSON object")
    op = request.get("op")
    if op == "ping":
        client = None
        if sys.platform == "win32" and request.get("controller") is True:
            from .resources import runtime_root
            from ..workstation import heartbeat
            root = runtime_root()
            if (root / "FxWorker.exe").is_file():
                client = heartbeat(root)
        from .resources import admission, process_memory_limit_bytes, total_physical_bytes
        # Same verdict a computation start would reach; never takes the compute slot.
        verdict = admission()
        try:
            applied = configure_worker()
        except MemoryError as exc:
            exc.admission = verdict
            raise
        from ..stratgen.freeze import deps_sha256
        from ..edge.shadow_resources import observation
        sample = observation() if sys.platform == "win32" and request.get("controller") is True else None
        return {"placement": sample, "host": socket.gethostname(), "platform": platform.system(),
                "deps_sha256": deps_sha256()["combined"], "protocol": 1,
                "features": ["network_outage"],
                "resource_policy": "enabled" if applied else "disabled",
                "resource_limits_applied": applied,
                "resource_limits": diagnostics() if applied else None,
                "exclusive": (load_policy().get("exclusive", True) if applied else None),
                "client": client, "admission": verdict,
                "total_physical_bytes": total_physical_bytes(),
                "process_memory_limit_bytes": process_memory_limit_bytes()}
    if op == "init":
        return _init(request)
    if op == "advance":
        return _advance(request)
    raise ValueError(f"unknown operation: {op!r}")


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    for line in sys.stdin:
        try:
            request = _strict_loads(line)
            result = dispatch(request)
            response = {"ok": True, **result}
        except Exception as exc:
            response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if isinstance(getattr(exc, "admission", None), dict):
                response["admission"] = exc.admission
        try:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        except Exception as exc:
            # A non-serializable result must still produce a protocol error line.
            sys.stdout.write(json.dumps({"ok": False, "error": f"response serialization failed: {exc}"}) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
