"""First-seen, no-order forward observation for the isolated native event grid.

The catalog and stress results are descriptive. A normal-cost-positive holdout
must also pass the existing Alpha Discovery sample, calendar, uncertainty and
multiplicity gates. The stress result is saved but does not veto observation.
"""
from __future__ import annotations

import hashlib
import json
from math import isfinite

import pandas as pd

from . import alpha_discovery as alpha
from . import native_event_grid as grid

SCHEMA = "federal_native_grid_first_seen_v1"
EARLY_SCHEMA = "federal_native_grid_early_observation_v1"
EARLY_POLICY = {"max_candidates": 6, "max_per_family": 1, "days_open_for_new_events": 90,
                "min_distinct_tickers": 3, "min_distinct_entry_sessions": 3,
                "max_observations": 240, "max_new_per_run": 12}
MAX_OBSERVATIONS = 2400
MAX_NEW_PER_RUN = 64
NOTE = "Research close marks only; no PAPER/LIVE approval or orders."
GATE = {"min_dev": alpha.MIN_DEV, "min_holdout": alpha.MIN_HOLDOUT,
        "min_months": alpha.MIN_HOLDOUT_MONTHS, "max_fdr_q": .05}


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _stat(values):
    return sum(values) / len(values) if values else None


def horizon_efficiency(values, horizon):
    """Fixed-horizon event mark per planned session, not portfolio return."""
    return _stat(values)/horizon if values and horizon>0 else None


def admit(evidence, q):
    """Report each blocker; stress return never participates in admission."""
    failures = []
    for key, threshold in (("development", GATE["min_dev"]),
                           ("holdout", GATE["min_holdout"]), ("months", GATE["min_months"])):
        if evidence[key] < threshold:
            failures.append("INSUFFICIENT_" + key.upper())
    for key in ("net_1x", "excess_1x", "bootstrap_lower_1x"):
        val = evidence[key]
        if val is None or not isfinite(val) or val <= 0:
            failures.append("NONPOSITIVE_OR_UNVERIFIED_" + key.upper())
    if not isfinite(q) or q > GATE["max_fdr_q"]:
        failures.append("FDR_NOT_VERIFIED")
    return failures


def evaluate(events, prices):
    """Evaluate the same fixed grid, nonoverlap and dates; report real 1×/2× holdout evidence."""
    batches = {f: [] for f in grid.FAMILIES}
    for event in grid.unique_events(events):
        if event["family"] in batches and (result := grid.signal_features(event, prices)) is not None:
            batches[event["family"]].append((event, result))
    rows = []
    for family, n, mode, horizon, direction in grid.RULES:
        held, development, holdout, tickers = {}, 0, [], set()
        for e, (features, marks) in batches[family]:
            if grid.qualifies(features.get(n, {}), mode) is not True or horizon not in marks:
                continue
            entry, exit_, raw, bench = marks[horizon]
            if e["ticker"] in held and entry <= held[e["ticker"]]:
                continue
            held[e["ticker"]] = exit_
            if exit_ < alpha.SPLIT:
                development += 1
            if entry >= alpha.HOLDOUT_START:
                one, two = grid.COSTS
                tickers.add(e["ticker"])
                holdout.append((entry, direction * raw - one,
                                direction * (raw - bench) - one,
                                direction * raw - two, direction * (raw - bench) - two))
        months = len({row[0].to_period("M") for row in holdout})
        lower, p = None, 1.
        if len(holdout) >= GATE["min_holdout"] and months >= GATE["min_months"]:
            frame = pd.DataFrame([(row[0], row[2]) for row in holdout],
                                 columns=["entry_date", "net_excess_vs_spy"])
            v, p = alpha._month_bootstrap(frame)
            lower = v if isfinite(v) else None
        rows.append({"rule": [family, n, mode, horizon, direction], "development": development,
                     "holdout": len(holdout), "months": months,
                     "exact_entry_sessions": len({row[0] for row in holdout}),
                     "distinct_tickers_not_independent_issuers": len(tickers),
                     "net_1x_per_planned_session": horizon_efficiency([x[1] for x in holdout],horizon),
                     "excess_1x_per_planned_session": horizon_efficiency([x[2] for x in holdout],horizon),
                     "net_1x": _stat([x[1] for x in holdout]),
                     "excess_1x": _stat([x[2] for x in holdout]), "net_2x": _stat([x[3] for x in holdout]),
                     "excess_2x": _stat([x[4] for x in holdout]), "bootstrap_lower_1x": lower, "_p": p})
    for row, q in zip(rows, alpha._bh([row["_p"] for row in rows])):
        del row["_p"]
        row["fdr_q"] = q
        row["blocked_by"] = admit(row, q)
    return rows


def _mark(prices, ticker, day):
    vals = []
    for name in (ticker, "SPY"):
        series = prices.get(name)
        if series is None or day not in series.index:
            return None
        v = float(series.loc[day])
        if not isfinite(v) or v <= 0:
            return None
        vals.append(v)
    return vals


def _early_selection(evidence, candidates, strict_rules):
    # Minimum spread is an anti-duplication entry screen, not proof of precision
    # or independence. Never pick the highest retrospective return among peers.
    occupied = {x["admission"]["rule"][0] for x in candidates.values()}
    free = EARLY_POLICY["max_candidates"] - len(candidates)
    chosen = []
    usable = [r for r in evidence if r["blocked_by"]
              and tuple(r["rule"]) not in strict_rules
              and r.get("exact_entry_sessions", 0) >= EARLY_POLICY["min_distinct_entry_sessions"]
              and r.get("distinct_tickers_not_independent_issuers", 0) >= EARLY_POLICY["min_distinct_tickers"]
              and all(r.get(k) is not None and isfinite(r[k]) and r[k] > 0
                      for k in ("net_1x", "excess_1x"))]
    for row in sorted(usable, key=lambda x: (-x["exact_entry_sessions"],
                                              -x["distinct_tickers_not_independent_issuers"],
                                              tuple(x["rule"]))):
        family = row["rule"][0]
        if len(chosen) >= free:
            break
        if family in occupied:
            continue
        occupied.add(family)
        chosen.append(row)
    return chosen


