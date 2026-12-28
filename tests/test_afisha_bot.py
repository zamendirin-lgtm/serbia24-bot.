"""Offline tests for sources, dates, prices, dedupe and Russian Telegram cards."""
import unittest
import requests
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import Mock

from afisha_bot import (
    Event, event_price, parse_jsonld_events, list_event_urls, event_in_window,
    select, format_event, parse_date, publish, safe_source_url
)

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=ZoneInfo("Europe/Belgrade"))
URL = "https://novisad.travel/en/kalendar-dogadjaja/sjaj-2026"
PAGE = r"""
<html>
<head><script type="application/ld+json">
{"@context":"https://schema.org","@type":"Event",
"name":"Sjaj – international jewellery fair",
"startDate":"2026-11-14T10:00:00+01:00",
"endDate":"2026-11-15T18:00:00+01:00",
"url":"https://novisad.travel/en/kalendar-dogadjaja/sjaj-2026",
"description":"Jewellery and watchmakers exhibit their collections.",
"location":{"@type":"Place","name":"Novosadski sajam",
"address":{"@type":"PostalAddress","addressLocality":"Novi Sad"}},
"offers":{"@type":"Offer","lowPrice":"500","priceCurrency":"RSD"},
"image":"https://novisad.travel/example.jpg"}
</script></head><body><h1>Jewellery fair</h1></body></html>
"""

