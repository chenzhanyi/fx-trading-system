"""Platform controlled execution of Codex review calculations."""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import sandbox, worker_process
from .prompts import REVIEW_EVIDENCE_NOTE, REVIEW_RESULT_EXAMPLE, REVIEW_UNKNOWN_RULES

SCRIPT_REL = Path("calc/audit.py")
SCRIPT_MAX = 64 * 1024


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def correction_note(error: str) -> str:
    """One syntax-correction round: the platform compiled (did not run) the script and it failed."""
    return f"""
## 上一次的情況：核算腳本沒有通過平台的語法檢查（修正機會只有這一次）

平台用 Python `compile()` 編譯了你寫的 `calc/audit.py`（只編譯、沒有執行），得到下面的錯誤：

```
{error[:4000]}
```

請先讀現有的 `calc/audit.py`，就地修正語法／縮排錯誤，並通讀全文確認沒有同類錯誤；核算邏輯、輸出規約和下面的全部要求不變。仍然只能修改 `calc/audit.py`，仍然不得執行腳本或任何 Python 命令。修正後平台會再編譯一次，通過了才在沙盒裡按原有時間與輸出上限完整執行；仍不通過，這次抽查判為失敗。
"""


def prepare_task(code: str, sample_file: str, correction: str | None = None) -> str:
    return f"""# __CALC_PREPARE__ 任務：準備成交核算腳本（策略代號 {code}）
平台對 `calc/audit.py` 設有 64 KiB（65,536 bytes）檔案上限；超出會直接判為 invalid，沒有執行結果。請將腳本控制在此上限內，優先重用允許路徑中的既有資料與精簡共用計算函式，不要把成批行情、重複常數或整段資料內嵌在腳本中。腳本大小按 UTF-8 bytes 計，不是字元數。
逐份閱讀允許的材料：{_review_materials(code, sample_file)}再讀引擎統一行為。可用只讀 shell 命令（如 cat/sed）閱讀工作目錄中的上述材料。只能建立 `calc/audit.py`，不得修改其他文件。先讀 `strategies/{code}/抽查/{Path(sample_file).stem}.json`，核對 manifest 的 SHA256、schema 和 rows。你必須在 `calc/audit.py` 腳本中使用 `numpy.load(npz, allow_pickle=False)` 載入同 stem `.npz`；準備階段只寫腳本，不可執行它。欄位與時間契約以 manifest 為準：所有時間均為 UTC；M1 的 `time` 是開盤時間（UTC epoch ns），該 bar 收盤時間是 `time + 60秒`；M1 基本欄名是 `time` 與 bid/ask OHLC，不能假設有 `M1_close_time`；較高週期有 `<tf>_open_time` / `<tf>_close_time` 及對應 OHLC。若且唯若 `columns_by_timeframe` 列出，M1 還可能有 `volume`、`source`；高週期對應名稱為 `<tf>_volume`、`<tf>_source`。不要假設它們一定存在，不要缺欄時補造零值。`volume` 是 source-specific 原始欄位，高週期 volume 是可用 M1 volume 加總；`source` 是來源代號，高週期混源時為 `mixed`。核對 `volume_contract`：本系統歷史包 volume 為來源提供的小數值，OANDA volume 是整數報價次數，不能跨來源比較，也不能把 FX volume 當股票成交量、逐筆價量分布、Level 2、訂單流或情緒資料。按 `columns_by_timeframe` 和 manifest 的實際列表載入，不要只因規則提到 VWAP 就假定 volume 欄缺失或語義等價。按 `timeframe_bounds` 使用每週期實際首末 open/close 和 rows；`warmup_start` 是請求下界，不保證附件從該時刻開始。上游 verify.py 已按 warmup_start 剪裁 M1 來源列，核對附件實際起點時使用 timeframe_bounds；高週期由可用 M1 直接重採樣，首根可能是跨越 warmup_start 的 partial edge bar，不能只因 open_time 較早而報錯。M1/Htf 有來源缺口，勿合成不存在的 bars。時間可用作歷史須 `close_time <= decision_time`；引擎決策 bar 還必須 `open_time >= tuning_start` 且 `close_time <= end_exclusive`，決策發生於收盤，故 open_time 早於 tuning_start、close_time 晚於其後的 HTF bar 只能是歷史，不可作決策 bar。平台 M5/M15/H1 分桶按 UTC；H4/D1 使用 `America/New_York` 17:00 交易日界並自動處理 DST。策略自身日界可能不同，只依規則單明示的時區/邊界判斷，禁止把平台重採樣時區當成策略時鐘或臆測策略時鐘。截止契約：`cutoff_exclusive` = min(抽樣成交最後出場時刻 + 1 分鐘, `end_exclusive`)，附件 M1 僅含開盤時間早於它的列，高週期列的 close_time 不晚於它；附件最後一根 M1 的開盤時間見 manifest 的 `last_m1_open_time`（收盤 `last_m1_close_time`），兩者與截止的關係見 `cutoff_contract`。最後一筆抽樣成交是「數據結束強平」（end_of_data）時，它的出場時刻就是最後一根 M1 的收盤時刻，所以 `cutoff_exclusive` 可以比最後一根 M1 的收盤晚至多 1 分鐘；腳本不得斷言 `最後一根開盤 + 1 分鐘 == cutoff_exclusive`，要用 `last_m1_open_time` 定位最後一根，並接受 `cutoff_exclusive - last_m1_close_time` 在 0 到 60 秒之間（以 `cutoff_contract.cutoff_minus_last_m1_close_seconds` 為準）。不可載入策略快照或使用當前指標/P&L。從 `tuning_start` 起才重放決策；`tuning_start` 前實際提供的歷史（`warmup_start` 僅為請求下界，實際起點以 `timeframe_bounds` 為準）只用於指標暖機，不可在其上持倉或執行決策。若 replay 成交序列首次分歧，必須在輸出中保留首差兩側候選時間/週期/bar index、UTC 開收盤、適用日界與明示時區/offset、warmup/startup、入場條件及持倉/掛單狀態消耗原因；不能只有 ordinal/計數或時間，不能按總筆數差推斷哪一方錯。對每筆成交要按規則單完整檢查全部適用的入場條件、成交觸發與狀態前史、止損/止盈、持倉更新及出場條件。指標/訊號只能用在訊號時間已收盤的 bars，不能前視；成交觸發按引擎統一行為使用觸發 M1 bar 的開高低價，不能使用觸發之後的 bars。同一根 bar 內多事件次序按引擎明定慣例處理（例如 both_stop 是止損優先，缺口開盤依開盤價成交）；只有規則與引擎皆未定，且不同順序確實改變結論時，才標記無法核實，不要要求引擎規則之外的 tick 證據。
{REVIEW_EVIDENCE_NOTE}腳本遇到規則單沒寫清楚的地方不要報錯退出：照常輸出該筆的 checks，在 result 寫明是哪一條規則、原句、可能的幾種理解各自的計算結果。

stdout 必須是 JSON Lines，每筆成交一個物件：`{{"trade":"成交編號","checks":[{{"rule":"E1","inputs":"使用的數據及時間","calculation":"計算步驟/缺少數據原因","result":"數值或無法計算原因"}}]}}`。涵蓋每個 sample trade ID 一次且僅一次；checks 應逐項列出所有適用規則，不能因只有一項 check 就表示通過；每項 rule/calculation/result 都是非空字串。完整計算可在腳本內使用數組/歷史，但 stdout 只保留判定所需摘要數值、時間、條件結果和最短推導；不可輸出完整 OHLC/指標陣列、整個窗口、240根列表、完整候選/狀態history或 holding_decisions 等巢狀全量資料。每筆只輸出該成交逐條規則核對所需的有限字段，務必保留成交ID、可複核的關鍵輸入和比較值；不要把大對象序列化進 check.result。全部樣本的stdout總量必須低於平台 512 KiB 上限，目標每筆不超過 8 KiB；若過大，縮減重複/非決定性細節，不可省略任何成交、適用規則或把資料分多次輸出。這些只是計算紀錄，不能輸出符合/不符合 verdict。腳本須包含 SHA/schema 驗證和清楚錯誤。可用只讀 shell 命令閱讀允許的workspace材料；不得執行計算腳本、任何Python計算命令或替代解譯器，不得聲稱腳本已執行，不得產生 verdict，不得使用其他路徑。
{correction or ''}"""


