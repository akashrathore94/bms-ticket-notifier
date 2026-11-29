"""
BMS Ticket Checker — CI/Headless mode for GitHub Actions.
Runs once, checks all configured watches, emails on changes.
State is persisted via a JSON artifact.

Two modes, picked automatically from BMS_URL:
  • Movie mode  — a movie URL:
      https://in.bookmyshow.com/movies/<city>/<movie>/buytickets/ET00478890
    Lists one movie's shows across theatres (filter with BMS_THEATRE).
  • Cinema mode — a cinema URL:
      https://in.bookmyshow.com/cinemas/<city>/<cinema>/buytickets/PVPV/20261129
    Lists every movie and show at that one theatre.

Configure via environment variables or edit the CONFIG below.
"""

import os
import re
import sys
import json
from html import escape
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, field
from urllib.parse import urlparse
import requests
from curl_cffi import requests as cffi_requests

# ──────────────────────────────────────────────────────────────────────
# CONFIGURATION — edit these or set via env vars
# ──────────────────────────────────────────────────────────────────────
CONFIG = {
    # Cinema URL = watch every movie at that theatre.
    # Used when the BMS_URL variable is missing or empty.
    "url": os.getenv("BMS_URL", "").strip() or (
        "https://in.bookmyshow.com/cinemas/national-capital-region-ncr/"
        "pvr-imax-with-laser-priya-delhi/buytickets/PVPU/20261129"
    ),
    "dates": os.getenv("BMS_DATES", ""),          # comma-separated YYYYMMDD, empty = from URL / all bookable
    "theatre": os.getenv("BMS_THEATRE", ""),       # movie mode only: substring filter, empty = all
    "time_period": os.getenv("BMS_TIME", ""),      # e.g. "evening,night", empty = all
    "movie": os.getenv("BMS_MOVIE", ""),           # cinema mode only: movie name filter, empty = all
}

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_TO_EMAIL = os.getenv("RESEND_TO_EMAIL", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "aviiciii@resend.dev")

STATE_FILE = "bms_state.json"

IST = timezone(timedelta(hours=5, minutes=30))
MAX_VENUE_DATES = 10   # cinema mode: max dates fetched per run

# ──────────────────────────────────────────────────────────────────────
# CONSTANTS
# ──────────────────────────────────────────────────────────────────────
AVAIL_STATUS_MAP = {
    "0": ("SOLD OUT",    "🔴"),
    "1": ("ALMOST FULL", "🟡"),
    "2": ("FILLING FAST","🟠"),
    "3": ("AVAILABLE",   "🟢"),
}

DATE_STYLE_MAP = {
    "date-selected": "BOOKABLE",
    "date-disabled": "NOT_OPEN",
    "date-default":  "AVAILABLE",
}

TIME_PERIODS = {
    "morning":   (600, 1200),
    "afternoon": (1200, 1600),
    "evening":   (1600, 1900),
    "night":     (1900, 2400),
}

REGION_MAP = {
    "chennai":    ("CHEN",   "chennai",    "13.056", "80.206", "tf3"),
    "mumbai":     ("MUMBAI", "mumbai",     "19.076", "72.878", "te7"),
    "delhi-ncr":  ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "delhi":      ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "bengaluru":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "bangalore":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "hyderabad":  ("HYD",    "hyderabad",  "17.385", "78.487", "tep"),
    "kolkata":    ("KOLK",   "kolkata",    "22.573", "88.364", "tun"),
    "pune":       ("PUNE",   "pune",       "18.520", "73.856", "te2"),
    "kochi":      ("KOCH",   "kochi",      "9.932",  "76.267", "t9z"),
    "bhimavaram": ("BHIM", "bhimavaram", "16.5449", "81.5212", "tfc"),
    "national-capital-region-ncr": ("NCR", "national-capital-region-ncr", "28.613", "77.209", "ttn"),
}


# ──────────────────────────────────────────────────────────────────────
# DATA
# ──────────────────────────────────────────────────────────────────────
@dataclass
class CatInfo:
    name: str
    price: str
    status: str

@dataclass
class ShowInfo:
    venue_code: str
    venue_name: str
    session_id: str
    date_code: str
    time: str
    time_code: str
    screen_attr: str
    movie: str = ""
    categories: list[CatInfo] = field(default_factory=list)

