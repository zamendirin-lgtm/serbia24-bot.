"""Offline ranking and source checks. No publisher or Telegram requests."""
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from bot import (
    Article, MIN_INTEREST_SCORE, is_price_story, major_national_story, news_fresh_enough,
    news_interest_score, normalized_title, rank_news, relevant, translate_article,
)


class ResidentNewsTests(unittest.TestCase):
    now = datetime(2026, 12, 28, 8, tzinfo=timezone.utc)

    def story(self, title, summary="", hours=0, path="/vesti/test"):
        return Article("RTS", title, "https://www.rts.rs" + path, summary,
                       self.now.timestamp() - 3600 * hours)

    def test_permits_are_important_in_both_scripts(self):
        latin = "U Srbiji se menjaju uslovi za produženje privremenog boravka"
        cyrillic = "У Србији се мењају услови за продужење привременог боравка"
        self.assertEqual(normalized_title(latin), normalized_title(cyrillic))
        for title in (latin, cyrillic, "МУП Србије уводи нове термине за странце",
                      "Novi uslovi za jedinstvenu dozvolu u Srbiji"):
            with self.subTest(title=title):
                item = self.story(title)
                self.assertTrue(relevant(item))
                self.assertGreaterEqual(news_interest_score(item, self.now), 14)

    def test_districts_transit_and_household_deadlines(self):
        for title in (
            "На Звездари сутра без воде неколико улица",
            "Промена реда вожње у Петроварадину",
            "Izmena trase linije 27 na Karaburmi",
            "RFZO menja postupak izdavanja zdravstvenih kartica",
            "Infostan produžio rok za prijavu",
            "Na portalu eUprava počinje upis u vrtiće",
            "U Srbiji se uvode nove takse za vozače",
            "Од 1. јануара нове цене путарине у Србији",
        ):
            with self.subTest(title=title):
                item = self.story(title)
                self.assertTrue(relevant(item))
                self.assertGreaterEqual(news_interest_score(item, self.now), 12)

    def test_require_serbian_link_and_do_not_promote_speculation(self):
        title = "Novi uslovi za privremeni boravak"
        self.assertFalse(relevant(self.story(title)))
        self.assertTrue(relevant(self.story(title, "MUP Srbije potvrdio je rokove.")))
        self.assertFalse(relevant(self.story(title + " u Nemačkoj", "Poređenje sa Srbijom.")))
        rumor = self.story("U Srbiji se možda menjaju uslovi za privremeni boravak")
        self.assertLess(news_interest_score(rumor, self.now), 12)

    def test_overnight_permit_changes_but_not_old_disruptions(self):
        title = "U Srbiji se menjaju uslovi za privremeni boravak"
        self.assertTrue(news_fresh_enough(self.story(title, hours=11), self.now))
        self.assertFalse(news_fresh_enough(self.story(title, hours=19), self.now))
        self.assertFalse(news_fresh_enough(
            self.story("Na Zvezdari više ulica bez vode", hours=11), self.now))

    def test_food_prices_are_not_confused_with_a_city_center(self):
        self.assertTrue(is_price_story(self.story("Нове цене хране у Србији")))
        self.assertFalse(is_price_story(self.story("Centar za distribuciju hrane u Nišu")))

    def test_confirmed_change_outranks_cost_speculation(self):
        real = self.story("Infostan produžio rok za prijavu")
        guess = self.story("Moguće poskupljenje struje u Srbiji za 500 dinara")
        self.assertEqual(rank_news([guess, real], self.now)[0], real)

    def test_sponsorship_and_promo_codes_cannot_buy_a_high_rank(self):
        title = "Snižene cene goriva u Srbiji za 10 dinara"
        for item in (
            self.story("(PROMO) " + title),
            self.story(title, "Sponzorisani sadržaj. Pročitajte detalje."),
            self.story(title, "Попуст уз промо код до понедељка."),
            self.story(title, path="/promo/jeftinije"),
            self.story("Nećete verovati koliko košta grejanje u Srbiji"),
        ):
            with self.subTest(item=item):
                self.assertFalse(relevant(item))
                self.assertLess(news_interest_score(item, self.now), MIN_INTEREST_SCORE)
        self.assertTrue(relevant(self.story("U Srbiji se menja zakon o reklamama")))

    @patch("bot.requests.get")
    @patch("bot.extract_article_paragraphs")
    def test_article_disclosure_cannot_fall_back_to_rss(self, extract, get):
        get.return_value.headers = {"Content-Type": "text/html"}
        get.return_value.content = b"<article></article>"
        extract.return_value = ["Sponzorisani tekst", "Detalji ponude."]
        translator = Mock()
        with self.assertRaisesRegex(RuntimeError, "Рекламный материал"):
            translate_article(self.story("Cene goriva u Srbiji"), translator)
        translator.translate.assert_not_called()

    def test_caretaker_appointment_and_prediction_do_not_beat_resident_news(self):
        change = self.story("Novi uslovi za privremeni boravak u Srbiji")
        election = self.story("Izabrana nova vlada Srbije")
        for title in (
            "Vlada Srbije u tehničkom mandatu imenovala novog direktora",
            "Političar izrazio nadu da će vlada biti formirana u januaru",
            "Nova vlast u Srbiji kritikovana zbog izjava",
        ):
            other = self.story(title)
            self.assertFalse(major_national_story(other))
            self.assertEqual(rank_news([other, change, election], self.now),
                             [election, change, other])
