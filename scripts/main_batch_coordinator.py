#!/usr/bin/env python3
"""Restartable coordinator for the registered main idea manifest."""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import selectors
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import main_batch_policy as _policy
import main_batch_reporting as _reporting
import main_batch_screening as _screening
import main_batch_shadow as _shadow


def _g(name):
    """Resolve the original coordinator global at each moved-function use."""
    return globals()[name]


BASE = "http://127.0.0.1:8801"
ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
FORMAL_ROOT = pathlib.Path("/Users/mac/Projects/外匯交易系統")
MANIFEST = ROOT / "docs/main-batch-manifest-2026-11-20.json"
STATE_DIR = FORMAL_ROOT / ".cache/main-batch-coordinator"
CHECKPOINT = STATE_DIR / "checkpoint.json"
PAUSE_FILE = STATE_DIR / "PAUSE"
REPORTS = FORMAL_ROOT / "reports" / "main-batches-20261120"
GLOBAL_COORDINATOR_LOCK = FORMAL_ROOT / ".cache/main-batch-coordinator/global-dispatch.lock"
NAMESPACE = "main"
COALESCED_COT_PARENTS = (
    (1, "cot-main-batch-001-7af9f629076f.json", "7af9f629076ffa4a88415cd0f191b9130ea122f256772f864e74b6cc760191f8"),
    (2, "cot-main-batch-002-c687dacfeb41.json", "c687dacfeb4110979b9e926624f95acfd895b943705004f333590b7cc2672026"),
    (3, "cot-main-batch-003-66ec7d72ca6f.json", "66ec7d72ca6fdc3114835443a544cabee5e1815086d21134a47322f9de0daab4"),
    (4, "cot-main-batch-004-942711fd0d7c.json", "942711fd0d7cd9beee663c38e32dd8feaeee788b2c06112b5b4a6a3b261fb44b"),
)
QUOTA_USED_STOP_PERCENT = 75  # retain 25% of the live weekly quota for development
GENERATION_CODEX_MODEL = "gpt-6.3-astra"
GENERATION_CODEX_EFFORT = "high"
POLL_SECONDS = 5
SHADOW_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
CASE_ANNOTATIONS = {
    "dRFLAWHhy1s:I01": {
        "type": "evidence_scope_note",
        "original_result_preserved": True,
        "note": ("原材料要求價格分布及 LuxAlgo；FX bar `volume` 欄不等於價位分布或該專有指標，"
                 "不可用單根 volume 代替這兩項要求。"),
    },
    "W3jXQlgGbBc:I01": {
        "type": "post_result_source_check",
        "original_result_preserved": True,
        "original_generation_reason": "未提供計算 VWAP 所需的逐根成交量",
        "readback_evidence": {
            "path": ".cache/chain-20261120/source-volume-ctx.json",
            "EURUSD": {"query": "ctx.bars(M5, 1)", "bar_open": "2017-01-02T01:15:00Z",
                       "bar_close": "2017-01-02T01:20:00Z", "source": "archive",
                       "volume": 11.619999885559082},
            "XAUUSD": {"query": "ctx.bars(M5, 1)", "bar_open": "2017-01-03T01:25:00Z",
                       "bar_close": "2017-01-03T01:30:00Z", "source": "archive",
                       "volume": 0.06383000034838915},
        },
        "note": ("API/回測資料確有來源標記為 archive 的 FX bar volume，故『完全沒有逐根 volume 欄』的說法不成立。"
                 "原材料指向股票早盤、Level 2 及成交價量/市場情緒；FX archive bar volume 不是股票成交量、"
                 "逐筆成交價量分布、Level 2 或情緒資料，不能據此滿足或代替那些要求。保留原 engine_gap/跳過結果，"
                 "不重跑該策略，也不將其改判為合格。"),
    },
}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def console_owner_active():
    """Return whether the in-process console currently owns batch lifecycle."""
    import fcntl
    path = STATE_DIR.parent / "main-batch-coordinator" / "console-owner.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
        return False


def _expected(response):
    return {"expected": response["expected"]} if "expected" in response else {}


managed_request = None  # Installed only in the research owner; standalone CLI keeps HTTP.


def json_request(route: str, body=None):
    if managed_request is not None:
        return managed_request(route, body)
    headers = {}
    data = None
    if body is not None:
        with urllib.request.urlopen(BASE + "/", timeout=10) as response:
            page = response.read().decode("utf-8")
        match = re.search(r'<meta name="fx-token" content="([^"]+)"', page)
        if not match:
            raise RuntimeError("Console token metadata is unavailable")
        headers = {"X-FX-Token": match.group(1), "Content-Type": "application/json"}
        data = json.dumps(body, ensure_ascii=False).encode()
    request = urllib.request.Request(BASE + route, data=data, headers=headers)
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                result = json.load(response)
                if isinstance(result, dict) and (result.get("generation_service") or {}).get("available") is False:
                    raise RuntimeError("生成與收件服務尚未就緒，請待狀態更新再繼續")
                return result
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:400]
            if body is None and exc.code >= 500:
                time.sleep(min(2 ** min(attempt, 6), 60))
                attempt += 1
                continue
            raise RuntimeError(f"{route} HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if body is None:
                time.sleep(min(2 ** min(attempt, 6), 60))
                attempt += 1
                continue
            raise RuntimeError(f"{route} request failed: {type(exc).__name__}") from None


def read_quota():
    """Read Codex app-server rate limits without writing a measurement file.

    2026-11-22：用戶核准改用 Claude Code · Sonnet（高思考深度）時，Codex 額度與本批無關；
    回傳明確標記 provider=claude、untracked=True（不偽造用量數字），由 quota_has_capacity 放行。
    """
    try:
        if _approved_agent(json_request("/api/gen")) == "claude-sonnet-high":
            return {"provider": "claude", "untracked": True}
    except Exception:  # noqa: BLE001 - 讀不到生成設定就照舊查 Codex
        pass
    try:
        proc = subprocess.Popen(["codex", "app-server", "--stdio"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)

            def call(req_id, method, params):
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id,
                                             "method": method, "params": params}) + "\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 18
                while time.monotonic() < deadline:
                    ready = selector.select(deadline - time.monotonic())
                    if not ready:
                        break
                    message = json.loads(proc.stdout.readline())
                    if message.get("id") == req_id:
                        if "error" in message:
                            raise RuntimeError("Codex rate-limit read returned an error")
                        return message["result"]
                raise TimeoutError("Codex rate-limit read timed out")

            call(1, "initialize", {"clientInfo": {"name": "fx-batch-preflight", "version": "1"},
                                    "capabilities": {}})
            proc.stdin.write('{"jsonrpc":"2.0","method":"initialized"}\n')
            proc.stdin.flush()
            result = call(2, "account/rateLimits/read", {})
            limits = result.get("rateLimits") or {}
            windows = [limits.get(name) for name in ("primary", "secondary") if limits.get(name)]
            if not windows or not all(type(w.get("usedPercent")) in (int, float) for w in windows):
                return None
            return {"verified_at_utc": now(), "used_percent": max(w["usedPercent"] for w in windows),
                    "remaining_percent": min(100 - w["usedPercent"] for w in windows),
                    "reset_at_epoch": max((w.get("resetsAt") or 0) for w in windows),
                    "rate_limit_reached_type": limits.get("rateLimitReachedType"),
                    "window_duration_mins": [w.get("windowDurationMins") for w in windows]}
    except Exception:
        # External quota reads are occasionally slow or unavailable. Unknown is
        # never capacity; callers keep waiting and do not start new work.
        return None
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        except Exception:
            # Cleanup failure must not abort the coordinator's fail-closed wait.
            pass


def load_manifest():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    stated = data.pop("manifest_sha256", None)
    actual = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()
    data["manifest_sha256"] = stated
    if stated != actual:
        raise RuntimeError("Manifest hash mismatch")
    return data