@dataclass
class DateInfo:
    date_code: str
    status: str


# ──────────────────────────────────────────────────────────────────────
# URL PARSER + REGION RESOLVER
# ──────────────────────────────────────────────────────────────────────
def parse_bms_url(url):
    path = urlparse(url).path.strip("/")
    parts = path.split("/")
    result = {"event_code": None, "date_code": None,
              "region_slug": None, "venue_code": None, "venue_slug": None}
    for p in parts:
        if re.match(r"^ET\d{8,}$", p):
            result["event_code"] = p
        elif re.match(r"^\d{8}$", p):
            result["date_code"] = p
    if "movies" in parts:
        idx = parts.index("movies")
        if idx + 1 < len(parts):
            result["region_slug"] = parts[idx + 1]
    if "cinemas" in parts:
        idx = parts.index("cinemas")
        if idx + 1 < len(parts):
            result["region_slug"] = parts[idx + 1]
        if idx + 2 < len(parts) and parts[idx + 2] != "buytickets":
            result["venue_slug"] = parts[idx + 2]
        if "buytickets" in parts:
            b = parts.index("buytickets")
            if b + 1 < len(parts) and not re.match(r"^\d{8}$", parts[b + 1]):
                result["venue_code"] = parts[b + 1].upper()
    return result


def resolve_region(slug):
    key = (slug or "").lower().strip()
    if key in REGION_MAP:
        return REGION_MAP[key]
    return (key.upper()[:6], key, "0", "0", "")


# ──────────────────────────────────────────────────────────────────────
# BMS API — movie mode
# ──────────────────────────────────────────────────────────────────────
API_URL = (
    "https://in.bookmyshow.com/api/movies-data/v5/"
    "showtimes-by-event/primary-dynamic"
)


def fetch_bms(event_code, date_code, region_code, region_slug,
              lat, lon, geohash):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (
            f"https://in.bookmyshow.com/movies/"
            f"{region_slug}/buytickets/{event_code}/"
        ),
        "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "x-app-code": "WEB",
        "x-platform": "WEB", "x-platform-code": "WEB",
        "x-region-code": region_code,
        "x-region-slug": region_slug,
        "x-geohash": geohash,
        "x-latitude": lat,
        "x-longitude": lon,
        "x-location-selection": "manual",
        "x-lsid": "",
    }
    params = {
        "etCodes": event_code, "appCode": "WEB", "language": os.getenv("BMS_LANGUAGE", ""), "refEventCode": event_code,
        "dateCode": date_code or "",
        "isDesktop": "true",
        "regionCode": region_code,
        "xLocationShared": "false",
        "memberId": "", "lsId": "", "subCode": "",
        "lat": lat, "lon": lon,
    }
    try:
        resp = cffi_requests.get(API_URL, impersonate="chrome", headers=headers,
                            params=params, timeout=15)
        if resp.status_code == 200:
            return resp.json()
        print(f"  HTTP {resp.status_code}")
    except Exception as e:
        print(f"  Request failed: {e}")
    return None


# ──────────────────────────────────────────────────────────────────────
# BMS PAGE — cinema mode
# The cinema page is server-rendered with all showtimes embedded in
# window.__INITIAL_STATE__, so one page fetch per date is enough.
# ──────────────────────────────────────────────────────────────────────
def extract_initial_state(html):
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not m:
        return None
    start = html.find("{", m.end())
    if start == -1:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html, start)
        return obj
    except json.JSONDecodeError:
        return None


def _venue_name_from_url(url):
    parts = urlparse(url).path.strip("/").split("/")
    if "cinemas" in parts:
        idx = parts.index("cinemas")
        if idx + 2 < len(parts) and parts[idx + 2] != "buytickets":
            return parts[idx + 2].replace("-", " ").title()
    return ""


VENUE_API_URL = "https://in.bookmyshow.com/api/v2/mobile/showtimes/byvenue"
IMPERSONATE = ("chrome", "safari", "edge")


def _get_with_fallback(url, headers, params=None, label=""):
    """Try several browser fingerprints; return the first 200 response."""
    for imp in IMPERSONATE:
        try:
            resp = cffi_requests.get(url, impersonate=imp, headers=headers,
                                     params=params, timeout=20,
                                     allow_redirects=True)
        except Exception as e:
            print(f"  {label} [{imp}] request failed: {e}")
            continue
        if resp.status_code == 200:
            return resp
        print(f"  {label} [{imp}] HTTP {resp.status_code}")
    return None


