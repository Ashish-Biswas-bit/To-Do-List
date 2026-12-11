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
    app._listener_start_lock = threading.Lock()
    app._assistant_orb = None
    app.ash_enabled_flag = threading.Event()
    app.ash_enabled_flag.set()
    app._wake_restart_after_stop = False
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

    def test_wake_only_prompt_shows_thinking_after_follow_up_capture(self) -> None:
        app = create_app()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._answer_voice_question = Mock()

        with (
            patch("main.ash_assistant.play_listening_chime"),
            patch(
                "main.ash_assistant.listen_after_wake",
                return_value="what time is my class",
            ) as listen_after_wake,
        ):
            app._on_wake_detected(
                Mock(),
                Mock(),
                "Hey Ash",
                generation=0,
                listener_stop=app._wake_stop,
                busy_event=app._assistant_busy,
                microphone_lock=app._voice_mic_lock,
                voice_stop=app._voice_stop,
            )

        statuses = [
            call.kwargs["text"]
            for call in app.assistant_status.configure.call_args_list
        ]
        self.assertEqual(statuses, ["Ash: Ask now...", "Ash: Thinking..."])
        listen_after_wake.assert_called_once()
        app._answer_voice_question.assert_called_once_with(
            "what time is my class",
            generation=0,
            listener_stop=app._wake_stop,
            voice_stop=app._voice_stop,
            busy_event=app._assistant_busy,
        )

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
        app.direct_conversation_checkbox = Mock()
        app.direct_conversation_checkbox.get.return_value = 0
        app.mic_sensitivity_slider = Mock()
        app.mic_sensitivity_slider.get.return_value = 1.0
        app.ash_voice_enabled = True
        app.root = Mock()
        app._reload_reminder_jobs = Mock(return_value=True)
        app._show_info = Mock()
        app._show_error = Mock()
        app._restart_voice_listener = Mock()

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
        app._restart_voice_listener.assert_not_called()
        app._show_info.assert_called_once_with("Settings saved.")

    @patch("main.threading.Thread")
    def test_start_is_non_blocking_and_waits_for_microphone_status(
        self, thread_factory: Mock
    ) -> None:
        app = create_app()
        worker = Mock()
        thread_factory.return_value = worker

        app.start_voice_listener()

        worker.start.assert_called_once_with()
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

    @patch("main.threading.Thread")
    def test_repeated_start_reuses_the_live_listener(
        self, thread_factory: Mock
    ) -> None:
        app = create_app()
        worker = Mock()
        worker.is_alive.return_value = True
        thread_factory.return_value = worker

        app.start_voice_listener()
        app.start_voice_listener()

        thread_factory.assert_called_once()
        worker.start.assert_called_once_with()

    @patch("main.threading.Thread")
    def test_restart_waits_for_previous_listener_to_release_microphone(
        self, thread_factory: Mock
    ) -> None:
        app = create_app()
        previous_thread = Mock()
        previous_thread.is_alive.return_value = True
        app._wake_thread = previous_thread
        app._wake_stop.set()

        app.start_voice_listener()

        thread_factory.assert_not_called()
        previous_thread.join.assert_not_called()
        self.assertTrue(app._wake_restart_after_stop)

    @patch("main.ash_assistant.stop_wake_listener")
    @patch("main.ash_assistant.stop_speech")
    @patch("main.database.set_settings")
    def test_disabling_ash_pauses_without_closing_microphone(
        self,
        _set_settings: Mock,
        _stop_speech: Mock,
        stop_listener: Mock,
    ) -> None:
        app = create_app()
        app._update_ash_voice_button = Mock()
        app._set_assistant_status = Mock()

        app._toggle_ash_voice()

        self.assertFalse(app.ash_enabled_flag.is_set())
        self.assertFalse(app.ash_voice_enabled)
        stop_listener.assert_not_called()
        self.assertFalse(app._wake_stop.is_set())

    @patch("main.threading.Thread")
    def test_enabling_ash_resumes_existing_listener(self, thread_factory: Mock) -> None:
        app = create_app()
        app.ash_enabled_flag.clear()
        app._voice_stop.set()
        current_thread = Mock()
        current_thread.is_alive.return_value = True
        app._wake_thread = current_thread
        app._set_assistant_status = Mock()

        app.start_voice_listener()

        self.assertTrue(app.ash_enabled_flag.is_set())
        self.assertFalse(app._voice_stop.is_set())
        thread_factory.assert_not_called()
        current_thread.join.assert_not_called()

    @patch("main.ash_assistant.listen_for_wake_word")
    def test_worker_passes_direct_mode_and_microphone_ready_callback(
        self, listen: Mock
    ) -> None:
        app = create_app()
        stop_event = threading.Event()

        def finish_after_read(*args: object) -> None:
            direct_mode_enabled = args[-3]
            microphone_ready = args[-2]
            listener_enabled = args[-1]
            self.assertFalse(direct_mode_enabled())
            self.assertTrue(listener_enabled())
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

    @patch("main.ash_assistant.listen_for_wake_word")
    def test_transient_microphone_error_schedules_listener_restart(
        self, listen: Mock
    ) -> None:
        app = create_app()
        app.root = Mock()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._set_assistant_status = Mock()
        app._show_assistant_card = Mock()

        def fail_with_microphone_error(*args: object) -> None:
            on_error = args[4]
            on_error("Microphone audio capture failed (OSError): device reset")

        listen.side_effect = fail_with_microphone_error

        app._voice_listener_worker(
            threading.Event(),
            threading.Event(),
            threading.Lock(),
            generation=app.listener_generation,
            voice_stop=app._voice_stop,
        )

        app.root.after.assert_called_once_with(1000, app.start_voice_listener)
        self.assertEqual(app._wake_restart_attempts, 1)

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
        app._voice_mic_lock = threading.Lock()
        app._task_checkin_stop = threading.Event()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        app._finish_task_checkin_flow = Mock()
        return app

    def test_yes_response_marks_the_task_complete(self) -> None:
        app = self._app()
        with (
            patch("main.ash_assistant.speak_reply"),
            patch(
                "main.ash_assistant.listen_for_task_checkin",
                return_value="হ্যাঁ, হয়ে গেছে",
            ),
            patch("main.database.set_task_status") as set_status,
        ):
            app._run_task_checkin_flow(12, 34, "Study chapter")

        set_status.assert_called_once_with(34, "Done")
        app._finish_task_checkin_flow.assert_called_once()
        self.assertEqual(app._finish_task_checkin_flow.call_args.args[0], "done")

    def test_no_response_marks_schedule_incomplete_and_leaves_task_pending(self) -> None:
        app = self._app()
        with (
            patch("main.ash_assistant.speak_reply") as speak,
            patch(
                "main.ash_assistant.listen_for_task_checkin",
                return_value="না",
            ),
            patch("main.database.set_schedule_checkin_status") as set_status,
            patch("main.database.set_task_status") as task_status,
        ):
            app._run_task_checkin_flow(12, 34, "Study chapter")

        set_status.assert_called_once_with(12, "incomplete")
        task_status.assert_not_called()
        self.assertEqual(speak.call_count, 2)
        self.assertEqual(app._finish_task_checkin_flow.call_args.args[0], "incomplete")

    def test_no_voice_response_leaves_task_pending_and_requests_manual_action(
        self,
    ) -> None:
        app = self._app()
        with (
            patch("main.ash_assistant.speak_reply"),
            patch("main.ash_assistant.listen_for_task_checkin", return_value=""),
            patch("main.database.set_task_status") as set_status,
            patch("main.database.extend_task_schedule") as extend,
        ):
            app._run_task_checkin_flow(12, 34, "Study chapter")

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
