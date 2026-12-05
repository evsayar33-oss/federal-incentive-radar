import unittest,tempfile
from pathlib import Path
from datetime import datetime,timezone,timedelta
from usd_regime_reference import reference,persist_ref,digest,GCR,AUDIT,AXES
T=datetime(2026,12,5,tzinfo=timezone.utc)
def seal(x):return {**x,'sha256':digest(x)}
def fixtures():
 b={'research_only':True,'trade_authorized':False,'paper_approved':False};r=seal(b|{'schema':'GCR.usd-regime.v2','observed_at':T.isoformat(),'status':'PARTIAL','features':{},'event_keys':{},'market_values':{},'source_errors':{},'sources':{},'regimes':{k:{} for a in AXES.values() for k in a},'missing_features':['example']});s=seal(b|{'schema':'GCR.usd-regime.v2','latest_event_sha256':r['sha256']});a=seal(b|{'schema':'QS.usd-regime-audit.v2','status':'VERIFIED_RESEARCH_ONLY','checked_at':T.isoformat(),'source_event_sha256':r['sha256'],'source_summary_sha256':s['sha256']})
 return r,s,a
class Test(unittest.TestCase):
 def test_verified_all_and_dedup(self):
  r,s,a=fixtures()
  def read(u):return a if u==AUDIT else s if u.endswith('summary.json') else r
  for repo in AXES:
   x=reference(repo,T,read);self.assertEqual(x['status'],'VERIFIED_RESEARCH_ONLY');self.assertFalse(x['trade_authorized']);self.assertEqual(set(x['context']),set(AXES[repo]))
   with tempfile.TemporaryDirectory() as d:
    p=Path(d)/'refs.jsonl';self.assertTrue(persist_ref(p,x));self.assertFalse(persist_ref(p,x));self.assertNotIn('"context"',p.read_text())
 def test_fail_closed(self):
  r,s,a=fixtures()
  def read(u):return a if u==AUDIT else s if u.endswith('summary.json') else r
  self.assertEqual(reference('eaverse',T+timedelta(days=4),read)['status'],'STALE_OR_FUTURE')
  a['source_event_sha256']='bad'
  self.assertEqual(reference('eaverse',T,read)['status'],'UNVERIFIED_OR_MISSING')
  def broken(u):raise OSError()
  self.assertEqual(reference('eaverse',T,broken)['status'],'UNVERIFIED_OR_MISSING')
if __name__=='__main__':unittest.main()
