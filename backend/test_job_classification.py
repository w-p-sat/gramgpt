import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch
from google.genai.errors import APIError


# Import the service with its configuration loader and Gemini client stubbed.
with patch("dotenv.load_dotenv"), patch("google.genai.Client"):
    from ai_service import GeminiError, TimeoutException, classify_job_request, generate_comment


class JobClassificationTests(unittest.TestCase):
    def setUp(self):
        client_patch = patch("ai_service.client")
        self.client = client_patch.start()
        self.addCleanup(client_patch.stop)
        self.generate = self.client.models.generate_content
        self.payload = {
            "is_job_seeker": True,
            "occupation": "електрик",
            "country": "Польща",
            "confidence": 0.95,
            "reason": "Автор прямо шукає роботу електриком у Польщі.",
        }

    def mock_response(self, **changes):
        reply = json.dumps(self.payload | changes, ensure_ascii=False)
        self.generate.return_value = SimpleNamespace(text=reply)

    def test_explicit_job_search(self):
        self.mock_response()
        message = "Шукаю роботу електриком у Польщі"

        self.assertEqual(classify_job_request(message).model_dump(), self.payload)
        self.generate.assert_called_once()
        request = self.generate.call_args.kwargs
        self.assertEqual(request["contents"][1], message)
        self.assertEqual(request["config"]["response_mime_type"], "application/json")
        self.assertEqual(
            set(request["config"]["response_json_schema"]["required"]),
            set(self.payload),
        )

    def test_unknown_details_remain_null(self):
        self.mock_response(occupation=None, country=None, reason="Деталі відсутні.")
        result = classify_job_request("Шукаю роботу")

        self.assertTrue(result.is_job_seeker)
        self.assertIsNone(result.occupation)
        self.assertIsNone(result.country)

    def test_worker_timeout_disables_sdk_retries(self):
        self.mock_response()
        classify_job_request("Шукаю роботу", timeout_ms=2500)

        self.assertEqual(
            self.generate.call_args.kwargs["config"]["http_options"],
            {"timeout": 2500, "retry_options": {"attempts": 1}},
        )

    def test_vacancy_clears_details(self):
        self.mock_response(is_job_seeker=False, reason="Автор пропонує вакансію.")
        result = classify_job_request("У Польщі потрібен електрик")

        self.assertFalse(result.is_job_seeker)
        self.assertIsNone(result.occupation)
        self.assertIsNone(result.country)

    def test_blank_input_does_not_call_gemini(self):
        with self.assertRaises(ValueError):
            classify_job_request(" \n ")
        self.generate.assert_not_called()

    def test_service_failure(self):
        self.generate.side_effect = TimeoutError("Gemini timed out")

        with self.assertRaises(GeminiError):
            classify_job_request("Шукаю роботу")

    def test_response_text_failure(self):
        response = Mock()
        type(response).text = PropertyMock(side_effect=ValueError("Blocked response"))
        self.generate.return_value = response

        with self.assertRaises(GeminiError):
            classify_job_request("Шукаю роботу")

    def test_empty_response(self):
        self.generate.return_value = SimpleNamespace(text=None)

        with self.assertRaises(GeminiError):
            classify_job_request("Шукаю роботу")

    def test_invalid_response(self):
        for reply in (
            "not JSON",
            "{}",
            json.dumps(self.payload | {"confidence": 1.1}),
            json.dumps(self.payload | {"is_job_seeker": "true"}),
            json.dumps(self.payload | {"reason": " "}),
        ):
            with self.subTest(reply=reply):
                self.generate.return_value = SimpleNamespace(text=reply)
                with self.assertRaises(GeminiError):
                    classify_job_request("Шукаю роботу")

    def test_upstream_failures_have_safe_logs_and_distinct_categories(self):
        secret = "fake-private-api-key"
        private_post = "Приватний текст повідомлення"
        for error, category, status in (
            (APIError(429, {"message": secret}), "rate_limit", 429),
            (APIError(401, {"message": secret}), "authorization", 502),
            (APIError(403, {"message": secret}), "authorization", 502),
            (APIError(400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}),
             "authorization", 502),
            (TimeoutException(secret), "timeout", 504),
            (APIError(504, {"message": secret}), "timeout", 504),
            (ConnectionError(secret), "unavailable", 503),
            (APIError(503, {"message": secret}), "unavailable", 503),
            (APIError(400, {"message": secret}), "request_failed", 502),
        ):
            with self.subTest(category=category, upstream_status=getattr(error, "code", None)):
                self.generate.side_effect = error
                with self.assertLogs("ai_service", level="WARNING") as logs:
                    with self.assertRaises(GeminiError) as caught:
                        classify_job_request(private_post)
                self.assertEqual((caught.exception.category, caught.exception.status_code),
                                 (category, status))
                self.assertIn(f"category={category}", logs.output[0])
                self.assertIn(f"upstream_status={getattr(error, 'code', None)}", logs.output[0])
                self.assertIn(f"exception_class={type(error).__name__}", logs.output[0])
                self.assertNotIn(secret, logs.output[0] + str(caught.exception))
                self.assertNotIn(private_post, logs.output[0])
                self.assertIsNone(logs.records[0].exc_info)

    def test_invalid_json_and_schema_have_distinct_categories(self):
        for response, category in (
            ("private non-JSON response", "invalid_json"),
            ('{"reason": "private response field"}', "invalid_classification"),
        ):
            with self.subTest(category=category):
                self.generate.return_value = SimpleNamespace(text=response)
                with self.assertLogs("ai_service", level="WARNING") as logs:
                    with self.assertRaises(GeminiError) as caught:
                        classify_job_request("Шукаю роботу")
                self.assertEqual((caught.exception.category, caught.exception.status_code),
                                 (category, 502))
                self.assertNotIn("private", logs.output[0])
                self.assertRegex(logs.output[0], r"exception_class=\w*ValidationError$")

    def test_comment_generation_keeps_plain_text_contract(self):
        self.generate.return_value = SimpleNamespace(text="  Дякую за допис!  ")

        self.assertEqual(generate_comment("Тестовий допис"), "Дякую за допис!")
        request = self.generate.call_args.kwargs
        self.assertIn("Тестовий допис", request["contents"])
        self.assertNotIn("config", request)

    def test_comment_generation_handles_quota_without_leaking_error(self):
        self.generate.side_effect = APIError(429, {"message": "private error"})

        with self.assertLogs("ai_service", level="WARNING") as logs:
            with self.assertRaises(GeminiError) as caught:
                generate_comment("Тестовий допис")
        self.assertEqual(caught.exception.status_code, 429)
        self.assertIn("operation=generate_comment", logs.output[0])
        self.assertNotIn("private error", logs.output[0])
