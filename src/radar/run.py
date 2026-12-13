"""Komut satırı giriş noktası.

  python -m radar.run slot [--slot auto|open|midday|close] [--force]
  python -m radar.run weekly
  python -m radar.run demo            # internet olmadan sahte veriyle uçtan uca çalıştırma
  python -m radar.run telegram-test   # Telegram botunu dener, chat id'yi bulur
  python -m radar.run history --years 5   # geçmiş veriyle kanıt tablosunu doldurur (backtest)
"""
from __future__ import annotations

import argparse
import os
import json
import time
import traceback
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from . import (
    __version__, alerts, autolabel, basket, trade, diagnostics, evidence, insiders,
    investments, learn, research, scoring, sector_confluence, store, telegram,
)
from .classify import Classifier, train
from .sources import fallbacks
from .entity import Matcher, normalize
from .settings import setup_logging, sources, store_dir

log = setup_logging()
diagnostics.install()
INTRADAY_SOURCES = ["federal_register", "congress", "usaspending", "grants_gov", "sec_edgar", "gdelt"]


# ---------------------------------------------------------------- slot mantığı

def resolve_slot(requested: str, force: bool, state: dict, now_utc: datetime | None = None) -> str | None:
    cfg = sources()["schedule"]
    tz = ZoneInfo(cfg["timezone"])
    now = (now_utc or datetime.now(ZoneInfo("UTC"))).astimezone(tz)
    today = now.date().isoformat()
    done = set(state.get("slots_done", {}).get(today, []))
    if requested != "auto":
        return requested if force or requested not in done else None
    if now.weekday() >= 5 and not force:
        return None
    for name, s in cfg["slots"].items():
        hh, mm = map(int, s["target"].split(":"))
        start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if start <= now <= start + timedelta(minutes=s["window_minutes"]) and (force or name not in done):
            return name
    return None


def _has_close_receipt(report: dict, day: str) -> bool:
    prices = report.get("slot_close", {}).get("status", {}).get("prices", {})
    return prices.get("ok") is True and prices.get("session") == day


def scheduled_slot_status(slot: str, state: dict, receipt: dict, now: datetime,
                          nyse_session=None, *, queued_at: datetime | None = None) -> str:
    """Bind the schedule to one task and never substitute a different slot."""
    if now.tzinfo is None:
        raise ValueError("Radar schedule requires an aware timestamp")
    cfg = sources()["schedule"]
    tz = ZoneInfo(cfg["timezone"])
    now = now.astimezone(tz)
    if queued_at is not None:
        if queued_at.tzinfo is None:
            raise ValueError("Radar trigger requires an aware timestamp")
        if queued_at.astimezone(tz).date() != now.date() or queued_at > now + timedelta(minutes=5):
            return "STALE_TRIGGER"
    day = now.date().isoformat()
    if now.weekday() >= 5:
        return "CLOSED"
    entry = cfg["slots"][slot]
    hh, mm = map(int, entry["target"].split(":"))
    start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if slot == "close":
        if nyse_session is None:
            import pandas_market_calendars as mcal
            nyse_session = mcal.get_calendar("NYSE").schedule(start_date=day, end_date=day)
        if nyse_session.empty:
            return "CLOSED"
        if _has_close_receipt(receipt, day):
            return "CURRENT"
        # Calendar proof is separate from the local-clock window.
        if pd.Timestamp(now) <= nyse_session.iloc[0]["market_close"]:
            return "OUTSIDE_WINDOW"
        # A queued close may run late. Use the actual observation time and
        # accept only today's NYSE session, with exact-date price verification.
        return "DUE" if now >= start else "OUTSIDE_WINDOW"
    elif slot in state.get("slots_done", {}).get(day, []):
        return "CURRENT"
    if not start <= now <= start + timedelta(minutes=entry["window_minutes"]):
        return "OUTSIDE_WINDOW"
    return "DUE"


def slot_outputs(**values: str) -> None:
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as output:
            for name, value in values.items():
                output.write(f"{name}={value}\n")


