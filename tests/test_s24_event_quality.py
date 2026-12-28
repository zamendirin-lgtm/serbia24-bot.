"""Afisha copy must agree with verified times, including emergency translations."""
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import afisha_editor as editor


DAY = "Воскресным вечером 7 февраля в МТС Дворане зрители смогут погрузиться в интерактивную постановку «Байка над байками», где на сцене разыгрываются вопросы о правде и лжи."
WEDDING = "После трёх аншлаговых залов в Суботице, Нови-Саде и Белграде в зал МТС приезжает «Черногорская свадьба – когда все смешивают пальцы...»!"
FOOTER = " 26 мар пт Белград МТС Театральное представление 20:00"


def sample(hour=12):
    return SimpleNamespace(title="Bajka nad bajkama", description="Predstava za decu.",
                           category="Theatre", city="Белград", venue="MTS Dvorana",
                           url="https://mtsdvorana.rs/dogadjaj/bajka",
                           start=datetime(2027, 2, 7, hour, tzinfo=editor.TZ))


def edit(event, title, summary):
    return editor._validate(dict(publish=True, interest_score=85, title_ru=title,
                                 summary_ru=summary), event, "offline")


class EventCopyTests(unittest.TestCase):
    def test_use_belgrade_date_and_time_together(self):
        event = sample()
        event.start = datetime(2027, 2, 6, 23, 30, tzinfo=timezone.utc)
        facts = editor._facts(event)
        self.assertEqual(facts["event_start_date"], "2027-02-07")
        self.assertEqual(facts["event_start_time"], "00:30")

    def test_no_evening_for_noon_show(self):
        event = sample()
        event.end = event.start.replace(hour=13)
        self.assertEqual(editor._facts(event)["event_start_time"], "12:00")
        text = edit(event, "Байка над байками", DAY).summary_ru
        self.assertTrue(text.startswith("В МТС Дворане зрители смогут"))
        self.assertEqual(event.start.hour, 12)
        self.assertIsNone(editor._facts(sample(0))["event_start_time"])

    def test_preserve_evening_performance_and_story_time(self):
        evening = DAY.replace("7 февраля ", "")
        self.assertEqual(edit(sample(20), "Байка над байками", evening).summary_ru, evening)
        plot = "Воскресным вечером герои сказки отправятся в путешествие. Им придётся раскрыть тайну."
        self.assertEqual(edit(sample(), "Байка над байками", plot).summary_ru, plot)

    def test_remove_footer_and_repair_idiom_only_for_matching_production(self):
        event = sample(20)
        event.title = "CRNOGORSKA SVADBA"
        event.start = event.start.replace(month=3, day=26)
        edited = edit(event, "ЧЕРНОГОРИЯ СВАДЬБА", WEDDING + FOOTER)
        self.assertEqual(edited.title_ru, "Черногорская свадьба")
        self.assertIn("когда все вмешиваются", edited.summary_ru)
        self.assertNotIn("аншлаговых залов", edited.summary_ru)
        self.assertNotIn("20:00", edited.summary_ru)
        self.assertEqual(edit(sample(), "Игры для детей", WEDDING).summary_ru, WEDDING)

    def test_preserve_original_names(self):
        text = "Тияна Богићевич исполнит известные песни. В программе также заявлен дуэт."
        result = edit(sample(20), "Концерт Желько Самарджића", text)
        self.assertEqual(result.title_ru, "Концерт Желько Самарджича")
        self.assertIn("Богичевич", result.summary_ru)
        original = "Названия в оригинале — «Богићевић», «Самарџић» и «Željko Samardžić». Музыканты выступят вместе."
        self.assertEqual(edit(sample(), "Концерт в Белграде", original).summary_ru, original)

    def test_new_timing_context_cannot_justify_new_numbers(self):
        with self.assertRaises(editor.EditRejected):
            edit(sample(19), "Зимний концерт", "Оркестр исполнит 19 произведений. Слушатели услышат джазовые мелодии.")
        with self.assertRaises(editor.EditRejected):
            edit(sample(), "Зимний концерт", "Концерт." + FOOTER)

    def test_translation_only_uses_same_cleanup(self):
        event = sample(20)
        event.title = "Crnogorska svadba"
        event.description = "Crnogorska svadba nakon nastupa u Subotici, Novom Sadu i Beogradu stiže u MTS Dvoranu."
        responses = [Mock(), Mock()]
        responses[0].json.return_value = ["ЧЕРНОГОРИЯ СВАДЬБА"]
        responses[1].json.return_value = [WEDDING + FOOTER]
        with patch.dict(os.environ, {"AFISHA_EDITOR_FALLBACK": "1"}, clear=True), \
                patch("afisha_bot.interest_score", return_value=90), \
                patch("afisha_editor.requests.get", side_effect=responses), \
                patch.dict(editor.EDITOR_COUNTS, {}, clear=True):
            result = editor.edit_event(event)
        self.assertEqual(result.title_ru, "Черногорская свадьба")
        self.assertNotIn("пальцы", result.summary_ru)
        self.assertNotIn("20:00", result.summary_ru)


if __name__ == "__main__":
    unittest.main()
