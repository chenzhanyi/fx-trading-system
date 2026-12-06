"""The research review route only posts the completed, frozen candidate the operator selects."""
from m6_dom import run_dom
from test_formal_tuning_ui import SCREEN


SETUP = r'''
FX.setTitle = () => {};
const code = "edge", id = "aa19bb56cc78", api = "/api/optimize/" + code + "/" + id;
const path = api + "/promotion", route = "#/screen/edge?view=research&batch=" + id;
const detail = {strategy:code, id, mode:"manual_deep", basis:"usd", version:7, sheet_sha256:"a".repeat(64),
  code_sha256:"b".repeat(64), start:"2017-01-01", end:"2019-01-01", status:"done",
  cases:[{id:"02",status:"failed",tf:"H1",params:{count:2}},{id:"100",status:"done",tf:"H1",params:{count:17}},
    {id:"256",status:"done",tf:"M5",params:{count:8}}]};
const none = {state:"none", formal_usable:false, can_submit:true, eligible_case_ids:["100"],
  case_block_reasons:{"256":"只可送審規則單的 H1 週期。"}, message:"可送審"};
const queued = {code,batch_id:id,case_id:"100",source_version:7,params:{count:17},tf:"H1",
  state:"queued",formal_usable:false,message:"已收到申請"};
let current = none, detailReads = 0, statusReads = 0;
const posts = [];
FX.get = async url => {
  if (url === api) { detailReads++; return detail; }
  if (url === path) { statusReads++; return current; }
  throw new Error("unexpected GET " + url);
};
FX.post = async (url, body) => { assert.equal(url,path); posts.push(body); current = queued; return current; };
function open(caseId) {
  return FX.views.screen(main, code, new URLSearchParams({view:"research",batch:id,...(caseId ? {case:caseId} : {})}));
}
'''


def test_links_select_real_completed_case_and_recover_lost_submission():
    run_dom("common.js", "screen.js", code=SETUP + r'''
for (let i=1; i<=256; i++) {
  const row = {...detail.cases[1], id:String(i).padStart(2,"0")};
  const link = FX.researchPromotionAction(code,detail,row);
  assert.equal(link.classList.contains("nowrap"),true);
  assert.equal(link.getAttribute("href"), route + "&case=" + row.id);
}
assert.equal(detailReads + statusReads, 0);
assert.equal(FX.researchPromotionAction(code,{...detail,basis:"screen"},detail.cases[1]),null);
assert.equal(FX.researchPromotionAction(code,detail,detail.cases[0]),null);
const page = open("100"); await flush();
assert.equal(detailReads,1); assert.equal(statusReads,1);
assert.match(text(main),/核對研究候選/); assert.match(text(main),/count17/);
assert.match(text(main),/同一個凍結版本只可提名一組參數/);
assert.match(text(main),/符合條件後才會使用一次第二批資料/);
const send = findText(main,"button","確認並送審");
window.confirm = () => false; send.click(); await flush(); assert.equal(posts.length,0);
window.confirm = () => true;
const result = deferred();
FX.post = async (url, body) => { assert.equal(url,path); posts.push(body); return result.promise; };
send.click(); send.click(); await flush();
assert.deepEqual(posts,[{case_id:"100",version:7,sheet_sha256:detail.sheet_sha256,code_sha256:detail.code_sha256}]);
current = queued; result.reject(new Error("connection lost")); await flush();
assert.match(text(main),/已提名候選100/); assert.equal(findText(main,"button","確認並送審"),undefined);
assert.equal(detailReads,1); assert.equal(statusReads,2);
current = {...queued,state:"qualifying"}; await advance(5000);
assert.match(text(main),/正在核實正式第一批資格/);
current = {...queued,state:"screening",screen_job_id:"job-a"}; await advance(5000);
assert.match(text(main),/正式篩選任務job-a/);
assert.equal(findText(main,"a","查看正式篩選結果"),undefined);
current = {...queued,state:"approved",target_version:8,formal_usable:true}; await advance(5000);
assert.match(text(main),/正式可用版本 v8/); assert.equal(findText(main,"a","查看正式篩選結果").getAttribute("href"),"#/screen/edge");
assert.equal(detailReads,1); assert.equal(posts.length,1);
const reads = statusReads; await advance(15000); assert.equal(statusReads,reads);
page.destroy();
''')


