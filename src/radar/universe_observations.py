"""Compact observed-directory ledger. Observation date is NOT effective membership.

SEC-generated mapping data may be reused; other sources are digest/count only
unless a separate permission is established. Never extrapolate missing days.
"""
import hashlib
import json
from datetime import date

MAX_OBSERVATIONS = 10000
MAX_SYMBOLS = 30000

def fingerprint(values):
    return hashlib.sha256(json.dumps(sorted(values),separators=(",",":"),ensure_ascii=True).encode()).hexdigest()

def record(state, day, values, *, retain=False):
    """Append one successful observation per day; no backfill or overwrite."""
    date.fromisoformat(day)
    values=set(values)
    if not values or len(values)>MAX_SYMBOLS or any(not isinstance(x,str) or not x or len(x)>160 for x in values):
        raise ValueError("invalid observed directory")
    rows=state.setdefault("observations",[])
    digest=fingerprint(values)
    if rows and day<=rows[-1]["day"]:
        if day==rows[-1]["day"] and digest==rows[-1]["sha256"]:
            return "ALREADY_OBSERVED"
        return "OBSERVATION_ORDER_OR_REVISION_UNVERIFIED"
    if len(rows)>=MAX_OBSERVATIONS:
        return "ARCHIVE_CAP_REQUIRES_ROLLOVER"
    row={"day":day,"count":len(values),"sha256":digest}
    if retain:
        if rows and "last_values" not in state:
            return "RETENTION_MODE_CHANGED_REQUIRES_NEW_LEDGER"
        old=set(state.get("last_values",[]))
        if rows and fingerprint(old)!=rows[-1]["sha256"]:
            raise ValueError("previous observed directory digest mismatch")
        row.update(added=sorted(values-old),removed=sorted(old-values))
        state["last_values"]=sorted(values)
    rows.append(row)
    return "OBSERVED_ONLY"

def at(state, day):
    """Exact observed date only; hash-only sources cannot be reconstructed."""
    values=set()
    for row in state.get("observations",[]):
        if row["day"]>day:
            break
        if "added" not in row:
            return None
        add,remove=set(row["added"]),set(row["removed"])
        if add&values or not remove<=values or add&remove:
            raise ValueError("invalid observation delta")
        values=(values-remove)|add
        if len(values)!=row["count"] or fingerprint(values)!=row["sha256"]:
            raise ValueError("observation digest mismatch")
        if row["day"]==day:
            return sorted(values)
    return None

def health(state):
    rows=state.get("observations",[])
    return {"observed_days":len(rows),"first_observed":rows[0]["day"] if rows else None,
            "last_observed":rows[-1]["day"] if rows else None,"exact_index_membership_verified":False,
            "historical_listing_complete":False,"retained_symbol_deltas":bool(rows and "added" in rows[0])}