def evidence_task(code: str, sample_file: str, report_file: str, stdout: str, stderr: str,
                  returncode: int) -> str:
    return f"""# __CALC_CONCLUSION__ 任務：依據平台計算結果完成抽查（策略代號 {code}）

先逐份閱讀：{_review_materials(code, sample_file)}再讀引擎統一行為。平台已實際執行核算腳本，return code={returncode}；完整stdout、stderr及hash/狀態分別在 `calc/platform-stdout.jsonl`、`calc/platform-stderr.txt`、`calc/platform-result.json`。必須讀完整 stdout 文件（不是摘要），只用其中實際計算行作證據，不可假定未輸出的數值或自行聲稱平台成功。按每筆成交核對所有適用規則及輸出中的每條 checks；訊號判斷只能使用訊號時已收盤 bars，觸發成交可按引擎規則使用觸發 M1 bar 的高低價。同一 bar 內多事件依引擎明定慣例處理（如 both_stop 止損優先、缺口開盤依開盤價成交）；只有規則與引擎皆未定且不同順序確實改變判定時，才標「算不出來」，不得要求更細 tick 證據。對照計算數與成交樣本，僅完整核實全部適用條件後才能「符合」。對照結果不符時明確指出規則條款和實際數值。
{REVIEW_EVIDENCE_NOTE}

{REVIEW_UNKNOWN_RULES}
唯一可寫路徑：`strategies/{code}/抽查/{report_file}`。不可改核算腳本、stdout/stderr、平台結果或原始輸入。不得用任何其他命令執行腳本。

報告末尾和最後回覆末尾都附完全相同的機器結論區塊，Markdown fence language 必須逐字是 `結論JSON`（不可改成 `json` 或標題）；格式如下：
```結論JSON
{REVIEW_RESULT_EXAMPLE}
```
`verdict` 只能是「符合」「不符合」「算不出來」；每一筆成交必須有一項。`cause`／`clause`／`suggestion`／`missing` 只在「算不出來」時寫。報告正文可有其他 JSON 或 code fence，但不要把它們當作此結論區塊。
"""


