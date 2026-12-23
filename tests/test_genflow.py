"""策略生成編排：用假的 claude 可執行文件驅動整個狀態機（不聯網、不調模型、不讀真實數據）。"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fx.data import config
from fx.genflow import claude as cl, prompts, questions as qs, sandbox, state as stt
from fx.genflow.flow import Flow, FlowError, GenConfig
from fx.genflow.tools import lint_summary
from fx.stratgen.engine_stamp import read_generation_engine, stamp_generated_source
from fx.stratgen.freeze import deps_sha256

import genflow_util as gu

FIXTURES = Path(__file__).parent / "fixtures"


def _write_sample_evidence_bundle(sample: Path):
    import hashlib
    import numpy as np

    np.savez(sample.with_suffix(".npz"), time=np.array([1], dtype=np.int64))
    raw = sample.with_suffix(".npz").read_bytes()
    sample.with_suffix(".json").write_text(json.dumps({
        "schema_version": 1, "format": "numpy.npz", "symbol": "EURUSD", "timeframe": "M1",
        "tuning_start": "2020-01-01", "end_exclusive": "2021-01-01", "warmup_start": "2019-12-01",
        "cutoff_exclusive": "2021-01-01", "rows_by_timeframe": {"M1": 1},
        "columns_by_timeframe": {"M1": ["time"]}, "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
    }), encoding="utf-8")


class FakeTools:
    """lint 用真的（只解析）；verify / sample / freeze 是替身，結果可配。"""

    def __init__(self):
        self.verify_result = {"passed": True, "n_trades": 12, "zero_trades": False, "text": "全部通過", "checks": []}
        self.calls = []
        self.data_dir = None

    def lint(self, d):
        self.calls.append(("lint", d.name))
        return lint_summary(d)

    def verify(self, d, start, end):
        self.calls.append(("verify", d.name, start, end))
        return dict(self.verify_result, range=[start, end])

    def sample(self, d, n, start, end):
        self.calls.append(("sample", d.name, n, start, end))
        p = d / "抽查" / "抽查-v1-20261111-000000.md"
        p.parent.mkdir(exist_ok=True)
        p.write_text("# 抽查：示例\n\n## 第 1 筆（成交編號 101，做多）\n\n## 第 2 筆（成交編號 102，做多）\n\n## 第 3 筆（成交編號 103，做空）\n", encoding="utf-8")
        return p

    def freeze(self, d):
        self.calls.append(("freeze", d.name))
        (d / "凍結.json").write_text("{}", encoding="utf-8")
        return {"version": 1, "date": "2026-11-11"}


FILES = {"sheet_ok": gu.base_sheet(), "sheet_q": gu.sheet_with(gu.QUESTIONS), "sheet_gap": gu.sheet_with(gu.QUESTIONS + gu.GAP),
         "sheet_bad": gu.bad_sheet(), "sheet_ruled": gu.ruled_sheet(), "code_ok": gu.demo_code(),
         # 重寫規則單時參數改了名：規則單本身合格，但與按舊規則單寫的 code_ok 對不上
         "sheet_renamed": gu.base_sheet().replace("`fast`", "`fast_len`").replace("| fast |", "| fast_len |"),
         "code_renamed": gu.demo_code().replace('"fast"', '"fast_len"'),
         "report_ok": gu.report(["符合", "符合", "符合"]).replace('"trade": "1"', '"trade": "101"').replace('"trade": "2"', '"trade": "102"').replace('"trade": "3"', '"trade": "103"'),
         "report_unknown": gu.report(["符合", "符合", "算不出來"]).replace('"trade": "1"', '"trade": "101"').replace('"trade": "2"', '"trade": "102"').replace('"trade": "3"', '"trade": "103"'),
         "report_bad": gu.report(["符合", "不符合", "符合"]).replace('"trade": "1"', '"trade": "101"').replace('"trade": "2"', '"trade": "102"').replace('"trade": "3"', '"trade": "103"'),
         "evil": "偽造的內容\n"}
SHEET = "strategies/__CODE__/規則單.md"
CODE = "strategies/__CODE__/strategy.py"
OK = {"sheet": [{"write": {SHEET: "sheet_ok"}}], "ruling": [{"write": {SHEET: "sheet_ruled"}}],
      "impl": [{"write": {CODE: "code_ok"}, "result": "寫完了。\n```結論JSON\n{\"status\": \"done\", \"issues\": []}\n```"}],
      "review": [{"write": {"strategies/__CODE__/抽查/REPORT": "report_ok"}}]}


class Env:
    def __init__(self, tmp: Path, **cfg):
        self.tmp = tmp
        self.repo = tmp / "repo"
        self.root = self.repo / "strategies"
        self.root.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "t"], check=True)
        (self.repo / "README").write_text("x")
        subprocess.run(["git", "-C", str(self.repo), "add", "README"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)
        self.log = tmp / "calls.jsonl"
        self.scenario = tmp / "scenario.json"
        self.bin = tmp / "fakebin" / "claude"
        self.bin.parent.mkdir()
        self.bin.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(FIXTURES)!r})\n"
                            f"import fake_claude\nsys.exit(fake_claude.main({str(self.scenario)!r}))\n", encoding="utf-8")
        self.bin.chmod(0o755)
        self.plan(OK)
        self.tools = FakeTools()
        # AI 補完模式的自動推進預設關掉：這裡的用例驗的是各步驟本身停在哪；自動推進見 test_genflow_autopilot.py
        c = dict(claude_bin=str(self.bin), max_parallel=2, timeout_minutes=1, log_dir=str(tmp / "logs"),
                 os_sandbox=sandbox.available(), git_commit=True, model="opus", effort="medium", ai_autopilot=False)
        c.update(cfg)
        self.cfg = GenConfig(**c)
        self.flow = None
        self.start_flow()

    def start_flow(self, workers=True):
        self.flow = Flow(self.root, cfg=self.cfg, tools=self.tools, symbols=config.symbols(), ws_root=self.tmp / "ws",
                         reserved={"ma_cross"}, start_workers=workers)
        return self.flow

    def plan(self, plan):
        plan = json.loads(json.dumps(plan))
        for acts in plan.values():
            for a in acts:
                for k in list((a.get("write") or {})):
                    if "REPORT" in k:            # 報告文件名由後端定，假 claude 從任務說明裡取
                        a["write"][k.replace("REPORT", "__REPORT__")] = a["write"].pop(k)
        self.scenario.write_text(json.dumps({"files": FILES, "plan": plan, "log": str(self.log)}, ensure_ascii=False), encoding="utf-8")

    def calls(self, role=None):
        if not self.log.exists():
            return []
        out = [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()]
        return [c for c in out if role is None or c["role"] == role]

    def imp(self, code, text="# 測試思路\n\n快線上穿慢線做多。\n", **kw):
        r = self.flow.import_items([{"filename": f"{code}.md", "text": text, "code": code, **kw}])
        assert r["results"][0]["ok"], r
        return self.root / code

    def run(self, code, timeout=60):
        r = self.flow.start([code])
        assert r["results"][code]["ok"], r
        assert self.flow.wait_idle(timeout)
        return stt.read(self.root / code)

    def git_log(self):
        return subprocess.run(["git", "-C", str(self.repo), "log", "--format=%s%n%b"], capture_output=True, text=True).stdout


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.flow.shutdown()


@pytest.fixture
def ai_env(tmp_path):
    """打開 AI 補完模式自動推進（出錯重試不等待）。"""
    e = Env(tmp_path, ai_autopilot=True, ai_retry_backoff_s=[0])
    yield e
    e.flow.shutdown()


# ── 正常全流程 ─────────────────────────────────────────
@pytest.mark.parametrize(("tool", "phase"), [("verify", "verify"), ("sample", "sample")])
def test_platform_work_is_visible_while_running(env, monkeypatch, tool, phase):
    entered, release = threading.Event(), threading.Event()
    original = getattr(env.tools, tool)

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(15)
        return original(*args, **kwargs)

    monkeypatch.setattr(env.tools, tool, blocked)
    env.imp("platform_phase")
    assert env.flow.start(["platform_phase"])["results"]["platform_phase"]["ok"]
    try:
        assert entered.wait(15)
        row = env.flow.list()["tasks"][0]
        detail = env.flow.detail("platform_phase")
        assert row["current_phase"] == detail["current_phase"] == phase
        assert row["current_phase_started"] == detail["current_phase_started"]
        assert datetime.fromisoformat(row["current_phase_started"]).tzinfo
    finally:
        release.set()
    assert env.flow.wait_idle(15)
    assert not env.flow.detail("platform_phase").get("current_phase")


def test_multi_call_review_progress_uses_current_log_and_keeps_both_tails(env):
    d = env.imp("progress_review")
    root = env.tmp / "logs" / "progress_review" / "01-review"
    conclusion = root / "review-conclusion"
    conclusion.mkdir(parents=True)
    (root / "progress.txt").write_text("prep-start\nprep-last\n", encoding="utf-8")
    (conclusion / "progress.txt").write_text("conclusion-start\nconclusion-last\n", encoding="utf-8")
    stt.update(d, state="review_failed", steps=[{"n": 1, "step": "review", "log": root.name,
                                                 "started": stt.now_iso(), "outcome": "review_failed"}])
    with env.flow._lock:
        env.flow._running[d.name] = {"step": "review", "log_dir": str(conclusion),
                                     "log_dirs": [str(root), str(conclusion)], "execution_info": {},
                                     "since": stt.now_iso()}
    detail = env.flow.detail(d.name)
    try:
        assert "conclusion-last" in detail["live"]["progress_tail"]
        assert "prep-last" in detail["live"]["progress_tail"]
        assert "prep-last" in detail["steps"][0]["progress_tail"]
        assert "conclusion-last" in detail["steps"][0]["progress_tail"]
    finally:
        with env.flow._lock:
            env.flow._running.pop(d.name, None)


def test_usage_accumulates_multi_call_steps_and_preserves_single_call_shape(env):
    multiple = {"provider": "codex", "agent": "audit", "model": "codex-test"}
    env.flow._usage(multiple, cl.RunResult(rc=0, outcome="ok", usage={"input_tokens": 10, "output_tokens": 20},
                                           cost_usd=None, num_turns=1, duration_s=2.0, denials=[{}, {}]))
    env.flow._usage(multiple, cl.RunResult(rc=0, outcome="ok", usage={"input_tokens": 5, "output_tokens": 7},
                                           cost_usd=0.25, num_turns=2, duration_s=3.0, denials=[{}]))
    assert multiple["usage"] == {"input_tokens": 15, "output_tokens": 27}
    assert multiple["cost_usd"] is None
    assert multiple["num_turns"] == 3 and multiple["ai_seconds"] == 5.0 and multiple["denials"] == 3
    assert len(multiple["calls"]) == 2 and [x["model"] for x in multiple["calls"]] == ["codex-test"] * 2

    single = {"provider": "claude", "model": "sonnet"}
    env.flow._usage(single, cl.RunResult(rc=0, outcome="ok", usage={"input_tokens": 4},
                                         cost_usd=None, num_turns=1, duration_s=1.5))
    assert single["usage"] == {"input_tokens": 4} and single["cost_usd"] is None
    assert single["num_turns"] == 1 and single["ai_seconds"] == 1.5 and single["claude_seconds"] == 1.5
    assert len(single["calls"]) == 1 and single["calls"][0]["outcome"] == "ok"


def test_full_flow_and_claude_arguments(env):
    d = env.imp("alpha")
    st = env.run("alpha")
    assert st["state"] == "freezable", st
    assert [s["step"] for s in st["steps"]] == ["sheet", "impl", "review"]
    assert all(s["outcome"] == "ok" and s["seconds"] is not None for s in st["steps"])
    assert st["steps"][0]["usage"] == {"input_tokens": 10, "output_tokens": 20} and st["steps"][0]["cost_usd"] == 0.01
    assert (d / "規則單.md").is_file() and (d / "strategy.py").is_file()
    assert read_generation_engine(d / "strategy.py") == deps_sha256()["combined"]
    assert st["review"]["verdicts"][2]["verdict"] == "符合" and (d / "抽查" / st["review"]["report"]).is_file()
    assert ("verify", "alpha", "2017-01-01", "2020-01-01") in env.tools.calls

    calls = env.calls()
    assert [c["role"] for c in calls] == ["sheet", "impl", "review"]
    for c in calls:
        a = c["argv"]
        role = {"sheet": "sheet", "impl": "impl", "review": "review"}[c["role"]]
        assert a[0] == "-p" and a[a.index("--model") + 1] == "opus" and a[a.index("--effort") + 1] == "medium"
        assert a[a.index("--append-system-prompt") + 1] == prompts.system_prompt(role)
        assert a[a.index("--permission-mode") + 1] == "dontAsk"
        assert a[a.index("--tools") + 1] == "Read,Edit,Write,Bash"
        assert a[a.index("--setting-sources") + 1] == ""
        assert "--strict-mcp-config" in a and a[a.index("--mcp-config") + 1] == '{"mcpServers":{}}'
        assert "--no-session-persistence" in a and "--disable-slash-commands" in a
        assert a[a.index("--output-format") + 1] == "stream-json"
        dis = a[a.index("--disallowedTools") + 1: a.index("--permission-mode")]
        assert {"WebFetch", "WebSearch", "Task", "Agent"} <= set(dis)
        s = c["settings"]
        assert s["permissions"]["defaultMode"] == "dontAsk" and s["disableAllHooks"] is True
        assert "Read(**/.env)" in s["permissions"]["deny"] and "WebFetch" in s["permissions"]["deny"]
        repo_deny = f"Read(/{config.ROOT.as_posix()}/**)"
        assert repo_deny in s["permissions"]["deny"]
        # 環境變量：白名單，不繼承平台進程的環境
        envk = set(c["env"])
        assert envk <= {"HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "PATH", "TERM", "NO_COLOR", "FX_STRATEGIES_DIR",
                        "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE", "DISABLE_AUTOUPDATER",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_ERROR_REPORTING", "DISABLE_TELEMETRY",
                        "__CF_USER_TEXT_ENCODING"}, envk
        assert c["env"]["PATH"].split(":")[0].endswith("/bin") and str(env.tmp / "ws") in c["env"]["PATH"]
        assert c["env"]["FX_STRATEGIES_DIR"] == str(Path(c["cwd"]) / "strategies")
        assert not c["stdin_isatty"]
        assert Path(c["cwd"]).is_relative_to(env.tmp / "ws")
    sheet_c, impl_c, rev_c = calls
    assert sheet_c["settings"]["permissions"]["allow"] == [
        "Edit(strategies/alpha/規則單.md)", "Edit(strategies/alpha/來源/**)",
        "Bash(python -m fx strategy lint alpha)", "Bash(python -m fx strategy lint alpha --json)"]
    assert impl_c["settings"]["permissions"]["allow"] == [
        "Edit(strategies/alpha/strategy.py)", "Bash(python -m fx strategy lint alpha)",
        "Bash(python -m fx strategy lint alpha --json)",
        "Bash(python -m fx strategy verify alpha --start 2017-01-01 --end 2020-01-01)",
        "Bash(python -m fx strategy verify alpha)"]
    rep = st["review"]["report"]
    assert rev_c["settings"]["permissions"]["allow"] == ["Edit(calc/**)", f"Edit(strategies/alpha/抽查/{rep})", "Bash(python calc/*)"]
    # 每個角色的工作目錄裡只有它可以看的文件
    assert "strategies/alpha/來源/01-原始說明.md" in sheet_c["files"] and "config/symbols.yaml" in sheet_c["files"]
    assert not any("來源" in f for f in impl_c["files"])
    assert "strategies/alpha/規則單.md" in impl_c["files"] and "src/fx/indicators.py" in impl_c["files"]
    assert "strategies/ma_cross_demo/strategy.py" in impl_c["files"]
    assert not any("篩選記錄" in f or "校驗記錄" in f for f in impl_c["files"])
    assert sorted(rev_c["files"]) == sorted(["引擎統一行為.md", "strategies/alpha/抽查/抽查-v1-20261111-000000.md",
                                             "strategies/alpha/規則單.md"])
    # 工作目錄用完即刪；日誌在不入庫的目錄
    assert not any((env.tmp / "ws").iterdir())
    logs = sorted((env.tmp / "logs" / "alpha").iterdir())
    assert len(logs) == 3 and (logs[0] / "raw.jsonl").is_file() and "寫 strategies/alpha/規則單.md" in (logs[0] / "progress.txt").read_text()
    # 每步提交、只提交這個策略的目錄
    log = env.git_log()
    for w in ("導入思路說明", "寫規則單：運行中", "寫實現：運行中", "抽查：可凍結"):
        assert f"策略生成 alpha：{w}" in log, log
    assert log.count("Co-Authored-By: Claude <noreply@anthropic.com>") == 4
    # 凍結（由用戶點）
    env.flow.request_freeze("alpha")
    assert env.flow.wait_idle(30)
    st = stt.read(d)
    assert st["state"] == "frozen" and ("freeze", "alpha") in env.tools.calls
    assert env.flow.list()["tasks"][0]["actions"]["screen_hint"] == "python -m fx screen alpha"


def test_claude_review_receives_valid_optional_evidence_bundle(env):
    d = env.imp("claude_with_bundle")
    sample = d / "抽查" / "抽查-v1-20261111-000000.md"
    sample.parent.mkdir(parents=True, exist_ok=True)
    _write_sample_evidence_bundle(sample)
    state = env.run(d.name)
    assert state["state"] == "freezable"
    calls = env.calls("review")
    assert len(calls) == 1
    assert f"strategies/{d.name}/抽查/{sample.with_suffix('.json').name}" in calls[0]["files"]
    assert f"strategies/{d.name}/抽查/{sample.with_suffix('.npz').name}" in calls[0]["files"]


def test_claude_review_legacy_sample_without_sidecars_still_runs(env):
    d = env.imp("claude_legacy_sample")
    state = env.run(d.name)
    assert state["state"] == "freezable"
    calls = env.calls("review")
    assert len(calls) == 1
    assert not any(f.endswith((".npz", ".json")) for f in calls[0]["files"])


def test_auto_freeze_option(env):
    env.flow.import_items([{"filename": "b.md", "text": "思路", "code": "beta", "auto_freeze": True}])
    st = env.run("beta")
    assert st["state"] == "frozen" and [s["step"] for s in st["steps"]] == ["sheet", "impl", "review", "freeze"]


@pytest.mark.parametrize("auto_freeze", [False, True])
def test_unresolved_review_verdict_cannot_freeze(env, auto_freeze):
    env.plan({**OK, "review": [{"write": {"strategies/__CODE__/抽查/REPORT": "report_unknown"}}]})
    env.imp("unknown_review", auto_freeze=auto_freeze)
    st = env.run("unknown_review")
    assert st["state"] == "review_failed"
    assert "算不出來" in st["state_note"]
    assert not any(c[0] == "freeze" for c in env.tools.calls)
    assert env.flow.list()["tasks"][0]["actions"]["freeze"] is False
    stt.update(env.root / "unknown_review", state="freezable")
    with pytest.raises(FlowError, match="算不出來"):
        env.flow.request_freeze("unknown_review")


def test_legacy_freezable_unknown_is_presented_as_unresolved(env):
    d = env.imp("legacy_unknown")
    st = env.run("legacy_unknown")
    stt.update(d, state="freezable", state_note="舊版抽查完成",
               review={"verdicts": [{"trade": "103", "verdict": "算不出來"}]})
    row = env.flow.list()["tasks"][0]
    assert row["state"] == "review_failed" and row["stored_state"] == "freezable"
    assert row["state_label"] == "抽查待核實"
    assert "不能凍結" in row["state_note"]
    assert row["actions"]["freeze"] is False
    assert "review" in row["actions"]["rerun"]


def test_gen_summary_does_not_count_legacy_unknown_as_freezable(env):
    from fx.web.console import Console

    d = env.imp("summary_unknown_review")
    env.run("summary_unknown_review")
    stt.update(d, state="freezable", review={"verdicts": [{"trade": "1", "verdict": "算不出來"}]})
    row = env.flow.list()["tasks"][0]
    class Gen:
        def list(self):
            return {"tasks": [row], "queue": {"paused": False, "reason": "", "max_parallel": 1}}
    console = object.__new__(Console)
    console.gen = Gen()
    summary = console.gen_summary()
    assert summary["freezable"] == 0
    assert summary["failed"] == 1
    assert summary["tasks"][0]["state"] == "review_failed"


@pytest.mark.parametrize("bad_verify", [["malformed"], "malformed"])
def test_review_freeze_gate_rejects_malformed_verify_shape(bad_verify):
    st = {"state": "freezable", "verify": bad_verify,
          "review": {"verdicts": [{"trade": "1", "verdict": "符合"}]}}
    assert "校驗記錄格式無效" in stt.review_freeze_issue(st)


def test_review_freeze_gate_keeps_legacy_all_conform_without_verify():
    st = {"state": "freezable", "review": {"verdicts": [{"trade": "1", "verdict": "符合"}]}}
    assert stt.review_freeze_issue(st) is None


def test_system_prompt_sections_come_from_doc(tmp_path):
    doc = (prompts.PROMPT_DOC).read_text(encoding="utf-8")
    for role, head in prompts.ROLE_HEADINGS.items():
        sp = prompts.system_prompt(role)
        assert sp.startswith(head) and sp.strip() in doc
    assert "## 二、寫實現" not in prompts.system_prompt("sheet")
    # 文檔改了，流程跟著變
    alt = tmp_path / "p.md"
    alt.write_text(doc.replace("你要按一份規則單寫出", "改過的說明：你要按一份規則單寫出"), encoding="utf-8")
    assert "改過的說明" in prompts.system_prompt("impl", alt)
    assert "引擎統一行為" in prompts.engine_behaviour() and "## 寫法規定" not in prompts.engine_behaviour()


def test_codex_sheet_and_impl_prompts_defer_python_checks_to_platform():
    from fx.genflow import codex as cx

    sheet = cx._platform_validation_prompts(
        "sheet", prompts.system_prompt("sheet"), prompts.task_sheet("alpha", "EURUSD", None, [])
    )
    assert all("python -m fx strategy lint" not in part for part in sheet)
    assert all("平台收回文件後會執行 lint" in part for part in sheet)

    impl = cx._platform_validation_prompts(
        "impl", prompts.system_prompt("impl"), prompts.task_impl("alpha", "2017-01-01", "2020-01-01")
    )
    assert all("python -m fx strategy" not in part for part in impl)
    assert all("平台收回文件後會執行 lint 和 verify" in part for part in impl)


@pytest.mark.parametrize(("role", "task"), [
    ("sheet", prompts.task_sheet("alpha", "EURUSD", None, ["原始材料.md"])),
    ("sheet", prompts.task_ruling("alpha", "裁定.md")),
    ("sheet", prompts.task_ruling("alpha", "裁定.md", ai_fill=True)),
    ("impl", prompts.task_impl("alpha", "2017-01-01", "2020-01-01")),
    ("review", prompts.task_review("alpha", "sample.md", "report.md")),
])
def test_codex_role_can_read_staged_files(role, task):
    from fx.genflow import codex

    assert "看文件用讀文件工具" in task  # Claude has a dedicated Read tool.
    argv = codex.build_argv("codex", instructions=prompts.system_prompt(role), task=task,
                            writable=[], model=None, effort="medium", role=role)
    delivered = argv[-1]
    assert "cat '相對檔案路徑'" in delivered and "apply_patch" in delivered
    assert "看文件用讀文件工具" not in delivered
    assert "python -m fx strategy lint" not in delivered
    assert 'permissions.fx-role.network.enabled=false' in argv and 'mcp_servers={}' in argv


def test_codex_source_read_evidence_uses_the_staged_material(tmp_path):
    from fx.genflow.codex import Events

    source = tmp_path / "來源" / "第一 份.md"
    source.parent.mkdir()
    source.write_text("原始素材")
    events = Events(tmp_path, [source])

    def completed(command, exit_code):
        events({"type": "item.completed", "item": {"type": "command_execution",
               "command": command, "exit_code": exit_code}})

    completed("ls '來源'", 0)
    completed("cat 'docs/策略生成/規則單模板.md'", 0)
    completed("cat '來源/第一 份.md'", 1)
    assert not events.material_read
    completed('''/bin/zsh -lc "sed -n '1,160p' './來源/第一 份.md'"''', 0)
    assert events.material_read


def test_codex_review_prompt_does_not_claim_python_execution():
    from fx.genflow import codex as cx

    instructions, task = cx._platform_validation_prompts(
        "review", prompts.system_prompt("review"), prompts.task_review("alpha", "sample.md", "report.md")
    )
    assert "目前沒有可用的 Python 計算入口" in task
    assert "不得聲稱腳本已執行" in task
    assert "策略自身快照當成獨立核算證據" in task
    assert "運行 `python calc/腳本名.py`" not in task
    assert "timeframe_bounds" in task
    assert "不保證等於附件實際首根 M1" in task
    assert "America/New_York" in task
    assert "策略自身日界" in task
    assert "open_time >= tuning_start" in task
    assert "跨越 tuning_start 的高週期 bar 僅供歷史" in task
    assert "首差前後必要的可複核證據" in task

    argv = cx.build_argv("codex", instructions=instructions, task=task, writable=[], model=None,
                         effort="medium", role="review")
    developer = next(json.loads(arg.split("=", 1)[1]) for arg in argv if arg.startswith("developer_instructions="))
    assert "目前此 Codex 抽查角色沒有可用的 Python 計算入口" in developer
    assert "可在 calc/ 準備核算腳本供平台檢查，但不得聲稱已執行" in developer
    assert "抽查時可在 calc/ 編寫和執行" not in developer


def test_sheet_task_calls_out_explicit_entry_combinations():
    task = prompts.task_sheet("demo", "EURUSD", None, [])
    assert "E 規則列表之外另寫獨立的做多／做空組合說明" in task
    assert "所有引用必須是存在且未刪除的規則編號" in task


# ── 等裁定、引擎缺口 ─────────────────────────────────────
def test_awaiting_ruling_then_continue(env):
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_q"}}]})
    d = env.imp("gamma")
    st = env.run("gamma")
    assert st["state"] == "awaiting_ruling"
    row = env.flow.list()["tasks"][0]
    assert row["state_label"] == "等裁定（2 題，其中必答 1）"
    det = env.flow.detail("gamma")
    assert [q["id"] for q in det["questions"]] == ["Q1", "Q2"] and det["questions"][0]["options"][1]["key"] == "b"
    with pytest.raises(FlowError, match="必答題還沒有回答：Q1"):
        env.flow.submit_ruling("gamma", {"answers": {"Q2": {"choice": "keep", "text": ""}}})
    words = "改成 20 根吧，<script>alert(1)</script> 原話照存"
    env.flow.submit_ruling("gamma", {"answers": {"Q1": {"choice": "b", "text": words}, "Q2": {"choice": "keep", "text": ""}}})
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "freezable", st
    rulings = sorted((d / "來源").glob("裁定-*.md"))
    assert len(rulings) == 1
    rt = rulings[0].read_text(encoding="utf-8")
    assert "  > " + words in rt and "(b) 改成 20 根，交易次數變少" in rt and "照現狀" in rt
    rc = env.calls("ruling")[0]
    assert rulings[0].name in rc["argv"][1] and f"strategies/gamma/來源/{rulings[0].name}" in rc["files"]
    assert [s["step"] for s in st["steps"]] == ["sheet", "ruling", "impl", "review"]


def test_engine_gap_stops_without_calling_ai(env):
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_gap"}}]})
    d = env.imp("delta")
    assert env.run("delta")["state"] == "awaiting_ruling"
    q = env.flow.detail("delta")["questions"]
    assert q[2]["engine_gap"] and q[2]["required"]
    r = env.flow.submit_ruling("delta", {"answers": {"Q1": {"choice": "a", "text": ""}, "Q3": {"choice": "gap_keep", "text": "先留著"}}})
    assert r["engine_gap"] == ["Q3"]
    st = stt.read(d)
    assert st["state"] == "engine_gap" and env.calls("ruling") == []
    assert env.flow.list()["tasks"][0]["state_label"] == "引擎做不到"
    # 改主意：選可行的選項 ⟹ 繼續
    env.flow.submit_ruling("delta", {"answers": {"Q1": {"choice": "a", "text": ""}, "Q3": {"choice": "a", "text": "去掉"}}})
    assert env.flow.wait_idle(60)
    assert stt.read(d)["state"] == "freezable"


# ── 失敗與受阻 ───────────────────────────────────────────
def test_sheet_lint_fails_then_rerun_gets_errors(env):
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_bad"}}, {"write": {SHEET: "sheet_ok"}}]})
    d = env.imp("eps")
    st = env.run("eps")
    assert st["state"] == "sheet_failed" and st["lint"]["errors"] and "個錯誤" in st["state_note"]
    assert env.flow.list()["tasks"][0]["actions"]["start"] == "sheet"
    st = env.run("eps")
    assert st["state"] == "freezable"
    second = env.calls("sheet")[1]["argv"][1]
    assert "校驗工具報了下面這些錯誤" in second and "缺段落「## 入場」" in second


def test_sheet_fix_rerun_reading_existing_sheet_is_not_tool_blocked(env):
    """審查 #11：只修格式錯誤的自動重試讀現有規則單即可，不必在本步重讀原文；也不被判成工具受阻。"""
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_bad"}},
                              {"read_path": "規則單.md", "write": {SHEET: "sheet_ok"}}]})
    d = env.imp("fix_reads_sheet", auto_retry=True)
    st = env.run(d.name)
    assert st["state"] == "freezable", st["state_note"]
    assert [s["step"] for s in st["steps"]][:2] == ["sheet", "sheet"]
    assert all(s.get("failure_kind") != "tool_blocked" for s in st["steps"])
    assert st["auto_retries"] == 1