def _exact_benchmark_mask(frame: pd.DataFrame, session: date) -> pd.Series:
    dates = pd.to_datetime(frame["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    return (dates == session.isoformat()) & (frame["ticker"] == sources()["benchmark"])


def close_price_receipt(price_frame: pd.DataFrame, session: date) -> dict:
    """Verify one unambiguous canonical benchmark closing price for the exact session."""
    day = session.isoformat()
    if {"ticker", "date", "close"}.issubset(price_frame.columns):
        closes = pd.to_numeric(price_frame.loc[
            _exact_benchmark_mask(price_frame, session), "close"
        ], errors="coerce")
        if not closes.empty and ((closes > 0) & (closes < float("inf"))).all() and closes.nunique() == 1:
            return {"ok": True, "session": day}
    return {"ok": False, "expected_session": day, "error": "Closing benchmark price not available"}


def scheduled_close_prices(prices_mod, session: date) -> dict:
    fetched = update_prices(prices_mod, period="10d", close_session=session)
    receipt = close_price_receipt(fetched, session)
    if receipt["ok"]:
        return receipt
    # Recovery writes exact completed-session rows to the same canonical price
    # table. Its JSON alone is not proof of a close or a substitute for the row.
    recovery = store.load_json("price_recovery")
    if (recovery.get("scope") == "PRICE_DATA_ONLY_NOT_CLOSE_SLOT_OR_RESEARCH_DECISION"
            and recovery.get("session") == session.isoformat()
            and recovery.get("benchmark_verified") is True
            and close_price_receipt(store.read("prices"), session)["ok"]):
        log.info("Radar kapanış referansı doğrulanmış fiyat kurtarma kaydından okundu: %s %s",
                 sources()["benchmark"], session)
        return {"ok": True, "session": session.isoformat(), "via": "verified_price_recovery"}
    log.error("Kapanış referans fiyatı doğrulanamadı: %s %s", sources()["benchmark"], session)
    return receipt


def _since(state: dict, source: str) -> date:
    cfg = sources()["schedule"]
    bf = os.environ.get("RADAR_BACKFILL_DAYS")
    if bf:  # geçmişi yeniden tara (yeni kaynak veya kaçırılan dönem için)
        return date.today() - timedelta(days=int(bf))
    last = state.get("last_success", {}).get(source)
    if not last:
        return date.today() - timedelta(days=cfg["first_run_lookback_days"])
    return date.fromisoformat(last[:10]) - timedelta(days=cfg["overlap_days"])


# ---------------------------------------------------------------- etiketler

def load_labels(include_auto: bool = True) -> pd.DataFrame:
    """Kullanıcı etiketleri + otomatik etiketler. Aynı kayıtta kullanıcı etiketi her zaman kazanır."""
    cols = ["event_id", "kind", "label", "recipient_norm", "ticker", "ts", "by"]
    rows = []
    files = ([autolabel.AUTO_FILE] if include_auto else []) + ["labels.jsonl"]   # sonra gelen kazanır
    for name in files:
        p = store_dir() / "labels" / name
        if p.exists():
            for ln in p.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    x = json.loads(ln)
                    x.setdefault("by", "auto" if name == autolabel.AUTO_FILE else "user")
                    rows.append(x)
    df = pd.DataFrame(rows)
    for c in cols:
        if c not in df.columns:
            df[c] = ""
    if df.empty:
        return df[cols]
    df["_k"] = df["kind"].astype(str) + "|" + df["event_id"].fillna("").astype(str) + df["recipient_norm"].fillna("").astype(str)
    return df.drop_duplicates("_k", keep="last").drop(columns="_k")


def prune_review_queue() -> None:
    """Etiketle (kullanıcı/otomatik) karara bağlanmış alıcıları inceleme kuyruğundan çıkarır."""
    rq = store.read("review_queue")
    lab = load_labels()
    if rq.empty or lab.empty:
        return
    done = set(lab.loc[lab["kind"] == "entity", "recipient_norm"].astype(str))
    left = rq[~rq["recipient_norm"].astype(str).isin(done)]
    if len(left) != len(rq):
        store.write("review_queue", left)


def auto_fix(events: pd.DataFrame, review: pd.DataFrame, uni: pd.DataFrame, run_status: dict) -> bool:
    """Akıllı etiketleme: hatalı program/eşleşmeleri bulur, otomatik etiket yazar. Yeni etiket varsa True."""
    try:
        user = load_labels(include_auto=False)
        backlog = store.read("review_queue")   # birikmiş eski kayıtlar da otomatik denetlenir
        if review is not None and not review.empty and not backlog.empty:
            review = pd.concat([review, backlog], ignore_index=True).drop_duplicates("recipient_norm")
        elif review is None or review.empty:
            review = backlog
        labels, issues = autolabel.audit(events, review, uni, user)
        n = autolabel.save(labels, issues)
        run_status["autofix"] = {"ok": True, "new": n}
        return n > 0
    except Exception as exc:
        log.error("Otomatik etiketleme: %s", exc)
        run_status["autofix"] = {"ok": False, "error": str(exc)[:300]}
        return False


def classify_and_match(raw: pd.DataFrame, labels: pd.DataFrame, clf=None) -> tuple[pd.DataFrame, pd.DataFrame]:
    cls = (clf or Classifier()).classify(raw, labels)
    uni = store.read("universe")
    review = pd.DataFrame()
    if not uni.empty:
        cls, review = Matcher(uni, entity_overrides(labels)).apply(cls)
        cls = apply_company_sector(cls, uni)
    else:
        cls["match_score"], cls["match_method"] = pd.NA, ""
    return cls, review


def entity_overrides(labels: pd.DataFrame) -> pd.DataFrame:
    if labels.empty:
        return pd.DataFrame(columns=["recipient_norm", "ticker"])
    e = labels[labels["kind"] == "entity"].copy()
    e["recipient_norm"] = e["recipient_norm"].fillna("").map(lambda s: normalize(s) if s else s)
    return e[["recipient_norm", "ticker"]]


# ---------------------------------------------------------------- toplama

def apply_company_sector(ev: pd.DataFrame, uni: pd.DataFrame) -> pd.DataFrame:
    """Eşleşen şirketin sektörü biliniyorsa, programı belirsiz ödüllerde o sektörü kullan."""
    if ev.empty or uni.empty or "sector" not in uni.columns:
        return ev
    sec = dict(zip(uni["ticker"].astype(str), uni["sector"]))
    ev = ev.copy()
    for i in ev.index:
        t = str(ev.at[i, "tickers"] or "").split(",")[0].strip()
        s = sec.get(t)
        if t and isinstance(s, str) and s and ev.at[i, "source"] == "usaspending" and ev.at[i, "program"] == "other":
            ev.at[i, "sector_weights"] = json.dumps({s: 1.0})
    return ev


def ingest(slot: str, state: dict, run_status: dict, only: list[str] | None = None,
           *, close_session: date | None = None) -> pd.DataFrame:
    from .sources import (congress, federal_register, fred_csv, gdelt, grants_gov, prices,
                          sec_edgar, treasury_dts, usaspending)
    mods = {"federal_register": federal_register, "congress": congress, "usaspending": usaspending,
            "grants_gov": grants_gov, "sec_edgar": sec_edgar, "gdelt": gdelt}
    frames = []
    for name in only or INTRADAY_SOURCES:
        if not sources().get(name, {}).get("enabled", True):
            continue
        t0 = time.time()
        df, err = None, None
        try:
            df = mods[name].fetch(_since(state, name))
        except Exception as exc:
            log.error("%s başarısız: %s", name, exc)
            err = str(exc)[:300]
        primary_rows = 0 if df is None else len(df)
        # Birincil hata verdi veya alışılmadık biçimde boş döndü → yedek kaynak.
        if (err or primary_rows == 0) and name in fallbacks.REGISTRY and usually_has_rows(name):
            try:
                fb = fallbacks.REGISTRY[name](_since(state, name))
                if fb is not None and not fb.empty:
                    df = fb
                    run_status[name] = {"ok": True, "rows": len(fb), "via": "yedek", "primary_error": err or "boş yanıt",
                                        "sec": round(time.time() - t0, 1)}
            except Exception as exc:
                log.error("%s yedeği de başarısız: %s", name, exc)
                err = (err or "boş yanıt") + f" | yedek: {str(exc)[:150]}"
        if name not in run_status:
            if err and (df is None or df.empty):
                run_status[name] = {"ok": False, "error": err, "sec": round(time.time() - t0, 1)}
            else:
                run_status[name] = {"ok": True, "rows": primary_rows, "sec": round(time.time() - t0, 1)}
        if df is not None and not df.empty:
            frames.append(df)
        if run_status[name]["ok"]:
            state.setdefault("last_success", {})[name] = date.today().isoformat()
    if slot == "open":
        for name, fn in (("fred", lambda: store.upsert("fred", fred_csv.fetch(), ["series", "date"])),
                         ("treasury_dts", lambda: store.upsert(
                             "outlays", treasury_dts.fetch(_since(state, "treasury_dts")),
                             ["record_date", "category"]))):
            try:
                fn()
                state.setdefault("last_success", {})[name] = date.today().isoformat()
                run_status[name] = {"ok": True}
            except Exception as exc:
                run_status[name] = {"ok": False, "error": str(exc)[:300]}
    if slot == "close":
        try:
            if close_session is not None:
                run_status["prices"] = scheduled_close_prices(prices, close_session)
            else:
                update_prices(prices, period="10d")
                run_status["prices"] = {"ok": True}
        except Exception as exc:
            log.error("Kapanış fiyat işlemi başarısız: %s", str(exc)[:300])
            run_status["prices"] = {"ok": False, "error": str(exc)[:300]}
    return pd.concat([f for f in frames if f is not None and not f.empty], ignore_index=True) if frames else pd.DataFrame()


def usually_has_rows(name: str) -> bool:
    """Son çalışmalarda bu kaynak çoğunlukla veri getirdiyse, boş yanıt şüphelidir."""
    runs = store.read("runs")
    if runs.empty:
        return True
    n = got = 0
    for s in runs[runs["slot"] != "weekly"].tail(10)["status"]:
        try:
            v = json.loads(s).get(name, {})
        except (TypeError, ValueError):
            continue
        if isinstance(v, dict) and "rows" in v:
            n += 1
            got += int(v["rows"] or 0) > 0
    return n == 0 or got / n >= 0.5


def update_company_sic(status: dict, limit: int = 400) -> None:
    """SEC'te teşvik ifadesi geçen şirketlerin SIC sektörünü önbelleğe alır (kalıcı bağ denetimi)."""
    from .sources import sec_edgar
    ev = store.read("events")
    if ev.empty:
        return
    ciks = set()
    for x in ev.loc[ev["source"] == "sec_edgar", "extra"].dropna():
        try:
            c = json.loads(x).get("cik")
        except ValueError:
            c = None
        if c:
            ciks.add(str(c))
    have = store.read("company_sic")
    done = set(have["cik"].astype(str)) if not have.empty else set()
    todo = sorted(ciks - done)[:limit]
    if todo:
        new = sec_edgar.company_sic(todo)
        store.upsert("company_sic", new, ["cik", "ticker"])
    status["company_sic"] = {"ok": True, "new": len(todo)}


def price_tickers(extra_limit: int | None = None) -> list[str]:
    cfg = sources()
    base = list(cfg["sector_etfs"].values()) + [cfg["benchmark"]]
    exp = store.read("company_exposure")
    extra = exp["ticker"].dropna().astype(str).head(extra_limit or cfg["prices"]["max_extra_tickers"]).tolist() if not exp.empty else []
    universe = store.read("universe")
    universe_limit = int(cfg.get("sector_confluence", {}).get("max_universe_tickers", 0))
    if universe_limit and not universe.empty and {"ticker", "sector"}.issubset(universe.columns):
        by_sector = [group["ticker"].dropna().astype(str).drop_duplicates().sort_values().tolist()
                     for _, group in universe.groupby("sector", sort=True)]
        selected = []
        for offset in range(max((len(group) for group in by_sector), default=0)):
            for group in by_sector:
                if offset < len(group):
                    selected.append(group[offset])
                    if len(selected) == universe_limit:
                        break
            if len(selected) == universe_limit:
                break
        extra += selected
    # Kanıt motoru için: doğrudan olayı olan tüm şirketler (en yeni olaylar önce).
    ev = store.read("events")
    if not ev.empty:
        t = ev[ev["tickers"].fillna("").astype(str) != ""].sort_values("date", ascending=False)["tickers"]
        seen = list(dict.fromkeys(x.strip() for v in t.astype(str) for x in v.split(",") if x.strip()))
        extra += seen[:cfg["prices"].get("max_event_tickers", 500)]
    from . import investments
    return sorted(set(base + extra + investments.tickers() + insiders.tickers()))


def update_prices(prices_mod, period: str, *, close_session: date | None = None) -> pd.DataFrame:
    tickers = price_tickers()
    options = {}
    if close_session is not None:
        benchmark = sources()["benchmark"]
        tickers = [benchmark] + [ticker for ticker in tickers if ticker != benchmark]
        options["required_close"] = (benchmark, close_session.isoformat())
    df = prices_mod.fetch(tickers, period=period, **options)
    if not df.empty:
        df = df.copy()
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        if close_session is not None and not close_price_receipt(df, close_session)["ok"]:
            # Do not let a bad or conflicting fetched quote overwrite an
            # already saved exact-session benchmark.
            df = df.loc[~_exact_benchmark_mask(df, close_session)]
        df = df.dropna(subset=["close"])
        store.upsert("prices", df, ["date", "ticker"])
    return df


# ---------------------------------------------------------------- işleme

def _first_seen_utc(now_utc: datetime | None = None) -> str:
    """UTC timestamp for the first time Radar observes a newly ingested event."""
    now = now_utc or datetime.now(ZoneInfo("UTC"))
    if now.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    return now.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")


def process(raw: pd.DataFrame, run_id: str, asof: date, slot: str, run_status: dict,
            write_ledger: bool) -> None:
    labels = load_labels()
    clf = Classifier()
    old = store.read("events")
    old_ids = set(old["event_id"].astype(str)) if not old.empty else set()
    if raw is not None and not raw.empty:
        raw = raw.copy()
        # run_id is America/New_York for logs; never reuse it as a UTC market timestamp.
        raw["known_at"] = raw["known_at"].replace("", None).fillna(_first_seen_utc())
        if old_ids:  # ilk görülme zamanı korunur (geriye dönük test sızıntısını önler)
            first_seen = dict(zip(old["event_id"].astype(str), old["known_at"].astype(str)))
            raw["known_at"] = [first_seen.get(str(i), k) for i, k in zip(raw["event_id"], raw["known_at"])]
        cls, review = classify_and_match(raw, labels, clf)
        if auto_fix(cls, review, store.read("universe"), run_status):   # hata bulunduysa düzeltilmiş etiketle tekrar
            cls, review = classify_and_match(raw, load_labels(), clf)
        if not review.empty:
            store.upsert("review_queue", review, "recipient_norm")
        prune_review_queue()
        events = store.upsert("events", cls, "event_id")
        new_events = cls[~cls["event_id"].astype(str).isin(old_ids)]
    else:
        events, new_events = old, pd.DataFrame()
    # İlgisiz olayları 120 günden sonra at (depo küçük kalır, eğitim negatifleri kalır).
    if not events.empty:
        d = pd.to_datetime(events["date"], errors="coerce")
        rel = events["relevant"].astype(str).str.lower().isin(["true", "1"])
        keep = rel | (d > pd.Timestamp(asof) - pd.Timedelta(days=120))
        if (~keep).any():
            events = events[keep]
            store.write("events", events)
    run_status["events_total"] = int(len(events))
    run_status["events_new"] = int(len(new_events))
    score_and_report(events, new_events, run_id, asof, write_ledger)


def score_and_report(events: pd.DataFrame, new_events: pd.DataFrame, run_id: str, asof: date,
                     write_ledger: bool) -> None:
    state = learn.load_state()
    rel = events[events["relevant"].astype(str).str.lower().isin(["true", "1"])] if not events.empty else events
    regime_mult, regime_info = scoring.regime_multiplier(store.read("fred"))
    dts_mult, mom = scoring.dts_sector_momentum(store.read("outlays"))
    prev = store.read("scores_latest")
    from .settings import priors as _pri
    from .sources import bea_io
    sp = _pri().get("spillover", {})
    io_T = bea_io.transform(store.read("io_matrix"), float(sp.get("weight", 0.5))) if sp.get("enabled", True) else None
    scores, prog, ev_params = scoring.simulate(rel, asof, state, regime_mult, dts_mult, io_T=io_T)
    if not scores.empty:
        scores.insert(0, "asof", asof.isoformat())
        scores.insert(0, "run_id", run_id)
        store.write("scores_latest", scores)
        store.append("scores_history", scores[["run_id", "asof", "sector", "horizon_days", "p10", "p50", "p90", "score"]])
    if not prog.empty:
        store.write("program_impacts", prog)
    exp = scoring.company_exposure(ev_params, store.read("universe"))
    if not exp.empty:
        store.write("company_exposure", exp)
    if not mom.empty:
        store.write("dts_momentum", mom)
    al = alerts.build(new_events, scores, prev, run_id)
    if not al.empty:
        store.append("alerts", al)
        alerts.notify_github(al, run_id)
    # Kanıt rozetleri (arayüz) ve Telegram: yalnızca etkisi kanıtlanmış haber türleri bildirilir.
    signals = evidence.annotate(events, store.read("evidence"))
    if not signals.empty:
        store.write("event_signals", signals)
        new_ids = set(new_events["event_id"].astype(str)) if new_events is not None and not new_events.empty else set()
        telegram.notify(signals, new_ids, run_id)
    if write_ledger and not scores.empty:
        learn.write_ledger(store.read("scores_history"), asof.isoformat(), state, __version__)
    store.save_json("context", {"run_id": run_id, "asof": asof.isoformat(), "regime": regime_info,
                                "dts_multipliers": dts_mult, "version": __version__,
                                "spillover": "açık (BEA I-O)" if io_T is not None else "kapalı (yalnızca doğrudan etki)",
                                "drift": learn.program_psi(events, asof),
                                "telegram": {"enabled": telegram.enabled(),
                                             "notify_statuses": telegram.cfg().get("notify_statuses", ["proven"])}})


# ---------------------------------------------------------------- komutlar

def cmd_slot(args) -> None:
    state = store.load_json("state")
    scheduled = getattr(args, "scheduled", False)
    now_utc = datetime.now(ZoneInfo("UTC"))
    now_et = now_utc.astimezone(ZoneInfo(sources()["schedule"]["timezone"]))
    if scheduled:
        if args.force or args.slot == "auto":
            raise ValueError("Scheduled Radar requires a named slot and cannot be forced")
        slot = args.slot
        report = store.load_json("last_run") if slot == "close" else {}
        queued = os.environ.get("RADAR_QUEUED_AT")
        queued_at = datetime.fromisoformat(queued) if queued else None
        outcome = scheduled_slot_status(slot, state, report, now_utc, queued_at=queued_at)
        log.info("Radar scheduled slot %s: %s (%s)", slot, outcome, now_et.date())
        slot_outputs(slot=slot, schedule_status=outcome, session=now_et.date().isoformat(),
                     started_at=now_et.isoformat(timespec="seconds"))
        if outcome != "DUE":
            if outcome in {"OUTSIDE_WINDOW", "STALE_TRIGGER"}:
                raise SystemExit(75)
            return
        slot_outputs(attempted="true")
    else:
        slot = resolve_slot(args.slot, args.force, state, now_utc)
        if slot is None:
            log.info("Bu tetikleme için çalışacak slot yok (saat penceresi dışında veya zaten tamamlandı).")
            return
    run_id = now_et.strftime("%Y-%m-%dT%H:%M") + f"_{slot}"
    log.info("Slot başlıyor: %s", run_id)
    run_status: dict = {}
    close_ready = False
    t0 = time.time()
    try:
        scheduled_close = scheduled and slot == "close"
        if scheduled_close:
            raw = ingest(slot, state, run_status, close_session=now_et.date())
        else:
            raw = ingest(slot, state, run_status)
        close_ready = slot == "close" and (not scheduled_close or run_status.get("prices", {}).get("ok") is True)
        process(raw, run_id, now_et.date(), slot, run_status, write_ledger=close_ready)
        investments.collect(_since(state, "corp_invest"), run_status)
        if run_status.get("corp_invest", {}).get("ok"):
            state.setdefault("last_success", {})["corp_invest"] = date.today().isoformat()
        if close_ready:
            learn.resolve_ledger(store.read("prices"))
            try:
                evidence.refresh()
                run_status["evidence"] = {"ok": True}
                investments.refresh()
                try:
                    insiders.refresh()
                    basket.refresh()
                    trade.refresh()
                except Exception as exc:
                    log.warning("Ek kanıt katmanları: %s", exc)
                try:
                    confluence = sector_confluence.refresh()
                    run_status["sector_confluence"] = {
                        "ok": True, "events": len(store.read("sector_confluence_events")),
                        "strategies": len(confluence)}
                except Exception as exc:
                    run_status["sector_confluence"] = {"ok": False, "error": str(exc)[:300]}
                    log.error("Teşvik + yatırım kesişimi: %s", exc)
                registry = research.refresh()
                run_status["research"] = {"hypotheses": len(registry),
                                          "confirmed": int((registry["status"] == "confirmed").sum()) if not registry.empty else 0}
                trade.refresh_plans()
                telegram.notify_investments(store.read("invest_evidence"), store.read("invest_signals"), run_id)
            except Exception as exc:
                log.error("Kanıt motoru: %s", exc)
                run_status["evidence"] = {"ok": False, "error": str(exc)[:300]}
        ok = not (scheduled and slot == "close" and not close_ready)
    except Exception:
        log.error(traceback.format_exc())
        run_status["fatal"] = traceback.format_exc()[-800:]
        ok = False
    if ok or not scheduled:
        done = state.setdefault("slots_done", {}).setdefault(now_et.date().isoformat(), [])
        if slot not in done:
            done.append(slot)
        state["slots_done"] = dict(sorted(state["slots_done"].items())[-10:])
    elif slot == "close" and run_status.get("prices", {}).get("session"):
        # A fresh quote is not a completed slot if later required work failed.
        run_status["prices"] = {"ok": False, "expected_session": now_et.date().isoformat(),
                                "error": "Closing slot did not complete"}
    store.save_json("state", state)
    store.append("runs", pd.DataFrame([{"run_id": run_id, "slot": slot, "ok": ok, "seconds": round(time.time() - t0, 1),
                                        "status": json.dumps(run_status, default=str)}]))
    run_status["quality"] = autolabel.data_checks(store.read("runs"), store.read("prices"), store.read("review_queue"))
    diagnostics.write(f"slot_{slot}", run_status)
    if scheduled and slot == "close" and ok and not _has_close_receipt(
        store.load_json("last_run"), now_et.date().isoformat()
    ):
        log.error("Closing receipt was not persisted")
        ok = False
    if scheduled:
        if ok:
            result = "COMPLETE"
        elif run_status.get("fatal"):
            result = "PIPELINE_FAILED"
        elif slot == "close" and not close_ready:
            result = "CLOSE_PRICE_UNVERIFIED"
        else:
            result = "RECEIPT_NOT_PERSISTED"
        slot_outputs(slot_result=result)
    telegram.health(run_id, run_status, ok)
    if not ok:
        raise SystemExit(1)


def cmd_weekly(args) -> None:
    from .sources import etf_holdings, prices, sec_edgar
    status: dict = {}
    try:
        uni = etf_holdings.fetch_universe()
        try:
            sec = sec_edgar.company_tickers()
            from .universe_observations import record, health
            try:
                archive=store.load_json("sec_directory_observations")
                result=record(archive,store.utcnow().date().isoformat(),
                              [str(s)+":"+str(cik) for s,cik in zip(sec["ticker"],sec["cik"])],retain=True)
                store.save_json("sec_directory_observations",archive)
                status["sec_directory_observation"]={**health(archive),"status":result}
            except (OSError,ValueError,TypeError) as exc:
                status["sec_directory_observation"]={"status":"OBSERVATION_UNAVAILABLE","error":type(exc).__name__}
            uni = pd.concat([uni, sec[~sec["ticker"].isin(set(uni["ticker"]))][["ticker", "name"]]], ignore_index=True)
        except Exception as exc:
            status["sec_tickers"] = str(exc)[:200]
        if len(uni) > 100:
            store.write("universe", uni)
        status["universe"] = len(uni)
    except Exception as exc:
        status["universe_error"] = str(exc)[:300]
    try:
        update_company_sic(status)
    except Exception as exc:
        status["company_sic"] = {"ok": False, "error": str(exc)[:300]}
    try:
        update_prices(prices, period=sources()["prices"]["history_period"])
    except Exception as exc:
        status["prices_error"] = str(exc)[:300]
    try:
        from .sources import bea_io
        io = bea_io.fetch()
        if not io.empty:
            store.write("io_matrix", io)
            status["bea_io"] = {"ok": True, "year": str(io["bea_year"].iloc[0])}
        else:
            status["bea_io"] = {"ok": False, "reason": "BEA_API_KEY yok"}
    except Exception as exc:
        log.warning("BEA girdi-çıktı alınamadı: %s", exc)
        status["bea_io"] = {"ok": False, "error": str(exc)[:300]}
    try:
        weekly_learning(status)
        status["learning"] = {"ok": True}
    except Exception as exc:
        log.error(traceback.format_exc())
        status["learning"] = {"ok": False, "error": str(exc)[:300]}
    store.append("runs", pd.DataFrame([{"run_id": datetime.now().strftime("%Y-%m-%dT%H:%M") + "_weekly",
                                        "slot": "weekly", "ok": True, "seconds": 0,
                                        "status": json.dumps(status, default=str)}]))
    diagnostics.write("weekly", status)
    telegram.health("haftalık öğrenme", status, True)


def weekly_learning(status: dict) -> None:
    events, labels = store.read("events"), load_labels()
    prices_df = store.read("prices")
    state = learn.load_state()
    learn.resolve_ledger(prices_df)
    state, metrics = learn.evaluate_and_calibrate(state)
    es = learn.event_study(events, prices_df)
    if not es.empty:
        store.upsert("event_study", es, ["event_id", "ticker"])
        state = learn.update_program_efficacy(state, store.read("event_study"))
    if not events.empty:
        status["classifier"] = train(events, labels)
        # Yeni modelle tüm olayları yeniden sınıflandır ve yeniden eşleştir.
        base_cols = [c for c in events.columns if c not in
                     ("program", "program_name", "incentive_type", "sector_weights", "confidence", "relevance_prob",
                      "relevant", "method", "match_score", "match_method")]
        recl, review = classify_and_match(events[base_cols], labels)
        if auto_fix(recl, review, store.read("universe"), status):
            recl, review = classify_and_match(events[base_cols], load_labels())
        store.write("review_queue", review)
        store.write("events", recl)
    ev = evidence.refresh()
    status["evidence"] = {} if ev.empty else ev[ev["level"] == "program_kind"]["status"].value_counts().to_dict()
    try:
        inv = investments.refresh()
        status["corp_invest_evidence"] = {"ok": True, **({} if inv.empty else inv["status"].value_counts().to_dict())}
    except Exception as exc:
        status["corp_invest_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        status["insider_sync"] = insiders.sync(years=1, budget_minutes=10)
        ins = insiders.refresh()
        status["insider_evidence"] = {"ok": True, **({} if ins.empty else ins["status"].value_counts().to_dict())}
    except Exception as exc:
        status["insider_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        bk = basket.refresh()
        status["basket_evidence"] = {"ok": True, **({} if bk.empty else bk["status"].value_counts().to_dict())}
    except Exception as exc:
        status["basket_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        trade.refresh()
    except Exception as exc:
        status["trade_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        confluence = sector_confluence.refresh()
        status["sector_confluence"] = {"ok": True, "events": len(store.read("sector_confluence_events")),
                                       "strategies": len(confluence)}
    except Exception as exc:
        status["sector_confluence"] = {"ok": False, "error": str(exc)[:300]}
    registry = research.refresh()
    status["research"] = {"hypotheses": len(registry),
                          "confirmed": int((registry["status"] == "confirmed").sum()) if not registry.empty else 0}
    trade.refresh_plans()
    telegram.weekly_summary(ev)
    state["history"] = (state.get("history", []) + [{"date": date.today().isoformat(),
                        "calibration": state["calibration"], "n_program_eff": len(state["program_efficacy"])}])[-104:]
    store.save_json("model_state", state)
    status["metrics_rows"] = 0 if metrics is None else len(metrics)


def cmd_history(args) -> None:
    """Geçmiş veriyle kanıt tablosunu doldurur (backtest). Adımlar: olaylar → SIC → fiyatlar → kanıt."""
    from . import history
    from .sources import etf_holdings, prices
    status: dict = {}
    try:
        universe = etf_holdings.fetch_universe()
        if len(universe) > 100:
            store.write("universe", universe)
        status["universe"] = {"ok": True, "tickers": len(universe)}
    except Exception as exc:
        status["universe"] = {"ok": False, "error": str(exc)[:300]}
    try:
        status["history"] = history.run(years=args.years, budget_minutes=args.budget)
    except Exception as exc:
        log.error(traceback.format_exc())
        status["history"] = {"ok": False, "error": str(exc)[:300]}
    try:
        status["corp_invest_history"] = investments.backfill(years=args.years, budget_minutes=min(40.0, args.budget / 3))
    except Exception as exc:
        status["corp_invest_history"] = {"ok": False, "error": str(exc)[:300]}
    try:
        status["insider_sync"] = insiders.sync(years=args.years, budget_minutes=min(20.0, args.budget / 6))
    except Exception as exc:
        status["insider_sync"] = {"ok": False, "error": str(exc)[:300]}
    try:
        update_company_sic(status, limit=1500)
    except Exception as exc:
        status["company_sic"] = {"ok": False, "error": str(exc)[:300]}
    try:
        update_prices(prices, period=f"{int(args.years) + 2}y")
        status["prices"] = {"ok": True}
    except Exception as exc:
        status["prices"] = {"ok": False, "error": str(exc)[:300]}
    ev = evidence.refresh()
    status["evidence"] = {} if ev.empty else ev[ev["level"] == "program_kind"]["status"].value_counts().to_dict()
    try:
        inv = investments.refresh()
        status["corp_invest_evidence"] = {"ok": True, **({} if inv.empty else inv["status"].value_counts().to_dict())}
    except Exception as exc:
        status["corp_invest_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        ins = insiders.refresh()
        status["insider_evidence"] = {"ok": True, **({} if ins.empty else ins["status"].value_counts().to_dict())}
    except Exception as exc:
        status["insider_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        bk = basket.refresh()
        status["basket_evidence"] = {"ok": True, **({} if bk.empty else bk["status"].value_counts().to_dict())}
    except Exception as exc:
        status["basket_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        tr = trade.refresh()
        status["trade_evidence"] = {"ok": True, **({} if tr.empty else tr["status"].value_counts().to_dict())}
    except Exception as exc:
        status["trade_evidence"] = {"ok": False, "error": str(exc)[:300]}
    try:
        confluence = sector_confluence.refresh()
        status["sector_confluence"] = {"ok": True, "events": len(store.read("sector_confluence_events")),
                                       "strategies": len(confluence)}
    except Exception as exc:
        status["sector_confluence"] = {"ok": False, "error": str(exc)[:300]}
    registry = research.refresh()
    status["research"] = {"hypotheses": len(registry),
                          "confirmed": int((registry["status"] == "confirmed").sum()) if not registry.empty else 0}
    trade.refresh_plans()
    if not ev.empty:
        sig = evidence.annotate(store.read("events"), ev)
        if not sig.empty:
            store.write("event_signals", sig)
    history.report(status)
    diagnostics.write("history", status)
    telegram.health("geçmiş veri yüklemesi (history)", status, True)


def cmd_review(args) -> None:
    """İnceleme kuyruğu: listele, onayla (adayı kabul et) veya reddet (şirket değil)."""
    rq = store.read("review_queue")
    if rq.empty:
        print("İnceleme kuyruğu boş.")
        return
    rq = rq.assign(_amt=pd.to_numeric(rq.get("amount_usd"), errors="coerce").fillna(0)).sort_values("_amt", ascending=False)
    if args.action == "list":
        for r in rq.head(args.limit).to_dict("records"):
            print(f"{r['recipient_norm']} | aday: {r['candidate']} | skor: {r['score']} | ${r['_amt']:,.0f}")
        print(f"Toplam: {len(rq)}")
        return
    known = set(rq["recipient_norm"].astype(str))
    targets = [t for t in args.names if t in known]
    for t in set(args.names) - set(targets):
        print(f"Kuyrukta yok: {t}")
    ts = datetime.now().isoformat(timespec="seconds")
    p = store_dir() / "labels" / "labels.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    needs_nl = p.exists() and p.stat().st_size > 0 and not p.read_bytes().endswith(b"\n")
    with open(p, "a", encoding="utf-8") as f:
        if needs_nl:
            f.write("\n")
        for r in rq[rq["recipient_norm"].astype(str).isin(targets)].to_dict("records"):
            ticker = str(r["candidate"]) if args.action == "approve" else "NONE"
            f.write(json.dumps({"kind": "entity", "recipient_norm": str(r["recipient_norm"]), "ticker": ticker,
                                "ts": ts, "by": "user"}, ensure_ascii=False) + "\n")
    prune_review_queue()
    print(f"{len(targets)} kayıt {'onaylandı' if args.action == 'approve' else 'reddedildi'}.")


def cmd_demo(args) -> None:
    from . import demo
    demo.build(days=args.days)


def main() -> None:
    ap = argparse.ArgumentParser(prog="radar")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("slot")
    s.add_argument("--slot", default="auto", choices=["auto", "open", "midday", "close"])
    s.add_argument("--force", action="store_true")
    s.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("weekly")
    sub.add_parser("telegram-test")
    h = sub.add_parser("history")
    h.add_argument("--years", type=float, default=5.0)
    h.add_argument("--budget", type=float, default=100.0, help="dakika; dolarsa durur, sonra devam eder")
    rv = sub.add_parser("review", help="belirsiz şirket eşleşmelerini yönet")
    rv.add_argument("action", choices=["list", "approve", "reject"])
    rv.add_argument("names", nargs="*", help="recipient_norm değerleri (approve/reject için)")
    rv.add_argument("--limit", type=int, default=50)
    d = sub.add_parser("demo")
    d.add_argument("--days", type=int, default=420)
    args = ap.parse_args()
    {"slot": cmd_slot, "weekly": cmd_weekly, "demo": cmd_demo,
     "telegram-test": lambda _a: telegram.test(), "history": cmd_history, "review": cmd_review}[args.cmd](args)


if __name__ == "__main__":
    main()
