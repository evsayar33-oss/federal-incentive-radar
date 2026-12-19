from datetime import date
from unittest.mock import Mock

import pytest
import requests

from radar import http, investments
from radar.sources import corp_invest, gdelt


def response(code, headers=None, url=gdelt.GNEWS):
    result = requests.Response()
    result.status_code, result.url = code, url
    result.headers.update(headers or {})
    result._content = b"<rss><channel/></rss>"
    return result


@pytest.mark.parametrize("retry_after", ["600", "Thu, 01 Jan 1970 00:11:40 GMT", None])
def test_shared_news_rate_limit_stops_retries_and_resumes(monkeypatch, retry_after):
    first = response(429, {"Retry-After": retry_after} if retry_after else {})
    issuer = response(200, url="https://investor.lilly.com/rss/news-releases.xml")
    transport = Mock(side_effect=[first, issuer, response(200)])
    monotonic = Mock(return_value=100)
    monkeypatch.setattr(http, "_news_cooldown", None)
    monkeypatch.setattr(http, "_last_call", {})
    monkeypatch.setattr(http._session, "request", transport)
    monkeypatch.setattr(http.time, "monotonic", monotonic)
    monkeypatch.setattr(http.time, "time", lambda: 100)
    sleep = Mock()
    monkeypatch.setattr(http.time, "sleep", sleep)
    settings = {"gdelt": {"queries": ["a", "b"]},
                "corp_invest": {"queries": ["x", "y"], "min_usd": 1e9}}
    monkeypatch.setattr(gdelt, "sources", lambda: settings)
    monkeypatch.setattr(corp_invest, "sources", lambda: settings)
    monkeypatch.setattr(corp_invest, "_matcher", object)
    upstream = Mock(side_effect=requests.HTTPError(response=response(429)))
    monkeypatch.setattr(gdelt, "_gdelt", upstream)
    day = date(2026, 12, 19)

    assert gdelt.fetch(day).empty
    limited = corp_invest.scan(day)
    assert (limited.reason, limited.queries_ok, limited.skipped) == ("provider_rate_limited", 0, 1)
    transport.assert_called_once()
    upstream.assert_called_once()
    sleep.assert_not_called()
    assert http.request("GET", issuer.url, retries=0) is issuer
    monotonic.return_value = 699 if retry_after else 399
    with pytest.raises(requests.HTTPError):
        http.request("GET", gdelt.GNEWS)
    assert transport.call_count == 2
    monotonic.return_value += 1
    assert http.request("GET", gdelt.GNEWS).status_code == 200
    assert transport.call_count == 3


def test_issuer_http_status_is_visible_without_claiming_recovery(monkeypatch):
    from radar import relationship_pipeline, schema
    from radar.sources import issuer_capex

    monkeypatch.setattr(investments, "cfg", lambda: {"min_usd": 1e9})
    monkeypatch.setattr(investments.store, "read", lambda _: schema.frame([]))
    monkeypatch.setattr(corp_invest, "scan", lambda _: corp_invest.Scan(
        schema.frame([]), 15, 0, 1, "provider_rate_limited"))
    blocked = response(403, url=issuer_capex.FEED)
    monkeypatch.setattr(issuer_capex, "scan", Mock(side_effect=requests.HTTPError(response=blocked)))
    monkeypatch.setattr(relationship_pipeline, "record_new", Mock(return_value={"ok": True}))
    status = {}
    assert investments.collect(date(2026, 12, 19), status).empty
    assert not status["corp_invest"]["ok"]
    assert status["corp_invest"]["issuer_fallback"]["http_status"] == 403
