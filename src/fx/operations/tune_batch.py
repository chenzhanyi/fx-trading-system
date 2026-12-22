"""B 類調優批次執行器（2026-11-23 篩選改進計劃第二節 B 類、第七節裁定）。

吃一份已提交進倉庫、不可變的批次清單（JSON，帶 manifest_sha256），逐份策略：
  預檢 → 提交調優批次（手動網格、篩選口徑，Windows 工作站輪流分派、全局併發上限）→ 等結果
  → 高原中心選參（fx.tuning.plateau）→ 非核心參數逐個單獨掃描 → 「可擴充參數」標記（fx.tuning.expand）
  → 升版凍結（fx.stratgen.retune）→ 經分析平台的篩選任務接口送篩 → 記錄。

- 只用調參段：調優批次起訖取兩輪制的 b_tune，回來的批次再核對一次；本執行器從不讀篩選成績，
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
                                                    # 空 {}＝無可調數值參數：只跑凍結預設值一組，基準賺錢即送篩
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
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from fractions import Fraction
from http.client import IncompleteRead
from pathlib import Path

from .batches import _canonical_sha

SCHEMA = "tune_batch_manifest_v1"
DEFAULT_WORKERS = ("windows-office", "windows-mt4")
DEFAULT_RULES = {"min_trades": 20, "radius": 2, "min_fraction": 0.7, "expand_ratio": 0.2}
MAX_CASES = 32
TERMINAL = {"done", "refused", "first_batch_fail", "candidate_not_selected", "error"}
STATE_NAME = "state.json"
PAUSE_NAME = "pause.json"
EVENTS_NAME = "events.jsonl"
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
JOB_ID_RE = re.compile(r"[a-f0-9]{12}")
HASH_FIELDS = ("sheet_sha256", "code_sha256")
SCREEN_STATES = {"queued", "running", "done", "skipped"}
# 單一候選暫時失敗（記憶體不足、遠端中斷）時自動重排的次數上限；用完才停在可接續的異常。
CASE_RETRY_LIMIT = 2
# 合約違反（凍結、區間、行情或成本與登記不符）不重試，照舊失敗關閉。
CONTRACT_KIND = "contract"
# 送篩連續被略過達這個次數且超過這段時間，就在頁面標成暫緩並寫明原因。
SCREEN_STUCK_ATTEMPTS = 10
SCREEN_STUCK_SECONDS = 2 * 3600
OWNER_NAME = "runner.owner"


class TuneBatchError(Exception):
    pass


class ConsoleUnavailable(TuneBatchError):
    """The request may have reached the queue. Keep its receipt until reconciliation."""


class CaseFailure(TuneBatchError):
    """Transient candidate failures. The strategy stops at an error that a retried batch can resume."""

    def __init__(self, message, resume):
        super().__init__(message)
        self.resume = resume


def screen_stuck(screen, now=None):
    """Reason text when screen submission has kept coming back skipped; None otherwise."""
    if not isinstance(screen, dict):
        return None
    count, since = screen.get("skipped"), screen.get("skipped_since")
    if type(count) is not int or count < SCREEN_STUCK_ATTEMPTS or not isinstance(since, str):
        return None
    try:
        started = datetime.fromisoformat(since)
    except ValueError:
        return None
    if started.tzinfo is None:
        return None
    now = now or datetime.now(timezone.utc)
    if (now - started).total_seconds() < SCREEN_STUCK_SECONDS:
        return None
    reason = str(screen.get("message") or "未說明原因")[:200]
    return f"送篩已連續 {count} 次被略過（{reason}），請核對篩選隊列及此版本的送篩資格。"


def _temporary_response(status, message):
    return (status in (408, 423, 425, 429) or isinstance(status, int) and 500 <= status < 600
            or status == 409 and any(s in message for s in
                                     ("隊列已滿", "佇列已滿", "佇列最多可容納", "排空", "暫不接受新作業", "quiesced")))


def _hashes(record):
    return {key: record[key] for key in HASH_FIELDS if record.get(key)}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _num(x) -> bool:
    return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(float(x))


def matches_registered_grid(values, cases, defaults):
    """Match each registered point once and identify the single frozen baseline."""
    names = tuple(values)
    expected = set(itertools.product(*(values[k] for k in names)))
    baseline = tuple(defaults[k] for k in names)
    expected.add(baseline)
    actual, baselines = [], []
    for case in cases:
        params = case.get("params") if isinstance(case, dict) else None
        if not isinstance(params, dict) or any(not _num(params.get(k)) for k in names):
            return False
        if any(params.get(k) != v for k, v in defaults.items() if k not in names):
            return False
        point = tuple(params[k] for k in names)
        actual.append(point)
        if case.get("baseline"):
            baselines.append(point)
    return len(actual) == len(expected) and set(actual) == expected and baselines == [baseline]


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
    functions = {call.func for call in ast.walk(tree) if isinstance(call, ast.Call)
                 and isinstance(call.func, ast.Name) and call.func.id == "on_step"}
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n not in functions}


def eval_constraint(expr: str, params: dict) -> bool:
    """Evaluate numeric comparisons, arithmetic, boolean operators and declared decimal steps."""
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
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "on_step"
                and len(node.args) == 3 and not node.keywords and isinstance(node.args[0], ast.Name)):
            values = [ev(arg) for arg in node.args]
            if not all(_num(v) for v in values) or values[2] <= 0:
                raise TuneBatchError("刻度檢查需要有限數值及正步長")
            value, low, step = (Fraction(str(v)) for v in values)
            return value >= low and (value - low) % step == 0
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
    nomination = data.get("research_candidate")
    if nomination is not None:
        if (len(items) != 1 or not isinstance(nomination, dict) or set(nomination) != {"request_sha256", "params"}
                or not isinstance(nomination["request_sha256"], str)
                or not re.fullmatch("[a-f0-9]{64}", nomination["request_sha256"])
                or not isinstance(nomination["params"], dict) or not nomination["params"]):
            raise TuneBatchError("人工候選的固定參數或提名收據格式不符")
    seen = set()
    allowed = {"code", "version", "symbol", "core", "non_core_scan", "constraints", "range_source", "reason",
               *HASH_FIELDS}
    for item in items:
        if not isinstance(item, dict) or set(item) - allowed:
            raise TuneBatchError(f"策略條目只能有 {sorted(allowed)}")
        code = item.get("code")
        if not isinstance(code, str) or not CODE_RE.fullmatch(code) or code in seen:
            raise TuneBatchError(f"策略代號不對或重複：{code!r}")
        seen.add(code)
        if isinstance(item.get("version"), bool) or not isinstance(item.get("version"), int) or item["version"] < 1:
            raise TuneBatchError(f"{code} 的 version 應為正整數")
        if any(k in item for k in HASH_FIELDS) and not all(
                isinstance(item.get(k), str) and re.fullmatch("[0-9a-f]{64}", item[k]) for k in HASH_FIELDS):
            raise TuneBatchError(f"{code} 須同時登記規則單與策略的 SHA-256")
        for key in ("core", "non_core_scan"):
            axes = item.get(key, {} if key == "non_core_scan" else None)
            if not isinstance(axes, dict):
                raise TuneBatchError(f"{code} 的 {key} 應為 {{參數: [取值...]}}")
            for name, values in axes.items():
                if not isinstance(values, list) or not values:
                    raise TuneBatchError(f"{code} 的 {key}.{name} 應為非空清單")
        # 核心為空＝凍結版本沒有可調數值參數，只跑凍結預設值一次；此時不能另有獨立掃描（2026-12-08 裁定）。
        if not item["core"] and item.get("non_core_scan"):
            raise TuneBatchError(f"{code} 的 core 為空（固定參數）時不能登記 non_core_scan")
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
    if any(status.get(k) != v for k, v in _hashes(entry).items()):
        raise TuneBatchError(f"{code}：凍結指紋與事前登記清單不符")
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
    if not core and scan:
        raise TuneBatchError(f"{code}：核心為空（固定參數）時不能登記非核心掃描")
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
    return {"symbol": symbol, **_hashes(status), "defaults": {k: defaults[k] for k in sorted(set(core) | set(scan))},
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
        try:
            headers, data = {}, None
            if body is not None:
                headers = {"X-FX-Token": self._get_token(), "Content-Type": "application/json"}
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(self.base + route, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:400]
            if exc.code == 403 and body is not None and "刷新" in detail:
                self._token = None
                raise ConsoleUnavailable("分析平台已更新，等待重新取得頁面令牌") from None
            if _temporary_response(exc.code, detail):
                raise ConsoleUnavailable(f"{route} HTTP {exc.code}: {detail}") from None
            raise TuneBatchError(f"{route} HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as exc:
            raise ConsoleUnavailable(f"{route} 等待分析平台回覆（{type(exc).__name__}）") from None

    def optimize_describe(self, code):
        return self._request(f"/api/optimize/{code}")

    def optimize_submit(self, code, body):
        return self._request(f"/api/optimize/{code}", body)

    def optimize_get(self, code, batch_id):
        return self._request(f"/api/optimize/{code}/{batch_id}")

    def retry_failed_cases(self, code, batch_id, client_ref):
        """Requeue transient failed candidates through the console; None when nothing is retryable (HTTP 409)."""
        try:
            return self._request(f"/api/optimize/{code}/{batch_id}/retry-failed", {"client_ref": client_ref})
        except TuneBatchError as exc:
            if not isinstance(exc, ConsoleUnavailable) and " HTTP 409:" in str(exc):
                return None
            raise

    def screen_submit(self, items, worker="auto"):
        return self._request("/api/screen/jobs", {"items": items, "worker": worker, "only_new": True})

    def screen_job(self, code):
        return self._request(f"/api/screen/{code}/job")


# ── 執行器 ──────────────────────────────────────────────
def commit_retuned(directory, rec):
    """升版凍結後只提交這份策略的產物，讓之後的升版能核對 Git HEAD；不碰其他檔案。"""
    import subprocess
    d = Path(directory)
    code = d.name
    paths = [str(d / name) for name in ("規則單.md", "strategy.py", "凍結.json", "校驗記錄.json") if (d / name).is_file()]
    if not paths:
        return None
    root = d.parent.parent
    run = lambda *a: subprocess.run(["git", *a], cwd=root, capture_output=True, text=True)
    added = run("add", "--", *paths)
    if added.returncode:
        raise RuntimeError(f"登記 {code} 調參產物失敗：{added.stderr.strip()[:300]}")
    if run("diff", "--cached", "--quiet", "--", *paths).returncode == 0:
        return None                                  # 已提交過（續跑時）
    msg = f"策略 {code} 調參升版 v{rec.get('from_version')}→v{rec.get('to_version')}（篩選改進計劃批次）"
    out = run("commit", "-q", "-m", msg, "--", *paths)
    if out.returncode != 0:
        raise RuntimeError(f"提交 {code} 調參產物失敗：{out.stderr.strip()[:300]}")
    return run("rev-parse", "HEAD").stdout.strip()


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
            from ..screen.v2_rules import load_rules
            bounds = load_rules().config["intervals"]["b_tune"]
            self._tune_range = (bounds["start"].split("T")[0], bounds["end_exclusive"].split("T")[0])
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
                if st["expand"].get("unknown"):
                    row["expandable_unknown"] = st["expand"]["unknown"]
            if st.get("screen", {}).get("job_id"):
                row["screen_job"] = st["screen"]["job_id"]
            waiting = [j.get("message") for j in self._jobs(st) if j.get("message")]
            if st.get("waiting"):
                waiting.append(st["waiting"])
            if (st.get("screen") or {}).get("message"):
                waiting.append(st["screen"]["message"])
            if stuck := screen_stuck(st.get("screen")):
                row["held"] = stuck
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
                   for st in self.state["strategies"].values() if st["phase"] not in TERMINAL for j in self._jobs(st))

    def _new_job(self, code, kind, values):
        return {"kind": kind, "values": values, "state": "new",
                "client_ref": f"tb-{self.sha[:12]}-{code}-{kind}"}

    def _source_hashes(self, code):
        st = self.state["strategies"][code]
        hashes = _hashes(st["preflight"]) or _hashes(self.entries[code])
        if not hashes and (self.strategies_dir / code).is_dir():
            # An unfinished pre-upgrade checkpoint may predate the persisted source hashes.
            hashes = _hashes(self.preflight_fn(self.entries[code]))
            if hashes:
                st["preflight"].update(hashes)
                self._save()
        return hashes

    def _body(self, code, version, job, worker):
        start, end = self.tune_range()
        return {"mode": "manual", "basis": "screen", "values": job["values"], "start": start, "end": end,
                "expected_version": version, **{"expected_" + k: v for k, v in self._source_hashes(code).items()},
                # "local"＝本機：調優接口以不帶工作站表示本機（仍受本機記憶體預算約束）
                "worker": None if worker == "local" else worker, "client_ref": job["client_ref"]}

    def _check_batch(self, code, version, job, batch):
        start, end = self.tune_range()
        if batch is None:
            raise ConsoleUnavailable("等待分析平台提供調優收據")
        if (not isinstance(batch, dict) or not isinstance(batch.get("id"), str) or not JOB_ID_RE.fullmatch(batch["id"])
                or batch.get("strategy") != code or type(batch.get("version")) is not int
                or batch["version"] != version or batch.get("client_ref") != job["client_ref"]
                or batch.get("basis") != "screen" or (batch.get("start"), batch.get("end")) != (start, end)
                or any(batch.get(k) != v for k, v in self._source_hashes(code).items())):
            raise TuneBatchError("調優批次收據與登記的策略、凍結版本、指紋、區間或口徑不符")

    def _complete_cases(self, code, job, cases):
        defaults = self.state["strategies"][code]["preflight"]["defaults"]
        return matches_registered_grid(job["values"], cases, defaults) and all(
            c["status"] == "done" and type(c["n_trades"]) is int and c["n_trades"] >= 0
            and (_num(c["expectancy_pips"]) or c["n_trades"] == 0 and c["expectancy_pips"] is None)
            for c in cases)

    def _recovery_receipt(self, code, job, parameter):
        """Check for existing effects before reopening or dispatching a rejected first grid."""
        from ..screen.legacy_history import historical_evidence, locations, stamp

        entry = self.entries[code]
        version = entry["version"]
        directory = self.strategies_dir / code
        identity = {"version": version, **_hashes(entry)}
        history = historical_evidence(directory, identity)
        upgrade = directory / f"screen_v2_upgrade_{code}_v{version + 1}.json"
        if (upgrade.exists() or upgrade.is_symlink() or any(history[k] for k in (
                "issues", "fixed_anchor", "current_record", "validation_uses", "validation_pending",
                "holdout_uses"))):
            raise TuneBatchError("已有升版、篩選、驗證或保留段痕跡，或歷史無法核對，不能重新派工")
        ledger = locations(directory.parent.parent)[3]
        try:
            if stamp(ledger):
                vid = f"{code}:v{version}"
                with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                    reserved = db.execute(
                        "SELECT 1 FROM first_round_reservations WHERE version_id=? "
                        "UNION ALL SELECT 1 FROM holdout_reservations WHERE version_id=? "
                        "UNION ALL SELECT 1 FROM upgrade_intents WHERE version_id=? LIMIT 1",
                        (vid, vid, f"{code}:v{version + 1}")).fetchone()
                if reserved:
                    raise TuneBatchError("家族帳本已有篩選、保留段預約或升版登記，不能重新派工")
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise TuneBatchError("無法核對家族帳本的既有預約") from exc
        screen = self.client.screen_job(code)
        if (not isinstance(screen, dict) or screen.get("code") != code or type(screen.get("version")) is not int
                or screen["version"] != version or screen.get("id") is not None or screen.get("state") != "idle"
                or screen.get("record_state") != "none"):
            raise TuneBatchError("篩選收據非空或與凍結版本不符，不能重新派工")
        summary = self.client.optimize_describe(code)
        if (not isinstance(summary, dict) or summary.get("strategy") != code or type(summary.get("version")) is not int
                or summary["version"] != version or not isinstance(summary.get("params"), list)
                or not isinstance(summary.get("batches"), list)):
            raise TuneBatchError("無法核對調優接口的凍結版本、參數或完整收據清單")
        params = {p["name"]: p["default"] for p in summary["params"]
                  if isinstance(p, dict) and isinstance(p.get("name"), str) and "default" in p}
        snapshot = self.state["strategies"][code]["preflight"]
        if (len(params) != len(summary["params"]) or parameter not in params
                or any(params.get(k) != v for k, v in snapshot["defaults"].items())):
            raise TuneBatchError("調優接口的參數與原凍結預檢不符")
        prior = None
        for batch in summary["batches"]:
            if not isinstance(batch, dict) or type(batch.get("version")) is not int:
                raise TuneBatchError("既有調優收據無法核對")
            if batch.get("client_ref") != job["client_ref"] and batch["version"] != version:
                continue
            self._check_batch(code, version, job, batch)
            if prior:
                raise TuneBatchError("同一 client_ref 有多筆調優收據，不能重新派工")
            detail = self.client.optimize_get(code, batch["id"])
            self._check_batch(code, version, job, detail)
            cases = detail.get("cases")
            if (detail["id"] != batch["id"] or detail.get("mode") != "manual"
                    or detail.get("status") not in ("queued", "running", "paused", "done")
                    or not isinstance(cases, list) or not matches_registered_grid(job["values"], cases, params)
                    or any(c.get("tf") != summary.get("tf") or set(c["params"]) != set(params)
                           or c.get("status") == "failed" for c in cases)):
                raise TuneBatchError("既有調優收據與完整登記網格不符或已有失敗結果，不能重新派工")
            prior = detail["id"]
        return prior

    def _drive_job(self, code, version, job, choose_worker, can_submit) -> bool:
        """推進一個調優批次；返回有沒有變化。job["state"]：new/submitting/submitted/done/failed。"""
        recovery = self.state["strategies"][code].get("grid_recovery") if job["kind"] == "grid" else None
        if job["state"] == "submitting":
            if recovery:
                prior = self._recovery_receipt(code, job, recovery["parameter"])
            else:
                prior = None
                summary = self.client.optimize_describe(code)
                listed = summary.get("batches") if isinstance(summary, dict) else None
                if not isinstance(listed, list):
                    raise ConsoleUnavailable("等待分析平台確認調優提交收據")
                matches = [b for b in listed if b.get("client_ref") == job["client_ref"]]
                if matches:
                    if len(matches) != 1:
                        raise TuneBatchError("同一 client_ref 有多筆調優收據，請核對")
                    self._check_batch(code, version, job, matches[0])
                    prior = matches[0]["id"]
            if prior:
                job.update(state="submitted", batch_id=prior)
            else:
                job["state"] = "new"
            self._save()
            return True
        if job["state"] == "new":
            if self._inflight() >= self.cap or (can_submit and not can_submit(code, version)):
                return False
            worker = (choose_worker(code, tuple(self.workers)) if choose_worker else
                      self.workers[self.state["worker_cursor"] % len(self.workers)])
            if worker is None:
                return False
            if worker not in self.workers:
                raise TuneBatchError("選定的工作站不在本次調優工作站清單內")
            if recovery:
                # Scope or receipts may have changed while the registered runner was waiting for capacity.
                prior = self._recovery_receipt(code, job, recovery["parameter"])
                if prior:
                    job.update(state="submitted", batch_id=prior)
                    self._save()
                    return True
            body = self._body(code, version, job, worker)
            self.state["worker_cursor"] += 1
            job.update(state="submitting", worker=worker, submitted_at=_now())
            self._save()
            batch = self.client.optimize_submit(code, body)
            if not isinstance(batch, dict) or not isinstance(batch.get("id"), str) or not batch["id"].strip():
                raise ConsoleUnavailable("等待分析平台確認調優提交收據")
            self._check_batch(code, version, job, batch)
            job.update(state="submitted", batch_id=batch["id"])
            self._save()
            self._event(code, f"{job['kind']}_submitted", batch_id=batch["id"], worker=worker)
            return True
        if job["state"] != "submitted":
            return False
        batch = self.client.optimize_get(code, job["batch_id"])
        self._check_batch(code, version, job, batch)
        if batch["id"] != job["batch_id"]:
            raise TuneBatchError("調優回覆的批次代號與已提交收據不符")
        attempts = batch.get("case_retries", 0)
        if type(attempts) is not int or attempts < 0:
            raise TuneBatchError("無法核對原批次的已重試次數")
        if attempts > job.get("case_retries", 0):
            # The queue can persist a retry and lose its reply before this checkpoint is written.
            job["case_retries"] = attempts
            self._save()
        retry_allowed = job.get("case_retries", 0) < CASE_RETRY_LIMIT and not batch.get("retry_blocked_reason")
        failed = [c for c in batch.get("cases") or [] if c.get("status") == "failed"]
        defaults = self.state["strategies"][code]["preflight"]["defaults"]
        retry_uploads = getattr(self.client, "retry_unstarted_uploads", None)
        if (retry_allowed and failed and batch.get("status") in ("done", "failed") and batch.get("worker")
                and "local" in self.workers and retry_uploads is not None
                and matches_registered_grid(job["values"], batch.get("cases") or [], defaults)):
            if self.pause_requested() or can_submit and not can_submit(code, version):
                return False
            resumed = retry_uploads(code, job["batch_id"], job["client_ref"])
            if resumed is not None:
                self._check_batch(code, version, job, resumed)
                if resumed["id"] != job["batch_id"] or resumed.get("worker") is not None:
                    raise TuneBatchError("本機接續調優的收據與原網格不符")
                batch = resumed
        if batch.get("upload_recovery") and batch.get("worker") is None and job.get("worker") != "local":
            previous = job["worker"]
            job["worker"] = "local"
            self._save()
            self._event(code, "upload_recovery", batch_id=job["batch_id"], previous_worker=previous)
        status = batch.get("status")
        memory_pause = status == "paused" and batch.get("pause_reason") == "out_of_memory"
        retry = getattr(self.client, "retry_failed_cases", None)
        if (retry_allowed and failed and retry is not None and (memory_pause or status in ("done", "failed"))
                and not any(c.get("error_kind") == CONTRACT_KIND for c in failed)
                and all(c.get("status") in (("done", "failed", "queued") if memory_pause else ("done", "failed"))
                        for c in batch["cases"]) and matches_registered_grid(job["values"], batch["cases"], defaults)):
            if self.pause_requested() or can_submit and not can_submit(code, version):
                return False
            resumed = retry(code, job["batch_id"], job["client_ref"])
            if resumed is not None:
                self._check_batch(code, version, job, resumed)
                if resumed["id"] != job["batch_id"] or resumed.get("status") not in ("queued", "running"):
                    raise TuneBatchError("重試候選的調優收據與原網格不符")
                job["case_retries"] = resumed.get("case_retries", job.get("case_retries", 0) + 1)
                job["message"] = f"{len(failed)} 組候選已排回原批次重試（第 {job['case_retries']} 次）"
                self._save()
                self._event(code, f"{job['kind']}_cases_retried", batch_id=job["batch_id"],
                            attempt=job["case_retries"], failed=len(failed))
                return True
        if status in ("queued", "running", "paused"):
            # Keep the original execution notice in the checkpoint. The live
            # optimizer separately reports whether today's inputs permit a retry.
            message = batch.get("message") or batch.get("retry_blocked_reason") or ""
            if job.get("message") != message:
                job["message"] = message
                self._save()
            return False
        if status not in ("done", "failed"):
            raise TuneBatchError(f"調優批次 {job['batch_id']} 狀態無法核對")
        cases = self._cases(batch)
        if status == "failed" or not self._complete_cases(code, job, cases):
            failed = [c for c in cases if c["status"] == "failed"]
            contract = any(c.get("error_kind") == CONTRACT_KIND for c in failed)
            message = next((c["message"] for c in cases if c["status"] != "done" and c["message"]), "")
            job.update(state="failed", cases=cases,
                       message=message or batch.get("message") or batch.get("retry_blocked_reason") or "調優計算或網格成績不完整")
            job["contract"] = contract or not failed
        else:
            job.update(state="done", cases=cases, message="")
        self._save()
        self._event(code, f"{job['kind']}_{job['state']}", batch_id=job["batch_id"])
        return True

    @staticmethod
    def _cases(batch):
        cases = []
        for case in batch.get("cases") or []:
            pips = case.get("pips") or {}
            row = {"id": case.get("id"), "params": case.get("params"), "baseline": bool(case.get("baseline")),
                   "status": case.get("status"), "expectancy_pips": pips.get("expectancy_pips"),
                   "n_trades": pips.get("n_trades"), "message": (case.get("message") or "")[-200:]}
            if (case.get("summary") or {}).get("balance_depletion"):
                row["balance_depletion"] = case["summary"]["balance_depletion"]
            if case.get("status") == "failed" and case.get("error_kind"):
                row["error_kind"] = str(case["error_kind"])[:40]
            cases.append(row)
        return cases

    def _failed_job(self, job, label, resume):
        message = f"{label}失敗：{job.get('message')}"
        if job.get("contract"):
            raise TuneBatchError(message)
        raise CaseFailure(message, resume)

    def _resume_retried(self, can_submit=None) -> bool:
        """Adopt a batch whose failed candidates were requeued after the strategy stopped on them."""
        changed = False
        for code, st in self.state["strategies"].items():
            resume = st.get("resume")
            if st.get("phase") != "error" or not isinstance(resume, dict) or code not in self.entries:
                continue
            job = st.get("grid") if resume.get("job") == "grid" else None
            if not isinstance(job, dict) or not isinstance(job.get("batch_id"), str):
                continue
            if self.pause_requested() or can_submit and not can_submit(code, self.entries[code]["version"]):
                continue
            try:
                batch = self.client.optimize_get(code, job["batch_id"])
                self._check_batch(code, self.entries[code]["version"], job, batch)
            except Exception:  # noqa: BLE001 - 查不到就維持原異常，下一輪再看
                continue
            if batch.get("id") != job["batch_id"]:
                continue
            status = batch.get("status")
            if not (status in ("queued", "running")
                    or status == "done" and self._complete_cases(code, job, self._cases(batch))):
                continue
            previous = st.pop("error", None)
            st.pop("resume")
            st["phase"] = resume.get("phase", "grid")
            job.update(state="submitted", message="")
            job.pop("contract", None)
            st.setdefault("resumed", []).append({"at": _now(), "error": previous})
            self._save()
            self._event(code, "resumed", batch_id=job["batch_id"], message=previous)
            changed = True
        return changed

    # 每份策略的步驟
    def _advance(self, code, choose_worker, can_submit) -> bool:
        st = self.state["strategies"][code]
        entry = self.entries[code]
        phase = st["phase"]
        if phase == "pending":
            if can_submit and not can_submit(code, entry["version"]):
                return False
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
            changed = self._drive_job(code, entry["version"], st["grid"], choose_worker, can_submit)
            if st["grid"]["state"] == "failed":
                self._failed_job(st["grid"], "核心網格調優", {"phase": "grid", "job": "grid"})
            if st["grid"]["state"] != "done":
                return changed
            from ..tuning.plateau import select_registered
            r = self.rules
            defaults = st["preflight"]["defaults"]
            # 核心為空（固定參數）時網格只有凍結預設值一組，改以基準是否賺錢判定，不找高原。
            result = select_registered(entry["core"], [c for c in st["grid"]["cases"] if c["status"] == "done"],
                                       default=defaults, min_trades=r["min_trades"], radius=r["radius"],
                                       min_fraction=r["min_fraction"])
            st["plateau"] = result
            if result["status"] != "selected":
                st["phase"] = "first_batch_fail"
                self._save()
                self._event(code, "first_batch_fail", message=(
                    "固定參數基準不合格：凍結預設值在調參段筆數不足或每筆期望不大於 0" if not entry["core"]
                    else "沒有符合高原條件的組合"))
                return True
            nomination = self.manifest.get("research_candidate")
            if nomination and any(nomination["params"].get(k) != v for k, v in result["params"].items()):
                st.update(phase="candidate_not_selected", error="固定手數的正式高原中心與人工提名的參數不同")
                self._save()
                self._event(code, "candidate_not_selected", params=result["params"])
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
                changed |= self._drive_job(code, entry["version"], job, choose_worker, can_submit)
                if job["state"] == "failed" and job.get("contract"):
                    raise TuneBatchError(f"非核心掃描 {job['kind']} 失敗：{job.get('message')}")
            # 非核心掃描暫時失敗、重試用完時不擋核心高原送篩；該參數標成「未知」。
            if all(j["state"] in ("done", "failed") for j in st["scans"].values()):
                st["phase"] = "mark"
                self._save()
                return True
            return changed
        if phase == "mark":
            from ..tuning.expand import expand_mark
            defaults = st["preflight"]["defaults"]
            baseline = next((c for c in st["grid"]["cases"] if c["baseline"] and c["status"] == "done"
                             and not c.get("balance_depletion")), None)
            scans, unknown = {}, {}
            for name, job in st["scans"].items():
                if job["state"] != "done":
                    unknown[name] = job.get("message") or "掃描未完成"
                    continue
                scans[name] = [{"value": c["params"][name], "expectancy_pips": c["expectancy_pips"],
                                "n_trades": c["n_trades"]}
                               for c in job["cases"] if c["status"] == "done" and not c["baseline"]
                               and not c.get("balance_depletion")]
            st["expand"] = expand_mark(baseline, scans, defaults=defaults, ratio=self.rules["expand_ratio"],
                                       min_trades=self.rules["min_trades"])
            if unknown:
                st["expand"]["unknown"] = sorted(unknown)
                for name, message in unknown.items():
                    st["expand"]["detail"][name] = {"status": "unknown", "message": str(message)[:200]}
            st["phase"] = "retune"
            self._save()
            self._event(code, "expand_marked", params=st["expand"]["params"])
            return True
        if phase == "retune":
            from ..stratgen.freeze import freeze_status
            centre = st["plateau"]["params"]
            defaults = st["preflight"]["defaults"]
            changes = {k: v for k, v in centre.items() if float(v) != float(defaults[k])}
            target = entry["version"]
            adopted = changes and self._already_retuned(code, target + 1, changes)
            if not adopted and can_submit and not can_submit(code, target):
                return False
            if not adopted:
                expected = self._source_hashes(code)
                if expected:
                    original = freeze_status(self.strategies_dir / code)
                    if (original["status"] != "frozen" or original.get("deps_changed")
                            or original["version"] != target or _hashes(original) != expected):
                        raise TuneBatchError("調參前的凍結指紋與原始登記不符")
            if not changes:
                st["retune"] = {"skipped": True, "reason": "高原中心就是凍結預設值，不升版" if entry["core"]
                                else "無可調數值參數，以凍結預設值送篩，不升版"}
            else:
                if adopted:
                    st["retune"] = {"adopted": True, "from_version": target, "to_version": target + 1, "params": changes}
                    st["retune"]["artifact_commit"] = self._commit_retuned(code, st["retune"])
                else:
                    st["retune"] = self._retune(code, entry, changes)
                if st["retune"].get("from_version") != target or st["retune"].get("to_version") != target + 1:
                    raise TuneBatchError("調參升版收據版本不符")
                target += 1
            hashes = {}
            if (self.strategies_dir / code).is_dir():
                frozen = freeze_status(self.strategies_dir / code)
                if frozen["status"] != "frozen" or frozen.get("deps_changed") or frozen["version"] != target:
                    raise TuneBatchError("送篩版本的凍結資料不符")
                hashes = _hashes(frozen)
            st.update(phase="screen", to_version=target, screen={"state": "new", "version": target, **hashes})
            self._save()
            self._event(code, "retuned" if changes else "retune_skipped", to_version=target)
            return True
        if phase == "screen":
            return self._drive_screen(code, st, can_submit)
        return False

    def _already_retuned(self, code, version, changes) -> bool:
        from ..stratgen.freeze import freeze_status, read_freeze, read_verify
        from ..stratgen.retune import read_defaults
        code_dir = self.strategies_dir / code
        status = freeze_status(code_dir)
        if status["status"] != "frozen" or status.get("deps_changed") or status["version"] != version:
            return False
        entry = self.entries[code]
        old = _hashes(self.state["strategies"][code]["preflight"]) or _hashes(entry)
        reason_path = code_dir / f"screen_v2_upgrade_{code}_v{version}.json"
        raw = _git_head_blob(self.repo_root, self._rel(reason_path))
        if not raw or reason_path.is_symlink() or not reason_path.is_file() or reason_path.read_bytes() != raw:
            raise TuneBatchError("目前已升版，無法核實本批次的升版理由")
        reason = json.loads(raw)
        sheet = (code_dir / "規則單.md").read_text(encoding="utf-8")
        freeze = read_freeze(code_dir) or {}
        verify = read_verify(code_dir) or {}
        metadata = (freeze.get("current") or {}).get("screen_v2") or {}
        original = {k: reason.get("from_" + k) for k in HASH_FIELDS}
        if (reason.get("rationale") != (entry.get("reason") or self.default_reason(entry)).strip()
                or reason.get("from_strategy_code") != code or reason.get("from_version") != version - 1
                or reason.get("target_version_id") != f"{code}:v{version}"
                or f"升版理由文件 {self._rel(reason_path)}。" not in sheet
                or any(original[k] != v for k, v in old.items())
                or not any(v.get("version") == version - 1 and _hashes(v) == original for v in freeze.get("history", []))
                or metadata.get("classification") != "B" or metadata.get("family_id") != reason.get("family_id")
                or verify.get("passed") is not True or _hashes(verify) != _hashes(status)):
            raise TuneBatchError("已升版策略的來源、理由或目標與本批次不同")
        defaults = read_defaults((code_dir / "strategy.py").read_text(encoding="utf-8"))
        if not all(defaults.get(k) == v for k, v in changes.items()):
            raise TuneBatchError("已升版策略的參數與本批次選出的高原中心不同")
        return True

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
        return commit_retuned(self.strategies_dir / code, rec)

    def _accept_screen_receipt(self, code, st, job):
        sc = st["screen"]
        if (not isinstance(job, dict) or job.get("code") != code
                or type(job.get("version")) is not int or job["version"] != sc["version"]):
            raise TuneBatchError("篩選收據的策略或凍結版本不符")
        expected = _hashes(sc)
        job_id, state = job.get("id"), job.get("state")
        if job_id is not None:
            if (not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id) or state not in SCREEN_STATES
                    or any(job.get(k) != v for k, v in expected.items())):
                raise TuneBatchError(f"篩選收據的任務、凍結指紋或狀態不符（{state}）")
            sc.update(state="submitted", job_id=job_id, job_state=state)
        elif job.get("record_state") == "current":
            if (state != "done" or type(job.get("record_version")) is not int or job["record_version"] != sc["version"]
                    or not all(isinstance(job.get("record_" + k), str)
                               and re.fullmatch("[0-9a-f]{64}", job["record_" + k]) for k in HASH_FIELDS)
                    or any(job.get("record_" + k) != v for k, v in expected.items())):
                raise TuneBatchError("既有篩選記錄與目標凍結指紋不符")
            sc.update(state="recorded", job_state="done")
        elif state == "idle":
            return False
        else:
            raise TuneBatchError("篩選回覆缺少有效任務或相符的既有記錄")
        for key in ("message", "skipped", "skipped_since"):
            sc.pop(key, None)
        st["phase"] = "done"
        self._save()
        self._event(code, "screen_recorded" if sc["state"] == "recorded" else "screen_submitted",
                    **({"job_id": job_id} if job_id else {"version": sc["version"]}))
        return True

    def _drive_screen(self, code, st, can_submit) -> bool:
        sc = st["screen"]
        if sc["state"] not in ("new", "submitting"):
            return False
        if self._accept_screen_receipt(code, st, self.client.screen_job(code)):
            return True
        if can_submit and not can_submit(code, sc["version"]):
            return False
        sc.update(state="submitting", submitted_at=_now())
        self._save()
        item = {"code": code, "version": sc["version"], **_hashes(sc)}
        out = self.client.screen_submit([item], worker=self.screen_worker)
        if not isinstance(out, dict):
            raise ConsoleUnavailable("等待分析平台確認篩選提交收據")
        jobs = out.get("jobs") or []
        if jobs:
            if len(jobs) != 1 or not isinstance(jobs[0], dict):
                raise TuneBatchError("送篩回覆缺少目標版本的任務收據")
            receipt = jobs[0]
            if receipt.get("id") and any(k not in receipt for k in _hashes(sc)):
                # The public batch POST may return a compact row. Its detailed receipt must identify that same job.
                detail = self.client.screen_job(code)
                if not isinstance(detail, dict) or any(detail.get(k) != receipt.get(k) for k in ("id", "code", "version")):
                    raise TuneBatchError("送篩回覆與後續查得的任務身份不符")
                receipt = {**_hashes(detail), **receipt}
            if not self._accept_screen_receipt(code, st, receipt):
                raise TuneBatchError("送篩回覆缺少目標版本的任務收據")
            return True
        rejected = (out.get("rejected") or [None])[0]
        if not isinstance(rejected, dict):
            raise ConsoleUnavailable("等待分析平台確認篩選提交收據")
        reason = str(rejected.get("reason") or "")
        if rejected.get("status") in ("skipped", "deferred") or _temporary_response(
                rejected.get("http_status", 409), reason):
            # Public batch responses omit HTTP status. Reconcile the receipt before trying again.
            sc["message"] = reason
            if rejected.get("status") == "skipped":
                sc["skipped"] = sc.get("skipped", 0) + 1 if type(sc.get("skipped")) is int else 1
                sc.setdefault("skipped_since", _now())
            self._save()
            return False
        raise TuneBatchError(f"送篩被拒：{reason or out}")

    # 主循環
    def step(self, *, choose_worker=None, can_submit=None) -> bool:
        progressed = False
        for code in self.entries:
            if self.pause_requested():
                break
            st = self.state["strategies"][code]
            while st["phase"] not in TERMINAL and not self.pause_requested():
                try:
                    advanced = self._advance(code, choose_worker, can_submit)
                    if st.pop("waiting", None):
                        self._save()
                    if not advanced:
                        break
                    progressed = True
                except Exception as exc:  # noqa: BLE001 - 單份失敗記錄後續跑下一份
                    if (isinstance(exc, (ConsoleUnavailable, TimeoutError, ConnectionError, urllib.error.URLError,
                                         IncompleteRead)) or _temporary_response(getattr(exc, "status", None), str(exc))):
                        message = str(exc)[:400] or "等待分析平台回覆"
                        if st.get("waiting") != message:
                            st["waiting"] = message
                            self._save()
                        break
                    st.pop("waiting", None)
                    st.update(phase="error", error=f"{type(exc).__name__}: {exc}"[:800])
                    if isinstance(exc, CaseFailure):
                        st["resume"] = exc.resume
                    self._save()
                    self._event(code, "error", message=st["error"])
                    progressed = True
                    break
        return progressed

    def finished(self) -> bool:
        return all(st["phase"] in TERMINAL for st in self.state["strategies"].values())

    @contextmanager
    def _runner_lock(self):
        import fcntl
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with (self.state_dir / "runner.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            # Observers read this owner note instead of probing the lock, so they can never
            # make a concurrent CLI run report the batch as busy.
            owner = self.state_dir / OWNER_NAME
            _atomic_write(owner, {"pid": os.getpid(), "since": _now()})
            try:
                self.state = self._load_state()
                yield True
            finally:
                try:
                    owner.unlink()
                except FileNotFoundError:
                    pass

    def recover_rejected_grid(self, code, *, manifest_sha256, reason, apply=False):
        """Preview or authorize one recovery of the original, pre-receipt parameter rejection.

        The checkpoint is the durable audit record. Only the normal runner can submit work.
        """
        if manifest_sha256 != self.sha or code not in self.entries:
            raise TuneBatchError("請指定原策略代號及完整清單 SHA-256")
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
            raise TuneBatchError("請提供 1 至 500 字的故障修正／恢復理由")
        if type(apply) is not bool:
            raise TuneBatchError("apply 須為布林值")
        if not self.state_path.is_file() or not (self.state_dir / "runner.lock").is_file():
            raise TuneBatchError("原始執行器檢查點或鎖檔不存在")
        with self._runner_lock() as acquired:
            if not acquired:
                raise TuneBatchError("另一個執行器正在跑這份清單")
            sealed, digest = load_manifest(self.manifest_path, self.repo_root)
            if (digest != self.sha or sealed != self.manifest
                    or self.state["manifest_path"] != self._rel(self.manifest_path)):
                raise TuneBatchError("原始清單或登記路徑已改變")
            st = self.state["strategies"][code]
            try:
                with (self.state_dir / EVENTS_NAME).open(encoding="utf-8") as stream:
                    events = [e for line in stream if (e := json.loads(line)).get("code") == code]
            except (OSError, ValueError, AttributeError) as exc:
                raise TuneBatchError("無法核對原始執行事件") from exc
            event_name = "rejected_grid_recovered"
            if marked := st.get("grid_recovery"):
                # A crash can leave the atomic checkpoint written just before the append-only event.
                if apply and not any(e.get("event") == event_name for e in events):
                    self._event(code, event_name, **marked)
                return {**marked, "applied": True}
            rejection = re.fullmatch(r"ApiError: 這個策略沒有參數 ([A-Za-z_][A-Za-z0-9_]*)", str(st.get("error")))
            if (set(st) != {"phase", "error", "preflight", "grid"} or st["phase"] != "error" or not rejection
                    or [e.get("event") for e in events] != ["preflight_ok", "error"]
                    or events[-1].get("message") != st["error"]):
                raise TuneBatchError("只有首次核心網格送出時的參數解析拒絕可恢復，或已有後續紀錄")
            entry = self.entries[code]
            job = st["grid"]
            expected = {**self._new_job(code, "grid", entry["core"]), "state": "submitting"}
            if (not isinstance(job, dict) or set(job) != set(expected) | {"worker", "submitted_at"}
                    or any(job[k] != v for k, v in expected.items()) or not job.get("submitted_at")):
                raise TuneBatchError("原始網格、client_ref 或提交階段不符，或已有調優收據")
            hashes = _hashes(entry)
            current = self.preflight_fn(entry)
            if (len(hashes) != len(HASH_FIELDS) or hashes != _hashes(current) or current != st["preflight"]):
                raise TuneBatchError("原始清單、檢查點與目前凍結預檢的參數或兩個指紋不符")
            parameter = rejection[1]
            prior = self._recovery_receipt(code, job, parameter)
            audit = {"manifest_sha256": digest, "version": entry["version"], **hashes, "client_ref": job["client_ref"],
                     "parameter": parameter, "original_error": st["error"], "original_worker": job["worker"],
                     "original_submitted_at": job["submitted_at"], "reason": reason.strip(), "adopted_batch_id": prior}
            if apply:
                audit["authorized_at"] = _now()
                if prior:
                    job.update(state="submitted", batch_id=prior)
                st.pop("error")
                st.update(phase="grid", grid_recovery=audit)
                self._save()
                self._event(code, event_name, **audit)
            return {**audit, "applied": apply}

    def tick(self, *, choose_worker=None, can_submit=None) -> dict:
        """Advance available work once, without waiting for capacity or resuming an operator pause."""
        with self._runner_lock() as acquired:
            if acquired and not self.pause_requested() and self.state_path.is_file():
                self._resume_retried(can_submit)
            if acquired and not self.pause_requested() and not self.finished():
                if not self.state_path.is_file():
                    self._save()
                self.step(choose_worker=choose_worker, can_submit=can_submit)
            return {**self.status(), "runner_busy": not acquired}

    def run(self, *, poll_seconds=30.0, once=False) -> dict:
        with self._runner_lock() as acquired:
            if not acquired:
                raise TuneBatchError("另一個執行器正在跑這份清單") from None
            try:
                (self.state_dir / PAUSE_NAME).unlink()
            except FileNotFoundError:
                pass
            if not self.state_path.is_file():
                self._save()
            self._resume_retried()
            while True:
                self.step()
                if self.finished() or self.pause_requested() or once:
                    break
                self.sleep(poll_seconds)
            return self.status()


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
