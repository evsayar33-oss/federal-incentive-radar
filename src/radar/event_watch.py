"""H083-derived *research watchlist*, not event alpha, a trade plan, or a broker signal.

The H083 results were retrospective and did not beat SPY statistically. This
module only evaluates predeclared low-beta and ATR-compression monthly screens
on listed tickers that have a Radar event. It never edits the proven-evidence
registry and does not authorize orders.

Feature close is strictly BEFORE the hypothetical next open. All ranks are
marked WATCH_ONLY_UNVALIDATED, including source first-seen (forward-only) rows.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import store
from .settings import store_dir

log = logging.getLogger("radar.event_watch")
RULES = ("monthly_low_beta", "monthly_vol_squeeze")
MAX_TICKERS = 180
CANDIDATE_COLS = [
    "rule", "rank", "ticker", "score", "status", "validated_alpha", "decision",
    "signal_frequency", "feature_asof", "generated_at_utc", "market_regime",
    "beta126", "mom63", "dollar_volume20", "atr14_ratio", "atr126_p20",
    "trend50", "trend200", "event_id", "event_family", "category",
    "event_date", "source", "source_url", "timestamp_quality", "evidence_scope",
    "midas_buy_usd", "midas_sell_usd", "midas_roundtrip_usd",
]
EXCLUSION_COLS = ["ticker", "reason", "detail"]
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,11}$")
QUALITIES = {"exact_utc", "date_only", "first_seen_utc"}


def eligible_events(feed: pd.DataFrame, now_utc: datetime) -> pd.DataFrame:
    """Reject source action-date proxies and future/unobserved timestamps.

    first_seen_utc is prospective ONLY. It is never historical source evidence.
    """
    if feed is None or feed.empty:
        return pd.DataFrame()
    required = {"ticker", "timestamp_quality", "event_date", "event_id", "known_at"}
    if not required.issubset(feed.columns):
        raise ValueError("Watch feed missing " + str(sorted(required - set(feed.columns))))
    now = pd.Timestamp(now_utc)
    if now.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    now = now.tz_convert("UTC")
    work = feed.copy()
    work["ticker"] = work["ticker"].fillna("").astype(str).str.strip().str.upper()
    work["timestamp_quality"] = work["timestamp_quality"].fillna("").astype(str).str.lower().str.strip()
    work["event_date"] = pd.to_datetime(work["event_date"], errors="coerce").dt.normalize()
    current_date = now.tz_convert("America/New_York").tz_localize(None).normalize()
    work = work.loc[
        work["timestamp_quality"].isin(QUALITIES)
        & work["ticker"].map(lambda t: bool(TICKER_RE.fullmatch(t)))
        & work["event_date"].notna() & work["event_date"].le(current_date)
    ].copy()
    if work.empty:
        return work
    known = pd.to_datetime(work["known_at"], errors="coerce", utc=True, format="mixed")
    # Never promote a date proxy; date_only is an explicitly known event date.
    explicit = work["timestamp_quality"].isin({"exact_utc", "first_seen_utc"})
    has_zone = work["known_at"].astype(str).str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$", regex=True, na=False)
    work = work.loc[(~explicit) | (has_zone & known.notna() & known.le(now))].copy()
    work["evidence_scope"] = np.where(
        work["timestamp_quality"].eq("first_seen_utc"), "FORWARD_ONLY", "SOURCE_DATED"
    )
    work["_known_sort"] = pd.to_datetime(work["known_at"], errors="coerce", utc=True, format="mixed")
    work["_known_sort"] = work["_known_sort"].fillna(
        work["event_date"].dt.tz_localize("UTC") + pd.Timedelta(hours=23, minutes=59)
    )
    return work.sort_values(["event_date", "_known_sort", "event_id"]).drop_duplicates(
        "ticker", keep="last"
    ).reset_index(drop=True)


def _regular_bars(frame: pd.DataFrame) -> pd.DataFrame:
    required = {"Open", "High", "Low", "Close", "Volume"}
    if frame is None or frame.empty or not required.issubset(frame.columns):
        return pd.DataFrame(columns=sorted(required))
    out = frame[list(("Open", "High", "Low", "Close", "Volume"))].copy()
    out.index = pd.DatetimeIndex(out.index)
    if out.index.tz is not None:
        out.index = out.index.tz_convert(None)
    out.index = out.index.normalize()
    out = out.loc[~out.index.duplicated(keep="last")].sort_index()
    for name in required:
        out[name] = pd.to_numeric(out[name], errors="coerce")
    return out


LAST_PRICE_REPORT: dict = {}


def completed_nyse_session(now_utc: datetime, *, current_only: bool = False):
    """Use the actual NYSE close (including early closes), plus publication buffer."""
    import pandas_market_calendars as mcal
    now = pd.Timestamp(now_utc).tz_convert("UTC")
    today = now.tz_convert("America/New_York").date()
    schedule = mcal.get_calendar("NYSE").schedule(
        start_date=today - pd.Timedelta(days=10), end_date=today)
    complete = schedule.loc[schedule.market_close + pd.Timedelta(minutes=45) <= now]
    if complete.empty or (current_only and complete.index[-1].date() != today):
        return None
    return pd.Timestamp(complete.index[-1]).normalize()


def download_daily_bars(tickers: list[str], period: str = "3y", *,
                        asof: pd.Timestamp | None = None) -> dict[str, pd.DataFrame]:
    """Persist only retry metadata; each recovered series is freshly downloaded."""
    from .price_resilience import download_bars, MAX_INDEPENDENT_SYMBOLS
    global LAST_PRICE_REPORT
    LAST_PRICE_REPORT = {}
    date = str(pd.Timestamp(asof).date()) if asof is not None else None
    try:
        state = store.load_json("h083_price_recovery_state") if date else {}
    except (OSError, ValueError, TypeError):
        state = {}
    if not isinstance(state, dict) or state.get("session") != date:
        state = {}
    round_number = state.get("round", 0)
    if type(round_number) is not int or not 0 <= round_number <= 10000:
        round_number = 0
    previous = state.get("independent_recovered", [])
    if not isinstance(previous, list):
        previous = []
    valid_tickers = set(tickers)
    previous = list(dict.fromkeys(t for t in previous if isinstance(t, str) and t in valid_tickers and t != "SPY"))
    attempted = state.get("independent_attempted", [])
    if not isinstance(attempted,list):
        attempted = []
    attempted = {t for t in attempted if isinstance(t,str) and t in tickers}
    bars, report = download_bars(tickers, period, required_asof=asof,
        recovery_round=round_number, previous_independent_recovered=tuple(previous),
        previous_independent_attempted=tuple(sorted(attempted)),
        max_independent=MAX_INDEPENDENT_SYMBOLS)
    LAST_PRICE_REPORT = report
    if date:
        store.save_json("h083_price_recovery_state", {"session": date,
            "round": (round_number+1)%10001,
            # Keep same-session priority hints even if an intervening attempt
            # returns only SPY. These are tickers, never reused price series.
            "independent_recovered": list(dict.fromkeys(
                [t for t in report["independent_recovered_symbols"] if t in valid_tickers and t != "SPY"] + previous)),
            "independent_attempted": sorted(attempted | set(report.get("independent_attempted_symbols",[])))})
    return bars


def watch_failure(reason, eligible, now, asof):
    """Complete fail-closed envelope for H122, even without a benchmark."""
    return {
        "ok": False, "watch_only": True, "validated_alpha": False,
        "reason": reason, "feature_asof": str(pd.Timestamp(asof).date()) if asof is not None else "",
        "generated_at_utc": pd.Timestamp(now).isoformat(),
        "eligible_tickers": len(eligible), "priced_tickers": 0, "liquid_tickers": 0,
        "excluded_tickers": len(eligible), "candidates": 0,
        "data_coverage_pct": 0.0, "data_coverage_ok": False,
        "decision": "WATCH_ONLY_NO_TRADE", "by_rule": {r: 0 for r in RULES},
        "source_first_seen_forward_only": int(eligible["timestamp_quality"].eq("first_seen_utc").sum()) if len(eligible) else 0,
        "exclusion_reasons": {reason: len(eligible)}, "exclusion_detail_reasons": {reason: len(eligible)},
    }


def features_asof(stock: pd.DataFrame, spy: pd.DataFrame, asof: pd.Timestamp) -> dict | None:
    """H083 feature definitions evaluated at a COMPLETED close only."""
    benchmark = _regular_bars(spy)
    p = _regular_bars(stock)
    calendar = benchmark.index[benchmark.index <= pd.Timestamp(asof).normalize()]
    if len(calendar) < 215:
        return None
    p = p.reindex(calendar)
    benchmark = benchmark.reindex(calendar)
    if p["Close"].tail(200).notna().sum() < 200:
        return None
    close, b = p["Close"], benchmark["Close"]
    volume = p["Volume"]
    if pd.isna(close.iloc[-1]) or pd.isna(volume.iloc[-1]) or volume.iloc[-1] <= 0:
        return None
    a_ret = close.pct_change(fill_method=None)
    b_ret = b.pct_change(fill_method=None)
    covariance = a_ret.rolling(126, min_periods=80).cov(b_ret).iloc[-1]
    variance = b_ret.rolling(126, min_periods=80).var().iloc[-1]
    beta = covariance / variance if pd.notna(variance) and variance > 0 else np.nan
    liquidity = (close * volume).rolling(20, min_periods=20).mean().iloc[-1]
    mom63 = close.iloc[-1] / close.iloc[-64] - 1 if pd.notna(close.iloc[-64]) and close.iloc[-64] > 0 else np.nan
    trend50 = bool(close.iloc[-1] > close.rolling(50, min_periods=50).mean().iloc[-1])
    trend200 = bool(close.iloc[-1] > close.rolling(200, min_periods=200).mean().iloc[-1])
    prev_close = close.shift(1)
    true_range = pd.concat(
        [(p.High - p.Low).abs(), (p.High - prev_close).abs(), (p.Low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    atr_ratio = true_range.rolling(14, min_periods=14).mean() / close
    atr = atr_ratio.iloc[-1]
    atr20 = atr_ratio.rolling(126, min_periods=80).quantile(0.2).iloc[-1]
    if not all(np.isfinite(x) for x in (beta, liquidity, mom63, atr, atr20)):
        return None
    market_ma = b.rolling(200, min_periods=200).mean().iloc[-1]
    risk_on = bool(pd.notna(market_ma) and b.iloc[-1] > market_ma)
    return {
        "beta126": float(beta) if pd.notna(beta) else np.nan,
        "mom63": float(mom63) if pd.notna(mom63) else np.nan,
        "dollar_volume20": float(liquidity) if pd.notna(liquidity) else np.nan,
        "atr14_ratio": float(atr) if pd.notna(atr) else np.nan,
        "atr126_p20": float(atr20) if pd.notna(atr20) else np.nan,
        "trend50": trend50, "trend200": trend200,
        "market_regime": "RISK_ON" if risk_on else "RISK_OFF",
        "feature_asof": str(calendar[-1].date()),
    }


def missing_feature_detail(stock: pd.DataFrame, spy: pd.DataFrame,
                           asof: pd.Timestamp) -> str:
    """Explain a missing feature without relaxing any qualification threshold."""
    p = _regular_bars(stock)
    benchmark = _regular_bars(spy)
    calendar = benchmark.index[benchmark.index <= pd.Timestamp(asof).normalize()]
    if p.empty:
        return "NO_VALID_OHLCV"
    if len(calendar) < 215:
        return "INSUFFICIENT_BENCHMARK_HISTORY"
    p = p.reindex(calendar)
    if pd.isna(p.Close.iloc[-1]):
        return "MISSING_ASOF_CLOSE"
    if pd.isna(p.Volume.iloc[-1]) or p.Volume.iloc[-1] <= 0:
        return "MISSING_ASOF_VOLUME"
    if p.Close.tail(200).notna().sum() < 200:
        return "INSUFFICIENT_200_SESSION_TREND"
    return "NONFINITE_MOMENTUM_BETA_OR_ATR"


def evaluate_watch(
    feed: pd.DataFrame, bars: dict[str, pd.DataFrame], now_utc: datetime,
    *, max_slots: int = 5, asof: pd.Timestamp | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Return two ranked, NON-TRADE watchlists with missing-data audit."""
    eligible = eligible_events(feed, now_utc)
    empty = pd.DataFrame(columns=CANDIDATE_COLS)
    excluded = []
    complete_cutoff = pd.Timestamp(asof).normalize() if asof is not None else completed_nyse_session(now_utc)
    def unavailable(reason):
        return empty, pd.DataFrame([{"ticker": "SPY", "reason": reason}], columns=EXCLUSION_COLS), watch_failure(reason, eligible, now_utc, complete_cutoff)
    if complete_cutoff is None:
        return unavailable("NO_COMPLETED_NYSE_SESSION")
    if "SPY" not in bars or bars["SPY"] is None or bars["SPY"].empty:
        return unavailable("NO_BENCHMARK")
    benchmark = _regular_bars(bars["SPY"])
    valid_sessions = benchmark.index[benchmark.index <= complete_cutoff]
    if complete_cutoff not in valid_sessions or not np.isfinite(benchmark.loc[complete_cutoff,"Close"]) or benchmark.loc[complete_cutoff,"Close"] <= 0 or not np.isfinite(benchmark.loc[complete_cutoff,"Volume"]) or benchmark.loc[complete_cutoff,"Volume"] <= 0:
        return unavailable("MISSING_REQUIRED_BENCHMARK_SESSION")
    if len(valid_sessions) < 215:
        return unavailable("INSUFFICIENT_BENCHMARK_HISTORY")
    feature_at = complete_cutoff
    qualified = {rule: [] for rule in RULES}
    feature_covered = 0
    liquid_count = 0
    for row in eligible.to_dict("records"):
        ticker = str(row["ticker"])
        if ticker not in bars:
            excluded.append({"ticker": ticker, "reason": "PRICE_MISSING", "detail": "NO_PROVIDER_SERIES"})
            continue
        feature = features_asof(bars[ticker], benchmark, feature_at)
        if feature is None:
            excluded.append({"ticker": ticker, "reason": "FEATURE_HISTORY_OR_LAST_PRICE_MISSING",
                             "detail": missing_feature_detail(bars[ticker], benchmark, feature_at)})
            continue
        feature_covered += 1
        liquid = np.isfinite(feature["dollar_volume20"]) and feature["dollar_volume20"] >= 5_000_000
        if not liquid:
            excluded.append({"ticker": ticker, "reason": "NOT_LIQUID_5M",
                             "detail": "DOLLAR_VOLUME_20D_BELOW_5M"})
            continue
        liquid_count += 1
        common = {
            **feature,
            "ticker": ticker, "event_id": str(row.get("event_id", "")),
            "event_family": str(row.get("event_family", "")),
            "category": str(row.get("category", "")),
            "event_date": str(row["event_date"].date()),
            "source": str(row.get("source", "")),
            "source_url": str(row.get("url", "")),
            "timestamp_quality": str(row["timestamp_quality"]),
            "evidence_scope": str(row["evidence_scope"]),
            "status": "WATCH_ONLY_UNVALIDATED",
            "validated_alpha": False,
            "decision": "NO_TRADE_AUTHORIZATION",
            "signal_frequency": "MONTHLY_ROTATION_RESEARCH",
            "generated_at_utc": pd.Timestamp(now_utc).isoformat(),
            "midas_buy_usd": 1.50, "midas_sell_usd": 1.50, "midas_roundtrip_usd": 3.0,
        }
        beta, momentum = feature["beta126"], feature["mom63"]
        if feature["trend200"] and np.isfinite(beta) and 0 <= beta <= 1 and np.isfinite(momentum) and momentum > 0:
            qualified["monthly_low_beta"].append({"rule": "monthly_low_beta", "score": 1.0 - beta, **common})
        if feature["trend50"] and np.isfinite(momentum) and np.isfinite(feature["atr14_ratio"]) and np.isfinite(feature["atr126_p20"]) and feature["atr14_ratio"] < feature["atr126_p20"]:
            qualified["monthly_vol_squeeze"].append({"rule": "monthly_vol_squeeze", "score": momentum, **common})
    picks = []
    for rule in RULES:
        ordered = sorted(qualified[rule], key=lambda r: (-r["score"], r["ticker"]))
        for rank, row in enumerate(ordered[:max_slots], 1):
            picks.append({"rank": rank, **row})
    result = pd.DataFrame(picks, columns=CANDIDATE_COLS)
    audit = pd.DataFrame(excluded, columns=EXCLUSION_COLS)
    status = {
        "ok": True, "watch_only": True, "validated_alpha": False,
        "feature_asof": str(feature_at.date()),
        "generated_at_utc": pd.Timestamp(now_utc).isoformat(),
        "eligible_tickers": len(eligible),
        "priced_tickers": feature_covered,
        "liquid_tickers": liquid_count,
        "excluded_tickers": len(audit), "candidates": len(result),
        "exclusion_reasons": {str(k): int(v) for k, v in audit.reason.value_counts().items()},
        "exclusion_detail_reasons": {str(k): int(v) for k, v in audit.detail.value_counts().items()},
        # Liquidity is a strategy eligibility filter, not a price feed outage.
        "data_coverage_pct": round(feature_covered / len(eligible), 4) if len(eligible) else 1.0,
        "data_coverage_ok": bool(len(eligible) == 0 or feature_covered / len(eligible) >= 0.8),
        "decision": "WATCH_ONLY_NO_TRADE",
        "by_rule": {rule: int((result.rule == rule).sum()) for rule in RULES},
        "source_first_seen_forward_only": int(eligible["timestamp_quality"].eq("first_seen_utc").sum()) if len(eligible) else 0,
        "logic_source": "H083 monthly_low_beta and monthly_vol_squeeze",
        "risk_note": "Historically profitable samples did not establish statistically significant SPY-relative alpha",
    }
    if not status["data_coverage_ok"]:
        status["ok"] = False
        status["reason"] = "INSUFFICIENT_PRICE_COVERAGE"
        # Fail closed: never publish candidates from a materially incomplete sample.
        result = empty
        status["candidates"] = 0
        status["by_rule"] = {rule: 0 for rule in RULES}
    return result, audit, status


