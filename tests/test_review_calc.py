from __future__ import annotations

import json
import hashlib
import os
import time
from pathlib import Path

import pytest

from fx.genflow import prompts, review_calc, sandbox


def test_validate_script_requires_plain_fixed_path(tmp_path):
    work = tmp_path / "ws"
    (work / "calc").mkdir(parents=True)
    script = work / "calc" / "audit.py"
    script.write_text("print('ok')")
    assert review_calc.validate_script(work)[0] == b"print('ok')"
    outside = tmp_path / "outside.py"
    outside.write_text("print('bad')")
    script.unlink()
    script.symlink_to(outside)
    assert review_calc.validate_script(work)[1]
    script.unlink()
    script.write_bytes(b"x" * (review_calc.SCRIPT_MAX + 1))
    assert "超過" in review_calc.validate_script(work)[1]


def test_codex_review_prompts_follow_platform_calculation_contract():
    prepare = review_calc.prepare_task("alpha", "sample.md")
    assert "在 `calc/audit.py` 腳本中使用 `numpy.load(npz, allow_pickle=False)`" in prepare
    assert "64 KiB（65,536 bytes）檔案上限" in prepare
    assert "不要把成批行情" in prepare
    assert "準備階段只寫腳本，不可執行它" in prepare
    assert "both_stop 是止損優先" in prepare
    assert "缺口開盤依開盤價成交" in prepare
    assert "每筆不超過 8 KiB" in prepare and "512 KiB 上限" in prepare
    assert "不可輸出完整 OHLC/指標陣列" in prepare
    assert "不可省略任何成交、適用規則" in prepare
    assert "partial edge bar" in prepare
    assert "open_time >= tuning_start" in prepare
    assert "`volume`、`source`" in prepare
    assert "<tf>_volume" in prepare and "<tf>_source" in prepare
    assert "不能跨來源比較" in prepare
    assert "Level 2" in prepare
    assert "`warmup_start` 是請求下界" in prepare
    assert "上游 verify.py 已按 warmup_start 剪裁 M1 來源列" in prepare
    assert "亦不代表該高週期重採樣曾先過濾更早來源列" not in prepare
    review_task = prompts.task_review("alpha", "sample.md", "report.md")
    assert "上游 verify.py 已按 warmup_start 剪裁 M1 來源列" in review_task
    assert "這不代表來源列已按 warmup_start 過濾" not in review_task
    assert "America/New_York" in prepare
    assert "首差兩側候選時間/週期/bar index" in prepare
    conclusion = review_calc.evidence_task("alpha", "sample.md", "report.md", "", "", 0)
    assert "同一 bar 內多事件依引擎明定慣例處理" in conclusion
    assert "不得要求更細 tick 證據" in conclusion
    assert "```結論JSON" in conclusion
    assert "不要把它們當作此結論區塊" in conclusion
    dynamic_review = prompts.system_prompt("review")
    assert "`volume` 與 `source`" in dynamic_review
    assert "小數值 volume" in dynamic_review and "整數報價次數" in dynamic_review
    assert "不提供股票市場成交量" in dynamic_review
    assert "```結論JSON" in dynamic_review
    assert "核算腳本準備與輸出規約" in dynamic_review
    assert "不得輸出完整 OHLC/指標數組" in dynamic_review
    assert "512 KiB" in dynamic_review and "8 KiB" in dynamic_review
    assert "不得截斷" in dynamic_review


def test_syntax_check_compiles_without_executing_and_keeps_attempts(tmp_path):
    work, logs = tmp_path / "ws", tmp_path / "logs"
    (work / "calc").mkdir(parents=True)
    marker = tmp_path / "executed"
    script = work / "calc" / "audit.py"
    script.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    assert review_calc.syntax_check(work, logs, 1) is None
    assert not marker.exists()                                  # 只編譯，不執行
    assert json.loads((logs / "calc-syntax-attempt1.json").read_text())["compiled"] is True
    script.write_text("for x in range(3):\n    y = x\n      print(y)\n")
    err = review_calc.syntax_check(work, logs, 2)
    assert "IndentationError" in err and "calc/audit.py" in err and "line 3" in err
    assert (logs / "calc-audit-attempt2.py").read_text() == script.read_text()
    assert json.loads((logs / "calc-syntax-attempt2.json").read_text())["error"] == err
    script.write_bytes(b"x = 1\x00\n")
    assert review_calc.syntax_check(work, logs, 3)              # NUL 字節也算語法錯
    script.unlink()
    assert review_calc.syntax_check(work, logs, 4) is None      # 缺腳本仍交給 run_script 判 invalid


