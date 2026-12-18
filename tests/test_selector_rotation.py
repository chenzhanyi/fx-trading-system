"""Causal, read-only selector rotation with completely synthetic local ledgers."""
import http.client
import json
import sqlite3
import threading
from contextlib import closing
from copy import deepcopy

import pytest

from fx.cli import main
from fx.selector.rotation import Trial, query, simulate
from fx.shadow.readonly import LedgerReadError
from fx.web.server import make_server
from test_shadow_overlap import day, files, pipeline, write_journal


def fill(d, pips, *, signal=None):
    return dict(signal_time=day(signal or d), entry_time=day(d), exit_time=day(d), pnl_pips=pips)


def pipe(name, *trades):
    return dict(pipeline(name, day(1), day(20), *trades), orders=[],
                execution=dict(position=None, order=None, pending=None, n_closed=len(trades)))


def pool():
    return [pipe("a", fill(2, 3), fill(3, 1), fill(4, -5), fill(5, 1)),
            pipe("b", fill(2, 1), fill(3, 5), fill(4, 3), fill(5, -2))]


SPEC = Trial(1, 1, 0, 0)


def test_decision_uses_only_previous_closed_minute_and_three_synchronized_baselines():
    data = pool()
    copy = deepcopy(data)
    result = simulate(data, SPEC)
    assert data == copy
    assert result["ok"] and result["evaluated_exits"] == 6
    assert result["fixed"] == "a" and result["switches"] == 2
    assert [d["selected"] for d in result["decisions"]] == ["a", "b", "b", "a"]
    assert result["decisions"][0]["at"] == "2026-01-02T00:01:00+00:00"
    assert result["methods"]["rotation"] == 1 + 3 - 2
    assert result["methods"]["fixed"] == 1 - 5 + 1
    assert result["methods"]["equal_all"] == (1 + 5 - 5 + 3 + 1 - 2) / 2
    assert result["methods"]["random_p05"] < result["methods"]["random_p95"]
    assert simulate(list(reversed(data)), SPEC) == result
    data[1]["trades"][-1]["pnl_pips"] = 1e5
    assert simulate(data, SPEC)["decisions"][:-1] == result["decisions"][:-1]


def test_no_future_sample_selection_and_exact_hold_buffer_boundaries():
    a, b = pool()
    r = simulate([a, b], Trial(1, 2, 1, 0))
    assert r["decisions"][0]["selected"] == "b" and len(r["decisions"]) == 3
    r = simulate([a, b], Trial(2, 2, 1, 0))
    assert r["decisions"][0]["scores"] == {"a": 2, "b": 3}
    r = simulate([a, b], Trial(1, 1, 2, 0))
    assert r["decisions"][1]["reason"] == "未滿最短持有期"
    assert r["decisions"][2]["reason"] == "切換管道"
    r = simulate([a, b], Trial(1, 1, 0, 4))
    assert r["decisions"][1]["reason"] == "未超過切換差距"
    assert r["decisions"][2]["selected"] == "b"


@pytest.mark.parametrize("key", ["position", "order", "pending"])
def test_outstanding_locks_no_retrospective_takeover_or_use_of_open_pl(key):
    a = pipe("a", fill(2, 2), fill(3, -1), fill(4, -2))
    b = pipe("b", fill(2, 1))
    b["execution"][key] = {"signal_time": day(3), "pnl_pips": 10000}
    result = simulate([a, b], SPEC)
    assert result["outstanding"] and result["blocked_events"] == 2
    assert result["switches"] == 0 and result["methods"]["rotation"] == -3
    # On a longer ledger the original signal moves to history, leaving the prefix unchanged.
    b["execution"][key] = None
    b["trades"].append(fill(7, 55, signal=3))
    future = simulate([a, b], SPEC)
    assert future["decisions"][:1] == result["decisions"]
    assert future["decisions"][1]["at"].startswith("2026-01-07")
    assert future["methods"]["rotation"] == -3


def test_warmup_crossing_start_orders_and_cutoff_inside_trade():
    a = pipe("a", fill(3, 300, signal=1), fill(4, 1), fill(6, 2), fill(9, -11, signal=7))
    b = pipe("b", fill(4, 2), fill(7, -6), fill(8, 1))
    b.update(start=day(2), latest_bar=day(8))
    b["orders"] = [dict(signal_time=day(5), end_time=day(7))]
    result = simulate([a, b], SPEC)
    assert result["outstanding"] and result["switches"] == 0
    assert result["pipelines"][0]["closed"] == 2 and result["blocked_events"] == 2
    assert len(result["decisions"]) == 1 and result["methods"]["rotation"] == -5
    assert result["decisions"][0]["scores"] == {"a": 1, "b": 2}


