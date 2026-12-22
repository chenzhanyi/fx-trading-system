"""策略生成工具跟上新能力：verify 的截斷點與成交指紋、sample 的抽查文件、ctx 屬性的靜態檢查、
系統代碼改過而成交不變時 verify 確認指紋（lint 警告消失、版本不動）。"""
import json

import pandas as pd
import pytest

from fx.data import config
from fx.stratgen.freeze import freeze, freeze_status, read_freeze
from fx.stratgen.lint import lint
from fx.stratgen.sample import sample
from fx.stratgen.verify import _jsonable_trades, cut_points, verify

from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo, edit, errs, warns

SPEC = config.symbol("EURUSD")
START, END = "2024-03-11", "2024-03-30"
U = lambda x: pd.Timestamp(x, tz="UTC")  # noqa: E731


@pytest.fixture(scope="module")
def m1():
    return random_walk_m1(start="2024-03-01", days=30, seed=21)


@pytest.fixture
def d(tmp_path):
    return copy_demo(tmp_path)


def run_verify(d, m1):
    return verify(d, START, END, m1=m1, segments=SYNTH_TUNE, spec=SPEC, progress=lambda *_: None)


def use_new_caps(d):
    """把示例改成：交叉時掛突破單（2 次判定內有效）；反向交叉先平一半、再交叉才全平。"""
    edit(d, "from fx.backtest.strategy import Close, Open", "from fx.backtest.strategy import Close, Open, PlaceOrder",
         file="strategy.py")
    edit(d, '''                return Close("反向交叉", indicators=snap)            # [X2]''',
         '''                if not pos.partial_exits:
                    return Close("反向交叉", indicators=snap, fraction=0.5)     # [X2]
                return Close("反向交叉", indicators=snap)            # [X2]''', file="strategy.py")
    edit(d, '''            return Open("long", stop=c[-1] - dist, target=c[-1] + p["rr"] * dist,       # [S1] [X1]
                        indicators=snap)''', '''            return PlaceOrder("stop", "long", c[-1] + dist * 0.5, c[-1] - dist,          # [S1]
                              target=c[-1] + p["rr"] * dist, expire_bars=2, indicators=snap)     # [X1]''',
         file="strategy.py")
    edit(d, '''        return Open("short", stop=c[-1] + dist, target=c[-1] - p["rr"] * dist,          # [S1] [X1]
                    indicators=snap)''', '''        return PlaceOrder("limit", "short", c[-1] + dist * 0.5, c[-1] + dist * 2,       # [S1]
                          target=c[-1] - p["rr"] * dist, expire_bars=2, indicators=snap)         # [X1]''',
         file="strategy.py")


def test_verify_and_sample_cover_partials_and_orders(d, m1, tmp_path):
    use_new_caps(d)
    rep = lint(d)
    assert rep.ok, [i.msg for i in rep.issues]
    rec = run_verify(d, m1)
    assert rec["passed"], [c for c in rec["checks"] if not c["passed"]]
    assert rec["n_orders"] > 0 and rec["n_partial_exits"] > 0
    assert rec["truncation_partial_cuts"] >= 1 and rec["truncation_order_cuts"] >= 1
    trunc = {c["name"]: c["detail"] for c in rec["checks"]}["截斷測試"]
    assert "部分平倉之後仍持倉" in trunc and "掛單掛著尚未成交" in trunc
    path = sample(d, 6, START, END, m1=m1, segments=SYNTH_TUNE, spec=SPEC, out_dir=tmp_path / "out")
    text = path.read_text(encoding="utf-8")
    assert "掛單觸發的 M1" in text and "掛單生效（這根起檢查）" in text
    assert "部分平倉成交那根 M1" in text and "| 分批平倉 |" in text and "| 入場方式 | 掛單" in text
    assert "×分批平倉" in text and "| 掛單 | 共" in text


def test_fingerprint_includes_orders_only_when_used():
    class R:
        trades, rejects, orders = [], [], []
    assert _jsonable_trades(R) == json.dumps({"trades": [], "rejects": []}, sort_keys=True)
    R.orders = [{"order_id": 1}]
    assert '"orders"' in _jsonable_trades(R)


def test_cut_points_partial_and_order():
    m1 = random_walk_m1(start="2024-03-04", days=3, gap_frac=0)
    trades = [{"signal_time": U("2024-03-05 10:00"), "entry_time": U("2024-03-05 10:00"),
               "exit_time": U("2024-03-05 13:00"), "exit_reason": "stop",
               "partial_exits": [{"time": U("2024-03-05 11:07")}, {"time": U("2024-03-05 12:59")}]}]
    orders = [{"placed_time": U("2024-03-05 15:15"), "end_time": U("2024-03-05 15:40")},
              {"placed_time": U("2024-03-05 16:00"), "end_time": U("2024-03-05 16:00")}]   # 生效那根就成交：切不到
    cuts = cut_points(m1, "M15", U("2024-03-04 12:00"), U("2024-03-07"), trades=trades, orders=orders)
    assert U("2024-03-05 11:08") in cuts and U("2024-03-05 13:00") in cuts
    assert U("2024-03-05 15:16") in cuts and U("2024-03-05 16:01") not in cuts
    base = cut_points(m1, "M15", U("2024-03-04 12:00"), U("2024-03-07"),
                      trades=[{k: v for k, v in trades[0].items() if k != "partial_exits"}])
    assert set(base) < set(cuts)


