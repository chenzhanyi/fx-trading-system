#!/usr/bin/env python3
"""Read-only, low-rate monitor for a strategy inbox plan."""
import argparse, datetime as dt, hashlib, json, os, pathlib, platform, re, subprocess, time, urllib.request
BASE='http://127.0.0.1:8801'; ENDPOINTS=('/api/status','/api/gen','/api/inbox/plan','/api/live')
TERMINAL={'done','cancelled','error','failed','finished'}

def get_json(url, timeout=2):
    t=time.monotonic()
    try:
        with urllib.request.urlopen(url,timeout=timeout) as r: return {'ok':True,'status':r.status,'latency_ms':round((time.monotonic()-t)*1000,2),'data':json.loads(r.read())}
    except Exception as e: return {'ok':False,'status':None,'latency_ms':round((time.monotonic()-t)*1000,2),'error':type(e).__name__}

def service_roots():
    import sys
    sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
    # Replicate system_manager.label_for without importing config dependencies.
    root=str(pathlib.Path(__file__).resolve().parents[1]); digest=hashlib.sha256(root.encode()).hexdigest()[:12]
    roots={}
    for svc in ('console','bridge','shadow','relay-demo','relay-office'):
        label=f'com.fxsystem.{digest}.{svc.replace("-","_")}'
        try:
            s=subprocess.check_output(['/bin/launchctl','print',f'gui/{os.getuid()}/{label}'],text=True,stderr=subprocess.DEVNULL,timeout=2)
            m=re.search(r'\bpid\s*=\s*(\d+)',s)
            if m: roots[int(m.group(1))]={'service':svc,'name':'SystemManager.app'}
        except Exception: pass
    return roots

def parse_ps(rows, roots):
    parsed=[]
    for line in rows:
        # requested column order: pid ppid rss %cpu comm; comm/path is last and may contain spaces.
        bits=line.strip().split(None,4)
        if len(bits)!=5: continue
        try: pid,ppid,rss,cpu=int(bits[0]),int(bits[1]),int(bits[2]),float(bits[3])
        except ValueError: continue
        parsed.append((pid,ppid,rss,cpu,bits[4]))
    bypid={p[0]:p for p in parsed}; selected=set(roots); changed=True
    while changed:
        n=len(selected); selected.update(p[0] for p in parsed if p[1] in selected); changed=len(selected)!=n
    # Include servicehost roots plus their tree; report service labels on root names.
    procs=[]
    for p in parsed:
        if p[0] in selected:
            name=roots[p[0]]['name']+':'+roots[p[0]]['service'] if p[0] in roots else pathlib.Path(p[4]).name[:120]
            procs.append({'pid':p[0],'name':name,'rss_kb':p[2],'cpu_percent':p[3]})
    return {'processes':procs,'rss_kb':sum(p['rss_kb'] for p in procs),'cpu_percent':round(sum(p['cpu_percent'] for p in procs),2),'rss_note':'RSS sum may double-count shared pages'}

def process_stats():
    roots=service_roots()
    try: rows=subprocess.check_output(['ps','-axo','pid=,ppid=,rss=,%cpu=,comm='],text=True).splitlines()
    except Exception: rows=[]
    return parse_ps(rows,roots)

def parse_memory_pressure(text):
    m=re.search(r'System-wide memory free percentage:\s*([\d.]+)%',text,re.I)
    return float(m.group(1)) if m else None

def system_memory():
    out={'memory_pressure':None,'memory_free_percent':None,'swap_used_bytes':None}
    if platform.system()=='Darwin':
        try:
            pressure=subprocess.check_output(['memory_pressure'],text=True,timeout=2)
            out['memory_pressure']=pressure.strip().splitlines()[-1][:240]
            out['memory_free_percent']=parse_memory_pressure(pressure)
        except Exception: pass
        try:
            sw=subprocess.check_output(['sysctl','vm.swapusage'],text=True,timeout=2); m=re.search(r'used = ([\d.]+)([MKG])',sw)
            if m: out['swap_used_bytes']=int(float(m.group(1))*{'K':1024,'M':1024**2,'G':1024**3}[m.group(2)])
        except Exception: pass
    else:
        try:
            vals={}
            for ln in pathlib.Path('/proc/meminfo').read_text().splitlines():
                k,v,*_=ln.replace(':','').split(); vals[k]=int(v)*1024
            out['memory_free_percent']=round(100*vals.get('MemAvailable',0)/vals.get('MemTotal',1),2)
            out['memory_pressure']='available_bytes='+str(vals.get('MemAvailable',0))
            out['swap_used_bytes']=vals.get('SwapTotal',0)-vals.get('SwapFree',0)
        except Exception: pass
    return out

def compact_api(api):
    # Persist only requested metrics, never full endpoint payloads.
    return {ep:{k:v for k,v in result.items() if k!='data'} for ep,result in api.items()}

