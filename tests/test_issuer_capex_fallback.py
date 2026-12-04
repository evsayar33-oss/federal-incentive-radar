from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import escape

import pandas as pd

from radar import investments, relationship_pipeline, schema
from radar.sources import corp_invest, issuer_capex as ir

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
ARTICLE = "https://investor.lilly.com/news-releases/news-release-details/example"
TITLE = "Lilly commits additional $4.5 billion for new manufacturing capacity"
LEAD = ("Eli Lilly and Company (NYSE: LLY) today announced an additional "
        "$4.5 billion investment to expand a manufacturing facility. "
        "Historical spending was $21 billion.")


def rss(title=TITLE, lead=LEAD, link=ARTICLE, pub="Thu, 03 Dec 2026 10:00:00 -0500"):
    return f"""<rss><channel><item><title>{escape(title)}</title>
<description>{escape(lead)}</description><link>{escape(link)}</link>
<pubDate>{pub}</pubDate></item></channel></rss>""".encode()


def fetch(monkeypatch, payload):
    monkeypatch.setattr(ir.store, "read", lambda _: pd.DataFrame({"ticker": ["LLY"]}))
    req = Mock(return_value=SimpleNamespace(content=payload, url=ir.FEED))
    monkeypatch.setattr(ir.http, "request", req)
    out, summary = ir.scan(date(2026, 12, 3), 1e9, now=NOW)
    req.assert_called_once_with("GET", ir.FEED, retries=0, timeout=12)
    return out, summary


def test_new_capex_facts_from_issuer_timestamp_not_body(monkeypatch):
    out, summary = fetch(monkeypatch, rss())
    row, = out.to_dict("records")
    assert row["tickers"] == "LLY" and row["amount_usd"] == 4.5e9
    assert row["known_at"] == "2026-12-03T15:00:00Z"
    assert row["source"] == ir.SOURCE and row["url"] == ARTICLE
    assert "Historical spending" not in repr(row)
    assert summary["rows"] == 1 and summary["scope"] == "LLY"


def test_reject_stale_groundbreaking_foreign_url_unknown_clock_and_threshold(monkeypatch):
    for payload in [
        rss(title="Lilly breaks ground on a $3.5 billion site"),
        rss(lead=LEAD.replace("$4.5 billion", "$850 million")),
        rss(link="https://investor.lilly.com.example.org/news-releases/news-release-details/example"),
        rss(pub="Thu, 19 Nov 2026 10:00:00 -0500"),
        rss(pub="03 Dec 2026 10:00:00"),
        rss(pub="Fri, 04 Dec 2026 23:00:00 -0500"),
        rss(lead=LEAD.replace("Eli Lilly and Company (NYSE: LLY)", "Fake issuer (NYSE: XYZ)")),
    ]:
        out, _ = fetch(monkeypatch, payload)
        assert out.empty


def test_primary_recovery_does_not_repeat_existing_issuer_commitment():
    primary = schema.frame([schema.event("corp_invest", "g", 7, "2026-12-04", "News",
                                         amount_usd=4.5e9, tickers="LLY", extra={"category": "plant"})])
    issuer = schema.frame([schema.event(ir.SOURCE, "i", 7, "2026-12-03", "Issuer",
                                        amount_usd=4.5e9, tickers="LLY", extra={"category": "plant"})])
    assert investments._without_issuer_overlap(primary, issuer, issuer_rows=False).empty
    assert investments._without_issuer_overlap(issuer, primary, issuer_rows=True).empty
    assert len(investments._without_issuer_overlap(primary, primary, issuer_rows=False)) == 1
    assert len(investments._without_issuer_overlap(primary.assign(date="2027-01-03"), issuer, issuer_rows=False)) == 1
    distinct_category = primary.assign(extra='{"category":"datacenter_ai"}')
    assert len(investments._without_issuer_overlap(distinct_category, issuer, issuer_rows=False)) == 1
    # The identical canonical issuer URL is immutable, even with a tracking query.
    old_url = issuer.assign(url=ARTICLE)
    new_url = primary.assign(date="2027-01-03", url=ARTICLE + "?tracking=1")
    assert investments._without_issuer_overlap(new_url, old_url, issuer_rows=False).empty


def test_fallback_contributes_real_rows_without_advancing_full_coverage(monkeypatch):
    def config():
        return {"min_usd": 1e9}
    monkeypatch.setattr(investments, "cfg", config)
    monkeypatch.setattr(investments.store, "read", lambda _: pd.DataFrame())
    monkeypatch.setattr(corp_invest, "scan", lambda _: corp_invest.Scan(
        schema.frame([]), 15, 0, 1, "provider_rate_limited"))
    row = schema.event(ir.SOURCE, "i", 7, "2026-12-03", "Issuer",
                       amount_usd=4.5e9, tickers="LLY")
    monkeypatch.setattr(ir, "scan", lambda *args: (schema.frame([row]), {"queried": True, "scope": "LLY"}))
    save = Mock(return_value=1)
    monkeypatch.setattr(investments, "_store_events", save)
    monkeypatch.setattr(relationship_pipeline, "record_new", Mock(return_value={"ok": True}))
    status = {}
    assert len(investments.collect(date(2026, 12, 3), status)) == 1
    assert save.call_args.args[0].iloc[0]["event_id"] == row["event_id"]
    assert status["corp_invest"]["ok"] is False
    assert status["corp_invest"]["issuer_fallback"]["unique_rows"] == 1
