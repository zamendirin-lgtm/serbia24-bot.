"""Regression tests for editorial checks. No network, keys or delivery."""
import unittest
from datetime import datetime

from s24_news_review import normalize_grouped_numbers, review_news


NOW = datetime(2026, 12, 28, 17, 0)
SOURCE = (
    "Crveni krst Srbije saopštio je da u utorak, 29. decembra, počinje isplata "
    "pomoći za domaćinstva u Bariču. Domaćinstva će dobiti po 242.840 dinara."
)
TITLE = "29 декабря в Бариче начнут выплачивать помощь пострадавшим от взрыва"
COPY = "Красный Крест Сербии сообщил, что 29 декабря начнутся выплаты. Семьи получат по 242 840 динаров."


class NewsReviewTest(unittest.TestCase):
    def reasons(self, text, source=SOURCE, title="Жителям Сербии выплатят помощь", now=NOW):
        return review_news(title, text, source, now=now)

    def test_baric_corrected(self):
        self.assertEqual([], self.reasons(COPY, title=TITLE))
        self.assertEqual([], self.reasons([COPY, "О решении сообщили в Белграде."], title=TITLE))

    def test_baric_errors(self):
        for typo in ("Починается выплата помощи", "пострадавшим в взрыве",
                     "двомесячной трате", "номер почтовой указы"):
            with self.subTest(typo=typo):
                self.assertTrue(self.reasons(COPY, title=typo))
        for mixed in ("Моštанице", "Миroljub", "Bрачар", "Бeлград"):
            with self.subTest(mixed=mixed):
                self.assertTrue(self.reasons(f"Новость из {mixed}."))

    def test_intact_brands_names_and_place_names(self):
        self.assertEqual([], self.reasons(
            "Air Serbia, A1, eUprava и IT-компании представят сервис в Нови-Саде. "
            "О проекте сообщили Željko Marković и Miroljub Jovanović в MTS Dvorana."
        ))

    def test_truncation_and_placeholders(self):
        for text in ("Об этом сообщает…", "Сообщается, что", "В Сербии [уточнить дату].",
                     "Открыт пере�од.", "Билеты купили и\nВ Остове открыли трассу."):
            with self.subTest(text=text):
                self.assertTrue(self.reasons(text))
        self.assertEqual([], self.reasons("«Мы думаем… но нужно время», — заявил мэр."))

    def test_shifted_announcement_date_even_when_already_past(self):
        for source in (SOURCE, "Isplata počinje u utorak, 29. decembra."):
            with self.subTest(source=source):
                reasons = self.reasons("29 декабря Красный Крест Сербии объявил о выплатах.",
                                       source, now=datetime(2026, 12, 30))
                self.assertTrue(any("выплат" in s for s in reasons))
        self.assertEqual([], self.reasons("29 декабря начнутся выплаты, сообщил Красный Крест Сербии."))
        self.assertEqual([], self.reasons("Начало выплат назначили на 29 декабря."))

    def test_future_past_tense(self):
        self.assertTrue(self.reasons("29 декабря власти начали выплаты."))
        self.assertTrue(self.reasons("29 декабря началась выплата помощи."))
        self.assertTrue(self.reasons("29 декабря выплаты завершились."))
        self.assertTrue(self.reasons("1 января открыли вокзал.", "1. januara"))
        self.assertTrue(self.reasons("Завтра в городе открыли вокзал.", "Sutra"))
        self.assertEqual([], self.reasons("29 декабря 2025 года открыли вокзал.", "29.12.2025."))
        self.assertEqual([], self.reasons("29 декабря выплатят деньги тем, кто пострадал."))
        self.assertEqual([], self.reasons("На 29 декабря назначили выплаты."))

    def test_dates_must_share_day_month_and_year(self):
        source = "Rokovi su 28. decembra 2026. i 29. januara 2027."
        self.assertTrue(self.reasons("Срок истечёт 29 декабря.", source))
        self.assertTrue(self.reasons("Срок истечёт 29 января 2026 года.", source))
        self.assertTrue(self.reasons("Срок истечёт 29.01.2026.", source))
        self.assertTrue(self.reasons("Срок истечёт 31 ноября.", "31. novembra"))
        self.assertEqual([], self.reasons("Срок истечёт 29 января 2027 года.", source))

    def test_months_and_numeric_dates(self):
        for source in ("29. децембра", "29. decembra 2026.", "29.12.2026.", "2026-12-29", "sutra"):
            with self.subTest(source=source):
                self.assertEqual([], self.reasons("29 декабря начнутся выплаты.", source))

    def test_money_matches_exact_value_and_currency(self):
        for value in ("242 480 динаров", "242 840 евро", "242,84 динара", "242 млн динаров"):
            with self.subTest(value=value):
                self.assertTrue(self.reasons(f"Выплата составит {value}."))
        self.assertTrue(self.reasons("Доход составит 250 евро.", "250 ljudi."))

    def test_legitimate_money_formats(self):
        cases = (
            ("242.840,50 dinara", "242 840,50 RSD"),
            ("242840 RSD", "242 840 динаров"),
            ("242 840 динара", "242 840 динаров"),
            ("2,5 miliona evra", "2 500 000 евро"),
            ("2.180.000.000 RSD", "2,18 млрд динаров"),
            ("400–500 miliona evra", "400‑500 млн евро"),
            ("2,5 милиона евра", "2,5 млн €"),
            ("350 hiljada dinara", "350 тысяч динаров"),
            ("€250", "250 евро"),
        )
        for source, value in cases:
            with self.subTest(source=source):
                self.assertEqual([], self.reasons(f"Сумма составила {value}.", source))

    def test_normalization_does_not_merge_dates(self):
        self.assertEqual("29.12.2026. 242840,50 dinara 2,5",
                         normalize_grouped_numbers("29.12.2026. 242.840,50 dinara 2,5"))

    def test_reasons_are_deduplicated_and_do_not_echo_input(self):
        reasons = self.reasons("30 декабря. 30 декабря в Моštанице. Миroljub.")
        self.assertEqual(2, len(reasons))
        self.assertNotIn("Миroljub", str(reasons))
        self.assertTrue(self.reasons(COPY, ""))


class EditorialIntegrationTest(unittest.TestCase):
    def check_editor(self, repaired):
        from unittest.mock import patch
        from test_editor_failover import APPROVED, BODY, TITLE, FACTS, PRIMARY
        import editorial
        failed = {**APPROVED, "title": "Починается приём пациентов в новом центре Нови-Сада"}
        first = editorial.EditedNews(TITLE, tuple(BODY), "groq")
        responses = [failed, APPROVED if repaired else failed]
        with patch.object(editorial, "_groq_json", side_effect=responses) as call:
            def run():
                return editorial._review("Novi centar", FACTS, first,
                                         api_key="mock", model=PRIMARY, gemini=False)
            if repaired:
                self.assertEqual(run().title, TITLE)
            else:
                with self.assertRaises(editorial.EditorialError):
                    run()
            self.assertEqual(call.call_count, 2)
            self.assertTrue(call.call_args.kwargs["correction"])
            self.assertIn("mandatory_correction", call.call_args.args[0]["messages"][1]["content"])

    def test_reviewer_repairs_literal_translation(self):
        self.check_editor(True)

    def test_reviewer_rejects_second_failure(self):
        self.check_editor(False)


if __name__ == "__main__":
    unittest.main()
