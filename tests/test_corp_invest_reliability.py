from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from radar import investments, relationship_pipeline
from radar.sources import corp_invest


DAY = date(2026, 12, 3)
EMPTY = SimpleNamespace(text="<rss><channel/></rss>")
ARTICLE = SimpleNamespace(text="""<rss><channel><item>
<title>Example announces $4 billion factory - Example News</title>
<link>https://example.com/announcement</link>
<pubDate>Thu, 03 Dec 2026 10:00:00 GMT</pubDate>
</item></channel></rss>""")


def http_error(code):
    response = requests.Response()
    response.status_code = code
    return requests.HTTPError(str(code), response=response)


@pytest.fixture
def provider(monkeypatch):
    cfg = {"corp_invest": {"queries": ["q1", "q2", "q3", "q4"], "min_usd": 1}}
    monkeypatch.setattr(corp_invest, "sources", lambda: cfg)
    monkeypatch.setattr(investments, "sources", lambda: cfg)
    monkeypatch.setattr(corp_invest, "_matcher",
                        lambda: SimpleNamespace(match=lambda _: ("EX", 100, "exact")))
    mock = Mock()
    monkeypatch.setattr(corp_invest.http, "request", mock)
    return mock


@pytest.mark.parametrize("code,reason", [(429, "provider_rate_limited"), (403, "provider_forbidden")])
def test_access_limit_stops_immediately_without_retry(provider, code, reason):
    provider.side_effect = [http_error(code)]
    result = corp_invest.scan(DAY)
    assert (result.complete, result.reason, result.queries_failed, result.skipped) == (False, reason, 1, 3)
    assert provider.call_count == 1
    assert provider.call_args.kwargs["retries"] == 0


def test_repeated_outages_stop_but_retain_successful_rows(provider):
    provider.side_effect = [ARTICLE, http_error(503), http_error(503)]
    result = corp_invest.scan(DAY)
    assert list(result.rows["tickers"]) == ["EX"]
    assert (result.complete, result.queries_ok, result.queries_failed, result.skipped) == (False, 1, 2, 1)
    assert provider.call_count == 3


def test_isolated_failures_do_not_stop_later_queries(provider):
    provider.side_effect = [http_error(503), EMPTY, requests.Timeout(), ARTICLE]
    result = corp_invest.scan(DAY)
    assert (result.complete, result.reason, result.queries_ok, result.queries_failed) == (False, "incomplete_queries", 2, 2)
    assert len(result.rows) == 1
    assert provider.call_count == 4


def test_valid_empty_feed_differs_from_html_or_missing_universe(provider, monkeypatch):
    provider.side_effect = [EMPTY] * 4
    result = corp_invest.scan(DAY)
    assert result.complete and result.rows.empty
    provider.side_effect = [SimpleNamespace(text="<html/>")] * 2
    assert corp_invest.scan(DAY).reason == "consecutive_provider_failures"
    provider.reset_mock()
    monkeypatch.setattr(corp_invest, "_matcher", lambda: None)
    assert corp_invest.scan(DAY).reason == "universe_unavailable"
    provider.assert_not_called()


def test_collect_saves_partial_rows_but_reports_failure_for_watermark(provider, monkeypatch):
    provider.side_effect = [ARTICLE, http_error(429)]
    monkeypatch.setattr(investments.store, "read", lambda _: pd.DataFrame())
    save = Mock(return_value=1)
    monkeypatch.setattr(investments, "_store_events", save)
    graph = Mock(return_value={"ok": True})
    monkeypatch.setattr(relationship_pipeline, "record_new", graph)
    status = {}
    new = investments.collect(DAY, status)
    assert len(new) == 1 and status["corp_invest"]["new"] == 1
    assert status["corp_invest"]["ok"] is False
    assert status["corp_invest"]["error"] == "provider_rate_limited"
    assert len(save.call_args.args[0]) == len(graph.call_args.args[0]) == 1


def test_backfill_saves_evidence_without_marking_partial_window_done(provider, monkeypatch):
    provider.side_effect = [ARTICLE, http_error(429)]
    monkeypatch.setattr(investments.store, "read", lambda _: pd.DataFrame())
    save = Mock(return_value=1)
    monkeypatch.setattr(investments, "_store_events", save)
    mark = Mock()
    monkeypatch.setattr(investments.store, "append", mark)
    out = investments.backfill(years=.2)
    assert out["stopped_early"] and out["windows_done"] == 0
    assert out["events"] == 1 and "provider_rate_limited" in out["errors"][0]
    assert len(save.call_args.args[0]) == 1 and provider.call_count == 2
    mark.assert_not_called()


def test_backfill_marks_genuinely_empty_successful_window(provider, monkeypatch):
    provider.return_value = EMPTY
    monkeypatch.setattr(investments.store, "read", lambda _: pd.DataFrame())
    mark = Mock()
    monkeypatch.setattr(investments.store, "append", mark)
    out = investments.backfill(years=.01)
    assert out["windows_done"] == 1 and not out["stopped_early"] and out["events"] == 0
    mark.assert_called_once()
    assert mark.call_args.args[0] == "invest_progress"
