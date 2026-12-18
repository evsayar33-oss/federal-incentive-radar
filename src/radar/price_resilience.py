"""Bounded, auditable OHLCV resilience for H083 research only.

Never fabricate a missing market session or interpolate historical prices.
A secondary source is used per *whole symbol*, not to fill individual bars;
the provider is recorded so its adjusted/unadjusted conventions are visible.
"""
from __future__ import annotations

import io
import logging
import os
import re
from typing import Callable

import numpy as np
import pandas as pd

from . import http

LOG = logging.getLogger("radar.price_resilience")
MAX_FALLBACK_SYMBOLS = 24
MAX_INDEPENDENT_SYMBOLS = 12  # 8.5-second host pacing; bounded per research run
DEFAULT_INDEPENDENT_SYMBOLS = 5
BATCH_SIZE = 15
REQUIRED = ("Open", "High", "Low", "Close", "Volume")
VALID = re.compile(r"^[A-Z][A-Z0-9.\-]{0,11}$")


def normalize(frame: pd.DataFrame | None) -> pd.DataFrame:
    empty = pd.DataFrame(columns=list(REQUIRED))
    if frame is None or frame.empty or not set(REQUIRED).issubset(frame.columns):
        return empty
    out = frame.loc[:, list(REQUIRED)].copy()
    try:
        out.index = pd.DatetimeIndex(out.index)
    except (ValueError, TypeError):
        return empty
    if out.index.tz is not None:
        out.index = out.index.tz_convert("America/New_York").tz_localize(None)
    out.index = out.index.normalize()
    for field in REQUIRED:
        out[field] = pd.to_numeric(out[field], errors="coerce")
    if out.index.hasnans:
        LOG.warning("H083 invalid observation clock; whole series excluded")
        return empty
    # Vendor duplicates may be harmless identical observations, but a
    # conflicting adjusted OHLCV row is not a valid single market session.
    # Quarantine the ambiguous day and let existing calendar/whole-symbol
    # recovery repair the missing observation without choosing a winner.
    if out.index.has_duplicates:
        duplicates=out.loc[out.index.duplicated(keep=False)]
        conflicts=[day for day,part in duplicates.groupby(level=0) if len(part.drop_duplicates())!=1]
        if conflicts:
            LOG.warning("H083 conflicting duplicate daily bars; %d dates excluded",len(conflicts))
            out=out.loc[~out.index.isin(conflicts)]
    out = out[~out.index.duplicated(keep="first")].sort_index()
    # One corrupt bar must never silently produce valid-looking indicators.
    good = (np.isfinite(out).all(axis=1) & out["Open"].gt(0) & out["High"].gt(0) & out["Low"].gt(0)
            & out["Close"].gt(0) & out["Volume"].ge(0)
            & out["High"].ge(out["Low"])
            & out["High"].ge(out[["Open", "Close"]].max(axis=1) * 0.999)
            & out["Low"].le(out[["Open", "Close"]].min(axis=1) * 1.001))
    return out.loc[good].copy()


def _yahoo(tickers: list[str], period: str, yf_module=None) -> tuple[dict[str, pd.DataFrame], list[str]]:
    if yf_module is None:
        import yfinance as yf_module
    result: dict[str, pd.DataFrame] = {}
    errors = []
    for start in range(0, len(tickers), BATCH_SIZE):
        batch = tickers[start:start + BATCH_SIZE]
        symbols = [x.replace(".", "-") for x in batch]
        try:
            downloaded = yf_module.download(
                symbols, period=period, interval="1d", auto_adjust=True,
                group_by="ticker", progress=False, threads=False,
            )
            if downloaded is None or downloaded.empty:
                errors.append("EMPTY_YAHOO_BATCH")
                continue
            for ticker, symbol in zip(batch, symbols):
                try:
                    part = downloaded[symbol] if isinstance(downloaded.columns, pd.MultiIndex) else downloaded
                    clean = normalize(part)
                    if not clean.empty:
                        result[ticker] = clean
                except (KeyError, ValueError, TypeError):
                    continue
        except Exception as exc:
            LOG.warning("H083 Yahoo batch failed (%d): %s", len(batch), str(exc)[:130])
            errors.append(type(exc).__name__)
    return result, errors


