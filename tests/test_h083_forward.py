"""H083 autonomous research lifecycle: causal decisions, fills, gates, plans."""
from datetime import datetime, timezone
import json

import numpy as np
import pandas as pd
import pytest

from radar import h083_catalog as C
from radar import h083_forward as F

NOW=datetime(2026,11,30,23,0,tzinfo=timezone.utc)


def _index():
    return pd.DatetimeIndex(["2026-11-27","2026-11-30","2026-12-01",
                             "2026-12-30","2026-12-31","2027-01-04","2027-01-05"])


def _watch():
    return pd.DataFrame([{
        "ticker":"ACME","rule":rule,"rank":1,"score":1.,
        "feature_asof":"2026-11-30","event_id":"capex:1",
        "event_family":"corporate_capex","category":"plant",
        "source_url":"https://example.org/invest","market_regime":"RISK_ON",
    } for rule in F.RULES])


def _bars():
    dates=pd.DatetimeIndex(["2026-12-01","2027-01-04","2026-11-30"]).sort_values()
    return {ticker:pd.DataFrame({
        "Open":[100.,101.,103.],"High":[102.,103.,105.],
        "Low":[99.,100.,102.],"Close":[101.,102.,104.],
        "Volume":[1e6]*3},index=dates)
        for ticker in ["SPY","ACME"]}


def _cohorts():
    c,new=F.freeze_cohorts(pd.Timestamp("2026-11-30"),_index(),_watch(),
                            pd.DataFrame(columns=F.COHORT_COLS),NOW)
    assert len(c)==2 and len(new)==2
    return c


def test_catalog_contains_44_declared_unique_styles():
    cats=C.catalog()
    assert len(cats)==44
    assert cats.rule.nunique()==44
    assert (cats.monitoring=="FORWARD_PAPER_WATCH").sum()==2
    assert not cats.certified_alpha.any()


def test_three_news_families_are_not_alpha():
    news=C.news_catalog()
    assert len(news)==3 and not news.historical_alpha_confirmed.any()


def test_month_end_only_with_real_exchange_calendar_index():
    assert F._month_end_rebalance(pd.Timestamp("2026-11-27"),_index()) is None
    assert F._month_end_rebalance(pd.Timestamp("2026-11-30"),_index())==(
        pd.Timestamp("2026-12-01"),pd.Timestamp("2027-01-04"))


def test_cohorts_are_frozen_and_reruns_idempotent():
    old=_cohorts()
    new_total,new=F.freeze_cohorts(pd.Timestamp("2026-11-30"),_index(),_watch(),old,NOW)
    assert len(new_total)==2 and new.empty
    assert all(pd.Timestamp(x)>pd.Timestamp("2026-11-30") for x in old.entry_session)


def test_stale_features_refused():
    wrong=_watch()
    wrong.loc[0,"feature_asof"]="2026-11-27"
    with pytest.raises(ValueError,match="staleness"):
        F.freeze_cohorts(pd.Timestamp("2026-11-30"),_index(),wrong,
                         pd.DataFrame(columns=F.COHORT_COLS),NOW)


def test_initial_paper_fills_not_fabricated():
    c=_cohorts()
    f=F.capture_fills(pd.Timestamp("2026-11-30"),NOW,c,_bars(),
                      pd.DataFrame(columns=F.FILL_COLS))
    assert f.empty


def test_actual_session_and_prior_date_missed():
    c=_cohorts()
    now=datetime(2026,12,1,23,tzinfo=timezone.utc)
    fills=F.capture_fills(pd.Timestamp("2026-12-01"),now,c,_bars(),
                          pd.DataFrame(columns=F.FILL_COLS))
    assert len(fills)==4 # 2 rules x (ACME + SPY)
    assert set(fills.phase)=={"ENTRY"}
    assert fills.valid.astype(str).str.lower().eq("true").all()
    late=F.capture_fills(pd.Timestamp("2027-01-04"),
                         datetime(2027,1,4,23,tzinfo=timezone.utc),
                         c,_bars(),pd.DataFrame(columns=F.FILL_COLS))
    entry=late[late.phase.eq("ENTRY")]
    assert entry.issue.eq("MISSED_ACTUAL_SESSION").all()
    assert not entry.valid.astype(str).str.lower().eq("true").any()


