#!/usr/bin/env python3
"""Bounded capacity audit and verified artifact preservation; stdlib + gh only.

Never removes Git history, research data, caches or unarchived artifacts.
Only disabled_inactivity workflows may be re-enabled. No trading commands.
"""
import argparse
import base64
import csv
import io
import math
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

MIB = 1024 ** 2
GIB = 1024 ** 3
STATUS_BRANCH = "ops-health"
STATUS_PATH = "repository-health.json"


def gh(*args, binary=False):
    return subprocess.check_output(["gh", *args], text=not binary, timeout=120,
                                   stderr=subprocess.PIPE)


def api(path, method="GET", payload=None):
    args = ["api", path, "--method", method]
    if payload is None:
        if method == "GET":
            # Safe read-only retry; never retry an ambiguous write or a permission error.
            for attempt in range(3):
                try:
                    raw = gh(*args)
                    break
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                    err = str(getattr(exc, "stderr", "") or "")
                    transient = (isinstance(exc, subprocess.TimeoutExpired)
                                 or bool(re.search(r"HTTP (429|5[0-9]{2})\b", err))
                                 or "connection reset" in err.lower())
                    if not transient or attempt == 2:
                        raise
                    time.sleep(2 * (attempt + 1))
        else:
            raw = gh(*args)
    else:
        raw = subprocess.check_output(["gh", *args, "--input", "-"],
                                      input=json.dumps(payload), text=True,
                                      timeout=120, stderr=subprocess.PIPE)
    return json.loads(raw) if raw.strip() else {}


