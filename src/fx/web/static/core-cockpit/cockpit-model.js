(() => {
  "use strict";
  const paths = Object.freeze({status:"/api/status",ops:"/api/operations",workers:"/api/shadow/workers"});
  const defaults = Object.freeze({motion:"system",shape:"diamond",interval:"10",autoVoice:false,demoMode:false});
  const labels = Object.freeze({ready:"就緒",running:"運行中",available:"可用",checking:"探測中",stopped:"停止",error:"異常",offline:"離線",unavailable:"不可用",ok:"正常",warn:"警告",closed:"休市",off:"未啟用",wait:"等待來源"});
  const list = value => Array.isArray(value) ? value.filter(x=>x && typeof x==="object") : [];
  const has = (o,k) => Object.hasOwn(o,k);
  const n = value => typeof value==="number" && Number.isFinite(value) ? value : null;
  const label = state => typeof state==="string" && has(labels,state) ? labels[state] : "未知";
  const dose = value => n(value)===null ? "—" : (value/1024).toFixed(1)+" GiB";
  const count = value => n(value)===null ? "—" : String(value);
  const queue = data => "執行 "+count(data?.running)+" / 排隊 "+count(data?.queued);
  const tone = state => ["ready","running","available","ok"].includes(state) ? "ok" : ["stopped","offline","error","unavailable"].includes(state) ? "bad" : "warn";
  function prefs(value) {
    value = value || {};
    return {
      motion:["full","reduced","system"].includes(value.motion)?value.motion:defaults.motion,
      shape:["diamond","orbit","wave"].includes(value.shape)?value.shape:defaults.shape,
      interval:["10","20","30"].includes(value.interval)?value.interval:defaults.interval,
      autoVoice:value.autoVoice===true,demoMode:value.demoMode===true
    };
  }
  function nodes(ops) {
    return [["services","服務", list(ops?.services)],["dependencies","依賴",list(ops?.dependencies)]].flatMap(([type,group,rows])=>rows.map((s,i)=>({
      key:type+"-"+String(s.id??i),group,name:String(s.name??s.id??"未命名節點"),state:s.state,
      attention:!!(s.pause_summary||s.error_summary),note:String(s.error_summary||s.pause_summary||s.detail||"未提供"),
      tone:s.error_summary ? "bad" : s.pause_summary ? "warn" : tone(s.state)
    })));
  }
  function workers(data) {
    const map = new Map(list(data?.workers).map(w=>[w.id,w]));
    return list(data?.pool).map((p,i)=>{
      const w=map.get(p.id); const state=p.usable===false ? "unavailable" : p.id==="local"?"ready":w?.state;
      return {key:"worker-"+String(p.id??i),group:"工作站",name:p.id==="local"?"本機":p.id==="windows-office"?"辦公室工作站":p.id==="windows-mt4"?"家裡工作站":String(p.id??"未命名工作站"),
        state,tone:tone(state),note:"算力 "+dose(p.used_mib)+" / "+dose(p.budget_mib)+"；可用記憶體 "+dose(p.live_free_mib)+"；影子作業 "+count(p.shadow)};
    });
  }
  function answer(question,s) {
    const get = key=>s[key]?.state==="ok"?s[key].data:null;
    const st=get("status"), ops=get("ops"), wk=get("workers");
    if(/設定|修改|幫我|下單|刪除|關閉|暫停|調整|改成|改為|重啟|启动|启用|停用|執行命令/.test(question)) return "這個助手只查詢，不改系統。介面偏好可以在「深入設定」自行調整。";
    if(/橋接|mt4/i.test(question)) return !st?.bridge?.level ? "目前沒有可核對的 MT4 橋接資料。" : "MT4 橋接："+label(st.bridge.level)+"。來源：/api/status。";
    if(/排隊|佇列|隊列|生成|篩選|調優/.test(question)) return st ? "生成："+queue(st.gen)+"；篩選："+queue(st.screen)+"；調優："+queue(st.tune)+"。來源：/api/status。" : "目前讀不到最新佇列遙測。";
    if(/工作站|算力|記憶體/.test(question)) { const rows=workers(wk); return rows.length ? rows.map(w=>w.name+"："+w.note).join("。")+"。來源：/api/shadow/workers。" : "目前沒有可核對的工作站資料。"; }
    if(/服務|狀態|異常|正常|故障|發生/.test(question)) {
      const all=nodes(ops); const issues=all.filter(s=>s.tone!=="ok");
      if (!all.length) return "目前沒有可核對的服務或依賴資料，不能判斷是否正常。";
      const extras=[st?.gen?.paused ? "生成佇列暫停" : "",st?.bridge?.level==="warn" ? "MT4 橋接警告" : ""].filter(Boolean);
      return (issues.length ? "有 "+issues.length+" 個節點需要留意："+issues.slice(0,3).map(s=>s.name+"（"+label(s.state)+"）").join("、")+"。" : "目前已回報的 "+all.length+" 個服務及依賴節點均未標示異常。")+
        (extras.length ? extras.join("、")+"。":"")+(!st?"佇列及橋接資料目前未確認。":"")+" 來源：/api/operations"+(st?"、/api/status":"")+"。";
    }
    return "目前是本機遙測助手，尚未接入大模型。你可以問服務異常、MT4 橋接、佇列或工作站。";
  }
  const sample={status:{gen:{running:2,queued:3,frozen:52,total:101},screen:{running:1,queued:0},tune:{running:0,queued:1},bridge:{level:"ok"}},
    ops:{services:[{id:"console",name:"分析控制台",state:"ready",detail:"示範：可讀取狀態"},{id:"bridge",name:"MT4 橋接接收端",state:"running",detail:"示範：接收行情"},{id:"shadow",name:"影子賬本",state:"running",detail:"示範：影子記錄"},{id:"cot",name:"COT 同步",state:"stopped",error_summary:"示範：同步未完成"}],dependencies:[{id:"worker",name:"辦公室工作站",state:"checking"}]},
    workers:{pool:[{id:"local",used_mib:1600,budget_mib:11264,shadow:2},{id:"windows-office",used_mib:3200,budget_mib:22528,live_free_mib:14000,shadow:1}],workers:[{id:"windows-office",state:"ready"}]}};
  globalThis.FXCockpitModel=Object.freeze({paths,defaults,label,n,dose,count,queue,tone,prefs,nodes,workers,answer,sample});
})();