def test_no_repainting_first_observed_fills():
    c=_cohorts()
    first=F.capture_fills(pd.Timestamp("2026-12-01"),
                          datetime(2026,12,1,23,tzinfo=timezone.utc),c,_bars(),
                          pd.DataFrame(columns=F.FILL_COLS))
    changed=_bars()
    changed["ACME"].loc[pd.Timestamp("2026-12-01"),"Open"]=9999
    second=F.capture_fills(pd.Timestamp("2026-12-01"),
                           datetime(2026,12,1,23,30,tzinfo=timezone.utc),
                           c,changed,first)
    assert len(second)==len(first)
    assert (second.open_usd==first.open_usd).all()


def test_monthly_costs_are_deducted_from_cash_account():
    buy={"X":100.,"SPY":100.}
    sell={"X":110.,"SPY":110.}
    net=F._net_month(buy,sell,["X"],5)
    assert 0<net<.02 # 1x $1990 position is only 19.9% of total account
    assert F._net_month(buy,sell,["X"],30)<net


def test_forward_result_requires_both_actual_month_opens():
    c=_cohorts()
    f=F.capture_fills(pd.Timestamp("2026-12-01"),
                      datetime(2026,12,1,23,tzinfo=timezone.utc),
                      c,_bars(),pd.DataFrame(columns=F.FILL_COLS))
    f=F.capture_fills(pd.Timestamp("2027-01-04"),
                      datetime(2027,1,4,23,tzinfo=timezone.utc),c,_bars(),f)
    results=F.resolve_months(datetime(2027,1,4,23,tzinfo=timezone.utc),
                             pd.Timestamp("2027-01-04"),c,f,
                             pd.DataFrame(columns=F.RESULT_COLS))
    assert len(results)==2
    assert results.complete.astype(str).str.lower().eq("true").all()
    assert (pd.to_numeric(results.net_return)<.01).all()
    assert (pd.to_numeric(results.excess_vs_spy)<0).all()


def test_missing_or_late_fill_causes_invalid_month():
    c=_cohorts()
    late=F.capture_fills(pd.Timestamp("2027-01-04"),
                         datetime(2027,1,4,23,tzinfo=timezone.utc),c,_bars(),
                         pd.DataFrame(columns=F.FILL_COLS))
    got=F.resolve_months(datetime(2027,1,4,23,tzinfo=timezone.utc),
                         pd.Timestamp("2027-01-04"),c,late,
                         pd.DataFrame(columns=F.RESULT_COLS))
    assert not got.complete.astype(str).str.lower().eq("true").any()
    again=F.resolve_months(datetime(2027,1,5,23,tzinfo=timezone.utc),
                           pd.Timestamp("2027-01-05"),c,late,got)
    assert len(again)==len(got)


def _results(n=24,with_bad=False):
    rows=[]
    for rule in F.RULES:
        for month in pd.period_range("2027-01",periods=n,freq="M"):
            bad=(with_bad and month==pd.Period("2028-04","M"))
            net=.03+.0004*(month.month%4)
            rows.append({
                "cohort_id":f"{rule}-{month}","rule":rule,
                "entry_month":str(month),"signal_session":"2026-12-31",
                "entry_session":"2027-01-04","exit_session":"2027-02-01",
                "n_positions":5,"net_return":net if not bad else np.nan,
                "spy_net_return":.005 if not bad else np.nan,
                "excess_vs_spy":net-.005 if not bad else np.nan,
                "net_return_stress":net-.004 if not bad else np.nan,
                "complete":not bad,"failure":"MISSING" if bad else "",
                "closed_at_utc":"2030-01-01T00:00Z",
            })
    return pd.DataFrame(rows)


