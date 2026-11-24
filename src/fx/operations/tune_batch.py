"""B 類調優批次執行器（2026-11-23 篩選改進計劃第二節 B 類、第七節裁定）。

吃一份已提交進倉庫、不可變的批次清單（JSON，帶 manifest_sha256），逐份策略：
  預檢 → 提交調優批次（手動網格、篩選口徑，Windows 工作站輪流分派、全局併發上限）→ 等結果
  → 高原中心選參（fx.tuning.plateau）→ 非核心參數逐個單獨掃描 → 「可擴充參數」標記（fx.tuning.expand）
  → 升版凍結（fx.stratgen.retune）→ 經分析平台的篩選任務接口送篩 → 記錄。

- 只用調參段：調優批次的起訖取 settings 的 tune 段，回來的批次再核對一次；本執行器從不讀篩選記錄，
  送篩只記任務代號與狀態，自己的記錄裡沒有任何驗證段成績。
- 續跑：檢查點 state.json（原子寫）在狀態目錄；每一步冪等（調優批次帶 client_ref，提交中斷後先認領再重送；
  升版前先看是否已升到目標版本；送篩中斷後先查該版本是否已有任務）。
- 暫停：`pause` 寫一個暫停標記，執行中的 `run` 在下一個安全點保存並退出；再 `run` 從檢查點接著跑。
- 調優與篩選都經分析平台的 HTTP 接口（同一個平台進程管隊列，避免兩個調度器搶同一個隊列目錄）。

清單格式（schema = tune_batch_manifest_v1）：
{
  "schema": "tune_batch_manifest_v1", "manifest_id": "...",
  "workers": ["windows-office", "windows-mt4"],     # 輪流分派；可省略
  "max_concurrent": 2,                              # 同時在跑的調優批次上限；可省略（=工作站數）
  "rules": {"min_trades": 20, "radius": 2, "min_fraction": 0.7, "expand_ratio": 0.2},   # 可省略
  "strategies": [
    {"code": "...", "version": 1, "symbol": "EURUSD",
     "core": {"p1": [..], "p2": [..]},              # 核心參數網格（2–3 個；每份最多 32 組含基準）
     "non_core_scan": {"p3": [..]},                 # 非核心參數單獨掃描值（其他參數在凍結預設值）
     "constraints": ["min_box_bars < max_box_bars"],
     "range_source": {"p1": "原作者", "p2": "AI補完"},
     "reason": "..."}                               # 可省略：預設由清單雜湊生成（須確定性，理由登記不可改）
  ],
  "manifest_sha256": "<對其餘內容的 canonical JSON 的 sha256>"
}
"""
from __future__ import annotations

import ast
import itertools
import json
import math
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .batches import _canonical_sha

SCHEMA = "tune_batch_manifest_v1"
DEFAULT_WORKERS = ("windows-office", "windows-mt4")
DEFAULT_RULES = {"min_trades": 20, "radius": 2, "min_fraction": 0.7, "expand_ratio": 0.2}
MAX_CASES = 32
TERMINAL = {"done", "refused", "first_batch_fail", "error"}
STATE_NAME = "state.json"
PAUSE_NAME = "pause.json"
EVENTS_NAME = "events.jsonl"
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")


class TuneBatchError(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _num(x) -> bool:
    return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(float(x))


def _atomic_write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True, allow_nan=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ── 約束 ────────────────────────────────────────────────
_CMP = {ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b, ast.Gt: lambda a, b: a > b,
        ast.GtE: lambda a, b: a >= b, ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b}
_BIN = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b}


def constraint_names(expr: str) -> set[str]:
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        raise TuneBatchError(f"約束寫法不對：{expr!r}") from None
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}