def stooq_bars(ticker: str) -> pd.DataFrame:
    """Secondary OHLCV source; use only for missing *entire* symbol series."""
    symbol = ticker.lower().replace(".", "-") + ".us"
    response = http.request(
        "GET", "https://stooq.com/q/d/l/",
        params={"s": symbol, "i": "d"}, browser=True, retries=0, timeout=10,
    )
    data = pd.read_csv(io.StringIO(response.text))
    if not {"Date", *REQUIRED}.issubset(data.columns):
        return pd.DataFrame(columns=list(REQUIRED))
    data["Date"] = pd.to_datetime(data["Date"], errors="coerce")
    data = data.dropna(subset=["Date"])
    return normalize(data.set_index("Date"))



def yahoo_single_bars(ticker: str, period: str) -> pd.DataFrame:
    """Independently re-query Yahoo for one symbol after a partial batch result.

    This is the SAME vendor as the batch, not independent corroboration.
    It may recover transient batch/transport gaps, never fabricate absent trades.
    """
    import yfinance as yf
    # Yahoo's chart API does not promise arbitrary periods such as "3y".
    # Use a documented longer range and verify the actual as-of/200-session
    # window against the benchmark before accepting anything.
    supported_period = "5y" if period == "3y" else period
    return normalize(yf.Ticker(ticker.replace(".", "-")).history(
        period=supported_period, interval="1d", auto_adjust=True, actions=False,
    ))


def _through_session(frame: pd.DataFrame, asof: pd.Timestamp | None) -> pd.DataFrame:
    # Provider misses may normalize to an empty RangeIndex. No observations
    # exist to clip; comparing that index to a timestamp raises TypeError.
    return frame.loc[frame.index <= asof] if asof is not None and not frame.empty else frame


def _prioritize_exact_gap(names: list[str], recoverable: set[str]) -> list[str]:
    """Stable partition; retain the rotation order within each tier."""
    return [t for t in names if t in recoverable] + [t for t in names if t not in recoverable]


def _replacement_quality(candidate: pd.DataFrame, primary: pd.DataFrame | None,
                         benchmark: pd.DataFrame | None, asof) -> str | None:
    """Validate the complete replacement on the actual benchmark calendar."""
    if candidate.empty:
        return "EMPTY_RECHECK"
    if benchmark is None and len(candidate.loc[candidate.index <= asof] if asof is not None else candidate) < 215:
        return "INSUFFICIENT_BENCHMARK_HISTORY"
    if asof is not None:
        if asof not in candidate.index:
            return "MISSING_ASOF_CLOSE"
        if pd.isna(candidate.loc[asof, "Volume"]) or candidate.loc[asof, "Volume"] <= 0:
            return "MISSING_ASOF_VOLUME"
        if benchmark is not None:
            sessions = benchmark.index[benchmark.index <= asof][-200:]
            if len(sessions) < 200 or candidate.reindex(sessions)["Close"].isna().any():
                return "INCOMPLETE_BENCHMARK_CALENDAR"
    if primary is not None and not primary.empty:
        overlap = primary[["Close"]].join(
            candidate[["Close"]], how="inner",
            lsuffix="_primary", rsuffix="_secondary",
        ).tail(20)
        if len(overlap) < 5:
            return "INSUFFICIENT_SOURCE_OVERLAP"
        ratio = overlap["Close_secondary"] / overlap["Close_primary"]
        if not ratio.notna().all() or (ratio - 1).abs().max() > 0.02:
            return "ADJUSTMENT_OR_PRICE_MISMATCH"
    return None


