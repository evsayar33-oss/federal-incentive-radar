"""Issuer-authored, date-only Micron disclosures; discovery evidence, not alpha inputs."""
from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin

import requests

from .. import store
from .corp_invest import category, parse_amount

INDEX = "https://www.micron.com/about/press/news"
PREFIX = "/about/press/news/"
LINK = re.compile(r'<a\b[^>]*\bhref="(' + PREFIX + r'micron-to-invest-[a-z0-9-]{1,180})"')
DATELINE = re.compile(
    r"\b([A-Z][a-z]{2})\.?\s+(\d{1,2}),\s+(\d{4})\s+\(GLOBE NEWSWIRE\)", re.I)
COMMITMENT = re.compile(
    r"^Micron Technology, Inc\.\s*\(Nasdaq:\s*MU\) today announced plans to invest "
    r"(\$\s?\d[\d,]*(?:\.\d+)?\s+billion) in [^.]{1,100}, to build "
    r"(?:U\.S\.|[^.]){1,145}\b(?:advanced packaging|semiconductor|manufacturing)\b[^.]{0,100}\b(?:facility|site|plant)\b",
    re.I,
)
MONTHS = dict(zip("jan feb mar apr may jun jul aug sep oct nov dec".split(), range(1, 13)))


def _get(url: str) -> str:
    # No redirect following, alternate credentials, proxy rotation or repeat attempts.
    with requests.get(url, timeout=(4, 6), allow_redirects=False, stream=True,
                      headers={"User-Agent": "FederalIncentiveRadar/1.0"}) as response:
        response.raise_for_status()
        if response.status_code != 200 or response.url != url:
            raise ValueError("unexpected Micron response")
        body = bytearray()
        for block in response.iter_content(chunk_size=16_384):
            body.extend(block)
            if len(body) > 512_000:
                raise ValueError("Micron response exceeds size budget")
        return body.decode("utf-8", "strict")


def _text(source: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", source)).split())


def _parse(page: str, url: str, minimum: float, since: date, observed: datetime) -> dict | None:
    canonical = re.findall(r'<link\b[^>]*\brel="canonical"[^>]*\bhref="([^"]+)"', page)
    if canonical != [url]:
        return None
    content = _text(page)
    # Require the release dateline and the issuer's lead together, not arbitrary numbers elsewhere.
    for stamp in DATELINE.finditer(content):
        lead = COMMITMENT.match(content[stamp.end():].lstrip())
        if not lead:
            continue
        try:
            published = date(int(stamp[3]), MONTHS[stamp[1].lower()], int(stamp[2]))
        except (KeyError, ValueError):
            return None
        if not max(since, observed.date() - timedelta(days=2)) <= published <= observed.date():
            return None
        amount = parse_amount(lead[1])
        if amount is None or amount < minimum:
            return None
        return {"ticker": "MU", "url": url, "amount_usd": amount,
                "category": "chips" if "advanced packaging" in lead[0].lower() else category(lead[0]), "publication_date": published.isoformat(),
                "observed_utc": observed.isoformat(timespec="seconds"),
                "publication_time_verified": False, "research_admission": False}
    return None


def scan(since: date, minimum: float, *, now=None) -> dict:
    universe = store.read("universe")
    out = {"scope": "MU", "coverage": "issuer_subset", "discovery_only": True, "receipts": []}
    if "ticker" not in universe or not universe["ticker"].str.upper().eq("MU").any():
        return {**out, "queried": False, "reason": "issuer_not_in_universe"}
    # A shallow index walk with a strict issuer path, at most two signed-by-issuer candidates.
    links = list(dict.fromkeys(LINK.findall(_get(INDEX))))[:2]
    for path in links:
        url = urljoin(INDEX, path)
        page = _get(url)
        receipt = _parse(page, url, minimum, since, now or datetime.now(timezone.utc))
        if receipt is not None:
            out["receipts"].append(receipt)
    return {**out, "queried": True, "candidates_examined": len(links)}
