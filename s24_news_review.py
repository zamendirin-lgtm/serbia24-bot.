"""Additional checks on the Russian copy against the *original* news story.

These are reasons to re-edit, never automatic replacements or proof of accuracy.
Keep translated drafts out of source so they cannot corroborate their own errors.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo


_LATIN = r"[a-zA-ZÀ-ÖØ-öø-ÿĀ-ž]"
_CYR = r"[А-Яа-яЁё]"
_MIXED = re.compile(rf"{_CYR}{_LATIN}|{_LATIN}{_CYR}")
_CALQUES = re.compile(
    r"\b(?:почина(?:ется|ются|ют|ет|лась|лись|лся)|в\s+взрыв[аеу]?|"
    r"двомесячн[а-яё]*|почтовой\s+указ[ыа])\b", re.I,
)
_DEBRIS = re.compile(
    r"�|<\|[a-z_]+\|>|\[(?:вставить|уточнить|заголовок|текст|источник|название|"
    r"дата|сумма|имя|перевод|todo)\b[^\]]*\]|(?:\.\.\.|[,;:–—]|"
    r"\b(?:котор(?:ый|ые|ая|ое)|чтобы|что|потому|также|и|но|или|для|на|из|в|от))\s*$",
    re.I | re.M,
)

# Standard Serbian grouping uses dots. Do not turn 1,5 or a dotted date into 15.
_GROUPED = re.compile(r"(?<![\d.,])\d{1,3}(?:[. \u00a0\u202f]\d{3})+(?!\d|\.\d)")


def normalize_grouped_numbers(text: str) -> str:
    """For the editor's separate check of plain digit tokens in both languages."""
    return _GROUPED.sub(lambda m: re.sub(r"\D", "", m[0]), text)


_NUMBER = r"\d+(?:[.,]\d+)?"
_SCALE = (r"тыс(?:яч[аиу]?|\.)?|hiljad[aeu]?|хиљад[аеу]?|млн\.?|miliona?|"
          r"милиона?|миллион(?:ов|а)?|млрд\.?|milijard[aeiu]?|милијард[аеиу]?|миллиард(?:ов|а)?")
_CURRENCY = {
    "RSD": r"rsd|дин(?:\.|ар(?:а|ов|у|е|има)?)?|din(?:\.|ar(?:a|u|e|ima)?)?",
    "EUR": r"€|eur|евро|евра|еур[ао]|evr[ao]|eur[ao]",
    "USD": r"\$|usd|доллар(?:ов|а)?|долара?|dolara?",
}
_MONEY = re.compile(
    rf"(?<![\w.,])(?:(?P<low>{_NUMBER})\s*(?:[-‑–—]|до|do)\s*)?"
    rf"(?P<n>{_NUMBER})\s*(?P<scale>{_SCALE})?\s*"
    rf"(?P<unit>{'|'.join(_CURRENCY.values())})(?!\w)", re.I,
)
_PREFIX_MONEY = re.compile(
    rf"(?<!\w)(€|\$|eur|usd|rsd)\s*({_NUMBER}(?:\s*(?:{_SCALE}))?)(?!\w)", re.I
)


def _amounts(text: str) -> set[tuple[Decimal, str]]:
    amounts = set()
    text = _PREFIX_MONEY.sub(r"\2 \1", normalize_grouped_numbers(text.lower()))
    for m in _MONEY.finditer(text):
        unit = next(k for k, v in _CURRENCY.items() if re.fullmatch(v, m["unit"]))
        scale = m["scale"] or ""
        factor = (1 if not scale else 1_000 if scale.startswith(("тыс", "hilj", "хиљ"))
                  else 1_000_000_000 if scale.startswith("млрд") or "ard" in scale
                  or "ард" in scale else 1_000_000)
        for value in (m["low"], m["n"]):
            if value:
                amounts.add((Decimal(value.replace(",", ".")) * factor, unit))
    return amounts


_MONTHS = (
    "января januar januara јануар јануара", "февраля februar februara фебруар фебруара",
    "марта mart marta март", "апреля april aprila април априла", "мая maj maja мај маја",
    "июня jun juna јун јуна", "июля jul jula јул јула", "августа avgust avgusta август",
    "сентября septembar septembra септембар септембра", "октября oktobar oktobra октобар октобра",
    "ноября novembar novembra новембар новембра", "декабря decembar decembra децембар децембра",
)
_MONTH = {word: n for n, names in enumerate(_MONTHS, 1) for word in names.split()}
_DATE = re.compile(
    rf"(?<![\w.])(?:(?P<iso>20\d\d)-(?P<im>\d\d)-(?P<id>\d\d)|"
    rf"(?P<day>\d{{1,2}})(?:\.?\s*(?P<name>{'|'.join(_MONTH)})\b(?:\s+(?P<year>\d{{4}}))?"
    rf"|[./]\s*(?P<num>\d{{1,2}})[./]\s*(?P<ny>\d{{4}})))(?!\w)"
)
_RELATIVE = {"сутра": 1, "sutra": 1, "завтра": 1, "сегодня": 0, "danas": 0, "данас": 0,
             "вчера": -1, "juče": -1, "јуче": -1, "послезавтра": 2, "preksutra": 2, "прекосутра": 2}
