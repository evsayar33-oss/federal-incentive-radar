from datetime import datetime, timezone
from radar.h083_recovery import recovery_status


def test_receipt_not_just_successful_action(monkeypatch):
    monkeypatch.delenv("H083_TRIGGER_CRON", raising=False)
    now = datetime(2026, 12, 1, 23, 35, tzinfo=timezone.utc)
    assert recovery_status(now, {"ok": True,"last_complete_nyse_session":"2026-11-30"}, False) == ("RECOVERY_DUE","2026-12-01")
    assert recovery_status(now, {"ok": True,"last_complete_nyse_session":"2026-12-01"}, False)[0] == "CURRENT"
    assert recovery_status(now, {}, True)[0] == "PRODUCER_ACTIVE"
    assert recovery_status(now, {"ok": False,"last_complete_nyse_session":"2026-12-01"}, False)[0] == "RECOVERY_DUE"


def test_recovery_only_same_real_session(monkeypatch):
    monkeypatch.delenv("H083_TRIGGER_CRON", raising=False)
    late = datetime(2026, 12, 2, 2, 11, tzinfo=timezone.utc)
    assert recovery_status(late, {}, False) == ("RECOVERY_DUE","2026-12-01")
    after_midnight = datetime(2026, 12, 2, 5, 11, tzinfo=timezone.utc)
    assert recovery_status(after_midnight, {}, False)[0] == "OUTSIDE_17_ET_AFTERCLOSE_SLOT"
    holiday = datetime(2026, 11, 26, 23, 35, tzinfo=timezone.utc)
    assert recovery_status(holiday, {}, False)[0] == "NYSE_CLOSED"


def test_external_heartbeat_uses_trusted_main_and_same_receipt_gate():
    from pathlib import Path
    workflow = (Path(__file__).resolve().parents[1]/".github/workflows/h083_recovery.yml").read_text()
    assert "branches: [main, ops-recovery]" in workflow
    assert "ops/recovery-heartbeats/**" in workflow
    assert "ref: main" in workflow
    assert "- run: python -m radar.h083_recovery" in workflow
    assert "actions: write" in workflow
