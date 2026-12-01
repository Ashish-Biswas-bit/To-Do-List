import os
import unittest
from datetime import date
from unittest.mock import Mock, patch

import ai_planner


class AIPlannerSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.task = {
            "id": 7,
            "title": "Review lecture notes",
            "category": "Study",
            "priority": "High",
            "deadline": "2026-12-01",
            "estimated_minutes": 30,
        }
        self.response = Mock(status_code=200)
        self.response.json.return_value = {
            "choices": [{"message": {"content": '{"task_ids":[7]}'}}]
        }

    @patch(
        "ai_planner.ash_assistant.get_openrouter_model_chain",
        return_value=["meta-llama/llama-3.3-70b-instruct:free"],
    )
    @patch("ai_planner.requests.post")
    def test_ai_order_uses_saved_openrouter_settings(
        self, post: Mock, model_chain: Mock
    ) -> None:
        post.return_value = self.response
        settings = {
            "openrouter_base_url": "https://openrouter.ai/api/v1",
            "openrouter_model": "meta-llama/llama-3.3-70b-instruct:free",
        }

        with (
            patch("ai_planner.database.get_settings", return_value=settings),
            patch("ai_planner.ash_assistant.get_api_key", return_value="saved-key"),
            patch.dict(os.environ, {}, clear=True),
        ):
            ai_planner._ai_order([self.task], date(2026, 11, 29), [], [])

        self.assertEqual(
            post.call_args.args[0],
            "https://openrouter.ai/api/v1/chat/completions",
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"], "Bearer saved-key"
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["HTTP-Referer"], "http://localhost"
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["model"],
            "meta-llama/llama-3.3-70b-instruct:free",
        )
        self.assertEqual(post.call_args.kwargs["json"]["max_tokens"], 800)
        self.assertEqual(
            post.call_args.kwargs["json"]["reasoning"], {"effort": "none"}
        )
        self.assertEqual(post.call_args.kwargs["timeout"], (4, 12))
        model_chain.assert_called_once_with(
            "meta-llama/llama-3.3-70b-instruct:free",
            "https://openrouter.ai/api/v1/chat/completions",
            "saved-key",
        )

    @patch("ai_planner.requests.post")
    def test_ai_order_falls_back_to_environment_configuration(
        self, post: Mock
    ) -> None:
        post.return_value = self.response
        environment = {
            "OPENAI_API_KEY": "environment-key",
            "OPENAI_BASE_URL": "https://api.example.test/v1",
            "OPENAI_MODEL": "environment-model",
        }

        with (
            patch("ai_planner.database.get_settings", return_value={}),
            patch("ai_planner.ash_assistant.get_api_key", return_value=""),
            patch.dict(os.environ, environment, clear=True),
        ):
            ai_planner._ai_order([self.task], date(2026, 11, 29), [], [])

        self.assertEqual(
            post.call_args.args[0],
            "https://api.example.test/v1/chat/completions",
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer environment-key",
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["model"], "environment-model"
        )

    @patch("ai_planner.ash_assistant.get_openrouter_model_chain")
    @patch("ai_planner.requests.post")
    def test_ai_order_uses_gemini_endpoint_and_auth_headers(
        self, post: Mock, openrouter_chain: Mock
    ) -> None:
        missing = Mock(status_code=404, reason="Not Found")
        post.side_effect = [missing, self.response]
        settings = {
            "ai_provider": "Google Gemini (AI Studio)",
            "openrouter_base_url": "https://googleapis.com",
            "openrouter_model": "gemini-2.5-flash",
        }

        with (
            patch("ai_planner.database.get_settings", return_value=settings),
            patch("ai_planner.ash_assistant.get_api_key", return_value="gemini-key"),
            patch.dict(os.environ, {}, clear=True),
        ):
            ordered = ai_planner._ai_order(
                [self.task], date(2026, 11, 29), [], []
            )

        self.assertEqual(ordered, [self.task])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            [call.kwargs["json"]["model"] for call in post.call_args_list],
            ["gemini-2.5-flash", "gemini-2.0-flash"],
        )
        self.assertEqual(
            post.call_args.args[0],
            "https://googleapis.com/chat/completions",
        )
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer gemini-key")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("HTTP-Referer", headers)
        self.assertNotIn("X-Title", headers)
        openrouter_chain.assert_not_called()

    @patch(
        "ai_planner.ash_assistant.get_openrouter_model_chain",
        return_value=[
            "old/model:free",
            "google/gemma-3-4b-it:free",
        ],
    )
    @patch("ai_planner.requests.post")
    def test_ai_order_retries_a_live_model_after_a_deprecated_slug(
        self, post: Mock, _model_chain: Mock
    ) -> None:
        missing = Mock(status_code=404, reason="Not Found")
        post.side_effect = [missing, self.response]
        settings = {
            "openrouter_base_url": "https://openrouter.ai/api/v1",
            "openrouter_model": "old/model:free",
        }

        with (
            patch("ai_planner.database.get_settings", return_value=settings),
            patch("ai_planner.ash_assistant.get_api_key", return_value="saved-key"),
            patch.dict(os.environ, {}, clear=True),
        ):
            ordered = ai_planner._ai_order(
                [self.task], date(2026, 11, 29), [], []
            )

        self.assertEqual(ordered, [self.task])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            post.call_args_list[1].kwargs["json"]["model"],
            "google/gemma-3-4b-it:free",
        )


if __name__ == "__main__":
    unittest.main()
