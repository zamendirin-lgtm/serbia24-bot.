"""Сербия 24: RSS-анонсы сербских СМИ -> перевод -> Telegram.

Публикует короткие сообщения со ссылкой на источник, не копируя полные статьи.
"""
from __future__ import annotations

import calendar
from collections import Counter
from io import BytesIO
import difflib
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import trafilatura
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError
from unidecode import unidecode
from editorial import edit_news, _EditorUnavailable

LOG = logging.getLogger("serbia24")
STATE_FILE = Path(__file__).parent / "data" / "seen.json"
TZ = ZoneInfo("Europe/Belgrade")

FEEDS = {
    "RTS": "https://www.rts.rs/vesti/rss.html",
    "N1": "https://n1info.rs/feed/",
    "Danas": "https://www.danas.rs/feed/",
    "B92": "https://www.b92.net/rss/b92/info",
    "Nova.rs": "https://nova.rs/feed/",
    "Euronews Srbija": "https://www.euronews.rs/rss/srbija",
}

# Only for the current process. Feed-to-editor full-story context is kept
# in memory for each candidate, never written as an external article copy.
SOURCE_CONTEXT_CACHE: dict[str, list[str]] = {}


PUBLISH_START_HOUR = 8
PUBLISH_END_HOUR = 22  # no posts at or after 22:00 Belgrade local time
MIN_PUBLICATION_INTERVAL_MINUTES = 90  # 1.5 hours between actual posts

# The existing GitHub history merger preserves timestamp maps, not arbitrary
# new top-level fields. A separate key space survives a fresh runner without
# claiming that a message was published or retaining any credentials.
PENDING_NEWS = "pending-news:"


def _publication_slots(state: dict):
    for item in state.get("posted", []):
        if isinstance(item, dict) and item.get("ts") is not None:
            yield float(item["ts"])
    for key, stamp in state.get("seen", {}).items():
        if key.startswith(PENDING_NEWS):
            yield float(stamp)


def next_eligible_publication(state: dict, now: datetime, interval_minutes: int = MIN_PUBLICATION_INTERVAL_MINUTES) -> datetime | None:
    """Earliest allowed publication time based on persisted Telegram history.

    Applies to manual and scheduled runs; no forced posting if there are no
    suitable, verified stories.
    """
    if interval_minutes < 1:
        raise ValueError("Publication interval must be positive")
    latest = max(_publication_slots(state), default=None)
    if latest is None:
        return None
    return datetime.fromtimestamp(latest, timezone.utc) + timedelta(minutes=interval_minutes)


def interval_allows_publication(state: dict, now: datetime,
                                interval_minutes: int = MIN_PUBLICATION_INTERVAL_MINUTES) -> bool:
    next_allowed = next_eligible_publication(state, now, interval_minutes)
    return next_allowed is None or now >= next_allowed


def publication_allowed(now: datetime) -> bool:
    """Honor quiet hours even during daylight-saving transitions and manual runs."""
    return PUBLISH_START_HOUR <= now.astimezone(TZ).hour < PUBLISH_END_HOUR


@dataclass(frozen=True)
class Article:
    source: str
    title: str
    url: str
    summary: str
    published_ts: float
    image_url: str = ""


def clean_text(value: str) -> str:
    result = BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", html.unescape(result)).strip()


# Generic Cyrillic transliteration produces "sh", "ch" etc., whereas
# Serbian Latin š, č and ć become "s", "c" and "c". Match both scripts.
_SERBIAN_LETTERS = str.maketrans({
    "ш": "s", "ж": "z", "ч": "c", "ћ": "c", "ђ": "d",
    "љ": "lj", "њ": "nj", "џ": "dz", "ј": "j", "х": "h", "ц": "c",
})


def normalized_title(value: str) -> str:
    value = unidecode((value or "").lower().translate(_SERBIAN_LETTERS)).lower()
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def canonical_url(raw: str) -> str:
    u = urlsplit((raw or "").strip())
    kept = [
        (k, v) for k, v in parse_qsl(u.query)
        if not k.lower().startswith(("utm_", "fbclid", "gclid"))
    ]
    return urlunsplit(
        (u.scheme.lower(), u.netloc.lower(), u.path.rstrip("/"), urlencode(kept), "")
    )


def article_id(article: Article) -> str:
    return hashlib.sha256(canonical_url(article.url).encode("utf8")).hexdigest()[:24]


def _pending_key(article: Article) -> str:
    identity = article_id(article)
    title = normalized_title(article.title) or identity
    fingerprint = hashlib.sha256(title.encode("utf8")).hexdigest()[:24]
    return f"{PENDING_NEWS}{identity}:{fingerprint}"


def recent_enough(article: Article, now: datetime, hours: int = 8) -> bool:
    return 0 <= now.timestamp() - article.published_ts <= hours * 3600


# We cover Serbia proper, not the worldwide-news section of Serbia-based
# publishers. Exact-word handling avoids confusing "nisu" (= are not) with
# Niš or a passing mention of a Serbian person in foreign politics.
SERBIA_LOCATIONS = (
    "srbij", "beograd", "novosad", "vojvodin", "kragujev", "subotic",
    "pancev", "zrenjanin", "sombor", "kraljev", "cacak", "leskov",
    "uzic", "valjev", "lazarevac", "obrenovac", "zemun", "vracar",
    "vozdovac", "loznic", "pozeg", "arilj", "novipazar", "krusev",
    "jagod", "vranj", "sremsk", "smederev", "prokupl", "bor",
    "kikind", "pirot", "ruma", "indjij", "back", "zlatibor",
    "mladenov", "cukaric", "palilul", "kosjer",
    "surcin", "pazov", "zvezdar", "mirijev", "banov brd", "banovom brd",
    "karaburm", "petrovaradin", "detelinar", "novog sada", "novim sadom",
)
SERBIA_ACTORS = (
    "vucic", "brnabic", "dacic", "vulin", "ruzic", "mup srbije",
    "skupstina srbije", "vlada srbije", "putevi srbije",
    "narodna banka srbije", "nbs", "eps", "rfzo", "euprava", "infostan",
)
KOSOVO_PLACES = (
    "kosovo", "kosova", "kosov", "zubin potok", "zubinom potoku",
    "pristin", "kosovska mitrovica", "lep osavic", "leposavic",
    "ibarski kolasin", "ibarskog kolasina", "drenic",
    "gazivode", "metohij",
)
FOREIGN_STORIES = (
    "tramp", "trump", "teheran", "iran", "iranu", "amerika",
    "americ", "sad", "spanij", "madrid", "ukrajin", "rusij",
    "putin", "zelensk", "evropsk unij", "bliski istok",
    "francusk", "italij", "nemack", "kina", "izrael",
    "gaza", "liban", "sudanu",
)
LOCAL_TOPIC_MARKERS = (
    "cen", "porez", "bank", "goriv", "struj", "grejanj", "poskup",
    "plata", "penzij", "policij", "hapsen", "protest", "zakon",
    "izbor", "skol", "vrtic", "saobrac", "put", "stan", "zdrav",
    "radnik", "vlada", "ministar", "grad", "sport", "fabrika",
    "povred", "nesrec", "escalator", "eskalator", "pokretn",
    "bolnic", "klin", "epidermoliz", "lecenj", "retk bolest",
    "expo", "gradil", "izgrad", "infrastruk", "projekat",
    "festival", "festiv", "program",
)


def has_anchored_word(text: str, word: str) -> bool:
    """Match normalized words, not accidental substrings (nisu ≠ Niš)."""
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text))


def contains_anchor(text: str, stems: tuple[str, ...]) -> bool:
    words = text.split()
    for stem in stems:
        if " " in stem:
            if stem in text:
                return True
        elif len(stem) <= 3:
            if has_anchored_word(text, stem):
                return True
        elif any(word.startswith(stem) for word in words):
            return True
    return False


def has_serbia_anchor(text: str, original: str = "") -> bool:
    # "Nišu" loses its accent under transliteration and becomes "nisu",
    # identical to common Serbian word "nisu" (= are not). Only trust
    # the proper accented or Cyrillic spelling as a city reference.
    if re.search(r"\b(?:Niš(?:u|a|em)?|Ниш(?:у|а|ем)?)\b", original, re.I):
        return True
    if re.search(r"\b(?:u|iz|kod)\s+nis(?:u|a)?\b", text):
        return True
    if "novi sad" in text or "novom sadu" in text:
        return True
    return contains_anchor(text, SERBIA_LOCATIONS) or contains_anchor(text, SERBIA_ACTORS)


# A Serbian newspaper often republishes foreign features or comparisons with
# Serbia. Mentioning the word "Srbija" alone is not enough to make such an
# article relevant to a Serbia-focused news channel.
FOREIGN_FOCAL_PLACES = (
    "tokio", "tokij", "japan", "kanagav", "saitam", "japansk",
    "jakart", "indonezij", "london", "britan", "pariz", "francus",
    "berlin", "nemack", "njujork", "new york", "singapur", "dubai",
    "seul", "korej", "osak", "moskv", "rusij", "sangaj", "sanghaj",
    "peking", "kair", "hongkong", "bangkok", "tajland", "madrid",
    "spanij", "portugal", "italij", "kanad", "toront", "brazil",
    "ukrajin", "iran", "teheran", "izrael", "indij", "egipat",
    "tursk", "instanbul", "sindnej", "sidnej", "kina", "kinesk",
)
COMPARISON_ONLY = (
    "moze da stane u srbij", "mogu da stanu u srbij",
    "veci od srbije", "veca od srbije", "manji od srbije",
    "manja od srbije", "vise nego u srbiji", "manje nego u srbiji",
    "u poredjenju sa srbij", "u odnosu na srbij",
    "koliko puta je srbija", "puta veci od srbije",
)


