"""Research-only causal event grid on native event feed + exact daily closes.

Different from H083 and original five alpha hypotheses. Event families never
share fabricated timestamps. No use of post-signal price as a feature.
Historical event replay/current universe: not prospective or accepted alpha.
"""
from itertools import product
from .exit_policy_research import compare_peer as compare_exits, add as add_exits, report as exit_report
from math import isfinite
import pandas as pd

VERSION="federal_native_event_grid_v1"
FAMILIES=("federal_award","policy_regulatory","direct_private_recipient")
WINDOWS=(5,20,60)
MODES=("event_only","relative_pct","zscore","mean_reference","sector_relative",
       "relative_and_sector","relative_and_zscore")
HORIZONS=(5,20,60)
SIDES=(1,-1)
COSTS=(.0025,.005)
RULES=tuple((f,n,m,h,s) for f,n,m,h,s in product(FAMILIES,WINDOWS,MODES,HORIZONS,SIDES)
            if m!="event_only" or n==WINDOWS[0])

def signal_features(event,prices, *, include_marks=True):
    stock=prices.get(event["ticker"]);spy=prices["SPY"]
    if stock is None:return None
    d=spy.index;entry=int(d.searchsorted(event["day"],side="right"));at=entry-1
    if at<0 or at>=len(d) or d[at] not in stock.index:return None
    current=float(stock.loc[d[at]])
    if not isfinite(current) or current<=0:return None
    value={};outcomes={}
    for n in WINDOWS:
        if at<n:continue
        dates=d[at-n:at]
        past=stock.reindex(dates)
        if len(past)!=n or past.isna().any() or (past<=0).any():continue
        pct=current/float(past.iloc[0])-float(spy.loc[d[at]]/spy.loc[dates[0]])
        sd=float(past.std(ddof=0));mean=float(past.mean())
        z=(current-mean)/sd if sd>0 else None
        sector=prices.get(event.get("sector_etf",""))
        sector_rel=None
        if sector is not None and d[at] in sector.index and dates[0] in sector.index and sector.loc[dates[0]]>0:
            sector_rel=float(sector.loc[d[at]]/sector.loc[dates[0]]-spy.loc[d[at]]/spy.loc[dates[0]])
        value[n]={"relative_pct":pct,"zscore":z,"mean_reference":current/mean-1,"sector_relative":sector_rel}
    for h in HORIZONS if include_marks else ():
        end=entry+h
        if end>=len(d) or entry>=len(d):continue
        a,b=d[entry],d[end]
        if a not in stock.index or b not in stock.index:continue
        p,q,sp,sq=map(float,(stock.loc[a],stock.loc[b],spy.loc[a],spy.loc[b]))
        if not all(isfinite(x) and x>0 for x in (p,q,sp,sq)):continue
        outcomes[h]=(a,b,q/p-1,sq/sp-1)
    return value,outcomes

def qualifies(vals,mode):
    if mode=="event_only":return True
    if mode=="relative_and_sector":keys=("relative_pct","sector_relative")
    elif mode=="relative_and_zscore":keys=("relative_pct","zscore")
    else:keys=(mode,)
    if any(vals.get(k) is None or not isfinite(vals[k]) for k in keys):return None
    return all(vals[k]>(1.0 if k=="zscore" else .005) for k in keys)

def unique_events(events):
    """First known occurrence of an explicit event identity per issuer/family.
    Multiple publishers or revisions of the same ID are not new events.
    Different IDs may still be economically related; no independence claim.
    """
    seen=set()
    for event in sorted(events,key=lambda e:(e["known"],e["event_id"],e["ticker"],e["source"] if "source" in e else "")):
        eid=event["event_id"]
        key=(event["family"],event["ticker"],eid)
        if not isinstance(eid,str) or not eid.strip() or key in seen:continue
        seen.add(key)
        yield event


def study(events,prices):
    # Precompute each source event exactly once; aggregate, never duplicate raw event rows.
    batches={f:[] for f in FAMILIES}
    unique=list(unique_events(events))
    for event in unique:
        if event["family"] not in batches:continue
        features=signal_features(event,prices)
        if features is not None:batches[event["family"]].append((event,features))
    results=[]
    # Cache identical issuer/event/horizon/side paths once across entry rules.
    exit_cache={}
    for family,n,mode,h,side in RULES:
        held={};n_ready=0;missing=0;n_active=0;gross=0.;costed=[0.,0.];year={};exit_book={};recovery_book={};exit_missing=0
        for e,(features,marks) in batches[family]:
            ok=qualifies(features.get(n,{}),mode)
            if ok is None or h not in marks:missing+=1;continue
            n_ready+=1
            if not ok:continue
            a,b,raw,bench=marks[h]
            if e["ticker"] in held and a<=held[e["ticker"]]:continue
            held[e["ticker"]]=b;n_active+=1
            key=(e["ticker"],a,b,side)
            if key not in exit_cache:
                ds=prices["SPY"].loc[a:b].index
                stock=prices[e["ticker"]].reindex(ds).tolist();bench_path=prices["SPY"].reindex(ds).tolist()
                if len(ds)==h+1 and all(isfinite(x) and x>0 for x in stock+bench_path):
                    vals=[side*(x/stock[0]-y/bench_path[0]) for x,y in zip(stock,bench_path)]
                    exit_cache[key]=compare_exits(vals[:-1],vals,COSTS[0])
                else:exit_cache[key]={}
            replay=exit_cache[key]
            if replay:
                add_exits(exit_book,str(a.year),replay)
                if replay["fixed"]["net"]<=0:add_exits(recovery_book,str(a.year),replay)
            else:exit_missing+=1
            signed=side*(raw-bench);gross+=signed
            for i,c in enumerate(COSTS):costed[i]+=signed-c
            y=year.setdefault(str(a.year),[0,0.]);y[0]+=1;y[1]+=signed-COSTS[1]
        results.append({"family":family,"lookback":n,"mode":mode,"hold_sessions":h,"direction":side,
                        "ready":n_ready,"missing":missing,"nonoverlap_active":n_active,
                        "mean_excess_before_cost":gross/n_active if n_active else None,
                        "mean_excess_costed":[v/n_active if n_active else None for v in costed],"yearly_stress":year,
                        "exit_next_close_reference_only":{"cost":COSTS[0],"missing":exit_missing,"by_year":exit_report(exit_book)},
                        "strategy_recovery":{"original_nonpositive_diagnostic_by_year":exit_report(recovery_book),
                                             "outcome_conditioned":True,"untouched_oos":False}})
    return {"schema":VERSION,"planned":len(RULES),"unique_explicit_event_issuer_keys":len(unique),"input_event_rows":len(events),
            "cross_id_independence_proven":False,"with_exposure":sum(r["nonoverlap_active"]>0 for r in results),
            "research_only":True,"h083_untouched":True,"paper_approved":False,"live_allowed":False,
            "limitations":"Current-universe event replay, hypothetical close reference, signed benchmark-relative controls; no PIT survival proof.",
            "results":results}
