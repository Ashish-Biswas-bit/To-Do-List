from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

import main


@unittest.skipUnless(main.sys.platform == "win32", "Windows mutex behavior.")
class SingleInstanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_mutex = main._SINGLE_INSTANCE_MUTEX
        main._SINGLE_INSTANCE_MUTEX = None

    def tearDown(self) -> None:
        main._SINGLE_INSTANCE_MUTEX = self.previous_mutex

    @patch("main.ctypes.get_last_error", return_value=main.ERROR_ALREADY_EXISTS)
    @patch("main.ctypes.WinDLL")
    def test_existing_instance_is_activated_and_duplicate_handle_closed(
        self,
        load_library: Mock,
        _get_last_error: Mock,
    ) -> None:
        kernel32 = Mock()
        kernel32.CreateMutexW.return_value = 1234
        user32 = Mock()
        user32.FindWindowW.return_value = 5678
        load_library.side_effect = (kernel32, user32)

        self.assertFalse(main._acquire_single_instance())

        user32.FindWindowW.assert_called_once_with(None, main.APP_TITLE)
        user32.ShowWindow.assert_called_once_with(5678, 9)
        user32.SetForegroundWindow.assert_called_once_with(5678)
        kernel32.CloseHandle.assert_called_once_with(1234)
        self.assertIsNone(main._SINGLE_INSTANCE_MUTEX)

    @patch("main.ctypes.get_last_error", return_value=0)
    @patch("main.ctypes.WinDLL")
    def test_first_instance_retains_mutex_handle(
        self,
        load_library: Mock,
        _get_last_error: Mock,
    ) -> None:
        kernel32 = Mock()
        kernel32.CreateMutexW.return_value = 1234
        load_library.return_value = kernel32

        self.assertTrue(main._acquire_single_instance())

        kernel32.CreateMutexW.assert_called_once_with(
            None,
            False,
            main.SINGLE_INSTANCE_MUTEX_NAME,
        )
        self.assertEqual(main._SINGLE_INSTANCE_MUTEX, 1234)


if __name__ == "__main__":
    unittest.main()
