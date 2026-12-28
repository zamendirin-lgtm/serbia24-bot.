"""Offline editor failover tests. Every request is intercepted."""
import json
import os
import unittest
from unittest.mock import patch

import requests

import editorial


PRIMARY = "openai/gpt-oss-120b"
BACKUP = "openai/gpt-oss-20b"
TITLE = "В Нови-Саде открыли новый медицинский центр"
BODY = [
    "В Нови-Саде открылся новый медицинский центр для жителей трёх районов. "
    "Учреждение начало принимать пациентов в четверг.",
    "В центре работают врачи общей практики и педиатры. "
    "Записаться на приём можно по телефону или в регистратуре.",
]
FACTS = [
    "U Novom Sadu otvoren je novi dom zdravlja koji je počeo da prima pacijente u četvrtak.",
    "U centru rade lekari opšte prakse i pedijatri, a pregledi se zakazuju telefonom.",
]
DRAFT = {"publish": True, "title": TITLE, "paragraphs": BODY}
SCORES = dict.fromkeys(("clarity", "completeness", "russian", "headline", "fidelity"), 2)
APPROVED = {"approved": True, "title": TITLE, "paragraphs": BODY,
            "quality": {"scores": SCORES, "critical_issues": []}}
LOW = {**APPROVED, "quality": {"scores": {**SCORES, "headline": 0, "completeness": 1},
                              "critical_issues": []}}


def response(data, status=200):
    result = requests.Response()
    result.status_code = status
    result.url = "https://invalid.test/?key=private-url"
    result._content = json.dumps(data).encode()
    return result


def outage(status):
    return response({"error": {"message": "private-error"}}, status)


def groq(data):
    return response({"choices": [{"message": {"content": json.dumps(data)}}]})


def gemini(data):
    return response({"candidates": [{"content": {"parts": [{"text": json.dumps(data)}]}}]})


class FailoverTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GROQ_API_KEY": "private-groq",
            "GEMINI_API_KEY": "private-gemini",
            "EDITOR_REVIEW_ENABLED": "1",
        }, clear=True))
        self.enterContext(patch.object(editorial, "_unavailable_models", set()))
        self.post = self.enterContext(patch.object(editorial.requests, "post"))

    def edit(self):
        return editorial.edit_news("Novi centar", FACTS, TITLE, "\n\n".join(BODY))

    def models(self):
        return [call.kwargs["json"].get("model", "gemini") for call in self.post.call_args_list]

    def test_rate_limit_skips_primary_for_whole_run_and_preserves_review(self):
        del os.environ["GEMINI_API_KEY"]
        self.post.side_effect = [outage(429), groq(DRAFT), groq(APPROVED),
                                 groq(DRAFT), groq(APPROVED)]
        with self.assertLogs(editorial.LOG, "WARNING") as logs:
            self.assertEqual(self.edit().mode, "groq+review")
            self.assertEqual(self.edit().mode, "groq+review")
        self.assertEqual(self.models(), [PRIMARY] + [BACKUP] * 4)
        output = " ".join(logs.output)
        self.assertIn("429", output)
        self.assertIn(PRIMARY, output)
        self.assertNotIn("private", output)
        for i in (2, 4):
            payload = self.post.call_args_list[i].kwargs["json"]
            self.assertEqual(payload["messages"][0]["content"], editorial.REVIEWER_RULES)
            self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_timeout_on_review_keeps_previous_draft(self):
        self.post.side_effect = [groq(DRAFT), requests.Timeout("private-timeout"), groq(APPROVED)]
        with self.assertLogs(editorial.LOG, "WARNING") as logs:
            self.assertEqual(self.edit().mode, "groq+review")
        self.assertNotIn("private", " ".join(logs.output))
        self.assertEqual(self.models(), [PRIMARY, PRIMARY, BACKUP])
        first, second = self.post.call_args_list[-2:]
        self.assertEqual(first.kwargs["json"]["messages"], second.kwargs["json"]["messages"])

    def test_no_failover_after_rejection_or_invalid_output(self):
        cases = [
            [groq({"publish": False})],
            [groq(DRAFT), groq({"approved": False})],
            [outage(503), groq({"publish": False})],
            [outage(502), groq(DRAFT), groq({"approved": False})],
            [response({"error": {"code": "content_filter"}}, 400)],
            [response({"error": {"code": "json_validate_failed"}}, 400)],
            [response({"choices": [{"message": {"refusal": "no"}}]})],
            [response({"choices": [{"message": {"content": "not-json"}}]})],
        ]
        for sequence in cases:
            with self.subTest(count=len(sequence)):
                self.post.reset_mock()
                editorial._unavailable_models.clear()
                self.post.side_effect = sequence
                with self.assertRaises(editorial.EditorialError):
                    self.edit()
                self.assertEqual(self.post.call_count, len(sequence))

    def test_rejected_grade_never_reroutes_correction_to_another_model(self):
        self.post.side_effect = [groq(DRAFT), groq(LOW), outage(503)]
        with self.assertRaises(editorial.EditorialError):
            self.edit()
        self.assertEqual(self.models(), [PRIMARY] * 3)
        self.assertIn("mandatory_correction", self.post.call_args.kwargs["json"]["messages"][1]["content"])

    def test_both_models_down_without_key_fails_closed_once(self):
        del os.environ["GEMINI_API_KEY"]
        self.post.side_effect = [outage(503), outage(429)]
        for _ in range(2):
            with self.assertRaises(editorial.EditorialError):
                self.edit()
        self.assertEqual(self.models(), [PRIMARY, BACKUP])

    def test_backup_cannot_publish_unscored_or_malformed_rewrite(self):
        malformed = groq({**APPROVED, "paragraphs": None})
        self.post.side_effect = [outage(429), groq(DRAFT), malformed, groq({**APPROVED, "quality": None})]
        with self.assertRaisesRegex(editorial.EditorialError, "8/10"):
            self.edit()
        self.assertEqual(self.models(), [PRIMARY] + [BACKUP] * 3)

    def test_gemini_fallback_requires_its_own_review(self):
        self.post.side_effect = [outage(503), outage(429), gemini(DRAFT), gemini(APPROVED)]
        self.assertEqual(self.edit().mode, "ai+review")
        self.assertEqual(self.models(), [PRIMARY, BACKUP, "gemini", "gemini"])
        reviewer = self.post.call_args.kwargs["json"]
        self.assertEqual(reviewer["systemInstruction"]["parts"][0]["text"], editorial.REVIEWER_RULES)
        self.assertIn("serbian_verified_facts", reviewer["contents"][0]["parts"][0]["text"])

    def test_gemini_review_of_groq_draft_honors_grade_threshold(self):
        self.post.side_effect = [groq(DRAFT), outage(429), outage(503), gemini(LOW), gemini(LOW)]
        with self.assertRaisesRegex(editorial.EditorialError, "8/10"):
            self.edit()
        self.assertEqual(self.models(), [PRIMARY, PRIMARY, BACKUP, "gemini", "gemini"])


if __name__ == "__main__":
    unittest.main()