def sample(plan_id):
    api={ep:get_json(BASE+ep) for ep in ENDPOINTS}
    raw_plan=api['/api/inbox/plan'].get('data',{}); plan=raw_plan.get('plan') or raw_plan.get('last')
    if not plan or (plan_id and plan.get('id')!=plan_id): plan=None
    gen=api['/api/gen'].get('data',{}); queue=gen.get('queue')
    live=api['/api/live'].get('data',{}); sources=[]
    for s in live.get('sources',[]): sources.append({k:s.get(k) for k in ('id','state','online','age_s') if k in s})
    if plan:
        plan={k:plan.get(k) for k in ('id','state','items','quota','counts','total','last_error') if k in plan}
    ps=process_stats(); mem=system_memory()
    return {'at':dt.datetime.now(dt.timezone.utc).isoformat(),'api':compact_api(api),'queue':queue,'plan':plan,'live_sources':sources,'processes':ps,'system_memory':mem}

def percentile(vals,q):
    if not vals:return None
    vals=sorted(vals); return round(vals[min(len(vals)-1,int((len(vals)-1)*q))],2)

def summarize(records,plan_id,end_reason,start_swap=None):
    lat={ep:[r['api'][ep]['latency_ms'] for r in records if r['api'][ep]['ok']] for ep in ENDPOINTS}
    errors={ep:sum(not r['api'][ep]['ok'] for r in records) for ep in ENDPOINTS}
    cases={}
    for r in records:
        p=r.get('plan') or {}
        if p.get('id')==plan_id:
            for item in p.get('items',[]): cases[item.get('key') or item.get('code') or 'unknown']=item.get('status','unknown')
    swaps=[r['system_memory'].get('swap_used_bytes') for r in records if r['system_memory'].get('swap_used_bytes') is not None]
    free=[r['system_memory'].get('memory_free_percent') for r in records if r['system_memory'].get('memory_free_percent') is not None]
    cpu=[r['processes']['cpu_percent'] for r in records]
    rss=[r['processes']['rss_kb'] for r in records]
    return {'plan_id':plan_id,'samples':len(records),'peak_rss_kb':max(rss,default=0),'peak_cpu_percent':max(cpu,default=0),'cpu_note':'ps CPU percentage is the sampled process report, not instantaneous utilization or normalized to total machine capacity','min_memory_free_percent':min(free,default=None),'swap_delta_bytes':(swaps[-1]-start_swap) if swaps and start_swap is not None else (swaps[-1]-swaps[0] if len(swaps)>1 else 0 if swaps else None),'latency_ms':{'p50':percentile([x for v in lat.values() for x in v],.5),'p95':percentile([x for v in lat.values() for x in v],.95),'per_endpoint_p95':{ep:percentile(v,.95) for ep,v in lat.items()}},'api_errors':errors,'case_terminal_states':cases,'end_reason':end_reason,'rss_note':'RSS sum may double-count shared pages'}

def plan_end_reason(plan, queue):
    """Return a stop reason only once no plan item is actually running."""
    if not plan:
        return None
    item_running=any(str(i.get('status','')).lower()=='running' for i in plan.get('items',[]))
    queued_running=bool((queue or {}).get('running'))
    if item_running or queued_running:
        return None
    state=str(plan.get('state','')).lower()
    quota_active=bool((plan.get('quota') or {}).get('active'))
    if quota_active:
        return 'quota_waiting'
    if state=='paused':
        return 'paused_idle'
    if state in TERMINAL:
        if (queue or {}).get('queued'):
            return None
        return 'plan_terminal'
    return None

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('--plan-id'); ap.add_argument('--max-seconds',type=int,default=3600); ap.add_argument('--output-dir',required=True); ap.add_argument('--once',action='store_true'); a=ap.parse_args()
    out=pathlib.Path(a.output_dir); out.mkdir(parents=True,exist_ok=True); path=out/'monitor.jsonl'; records=[]; start=time.monotonic(); end_reason='max_seconds'; start_swap=None
    try:
        with path.open('a',encoding='utf-8') as f:
            while True:
                rec=sample(a.plan_id); records.append(rec)
                sw=rec['system_memory'].get('swap_used_bytes')
                if start_swap is None and sw is not None:start_swap=sw
                f.write(json.dumps(rec,ensure_ascii=False)+'\n'); f.flush()
                p=rec.get('plan') or {}
                if a.once: end_reason='once'; break
                if a.plan_id and p.get('id')==a.plan_id:
                    maybe_reason=plan_end_reason(p,rec.get('queue'))
                    if maybe_reason:
                        end_reason=maybe_reason
                        break
                if time.monotonic()-start>=a.max_seconds:
                    end_reason='max_seconds'
                    break
                time.sleep(max(0,10-(time.monotonic()-start)%10))
    except KeyboardInterrupt: end_reason='interrupted'
    finally:
        (out/'summary.json').write_text(json.dumps(summarize(records,a.plan_id,end_reason,start_swap),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
if __name__=='__main__':main()
