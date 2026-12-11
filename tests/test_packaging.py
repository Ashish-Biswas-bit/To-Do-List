from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app_paths
import build_exe
import database
import main


class AppPathTests(unittest.TestCase):
    def test_windows_user_data_uses_appdata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with (
                patch("app_paths.sys.platform", "win32"),
                patch.dict(os.environ, {"APPDATA": temporary_directory}),
            ):
                self.assertEqual(
                    app_paths.user_data_dir(),
                    Path(temporary_directory) / "StudyFlow",
                )

    def test_resource_path_uses_pyinstaller_bundle_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.object(sys, "_MEIPASS", temporary_directory, create=True):
                self.assertEqual(
                    app_paths.resource_path(Path("assets") / "alarm.wav"),
                    Path(temporary_directory) / "assets" / "alarm.wav",
                )


class LegacyDatabaseMigrationTests(unittest.TestCase):
    def test_first_startup_copies_legacy_database_without_losing_records(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            legacy_path = root / "legacy.db"
            target_path = root / "appdata" / "StudyFlow" / "study_planner.db"
            target_path.parent.mkdir(parents=True)
            with closing(sqlite3.connect(legacy_path)) as connection:
                connection.execute(
                    "CREATE TABLE preserved_records (name TEXT NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO preserved_records (name) VALUES (?)",
                    ("existing class",),
                )
                connection.commit()

            with (
                patch.multiple(
                    database,
                    APP_DATA_DIR=target_path.parent,
                    DB_PATH=target_path,
                    _DEFAULT_DB_PATH=target_path,
                ),
                patch.object(
                    database,
                    "_legacy_database_candidates",
                    return_value=(legacy_path,),
                ),
            ):
                database.initialize_database()

            with closing(sqlite3.connect(target_path)) as connection:
                saved = connection.execute(
                    "SELECT name FROM preserved_records"
                ).fetchone()
            self.assertEqual(saved, ("existing class",))
            self.assertTrue(legacy_path.is_file())


class BuildConfigurationTests(unittest.TestCase):
    def test_build_command_has_requested_onefile_hidden_imports(self) -> None:
        command = build_exe.build_command()
        self.assertIn("--onefile", command)
        self.assertIn("--windowed", command)
        self.assertEqual(command[command.index("--name") + 1], "StudyFlow-v1.0.0")
        for module in (
            "customtkinter",
            "tkcalendar",
            "edge_tts",
            "pyttsx3",
            "pyttsx3.drivers",
            "pyttsx3.drivers.sapi5",
            "pygame",
            "pystray",
            "pystray._win32",
            "plyer",
            "plyer.platforms.win.notification",
            "speech_recognition",
            "babel.numbers",
        ):
            self.assertIn(module, command)

    def test_build_rejects_python_3100_with_actionable_message(self) -> None:
        with patch.object(
            build_exe,
            "sys",
            SimpleNamespace(version_info=(3, 10, 0), stderr=sys.stderr),
        ):
            self.assertEqual(build_exe.main(), 2)


class UpdateCheckTests(unittest.TestCase):
    @patch("main.requests.get")
    def test_release_check_uses_github_api_and_validates_version(self, get: Mock) -> None:
        response = Mock()
        response.json.return_value = {
            "tag_name": "v1.1.0",
            "html_url": (
                "https://github.com/Ashish-Biswas-bit/To-Do-List/"
                "releases/tag/v1.1.0"
            ),
        }
        get.return_value = response

        release = main._fetch_latest_release()

        get.assert_called_once()
        self.assertIn(
            "/repos/Ashish-Biswas-bit/To-Do-List/releases/latest",
            get.call_args.args[0],
        )
        self.assertEqual(release[0], "v1.1.0")
        self.assertEqual(main._version_tuple(release[0]), (1, 1, 0))


if __name__ == "__main__":
    unittest.main()