def download_bars(
    tickers: list[str], period: str = "3y",
    *, fallback: Callable[[str], pd.DataFrame] | None = None,
    yahoo_loader: Callable[[list[str], str], tuple[dict[str, pd.DataFrame], list[str]]] | None = None,
    single_loader: Callable[[str, str], pd.DataFrame] | None = None,
    independent_loader: Callable[[str, str], pd.DataFrame] | None = None,
    dated_loader: Callable[[str, pd.Timestamp], pd.DataFrame] | None = None,
    max_independent: int = DEFAULT_INDEPENDENT_SYMBOLS,
    max_fallback: int = MAX_FALLBACK_SYMBOLS,
    required_asof: pd.Timestamp | None = None,
    recovery_round: int = 0,
    previous_independent_recovered: tuple[str, ...] = (),
    previous_independent_attempted: tuple[str, ...] = (),
) -> tuple[dict[str, pd.DataFrame], dict]:
    """Return price frames and a truthful, bounded provider coverage audit."""
    names = list(dict.fromkeys(str(t).strip().upper() for t in tickers if VALID.fullmatch(str(t).strip().upper())))
    loader = yahoo_loader or _yahoo
    try:
        bars, errors = loader(names, period)
    except Exception as exc:
        LOG.warning("H083 price provider failed: %s", type(exc).__name__)
        bars, errors = {}, [type(exc).__name__]
    bars = {t: normalize(frame) for t, frame in bars.items() if t in names}
    if required_asof is not None:
        required_asof = pd.Timestamp(required_asof).normalize()
        bars = {t: _through_session(frame, required_asof) for t, frame in bars.items()}
    bars = {t: frame for t, frame in bars.items() if not frame.empty}
    providers = {t: "YAHOO_ADJUSTED" for t in bars}
    missing = [t for t in names if t not in bars]
    # A downloaded symbol can still be unusable for H083 when it lacks
    # the benchmark's latest completed close, volume, or 200 sessions.
    # Use the benchmark's last observed session, never wall-clock today.
    benchmark = bars.get("SPY")
    asof = required_asof if required_asof is not None else (
        benchmark.index[-1] if benchmark is not None and not benchmark.empty else None)
    impaired = []
    impairment_reasons = {}
    exact_gap_targets: set[str] = set()
    # An explicitly required NYSE session may never fall back to an older
    # SPY close. Give an impaired benchmark first recovery priority.
    if required_asof is not None and (benchmark is None or len(benchmark) < 215
                                     or required_asof not in benchmark.index
                                     or benchmark.loc[required_asof, "Volume"] <= 0):
        if "SPY" in bars:
            impaired.append("SPY")
            impairment_reasons["SPY"] = "MISSING_REQUIRED_BENCHMARK_SESSION"
        benchmark = None
    if asof is not None and benchmark is not None:
        prior_calendar = benchmark.index[benchmark.index < asof][-199:]
        for ticker in names:
            if ticker == "SPY" or ticker not in bars:
                continue
            frame = bars[ticker]
            recent = frame.loc[frame.index <= asof]
            if recent.empty or asof not in recent.index:
                reason = "MISSING_ASOF_CLOSE"
            elif pd.isna(recent.loc[asof, "Volume"]) or recent.loc[asof, "Volume"] <= 0:
                reason = "MISSING_ASOF_VOLUME"
            elif recent["Close"].tail(200).notna().sum() < 200:
                reason = "INSUFFICIENT_200_SESSION_TREND"
            elif (len(benchmark.index[benchmark.index <= asof][-200:]) == 200
                  and recent.reindex(benchmark.index[benchmark.index <= asof][-200:])["Close"].isna().any()):
                # Match features_asof: 200 observations are insufficient if
                # any of the actual last 200 SPY sessions is absent.
                reason = "INCOMPLETE_BENCHMARK_CALENDAR"
            else:
                continue
            impaired.append(ticker)
            impairment_reasons[ticker] = reason
            if (required_asof is not None
                    and reason in {"MISSING_ASOF_CLOSE", "MISSING_ASOF_VOLUME"}
                    and len(prior_calendar) == 199
                    and recent.reindex(prior_calendar)["Close"].notna().all()):
                # An exact current-bar gap with an intact lead-in is more
                # likely to be repaired by a second provider than sparse
                # history or an invalid instrument. All replacements still
                # pass the same whole-series/overlap verification.
                exact_gap_targets.add(ticker)
    # Prioritise the benchmark, then missing symbols, then unusable features.
    # Keep the same symbol budget across re-checks and secondary attempts.
    priority_missing = sorted(missing, key=lambda t: (t != "SPY", names.index(t)))
    available = max(0, min(int(max_fallback), MAX_FALLBACK_SYMBOLS))
    # Otherwise the same last few partial symbols are starved forever.
    # Rotate only when there are more incomplete names than remaining
    # capacity; the benchmark session makes retries deterministic per day.
    previous = set(previous_independent_recovered)
    # Preserve the prior proven recovery targets, but never reuse their
    # prices. Every run re-downloads and checks the source's whole series.
    known_recovered = [t for t in impaired if t in previous and t != "SPY"] + [
        t for t in priority_missing if t in previous and t != "SPY"]
    impaired = [t for t in impaired if t not in known_recovered]
    priority_missing = [t for t in priority_missing if t not in known_recovered]
    benchmark_first = ["SPY"] if "SPY" in impaired or "SPY" in priority_missing else []
    rotating = [t for t in impaired if t != "SPY"]
    shift = 0
    if asof is not None and len(rotating) > max(0, available - len(priority_missing) - len(known_recovered)):
        shift = (int(asof.toordinal()) + recovery_round * max(1, available-len(priority_missing)-len(known_recovered))) % len(rotating)
    rotated = _prioritize_exact_gap(rotating[shift:] + rotating[:shift], exact_gap_targets)
    ordered = list(dict.fromkeys(benchmark_first + known_recovered + priority_missing + rotated))
    attempted_before = set(previous_independent_attempted) & set(names) if required_asof is not None else set()
    if attempted_before:
        # Same-session retry debt: retain known recoveries and the benchmark,
        # then reach symbols not yet independently attempted. Never exclude
        # a symbol, lower coverage, or reuse an earlier price as a new mark.
        protected = list(dict.fromkeys(benchmark_first + known_recovered))
        rest = [t for t in ordered if t not in protected]
        ordered = protected + [t for t in rest if t not in attempted_before] + [t for t in rest if t in attempted_before]
    # The original impairment lists include previous targets for audit.
    impaired = list(impairment_reasons)
    selected = ordered[:available]
    # When the default Yahoo batch loader is used, re-check incomplete symbols
    # individually first: a single-symbol chart can resolve partial batch reads.
    # Injected loaders remain entirely offline unless single_loader is provided.
    retry = single_loader if single_loader is not None else (
        yahoo_single_bars if yahoo_loader is None else None
    )
    dated = dated_loader
    if dated is None and yahoo_loader is None and single_loader is None and required_asof is not None and period=="3y":
        from .yahoo_dated import fetch as dated
    # Give the benchmark the same exact-session chart path as equities.
    # Without exact SPY, a secondary can aid WATCH but cannot settle forward fills.
    if required_asof is not None and benchmark is None:
        exact_gap_targets.add("SPY")
    retry_recovered = []
    retry_rejected = {}
    dated_attempted = []
    dated_recovered = []
    single_attempted = 0
    if retry is not None or dated is not None:
        for ticker in selected:
            use_dated = dated is not None and ticker in exact_gap_targets
            if not use_dated and retry is None:
                continue
            if use_dated:
                dated_attempted.append(ticker)
            single_attempted += 1
            try:
                candidate = normalize(dated(ticker, required_asof) if use_dated else retry(ticker, period))
                candidate = _through_session(candidate, required_asof)
                quality = ("NO_VALID_BENCHMARK" if benchmark is None and ticker != "SPY"
                           else _replacement_quality(candidate, bars.get(ticker), None if ticker == "SPY" else benchmark, asof))
                if quality is not None:
                    retry_rejected[ticker] = quality
                    continue
                bars[ticker] = candidate
                providers[ticker] = ("YAHOO_DATED_RECHECK_ADJUSTED" if use_dated
                                     else "YAHOO_SINGLE_RECHECK_ADJUSTED")
                if use_dated:
                    dated_recovered.append(ticker)
                retry_recovered.append(ticker)
                if ticker == "SPY":
                    benchmark, asof = candidate, candidate.index[-1]
            except Exception as exc:
                retry_rejected[ticker] = type(exc).__name__
                errors.append("YAHOO_SINGLE_" + type(exc).__name__)
    # A dated chart response can be incomplete even when the ordinary
    # per-symbol endpoint has published the final daily candle. Reuse a
    # bounded number of selected exact-gap slots before spending independent
    # credits. Both are Yahoo, never independent corroboration.
    alternate_single_attempted = []
    alternate_single_recovered = []
    alternate_single_rejected = {}
    if retry is not None:
        for ticker in [t for t in dated_attempted if t not in retry_recovered
                       and retry_rejected.get(t) in {"MISSING_ASOF_CLOSE","MISSING_ASOF_VOLUME",
                                                    "EMPTY_RECHECK","Timeout","ConnectTimeout","ReadTimeout",
                                                    "ConnectionError",
                                                    "INSUFFICIENT_BENCHMARK_HISTORY"}][:min(4,available)]:
            alternate_single_attempted.append(ticker)
            try:
                candidate = _through_session(normalize(retry(ticker, period)), required_asof)
                quality = ("NO_VALID_BENCHMARK" if benchmark is None and ticker != "SPY"
                           else _replacement_quality(candidate,bars.get(ticker),
                                                     None if ticker == "SPY" else benchmark,asof))
                if quality is not None:
                    alternate_single_rejected[ticker] = quality
                    continue
                bars[ticker] = candidate
                providers[ticker] = "YAHOO_SINGLE_RECHECK_ADJUSTED"
                retry_recovered.append(ticker)
                alternate_single_recovered.append(ticker)
            except Exception as exc:
                alternate_single_rejected[ticker] = type(exc).__name__
                errors.append("YAHOO_ALTERNATE_SINGLE_" + type(exc).__name__)
    pending = [t for t in selected if t not in retry_recovered]
    independent = independent_loader
    if independent is None and os.getenv("TWELVE_DATA_API_KEY", "").strip():
        from .twelvedata_provider import fetch_bars as independent
    independent_limit = max(0, min(int(max_independent), MAX_INDEPENDENT_SYMBOLS))
    # Larger budget only to recover coverage. HTTP host pacing is already
    # 8.5s/request; no parallel requests or paid quota expansion.
    if required_asof is not None and benchmark is not None:
        unresolved = len((set(missing) | set(impaired)) - set(retry_recovered) - {"SPY"})
        eligible_count = len(set(names) - {"SPY"})
        if not eligible_count or (eligible_count-unresolved)/eligible_count >= .8:
            independent_limit = min(independent_limit, DEFAULT_INDEPENDENT_SYMBOLS)
    # Reserve benchmark priority, then give partially observed symbols a
    # fair share of scarce independent credits. A permanent missing ticker
    # must not consume every credit on every session. No extra API calls.
    independent_order = list(pending)
    if asof is not None:
        partial_pending = [t for t in pending if t in impaired]
        missing_pending = [t for t in pending if t not in impaired and t != "SPY"]
        if partial_pending:
            reserve = 1 if missing_pending and independent_limit > 1 else 0
            # Advance by the available partial slots, even when the broader
            # fallback budget covered all impaired symbols.
            slots = max(1, independent_limit - reserve - int("SPY" in pending))
            offset = ((int(asof.toordinal()) + recovery_round) * slots) % len(partial_pending)
            partial_pending = _prioritize_exact_gap(partial_pending[offset:] + partial_pending[:offset],
                                                    exact_gap_targets)
            independent_order = (["SPY"] if "SPY" in pending else []) + (
                missing_pending[:reserve] + partial_pending + missing_pending[reserve:])
    # Retest previously verified independent targets first, not the same
    # rejected five names forever. Reserve capacity for new targets.
    proven = [t for t in pending if t in previous and t != "SPY"][:max(0, independent_limit-1-int("SPY" in pending))]
    independent_order = list(dict.fromkeys((["SPY"] if "SPY" in pending else []) + proven + independent_order))
    if attempted_before:
        protected = list(dict.fromkeys((["SPY"] if "SPY" in pending else []) + proven))
        rest = [t for t in independent_order if t not in protected]
        independent_order = protected + [t for t in rest if t not in attempted_before] + [t for t in rest if t in attempted_before]
    independent_planned = independent_order[:independent_limit] if independent is not None else []
    independent_attempted = []
    independent_recovered = []
    independent_rejected = {}
    independent_rate_limited = False
    for ticker in independent_planned:
        independent_attempted.append(ticker)
        try:
            candidate = normalize(independent(ticker, period))
            candidate = _through_session(candidate, required_asof)
            quality = ("NO_VALID_BENCHMARK" if benchmark is None and ticker != "SPY"
                       else _replacement_quality(candidate, bars.get(ticker), None if ticker == "SPY" else benchmark, asof))
            if quality is not None:
                independent_rejected[ticker] = quality
                continue
            had_primary = ticker in bars
            bars[ticker] = candidate
            providers[ticker] = ("TWELVE_DATA_INDEPENDENT_ADJUSTMENT_CHECKED" if had_primary
                                 else "TWELVE_DATA_INDEPENDENT_NO_PRIMARY_OVERLAP")
            independent_recovered.append(ticker)
            if ticker == "SPY":
                benchmark, asof = candidate, candidate.index[-1]
        except Exception as exc:
            # Report numeric status only; never serialize request/response
            # messages, URLs, or headers containing the provider key.
            response = getattr(exc, "response", None)
            code = getattr(response, "status_code", None)
            if type(code) is int and 400 <= code <= 599:
                reason = "HTTP_" + str(code)
            else:
                provider_code = getattr(exc, "provider_code", None)
                reason = ("API_" + str(provider_code)
                          if type(provider_code) is int and 400 <= provider_code <= 599
                          else type(exc).__name__)
            independent_rejected[ticker] = reason
            errors.append("TWELVE_DATA_" + reason)
            # A quota response applies to the provider, not to an issuer.
            # Do not spend remaining credits or mark unrequested names tried.
            if reason in {"HTTP_429", "API_429"}:
                independent_rate_limited = True
                break
    attempted = [t for t in pending if t not in independent_recovered]
    secondary = fallback or stooq_bars
    recovered_impaired = []
    rejected_secondary = {}
    for ticker in attempted:
        try:
            frame = normalize(secondary(ticker))
            frame = _through_session(frame, required_asof)
            quality = ("NO_VALID_BENCHMARK" if benchmark is None and ticker != "SPY"
                       else _replacement_quality(frame, bars.get(ticker), None if ticker == "SPY" else benchmark, asof))
            if quality is not None:
                rejected_secondary[ticker] = quality
                continue
            if ticker in impaired:
                recovered_impaired.append(ticker)
            bars[ticker] = frame
            providers[ticker] = (
                "STOOQ_SECONDARY_ADJUSTMENT_CHECKED"
                if ticker in recovered_impaired else "STOOQ_SECONDARY_ADJUSTMENT_NOT_VERIFIED"
            )
            if ticker == "SPY":
                benchmark, asof = frame, frame.index[-1]
        except Exception as exc:
            errors.append("STOOQ_" + type(exc).__name__)
            LOG.info("H083 secondary unavailable %s: %s", ticker, type(exc).__name__)
    report = {
        "requested": len(names),
        "loaded": len(bars),
        "missing": len(names) - len(bars),
        "fallback_attempted": len(attempted),
        "fallback_recovered": sum(t in bars for t in attempted if t in missing) + len(recovered_impaired),
        "single_recheck_attempted": single_attempted,
        "dated_recheck_attempted": dated_attempted,
        "dated_recheck_recovered": dated_recovered,
        "alternate_single_attempted": alternate_single_attempted,
        "alternate_single_recovered": alternate_single_recovered,
        "alternate_single_rejected": alternate_single_rejected,
        "single_recheck_recovered": len(retry_recovered),
        "single_recheck_rejected": retry_rejected,
        "independent_provider": "TWELVE_DATA" if independent is not None else "DISABLED_NO_API_KEY",
        "independent_attempted": len(independent_attempted),
        "independent_attempted_symbols": independent_attempted,
        "independent_previously_attempted_symbols": sorted(attempted_before),
        "independent_recovered": len(independent_recovered),
        "independent_recovered_symbols": independent_recovered,
        "total_recovered": (len(retry_recovered) + len(independent_recovered)
                            + sum(t in bars for t in attempted if t in missing) + len(recovered_impaired)),
        "required_asof": str(required_asof.date()) if required_asof is not None else None,
        "recovery_round": recovery_round,
        "independent_rejected": independent_rejected,
        "independent_budget": MAX_INDEPENDENT_SYMBOLS,
        "independent_unreached_due_to_budget": max(0, len(pending) - len(independent_planned)) if independent is not None else 0,
        "independent_rate_limited": independent_rate_limited,
        "independent_deferred_due_to_rate_limit": independent_planned[len(independent_attempted):],
        "unreached_due_to_budget": len(ordered) - len(selected),
        "recovery_rotation": shift,
        "exact_gap_priority_targets": sorted(exact_gap_targets),
        "exact_gap_priority_selected": [t for t in selected if t in exact_gap_targets],
        "partial_series_detected": len(impaired),
        "partial_series_recovered": (len(recovered_impaired) + sum(t in impaired for t in retry_recovered)
                                     + sum(t in impaired for t in independent_recovered)),
        "partial_series_reasons": impairment_reasons,
        "secondary_rejected": rejected_secondary,
        "fallback_budget": MAX_FALLBACK_SYMBOLS,
        "providers": providers,
        "errors": errors[:12],
        "note": ("Yahoo is not independent; Twelve Data is independent but remains unverified for "
                 "forward fills; whole-series replacements only, no bar stitching or synthetic sessions."),
    }
    return bars, report
