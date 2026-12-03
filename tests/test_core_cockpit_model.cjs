"use strict";
const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const ctx=vm.createContext({});
vm.runInContext(fs.readFileSync(path.join(__dirname,"../src/fx/web/static/core-cockpit/cockpit-model.js"),"utf8"),ctx);
const M=ctx.FXCockpitModel;
test("only three fixed read sources",()=>assert.deepEqual(Array.from(Object.values(M.paths)),["/api/status","/api/operations","/api/shadow/workers"]));
test("failed and missing telemetry cannot say normal",()=>{
  assert.match(M.answer("有異常嗎",{ops:{state:"failed",data:M.sample.ops}}),/不能判斷/);
  assert.match(M.answer("有異常嗎",{ops:{state:"ok",data:{services:[],dependencies:[]}}}),/不能判斷/);
  assert.match(M.answer("MT4 橋接",{status:{state:"failed",data:M.sample.status}}),/沒有可核對/);
});
test("services, queues, and workstation reflect allowed snapshots",()=>{
  const s=Object.fromEntries(Object.entries(M.sample).map(([k,data])=>[k,{state:"ok",data}]));
  assert.match(M.answer("有異常嗎",s),/COT 同步/);
  assert.match(M.answer("生成佇列",s),/執行 2 \/ 排隊 3/);
  assert.match(M.answer("工作站",s),/辦公室工作站/);
  assert.match(M.answer("幫我重啟服務",s),/只查詢/);
  assert.match(M.answer("今天的新聞",s),/尚未接入/);
});
test("sanitize saved preferences and preserve missing numbers",()=>{
  const p=M.prefs({motion:"bad",shape:"wave",interval:"0",demoMode:1,autoVoice:true});
  assert.equal(p.motion,"system");assert.equal(p.shape,"wave");assert.equal(p.interval,"10");
  assert.equal(p.demoMode,false);assert.equal(p.autoVoice,true);assert.equal(M.count(null),"—");assert.equal(M.count(0),"0");
});
test("an error or pause is surfaced even when process reports running",()=>{
  const a=M.nodes({services:[{id:"foo",state:"running",error_summary:"a"},{id:"bar",state:"running",pause_summary:"b"}]});
  assert.equal(a[0].tone,"bad");assert.equal(a[1].tone,"warn");
});
