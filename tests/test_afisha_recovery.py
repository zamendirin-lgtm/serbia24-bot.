"""Regression coverage for stalled Afisha publication diagnostics and emergency editor."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from afisha_bot import Event
from afisha_editor import EditRejected, edit_event
import scripts.persist_afisha_health as health


def sample_event(description=None):
    return Event(
        "https://mtsdvorana.rs/dogadjaj/veliki-decembarski-koncert",
        "Veliki decembarski koncert", "Белград", "MTS Dvorana",
        datetime(2026, 12, 19, 19, 30, tzinfo=ZoneInfo("Europe/Belgrade")),
        description=description or (
            "Očekuje vas poseban koncert u velikoj sali, na kome izvođači "
            "predstavljaju dobro poznate numere u novim aranžmanima. "
            "Publika će čuti izvedbe najavljenih umetnika sa novim programom."
        ),
        category="Concert",
        image="https://mtsdvorana.rs/posters/koncert.jpg",
    )


class AfishaRecoveryTests(unittest.TestCase):
    def test_translation_only_editor_used_when_no_AI_credentials(self):
        a = Mock()
        a.raise_for_status.return_value = None
        a.json.return_value = ["Большой декабрьский концерт"]
        b = Mock()
        b.raise_for_status.return_value = None
        b.json.return_value = [
            "На сцене прозвучат известные музыкальные композиции в новых "
            "аранжировках. Организаторы анонсируют живое выступление "
            "исполнителей с подготовленной концертной программой."
        ]
        with patch.dict(os.environ, {"AFISHA_EDITOR_FALLBACK": "1"}, clear=True):
            with patch("afisha_editor.requests.get", side_effect=[a, b]) as translator:
                result = edit_event(sample_event())
        self.assertIsNotNone(result)
        self.assertEqual(result.provider, "translation-only")
        self.assertEqual(translator.call_count, 2)

    def test_rejected_AI_article_never_uses_translation_fallback(self):
        with patch.dict(os.environ,
                        {"GROQ_API_KEY": "stub", "AFISHA_EDITOR_FALLBACK": "1"},
                        clear=True):
            with patch("afisha_editor._groq", side_effect=EditRejected("irrelevant")):
                with patch("afisha_editor._translation_only_fallback") as fallback:
                    self.assertIsNone(edit_event(sample_event()))
                    fallback.assert_not_called()

    def test_insufficient_source_never_gets_generated_article(self):
        with patch.dict(os.environ, {"AFISHA_EDITOR_FALLBACK": "1"}, clear=True):
            with patch("afisha_editor.requests.get") as translator:
                self.assertIsNone(edit_event(sample_event("Koncert.")))
                translator.assert_not_called()

    def test_last_run_heartbeat_identifies_stall_without_leaking_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            report = Path(tmp) / "report.json"
            state.write_text(json.dumps({
                "event": {"published_at": "2026-11-24T18:59:34+01:00"},
            }))
            report.write_text(json.dumps({
                "candidate_count": 42, "shortlist_count": 12,
                "outcome": "no_editorial_approval",
                "sources": {"mts_dvorana": {"count": 14, "status": "events"}},
            }))
            env = {
                "AFISHA_STATUS_EVENT": "schedule",
                "AFISHA_STATUS_TESTS": "success",
                "AFISHA_STATUS_DEST": "true",
                "AFISHA_STATUS_PUBLISH": "success",
                "AFISHA_STATUS_EDITOR": "true",
            }
            with patch.object(health, "STATE", state), patch.object(health, "REPORT", report):
                with patch.dict(os.environ, env, clear=True):
                    result = health.current_status(
                        datetime(2026, 11, 28, 18, tzinfo=timezone.utc))
        self.assertEqual(result["reason"], "no_editorial_approval")
        self.assertGreater(result["hours_since_last_post"], 90)
        self.assertEqual(result["source_counts"]["mts_dvorana"]["count"], 14)
        self.assertNotIn("token", json.dumps(result).casefold())


if __name__ == "__main__":
    unittest.main()
