"""Common-calendar shadow statistics and on-disk read-only evidence."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.shadow import overlap, readonly
from fx.web import shadow_overlap
from fx.web.api import ApiError


def trade(entry, exit_, pips, usd, cost=1.0, **extra):
    return {"entry_time": entry, "exit_time": exit_, "pnl_pips": pips,
            "pnl_usd": usd, "cost_usd": cost, **extra}


def day(day_number):
    return f"2026-01-{day_number:02d}T00:00:00Z"


def pipeline(name, start, latest, *trades):
    return {"id": name, "start": start, "latest_bar": latest,
            "symbol": "EURUSD", "trades": list(trades)}


def write_journal(root, item):
    directory = root / item["id"]
    directory.mkdir(parents=True)
    path = directory / "ledger.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE pipeline(id INTEGER PRIMARY KEY, config TEXT, strategy BLOB, status TEXT);
            CREATE TABLE bars(time INTEGER PRIMARY KEY, row TEXT);
            CREATE TABLE ledger(kind TEXT, seq INTEGER, row TEXT, PRIMARY KEY (kind, seq));
        """)
        config = {key: item[key] for key in ("id", "symbol", "start")}
        status = {"state": "current", "as_of": day(31), "position": {"unrealized_usd": 9999}}
        db.execute("INSERT INTO pipeline VALUES(1, ?, NULL, ?)", (json.dumps(config), json.dumps(status)))
        if item["latest_bar"]:
            db.execute("INSERT INTO bars VALUES(?, '{}')", (pd.Timestamp(item["latest_bar"]).value,))
        for seq, fill in enumerate(item["trades"]):
            db.execute("INSERT INTO ledger VALUES('trades', ?, ?)", (seq, json.dumps(fill)))
    return path


def files(directory):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in directory.iterdir() if p.is_file()}


def test_complete_lifecycles_inclusive_endpoints_partials_and_trade_costs():
    first = pipeline("first", day(1), day(30),
                     trade(day(1), day(6), 400, 400),  # entered before the shared start
                     trade(day(8), day(19), -7, -12, 2),
                     trade(day(5), day(7), 5, 10, 3, partial_exits=[
                         {"time": day(6), "pnl_usd": 20, "cost_usd": 1}]),
                     trade(day(17), day(20), -300, -300))  # closed after the shared end
    second = pipeline("second", "2026-01-05T08:00:00+08:00", day(19), trade(day(5), day(19), 0, 0))
    result = overlap.compare([first, second])
    assert result["comparable"] and result["days"] == 14 and not result["reasons"]
    assert result["start"] == "2026-01-05T00:00:00+00:00"
    assert result["end"] == "2026-01-19T00:00:00+00:00"
    assert result["rows"][0]["metrics"] == {"n_trades": 2, "win_rate": 0.5, "expectancy_pips": -1,
                                            "expectancy_usd": -1, "max_drawdown_usd": 22, "cost_usd": 5}
    assert result["rows"][1]["metrics"]["win_rate"] == 0  # a scratch is not a win


def test_short_or_empty_sample_has_reasons_and_no_fabricated_expectancy():
    a = pipeline("a", day(5), day(19), trade(day(5), day(5), -2, -3))
    b = pipeline("b", day(4), "2026-01-18T23:59:00Z", trade(day(4), day(10), 2, 3))
    result = overlap.compare([a, b])
    assert result["comparable"] is False
    assert any("14 天" in r for r in result["reasons"])
    assert any("b" in r and "沒有完整" in r for r in result["reasons"])
    assert result["rows"][0]["metrics"]["max_drawdown_usd"] == 3
    assert result["rows"][1]["metrics"] == {"n_trades": 0, "win_rate": None, "expectancy_pips": None,
                                            "expectancy_usd": None, "max_drawdown_usd": 0, "cost_usd": 0}


@pytest.mark.parametrize("b,message", [
    (pipeline("b", day(20), day(21)), "沒有重疊"),
    (pipeline("b", day(5), None), "尚無已記錄行情"),
    (pipeline("b", None, day(15)), "尚無實際加入時間"),
    (pipeline("b", "2026-01-03", day(15)), "時間無效"),
])
def test_one_unavailable_pipe_prevents_comparing_only_the_remaining_subset(b, message):
    result = overlap.compare([pipeline("a", day(1), day(15)), pipeline("c", day(1), day(19)), b])
    assert result["comparable"] is False and result["start"] is None
    assert any(message in r for r in result["reasons"])
    assert all(row["metrics"] is None for row in result["rows"])


def test_invalid_trade_is_not_silently_counted_as_flat_or_discarded():
    bad = trade(day(2), day(3), 1, 4, float("nan"))
    result = overlap.compare([pipeline("a", day(1), day(21), bad), pipeline("b", day(1), day(21))])
    assert not result["comparable"]
    assert result["rows"][0]["metrics"] is None
    assert "a" in result["reasons"][0] and "成本" in result["reasons"][0]