@pytest.mark.parametrize("legacy", [True, False])
def test_simulation_evidence_is_confirmed_only_on_original_trades_and_range(d, m1, legacy):
    from fx.stratgen.freeze import SIMULATION_FILE, deps_sha256
    from fx.stratgen.sheet import file_sha256

    verified = run_verify(d, m1)
    assert verified["deps"]["simulation_sha256"] == file_sha256(config.ROOT / SIMULATION_FILE)
    assert verified["deps"]["combined"] == deps_sha256()["combined"]
    freeze(d)
    path = d / "凍結.json"
    frozen = read_freeze(d)
    for record in (frozen["current"], frozen["history"][-1]):
        if legacy:
            del record["deps"]["simulation_sha256"]
        else:
            record["deps"]["simulation_sha256"] = "0" * 64
    path.write_text(json.dumps(frozen))
    status = freeze_status(d)
    assert bool(status.get("simulation_unverified")) == legacy
    assert status["deps_changed"] == ([] if legacy else [SIMULATION_FILE])
    assert warns(lint(d), "S18")
    other = verify(d, START, "2024-03-21", m1=m1, segments=SYNTH_TUNE, spec=SPEC, progress=lambda *_: None)
    assert "deps_confirmed" not in other and read_freeze(d) == frozen
    assert run_verify(d, m1)["deps_confirmed"] == [SIMULATION_FILE]
    current = read_freeze(d)["current"]
    assert current["deps"] == frozen["current"]["deps"] and current["version"] == 1
    assert current["deps_confirmed"]["deps"] == verified["deps"]
    assert freeze_status(d)["label"] == "已凍結 v1" and not warns(lint(d), "S18")


def test_freeze_rejects_outdated_simulation_receipt(d, m1):
    from fx.stratgen.freeze import FreezeRefused, VERIFY_NAME, freeze_eligibility
    verified = run_verify(d, m1)
    verified["deps"]["simulation_sha256"] = "0" * 64
    (d / VERIFY_NAME).write_text(json.dumps(verified))
    assert not freeze_eligibility(d)["eligible"]
    with pytest.raises(FreezeRefused, match="回測規則"):
        freeze(d)


def test_verify_confirms_changed_deps_without_version_bump(d, m1):
    run_verify(d, m1)
    freeze(d)
    p = d / "凍結.json"
    fz = json.loads(p.read_text(encoding="utf-8"))
    fz["current"]["deps"]["files"]["src/fx/backtest/engine.py"] = "0" * 64      # 模擬凍結之後引擎改過
    fz["history"][-1]["deps"]["files"]["src/fx/backtest/engine.py"] = "0" * 64
    p.write_text(json.dumps(fz), encoding="utf-8")
    assert any("engine.py" in m for m in warns(lint(d), "S18"))
    rec = run_verify(d, m1)
    assert rec["passed"] and rec["deps_confirmed"] == ["src/fx/backtest/engine.py"]
    fz2 = read_freeze(d)
    cur = fz2["current"]
    assert cur["version"] == 1 and cur["sheet_sha256"] == fz["current"]["sheet_sha256"]
    assert cur["deps"]["files"]["src/fx/backtest/engine.py"] == "0" * 64          # 凍結時的原記錄不動
    assert cur["deps_confirmed"]["deps"] == rec["deps"] and cur["deps_confirmed"]["trades_sha256"] == cur["trades_sha256"]
    assert fz2["history"][-1]["deps_confirmed"] == cur["deps_confirmed"]
    rep = lint(d)
    assert rep.ok and not warns(rep, "S18") and rep.freeze["label"] == "已凍結 v1"
    assert freeze_status(d)["label"] == "已凍結 v1" and freeze_status(d)["deps_changed"] == []
    rec2 = run_verify(d, m1)                                                     # 再跑一次：沒有可確認的
    assert rec2["passed"] and "deps_confirmed" not in rec2


@pytest.mark.parametrize("legacy", [True, False])
def test_verify_does_not_confirm_when_trades_differ(d, m1, monkeypatch, legacy):
    from fx.backtest.strategy import Context
    run_verify(d, m1)
    freeze(d)
    p = d / "凍結.json"
    fz = json.loads(p.read_text(encoding="utf-8"))
    if legacy:
        del fz["current"]["deps"]["simulation_sha256"]
    else:
        fz["current"]["deps"]["files"]["src/fx/indicators.py"] = "0" * 64
    p.write_text(json.dumps(fz), encoding="utf-8")
    monkeypatch.setattr(Context, "round_price", lambda self, x: float(x))
    rec = run_verify(d, m1)
    assert not rec["passed"] and "deps_confirmed" not in rec
    assert "deps_confirmed" not in read_freeze(d)["current"]
    assert freeze_status(d)["deps_changed"]


def test_ctx_attribute_whitelist(d):
    edit(d, "pos = ctx.position", "pos = ctx.position\n        _o, _c = ctx.order, ctx.closed_trades", file="strategy.py")
    assert lint(d).ok
    edit(d, "pos = ctx.position", "pos = ctx.position\n        _x = ctx.trades", file="strategy.py")
    rep = lint(d)
    assert any("ctx.trades" in m for m in errs(rep, "C09"))
