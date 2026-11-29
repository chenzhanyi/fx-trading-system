"""fx-next 原引擎第二後端：離線測試（假工作端／mock subprocess；不需要獨立 venv）。"""
import ast
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from fx.external import fx_next_backend as fnb

SEGMENTS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
            "holdout": ["2024-01-01", None]}
RULE = "family: DEMO\nstatus: frozen\n"


def _fake_env(tmp_path):
    up = tmp_path / "upstream"
    (up / "src" / "fx" / "core" / "engine").mkdir(parents=True)
    (up / "src" / "fx" / "core" / "engine" / "fx_engine.py").write_text("# engine\n", encoding="utf-8")
    (up / "src" / "fx" / "__init__.py").write_text("", encoding="utf-8")
    (up / "requirements.lock").write_text("numpy==2.0.2\n", encoding="utf-8")
    py = tmp_path / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    settings = {"segments": SEGMENTS,
                "fx_next_backend": {"upstream_root": str(up), "venv_python": str(py), "timeout_s": 30,
                                    "warmup_days": 200}}
    return settings, up, py


def _m1(data_dir, start="2018-06-01", end="2020-03-01", symbol="EURUSD"):
    from fx.data import store
    t = pd.date_range(start, end, freq="1h", tz="UTC", inclusive="left")
    px = 1.1 + np.arange(len(t)) * 1e-6
    df = pd.DataFrame({"time": t, "volume": 1.0, "source": "test"})
    for side, off in (("bid", 0.0), ("ask", 0.0001)):
        for f in ("open", "high", "low", "close"):
            df[f"{side}_{f}"] = px + off
    store.merge_write(data_dir, symbol, df)
    return len(df)


def _fake_run(result=None, *, rc=0, stderr="", seen=None):
    def run(cmd, **kwargs):
        task = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
        if seen is not None:
            seen.append((cmd, kwargs, task, dict(np.load(task["m1_path"]))))
        if result is not None:
            Path(task["out_path"]).write_text(json.dumps(result), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, rc, "", stderr)
    return run


OK_RESULT = {"ok": True, "family": "DEMO", "rules_sha256": "abc", "versions": ["DEMO-BASE"],
             "engine_code_sha256": "e" * 64, "python": "3.11.15", "packages": {"numpy": "2.0.2"},
             "runs": [{"symbol": "EURUSD", "tier": "normal", "version": "DEMO-BASE", "columns": ["家族"],
                       "stats": {"trades": 1}, "trades": [{
                           "family": "DEMO", "version": "DEMO-BASE", "symbol": "EURUSD", "trading_day": "2019-03-05",
                           "side": "long", "entry_time": "2019-03-04T22:00:00Z", "entry_price": "1.13000",
                           "initial_stop": "1.12900", "one_r": "0.00100",
                           "exits": [{"time": "2019-03-05T01:00:00Z", "price": "1.13100", "fraction": "1",
                                      "reason": "止盈"}],
                           "spread_pips": "0.5", "slippage_pips": "0.4", "swap_usd": "0", "swap_pips": "0",
                           "r": "0.912345678901234567890", "tier": "normal", "seq": 1, "concurrency": 1,
                           "row": ["DEMO"]}]}]}


def test_resolve_window_accepts_tune_and_clamps_warmup_to_tune_start():
    w = fnb.resolve_window(SEGMENTS, "2015-03-01", "2015-12-31", 200)
    assert w.load_start == pd.Timestamp("2015-01-01", tz="UTC")
    assert w.read_end == pd.Timestamp("2016-01-02", tz="UTC")
    w = fnb.resolve_window(SEGMENTS, "2019-01-01", "2020-12-30", 200)
    assert w.load_start == pd.Timestamp("2018-06-15", tz="UTC") and w.read_end == pd.Timestamp("2021-01-01", tz="UTC")


