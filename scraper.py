"""
scraper.py - Open-source multi-stop Google Flights fetcher (no API keys).

How it works
------------
1.  Build a Google Flights search URL. The `tfs` query parameter is a base64
    protobuf message (same open format used by the MIT-licensed `fast-flights`
    project). We encode it with a tiny built-in protobuf writer, so there is no
    dependency on any particular fast-flights version.
2.  Fetch the page:
      * "http"       - plain HTTPS GET (requests) with user-agent rotation
      * "playwright" - headless Chromium render (optional dependency)
      * "auto"       - http first, Playwright fallback when nothing parses
    Every request has retry + exponential back-off + random polite delays.
3.  Parse each result card's accessibility label (aria-label), which Google
    renders as plain English, e.g.
        "From 1530 Canadian dollars round trip total. 2 stops flight with Air
         Canada and Lufthansa. Leaves Toronto Pearson International Airport at
         6:05 PM on Thursday, June 25 and arrives at Chennai International
         Airport at 11:55 PM on Saturday, June 27. Total duration 40 hr 20 min.
         Layover (1 of 2) is a 2 hr 30 min layover at Frankfurt Airport in
         Frankfurt. Layover (2 of 2) is a 4 hr 10 min layover at ..."
    That gives airlines, stops, exact layover airports + durations, times,
    total duration and price without any private API.
4.  Apply the rules: >= N stops, departure-time window, every layover < max,
    price < max, and (round-trip / multi-city) an optional check that the
    return leg can also be flown with >= N stops and short layovers.

Limitations (honest notes)
--------------------------
* Google lists outbound options with the round-trip / multi-city TOTAL price;
  the exact return flight is only chosen on Google's next page. The return-leg
  verification therefore confirms that a compliant return exists on that date
  (and records the best one) rather than binding the exact pair.
* Google can change its HTML at any time; when parsing yields nothing, the raw
  page is saved to logs/last_unparsed.html for troubleshooting.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import random
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable
from urllib.parse import urlencode

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("scraper")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
]

SEAT_CODES = {"economy": 1, "premium-economy": 2, "business": 3, "first": 4}
TRIP_CODES = {"round_trip": 1, "one_way": 2, "multi_city": 3}

CURRENCY_WORDS = {
    "CAD": "Canadian dollars", "USD": "US dollars", "INR": "Indian rupees",
    "EUR": "euros", "GBP": "British pounds",
}


# =========================================================================== #
# Protobuf `tfs` encoder (minimal, dependency-free)
# =========================================================================== #
def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field_varint(num: int, value: int) -> bytes:
    return _varint((num << 3) | 0) + _varint(value)


def _field_bytes(num: int, payload: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(payload)) + payload


@dataclass
class Leg:
    date: str          # YYYY-MM-DD
    origin: str        # IATA
    destination: str   # IATA
    max_stops: int | None = None


def encode_tfs(legs: list[Leg], trip: str = "round_trip", seat: str = "economy", adults: int = 1) -> str:
    """
    message Airport    { string airport = 2; }
    message FlightData { string date = 2; optional int32 max_stops = 5;
                         repeated Airport from_flight = 13; repeated Airport to_flight = 14; }
    message Info       { repeated FlightData data = 3; repeated Passenger passengers = 8 [packed];
                         Seat seat = 9; Trip trip = 19; }
    """
    info = b""
    for leg in legs:
        fd = _field_bytes(2, leg.date.encode())
        if leg.max_stops is not None:
            fd += _field_varint(5, leg.max_stops)
        fd += _field_bytes(13, _field_bytes(2, leg.origin.upper().encode()))
        fd += _field_bytes(14, _field_bytes(2, leg.destination.upper().encode()))
        info += _field_bytes(3, fd)
    info += _field_bytes(8, b"".join(_varint(1) for _ in range(max(1, adults))))  # 1 = ADULT
    info += _field_varint(9, SEAT_CODES.get(seat, 1))
    info += _field_varint(19, TRIP_CODES[trip])
    return base64.b64encode(info).decode()


def build_url(legs: list[Leg], trip: str, seat: str = "economy", adults: int = 1,
              currency: str = "CAD", lang: str = "en", country: str = "CA") -> str:
    params = {"tfs": encode_tfs(legs, trip, seat, adults), "hl": lang, "gl": country, "curr": currency}
    return "https://www.google.com/travel/flights/search?" + urlencode(params)


# =========================================================================== #
# Data model
# =========================================================================== #
@dataclass
class Layover:
    airport: str
    city: str
    minutes: int
    overnight: bool = False
    change_airport: bool = False

    def short(self) -> str:
        city = self.city or self.airport
        return f"{city} {self.minutes // 60}h{self.minutes % 60:02d}" + (" (overnight)" if self.overnight else "")


@dataclass
class Itinerary:
    origin: str
    destination: str
    trip_type: str
    depart_date: str
    return_date: str | None
    return_from: str | None
    airlines: str
    stops: int
    layovers: list[Layover]
    depart_time: str          # "6:05 PM"
    arrive_time: str
    arrive_date_text: str
    duration_min: int | None
    price: float | None
    currency: str
    url: str
    from_airport_name: str = ""
    to_airport_name: str = ""
    return_ok: bool | None = None
    return_info: dict[str, Any] | None = None
    qualifies: bool = False
    reject_reason: str | None = None
    raw_label: str = field(default="", repr=False)

    @property
    def max_layover_min(self) -> int:
        return max((l.minutes for l in self.layovers), default=0)

    @property
    def fare_hash(self) -> str:
        key = "|".join([self.origin, self.destination, self.return_from or "", self.trip_type,
                        self.depart_date, self.return_date or "", self.airlines, str(self.stops),
                        self.depart_time, self.arrive_time,
                        ",".join(f"{l.airport}:{l.minutes}" for l in self.layovers),
                        f"{self.price:.0f}" if self.price is not None else "na", self.currency])
        return hashlib.sha256(key.encode()).hexdigest()[:32]

    def layover_text(self) -> str:
        return " · ".join(l.short() for l in self.layovers) if self.layovers else "-"

    def duration_text(self) -> str:
        if self.duration_min is None:
            return "-"
        return f"{self.duration_min // 60}h {self.duration_min % 60:02d}m"

    def to_record(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("raw_label", None)
        d["layovers"] = [asdict(l) for l in self.layovers]
        d["max_layover_min"] = self.max_layover_min
        d["fare_hash"] = self.fare_hash
        return d


# =========================================================================== #
# Fetching
# =========================================================================== #
class FetchError(RuntimeError):
    pass


class BlockedError(FetchError):
    """Google is showing its 'unusual traffic' / verification page - stop and back off."""


BLOCK_HINT = ("Google is showing an 'unusual traffic' check for this IP. The run was stopped to back off; "
              "the next scheduled run will retry. Reduce origins/return dates or raise the delays if this repeats.")
NO_RESULTS_MARK = "<!-- FDT:NO_RESULTS -->"
_BLOCK_MARKERS = ("/sorry/", "sgsync", "unusual traffic from your computer network")


def _looks_blocked(url: str, text: str = "") -> bool:
    low = (url or "").lower() + " " + (text or "")[:20000].lower()
    return any(m in low for m in _BLOCK_MARKERS) or "<title>verifying...</title>" in low


def _headers() -> dict[str, str]:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-CA,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


_COOKIES = {"CONSENT": "YES+cb.20240101-00-p0.en+FX+000", "SOCS": "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg"}


def fetch_http(url: str, timeout: int = 30) -> str:
    resp = requests.get(url, headers=_headers(), cookies=_COOKIES, timeout=timeout)
    if resp.status_code == 429:
        raise FetchError("HTTP 429 - rate limited by Google")
    if resp.status_code >= 400:
        raise FetchError(f"HTTP {resp.status_code}")
    if "consent.google" in resp.url:
        raise FetchError("Redirected to Google consent page")
    if _looks_blocked(resp.url, resp.text):
        raise BlockedError(BLOCK_HINT)
    return resp.text


def playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def _system_proxy() -> dict[str, str] | None:
    """Chromium ignores HTTP(S)_PROXY env vars - pass the system proxy explicitly (corporate networks)."""
    from urllib.request import getproxies
    proxies = getproxies()
    server = proxies.get("https") or proxies.get("http")
    if not server:
        return None
    cfg = {"server": server}
    if proxies.get("no"):
        cfg["bypass"] = proxies["no"]
    return cfg


RESULT_SELECTOR = "li [aria-label*='flight with']"


class BrowserSession:
    """
    One headless Chromium reused for a whole search run (far faster than a launch per
    query). Each fetch gets a fresh browser context (new cookies + rotated user agent).
    """

    def __init__(self) -> None:
        self._pw = None
        self._browser = None

    def _ensure(self) -> None:
        if self._browser is not None:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise FetchError("Playwright not installed: pip install playwright && "
                             "python -m playwright install chromium") from exc
        self._pw = sync_playwright().start()
        proxy = _system_proxy()
        self._browser = self._pw.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"],
            **({"proxy": proxy} if proxy else {}))
        # Headless Chromium announces itself as "HeadlessChrome", which Google sends straight to a
        # bot check. Use a normal Chrome UA whose major version matches the real engine.
        major = (self._browser.version or "131").split(".")[0]
        self._uas = [
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36",
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36 Edg/{major}.0.0.0",
        ]

    def _wait_for_outcome(self, page, timeout_ms: int) -> str:
        """Poll until result cards, a visible 'no results' message, or a block page appears."""
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            if page.locator(RESULT_SELECTOR).count():
                return "results"
            if _looks_blocked(page.url):
                return "blocked"
            body = page.inner_text("body")[:6000].lower()
            if "unusual traffic" in body:
                return "blocked"
            if "no results returned" in body or "no flights found" in body or "no options matching" in body:
                return "none"
            page.wait_for_timeout(1000)
        return "timeout"

    def fetch(self, url: str, timeout_ms: int = 45000, expand: bool = True) -> str:
        try:
            self._ensure()
            ctx = self._browser.new_context(user_agent=random.choice(self._uas), locale="en-CA",
                                            timezone_id="America/Toronto",
                                            viewport={"width": 1366, "height": 900})
            try:
                page = ctx.new_page()
                page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                for label in ("Accept all", "I agree"):          # cookie consent (EU-style pages)
                    btn = page.get_by_role("button", name=label)
                    if btn.count():
                        btn.first.click()
                        break
                outcome = self._wait_for_outcome(page, timeout_ms)
                if outcome == "blocked":
                    raise BlockedError(BLOCK_HINT)
                if outcome == "none":
                    return NO_RESULTS_MARK + page.content()
                if outcome == "timeout":
                    raise FetchError("Timed out waiting for Google Flights results")
                page.wait_for_timeout(1200)
                if expand:
                    # Google shows ~8 "best" flights; most 2+-stop itineraries are behind this button
                    more = page.locator("button:has-text('more flights'), [role='button']:has-text('more flights')")
                    if more.count():
                        before = page.locator(RESULT_SELECTOR).count()
                        more.first.click()
                        try:
                            page.wait_for_function(
                                f"document.querySelectorAll(\"{RESULT_SELECTOR}\").length > {before}",
                                timeout=15000)
                        except Exception:  # noqa: BLE001
                            pass
                        page.wait_for_timeout(1500)
                return page.content()
            finally:
                ctx.close()
        except FetchError:
            raise
        except Exception as exc:  # playwright.Error, timeouts, crashed browser -> relaunch next time
            self.close()
            raise FetchError(f"Playwright: {str(exc).splitlines()[0]}") from exc

    def close(self) -> None:
        try:
            if self._browser is not None:
                self._browser.close()
            if self._pw is not None:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._browser = self._pw = None


_session: BrowserSession | None = None


class browser_session:
    """`with browser_session():` - share one Chromium across every fetch in the block."""

    def __enter__(self):
        global _session
        self._owner = _session is None
        if self._owner:
            _session = BrowserSession()
        return _session

    def __exit__(self, *exc):
        global _session
        if self._owner and _session is not None:
            _session.close()
            _session = None


def fetch_playwright(url: str, timeout_ms: int = 45000) -> str:
    if _session is not None:
        return _session.fetch(url, timeout_ms)
    with browser_session() as s:
        return s.fetch(url, timeout_ms)


def resolve_mode(cfg: dict[str, Any]) -> str:
    """auto = Playwright when installed (Google now renders results with JavaScript), else plain HTTP."""
    mode = cfg.get("fetch_mode", "auto")
    if mode == "auto":
        return "playwright" if playwright_available() else "http"
    return mode


def polite_sleep(cfg: dict[str, Any]) -> None:
    lo = float(cfg.get("request_delay_min", 4))
    hi = max(lo, float(cfg.get("request_delay_max", 9)))
    time.sleep(random.uniform(lo, hi))


def fetch_with_retry(url: str, cfg: dict[str, Any], mode: str | None = None) -> str:
    mode = mode or resolve_mode(cfg)
    fetcher = fetch_playwright if mode == "playwright" else fetch_http
    retries = int(cfg.get("max_retries", 3))
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return fetcher(url)
        except BlockedError:
            raise  # retrying a bot check only makes it worse - let the caller stop the run
        except (requests.RequestException, FetchError) as exc:
            last = exc
            if attempt == retries:
                break
            wait = (2 ** attempt) * 3 + random.uniform(0, 4)
            log.warning("Fetch attempt %d/%d failed (%s); retrying in %.0fs", attempt, retries, exc, wait)
            time.sleep(wait)
    raise FetchError(f"Giving up after {retries} attempts: {last}")


# =========================================================================== #
# Parsing
# =========================================================================== #
_WS = re.compile(r"[\s   ]+")
RE_PRICE = re.compile(r"From ([\d,]+(?:\.\d+)?)\s")
RE_STOPS = re.compile(r"\b(Nonstop|(\d+) stops?) flight with (.+?)\.(?:\s|$)")
RE_LEAVES = re.compile(
    r"Leaves (.+?) at (\d{1,2}:\d{2} ?[AP]M) on ([A-Za-z]+, [A-Za-z]+ \d{1,2})"
    r" and arrives at (.+?) at (\d{1,2}:\d{2} ?[AP]M) on ([A-Za-z]+, [A-Za-z]+ \d{1,2})")
RE_DURATION = re.compile(r"Total duration ((?:\d+ hr)?\s?(?:\d+ min)?)")
RE_LAYOVER = re.compile(
    r"Layover \((\d+) of (\d+)\) is an? ((?:\d+ hr)?\s?(?:\d+ min)?) (overnight )?layover at (.+?)"
    r"(?: in ([^.]+?))?\.(?= Layover|\s+Transfer|\s+Change|\s+Select|\s+This|\s*$|\s+[A-Z])")


def _norm(text: str) -> str:
    text = _WS.sub(" ", text).strip()
    # protect abbreviations / initials ("St. John's", "John F. Kennedy") from the sentence split
    text = re.sub(r"\b(St|Ste|Mt|Ft|Intl)\. ", r"\1 ", text)
    return re.sub(r"\b([A-Z])\. (?=[A-Z][a-z])", r"\1 ", text)


def parse_minutes(text: str) -> int | None:
    if not text or not text.strip():
        return None
    h = re.search(r"(\d+) hr", text)
    m = re.search(r"(\d+) min", text)
    if not h and not m:
        return None
    return (int(h.group(1)) if h else 0) * 60 + (int(m.group(1)) if m else 0)


def parse_label(label: str) -> dict[str, Any] | None:
    """Parse one Google Flights result-card aria-label. Returns None if not a flight card."""
    t = _norm(label)
    stops_m = RE_STOPS.search(t)
    if not stops_m:
        return None
    stops = 0 if stops_m.group(1) == "Nonstop" else int(stops_m.group(2))
    airlines = stops_m.group(3).replace(" and ", ", ")
    airlines = re.sub(r",\s*,", ",", airlines)

    price = None
    pm = RE_PRICE.search(t)
    if pm:
        try:
            price = float(pm.group(1).replace(",", ""))
        except ValueError:
            price = None

    lv = RE_LEAVES.search(t)
    dur = RE_DURATION.search(t)
    layovers = []
    for m in RE_LAYOVER.finditer(t):
        mins = parse_minutes(m.group(3)) or 0
        airport = m.group(5).strip()
        change = " and " in airport and "change" in t.lower()
        layovers.append(Layover(airport=airport, city=(m.group(6) or "").strip(), minutes=mins,
                                overnight=bool(m.group(4)), change_airport=change))
    return {
        "stops": stops,
        "airlines": airlines,
        "price": price,
        "from_airport_name": lv.group(1) if lv else "",
        "depart_time": lv.group(2) if lv else "",
        "depart_date_text": lv.group(3) if lv else "",
        "to_airport_name": lv.group(4) if lv else "",
        "arrive_time": lv.group(5) if lv else "",
        "arrive_date_text": lv.group(6) if lv else "",
        "duration_min": parse_minutes(dur.group(1)) if dur else None,
        "layovers": layovers,
        "raw_label": t,
    }


def parse_results(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for tag in soup.find_all(attrs={"aria-label": re.compile(r"flight with")}):
        label = tag.get("aria-label", "")
        parsed = parse_label(label)
        if not parsed:
            continue
        key = (parsed["airlines"], parsed["depart_time"], parsed["arrive_time"], parsed["price"],
               tuple((l.airport, l.minutes) for l in parsed["layovers"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(parsed)
    return out


def page_says_no_results(html: str) -> bool:
    """True only when the browser saw a visible 'no results' message (the raw HTML/JS bundle
    contains those phrases on every page, so they can't be searched for directly)."""
    return html.startswith(NO_RESULTS_MARK)


def _save_debug(html: str, name: str = "last_unparsed.html") -> None:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, name), "w", encoding="utf-8") as fh:
            fh.write(html)
    except OSError:
        pass