def test_gate_inadequate_sample_is_never_approved():
    evidence=F.evidence_gate(_results(23),NOW)
    assert not evidence.validated_for_info_plans.any()
    assert set(evidence.status)=={"COLLECTING_FORWARD"}


def test_gate_consecutive_prospective_months_can_validate():
    # Artificial extreme positive monthly results exercise the dormant
    # certification route, not a claim about actual H083 returns.
    evidence=F.evidence_gate(_results(24),NOW)
    assert evidence.validated_for_info_plans.all()
    assert set(evidence.status)=={"FORWARD_VALIDATED_PAPER"}


def test_gate_invalid_missing_month_blocks_validation():
    e=F.evidence_gate(_results(25,with_bad=True),NOW)
    assert not e.validated_for_info_plans.any()


def test_plan_cannot_be_generated_without_gate():
    cohorts=_cohorts()
    gate=F.evidence_gate(pd.DataFrame(columns=F.RESULT_COLS),NOW)
    plans=F.create_plans(pd.Timestamp("2026-11-30"),NOW,cohorts,
                         _watch(),_bars(),gate,pd.DataFrame(columns=F.PLAN_COLS))
    assert plans.empty


def test_valid_paper_gate_creates_information_plans_not_broker_orders():
    cohorts=_cohorts()
    gate=F.evidence_gate(_results(24),NOW)
    plans=F.create_plans(pd.Timestamp("2026-11-30"),NOW,cohorts,
                         _watch(),_bars(),gate,pd.DataFrame(columns=F.PLAN_COLS))
    assert len(plans)==4 # 2 x (buy + predeclared exit)
    assert set(plans.side)=={"BUY_NEXT_OPEN","EXIT_NEXT_MONTH_OPEN"}
    assert plans.expected_order_status.eq("INFORMATION_ONLY_NO_BROKER_EXECUTION").all()


def test_monthly_telegram_does_not_advertise_watches_as_trades():
    text=F.format_monthly_telegram(_cohorts(),F.evidence_gate(
        pd.DataFrame(columns=F.RESULT_COLS),NOW),pd.DataFrame(columns=F.PLAN_COLS))
    assert "AL/SAT SİNYALİ DEĞİL" in text
    assert "34 haber sonrası" in text
    assert "1,50$" in text


def test_two_dashboard_sources_compile():
    import ast
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    for name in ("app/h083_page.py","app/simple.py","app/streamlit_app.py"):
        ast.parse((root/name).read_text(encoding="utf-8"))


def test_wrong_dst_cron_slot_does_not_publish():
    schedule=pd.DataFrame(
        {"market_close":[pd.Timestamp("2026-11-30T21:00:00Z")]},
        index=[pd.Timestamp("2026-11-30")],
    )
    allow,why=F._active_session(
        datetime(2026,11,30,21,20,tzinfo=timezone.utc),
        pd.Timestamp("2026-11-30"),schedule)
    assert not allow and why=="OUTSIDE_17_ET_AFTERCLOSE_SLOT"
    ok,why=F._active_session(
        datetime(2026,11,30,22,20,tzinfo=timezone.utc),
        pd.Timestamp("2026-11-30"),schedule)
    assert ok and why=="AFTER_NYSE_CLOSE"


def test_delayed_correct_cron_is_same_session_not_backfilled(monkeypatch):
    schedule=pd.DataFrame(
        {"market_close":[pd.Timestamp("2026-11-19T21:00:00Z")]},
        index=[pd.Timestamp("2026-11-19")],
    )
    # Observed at 22:19 New York time on Nov 19 (03:19 UTC Nov 20).
    # GitHub scheduled the 17:20 EST cron but dispatched it hours late.
    monkeypatch.setenv("H083_TRIGGER_CRON","20 22 * * 1-5")
    allow,why=F._active_session(
        datetime(2026,11,20,3,19,tzinfo=timezone.utc),
        pd.Timestamp("2026-11-19"),schedule)
    assert allow and why=="AFTER_NYSE_CLOSE"
    # Even a late execution of the *wrong* DST cron must still be ignored.
    monkeypatch.setenv("H083_TRIGGER_CRON","20 21 * * 1-5")
    allow,why=F._active_session(
        datetime(2026,11,20,3,19,tzinfo=timezone.utc),
        pd.Timestamp("2026-11-19"),schedule)
    assert not allow and why=="WRONG_DST_CRON_SLOT"