def _normalize_venue_json(j):
    """Turn a raw showtimes-by-venue API response into the page's shape."""
    if not isinstance(j, dict):
        return None
    root = j.get("BookMyShow", j)
    if not isinstance(root, dict):
        return None
    details = root.get("ShowDetails") or []
    first = details[0] if isinstance(details, list) and details else {}
    events = (first.get("Event") if isinstance(first, dict) else None) \
        or root.get("Event") or []
    if not events and not root.get("ShowDatesArray"):
        return None
    return {
        "ShowDatesArray": root.get("ShowDatesArray") or [],
        "showDetailsTransformed": {
            "Event": events,
            "Venues": (first.get("Venues") if isinstance(first, dict)
                       else None) or root.get("Venues"),
        },
    }


def _venue_from_page(region_slug, venue_slug, venue_code, date_code):
    url = (f"https://in.bookmyshow.com/cinemas/{region_slug}/{venue_slug}/"
           f"buytickets/{venue_code}/{date_code}")
    headers = {
        "Accept": ("text/html,application/xhtml+xml,application/xml;"
                   "q=0.9,*/*;q=0.8"),
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": "https://in.bookmyshow.com/",
        "Upgrade-Insecure-Requests": "1",
    }
    resp = _get_with_fallback(url, headers, label="page")
    if not resp:
        return None, ""
    state = extract_initial_state(resp.text)
    if not state:
        print("  page: loaded but no showtime data found in it")
        return None, ""
    queries = (state.get("venueShowtimesFunctionalApi", {})
                    .get("queries", {}))
    q = queries.get(f"getShowtimesByVenue-{venue_code}-{date_code}")
    if not q:
        q = next((v for k, v in queries.items()
                  if k.startswith(f"getShowtimesByVenue-{venue_code}")), None)
    data = (q or {}).get("data") or {}
    return data, _venue_name_from_url(str(resp.url))


def _venue_from_api(region_slug, venue_slug, venue_code, date_code):
    region_code, region_slug_r, lat, lon, geohash = resolve_region(region_slug)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": (f"https://in.bookmyshow.com/cinemas/{region_slug}/"
                    f"{venue_slug}/buytickets/{venue_code}/{date_code}"),
        "x-app-code": "WEB",
        "x-platform": "WEB", "x-platform-code": "WEB",
        "x-region-code": region_code,
        "x-region-slug": region_slug_r,
        "x-geohash": geohash,
        "x-latitude": lat,
        "x-longitude": lon,
        "x-location-selection": "manual",
    }
    params = {"venueCode": venue_code, "dateCode": date_code,
              "regionCode": region_code}
    resp = _get_with_fallback(VENUE_API_URL, headers, params, label="api")
    if not resp:
        return None, ""
    try:
        data = _normalize_venue_json(resp.json())
    except Exception:
        data = None
    if data is None:
        print("  api: response did not contain showtimes")
        return None, ""
    return data, ""


def fetch_venue(region_slug, venue_code, date_code, venue_slug="x"):
    """Returns (data, venue_name) or (None, '').
    Tries the cinema page first, then the JSON API."""
    for source, fn in (("page", _venue_from_page), ("api", _venue_from_api)):
        data, name_hint = fn(region_slug, venue_slug or "x",
                             venue_code, date_code)
        if data is not None:
            print(f"  ✓ {date_code}: loaded via {source}")
            venue_name = ""
            sdt = data.get("showDetailsTransformed") or {}
            venues = sdt.get("Venues") or data.get("Venues")
            if isinstance(venues, list) and venues:
                venues = venues[0]
            if isinstance(venues, dict):
                venue_name = venues.get("VenueName", "")
            venue_name = (venue_name or data.get("VenueName", "")
                          or name_hint
                          or (venue_slug or "").replace("-", " ").title()
                          or venue_code)
            return data, venue_name
    return None, ""


def parse_venue_dates(data):
    dates = []
    for d in data.get("ShowDatesArray") or []:
        dc = str(d.get("DateCode", "")).strip()
        if dc:
            dates.append(DateInfo(
                date_code=dc,
                status="NOT_OPEN" if d.get("isDisabled") else "AVAILABLE",
            ))
    return dates


