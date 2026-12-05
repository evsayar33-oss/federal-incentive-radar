"""Çekirdek testler. İnternet gerektirmez.  Çalıştırma: PYTHONPATH=src pytest -q tests
(pytest yoksa: PYTHONPATH=src python tests/test_core.py)"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "app"))
os.environ.setdefault("RADAR_STORE", tempfile.mkdtemp(prefix="radar_test_"))
os.environ.setdefault("RADAR_LOG", "WARNING")


def test_federal_register_parse():
    from radar.sources import federal_register as fr
    rows = fr.parse([
        {"document_number": "2026-1", "title": "Notice of Funding Opportunity: Grid Resilience", "type": "Notice",
         "abstract": "", "agencies": [{"name": "Energy Department"}], "publication_date": "2026-10-01", "html_url": "u"},
        {"document_number": "2026-2", "title": "Section 45X credit", "type": "Proposed Rule", "abstract": "",
         "agencies": [], "publication_date": "2026-10-02", "html_url": "u"},
    ])
    assert rows[0]["stage"] == 4 and rows[1]["stage"] == 3


def test_congress_status():
    from radar.sources.congress import classify_action, ordinal
    assert classify_action("Became Public Law No: 119-21.") == (2, "law")
    assert classify_action("Passed Senate with an amendment")[1] == "passed_chamber"
    assert ordinal(119) == "119th" and ordinal(111) == "111th" and ordinal(122) == "122nd"


def test_sec_ticker_extraction():
    from radar.sources.sec_edgar import tickers_from_names
    assert tickers_from_names(["INTEL CORP  (INTC)  (CIK 0000050863)"]) == ["INTC"]
    assert tickers_from_names(["Alphabet Inc.  (GOOGL, GOOG)  (CIK 0001652044)"]) == ["GOOGL"]


def test_grants_amount_search():
    from radar.sources.grants_gov import find_number
    assert find_number({"data": {"synopsis": {"awardCeiling": "", "estimatedFunding": "25,000,000"}}}) == 25_000_000


def test_google_news_rss():
    from radar.sources.gdelt import parse_rss
    xml = ('<rss><channel><item><title>DOE awards $1B for grid</title><link>https://x/a</link>'
           '<pubDate>Fri, 23 Oct 2026 14:00:00 GMT</pubDate><source url="https://r">Reuters</source></item></channel></rss>')
    rows = parse_rss(xml, "q")
    assert rows[0]["date"] == "2026-10-23" and rows[0]["agency"] == "Reuters" and rows[0]["stage"] == 0


def test_bea_spillover():
    import numpy as np
    from radar.settings import SECTORS
    from radar.sources import bea_io
    codes = ["11", "21", "22", "23", "31G", "42", "44RT", "48TW", "51", "FIRE", "PROF", "6", "7", "81"]
    rows = []
    for r in codes:
        for c in codes:
            v = 1.2 if r == c else 0.02
            if r == "21" and c == "31G":
                v = 0.15        # imalat talebi madenciliği çeker
            rows.append({"RowCode": r, "RowDescr": r, "ColCode": c, "ColDescr": c, "DataValue": f"{v}", "Year": "2023"})
            rows.append({"RowCode": r, "RowDescr": r, "ColCode": c, "ColDescr": c, "DataValue": "9", "Year": "2019"})
    S, year = bea_io.to_sector_matrix(bea_io.parse(rows))
    assert year == "2023" and S.shape == (11, 11)
    # Bilgi teknolojisine şok → Enerji/Malzemeye dolaylı etki doğmalı
    assert S.loc["Energy", "Information Technology"] > 0.01
    T = bea_io.transform(S.reset_index(names="sector"), 0.5)
    w = np.zeros(11); w[SECTORS.index("Information Technology")] = 1.0
    tot = w @ T
    assert tot[SECTORS.index("Energy")] > 0 and tot.sum() > 1.0


def test_contract_type():
    from radar import schema
    from radar.classify import Classifier
    df = schema.frame([schema.event("usaspending", "k", 5, "2026-10-01", "Navy: HUNTINGTON INGALLS",
                                    text="submarine construction", amount_usd=9e8,
                                    amount_type="contract_obligation", agency="Department of Defense")])
    out = Classifier(load_model=False).classify(df)
    assert out.loc[0, "incentive_type"] == "contract" and bool(out.loc[0, "relevant"])


def test_fred_csv():
    from radar.sources.fred_csv import parse_csv
    df = parse_csv("observation_date,EPUFISCAL\n2026-01-01,120.5\n2026-02-01,.\n", "EPUFISCAL")
    assert len(df) == 1 and df["value"].iloc[0] == 120.5


def test_entity_matching():
    import pandas as pd
    from radar.entity import Matcher, normalize
    assert normalize("ALBEMARLE U.S., INC.") == "albemarle"
    uni = pd.DataFrame({"ticker": ["ALB", "CEG", "INTC"], "name": ["Albemarle Corp", "Constellation Energy Corp", "Intel Corp"]})
    m = Matcher(uni)
    assert m.match("ALBEMARLE U.S., INC.")[0] == "ALB"
    assert m.match("INTEL CORPORATION")[2] == "exact"
    assert m.match("CONSTELLATION ENERGY GENERATION LLC")[2] == "review"   # insan onayı ister
    assert m.match("CITY OF PHOENIX")[0] == ""


def test_classifier_rules():
    import pandas as pd
    from radar import schema
    from radar.classify import Classifier
    df = schema.frame([
        schema.event("federal_register", "a", 4, "2026-10-01", "CHIPS Incentives Program—Commercial Fabrication Facilities"),
        schema.event("federal_register", "b", 3, "2026-10-01", "Airworthiness Directives; The Boeing Company Airplanes"),
        schema.event("congress", "c", 1, "2026-10-01", "To amend the IRC to extend the clean hydrogen production credit (45V)"),
    ])
    out = Classifier(load_model=False).classify(df)
    assert out.loc[0, "program"] == "semiconductors" and bool(out.loc[0, "relevant"])
    assert not bool(out.loc[1, "relevant"])
    assert out.loc[2, "program"] == "hydrogen"


def test_slot_resolution_dst():
    from radar.run import resolve_slot
    utc = ZoneInfo("UTC")
    # Yaz saati (EDT, UTC-4): 13:47 UTC = 09:47 ET → açılış
    assert resolve_slot("auto", False, {}, datetime(2026, 7, 15, 13, 47, tzinfo=utc)) == "open"
    # Kış saati (EST, UTC-5): 13:47 UTC = 08:47 ET → henüz değil; 14:47 UTC → açılış
    assert resolve_slot("auto", False, {}, datetime(2026, 1, 14, 13, 47, tzinfo=utc)) is None
    assert resolve_slot("auto", False, {}, datetime(2026, 1, 14, 14, 47, tzinfo=utc)) == "open"
    # Aynı gün ikinci tetikleme atlanır
    assert resolve_slot("auto", False, {"slots_done": {"2026-07-15": ["open"]}}, datetime(2026, 7, 15, 14, 47, tzinfo=utc)) is None
    # Kapanış (EST): 21:19 UTC = 16:19 ET
    assert resolve_slot("auto", False, {}, datetime(2026, 1, 14, 21, 19, tzinfo=utc)) == "close"
    # Hafta sonu çalışmaz
    assert resolve_slot("auto", False, {}, datetime(2026, 7, 18, 13, 47, tzinfo=utc)) is None


def test_demo_end_to_end():
    from radar import demo, store
    import data as D
    demo.build(days=90)
    s = store.read("scores_latest")
    assert len(s) == 33 and (s["p10"] <= s["p50"]).all() and (s["p50"] <= s["p90"]).all()
    assert not store.read("ledger").empty
    assert not store.read("company_exposure").empty
    ev = D.relevant_events(D.load_table("events"))
    assert not D.pipeline_funnel(ev).empty
    assert not D.score_matrix(D.load_table("scores_latest")).empty
    assert len(D.labeling_queue(D.load_table("events"))) > 0


def _synthetic_market(seed: int = 3):
    """Gerçek etkisi bilinen sentetik piyasa: CHIPS 8-K'ları +%4 (5 gün), 10-Q'lar etkisiz."""
    import json
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=700)
    tick = [f"T{i}" for i in range(30)]
    spy = rng.normal(0.0003, 0.01, len(dates))
    rets = {t: 1.0 * spy + rng.normal(0, 0.015, len(dates)) for t in tick}
    rows = []
    for j, k in enumerate(rng.choice(np.arange(280, 680), 90, replace=False)):
        t = tick[j % 30]
        eight_k = j % 2 == 0
        if eight_k:
            rets[t][k:k + 5] += 0.008
        rows.append({"event_id": f"e{j}", "source": "sec_edgar", "stage": 7, "date": dates[k].date().isoformat(),
                     "title": f"{t} {'8-K' if eight_k else '10-Q'}", "url": "", "tickers": t, "relevant": True,
                     "program": "semiconductors" if eight_k else "clean_power", "program_name": "",
                     "extra": json.dumps({"form": "8-K" if eight_k else "10-Q"}), "amount_type": "",
                     "amount_usd": float("nan"), "sector_weights": json.dumps({"Information Technology": 1.0})})
    px = {"SPY": 400 * np.cumprod(1 + spy), **{t: 50 * np.cumprod(1 + r) for t, r in rets.items()}}
    prices = pd.DataFrame(px, index=[d.date().isoformat() for d in dates]).reset_index(names="date")
    return pd.DataFrame(rows), prices.melt(id_vars="date", var_name="ticker", value_name="close")


def test_evidence_finds_real_effect_and_rejects_noise():
    from radar import evidence as E
    events, prices = _synthetic_market()
    p = E.prepare(events)
    assert set(p["kind"]) == {"sec_8k", "sec_10q"}
    er = E.compute_returns(E.targets(p, set(prices["ticker"])), prices)
    ev = E.build_evidence(er).set_index("key")
    real, noise = ev.loc["semiconductors|sec_8k|direct"], ev.loc["clean_power|sec_10q|direct"]
    assert real["status"] == "proven" and real["direction"] == "+" and real["oos_hit"] >= 0.55
    assert 0.01 < real["post_mean"] < real["mean_car"] + 1e-9      # daraltma temkinli olmalı
    assert noise["status"] not in ("proven", "promising")
    # Olay → kanıt eşlemesi: özel anahtar yeterli veriye sahipse genel seviyenin kanıtı devralınmaz.
    idx = {k: dict(r, key=k) for k, r in ev.iterrows()}
    assert E.lookup(idx, "clean_power", "sec_10q", "direct")["key"] == "clean_power|sec_10q|direct"
    assert E.lookup(idx, "semiconductors", "sec_8k", "direct")["status"] == "proven"
    sig = E.annotate(events, ev.reset_index())
    assert set(sig.loc[sig["kind"] == "sec_8k", "status"]) == {"proven"}


def test_evidence_live_feedback_suspends():
    import pandas as pd
    from radar import evidence as E
    events, prices = _synthetic_market()
    er = E.compute_returns(E.targets(E.prepare(events), set(prices["ticker"])), prices)
    live = pd.DataFrame({"evidence_key": ["semiconductors|sec_8k|direct"] * 12, "hit": [0.0] * 10 + [1.0] * 2})
    ev = E.build_evidence(er, live).set_index("key")
    assert ev.loc["semiconductors|sec_8k|direct", "status"] == "suspended"


def test_benjamini_hochberg():
    import pandas as pd
    from radar.evidence import _bh
    q = _bh(pd.Series([0.01, 0.04, 0.03, 0.5, None]))
    assert abs(q.iloc[0] - 0.04) < 1e-9 and abs(q.iloc[1] - 0.0533333) < 1e-6 and q.iloc[3] == 0.5 and q.isna().iloc[4]


def test_research_registry_corrects_across_families():
    import pandas as pd
    from radar.research import build_registry
    evidence = pd.DataFrame([{"key": f"k{i}", "p": 0.5, "q": 0.5, "n_clusters": 20, "status": "unclear"}
                             for i in range(99)])
    investment = pd.DataFrame([{"category": "plant", "p": 0.01, "q": 0.01, "n": 45, "status": "proven",
                                "confirmed": "yes"}])
    out = build_registry({"evidence": evidence, "invest_evidence": investment}, asof="2030-01-01")
    plant = out[(out["family"] == "invest_evidence") & (out["key"] == "plant")].iloc[0]
    assert plant["local_q"] == 0.01
    assert plant["global_q"] > 0.1 and plant["status"] == "filtered"


def test_research_registry_forward_confirms_trade_candidates():
    import pandas as pd
    from radar.research import build_registry
    dates = pd.bdate_range("2030-01-02", periods=12).date.astype(str)
    trade = pd.DataFrame([{"key": "all|60", "p": 0.001, "q": 0.001, "n": 30, "status": "proven"}])
    returns = pd.DataFrame({"date": dates, "news": False, "car_h60": 0.03, "raw_h60": 0.04})
    previous = pd.DataFrame([{"family": "trade_evidence", "key": "all|60", "first_pass": "2030-01-01"}])
    out = build_registry({"trade_evidence": trade}, {"trade_returns": returns}, previous, "2030-02-01")
    candidate = out.iloc[0]
    assert candidate["status"] == "confirmed" and candidate["confirm_n"] == 12


def test_research_registry_forward_confirms_basket_candidates():
    import pandas as pd
    from radar.research import build_registry
    dates = pd.bdate_range("2030-01-02", periods=12).date.astype(str)
    basket = pd.DataFrame([{"key": "all@mom12", "p": 0.001, "q": 0.001, "n": 30, "status": "proven"}])
    returns = pd.DataFrame({"date": dates, "group": "fed:semiconductors@mom12", "selector": "mom12",
                            "car_0_60": 0.03})
    previous = pd.DataFrame([{"family": "basket_evidence", "key": "all@mom12", "first_pass": "2030-01-01"}])
    out = build_registry({"basket_evidence": basket}, {"basket_returns": returns}, previous, "2030-02-01")
    candidate = out.iloc[0]
    assert candidate["status"] == "confirmed" and candidate["confirm_n"] == 12


def test_sector_confluence_pairs_events_within_one_year_and_cooldown():
    import pandas as pd
    from radar.sector_confluence import pair_events
    events = pd.DataFrame([
        {"source": "federal", "sector": "Energy", "date": "2023-01-01"},
        {"source": "investment", "sector": "Energy", "date": "2023-12-30"},
        {"source": "federal", "sector": "Energy", "date": "2024-01-01"},
        {"source": "investment", "sector": "Energy", "date": "2024-05-01"},
        {"source": "federal", "sector": "Materials", "date": "2022-01-01"},
        {"source": "investment", "sector": "Materials", "date": "2023-02-01"},
    ])
    paired = pair_events(events, max_gap_days=365, cooldown_days=120)
    assert list(paired["date"]) == ["2023-12-30", "2024-05-01"]
    assert paired["sector"].tolist() == ["Energy", "Energy"]


def test_sector_confluence_exit_and_missing_price_handling():
    import numpy as np
    from radar.sector_confluence import _exit_index, _portfolio
    close = np.array([10.0, 10.0, 9.0, 8.0, 7.0])
    sma = np.array([8.0, 8.0, 10.0, 9.0, 8.0])
    assert _exit_index(1, "fixed20", close, sma, 3) == 4
    assert _exit_index(1, "sma50", close, sma, 3) == 3
    prices = np.array([
        [100, 100, 100, 100, 100, 100],
        [100, 100, 100, 100, 100, 100],
        [110, np.nan, 110, 110, 110, 110],
        [110, np.nan, 110, 110, 110, 110],
    ])
    result = _portfolio([0, 1, 2, 3, 4], 1, "fixed2", prices, np.full_like(prices, np.nan),
                        bench=5, sector_etf=4, cost=0, max_horizon=2)
    assert result is not None
    assert np.isclose(result["raw_return"], 0.1)


def test_sector_confluence_measure_builds_selector_exit_hypotheses(monkeypatch):
    import numpy as np
    import pandas as pd
    from radar import sector_confluence
    dates = pd.bdate_range("2022-01-03", periods=800)
    rng = np.random.default_rng(42)
    returns = rng.normal(0.0004, 0.015, size=(800, 12))
    closes = {
        "SPY": 400 * np.cumprod(1 + rng.normal(0.0003, 0.01, len(dates))),
        "XLK": 150 * np.cumprod(1 + rng.normal(0.0004, 0.012, len(dates))),
    }
    closes.update({f"T{i}": 40 * np.cumprod(1 + returns[:, i]) for i in range(12)})
    prices = pd.DataFrame(closes, index=dates.date.astype(str)).rename_axis("date").reset_index()
    events = pd.DataFrame([{"event_id": "event-1", "sector": "Information Technology",
                            "date": dates[400].date().isoformat(),
                            "federal_date": dates[390].date().isoformat(),
                            "investment_date": dates[400].date().isoformat()}])
    monkeypatch.setattr(sector_confluence, "cfg", lambda: {
        "selectors": ["mom12", "sector"], "top_n": 3, "horizons": [20],
        "sma_days": 50, "sma_max_horizon": 60, "entry_lag": 2, "min_price": 5,
        "cost_bps": 30, "placebo_span_days": 100, "placebo_n": 2,
    })
    sectors = {f"T{i}": "Information Technology" for i in range(12)}
    measured = sector_confluence.measure(events, prices.melt(
        id_vars="date", var_name="ticker", value_name="close"), sectors)
    evidence = sector_confluence.build(measured)
    assert set(evidence["key"]) == {"mom12|fixed20", "mom12|sma50", "sector|fixed20", "sector|sma50"}
    assert (evidence["n"] == 1).all()


def test_research_registry_forward_confirms_sector_confluence_and_requires_spy_excess():
    import pandas as pd
    from radar.research import build_registry
    dates = pd.bdate_range("2030-01-02", periods=12).date.astype(str)
    evidence = pd.DataFrame([{"key": "mom12|fixed60", "p": 0.001, "q": 0.001,
                              "n": 30, "status": "proven", "mean_alpha_sector": 0.03,
                              "hit_60": 0.7}])
    returns = pd.DataFrame({"key": "mom12|fixed60", "date": dates, "alpha_sector": 0.03,
                            "raw_return": 0.04, "excess_spy": 0.02})
    previous = pd.DataFrame([{"family": "sector_confluence_evidence", "key": "mom12|fixed60",
                              "first_pass": "2030-01-01"}])
    out = build_registry({"sector_confluence_evidence": evidence},
                         {"sector_confluence_returns": returns}, previous, "2030-02-01")
    candidate = out.iloc[0]
    assert candidate["status"] == "confirmed" and candidate["confirm_n"] == 12

    returns["excess_spy"] = -0.01
    out = build_registry({"sector_confluence_evidence": evidence},
                         {"sector_confluence_returns": returns}, previous, "2030-02-01")
    assert out.iloc[0]["status"] == "failed"


def test_telegram_gate_and_format():
    from datetime import date
    import pandas as pd
    from radar import store, telegram
    today = date.today().isoformat()
    store.write("research_registry", pd.DataFrame([{"family": "evidence", "key": "semiconductors|sec_8k|direct",
                                                     "status": "confirmed"}]))
    base = {"date": today, "status": "proven", "effect": 0.03, "rank": 5, "n_clusters": 20, "url": "",
            "program": "semiconductors", "program_name": "Yarı iletken", "kind_name": "8-K", "role": "direct",
            "role_name": "Şirketin kendi hissesi", "evidence_key": "semiconductors|sec_8k|direct",
            "consistency": 0.7, "oos_hit": 0.6, "oos_n": 10, "q": 0.03, "status_name": "Kanıtlandı",
            "icon": "🟢", "amount_usd": None}
    sig = pd.DataFrame([
        {**base, "event_id": "a", "title": "Intel 8-K <CHIPS>", "affected": "INTC", "url": "https://x"},
        {**base, "event_id": "b", "title": "belirsiz", "affected": "F", "status": "unclear", "rank": 1},
        {**base, "event_id": "c", "title": "eski olay", "affected": "MU", "date": "2020-01-01"},
    ])
    msg = telegram.format_signal(sig.iloc[0].to_dict())
    assert "&lt;CHIPS&gt;" in msg and "INTC" in msg and "%3,0" in msg
    sent = []
    old_send, old_cred = telegram.send, telegram.credentials
    telegram.send = lambda text: sent.append(text) or True
    telegram.credentials = lambda: ("tok", "chat")
    try:
        assert telegram.notify(sig, {"a", "b", "c"}, "run1") == 1          # yalnızca yeni + kanıtlı + taze
        assert telegram.notify(sig, {"a"}, "run2") == 0                    # aynı olay iki kez gönderilmez
    finally:
        telegram.send, telegram.credentials = old_send, old_cred
    nt = store.read("notifications")
    assert list(nt["event_id"]) == ["a"] and nt["direction"].iloc[0] == "+"
    sig2 = sig.assign(status="no_effect", event_id=["x", "y", "z"])
    telegram.send, telegram.credentials = (lambda t: True), (lambda: ("tok", "chat"))
    try:
        assert telegram.notify(sig2, {"x", "y", "z"}, "run3") == 0          # etkisiz haber asla gönderilmez
    finally:
        telegram.send, telegram.credentials = old_send, old_cred


def test_health_message():
    from radar import telegram
    bad = telegram.health_message("run", {"sec_edgar": {"ok": False, "error": "429 <x>"},
                                          "congress": {"ok": True, "rows": 5}, "events_new": 3}, True)
    assert "🟠" in bad and "sec_edgar" in bad and "&lt;x&gt;" in bad and "congress (5)" in bad
    assert "🟢" in telegram.health_message("run", {"congress": {"ok": True}}, True)


def test_autolabel_finds_errors():
    import pandas as pd
    from radar import autolabel as A
    ev = pd.DataFrame([
        {"event_id": "1", "source": "grants_gov", "title": "Young Faculty Award (YFA) 2027", "text": "",
         "agency": "DARPA", "program": "semiconductors", "relevant": True, "method": "rule", "recipient": "", "tickers": ""},
        {"event_id": "2", "source": "usaspending", "title": "Department of Energy: CIRBA SOLUTIONS, LLC",
         "text": "lithium battery critical minerals recycling", "agency": "Department of Energy",
         "program": "infrastructure", "relevant": True, "method": "rule", "recipient": "CIRBA SOLUTIONS, LLC", "tickers": ""},
        {"event_id": "3", "source": "federal_register", "title": "CHIPS Incentives Program NOFO", "text": "",
         "agency": "Commerce Department", "program": "semiconductors", "relevant": True, "method": "rule",
         "recipient": "", "tickers": ""},
        {"event_id": "4", "source": "usaspending", "title": "x", "text": "", "agency": "", "program": "other",
         "relevant": True, "method": "rule", "recipient": "UNIVERSITY OF ARIZONA", "tickers": "UA"},
    ])
    review = pd.DataFrame([{"recipient": "LUMEN TECHNOLOGIES GOVERNMENT SOLUTIONS, INC.",
                            "recipient_norm": "lumen technologies government solutions", "candidate": "LUMN",
                            "score": 86, "event_id": "9"}])
    uni = pd.DataFrame({"ticker": ["LUMN"], "name": ["Lumen Technologies Inc"]})
    labels, issues = A.audit(ev, review, uni, pd.DataFrame(columns=["kind", "event_id", "recipient_norm"]))
    got = {(x["kind"], x.get("event_id") or x.get("recipient_norm")): x.get("label", x.get("ticker")) for x in labels}
    assert got[("program", "1")] == "irrelevant"                 # akademik ödül, piyasa haberi değil
    assert got[("program", "2")] == "critical_minerals"          # kurum + metin → doğru program
    assert ("program", "3") not in got                            # doğru kayda dokunulmaz
    assert got[("entity", "university of arizona")] == "NONE"   # üniversite borsada değil
    assert got[("entity", "lumen technologies government solutions")] == "LUMN"   # şirket eki → şirket
    # Kullanıcı etiketi otomatik etiketi bastırır
    user = pd.DataFrame([{"kind": "program", "event_id": "1", "recipient_norm": ""}])
    labels2, _ = A.audit(ev, None, None, user)
    assert ("program", "1") not in {(x["kind"], x.get("event_id")) for x in labels2}


def test_basket_quality_filter():
    import pandas as pd
    from radar.evidence import BasketBook
    p = pd.DataFrame({"program": ["critical_minerals"] * 4, "kind": ["sec_10k", "sec_8k", "sec_10k", "award_grant"],
                      "d": pd.to_datetime(["2026-01-01"] * 4), "tick_list": [["BXP"], ["MP"], ["ALB"], ["CAT"]],
                      "strong": [False, True, False, True]})
    b = BasketBook(p, {"BXP": "Real Estate", "MP": "Materials", "CAT": "Industrials"})
    assert set(b.basket("critical_minerals", pd.Timestamp("2026-02-01"), 10)) == {"MP", "CAT"}


def test_permanent_link_checks():
    from radar.evidence import link_plausible, strong_link
    from radar.sources.sec_edgar import sic_sector
    assert sic_sector(6798) == "Real Estate" and sic_sector(3674) == "Information Technology"
    assert sic_sector(2834) == "Health Care" and sic_sector(1311) == "Energy" and sic_sector(6770) == "Financials"
    assert link_plausible("Real Estate", "critical_minerals") is False      # BRX gibi
    assert link_plausible("Materials", "critical_minerals") is True
    assert link_plausible(None, "critical_minerals") is None
    assert strong_link("sec_8k", {"items": ["1.01", "9.01"]})                # önemli sözleşme
    assert not strong_link("sec_8k", {"items": ["2.02", "9.01"]})            # rutin finansal sonuç
    assert not strong_link("sec_8k", {"items": ["8.01"], "context_unverified": True})
    assert not strong_link("sec_10k", {}) and strong_link("award_grant", {})


def test_fallback_parsers_and_switch():
    import pandas as pd
    from radar import run, schema
    from radar.sources import fallbacks as F
    assert F.parse_bill_package("BILLS-119hr10879ih") == (119, "HR", "10879", "introduced")
    assert F.parse_bill_package("BILLS-119s25es") == (119, "S", "25", "passed_chamber")
    assert F.parse_bill_package("BILLS-119hjres7rh")[3] == "reported"
    # Birincil çökerse yedek devreye girer ve durum "yedek" olarak raporlanır.
    class Broken:
        @staticmethod
        def fetch(since):
            raise RuntimeError("API kapalı")
    old = F.REGISTRY["grants_gov"]
    F.REGISTRY["grants_gov"] = lambda since: schema.frame([schema.event("grants_gov", "1", 4, "2026-10-01", "NOFO")])
    import radar.sources as S
    import radar.sources.grants_gov  # noqa: F401
    real = S.grants_gov
    S.grants_gov = Broken
    st = {}
    try:
        df = run.ingest("midday", {}, st, only=["grants_gov"])
    finally:
        F.REGISTRY["grants_gov"], S.grants_gov = old, real
    assert st["grants_gov"]["via"] == "yedek" and st["grants_gov"]["ok"] and len(df) == 1
    from radar import telegram
    msg = telegram.health_message("r", st, True)
    assert "♻️" in msg and "🟡" in msg


def test_history_windows_resume_and_known_at():
    import pandas as pd
    from datetime import date
    from radar import history, schema, store
    w = history.windows(date(2024, 1, 1), date(2024, 3, 31), 31)
    assert w[0][0] == date(2024, 1, 1) and w[-1][1] == date(2024, 3, 31) and all(a <= b for a, b in w)
    calls, created_ids = [], []

    def fake(src, a, b):
        calls.append((src, a))
        row = schema.event(src, f"{src}-{a}", 5, a.isoformat(), "Energy grant award",
                           text="grid resilience grant", amount_usd=5e7, amount_type="obligation",
                           recipient="CITY OF PHOENIX")
        created_ids.append(row["event_id"])
        return schema.frame([row])
    old = history._fetch
    history._fetch = fake
    try:
        s1 = history.run(years=0.2, sources=["usaspending"])
        n1 = len(calls)
        s2 = history.run(years=0.2, sources=["usaspending"])      # ikinci çalışma: yeni pencere yok
    finally:
        history._fetch = old
    assert s1["windows_done"] == n1 > 0 and s2["windows_done"] == 0 and len(calls) == n1
    ev = store.read("events")
    h = ev[ev["event_id"].isin(created_ids)]
    assert len(h) == len(created_ids)
    assert (h["known_at"].astype(str).str[:10] == h["date"].astype(str).str[:10]).all()   # backfill olay tarihiyle eşleşir


def test_telegram_backtest_note():
    from radar import telegram
    base = {"status": "proven", "effect": 0.03, "n_clusters": 20, "title": "t", "url": "", "program": "x",
            "program_name": "P", "kind_name": "K", "status_name": "Kanıtlandı", "role": "direct", "role_name": "R", "affected": "A",
            "consistency": 0.7, "oos_hit": 0.6, "oos_n": 10, "q": 0.03, "amount_usd": None, "sector": ""}
    assert "Canlı doğrulama sürüyor (0/10" in telegram.format_signal({**base, "live_n": 0, "live_hit": float("nan")})
    assert "Canlı doğrulandı" in telegram.format_signal({**base, "live_n": 14, "live_hit": 0.64})


if __name__ == "__main__":
    import inspect
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            try:
                fn()
                print("OK  ", name)
            except Exception as exc:  # noqa: BLE001
                fails += 1
                print("FAIL", name, repr(exc))
    sys.exit(1 if fails else 0)


def test_health_dedup_and_persistent(monkeypatch=None):
    from radar import telegram, store
    sent = []
    telegram.send = lambda text: sent.append(text) or True
    telegram.enabled = lambda: True
    st = {"usaspending": {"ok": True, "via": "yedek", "rows": 1, "primary_error": "x"}}
    store.save_json("health_state", {})
    results = [telegram.health(f"r{i}", dict(st), True) for i in range(5)]
    # 3. çalışmada kalıcı sorun olur ve bildirilir; sonrasında aynı imza tekrarlanmaz.
    assert results == [False, False, True, False, False]
    assert "Kalıcı" in sent[0]
    # Başarısız çalışma imza aynı olsa bile her zaman bildirilir.
    assert telegram.health("r9", {"fatal": "Traceback\nBoom"}, False)
    assert telegram.health("r10", {"fatal": "Traceback\nBoom"}, False)


def test_review_cli_approve_reject():
    import argparse
    import pandas as pd
    from radar import run, store
    from radar.settings import store_dir
    store.write("review_queue", pd.DataFrame([
        {"recipient": "Acme Power Inc", "recipient_norm": "acme power", "candidate": "ACM", "score": 88.0,
         "event_id": "e1", "amount_usd": 5.0},
        {"recipient": "Zed Corp", "recipient_norm": "zed", "candidate": "ZED", "score": 86.0,
         "event_id": "e2", "amount_usd": 1.0}]))
    run.cmd_review(argparse.Namespace(action="approve", names=["acme power"], limit=10))
    run.cmd_review(argparse.Namespace(action="reject", names=["zed"], limit=10))
    lines = (store_dir() / "labels" / "labels.jsonl").read_text().splitlines()
    assert any('"ACM"' in x for x in lines) and any('"NONE"' in x for x in lines)
    assert store.read("review_queue").empty


def test_auto_none_for_low_score_review():
    import pandas as pd
    from radar import autolabel
    ev = pd.DataFrame(columns=["event_id", "program", "tickers", "recipient", "title", "relevant", "method", "date"])
    rq = pd.DataFrame([{"recipient": "Totally Different LLC", "recipient_norm": "totally different llc",
                        "candidate": "ZZZ", "score": 86.0, "event_id": "e", "amount_usd": 1.0}])
    uni = pd.DataFrame([{"ticker": "ZZZ", "name": "Zzz Holdings"}])
    labels, _ = autolabel.audit(ev, rq, uni, pd.DataFrame())
    assert any(x.get("ticker") == "NONE" for x in labels)


def test_auto_none_skips_subset_and_same_first_word():
    import pandas as pd
    from radar import autolabel
    ev = pd.DataFrame(columns=["event_id", "program", "tickers", "recipient", "title", "relevant", "method", "date"])
    uni = pd.DataFrame([{"ticker": "CEG", "name": "Constellation Energy"}, {"ticker": "ZZZ", "name": "Zzz Holdings"}])
    rq = pd.DataFrame([
        {"recipient": "Constellation Energy Generation", "recipient_norm": "constellation energy generation",
         "candidate": "CEG", "score": 80.0, "event_id": "a", "amount_usd": 1.0},
        {"recipient": "Zzz Labs Partners", "recipient_norm": "zzz labs partners",
         "candidate": "ZZZ", "score": 86.0, "event_id": "b", "amount_usd": 1.0}])
    labels, _ = autolabel.audit(ev, rq, uni, pd.DataFrame())
    assert not any(x.get("ticker") == "NONE" for x in labels)


def test_corp_invest_parse():
    import pandas as pd
    from radar.entity import Matcher
    from radar.sources import corp_invest as C
    assert C.parse_amount("Acme to invest $2.5 billion in new plant") == 2.5e9
    assert C.parse_amount("Acme invests $300 million") == 3e8 and C.parse_amount("no money here") is None
    assert C.category("Acme to build $5 billion data center") == "datacenter_ai"
    m = Matcher(pd.DataFrame([{"ticker": "ACME", "name": "Acme Corporation"}]))
    xml = ("<rss><channel>"
           "<item><title>Acme Corp announces $2 billion factory in Ohio - Reuters</title><link>http://x/1</link>"
           "<pubDate>Tue, 03 Mar 2026 14:00:00 GMT</pubDate></item>"
           "<item><title>Unknown Co announces $2 billion factory - Reuters</title><link>http://x/2</link>"
           "<pubDate>Tue, 03 Mar 2026 14:00:00 GMT</pubDate></item>"
           "<item><title>Acme Corp announces $50 million factory - Reuters</title><link>http://x/3</link>"
           "<pubDate>Tue, 03 Mar 2026 14:00:00 GMT</pubDate></item>"
           "</channel></rss>")
    rows = C.parse_rss(xml, "q", m, 1e9)
    assert len(rows) == 1 and rows[0]["tickers"] == "ACME" and rows[0]["date"] == "2026-03-03"
    assert C.parse_rss(xml, "q", None, 1e9) == []


def _inv_returns(n, mean, noise, seed=0):
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(seed)
    d = pd.date_range("2021-01-01", periods=n, freq="7D").date.astype(str)
    c60 = rng.normal(mean, noise, n)
    return pd.DataFrame({"event_id": [f"e{i}" for i in range(n)], "ticker": "T", "date": d, "category": "plant",
                         "car_0_5": c60 / 4, "car_0_20": c60 / 2, "car_0_60": c60})


def test_invest_gate_requires_real_effect():
    import pandas as pd
    from radar import investments as I
    good = I.build_evidence(_inv_returns(60, 0.06, 0.04))
    assert good.set_index("category").loc["plant", "status"] == "proven"
    # Etkisiz gürültü kanıtlanmış sayılmaz.
    noise = I.build_evidence(_inv_returns(60, 0.0, 0.08, seed=3))
    assert noise.set_index("category").loc["plant", "status"] != "proven"
    # İlk yarıda güçlü, ikinci yarıda negatif (ileriye dönük sınavı geçemez).
    a, b = _inv_returns(30, 0.10, 0.02), _inv_returns(30, -0.03, 0.02, seed=5)
    b["date"] = pd.date_range("2023-01-01", periods=30, freq="7D").date.astype(str)
    fade = I.build_evidence(pd.concat([a, b], ignore_index=True))
    assert fade.set_index("category").loc["plant", "status"] != "proven"
    # Az örnek: veri birikiyor.
    assert I.build_evidence(_inv_returns(5, 0.1, 0.01)).set_index("category").loc["plant", "status"] == "collecting"


def test_invest_measure_end_to_end():
    import numpy as np
    import pandas as pd
    from radar import investments as I, schema
    rng = np.random.default_rng(1)
    days = pd.bdate_range("2023-01-02", periods=500)
    spy = 100 * np.cumprod(1 + rng.normal(0, 0.01, len(days)))
    stk = 50 * np.cumprod(1 + rng.normal(0, 0.01, len(days)))
    prices = pd.concat([pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": "SPY", "close": spy}),
                        pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": "ACME", "close": stk})])
    d = days[300].date().isoformat()
    ev = schema.frame([schema.event("corp_invest", "1", 7, d, "Acme announces $2 billion plant", tickers="ACME",
                                    amount_usd=2e9, extra={"category": "plant"})])
    ret = I.measure(ev, prices, control=False)
    assert len(ret) == 1 and ret.iloc[0]["ticker"] == "ACME" and np.isfinite(ret.iloc[0]["car_0_60"])
    assert I.build_evidence(ret).set_index("category").loc["plant", "status"] == "collecting"


def _sub_returns(n, mean3, mean60, weight, seed=0):
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(seed)
    d = pd.date_range("2022-01-03", periods=n, freq="9D").strftime("%Y-%m-%d")
    return pd.DataFrame({"event_id": [str(i) for i in range(n)], "ticker": [f"T{i}" for i in range(n)], "date": d,
                         "category": "plant", "amount_usd": 1e9, "sp500_weight": weight,
                         "car_0_3": mean3 + rng.normal(0, 0.01, n), "car_0_5": 0.0, "car_0_20": 0.0,
                         "car_0_60": mean60 + rng.normal(0, 0.03, n)})


def test_invest_subgroups_gate_and_confirmation():
    import numpy as np
    from radar import investments as I
    # Küçük şirketlerde gerçek 60g etki, büyüklerde sıfır: yalnızca "küçük" aday olmalı, hemen doğrulanmamalı.
    ret = _sub_returns(60, 0.0, 0.08, 0.0)
    sub = I.build_subgroups(ret).set_index("key")
    assert sub.loc["small|car_0_60|uzun", "status"] == "candidate"
    assert sub.loc["small|car_0_60|kısa", "status"] != "candidate"
    # Gürültü: hiçbir şey aday olmamalı (maliyet düşülüyor).
    noise = I.build_subgroups(_sub_returns(60, 0.0, 0.0, 0.0, seed=3))
    assert not noise["status"].isin(["candidate", "confirmed"]).any()
    # Keşiften sonra yeni olaylar aynı etkiyle gelirse doğrulanır.
    import pandas as pd
    first = I.build_subgroups(ret)
    more = _sub_returns(30, 0.0, 0.08, 0.0, seed=5)
    more["date"] = pd.date_range("2030-01-03", periods=30, freq="9D").strftime("%Y-%m-%d")
    more["ticker"] = [f"N{i}" for i in range(30)]
    again = I.build_subgroups(pd.concat([ret, more], ignore_index=True), first).set_index("key")
    assert again.loc["small|car_0_60|uzun", "status"] == "confirmed"


def _insider_zip():
    import io
    import zipfile
    sub = ["ACCESSION_NUMBER\tFILING_DATE\tDOCUMENT_TYPE\tISSUERTRADINGSYMBOL"]
    own = ["ACCESSION_NUMBER\tRPTOWNERCIK\tRPTOWNER_TITLE"]
    trn = ["ACCESSION_NUMBER\tTRANS_CODE\tTRANS_SHARES\tTRANS_PRICEPERSHARE\tTRANS_ACQUIRED_DISP_CD"]
    for i, day in enumerate(["02-JAN-2024", "04-JAN-2024", "08-JAN-2024"]):   # 3 yönetici, 10 gün içinde
        sub.append(f"A{i}\t{day}\t4\tACME")
        own.append(f"A{i}\t{100 + i}\tDirector")
        trn.append(f"A{i}\tP\t10000\t12.5\tA")
    sub.append("B1\t05-JAN-2024\t4\tOTHR"); own.append("B1\t900\tChief Executive Officer"); trn.append("B1\tP\t40000\t10\tA")
    sub.append("B2\t05-JAN-2024\t4\tSELL"); own.append("B2\t901\tDirector"); trn.append("B2\tS\t40000\t10\tD")   # satış: yok sayılır
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("SUBMISSION.tsv", "\n".join(sub)); z.writestr("REPORTINGOWNER.tsv", "\n".join(own))
        z.writestr("NONDERIV_TRANS.tsv", "\n".join(trn))
    return buf.getvalue()


def test_insider_parse_and_events():
    from radar import insiders as N
    tx = N.parse_zip(_insider_zip())
    assert set(tx["ticker"]) == {"ACME", "OTHR"}            # satış (S) elendi
    ev = N.make_events(tx)
    cats = {(r["tickers"], __import__("json").loads(r["extra"])["category"]) for r in ev.to_dict("records")}
    assert ("ACME", "cluster") in cats and ("OTHR", "exec_buy") in cats and ("SELL", "cluster") not in cats
    cl = ev[ev["tickers"] == "ACME"].iloc[0]
    assert cl["date"] == "2024-01-08" and cl["amount_usd"] == 375000   # tetikleyici = 3. bildirimin günü (ileriye bakış yok)


def test_invest_abnormal_has_no_alpha_artifact():
    import numpy as np
    from radar import investments as I
    rng = np.random.default_rng(0)
    m = rng.normal(0, 0.01, 600)
    y = 0.5 * m + rng.normal(0, 0.01, 600)
    y[:400] -= 0.004          # tahmin penceresinde sürekli düşüş (negatif alfa); olay sonrası etki yok
    c = I._ecfg(2)
    cars = [I._abnormal(y, m, 400, c)["car_0_60"] for _ in range(1)]
    assert abs(cars[0]) < 0.12     # alfa taşınsaydı ≈ +0.24 olurdu
    assert I._ecfg(2)["windows"]["0_3"] == [2, 5]


def test_invest_matched_control_removes_group_drift():
    import numpy as np
    import pandas as pd
    from radar import investments as I, schema
    rng = np.random.default_rng(2)
    days = pd.bdate_range("2023-01-02", periods=500)
    f = lambda drift: 50 * np.cumprod(1 + drift + rng.normal(0, 0.01, len(days)))
    frames = [pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": "SPY", "close": f(0.0)})]
    for t in ["ACME"] + [f"C{i}" for i in range(20)]:   # hepsi aynı zayıf trendde: olayın kendi etkisi yok
        frames.append(pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": t, "close": f(-0.002)}))
    prices = pd.concat(frames)
    d = days[300].date().isoformat()
    ev = schema.frame([schema.event("corp_invest", "1", 7, d, "x", tickers="ACME", amount_usd=2e9, extra={"category": "plant"})])
    raw = I.measure(ev, prices, control=False).iloc[0]["car_0_60"]
    ex = I.measure(ev, prices, control=True).iloc[0]["car_0_60"]
    assert raw < -0.05 and abs(ex) < abs(raw) / 2


def test_basket_picks_past_growth_and_uses_placebo():
    import numpy as np
    import pandas as pd
    from radar import basket as B
    rng = np.random.default_rng(4)
    days = pd.bdate_range("2021-01-04", periods=900)
    spy = 100 * np.cumprod(1 + rng.normal(0, 0.008, len(days)))
    frames = [pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": "SPY", "close": spy})]
    sectors = {}
    for i in range(30):
        t = f"S{i}"
        sectors[t] = "Industrials"
        frames.append(pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": t,
                                    "close": 30 * np.cumprod(1 + 0.0005 * (i / 10) + rng.normal(0, 0.01, len(days)))}))
    prices = pd.concat(frames)
    ev = pd.DataFrame([{"group": "fed:x", "sector": "Industrials", "date": days[500].date().isoformat(), "ticker": "fed:x|Industrials"}])
    ret = B.measure(ev, prices, sectors)
    assert len(ret) == 5 and ret["car_0_60"].abs().max() < 0.5   # haber etkisi yok → fark ≈ 0
    assert B.build(pd.concat([ret] * 3, ignore_index=True)).shape[0] >= 2


def test_trade_position_size_and_montecarlo():
    import numpy as np
    from radar import trade as T
    p = T.position_size(100.0, 95.0, equity=5000, risk_pct=0.01, max_pos_pct=0.2)
    assert p["shares"] == 10 and p["risk_usd"] <= 50 and p["position_usd"] <= 1000   # 50$ risk / 5$ → 10 adet
    assert T.position_size(100.0, 101.0)["shares"] == 0
    mc = T.monte_carlo(np.random.default_rng(0).normal(0.0, 0.1, 200), n_sims=500)
    assert mc["mc_dd95"] > 0 and mc["mc_p05"] < 0


def test_trade_risk_limits_and_initial_drawdown():
    import numpy as np
    from radar import trade as T

    for overrides in ({"equity": 0}, {"risk_pct": 0}, {"max_pos_pct": 0}, {"equity": -1000}):
        assert T.position_size(100, 95, **overrides)["shares"] == 0
    assert T.position_size(100, float("nan"))["shares"] == 0
    assert T.position_size(100, 0)["shares"] == 0

    loss = -0.5
    result = T.monte_carlo(np.full(20, loss), n_sims=10, trades=1)
    expected_drawdown = -loss * float(T.cfg()["risk_per_trade"])
    assert np.isclose(result["mc_p05"], -expected_drawdown)
    assert np.isclose(result["mc_dd95"], expected_drawdown)


def test_trade_breakout_noise_not_proven():
    import numpy as np
    import pandas as pd
    from radar import trade as T
    rng = np.random.default_rng(7)
    days = pd.bdate_range("2019-01-02", periods=1200)
    frames = [pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": "SPY", "close": 100 * np.cumprod(1 + rng.normal(0, .008, len(days)))})]
    sectors = {}
    for i in range(40):
        t = f"R{i}"; sectors[t] = "Industrials"
        frames.append(pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ticker": t, "close": 40 * np.cumprod(1 + rng.normal(0.0003, .015, len(days)))}))
    ret = T.measure(pd.concat(frames), sectors, None)
    assert len(ret) > 20
    ev = T.build(ret)
    assert not (ev["status"] == "proven").any()


def test_invest_confirmation_flow():
    import numpy as np
    import pandas as pd
    from radar import investments as I
    ret = _inv_returns(60, 0.06, 0.04)
    first = I.build_evidence(ret)
    r = first.set_index("category").loc["plant"]
    assert r["status"] == "proven" and r["confirmed"] == "no" and "DOĞRULANMAMIŞ" in r["explain"]
    rng = np.random.default_rng(9)
    def more(mean):
        m = _inv_returns(20, mean, 0.04, seed=11)
        m["date"] = pd.date_range("2035-01-01", periods=20, freq="7D").date.astype(str)
        m["event_id"] = [f"n{i}" for i in range(20)]
        return pd.concat([ret, m], ignore_index=True)
    ok = I.build_evidence(more(0.06), first).set_index("category").loc["plant"]
    assert ok["status"] == "proven" and ok["confirmed"] == "yes"
    bad = I.build_evidence(more(-0.05), first).set_index("category").loc["plant"]
    assert bad["status"] != "proven"