def test_summer_wrong_utc_cron_never_triggers_at_18_et(monkeypatch):
    schedule=pd.DataFrame(
        {"market_close":[pd.Timestamp("2026-07-01T20:00:00Z")]},
        index=[pd.Timestamp("2026-07-01")],
    )
    monkeypatch.setenv("H083_TRIGGER_CRON","20 22 * * 1-5")
    ok,why=F._active_session(
        datetime(2026,7,1,22,20,tzinfo=timezone.utc),
        pd.Timestamp("2026-07-01"),schedule)
    assert not ok and why=="WRONG_DST_CRON_SLOT"
    monkeypatch.setenv("H083_TRIGGER_CRON","20 21 * * 1-5")
    ok,why=F._active_session(
        datetime(2026,7,1,22,20,tzinfo=timezone.utc),
        pd.Timestamp("2026-07-01"),schedule)
    assert ok and why=="AFTER_NYSE_CLOSE"


def test_exchange_calendar_reads_real_nyse_holidays():
    today,schedule,index=F._calendar(datetime(2026,11,26,23,tzinfo=timezone.utc))
    assert pd.Timestamp("2026-11-26") not in index # Thanksgiving
    assert pd.Timestamp("2026-11-27") in index


def test_report_labels_trade_plan_as_information_not_execution():
    c=_cohorts()
    text=F.format_monthly_telegram(c,F.evidence_gate(_results(24),NOW),
                                   F.create_plans(pd.Timestamp("2026-11-30"),NOW,c,
                                   _watch(),_bars(),F.evidence_gate(_results(24),NOW),
                                   pd.DataFrame(columns=F.PLAN_COLS)))
    assert "Gerçek" not in text or "gerçek" in text.lower()
    assert "broker emri YOK" in text
    assert "EXIT" not in text or "çıkış" in text


def test_full_month_end_runner_is_reproducible_without_network(tmp_path,monkeypatch):
    import radar.h083_forward as module
    feed=pd.DataFrame([{
        "event_id":"capex:1","event_family":"corporate_capex",
        "source":"corp_invest","ticker":"ACME","category":"plant",
        "event_date":"2026-10-01","known_at":"2026-10-01T14:00:00Z",
        "timestamp_quality":"exact_utc","url":"https://example.org/invest",
    }])
    feed.to_csv(tmp_path/"event_trade_feed.csv",index=False)
    sch=pd.DataFrame({"market_close":[pd.Timestamp("2026-11-30T21:00:00Z")]},
                     index=[pd.Timestamp("2026-11-30")])
    saved={}
    monkeypatch.setattr(module,"store_dir",lambda:tmp_path)
    monkeypatch.setattr(module,"_calendar",lambda now:(pd.Timestamp("2026-11-30"),sch,_index()))
    monkeypatch.setattr(module,"_active_session",lambda *args:(True,"MOCKED_AFTERCLOSE"))
    monkeypatch.setattr(module.W,"download_daily_bars",lambda tickers,period,**kwargs:_bars())
    monkeypatch.setattr(module.W,"evaluate_watch",
        lambda *args,**kwargs:(_watch(),pd.DataFrame(columns=["ticker","reason"]),
                              {"ok":True,"feature_asof":"2026-11-30"}))
    monkeypatch.setattr(module.store,"read",lambda key:saved.get(key,pd.DataFrame()))
    monkeypatch.setattr(module.store,"write",lambda key,val:saved.__setitem__(key,val.copy()))
    monkeypatch.setattr(module.store,"save_json",lambda key,val:saved.__setitem__(key,val.copy()))
    messages=[]
    monkeypatch.setattr(module,"_notify",lambda *args:messages.append(1))
    first=module.run(NOW)
    assert first["cohorts_frozen_this_run"]==2
    assert first["information_only"] and not first["broker_ordering"]
    assert len(saved["h083_forward_cohorts"])==2
    assert len(saved["h083_style_catalog"])==44
    assert len(saved["h083_news_catalog"])==3
    assert saved["h083_action_plans"].empty
    second=module.run(NOW)
    assert second["cohorts_frozen_this_run"]==0
    assert len(saved["h083_forward_cohorts"])==2


