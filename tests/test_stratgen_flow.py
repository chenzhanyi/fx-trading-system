"""策略登記、verify、sample、freeze 的流程測試（合成數據，不讀真實數據）。"""
import json
import re

import numpy as np
import pandas as pd
import pytest

from fx import cli
from fx.backtest import run_backtest
from fx.backtest.strategy import Context
from fx.data import config
from fx.stratgen.freeze import FreezeRefused, freeze, freeze_status, read_freeze
from fx.stratgen.lint import lint
from fx.stratgen.sample import sample
from fx.stratgen.verify import VerifyRefused, verify
from fx.strategies.loader import discover
from fx.strategies.ma_cross import MACross

from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo, edit, errs

SPEC = config.symbol("EURUSD")
START, END = "2024-03-11", "2024-03-30"


@pytest.fixture(scope="module")
def m1():
    return random_walk_m1(start="2024-03-01", days=30, seed=21)


@pytest.fixture
def d(tmp_path):
    return copy_demo(tmp_path)


def run_verify(d, m1, **kw):
    return verify(d, START, END, m1=m1, segments=SYNTH_TUNE, spec=SPEC, progress=lambda *_: None, **kw)


# ── 登記 ─────────────────────────────────────────────────
def test_discover_tolerates_drafts_and_broken(tmp_path):
    good = copy_demo(tmp_path, "good_one")
    (tmp_path / "draft_only").mkdir()
    (tmp_path / "draft_only" / "規則單.md").write_text("# 草稿\n", encoding="utf-8")
    (tmp_path / "syntax_bad").mkdir()
    (tmp_path / "syntax_bad" / "strategy.py").write_text("def x(:\n", encoding="utf-8")
    (tmp_path / "no_defaults").mkdir()
    (tmp_path / "no_defaults" / "strategy.py").write_text("class Strategy:\n    def on_bar(self, ctx):\n        return None\n",
                                                          encoding="utf-8")
    (tmp_path / "raises").mkdir()
    (tmp_path / "raises" / "strategy.py").write_text("DEFAULTS = {}\nraise RuntimeError('壞了')\n", encoding="utf-8")
    copy_demo(tmp_path, "ma_cross")
    found, errors = discover(tmp_path, reserved={"ma_cross": object})
    assert list(found) == ["good_one"] and found["good_one"].__name__ == "Strategy"
    assert set(errors) == {"syntax_bad", "no_defaults", "raises", "ma_cross"}
    assert "語法錯誤" in errors["syntax_bad"] and "DEFAULTS" in errors["no_defaults"]
    assert "壞了" in errors["raises"] and "第 2 行" in errors["raises"] and "重名" in errors["ma_cross"]
    assert "draft_only" not in errors
    assert good.name in found


def test_registry_has_builtin_and_repo_strategies():
    from fx.strategies import REGISTRY
    assert "ma_cross" in REGISTRY and "ma_cross_demo" in REGISTRY
    assert REGISTRY["ma_cross_demo"]().params["fast"] == 10


def test_cli_backtest_reports_broken_strategy(monkeypatch):
    monkeypatch.setattr("fx.strategies.LOAD_ERRORS", {"bad_one": "bad_one：strategy.py 第 1 行語法錯誤"})
    with pytest.raises(SystemExit) as e:
        cli.main(["backtest", "--strategy", "bad_one", "--start", "2019-01-01", "--end", "2019-02-01"])
    assert "加載失敗" in str(e.value) and "語法錯誤" in str(e.value)


# ── 與內置 ma_cross 等價 ─────────────────────────────────
def test_demo_equals_builtin_when_rounding_disabled(d, m1, monkeypatch):
    """取整關掉（ctx.round_price 換成恆等）時，示例實現與內置 ma_cross 逐筆相同（指標快照示例多帶幾項）。"""
    from fx.strategies.loader import load_class
    Demo = load_class(d)
    kw = dict(symbol="EURUSD", spec=SPEC, timeframe="M15", start=START, end=END, segments=SYNTH_TUNE)
    monkeypatch.setattr(Context, "round_price", lambda self, x: float(x))
    a = run_backtest(m1, MACross(), **kw).trades
    b = run_backtest(m1, Demo(), **kw).trades
    assert len(a) > 20
    strip = lambda ts: [{k: v for k, v in t.items() if k not in ("indicators", "exit_indicators")} for t in ts]  # noqa: E731
    assert strip(a) == strip(b)                    # 指標快照示例多帶了前一根和取整值，其餘逐欄相同
    keys = ("fast", "slow", "atr", "close")
    assert all({k: x["indicators"][k] for k in keys} == {k: y["indicators"][k] for k in keys} for x, y in zip(a, b))


