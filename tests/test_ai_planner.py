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

    @patch("ai_planner.requests.post")
    def test_ai_order_uses_saved_openrouter_settings(self, post: Mock) -> None:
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


if __name__ == "__main__":
    unittest.main()
