"""Receipt-driven, same-session recovery. Never backdate a decision."""
from datetime import datetime, time, timezone
from base64 import b64decode
import json
import os
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from urllib.error import HTTPError

from .h083_forward import _calendar, _active_session
from .run import _has_close_receipt

ACTIVE = ("queued", "in_progress", "requested", "pending", "waiting")
NY = ZoneInfo("America/New_York")
H083_WORKFLOW = "/actions/workflows/h083_forward.yml"
RADAR_WORKFLOW = "/actions/workflows/radar.yml"
SHARED_WRITERS = (H083_WORKFLOW, RADAR_WORKFLOW, "/actions/workflows/price_recovery.yml",
                  "/actions/workflows/weekly.yml", "/actions/workflows/history.yml")
H083_START = time(17)
RADAR_START = time(17, 45)
RADAR_RECOVERY_TITLE = "Radar: close-recovery"
MAX_RECOVERY_DISPATCHES = 2
RETRY_DELAY_SECONDS = 15 * 60



def recovery_status(now, receipt, active, calendar=_calendar):
    today, schedule, _ = calendar(now)
    allowed, reason = _active_session(now, today, schedule)
    day = str(today.date())
    if not allowed:
        return reason, day
    if receipt.get("ok") is True and receipt.get("last_complete_nyse_session") == day:
        return "CURRENT", day
    if active:
        return "PRODUCER_ACTIVE", day
    return "RECOVERY_DUE", day


def api(path, body=None):
    base = "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"]
    req = Request(base + path, data=None if body is None else json.dumps(body).encode(),
                  headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                           "Accept": "application/vnd.github+json",
                           "Content-Type": "application/json"})
    with urlopen(req, timeout=20) as response:
        raw = response.read()
        return json.loads(raw) if raw else response.status


def radar_recovery_status(now, receipt, calendar=_calendar):
    today, schedule, _ = calendar(now)
    day = str(today.date())
    if today not in schedule.index:
        return "NYSE_CLOSED", day
    if (now.astimezone(NY).time() < RADAR_START
            or now <= schedule.loc[today, "market_close"]):
        return "OUTSIDE_RADAR_RECOVERY_SLOT", day
    return ("CURRENT" if _has_close_receipt(receipt, day) else "RECOVERY_DUE"), day


def read_receipt(name):
    try:
        raw = api(f"/contents/{name}?ref=data")
        receipt = json.loads(b64decode(raw["content"], validate=False))
        if not isinstance(receipt, dict):
            raise ValueError(f"{name} receipt is not an object")
        return receipt
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return {}


def recovery_already_dispatched(workflow, day, start, title=None, *, now=None):
    start_et = datetime.combine(datetime.fromisoformat(day).date(), start, tzinfo=NY)
    query = urlencode({"branch": "main", "event": "workflow_dispatch", "created": ">=" + start_et.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "per_page": 100})
    result = api(workflow + "/runs?" + query)
    runs = result["workflow_runs"]
    if result["total_count"] > len(runs):
        raise ValueError("Too many workflow runs to prove a unique recovery dispatch")
    matching = [run for run in runs if title is None or run.get("display_title") == title]
    if not matching:
        return False
    if len(matching) >= MAX_RECOVERY_DISPATCHES:
        return True
    # A missing receipt alone is not permission to duplicate a successful
    # or active run. Retry only an explicit failed terminal attempt, after
    # a cooldown. Unknown run metadata is fail-closed.
    run = matching[0]
    if run.get("status") != "completed" or run.get("conclusion") not in ("failure", "timed_out", "cancelled"):
        return True
    try:
        ended = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
        current = now or datetime.now(timezone.utc)
        return (current - ended).total_seconds() < RETRY_DELAY_SECONDS
    except (KeyError, TypeError, ValueError, AttributeError):
        return True


def shared_writer_active():
    return any(api(workflow + f"/runs?branch=main&status={status}&per_page=1")["total_count"]
               for workflow in SHARED_WRITERS for status in ACTIVE)


def check(now, clock=lambda: datetime.now(timezone.utc), calendar=_calendar):
    """Dispatch at most one producer per check, with bounded failed-attempt retry."""
    h_status, h_day = recovery_status(now, {}, False, calendar)
    r_status, r_day = radar_recovery_status(now, {}, calendar)
    if h_status != "RECOVERY_DUE":
        print(f"H083_RECOVERY {h_status} session={h_day}")
    if r_status != "RECOVERY_DUE":
        print(f"RADAR_CLOSE_RECOVERY {r_status} session={r_day}")
    if h_status != "RECOVERY_DUE" and r_status != "RECOVERY_DUE":
        if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and h_status in (
            "OUTSIDE_17_ET_AFTERCLOSE_SLOT", "WAIT_FOR_FINAL_OHLCV",
        ):
            raise SystemExit(75)
        return
    errors = []
    paths = (
        (h_status, h_day, "H083_RECOVERY", H083_WORKFLOW, H083_START,
         "h083_forward_status.json", None, {"ref": "main"},
         lambda t, proof: recovery_status(t, proof, False, calendar)),
        (r_status, r_day, "RADAR_CLOSE_RECOVERY", RADAR_WORKFLOW, RADAR_START,
         "last_run.json", RADAR_RECOVERY_TITLE, {"ref": "main", "inputs": {"mode": "close-recovery"}},
         lambda t, proof: radar_recovery_status(t, proof, calendar)),
    )
    for status, day, label, workflow, start, file, title, payload, check_receipt in paths:
        if status != "RECOVERY_DUE":
            continue
        try:
            proof = read_receipt(file)
            actual, _ = check_receipt(now, proof)
            if actual != "RECOVERY_DUE":
                print(f"{label} {actual} session={day}")
                continue
            if recovery_already_dispatched(workflow, day, start, title, now=now):
                print(f"{label} ALREADY_DISPATCHED session={day}")
                continue
        except (HTTPError, KeyError, TypeError, ValueError, OSError) as exc:
            print(f"{label} CHECK_FAILED session={day} {type(exc).__name__}")
            errors.append(exc)
            continue
        if shared_writer_active():
            print(f"{label} SHARED_WRITER_ACTIVE session={day}")
            break
        if check_receipt(clock(), proof) != ("RECOVERY_DUE", day):
            raise ValueError("NYSE recovery window changed; no dispatch")
        response = api(workflow + "/dispatches", payload)
        if response != 204:
            raise ValueError(f"Unexpected dispatch status: {response}")
        print(f"{label}_PENDING dispatch accepted; completion receipt not yet verified session={day}")
        break
    if errors:
        raise errors[0]


def main():
    check(datetime.now(timezone.utc))


if __name__ == "__main__":
    main()