def _first(*vals, default=""):
    for v in vals:
        if v not in (None, ""):
            return v
    return default


def parse_venue_shows(data, venue_code, venue_name):
    shows = []
    sdt = data.get("showDetailsTransformed") or {}
    events = sdt.get("Event") or data.get("Event") or []
    for ev in events:
        title = ev.get("EventTitle", "")
        for ce in ev.get("ChildEvents") or []:
            label = title or ce.get("EventName", "Unknown")
            extra = ", ".join(x for x in (ce.get("EventLanguage", ""),
                                          ce.get("EventDimension", "")) if x)
            movie = f"{label} ({extra})" if extra else label

            for st in ce.get("ShowTimes") or []:
                show_dt = str(st.get("ShowDateTime", "") or "")
                show = ShowInfo(
                    venue_code=venue_code,
                    venue_name=venue_name,
                    session_id=str(st.get("SessionId", "")),
                    date_code=str(_first(st.get("ShowDateCode"), show_dt[:8])),
                    time=st.get("ShowTime", ""),
                    time_code=str(_first(st.get("ShowTimeCode"), show_dt[8:12])),
                    screen_attr=st.get("Attributes", "") or "",
                    movie=movie,
                )
                show_status = str(_first(st.get("AvailStatus")))
                cats = st.get("Categories") or []
                if cats:
                    for c in cats:
                        show.categories.append(CatInfo(
                            name=str(_first(c.get("PriceDesc"),
                                            c.get("AreaCatCode"), default="Tickets")),
                            price=str(_first(c.get("CurPrice"), default="0")),
                            status=str(_first(c.get("AvailStatus"), show_status)),
                        ))
                else:
                    show.categories.append(CatInfo(
                        name="Tickets",
                        price=str(_first(st.get("MinPrice"), default="0")),
                        status=show_status,
                    ))
                shows.append(show)
    return shows


# ──────────────────────────────────────────────────────────────────────
# PARSERS — movie mode
# ──────────────────────────────────────────────────────────────────────
def parse_movie_info(data):
    info = {"name": "Unknown Movie", "language": ""}
    info["name"] = data.get("data", {}).get("header", {}).get("title", {}).get("text", info["name"])
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") == "horizontal-text-list":
            for item in w.get("data", []):
                for row in item.get("leftText", {}).get("data", []):
                    for c in row.get("components", []):
                        if "•" in c.get("text", ""):
                            info["language"] = c["text"].strip()
    bs = data.get("data", {}).get("bottomSheetData", {})
    for w in bs.get("format-selector", {}).get("widgets", []):
        if w.get("type") == "vertical-text-list":
            for d in w.get("data", []):
                if d.get("styleId") == "bottomsheet-subtitle":
                    info["name"] = d.get("text", info["name"])
    return info


def parse_dates(data):
    dates = []
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") != "horizontal-block-list":
            continue
        for item in w.get("data", []):
            texts = item.get("data", [])
            if len(texts) >= 3:
                style = item.get("styleId", "")
                dates.append(DateInfo(
                    date_code=item.get("id", ""),
                    status=DATE_STYLE_MAP.get(style, "UNKNOWN"),
                ))
    return dates


def parse_shows(data):
    shows = []
    for w in data.get("data", {}).get("showtimeWidgets", []):
        if w.get("type") != "groupList":
            continue
        for g in w.get("data", []):
            if g.get("type") != "venueGroup":
                continue
            for card in g.get("data", []):
                if card.get("type") != "venue-card":
                    continue
                addl = card.get("additionalData", {})
                vname = addl.get("venueName", "Unknown")
                vcode = addl.get("venueCode", "")

                for st in [x for sec in card.get("showtimesSections", []) for x in sec.get("showtimes", [])] + card.get("showtimes", []):
                    sa = st.get("additionalData", {})
                    date_code = str(
                        sa.get("showDateCode", "")
                        or sa.get("dateCode", "")
                    ).strip()
                    if not date_code and re.match(
                            r"^\d{8}", sa.get("cutOffDateTime", "")):
                        date_code = sa["cutOffDateTime"][:8]

                    show = ShowInfo(
                        venue_code=vcode,
                        venue_name=vname,
                        session_id=sa.get("sessionId", ""),
                        date_code=date_code,
                        time=st.get("title", ""),
                        time_code=sa.get("showTimeCode", ""),
                        screen_attr=(st.get("screenAttr", "")
                                     or sa.get("attributes", "")),
                    )
                    for cat in (sa.get("categories") or [{"priceDesc": "Tickets", "curPrice": "0", "availStatus": sa.get("availStatus", "")}]):
                        ca = str(cat.get("availStatus", ""))
                        show.categories.append(CatInfo(
                            name=cat.get("priceDesc", ""),
                            price=cat.get("curPrice", "0"),
                            status=ca,
                        ))
                    shows.append(show)
    return shows


