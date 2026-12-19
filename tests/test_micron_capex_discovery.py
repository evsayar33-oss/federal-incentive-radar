from datetime import date, datetime, timezone
from unittest.mock import Mock

import pandas as pd

from radar import investments, relationship_pipeline, schema
from radar.sources import corp_invest, issuer_capex, micron_capex as mu

PATH = "/about/press/news/micron-to-invest-fixture"
URL = "https://www.micron.com" + PATH
NOW = datetime(2026, 12, 19, 7, tzinfo=timezone.utc)
DAY = date(2026, 12, 17)
PAGE = f'''<link rel="canonical" href="{URL}"/>
<p>BOISE, Idaho, Dec. 17, 2026 (GLOBE NEWSWIRE)</p>
<p>Micron Technology, Inc. (Nasdaq: MU) today announced plans to invest $25 billion in Marcy, New York,
to build its first U.S. advanced packaging site for high-bandwidth memory.</p>
<p>The project has $1.2 billion in tax incentives.</p>'''


def test_discovery_uses_official_link_and_marks_date_only(monkeypatch):
    monkeypatch.setattr(mu.store, "read", lambda _: pd.DataFrame({"ticker": ["MU"]}))
    get = Mock(side_effect=[f'<a href="{PATH}">Official</a><a href="https://elsewhere.test{PATH}">Foreign</a>', PAGE])
    monkeypatch.setattr(mu, "_get", get)
    proof, = mu.scan(DAY, 1e9, now=NOW)["receipts"]
    assert proof["url"] == URL
    assert proof["amount_usd"] == 25e9 and proof["ticker"] == "MU"
    assert proof["publication_date"] == "2026-12-17"
    assert proof["observed_utc"] == "2026-12-19T07:00:00+00:00"
    assert not proof["research_admission"] and not proof["publication_time_verified"]
    assert [x.args[0] for x in get.call_args_list] == [mu.INDEX, URL]


def test_reject_stale_future_wrong_issuer_incentives_and_wrong_canonical():
    for text in [PAGE.replace("Dec. 17", "Dec. 16"), PAGE.replace("Dec. 17", "Dec. 20"),
                 PAGE.replace("Nasdaq: MU", "Nasdaq: XXXX"), PAGE.replace("today announced", "previously announced"),
                 PAGE.replace("$25 billion", "$250 million"), PAGE.replace(URL, "https://elsewhere.test")]:
        assert mu._parse(text, URL, 1e9, DAY, NOW) is None


def test_primary_and_lilly_failure_preserve_real_discovery_without_admitting_events(monkeypatch):
    monkeypatch.setattr(investments, "cfg", lambda: {"min_usd": 1e9})
    monkeypatch.setattr(investments.store, "read", lambda _: schema.frame([]))
    monkeypatch.setattr(corp_invest, "scan", lambda _: corp_invest.Scan(
        schema.frame([]), 15, 0, 1, "provider_rate_limited"))
    monkeypatch.setattr(issuer_capex, "scan", Mock(side_effect=RuntimeError("unavailable")))
    receipt = mu._parse(PAGE, URL, 1e9, DAY, NOW)
    monkeypatch.setattr(mu, "scan", lambda *args: {"receipts": [receipt], "discovery_only": True})
    record = Mock(return_value={"ok": True})
    monkeypatch.setattr(relationship_pipeline, "record_new", record)
    status = {}
    assert investments.collect(DAY, status).empty
    assert record.call_args.args[0].empty
    assert status["corp_invest"]["micron_discovery"]["receipts"] == [receipt]
    assert not status["corp_invest"]["ok"]
