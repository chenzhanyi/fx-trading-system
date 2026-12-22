"""Connect frozen class-B strategies to the registered first-round tuning workflow."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from threading import Lock, RLock, Thread

from ..operations.admission import AdmissionClosed
from ..operations.batches import BatchOperations, _canonical_sha
from ..operations import tune_batch
from ..operations.tune_batch import JOB_ID_RE, TERMINAL, TuneBatchError, TuneBatchRunner
from ..screen import batch_state, tune_gate
from ..screen.core import submission_snapshot, validation_log_path, validation_pending_path, validation_use_count
from ..stratgen.freeze import VERIFY_NAME, freeze_status, read_verify
from . import api
from .screen_jobs import FINGERPRINT, _batch_screen_timeframe, admissible, strategy_snapshot

IDENTITY = ("version", *FINGERPRINT)
UNREAD = object()
LABELS = {
    "waiting": "待登記調優", "pending": "調優已登記", "grid": "首輪網格調優", "scan": "非核心參數掃描",
    "mark": "整理參數結果", "retune": "鎖定高原參數", "screen": "待送正式篩選", "done": "已選參送篩",
    "first_batch_fail": "第一批未找到高原", "review": "搜尋方案待複審", "held": "暫緩調優",
    "paused": "調優已暫停", "error": "調優執行異常", "refused": "登記方案未通過檢查",
    "manual": "已登記調優批次", "auto_off": "自動篩選已關閉", "candidate_not_selected": "人工候選未通過正式高原",
}
REGISTRY_ERRORS = (OSError, TypeError, ValueError, KeyError, AttributeError, TuneBatchError, subprocess.SubprocessError)
# 用戶 2026-12-06 裁定：人工 `fx strategy retune` 升出的版本不經自動登記接回正式送篩；
# 第一批已排除的家族只能經研究提名改參數重試。
MANUAL_UPGRADE = "人工升版的版本不能自動調優送篩；如需改參數重試，請經研究提名。"
LATER_VERSION = "此家族較早的版本已登記正式調優，新版本只能沿用原調優收據或經研究提名，不自動重新調優。"
UNVERIFIED_UPGRADE = "升版紀錄無法與 Git 已提交原件核對，暫緩自動調優。"
_RESEARCH_RATIONALE = re.compile(r"人工提名調參段研究 \S+ 案例 \S+，收據 (docs/research-promotions/[^；\s]+\.json)；")


def _status(state, message=""):
    return {"state": state, "label": LABELS[state], "message": message, "reviewable": state == "review"}


def _grid_progress(batch, code, current, grid):
    """Only offer the original formal grid when the live batch belongs to this freeze."""
    batch_id = grid.get("batch_id")
    if (not isinstance(batch_id, str) or not JOB_ID_RE.fullmatch(batch_id) or batch.get("id") != batch_id
            or batch.get("strategy") != code or batch.get("basis") != "screen"
            or type(batch.get("version")) is not int
            or batch.get("client_ref") != grid.get("client_ref")
            or not re.fullmatch(rf"tb-[0-9a-f]{{12}}-{re.escape(code)}-grid", str(batch.get("client_ref")))
            or any(not current.get(k) or batch.get(k) != current[k] for k in IDENTITY)):
        return None
    memory = batch.get("can_retry_memory") is True
    progress = {"id": batch_id, "status": batch.get("status"), "memory": memory, "can_retry_memory": memory,
                "can_retry_failed": batch.get("can_retry_failed") is True, "client_ref": batch["client_ref"]}
    blocked = batch.get("retry_blocked_reason")
    if isinstance(blocked, str) and blocked:
        progress.update(retry_blocked_reason=blocked, memory=False, can_retry_memory=False, can_retry_failed=False)
    return progress


@lru_cache(maxsize=384)
def _json_at(path, signature):
    return json.loads(path.read_bytes())


def _document(path):
    if path.is_symlink():
        raise ValueError(f"檔案不可為符號連結：{path.name}")
    st = path.stat()
    return _json_at(path, (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


def _parse_plan(raw):
    plan = json.loads(raw)
    if not isinstance(plan, dict) or plan.get("schema") != "tune_batch_manifest_v1":
        return None, None
    return plan, _canonical_sha(plan)


@lru_cache(maxsize=512)
def _plan_at(path, signature, oid):
    raw = path.read_bytes()
    blob = b"blob " + str(len(raw)).encode() + b"\0" + raw
    if hashlib.new("sha256" if len(oid) == 64 else "sha1", blob).hexdigest() != oid:
        raise TuneBatchError(f"已登記搜尋方案與提交內容不一致：{path.name}")
    return _parse_plan(raw)


@lru_cache(maxsize=128)
def _saved_plan(root, oid):
    result = subprocess.run(["git", "-C", str(root), "cat-file", "blob", oid],
                            capture_output=True, timeout=10, check=True)
    return _parse_plan(result.stdout)


def _identity(freeze):
    return tuple(freeze.get(k) for k in IDENTITY)


def _committed_plans(root, sources):
    """Read the registered paths in one Git query, including on a large strategy catalog."""
    if not (root / ".git").exists():
        return {}
    docs = root / "docs"
    extra = sorted(p.relative_to(root).as_posix() for p in sources if not p.is_relative_to(docs))
    result = subprocess.run(["git", "-C", str(root), "--literal-pathspecs", "ls-tree", "-rz", "HEAD", "--", "docs", *extra],
                            capture_output=True, timeout=10, check=True)
    files = {}
    for record in filter(None, result.stdout.split(b"\0")):
        meta, rel = record.split(b"\t", 1)
        mode, kind, digest = meta.decode().split()
        path = root / rel.decode()
        if (kind == "blob" and mode.startswith("100") and
                (path in sources or path.is_relative_to(docs / "auto-tune") or
                 path.parent == docs and path.match("B類調優批次-*.json"))):
            files[path] = digest
    return files


def _class_b(directory):
    if directory.is_symlink():
        return None
    try:
        current = _document(directory / "凍結.json")["current"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    meta = current.get("screen_v2") if isinstance(current, dict) else None
    if (isinstance(meta, dict) and meta.get("classification") == "B"
            and type(current.get("version")) is int and current["version"] > 0
            and all(batch_state.valid_digest(current.get(k)) for k in FINGERPRINT)):
        return current
    return None


class _Registry:
    """Index existing registered plans and their receipts once per scan or catalog request."""

    def __init__(self, root):
        self.root = root
        self.plans = {}
        self.missing_sources = set()
        self.unavailable_paths = set()
        self.retune_locks = {}
        self.digests = {}
        self.research = set()
        self.manifests = ()
        self._provenance = {}
        self._provenance_lock = Lock()
        states = root / ".cache" / "tune-batch"
        sources = {}
        for path in states.glob("*/state.json"):
            raw = _document(path)
            if not isinstance(raw, dict) or not isinstance(raw.get("strategies"), dict):
                raise TuneBatchError("調優批次執行紀錄格式不符。")
            rel = raw.get("manifest_path")
            candidate = (root / rel).resolve() if isinstance(rel, str) and rel else None
            if not candidate or not candidate.is_relative_to(root) or candidate == root:
                self.missing_sources.update(raw["strategies"])
                continue
            sources.setdefault(candidate, set()).update(raw["strategies"])
        tracked = _committed_plans(root, sources)
        self.manifests = tuple(sorted(tracked))
        for missing in sources.keys() - tracked.keys():
            self.missing_sources.update(sources[missing])
        for path, oid in tracked.items():
            try:
                if path.resolve() != path:
                    raise TuneBatchError("登記清單不能是符號連結。")
                plan, digest = _plan_at(path, api._file_stat_signature(path.stat()), oid)
            except (OSError, TuneBatchError):
                # The committed version still reserves its members until its working copy is restored.
                plan, digest = _saved_plan(root, oid)
                self.unavailable_paths.add(path)
            if plan is None:
                continue
            self.digests[path] = digest
            if plan.get("research_candidate"):
                self.research.add(path)
            state_dir = states / digest[:12]
            saved = _document(state_dir / "state.json") if (state_dir / "state.json").exists() else {}
            if saved and saved.get("manifest_sha256") != digest:
                raise TuneBatchError(f"調優清單與執行記錄不符：{path.name}")
            for entry in plan["strategies"]:
                code = entry["code"]
                stage = saved.get("strategies", {}).get(code, {})
                item = (path, entry, stage, (state_dir / "pause.json").exists())
                versions = {entry["version"], (stage.get("screen") or {}).get("version"),
                            (stage.get("retune") or {}).get("to_version")}
                # A crash may fall between the committed retune and writing its receipt. The
                # runner verifies the retune's provenance before adopting the next version.
                if stage.get("phase") == "retune":
                    versions.add(entry["version"] + 1)
                    if path.is_relative_to(root / "docs" / "auto-tune") and len(plan["strategies"]) == 1:
                        self.retune_locks[path] = state_dir / "runner.lock"
                for version in versions - {None}:
                    self.plans.setdefault((code, version), []).append(item)

    def find(self, code, current):
        if code in self.missing_sources:
            return None, "既有批次缺少原始登記清單，請先核對原始收據。"
        matches = self.plans.get((code, current["version"]), [])
        if len(matches) > 1:
            # A prior refused preflight may have a corrected, registered successor.
            accepted = [m for m in matches if m[2].get("phase") != "refused"]
            if len(accepted) != 1:
                return None, "此版本有多份已登記方案，請核對原始收據。"
            matches = accepted
        if not matches:
            # A selected version can survive the loss of its runner checkpoint.
            # Its committed upgrade refers to the original grid; avoid tuning it again.
            previous = self.plans.get((code, current["version"] - 1), ())
            if previous:
                upgrade = self.root / "strategies" / code / f"screen_v2_upgrade_{code}_v{current['version']}.json"
                if upgrade.is_file():
                    try:
                        reason = _document(upgrade)
                        if not isinstance(reason, dict):
                            raise ValueError("invalid upgrade record")
                    except (OSError, ValueError):
                        return None, "調優升版紀錄無法讀取，請先核對原始收據。"
                    if (reason.get("change_category") == "rule_parameter_adjustment"
                            and reason.get("target_version_id") == f"{code}:v{current['version']}"
                            and any(path.relative_to(self.root).as_posix() in str(reason.get("rationale", ""))
                                    for path, *_ in previous)):
                        return None, "此版本已由原調優清單升版，請核對原批次執行收據。"
            return None, None
        match = matches[0]
        if match[0] in self.unavailable_paths:
            return None, "已登記的搜尋方案缺失或與提交內容不同，請核對原始登記清單。"
        entry = match[1]
        if entry["version"] == current["version"] and any(
                entry.get(k) and entry[k] != current.get(k) for k in FINGERPRINT):
            return None, "此版本與既有搜尋方案的凍結指紋不同。"
        return match, None

    @classmethod
    def load(cls, root):
        """Reuse the index while Git HEAD, every runner checkpoint and the read plans are unchanged."""
        root = Path(root)
        key = _registry_key(root)
        if key is not None:
            with _REGISTRY_LOCK:
                hit = _REGISTRY_CACHE.get(root)
            if hit and hit[0] == key and hit[1] == _manifest_key(hit[2].manifests):
                return hit[2]
        registry = cls(root)
        if key is not None:
            with _REGISTRY_LOCK:
                _REGISTRY_CACHE[root] = (key, _manifest_key(registry.manifests), registry)
        return registry

    def retuning(self, path):
        """Read the runner's owner note. Never touch the lock: a probe must not block a CLI run."""
        lock_path = self.retune_locks.get(path)
        if not lock_path:
            return False
        owner = lock_path.with_name(tune_batch.OWNER_NAME)
        try:
            if owner.is_symlink():
                return False
            pid = json.loads(owner.read_bytes()).get("pid")
        except (OSError, ValueError, AttributeError):
            return False
        if type(pid) is not int or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    def earlier_plans(self, code, version):
        return [item for (c, v), items in self.plans.items() if c == code and type(v) is int and v < version
                for item in items]

    def provenance(self, directory, current):
        """None when a version without its own plan may be registered automatically; otherwise a hold notice."""
        code, version = directory.name, current["version"]
        record = directory / f"screen_v2_upgrade_{code}_v{version}.json"
        status = self.root / ".cache" / "research-promotions" / f"{code}-v{version - 1}.json"
        key = (code, version, _signature(record), _signature(status))
        with self._provenance_lock:
            if key in self._provenance:
                return self._provenance[key]
        result = self._check_provenance(directory, current, record, status)
        with self._provenance_lock:
            self._provenance[key] = result
        return result

    def _check_provenance(self, directory, current, record_path, status_path):
        code, version = directory.name, current["version"]
        if not record_path.exists() and not record_path.is_symlink():
            # The original frozen version. A later version without its own upgrade record
            # cannot inherit a family that already went through formal tuning.
            return LATER_VERSION if self.earlier_plans(code, version) else None
        try:
            rel = f"strategies/{code}/{record_path.name}"
            raw = record_path.read_bytes()
            if record_path.is_symlink() or tune_batch._git_head_blob(self.root, rel) != raw:
                return UNVERIFIED_UPGRADE
            record = json.loads(raw)
        except (OSError, ValueError, subprocess.SubprocessError):
            return UNVERIFIED_UPGRADE
        if (isinstance(record, dict) and record.get("change_category") == "tunable_range_migration"
                and record.get("from_strategy_code") == code and record.get("from_version") == version - 1
                and record.get("target_version_id") == f"{code}:v{version}"
                and isinstance(record.get("migration"), dict) and not self.earlier_plans(code, version)):
            # 2026-12-08 裁定：參數全固定的原版轉成可調參數的版本，理由文件已提交，照常自動登記調優。
            return None
        if (not isinstance(record, dict) or record.get("change_category") != "rule_parameter_adjustment"
                or record.get("from_strategy_code") != code or record.get("from_version") != version - 1
                or record.get("target_version_id") != f"{code}:v{version}"
                or not isinstance(record.get("rationale"), str)):
            return MANUAL_UPGRADE
        rationale = record["rationale"].strip()
        source = {k: record.get("from_" + k) for k in FINGERPRINT}
        if self._formal_runner(code, version, rationale, source) or self._research(code, version, rationale, status_path):
            return None
        return MANUAL_UPGRADE

    def _formal_runner(self, code, version, rationale, source):
        """The registered runner's deterministic reason names its committed plan and digest."""
        for path, entry, stage, _ in self.plans.get((code, version - 1), ()):
            if entry.get("version") != version - 1 or any(entry.get(k) and entry[k] != source[k] for k in FINGERPRINT):
                continue
            if stage.get("phase") in ("first_batch_fail", "candidate_not_selected", "refused", "pending", "grid"):
                continue
            digest = self.digests.get(path)
            if path in self.research or not digest:
                continue
            rel = path.relative_to(self.root).as_posix()
            explicit = entry.get("reason")
            if (isinstance(explicit, str) and explicit.strip() == rationale or not explicit
                    and f"批次清單 {rel}（sha256 {digest[:16]}）" in rationale
                    and rationale.startswith("B 類第一批：只在調參段")):
                return True
        return False

    def _research(self, code, version, rationale, status_path):
        """An approved, committed research nomination produced this exact upgrade."""
        match = _RESEARCH_RATIONALE.match(rationale)
        if not match or match[1] != f"docs/research-promotions/{code}-v{version - 1}.json":
            return False
        try:
            path = self.root / match[1]
            raw = path.read_bytes()
            if path.is_symlink() or tune_batch._git_head_blob(self.root, match[1]) != raw:
                return False
            nomination = json.loads(raw)
            progress = json.loads(status_path.read_bytes()) if not status_path.is_symlink() else {}
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return (isinstance(nomination, dict) and nomination.get("schema") == "manual_research_nomination_v1"
                and nomination.get("code") == code and nomination.get("target_version") == version
                and (nomination.get("source") or {}).get("version") == version - 1
                and nomination.get("rationale") == rationale and isinstance(progress, dict)
                and progress.get("request_sha256") == nomination.get("request_sha256")
                and progress.get("state") == "approved")