# ──────────────────────────────────────────────────────────────────────
# FILTERING
# ──────────────────────────────────────────────────────────────────────
def filter_shows(shows, theatre_filter, time_periods, date_codes):
    result = []
    kws = [k.strip().lower() for k in theatre_filter.split(",")
           if k.strip()] if theatre_filter else []
    periods = [p.strip().lower() for p in time_periods.split(",")
               if p.strip()] if time_periods else []
    dates_set = set(d.strip() for d in date_codes.split(",")
                    if d.strip()) if date_codes else set()

    for s in shows:
        # Theatre filter
        if kws:
            name_lower = s.venue_name.lower()
            if not any(k in name_lower for k in kws):
                continue

        # Date filter
        if dates_set and s.date_code and s.date_code not in dates_set:
            continue

        # Time period filter
        if periods:
            try:
                tc = int(s.time_code)
            except ValueError:
                tc = 0
            matched = False
            for p in periods:
                if p in TIME_PERIODS:
                    lo, hi = TIME_PERIODS[p]
                    if lo <= tc < hi:
                        matched = True
                        break
            if not matched:
                continue

        result.append(s)
    return result


# ──────────────────────────────────────────────────────────────────────
# STATE (for change detection between runs)
# ──────────────────────────────────────────────────────────────────────
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def _pretty_date(dc):
    try:
        return datetime.strptime(dc, "%Y%m%d").strftime("%a %d %b")
    except ValueError:
        return dc


def build_state(shows, dates, watched_dates=()):
    """Build a comparable state dict."""
    counts = {}
    for s in shows:
        counts[s.date_code] = counts.get(s.date_code, 0) + 1
    watched = {dc: counts.get(dc, 0) for dc in watched_dates}

    show_state = {}
    for s in shows:
        for c in s.categories:
            key = f"{s.venue_code}|{s.session_id}|{s.date_code}|{c.name}"
            show_state[key] = {
                "venue": s.venue_name,
                "movie": s.movie,
                "time": s.time,
                "date": s.date_code,
                "cat": c.name,
                "price": c.price,
                "status": c.status,
            }

    date_state = {
        d.date_code: d.status for d in dates
    }

    return {"shows": show_state, "dates": date_state, "watched": watched}


def detect_booking_opened(old_state, new_state):
    """Watched dates that had no shows last run and have shows now."""
    opened = []
    old_w = old_state.get("watched", {})
    for dc, n in new_state.get("watched", {}).items():
        if n > 0 and not old_w.get(dc):
            opened.append((dc, n))
    return opened


def detect_changes(old_state, new_state):
    changes = [
        f"🎟️ BOOKING OPEN: {_pretty_date(dc)} — {n} show(s)"
        for dc, n in detect_booking_opened(old_state, new_state)
    ]
    if not old_state:
        return changes   # first run: don't list every show as "new"

    # New dates opening
    old_dates = old_state.get("dates", {})
    new_dates = new_state.get("dates", {})
    for dc, status in new_dates.items():
        old_status = old_dates.get(dc)
        if (old_status == "NOT_OPEN"
                and status in ("BOOKABLE", "AVAILABLE")):
            changes.append(f"📅 NEW DATE OPENED: {dc}")

    old_shows = old_state.get("shows", {})
    new_shows = new_state.get("shows", {})

    # New showtimes (one line per show, all its categories together)
    new_by_show = {}
    for key in sorted(set(new_shows) - set(old_shows)):
        s = new_shows[key]
        show_key = key.rsplit("|", 1)[0]          # venue|session|date
        new_by_show.setdefault(show_key, []).append(s)
    for cats in sorted(new_by_show.values(),
                       key=lambda c: (c[0]["date"], c[0]["time"])):
        s = cats[0]
        who = s.get("movie") or s["venue"]
        prices = ", ".join(f"{c['cat']} ₹{c['price']}" for c in cats)
        changes.append(
            f"🆕 NEW SHOW: {who} — {_pretty_date(s['date'])} "
            f"{s['time']} ({prices})"
        )

    # Sold out → available
    for key, new_s in new_shows.items():
        old_s = old_shows.get(key)
        if old_s and old_s["status"] == "0" and new_s["status"] != "0":
            lbl, ico = AVAIL_STATUS_MAP.get(
                new_s["status"], ("UNKNOWN", "⚪")
            )
            who = new_s.get("movie") or new_s["venue"]
            changes.append(
                f"{ico} BACK: {who} {new_s['time']} "
                f"[{new_s['date']}] — {new_s['cat']} → {lbl}"
            )

    return changes