def foreign_centered_story(article: Article) -> bool:
    """Reject worldwide stories where Serbia is incidental to the main event.

    For example Danas's "Moze da stane u Srbiju ... Ovo je Veliki Tokio"
    describes Japanese population, using Serbia only as an area comparison.
    Allow genuine Serbia-related international news: a treaty, Serbian travel
    rules, or an event in a Serbian city.
    """
    title = normalized_title(article.title)
    if not contains_anchor(title, FOREIGN_FOCAL_PLACES):
        return False
    if any(phrase in title for phrase in COMPARISON_ONLY):
        return True

    # Strong domestic anchor: Serbian institution or a real Serbian locality,
    # not just the word "Srbija" in a relative size comparison.
    domestic_places = tuple(
        stem for stem in SERBIA_LOCATIONS if stem != "srbij"
    )
    if contains_anchor(title, domestic_places + SERBIA_ACTORS):
        return False

    if re.match(r"^(?:u |iz |za |od )?srbij(?:a|i|e|u)\b", title):
        return False
    if re.search(r"\bu srbiji\b", title):
        return False
    # Foreign investment, travel, exports or other concrete events directly
    # affecting Serbia remain eligible even when the foreign party comes first.
    if re.search(r"\bu srbiju\b", title) and contains_anchor(
        title, ("invest", "ulaz", "dolaz", "otvar", "salj", "donac",
                "izvoz", "uvoz", "seli", "prebac", "potpis")
    ):
        return False

    # The foreign country/city is the subject; Serbian media's publication or
    # a throwaway reference to Serbia in the excerpt does not justify posting.
    return True


# Check the publisher's label separately from the headline. An ad presented
# with a neutral headline often discloses sponsorship only in the first line.
AD_LABEL = re.compile(
    r"^(?:promo|sponzorisano|sponzorisan[ia] (?:tekst|sadrzaj|objava)|"
    r"placen[ia] (?:tekst|oglas|objava)|partnerski (?:tekst|sadrzaj)|"
    r"promotivni (?:tekst|sadrzaj)|pr tekst|advertorial|necete verovati)\b"
)
SALES_PITCH = re.compile(
    r"\b(?:kupite odmah|porucite odmah|rezervisite odmah|iskoristite popust|"
    r"uz promo ?kod|iskoristite promo ?kod|ostvarite popust|"
    r"samo danas uz popust|prijavite se i osvojite)\b"
)


def commercial_copy(text: str) -> bool:
    lead = normalized_title(text[:600])
    return bool(AD_LABEL.match(lead) or SALES_PITCH.search(lead))


def sponsored_story(article: Article) -> bool:
    try:
        path = urlsplit(article.url).path.lower()
    except ValueError:
        return True
    return (bool(re.search(r"/(?:promo|sponzorisano|advertorial|pr-tekst)/", path))
            or commercial_copy(article.title) or commercial_copy(article.summary))


# A subject alone ("bus", "foreigner") is not news. Require a concrete
# change or deadline as well as independent geographic evidence in relevant().
RESIDENCE = re.compile(
    r"\b(?:(?:privremen\w*|staln\w*|prijav\w*|produzen\w*) borav\w*|"
    r"staln\w* nastanjen\w*|(?:jedinstven\w*|radn\w*) dozvol\w*|"
    r"(?:uprav\w*|dozvol\w*|pravil\w*|termin\w*) za stranc\w*|"
    r"zakon\w* o stranc\w*|vizn\w* rezim\w*|bel\w* karton\w*)\b"
)
RESIDENT_SERVICES = re.compile(
    r"\b(?:euprava|e uprava|rfzo|infostan\w*|katast\w*|licn\w* kart\w*|"
    r"porez\w* na imovin\w*|skolsk\w* upis\w*|upis\w* u (?:vrtic|skol)\w*|"
    r"dom\w* zdravlja|zdravstven\w* (?:kartic|osiguranj)\w*|"
    r"red\w* voznje|prevoz\w*|autobus\w*|tramvaj\w*|trolejbus\w*|"
    r"linij\w* \d+|saobracaj\w*|parking\w*|vodosnabdevanj\w*|"
    r"grejanj\w*|struj\w*|komunal\w*|putarin\w*|taks[aeu]|naknad[aeu])\b"
)
CONCRETE_CHANGE = re.compile(
    r"\b(?:(?:izmen|promen|menj|uvod|ukida|produz|istice|pocinj|otvar|"
    r"obustav|zatvar|prekid|poskup|pojeftin|povecav|smanjuj|raspisa)\w*|"
    r"rok\w* za|stupa\w* na snagu|vazi od|od \d+|nece raditi|"
    r"nov[aeio] (?:uslov|pravil|postupak|cen|tarif|red voznje|termin)\w*)\b"
)
SPECULATIVE_CHANGE = re.compile(
    r"\b(?:moguc[aeio]|mogl\w*|predlaz\w*|mozda|spekul\w*)\b"
)


def resident_priority(title: str) -> int:
    """Minimum priority for a specific resident-facing change, never a bonus stack."""
    if SPECULATIVE_CHANGE.search(title):
        return 0
    if re.search(r"\bbez (?:vode|struje|grejanja)\b", title):
        return 12
    if CONCRETE_CHANGE.search(title):
        if RESIDENCE.search(title):
            return 14
        if RESIDENT_SERVICES.search(title):
            return 12
    return 0


def relevant(article: Article) -> bool:
    title = normalized_title(article.title)
    summary = normalized_title(article.summary[:450])

    if sponsored_story(article) or foreign_centered_story(article):
        return False

    # Kosovo-only stories require a Serbian state/institutional angle *in
    # the headline*, not merely an incidental mention of ethnic Serbs.
    if contains_anchor(title, KOSOVO_PLACES):
        if not contains_anchor(title, SERBIA_ACTORS):
            return False
        return contains_anchor(title, SERBIA_LOCATIONS + SERBIA_ACTORS)

    if has_serbia_anchor(title, article.title):
        return True

    # These names refer to Serbian venues/major local projects when the
    # accompanying feed description explicitly confirms a Serbian location.
    # Don't use generic "EXPO" or "Galerija" alone as evidence of geography.
    if (
        contains_anchor(title, ("expo 2027", "exit festival", "festival exit",
                                "tc galerija", "trzni centar galerija"))
        and has_serbia_anchor(summary, article.summary[:450])
    ):
        return True

    # Worldwide headlines can quote Serbian media in a generic summary.
    if contains_anchor(title, FOREIGN_STORIES):
        return False

    # For unanchored titles, allow the story only when local topical news
    # and a clear Serbia location/institution appear in its short excerpt.
    return (
        (contains_anchor(title, LOCAL_TOPIC_MARKERS) or resident_priority(title) > 0)
        and has_serbia_anchor(summary, article.summary[:450])
    )


# Newsroom priority: practical impact matters more than publication time.
# Stems are transliterated Serbian, never free-text from an AI model.
PRICE_NEWS = (
    "cen", "poskup", "pojeft", "jeftin", "popust", "tarif",
    "goriv", "dizel", "benzin", "akciz", "potrosac", "cenovnik",
    "racun", "struj", "grejanj", "komunal", "stanarin", "kirij",
)
EVERYDAY_NEWS = (
    "plat", "zarad", "penzij", "porez", "minimal", "inflacij",
    "bank", "zakon", "uredba", "pravil", "subvenc", "podstic",
    "dokumen", "pasos", "licn kart", "borav", "vrtic", "skol",
    "zdravstv", "lek", "pregled", "cen", "parkir", "prevoz",
    "autobus", "stanov", "nekretnin", "zaposl", "radnic",
)
PUBLIC_IMPORTANCE = (
    "upozoren", "opasnost", "nestanak", "restrikc", "obustav",
    "zatvaranj", "otvaranj", "poplav", "pozar", "saobracajn nesrec",
    "radov", "nestasic", "hitn", "bezbednost", "kriz",
    "poledic", "zabrana saobracaj", "zabrane za kamion",
)
# Important changes to the country's institutions must never rank below
# ordinary lifestyle news merely because the headlines have no prices.
NATIONAL_INSTITUTIONS = (
    "skupstin", "parlament", "poslanic", "poslanik",
    "vlada", "vladu", "vlast", "studentska lista",
)
NATIONAL_MILESTONES = (
    "konstitutivn", "zakletv", "polozil", "polozen",
    "mandat", "potvrdjen", "potvrden", "potvrdjena",
    "izabran", "formiran", "nova vecina", "novu vecinu",
    "novu vlast", "nova vlast", "pocela sednica",
)
SECONDARY_PARLIAMENT_COVERAGE = (
    "kafic", "gledanje prenosa", "prati se sednica", "interesovanje",
    "docek", "okupljeni", "pristalice", "slavlje", "emocije",
)


MAJOR_PUBLIC_EMERGENCIES = (
    "poginuo pilot", "pad aviona", "pao mig", "avionsk nesrec",
    "poginuli u nesreci", "tesk nesrec", "veliki pozar", "vanredna situacij",
)


def major_national_story(article: Article) -> bool:
    """Concrete Serbian parliamentary/government milestones, not opinions."""
    title = normalized_title(article.title)
    # People watching a parliamentary broadcast in cafés, or a commentary
    # about public interest, is NOT an institutional decision or milestone.
    if contains_anchor(title, SECONDARY_PARLIAMENT_COVERAGE):
        return False
    # "Government in a caretaker mandate" describes the speaker. An official
    # appointment or a pundit's prediction is not a change of government.
    title = re.sub(r"\bu tehnickom mandatu\b", "", title)
    if re.search(r"\b(?:izrazio nadu|ocekuje da|mogla bi|bice formirana)\b", title):
        return False
    if "nova vlast" in title and not contains_anchor(
        title, ("izabran", "formiran", "preuz", "potvrd", "konstituis")
    ):
        return False
    if contains_anchor(title, NATIONAL_INSTITUTIONS) and contains_anchor(
        title, NATIONAL_MILESTONES
    ):
        return True
    return any(
        phrase in title for phrase in (
            "srbija dobija novu vlast",
            "formirana nova vlada",
            "izabrana nova vlada",
            "potvrdjena nova vecina u skupstini",
            "potvrdena nova vecina u skupstini",
        )
    )


def public_safety_breaking_story(article: Article) -> bool:
    """Important loss-of-life/safety events should not score zero."""
    title = normalized_title(article.title)
    return contains_anchor(title, MAJOR_PUBLIC_EMERGENCIES)


