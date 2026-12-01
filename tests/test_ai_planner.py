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
        self.response.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": '{"task_ids":[7]}'}]
                    }
                }
            ]
        }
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
            post.call_args_list[0].args[0],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
        )
        self.assertEqual(
            post.call_args.args[0],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
        )
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-goog-api-key"], "gemini-key")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("HTTP-Referer", headers)
        self.assertNotIn("X-Title", headers)
        self.assertEqual(
            post.call_args_list[0].kwargs["json"]["generationConfig"][
                "responseMimeType"
            ],
            "application/json",
        )
        self.assertEqual(post.call_args.kwargs["timeout"], (4, 10))
        self.assertNotIn(
            "model", post.call_args_list[0].kwargs["json"]
        )
        openrouter_chain.assert_not_called()

    @patch(
        "ai_planner.ash_assistant.get_live_google_gemini_models",
        return_value=["gemini-3.7-flash"],
    )
    @patch("ai_planner.requests.post")
    def test_ai_order_discovers_live_gemini_model_after_all_404s(
        self, post: Mock, live_models: Mock
    ) -> None:
        missing_models = [Mock(status_code=404, reason="Not Found") for _ in range(4)]
        self.response.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": '{"task_ids":[7]}'}]
                    }
                }
            ]
        }
        post.side_effect = [*missing_models, self.response]
        settings = {
            "ai_provider": "Google Gemini (AI Studio)",
            "openrouter_base_url": "https://googleapis.com",
            "openrouter_model": "gemini-2.5-flash",
        }

        with (
            patch("ai_planner.database.get_settings", return_value=settings),
            patch(
                "ai_planner.ash_assistant.get_api_key",
                return_value="gemini-key",
            ),
            patch.dict(os.environ, {}, clear=True),
        ):
            ordered = ai_planner._ai_order(
                [self.task], date(2026, 11, 29), [], []
            )

        self.assertEqual(ordered, [self.task])
        self.assertEqual(post.call_count, 5)
        self.assertEqual(
            post.call_args.args[0],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.7-flash:generateContent",
        )
        live_models.assert_called_once_with("gemini-key")

    @patch("ai_planner.ash_assistant.get_live_google_gemini_models")
    @patch("ai_planner.requests.post")
    def test_schedule_generation_uses_offline_order_on_gemini_503(
        self, post: Mock, live_models: Mock
    ) -> None:
        busy_response = Mock(status_code=503, reason="Service Unavailable")
        busy_response.text = '{"error":{"status":"UNAVAILABLE"}}'
        post.return_value = busy_response
        settings = {
            "ai_provider": "Google Gemini (AI Studio)",
            "openrouter_base_url": "https://googleapis.com",
            "openrouter_model": "gemini-3.8-flash",
        }

        with (
            patch("ai_planner.database.get_settings", return_value=settings),
            patch(
                "ai_planner.ash_assistant.get_api_key",
                return_value="gemini-key",
            ),
            patch.dict(os.environ, {}, clear=True),
        ):
            ordered = ai_planner.generate_schedule(
                "16:00",
                "22:00",
                tasks=[self.task],
                day=date(2026, 12, 2),
                class_blocks=[],
            )

        self.assertEqual(
            ordered,
            [
                {
                    "task_id": self.task["id"],
                    "start_time": "2026-12-02T16:00",
                    "end_time": "2026-12-02T16:30",
                }
            ],
        )
        post.assert_called_once()
        live_models.assert_not_called()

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