_ANNOUNCE = r"(?:сообщил|заявил|объявил|обнародовал|подтвердил|рассказал)[аои]?"
_PAST = rf"(?:{_ANNOUNCE}|(?:начал|произошл|открыл|закрыл|выплатил|завершил|состоял|прошл|получил|был)[аои]?(?:сь|ся)?)"
_START = r"(?:počinje|počeće|pocece|pocinje|почиње|почеће|начн[её]тся)"
_PAYMENT = r"(?:isplata|исплата|выплат[аы])"
_CLAUSE_START = r"(?:^|[.!?\n])[^\w\n]*"
_SUBJECT = r"(?:\s+года)?(?:\s+[а-яё-]+){0,5}?\s+"


def _dates(text: str):
    for m in _DATE.finditer(text):
        month = _MONTH[m["name"]] if m["name"] else int(m["im"] or m["num"])
        yield m, (int(m["id"] or m["day"]), month, int(m["iso"] or m["year"] or m["ny"] or 0))


def _date_review(text: str, source: str, today: date) -> list[str]:
    source_dates, payments = set(), set()
    for m, key in _dates(source):
        source_dates.add(key)
        before, after = source[max(0, m.start()-55):m.start()], source[m.end():m.end()+55]
        if (re.match(rf"[.,\s]*(?:{_START}\s+{_PAYMENT}|{_PAYMENT}\s+{_START})\b", after)
                or re.search(rf"\b(?:{_START}\s+{_PAYMENT}|{_PAYMENT}\s+{_START})[^\n.!?]{{0,20}}$", before)):
            payments.add(key[:2])
    for word in set(re.findall(r"\w+", source)).intersection(_RELATIVE):
        dt = today + timedelta(days=_RELATIVE[word])
        source_dates.add((dt.day, dt.month, dt.year))

    reasons = []
    if re.search(_CLAUSE_START + r"(?:завтра|послезавтра)" + _SUBJECT + _PAST + r"\b", text):
        reasons.append("Будущее событие описано в прошедшем времени")
    for m, (day, month, year) in _dates(text):
        try:
            dt = date(year or today.year, month, day)
            if not year and today.month == 12 and month == 1:
                dt = dt.replace(year=today.year + 1)
        except ValueError:
            reasons.append("Проверьте календарную дату")
            continue
        inferred = today.year + int(today.month == 12 and month == 1) - int(today.month == 1 and month == 12)
        if not any(d == day and mo == month and (not year or (y or inferred) == year)
                   for d, mo, y in source_dates):
            reasons.append("Сверьте дату с оригиналом")
        # Only a clause anchored at its start. «С 29 декабря ...», «на 29 декабря
        # назначили» and «29 декабря начнутся выплаты, сообщил ...» are legitimate.
        if not re.search(_CLAUSE_START + "$", text[:m.start()]):
            continue
        tail = text[m.end():m.end()+100]
        if (day, month) in payments and re.match(_SUBJECT + _ANNOUNCE + r"\b", tail):
            reasons.append("Дата начала выплат в источнике стала датой объявления")
        elif (0 < (dt - today).days <= (366 if year else 14)
              and re.match(_SUBJECT + _PAST + r"\b", tail)):
            reasons.append("Будущее событие описано в прошедшем времени")
    return reasons


def review_news(title: str, body: str | list[str] | tuple[str, ...], source: str,
                now: datetime | None = None) -> list[str]:
    """Return concise Russian editing instructions. An empty list means no flags."""
    if isinstance(body, (list, tuple)):
        body = "\n".join(body)
    if not title.strip() or not body.strip() or not source.strip():
        return ["Отсутствует заголовок, текст или оригинал новости"]
    text = unicodedata.normalize("NFKC", title.strip() + "\n" + body.strip())
    source = unicodedata.normalize("NFKC", source).lower()
    reasons = []
    if _MIXED.search(text):
        reasons.append("Разделите латиницу и кириллицу внутри слова")
    if _CALQUES.search(text):
        reasons.append("Исправьте буквальный перевод и русское согласование")
    if _DEBRIS.search(text):
        reasons.append("Уберите служебные вставки и завершите оборванные фразы")
    if _amounts(text) - _amounts(source):
        reasons.append("Сверьте сумму и валюту с оригиналом")
    today = (now or datetime.now(ZoneInfo("Europe/Belgrade"))).date()
    reasons.extend(_date_review(text.lower(), source, today))
    return list(dict.fromkeys(reasons))
