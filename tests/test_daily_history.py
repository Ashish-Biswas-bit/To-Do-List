import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

import database


class DailyHistoryDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database_path = database.DB_PATH
        database.DB_PATH = Path(self.temporary_directory.name) / "planner.db"
        database.initialize_database()

    def tearDown(self) -> None:
        database.DB_PATH = self.original_database_path
        self.temporary_directory.cleanup()

    def test_checkin_status_is_saved_to_task_and_durable_history(self) -> None:
        start = datetime.combine(date.today(), datetime.min.time()).replace(
            hour=18, minute=0
        )
        task_id, schedule_id = database.create_task_with_schedule(
            "Evening workout",
            start.isoformat(),
            (start + timedelta(minutes=45)).isoformat(),
            "Fitness / Health",
        )

        database.set_schedule_checkin_status(schedule_id, "incomplete")

        self.assertEqual(database.get_task(task_id)["status"], "incomplete")
        entry = next(
            item
            for item in database.get_daily_history(date.today())
            if item.get("schedule_id") == schedule_id
        )
        self.assertEqual(entry["status"], "incomplete")
        database.initialize_database()
        persisted = next(
            item
            for item in database.get_daily_history(date.today())
            if item.get("schedule_id") == schedule_id
        )
        self.assertEqual(persisted["status"], "incomplete")

    def test_completed_and_manual_history_statuses_are_persisted(self) -> None:
        start = datetime.combine(date.today(), datetime.min.time()).replace(
            hour=19, minute=0
        )
        task_id, schedule_id = database.create_task_with_schedule(
            "Read a book",
            start.isoformat(),
            (start + timedelta(minutes=30)).isoformat(),
            "Study / Reading",
        )
        entry = next(
            item
            for item in database.get_daily_history(date.today())
            if item.get("schedule_id") == schedule_id
        )

        database.set_task_status(task_id, "Done")

        completed = next(
            item
            for item in database.get_daily_history(date.today())
            if item.get("schedule_id") == schedule_id
        )
        self.assertEqual(completed["status"], "completed")
        database.set_task_history_status(int(entry["id"]), "incomplete")
        reopened = next(
            item
            for item in database.get_daily_history(date.today())
            if item.get("schedule_id") == schedule_id
        )
        self.assertEqual(reopened["status"], "incomplete")
        self.assertEqual(database.get_task(task_id)["status"], "incomplete")

    def test_deleted_items_remain_in_history_and_categories_accept_lifestyle_values(
        self,
    ) -> None:
        start = datetime.combine(date.today(), datetime.min.time()).replace(
            hour=20, minute=0
        )
        task_id, schedule_id = database.create_task_with_schedule(
            "Game night",
            start.isoformat(),
            (start + timedelta(minutes=60)).isoformat(),
            "Gaming / Entertainment",
        )
        database.get_daily_history(date.today())

        database.delete_task(task_id)

        self.assertIsNone(database.get_schedule(schedule_id))
        history = database.get_daily_history(date.today())
        self.assertTrue(
            any(
                item["title"] == "Game night"
                and item["status"] == "pending"
                for item in history
            )
        )

    def test_deleted_recurring_class_occurrence_is_snapshotted(self) -> None:
        class_id = database.add_weekly_class(
            "Yoga",
            "",
            "",
            date.today().weekday(),
            "07:00",
            "08:00",
            specific_date=date.today(),
            recurrence="One-time (Specific Date)",
            event_type="fitness",
        )

        database.delete_weekly_class(class_id)

        self.assertTrue(
            any(
                item["title"] == "Yoga" and item["class_id"] == class_id
                for item in database.get_daily_history(date.today())
            )
        )


if __name__ == "__main__":
    unittest.main()