@pytest.mark.parametrize("day,exit_day", [
    ("2026-12-01",False), ("2027-01-04",True),
])
@pytest.mark.parametrize("blocked_provider", [False, True])
def test_existing_fills_survive_candidate_coverage_failure(tmp_path, monkeypatch, day, exit_day,
                                                           blocked_provider):
    today=pd.Timestamp(day)
    now=datetime.fromisoformat(day+"T23:00:00+00:00")
    c=_cohorts()
    prior=F.capture_fills(pd.Timestamp("2026-12-01"),
                          datetime(2026,12,1,23,tzinfo=timezone.utc),
                          c,_bars(),pd.DataFrame(columns=F.FILL_COLS)) if exit_day else pd.DataFrame(columns=F.FILL_COLS)
    saved={"h083_forward_cohorts":c.copy(),"h083_forward_fills":prior.copy()}
    writes=[]
    pd.DataFrame([{"ticker":"ACME"}]).to_csv(tmp_path/"event_trade_feed.csv",index=False)
    monkeypatch.setattr(F,"store_dir",lambda:tmp_path)
    monkeypatch.setattr(F,"_calendar",lambda now:(today,None,_index()))
    monkeypatch.setattr(F,"_active_session",lambda *args:(True,"MOCKED_AFTERCLOSE"))
    monkeypatch.setattr(F.W,"eligible_events",lambda *args:pd.DataFrame(columns=["ticker"]))
    monkeypatch.setattr(F.W,"download_daily_bars",lambda *args,**kwargs:_bars())
    monkeypatch.setattr(F.W,"LAST_PRICE_REPORT",{"providers":{
        "SPY":"YAHOO_ADJUSTED",
        "ACME":"TWELVE_DATA_INDEPENDENT_ADJUSTMENT_CHECKED" if blocked_provider else "YAHOO_ADJUSTED",
    }})
    monkeypatch.setattr(F.W,"evaluate_watch",lambda *args,**kwargs:(
        pd.DataFrame(columns=F.W.CANDIDATE_COLS),pd.DataFrame(),
        {"ok":False,"feature_asof":day,"data_coverage_ok":False,
         "data_coverage_pct":0.7959,"reason":"INSUFFICIENT_PRICE_COVERAGE"}))
    monkeypatch.setattr(F.store,"read",lambda key:saved.get(key,pd.DataFrame()))
    def write(key,value):
        writes.append(key)
        saved[key]=value.copy()
    monkeypatch.setattr(F.store,"write",write)
    monkeypatch.setattr(F.store,"save_json",lambda key,value:saved.update({key:value}))
    def forbidden(*args,**kwargs):
        pytest.fail("candidate outage must not freeze cohorts, evaluate gates, or notify")
    monkeypatch.setattr(F,"freeze_cohorts",forbidden)
    monkeypatch.setattr(F,"evidence_gate",forbidden)
    monkeypatch.setattr(F,"_notify",forbidden)
    if blocked_provider:
        with pytest.raises(RuntimeError,match="UNVERIFIED_SECONDARY_FILL_SOURCE"):
            F.run(now)
        assert writes==[]
        pd.testing.assert_frame_equal(saved["h083_forward_fills"],prior)
    else:
        with pytest.raises(RuntimeError,match="Stale H083 candidate snapshot"):
            F.run(now)
        fills=saved["h083_forward_fills"]
        assert len(fills)==(8 if exit_day else 4)
        assert fills.valid.astype(str).str.lower().eq("true").all()
        assert set(fills.loc[fills.phase.eq("EXIT" if exit_day else "ENTRY"),"observed_at_utc"])=={now.isoformat()}
        if exit_day:
            assert len(saved["h083_forward_results"])==2
            assert saved["h083_forward_results"].complete.astype(str).str.lower().eq("true").all()
        before=list(writes)
        with pytest.raises(RuntimeError,match="Stale H083 candidate snapshot"):
            F.run(now)
        assert [w for w in writes if not w.startswith("event_watch_")]==[w for w in before if not w.startswith("event_watch_")]
    pd.testing.assert_frame_equal(saved["h083_forward_cohorts"],c)
    assert set(writes).issubset({"h083_forward_fills","h083_forward_results","event_watch_candidates","event_watch_exclusions"})


