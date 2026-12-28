"""One-off corrections for two known channel captions. No publishing fallback."""
import os
import sys
from html import escape

import requests
from bs4 import BeautifulSoup

CHANNEL = "serbia24live"
STORIES = {
    189: {
        "title": "29 декабря в Бариче начнут выплачивать помощь пострадавшим от взрыва",
        "text": "Красный Крест Сербии начнёт выплаты жителям Барича, Малой Моштаницы и Мислоджина, чьи дома пострадали при взрыве на заводе «Прва искра». Размер первой выплаты составит 242 840 динаров на домохозяйство. Деньги будут перечислять по мере проверки заявок.\n\nСначала Красный Крест уведомит получателей по СМС. Затем Почта Сербии пришлёт номер денежного перевода. Получить деньги в любом почтовом отделении сможет глава домохозяйства или подавший заявку член семьи. Потребуются удостоверение личности и номер перевода.",
        "url": "https://www.euronews.rs/srbija/aktuelno/258582/pocinje-isplata-pomoci-za-domacinstva-u-baricu/vest",
        "label": "Euronews Srbija",
        "icon": "💶",
        "marker": "Починается выплата помощи пострадавшим в взрыве в Бариче"
    },
    182: {
        "title": "Верховный суд Сербии попросил продлить срочные договоры работников судов",
        "text": "Председатель Верховного суда Сербии Миролюб Томич призвал правительство и Министерство юстиции принять необходимые меры, чтобы сотрудники судебной системы, работающие по срочным договорам, могли продолжить работу.\n\nПо оценке суда, если договоры не продлят, часть сотрудников может потерять работу. Это усугубит нехватку кадров и осложнит работу судов.",
        "url": "https://nova.rs/vesti/hronika/vrhovni-sud-pozvao-vladu-i-ministarstvo-pravde-da-produze-ugovore",
        "label": "Nova.rs",
        "icon": "🏛️",
        "marker": "Миroljub Tomić"
    }
}


def caption(story):
    return (f"{story['icon']} <b>{escape(story['title'])}</b>\n\n"
            f"{escape(story['text'])}\n\n"
            f'🔗 <a href="{escape(story["url"])}">Источник: {escape(story["label"])}</a>'
            "\n\n#Сербия24")


def check_page(doc, number):
    story = STORIES[number]
    roots = BeautifulSoup(doc, "html.parser").select(
        f'.tgme_widget_message[data-post="{CHANNEL}/{number}"]')
    if len(roots) != 1 or not roots[0].select_one(".tgme_widget_message_photo_wrap"):
        raise ValueError("no unique photo post")
    node = roots[0].select_one(".tgme_widget_message_text")
    hrefs = [a["href"].rstrip("/") for a in node.select("a[href]")
             if a.get_text(strip=True).startswith("Источник:")] if node else []
    if hrefs != [story["url"]]:
        raise ValueError("source changed")
    text = " ".join(node.get_text(" ", strip=True).split())
    if story["title"] in text and " ".join(story["text"].split()) in text:
        return False
    if story["marker"] not in text or "#Сербия24" not in text:
        raise ValueError("post changed")
    return True


def api(method, **kwargs):
    if method not in ("getChat", "editMessageCaption"):
        raise ValueError("unexpected method")
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    res = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                        json={"chat_id": "@" + CHANNEL, **kwargs},
                        timeout=20, allow_redirects=False)
    if res.status_code != 200 or res.json().get("ok") is not True:
        raise ValueError("Telegram rejected the request")
    return res.json()["result"]


def run():
    chat = api("getChat")
    if chat.get("type") != "channel" or chat.get("username", "").lower() != CHANNEL:
        raise ValueError("wrong channel")
    problems = 0
    for number, story in STORIES.items():
        try:
            page = requests.get(f"https://t.me/{CHANNEL}/{number}?embed=1",
                                timeout=20, allow_redirects=False)
            if page.status_code != 200 or len(page.content) > 1500000:
                raise ValueError("missing preview")
            if not check_page(page.content.decode("utf-8"), number):
                print(f"{number} already corrected")
                continue
            result = api("editMessageCaption", message_id=number,
                         caption=caption(story), parse_mode="HTML")
            if (result.get("message_id") != number or result["chat"]["id"] != chat["id"]
                    or story["title"] not in result.get("caption", "") or not result.get("photo")):
                raise ValueError("no confirmation")
            print(f"{number} caption corrected and confirmed")
        except Exception as error:
            print(f"{number} unconfirmed ({type(error).__name__})")
            problems += 1
    return int(problems > 0)


if __name__ == "__main__":
    try:
        sys.exit(run())
    except Exception as error:
        # Never print request URLs or exception messages that can contain secrets.
        sys.exit(f"Channel check failed ({type(error).__name__})")