def major_disaster_response_story(article: Article) -> bool:
    """Concrete response to emergencies, not speculative disaster commentary.

    A formal request to activate EU civil protection, evacuation or recovery
    after an explosion is public-safety news even without casualty language.
    Ranking alone does not establish that the headline is true.
    """
    title = normalized_title(article.title)
    if contains_anchor(title, ("mehanizm civiln zastit", "mehanizma civilne zastite")):
        return contains_anchor(title, ("aktivir", "zahtev", "pomoc", "odobren"))
    disaster = contains_anchor(title, (
        "eksplozij", "katastrof", "poplav", "zemljotres", "evakuacij", "velik pozar",
    ))
    response = contains_anchor(title, (
        "pomoc", "sanacij", "zbrinj", "obnov", "evaku", "povratak stanov",
        "spasilac", "spasilack", "intervencij",
    ))
    return disaster and response


def critical_local_alert(article: Article) -> bool:
    """Concrete public-health and utility safety advisories, not vague claims."""
    title = normalized_title(article.title)
    water = (
        contains_anchor(title, ("voda", "vodosnabdevanj"))
        and (
            "nije za pice" in title
            or "neispravna za pice" in title
            or "zabrana koriscenja vode" in title
        )
    )
    return water


def parliamentary_milestone_stage(title: str) -> str:
    """Different verified milestones are distinct news, not copy-paste posts."""
    t = normalized_title(title)
    if not contains_anchor(t, ("skupstin", "parlament", "poslanic", "poslanik")):
        return ""
    if contains_anchor(t, ("izabran predsednik skupstine", "predsednik skupstine izabran")):
        return "leadership"
    # Confirmation of mandates and MPs taking the oath are one milestone:
    # parliament is now constituted. Do not send two near-identical updates.
    if contains_anchor(t, (
        "zakletv", "polozil", "polozen", "potvrdjen", "potvrden",
        "potvrdjena", "mandat", "nova vecina", "novu vecinu",
    )):
        return "constituted"
    if contains_anchor(t, ("konstitutivn", "pocela", "pocinje", "sednica", "prvo zasedanj")):
        return "opening"
    return ""


def different_parliamentary_milestones(new_title: str, old_title: str) -> bool:
    newer = parliamentary_milestone_stage(new_title)
    older = parliamentary_milestone_stage(old_title)
    return bool(newer and older and newer != older)


LOW_VALUE_TOPICS = (
    "utakmic", "mec", "fudbal", "odboj", "vaterpol", "kosark",
    "liga nacij", "rezultat", "gol", "trener", "transfer",
    "radionic", "seminar", "koncert", "izlozb", "premijer film",
    "horoskop", "rijaliti",
)
# Reference categories drawn from the editor's actual example posts.
# These are TOPIC relevance indicators, not proof that any headline is true.
SERIOUS_ACCIDENT_STEMS = (
    "sud ar", "sudar", "nesrec", "povred", "stradal", "poginu",
    "prevrnu", "srusio", "srusila", "pad", "pao", "pala", "zapal",
)
AVIATION_STEMS = ("avion", "mig 29", "vojni avion", "vazduhoplov", "letelic")
ESCALATOR_STEMS = ("eskalator", "pokretn stepenic", "pokretnim stepenic")
HISTORICAL_OR_COMMENTARY_STEMS = (
    "godisnjic", "pre godinu", "pre pet godin", "secanje",
    "istorij", "podsetimo", "nekad", "pre deset godin",
)


def major_incident_story(article: Article) -> bool:
    """Accidents with broader public-safety significance, not old profiles."""
    title = normalized_title(article.title)
    if contains_anchor(title, HISTORICAL_OR_COMMENTARY_STEMS):
        return False
    if contains_anchor(title, AVIATION_STEMS) and contains_anchor(
        title, SERIOUS_ACCIDENT_STEMS
    ):
        return True
    if contains_anchor(title, ESCALATOR_STEMS) and contains_anchor(
        title, ("deca", "dete", "povred", "trzni centar", "tc galerija")
    ):
        return True
    if contains_anchor(title, ("vise dece", "petnaestoro dece", "povredjeno vise",
                               "vise povredjenih", "masovna nesrec")):
        return True
    return False


def material_economic_proposal(article: Article) -> bool:
    """New tax/housing/wage programme proposals are news, NOT enacted law."""
    title = normalized_title(article.title)
    program = (
        contains_anchor(title, ("ekonomsk", "poresk", "privred"))
        and contains_anchor(title, ("program", "predlog", "mer", "reform"))
    )
    targeted = contains_anchor(title, (
        "studentsk list", "porez", "nekretnin", "stanov", "privred",
        "zarad", "plata", "penzij",
    ))
    return program and targeted


def significant_medical_opening(article: Article) -> bool:
    """New medical service or a first specialist center in Serbia."""
    title = normalized_title(article.title)
    care = contains_anchor(title, (
        "centar", "klinik", "bolnic", "ordinacij", "lecenj",
        "epidermoliz", "retk bolest",
    ))
    milestone = contains_anchor(title, (
        "prvi", "prva", "otvoren", "otvorio", "pocinja rad",
        "specijalizovan", "nov centar",
    ))
    return care and milestone and contains_anchor(title, (
        "epidermoliz", "retk bolest", "specijalizovan", "bolnic",
        "klinika", "centar",
    ))


def major_cultural_announcement(article: Article) -> bool:
    """Major nationwide festivals with concrete dates; no routine gigs."""
    title = normalized_title(article.title)
    summary = normalized_title(article.summary[:550])
    named = contains_anchor(title, (
        "exit festival", "festival exit", "festival exit", "exit", "guca",
        "beer fest", "nisville",
    ))
    meaningful = contains_anchor(title + " " + summary, (
        "datum", "datumi", "jul", "avgust", "povrat", "vraca",
        "besplat", "ulaz", "2027", "program", "najav",
    ))
    return named and meaningful and (
        has_serbia_anchor(title, article.title)
        or has_serbia_anchor(summary, article.summary[:550])
    )


def major_infrastructure_milestone(article: Article) -> bool:
    """EXPO/building handovers, deadlines and substantial civic projects."""
    title = normalized_title(article.title)
    expo = "expo 2027" in title or "ekspo 2027" in title
    project = expo or contains_anchor(title, (
        "autoput", "most", "bolnic", "pruga", "pruz", "zeleznic",
        "sajamsk kompleks", "sajamski kompleks", "aerodrom",
    ))
    action = contains_anchor(title, (
        "izgrad", "gradnj", "radov", "rok", "predaj", "otvar",
        "zavrs", "kasni", "kasnjen", "pocinj", "spremn",
        "planira", "najav", "odloz", "ispitivanj", "stabilnost",
    ))
    return project and action


def benchmark_news_category(article: Article) -> str:
    """Human-readable reason for prioritizing a story."""
    if major_incident_story(article):
        return "serious_incident"
    if major_infrastructure_milestone(article):
        return "major_infrastructure"
    if material_economic_proposal(article):
        return "economic_proposal"
    if significant_medical_opening(article):
        return "healthcare_opening"
    if major_cultural_announcement(article):
        return "major_festival"
    return ""


# Amounts need units. A year or an arrest count is not a consumer price.
PRICE_AMOUNT_PATTERN = re.compile(
    r"(?<!\w)(?:\d[\d., ]{0,14}\s*(?:dinara|din|rsd|eur|evra|€|"
    r"динара|динар|евра|евро|рсд)|(?:rsd|eur|€|рсд)\s*\d[\d., ]{0,14})(?![a-z])",
    re.I,
)


def price_figure(text: str) -> bool:
    """A concrete amount explicitly associated with a currency."""
    return bool(PRICE_AMOUNT_PATTERN.search(text or ""))


def price_headline(title: str) -> bool:
    # The 3-letter stem "cen" is deliberately a whole word in contains_anchor.
    # Match real price inflections here without mistaking a "centar" for a price.
    consumer_price = (
        re.search(r"\bcen(?:a|e|i|u|om|ama)\b", title)
        and contains_anchor(title, ("hran", "namirnic", "hleb", "mlek", "lekov",
                                    "zakup", "kirij", "prevoz", "kart", "putarin"))
    )
    return bool(consumer_price) or contains_anchor(title, PRICE_NEWS)


def is_price_story(article: Article) -> bool:
    title = normalized_title(article.title)
    summary = normalized_title(article.summary[:600])
    return price_headline(title) or (
        contains_anchor(title, ("trgovin", "maloprodaj", "trzist", "kupovin"))
        and contains_anchor(summary, PRICE_NEWS)
    )


def news_interest_score(article: Article, now: datetime) -> int:
    """Prioritize concrete changes affecting daily life.

    Ranking only; relevance, age limit, fact checks and duplicate protection
    still apply. Do not prioritize a police story solely because it mentions
    2.7 million dinars of alleged damages.
    """
    if sponsored_story(article):
        return 0
    title = normalized_title(article.title)
    summary = normalized_title(article.summary[:650])
    price_story = is_price_story(article)
    score = 0
    if major_national_story(article):
        score += 18
    elif major_incident_story(article):
        score += 20
    elif (public_safety_breaking_story(article)
          or major_disaster_response_story(article)
          or critical_local_alert(article)):
        score += 15
    category = benchmark_news_category(article)
    score += {
        "serious_incident": 0,  # already granted +20 above
        "major_infrastructure": 15,
        "economic_proposal": 15,
        "healthcare_opening": 14,
        "major_festival": 13,
    }.get(category, 0)
    if price_story:
        score += 10
        if price_figure(article.title + " " + article.summary):
            score += 5
    if contains_anchor(title, EVERYDAY_NEWS):
        score += 6
    elif contains_anchor(summary, EVERYDAY_NEWS):
        score += 2
    if contains_anchor(title, PUBLIC_IMPORTANCE):
        score += 5
    if contains_anchor(title, ("vazduh",)) and contains_anchor(title, ("zagad",)):
        score += 8
    score = max(score, resident_priority(title))
    if (
        contains_anchor(title, LOW_VALUE_TOPICS)
        and not price_story
        and not category
        and not major_national_story(article)
    ):
        score -= 8
    if any(x in title for x in ("izjavio", "izjava", "intervju", "porucio", "rekao")):
        score -= 2
    if contains_anchor(title, ("menj", "promen", "nov", "uvod", "ukida", "objav")):
        score += 1
    # A speculative bill increase must not beat a confirmed change just
    # because the analyst quoted a price. Preserve major safety stories.
    if (price_story and SPECULATIVE_CHANGE.search(title) and not category
            and not major_national_story(article) and not critical_local_alert(article)
            and not public_safety_breaking_story(article)
            and not major_disaster_response_story(article)):
        score = min(score, 5)
    # Avoid crowding out breaking public-safety news with an old price recap.
    age_hours = max(0.0, (now.timestamp() - article.published_ts) / 3600)
    if age_hours > 5:
        score -= 2
    return score