def test_prepare_task_correction_round_and_cutoff_contract():
    plain = review_calc.prepare_task("alpha", "sample.md")
    assert "last_m1_open_time" in plain and "cutoff_contract" in plain
    assert "數據結束強平" in plain and "不得斷言 `最後一根開盤 + 1 分鐘 == cutoff_exclusive`" in plain
    assert "修正機會只有這一次" not in plain
    fixed = review_calc.prepare_task("alpha", "sample.md",
                                     correction=review_calc.correction_note("IndentationError: unexpected indent (line 117)"))
    assert fixed.startswith("# __CALC_PREPARE__") and "line 117" in fixed
    assert "修正機會只有這一次" in fixed and "不得執行腳本" in fixed and "原有時間與輸出上限" in fixed
    assert "cutoff_exclusive` 會比最後一根 M1 的收盤晚至多 1 分鐘" in prompts.system_prompt("review")


def test_result_parser_requires_literal_conclusion_fence():
    generic = '```json\n{"trades": [], "overall": "done"}\n```'
    required = '```結論JSON\n{"trades": [], "overall": "done"}\n```'
    assert prompts.parse_result_block(generic) is None
    assert prompts.parse_result_block(required) == {"trades": [], "overall": "done"}


def test_engine_behaviour_exposes_float_safe_half_up_rounding():
    contract = prompts.engine_behaviour()
    assert "ROUND_HALF_EVEN" in contract and "ROUND_HALF_UP" in contract
    assert "負數 -0.000005" in contract and "正負數都遠離零" in contract


def test_validate_output_requires_exact_trade_coverage_and_checks():
    def row(trade):
        return json.dumps({"trade": trade, "checks": [{"rule": "E1", "calculation": "close > open", "result": "true"}]})
    assert review_calc.validate_output("\n".join(row(t) for t in ("101", "102")), ["101", "102"]) is None
    assert "覆蓋" in review_calc.validate_output(row("101"), ["101", "102"])
    assert "重複" in review_calc.validate_output("\n".join((row("101"), row("101"))), ["101", "102"])
    assert "計算證據" in review_calc.validate_output(json.dumps({"trade": "101", "checks": []}), ["101"])


def test_validate_manifest_binds_raw_npz_hash_and_size(tmp_path):
    sample = tmp_path / "sample.md"
    npz = sample.with_suffix(".npz")
    npz.write_bytes(b"raw numpy bytes")
    manifest = {"schema_version": 1, "format": "numpy.npz", "symbol": "EURUSD", "timeframe": "M1",
                "tuning_start": "2020-01-01", "end_exclusive": "2021-01-01", "warmup_start": "2019-12-01",
                "cutoff_exclusive": "2021-01-01", "rows_by_timeframe": {"M1": 1},
                "columns_by_timeframe": {"M1": ["time"]}, "sha256": hashlib.sha256(npz.read_bytes()).hexdigest(),
                "size_bytes": npz.stat().st_size}
    sample.with_suffix(".json").write_text(json.dumps(manifest))
    assert review_calc.validate_manifest(sample) is None
    manifest["schema_version"] = 2
    sample.with_suffix(".json").write_text(json.dumps(manifest))
    assert "schema" in review_calc.validate_manifest(sample)
    manifest["schema_version"] = 1
    manifest["format"] = "pickle"
    sample.with_suffix(".json").write_text(json.dumps(manifest))
    assert "schema" in review_calc.validate_manifest(sample)
    manifest["format"] = "numpy.npz"
    sample.with_suffix(".json").write_text(json.dumps(manifest))
    npz.write_bytes(b"tampered")
    assert "hash/size" in review_calc.validate_manifest(sample)


