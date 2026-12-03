(() => {
  "use strict";
  const M=globalThis.FXCockpitModel, $=id=>document.getElementById(id);
  const key="fx.cockpit.v1", demoFromURL=new URLSearchParams(location.search).get("demo")==="1";
  let settings; try { settings=M.prefs(JSON.parse(localStorage.getItem(key))); } catch (_) { settings=M.prefs(); }
  if (demoFromURL) settings.demoMode=true;
  const roots=["overview","services","events","settings"];
  const state={}, events=[]; let previous=new Map(), timer, controller, epoch=0, stopMeter=null, speechTicket=0, speakingTimer, askTicket=0, micTicket=0, busy=false;
  const now=()=>Date.now(), time=t=>new Date(t).toLocaleTimeString("zh-Hant",{hour12:false});
  const node=(tag,value,cls)=>{const x=document.createElement(tag);if(value!=null)x.textContent=String(value);if(cls)x.className=cls;return x;};
  const add=(id,message)=>$(id).replaceChildren(node("p",message,"notice"));
  function log(message) { events.unshift({message,at:now()}); if(events.length>100)events.pop(); }
  function phases(phase,signal) {
    const values={idle:"待命",listening:"聆聽 · 電平測試",thinking:"整理遙測",speaking:"核心回覆中",error:"語音不可用"};
    $("reactor").dataset.phase=phase; $("phase").textContent="● "+values[phase]; $("signal").textContent=signal||"STANDBY";
  }
  function amp(a){$("reactor").style.setProperty("--amp",Math.min(1,Math.max(0,a)).toFixed(3));}
  function resetMeter(){if(stopMeter)stopMeter();stopMeter=null;amp(0);}
  function meter(context,input,monitor,onDone=()=>{}) {
    const analyser=context.createAnalyser(); analyser.fftSize=256;input.connect(analyser);
    if(monitor)analyser.connect(context.destination);
    const buffer=new Float32Array(analyser.fftSize);let raf, level=0, alive=true;
    function tick(){if(!alive)return;analyser.getFloatTimeDomainData(buffer);
      let sum=0;for(const v of buffer)sum+=v*v;
      level=level*.52+Math.min(1,Math.sqrt(sum/buffer.length)*5)*.48;
      amp(level);raf=requestAnimationFrame(tick);}
    tick();
    return ()=>{if(!alive)return;alive=false;cancelAnimationFrame(raf);try{input.disconnect(analyser);analyser.disconnect();}catch(_){} onDone();};
  }
  function stopSound() {
    speechTicket++; clearTimeout(speakingTimer); resetMeter();
    if("speechSynthesis" in window)window.speechSynthesis.cancel();
    $("stop").hidden=true;
    phases("idle");
  }
  function cancelMic() {
    micTicket++; if($("mic").getAttribute("aria-pressed")==="true")resetMeter();
    $("mic").setAttribute("aria-pressed","false"); $("mic").textContent="麥克風電平";
  }
  function speech(text) {
    cancelMic();stopSound();
    const synth=window.speechSynthesis, voice=synth?.getVoices().find(v=>v.localService&&/^zh[-_](TW|HK|Hant)/i.test(v.lang))
      || synth?.getVoices().find(v=>v.localService&&/^zh/i.test(v.lang));
    if(!voice || !window.SpeechSynthesisUtterance) {
      phases("error","NO LOCAL TTS");$("answer").textContent=text+"（未找到裝置上的中文語音，已保留文字回覆。）";return;
    }
    const ticket=speechTicket;
    const u=new SpeechSynthesisUtterance(text);u.lang=voice.lang;u.voice=voice;u.rate=.95;
    const finish=()=>{if(ticket!==speechTicket)return;stopSound();};
    u.onstart=()=>{if(ticket!==speechTicket)return;
      phases("speaking","LOCAL TTS");let t=0, p=0;
      const tick=()=>{if(ticket!==speechTicket)return;t+=.24;p*=.84;amp(.09+.21*Math.pow(Math.abs(Math.sin(t)),2)+p);speakingTimer=setTimeout(tick,55);};
      u.onboundary=()=>{p=.55;};tick();
    };
    u.onend=finish;u.onerror=()=>{if(ticket!==speechTicket)return;finish();phases("error","TTS ERROR");};
    $("stop").hidden=false;synth.speak(u);
  }
  // Integration point for a future same-origin audio reply. This is not a model/network call.
  // Call on a user gesture, with a fresh HTMLAudioElement and a trusted same-origin URL or Blob URL.
  async function playReplyAudio(audio){
    if(!(audio instanceof HTMLAudioElement)||!audio.src || !/^(https?:|blob:)$/.test(new URL(audio.src,location.href).protocol)
      || new URL(audio.src,location.href).origin!==location.origin) throw new Error("需要同源音訊");
    cancelMic();stopSound();const ticket=speechTicket;
    const Audio=window.AudioContext||window.webkitAudioContext;
    if(!Audio)throw new Error("瀏覽器不支援 Web Audio");
    const ctx=new Audio();
    try {
      const input=ctx.createMediaElementSource(audio);
      const finish=()=>{if(ticket===speechTicket)stopSound();};
      audio.addEventListener("ended",finish,{once:true});audio.addEventListener("error",finish,{once:true});
      stopMeter=meter(ctx,input,true,()=>{audio.pause();audio.removeEventListener("ended",finish);audio.removeEventListener("error",finish);ctx.close().catch(()=>{});});
      await ctx.resume(); if(ticket!==speechTicket)return;
      await audio.play(); if(ticket!==speechTicket)return;
      phases("speaking","AUDIO RMS");$("stop").hidden=false;
    } catch(e) { if(ticket===speechTicket){stopSound();ctx.close().catch(()=>{});} throw e; }
  }
  Object.defineProperty(window,"FXCockpitAudio",{value:Object.freeze({playReplyAudio})});
  async function mic() {
    if($("mic").getAttribute("aria-pressed")==="true"){cancelMic();phases("idle");return;}
    stopSound();cancelMic();const ticket=micTicket;
    const Audio=window.AudioContext||window.webkitAudioContext;
    if(!navigator.mediaDevices?.getUserMedia||!Audio){phases("error","NO MIC");$("answer").textContent="這個瀏覽器或網址不能開啟麥克風；可以直接用文字提問。";return;}
    try {
      const stream=await navigator.mediaDevices.getUserMedia({audio:true});
      if(ticket!==micTicket){stream.getTracks().forEach(t=>t.stop());return;}
      let ctx;
      try{ctx=new Audio();const input=ctx.createMediaStreamSource(stream);
        stopMeter=meter(ctx,input,false,()=>{stream.getTracks().forEach(t=>t.stop());ctx.close().catch(()=>{});});}
      catch(e){stream.getTracks().forEach(t=>t.stop());ctx?.close().catch(()=>{});throw e;}
      $("mic").setAttribute("aria-pressed","true");$("mic").textContent="關閉麥克風";
      await ctx.resume();if(ticket!==micTicket)return;
      phases("listening","MIC RMS");$("answer").textContent="正在量度麥克風電平，不錄音、不上傳、不轉文字。";
    } catch(_){if(ticket===micTicket){cancelMic();phases("error","MIC UNAVAILABLE");$("answer").textContent="未能開啟麥克風，仍可以用文字提問。";}}
  }
  function current(key){return state[key]?.state==="ok"?state[key].data:null;}
  function source(key){
    const s=state[key];
    if(s?.state==="ok")return (settings.demoMode?"示範 · ":"")+M.paths[key]+" · "+time(s.at);
    return s?.at ? "未更新 · 上次成功 "+time(s.at) : "尚未取得 · "+M.paths[key];
  }
  function health(){
    const states=Object.keys(M.paths).map(k=>state[k]?.state);
    const ok=states.filter(s=>s==="ok").length;
    return ok===3?["ok","遙測已更新"]:ok?["warn","部分資料未更新"]:states.some(Boolean)?["bad","遙測未取得"]:["","等待遙測"];
  }
  function metric(title,value){const x=node("div",title,"metric");x.append(node("b",value));return x;}
  function row(entry,src){
    const b=node("button",null,"row"); b.type="button";
    b.append(node("span",entry.name),node("span","● "+(entry.attention?"需留意":M.label(entry.state)),entry.tone));
    b.onclick=()=>openDetail(entry,src);return b;
  }
  function openDetail(entry,src){
    $("detailTitle").textContent=entry.name;
    const list=node("dl");
    [["分組",entry.group],["回報狀態",M.label(entry.state)],["診斷",entry.note],["讀取來源",source(src)]].forEach(([k,v])=>list.append(node("dt",k),node("dd",v)));
    $("detailBody").replaceChildren(list);$("details").showModal();
  }
  function render(){
    const [tone,text]=health();$("connection").textContent=text;$("connection").dataset.tone=tone;
    $("source").textContent=settings.demoMode?"示範資料 · 非實況":"唯讀 · 系統";
    const st=current("status"), ops=current("ops"), wk=current("workers"), rows=M.nodes(ops), workers=M.workers(wk);
    const sv=rows.filter(x=>x.group==="服務");$("linkCount").textContent=rows.length?String(rows.length):"—";
    if(!st)add("metrics",source("status"));else $("metrics").replaceChildren(metric("策略生成",M.queue(st.gen)),metric("策略篩選",M.queue(st.screen)),metric("策略調優",M.queue(st.tune)),metric("策略凍結",M.count(st.gen?.frozen)+" / "+M.count(st.gen?.total)),metric("MT4 橋接",M.label(st.bridge?.level)));
    if(!workers.length)add("workers",wk?"沒有工作站資料":source("workers"));else $("workers").replaceChildren(...workers.map(e=>row(e,"workers")));
    if(!sv.length)add("quickServices",ops?"沒有服務資料":source("ops"));else $("quickServices").replaceChildren(...sv.map(e=>row(e,"ops")));
    const entries=[...rows.map(e=>[e,"ops"]),...workers.map(e=>[e,"workers"])].filter(([e])=>$("filter").value==="all"||e.tone!=="ok");
    if(entries.length)$("topology").replaceChildren(...entries.map(([e,s])=>row(e,s)));else add("topology",ops||wk?"目前沒有符合篩選的節點":"沒有可顯示的即時拓撲");
    if(!events.length)$("eventList").replaceChildren(node("li","尚無本次工作階段的觀察紀錄。","muted"));
    else $("eventList").replaceChildren(...events.map(e=>{const li=node("li");li.append(node("time",time(e.at)),node("span",e.message));return li;}));
    const valid=Object.values(state).filter(x=>x.state==="ok");
    $("updated").textContent=valid.length?"最近取得 "+time(Math.max(...valid.map(x=>x.at))):"未取得可用遙測";
  }
  async function read(name,signal){
    if(settings.demoMode)return M.sample[name];
    const r=await fetch(M.paths[name],{method:"GET",signal,headers:{Accept:"application/json"},credentials:"same-origin",cache:"no-store",redirect:"error"});
    if(!r.ok)throw new Error("HTTP "+r.status);
    const data=await r.json();
    const valid=name==="ops"?Array.isArray(data?.services)&&Array.isArray(data?.dependencies):
      name==="workers"?Array.isArray(data?.pool):data&&(data.gen||data.screen||data.tune||data.bridge);
    if(!valid)throw new Error("資料格式不符");
    return data;
  }
  async function refresh(){
    if(busy||document.hidden)return;
    clearTimeout(timer);busy=true;$("refresh").disabled=true;
    const id=epoch, request=new AbortController();controller=request;
    const timeout=setTimeout(()=>request.abort(),7000);
    const names=Object.keys(M.paths);
    const result=await Promise.allSettled(names.map(k=>read(k,request.signal)));
    clearTimeout(timeout);
    if(id!==epoch)return;
    result.forEach((r,i)=>{
      const name=names[i], s=state[name], ok=r.status==="fulfilled";
      if(!s||s.state!==(ok?"ok":"failed"))log(M.paths[name]+(ok?" · 資料已取得":" · 未取得最新資料"));
      state[name]=ok?{state:"ok",at:now(),data:r.value}:{state:"failed",at:s?.at};
    });
    const rows=M.nodes(current("ops")).concat(M.workers(current("workers")));
    const live=rows.length?new Map(rows.map(e=>[e.key,[e.state,e.tone].join("/")])):null;
    if(live){rows.forEach(e=>{if(previous.has(e.key)&&previous.get(e.key)!==live.get(e.key))log(e.name+" · "+(e.attention?"需要留意":M.label(e.state)));previous.set(e.key,live.get(e.key));});}
    busy=false;controller=null;$("refresh").disabled=false;render();if(!document.hidden)timer=setTimeout(refresh,Number(settings.interval)*1000);
  }
  function save(){try{localStorage.setItem(key,JSON.stringify({...settings,demoMode:demoFromURL?false:settings.demoMode}));$("settingsStatus").textContent="偏好已儲存在此瀏覽器。";}catch(_){$("settingsStatus").textContent="瀏覽器不允許儲存，僅在本頁有效。";}}
  function applySettings(){for(const k of Object.keys(M.defaults)){const ctrl=$(k);if(typeof settings[k]==="boolean")ctrl.checked=settings[k];else ctrl.value=settings[k];}
    document.body.dataset.motion=settings.motion;$("reactor").dataset.shape=settings.shape;}
  function restart(){clearTimeout(timer);epoch++;controller?.abort();controller=null;busy=false;$("refresh").disabled=false;Object.keys(state).forEach(k=>delete state[k]);previous=new Map();events.length=0;askTicket++;releaseTalk(true);cancelMic();stopSound();chat(false);$("answer").textContent="試問「現在有什麼異常？」";render();refresh();}
  function show(page){if(!roots.includes(page))return;roots.forEach(k=>$(k).hidden=k!==page);document.querySelectorAll(".nav [data-page]").forEach(b=>b.dataset.page===page?b.setAttribute("aria-current","page"):b.removeAttribute("aria-current"));
    if(page!=="overview"){askTicket++;releaseTalk(true);cancelMic();stopSound();}else $("core").focus({preventScroll:true});}
  let held = null, activeSpeech = null, speechSeq = 0, langPromise = null;
  const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
  function chat(open, focus=false) {
    $("chatToggle").setAttribute("aria-expanded",String(open));
    $("chatBody").hidden=!open;
    if (open && focus) $("question").focus();
    if (!open && $("chatBody").contains(document.activeElement)) $("chatToggle").focus();
  }
  function onDeviceLanguage() {
    if(!Speech || typeof Speech.available!=="function") return Promise.resolve(null);
    try { if(!("processLocally" in new Speech()))return Promise.resolve(null); } catch(_){return Promise.resolve(null);}
    return langPromise ||= (async()=>{
      for(const lang of ["zh-TW","zh-CN"]){
        try{if(await Speech.available({langs:[lang],processLocally:true})==="available")return lang;}catch(_){}
      }return null;
    })();
  }
  function releaseTalk(cancel=false){
    held=null;
    $("ptt").setAttribute("aria-pressed","false");$("ptt").textContent="按住說話";
    if(cancel){speechSeq++;if(activeSpeech){const s=activeSpeech;activeSpeech=null;try{s.abort();}catch(_){}phases("idle");}return;}
    if(activeSpeech){try{activeSpeech.stop();}catch(_){}}
  }
  async function beginTalk(source) {
    if(held||activeSpeech||$("overview").hidden||document.hidden)return;
    held=source;const id=++speechSeq;
    $("ptt").setAttribute("aria-pressed","true");
    $("ptt").textContent="放開結束";$("speechStatus").textContent="檢查本機中文辨識…";
    const lang=await onDeviceLanguage();
    if(!held||id!==speechSeq){ if(id===speechSeq)$("speechStatus").textContent="Shift＋空白鍵對講"; return; }
    if(!lang){
      releaseTalk(true); langPromise=null; chat(true,false);
      $("speechStatus").textContent="此瀏覽器未提供可用的本機中文辨識，請輸入文字。";return;
    }
    cancelMic();stopSound();askTicket++;
    let rec;
    try { rec=new Speech();rec.processLocally=true;if(rec.processLocally!==true)throw Error("local recognition unavailable"); } catch(_) {
      releaseTalk(true);chat(true,false);$("speechStatus").textContent="無法啟用本機辨識，請輸入文字。";return;
    }
    activeSpeech=rec;rec.lang=lang;rec.continuous=true;rec.interimResults=false;
    let words="", failed=false;
    rec.onstart=()=>{if(id!==speechSeq)return; if(!held){try{rec.stop();}catch(_){}return;}
      phases("listening","PUSH TO TALK");$("speechStatus").textContent="正在裝置上聽寫，放開結束。";};
    rec.onresult=e=>{if(id!==speechSeq||!e.results)return;for(let i=e.resultIndex;i<e.results.length;i++)if(e.results[i].isFinal)words+=" "+e.results[i][0].transcript;};
    rec.onerror=()=>{if(id===speechSeq){failed=true;langPromise=null;chat(true,false);$("speechStatus").textContent="未完成本機語音辨識，請改用文字。";}};
    rec.onend=()=>{
      if(id!==speechSeq)return; activeSpeech=null;releaseTalk();phases("idle");
      if(words.trim()&&!failed){chat(true,false);$("question").value=words.trim().slice(0,160);$("speechStatus").textContent="已轉成文字，可編輯後送出。";$("question").focus();}
      else if(!failed)$("speechStatus").textContent="沒有辨識到文字，可以再試一次。";
    };
    try{rec.start();}catch(_){activeSpeech=null;releaseTalk(true);chat(true,false);$("speechStatus").textContent="無法啟用本機辨識，請輸入文字。";}
  }
  $("chatToggle").onclick=()=>chat($("chatBody").hidden,true);
  $("ptt").addEventListener("pointerdown",e=>{if(e.button!==0)return;e.currentTarget.setPointerCapture(e.pointerId);beginTalk("pointer");});
  $("ptt").addEventListener("pointerup",()=>{if(held==="pointer")releaseTalk();});
  $("ptt").addEventListener("pointercancel",()=>{if(held==="pointer")releaseTalk(true);});
  $("ptt").addEventListener("lostpointercapture",()=>{if(held==="pointer")releaseTalk(true);});
  const typing=el=>el?.matches?.("input,textarea,select,[contenteditable]:not([contenteditable=false]),[role=textbox]")||el?.isContentEditable;
  document.addEventListener("keydown",e=>{
    if(e.code!=="Space"||e.isComposing||e.ctrlKey||e.altKey||e.metaKey||typing(e.target)||$("overview").hidden||(!e.shiftKey&&e.target!==$("ptt")))return;
    e.preventDefault(); if(!e.repeat)beginTalk("keyboard");
  });
  document.addEventListener("keyup",e=>{if(e.code==="Space"&&held==="keyboard"){e.preventDefault();releaseTalk();}});
  window.addEventListener("blur",()=>releaseTalk(true));
  document.querySelectorAll("[data-page]").forEach(b=>b.addEventListener("click",()=>show(b.dataset.page)));
  $("refresh").onclick=refresh;$("filter").onchange=render;$("core").onclick=()=>chat(true,true);
  $("fullscreen").onclick=async()=>{try{if(document.fullscreenElement)await document.exitFullscreen();else await document.documentElement.requestFullscreen();}catch(_){$("fullscreen").textContent="此瀏覽器無法全螢幕";}};
  document.addEventListener("fullscreenchange",()=>{$("fullscreen").textContent=document.fullscreenElement?"退出全螢幕":"⛶ 全螢幕";});
  $("ask").onsubmit=e=>{e.preventDefault();const q=$("question").value.trim();if(!q)return;cancelMic();stopSound();const id=++askTicket;phases("thinking","TELEMETRY");
    setTimeout(()=>{if(id!==askTicket)return;const result=(settings.demoMode?"[示範] ":"")+M.answer(q,state);$("answer").textContent=result;if(settings.autoVoice)speech(result);else phases("idle");},220);};
  $("voice").onclick=()=>{askTicket++;const phrase="核心語音測試。這是一段本機示範，不代表交易系統狀態。";$("answer").textContent=phrase;speech(phrase);};
  $("stop").onclick=stopSound;$("mic").onclick=()=>{askTicket++;mic();};
  for (const k of Object.keys(M.defaults))$(k).onchange=()=>{
    const before=settings.demoMode;const c=$(k);settings=M.prefs({...settings,[k]:c.type==="checkbox"?c.checked:c.value});
    applySettings();save();if(before!==settings.demoMode)restart();else if(k==="interval"){clearTimeout(timer);if(!busy)timer=setTimeout(refresh,Number(settings.interval)*1000);}
  };
  $("reset").onclick=()=>{const was=settings.demoMode;settings=M.prefs();applySettings();save();if(was)restart();else{clearTimeout(timer);if(!busy)timer=setTimeout(refresh,Number(settings.interval)*1000);}};
  document.addEventListener("visibilitychange",()=>{if(document.hidden){clearTimeout(timer);askTicket++;releaseTalk(true);cancelMic();stopSound();}else{refresh();}});
  window.addEventListener("pagehide",()=>{epoch++;controller?.abort();controller=null;busy=false;$("refresh").disabled=false;clearTimeout(timer);askTicket++;releaseTalk(true);cancelMic();stopSound();});
  window.addEventListener("pageshow",e=>{if(e.persisted)refresh();});
  const query=new URLSearchParams(location.search), initialView=query.get('view');
  if(initialView && roots.includes(initialView))show(initialView);
  if(query.get('chat')==='1'&&!$('overview').hidden)chat(true);
  applySettings();render();refresh();
})();
