"""Public read-only fiscal context, separate from all trading and strategy gates."""
import argparse,hashlib,json
from datetime import datetime,timezone,timedelta
from pathlib import Path
from urllib.request import urlopen,Request

GCR='https://raw.githubusercontent.com/evsayar33-oss/global_capital_radar/main/history/usd_fiscal_stablecoin/regime_v2/'
AUDIT='https://raw.githubusercontent.com/evsayar33-oss/quant_superlab/main/decisions/usd/fiscal_regime_audit.json'
AXES={
 'eaverse':['USD_EXTERNAL_FX','USD_FUNDING_STRESS','UST_DURATION_RISK','USD_STABLECOIN_DEMAND','US_FISCAL_SUSTAINABILITY'],
 'early_accumulation_radar':['USD_STABLECOIN_DEMAND','USD_FUNDING_STRESS','UST_SHORT_END_DEMAND','USD_PRIVATE_GLOBAL_DEMAND'],
 'federal-incentive-radar':['US_FISCAL_SUSTAINABILITY','UST_DURATION_RISK','UST_SHORT_END_DEMAND','USD_DOMESTIC_REAL_VALUE'],
 'bist_orderflow_quant':['USD_EXTERNAL_FX','USD_DOMESTIC_REAL_VALUE','USD_FUNDING_STRESS','USD_PRIVATE_GLOBAL_DEMAND'],
 'tier1_quant_terminal':['USD_EXTERNAL_FX','USD_DOMESTIC_REAL_VALUE','USD_OFFICIAL_RESERVE_DEMAND','USD_PRIVATE_GLOBAL_DEMAND','USD_STABLECOIN_DEMAND','UST_SHORT_END_DEMAND','UST_DURATION_RISK','USD_FUNDING_STRESS','US_FISCAL_SUSTAINABILITY'],
 'h054_spot_bot':['USD_STABLECOIN_DEMAND','USD_FUNDING_STRESS','UST_SHORT_END_DEMAND'],
 'us_f1_bot':['UST_DURATION_RISK','USD_PRIVATE_GLOBAL_DEMAND','USD_EXTERNAL_FX','US_FISCAL_SUSTAINABILITY'],
 'islem_onerisi_alarmi':['USD_EXTERNAL_FX','USD_FUNDING_STRESS','USD_STABLECOIN_DEMAND','UST_DURATION_RISK','USD_DOMESTIC_REAL_VALUE']}
LIMIT=2*1024*1024
def digest(x):return hashlib.sha256(json.dumps(x,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
def valid(x,s):return x.get('schema')==s and x.get('research_only') is True and x.get('trade_authorized') is False and x.get('paper_approved') is False and x.get('sha256')==digest({k:v for k,v in x.items() if k!='sha256'})
def read(url):
 with urlopen(Request(url,headers={'User-Agent':'public-fiscal-research/2'}),timeout=10) as r:b=r.read(LIMIT+1)
 if len(b)>LIMIT:raise ValueError('bounded receipt exceeded')
 return json.loads(b)
def clock(x):
 d=datetime.fromisoformat(x)
 if d.utcoffset()!=timedelta(0):raise ValueError('non UTC clock')
 return d
def reference(repo,now,reader=read):
 base={'repo':repo,'research_only':True,'trade_authorized':False,'paper_approved':False,'direction_authorized':False,'status':'UNVERIFIED_OR_MISSING','selected_axes':AXES[repo]}
 try:
  r,a,s=reader(GCR+'latest.json'),reader(AUDIT),reader(GCR+'summary.json')
  if not valid(r,'GCR.usd-regime.v2') or not valid(s,'GCR.usd-regime.v2') or not valid(a,'QS.usd-regime-audit.v2'):return base
  if a.get('status')!='VERIFIED_RESEARCH_ONLY' or a.get('source_event_sha256')!=r['sha256'] or a.get('source_summary_sha256')!=s['sha256'] or s.get('latest_event_sha256')!=r['sha256']:return {**base,'status':'WAITING_MATCHED_INDEPENDENT_AUDIT'}
  t,at=clock(r['observed_at']),clock(a['checked_at'])
  if not t<=at<=now or now-t>timedelta(days=3):return {**base,'status':'STALE_OR_FUTURE'}
  key=digest({'features':r['features'],'event_keys':r['event_keys'],'marks':r['market_values'],'errors':r['source_errors'],'source_periods':{k:[v['period_end'],v['values']] for k,v in r['sources'].items()}})[:16]
  u=GCR+'events/'+r['observed_at'][:10]+'-'+key+'.json'
  if reader(u)!=r:return base
  return {**base,'status':'VERIFIED_RESEARCH_ONLY','source_status':r['status'],'source_event_sha256':r['sha256'],'source_summary_sha256':s['sha256'],'audit_sha256':a['sha256'],'event_url':u,'observed_at':r['observed_at'],'audit_checked_at':a['checked_at'],'context':{k:r['regimes'][k] for k in AXES[repo]},'missing_features':r['missing_features']}
 except (OSError,ValueError,TypeError,KeyError,AttributeError):return base
def persist_ref(path,row):
 if row['status']!='VERIFIED_RESEARCH_ONLY':return False
 ref={k:row[k] for k in ('repo','research_only','trade_authorized','paper_approved','direction_authorized','status','source_event_sha256','source_summary_sha256','audit_sha256','event_url','observed_at','audit_checked_at','selected_axes')}
 if path.exists():
  for line in path.read_text().splitlines():
   old=json.loads(line)
   if old['source_event_sha256']==ref['source_event_sha256']:return False
 path.parent.mkdir(parents=True,exist_ok=True)
 with path.open('a') as f:f.write(json.dumps(ref,sort_keys=True,separators=(',',':'))+'\n')
 return True
def main():
 p=argparse.ArgumentParser();p.add_argument('--repo',choices=AXES,required=True);p.add_argument('--out',type=Path,required=True);p.add_argument('--ledger',type=Path,required=True);a=p.parse_args()
 r=reference(a.repo,datetime.now(timezone.utc));a.out.parent.mkdir(parents=True,exist_ok=True);a.out.write_text(json.dumps(r,sort_keys=True,indent=2)+'\n');n=persist_ref(a.ledger,r);print('USD_REGIME_REFERENCE',r['status'],'new_ref',n)
if __name__=='__main__':main()