def test_demo_rounding_only_changes_tie_bars(d, m1):
    """開著取整：與內置的差別只會出在「取整後快慢線相等」的那些判定 K 線上。"""
    from fx.backtest.strategy import round_to_digits as r
    from fx.data.resample import resample
    from fx.indicators import sma
    b = resample(m1, "M15")
    c = ((b.bid_close + b.ask_close) / 2).to_numpy()
    f, s = sma(c, 10), sma(c, 30)
    n_diff = 0
    for i in range(31, len(c)):
        up0 = (f[i - 1] - s[i - 1]) <= 0 < (f[i] - s[i])
        dn0 = (f[i - 1] - s[i - 1]) >= 0 > (f[i] - s[i])
        fr, sr, fp, sp = r(f[i], 5), r(s[i], 5), r(f[i - 1], 5), r(s[i - 1], 5)
        if (up0, dn0) != (fr > sr and fp <= sp, fr < sr and fp >= sp):
            n_diff += 1
            assert fr == sr or fp == sp
    assert n_diff >= 0


# ── verify ───────────────────────────────────────────────
def test_verify_passes_and_writes_record_without_scores(d, m1):
    rec = run_verify(d, m1)
    assert rec["passed"] and rec["n_trades"] > 0 and not rec["zero_trades_need_review"]
    names = [c["name"] for c in rec["checks"]]
    assert "截斷測試" in names and "重跑兩次成交逐筆相同" in names
    assert len(rec["truncation_cuts"]) >= 5
    assert rec["truncation_open_cuts"] >= 4 and rec["truncation_pending_cuts"] >= 1
    assert not rec["truncation_no_open_cut_warning"]
    assert rec["truncation_cut_count"] == len(rec["truncation_cuts"])
    assert len(rec["truncation_cut_timings"]["cuts"]) == rec["truncation_cut_count"]
    assert all(x["passed"] and x["seconds"] >= 0 for x in rec["truncation_cut_timings"]["cuts"])
    assert all(rec["timings_seconds"][phase] >= 0 for phase in
               ("lint", "prepare", "parameter_checks", "full_run_1", "cut_points", "full_run_2", "truncation"))
    saved = json.loads((d / "校驗記錄.json").read_text(encoding="utf-8"))
    assert saved["sheet_sha256"] == lint(d).sheet_sha256 and saved["code_sha256"] == lint(d).code_sha256
    text = json.dumps(saved, ensure_ascii=False)
    for bad in ("pnl", "win_rate", "盈虧", "勝率", "balance", "drawdown"):
        assert bad not in text


def test_verify_writes_nothing_to_runs(d, m1, tmp_path, monkeypatch):
    runs = tmp_path / "runs_should_stay_empty"
    real = config.path
    monkeypatch.setattr(config, "path", lambda k: runs if k == "runs_dir" else real(k))
    run_verify(d, m1)
    assert not runs.exists()


def test_verify_flags_zero_trades(d):
    t = pd.date_range("2024-03-01", "2024-03-30", freq="1min", tz="UTC")
    t = t[t.day_of_week < 5]
    flat = pd.DataFrame({"time": t})
    for side, v in (("bid", 1.1), ("ask", 1.1001)):
        for f in ("open", "high", "low", "close"):
            flat[f"{side}_{f}"] = v
    flat["volume"], flat["source"] = 1.0, "archive"
    rec = run_verify(d, flat)
    assert rec["n_trades"] == 0 and rec["zero_trades_need_review"] and rec["passed"]
    assert rec["checks"][-1]["name"] == "試跑成交數"
    assert "0 筆成交（資訊" in rec["checks"][-1]["detail"]
    from fx.stratgen.verify import render
    assert "零成交" not in render(rec)
    assert "0 筆成交" in render(rec)