def rank_news(candidates: list[Article], now: datetime) -> list[Article]:
    """Highest reader utility first, most recent within each score tier."""
    return sorted(
        candidates,
        key=lambda article: (news_interest_score(article, now),
                             article.published_ts),
        reverse=True,
    )


def news_fresh_enough(article: Article, now: datetime) -> bool:
    """Do not lose major Serbia stories just because one 8-hour window passed.

    Keep the ordinary 8-hour freshness filter. Only clearly significant
    national, public-safety, policy, cultural and infrastructure stories get
    an 18-hour catch-up window; they must still pass all usual editorial
    and duplicate checks. Never republish stale ordinary RSS items.
    """
    if recent_enough(article, now):
        return True
    if not recent_enough(article, now, hours=18):
        return False
    return (
        major_national_story(article)
        or resident_priority(normalized_title(article.title)) == 14
        or major_incident_story(article)
        or public_safety_breaking_story(article)
        or major_disaster_response_story(article)
        or critical_local_alert(article)
        or benchmark_news_category(article) in {
            "major_infrastructure", "economic_proposal",
            "healthcare_opening", "major_festival",
        }
    )


MIN_INTEREST_SCORE = 2  # skip low-value filler when no useful news is available.


# Use the original Serbian titles, before translation. This also works across
# Cyrillic/Latin, because normalized_title() transliterates all text to Latin.
EVENT_STOPWORDS = frozenset("""
    a ako ali bi bila bilo bio biti ce cemo ces da do dok i ili iz kao kada
    ko koja koje koji koliko kod kome li na nakon naj naje ne nego njen njegov
    njihov njima niko niti njom o od oko on ona oni ono ove ovaj ovo ovim
    pa po posle pre prema pri protiv sa se si smo su sam ste sto sta tako te
    time to tokom u uz vec vise za zbog kako gde gde god sada danas juce
    rekao rekla receno kazao saopstio saopstila izjavio izjavila najavio
    najavila prenosi prenose navodi navela vesti vest foto video godine
    godinu godina novi nova novo novog novim najnovije sve svih svih
""".split())
# These terms recur in many unrelated Serbian headlines; overlapping only
# on "Belgrade / police / accident" must never mark a different event as a copy.
COMMON_NEWS_TERMS = frozenset("""
    srbij beogr novog novi grad vucic vlada izbor zakon minist saobr
    nesre povre polici osobe osobi ljudi protes radni banka cen goriv
    vlast drzav javno vest stude zdrav sport fabri stanov
""".split())
NEGATION_WORDS = frozenset(("ne", "nije", "nisu", "nema", "nismo", "bez", "nikad", "nece", "necu", "necemo"))
OPPOSING_EVENTS = (
    ("otvor", "zatvor"),  # opened vs shut down
    ("povec", "smanj"),  # increased vs decreased
    ("usvoj", "odbij"),  # approved vs rejected
    ("pobed", "izgub"),  # won vs lost
    ("pokre", "obust"),  # started vs halted
    ("odob", "zabra"),  # approved vs prohibited
    ("proglas", "ukin"),  # emergency status declared vs lifted
)


def conflicting_event_details(a: str, b: str) -> bool:
    words_a, words_b = set(a.split()), set(b.split())
    if bool(words_a & NEGATION_WORDS) != bool(words_b & NEGATION_WORDS):
        return True
    nums_a = {w for w in words_a if w.isdigit()}
    nums_b = {w for w in words_b if w.isdigit()}
    if nums_a and nums_b and nums_a != nums_b:
        return True
    for left, right in OPPOSING_EVENTS:
        if (
            any(w.startswith(left) for w in words_a)
            and any(w.startswith(right) for w in words_b)
        ) or (
            any(w.startswith(right) for w in words_a)
            and any(w.startswith(left) for w in words_b)
        ):
            return True
    return False


def event_terms(title: str) -> set[str]:
    """Lightweight, free keyword fingerprint tolerant of Serbian inflections."""
    text = normalized_title(title)
    result = set()
    for word in text.split():
        if word in EVENT_STOPWORDS or word.isdigit():
            continue
        if len(word) < 4 and word not in {"sns", "nis", "mup", "eps", "nbs", "eu"}:
            continue
        # e.g. fabrika/fabrike, Zrenjanin/Zrenjaninu, Srbiji/Srbija.
        result.add(word[:5] if len(word) > 5 else word)
    return result


def same_event_title(a: str, b: str, threshold: float = 0.86) -> bool:
    """Detect very similar headlines and substantially reworded same stories.

    Conservative with numbers and negation so a price change, new court
    decision or reverse statement can remain a separate development.
    """
    if not a or not b:
        return False
    if a == b:
        return True
    if conflicting_event_details(a, b):
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= threshold:
        return True
    first, second = event_terms(a), event_terms(b)
    if not first or not second:
        return False
    shared = first & second
    if len(shared) < 3:
        return False
    jaccard = len(shared) / len(first | second)
    containment = len(shared) / min(len(first), len(second))
    if jaccard >= 0.78 and containment >= 0.85:
        return True
    if len(shared) < 4:
        return False
    if jaccard >= 0.69 and containment >= 0.75:
        return True
    distinctive = shared - COMMON_NEWS_TERMS
    return (
        len(distinctive) >= 1
        and jaccard >= 0.47
        and containment >= 0.72
    )


def same_event_summary(article: Article, record: dict, title_norm: str) -> bool:
    """Use RSS excerpts only as a confirmation of already overlapping titles."""
    old_summary = record.get("summary_norm", "")
    if not old_summary or not article.summary:
        return False
    old_title = record.get("title_norm", "")
    if conflicting_event_details(title_norm, old_title):
        return False
    intersection = event_terms(title_norm) & event_terms(old_title)
    if len(intersection) < 2:
        return False
    summary_norm = normalized_title(article.summary[:500])
    a, b = event_terms(summary_norm), event_terms(old_summary)
    if len(a & b) < 6 or not a or not b:
        return False
    return (
        len(a & b) / len(a | b) >= 0.76
        and len(a & b) / min(len(a), len(b)) >= 0.84
    )


def same_local_waste_emergency(new_title: str, old_title: str) -> bool:
    """Catch the same municipal waste emergency told with different headlines.

    Serbian titles can say 'nemogućnost sakupljanja otpada' in one outlet
    and 'smeće/opasnost od zaraznih bolesti' in another. Similarity alone
    misses those rewrites. Require the same specific locality, emergency
    status and cause; do not suppress a later resolution of the emergency.
    """
    new, old = normalized_title(new_title), normalized_title(old_title)
    if not all(re.search(r"\bvanredn\w*\s+situacij\w*\b", t)
               for t in (new, old)):
        return False
    if not all(any(cause in t for cause in ("otpad", "smec", "deponij"))
               for t in (new, old)):
        return False
    if any(change in new for change in (
        "ukin", "prest", "zavrs", "otklon", "povuc", "resen",
    )):
        return False
    broad_regions = {"srbij", "vojvodin", "sremsk", "zlatibor"}
    return any(
        len(place) >= 6 and place not in broad_regions
        and place in new and place in old
        for place in SERBIA_LOCATIONS
    )


def is_duplicate(article: Article, state: dict, threshold: float = 0.86) -> bool:
    """Catch repeated URLs and reworded coverage across all RSS sources."""
    if article_id(article) in state.get("seen", {}):
        return True
    pending, fingerprint = _pending_key(article).rsplit(":", 1)
    if any(key.startswith(PENDING_NEWS) and
           (key.startswith(pending + ":") or key.endswith(":" + fingerprint))
           for key in state.get("seen", {})):
        return True
    title = normalized_title(article.title)
    for record in state.get("posted", []):
        previous_title = record.get("title_norm", "")
        new_stage = parliamentary_milestone_stage(title)
        old_stage = parliamentary_milestone_stage(previous_title)
        if new_stage == old_stage == "constituted":
            try:
                previously_posted = float(record.get("ts", 0))
            except (ValueError, TypeError):
                previously_posted = 0
            # A second headline about "mandates confirmed" is part of the
            # very same inauguration as "MPs sworn in", not a new stage.
            if abs(article.published_ts - previously_posted) < 24 * 3600:
                return True
        if different_parliamentary_milestones(title, previous_title):
            continue
        try:
            hours_since_post = abs(article.published_ts - float(record.get("ts", 0))) / 3600
        except (TypeError, ValueError):
            hours_since_post = float("inf")
        if hours_since_post <= 48 and same_local_waste_emergency(title, previous_title):
            return True
        if same_event_title(title, previous_title, threshold):
            return True
        if same_event_summary(article, record, title):
            return True
    return False


