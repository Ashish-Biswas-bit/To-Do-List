import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import database
from main import StudyPlannerApp
from scheduler_voice import VoiceNotifier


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
        fixed_class = next(
            item
            for item in database.get_weekly_classes()
            if item.get("is_fixed_class")
        )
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

    def test_fixed_class_edit_is_preserved_without_reseeding_original(self) -> None:
        fixed_class = next(
            item
            for item in database.get_weekly_classes()
            if item.get("is_fixed_class")
        )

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
        fixed_class = next(
            item
            for item in database.get_weekly_classes()
            if item.get("is_fixed_class")
        )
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

    def test_scheduler_drops_fixed_class_alarm_after_delete_and_reload(self) -> None:
        fixed_class = next(
            item
            for item in database.get_weekly_classes()
            if item.get("is_fixed_class")
        )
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
        fixed_class = next(
            item
            for item in database.get_weekly_classes()
            if item.get("is_fixed_class")
        )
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
        self.assertIn("যোগ করেছি", add_response)
        self.assertEqual(schedule["title"], "Voice project")
        self.assertEqual(schedule["category"], "Project / Work")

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

        app._execute_voice_schedule_action(
            {
                "action": "CANCEL_SCHEDULE",
                "target_title": "Voice project review",
                "target_date": scheduled_day.isoformat(),
                "confirmed_fixed": False,
            },
            "cancel Voice project review",
        )

        self.assertIsNone(database.get_schedule(schedule_id))
        self.assertIsNotNone(database.get_task(task_id))
        self.assertEqual(app.refresh_all.call_count, 3)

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
        self.assertEqual(task["category"], "Class")
        self.assertEqual(task["status"], "Pending")
        self.assertIsNone(schedule["class_id"])
        self.assertFalse(schedule["class_is_fixed"])

    def test_voice_cancel_protects_fixed_class_without_confirmation(self) -> None:
        fixed_class = next(
            item
            for item in database.get_weekly_classes()
            if item.get("is_fixed_class")
        )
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
        self.assertIn(int(fixed_class["id"]), remaining_ids)
        self.assertIn("নিশ্চিত", response)
        app.refresh_all.assert_not_called()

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

    def test_root_mousewheel_coalesces_scroll_events_for_visible_frame(self) -> None:
        callbacks = []
        canvas = Mock()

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
        app.active_page = "Dashboard"
        app._scrollable_frames = [("Dashboard", scrollable)]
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

        canvas.yview_scroll.assert_called_once_with(2, "units")


if __name__ == "__main__":
    unittest.main()
