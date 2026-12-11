import tempfile
import unittest
from datetime import date
from pathlib import Path

import database


class DatabaseInitializationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database_path = database.DB_PATH
        database.DB_PATH = Path(self.temporary_directory.name) / "planner.db"

    def tearDown(self) -> None:
        database.DB_PATH = self.original_database_path
        self.temporary_directory.cleanup()

    def test_new_database_starts_with_an_empty_schedule(self) -> None:
        database.initialize_database()

        self.assertEqual(database.get_weekly_classes(), [])
        self.assertEqual(database.get_classes_for_day(date.today()), [])
        self.assertEqual(database.get_tasks(), [])
        self.assertEqual(database.get_schedules(date.today()), [])

        database.initialize_database()

        self.assertEqual(database.get_weekly_classes(), [])
        self.assertEqual(database.get_classes_for_day(date.today()), [])


if __name__ == "__main__":
    unittest.main()