def normal_image_url(raw: str, base: str = "") -> str:
    """Accept only HTTPS image URLs obtained from publisher RSS/HTML."""
    url = urljoin(base, html.unescape((raw or "").strip()))
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.netloc or parts.username:
        return ""
    host = (parts.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return ""
    # Danas RSS sometimes inserts the SAME YouTube video interview in the
    # summary of many unrelated news stories. It is NOT their photograph.
    if (host == "youtu.be" or host == "youtube.com" or
        host.endswith(".youtube.com") or host.endswith(".youtube-nocookie.com") or
        host == "vimeo.com" or host.endswith(".vimeo.com") or
        "/embed/" in parts.path.lower()):
        return ""
    if parts.path.lower().endswith((".svg", ".gif", ".ico", ".mp4", ".webm", ".m3u8")):
        return ""
    return url


def rss_photo(entry, article_url: str) -> str:
    """Direct photo attached to RSS (no Telegram page-title overlay)."""
    for field in ("media_content", "media_thumbnail", "enclosures"):
        for item in entry.get(field, []):
            if not isinstance(item, dict):
                continue
            media_type = str(item.get("type", ""))
            if media_type and not media_type.startswith("image/"):
                continue
            image_url = normal_image_url(item.get("url", item.get("href", "")), article_url)
            if image_url:
                return image_url
    description = BeautifulSoup(
        entry.get("summary", "") or "", "html.parser"
    )
    img = description.find("img", src=True)
    if img:
        return normal_image_url(img.get("src", ""), article_url)
    return ""


def parse_feed(source: str, payload: bytes) -> list[Article]:
    parsed = feedparser.parse(payload)
    output = []
    for entry in parsed.entries[:60]:
        title = clean_text(entry.get("title", ""))
        url = canonical_url(entry.get("link", ""))
        date = entry.get("published_parsed") or entry.get("updated_parsed")
        if not date or not title or not url.startswith("https://"):
            continue
        ts = calendar.timegm(date)
        snippet = clean_text(entry.get("summary", ""))
        image_url = rss_photo(entry, url)
        output.append(Article(source, title, url, snippet, ts, image_url))
    return output


def article_photo(article: Article) -> str:
    """Find publisher's original photo without adding the page's English headline.

    It cannot strip text that is part of the actual image pixels.
    """
    if article.image_url:
        return article.image_url
    try:
        r = requests.get(
            article.url, timeout=14, headers={"User-Agent": "Mozilla/5.0 Serbia24Bot/1.1"},
        )
        r.raise_for_status()
        if "html" not in r.headers.get("Content-Type", "").lower():
            return ""
        # Only parse the first 2 MB of the webpage.
        soup = BeautifulSoup(r.content[:2_000_000], "html.parser")
        for attr, name in (
            ("property", "og:image"),
            ("name", "twitter:image"),
            ("property", "article:image"),
        ):
            tag = soup.find("meta", attrs={attr: name})
            if tag and tag.get("content"):
                image_url = normal_image_url(tag["content"], article.url)
                if image_url:
                    return image_url
    except (requests.RequestException, ValueError) as exc:
        LOG.warning("Не удалось найти фото у %s: %s", article.source, type(exc).__name__)
    return ""


def photo_url_key(url: str) -> str:
    return hashlib.sha256(canonical_url(url).encode("utf8")).hexdigest()[:24]


def image_dhash(image_bytes: bytes) -> str:
    """64-bit visual fingerprint: resistant to resizing/compression."""
    with Image.open(BytesIO(image_bytes)) as image:
        image = image.convert("L").resize((9, 8))
        pixels = list(image.getdata())
        bits = 0
        for y in range(8):
            for x in range(8):
                bits = (bits << 1) | int(pixels[y * 9 + x] > pixels[y * 9 + x + 1])
        return f"{bits:016x}"


def fetch_image_fingerprint(photo_url: str) -> str:
    """Download only a few MB for repeat-photo detection, never save the photo."""
    try:
        with requests.get(
            photo_url,
            timeout=14,
            stream=True,
            headers={"User-Agent": "Mozilla/5.0 (Serbia24/1.0)"},
        ) as response:
            response.raise_for_status()
            if int(response.headers.get("Content-Length") or "0") > 3_000_000:
                return ""
            chunks, count = [], 0
            for chunk in response.iter_content(chunk_size=65536):
                count += len(chunk)
                if count > 3_000_000:
                    return ""
                chunks.append(chunk)
        return image_dhash(b"".join(chunks))
    except (requests.RequestException, OSError, UnidentifiedImageError, ValueError) as exc:
        LOG.info("Пропускаем визуальное сравнение фото: %s", type(exc).__name__)
        return ""


def is_repeated_photo(photo_url: str, fingerprint: str, state: dict) -> bool:
    if photo_url_key(photo_url) in state.get("photos", {}):
        return True
    if not fingerprint:
        return False
    try:
        bits = int(fingerprint, 16)
        for prior in state.get("phashes", {}):
            if (bits ^ int(prior, 16)).bit_count() <= 3:
                return True
    except (ValueError, TypeError):
        return False
    return False


def fetch_news() -> list[Article]:
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Serbia24NewsBot/1.0 RSS reader",
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    })
    all_news = []
    for source, url in FEEDS.items():
        try:
            response = session.get(url, timeout=20)
            response.raise_for_status()
            parsed = parse_feed(source, response.content)
            LOG.info("RSS %s: %s статей", source, len(parsed))
            all_news.extend(parsed)
        except Exception as exc:
            LOG.warning("Источник %s временно недоступен: %s", source, exc)
    return all_news


def prepare_summary(article: Article) -> str:
    """One or two complete factual sentences; never publish RSS teaser questions."""
    summary = clean_text(article.summary)
    if not summary or normalized_title(summary) == normalized_title(article.title):
        return ""
    summary = re.sub(
        r"\b(Pročitajte više|Procitajte vise|Čitaj više|Citaj vise|Više na)\b.*$",
        "", summary, flags=re.I,
    ).strip()
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", summary) if x.strip()]
    selected = []
    for sentence in sentences[:4]:
        # Editorial question/teaser is not factual reporting.
        if "?" in sentence or "!" in sentence:
            continue
        if len(" ".join(selected + [sentence])) > 300:
            break
        selected.append(sentence)
        if len(selected) >= 2:
            break
    excerpt = " ".join(selected)
    if excerpt.endswith((",", ":", ";", "-")):
        return ""
    return excerpt if len(excerpt) >= 35 else ""


EDITORIAL_SKIP_PHRASES = (
    "procitajte vise", "citajte vise", "pogledajte video", "pratite nas",
    "podelite vest", "pretplatite se", "vise informacija",
    "povezane vesti", "izvor fotografije", "procitajte jos",
    "pise danas", "najnovije vesti", "pratite uzivo", "saznajte",
    "kliknite", "pogledajte galeriju", "na nasem portalu",
)


def split_news_sentences(text: str) -> list[str]:
    """Respect Serbian years/initials to avoid detached 'godine' fragments."""
    text = clean_text(text)
    text = re.sub(r"(\d{4})\.(?=\s+godine\b)", r"\1<YEAR_DOT>", text, flags=re.I)
    text = re.sub(
        r"\b([A-ZА-Я])\.\s*([A-ZА-Я])\.",
        r"\1<INITIAL_DOT> \2<INITIAL_DOT>", text,
    )
    pieces = re.split(r"(?<=[.!?])\s+", text)
    return [
        s.replace("<YEAR_DOT>", ".").replace("<INITIAL_DOT>", ".").strip()
        for s in pieces if s.strip()
    ]


def factual_sentence(sentence: str, title: str = "") -> bool:
    norm = normalized_title(sentence)
    if not 45 <= len(sentence) <= 440 or "?" in sentence:
        return False
    if any(phrase in norm for phrase in EDITORIAL_SKIP_PHRASES):
        return False
    if sentence[-1] not in ".!…":
        return False
    if re.search(r"https?://|www\.|@\w+", sentence, re.I):
        return False
    if title and difflib.SequenceMatcher(None, norm, normalized_title(title)).ratio() > 0.92:
        return False
    return True


def extract_article_paragraphs(article_html: str | bytes) -> list[str]:
    """Read real publisher prose, preserving encoding and excluding site chrome."""
    try:
        body = trafilatura.extract(
            article_html,
            include_comments=False,
            include_tables=False,
            include_links=False,
            favor_precision=True,
        )
    except Exception:
        body = None
    if body:
        blocks = [clean_text(p) for p in re.split(r"\n+", body) if clean_text(p)]
        if blocks:
            return blocks
    soup = BeautifulSoup(article_html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "aside", "form", "iframe"]):
        tag.decompose()
    for selector in (
        "article", "[itemprop='articleBody']", ".article-body",
        ".entry-content", ".post-content",
    ):
        container = soup.select_one(selector)
        if container:
            paragraphs = [clean_text(p.get_text(" ", strip=True)) for p in container.select("p")]
            if len(paragraphs) >= 2:
                return [x for x in paragraphs if x]
    return []


def film_premiere_context(blocks: list[str], headline: str) -> str:
    """Find a named documentary deeper in the original article, if present.

    A quote attributed to a film director is NOT automatically a film title:
    require an explicit reference to 'film/dokumentarac' near the quoted name.
    """
    if not contains_anchor(normalized_title(headline), ("dokumentar", "premijer", "film")):
        return ""
    title_pattern = re.compile(
        r"(?:film|dokumentar\w*).{0,130}[„“«\"']([^„“«»\"']{5,100})[“»\"']",
        flags=re.I,
    )
    for block in blocks[:35]:
        if not title_pattern.search(block):
            continue
        for sentence in split_news_sentences(block):
            if title_pattern.search(sentence) and factual_sentence(sentence, headline):
                return sentence
        # Keep a short, complete source block if its sentence segmentation fails.
        if 45 <= len(block) <= 330 and block[-1] in ".!":
            return block
    return ""


def financial_exception_context(blocks: list[str], headline: str) -> str:
    """Preserve a stated 30/60-day exception rather than losing its condition.

    This merely copies factual source material from a later paragraph. No
    regulatory conditions are supplied by the code or inferred by the model.
    """
    title = normalized_title(headline)
    if not contains_anchor(
        title, ("menjac", "efektiv", "deviz", "valut", "banka", "banke", "nbs")
    ):
        return ""
    source = " ".join([headline, *blocks[:20]])
    source_norm = normalized_title(source)
    if not ("30 dana" in source_norm and "60 dana" in source_norm):
        return ""
    if not (
        re.search(r"\b14\s+dana\b", source_norm)
        and re.search(r"\b10\s*(?:odsto|posto|%)\b", source_norm)
    ):
        return ""
    for block in blocks[:20]:
        normalized = normalized_title(block)
        if not (
            re.search(r"\b14\s+dana\b", normalized)
            and re.search(r"\b10\s*(?:odsto|posto|%)\b", normalized)
        ):
            continue
        for sentence in split_news_sentences(block):
            check = normalized_title(sentence)
            if (
                re.search(r"\b14\s+dana\b", check)
                and re.search(r"\b10\s*(?:odsto|posto|%)\b", check)
                and 45 <= len(sentence) <= 550
                and sentence[-1] in ".!…"
            ):
                return sentence
        if 45 <= len(block) <= 550 and block[-1] in ".!…":
            return block
    return ""


