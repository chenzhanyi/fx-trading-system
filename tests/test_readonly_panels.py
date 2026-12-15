"""Exercise console registration without binding a socket or starting any workers."""
from pathlib import Path
import secrets
from types import SimpleNamespace

import pytest

from fx.web.server import Handler, TOKEN_HEADER


@pytest.mark.parametrize("route,key", [("state", "workstations"), ("shadow-overlap", "available")])
def test_diagnostic_routes_require_page_auth_and_never_admit_work(tmp_path, route, key):
    tmp_path = tmp_path / "empty-data"
    request = Handler.__new__(Handler)
    request.server = SimpleNamespace(app=SimpleNamespace(data_dir=tmp_path), token=secrets.token_hex())
    request.headers = {"Host": "127.0.0.1"}
    request.path = "/api/diag/" + route
    replies = []
    request._json = lambda code, result: replies.append((code, result))
    request._dispatch("GET")
    assert replies.pop()[0] == 403
    request.headers[TOKEN_HEADER] = request.server.token
    request._dispatch("POST")
    assert replies.pop()[0] == 405
    request._dispatch("GET")
    status, response = replies.pop()
    assert status == 200 and isinstance(response[key], list)
    if route == "shadow-overlap":
        request.path += "?pipelines=a%2Cb"
        request._dispatch("GET")
        assert replies.pop()[1]["selected"] == ["a", "b"]
        request.path = "/api/diag/shadow-overlap?pipelines=..%2Fb"
        request._dispatch("GET")
        assert replies.pop()[0] == 400
    assert not tmp_path.exists()


@pytest.mark.parametrize("page,module", [("system", "state_overview"), ("shadow", "shadow_overlap")])
def test_diagnostic_panels_mount_on_their_pages_and_use_plain_labels(page, module):
    static = Path(__file__).parents[1] / "src/fx/web/static"
    index = (static / "index.html").read_text()
    assert index.index(f"/static/js/{module}.js") < index.index(f"/static/js/{page}.js")
    assert "section#" + module.replace("_", "-") in (static / "js" / f"{page}.js").read_text()
    script = (static / "js" / f"{module}.js").read_text()
    for line in script.splitlines():
        if "/api/" in line:
            assert "FX.get(" in line or "const path =" in line
    assert not any(term in script for term in ("SQLite", "WAL", "JSONL", "pending_groups", "§", "機制"))
