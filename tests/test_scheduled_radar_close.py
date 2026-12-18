from datetime import date, datetime, timezone
from argparse import Namespace
from pathlib import Path

import pandas as pd
import pytest
import yaml

from radar import run


UTC = timezone.utc


def now(iso):
    return datetime.fromisoformat(iso).replace(tzinfo=UTC)


def test_close_local_time_in_both_dst_regimes_and_existing_runs_stay_bound():
    assert run.scheduled_slot_status("close", {}, {}, now("2026-07-14T20:19")) == "DUE"
    assert run.scheduled_slot_status("close", {}, {}, now("2026-12-03T21:19")) == "DUE"
    assert run.scheduled_slot_status("close", {}, {}, now("2026-12-03T21:02")) == "OUTSIDE_WINDOW"
    # A late midday trigger must not silently run the close instead.
    assert run.scheduled_slot_status("midday", {}, {}, now("2026-12-03T21:19")) == "OUTSIDE_WINDOW"
    assert run.scheduled_slot_status("close", {}, {}, now("2026-12-04T02:00")) == "DUE"
    assert run.scheduled_slot_status("close", {}, {}, now("2026-12-05T03:48")) == "DUE"
    assert run.scheduled_slot_status("close", {}, {}, now("2026-12-04T05:01")) == "OUTSIDE_WINDOW"


def test_holiday_and_current_close_skip_but_legacy_state_does_not_hide_empty_output():
    assert run.scheduled_slot_status("close", {}, {}, now("2026-11-26T21:19")) == "CLOSED"
    t = now("2026-12-03T22:43")
    state = {"slots_done": {"2026-12-03": ["close"]}}
    assert run.scheduled_slot_status("close", state, {}, t) == "DUE"
    old = {"slot_close": {"status": {"prices": {"ok": True, "session": "2026-11-27"}}}}
    assert run.scheduled_slot_status("close", state, old, t) == "DUE"
    fresh = {"slot_close": {"status": {"prices": {"ok": True, "session": "2026-12-03"}}}}
    assert run.scheduled_slot_status("close", state, fresh, t) == "CURRENT"


def test_queued_close_keeps_its_new_york_session():
    queued = now("2026-12-03T22:43")
    assert run.scheduled_slot_status("close", {}, {}, now("2026-12-04T03:48"), queued_at=queued) == "DUE"
    assert run.scheduled_slot_status("close", {}, {}, now("2026-12-04T21:19"), queued_at=queued) == "STALE_TRIGGER"


def test_receipt_requires_a_finite_exact_benchmark():
    session = date(2026, 12, 3)
    stale = pd.DataFrame({"ticker": ["SPY", "XLK", "SPY"], "date": ["2026-12-02", "2026-12-03", "2026-12-03"],
                          "close": [500, 300, float("inf")]})
    assert not run.close_price_receipt(pd.DataFrame(), session)["ok"]
    assert not run.close_price_receipt(stale, session)["ok"]
    stale.loc[2, "close"] = 501
    assert run.close_price_receipt(stale, session) == {"ok": True, "session": "2026-12-03"}


def test_incomplete_close_keeps_events_but_never_writes_ledger_or_consumes_retry(monkeypatch, tmp_path):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return now("2026-12-03T21:19").astimezone(tz)

    def fake_ingest(slot, state, status, *, close_session):
        assert slot == "close"
        status["prices"] = run.close_price_receipt(pd.DataFrame(), close_session)
        return pd.DataFrame()

    observed = {}
    monkeypatch.setattr(run, "datetime", FixedClock)
    monkeypatch.setattr(run, "ingest", fake_ingest)
    monkeypatch.setattr(run, "process", lambda *a, **k: observed.update(k))
    monkeypatch.setattr(run.investments, "collect", lambda *a: None)
    monkeypatch.setattr(run, "_since", lambda *a: date(2026, 12, 3))
    monkeypatch.setattr(run.store, "load_json", lambda *a: {})
    monkeypatch.setattr(run.store, "read", lambda *a: pd.DataFrame())
    monkeypatch.setattr(run.store, "save_json", lambda key, state: observed.update(state=state))
    monkeypatch.setattr(run.store, "append", lambda *a: None)
    monkeypatch.setattr(run.autolabel, "data_checks", lambda *a: {})
    monkeypatch.setattr(run.diagnostics, "write", lambda k, status: observed.update(status=status))
    monkeypatch.setattr(run.telegram, "health", lambda *a: None)
    monkeypatch.setattr(run.learn, "resolve_ledger", lambda *a: pytest.fail("stale prices fed to learner"))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    with pytest.raises(SystemExit) as exc:
        run.cmd_slot(Namespace(slot="close", force=False, scheduled=True))
    assert exc.value.code == 1
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values == {"slot": "close", "schedule_status": "DUE", "session": "2026-12-03",
                      "started_at": "2026-12-03T16:19:00-05:00", "attempted": "true",
                      "slot_result": "CLOSE_PRICE_UNVERIFIED"}
    assert observed["write_ledger"] is False
    assert "slots_done" not in observed["state"]
    assert observed["status"]["prices"]["ok"] is False


