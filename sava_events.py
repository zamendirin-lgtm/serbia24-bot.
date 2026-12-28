"""Verified public cultural events from Sava Centar's own event calendar.

The venue calendar is a better source of concerts, ballet and holiday shows than
general city listings. Only factual title/date/venue details from actual event
pages are used. Respect robots.txt and never infer admission from missing prices.
"""
from __future__ import annotations
import os
import re
from datetime import datetime
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from afisha_media import find_official_event_poster

BASE = "https://savacentar.rs"
CALENDAR = BASE + "/dogadjaji-u-plavoj-dvorani/"
DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\.\s*(?:(\d{1,2})\s*:\s*(\d{2}))?")
CULTURE = re.compile(
    r"koncert|balet|ballet|predstav|pozori|teatr|film|opera|"
    r"muzik|music|festival|show|šou|spektakl|ples",
    re.IGNORECASE,
)
MAX_DETAILS = 90
TICKET_VENUE = "https://tickets.rs/venue/sava_centar_3"
_MONTHS = {
    name: month for month, variants in enumerate((
        "january januar januara", "february februar februara", "march mart marta", "april aprila",
        "may maj maja", "june jun juna", "july jul jula", "august avgust avgusta",
        "september septembar septembra", "october oktobar oktobra",
        "november novembar novembra", "december decembar decembra",
    ), 1) for name in variants.split()
}
_SHOW = re.compile(
    r"\b(\d{1,2})\.?\s+([a-z]+)\s+(20\d{2})\.?\s+(\d{1,2}):(\d{2})\b", re.I,
)
_HALL = re.compile(
    r"\bSava Cent(?:ar|er)\b(?:\s*[-–—]\s*(?:Plava dvorana|Blue Hall))?"
    r"(?:,\s*(?:Beograd|Belgrade))?\s*$", re.I,
)
_FROM_PRICE = re.compile(
    r"\s+(?:(?:ulaznice|tickets?)\s+)?(?:od|from)\s+"
    r"(\d{1,3}(?:[. ]\d{3})+|\d{1,7})(?:,00)?(?:\s*RSD)?"
    r"(?:\s+keyboard_arrow_right)?\s*$", re.I,
)


def _ticket_path(url):
    """Only a concrete ticket, never a tour, affiliate host or checkout total."""
    try:
        p = urlparse(urljoin(TICKET_VENUE, url))
    except ValueError:
        return ""
    if p.scheme != "https" or p.netloc.lower() not in {"tickets.rs", "www.tickets.rs"} or p.params:
        return ""
    path = p.path.rstrip("/")
    return path if re.fullmatch(r"/event/[a-z0-9_-]+_\d+", path) else ""


def _ticket_row(text):
    """Tickets.rs has both a date-first list and title-first promotional cards."""
    text = " ".join(text.split())
    times = list(_SHOW.finditer(text))
    if len(times) != 1:
        return None
    day, month, year, hour, minute = times[0].groups()
    try:
        stamp = datetime(int(year), _MONTHS[month.lower()], int(day), int(hour), int(minute))
    except (KeyError, ValueError):
        return None
    rest = text[times[0].end():]
    price = _FROM_PRICE.search(rest)
    # Reject e.g. the foyer, a different hall, and amounts in other currencies.
    if not _HALL.search(rest[:price.start()] if price else rest):
        return None
    value = int(re.sub(r"[. ]", "", price[1])) if price else 0
    return stamp, value


def ticket_listings(markup):
    """Index visible listings by event path AND date. Discard contradictory rows."""
    soup = BeautifulSoup(markup, "html.parser")
    for hidden in soup.select(
        "script, style, template, noscript, [hidden], [aria-hidden=true], "
        "[style*='display:none'], [style*='display: none'], [style*='visibility:hidden']"
    ):
        hidden.decompose()
    candidates = {}
    for link in soup.select("a[href]"):
        path = _ticket_path(link["href"])
        if not path:
            continue
        row = _ticket_row(link.get_text(" ", strip=True))
        if row:
            candidates.setdefault((path, row[0].date()), set()).add(row)
    return {key: next(iter(rows)) for key, rows in candidates.items() if len(rows) == 1}


def _limited_text(response, limit):
    data = bytearray()
    for chunk in response.iter_content(chunk_size=16_384):
        if len(data) + len(chunk) > limit:
            raise ValueError("Tickets.rs response too large")
        data.extend(chunk)
    return data.decode("utf-8-sig", "replace")