_REGISTRY_CACHE = {}
_REGISTRY_LOCK = Lock()


def _signature(path):
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _git_dir(root):
    dot = root / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():
        text = dot.read_text(encoding="utf-8").strip()
        if text.startswith("gitdir:"):
            found = Path(text[7:].strip())
            return found if found.is_absolute() else (root / found).resolve()
    return None


def _head_key(root):
    """The commit HEAD names, read from the ref files without starting Git."""
    try:
        git_dir = _git_dir(root)
        if git_dir is None:
            return None
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return (head,)
        ref = head[4:].strip()
        common = git_dir
        if (git_dir / "commondir").is_file():
            common = (git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()).resolve()
        for base in dict.fromkeys((git_dir, common)):
            if (base / ref).is_file():
                return head, (base / ref).read_text(encoding="utf-8").strip()
        # A packed ref changes the packed-refs file whenever it moves.
        return head, _signature(common / "packed-refs")
    except (OSError, UnicodeError):
        return None


def _registry_key(root):
    head = _head_key(root)
    if head is None:
        return None
    states = root / ".cache" / "tune-batch"
    rows = []
    for path in sorted(states.glob("*/state.json")):
        rows.append((path.parent.name, _signature(path), _signature(path.parent / "pause.json")))
    return head, tuple(rows)


