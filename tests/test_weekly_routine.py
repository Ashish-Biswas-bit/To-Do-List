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
    def _app(self) -> StudyPlannerApp:
        app = StudyPlannerApp.__new__(StudyPlannerApp)
        app._confirm = Mock(return_value=True)
        app.refresh_all = Mock()
        app._refresh_classes = Mock()
        app._show_error = Mock()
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
