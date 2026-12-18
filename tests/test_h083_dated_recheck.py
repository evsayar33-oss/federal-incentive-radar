from datetime import date, datetime
from zoneinfo import ZoneInfo
import pandas as pd
from radar import price_resilience as P
from radar import yahoo_dated as Y
from test_h083_partial_price_recovery import _bars

D=date(2026,12,11)

def payload(at="09:30:00",volume=1100,symbol="ACME",final_close=105):
    t=int(datetime.fromisoformat(f"{D}T{at}").replace(tzinfo=ZoneInfo("America/New_York")).timestamp())
    return {"chart":{"result":[{"meta":{"symbol":symbol,"exchangeTimezoneName":"America/New_York",
           "currency":"USD","instrumentType":"EQUITY","dataGranularity":"1d"},"timestamp":[t],
           "indicators":{"quote":[{"open":[100],"high":[110],"low":[98],"close":[final_close],"volume":[volume]}],
                         "adjclose":[{"adjclose":[52.5]}]}}]}}


def test_dated_parser_retains_adjustment_and_rejects_non_daily_tail():
    data=Y.parse(payload(),"ACME",D,D)
    assert data.loc[pd.Timestamp(D),"Close"]==52.5
    assert data.loc[pd.Timestamp(D),"Open"]==50
    for bad in (payload(at="16:00:00"),payload(volume=0),payload(symbol="OTHER"),payload(final_close=120)):
        assert Y.parse(bad,"ACME",D,D).empty


def test_dated_retry_uses_only_existing_slot_and_unbroken_history():
    spy=_bars()
    target=spy.index[-1]
    stale=_bars().iloc[:-1]
    calls=[]
    def dated(t,session):
        calls.append((t,session))
        return _bars()
    kwargs=dict(yahoo_loader=lambda ns,p:({"SPY":spy,"ACME":stale},[]),
                dated_loader=dated,single_loader=lambda *a: (_ for _ in ()).throw(AssertionError()),
                fallback=lambda t:pd.DataFrame(),independent_loader=lambda *a:pd.DataFrame(),
                required_asof=target,max_fallback=1,max_independent=0)
    _,r=P.download_bars(["SPY","ACME"],**kwargs)
    assert calls==[("ACME",target)]
    assert r["dated_recheck_recovered"]==["ACME"]
    assert r["providers"]["ACME"]=="YAHOO_DATED_RECHECK_ADJUSTED"
    # Exact price cannot bypass the actual 200-session benchmark grid.
    kwargs["dated_loader"]=lambda *_:_bars().drop(spy.index[-25])
    bars,r=P.download_bars(["SPY","ACME"],**kwargs)
    assert target not in bars["ACME"].index
    assert r["single_recheck_rejected"]["ACME"]=="INCOMPLETE_BENCHMARK_CALENDAR"



def test_exact_gap_dated_failure_can_recover_with_ordinary_single_chart():
    spy=_bars()
    target=spy.index[-1]
    stale=spy.iloc[:-1]
    calls=[]
    def single(t,period):
        calls.append(t)
        return spy.copy()
    bars,r=P.download_bars(["SPY","ACME"],yahoo_loader=lambda ns,p:({"SPY":spy,"ACME":stale},[]),
        dated_loader=lambda *_:stale,single_loader=single,
        fallback=lambda t:pd.DataFrame(),independent_loader=lambda *a:pd.DataFrame(),
        required_asof=target,max_fallback=1,max_independent=0)
    assert calls==["ACME"]
    assert r["alternate_single_recovered"]==["ACME"]
    assert r["independent_recovered"]==0
    assert target in bars["ACME"].index
    assert r["providers"]["ACME"]=="YAHOO_SINGLE_RECHECK_ADJUSTED"


def test_stale_spy_uses_exact_primary_before_independent():
    spy=_bars()
    target=spy.index[-1]
    stale=spy.iloc[:-1]
    calls=[]
    def dated(t,session):
        calls.append((t,session))
        return spy.copy()
    bars,r=P.download_bars(["SPY"],yahoo_loader=lambda *_:({"SPY":stale},[]),
        dated_loader=dated,single_loader=lambda *_:stale,
        fallback=lambda _:pd.DataFrame(),independent_loader=lambda *_:spy,
        required_asof=target,max_fallback=1,max_independent=1)
    assert calls==[("SPY",target)]
    assert r["providers"]["SPY"]=="YAHOO_DATED_RECHECK_ADJUSTED"
    assert r["independent_attempted"]==0
    assert target in bars["SPY"].index


def test_stale_spy_invalid_dated_response_keeps_secondary_provenance():
    spy=_bars()
    target=spy.index[-1]
    stale=spy.iloc[:-1]
    bars,r=P.download_bars(["SPY"],yahoo_loader=lambda *_:({"SPY":stale},[]),
        dated_loader=lambda *_:stale,single_loader=lambda *_:stale,
        fallback=lambda _:pd.DataFrame(),independent_loader=lambda *_:spy,
        required_asof=target,max_fallback=1,max_independent=1)
    assert r["providers"]["SPY"]=="TWELVE_DATA_INDEPENDENT_ADJUSTMENT_CHECKED"
    assert r["dated_recheck_recovered"]==[]
