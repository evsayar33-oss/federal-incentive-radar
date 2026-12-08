from datetime import datetime, timezone
import pandas as pd
from radar import price_recovery as r


def when(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def test_due_session_preopen_weekend_and_before_finality():
    assert str(r.due_session(when("2026-12-08T07:07"))) == "2026-12-07"
    assert str(r.due_session(when("2026-12-06T12:00"))) == "2026-12-04"
    assert str(r.due_session(when("2026-12-07T21:02"))) == "2026-12-04"
    assert str(r.due_session(when("2026-12-07T21:15"))) == "2026-12-07"


def test_recovery_excludes_incomplete_and_preserves_prior(monkeypatch):
    old = pd.DataFrame({"date": ["2026-12-07"], "ticker": ["XLK"], "close": [123.]})
    db = {"prices": old}
    monkeypatch.setattr(r.store, "read", lambda k: db[k])
    monkeypatch.setattr(r.store, "load_json", lambda k: db.get(k, {}))
    monkeypatch.setattr(r.store, "save_json", lambda k, v: db.update({k: v}))
    def upsert(name, rows, key, keep):
        assert keep == "first"
        db[name] = pd.concat([db[name], rows]).drop_duplicates(key, keep=keep)
    monkeypatch.setattr(r.store, "upsert", upsert)
    monkeypatch.setattr(r, "price_tickers", lambda: ["SPY", "XLK", "DIA"])
    def fetch(wanted, period):
        assert wanted == ["SPY", "DIA"]
        assert period == "5d"
        return pd.DataFrame({"date": ["2026-12-07", "2026-12-08", "2026-12-07", "2026-12-07"],
                             "ticker": ["SPY", "SPY", "XLK", "DIA"],
                             "close": [600., 610., 999., float("inf")]})
    monkeypatch.setattr(r.prices, "fetch", fetch)
    result = r.recover(when("2026-12-08T07:07"))
    assert result["status"] == "PRICE_DATA_RECOVERED"
    assert result["priced"] == 2 and result["requested"] == 3
    assert db["prices"]["close"].tolist() == [123., 600.]
    assert "last_run" not in db
    assert r.recover(when("2026-12-08T08:07"))["status"] == "CURRENT"


def test_failed_exact_price_never_claims_recovery(monkeypatch):
    db = {"prices": pd.DataFrame()}
    monkeypatch.setattr(r.store, "read", lambda k: db[k])
    monkeypatch.setattr(r.store, "load_json", lambda k: db.get(k, {}))
    monkeypatch.setattr(r.store, "save_json", lambda k, v: db.update({k: v}))
    monkeypatch.setattr(r, "price_tickers", lambda: ["SPY"])
    monkeypatch.setattr(r.prices, "fetch", lambda *a, **k: pd.DataFrame(
        {"date": ["2026-12-04"], "ticker": ["SPY"], "close": [600.]}))
    result = r.recover(when("2026-12-08T07:07"))
    assert result["ok"] is False and result["new_rows"] == 0
    deferred = r.recover(when("2026-12-08T08:07"))
    assert deferred["status"] == "RETRY_DEFERRED" and deferred["ok"] is False

def test_recovery_prioritizes_missing_benchmark_after_partial_publish(monkeypatch):
    day = "2026-12-07"
    tickers = ["AAA", "BBB", "CCC", "DDD", "SPY"]
    db = {"prices": pd.DataFrame({"date": [day]*3, "ticker": tickers[:3], "close": [1., 2., 3.]})}
    monkeypatch.setattr(r.store, "read", lambda k: db[k])
    monkeypatch.setattr(r.store, "load_json", lambda k: db.get(k, {}))
    monkeypatch.setattr(r.store, "save_json", lambda k, v: db.update({k: v}))
    monkeypatch.setattr(r, "price_tickers", lambda: tickers)
    def upsert(name, rows, key, keep):
        assert keep == "first"
        db[name] = pd.concat([db[name], rows]).drop_duplicates(key, keep=keep)
    monkeypatch.setattr(r.store, "upsert", upsert)
    def fetch(wanted, period):
        assert wanted == ["SPY"]
        assert period == "5d"
        return pd.DataFrame({"date": [day], "ticker": ["SPY"], "close": [600.]})
    monkeypatch.setattr(r.prices, "fetch", fetch)
    result = r.recover(when("2026-12-08T10:00"))
    assert result["ok"] is True and result["new_rows"] == 1
    assert result["priced"] == 4 and result["requested"] == 5