def run() -> int:
    """After-close job; publishes an empty table if unavailable, never stale signals."""
    now = datetime.now(timezone.utc)
    et = now.astimezone(ZoneInfo("America/New_York"))
    # Do not overwrite a valid daily snapshot before today's official close
    # and publication buffer, or when the exchange is closed.
    target = completed_nyse_session(now, current_only=True)
    if target is None:
        print("[event-watch] no finalized current NYSE session; no update")
        return 0
    capped = pd.DataFrame()
    try:
        feed_path = store_dir() / "event_trade_feed.csv"
        if not feed_path.exists():
            raise FileNotFoundError(f"Event feed missing: {feed_path}")
        feed = pd.read_csv(feed_path, low_memory=False)
        eligible = eligible_events(feed, now)
        # Deterministic and transparent cap; most recently observed source events first.
        eligible = eligible.sort_values(["event_date", "_known_sort", "ticker"], ascending=False) if not eligible.empty else eligible
        capped = eligible.head(MAX_TICKERS)
        universe = ["SPY"] + sorted(capped["ticker"].unique().tolist())
        bars = download_daily_bars(universe, asof=target)
        result, audit, status = evaluate_watch(capped, bars, now, asof=target)
        status["universe_capped"] = int(max(0, len(eligible) - len(capped)))
        status["price_download"] = dict(LAST_PRICE_REPORT)
    except Exception as exc:
        log.exception("H083 watch research unavailable; publishing empty snapshot")
        result = pd.DataFrame(columns=CANDIDATE_COLS)
        audit = pd.DataFrame([{"ticker": "*", "reason": "RUNTIME_ERROR"}], columns=EXCLUSION_COLS)
        status = watch_failure("RUNTIME_ERROR", capped, now, target)
        status["error"] = type(exc).__name__
    # Preserve the research decision and its source-quality context before publishing.
    # If the audit chain cannot be trusted, publish NO candidates.
    try:
        from . import decision_audit
        decision_audit.record(
            "H083_WATCH", "event_watch:" + now.isoformat(),
            "WATCH_ONLY" if status.get("ok") else "BLOCK",
            {"feature_asof": status.get("feature_asof", ""),
             "eligible": status.get("eligible_tickers", 0),
             "price_covered": status.get("priced_tickers", 0),
             "candidates": status.get("candidates", 0),
             "excluded": status.get("exclusion_reasons", {}),
             "data_coverage_ok": status.get("data_coverage_ok", False)},
            observed_at_utc=now,
        )
        status["decision_audit_ok"] = True
    except Exception as audit_error:
        log.error("H083 watch audit failed: %s", type(audit_error).__name__)
        result = pd.DataFrame(columns=CANDIDATE_COLS)
        status.update({"ok": False, "reason": "DECISION_AUDIT_UNAVAILABLE",
                       "candidates": 0, "decision_audit_ok": False,
                       "data_coverage_ok": False, "by_rule": {r: 0 for r in RULES}})
    store.write("event_watch_candidates", result)
    store.write("event_watch_exclusions", audit)
    store.save_json("event_watch_status", status)
    if not status.get("ok"):
        try:
            from . import research_notifications
            research_notifications.warn_data_quality(
                "H083_WATCH", str(status.get("reason") or status.get("error") or "WATCH_UNAVAILABLE"),
                {"eligible": status.get("eligible_tickers", 0),
                 "priced": status.get("priced_tickers", 0),
                 "coverage_pct": str(round(100 * status.get("data_coverage_pct", 0), 2)) + "%",
                 "exclusions": ", ".join(f"{k}={v}" for k, v in status.get("exclusion_detail_reasons", status.get("exclusion_reasons", {})).items())[:180],
                 "provider": "loaded={loaded} missing={missing} recovered={recovered}".format(
                     loaded=status.get("price_download", {}).get("loaded", "?"),
                     missing=status.get("price_download", {}).get("missing", "?"),
                     recovered=status.get("price_download", {}).get("total_recovered", "?"))},
            )
        except Exception as exc:
            log.warning("H083 research warning unavailable: %s", type(exc).__name__)
    if len(result):
        history = result.assign(snapshot_date=et.date().isoformat())
        store.upsert("event_watch_history", history,
                     ["snapshot_date", "rule", "ticker"], keep="last")
    print("[event-watch] " + json.dumps(status, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
