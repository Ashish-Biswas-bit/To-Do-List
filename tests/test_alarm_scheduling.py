import sqlite3
import tempfile
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import database
from scheduler_voice import VoiceNotifier


class AlarmSchedulingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database_path = database.DB_PATH
        database.DB_PATH = Path(self.temporary_directory.name) / "planner.db"
        database.initialize_database()
        self.notifier = VoiceNotifier()

    def tearDown(self) -> None:
        self.notifier.stop()
        database.DB_PATH = self.original_database_path
        self.temporary_directory.cleanup()

    def _add_future_class(self, days_ahead: int, hour: int) -> tuple[int, datetime]:
        target_day = datetime.now(ZoneInfo("Asia/Dhaka")).date() + timedelta(days=days_ahead)
        start = datetime.combine(target_day, datetime.min.time()).replace(
            hour=hour, minute=0
        )
        class_id = database.add_weekly_class(
            "Reminder test class",
            "Test instructor",
            "",
            start.weekday(),
            start.strftime("%H:%M"),
            (start + timedelta(minutes=30)).strftime("%H:%M"),
            specific_date=target_day,
            recurrence="One-time (Specific Date)",
        )
        return class_id, start

    def test_start_loads_class_jobs_with_configured_lead_time(self) -> None:
        database.set_settings(
            {
                "class_lead_days": 0,
                "class_lead_hours": 0,
                "class_lead_minutes": 10,
            }
        )
        class_id, start = self._add_future_class(days_ahead=1, hour=12)

        self.notifier.start()

        job = next(
            job
            for job in self.notifier.scheduler.get_jobs()
            if job.id.startswith(f"planner-alarm:class:{class_id}:")
        )
        expected = (start - timedelta(minutes=10)).replace(
            tzinfo=self.notifier.timezone
        )
        self.assertEqual(job.next_run_time, expected)

    def test_elapsed_lead_time_falls_back_to_event_start(self) -> None:
        database.set_settings(
            {
                "class_lead_days": 3,
                "class_lead_hours": 0,
                "class_lead_minutes": 0,
            }
        )
        class_id, start = self._add_future_class(days_ahead=1, hour=12)

        self.notifier.start()

        job = next(
            job
            for job in self.notifier.scheduler.get_jobs()
            if job.id.startswith(f"planner-alarm:class:{class_id}:")
        )
        self.assertEqual(job.next_run_time, start.replace(tzinfo=self.notifier.timezone))

    def test_reload_jobs_schedules_items_added_after_startup(self) -> None:
        self.notifier.start()
        class_id, _start = self._add_future_class(days_ahead=1, hour=15)

        self.notifier.reload_jobs()

        self.assertIsNotNone(
            self.notifier.scheduler.get_job(
                next(
                    job.id
                    for job in self.notifier.scheduler.get_jobs()
                    if job.id.startswith(f"planner-alarm:class:{class_id}:")
                )
            )
        )

    def test_recurring_class_schedules_its_next_weekly_occurrence(self) -> None:
        target_day = datetime.now(ZoneInfo("Asia/Dhaka")).date() + timedelta(days=1)
        start = datetime.combine(target_day, time(12, 0))
        class_id = database.add_weekly_class(
            "Weekly reminder test",
            "Test instructor",
            "",
            target_day.weekday(),
            "12:00",
            "12:30",
            recurrence="Every Week",
            weekdays=[target_day.weekday()],
        )
        self.notifier.start()
        current_job = next(
            job
            for job in self.notifier.scheduler.get_jobs()
            if job.id.startswith(f"planner-alarm:class:{class_id}:")
        )
        event = current_job.args[0]

        self.notifier._schedule_next_class_occurrence(event)

        next_start = (start + timedelta(days=7)).replace(
            tzinfo=self.notifier.timezone
        )
        next_job = self.notifier.scheduler.get_job(
            self.notifier._job_id(
                {
                    **event,
                    "occurrence_start": next_start.isoformat(timespec="minutes"),
                }
            )
        )
        self.assertIsNotNone(next_job)
        self.assertEqual(
            next_job.next_run_time,
            next_start - timedelta(minutes=5),
        )

    def test_reload_skips_acknowledged_future_recurring_occurrence(self) -> None:
        target_day = datetime.now(ZoneInfo("Asia/Dhaka")).date() + timedelta(days=1)
        class_id = database.add_weekly_class(
            "Acknowledged recurring class",
            "Test instructor",
            "",
            target_day.weekday(),
            "12:00",
            "12:30",
            recurrence="Every Week",
            weekdays=[target_day.weekday()],
        )
        self.notifier.start()
        current_job = next(
            job
            for job in self.notifier.scheduler.get_jobs()
            if job.id.startswith(f"planner-alarm:class:{class_id}:")
        )
        event = current_job.args[0]
        database.set_alarm_state(
            event["event_key"], event["occurrence_start"], "acknowledged"
        )

        self.notifier.reload_jobs()

        next_start = (
            datetime.fromisoformat(event["start_time"]) + timedelta(days=7)
        )
        next_event = {
            **event,
            "occurrence_start": next_start.isoformat(timespec="minutes"),
        }
        next_job = self.notifier.scheduler.get_job(self.notifier._job_id(next_event))
        self.assertIsNotNone(next_job)

    def test_assignment_deadline_uses_day_hour_and_minute_lead(self) -> None:
        database.set_settings(
            {
                "assignment_lead_days": 1,
                "assignment_lead_hours": 2,
                "assignment_lead_minutes": 15,
            }
        )
        due_day = datetime.now(ZoneInfo("Asia/Dhaka")).date() + timedelta(days=10)
        task_id = database.create_task(
            "Submission reminder",
            due_day.isoformat(),
            category="Assignment",
        )

        self.notifier.start()

        job = next(
            job
            for job in self.notifier.scheduler.get_jobs()
            if job.id.startswith(f"planner-alarm:task:{task_id}:")
        )
        due = datetime.combine(due_day, time(9, 0)).replace(
            tzinfo=self.notifier.timezone
        )
        self.assertEqual(
            job.next_run_time,
            due - timedelta(days=1, hours=2, minutes=15),
        )

    def test_snoozed_alarm_is_restored_from_sqlite(self) -> None:
        start = datetime.now(ZoneInfo("Asia/Dhaka")) + timedelta(minutes=30)
        event = self.notifier._build_event(
            "schedule:17",
            "Snoozed study block",
            "Study",
            start,
            "study",
        )
        self.notifier.start()
        self.notifier._active_alarm = event
        self.notifier.snooze_alarm(5)
        self.notifier.reload_jobs()

        job = self.notifier.scheduler.get_job(self.notifier._job_id(event))
        self.assertIsNotNone(job)
        self.assertEqual(
            database.get_alarm_state(
                event["event_key"], event["occurrence_start"]
            )["state"],
            "snoozed",
        )

    def test_stopping_active_alarm_persists_acknowledgement(self) -> None:
        start = datetime.now(ZoneInfo("Asia/Dhaka")) + timedelta(minutes=30)
        event = self.notifier._build_event(
            "class:23",
            "Acknowledged class",
            "Class",
            start,
            "class",
        )
        self.notifier._active_alarm = event

        self.notifier.stop_alarm()

        state = database.get_alarm_state(
            event["event_key"], event["occurrence_start"]
        )
        self.assertIsNotNone(state)
        self.assertEqual(state["state"], "acknowledged")

    def test_legacy_deadline_settings_migrate_to_lead_days(self) -> None:
        legacy_path = Path(self.temporary_directory.name) / "legacy.db"
        with sqlite3.connect(legacy_path) as connection:
            connection.execute(
                "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO settings (key, value) VALUES ('assignment_alert_days', '2')"
            )
        database.DB_PATH = legacy_path

        database.initialize_database()

        self.assertEqual(database.get_settings()["assignment_lead_days"], "2")


if __name__ == "__main__":
    unittest.main()
