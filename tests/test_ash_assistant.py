import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import ash_assistant
import database


class AshAssistantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database_path = database.DB_PATH
        database.DB_PATH = Path(self.temporary_directory.name) / "planner.db"
        database.initialize_database()

    def tearDown(self) -> None:
        database.DB_PATH = self.original_database_path
        self.temporary_directory.cleanup()

    def test_schedule_context_includes_today_and_nearby_deadlines(self) -> None:
        today = date(2026, 11, 29)
        database.create_task("Due today", today.isoformat(), category="Assignment")
        database.create_task(
            "Upcoming exam",
            (today + timedelta(days=2)).isoformat(),
            category="Exam",
        )
        database.create_task(
            "Too far away",
            (today + timedelta(days=4)).isoformat(),
            category="Assignment",
        )
        database.add_weekly_class(
            "Today's class",
            "",
            "",
            today.weekday(),
            "17:00",
            "18:00",
            specific_date=today,
            recurrence="One-time (Specific Date)",
        )

        context = ash_assistant.build_schedule_context(
            datetime.combine(today, time(9, 5), tzinfo=ZoneInfo("Asia/Dhaka"))
        )

        self.assertIn("Sunday, November 29, 2026", context)
        self.assertIn("Today's class", context)
        self.assertIn("Due today", context)
        self.assertIn("Upcoming exam", context)
        self.assertNotIn("Too far away", context)
        self.assertIn("09:05–17:00", context)

    def test_wake_word_accepts_common_phonetic_variants(self) -> None:
        for phrase in ("Hey Ash, ajke schedule bolo", "he ash", "hey aish"):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant._has_wake_word(phrase))
        self.assertFalse(ash_assistant._has_wake_word("Tell me about my schedule"))

    @patch("ash_assistant.requests.post")
    def test_rate_limit_retries_with_openrouter_free_and_headers(
        self, post: Mock
    ) -> None:
        limited = Mock(status_code=429)
        successful = Mock(status_code=200)
        successful.json.return_value = {
            "choices": [{"message": {"content": "Your next task is to study."}}]
        }
        post.side_effect = [limited, successful]

        answer = ash_assistant.ask_openrouter(
            "What next?",
            "test-key",
            "https://openrouter.ai",
            ash_assistant.FREE_MODELS[0],
            context="Test schedule",
        )

        self.assertEqual(answer, "Your next task is to study.")
        self.assertEqual(post.call_count, 2)
        first_call, second_call = post.call_args_list
        self.assertEqual(
            first_call.args[0],
            "https://openrouter.ai/api/v1/chat/completions",
        )
        self.assertEqual(first_call.kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(
            first_call.kwargs["headers"]["HTTP-Referer"], "http://localhost"
        )
        self.assertEqual(first_call.kwargs["headers"]["X-Title"], "StudyFlow Planner")
        self.assertEqual(second_call.kwargs["json"]["model"], "openrouter/free")

    @patch("ash_assistant.requests.post")
    def test_endpoint_accepts_api_v1_base_url(self, post: Mock) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {
            "choices": [{"message": {"content": "Hello."}}]
        }
        post.return_value = response

        ash_assistant.ask_openrouter(
            "Hello",
            "test-key",
            "https://openrouter.ai/api/v1/",
            ash_assistant.FREE_MODELS[0],
            context="",
        )

        self.assertEqual(
            post.call_args.args[0],
            "https://openrouter.ai/api/v1/chat/completions",
        )


if __name__ == "__main__":
    unittest.main()