def test_refresh_and_other_candidate_links_adopt_existing_nomination():
    run_dom("common.js", "screen.js", code=SETUP + r'''
current = {...queued,state:"screening",formal_usable:true};
let page = open("256"); await flush();
assert.match(text(main),/已提名候選100/); assert.equal(detailReads,0);
assert.equal(findText(main,"a","查看正式篩選結果"),undefined);
assert.equal(findText(main,"button","確認並送審"),undefined);
page.destroy(); main.replaceChildren();
current = {...queued,state:"approved",formal_usable:false};
page = open(); await flush(); assert.match(text(main),/審核已通過/);
assert.match(text(main),/目前無法確認此版本仍具正式資格/);
assert.equal(findText(main,"a","查看正式篩選結果"),undefined);
assert.equal(detailReads,0); assert.equal(posts.length,0);
page.destroy(); main.replaceChildren(); current = {...queued,state:"blocked",message:"等待人工核實"};
page = open(); await flush(); assert.match(text(main),/審核受阻/); assert.match(text(main),/等待人工核實/);
page.destroy(); main.replaceChildren(); current = {...queued,state:"rejected",message:"第一批未通過"};
page = open(); await flush(); assert.match(text(main),/審核未通過/); assert.match(text(main),/第一批未通過/);
page.destroy();
''')


def test_invalid_case_permissions_network_errors_and_teardown_keep_review_read_only():
    run_dom("common.js", "screen.js", code=SETUP + r'''
let page = open("02"); await flush(); assert.equal(findText(main,"button","確認並送審"),undefined);
assert.match(text(main),/尚未完成/); page.destroy(); main.replaceChildren();
page = open("256"); await flush(); assert.match(text(main),/只可送審規則單的 H1 週期/);
assert.equal(findText(main,"button","確認並送審"),undefined); page.destroy(); main.replaceChildren();
current = {...none,can_submit:false,case_block_reasons:{},message:"正式名額已使用"};
page = open("256"); await flush(); assert.match(text(main),/正式名額已使用/);
assert.equal(findText(main,"button","確認並送審"),undefined); page.destroy(); main.replaceChildren();
const pending = deferred(); let reads = 0;
FX.get = async url => {
  if (url !== path) throw new Error("unexpected detail fetch");
  reads++; if (reads === 1) throw new Error("receipt unavailable");
  return pending.promise;
};
page = open("256"); await flush();
assert.match(text(main),/receipt unavailable/); const retry = main.querySelector("button");
retry.click(); await flush(); assert.equal(reads,2);
page.destroy(); main.replaceChildren(); main.appendChild(FX.h("span",null,"另一頁"));
pending.resolve(queued); await flush(); await advance(20000);
assert.equal(text(main),"另一頁"); assert.equal(reads,2); assert.equal(posts.length,0);
''')


def test_batch_status_without_nomination_links_back_to_exact_research_batch():
    run_dom("common.js", "screen.js", code=SETUP + r'''
const page = open(); await flush(); assert.equal(detailReads,0);
assert.match(text(main),/尚未提名候選/);
assert.equal(findText(main,"a","查看研究批次結果").getAttribute("href"),"#/strategies/edge?view=manual-deep&batch=" + id);
assert.equal(posts.length,0); page.destroy();
''')


def test_research_results_offer_review_after_the_batch_settles_with_partial_success():
    run_dom("common.js", "screen.js", "optimize.js", code=SETUP + r'''
const batch = {...detail, status:"running", cases:[
  {...detail.cases[1]}, {...detail.cases[0],status:"running"}]};
FX.get = async url => {
  if (url === api) return batch;
  assert.equal(url,"/api/optimize/" + code);
  return {strategy:code, tf:"H1", symbol:"EURUSD", timeframes:["H1"], params:[],
    batches:[batch], start:detail.start, end:detail.end, manual_deep_max_cases:256};
};
location.hash = "#/strategies/" + code + "?view=manual-deep&batch=" + id;
const panel = FX.optimizePanel(code, []); main.appendChild(panel); await flush();
assert.equal(findText(panel,"a","核對送審"),undefined);
assert.equal(findText(panel,"a","查看送審進度"),undefined);
batch.status = "failed"; batch.cases[1].status = "failed"; await advance(1800);
assert.equal(findText(panel,"a","核對送審").getAttribute("href"),route + "&case=100");
assert.equal(findText(panel,"a","查看送審進度").getAttribute("href"),route);
assert.equal(posts.length,0); panel.destroy();
''')


def test_formal_tuning_panel_links_to_deep_research_without_submitting():
    run_dom("common.js", "screen.js", code=SCREEN + r'''
const page = FX.views.screen(main,"alpha",new URLSearchParams({view:"tuning"})); await flush();
assert.equal(findText(main,"a","手動深度研究").getAttribute("href"),"#/strategies/alpha?view=manual-deep");
assert.equal(posts.length,0); page.destroy();
''')