def test_workflow_native_timezone_and_bounded_receipt_retries():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/radar.yml"
    doc = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert [(s["cron"], s["timezone"]) for s in doc["on"]["schedule"]] == [
        ("47 9 * * 1-5", "America/New_York"), ("33 12 * * 1-5", "America/New_York"),
        ("19 16 * * 1-5", "America/New_York"), ("43 17 * * 1-5", "America/New_York"),
        ("37 21 * * 1-5", "America/New_York"),
    ]
    assert doc["jobs"]["run"]["if"] == "github.ref_name == github.event.repository.default_branch"
    assert "close-recovery" in doc["on"]["workflow_dispatch"]["inputs"]["mode"]["options"]
    publication = next(s for s in doc["jobs"]["run"]["steps"] if s.get("id") == "publication")
    assert "steps.radar_slot.outputs.attempted == 'true'" in publication["if"]
    assert "inputs.mode != 'close-recovery'" in publication["if"]


def _close_rows(*rows):
    return pd.DataFrame(rows, columns=["ticker", "date", "close"])


def test_close_reuses_exact_recovered_benchmark_without_overwriting_it(monkeypatch, tmp_path):
    from radar.sources import prices

    day = date(2026, 12, 10)
    monkeypatch.setenv("RADAR_STORE", str(tmp_path))
    monkeypatch.setattr(run, "price_tickers", lambda: ["AAA", "SPY"])
    run.store.write("prices", _close_rows(("SPY", str(day), 703.5)))
    run.store.save_json("price_recovery", {
        "scope": "PRICE_DATA_ONLY_NOT_CLOSE_SLOT_OR_RESEARCH_DECISION",
        "session": str(day), "benchmark_verified": True,
    })

    def fetch(tickers, period, *, required_close):
        assert tickers == ["SPY", "AAA"]
        assert period == "10d"
        assert required_close == ("SPY", str(day))
        return _close_rows(("SPY", "2026-12-09", 701), ("SPY", str(day), float("inf")),
                           ("AAA", str(day), 45))

    monkeypatch.setattr(prices, "fetch", fetch)
    status = {}
    monkeypatch.setattr(run, "INTRADAY_SOURCES", [])
    run.ingest("close", {}, status, close_session=day)
    assert status["prices"] == {"ok": True, "session": str(day), "via": "verified_price_recovery"}
    rows = run.store.read("prices")
    assert rows.loc[(rows.ticker == "SPY") & (rows.date == str(day)), "close"].tolist() == [703.5]
    assert set(rows.ticker) == {"SPY", "AAA"}
    assert not run.store.load_json("last_run")  # Price validation is not publication.


@pytest.mark.parametrize("receipt_session,verified,rows", [
    ("2026-12-09", True, [("SPY", "2026-12-10", 703.5)]),
    ("2026-12-10", False, [("SPY", "2026-12-10", 703.5)]),
    ("2026-12-10", True, [("SPY", "2026-12-09", 701), ("XLK", "2026-12-10", 200)]),
    ("2026-12-10", True, [("SPY", "2026-12-10", 703.5), ("SPY", "2026-12-10", 702)]),
])
def test_close_recovery_fails_closed_for_stale_unverified_or_ambiguous_evidence(
        monkeypatch, caplog, receipt_session, verified, rows):
    from radar.sources import prices

    monkeypatch.setattr(run, "update_prices", lambda *a, **k: _close_rows())
    monkeypatch.setattr(run.store, "load_json", lambda *a: {
        "scope": "PRICE_DATA_ONLY_NOT_CLOSE_SLOT_OR_RESEARCH_DECISION",
        "session": receipt_session, "benchmark_verified": verified,
    })
    monkeypatch.setattr(run.store, "read", lambda *a: _close_rows(*rows))
    assert run.scheduled_close_prices(prices, date(2026, 12, 10))["ok"] is False
    assert "Kapanış referans fiyatı doğrulanamadı" in caplog.text


