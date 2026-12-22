"""後台控制台接口：總覽、數據、質量統計、策略庫、系統、開發階段文件，以及前端渲染的安全性。

全部用臨時目錄裡的合成數據與合成策略，不讀真實 data/、runs/，不寫真實使用記錄。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pandas as pd
import pytest
import yaml

from conftest import random_walk_m1
from fx.data import config, derived, store
from fx.stratgen.sheet import file_sha256, sheet_sha256
from fx.web import console as con
from fx.web.api import ApiError, App
from fx.web.server import STATIC_DIR, make_server

from screen_util import make_strategy

SEGS = {"tune": ["2015-01-01", "2023-12-20"], "validate": ["2023-12-20", "2024-01-01"], "holdout": ["2024-01-01", None]}
TOKEN = "T0KEN-console"


class FakeGen:
    """只給 list() 的假隊列：不碰任何策略目錄。"""

    provider = "claude"

    class cfg:
        model, effort, max_parallel, timeout_minutes = "opus", "medium", 2, 45
        upload_max_kb, upload_max_files = 200, 20

    def __init__(self, tasks=(), paused=False):
        self.tasks, self.paused = list(tasks), paused

    def list(self):
        return {"tasks": self.tasks, "queue": {"paused": self.paused, "reason": "額度用盡" if self.paused else "",
                                               "max_parallel": 2, "queued": [], "running": {}}}


def _task(code, state, label, questions=0, required=0, updated="2026-11-11T10:00:00+00:00"):
    return {"code": code, "name": code, "symbol": "EURUSD", "state": state, "state_label": label, "updated": updated,
            "questions": questions, "required": required}


def _screen_record(d: Path, *, passed: bool, stopped_at=None, version=1):
    gates = {"1": {"id": 1, "name": "筆數", "status": "pass"},
             "2": {"id": 2, "name": "基準為正", "status": "pass" if passed else "fail"},
             "3": {"id": 3, "status": "pass" if passed else "unchecked"},
             "4": {"id": 4, "status": "pass" if passed else "unchecked"},
             "5": {"id": 5, "name": "驗證段", "status": "pass" if passed else "unchecked", "n_trades": 99,
                   "expectancy_pips": 1.0}}
    rec = {"code": d.name, "version": version, "sheet_sha256": sheet_sha256(d / "規則單.md"),
           "code_sha256": file_sha256(d / "strategy.py"), "passed": passed, "stopped_at": stopped_at,
           "screened_at": "2026-11-11T09:00:00+00:00", "gates": gates}
    (d / "篩選記錄.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("console")
    data_dir = root / "data"
    store.merge_write(data_dir, "EURUSD", random_walk_m1(start="2023-12-11", days=28, seed=5))
    derived.build(data_dir, "EURUSD", log=lambda *a: None)
    sroot = root / "strategies"
    sroot.mkdir()
    # 只有規則單
    d = make_strategy(sroot, "only_sheet", frozen=False)
    (d / "strategy.py").unlink()
    # 有實現未凍結
    make_strategy(sroot, "draft", frozen=False)
    # 已凍結未篩選
    make_strategy(sroot, "fresh")
    # 被門 2 淘汰
    _screen_record(make_strategy(sroot, "loser"), passed=False, stopped_at=2)
    # 篩選通過
    _screen_record(make_strategy(sroot, "winner"), passed=True)
    # 與凍結版本不一致（凍結後改了 strategy.py）
    d = make_strategy(sroot, "changed")
    _screen_record(d, passed=False, stopped_at=2)
    with open(d / "strategy.py", "a", encoding="utf-8") as f:
        f.write("# 凍結後改過\n")
    # 加載失敗
    d = make_strategy(sroot, "broken", frozen=False)
    (d / "strategy.py").write_text("def oops(:\n", encoding="utf-8")
    # 生成流程中的（等裁定）
    d = make_strategy(sroot, "genning", frozen=False)
    (d / "strategy.py").unlink()
    (d / "流程狀態.json").write_text(json.dumps({"code": "genning", "state": "awaiting_ruling",
                                                 "updated": "2026-11-11T11:00:00+00:00"}), encoding="utf-8")
    # 抽查報告（內容是不可信文本）
    (sroot / "fresh" / "抽查").mkdir()
    (sroot / "fresh" / "抽查" / "抽查-v1-20261111-000000.md").write_text("# 抽查\n<script>alert(1)</script>\n", encoding="utf-8")
    (sroot / "secret.md").write_text("不該被讀到", encoding="utf-8")

    logs = root / "logs"
    logs.mkdir()
    (logs / "holdout.log").write_text("# 保留段使用記錄\n2026-01-01T00:00:00+00:00\tma_cross\tEURUSD\tM15\t2024-01-01\t2024-02-01\n",
                                      encoding="utf-8")
    (logs / "validation.log").write_text("# 驗證段使用記錄\n", encoding="utf-8")
    tpl = root / "模板.md"
    tpl.write_text("# 模板\n\n## 引擎統一行為\n\n1. 第一條\n2. **第二條**\n\n---\n\n## 基本信息\n不要這段\n", encoding="utf-8")
    road = root / "roadmap.yaml"
    shutil.copy(config.ROOT / "config" / "roadmap.yaml", road)
    app = App(runs_dir=root / "runs", data_dir=data_dir, segments=SEGS, symbols={"EURUSD": config.symbol("EURUSD")},
              registry={}, load_errors={"broken": "broken：strategy.py 第 1 行語法錯誤：invalid syntax"},
              strategies_dir=sroot)
    gen = FakeGen([_task("genning", "awaiting_ruling", "等裁定（3 題，其中必答 1）", 3, 1),
                   _task("other", "running", "寫實現中"), _task("bad", "impl_failed", "實現未通過"),
                   _task("ok", "freezable", "可凍結")], paused=True)
    c = con.Console(app, gen=gen, roadmap_path=road, holdout_log=logs / "holdout.log",
                    validation_log=logs / "validation.log", template_path=tpl, cache_dir=root / "cache",
                    settings={"quality": {"gap_minutes": 30}, "gen": {"claude_bin": "definitely-not-a-real-claude-bin"},
                              "oanda": {"base_url": "https://x", "api_key": "abc123"}},
                    git_root=root)
    return {"root": root, "data": data_dir, "sroot": sroot, "app": app, "c": c, "road": road, "gen": gen}


# ── 開發階段文件 ─────────────────────────────────────────
def test_real_roadmap_file_is_valid():
    obj = yaml.safe_load((config.ROOT / "config" / "roadmap.yaml").read_text(encoding="utf-8"))
    assert con.validate_roadmap(obj) == []
    out = con.load_roadmap(config.ROOT / "config" / "roadmap.yaml")
    assert [s["stage"] for s in out["stages"]] == list(range(1, 10)) and out["errors"] == []
    assert {s["status"] for s in out["stages"]} <= set(con.ROADMAP_STATUS)


@pytest.mark.parametrize("mutate, needle", [
    (lambda o: o["stages"][2].update(status="half"), "status"),
    (lambda o: o["stages"].pop(), "9 個階段"),
    (lambda o: o["stages"][0].update(stage=2), "按順序"),
    (lambda o: o["stages"][1].pop("name"), "name"),
    (lambda o: o["stages"][1].update(note=""), "note"),
    (lambda o: o["stages"][1].update(date="11/10"), "date"),
    (lambda o: o["stages"][1].update(owner="x"), "不認識"),
])
def test_roadmap_validation_catches(mutate, needle):
    obj = yaml.safe_load((config.ROOT / "config" / "roadmap.yaml").read_text(encoding="utf-8"))
    mutate(obj)
    errs = con.validate_roadmap(obj)
    assert errs and any(needle in e for e in errs)


def test_roadmap_missing_or_broken(tmp_path):
    assert con.load_roadmap(tmp_path / "nope.yaml")["errors"]
    (tmp_path / "bad.yaml").write_text("stages: [1, 2", encoding="utf-8")
    assert con.load_roadmap(tmp_path / "bad.yaml")["errors"]
    assert con.validate_roadmap({"x": 1}) == ["頂層要有 stages 列表"]


# ── 使用記錄 ─────────────────────────────────────────────
def test_usage_logs(site, tmp_path):
    h = con.read_usage_log(site["root"] / "logs" / "holdout.log", con.HOLDOUT_COLS)
    assert h["count"] == 1 and h["last"]["strategy"] == "ma_cross" and h["last"]["end"] == "2024-02-01"
    v = con.read_usage_log(site["root"] / "logs" / "validation.log", con.VALIDATION_COLS)
    assert v["exists"] and v["count"] == 0 and v["last"] is None
    m = con.read_usage_log(tmp_path / "none.log", con.HOLDOUT_COLS)
    assert m == {"file": "none.log", "exists": False, "count": 0, "rows": [], "last": None}


def test_console_never_writes_real_usage_logs(site):
    """控制台只讀使用記錄：跑一遍所有接口後，真的使用記錄一個字節都沒變。"""
    real = [config.ROOT / "holdout_usage.log", config.ROOT / "validation_usage.log"]
    before = [p.read_bytes() if p.exists() else None for p in real]
    c = site["c"]
    for fn in (c.overview, c.data, c.strategies, c.system, c.status, c.quality_status):
        fn()
    assert [p.read_bytes() if p.exists() else None for p in real] == before


# ── 數據 ─────────────────────────────────────────────────
def test_data_inventory(site):
    st, d = site["c"].data()
    assert st == 200 and d["segments"]["holdout"] == ["2024-01-01", None]
    m1 = d["inventory"]["EURUSD"]["M1"]
    df = store.read_m1(site["data"], "EURUSD")
    assert m1["rows"] == len(df) and m1["years"] == [2023, 2024] and m1["files"] == 2
    assert pd.Timestamp(m1["first"]) == df["time"].min() and pd.Timestamp(m1["last"]) == df["time"].max()
    assert sum(m1["segments"].values()) == len(df)
    assert m1["segments"]["holdout"] == int((df["time"] >= pd.Timestamp("2024-01-01", tz="UTC")).sum())
    assert m1["sources"] == {"archive": len(df)}
    h1 = d["inventory"]["EURUSD"]["H1"]
    assert h1["rows"] > 0 and h1["years"] == [2023, 2024]
    assert all("python -m fx" in x["cmd"] for x in d["commands"])


def test_quality_job_reads_only_and_caches(site):
    c = site["c"]
    files = sorted(site["data"].rglob("*.parquet"))
    digest = {f: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}
    st, q = c.quality_status()
    assert q["state"] == "idle" and q["result"] is None and q["computed_at"] is None
    st, q = c.quality_trigger()
    assert st == 202 and q["state"] == "running"
    c.quality.wait(60)
    st, q = c.quality_status()
    assert q["state"] == "idle" and q["error"] is None and q["computed_at"] and not q["stale"]
    r = q["result"]["symbols"]["EURUSD"]
    assert set(r["years"]) == {"2023", "2024"} and {"tune", "validate", "holdout"} <= set(r["segments"])
    seg = r["segments"]
    df = store.read_m1(site["data"], "EURUSD")
    assert sum(s["rows"] for s in seg.values()) == len(df)
    assert seg["holdout"]["spread_median_pips"] > 0 and "gaps" in seg["holdout"] and seg["holdout"]["anomalies"] == 0
    assert (site["root"] / "cache" / "data_quality.json").is_file()
    assert {f: hashlib.sha256(f.read_bytes()).hexdigest() for f in files} == digest       # 數據沒被改
    # 文件變了 ⟹ 標成舊的
    f = store.m1_dir(site["data"], "EURUSD") / "2024.parquet"
    import os
    s0 = f.stat()
    os.utime(f, (s0.st_atime, s0.st_mtime + 100))
    assert c.quality_status()[1]["stale"] is True
    os.utime(f, (s0.st_atime, s0.st_mtime))


# ── 策略庫 ───────────────────────────────────────────────
def test_strategy_lifecycle(site):
    st, d = site["c"].strategies()
    rows = {r["code"]: r for r in d["strategies"]}
    want = {"only_sheet": "sheet_only", "draft": "unfrozen", "fresh": "frozen", "loser": "eliminated",
            "winner": "passed", "changed": "mismatch", "broken": "load_error", "genning": "sheet_only"}
    assert {k: rows[k]["lifecycle"] for k in want} == want
    assert rows["loser"]["lifecycle_label"] == "停在門 2"
    assert rows["broken"]["load_error"].startswith("broken")
    assert rows["changed"]["freeze"]["status"] == "mismatch" and rows["changed"]["screen"]["state"] == "stale"
    assert rows["genning"]["gen"]["state"] == "awaiting_ruling"
    assert rows["only_sheet"]["has_code"] is False and rows["only_sheet"]["lint"] is not None
    assert isinstance(rows["draft"]["lint"]["n_errors"], int) and rows["draft"]["name"].startswith("測試優勢策略")
    assert rows["broken"]["lint"]["ok"] is False
    counts = {x["key"]: x["n"] for x in d["lifecycle"]}
    assert counts["sheet_only"] == 2 and counts["mismatch"] == 1 and counts["load_error"] == 1
    assert sum(counts.values()) == len(rows)
    json.dumps(d, allow_nan=False)


def test_frozen_verification_command_replays_original_range(site):
    from fx.stratgen.freeze import deps_sha256
    path = site["c"].app.strategies_dir / "fresh" / "凍結.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    span = {"start": "2017-01-01T00:00:00+00:00", "end": "2020-01-01T00:00:00+00:00"}
    record["current"].update(deps=deps_sha256(), data_range=span)
    path.write_text(json.dumps(record), encoding="utf-8")
    _, detail = site["c"].strategy_detail("fresh")
    assert detail["freeze"]["simulation_unverified"]
    cmd = next(x["cmd"] for x in detail["commands"] if "strategy verify" in x["cmd"])
    assert cmd.endswith(f" --start {span['start']} --end {span['end']}")
    for bad in ("2020-01-01 && echo invalid", None, "2016-01-01", "2016-01-01T00:00:00Z"):
        commands = con._commands("fresh", verify_range={**span, "end": bad})
        assert next(x["cmd"] for x in commands if "strategy verify" in x["cmd"]) == "python -m fx strategy verify fresh"


def test_strategy_detail(site):
    st, d = site["c"].strategy_detail("fresh")
    assert st == 200 and d["sheet"].startswith("# 測試優勢策略") and d["params"]
    assert {p["name"] for p in d["params"]} >= {"entry_hour", "stop_pips"}
    assert d["freeze_history"][0]["version"] == 1
    assert d["samples"] == [{"name": "抽查-v1-20261111-000000.md", "size": d["samples"][0]["size"], "mtime": d["samples"][0]["mtime"]}]
    assert any("strategy verify fresh" in x["cmd"] for x in d["commands"])
    _, w = site["c"].strategy_detail("winner")
    g5 = next(g for g in w["screen_record"]["gates"] if g["id"] == 5)
    assert set(g5) == {"id", "name", "status"}                         # 不帶驗證段的數字
    _, lo = site["c"].strategy_detail("loser")
    assert [g["status"] for g in lo["screen_record"]["gates"]] == ["pass", "fail", "unchecked", "unchecked", "unchecked"]
    st, r = site["c"].sample_report("fresh", "抽查-v1-20261111-000000.md")
    assert "<script>" in r["text"]                                      # 原樣給文本，前端只當文本渲染


def test_catalog_keeps_archived_verdict_separate_from_current_eligibility(site, tmp_path):
    from test_screen_legacy_review import archive

    directory = make_strategy(tmp_path / "strategies", "archived_example")
    _screen_record(directory, passed=True)
    path = directory / "篩選記錄.json"
    original = json.loads(path.read_bytes())
    archive(tmp_path, {directory.name: original})
    path.unlink()
    row = site["c"]._row(directory, {}, None)
    assert row["lifecycle"] == "historical"
    assert row["screen"]["archived"]["passed"] is True
    assert row["screen"]["state"] == "none" and not row["screen"]["passed"]
    archive(tmp_path, {directory.name: {**original, "code_sha256": "0" * 64}})
    assert site["c"]._row(directory, {}, None)["screen"]["archived"] is None


@pytest.mark.parametrize("stage", ["pending_cohort", "redundant", "batch_cancelled"])
def test_strategy_library_distinguishes_v2_cohort_outcomes(site, tmp_path, stage):
    directory = make_strategy(tmp_path / "strategies", "cohort_example")
    _screen_record(directory, passed=False)
    path = directory / "篩選記錄.json"
    record = json.loads(path.read_bytes())
    record.update(ruleset_id="two_round_v2", cohort={"status": stage},
                  gates={"A1": {"status": "pass"}, "A4": {"status": stage, "unused_metrics": [1]}})
    path.write_text(json.dumps(record), encoding="utf-8")
    detail = site["c"]._read_strategy(directory, {}, detail=True)
    assert detail["lifecycle"] == stage and detail["screen"]["state"] == "current"
    assert [g["id"] for g in detail["screen_record"]["gates"]] == ["A1", "A4"]
    assert detail["screen_record"]["gates"][1] == {"id": "A4", "name": None, "status": stage}


@pytest.mark.parametrize("raw", [None, True, False])
def test_strategy_detail_screen_record_keeps_undecided_passed_as_none(site, tmp_path, raw):
    directory = make_strategy(tmp_path / "strategies", "undecided_example")
    _screen_record(directory, passed=False)
    path = directory / "篩選記錄.json"
    record = json.loads(path.read_bytes())
    record["passed"] = raw
    path.write_text(json.dumps(record), encoding="utf-8")
    detail = site["c"]._read_strategy(directory, {}, detail=True)
    assert detail["screen_record"]["passed"] is raw
    assert detail["screen"]["passed"] is bool(raw)


def test_strategy_detail_reports_generation_freeze_and_verification_engines_separately(site, tmp_path):
    from fx.stratgen import freeze
    from fx.stratgen.engine_stamp import stamp_generated_source

    directory = make_strategy(tmp_path / "strategies", "engine_example")
    code = directory / "strategy.py"
    assert site["c"]._read_strategy(directory, {}, detail=True)["engines"]["generation"] is None
    code.write_bytes(stamp_generated_source(code.read_bytes(), "a" * 64))
    path = directory / freeze.FREEZE_NAME
    frozen = json.loads(path.read_bytes())
    frozen["current"]["deps"] = {"combined": "b" * 64}
    path.write_text(json.dumps(frozen), encoding="utf-8")
    (directory / freeze.VERIFY_NAME).write_text(json.dumps({"deps": {"combined": "c" * 64}}), encoding="utf-8")
    detail = site["c"]._read_strategy(directory, {}, detail=True)
    assert detail["engines"] == {"generation": "a" * 64, "frozen": "b" * 64, "verified": "c" * 64}
    assert detail["verify"]["current"] is False and detail["freeze"]["status"] == "mismatch"
    (directory / freeze.VERIFY_NAME).write_text(json.dumps({"deps": "unknown"}), encoding="utf-8")
    assert site["c"]._read_strategy(directory, {}, detail=True)["engines"]["verified"] is None


@pytest.mark.parametrize("code", ["../strategies", "ABC", "", "a" * 60, "x/y", "nonexist", None])
def test_strategy_detail_bad_codes(site, code):
    with pytest.raises(ApiError) as e:
        site["c"].strategy_detail(code)
    assert e.value.status in (400, 404)


@pytest.mark.parametrize("name", ["../規則單.md", "../../secret.md", ".hidden.md", "a/b.md", "抽查.txt", "..", "x" * 200 + ".md",
                                  "nope.md"])
def test_sample_report_traversal(site, name):
    with pytest.raises(ApiError) as e:
        site["c"].sample_report("fresh", name)
    assert e.value.status in (400, 404)


# ── 總覽 ─────────────────────────────────────────────────
def test_overview(site):
    st, o = site["c"].overview()
    assert st == 200
    assert [s["stage"] for s in o["roadmap"]["stages"]] == list(range(1, 10))
    assert o["data"]["EURUSD"]["rows"] > 0 and o["data"]["EURUSD"]["last_age_seconds"] > 0
    assert o["strategies"]["total"] == 8
    g = o["gen"]
    assert (g["running"], g["awaiting"], g["awaiting_questions"], g["awaiting_required"], g["failed"], g["paused"]) == (1, 1, 3, 1, 1, True)
    texts = [a["text"] for a in o["attention"]]
    assert texts[0] == "生成隊列已暫停" and o["attention"][0]["level"] == "fault"
    assert "1 個策略等你裁定" in texts and "1 個策略可以凍結" in texts
    assert "策略 changed 與凍結版本不一致" in texts and "策略 broken 加載失敗" in texts
    assert "保留段已動用 1 次" in texts
    levels = [a["level"] for a in o["attention"]]
    assert levels == sorted(levels, key=["fault", "warn", "info"].index)
    assert o["usage"]["holdout"]["count"] == 1 and o["usage"]["validation"]["count"] == 0
    assert o["recent"]["gen"][0]["code"] == "genning"
    assert o["recent"]["screens"] and all(x["screened_at"] for x in o["recent"]["screens"])
    assert all({"version", "ruleset_id", "gates"} <= set(row) for row in o["recent"]["screens"])
    assert all(row["gates"] is None or isinstance(row["gates"], dict) for row in o["recent"]["screens"])
    json.dumps(o, allow_nan=False)


def test_status_matches_full_flow_summary_and_overview_keeps_recent_names(site, tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fx.genflow import flow, questions
    from genflow_util import QUESTIONS, sheet_with

    gen = flow.Flow(tmp_path / "gen", cfg=flow.GenConfig(max_parallel=3), tools=object(),
                    log_root=tmp_path / "logs", start_workers=False)
    gen.paused, gen.pause_reason = True, "測試暫停"
    console = site["c"]
    monkeypatch.setattr(console, "gen", gen)
    sheet = sheet_with(QUESTIONS).replace("均線交叉（示例）", "規則單裡的名稱")
    for code, state, day in (("named", "awaiting_ruling", 5), ("replaced", "awaiting_ruling", 5),
                             ("ok", "freezable", 4), ("bad", "freezable", 3),
                             ("running", "running", 2), ("queued", "queued", 1)):
        directory = gen.root / code
        directory.mkdir(parents=True)
        task = {"state": state, "title": code, "updated": f"2026-11-{day:02}T00:00:00Z"}
        if code == "ok":
            task["review"] = {"verdicts": [{"verdict": "符合"}]}
        if state == "awaiting_ruling":
            (directory / "規則單.md").write_text(sheet, encoding="utf-8")
        (directory / "流程狀態.json").write_text(json.dumps(task), encoding="utf-8")

    replacements = {"replaced": {"by": "named"}}
    superseded = Mock(side_effect=lambda: dict(replacements))
    monkeypatch.setattr(flow, "superseded", superseded)

    full = console.gen_summary()
    tasks = full.pop("tasks")
    assert superseded.call_count == 1
    assert full == {"enabled": True, "total": 6, "running": 1, "queued": 1, "awaiting": 1,
                    "awaiting_questions": 2, "awaiting_required": 1, "needs_you": 1, "freezable": 1,
                    "failed": 1, "frozen": 0, "paused": True, "pause_reason": "測試暫停", "max_parallel": 3,
                    "by_state": {"review_failed": 1, "awaiting_ruling": 1, "freezable": 1,
                                 "queued": 1, "superseded": 1, "running": 1}}
    overview = console.overview()[1]
    assert superseded.call_count == 2 and overview["gen"] == full
    recent = overview["recent"]["gen"]
    assert [row["code"] for row in recent] == ["named", "replaced", "ok", "bad", "running"]
    expected = sorted(tasks, key=lambda row: row["updated"], reverse=True)[:5]
    assert recent == [{key: row[key] for key in ("code", "name", "state", "state_label", "updated")} for row in expected]
    assert recent[0]["name"] == "規則單裡的名稱"

    monkeypatch.setattr(gen, "list", lambda: pytest.fail("status constructed full task rows"))
    opened = Mock(wraps=questions.open_questions)
    monkeypatch.setattr(questions, "open_questions", opened)
    assert console.status()[1]["gen"] == full
    opened.assert_called_once_with(gen.root / "named")
    replacements.clear()
    second = console.status()[1]["gen"]
    assert second["awaiting"] == 2 and second["awaiting_questions"] == 4 and second["awaiting_required"] == 2
    assert superseded.call_count == 4


def test_overview_roadmap_error_is_attention(site, tmp_path):
    bad = tmp_path / "r.yaml"
    bad.write_text("stages: []\n", encoding="utf-8")
    c = con.Console(site["app"], gen=None, roadmap_path=bad, holdout_log=tmp_path / "h", validation_log=tmp_path / "v",
                    template_path=tmp_path / "t", cache_dir=tmp_path / "c", settings={}, git_root=tmp_path)
    _, o = c.overview()
    assert any(a["text"] == "開發階段文件格式不對" for a in o["attention"]) and o["gen"] == {"enabled": False}


# ── 系統 ─────────────────────────────────────────────────
def test_system(site):
    st, s = site["c"].system()
    assert st == 200
    assert s["settings"]["oanda"]["api_key"] == "（已隱去）" and s["settings"]["oanda"]["base_url"] == "https://x"
    assert s["service"]["claude"]["found"] is False
    assert s["engine_rules"].startswith("1. 第一條") and "基本信息" not in s["engine_rules"]
    assert s["usage"]["holdout"]["count"] == 1
    assert s["git"] == {"available": False}                      # 臨時目錄不是 git 倉庫
    assert s["gen_effective"]["max_parallel"] == 2


def test_git_info_reads_local_repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    g = ["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(g + ["init", "-q"], check=True)
    (r / "a.txt").write_text("1")
    subprocess.run(g + ["add", "a.txt"], check=True)
    subprocess.run(g + ["commit", "-q", "-m", "第一次"], check=True)
    (r / "a.txt").write_text("2")
    (r / "新 文件.txt").write_text("x")
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path, segments=SEGS, symbols={}, registry={}, strategies_dir=tmp_path)
    c = con.Console(app, roadmap_path=tmp_path / "r", holdout_log=tmp_path / "h", validation_log=tmp_path / "v",
                    template_path=tmp_path / "t", cache_dir=tmp_path / "c", settings={}, git_root=r)
    gi = c.git_info()
    assert gi["available"] and gi["subject"] == "第一次" and gi["dirty"] and gi["n_changed"] == 2
    assert {x["path"] for x in gi["changed"]} == {"a.txt", "新 文件.txt"}
    assert gi["upstream"] is None and gi["ahead"] is None


def test_redact():
    out = con.redact({"a": {"api_key": "x", "token": "y", "keys": [1], "password": None, "name": "z"}, "b": [{"secret": "s"}]})
    assert out == {"a": {"api_key": "（已隱去）", "token": "（已隱去）", "keys": [1], "password": None, "name": "z"},
                   "b": [{"secret": "（已隱去）"}]}


# ── HTTP ─────────────────────────────────────────────────
@pytest.fixture(scope="module")
def srv(site):
    root = site["root"]
    s = make_server(0, runs_dir=root / "runs", data_dir=site["data"], segments=SEGS, symbols=site["app"].symbols,
                    registry={}, strategies_dir=site["sroot"], gen=site["gen"], token=TOKEN,
                    console_opts={"roadmap_path": site["road"], "holdout_log": root / "logs" / "holdout.log",
                                  "validation_log": root / "logs" / "validation.log", "template_path": root / "模板.md",
                                  "cache_dir": root / "cache_http", "settings": {}, "git_root": root})
    th = threading.Thread(target=s.serve_forever, daemon=True)
    th.start()
    yield s
    s.shutdown()
    s.jobs.shutdown()
    s.server_close()


def _req(srv, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    h = {"Host": f"127.0.0.1:{srv.server_address[1]}", **(headers or {})}
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def test_http_strategy_preview_cold_then_complete(srv):
    with srv.console._lock:
        srv.console._lint_cache.clear()
    status, body = _req(srv, "GET", "/api/strategies?view=preview")
    assert status == 200 and json.loads(body)["lint_pending"]
    status, body = _req(srv, "GET", "/api/strategies")
    full = json.loads(body)
    assert status == 200 and "lint_pending" not in full
    assert all(row["lint"] is not None for row in full["strategies"])
    status, body = _req(srv, "GET", "/api/strategies?view=preview")
    assert status == 200 and json.loads(body) == full


@pytest.mark.parametrize("path", ["/api/strategies", "/api/strategies/fresh"])
def test_http_complete_strategy_read_reports_retry_during_continuous_changes(srv, monkeypatch, path):
    signature = srv.console._lint_signature
    calls = 0

    def changing(directory):
        nonlocal calls
        key = signature(directory)
        if directory.name == "fresh":
            calls += 1
            return key, calls
        return key

    monkeypatch.setattr(srv.console, "_lint_signature", changing)
    status, body = _req(srv, "GET", path)
    # 只有變動中的那一行標記稍後重試；整頁照常回 200（審查 #9）。
    assert status == 200 and calls == 4
    out = json.loads(body)
    row = out if path.endswith("/fresh") else next(r for r in out["strategies"] if r["code"] == "fresh")
    assert row["unstable"] is True and row["lint_pending"] is True and row["lint"] is None
    assert "重試" in row["unstable_note"]
    if path.endswith("/fresh"):
        assert row["freeze_eligibility"]["eligible"] is False
    else:
        assert out["lint_pending"] is True
        assert all(not r.get("unstable") for r in out["strategies"] if r["code"] != "fresh")


@pytest.mark.parametrize("path", ["/api/status", "/api/overview", "/api/data", "/api/data/quality", "/api/system",
                                  "/api/strategies", "/api/strategies/fresh",
                                  "/api/strategies/fresh/samples/%E6%8A%BD%E6%9F%A5-v1-20261111-000000.md"])
def test_http_console_routes(srv, path):
    st, b = _req(srv, "GET", path)
    assert st == 200, b
    json.loads(b)


@pytest.mark.parametrize("path", ["/api/strategies/..%2F..%2Fetc", "/api/strategies/../config", "/api/strategies/Fresh",
                                  "/api/strategies/fresh/samples/..%2F%E8%A6%8F%E5%89%87%E5%96%AE.md",
                                  "/api/strategies/fresh/samples/..", "/api/strategies/fresh/samples/%2E%2E%2Fstrategy.py",
                                  "/api/strategies/fresh/samples/x/y.md", "/api/strategies/fresh/../../secret.md"])
def test_http_console_traversal(srv, path):
    st, b = _req(srv, "GET", path)
    assert st in (400, 404)
    assert "不該被讀到".encode() not in b and b"DEFAULTS" not in b and b"import" not in b


def test_http_shadow_worker_controls(srv, tmp_path, monkeypatch):
    from fx.data import config
    from fx.shadow.journal import Journal

    monkeypatch.setenv("FX_SHADOW_DIR", str(tmp_path))
    worker = {"host": "192.0.2.10", "user": "shadow", "identity_file": str(tmp_path / "private"),
              "known_hosts_file": str(tmp_path / "known"), "enabled": True}
    monkeypatch.setattr(config, "settings", lambda: {"shadow": {"workers": {"win": worker}}})
    monkeypatch.setattr(srv.shadow_workers, "list", lambda hosts: [{"id": "win", "state": "ready"}])
    Journal(tmp_path / "test-pipeline").create({"id": "test-pipeline"}, b"")
    payload = json.dumps({"pipeline": "test-pipeline", "worker": "win", "expected_worker": None})
    headers = {"Content-Type": "application/json"}
    assert _req(srv, "POST", "/api/shadow/assign", payload, headers)[0] == 403
    assert _req(srv, "POST", "/api/shadow/deploy", '{"worker":"win"}', headers)[0] == 403
    headers["X-FX-Token"] = TOKEN
    deployments = []
    monkeypatch.setattr(srv.shadow_workers, "install", lambda host, settings: deployments.append(host.id))
    assert _req(srv, "POST", "/api/shadow/deploy", '{"worker":"missing"}', headers)[0] == 400
    assert _req(srv, "POST", "/api/shadow/deploy", '{"worker":"win"}', headers)[0] == 202
    assert deployments == ["win"]
    assert _req(srv, "POST", "/api/shadow/assign", payload, headers)[0] == 200
    status, raw = _req(srv, "GET", "/api/shadow/workers")
    assert status == 200 and json.loads(raw)["assignments"] == {"test-pipeline": "win"}
    assert b"identity_file" not in raw and b"known_hosts_file" not in raw
    restore = '{"pipeline":"test-pipeline","worker":null,"expected_worker":"win"}'
    assert _req(srv, "POST", "/api/shadow/assign", restore, headers)[0] == 200
    assert json.loads(_req(srv, "GET", "/api/shadow/workers")[1])["assignments"] == {}


def test_http_quality_trigger_needs_token(srv):
    j = {"Content-Type": "application/json"}
    st, _ = _req(srv, "POST", "/api/data/quality", b"{}", j)
    assert st == 403
    st, _ = _req(srv, "POST", "/api/data/quality", b"{}", {**j, "X-FX-Token": "wrong"})
    assert st == 403
    st, _ = _req(srv, "POST", "/api/data/quality", b"{}", {"Content-Type": "text/plain", "X-FX-Token": TOKEN})
    assert st == 415
    st, _ = _req(srv, "POST", "/api/data/quality", b"{}", {**j, "X-FX-Token": TOKEN, "Host": "evil.example"})
    assert st == 403
    st, b = _req(srv, "POST", "/api/data/quality", b"{}", {**j, "X-FX-Token": TOKEN})
    assert st == 202 and json.loads(b)["state"] in ("running", "idle")
    srv.console.quality.wait(60)
    st, b = _req(srv, "GET", "/api/data/quality")
    assert json.loads(b)["result"]["symbols"]["EURUSD"]["segments"]


@pytest.mark.parametrize("path", ["/api/overview", "/api/strategies", "/api/system", "/api/strategies/fresh"])
def test_http_console_read_only(srv, path):
    st, _ = _req(srv, "POST", path, b"{}", {"Content-Type": "application/json", "X-FX-Token": TOKEN})
    assert st == 405


def test_http_console_host_guard(srv):
    st, _ = _req(srv, "GET", "/api/overview", headers={"Host": "evil.example:8801"})
    assert st == 403


def test_http_operations_facade_uses_single_shared_snapshot_and_batch_manager(srv):
    class BatchStub:
        def listing(self):
            return {"batches": [{"id": "main:01", "state": "running", "completed": 0, "total": 2}]}

        def detail(self, batch_id):
            return {"id": batch_id, "state": "running", "session_generation": 4, "row_id": "r1", "version": "v1"}

        def control(self, batch_id, action, body):
            return {"ok": True, "message": action, "batch": {"id": batch_id, **body}}

    calls = []
    srv.batch_manager = BatchStub()
    srv.operations_snapshot = lambda: (calls.append("snapshot") or {
        "services": [], "overall": {"state": "ready"}, "dependencies": {},
        "cot_report": {"poll": {"state": "success", "last_attempt_utc": "2026-11-20T00:00:00Z",
                                 "last_success_utc": "2026-11-19T23:59:00Z"}},
        "pull": {"state": "idle", "steps": []}})
    srv.operations_pull = lambda **kwargs: (calls.append(kwargs) or {"accepted": True, "state": "running"})

    status, raw = _req(srv, "GET", "/api/operations")
    assert status == 200
    payload = json.loads(raw)
    assert payload["overall"]["state"] == "ready"
    assert payload["cot_report"]["poll"]["last_attempt_utc"] == "2026-11-20T00:00:00Z"
    assert payload["cot_report"]["poll"]["last_success_utc"] == "2026-11-19T23:59:00Z"
    assert payload["batches"]["batches"][0]["id"] == "main:01"
    assert calls == ["snapshot"]  # no loopback/self-recursive manager reads

    status, raw = _req(srv, "GET", "/api/batches/main:01")
    assert status == 200 and json.loads(raw)["session_generation"] == 4
    status, _ = _req(srv, "GET", "/api/batches")
    assert status == 200
    body = json.dumps({"plan_id": "p1", "round": "first", "session_generation": 4, "row_id": "r1",
                       "version": "v1", "request_id": "facade-pause"})
    headers = {"Content-Type": "application/json", "X-FX-Token": TOKEN}
    status, raw = _req(srv, "POST", "/api/batches/main:01/pause", body, headers)
    assert status == 202 and json.loads(raw)["ok"]
    assert json.loads(raw)["batch"]["plan_id"] == "p1"

    assert _req(srv, "POST", "/api/batches/main:01/cancel", body,
                {"Content-Type": "application/json"})[0] == 403
    assert _req(srv, "POST", "/api/operations/pull", "{}",
                {"Content-Type": "application/json"})[0] == 403
    status, raw = _req(srv, "POST", "/api/operations/pull", "{}", headers)
    assert status == 202 and json.loads(raw)["accepted"]
    assert calls[-1] == {"requested_by": "console"}
    assert _req(srv, "POST", "/api/operations/pull", '{"source":"archive"}', headers)[0] == 400


def test_http_quiesce_atomically_closes_mutating_admission_and_requires_owner_token(srv):
    events = []
    srv.operations_snapshot = lambda: {"services": [], "overall": {"state": "ready"}}
    srv.operations_quiesce = lambda body: (events.append(("quiesce", body["token"])) or {"drained": True})
    srv.operations_release = lambda body: (events.append(("release", body["token"])) or {"released": True})
    headers = {"Content-Type": "application/json", "X-FX-Token": TOKEN}
    supplied_token = "manager-quiesce-token-000000000001"
    status, raw = _req(srv, "POST", "/api/operations/quiesce",
                       json.dumps({"token": supplied_token}), headers)
    assert status == 202
    receipt = json.loads(raw)
    token = receipt["token"]
    assert token == supplied_token
    assert receipt["snapshot"]["operations"] == {"drained": True}
    assert receipt["snapshot"]["admission"]["drained"] is True
    assert srv._admission_closed

    # While quiesced, all new work admissions fail; this check runs before
    # request handlers can enqueue a generation/screen/backtest operation.
    status, _ = _req(srv, "POST", "/api/jobs", "{}", headers)
    assert status == 409
    status, _ = _req(srv, "POST", "/api/operations/quiesce", "{}", headers)
    assert status == 409
    status, _ = _req(srv, "POST", "/api/operations/quiesce/release", '{"token":"wrong"}', headers)
    assert status == 409 and srv._admission_closed

    status, raw = _req(srv, "POST", "/api/operations/quiesce/release",
                       json.dumps({"token": token}), headers)
    assert status == 202 and json.loads(raw)["state"] == "released"
    assert not srv._admission_closed and srv._quiesce_token is None
    assert events == [("quiesce", token), ("release", token)]


def test_quiesce_rollback_reopens_gate_when_drain_never_recorded_batch_pause(srv):
    srv.operations_quiesce = lambda _body: {"drained": True}
    srv.operations_release = lambda _body: (_ for _ in ()).throw(
        RuntimeError("quiesce token does not own the saved batch pause"))
    headers = {"Content-Type": "application/json", "X-FX-Token": TOKEN}
    status, raw = _req(srv, "POST", "/api/operations/quiesce", '{"timeout_seconds":0}', headers)
    assert status == 202
    token = json.loads(raw)["token"]
    status, raw = _req(srv, "POST", "/api/operations/quiesce/release",
                       json.dumps({"token": token}), headers)
    assert status == 202
    assert json.loads(raw)["snapshot"]["resumed_owned_plan"] is False
    assert not srv.admission_gate.status()["closed"]


def test_quiesce_snapshot_includes_queued_generation_and_remote_optimizer_work(tmp_path):
    from fx.web.server import _active_managed_work
    from threading import RLock
    from fx.operations.admission import AdmissionGate
    from fx.operations.batches import BatchOperations, ConsoleBatchScheduler
    import pytest

    class Screen:
        def listing(self):
            return {"jobs": [{"id": "sq", "code": "SQ1", "state": "queued"},
                             {"id": "sr", "code": "SR1", "state": "running"}]}

    class Jobs:
        def list(self):
            return []

    class Flow:
        def list(self):
            return {"queue": {"queued": ["GQ1"], "running": {"GR1": {"step": "sheet"}}}}

    class Optimizer:
        lock = RLock()

        def _batches(self):
            return [{"id": "b1", "strategy": "OPT1", "worker": "home", "cases": [
                {"id": "01", "status": "queued"},
                {"id": "02", "status": "running", "run_id": "remote-run"}]}]

    class ServerStub:
        screen_jobs = Screen()
        jobs = Jobs()
        gen = Flow()
        optimizer = Optimizer()

    rows = _active_managed_work(ServerStub())
    # 生成可中斷續跑，不擋停止（2026-12-08）。
    assert not [row for row in rows if row["kind"] == "generation"]
    remote = next(row for row in rows if row.get("run_id") == "remote-run")
    assert remote["kind"] == "optimizer" and remote["worker"] == "home" and remote["state"] == "running"
    # 排隊的調優案例只經准入閘門開始，排空期間不會開跑且留在 batch.json，重啟後接續：不擋停止（2026-12-09）。
    assert [row["case_id"] for row in rows if row["kind"] == "optimizer"] == ["02"]
    assert [row["id"] for row in rows if row["kind"] == "screen"] == ["sr"]
    manager = BatchOperations(repo_root=tmp_path, state_root=tmp_path / "state",
                              reports_root=tmp_path / "reports")
    manager._manifest_rows = lambda: []
    scheduler = ConsoleBatchScheduler(manager, AdmissionGate(tmp_path / "operations"),
        repo_root=tmp_path, coordinator=object(), tracker=object(), active_work=lambda: rows)
    with pytest.raises(RuntimeError, match="active native items/jobs are still draining"):
        scheduler.quiesce({"token": "active-work-token-000001", "timeout_seconds": 0})


# ── 前端 ─────────────────────────────────────────────────
JS_FILES = sorted((STATIC_DIR / "js").glob("*.js"))


def test_frontend_never_injects_html():
    """前端一律用文本節點：不用 innerHTML / outerHTML / insertAdjacentHTML / document.write / DOMParser。"""
    pat = re.compile(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|DOMParser|createContextualFragment")
    def code(ln):                                    # 去掉註釋
        s = ln.strip()
        return "" if s.startswith(("/*", "*")) else re.sub(r"//.*$", "", ln)
    bad = [f"{f.name}:{i}" for f in JS_FILES for i, ln in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
           if pat.search(code(ln))]
    assert bad == []


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="沒有 node")
@pytest.mark.parametrize("f", JS_FILES, ids=lambda f: f.name)
def test_js_syntax(f):
    r = subprocess.run([NODE, "--check", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


DOM_SHIM = r"""
const made = [];
class Node_ { constructor() { this.childNodes = []; this.parentNode = null; } appendChild(c) { this.childNodes.push(c); c.parentNode = this; return c; }
  append(...cs) { for (const c of cs) this.appendChild(typeof c === "string" ? document.createTextNode(c) : c); }
  get firstChild() { return this.childNodes[0] || null; } removeChild(c) { this.childNodes = this.childNodes.filter((x) => x !== c); return c; } }
