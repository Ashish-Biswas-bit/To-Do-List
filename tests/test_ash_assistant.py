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
            database.get_settings()["ai_provider"],
            ash_assistant.AI_PROVIDER_OPENROUTER,
        )
        self.assertEqual(
            database.get_settings()["openrouter_model"], "openrouter/free"
        )
        self.assertEqual(
            database.get_settings()["ash_direct_conversation_enabled"], "0"
        )
        self.assertEqual(
            database.get_settings()["openrouter_base_url"],
            "https://openrouter.ai/api/v1",
        )
        self.assertEqual(
            database.get_settings()["assistant_voice"],
            ash_assistant.VOICE_TANISHAA,
        )
        self.assertEqual(
            database.get_settings()["elevenlabs_voice_id"],
            ash_assistant.DEFAULT_ELEVENLABS_VOICE_ID,
        )

        database.set_settings(
            {
                "ash_voice_enabled": 0,
                "ash_direct_conversation_enabled": 1,
            }
        )
        database.initialize_database()

        self.assertEqual(database.get_settings()["ash_voice_enabled"], "0")
        self.assertEqual(
            database.get_settings()["ash_direct_conversation_enabled"], "1"
        )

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
        self.assertNotIn("Final exam", context)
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

    @patch(
        "ash_assistant.get_live_openrouter_free_models",
        return_value=["google/gemma-3-4b-it:free"],
    )
    @patch("ash_assistant.requests.post")
    def test_openrouter_prompt_puts_requested_date_and_exact_records_first(
        self, post: Mock, _live_models: Mock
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
        response.json.return_value = {
            "choices": [{"message": {"content": "বৃহস্পতিবারের ক্লাস আছে।"}}]
        }
        post.return_value = response

        with (
            patch("ash_assistant.database.get_weekly_classes", return_value=[]),
            patch(
                "ash_assistant.database.get_classes_for_day",
                side_effect=lambda day: [class_event] if day == target_day else [],
            ),
            patch("ash_assistant.database.get_schedules", return_value=[]),
            patch("ash_assistant.database.get_tasks", return_value=[]),
        ):
            ash_assistant.ask_openrouter(
                "৩ তারিখে আমার ক্লাস কী?",
                "test-key",
                "https://openrouter.ai",
                "openrouter/free",
                now=datetime(2026, 12, 2, 9, 0, tzinfo=ZoneInfo("Asia/Dhaka")),
            )

        system_prompt = post.call_args.kwargs["json"]["messages"][0]["content"]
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
        self.assertEqual(ash_assistant.extract_wake_command("he ash"), "")
        for phrase in (
            "he ash",
            "HEY AISH",
            "aish",
            "hey s",
            "hi ash",
            "hay ash",
            "hey as",
            "ok ash",
            "ash,",
            "ei ash",
            "হে অ্যাশ",
            "হেই অ্যাশ",
            "এই অ্যাশ",
            "হেয়ার",
            "হেয়ার",
            "হে আস",
            "হে আশ",
            "হেই আশ",
            "এশ",
            "অ্যাশ",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(ash_assistant._has_wake_word(phrase))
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
        self.assertEqual(post.call_args.kwargs["data"], {"model": "whisper-large-v3"})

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

    def test_api_base_url_normalizes_root_and_does_not_duplicate_path(self) -> None:
        self.assertEqual(
            ash_assistant.normalize_api_base_url("https://openrouter.ai"),
            "https://openrouter.ai/api/v1",
        )
        self.assertEqual(
            ash_assistant.normalize_api_base_url(
                "https://openrouter.ai/api/v1/"
            ),
            "https://openrouter.ai/api/v1",
        )
        self.assertEqual(
            ash_assistant.normalize_api_base_url(
                "https://openrouter.aiapi/v1"
            ),
            "https://openrouter.ai/api/v1",
        )
        self.assertEqual(
            ash_assistant._chat_completions_url(
                "https://openrouter.aiapi/v1"
            ),
            "https://openrouter.ai/api/v1/chat/completions",
        )
        self.assertEqual(
            ash_assistant.normalize_api_base_url("https://googleapis.com"),
            ash_assistant.GOOGLE_GEMINI_BASE_URL,
        )
        self.assertEqual(
            ash_assistant.google_gemini_generate_content_url(
                "https://googleapis.com",
                "models/gemini-2.5-flash",
            ),
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        )
        self.assertEqual(
            ash_assistant.normalize_api_base_url(
                "https://generativelanguage.googleapis.com"
            ),
            ash_assistant.GOOGLE_GEMINI_BASE_URL,
        )

    @patch("ash_assistant.get_openrouter_model_chain")
    @patch("ash_assistant.requests.post")
    def test_google_gemini_uses_native_endpoint_and_fallback_models(
        self, post: Mock, openrouter_chain: Mock
    ) -> None:
        missing_flash = Mock(status_code=404, reason="Not Found")
        missing_lite = Mock(status_code=404, reason="Not Found")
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
        post.side_effect = [missing_flash, missing_lite, successful]

        answer = ash_assistant.ask_openrouter(
            "What classes do I have?",
            "gemini-key",
            "https://googleapis.com",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            context="Test schedule",
        )

        self.assertEqual(answer, "Your next class is tomorrow.")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(
            [
                call.args[0].rsplit("/models/", 1)[1].split(":generateContent")[0]
                for call in post.call_args_list
            ],
            [
                "gemini-3.8-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.6-flash",
            ],
        )
        self.assertEqual(
            post.call_args.args[0],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent",
        )
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-goog-api-key"], "gemini-key")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("HTTP-Referer", headers)
        self.assertNotIn("X-Title", headers)
        first_payload = post.call_args_list[0].kwargs["json"]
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
            {"temperature": 0.6, "maxOutputTokens": 700},
        )
        self.assertEqual(
            post.call_args.kwargs["timeout"],
            (4, 10),
        )
        openrouter_chain.assert_not_called()

    @patch("ash_assistant.requests.get")
    @patch("ash_assistant.requests.post")
    def test_google_gemini_discovers_models_after_all_known_models_404(
        self, post: Mock, get: Mock
    ) -> None:
        missing_models = [Mock(status_code=404, reason="Not Found") for _ in range(4)]
        discovered_response = Mock(status_code=200)
        discovered_response.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": "A live model replied."}]
                    }
                }
            ]
        }
        post.side_effect = [*missing_models, discovered_response]
        model_list = Mock(status_code=200)
        model_list.json.return_value = {
            "models": [
                {
                    "name": "models/gemini-3.7-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.7-flash-preview-tts",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemma-3-4b-it",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-embedding",
                    "supportedGenerationMethods": ["embedContent"],
                },
            ]
        }
        get.return_value = model_list

        answer = ash_assistant.ask_openrouter(
            "What classes do I have?",
            "gemini-key",
            "https://googleapis.com",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            context="Test schedule",
        )

        self.assertEqual(answer, "A live model replied.")
        get.assert_called_once_with(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": "gemini-key"},
            timeout=(3, 6),
        )
        self.assertTrue(
            post.call_args.args[0].endswith(
                "/models/gemini-3.7-flash:generateContent"
            )
        )

    @patch("ash_assistant.requests.get")
    def test_live_google_models_only_include_supported_text_flash_models(
        self, get: Mock
    ) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {
            "models": [
                {
                    "name": "models/gemini-2.5-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.6-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-flash-preview-tts",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-flash-image",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemma-3-4b-it",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-embedding",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-flash-aqa",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-flash-imagen",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-flash-veo",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-flash-audio",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.8-flash-robotics",
                    "supportedGenerationMethods": ["generateContent"],
                },
            ]
        }
        get.return_value = response

        models = ash_assistant.get_live_google_gemini_models(
            "unique-gemini-filter-test-key"
        )

        self.assertEqual(
            models,
            [
                "gemini-3.6-flash",
                "gemini-2.5-flash",
            ],
        )

    @patch("ash_assistant.requests.post")
    def test_google_gemini_rate_limit_stops_retries_for_local_fallback(
        self, post: Mock
    ) -> None:
        rate_limited = Mock(status_code=429, reason="Too Many Requests")
        rate_limited.text = '{"error":"rate limit"}'
        post.return_value = rate_limited

        with self.assertRaises(ash_assistant.OpenRouterUnavailableError):
            ash_assistant.ask_openrouter(
                "What classes do I have today?",
                "gemini-key",
                "https://googleapis.com",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                context="Test schedule",
            )

        post.assert_called_once()

    @patch("ash_assistant.requests.post")
    def test_google_gemini_busy_schedule_uses_local_fallback_without_retries(
        self, post: Mock
    ) -> None:
        busy_response = Mock(status_code=503, reason="Service Unavailable")
        busy_response.text = '{"error":{"status":"UNAVAILABLE"}}'
        post.return_value = busy_response

        with self.assertRaises(ash_assistant.OpenRouterUnavailableError):
            ash_assistant.ask_openrouter(
                "রুটিন সম্পর্কে বলো",
                "gemini-key",
                "https://googleapis.com",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                context="Test schedule",
            )

        post.assert_called_once()

    @patch(
        "ash_assistant.get_live_google_gemini_models",
        return_value=[
            "gemini-3.7-flash",
            "gemini-3.6-flash-experimental",
            "gemini-3.5-flash-test",
            "gemini-3.1-flash-preview",
        ],
    )
    @patch("ash_assistant.requests.post")
    def test_google_gemini_limits_discovered_fallback_attempts(
        self, post: Mock, _live_models: Mock
    ) -> None:
        post.side_effect = [
            Mock(status_code=404, reason="Not Found") for _ in range(7)
        ]

        with self.assertRaises(ash_assistant.OpenRouterUnavailableError):
            ash_assistant.ask_openrouter(
                "What classes do I have?",
                "gemini-key",
                "https://googleapis.com",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                context="Test schedule",
            )

        self.assertEqual(post.call_count, 7)

    @patch("ash_assistant.requests.get")
    def test_live_free_models_are_prioritized_and_cached(self, get: Mock) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {
            "data": [
                {"id": "deepseek/deepseek-chat-v3:free"},
                {"id": "mistralai/mistral-small:free"},
                {"id": "deepseek/deepseek-r1:free"},
                {"id": "qwen/qwen3-8b:free"},
                {"id": "meta-llama/llama-3.1-8b-instruct:free"},
                {"id": "google/gemma-3-4b-it:free"},
                {"id": "nvidia/llama-3.1-nemotron:free"},
            ]
        }
        get.return_value = response
        expected = [
            "google/gemma-3-4b-it:free",
            "meta-llama/llama-3.1-8b-instruct:free",
            "qwen/qwen3-8b:free",
            "mistralai/mistral-small:free",
            "nvidia/llama-3.1-nemotron:free",
            "deepseek/deepseek-chat-v3:free",
            "openrouter/free",
        ]

        with patch.dict(ash_assistant._LIVE_MODEL_CACHE, {}, clear=True):
            first = ash_assistant.get_live_openrouter_free_models(
                "https://openrouter.ai", "test-key"
            )
            second = ash_assistant.get_live_openrouter_free_models(
                "https://openrouter.ai/api/v1", "test-key"
            )

        self.assertEqual(first, expected)
        self.assertEqual(second, expected)
        self.assertNotIn("deepseek/deepseek-r1:free", first)
        get.assert_called_once_with(
            "https://openrouter.ai/api/v1/models",
            headers={"Authorization": "Bearer test-key"},
            timeout=(3, 8),
        )

    def test_openrouter_chain_tries_selected_router_then_five_live_models(self) -> None:
        live_models = [
            "google/gemma-a:free",
            "google/gemma-b:free",
            "meta-llama/model-a:free",
            "qwen/model-a:free",
            "mistralai/model-a:free",
            "nvidia/model-a:free",
            "openrouter/free",
        ]
        with patch(
            "ash_assistant.get_live_openrouter_free_models",
            return_value=live_models,
        ):
            model_chain = ash_assistant.get_openrouter_model_chain(
                "deprecated/model:free",
                "https://openrouter.ai",
                "test-key",
            )

        self.assertEqual(
            model_chain,
            [
                "deprecated/model:free",
                "openrouter/free",
                "google/gemma-a:free",
                "google/gemma-b:free",
                "meta-llama/model-a:free",
                "qwen/model-a:free",
                "mistralai/model-a:free",
            ],
        )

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
                "ei ash, what should I study next",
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
        self.assertEqual(recognized.pause_threshold, 0.8)
        self.assertEqual(recognized.non_speaking_duration, 0.4)
        recognized.adjust_for_ambient_noise.assert_called_once_with(
            source, duration=0.5
        )
        self.assertTrue(recognized.dynamic_energy_threshold)
        self.assertEqual(recognized.energy_threshold, 400)
        self.assertEqual(recognized.dynamic_energy_adjustment_damping, 0.15)
        self.assertEqual(
            recognized.listen.call_args.kwargs["phrase_time_limit"],
            6,
        )
        self.assertEqual(
            recognized.listen.call_args.kwargs["timeout"],
            1.5,
        )
        self.assertEqual(
            received,
            [
                "Hey Ash, ajke amr schedule bolo",
                "ei ash, what should I study next",
            ],
        )

    def test_direct_conversation_dispatches_speech_without_wake_word(self) -> None:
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

        self.assertEqual(received, ["What should I study today?"])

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
        self.assertEqual(recognizer.listen.call_args.kwargs["timeout"], 1.5)
        self.assertEqual(
            recognizer.listen.call_args.kwargs["phrase_time_limit"],
            6,
        )

    @patch(
        "ash_assistant.get_live_openrouter_free_models",
        return_value=[
            "google/gemma-3-4b-it:free",
            "meta-llama/llama-3.3-70b-instruct:free",
        ],
    )
    @patch("ash_assistant.requests.post")
    def test_rate_limit_retries_with_openrouter_free_and_headers(
        self, post: Mock, _live_models: Mock
    ) -> None:
        limited = Mock(status_code=429, reason="Rate Limit")
        missing = Mock(status_code=404, reason="Not Found")
        successful = Mock(status_code=200)
        successful.json.return_value = {
            "choices": [{"message": {"content": "Your next task is to study."}}]
        }
        post.side_effect = [limited, missing, successful]

        answer = ash_assistant.ask_openrouter(
            "What next?",
            "test-key",
            "https://openrouter.ai",
            ash_assistant.FREE_MODELS[0],
            context="Test schedule",
        )

        self.assertEqual(answer, "Your next task is to study.")
        self.assertEqual(post.call_count, 3)
        first_call, second_call, third_call = post.call_args_list
        self.assertEqual(
            first_call.args[0],
            "https://openrouter.ai/api/v1/chat/completions",
        )
        self.assertEqual(first_call.kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(
            first_call.kwargs["headers"]["HTTP-Referer"], "http://localhost"
        )
        self.assertEqual(first_call.kwargs["headers"]["X-Title"], "StudyFlow Planner")
        self.assertEqual(first_call.kwargs["timeout"], (4, 12))
        self.assertEqual(
            second_call.kwargs["json"]["model"],
            "google/gemma-3-4b-it:free",
        )
        self.assertEqual(
            third_call.kwargs["json"]["model"],
            "meta-llama/llama-3.3-70b-instruct:free",
        )
        self.assertEqual(first_call.kwargs["json"]["max_tokens"], 800)
        self.assertEqual(
            first_call.kwargs["json"]["reasoning"], {"effort": "none"}
        )
        system_prompt = first_call.kwargs["json"]["messages"][0]["content"]
        self.assertIn("Bangla script", system_prompt)
        self.assertIn("বাংলা লিপি", system_prompt)
        self.assertIn("সকাল ১০টা ২০ মিনিটে", system_prompt)
        self.assertIn("next Thursday", system_prompt)
        self.assertIn("Never read the schedule line-by-line", system_prompt)
        self.assertIn("4 to 5 short, rhythmic sentences", system_prompt)
        self.assertIn("8 to 14 words", system_prompt)
        self.assertIn("broken English fragments", system_prompt)
        self.assertIn("emotionally caring", system_prompt)
        self.assertIn("one practical suggestion", system_prompt)
        self.assertIn("Never write 24-hour times, colons, hyphens, or dashes", system_prompt)
        self.assertIn("never guess a weekday or date", system_prompt)
        self.assertIn("Do not mention irrelevant background scanner", system_prompt)
        self.assertIn("Never output Hindi or Devanagari", system_prompt)
        self.assertIn("Never add leading zeros", system_prompt)
        self.assertIn("Maam as 'ম্যাম' and Sir as 'স্যার'", system_prompt)

    @patch(
        "ash_assistant.get_live_openrouter_free_models",
        return_value=["google/gemma-3-4b-it:free"],
    )
    @patch("ash_assistant.requests.post")
    def test_empty_model_response_falls_through_to_next_free_model(
        self, post: Mock, _live_models: Mock
    ) -> None:
        empty = Mock(status_code=200)
        empty.json.return_value = {"choices": [{"message": {"content": " "}}]}
        successful = Mock(status_code=200)
        successful.json.return_value = {
            "choices": [{"message": {"content": "Try this next."}}]
        }
        post.side_effect = [empty, successful]

        answer = ash_assistant.ask_openrouter(
            "What next?",
            "test-key",
            "https://openrouter.ai",
            ash_assistant.FREE_MODELS[0],
            context="Test schedule",
        )

        self.assertEqual(answer, "Try this next.")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            post.call_args_list[1].kwargs["json"]["model"],
            "google/gemma-3-4b-it:free",
        )

    @patch(
        "ash_assistant.get_live_openrouter_free_models",
        return_value=["google/gemma-3-4b-it:free"],
    )
    @patch("ash_assistant.requests.post")
    def test_openrouter_cleans_bangla_before_returning_for_display(
        self, post: Mock, _live_models: Mock
    ) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": "০২ ডিসেম্বর, बीच में, উর্মি মাম।"
                    }
                }
            ]
        }
        post.return_value = response

        answer = ash_assistant.ask_openrouter(
            "আগামীকালের রুটিন কী?",
            "test-key",
            "https://openrouter.ai",
            ash_assistant.FREE_MODELS[0],
            context="Test schedule",
        )

        self.assertEqual(answer, "২ ডিসেম্বর, মাঝখানে, উর্মি ম্যাম।")
        self.assertNotRegex(answer, r"[\u0900-\u0963\u0965-\u097f]")

    @patch("ash_assistant.requests.post")
    def test_invalid_key_returns_clear_401_error(self, post: Mock) -> None:
        post.return_value = Mock(status_code=401)

        with self.assertRaisesRegex(RuntimeError, "401 Unauthorized"):
            ash_assistant.ask_openrouter(
                "Hello",
                "invalid-key",
                "https://openrouter.ai",
                ash_assistant.FREE_MODELS[0],
                context="",
            )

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

        self.assertEqual(selected_voices, [ash_assistant.VOICE_TANISHAA])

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
            "সকাল ১০টা ২০ মিনিট",
            "দুপুর ১টা ৪০ মিনিট",
            "বিকেল ৪টা থেকে ৪টা ৩০ মিনিট",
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
        self.assertTrue(normalized.endswith("। ..."))
        self.assertEqual(
            ash_assistant.prepare_text_for_tts("Starts at 10:20 AM."),
            "Starts at 10 20 AM.",
        )
        bangla_ranges = ash_assistant.prepare_text_for_tts(
            "আজকের সময় ১৬:০০–১৬:৩০, ০৮:০০–২২:০০, "
            "এবং 09:30-12:10।"
        )
        self.assertIn("বিকেল ৪টা থেকে ৪টা ৩০ মিনিট", bangla_ranges)
        self.assertIn("সকাল ৮টা থেকে রাত ১০টা", bangla_ranges)
        self.assertIn(
            "সকাল ৯টা ৩০ মিনিট থেকে দুপুর ১২টা ১০ মিনিট",
            bangla_ranges,
        )
        self.assertNotRegex(bangla_ranges, r"[:\-–—()]")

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
        self.assertIn("সকাল ১০টা ২০ মিনিট", speech_text)
        self.assertEqual(voice, ash_assistant.VOICE_TANISHAA)
        self.assertEqual(options, {"rate": "-2%", "pitch": "+3Hz"})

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
                if selected_voices[-1] == ash_assistant.VOICE_TANISHAA:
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
            [ash_assistant.VOICE_TANISHAA, ash_assistant.VOICE_NABANITA],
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

    def test_speak_reply_falls_back_to_tanishaa_after_elevenlabs_failure(self) -> None:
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
            ash_assistant.VOICE_TANISHAA,
        )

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

    @patch(
        "ash_assistant.get_live_openrouter_free_models",
        return_value=["google/gemma-3-4b-it:free"],
    )
    @patch("ash_assistant.requests.post")
    def test_endpoint_accepts_api_v1_base_url(
        self, post: Mock, _live_models: Mock
    ) -> None:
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