def national_culture_award_context(blocks: list[str], headline: str) -> str:
    """Retain the key before/after minister nomination limit from deeper text.

    The entire article is available, but the first 2-3 paragraphs may only
    discuss the nominees. Without the change from five to ten, the news about
    extended minister powers doesn't explain what actually changed.
    """
    subject = normalized_title(headline)
    if not (
        contains_anchor(subject, ("nacionaln penzij", "nacionaln priznan", "selakov"))
        and contains_anchor(subject, ("ministar", "ovlascenj", "penzij", "priznan"))
    ):
        return ""
    for block in blocks[:35]:
        for sentence in split_news_sentences(block):
            norm = normalized_title(sentence)
            if not (
                "pet" in norm.split() and "deset" in norm.split()
                or re.search(r"\b5\b.*\b10\b|\b10\b.*\b5\b", norm)
            ):
                continue
            if not contains_anchor(norm, ("ministar", "kandidat", "predloz", "predlog", "umetn")):
                continue
            if len(sentence) <= 440 and sentence[-1] in ".!…":
                return sentence
    return ""


def select_news_paragraphs(blocks: list[str], headline: str) -> list[str]:
    """Keep the opening, closely related facts; never stitch distant topics."""
    # Some sites flatten all HTML paragraphs into a single text block.
    if len(blocks) == 1:
        blocks = split_news_sentences(blocks[0])
    title_terms = event_terms(headline) - COMMON_NEWS_TERMS
    paras = []
    first_terms = set()
    last_source_index = -1
    for block_index, block in enumerate(blocks[:9]):
        sentences = []
        for sentence in split_news_sentences(block):
            if not factual_sentence(sentence, headline):
                continue
            if not sentences and len(sentence) > 360:
                continue
            trial = " ".join(sentences + [sentence])
            if len(trial) > 330:
                break
            if sentence not in sentences:
                sentences.append(sentence)
            if len(sentences) >= 2:
                break
        if not sentences:
            continue
        paragraph = " ".join(sentences)
        # Sentence fragments after a year abbreviation (e.g. "godine...")
        # should never become standalone explanatory paragraphs.
        if paragraph[0].islower():
            continue
        norm = normalized_title(paragraph)
        if not paras:
            # Opening a post with 'he said' or 'according to him' makes it
            # impossible to understand who is speaking.
            if re.match(r"^(po njegovim recima|po njenim recima|on je|ona je|dodao je|kako je naveo)", norm):
                continue
            overlap = event_terms(paragraph) & title_terms
            if len(title_terms) >= 3 and len(overlap) < 1:
                continue
            first_terms = event_terms(paragraph)
        else:
            # Follow-up sentences from *adjacent* source paragraphs may use
            # synonyms or pronouns. Distant material needs explicit matching
            # headline terms, otherwise it risks joining unrelated topics.
            distance = block_index - last_source_index
            common = event_terms(paragraph) & title_terms
            required = 2 if len(title_terms) >= 5 else 1
            if (distance > 1 or len(paras) >= 2) and len(common) < required:
                continue
        paras.append(paragraph)
        last_source_index = block_index
        if len(paras) >= 3:
            break

    # A story about a documentary premiere is meaningless unless the
    # reader knows WHICH film. Source sites sometimes name it farther down.
    film_context = film_premiere_context(blocks, headline)
    if film_context and not any(film_context in p for p in paras):
        if len(paras) >= 3:
            paras[2] = film_context
        else:
            paras.append(film_context)

    # A cultural-award article must state the concrete rule change.
    award_context = national_culture_award_context(blocks, headline)
    if award_context and not any(award_context in p for p in paras):
        if len(paras) >= 3:
            paras[2] = award_context
        else:
            paras.append(award_context)

    # Keep the decisive qualifier of 60-day foreign-cash bank rules.
    # It often appears below the first two paragraphs in Serbian reports.
    exception_context = financial_exception_context(blocks, headline)
    if exception_context and not any(exception_context in p for p in paras):
        if len(paras) >= 3:
            paras[2] = exception_context
        else:
            paras.append(exception_context)

    # For a price-focused article, extract a concrete currency amount when
    # it appears in the original body but not in the opening paragraphs.
    # Never estimate prices and never create amounts not found in the source.
    if price_headline(normalized_title(headline)):
        if not any(price_figure(paragraph) for paragraph in paras):
            for block in blocks[:12]:
                extra = next((
                    sentence for sentence in split_news_sentences(block)
                    if factual_sentence(sentence, headline)
                    and price_figure(sentence)
                ), "")
                if extra and all(extra not in p for p in paras):
                    if len(paras) >= 3:
                        paras[2] = extra
                    else:
                        paras.append(extra)
                    break

    if len(paras) < 2 or len(" ".join(paras)) < 165:
        return []
    return paras


def fetch_editorial_paragraphs(article: Article) -> list[str]:
    """Read the publisher story for context, not just a short RSS teaser."""
    try:
        response = requests.get(
            article.url, timeout=16,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; Serbia24NewsReader/1.1)",
                "Accept-Language": "sr-RS,sr;q=0.9",
            },
        )
        response.raise_for_status()
        if "html" not in response.headers.get("Content-Type", "").lower():
            return []
        # Avoid huge pages; text article extraction handles first few MB.
        # Let the extractor detect HTML charset from the original bytes.
        paragraphs = extract_article_paragraphs(response.content[:2_000_000])
        if any(commercial_copy(p) for p in paragraphs[:2]):
            # Do not fall back to a neutral RSS excerpt from a sponsored page.
            raise RuntimeError("Рекламный материал в первоисточнике")
        # The main post has 2-3 chosen paragraphs, but an editor cannot
        # explain conditions and antecedents if the rest of the article is
        # withheld. Preserve extra *source* text for fact-grounded review.
        SOURCE_CONTEXT_CACHE[canonical_url(article.url)] = [
            p for p in paragraphs[:24]
            if 45 <= len(p) <= 1200
        ][:14]
        result = select_news_paragraphs(paragraphs, article.title)
        if result:
            return result
        LOG.info("Недостаточно фактов в тексте статьи: %s", article.source)
    except (requests.RequestException, UnicodeError, ValueError) as exc:
        LOG.info("Недоступен текст статьи %s: %s", article.source, type(exc).__name__)
    return []