@pytest.mark.skipif(not sandbox.available(), reason="需要 macOS sandbox-exec")
def test_platform_calc_runner_enforces_isolation(tmp_path):
    work, logs = tmp_path / "ws", tmp_path / "logs"
    (work / "calc").mkdir(parents=True)
    external = tmp_path / "secret.txt"
    external.write_text("secret")
    (work / "calc" / "audit.py").write_text(f"""
import numpy as np
print('NUMPY', int(np.sum([1, 2])))
for name, fn in [
 ('fx', lambda: __import__('fx')),
 ('external', lambda: open({str(external)!r}).read()),
 ('write', lambda: open('outside.txt', 'w').write('x')),
 ('network', lambda: __import__('socket').create_connection(('1.1.1.1', 443), timeout=1)),
 ('exec', lambda: __import__('subprocess').run(['/bin/echo', 'x'], check=True)),
]:
 try: fn(); print('ALLOWED', name)
 except BaseException as e: print('BLOCKED', name, type(e).__name__)
""")
    result = review_calc.run_script(work, logs, timeout_s=30, max_output_bytes=100_000)
    assert result["state"] == "ok", result
    output = (logs / "calc-stdout.txt").read_text()
    assert "NUMPY 3" in output
    for name in ("fx", "external", "write", "network", "exec"):
        assert f"BLOCKED {name}" in output, output
    evidence = json.loads((logs / "calc-result.json").read_text())
    assert evidence["sha256"] and (logs / "calc-audit.py").is_file()


@pytest.mark.skipif(not sandbox.available(), reason="需要 macOS sandbox-exec")
@pytest.mark.parametrize(("body", "timeout", "cap", "cancel", "expected"), [
    ("import time; time.sleep(5)", .25, 1000, False, "timeout"),
    ("print('x' * 10000)", 5, 100, False, "too_big"),
    ("import time; time.sleep(5)", 5, 1000, True, "cancelled"),
])
def test_platform_calc_runner_stops_bounded_process(tmp_path, body, timeout, cap, cancel, expected):
    work, logs = tmp_path / "ws", tmp_path / "logs"
    (work / "calc").mkdir(parents=True)
    (work / "calc" / "audit.py").write_text(body)
    deadline = time.monotonic() + .25
    result = review_calc.run_script(work, logs, timeout_s=timeout, max_output_bytes=cap,
                                    cancelled=(lambda: time.monotonic() >= deadline) if cancel else (lambda: False))
    assert result["state"] == expected, result
    assert json.loads((logs / "calc-result.json").read_text())["state"] == expected


@pytest.mark.skipif(not sandbox.available(), reason="需要 macOS sandbox-exec")
@pytest.mark.parametrize(("body", "cancel", "expected"), [
    ("import os,time; child=os.fork(); time.sleep(60) if child==0 else (print('CHILD',child,flush=True),os._exit(0))", False, "unexpected_child"),
    ("import os,time; child=os.fork(); time.sleep(60) if child==0 else time.sleep(60)", True, "cancelled"),
])
def test_platform_calc_runner_cleans_forked_process_group(tmp_path, body, cancel, expected):
    work, logs = tmp_path / "ws", tmp_path / "logs"
    (work / "calc").mkdir(parents=True)
    (work / "calc" / "audit.py").write_text(body)
    pid = []
    deadline = time.monotonic() + .35
    result = review_calc.run_script(work, logs, timeout_s=10, max_output_bytes=1000,
                                    cancelled=(lambda: time.monotonic() >= deadline) if cancel else (lambda: False),
                                    on_start=lambda proc: pid.append(proc.pid))
    assert result["state"] == expected, result
    assert pid
    end = time.monotonic() + 1.0
    while time.monotonic() < end:
        try:
            os.killpg(pid[0], 0)
        except ProcessLookupError:
            break
        time.sleep(.02)
    else:
        pytest.fail(f"runner process group {pid[0]} still exists")


@pytest.mark.parametrize("still_present", [False, True])
def test_cleanup_signal_denied_requires_process_group_exit(monkeypatch, still_present):
    from types import SimpleNamespace

    signals = []

    def killpg(group, sig):
        assert group == 401
        if sig:
            signals.append(sig)
            raise PermissionError
        if signals and not still_present:
            raise ProcessLookupError
        raise PermissionError

    clock = iter(range(0, 100, 2))
    monkeypatch.setattr(review_calc, "os", SimpleNamespace(killpg=killpg))
    monkeypatch.setattr(review_calc, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert review_calc._terminate_group(401) is still_present
    expected = [review_calc.signal.SIGTERM]
    if still_present:
        expected.append(review_calc.signal.SIGKILL)
    assert signals == expected