def advance(state, evidence, events, prices, *, observed_utc, source_commit, calendar=None,
            early=False, strict_rules=()):
    """Freeze a protocol at first admission; mark only exact later NYSE closes."""
    observed = pd.Timestamp(observed_utc)
    if observed.tzinfo is None or not source_commit:
        raise ValueError("A timezone-aware actual observation and source commit are required")
    observed = observed.tz_convert("UTC")
    now = observed.isoformat()
    schema = EARLY_SCHEMA if early else SCHEMA
    strict_rules = set(strict_rules)
    if not state:
        state = {"schema": schema, "candidates": {}, "observations": {},
                 "paper_approved": False, "live_allowed": False, "orders_allowed": False}
    if (state["schema"] != schema or any(state.get(k) is not False for k in
            ("paper_approved", "live_allowed", "orders_allowed"))):
        raise ValueError("Wrong or unsafe grid state schema")
    candidates, observations = state["candidates"], state["observations"]
    if any(pd.Timestamp(x["observed_utc"]) > observed for x in
           list(candidates.values()) + list(observations.values())):
        raise ValueError("Observation clock moved backward")
    rows = (_early_selection(evidence, candidates, strict_rules) if early
            else (row for row in evidence if not row["blocked_by"]))
    for row in rows:
        key = _key(schema, *row["rule"])
        candidates.setdefault(key, {"observed_utc": now, "source_commit": source_commit,
                                    "admission": row, "costs": list(grid.COSTS)})
    max_candidates = EARLY_POLICY["max_candidates"] if early else len(grid.RULES)
    max_observations = EARLY_POLICY["max_observations"] if early else MAX_OBSERVATIONS
    max_new = EARLY_POLICY["max_new_per_run"] if early else MAX_NEW_PER_RUN
    if len(candidates) > max_candidates or len(observations) > max_observations:
        raise ValueError("Grid state exceeded observation budget")
    if not candidates:
        return state
    if calendar is None:
        import pandas_market_calendars as mcal
        calendar = mcal.get_calendar("NYSE")
    today = observed.tz_convert("America/New_York").tz_localize(None).normalize()
    oldest = min([today] + [pd.Timestamp(x["entry_session"]) for x in observations.values()
                            if "settlement" not in x])
    slots = calendar.schedule(start_date=oldest - pd.Timedelta(days=10),
                              end_date=today + pd.Timedelta(days=120))
    completed = set(slots.index[slots.market_close.lt(observed)])
    for item in observations.values():
        for key in ("entry", "settlement"):
            if key in item or (key == "settlement" and "entry" not in item):
                continue
            day = pd.Timestamp(item["entry_session" if key == "entry" else "exit_session"])
            if day not in completed or (mark := _mark(prices, item["ticker"], day)) is None:
                continue
            item[key] = {"observed_utc": now, "source_commit": source_commit, "prices": mark}
            if key == "settlement":
                p, spy = item["entry"]["prices"]
                raw, bench = mark[0] / p - 1, mark[1] / spy - 1
                side = item["direction"]
                costs = candidates[item["candidate"]]["costs"]
                item[key]["net_after_cost"] = [side * raw - c for c in costs]
                item[key]["net_excess"] = [side * (raw - bench) - c for c in costs]
    future = slots.index[slots.market_close.gt(observed)]
    if not len(future) or not completed:
        return state
    max_completed = max(completed)
    prices_asof = {ticker: series.loc[:max_completed] for ticker, series in prices.items()}
    new_count = 0
    busy = {(x["candidate"], x["ticker"]): pd.Timestamp(x["exit_session"])
            for x in observations.values() if pd.Timestamp(x["exit_session"]) >= future[0]}
    already_observed={(x["candidate"],x["ticker"],x["event_id"]) for x in observations.values()}
    for event in grid.unique_events(events):
        if not event["event_id"] or event["known"] > observed:
            continue
        features = grid.signal_features(event, prices_asof, include_marks=False)
        if features is None:
            continue
        values, _ = features
        for key, candidate in sorted(candidates.items()):
            if len(observations) >= max_observations or new_count >= max_new:
                return state
            rule = candidate["admission"]["rule"]
            if early and (tuple(rule) in strict_rules or
                          observed > pd.Timestamp(candidate["observed_utc"]) + pd.Timedelta(
                              days=EARLY_POLICY["days_open_for_new_events"])):
                continue  # Keep old marks but do not add duplicate or expired observations.
            family, n, mode, horizon, direction = rule
            if (event["family"] != family or event["known"] <= pd.Timestamp(candidate["observed_utc"])
                    or (key, event["ticker"]) in busy or len(future) <= horizon
                    or grid.qualifies(values.get(n, {}), mode) is not True):
                continue
            oid = _key(key, event["source"], event["event_id"], event["ticker"])
            event_key=(key,event["ticker"],event["event_id"])
            if oid in observations or event_key in already_observed:
                continue
            start, end = future[0], future[horizon]
            observations[oid] = {"candidate": key, "event_id": event["event_id"], "ticker": event["ticker"],
                                 "source": event["source"], "source_known_utc": event["known"].isoformat(),
                                 "observed_utc": now, "source_commit": source_commit, "direction": direction,
                                 "entry_session": str(start.date()), "exit_session": str(end.date())}
            already_observed.add(event_key)
            busy[key, event["ticker"]] = end
            new_count += 1
    return state
