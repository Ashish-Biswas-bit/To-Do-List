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
            database.get_settings()["ash_direct_conversation_enabled"], "0"
        )
        self.assertEqual(
            database.get_settings()["openrouter_base_url"],
            "https://openrouter.ai/api/v1",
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

    def test_wake_recognition_tries_bangla_when_english_has_no_wake_match(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.side_effect = [
            "tell me about today's schedule",
            "হেই অ্যাশ আজকের schedule বলো",
        ]

        transcript = ash_assistant._recognize_wake_word(object(), recognizer)

        self.assertIn("হেই অ্যাশ", transcript)
        self.assertEqual(
            [call.kwargs["language"] for call in recognizer.recognize_google.call_args_list],
            ["en-US", "bn-BD"],
        )

    def test_follow_up_tries_bangla_after_google_cannot_understand_english(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.side_effect = [
            sr.UnknownValueError(),
            "আজকের schedule বলো",
        ]

        transcript = ash_assistant._recognize(object(), recognizer)

        self.assertEqual(transcript, "আজকের schedule বলো")
        self.assertEqual(
            [call.kwargs["language"] for call in recognizer.recognize_google.call_args_list],
            ["en-US", "bn-BD"],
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
        recognizer.recognize_google.side_effect = [
            sr.RequestError("English endpoint unavailable"),
            sr.RequestError("Bangla endpoint unavailable"),
        ]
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
        self.assertIn("English endpoint unavailable", "\n".join(logs.output))

    def test_unintelligible_audio_returns_empty_without_network_error(self) -> None:
        recognizer = Mock()
        recognizer.recognize_google.side_effect = [
            sr.UnknownValueError(),
            sr.UnknownValueError(),
        ]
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
            next(transcripts) if language == "en-US" else ""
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
            )

        self.assertEqual(heard, received)
        self.assertEqual(print_phrase.call_count, 2)
        self.assertEqual(microphone_instances[0].sample_rate, 16000)
        self.assertEqual(recognized.pause_threshold, 0.8)
        self.assertEqual(recognized.non_speaking_duration, 0.4)
        recognized.adjust_for_ambient_noise.assert_called_once_with(
            source, duration=0.5
        )
        self.assertTrue(recognized.dynamic_energy_threshold)
        self.assertEqual(
            recognized.listen.call_args.kwargs["phrase_time_limit"],
            7,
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
            next(transcripts) if language == "en-US" else ""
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

    @patch("ash_assistant.time.monotonic", side_effect=(100.0, 110.0, 110.0, 126.0))
    def test_wake_starts_rolling_15_second_follow_up_window(
        self, _monotonic: Mock
    ) -> None:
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
            if language != "en-US":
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

        self.assertEqual(
            received,
            ["হেয়ার", "তুমি কি আমাকে শুনতে পারছো"],
        )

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
        self.assertEqual(recognizer.listen.call_args.kwargs["timeout"], 6)
        self.assertEqual(
            recognizer.listen.call_args.kwargs["phrase_time_limit"],
            6,
        )

    @patch("ash_assistant.requests.post")
    def test_rate_limit_retries_with_openrouter_free_and_headers(
        self, post: Mock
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
        self.assertEqual(
            second_call.kwargs["json"]["model"],
            "google/gemini-2.0-flash-exp:free",
        )
        self.assertEqual(third_call.kwargs["json"]["model"], "openrouter/free")

    @patch("ash_assistant.requests.post")
    def test_empty_model_response_falls_through_to_next_free_model(
        self, post: Mock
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
            "google/gemini-2.0-flash-exp:free",
        )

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
            def __init__(self, _text: str, _voice: str) -> None:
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
