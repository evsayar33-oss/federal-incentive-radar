from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

from radar import h083_recovery as r

AFTER_CLOSE = datetime(2026, 12, 10, 23, 20, tzinfo=timezone.utc)
DAY = "2026-12-10"


def close_receipt(session=None):
    prices = {"ok": True}
    if session:
        prices["session"] = session
    return {"slot_close": {"status": {"prices": prices}}}


@pytest.fixture
def watchdog(monkeypatch):
    monkeypatch.delenv("H083_TRIGGER_CRON", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    receipts = {"last_run.json": close_receipt(), "h083_forward_status.json": {}}
    monkeypatch.setattr(r, "read_receipt", receipts.__getitem__)
    monkeypatch.setattr(r, "shared_writer_active", lambda: False)
    monkeypatch.setattr(r, "recovery_already_dispatched", lambda *a, **kw: False)
    calls = Mock(return_value=204)
    monkeypatch.setattr(r, "api", calls)
    return receipts, calls


def test_only_first_due_producer_dispatches(watchdog):
    receipts, calls = watchdog
    r.check(AFTER_CLOSE, clock=lambda: AFTER_CLOSE)
    calls.assert_called_once_with(r.H083_WORKFLOW + "/dispatches", {"ref": "main"})


def test_h083_completion_kicks_separate_main_close_even_with_legacy_ok(watchdog):
    receipts, calls = watchdog
    receipts["h083_forward_status.json"] = {"ok": True, "last_complete_nyse_session": DAY}
    r.check(AFTER_CLOSE, clock=lambda: AFTER_CLOSE)
    calls.assert_called_once_with(r.RADAR_WORKFLOW + "/dispatches",
                                  {"ref": "main", "inputs": {"mode": "close-recovery"}})


def test_no_repeat_when_exact_receipts_present_or_writers_active(watchdog, monkeypatch):
    receipts, calls = watchdog
    receipts["h083_forward_status.json"] = {"ok": True, "last_complete_nyse_session": DAY}
    receipts["last_run.json"] = close_receipt(DAY)
    r.check(AFTER_CLOSE, clock=lambda: AFTER_CLOSE)
    receipts["last_run.json"] = close_receipt("2026-12-09")
    monkeypatch.setattr(r, "shared_writer_active", lambda: True)
    r.check(AFTER_CLOSE, clock=lambda: AFTER_CLOSE)
    calls.assert_not_called()


def test_attempt_guard_does_not_count_other_manual_radar_modes(monkeypatch):
    def api(path):
        url = urlsplit(path)
        assert url.path.endswith("radar.yml/runs")
        assert parse_qs(url.query)["created"] == [">=2026-12-10T22:45:00Z"]
        assert parse_qs(url.query)["event"] == ["workflow_dispatch"]
        return {"total_count": len(runs), "workflow_runs": list(runs)}
    runs = [{"display_title": "Radar — günde 3 kontrol"}]
    monkeypatch.setattr(r, "api", api)
    assert not r.recovery_already_dispatched(r.RADAR_WORKFLOW, DAY, r.RADAR_START, r.RADAR_RECOVERY_TITLE)
    runs.append({"display_title": r.RADAR_RECOVERY_TITLE})
    assert r.recovery_already_dispatched(r.RADAR_WORKFLOW, DAY, r.RADAR_START, r.RADAR_RECOVERY_TITLE)


def test_failed_h083_dispatch_history_does_not_starve_radar(watchdog, monkeypatch):
    receipts, calls = watchdog
    monkeypatch.setattr(r, "recovery_already_dispatched",
                        lambda workflow, *args, **kw: workflow == r.H083_WORKFLOW)
    r.check(AFTER_CLOSE, clock=lambda: AFTER_CLOSE)
    calls.assert_called_once_with(r.RADAR_WORKFLOW + "/dispatches",
                                  {"ref": "main", "inputs": {"mode": "close-recovery"}})


def test_close_window_no_off_session_and_rechecks_clock(watchdog):
    _, calls = watchdog
    early = AFTER_CLOSE.replace(hour=21)
    holiday = AFTER_CLOSE.replace(month=11, day=26)
    r.check(early, clock=lambda: early)
    r.check(holiday, clock=lambda: holiday)
    assert r.radar_recovery_status(AFTER_CLOSE.replace(hour=22, minute=44), {})[0] == "OUTSIDE_RADAR_RECOVERY_SLOT"
    with pytest.raises(ValueError, match="window changed"):
        r.check(AFTER_CLOSE, clock=lambda: datetime(2026, 12, 11, 5, tzinfo=timezone.utc))
    calls.assert_not_called()


def test_all_shared_producers_participate_in_activity_guard(monkeypatch):
    queried = []
    def api(path):
        queried.append(path)
        return {"total_count": int("price_recovery.yml" in path and "status=pending" in path)}
    monkeypatch.setattr(r, "api", api)
    assert r.shared_writer_active()
    assert any("h083_forward.yml" in path for path in queried)
    assert any("radar.yml" in path for path in queried)
    assert "/actions/workflows/weekly.yml" in r.SHARED_WRITERS
    assert "/actions/workflows/history.yml" in r.SHARED_WRITERS


def test_failed_dispatch_gets_one_bounded_same_session_retry(monkeypatch):
    prior = {"status":"completed","conclusion":"failure","updated_at":"2026-12-10T23:00:00Z"}
    runs = [prior]
    monkeypatch.setattr(r,"api",lambda path: {"total_count":len(runs),"workflow_runs":runs})
    args = (r.H083_WORKFLOW,DAY,r.H083_START)
    assert r.recovery_already_dispatched(*args,now=AFTER_CLOSE.replace(minute=10))
    assert not r.recovery_already_dispatched(*args,now=AFTER_CLOSE)
    runs.append({**prior,"updated_at":"2026-12-10T23:15:00Z"})
    assert r.recovery_already_dispatched(*args,now=AFTER_CLOSE.replace(hour=23,minute=50))
    runs[:] = [{**prior,"conclusion":"success"}]
    assert r.recovery_already_dispatched(*args,now=AFTER_CLOSE)
    runs[:] = [{"status":"in_progress"}]
    assert r.recovery_already_dispatched(*args,now=AFTER_CLOSE)
    runs[:] = [{"status":"completed","conclusion":"failure"}]
    assert r.recovery_already_dispatched(*args,now=AFTER_CLOSE)
