from datetime import timezone
import pandas as pd
import pandas_market_calendars as mcal

from radar import native_grid_forward as f


def _evidence():
    return {"rule": ["federal_award", 5, "event_only", 5, 1],
            "development": 40, "holdout": 40, "months": 12,
            "net_1x": .001, "excess_1x": .0004, "bootstrap_lower_1x": .0002,
            "net_2x": -.0015, "excess_2x": -.0021, "fdr_q": .01}


def _event(identifier, stamp):
    t = pd.Timestamp(stamp).tz_convert(timezone.utc)
    return {"event_id": identifier, "ticker": "AAA", "source": "grants",
            "family": "federal_award", "known": t,
            "day": t.tz_convert("America/New_York").tz_localize(None).normalize()}


def test_standard_net_profit_and_normal_evidence_gate_is_not_blocked_by_2x():
    e = _evidence()
    assert f.admit(e, .01) == []
    assert "INSUFFICIENT_HOLDOUT" in f.admit({**e, "holdout": 39}, .01)
    assert "NONPOSITIVE_OR_UNVERIFIED_NET_1X" in f.admit({**e, "net_1x": 0.}, .01)
    assert "FDR_NOT_VERIFIED" in f.admit(e, .051)


def test_frozen_prospective_dates_no_pre_registration_and_no_mark_rewrites():
    cal = mcal.get_calendar("NYSE")
    ix = cal.schedule(start_date="2026-10-01", end_date="2027-01-15").index
    prices = {"SPY": pd.Series(100., index=ix), "AAA": pd.Series(100., index=ix)}
    sha = "a" * 40
    evidence = {**_evidence(), "blocked_by": []}
    old = _event("old", "2026-12-01T22:00:00Z")
    first = f.advance({}, [evidence], [old], prices, observed_utc="2026-12-02T22:00:00Z", source_commit=sha)
    assert len(first["candidates"]) == 1 and not first["observations"]
    assert not first["paper_approved"] and not first["orders_allowed"]
    new = _event("new", "2026-12-03T22:00:00Z")
    f.advance(first, [], [old, new], prices, observed_utc="2026-12-04T22:00:00Z", source_commit=sha)
    item = next(iter(first["observations"].values()))
    assert item["entry_session"] == "2026-12-07" and item["exit_session"] == "2026-12-14"
    assert "entry" not in item and "settlement" not in item
    missing = {**prices, "AAA": prices["AAA"].drop("2026-12-07")}
    f.advance(first, [], [old, new], missing, observed_utc="2026-12-14T22:00:00Z", source_commit=sha)
    assert "entry" not in item and "settlement" not in item
    prices["AAA"].loc["2026-12-14"] = 100.4
    f.advance(first, [], [old, new], prices, observed_utc="2026-12-15T22:00:00Z", source_commit=sha)
    net = item["settlement"]["net_after_cost"]
    assert net[0] > 0 and net[1] < 0
    prices["AAA"].loc["2026-12-14"] = 101.
    f.advance(first, [], [old, new], prices, observed_utc="2026-12-15T22:00:00Z", source_commit=sha)
    assert len(first["observations"]) == 1 and item["settlement"]["net_after_cost"] == net


def _early_entry(**updates):
    return {**_evidence(), "development": 0, "holdout": 9, "months": 3,
            "exact_entry_sessions": 6, "distinct_tickers_not_independent_issuers": 5,
            "blocked_by": ["INSUFFICIENT_DEVELOPMENT", "INSUFFICIENT_MONTHS"],
            **updates}


def test_early_positive_at_1x_can_observe_without_weakening_strict_gate():
    rule = _early_entry()
    weak = _early_entry(rule=["federal_award", 7, "event_only", 5, 1],
                        exact_entry_sessions=3, net_1x=.03)
    unknown = _early_entry(rule=["sibling", 5, "event_only", 5, 1], excess_1x=None)
    kwargs = dict(observed_utc="2026-12-02T22:00:00Z", source_commit="a"*40)
    ix = mcal.get_calendar("NYSE").schedule(start_date="2026-10-01", end_date="2027-01-15").index
    prices = {"SPY": pd.Series(100., index=ix), "AAA": pd.Series(100., index=ix)}
    earlier = _event("old", "2026-12-01T22:00:00Z")
    strict = f.advance({}, [weak, rule, unknown], [earlier], prices, **kwargs)
    early = f.advance({}, [weak, rule, unknown], [earlier], prices, early=True, **kwargs)
    candidate = next(iter(early["candidates"].values()))
    assert not strict["candidates"] and len(early["candidates"]) == 1
    assert candidate["admission"]["rule"] == rule["rule"]
    assert candidate["admission"]["net_2x"] < 0 and not early["observations"]
    assert not any(early[k] for k in ("paper_approved", "orders_allowed", "live_allowed"))
    new = _event("new", "2026-12-03T22:00:00Z")
    f.advance(early, [], [earlier, new], prices, early=True,
              observed_utc="2026-12-04T22:00:00Z", source_commit="b"*40)
    item, = early["observations"].values()
    assert item["event_id"] == "new" and item["entry_session"] == "2026-12-07"
    assert "entry" not in item and "settlement" not in item
    # A subsequent strict enrollment prevents additional duplicate early events
    # while the original observation may settle at exact closes.
    prices["AAA"].loc["2026-12-14"] = 100.4
    f.advance(early, [], [_event("later", "2026-12-14T22:00:00Z")], prices, early=True,
              strict_rules={tuple(rule["rule"])}, observed_utc="2026-12-15T22:00:00Z",
              source_commit="c"*40)
    assert len(early["observations"]) == 1 and item["settlement"]["net_after_cost"][0] > 0
    assert item["settlement"]["net_after_cost"][1] < 0


def test_early_selection_needs_diversity_and_does_not_duplicate_strict():
    rule = _early_entry()
    lacking = _early_entry(distinct_tickers_not_independent_issuers=1)
    assert f._early_selection([lacking], {}, set()) == []
    assert f._early_selection([rule], {}, {tuple(rule["rule"])}) == []


def test_early_new_event_window_expires_without_extending_or_rewriting_admission():
    rule = _early_entry()
    ix = mcal.get_calendar("NYSE").schedule(start_date="2026-10-01", end_date="2027-05-01").index
    prices = {"SPY": pd.Series(100., index=ix), "AAA": pd.Series(100., index=ix)}
    early = f.advance({}, [rule], [], prices, observed_utc="2026-12-02T22:00:00Z",
                      source_commit="a"*40, early=True)
    f.advance(early, [rule], [_event("late", "2027-03-15T22:00:00Z")], prices,
              observed_utc="2027-03-16T22:00:00Z", source_commit="b"*40, early=True)
    assert not early["observations"]
    assert next(iter(early["candidates"].values()))["source_commit"] == "a"*40


def test_event_horizon_efficiency_not_annualized_or_admission():
    assert abs(f.horizon_efficiency([.02,.04],5)-.006)<1e-12
    assert f.horizon_efficiency([],5) is None
    assert f.horizon_efficiency([.01],0) is None
    assert f.admit({**_evidence(),"net_1x_per_planned_session":-1},.01)==[]