def test_long_telegram_bulletin_is_split_without_broken_html():
    msg="\n".join(["<b>H083</b> aday · haber / kural / işlem"]*280)
    chunks=F._telegram_chunks(msg)
    assert len(chunks)>=2
    assert all(len(x)<=3500 for x in chunks)
    assert "\n".join(chunks)==msg


def test_telegram_multipart_retries_only_unsent_part(monkeypatch):
    import radar.telegram as TG
    old=[]
    calls=[]
    monkeypatch.setattr(TG,"enabled",lambda:True)
    def send(message):
        calls.append(message)
        return len(calls)!=2
    monkeypatch.setattr(TG,"send",send)
    monkeypatch.setattr(F,"format_monthly_telegram",
                        lambda *args:"a"*2600+"\n"+"b"*2600)
    monkeypatch.setattr(F,"_read",lambda name,cols:pd.DataFrame(old,columns=cols))
    def upsert(name,new,key):
        old.extend(new.to_dict("records"))
    monkeypatch.setattr(F.store,"upsert",upsert)
    cohort=_cohorts()
    gate=F.evidence_gate(pd.DataFrame(columns=F.RESULT_COLS),NOW)
    plans=pd.DataFrame(columns=F.PLAN_COLS)
    F._notify(cohort,gate,plans,NOW)
    assert len(old)==1
    assert len(calls)==2
    F._notify(cohort,gate,plans,NOW)
    assert len(old)==2
    assert len(calls)==3


@pytest.mark.parametrize("admitted", [False, True])
def test_failure_attempt_keeps_only_admitted_session(monkeypatch, admitted):
    from radar import decision_audit
    attempted=[]
    saved=[]
    def fail(*args):
        raise RuntimeError("H083_UNVERIFIED_SECONDARY_FILL_SOURCE: SPY")
    monkeypatch.setattr(F, "_calendar", (lambda now: (pd.Timestamp("2026-11-30"), None, None)) if admitted else fail)
    monkeypatch.setattr(F, "_active_session", lambda *args: (True, ""))
    monkeypatch.setattr(F, "store_dir", fail)
    monkeypatch.setattr(decision_audit, "record_forward_attempt",
                        lambda at, state, reason, session="": attempted.append((at,state,reason,session)))
    monkeypatch.setattr(F.store, "save_json", lambda name, data: saved.append((name,data)))
    with pytest.raises(RuntimeError, match="H083_UNVERIFIED_SECONDARY_FILL_SOURCE"):
        F._main()
    at,state,reason,session=attempted[0]
    assert (state,reason,session)==("FAILED","RuntimeError","2026-11-30" if admitted else "")
    name,data=saved[0]
    assert (name,data["failure_reason"],data["last_attempt_utc"])==(
        "h083_forward_status","UNVERIFIED_SECONDARY_FILL_SOURCE",at.isoformat())
    assert data["ok"] is False and data["broker_ordering"] is False
