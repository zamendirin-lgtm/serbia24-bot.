"""Official Sava Centar cultural shows and holiday ballets."""
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import MagicMock, Mock

import requests

from sava_events import TICKET_VENUE, _fetch_listings, ticket_listings, event_links, parse_detail, collect_sava_events
from afisha_bot import event_in_window, interest_score, select, event_topic

NOW = datetime(2026, 11, 16, tzinfo=ZoneInfo("Europe/Belgrade"))
SRC = "https://savacentar.rs/dogadjaji/krcko-orascic/"
HTML = """
<html><head><meta property="og:image"
 content="https://savacentar.rs/wp-content/uploads/2026/09/krcko-orascic-poster.png"></head>
<body><main>
<h1>Krcko Oraščić</h1><h2>20.12.2026. 20:00</h2>
<p>Postoje umetnička dela bez kojih je teško zamisliti prazničnu sezonu.</p>
<p>Krcko Oraščić Petra Iljiča Čajkovskog jedan je od najvoljenijih baleta
na svetu, simbol zimske čarolije i porodičnih tradicija. Balet izvode umetnici.</p>
<a href="https://tickets.rs/event/the_nutcracker_27347">Kupite</a>
</main></body></html>
"""


class SavaCentarTests(unittest.TestCase):
    def test_live_tickets_are_matched_by_direct_path_venue_and_date(self):
        now = datetime(2026, 12, 28, tzinfo=NOW.tzinfo)
        source = "https://savacentar.rs/dogadjaji/rade-serbedzija/"
        ticket = "rade_serbedzija_30221"
        page = (HTML.replace("Krcko Oraščić", "Rade Šerbedžija")
                .replace("20.12.2026. 20:00", "26.02.2027.")
                .replace("the_nutcracker_27347", ticket))
        row = ('<a href="/event/rade_serbedzija_30221"><b>26 February 2027</b> '
               '20:30 Rade Šerbedžija Sava Centar Ulaznice od 2.600,00 RSD keyboard_arrow_right</a>')
        item = parse_detail(page, source, now, ticket_listings(row))
        self.assertEqual(item.start.strftime("%H:%M"), "20:30")
        self.assertEqual(item.price, "от 2 600 дин.")
        for wrong in (
            row.replace("26 February", "25 February"), row.replace("30221", "30222"),
            row.replace("Sava Centar", "Druga dvorana"),
            row.replace("Sava Centar", "Sava Centar - predvorje Plave dvorane"),
            row.replace("/event/", "https://tickets.rs.example.com/event/"),
            row.replace("/event/", "/tour/"), f'<div hidden>{row}</div>',
            row + row.replace("20:30", "20:45"), row + row.replace("2.600", "2.900"),
        ):
            with self.subTest(wrong=wrong):
                item = parse_detail(page, source, now, ticket_listings(wrong))
                self.assertEqual(item.start.hour, 0)
                self.assertEqual(item.price, "не указана")
        changed = parse_detail(page.replace("26.02.2027.", "26.02.2027. 19:00"),
                               source, now, ticket_listings(row))
        self.assertEqual(changed.start.hour, 19)
        self.assertEqual(changed.price, "не указана")

    def test_title_first_listings_and_serbian_dates(self):
        markup = """
        <a href="https://tickets.rs/event/the_night_of_musicals_30242">The Night of Musicals
        20 April 2027 20:00&nbsp; Sava Centar - Plava dvorana&nbsp; od&nbsp; 4.100,00</a>
        <a href="/event/humanitarni_koncert_u_cast_sabana_saulica_30458">17. februar 2027.
        20:00 Koncert Sava Centar - Plava dvorana Ulaznice od 2.500,00 RSD</a>
        """
        self.assertEqual(sorted((t.date().isoformat(), p) for t, p in ticket_listings(markup).values()),
                         [("2027-02-17", 2500), ("2027-04-20", 4100)])

    def test_never_take_cart_totals_or_another_shows_price(self):
        for text in ("Total price: 0,00 RSD", "Total price: 5.000,00 RSD",
                     "od 40 EUR", "od 0,00 RSD", "od 400,25 RSD", ""):
            markup = (f'<a href="/event/example_25">19 January 2027 20:00 Show Sava Centar {text}</a>'
                      '<span>Ulaznice od 1.000,00 RSD</span>')
            self.assertFalse(any(price for _, price in ticket_listings(markup).values()))

    def test_verified_january_show_does_not_take_other_tickets_tariff(self):
        now = datetime(2026, 12, 28, tzinfo=NOW.tzinfo)
        source = "https://savacentar.rs/dogadjaji/zeljko-samardzic/"
        page = (HTML.replace("Krcko Oraščić", "Željko Samardžić")
                .replace("20.12.2026. 20:00", "29.01.2027.")
                .replace("the_nutcracker_27347", "zeljko_samardzic_26455"))
        listings = ticket_listings(
            '<a href="/event/zeljko_samardzic_26455">29 January 2027 20:00 Željko '
            'Sava centar - Plava dvorana Ulaznice od 2.900,00 RSD</a>'
            '<a href="/event/zeljko_samardzic_28753">29 January 2027 18:00 Željko '
            'Sava centar - Plava dvorana Ulaznice od 1.800,00 RSD</a>')
        self.assertEqual(parse_detail(page, source, now, listings).price, "от 2 900 дин.")
        wrong = parse_detail(page.replace("26455", "28753"), source, now, listings)
        self.assertEqual(wrong.price, "не указана")
        self.assertEqual(wrong.start.hour, 0)

    def test_ticket_robots_limits_and_failure_are_nonfatal(self):
        def reply(text, status=200):
            response = MagicMock(status_code=status)
            response.__enter__.return_value = response
            response.iter_content.return_value = [text.encode()]
            return response

        for robot in (reply("User-agent: *\nDisallow: /venue/"), reply("", 503),
                      reply("", 302), requests.Timeout()):
            session = Mock()
            session.get.side_effect = [robot]
            self.assertEqual(_fetch_listings(session, "Serbia24Afisha"), {})
            self.assertEqual(session.get.call_count, 1)
        for response in (requests.Timeout(), reply("", 302), reply("a" * 3_000_001)):
            session = Mock()
            session.get.side_effect = [reply("User-agent: *\nAllow: /"), response]
            self.assertEqual(_fetch_listings(session, "Serbia24Afisha"), {})
            self.assertEqual(session.get.call_count, 2)
            self.assertEqual(session.get.call_args.args, (TICKET_VENUE,))
            self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
            self.assertIn("timeout", session.get.call_args.kwargs)

    def test_both_verified_shows_keep_explicit_changes(self):
        now = datetime(2026, 12, 28, tzinfo=NOW.tzinfo)
        for day, suffix, ticket in [(29, "", "26455"), (30, "-2", "28753")]:
            source = f"https://savacentar.rs/dogadjaji/zeljko-samardzic{suffix}/"
            date = f"{day}.01.2027."
            page = (HTML.replace("Krcko Oraščić", "Željko Samardžić")
                    .replace("20.12.2026. 20:00", date)
                    .replace("the_nutcracker_27347", f"zeljko_samardzic_{ticket}"))
            self.assertEqual(parse_detail(page, source, now).start.hour, 20)
            self.assertEqual(parse_detail(page.replace(date, date + " 19:00"), source, now).start.hour, 19)
            self.assertEqual(parse_detail(page.replace(ticket, "11111"), source, now).start.hour, 0)

    def test_exact_verified_nutcracker_event(self):
        item = parse_detail(HTML, SRC, NOW)
        self.assertIsNotNone(item)
        self.assertEqual(item.start.strftime("%Y-%m-%d %H:%M"), "2026-12-20 20:00")
        self.assertEqual(item.city, "Белград")
        self.assertIn("Синий зал", item.venue)
        self.assertEqual(item.price, "от 2 500 дин.")
        self.assertIn("15:00 и 20:00", item.description)
        self.assertEqual(item.ticket_url, "https://tickets.rs/tour/the_nutcracker_2818")
        self.assertIn("krcko-orascic-poster.png", item.image)
        self.assertTrue(event_in_window(item, NOW))
        self.assertEqual(event_topic(item), "theatre")
        self.assertGreater(interest_score(item, NOW), 52)
        self.assertEqual(len(select([item], {}, NOW)), 1)

    def test_event_list_link_discovery(self):
        page = """
        <a href="/dogadjaji/krcko-orascic/">Pročitajte više</a>
        <a href="/dogadjaji/sarah-brightman/">Koncert</a>
        <a href="https://evil.example/dogadjaji/advert">Ad</a>
        <a href="/dogadjaji/krcko-orascic/">Repeat</a>
        """
        self.assertEqual(event_links(page), [
            "https://savacentar.rs/dogadjaji/krcko-orascic/",
            "https://savacentar.rs/dogadjaji/sarah-brightman/",
        ])

    def test_no_unverified_ticket_price_or_logo(self):
        concert = HTML.replace("Krcko Oraščić", "Sergej Cetković")
        concert = concert.replace("krcko-orascic-poster.png", "logo.png")
        concert = concert.replace("20.12.2026.", "28.12.2026.")
        event = parse_detail(concert, "https://savacentar.rs/dogadjaji/sergej-cetkovic/", NOW)
        self.assertIsNotNone(event)
        self.assertEqual(event.price, "не указана")
        self.assertEqual(event.image, "")


    def test_real_event_template_long_navigation_before_ballet_description(self):
        long_page = HTML.replace(
            "<main>",
            "<main><div>" + "Pristup i organizacija. " * 85 + "</div>",
        ).replace("<h2>20.12.2026. 20:00</h2>",
                  '<div class="elementor-heading-title">20.12.2026. 20:00</div>')
        event = parse_detail(long_page, SRC, NOW)
        self.assertIsNotNone(event)
        self.assertEqual(event.price, "от 2 500 дин.")


    def test_grouped_same_day_ballet_shows_and_both_times_in_caption(self):
        from dataclasses import replace
        from afisha_bot import Event, format_event, same_real_event
        evening = parse_detail(HTML, SRC, NOW)
        afternoon = replace(
            evening,
            url="https://savacentar.rs/dogadjaji/krcko-orascic-popodne/",
            start=datetime(2026, 12, 20, 15, tzinfo=NOW.tzinfo),
        )
        self.assertTrue(same_real_event(afternoon, {
            "url": evening.url,
            "title": evening.title,
            "event_start": evening.start.isoformat(),
            "venue": evening.venue,
        }))
        self.assertEqual(len(select([afternoon, evening], {}, NOW)), 1)
        card = format_event(afternoon, "Балет «Щелкунчик»", "Классический семейный балет Чайковского.")
        self.assertIn("20.12.2026, в 15:00 и 20:00", card)
        self.assertEqual(card.count(">📷</a>"), 1)

    def test_calendar_does_not_cut_off_big_december_shows(self):
        page = "".join(
            '<a href="/dogadjaji/predstava-' + str(i) + '/">Show</a>'
            for i in range(60)
        )
        links = event_links(page)
        self.assertEqual(len(links), 60)

    def test_missing_or_out_of_range_dates(self):
        self.assertIsNone(parse_detail(HTML.replace("20.12.2026.", "20.12.2025."), SRC, NOW))
        self.assertIsNone(parse_detail(HTML.replace("20.12.2026.", "invalid"), SRC, NOW))

    def test_sports_fixture_rejected_before_selection(self):
        page = HTML.replace("Krcko Oraščić", "Partizan vs Valencia")
        page = page.replace("Postoje umetnička dela", "EuroLeague basketball game")
        page = page.replace("20.12.2026.", "19.12.2026.")
        event = parse_detail(page, "https://savacentar.rs/dogadjaji/partizan-vs-valencia/", NOW)
        if event:
            self.assertEqual(select([event], {}, NOW), [])


if __name__ == "__main__":
    unittest.main()
