"""策略排序頁：接口（臨時策略目錄、合成篩選記錄）與前端接線。"""
from __future__ import annotations

import http.client
import json
import threading

import pytest

from fx.web.server import STATIC_DIR, make_server
from test_selector_stability import _rng_months, _series, _write


@pytest.fixture
def srv(tmp_path):
    _write(tmp_path, "stable", _series(_rng_months(1, 5, 1)))
    _write(tmp_path, "noisy", _series(_rng_months(2, 0.2, 30)), passed=False)
    sdir = tmp_path / "strategies"
    s = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments={}, symbols=[],
                    registry={}, strategies_dir=sdir, token="T")
    th = threading.Thread(target=s.serve_forever, daemon=True)
    th.start()
    yield s
    s.shutdown()
    s.jobs.shutdown()
    s.server_close()


def _get(srv, path):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    c.request("GET", path, headers={"Host": f"127.0.0.1:{srv.server_address[1]}"})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


def test_default_pool_only_passed(srv):
    status, body = _get(srv, "/api/selector/stability")
    d = json.loads(body)
    assert status == 200 and d["pool"] == "first_round_passed"
    assert [r["code"] for r in d["ranking"]] == ["stable"]


def test_all_includes_failed(srv):
    status, body = _get(srv, "/api/selector/stability?all=1&k=2")
    d = json.loads(body)
    assert status == 200 and d["pool"] == "all_screened_research"
    assert {r["code"] for r in d["ranking"]} == {"stable", "noisy"}
    assert len(d["warnings"]) == 2


@pytest.mark.parametrize("k", ["0", "11", "abc"])
def test_bad_k_is_400(srv, k):
    assert _get(srv, "/api/selector/stability?k=" + k)[0] == 400


def test_empty_pool_ok(tmp_path):
    (tmp_path / "strategies").mkdir()
    s = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments={}, symbols=[],
                    registry={}, strategies_dir=tmp_path / "strategies", token="T")
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        status, body = _get(s, "/api/selector/stability")
        assert status == 200 and json.loads(body)["candidates"] == 0
    finally:
        s.shutdown(); s.jobs.shutdown(); s.server_close()


def test_page_is_wired():
    assert (STATIC_DIR / "js" / "selector.js").is_file()
    assert "/static/js/selector.js" in (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    common = (STATIC_DIR / "js" / "common.js").read_text(encoding="utf-8")
    assert 'seg[0] === "selector"' in common and "FX.views.selector" in (STATIC_DIR / "js" / "selector.js").read_text(encoding="utf-8")
    assert "#/selector" in (STATIC_DIR / "js" / "core.js").read_text(encoding="utf-8")
    js = (STATIC_DIR / "js" / "selector.js").read_text(encoding="utf-8")
    assert "目前沒有通過第一輪的策略，可切換到研究用檢視方法" in js
    assert "§" not in js


def test_filter_isolated_by_symbol_in_cache(srv):
    _write(srv.app.strategies_dir.parent, "gold", _series(_rng_months(3, 1, 4)), symbol="XAUUSD")
    for symbol, expected in (("", ["gold", "stable"]), ("EURUSD", ["stable"]),
                             ("XAUUSD", ["gold"]), ("eurusd", ["stable"])):
        status, raw = _get(srv, "/api/selector/stability?symbol=" + symbol)
        data = json.loads(raw)
        assert status == 200 and sorted(r["code"] for r in data["ranking"]) == expected
        assert data["symbol_counts"] == {"EURUSD": 1, "XAUUSD": 1}
        assert data["symbol"] == (symbol.upper() or None)
    assert _get(srv, "/api/selector/stability?symbol=USDJPY")[0] == 400
    assert _get(srv, "/api/selector/stability?symbol=../")[0] == 400