def fetch_and_parse(url: str, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    mode = resolve_mode(cfg)
    html = fetch_with_retry(url, cfg, mode)
    flights = parse_results(html)
    if not flights and mode == "http" and not page_says_no_results(html):
        log.warning("Plain HTTP returned no parsable flights - Google renders results with JavaScript. "
                    "Install Playwright (pip install playwright && python -m playwright install chromium).")
    if not flights and not page_says_no_results(html):
        _save_debug(html)
        log.warning("No flights parsed from %s (page saved to logs/last_unparsed.html)", url)
    return flights


# =========================================================================== #
# Rules
# =========================================================================== #
def _to_time(s: str) -> datetime | None:
    s = (s or "").strip().upper().replace(" ", "")
    for fmt in ("%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def in_time_window(depart_time: str, after: str, before: str) -> bool:
    t = _to_time(depart_time)
    a, b = _to_time(after), _to_time(before)
    if t is None or a is None or b is None:
        return True  # can't tell -> don't exclude
    if a <= b:
        return a.time() <= t.time() <= b.time()
    return t.time() >= a.time() or t.time() <= b.time()  # window crossing midnight


def leg_meets_stop_layover_rules(p: dict[str, Any], cfg: dict[str, Any]) -> str | None:
    """Return a rejection reason, or None when the leg passes stops + layover rules."""
    min_stops = int(cfg.get("min_stops", 2)) if cfg.get("enforce_min_stops", True) else 0
    if p["stops"] < min_stops:
        return f"{p['stops']} stop(s) < {min_stops}"
    max_lay = float(cfg.get("max_layover_hours", 6)) * 60
    if p["stops"] > 0 and p["layovers"]:
        longest = max(l.minutes for l in p["layovers"])
        if longest >= max_lay:
            return f"layover {longest // 60}h{longest % 60:02d} >= {cfg.get('max_layover_hours')}h"
    elif p["stops"] > 0 and not p["layovers"]:
        return "layover details unavailable"
    return None


def evaluate(it: Itinerary, cfg: dict[str, Any]) -> None:
    p = {"stops": it.stops, "layovers": it.layovers}
    reason = leg_meets_stop_layover_rules(p, cfg)
    if not reason and not in_time_window(it.depart_time, cfg.get("depart_after", "00:00"),
                                         cfg.get("depart_before", "23:59")):
        reason = f"departs {it.depart_time} outside {cfg.get('depart_after')}-{cfg.get('depart_before')}"
    if not reason:
        if it.price is None:
            reason = "no price"
        elif it.price >= float(cfg.get("max_price", 2000)):
            reason = f"price {it.price:,.0f} >= {float(cfg.get('max_price')):,.0f}"
    if not reason and it.trip_type != "one_way" and cfg.get("verify_return_leg", True) and it.return_ok is False:
        reason = "no compliant return leg (stops/layover)"
    it.qualifies = reason is None
    it.reject_reason = reason


# =========================================================================== #
# Search planning & orchestration
# =========================================================================== #
@dataclass
class SearchTask:
    origin: str
    destination: str
    depart_date: str
    return_date: str
    return_from: str          # destination the return leg departs from (open-jaw for multi-city)
    trip_type: str

    def label(self) -> str:
        if self.trip_type == "multi_city":
            return f"{self.origin}->{self.destination} {self.depart_date} | {self.return_from}->{self.origin} {self.return_date}"
        return f"{self.origin}<->{self.destination} {self.depart_date} / {self.return_date}"


def search_origins(cfg: dict[str, Any]) -> list[str]:
    origins: list[str] = []
    if cfg.get("include_home_airport", True):
        origins.append(cfg["home_airport"].upper())
    for code in list(cfg.get("selected_origins", [])) + list(cfg.get("custom_origins", [])):
        code = code.strip().upper()
        if len(code) == 3 and code not in origins:
            origins.append(code)
    return origins


def return_dates(cfg: dict[str, Any]) -> list[str]:
    start = date.fromisoformat(cfg["return_start"])
    end = date.fromisoformat(cfg["return_end"])
    step = max(1, int(cfg.get("return_step_days", 1)))
    out, d = [], start
    while d <= end:
        out.append(d.isoformat())
        d += timedelta(days=step)
    return out


def build_plan(cfg: dict[str, Any]) -> list[SearchTask]:
    trip = cfg.get("trip_type", "round_trip")
    dests = [d.strip().upper() for d in cfg.get("destinations", []) if d.strip()]
    tasks = []
    for origin in search_origins(cfg):
        for dest in dests:
            for rd in return_dates(cfg):
                if trip == "multi_city":
                    ret_froms = dests if cfg.get("open_jaw", True) else [dest]
                    for rf in ret_froms:
                        tasks.append(SearchTask(origin, dest, cfg["outbound_date"], rd, rf, "multi_city"))
                else:
                    tasks.append(SearchTask(origin, dest, cfg["outbound_date"], rd, dest, "round_trip"))
    return tasks


@dataclass
class SearchOutcome:
    itineraries: list[Itinerary]
    queries: int
    errors: list[str]
    blocked: bool = False

    @property
    def deals(self) -> list[Itinerary]:
        return sorted([i for i in self.itineraries if i.qualifies], key=lambda i: i.price or 1e12)


ProgressCB = Callable[[int, int, str], None]


def run_search(cfg: dict[str, Any], progress: ProgressCB | None = None,
               stop_flag: Callable[[], bool] | None = None) -> SearchOutcome:
    tasks = build_plan(cfg)
    currency = cfg.get("currency", "CAD")
    seat = cfg.get("seat", "economy")
    adults = int(cfg.get("adults", 1))
    verify = bool(cfg.get("verify_return_leg", True))
    return_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
    blocked = False
    results: list[Itinerary] = []
    errors: list[str] = []
    queries = 0
    total_steps = len(tasks)

    def check_return(frm: str, to: str, day: str) -> dict[str, Any]:
        nonlocal queries
        key = (frm, to, day)
        if key in return_cache:
            return return_cache[key]
        url = build_url([Leg(day, frm, to)], "one_way", seat, adults, currency)
        polite_sleep(cfg)
        queries += 1
        try:
            legs = fetch_and_parse(url, cfg)
        except BlockedError:
            raise
        except FetchError as exc:
            errors.append(f"return {frm}->{to} {day}: {exc}")
            return_cache[key] = {"ok": None}
            return return_cache[key]
        good = [p for p in legs if leg_meets_stop_layover_rules(p, cfg) is None]
        if good:
            best = min(good, key=lambda p: (p["duration_min"] or 99999))
            info = {"ok": True, "airlines": best["airlines"], "stops": best["stops"],
                    "depart_time": best["depart_time"], "arrive_time": best["arrive_time"],
                    "duration_min": best["duration_min"],
                    "layovers": [asdict(l) for l in best["layovers"]], "options": len(good)}
        else:
            info = {"ok": False if legs else None, "options": 0}
        return_cache[key] = info
        return info

    with browser_session():
        for idx, task in enumerate(tasks, start=1):
            if stop_flag and stop_flag():
                errors.append("Search cancelled")
                break
            if progress:
                progress(idx, total_steps, task.label())
            if task.trip_type == "multi_city":
                legs = [Leg(task.depart_date, task.origin, task.destination),
                        Leg(task.return_date, task.return_from, task.origin)]
            else:
                legs = [Leg(task.depart_date, task.origin, task.destination),
                        Leg(task.return_date, task.destination, task.origin)]
            url = build_url(legs, task.trip_type, seat, adults, currency)
            if queries:
                polite_sleep(cfg)
            queries += 1
            try:
                parsed = fetch_and_parse(url, cfg)
            except BlockedError as exc:
                errors.append(f"STOPPED at {task.label()}: {exc}")
                log.error("Blocked by Google at %s - stopping this run", task.label())
                blocked = True
                break
            except FetchError as exc:
                errors.append(f"{task.label()}: {exc}")
                log.error("%s: %s", task.label(), exc)
                continue

            task_its: list[Itinerary] = []
            for p in parsed:
                it = Itinerary(
                    origin=task.origin, destination=task.destination, trip_type=task.trip_type,
                    depart_date=task.depart_date, return_date=task.return_date,
                    return_from=task.return_from, airlines=p["airlines"], stops=p["stops"],
                    layovers=p["layovers"], depart_time=p["depart_time"], arrive_time=p["arrive_time"],
                    arrive_date_text=p["arrive_date_text"], duration_min=p["duration_min"],
                    price=p["price"], currency=currency, url=url,
                    from_airport_name=p["from_airport_name"], to_airport_name=p["to_airport_name"],
                    raw_label=p["raw_label"],
                )
                evaluate(it, cfg)  # first pass without return info
                task_its.append(it)

            # Only spend a return-leg query when an outbound option already passes everything else
            if verify and any(i.qualifies for i in task_its):
                try:
                    info = check_return(task.return_from, task.origin, task.return_date)
                except BlockedError as exc:
                    errors.append(f"STOPPED at return check for {task.label()}: {exc}")
                    log.error("Blocked by Google during return check - stopping this run")
                    info = {"ok": None}
                    blocked = True
                for it in task_its:
                    it.return_ok = info.get("ok")
                    it.return_info = info
                    evaluate(it, cfg)
            results.extend(task_its)
            if blocked:
                break
            log.info("%s -> %d flights, %d deals", task.label(), len(task_its), sum(i.qualifies for i in task_its))

    return SearchOutcome(itineraries=results, queries=queries, errors=errors, blocked=blocked)


if __name__ == "__main__":
    # Quick manual test:  python scraper.py YYZ MAA 2027-06-25 2027-09-01
    import json
    import sys

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    o, d, dep, ret = (sys.argv[1:5] + ["YYZ", "MAA", "2027-06-25", "2027-09-01"][len(sys.argv[1:5]):])
    u = build_url([Leg(dep, o, d), Leg(ret, d, o)], "round_trip")
    print(u)
    rows = fetch_and_parse(u, {"fetch_mode": "auto", "max_retries": 2})
    for r in rows[:10]:
        print(json.dumps({k: v for k, v in r.items() if k != "raw_label"}, default=str))
    print(f"{len(rows)} flights parsed")
