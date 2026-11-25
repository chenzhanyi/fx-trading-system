import importlib.util, pathlib, tempfile, unittest
p=pathlib.Path(__file__).parents[1]/'scripts'/'monitor_strategy_batch.py'
spec=importlib.util.spec_from_file_location('monitor',p); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
class MonitorTests(unittest.TestCase):
 def test_fake_http(self):
  class Resp:
   status=200
   def __enter__(self): return self
   def __exit__(self,*a): pass
   def read(self): return b'{"ok":true}'
  old=m.urllib.request.urlopen; m.urllib.request.urlopen=lambda *a,**k:Resp()
  try: self.assertEqual(m.get_json('http://fake')['data'],{'ok':True})
  finally: m.urllib.request.urlopen=old
 def test_sampling_summary(self):
  payloads={'/api/status':{'gen':{'queued':2}},'/api/gen':{'queue':{'queued':[1,2],'running':{'a':1}}},'/api/inbox/plan':{'plan':{'id':'p1','state':'running','items':[{'key':'a','status':'done'}]}},'/api/live':{'sources':[{'id':'demo','online':True,'age_s':1}]}}
  old=(m.get_json,m.process_stats,m.system_memory)
  m.get_json=lambda u:{'ok':True,'status':200,'latency_ms':10,'data':payloads[u.replace(m.BASE,'')]}; m.process_stats=lambda:{'rss_kb':123,'cpu_percent':2,'processes':[],'rss_note':'x'}; m.system_memory=lambda:{'memory_free_percent':42,'swap_used_bytes':100}
  try:
   r=m.sample('p1'); self.assertEqual(r['queue']['queued'],[1,2]); self.assertEqual(r['live_sources'][0]['age_s'],1)
   s=m.summarize([r],'p1','once',100); self.assertEqual(s['peak_rss_kb'],123); self.assertEqual(s['case_terminal_states'],{'a':'done'}); self.assertEqual(s['min_memory_free_percent'],42)
  finally:m.get_json,m.process_stats,m.system_memory=old
 def test_ps_spaces_and_descendants(self):
  # Derive absolute fixture paths from a temporary root while retaining the
  # app bundle, Unicode, and spaces that the ps parser must handle.
  with tempfile.TemporaryDirectory() as temporary:
   root=pathlib.Path(temporary)
   app=root/'Applications'/'外匯系統管理.app'/'Contents'/'MacOS'/'SystemManager'
   worker=root/'Documents'/'外匯 交易'/'bin'/'python'
   rows=[f'501 1 900 2.5 {app}',f'502 501 1000 3.0 {worker}']
   ps=m.parse_ps(rows,{501:{'service':'console','name':'SystemManager.app'}})
   self.assertEqual({x['pid'] for x in ps['processes']},{501,502}); self.assertEqual(ps['rss_kb'],1900)
 def test_memory_pressure_semantics(self):
  self.assertEqual(m.parse_memory_pressure('System-wide memory free percentage: 37%'),37)
  self.assertIsNone(m.parse_memory_pressure('Pages free: 123; Pages inactive: 999999'))
 def test_plan_end_conditions(self):
  base={'id':'p','state':'running','quota':{'active':False},'items':[{'status':'pending'},{'status':'waiting'}]}
  self.assertIsNone(m.plan_end_reason(base,{'running':{}}))
  self.assertIsNone(m.plan_end_reason(base,{'running':{'worker':'step'}}))
  quota={**base,'quota':{'active':True}}
  self.assertEqual(m.plan_end_reason(quota,{'running':{}}),'quota_waiting')
  paused={**base,'state':'paused'}
  self.assertEqual(m.plan_end_reason(paused,{'running':{}}),'paused_idle')
  done={**base,'state':'done'}
  self.assertIsNone(m.plan_end_reason(done,{'running':{},'queued':['another-item']}))
  self.assertEqual(m.plan_end_reason(done,{'running':{}}),'plan_terminal')
if __name__=='__main__':unittest.main()