def test_verify_catches_state_leaking_across_runs(d, m1):
    """lint 抓不到的越界（類屬性在不同實例間傳狀態）：截斷測試和重跑都要判失敗。"""
    edit(d, "    title = ", "    made = []\n    title = ", file="strategy.py")
    edit(d, "        self.params = p\n", "        self.params = p\n        Strategy.made.append(None)\n"
         "        self.odd = len(Strategy.made) % 2\n", file="strategy.py")
    edit(d, "        p = self.params\n        need", "        p = self.params\n        if self.odd:\n"
         "            return None\n        need", file="strategy.py")
    assert lint(d).ok
    rec = run_verify(d, m1)
    bad = {c["name"] for c in rec["checks"] if not c["passed"]}
    assert not rec["passed"] and {"截斷測試", "重跑兩次成交逐筆相同"} <= bad


def test_verify_checks_param_range_enforcement(d, m1):
    edit(d, "            if not lo <= v <= hi:\n                raise", "            if False:\n                raise",
         file="strategy.py")
    rec = run_verify(d, m1)
    c = {x["name"]: x for x in rec["checks"]}
    assert not c["超出允許範圍的參數在構造時被拒絕"]["passed"] and not rec["passed"]


def test_verify_refuses_lint_errors_and_holdout(d, m1):
    with pytest.raises(VerifyRefused, match="保留段"):
        verify(d, "2023-12-01", "2024-02-01")                    # 真分段：觸及保留段
    with pytest.raises(VerifyRefused, match="調參段"):
        verify(d, "2021-02-01", "2021-03-01")                    # 驗證段也不行
    edit(d, "止損開倉後不移動。", "止損明顯不移動。")
    with pytest.raises(VerifyRefused, match="lint"):
        run_verify(d, m1)


# ── sample ───────────────────────────────────────────────
def test_sample_writes_md_with_bars_before_exit_only(d, m1):
    path = sample(d, 5, START, END, m1=m1, segments=SYNTH_TUNE, spec=SPEC)
    assert path.parent == d / "抽查" and path.suffix == ".md"
    import json as _json
    man = _json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert man["last_m1_open_time"] and man["cutoff_contract"]["last_sampled_exit_reason"]
    assert 0 <= man["cutoff_contract"]["cutoff_minus_last_m1_close_seconds"] <= 60
    # 截止晚於最後一根收盤只會發生在最後一筆是數據結束強平時
    assert man["cutoff_contract"]["cutoff_minus_last_m1_close_seconds"] == 0 or man["cutoff_contract"]["data_end_forced_exit"]
    assert "last_m1_open_time" in path.read_text(encoding="utf-8")
    text = path.read_text(encoding="utf-8")
    assert re.search(r"全區間成交 \d+ 筆；本次抽查 \d+ 筆", text)
    sections = re.split(r"\n## 第 \d+ 筆", text)[1:]
    assert len(sections) >= 5
    assert "做多" in text and "做空" in text
    assert "規則單指紋的算法" in text and "未取整的原值" in text
    m = re.search(r"區間內有 (\d+) 種.*本文件覆蓋 (\d+) 種", text)
    assert m and m.group(1) == m.group(2)                       # 每種「方向×出場原因」都抽到了
    from fx.stratgen.sheet import parse
    ids = [r.id for r in parse(d / "規則單.md").active_rules]
    for sec in sections:
        ex = re.search(r"\| 出場成交 \| (\S+ \S+) @", sec).group(1)
        closes = re.findall(r"^\| \d{4}-\d\d-\d\d \d\d:\d\d \| (\d{4}-\d\d-\d\d \d\d:\d\d) \|", sec, re.M)
        assert closes and max(closes) <= ex                     # 判定週期只列出場前已收盤的
        assert "### 入場信號時刻" in sec and "### 持倉期間的 M15" in sec and "### 入場成交那根 M1" in sec
        assert "入場信號時是否空倉" in sec and "fast_prev_r" in sec
        assert all(f"- {i}（" in sec for i in ids)              # 核對清單按規則單編號生成
        reason = re.search(r"\| 出場原因 \| ([^|]+)\|", sec).group(1)
        if "策略發出平倉" in reason:
            assert "### 出場信號時刻" in sec and "### 出場成交那根 M1" in sec
        else:                                                   # 觸及型出場：觸發所在的 M1 及其之前
            blk = sec.split("### 出場觸發的 M1")[1]
            m1rows = re.findall(r"^\| (\d{4}-\d\d-\d\d \d\d:\d\d) \| [\d.]+ \|", blk, re.M)
            assert m1rows and max(m1rows) <= ex             # 觸發在判定 K 線第一分鐘時只有一根
    for bad in ("pnl", "盈虧金額 |"):
        assert bad not in text


