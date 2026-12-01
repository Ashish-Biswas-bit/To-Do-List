import threading
import unittest
from unittest.mock import Mock, patch

import main


def create_app() -> main.StudyPlannerApp:
    app = object.__new__(main.StudyPlannerApp)
    app.ash_voice_enabled = True
    app._closing = False
    app.listener_generation = 0
    app.settings = {}
    app._wake_thread = None
    app._wake_stop = threading.Event()
    app._voice_stop = threading.Event()
    app._assistant_busy = threading.Event()
    app._voice_mic_lock = threading.Lock()
    app.assistant_status = Mock()
    return app


class VoiceListenerLifecycleTests(unittest.TestCase):
    def test_saving_settings_does_not_restart_the_live_voice_listener(self) -> None:
        app = object.__new__(main.StudyPlannerApp)
        app.lead_time_entries = {}
        app.goal_entry = Mock()
        app.goal_entry.get.return_value = "120"
        app.display_name_entry = Mock()
        app.display_name_entry.get.return_value = "Ashish"
        app.theme_menu = Mock()
        app.theme_menu.get.return_value = "Dark"
        app.alarm_sound_path = ""
        app.ai_provider_menu = Mock()
        app.ai_provider_menu.get.return_value = (
            main.ash_assistant.AI_PROVIDER_GOOGLE_GEMINI
        )
        app.openrouter_base_url_entry = Mock()
        app.openrouter_base_url_entry.get.return_value = "https://googleapis.com"
        app.openrouter_model_menu = Mock()
        app.openrouter_model_menu.get.return_value = (
            main.ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL
        )
        app.openrouter_api_key_entry = Mock()
        app.openrouter_api_key_entry.get.return_value = "gemini-key"
        app.groq_stt_key_entry = Mock()
        app.groq_stt_key_entry.get.return_value = ""
        app.assistant_voice_menu = Mock()
        app.assistant_voice_menu.get.return_value = next(
            iter(main.ash_assistant.ASSISTANT_VOICE_OPTIONS)
        )
        app.elevenlabs_voice_id_entry = Mock()
        app.elevenlabs_voice_id_entry.get.return_value = ""
        app.elevenlabs_api_key_entry = Mock()
        app.elevenlabs_api_key_entry.get.return_value = ""
        app.direct_conversation_checkbox = Mock()
        app.direct_conversation_checkbox.get.return_value = 0
        app.ash_voice_enabled = True
        app.root = Mock()
        app._refresh_openrouter_model_options = Mock()
        app._reload_reminder_jobs = Mock(return_value=True)
        app._show_info = Mock()
        app._show_error = Mock()
        app._restart_voice_listener = Mock()

        with (
            patch("main.ash_assistant.save_api_key"),
            patch("main.ash_assistant.save_groq_stt_key"),
            patch("main.ash_assistant.save_elevenlabs_api_key"),
            patch("main.database.set_settings") as set_settings,
            patch("main.database.get_settings", return_value={}),
        ):
            app.save_settings()

        saved = set_settings.call_args.args[0]
        self.assertEqual(
            saved["ai_provider"],
            main.ash_assistant.AI_PROVIDER_GOOGLE_GEMINI,
        )
        self.assertEqual(
            saved["openrouter_base_url"],
            main.ash_assistant.GOOGLE_GEMINI_BASE_URL,
        )
        self.assertEqual(
            saved["openrouter_model"],
            main.ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
        )
        app._restart_voice_listener.assert_not_called()
        app._show_info.assert_called_once_with("Settings saved.")

    def test_ai_provider_switch_updates_provider_url_and_model_options(self) -> None:
        app = object.__new__(main.StudyPlannerApp)
        app.ai_provider_heading = Mock()
        app.openrouter_base_url_entry = Mock()
        app.openrouter_model_menu = Mock()
        app.root = Mock()
        app._refresh_openrouter_model_options = Mock()

        app._on_ai_provider_changed(
            main.ash_assistant.AI_PROVIDER_GOOGLE_GEMINI
        )

        app.ai_provider_heading.configure.assert_called_with(
            text="Ash Assistant · Google Gemini"
        )
        app.openrouter_base_url_entry.delete.assert_called_with(0, "end")
        app.openrouter_base_url_entry.insert.assert_called_with(
            0, main.ash_assistant.GOOGLE_GEMINI_BASE_URL
        )
        app.openrouter_model_menu.configure.assert_called_with(
            values=list(main.ash_assistant.GOOGLE_GEMINI_MODELS)
        )
        app.openrouter_model_menu.set.assert_called_with(
            main.ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL
        )

        app._on_ai_provider_changed(main.ash_assistant.AI_PROVIDER_OPENROUTER)

        app.openrouter_base_url_entry.insert.assert_called_with(
            0, "https://openrouter.ai"
        )
        app.openrouter_model_menu.set.assert_called_with("openrouter/free")
        app.root.after.assert_called_once_with(
            0, app._refresh_openrouter_model_options
        )

    @patch("main.ash_assistant.stop_wake_listener")
    @patch("main.threading.Thread")
    def test_start_is_non_blocking_and_waits_for_microphone_status(
        self, thread_factory: Mock, _stop_listener: Mock
    ) -> None:
        app = create_app()
        worker = Mock()
        thread_factory.return_value = worker

        app.start_voice_listener()

        worker.start.assert_called_once_with()
        _stop_listener.assert_called_once_with()
        self.assertEqual(app.listener_generation, 1)
        self.assertEqual(
            app.assistant_status.configure.call_args.kwargs["text"],
            "Ash: Restarting...",
        )
        self.assertNotIn(
            "Ash: Listening",
            [
                call.kwargs.get("text")
                for call in app.assistant_status.configure.call_args_list
            ],
        )
        self.assertFalse(hasattr(app, "_wake_restart_pending"))

    @patch("main.ash_assistant.stop_wake_listener")
    @patch("main.threading.Thread")
    def test_restart_does_not_join_the_previous_listener(
        self, thread_factory: Mock, _stop_listener: Mock
    ) -> None:
        app = create_app()
        previous_thread = Mock()
        previous_thread.is_alive.return_value = True
        app._wake_thread = previous_thread
        app._wake_stop.set()
        thread_factory.return_value = Mock()

        app.start_voice_listener()

        _stop_listener.assert_called_once_with()
        previous_thread.join.assert_not_called()
        thread_factory.return_value.start.assert_called_once_with()

    @patch("main.ash_assistant.listen_for_wake_word")
    def test_worker_passes_direct_mode_and_microphone_ready_callback(
        self, listen: Mock
    ) -> None:
        app = create_app()
        stop_event = threading.Event()

        def finish_after_read(*args: object) -> None:
            direct_mode_enabled = args[-2]
            microphone_ready = args[-1]
            self.assertFalse(direct_mode_enabled())
            microphone_ready()
            stop_event.set()

        listen.side_effect = finish_after_read
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())

        app._voice_listener_worker(
            stop_event,
            threading.Event(),
            threading.Lock(),
        )

        self.assertEqual(
            app.assistant_status.configure.call_args.kwargs["text"],
            "Ash: Listening",
        )
        app._run_on_ui_thread.assert_called_once()

    @patch("main.ash_assistant.listen_for_wake_word")
    def test_stale_worker_callbacks_cannot_update_ui(self, listen: Mock) -> None:
        app = create_app()
        stop_event = threading.Event()

        def finish_after_restart(*args: object) -> None:
            app.listener_generation += 1
            args[-1]()
            stop_event.set()

        listen.side_effect = finish_after_restart
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())

        app._voice_listener_worker(
            stop_event,
            threading.Event(),
            threading.Lock(),
            generation=0,
        )

        app.assistant_status.configure.assert_not_called()

    @patch("main.traceback.print_exc")
    @patch(
        "main.ash_assistant.listen_for_wake_word",
        side_effect=RuntimeError("microphone is busy"),
    )
    def test_worker_reports_current_listener_crash(
        self, _listen: Mock, print_traceback: Mock
    ) -> None:
        app = create_app()
        app._on_wake_error = Mock()

        app._voice_listener_worker(
            threading.Event(),
            threading.Event(),
            threading.Lock(),
        )

        _listen.assert_called_once()
        print_traceback.assert_called_once_with()
        app._on_wake_error.assert_called_once()
        self.assertIn("microphone is busy", app._on_wake_error.call_args.args[0])

    @patch("main.traceback.print_exc")
    @patch(
        "main.ash_assistant.listen_for_wake_word",
        side_effect=RuntimeError("listener stopped"),
    )
    def test_listener_shutdown_does_not_report_expected_stop(
        self, _listen: Mock, print_traceback: Mock
    ) -> None:
        app = create_app()
        app._on_wake_error = Mock()
        stop_event = threading.Event()
        stop_event.set()

        app._voice_listener_worker(
            stop_event,
            threading.Event(),
            threading.Lock(),
        )

        _listen.assert_called_once()
        print_traceback.assert_not_called()
        app._on_wake_error.assert_not_called()

    def test_schedule_query_uses_local_response_when_openrouter_is_unavailable(
        self,
    ) -> None:
        app = create_app()
        app.settings = {}
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._show_assistant_card = Mock()
        app._set_assistant_status = Mock()
        app._restore_assistant_status = Mock()
        local_response = "আজকের রুটিনের সারাংশ।"

        with (
            patch("main.ash_assistant.get_api_key", return_value="saved-key"),
            patch(
                "main.ash_assistant.ask_openrouter",
                side_effect=main.ash_assistant.OpenRouterUnavailableError(
                    "models unavailable"
                ),
            ),
            patch("main.ash_assistant.is_schedule_query", return_value=True),
            patch(
                "main.ash_assistant.build_local_schedule_response",
                return_value=local_response,
            ) as build_local,
            patch("main.ash_assistant.speak_reply") as speak,
        ):
            app._answer_voice_question(
                "আজকের রুটিন কী?",
                generation=app.listener_generation,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
            )

        build_local.assert_called_once()
        self.assertEqual(
            build_local.call_args.args[0],
            "আজকের রুটিন কী?",
        )
        self.assertIsNotNone(build_local.call_args.kwargs["target_date"])
        app._show_assistant_card.assert_called_once_with(
            local_response,
            heard_text="আজকের রুটিন কী?",
        )
        speak.assert_called_once_with(local_response, app._voice_stop)
        app._restore_assistant_status.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
