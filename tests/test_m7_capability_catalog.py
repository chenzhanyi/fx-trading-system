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
assert.ok(!content.includes("進場欄位模式") && !content.includes("模式互斥"));
assert.ok(content.includes("fx-next 相容後端（非本機引擎") && content.includes("RelativeOpen"));
const fxIdx = content.indexOf("fx-next 相容後端（非本機引擎");
assert.ok(content.indexOf("stop_distance") > fxIdx && content.includes("target_distance"));
assert.ok(!content.slice(0, fxIdx).includes("stop_distance"));
assert.ok(content.includes("PlaceOrder") && content.includes("掛單"));
assert.ok(content.includes("固定成本 (fixed)") && content.includes("固定手數 (fixed)") && content.includes("按風險定倉 (risk)"));
assert.ok(content.includes("使用行情買賣價 (data)") && content.includes("回撤掛單 (limit)") && content.includes("突破掛單 (stop)"));
assert.ok(content.includes("Open"));
assert.ok(content.includes("M1") && content.includes("EURUSD"));
assert.ok(content.includes(Object.values(catalog.indicators)[0]));
const hash = disclosure.querySelector('input[aria-label="完整依賴合併 SHA-256"]');
assert.ok(hash && hash.value === catalog.deps_combined && hash.hasAttribute("readonly"));
assert.deepEqual(methods, [["GET", "/api/inbox/external/capabilities"], ["GET", "/api/external-validation"], ["GET", "/api/external-validation/fx-next-engine"], ["GET", "/api/inbox/external"]]);
assert.equal(main.querySelector("form.external-upload").isConnected, true);
assert.equal(main.querySelector('input[type="file"]'), fileInput);
assert.equal(fileInput.files, selectedFiles);
''')


def test_external_folder_preview_only_reads_config_text_and_gates_unready_strategies():
    run_dom("common.js", "inbox.js", code=r'''
location.hash = "#/inbox/external";
FX.setTitle = () => {};
FX.get = async path => path.endsWith("/capabilities")
  ? {schema:"engine_capabilities_v1", deps_combined:"x", engine:{actions:{}}, costs:{}, indicators:{}, timeframes:[], instruments:[]}
  : {validations:[], records:[]};
let previewPayload;
const validationCalls = [];
FX.post = async (path, payload) => {
  if (path === "/api/external-validation/preview") {
    previewPayload = payload;
    return {warnings:["fixture warning"], strategies:[
      {path:"folder/alpha/rule.yaml", name:"Alpha", ready:true, modules:[{name:"rule",status:"ready",detail:"supported"}], missing:[]},
      {path:"folder/beta/rule.yaml", name:"Beta", ready:true, modules:[{name:"rule",status:"ready",detail:"supported"}], missing:[]},
      {path:"folder/nope/rule.yaml", name:"Nope", ready:false, modules:[{name:"engine",status:"unsupported"}], missing:["indicator"]}
    ]};
  }
  assert.equal(path, "/api/external-validation");
  validationCalls.push(payload);
  if (payload.source_path.includes("beta")) throw new Error("fixture backtest failure");
  return {id:"validation-alpha", mode:"local", symbol:"EURUSD", timeframe:"H1", segment:"tune",
    start:"2024-01-01", end:"2024-02-01", trade_count:1, net_r_total:1, trades:[], summary:{},
    source_path:payload.source_path, source_name:payload.source_name};
};
FX.views.inbox(main);
await flush();
const input = main.querySelector('input[aria-label="選擇外部策略資料夾"]');
let binaryRead = false;
input.files = [
  {name:"rule.yaml", webkitRelativePath:"folder/alpha/rule.yaml", size:5, text:async()=>"alpha"},
  {name:"rule.yaml", webkitRelativePath:"folder/beta/rule.yaml", size:4, text:async()=>"beta"},
  {name:"dependencies.json", webkitRelativePath:"folder/alpha/dependencies.json", size:2, text:async()=>"[]"},
  {name:"EURUSD_M1.bin", webkitRelativePath:"folder/data/EURUSD_M1.bin", size:999999, text:async()=>{binaryRead=true; return ""}},
  {name:"README.md", webkitRelativePath:"folder/README.md", size:1, text:async()=>"no"}
];
Array.from(main.querySelectorAll("button")).find(button => button.textContent === "掃描資料夾").click();
await flush();
await flush();
assert.deepEqual(previewPayload.files.map(x=>x.path).sort(), ["folder/README.md", "folder/data/EURUSD_M1.bin", "folder/alpha/dependencies.json", "folder/alpha/rule.yaml", "folder/beta/rule.yaml"].sort());
assert.equal(binaryRead, false);
assert.ok(previewPayload.files.some(x=>x.path === "folder/alpha/rule.yaml" && x.text === "alpha"));
assert.ok(previewPayload.files.some(x=>x.path === "folder/beta/rule.yaml" && x.text === "beta"));
assert.ok(!previewPayload.files.some(x=>x.path === "folder/README.md" && "text" in x));
assert.ok(main.textContent.includes("fixture warning"));
const cards = main.querySelectorAll(".external-strategy-card");
assert.equal(cards.length, 3);
assert.equal(cards[0].querySelector("input").disabled, false);
assert.equal(cards[1].querySelector("input").disabled, false);
assert.equal(cards[2].querySelector("input"), null);
for (const card of cards.slice(0, 2)) {
  const checkbox = card.querySelector("input");
  checkbox.checked = true;
  checkbox.dispatchEvent(new Event("change"));
}
Array.from(main.querySelectorAll("button")).find(button => button.textContent === "驗證勾選策略").click();
await flush();
await flush();
assert.deepEqual(validationCalls.map(x=>[x.source_path,x.rule_yaml]), [
  ["folder/alpha/rule.yaml", "alpha"], ["folder/beta/rule.yaml", "beta"]
]);
const updatedCards = main.querySelectorAll(".external-strategy-card");
assert.ok(updatedCards[0].textContent.includes("完成") && updatedCards[0].textContent.includes("查看此策略結果"));
assert.ok(updatedCards[1].textContent.includes("fixture backtest failure"));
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
assert.ok(!disclosure.textContent.includes("進場欄位模式"));
''')
