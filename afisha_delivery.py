"""Photo-only Telegram delivery shared by normal and Friday editions."""
from __future__ import annotations

from dataclasses import dataclass
import html
import re

import requests


@dataclass(frozen=True)
class PhotoReceipt:
    message_id: int
    media_source: str


class DeliveryUnknown(Exception):
    """A POST may have succeeded. Do not try another representation."""


class DeliveryRejected(Exception):
    """A definitive failure that switching to a different photo cannot fix."""


def fits_caption(text: str) -> bool:
    # Telegram measures the text after parsing entities, not the URL lengths.
    # Be conservative about astral characters (including emoji).
    visible = html.unescape(re.sub(r"<[^>]*>", "", text))
    return len(visible.encode("utf-16-le")) <= 2048


def fit_caption(text: str) -> str:
    """Drop optional prose as a single unit. Never split HTML, dates or links."""
    if not fits_caption(text):
        text = re.sub(r"(?ms)^📝 .*?(?=\n\n🔗 )", "", text, count=1)
        text = re.sub(r"\n{3,}", "\n\n", text)
    return text if fits_caption(text) else ""


def send_photo(session, api: str, chat: str, kind: str, **kwargs) -> PhotoReceipt | None:
    """Only a definite bad request can advance to the next photo method."""
    try:
        response = session.post(api + "sendPhoto", allow_redirects=False, **kwargs)
        code = response.status_code
        if isinstance(code, int) and 400 <= code < 500:
            if code == 400:
                return None
            if code != 408:
                raise DeliveryRejected()
        if not response.ok or (isinstance(code, int) and code != 200):
            raise DeliveryUnknown()
        body = response.json()
    except (requests.RequestException, ValueError):
        # Never log request exceptions, which can include the bot credential.
        raise DeliveryUnknown() from None
    if not isinstance(body, dict):
        raise DeliveryUnknown()
    if body.get("ok") is False:
        if body.get("error_code") == 400:
            return None
        raise DeliveryRejected()
    message = body.get("result")
    if body.get("ok") is not True or not isinstance(message, dict):
        raise DeliveryUnknown()
    mid, sizes = message.get("message_id"), message.get("photo")
    if (type(mid) is not int or mid < 1 or not isinstance(sizes, list)
            or not any(isinstance(size, dict) and size.get("file_id") for size in sizes)):
        raise DeliveryUnknown()
    target = message.get("chat")
    if isinstance(target, dict):
        address = ("@" + str(target.get("username", "")) if chat.startswith("@")
                   else str(target.get("id", "")))
        if address.casefold() != chat.casefold():
            raise DeliveryUnknown()
    return PhotoReceipt(mid, kind)