@pytest.mark.parametrize("start,end", [("2021-01-01", "2021-06-30"), ("2020-06-01", "2020-12-31"),
                                       ("2024-02-01", "2024-03-01"), ("2014-06-01", "2015-06-01")])
def test_resolve_window_refuses_anything_outside_tune(start, end):
    with pytest.raises(fnb.SegmentRefused):
        fnb.resolve_window(SEGMENTS, start, end, 200)


def test_resolve_window_rejects_intraday_and_reversed_dates():
    with pytest.raises(ValueError):
        fnb.resolve_window(SEGMENTS, "2019-01-01T05:00", "2019-02-01", 200)
    with pytest.raises(ValueError):
        fnb.resolve_window(SEGMENTS, "2019-03-01", "2019-02-01", 200)


def test_write_minutes_npz_uses_upstream_price_fields_and_epoch_minutes(tmp_path):
    t = pd.date_range("2019-01-01", periods=5, freq="1min", tz="UTC")
    df = pd.DataFrame({"time": t[::-1], "volume": 2.0, "source": "x"})
    for i, name in enumerate(fnb.PRICE_FIELDS[:-1]):
        df[name] = 1.0 + i
    n = fnb.write_minutes_npz(df, t[1], t[4], tmp_path / "m.npz")
    data = np.load(tmp_path / "m.npz")
    assert n == 3 and set(data.files) == {"t_minutes", *fnb.PRICE_FIELDS}
    assert list(data["t_minutes"]) == [int(x.value // 60_000_000_000) for x in t[1:4]]
    assert data["bid_open"].dtype == np.float64 and list(data["volume"]) == [2.0] * 3


def test_run_rule_yaml_full_chain_with_fake_worker(tmp_path, monkeypatch):
    settings, up, py = _fake_env(tmp_path)
    data_dir = tmp_path / "data"
    _m1(data_dir)
    seen = []
    monkeypatch.setattr(fnb.subprocess, "run", _fake_run(OK_RESULT, seen=seen))
    res = fnb.run_rule_yaml(RULE, symbol="EURUSD", start="2019-03-01", end="2019-03-31",
                            data_dir=data_dir, settings=settings, segments=SEGMENTS)
    cmd, kwargs, task, arrays = seen[0]
    assert cmd[0] == str(py) and cmd[-2].endswith("fx_next_backend_worker.py")
    assert kwargs["env"]["PYTHONPATH"] == str(up / "src") and kwargs["timeout"] == 30
    assert not any(k.startswith("VIRTUAL_ENV") for k in kwargs["env"])
    assert task["start"] == "2019-03-01" and task["end"] == "2019-03-31" and task["load_start"] == "2018-08-13"
    lo, hi = pd.Timestamp("2018-08-13", tz="UTC"), pd.Timestamp("2019-04-02", tz="UTC")
    assert arrays["t_minutes"][0] == lo.value // 60_000_000_000
    assert arrays["t_minutes"][-1] < hi.value // 60_000_000_000
    assert res["backend"] == "fx-next-engine" and res["trade_count"] == 1
    assert res["lock_sha256"] == fnb._sha_file(up / "requirements.lock")
    assert res["upstream_fingerprint"]["kind"] == "src-tree" and res["upstream_fingerprint"]["files"] == 2
    import hashlib
    assert res["rule_sha256"] == hashlib.sha256(RULE.encode()).hexdigest()
    trade = res["trades"][0]
    assert trade["backend"] == "fx-next-engine" and trade["direction"] == "long"
    assert trade["exit_reason"] == "止盈" and trade["exit_price"] == pytest.approx(1.131)
    assert trade["r_text"] == "0.912345678901234567890"   # 原 Decimal 字串保留


def test_fingerprint_changes_when_upstream_source_changes(tmp_path):
    settings, up, _ = _fake_env(tmp_path)
    a = fnb.upstream_fingerprint(up)
    (up / "src" / "fx" / "core" / "engine" / "fx_engine.py").write_text("# changed\n", encoding="utf-8")
    (up / "src" / "fx" / "__pycache__").mkdir()
    (up / "src" / "fx" / "__pycache__" / "x.pyc").write_bytes(b"junk")
    b = fnb.upstream_fingerprint(up)
    assert a["src_tree_sha256"] != b["src_tree_sha256"] and b["files"] == 2


def test_worker_nonzero_exit_reports_error_and_stderr(tmp_path, monkeypatch):
    settings, _, _ = _fake_env(tmp_path)
    data_dir = tmp_path / "data"
    _m1(data_dir)
    bad = {"ok": False, "code": "RuleError", "error": "RuleError: 規則檔 status 為 'draft'"}
    monkeypatch.setattr(fnb.subprocess, "run", _fake_run(bad, rc=3, stderr="Traceback ... RuleError"))
    with pytest.raises(fnb.BackendError) as exc:
        fnb.run_rule_yaml(RULE, symbol="EURUSD", start="2019-03-01", end="2019-03-31",
                          data_dir=data_dir, settings=settings, segments=SEGMENTS)
    msg = str(exc.value)
    assert "退出碼 3" in msg and "draft" in msg and "Traceback" in msg


def test_worker_timeout_is_reported(tmp_path, monkeypatch):
    settings, _, _ = _fake_env(tmp_path)
    data_dir = tmp_path / "data"
    _m1(data_dir)

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"], stderr="still running")
    monkeypatch.setattr(fnb.subprocess, "run", timeout)
    with pytest.raises(fnb.BackendError, match="逾時"):
        fnb.run_rule_yaml(RULE, symbol="EURUSD", start="2019-03-01", end="2019-03-31",
                          data_dir=data_dir, settings=settings, segments=SEGMENTS, timeout_s=5)


def test_worker_exit_zero_without_result_is_an_error(tmp_path, monkeypatch):
    settings, _, _ = _fake_env(tmp_path)
    data_dir = tmp_path / "data"
    _m1(data_dir)
    monkeypatch.setattr(fnb.subprocess, "run", _fake_run(None, rc=0, stderr="boom"))
    with pytest.raises(fnb.BackendError, match="沒有寫出有效結果"):
        fnb.run_rule_yaml(RULE, symbol="EURUSD", start="2019-03-01", end="2019-03-31",
                          data_dir=data_dir, settings=settings, segments=SEGMENTS)


def test_segment_refusal_happens_before_reading_data_or_spawning(tmp_path, monkeypatch):
    settings, _, _ = _fake_env(tmp_path)
    monkeypatch.setattr(fnb, "_read_m1", lambda *a, **k: pytest.fail("不該讀 M1"))
    monkeypatch.setattr(fnb.subprocess, "run", lambda *a, **k: pytest.fail("不該啟動子程序"))
    for start, end in (("2021-02-01", "2021-03-01"), ("2024-02-01", "2024-03-01")):
        with pytest.raises(fnb.SegmentRefused):
            fnb.run_rule_yaml(RULE, symbol="EURUSD", start=start, end=end, data_dir=tmp_path,
                              settings=settings, segments=SEGMENTS)


def test_missing_venv_gives_actionable_hint(tmp_path, monkeypatch):
    settings, _, py = _fake_env(tmp_path)
    py.unlink()
    state = fnb.availability(settings)
    assert state["ready"] is False and any("setup_fx_next_backend.py" in p for p in state["problems"])
    monkeypatch.setattr(fnb.subprocess, "run", lambda *a, **k: pytest.fail("不該啟動子程序"))
    with pytest.raises(fnb.BackendUnavailable, match="setup_fx_next_backend.py"):
        fnb.run_rule_yaml(RULE, symbol="EURUSD", start="2019-03-01", end="2019-03-31", data_dir=tmp_path,
                          settings=settings, segments=SEGMENTS)


@pytest.mark.parametrize("bad", ["", "a\x00b", "x" * (300 * 1024)])
def test_rule_text_is_validated(tmp_path, bad):
    settings, _, _ = _fake_env(tmp_path)
    with pytest.raises(ValueError):
        fnb.run_rule_yaml(bad, symbol="EURUSD", start="2019-03-01", end="2019-03-31", data_dir=tmp_path,
                          settings=settings, segments=SEGMENTS)


def test_worker_never_imports_local_fx_beyond_upstream_engine():
    tree = ast.parse(Path(fnb.WORKER).read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "工作端不得相對匯入"
            mods.add(node.module)
    local_only = {"fx.backtest", "fx.data", "fx.external", "fx.web", "fx.screen", "fx.shadow", "fx.stratgen"}
    assert not any(m and any(m == p or m.startswith(p + ".") for p in local_only) for m in mods)
    assert {m for m in mods if m and m.startswith("fx")} <= {"fx", "fx.core.engine", "fx.core.engine.fx_features",
                                                              "fx.core.regime"}


def test_backend_module_does_not_touch_screen_or_shadow():
    text = Path(fnb.__file__).read_text(encoding="utf-8")
    assert "fx.screen" not in text.replace("fx.screen／fx.shadow", "") and "from ..screen" not in text
    assert "from ..shadow" not in text and "from ..stratgen" not in text


# ---------------------------------------------------------------- 外部驗證頁


def _server(tmp_path, data_dir):
    app = SimpleNamespace(segments=SEGMENTS, symbols={"EURUSD": {"contract_size": 100000}}, data_dir=data_dir)
    return SimpleNamespace(app=app, external_intake_root=tmp_path, token="t")


def test_engine_mode_persists_separately_labelled_record(tmp_path, monkeypatch):
    import fx.web.external_validation as ev
    calls = []

    def fake(rule_text, **kw):
        calls.append(kw)
        return {"backend": "fx-next-engine", "rule_sha256": "r" * 64, "family": "DEMO", "versions": ["DEMO-BASE"],
                "start": "2019-03-01", "end": "2019-03-31", "load_start": "2018-08-13",
                "upstream_fingerprint": {"kind": "src-tree", "src_tree_sha256": "u" * 64}, "lock_sha256": "l" * 64,
                "engine_code_sha256": "e" * 64, "worker_python": "3.11.15", "worker_packages": {}, "elapsed_s": 1.0,
                "runs": [{"version": "DEMO-BASE", "tier": "normal", "trades": [{}], "stats": {}}],
                "trades": [{"number": 1, "backend": "fx-next-engine", "net_r": 0.5}], "trade_count": 1}
    import fx.external.fx_next_backend as backend
    monkeypatch.setattr(backend, "run_rule_yaml", fake)
    server = _server(tmp_path, tmp_path / "data")
    rec = ev.validate(server, {"mode": "fx-next-engine", "rule_yaml": RULE, "segment": "custom",
                               "start": "2019-03-01", "end": "2019-03-31", "tier": "normal"})
    assert rec["mode"] == "fx-next-engine" and rec["backend"] == "fx-next-engine"
    assert rec["fingerprints"]["lock_sha256"] == "l" * 64 and rec["fingerprints"]["rule_sha256"] == "r" * 64
    assert any("不與本機結果混排" in x for x in rec["limitations"])
    assert any("不進篩選排名" in x for x in rec["limitations"])
    assert calls[0]["segments"] is SEGMENTS and calls[0]["data_dir"] == tmp_path / "data"
    listed = ev.list_validations(server)
    assert listed[0]["mode"] == "fx-next-engine"
    # 完整調參段：結束日留出期末延伸
    ev.validate(server, {"mode": "fx-next-engine", "rule_yaml": RULE, "segment": "tune"})
    assert calls[1]["end"] == pd.Timestamp("2020-12-30", tz="UTC")


def test_engine_mode_refuses_validation_segment_and_missing_env_without_500(tmp_path, monkeypatch):
    import fx.web.external_validation as ev
    from fx.web.server import ApiError, Handler
    from io import BytesIO
    server = _server(tmp_path, tmp_path / "data")
    with pytest.raises(ValueError):
        ev.validate(server, {"mode": "fx-next-engine", "rule_yaml": RULE, "segment": "validate"})
    with pytest.raises(ValueError, match="調參段"):
        ev.validate(server, {"mode": "fx-next-engine", "rule_yaml": RULE, "segment": "custom",
                             "start": "2021-02-01", "end": "2021-03-01"})
    # venv 不存在 → 422 與可操作提示
    settings, _, py = _fake_env(tmp_path)
    py.unlink()
    import fx.data.config as config
    real = config.settings()
    monkeypatch.setattr(config, "settings", lambda: {**real, "fx_next_backend": settings["fx_next_backend"]})
    payload = json.dumps({"mode": "fx-next-engine", "rule_yaml": RULE, "segment": "custom",
                          "start": "2019-03-01", "end": "2019-03-31"}).encode()
    h = object.__new__(Handler)
    h.server = server
    h.headers = {"Host": "localhost", "Content-Type": "application/json", "Content-Length": str(len(payload)),
                 "X-FX-Token": "t"}
    h.rfile = BytesIO(payload)
    with pytest.raises(ApiError) as exc:
        Handler._api(h, "POST", "/api/external-validation", {})
    assert exc.value.status == 422 and "setup_fx_next_backend.py" in str(exc.value)
    status, state = Handler._api(h, "GET", "/api/external-validation/fx-next-engine", {})
    assert status == 200 and state["ready"] is False and state["problems"]


def test_inbox_keeps_engine_results_in_their_own_block():
    js = (Path(fnb.__file__).resolve().parents[1] / "web" / "static" / "js" / "inbox.js").read_text(encoding="utf-8")
    assert 'row.mode !== "fx-next-engine"' in js and 'row.mode === "fx-next-engine"' in js
    assert "另一引擎・不與本機結果混排" in js and "不進篩選排名" in js


def test_inbox_engine_block_dom_hint_and_separate_history():
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from m6_dom import run_dom
    run_dom("common.js", "inbox.js", code=r'''
location.hash = "#/inbox/external";
FX.setTitle = () => {};
FX.get = async path => {
  if (path.endsWith("/capabilities")) return {};
  if (path === "/api/external-validation/fx-next-engine") return {ready: false, problems: ["請在專案根目錄執行建置腳本"]};
  if (path === "/api/external-validation") return {validations: [
    {id: "11111111-1111-1111-1111-111111111111", mode: "fx-next-engine", backend: "fx-next-engine", tier: "normal",
     symbol: "EURUSD", segment: "tune", trade_count: 7, net_r_total: 1.5},
    {id: "22222222-2222-2222-2222-222222222222", mode: "fx-next", tier: "normal", symbol: "EURUSD", timeframe: "H1",
     trade_count: 3, net_r_total: 0.5}]};
  return {records: []};
};
FX.post = async (...args) => { throw new Error("unexpected write: " + args[0]); };
FX.views.inbox(main);
await flush();
const blocks = main.querySelectorAll(".external-engine");
assert.equal(blocks.length, 3);
const form = blocks[0];
assert.ok(form.textContent.includes("fx-next 原引擎（另一引擎）") && form.textContent.includes("請在專案根目錄執行建置腳本"));
assert.equal(form.querySelector('button[type="submit"]').disabled, true);
const engineHistory = blocks[1].textContent;
assert.ok(engineHistory.includes("fx-next 原引擎記錄") && engineHistory.includes("7"));
const local = main.querySelectorAll("section.external-list")[0].textContent;
assert.ok(local.includes("最近本機驗證") && !local.includes("fx-next-engine"));
assert.ok(!/\/api\//.test(main.textContent));
''')
