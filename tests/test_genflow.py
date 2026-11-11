"""策略生成編排：用假的 claude 可執行文件驅動整個狀態機（不聯網、不調模型、不讀真實數據）。"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fx.data import config
from fx.genflow import prompts, questions as qs, sandbox, state as stt
from fx.genflow.flow import Flow, FlowError, GenConfig
from fx.genflow.tools import lint_summary

import genflow_util as gu

FIXTURES = Path(__file__).parent / "fixtures"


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
        p.write_text("# 抽查：示例\n\n成交 1、2、3\n", encoding="utf-8")
        return p

    def freeze(self, d):
        self.calls.append(("freeze", d.name))
        (d / "凍結.json").write_text("{}", encoding="utf-8")
        return {"version": 1, "date": "2026-11-11"}


FILES = {"sheet_ok": gu.base_sheet(), "sheet_q": gu.sheet_with(gu.QUESTIONS), "sheet_gap": gu.sheet_with(gu.QUESTIONS + gu.GAP),
         "sheet_bad": gu.bad_sheet(), "sheet_ruled": gu.ruled_sheet(), "code_ok": gu.demo_code(),
         "report_ok": gu.report(["符合", "符合", "算不出來"]), "report_bad": gu.report(["符合", "不符合"]),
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
        c = dict(claude_bin=str(self.bin), max_parallel=2, timeout_minutes=1, log_dir=str(tmp / "logs"),
                 os_sandbox=sandbox.available(), git_commit=True, model="opus", effort="medium")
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


# ── 正常全流程 ─────────────────────────────────────────
def test_full_flow_and_claude_arguments(env):
    d = env.imp("alpha")
    st = env.run("alpha")
    assert st["state"] == "freezable", st
    assert [s["step"] for s in st["steps"]] == ["sheet", "impl", "review"]
    assert all(s["outcome"] == "ok" and s["seconds"] is not None for s in st["steps"])
    assert st["steps"][0]["usage"] == {"input_tokens": 10, "output_tokens": 20} and st["steps"][0]["cost_usd"] == 0.01
    assert (d / "規則單.md").is_file() and (d / "strategy.py").is_file()
    assert st["review"]["verdicts"][2]["verdict"] == "算不出來" and (d / "抽查" / st["review"]["report"]).is_file()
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
        assert any(x.startswith("Read(//") and "外匯交易系統" in x for x in s["permissions"]["deny"])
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


def test_auto_freeze_option(env):
    env.flow.import_items([{"filename": "b.md", "text": "思路", "code": "beta", "auto_freeze": True}])
    st = env.run("beta")
    assert st["state"] == "frozen" and [s["step"] for s in st["steps"]] == ["sheet", "impl", "review", "freeze"]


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
    assert st["state"] == "zero_trades" and "截斷測試：第 2 個截斷點不同" in env.calls("impl")[1]["argv"][1]
    row = env.flow.list()["tasks"][0]
    assert row["zero_trades"] and row["actions"]["start"] == "review"
    st = env.run("eta")              # 仍可繼續：沒有成交可抽查 ⟹ 跳過 AI，可凍結
    assert st["state"] == "freezable" and env.calls("review") == [] and st["review"]["skipped"]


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


def test_quota_text_detection():
    from fx.genflow.claude import QUOTA_RE
    for t in ("Claude AI usage limit reached|1762900000", "API Error: 429 rate_limit_error", "You've hit your limit · resets 3pm"):
        assert QUOTA_RE.search(t)
    assert not QUOTA_RE.search("寫完了，規則單有 5 條規則")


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
import subprocess
tryit("exec", lambda: subprocess.run(["/bin/echo", "hi"], check=True))
""")
    shim = sandbox.write_shim(tmp_path / "bin", sandbox.calc_profile(ws), isolated=True)
    out = subprocess.run([str(shim), "calc/t.py"], cwd=ws, capture_output=True, text=True, timeout=60).stdout
    assert "numpy 3" in out
    for name in ("fx", "secret", "repo", "write_outside", "net", "exec"):
        assert f"BLOCKED {name}" in out, out
    assert "ALLOWED write_calc" in out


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
                      symbols=config.symbols(), registry={}, strategies_dir=env.root, gen=env.flow, token="T0KEN")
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