def test_benchmark_with_only_old_yahoo_data_gets_exact_session_fallback(monkeypatch):
    from radar.sources import fallbacks, prices

    session = "2026-12-10"
    stale = _close_rows(("SPY", "2026-12-09", 701))
    calls = []
    monkeypatch.setattr(prices, "_MAX_FALLBACK_SYMBOLS", 1)
    monkeypatch.setattr(prices, "_yfinance", lambda *a: stale.copy())
    monkeypatch.setattr(fallbacks, "yahoo_chart", lambda t, *a: calls.append(("chart", t)) or stale)
    monkeypatch.setattr(prices, "_dated_required_close", lambda t, _: calls.append(("dated", t)) or _close_rows())
    monkeypatch.setattr(prices, "_stooq",
                        lambda t: calls.append(("stooq", t)) or _close_rows((t, session, 703.5)))
    fetched = prices.fetch(["SPY", "AAA"], period="10d", required_close=("SPY", session))
    assert calls == [("chart", "SPY"), ("dated", "SPY"), ("stooq", "SPY")]
    assert run.close_price_receipt(fetched, date.fromisoformat(session))["ok"]
    assert fetched.loc[fetched.date == session, "close"].tolist() == [703.5]


def test_exact_benchmark_conflict_is_not_hidden_by_primary_dedup(monkeypatch):
    from radar.sources import fallbacks, prices

    day = "2026-12-10"
    monkeypatch.setattr(prices, "_download_batch", lambda *a: _close_rows(
        ("SPY", "2026-12-09", 701), ("SPY", day, 702),
        ("SPY", day, 703), ("AAA", day, 301)))
    monkeypatch.setattr(fallbacks, "yahoo_chart", lambda *a: _close_rows(("SPY", day, 703)))
    fetched = prices.fetch(["SPY", "AAA"], period="5d", required_close=("SPY", day))
    assert not run.close_price_receipt(fetched, date.fromisoformat(day))["ok"]
    assert fetched.loc[fetched.date == day, "ticker"].tolist() == ["AAA"]


def test_stale_benchmark_429_does_not_expand_fallback_traffic(monkeypatch):
    from radar.sources import fallbacks, prices

    day = "2026-12-10"
    monkeypatch.setattr(prices, "_download_batch", lambda *a: _close_rows(("SPY", "2026-12-09", 701)))
    calls = []
    def limit(ticker, period):
        calls.append(("chart", ticker))
        raise RuntimeError("HTTP 429")
    monkeypatch.setattr(fallbacks, "yahoo_chart", limit)
    monkeypatch.setattr(prices, "_stooq", lambda ticker: calls.append(("stooq", ticker)))
    fetched = prices.fetch(["SPY", "AAA"], period="5d", required_close=("SPY", day))
    assert calls == [("chart", "SPY")]
    assert not run.close_price_receipt(fetched, date.fromisoformat(day))["ok"]


def test_main_radar_uses_dated_benchmark_after_rolling_chart_misses(monkeypatch):
    from radar import yahoo_dated
    from radar.sources import fallbacks, prices
    day = "2026-12-17"
    older = pd.DataFrame({"date":["2026-12-16"], "ticker":["SPY"], "close":[674.]})
    monkeypatch.setattr(prices, "_yfinance", lambda *_: older.copy())
    monkeypatch.setattr(fallbacks, "yahoo_chart", lambda *_: older.copy())
    calls = []
    def dated(t, d):
        calls.append((t, d))
        return pd.DataFrame({"Close":[674., 676.]}, index=pd.to_datetime(["2026-12-16", day]))
    monkeypatch.setattr(yahoo_dated, "fetch", dated)
    monkeypatch.setattr(prices, "_stooq", lambda *_: (_ for _ in ()).throw(AssertionError("not needed")))
    frame = prices.fetch(["SPY"], "5d", required_close=("SPY", day))
    assert calls == [("SPY", pd.Timestamp(day))]
    assert frame["date"].tolist() == ["2026-12-16", day]
    assert frame["close"].tolist() == [674., 676.]


def test_main_radar_dated_benchmark_respects_rate_limit_and_ambiguity(monkeypatch):
    from radar import yahoo_dated
    from radar.sources import fallbacks, prices
    day = "2026-12-17"
    empty = pd.DataFrame(columns=["date","ticker","close"])
    monkeypatch.setattr(prices, "_yfinance", lambda *_: empty.copy())
    monkeypatch.setattr(fallbacks, "yahoo_chart", lambda *_: empty.copy())
    monkeypatch.setattr(prices, "_stooq", lambda *_: empty.copy())
    duplicate = pd.DataFrame({"Close":[674., 676.]}, index=pd.to_datetime([day, day]))
    monkeypatch.setattr(yahoo_dated, "fetch", lambda *_: duplicate.copy())
    assert prices.fetch(["SPY"], "5d", required_close=("SPY", day)).empty
    def rate_limited(*_):
        raise RuntimeError("HTTP 429")
    monkeypatch.setattr(yahoo_dated, "fetch", rate_limited)
    fallback_calls = []
    monkeypatch.setattr(prices, "_stooq", lambda t: fallback_calls.append(t))
    assert prices.fetch(["SPY","ABC"], "5d", required_close=("SPY", day)).empty
    assert not fallback_calls