def test_first_sheet_still_requires_reading_the_source(env):
    env.plan({**OK, "sheet": [{"read_path": "規則單.md", "write": {SHEET: "sheet_ok"}}]})
    d = env.imp("first_reads_sheet")
    st = env.run(d.name)
    assert st["state"] == "error" and st["steps"][-1]["failure_kind"] == "tool_blocked"
    assert not (d / "規則單.md").exists()


def test_sheet_fix_rerun_reading_nothing_is_blocked_without_spending_auto_retry(env):
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_bad"}}, {"read": False, "write": {SHEET: "sheet_ok"}}]})
    d = env.imp("fix_reads_nothing", auto_retry=True)
    st = env.run(d.name)
    assert st["state"] == "error" and st["steps"][-1]["failure_kind"] == "tool_blocked"
    assert st["steps"][-1]["fix_only"] is True and len(env.calls("sheet")) == 2
    assert st["auto_retries"] == 0


def _superseded(d):
    root = d / ".versions" / "superseded"
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


def _write_verify_record(d):
    from fx.stratgen.freeze import current_hashes
    sh, cs = current_hashes(d)
    (d / "校驗記錄.json").write_text(json.dumps({"passed": True, "sheet_sha256": sh, "code_sha256": cs, "checks": []}),
                                   encoding="utf-8")


def test_sheet_rerun_supersedes_stale_impl_and_continues_to_impl(env):
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_ok"}}, {"write": {SHEET: "sheet_renamed"}}],
              "impl": [OK["impl"][0], {**OK["impl"][0], "write": {CODE: "code_renamed"}}]})
    d = env.imp("resheet")
    st = env.run("resheet")
    assert st["state"] == "freezable"
    assert "superseded" not in st["steps"][0] and not (d / ".versions").exists()      # 第一次寫規則單照舊
    old_code = (d / "strategy.py").read_bytes()
    _write_verify_record(d)
    old_samples = sorted(p.name for p in (d / "抽查").iterdir())
    assert old_samples
    assert "sheet" in env.flow.rerun_steps(st)
    env.flow.rerun("resheet", "sheet")
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "freezable", st["state_note"]
    assert [s["step"] for s in st["steps"]] == ["sheet", "impl", "review", "sheet", "impl", "review"]
    sheet_rec = st["steps"][3]
    assert "已封存" in sheet_rec["message"] and "規則單通過" in sheet_rec["message"]
    (arch,) = _superseded(d)
    assert arch.name == sheet_rec["log"] and sheet_rec["superseded"]["dir"] == f".versions/superseded/{arch.name}"
    assert sheet_rec["superseded"]["files"] == ["strategy.py", "校驗記錄.json", "抽查"]
    assert (arch / "strategy.py").read_bytes() == old_code
    assert (arch / "校驗記錄.json").is_file() and sorted(p.name for p in (arch / "抽查").iterdir()) == old_samples
    note = json.loads((arch / "封存說明.json").read_text(encoding="utf-8"))
    assert note["step"] == "sheet" and note["files"] == sheet_rec["superseded"]["files"] and note["review_before"]["verdicts"]
    # 新實現從零寫：寫實現的工作目錄裡沒有舊 strategy.py；之後的 lint 照常對照代碼與新規則單
    impl2 = env.calls("impl")[1]
    assert "strategies/resheet/strategy.py" not in impl2["files"]
    assert (d / "strategy.py").read_bytes() == stamp_generated_source(FILES["code_renamed"].encode(), deps_sha256()["combined"])
    assert st["lint"]["ok"] and st["lint"]["has_code"]
    assert not (d / "校驗記錄.json").exists()            # 新校驗記錄要由真的 verify 寫，舊的不留在原地


def test_impl_lint_still_checks_code_against_new_sheet(env):
    """封存只發生在寫規則單這一步；寫實現交回對不上新規則單的代碼，照樣按代碼錯誤失敗。"""
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_ok"}}, {"write": {SHEET: "sheet_renamed"}}]})
    d = env.imp("resheet_bad_impl")
    assert env.run(d.name)["state"] == "freezable"
    env.flow.rerun(d.name, "sheet")
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "impl_failed" and [s["step"] for s in st["steps"]][-2:] == ["sheet", "impl"]
    assert any("DEFAULTS 有 fast，參數表沒有" in e for e in st["lint"]["errors"])
    assert st["verify"] is None and st["review"] is None
    assert env.flow.actions(st)["freeze"] is False


def test_stuck_sheet_failed_by_stale_impl_recovers_with_sheet_rerun(env):
    """重現 yt_o9czls8lv4u_db52_i01：新規則單被拿去對舊 strategy.py，卡在 sheet_failed；再跑一次寫規則單就能出來。"""
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_ok"}}, {"write": {SHEET: "sheet_renamed"}}],
              "impl": [OK["impl"][0], {**OK["impl"][0], "write": {CODE: "code_renamed"}}]})
    d = env.imp("stuck", ruling_mode="ai")
    assert env.run("stuck")["state"] == "freezable"
    # 造出卡住時的樣子：規則單已換成改了參數名的新版，舊 strategy.py 還在，校驗逾時
    (d / "規則單.md").write_text(FILES["sheet_renamed"].replace("__CODE__", "stuck"), encoding="utf-8")
    lint = env.tools.lint(d)
    assert not lint["ok"] and all(e.startswith("strategy.py") for e in lint["errors"])
    stt.update(d, state="sheet_failed", last_step="sheet", lint=lint, review=None,
               verify={"passed": False, "outcome": "timeout", "checks": []},
               rerun_note="上次交付的 strategy.py 校驗沒有通過：\n- timeout", state_note=f"規則單有 {len(lint['errors'])} 個錯誤")
    st = stt.read(d)
    assert env.flow.rerun_steps(st) == ["sheet"] and env.flow.next_step(st) == "sheet"
    env.flow.rerun("stuck", "sheet")
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "freezable", st["state_note"]
    assert [s["step"] for s in st["steps"]][-3:] == ["sheet", "impl", "review"]
    # 代碼的錯誤不交給寫規則單的人（否則會把參數名改回去遷就舊代碼）
    task = env.calls("sheet")[1]["argv"][1]
    assert "DEFAULTS" not in task and "校驗工具報了下面這些錯誤" not in task
    # 舊的逾時提示不再交給新實現
    assert "timeout" not in env.calls("impl")[1]["argv"][1]
    (arch,) = _superseded(d)
    assert (arch / "strategy.py").read_bytes() == stamp_generated_source(FILES["code_ok"].encode(), deps_sha256()["combined"])


@pytest.mark.parametrize(("sheet", "state"), [("sheet_bad", "sheet_failed"), ("sheet_q", "awaiting_ruling")])
def test_resheet_without_new_impl_cannot_reach_freeze(env, sheet, state):
    from fx.stratgen.freeze import freeze_eligibility
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_ok"}}, {"write": {SHEET: sheet}}]})
    d = env.imp("resheet_" + state)
    assert env.run(d.name)["state"] == "freezable"
    _write_verify_record(d)
    env.flow.rerun(d.name, "sheet")
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == state
    assert not any(e.startswith("strategy.py") for e in st["lint"]["errors"])       # 只按規則單判
    if sheet == "sheet_bad":
        assert st["lint"]["errors"]                                                  # 真壞的規則單照樣不過
    assert not (d / "strategy.py").exists() and not (d / "校驗記錄.json").exists() and len(_superseded(d)) == 1
    assert st["verify"] is None and st["review"] is None and not st.get("rerun_note")
    assert env.flow.actions(st)["freeze"] is False and "impl" not in env.flow.rerun_steps(st)
    assert stt.review_freeze_issue(st) is not None
    assert freeze_eligibility(d)["eligible"] is False
    with pytest.raises(FlowError):
        env.flow.request_freeze(d.name)
    assert [c for c in env.tools.calls if c[0] == "freeze"] == []


def test_frozen_strategy_cannot_rerun_sheet(env):
    env.flow.import_items([{"filename": "f.md", "text": "思路", "code": "frozen_one", "auto_freeze": True}])
    d = env.root / "frozen_one"
    st = env.run("frozen_one")
    assert st["state"] == "frozen" and env.flow.rerun_steps(st) == []
    before = {n: (d / n).read_bytes() for n in ("規則單.md", "strategy.py", "凍結.json")}
    with pytest.raises(FlowError, match="現在不能重跑這一步"):
        env.flow.rerun("frozen_one", "sheet")
    assert {n: (d / n).read_bytes() for n in before} == before and not (d / ".versions").exists()
    assert len(env.calls("sheet")) == 1


