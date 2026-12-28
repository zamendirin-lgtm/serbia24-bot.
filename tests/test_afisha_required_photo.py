"""Offline delivery checks, including a simulated second scheduled run."""
from contextlib import ExitStack, chdir, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

import afisha_bot as bot
import afisha_weekend as weekend
from afisha_delivery import DeliveryRejected, DeliveryUnknown, fit_caption, fits_caption


URL = "https://novisad.travel/en/kalendar-dogadjaja/concert"
PHOTO = "https://novisad.travel/wp-content/uploads/2026/12/concert.jpg"
FRIDAY = datetime(2027, 1, 8, 12, 17, tzinfo=bot.TZ)
SATURDAY = FRIDAY + timedelta(days=1)
EDIT = SimpleNamespace(title_ru="Вечер музыки", summary_ru="Концерт на большой сцене.",
                       provider="fixture", interest_score=90)


def accepted():
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"ok": True, "result": {
        "message_id": 87, "photo": [{"file_id": "example"}],
        "chat": {"username": "Serbia24Afisha"},
    }}
    return response


def sample(index=0):
    return bot.Event(URL + str(index), ["Jazz koncert", "Family show", "Izložba slika"][index],
                     "Белград", "Театр " + str(index), SATURDAY,
                     category=["Concert", "Family", "Exhibition"][index], image=PHOTO)


