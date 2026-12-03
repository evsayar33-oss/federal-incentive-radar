"""Receipt-driven, same-session recovery. Never backdate a decision."""
from datetime import datetime, timezone
from base64 import b64decode
import json
import os
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from .h083_forward import _calendar, _active_session

ACTIVE = ("queued", "in_progress", "requested", "pending", "waiting")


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


def main():
    now = datetime.now(timezone.utc)
    # Early/holiday triggers do not consume API quota or write a data snapshot.
    status, day = recovery_status(now, {}, False)
    if status != "RECOVERY_DUE":
        print(f"H083_RECOVERY {status} session={day}")
        if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and status in (
            "OUTSIDE_17_ET_AFTERCLOSE_SLOT", "WAIT_FOR_FINAL_OHLCV",
        ):
            raise SystemExit(75)
        return
    try:
        raw = api("/contents/h083_forward_status.json?ref=data")
        receipt = json.loads(b64decode(raw["content"], validate=False))
    except HTTPError as exc:
        if exc.code != 404:
            raise
        receipt = {}
    workflow = "/actions/workflows/h083_forward.yml"
    active = any(api(workflow + f"/runs?branch=main&status={state}&per_page=1")["total_count"]
                 for state in ACTIVE)
    status, day = recovery_status(now, receipt, active)
    print(f"H083_RECOVERY {status} session={day}")
    if status == "RECOVERY_DUE":
        # Re-evaluate the *actual* clock immediately before dispatch.
        if recovery_status(datetime.now(timezone.utc), receipt, False) != (status, day):
            raise ValueError("NYSE recovery window changed; no dispatch")
        response = api(workflow + "/dispatches", {"ref": "main"})
        if response != 204:
            raise ValueError(f"Unexpected dispatch status: {response}")
        print("H083_RECOVERY_PENDING dispatch accepted; completion receipt not yet verified")


if __name__ == "__main__":
    main()