def test_read_committed_wal_no_source_writes_and_current_bar_not_status_cursor(tmp_path):
    root = tmp_path / "shadow"
    path = write_journal(root, pipeline("demo", day(1), day(2)))
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO bars VALUES(?, '{}')", (pd.Timestamp(day(21)).value,))
        writer.execute("INSERT INTO ledger VALUES('trades', 0, ?)", (json.dumps(trade(day(3), day(4), 1, 2)),))
        writer.commit()
        writer.execute("INSERT INTO bars VALUES(?, '{}')", (pd.Timestamp(day(24)).value,))
        assert Path(str(path) + "-wal").stat().st_size > 0
        before = files(path.parent)
        meta = readonly.read_pipeline(root, "demo")
        assert pd.Timestamp(meta["latest_bar"]) == pd.Timestamp(day(21))
        assert meta["state"] == "current" and meta["trades"] == []
        fills = readonly.read_pipeline(root, "demo", include_trades=True)["trades"]
        assert len(fills) == 1 and fills[0]["pnl_usd"] == 2
        assert files(path.parent) == before
    before = files(path.parent)
    assert pd.Timestamp(readonly.read_pipeline(root, "demo")["latest_bar"]) == pd.Timestamp(day(21))
    assert files(path.parent) == before


def test_cli_and_web_comparison_share_ledger_results(tmp_path, monkeypatch, capsys):
    from fx.cli import main
    root = tmp_path / "data" / "shadow"
    a = pipeline("demo-a", day(1), day(23), trade(day(4), day(5), 0.4, 4.0, 0.3))
    for item in [a, {**a, "id": "demo-b"}]:
        write_journal(root, item)
    server = SimpleNamespace(app=SimpleNamespace(data_dir=root.parent))
    monkeypatch.setenv("FX_SHADOW_DIR", str(root))
    listing = shadow_overlap.overview(server, {})
    assert listing["available"] == ["demo-a", "demo-b"] and listing["selected"] == []
    report = shadow_overlap.overview(server, {"pipelines": "demo-b,demo-a,demo-b"})
    assert report["selected"] == ["demo-b", "demo-a"] and report["comparable"]
    main(["shadow", "overlap", "demo-b", "demo-a", "--json"])
    assert json.loads(capsys.readouterr().out) == report
    main(["shadow", "overlap"])
    printed = capsys.readouterr().out
    assert all(label in printed for label in ["可比較", "UTC", "demo-a", "demo-b", "期望", "回撤", "成本"])


def test_missing_corrupt_and_symlinked_journal_are_never_opened_or_created(tmp_path):
    root = tmp_path / "shadow"
    server = SimpleNamespace(app=SimpleNamespace(data_dir=tmp_path))
    assert not shadow_overlap.overview(server, {})["available"] and not root.exists()
    good = write_journal(root, pipeline("good", day(1), day(20)))
    broken = root / "broken"
    broken.mkdir()
    (broken / "ledger.sqlite3").write_bytes(b"corrupt")
    (root / "linked").symlink_to(good.parent, target_is_directory=True)
    linked_file = root / "file"
    linked_file.mkdir()
    (linked_file / "ledger.sqlite3").symlink_to(good)
    assert readonly.pipeline_ids(root) == ["broken", "good"]
    for name in ["linked", "file", "../good", "missing"]:
        with pytest.raises(readonly.LedgerReadError):
            readonly.read_pipeline(root, name)
    assert not (root / "missing").exists()
    with pytest.raises(ApiError) as error:
        shadow_overlap.overview(server, {"pipelines": "good,../good"})
    assert error.value.status == 400
    report = shadow_overlap.overview(server, {"pipelines": ["broken,good"]})
    assert report["comparable"] is False and any("broken" in r for r in report["reasons"])
    Path(str(good) + "-wal").symlink_to(broken / "ledger.sqlite3")
    with pytest.raises(readonly.LedgerReadError):
        readonly.read_pipeline(root, "good")


def test_shadow_comparison_card_select_and_refresh():
    from m6_dom import run_dom
    run_dom("common.js", "shadow_overlap.js", code=r"""
const host = FX.h("section#shadow-overlap");
main.append(host);
const calls = [];
let late = false;
FX.get = async (url, options) => {
  assert.equal(options.token, true);
  calls.push(url);
  const selected = new URL(url, "http://localhost").searchParams.get("pipelines")?.split(",") || [];
  const rows = selected.map((id) => ({id, symbol:"EURUSD", metrics: {n_trades:2, win_rate:0.5,
    expectancy_pips:1, expectancy_usd:4, max_drawdown_usd:7, cost_usd:2}}));
  return {available:["alpha","beta","gamma"], selected, rows, comparable:selected.length >= 2 && !late,
    reasons:late ? ["共同時段少於 14 天"] : [], start:"2026-01-01T00:00:00+00:00", end:"2026-01-31T00:00:00+00:00"};
};
await window.loadShadowOverlap();
assert.match(text(host), /請勾選至少兩條/);
const boxes = host.querySelectorAll("input");
assert.equal(boxes.length, 3);
for (const input of boxes.slice(0, 2)) {
  input.checked = true;
  input.dispatchEvent(new Event("change"));
}
await flush();
assert.deepEqual(new URL(calls.at(-1), "http://localhost").searchParams.get("pipelines"), "alpha,beta");
assert.match(text(host), /最大已實現回撤/);
assert.match(text(host), /50.0%/);
late = true;
findText(host, "button", "重新整理").click();
await flush();
assert.match(text(host), /不足以比較/);
assert.match(text(host), /少於 14 天/);
assert.equal(boxes[2].checked, false);
findText(host, "button", "全選").click();
await flush();
assert.equal(new URL(calls.at(-1), "http://localhost").searchParams.get("pipelines"), "alpha,beta,gamma");
assert.ok(boxes.every((box) => box.checked));
""")