def configure_namespace(namespace, manifest_path=None):
    """Select an isolated immutable manifest namespace without touching main state."""
    global MANIFEST, STATE_DIR, CHECKPOINT, PAUSE_FILE, REPORTS, NAMESPACE
    if namespace == "main":
        if manifest_path is not None and pathlib.Path(manifest_path).resolve() != (ROOT / "docs/main-batch-manifest-2026-11-20.json").resolve():
            raise RuntimeError("the registered main manifest path is fixed")
        MANIFEST = ROOT / "docs/main-batch-manifest-2026-11-20.json"
        STATE_DIR = FORMAL_ROOT / ".cache/main-batch-coordinator"
        CHECKPOINT = STATE_DIR / "checkpoint.json"
        PAUSE_FILE = STATE_DIR / "PAUSE"
        REPORTS = FORMAL_ROOT / "reports" / "main-batches-20261120"
        NAMESPACE = "main"
        return
    if not re.fullmatch(r"cot-main-[0-9]{3}-[0-9a-f]{12}", namespace or ""):
        raise RuntimeError("COT namespace must be cot-main-NNN-<eligibility SHA prefix>")
    if manifest_path is None:
        raise RuntimeError("a COT manifest path is required for a COT namespace")
    path = pathlib.Path(manifest_path).resolve()
    docs = (ROOT / "docs").resolve()
    if path.parent != docs or not path.name.startswith("cot-main-batch-") or path.suffix != ".json":
        raise RuntimeError("COT manifests must be immutable files directly under docs/cot-main-batch-*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("coordinator_namespace") != namespace or data.get("manifest_id") != namespace:
        raise RuntimeError("COT manifest identity does not match the requested namespace")
    MANIFEST = path
    NAMESPACE = namespace
    STATE_DIR = FORMAL_ROOT / ".cache" / f"{namespace}-coordinator"
    CHECKPOINT = STATE_DIR / "checkpoint.json"
    PAUSE_FILE = STATE_DIR / "PAUSE"
    REPORTS = FORMAL_ROOT / "reports" / f"{namespace}-reports"


def verify_main_manifest_completed():
    """COT batches start only after the original 196-key manifest is fully terminal."""
    main_path = ROOT / "docs/main-batch-manifest-2026-11-20.json"
    data = json.loads(main_path.read_text(encoding="utf-8"))
    expected = data.get("manifest_sha256")
    checkpoint_path = FORMAL_ROOT / ".cache/main-batch-coordinator/checkpoint.json"
    if not checkpoint_path.is_file():
        raise RuntimeError("COT dispatch waits for the original main manifest checkpoint")
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    if (checkpoint.get("manifest_sha256") != expected
            or checkpoint.get("active_batch") is not None
            or checkpoint.get("next_batch", 1) <= len(data.get("batches") or [])):
        raise RuntimeError("COT dispatch waits until all original main batches are complete")


def verify_cot_registration_not_superseded(manifest):
    """Reject direct CLI runs of immutable COT registrations replaced by an aggregate."""
    if NAMESPACE == "main":
        return
    own_spec = manifest.get("supersedes")
    if own_spec:
        body = dict(manifest); stated = body.pop("manifest_sha256", None)
        digest = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        if stated != digest or MANIFEST.name != f"cot-main-batch-{manifest.get('sequence'):03d}-{digest[:12]}.json":
            raise RuntimeError("aggregate manifest hash/filename is not canonical")
        rel = MANIFEST.resolve().relative_to(ROOT.resolve()).as_posix()
        head = subprocess.run(["git", "cat-file", "blob", f"HEAD:{rel}"], cwd=ROOT,
                              capture_output=True)
        if head.returncode != 0 or head.stdout != MANIFEST.read_bytes():
            raise RuntimeError("aggregate manifest must be committed before dispatch")
        parents = own_spec.get("source_manifests") or []
        if len(parents) != 4 or own_spec.get("unique_key_count") != 44:
            raise RuntimeError("aggregate must supersede exactly four fixed registrations")
        if [(row.get("sequence"), row.get("filename"), row.get("manifest_sha256"))
                for row in parents] != list(COALESCED_COT_PARENTS):
            raise RuntimeError("aggregate does not pin the four approved registrations")
        expected = {}
        for parent in parents:
            source = ROOT / "docs" / parent["filename"]
            data = json.loads(source.read_text(encoding="utf-8"))
            raw = dict(data); source_hash = raw.pop("manifest_sha256", None)
            actual_hash = hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            if (source_hash != parent.get("manifest_sha256") or actual_hash != source_hash
                    or data.get("manifest_id") != parent.get("manifest_id")
                    or data.get("source_bindings") != parent.get("source_bindings")):
                raise RuntimeError("aggregate parent is not the exact immutable registration")
            parent_keys = [key for batch in data.get("batches", []) for key in batch.get("keys", [])]
            if parent_keys != parent.get("keys"):
                raise RuntimeError("aggregate parent key set changed")
            for batch in data.get("batches", []):
                for key in batch.get("keys", []):
                    expected[key] = (batch["family_ids"][key], batch["idea_snapshots"][key])
        actual = {key: (batch["family_ids"][key], batch["idea_snapshots"][key])
                  for batch in manifest.get("batches", []) for key in batch.get("keys", [])}
        if (len(expected) != 44 or actual != expected
                or [len(batch.get("keys", [])) for batch in manifest.get("batches", [])] != [30, 14]
                or own_spec.get("keyset") != [key for batch in manifest["batches"] for key in batch["keys"]]):
            raise RuntimeError("aggregate fails exact 44-key/family/fingerprint or 30+14 validation")
    for path in (ROOT / "docs").glob("cot-main-batch-*.json"):
        if path.resolve() == MANIFEST.resolve():
            continue
        try:
            candidate = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        spec = candidate.get("supersedes")
        if not isinstance(spec, dict):
            continue
        if spec.get("must_be_unstarted_at_first_dispatch") is not True:
            raise RuntimeError("aggregate has invalid supersession policy")
        body = dict(candidate); stated = body.pop("manifest_sha256", None)
        digest = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        if stated != digest or path.name != f"cot-main-batch-{candidate.get('sequence'):03d}-{digest[:12]}.json":
            raise RuntimeError("superseding aggregate is not canonical")
        # A staged/untracked aggregate cannot alter the meaning of an old registration.
        rel = path.resolve().relative_to(ROOT.resolve()).as_posix()
        head = subprocess.run(["git", "cat-file", "blob", f"HEAD:{rel}"], cwd=ROOT,
                              capture_output=True)
        if head.returncode != 0 or head.stdout != path.read_bytes():
            continue
        parents = spec.get("source_manifests") or []
        if [(row.get("sequence"), row.get("filename"), row.get("manifest_sha256"))
                for row in parents] != list(COALESCED_COT_PARENTS):
            raise RuntimeError("superseding aggregate does not pin approved registrations")
        parent_ids = {row.get("manifest_id") for row in parents}
        if NAMESPACE in parent_ids:
            parent = next(row for row in parents if row.get("manifest_id") == NAMESPACE)
            if (parent.get("manifest_sha256") != manifest.get("manifest_sha256")
                    or parent.get("filename") != MANIFEST.name):
                raise RuntimeError("this COT registration was superseded by a different source")
            raise RuntimeError(f"COT registration {NAMESPACE} was superseded; run the aggregate namespace")
        if NAMESPACE == candidate.get("coordinator_namespace"):
            expected = {}
            for parent in parents:
                source = ROOT / "docs" / parent["filename"]
                data = json.loads(source.read_text(encoding="utf-8"))
                raw = dict(data); source_hash = raw.pop("manifest_sha256", None)
                actual = hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()
                if source_hash != parent.get("manifest_sha256") or actual != source_hash:
                    raise RuntimeError("superseded source manifest changed")
                for batch in data.get("batches", []):
                    for key in batch.get("keys", []):
                        expected[key] = (batch["family_ids"][key], batch["idea_snapshots"][key])
            actual = {}
            for batch in manifest.get("batches", []):
                for key in batch.get("keys", []):
                    actual[key] = (batch["family_ids"][key], batch["idea_snapshots"][key])
            if len(expected) != 44 or actual != expected or [len(x.get("keys", [])) for x in manifest.get("batches", [])] != [30, 14]:
                raise RuntimeError("aggregate does not preserve the exact 44 source bindings and 30+14 cohorts")


def verify_aggregate_first_dispatch_unstarted(manifest):
    """A first aggregate run requires all superseded namespaces to remain untouched."""
    spec = manifest.get("supersedes")
    if not spec:
        return
    keys = set(spec.get("keyset", []))
    if len(keys) != 44 or len(keys) != spec.get("unique_key_count"):
        raise RuntimeError("aggregate source keyset is incomplete")
    for parent in spec.get("source_manifests", []):
        namespace = parent["manifest_id"]
        state = FORMAL_ROOT / ".cache" / f"{namespace}-coordinator"
        if any((state / name).exists() for name in ("checkpoint.json", "run.log")):
            raise RuntimeError(f"superseded registration has execution state: {namespace}")
        if (FORMAL_ROOT / "reports" / f"{namespace}-reports").exists():
            raise RuntimeError(f"superseded registration has reports: {namespace}")
    store_path = FORMAL_ROOT / "strategies" / "_收件庫.json"
    if store_path.is_file():
        store = json.loads(store_path.read_text(encoding="utf-8")).get("ideas", {})
        if keys.intersection(store):
            raise RuntimeError("aggregate members already imported; reconcile before dispatch")
    plans = json_request("/api/inbox/plan")
    for plan in (plans.get("plan"), plans.get("last")):
        if isinstance(plan, dict) and any(item.get("key") in keys for item in plan.get("items", [])):
            raise RuntimeError("aggregate members appear in a native plan receipt")


def acquire_global_dispatch_lock(*, namespace, wait_for_queue, poll_seconds,
                                 queue_check=None, flock_fn=None, sleep_fn=time.sleep):
    """Acquire the one cross-manifest dispatcher lock; supplemental work yields to main."""
    import fcntl
    check_queue = queue_check or verify_main_manifest_completed
    acquire = flock_fn or fcntl.flock
    while True:
        if namespace != "main":
            try:
                check_queue()
            except RuntimeError:
                if not wait_for_queue:
                    raise
                sleep_fn(max(1, poll_seconds))
                continue
        handle = GLOBAL_COORDINATOR_LOCK.open("a+")
        try:
            acquire(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            if not wait_for_queue:
                raise RuntimeError("another main/COT coordinator holds the shared dispatch lock") from None
            sleep_fn(max(1, poll_seconds))
            continue
        if namespace != "main":
            try:
                check_queue()
            except RuntimeError:
                handle.close()
                if not wait_for_queue:
                    raise
                sleep_fn(max(1, poll_seconds))
                continue
        return handle


def load_checkpoint():
    if CHECKPOINT.exists():
        return json.loads(CHECKPOINT.read_text(encoding="utf-8"))
    return {"schema_version": 1, "manifest_sha256": None, "next_batch": 1,
            "active_batch": None, "completed": {}, "updated_at": None}


def save_checkpoint(value):
    with checkpoint_lock(CHECKPOINT):
        value["updated_at"] = now()
        write_checkpoint_file(CHECKPOINT, value)


def _set_plan_pause(plan, *, reason=None, owner=None):
    # The API call may have taken long enough for the resident to finish this plan.
    with checkpoint_lock(CHECKPOINT):
        checkpoint = load_checkpoint()
        active = checkpoint.get("active_batch")
        if not checkpoint_owns_plan(active, plan):
            return
        if reason is None:
            active.pop("paused_reason", None)
            active.pop("pause_owner", None)
        else:
            active.update(paused_reason=reason, pause_owner=owner)
        save_checkpoint(checkpoint)


OLD_SHADOWS = ("fxcm-eur-cz1", "fxcm-eur-ma", "fxcm-xau-ma",
               "auto-yt-b60b-zn-3ne-639d-i01-v1-xauusd")


family_n_from_record = _shadow.family_n_from_record


def snapshot_shadow_pipeline_sha(pipeline_id, shadow_root, *, observed_at=None, attempts=3):
    """Hash the new pipeline SQLite/WAL files without opening or mutating the ledger."""
    if not isinstance(pipeline_id, str) or not SHADOW_ID_RE.fullmatch(pipeline_id):
        return {"stable": False, "reason": "invalid_pipeline_id"}
    root = pathlib.Path(shadow_root)
    directory = root / pipeline_id
    if root.is_symlink() or directory.is_symlink() or not directory.is_dir():
        return {"stable": False, "reason": "pipeline_directory_missing_or_symlink"}

    def capture():
        result = {}
        for name in ("ledger.sqlite3", "ledger.sqlite3-wal"):
            path = directory / name
            if path.is_symlink():
                raise RuntimeError(f"{name} is a symlink")
            if not path.exists():
                if name == "ledger.sqlite3":
                    raise FileNotFoundError(path)
                result[name] = None
                continue
            raw = path.read_bytes()
            result[name] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
        return result

    for _ in range(max(1, attempts)):
        try:
            first = capture()
            second = capture()
        except (OSError, RuntimeError) as exc:
            return {"stable": False, "reason": f"{type(exc).__name__}: {exc}"[:300]}
        if first == second:
            return {"stable": True, "pipeline_id": pipeline_id,
                    "directory": str(directory),
                    "observed_at": observed_at or now(), "files": first}
    return {"stable": False, "reason": "pipeline SQLite/WAL changed during each read"}


def configured_shadow_root():
    configured = os.environ.get("FX_SHADOW_DIR")
    if not configured:
        settings_path = FORMAL_ROOT / "config" / "settings.yaml"
        if not settings_path.is_file() or settings_path.is_symlink():
            return FORMAL_ROOT / "data" / "shadow"
        import yaml
        settings = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
        configured = (settings.get("shadow") or {}).get("directory", "data/shadow")
    path = pathlib.Path(configured)
    return path if path.is_absolute() else FORMAL_ROOT / path


LEDGER_ROOT = pathlib.Path("/Users/mac/Projects/外匯交易系統/data/shadow")
LEDGER_REVIEW_RULING = "2026-11-23"
from fx.operations.batches import (FOREIGN_LEDGER_WRITE, batch_control_lock, checkpoint_lock,
                                   operator_manages_batch_quota, write_checkpoint_file)


def snapshot_old_ledgers():
    """Stable physical SHA snapshot of the four protected SQLite files and WALs.

    Taken under a shared lock on the shadow write journal so it never lands
    inside an in-flight shadow transaction (whose intermediate bytes are not a
    journaled state).
    """
    from fx.shadow.ledger_writes import journal_lock
    with journal_lock(FORMAL_ROOT, shared=True, timeout=300):
        return _snapshot_old_ledgers_unlocked(LEDGER_ROOT)


def _snapshot_old_ledgers_unlocked(root):

    def capture():
        files = {}
        for name in OLD_SHADOWS:
            folder = root / name
            for leaf in ("ledger.sqlite3", "ledger.sqlite3-wal"):
                path = folder / leaf
                if path.is_symlink():
                    raise RuntimeError(f"old ledger is symlinked: {path}")
                if leaf == "ledger.sqlite3" and not path.is_file():
                    raise FileNotFoundError(path)
                files[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        return files

    for _ in range(4):
        first = capture()
        if first == capture():
            return {"at_utc": now(), "sha256": first}
    raise RuntimeError("old ledgers are changing; refusing an unstable snapshot")


def _ledger_states(snapshot):
    """Map a snapshot's {path: sha} to {pipeline: normalized physical state}."""
    from fx.shadow.ledger_writes import normalize_state
    raw = {}
    for path, digest in ((snapshot or {}).get("sha256") or {}).items():
        item = pathlib.PurePath(path)
        raw.setdefault(item.parent.name, {})[item.name] = digest
    return {name: normalize_state(files.get("ledger.sqlite3"), files.get("ledger.sqlite3-wal"))
            for name, files in raw.items()}


def check_old_ledger_integrity(before, after, *, journal_entries=None):
    """Ruling 2026-11-23: protected ledgers may change only through the shadow service.

    Identical files pass trivially. Otherwise each changed ledger's baseline
    state must reach its current state through consecutive, hash-linked entries
    of the shadow service's write journal. Any gap, malformed journal or
    unjournaled change is a foreign write and fails closed.
    """
    from fx.shadow.ledger_writes import JournalCorrupt, journal_path, read_journal, verify_transition
    before_hashes = (before or {}).get("sha256") or {}
    after_hashes = (after or {}).get("sha256") or {}
    changed = sorted(path for path in set(before_hashes) | set(after_hashes)
                     if before_hashes.get(path) != after_hashes.get(path))
    result = {"rule": "only_shadow_service_writes", "ruling_date": LEDGER_REVIEW_RULING,
              "unchanged": not changed, "changed_files": changed,
              "journal": str(journal_path(FORMAL_ROOT)), "pipelines": {}, "foreign_files": []}
    if not changed:
        result["ok"] = True
        return result
    before_states, after_states = _ledger_states(before), _ledger_states(after)
    missing = sorted(set(before_states) ^ set(after_states))
    if missing or not (before or {}).get("at_utc"):
        result.update(ok=False, foreign_files=changed,
                      error="baseline/current snapshot does not cover the same ledgers or lacks a timestamp")
        return result
    try:
        entries = read_journal(journal_path(FORMAL_ROOT)) if journal_entries is None else journal_entries
    except JournalCorrupt as exc:
        result.update(ok=False, foreign_files=changed, error=f"shadow write journal is corrupt: {exc}")
        return result
    for name in sorted(before_states):
        if before_states[name] == after_states[name]:
            continue
        verdict = verify_transition(entries, name, before_states[name], before["at_utc"], after_states[name])
        result["pipelines"][name] = verdict
        if not verdict["ok"]:
            result["foreign_files"].extend(path for path in changed if pathlib.PurePath(path).parent.name == name)
    result["ok"] = not result["foreign_files"]
    return result


_active_gen = _policy.active_gen


def is_development_screen(job):
    """Operator research takes priority over generation. Idle-capacity screens share the research pool."""
    return job.get("state") in ("queued", "running") and job.get("source") != "automatic"


def preflight(manifest):
    inbox = json_request("/api/inbox")
    plan = json_request("/api/inbox/plan")
    gen = json_request("/api/gen")
    screen = json_request("/api/screen/jobs")
    quota = read_quota()
    return {"at_utc": now(), "inventory": {
                "scanned_at": inbox.get("scanned_at"),
                "eligible_counts": inbox.get("counts", {}).get("ideas_sampling_eligible"),
            },
            "plan": plan.get("plan"), "last_plan": plan.get("last"),
            "generation_queue": gen.get("queue"),
            "screen_summary": screen.get("summary"),
            "screen_active": [{k: j.get(k) for k in ("id", "code", "state", "worker_requested", "worker")}
                              for j in screen.get("jobs", []) if j.get("state") in ("queued", "running")],
            "workers": [{k: w.get(k) for k in ("id", "label", "state", "enabled", "admission")}
                        for w in screen.get("workers", [])],
            "quota": quota,
            "model_policy_ok": model_policy_ok(gen),
            "manifest_sha256": manifest["manifest_sha256"]}


def verify_batch_still_eligible(batch, *, allow_imported_plan_id=None):
    inbox = json_request("/api/inbox")
    by_key = {row.get("key"): row for row in inbox.get("ideas", [])}
    index_path = FORMAL_ROOT / "收件" / "_索引.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    index_rows = {row.get("key"): row for row in index.get("ideas", [])}
    store_path = FORMAL_ROOT / "strategies" / "_收件庫.json"
    store = json.loads(store_path.read_text(encoding="utf-8")).get("ideas", {})
    invalid = []
    for key in batch["keys"]:
        row = by_key.get(key)
        indexed = index_rows.get(key)
        locked = batch.get("idea_snapshots", {}).get(key) or {}
        imported_by_this_plan = (allow_imported_plan_id is not None
                                  and (store.get(key) or {}).get("plan") == allow_imported_plan_id)
        if (not row or row.get("type") != "main"
                or (row.get("sampling_eligible") is not True and not imported_by_this_plan)):
            invalid.append({"key": key, "reason": "no longer eligible main or not imported by this plan"})
        elif not indexed or indexed.get("type") != "main":
            invalid.append({"key": key, "reason": "missing main row in trusted index"})
        elif indexed.get("fingerprint") != locked.get("fingerprint"):
            invalid.append({"key": key, "reason": "fingerprint changed"})
        elif indexed.get("symbol") != locked.get("index_symbol"):
            invalid.append({"key": key, "reason": "indexed symbol changed"})
    if invalid:
        raise RuntimeError("Locked source validation failed: " + json.dumps(invalid, ensure_ascii=False))
    return {"api_scanned_at": inbox.get("scanned_at"), "index_scanned_at": index.get("scanned_at"),
            "index_sha256": hashlib.sha256(index_path.read_bytes()).hexdigest()}


def expected_plan_settings(manifest, batch, *, model=GENERATION_CODEX_MODEL, effort=GENERATION_CODEX_EFFORT):
    settings = dict(manifest["plan_settings"])
    settings["max_items"] = len(batch["keys"])
    settings["parallel"] = 1
    settings["origin_family_ids"] = batch["family_ids"]
    settings["source_fingerprints"] = {key: row["fingerprint"]
                                        for key, row in batch["idea_snapshots"].items()}
    stage = {"model": model}
    if effort is not None:
        stage["effort"] = effort
    settings["models"] = {role: stage.copy() for role in ("sheet", "impl", "review")}
    return settings


def quota_has_capacity(quota):
    if quota and quota.get("policy") == "operator_managed":
        return True
    return _policy.quota_has_capacity(quota, _g)


def coordinator_pause_reason(*, manual_pause, development_busy, model_ok, quota):
    return _policy.coordinator_pause_reason(
        manual_pause=manual_pause, development_busy=development_busy, model_ok=model_ok,
        quota=quota, global_getter=_g)


dispatch_worker = _policy.dispatch_worker


strategy_verified_for_screen = _policy.strategy_verified_for_screen


checkpoint_owns_plan = _policy.checkpoint_owns_plan


def may_resume_owned_plan(active, plan, quota, *, model_ok, development_busy):
    return _policy.may_resume_owned_plan(
        active, plan, quota, model_ok=model_ok, development_busy=development_busy,
        global_getter=_g)


def may_auto_resume_coordinator_plan(active, plan, quota, *, model_ok, development_busy):
    return _policy.may_auto_resume_coordinator_plan(
        active, plan, quota, model_ok=model_ok, development_busy=development_busy,
        global_getter=_g)


def terminal_hold_reason(final, batch, screen):
    return _policy.terminal_hold_reason(final, batch, screen, _g)


# 主批核准的生成組合（三階段必須同一個）：代號 → (provider, model, effort)。
# claude-sonnet-high 於 2026-11-22 由用戶指示加入（Codex 額度用盡期間）。
APPROVED_GENERATION_AGENTS = {"codex-astra": ("codex", GENERATION_CODEX_MODEL, GENERATION_CODEX_EFFORT),
                              "claude-sonnet-high": ("claude", "sonnet", "high")}


def _approved_agent(gen):
    return _policy.approved_agent(gen, _g)


def model_policy_ok(gen):
    return _approved_agent(gen) is not None


def wait_for_dispatch_window(batch=None):
    quota, _ = _wait_for_dispatch_window(batch)
    return quota


def _wait_for_dispatch_window(batch):
    while True:
        cohort = cohort_control_dir(batch) if batch is not None else None
        if PAUSE_FILE.exists() or (cohort is not None and (cohort / "PAUSE").exists()):
            time.sleep(5)
            continue
        if cohort is not None and (cohort / "CANCEL").exists():
            raise RuntimeError("batch cancellation requested before dispatch")
        if PAUSE_FILE.exists():
            time.sleep(30)
            continue
        plan = json_request("/api/inbox/plan")
        gen = json_request("/api/gen")
        screen = json_request("/api/screen/jobs")
        quota = batch_quota(batch)
        if plan.get("plan"):
            time.sleep(15)
            continue
        if (gen.get("queue") or {}).get("paused") or _active_gen(gen) or any(
                is_development_screen(row) for row in screen.get("jobs", [])):
            time.sleep(15)
            continue
        if not model_policy_ok(gen):
            time.sleep(60)
            continue
        if not quota_has_capacity(quota):
            time.sleep(60)
            continue
        return quota, gen


def cohort_control_dir(batch):
    number = batch.get("number") if isinstance(batch, dict) else None
    if type(number) is not int or number < 1:
        return STATE_DIR / "cohorts" / "_unregistered"
    return STATE_DIR / "cohorts" / f"batch-{number:03d}" / "first-round"


def batch_quota(batch):
    if batch and operator_manages_batch_quota(cohort_control_dir(batch), batch.get("sha256")):
        return {"policy": "operator_managed", "batch_sha256": batch["sha256"]}
    return read_quota()


def start_batch(manifest, batch, checkpoint, *, quota=None, gen=None):
    verify_cot_registration_not_superseded(manifest)
    cohort = cohort_control_dir(batch)
    if (STATE_DIR / "PAUSE").exists() or (cohort / "PAUSE").exists():
        raise RuntimeError("batch dispatch is paused")
    if (cohort / "CANCEL").exists():
        raise RuntimeError("batch is cancelled before dispatch")
    if quota is None:
        quota, gen = _wait_for_dispatch_window(batch)
    elif gen is None:
        gen = json_request("/api/gen")
    # Recheck after waits: an older process may have acquired the global lock
    # before the aggregate registration was committed.
    verify_cot_registration_not_superseded(manifest)
    verify_batch_still_eligible(batch)
    ledgers_before = snapshot_old_ledgers()
    agent = _approved_agent(gen)
    if agent is None:
        raise RuntimeError("生成代理、模型或推理強度與批次核准設定不符")
    provider, model, effort = APPROVED_GENERATION_AGENTS[agent]
    if (quota or {}).get("provider") == "claude" and provider != "claude":
        raise RuntimeError("生成代理已切換，請重新讀取 Codex 額度")
    before = json_request("/api/inbox/plan")
    if before.get("plan"):
        raise RuntimeError("已有收件計畫，請重新查看")
    expected = before.get("expected") or {}
    if expected:
        queue = expected.get("queue") or {}
        if (expected.get("owner") != (gen.get("expected") or {}).get("owner")
                or queue.get("provider") != provider or queue.get("roles") != gen["settings"]["agent_roles"]):
            raise RuntimeError("生成服務或階段代理已切換，請重新查看")
    settings = expected_plan_settings(manifest, batch, model=model, effort=effort)
    checkpoint["manifest_sha256"] = manifest["manifest_sha256"]
    checkpoint["active_batch"] = {"number": batch["number"], "batch_sha256": batch["sha256"],
                                   "state": "submitting", "started_at": now(),
                                   "plan_model": model, "plan_effort": effort,
                                   "quota_before": quota, "old_ledgers_before": ledgers_before,
                                   "keys": list(batch["keys"]), "origin_family_ids": batch["family_ids"],
                                   "fingerprints": {k: v["fingerprint"] for k, v in batch["idea_snapshots"].items()}}
    save_checkpoint(checkpoint)
    try:
        result = json_request("/api/inbox/plan", {"keys": batch["keys"],
                                                  "settings": settings, **_expected(before)})
    except Exception:
        # A transport error can happen after the server accepted the plan. Never retry blindly.
        checkpoint["active_batch"]["state"] = "submission_uncertain"
        checkpoint["active_batch"]["error"] = "POST outcome uncertain; reconcile with GET before any retry"
        save_checkpoint(checkpoint)
        raise
    plan = result.get("plan") or {}
    if not plan.get("id"):
        checkpoint["active_batch"]["state"] = "submission_uncertain"
        save_checkpoint(checkpoint)
        raise RuntimeError("Plan creation response omitted plan id; reconcile before retry")
    checkpoint["active_batch"].update(state="running", plan_id=plan["id"])
    save_checkpoint(checkpoint)
    return plan["id"]


def active_development_work(own_codes=()):
    own_codes = set(own_codes)
    gen = json_request("/api/gen")
    screen = json_request("/api/screen/jobs")
    queue = gen.get("queue") or {}
    queued = {code for code in queue.get("queued", []) if code not in own_codes}
    running = set((queue.get("running") or {}).keys()) - own_codes
    screening = {job.get("code") for job in screen.get("jobs", [])
                 if is_development_screen(job) and job.get("code") not in own_codes}
    return sorted(queued | running | screening)


def screen_and_wait(manifest, batch, items, poll_seconds, *, one_tick=False, plan_id=None):
    return _screening.screen_and_wait(
        manifest, batch, items, poll_seconds, one_tick=one_tick, plan_id=plan_id,
        global_getter=_g)


_decision_for_candidate = _shadow.decision_for_candidate


def match_shadow_evidence(candidates, pipelines, auto_view, workers, *, observed_at=None):
    return _shadow.match_shadow_evidence(
        candidates, pipelines, auto_view, workers, observed_at=observed_at,
        global_getter=_g)


shadow_candidates_from_screen = _shadow.shadow_candidates_from_screen


def wait_for_shadow_evidence(screen, *, timeout_seconds=65, poll_seconds=5, ledger_baseline=None,
                             shadow_root=None):
    return _shadow.wait_for_shadow_evidence(
        screen, timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
        ledger_baseline=ledger_baseline, shadow_root=shadow_root,
        global_getter=_g)


def verified_freeze(code):
    """Count only a current freeze record whose file fingerprints still match."""
    directory = FORMAL_ROOT / "strategies" / code
    freeze_path = directory / "凍結.json"
    sheet_path, code_path = directory / "規則單.md", directory / "strategy.py"
    if any(path.is_symlink() for path in (directory, freeze_path, sheet_path, code_path)):
        return None
    try:
        current = json.loads(freeze_path.read_text(encoding="utf-8")).get("current") or {}
        if not current or not sheet_path.is_file() or not code_path.is_file():
            return None
        from fx.stratgen.sheet import sheet_sha256, file_sha256
        if (current.get("sheet_sha256") != sheet_sha256(sheet_path)
                or current.get("code_sha256") != file_sha256(code_path)):
            return None
        return {"version": current.get("version"), "frozen_at": current.get("frozen_at"),
                "screen_v2": current.get("screen_v2"), "sheet_sha256": current.get("sheet_sha256"),
                "code_sha256": current.get("code_sha256")}
    except (OSError, ValueError, ImportError):
        return None


def generation_failure_category(row):
    """Classify from terminal API evidence; elapsed time is never treated as timeout."""
    status = row.get("status")
    evidence = row.get("generation_evidence") or {}
    state = str(evidence.get("state") or "").lower()
    note = (str(row.get("note") or "") + " " + str(evidence.get("state_note") or "")
            + " " + str(evidence.get("last_step_label") or "")).lower()
    if status in ("pending", "running"):
        return "未執行/仍在運行"
    if status == "done":
        return "已生成"
    if status == "waiting":
        return "待核實"
    if state in ("quota", "interrupted") or any(word in note for word in
            ("timeout", "timed out", "rate limit", "quota", "額度用盡", "資源時限", "逾時")):
        return "資源時限"
    if (state in ("error", "sheet_failed", "impl_failed", "review_failed")
            and any(word in note for word in ("internal", "exception", "traceback", "服務內部", "平台錯誤", "內部錯誤"))):
        return "平台缺陷"
    if any(word in note for word in ("prompt", "提示詞", "指令缺失", "輸出格式要求", "提示要求")):
        return "提示詞缺口"
    if state in ("engine_gap", "skipped") or any(word in note for word in
            ("材料不足", "原文不足", "無法核實", "無法取得", "來源不足", "數據無法取得", "不可用數據")):
        return "材料本身"
    if status in ("failed", "skipped", "cancelled", "error"):
        return "待核實原因"
    return "狀態未知"


def wait_for_batch(manifest, batch, checkpoint, poll_seconds, *, one_tick=False):
    active = checkpoint.get("active_batch") or {}
    plan_id = active.get("plan_id")
    if not plan_id:
        raise RuntimeError("No confirmed plan id; reconcile manually before resuming")
    while True:
        # pause/resume CLI instances may update the checkpoint while this process
        # is waiting. Reconcile only this same native plan; never adopt another
        # plan's pause ownership or overwrite unrelated checkpoint progress.
        disk_checkpoint = load_checkpoint()
        disk_active = disk_checkpoint.get("active_batch") or {}
        if disk_active.get("plan_id") == plan_id:
            checkpoint = disk_checkpoint
            active = disk_active
        response = json_request("/api/inbox/plan")
        plan = response.get("plan")
        last = response.get("last")
        if plan and plan.get("id") == plan_id:
            state = plan.get("state")
            if state in ("running", "paused"):
                codes = [row.get("code") for row in plan.get("items", []) if row.get("code")]
                busy = bool(active_development_work(codes))
                model_ok = model_policy_ok(json_request("/api/gen"))
                quota = batch_quota(batch)
                cohort_pause = cohort_control_dir(batch) / "PAUSE"
                operator_pause = PAUSE_FILE.exists() or cohort_pause.exists()
                pause_reason = coordinator_pause_reason(manual_pause=operator_pause,
                    development_busy=busy, model_ok=model_ok, quota=quota)
                active["last_quota"] = quota
                native_quota = bool((plan.get("quota") or {}).get("active"))
                cancel_requested = (cohort_control_dir(batch) / "CANCEL").exists()
                if cancel_requested and state == "running" and not native_quota:
                    json_request("/api/inbox/plan/pause", _expected(response))
                    active["paused_reason"] = "batch_cancel_draining_current_items"
                    active["pause_owner"] = "operator"
                    save_checkpoint(checkpoint)
                    if one_tick:
                        return {"state": "cancelling", "plan_id": plan_id, "counts": plan.get("counts")}
                elif (cancel_requested and state == "paused" and not native_quota):
                    counts = plan.get("counts") or {}
                    if int(counts.get("running", 0) or 0) == 0:
                        json_request("/api/inbox/plan/cancel", _expected(response))
                        if one_tick:
                            return {"state": "cancelling", "plan_id": plan_id, "counts": counts}
                    elif one_tick:
                        return {"state": "cancelling", "plan_id": plan_id, "counts": counts}
                elif state == "running" and pause_reason and not native_quota:
                    json_request("/api/inbox/plan/pause", _expected(response))
                    active["paused_reason"] = pause_reason
                    active["pause_owner"] = "operator" if operator_pause else "coordinator"
                    save_checkpoint(checkpoint)
                elif (state == "paused" and not native_quota and not pause_reason
                      and may_auto_resume_coordinator_plan(active, plan, quota,
                            model_ok=model_ok, development_busy=busy)):
                    json_request("/api/inbox/plan/resume", _expected(response))
                    active.pop("paused_reason", None)
                    active.pop("pause_owner", None)
                    save_checkpoint(checkpoint)
                print(json.dumps({"plan_id": plan_id, "state": state,
                                  "counts": plan.get("counts"), "quota": plan.get("quota"),
                                  "coordinator_pause": active.get("paused_reason")}, ensure_ascii=False),
                      flush=True)
                if one_tick:
                    return {"state": state, "plan_id": plan_id, "counts": plan.get("counts")}
                time.sleep(poll_seconds)
                continue
            final = plan
        elif last and last.get("id") == plan_id:
            final = last
        else:
            raise RuntimeError("Expected plan is neither active nor latest; refusing to submit or guess")
        if final.get("state") not in ("done", "failed", "skipped", "cancelled", "waiting"):
            raise RuntimeError(f"Unknown terminal plan state: {final.get('state')}")
        rows = final.get("items", [])
        controls = cohort_control_dir(batch)
        cancelled = final.get("state") == "cancelled" or (controls / "CANCEL").exists()
        manual_pause = PAUSE_FILE.exists() or (controls / "PAUSE").exists()
        if not cancelled and (manual_pause or (one_tick and active_development_work())):
            if not one_tick:
                time.sleep(poll_seconds)
                continue
            active["screen_wait_reason"] = "manual_pause" if manual_pause else "development_work"
            save_checkpoint(checkpoint)
            return {"state": "screen_waiting", "plan_id": plan_id,
                    "reason": active["screen_wait_reason"]}
        screen, receipts, deferred = {}, [], False
        if not cancelled:
            if one_tick:
                screen, receipts, deferred = screen_and_wait(manifest, batch, rows, poll_seconds, one_tick=True,
                                                            plan_id=plan_id)
                if receipts:
                    active.setdefault("screen_receipts", []).extend(receipts)
            else:
                screen, receipts = screen_and_wait(manifest, batch, rows, poll_seconds, plan_id=plan_id)
            cancelled = (controls / "CANCEL").exists()
        if cancelled:
            screen = _screening.cancelled_batch_results(FORMAL_ROOT / "strategies", batch["sha256"], rows, plan_id=plan_id)
            # An admitted worker may still be saving its statistical result and validation receipt.
            running = any(row.get("code") and json_request(
                "/api/screen/" + urllib.parse.quote(row["code"]) + "/job").get("state") == "running" for row in rows)
            if running:
                if one_tick:
                    return {"state": "cancelling", "plan_id": plan_id, "reason": "screen_job_running"}
                time.sleep(poll_seconds)
                continue
            # Catch a worker that finished between the first read and its job-state observation.
            screen = _screening.cancelled_batch_results(FORMAL_ROOT / "strategies", batch["sha256"], rows, plan_id=plan_id)
        elif deferred:
            active["screen_wait_reason"] = "dispatch_or_job_pending"
            save_checkpoint(checkpoint)
            return {"state": "screen_waiting", "plan_id": plan_id, "receipts": receipts}
        elif batch.get("sha256") and not terminal_hold_reason(final, batch, screen)[0]:
            if PAUSE_FILE.exists() or (controls / "PAUSE").exists():
                continue
            if _screening.finalize_batch_results(FORMAL_ROOT / "strategies", batch["sha256"], screen) == "cohort_busy":
                # Another batch is still publishing this cohort: retry next round, never crash the tick.
                active["screen_wait_reason"] = "cohort_publication_busy"
                save_checkpoint(checkpoint)
                if one_tick:
                    return {"state": "screen_waiting", "plan_id": plan_id, "reason": "cohort_publication_busy"}
                time.sleep(poll_seconds)
                continue
            if (controls / "CANCEL").exists():
                continue
        else:
            _screening.withhold_batch_passes(screen)
        active.pop("screen_wait_reason", None)
        old_after_screen = snapshot_old_ledgers()
        shadow = wait_for_shadow_evidence(screen, ledger_baseline=active.get("old_ledgers_before"))
        old_after = snapshot_old_ledgers()
        source_check = verify_batch_still_eligible(batch, allow_imported_plan_id=plan_id)
        report = build_report(manifest, batch, final, active, screen, receipts, source_check, old_after,
                              shadow_evidence=shadow)
        report["old_ledgers_after_screen"] = old_after_screen
        integrity = check_old_ledger_integrity(active.get("old_ledgers_before"), old_after)
        report["old_ledger_integrity"] = integrity
        hold_reason, hold_details = terminal_hold_reason(final, batch, screen)
        if not integrity["ok"]:
            hold_reason, hold_details = FOREIGN_LEDGER_WRITE, {
                "changed_ledger_files": integrity["foreign_files"],
                "ledger_integrity_detail": {k: v for k, v in integrity.items() if k in ("pipelines", "error")}}
        event_changes = sorted({path for row in shadow.values()
                                for path in row.get("old_ledger_changed_files_at_observation", [])})
        if event_changes:
            hold_reason, hold_details = "影子管道出現時四本保護賬本已被非影子服務改動", {
                "changed_ledger_files": event_changes}
        if hold_reason:
            report["stopped_at"] = hold_reason
            report.update(hold_details)
        path = write_report(report)
        if report.get("stopped_at"):
            checkpoint["halted"] = {"batch": batch["number"], "report": str(path),
                                    "reason": report["stopped_at"]}
            checkpoint["active_batch"] = None
            save_checkpoint(checkpoint)
            raise RuntimeError(f"Batch held for review: {report['stopped_at']}")
        checkpoint.setdefault("completed", {})[str(batch["number"])] = {"plan_id": plan_id,
                                                                     "report": str(path),
                                                                     "batch_sha256": batch["sha256"]}
        if cancelled:
            checkpoint.setdefault("cancelled_batches", {})[str(batch["number"])] = {
                "at": now(), "reason": "batch_cancelled", "plan_id": plan_id}
        checkpoint["next_batch"] = batch["number"] + 1
        checkpoint["active_batch"] = None
        save_checkpoint(checkpoint)
        print(f"Completed batch {batch['number']}; report: {path}")
        return {"state": "cancelled" if cancelled else "completed", "plan_id": plan_id}


def write_report(report):
    return _reporting.write_report(report, _g)


def report_to_markdown(report):
    return _reporting.report_to_markdown(report, _g)


def build_report(manifest, batch, final, active, screen, receipts, source_check, old_after,
                 shadow_evidence=None):
    return _reporting.build_report(
        manifest, batch, final, active, screen, receipts, source_check, old_after,
        global_getter=_g, shadow_evidence=shadow_evidence)


def reconcile_uncertain_submission(manifest, batch, checkpoint):
    active = checkpoint.get("active_batch") or {}
    response = json_request("/api/inbox/plan")
    candidates = [x for x in (response.get("plan"), response.get("last")) if isinstance(x, dict)]
    expected_map = batch.get("family_ids", {})
    expected_keys = batch["keys"]
    # Rebuild the original POST. Older plans omitted effort, and checkpoints
    # from before the model was recorded were submitted with the fixed 6.1 Sol.
    expected_settings = expected_plan_settings(manifest, batch, model=active.get("plan_model", "gpt-6.1-sol"),
                                               effort=active.get("plan_effort"))
    for candidate in candidates:
        if [row.get("key") for row in candidate.get("items", [])] != expected_keys:
            continue
        actual_settings = candidate.get("settings", {})
        if (any(actual_settings.get(k) != v for k, v in expected_settings.items())
                or actual_settings.get("origin_family_ids") != expected_map
                or len(expected_keys) != len(candidate.get("items", []))
                or candidate.get("created", "") < active.get("started_at", "")):
            continue
        # Verify each already-imported row against the trusted key, family and fingerprint.
        valid = True
        for item in candidate.get("items", []):
            code = item.get("code")
            if not code:
                continue
            detail = json_request("/api/gen/" + urllib.parse.quote(code))
            origin = detail.get("origin") or {}
            expected_key = item.get("key")
            if (origin.get("key") != expected_key or origin.get("family_id") != expected_map.get(expected_key)
                    or origin.get("fingerprint") != batch["idea_snapshots"][expected_key]["fingerprint"]):
                valid = False
                break
        if valid:
            active.update(state="running", plan_id=candidate["id"], reconciled_at=now())
            save_checkpoint(checkpoint)
            return candidate
    raise RuntimeError("Uncertain POST has no matching API receipt; will not submit duplicate work")


LEDGER_HALT_REASONS = ("四本保護賬本 SHA 有變化", "影子管道出現時四本保護賬本 SHA 已變")


def reconcile_ledger_halt(*, apply=False, current_snapshot=None, journal_entries=None,
                          manual_ruling=None, expected_batch=None, review_id=None):
    """Review a SHA-rule halt or a documented ledger replacement. Preview by default."""
    import fcntl
    import main_batch_rebuild_review as rebuild
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "coordinator.lock").open("a+") as local_lock:
        try:
            fcntl.flock(local_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "busy", "applied": False, "reason": "coordinator lock is held"}
        checkpoint = load_checkpoint()
        halted = checkpoint.get("halted")
        if not halted:
            done = {number: row for number, row in (checkpoint.get("completed") or {}).items()
                    if (row or {}).get("ledger_halt_review")}
            return {"state": "already_reconciled" if done else "not_halted", "applied": False,
                    "reconciled_batches": sorted(done)}
        number = int(halted.get("batch"))
        replacement = halted.get("reason") == FOREIGN_LEDGER_WRITE
        if expected_batch is not None and (number != expected_batch or not replacement):
            return {"state": "refused", "applied": False, "reason": "停批項目已變更，請重新整理。"}
        if not replacement and halted.get("reason") not in LEDGER_HALT_REASONS:
            return {"state": "refused", "applied": False, "batch": number,
                    "reason": f"halt reason is not the old ledger-SHA rule: {halted.get('reason')}"}
        report_path = pathlib.Path(halted.get("report") or "")
        if report_path.parent.resolve() != REPORTS.resolve() or not report_path.is_file():
            return {"state": "refused", "applied": False, "batch": number,
                    "reason": f"halt report missing or outside the report directory: {report_path}"}
        report = json.loads(report_path.read_text(encoding="utf-8"))
        previous_backup = None
        if replacement and not report.get("stopped_at") and report.get("ledger_halt_review"):
            # A restart between writing the reviewed report and advancing the checkpoint.
            previous_backup = pathlib.Path(report["ledger_halt_review"].get("backup", "")).resolve()
            if previous_backup.parent != (STATE_DIR / "halt-review-backups").resolve():
                return {"state": "refused", "applied": False, "reason": "原始報告備份路徑不符。"}
            report = json.loads((previous_backup / report_path.name).read_bytes())
        problems = []
        if report.get("batch") != number:
            problems.append("report batch number differs from the halt")
        if report.get("stopped_at") != halted.get("reason"):
            problems.append("report stop reason differs from the halt")
        if checkpoint.get("active_batch") or int(checkpoint.get("next_batch", 1)) != number:
            problems.append("checkpoint is not positioned at the halted batch")
        manifest = load_manifest()
        batches = manifest.get("batches") or []
        if checkpoint.get("manifest_sha256") not in (None, manifest.get("manifest_sha256")) \
                or report.get("manifest_sha256") != manifest.get("manifest_sha256"):
            problems.append("manifest hash differs")
        if not (1 <= number <= len(batches)) or batches[number - 1].get("sha256") != report.get("batch_sha256"):
            problems.append("batch hash differs from the fixed manifest")
        proof, updates, digest = None, {}, None
        if replacement:
            if problems:
                return {"state": "refused", "applied": False, "problems": problems}
            try:
                current_snapshot, journal_entries, proof, updates, digest = rebuild.inspect(
                    report, batches[number - 1], root=FORMAL_ROOT, ledger_root=LEDGER_ROOT,
                    names=OLD_SHADOWS, snapshot=_snapshot_old_ledgers_unlocked, states=_ledger_states)
            except (OSError, ValueError, KeyError, RuntimeError, TypeError, rebuild.sqlite3.Error) as exc:
                return {"state": "unproven", "applied": False, "reason": str(exc)}
            report["screen"].update(updates)
            report["screen_category_counts"] = dict(collections.Counter(
                row.get("category", row.get("state", "未送篩")) for row in report["screen"].values()))
            if apply and (not manual_ruling or review_id != digest):
                problems.append("須確認本次覆核，或證據已變更，請重新覆核。")
        other_reason, _ = terminal_hold_reason(
            {"items": report.get("items") or [], "state": report.get("generation_state")},
            {"keys": report.get("keys") or []}, report.get("screen") or {})
        if other_reason:
            problems.append(f"batch would still hold for another reason: {other_reason}")
        baseline = report.get("old_ledgers_before")
        current = current_snapshot or snapshot_old_ledgers()
        integrity = check_old_ledger_integrity(baseline, current, journal_entries=journal_entries)
        result = {"batch": number, "report": str(report_path), "original_reason": halted.get("reason"),
                  "baseline_at": (baseline or {}).get("at_utc"), "current_at": current.get("at_utc"),
                  "integrity": integrity, "problems": problems}
        manual = bool(manual_ruling) and not integrity["ok"]
        if proof:
            result.update(review_id=digest, archive=proof["archive"], pipelines=sorted(proof["pipelines"]),
                          archive_reason=proof["reason"], released_keys=sorted(updates))
        if problems or (not integrity["ok"] and not manual_ruling and not proof):
            result.update(state="unproven", applied=False)
            return result
        if manual:
            result["manual_ruling"] = manual_ruling      # 鏈證不出：只在沒有其他問題時，按用戶人工裁定放行
        if not apply:
            result.update(state="rebuilt_dry_run" if proof else "manual_dry_run" if manual else "proven_dry_run", applied=False)
            return result
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = previous_backup or STATE_DIR / "halt-review-backups" / f"batch-{number:02d}-{stamp}"
        import shutil
        if previous_backup is None:
            backup.mkdir(parents=True, exist_ok=False)
            shutil.copy2(CHECKPOINT, backup / "checkpoint.json")
            shutil.copy2(report_path, backup / report_path.name)
            md_path = report_path.with_suffix(".md")
            if md_path.is_file():
                shutil.copy2(md_path, backup / md_path.name)
        review = {"original_reason": halted.get("reason"),
                  "original_changed_ledger_files": report.get("changed_ledger_files"),
                  "original_integrity": report.get("old_ledger_integrity"),
                  "rule": "保護賬本只允許由影子服務改動（取代 SHA 必須不變）",
                  "ruling_date": LEDGER_REVIEW_RULING, "reviewed_at": now(),
                  "verdict": ("賬本鏈證不出（寫入日誌晚於批前基線）；按用戶人工裁定放行，解除停批" if manual else
                              "批前基線經影子服務寫入日誌逐筆接到現況，未發現非影子服務寫入；解除停批"),
                  "manual_ruling": manual_ruling if manual else None,
                  "current_snapshot": current, "integrity": integrity,
                  "evidence_paths": [integrity["journal"], str(backup)]}
        if proof:
            review.update(rule="逐本核對封存舊帳與重建新帳，人工認列本批次的更換",
                          ruling_date=dt.date.today().isoformat(), manual_ruling=manual_ruling, review_id=digest,
                          backup=str(backup), rebuild=proof, released_keys=sorted(updates),
                          verdict=f"操作者認列四本影子帳本重建及 {len(updates)} 筆已退回策略，批次結案。")
            review["evidence_paths"].append(proof["archive"])
        report["ledger_halt_review"] = review
        if not proof:
            report["old_ledger_integrity"] = integrity
        report["stopped_at"] = None
        report.pop("changed_ledger_files", None)
        path = write_report(report)
        checkpoint.setdefault("completed", {})[str(number)] = {
            "plan_id": report.get("plan_id"), "report": str(path),
            "batch_sha256": report.get("batch_sha256"),
            "ledger_halt_review": {"ruling_date": review["ruling_date"], "reviewed_at": review["reviewed_at"],
                                   "backup": str(backup)}}
        checkpoint["next_batch"] = number + 1
        checkpoint["active_batch"] = None
        checkpoint.pop("halted", None)
        save_checkpoint(checkpoint)
        result.update(state="reconciled", applied=True, backup=str(backup))
        return result


def _managed_dispatch_guard(batch):
    """Nonblocking counterpart of wait_for_dispatch_window for console-owned ticks."""
    if PAUSE_FILE.exists() or (cohort_control_dir(batch) / "PAUSE").exists():
        return None, "paused"
    if (cohort_control_dir(batch) / "CANCEL").exists():
        return None, "cancelled_before_dispatch"
    plan = json_request("/api/inbox/plan").get("plan")
    if plan and plan.get("state") in ("running", "paused"):
        return None, "another_native_plan_active"
    gen = json_request("/api/gen")
    screen = json_request("/api/screen/jobs")
    if ((gen.get("queue") or {}).get("paused") or _active_gen(gen)
            or active_development_work()
            or any(is_development_screen(row) for row in screen.get("jobs", []))):
        return None, "development_work"
    if not model_policy_ok(gen):
        return None, "model_policy_changed"
    quota = batch_quota(batch)
    if not quota_has_capacity(quota):
        return None, "quota_unknown_or_below_25_percent_reserve"
    return (quota, gen), None


def managed_tick(namespace="main", manifest_path=None, *, expected_sha256=None, poll_seconds=POLL_SECONDS):
    """Perform one durable coordinator transition; safe to call from console scheduler ticks.

    It never waits for a queue lock or blindly retries a POST. Running native work
    is reconciled from the checkpoint/receipt and observed for one bounded poll.
    """
    import fcntl
    configure_namespace(namespace, manifest_path)
    manifest = load_manifest()
    if expected_sha256 and manifest.get("manifest_sha256") != expected_sha256:
        raise RuntimeError("registered manifest changed since scheduler admission")
    verify_cot_registration_not_superseded(manifest)
    if namespace != "main":
        try:
            verify_main_manifest_completed()
        except RuntimeError as exc:
            return {"state": "waiting_main", "reason": str(exc)}
    if manifest.get("supersedes") and not CHECKPOINT.exists():
        verify_aggregate_first_dispatch_unstarted(manifest)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        global_lock = acquire_global_dispatch_lock(namespace=namespace, wait_for_queue=False,
                                                   poll_seconds=poll_seconds)
    except RuntimeError as exc:
        return {"state": "waiting_dispatch_lock", "reason": str(exc)}
    local_lock = (STATE_DIR / "coordinator.lock").open("a+")
    try:
        try:
            fcntl.flock(local_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "waiting_namespace_lock"}
        checkpoint = load_checkpoint()
        if checkpoint.get("manifest_sha256") not in (None, manifest["manifest_sha256"]):
            raise RuntimeError("checkpoint belongs to another manifest")
        if checkpoint.get("halted"):
            return {"state": "halted", "reason": checkpoint["halted"].get("reason")}
        checkpoint["manifest_sha256"] = manifest["manifest_sha256"]
        next_number = int(checkpoint.get("next_batch", 1))
        if next_number > len(manifest.get("batches") or []):
            return {"state": "completed", "next_batch": next_number}
        batch = manifest["batches"][next_number - 1]
        active = checkpoint.get("active_batch") or None
        cohort = cohort_control_dir(batch)
        if active and (active.get("number") != batch["number"]
                       or active.get("batch_sha256") != batch["sha256"]
                       or active.get("keys") != batch["keys"]
                       or active.get("origin_family_ids") != batch["family_ids"]
                       or active.get("fingerprints") != {k: v["fingerprint"] for k, v in batch["idea_snapshots"].items()}):
            raise RuntimeError("active batch differs from the fixed manifest")
        if (cohort / "CANCEL").exists() and not active:
            checkpoint.setdefault("cancelled_batches", {})[str(batch["number"])] = {
                "at": now(), "reason": "operator_cancelled_before_dispatch"}
            checkpoint["next_batch"] = batch["number"] + 1
            save_checkpoint(checkpoint)
            return {"state": "cancelled", "batch": batch["number"]}
        if not active:
            if PAUSE_FILE.exists() or (cohort / "PAUSE").exists():
                return {"state": "paused", "batch": batch["number"]}
            window, guard = _managed_dispatch_guard(batch)
            if guard:
                if guard == "cancelled_before_dispatch":
                    checkpoint.setdefault("cancelled_batches", {})[str(batch["number"])] = {
                        "at": now(), "reason": "operator_cancelled_before_dispatch"}
                    checkpoint["next_batch"] = batch["number"] + 1
                    save_checkpoint(checkpoint)
                    return {"state": "cancelled", "batch": batch["number"]}
                return {"state": "waiting_guard", "batch": batch["number"], "reason": guard}
            quota, gen = window
            plan_id = start_batch(manifest, batch, checkpoint, quota=quota, gen=gen)
            return {"state": "running", "batch": batch["number"], "plan_id": plan_id,
                    "manifest_sha256": manifest["manifest_sha256"]}
        if not active.get("plan_id"):
            reconcile_uncertain_submission(manifest, batch, checkpoint)
            active = checkpoint.get("active_batch") or {}
        verify_batch_still_eligible(batch, allow_imported_plan_id=active.get("plan_id"))
        before = int(checkpoint.get("next_batch", 1))
        observed = wait_for_batch(manifest, batch, checkpoint, poll_seconds, one_tick=True)
        refreshed = load_checkpoint()
        if int(refreshed.get("next_batch", 1)) > before and (cohort / "CANCEL").exists():
            refreshed.setdefault("cancelled_batches", {})[str(batch["number"])] = {
                "at": now(), "reason": "operator_cancelled_after_safe_completion",
                "plan_id": (refreshed.get("completed", {}).get(str(batch["number"])) or {}).get("plan_id")}
            save_checkpoint(refreshed)
        return {"state": observed.get("state", "running"), "batch": batch["number"],
                "plan_id": active.get("plan_id"), "checkpoint": load_checkpoint()}
    finally:
        local_lock.close()
        global_lock.close()


def pause_entrypoint():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with batch_control_lock(FORMAL_ROOT):
        PAUSE_FILE.write_text("manual pause requested at " + now() + "\n", encoding="utf-8")
    try:
        active = load_checkpoint().get("active_batch") or {}
        response = json_request("/api/inbox/plan")
        plan = response.get("plan")
        if checkpoint_owns_plan(active, plan) \
                and plan.get("state") in ("running", "paused"):
            if plan.get("state") == "running":
                json_request("/api/inbox/plan/pause", _expected(response))
            _set_plan_pause(plan, reason="manual_pause", owner="operator")
    except Exception:
        pass
    print(f"Paused new dispatch. Resume after development is idle: {PAUSE_FILE}")


def resume_entrypoint():
    with batch_control_lock(FORMAL_ROOT):
        PAUSE_FILE.unlink(missing_ok=True)
    try:
        active = load_checkpoint().get("active_batch") or {}
        response = json_request("/api/inbox/plan")
        plan = response.get("plan")
        quota = batch_quota({"number": active.get("number"), "sha256": active.get("batch_sha256")})
        own_codes = ([row.get("code") for row in plan.get("items", []) if row.get("code")]
                     if checkpoint_owns_plan(active, plan) else [])
        model_ok = model_policy_ok(json_request("/api/gen"))
        development_busy = bool(active_development_work(own_codes))
        if may_resume_owned_plan(active, plan, quota, model_ok=model_ok,
                                  development_busy=development_busy):
            json_request("/api/inbox/plan/resume", _expected(response))
            _set_plan_pause(plan)
        elif (checkpoint_owns_plan(active, plan) and plan.get("state") == "paused"
              and not (plan.get("quota") or {}).get("active")
              and active.get("paused_reason") in {
                  "manual_pause", "development_work", "model_policy_changed",
                  "quota_unknown_or_below_25_percent_reserve"}):
            # The operator explicitly cleared PAUSE_FILE. If another guard is
            # still active, transfer the same owned plan to a recoverable
            # coordinator pause so the resident loop can resume it later.
            guard_reason = coordinator_pause_reason(manual_pause=False,
                development_busy=development_busy, model_ok=model_ok, quota=quota)
            if guard_reason:
                _set_plan_pause(plan, reason=guard_reason, owner="coordinator")
    except Exception:
        pass
    print("Manual pause cleared; live quota, model and queue guards still apply")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true", help="read-only live status and quota snapshot")
    parser.add_argument("--run", action="store_true", help="run/resume the complete manifest until paused or blocked")
    parser.add_argument("--pause", action="store_true", help="persist a pause request and pause active dispatch")
    parser.add_argument("--resume", action="store_true", help="clear pause; resume only when all guards pass")
    parser.add_argument("--namespace", default="main", help="main or a prepared cot-main-NNN-<sha12> cohort")
    parser.add_argument("--manifest-path", help="immutable COT manifest under docs/; main path is fixed")
    parser.add_argument("--manifest-sha256", help="must equal the committed manifest hash for --run")
    parser.add_argument("--poll-seconds", type=int, default=POLL_SECONDS)
    parser.add_argument("--wait-for-queue", action="store_true",
                        help="for a supplemental namespace, wait until the original main manifest and shared dispatch lock are free")
    parser.add_argument("--reconcile-halt", action="store_true",
                        help="re-judge a protected-ledger halt under the 2026-11-23 shadow-only rule (dry-run)")
    parser.add_argument("--apply", action="store_true", help="with --reconcile-halt: write the reconciliation")
    parser.add_argument("--manual-ruling", help="with --reconcile-halt: user's manual ruling text when the chain is unprovable")
    parser.add_argument("--review-batch", type=int, help="only review this main batch's documented ledger replacement")
    parser.add_argument("--review-id", help="confirm the exact replacement evidence shown in the preview")
    parser.add_argument("--first-round-review", type=int,
                        help="preview one main batch's legacy first-round dispositions; confirm with --review-id")
    parser.add_argument("--settle-pending-scores", type=int,
                        help="preview adjudicating/re-queueing a stopped batch's pending first-round scores; "
                             "confirm with --review-id")
    args = parser.parse_args()
    if args.settle_pending_scores is not None:
        if args.reconcile_halt or args.apply or args.first_round_review is not None:
            parser.error("停批首輪成績處置只接受批次號及預覽的覆核編號。")
        if args.namespace != "main" or args.manifest_path:
            configure_namespace(args.namespace, args.manifest_path)
        import main_batch_first_round_review as first_round
        try:
            result = first_round.settle_pending_scores(sys.modules[__name__], args.settle_pending_scores,
                                                       args.review_id)
        except (RuntimeError, ValueError, TypeError, OSError, KeyError) as exc:
            result = {"state": "refused", "reason": str(exc), "applied": False}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(result["state"] in ("refused", "busy"))
    if args.first_round_review is not None:
        if ROOT != FORMAL_ROOT or args.namespace != "main" or args.manifest_path or args.reconcile_halt or args.apply:
            parser.error("舊版首輪停點覆核只接受正式主批及預覽的覆核編號。")
        import main_batch_first_round_review as first_round
        try:
            result = first_round.run(sys.modules[__name__], args.first_round_review, args.review_id)
        except (RuntimeError, ValueError, TypeError, OSError, KeyError) as exc:
            result = {"state": "refused", "reason": str(exc), "applied": False}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(result["state"] == "refused")
    if args.apply and not args.reconcile_halt:
        parser.error("--apply only applies to --reconcile-halt")
    if args.reconcile_halt:
        if args.namespace != "main" or args.manifest_path:
            configure_namespace(args.namespace, args.manifest_path)
        if args.review_batch is not None and (ROOT != FORMAL_ROOT or NAMESPACE != "main"):
            parser.error("帳本重建覆核只接受正式主批。")
        result = reconcile_ledger_halt(apply=args.apply, manual_ruling=args.manual_ruling,
                                      expected_batch=args.review_batch, review_id=args.review_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("state") in ("proven_dry_run", "rebuilt_dry_run", "reconciled", "already_reconciled", "not_halted") else 1
    if args.run:
        parser.error("批次派工與續跑由控制台 scheduler 管理；請使用控制台批次操作")
    if args.namespace != "main" or args.manifest_path:
        configure_namespace(args.namespace, args.manifest_path)
    if args.pause:
        pause_entrypoint()
        return 0
    if args.resume:
        resume_entrypoint()
        return 0
    manifest = load_manifest()
    if args.preflight or not args.run:
        print(json.dumps(preflight(manifest), ensure_ascii=False, indent=2))
        if not args.run:
            return 0
    if args.manifest_sha256 != manifest["manifest_sha256"]:
        raise RuntimeError("--run requires the committed --manifest-sha256")
    import fcntl
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    GLOBAL_COORDINATOR_LOCK.parent.mkdir(parents=True, exist_ok=True)
    owner_path = STATE_DIR.parent / "main-batch-coordinator" / "console-owner.lock"
    owner_path.parent.mkdir(parents=True, exist_ok=True)
    owner_lock = owner_path.open("a+")
    try:
        fcntl.flock(owner_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        owner_lock.close()
        raise RuntimeError("console scheduler owns batch lifecycle; use the console batch controls") from None
    global_lock = None
    local_lock = None
    try:
        global_lock = acquire_global_dispatch_lock(namespace=NAMESPACE,
            wait_for_queue=args.wait_for_queue or NAMESPACE != "main",
            poll_seconds=args.poll_seconds)
        local_lock = (STATE_DIR / "coordinator.lock").open("a+")
        try:
            fcntl.flock(local_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another coordinator instance for this manifest is already running") from None
        checkpoint_existed = CHECKPOINT.is_file()
        verify_cot_registration_not_superseded(manifest)
        if manifest.get("supersedes") and not checkpoint_existed:
            verify_aggregate_first_dispatch_unstarted(manifest)
        checkpoint = load_checkpoint()
        if checkpoint.get("manifest_sha256") not in (None, manifest["manifest_sha256"]):
            raise RuntimeError("Checkpoint belongs to another manifest; manual reconciliation required")
        if checkpoint.get("halted"):
            raise RuntimeError("Checkpoint is halted for review; reconcile its report before resuming")
        while checkpoint.get("next_batch", 1) <= len(manifest["batches"]):
            batch = manifest["batches"][checkpoint["next_batch"] - 1]
            cohort = cohort_control_dir(batch)
            active = checkpoint.get("active_batch")
            if (cohort / "CANCEL").exists() and not active:
                checkpoint.setdefault("cancelled_batches", {})[str(batch["number"])] = {
                    "at": now(), "reason": "operator_cancelled_before_dispatch"}
                checkpoint["next_batch"] = batch["number"] + 1
                save_checkpoint(checkpoint)
                continue
            if (cohort / "PAUSE").exists() and not active:
                time.sleep(max(1, args.poll_seconds))
                continue
            if active:
                if active.get("number") != batch["number"] or active.get("batch_sha256") != batch["sha256"]:
                    raise RuntimeError("Checkpoint active batch differs from fixed manifest")
                if (active.get("keys") != batch["keys"]
                        or active.get("origin_family_ids") != batch["family_ids"]
                        or active.get("fingerprints") != {k: v["fingerprint"] for k, v in batch["idea_snapshots"].items()}):
                    raise RuntimeError("Checkpoint keys/family IDs/fingerprints differ from fixed manifest")
                if not active.get("plan_id"):
                    reconcile_uncertain_submission(manifest, batch, checkpoint)
                    active = checkpoint.get("active_batch") or {}
                verify_batch_still_eligible(batch, allow_imported_plan_id=active.get("plan_id"))
            else:
                start_batch(manifest, batch, checkpoint)
            wait_for_batch(manifest, batch, checkpoint, args.poll_seconds)
            if (cohort / "CANCEL").exists():
                checkpoint.setdefault("cancelled_batches", {})[str(batch["number"])] = {
                    "at": now(), "reason": "operator_cancelled_after_safe_completion",
                    "plan_id": (checkpoint.get("completed", {}).get(str(batch["number"])) or {}).get("plan_id")}
                save_checkpoint(checkpoint)
        print(f"All fixed batches completed for namespace {NAMESPACE}.")
        return 0
    finally:
        if local_lock is not None:
            local_lock.close()
        if global_lock is not None:
            global_lock.close()
        fcntl.flock(owner_lock, fcntl.LOCK_UN)
        owner_lock.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted. Checkpoint is preserved; rerun with the same approved hash to resume.", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:
        print(f"Stopped safely: {exc}", file=sys.stderr)
        raise SystemExit(2)
