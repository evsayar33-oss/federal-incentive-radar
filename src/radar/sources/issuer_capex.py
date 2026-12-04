"""Bounded first-party investment disclosure fallback, not full news coverage."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit

from .. import http, schema, store
from .corp_invest import category, parse_amount

FEED = "https://investor.lilly.com/rss/news-releases.xml"
ISSUER = "Eli Lilly and Company"
TICKER = "LLY"
HOST = "investor.lilly.com"
SOURCE = "corp_invest_issuer"
RELEASE_PATH = "/news-releases/news-release-details/"
AMOUNT = r"\$\s?\d[\d,]*(?:\.\d+)?\s?(?:billion|bn|b|million|mn|m)\b"
CAPEX = r"(?:manufacturing|plants?|factor(?:y|ies)|facilit(?:y|ies)|sites?|capacity|research|expansion)"
ACTOR = r"Eli Lilly and Company\s*\(\s*NYSE:\s*LLY\s*\)\s+(?:today\s+)?"
LEAD = re.compile(
    ACTOR + rf"(?:announced\s+(?:an?\s+)?(?:additional\s+)?(?P<new>{AMOUNT})\s+investment\b"
    rf"|(?:announced\s+(?:its\s+)?plans|committed)\s+to\s+invest\s+(?:more than\s+)?(?P<plan>{AMOUNT})"
    rf"|announced\s+(?:that\s+it\s+)?plans\s+to\s+build\s+(?:an?\s+)?(?:new\s+)?(?P<build>{AMOUNT}))"
    rf"[^.!?]{{0,150}}\b{CAPEX}\b",
    re.I,
)


def text(value: str) -> str:
    return " ".join(re.sub(r"<[^>]*>", " ", html.unescape(value or "")).split())


def commitment(headline: str, description: str, minimum: float) -> tuple[float, str, str] | None:
    """Require the issuer's new commitment, not a quoted or cumulative amount."""
    headline, description = text(headline), text(description)
    if not re.match(r"^(?:Eli\s+)?Lilly\s", headline, re.I):
        return None
    if re.search(r"\b(?:breaks?\s+ground|groundbreaking|previously announced|reaffirms?)\b", headline, re.I):
        return None
    lead = LEAD.search(description[:1600])
    if not lead:
        return None
    amount = parse_amount(next(g for g in lead.groups() if g is not None))
    if amount is None or amount < minimum:
        return None
    qualifier = "lower_bound" if "more than" in lead.group(0).lower() else "stated"
    return amount, category(lead.group(0)), qualifier


def release_url(link: str) -> str:
    parsed = urlsplit(link.strip())
    if parsed.scheme != "https" or parsed.netloc != HOST or not parsed.path.startswith(RELEASE_PATH):
        return ""
    return urlunsplit(("https", HOST, parsed.path, "", ""))


def scan(since, minimum: float, *, now: datetime | None = None):
    """Use only the current feed and two days of live overlap; never backfill."""
    universe = store.read("universe")
    if "ticker" not in universe or not universe["ticker"].str.upper().eq(TICKER).any():
        return schema.frame([]), {"queried": False, "reason": "issuer_not_in_universe"}
    now = now or datetime.now(timezone.utc)
    earliest = now - timedelta(days=2)
    r = http.request("GET", FEED, retries=0, timeout=12)
    if r.url != FEED or len(r.content) > 512_000:
        raise ValueError("unexpected issuer feed response")
    root = ET.fromstring(r.content)
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise ValueError("issuer response is not RSS")
    rows = []
    items = channel.findall("item")
    for item in items[:20]:
        headline, lead = item.findtext("title") or "", item.findtext("description") or ""
        link = release_url(item.findtext("link") or "")
        result = commitment(headline, lead, minimum)
        if not result or not link:
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError, OverflowError):
            continue
        if (published.tzinfo is None or published < earliest or published > now
                or published.astimezone(timezone.utc).date() < since):
            continue
        published = published.astimezone(timezone.utc)
        amount, cat, qualifier = result
        amount_text = f"more than USD {amount:,.0f}" if qualifier == "lower_bound" else f"USD {amount:,.0f}"
        rows.append(schema.event(
            SOURCE, link, 7, published.date().isoformat(),
            f"{ISSUER}: {amount_text} new capital investment commitment",
            url=link, agency=ISSUER, amount_usd=amount, amount_type="private_investment",
            recipient=ISSUER, tickers=TICKER, known_at=published.strftime("%Y-%m-%dT%H:%M:%SZ"),
            extra={"category": cat, "kind": "corp_invest", "match": "exact",
                   "provider": "issuer_rss", "coverage": "issuer_subset", "first_party": True,
                   "amount_qualifier": qualifier},
        ))
    frame = schema.frame(rows)
    return frame, {"queried": True, "scope": TICKER, "items_examined": min(len(items), 20), "rows": len(frame)}