def test_ruling_after_blocked_impl_also_supersedes_old_impl(env):
    blocked = {"result": "停下。\n```結論JSON\n{\"status\": \"blocked\", \"issues\": [\"E1 用哪個價？\"]}\n```"}
    env.plan({**OK, "impl": [OK["impl"][0], blocked, OK["impl"][0]]})
    d = env.imp("rule_old")
    assert env.run("rule_old")["state"] == "freezable"
    env.flow.rerun("rule_old", "impl")
    assert env.flow.wait_idle(60)
    assert stt.read(d)["state"] == "impl_blocked" and (d / "strategy.py").exists()
    env.flow.submit_ruling("rule_old", {"supplement": "用收盤價。"})
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "freezable" and [s["step"] for s in st["steps"]][-3:] == ["ruling", "impl", "review"]
    assert st["steps"][-3]["superseded"]["files"][0] == "strategy.py" and len(_superseded(d)) == 1


def test_impl_blocked_then_supplement(env):
    blocked = {"result": "停下。\n```結論JSON\n{\"status\": \"blocked\", \"issues\": [\"E1 的「上穿」是收盤價還是最高價？\"]}\n```"}
    env.plan({**OK, "impl": [blocked, OK["impl"][0]]})
    d = env.imp("zeta")
    st = env.run("zeta")
    assert st["state"] == "impl_blocked" and st["blocked_issues"] == ["E1 的「上穿」是收盤價還是最高價？"]
    assert not (d / "strategy.py").exists()
    assert env.flow.list()["tasks"][0]["actions"]["supplement"]
    env.flow.submit_ruling("zeta", {"supplement": "用收盤價。"})
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "freezable" and [s["step"] for s in st["steps"]] == ["sheet", "impl", "ruling", "impl", "review"]
    rt = sorted((d / "來源").glob("裁定-*.md"))[0].read_text(encoding="utf-8")
    assert "E1 的「上穿」" in rt and "> 用收盤價。" in rt


def test_impl_lint_or_verify_fail_and_zero_trades(env):
    env.tools.verify_result = {"passed": False, "n_trades": 3, "zero_trades": False, "text": "",
                               "checks": [{"name": "截斷測試", "passed": False, "detail": "第 2 個截斷點不同"}]}
    d = env.imp("eta")
    st = env.run("eta")
    assert st["state"] == "impl_failed" and "截斷測試" in st["rerun_note"]
    env.tools.verify_result = {"passed": True, "n_trades": 0, "zero_trades": True, "text": "", "checks": []}
    st = env.run("eta")
    assert st["state"] == "freezable" and "截斷測試：第 2 個截斷點不同" in env.calls("impl")[1]["argv"][1]
    row = env.flow.list()["tasks"][0]
    assert row["zero_trades"] and row["actions"]["freeze"]
    assert env.calls("review") == [] and st["review"]["skipped"]
    assert st["review"]["overall"] == "校驗區間零成交，已跳過成交抽查"


def test_zero_trades_auto_freeze_continues_through_skipped_review(env):
    env.tools.verify_result = {"passed": True, "n_trades": 0, "zero_trades": True, "text": "", "checks": []}
    env.flow.import_items([{"filename": "zero.md", "text": "思路", "code": "zero_auto", "auto_freeze": True}])
    st = env.run("zero_auto")
    assert st["state"] == "frozen"
    assert [s["step"] for s in st["steps"]] == ["sheet", "impl", "review", "freeze"]
    assert env.calls("review") == [] and st["review"]["skipped"]
    assert st["review"]["overall"] == "校驗區間零成交，已跳過成交抽查"


@pytest.mark.parametrize("auto_freeze", [False, True])
@pytest.mark.parametrize("sizing", [None, {"mode": "risk", "risk_pct": 1.0}])
def test_legacy_zero_trades_recovery(env, auto_freeze, sizing):
    d = env.imp("legacy", auto_freeze=auto_freeze)
    verify = {"passed": True, "n_trades": 0, "zero_trades": True}
    if sizing:
        verify["verification_sizing"] = sizing
    (d / "規則單.md").write_text(gu.base_sheet().replace("__CODE__", d.name))
    (d / "校驗記錄.json").write_text(json.dumps(verify))
    stt.update(d, state="zero_trades", verify=verify,
               review=None, last_step="review", state_note="零成交，需查原因")
    assert stt.label(stt.read(d)) == "校驗區間無成交"
    env.flow.shutdown()
    env.start_flow(workers=auto_freeze)
    if auto_freeze:
        assert env.flow.wait_idle(30)
        recovered = stt.read(d)
        assert recovered["state"] == "frozen" and recovered["review"]["skipped"]
        assert recovered["review"]["overall"] == "校驗區間零成交，已跳過成交抽查"
    else:
        recovered = stt.read(d)
        assert recovered["state"] == "freezable" and recovered["review"]["skipped"]
        assert "待優化" not in recovered["state_note"]
        assert env.flow.list()["tasks"][0]["actions"]["freeze"]
    assert recovered["review"].get("verification_sizing") == sizing
    assert env.calls("sheet") == [] and env.calls("impl") == []


def test_invalid_legacy_zero_trades_is_not_freezable(env):
    d = env.imp("legacy_bad")
    stt.update(d, state="zero_trades", verify={"passed": False, "n_trades": 0}, auto_freeze=True)
    env.flow.shutdown()
    env.start_flow(workers=False)
    recovered = stt.read(d)
    assert recovered["state"] == "impl_failed"
    assert env.flow.next_step(recovered) == "impl"
    assert env.flow.actions(recovered)["freeze"] is False
    assert env.flow.list()["tasks"][0]["zero_trades"] is False


def test_review_mismatch(env):
    env.plan({**OK, "review": [{"write": {"strategies/__CODE__/抽查/REPORT": "report_bad"}}]})
    d = env.imp("theta")
    st = env.run("theta")
    assert st["state"] == "review_mismatch" and st["state_note"] == "1 筆不符合規則單"
    acts = env.flow.list()["tasks"][0]["actions"]
    assert acts["start"] is None and "impl" in acts["rerun"]
    det = env.flow.detail("theta")
    assert "不符合" in det["report"]


def test_review_without_conclusion(env):
    env.plan({**OK, "review": [{"result": "我看完了，但忘了寫結論。"}]})
    env.imp("iota")
    assert env.run("iota")["state"] == "review_failed"


# ── 抽查「算不出來」的原因：規則含糊 → 補規則重新生成；證據不足 → 照舊停在 review_failed ──
def _review_result(rows):
    return {"result": "```結論JSON\n" + json.dumps({"trades": rows, "overall": "done"}, ensure_ascii=False) + "\n```"}


_OK_ROW = {"trade": "101", "verdict": "符合", "reason": "逐條核對"}
_CLAUSE = "E1：快線上穿慢線時做多"
_SUGGEST = "E1 改為：判定週期收盤時快線由下往上穿過慢線則做多"
_UNCLEAR = _review_result([_OK_ROW] + [
    {"trade": t, "verdict": "算不出來", "reason": "上穿用哪個價沒寫", "cause": "規則含糊",
     "clause": _CLAUSE, "suggestion": _SUGGEST} for t in ("102", "103")])
_ALL_OK = _review_result([dict(_OK_ROW, trade=t) for t in ("101", "102", "103")])


def test_ai_mode_unclear_rule_fills_sheet_and_regenerates(ai_env):
    ai_env.plan({**OK, "review": [_UNCLEAR, _ALL_OK]})
    d = ai_env.imp("unclear_ai", ruling_mode="ai")
    st = ai_env.run(d.name)
    assert st["state"] == "freezable", st["state_note"]
    assert [x["step"] for x in st["steps"]] == ["sheet", "impl", "review", "ruling", "impl", "review"]
    assert st["rule_fill_rounds"] == 1 and "因規則含糊" in st["steps"][2]["message"]
    ruling = (d / "來源" / st["pending_ruling"]).read_text(encoding="utf-8")
    assert "<!-- 批量授權 AI 補完 -->" in ruling
    assert f"規則 {_CLAUSE}；抽查建議補完：{_SUGGEST}（成交 #102、#103）" in ruling   # 同一條款合併成一項
    task = ai_env.calls("ruling")[0]["argv"][ai_env.calls("ruling")[0]["argv"].index("-p") + 1]
    assert "批量授權" in task and _CLAUSE in task
    assert st["steps"][3]["superseded"]["files"][0] == "strategy.py"           # 舊實現封存後重寫


def test_ai_mode_unclear_rule_is_eliminated_after_fill_budget(ai_env):
    ai_env.plan({**OK, "review": [_UNCLEAR]})
    d = ai_env.imp("unclear_cap", ruling_mode="ai")
    st = ai_env.run(d.name)
    assert [x["step"] for x in st["steps"]] == ["sheet", "impl", "review"] + ["ruling", "impl", "review"] * 3
    assert st["state"] == "eliminated" and st["rule_fill_rounds"] == 3
    assert "AI 補規則已用 3 輪" in st["state_note"] and _CLAUSE in st["state_note"]
    assert st["eliminated"]["stage"] == "review_unclear"
    assert len(ai_env.calls("ruling")) == 3
    assert ai_env.flow.actions(st)["freeze"] is False and stt.label(st) == "已淘汰"


def test_manual_mode_unclear_rule_waits_for_supplement(env):
    env.plan({**OK, "review": [_UNCLEAR, _ALL_OK]})
    d = env.imp("unclear_manual")
    st = env.run(d.name)
    assert st["state"] == "review_unclear" and stt.label(st) == "抽查發現規則含糊"
    assert _CLAUSE in st["state_note"] and st["blocked_issues"] and _SUGGEST in st["blocked_issues"][0]
    assert env.calls("ruling") == [] and "rule_fill_rounds" not in st
    acts = env.flow.actions(st)
    assert acts["supplement"] and acts["start"] is None and not acts["freeze"]
    assert stt.review_freeze_issue(st)
    env.flow.submit_ruling(d.name, {"supplement": "上穿按收盤價判定。"})
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "freezable" and [x["step"] for x in st["steps"]][-3:] == ["ruling", "impl", "review"]
    ruling = sorted((d / "來源").glob("裁定-*.md"))[-1].read_text(encoding="utf-8")
    assert "抽查發現的含糊條款" in ruling and _CLAUSE in ruling and "> 上穿按收盤價判定。" in ruling


@pytest.mark.parametrize("row", [
    {"trade": "103", "verdict": "算不出來", "reason": "缺方向", "cause": "證據不足", "missing": "下一筆成交的方向"},
    {"trade": "103", "verdict": "算不出來", "reason": "舊格式沒有原因"},
    {"trade": "103", "verdict": "算不出來", "reason": "沒給建議", "cause": "規則含糊", "clause": _CLAUSE},
])
def test_evidence_gap_or_legacy_unknown_keeps_review_failed(env, row):
    # 證據不足走「出錯重試」：預設退避 120 秒，這裡只看抽查這一步的落點
    env.plan({**OK, "review": [_review_result([_OK_ROW, dict(_OK_ROW, trade="102"), row])]})
    d = env.imp("unknown_evidence", ruling_mode="ai")
    st = env.run(d.name)
    assert st["state"] == "review_failed" and st["state_note"] == "1 筆成交算不出來，需完成核實後才能凍結"
    assert env.calls("ruling") == [] and [x["step"] for x in st["steps"]] == ["sheet", "impl", "review"]
    unknown = st["review"]["verdicts"][2]
    assert unknown["cause"] == "證據不足" and "clause" not in unknown
    assert unknown.get("missing") == row.get("missing")


def test_mismatch_takes_priority_over_unclear_rule(ai_env):
    rows = json.loads(_UNCLEAR["result"].split("\n", 1)[1].rsplit("\n```", 1)[0])["trades"]
    rows[0] = {"trade": "101", "verdict": "不符合", "reason": "止損價不對"}
    ai_env.plan({**OK, "review": [_review_result(rows)]})
    d = ai_env.imp("unclear_and_bad", ruling_mode="ai")
    st = ai_env.run(d.name)
    # 第一次抽查落在 review_mismatch（不符合優先），自動推進先重寫實現，不是先補規則
    assert st["steps"][2]["message"] == "1 筆不符合規則單" and st["steps"][3]["step"] == "impl"
    # 一直不符：重寫實現 2 輪 → 補規則 3 輪（不符理由當條款）→ 淘汰
    assert [x["step"] for x in st["steps"]] == (["sheet", "impl", "review"] + ["impl", "review"] * 2
                                                + ["ruling", "impl", "review"] * 3)
    assert st["state"] == "eliminated" and st["mismatch_rounds"] == 2 and st["rule_fill_rounds"] == 3
    ruling = sorted((d / "來源").glob("裁定-*.md"))[0].read_text(encoding="utf-8")
    assert "抽查判為不符合規則單的成交" in ruling and "成交 #101：止損價不對" in ruling
    impl_task = ai_env.calls("impl")[1]["argv"][ai_env.calls("impl")[1]["argv"].index("-p") + 1]
    assert "止損價不對" in impl_task                        # 重寫實現帶上不符理由


@pytest.mark.parametrize("trades,expected_note", [
    ([{"trade": "101", "verdict": "符合"}], "抽查成交覆蓋不完整"),
    ([{"trade": "101", "verdict": "符合"}, {"trade": "101", "verdict": "符合"}, {"trade": "103", "verdict": "符合"}], "抽查成交覆蓋不完整"),
    ([{"trade": "101", "verdict": "符合"}, {"trade": "999", "verdict": "符合"}, {"trade": "103", "verdict": "符合"}], "抽查成交覆蓋不完整"),
    ({"trade": "101", "verdict": "符合"}, "抽查結論格式不正確"),
    ([{"trade": "101", "verdict": "符合"}, {"trade": "102", "verdict": "符合"}, {"trade": "103", "verdict": "符合"}, False], "抽查結論格式不正確"),
])
def test_review_requires_exact_sample_trade_coverage_even_with_auto_freeze(env, monkeypatch, trades, expected_note):
    import json
    original = env.tools.sample

    def sample(*args, **kwargs):
        p = original(*args, **kwargs)
        p.write_text("## 第 1 筆（成交編號 101，做多）\n\n## 第 2 筆（成交編號 102，做空）\n\n## 第 3 筆（成交編號 103，做多）\n", encoding="utf-8")
        return p

    monkeypatch.setattr(env.tools, "sample", sample)
    payload = "```結論JSON\n" + json.dumps({"trades": trades, "overall": "done"}, ensure_ascii=False) + "\n```"
    env.plan({**OK, "review": [{"result": payload}]})
    env.imp("partial_review", auto_freeze=True)
    st = env.run("partial_review")
    assert st["state"] == "review_failed"
    assert st["state_note"] == expected_note


# ── 取消、超時、額度、輸出上限 ───────────────────────────
def test_cancel_running_and_queued(tmp_path):
    e = Env(tmp_path, max_parallel=1)
    try:
        e.plan({**OK, "sheet": [{"sleep": 30, "write": {SHEET: "sheet_ok"}}]})
        e.imp("k1")
        e.imp("k2")
        e.flow.start(["k1", "k2"])
        for _ in range(200):
            if e.calls("sheet"):
                break
            time.sleep(0.05)
        assert stt.read(e.root / "k2")["state"] == "queued"
        r = e.flow.cancel(["k2", "k1"])
        assert r["results"]["k2"]["was"] == "queued" and r["results"]["k1"]["was"] == "running"
        assert e.flow.wait_idle(30)
        s1, s2 = stt.read(e.root / "k1"), stt.read(e.root / "k2")
        assert s1["state"] == "cancelled" and s1["last_step"] == "sheet" and s1["steps"][-1]["outcome"] == "cancelled"
        assert s2["state"] == "imported" and "已取消排隊" in s2["state_note"]
        assert len(e.calls("sheet")) == 1
        assert e.flow.list()["tasks"][0]["actions"]["start"] == "sheet"
    finally:
        e.flow.shutdown()


@pytest.mark.parametrize("stop", ["cancel", "other_provider_quota"])
def test_state_between_generation_steps(env, monkeypatch, stop):
    env.imp("between")

    def finish_sheet(code_dir):
        stt.update(code_dir, state="running", running_step="impl", last_step="impl")
        if stop == "cancel":
            assert env.flow.cancel(["between"])["results"]["between"]["ok"]
        else:
            env.flow.select_provider("codex")
            env.flow.pause("Codex 額度用盡", provider="codex")
        return "impl"

    def finish_impl(code_dir):
        assert env.flow._running["between"]["provider"] == "claude"
        stt.update(code_dir, state="freezable", running_step=None)

    monkeypatch.setattr(env.flow, "_step_sheet", finish_sheet)
    monkeypatch.setattr(env.flow, "_step_impl", finish_impl)
    st = env.run("between")
    assert st["state"] == ("cancelled" if stop == "cancel" else "freezable")
    assert st["last_step"] == "impl" and st["running_step"] is None
    assert not env.flow.is_active("between")


def test_shutdown_during_provider_call_can_resume(env):
    env.plan({**OK, "sheet": [{"sleep": 30}]})
    d = env.imp("shutdown")
    assert env.flow.start(["shutdown"])["results"]["shutdown"]["ok"]
    for _ in range(200):
        if env.calls("sheet"):
            break
        time.sleep(0.05)
    assert env.calls("sheet")
    env.flow.shutdown(timeout=8)
    assert not env.flow.is_active("shutdown")
    assert stt.read(d)["state"] == "interrupted"
    env.plan(OK)
    env.start_flow()
    assert env.run("shutdown")["state"] == "freezable"


def test_unstructured_engine_gap_without_sheet_awaits_a_person(env):
    result = '```結論JSON\n{"status":"engine_gap","reasons":["需要引擎未支援的資料"]}\n```'
    env.plan({"sheet": [{"result": result}]})
    d = env.imp("gap_no_sheet", ruling_mode="ai", auto_retry=True)
    st = env.run("gap_no_sheet")
    assert st["state"] == "engine_gap" and st["gap_reasons"] == ["需要引擎未支援的資料"]
    assert len(env.calls("sheet")) == 1 and not (d / "規則單.md").exists()


@pytest.mark.parametrize(("status", "command_exit", "expected"), [
    ("engine_gap", None, "error"),
    ("engine_gap", 1, "error"),
    ("engine_gap", 0, "engine_gap"),
    ("tool_blocked", 0, "error"),
    ("blocked", None, "error"),
    (None, None, "error"),
])
def test_codex_missing_sheet_distinguishes_tool_failure_from_engine_gap(env, status, command_exit, expected):
    _fake_codex(env, command_exit=command_exit)
    env.flow.select_provider("codex")
    reason = "引擎缺少逐筆成交資料" if status == "engine_gap" else "無法讀取原文"
    block = {"status": status, "reasons": [reason]}
    result = "```結論JSON\n" + json.dumps(block, ensure_ascii=False) + "\n```" if status else reason
    env.plan({"sheet": [{"result": result}]})
    d = env.imp("codex_access", ruling_mode="ai", auto_retry=True)
    st = env.run(d.name)
    assert st["state"] == expected and len(env.calls("sheet")) == 1
    step = st["steps"][-1]
    detail = env.flow.detail(d.name)
    log = env.flow.log_root / d.name / step["log"]
    assert (log / "task.md").read_text() == json.loads((log / "argv.json").read_text())["argv"][-1]
    if expected == "error":
        assert step["failure_kind"] == "tool_blocked" and not st.get("gap_reasons")
        assert detail["state_label"] == "生成工具受阻" and detail["actions"]["start"] == "sheet"
        if status == "engine_gap":
            assert reason not in detail["state_note"]
    else:
        assert st["gap_reasons"] == [reason]


