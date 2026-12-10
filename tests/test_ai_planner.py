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
            "candidates": [
                {"content": {"parts": [{"text": '{"task_ids":[7]}'}]}}
            ]
        }

    @patch("ai_planner.requests.post")
    def test_ai_order_uses_saved_gemini_model_and_key(self, post: Mock) -> None:
        post.return_value = self.response
        settings = {"gemini_model": "gemini-3.5-flash-lite"}

        with (
            patch("ai_planner.database.get_settings", return_value=settings),
            patch(
                "ai_planner.ash_assistant.get_gemini_api_key",
                return_value="saved-key",
            ),
        ):
            ordered = ai_planner._ai_order([self.task], date(2026, 11, 29), [], [])

        self.assertEqual(ordered, [self.task])
        self.assertEqual(
            post.call_args.args[0],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
        )
        self.assertEqual(
            post.call_args.kwargs["headers"],
            {
                "Content-Type": "application/json",
                "x-goog-api-key": "saved-key",
            },
        )
        self.assertEqual(post.call_args.kwargs["timeout"], (6, 25))
        self.assertEqual(
            post.call_args.kwargs["json"]["generationConfig"][
                "responseMimeType"
            ],
            "application/json",
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["generationConfig"]["thinkingConfig"],
            {"thinkingBudget": 0},
        )

    @patch("ai_planner.requests.post")
    def test_ai_order_retries_without_rejected_thinking_config(
        self, post: Mock
    ) -> None:
        rejected = Mock(status_code=400, reason="Bad Request")
        rejected.text = "Unknown field thinkingConfig"
        post.side_effect = [rejected, self.response]
        with (
            patch(
                "ai_planner.database.get_settings",
                return_value={"gemini_model": "gemini-3.5-flash-lite"},
            ),
            patch(
                "ai_planner.ash_assistant.get_gemini_api_key",
                return_value="gemini-key",
            ),
        ):
            ordered = ai_planner._ai_order([self.task], date(2026, 11, 29), [], [])

        self.assertEqual(ordered, [self.task])
        self.assertEqual(post.call_count, 2)
        self.assertIn(
            "thinkingConfig",
            post.call_args_list[0].kwargs["json"]["generationConfig"],
        )
        self.assertNotIn(
            "thinkingConfig",
            post.call_args_list[1].kwargs["json"]["generationConfig"],
        )
        self.assertEqual(
            [call.kwargs["timeout"] for call in post.call_args_list],
            [(6, 25), (6, 25)],
        )

    @patch("ai_planner.requests.post")
    def test_ai_order_uses_only_configured_gemini_fallback_models(
        self, post: Mock
    ) -> None:
        not_found = Mock(status_code=404, reason="Not Found")
        post.side_effect = [not_found, self.response]
        with (
            patch(
                "ai_planner.database.get_settings",
                return_value={"gemini_model": "gemini-3.8-flash"},
            ),
            patch(
                "ai_planner.ash_assistant.get_gemini_api_key",
                return_value="gemini-key",
            ),
        ):
            ordered = ai_planner._ai_order([self.task], date(2026, 11, 29), [], [])

        self.assertEqual(ordered, [self.task])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            [call.args[0].rsplit("/", 1)[-1].split(":")[0]
             for call in post.call_args_list],
            ["gemini-3.8-flash", "gemini-3.5-flash-lite"],
        )

    @patch("ai_planner.requests.post")
    def test_schedule_generation_uses_offline_order_on_gemini_503(
        self, post: Mock
    ) -> None:
        busy_response = Mock(status_code=503, reason="Service Unavailable")
        busy_response.text = '{"error":{"status":"UNAVAILABLE"}}'
        post.return_value = busy_response

        with (
            patch(
                "ai_planner.database.get_settings",
                return_value={"gemini_model": "gemini-3.8-flash"},
            ),
            patch(
                "ai_planner.ash_assistant.get_gemini_api_key",
                return_value="gemini-key",
            ),
            patch("ai_planner.ash_assistant.get_groq_stt_key", return_value=""),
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

    def test_schedule_generation_normalizes_aware_and_naive_class_blocks(self) -> None:
        task = {**self.task, "estimated_minutes": 90}
        plan = ai_planner.generate_schedule(
            "09:00",
            "14:00",
            tasks=[task],
            day=date(2026, 12, 2),
            class_blocks=[
                {
                    "title": "Fixed class",
                    "start_time": "2026-12-02T09:30",
                    "end_time": "2026-12-02T10:30",
                },
                {
                    "title": "Manual task",
                    "start_time": "2026-12-02T11:00+06:00",
                    "end_time": "2026-12-02T12:00+06:00",
                },
            ],
            use_ai=False,
        )

        self.assertEqual(
            plan,
            [
                {
                    "task_id": self.task["id"],
                    "start_time": "2026-12-02T12:00",
                    "end_time": "2026-12-02T13:30",
                }
            ],
        )

    @patch("ai_planner.requests.post")
    def test_ai_order_uses_groq_after_gemini_read_timeout(self, post: Mock) -> None:
        groq_response = Mock(status_code=200)
        groq_response.json.return_value = {
            "choices": [{"message": {"content": '{"task_ids":[7]}'}}]
        }
        post.side_effect = [
            ai_planner.requests.ReadTimeout("Gemini read timed out"),
            groq_response,
        ]
        with (
            patch(
                "ai_planner.database.get_settings",
                return_value={"gemini_model": "gemini-3.8-flash"},
            ),
            patch(
                "ai_planner.ash_assistant.get_gemini_api_key",
                return_value="gemini-key",
            ),
            patch(
                "ai_planner.ash_assistant.get_groq_stt_key",
                return_value="gsk-test",
            ),
        ):
            ordered = ai_planner._ai_order([self.task], date(2026, 11, 29), [], [])

        self.assertEqual(ordered, [self.task])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["timeout"], (6, 25))
        self.assertEqual(
            post.call_args_list[1].args[0],
            ai_planner.ash_assistant.GROQ_CHAT_COMPLETIONS_URL,
        )
        self.assertEqual(post.call_args_list[1].kwargs["timeout"], (4, 10))

    @patch("ai_planner.requests.post")
    def test_schedule_generation_uses_offline_order_if_groq_is_unreachable(
        self, post: Mock
    ) -> None:
        busy_response = Mock(status_code=429, reason="Too Many Requests")
        busy_response.text = "rate limited"
        post.side_effect = [
            busy_response,
            ai_planner.requests.ConnectionError("Groq is unreachable"),
        ]
        with (
            patch(
                "ai_planner.database.get_settings",
                return_value={"gemini_model": "gemini-3.8-flash"},
            ),
            patch(
                "ai_planner.ash_assistant.get_gemini_api_key",
                return_value="gemini-key",
            ),
            patch(
                "ai_planner.ash_assistant.get_groq_stt_key",
                return_value="gsk-test",
            ),
        ):
            plan = ai_planner.generate_schedule(
                "16:00",
                "22:00",
                tasks=[self.task],
                day=date(2026, 12, 2),
                class_blocks=[],
            )

        self.assertEqual(
            plan[0]["task_id"],
            self.task["id"],
        )
        self.assertEqual(post.call_count, 2)


if __name__ == "__main__":
    unittest.main()
