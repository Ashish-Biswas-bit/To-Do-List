import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import main


def create_app() -> main.StudyPlannerApp:
    app = object.__new__(main.StudyPlannerApp)
    app.ash_voice_enabled = True
    app._closing = False
    app.listener_generation = 0
    app.settings = {}
    app._wake_stop = threading.Event()
    app._hotkey_stop = threading.Event()
    app._hold_to_talk_down = threading.Event()
    app._hold_to_talk_lock = threading.Lock()
    app._hold_to_talk_started_at = 0.0
    app._hold_to_talk_elapsed = 0.0
    app._hold_to_talk_capture_failed = False
    app._hotkey_thread = None
    app._push_to_talk_thread = None
    app._voice_stop = threading.Event()
    app._assistant_busy = threading.Event()
    app._request_token = 0
    app._request_token_lock = threading.Lock()
    app._assistant_orb = None
    app.orb_window = None
    app._voice_exit_pending = False
    app._exit_after_id = None
    app._tray_icon = None
    app._task_checkin_stop = threading.Event()
    app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
    app._hold_to_talk_duration = Mock(return_value=0.4)
    app.ash_enabled_flag = threading.Event()
    app.ash_enabled_flag.set()
    app.ash_voice_button = Mock()
    app.assistant_status = Mock()
    return app