class AfishaTests(unittest.TestCase):
    def test_event_end_and_same_day_caption(self):
        e = Event(URL, "Концерт", "Нови-Сад", "Сцена",
                  NOW.replace(hour=10), NOW.replace(hour=13, minute=15))
        self.assertIn("13.11.2026 в 10:00–13:15", format_event(e))
        self.assertTrue(event_in_window(e, NOW))
        self.assertFalse(event_in_window(e, e.end))
        self.assertFalse(event_in_window(e, NOW.replace(hour=14)))

    def test_dates_without_times_do_not_invent_midnight(self):
        e = Event(URL, "Выставка", "Нови-Сад", "Сцена",
                  NOW.replace(hour=0), NOW.replace(day=14, hour=0))
        card = format_event(e)
        self.assertIn("13.11.2026–14.11.2026", card)
        self.assertNotIn("00:00", card)
        self.assertTrue(event_in_window(e, NOW.replace(day=14)))

    def test_jsonld_event_price_city_and_dates(self):
        e = parse_jsonld_events(PAGE, URL)
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0].city, "Нови-Сад")
        self.assertEqual(e[0].venue, "Novosadski sajam")
        self.assertEqual(e[0].price, "от 500 дин.")
        self.assertEqual(e[0].start.date().isoformat(), "2026-11-14")
        self.assertTrue(event_in_window(e[0], NOW))

    def test_free_and_unknown_price(self):
        self.assertEqual(event_price({"isAccessibleForFree": True}, ""), "Бесплатно (по данным организатора)")
        self.assertEqual(event_price({}, "Ulaz je slobodan."), "Бесплатно (по данным источника)")
        self.assertEqual(event_price({}, "An exhibition of 300 works"), "не указана")
        self.assertEqual(event_price({"offers": {"price": "800", "priceCurrency": "RSD"}}, ""), "800 дин.")

    def test_does_not_infer_from_zero_unrelated(self):
        self.assertEqual(event_price({}, "20 years 10 artists, exhibitions begin at 18:00"), "не указана")

    def test_rejects_missing_or_past_date(self):
        self.assertEqual(parse_jsonld_events(PAGE.replace("2026-11-14T10:00:00+01:00","invalid"), URL), [])
        old = Event(URL, "Old", "Нови-Сад", "", datetime(2026, 10, 1, tzinfo=NOW.tzinfo))
        self.assertFalse(event_in_window(old, NOW))

    def test_ongoing_exhibition(self):
        running = Event(URL, "Show", "Нови-Сад", "",
                        datetime(2026, 10, 1, tzinfo=NOW.tzinfo),
                        datetime(2026, 11, 22, tzinfo=NOW.tzinfo))
        self.assertTrue(event_in_window(running, NOW))

    def test_list_event_links_only(self):
        html = f"""<div class="tribe-events-calendar-list__event-row">
          <h3 class="tribe-events-calendar-list__event-title"><a href="{URL}">Event</a></h3>
          <a href="https://evil.test/a">Ad</a>
          <h3 class="tribe-events-calendar-list__event-title"><a href="{URL}?utm=1">Dup</a></h3>
          </div>"""
        self.assertEqual(list_event_urls(html), [URL])

    def test_no_invented_price_or_false_free(self):
        e = parse_jsonld_events(PAGE.replace('"offers":{"@type":"Offer","lowPrice":"500","priceCurrency":"RSD"},', ''), URL)[0]
        self.assertEqual(e.price, "не указана")
        card = format_event(e, "Выставка ювелирных изделий", "Ювелиры покажут свои работы.")
        self.assertIn("Выставка ювелирных изделий", card)
        self.assertIn("не указана", card)
        self.assertIn("<b>Цена:</b> не указана", card)
        self.assertIn("14.11.2026 в 10:00–15.11.2026 в 18:00", card)
        self.assertIn("Нови-Сад", card)
        self.assertIn("<b>Город:</b> Нови-Сад", card)
        self.assertIn("<b>Место проведения:</b> Novosadski sajam", card)
        self.assertNotIn("Нови-Сад · ", card)
        self.assertIn(">Подробности</a>", card)
        self.assertNotIn("Купить билеты", card)
        self.assertNotIn("ℹ️ Время и цену проверьте", card)
        self.assertNotIn("Бесплатно", card)

    def test_fabrika_venue_has_verified_address(self):
        e = parse_jsonld_events(PAGE, URL)[0]
        from dataclasses import replace
        e = replace(e, venue="SKCNS Fabrika")
        card = format_event(e, "Фестиваль", "На сцене выступят музыкальные коллективы.")
        self.assertIn("Место проведения:</b> SKCNS Fabrika", card)
        self.assertIn("Bulevar despota Stefana 5", card)

    def test_separate_links_when_real_tickets_available(self):
        from dataclasses import replace
        item = parse_jsonld_events(PAGE, URL)[0]
        only_details = format_event(item, "Выставка украшений", "На выставке представят украшения ювелиров.")
        self.assertIn(">Подробности</a>", only_details)
        self.assertNotIn("Купить билеты", only_details)
        with_tickets = replace(item, ticket_url="https://tickets.rs/event/sjaj_2026_123")
        text = format_event(with_tickets, "Выставка украшений", "На выставке представят украшения ювелиров.")
        self.assertIn(">Подробности</a>", text)
        self.assertIn('href="https://tickets.rs/event/sjaj_2026_123">Купить билеты</a>', text)
        self.assertNotIn("Подробности и билеты", text)

    def test_ticket_link_only_when_explicitly_labeled(self):
        from afisha_bot import find_ticket_link, safe_ticket_url
        from bs4 import BeautifulSoup
        html = '<main><a href="/en/kalendar-dogadjaja/sjaj-2026">Tickets</a><a href="https://tickets.rs/event/sjaj_2026">Kupi kartu</a></main>'
        self.assertEqual(find_ticket_link(BeautifulSoup(html, "html.parser"), {}, URL),
                         "https://tickets.rs/event/sjaj_2026")
        html = '<main><a href="/en/kalendar-dogadjaja/sjaj-2026">More details</a><span>Tickets available</span></main>'
        self.assertEqual(find_ticket_link(BeautifulSoup(html, "html.parser"), {}, URL), "")
        self.assertEqual(safe_ticket_url("https://tickets.rs/", URL), "")
        self.assertEqual(safe_ticket_url("http://tickets.rs/event/test", URL), "")

    def test_dedupe_by_event_date(self):
        events = parse_jsonld_events(PAGE, URL)
        self.assertEqual(select(events + events, {}, NOW), events)
        self.assertEqual(select(events, {events[0].key: {}}, NOW), [])

    def test_two_source_aliases_same_show_date_are_not_published_twice(self):
        from afisha_bot import same_real_event
        from dataclasses import replace
        original = Event(
            "https://www.runbgd.com/whats-on/jelena-radanovic-novi-show-druzina-ljubavi-2026-11-17",
            "Jelena Radanovic novi show Druzina ljubavi", "Белград", "Dorćol Platz",
            datetime(2026, 11, 17, tzinfo=NOW.tzinfo),
            description="Live concert by Jelena Radanovic.",
        )
        revised = replace(
            original,
            url="https://www.runbgd.com/whats-on/jelena-radanovic-novi-show-duzna-u-ljubavi-2026-11-17",
            title="Jelena Radanovic novi show Duzna u ljubavi",
        )
        previous = {"url": original.url, "event_start": original.start.isoformat(),
                    "city": original.city, "venue": original.venue}
        self.assertTrue(same_real_event(revised, previous))
        self.assertEqual(select([revised], {original.key: previous}, NOW), [])
        self.assertEqual(len(select([original, revised], {}, NOW)), 1)

    def test_same_artist_can_have_different_real_events(self):
        from afisha_bot import same_real_event
        from dataclasses import replace
        e = Event(
            "https://www.runbgd.com/whats-on/jelena-radanovic-novi-show-druzina-ljubavi-2026-11-17",
            "Jelena Radanovic", "Белград", "Dorćol Platz",
            datetime(2026, 11, 17, tzinfo=NOW.tzinfo),
        )
        history = {"url": e.url, "event_start": e.start.isoformat(),
                   "city": e.city, "venue": e.venue}
        self.assertFalse(same_real_event(
            replace(e, url="https://www.runbgd.com/whats-on/jelena-radanovic-novi-show-drugi-koncert-2026-11-17"), history
        ))
        self.assertFalse(same_real_event(
            replace(e, start=datetime(2026, 11, 18, tzinfo=NOW.tzinfo),
                    url="https://www.runbgd.com/whats-on/jelena-radanovic-novi-show-duzna-u-ljubavi-2026-11-18"), history
        ))
        self.assertFalse(same_real_event(
            replace(e, venue="Sava Centar",
                    url="https://www.runbgd.com/whats-on/jelena-radanovic-novi-show-duzna-u-ljubavi-2026-11-17"), history
        ))
        self.assertFalse(same_real_event(
            replace(e, url="https://www.runbgd.com/whats-on/jelena-radanovic-koncert-2-2026-11-17"), history
        ))


    def test_major_ballet_with_long_lead_time_is_not_filtered(self):
        from afisha_bot import interest_score
        item = Event(
            url="https://savacentar.rs/dogadjaji/krcko-orascic/",
            title="Krcko Oraščić", city="Белград",
            venue="Сава Центар, Синий зал (Plava dvorana)",
            start=datetime(2026, 12, 20, 20, tzinfo=NOW.tzinfo),
            category="Ballet",
            description="Два показа балета Чайковского, в 15:00 и 20:00. Новогодний балет для семьи.",
            price="от 2 500 дин.", image="https://savacentar.rs/media/krcko.png",
            ticket_url="https://tickets.rs/tour/the_nutcracker_2818",
        )
        self.assertTrue(event_in_window(item, NOW))
        self.assertGreater(interest_score(item, NOW), 100)

    def test_unsafe_event_url(self):
        self.assertFalse(safe_source_url("https://evil.test/event"))
        self.assertFalse(safe_source_url("http://novisad.travel/event"))

    def test_missing_photo_never_sends_plain_text_or_link_preview(self):
        session = Mock()
        self.assertFalse(publish(session, "private-test", "@afisha", "Sample", URL))
        session.post.assert_not_called()

    def test_official_poster_uses_send_photo_and_russian_caption(self):
        response = Mock(ok=True)
        response.json.return_value = {"ok": True, "result": {"message_id": 1, "photo": [{"file_id": "p"}]}}
        session = Mock()
        session.post.return_value = response
        poster = "https://novisad.travel/wp-content/uploads/2019/05/To-Be-Punk-festival-2026_1.jpeg"
        self.assertTrue(publish(session, "private-test", "@afisha",
                                "<b>Панк-фестиваль</b>", URL, poster))
        payload = session.post.call_args.kwargs["json"]
        self.assertTrue(session.post.call_args.args[0].endswith("/sendPhoto"))
        self.assertEqual(payload["photo"], poster)
        self.assertIn("Панк-фестиваль", payload["caption"])
        self.assertNotIn("link_preview_options", payload)

    def test_untrusted_poster_never_publishes_plain_text(self):
        session = Mock()
        self.assertFalse(publish(session, "private-test", "@afisha", "Sample",
                                 URL, "https://example.com/poster.jpg"))
        session.post.assert_not_called()
        session.get.assert_not_called()

    def test_tourism_event_cover_extracted_without_jsonld_image(self):
        from afisha_bot import official_event_poster
        from bs4 import BeautifulSoup
        image = "https://novisad.travel/wp-content/uploads/2019/10/Pozorisni-festival-%E2%80%9EUpad.jpg"
        markup = (
            '<div class="tribe-events-event-image"><img src="' + image + '"></div>'
            '<meta property="og:image" content="https://novisad.travel/logo.jpg">'
        )
        soup = BeautifulSoup(markup, "html.parser")
        self.assertEqual(official_event_poster(soup, {}, URL), image)
        event_markup = PAGE.replace(
            '"image":"https://novisad.travel/example.jpg"',
            '"image":""'
        ).replace(
            "</body>", '<div class="tribe-events-event-image"><img src="' + image + '"></div></body>'
        )
        self.assertEqual(parse_jsonld_events(event_markup, URL)[0].image, image)

    def test_telegram_rejected_image_url_downloads_and_uploads_jpeg(self):
        response = Mock(ok=False, status_code=400)
        image_bytes = b"\xff\xd8\xff" + b"x" * 2200
        downloaded = Mock(content=image_bytes)
        uploaded = Mock(ok=True)
        uploaded.json.return_value = {"ok": True, "result": {"message_id": 1, "photo": [{"file_id": "p"}]}}
        session = Mock()
        session.post.side_effect = [response, uploaded]
        session.get.return_value = downloaded
        poster = "https://novisad.travel/wp-content/uploads/2019/10/upad.jpg"
        self.assertTrue(publish(session, "private-test", "@afisha", "Русская афиша", URL, poster))
        self.assertEqual(session.post.call_count, 2)
        upload = session.post.call_args.kwargs
        self.assertIn("files", upload)
        self.assertEqual(upload["files"]["photo"][1], image_bytes)

    def test_failed_photo_never_falls_back_to_foreign_preview(self):
        photo_error = Mock(ok=False, status_code=400)
        session = Mock()
        session.post.return_value = photo_error
        session.get.side_effect = requests.RequestException("image unavailable")
        poster = "https://novisad.travel/wp-content/uploads/2019/10/upad.jpg"
        self.assertFalse(publish(session, "private-test", "@afisha", "Афиша", URL, poster))
        session.post.assert_called_once()
        self.assertTrue(session.post.call_args.args[0].endswith("sendPhoto"))

    def test_photo_path_rejects_html_and_unofficial_urls(self):
        from afisha_bot import _official_poster
        self.assertFalse(_official_poster("https://novisad.travel/event/upad"))
        self.assertFalse(_official_poster("https://evil.test/upad.jpg"))

    def test_sava_centar_blue_hall_normalized_in_venue_and_description(self):
        from dataclasses import replace
        e = parse_jsonld_events(PAGE, URL)[0]
        e = replace(e, venue="Sava Centar - Plava dvorana")
        card = format_event(
            e,
            "Концертный цикл Magla bend",
            "С 26 ноября в Сава Центре, Плавая зала, будут проходить концерты.",
        )
        self.assertIn("Место проведения:</b> Сава Центар, Синий зал (Plava dvorana)", card)
        self.assertIn("в Синем зале «Сава Центра»", card)
        self.assertNotIn("Плавая зала", card)

    def test_other_similarly_named_venues_not_overwritten(self):
        from afisha_bot import normalize_sava_hall
        self.assertEqual(normalize_sava_hall("Plava dvorana, Novi Sad"),
                         "Plava dvorana, Novi Sad")
        self.assertEqual(normalize_sava_hall("Sava Centar - Congress Hall"),
                         "Sava Centar - Congress Hall")



if __name__ == "__main__":
    unittest.main()
