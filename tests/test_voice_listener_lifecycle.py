import threading
import unittest
from unittest.mock import Mock, patch

import main


class VoiceListenerLifecycleTests(unittest.TestCase):
    @patch("main.threading.Thread")
    def test_start_voice_listener_sets_listening_after_start(
        self, thread_factory: Mock
    ) -> None:
        app = object.__new__(main.StudyPlannerApp)
        app.ash_voice_enabled = True
        app._closing = False
        app._wake_thread = None
        app._wake_stop = threading.Event()
        app._voice_stop = threading.Event()
        app._assistant_busy = threading.Event()
        app._voice_mic_lock = threading.Lock()
        app._wake_restart_pending = False
        app.assistant_status = Mock()
        worker = Mock()
        thread_factory.return_value = worker

        app.start_voice_listener()

        worker.start.assert_called_once_with()
        app.assistant_status.configure.assert_called_once()
        self.assertEqual(
            app.assistant_status.configure.call_args.kwargs["text"],
            "Ash: Listening",
        )

    @patch("main.ash_assistant.listen_for_wake_word")
    def test_listener_worker_reads_direct_mode_with_a_safe_default(
        self, listen: Mock
    ) -> None:
        app = object.__new__(main.StudyPlannerApp)
        app.settings = {}
        app._on_wake_error = Mock()
        stop_event = threading.Event()

        def finish_after_read(*args: object) -> None:
            direct_mode_enabled = args[-1]
            self.assertFalse(direct_mode_enabled())
            stop_event.set()

        listen.side_effect = finish_after_read
        app._voice_listener_worker(
            stop_event,
            threading.Event(),
            threading.Lock(),
        )

        app._on_wake_error.assert_not_called()

    def test_listener_restart_joins_previous_thread_in_one_second_steps(self) -> None:
        app = object.__new__(main.StudyPlannerApp)
        app._closing = False
        app._run_on_ui_thread = Mock()
        previous_thread = Mock()
        previous_thread.is_alive.side_effect = (True, False)

        app._wait_for_previous_listener(previous_thread)

        previous_thread.join.assert_called_once_with(timeout=1.0)
        app._run_on_ui_thread.assert_called_once_with(
            app._finish_listener_restart
        )

    @patch("main.traceback.print_exc")
    @patch(
        "main.ash_assistant.listen_for_wake_word",
        side_effect=RuntimeError("microphone is busy"),
    )
    def test_listener_worker_prints_traceback_and_reports_crash(
        self, _listen: Mock, print_traceback: Mock
    ) -> None:
        app = object.__new__(main.StudyPlannerApp)
        app._on_wake_error = Mock()

        app._voice_listener_worker(
            threading.Event(),
            threading.Event(),
            threading.Lock(),
        )

        print_traceback.assert_called_once_with()
        app._on_wake_error.assert_called_once_with(
            "Ash listener crashed (RuntimeError): microphone is busy"
        )

    @patch("main.traceback.print_exc")
    @patch(
        "main.ash_assistant.listen_for_wake_word",
        side_effect=RuntimeError("listener stopped"),
    )
    def test_listener_shutdown_does_not_report_expected_stop(
        self, _listen: Mock, print_traceback: Mock
    ) -> None:
        app = object.__new__(main.StudyPlannerApp)
        app._on_wake_error = Mock()
        stop_event = threading.Event()
        stop_event.set()

        app._voice_listener_worker(
            stop_event,
            threading.Event(),
            threading.Lock(),
        )

        print_traceback.assert_not_called()
        app._on_wake_error.assert_not_called()


if __name__ == "__main__":
    unittest.main()
