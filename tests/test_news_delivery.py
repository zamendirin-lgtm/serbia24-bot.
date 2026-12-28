"""Offline checks for Telegram photo delivery and the next fresh Actions runner."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import bot
from scripts.persist_history import merge_states


def reply(status, body):
    response = Mock(status_code=status)
    response.json.return_value = body
    return response


def accepted():
    return reply(200, {"ok": True, "result": {
        "message_id": 27,
        "chat": {"username": "testchannel"},
        "photo": [{"file_id": "sample"}],
    }})


def rejected():
    return reply(400, {"ok": False, "error_code": 400, "description": "Bad photo"})


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.start = self.now
        self.token = "dummy-credential-do-not-log"
        self.enterContext(patch.dict(os.environ, {
            "TELEGRAM_CHANNEL": "@testchannel", "TELEGRAM_BOT_TOKEN": self.token,
            "DRY_RUN": "0", "DAILY_LIMIT": "10",
        }))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(bot, "STATE_FILE", Path(folder) / "state.json"))
        outer = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return outer.now.astimezone(tz)

        self.enterContext(patch.object(bot, "datetime", Clock))
        self.enterContext(patch.object(bot, "verify_telegram_bot"))
        self.enterContext(patch.object(bot.requests, "get", side_effect=AssertionError("Unexpected GET")))
        self.post = self.enterContext(patch.object(bot.requests, "post"))
        self.fallback = self.enterContext(patch.object(bot, "branded_fallback_photo", return_value=b"jpeg"))
        self.enterContext(patch.object(bot, "FreeTranslator"))
        self.first = bot.Article("RTS", "Novi most u Beogradu", "https://example.org/news/1", "", self.now.timestamp())
        other = bot.Article("RTS", "Promene cena benzina", "https://example.org/news/2", "", self.now.timestamp())
        self.news = self.enterContext(patch.object(bot, "fetch_news", return_value=[self.first, other]))
        self.translate = self.enterContext(patch.object(bot, "translate_article", return_value=("Открытие моста", "Текст новости.")))
        self.enterContext(patch.object(bot, "news_fresh_enough", return_value=True))
        self.enterContext(patch.object(bot, "relevant", return_value=True))
        self.enterContext(patch.object(bot, "rank_news", side_effect=lambda items, now: items))
        self.enterContext(patch.object(bot, "news_interest_score", return_value=50))
        self.enterContext(patch.object(bot, "fetch_image_fingerprint", return_value="11cc"))
        self.enterContext(patch.object(bot, "article_photo", return_value="https://example.org/new.jpg"))
        self.enterContext(patch.object(bot.time, "sleep"))

    def test_ambiguous_primary_never_attempts_fallback_or_second_story(self):
        responses = [
            bot.requests.Timeout(self.token),
            reply(502, {"ok": False, "description": self.token}),
            reply(408, {"ok": False, "error_code": 408}),
            reply(200, {"ok": True}),
            reply(200, {"ok": True, "result": {"message_id": 12}}),
            reply(200, {"ok": True, "result": {"message_id": 12, "photo": [{"file_id": "file"}],
                                               "chat": {"username": "elsewhere"}}}),
            reply(200, None),
            reply(302, {}),
            reply(400, {"description": self.token}),
        ]
        invalid = reply(200, None)
        invalid.json.side_effect = ValueError(self.token)
        responses.append(invalid)
        for response in responses:
            with self.subTest(case=type(response).__name__):
                bot.STATE_FILE.unlink(missing_ok=True)
                self.post.reset_mock()
                self.translate.reset_mock()
                self.post.side_effect = [response]
                with self.assertLogs(bot.LOG, level="WARNING") as logs:
                    bot.run()
                self.assertNotIn(self.token, str(logs.output))
                self.assertEqual(self.post.call_count, 1)
                self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
                self.assertEqual(self.translate.call_count, 1)
                self.fallback.assert_not_called()
                state = bot.load_state()
                self.assertEqual(state["posted"], [])
                self.assertEqual(state["photos"], {})
                self.assertNotIn(bot.article_id(self.first), state["seen"])
                self.assertTrue(bot.is_duplicate(self.first, state))

    def test_ambiguous_fallback_survives_history_merge_and_later_run(self):
        self.post.side_effect = [rejected(), bot.requests.ConnectionError(self.token)]
        with self.assertLogs(bot.LOG, level="WARNING") as logs:
            bot.run()
        self.assertNotIn(self.token, str(logs.output))
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("files", self.post.call_args.kwargs)
        self.assertEqual(self.translate.call_count, 1)
        state = merge_states(bot.load_state(), {})
        self.assertEqual(state["posted"], [])
        self.assertFalse(bot.interval_allows_publication(state, self.now + timedelta(minutes=30)))
        bot.save_state(state)
        self.now += timedelta(hours=2)
        self.news.return_value = [self.first]
        bot.run()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.translate.call_count, 1)

    def test_fallback_after_explicit_refusal_and_actual_acknowledgement_time(self):
        def send(*args, **kwargs):
            self.assertTrue(bot.is_duplicate(self.first, bot.load_state()))
            self.now += timedelta(minutes=1)
            return rejected() if "json" in kwargs else accepted()

        self.post.side_effect = send
        bot.run()
        result = bot.load_state()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(result["seen"], {bot.article_id(self.first): self.now.timestamp()})
        self.assertEqual(result["posted"][0]["ts"], self.now.timestamp())
        self.assertEqual(result["photos"], {})
        self.assertFalse(bot.interval_allows_publication(result, self.start + timedelta(minutes=91)))

    def test_outage_is_distinct_from_a_normal_editorial_skip(self):
        self.translate.side_effect = bot._EditorUnavailable("unavailable")
        self.assertEqual(bot.run(), "editor_unavailable")
        self.post.assert_not_called()
        self.translate.side_effect = ValueError("insufficient facts")
        self.assertIsNone(bot.run())
        self.post.assert_not_called()
        self.news.return_value = []
        self.assertEqual(bot.run(), "feeds_empty")

    def test_retry_allowed_after_definitive_rejection_only(self):
        self.post.side_effect = [reply(429, {"ok": False, "error_code": 429, "description": self.token}), accepted()]
        with self.assertLogs(bot.LOG, level="WARNING") as logs:
            self.assertEqual(bot.run(), "telegram_rejected")
        self.assertNotIn(self.token, str(logs.output))
        self.assertEqual(self.post.call_count, 1)
        self.fallback.assert_not_called()
        self.assertEqual(bot.load_state()["seen"], {})
        self.now += timedelta(minutes=15)
        bot.run()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(len(bot.load_state()["posted"]), 1)

    def test_quiet_hours_can_begin_during_translation(self):
        def late(*args):
            self.now = self.now.replace(hour=21)
            return "Название", "Текст"
        self.translate.side_effect = late
        bot.run()
        self.post.assert_not_called()
        self.assertEqual(bot.load_state()["seen"], {})

    def test_quiet_hours_can_begin_while_preparing_fallback(self):
        self.post.return_value = rejected()

        def late(*args):
            self.now = self.now.replace(hour=21)
            return b"jpeg"

        self.fallback.side_effect = late
        bot.run()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(bot.load_state()["posted"], [])
        self.assertEqual(bot.load_state()["seen"], {})


if __name__ == "__main__":
    unittest.main()