class VoiceListenerLifecycleTests(unittest.TestCase):
    def test_windows_uses_selector_loop_policy_for_edge_tts(self) -> None:
        if main.sys.platform != "win32":
            self.skipTest("Windows event-loop policy is platform-specific.")

        self.assertIsInstance(
            main.asyncio.get_event_loop_policy(),
            main.asyncio.WindowsSelectorEventLoopPolicy,
        )

    def test_voice_stop_dismissal_does_not_request_a_follow_up(self) -> None:
        app = create_app()
        app._answer_voice_question = Mock()
        app._start_voice_exit = Mock()
        with (
            patch("main.ash_assistant.record_push_to_talk", return_value="stop"),
            patch(
                "main.ash_assistant.is_voice_dismissal_command",
                return_value=True,
            ),
            patch.object(app, "_dismiss_assistant_voice") as dismiss,
        ):
            app._capture_push_to_talk_command(0)

        dismiss.assert_called_once_with(app._voice_stop, app._assistant_busy)
        app._start_voice_exit.assert_not_called()
        app._answer_voice_question.assert_not_called()

    def test_released_push_to_talk_transcript_enters_answer_pipeline(self) -> None:
        app = create_app()
        app._answer_voice_question = Mock()
        with patch(
            "main.ash_assistant.record_push_to_talk",
            return_value="আজকের রুটিন বলো",
        ):
            app._capture_push_to_talk_command(0)

        app._answer_voice_question.assert_called_once_with(
            "আজকের রুটিন বলো",
            generation=app.listener_generation,
            listener_stop=app._wake_stop,
            voice_stop=app._voice_stop,
            busy_event=app._assistant_busy,
            request_token=0,
        )

    def test_open_app_voice_command_opens_interface_without_querying_assistant(self) -> None:
        app = create_app()
        app._answer_voice_question = Mock()
        app.show_app = Mock()
        app._hide_assistant_orb = Mock()
        with (
            patch(
                "main.ash_assistant.record_push_to_talk",
                return_value="open interface",
            ),
            patch("main.ash_assistant.speak_reply") as speak_reply,
        ):
            app._capture_push_to_talk_command(0)

        app.show_app.assert_called_once_with()
        speak_reply.assert_called_once_with(
            "অবশ্যই, স্টাডিফ্লো ইন্টারফেস ওপেন করে দিয়েছি।",
            app._voice_stop,
        )
        app._answer_voice_question.assert_not_called()
        app._hide_assistant_orb.assert_called_once_with()

    def test_exit_app_voice_command_uses_exit_flow_before_ai_query(self) -> None:
        app = create_app()
        app._answer_voice_question = Mock()
        app._start_voice_exit = Mock()
        with patch(
            "main.ash_assistant.record_push_to_talk",
            return_value="please exit StudyFlow",
        ):
            app._capture_push_to_talk_command(0)

        app._start_voice_exit.assert_called_once_with(app._voice_stop)
        app._answer_voice_question.assert_not_called()

    def test_voice_exit_speaks_goodbye_and_has_an_eighteen_hundred_ms_limit(self) -> None:
        app = create_app()
        app.root = Mock()
        app.root.after.return_value = "exit-timeout"
        app._set_assistant_status = Mock()
        app.quit = Mock()
        with (
            patch("main.ash_assistant.speak_reply") as speak_reply,
            patch("main.threading.Thread") as thread_factory,
        ):
            app._start_voice_exit(app._voice_stop)
            speak_goodbye = thread_factory.call_args.kwargs["target"]
            speak_goodbye()

        app.root.after.assert_called_once_with(1800, app._finish_voice_exit)
        speak_reply.assert_called_once_with(
            "ঠিক আছে, স্টাডিফ্লো বন্ধ করছি। ভালো থেকো!",
            app._voice_stop,
        )
        app.quit.assert_called_once_with(force_process_exit=True)
        self.assertTrue(app._voice_exit_pending)

    def test_show_app_restores_window_and_temporarily_raises_it(self) -> None:
        app = create_app()
        app.root = Mock()
        app._tray_icon = Mock()
        tray_icon = app._tray_icon

        app.show_app()

        app.root.deiconify.assert_called_once_with()
        app.root.state.assert_called_once_with("normal")
        app.root.lift.assert_called_once_with()
        app.root.attributes.assert_any_call("-topmost", True)
        delay, clear_topmost = app.root.after.call_args.args
        self.assertEqual(delay, 150)
        clear_topmost()
        app.root.attributes.assert_any_call("-topmost", False)
        app.root.focus_force.assert_called_once_with()
        tray_icon.stop.assert_called_once_with()
        self.assertIsNone(app._tray_icon)

    def test_windows_autostart_writes_and_removes_the_run_entry(self) -> None:
        run_key = Mock()
        winreg = SimpleNamespace(
            HKEY_CURRENT_USER=1,
            KEY_SET_VALUE=2,
            REG_SZ=3,
            CreateKeyEx=MagicMock(),
            SetValueEx=Mock(),
            DeleteValue=Mock(),
        )
        winreg.CreateKeyEx.return_value.__enter__.return_value = run_key
        with (
            patch("main._windows_autostart_available", return_value=True),
            patch.dict("sys.modules", {"winreg": winreg}),
        ):
            main._configure_windows_autostart(True)
            main._configure_windows_autostart(False)

        self.assertEqual(
            winreg.SetValueEx.call_args.args,
            (
                run_key,
                "StudyFlow",
                0,
                winreg.REG_SZ,
                f'"{main.sys.executable}" --start-minimized',
            ),
        )
        winreg.DeleteValue.assert_called_once_with(run_key, "StudyFlow")

    def test_voice_exit_quit_stops_services_releases_mutex_and_exits_process(self) -> None:
        app = create_app()
        app.root = Mock()
        app.notifier = Mock()
        app.executor = Mock()
        app._tray_icon = Mock()
        tray_icon = app._tray_icon
        with (
            patch("main.ash_assistant.interrupt_speech") as interrupt,
            patch("main._release_single_instance_mutex") as release_mutex,
            patch("main.os._exit") as process_exit,
        ):
            app.quit(force_process_exit=True)

        app.notifier.stop.assert_called_once_with()
        tray_icon.stop.assert_called_once_with()
        app.executor.shutdown.assert_called_once_with(
            wait=False,
            cancel_futures=True,
        )
        interrupt.assert_called_once_with(app._voice_stop)
        release_mutex.assert_called_once_with()
        app.root.destroy.assert_called_once_with()
        process_exit.assert_called_once_with(0)

    def test_empty_push_to_talk_transcript_speaks_retry_prompt_and_restores_standby(self) -> None:
        app = create_app()
        app._set_assistant_status = Mock()
        app._hide_assistant_orb = Mock()
        with (
            patch("main.ash_assistant.record_push_to_talk", return_value=""),
            patch("main.ash_assistant.speak_reply") as speak_reply,
        ):
            app._capture_push_to_talk_command(0)

        speak_reply.assert_called_once_with(
            "দুঃখিত, আমি ঠিক শুনতে পাইনি। আবার বলো।",
            app._voice_stop,
        )
        app._set_assistant_status.assert_called_with("Ash: Standby")
        app._hide_assistant_orb.assert_called_once_with()
        self.assertFalse(app._assistant_busy.is_set())

    def test_push_to_talk_capture_exception_speaks_error_and_restores_standby(self) -> None:
        app = create_app()
        app._set_assistant_status = Mock()
        app._hide_assistant_orb = Mock()
        with (
            patch(
                "main.ash_assistant.record_push_to_talk",
                side_effect=OSError("microphone unavailable"),
            ),
            patch("main.ash_assistant.speak_reply") as speak_reply,
            patch("main.traceback.print_exc") as print_traceback,
        ):
            app._capture_push_to_talk_command(0)

        print_traceback.assert_called_once_with()
        speak_reply.assert_called_once_with(
            "দুঃখিত, একটি সমস্যা হয়েছে। আবার চেষ্টা করো।",
            app._voice_stop,
        )
        app._set_assistant_status.assert_called_with("Ash: Standby")
        app._hide_assistant_orb.assert_called_once_with()
        self.assertFalse(app._assistant_busy.is_set())

    def test_right_control_key_mapping_does_not_poll_left_control(self) -> None:
        app = create_app()
        app.settings = {"hold_to_talk_key": "f9"}
        with patch.object(
            main.StudyPlannerApp,
            "_windows_key_is_down",
            return_value=True,
        ) as key_is_down:
            self.assertTrue(app._configured_hold_key_is_down())

        key_is_down.assert_called_once_with(main.VK_RCONTROL)
        self.assertEqual(main.VK_RCONTROL, 0xA3)

    def test_hold_to_talk_press_cancels_the_active_voice_request(self) -> None:
        app = create_app()
        app._assistant_busy.set()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._set_assistant_status = Mock()
        app._show_assistant_orb = Mock()
        interrupted_request = app._voice_stop

        with (
            patch(
                "main.ash_assistant.interrupt_speech",
                side_effect=lambda event: event.set(),
            ) as interrupt,
            patch("main.threading.Thread") as thread_factory,
        ):
            app._on_hold_to_talk_pressed()

        self.assertEqual(app._request_token, 1)
        self.assertTrue(app._hold_to_talk_down.is_set())
        self.assertTrue(interrupted_request.is_set())
        self.assertIsNot(app._voice_stop, interrupted_request)
        self.assertFalse(app._voice_stop.is_set())
        self.assertTrue(app._assistant_busy.is_set())
        interrupt.assert_called_once_with(interrupted_request)
        app._set_assistant_status.assert_called_once_with("Ash: Listening...")
        app._show_assistant_orb.assert_called_once_with("listening")
        thread_factory.return_value.start.assert_called_once_with()

    def test_hold_release_switches_to_thinking_and_clears_interrupt_event(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._set_assistant_status = Mock()
        app._show_assistant_orb = Mock()
        app._hold_to_talk_started_at = time.monotonic() - 0.4
        app._hold_to_talk_down.set()
        app._voice_stop.set()

        app._on_hold_to_talk_released()

        self.assertFalse(app._hold_to_talk_down.is_set())
        self.assertFalse(app._voice_stop.is_set())
        app._set_assistant_status.assert_called_once_with("Ash: Thinking...")
        app._show_assistant_orb.assert_called_once_with("thinking")

    def test_hold_to_talk_short_tap_is_discarded(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._set_assistant_status = Mock()
        app._hide_assistant_orb = Mock()
        app._hold_to_talk_started_at = time.monotonic() - 0.1
        app._voice_stop.set()

        app._on_hold_to_talk_released()

        self.assertFalse(app._hold_to_talk_down.is_set())
        self.assertFalse(app._voice_stop.is_set())
        app._set_assistant_status.assert_called_once_with("Ash: Standby")
        app._hide_assistant_orb.assert_called_once_with()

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
        app.gemini_model_menu = Mock()
        app.gemini_model_menu.get.return_value = (
            main.ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL
        )
        app.gemini_api_key_entry = Mock()
        app.gemini_api_key_entry.get.return_value = "gemini-key"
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
        app.settings = {}
        app.mic_sensitivity_slider = Mock()
        app.mic_sensitivity_slider.get.return_value = 1.0
        app.ash_voice_enabled = True
        app.root = Mock()
        app._reload_reminder_jobs = Mock(return_value=True)
        app._show_info = Mock()
        app._show_error = Mock()

        with (
            patch("main.ash_assistant.save_gemini_api_key"),
            patch("main.ash_assistant.save_groq_stt_key"),
            patch("main.ash_assistant.save_elevenlabs_api_key"),
            patch("main.database.set_settings") as set_settings,
            patch("main.database.get_settings", return_value={}),
        ):
            app.save_settings()

        saved = set_settings.call_args.args[0]
        self.assertEqual(
            saved["gemini_model"],
            main.ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
        )
        self.assertEqual(saved["mic_sensitivity"], "1.0")
        self.assertNotIn("hold_to_talk_key", saved)
        app._show_info.assert_called_once_with("Settings saved.")

    @patch("main.threading.Thread")
    def test_start_enters_standby_without_opening_a_microphone(
        self, thread_factory: Mock
    ) -> None:
        app = create_app()
        app._set_voice_standby()

        thread_factory.assert_not_called()
        self.assertEqual(
            app.assistant_status.configure.call_args.kwargs["text"],
            "Ash: Standby",
        )
        self.assertFalse(app._wake_stop.is_set())

    @patch("main.threading.Thread")
    def test_repeated_start_stays_in_standby_without_a_listener_thread(
        self, thread_factory: Mock
    ) -> None:
        app = create_app()
        app._set_voice_standby()
        app._set_voice_standby()

        thread_factory.assert_not_called()
        self.assertEqual(
            app.assistant_status.configure.call_args.kwargs["text"],
            "Ash: Standby",
        )

    @patch("main.database.set_settings")
    def test_disabling_ash_cancels_push_to_talk_and_enters_off_state(
        self, _set_settings: Mock
    ) -> None:
        app = create_app()
        app._update_ash_voice_button = Mock()
        app._set_assistant_status = Mock()

        app._toggle_ash_voice()

        self.assertFalse(app.ash_enabled_flag.is_set())
        self.assertFalse(app.ash_voice_enabled)
        self.assertTrue(app._wake_stop.is_set())

    @patch("main.threading.Thread")
    def test_enabling_ash_enters_standby_without_opening_microphone(
        self, thread_factory: Mock
    ) -> None:
        app = create_app()
        app.ash_enabled_flag.clear()
        app._voice_stop.set()
        app._set_assistant_status = Mock()

        app._set_voice_standby()

        self.assertTrue(app.ash_enabled_flag.is_set())
        self.assertFalse(app._voice_stop.is_set())
        self.assertFalse(app._wake_stop.is_set())
        thread_factory.assert_not_called()

    def test_schedule_query_uses_local_response_when_gemini_is_unavailable(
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
            patch("main.ash_assistant.get_gemini_api_key", return_value="saved-key"),
            patch("main.database.get_tasks", return_value=[]),
            patch("main.database.get_all_task_history", return_value=[]),
            patch("main.database.get_weekly_classes", return_value=[]),
            patch("main.database.get_schedules", return_value=[]),
            patch(
                "main.ash_assistant.ask_gemini",
                side_effect=main.ash_assistant.GeminiUnavailableError(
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

    def test_assistant_reply_uses_the_orb_instead_of_a_text_card(self) -> None:
        app = create_app()
        app.root = Mock()
        app._show_assistant_orb = Mock()

        app._show_assistant_card(
            "This response stays spoken, not in a popup.",
            heard_text="voice command",
        )

        app._show_assistant_orb.assert_called_once_with("thinking")

    def test_assistant_status_drives_the_orb_state(self) -> None:
        app = create_app()
        app.root = Mock()
        app._show_assistant_orb = Mock()

        app._set_assistant_status("Ash: Speaking...")

        app._show_assistant_orb.assert_called_once_with("speaking")

    def test_standby_hides_the_orb_until_right_control_is_held(self) -> None:
        app = create_app()
        app.root = Mock()
        app._show_assistant_orb = Mock()
        app._hide_assistant_orb = Mock()

        app._set_assistant_status("Ash: Standby")

        app._show_assistant_orb.assert_not_called()
        app._hide_assistant_orb.assert_called_once_with()

    def test_clicking_orb_invalidates_requests_and_stops_speech(self) -> None:
        app = create_app()
        app._assistant_busy.set()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._set_assistant_status = Mock()
        app._hide_assistant_orb = Mock()

        with patch(
            "main.ash_assistant.interrupt_speech",
            side_effect=lambda event: event.set(),
        ) as interrupt:
            app._stop_assistant_voice()

        self.assertEqual(app._request_token, 1)
        self.assertTrue(app._voice_stop.is_set())
        self.assertFalse(app._assistant_busy.is_set())
        interrupt.assert_called_once_with(app._voice_stop)
        app._hide_assistant_orb.assert_called_once_with()

    def test_assistant_speaks_without_a_mid_playback_microphone_monitor(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app.settings = {}

        with (
            patch("main.ash_assistant.get_gemini_api_key", return_value="key"),
            patch(
                "main.ash_assistant.classify_voice_command",
                return_value={
                    "action": "QUERY_SCHEDULE",
                    "response": "The answer",
                },
            ),
            patch(
                "main.ash_assistant.clean_bangla_response",
                side_effect=lambda value: value,
            ),
            patch("main.ash_assistant.speak_reply") as speak,
        ):
            app._answer_voice_question(
                "What is my schedule?",
                generation=app.listener_generation,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
                request_token=0,
            )

        speak.assert_called_once_with("The answer", app._voice_stop)
        self.assertFalse(app._voice_stop.is_set())
        self.assertFalse(app._assistant_busy.is_set())

    def test_stale_request_does_not_speak_after_a_newer_token_arrives(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())

        def classify_and_supersede(*_args: object, **_kwargs: object) -> dict:
            app._next_voice_request_token()
            return {"action": "QUERY_SCHEDULE", "response": "Old response"}

        with (
            patch("main.ash_assistant.get_gemini_api_key", return_value="key"),
            patch(
                "main.ash_assistant.classify_voice_command",
                side_effect=classify_and_supersede,
            ),
            patch("main.ash_assistant.speak_reply") as speak,
        ):
            app._answer_voice_question(
                "What is my schedule?",
                generation=app.listener_generation,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
            )

        speak.assert_not_called()

    @patch("main.AssistantOrb")
    def test_existing_orb_is_reused_instead_of_opening_another_window(
        self, orb_factory: Mock
    ) -> None:
        app = create_app()
        app.root = Mock()
        existing_orb = Mock()
        existing_orb.destroyed = False
        app._assistant_orb = existing_orb

        app._show_assistant_orb("thinking")

        existing_orb.set_state.assert_called_once_with("thinking")
        orb_factory.assert_not_called()

    def test_pending_summary_uses_local_database_answer_without_gemini_key(
        self,
    ) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._show_assistant_card = Mock()
        app._set_assistant_status = Mock()
        app._restore_assistant_status = Mock()
        response = "এখন দুটি কাজ পেন্ডিং আছে।"

        with (
            patch(
                "main.ash_assistant.get_gemini_api_key",
                side_effect=RuntimeError("no credential store"),
            ),
            patch(
                "main.ash_assistant.build_local_voice_answer",
                return_value=response,
            ) as answer_locally,
            patch("main.ash_assistant.speak_reply") as speak,
        ):
            app._answer_voice_question(
                "কুইক সামারি তে দুইটা পেন্ডিং দেখাচ্ছে",
                generation=app.listener_generation,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
            )

        answer_locally.assert_called_once()
        self.assertIn("কুইক সামারি", answer_locally.call_args.args[0])
        app._show_assistant_card.assert_called_once_with(
            response,
            heard_text="কুইক সামারি তে দুইটা পেন্ডিং দেখাচ্ছে",
        )
        speak.assert_called_once_with(response, app._voice_stop)

    def test_stopping_current_reply_does_not_disable_future_voice_answers(
        self,
    ) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._show_assistant_card = Mock()
        app._set_assistant_status = Mock()
        app._restore_assistant_status = Mock()
        intent = {"action": "QUERY_SCHEDULE", "response": "ভালো আছি।"}

        def stop_first_reply(_text: str, _stop_event: threading.Event) -> None:
            if speak.call_count == 1:
                app._stop_assistant_voice()

        with (
            patch("main.ash_assistant.get_gemini_api_key", return_value="key"),
            patch(
                "main.ash_assistant.classify_voice_command",
                return_value=intent,
            ),
            patch("main.ash_assistant.stop_speech"),
            patch(
                "main.ash_assistant.speak_reply",
                side_effect=stop_first_reply,
            ) as speak,
        ):
            for _ in range(2):
                app._answer_voice_question(
                    "আজকে কেমন আছো?",
                    generation=app.listener_generation,
                    listener_stop=app._wake_stop,
                    voice_stop=app._voice_stop,
                    busy_event=app._assistant_busy,
                )
                self.assertFalse(app._voice_stop.is_set())

        self.assertEqual(speak.call_count, 2)
        self.assertFalse(app._assistant_busy.is_set())

    def test_voice_cancel_skips_gemini_key_lookup(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._show_assistant_card = Mock()
        app._set_assistant_status = Mock()
        app._restore_assistant_status = Mock()
        app._execute_voice_schedule_action = Mock(
            return_value="হয়ে গেছে! শিডিউলটি বাতিল করেছি।"
        )
        intent = {
            "action": "CANCEL_SCHEDULE",
            "match_status": "matched",
            "target_type": "schedule",
            "target_id": 7,
            "target_title": "AI Class",
        }

        with (
            patch(
                "main.ash_assistant.get_gemini_api_key",
                side_effect=AssertionError("cancellation must work offline"),
            ) as get_key,
            patch(
                "main.ash_assistant.classify_voice_command",
                return_value=intent,
            ) as classify,
            patch("main.ash_assistant.speak_reply"),
        ):
            app._answer_voice_question(
                "এই ক্লাস সিডিউলে ডিলিট করো",
                generation=app.listener_generation,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
            )

        get_key.assert_not_called()
        self.assertEqual(classify.call_args.args[1], "")
        app._execute_voice_schedule_action.assert_called_once_with(
            intent,
            "এই ক্লাস সিডিউলে ডিলিট করো",
        )

    def test_gemini_failure_diagnostic_is_not_passed_to_the_assistant_card(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._show_assistant_card = Mock()
        app._set_assistant_status = Mock()
        app._restore_assistant_status = Mock()

        def classify(
            _question: str,
            _api_key: str,
            _model: str,
        ) -> dict[str, str]:
            return {
                "action": "QUERY_SCHEDULE",
                "response": "স্থানীয় সময়সূচির উত্তর।",
            }

        with (
            patch("main.ash_assistant.get_gemini_api_key", return_value="saved-key"),
            patch("main.ash_assistant.classify_voice_command", side_effect=classify),
            patch("main.ash_assistant.speak_reply"),
        ):
            app._answer_voice_question(
                "আজকের schedule বলো",
                generation=app.listener_generation,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
            )

        self.assertNotIn("diagnostic", app._show_assistant_card.call_args.kwargs)

    def test_completion_command_skips_gemini_key_lookup(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._show_assistant_card = Mock()
        app._set_assistant_status = Mock()
        app._restore_assistant_status = Mock()
        app._execute_voice_schedule_action = Mock(
            return_value="দারুণ! কাজটি কমপ্লিট হিসেবে মার্ক করে দিয়েছি।"
        )
        intent = {"action": "MARK_COMPLETE", "task_id": 1}

        with (
            patch(
                "main.ash_assistant.get_gemini_api_key",
                side_effect=AssertionError("completion should not require Gemini"),
            ) as get_key,
            patch(
                "main.ash_assistant.classify_voice_command",
                return_value=intent,
            ) as classify,
            patch("main.ash_assistant.speak_reply") as speak,
        ):
            app._answer_voice_question(
                "আজকের Math Practice কমপ্লিট হয়েছে",
                generation=app.listener_generation,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
            )

        get_key.assert_not_called()
        self.assertEqual(classify.call_args.args[1], "")
        app._execute_voice_schedule_action.assert_called_once_with(
            intent,
            "আজকের Math Practice কমপ্লিট হয়েছে",
        )
        speak.assert_called_once_with(
            "দারুণ! কাজটি কমপ্লিট হিসেবে মার্ক করে দিয়েছি।",
            app._voice_stop,
        )

    def test_assistant_error_uses_female_voice_pipeline(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._show_assistant_card = Mock()
        app._set_assistant_status = Mock()
        app._restore_assistant_status = Mock()

        with (
            patch("main.ash_assistant.speak_reply") as speak_reply,
            patch("main.ash_assistant.speak_offline") as speak_offline,
        ):
            app._assistant_failed(
                "Gemini is unavailable.",
                speak_fallback=True,
                generation=0,
                listener_stop=app._wake_stop,
                voice_stop=app._voice_stop,
                busy_event=app._assistant_busy,
            )

        speak_reply.assert_called_once_with(
            "Ash could not reach Google Gemini. Please check your "
            "Gemini API key or internet connection.",
            app._voice_stop,
        )
        speak_offline.assert_not_called()
        app._restore_assistant_status.assert_called_once_with()


class TaskCheckinFlowTests(unittest.TestCase):
    def _app(self) -> main.StudyPlannerApp:
        app = object.__new__(main.StudyPlannerApp)
        app._task_checkin_stop = threading.Event()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._finish_task_checkin_flow = Mock()
        return app

    def test_checkin_uses_buttons_without_opening_a_background_microphone(self) -> None:
        app = self._app()
        with (
            patch("main.ash_assistant.speak_reply") as speak,
            patch("main.ash_assistant.listen_for_task_checkin") as listen,
            patch("main.database.set_task_status") as set_status,
            patch("main.database.extend_task_schedule") as extend,
        ):
            app._run_task_checkin_flow(12, "Study chapter")

        speak.assert_called_once()
        listen.assert_not_called()
        set_status.assert_not_called()
        extend.assert_not_called()
        self.assertEqual(app._finish_task_checkin_flow.call_args.args[0], "timeout")

    def test_manual_unable_to_finish_marks_only_the_schedule_incomplete(self) -> None:
        app = self._app()
        app._task_checkin_schedule_id = 12
        app._task_checkin_task_id = 34
        app.refresh_all = Mock()
        app._set_task_checkin_status = Mock()
        app._finish_task_checkin = Mock()

        with (
            patch("main.database.set_schedule_checkin_status") as set_status,
            patch("main.database.set_task_status") as set_task_status,
        ):
            app._resolve_task_checkin("incomplete")

        set_status.assert_called_once_with(12, "incomplete")
        set_task_status.assert_not_called()
        app.refresh_all.assert_called_once_with()
        app._finish_task_checkin.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