def paged(path, key=None):
    result = []
    for page in range(1, 1001):
        data = api(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
        items = data[key] if key else data
        if not isinstance(items, list):
            raise ValueError("Unexpected API page; capacity is unknown")
        result.extend(items)
        if len(items) < 100:
            return result
    raise RuntimeError("Pagination bound exceeded; audit is incomplete")


def utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def repair_inactivity(repo, workflows, apply, *, errors=None, receipts=None):
    """Repair only inactivity-disabled workflows; reconcile ambiguous writes.
    Independent failures never prevent the next eligible workflow from repair.
    No retry of a mutation, no enabling manually disabled workflows.
    """
    repaired = []
    for workflow in workflows:
        if workflow["state"] != "disabled_inactivity":
            continue
        path = workflow["path"]
        if not apply:
            repaired.append(path)
            continue
        endpoint = f"repos/{repo}/actions/workflows/{workflow['id']}"
        try:
            state = api(endpoint)["state"]
            workflow["state"] = state
            if state != "disabled_inactivity":
                continue
            ambiguous = False
            try:
                api(endpoint + "/enable", "PUT")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                if not transient_transport(exc):
                    raise
                ambiguous = True
            state = api(endpoint)["state"]
            workflow["state"] = state
            if state != "active":
                raise RuntimeError("workflow inactivity repair not verified")
            repaired.append(path)
            if receipts is not None:
                receipts.append({"path":path,"status":"VERIFIED_ACTIVE",
                                 "ambiguous_write_reconciled":ambiguous})
        except Exception as exc:
            if errors is None:
                raise
            errors.append(f"workflow {path}: {type(exc).__name__}; repair unverified")
            if receipts is not None:
                receipts.append({"path":path,"status":"REPAIR_UNVERIFIED",
                                 "reason":type(exc).__name__})
    return repaired


def archive_candidates(artifacts, now):
    # Preserve near-expiry evidence without shortening its consumer access window.
    return sorted((a for a in artifacts if not a.get("expired")
                   and utc(a["expires_at"]) <= now + timedelta(days=7)),
                  key=lambda a: (a["expires_at"], a["id"]))


def archive_batch_limit(candidates, now):
    """Drain seven-day evidence backlog within the existing hard bounds."""
    due = sum(utc(a["expires_at"]) <= now + timedelta(days=7) for a in candidates)
    return min(60, max(20, due))


def predictive_archive_plan(artifacts, archived_ids, previous, now):
    """Plan earlier verified preservation when deadline demand exceeds service.

    Assumptions are explicit, not actual quota or guaranteed cron capacity.
    Original evidence stays in place. Maximum lookahead is 14 days.
    """
    prior = previous or {}
    cadence, rate, basis = 1.0, 20, 'BASELINE_ASSUMPTION'
    try:
        age = (now - utc(prior['observed_at'])).total_seconds() / 86400
        if age > 0:
            cadence = max(1.0, age)
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    old = prior.get('archive_plan', {})
    if old.get('applied') is True and type(old.get('completed')) is int and type(old.get('pending_selected')) is int:
        if old['pending_selected'] > 0 and 0 <= old['completed'] <= 60:
            rate, basis = min(20, old['completed']), 'OBSERVED_BACKLOG_SERVICE'
    rows = sorted((a for a in artifacts if not a.get('expired') and a['id'] not in archived_ids
                   and utc(a['expires_at']) <= now + timedelta(days=14)),
                  key=lambda a: (utc(a['expires_at']), a['id']))
    # Count alone cannot represent large files competing for the same worker.
    # An initial 512 MiB/pass is a planning assumption, not a quota or promise.
    # Missing sizes are unknown, never silently zero. Prior service is usable
    # only when there was real outstanding byte demand.
    byte_known = all(type(x.get("size_in_bytes")) is int and x["size_in_bytes"] >= 0 for x in rows)
    byte_rate, byte_basis = 512*MIB, "BASELINE_ASSUMPTION"
    if (old.get("applied") is True and type(old.get("pending_selected_bytes")) is int
            and old["pending_selected_bytes"] > 0 and type(old.get("completed_bytes")) is int
            and old["completed_bytes"] >= 0):
        byte_rate, byte_basis = min(byte_rate, old["completed_bytes"]), "OBSERVED_BACKLOG_SERVICE"
    byte_total = byte_deficit = byte_required = 0
    horizon, required, deficit, baseline = 7.0, 0, 0, 0
    for count, item in enumerate(rows, 1):
        days = (utc(item['expires_at']) - now).total_seconds() / 86400
        if days <= 7:
            baseline += 1
        # Include today's bounded pass; reserve two days for scheduling/restore risk.
        slots = 1 + int(max(0.0, days - 2.0) // cadence)
        shortfall = max(0, count - slots * rate)
        if byte_known:
            byte_total += item["size_in_bytes"]
            byte_shortfall = max(0, byte_total - slots*byte_rate)
            if byte_shortfall:
                horizon = max(horizon, days)
                byte_deficit = max(byte_deficit, byte_shortfall)
                byte_required = max(byte_required, byte_total-max(0,slots-1)*byte_rate)
        if shortfall:
            horizon = max(horizon, days)
            deficit = max(deficit, shortfall)
            required = max(required, count - max(0, slots - 1) * rate)
    selected = [a for a in rows if utc(a['expires_at']) <= now + timedelta(days=horizon)]
    if byte_known and byte_required:
        prefix = 0
        for i, item in enumerate(selected,1):
            prefix += item["size_in_bytes"]
            if prefix >= byte_required:
                required = max(required,i)
                break
    return selected, {'lookahead_days': round(horizon, 3), 'baseline_count': baseline,
                      'byte_service_basis': byte_basis if byte_known else "UNKNOWN_SIZE",
                      'assumed_service_bytes_per_run': byte_rate if byte_known else None,
                      'projected_byte_shortfall_before_action': byte_deficit if byte_known else None,
                      'required_today_bytes': byte_required if byte_known else None,
                      'selected_bytes': sum(x["size_in_bytes"] for x in selected) if byte_known else None,
                      'early_selected': len(selected) - baseline, 'selected_count': len(selected),
                      'assumed_service_per_run': rate, 'observed_cadence_days': round(cadence, 3),
                      'service_basis': basis, 'projected_shortfall_before_action': deficit,
                      'required_today': required}


def verify_copy(original, recovered, expected=None):
    digest = sha256(original)
    if expected and expected != "sha256:" + digest:
        raise ValueError("Original artifact digest mismatch")
    if sha256(recovered) != digest:
        raise ValueError("Archive round-trip digest mismatch")
    return digest



# Receipt metadata only: a conservative, bounded inspection of the original ZIP.
# These are source-reported observations, never a strategy validation or an
# excuse to discard evidence. No archive member is extracted or modified.
OUTCOME_SCHEMA = "guardian.research-outcomes.v1"
OUTCOME_SCAN_BYTES = 4 * MIB
OUTCOME_MEMBER_BYTES = MIB
OUTCOME_ARCHIVE_BYTES = 16 * MIB
OUTCOME_NODES = 12000
OUTCOME_FILES = 32
OUTCOME_POSITIVE = frozenset({
    "ACCEPT", "POSITIVE", "DISCOVERY_PROMISING", "FORWARD_REPLICATED_RESEARCH_ONLY",
    "STRATEGY_FORWARD_REPLICATED_RESEARCH_ONLY", "PAPER_POSITIVE", "FORWARD_POSITIVE",
})
OUTCOME_NEGATIVE = frozenset({
    "REJECT", "NEGATIVE", "NO_DEMONSTRATED_ADVANTAGE", "NOT_REPLICATED",
    "NO_EDGE", "NO_ADVANTAGE", "STRATEGY_REJECTED", "FORWARD_NEGATIVE", "PAPER_NEGATIVE",
})
OUTCOME_UNCERTAIN = (
    "INSUFFICIENT", "BLOCKED", "MISSING", "INVALID", "ERROR", "FAILED",
    "PENDING", "NO_TRADE", "UNVERIFIED", "PAUSED", "INCONCLUSIVE", "NOT_TESTED",
    "NOT_READY", "NOT_QUALIFIED",
)
OUTCOME_FIELDS = ("status", "verdict", "outcome", "decision", "qualification", "gate_status")
OUTCOME_METRICS = (
    "net_return", "net_return_pct", "net_pnl", "net_expectancy", "net_mean",
    "net_pct", "return_pct", "profit_pct", "pnl", "matched_stress_excess",
)
OUTCOME_CONTAINERS = ("metrics", "stats", "validation", "forward", "discovery_metrics")


def research_outcome(row, csv_row=False):
    """Classify a source observation, not its true profitability."""
    labels = set()
    values = []
    containers = [row] + [row[k] for k in OUTCOME_CONTAINERS
                          if isinstance(row.get(k), dict)]
    for item in containers:
        for field in OUTCOME_FIELDS:
            v = item.get(field)
            if isinstance(v, str) and len(v) <= 120:
                labels.add(v.strip().upper().replace(" ", "_").replace("-", "_"))
        for field in OUTCOME_METRICS:
            v = item.get(field)
            if csv_row and isinstance(v, str) and len(v) <= 64:
                try:
                    v = float(v)
                except ValueError:
                    continue
            if type(v) in (float, int):
                # Huge integers and non-finite floats are not usable measurements.
                try:
                    if math.isfinite(v):
                        values.append(v)
                except OverflowError:
                    pass
    p, n = bool(labels & OUTCOME_POSITIVE), bool(labels & OUTCOME_NEGATIVE)
    up, down = any(v > 0 for v in values), any(v < 0 for v in values)
    uncertain = any(s == prefix or s.startswith(prefix + "_") or s.endswith("_" + prefix)
                    for s in labels for prefix in OUTCOME_UNCERTAIN)
    if uncertain:
        return "blocked_or_inconclusive"
    if (p or up) and (n or down):
        return "mixed_review"
    if p:
        return "source_positive_label"
    if n:
        return "source_negative_label"
    if up:
        return "positive_metric_review"
    if down:
        return "negative_metric_review"
    if values:
        return "zero_metric_review"
    return None


def research_outcome_summary(path):
    """Return small receipt metadata, with honest coverage even on parser errors."""
    result = {"schema": OUTCOME_SCHEMA, "coverage": "bounded_eligible_documents",
              "review_only": True, "trade_authorized": False, "preserve_all": True,
              "counts": {}, "examples": {}, "files_read": 0, "bytes_read": 0,
              "nodes_read": 0, "bytes_budgeted": 0, "limits_or_errors": []}
    limitations = set()

    def note(message):
        limitations.add(message)

    def visit(value, member, pointer):
        # Iterative traversal avoids untrusted JSON depth and Python recursion.
        stack = [(value, pointer)]
        while stack:
            if result["nodes_read"] >= OUTCOME_NODES:
                note("node_budget")
                return False
            obj, at = stack.pop()
            result["nodes_read"] += 1
            if isinstance(obj, dict):
                record(obj, member, at)
                for k, v in obj.items():
                    if isinstance(v, (dict, list)):
                        stack.append((v, (at + "/" + str(k).replace("~", "~0").replace("/", "~1"))[:400]))
            elif isinstance(obj, list):
                for i, v in enumerate(obj):
                    if isinstance(v, (dict, list)):
                        stack.append((v, (at + "/" + str(i))[:400]))
        return True

    def record(row, member, pointer, csv_row=False):
        category = research_outcome(row, csv_row)
        if category is None:
            return
        result["counts"][category] = result["counts"].get(category, 0) + 1
        examples = result["examples"].setdefault(category, [])
        if len(examples) < 3:
            # Paths are locators inside the immutable original ZIP, not copies
            # of trading parameters, result payloads, or credentials.
            examples.append({"member": member[:400], "record": pointer[:400]})

    try:
        if path.stat().st_size > OUTCOME_ARCHIVE_BYTES:
            note("compressed_archive_budget")
        else:
            with zipfile.ZipFile(path) as archive:
                candidates = [i for i in archive.infolist()
                              if not i.is_dir() and i.filename.lower().endswith((".json", ".jsonl", ".csv"))]
                # Stable order, with research-like filenames before auxiliary data.
                candidates.sort(key=lambda i: (not any(s in i.filename.lower() for s in
                    ("evidence", "result", "strategy", "backtest", "forward", "decision", "research", "paper", "ledger")),
                    i.filename, i.header_offset))
                if not candidates:
                    note("no_supported_documents")
                if len(candidates) > OUTCOME_FILES:
                    note("file_budget")
                for member in candidates[:OUTCOME_FILES]:
                    if result["nodes_read"] >= OUTCOME_NODES:
                        note("node_budget")
                        break
                    if member.file_size > OUTCOME_MEMBER_BYTES:
                        note("member_budget")
                        continue
                    if result["bytes_budgeted"] + member.file_size > OUTCOME_SCAN_BYTES:
                        note("expanded_byte_budget")
                        continue
                    result["bytes_budgeted"] += member.file_size
                    try:
                        with archive.open(member) as stream:
                            raw = stream.read(OUTCOME_MEMBER_BYTES + 1)
                        if len(raw) != member.file_size or len(raw) > OUTCOME_MEMBER_BYTES:
                            note("member_size_mismatch")
                            continue
                        result["bytes_read"] += len(raw)
                        text = raw.decode("utf-8-sig")
                        name = member.filename
                        if name.lower().endswith(".jsonl"):
                            for i, line in enumerate(text.splitlines(), 1):
                                if line.strip() and not visit(json.loads(line), name, f"line:{i}"):
                                    break
                        elif name.lower().endswith(".csv"):
                            for i, row in enumerate(csv.DictReader(io.StringIO(text)), 2):
                                if result["nodes_read"] >= OUTCOME_NODES:
                                    note("node_budget")
                                    break
                                result["nodes_read"] += 1
                                record(row, name, f"row:{i}", csv_row=True)
                        else:
                            visit(json.loads(text), name, "")
                        result["files_read"] += 1
                    except (OSError, ValueError, RuntimeError, TypeError, RecursionError, csv.Error, zipfile.BadZipFile):
                        note("document_unreadable_or_unsupported")
    except (OSError, ValueError, RuntimeError, RecursionError, zipfile.BadZipFile):
        note("archive_unreadable_or_unsupported")
    result["limits_or_errors"] = sorted(limitations)
    if limitations:
        result["coverage"] = "partial_or_unavailable"
    # Count occurrences, not unique strategies; unknowns remain preserved.
    return result


def transient_transport(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return True
    if not isinstance(exc, subprocess.CalledProcessError):
        return False
    err = exc.stderr or ""
    if isinstance(err, bytes):
        err = err.decode("utf-8", errors="replace")
    return bool(re.search(r"HTTP (429|5[0-9]{2})\b", err, re.I)
                or re.search(r"connection reset|temporary failure in name resolution|TLS handshake timeout|i/o timeout|connection timed out", err, re.I))


def retry_read(operation, cleanup):
    """Retry a transient READ once, never an ambiguous upload or deletion."""
    try:
        return operation()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        if not transient_transport(exc):
            raise
        cleanup()
        time.sleep(2)
        return operation()


def release_download(repo, tag, name, directory):
    path = Path(directory) / name
    if path.exists():
        raise FileExistsError(path)
    return retry_read(lambda: gh("release", "download", tag, "--repo", repo,
                                 "--pattern", name, "--dir", str(directory)),
                      lambda: path.unlink(missing_ok=True))


def artifact_download(repo, artifact, path):
    def read():
        with path.open("wb") as out:
            subprocess.run(["gh", "api", f"repos/{repo}/actions/artifacts/{artifact['id']}/zip"],
                           stdout=out, stderr=subprocess.PIPE, check=True, timeout=180)
    return retry_read(read, lambda: path.unlink(missing_ok=True))


def archive_disk_ready(directory, size, copies=2):
    if type(size) is not int or size <= 0:
        raise ValueError("invalid archive size")
    disk = shutil.disk_usage(directory)
    return copies * size + MIB <= max(0, disk.free - max(GIB, disk.total // 10))


def preserve_artifact(repo, artifact, head):
    # Numeric ID buckets cap each release at 500 ZIPs + 500 receipts.
    tag = f"evidence-archive-{artifact['id'] // 500}"
    name = f"artifact-{artifact['id']}.zip"
    receipt_name = f"artifact-{artifact['id']}.json"
    try:
        release = api(f"repos/{repo}/releases/tags/{tag}")
    except subprocess.CalledProcessError as exc:
        if "404" not in (exc.stderr or ""):
            raise
        gh("release", "create", tag, "--repo", repo, "--target", head,
           "--title", tag, "--notes", "Verified original Actions ZIPs and provenance receipts.",
           "--latest=false")
        release = api(f"repos/{repo}/releases/tags/{tag}")
    assets = paged(f"repos/{repo}/releases/{release['id']}/assets")
    names = {a["name"] for a in assets}
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        if name in names and receipt_name in names:
            # Receipt is written only AFTER round-trip verification. Validate identity.
            release_download(repo, tag, receipt_name, root)
            receipt = json.loads((root / receipt_name).read_text())
            asset = next(a for a in assets if a["name"] == name)
            if (receipt["artifact"]["id"] != artifact["id"]
                    or receipt["repository"] != repo
                    or receipt.get("release_tag") != tag
                    or receipt.get("round_trip_verified") is not True
                    or not re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"])
                    or asset.get("state") != "uploaded"
                    or asset["size"] != receipt["bytes"] or receipt["bytes"] != artifact["size_in_bytes"]
                    or (artifact.get("digest") and artifact["digest"] != "sha256:" + receipt["sha256"])
                    or (asset.get("digest") and asset["digest"] != "sha256:" + receipt["sha256"])):
                raise ValueError("Existing archive receipt does not match asset")
            if not asset.get("digest"):
                if not archive_disk_ready(root, receipt["bytes"], copies=1):
                    raise OSError("insufficient measured archive readback headroom")
                release_download(repo, tag, name, root)
                if (root / name).stat().st_size != receipt["bytes"] or sha256(root / name) != receipt["sha256"]:
                    raise ValueError("Existing archive readback mismatch")
            return receipt
        original = root / name
        # Measure actual headroom before streaming two copies for verification.
        if not archive_disk_ready(root, artifact["size_in_bytes"]):
            raise OSError("insufficient measured archive disk headroom")
        artifact_download(repo, artifact, original)
        if original.stat().st_size != artifact["size_in_bytes"]:
            raise ValueError("Artifact download size mismatch")
        if name not in names:
            gh("release", "upload", tag, str(original), "--repo", repo)
        recovered = root / "verify"
        recovered.mkdir()
        release_download(repo, tag, name, recovered)
        digest = verify_copy(original, recovered / name, artifact.get("digest"))
        receipt = {"repository": repo, "artifact": artifact, "sha256": digest,
                   "bytes": original.stat().st_size, "round_trip_verified": True,
                   "release_tag": tag, "verified_at": datetime.now(timezone.utc).isoformat()}
        try:
            receipt["research_outcomes"] = research_outcome_summary(original)
        except Exception:
            # Optional metadata must never prevent preservation of verified bytes.
            receipt["research_outcomes"] = {
                "schema": OUTCOME_SCHEMA, "coverage": "partial_or_unavailable",
                "review_only": True, "trade_authorized": False, "preserve_all": True,
                "counts": {}, "examples": {}, "limits_or_errors": ["inspection_failed"],
            }
        (root / receipt_name).write_text(json.dumps(receipt, indent=2) + "\n")
        gh("release", "upload", tag, str(root / receipt_name), "--repo", repo)
        # Original is intentionally retained until GitHub's existing expiry.
        return receipt


def verify_git_blob(path, expected_sha, expected_size):
    size = path.stat().st_size
    digest = hashlib.sha1(f"blob {size}\0".encode())
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    if size != expected_size or digest.hexdigest() != expected_sha:
        raise ValueError('Git blob identity mismatch')


def preserve_git_blob(repo, item, head):
    """Verified backup, with no deletion or change to source branches/readers."""
    sha = item['sha']
    tag = 'source-blob-' + sha
    name = 'source-' + sha + '.bin'
    receipt_name = 'receipt.json'
    try:
        release = api(f'repos/{repo}/releases/tags/{tag}')
    except subprocess.CalledProcessError as exc:
        if '404' not in (exc.stderr or ''):
            raise
        gh('release', 'create', tag, '--repo', repo, '--target', head,
           '--title', 'Source recovery ' + sha[:12], '--notes',
           'Original Git blob, byte-identical backup and provenance receipt. No source deletion.',
           '--latest=false')
        release = api(f'repos/{repo}/releases/tags/{tag}')
    assets = paged(f"repos/{repo}/releases/{release['id']}/assets")
    names = {a['name'] for a in assets}
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        if name in names and receipt_name in names:
            gh('release', 'download', tag, '--repo', repo, '--pattern', receipt_name, '--dir', temp)
            receipt = json.loads((root / receipt_name).read_text())
            asset = next(a for a in assets if a['name'] == name)
            if (receipt.get('repository') != repo or receipt.get('git_blob_sha') != sha
                    or receipt.get('bytes') != item['bytes'] or asset['size'] != item['bytes']
                    or not receipt.get('round_trip_verified')
                    or asset.get('digest') != 'sha256:' + receipt.get('sha256', '')):
                raise ValueError('Existing source backup identity mismatch')
            return receipt
        original = root / name
        with original.open('wb') as out:
            subprocess.run(['gh', 'api', f'repos/{repo}/git/blobs/{sha}',
                            '-H', 'Accept: application/vnd.github.raw'], stdout=out,
                           stderr=subprocess.PIPE, check=True, timeout=180)
        verify_git_blob(original, sha, item['bytes'])
        if name not in names:
            gh('release', 'upload', tag, str(original), '--repo', repo)
        recovered = root / 'verify'
        recovered.mkdir()
        gh('release', 'download', tag, '--repo', repo, '--pattern', name, '--dir', str(recovered))
        digest = verify_copy(original, recovered / name)
        receipt = {'repository': repo, 'git_blob_sha': sha, 'bytes': item['bytes'],
                   'source': item, 'sha256': digest, 'release_tag': tag,
                   'round_trip_verified': True, 'verified_at': datetime.now(timezone.utc).isoformat()}
        (root / receipt_name).write_text(json.dumps(receipt, indent=2) + '\n')
        gh('release', 'upload', tag, str(root / receipt_name), '--repo', repo)
        return receipt


def large_file_alerts(items, previous, now):
    old = {(v['branch'], v['path']): v for v in (previous or {}).get('large_files', [])}
    alerts = []
    for item in items:
        label = item['branch'] + ':' + item['path']
        if not item.get('backup_verified'):
            alerts.append(label + ': large source has no verified backup')
        prior = old.get((item['branch'], item['path']))
        baseline = ({'observed_at': previous['observed_at'], 'metrics': {label: prior['bytes']}}
                    if prior else None)
        alerts.extend(threshold_alerts({label: item['bytes']}, {label: 50 * MIB}, baseline, now))
    return alerts


def read_status(repo):
    try:
        item = api(f"repos/{repo}/contents/{STATUS_PATH}?ref={STATUS_BRANCH}")
    except subprocess.CalledProcessError as exc:
        if "404" in (exc.stderr or ""):
            return None
        raise
    return json.loads(base64.b64decode(item["content"]))


def put_file(repo, branch, path, contents, message):
    endpoint = f"repos/{repo}/contents/{path}"
    payload = {"branch": branch, "message": message,
               "content": base64.b64encode(contents.encode()).decode()}
    try:
        old = api(endpoint + "?ref=" + quote(branch, safe=""))
        payload["sha"] = old["sha"]
    except subprocess.CalledProcessError as exc:
        if "404" not in (exc.stderr or ""):
            raise
    return api(endpoint, "PUT", payload)


def save_status(repo, head, report):
    try:
        api(f"repos/{repo}/git/ref/heads/{STATUS_BRANCH}")
    except subprocess.CalledProcessError as exc:
        if "404" not in (exc.stderr or ""):
            raise
        api(f"repos/{repo}/git/refs", "POST", {"ref": f"refs/heads/{STATUS_BRANCH}", "sha": head})
    put_file(repo, STATUS_BRANCH, STATUS_PATH, json.dumps(report, indent=2) + "\n",
             "ops: record capacity and schedule health")


def capacity_forecast(metrics, policy, previous, now):
    """Keep one measured sample per UTC day for at most 32 days.

    Forecasts are scenarios, not quotas. Never infer zero growth from absent data.
    No extra remote requests or retained research data are required.
    """
    from statistics import median
    keys = sorted(set(policy) | {'release_asset_bytes'})
    prior = previous or {}
    def normalize(row):
        if not isinstance(row, dict):
            return None
        try:
            stamp = utc(row['observed_at'])
            if stamp.tzinfo is None or not now - timedelta(days=32) <= stamp <= now:
                return None
            values = {k: v for k, v in row['metrics'].items()
                      if k in keys and type(v) is int and 0 <= v < 2**63}
            return (stamp, values) if values else None
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            return None
    history = prior.get('capacity_history', {})
    records = history.get('samples', []) if isinstance(history, dict) and history.get('schema') == 1 else []
    if not isinstance(records, list):
        records = []
    days = {}
    # Legacy samples could contain a partial release inventory. Retain all
    # other capacity history; rebuild only the affected release-byte series.
    legacy_release = history.get('release_inventory_version') != 1 if isinstance(history, dict) else True
    for row in [*records[-32:], prior, {'observed_at': now.isoformat(), 'metrics': metrics}]:
        if legacy_release and isinstance(row, dict) and row is not None and row.get('metrics') is not metrics and isinstance(row.get('metrics'), dict):
            row = {**row, 'metrics': {k: v for k, v in row['metrics'].items() if k != 'release_asset_bytes'}}
        item = normalize(row)
        if item is None:
            continue
        stamp, values = item
        day = stamp.astimezone(timezone.utc).date().isoformat()
        if day not in days or stamp >= days[day][0]:
            days[day] = (stamp, values)
    samples = sorted(days.values())[-32:]
    result = {}
    for key in keys:
        value = metrics.get(key)
        if type(value) is not int or not 0 <= value < 2**63:
            continue
        points = [(stamp, values[key]) for stamp, values in samples if key in values]
        slopes = []
        for (a, x), (b, y) in zip(points, points[1:]):
            dt = (b-a).total_seconds()/86400
            if 0.5 <= dt <= 7:
                slopes.append((y-x)/dt)
        item = {'samples': len(points), 'intervals': len(slopes), 'current_bytes': value,
                'warning_budget_bytes': policy.get(key), 'basis': 'INSUFFICIENT_HISTORY'}
        if len(slopes) >= 3 and (points[-1][0]-points[0][0]).total_seconds() >= 3*86400:
            rate = max(0.0, median(slopes))
            stress = max(rate, max(slopes[-7:]))
            item.update(basis='MEASURED_DAILY_SCENARIOS', median_growth_bytes_per_day=round(rate),
                        stress_growth_bytes_per_day=round(stress),
                        projected_bytes={str(d): {'baseline': round(value+rate*d),
                                                  'stress': round(value+stress*d)} for d in (7,30,90,365,1095,1825)})
            limit = policy.get(key)
            if limit is not None:
                item['days_to_warning_budget'] = 0 if value >= limit else round((limit-value)/rate,2) if rate else None
                item['stress_days_to_warning_budget'] = 0 if value >= limit else round((limit-value)/stress,2) if stress else None
        result[key] = item
    return {'schema': 1, 'release_inventory_version': 1, 'samples': [{'observed_at': t.isoformat(), 'metrics': v} for t,v in samples],
            'forecasts': result}


def preventive_capacity_plan(history):
    """Measured multi-day scenarios, not billing quotas or permission to delete.
    Extrapolation beyond the observation window is explicitly conditional.
    """
    plans={}
    for key,row in history.get("forecasts",{}).items():
        if row.get("basis")!="MEASURED_DAILY_SCENARIOS":continue
        budget=row.get("warning_budget_bytes");current=row.get("current_bytes")
        base=row.get("days_to_warning_budget");stress=row.get("stress_days_to_warning_budget")
        if type(budget) is not int or type(current) is not int or current>=budget:continue
        if base is not None and 0<base<=30:
            priority="BASELINE_WITHIN_30_DAYS"
        elif stress is not None and 0<stress<=14:
            priority="STRESS_WITHIN_14_DAYS"
        else:continue
        plans[key]={"priority":priority,"baseline_days":base,"stress_days":stress,
            "action":"INSPECT_GROWING_COMPONENT_AND_PREPARE_VERIFIED_CAPACITY_CHANGE",
            "destructive_action_authorized":False}
    return {"schema":1,"scenario_only":True,"forecast_horizons_days":[7,30,90,365,1095,1825],
            "account_quota_verified":False,"items":plans}

def threshold_alerts(metrics, policy, previous, now):
    alerts = []
    for key, limit in policy.items():
        value = metrics.get(key)
        if value is None:
            continue
        if value >= limit:
            alerts.append(f"{key}: {value} >= operational warning budget {limit}")
        if previous and key in previous.get("metrics", {}):
            age = (now - utc(previous["observed_at"])).total_seconds() / 86400
            old = previous["metrics"][key]
            if age >= 0.5 and old is not None and value > old and value < limit:
                days = (limit - value) / ((value - old) / age)
                if days < 14:
                    alerts.append(f"{key}: warning budget projected in {days:.1f} days (linear estimate)")
    return alerts


def cache_inventory(caches, measured_bytes):
    """Attribute disposable space without exposing keys or deleting any cache."""
    families = ("setup-python", "full-grid-candles", "arena-data", "arena-pointer-v1",
                "research", "market", "prices", "tier1", "f1", "scan", "v18",
                "macro", "bist", "pip", "data", "cache")
    groups, ids = {}, set()
    for item in caches:
        uid, size, key = item["id"], item["size_in_bytes"], item["key"]
        if type(uid) is not int or uid in ids or type(size) is not int or size < 0 or not isinstance(key, str):
            raise ValueError("Invalid or duplicated cache metadata")
        ids.add(uid)
        family = next((f for f in families if key.startswith(f + "-")), "other")
        group = groups.setdefault(family, {"bytes": 0, "count": 0})
        group["bytes"] += size
        group["count"] += 1
    total = sum(g["bytes"] for g in groups.values())
    return {"listed_bytes": total, "listed_count": len(ids), "usage_bytes": measured_bytes,
            "difference_bytes": measured_bytes - total,
            "status": "MATCHED" if total == measured_bytes else "MEASUREMENTS_DIFFER",
            "families": dict(sorted(groups.items()))}


def archive_pairs(tag, assets):
    """Select only complete Guardian-managed pairs with bounded download size."""
    if not re.fullmatch(r"evidence-archive-[0-9]+", tag):
        return []
    names = {a["name"]: a for a in assets if a.get("state") == "uploaded"}
    pairs = []
    for name, asset in names.items():
        match = re.fullmatch(r"artifact-([0-9]+)\.zip", name)
        if not match or not 0 < asset["size"] <= 512 * MIB:
            continue
        artifact_id = int(match[1])
        receipt = names.get(f"artifact-{artifact_id}.json")
        if receipt and 0 < receipt["size"] <= MIB:
            pairs.append({"artifact_id": artifact_id, "tag": tag, "zip": asset, "receipt": receipt})
    return pairs


def verify_archive_sample(repo, candidate, now):
    """Download a real preserved ZIP and receipt; check identity, size and digest."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for asset in (candidate["zip"], candidate["receipt"]):
            gh("release", "download", candidate["tag"], "--repo", repo,
               "--pattern", asset["name"], "--dir", temp)
            path = root / asset["name"]
            if path.stat().st_size != asset["size"]:
                raise ValueError("Archive restore size mismatch")
            if asset.get("digest") and asset["digest"] != "sha256:" + sha256(path):
                raise ValueError("Archive asset digest mismatch")
        receipt = json.loads((root / candidate["receipt"]["name"]).read_text())
        path = root / candidate["zip"]["name"]
        digest = sha256(path)
        if (receipt["repository"] != repo or receipt["artifact"]["id"] != candidate["artifact_id"]
                or receipt["release_tag"] != candidate["tag"] or receipt.get("round_trip_verified") is not True
                or receipt["bytes"] != path.stat().st_size or receipt["sha256"] != digest
                or not zipfile.is_zipfile(path)):
            raise ValueError("Archive restore receipt or ZIP mismatch")
        return {"status": "VERIFIED", "artifact_id": candidate["artifact_id"],
                "tag": candidate["tag"], "verified_at": now.isoformat(),
                "bytes": path.stat().st_size, "sha256": digest}


def restore_sample(repo, candidates, previous, now, start, errors):
    """Round-robin cold restore with durable retry memory and failure isolation.

    Each invocation downloads at most one pair. A bad or oversized pair cannot
    permanently block the rest of the sweep. Failed evidence remains visible
    until byte verification succeeds; never delete or mutate the source.
    """
    candidates = sorted(candidates, key=lambda a: a["artifact_id"])
    by_id = {a["artifact_id"]: a for a in candidates}
    if len(by_id) != len(candidates):
        raise ValueError("duplicate restore candidate identity")
    old = (previous or {}).get("archive_restore", {})
    prior_id = old.get("artifact_id", -1)
    cursor = old.get("sweep_cursor", prior_id)
    if type(cursor) is not int:
        cursor = -1
    pending = {}
    for key, row in old.get("pending", {}).items():
        if isinstance(row, dict) and str(key).isdigit() and row.get("status") in ("FAILED", "DEFERRED_DISK_BUDGET"):
            pending[str(key)] = row
    if old.get("status") in ("FAILED", "DEFERRED_DISK_BUDGET") and type(prior_id) is int and prior_id>=0:
        pending.setdefault(str(prior_id), {"status":old["status"],"attempted_at":old.get("attempted_at", "")})
    cadence = 1 if len(candidates) > 52 else 7
    coverage = {"eligible_count": len(candidates), "sample_interval_days": cadence,
                "nominal_sweep_days": len(candidates)*cadence}
    def finish(result, *, report_pending=True):
        failed=sum(row["status"]=="FAILED" for row in pending.values())
        if report_pending and failed:
            errors.append(f"archive restore: {failed} unresolved failed verification(s)")
        return {**result, **coverage, "sweep_cursor":cursor, "pending":pending,
                "pending_count":len(pending), "unresolved_failed_count":failed,
                "nominal_sweep_excludes_retries":True}
    if not candidates:
        if not pending:
            return {"status":"NO_ELIGIBLE","eligible_count":0}
        return finish({"status":"NO_ELIGIBLE_PENDING_VERIFICATION"})
    # Missing inventory entries are not proof that failed evidence was repaired.
    # Retain them in pending, but do not attempt a download of an absent pair.
    if old.get("status") == "VERIFIED" and not pending and prior_id in by_id:
        if now - utc(old["verified_at"]) < timedelta(days=cadence):
            return finish(old)
    if old.get("attempted_at"):
        try:
            age = now-utc(old["attempted_at"])
            if timedelta(0)<=age<timedelta(days=1 if pending else cadence):
                return finish(old)
        except (ValueError,TypeError):
            pass
    if time.monotonic() - start > 540:
        return finish({**old, "status": "DEFERRED_TIME_BUDGET"})
    # Alternate ordinary coverage with oldest unresolved retry. A retry never
    # changes the ordinary sweep cursor. With a single pair, retry directly.
    retry_ids=[int(k) for k in pending if int(k) in by_id]
    retry_turn=bool(retry_ids and (len(candidates)==1 or old.get("lane")=="sweep"))
    if retry_turn:
        candidate=by_id[min(retry_ids,key=lambda i:(pending[str(i)].get("attempted_at",""),i))]
        lane="retry"
    else:
        candidate=next((a for a in candidates if a["artifact_id"]>cursor),candidates[0])
        lane="sweep"
        cursor=candidate["artifact_id"]
    aid=candidate["artifact_id"];key=str(aid)
    common={"artifact_id":aid,"tag":candidate["tag"],"lane":lane,"attempted_at":now.isoformat()}
    disk=shutil.disk_usage(tempfile.gettempdir())
    needed=candidate["zip"]["size"]+candidate["receipt"]["size"]
    if needed>max(0,disk.free-max(GIB,disk.total//10)):
        if pending.get(key,{}).get("status")!="FAILED":
            pending[key]={"status":"DEFERRED_DISK_BUDGET","attempted_at":now.isoformat()}
        else:
            pending[key]={**pending[key],"attempted_at":now.isoformat()}
        return finish({**common,"status":"DEFERRED_DISK_BUDGET"})
    try:
        verified=verify_archive_sample(repo,candidate,now)
        pending.pop(key,None)
        return finish({**verified,**common})
    except Exception as exc:
        pending[key]={"status":"FAILED","attempted_at":now.isoformat(),"reason":type(exc).__name__}
        errors.append(f"archive restore {aid}: {type(exc).__name__}; verification failed")
        return finish({**common,"status":"FAILED"})


# Immutable commit-tree metadata: reuse only complete scans from this repository.
def recovery_tree_stats(tree):
    """Measure recovery evidence separately from source code and Git history."""
    stats = dict(bytes=0, files=0, max_file_bytes=0, compressed_bytes=0)
    for x in tree:
        p = x.get('path', '')
        if x.get('type') != 'blob' or not (p.startswith(('recovery-evidence/', 'evidence/native_f1_policy/')) or re.search(r'(?:^|/)fusion_strategy_recovery\.(?:jsonl|jsonl\.gz)$', p)):
            continue
        size = x.get('size')
        if type(size) is not int or size < 0:
            raise ValueError('incomplete recovery evidence size')
        stats['bytes'] += size
        stats['files'] += 1
        stats['max_file_bytes'] = max(stats['max_file_bytes'], size)
        if p.endswith(('.gz', '.zst', '.zip')):
            stats['compressed_bytes'] += size
    return stats


def scan_branch_trees(repo, previous, report, errors):
    prior = (previous or {}).get('branch_tree_cache', {})
    old = prior.get('entries', {}) if isinstance(prior, dict) and prior.get('schema') == 2 and prior.get('repository') == repo else {}
    if not isinstance(old, dict):
        old = {}
    entries, memo, large = {}, {}, []
    recovery_branches = []
    budget, fetched, reused, incomplete = 256 * 1024, 0, 0, 0

    def seal(pin, rows, recovery):
        return hashlib.sha256(json.dumps([repo, pin, rows, recovery], sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()

    def valid(pin, record):
        if not isinstance(record, dict) or set(record) != {'rows', 'recovery', 'sha256'}:
            return False
        rows = record['rows']
        r = record['recovery']
        if (not isinstance(r, dict) or set(r) != {'bytes','files','max_file_bytes','compressed_bytes'}
                or any(type(v) is not int or v < 0 for v in r.values())
                or max(r['max_file_bytes'], r['compressed_bytes']) > r['bytes']):
            return False
        return (isinstance(rows, list) and all(isinstance(r, dict) and set(r) == {'path', 'bytes', 'sha'}
                and isinstance(r['path'], str) and type(r['bytes']) is int and r['bytes'] >= 25 * MIB
                and isinstance(r['sha'], str) and re.fullmatch(r'[0-9a-f]{40}', r['sha']) for r in rows)
                and seal(pin, rows, r) == record['sha256'])

    for b in paged(f'repos/{repo}/branches'):
        pin = b['commit']['sha']
        if not re.fullmatch(r'[0-9a-f]{40}', pin):
            raise ValueError('invalid branch commit identity')
        record = memo.get(pin, old.get(pin))
        if valid(pin, record):
            reused += 1
        else:
            tree = api(f'repos/{repo}/git/trees/{pin}?recursive=1')
            fetched += 1
            if not isinstance(tree.get('tree'), list) or type(tree.get('truncated')) is not bool:
                raise ValueError('invalid tree response')
            rows = [{'path': x['path'], 'bytes': x['size'], 'sha': x['sha']}
                    for x in tree['tree'] if x.get('size', 0) >= 25 * MIB]
            recovery = recovery_tree_stats(tree['tree'])
            record = {'rows': rows, 'recovery': recovery, 'sha256': seal(pin, rows, recovery)}
            if not valid(pin, record):
                raise ValueError('invalid large-file identity')
            if tree['truncated']:
                errors.append(f"tree {b['name']}: truncated")
                incomplete += 1
                large.extend({'branch': b['name'], **x} for x in rows)
                continue
        if record['recovery']['files']:
            recovery_branches.append({'branch': b['name'], **record['recovery']})
        memo[pin] = record
        if pin not in entries:
            cost = len(json.dumps({pin: record}, ensure_ascii=True).encode()) + 8
            if cost <= budget and len(entries) < 512:
                entries[pin] = record
                budget -= cost
        large.extend({'branch': b['name'], **x} for x in record['rows'])
    report['branch_tree_cache'] = {'schema': 2, 'repository': repo, 'entries': entries}
    report['branch_tree_scan'] = {'fetched': fetched, 'reused': reused, 'incomplete': incomplete,
                                  'cached_heads': len(entries)}
    recovery_branches.sort(key=lambda r: (-r['bytes'], r['branch']))
    report['recovery_tree_capacity'] = {'status': 'INCOMPLETE' if incomplete else 'MEASURED',
        'max_branch_bytes': max((r['bytes'] for r in recovery_branches), default=0),
        'max_file_bytes': max((r['max_file_bytes'] for r in recovery_branches), default=0),
        'branches_with_evidence': len(recovery_branches), 'largest_branches': recovery_branches[:8],
        'basis': 'largest current branch tree, not sum of copies or Git history'}
    return large


# Native producer contracts: only this repository's own source is read.
# An Actions success is deliberately not a substitute for these receipts.
NATIVE_CONTRACTS = {
    "quant_superlab": ("research/h119-autonomous-evidence","research_evidence/h119/latest.json","asof_utc",12,("total_evidence_events","new_lab_accepts"),("status",)),
    "early_accumulation_radar": ("research/v18-adaptive-evidence","research_archive/v18/latest.json","asof",6,("total_actual_tests","unique_rules","first_seen_observations","new_tests","new_settlements"),("official_gate",)),
    "bist_scanner": ("fsi-state","latest.json","asof",96,("discovery.cycle","discovery.unique_recipes","price_ever","fundamental_ever"),("status","disclosure_status","authorized_feed","ownership_source.status")),
    "US_SCANNER": ("fsi-state","latest.json","asof",96,("discovery.cycle","discovery.unique_recipes","price_ever","fundamental_ever"),("status","disclosure_status","sec_index_status","ownership_source.status")),
    "tier1_quant_terminal": ("state","engine_status.json","last_cycle",6,("cycles_this_job",),()),
    "federal-incentive-radar": ("data","h083_forward_status.json","generated_utc",96,("watch_candidates","forward_months_closed","cohorts_frozen_this_run"),("last_complete_nyse_session",)),
    "us_f1_bot": ("@default","data/shadow/paired_state.json","last_observed_utc",96,("sessions","control.n","candidate.n"),()),
    "global_capital_radar": ("@default","history/rotation/latest.json","seen_at",36,("continuity.unavailable_count","continuity.stale_reference_count","continuity.alternative_count"),("continuity.status","primary_source_poll.status")),
    "temel_eaverse": ("@default","state/latest.json","metadata.observed_at",12,("metadata.observable_cells","metadata.proven_cells","metadata.fusion_registered","metadata.fusion_settled","fusion_research.decision_count","fusion_research.outcome_count"),()),
    "islem_onerisi_alarmi": ("research/ict-firstseen-ohlcv","observations/ict/source_status.json","captured_utc",36,("record_count","failed_source_count"),()),
    "temel_islem": ("research/forward-evidence","ledger/@utc-day.jsonl","observed_at",2,(),("status",)),
    "eaverse": ("@release","research-state-v1","published_at",6,("research.new_trials","research.new_event_trials","research.total_trials","research.total_event_trials"),()),
}
NATIVE_MAX_BYTES = 16*MIB

def native_field(value, key):
    for part in key.split("."):
        if not isinstance(value,dict):return None
        value=value.get(part)
    return value

def native_read_blob(repo, ref, path):
    endpoint=f"repos/{repo}/contents/{quote(path,safe='/')}?ref={quote(ref,safe='')}"
    meta=api(endpoint)
    size=meta.get("size");pin=meta.get("sha")
    if type(size) is not int or not 0<size<=NATIVE_MAX_BYTES or not isinstance(pin,str) or not re.fullmatch(r"[a-f0-9]{40}",pin):
        raise ValueError("native receipt size or blob identity")
    if meta.get("encoding")=="base64" and meta.get("content"):
        raw=base64.b64decode("".join(meta["content"].split()),validate=True)
    else:
        raw=retry_read(lambda:gh("api",f"repos/{repo}/git/blobs/{pin}",
            "-H","Accept: application/vnd.github.raw+json",binary=True),lambda:None)
    if len(raw)!=size or hashlib.sha1(f"blob {size}\0".encode()+raw).hexdigest()!=pin:
        raise ValueError("native receipt blob mismatch")
    return raw,pin

def native_read_panel(repo):
    import gzip
    tag="research-state-v1"
    release=api(f"repos/{repo}/releases/tags/{tag}")
    pattern=re.compile(r"paper-panel-[0-9]{12}-[0-9]{4}-([a-f0-9]{64})\.json(?:\.gz)?")
    assets=paged(f"repos/{repo}/releases/{release['id']}/assets")
    items=sorted((a for a in assets if a.get("state")=="uploaded" and pattern.fullmatch(a["name"])),key=lambda a:a["name"])
    if not items:raise ValueError("no native panel")
    a=items[-1];size=a["size"];pin=pattern.fullmatch(a["name"])[1]
    if type(size) is not int or not 0<size<=NATIVE_MAX_BYTES:raise ValueError("native panel size")
    with tempfile.TemporaryDirectory() as temp:
        release_download(repo,tag,a["name"],temp)
        raw=(Path(temp)/a["name"]).read_bytes()
    if len(raw)!=size or hashlib.sha256(raw).hexdigest()!=pin:raise ValueError("native panel digest")
    if a["name"].endswith(".gz"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:raw=stream.read(64*MIB+1)
    if len(raw)>64*MIB:raise ValueError("native panel decoded size")
    data=json.loads(raw)
    if data.get("schema")!=1 or not isinstance(data.get("entries"),list):raise ValueError("native panel schema")
    return data,pin

def native_contract_receipt(repo, branch, now):
    name=repo.rsplit("/",1)[-1]
    ref,path,clock,hours,counters,labels=NATIVE_CONTRACTS[name]
    if ref=="@release":
        data,pin=native_read_panel(repo)
    elif "@utc-day" in path:
        # Only UTC today and yesterday. A missing current-day file at midnight
        # is normal; never interpret an absent row as a zero observation count.
        raw=None
        for day in (now.date(),(now-timedelta(days=1)).date()):
            try:raw,pin=native_read_blob(repo,ref,path.replace("@utc-day",day.isoformat()));break
            except subprocess.CalledProcessError as exc:
                if "HTTP 404" not in str(exc.stderr or ""):raise
        if raw is None:raise ValueError("native ledger absent")
        rows=[json.loads(line) for line in raw.splitlines() if line.strip()]
        valid=[x for x in rows if isinstance(x,dict) and isinstance(x.get(clock),str)]
        if not valid:raise ValueError("native ledger timestamp absent")
        data=max(valid,key=lambda x:utc(x[clock]))
        data={**data,"receipt_rows_in_file":len(rows)}
        counters=(*counters,"receipt_rows_in_file")
    else:
        raw,pin=native_read_blob(repo,branch if ref=="@default" else ref,path)
        data=json.loads(raw)
    if not isinstance(data,dict):raise ValueError("native receipt schema")
    stamp=native_field(data,clock)
    if name=="federal-incentive-radar" and data.get("ok") is False:
        stamp=data.get("last_attempt_utc")
    if not isinstance(stamp,str):raise ValueError("native receipt timestamp absent")
    observed=utc(stamp)
    if observed.tzinfo is None or observed>now+timedelta(minutes=5):raise ValueError("native receipt clock")
    age=max(0,(now-observed).total_seconds()/3600)
    counts={k:v for k in counters if type(v:=native_field(data,k)) is int and v>=0}
    statuses={k:v for k in labels if isinstance(v:=native_field(data,k),str) and re.fullmatch(r"[A-Za-z0-9_.:\\-]{1,100}",v)}
    explicit_failure=(data.get("ok") is False or data.get("last_cycle_ok") is False)
    state="SOURCE_REPORTED_FAILURE" if explicit_failure else "STALE_RECEIPT" if age>hours else "FRESH_RECEIPT"
    return {"schema":1,"status":state,"source_ref":ref if ref!="@default" else branch,
        "source_path":path,"receipt_pin":pin,"observed_at":observed.isoformat(),
        "age_hours":round(age,2),"freshness_budget_hours":hours,"source_counts":counts,
        "source_labels":statuses,"source_failure":explicit_failure,
        "research_effectiveness_verified":False,"trade_authorized":False}

def native_evidence_health(repo, branch, previous, now, start):
    name=repo.rsplit("/",1)[-1]
    if name not in NATIVE_CONTRACTS:return None
    old=(previous or {}).get("native_evidence_health",{})
    if time.monotonic()-start>480:
        return {"schema":1,"status":"DEFERRED_TIME_BUDGET","last_verified":old.get("last_verified"),
                "research_effectiveness_verified":False,"trade_authorized":False}
    try:
        row=native_contract_receipt(repo,branch,now)
    except Exception as exc:
        # Transport/permissions/missing evidence are never represented as fresh.
        streak=old.get("unverified_streak",0)
        return {"schema":1,"status":"UNVERIFIED","reason":type(exc).__name__,
                "unverified_streak":min(1000,streak+1) if type(streak) is int and streak>=0 else 1,
                "last_verified":old.get("last_verified"),"research_effectiveness_verified":False,"trade_authorized":False}
    last=old.get("last_verified")
    progress="FIRST_VERIFIED_RECEIPT"
    if isinstance(last,dict):
        progress="UNCHANGED_RECEIPT" if last.get("receipt_pin")==row["receipt_pin"] else "NEW_RECEIPT"
    # A content identity is a receipt identity, never an experiment count.
    scope=[repo,row["source_ref"],row["source_path"]]
    row["receipt_identity"]=hashlib.sha256(json.dumps([*scope,row["receipt_pin"]],separators=(",",":")).encode()).hexdigest()
    prior_scope=(last.get("source_scope") if isinstance(last,dict) else None)
    if prior_scope is None and isinstance(last,dict) and old.get("source_ref") and old.get("source_path"):
        prior_scope=[repo,old["source_ref"],old["source_path"]]
    same_scope=isinstance(last,dict) and prior_scope==scope
    prior_clock=None
    if same_scope:
        try:prior_clock=utc(last["observed_at"])
        except (KeyError,ValueError,TypeError):pass
    row["new_independent_evidence_proven"]=False
    row["cross_repo_trial_count_verified"]=False
    row["receipt_scope"]=scope
    if prior_clock is not None and utc(row["observed_at"])<prior_clock:
        row["publication_progress"]="OLDER_RECEIPT_CLOCK"
        if row["status"]!="SOURCE_REPORTED_FAILURE":
            row["status"]="RECEIPT_CLOCK_REGRESSION"
        row["counter_deltas"]={}
        row["last_verified"]=last
        row["unverified_streak"]=0
        return row
    if prior_clock is not None and utc(row["observed_at"])==prior_clock and last.get("receipt_pin")!=row["receipt_pin"]:
        progress="SAME_CLOCK_REVISED_RECEIPT"
    elif isinstance(last,dict) and prior_scope is not None and not same_scope:
        progress="CHANGED_RECEIPT_SCOPE"
    row["publication_progress"]=progress
    before=last.get("source_counts",{}) if same_scope else {}
    row["counter_deltas"]={k:v-before[k] for k,v in row["source_counts"].items()
                           if type(before.get(k)) is int}
    # A reset, archival compaction or no new market session is not an error.
    # These are descriptive differences, never a proof of profitability.
    row["unverified_streak"]=0
    row["last_verified"]={k:row[k] for k in ("receipt_pin","observed_at","status","source_counts","receipt_identity")}
    row["last_verified"]["source_scope"]=scope
    row["decreased_counters"]=sorted(k for k,v in row["counter_deltas"].items() if v<0)
    row["counter_deltas_are_independent_trials"]=False
    return row


def audit(repo, apply=False, archive=True):
    now = datetime.now(timezone.utc)
    start = time.monotonic()
    report = {"repository": repo, "observed_at": now.isoformat(), "metrics": {},
              "alerts": [], "errors": [], "repaired": [], "archives": [],
              "billing_quota": "unknown: account billing permission required"}
    metrics, alerts, errors = report["metrics"], report["alerts"], report["errors"]
    metadata = api(f"repos/{repo}")
    branch = metadata["default_branch"]
    head = api(f"repos/{repo}/commits/{quote(branch, safe='')}")
    try:
        previous = read_status(repo)
    except Exception as exc:
        previous = None
        errors.append(f"previous status: {type(exc).__name__}")
    metrics["repository_bytes"] = metadata["size"] * 1024
    for label, operation in (
        ("cache", lambda: api(f"repos/{repo}/actions/cache/usage")),
        ("artifacts", lambda: paged(f"repos/{repo}/actions/artifacts", "artifacts")),
        ("workflows", lambda: paged(f"repos/{repo}/actions/workflows", "workflows")),
    ):
        try:
            value = operation()
            if label == "cache":
                metrics["cache_bytes"] = value["active_caches_size_in_bytes"]
                report["cache_inventory"] = cache_inventory(
                    paged(f"repos/{repo}/actions/caches", "actions_caches"), metrics["cache_bytes"])
            elif label == "artifacts":
                active = [a for a in value if not a["expired"]]
                metrics["artifact_bytes"] = sum(a["size_in_bytes"] for a in active)
                metrics["artifact_count"] = len(active)
                active_ids = {a['id'] for a in active}
                report['archives'] = [a for a in (previous or {}).get('archives', [])
                                      if a['id'] in active_ids]
                archived_ids = {a['id'] for a in report['archives']}
                candidates, plan = predictive_archive_plan(active, archived_ids, previous, now)
                report['archive_plan'] = plan
                completed = completed_due = completed_bytes = 0
                if apply and archive:
                    limit = max(archive_batch_limit(candidates, now), min(60, plan['required_today']))
                    for attempts, artifact in enumerate(candidates):
                        if time.monotonic() - start > 300 or attempts >= limit:
                            break
                        if artifact["size_in_bytes"] > 512 * MIB:
                            errors.append(f"artifact {artifact['id']}: exceeds 512 MiB archive worker limit")
                            continue
                        try:
                            receipt = preserve_artifact(repo, artifact, head["sha"])
                        except Exception as exc:
                            errors.append(f"artifact {artifact['id']}: {type(exc).__name__}; not archived")
                            continue
                        report["archives"].append({"id": artifact["id"], "tag": receipt["release_tag"]})
                        completed += 1
                        completed_bytes += artifact['size_in_bytes']
                        if utc(artifact['expires_at']) <= now + timedelta(days=7):
                            completed_due += 1
                plan.update(applied=bool(apply and archive), completed=completed,
                            completed_bytes=completed_bytes,
                            pending_selected_bytes=plan['selected_bytes']-completed_bytes if plan['selected_bytes'] is not None else None,
                            early_archived=completed-completed_due, pending_selected=len(candidates)-completed)
                report["archive_candidates"] = plan['baseline_count']
                report["archive_pending"] = plan['baseline_count'] - completed_due
                if apply and archive and report["archive_pending"]:
                    alerts.append(f"Archive backlog: {report['archive_pending']} near-expiry artifacts remain")
            else:
                report["workflow_repair_receipts"] = []
                report["repaired"] = repair_inactivity(repo, value, apply, errors=errors,
                                                       receipts=report["workflow_repair_receipts"])
                report["workflow_states"] = {w["path"]: w["state"] for w in value}
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}; audit incomplete")
    restore_candidates = []
    release_inventory_complete = True
    try:
        releases = paged(f"repos/{repo}/releases")
        metrics['release_count'] = len(releases)
        metrics['release_asset_bytes'] = 0
        for release in releases:
            assets = paged(f"repos/{repo}/releases/{release['id']}/assets")
            metrics['release_asset_bytes'] += sum(a['size'] for a in assets)
            restore_candidates.extend(archive_pairs(release['tag_name'], assets))
            if len(assets) >= 900:
                alerts.append(f"Release {release['tag_name']}: {len(assets)} assets; split before 1000")
            if release['tag_name'] == 'research-state-v1':
                checkpoints = sorted((a for a in assets if a['name'].startswith('state-')
                                      and a['name'].endswith('.sqlite.gz')), key=lambda a:a['name'])
                if checkpoints:
                    latest = checkpoints[-1]
                    metrics['checkpoint_compressed_bytes'] = latest['size']
                    # This application's checkpoint writer creates a single gzip member,
                    # with a strict 768 MiB original size cap, so ISIZE cannot wrap 4 GiB.
                    if latest['size'] <= 512 * MIB:
                        with tempfile.TemporaryDirectory() as temp:
                            gh('release', 'download', 'research-state-v1', '--repo', repo,
                               '--pattern', latest['name'], '--dir', temp)
                            file = Path(temp) / latest['name']
                            if latest.get('digest') and latest['digest'] != 'sha256:' + sha256(file):
                                raise ValueError('Checkpoint digest mismatch')
                            with file.open('rb') as stream:
                                if stream.read(2) != b'\x1f\x8b': raise ValueError('Invalid gzip checkpoint')
                                stream.seek(-4, 2)
                                metrics['checkpoint_uncompressed_bytes'] = int.from_bytes(stream.read(4), 'little')
                    else:
                        alerts.append('Checkpoint compressed size exceeds bounded audit download; inspect ledger')
    except Exception as exc:
        errors.append(f"release capacity: {type(exc).__name__}")
        release_inventory_complete = False
        # A failed enumeration is not a measurement of total release storage.
        metrics.pop('release_asset_bytes', None)
    report['release_inventory_status'] = 'MEASURED' if release_inventory_complete else 'INCOMPLETE'
    if apply and archive and release_inventory_complete:
        report["archive_restore"] = restore_sample(repo, restore_candidates, previous, now, start, errors)
    else:
        report["archive_restore"] = {**(previous or {}).get("archive_restore", {}),
                                     "status": "DEFERRED_INCOMPLETE" if not release_inventory_complete else "NOT_REQUESTED"}
    limits = {"repository_bytes": 700 * MIB, "artifact_bytes": 400 * MIB, "cache_bytes": 8 * GIB,
              'checkpoint_uncompressed_bytes': 576 * MIB}
    report["operational_warning_budgets"] = limits

    # Inspect every branch's tree without checking out or downloading data/history.
    try:
        large = scan_branch_trees(repo, previous, report, errors)
        backups = {}
        for item in large:
            if apply and item['bytes'] <= 100 * MIB:
                if item['sha'] not in backups and len(backups) < 4 and time.monotonic() - start < 600:
                    backups[item['sha']] = preserve_git_blob(repo, item, head['sha'])
                if item['sha'] in backups:
                    item['backup_verified'] = True
                    item['backup_tag'] = backups[item['sha']]['release_tag']
        report['large_files'] = large
        report['large_file_warning_bytes'] = 50 * MIB
        alerts.extend(large_file_alerts(large, previous, now))
    except Exception as exc:
        errors.append(f"branch trees: {type(exc).__name__}")
    recovery = report.get("recovery_tree_capacity", {})
    if recovery.get("status") == "MEASURED":
        metrics["recovery_store_largest_tree_bytes"] = recovery["max_branch_bytes"]
        metrics["recovery_store_max_file_bytes"] = recovery["max_file_bytes"]
        limits.update(recovery_store_largest_tree_bytes=64*MIB,recovery_store_max_file_bytes=16*MIB)
    native=native_evidence_health(repo,branch,previous,now,start)
    if native is not None:
        report["native_evidence_health"]=native
        if native["status"] in ("SOURCE_REPORTED_FAILURE","STALE_RECEIPT","RECEIPT_CLOCK_REGRESSION") or native.get("unverified_streak",0)>=2:
            alerts.append("Native research receipt: "+native["status"])
    report["capacity_history"] = capacity_forecast(metrics, limits, previous, now)
    alerts.extend(threshold_alerts(metrics, limits, previous, now))
    report["preventive_capacity"]=preventive_capacity_plan(report["capacity_history"])
    for key,row in report["preventive_capacity"]["items"].items():
        alerts.append(f"{key}: {row['priority']} (measured multi-day scenario)")
    last_commit = utc(head["commit"]["committer"]["date"])
    report["default_branch_commit_age_days"] = max(0, (now - last_commit).days)
    if not metadata["private"] and (now - last_commit).days >= 30:
        if apply:
            try:
                put_file(repo, branch, ".github/guardian-heartbeat.txt", now.isoformat() + "\n",
                         "ops: maintain scheduled research activity")
                report["heartbeat_updated"] = True
            except Exception as exc:
                errors.append(f"heartbeat: {type(exc).__name__}")
        else:
            alerts.append("Default branch inactive >=30 days; heartbeat due")
    report["status"] = "incomplete" if errors else "attention" if alerts else "ok"
    if apply:
        try:
            save_status(repo, head["sha"], report)
        except Exception as exc:
            errors.append(f"status persistence: {type(exc).__name__}")
            report["status"] = "incomplete"
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=os.getenv("GITHUB_REPOSITORY"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--no-archive", action="store_true")
    args = parser.parse_args()
    if not args.repo:
        parser.error("--repo or GITHUB_REPOSITORY is required")
    report = audit(args.repo, args.apply, not args.no_archive)
    output = json.dumps(report, indent=2)
    print(output)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            stream.write("## Repository capacity\n```json\n" + output + "\n```\n")
    for alert in report["alerts"] + report["errors"]:
        print("::warning::" + alert)
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
