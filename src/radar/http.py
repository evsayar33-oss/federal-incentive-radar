"""Kibar HTTP istemcisi: ana bilgisayar başına hız sınırı, yeniden deneme, Retry-After desteği."""
from __future__ import annotations

import logging
import random
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests

from .settings import env

log = logging.getLogger("radar.http")

# Saniye cinsinden iki istek arası en kısa süre (resmi limitlerin altında kalır).
MIN_INTERVAL = {
    "efts.sec.gov": 0.15,       # SEC: tüm makineler toplamı 10 istek/sn
    "www.sec.gov": 0.15,
    "data.sec.gov": 0.15,
    "api.gdeltproject.org": 5.5,  # topluluk önerisi: 5 sn'de 1
    "api.congress.gov": 0.8,      # 5.000 istek/saat
    "api.usaspending.gov": 0.5,
    "api.grants.gov": 0.5,
    "api.twelvedata.com": 8.5,  # Basic free tier: <=8 credits/min, one symbol/request
    "www.federalregister.gov": 0.3,
    "api.fiscaldata.treasury.gov": 0.3,
    "fred.stlouisfed.org": 0.6,
    "api.telegram.org": 1.1,      # Telegram: sohbet başına ~1 mesaj/sn
}
# Yavaş yanıt veren ana bilgisayarlar için daha uzun okuma süresi (saniye).
HOST_TIMEOUT = {"api.usaspending.gov": 100}


def _host_timeout(host: str) -> int:
    if host == "api.usaspending.gov":
        from .settings import sources
        return int(sources().get("usaspending", {}).get("timeout_seconds", HOST_TIMEOUT[host]))
    return HOST_TIMEOUT.get(host, 0)


BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

_last_call: dict[str, float] = {}
_session = requests.Session()
# The GDELT fallback and investment collector share this host in one run.
# Do not issue another request to a rate-limited provider from the next collector.
_GOOGLE_NEWS = "news.google.com"
_news_cooldown: tuple[float, requests.Response] | None = None


def _news_pause(response: requests.Response) -> float:
    value = response.headers.get("Retry-After", "").strip()
    try:
        seconds = float(int(value)) if value.isascii() and value.isdigit() else (
            parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        seconds = 0.0
    return max(300.0, seconds)


def research_user_agent() -> str:
    """SEC, 'ad + e-posta' içeren bir User-Agent ister. GitHub Secret: SEC_USER_AGENT."""
    return env("SEC_USER_AGENT", "FederalIncentiveRadar research-bot@example.com")


def request(method: str, url: str, *, params=None, json=None, headers=None,
            timeout: int = 45, retries: int = 4, browser: bool = False) -> requests.Response:
    global _news_cooldown
    host = urlparse(url).netloc
    if host == _GOOGLE_NEWS and _news_cooldown is not None:
        until, previous = _news_cooldown
        if time.monotonic() < until:
            previous.raise_for_status()
        _news_cooldown = None
    timeout = max(timeout, _host_timeout(host))
    h = {"User-Agent": BROWSER_UA if browser else research_user_agent(),
         "Accept-Encoding": "gzip, deflate"}
    if headers:
        h.update(headers)
    last_exc: Exception | None = None
    resp = None
    for attempt in range(retries + 1):
        wait = MIN_INTERVAL.get(host, 0.3) - (time.time() - _last_call.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        _last_call[host] = time.time()
        try:
            resp = _session.request(method, url, params=params, json=json, headers=h, timeout=timeout)
        except requests.RequestException as exc:  # ağ hatası
            last_exc, resp = exc, None
        if resp is not None and resp.status_code < 400:
            return resp
        if host == _GOOGLE_NEWS and resp is not None and resp.status_code == 429:
            _news_cooldown = (time.monotonic() + _news_pause(resp), resp)
            resp.raise_for_status()
        if resp is not None and resp.status_code not in (429, 500, 502, 503, 504):
            resp.raise_for_status()
        retry_after = resp.headers.get("Retry-After") if resp is not None else None
        delay = float(retry_after) if retry_after and retry_after.isdigit() else min(60.0, 2 ** attempt + random.random())
        if delay > 120:   # sunucu saatlerce beklemeyi istiyor (kota doldu) → bekleme, hemen yedeğe geç
            break
        delay = min(delay, 60.0)
        if attempt >= retries:   # son deneme: bekleme ve "tekrar" mesajı yok, hata aşağıda yükseltilir
            break
        # Ara denemeler geçici sayılır (INFO); yalnızca son deneme uyarı üretir.
        # Son deneme değilse veya GDELT 429 (bilinen paylaşılan IP sınırı, yedek var) ise INFO.
        transient = attempt < retries - 1 or (host == "api.gdeltproject.org" and resp is not None
                                              and resp.status_code == 429)
        log.log(logging.INFO if transient else logging.WARNING,
                "%s %s -> %s, %.1fs sonra tekrar", method, host,
                resp.status_code if resp is not None else last_exc, delay)
        time.sleep(delay)
    if resp is not None:
        resp.raise_for_status()
    raise last_exc or RuntimeError(f"İstek başarısız: {url}")


def get_json(url: str, **kw):
    return request("GET", url, **kw).json()


def post_json(url: str, **kw):
    return request("POST", url, **kw).json()
