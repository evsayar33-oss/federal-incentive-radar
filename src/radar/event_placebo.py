"""Independent, exploratory event-vs-matched-prior-window control.

The current data snapshot is not a point-in-time universe. A no-recorded-event
window is not proof of no news. No changes to H083 or alpha qualification.
"""
from bisect import bisect_left
from collections import defaultdict
import numpy as np
import pandas as pd

VERSION = "federal_event_matched_prior_v1"
HORIZONS = (5, 20, 60)
LOOKBACK = 20
SEARCH_SESSIONS = 252
# Fixed calipers for 20-session relative return, SPY return, daily stock volatility.
SCALES = np.array([.05, .03, .01])
MAX_COMPONENT_DISTANCE = 2.
MIN_CONTROLS, MAX_CONTROLS = 2, 3
COST = .005


def _arrays(stock, spy):
    """No fill, and no use of post-feature prices in matching."""
    s = stock.reindex(spy.index).astype(float)
    b = spy.astype(float)
    s = s.where(np.isfinite(s) & (s > 0))
    b = b.where(np.isfinite(b) & (b > 0))
    sr = s.pct_change(fill_method=None)
    br = b.pct_change(fill_method=None)
    f = pd.DataFrame({
        "relative": s / s.shift(LOOKBACK) - b / b.shift(LOOKBACK),
        "market": b / b.shift(LOOKBACK) - 1,
        "vol": sr.rolling(LOOKBACK).std(ddof=0),
    })
    f = f.where((sr.rolling(LOOKBACK).count() == LOOKBACK)
                & (br.rolling(LOOKBACK).count() == LOOKBACK), np.nan, axis=0)
    return s.to_numpy(), b.to_numpy(), f.to_numpy()


def _mark(s, b, entry, end):
    if entry < 0 or end >= len(b):
        return None
    if not (np.isfinite(s[entry:end+1]).all() and np.isfinite(b[entry:end+1]).all()):
        return None
    return float(s[end]/s[entry] - b[end]/b[entry])


def _path_stats(s,b,entry,end):
    path=s[entry:end+1]/s[entry]-b[entry:end+1]/b[entry]
    return {"adverse":float(-path.min()),"favourable":float(path.max()),
            "below_benchmark_sessions":int(np.count_nonzero(path[1:]<0)),
            "late_excess":float(path[-1]-path[5]) if end-entry>5 else None}


def _candidates(s, b, features, event_positions, entry, feature, horizon):
    lag = entry - feature
    if feature < LOOKBACK or not np.isfinite(features[feature]).all():
        return []
    choices = []
    # Every control outcome ends strictly before the real feature close.
    for p in range(max(LOOKBACK+lag, entry-SEARCH_SESSIONS), feature-horizon):
        q = p+horizon
        start = p-lag-LOOKBACK
        i = bisect_left(event_positions, start)
        if i < len(event_positions) and event_positions[i] <= q:
            continue
        d = np.abs(features[p-lag]-features[feature])/SCALES
        if not np.isfinite(d).all() or np.max(d) > MAX_COMPONENT_DISTANCE:
            continue
        mark = _mark(s, b, p, q)
        if mark is not None:
            choices.append((float(np.linalg.norm(d)), p, q, mark))
    # Deterministic nearest-neighbour matching; outcome never affects sorting.
    selected = []
    for c in sorted(choices, key=lambda x: (x[0], x[1])):
        if any(c[1] <= x[2] and x[1] <= c[2] for x in selected):
            continue
        selected.append(c)
        if len(selected) == MAX_CONTROLS:
            break
    return selected


def study(events, prices):
    spy = prices["SPY"]
    days = spy.index
    grouped = defaultdict(list)
    for e in events:
        grouped[e["ticker"]].append(e)
    results, coverage = [], defaultdict(lambda: defaultdict(int))
    for ticker, group in sorted(grouped.items()):
        group.sort(key=lambda e: (e["known"], e["event_id"]))
        positions = sorted({int(days.searchsorted(e["day"], side="left")) for e in group})
        stock = prices.get(ticker)
        arrays = _arrays(stock, spy) if stock is not None else None
        held = {}
        for e in group:
            entry = int(days.searchsorted(e["day"], side="right"))
            feature = int(days.searchsorted(e["day"], side="left"))-1
            for horizon in HORIZONS:
                counter=coverage[(e["family"],horizon)]
                counter["events"]+=1
                end=entry+horizon
                if arrays is None:
                    counter["missing_stock"]+=1
                    continue
                if feature < LOOKBACK or not np.isfinite(arrays[2][feature]).all():
                    counter["missing_feature"]+=1
                    continue
                if end >= len(days):
                    counter["pending_outcome"]+=1
                    continue
                raw = _mark(*arrays[:2],entry,end)
                if raw is None:
                    counter["missing_outcome"]+=1
                    continue
                if entry <= held.get(horizon,-1):
                    counter["overlapping_event"]+=1
                    continue
                matches = _candidates(*arrays, positions, entry, feature, horizon)
                if len(matches)<MIN_CONTROLS:
                    counter["insufficient_controls"]+=1
                    continue
                held[horizon]=end
                counter["matched"]+=1
                baseline=float(np.mean([m[3] for m in matches]))
                event_path=_path_stats(*arrays[:2],entry,end)
                control_paths=[_path_stats(*arrays[:2],p,q) for _,p,q,_ in matches]
                control_path={k:float(np.mean([m[k] for m in control_paths])) if event_path[k] is not None else None for k in event_path}
                results.append({
                    "event_id":e["event_id"],"family":e["family"],"ticker":ticker,
                    "known_utc":e["known"].isoformat(),"horizon":horizon,
                    "feature_day":str(days[feature].date()),
                    "entry_day":str(days[entry].date()),"exit_day":str(days[end].date()),
                    "event_excess_after_cost":raw-COST,
                    "control_excess_after_cost":baseline-COST,"paired_delta":raw-baseline,
                    "paired_path":{"event":event_path,"matched_control_mean":control_path,
                                   "delta":{k:event_path[k]-control_path[k] if event_path[k] is not None else None for k in event_path}},
                    "controls":[{"entry_day":str(days[p].date()),"exit_day":str(days[q].date()),
                                 "feature_day":str(days[p-(entry-feature)].date()),
                                 "distance":dist,"excess_after_cost":mark-COST}
                                for dist,p,q,mark in matches]})
    summary=[]
    for (family,horizon),counts in sorted(coverage.items()):
        rows=[r for r in results if r["family"]==family and r["horizon"]==horizon]
        summary.append({"family":family,"horizon":horizon,"coverage":dict(counts),
                        "mean_paired_delta":float(np.mean([r["paired_delta"] for r in rows])) if rows else None,
                        "mean_paired_adverse_delta":float(np.mean([r["paired_path"]["delta"]["adverse"] for r in rows])) if rows else None,
                        "mean_paired_late_excess_delta":float(np.mean([r["paired_path"]["delta"]["late_excess"] for r in rows])) if rows and horizon>5 else None,
                        "positive_paired_events":sum(r["paired_delta"]>0 for r in rows)})
    return {"schema":VERSION,"research_only":True,"h083_untouched":True,
            "paper_approved":False,"live_allowed":False,"summary":summary,"pairs":results,
            "limitations":["Current snapshot, not point-in-time universe.",
                           "Controls have no recorded qualifying event, not proven absence of news.",
                           "Correlated tickers/horizons and reused historical controls; descriptive means only.",
                           "Close reference, fixed hypothetical costs; no real fills or causal alpha proof."]}