# ──────────────────────────────────────────────────────────────────────
# EMAIL NOTIFICATION (Resend)
# ──────────────────────────────────────────────────────────────────────
def _cat_status_label(status):
    return AVAIL_STATUS_MAP.get(status, ("UNKNOWN", ""))[0]


def _group_label(s):
    """Cinema mode groups by movie; movie mode groups by theatre."""
    return s.movie or s.venue_name


def send_email(subject, changes, shows, movie_info):
    api_key = RESEND_API_KEY.strip()
    to = RESEND_TO_EMAIL.strip()
    frm = RESEND_FROM_EMAIL.strip() or "onboarding@resend.dev"

    if not api_key or not to:
        print("  ⚠️  Skipping email — RESEND_API_KEY or RESEND_TO_EMAIL not set.")
        return

    now_str = datetime.now(IST).strftime("%d %b %Y, %I:%M %p")
    movie_name = movie_info.get("name", "Movie")

    # Build changes HTML
    changes_html = ""
    if changes:
        rows = "".join(
            f'<li style="padding:3px 0;font-size:14px;">{escape(c)}</li>'
            for c in changes
        )
        changes_html = f"""
        <h3 style="margin:0 0 8px 0;font-size:15px;font-weight:bold;color:#333;">
            Changes Detected
        </h3>
        <ul style="margin:0 0 20px 0;padding-left:20px;line-height:1.6;color:#333;">
            {rows}
        </ul>"""

    # Build shows section grouped by movie (cinema mode) or venue (movie mode)
    groups = {}
    for s in shows:
        groups.setdefault(_group_label(s), []).append(s)

    shows_html = ""
    for gname, gshows in groups.items():
        show_rows = ""
        for s in gshows:
            cats = " | ".join(
                f"{escape(c.name)} Rs.{escape(c.price)} ({_cat_status_label(c.status)})"
                for c in s.categories
            )
            fmt = f" [{escape(s.screen_attr)}]" if s.screen_attr else ""
            show_rows += (
                f'<tr>'
                f'<td style="padding:5px 8px;border-bottom:1px solid #ddd;'
                f'font-size:13px;vertical-align:top;white-space:nowrap;">'
                f'{escape(s.date_code)}</td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid #ddd;'
                f'font-size:13px;vertical-align:top;">'
                f'{escape(s.time)}{fmt}</td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid #ddd;'
                f'font-size:13px;vertical-align:top;">'
                f'{cats}</td>'
                f'</tr>'
            )

        shows_html += f"""
        <p style="margin:14px 0 4px 0;font-size:14px;font-weight:bold;color:#333;">
            {escape(gname)}
        </p>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <tr style="background:#f5f5f5;">
                <th style="padding:5px 8px;text-align:left;border-bottom:1px solid #ddd;
                           font-weight:bold;">Date</th>
                <th style="padding:5px 8px;text-align:left;border-bottom:1px solid #ddd;
                           font-weight:bold;">Time</th>
                <th style="padding:5px 8px;text-align:left;border-bottom:1px solid #ddd;
                           font-weight:bold;">Categories</th>
            </tr>
            {show_rows}
        </table>"""

    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px;font-family:Arial,Helvetica,sans-serif;
             font-size:14px;color:#333;background:#fff;">
    <h2 style="margin:0 0 4px 0;font-size:18px;color:#111;">
        BMS Alert: {escape(movie_name)}
    </h2>
    <p style="margin:0 0 20px 0;font-size:13px;color:#666;">
        {escape(now_str)}
    </p>
    <hr style="border:none;border-top:1px solid #ddd;margin:0 0 20px 0;">
    {changes_html}
    <h3 style="margin:0 0 8px 0;font-size:15px;font-weight:bold;color:#333;">
        Current Showtimes
    </h3>
    {shows_html}
    <p style="margin:24px 0 0 0;font-size:12px;color:#999;">
        This is an automated alert from BMS Ticket Notifier.
    </p>
