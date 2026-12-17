"""Regression checks for Afisha availability, transparent diagnostics and genres."""
import os
import unittest
from datetime import datetime
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from afisha_bot import Event, event_topic, record_early_afisha_status
import afisha_editor


NOW = datetime(2026, 12, 17, 12, 0, tzinfo=ZoneInfo("Europe/Belgrade"))


def event(title, category="Concert", description=None, venue="MTS Dvorana"):
    return Event(
        url="https://mtsdvorana.rs/dogadjaj/januarski-koncert",
        title=title,
        city="Белград", venue=venue,
        start=datetime(2027, 1, 16, 19, tzinfo=NOW.tzinfo),
        category=category,
        description=description or (
            "Grupa muzičara nastupa sa posebnim koncertnim programom "
            "koji uključuje poznate melodije, nekoliko solista i "
            "orkestarske aranžmane za ljubitelje savremene muzike."
        ),
        image="https://mtsdvorana.rs/2027/1/event.jpg",
    )


class EditorReliabilityTests(unittest.TestCase):
    def setUp(self):
        afisha_editor.EDITOR_COUNTS.clear()

    def test_second_translation_endpoint_when_first_returns_error(self):
        resp = Mock()
        resp.raise_for_status.return_value = None
        title = Mock()
        title.json.return_value = [[["Большой январский концерт", "Veliki januarski koncert"]]]
        desc = Mock()
        desc.json.return_value = [[[
            "Музыканты исполнят концертные номера в сопровождении оркестра. "
            "В программе заявлены несколько исполнителей и известные песни.",
            "Grupa muzičara nastupa"
        ]]]
        with patch.dict(os.environ, {"AFISHA_EDITOR_FALLBACK": "1"}, clear=True):
            with patch("afisha_editor.requests.get",
                       side_effect=[OSError("translate first unavailable"), title,
                                    OSError("translate first unavailable"), desc]) as tr:
                # requests.RequestException is what the actual network client raises
                tr.side_effect = [
                    __import__("requests").RequestException("first"),
                    title,
                    __import__("requests").RequestException("first"),
                    desc,
                ]
                result = afisha_editor.edit_event(event("Veliki januarski koncert"))
        self.assertIsNotNone(result)
        self.assertEqual(result.provider, "translation-only")
        self.assertEqual(afisha_editor.editor_diagnostics()["translated_fallback_approved"], 1)

    def test_explicit_rejection_is_not_overridden(self):
        with patch.dict(os.environ, {
            "GROQ_API_KEY": "dummy", "AFISHA_EDITOR_FALLBACK": "1",
        }, clear=True):
            with patch("afisha_editor._groq",
                       side_effect=afisha_editor.EditRejected("uninteresting")):
                with patch("afisha_editor._translation_only_fallback") as fallback:
                    self.assertIsNone(afisha_editor.edit_event(event("Koncert")))
                    fallback.assert_not_called()
        self.assertEqual(afisha_editor.editor_diagnostics()["groq_editorial_rejected"], 1)

    def test_provider_failure_counters_without_keys(self):
        with patch.dict(os.environ, {
            "GROQ_API_KEY": "dummy", "GEMINI_API_KEY": "dummy",
            "AFISHA_EDITOR_FALLBACK": "1",
        }, clear=True):
            with patch("afisha_editor._groq", side_effect=RuntimeError("provider")):
                with patch("afisha_editor._gemini", side_effect=RuntimeError("provider")):
                    with patch("afisha_editor._translation_only_fallback", return_value=None):
                        self.assertIsNone(afisha_editor.edit_event(event("Koncert")))
        data = afisha_editor.editor_diagnostics()
        self.assertEqual(data["groq_unavailable"], 1)
        self.assertEqual(data["gemini_unavailable"], 1)
        self.assertEqual(data["no_translation_fallback"], 1)

    def test_circuit_breaker_avoids_repeated_api_timeout(self):
        with patch.dict(os.environ, {
            "GROQ_API_KEY": "dummy", "GEMINI_API_KEY": "dummy",
            "AFISHA_EDITOR_FALLBACK": "1",
        }, clear=True):
            with patch("afisha_editor._groq", side_effect=RuntimeError("timeout")) as groq:
                with patch("afisha_editor._gemini", side_effect=RuntimeError("timeout")) as gemini:
                    with patch("afisha_editor._translation_only_fallback", return_value=None):
                        for _ in range(5):
                            self.assertIsNone(afisha_editor.edit_event(event("Koncert")))
        self.assertEqual(groq.call_count, 2)
        self.assertEqual(gemini.call_count, 2)
        self.assertGreaterEqual(afisha_editor.editor_diagnostics()["groq_circuit_open"], 1)

    def test_category_detection_for_serbian_show_and_singer(self):
        self.assertEqual(event_topic(event(
            "Alisa u zemlji čuda", category="Predstave",
            description="Scenska predstava za publiku svih generacija."
        )), "theatre")
        self.assertEqual(event_topic(event(
            "Magla bend", category="Theatre",
            description="Bend izvodi svoje popularne numere."
        )), "concert")
        self.assertEqual(event_topic(event(
            "Божићни вашар", category="Other",
            description="Praznična ponuda rukotvorina, zanatskih proizvoda i hrane."
        )), "fair")

    def test_skipped_run_has_explicit_status(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as d:
            with patch("afisha_bot.Path", side_effect=lambda path: Path(d) / path):
                record_early_afisha_status(NOW, "quiet_hours")
                path = Path(d) / "reports/afisha_health.json"
                data = json.loads(path.read_text())
        self.assertEqual(data["outcome"], "quiet_hours")
        self.assertIsNone(data["candidate_count"])


if __name__ == "__main__":
    unittest.main()