class PhotoDeliveryTest(unittest.TestCase):
    def send(self, session, **kwargs):
        return bot.publish(session, "fixture", "@Serbia24Afisha", "Событие", URL,
                           PHOTO, generated_card=b"card", **kwargs)

    def test_ambiguous_send_stops_immediately(self):
        for outcome in (requests.Timeout(), requests.ConnectionError(),
                        Mock(ok=False, status_code=502), Mock(ok=False, status_code=408)):
            with self.subTest(reason=type(outcome).__name__):
                session = Mock()
                session.post.side_effect = [outcome, accepted()]
                with self.assertRaises(DeliveryUnknown):
                    self.send(session)
                session.post.assert_called_once()
                session.get.assert_not_called()

    def test_no_message_id_photo_or_matching_destination_no_success(self):
        for payload in ({"ok": True}, {"ok": True, "result": {"message_id": 1}},
                        {"ok": True, "result": {"photo": [{"file_id": "p"}]}},
                        {"ok": True, "result": {"message_id": 1, "photo": [{}],
                                                "chat": {"username": "wrong"}}}):
            session = Mock()
            session.post.return_value = accepted()
            session.post.return_value.json.return_value = payload
            with self.assertRaises(DeliveryUnknown):
                self.send(session)
            session.post.assert_called_once()

    def test_rate_limit_does_not_try_other_photos(self):
        session = Mock()
        session.post.return_value = Mock(ok=False, status_code=429)
        with self.assertRaises(DeliveryRejected):
            self.send(session)
        session.post.assert_called_once()

    def test_uncertain_binary_upload_stops_before_second_photo(self):
        session = Mock()
        session.post.side_effect = [Mock(ok=False, status_code=400), requests.Timeout(), accepted()]
        session.get.return_value = Mock(content=b"\xff\xd8\xff" + b"x" * 2048)
        with self.assertRaises(DeliveryUnknown):
            self.send(session)
        self.assertEqual(session.post.call_count, 2)
        self.assertTrue(all(call.args[0].endswith("/sendPhoto") for call in session.post.call_args_list))

    def test_failed_organizer_image_does_not_get_credit_on_branded_card(self):
        session = Mock()
        session.post.side_effect = [Mock(ok=False, status_code=400), accepted()]
        session.get.side_effect = requests.Timeout()
        result = bot.publish(session, "fixture", "@Serbia24Afisha", bot.format_event(sample()),
                             URL, PHOTO, generated_card=b"card")
        self.assertEqual((result.message_id, result.media_source), (87, "branded_card"))
        caption = session.post.call_args.kwargs["data"]["caption"]
        self.assertNotIn("📷", caption)
        self.assertTrue(caption.endswith("#Сербия24"))
        self.assertIn("Подробности", caption)

    def test_caption_length_keeps_links_and_facts_without_cutting_html(self):
        link = '<a href="https://novisad.travel/' + 'a' * 1200 + '">Подробнее</a>'
        self.assertTrue(fits_caption(link))
        original = "🎭 <b>Заголовок</b>\n📅 09.01.2027\n\n📝 " + "🎵" * 620 + "\n\n🔗 " + link
        fitted = fit_caption(bot.finalize_afisha_post(original))
        self.assertIn("09.01.2027", fitted)
        self.assertIn(link, fitted)
        self.assertNotIn("🎵", fitted)
        self.assertTrue(fitted.endswith("#Сербия24"))
        session = Mock()
        self.assertFalse(bot.publish(session, "fixture", "@afisha", "а" * 1100, URL, PHOTO,
                                     generated_card=b"backup"))
        session.post.assert_not_called()

    def test_weekend_roundup_uses_one_photo_and_guards_all_three_events(self):
        for unknown in (False, True):
            with self.subTest(unknown=unknown), tempfile.TemporaryDirectory() as tmp, chdir(tmp):
                session, seen = Mock(), {}
                session.post.side_effect = [requests.Timeout() if unknown else accepted()]
                events = [sample(i) for i in range(3)]
                with patch.object(weekend, "datetime") as dt, patch.object(weekend, "edit_event", return_value=EDIT):
                    dt.now.return_value = FRIDAY
                    args = (session, "fixture", "@Serbia24Afisha", events, seen, FRIDAY)
                    if unknown:
                        with self.assertRaises(DeliveryUnknown):
                            weekend.maybe_publish_weekend(*args)
                    else:
                        self.assertTrue(weekend.maybe_publish_weekend(*args))
                session.post.assert_called_once()
                self.assertTrue(session.post.call_args.args[0].endswith("/sendPhoto"))
                self.assertTrue(session.post.call_args.kwargs["files"]["photo"][1].startswith(b"\xff\xd8\xff"))
                saved = bot.load_seen()
                self.assertEqual(len(bot.posted_today(saved, FRIDAY)), 0 if unknown else 1)
                self.assertTrue(bot.slot_already_used(saved, FRIDAY))
                for event in events:
                    self.assertFalse(bot.eligible_for_post(event, saved, FRIDAY))

    def test_regular_run_records_receipt_or_quarantine_without_false_publication(self):
        for mode in ("published", "telegram_delivery_unknown", "telegram_send_failed", "photo_unavailable"):
            with self.subTest(mode=mode), ExitStack() as stack:
                stack.enter_context(redirect_stdout(StringIO()))
                stack.enter_context(patch.dict(os.environ, {
                    "AFISHA_BOT_TOKEN": "fixture", "AFISHA_CHAT_ID": "@Serbia24Afisha",
                }, clear=True))
                for name in ("afisha_bot.load_curated_events", "afisha_bot.collect_official_events",
                             "belgrade_events.collect_belgrade_events", "subotica_events.collect_subotica_events",
                             "sava_events.collect_sava_events", "major_venues.collect_major_venues",
                             "local_culture_events.collect_local_culture", "mts_events.collect_mts_events"):
                    stack.enter_context(patch(name, return_value=[]))
                stack.enter_context(patch.object(bot, "edit_event", return_value=EDIT))
                stack.enter_context(patch.object(bot, "select", return_value=[sample()]))
                session = stack.enter_context(patch.object(bot.requests, "Session")).return_value
                clock = stack.enter_context(patch.object(bot, "datetime", wraps=datetime))
                clock.now.return_value = FRIDAY.replace(hour=10)
                stack.enter_context(chdir(stack.enter_context(tempfile.TemporaryDirectory())))
                if mode == "telegram_delivery_unknown":
                    session.post.side_effect = requests.Timeout()
                elif mode == "telegram_send_failed":
                    session.post.return_value = Mock(status_code=403, ok=False)
                elif mode == "photo_unavailable":
                    stack.enter_context(patch.object(bot, "branded_poster", side_effect=OSError()))
                    session.post.return_value = Mock(status_code=400, ok=False)
                    session.get.side_effect = requests.Timeout()
                else:
                    session.post.return_value = accepted()
                code = bot.main()
                self.assertEqual(code, int(mode == "telegram_send_failed"))
                health = json.loads(Path("reports/afisha_health.json").read_text(encoding="utf8"))
                self.assertEqual(health["outcome"], mode)
                saved = bot.load_seen()
                self.assertEqual(len(bot.posted_today(saved, FRIDAY)), int(mode == "published"))
                if mode == "published":
                    self.assertEqual(saved[sample().key]["message_id"], 87)
                if mode == "telegram_delivery_unknown":
                    self.assertNotIn("published_at", next(iter(saved.values())))
                    self.assertEqual(bot.main(), 0)  # simulated backup
                session.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
