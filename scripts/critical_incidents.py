#!/usr/bin/env python3
"""Fail-closed critical incident reporting, separate from trading/research state.

Only an owner-authorized external repair agent may write the ops-critical inbox.
The GitHub runner executes trusted default-branch code, never inbox code.
Receipts on ops-health deduplicate Telegram messages; no raw logs or secrets.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import repo_guardian as guardian

SCHEMA = "ops-critical.v1"
INBOX = "ops-critical"
PREFIX = "ops/critical-incidents/"
RECEIPTS = "critical-incidents/"
STATE = "critical-guardian-state.json"
ID = re.compile(r"[0-9a-f]{24}")
COMPONENT = re.compile(r"[A-Za-z0-9_.\-/]{1,100}")
REASONS = {
    "SCHEDULE_UNRECOVERED": "Zamanlanmış görev otomatik kurtarılamadı",
    "DATA_CONTINUITY_UNRECOVERED": "Veri veya PAPER sürekliliği kurtarılamadı",
    "CI_REPAIR_BLOCKED": "Kod onarımı CI veya erişim nedeniyle tamamlanamadı",
    "EVIDENCE_INTEGRITY": "Araştırma kanıtı bütünlüğü doğrulanamadı",
    "CAPACITY_BLOCKED": "Kapasite/kanıt koruması otomatik çözülemedi",
    "GUARDIAN_FAILED": "Guardian denetimi ardışık olarak tamamlanamadı",
    "ACCESS_BLOCKED": "Gerekli GitHub veya veri kaynağı erişimi sağlanamadı",
    "WORKFLOW_UNRECOVERED": "Kritik iş akışı otomatik kurtarılamadı",
}
FIELDS = {"schema", "repository", "incident_id", "state", "reason",
          "component", "observed_at_utc", "evidence_url", "repair_attempts"}
TERMINAL_DELIVERY = {"SENT", "REPOSITORY_ONLY", "UNKNOWN", "FAILED", "SENDING"}

def now_utc():
    return datetime.now(timezone.utc)

def validate(value, repo, incident_id, now):
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError("invalid incident schema")
    if value["schema"] != SCHEMA or value["repository"] != repo:
        raise ValueError("incident identity mismatch")
    if not ID.fullmatch(incident_id) or value["incident_id"] != incident_id:
        raise ValueError("invalid incident id")
    if value["state"] not in ("OPEN", "RESOLVED") or value["reason"] not in REASONS:
        raise ValueError("invalid incident classification")
    if not COMPONENT.fullmatch(value["component"]) or ".." in value["component"]:
        raise ValueError("invalid component")
    # Only a same-repo Actions/PR/issue URL, no arbitrary text, tokens or cross-repo links.
    if not re.fullmatch(r"https://github\.com/" + re.escape(repo) +
                        r"/(?:actions/runs|pull|issues)/[1-9][0-9]*(?:/job/[1-9][0-9]*)?",
                        value["evidence_url"]):
        raise ValueError("invalid evidence URL")
    when = datetime.fromisoformat(value["observed_at_utc"].replace("Z", "+00:00"))
    if when.tzinfo is None or when > now + timedelta(minutes=5):
        raise ValueError("invalid incident timestamp")
    if type(value["repair_attempts"]) is not int or not 1 <= value["repair_attempts"] <= 100:
        raise ValueError("repair evidence required")
    return value

def read_json(repo, branch, path):
    try:
        # Content API returns raw bytes; bound before decoding.
        result = guardian.api(f"repos/{repo}/contents/{path}?ref={quote(branch, safe='')}")
    except subprocess.CalledProcessError as exc:
        if "HTTP 404" in (exc.stderr or ""):
            return None
        raise
    if not isinstance(result.get("size"), int) or result["size"] > 16384:
        raise ValueError("oversized incident record")
    return json.loads(base64.b64decode(result["content"]))

def write_json(repo, path, value):
    guardian.put_file(repo, guardian.STATUS_BRANCH, path,
                      json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                      "ops: record critical incident receipt")

def ensure_status_branch(repo):
    try:
        guardian.api(f"repos/{repo}/git/ref/heads/{guardian.STATUS_BRANCH}")
    except subprocess.CalledProcessError as exc:
        if "HTTP 404" not in (exc.stderr or ""):
            raise
        default = guardian.api(f"repos/{repo}")["default_branch"]
        head = guardian.api(f"repos/{repo}/commits/{quote(default, safe='')}")["sha"]
        guardian.api(f"repos/{repo}/git/refs", "POST",
                     {"ref": f"refs/heads/{guardian.STATUS_BRANCH}", "sha": head})

def telegram(incident, token, chat_id):
    # No parse_mode, no untrusted raw diagnostics, no token in output.
    msg = ("🚨 KRİTİK HATA — OTOMATİK ONARIM TAMAMLANAMADI\n"
           f"Repo: {incident['repository']}\n"
           f"Bileşen: {incident['component']}\n"
           f"Neden: {REASONS[incident['reason']]}\n"
           f"Onarım denemesi: {incident['repair_attempts']}\n"
           f"Olay: {incident['incident_id']}\n"
           f"Kanıt: {incident['evidence_url']}")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?[0-9]+|@[A-Za-z0-9_]+", chat_id):
        return "FAILED", None
    request = Request(f"https://api.telegram.org/bot{token}/sendMessage",
                      data=urlencode({"chat_id": chat_id, "text": msg,
                                      "disable_web_page_preview": "true"}).encode(),
                      method="POST")
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read(65536))
        mid = result.get("result", {}).get("message_id")
        if result.get("ok") is True and type(mid) is int:
            return "SENT", mid
        return "FAILED", None
    except HTTPError as exc:
        # Explicit client rejection is known failure. Server errors may have delivered.
        return ("FAILED" if 400 <= exc.code < 500 else "UNKNOWN"), None
    except Exception:
        return "UNKNOWN", None

def record(incident, repo, now, read=read_json, write=write_json, send=telegram,
           token=None, chat_id=None, mode=None):
    """Persist first, then deliver at most once per episode. Ambiguous sends
    are never automatically duplicated: ChatGPT fallback is required."""
    ident = incident["incident_id"]
    validate(incident, repo, ident, now)
    path = RECEIPTS + ident + ".json"
    old = read(repo, guardian.STATUS_BRANCH, path)
    if old:
        prior = old["incident"]
        if any(prior[k] != incident[k] for k in ("repository", "incident_id", "reason", "component")):
            raise ValueError("episode identity changed")
        if prior["state"] == "RESOLVED" and incident["state"] == "OPEN":
            raise ValueError("resolved episode cannot reopen")
        if old.get("delivery") in TERMINAL_DELIVERY and incident["state"] == "OPEN":
            return old
        if prior["state"] == "RESOLVED":
            return old
    if incident["state"] == "RESOLVED":
        receipt = {"incident": incident, "delivery": (old or {}).get("delivery", "NOT_SENT"),
                   "message_id": (old or {}).get("message_id"), "recorded_at_utc": now.isoformat(),
                   "chatgpt_fallback": False}
        write(repo, path, receipt)
        return receipt
    token = os.environ.get("CRITICAL_TELEGRAM_TOKEN", "") if token is None else token
    chat_id = os.environ.get("CRITICAL_TELEGRAM_CHAT_ID", "") if chat_id is None else chat_id
    mode = os.environ.get("CRITICAL_REPORT_MODE", "repository_only") if mode is None else mode
    receipt = {"incident": incident, "delivery": "REPOSITORY_ONLY", "message_id": None,
               "recorded_at_utc": now.isoformat(), "chatgpt_fallback": True}
    if mode != "telegram" or not token or not chat_id:
        write(repo, path, receipt)
        return receipt
    receipt["delivery"] = "SENDING"
    write(repo, path, dict(receipt))  # durable receipt before external side effect
    delivery, mid = send(incident, token, chat_id)
    receipt.update(delivery=delivery, message_id=mid, chatgpt_fallback=delivery != "SENT")
    write(repo, path, receipt)
    return receipt

def inbox_paths(event, repo):
    if event.get("ref") != "refs/heads/" + INBOX:
        raise ValueError("not the isolated inbox")
    paths = set()
    for commit in event.get("commits", []):
        if "added" in commit or "modified" in commit:
            changed = commit.get("added", []) + commit.get("modified", [])
        else:
            # GitHub Actions may omit file lists from push commits.
            sha = commit.get("id", "")
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ValueError("invalid inbox commit")
            files = guardian.paged(f"repos/{repo}/commits/{sha}", "files")
            changed = [item["filename"] for item in files
                       if item["status"] in {"added", "modified", "renamed", "copied", "changed"}]
        for path in changed:
            if re.fullmatch(re.escape(PREFIX) + r"[0-9a-f]{24}\.json", path):
                paths.add(path)
    if not 1 <= len(paths) <= 10:
        raise ValueError("expected one to ten incident files")
    return sorted(paths)

def guardian_transition(previous, repo, run_id, success, now, *, run_number=None):
    """Two distinct failed audits are critical; same run retry isn't another
    failure. A successful current audit closes the episode without Telegram."""
    previous = previous or {}
    last_run_number = previous.get("last_run_number")
    if run_number is not None and last_run_number is not None and run_number < last_run_number:
        # A manual retry of an older run must not change a newer incident.
        return previous, None
    if previous.get("last_run_id") == run_id and not success:
        return previous, previous.get("open_incident")
    state = {"last_run_id": run_id, "failures": 0, "open_incident": None}
    if run_number is not None:
        state["last_run_number"] = run_number
    incident = previous.get("open_incident")
    if success:
        return state, dict(incident, state="RESOLVED", observed_at_utc=now.isoformat()) if incident else None
    state["failures"] = min(100, previous.get("failures", 0) + 1)
    if state["failures"] >= 2:
        incident = incident or {"schema": SCHEMA, "repository": repo,
            "incident_id": hashlib.sha256(f"{repo}:guardian:{run_id}".encode()).hexdigest()[:24],
            "state": "OPEN", "reason": "GUARDIAN_FAILED", "component": "repository_guardian",
            "observed_at_utc": now.isoformat(),
            "evidence_url": f"https://github.com/{repo}/actions/runs/{run_id}",
            "repair_attempts": state["failures"]}
        state["open_incident"] = incident
    return state, state["open_incident"]

def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    now = now_utc()
    ensure_status_branch(repo)
    if sys.argv[1:] == ["--guardian"]:
        run_id = os.environ["GITHUB_RUN_ID"]
        if not run_id.isdigit():
            raise ValueError("invalid run id")
        run_number = int(os.environ["GITHUB_RUN_NUMBER"])
        if run_number < 1:
            raise ValueError("invalid run number")
        outcome = os.environ["GUARDIAN_OUTCOME"]
        if outcome not in ("success", "failure"):
            return 0
        old = read_json(repo, guardian.STATUS_BRANCH, STATE)
        new, incident = guardian_transition(
            old, repo, run_id, outcome == "success", now, run_number=run_number
        )
        # Keep open episode across retries until receipt is safely finalized.
        if incident:
            result = record(incident, repo, now)
            print("CRITICAL_INCIDENT", result["incident"]["incident_id"], result["delivery"])
        if old != new:
            write_json(repo, STATE, new)
        return 0
    if sys.argv[1:] != ["--inbox"]:
        raise ValueError("only --guardian or --inbox supported")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    sha = event["after"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid commit")
    for path in inbox_paths(event, repo):
        ident = Path(path).stem
        # Reject stale events that no longer match current episode. Never execute inbox code.
        pinned = read_json(repo, sha, path)
        current = read_json(repo, INBOX, path)
        if pinned != current:
            print("STALE_EVENT", ident)
            continue
        result = record(validate(current, repo, ident, now), repo, now)
        print("CRITICAL_INCIDENT", ident, result["delivery"])
        if result["chatgpt_fallback"]:
            print("::warning::Critical incident requires ChatGPT fallback; receipt recorded")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        # Never expose credentials, API payloads, or a traceback containing HTTP URLs.
        print("::error::Critical incident processing failed: " + type(exc).__name__)
        raise SystemExit(1)