class FreeTranslator:
    """Free keyless translation with a secondary provider as fallback.

    These are public, unofficial/community endpoints; neither has an SLA.
    """

    def translate(self, text: str) -> str:
        if not text:
            return ""
        try:
            response = requests.get(
                "https://translate.googleapis.com/translate_a/t",
                params={
                    "client": "dict-chrome-ex",
                    "sl": "sr",
                    "tl": "ru",
                    "q": text,
                },
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()
            translated = data[0] if data and isinstance(data[0], str) else ""
            if translated and translated.strip() != text.strip():
                return translated.strip()
        except (ValueError, IndexError, KeyError, requests.RequestException):
            pass

        # MyMemory accepts up to 500 bytes per segment, anonymous quota 5000 chars/day.
        if len(text.encode("utf-8")) > 490:
            raise ValueError("Слишком длинный текст для бесплатного резервного переводчика")
        try:
            response = requests.get(
                "https://api.mymemory.translated.net/get",
                params={"q": text, "langpair": "sr|ru"},
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()
            if int(data.get("responseStatus", 0)) != 200:
                raise ValueError("MyMemory отказал в переводе")
            translated = html.unescape(data.get("responseData", {}).get("translatedText", "")).strip()
            if translated and translated != text.strip() and "MYMEMORY WARNING" not in translated.upper():
                return translated
        except (ValueError, requests.RequestException) as exc:
            raise RuntimeError("Оба бесплатных переводчика сейчас недоступны") from None
        raise RuntimeError("Бесплатный перевод недоступен")


def translate_article(article: Article, translator: FreeTranslator) -> tuple[str, str]:
    """Require a substantive, readable story, otherwise skip the article."""
    paragraphs_sr = fetch_editorial_paragraphs(article)

    # Emergency fallback: complete factual RSS sentences only, never teaser.
    if not paragraphs_sr:
        fallback = prepare_summary(article)
        paragraphs_sr = select_news_paragraphs([fallback], article.title) if fallback else []
    if len(paragraphs_sr) < 2:
        raise ValueError("Слишком мало проверяемых фактов для полноценной новости")

    title_ru = translator.translate(article.title)
    if not title_ru or title_ru.strip() == article.title.strip():
        raise ValueError("Не удалось перевести заголовок")

    translated = []
    for paragraph in paragraphs_sr:
        ru = (translator.translate(paragraph) or "").strip()
        if not ru or ru == paragraph.strip():
            raise ValueError("Не удалось перевести содержание новости")
        translated.append(ru)

    if len(translated) < 2 or sum(map(len, translated)) < 200:
        raise ValueError("Недостаточно содержания после перевода")
    draft = "\n\n".join(translated)
    extra_context = SOURCE_CONTEXT_CACHE.pop(canonical_url(article.url), [])
    # Keep all explicitly selected paragraphs and add supporting source
    # paragraphs up to a bounded budget, e.g. the condition for an exception
    # mentioned only near the middle of a long policy article.
    editor_source = list(paragraphs_sr)
    seen_facts = set(editor_source)
    chars_budget = 5000 - sum(map(len, editor_source))
    for block in extra_context:
        if block in seen_facts or chars_budget < len(block):
            continue
        editor_source.append(block)
        seen_facts.add(block)
        chars_budget -= len(block)
    edited = edit_news(article.title, editor_source, title_ru, draft)
    LOG.info(
        "ИИ получил %s смысловых блоков первоисточника (отобрано %s для чернового перевода)",
        len(editor_source), len(paragraphs_sr),
    )
    LOG.info(
        "Редакторский выпуск: %s абзаца, режим=%s, источник=%s",
        len(edited.paragraphs), edited.mode, article.source,
    )
    return edited.title, edited.text


def news_emoji(article: Article, title_ru: str) -> str:
    """Small, restrained topic indicator; avoid sensationalism."""
    title = normalized_title(article.title + " " + title_ru)
    categories = (
        (("banka", "banci", "banke", "bank"), "🏦"),
        (("goriv", "benzin", "dizel", "fuel"), "⛽"),
        (("vreme", "nevrem", "meteorolog"), "🌦️"),
        (("saobrac", "autoput", "putarin"), "🚗"),
        (("skol", "vrtic", "obrazovan"), "🎓"),
        (("zdravst", "bolnic", "lekar"), "🏥"),
        (("nekretn", "stanovi", "stanarina"), "🏠"),
        (("cena", "cene", "poskupl", "inflacij", "porez"), "💶"),
        (("izbor", "skupstin", "vlada", "ministar"), "🏛️"),
    )
    for keywords, emoji in categories:
        if any(word in title for word in keywords):
            return emoji
    return "🇷🇸"


def complete_sentences_for_budget(text: str, length_budget: int) -> str:
    """Do not truncate a post inside a sentence or source quotation."""
    if len(text) <= length_budget:
        return text.strip()
    result = []
    for block in text.split("\n\n"):
        sentences = split_news_sentences(block)
        for sentence in sentences:
            candidate = "\n\n".join(result + [sentence]) if not result else (
                "\n\n".join(result + [sentence])
            )
            if len(candidate) > length_budget:
                break
            result.append(sentence)
    return " ".join(result).strip()


NEWS_FOOTER_HASHTAG = "#Сербия24"


def format_post(article: Article, title_ru: str, summary_ru: str) -> str:
    emoji = news_emoji(article, title_ru)
    result = f"{emoji} <b>{html.escape(title_ru)}</b>\n\n"
    if summary_ru.strip():
        result += f"{html.escape(summary_ru.strip())}\n\n"
    result += (
        f'🔗 <a href="{html.escape(article.url, quote=True)}">'
        f"Источник: {html.escape(article.source)}</a>\n\n"
        f"{NEWS_FOOTER_HASHTAG}"
    )
    return result


def photo_caption(article: Article, title_ru: str, summary_ru: str) -> str:
    """Readable photo post, constrained to Telegram's 1024 visible characters."""
    title = title_ru.strip()
    emoji = news_emoji(article, title_ru)
    start = f"{emoji} <b>{html.escape(title)}</b>\n\n"
    source = (
        f'\n\n🔗 <a href="{html.escape(article.url, quote=True)}">'
        f"Источник: {html.escape(article.source)}</a>"
        f"\n\n{NEWS_FOOTER_HASHTAG}"
    )
    # Telegram counts the decoded caption, not HTML markup or the link URL.
    # Reserve the exact visible prefix and footer so the hashtag is never cut.
    visible_prefix = f"{emoji} {title}\n\n"
    visible_footer = f"\n\n🔗 Источник: {article.source}\n\n{NEWS_FOOTER_HASHTAG}"
    budget = max(0, min(770, 1024 - len(visible_prefix) - len(visible_footer)))
    content = summary_ru.strip()
    if len(content) > budget:
        # Never publish a dangling piece of a sentence. If the whole text
        # cannot fit, retain the first complete sentences.
        paragraphs = []
        remaining = budget
        for paragraph in content.split("\n\n"):
            if len(paragraph) <= remaining:
                paragraphs.append(paragraph)
                remaining -= len(paragraph) + 2
                continue
            if not paragraphs:
                clip = complete_sentences_for_budget(paragraph, remaining)
                if clip:
                    paragraphs.append(clip)
            break
        content = "\n\n".join(paragraphs)
    return start + html.escape(content) + source


class DeliveryUnknown(RuntimeError):
    """A request may have reached Telegram. Do not send a second representation."""


class DeliveryRejected(RuntimeError):
    """An explicit Telegram rejection. A later run can safely try again."""


class PublicationWindowClosed(RuntimeError):
    """The publication window or the story freshness window has elapsed."""


def _telegram_photo(token: str, channel: str, timeout: int, before_send=None, **options) -> bool:
    """Only a confirmed Telegram bad request can allow a different photo."""
    if before_send is not None:
        before_send()
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            timeout=timeout, allow_redirects=False, **options,
        )
        data = response.json()
        status = response.status_code
    except Exception:
        # Requests exceptions may include URLs with credentials. Never log them.
        raise DeliveryUnknown() from None
    if not isinstance(data, dict) or type(status) is not int:
        raise DeliveryUnknown()
    if data.get("ok") is False:
        code = data.get("error_code", status)
        if (type(code) is int and 400 <= code < 500 and code != 408
                and status in (200, code)):
            if code == 400:
                return False
            raise DeliveryRejected()
        raise DeliveryUnknown()
    if status != 200 or data.get("ok") is not True:
        raise DeliveryUnknown()
    # The scheduled publisher always requires a receipt. Older direct callers
    # also accept an acknowledgement with no result and keep their bool API.
    if before_send is not None or "result" in data:
        result = data.get("result")
        if not isinstance(result, dict) or type(result.get("message_id")) is not int or result["message_id"] <= 0:
            raise DeliveryUnknown()
        photos = result.get("photo")
        if not isinstance(photos, list) or not any(isinstance(p, dict) and p.get("file_id") for p in photos):
            raise DeliveryUnknown()
        if "chat" in result:
            chat = result["chat"]
            if not isinstance(chat, dict):
                raise DeliveryUnknown()
            actual = "@" + str(chat.get("username", "")) if channel.startswith("@") else str(chat.get("id", ""))
            if actual.casefold() != channel.casefold():
                raise DeliveryUnknown()
    return True


def telegram_api(method: str, token: str, payload: dict, timeout: int = 25, *, before_send=None) -> tuple[bool, str]:
    if method != "sendPhoto":
        raise ValueError("Unsupported news delivery method")
    sent = _telegram_photo(token, payload["chat_id"], timeout, before_send, json=payload)
    return sent, "" if sent else "Telegram отклонил фотографию"


def _telegram_channel_avatar(token: str, channel: str) -> bytes:
    """Use the real Telegram channel logo; no user uploads/hosting required."""
    try:
        resp = requests.get(
            f"https://api.telegram.org/bot{token}/getChat",
            params={"chat_id": channel}, timeout=12,
        )
        payload = resp.json()
        if not payload.get("ok"):
            return b""
        photo = payload.get("result", {}).get("photo", {})
        file_id = photo.get("big_file_id") or photo.get("small_file_id")
        if not file_id:
            return b""
        info = requests.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id}, timeout=12,
        ).json()
        path = info.get("result", {}).get("file_path", "")
        if not info.get("ok") or not path:
            return b""
        img = requests.get(f"https://api.telegram.org/file/bot{token}/{path}", timeout=15)
        img.raise_for_status()
        if len(img.content) > 2_000_000:
            return b""
        return img.content
    except (requests.RequestException, ValueError, KeyError):
        return b""


def branded_fallback_photo(token: str, channel: str) -> bytes:
    """Landscape 16:9 fallback with the channel avatar and НОВОСТИ label."""
    w, h = 1200, 675
    im = Image.new("RGB", (w, h), (3, 22, 59))
    px = im.load()
    for y in range(h):
        for x in range(w):
            # Dark broadcast-news blue background, subtle luminous center.
            dx, dy = (x - w / 2) / w, (y - h / 2) / h
            glow = max(0, int(35 * (1 - (dx * dx * 3 + dy * dy * 2))))
            px[x, y] = (4 + glow // 8, 20 + glow, 57 + glow * 2)
    draw = ImageDraw.Draw(im)
    for width, y, color in (
        (38, 37, (190, 18, 41)), (18, 75, (29, 90, 184)),
        (25, 615, (230, 237, 248)), (29, 648, (191, 26, 42)),
    ):
        draw.line([(0, y + 42), (w, y - 38)], fill=color, width=width)
    for radius in (220, 270):
        x0, y0 = w // 2 - radius, 310 - radius
        draw.ellipse([x0, y0, x0 + radius * 2, y0 + radius * 2],
                     outline=(27, 87, 160), width=3)
    draw.ellipse((415, 122, 785, 492), fill=(13, 42, 93), outline=(229, 232, 242), width=11)
    draw.arc((412, 119, 788, 495), 185, 360, fill=(215, 30, 44), width=15)
    draw.arc((412, 119, 788, 495), 0, 170, fill=(45, 110, 221), width=13)
    avatar = _telegram_channel_avatar(token, channel)
    if avatar:
        try:
            with Image.open(BytesIO(avatar)) as picture:
                portrait = ImageOps.fit(picture.convert("RGB"), (328, 328), method=Image.Resampling.LANCZOS)
            mask = Image.new("L", (328, 328), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, 327, 327), fill=255)
            im.paste(portrait, (436, 143), mask)
        except (OSError, ValueError):
            LOG.warning("Аватарку Telegram не удалось открыть; используем текстовый логотип")
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 88)
    except OSError:
        font = ImageFont.load_default()
    draw = ImageDraw.Draw(im)
    word = "Сербия 24"
    box = draw.textbbox((0, 0), word, font=font, stroke_width=1)
    tw = box[2] - box[0]
    text_x = (w - tw) / 2
    # Two-tier broadcast nameplate, matching the news-logo mockup.
    draw.rounded_rectangle(
        (max(40, text_x - 35), 485, min(w - 40, text_x + tw + 35), 584),
        radius=18, fill=(151, 19, 37), outline=(238, 242, 250), width=4,
    )
    draw.text((text_x, 487), word, fill=(255, 255, 255), font=font,
              stroke_width=2, stroke_fill=(8, 22, 54))
    news_label = "НОВОСТИ"
    try:
        news_font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 48,
        )
    except OSError:
        news_font = ImageFont.load_default()
    label_box = draw.textbbox((0, 0), news_label, font=news_font)
    label_width = label_box[2] - label_box[0]
    draw.rounded_rectangle(
        (335, 590, 865, 659),
        radius=12, fill=(240, 246, 255), outline=(40, 115, 221), width=4,
    )
    draw.text(
        ((w - label_width) / 2, 593), news_label,
        fill=(15, 51, 115), font=news_font,
    )
    out = BytesIO()
    im.save(out, format="JPEG", quality=88, optimize=True)
    return out.getvalue()


def send_branded_fallback(token: str, channel: str, caption: str, *, before_send=None) -> None:
    """Never publish a text-only item if the user requested photo-only posts."""
    image = branded_fallback_photo(token, channel)
    if not _telegram_photo(
        token, channel, 35, before_send,
        data={"chat_id": channel, "caption": caption, "parse_mode": "HTML"},
        files={"photo": ("serbia24.jpg", BytesIO(image), "image/jpeg")},
    ):
        raise DeliveryRejected()


