"""Date-bounded Yahoo daily series for H083's existing single-symbol retry."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import json
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
import math

import pandas as pd

NY=ZoneInfo("America/New_York")
FIELDS=("Open","High","Low","Close","Volume")
BYTE_CAP=700_000


def parse(payload, symbol, start, asof):
    """Use a whole adjusted series; reject spot snapshots disguised as daily bars."""
    chart=payload["chart"]
    results=chart.get("result") or []
    if chart.get("error") or len(results)!=1:return pd.DataFrame()
    data=results[0];meta=data["meta"]
    if (meta.get("symbol"),meta.get("exchangeTimezoneName"),meta.get("currency"),meta.get("dataGranularity"))!=(
        symbol,"America/New_York","USD","1d"):
        return pd.DataFrame()
    if meta.get("instrumentType") not in {"EQUITY","ETF"}:return pd.DataFrame()
    stamps=data["timestamp"]
    q=data["indicators"]["quote"]; a=data["indicators"]["adjclose"]
    if len(q)!=1 or len(a)!=1:return pd.DataFrame()
    arrays=[q[0][field.lower()] for field in FIELDS]+[a[0]["adjclose"]]
    if not stamps or len(stamps)>1000 or any(len(x)!=len(stamps) for x in arrays):return pd.DataFrame()
    rows={};seen=set()
    for stamp, raw in zip(stamps,zip(*arrays)):
        if type(stamp) is not int:return pd.DataFrame()
        dt=datetime.fromtimestamp(stamp,NY)
        day=dt.date()
        if not start<=day<=asof:continue
        if day in seen:return pd.DataFrame()
        seen.add(day)
        if day==asof and dt.time()!=time(9,30):
            # Some one-day requests return a stale last quote or post-market
            # print. That is not the regular session's historical daily bar.
            continue
        if not all(type(v) in (float,int) and math.isfinite(v) for v in raw):continue
        o,h,l,c,v,adj=raw
        if c<=0 or adj<=0:continue
        if day==asof and (v<=0 or not 0<l<=min(o,c)<=max(o,c)<=h):continue
        ratio=adj/c
        rows[pd.Timestamp(day)]=(o*ratio,h*ratio,l*ratio,adj,v)
    return pd.DataFrame.from_dict(rows,orient="index",columns=FIELDS).sort_index()


def fetch(ticker, asof):
    """One bounded request; no additional request or partial-bar stitching."""
    date=pd.Timestamp(asof).date()
    start=date-timedelta(days=1097)
    end=date+timedelta(days=1)
    symbol=ticker.replace(".","-")
    query=urlencode({"period1":int(datetime.combine(start,time.min,NY).timestamp()),
                     "period2":int(datetime.combine(end,time.min,NY).timestamp()),
                     "interval":"1d","includeAdjustedClose":"true"})
    u=f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol,safe='')}?{query}"
    req=Request(u,headers={"User-Agent":"Mozilla/5.0","Accept":"application/json"})
    with urlopen(req,timeout=8) as response:
        raw=response.read(BYTE_CAP+1)
    if len(raw)>BYTE_CAP:return pd.DataFrame()
    return parse(json.loads(raw),symbol,start,date)
