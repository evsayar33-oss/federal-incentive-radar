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