def test_sample_pick_is_deterministic_and_covers_groups():
    from fx.stratgen.sample import pick
    trades = [{"trade_id": i, "direction": "long" if i % 2 else "short",
               "exit_reason": ["stop", "target", "signal_close"][i % 3]} for i in range(60)]
    a, b = pick(trades, 6), pick(trades, 6)
    assert a == b and len({(t["direction"], t["exit_reason"]) for t in a}) == 6


# ── freeze / 改動 / 升版本 ───────────────────────────────
def test_freeze_flow(d, m1):
    from codecs import BOM_UTF8
    from fx.stratgen.engine_stamp import read_generation_engine, stamp_generated_source
    from fx.stratgen.freeze import deps_sha256
    from fx.stratgen.sheet import file_sha256
    source = d / "strategy.py"
    digest = deps_sha256()["combined"]
    source.write_bytes(stamp_generated_source(BOM_UTF8 + source.read_bytes(), digest))
    with pytest.raises(FreezeRefused) as e:
        freeze(d)
    assert any("沒有校驗記錄" in r for r in e.value.args[0])
    run_verify(d, m1)
    rec = freeze(d, today="2026-11-10")
    assert read_generation_engine(source) == digest and rec["code_sha256"] == file_sha256(source)
    assert rec["version"] == 1 and rec["rule_ids"][:3] == ["E1", "E2", "E3"]
    sheet = (d / "規則單.md").read_text(encoding="utf-8")
    assert "| 狀態 | 已凍結 |" in sheet and "- v1（2026-11-10）凍結" in sheet
    rep = lint(d)
    assert rep.ok and rep.freeze["status"] == "frozen" and freeze_status(d)["label"] == "已凍結 v1"
    with pytest.raises(FreezeRefused) as e:
        freeze(d)
    assert any("不需要重複凍結" in r for r in e.value.args[0])

    # 改了代碼：lint 報不一致，回測狀態也變
    edit(d, "# [P1] 開倉指令不帶手數", "# [P1] 開倉指令不帶手數（改個註釋也算改動）", file="strategy.py")
    m = errs(lint(d), "S18")
    assert m and "與凍結版本不一致" in m[0] and "改動須升版本" in m[0]
    assert freeze_status(d)["status"] == "mismatch"

    # 升版本：版本加一、狀態改草稿；舊校驗記錄不再算數
    edit(d, "| 版本 | 1 |", "| 版本 | 2 |")
    edit(d, "| 狀態 | 已凍結 |", "| 狀態 | 草稿 |")
    rep = lint(d)
    assert rep.ok and "v2" in rep.freeze["label"]
    with pytest.raises(FreezeRefused) as e:
        freeze(d)
    assert any("重新 verify" in r for r in e.value.args[0])
    run_verify(d, m1)
    rec2 = freeze(d, today="2026-11-11")
    fz = read_freeze(d)
    assert rec2["version"] == 2 and [h["version"] for h in fz["history"]] == [1, 2]
    assert fz["history"][0]["code_sha256"] != fz["history"][1]["code_sha256"]
    sheet = (d / "規則單.md").read_text(encoding="utf-8")
    assert "- v1（2026-11-10）凍結" in sheet and "- v2（2026-11-11）凍結" in sheet
    assert lint(d).freeze["label"] == "已凍結 v2"


def test_freeze_refused_with_open_question(d, m1):
    edit(d, "## 未決問題\n\n無。", "## 未決問題\n\n- **Q1**〔可照現狀〕要不要反手？\n  - 原話：無。\n"
         "  - 現狀：不反手。\n  - 選項：(a) 不反手；(b) 反手。")
    run_verify(d, m1)
    with pytest.raises(FreezeRefused) as e:
        freeze(d)
    assert any("Q1" in r for r in e.value.args[0])
    assert read_freeze(d) is None and "| 狀態 | 草稿 |" in (d / "規則單.md").read_text(encoding="utf-8")