def test_short_incomplete_or_mixed_never_silently_drop_a_pipeline():
    a, b = pool()
    assert simulate([a, b, pipe("c")], SPEC)["methods"] is None
    assert not simulate([a, b], Trial(4, 4, 0, 0))["ok"]
    assert "共同" in simulate([a, dict(b, start=day(22))], SPEC)["reason"]
    for items in ([a], [a, a], [a, dict(b, symbol="XAUUSD")]):
        with pytest.raises(ValueError):
            simulate(items, SPEC)
    for bad in (dict(fill(3, 2), exit_time=day(2)), fill(3, float("nan")), fill(3, True), {}):
        with pytest.raises(LedgerReadError):
            simulate([a, pipe("bad", bad)], SPEC)


@pytest.mark.parametrize("args", [(0, 0, 0, 0), (3, 2, 3, 0), (1, 1, -1, 0), (1, 2, 3, -1),
                                  (1, 2, 3, float("inf")), (1, 2, 3, float("nan")), (True, 1, 0, 1)])
def test_no_default_or_invalid_threshold(args, tmp_path):
    with pytest.raises(ValueError):
        Trial(*args)
    with pytest.raises(ValueError):
        query(tmp_path, {"pipelines": "a,b"})


def journal(root, item):
    path = write_journal(root, item)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE pipeline SET status=?", (json.dumps(dict(state="current", execution=item["execution"])),))
    return path


def test_sqlite_cli_and_console_agree_without_writing_even_with_wal(tmp_path, monkeypatch, capsys):
    root = tmp_path / "data" / "shadow"
    monkeypatch.setenv("FX_DATA_DIR", str(root.parent))
    paths = [journal(root, p) for p in pool()]
    server = make_server(0, runs_dir=tmp_path / "runs", data_dir=root.parent, segments={}, symbols=[],
                         registry={}, strategies_dir=tmp_path / "strategies", token="T")
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def request(path="", method="GET", token="T"):
        with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as c:
            c.request(method, "/api/diag/selector-rotation" + path, headers={"X-FX-Token": token})
            r = c.getresponse()
            return r.status, json.loads(r.read())

    params = "?pipelines=a,b&window=1&min_trades=1&hold_days=0&buffer_pips=0"
    try:
        with closing(sqlite3.connect(paths[0])) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE ledger SET row=? WHERE kind='trades' AND seq=1", (json.dumps(fill(3, 9)),))
            writer.commit()
            before = [files(p.parent) for p in paths]
            assert request(token="x")[0] == 403
            assert request(method="POST")[0] == 405
            assert len(request()[1]["available"]) == 2
            assert request("?pipelines=a,b")[0] == 400
            assert request(params.replace("a,b", "../x,b"))[0] == 400
            status, result = request(params)
            assert status == 200 and result["ok"] and result["methods"]["fixed"] == 5
            main(["selector", "rotation", "a", "b", "--window", "1", "--min-trades", "1",
                  "--hold-days", "0", "--buffer-pips", "0", "--json"])
            assert json.loads(capsys.readouterr().out) == result
            assert [files(p.parent) for p in paths] == before
            writer.execute("DELETE FROM ledger WHERE seq=1")
            writer.commit()
            assert request(params)[0] == 503
    finally:
        server.shutdown()
        server.jobs.shutdown()
        server.server_close()


@pytest.mark.parametrize("via", ["env", "settings"])
def test_selector_rotation_respects_custom_shadow_dir(tmp_path, monkeypatch, capsys, via):
    from fx.data import config

    custom = tmp_path / "custom_shadow"
    empty_data = tmp_path / "empty_data"
    empty_data.mkdir()
    for p in pool():
        journal(custom, p)

    base_settings = config.settings()
    if via == "env":
        monkeypatch.setenv("FX_SHADOW_DIR", str(custom))
        console_opts = None
    else:
        monkeypatch.delenv("FX_SHADOW_DIR", raising=False)
        patched = {**base_settings, "shadow": {**(base_settings.get("shadow") or {}), "directory": str(custom)}}
        monkeypatch.setattr(config, "settings", lambda: patched)
        console_opts = {"settings": patched}

    server = make_server(0, runs_dir=tmp_path / "runs", data_dir=empty_data, segments={}, symbols=[],
                         registry={}, strategies_dir=tmp_path / "strategies", token="T",
                         console_opts=console_opts)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as c:
            c.request("GET", "/api/diag/selector-rotation?pipelines=a,b&window=1&min_trades=1&hold_days=0&buffer_pips=0",
                      headers={"X-FX-Token": "T"})
            r = c.getresponse()
            assert r.status == 200
            web_result = json.loads(r.read())
        main(["selector", "rotation", "a", "b", "--window", "1", "--min-trades", "1",
              "--hold-days", "0", "--buffer-pips", "0", "--json"])
        cli_result = json.loads(capsys.readouterr().out)
        assert web_result["ok"] and cli_result == web_result
    finally:
        server.shutdown()
        server.jobs.shutdown()
        server.server_close()