class Text_ extends Node_ { constructor(t) { super(); this.nodeType = 3; this.data = t; } }
class El_ extends Node_ { constructor(tag) { super(); this.nodeType = 1; this.tagName = tag; this.attrs = {}; this.style = {};
  this.classList = { add: (c) => {}, toggle: () => {}, contains: () => false }; made.push(tag); }
  setAttribute(k, v) { this.attrs[k] = v; } addEventListener() {}
  set innerHTML(v) { throw new Error("innerHTML used"); } }
globalThis.Node = Node_;
globalThis.document = { createElement: (t) => new El_(t), createTextNode: (t) => new Text_(t), createElementNS: (ns, t) => new El_(t),
  addEventListener() {}, removeEventListener() {}, documentElement: { dataset: {}, setAttribute() {} }, querySelector: () => null, querySelectorAll: () => [] };
globalThis.window = globalThis; globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.location = { hash: "" }; globalThis.addEventListener = () => {};
"""


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_md_renderer_keeps_html_as_text(tmp_path):
    """不可信的 Markdown（規則單、抽查報告）經 FX.md 渲染後：HTML 標籤只出現在文本節點裡，不產生對應元素。"""
    evil = "# 標題 <img src=x onerror=alert(1)>\n\n<script>alert(2)</script>\n\n| a | <b>b</b> |\n|---|---|\n| `<i>` | **<u>x</u>** |\n\n- <iframe src=//x>\n> <svg onload=1>\n\n```\n<style>*{}</style>\n```\n"
    script = DOM_SHIM + "\n".join(f.read_text(encoding="utf-8") for f in (STATIC_DIR / "js" / "common.js", STATIC_DIR / "js" / "gen.js")) + f"""