def test_freeze_refuses_genflow_unknown_review(d, m1):
    rec = run_verify(d, m1)
    from fx.genflow import state as gen_state
    gen_state.write(d, {"state": "freezable", "verify": rec,
                        "review": {"verdicts": [{"trade": "1", "verdict": "算不出來"}]}})
    with pytest.raises(FreezeRefused, match="算不出來"):
        freeze(d)
    assert read_freeze(d) is None


def test_freeze_fails_closed_on_corrupt_genflow_state(d, m1):
    run_verify(d, m1)
    (d / "流程狀態.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(FreezeRefused, match="流程狀態檔無法讀取"):
        freeze(d)
    assert read_freeze(d) is None


def test_frozen_rule_ids_cannot_disappear(d, m1):
    run_verify(d, m1)
    freeze(d)
    edit(d, "| 版本 | 1 |", "| 版本 | 2 |")
    edit(d, "| 狀態 | 已凍結 |", "| 狀態 | 草稿 |")
    edit(d, "- **S2**〔AI補完〕止損開倉後不移動。\n", "")
    assert any("S2" in m and "已刪除" in m for m in errs(lint(d), "S18"))


def test_version_skip_is_error(d, m1):
    run_verify(d, m1)
    freeze(d)
    edit(d, "| 版本 | 1 |", "| 版本 | 3 |")
    edit(d, "| 狀態 | 已凍結 |", "| 狀態 | 草稿 |")
    assert any("版本號應為" in m for m in errs(lint(d), "S18"))


# ── 回測記錄凍結狀態、平台顯示 ───────────────────────────
def test_backtest_params_record_freeze_status(d, m1, monkeypatch, tmp_path):
    from fx.strategies import loader
    monkeypatch.setattr(loader, "STRATEGIES_DIR", d.parent)
    assert cli._freeze_status("ma_cross", {"ma_cross": MACross})["status"] == "builtin"
    st = cli._freeze_status(d.name, {})
    assert st["status"] == "unfrozen" and st["sheet_sha256"] == lint(d).sheet_sha256
    run_verify(d, m1)
    freeze(d)
    assert cli._freeze_status(d.name, {})["label"] == "已凍結 v1"


def test_cli_backtest_writes_freeze_status(monkeypatch, tmp_path):
    m1 = random_walk_m1(start="2019-03-04", days=10, seed=3)
    monkeypatch.setattr("fx.data.store.read_m1", lambda *a, **k: m1)
    real = config.path
    monkeypatch.setattr(config, "path", lambda k: tmp_path / "runs" if k == "runs_dir" else real(k))
    cli.main(["backtest", "--strategy", "ma_cross_demo", "--start", "2019-03-06", "--end", "2019-03-14", "--tag", "x"])
    (run,) = (tmp_path / "runs").iterdir()
    p = json.loads((run / "params.json").read_text(encoding="utf-8"))
    fz = p["strategy_freeze"]
    assert fz["status"] in ("frozen", "unfrozen", "mismatch") and len(fz["sheet_sha256"]) == 64

    from fx.strategies import REGISTRY
    from fx.web import api
    app = api.App(runs_dir=tmp_path / "runs", data_dir=tmp_path, segments=config.settings()["segments"],
                  symbols=config.symbols(), registry=REGISTRY, load_errors={"bad": "bad：壞了"})
    st, body = api.list_runs(app)
    assert body["runs"][0]["freeze"]["label"] == fz["label"]
    assert api.meta(app)[1]["strategy_errors"] == {"bad": "bad：壞了"}


def test_old_runs_without_freeze_status_show_none():
    from fx.web.api import _freeze_row
    assert _freeze_row(None) is None and _freeze_row({"status": "???"}) is None


def test_verify_fixed_param_constructed_once(d, m1):
    edit(d, "| rr | 2.0 | 0.5–5.0 |", "| rr | 2.0 | 固定 |")
    edit(d, '"rr": (0.5, 5.0)', '"rr": (2.0, 2.0)', file="strategy.py")
    rec = run_verify(d, m1)
    c = {x["name"]: x for x in rec["checks"]}
    assert rec["passed"] and "9 種取值" in c["參數表每個參數取允許範圍兩端都能構造策略"]["detail"]


def test_sample_pick_covers_all_combos_even_if_n_small():
    from fx.stratgen.sample import pick
    trades = [{"trade_id": i, "direction": "long" if i % 2 else "short",
               "exit_reason": ["stop", "target", "signal_close"][i % 3]} for i in range(60)]
    assert len({(t["direction"], t["exit_reason"]) for t in pick(trades, 2)}) == 6


def test_boundary_detection():
    from fx.stratgen.sample import is_boundary
    tick = 1e-5
    assert is_boundary({"fast_r": 1.12791, "slow_r": 1.12791}, tick)
    assert is_boundary({"fast_r": 1.1279, "slow_r": 1.12791, "fast_prev_r": 1.0, "slow_prev_r": 2.0}, tick)
    assert is_boundary({"fast_prev_r": 1.1279, "slow_prev_r": 1.12791}, tick)
    assert not is_boundary({"fast_r": 1.1279, "slow_r": 1.12792, "fast_prev_r": 1.1279}, tick)
    assert not is_boundary({"fast": 1.0, "slow": 1.0}, tick)              # 只看取整後的鍵


# ── 依賴變了看得見 ───────────────────────────────────────
def test_dependency_change_detected_after_freeze(d, m1, monkeypatch):
    run_verify(d, m1)
    rec = freeze(d)
    assert rec["trades_sha256"] and rec["deps"]["combined"] and rec["data_range"]["start"].startswith("2024-03-11")
    rec2 = run_verify(d, m1)                                   # 甚麼都沒變：成交與凍結時相同
    c = {x["name"]: x for x in rec2["checks"]}
    assert c["成交與凍結時相同"]["passed"]
    assert lint(d).ok and not warns_of(lint(d), "S18")
    # 假裝凍結之後指標或取整改了：規則單和代碼都沒動，成交卻變了
    monkeypatch.setattr(Context, "round_price", lambda self, x: float(x))
    rec3 = run_verify(d, m1)
    c = {x["name"]: x for x in rec3["checks"]}
    assert not rec3["passed"] and not c["成交與凍結時相同"]["passed"]
    rep = lint(d)
    assert any("成交與凍結時不同" in m or "與凍結 v1 時不同" in m for m in errs(rep, "S18"))
    assert "成交與凍結時不同" in rep.freeze["label"]


def test_dependency_file_change_warns(d, m1):
    run_verify(d, m1)
    freeze(d)
    fz = json.loads((d / "凍結.json").read_text(encoding="utf-8"))
    fz["current"]["deps"]["files"]["src/fx/indicators.py"] = "0" * 64     # 模擬凍結之後指標庫改過
    (d / "凍結.json").write_text(json.dumps(fz), encoding="utf-8")
    rep = lint(d)
    assert rep.ok and any("src/fx/indicators.py" in m for m in warns_of(rep, "S18"))
    assert "系統代碼" in freeze_status(d)["label"] and freeze_status(d)["deps_changed"] == ["src/fx/indicators.py"]


def warns_of(rep, check):
    return [i.msg for i in rep.warnings if i.check == check]


# ── 截斷點切在持倉中 ─────────────────────────────────────
def test_cut_points_hit_short_positions():
    from fx.stratgen.verify import cut_points
    U = lambda x: pd.Timestamp(x, tz="UTC")  # noqa: E731
    m1 = random_walk_m1(start="2024-03-04", days=3, gap_frac=0)
    trades = [{"signal_time": U("2024-03-05 10:00"), "entry_time": U("2024-03-05 10:00"),
               "exit_time": U("2024-03-05 10:02"), "exit_reason": "stop"},        # 不到一根判定週期就出場
              {"signal_time": U("2024-03-05 12:15"), "entry_time": U("2024-03-05 12:15"),
               "exit_time": U("2024-03-05 13:05"), "exit_reason": "signal_close"}]
    cuts = cut_points(m1, "M15", U("2024-03-04 12:00"), U("2024-03-07"), trades=trades)
    assert U("2024-03-05 10:01") in cuts                     # 入場後下一分鐘（第一次判定時已出場）
    assert U("2024-03-05 12:30") in cuts                     # 入場後第一次判定
    assert any(T in cuts for T in (U("2024-03-05 10:00"), U("2024-03-05 12:15")))   # 待成交
    base = cut_points(m1, "M15", U("2024-03-04 12:00"), U("2024-03-07"))
    assert set(base) < set(cuts) and len(base) == 6


def test_cut_points_m1_uses_exact_utc_one_minute_close():
    from fx.stratgen.verify import cut_points
    U = lambda x: pd.Timestamp(x, tz="UTC")  # noqa: E731
    m1 = random_walk_m1(start="2024-03-04", days=1, gap_frac=0)
    start, end = U("2024-03-04 12:00"), U("2024-03-04 18:00")
    cuts = cut_points(m1, "M1", start, end)
    assert len(cuts) == 6
    assert all(cut.second == 0 and cut.microsecond == 0 for cut in cuts)
    # A sampled close is precisely the next UTC minute, not an aggregate bar
    # boundary or a timezone-adjusted timestamp.
    times = set(m1["time"] + pd.Timedelta(minutes=1))
    assert any(cut in times for cut in cuts)


def test_sample_trigger_m1_from_bar_open(d, m1):
    path = sample(d, 5, START, END, m1=m1, segments=SYNTH_TUNE, spec=SPEC)
    text = path.read_text(encoding="utf-8")
    blocks = re.findall(r"### 出場觸發的 M1（從觸發所在那根 M15（(\S+ \S+) 開盤）.*?\n\n(.*?)\n\n", text, re.S)
    assert blocks
    for bar_open, table in blocks:
        rows = re.findall(r"^\| (\d{4}-\d\d-\d\d \d\d:\d\d) \| [\d.]+ \|", table, re.M)
        assert rows[0] >= bar_open and rows[0][:13] == bar_open[:13]
        assert int(rows[-1][-2:]) // 15 == int(bar_open[-2:]) // 15          # 同一根 M15 之內


def test_sample_touch_exit_with_m1_decision_timeframe(d, m1, tmp_path):
    edit(d, "| 判定週期 | M15 |", "| 判定週期 | M1 |")
    edit(d, "| M15 | `max(slow, atr_n) + 1` |", "| M1 | `max(slow, atr_n) + 1` |")
    path = sample(d, 1, START, END, m1=m1, segments=SYNTH_TUNE, spec=SPEC, out_dir=tmp_path / "sample")
    text = path.read_text(encoding="utf-8")
    assert "出場觸發的 M1（從觸發所在那根 M1（" in text
    manifest = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    sizing = manifest["platform_context"]
    assert sizing["cost_model"]["mode"] and sizing["sizing"]["mode"]
    assert sizing["instrument_spec"]["contract_size"]
    assert sizing["trade_entries_columns"] == ["trade_id", "entry_time_ns", "balance_before_entry", "direction", "exit_reason"]
    assert all(row[3] in ("long", "short") for row in sizing["trade_entries"])
    assert sizing["balance_timeline"][0][3] == "initial" and "NOT a trade" in sizing["balance_timeline_semantics"]["initial"]
    assert sizing["balance_timeline_columns"] == ["event_time_ns", "seq", "trade_id", "type", "balance_after"]
    assert {"balance_before_entry", "sizing_entry_price", "initial_stop", "base_lots", "size_factor"} <= \
        set(sizing["sampled_entries"][0])
    assert all("pnl" not in key.lower() for key in sizing)
    with np.load(path.with_suffix(".npz"), allow_pickle=False) as evidence:
        assert "time" in evidence.files
        assert len(evidence["time"]) > 0


def test_sample_long_trigger_bar_is_trimmed(d, m1):
    edit(d, "| 判定週期 | M15 |", "| 判定週期 | H4 |")
    edit(d, "| M15 | `max(slow, atr_n) + 1` |", "| H4 | `max(slow, atr_n) + 1` |")
    edit(d, "| fast | 10 | 2–20 |", "| fast | 3 | 2–20 |")
    edit(d, '"fast": 10,', '"fast": 3,', file="strategy.py")
    edit(d, "| slow | 30 | 21–100 |", "| slow | 21 | 21–100 |")
    edit(d, '"slow": 30,', '"slow": 21,', file="strategy.py")
    path = sample(d, 3, "2024-03-08", "2024-03-30", m1=m1, segments=SYNTH_TUNE, spec=SPEC)
    text = path.read_text(encoding="utf-8")
    assert "只列最高價、最低價所在的根和最後 30 根" in text
    assert "這段的最高價所在" in text and "這段的最低價所在" in text