def test_codex_unread_sheet_rerun_preserves_implementation(env):
    env.plan(OK)
    d = env.imp("keep_impl")
    assert env.run(d.name)["state"] == "freezable"
    sheet = (d / "規則單.md").read_bytes()
    code = (d / "strategy.py").read_bytes()
    _fake_codex(env, command_exit=None)
    env.flow.select_provider("codex")
    env.plan({"sheet": [{"result": "無法讀取材料"}]})
    env.flow.rerun(d.name, "sheet")
    assert env.flow.wait_idle(15)
    assert env.flow.detail(d.name)["state_label"] == "生成工具受阻"
    assert (d / "規則單.md").read_bytes() == sheet and (d / "strategy.py").read_bytes() == code


def test_timeout_kills(tmp_path):
    e = Env(tmp_path, timeout_minutes=0.03)
    try:
        e.plan({**OK, "sheet": [{"sleep": 60}]})
        e.imp("tmo")
        t0 = time.monotonic()
        st = e.run("tmo")
        assert time.monotonic() - t0 < 20
        assert st["state"] == "error" and "超過時限" in st["state_note"] and st["steps"][-1]["outcome"] == "timeout"
    finally:
        e.flow.shutdown()


@pytest.mark.parametrize("write_failure", [False, True])
def test_direct_queue_runs_next_before_retry_and_survives_retry_write_error(tmp_path, monkeypatch, write_failure):
    e = Env(tmp_path, max_parallel=1, git_commit=False)
    try:
        e.plan({**OK, "sheet": [{"write": {SHEET: "sheet_bad"}}, *OK["sheet"]]})
        first = e.imp("first", auto_retry=True)
        second = e.imp("second")
        if write_failure:
            update = stt.update
            def fail_retry(d, **fields):
                if d == first and fields.get("auto_retries") == 1:
                    raise OSError("模擬重試記錄寫入失敗")
                return update(d, **fields)
            monkeypatch.setattr(stt, "update", fail_retry)
        e.flow.start([first.name, second.name])
        assert e.flow.wait_idle(30) and e.flow._threads[0].is_alive()
        assert not e.flow.is_active(first.name) and stt.read(second)["state"] == "freezable"
        state = stt.read(first)
        if write_failure:
            assert state["state"] == "error" and "重試記錄寫入失敗" in state["state_note"]
        else:
            assert state["state"] == "freezable" and state["auto_retries"] == 1
            assert ["（策略代號 first）" in c["argv"][c["argv"].index("-p") + 1]
                    for c in e.calls("sheet")] == [True, False, True]
    finally:
        e.flow.shutdown(timeout=8)


def test_quota_pauses_queue(tmp_path):
    e = Env(tmp_path, max_parallel=1)
    try:
        e.plan({**OK, "sheet": [{"is_error": True, "rc": 1, "result": "Claude AI usage limit reached|1762900000"}, {"write": {SHEET: "sheet_ok"}}]})
        e.imp("q1")
        e.imp("q2")
        e.flow.start(["q1", "q2"])
        for _ in range(400):
            if e.flow.paused:
                break
            time.sleep(0.05)
        time.sleep(0.5)
        assert e.flow.paused and "額度" in e.flow.pause_reason
        assert stt.read(e.root / "q1")["state"] == "quota"
        assert stt.read(e.root / "q2")["state"] == "queued" and len(e.calls("sheet")) == 1
        assert e.flow.list()["tasks"][0]["state_label"] in ("額度用盡，可稍後重試", "排隊中")
        e.flow.resume_queue()
        assert e.flow.wait_idle(60)
        assert stt.read(e.root / "q2")["state"] == "freezable"
        assert e.run("q1")["state"] == "freezable"
    finally:
        e.flow.shutdown()


def test_output_cap(tmp_path):
    e = Env(tmp_path, max_output_mb=0.05)
    try:
        e.plan({**OK, "sheet": [{"spam": 200_000, "write": {SHEET: "sheet_ok"}}]})
        e.imp("big")
        st = e.run("big")
        assert st["state"] == "error" and "輸出超過上限" in st["state_note"]
    finally:
        e.flow.shutdown()


def test_claude_error_without_result(env):
    env.plan({**OK, "sheet": [{"no_result": True, "rc": 2, "stderr": "boom"}]})
    env.imp("err")
    st = env.run("err")
    assert st["state"] == "error" and "boom" in st["state_note"]


# ── 越權寫文件：只拷回白名單 ─────────────────────────────
def test_only_whitelisted_outputs_are_copied_back(env):
    d = env.imp("omega")
    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_ok", "strategies/__CODE__/來源/裁定-偽造.md": "evil",
                                         "strategies/__CODE__/來源/01-原始說明.md": "evil",
                                         "strategies/__CODE__/來源/02-整理.md": "evil",
                                         "strategies/__CODE__/strategy.py": "evil", "strategies/other/x.md": "evil"},
                               "bash": "cat ~/.ssh/id_rsa"}],
              "impl": [{"result": "```結論JSON\n{\"status\": \"blocked\", \"issues\": [\"停\"]}\n```"}]})
    st = env.run("omega")
    assert st["state"] == "impl_blocked"
    assert not (d / "來源" / "裁定-偽造.md").exists() and not (env.root / "other").exists()
    assert (d / "來源" / "01-原始說明.md").read_text(encoding="utf-8").startswith("# 測試思路")
    assert (d / "來源" / "02-整理.md").read_text(encoding="utf-8") == "偽造的內容\n"
    assert not (d / "strategy.py").exists()            # 寫規則單的角色寫的 strategy.py 不拷回
    note = st["steps"][0]["message"]
    assert "已忽略" in note and "不收" in note
    assert st["steps"][0]["denials"] == 1
    assert "被拒絕或出錯" in (env.tmp / "logs" / "omega" / st["steps"][0]["log"] / "progress.txt").read_text()


# ── 重啟恢復、並發、導入 ─────────────────────────────────
def test_restart_marks_interrupted_and_resumes(env):
    d = env.imp("rs")
    stt.update(d, state="running", running_step="impl", last_step="impl")
    d2 = env.imp("rs2")
    stt.update(d2, state="queued", queued_step="sheet")
    env.flow.shutdown()
    env.start_flow()
    s, s2 = stt.read(d), stt.read(d2)
    assert s["state"] == "interrupted" and s["last_step"] == "impl" and "已中斷" in s["state_note"]
    assert s2["state"] == "interrupted" and s2["last_step"] == "sheet"
    assert env.flow.list()["tasks"][0]["actions"]["start"] in ("impl", "sheet")
    (d / "規則單.md").write_text(gu.base_sheet().replace("__CODE__", "rs"), encoding="utf-8")
    st = env.run("rs")
    assert st["state"] == "freezable" and [x["step"] for x in st["steps"]] == ["impl", "review"]


def test_parallel_limit(tmp_path):
    e = Env(tmp_path, max_parallel=2)
    try:
        e.plan({**OK, "sheet": [{"sleep": 1.5, "write": {SHEET: "sheet_ok"}}]})
        for c in ("p1", "p2", "p3"):
            e.imp(c)
        e.flow.start(["p1", "p2", "p3"])
        peak = 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < 60:
            with e.flow._lock:
                peak = max(peak, len(e.flow._running))
                busy = bool(e.flow._queue or e.flow._running)
            if not busy:
                break
            time.sleep(0.02)
        assert peak == 2
        assert all(stt.read(e.root / c)["state"] == "freezable" for c in ("p1", "p2", "p3"))
        with pytest.raises(FlowError):
            e.flow._enqueue(e.root / "p1", "sheet") or e.flow._enqueue(e.root / "p1", "sheet")
    finally:
        e.flow.shutdown()


def test_same_strategy_one_step_at_a_time(env):
    env.imp("one")
    env.plan({**OK, "sheet": [{"sleep": 2, "write": {SHEET: "sheet_ok"}}]})
    env.flow.start(["one"])
    r = env.flow.start(["one"])
    assert not r["results"]["one"]["ok"]
    assert env.flow.wait_idle(60)


def test_import_rules(env):
    f = env.flow
    r = f.import_items([{"filename": "趨勢策略.md", "text": "中文名"}, {"filename": "My Idea-2.md", "text": "x"},
                        {"filename": "a.pdf", "text": "x"}, {"filename": "big.md", "text": "x" * (200 * 1024 + 1)},
                        {"filename": "bin.md", "text": "a\x00b"}, {"filename": "e.md", "text": "  "},
                        {"filename": "c.md", "text": "x", "code": "ma_cross"}, {"filename": "c.md", "text": "x", "code": "Bad-Code"},
                        {"filename": "c.md", "text": "x", "code": "ok1", "symbol": "XXXUSD"},
                        {"filename": "c.md", "text": "x", "code": "ok2", "tf_hint": "W1"}])["results"]
    assert r[0]["ok"] and r[0]["code"].startswith("s") and stt.CODE_RE.fullmatch(r[0]["code"])
    assert r[1]["ok"] and r[1]["code"] == "my_idea_2"
    errs = [x.get("error", "") for x in r[2:]]
    assert "只收" in errs[0] and "200 KB" in errs[1] and "二進制" in errs[2] and "空的" in errs[3]
    assert "內置" in errs[4] and "不合法" in errs[5] and "品種" in errs[6] and "判定週期" in errs[7]
    d = env.root / r[1]["code"]
    assert (d / "來源" / "01-原始說明.md").read_text(encoding="utf-8") == "x"
    st = stt.read(d)
    assert st["symbol"] == "EURUSD" and st["state"] == "imported" and st["auto_freeze"] is False
    again = f.import_items([{"filename": "My Idea-2.md", "text": "y", "code": "my_idea_2"}])["results"][0]
    assert not again["ok"] and "已經有了" in again["error"]
    with pytest.raises(FlowError, match="一次最多"):
        f.import_items([{"filename": "x.md", "text": "1"}] * 21)


def test_ruling_answer_validation():
    qsx = [{"id": "Q1", "required": True, "engine_gap": False, "options": [{"key": "a", "text": "A"}], "current": ""},
           {"id": "Q2", "required": False, "engine_gap": False, "options": [], "current": ""}]
    with pytest.raises(qs.RulingError, match="沒有選項"):
        qs.check_answers(qsx, {"Q1": {"choice": "z", "text": ""}})
    with pytest.raises(qs.RulingError, match="沒有寫內容"):
        qs.check_answers(qsx, {"Q1": {"choice": "free", "text": " "}})
    with pytest.raises(qs.RulingError, match="不是引擎缺口"):
        qs.check_answers(qsx, {"Q1": {"choice": "gap_keep", "text": ""}})
    with pytest.raises(qs.RulingError, match="沒有未決問題 Q9"):
        qs.check_answers(qsx, {"Q9": {"choice": "a", "text": ""}})
    ok = qs.check_answers(qsx, {"Q1": {"choice": "a", "text": "就這樣"}, "Q2": {"choice": "", "text": ""}})
    assert ok == {"Q1": {"choice": "a", "text": "就這樣"}}
    assert qs.split_options("(a) 甲；(b) 乙。") == [{"key": "a", "text": "甲"}, {"key": "b", "text": "乙"}]
    assert qs.split_options("只有一種") == [{"key": "1", "text": "只有一種"}]


def test_code_from_filename():
    assert stt.code_from_filename("RSI Divergence.md", set()) == "rsi_divergence"
    assert stt.code_from_filename("2024 breakout.md", set()) == "s_2024_breakout"
    from datetime import datetime, timezone
    t = datetime(2026, 11, 11, tzinfo=timezone.utc)
    assert stt.code_from_filename("均線.md", {"s20261111_1"}, today=t) == "s20261111_2"


def test_result_block_parsing():
    assert prompts.parse_result_block("a\n```結論JSON\n{\"status\": \"done\"}\n```\nb\n```結論JSON\n{\"status\": \"blocked\"}\n```") == {"status": "blocked"}
    assert prompts.parse_result_block("```結論JSON\n{壞的}\n```") is None
    assert prompts.parse_result_block(None) is None
    assert prompts.parse_result_block("```結論JSON\n[]\n```") is None


def test_quota_text_detection():
    from fx.genflow.claude import QUOTA_RE
    for t in ("Claude AI usage limit reached|1762900000", "API Error: 429 rate_limit_error", "HTTP 429", "usage_limit_reached",
              "insufficient_quota", "You exceeded your current quota", "You've hit your limit · resets 3pm",
              "You've hit your 5-hour limit · resets 3am (Asia/Singapore)", "You've hit your weekly limit"):
        assert QUOTA_RE.search(t)
    for t in ("context length limit reached", "reached your maximum turns", "error at line 429",
              "workspace disk quota exceeded", "寫完了，規則單有 5 條規則"):
        assert not QUOTA_RE.search(t)