const root = FX.md({json.dumps(evil)});
const texts = []; (function walk(n) {{ if (n.nodeType === 3) texts.push(n.data); for (const c of n.childNodes || []) walk(c); }})(root);
console.log(JSON.stringify({{ made, text: texts.join("") }}));
"""
    p = tmp_path / "t.js"
    p.write_text(script, encoding="utf-8")
    r = subprocess.run([NODE, str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert not {"img", "script", "iframe", "svg", "style", "b", "i", "u"} & set(out["made"])
    for frag in ("<img src=x onerror=alert(1)>", "<script>alert(2)</script>", "<iframe src=//x>", "<style>*{}</style>", "<u>x</u>"):
        assert frag in out["text"]


def test_connectivity_and_recovery_ack_require_token_and_use_probes(srv, monkeypatch, tmp_path):
    """系統頁一鍵連線測試與「我已確認」：需令牌；連線測試只呼叫探測函數，不送憑證。"""
    from fx.operations import connectivity, lifecycle
    monkeypatch.setattr(connectivity, "run", lambda settings: {"ok": True, "results": [
        {"id": "tailscale", "name": "本機 Tailscale", "ok": True, "ms": 1, "detail": "已連線", "group": "本機"}],
        "checked_at": "2026-11-22T00:00:00+00:00", "elapsed_ms": 1})
    seen = []
    monkeypatch.setattr(lifecycle, "acknowledge_notice", lambda root=None: (seen.append(1) or {"acknowledged_at_utc": "x"}))
    headers = {"Content-Type": "application/json", "X-FX-Token": TOKEN}
    for path in ("/api/operations/connectivity", "/api/operations/recovery/ack"):
        assert _req(srv, "POST", path, "{}", {"Content-Type": "application/json"})[0] == 403
    status, raw = _req(srv, "POST", "/api/operations/connectivity", "{}", headers)
    assert status == 200 and json.loads(raw)["results"][0]["id"] == "tailscale"
    status, raw = _req(srv, "POST", "/api/operations/recovery/ack", "{}", headers)
    assert status == 200 and json.loads(raw)["ok"] and seen == [1]


def test_acknowledge_notice_clears_only_the_notice(tmp_path):
    from fx.operations import lifecycle
    lifecycle._mutate(tmp_path, lambda v: {**v, "armed": True, "notice_needed": True, "state": "recovered", "message": "m"})
    value = lifecycle.acknowledge_notice(tmp_path)
    assert value["notice_needed"] is False and value["armed"] is True and value["state"] == "armed"
    assert lifecycle.read_recovery(tmp_path)["notice_needed"] is False


def test_connectivity_run_reports_failures_in_chinese(monkeypatch):
    from fx.operations import connectivity
    monkeypatch.setattr(connectivity, "check_tailscale", lambda: connectivity._row("tailscale", "本機 Tailscale", False, None, "狀態 Stopped", "本機"))
    monkeypatch.setattr(connectivity, "_tls", lambda host, timeout=6.0: (_ for _ in ()).throw(TimeoutError("timed out")))
    monkeypatch.setattr(connectivity, "_tcp", lambda host, port, timeout: 3.0)
    out = connectivity.run({"shadow": {"workers": {}}, "oanda": {"base_url": "https://example.invalid"}})
    assert out["ok"] is False
    byid = {r["id"]: r for r in out["results"]}
    assert byid["oanda"]["ok"] is False and "逾時" in byid["oanda"]["detail"]
    assert byid["bridge"]["ok"] is True


def test_quiesce_ignores_native_items_waiting_to_be_requeued():
    """2026-11-23：計劃把「額度用盡、等重新排上」標成 running，但它不在生成隊列裡，不能擋住停機排空。"""
    from fx.operations.batches import _native_items_in_flight
    plan = {"counts": {"running": 2}, "items": [
        {"code": "a", "status": "running"}, {"code": "b", "status": "running"}, {"code": "c", "status": "done"}]}
    assert _native_items_in_flight(plan, []) == 0
    assert _native_items_in_flight(plan, [{"kind": "generation", "code": "a", "state": "queued"}]) == 1
    assert _native_items_in_flight({"counts": {"running": 3}}, []) == 3        # 沒有條目明細時沿用舊口徑


def test_http_diag_threads_needs_token_and_reports_threads(srv):
    assert _req(srv, "GET", "/api/diag/threads?seconds=1")[0] == 403
    assert _req(srv, "GET", "/api/diag/threads?seconds=x", headers={"X-FX-Token": TOKEN})[0] == 400
    st, body = _req(srv, "GET", "/api/diag/threads?seconds=1&interval=0.05", headers={"X-FX-Token": TOKEN})
    out = json.loads(body)
    assert st == 200 and out["seconds"] >= 1 and out["threads"]
    assert all({"thread", "cpu_s", "active_share", "top_stacks"} <= set(r) for r in out["threads"])


def test_history_switch_requires_auth_and_only_changes_subscription(srv):
    path = "/api/data/tracking"
    headers = {"Content-Type": "application/json", "X-FX-Token": TOKEN}
    before = dict(srv.app.symbols)
    body = b'{"symbol":"EURUSD","enabled":false}'
    assert _req(srv, "POST", path, body, {"Content-Type": "application/json"})[0] == 403
    for invalid in [b'{"symbol":"../logs","enabled":true}', b'{"symbol":"EURUSD","enabled":1}', b'{}']:
        assert _req(srv, "POST", path, invalid, headers)[0] == 400
    for enabled in (False, False, True):
        payload = json.dumps({"symbol": "EURUSD", "enabled": enabled}).encode()
        assert _req(srv, "POST", path, payload, headers)[0] == 200
        status, obj = _req(srv, "GET", "/api/data")
        assert status == 200 and json.loads(obj)["tracking"]["symbols"]["EURUSD"]["enabled"] is enabled
    assert srv.app.symbols == before and srv.console.history_updates.thread is None
