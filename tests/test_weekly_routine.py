import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ash_assistant
import database
from main import LIFE_TIME_BLOCKS, StudyPlannerApp, _schedule_recurrence_badge
from scheduler_voice import VoiceNotifier


def add_fixed_class_fixture() -> dict:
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


class WeeklyRoutineDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database_path = database.DB_PATH
        database.DB_PATH = Path(self.temporary_directory.name) / "planner.db"
        database.initialize_database()

    def tearDown(self) -> None:
        database.DB_PATH = self.original_database_path
        self.temporary_directory.cleanup()

    def test_exact_time_overlaps_are_saved_for_classes_and_task_schedules(self) -> None:
        fixed_class = add_fixed_class_fixture()
        today = date.today()
        days_ahead = (int(fixed_class["weekday"]) - today.weekday()) % 7
        event_day = today + timedelta(days=days_ahead)
        first_class_id = database.add_weekly_class(
            "Parallel class",
            "",
            "",
            event_day.weekday(),
            fixed_class["start_time"],
            fixed_class["end_time"],
            specific_date=event_day,
            recurrence="One-time (Specific Date)",
        )
        second_class_id = database.add_weekly_class(
            "Another parallel class",
            "",
            "",
            event_day.weekday(),
            fixed_class["start_time"],
            fixed_class["end_time"],
            specific_date=event_day,
            recurrence="One-time (Specific Date)",
        )
        start = datetime.combine(
            event_day,
            datetime.strptime(fixed_class["start_time"], "%H:%M").time(),
        )
        end = datetime.combine(
            event_day,
            datetime.strptime(fixed_class["end_time"], "%H:%M").time(),
        )
        first_task, first_schedule = database.create_task_with_schedule(
            "Parallel study",
            start.isoformat(),
            end.isoformat(),
            "Study",
        )
        second_task, second_schedule = database.create_task_with_schedule(
            "Parallel project",
            start.isoformat(),
            end.isoformat(),
            "Project / Work",
        )

        classes = database.get_classes_for_day(event_day)
        schedules = database.get_schedules(event_day)

        self.assertIn(first_class_id, {int(item["id"]) for item in classes})
        self.assertIn(second_class_id, {int(item["id"]) for item in classes})
        self.assertIn(first_task, {int(item["task_id"]) for item in schedules})
        self.assertIn(second_task, {int(item["task_id"]) for item in schedules})
        self.assertIn(first_schedule, {int(item["id"]) for item in schedules})
        self.assertIn(second_schedule, {int(item["id"]) for item in schedules})

    def test_weekly_and_one_time_occurrences_are_separate_and_date_scoped(self) -> None:
        target_day = date.today() + timedelta(days=1)
        weekly_id = database.add_weekly_class(
            "Recurring history test",
            "",
            "",
            target_day.weekday(),
            "18:00",
            "18:30",
            recurrence="weekly",
            weekdays=[target_day.weekday()],
        )
        one_time_id = database.add_weekly_class(
            "One-time history test",
            "",
            "",
            target_day.weekday(),
            "19:00",
            "19:30",
            specific_date=target_day,
            recurrence="once",
        )

        weekly_row = next(
            item
            for item in database.get_weekly_classes(enabled_only=False)
            if int(item["id"]) == weekly_id
        )
        one_time_row = next(
            item
            for item in database.get_weekly_classes(enabled_only=False)
            if int(item["id"]) == one_time_id
        )
        self.assertEqual(weekly_row["recurrence"], "weekly")
        self.assertEqual(one_time_row["recurrence"], "once")
        self.assertEqual(one_time_row["event_date"], target_day.isoformat())
        self.assertEqual(
            _schedule_recurrence_badge(
                {**one_time_row, "record_type": "class"}
            ),
            "ONE-TIME",
        )
        self.assertIn(
            one_time_id,
            {int(item["id"]) for item in database.get_classes_for_day(target_day)},
        )
        self.assertNotIn(
            one_time_id,
            {
                int(item["id"])
                for item in database.get_classes_for_day(target_day + timedelta(days=7))
            },
        )

        today_history = database.get_daily_history(target_day)
        weekly_history = next(
            item for item in today_history if item["class_id"] == weekly_id
        )
        database.set_task_history_status(int(weekly_history["id"]), "completed")
        next_week_history = database.get_daily_history(target_day + timedelta(days=7))
        next_week_occurrence = next(
            item for item in next_week_history if item["class_id"] == weekly_id
        )
        self.assertEqual(next_week_occurrence["status"], "pending")

    def test_fixed_class_edit_is_preserved_without_reseeding_original(self) -> None:
        fixed_class = add_fixed_class_fixture()

        database.add_weekly_class(
            "Edited fixed course",
            fixed_class["teacher"],
            fixed_class["location"],
            fixed_class["weekday"],
            "18:00",
            "18:30",
            class_id=int(fixed_class["id"]),
            recurrence="Every Week",
            weekdays=[int(fixed_class["weekday"])],
        )
        database.initialize_database()

        classes = database.get_weekly_classes()
        edited_class = next(
            item
            for item in classes
            if int(item["id"]) == int(fixed_class["id"])
        )
        self.assertEqual(edited_class["course"], "Edited fixed course")
        self.assertFalse(
            any(
                item["course"] == fixed_class["course"]
                and item["teacher"] == fixed_class["teacher"]
                and int(item["weekday"]) == int(fixed_class["weekday"])
                and item["start_time"] == fixed_class["start_time"]
                and item["end_time"] == fixed_class["end_time"]
                for item in classes
            )
        )

    def test_fixed_class_delete_removes_row_and_alarm_state_permanently(self) -> None:
        fixed_class = add_fixed_class_fixture()
        today = date.today()
        days_ahead = (int(fixed_class["weekday"]) - today.weekday()) % 7
        event_day = today + timedelta(days=days_ahead)
        start = datetime.combine(event_day, time(18, 0))
        database.replace_schedule(
            [
                {
                    "class_id": int(fixed_class["id"]),
                    "event_type": "class",
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(minutes=30)).isoformat(),
                }
            ]
        )
        schedule = database.get_schedules()[0]
        database.set_alarm_state(
            f"class:{fixed_class['id']}", start.isoformat(), "acknowledged"
        )
        database.set_alarm_state(
            f"schedule:{schedule['id']}", start.isoformat(), "acknowledged"
        )

        database.delete_weekly_class(int(fixed_class["id"]))
        database.initialize_database()

        remaining_ids = {
            int(item["id"])
            for item in database.get_weekly_classes(enabled_only=False)
        }
        self.assertNotIn(int(fixed_class["id"]), remaining_ids)
        self.assertIsNone(
            database.get_alarm_state(f"class:{fixed_class['id']}", start.isoformat())
        )
        self.assertIsNone(
            database.get_alarm_state(
                f"schedule:{schedule['id']}", start.isoformat()
            )
        )

    def test_schedule_query_includes_task_details_for_routine_cards(self) -> None:
        task_id = database.create_task(
            "Study assignment",
            (date.today() + timedelta(days=1)).isoformat(),
            description="Review the lecture notes",
            category="Assignment",
            course="Computer Vision",
            teacher="Tasin Sir",
        )
        start = datetime.combine(date.today(), time(18, 0))
        database.replace_schedule(
            [
                {
                    "task_id": task_id,
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(minutes=30)).isoformat(),
                }
            ]
        )

        schedule = database.get_schedules()[0]

        self.assertEqual(schedule["task_course"], "Computer Vision")
        self.assertEqual(schedule["task_teacher"], "Tasin Sir")
        self.assertEqual(schedule["task_description"], "Review the lecture notes")
        self.assertEqual(schedule["recurrence"], "once")
        self.assertEqual(schedule["target_date"], date.today().isoformat())

    def test_completed_and_incomplete_schedule_history_remains_visible(self) -> None:
        start = datetime.combine(date.today(), time(18, 0))
        task_id, schedule_id = database.create_task_with_schedule(
            "Weekly review",
            start.isoformat(),
            (start + timedelta(minutes=30)).isoformat(),
            "Study",
        )

        database.set_schedule_checkin_status(schedule_id, "incomplete")
        incomplete = database.get_schedules(date.today(), include_done=True)[0]
        self.assertEqual(incomplete["checkin_status"], "incomplete")
        self.assertEqual(incomplete["task_status"], "incomplete")

        database.set_task_status(task_id, "Done")

        self.assertEqual(database.get_schedules(date.today()), [])
        completed = database.get_schedules(date.today(), include_done=True)[0]
        self.assertEqual(completed["task_status"], "Done")
        self.assertEqual(completed["checkin_status"], "completed")

    def test_scheduler_drops_fixed_class_alarm_after_delete_and_reload(self) -> None:
        fixed_class = add_fixed_class_fixture()
        class_prefix = f"planner-alarm:class:{fixed_class['id']}:"
        notifier = VoiceNotifier()
        try:
            notifier.start()
            self.assertTrue(
                any(
                    job.id.startswith(class_prefix)
                    for job in notifier.scheduler.get_jobs()
                )
            )

            database.delete_weekly_class(int(fixed_class["id"]))
            self.assertTrue(notifier.reload_jobs())

            self.assertFalse(
                any(
                    job.id.startswith(class_prefix)
                    for job in notifier.scheduler.get_jobs()
                )
            )
        finally:
            notifier.stop()


class WeeklyRoutineActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database_path = database.DB_PATH
        database.DB_PATH = Path(self.temporary_directory.name) / "planner.db"
        database.initialize_database()

    def tearDown(self) -> None:
        database.DB_PATH = self.original_database_path
        self.temporary_directory.cleanup()

    def _app(self) -> StudyPlannerApp:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app._confirm = Mock(return_value=True)
        app.refresh_all = Mock()
        app.refresh_all_views = Mock()
        app._refresh_classes = Mock()
        app._show_error = Mock()
        app._run_on_ui_thread = Mock(side_effect=lambda callback: callback())
        return app

    def test_deleting_task_card_removes_task_and_refreshes_routine_and_summary(self) -> None:
        app = self._app()
        event = {
            "record_type": "schedule",
            "id": 29,
            "task_id": 41,
            "title": "Project work",
        }

        with patch("main.database.delete_task") as delete_task:
            app._delete_routine_event(event)

        app._confirm.assert_called_once_with("Delete Project work from routine?")
        delete_task.assert_called_once_with(41)
        app.refresh_all.assert_called_once_with()
        app._refresh_classes.assert_not_called()
        app._show_error.assert_not_called()

    def test_deleting_unlinked_schedule_uses_schedule_id(self) -> None:
        app = self._app()
        event = {"record_type": "schedule", "id": 29, "title": "Study block"}

        with patch("main.database.delete_schedule") as delete_schedule:
            app._delete_routine_event(event)

        delete_schedule.assert_called_once_with(29)
        app.refresh_all.assert_called_once_with()
        app._refresh_classes.assert_not_called()
        app._show_error.assert_not_called()

    def test_editing_a_schedule_allows_overlap_with_a_fixed_class(self) -> None:
        fixed_class = add_fixed_class_fixture()
        today = date.today()
        days_ahead = (int(fixed_class["weekday"]) - today.weekday()) % 7
        event_day = today + timedelta(days=days_ahead)
        task_id, schedule_id = database.create_task_with_schedule(
            "Editable study task",
            datetime.combine(event_day, time(16, 0)).isoformat(),
            datetime.combine(event_day, time(16, 30)).isoformat(),
            "Study",
        )
        app = self._app()
        app._schedule_edit_id = schedule_id
        app._schedule_edit_task_id = task_id
        app._cancel_class_edit = Mock()
        app._auto_recalculate = Mock()

        app._save_manager_schedule_edit(
            event_day,
            fixed_class["start_time"],
            fixed_class["end_time"],
            "Editable study task",
            "Study",
            "Medium",
            "",
        )

        updated = database.get_schedule(schedule_id)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["start_time"][:10], event_day.isoformat())
        self.assertEqual(
            datetime.fromisoformat(updated["start_time"]).strftime("%H:%M"),
            fixed_class["start_time"],
        )
        self.assertEqual(updated["task_id"], task_id)
        app.refresh_all.assert_called_once_with()
        app._show_error.assert_not_called()

    def test_voice_add_edit_and_cancel_schedule_updates_database(self) -> None:
        app = self._app()
        scheduled_day = date.today() + timedelta(days=2)
        add_response = app._execute_voice_schedule_action(
            {
                "action": "ADD_SCHEDULE",
                "title": "Voice project",
                "category": "Project",
                "date": scheduled_day.isoformat(),
                "start_time": "17:00",
                "end_time": "17:30",
                "priority": "High",
            },
            "আগামীকাল project schedule add করো",
        )
        schedule = database.get_schedules(scheduled_day)[0]
        task_id = int(schedule["task_id"])
        schedule_id = int(schedule["id"])
        self.assertIn("যোগ করে দিয়েছি", add_response)
        self.assertEqual(schedule["title"], "Voice project")
        self.assertEqual(schedule["category"], "Work / Project")

        edit_response = app._execute_voice_schedule_action(
            {
                "action": "EDIT_SCHEDULE",
                "target_title": "Voice project",
                "target_date": scheduled_day.isoformat(),
                "new_title": "Voice project review",
                "new_start_time": "18:00",
                "new_end_time": None,
                "new_date": None,
            },
            "change Voice project to 6 PM",
        )
        updated = database.get_schedule(schedule_id)
        self.assertIsNotNone(updated)
        self.assertIn("আপডেট করেছি", edit_response)
        self.assertEqual(updated["title"], "Voice project review")
        self.assertEqual(
            datetime.fromisoformat(updated["start_time"]).strftime("%H:%M"),
            "18:00",
        )
        self.assertEqual(
            datetime.fromisoformat(updated["end_time"]).strftime("%H:%M"),
            "18:30",
        )

        cancel_response = app._execute_voice_schedule_action(
            {
                "action": "CANCEL_SCHEDULE",
                "target_title": "Voice project review",
                "target_date": scheduled_day.isoformat(),
                "confirmed_fixed": False,
            },
            "cancel Voice project review",
        )

        self.assertIsNone(database.get_schedule(schedule_id))
        self.assertIsNone(database.get_task(task_id))
        self.assertIn("ডাটাবেস থেকে বাতিল করে দিয়েছি", cancel_response)
        database.initialize_database()
        self.assertNotIn(
            "Voice project",
            [task["title"] for task in database.get_tasks(include_done=False)],
        )
        self.assertIsNone(database.get_schedule(schedule_id))
        self.assertEqual(app.refresh_all.call_count, 2)
        app.refresh_all_views.assert_called_once_with()

    def test_voice_cancel_fuzzy_match_deletes_task_and_schedule_without_api(self) -> None:
        task_id, schedule_id = database.create_task_with_schedule(
            "AI Class",
            "2026-12-12T10:00:00+06:00",
            "2026-12-12T11:00:00+06:00",
            "Class / Academic",
        )
        app = self._app()
        utterance = "এই ক্লাস সিডিউলে ডিলিট করো"
        intent = ash_assistant.classify_voice_command(
            utterance,
            "",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            now=datetime(2026, 12, 11, 9, 0, tzinfo=ash_assistant.TIMEZONE),
        )

        response = app._execute_voice_schedule_action(intent, utterance)

        self.assertIsNone(database.get_task(task_id))
        self.assertIsNone(database.get_schedule(schedule_id))
        self.assertIn("AI Class", response)
        self.assertIn("ডাটাবেস থেকে বাতিল করে দিয়েছি", response)
        app.refresh_all_views.assert_called_once_with()

    def test_mixed_bangla_add_command_saves_and_confirms_exact_schedule(self) -> None:
        utterance = (
            "আজকে সকাল 6 টা থেকে 7 টার ভিতরে আমার একটা ক্লাস আছে "
            "এ আই ক্লাস সেটা এড করো"
        )
        now = datetime(2026, 12, 11, 4, 15, tzinfo=ash_assistant.TIMEZONE)
        with patch("ash_assistant.ask_gemini") as ask:
            intent = ash_assistant.classify_voice_command(
                utterance,
                "gemini-key",
                ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                now=now,
            )

        app = self._app()
        response = app._execute_voice_schedule_action(intent, utterance)
        scheduled_day = date(2026, 12, 11)
        schedule = database.get_schedules(scheduled_day, include_done=True)[0]

        self.assertEqual(intent["action"], "ADD_SCHEDULE")
        self.assertEqual(schedule["title"], "এআই ক্লাস")
        self.assertEqual(schedule["category"], "Class / Academic")
        self.assertEqual(schedule["start_time"][11:16], "06:00")
        self.assertEqual(schedule["end_time"][11:16], "07:00")
        self.assertEqual(schedule["recurrence"], "once")
        self.assertEqual(schedule["target_date"], scheduled_day.isoformat())
        self.assertIn("শুক্রবার", response)
        self.assertIn("সকাল ৬টা থেকে ৭টা", response)
        self.assertIn("যোগ করে দিয়েছি", response)
        app.refresh_all.assert_called_once_with()
        ask.assert_not_called()

    def test_voice_completion_marks_matching_task_done_and_refreshes(self) -> None:
        target_day = date.today()
        start = datetime.combine(target_day, time(17, 40))
        end = datetime.combine(target_day, time(18, 0))
        task_id, _ = database.create_task_with_schedule(
            "Math Practice",
            start.isoformat(),
            end.isoformat(),
            "Study",
        )
        app = self._app()

        response = app._execute_voice_schedule_action(
            {
                "action": "MARK_COMPLETE",
                "task_id": task_id,
                "target_title": "Math Practice",
                "display_title": "ম্যাথ প্র্যাকটিস",
                "target_date": target_day.isoformat(),
                "match_status": "matched",
            },
            "আজকের 5:40 থেকে 6:00 Math Practice কমপ্লিট হয়েছে",
        )

        self.assertEqual(database.get_task(task_id)["status"], "Done")
        self.assertIn("আজকের ম্যাথ প্র্যাকটিস", response)
        self.assertIn("কমপ্লিট হিসেবে মার্ক করে দিয়েছি", response)
        app.refresh_all.assert_called_once_with()

    def test_weekly_task_markers_distinguish_done_incomplete_and_upcoming(self) -> None:
        now = datetime(2026, 12, 11, 12, 0)
        event = {
            "record_type": "schedule",
            "task_id": 1,
            "task_status": "Pending",
            "checkin_status": "pending",
            "end_time": "2026-12-11T11:00",
        }

        self.assertEqual(
            StudyPlannerApp._routine_completion_marker(event, now),
            ("✗", "#DC2626"),
        )
        self.assertEqual(
            StudyPlannerApp._routine_completion_marker(
                {**event, "task_status": "Done"},
                now,
            ),
            ("✓", "#16A34A"),
        )
        self.assertIsNone(
            StudyPlannerApp._routine_completion_marker(
                {**event, "end_time": "2026-12-11T13:00"},
                now,
            )
        )

    def test_routine_positions_events_in_six_full_day_blocks(self) -> None:
        expected_blocks = (
            ("00:00", "04:00", "Late Night\n12:00 AM – 04:00 AM"),
            ("04:00", "08:00", "Early Morning\n04:00 AM – 08:00 AM"),
            ("08:00", "12:00", "Morning\n08:00 AM – 12:00 PM"),
            ("12:00", "16:00", "Afternoon\n12:00 PM – 04:00 PM"),
            ("16:00", "20:00", "Evening\n04:00 PM – 08:00 PM"),
            ("20:00", "24:00", "Night\n08:00 PM – 12:00 AM"),
        )
        self.assertEqual(LIFE_TIME_BLOCKS, expected_blocks)
        expected_positions = {
            "00:00": 0,
            "01:30": 0,
            "03:59": 0,
            "04:00": 1,
            "07:59": 1,
            "08:00": 2,
            "09:30": 2,
            "11:59": 2,
            "12:00": 3,
            "14:30": 3,
            "15:59": 3,
            "16:00": 4,
            "19:59": 4,
            "20:00": 5,
            "20:30": 5,
            "23:59": 5,
        }
        for start, index in expected_positions.items():
            with self.subTest(start=start):
                position = StudyPlannerApp._routine_event_position(
                    {"start": start, "end": start},
                    list(range(6)),
                    None,
                    None,
                    None,
                )
                self.assertEqual(position, (index, 1, True))

    def test_empty_routine_cells_start_at_each_four_hour_block(self) -> None:
        expected_slots = (
            ("00:00", "00:30"),
            ("04:00", "04:30"),
            ("08:00", "08:30"),
            ("12:00", "12:30"),
            ("16:00", "16:30"),
            ("20:00", "20:30"),
        )
        actual_slots = tuple(
            StudyPlannerApp._routine_empty_slot(
                {"start": start, "end": end, "label": label},
                index,
                list(range(6)),
            )
            for index, (start, end, label) in enumerate(LIFE_TIME_BLOCKS)
        )
        self.assertEqual(actual_slots, expected_slots)

    def test_voice_added_non_fixed_class_is_a_checkin_eligible_task(self) -> None:
        app = self._app()
        scheduled_day = date.today() + timedelta(days=2)

        app._execute_voice_schedule_action(
            {
                "action": "ADD_SCHEDULE",
                "title": "Optional lecture review",
                "category": "Class",
                "date": scheduled_day.isoformat(),
                "start_time": "17:00",
                "end_time": "17:30",
                "priority": "Medium",
            },
            "add optional class",
        )

        schedule = database.get_schedules(scheduled_day)[0]
        task = database.get_task(int(schedule["task_id"]))
        self.assertEqual(task["category"], "Class / Academic")
        self.assertEqual(task["status"], "Pending")
        self.assertIsNone(schedule["class_id"])
        self.assertFalse(schedule["class_is_fixed"])

    def test_voice_weekly_schedule_is_saved_as_recurring_class(self) -> None:
        today = date.today()
        days_until_friday = (4 - today.weekday()) % 7 or 7
        friday = today + timedelta(days=days_until_friday)
        app = self._app()

        response = app._execute_voice_schedule_action(
            {
                "action": "ADD_SCHEDULE",
                "title": "Weekly meeting",
                "category": "Work / Project",
                "date": friday.isoformat(),
                "start_time": "20:00",
                "end_time": "20:30",
                "priority": "Medium",
                "recurrence": "weekly",
            },
            "প্রতি শুক্রবার রাত ৮টা থেকে ৮টা ৩০ মিনিট পর্যন্ত মিটিং যোগ করো",
        )

        saved = next(
            item
            for item in database.get_classes_for_day(friday)
            if item["course"] == "Weekly meeting"
        )
        self.assertEqual(saved["recurrence"], "weekly")
        self.assertIsNone(saved["event_date"])
        self.assertIn(
            int(saved["id"]),
            {
                int(item["id"])
                for item in database.get_classes_for_day(friday + timedelta(days=7))
            },
        )
        self.assertIn("প্রতি শুক্রবার", response)
        self.assertEqual(
            _schedule_recurrence_badge({**saved, "record_type": "class"}),
            "WEEKLY",
        )

    def test_voice_completion_records_only_this_weekly_occurrence(self) -> None:
        target_day = date.today()
        class_id = database.add_weekly_class(
            "এআই ক্লাস",
            "",
            "",
            target_day.weekday(),
            "10:00",
            "11:00",
            recurrence="weekly",
            weekdays=[target_day.weekday()],
        )
        utterance = "আজকের এআই ক্লাসটা সম্পন্ন করেছি"
        now = datetime.combine(
            target_day,
            time(12, 0),
            tzinfo=ash_assistant.TIMEZONE,
        )
        intent = ash_assistant.classify_voice_command(
            utterance,
            "",
            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
            now=now,
        )

        app = self._app()
        response = app._execute_voice_schedule_action(intent, utterance)

        current = next(
            item
            for item in database.get_daily_history(target_day)
            if item["class_id"] == class_id
        )
        next_week = next(
            item
            for item in database.get_daily_history(target_day + timedelta(days=7))
            if item["class_id"] == class_id
        )
        self.assertEqual(current["status"], "completed")
        self.assertEqual(next_week["status"], "pending")
        self.assertIn("সম্পন্ন হিসেবে", response)

    def test_explicit_voice_cancel_deletes_fixed_class(self) -> None:
        fixed_class = add_fixed_class_fixture()
        today = date.today()
        days_ahead = (int(fixed_class["weekday"]) - today.weekday()) % 7 or 7
        event_day = today + timedelta(days=days_ahead)
        app = self._app()

        response = app._execute_voice_schedule_action(
            {
                "action": "CANCEL_SCHEDULE",
                "target_title": fixed_class["course"],
                "target_date": event_day.isoformat(),
                "confirmed_fixed": False,
            },
            "cancel my class",
        )

        remaining_ids = {
            int(item["id"]) for item in database.get_classes_for_day(event_day)
        }
        self.assertNotIn(int(fixed_class["id"]), remaining_ids)
        self.assertIn("ডাটাবেস থেকে বাতিল করে দিয়েছি", response)
        app.refresh_all_views.assert_called_once_with()

    def test_weekly_routine_mousewheel_scrolls_the_whole_matrix(self) -> None:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app._closing = False
        app.active_page = "Weekly Routine"
        app._scrollable_frames = []
        app.weekly_canvas = Mock()
        app.weekly_canvas.winfo_rootx.return_value = 100
        app.weekly_canvas.winfo_rooty.return_value = 200
        app.weekly_canvas.winfo_width.return_value = 500
        app.weekly_canvas.winfo_height.return_value = 400
        event = SimpleNamespace(
            x_root=150,
            y_root=250,
            delta=-120,
            state=0,
        )

        result = app._on_global_mousewheel(event)

        self.assertEqual(result, "break")
        app.weekly_canvas.yview_scroll.assert_called_once_with(4, "units")

    def test_shift_mousewheel_scrolls_weekly_matrix_horizontally(self) -> None:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app._closing = False
        app.active_page = "Weekly Routine"
        app.weekly_canvas = Mock()
        app.weekly_canvas.winfo_rootx.return_value = 100
        app.weekly_canvas.winfo_rooty.return_value = 200
        app.weekly_canvas.winfo_width.return_value = 500
        app.weekly_canvas.winfo_height.return_value = 400
        event = SimpleNamespace(
            x_root=150,
            y_root=250,
            delta=120,
        )

        result = app._on_global_shift_mousewheel(event)

        self.assertEqual(result, "break")
        app.weekly_canvas.xview_scroll.assert_called_once_with(-4, "units")

    def test_refresh_all_views_refreshes_schedule_tasks_dashboard_and_alarms(
        self,
    ) -> None:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app._closing = False
        app.active_page = "Dashboard"
        app._page_dirty = set()
        app._mark_pages_dirty = Mock()
        app._refresh_weekly_routine = Mock()
        app._refresh_classes = Mock()
        app._refresh_dashboard = Mock()
        app.notifier = Mock()
        app.root = Mock()

        app.refresh_all_views()

        app._refresh_weekly_routine.assert_called_once_with()
        app._refresh_classes.assert_called_once_with()
        app._refresh_dashboard.assert_called_once_with(
            refresh_timeline=True
        )
        app.notifier.reload_jobs.assert_called_once_with()
        app.root.update_idletasks.assert_called_once_with()

    def test_navigation_raises_cached_page_and_refreshes_only_when_dirty(self) -> None:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        page = Mock()
        app.pages = {"Dashboard": page}
        app.sidebar = Mock()
        app.page_title = Mock()
        app.active_page = "Weekly Routine"
        app._page_dirty = {"Dashboard"}
        app._refresh_page = Mock(
            side_effect=lambda name: app._page_dirty.discard(name)
        )

        app.navigate("Dashboard")
        app.navigate("Dashboard")

        self.assertEqual(page.tkraise.call_count, 2)
        page.grid_remove.assert_not_called()
        app._refresh_page.assert_called_once_with("Dashboard")

    def test_weekly_routine_resize_refresh_cannot_reenter_render(self) -> None:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app.weekly_grid = Mock()

        with patch.object(
            app,
            "_render_weekly_routine",
            side_effect=lambda: app._refresh_weekly_routine(),
        ) as render:
            app._refresh_weekly_routine()

        render.assert_called_once_with()
        self.assertFalse(app._weekly_refresh_in_progress)

    def test_root_mousewheel_scrolls_weekly_busy_cells(self) -> None:
        callbacks = []
        canvas = Mock()
        canvas.yview.return_value = (0.2, 0.5)

        class FakeScrollable:
            _parent_canvas = canvas

            def winfo_viewable(self) -> bool:
                return True

            def winfo_rootx(self) -> int:
                return 10

            def winfo_rooty(self) -> int:
                return 20

            def winfo_width(self) -> int:
                return 100

            def winfo_height(self) -> int:
                return 80

        scrollable = FakeScrollable()
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app._closing = False
        app.active_page = "Weekly Routine"
        app._scrollable_frames = [("Weekly Routine", scrollable)]
        app._wheel_target = None
        app._wheel_units = 0
        app._wheel_after_id = None
        app.root = Mock()
        app.root.after_idle.side_effect = lambda callback: (
            callbacks.append(callback) or "idle-task"
        )
        event = type(
            "WheelEvent",
            (),
            {"x_root": 25, "y_root": 35, "delta": -120},
        )()

        self.assertEqual(app._on_global_mousewheel(event), "break")
        self.assertEqual(app._on_global_mousewheel(event), "break")
        self.assertEqual(len(callbacks), 1)

        callbacks[0]()

        canvas.yview_scroll.assert_called_once_with(8, "units")

    def test_registered_scrollable_frames_use_twenty_pixel_steps(self) -> None:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app._scrollable_frames = []
        scrollable = Mock()

        app._register_scrollable_frame("Settings", scrollable)

        scrollable._parent_canvas.configure.assert_called_once_with(
            yscrollincrement=20
        )


if __name__ == "__main__":
    unittest.main()
