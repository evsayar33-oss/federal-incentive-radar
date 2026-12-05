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