def eval_constraint(expr: str, params: dict) -> bool:
    """只允許比較、四則、數字與參數名、and/or/not；其他語法一律拒絕。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        raise TuneBatchError(f"約束寫法不對：{expr!r}") from None

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and _num(node.value):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in params:
                raise TuneBatchError(f"約束 {expr!r} 引用了未知參數 {node.id}")
            return params[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -ev(node.operand)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not ev(node.operand)
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
            return _BIN[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.BoolOp):
            vals = [ev(v) for v in node.values]
            return all(vals) if isinstance(node.op, ast.And) else any(vals)
        if isinstance(node, ast.Compare) and all(type(op) in _CMP for op in node.ops):
            left = ev(node.left)
            for op, right_node in zip(node.ops, node.comparators):
                right = ev(right_node)
                if not _CMP[type(op)](left, right):
                    return False
                left = right
            return True
        raise TuneBatchError(f"約束 {expr!r} 含不允許的寫法")
    return bool(ev(tree))


# ── 清單 ────────────────────────────────────────────────
def _git_head_blob(repo_root: Path, rel: str) -> bytes | None:
    r = subprocess.run(["git", "-C", str(repo_root), "cat-file", "blob", f"HEAD:{rel}"], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def load_manifest(path, repo_root) -> tuple[dict, str]:
    path, repo_root = Path(path), Path(repo_root).resolve()
    if path.is_symlink() or not path.is_file():
        raise TuneBatchError("批次清單不存在或是符號連結")
    raw = path.read_bytes()
    try:
        rel = path.resolve().relative_to(repo_root).as_posix()
    except ValueError:
        raise TuneBatchError("批次清單必須在倉庫內") from None
    if _git_head_blob(repo_root, rel) != raw:
        raise TuneBatchError("批次清單尚未提交，或與 Git HEAD 裡的版本不同；先提交再跑")
    try:
        data = json.loads(raw)
    except ValueError:
        raise TuneBatchError("批次清單不是有效 JSON") from None
    if not isinstance(data, dict):
        raise TuneBatchError("批次清單格式不對")
    try:
        sha = _canonical_sha(data)
    except ValueError:
        raise TuneBatchError("批次清單的 manifest_sha256 與內容不符") from None
    validate_manifest(data)
    return data, sha


def validate_manifest(data: dict) -> None:
    if data.get("schema") != SCHEMA:
        raise TuneBatchError(f"schema 應為 {SCHEMA}")
    if not isinstance(data.get("manifest_id"), str) or not data["manifest_id"].strip():
        raise TuneBatchError("缺 manifest_id")
    workers = data.get("workers", list(DEFAULT_WORKERS))
    if not isinstance(workers, list) or not workers or not all(isinstance(w, str) and w for w in workers) \
            or len(set(workers)) != len(workers):
        raise TuneBatchError("workers 應為不重複的工作站代號清單")
    cap = data.get("max_concurrent", len(workers))
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise TuneBatchError("max_concurrent 應為正整數")
    rules = data.get("rules", {})
    if not isinstance(rules, dict) or set(rules) - set(DEFAULT_RULES):
        raise TuneBatchError(f"rules 只能有 {sorted(DEFAULT_RULES)}")
    items = data.get("strategies")
    if not isinstance(items, list) or not items:
        raise TuneBatchError("strategies 不能為空")
    seen = set()
    allowed = {"code", "version", "symbol", "core", "non_core_scan", "constraints", "range_source", "reason"}
    for item in items:
        if not isinstance(item, dict) or set(item) - allowed:
            raise TuneBatchError(f"策略條目只能有 {sorted(allowed)}")
        code = item.get("code")
        if not isinstance(code, str) or not CODE_RE.fullmatch(code) or code in seen:
            raise TuneBatchError(f"策略代號不對或重複：{code!r}")
        seen.add(code)
        if isinstance(item.get("version"), bool) or not isinstance(item.get("version"), int) or item["version"] < 1:
            raise TuneBatchError(f"{code} 的 version 應為正整數")
        for key in ("core", "non_core_scan"):
            axes = item.get(key, {} if key == "non_core_scan" else None)
            if not isinstance(axes, dict) or (key == "core" and not axes):
                raise TuneBatchError(f"{code} 的 {key} 應為 {{參數: [取值...]}}")
            for name, values in axes.items():
                if not isinstance(values, list) or not values:
                    raise TuneBatchError(f"{code} 的 {key}.{name} 應為非空清單")
        if not isinstance(item.get("constraints", []), list) or not all(
                isinstance(c, str) for c in item.get("constraints", [])):
            raise TuneBatchError(f"{code} 的 constraints 應為字串清單")
        if "reason" in item and (not isinstance(item["reason"], str) or not item["reason"].strip()):
            raise TuneBatchError(f"{code} 的 reason 不能為空")


def manifest_rules(data: dict) -> dict:
    return {**DEFAULT_RULES, **(data.get("rules") or {})}


# ── 預檢 ────────────────────────────────────────────────
def _axis_values(code, name, values, p, default, rng):
    if isinstance(default, bool):
        raise TuneBatchError(f"{code}：{name} 是開關／類別型參數，不調")
    if rng is None or rng[0] == rng[1]:
        raise TuneBatchError(f"{code}：{name} 的允許範圍是「{p.range_raw}」（固定），不調")
    is_int = isinstance(default, int)
    out = []
    for v in values:
        if not _num(v):
            raise TuneBatchError(f"{code}：{name} 的取值 {v!r} 不是數字（類別型參數不調）")
        if is_int and (not isinstance(v, int) or isinstance(v, bool)):
            raise TuneBatchError(f"{code}：{name} 是整數參數，網格取值 {v!r} 不是整數")
        if not rng[0] <= v <= rng[1]:
            raise TuneBatchError(f"{code}：{name} 的取值 {v} 不在允許範圍 {p.range_raw} 內")
        out.append(v)
    if len({float(v) for v in out}) != len(out):
        raise TuneBatchError(f"{code}：{name} 的網格有重複取值")
    return out


def preflight(entry: dict, *, strategies_dir, repo_root) -> dict:
    """B 類兩輪制來源、版本一致、網格在範圍與型別內、約束成立、無類別型參數。返回預設值等資訊。"""
    from ..stratgen.freeze import freeze_status, read_freeze
    from ..stratgen.retune import check_frozen_committed, read_defaults
    from ..stratgen.sheet import param_default, param_range, parse

    code = entry["code"]
    code_dir = Path(strategies_dir) / code
    if code_dir.is_symlink() or not code_dir.is_dir():
        raise TuneBatchError(f"{code}：找不到策略目錄")
    status = freeze_status(code_dir)
    if status["status"] != "frozen" or status.get("deps_changed"):
        raise TuneBatchError(f"{code}：不是乾淨的凍結狀態（{status.get('label')}）")
    if status["version"] != entry["version"]:
        raise TuneBatchError(f"{code}：目前凍結 v{status['version']}，清單寫的是 v{entry['version']}")
    current = (read_freeze(code_dir) or {}).get("current") or {}
    v2 = current.get("screen_v2")
    if not isinstance(v2, dict) or v2.get("classification") != "B":
        raise TuneBatchError(f"{code}：凍結記錄沒有兩輪制 B 類來源證據")
    sheet = parse(code_dir / "規則單.md")
    symbol = sheet.info_value("品種")
    if entry.get("symbol") not in (None, symbol):
        raise TuneBatchError(f"{code}：清單品種 {entry.get('symbol')} 與規則單 {symbol} 不符")
    defaults = read_defaults((code_dir / "strategy.py").read_text(encoding="utf-8"))
    params = {p.name: p for p in sheet.params}

    def axes_of(key):
        out = {}
        for name, values in (entry.get(key) or {}).items():
            p = params.get(name)
            if p is None or name not in defaults:
                raise TuneBatchError(f"{code}：參數 {name} 不在參數表或 DEFAULTS")
            if param_default(p) is None or (not isinstance(defaults[name], bool)
                                            and float(param_default(p)) != float(defaults[name])):
                raise TuneBatchError(f"{code}：{name} 的參數表預設值與 DEFAULTS 不一致")
            out[name] = _axis_values(code, name, values, p, defaults[name], param_range(p))
        return out

    core, scan = axes_of("core"), axes_of("non_core_scan")
    if set(core) & set(scan):
        raise TuneBatchError(f"{code}：{sorted(set(core) & set(scan))} 同時在核心與非核心")
    if any(len(v) < 2 for v in core.values()):
        raise TuneBatchError(f"{code}：核心參數每軸至少兩個取值")
    names = list(core)
    grid = [dict(zip(names, combo)) for combo in itertools.product(*(core[n] for n in names))]
    baseline_on_grid = any(all(float(g[n]) == float(defaults[n]) for n in names) for g in grid)
    if len(grid) + int(not baseline_on_grid) > MAX_CASES:
        raise TuneBatchError(f"{code}：網格 {len(grid)} 組加基準超過 {MAX_CASES} 組")
    for name, values in scan.items():
        extra = [v for v in values if float(v) != float(defaults[name])]
        if not extra:
            raise TuneBatchError(f"{code}：非核心 {name} 的掃描值全等於預設值")
        if len(extra) + 1 > MAX_CASES:
            raise TuneBatchError(f"{code}：非核心 {name} 的掃描超過 {MAX_CASES} 組")
    constraints = entry.get("constraints") or []
    for expr in constraints:
        unknown = constraint_names(expr) - set(defaults)
        if unknown:
            raise TuneBatchError(f"{code}：約束 {expr!r} 引用了未知參數 {sorted(unknown)}")
    points = [dict(defaults)] + [{**defaults, **g} for g in grid] + [
        {**defaults, name: v} for name, values in scan.items() for v in values]
    for pt in points:
        for expr in constraints:
            if not eval_constraint(expr, pt):
                shown = {k: pt[k] for k in sorted(constraint_names(expr))}
                raise TuneBatchError(f"{code}：組合 {shown} 不滿足約束 {expr!r}；請在清單裡剔除無效組合")
    check_frozen_committed(Path(repo_root), code_dir, current)
    return {"symbol": symbol, "defaults": {k: defaults[k] for k in sorted(set(core) | set(scan))},
            "core": core, "non_core_scan": scan, "family_id": v2.get("family_id")}


# ── 分析平台接口 ───────────────────────────────────────
class ConsoleClient:
    def __init__(self, base_url="http://127.0.0.1:8801", timeout=60):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self._token = None

    def _get_token(self):
        if self._token is None:
            with urllib.request.urlopen(self.base + "/", timeout=self.timeout) as resp:
                page = resp.read().decode("utf-8")
            m = re.search(r'<meta name="fx-token" content="([^"]+)"', page)
            if not m:
                raise TuneBatchError("讀不到分析平台頁面令牌")
            self._token = m.group(1)
        return self._token

    def _request(self, route, body=None):
        headers, data = {}, None
        if body is not None:
            headers = {"X-FX-Token": self._get_token(), "Content-Type": "application/json"}
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + route, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:400]
            raise TuneBatchError(f"{route} HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise TuneBatchError(f"{route} 連不上分析平台：{type(exc).__name__}") from None

    def optimize_describe(self, code):
        return self._request(f"/api/optimize/{code}")

    def optimize_submit(self, code, body):
        return self._request(f"/api/optimize/{code}", body)

    def optimize_get(self, code, batch_id):
        return self._request(f"/api/optimize/{code}/{batch_id}")

    def screen_submit(self, items, worker="auto"):
        return self._request("/api/screen/jobs", {"items": items, "worker": worker})

    def screen_job(self, code):
        return self._request(f"/api/screen/{code}/job")


# ── 執行器 ──────────────────────────────────────────────
class TuneBatchRunner:
    def __init__(self, manifest_path, *, repo_root=None, state_dir=None, client=None, strategies_dir=None,
                 preflight_fn=None, retune_fn=None, tune_range=None, progress=print, sleep=time.sleep,
                 screen_worker="auto", workers=None):
        from ..data import config

        self.repo_root = Path(repo_root or config.ROOT).resolve()
        self.manifest_path = Path(manifest_path)
        self.manifest, self.sha = load_manifest(self.manifest_path, self.repo_root)
        self.rules = manifest_rules(self.manifest)
        self.workers = list(self.manifest.get("workers") or DEFAULT_WORKERS)
        # 只改在哪台機器跑、不改任何參數或判定；網絡不穩時可臨時全部改本機（2026-11-24）
        if workers:
            self.workers = list(workers)
        # 送篩選的派工：驗證段在開算前就記為已用，網絡不穩時可指定本機避免中途失敗白用一次（2026-11-24）
        self.screen_worker = screen_worker
        self.cap = int(self.manifest.get("max_concurrent", len(self.workers)))
        self.state_dir = Path(state_dir or self.repo_root / ".cache" / "tune-batch" / self.sha[:12])
        self.strategies_dir = Path(strategies_dir or self.repo_root / "strategies")
        self.client = client
        self.preflight_fn = preflight_fn or (lambda entry: preflight(
            entry, strategies_dir=self.strategies_dir, repo_root=self.repo_root))
        self.retune_fn = retune_fn
        self._tune_range = tune_range
        self.progress = progress
        self.sleep = sleep
        self.entries = {e["code"]: e for e in self.manifest["strategies"]}
        self.state = self._load_state()

    # 狀態
    @property
    def state_path(self):
        return self.state_dir / STATE_NAME

    def _load_state(self):
        if self.state_path.is_file():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if state.get("manifest_sha256") != self.sha:
                raise TuneBatchError("狀態目錄屬於另一份清單")
            for code in self.entries:
                state["strategies"].setdefault(code, {"phase": "pending"})
            return state
        return {"manifest_sha256": self.sha, "manifest_id": self.manifest["manifest_id"],
                "manifest_path": self._rel(self.manifest_path), "created": _now(), "updated": None,
                "worker_cursor": 0, "rules": self.rules,
                "strategies": {code: {"phase": "pending"} for code in self.entries}}

    def _rel(self, path):
        try:
            return Path(path).resolve().relative_to(self.repo_root).as_posix()
        except ValueError:
            return str(path)

    def _save(self):
        self.state["updated"] = _now()
        _atomic_write(self.state_path, self.state)

    def _event(self, code, kind, **fields):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with (self.state_dir / EVENTS_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"time": _now(), "code": code, "event": kind, **fields},
                                ensure_ascii=False, sort_keys=True) + "\n")
        self.progress(f"[{code}] {kind}" + (f"：{fields.get('message')}" if fields.get("message") else ""))

    def tune_range(self):
        if self._tune_range is None:
            from ..backtest.segments import segment_range
            from ..data.config import settings
            start, end = segment_range(settings()["segments"], "tune")
            self._tune_range = (str(start.date()), str(end.date()))
        return self._tune_range

    # 暫停
    def request_pause(self):
        _atomic_write(self.state_dir / PAUSE_NAME, {"requested": _now()})

    def pause_requested(self):
        return (self.state_dir / PAUSE_NAME).is_file()

    def status(self):
        rows = {}
        for code, st in self.state["strategies"].items():
            row = {"phase": st.get("phase")}
            for key in ("error", "to_version"):
                if st.get(key) is not None:
                    row[key] = st[key]
            if st.get("plateau"):
                row["plateau"] = {"status": st["plateau"]["status"], "params": st["plateau"].get("params")}
            if st.get("expand"):
                row["expandable_params"] = st["expand"].get("params")
            if st.get("screen", {}).get("job_id"):
                row["screen_job"] = st["screen"]["job_id"]
            waiting = [j.get("message") for j in self._jobs(st) if j.get("message")]
            if waiting:
                row["waiting"] = waiting
            rows[code] = row
        counts = {}
        for row in rows.values():
            counts[row["phase"]] = counts.get(row["phase"], 0) + 1
        return {"manifest_id": self.state["manifest_id"], "manifest_sha256": self.sha,
                "paused": self.pause_requested(), "counts": counts, "strategies": rows,
                "updated": self.state.get("updated")}

    # 調優批次
    @staticmethod
    def _jobs(st):
        out = []
        if isinstance(st.get("grid"), dict):
            out.append(st["grid"])
        out.extend((st.get("scans") or {}).values())
        return out

    def _inflight(self):
        return sum(j.get("state") in ("submitting", "submitted")
                   for st in self.state["strategies"].values() for j in self._jobs(st))

    def _new_job(self, code, kind, values):
        return {"kind": kind, "values": values, "state": "new",
                "client_ref": f"tb-{self.sha[:12]}-{code}-{kind}"}

    def _body(self, job, worker):
        start, end = self.tune_range()
        return {"mode": "manual", "basis": "screen", "values": job["values"], "start": start, "end": end,
                # "local"＝本機：調優接口以不帶工作站表示本機（仍受本機記憶體預算約束）
                "worker": None if worker == "local" else worker, "client_ref": job["client_ref"]}

    def _drive_job(self, code, version, job) -> bool:
        """推進一個調優批次；返回有沒有變化。job["state"]：new/submitting/submitted/done/failed。"""
        if job["state"] == "submitting":
            found = next((b for b in (self.client.optimize_describe(code).get("batches") or [])
                          if b.get("client_ref") == job["client_ref"]), None)
            if found is not None:
                job.update(state="submitted", batch_id=found["id"])
            else:
                job["state"] = "new"
            self._save()
            return True
        if job["state"] == "new":
            if self._inflight() >= self.cap:
                return False
            worker = self.workers[self.state["worker_cursor"] % len(self.workers)]
            self.state["worker_cursor"] += 1
            job.update(state="submitting", worker=worker, submitted_at=_now())
            self._save()
            batch = self.client.optimize_submit(code, self._body(job, worker))
            job.update(state="submitted", batch_id=batch["id"])
            self._save()
            self._event(code, f"{job['kind']}_submitted", batch_id=batch["id"], worker=worker)
            return True
        if job["state"] != "submitted":
            return False
        batch = self.client.optimize_get(code, job["batch_id"])
        status = batch.get("status")
        if status in ("queued", "running", "paused"):
            message = batch.get("message") or ""
            if job.get("message") != message:
                job["message"] = message
                self._save()
            return False
        start, end = self.tune_range()
        if (batch.get("strategy") != code or batch.get("version") != version or batch.get("basis") != "screen"
                or not (start <= str(batch.get("start")) and str(batch.get("end")) <= end)):
            raise TuneBatchError(f"調優批次 {job['batch_id']} 與派發內容不符（版本、口徑或不在調參段）")
        cases = []
        for case in batch.get("cases") or []:
            pips = case.get("pips") or {}
            cases.append({"id": case.get("id"), "params": case.get("params"), "baseline": bool(case.get("baseline")),
                          "status": case.get("status"), "expectancy_pips": pips.get("expectancy_pips"),
                          "n_trades": pips.get("n_trades"), "message": (case.get("message") or "")[-200:]})
        done = [c for c in cases if c["status"] == "done"]
        if status == "failed" or not done or any(c["n_trades"] is None for c in done):
            job.update(state="failed", cases=cases, message=batch.get("message") or "調優批次失敗")
        else:
            job.update(state="done", cases=cases, message="")
        self._save()
        self._event(code, f"{job['kind']}_{job['state']}", batch_id=job["batch_id"])
        return True

    # 每份策略的步驟
    def _advance(self, code) -> bool:
        st = self.state["strategies"][code]
        entry = self.entries[code]
        phase = st["phase"]
        if phase == "pending":
            try:
                info = self.preflight_fn(entry)
            except Exception as exc:  # noqa: BLE001 - 預檢不過就拒絕這一份，批次繼續
                st.update(phase="refused", error=str(exc)[:500])
                self._save()
                self._event(code, "refused", message=st["error"])
                return True
            st.update(phase="grid", preflight=info, grid=self._new_job(code, "grid", entry["core"]))
            self._save()
            self._event(code, "preflight_ok")
            return True
        if phase == "grid":
            changed = self._drive_job(code, entry["version"], st["grid"])
            if st["grid"]["state"] == "failed":
                raise TuneBatchError(f"核心網格調優失敗：{st['grid'].get('message')}")
            if st["grid"]["state"] != "done":
                return changed
            from ..tuning.plateau import select_plateau_centre
            r = self.rules
            defaults = st["preflight"]["defaults"]
            result = select_plateau_centre(entry["core"], [c for c in st["grid"]["cases"] if c["status"] == "done"],
                                           default=defaults, min_trades=r["min_trades"], radius=r["radius"],
                                           min_fraction=r["min_fraction"])
            st["plateau"] = result
            if result["status"] != "selected":
                st["phase"] = "first_batch_fail"
                self._save()
                self._event(code, "first_batch_fail", message="沒有符合高原條件的組合")
                return True
            st["scans"] = {name: self._new_job(code, f"scan-{name}", {name: values})
                           for name, values in sorted((entry.get("non_core_scan") or {}).items())}
            st["phase"] = "scan"
            self._save()
            self._event(code, "plateau_selected", params=result["params"])
            return True
        if phase == "scan":
            changed = False
            for job in st["scans"].values():
                changed |= self._drive_job(code, entry["version"], job)
                if job["state"] == "failed":
                    raise TuneBatchError(f"非核心掃描 {job['kind']} 失敗：{job.get('message')}")
            if all(j["state"] == "done" for j in st["scans"].values()):
                st["phase"] = "mark"
                self._save()
                return True
            return changed
        if phase == "mark":
            from ..tuning.expand import expand_mark
            defaults = st["preflight"]["defaults"]
            baseline = next((c for c in st["grid"]["cases"] if c["baseline"] and c["status"] == "done"), None)
            scans = {}
            for name, job in st["scans"].items():
                scans[name] = [{"value": c["params"][name], "expectancy_pips": c["expectancy_pips"],
                                "n_trades": c["n_trades"]}
                               for c in job["cases"] if c["status"] == "done" and not c["baseline"]]
            st["expand"] = expand_mark(baseline, scans, defaults=defaults, ratio=self.rules["expand_ratio"],
                                       min_trades=self.rules["min_trades"])
            st["phase"] = "retune"
            self._save()
            self._event(code, "expand_marked", params=st["expand"]["params"])
            return True
        if phase == "retune":
            centre = st["plateau"]["params"]
            defaults = st["preflight"]["defaults"]
            changes = {k: v for k, v in centre.items() if float(v) != float(defaults[k])}
            target = entry["version"]
            if not changes:
                st["retune"] = {"skipped": True, "reason": "高原中心就是凍結預設值，不升版"}
            else:
                adopted = self._already_retuned(code, entry["version"] + 1, changes)
                if adopted:
                    st["retune"] = {"adopted": True, "to_version": entry["version"] + 1, "params": changes}
                else:
                    st["retune"] = self._retune(code, entry, changes)
                target = int(st["retune"]["to_version"])
            st.update(phase="screen", to_version=target, screen={"state": "new", "version": target})
            self._save()
            self._event(code, "retuned" if changes else "retune_skipped", to_version=target)
            return True
        if phase == "screen":
            return self._drive_screen(code, st)
        return False

    def _already_retuned(self, code, version, changes) -> bool:
        from ..stratgen.freeze import freeze_status
        from ..stratgen.retune import read_defaults
        code_dir = self.strategies_dir / code
        status = freeze_status(code_dir)
        if status["status"] != "frozen" or status["version"] != version:
            return False
        defaults = read_defaults((code_dir / "strategy.py").read_text(encoding="utf-8"))
        return all(float(defaults.get(k, math.nan)) == float(v) for k, v in changes.items())

    def default_reason(self, entry) -> str:
        r = self.rules
        start, end = self.tune_range()
        return (f"B 類第一批：只在調參段 {start}～{end} 跑事前登記的網格，取高原中心"
                f"（每軸 ±{r['radius']} 格為鄰居、自己與 ≥{r['min_fraction']:.0%} 鄰居每筆期望 > 0、"
                f"筆數 ≥ {r['min_trades']}、鄰域平均最佳）；批次清單 {self.state['manifest_path']}"
                f"（sha256 {self.sha[:16]}）")

    def _retune(self, code, entry, changes):
        fn = self.retune_fn
        if fn is None:
            from ..stratgen.retune import retune as fn
        out = fn(self.strategies_dir / code, changes, reason=entry.get("reason") or self.default_reason(entry),
                 symbol=self.state["strategies"][code]["preflight"]["symbol"], expected_version=entry["version"],
                 progress=lambda msg: self.progress(f"[{code}] {msg}"))
        rec = {k: out.get(k) for k in ("from_version", "to_version", "params", "reason_doc", "reason_commit",
                                       "backup_dir", "ruling_id")}
        rec["artifact_commit"] = self._commit_retuned(code, rec)
        return rec

    def _commit_retuned(self, code, rec):
        """升版凍結後只提交這份策略的產物，讓之後的升版能核對 Git HEAD；不碰其他檔案。"""
        import subprocess
        d = self.strategies_dir / code
        paths = [str(d / name) for name in ("規則單.md", "strategy.py", "凍結.json", "校驗記錄.json") if (d / name).is_file()]
        if not paths:
            return None
        root = d.parent.parent
        run = lambda *a: subprocess.run(["git", *a], cwd=root, capture_output=True, text=True)
        run("add", "--", *paths)
        if run("diff", "--cached", "--quiet", "--", *paths).returncode == 0:
            return None                                  # 已提交過（續跑時）
        msg = (f"策略 {code} 調參升版 v{rec.get('from_version')}→v{rec.get('to_version')}（篩選改進計劃批次）\n\n"
               "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>")
        out = run("commit", "-q", "-m", msg, "--", *paths)
        if out.returncode != 0:
            raise RuntimeError(f"提交 {code} 調參產物失敗：{out.stderr.strip()[:300]}")
        return run("rev-parse", "HEAD").stdout.strip()

    def _drive_screen(self, code, st) -> bool:
        sc = st["screen"]
        if sc["state"] == "submitting":
            job = self.client.screen_job(code)
            if job.get("version") == sc["version"] and (job.get("id") or job.get("record_state") == "current"):
                # 該版本已有篩選任務（或已有當前版本的篩選記錄）：認領，不重送
                sc.update(state="submitted", job_id=job.get("id"), job_state=job.get("state"))
                st["phase"] = "done"
                self._event(code, "screen_adopted", job_id=job.get("id"))
            else:
                sc["state"] = "new"
            self._save()
            return True
        if sc["state"] != "new":
            return False
        sc.update(state="submitting", submitted_at=_now())
        self._save()
        out = self.client.screen_submit([{"code": code, "version": sc["version"]}], worker=self.screen_worker)
        jobs = out.get("jobs") or []
        if jobs:
            # 只記任務代號與狀態；篩選成績（含驗證段）不進本執行器的記錄
            sc.update(state="submitted", job_id=jobs[0].get("id"), job_state=jobs[0].get("state"))
            st["phase"] = "done"
            self._save()
            self._event(code, "screen_submitted", job_id=sc["job_id"])
            return True
        rejected = (out.get("rejected") or [{}])[0]
        if rejected.get("http_status") == 429 or rejected.get("status") == "skipped":
            # 佇列滿或已有任務：佇列滿就稍後再送；已有任務就認領
            if rejected.get("status") == "skipped":
                sc["state"] = "submitting"
            else:
                sc.update(state="new", message=rejected.get("reason"))
            self._save()
            return False
        raise TuneBatchError(f"送篩被拒：{rejected.get('reason') or out}")

    # 主循環
    def step(self) -> bool:
        progressed = False
        for code in self.entries:
            if self.pause_requested():
                break
            st = self.state["strategies"][code]
            while st["phase"] not in TERMINAL and not self.pause_requested():
                try:
                    if not self._advance(code):
                        break
                    progressed = True
                except Exception as exc:  # noqa: BLE001 - 單份失敗記錄後續跑下一份
                    st.update(phase="error", error=f"{type(exc).__name__}: {exc}"[:800])
                    self._save()
                    self._event(code, "error", message=st["error"])
                    progressed = True
                    break
        return progressed

    def finished(self) -> bool:
        return all(st["phase"] in TERMINAL for st in self.state["strategies"].values())

    def run(self, *, poll_seconds=30.0, once=False) -> dict:
        import fcntl
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lock = (self.state_dir / "runner.lock").open("a+")
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise TuneBatchError("另一個執行器正在跑這份清單") from None
            try:
                (self.state_dir / PAUSE_NAME).unlink()
            except FileNotFoundError:
                pass
            self._save()
            while True:
                self.step()
                if self.finished() or self.pause_requested() or once:
                    break
                self.sleep(poll_seconds)
            return self.status()
        finally:
            lock.close()


def cli_main(args) -> None:
    from ..data import config

    runner = TuneBatchRunner(args.manifest, repo_root=config.ROOT, state_dir=args.state_dir,
                             client=ConsoleClient(args.base_url),
                             screen_worker=getattr(args, "screen_worker", None) or "auto",
                             workers=[w for w in (getattr(args, "workers", None) or "").split(",") if w] or None)
    if args.action == "pause":
        runner.request_pause()
        print("已請求暫停；執行中的 run 會在下一個安全點保存並退出")
        return
    if args.action == "status":
        print(json.dumps(runner.status(), ensure_ascii=False, indent=2))
        return
    print(json.dumps(runner.run(poll_seconds=args.poll_seconds, once=args.once), ensure_ascii=False, indent=2))