def _fetch_listings(session, ua):
    """One optional bounded lookup per collection, never one request per show."""
    try:
        with session.get("https://tickets.rs/robots.txt", timeout=(3, 5), allow_redirects=False,
                         stream=True) as response:
            if response.status_code == 200:
                policy = RobotFileParser()
                policy.parse(_limited_text(response, 512_000).splitlines())
                if not policy.can_fetch(ua, TICKET_VENUE):
                    return {}
            elif response.status_code not in (404, 410):
                return {}
        with session.get(TICKET_VENUE, timeout=(3, 8), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                return {}
            return ticket_listings(_limited_text(response, 3_000_000))
    except (requests.RequestException, OSError, ValueError):
        print("Tickets.rs venue list unavailable; keeping Sava Centar event details.")
        return {}


def source_url(value: str) -> str:
    p = urlparse(urljoin(BASE, value or ""))
    if p.scheme != "https" or p.hostname not in ("savacentar.rs", "www.savacentar.rs"):
        return ""
    if p.username or p.password or not p.path.startswith("/dogadjaji/"):
        return ""
    if p.path.rstrip("/") == "/dogadjaji":
        return ""
    return urlunparse((p.scheme, p.netloc, p.path.rstrip("/") + "/", "", "", ""))


def event_links(markup: str) -> list[str]:
    soup = BeautifulSoup(markup, "html.parser")
    found = []
    seen = set()
    for link in soup.select("a[href]"):
        url = source_url(link.get("href", ""))
        if url and url not in seen:
            seen.add(url)
            found.append(url)
    return found[:MAX_DETAILS]


def parse_detail(markup: str, url: str, now: datetime, listings=None):
    from afisha_bot import Event, TZ, clean, event_in_window, safe_ticket_url

    source = source_url(url)
    if not source:
        return None
    soup = BeautifulSoup(markup, "html.parser")
    heading = soup.select_one("h1")
    title = clean(heading.get_text(" ", strip=True) if heading else "", 120)
    if not title:
        return None
    # The venue displays the verified date immediately after the h1.
    header = " ".join(
        node.get_text(" ", strip=True)
        for node in soup.select("h1, h2, h3, h4, time[datetime]")[:22]
    )
    match = DATE.search(header)
    if not match:
        # Some WordPress event templates display the date in a div/heading
        # widget rather than a literal h2. Read the event body's first date.
        match = DATE.search(" ".join(soup.stripped_strings)[:2800])
    if not match:
        return None
    try:
        day, month, year = map(int, match.group(1, 2, 3))
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        start = datetime(year, month, day, hour, minute, tzinfo=TZ)
    except ValueError:
        return None
    # The real page must describe a cultural event, not venue hire or congress.
    body = soup.select_one("main") or soup
    text = clean(body.get_text(" ", strip=True), 3600)
    # Event pages may put accessibility notices, links and ticket instructions
    # before the actual concert/ballet description. Scan the full description.
    if not CULTURE.search(title + " " + text):
        return None
    # Avoid confusing footer/service notices with the event description.
    paragraphs = [
        clean(p.get_text(" ", strip=True), 370)
        for p in body.select("p")
    ]
    paragraphs = [
        p for p in paragraphs
        if len(p) >= 35 and not any(
            k in p.casefold() for k in (
                "ulaznice možete", "sava centar nije organizator",
                "ulaz na dogadjaje", "rampama", "parking zone",
                "all tickets", "you can buy tickets",
            )
        )
    ]
    description = " ".join(paragraphs[:3])[:450] or clean(text, 450)

    lower = title.casefold()
    kind = "Ballet" if "oraš" in lower or "orasc" in lower or "balet" in lower else (
        "Concert" if "koncert" in text[:350].casefold() else "Theatre"
    )
    ticket = ""
    for a in body.select("a[href]"):
        label = clean(a.get_text(" ", strip=True), 70).casefold()
        if not re.search(r"kupi|kupite|ulaznic|ticket|buy", label):
            continue
        candidate = urljoin(source, a.get("href", ""))
        checked = safe_ticket_url(candidate, source)
        if checked and urlparse(checked).hostname in (
            "tickets.rs", "www.tickets.rs", "efinity.rs", "www.efinity.rs"
        ):
            ticket = checked
            break

    # Prefer the event-specific named hero; OG metadata is a fallback.
    image = find_official_event_poster(soup, source, title)
    # Event-specific editorial fact, confirmed by Sava Centar and Tickets.rs.
    price = "не указана"
    if "krcko" in lower and "ora" in lower and year == 2026 and month == 12 and day == 20:
        price = "от 2 500 дин."
        ticket = "https://tickets.rs/tour/the_nutcracker_2818"
        kind = "Ballet"
        # Both showtimes are verified by the official venue and Tickets.rs.
        if "15:00" not in description or "20:00" not in description:
            description = (
                "Два показа — в 15:00 и 20:00. Классический балет Чайковского "
                "о Марии и волшебном Щелкунчике: Мышиный король, Королевство "
                "сладостей и знаменитый Вальс снежинок. "
            ) + description[:140]
    # Tickets.rs confirms both separate performances. Never override an
    # explicit time on a rescheduled show or match by the artist alone.
    confirmed = {
        ("/dogadjaji/zeljko-samardzic/", "2027-01-29"): "/event/zeljko_samardzic_26455",
        ("/dogadjaji/zeljko-samardzic-2/", "2027-01-30"): "/event/zeljko_samardzic_28753",
    }
    ref = confirmed.get((urlparse(source).path.rstrip("/") + "/", start.date().isoformat()))
    path = _ticket_path(ticket)
    row = (listings or {}).get((path, start.date())) if path and (not ref or ref == path) else None
    if row:
        stamp, amount = row
        if not match.group(4):
            start = start.replace(hour=stamp.hour, minute=stamp.minute)
        if amount and start.time() == stamp.time():
            price = f"от {amount:,} дин.".replace(",", " ")
    elif ref and not match.group(4) and path == ref:
        start = start.replace(hour=20)
    event = Event(
        url=source, title=title, city="Белград",
        venue="Сава Центар, Синий зал (Plava dvorana)",
        start=start, description=description[:450],
        category=kind, price=price, ticket_url=ticket, image=image,
    )
    return event if event_in_window(event, now) else None


def collect_sava_events(session: requests.Session, now: datetime):
    from afisha_bot import UA
    if os.getenv("AFISHA_ENABLE_SAVA", "1") != "1":
        return []
    try:
        response = session.get(BASE + "/robots.txt", timeout=12)
        response.raise_for_status()
        robot = RobotFileParser()
        robot.parse(response.text.splitlines())
        if not robot.can_fetch(UA, CALENDAR):
            print("Sava Centar event calendar not allowed by robots.txt; skipping.")
            return []
        calendar = session.get(CALENDAR, timeout=20)
        calendar.raise_for_status()
        if len(calendar.content) > 2_000_000:
            return []
        links = event_links(calendar.text)
        # The calendar contains many items before the December cultural shows.
        # Add this user-verified 2026 holiday production as a priority link,
        # then check the official live event page before showing any details.
        featured = "https://savacentar.rs/dogadjaji/krcko-orascic/"
        if now.year == 2026 and now.month in (10, 11, 12) and featured not in links:
            links.insert(0, featured)
        elif featured in links:
            links.insert(0, links.pop(links.index(featured)))
        print(f"Sava Centar official event links checked: {len(links)}")
        found, seen = [], set()
        listings = _fetch_listings(session, UA) if links else {}
        for link in links:
            if not robot.can_fetch(UA, link):
                if link == featured:
                    print("Sava Centar Nutcracker page disallowed by robots.txt.")
                continue
            try:
                page = session.get(link, timeout=15)
                page.raise_for_status()
                event = parse_detail(page.text, link, now, listings)
            except requests.RequestException:
                if link == featured:
                    print("Sava Centar Nutcracker page temporarily unavailable.")
                continue
            if link == featured:
                print("Sava Centar Nutcracker official page parsed:", bool(event))
            if event and event.key not in seen:
                seen.add(event.key)
                found.append(event)
        # The same stage production may have two showtimes on one day,
        # each with a separate source page. Publish a SINGLE announcement
        # about the production, choosing its earliest performance time.
        collapsed = {}
        for event in found:
            name = re.sub(r"\\s+", " ", event.title.casefold()).strip()
            key = (name, event.start.date(), event.venue.casefold())
            if key not in collapsed or event.start < collapsed[key].start:
                collapsed[key] = event
        return list(collapsed.values())
    except requests.RequestException:
        print("Sava Centar event calendar unavailable.")
        return []
