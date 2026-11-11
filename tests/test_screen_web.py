"""分析平台的「策略篩選」頁：只讀篩選記錄；驗證段的數字只在門 5 跑過後給。"""
from __future__ import annotations

import http.client
import json
import threading

import pytest

from fx.data import config
from fx.screen.core import make_ctx, screen
from fx.web import api
from fx.web.api import ApiError, App
from fx.web.server import make_server

from screen_util import CFG, EDGE, FLAT, SEGS, edit_file, make_data, make_strategy


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("screen_web")
    make_data(tmp / "edge", EDGE)
    make_data(tmp / "flat", FLAT)
    root = tmp / "strategies"
    for c in ("good_a", "good_b", "loser", "never", "zz_changed"):
        make_strategy(root, c)
    make_strategy(root, "draft", frozen=False)

    def go(data, codes, summary):
        ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=data, cache_dir=tmp / "cache", workers=1, progress=lambda *_: None)
        screen([root / c for c in codes], ctx=ctx, validation_log=tmp / "v.log",
               summary_path=(root / "_篩選總表.json") if summary else None)
    go(tmp / "edge", ["good_a", "good_b", "zz_changed"], True)
    go(tmp / "flat", ["loser"], False)
    edit_file(root / "zz_changed" / "strategy.py", 'title = "測試優勢策略"', 'title = "改過"')
    app = App(runs_dir=tmp / "runs", data_dir=tmp, segments=SEGS, symbols=config.symbols(), registry={},
              strategies_dir=root)
    return app


def test_list(site):
    st, body = api.screen_list(site)
    rows = {r["code"]: r for r in body["strategies"]}
    assert set(rows) == {"good_a", "good_b", "loser", "never", "zz_changed", "draft"}
    assert rows["good_a"]["gates"] == ["pass"] * 5 and rows["good_a"]["correlation"]["label"] == "保留"
    assert "與 good_a 高度相關" in rows["good_b"]["correlation"]["label"]
    assert rows["loser"]["gates"] == ["pass", "fail", "unchecked", "unchecked", "unchecked"]
    assert rows["never"]["gates"] == ["not_run"] * 5 and rows["never"]["record_state"] == "none"
    assert rows["zz_changed"]["record_state"] == "stale" and rows["zz_changed"]["freeze"]["status"] == "mismatch"
    assert rows["zz_changed"]["correlation"] is None
    assert rows["draft"]["freeze"]["status"] == "unfrozen" and rows["draft"]["name"].startswith("測試優勢策略")


def test_detail_hides_validation_unless_run(site):
    _, good = api.screen_detail(site, "good_a")
    g5 = good["record"]["gates"]["5"]
    assert g5["status"] == "pass" and g5["n_trades"] == 21 and "validate" in good["record"]["ranges"]
    assert good["record"]["gates"]["4"]["neighbors"] and len(good["record"]["gates"]["3"]["tiers"]) == 3
    _, lose = api.screen_detail(site, "loser")
    assert lose["record"]["gates"]["5"] == {"id": 5, "name": "驗證段", "status": "unchecked"}
    assert "validate" not in lose["record"]["ranges"]
    _, never = api.screen_detail(site, "never")
    assert never["record"] is None


@pytest.mark.parametrize("bad,status", [("../x", 400), ("Bad", 400), ("nope", 404)])
def test_detail_bad_code(site, bad, status):
    with pytest.raises(ApiError) as e:
        api.screen_detail(site, bad)
    assert e.value.status == status


def test_http_routes_and_no_trigger(site):
    srv = make_server(0, runs_dir=site.runs_dir, data_dir=site.data_dir, segments=SEGS, symbols=config.symbols(),
                      registry={}, strategies_dir=site.strategies_dir)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        def req(method, path):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request(method, path, body=b"{}" if method == "POST" else None,
                      headers={"Content-Type": "application/json"} if method == "POST" else {})
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")
        assert req("GET", "/api/screen")[0] == 200
        st, body = req("GET", "/api/screen/good_a")
        assert st == 200 and body["record"]["passed"]
        assert req("GET", "/api/screen/..%2Fx")[0] == 400
        assert req("POST", "/api/screen")[0] == 405           # 平台不觸發篩選
    finally:
        srv.shutdown()
        srv.server_close()
