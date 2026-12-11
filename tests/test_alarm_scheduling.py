import sqlite3
import tempfile
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import database
from scheduler_voice import CHECKIN_JOB_PREFIX, VoiceNotifier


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

    def _add_fixed_class(self) -> dict:
        class_id = database.add_weekly_class(
            "Recurring test class",
            "Test instructor",
            "Test room",
            5,
            "09:30",
            "10:20",
        )
        with database._connect() as connection:
            connection.execute(
                "UPDATE weekly_classes SET is_fixed_class=1 WHERE id=?",
                (class_id,),
            )
        return next(
            item
            for item in database.get_weekly_classes()
            if int(item["id"]) == class_id
        )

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

    def test_alarm_prompts_user_to_attend_class_or_start_task(self) -> None:
        callback = Mock()
        self.notifier.on_alarm = callback
        base_event = {
            "title": "Computer Vision",
            "detail": "Tasin Sir",
            "category": "Class",
            "start_time": "2026-12-11T09:30:00+06:00",
        }

        with (
            patch(
                "scheduler_voice.database.get_settings",
                return_value={"display_name": "", "alarm_sound_path": ""},
            ),
            patch.object(self.notifier, "_play_alarm_sound"),
            patch("scheduler_voice.threading.Thread"),
        ):
            self.notifier._activate_alarm(
                {**base_event, "event_type": "class"}
            )
            class_message = callback.call_args.args[1]
            self.notifier._activate_alarm(
                {**base_event, "event_type": "study", "title": "Study chapter"}
            )
            task_message = callback.call_args.args[1]

        self.assertIn("time to attend", class_message)
        self.assertIn("time to work on Study chapter", task_message)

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

    def test_reload_jobs_keeps_unchanged_jobs_without_removing_them(self) -> None:
        self._add_future_class(days_ahead=1, hour=15)
        self.notifier.start()
        before = {
            job.id: job.next_run_time
            for job in self.notifier.scheduler.get_jobs()
            if job.id.startswith("planner-alarm:")
        }

        with (
            patch.object(
                self.notifier.scheduler,
                "remove_job",
                wraps=self.notifier.scheduler.remove_job,
            ) as remove_job,
            patch.object(
                self.notifier.scheduler,
                "add_job",
                wraps=self.notifier.scheduler.add_job,
            ) as add_job,
        ):
            self.assertTrue(self.notifier.reload_jobs())

        remove_job.assert_not_called()
        add_job.assert_not_called()
        after = {
            job.id: job.next_run_time
            for job in self.notifier.scheduler.get_jobs()
            if job.id.startswith("planner-alarm:")
        }
        self.assertEqual(after, before)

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

    def test_pending_task_gets_end_time_checkin_job(self) -> None:
        now = datetime.now(ZoneInfo("Asia/Dhaka"))
        start = (now + timedelta(minutes=20)).replace(second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        task_id, schedule_id = database.create_task_with_schedule(
            "End check-in task",
            start.isoformat(),
            end.isoformat(),
            "Study",
        )

        self.notifier.start()

        job = self.notifier.scheduler.get_job(
            f"{CHECKIN_JOB_PREFIX}schedule:{schedule_id}"
        )
        self.assertIsNotNone(job)
        self.assertEqual(job.args, (schedule_id, task_id))
        self.assertEqual(job.next_run_time, end)

    def test_fixed_class_schedule_does_not_get_end_time_checkin(self) -> None:
        fixed_class = self._add_fixed_class()
        today = datetime.now(ZoneInfo("Asia/Dhaka")).date()
        days_ahead = (int(fixed_class["weekday"]) - today.weekday()) % 7 or 7
        event_day = today + timedelta(days=days_ahead)
        start = datetime.combine(
            event_day,
            datetime.strptime(fixed_class["start_time"], "%H:%M").time(),
            tzinfo=ZoneInfo("Asia/Dhaka"),
        )
        end = datetime.combine(
            event_day,
            datetime.strptime(fixed_class["end_time"], "%H:%M").time(),
            tzinfo=ZoneInfo("Asia/Dhaka"),
        )
        task_id = database.create_task("Fixed linked task", None, category="Study")
        database.replace_schedule(
            [
                {
                    "task_id": task_id,
                    "class_id": int(fixed_class["id"]),
                    "event_type": "class",
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                }
            ]
        )
        schedule_id = int(database.get_schedules()[0]["id"])

        self.notifier.start()

        self.assertIsNone(
            self.notifier.scheduler.get_job(
                f"{CHECKIN_JOB_PREFIX}schedule:{schedule_id}"
            )
        )

    def test_checkin_callback_revalidates_task_completion(self) -> None:
        now = datetime.now(ZoneInfo("Asia/Dhaka"))
        end = (now - timedelta(minutes=5)).replace(second=0, microsecond=0)
        start = end - timedelta(minutes=30)
        task_id, schedule_id = database.create_task_with_schedule(
            "Revalidated check-in",
            start.isoformat(),
            end.isoformat(),
            "Study",
        )
        callback = Mock()
        self.notifier.on_checkin = callback

        self.notifier._fire_task_checkin(schedule_id, task_id)
        database.set_task_status(task_id, "Done")
        self.notifier._fire_task_checkin(schedule_id, task_id)

        callback.assert_called_once_with(schedule_id, task_id)

    def test_task_extension_moves_around_fixed_classes(self) -> None:
        fixed_class = self._add_fixed_class()
        today = datetime.now(ZoneInfo("Asia/Dhaka")).date()
        days_ahead = (int(fixed_class["weekday"]) - today.weekday()) % 7
        event_day = today + timedelta(days=days_ahead)
        fixed_start = datetime.strptime(fixed_class["start_time"], "%H:%M")
        task_start = datetime.combine(event_day, fixed_start.time()) - timedelta(
            minutes=20
        )
        task_end = task_start + timedelta(minutes=10)
        _task_id, schedule_id = database.create_task_with_schedule(
            "Task before fixed class",
            task_start.isoformat(),
            task_end.isoformat(),
            "Study",
        )
        database.set_schedule_checkin_status(schedule_id, "incomplete")

        new_start_text, new_end_text = database.extend_task_schedule(
            schedule_id,
            30,
        )

        self.assertEqual(
            database.get_schedules(include_done=True)[0]["checkin_status"],
            "pending",
        )
        new_start = datetime.fromisoformat(new_start_text)
        new_end = datetime.fromisoformat(new_end_text)
        self.assertEqual(new_end - new_start, timedelta(minutes=40))
        for block in database.get_class_blocks(new_start.date()):
            if not block["is_fixed_class"]:
                continue
            block_start = datetime.fromisoformat(block["start_time"])
            block_end = datetime.fromisoformat(block["end_time"])
            self.assertFalse(new_start < block_end and new_end > block_start)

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
