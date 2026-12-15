"""Recover missed completed-session prices without backdating a Radar signal.

This is a data-only lane. It never marks an open/midday/close slot done,
creates a ledger decision, or rewrites an already observed price.
"""
from datetime import datetime, timedelta, timezone
import json

import pandas as pd
import pandas_market_calendars as mcal

from . import store
from .run import _has_close_receipt, close_price_receipt, price_tickers, slot_outputs
from .sources import prices


def due_session(now: datetime, calendar=None):
    if now.tzinfo is None:
        raise ValueError("Recovery clock must be timezone aware")
    calendar = calendar if calendar is not None else mcal.get_calendar("NYSE")
    schedule = calendar.schedule(start_date=now.date() - timedelta(days=14), end_date=now.date())
    completed = schedule[schedule["market_close"] + pd.Timedelta(minutes=15) <= pd.Timestamp(now)]
    if completed.empty:
        raise ValueError("No completed NYSE session in recovery window")
    return completed.index[-1].date()


def valid_session_rows(frame, day):
    if frame.empty or not {"date", "ticker", "close"}.issubset(frame.columns):
        return pd.DataFrame(columns=["date", "ticker", "close"])
    data = frame.copy()
    data["date"] = pd.to_datetime(data["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    data["close"] = pd.to_numeric(data["close"], errors="coerce")
    data = data.loc[(data["date"] == day.isoformat()) & data["ticker"].notna()
                    & (data["close"] > 0) & (data["close"] < float("inf"))]
    data = data.drop_duplicates(["date", "ticker", "close"])
    return data.loc[~data.duplicated(["date", "ticker"], keep=False)]


def recover(now: datetime):
    day = due_session(now)
    date = day.isoformat()
    old = store.read("prices")
    before = valid_session_rows(old, day)
    report = store.load_json("last_run")
    prior = store.load_json("price_recovery")
    benchmark_present = close_price_receipt(before, day)["ok"]
    if benchmark_present and (_has_close_receipt(report, date) or
            (prior.get("ok") is True and prior.get("session") == date)):
        return {"status": "CURRENT", "session": date, "attempted": False}
    # Avoid hammering a provider on repeated workflow-triggered failures.
    if prior.get("session") == date and prior.get("ok") is False:
        try:
            elapsed = now - datetime.fromisoformat(prior["observed_at"])
            if timedelta(0) <= elapsed < timedelta(hours=2):
                return {"status": "RETRY_DEFERRED", "ok": False, "session": date, "attempted": False}
        except (KeyError, TypeError, ValueError):
            pass
    wanted = set(price_tickers())
    # Keep the benchmark even when price_tickers changes its universe.
    from .settings import sources
    benchmark = sources()["benchmark"]
    wanted.add(benchmark)
    missing = wanted - set(before["ticker"])
    min_coverage = 1 - float(sources()["prices"]["warn_missing_share"])
    ordered = sorted(missing)
    if benchmark in missing:
        # The shared fallback budget must favor the required benchmark, not
        # alphabetically earlier delisted symbols. When existing coverage
        # already meets the floor, request only the missing benchmark.
        ordered.remove(benchmark)
        ordered.insert(0, benchmark)
        if len(wanted & set(before["ticker"])) / len(wanted) >= min_coverage:
            ordered = [benchmark]
    # A symbol with only older prices still needs the exact-session fallback.
    options = {"required_close": (benchmark, date)} if benchmark in missing else {}
    fetched = valid_session_rows(prices.fetch(ordered, period="5d", **options), day) if ordered else before.iloc[:0]
    fetched = fetched[fetched["ticker"].isin(missing)]
    # No stale dates and no overwriting already recorded observations.
    if not fetched.empty:
        store.upsert("prices", fetched, ["date", "ticker"], keep="first")
    persisted = valid_session_rows(store.read("prices"), day)
    receipt = close_price_receipt(persisted, day)
    covered = len(wanted & set(persisted["ticker"]))
    coverage = covered / len(wanted)
    # Reuse the existing missing-share budget; a lone SPY quote cannot
    # make a mostly missing recovery appear healthy.
    ok = receipt["ok"] and coverage >= min_coverage
    result = {"status": "PRICE_DATA_RECOVERED" if ok else "PRICE_DATA_UNVERIFIED",
              "ok": ok, "benchmark_verified": receipt["ok"], "session": date, "observed_at": now.isoformat(),
              "attempted": True, "requested": len(wanted), "priced": covered,
              "coverage": coverage, "new_rows": len(fetched),
              "scope": "PRICE_DATA_ONLY_NOT_CLOSE_SLOT_OR_RESEARCH_DECISION"}
    store.save_json("price_recovery", result)
    return result


def main():
    result = recover(datetime.now(timezone.utc))
    slot_outputs(attempted=str(result["attempted"]).lower(), session=result["session"],
                 recovery_status=result["status"])
    print("RADAR_PRICE_RECOVERY " + json.dumps(result), flush=True)
    if result.get("ok") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
