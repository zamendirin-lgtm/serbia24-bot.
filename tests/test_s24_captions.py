import unittest
from unittest.mock import Mock, patch

import s24_correct_captions as fix


def page(number, changed=False):
    s = fix.STORIES[number]
    text = fix.caption(s) if changed else (
        f'{s["marker"]} <a href="{s["url"]}/">Источник: {s["label"]}</a> #Сербия24')
    return (f'<div class="tgme_widget_message" data-post="serbia24live/{number}">'
            '<a class="tgme_widget_message_photo_wrap"></a>'
            f'<div class="tgme_widget_message_text">{text}</div></div>')


class CaptionTests(unittest.TestCase):
    def test_current_and_changed_previews(self):
        for number, s in fix.STORIES.items():
            self.assertTrue(fix.check_page(page(number), number))
            self.assertFalse(fix.check_page(page(number, True), number))
            self.assertLess(len(fix.caption(s).encode("utf-16-le")) // 2, 1024)
            for old in (s["url"], s["marker"], "serbia24live/", "tgme_widget_message_photo_wrap"):
                with self.assertRaises(ValueError):
                    fix.check_page(page(number).replace(old, "other"), number)

    def test_exact_edit_only(self):
        with patch.object(fix.requests, "get") as read, patch.object(fix, "api") as api:
            chat = {"username": fix.CHANNEL, "type": "channel", "id": 100}
            api.side_effect = [chat, {"message_id": 189, "chat": chat, "photo": [1],
                                      "caption": fix.caption(fix.STORIES[189])}]
            read.side_effect = [Mock(status_code=200, content=doc.encode()) for doc in
                                (page(189), page(182, True))]
            self.assertEqual(0, fix.run())
            self.assertEqual(2, api.call_count)
            api.assert_called_with("editMessageCaption", message_id=189, parse_mode="HTML",
                                   caption=fix.caption(fix.STORIES[189]))