def _review_materials(code: str, sample_file: str) -> str:
    return f"- 規則單：`strategies/{code}/規則單.md`\n- 抽樣成交與前後K線：`strategies/{code}/抽查/{sample_file}`\n- 引擎統一行為：`引擎統一行為.md`\n"


def validate_script(work: Path) -> tuple[bytes | None, str | None]:
    work = Path(work).resolve()
    calc = work / "calc"
    script = calc / SCRIPT_REL.name
    if calc.is_symlink() or not calc.is_dir() or script.is_symlink() or not script.is_file():
        return None, "缺少普通檔案 calc/audit.py（不接受符號連結）"
    try:
        resolved = script.resolve(strict=True)
        if resolved.parent != calc or resolved.is_symlink():
            return None, "計算腳本路徑無效"
        if script.stat().st_size > SCRIPT_MAX:
            return None, f"計算腳本超過 {SCRIPT_MAX} bytes 上限"
        return script.read_bytes(), None
    except OSError as e:
        return None, f"無法讀取計算腳本：{e}"


def syntax_check(work: Path, log_dir: Path, attempt: int) -> str | None:
    """Compile (never execute) calc/audit.py before the sandbox run; keep every attempt on disk.

    Returns the compiler traceback when the script does not compile, else None. Path/size problems
    are left to run_script, which records them as an invalid script exactly as before.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    script, invalid = validate_script(work)
    if invalid:
        return None
    (log_dir / f"calc-audit-attempt{attempt}.py").write_bytes(script)
    error = None
    try:
        compile(script, str(SCRIPT_REL), "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as e:            # IndentationError/TabError are SyntaxError; ValueError = NUL bytes
        import traceback
        error = "".join(traceback.format_exception_only(type(e), e)).strip()
    except (RecursionError, MemoryError) as e:
        error = f"{type(e).__name__}: 編譯時超出解譯器限制（腳本巢狀過深或過大）"
    record = {"attempt": attempt, "sha256": hashlib.sha256(script).hexdigest(), "compiled": error is None,
              "error": error, "note": "平台只編譯、不執行腳本"}
    (log_dir / f"calc-syntax-attempt{attempt}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return error


def snapshot_inputs(work: Path, code: str, sample_file: str) -> dict:
    """Hash immutable sheet/sample/evidence inputs shared by both agent stages."""
    work = Path(work)
    base = work / "strategies" / code
    paths = [base / "規則單.md", base / "抽查" / sample_file,
             base / "抽查" / (Path(sample_file).stem + ".json"),
             base / "抽查" / (Path(sample_file).stem + ".npz"), work / "引擎統一行為.md"]
    result = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"核算輸入缺少或不是普通檔案：{path.name}")
        result[str(path.relative_to(work))] = file_sha256(path)
    return result


def validate_manifest(sample: Path) -> str | None:
    """Validate bounded evidence package and bind its manifest to the NPZ bytes."""
    sample = Path(sample)
    manifest, npz = sample.with_suffix(".json"), sample.with_suffix(".npz")
    try:
        if any(p.is_symlink() or not p.is_file() for p in (manifest, npz)):
            return "抽查數據附件缺少或不是普通檔案"
        if manifest.stat().st_size > 1024 * 1024:
            return "抽查 manifest 超過 1 MiB"
        size = npz.stat().st_size
        if size <= 0 or size > 128 * 1024 * 1024:
            return "抽查 NPZ 為空或超過 128 MiB"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        required = ("schema_version", "format", "symbol", "timeframe", "tuning_start",
                    "end_exclusive", "warmup_start", "cutoff_exclusive", "rows_by_timeframe",
                    "columns_by_timeframe", "sha256", "size_bytes")
        if not isinstance(data, dict) or any(k not in data for k in required):
            return "抽查 manifest 欄位不完整"
        if data.get("schema_version") != 1 or isinstance(data.get("schema_version"), bool) or \
                data.get("format") != "numpy.npz" or data.get("timeframe") != "M1" or \
                not isinstance(data.get("rows_by_timeframe"), dict) or \
                not isinstance(data.get("columns_by_timeframe"), dict):
            return "抽查 manifest schema 不正確"
        actual = file_sha256(npz)
        if data.get("size_bytes") != size or data.get("sha256") != actual:
            return "抽查 NPZ 與 manifest hash/size 不一致"
        return None
    except (OSError, UnicodeError, ValueError, TypeError):
        return "抽查 manifest/NPZ 無法讀取或格式無效"


def sampled_trade_ids(sample_text: str) -> list[str]:
    import re
    return [m.group(1).strip() for m in re.finditer(
        r"^## 第\s*\d+\s*筆（成交編號\s*([^，）]+)", sample_text, re.M)]


def validate_output(stdout: str, expected_ids: list[str]) -> str | None:
    """Require one structured calculation-evidence row for every sampled trade."""
    if not stdout.strip():
        return "平台計算沒有輸出可審核結果"
    records = []
    try:
        for line in stdout.splitlines():
            if line.strip():
                item = json.loads(line)
                if not isinstance(item, dict):
                    raise ValueError
                records.append(item)
    except (ValueError, TypeError):
        return "平台計算輸出不是有效 JSON Lines"
    ids = [str(item.get("trade", "")).strip() for item in records]
    if len(ids) != len(expected_ids) or len(set(ids)) != len(ids) or set(ids) != set(expected_ids):
        return "平台計算輸出的成交編號覆蓋不完整或重複"
    for item in records:
        checks = item.get("checks")
        if not isinstance(checks, list) or not checks:
            return f"成交 {item['trade']} 缺少計算證據"
        for check in checks:
            if not isinstance(check, dict) or any(not isinstance(check.get(k), str) or not check[k].strip()
                                                  for k in ("rule", "calculation", "result")):
                return f"成交 {item['trade']} 的計算證據結構不完整"
    return None


def verify_evidence_artifacts(work: Path, log_dir: Path, evidence: dict) -> bool:
    """Check the executed script and captured streams still match recorded hashes."""
    try:
        return (
            file_sha256(Path(work) / SCRIPT_REL) == evidence["sha256"]
            and file_sha256(Path(log_dir) / "calc-audit.py") == evidence["sha256"]
            and file_sha256(Path(log_dir) / "calc-stdout.txt") == evidence["stdout_sha256"]
            and file_sha256(Path(log_dir) / "calc-stderr.txt") == evidence["stderr_sha256"]
            and file_sha256(Path(work) / "calc" / "platform-stdout.jsonl") == evidence["stdout_sha256"]
            and file_sha256(Path(work) / "calc" / "platform-stderr.txt") == evidence["stderr_sha256"]
            and json.loads((Path(log_dir) / "calc-result.json").read_text(encoding="utf-8")) == evidence
            and json.loads((Path(work) / "calc" / "platform-result.json").read_text(encoding="utf-8")) == evidence
        )
    except (KeyError, OSError):
        return False


def publish_evidence(work: Path, log_dir: Path, evidence: dict) -> None:
    """Expose full bounded platform output to stage two as readonly workspace inputs."""
    import shutil
    calc = Path(work) / "calc"
    shutil.copyfile(Path(log_dir) / "calc-stdout.txt", calc / "platform-stdout.jsonl")
    shutil.copyfile(Path(log_dir) / "calc-stderr.txt", calc / "platform-stderr.txt")
    (calc / "platform-result.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_group(pgid: int, *, grace_s: float = .25) -> bool:
    """TERM then KILL every remaining process in this runner's private session."""
    if not _group_alive(pgid):
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    except PermissionError:
        # An exiting group may still be visible. Only disappearance confirms cleanup.
        pass
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and _group_alive(pgid):
        time.sleep(.02)
    if _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and _group_alive(pgid):
            time.sleep(.02)
    return _group_alive(pgid)