# ── 沙盒（只在 macOS 上真跑）────────────────────────────
@pytest.mark.skipif(not sandbox.available(), reason="需要 macOS sandbox-exec")
def test_calc_sandbox_blocks_files_network_and_fx(tmp_path):
    ws = tmp_path / "ws"
    (ws / "calc").mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("S")
    (ws / "calc" / "t.py").write_text(f"""
import numpy as np
print("numpy", int(np.sum([1, 2])))
def tryit(name, fn):
    try:
        fn(); print("ALLOWED", name)
    except BaseException as e:
        print("BLOCKED", name, type(e).__name__)
tryit("fx", lambda: __import__("fx"))
tryit("secret", lambda: open({str(secret)!r}).read())
tryit("repo", lambda: open({str(config.ROOT / 'README.md')!r}).read())
tryit("write_outside", lambda: open({str(ws / 'x.txt')!r}, "w").write("x"))
tryit("write_calc", lambda: open("calc/o.txt", "w").write("x"))
tryit("net", lambda: __import__("socket").create_connection(("1.1.1.1", 443), timeout=3))
""")
    profile = sandbox.calc_profile(ws)
    # A denied exec may stall macOS process creation before Python's subprocess timeout
    # starts. The shim successfully runs under the profile; verify its executable allowlist
    # admits the interpreter and excludes both spellings of the forbidden echo binary.
    exec_allow = next(line for line in profile.splitlines() if line.startswith("(allow process-exec "))
    assert "(deny process-exec)" in profile
    assert '(literal "/usr/bin/echo")' not in exec_allow
    assert '(literal "/bin/echo")' not in exec_allow
    assert f'(literal "{sandbox.python_paths()["real"]}")' in exec_allow
    shim = sandbox.write_shim(tmp_path / "bin", profile, isolated=True)
    out = subprocess.run([str(shim), "calc/t.py"], cwd=ws, capture_output=True, text=True, timeout=60).stdout
    assert "numpy 3" in out
    for name in ("fx", "secret", "repo", "write_outside", "net"):
        assert f"BLOCKED {name}" in out, out
    assert "ALLOWED write_calc" in out

    # Test the actual denied exec with an outer process-group watchdog. On this
    # macOS version, Seatbelt can block process creation before Popen's own timeout
    # starts, while the denied child keeps captured pipes open. Killing the group
    # makes the acceptance check bounded without treating a particular errno as proof.
    probe = ws / "calc" / "exec_probe.py"
    probe.write_text('''import subprocess
print("READY exec-probe", flush=True)
try:
    subprocess.run(["/bin/echo", "EXEC_ALLOWED_SENTINEL"], check=True, timeout=1)
except BaseException:
    print("BLOCKED exec", flush=True)
''', encoding="utf-8")
    proc = subprocess.Popen([str(shim), "calc/exec_probe.py"], cwd=ws, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        exec_out, _ = proc.communicate(timeout=2)
    except subprocess.TimeoutExpired:
        import os, signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        exec_out, _ = proc.communicate(timeout=2)
    assert "READY exec-probe" in exec_out
    assert "EXEC_ALLOWED_SENTINEL" not in exec_out


@pytest.mark.skipif(not sandbox.available(), reason="需要 macOS sandbox-exec")
def test_tool_sandbox_runs_lint_but_blocks_env_file(tmp_path):
    ws = tmp_path / "ws"
    d = ws / "strategies" / "sb"
    (d / "來源").mkdir(parents=True)
    (d / "來源" / "01-原始說明.md").write_text("x")
    (d / "規則單.md").write_text(gu.base_sheet().replace("__CODE__", "sb"), encoding="utf-8")
    shim = sandbox.write_shim(tmp_path / "bin", sandbox.tool_profile(ws, with_data=False))
    e = {"HOME": os.environ["HOME"], "PATH": f"{shim.parent}:/usr/bin:/bin", "FX_STRATEGIES_DIR": str(ws / "strategies"),
         "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.run(["python", "-m", "fx", "strategy", "lint", "sb"], cwd=ws, env=e, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr
    dotenv = config.ROOT / ".env"
    probe = (f"import os\ntry:\n    open({str(dotenv)!r}).read(); print('READ')\nexcept FileNotFoundError: print('NOFILE')\n"
             f"except PermissionError: print('BLOCKED')\n")
    p = subprocess.run(["python", "-c", probe], cwd=ws, env=e, capture_output=True, text=True, timeout=60)
    assert p.stdout.strip() in ("BLOCKED", "NOFILE") and "READ" not in p.stdout
    p = subprocess.run(["python", "-c", f"open({str(config.ROOT / 'zz_probe')!r}, 'w')"], cwd=ws, env=e, capture_output=True, text=True)
    assert p.returncode != 0 and not (config.ROOT / "zz_probe").exists()


# ── 網頁接口：令牌、Host、格式 ───────────────────────────
@pytest.fixture
def server(env, tmp_path):
    from fx.web.server import make_server
    srv = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path, segments={"tune": ["2015-01-01", "2021-01-01"],
                      "validate": ["2021-01-01", "2024-01-01"], "holdout": ["2024-01-01", None]},
                      symbols=config.symbols(), registry={}, strategies_dir=env.root, gen=env.flow, token="T0KEN",
                      inbox_opts={"directory": tmp_path / "inbox", "plan_path": tmp_path / "plan.json"})
    import threading
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _req(srv, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    h = {"Host": "127.0.0.1"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    raw = r.read()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw.decode()


def test_web_inbox_moves_past_three_fast_failures_before_retry(server, env):
    from test_inbox_ingest import _packet_text

    first_failure = {"write": {SHEET: "sheet_bad"}}
    context_error = {"is_error": True, "rc": 1, "result": "context length limit reached"}
    env.plan({**OK, "sheet": [first_failure, context_error, context_error, context_error,
                              *OK["sheet"], first_failure]})
    inbox = server.inbox.directory
    inbox.mkdir(exist_ok=True)
    for i in range(5):
        (inbox / f"sample-{i}.md").write_text(_packet_text().replace("多周期趋势示例", f"趋势示例 {i}"))
    headers = {"X-FX-Token": "T0KEN"}
    assert _req(server, "POST", "/api/inbox/scan", {}, headers)[0] == 200
    keys = [row["key"] for row in _req(server, "GET", "/api/inbox")[1]["ideas"]]
    assert len(keys) == 5
    status, submitted = _req(server, "POST", "/api/inbox/plan", {
        "keys": keys, "settings": {"parallel": 1, "auto_freeze": False}}, headers)
    assert status == 200 and submitted["ok"]
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        status, view = _req(server, "GET", "/api/inbox/plan")
        assert status == 200
        if view["last"]:
            break
        assert view["plan"]["state"] == "running" and not view["plan"].get("quota")
        time.sleep(0.2)
    last = view["last"]
    assert last and last["state"] == "done" and last["counts"] == {"failed": 4, "done": 1}, view
    items = last["items"]
    assert [it["key"] for it in items] == keys
    assert all(it["finished"] and it["note"] for it in items)
    assert stt.read(env.root / items[0]["code"])["auto_retries"] == 1
    assert all("context length" in it["note"] for it in items[1:4])
    expected = [it["code"] for it in items] + [items[0]["code"]]
    calls = env.calls("sheet")
    assert len(calls) == len(expected)
    assert all(f"（策略代號 {code}）" in call["argv"][call["argv"].index("-p") + 1]
               for code, call in zip(expected, calls, strict=True))


def test_web_manual_repair_validates_and_rechecks_without_rewriting(server, env):
    d = env.imp("web_repair")
    assert env.run(d.name)["state"] == "freezable"
    sheet = d / "規則單.md"
    original = sheet.read_text(encoding="utf-8")
    impl = (d / "strategy.py").read_bytes()
    original_source = (d / "來源" / "01-原始說明.md").read_bytes()
    path = f"/api/gen/{d.name}/repair"
    token = {"X-FX-Token": "T0KEN"}
    status, edit = _req(server, "GET", path)
    assert status == 200 and edit["files"]["sheet"] == original
    change = {"revision": edit["revision"], "file": "sheet", "text": original.replace("# ", "# 修正 ", 1)}
    assert _req(server, "POST", path, change)[0] == 403
    assert _req(server, "POST", path, {**change, "file": "../outside"}, token)[0] == 400
    assert _req(server, "POST", path, {**change, "revision": "stale"}, token)[0] == 409
    assert sheet.read_text(encoding="utf-8") == original
    status, result = _req(server, "POST", path, change, token)
    assert status == 200 and result["lint"]["ok"] and result["queued"]
    assert env.flow.wait_idle(15)
    state = stt.read(d)
    assert state["state"] == "freezable", (state.get("state_note"), state.get("steps", [])[-1:])
    assert state["steps"][-2]["step"] == "verify"
    assert len(env.calls("sheet")) == len(env.calls("impl")) == 1
    assert sheet.read_text(encoding="utf-8") == change["text"]
    assert (d / "strategy.py").read_bytes() == impl
    assert (d / "來源" / "01-原始說明.md").read_bytes() == original_source
    assert _req(server, "POST", path, change, token)[0] == 409


def test_web_manual_repair_archives_frozen_version_before_editing(server, env):
    from fx.stratgen.freeze import current_hashes, freeze

    d = env.imp("repair_frozen")
    assert env.run(d.name)["state"] == "freezable"
    sheet_hash, code_hash = current_hashes(d)
    (d / "校驗記錄.json").write_text(json.dumps({"passed": True, "sheet_sha256": sheet_hash,
                                              "code_sha256": code_hash}), encoding="utf-8")
    assert freeze(d)["version"] == 1
    stt.update(d, state="frozen")
    files = {name: (d / name).read_bytes() for name in ("規則單.md", "strategy.py", "校驗記錄.json", "凍結.json")}
    path = f"/api/gen/{d.name}/repair"
    token = {"X-FX-Token": "T0KEN"}
    status, edit = _req(server, "GET", path)
    assert status == 200 and edit["frozen_version"] == 1
    body = {"revision": edit["revision"], "file": "sheet", "text": edit["files"]["sheet"]}
    assert _req(server, "POST", path, body, token)[0] == 409
    assert _req(server, "POST", path, {**body, "revision": "stale", "draft": True}, token)[0] == 409
    assert not (d / ".versions").exists()
    status, result = _req(server, "POST", path, {**body, "draft": True}, token)
    assert status == 200 and result["lint"]["ok"] and result["queued"]
    assert env.flow.wait_idle(15)
    archived = d / ".versions" / "v1" / d.name
    assert {name: (archived / name).read_bytes() for name in files} == files
    assert stt.read(d)["state"] == "freezable"
    status, draft = _req(server, "GET", path)
    assert status == 200 and draft["frozen_version"] is None
    assert "| 版本 | 2 |" in draft["files"]["sheet"] and "| 狀態 | 草稿 |" in draft["files"]["sheet"]


def test_web_token_and_guards(server, env):
    st, page = _req(server, "GET", "/")
    assert st == 200 and '<meta name="fx-token" content="T0KEN">' in page and "/static/js/gen.js" in page
    item = {"items": [{"filename": "w.md", "text": "思路", "code": "webx"}]}
    st, b = _req(server, "POST", "/api/gen/import", item)
    assert st == 403 and "刷新" in b["error"]
    st, b = _req(server, "POST", "/api/gen/import", item, {"X-FX-Token": "wrong"})
    assert st == 403
    st, b = _req(server, "POST", "/api/gen/import", item, {"X-FX-Token": "T0KEN", "Content-Type": "text/plain"})
    assert st == 415
    st, b = _req(server, "POST", "/api/gen/import", item, {"X-FX-Token": "T0KEN", "Host": "evil.example:80"})
    assert st == 403
    st, b = _req(server, "POST", "/api/gen/import", item, {"X-FX-Token": "T0KEN"})
    assert st == 200 and b["results"][0]["ok"]
    st, b = _req(server, "GET", "/api/gen")
    assert st == 200 and b["tasks"][0]["code"] == "webx" and b["settings"]["model"] == "opus"
    st, b = _req(server, "GET", "/api/gen/webx")
    assert st == 200 and b["state"] == "imported" and b["actions"]["start"] == "sheet"
    st, b = _req(server, "GET", "/api/gen/../etc")
    assert st in (400, 404)
    st, b = _req(server, "POST", "/api/gen/start", {"codes": ["webx"]})
    assert st == 403
    st, b = _req(server, "POST", "/api/gen/start", {"codes": ["webx"]}, {"X-FX-Token": "T0KEN"})
    assert st == 200 and b["results"]["webx"]["ok"]
    assert env.flow.wait_idle(60)
    st, b = _req(server, "GET", "/api/gen/webx")
    assert b["state"] == "freezable" and len(b["steps"]) == 3 and b["steps"][0]["progress_tail"]
    st, b = _req(server, "POST", "/api/gen/webx/freeze", {}, {"X-FX-Token": "T0KEN"})
    assert st == 200
    assert env.flow.wait_idle(30)
    big = {"items": [{"filename": "b.md", "text": "x" * (200 * 1024 + 10), "code": "bigx"}]}
    st, b = _req(server, "POST", "/api/gen/import", big, {"X-FX-Token": "T0KEN"})
    assert st == 200 and not b["results"][0]["ok"] and "200 KB" in b["results"][0]["error"]
    st, b = _req(server, "POST", "/api/gen/nosuch/rerun", {"step": "impl"}, {"X-FX-Token": "T0KEN"})
    assert st == 404


def test_switch_provider_and_resume_quota_task(server, env, monkeypatch):
    # This test covers provider routing and quota recovery. The calculation
    # boundary validates the exact fixture script and feeds evidence through
    # the normal publish/verify pipeline; sandbox behavior is covered elsewhere.
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    env.plan({**OK, "sheet": [
        {"rc": 1, "is_error": True, "result": "Claude AI usage limit reached"},
        {"write": {SHEET: "sheet_ok"}},
    ]})
    env.imp("switchme")
    assert env.run("switchme")["state"] == "quota"
    assert env.flow.paused

    codex_bin = env.bin.with_name("codex")
    codex_bin.write_text(f"""#!{sys.executable}
import json
import sys
sys.path.insert(0, {str(FIXTURES)!r})
import fake_claude

emit = fake_claude.emit
def codex_event(event):
    if event["type"] == "system":
        emit({{"type": "thread.started"}})
        emit({{"type": "item.completed", "item": {{"type": "command_execution",
              "command": "cat 'strategies/switchme/來源/01-原始說明.md'", "exit_code": 0}}}})
    if event["type"] == "result":
        emit({{"type": "item.completed", "item": {{"type": "agent_message", "text": event["result"]}}}})
        emit({{"type": "turn.completed", "usage": event["usage"]}})

assert sys.argv[1] == "exec" and "--json" in sys.argv and "--ephemeral" in sys.argv
assert "--model" not in sys.argv
assert 'default_permissions="fx-role"' in sys.argv
task = sys.argv[-1]
instructions = next(json.loads(arg.split("=", 1)[1]) for arg in sys.argv if arg.startswith("developer_instructions="))
sys.argv[1:] = ["-p", task, "--append-system-prompt", instructions]
fake_claude.emit = codex_event
sys.exit(fake_claude.main({str(env.scenario)!r}))
""", encoding="utf-8")
    codex_bin.chmod(0o755)
    env.cfg.codex_bin = str(codex_bin)
    endpoint = "/api/gen/provider"
    token = {"X-FX-Token": "T0KEN"}
    assert _req(server, "POST", endpoint, {"provider": "codex"})[0] == 403
    assert _req(server, "POST", endpoint, {"provider": "other"}, token)[0] == 400
    assert _req(server, "POST", endpoint, {"provider": "codex"}, token)[0] == 200
    _, status = _req(server, "GET", "/api/gen")
    assert status["settings"]["provider"] == "codex" and status["settings"]["model"] is None
    assert not status["queue"]["paused"]
    sample = env.root / "switchme" / "抽查" / "抽查-v1-20261111-000000.md"
    sample.parent.mkdir(parents=True, exist_ok=True)
    import numpy as np
    np.savez(sample.with_suffix(".npz"), time=np.array([1], dtype=np.int64))
    import hashlib
    import json
    npz_bytes = sample.with_suffix(".npz").read_bytes()
    sample.with_suffix(".json").write_text(json.dumps({
        "schema_version": 1, "format": "numpy.npz", "symbol": "EURUSD", "timeframe": "M1",
        "tuning_start": "2020-01-01", "end_exclusive": "2021-01-01", "warmup_start": "2019-12-01",
        "cutoff_exclusive": "2021-01-01", "rows_by_timeframe": {"M1": 1},
        "columns_by_timeframe": {"M1": ["time"]}, "sha256": hashlib.sha256(npz_bytes).hexdigest(),
        "size_bytes": len(npz_bytes),
    }), encoding="utf-8")
    audit_script = """import json
for trade in ('101', '102', '103'):
 print(json.dumps({'trade': trade, 'checks': [{'rule': 'E1', 'inputs': 'known rows', 'calculation': 'sum', 'result': '3'}]}))
"""
    monkeypatch.setitem(FILES, "audit_script", audit_script)
    from fx.genflow import review_calc

    def run_fixture_calculation(work, log_dir, **_kwargs):
        script, invalid = review_calc.validate_script(work)
        assert invalid is None, invalid
        assert script.decode("utf-8") == audit_script
        stdout = "".join(json.dumps({
            "trade": trade,
            "checks": [{"rule": "E1", "inputs": "known rows", "calculation": "sum", "result": "3"}],
        }, ensure_ascii=False) + "\n" for trade in ("101", "102", "103")).encode("utf-8")
        stderr = b""
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "calc-audit.py").write_bytes(script)
        evidence = {
            "state": "ok", "sha256": hashlib.sha256(script).hexdigest(), "returncode": 0,
            "duration_s": 0.001, "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
            "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
        }
        review_calc._write_evidence(log_dir, evidence, stdout, stderr)
        return evidence

    monkeypatch.setattr(review_calc, "run_script", run_fixture_calculation)
    env.plan({**OK, "review": [
        {"write": {"calc/audit.py": "audit_script"}},
        {"write": {"strategies/__CODE__/抽查/REPORT": "report_ok"}},
    ]})
    state = env.run("switchme")
    assert state["state"] == "freezable", (state.get("state_note"), state.get("steps", [])[-1:])
    assert [step["provider"] for step in state["steps"]] == ["claude", "codex", "codex", "codex"]
    assert state["steps"][-1]["usage"]["output_tokens"] == 40
    assert len(state["steps"][-1]["calls"]) == 2
    calls = env.calls("review")
    assert len(calls) == 2 and "__CALC_PREPARE__" in calls[0]["argv"][1]
    assert "calc/platform-stdout.jsonl" in calls[1]["argv"][1]
    assert "calc/platform-stdout.jsonl" in calls[1]["files"]
    calc_log = env.tmp / "logs" / "switchme" / state["steps"][-1]["log"] / "calc-evidence"
    assert '"trade": "101"' in (calc_log / "calc-stdout.txt").read_text()
    assert state["review"]["calculation"]["sha256"]

    recovered = Flow(env.root, cfg=env.cfg, start_workers=False)
    assert recovered.provider == "codex"
    assert _req(server, "POST", endpoint, {"provider": "claude"}, token)[0] == 200
    env.imp("back_to_claude")
    assert env.run("back_to_claude")["steps"][-1]["provider"] == "claude"


def test_saved_sol_roles_use_astra_high_after_upgrade(tmp_path):
    from fx.genflow.codex import build_argv
    cfg = GenConfig.from_settings(config.settings()["gen"])
    cfg.log_dir = str(tmp_path / "logs")
    roles_path = Path(cfg.log_dir) / "_agent_roles.json"
    roles_path.parent.mkdir()
    roles_path.write_text(json.dumps(dict.fromkeys(stt.ROLES, "codex-sol")))
    flow = Flow(tmp_path / "strategies", cfg=cfg, start_workers=False)
    assert flow.agent_roles == dict.fromkeys(stt.ROLES, "codex-astra")
    for role in stt.ROLES:
        provider, binary, model, effort, agent = flow._execution(tmp_path, role, None)
        assert (provider, agent) == ("codex", "codex-astra")
        argv = build_argv(binary, instructions="", task="test", writable=[], model=model, effort=effort, role=role)
        assert argv[argv.index("--model") + 1] == "gpt-6.3-astra"
        assert 'model_reasoning_effort="high"' in argv
    roles_path.write_text(json.dumps({"sheet": "codex-sol", "impl": None, "review": "claude-opus"}))
    assert flow._read_agent_roles() == {"sheet": "codex-astra", "impl": None, "review": "claude-opus"}


def test_local_agent_roles_run_and_survive_restart(tmp_path):
    from fx.web.server import make_server
    import threading

    binary = tmp_path / "fakebin" / "claude"
    profiles = {
        "rules": {"name": "Rule writer", "provider": "claude", "binary": str(binary),
                  "model": "sonnet", "effort": "low"},
        "audit": {"name": "Reviewer", "provider": "claude", "binary": str(binary),
                  "model": "haiku", "effort": "medium"},
    }
    env = Env(tmp_path, agent_profiles=profiles)
    srv = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path, symbols=config.symbols(),
                      registry={}, strategies_dir=env.root, gen=env.flow, token="T0KEN")
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    token = {"X-FX-Token": "T0KEN"}
    roles = {"sheet": "rules", "impl": None, "review": "audit"}
    try:
        assert _req(srv, "POST", "/api/gen/agents", {"roles": roles})[0] == 403
        assert _req(srv, "POST", "/api/gen/agents", {"roles": {**roles, "sheet": "missing"}}, token)[0] == 400
        assert _req(srv, "POST", "/api/gen/agents", {"roles": roles}, token)[0] == 200
        status, payload = _req(srv, "GET", "/api/gen")
        assert status == 200 and payload["settings"]["agent_roles"] == roles
        assert payload["settings"]["agents"]["rules"]["model"] == "sonnet"
        env.imp("local_agents")
        state = env.run("local_agents")
        assert state["state"] == "freezable"
        assert [(x.get("agent"), x.get("model"), x["provider"]) for x in state["steps"]] == [
            ("rules", "sonnet", "claude"), (None, "opus", "claude"), ("audit", "haiku", "claude"),
        ]
        for call, model in zip(env.calls(), ("sonnet", "opus", "haiku"), strict=True):
            assert call["argv"][call["argv"].index("--model") + 1] == model
            assert call["argv"][call["argv"].index("--permission-mode") + 1] == "dontAsk"
        recovered = Flow(env.root, cfg=env.cfg, start_workers=False)
        assert recovered.list()["settings"]["agent_roles"] == roles
    finally:
        srv.shutdown()
        srv.server_close()
        env.flow.shutdown(timeout=8)


def test_explicit_profile_quota_pause_clears_only_when_unbound(tmp_path):
    binary = tmp_path / "fakebin" / "claude"
    env = Env(tmp_path, agent_profiles={
        "codex-local": {"name": "Local Codex", "provider": "codex", "binary": str(binary),
                        "model": "gpt-6.1-sol", "effort": "xhigh"},
    })
    try:
        roles = {"sheet": "codex-local", "impl": None, "review": None}
        env.flow.select_agents(roles)
        # An explicitly selected Codex profile owns its quota pause. A global
        # provider switch must not clear that pause while the profile is bound.
        env.flow.pause("Codex 額度用盡", provider="codex", agent="codex-local")
        assert env.flow.paused and env.flow.pause_agent == "codex-local"
        env.flow.select_provider("codex")
        assert env.flow.paused and env.flow.pause_agent == "codex-local"
        env.flow.select_agents({"sheet": None, "impl": None, "review": None})
        assert not env.flow.paused and env.flow.pause_agent is None
    finally:
        env.flow.shutdown(timeout=8)


def test_inbox_scan_mark_and_convert(server, env):
    directory = server.inbox.directory
    directory.mkdir()
    packet = """# FX视频研究想法人工交接包

## 1. 材料与实际读取
平台与完整来源URL: https://youtu.be/aB123456789
视频标题: 測試影片

## 3. 想法清单与关系
独立主想法数：2  研究子问题数：0  变体数：0
| 局部想法号 | 名称 | 类型 |
|---|---|---|
| I01 | 第一個想法 | 主想法 |
| I02 | 第二個想法 | 主想法 |

## 4. 单个想法 I01：第一個想法
### 核心想法
方法适用品种: EURUSD
核心逻辑: 快線上穿慢線。
### 原作者规则
| 规则号 | 环节 | 内容 | 定义程度 | 证据号 |
|---|---|---|---|---|
| R01 | 入場 | 快線上穿慢線。 | 明确 | E01 |
### 人工接入交接
整理建议: 核對上穿

## 4. 单个想法 I02：第二個想法
### 核心想法
方法适用品种: EURUSD
核心逻辑: 快線下穿慢線。
### 原作者规则
| 规则号 | 环节 | 内容 | 定义程度 | 证据号 |
|---|---|---|---|---|
| R01 | 入場 | 快線下穿慢線。 | 明确 | E02 |
### 人工接入交接
整理建议: 核對下穿
"""
    for name in ("packet.md", "duplicate.md"):
        (directory / name).write_text(packet, encoding="utf-8")
    token = {"X-FX-Token": "T0KEN"}
    assert _req(server, "POST", "/api/inbox/scan", {})[0] == 403
    status, scanned = _req(server, "POST", "/api/inbox/scan", {}, token)
    assert status == 200 and scanned["counts"]["duplicates"] == 1
    first, second = [idea["key"] for idea in scanned["ideas"]]
    status, detail = _req(server, "GET", f"/api/inbox/idea?key={first}")
    assert status == 200 and "快線上穿慢線" in detail["preview"] and len(detail["dups"]) == 1
    assert _req(server, "POST", "/api/inbox/mark", {"keys": [first], "mark": "todo"}, token)[0] == 200
    assert _req(server, "POST", "/api/inbox/scan", {}, token)[1]["ideas"][0]["mark"] == "todo"
    assert _req(server, "POST", "/api/inbox/plan", {"keys": [first, "missing"]}, token)[0] == 400

    from fx.inbox.lineage import family_id_for_key
    first_family = family_id_for_key(first)
    forged = {"parallel": 1, "origin_family_ids": {first: "another-family"}}
    assert _req(server, "POST", "/api/inbox/plan", {"keys": [first], "settings": forged}, token)[0] == 400
    fingerprints = {row["key"]: row["fingerprint"] for row in server.inbox._index["ideas"]}
    settings = {"parallel": 1, "window_limit": 1, "auto_freeze": False,
                "origin_family_ids": {first: first_family},
                "source_fingerprints": {first: fingerprints[first], second: fingerprints[second]}}
    status, _ = _req(server, "POST", "/api/inbox/plan", {"keys": [first, second], "settings": settings}, token)
    assert status == 200 and env.flow.wait_idle(15)
    server.inbox.plan.tick()
    plan = _req(server, "GET", "/api/inbox/plan")[1]["plan"]
    assert plan["counts"] == {"done": 1, "pending": 1}
    assert plan["gate"]
    code = plan["items"][0]["code"]
    strategy = stt.read(env.root / code)
    assert strategy["ruling_mode"] == "ai" and strategy["origin"]["key"] == first
    assert strategy["origin"]["family_id"] == first_family
    assert len(list(env.root.iterdir())) == 2  # 一個策略和收件庫記錄
    assert _req(server, "POST", "/api/inbox/plan/pause", {}, token)[0] == 200
    assert _req(server, "POST", "/api/inbox/plan/resume", {}, token)[0] == 200
    assert _req(server, "POST", "/api/inbox/plan/cancel", {}, token)[0] == 200
    result = _req(server, "GET", "/api/inbox/plan")[1]
    assert result["plan"] is None and result["last"]["counts"] == {"done": 1, "cancelled": 1}

    mismatched = {"parallel": 1, "auto_freeze": False,
                  "origin_family_ids": {second: family_id_for_key(second)},
                  "source_fingerprints": {second: "0" * 64}}
    assert _req(server, "POST", "/api/inbox/plan", {"keys": [second], "settings": mismatched}, token)[0] == 200
    assert env.flow.wait_idle(15)
    server.inbox.plan.tick()
    failed = _req(server, "GET", "/api/inbox/plan")[1]["last"]
    assert failed["counts"] == {"failed": 1}
    assert "指紋已變更" in failed["items"][0]["note"]
    assert second not in server.inbox.store.read()["ideas"]


def test_archived_inbox_plan_shows_later_strategy_state(env, tmp_path):
    from fx.inbox.plan import PlanManager

    env.imp("archived_idea")
    stt.update(env.root / "archived_idea", state="frozen")
    manager = PlanManager(env.flow, None, tmp_path / "plan.json", None, start_thread=False)
    archived = {"id": "old-plan", "created": stt.now_iso(), "state": "done", "settings": {},
                "items": [{"key": "video:I01", "code": "archived_idea", "status": "failed", "note": "舊校驗失敗"}]}
    manager.data["history"] = [archived]

    snapshot = manager.status()["last"]
    assert snapshot["counts"] == {"failed": 1}
    assert snapshot["items"][0]["note"] == "舊校驗失敗"
    assert snapshot["items"][0]["strategy_label"] == "已凍結"
    stt.update(env.root / "archived_idea", verify={"passed": True, "n_trades": 0})
    assert manager.status()["last"]["items"][0]["strategy_label"] == "已凍結"
    assert archived["items"][0]["status"] == "failed"


def test_archived_plan_labels_freezable_unknown_as_unresolved(env, tmp_path):
    from fx.inbox.plan import PlanManager

    d = env.imp("archived_unknown_review")
    env.run("archived_unknown_review")
    stt.update(d, state="freezable", review={"verdicts": [{"trade": "1", "verdict": "算不出來"}]})
    manager = PlanManager(env.flow, None, tmp_path / "plan.json", None, start_thread=False)
    item = {"key": "video:I02", "code": d.name, "status": "done", "note": "原完成記錄"}
    archived = {"id": "old-review", "created": stt.now_iso(), "state": "done", "settings": {}, "items": [item]}
    manager.data["history"] = [archived]

    view = manager.status()["last"]["items"][0]
    assert view["strategy_label"] == "抽查待核實"
    assert view["status"] == "done" and view["note"] == "原完成記錄"


def test_inbox_plan_marks_legacy_unknown_freezable_as_waiting(env, tmp_path):
    from fx.inbox.plan import PlanManager

    d = env.imp("plan_unknown_review")
    env.run("plan_unknown_review")
    stt.update(d, state="freezable", review={"verdicts": [{"trade": "1", "verdict": "算不出來"}]})
    manager = PlanManager(env.flow, None, tmp_path / "plan.json", None, start_thread=False)
    plan = {"settings": {"auto_freeze": False},
            "items": [{"code": d.name, "status": "running", "note": ""}]}
    manager._sync(plan)
    assert plan["items"][0]["status"] == "waiting"
    assert plan["items"][0]["note"].startswith("抽查待核實：")
    assert "算不出來" in plan["items"][0]["note"]


def test_inbox_sync_leaves_completed_history_item_unchanged(env, tmp_path):
    from fx.inbox.plan import PlanManager

    d = env.imp("plan_done_unknown")
    env.run("plan_done_unknown")
    stt.update(d, state="freezable", review={"verdicts": [{"trade": "1", "verdict": "算不出來"}]})
    manager = PlanManager(env.flow, None, tmp_path / "plan.json", None, start_thread=False)
    item = {"code": d.name, "status": "done", "note": "歷史完成"}
    plan = {"settings": {"auto_freeze": False}, "items": [item]}
    manager._sync(plan)
    assert item["status"] == "done" and item["note"] == "歷史完成"


def test_inbox_window_counts_launch_in_quota_resume_tick(env, tmp_path):
    from fx.inbox.plan import PlanManager

    now = datetime(2026, 11, 11, 21, 0, 0, 500000, tzinfo=timezone.utc)
    stamp = now.isoformat(timespec="seconds")
    manager = PlanManager(env.flow, None, tmp_path / "plan.json", None, start_thread=False)
    plan = {"settings": {"window_limit": 1, "window_hours": 5}, "quota": {"last_resume": stamp},
            "starts": [(now - timedelta(minutes=1)).isoformat()]}
    assert manager.gate(plan, now) is None
    plan["starts"].append(stamp)
    assert manager.gate(plan, now)
    assert manager.gate(plan, now + timedelta(hours=5)) is None


@pytest.mark.parametrize("after_enqueue", [False, True])
def test_inbox_restart_preserves_launch_and_window(env, tmp_path, monkeypatch, after_enqueue):
    from fx.inbox.plan import PlanManager
    from fx.inbox.store import Store

    class ProcessStopped(BaseException):
        pass

    env.flow.shutdown(timeout=8)
    env.start_flow(workers=False)
    keys = ["doc-0123456789:I01", "doc-0123456789:I02"]
    store = Store(env.root / "_收件庫.json")
    path = tmp_path / "plan.json"
    now = datetime(2026, 11, 11, 21, 0, tzinfo=timezone.utc)

    def source(key):
        return {"text": f"# 策略 {key}\n\n快線上穿慢線做多。", "symbol": "EURUSD", "fingerprint": key}

    plan = PlanManager(env.flow, store, path, source, clock=lambda: now, start_thread=False)
    start = env.flow.start

    def stop(codes, **kwargs):
        if after_enqueue:
            assert start(codes, **kwargs)["results"][codes[0]]["ok"]
        raise ProcessStopped

    monkeypatch.setattr(env.flow, "start", stop)
    with pytest.raises(ProcessStopped):
        plan.create(keys, {"parallel": 2, "window_limit": 1, "auto_freeze": False})
    saved = json.loads(path.read_text())["active"]
    first = saved["items"][0]
    assert first["status"] == "running" and saved["starts"] == [first["started"]]
    assert saved["items"][1]["status"] == "pending"

    env.flow.shutdown()
    env.start_flow()
    plan = PlanManager(env.flow, store, path, source, clock=lambda: now + timedelta(seconds=10), start_thread=False)
    plan.tick()
    assert env.flow.wait_idle(15)
    plan.tick()
    assert plan.status()["plan"]["counts"] == {"done": 1, "pending": 1}
    assert plan.data["active"]["starts"] == [first["started"]]
    assert len(stt.list_dirs(env.root)) == 1


def test_plan_retry_survives_restart_and_waits_for_manual_and_quota_resume(env, tmp_path):
    from fx.inbox.plan import PlanManager
    from fx.inbox.store import Store

    path = tmp_path / "retry-plan.json"
    store = Store(env.root / "_收件庫.json")
    def source(key):
        return {"text": "快線上穿慢線做多。", "symbol": "EURUSD", "fingerprint": key}
    def load_plan():
        return PlanManager(env.flow, store, path, source, start_thread=False)

    env.plan({**OK, "sheet": [{"write": {SHEET: "sheet_bad"}}, *OK["sheet"]]})
    manager = load_plan()
    keys = ["doc-0123456789:I01", "doc-0123456789:I02"]
    manager.create(keys, {"parallel": 1, "auto_freeze": False, "window_limit": 2})
    assert env.flow.wait_idle(15)
    manager.pause()
    manager.tick()
    first = manager.status()["plan"]["items"][0]
    assert first["status_label"] == "等待重試" and not first["finished"]
    env.flow.shutdown(timeout=8)
    env.start_flow()
    manager = load_plan()
    manager.tick()
    assert manager.status()["plan"]["state"] == "paused" and len(env.calls("sheet")) == 1
    manager.resume()
    assert env.flow.wait_idle(15)
    assert stt.read(env.root / first["code"])["auto_retries"] == 0

    env.flow.pause("weekly limit")
    manager.tick()
    assert manager.status()["plan"]["quota"]["active"] and len(env.calls("sheet")) == 2
    env.flow.shutdown(timeout=8)
    env.start_flow()
    manager = load_plan()
    assert env.flow.paused
    manager.resume()
    assert env.flow.wait_idle(15)
    manager.tick()
    assert manager.status()["last"]["counts"] == {"done": 2}
    assert len(manager.data["history"][0]["starts"]) == 2 and len(env.calls("sheet")) == 3
    assert stt.read(env.root / first["code"])["auto_retries"] == 1


def test_import_can_retry_after_interrupted_initial_write(env, monkeypatch):
    write = stt.write

    def fail(directory, state):
        raise OSError("模擬流程狀態寫入失敗")

    monkeypatch.setattr(stt, "write", fail)
    with pytest.raises(OSError, match="寫入失敗"):
        env.imp("retry_import")
    assert not (env.root / "retry_import").exists()
    monkeypatch.setattr(stt, "write", write)
    assert stt.read(env.imp("retry_import"))["state"] == "imported"


# ── 核算腳本語法預檢：沙盒執行前只編譯，語法錯誤給一次修正機會 ─────────────
def _fake_codex(env, command_exit=0):
    codex_bin = env.bin.with_name("codex")
    codex_bin.write_text(f"""#!{sys.executable}
import json
import sys
sys.path.insert(0, {str(FIXTURES)!r})
import fake_claude

emit = fake_claude.emit
command_exit = {command_exit!r}
import re
code = re.search(r"策略代號 ([a-z][a-z0-9_]*)", sys.argv[-1]).group(1)
def codex_event(event):
    if event["type"] == "system":
        emit({{"type": "thread.started"}})
        if command_exit is not None:
            emit({{"type": "item.completed", "item": {{"type": "command_execution",
                  "command": f"cat 'strategies/{{code}}/來源/01-原始說明.md'", "exit_code": command_exit}}}})
    if event["type"] == "result":
        emit({{"type": "item.completed", "item": {{"type": "agent_message", "text": event["result"]}}}})
        emit({{"type": "turn.completed", "usage": event["usage"]}})

task = sys.argv[-1]
instructions = next(json.loads(arg.split("=", 1)[1]) for arg in sys.argv if arg.startswith("developer_instructions="))
sys.argv[1:] = ["-p", task, "--append-system-prompt", instructions]
fake_claude.emit = codex_event
sys.exit(fake_claude.main({str(env.scenario)!r}))
""", encoding="utf-8")
    codex_bin.chmod(0o755)
    env.cfg.codex_bin = str(codex_bin)


def _sample_sidecars(env, code):
    import hashlib
    import numpy as np
    sample = env.root / code / "抽查" / "抽查-v1-20261111-000000.md"
    sample.parent.mkdir(parents=True, exist_ok=True)
    np.savez(sample.with_suffix(".npz"), time=np.array([1], dtype=np.int64))
    npz_bytes = sample.with_suffix(".npz").read_bytes()
    sample.with_suffix(".json").write_text(json.dumps({
        "schema_version": 1, "format": "numpy.npz", "symbol": "EURUSD", "timeframe": "M1",
        "tuning_start": "2020-01-01", "end_exclusive": "2021-01-01", "warmup_start": "2019-12-01",
        "cutoff_exclusive": "2021-01-01", "rows_by_timeframe": {"M1": 1},
        "columns_by_timeframe": {"M1": ["time"]}, "sha256": hashlib.sha256(npz_bytes).hexdigest(),
        "size_bytes": len(npz_bytes),
    }), encoding="utf-8")


_GOOD_AUDIT = """import json
for trade in ('101', '102', '103'):
    print(json.dumps({'trade': trade, 'checks': [{'rule': 'E1', 'inputs': 'rows', 'calculation': 'sum', 'result': '3'}]}))
"""
# 第 3 行縮排錯：IndentationError，與 doc_053f_i01 同類
_BAD_AUDIT = "import json\nfor trade in ('101',):\n    x = 1\n      print(x)\n"


@pytest.mark.skipif(not sandbox.available(), reason="平台核算需要 macOS sandbox-exec")
@pytest.mark.parametrize("second", ["fixed", "still_bad"])
def test_calc_syntax_error_gets_one_correction_round(env, monkeypatch, second):
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    _fake_codex(env)
    env.flow.select_provider("codex")
    code = f"calcfix_{second}"
    env.imp(code)
    _sample_sidecars(env, code)
    FILES["audit_bad"] = _BAD_AUDIT
    FILES["audit_good"] = _GOOD_AUDIT
    bad = {"write": {"calc/audit.py": "audit_bad"}}
    env.plan({**OK, "review": [bad, {"write": {"calc/audit.py": "audit_good"}},
                               {"write": {"strategies/__CODE__/抽查/REPORT": "report_ok"}}]
              if second == "fixed" else [bad]})
    state = env.run(code)
    calls = env.calls("review")
    step = state["steps"][-1]
    evidence = env.tmp / "logs" / code / step["log"] / "calc-evidence"
    # 每次嘗試的腳本和編譯結果都留檔
    first = json.loads((evidence / "calc-syntax-attempt1.json").read_text(encoding="utf-8"))
    assert not first["compiled"] and "IndentationError" in first["error"] and "line 4" in first["error"]
    assert (evidence / "calc-audit-attempt1.py").read_text() == _BAD_AUDIT
    # 修正任務：同一個準備標記、帶回錯誤原文
    assert "__CALC_PREPARE__" in calls[1]["argv"][1] and "IndentationError" in calls[1]["argv"][1]
    assert "修正機會只有這一次" in calls[1]["argv"][1]
    if second == "fixed":
        assert state["state"] == "freezable", (state.get("state_note"), step)
        assert len(calls) == 3 and len(step["calls"]) == 3            # 修正那次也計入用量
        assert json.loads((evidence / "calc-syntax-attempt2.json").read_text(encoding="utf-8"))["compiled"]
        assert '"trade": "101"' in (evidence / "calc-stdout.txt").read_text()   # 修正後仍完整跑沙盒
        assert state["review"]["calculation"]["state"] == "ok"
    else:
        # 自動重試會重跑整個抽查一次；每一輪都只給一次修正，兩次都壞 ⟹ 失敗
        assert state["state"] == "review_failed" and "語法錯誤" in state["state_note"]
        assert state["review"]["calculation"]["state"] == "syntax_error"
        assert not (evidence / "calc-stdout.txt").exists()               # 沒進沙盒
        assert (evidence / "calc-audit-attempt2.py").read_text() == _BAD_AUDIT


def test_verify_timeout_rerun_note_leads_with_stage_timings():
    from fx.genflow.flow import _verify_rerun_note
    ver = {"outcome": "timeout", "stage_timings": {"completed": {"prepare": 0.2, "full_run_1": 2510.751},
                                                  "running": "full_run_2", "running_seconds": 1089.0},
           "text": "校驗逾時……"}
    note = _verify_rerun_note("上次交付的 strategy.py", ver, [], "校驗逾時\n" + "x\n" * 10000)
    assert note.startswith("上次交付的 strategy.py校驗逾時")
    assert "full_run_1 2510.8 秒" in note and "停在 full_run_2" in note and "執行速度要求" in note
    assert len(note) <= 6000
    plain = _verify_rerun_note("上次交付的 strategy.py", {"outcome": "completed"}, ["截斷測試：不一致"], "")
    assert plain == "上次交付的 strategy.py校驗沒有通過：\n- 截斷測試：不一致"


def test_impl_prompt_speed_rules_cover_all_timeframes():
    sp = prompts.system_prompt("impl")
    assert "所有判定週期都適用，不只 M1" in sp
    assert "一次完整三年回測要控制在約 4 分鐘（240 秒）以內" in sp
    assert "M1 約 0.2 毫秒" in sp and "M5 約 1 毫秒" in sp
    assert "禁止在每次判定裡用 pandas 的 `.iloc`" in sp and "O(n²)" in sp
    assert "`self.…`" in sp and "NumPy" in sp
    assert "不許為了提速去預先讀取或預算整段歷史" in sp            # 不偷看紀律不變
    # Codex 改寫寫實現的運行說明時，速度段原樣保留
    from fx.genflow import codex as cx
    instructions, _ = cx._platform_validation_prompts("impl", sp, prompts.task_impl("alpha", "2017-01-01", "2020-01-01"))
    assert "240 秒" in instructions and "python -m fx strategy" not in instructions


def test_impl_task_lists_every_static_check_name(monkeypatch):
    """寫實現的任務說明逐項列出 strategy.py 靜態檢查擋的名字；清單取自檢查器常量，檢查器加名字說明就跟著變。"""
    from fx.genflow import codex as cx
    from fx.stratgen import codecheck as cc
    task = prompts.task_impl("alpha", "2017-01-01", "2020-01-01")
    _, codex_task = cx._platform_validation_prompts("impl", prompts.system_prompt("impl"), task)
    groups = (cc.BANNED_NAMES, cc.FILE_ATTRS, cc.STRING_EVAL_ATTRS, cc.RANDOM_ATTRS, cc.INTROSPECTION_ATTRS,
              cc.CLOCK_CALL_ATTRS, cc.CTX_ATTRS, cc.ALLOWED_IMPORTS)
    for text in (task, codex_task):
        missing = [x for g in groups for x in sorted(g) if f"`{x}`" not in text]
        assert not missing, missing
        assert "`read_`" in text and "`numpy.random` 除外" in text and "以底線開頭" in text and "雙底線" in text
        assert "`__init__(self, **params)`" in text and "`super().__init__()`" in text
        for name in ("getattr", "hasattr", "setattr"):
            assert f"`{name}`" in text and name in cc.BANNED_NAMES
    sp = prompts.system_prompt("impl")
    assert "`__init__`" in sp and "`getattr`／`hasattr`／`setattr`" in sp and "白名單為" not in sp   # 清單不在文檔裡另抄
    # 兩個實際踩到的坑：輔助方法名 read_new、懶初始化用 getattr，檢查器確實都擋
    found = cc.check_code("class Strategy:\n    def on_bar(self, ctx):\n        getattr(self, 'x', None)\n        self.read_new()\n",
                          sheet_ids=set(), deleted_ids=set(), params=None)
    assert {f.check for f in found} >= {"C04", "C07"}
    monkeypatch.setattr(cc, "BANNED_NAMES", cc.BANNED_NAMES | {"zz_new_banned"})
    monkeypatch.setattr(cc, "FILE_ATTRS", cc.FILE_ATTRS | {"zz_new_file"})
    task = prompts.task_impl("alpha", "2017-01-01", "2020-01-01")
    assert "`zz_new_banned`" in task and "`zz_new_file`" in task


def test_sheet_prompts_explain_literal_lint_matching():
    from fx.stratgen.lint import vague_words
    sp = prompts.system_prompt("sheet")
    assert "逐字比對字串" in sp and "左側與右側各 N 根" in sp and "取兩者中的最大值／最小值" in sp
    assert "不要把含糊詞放進引號裡再解釋" in sp
    assert "- **參數 fast_period、E2**（2026-01-31）" in sp and "**E2、參數 fast_period**（" not in sp
    assert "這兩格不許加括號、出處標記、來源說明或備註" in sp
    for task in (prompts.task_sheet("alpha", "EURUSD", None, []), prompts.task_ruling("alpha", "r.md"),
                 prompts.task_ai_fill("alpha", "r.md", None, "2026-11-15")):
        assert all(w in task for w in vague_words())                    # 含糊詞表全文
        assert "左側與右側各 N 根" in task and "point" in task and "「類型」只填" in task
    tpl = prompts.TEMPLATE_DOC.read_text(encoding="utf-8")
    assert "13. **基本信息逐字填**" in tpl and "左側與右側各 N 根" in tpl
    assert "| 判定週期 | M15 |" in tpl                                   # 模板表格本身沒改


def test_ai_fill_record_example_in_system_prompt_passes_lint(tmp_path):
    """系統 prompt 給的補完記錄寫法，lint 不再警告「參數的補完記錄要以參數開頭」。"""
    import re as _re
    from fx.stratgen.lint import lint
    d = tmp_path / "alpha"
    (d / "來源").mkdir(parents=True)
    (d / "來源" / "a.md").write_text("x", encoding="utf-8")
    sheet = gu.base_sheet().replace("__CODE__", "alpha")
    pname = _re.search(r"^\| `?([a-z_]+)`? \|", sheet.split("## 參數表", 1)[1], _re.M).group(1)
    example = f"- **參數 {pname}、E1**（2026-01-31）補完內容。"
    assert "## AI 補完記錄\n\n" in sheet
    sheet = sheet.replace("## AI 補完記錄\n\n", "## AI 補完記錄\n\n" + example + "\n", 1)
    (d / "規則單.md").write_text(sheet, encoding="utf-8")
    msgs = [i.msg for i in lint(d).issues if i.check == "S15"]
    assert not any("要以「參數」開頭" in m for m in msgs), msgs
    (d / "規則單.md").write_text(sheet.replace(example, f"- **E1、參數 {pname}**（2026-01-31）補完內容。"), encoding="utf-8")
    assert any("要以「參數」開頭" in i.msg for i in lint(d).issues if i.check == "S15")


def test_cot_regenerable_task_resources_from_inbox_before_sheet(env, monkeypatch):
    """2026-11-22：早期導入、因 COT 跳過的任務，COT 已核實後重新生成：先經收件庫解析器補來源與授權綁定。"""
    env.flow.shutdown()
    flow = env.start_flow(workers=False)
    d = env.imp("old_cot")
    stt.update(d, state="skipped", state_note="引擎做不到，已跳過：需要 COT",
               origin={"kind": "收件庫", "key": "AAAAAAAAAAA:I01", "fingerprint": "f" * 64})
    monkeypatch.setattr(type(flow), "_cot_now_available", staticmethod(lambda st: st.get("state") in ("skipped", "error")))
    calls = []

    def resolver(ref):
        calls.append(ref)
        return {"text": "# 新來源\n\nCOT 條件已接入。\n", "fingerprint": "f" * 64, "cot_binding": {"b": 1},
                "path": "收件/x.md", "archive": None, "raw_sha256": "r", "normalized_sha256": "n", "version": 3}
    flow.inbox_source_resolver = resolver
    r = flow.start(["old_cot"])
    assert r["results"]["old_cot"] == {"ok": True, "step": "sheet"}
    st = stt.read(d)
    assert calls == [{"key": "AAAAAAAAAAA:I01", "fingerprint": "f" * 64}]
    assert st["source_capture"]["cot_binding"] == {"b": 1} and st["origin"]["cot_binding"] == {"b": 1}
    assert (d / stt.SOURCE_DIR / stt.ORIGINAL_NAME).read_text(encoding="utf-8").startswith("# 新來源")


def test_cot_regenerable_task_without_binding_is_refused(env, monkeypatch):
    env.flow.shutdown()
    flow = env.start_flow(workers=False)
    d = env.imp("old_cot2")
    stt.update(d, state="skipped", state_note="引擎做不到，已跳過：需要 COT",
               origin={"kind": "收件庫", "key": "BBBBBBBBBBB:I01", "fingerprint": "e" * 64})
    monkeypatch.setattr(type(flow), "_cot_now_available", staticmethod(lambda st: True))
    flow.inbox_source_resolver = lambda ref: {"text": "x", "fingerprint": "e" * 64, "cot_binding": None}
    r = flow.start(["old_cot2"])
    assert r["results"]["old_cot2"]["ok"] is False and "COT 授權綁定" in r["results"]["old_cot2"]["error"]
    assert stt.read(d)["state"] == "skipped"


def test_cot_binding_compare_survives_json_roundtrip_but_not_content_change():
    """2026-11-22：重算的綁定含 tuple，狀態檔讀回是 list；內容相同須視為相同，內容變了仍判不同。"""
    from fx.genflow.flow import _json_canon
    fresh = {"requirements": [{"fields": ("net", "change_net"), "id": "eur"}], "sha": "a"}
    stored = json.loads(json.dumps(fresh))
    assert fresh != stored and _json_canon(fresh) == _json_canon(stored)
    changed = json.loads(json.dumps(fresh)); changed["requirements"][0]["fields"] = ["net"]
    assert _json_canon(fresh) != _json_canon(changed)


# ── 2026-11-22：已核准 COT 綁定的收件任務放行（原件 / 規則單 / 任務說明）──────────
COT_TEXT = "# 策略\n\n使用 CFTC COT 持倉報告 作為過濾。\n"
BINDING = {"requirements": [{"id": "eur", "fields": ["net"]}]}


def _bound_flow(env, monkeypatch, *, bound=True, kind="inbox", extra=None, primary_text=COT_TEXT):
    """建一個收件封存任務；把收件解析鏈整條換掉，只留 _copy_safe_sources 的 COT 放行邏輯。"""
    import hashlib
    from fx.inbox import dependencies as dep, extract, packet, render, scan
    from fx.inbox.ingest import SourceArchive
    d = env.imp("cot_bound")
    src = d / stt.SOURCE_DIR
    (src / stt.ORIGINAL_NAME).write_text(primary_text, encoding="utf-8")
    if extra:
        (src / "02-補充.md").write_text(extra, encoding="utf-8")
    prim = (src / stt.ORIGINAL_NAME).read_bytes()
    binding = BINDING if bound else None
    raw = primary_text.encode("utf-8") if kind == "manual" else b"raw"       # 手動來源直接從封存原文重判
    stt.update(d, source_capture={
        "kind": kind, "key": "GRP:I01", "fingerprint": "fp", "archive": {"suffix": ".md", "filename": "a.md"},
        "raw_sha256": hashlib.sha256(raw).hexdigest(), "normalized_sha256": hashlib.sha256(b"T").hexdigest(),
        "prepared_size_bytes": len(prim), "prepared_sha256": hashlib.sha256(prim).hexdigest(),
        "cot_binding": binding, "version": 1})
    monkeypatch.setattr(SourceArchive, "verify", lambda self, receipt: raw)
    monkeypatch.setattr(extract, "extract_bytes", lambda raw, suffix: [])
    monkeypatch.setattr(extract, "blocks_to_text", lambda blocks: "T")
    monkeypatch.setattr(packet, "parse", lambda blocks: {"ideas": [{"id": "I01"}], "material": {}})
    monkeypatch.setattr(scan, "file_video_id", lambda p, parsed: ("GRP", None))
    monkeypatch.setattr(scan, "idea_fingerprint", lambda parsed, idea: "fp")
    monkeypatch.setattr(dep, "classify_idea", lambda idea, parsed: {"blocked": False, "cot_binding": binding})
    monkeypatch.setattr(render, "render_source", lambda *a, **k: primary_text)
    return d


def test_copy_safe_sources_stages_verified_cot_primary(env, monkeypatch):
    d = _bound_flow(env, monkeypatch)
    names, _ = env.flow._copy_safe_sources(d, env.tmp / "stage")
    assert stt.ORIGINAL_NAME in names and "CFTC" in (env.tmp / "stage" / stt.ORIGINAL_NAME).read_text(encoding="utf-8")


def test_copy_safe_sources_still_blocks_cot_in_other_source_file(env, monkeypatch):
    d = _bound_flow(env, monkeypatch, extra="補充：需要 COT 數據。\n")
    with pytest.raises(FlowError) as ei:
        env.flow._copy_safe_sources(d, env.tmp / "stage")
    assert "COT" in ei.value.message


@pytest.mark.parametrize("kind", ["inbox", "manual"])
def test_copy_safe_sources_blocks_cot_without_binding(env, monkeypatch, kind):
    d = _bound_flow(env, monkeypatch, bound=False, kind=kind)
    with pytest.raises(FlowError):
        env.flow._copy_safe_sources(d, env.tmp / "stage")


def _gate_reaches_prepare(env, monkeypatch, d):
    """_step_impl 通過來源與規則單 COT 閘門就會走到 _prepare；用哨兵異常標記「放行」，被擋則是 error 狀態。"""
    class Reached(Exception):
        pass

    def boom(*a, **k):
        raise Reached
    monkeypatch.setattr(env.flow, "_prepare", boom)
    monkeypatch.setattr(env.flow, "_copy_safe_sources", lambda *a, **k: (set(), []))
    try:
        env.flow._step_impl(d)
    except Reached:
        return True
    return False


@pytest.mark.parametrize("bound", [True, False])
def test_step_impl_sheet_cot_gate_follows_binding(env, monkeypatch, bound):
    d = env.imp("cot_sheet")
    (d / "規則單.md").write_text("# 規則單\n\n使用 CFTC COT 持倉報告 作為過濾。\n", encoding="utf-8")
    cap = {"kind": "inbox", "cot_binding": BINDING if bound else None}
    stt.update(d, source_capture=cap)
    assert _gate_reaches_prepare(env, monkeypatch, d) is bound
    if not bound:
        assert stt.read(d)["state"] == "error"


@pytest.mark.parametrize("bound", [True, False])
def test_role1_task_gets_cot_section_only_when_bound(env, monkeypatch, bound):
    d = env.imp("cot_role1")
    stt.update(d, source_capture={"kind": "inbox", "cot_binding": BINDING if bound else None})
    seen = {}

    class Stop(Exception):
        pass

    def fake_call(dd, role, step, task, base, ws, log_dir, allow, prof, **_):
        seen["task"] = task
        seen["file"] = (ws / "strategies" / d.name / "COT_REQUIREMENTS.json")
        seen["exists"] = seen["file"].is_file()
        seen["body"] = seen["file"].read_text(encoding="utf-8") if seen["exists"] else None
        raise Stop
    monkeypatch.setattr(env.flow, "_copy_safe_sources", lambda *a, **k: (set(), []))
    monkeypatch.setattr(env.flow, "_call", fake_call)
    with pytest.raises(Stop):
        env.flow._role1(d, "sheet", lambda srcs: "TASK")
    assert seen["exists"] is bound and ("## 已核准 COT 資料（本策略可用）" in seen["task"]) is bound
    if bound:
        assert json.loads(seen["body"]) == BINDING


@pytest.mark.parametrize("bound", [True, False])
def test_impl_workspace_gets_cot_reference_only_when_bound(env, monkeypatch, bound):
    """寫實現的工作目錄：有核准 COT 契約才放契約、COT 接口說明和最小流程狀態（讓工作目錄裡的 lint/verify 認得綁定）。"""
    from fx.stratgen.lint import has_cot_binding
    d = env.imp("cot_impl_ws")
    (d / "規則單.md").write_text("# 規則單\n\n快線上穿慢線做多。\n", encoding="utf-8")
    cap = {"kind": "inbox", "key": "GRP:I01", "cot_binding": BINDING if bound else None}
    stt.update(d, source_capture=cap, origin={"cot_binding": BINDING if bound else None, "note": "不外流"},
               review={"secret": "不外流"})
    seen = {}

    class Stop(Exception):
        pass

    def fake_call(dd, role, step, task, base, ws, log_dir, allow, prof, **_):
        wd = ws / "strategies" / d.name
        seen.update(task=task, doc=(ws / "docs" / "策略生成" / "COT接口.md").is_file(),
                    req=(wd / "COT_REQUIREMENTS.json").is_file(), bound=has_cot_binding(wd),
                    state=stt.read(wd))
        raise Stop
    monkeypatch.setattr(env.flow, "_copy_safe_sources", lambda *a, **k: (set(), []))
    monkeypatch.setattr(env.flow, "_call", fake_call)
    with pytest.raises(Stop):
        env.flow._step_impl(d)
    assert seen["doc"] is bound and seen["req"] is bound and seen["bound"] is bound
    assert ("ctx.cot" in seen["task"] and "COT接口.md" in seen["task"]) is bound
    if bound:
        assert seen["state"] == {"source_capture": cap, "origin": {"cot_binding": BINDING}}
    else:
        assert seen["state"] is None


def test_proc_tools_verify_passes_cot_evidence_through(tmp_path, monkeypatch):
    """校驗只帶回 COT 證據摘要（原文留在 校驗記錄.json，不撐大流程狀態）；非 COT 策略不加這個鍵。"""
    from fx.genflow.tools import ProcTools
    d = tmp_path / "s1"
    d.mkdir()
    tools = ProcTools(use_sandbox=False)
    for evidence in ({"schema": "fx-cot-use-v1", "decision_count": 3}, None):
        rec = {"passed": True, "n_trades": 1, "checks": [], **({"cot_evidence": evidence} if evidence else {})}
        (d / "校驗記錄.json").write_text(json.dumps(rec), encoding="utf-8")
        monkeypatch.setattr(tools, "_run", lambda *a, **k: (0, "已寫 校驗記錄.json", "completed"))
        ver = tools.verify(d, "2017-01-01", "2020-01-01")
        assert ver["passed"]
        if evidence:
            from fx.genflow.tools import _evidence_sha
            assert ver["cot_evidence_sha256"] == _evidence_sha(evidence) and "cot_evidence" not in ver
        else:
            assert "cot_evidence_sha256" not in ver


def test_tool_profile_reads_cot_cache_outside_data(tmp_path, monkeypatch):
    from fx.genflow import sandbox
    cot = tmp_path / "elsewhere" / "cot"
    cot.mkdir(parents=True)
    monkeypatch.setenv("FX_COT_DATA_DIR", str(cot))
    assert str(cot) in sandbox.tool_profile(tmp_path / "w", with_data=True)
    assert str(cot) not in sandbox.tool_profile(tmp_path / "w", with_data=False)


@pytest.mark.parametrize("tamper", [False, True])
def test_review_reads_cot_evidence_from_verify_record(env, monkeypatch, tamper):
    """抽查從 校驗記錄.json 讀 COT 證據並核對流程狀態裡的摘要；校驗後被改過的記錄不認。"""
    from fx.data import cot_context
    from fx.genflow.tools import _evidence_sha
    d = env.imp("rv_cot")
    evidence = {"schema": "fx-cot-use-v1", "decision_count": 3}
    (d / "校驗記錄.json").write_text(json.dumps({"passed": True, "cot_evidence": evidence}), encoding="utf-8")
    stt.update(d, source_capture={"kind": "inbox", "cot_binding": BINDING},
               verify={"passed": True, "cot_evidence_sha256": _evidence_sha(evidence)})
    if tamper:
        (d / "校驗記錄.json").write_text(json.dumps({"passed": True, "cot_evidence": {**evidence, "decision_count": 9}}),
                                         encoding="utf-8")
    seen = []
    monkeypatch.setattr(cot_context, "validate_cot_evidence", lambda ev, b, require_actions: seen.append(ev) or False)
    assert env.flow._step_review(d) is None
    assert seen == [None if tamper else evidence]
    assert (stt.read(d) or {}).get("state") == "impl_failed"


def test_copy_safe_sources_allows_cot_in_ruling_file_when_bound(env, monkeypatch):
    """已核實 COT 綁定的任務：平台寫的 裁定-*.md 提到 COT 不擋；未綁定時照擋。"""
    for bound in (True, False):
        d = _bound_flow(env, monkeypatch, bound=bound)
        (d / stt.SOURCE_DIR / "裁定-20261122-190359.md").write_text("需要 COT 數據：使用 CFTC COT 持倉報告 作為過濾", encoding="utf-8")
        if bound:
            env.flow._copy_safe_sources(d, env.tmp / "stage-ok")
        else:
            with pytest.raises(FlowError):
                env.flow._copy_safe_sources(d, env.tmp / "stage-no")
        import shutil; shutil.rmtree(d)


def test_queue_auto_resumes_after_parsed_quota_reset(env, monkeypatch):
    """2026-11-23：沒有轉換計劃時，額度暫停過了重置時刻要自己恢復；解析不出重置時刻則不自動恢復。"""
    from datetime import datetime, timedelta, timezone
    f = env.flow
    f.pause("額度用盡或被限流，可稍後重試：You've hit your 5-hour limit · resets 1:30pm (Asia/Singapore)")
    assert f.paused and f._auto_resume_at is not None
    with f._cv:
        f._auto_resume_at = datetime.now(timezone.utc) + timedelta(hours=1)
        f._maybe_auto_resume()
    assert f.paused                                          # 還沒到重置時刻
    with f._cv:
        f._auto_resume_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        f._maybe_auto_resume()
    assert not f.paused and f._auto_resume_at is None
    f.pause("額度用盡，原因不明")
    assert f.paused and f._auto_resume_at is None
    with f._cv:
        f._maybe_auto_resume()
    assert f.paused
    f.resume_queue()


BOOK_RULE = "進場必須用 Level 2 委託簿確認最佳買價的掛單量。"


def _data_gap_result(quote=BOOK_RULE, **fields):
    result = {"status": "data_gap", "data_kind": "order_book", "source_file": stt.ORIGINAL_NAME,
              "source_quote": quote, "required_for": "用最佳買價的掛單量判定入場",
              "no_equivalent_reason": "報價 K 線和來源 volume 均沒有各價位掛單量", **fields}
    return "```結論JSON\n" + json.dumps(result, ensure_ascii=False) + "\n```"


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize(("mode", "expected"), [("ai", "skipped"), ("manual", "engine_gap")])
def test_source_bound_data_gap_stops_before_code_or_verification(env, provider, mode, expected):
    if provider == "codex":
        _fake_codex(env)
        env.flow.select_provider(provider)
    env.plan({"sheet": [{"result": _data_gap_result()}]})
    d = env.imp("data_gap", BOOK_RULE, ruling_mode=mode, auto_retry=True, auto_freeze=True)
    st = env.run(d.name)
    assert st["state"] == expected, st.get("state_note")
    assert st["data_gap"]["source_quote"] == BOOK_RULE and len(st["data_gap"]["staged_sha256"]) == 64
    assert [c["role"] for c in env.calls()] == ["sheet"]
    assert env.tools.calls == [] and not (d / "strategy.py").exists()
    assert not env.flow.start([d.name])["results"][d.name]["ok"]


@pytest.mark.parametrize(("source", "quote", "kind"), [
    ("入場不使用 Level 2 委託簿。", "入場不使用 Level 2 委託簿。", "order_book"),
    ("可選：入場時參考 Level 2 委託簿。", "入場時參考 Level 2 委託簿。", "order_book"),
    ("舉例：進場必須用 Level 2 委託簿。", "進場必須用 Level 2 委託簿。", "order_book"),
    ("## 範例\n進場必須用 Level 2 委託簿。", "進場必須用 Level 2 委託簿。", "order_book"),
    ("# 說明\n用收盤價突破入場。\n## 第三方 AI 的建議\n" + BOOK_RULE, BOOK_RULE, "order_book"),
    ("入場使用本品種每根 K 線提供的 volume。", "入場使用本品種每根 K 線提供的 volume。", "centralized_volume"),
    ("每筆風險必須是 2%。", "每筆風險必須是 2%。", "order_book"),
    (BOOK_RULE + "\nLevels 可選；Level 2 委託簿也可用收盤價代替。", BOOK_RULE, "order_book"),
    (BOOK_RULE, "進場必須用未在原文中的現貨交易所委託簿。", "order_book"),
    ("需確認入場用 EURUSD 收盤價。", "需確認入場用 EURUSD 收盤價。", "cross_symbol_prices"),
    ("入場用本品種的 RSI。", "入場用本品種的 RSI。", "external_indicator"),
    ("入場使用標準 OHLC 規則。圖例展示 Level 2 委託簿。", "入場使用標準 OHLC 規則。圖例展示 Level 2 委託簿。", "order_book"),
    (BOOK_RULE, BOOK_RULE, "cot"),
])
def test_data_gap_requires_authored_core_condition_and_unavailable_input(env, source, quote, kind):
    env.plan({"sheet": [{"result": _data_gap_result(quote, data_kind=kind)}]})
    d = env.imp("unclear_gap", source, ruling_mode="ai", auto_retry=True)
    st = env.run(d.name)
    assert st["state"] == "engine_gap" and not st.get("data_gap"), st.get("state_note")
    assert len(env.calls()) == 1 and env.tools.calls == []


@pytest.mark.parametrize("read_options", [{"read": False}, {"read_error": True}])
def test_claude_unread_or_denied_source_cannot_skip_or_publish_sheet(env, read_options):
    env.plan({"sheet": [{**read_options, "write": {SHEET: "sheet_ok"}, "result": _data_gap_result()}]})
    d = env.imp("unread_source", BOOK_RULE, ruling_mode="ai")
    st = env.run(d.name)
    assert st["state"] == "error" and st["steps"][-1]["failure_kind"] == "tool_blocked"
    assert not (d / "規則單.md").exists() and env.tools.calls == []


def test_gap_quoted_from_model_modified_source_is_not_a_permanent_skip(env):
    env.plan({"sheet": [{"write": {"strategies/__CODE__/來源/01-原始說明.md": "evil"},
                          "result": _data_gap_result()}]})
    d = env.imp("changed_source", BOOK_RULE, ruling_mode="ai")
    st = env.run(d.name)
    assert st["state"] == "engine_gap" and not st.get("data_gap")
    assert (d / "來源" / stt.ORIGINAL_NAME).read_text() == BOOK_RULE


def test_manual_api_can_clarify_an_early_gap_before_the_first_sheet(server, env):
    env.plan({**OK, "sheet": [{"result": _data_gap_result()}], "ruling": [{"write": {SHEET: "sheet_ok"}}]})
    d = env.imp("clarify_data", BOOK_RULE, ruling_mode="manual")
    token = {"X-FX-Token": "T0KEN"}
    assert _req(server, "POST", "/api/gen/start", {"codes": [d.name]}, token)[0] == 200
    assert env.flow.wait_idle(15) and stt.read(d)["state"] == "engine_gap"
    assert not (d / "規則單.md").exists() and not env.calls("impl")
    status, info = _req(server, "POST", f"/api/gen/{d.name}/ruling",
                        {"supplement": "作者更新交易規則：取消委託簿條件，以收盤價突破入場。"}, token)
    assert status == 200, info
    assert env.flow.wait_idle(30)
    assert stt.read(d)["state"] == "freezable" and [a["role"] for a in env.calls()] == ["sheet", "ruling", "impl", "review"]
    assert "建立第一份規則單" in env.calls("ruling")[0]["argv"][env.calls("ruling")[0]["argv"].index("-p") + 1]


@pytest.mark.parametrize(("amount", "count"), [(None, 0), (1, 3)])
def test_legacy_sizing_evidence_cannot_freeze_or_sample_until_manual_verification(env, amount, count):
    d = env.imp("sizing_gate", ruling_mode="ai", auto_freeze=True, auto_retry=True)
    sheet = gu.base_sheet().replace("__CODE__", d.name).replace("| 代號 |", "| 校驗基礎倉位 | risk_pct=2 |\n| 代號 |", 1)
    (d / "規則單.md").write_text(sheet)
    old_verify = {"passed": True, "n_trades": count}
    if amount is not None:
        old_verify["verification_sizing"] = {"mode": "risk", "risk_pct": amount}
    review = {"skipped": True} if count == 0 else {"verdicts": [{"trade": "1", "verdict": "符合"}]}
    stt.update(d, state="freezable", verify=old_verify, review=review)
    (d / "校驗記錄.json").write_text(json.dumps(old_verify))
    assert not env.flow.detail(d.name)["actions"]["freeze"]
    with pytest.raises(FlowError, match="校驗"):
        env.flow.request_freeze(d.name)
    assert env.flow._step_review(d) is None
    st = stt.read(d)
    assert st["steps"][-1]["failure_kind"] == "verification_sizing"
    assert st["state"] == "impl_blocked" and not env.flow.can_auto_retry(st)
    assert not env.calls() and env.tools.calls == []


def test_restart_leaves_legacy_zero_trade_with_mismatched_sizing_untouched(env):
    d = env.imp("legacy_sizing_zero", auto_freeze=True)
    (d / "規則單.md").write_text(gu.base_sheet().replace("__CODE__", d.name).replace(
        "| 代號 |", "| 校驗基礎倉位 | risk_pct=2 |\n| 代號 |", 1))
    stt.update(d, state="zero_trades", verify={"passed": True, "n_trades": 0})
    before = (d / stt.STATE_NAME).read_bytes()
    env.flow.shutdown()
    env.start_flow()
    assert env.flow.wait_idle(3)
    assert (d / stt.STATE_NAME).read_bytes() == before and env.calls() == [] and env.tools.calls == []


@pytest.mark.parametrize("n", [0, 12])
def test_old_approval_does_not_match_a_new_sizing_receipt(n):
    review = {"skipped": True} if n == 0 else {"verdicts": [{"trade": "1", "verdict": "符合"}]}
    sizing = {"mode": "risk", "risk_pct": 2.0}
    st = {"review": review, "verify": {"passed": True, "n_trades": n, "verification_sizing": sizing}}
    assert stt.review_freeze_issue(st)
    review["verification_sizing"] = sizing
    assert not stt.review_freeze_issue(st)


@pytest.mark.parametrize(("symbol", "quote", "other"), [
    ("EURUSD", "入場前必須確認 EUR/USD 的收盤價。", False),
    ("EURUSD", "入場前必須確認 eur-usd 的收盤價。", False),
    ("XAUUSD", "入場前必須確認 XAU / USD 的報價。", False),
    ("EURUSD", "入場需要比較 EUR/USD 與 GBP/USD 的同步收盤價。", True),
    ("XAUUSD", "入場需要比較 XAU-USD 與美元指數的收盤價。", True),
    ("EURUSD", "跨品種分析可作背景，入場只使用 EUR/USD。", False),
    ("EURUSD", "EUR/USD 或 GBP/USD 任選一個品種，均在該品種收盤突破時入場。", False),
    ("EURUSD", "例如在 GBP/USD 入場也採用同一規則。", False),
    ("EURUSD", "Before entry, confirm a breakout on either EUR/USD or GBP/USD.", False),
    ("EURUSD", "入場需要比較 GBP/USD 與 EUR/USD 的同步收盤價。舉例說明見下一節。", True),
])
def test_cross_symbol_gap_requires_a_distinct_instrument(env, symbol, quote, other):
    env.plan({"sheet": [{"result": _data_gap_result(
        quote, data_kind="cross_symbol_prices", required_for="入場前核對第二資產價格",
        no_equivalent_reason="本品種行情無法重建另一個資產的收盤價")} ]})
    d = env.imp("cross_symbol", quote, ruling_mode="ai", symbol=symbol)
    st = env.run(d.name)
    assert st["state"] == ("skipped" if other else "engine_gap") and not env.calls("impl")


@pytest.mark.parametrize(("source", "is_gap"), [
    ("經濟日曆可用來討論新聞，但進場不必靠經濟日曆。", False),
    ("經濟日曆由研究員日後決定是否需要，與目前交易無關。", False),
    ("經濟日曆列出的重大數據公布前 30 分鐘不得入場。", True),
])
def test_news_discussion_and_mandatory_pre_event_blackout(env, source, is_gap):
    env.plan({"sheet": [{"result": _data_gap_result(source, data_kind="macro_events",
        required_for="判定公布前的禁入時窗", no_equivalent_reason="K 線沒有事件日程和公佈時間")} ]})
    d = env.imp("news_calendar", source, ruling_mode="ai")
    st = env.run(d.name)
    assert st["state"] == ("skipped" if is_gap else "engine_gap")


def test_clarification_overrides_an_earlier_data_requirement(env):
    env.plan({"sheet": [{"result": _data_gap_result()}]})
    d = env.imp("superseded_gap", BOOK_RULE, ruling_mode="ai")
    qs.write_ruling(d, "# 用戶裁定（UTC）\n\n## 用戶補充說明\n\n> 取消 Level 2 委託簿條件，進場僅看收盤價。\n")
    st = env.run(d.name)
    assert st["state"] == "engine_gap" and not st.get("data_gap") and env.tools.calls == []


@pytest.mark.parametrize("sample_pct", [1.0, 2.0])
def test_sample_and_review_are_bound_to_strategy_verification_sizing(env, sample_pct):
    d = env.imp("bound_review", auto_freeze=True, auto_retry=True)
    (d / "規則單.md").write_text(gu.base_sheet().replace("__CODE__", d.name).replace(
        "| 代號 |", "| 校驗基礎倉位 | risk_pct=2 |\n| 代號 |", 1))
    sizing = {"mode": "risk", "risk_pct": 2.0}
    ver = {"passed": True, "n_trades": 3, "verification_sizing": sizing}
    stt.update(d, state="review_failed", verify=ver)
    (d / "校驗記錄.json").write_text(json.dumps(ver))
    sample = env.tools.sample(d, 3, env.cfg.verify_start, env.cfg.verify_end)
    _write_sample_evidence_bundle(sample)
    manifest = sample.with_suffix(".json")
    contents = json.loads(manifest.read_text())
    contents["platform_context"] = {"verification_sizing": {"mode": "risk", "risk_pct": sample_pct}}
    manifest.write_text(json.dumps(contents))
    env.tools.calls.clear()
    st = env.run(d.name)
    if sample_pct == 2.0:
        assert st["state"] == "frozen" and st["review"]["verification_sizing"] == sizing
        assert len(env.calls("review")) == 1 and env.tools.calls[-1][0] == "freeze"
    else:
        assert st["state"] == "impl_blocked" and st["steps"][-1]["failure_kind"] == "verification_sizing"
        assert not env.calls() and [c[0] for c in env.tools.calls] == ["sample"]


def test_proc_tools_exposes_active_sizing_from_disk_receipt(tmp_path, monkeypatch):
    from fx.genflow.tools import ProcTools
    tools = ProcTools(use_sandbox=False)
    monkeypatch.setattr(tools, "_run", lambda *args, **kwargs: (0, "已寫 校驗記錄.json", "completed"))
    sizing = {"mode": "fixed", "lots": 0.1}
    (tmp_path / "校驗記錄.json").write_text(json.dumps({"passed": True, "n_trades": 0,
                                                      "verification_sizing": sizing}))
    assert tools.verify(tmp_path, "2017-01-01", "2020-01-01")["verification_sizing"] == sizing


@pytest.mark.parametrize("reason", ["不知道", "已有等價資料，可以完全替代，沒有缺口"])
def test_data_gap_needs_a_consistent_reason_no_equivalent_exists(env, reason):
    env.plan({"sheet": [{"result": _data_gap_result(no_equivalent_reason=reason)}]})
    d = env.imp("no_equivalence", BOOK_RULE, ruling_mode="ai")
    st = env.run(d.name)
    assert st["state"] == "engine_gap" and not st.get("data_gap") and env.tools.calls == []


@pytest.mark.parametrize(("verify", "with_code", "eligible"), [
    ({"passed": True, "n_trades": 0, "range": ["2018-01-01", "2019-01-01"]}, True, True),
    ({"passed": True, "n_trades": 0, "range": ["2018-01-01", "2019-01-01"]}, False, False),
    ({"passed": True, "n_trades": 0}, True, False),
    ({"passed": True, "n_trades": 0, "range": ["2019-01-01", "2018-01-01"]}, True, False),
    ({"passed": False, "n_trades": 0, "range": ["2018-01-01", "2019-01-01"]}, True, False),
    ({"passed": True, "n_trades": 1, "range": ["2018-01-01", "2019-01-01"]}, True, False),
    ({"passed": True, "n_trades": False, "range": ["2018-01-01", "2019-01-01"]}, True, False),
    ({"passed": True, "n_trades": 0, "range": ["2018-01-01", "2019-01-01"],
      "verification_sizing": {"mode": "risk", "risk_pct": 2.0}}, True, False),
])
def test_legacy_zero_trade_sizing_link_needs_usable_verified_original_period(env, verify, with_code, eligible, monkeypatch):
    d = env.imp("zero_sizing_review", auto_freeze=True, auto_retry=True)
    (d / "規則單.md").write_text(gu.base_sheet().replace("__CODE__", d.name).replace(
        "| 代號 |", "| 校驗基礎倉位 | risk_pct=2 |\n| 代號 |", 1))
    if with_code:
        (d / "strategy.py").write_text(gu.demo_code())
    stt.update(d, state="zero_trades", verify=verify, last_step="review")
    (d / "校驗記錄.json").write_text(json.dumps(verify))
    before = (d / stt.STATE_NAME).read_bytes()
    row, = env.flow.list()["tasks"]
    detail = env.flow.detail(d.name)
    assert row["sizing_review_candidate"] is eligible
    assert detail["sizing_review_candidate"] is eligible
    assert bool(detail["sizing_review"]) is eligible
    assert detail["state"] == "zero_trades" and not detail["actions"]["freeze"]
    assert (d / stt.STATE_NAME).read_bytes() == before and not env.calls() and not env.tools.calls
    if eligible:
        review = detail["sizing_review"]
        assert review["range"] == verify["range"] and len(review["revision"]) == 64
        with pytest.raises(FlowError):
            env.flow.rerun(d.name, "verify")
        new_receipt = {**verify, "verification_sizing": {"mode": "risk", "risk_pct": 2.0}}
        def updated_receipt(directory, start, end):
            env.tools.calls.append(("verify", directory.name, start, end))
            (directory / "校驗記錄.json").write_text(json.dumps(new_receipt))
            return new_receipt
        monkeypatch.setattr(env.tools, "verify", updated_receipt)
        assert env.flow.rerun(d.name, "verify", review_revision=review["revision"])["ok"]
        assert env.flow.wait_idle(10) and ("verify", d.name, *verify["range"]) in env.tools.calls
        assert stt.read(d)["state"] == "frozen" and not env.calls()
    else:
        with pytest.raises(FlowError):
            env.flow.rerun(d.name, "verify", review_revision="0" * 64)


# ── 控制台准入閘門：排空期間不開始新的生成步驟（2026-12-09）──────────
def _until(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_closed_gate_keeps_generation_queued_until_released(env, tmp_path):
    from fx.operations.admission import AdmissionGate
    from fx.web.server import _admission_open

    gate = AdmissionGate(tmp_path / "ops")
    env.flow.set_admission_check(lambda: _admission_open(gate))
    token = "q" * 32
    gate.close(token, timeout=1)
    d = env.imp("alpha")
    assert env.flow.start(["alpha"])["results"]["alpha"]["ok"]
    time.sleep(1.5)
    st = stt.read(d)
    assert not env.calls()                                   # no AI call started
    assert st["state"] == "queued" and st["queued_step"] == "sheet"
    assert env.flow.list()["queue"]["queued"] == ["alpha"]
    gate.release(token)                                      # no explicit wake: the worker retries on its own
    assert _until(lambda: (stt.read(d) or {}).get("state") == "freezable")
    assert [c["role"] for c in env.calls()] == ["sheet", "impl", "review"]


def test_closed_gate_holds_next_step_of_a_running_chain(env):
    allowed = threading.Event()
    asked = []

    def check():                         # open for the first step, then closed until released
        asked.append(1)
        return len(asked) == 1 or allowed.is_set()

    env.flow.set_admission_check(check)
    d = env.imp("alpha")
    assert env.flow.start(["alpha"])["results"]["alpha"]["ok"]
    assert _until(lambda: (stt.read(d) or {}).get("queued_step") == "impl")
    time.sleep(0.5)
    st = stt.read(d)
    assert [c["role"] for c in env.calls()] == ["sheet"]
    assert st["state"] == "queued" and st["resume_state"] == "interrupted" and st["last_step"] == "impl"
    assert env.flow.list()["queue"]["queued"] == ["alpha"] and not env.flow.list()["queue"]["running"]
    allowed.set()
    env.flow.admission_released()
    assert _until(lambda: (stt.read(d) or {}).get("state") == "freezable")
    assert [c["role"] for c in env.calls()] == ["sheet", "impl", "review"]
