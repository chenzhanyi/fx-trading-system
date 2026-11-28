"""Read-only external artifact capability catalog UI and API coverage."""

import json
from types import SimpleNamespace

from fx.external.capabilities import capability_catalog
from fx.web.server import Handler
from m6_dom import run_dom


def test_external_capability_endpoint_is_read_only(tmp_path):
    handler = object.__new__(Handler)
    handler.server = SimpleNamespace(external_intake_root=tmp_path, gen=None)
    before = set(tmp_path.iterdir())
    status, payload = handler._external_intake("GET", "/api/inbox/external/capabilities")
    assert status == 200
    assert payload == capability_catalog()
    assert payload["schema"] == "engine_capabilities_v1"
    assert set(tmp_path.iterdir()) == before
    assert not (tmp_path / "data" / "external_intake").exists()


def test_external_artifacts_show_real_catalog_in_collapsible_before_import():
    catalog = json.dumps(capability_catalog(), ensure_ascii=False)
    run_dom("common.js", "inbox.js", code=f'''
location.hash = "#/inbox/external";
FX.setTitle = () => {{}};
const catalog = {catalog};
const methods = [];
FX.get = async path => {{ methods.push(["GET", path]);
  return path.endsWith("/capabilities") ? catalog : {{records: [], upload_max_files: 2, upload_max_kb: 10}};
}};
FX.post = async (...args) => {{ throw new Error("unexpected write: " + args[0]); }};
FX.views.inbox(main);
await flush();
const disclosure = main.querySelector("details.external-capabilities");
assert.ok(disclosure);
assert.equal(disclosure.open, false);
assert.ok(main.childNodes.indexOf(disclosure) < main.childNodes.indexOf(main.querySelector("form.external-upload")));
const fileInput = main.querySelector('input[type="file"]');
const selectedFiles = [{{name:"fixture.txt"}}];
fileInput.files = selectedFiles;
disclosure.open = true;
const content = disclosure.textContent;
assert.ok(content.includes("Open") && content.includes("direction"));
assert.ok(content.includes("PlaceOrder") && content.includes("掛單"));
assert.ok(content.includes("固定成本 (fixed)") && content.includes("固定手數 (fixed)") && content.includes("按風險定倉 (risk)"));
assert.ok(content.includes("使用行情買賣價 (data)") && content.includes("回撤掛單 (limit)") && content.includes("突破掛單 (stop)"));
assert.ok(content.includes("Open"));
assert.ok(content.includes("M1") && content.includes("EURUSD"));
assert.ok(content.includes(Object.values(catalog.indicators)[0]));
const hash = disclosure.querySelector('input[aria-label="完整依賴合併 SHA-256"]');
assert.ok(hash && hash.value === catalog.deps_combined && hash.hasAttribute("readonly"));
assert.deepEqual(methods, [["GET", "/api/inbox/external/capabilities"], ["GET", "/api/inbox/external"]]);
assert.equal(main.querySelector("form.external-upload").isConnected, true);
assert.equal(main.querySelector('input[type="file"]'), fileInput);
assert.equal(fileInput.files, selectedFiles);
''')


def test_external_catalog_load_error_is_localized_and_retryable():
    run_dom("common.js", "inbox.js", code=r'''
location.hash = "#/inbox/external";
FX.setTitle = () => {};
let attempts = 0;
FX.get = async path => {
  if (path.endsWith("/capabilities")) {
    attempts++;
    if (attempts === 1) throw new Error("離線");
    return {schema:"engine_capabilities_v1", deps_combined:"abc", engine:{actions:{}}, costs:{}, indicators:{}, timeframes:[], instruments:[]};
  }
  return {records:[], upload_max_files:2, upload_max_kb:10};
};
FX.views.inbox(main);
await flush();
const disclosure = main.querySelector("details.external-capabilities");
assert.match(disclosure.textContent, /無法讀取引擎能力目錄：離線/);
const retry = disclosure.querySelector("button");
assert.ok(retry);
retry.click();
await flush();
assert.equal(attempts, 2);
assert.ok(disclosure.textContent.includes("依賴合併 SHA-256"));
''')