def post_telegram(
    message: str,
    token: str,
    channel: str,
    preview_url: str = "",
    photo_url: str = "",
    caption: str = "",
    *, before_send=None,
) -> bool:
    """Send real article picture or branded fallback, NEVER plain text."""
    if photo_url and caption:
        success, _ = telegram_api(
            "sendPhoto",
            token,
            {
                "chat_id": channel,
                "photo": photo_url,
                "caption": caption,
                "parse_mode": "HTML",
                "show_caption_above_media": False,
            },
            timeout=30, before_send=before_send,
        )
        if success:
            return True
        LOG.warning("Telegram отклонил исходное фото. Используем логотип.")
    send_branded_fallback(token, channel, caption or message, before_send=before_send)
    LOG.info("Опубликована новость с резервным логотипом канала")
    return False


def verify_telegram_bot(token: str, channel: str) -> None:
    """Fail safely before publishing if the bot lacks channel post permission."""
    def api(method: str, params: dict | None = None) -> dict:
        try:
            response = requests.get(
                f"https://api.telegram.org/bot{token}/{method}",
                params=params or {},
                timeout=15,
            )
            payload = response.json()
        except (requests.RequestException, ValueError):
            raise RuntimeError(f"Не удалось связаться с Telegram ({method})") from None
        if response.status_code != 200 or not payload.get("ok"):
            raise RuntimeError(f"Telegram отклонил проверку {method}")
        return payload["result"]

    me = api("getMe")
    if not me.get("is_bot") or not me.get("id"):
        raise RuntimeError("Указанный токен не принадлежит Telegram-боту")
    member = api(
        "getChatMember", {"chat_id": channel, "user_id": me["id"]}
    )
    status = member.get("status")
    if status == "creator":
        return
    if status != "administrator" or not member.get("can_post_messages", False):
        raise RuntimeError(
            "Добавьте бота администратором канала с правом «Публиковать сообщения»"
        )
    LOG.info("Подтверждены права публикации в канале %s", channel)


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"seen": {}, "posted": [], "photos": {}, "phashes": {}}
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf8"))
        return {
            "seen": dict(state.get("seen", {})),
            "posted": list(state.get("posted", [])),
            "photos": dict(state.get("photos", {})),
            "phashes": dict(state.get("phashes", {})),
        }
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Повреждён файл истории; публикация остановлена") from exc


def prune_state(state: dict, now: datetime) -> None:
    threshold = (now - timedelta(days=60)).timestamp()
    for field in ("seen", "photos", "phashes"):
        state.setdefault(field, {})
        state[field] = {
            k: v for k, v in state[field].items() if float(v) > threshold
        }
    state["posted"] = [
        p for p in state["posted"] if float(p.get("ts", 0)) > threshold
    ]


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    temp.replace(STATE_FILE)


def run() -> str | None:
    now = datetime.now(timezone.utc)
    state = load_state()
    prune_state(state, now)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    channel = os.getenv("TELEGRAM_CHANNEL", "").strip()
    dry_run = os.getenv("DRY_RUN", "0").strip() == "1"
    if not publication_allowed(now):
        LOG.info("Тихие часы в Белграде (22:00–08:00): публикаций не будет")
        return
    if not dry_run and (not token or not channel):
        raise RuntimeError("Задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHANNEL")

    if not dry_run:
        verify_telegram_bot(token, channel)

    now_local_date = now.astimezone(TZ).date()
    # Never exceed 10 news posts in a Belgrade-local calendar day.
    daily_limit = min(10, max(1, int(os.getenv("DAILY_LIMIT", "10"))))
    per_run_limit = 1
    # An unconfirmed delivery may have reached the channel. Reserve its slot
    # for rate limiting without adding it to the list of published stories.
    posted_today = sum(
        1 for ts in _publication_slots(state)
        if datetime.fromtimestamp(ts, TZ).date() == now_local_date
    )
    remaining = min(per_run_limit, daily_limit - posted_today)
    if remaining <= 0:
        LOG.info("Дневной лимит %s достигнут", daily_limit)
        return
    # Frequent RSS checks do not mean frequent channel posts:
    # wait at least 90 minutes after the LAST successfully recorded post.
    if not interval_allows_publication(state, now):
        due = next_eligible_publication(state, now)
        LOG.info(
            "Интервал 90 минут ещё не прошёл. Следующий возможный пост: %s по Белграду",
            due.astimezone(TZ).strftime("%Y-%m-%d %H:%M") if due else "сейчас",
        )
        return

    all_articles = fetch_news()
    # A feed using the very same picture for different articles is likely
    # providing a generic promo/placeholder (such as a Danas interview).
    image_counts = Counter(a.image_url for a in all_articles if a.image_url)
    generic_images = {url for url, count in image_counts.items() if count > 1}
    if generic_images:
        LOG.info("Скрываем %s повторяющихся шаблонных изображений RSS", len(generic_images))
    candidates = [a for a in all_articles if news_fresh_enough(a, now) and relevant(a)]
    candidates = rank_news(candidates, now)
    LOG.info(
        "Подходящих свежих новостей: %s; среди них полезных (балл >= %s): %s",
        len(candidates), MIN_INTEREST_SCORE,
        sum(news_interest_score(a, now) >= MIN_INTEREST_SCORE for a in candidates),
    )
    translator = FreeTranslator()
    sent = 0
    failure = None
    for article in candidates:
        if sent >= remaining:
            break
        score = news_interest_score(article, now)
        if score < MIN_INTEREST_SCORE:
            LOG.info("Пропускаем малополезную новость (оценка %s): %s", score, article.title[:90])
            continue
        if is_duplicate(article, state):
            continue
        attempted = False
        try:
            title_ru, summary_ru = translate_article(article, translator)
            message = format_post(article, title_ru, summary_ru)
            sent_image = False
            image_url = ""
            fingerprint = ""
            if dry_run:
                LOG.info("DRY_RUN: %s", message)
            else:
                if article.image_url and article.image_url in generic_images:
                    LOG.info("Шаблонное фото на нескольких новостях — публикуем без него: %s", article.source)
                    image_url = ""
                else:
                    image_url = article_photo(article)
                if image_url:
                    # Skip repeating a visual from another story, even if its
                    # article link and headline are different.
                    if photo_url_key(image_url) in state.get("photos", {}):
                        LOG.info("Фото уже использовалось: %s", article.source)
                        image_url = ""
                    else:
                        fingerprint = fetch_image_fingerprint(image_url)
                        if is_repeated_photo(image_url, fingerprint, state):
                            LOG.info("Повторяющаяся фотография: %s", article.source)
                            image_url = ""
                caption = photo_caption(article, title_ru, summary_ru)
                pending = _pending_key(article)

                def before_send() -> None:
                    nonlocal attempted
                    # Reserve the story before the first POST. A process crash
                    # after Telegram has accepted it must not cause a local retry.
                    if not attempted:
                        attempted = True
                        state["seen"][pending] = datetime.now(timezone.utc).timestamp()
                        save_state(state)
                    # Building a fallback can take time even after a confirmed
                    # rejection. Recheck the clock immediately before each POST.
                    current = datetime.now(timezone.utc)
                    if (not publication_allowed(current)
                            or current.astimezone(TZ).date() != now_local_date
                            or not news_fresh_enough(article, current)):
                        raise PublicationWindowClosed()

                try:
                    sent_image = post_telegram(
                        message, token, channel, article.url, image_url, caption,
                        before_send=before_send,
                    )
                except DeliveryUnknown:
                    state["seen"][pending] = datetime.now(timezone.utc).timestamp()
                    save_state(state)
                    LOG.warning("Telegram не подтвердил отправку. Повтор заблокирован для %s.", article_id(article))
                    # Keep the workflow's history step enabled for an uncertain POST.
                    print("::warning::Нет подтверждения Telegram. Сохраняем блокировку повтора.")
                    break
                except (DeliveryRejected, PublicationWindowClosed) as exc:
                    state["seen"].pop(pending, None)
                    save_state(state)
                    if isinstance(exc, PublicationWindowClosed):
                        LOG.info("Время публикации истекло. Отправка остановлена.")
                    else:
                        LOG.warning("Telegram явно отклонил отправку. Новость остаётся доступна для следующего запуска.")
                        failure = "telegram_rejected"
                    break
                state["seen"].pop(pending, None)
            sent += 1
            stamp = datetime.now(timezone.utc).timestamp()
            if sent_image and image_url:
                state.setdefault("photos", {})[photo_url_key(image_url)] = stamp
                if fingerprint:
                    state.setdefault("phashes", {})[fingerprint] = stamp
            state["seen"][article_id(article)] = stamp
            state["posted"].append({
                "ts": stamp,
                "title_norm": normalized_title(article.title),
                "summary_norm": normalized_title(article.summary[:500]),
                "source": article.source,
                # Public, already-published text retained for future quality
                # review; do not store Telegram tokens or private data.
                "published_title_ru": title_ru,
                "published_text_ru": summary_ru,
                "article_url": article.url,
                "caption_text": BeautifulSoup(
                    caption if not dry_run else message, "html.parser"
                ).get_text("\n", strip=True),
            })
            if not dry_run:
                save_state(state)
            LOG.info("Публикация %s/%s: %s (%s)", sent, remaining, article.title[:60], article.source)
            time.sleep(2)
        except _EditorUnavailable:
            # The editor already tried its permitted backups. A low grade or
            # an unsuitable story is a normal skip, not a transport outage.
            failure = "editor_unavailable"
            LOG.warning("Нет ответа редактора после переключения на резерв.")
            break
        except Exception as exc:
            LOG.warning("Остановлена обработка новости %s (%s)", article_id(article), type(exc).__name__)
            if attempted:
                print("::warning::Неподтверждённая отправка. Проверьте канал до повторного выпуска.")
                break
    LOG.info("Всего новых публикаций: %s", sent)
    if not dry_run and not sent and (failure or not all_articles):
        return failure or "feeds_empty"
    return None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        problem = run()
        if problem:
            print(f"::error::Выпуск новостей не состоялся ({problem}). Проверьте журнал источников и редактора.")
            sys.exit(1)
    except Exception:
        LOG.exception("Ошибка выполнения")
        sys.exit(1)
