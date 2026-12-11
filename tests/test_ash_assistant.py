import math
import struct
import tempfile
import threading
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import ash_assistant
import database
import speech_recognition as sr


class AshAssistantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database_path = database.DB_PATH
        database.DB_PATH = Path(self.temporary_directory.name) / "planner.db"
        database.initialize_database()

    def tearDown(self) -> None:
        database.DB_PATH = self.original_database_path
        self.temporary_directory.cleanup()

    def test_voice_enabled_defaults_on_and_persists_after_database_init(self) -> None:
        self.assertEqual(database.get_settings()["ash_voice_enabled"], "1")
        self.assertEqual(
            database.get_settings()["gemini_model"],
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
        )
        self.assertEqual(
            database.get_settings()["ash_direct_conversation_enabled"], "0"
        )
        self.assertEqual(database.get_settings()["hold_to_talk_key"], "rcontrol")
        self.assertEqual(database.get_settings()["mic_sensitivity"], "1.0")
        self.assertEqual(database.get_settings()["start_with_windows"], "0")
        self.assertEqual(
            database.get_settings()["assistant_voice"],
            ash_assistant.VOICE_NABANITA,
        )
        self.assertEqual(
            database.get_settings()["elevenlabs_voice_id"],
            ash_assistant.DEFAULT_ELEVENLABS_VOICE_ID,
        )

        database.set_settings(
            {
                "ash_voice_enabled": 0,
                "ash_direct_conversation_enabled": 1,
                "gemini_model": "gemini-3.8-flash",
            }
        )
        database.initialize_database()

        self.assertEqual(database.get_settings()["ash_voice_enabled"], "0")
        self.assertEqual(
            database.get_settings()["ash_direct_conversation_enabled"], "1"
        )
        self.assertEqual(
            database.get_settings()["gemini_model"],
            "gemini-3.5-flash-lite",
        )

    def test_gemini_key_uses_trimmed_sqlite_value_when_keyring_is_stale(self) -> None:
        ash_assistant.save_gemini_api_key("  fresh-key  ")

        with patch(
            "ash_assistant._keyring_module"
        ) as keyring_module:
            keyring_module.return_value.get_password.return_value = "stale-key"
            self.assertEqual(ash_assistant.get_gemini_api_key(), "fresh-key")

        self.assertEqual(database.get_settings()["gemini_api_key"], "fresh-key")

    def test_gemini_key_save_falls_back_to_sqlite_when_keyring_fails(self) -> None:
        with patch(
            "ash_assistant._keyring_module",
            side_effect=RuntimeError("credential manager unavailable"),
        ):
            ash_assistant.save_gemini_api_key("  sqlite-key  ")

        self.assertEqual(ash_assistant.get_gemini_api_key(), "sqlite-key")

    def test_database_migration_removes_obsolete_provider_settings(self) -> None:
        database.set_settings(
            {
                "ai_provider": "legacy",
                "openrouter_base_url": "https://legacy.invalid",
                "openrouter_model": "legacy-model",
            }
        )

        database.initialize_database()

        settings = database.get_settings()
        self.assertNotIn("ai_provider", settings)
        self.assertNotIn("openrouter_base_url", settings)
        self.assertNotIn("openrouter_model", settings)

    def test_schedule_context_includes_full_week_tasks_and_recent_notes(self) -> None:
        today = date(2026, 11, 29)
        database.create_task("Due today", today.isoformat(), category="Assignment")
        database.create_task(
            "Upcoming exam",
            (today + timedelta(days=2)).isoformat(),
            category="Exam",
        )
        study_task_id = database.create_task(
            "Study block task",
            (today + timedelta(days=2)).isoformat(),
            priority="Medium",
            category="Homework",
        )
        database.replace_schedule(
            [
                {
                    "task_id": study_task_id,
                    "start_time": datetime.combine(
                        today + timedelta(days=1), time(15, 0)
                    ).isoformat(),
                    "end_time": datetime.combine(
                        today + timedelta(days=1), time(16, 0)
                    ).isoformat(),
                }
            ]
        )
        database.create_task(
            "Later assignment",
            (today + timedelta(days=4)).isoformat(),
            category="Assignment",
            priority="High",
            course="Biology",
            teacher="Dr. Rahman",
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
        database.add_weekly_class(
            "Saturday lab",
            "Teacher Saturday",
            "",
            5,
            "16:00",
            "17:00",
        )
        exam_day = today + timedelta(days=10)
        database.add_weekly_class(
            "Final exam",
            "Dr. Islam",
            "",
            exam_day.weekday(),
            "19:00",
            "20:00",
            specific_date=exam_day,
            event_type="exam",
            recurrence="One-time (Specific Date)",
        )
        database.add_class_note("Review chapter two")

        context = ash_assistant.build_schedule_context(
            datetime.combine(today, time(9, 5), tzinfo=ZoneInfo("Asia/Dhaka"))
        )

        self.assertIn("Sunday, November 29, 2026", context)
        self.assertIn("Current local time: 09:05:00 AM Asia/Dhaka", context)
        self.assertIn("Today's class", context)
        self.assertIn("Due today", context)
        self.assertIn("Due today: Due today", context)
        self.assertIn("Upcoming exam", context)
        self.assertIn("Study block task", context)
        self.assertIn("15:00–16:00", context)
        self.assertIn("Final exam", context)
        self.assertIn("Later assignment", context)
        self.assertIn("priority High", context)
        self.assertIn("course Biology", context)
        self.assertIn("teacher Dr. Rahman", context)
        self.assertIn("Saturday through Friday", context)
        self.assertIn("Saturday:", context)
        self.assertIn("Friday:", context)
        self.assertIn("Teacher Saturday", context)
        self.assertIn("Fixed", context)
        self.assertIn("Custom", context)
        self.assertNotIn("Recent quick notes", context)
        self.assertIn("09:05–17:00", context)

    def test_schedule_context_includes_completed_tasks_and_deadline_urgency(self) -> None:
        today = datetime.now(ZoneInfo("Asia/Dhaka"))
        database.create_task(
            "Urgent assignment",
            today.date().isoformat(),
            priority="High",
            category="Assignment",
        )
        database.create_task(
            "Overdue revision",
            (today.date() - timedelta(days=1)).isoformat(),
            priority="Medium",
        )
        database.create_task("Finished revision", None, status="Done")

        with patch.object(
            database,
            "get_tasks",
            return_value=[
                {
                    "id": 1,
                    "title": "Urgent assignment",
                    "deadline": today.date().isoformat(),
                    "priority": "High",
                    "status": "Pending",
                    "category": "Assignment",
                    "course": "",
                    "teacher": "",
                    "completed_at": None,
                },
                {
                    "id": 2,
                    "title": "Overdue revision",
                    "deadline": (today.date() - timedelta(days=1)).isoformat(),
                    "priority": "Medium",
                    "status": "Pending",
                    "category": "Homework",
                    "course": "",
                    "teacher": "",
                    "completed_at": None,
                },
                {
                    "id": 3,
                    "title": "Finished revision",
                    "deadline": None,
                    "priority": "Medium",
                    "status": "Done",
                    "category": "Homework",
                    "course": "",
                    "teacher": "",
                    "completed_at": today.date().isoformat() + "T08:00:00",
                },
            ],
        ):
            context = ash_assistant.build_schedule_context(today)

        self.assertIn("Tasks completed today:", context)
        self.assertIn("Finished revision", context)
        self.assertIn("Due today: Urgent assignment", context)
        self.assertIn("Overdue: Overdue revision", context)

    def test_schedule_context_includes_exact_next_seven_calendar_dates(self) -> None:
        context = ash_assistant.build_schedule_context(
            datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka"))
        )

        self.assertIn("Today: Tuesday, December 1, 2026", context)
        self.assertIn("Tomorrow: Wednesday, December 2, 2026", context)
        self.assertIn("Thursday: Thursday, December 3, 2026", context)
        self.assertIn("Exact calendar mapping for the next 7 dates", context)
        self.assertIn("No classes or study blocks are scheduled", context)
        self.assertNotIn("08:00–22:00", context)

    def test_schedule_context_uses_full_day_after_latest_event_free_slot(self) -> None:
        target_day = date(2026, 12, 11)
        late_event = {
            "course": "Evening class",
            "teacher": "",
            "start_time": "19:00",
            "end_time": "20:30",
            "all_day": False,
        }
        with (
            patch("ash_assistant.database.get_weekly_classes", return_value=[]),
            patch("ash_assistant.database.get_tasks", return_value=[]),
            patch(
                "ash_assistant.database.get_classes_for_day",
                side_effect=lambda day: [late_event] if day == target_day else [],
            ),
            patch("ash_assistant.database.get_schedules", return_value=[]),
        ):
            context = ash_assistant.build_schedule_context(
                datetime(2026, 12, 11, 8, 0, tzinfo=ZoneInfo("Asia/Dhaka"))
            )

        self.assertIn("20:30–23:59", context)
        self.assertNotIn("08:00–22:00", context)

    def test_target_date_extractor_resolves_bangla_english_and_relative_dates(
        self,
    ) -> None:
        now = datetime(2026, 12, 2, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka"))
        expected = date(2026, 12, 3)
        for question in (
            "৩ তারিখ",
            "৩ ডিসেম্বর",
            "3 tarik",
            "3 december",
            "dec 3",
            "3rd",
            "কাল",
            "kal ki routine",
            "আগামীকাল",
            "tomorrow",
            "বৃহস্পতিবার",
            "Thursday",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    ash_assistant.extract_target_date(question, now),
                    expected,
                )
        self.assertEqual(
            ash_assistant.extract_target_date("আজ", now),
            date(2026, 12, 2),
        )
        self.assertEqual(
            ash_assistant.extract_target_date("ajke routine", now),
            date(2026, 12, 2),
        )
        self.assertEqual(
            ash_assistant.extract_target_date("day after tomorrow", now),
            date(2026, 12, 4),
        )
        self.assertEqual(
            ash_assistant.extract_target_date("porshu class", now),
            date(2026, 12, 4),
        )
        self.assertEqual(
            ash_assistant.extract_target_date("১ তারিখ", now),
            date(2027, 1, 1),
        )
        self.assertEqual(
            ash_assistant.extract_target_date("next Thursday", now),
            date(2026, 12, 3),
        )
        self.assertIsNone(ash_assistant.extract_target_date("How are you?", now))

    def test_target_date_extractor_resolves_bangla_ordinal_dates(self) -> None:
        now = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka"))
        for question in (
            "5 শে ডিসেম্বর",
            "৫শে ডিসেম্বর",
            "৫ই ডিসেম্বর",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    ash_assistant.extract_target_date(question, now),
                    date(2026, 12, 5),
                )
        for question, expected in (
            ("১লা", date(2027, 1, 1)),
            ("২রা", date(2027, 1, 2)),
            ("৩রা", date(2027, 1, 3)),
            ("৪ঠা", date(2027, 1, 4)),
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    ash_assistant.extract_target_date(question, now),
                    expected,
                )

    def test_past_target_date_includes_weekly_and_exact_one_time_classes(
        self,
    ) -> None:
        now = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka"))
        target_day = ash_assistant.extract_target_date(
            "5 শে ডিসেম্বরের ক্লাস",
            now,
        )
        self.assertEqual(target_day, date(2026, 12, 5))
        if target_day is None:
            self.fail("Bangla ordinal date was not resolved.")

        database.add_weekly_class(
            "One-time Saturday review",
            "Teacher One",
            "Room 1",
            target_day.weekday(),
            "12:00",
            "12:30",
            specific_date=target_day,
            recurrence="once",
        )
        database.add_weekly_class(
            "One-time Sunday review",
            "Teacher Two",
            "Room 2",
            6,
            "12:00",
            "12:30",
            specific_date=date(2026, 12, 6),
            recurrence="once",
        )

        events, _ = ash_assistant._local_schedule_events(target_day)
        event_titles = [event["title"] for event in events]
        self.assertIn("Computer Vision and Image Processing", event_titles)
        self.assertIn("Artificial Intelligence", event_titles)
        self.assertIn("One-time Saturday review", event_titles)
        self.assertNotIn("One-time Sunday review", event_titles)

        target_context = ash_assistant._build_target_date_context(target_day)
        self.assertIn("Computer Vision and Image Processing", target_context)
        self.assertIn("Artificial Intelligence", target_context)
        self.assertIn("One-time Saturday review", target_context)
        self.assertNotIn("One-time Sunday review", target_context)

    def test_checkin_reply_and_duration_parsers_cover_bangla_and_english(self) -> None:
        self.assertIs(ash_assistant.classify_task_completion("হ্যাঁ, হয়ে গেছে"), True)
        self.assertIs(ash_assistant.classify_task_completion("না, শেষ হয়নি"), False)
        self.assertIs(ash_assistant.classify_task_completion("not done yet"), False)
        self.assertIsNone(ash_assistant.classify_task_completion("maybe later"))
        self.assertEqual(
            ash_assistant.parse_duration_minutes("আরও ৩০ মিনিট লাগবে"),
            30,
        )
        self.assertEqual(ash_assistant.parse_duration_minutes("১ ঘণ্টা"), 60)
        self.assertEqual(ash_assistant.parse_duration_minutes("half an hour"), 30)
        self.assertEqual(ash_assistant.parse_duration_minutes("20 minutes"), 20)
        self.assertIsNone(ash_assistant.parse_duration_minutes("আরও একটু সময়"))

    def test_voice_intent_classification_sends_current_schedule_inventory(self) -> None:
        now = datetime(2026, 12, 2, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka"))
        database.create_task("Exam revision", None, category="Study")
        database.add_weekly_class(
            "Thursday class",
            "Teacher",
            "",
            3,
            "10:00",
            "11:00",
            recurrence="Every Week",
            weekdays=[3],
        )
        with patch(
            "ash_assistant.ask_gemini",
            return_value=(
                'Result: {"action":"QUERY_SCHEDULE",'
                '"response":"Thursday class is scheduled."} '
                '{"action":"DELETE_EVERYTHING"} trailing text'
            ),
        ) as ask:
            result = ash_assistant.classify_voice_command(
                "আগামীকাল বৃহস্পতিবারের ক্লাস রুটিন কী?",
                "test-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=now,
            )

        self.assertEqual(result["action"], "QUERY_SCHEDULE")
        self.assertEqual(
            result["response"],
            "Thursday class is scheduled.",
        )
        self.assertTrue(ask.call_args.kwargs["structured_output"])
        self.assertIn("Asia/Dhaka", ask.call_args.kwargs["context"])
        self.assertIn("Exam revision", ask.call_args.kwargs["context"])
        self.assertIn("Thursday class", ask.call_args.kwargs["context"])

    def test_json_extractor_uses_the_first_object_before_trailing_content(self) -> None:
        response = (
            'Model response: {"action":"QUERY_SCHEDULE","response":"first"} '
            '{"action":"ADD_SCHEDULE","title":"second"} trailing text'
        )

        payload = ash_assistant._extract_first_json_object(response)

        self.assertEqual(
            payload,
            {"action": "QUERY_SCHEDULE", "response": "first"},
        )

    def test_unsupported_ai_action_falls_back_to_safe_query(self) -> None:
        question = "আজকের রুটিন কী?"
        with (
            patch(
                "ash_assistant.ask_gemini",
                return_value='{"action":"DELETE_EVERYTHING"}',
            ),
            patch(
                "ash_assistant.build_local_voice_answer",
                return_value="Local schedule answer",
            ),
        ):
            result = ash_assistant.classify_voice_command(
                question,
                "test-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=datetime(2026, 12, 2, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
            )

        self.assertEqual(result["action"], "QUERY_SCHEDULE")
        self.assertEqual(result["response"], "Local schedule answer")

    def test_local_database_answer_checks_saved_task_and_past_incomplete_status(
        self,
    ) -> None:
        target_day = date(2026, 12, 1)
        timezone = ZoneInfo("Asia/Dhaka")
        task_id, schedule_id = database.create_task_with_schedule(
            "Math Practice",
            datetime.combine(target_day, time(17, 0), tzinfo=timezone).isoformat(),
            datetime.combine(target_day, time(17, 30), tzinfo=timezone).isoformat(),
            "Study / Reading",
        )
        database.set_schedule_checkin_status(schedule_id, "incomplete")
        now = datetime(2026, 12, 2, 9, 0, tzinfo=timezone)

        saved_answer = ash_assistant._classify_local_voice_command(
            "আজকের ম্যাথ প্র্যাকটিস কি ডাটাবেজে সেভ আছে?",
            datetime(2026, 12, 1, 9, 0, tzinfo=timezone),
        )
        history_answer = ash_assistant._classify_local_voice_command(
            "গতকাল কোন কাজগুলো কমপ্লিট হয়নি?",
            now,
        )

        self.assertEqual(saved_answer["action"], "QUERY_SCHEDULE")
        self.assertIn("Math Practice", saved_answer["response"])
        self.assertIn("ডাটাবেজে আছে", saved_answer["response"])
        self.assertEqual(history_answer["action"], "QUERY_SCHEDULE")
        self.assertIn("Math Practice", history_answer["response"])
        self.assertIn("সম্পূর্ণ হয়নি", history_answer["response"])
        self.assertEqual(database.get_task(task_id)["status"], "incomplete")

    def test_local_voice_answer_lists_history_and_exact_task_lookup(self) -> None:
        target_day = date(2026, 12, 1)
        timezone = ZoneInfo("Asia/Dhaka")
        _, schedule_id = database.create_task_with_schedule(
            "Math Practice",
            datetime.combine(
                target_day, time(17, 0), tzinfo=timezone
            ).isoformat(),
            datetime.combine(
                target_day, time(17, 30), tzinfo=timezone
            ).isoformat(),
            "Study / Reading",
        )
        database.set_schedule_checkin_status(schedule_id, "incomplete")
        now = datetime(2026, 12, 2, 9, 0, tzinfo=timezone)

        history_answer = ash_assistant.build_local_voice_answer(
            "গতকাল কোন কাজগুলো কমপ্লিট হয়নি?",
            now,
        )
        lookup_answer = ash_assistant.build_local_voice_answer(
            "ম্যাথ প্র্যাকটিস কয়টায়?",
            now,
        )

        self.assertIn("Math Practice", history_answer)
        self.assertIn("সম্পূর্ণ হয়নি", history_answer)
        self.assertIn("Math Practice", lookup_answer)
        self.assertIn("ডাটাবেজে আছে", lookup_answer)
        self.assertIn("অসম্পূর্ণ", lookup_answer)

    def test_task_lookup_reports_the_actual_weekday_and_spoken_time(self) -> None:
        answer = ash_assistant.build_local_voice_answer(
            "১০:২০ থেকে ১১:১০ পর্যন্ত আর্টিফিশিয়াল ইন্টেলিজেন্স আছে?",
            datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
        )

        self.assertIn("না, আজ শুক্রবার", answer)
        self.assertIn("প্রতি শনিবার", answer)
        self.assertIn(
            "সকাল দশটা বিশ মিনিট থেকে এগারোটা দশ মিনিট",
            answer,
        )
        self.assertNotIn("১০:২০", answer)
        self.assertNotIn("১১:১০", answer)

    def test_task_lookup_confirms_a_class_scheduled_for_today(self) -> None:
        today = date(2026, 12, 11)
        database.add_weekly_class(
            "Compiler Design",
            "Teacher",
            "",
            today.weekday(),
            "10:20",
            "11:10",
        )

        answer = ash_assistant.build_local_voice_answer(
            "10:20 থেকে 11:10 পর্যন্ত Compiler Design আছে?",
            datetime.combine(today, time(9, 0), tzinfo=ZoneInfo("Asia/Dhaka")),
        )

        self.assertIn("হ্যাঁ, আজ শুক্রবার", answer)
        self.assertNotIn("না, আজ শুক্রবার", answer)

    def test_generic_class_presence_question_is_not_a_named_task_lookup(self) -> None:
        self.assertFalse(
            ash_assistant._is_specific_task_lookup_question(
                "আজকে আমার ক্লাস আছে?"
            )
        )
        self.assertFalse(
            ash_assistant._is_specific_task_lookup_question("ক্লাস আছে কি?")
        )
        self.assertTrue(
            ash_assistant._is_specific_task_lookup_question(
                "আর্টিফিশিয়াল ইন্টেলিজেন্স আছে?"
            )
        )

    def test_voice_classifier_sends_complete_history_inventory_to_gemini(self) -> None:
        target_day = date(2026, 12, 1)
        timezone = ZoneInfo("Asia/Dhaka")
        task_id, schedule_id = database.create_task_with_schedule(
            "Missed reading",
            datetime.combine(target_day, time(18, 0), tzinfo=timezone).isoformat(),
            datetime.combine(target_day, time(18, 30), tzinfo=timezone).isoformat(),
            "Study / Reading",
        )
        database.set_schedule_checkin_status(schedule_id, "incomplete")
        with patch(
            "ash_assistant.ask_gemini",
            return_value='{"action":"QUERY_SCHEDULE","response":"Missed reading"}',
        ) as ask:
            response = ash_assistant.classify_voice_command(
                "গতকাল কোন কাজগুলো কমপ্লিট হয়নি?",
                "test-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=datetime(2026, 12, 2, 9, 0, tzinfo=timezone),
            )

        self.assertEqual(response["action"], "QUERY_SCHEDULE")
        self.assertTrue(ask.call_args.kwargs["structured_output"])
        inventory = ask.call_args.kwargs["context"]
        self.assertIn("Missed reading", inventory)
        self.assertIn('"status":"incomplete"', inventory)
        self.assertIn('"task_history"', inventory)
        self.assertEqual(database.get_task(task_id)["status"], "incomplete")

    def test_completion_phrase_matches_bangla_title_and_spoken_time_without_gemini(
        self,
    ) -> None:
        target_day = date(2026, 12, 9)
        timezone = ZoneInfo("Asia/Dhaka")
        task_id, _ = database.create_task_with_schedule(
            "Math Practice",
            datetime.combine(target_day, time(17, 40), tzinfo=timezone).isoformat(),
            datetime.combine(target_day, time(18, 0), tzinfo=timezone).isoformat(),
            "Study",
        )
        utterance = (
            "স্যার আজকে 5:40 মিনিট থেকে 6:00 টা পর্যন্ত "
            "যে ম্যাথ প্রাকটিস টা ছিল সেটা কমপ্লিট হয়েছে"
        )
        with patch("ash_assistant.ask_gemini") as ask:
            result = ash_assistant.classify_voice_command(
                utterance,
                "",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=datetime(2026, 12, 9, 18, 1, tzinfo=timezone),
            )

        self.assertEqual(result["action"], "MARK_COMPLETE")
        self.assertEqual(result["task_id"], task_id)
        self.assertEqual(result["display_title"], "ম্যাথ প্র্যাকটিস")
        self.assertEqual(result["target_date"], target_day.isoformat())
        self.assertFalse(ask.called)
        self.assertTrue(ash_assistant.is_voice_mutation_request(utterance))
        self.assertEqual(
            ash_assistant._spoken_clock_times(
                "বিকেল 5:40 থেকে সন্ধ্যা 6:00"
            ),
            [(5, 40, "PM"), (6, 0, "PM")],
        )

    def test_completion_matches_stt_misheard_meeting_by_category_and_date(
        self,
    ) -> None:
        target_day = date(2026, 12, 11)
        timezone = ZoneInfo("Asia/Dhaka")
        task_id, _ = database.create_task_with_schedule(
            "মিনিট রায়ান স্যারের সঙ্গে মিটিং",
            datetime.combine(
                target_day, time(14, 0), tzinfo=timezone
            ).isoformat(),
            datetime.combine(
                target_day, time(14, 30), tzinfo=timezone
            ).isoformat(),
            "Work / Project",
        )

        result = ash_assistant.classify_voice_command(
            "আমি মিনিট ট্রান্সফারের সঙ্গে আজকের মিটিংটা সম্পন্ন করেছি",
            "",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            now=datetime(2026, 12, 11, 15, 0, tzinfo=timezone),
        )

        self.assertEqual(result["action"], "MARK_COMPLETE")
        self.assertEqual(result["match_status"], "matched")
        self.assertEqual(result["task_id"], task_id)

    def test_completion_uses_fuzzy_token_similarity_for_small_typos(self) -> None:
        target_day = date(2026, 12, 11)
        timezone = ZoneInfo("Asia/Dhaka")
        task_id, _ = database.create_task_with_schedule(
            "Rayan meeting",
            datetime.combine(
                target_day, time(14, 0), tzinfo=timezone
            ).isoformat(),
            datetime.combine(
                target_day, time(14, 30), tzinfo=timezone
            ).isoformat(),
            "Work / Project",
        )

        result = ash_assistant.classify_voice_command(
            "I finished the Ryan meeting today",
            "",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            now=datetime(2026, 12, 11, 15, 0, tzinfo=timezone),
        )

        self.assertEqual(result["match_status"], "matched")
        self.assertEqual(result["task_id"], task_id)

    def test_cancel_matches_misheard_meeting_by_category_and_date(self) -> None:
        target_day = date(2026, 12, 11)
        timezone = ZoneInfo("Asia/Dhaka")
        _, schedule_id = database.create_task_with_schedule(
            "মিনিট রায়ান স্যারের সঙ্গে মিটিং",
            datetime.combine(
                target_day, time(14, 0), tzinfo=timezone
            ).isoformat(),
            datetime.combine(
                target_day, time(14, 30), tzinfo=timezone
            ).isoformat(),
            "Work / Project",
        )

        result = ash_assistant.classify_voice_command(
            "আমি মিনিট ট্রান্সফারের সঙ্গে আজকের মিটিংটা বাতিল করো",
            "",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            now=datetime(2026, 12, 11, 15, 0, tzinfo=timezone),
        )

        self.assertEqual(result["action"], "CANCEL_SCHEDULE")
        self.assertEqual(result["match_status"], "matched")
        self.assertEqual(result["target_id"], schedule_id)

    def test_voice_mutation_detection_does_not_treat_schedule_questions_as_commands(
        self,
    ) -> None:
        self.assertTrue(
            ash_assistant.is_voice_mutation_request("add a study block tomorrow")
        )
        self.assertTrue(
            ash_assistant.is_voice_mutation_request("কাল project meeting cancel করো")
        )
        self.assertFalse(
            ash_assistant.is_voice_mutation_request("What is tomorrow's schedule?")
        )

    def test_target_date_context_lists_only_that_dates_records_first(self) -> None:
        target_day = date(2026, 12, 3)
        class_event = {
            "event_date": None,
            "weekdays": str(target_day.weekday()),
            "weekday": target_day.weekday(),
            "start_time": "09:30",
            "end_time": "11:10",
            "course": "Thursday Compiler",
            "teacher": "Dr. Rahman",
            "location": "Room 2",
            "all_day": False,
            "is_fixed_class": True,
        }
        due_task = {
            "title": "বৃহস্পতিবারের অ্যাসাইনমেন্ট",
            "category": "Assignment",
            "deadline": target_day.isoformat(),
            "priority": "High",
            "status": "Pending",
            "course": "Compiler Design",
            "teacher": "Dr. Rahman",
        }
        history = [
            {
                "id": 1,
                "occurrence_date": target_day.isoformat(),
                "task_id": None,
                "schedule_id": None,
                "class_id": 10,
                "start_time": "09:30",
                "end_time": "11:10",
                "title": "Thursday Compiler",
                "category": "Class / Academic",
                "course": "Thursday Compiler",
                "teacher": "Dr. Rahman",
                "location": "Room 2",
                "status": "pending",
                "is_fixed_class": 1,
            },
            {
                "id": 2,
                "occurrence_date": target_day.isoformat(),
                "task_id": 11,
                "schedule_id": None,
                "class_id": None,
                "start_time": None,
                "end_time": None,
                "title": due_task["title"],
                "category": "Assignment / Deadline",
                "priority": "High",
                "status": "pending",
                "is_fixed_class": 0,
            },
        ]

        def get_tasks(
            include_done: bool = True, on_date: date | None = None
        ) -> list[dict[str, Any]]:
            return (
                [due_task]
                if not include_done and on_date == target_day
                else []
            )

        with (
            patch("ash_assistant.database.get_weekly_classes", return_value=[]),
            patch(
                "ash_assistant.database.get_classes_for_day",
                side_effect=lambda day: [class_event] if day == target_day else [],
            ),
            patch("ash_assistant.database.get_schedules", return_value=[]),
            patch("ash_assistant.database.get_tasks", side_effect=get_tasks),
            patch(
                "ash_assistant.database.get_daily_history",
                side_effect=lambda day: history if day == target_day else [],
            ),
        ):
            context = ash_assistant.build_schedule_context(
                datetime(2026, 12, 2, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
                target_date=target_day,
            )
        target_context = context.split("\n\n", maxsplit=1)[0]

        self.assertTrue(
            target_context.startswith(
                "REQUESTED TARGET DATE: Thursday, December 3, 2026 "
                "(2026-12-03)"
            )
        )
        self.assertIn("Thursday Compiler", target_context)
        self.assertIn("Dr. Rahman", target_context)
        self.assertIn("বৃহস্পতিবারের অ্যাসাইনমেন্ট", target_context)
        self.assertIn("priority High", target_context)
        self.assertNotIn("Wednesday", target_context)
        self.assertIn("Weekly routine (Saturday through Friday)", context)

    @patch("ash_assistant.requests.post")
    def test_gemini_prompt_puts_requested_date_and_exact_records_first(
        self, post: Mock
    ) -> None:
        target_day = date(2026, 12, 3)
        class_event = {
            "event_date": None,
            "weekdays": str(target_day.weekday()),
            "weekday": target_day.weekday(),
            "start_time": "09:30",
            "end_time": "11:10",
            "course": "Thursday Compiler",
            "teacher": "Dr. Rahman",
            "location": "",
            "all_day": False,
            "is_fixed_class": True,
        }
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [
            {"text": "বৃহস্পতিবারের ক্লাস আছে।"}
        ]}}]}
        post.return_value = response

        with (
            patch("ash_assistant.database.get_weekly_classes", return_value=[]),
            patch(
                "ash_assistant.database.get_classes_for_day",
                side_effect=lambda day: [class_event] if day == target_day else [],
            ),
            patch("ash_assistant.database.get_schedules", return_value=[]),
            patch("ash_assistant.database.get_tasks", return_value=[]),
            patch(
                "ash_assistant.database.get_daily_history",
                return_value=[
                    {
                        "id": 1,
                        "occurrence_date": target_day.isoformat(),
                        "task_id": None,
                        "schedule_id": None,
                        "class_id": 10,
                        "start_time": "09:30",
                        "end_time": "11:10",
                        "title": "Thursday Compiler",
                        "category": "Class / Academic",
                        "course": "Thursday Compiler",
                        "teacher": "Dr. Rahman",
                        "location": "",
                        "status": "pending",
                        "is_fixed_class": 1,
                    }
                ],
            ),
        ):
            ash_assistant.ask_gemini(
                "৩ তারিখে আমার ক্লাস কী?",
                "test-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=datetime(2026, 12, 2, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
            )

        system_prompt = post.call_args.kwargs["json"]["systemInstruction"]["parts"][0]["text"]
        self.assertTrue(
            system_prompt.startswith(
                "REQUESTED TARGET DATE: Thursday, December 3, 2026"
            )
        )
        self.assertIn("Thursday Compiler", system_prompt)
        self.assertIn("CRITICAL DATE RULE", system_prompt)
        self.assertIn("answer ONLY for that date", system_prompt)

    def test_bangla_response_cleanup_removes_foreign_script_and_robotic_formatting(
        self,
    ) -> None:
        response = (
            "০২ ডিসেম্বর, উর্মি মাম, Maam ও Sir, बीच में। "
            "রুটিনে চারটি ক্লাস আছে।\n"
            "১. প্রথম ক্লাস।\n"
            "২. দ্বিতীয় ক্লাস।"
        )

        cleaned = ash_assistant.clean_bangla_response(response)

        self.assertEqual(
            cleaned,
            "২ ডিসেম্বর, উর্মি ম্যাম, ম্যাম ও স্যার, মাঝখানে। "
            "মোট চারটি ক্লাস আছে।\n"
            "প্রথমে, প্রথম ক্লাস।\n"
            "এরপর, দ্বিতীয় ক্লাস।",
        )
        self.assertNotRegex(cleaned, r"[\u0900-\u0963\u0965-\u097f]")
        self.assertIn(
            "উর্মি ম্যাম",
            ash_assistant.prepare_text_for_tts(response),
        )
        self.assertIn("২০২৬", ash_assistant.clean_bangla_response("সাল ২০২৬"))
        self.assertEqual(
            ash_assistant.clean_bangla_response("০৫ মিনিট"),
            "৫ মিনিট",
        )

    def test_bangla_cleanup_removes_markdown_and_known_english_fragments(self) -> None:
        cleaned = ash_assistant.clean_bangla_response(
            "**আজকের রুটিনে চারটি ক্লাস আছে।** "
            "personal study mentor। চারটি ক্লাস, four scheduled classes, taken।"
        )

        self.assertNotRegex(cleaned, r"[*_#`]")
        self.assertIn("পার্সোনাল স্টাডি অ্যাসিস্ট্যান্ট।", cleaned)
        self.assertIn("চারটি ক্লাস আছে", cleaned)
        self.assertIn("নেওয়া হয়েছে।", cleaned)
        self.assertNotRegex(cleaned, r"\b(?:personal|scheduled|taken)\b")

    def test_meaningless_and_short_transcripts_are_ignored_except_wake_words(self) -> None:
        for phrase in ("thank you", "you", "bye", "...", "আহ", "হুম", "yes"):
            with self.subTest(phrase=phrase):
                self.assertFalse(ash_assistant._is_meaningful_transcript(phrase))
        for phrase in (
            "Hey Ash",
            "হেয়ার",
            "হেই অ্যাশ",
            "hi ash",
            "he ash",
            "ajke class ache",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant._is_meaningful_transcript(phrase))

    def test_voice_dismissal_commands_are_valid_standalone_intents(self) -> None:
        for phrase in (
            "stop",
            "quiet",
            "shut up",
            "বন্ধ হও",
            "থামো",
            "চুপ করো",
            "Hey Ash, stop!",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant.is_voice_dismissal_command(phrase))
                self.assertTrue(ash_assistant._is_meaningful_transcript(phrase))

        self.assertFalse(
            ash_assistant.is_voice_dismissal_command("please stop the timer")
        )
        for phrase in (
            "exit",
            "exit app",
            "exit studyflow",
            "close app",
            "close studyflow",
            "quit app",
            "এক্সিট",
            "অ্যাপ বন্ধ করো",
            "স্টাডিফ্লো বন্ধ করো",
            "অ্যাপ ক্লোজ করো",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant.is_app_exit_command(phrase))
                self.assertFalse(ash_assistant.is_voice_dismissal_command(phrase))
                self.assertTrue(ash_assistant._is_meaningful_transcript(phrase))

        self.assertFalse(ash_assistant.is_app_exit_command("do not exit app"))
        self.assertFalse(ash_assistant.is_app_exit_command("what does exit mean"))

    def test_open_app_voice_commands_are_valid_standalone_intents(self) -> None:
        for phrase in (
            "open studyflow",
            "studyflow open",
            "open study flow",
            "open interface",
            "show interface",
            "show app",
            "open app",
            "studyflow open koro",
            "interface open koro",
            "স্টাডিফ্লো ওপেন করো",
            "স্টাডি ফ্লো ওপেন করো",
            "ইন্টারফেস ওপেন করো",
            "অ্যাপ ওপেন করো",
            "অ্যাপ দেখাও",
            "সামনে আনো",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant.is_open_app_command(phrase))
                self.assertTrue(ash_assistant._is_meaningful_transcript(phrase))

    def test_follow_up_timeout_is_silent(self) -> None:
        class WaitTimeoutError(Exception):
            pass

        recognizer = Mock()
        recognizer.listen.side_effect = WaitTimeoutError()
        sr_module = SimpleNamespace(WaitTimeoutError=WaitTimeoutError)
        with (
            patch(
                "ash_assistant._speech_recognition_module",
                return_value=sr_module,
            ),
            patch("ash_assistant._wait_for_speech_cooldown", return_value=True),
        ):
            transcript = ash_assistant.listen_after_wake(
                Mock(),
                recognizer,
                threading.Event(),
            )

        self.assertEqual(transcript, "")

    def test_follow_up_capture_discards_repeated_wake_only_transcript(self) -> None:
        recognizer = Mock()
        with (
            patch("ash_assistant._wait_for_speech_cooldown", return_value=True),
            patch(
                "ash_assistant._speech_recognition_module",
                return_value=SimpleNamespace(
                    WaitTimeoutError=type("WaitTimeoutError", (Exception,), {})
                ),
            ),
            patch("ash_assistant._recognize", return_value="Hey Ash, Hey Ash"),
        ):
            transcript = ash_assistant.listen_after_wake(
                Mock(),
                recognizer,
                threading.Event(),
            )

        self.assertEqual(transcript, "")

    def test_follow_up_capture_keeps_question_after_repeated_wake_words(self) -> None:
        recognizer = Mock()
        with (
            patch("ash_assistant._wait_for_speech_cooldown", return_value=True),
            patch(
                "ash_assistant._speech_recognition_module",
                return_value=SimpleNamespace(
                    WaitTimeoutError=type("WaitTimeoutError", (Exception,), {})
                ),
            ),
            patch(
                "ash_assistant._recognize",
                return_value="Hey Ash, Hey Ash, what is my schedule?",
            ),
        ):
            transcript = ash_assistant.listen_after_wake(
                Mock(),
                recognizer,
                threading.Event(),
            )

        self.assertEqual(transcript, "what is my schedule")

    def test_gibberish_and_bangla_hyphen_fragments_fail_transcript_gate(self) -> None:
        self.assertFalse(
            ash_assistant._is_meaningful_transcript("আড়কেতকে, আলোন এ-রা হায়")
        )
        self.assertFalse(
            ash_assistant._is_meaningful_transcript("আড়কেতকে আলোন হায়")
        )
        self.assertTrue(
            ash_assistant._is_meaningful_transcript("আজকের schedule বলো")
        )

    def test_pre_stt_gate_accepts_syllabic_speech_and_rejects_flat_hum(self) -> None:
        sample_rate = 16000
        samples: list[int] = []
        for index in range(sample_rate * 2):
            elapsed = index / sample_rate
            voiced = elapsed % 0.5 < 0.35
            amplitude = 8000 if voiced else 0
            samples.append(
                round(amplitude * math.sin(2 * math.pi * 220 * elapsed))
            )
        speech_audio = SimpleNamespace(
            frame_data=struct.pack(f"<{len(samples)}h", *samples),
            sample_rate=sample_rate,
            sample_width=2,
        )

        self.assertTrue(
            ash_assistant._audio_passes_human_speech_gate(speech_audio, 650)
        )

        hum_samples = [
            round(4000 * math.sin(2 * math.pi * 120 * index / sample_rate))
            for index in range(sample_rate * 2)
        ]
        hum_audio = SimpleNamespace(
            frame_data=struct.pack(f"<{len(hum_samples)}h", *hum_samples),
            sample_rate=sample_rate,
            sample_width=2,
        )
        recognizer = Mock()
        with patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""):
            transcript = ash_assistant._recognize(
                hum_audio, recognizer, groq_api_key=""
            )

        self.assertEqual(transcript, "")
        recognizer.recognize_google.assert_not_called()
        recognizer.recognize_sphinx.assert_not_called()

    def test_short_high_energy_noise_is_rejected_before_transcription(self) -> None:
        sample_rate = 16000
        voiced_count = int(sample_rate * 0.8)
        total_count = int(sample_rate * 1.5)
        samples = [
            round(6000 * math.sin(2 * math.pi * 220 * index / sample_rate))
            for index in range(voiced_count)
        ]
        samples.extend([0] * (total_count - voiced_count))
        audio = SimpleNamespace(
            frame_data=struct.pack(f"<{len(samples)}h", *samples),
            sample_rate=sample_rate,
            sample_width=2,
        )
        recognizer = Mock()
        recognizer.energy_threshold = 650
        transcript = ash_assistant._recognize(audio, recognizer)

        self.assertEqual(transcript, "")
        recognizer.recognize_google.assert_not_called()
        recognizer.recognize_sphinx.assert_not_called()

    def test_hold_to_talk_capture_stops_on_key_release(self) -> None:
        hold_down = threading.Event()
        hold_down.set()
        microphone_lock = threading.Lock()
        reads = 0
        frame = b"\x01\x00" * 1024

        class FakeStream:
            def read(self, _size: int) -> bytes:
                nonlocal reads
                reads += 1
                if reads == 2:
                    hold_down.clear()
                return frame

        source = SimpleNamespace(
            stream=FakeStream(),
            SAMPLE_RATE=16000,
            SAMPLE_WIDTH=2,
            CHUNK=1024,
        )
        recognizer = Mock()
        with patch(
            "ash_assistant._hold_to_talk_transcript",
            return_value="What is my schedule today?",
        ) as transcribe:
            transcript = ash_assistant._capture_hold_to_talk(
                source,
                recognizer,
                hold_down,
                microphone_lock,
                threading.Event(),
                lambda: 0.4,
            )

        self.assertEqual(transcript, "What is my schedule today?")
        self.assertEqual(reads, 2)
        transcribe.assert_called_once()

    def test_hold_to_talk_ignores_short_key_taps(self) -> None:
        source = Mock()
        hold_down = threading.Event()
        hold_down.set()

        transcript = ash_assistant._capture_hold_to_talk(
            source,
            Mock(),
            hold_down,
            threading.Lock(),
            threading.Event(),
            lambda: 0.1,
        )

        self.assertEqual(transcript, "")
        source.stream.read.assert_not_called()

    def test_push_to_talk_opens_mic_only_during_hold_and_records_to_release(self) -> None:
        hold_down = threading.Event()
        hold_down.set()
        frame = b"\x01\x00" * 256
        read_count = 0
        cleanup_order: list[str] = []

        class FakeStream:
            def read(
                self,
                size: int,
                *,
                exception_on_overflow: bool,
            ) -> bytes:
                nonlocal read_count
                self_size.append(size)
                if exception_on_overflow:
                    raise AssertionError("overflow exceptions must be disabled")
                read_count += 1
                if read_count == 16:
                    hold_down.clear()
                return frame

            def stop_stream(self) -> None:
                cleanup_order.append("stop")

            def close(self) -> None:
                cleanup_order.append("close")

        self_size: list[int] = []
        stream = FakeStream()
        audio_interface = Mock()
        audio_interface.open.return_value = stream
        audio_interface.terminate.side_effect = lambda: cleanup_order.append(
            "terminate"
        )
        pyaudio = SimpleNamespace(PyAudio=Mock(return_value=audio_interface), paInt16=8)
        speech_recognition = Mock()
        speech_recognition.AudioData.side_effect = lambda *args: (
            cleanup_order.append("audio_data"),
            "captured audio",
        )[1]

        with (
            patch.dict("sys.modules", {"pyaudio": pyaudio}),
            patch(
                "ash_assistant._speech_recognition_module",
                return_value=speech_recognition,
            ),
            patch(
                "ash_assistant._hold_to_talk_transcript",
                return_value="আজকের রুটিন বলো",
            ) as transcribe,
        ):
            transcript = ash_assistant.record_push_to_talk(
                hold_down,
                lambda: 0.4,
            )

        self.assertEqual(transcript, "আজকের রুটিন বলো")
        self.assertEqual(read_count, 16)
        self.assertEqual(self_size, [256] * 16)
        audio_interface.open.assert_called_once_with(
            format=8,
            channels=1,
            rate=16000,
            input=True,
            frames_per_buffer=1024,
        )
        speech_recognition.AudioData.assert_called_once_with(
            frame * 16,
            16000,
            2,
        )
        transcribe.assert_called_once_with(
            "captured audio",
            speech_recognition.Recognizer.return_value,
        )
        self.assertEqual(
            cleanup_order,
            ["stop", "close", "terminate", "audio_data"],
        )

    def test_push_to_talk_does_not_open_mic_without_a_hold(self) -> None:
        hold_down = threading.Event()
        speech_recognition = Mock()
        pyaudio = SimpleNamespace(PyAudio=Mock(), paInt16=8)
        with (
            patch.dict("sys.modules", {"pyaudio": pyaudio}),
            patch(
                "ash_assistant._speech_recognition_module",
                return_value=speech_recognition,
            ),
        ):
            transcript = ash_assistant.record_push_to_talk(
                hold_down,
                lambda: 0.0,
            )

        self.assertEqual(transcript, "")
        pyaudio.PyAudio.assert_not_called()

    def test_push_to_talk_transcription_uses_bangla_and_an_eight_second_timeout(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.return_value = "আজকের কাজ বলো"
        speech_recognition = SimpleNamespace(
            UnknownValueError=sr.UnknownValueError,
            RequestError=sr.RequestError,
        )
        with (
            patch(
                "ash_assistant._audio_passes_human_speech_gate",
                return_value=True,
            ),
            patch(
                "ash_assistant._speech_recognition_module",
                return_value=speech_recognition,
            ),
            patch("ash_assistant._print_heard") as print_heard,
        ):
            transcript = ash_assistant._hold_to_talk_transcript(
                "captured audio",
                recognizer,
            )

        self.assertEqual(transcript, "আজকের কাজ বলো")
        self.assertEqual(recognizer.operation_timeout, 8.0)
        recognizer.recognize_google.assert_called_once_with(
            "captured audio",
            language="bn-BD",
        )
        print_heard.assert_called_once_with("আজকের কাজ বলো")

    def test_wake_word_extracts_single_sentence_and_accepts_variants(self) -> None:
        self.assertEqual(
            ash_assistant.extract_wake_command(
                "Hey Ash, ajke amr schedule bolo"
            ),
            "ajke amr schedule bolo",
        )
        self.assertEqual(
            ash_assistant.extract_wake_command("হেই অ্যাশ, আজকের কাজ বলো"),
            "আজকের কাজ বলো",
        )
        self.assertEqual(
            ash_assistant.extract_wake_command("Hey Ash, Hey Ash"),
            "",
        )
        self.assertEqual(
            ash_assistant.extract_wake_command(
                "Hey Ash, Hey Ash, tell me my schedule"
            ),
            "tell me my schedule",
        )
        self.assertEqual(ash_assistant.extract_wake_command("he ash"), "")
        for phrase in (
            "he ash",
            "hi ash",
            "হে অ্যাশ",
            "হেই অ্যাশ",
            "হেয়ার",
            "হেয়ার",
            "হে আশ",
            "হেই আশ",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant._has_wake_word(phrase))
        for phrase in ("ash", "aish", "এশ", "অ্যাশ", "হেই", "এই অ্যাশ"):
            with self.subTest(phrase=phrase):
                self.assertFalse(ash_assistant._has_wake_word(phrase))
        self.assertFalse(ash_assistant._has_wake_word("Tell me about my schedule"))

    def test_wake_recognition_uses_single_bangla_google_request(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.return_value = "হেই অ্যাশ আজকের schedule বলো"

        transcript = ash_assistant._recognize_wake_word(object(), recognizer)

        self.assertIn("হেই অ্যাশ", transcript)
        self.assertEqual(
            [call.kwargs["language"] for call in recognizer.recognize_google.call_args_list],
            ["bn-BD"],
        )

    def test_short_exit_command_passes_wake_audio_gate(self) -> None:
        sample_rate = 16000
        voiced_samples = [
            round(
                6000 * math.sin(2 * math.pi * 220 * index / sample_rate)
            )
            for index in range(int(sample_rate * 0.32))
        ]
        samples = voiced_samples + [0] * int(sample_rate * 0.28)
        audio = SimpleNamespace(
            frame_data=struct.pack(f"<{len(samples)}h", *samples),
            sample_rate=sample_rate,
            sample_width=2,
        )
        recognizer = Mock()
        recognizer.energy_threshold = 650
        recognizer.recognize_google.return_value = "stop"

        transcript = ash_assistant._recognize_wake_word(audio, recognizer)

        self.assertEqual(transcript, "stop")
        self.assertTrue(ash_assistant.is_voice_dismissal_command(transcript))

    def test_audio_shorter_than_minimum_is_discarded_before_stt(self) -> None:
        audio = SimpleNamespace(
            frame_data=b"\0" * 12800,
            sample_rate=16000,
            sample_width=2,
        )
        recognizer = Mock()

        with (
            patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""),
            patch("ash_assistant.requests.post") as post,
        ):
            transcript = ash_assistant._recognize(audio, recognizer)

        self.assertEqual(transcript, "")
        recognizer.recognize_google.assert_not_called()
        recognizer.recognize_sphinx.assert_not_called()
        post.assert_not_called()

    def test_foreign_script_and_known_noise_transcripts_are_rejected(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.return_value = "Дякуємо за перегляд!"
        recognizer.recognize_sphinx.return_value = "Thank you for watching"

        with patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""):
            transcript = ash_assistant._recognize(
                object(), recognizer, groq_api_key=""
            )

        self.assertEqual(transcript, "")
        self.assertFalse(ash_assistant._is_valid_stt_transcript("Дякуємо"))
        self.assertFalse(
            ash_assistant._is_valid_stt_transcript("Thank you for watching")
        )
        self.assertFalse(
            ash_assistant._is_valid_stt_transcript(
                "আজকেরা আজকেরা, আজকেরা"
            )
        )

    def test_follow_up_uses_single_bangla_google_request(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.return_value = "আজকের schedule বলো"

        transcript = ash_assistant._recognize(object(), recognizer)

        self.assertEqual(transcript, "আজকের schedule বলো")
        self.assertEqual(
            [call.kwargs["language"] for call in recognizer.recognize_google.call_args_list],
            ["bn-BD"],
        )

    @patch("ash_assistant.requests.post")
    def test_groq_whisper_is_used_after_google_cannot_transcribe(
        self, post: Mock
    ) -> None:
        recognizer = Mock()
        recognizer.recognize_google.side_effect = [
            sr.UnknownValueError(),
            sr.UnknownValueError(),
        ]
        audio = Mock()
        audio.get_wav_data.return_value = b"wav audio"
        observed_upload: dict[str, bytes] = {}
        response = Mock(status_code=200)
        response.json.return_value = {"text": "Hey Ash, ajke schedule bolo"}

        def fake_post(_url: str, **kwargs: Any) -> Mock:
            file_info = kwargs["files"]["file"]
            observed_upload["data"] = file_info[1].read()
            return response

        post.side_effect = fake_post
        with patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""):
            transcript = ash_assistant._recognize(
                audio, recognizer, groq_api_key="gsk-test"
            )

        self.assertEqual(transcript, "Hey Ash, ajke schedule bolo")
        self.assertEqual(observed_upload["data"], b"wav audio")
        self.assertEqual(
            post.call_args.args[0],
            "https://api.groq.com/openai/v1/audio/transcriptions",
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"], "Bearer gsk-test"
        )
        self.assertEqual(
            post.call_args.kwargs["data"],
            {
                "model": "whisper-large-v3-turbo",
                "language": "bn",
                "temperature": 0.0,
                "prompt": (
                    "Hey Ash, schedule, class, assignment, আজকের শিডিউল, রুটিন"
                ),
            },
        )

    @patch("ash_assistant.requests.post")
    def test_repetitive_groq_transcript_is_rejected(self, post: Mock) -> None:
        recognizer = Mock()
        recognizer.recognize_google.side_effect = sr.UnknownValueError()
        recognizer.recognize_sphinx.side_effect = sr.UnknownValueError()
        response = Mock(status_code=200)
        response.json.return_value = {
            "text": "আপনি বলেছেন আজকেরা আজকেরা আজকেরা"
        }
        post.return_value = response

        with patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "repetition"):
                ash_assistant._recognize(
                    Mock(get_wav_data=Mock(return_value=b"wav audio")),
                    recognizer,
                    groq_api_key="gsk-test",
                )

        self.assertEqual(recognizer.recognize_google.call_count, 1)

    def test_offline_pocketsphinx_is_used_after_google_request_errors(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.side_effect = sr.RequestError(
            "Google endpoint unavailable"
        )
        recognizer.recognize_sphinx.return_value = "hey ash check schedule"

        with (
            patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""),
            self.assertLogs("ash_assistant", level="WARNING") as logs,
        ):
            transcript = ash_assistant._recognize(
                object(), recognizer, groq_api_key=""
            )

        self.assertEqual(transcript, "hey ash check schedule")
        self.assertIn("RequestError", "\n".join(logs.output))
        self.assertIn("Google endpoint unavailable", "\n".join(logs.output))

    def test_unintelligible_audio_returns_empty_without_network_error(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.side_effect = sr.UnknownValueError()
        recognizer.recognize_sphinx.side_effect = sr.UnknownValueError()

        with patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""):
            transcript = ash_assistant._recognize(
                object(), recognizer, groq_api_key=""
            )

        self.assertEqual(transcript, "")

    def test_listener_does_not_show_toast_for_unintelligible_audio(self) -> None:
        stop_event = threading.Event()
        recognizer = Mock()
        recognition_calls = 0

        def cannot_understand(_audio: object, language: str) -> str:
            nonlocal recognition_calls
            self.assertEqual(language, "bn-BD")
            recognition_calls += 1
            if recognition_calls == 2:
                stop_event.set()
            raise sr.UnknownValueError()

        recognizer.recognize_google.side_effect = cannot_understand
        recognizer.recognize_sphinx.side_effect = sr.UnknownValueError()
        source = SimpleNamespace(stream=Mock())

        class FakeMicrophone:
            def __init__(self, sample_rate: int) -> None:
                self.sample_rate = sample_rate

            def __enter__(self) -> SimpleNamespace:
                return source

            def __exit__(self, *_args: object) -> bool:
                return False

        speech_module = SimpleNamespace(
            Recognizer=Mock(return_value=recognizer),
            Microphone=FakeMicrophone,
            WaitTimeoutError=type("WaitTimeoutError", (Exception,), {}),
            UnknownValueError=sr.UnknownValueError,
            RequestError=sr.RequestError,
        )
        heard = Mock()
        with (
            patch.dict("sys.modules", {"speech_recognition": speech_module}),
            patch("ash_assistant._get_groq_stt_key_for_fallback", return_value=""),
        ):
            ash_assistant.listen_for_wake_word(
                stop_event,
                threading.Event(),
                threading.Lock(),
                Mock(),
                Mock(),
                heard,
            )

        heard.assert_not_called()

    def test_gemini_endpoint_uses_fixed_google_api_origin(self) -> None:
        self.assertEqual(
            ash_assistant.google_gemini_generate_content_url(
                "models/gemini-3.8-flash"
            ),
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
        )

    def test_selected_gemini_model_is_tried_first(self) -> None:
        self.assertEqual(
            ash_assistant.get_google_gemini_model_chain("gemini-3.8-flash"),
            [
                "gemini-3.8-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.6-flash",
            ],
        )

    @patch("ash_assistant.get_google_gemini_model_chain")
    @patch("ash_assistant.requests.post")
    def test_google_gemini_uses_native_endpoint_and_key_header(
        self, post: Mock, model_chain: Mock
    ) -> None:
        successful = Mock(status_code=200)
        successful.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": "Your next class is tomorrow."}]
                    }
                }
            ]
        }
        post.return_value = successful
        model_chain.return_value = [ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL]

        answer = ash_assistant.ask_gemini(
            "What classes do I have?",
            "gemini-key",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            context="Test schedule",
        )

        self.assertEqual(answer, "Your next class is tomorrow.")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(
            post.call_args.args[0],
            ash_assistant.google_gemini_generate_content_url(
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL
            ),
        )
        self.assertEqual(post.call_args.kwargs["params"], {"key": "gemini-key"})
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-goog-api-key"], "gemini-key")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("HTTP-Referer", headers)
        self.assertNotIn("X-Title", headers)
        first_payload = post.call_args.kwargs["json"]
        self.assertIn(
            "Test schedule",
            first_payload["systemInstruction"]["parts"][0]["text"],
        )
        self.assertEqual(
            first_payload["contents"][0]["parts"][0]["text"],
            "What classes do I have?",
        )
        self.assertEqual(
            first_payload["generationConfig"],
            {
                "temperature": 0.6,
                "maxOutputTokens": 450,
            },
        )
        self.assertEqual(
            post.call_args.kwargs["timeout"],
            (4, 8),
        )
        model_chain.assert_called_once_with(ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL)

    @patch("ash_assistant.get_google_gemini_model_chain")
    @patch("ash_assistant.requests.post")
    def test_voice_intent_uses_one_gemini_model_with_a_short_timeout(
        self, post: Mock, model_chain: Mock
    ) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": '{"action":"QUERY_SCHEDULE"}'}]}}
            ]
        }
        post.return_value = response
        model_chain.return_value = [
            "gemini-3.5-flash-lite",
            "gemini-3.8-flash",
            "gemini-3.6-flash",
        ]

        result = ash_assistant._ask_google_gemini(
            "আজকের রুটিন কী?",
            "gemini-key",
            "gemini-3.5-flash-lite",
            "Return JSON.",
            structured_output=True,
        )

        self.assertEqual(result, '{"action":"QUERY_SCHEDULE"}')
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["timeout"], (2, 4))

    @patch("ash_assistant.requests.post")
    def test_test_api_key_reports_connection_and_sends_key_in_header_and_query(
        self, post: Mock
    ) -> None:
        post.return_value = Mock(status_code=200)

        connected, detail = ash_assistant.test_google_gemini_api_key(
            "  api-key  ", "gemini-3.5-flash-lite"
        )

        self.assertTrue(connected)
        self.assertEqual(detail, "✓ Connected to gemini-3.5-flash-lite")
        self.assertEqual(post.call_args.kwargs["params"], {"key": "api-key"})
        self.assertEqual(
            post.call_args.kwargs["headers"]["x-goog-api-key"], "api-key"
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"],
            "Hi",
        )

    @patch("ash_assistant.requests.post")
    def test_test_api_key_reports_google_error_code_and_reason(
        self, post: Mock
    ) -> None:
        response = Mock(status_code=400, reason="Bad Request")
        response.json.return_value = {
            "error": {
                "code": 400,
                "message": "API key not valid. Please pass a valid API key.",
                "status": "INVALID_ARGUMENT",
            }
        }
        post.return_value = response

        connected, detail = ash_assistant.test_google_gemini_api_key(
            "invalid-key", "gemini-3.5-flash-lite"
        )

        self.assertFalse(connected)
        self.assertIn("HTTP 400 API_KEY_INVALID", detail)
        self.assertIn("API key not valid", detail)

    @patch("ash_assistant.requests.post")
    def test_google_gemini_rate_limit_uses_local_fallback_without_groq_key(
        self, post: Mock
    ) -> None:
        rate_limited = Mock(status_code=429, reason="Too Many Requests")
        rate_limited.text = '{"error":"rate limit"}'
        post.return_value = rate_limited

        with (
            patch("ash_assistant.get_groq_stt_key", return_value=""),
            patch(
                "ash_assistant.build_local_schedule_response",
                return_value="আজকের স্থানীয় সময়সূচি।",
            ) as local_response,
        ):
            with self.assertLogs("ash_assistant", level="WARNING") as logs:
                answer = ash_assistant.ask_gemini(
                    "What classes do I have today?",
                    "gemini-key",
                    ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                    context="Test schedule",
                )

        post.assert_called_once()
        local_response.assert_called_once()
        self.assertEqual(answer, "আজকের স্থানীয় সময়সূচি।")
        self.assertIn("HTTP 429 QUOTA_EXCEEDED", "\n".join(logs.output))

    @patch("ash_assistant.requests.post")
    def test_google_gemini_network_error_uses_groq_chat_backup(
        self, post: Mock
    ) -> None:
        groq_response = Mock(status_code=200)
        groq_response.json.return_value = {
            "choices": [{"message": {"content": "Backup answer"}}]
        }
        post.side_effect = [
            ash_assistant.requests.ReadTimeout("Gemini read timed out"),
            groq_response,
        ]
        with patch(
            "ash_assistant.get_groq_stt_key",
            return_value="  gsk-test  ",
        ):
            answer = ash_assistant.ask_gemini(
                "রুটিন সম্পর্কে বলো",
                "gemini-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                context="Test schedule",
            )

        self.assertEqual(answer, "Backup answer")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            post.call_args_list[0].kwargs["timeout"],
            (4, 8),
        )
        self.assertEqual(
            post.call_args_list[1].args[0],
            ash_assistant.GROQ_CHAT_COMPLETIONS_URL,
        )
        self.assertEqual(
            post.call_args_list[1].args[0],
            "https://api.groq.com/openai/v1/chat/completions",
        )
        self.assertEqual(post.call_args_list[1].kwargs["timeout"], (4, 10))
        self.assertEqual(
            post.call_args_list[1].kwargs["json"]["temperature"], 0.6
        )
        self.assertEqual(
            post.call_args_list[1].kwargs["json"]["max_tokens"], 450
        )
        self.assertEqual(
            post.call_args_list[1].kwargs["json"]["model"],
            "llama-3.3-70b-versatile",
        )
        self.assertEqual(
            post.call_args_list[1].kwargs["headers"]["Authorization"],
            "Bearer gsk-test",
        )

    @patch("ash_assistant.requests.post")
    def test_gemini_unavailable_status_routes_to_groq(self, post: Mock) -> None:
        unavailable = Mock(status_code=503, reason="Service Unavailable")
        unavailable.text = '{"error":"temporarily unavailable"}'
        groq_response = Mock(status_code=200)
        groq_response.json.return_value = {
            "choices": [{"message": {"content": "Backup answer"}}]
        }
        post.side_effect = [unavailable, groq_response]

        with patch("ash_assistant.get_groq_stt_key", return_value="gsk-test"):
            answer = ash_assistant.ask_gemini(
                "রুটিন সম্পর্কে বলো",
                "gemini-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                context="Test schedule",
            )

        self.assertEqual(answer, "Backup answer")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            post.call_args_list[1].kwargs["json"]["messages"][1]["content"],
            "রুটিন সম্পর্কে বলো",
        )

    @patch("ash_assistant.requests.post")
    def test_groq_network_error_falls_back_to_local_schedule_response(
        self, post: Mock
    ) -> None:
        post.side_effect = [
            ash_assistant.requests.ReadTimeout("Gemini read timed out"),
            ash_assistant.requests.ConnectionError("Groq is unreachable"),
        ]
        with (
            patch("ash_assistant.get_groq_stt_key", return_value="gsk-test"),
            patch(
                "ash_assistant.build_local_schedule_response",
                return_value="তোমার আজকের সময়সূচি এখানে আছে।",
            ) as local_response,
        ):
            answer = ash_assistant.ask_gemini(
                "আজকের রুটিন বলো",
                "gemini-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            )

        self.assertEqual(answer, "তোমার আজকের সময়সূচি এখানে আছে।")
        self.assertEqual(post.call_count, 2)
        local_response.assert_called_once()

    def test_pending_summary_question_lists_pending_and_incomplete_tasks(self) -> None:
        database.create_task("Math revision", "2026-12-12")
        database.create_task("Read chapter", "2026-12-13")
        completed_task_id = database.create_task("Finished essay", "2026-12-10")
        incomplete_task_id = database.create_task("Missed check-in", "2026-12-11")
        database.set_task_status(completed_task_id, "Done")
        database.set_task_status(incomplete_task_id, "incomplete")

        with patch("ash_assistant.get_groq_stt_key", return_value=""):
            answer = ash_assistant.ask_gemini(
                "কুইক সামারি তে দুইটা পেন্ডিং দেখাচ্ছে এটা আমাকে জানাও কি জন্য হলো",
                "",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            )

        self.assertIn("মোট ৩টি অসম্পন্ন কাজ", answer)
        self.assertIn("২টি পেন্ডিং", answer)
        self.assertIn("১টি অসম্পূর্ণ", answer)
        self.assertIn("Math revision", answer)
        self.assertIn("Read chapter", answer)
        self.assertIn("Missed check-in", answer)
        self.assertNotIn("Finished essay", answer)

    def test_pending_summary_includes_schedule_date_and_spoken_time(self) -> None:
        task_id, _schedule_id = database.create_task_with_schedule(
            "Sleeping time",
            "2026-12-11T05:00:00+06:00",
            "2026-12-11T08:00:00+06:00",
            "Personal / Daily Habit",
        )
        database.set_task_status(task_id, "Pending")

        answer = ash_assistant.build_local_pending_summary_response(
            datetime(2026, 12, 11, 4, 0, tzinfo=ash_assistant.TIMEZONE)
        )

        self.assertIn("Sleeping time", answer)
        self.assertIn("শুক্রবার, ১১ ডিসেম্বর", answer)
        self.assertIn("সকাল ৫টা থেকে ৮টা", answer)

    def test_voice_cancel_classifier_matches_partial_bangla_title_offline(self) -> None:
        task_id, schedule_id = database.create_task_with_schedule(
            "AI Class",
            "2026-12-12T10:00:00+06:00",
            "2026-12-12T11:00:00+06:00",
            "Class / Academic",
        )

        with patch("ash_assistant.ask_gemini") as ask:
            intent = ash_assistant.classify_voice_command(
                "এই ক্লাস সিডিউলে ডিলিট করো",
                "",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=datetime(2026, 12, 11, 9, 0, tzinfo=ash_assistant.TIMEZONE),
            )

        self.assertEqual(intent["action"], "CANCEL_SCHEDULE")
        self.assertEqual(intent["match_status"], "matched")
        self.assertEqual(intent["target_type"], "schedule")
        self.assertEqual(intent["target_id"], schedule_id)
        self.assertEqual(intent["task_id"], task_id)
        ask.assert_not_called()
        for phrase in ("বাদ দাও", "মুছে ফেলো", "ক্যানসেল", "remove"):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant.is_schedule_cancel_request(phrase))

    @patch("ash_assistant.get_google_gemini_model_chain", return_value=["test-model"])
    @patch("ash_assistant.requests.post")
    def test_gemini_retries_invalid_argument_with_minimal_config(
        self, post: Mock, _model_chain: Mock
    ) -> None:
        rejected = Mock(status_code=400, reason="Bad Request")
        rejected.text = (
            '{"error":{"status":"INVALID_ARGUMENT",'
            '"message":"Request contains an invalid argument."}}'
        )
        successful = Mock(status_code=200)
        successful.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": "ঠিক আছে।"}]}}
            ]
        }
        post.side_effect = [rejected, successful]

        answer = ash_assistant._ask_google_gemini(
            "রুটিন বলো",
            "gemini-key",
            "test-model",
            "Test prompt",
            structured_output=True,
        )

        self.assertEqual(answer, "ঠিক আছে।")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            post.call_args_list[0].kwargs["json"]["generationConfig"],
            {
                "temperature": 0.1,
                "maxOutputTokens": 450,
                "responseMimeType": "application/json",
            },
        )
        self.assertEqual(
            post.call_args_list[1].kwargs["json"]["generationConfig"],
            {
                "temperature": 0.1,
                "maxOutputTokens": 450,
                "responseMimeType": "application/json",
            },
        )
        self.assertEqual(
            post.call_args_list[0].args[0],
            post.call_args_list[1].args[0],
        )

    def test_local_schedule_fallback_uses_correct_spelling_for_free_time(self) -> None:
        answer = ash_assistant.build_local_schedule_response(
            "আজকের রুটিন কী?",
            now=datetime(2026, 12, 9, 12, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
            target_date=date(2026, 12, 9),
        )

        self.assertIn("ফাঁকা", answer)

    def test_clean_extracted_title_removes_stt_fillers_and_repairs_ai(self) -> None:
        self.assertEqual(
            ash_assistant.clean_extracted_title("এই ক্লাস সিডিউলে"),
            "এআই ক্লাস",
        )
        self.assertEqual(
            ash_assistant.clean_extracted_title("এ আই ক্লাস সেটা এড করো"),
            "এআই ক্লাস",
        )
        self.assertEqual(
            ash_assistant.clean_extracted_title(
                "৬টা ৪৫ মিনিট রায়ান স্যারের সঙ্গে মিটিং সিডিউলে"
            ),
            "রায়ান স্যারের সঙ্গে মিটিং",
        )

    def test_gemini_add_action_cleans_title_and_infers_category(self) -> None:
        with patch(
            "ash_assistant.ask_gemini",
            return_value=(
                '{"action":"ADD_SCHEDULE",'
                '"title":"মিনিট রায়ান স্যারের সঙ্গে মিটিং সিডিউলে",'
                '"category":"Study","date":"2026-12-11",'
                '"start_time":"06:30","end_time":"06:45",'
                '"priority":"Medium"}'
            ),
        ) as ask:
            intent = ash_assistant.classify_voice_command(
                "রায়ান স্যারের সঙ্গে সকাল ৬টা ৩০ মিনিট থেকে "
                "সকাল ৬টা ৪৫ মিনিট পর্যন্ত সময় আছে?",
                "test-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=datetime(2026, 12, 11, 5, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
            )

        self.assertEqual(intent["title"], "রায়ান স্যারের সঙ্গে মিটিং")
        self.assertEqual(intent["category"], "Work / Project")
        self.assertEqual(intent["recurrence"], "once")
        ask.assert_called_once()

    def test_casual_greeting_is_short_and_does_not_call_gemini(self) -> None:
        with patch("ash_assistant.ask_gemini") as ask:
            response = ash_assistant.classify_voice_command(
                "তুমি আজকে কেমন আছো",
                "test-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=datetime(2026, 12, 11, 9, 0, tzinfo=ash_assistant.TIMEZONE),
            )

        self.assertEqual(response["action"], "QUERY_SCHEDULE")
        self.assertEqual(response["response"].count("!"), 1)
        self.assertNotIn("রুটিন", response["response"])
        ask.assert_not_called()

    def test_local_voice_fallback_parses_add_and_cancel_from_sqlite(self) -> None:
        now = datetime(2026, 12, 9, 12, 0, tzinfo=ZoneInfo("Asia/Dhaka"))
        add_action = ash_assistant._classify_local_voice_command(
            "আগামীকাল বিকেল ৫টা থেকে ৬টা পর্যন্ত প্রজেক্ট মিটিং অ্যাড করো",
            now,
        )
        self.assertEqual(add_action["action"], "ADD_SCHEDULE")
        self.assertEqual(add_action["category"], "Work / Project")
        self.assertEqual(add_action["title"], "প্রজেক্ট মিটিং")
        self.assertEqual(add_action["start_time"], "17:00")
        self.assertEqual(add_action["end_time"], "18:00")
        self.assertEqual(add_action["date"], "2026-12-10")
        english_add_action = ash_assistant._classify_local_voice_command(
            "Add project meeting tomorrow from 5 PM to 6 PM",
            now,
        )
        self.assertEqual(english_add_action["action"], "ADD_SCHEDULE")
        self.assertEqual(english_add_action["start_time"], "17:00")
        self.assertEqual(english_add_action["end_time"], "18:00")
        self.assertEqual(english_add_action["recurrence"], "once")

        weekly_action = ash_assistant._classify_local_voice_command(
            "প্রতি শুক্রবার রাত ৮টা থেকে ৯টা পর্যন্ত মিটিং যোগ করো",
            datetime(2026, 12, 9, 12, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
        )
        self.assertEqual(weekly_action["recurrence"], "weekly")
        self.assertEqual(weekly_action["date"], "2026-12-11")

        scheduled_day = date(2026, 12, 10)
        database.create_task_with_schedule(
            "Project Meeting",
            datetime(2026, 12, 10, 17, 0, tzinfo=ZoneInfo("Asia/Dhaka")).isoformat(),
            datetime(2026, 12, 10, 18, 0, tzinfo=ZoneInfo("Asia/Dhaka")).isoformat(),
            "Project / Work",
        )
        cancel_action = ash_assistant._classify_local_voice_command(
            "কালকের প্রজেক্ট মিটিংটা ক্যানসেল করে দাও",
            now,
        )
        self.assertEqual(cancel_action["action"], "CANCEL_SCHEDULE")
        self.assertEqual(cancel_action["target_title"], "Project Meeting")
        self.assertEqual(cancel_action["target_date"], scheduled_day.isoformat())

    def test_explicit_bangla_add_verb_preempts_class_query_and_gemini(
        self,
    ) -> None:
        utterance = (
            "আজকে সকাল 6 টা থেকে 7 টার ভিতরে আমার একটা ক্লাস আছে "
            "এ আই ক্লাস সেটা এড করো"
        )
        now = datetime(2026, 12, 11, 4, 15, tzinfo=ZoneInfo("Asia/Dhaka"))
        with patch("ash_assistant.ask_gemini") as ask:
            intent = ash_assistant.classify_voice_command(
                utterance,
                "gemini-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=now,
            )

        self.assertEqual(intent["action"], "ADD_SCHEDULE")
        self.assertEqual(intent["title"], "এআই ক্লাস")
        self.assertEqual(intent["category"], "Class / Academic")
        self.assertEqual(intent["date"], "2026-12-11")
        self.assertEqual(intent["start_time"], "06:00")
        self.assertEqual(intent["end_time"], "07:00")
        self.assertTrue(ash_assistant.is_voice_mutation_request(utterance))
        ask.assert_not_called()

    def test_local_schedule_response_uses_spoken_bangla_times(self) -> None:
        target_day = date(2026, 12, 2)
        class_event = {
            "course": "Compiler Design",
            "teacher": "উর্মি ম্যাম",
            "start_time": "09:30",
            "end_time": "11:10",
            "all_day": False,
        }
        with (
            patch(
                "ash_assistant.database.get_classes_for_day",
                return_value=[class_event],
            ),
            patch("ash_assistant.database.get_schedules", return_value=[]),
            patch("ash_assistant.database.get_tasks", return_value=[]),
        ):
            answer = ash_assistant.build_local_schedule_response(
                "আজকের class routine কী?",
                datetime(2026, 12, 2, 8, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
            )

        self.assertIn("বুধবার", answer)
        self.assertIn("২ ডিসেম্বর", answer)
        self.assertIn("সকাল ৯টা ৩০ মিনিট থেকে ১১টা ১০ মিনিট", answer)
        self.assertIn("কম্পাইলার ডিজাইন", answer)
        self.assertIn("ম্যাম", answer)
        self.assertNotRegex(answer, r"[:\-–—]")
        self.assertNotIn("০২ ডিসেম্বর", answer)
        self.assertTrue(ash_assistant.is_schedule_query("ajke amr class ache?"))

    def test_local_schedule_summary_uses_natural_events_and_actual_free_time(
        self,
    ) -> None:
        target_day = date(2026, 12, 11)
        class_event = {
            "course": "এআই ক্লাস",
            "teacher": "",
            "start_time": "06:00",
            "end_time": "06:30",
            "all_day": False,
        }
        meeting = {
            "id": 1,
            "task_id": 1,
            "class_id": None,
            "event_type": "project",
            "start_time": "2026-12-11T06:30:00+06:00",
            "end_time": "2026-12-11T06:45:00+06:00",
            "title": "রায়ান স্যারের সঙ্গে মিটিং",
            "category": "Work / Project",
            "task_teacher": "",
        }
        with (
            patch(
                "ash_assistant.database.get_classes_for_day",
                return_value=[class_event],
            ),
            patch("ash_assistant.database.get_schedules", return_value=[meeting]),
            patch("ash_assistant.database.get_tasks", return_value=[]),
        ):
            answer = ash_assistant.build_local_schedule_response(
                "আজকের class routine কী?",
                datetime(2026, 12, 11, 5, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
                target_date=target_day,
            )

        self.assertIn("সকাল ৬টা থেকে ৬টা ৩০ মিনিট পর্যন্ত এআই ক্লাস রয়েছে", answer)
        self.assertIn(
            "সকাল ৬টা ৩০ মিনিট থেকে ৬টা ৪৫ মিনিট পর্যন্ত "
            "রায়ান স্যারের সঙ্গে মিটিং আছে",
            answer,
        )
        self.assertIn("সকাল ৬টা ৪৫ মিনিটের পর থেকে তোমার বাকি দিনটা ফাঁকা আছে", answer)
        self.assertNotIn("সিডিউলে পড়ার সময় আছে", answer)
        self.assertNotIn("সকাল ৮টা থেকে রাত ১০টা", answer)

    def test_local_schedule_response_uses_requested_numeric_date(self) -> None:
        target_day = date(2026, 12, 3)
        class_event = {
            "course": "Thursday Compiler",
            "teacher": "ড. রহমান",
            "start_time": "09:30",
            "end_time": "11:10",
            "all_day": False,
        }
        due_task = {
            "title": "বৃহস্পতিবারের অ্যাসাইনমেন্ট",
            "category": "Assignment",
            "deadline": target_day.isoformat(),
            "priority": "High",
            "status": "Pending",
        }

        def tasks_for_day(
            include_done: bool = True, on_date: date | None = None
        ) -> list[dict[str, Any]]:
            return [due_task] if not include_done and on_date == target_day else []

        with (
            patch(
                "ash_assistant.database.get_classes_for_day",
                side_effect=lambda day: [class_event] if day == target_day else [],
            ),
            patch("ash_assistant.database.get_schedules", return_value=[]),
            patch("ash_assistant.database.get_tasks", side_effect=tasks_for_day),
        ):
            answer = ash_assistant.build_local_schedule_response(
                "৩ তারিখের routine কী?",
                datetime(2026, 12, 2, 8, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
            )

        self.assertIn("বৃহস্পতিবার", answer)
        self.assertIn("৩ ডিসেম্বর", answer)
        self.assertIn("Thursday Compiler", answer)
        self.assertIn("বৃহস্পতিবারের অ্যাসাইনমেন্ট", answer)
        self.assertNotIn("বুধবার", answer)
        self.assertNotRegex(answer, r"[:\-–—]")

    def test_one_word_command_uses_two_step_prompt(self) -> None:
        self.assertTrue(ash_assistant.needs_follow_up("schedule"))
        self.assertFalse(ash_assistant.needs_follow_up("schedule today"))

    def test_listener_stop_interrupts_next_audio_read(self) -> None:
        stop_event = threading.Event()
        stream = Mock()
        stop_aware_stream = ash_assistant._StopAwareStream(stream, stop_event)
        stream.read.return_value = b"audio"
        self.assertEqual(stop_aware_stream.read(1024), b"audio")

        stop_event.set()
        with self.assertRaises(ash_assistant._WakeListenerStopped):
            stop_aware_stream.read(1024)
        stop_aware_stream.close()
        stop_aware_stream.close()

        stream.close.assert_called_once_with()

    def test_wake_listener_resumes_and_passes_full_command_transcript(self) -> None:
        transcripts = iter(
            (
                "Hey Ash, ajke amr schedule bolo",
                "hi ash, what should I study next",
            )
        )
        stop_event = threading.Event()
        busy_event = threading.Event()
        microphone_lock = threading.Lock()
        recognized = Mock()
        recognized.recognize_google.side_effect = lambda _audio, language: (
            next(transcripts) if language == "bn-BD" else ""
        )
        recognized.listen.return_value = object()
        source = SimpleNamespace(stream=Mock())
        microphone_instances: list[Any] = []

        class FakeMicrophone:
            def __init__(self, sample_rate: int) -> None:
                self.sample_rate = sample_rate
                microphone_instances.append(self)

            def __enter__(self) -> SimpleNamespace:
                return source

            def __exit__(self, *_args: object) -> bool:
                return False

        speech_module = SimpleNamespace(
            Recognizer=Mock(return_value=recognized),
            Microphone=FakeMicrophone,
            WaitTimeoutError=type("WaitTimeoutError", (Exception,), {}),
        )
        received: list[str] = []
        heard: list[str] = []
        opened: list[bool] = []

        def on_wake(_source: object, _recognizer: object, transcript: str) -> None:
            received.append(transcript)
            busy_event.clear()
            if len(received) == 2:
                stop_event.set()

        with (
            patch.dict("sys.modules", {"speech_recognition": speech_module}),
            patch("builtins.print") as print_phrase,
        ):
            ash_assistant.listen_for_wake_word(
                stop_event,
                busy_event,
                microphone_lock,
                on_wake,
                Mock(),
                heard.append,
                on_listening=lambda: opened.append(True),
            )

        self.assertEqual(heard, received)
        self.assertEqual(opened, [True])
        self.assertEqual(print_phrase.call_count, 2)
        self.assertEqual(microphone_instances[0].sample_rate, 16000)
        self.assertEqual(
            recognized.pause_threshold,
            ash_assistant.VOICE_PAUSE_THRESHOLD,
        )
        self.assertEqual(
            recognized.non_speaking_duration,
            ash_assistant.VOICE_NON_SPEAKING_DURATION,
        )
        recognized.adjust_for_ambient_noise.assert_called_once_with(
            source, duration=1.0
        )
        self.assertTrue(recognized.dynamic_energy_threshold)
        self.assertEqual(recognized.energy_threshold, 1250)
        self.assertEqual(
            recognized.dynamic_energy_adjustment_damping,
            ash_assistant.VOICE_DYNAMIC_ENERGY_ADJUSTMENT_DAMPING,
        )
        self.assertEqual(
            recognized.dynamic_energy_ratio,
            ash_assistant.VOICE_DYNAMIC_ENERGY_RATIO,
        )
        self.assertEqual(
            recognized.listen.call_args.kwargs["phrase_time_limit"],
            ash_assistant.VOICE_PHRASE_TIME_LIMIT,
        )
        self.assertEqual(
            recognized.listen.call_args.kwargs["timeout"],
            0.25,
        )
        self.assertEqual(
            received,
            [
                "Hey Ash, ajke amr schedule bolo",
                "hi ash, what should I study next",
            ],
        )

    def test_voice_listener_requires_a_wake_word_even_if_direct_mode_is_set(self) -> None:
        stop_event = threading.Event()
        recognizer = Mock()
        transcripts = iter(("yes", "What should I study today?"))
        recognizer.recognize_google.side_effect = lambda _audio, language: (
            next(transcripts) if language == "bn-BD" else ""
        )
        recognizer.listen.return_value = object()
        source = SimpleNamespace(stream=Mock())

        class FakeMicrophone:
            def __init__(self, sample_rate: int) -> None:
                self.sample_rate = sample_rate

            def __enter__(self) -> SimpleNamespace:
                return source

            def __exit__(self, *_args: object) -> bool:
                return False

        speech_module = SimpleNamespace(
            Recognizer=Mock(return_value=recognizer),
            Microphone=FakeMicrophone,
            WaitTimeoutError=type("WaitTimeoutError", (Exception,), {}),
            UnknownValueError=sr.UnknownValueError,
            RequestError=sr.RequestError,
        )
        received: list[str] = []

        def on_wake(_source: object, _recognizer: object, transcript: str) -> None:
            received.append(transcript)
            stop_event.set()

        with patch.dict("sys.modules", {"speech_recognition": speech_module}):
            ash_assistant.listen_for_wake_word(
                stop_event,
                threading.Event(),
                threading.Lock(),
                on_wake,
                Mock(),
                direct_mode_enabled=lambda: True,
            )

        self.assertEqual(received, [])

    def test_wake_word_is_required_outside_direct_mode(self) -> None:
        stop_event = threading.Event()
        busy_event = threading.Event()
        recognizer = Mock()
        transcripts = iter(
            (
                "হেয়ার",
                "তুমি কি আমাকে শুনতে পারছো",
                "আজকে আমার ক্লাস কয়টায়?",
            )
        )
        recognized_count = 0

        def recognize(_audio: object, language: str) -> str:
            nonlocal recognized_count
            if language != "bn-BD":
                return ""
            recognized_count += 1
            transcript = next(transcripts)
            if recognized_count == 3:
                stop_event.set()
            return transcript

        recognizer.recognize_google.side_effect = recognize
        recognizer.listen.return_value = object()
        source = SimpleNamespace(stream=Mock())

        class FakeMicrophone:
            def __init__(self, sample_rate: int) -> None:
                self.sample_rate = sample_rate

            def __enter__(self) -> SimpleNamespace:
                return source

            def __exit__(self, *_args: object) -> bool:
                return False

        speech_module = SimpleNamespace(
            Recognizer=Mock(return_value=recognizer),
            Microphone=FakeMicrophone,
            WaitTimeoutError=type("WaitTimeoutError", (Exception,), {}),
            UnknownValueError=sr.UnknownValueError,
            RequestError=sr.RequestError,
        )
        received: list[str] = []

        def on_wake(_source: object, _recognizer: object, transcript: str) -> None:
            received.append(transcript)
            busy_event.clear()

        with patch.dict("sys.modules", {"speech_recognition": speech_module}):
            ash_assistant.listen_for_wake_word(
                stop_event,
                busy_event,
                threading.Lock(),
                on_wake,
                Mock(),
            )

        self.assertEqual(received, ["হেয়ার"])

    def test_follow_up_capture_does_not_recalibrate_microphone(self) -> None:
        recognizer = Mock()
        recognizer.listen.return_value = object()
        recognizer.recognize_google.return_value = "ajke schedule bolo"

        result = ash_assistant.listen_after_wake(
            object(),
            recognizer,
            threading.Event(),
        )

        self.assertEqual(result, "ajke schedule bolo")
        recognizer.adjust_for_ambient_noise.assert_not_called()
        self.assertEqual(
            recognizer.pause_threshold,
            ash_assistant.VOICE_PAUSE_THRESHOLD,
        )
        self.assertEqual(
            recognizer.non_speaking_duration,
            ash_assistant.VOICE_NON_SPEAKING_DURATION,
        )
        self.assertEqual(
            recognizer.listen.call_args.kwargs["timeout"],
            ash_assistant.VOICE_FOLLOW_UP_TIMEOUT,
        )
        self.assertEqual(
            recognizer.listen.call_args.kwargs["phrase_time_limit"],
            ash_assistant.VOICE_PHRASE_TIME_LIMIT,
        )

    @patch("ash_assistant.requests.post")
    def test_gemini_falls_back_only_with_configured_models(self, post: Mock) -> None:
        not_found = Mock(status_code=404, reason="Not Found")
        successful = Mock(status_code=200)
        successful.json.return_value = {"candidates": [{"content": {"parts": [
            {"text": "Your next task is to study."}
        ]}}]}
        post.side_effect = [not_found, successful]

        answer = ash_assistant.ask_gemini(
            "What next?",
            "test-key",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            context="Test schedule",
        )

        self.assertEqual(answer, "Your next task is to study.")
        self.assertEqual(post.call_count, 2)
        self.assertTrue(
            all(
                call.args[0].startswith(ash_assistant.GOOGLE_GEMINI_BASE_URL)
                for call in post.call_args_list
            )
        )

    @patch("ash_assistant.requests.post")
    def test_gemini_cleans_bangla_before_returning_for_display(self, post: Mock) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [
            {"text": "০২ ডিসেম্বর, बीच में, উর্মি মাম।"}
        ]}}]}
        post.return_value = response

        answer = ash_assistant.ask_gemini(
            "আগামীকালের রুটিন কী?",
            "test-key",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            context="Test schedule",
        )

        self.assertEqual(answer, "২ ডিসেম্বর, মাঝখানে, উর্মি ম্যাম।")
        self.assertNotRegex(answer, r"[\u0900-\u0963\u0965-\u097f]")

    @patch("ash_assistant.requests.post")
    def test_invalid_gemini_key_falls_back_to_saved_groq_key(self, post: Mock) -> None:
        rejected = Mock(status_code=401, reason="Unauthorized")
        rejected.text = "invalid key"
        groq_response = Mock(status_code=200)
        groq_response.json.return_value = {
            "choices": [{"message": {"content": "Groq still works"}}]
        }
        post.side_effect = [rejected, groq_response]

        with patch("ash_assistant.get_groq_stt_key", return_value="gsk-test"):
            answer = ash_assistant.ask_gemini(
                "Hello",
                "invalid-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                context="",
            )
        self.assertEqual(answer, "Groq still works")

    def test_offline_voice_selects_female_voice_instead_of_default(self) -> None:
        engine = Mock()
        engine.getProperty.return_value = [
            SimpleNamespace(id="david", name="Microsoft David"),
            SimpleNamespace(id="zira", name="Microsoft Zira Desktop"),
        ]

        self.assertTrue(ash_assistant.select_female_pyttsx3_voice(engine))
        engine.setProperty.assert_called_once_with("voice", "zira")

    def test_microphone_sensitivity_updates_energy_threshold(self) -> None:
        try:
            ash_assistant.configure_microphone_sensitivity(2.0)
            self.assertEqual(ash_assistant._mic_energy_threshold(), 250)
            ash_assistant.configure_microphone_sensitivity(0.5)
            self.assertEqual(ash_assistant._mic_energy_threshold(), 1000)
        finally:
            ash_assistant.configure_microphone_sensitivity(1.0)

    def test_calibrated_microphone_threshold_keeps_strict_floor(self) -> None:
        recognizer = SimpleNamespace(
            energy_threshold=100,
            _ash_ambient_energy_threshold=100,
        )
        try:
            ash_assistant.configure_microphone_sensitivity(2.0)
            ash_assistant._apply_microphone_threshold(recognizer)
            self.assertEqual(recognizer.energy_threshold, 650)

            ash_assistant.configure_microphone_sensitivity(0.5)
            ash_assistant._apply_microphone_threshold(recognizer)
            self.assertEqual(recognizer.energy_threshold, 1600)
        finally:
            ash_assistant.configure_microphone_sensitivity(1.0)

    def test_speaking_sets_post_speech_capture_cooldown(self) -> None:
        original_block_until = ash_assistant._VOICE_CAPTURE_BLOCKED_UNTIL
        try:
            with (
                patch("ash_assistant._speak_reply") as speak,
                patch("ash_assistant.stop_speech") as stop_audio,
                patch("ash_assistant.time_module.monotonic", return_value=123.0),
            ):
                ash_assistant.speak_reply("Hello", threading.Event())

            speak.assert_called_once()
            stop_audio.assert_called_once_with()
            self.assertFalse(ash_assistant._VOICE_SPEECH_ACTIVE.is_set())
            self.assertEqual(ash_assistant._VOICE_CAPTURE_BLOCKED_UNTIL, 124.2)
        finally:
            with ash_assistant._VOICE_CAPTURE_LOCK:
                ash_assistant._VOICE_CAPTURE_BLOCKED_UNTIL = original_block_until

    def test_duplicate_speech_request_does_not_queue_another_reply(self) -> None:
        speech_started = threading.Event()
        allow_speech_to_finish = threading.Event()

        def block_speech(_text: str, _stop_event: threading.Event) -> None:
            speech_started.set()
            allow_speech_to_finish.wait(timeout=2)

        first_stop = threading.Event()
        second_stop = threading.Event()
        with (
            patch("ash_assistant._speak_reply", side_effect=block_speech) as speak,
            patch("ash_assistant.stop_speech"),
        ):
            worker = threading.Thread(
                target=ash_assistant.speak_reply,
                args=("first reply", first_stop),
                daemon=True,
            )
            worker.start()
            try:
                self.assertTrue(speech_started.wait(timeout=1))
                ash_assistant.speak_reply("duplicate reply", second_stop)
                self.assertEqual(speak.call_count, 1)
            finally:
                allow_speech_to_finish.set()
                worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(ash_assistant._VOICE_SPEECH_ACTIVE.is_set())

    def test_duplicate_wake_listener_request_is_ignored(self) -> None:
        listener_started = threading.Event()
        allow_listener_to_finish = threading.Event()

        def block_listener(*_args: object) -> None:
            listener_started.set()
            allow_listener_to_finish.wait(timeout=2)

        listener_args = (
            threading.Event(),
            threading.Event(),
            threading.Lock(),
            Mock(),
            Mock(),
        )
        with patch(
            "ash_assistant._listen_for_wake_word_impl",
            side_effect=block_listener,
        ) as listen:
            worker = threading.Thread(
                target=ash_assistant.listen_for_wake_word,
                args=listener_args,
                daemon=True,
            )
            worker.start()
            try:
                self.assertTrue(listener_started.wait(timeout=1))
                ash_assistant.listen_for_wake_word(*listener_args)
                self.assertEqual(listen.call_count, 1)
            finally:
                allow_listener_to_finish.set()
                worker.join(timeout=2)
        self.assertFalse(worker.is_alive())

    def test_offline_speech_is_skipped_when_no_female_voice_is_available(self) -> None:
        engine = Mock()
        engine.getProperty.return_value = [
            SimpleNamespace(id="david", name="Microsoft David")
        ]
        pyttsx3 = SimpleNamespace(init=Mock(return_value=engine))

        with patch.dict("sys.modules", {"pyttsx3": pyttsx3}):
            ash_assistant._speak_offline("Please check the API key.", threading.Event())

        engine.say.assert_not_called()
        engine.stop.assert_called_once()

    def test_edge_voice_unloads_unique_audio_file_before_cleanup(self) -> None:
        class FakeCommunicate:
            def __init__(self, _text: str, _voice: str, **_options: str) -> None:
                pass

            async def save(self, path: str) -> None:
                Path(path).write_bytes(b"mp3 data")

        music = Mock()
        music.get_busy.return_value = False
        mixer = SimpleNamespace(get_init=Mock(return_value=True), music=music)
        pygame_module = SimpleNamespace(
            mixer=mixer,
            error=type("PygameError", (Exception,), {}),
        )
        edge_module = SimpleNamespace(Communicate=FakeCommunicate)

        with patch.dict(
            "sys.modules",
            {"pygame": pygame_module, "edge_tts": edge_module},
        ):
            ash_assistant._speak_with_edge_tts(
                "Hello there",
                threading.Event(),
            )

        audio_path = Path(music.load.call_args.args[0])
        self.assertEqual(audio_path.suffix, ".mp3")
        self.assertFalse(audio_path.exists())
        music.unload.assert_called_once_with()

    def test_edge_voice_selects_bangla_neural_voice_for_bangla_script(self) -> None:
        selected_voices: list[str] = []

        class FakeCommunicate:
            def __init__(self, _text: str, voice: str, **_options: str) -> None:
                selected_voices.append(voice)

            async def save(self, path: str) -> None:
                Path(path).write_bytes(b"mp3 data")

        music = Mock()
        music.get_busy.return_value = False
        pygame_module = SimpleNamespace(
            mixer=SimpleNamespace(
                get_init=Mock(return_value=True),
                music=music,
            ),
            error=type("PygameError", (Exception,), {}),
        )
        edge_module = SimpleNamespace(Communicate=FakeCommunicate)

        with patch.dict(
            "sys.modules",
            {"pygame": pygame_module, "edge_tts": edge_module},
        ):
            ash_assistant._speak_with_edge_tts("আপনার ক্লাস সকাল ১০টায়", threading.Event())

        self.assertEqual(selected_voices, [ash_assistant.VOICE_NABANITA])

    def test_tts_normalizer_translates_times_terms_and_markdown(self) -> None:
        normalized = ash_assistant.prepare_text_for_tts(
            "আজকের ক্লাসে **Machine Learning** and Artificial Intelligence (AI), "
            "Compiler Design at 10:20 AM and 01:40 PM, then "
            "04:00 PM – 04:30 PM. Ma'am and Sir, Assignment, Schedule, Fixed, "
            "Laboratory, Lab, Computer Vision and Image Processing, and "
            "Information Security and Control."
        )

        for expected in (
            "মেশিন লার্নিং",
            "আর্টিফিশিয়াল ইন্টেলিজেন্স",
            "এ আই",
            "কম্পাইলার ডিজাইন",
            "সকাল দশটা ২০ মিনিট",
            "দুপুর একটা ৪০ মিনিট",
            "বিকেল চারটে থেকে চারটে ৩০ মিনিট",
            "ম্যাম",
            "স্যার",
            "অ্যাসাইনমেন্ট",
            "শিডিউল",
            "ফিক্সড",
            "ল্যাবরেটরি",
            "ল্যাব",
            "কম্পিউটার ভিশন অ্যান্ড ইমেজ প্রসেসিং",
            "ইনফরমেশন সিকিউরিটি অ্যান্ড কন্ট্রোল",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, normalized)
        for symbol in ("*", "#", ":", "/", "|"):
            self.assertNotIn(symbol, normalized)
        self.assertNotIn("- item", normalized)
        self.assertNotIn("-", normalized)
        self.assertNotIn("–", normalized)
        self.assertNotIn("—", normalized)
        self.assertNotIn("(", normalized)
        self.assertNotIn(")", normalized)
        self.assertTrue(normalized.endswith("।"))
        self.assertNotIn("...", normalized)
        self.assertEqual(
            ash_assistant.prepare_text_for_tts("প্রথম বাক্য। দ্বিতীয় বাক্য।"),
            "প্রথম বাক্য। দ্বিতীয় বাক্য।",
        )
        self.assertIn("ফাঁকা", ash_assistant.prepare_text_for_tts("ফাঁকা সময়"))
        self.assertEqual(
            ash_assistant.prepare_text_for_tts("Starts at 10:20 AM."),
            "Starts at 10 20 AM.",
        )
        bangla_ranges = ash_assistant.prepare_text_for_tts(
            "আজকের সময় ১৬:০০–১৬:৩০, ০৮:০০–২২:০০, "
            "এবং 09:30-12:10।"
        )
        self.assertIn("বিকেল চারটে থেকে চারটে ৩০ মিনিট", bangla_ranges)
        self.assertIn("সকাল আটটা থেকে রাত দশটা", bangla_ranges)
        self.assertIn(
            "সকাল নয়টা ৩০ মিনিট থেকে দুপুর বারোটা ১০ মিনিট",
            bangla_ranges,
        )
        self.assertNotRegex(bangla_ranges, r"[:\-–—()]")
        for source, expected in (
            ("১টা", "একটা"),
            ("২টা", "দুটো"),
            ("৩টা", "তিনটে"),
            ("৪টা", "চারটে"),
            ("৫টা", "পাঁচটা"),
            ("৬টা", "ছয়টা"),
            ("৭টা", "সাতটা"),
            ("৮টা", "আটটা"),
            ("৯টা", "নয়টা"),
            ("১০টা", "দশটা"),
            ("১১টা", "এগারোটা"),
            ("১২টা", "বারোটা"),
            ("৯টার", "নয়টার"),
        ):
            with self.subTest(source=source):
                self.assertIn(
                    expected,
                    ash_assistant.prepare_text_for_tts(source),
                )
        for source in ("সকাল 09:30 AM", "সকাল ৯:৩০"):
            with self.subTest(source=source):
                spoken = ash_assistant.prepare_text_for_tts(source)
                self.assertIn("সকাল নয়টা ৩০ মিনিট", spoken)
                self.assertNotIn("সকাল সকাল", spoken)
        ui_text = ash_assistant.prepare_text_for_tts(
            "সকাল 09:30 AM",
            spoken_hour_words=False,
        )
        self.assertIn("সকাল ৯টা ৩০ মিনিট", ui_text)
        self.assertNotIn("নয়টা", ui_text)

    def test_edge_tts_receives_clean_text_and_valid_voice(self) -> None:
        requests: list[tuple[str, str, dict[str, str]]] = []

        class FakeCommunicate:
            def __init__(self, text: str, voice: str, **options: str) -> None:
                requests.append((text, voice, options))

            async def save(self, path: str) -> None:
                Path(path).write_bytes(b"mp3 data")

        music = Mock()
        music.get_busy.return_value = False
        pygame_module = SimpleNamespace(
            mixer=SimpleNamespace(
                get_init=Mock(return_value=True),
                music=music,
            ),
            error=type("PygameError", (Exception,), {}),
        )
        edge_module = SimpleNamespace(Communicate=FakeCommunicate)
        original_text = "Machine Learning ক্লাস শুরু 10:20 AM."

        with patch.dict(
            "sys.modules",
            {"pygame": pygame_module, "edge_tts": edge_module},
        ):
            ash_assistant._speak_with_edge_tts(original_text, threading.Event())

        self.assertEqual(original_text, "Machine Learning ক্লাস শুরু 10:20 AM.")
        self.assertEqual(len(requests), 1)
        speech_text, voice, options = requests[0]
        self.assertIn("মেশিন লার্নিং", speech_text)
        self.assertIn("সকাল দশটা ২০ মিনিট", speech_text)
        self.assertEqual(voice, ash_assistant.VOICE_NABANITA)
        self.assertEqual(options, {"rate": "-6%", "pitch": "+5Hz"})

    def test_edge_tts_plays_each_chunk_before_synthesizing_the_next(self) -> None:
        events: list[str] = []

        class FakeCommunicate:
            def __init__(
                self, _text: str, _voice: str, **_options: str
            ) -> None:
                events.append("synthesize")

            async def save(self, path: str) -> None:
                Path(path).write_bytes(b"mp3 data")

        edge_module = SimpleNamespace(Communicate=FakeCommunicate)
        long_text = "প্রথম বাক্য। " + "দ্বিতীয় বাক্য " * 30 + "শেষ বাক্য।"

        with (
            patch.dict("sys.modules", {"edge_tts": edge_module}),
            patch(
                "ash_assistant._play_assistant_audio",
                side_effect=lambda _path, _stop: events.append("play"),
            ),
        ):
            ash_assistant._speak_with_edge_tts(long_text, threading.Event())

        self.assertGreaterEqual(len(events), 4)
        self.assertEqual(events[:4], ["synthesize", "play", "synthesize", "play"])

    def test_edge_no_audio_retries_with_alternate_bangla_voice(self) -> None:
        no_audio_received = type("NoAudioReceived", (Exception,), {})
        selected_voices: list[str] = []

        class FakeCommunicate:
            def __init__(self, _text: str, voice: str, **_options: str) -> None:
                selected_voices.append(voice)

            async def save(self, path: str) -> None:
                if selected_voices[-1] == ash_assistant.VOICE_NABANITA:
                    raise no_audio_received("No audio")
                Path(path).write_bytes(b"mp3 data")

        music = Mock()
        music.get_busy.return_value = False
        pygame_module = SimpleNamespace(
            mixer=SimpleNamespace(get_init=Mock(return_value=True), music=music),
            error=type("PygameError", (Exception,), {}),
        )
        edge_module = SimpleNamespace(
            Communicate=FakeCommunicate,
            exceptions=SimpleNamespace(NoAudioReceived=no_audio_received),
        )

        with (
            patch.dict(
                "sys.modules",
                {"pygame": pygame_module, "edge_tts": edge_module},
            ),
            self.assertLogs("ash_assistant", level="WARNING"),
        ):
            ash_assistant._speak_with_edge_tts(
                "বাংলায় বলো",
                threading.Event(),
            )

        self.assertEqual(
            selected_voices,
            [ash_assistant.VOICE_NABANITA, ash_assistant.VOICE_TANISHAA],
        )
        music.load.assert_called_once()

    def test_edge_voice_setting_can_select_nabanita(self) -> None:
        selected_voices: list[str] = []

        class FakeCommunicate:
            def __init__(self, _text: str, voice: str, **_options: str) -> None:
                selected_voices.append(voice)

            async def save(self, path: str) -> None:
                Path(path).write_bytes(b"mp3 data")

        with (
            patch.dict("sys.modules", {"edge_tts": SimpleNamespace(
                Communicate=FakeCommunicate
            )}),
            patch("ash_assistant._play_assistant_audio"),
        ):
            ash_assistant._speak_with_edge_tts(
                "বাংলায় বলো",
                threading.Event(),
                ash_assistant.VOICE_NABANITA,
            )

        self.assertEqual(selected_voices, [ash_assistant.VOICE_NABANITA])

    def test_edge_tts_uses_question_and_statement_prosody(self) -> None:
        requests: list[dict[str, str]] = []

        class FakeCommunicate:
            def __init__(self, _text: str, _voice: str, **options: str) -> None:
                requests.append(options)

            async def save(self, path: str) -> None:
                Path(path).write_bytes(b"mp3 data")

        with (
            patch.dict("sys.modules", {"edge_tts": SimpleNamespace(
                Communicate=FakeCommunicate
            )}),
            patch("ash_assistant._play_assistant_audio"),
        ):
            ash_assistant._speak_with_edge_tts(
                "প্রথম বাক্য। এটা কি প্রশ্ন?",
                threading.Event(),
                ash_assistant.VOICE_NABANITA,
            )

        self.assertEqual(
            requests,
            [
                {"rate": "-6%", "pitch": "+5Hz"},
                {"rate": "-4%", "pitch": "+8Hz"},
            ],
        )

    def test_speak_reply_prepares_text_once_before_edge_tts(self) -> None:
        stop_event = threading.Event()
        with (
            patch("ash_assistant.prepare_text_for_tts", return_value="prepared") as prepare,
            patch("ash_assistant._speak_with_edge_tts") as edge_tts,
        ):
            ash_assistant._speak_reply("raw reply", stop_event)

        prepare.assert_called_once_with("raw reply")
        edge_tts.assert_called_once_with(
            "prepared",
            stop_event,
            ash_assistant.VOICE_NABANITA,
            prepared=True,
        )

    def test_speak_reply_falls_back_to_nabanita_after_elevenlabs_failure(self) -> None:
        database.set_settings({"assistant_voice": ash_assistant.VOICE_ELEVENLABS})
        edge_call = Mock()

        with (
            patch("ash_assistant.get_elevenlabs_api_key", return_value="secret"),
            patch(
                "ash_assistant._speak_with_elevenlabs",
                side_effect=OSError("ElevenLabs unavailable"),
            ),
            patch("ash_assistant._speak_with_edge_tts", edge_call),
            self.assertLogs("ash_assistant", level="WARNING"),
        ):
            ash_assistant.speak_reply("বাংলায় বলো", threading.Event())

        self.assertEqual(
            edge_call.call_args.args[2],
            ash_assistant.VOICE_NABANITA,
        )

    def test_edge_tts_timeout_uses_google_tts_without_traceback(self) -> None:
        with (
            patch(
                "ash_assistant._speak_with_edge_tts",
                side_effect=ash_assistant.asyncio.TimeoutError,
            ),
            patch("ash_assistant._speak_with_google_tts") as google_tts,
            self.assertLogs("ash_assistant", level="WARNING") as logs,
        ):
            ash_assistant.speak_reply("Hello there", threading.Event())

        google_tts.assert_called_once()
        self.assertIn("edge-TTS speech timed out", "\n".join(logs.output))
        self.assertNotIn("Traceback", "\n".join(logs.output))

    def test_elevenlabs_request_uses_multilingual_model_and_voice_settings(self) -> None:
        response = Mock(content=b"mp3 data")
        response.raise_for_status.return_value = None

        with (
            patch("ash_assistant.requests.post", return_value=response) as post,
            patch("ash_assistant._play_assistant_audio") as play_audio,
        ):
            ash_assistant._speak_with_elevenlabs(
                "আজকের **Machine Learning** ক্লাস।",
                ash_assistant.DEFAULT_ELEVENLABS_VOICE_ID,
                "secret",
                threading.Event(),
            )

        self.assertEqual(
            post.call_args.args[0],
            "https://api.elevenlabs.io/v1/text-to-speech/"
            + ash_assistant.DEFAULT_ELEVENLABS_VOICE_ID,
        )
        self.assertEqual(post.call_args.kwargs["headers"]["xi-api-key"], "secret")
        self.assertEqual(
            post.call_args.kwargs["json"]["model_id"],
            "eleven_multilingual_v2",
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["voice_settings"],
            {"stability": 0.42, "similarity_boost": 0.80, "style": 0.45},
        )
        self.assertIn("মেশিন লার্নিং", post.call_args.kwargs["json"]["text"])
        play_audio.assert_called_once()

    def test_speak_reply_uses_google_tts_for_bangla_after_edge_failure(self) -> None:
        edge_texts: list[str] = []

        class FakeCommunicate:
            def __init__(self, text: str, _voice: str, **_options: str) -> None:
                edge_texts.append(text)

            async def save(self, _path: str) -> None:
                raise OSError("network unavailable")

        music = Mock()
        music.get_busy.return_value = False
        pygame_module = SimpleNamespace(
            mixer=SimpleNamespace(get_init=Mock(return_value=True), music=music),
            error=type("PygameError", (Exception,), {}),
        )
        edge_module = SimpleNamespace(Communicate=FakeCommunicate)
        google_response = Mock()
        google_response.headers = {"content-type": "audio/mpeg"}
        google_response.content = b"mp3 data"
        google_response.raise_for_status.return_value = None

        with (
            patch.dict(
                "sys.modules",
                {
                    "pygame": pygame_module,
                    "edge_tts": edge_module,
                },
            ),
            patch(
                "ash_assistant.requests.get",
                return_value=google_response,
            ) as google_get,
            self.assertLogs("ash_assistant", level="WARNING"),
        ):
            ash_assistant.speak_reply(
                "আজকের Machine Learning ক্লাস 😊\x00",
                threading.Event(),
            )
            ash_assistant.speak_reply(
                "Your next class is at 10:20 AM.",
                threading.Event(),
            )

        self.assertEqual(len(edge_texts), 2)
        self.assertNotIn("😊", edge_texts[0])
        self.assertNotIn("\x00", edge_texts[0])
        self.assertEqual(google_get.call_count, 2)
        bangla_request, english_request = google_get.call_args_list
        self.assertEqual(bangla_request.kwargs["timeout"], (1, 3))
        google_text = bangla_request.kwargs["params"]["q"]
        self.assertIn("মেশিন লার্নিং", google_text)
        self.assertEqual(bangla_request.kwargs["params"]["tl"], "bn")
        self.assertEqual(english_request.kwargs["params"]["tl"], "en")
        self.assertEqual(google_response.raise_for_status.call_count, 2)
        self.assertEqual(music.load.call_count, 2)

    def test_audio_mixer_initializes_at_24000_hz(self) -> None:
        mixer = SimpleNamespace(
            get_init=Mock(return_value=None),
            init=Mock(),
        )
        pygame_module = SimpleNamespace(mixer=mixer)

        with patch.dict("sys.modules", {"pygame": pygame_module}):
            initialized = ash_assistant.initialize_audio()

        self.assertTrue(initialized)
        mixer.init.assert_called_once_with(frequency=24000)

    def test_bangla_uses_english_notice_if_both_online_voices_fail(self) -> None:
        class FakeCommunicate:
            def __init__(self, _text: str, _voice: str, **_options: str) -> None:
                pass

            async def save(self, _path: str) -> None:
                raise OSError("edge network unavailable")

        edge_module = SimpleNamespace(Communicate=FakeCommunicate)
        offline_speech = Mock()
        with (
            patch.dict(
                "sys.modules",
                {"edge_tts": edge_module},
            ),
            patch(
                "ash_assistant.requests.get",
                side_effect=OSError("Google TTS unavailable"),
            ),
            patch("ash_assistant._speak_offline", offline_speech),
            self.assertLogs("ash_assistant", level="WARNING"),
        ):
            ash_assistant.speak_reply("আজকের রুটিন বলো", threading.Event())

        self.assertEqual(
            offline_speech.call_args.args[0],
            "I have displayed your schedule on screen",
        )

    def test_google_tts_chunks_long_text_at_sentence_boundaries(self) -> None:
        chunks = ash_assistant._google_tts_text_chunks(
            "First sentence. Second sentence. " + "word " * 45 + "finish."
        )

        self.assertEqual(chunks[:1], ["First sentence. Second sentence."])
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 180 for chunk in chunks))

if __name__ == "__main__":
    unittest.main()