</body>
</html>"""

    # Build plain-text version with full show details
    plain_lines = [subject, "", f"Checked at: {now_str}", ""]
    if changes:
        plain_lines.append("Changes Detected:")
        plain_lines.extend(f"  - {c}" for c in changes)
        plain_lines.append("")
    plain_lines.append("Current Showtimes:")
    for gname, gshows in groups.items():
        plain_lines.append(f"\n{gname}")
        for s in gshows:
            cats = " | ".join(
                f"{c.name} Rs.{c.price} ({_cat_status_label(c.status)})"
                for c in s.categories
            )
            fmt = f" [{s.screen_attr}]" if s.screen_attr else ""
            plain_lines.append(f"  {s.date_code} {s.time}{fmt} - {cats}")
    plain_lines.extend(["", "This is an automated alert from BMS Ticket Notifier."])
    plain = "\n".join(plain_lines)

    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": frm, "to": [to],
                "subject": subject,
                "text": plain, "html": html,
            },
            timeout=15,
        )
        if resp.status_code in (200, 201):
            print(f"  ✅ Email sent to {to}")
        else:
            print(f"  ❌ Resend {resp.status_code}: {resp.text}")
            sys.exit(1)
    except Exception as e:
        print(f"  ❌ Email failed: {e}")
        sys.exit(1)


# ──────────────────────────────────────────────────────────────────────
# MODES
# ──────────────────────────────────────────────────────────────────────
def run_movie_mode(parsed):
    event_code = parsed["event_code"]
    url_date = parsed.get("date_code", "")

    region_code, region_slug_r, lat, lon, geohash = resolve_region(
        parsed["region_slug"]
    )

    raw_dates = CONFIG["dates"].strip()
    if raw_dates:
        date_list = [d.strip() for d in raw_dates.split(",") if d.strip()]
    elif url_date:
        date_list = [url_date]
    else:
        date_list = [""]

    print(f"  Mode: movie  Event: {event_code}  Region: {region_code}  "
          f"Dates: {date_list}")

    all_shows, all_dates = [], []
    movie_info = {"name": "Unknown", "language": ""}

    for dc in date_list:
        data = fetch_bms(event_code, dc, region_code,
                         region_slug_r, lat, lon, geohash)
        if not data:
            print(f"  ⚠️  No data for date {dc or '(default)'}")
            continue
        if movie_info["name"] == "Unknown":
            movie_info = parse_movie_info(data)
        all_dates.extend(parse_dates(data))
        all_shows.extend(parse_shows(data))

    print(f"  🎬 {movie_info['name']}  {movie_info['language']}")
    filtered = filter_shows(all_shows, CONFIG["theatre"],
                            CONFIG["time_period"], CONFIG["dates"])
    return filtered, all_dates, movie_info


def run_venue_mode(parsed):
    venue_code = parsed["venue_code"]
    region_slug = parsed["region_slug"] or "national-capital-region-ncr"
    today = datetime.now(IST).strftime("%Y%m%d")

    requested = [d.strip() for d in CONFIG["dates"].split(",") if d.strip()]
    url_date = parsed.get("date_code") or ""
    first = url_date if url_date and url_date >= today else today

    print(f"  Mode: cinema  Venue: {venue_code}  Region: {region_slug}")
    if requested:
        print(f"  Watching dates: {requested}")

    # First fetch also tells us which dates the cinema has open
    data, venue_name = fetch_venue(region_slug, venue_code, first,
                                   parsed.get("venue_slug"))
    if data is None:
        print("  ❌ BookMyShow blocked every attempt (page and API). "
              "It is likely blocking GitHub's servers for cinema lookups.")
        sys.exit(1)

    all_dates = parse_venue_dates(data)
    all_shows = parse_venue_shows(data, venue_code, venue_name)
    open_dates = sorted(d.date_code for d in all_dates
                        if d.status != "NOT_OPEN")

    # Which other dates to fetch
    if requested and all_dates:
        more = [d for d in requested if d in open_dates and d != first]
        not_open = [d for d in requested if d not in open_dates]
        if not_open:
            print(f"  ⏳ Booking not open yet for: {not_open}")
    elif requested:
        more = [d for d in requested if d != first]
    else:
        more = [d for d in open_dates if d != first]
    more = more[:MAX_VENUE_DATES - 1]
    print(f"  Open dates at cinema: {open_dates}")

    for dc in more:
        d, _ = fetch_venue(region_slug, venue_code, dc,
                           parsed.get("venue_slug"))
        if d is None:
            print(f"  ⚠️  No data for date {dc}")
            continue
        all_shows.extend(parse_venue_shows(d, venue_code, venue_name))

    # Drop duplicates (in case BMS redirected two dates to the same page)
    seen, unique = set(), []
    for s in all_shows:
        k = (s.session_id, s.date_code, s.time, s.movie)
        if k not in seen:
            seen.add(k)
            unique.append(s)
    unique.sort(key=lambda s: (s.date_code, s.time_code, s.movie))

    print(f"  🎬 {venue_name}")
    if not unique and data.get("DownCinemasMessage"):
        print(f"  ℹ️  {data['DownCinemasMessage']}")

    # BMS_THEATRE is ignored here: every show is at this one cinema.
    filtered = filter_shows(unique, "", CONFIG["time_period"],
                            CONFIG["dates"])
    movie_kws = [k.strip().lower() for k in CONFIG["movie"].split(",")
                 if k.strip()]
    if movie_kws:
        filtered = [s for s in filtered
                    if any(k in s.movie.lower() for k in movie_kws)]
    return filtered, all_dates, {"name": venue_name, "language": ""}


# ──────────────────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────────────────
def main():
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now_str}] BMS Ticket Checker — CI mode")

    parsed = parse_bms_url(CONFIG["url"].strip())

    if parsed["venue_code"]:
        filtered, all_dates, info = run_venue_mode(parsed)
    elif parsed["event_code"] and parsed["region_slug"]:
        filtered, all_dates, info = run_movie_mode(parsed)
    else:
        print("  ❌ Invalid BMS_URL. Use a movie URL "
              "(.../movies/<city>/<movie>/buytickets/ET...) or a cinema URL "
              "(.../cinemas/<city>/<cinema>/buytickets/<CODE>/...).")
        sys.exit(1)

    if filtered:
        print(f"  📊 {len(filtered)} showtime(s) after filters")
    else:
        print("  ⏳ No showtimes yet for your filters.")

    # Build state & detect changes (state is saved even with no shows,
    # so the run where shows first appear is detected as "booking open")
    watched = [d.strip() for d in CONFIG["dates"].split(",") if d.strip()]
    new_state = build_state(filtered, all_dates, watched)
    old_state = load_state()
    changes = detect_changes(old_state, new_state)
    save_state(new_state)

    if changes:
        print(f"\n  ⚡ {len(changes)} change(s) detected:")
        for c in changes:
            print(f"     {c}")
        opened = detect_booking_opened(old_state, new_state)
        if opened:
            days = ", ".join(_pretty_date(dc) for dc, _ in opened)
            subject = f"🎟️ Booking open: {info['name']} — {days}"
        elif any(c.startswith("🆕") for c in changes):
            n_new = sum(c.startswith("🆕") for c in changes)
            subject = f"🆕 {n_new} new show(s) at {info['name']}"
        else:
            subject = f"BMS Alert: {info['name']} - {len(changes)} change(s)"
        send_email(subject, changes, filtered, info)
    else:
        print("  ✅ No changes since last check.")

    # Print current status
    print(f"\n  Current status ({len(filtered)} shows):")
    for s in filtered:
        cats = ", ".join(
            f"{c.name}=₹{c.price}({AVAIL_STATUS_MAP.get(c.status, ('?',''))[0]})"
            for c in s.categories
        )
        fmt = f"|{s.screen_attr}" if s.screen_attr else ""
        print(f"    {_group_label(s)} — {s.time}{fmt} [{s.date_code}] — {cats}")

    print("\n  Done.")


if __name__ == "__main__":
    main()