def _manifest_key(paths):
    return tuple((path, _signature(path)) for path in paths)


class _ConsoleClient:
    def __init__(self, server):
        self.server = server

    def optimize_describe(self, code):
        return self.server.optimizer.describe(code)

    def optimize_get(self, code, batch_id):
        return self.server.optimizer.get(code, batch_id)

    def optimize_submit(self, code, body):
        return self.server.optimizer.submit(code, body)

    def retry_unstarted_uploads(self, code, batch_id, client_ref):
        return self.server.optimizer.retry_unstarted_uploads(code, batch_id, client_ref)

    def retry_failed_cases(self, code, batch_id, client_ref):
        return self.server.optimizer.retry_failed_cases(code, batch_id, client_ref)

    def screen_submit(self, items, worker="auto"):
        result = self.server.screen_jobs.submit_batch(items, worker, only_new=True)
        for job in result["jobs"]:
            receipt = self.server.screen_jobs.get(job["code"], job["version"], include_identity=True)
            if receipt and receipt["id"] == job["id"]:
                job.update({k: receipt.get(k) for k in FINGERPRINT})
        return result

    def screen_job(self, code):
        directory = self.server.app.strategies_dir / code
        frozen = freeze_status(directory)
        job = self.server.screen_jobs.get(code, frozen.get("version"), include_identity=True) or {}
        record = api._read_json(directory / "篩選記錄.json") or {}
        state = api._record_state(record, frozen)
        return {"state": "done" if state == "current" else "idle", **job,
                "code": code, "version": frozen.get("version"), "record_state": state,
                **{f"record_{k}": record.get(k) for k in IDENTITY}}