def run_script(work: Path, log_dir: Path, *, timeout_s: float, max_output_bytes: int,
               cancelled=lambda: False, on_start=None) -> dict:
    """Validate, execute via calc_profile, and durably record actual platform evidence."""
    work, log_dir = Path(work).resolve(), Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    script, invalid = validate_script(work)
    evidence = {"state": "invalid", "sha256": None, "returncode": None, "duration_s": 0.0}
    if invalid:
        evidence["error"] = invalid
        _write_evidence(log_dir, evidence, b"", b"")
        return evidence
    evidence["sha256"] = hashlib.sha256(script).hexdigest()
    (log_dir / "calc-audit.py").write_bytes(script)
    if not sandbox.available():
        evidence.update(state="unavailable", error="缺少 macOS sandbox-exec，拒絕執行計算腳本")
        _write_evidence(log_dir, evidence, b"", b"")
        return evidence
    profile = sandbox.calc_profile(work)
    profile_path = log_dir / "calc-audit.sb"
    profile_path.write_text(profile, encoding="utf-8")
    launcher = ("import resource,runpy,sys; "
                "resource.setrlimit(resource.RLIMIT_FSIZE,(8388608,8388608)); "
                f"sys.argv=[{str(SCRIPT_REL)!r}]; runpy.run_path({str(SCRIPT_REL)!r},run_name='__main__')")
    argv = sandbox.sandboxed_argv(profile_path, [sys.executable, "-I", "-c", launcher])
    proc = None
    out = bytearray()
    err = bytearray()
    started = time.monotonic()
    state = {"reason": None, "total": 0, "stored": 0, "collect": True}
    output_lock = threading.Lock()
    try:
        proc = worker_process.launch(
            argv, cwd=str(work), env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8",
                                      "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
                                      "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
                                      "MKL_NUM_THREADS": "1", "VECLIB_MAXIMUM_THREADS": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
        if on_start:
            on_start(proc)
        def stop(reason):
            if state["reason"] is None:
                state["reason"] = reason
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        def reader(pipe, buf):
            while True:
                try:
                    chunk = pipe.read(4096)
                except OSError:
                    break
                if not chunk:
                    break
                with output_lock:
                    if not state["collect"]:
                        continue
                    state["total"] += len(chunk)
                    room = max(0, max_output_bytes + 1 - state["stored"])
                    kept = chunk[:room]
                    buf.extend(kept)
                    state["stored"] += len(kept)
                    too_big = state["total"] > max_output_bytes
                if too_big:
                    stop("too_big")
        threads = [threading.Thread(target=reader, args=(proc.stdout, out), daemon=True),
                   threading.Thread(target=reader, args=(proc.stderr, err), daemon=True)]
        for t in threads: t.start()
        while proc.poll() is None:
            if time.monotonic() - started > timeout_s:
                stop("timeout")
            elif cancelled():
                stop("cancelled")
            if state["reason"]:
                try: proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try: os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError): pass
                break
            time.sleep(.05)
        proc.wait()
        child_group_found = _group_alive(proc.pid)
        group_uncleared = _terminate_group(proc.pid)
        if child_group_found and state["reason"] is None:
            state["reason"] = "unexpected_child"
        for t in threads: t.join(timeout=2)
        with output_lock:
            state["collect"] = False
        if any(t.is_alive() for t in threads):
            # The entire process group has been killed. Closing read descriptors is
            # a final bounded drain safeguard; reader threads can no longer mutate buffers.
            for pipe in (proc.stdout, proc.stderr):
                try: os.close(pipe.fileno())
                except OSError: pass
            for t in threads: t.join(timeout=.5)
        if group_uncleared or any(t.is_alive() for t in threads):
            state["reason"] = "cleanup_failed"
        evidence.update(state=state["reason"] or ("ok" if proc.returncode == 0 else "error"),
                        returncode=proc.returncode, duration_s=round(time.monotonic() - started, 3))
        if evidence["state"] != "ok":
            evidence["error"] = {"timeout": "計算逾時", "too_big": "計算輸出超過上限", "cancelled": "計算已取消",
                                  "unexpected_child": "計算程序退出時仍有子程序；已清理整個程序群組",
                                  "cleanup_failed": "計算程序群組未能完整清理"}.get(evidence["state"], "計算程序失敗")
    except OSError as e:
        evidence.update(state="error", error=f"計算程序無法啟動：{e}", duration_s=round(time.monotonic() - started, 3))
    finally:
        if proc:
            if proc.poll() is None:
                _terminate_group(proc.pid, grace_s=.1)
                proc.wait()
            else:
                _terminate_group(proc.pid, grace_s=.1)
    try:
        if file_sha256(work / SCRIPT_REL) != evidence["sha256"]:
            evidence.update(state="mutated", error="計算腳本在平台執行期間被修改")
    except OSError:
        evidence.update(state="mutated", error="計算腳本在平台執行期間消失")
    evidence["stdout_sha256"] = hashlib.sha256(out).hexdigest()
    evidence["stderr_sha256"] = hashlib.sha256(err).hexdigest()
    _write_evidence(log_dir, evidence, bytes(out), bytes(err))
    return evidence


def _write_evidence(log_dir: Path, evidence: dict, stdout: bytes, stderr: bytes):
    (log_dir / "calc-stdout.txt").write_bytes(stdout)
    (log_dir / "calc-stderr.txt").write_bytes(stderr)
    (log_dir / "calc-result.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