class FormalTuning:
    def __init__(self, server):
        self.server = server
        self.root = server.app.strategies_dir.parent.resolve()
        self.client = _ConsoleClient(server)
        self.registration_lock = RLock()
        self.notices = {}
        self._thread_lock = Lock()
        self._thread = None
        self.error = None
        from .research_promotion import ResearchPromotions
        self.promotions = ResearchPromotions(self)
        self.promotions.wake()

    def schedule(self, directories, hosts):
        # Retuning a selected centre may run verification. Keep that work off the
        # workstation heartbeat and away from the normal class-A dispatch queue.
        with self._thread_lock:
            if self.server._workstation_stop.is_set() or self._thread and self._thread.is_alive():
                return
            self._thread = Thread(target=self._run_scan, args=(directories, hosts),
                                  name="formal-tuning", daemon=True)
            self._thread.start()

    def _run_scan(self, directories, hosts):
        try:
            with self.server.admission_gate.work_lease("registered-class-b-tuning"):
                self.scan(directories, hosts, BatchOperations.screen_members(self.root / ".cache"))
            self.error = None
        except AdmissionClosed:
            pass
        except Exception as exc:
            self.error = "正式調優派工暫停，請核對清單及服務日誌。"
            print(f"正式調優派工：{type(exc).__name__}：{exc}", file=sys.stderr)

    def close(self):
        self.promotions.close()
        with self._thread_lock:
            thread = self._thread
        if thread:
            thread.join()

    def native_candidates(self, directories, batch_members=None):
        """Let idle dispatch submit selected batch members and runners submit standalone strategies."""
        claimed = self.promotions.claimed_codes()
        batch_members = batch_members or {}
        auto_dir = self.root / "docs" / "auto-tune"
        if not auto_dir.exists() and not claimed:
            return directories
        try:
            registry = _Registry.load(self.root)
        except REGISTRY_ERRORS:
            registry = None
        available = []
        for directory in directories:
            current = _class_b(directory)
            if current:
                if registry is None:
                    continue
                match, fault = registry.find(directory.name, current)
                if fault:
                    continue
                if directory.name in claimed:
                    # Active batch members use the ordinary idle-worker dispatcher. The runner
                    # subsequently adopts that exact receipt, including when its own POST deferred.
                    if (not match or match[3] or match[2].get("phase") not in ("screen", "done")
                            or tune_gate.untuned_b_reason(directory, current["version"]) is not None):
                        continue
                elif match and match[0] in registry.research and match[2].get("phase") != "done":
                    # A research manifest advances only under its own nomination.
                    continue
                elif match and match[0].is_relative_to(auto_dir) and match[2].get("phase") != "done":
                    member = batch_members.get(directory.name)
                    if (match[3] or match[2].get("phase") != "screen" or not member or member.get("archived")
                            or self._scope(directory, current, batch_members)):
                        continue
            elif directory.name in claimed:
                continue
            available.append(directory)
        return available

    def _scope(self, directory, frozen, members):
        if self.server.gen and getattr(self.server.gen, "is_active", lambda _: False)(directory.name):
            return "此策略仍在生成。"
        if directory.name not in members:
            return None
        member = members[directory.name]
        if (batch_state.member_cancelled(member, frozen) or
                member and member.get("batch") and batch_state.cancellation_requested(self.root / ".cache", member["batch"])):
            return "所屬批次已取消。"
        if member and member.get("archived"):
            return None
        if member and member.get("paused"):
            return "所屬批次已暫停，恢復後繼續調優。"
        if not _batch_screen_timeframe(directory, member, frozen):
            return "等待所屬批次恢復，並核對此版本的來源與校驗紀錄。"
        return None

    def _admission(self, directory, frozen, members, *, handoff=False):
        return self._scope(directory, frozen, members) or self._screen_evidence(directory, frozen, handoff=handoff)

    def retry_scope(self, batch):
        """Check the original registered scope even when an operator uses the direct retry endpoint."""
        code = batch["strategy"]
        directory = self.server.app.strategies_dir / code
        try:
            current = _class_b(directory)
            if (not current or current["version"] != batch["version"]
                    or any(batch.get(k) and current[k] != batch[k] for k in FINGERPRINT)):
                return "目前無法核對原調優的 B 類凍結版本。"
            members = BatchOperations.screen_members(self.root / ".cache")
            if blocked := self._scope(directory, current, members):
                return blocked
            registry = _Registry.load(self.root)
            match, fault = registry.find(code, current)
            if fault:
                return fault
            if not match:
                # A CLI runner may keep its checkpoint in a custom state directory. Its own
                # lock and pause gate govern dispatch; this check still observes batch cancellations.
                return None
            path, _, stage, paused = match
            if paused or path in registry.research and code not in self.promotions.claimed_codes():
                return "原調優清單或研究提名已暫停。"
            if not batch["client_ref"].startswith(f"tb-{registry.digests[path][:12]}-{code}-"):
                return "此版本的正式登記清單與原調優收據不符。"
            if stage:
                job = next((j for j in TuneBatchRunner._jobs(stage) if j.get("batch_id") == batch["id"]
                            and j.get("client_ref") == batch["client_ref"]), None)
                if (not job or stage.get("phase") not in (("grid", "error") if job["kind"] == "grid" else ("scan",))
                        or stage.get("phase") == "error" and not stage.get("resume")
                        or not tune_batch.matches_registered_grid(job["values"], batch["cases"],
                                                                  stage["preflight"]["defaults"])):
                    return "原調優流程已結束或登記的候選不符，請核對原批次。"
        except REGISTRY_ERRORS:
            return "暫時無法核對原調優清單和所屬批次。"
        return None

    def _screen_evidence(self, directory, frozen, *, handoff=False):
        rules = submission_snapshot()["rules"]
        if rules["mode"] != "v2":
            return "正式 B 類搜尋需要啟用兩輪制。"
        verify = None if (directory / VERIFY_NAME).is_symlink() else read_verify(directory)
        if (not verify or verify.get("passed") is not True or
                any(not frozen.get(k) or verify.get(k) != frozen[k] for k in FINGERPRINT)):
            return "缺少與凍結規則單和策略程式相符的通過校驗紀錄。"
        log = validation_log_path()
        _, checked, record, reasons = strategy_snapshot(directory.parent, directory.name, validation_log=log, rules=rules)
        if _identity(checked) != _identity(frozen):
            return "凍結版本已變更，等待重新核對。"
        reasons = [r for r in reasons if r != tune_gate.REASON]
        if handoff and (self.server.screen_jobs.active_for(directory.name) or api._record_state(record, frozen) == "current"):
            # Only a matching formal receipt can be adopted by the runner.
            return None
        if reasons:
            return "；".join(reasons)
        sheet, code = (frozen[k] for k in FINGERPRINT)
        if validation_use_count(log, directory.name, sheet, code) or validation_pending_path(log, directory.name, sheet, code).is_file():
            return "此凍結版本已有驗證段使用或預約紀錄，請核對原判。"
        if self.server.screen_jobs.get(directory.name, frozen["version"]) and not handoff:
            return "此版本已有篩選派工收據，請核對原流程。"
        return None

    def _view(self, directory, current, registry, members, *, detailed=False, record_state=None, tune_reason=UNREAD,
              claimed=None):
        code = directory.name
        match, fault = registry.find(code, current)
        if fault:
            return _status("error", fault), None
        if match:
            path, entry, stage, paused = match
            phase = stage.get("phase", "pending")
            reason = stage.get("error") or stage.get("waiting") or ""
            if (phase == "retune" and (stage.get("plateau") or {}).get("status") == "selected"
                    and all(batch_state.valid_digest(entry.get(k)) for k in FINGERPRINT) and registry.retuning(path)):
                return {**_status("retune", "正在鎖定選定參數並校驗新版本。"), "retune_in_progress": True,
                        "source_freeze": {k: entry[k] for k in IDENTITY}}, entry
            if path in registry.research and phase not in ("done", "first_batch_fail", "candidate_not_selected"):
                if claimed is None:
                    claimed = self.promotions.claimed_codes()
                if code not in claimed:
                    return _status("held", "研究提名已暫停或結束，此正式調優同步暫停，不會自動送篩。"), entry
            if phase not in TERMINAL:
                blocked = self._scope(directory, current, members)
                if paused or blocked:
                    member = members.get(code) or {}
                    return _status("paused" if paused or member.get("paused") else "held",
                                   blocked or "此調優批次已暫停。"), entry
                if not path.is_relative_to(self.root / "docs" / "auto-tune"):
                    return _status("manual", "已登記既有批次，沿用原批次執行進度。"), entry
                if not self.server.screen_jobs.auto_enabled:
                    return _status("auto_off", "開啟「空閒時自動篩選」後繼續。"), entry
            if phase in ("first_batch_fail", "screen", "done") and not paused:
                if tune_reason is UNREAD:
                    tune_reason = tune_gate.untuned_b_reason(directory, current["version"])
                expected = tune_gate.EXCLUDED_REASON if phase == "first_batch_fail" else None
                if tune_reason != expected:
                    return _status("error", "原始調優收據與此凍結版本的首輪成績無法相互核對。"), entry
            out = _status(phase if phase in LABELS else "error", reason)
            if phase == "error" and stage.get("resume"):
                out["message"] = f"{reason} 部分候選回測失敗，請核對原批次的重試狀態。".strip()
            # 核心為空＝凍結版本無可調數值參數，只以凍結預設值在調參段回測一次（2026-12-08 裁定）。
            fixed = isinstance(entry.get("core"), dict) and not entry["core"]
            if phase == "first_batch_fail":
                out["message"] = ("無可調參數，凍結預設值在調參段回測未達筆數下限或每筆期望不大於 0。" if fixed
                                  else "第一批資料未找到符合條件的參數高原。")
            if phase == "screen" or phase == "done":
                plateau, screen = stage.get("plateau") or {}, stage.get("screen") or {}
                if (plateau.get("status") != "selected" or not isinstance(plateau.get("params"), dict)
                        or (not plateau["params"] and not fixed) or screen.get("version") != current["version"]
                        or any(k in screen and screen[k] != current.get(k) for k in FINGERPRINT)
                        or (phase == "done" and not (screen.get("state") == "recorded" or
                            screen.get("state") == "submitted" and JOB_ID_RE.fullmatch(str(screen.get("job_id")))))):
                    return _status("error", "已登記批次的選參或送篩收據不完整，請核對該批紀錄。"), entry
                if screen.get("state") == "recorded":
                    record = api._read_json(directory / "篩選記錄.json")
                    if not isinstance(record, dict) or _identity(record) != _identity(current):
                        return _status("error", "送篩收據找不到相符的原始篩選記錄。"), entry
                out["message"] = (f"無可調參數，以凍結預設值回測合格，v{screen['version']} 沿用正式篩選與驗證門檻。"
                                  if fixed else f"選定 v{screen['version']} 的參數，沿用正式篩選與驗證門檻。")
                if phase == "screen" and (stuck := tune_batch.screen_stuck(screen)):
                    return {**_status("held", stuck), "selected_params": plateau["params"]}, entry
            grid = stage.get("grid") or {}
            batch_id = grid.get("batch_id")
            if phase == "grid" and not batch_id:
                out.update(label="等待調優空位", message=reason or (
                    "無可調參數，已登記以凍結預設值回測一次，等待可接調優的工作站或本機。" if fixed
                    else "搜尋方案已登記，等待可接調優的工作站或本機。"))
            out["selected_params"] = (stage.get("plateau") or {}).get("params")
            if phase == "scan" and detailed and stage.get("scans"):
                scans = stage["scans"]
                finished = sum(job.get("state") == "done" for job in scans.values())
                active = [name for name, job in scans.items() if job.get("state") in ("submitting", "submitted")]
                out["message"] = f"非核心參數掃描已完成 {finished}／{len(scans)} 項。"
                if active:
                    out["message"] += " 正在掃描 " + "、".join(active) + "。"
            # The grid may have been paused, invalidated, or requeued since the runner's checkpoint.
            track_grid = phase == "grid" or (phase == "error" and (
                (stage.get("resume") or {}).get("job") == "grid" or
                not stage.get("resume") and grid.get("state") == "failed" and "plateau" not in stage))
            if (detailed or track_grid) and isinstance(batch_id, str) and JOB_ID_RE.fullmatch(batch_id):
                saved = grid.get("state") in ("done", "failed") and isinstance(grid.get("cases"), list)
                if detailed:
                    out["worker"] = grid.get("worker")
                    if saved:
                        out.update(completed=len(grid["cases"]), total=len(grid["cases"]),
                                   failed=sum(c.get("status") == "failed" for c in grid["cases"]))
                elif phase == "grid":
                    out["grid_id"] = batch_id
                if track_grid or not saved:
                    try:
                        batch = self.server.optimizer.peek(code, batch_id)
                    except api.ApiError as exc:
                        if exc.status != 404:
                            raise
                        out["message"] = "調優候選的執行明細已無法取得，保留原批次紀錄。"
                        return out, entry
                    else:
                        if detailed:
                            out.update(completed=batch.get("completed"), total=batch.get("total"),
                                       failed=batch.get("failed", 0), worker=batch.get("worker") or "local")
                        if track_grid and (progress := _grid_progress(batch, code, current, grid)):
                            out.update(grid_progress=progress, failed=batch.get("failed", 0))
                            if blocked := progress.get("retry_blocked_reason"):
                                out["message"] = blocked
                                return out, entry
                if detailed and phase == "grid" and out.get("total"):
                    if out["failed"]:
                        scored = out["completed"] - out["failed"]
                        out["message"] = f"調參段候選已有成績 {scored}／{out['total']} 組，執行失敗 {out['failed']} 組。"
                        if stage.get("waiting"):
                            out["message"] += " " + stage["waiting"]
                    else:
                        out["message"] = f"調參段候選已完成 {out['completed']}／{out['total']} 組。"
            return out, entry
        if record_state is None:
            rec = api._read_json(directory / "篩選記錄.json")
            record_state = api._record_state(rec, dict(current, status="frozen"))
        if record_state == "current":
            return _status("held", "同一凍結版本已有篩選紀錄，保留原判並等待人工處置。"), None
        if held := registry.provenance(directory, current):
            return _status("held", held), None
        blocked = self._scope(directory, current, members)
        if blocked:
            return _status("paused" if (members.get(code) or {}).get("paused") else "held", blocked), None
        notice = self.notices.get((code, _identity(current)))
        if notice:
            return notice.copy(), None
        if not self.server.screen_jobs.auto_enabled:
            return _status("auto_off", "開啟「空閒時自動篩選」後，系統會登記候選範圍。"), None
        return _status("waiting", "依凍結規則單登記搜尋方案，有可用算力時自動開始。"), None

    def catalog(self, rows):
        registry = members = None
        try:
            registry = _Registry.load(self.root)
            members = BatchOperations.screen_members(self.root / ".cache")
        except REGISTRY_ERRORS:
            pass
        claimed = self.promotions.claimed_codes() if registry is not None and registry.research else None
        for row in rows:
            directory = self.server.app.strategies_dir / row["code"]
            current = _class_b(directory)
            if current and row.get("freeze", {}).get("status") == "frozen":
                out = _status("error", "無法核對已登記的調優清單或批次紀錄。")
                if members is not None:
                    try:
                        out, _ = self._view(directory, current, registry, members, record_state=row["record_state"],
                                            tune_reason=row.get("tune_required", UNREAD), claimed=claimed)
                    except REGISTRY_ERRORS:
                        pass
                row["formal_tuning"] = out

    def detail(self, code, *, parameters=True):
        from ..operations.tune_registration import sheet_parameters
        directory = self.server.app.strategies_dir / code
        current = _class_b(directory)
        if not current:
            raise api.ApiError(404, "此策略沒有 B 類凍結版本")
        try:
            out, entry = self._view(directory, current, _Registry.load(self.root),
                                    BatchOperations.screen_members(self.root / ".cache"), detailed=parameters)
        except REGISTRY_ERRORS:
            out, entry = _status("error", "無法核對已登記的調優清單或批次紀錄。"), None
        if not parameters:
            return out
        rows = []
        if out["state"] == "review":
            try:
                rows = sheet_parameters(directory)
            except REGISTRY_ERRORS as exc:
                out = _status("error", f"無法讀取凍結參數表：{exc}")
        return {**out, "code": code, **{k: current[k] for k in IDENTITY}, "plan": entry,
                "reviewable": out["reviewable"] and any(p.get("adjustable") for p in rows), "parameters": rows}

    def review(self, code, body):
        from ..operations.tune_registration import (TuneRegistrationError, TuneRegistrationStorageError,
                                                    build_entry, register, sheet_parameters)
        keys = {"core", "non_core_scan", "constraints"}
        if not isinstance(body, dict) or set(body) != set(IDENTITY) | keys or type(body["version"]) is not int:
            raise api.ApiError(400, "請提供凍結版本、兩個指紋、候選取值及參數約束")
        directory = self.server.app.strategies_dir / code
        with self.registration_lock:
            current = _class_b(directory)
            if not current or _identity(current) != _identity(body):
                raise api.ApiError(409, "凍結版本已變更，請重新載入搜尋方案")
            try:
                members = BatchOperations.screen_members(self.root / ".cache")
                registry = _Registry.load(self.root)
                match, _ = registry.find(code, current)
                if getattr(self.server.app, "research_owner_fd", None) is not None and match:
                    path, entry, *_ = match
                    if (path.is_relative_to(self.root / "docs" / "auto-tune")
                            and _document(path).get("registration") == "reviewed"
                            and _identity(entry) == _identity(current)
                            and build_entry(directory, override={k: body[k] for k in keys}) == entry):
                        return self.detail(code)
                view, _ = self._view(directory, current, registry, members)
            except REGISTRY_ERRORS as exc:
                raise api.ApiError(409, "無法核對調優清單或所屬批次") from exc
            if not view["reviewable"] or (reason := self._admission(directory, current, members)):
                raise api.ApiError(409, view["message"] if not view["reviewable"] else reason)
            if reason := _Registry.load(self.root).provenance(directory, current):
                raise api.ApiError(409, reason)
            try:
                if not any(p.get("adjustable") for p in sheet_parameters(directory)):
                    raise api.ApiError(409, "此凍結版本沒有可登記的數值參數。")
                register(self.root, directory, current, override={k: body[k] for k in keys})
            except TuneRegistrationStorageError as exc:
                raise api.ApiError(503, str(exc)) from None
            except (TuneRegistrationError, TuneBatchError, ValueError) as exc:
                raise api.ApiError(400, str(exc)) from None
            self.notices.pop((code, _identity(current)), None)
        self.server._workstation_wake.set()
        return self.detail(code)

    def scan(self, directories, hosts, members):
        from ..operations.tune_registration import TuneRegistrationError, TuneRegistrationStorageError, register, sheet_parameters
        registry = _Registry.load(self.root)
        claimed = self.promotions.claimed_codes()
        paths = set()
        auto_dir = self.root / "docs" / "auto-tune"
        for directory in directories:
            if directory.name in claimed:
                continue
            if not self.server.screen_jobs.auto_enabled or self.server._workstation_stop.is_set():
                return
            current = _class_b(directory)
            if not current:
                continue
            code, key = directory.name, (directory.name, _identity(current))
            with self.registration_lock:
                if code in self.promotions.claimed_codes():
                    continue
                match, fault = registry.find(code, current)
                if fault:
                    continue
                if match:
                    path, _, stage, paused = match
                    # A paused or finished research nomination also stops its formal manifest.
                    if (path.is_relative_to(auto_dir) and not paused and path not in registry.research
                            and (stage.get("phase") not in TERMINAL or stage.get("resume"))):
                        paths.add(path)
                    continue
                try:
                    # Batch readiness is checked live by detail and may change before the next scan.
                    if self._scope(directory, current, members):
                        continue
                    blocked = registry.provenance(directory, current) or self._screen_evidence(directory, current)
                except (api.ApiError, OSError, ValueError) as exc:
                    self.notices[key] = _status("error", str(exc))
                    continue
                if blocked:
                    self.notices[key] = _status("held", blocked)
                    continue
                if self.notices.get(key, {}).get("state") == "review":
                    continue
                try:
                    paths.add(register(self.root, directory, current))
                    self.notices.pop(key, None)
                except TuneRegistrationStorageError as exc:
                    self.notices[key] = _status("error", str(exc))
                except TuneRegistrationError as exc:
                    try:
                        reviewable = any(p.get("adjustable") for p in sheet_parameters(directory))
                    except REGISTRY_ERRORS as read_error:
                        self.notices[key] = _status("error", f"無法讀取凍結參數表：{read_error}")
                    else:
                        self.notices[key] = {**_status("review", str(exc)), "reviewable": reviewable}
                except (TuneBatchError, ValueError, OSError) as exc:
                    self.notices[key] = _status("error", str(exc))
        if not paths:
            return
        occupied = self.server.optimizer.occupied_workers()
        probes = {h["id"]: h for h in hosts if h.get("state") == "ready" and h.get("enabled", True)
                  and h.get("research_enabled", True) and admissible(h)}

        def choose_worker(code, allowed):
            for worker in [*probes, "local"]:
                if (worker in allowed and worker not in occupied
                        and self.server.compute_pool.can_start(worker, "optimize", probe=probes.get(worker))):
                    occupied.add(worker)
                    # A pre-launch upload failure may have moved to this slot earlier in the same scan.
                    if worker in self.server.optimizer.occupied_workers():
                        continue
                    return worker
            return None

        def can_submit(code, version):
            directory = self.server.app.strategies_dir / code
            current = _class_b(directory)
            if (not self.server.screen_jobs.auto_enabled or self.server._workstation_stop.is_set()
                    or self.server._admission_closed or not current or current["version"] != version):
                return False
            latest_members = BatchOperations.screen_members(self.root / ".cache")
            stage = (runner.state["strategies"].get(code) or {}).get("phase")
            return (code not in self.promotions.claimed_codes() and
                    not self._admission(directory, current, latest_members, handoff=stage == "screen"))

        failures = []
        for path in sorted(paths):
            try:
                runner = TuneBatchRunner(path, repo_root=self.root, client=self.client, progress=lambda _: None)
                runner.tick(choose_worker=choose_worker, can_submit=can_submit)
            except REGISTRY_ERRORS as exc:
                failures.append(f"{path.name}：{exc}")
        if failures:
            raise TuneBatchError("；".join(failures))
