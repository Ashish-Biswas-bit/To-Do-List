"""SQLite persistence and migration helpers for the life and routine planner."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from app_paths import user_data_dir
from time_utils import format_time_12h as _format_time_12h

APP_DATA_DIR = user_data_dir()
DB_PATH = APP_DATA_DIR / "study_planner.db"
_DEFAULT_DB_PATH = DB_PATH
CATEGORIES = (
    "Class / Academic",
    "Study / Reading",
    "Work / Project",
    "Assignment / Deadline",
    "Gaming / Entertainment",
    "Outing / Hangout",
    "Fitness / Health",
    "Personal / Daily Habit",
    "Assignment",
    "Class",
    "Class Test (CT)",
    "Exam",
    "Homework",
    "Self-Study",
    "Study",
    "Project / Work",
    "Exam / Deadline",
    "Personal",
)
PRIORITIES = ("High", "Medium", "Low")
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
FIXED_WEEKLY_CLASSES = (
    ("Computer Vision and Image Processing", "Tasin Sir", 5, "09:30", "10:20"),
    ("Artificial Intelligence", "Rameswar Sir", 5, "10:20", "11:10"),
    ("Machine Learning", "Raihan Sir", 1, "10:20", "11:10"),
    ("Compiler Design", "Urme Maam", 1, "11:20", "12:10"),
    ("Information Security and Control", "Istyaque Sir", 1, "12:10", "13:00"),
    ("Computer Vision and Image Processing", "Tasin Sir", 1, "13:40", "14:30"),
    (
        "Compiler Design Laboratory / Artificial Intelligence Laboratory",
        "Urme Maam",
        2,
        "09:30",
        "11:10",
    ),
    ("Information Security and Control", "Istyaque Sir", 2, "11:20", "12:10"),
    ("Compiler Design", "Urme Maam", 2, "12:10", "13:00"),
    ("Artificial Intelligence", "Rameswar Sir", 2, "13:40", "14:30"),
    ("Machine Learning", "Raihan Sir", 3, "12:10", "13:00"),
    (
        "Computer Vision and Image Processing Laboratory / Machine Learning Laboratory",
        "Tasin Sir / Swapnil Sir",
        3,
        "13:40",
        "15:20",
    ),
)
DEFAULT_SETTINGS = {
    "class_lead_days": "0",
    "class_lead_hours": "0",
    "class_lead_minutes": "5",
    "class_alert_days": "0",
    "assignment_lead_days": "5",
    "assignment_lead_hours": "0",
    "assignment_lead_minutes": "0",
    "exam_lead_days": "7",
    "exam_lead_hours": "0",
    "exam_lead_minutes": "0",
    "study_lead_days": "0",
    "study_lead_hours": "0",
    "study_lead_minutes": "5",
    "project_lead_days": "3",
    "project_lead_hours": "0",
    "project_lead_minutes": "0",
    "personal_lead_days": "0",
    "personal_lead_hours": "0",
    "personal_lead_minutes": "5",
    "alarm_sound_path": "",
    "assignment_alert_days": "5",
    "ct_alert_days": "2",
    "exam_alert_days": "7",
    "homework_alert_days": "2",
    "self_study_alert_days": "0",
    "project_alert_days": "3",
    "personal_alert_days": "0",
    "study_start": "16:00",
    "study_end": "22:00",
    "study_goal_minutes": "120",
    "appearance": "System",
    "display_name": "Ashish",
    "gemini_model": "gemini-3.5-flash-lite",
    "assistant_voice": "bn-BD-NabanitaNeural",
    "elevenlabs_voice_id": "EXAVITQu4vr4xnSDxMaL",
    "ash_voice_enabled": "1",
    "ash_direct_conversation_enabled": "0",
    "mic_sensitivity": "1.0",
}
RECURRENCE_LABELS = {
    "once": "One-time (Specific Date)",
    "weekly": "Every Week",
    "daily": "Daily",
    "custom_days": "Custom Days",
}
_RECURRENCE_ALIASES = {
    "once": "once",
    "one-time": "once",
    "one-time (specific date)": "once",
    "weekly": "weekly",
    "every week": "weekly",
    "daily": "daily",
    "custom": "custom_days",
    "custom_days": "custom_days",
    "custom days": "custom_days",
}


def normalize_recurrence(recurrence: str | None) -> str:
    value = str(recurrence or "weekly").strip().casefold()
    try:
        return _RECURRENCE_ALIASES[value]
    except KeyError as exc:
        raise ValueError("Choose a supported recurrence.") from exc


def recurrence_label(recurrence: str | None) -> str:
    return RECURRENCE_LABELS[normalize_recurrence(recurrence)]


def _legacy_database_candidates() -> tuple[Path, ...]:
    if getattr(sys, "frozen", False):
        return (Path(sys.executable).resolve().parent / "study_planner.db",)
    return (Path(__file__).resolve().with_name("study_planner.db"),)


def _migrate_legacy_database() -> None:
    if DB_PATH != _DEFAULT_DB_PATH or DB_PATH.exists():
        return
    legacy_path = next(
        (
            candidate
            for candidate in _legacy_database_candidates()
            if candidate.is_file() and candidate.resolve() != DB_PATH.resolve()
        ),
        None,
    )
    if legacy_path is None:
        return

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=".studyflow-db-",
        suffix=".sqlite",
        dir=DB_PATH.parent,
        delete=False,
    ) as staged_file:
        staged_path = Path(staged_file.name)

    try:
        with (
            closing(sqlite3.connect(legacy_path, timeout=15)) as source,
            closing(sqlite3.connect(staged_path, timeout=15)) as destination,
        ):
            source.backup(destination)
        os.replace(staged_path, DB_PATH)
    finally:
        if staged_path.exists():
            staged_path.unlink()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database() -> None:
    _migrate_legacy_database()
    with _connect() as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                deadline TEXT,
                priority TEXT NOT NULL DEFAULT 'Medium',
                estimated_minutes INTEGER NOT NULL DEFAULT 30,
                status TEXT NOT NULL DEFAULT 'Pending',
                completed_at TEXT,
                description TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'Homework',
                course TEXT NOT NULL DEFAULT '',
                teacher TEXT NOT NULL DEFAULT '',
                alert_days INTEGER
            )
            """
        )
        task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
        migrations = {
            "completed_at": "TEXT",
            "description": "TEXT NOT NULL DEFAULT ''",
            "category": "TEXT NOT NULL DEFAULT 'Homework'",
            "course": "TEXT NOT NULL DEFAULT ''",
            "teacher": "TEXT NOT NULL DEFAULT ''",
            "alert_days": "INTEGER",
        }
        for column, definition in migrations.items():
            if column not in task_columns:
                connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} {definition}")
        connection.execute("UPDATE tasks SET priority='High' WHERE priority='Urgent'")

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_classes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                course TEXT NOT NULL,
                teacher TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                is_fixed_class INTEGER NOT NULL DEFAULT 0,
                event_date TEXT,
                event_type TEXT NOT NULL DEFAULT 'class'
            )
            """
        )
        class_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(weekly_classes)")
        }
        for column, definition in (
            ("is_fixed_class", "INTEGER NOT NULL DEFAULT 0"),
            ("event_date", "TEXT"),
            ("event_type", "TEXT NOT NULL DEFAULT 'class'"),
            ("priority", "TEXT NOT NULL DEFAULT 'Medium'"),
            ("description", "TEXT NOT NULL DEFAULT ''"),
            ("recurrence", "TEXT NOT NULL DEFAULT 'weekly'"),
            ("weekdays", "TEXT"),
            ("all_day", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in class_columns:
                connection.execute(f"ALTER TABLE weekly_classes ADD COLUMN {column} {definition}")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS fixed_class_exclusions (
                course TEXT NOT NULL,
                teacher TEXT NOT NULL,
                weekday INTEGER NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                PRIMARY KEY (course, teacher, weekday, start_time, end_time)
            )
            """
        )
        connection.execute(
            "UPDATE weekly_classes SET event_type='project' WHERE event_type='task'"
        )
        connection.execute(
            """
            UPDATE weekly_classes
            SET recurrence=CASE lower(trim(recurrence))
                WHEN 'every week' THEN 'weekly'
                WHEN 'one-time (specific date)' THEN 'once'
                WHEN 'one-time' THEN 'once'
                WHEN 'daily' THEN 'daily'
                WHEN 'custom days' THEN 'custom_days'
                WHEN 'custom_days' THEN 'custom_days'
                WHEN 'weekly' THEN 'weekly'
                WHEN 'once' THEN 'once'
                ELSE 'weekly'
            END
            """
        )
        connection.execute(
            "UPDATE weekly_classes SET recurrence='once' WHERE event_date IS NOT NULL"
        )
        connection.execute(
            "UPDATE weekly_classes SET recurrence='weekly' "
            "WHERE recurrence='once' AND event_date IS NULL"
        )
        for item in connection.execute(
            "SELECT id, start_time, end_time FROM weekly_classes"
        ).fetchall():
            try:
                normalized_start = datetime.strptime(item["start_time"], "%H:%M").strftime("%H:%M")
                normalized_end = datetime.strptime(item["end_time"], "%H:%M").strftime("%H:%M")
            except ValueError:
                continue
            connection.execute(
                "UPDATE weekly_classes SET start_time=?, end_time=? WHERE id=?",
                (normalized_start, normalized_end, item["id"]),
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS class_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                class_id INTEGER REFERENCES weekly_classes(id) ON DELETE SET NULL,
                task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                note TEXT NOT NULL,
                created_at TEXT NOT NULL,
                converted_task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL
            )
            """
        )
        note_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(class_notes)")
        }
        if "is_done" not in note_columns:
            connection.execute(
                "ALTER TABLE class_notes ADD COLUMN is_done INTEGER NOT NULL DEFAULT 0"
            )
        if "task_id" not in note_columns:
            connection.execute(
                "ALTER TABLE class_notes ADD COLUMN task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
                class_id INTEGER REFERENCES weekly_classes(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL DEFAULT 'study',
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                recurrence TEXT NOT NULL DEFAULT 'once',
                target_date TEXT,
                notified INTEGER NOT NULL DEFAULT 0,
                is_manual INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        schedule_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(schedules)")
        }
        for column, definition in (
            ("class_id", "INTEGER REFERENCES weekly_classes(id) ON DELETE CASCADE"),
            ("event_type", "TEXT NOT NULL DEFAULT 'study'"),
            ("recurrence", "TEXT NOT NULL DEFAULT 'once'"),
            ("target_date", "TEXT"),
            ("is_manual", "INTEGER NOT NULL DEFAULT 0"),
            ("checkin_status", "TEXT NOT NULL DEFAULT 'pending'"),
        ):
            if column not in schedule_columns:
                connection.execute(f"ALTER TABLE schedules ADD COLUMN {column} {definition}")
        connection.execute(
            "UPDATE schedules SET target_date=substr(start_time, 1, 10) "
            "WHERE target_date IS NULL"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS task_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT NOT NULL UNIQUE,
                occurrence_date TEXT NOT NULL,
                task_id INTEGER,
                schedule_id INTEGER,
                class_id INTEGER,
                start_time TEXT,
                end_time TEXT,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT '',
                course TEXT NOT NULL DEFAULT '',
                teacher TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                is_fixed_class INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        history_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(task_history)")
        }
        for column in ("priority", "course", "teacher", "location"):
            if column not in history_columns:
                definition = (
                    "TEXT NOT NULL DEFAULT ''"
                )
                connection.execute(
                    f"ALTER TABLE task_history ADD COLUMN {column} {definition}"
                )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_history_date ON task_history(occurrence_date, start_time)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                deadline TEXT NOT NULL,
                days_before INTEGER NOT NULL,
                sent_at TEXT NOT NULL,
                UNIQUE(task_id, deadline, days_before)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS assignment_due_alert_log (
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                deadline TEXT NOT NULL,
                period TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY(task_id, deadline, period)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS class_alert_log (
                class_id INTEGER NOT NULL REFERENCES weekly_classes(id) ON DELETE CASCADE,
                event_day TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY(class_id, event_day)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schedule_alert_log (
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                start_time TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY(task_id, start_time)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS alarm_state (
                event_key TEXT NOT NULL,
                occurrence_start TEXT NOT NULL,
                state TEXT NOT NULL,
                resume_at TEXT,
                event_json TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(event_key, occurrence_start)
            )
            """
        )
        alarm_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(alarm_state)")
        }
        if "event_json" not in alarm_columns:
            connection.execute("ALTER TABLE alarm_state ADD COLUMN event_json TEXT")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_schedules_start ON schedules(start_time, notified)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_deadline ON tasks(deadline, status)"
        )
        existing_settings = dict(
            connection.execute("SELECT key, value FROM settings").fetchall()
        )
        connection.executemany(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            DEFAULT_SETTINGS.items(),
        )
        legacy_lead_days = {
            "assignment_lead_days": "assignment_alert_days",
            "exam_lead_days": "exam_alert_days",
            "project_lead_days": "project_alert_days",
            "personal_lead_days": "personal_alert_days",
            "study_lead_days": "self_study_alert_days",
        }
        for new_key, old_key in legacy_lead_days.items():
            if new_key not in existing_settings and old_key in existing_settings:
                connection.execute(
                    "UPDATE settings SET value=? WHERE key=?",
                    (existing_settings[old_key], new_key),
                )
        if existing_settings.get("gemini_model") == "gemini-3.8-flash":
            connection.execute(
                "UPDATE settings SET value=? WHERE key='gemini_model'",
                (DEFAULT_SETTINGS["gemini_model"],),
            )
        if existing_settings.get("assistant_voice") == "bn-IN-TanishaaNeural":
            connection.execute(
                "UPDATE settings SET value=? WHERE key='assistant_voice'",
                (DEFAULT_SETTINGS["assistant_voice"],),
            )
        connection.execute(
            """
            DELETE FROM settings
            WHERE key IN ('ai_provider', 'openrouter_base_url', 'openrouter_model')
            """
        )
        _seed_fixed_classes(connection)


def _seed_fixed_classes(connection: sqlite3.Connection) -> None:
    for course, teacher, weekday, start_time, end_time in FIXED_WEEKLY_CLASSES:
        excluded = connection.execute(
            """
            SELECT 1 FROM fixed_class_exclusions
            WHERE course=? AND teacher=? AND weekday=? AND start_time=? AND end_time=?
            """,
            (course, teacher, weekday, start_time, end_time),
        ).fetchone()
        if excluded:
            continue
        existing = connection.execute(
            """
            SELECT id FROM weekly_classes
            WHERE course=? AND teacher=? AND weekday=? AND start_time=? AND end_time=?
              AND event_date IS NULL
            LIMIT 1
            """,
            (course, teacher, weekday, start_time, end_time),
        ).fetchone()
        if existing:
            connection.execute(
                "UPDATE weekly_classes SET is_fixed_class=1 WHERE id=?", (existing["id"],)
            )
        else:
            connection.execute(
                """
                INSERT INTO weekly_classes
                    (course, teacher, weekday, start_time, end_time, is_fixed_class)
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (course, teacher, weekday, start_time, end_time),
            )


def _exclude_fixed_class(
    connection: sqlite3.Connection, item: sqlite3.Row
) -> None:
    if not item["is_fixed_class"]:
        return
    connection.execute(
        """
        INSERT OR IGNORE INTO fixed_class_exclusions
            (course, teacher, weekday, start_time, end_time)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            item["course"],
            item["teacher"],
            item["weekday"],
            item["start_time"],
            item["end_time"],
        ),
    )


def create_task(
    title: str,
    deadline: str | None,
    priority: str = "Medium",
    estimated_minutes: int = 30,
    status: str = "Pending",
    description: str = "",
    category: str = "Homework",
    course: str = "",
    teacher: str = "",
    alert_days: int | None = None,
) -> int:
    title = title.strip()
    _validate_task(title, deadline, priority, estimated_minutes, status, category, alert_days)
    with _connect() as connection:
        return _insert_task(
            connection,
            title,
            deadline,
            priority,
            estimated_minutes,
            status,
            description,
            category,
            course,
            teacher,
            alert_days,
        )


def _insert_task(
    connection: sqlite3.Connection,
    title: str,
    deadline: str | None,
    priority: str,
    estimated_minutes: int,
    status: str,
    description: str,
    category: str,
    course: str,
    teacher: str,
    alert_days: int | None,
) -> int:
    completed_at = datetime.now().isoformat(timespec="seconds") if status == "Done" else None
    cursor = connection.execute(
        """
        INSERT INTO tasks
            (title, deadline, priority, estimated_minutes, status, completed_at,
             description, category, course, teacher, alert_days)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            title, deadline or None, priority, estimated_minutes, status, completed_at,
            description.strip(), category, course.strip(), teacher.strip(), alert_days,
        ),
    )
    return int(cursor.lastrowid)


def create_task_with_schedule(
    title: str,
    start_time: str,
    end_time: str,
    category: str,
    priority: str = "Medium",
    description: str = "",
    deadline: str | None = None,
) -> tuple[int, int]:
    title = title.strip()
    start = datetime.fromisoformat(start_time)
    end = datetime.fromisoformat(end_time)
    if end <= start:
        raise ValueError("End time must be after start time.")
    estimated_minutes = max(1, int((end - start).total_seconds() // 60))
    _validate_task(
        title,
        deadline,
        priority,
        estimated_minutes,
        "Pending",
        category,
        None,
    )
    with _connect() as connection:
        task_id = _insert_task(
            connection,
            title,
            deadline,
            priority,
            estimated_minutes,
            "Pending",
            description,
            category,
            "",
            "",
            None,
        )
        cursor = connection.execute(
            """
            INSERT INTO schedules
                (task_id, event_type, start_time, end_time, recurrence, target_date,
                 notified, is_manual)
            VALUES (?, 'study', ?, ?, 'once', ?, 0, 1)
            """,
            (
                task_id,
                start.isoformat(timespec="minutes"),
                end.isoformat(timespec="minutes"),
                start.date().isoformat(),
            ),
        )
        return task_id, int(cursor.lastrowid)


def _validate_task(
    title: str,
    deadline: str | None,
    priority: str,
    estimated_minutes: int,
    status: str,
    category: str,
    alert_days: int | None,
) -> None:
    if not title:
        raise ValueError("Task title is required.")
    if deadline:
        date.fromisoformat(deadline)
    if priority not in PRIORITIES:
        raise ValueError("Priority must be High, Medium, or Low.")
    if estimated_minutes < 1:
        raise ValueError("Estimated duration must be at least one minute.")
    if status not in ("Pending", "Done", "incomplete"):
        raise ValueError("Invalid task status.")
    if category not in CATEGORIES:
        raise ValueError("Choose a supported academic category.")
    if alert_days is not None and alert_days < 0:
        raise ValueError("Advance alert days cannot be negative.")


def update_task(
    task_id: int,
    title: str,
    deadline: str | None,
    priority: str,
    estimated_minutes: int,
    status: str,
    description: str = "",
    category: str = "Homework",
    course: str = "",
    teacher: str = "",
    alert_days: int | None = None,
) -> None:
    title = title.strip()
    _validate_task(title, deadline, priority, estimated_minutes, status, category, alert_days)
    with _connect() as connection:
        existing = connection.execute(
            "SELECT status, completed_at FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if existing is None:
            raise ValueError("Task not found.")
        completed_at = existing["completed_at"]
        if status == "Done" and existing["status"] != "Done":
            completed_at = datetime.now().isoformat(timespec="seconds")
        elif status != "Done":
            completed_at = None
        connection.execute(
            """
            UPDATE tasks SET title=?, deadline=?, priority=?, estimated_minutes=?,
                status=?, completed_at=?, description=?, category=?, course=?, teacher=?,
                alert_days=? WHERE id=?
            """,
            (
                title, deadline or None, priority, estimated_minutes, status, completed_at,
                description.strip(), category, course.strip(), teacher.strip(), alert_days, task_id,
            ),
        )


def set_task_status(task_id: int, status: str) -> None:
    if status not in ("Pending", "Done", "incomplete"):
        raise ValueError("Invalid task status.")
    with _connect() as connection:
        cursor = connection.execute(
            """
            UPDATE tasks SET status=?,
                completed_at=CASE WHEN ?='Done' THEN COALESCE(completed_at, ?)
                                  ELSE NULL END
            WHERE id=?
            """,
            (status, status, datetime.now().isoformat(timespec="seconds"), task_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Task not found.")
        connection.execute(
            "UPDATE schedules SET checkin_status=? WHERE task_id=?",
            (
                "completed"
                if status == "Done"
                else "incomplete"
                if status == "incomplete"
                else "pending",
                task_id,
            ),
        )
        today = date.today()
        _snapshot_history_day(connection, today)
        history_status = (
            "completed"
            if status == "Done"
            else "incomplete"
            if status == "incomplete"
            else "pending"
        )
        connection.execute(
            """
            UPDATE task_history SET status=?, updated_at=?
            WHERE task_id=? AND occurrence_date=?
            """,
            (
                history_status,
                datetime.now().isoformat(timespec="seconds"),
                task_id,
                today.isoformat(),
            ),
        )


def delete_task(task_id: int) -> None:
    with _connect() as connection:
        schedule_days = [
            date.fromisoformat(str(row["day"]))
            for row in connection.execute(
                """
                SELECT DISTINCT substr(start_time, 1, 10) AS day FROM schedules
                WHERE task_id=? AND substr(start_time, 1, 10)<=?
                """,
                (task_id, date.today().isoformat()),
            )
        ]
        for day in schedule_days:
            _snapshot_history_day(connection, day)
        deadline = connection.execute(
            "SELECT deadline FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        if deadline and deadline["deadline"]:
            deadline_day = date.fromisoformat(str(deadline["deadline"]))
            if deadline_day <= date.today():
                _snapshot_history_day(connection, deadline_day)
        schedule_event_keys = (
            f"schedule:{row['id']}"
            for row in connection.execute(
                "SELECT id FROM schedules WHERE task_id=?", (task_id,)
            )
        )
        _delete_alarm_states(connection, schedule_event_keys)
        connection.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        connection.execute(
            "DELETE FROM alarm_state WHERE event_key IN (?, ?, ?, ?)",
            (
                f"task:{task_id}",
                f"assignment-evening:{task_id}",
                f"assignment-morning:{task_id}",
                f"schedule:{task_id}",
            ),
        )


def _delete_alarm_states(
    connection: sqlite3.Connection, event_keys: Iterable[str]
) -> None:
    keys = list(event_keys)
    if not keys:
        return
    placeholders = ",".join("?" for _ in keys)
    connection.execute(
        f"DELETE FROM alarm_state WHERE event_key IN ({placeholders})",
        keys,
    )


def get_task(task_id: int) -> dict[str, Any] | None:
    with _connect() as connection:
        row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None


def get_tasks(
    include_done: bool = True,
    on_date: date | str | None = None,
) -> list[dict[str, Any]]:
    conditions: list[str] = []
    parameters: list[Any] = []
    if not include_done:
        conditions.append(
            "LOWER(status) NOT IN ('done', 'completed', 'incomplete')"
        )
    if on_date is not None:
        day = on_date.isoformat() if isinstance(on_date, date) else date.fromisoformat(on_date).isoformat()
        conditions.append("deadline = ?")
        parameters.append(day)
    query = "SELECT * FROM tasks"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += """
        ORDER BY CASE priority WHEN 'High' THEN 0 WHEN 'Medium' THEN 1 ELSE 2 END,
                 CASE WHEN deadline IS NULL THEN 1 ELSE 0 END, deadline, id
    """
    with _connect() as connection:
        return [dict(row) for row in connection.execute(query, parameters)]


def add_weekly_class(
    course: str,
    teacher: str,
    location: str,
    weekday: int,
    start_time: str,
    end_time: str,
    class_id: int | None = None,
    specific_date: date | str | None = None,
    event_type: str = "class",
    priority: str = "Medium",
    description: str = "",
    recurrence: str = "weekly",
    weekdays: Iterable[int] | None = None,
    all_day: bool = False,
) -> int:
    course = course.strip()
    if not course:
        raise ValueError("Title is required.")
    if event_type == "task":
        event_type = "project"
    if event_type not in (
        "class",
        "study",
        "project",
        "assignment",
        "exam",
        "entertainment",
        "outing",
        "fitness",
        "personal",
    ):
        raise ValueError("Choose a supported schedule category.")
    if priority not in PRIORITIES:
        raise ValueError("Priority must be High, Medium, or Low.")
    recurrence = normalize_recurrence(recurrence)
    event_date = (
        specific_date.isoformat()
        if isinstance(specific_date, date)
        else date.fromisoformat(specific_date).isoformat()
        if specific_date
        else None
    )
    if specific_date is not None and recurrence == "weekly":
        recurrence = "once"
    if recurrence == "once" and event_date is None:
        raise ValueError("Choose a date for a one-time schedule.")
    if recurrence != "once":
        event_date = None
    selected_weekdays = sorted(set(weekdays or [weekday]))
    if recurrence == "daily":
        selected_weekdays = list(range(7))
    elif recurrence == "once":
        selected_weekdays = [date.fromisoformat(event_date).weekday()]
    elif recurrence == "weekly":
        selected_weekdays = [weekday]
    if not selected_weekdays or any(day not in range(7) for day in selected_weekdays):
        raise ValueError("Choose at least one valid weekday.")
    weekday = selected_weekdays[0]
    if all_day:
        start_time, end_time = "00:00", "23:59"
    else:
        start = datetime.strptime(start_time, "%H:%M")
        end = datetime.strptime(end_time, "%H:%M")
        if end <= start:
            raise ValueError("End time must be after its start time.")
        start_time = start.strftime("%H:%M")
        end_time = end.strftime("%H:%M")

    with _connect() as connection:
        existing_item: sqlite3.Row | None = None
        if class_id is not None:
            existing_item = connection.execute(
                "SELECT * FROM weekly_classes WHERE id=?", (class_id,)
            ).fetchone()
            if existing_item is None:
                raise ValueError("Schedule entry not found.")
            _snapshot_class_occurrences(connection, class_id)

        weekdays_text = ",".join(str(day) for day in selected_weekdays)
        if class_id is None:
            cursor = connection.execute(
                """
                INSERT INTO weekly_classes
                    (course, teacher, location, weekday, start_time, end_time, event_date,
                     event_type, priority, description, recurrence, weekdays, all_day)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    course, teacher.strip(), location.strip(), weekday, start_time, end_time,
                    event_date, event_type, priority, description.strip(), recurrence,
                    weekdays_text, int(all_day),
                ),
            )
            return int(cursor.lastrowid)
        if existing_item is not None:
            _exclude_fixed_class(connection, existing_item)
        connection.execute(
            """
            UPDATE weekly_classes SET course=?, teacher=?, location=?, weekday=?,
                start_time=?, end_time=?, event_date=?, event_type=?, priority=?,
                description=?, recurrence=?, weekdays=?, all_day=? WHERE id=?
            """,
            (
                course, teacher.strip(), location.strip(), weekday, start_time, end_time,
                event_date, event_type, priority, description.strip(), recurrence,
                weekdays_text, int(all_day), class_id,
            ),
        )
        return class_id


def delete_weekly_class(class_id: int) -> None:
    with _connect() as connection:
        item = connection.execute(
            "SELECT * FROM weekly_classes WHERE id=?", (class_id,)
        ).fetchone()
        if item is None:
            raise ValueError("Schedule entry not found.")
        _snapshot_class_occurrences(connection, class_id)
        _exclude_fixed_class(connection, item)
        schedule_event_keys = (
            f"schedule:{row['id']}"
            for row in connection.execute(
                "SELECT id FROM schedules WHERE class_id=?", (class_id,)
            )
        )
        _delete_alarm_states(connection, schedule_event_keys)
        connection.execute("DELETE FROM weekly_classes WHERE id=?", (class_id,))
        connection.execute(
            "DELETE FROM alarm_state WHERE event_key=?",
            (f"class:{class_id}",),
        )


def _class_matches_weekday(item: dict[str, Any], weekday: int) -> bool:
    if item.get("event_date"):
        return date.fromisoformat(item["event_date"]).weekday() == weekday
    weekdays = item.get("weekdays") or str(item["weekday"])
    return weekday in {int(value) for value in weekdays.split(",") if value}


def _classes_for_day(
    connection: sqlite3.Connection, day: date
) -> list[dict[str, Any]]:
    rows = [
        dict(row)
        for row in connection.execute(
            """
            SELECT * FROM weekly_classes
            WHERE enabled=1 AND (event_date IS NULL OR event_date=?)
            ORDER BY start_time, id
            """,
            (day.isoformat(),),
        )
    ]
    return [
        item
        for item in rows
        if (
            item.get("event_date") == day.isoformat()
            if item.get("event_date")
            else _class_matches_weekday(item, day.weekday())
        )
    ]


def _snapshot_class_occurrences(
    connection: sqlite3.Connection, class_id: int
) -> None:
    row = connection.execute(
        "SELECT * FROM weekly_classes WHERE id=?", (class_id,)
    ).fetchone()
    if row is None:
        return
    item = dict(row)
    today = date.today()
    start_day = (
        date.fromisoformat(str(item["event_date"]))
        if item["event_date"]
        else today - timedelta(days=365)
    )
    current_day = start_day
    while current_day <= today:
        is_occurrence = (
            item.get("event_date") == current_day.isoformat()
            if item.get("event_date")
            else _class_matches_weekday(item, current_day.weekday())
        )
        if is_occurrence:
            _upsert_history(
                connection,
                event_key=f"class:{class_id}:{current_day.isoformat()}",
                occurrence_day=current_day,
                task_id=None,
                schedule_id=None,
                class_id=class_id,
                start_time=str(item["start_time"]),
                end_time=str(item["end_time"]),
                title=str(item.get("course") or "Scheduled class"),
                category=_history_category(str(item.get("event_type") or "class")),
                status="pending",
                is_fixed_class=bool(item.get("is_fixed_class")),
            )
        current_day += timedelta(days=1)


def get_weekly_classes(
    weekday: int | None = None, enabled_only: bool = True
) -> list[dict[str, Any]]:
    conditions: list[str] = []
    parameters: list[Any] = []
    if enabled_only:
        conditions.append("enabled=1")
    query = "SELECT * FROM weekly_classes"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY weekday, start_time, id"
    with _connect() as connection:
        rows = [dict(row) for row in connection.execute(query, parameters)]
    if weekday is not None:
        rows = [item for item in rows if _class_matches_weekday(item, weekday)]
    return rows


def get_classes_for_day(day: date) -> list[dict[str, Any]]:
    with _connect() as connection:
        return _classes_for_day(connection, day)


def add_class_note(
    note: str,
    class_id: int | None = None,
    task_id: int | None = None,
) -> int:
    note = note.strip()
    if not note:
        raise ValueError("Enter a class note first.")
    with _connect() as connection:
        cursor = connection.execute(
            """
            INSERT INTO class_notes(class_id, task_id, note, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                class_id,
                task_id,
                note,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        return int(cursor.lastrowid)


def get_class_notes(class_id: int | None = None) -> list[dict[str, Any]]:
    query = """
        SELECT n.*, COALESCE(c.course, t.title) AS course FROM class_notes n
        LEFT JOIN weekly_classes c ON c.id=n.class_id
        LEFT JOIN tasks t ON t.id=n.task_id
    """
    parameters: tuple[Any, ...] = ()
    if class_id is not None:
        query += " WHERE n.class_id=?"
        parameters = (class_id,)
    query += " ORDER BY n.created_at DESC, n.id DESC"
    with _connect() as connection:
        return [dict(row) for row in connection.execute(query, parameters)]


def set_class_note_done(note_id: int, is_done: bool) -> None:
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE class_notes SET is_done=? WHERE id=?",
            (int(is_done), note_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Note not found.")


def delete_class_note(note_id: int) -> None:
    with _connect() as connection:
        connection.execute("DELETE FROM class_notes WHERE id=?", (note_id,))


def convert_note_to_task(
    note_id: int,
    category: str,
    deadline: str | None = None,
    priority: str = "Medium",
) -> int:
    if category not in CATEGORIES:
        raise ValueError("Choose a supported academic category.")
    if priority not in PRIORITIES:
        raise ValueError("Priority must be High, Medium, or Low.")
    if deadline:
        date.fromisoformat(deadline)
    with _connect() as connection:
        note = connection.execute(
            """
            SELECT n.*, c.course, c.teacher FROM class_notes n
            LEFT JOIN weekly_classes c ON c.id=n.class_id WHERE n.id=?
            """,
            (note_id,),
        ).fetchone()
        if note is None:
            raise ValueError("Class note not found.")
        if note["converted_task_id"]:
            raise ValueError("This note has already been converted.")
        cursor = connection.execute(
            """
            INSERT INTO tasks(title, deadline, priority, estimated_minutes, description,
                              category, course, teacher)
            VALUES (?, ?, ?, 30, ?, ?, ?, ?)
            """,
            (
                note["note"][:120], deadline or None, priority, note["note"], category,
                note["course"] or "", note["teacher"] or "",
            ),
        )
        task_id = int(cursor.lastrowid)
        connection.execute(
            "UPDATE class_notes SET converted_task_id=? WHERE id=?", (task_id, note_id)
        )
        return task_id


def replace_schedule(items: Iterable[dict[str, Any]]) -> None:
    records = list(items)
    with _connect() as connection:
        existing_days = [
            date.fromisoformat(str(row["day"]))
            for row in connection.execute(
                """
                SELECT DISTINCT substr(start_time, 1, 10) AS day FROM schedules
                WHERE event_type='study' AND substr(start_time, 1, 10)<=?
                """,
                (date.today().isoformat(),),
            )
        ]
        for day in existing_days:
            _snapshot_history_day(connection, day)
        connection.execute("DELETE FROM schedules WHERE event_type='study'")
        connection.executemany(
            """
            INSERT INTO schedules
                (task_id, class_id, event_type, start_time, end_time, recurrence,
                 target_date, notified)
            VALUES (?, ?, ?, ?, ?, 'once', ?, 0)
            """,
            [
                (item.get("task_id"), item.get("class_id"), item.get("event_type", "study"),
                 item["start_time"], item["end_time"],
                 datetime.fromisoformat(str(item["start_time"])).date().isoformat())
                for item in records
            ],
        )


def get_schedules(
    on_date: date | str | None = None,
    include_done: bool = False,
) -> list[dict[str, Any]]:
    query = """
        SELECT s.id, s.task_id, s.class_id, s.event_type, s.start_time, s.end_time,
               s.recurrence, s.target_date,
               s.notified, s.is_manual, s.checkin_status,
               t.title, t.category, t.priority, t.estimated_minutes,
               t.deadline, t.course AS task_course, t.teacher AS task_teacher,
               t.description AS task_description,
               t.status AS task_status, c.is_fixed_class AS class_is_fixed,
               c.course AS class_course, c.teacher, c.location
        FROM schedules s
        LEFT JOIN tasks t ON t.id=s.task_id
        LEFT JOIN weekly_classes c ON c.id=s.class_id
    """
    conditions = []
    if not include_done:
        conditions.append(
            "LOWER(COALESCE(t.status, '')) NOT IN "
            "('done', 'completed', 'incomplete')"
        )
    parameters: tuple[Any, ...] = ()
    if on_date is not None:
        day = on_date.isoformat() if isinstance(on_date, date) else date.fromisoformat(on_date).isoformat()
        conditions.append("substr(s.start_time, 1, 10)=?")
        parameters = (day,)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY s.start_time, s.id"
    with _connect() as connection:
        return [dict(row) for row in connection.execute(query, parameters)]


def _history_status(task_status: Any, checkin_status: Any = None) -> str:
    normalized_task_status = str(task_status or "").casefold()
    normalized_checkin_status = str(checkin_status or "").casefold()
    if normalized_task_status in {"done", "completed"}:
        return "completed"
    if normalized_task_status == "incomplete" or normalized_checkin_status == "incomplete":
        return "incomplete"
    return "pending"


def _history_category(event_type: str, task_category: str | None = None) -> str:
    if task_category:
        return task_category
    return {
        "class": "Class / Academic",
        "study": "Study / Reading",
        "project": "Work / Project",
        "assignment": "Assignment / Deadline",
        "exam": "Assignment / Deadline",
        "entertainment": "Gaming / Entertainment",
        "outing": "Outing / Hangout",
        "fitness": "Fitness / Health",
        "personal": "Personal / Daily Habit",
    }.get(event_type, "Personal / Daily Habit")


def _upsert_history(
    connection: sqlite3.Connection,
    *,
    event_key: str,
    occurrence_day: date,
    task_id: int | None,
    schedule_id: int | None,
    class_id: int | None,
    start_time: str | None,
    end_time: str | None,
    title: str,
    category: str,
    status: str,
    priority: str = "",
    course: str = "",
    teacher: str = "",
    location: str = "",
    is_fixed_class: bool = False,
) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    connection.execute(
        """
        INSERT INTO task_history (
            event_key, occurrence_date, task_id, schedule_id, class_id,
            start_time, end_time, title, category, priority, course, teacher, location,
            status, is_fixed_class, recorded_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_key) DO UPDATE SET
            occurrence_date=excluded.occurrence_date,
            task_id=excluded.task_id,
            schedule_id=excluded.schedule_id,
            class_id=excluded.class_id,
            start_time=excluded.start_time,
            end_time=excluded.end_time,
            title=excluded.title,
            category=excluded.category,
            priority=excluded.priority,
            course=excluded.course,
            teacher=excluded.teacher,
            location=excluded.location,
            status=CASE
                WHEN task_history.status='pending' THEN excluded.status
                ELSE task_history.status
            END,
            is_fixed_class=excluded.is_fixed_class,
            updated_at=excluded.updated_at
        """,
        (
            event_key,
            occurrence_day.isoformat(),
            task_id,
            schedule_id,
            class_id,
            start_time,
            end_time,
            title,
            category,
            priority,
            course,
            teacher,
            location,
            status,
            int(is_fixed_class),
            now,
            now,
        ),
    )


def _snapshot_history_day(
    connection: sqlite3.Connection, occurrence_day: date
) -> None:
    day_text = occurrence_day.isoformat()
    for item in _classes_for_day(connection, occurrence_day):
        _upsert_history(
            connection,
            event_key=f"class:{item['id']}:{day_text}",
            occurrence_day=occurrence_day,
            task_id=None,
            schedule_id=None,
            class_id=int(item["id"]),
            start_time=str(item["start_time"]),
            end_time=str(item["end_time"]),
            title=str(item.get("course") or "Scheduled class"),
            category=_history_category(str(item.get("event_type") or "class")),
            status="pending",
            course=str(item.get("course") or ""),
            teacher=str(item.get("teacher") or ""),
            location=str(item.get("location") or ""),
            is_fixed_class=bool(item.get("is_fixed_class")),
        )

    scheduled_task_ids: set[int] = set()
    for item in connection.execute(
        """
        SELECT s.id, s.task_id, s.class_id, s.event_type, s.start_time, s.end_time,
               s.checkin_status, t.title, t.category, t.status AS task_status,
               t.priority AS task_priority, t.course AS task_course,
               t.teacher AS task_teacher,
               c.course AS class_course, c.teacher AS class_teacher,
               c.location AS class_location, c.is_fixed_class AS class_is_fixed
        FROM schedules s
        LEFT JOIN tasks t ON t.id=s.task_id
        LEFT JOIN weekly_classes c ON c.id=s.class_id
        WHERE substr(s.start_time, 1, 10)=?
        ORDER BY s.start_time, s.id
        """,
        (day_text,),
    ):
        task_id = int(item["task_id"]) if item["task_id"] is not None else None
        if task_id is not None:
            scheduled_task_ids.add(task_id)
        event_type = str(item["event_type"] or "study")
        _upsert_history(
            connection,
            event_key=f"schedule:{item['id']}",
            occurrence_day=occurrence_day,
            task_id=task_id,
            schedule_id=int(item["id"]),
            class_id=(
                int(item["class_id"]) if item["class_id"] is not None else None
            ),
            start_time=str(item["start_time"]),
            end_time=str(item["end_time"]),
            title=str(item["title"] or item["class_course"] or "Scheduled task"),
            category=_history_category(event_type, item["category"]),
            status=_history_status(item["task_status"], item["checkin_status"]),
            priority=str(item["task_priority"] or ""),
            course=str(item["task_course"] or ""),
            teacher=str(item["task_teacher"] or item["class_teacher"] or ""),
            location=str(item["class_location"] or ""),
            is_fixed_class=bool(item["class_is_fixed"]),
        )

    for task in connection.execute(
        """
        SELECT id, title, category, status, priority, course, teacher
        FROM tasks WHERE deadline=?
        """,
        (day_text,),
    ):
        task_id = int(task["id"])
        if task_id in scheduled_task_ids:
            continue
        _upsert_history(
            connection,
            event_key=f"task:{task_id}:{day_text}",
            occurrence_day=occurrence_day,
            task_id=task_id,
            schedule_id=None,
            class_id=None,
            start_time=None,
            end_time=None,
            title=str(task["title"]),
            category=str(task["category"] or "Personal / Daily Habit"),
            status=_history_status(task["status"]),
            priority=str(task["priority"] or ""),
            course=str(task["course"] or ""),
            teacher=str(task["teacher"] or ""),
        )


def get_daily_history(day: date | str) -> list[dict[str, Any]]:
    selected_day = day if isinstance(day, date) else date.fromisoformat(day)
    with _connect() as connection:
        _snapshot_history_day(connection, selected_day)
        rows = connection.execute(
            """
            SELECT * FROM task_history WHERE occurrence_date=?
            ORDER BY CASE WHEN start_time IS NULL THEN 0 ELSE 1 END,
                     start_time, title COLLATE NOCASE, id
            """,
            (selected_day.isoformat(),),
        )
        return [dict(row) for row in rows]


def get_class_history_statuses(day: date | str) -> dict[int, str]:
    selected_day = day if isinstance(day, date) else date.fromisoformat(day)
    with _connect() as connection:
        rows = connection.execute(
            """
            SELECT class_id, status FROM task_history
            WHERE occurrence_date=? AND class_id IS NOT NULL
            """,
            (selected_day.isoformat(),),
        )
        return {
            int(row["class_id"]): str(row["status"])
            for row in rows
        }


def get_all_task_history() -> list[dict[str, Any]]:
    with _connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                """
                SELECT * FROM task_history
                ORDER BY occurrence_date, start_time, title COLLATE NOCASE, id
                """
            )
        ]


def set_task_history_status(history_id: int, status: str) -> None:
    if status not in {"pending", "completed", "incomplete"}:
        raise ValueError("Invalid history status.")
    with _connect() as connection:
        item = connection.execute(
            """
            SELECT occurrence_date, task_id, schedule_id
            FROM task_history WHERE id=?
            """,
            (history_id,),
        ).fetchone()
        if item is None:
            raise ValueError("History entry not found.")
        now = datetime.now().isoformat(timespec="seconds")
        connection.execute(
            "UPDATE task_history SET status=?, updated_at=? WHERE id=?",
            (status, now, history_id),
        )
        if item["task_id"] is None or item["occurrence_date"] != date.today().isoformat():
            return
        task_status = {
            "pending": "Pending",
            "completed": "Done",
            "incomplete": "incomplete",
        }[status]
        connection.execute(
            """
            UPDATE tasks SET status=?,
                completed_at=CASE WHEN ?='Done' THEN COALESCE(completed_at, ?)
                                  ELSE NULL END
            WHERE id=?
            """,
            (task_status, task_status, now, item["task_id"]),
        )
        if item["schedule_id"] is not None:
            checkin_status = {
                "pending": "pending",
                "completed": "completed",
                "incomplete": "incomplete",
            }[status]
            connection.execute(
                "UPDATE schedules SET checkin_status=? WHERE id=?",
                (checkin_status, item["schedule_id"]),
            )


def set_schedule_checkin_status(schedule_id: int, status: str) -> None:
    if status != "incomplete":
        raise ValueError("Invalid schedule check-in status.")
    with _connect() as connection:
        schedule = connection.execute(
            """
            SELECT s.task_id, s.start_time, t.status
            FROM schedules s JOIN tasks t ON t.id=s.task_id WHERE s.id=?
            """,
            (schedule_id,),
        ).fetchone()
        if schedule is None or str(schedule["status"]).casefold() in {
            "done",
            "completed",
        }:
            raise ValueError("Scheduled task not found.")
        connection.execute(
            "UPDATE schedules SET checkin_status=? WHERE id=?",
            (status, schedule_id),
        )
        connection.execute(
            "UPDATE tasks SET status='incomplete', completed_at=NULL WHERE id=?",
            (schedule["task_id"],),
        )
        day = date.fromisoformat(str(schedule["start_time"])[:10])
        _snapshot_history_day(connection, day)
        connection.execute(
            """
            UPDATE task_history SET status='incomplete', updated_at=?
            WHERE event_key=? OR schedule_id=?
            """,
            (
                datetime.now().isoformat(timespec="seconds"),
                f"schedule:{schedule_id}",
                schedule_id,
            ),
        )


def get_schedule(schedule_id: int) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in get_schedules(include_done=True)
            if int(item["id"]) == schedule_id
        ),
        None,
    )


def update_schedule(schedule_id: int, start_time: str, end_time: str) -> None:
    start = datetime.fromisoformat(start_time)
    end = datetime.fromisoformat(end_time)
    if end <= start:
        raise ValueError("End time must be after start time.")
    with _connect() as connection:
        previous = connection.execute(
            "SELECT start_time FROM schedules WHERE id=?", (schedule_id,)
        ).fetchone()
        if previous is not None:
            previous_day = date.fromisoformat(str(previous["start_time"])[:10])
            if previous_day <= date.today():
                _snapshot_history_day(connection, previous_day)
        cursor = connection.execute(
            """
            UPDATE schedules
            SET start_time=?, end_time=?, notified=0, is_manual=1,
                checkin_status='pending'
            WHERE id=?
            """,
            (start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"), schedule_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Schedule entry not found.")


def extend_task_schedule(schedule_id: int, extra_minutes: int) -> tuple[str, str]:
    if extra_minutes < 1:
        raise ValueError("Extra time must be at least one minute.")
    schedule = get_schedule(schedule_id)
    if schedule is None or schedule.get("task_id") is None:
        raise ValueError("Pending scheduled task not found.")
    if str(schedule.get("task_status") or "").casefold() not in {
        "pending",
        "in progress",
        "incomplete",
    }:
        raise ValueError("Only a pending task can be extended.")
    if schedule.get("class_is_fixed"):
        raise ValueError("Fixed university classes cannot be rescheduled.")

    original_start = datetime.fromisoformat(str(schedule["start_time"]))
    original_end = datetime.fromisoformat(str(schedule["end_time"]))
    duration = original_end - original_start + timedelta(minutes=extra_minutes)
    candidate_start = original_start

    for _ in range(32):
        candidate_end = candidate_start + duration
        fixed_blocks: list[tuple[datetime, datetime]] = []
        current_day = candidate_start.date()
        while current_day <= candidate_end.date():
            for item in get_classes_for_day(current_day):
                if not item.get("is_fixed_class") or item.get("all_day"):
                    continue
                class_start = datetime.combine(
                    current_day,
                    datetime.strptime(item["start_time"], "%H:%M").time(),
                    tzinfo=candidate_start.tzinfo,
                )
                class_end = datetime.combine(
                    current_day,
                    datetime.strptime(item["end_time"], "%H:%M").time(),
                    tzinfo=candidate_start.tzinfo,
                )
                if candidate_start < class_end and candidate_end > class_start:
                    fixed_blocks.append((class_start, class_end))
            current_day += timedelta(days=1)
        if not fixed_blocks:
            break
        next_start = max(block[1] for block in fixed_blocks)
        if next_start <= candidate_start:
            raise ValueError("Could not find a free time after the fixed class.")
        candidate_start = next_start
    else:
        raise ValueError("Could not find a free slot after the fixed classes.")

    new_start = candidate_start.isoformat(timespec="minutes")
    new_end = candidate_end.isoformat(timespec="minutes")
    update_schedule(schedule_id, new_start, new_end)
    if str(schedule.get("task_status") or "").casefold() == "incomplete":
        set_task_status(int(schedule["task_id"]), "Pending")
    return new_start, new_end


def link_task_to_schedule(schedule_id: int, task_id: int) -> None:
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE schedules SET task_id=? WHERE id=?",
            (task_id, schedule_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Schedule entry not found.")


def delete_schedule(schedule_id: int) -> None:
    with _connect() as connection:
        schedule = connection.execute(
            "SELECT start_time FROM schedules WHERE id=?", (schedule_id,)
        ).fetchone()
        if schedule is not None:
            day = date.fromisoformat(str(schedule["start_time"])[:10])
            if day <= date.today():
                _snapshot_history_day(connection, day)
        connection.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
        connection.execute(
            "DELETE FROM alarm_state WHERE event_key=?",
            (f"schedule:{schedule_id}",),
        )


def get_alarm_state(event_key: str, occurrence_start: str) -> dict[str, Any] | None:
    with _connect() as connection:
        row = connection.execute(
            """
            SELECT event_key, occurrence_start, state, resume_at, event_json, updated_at
            FROM alarm_state WHERE event_key=? AND occurrence_start=?
            """,
            (event_key, occurrence_start),
        ).fetchone()
        return dict(row) if row else None


def set_alarm_state(
    event_key: str,
    occurrence_start: str,
    state: str,
    resume_at: str | None = None,
    event_data: dict[str, Any] | None = None,
) -> None:
    if state not in ("ringing", "snoozed", "acknowledged"):
        raise ValueError("Invalid alarm state.")
    with _connect() as connection:
        connection.execute(
            """
            INSERT INTO alarm_state (
                event_key, occurrence_start, state, resume_at, event_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_key, occurrence_start) DO UPDATE SET
                state=excluded.state,
                resume_at=excluded.resume_at,
                event_json=COALESCE(excluded.event_json, alarm_state.event_json),
                updated_at=excluded.updated_at
            """,
            (
                event_key,
                occurrence_start,
                state,
                resume_at,
                json.dumps(event_data) if event_data is not None else None,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )


def get_snoozed_alarms() -> list[dict[str, Any]]:
    with _connect() as connection:
        rows = connection.execute(
            """
            SELECT event_key, occurrence_start, resume_at, event_json
            FROM alarm_state
            WHERE state='snoozed' AND resume_at IS NOT NULL AND event_json IS NOT NULL
            """
        ).fetchall()
    alarms: list[dict[str, Any]] = []
    for row in rows:
        try:
            event = json.loads(row["event_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("A persisted snoozed alarm has invalid event data.") from exc
        if not isinstance(event, dict):
            raise ValueError("A persisted snoozed alarm has invalid event data.")
        alarms.append(
            {
                "event_key": row["event_key"],
                "occurrence_start": row["occurrence_start"],
                "resume_at": row["resume_at"],
                "event": event,
            }
        )
    return alarms


def claim_due_events(now: datetime | None = None) -> list[dict[str, Any]]:
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current_dt = now or datetime.now()
        earliest = current_dt + timedelta(minutes=4)
        latest = current_dt + timedelta(minutes=6)
        rows = connection.execute(
            """
            SELECT s.id, s.task_id, s.event_type, s.start_time,
                   COALESCE(t.title, c.course) AS title,
                   COALESCE(t.course, c.course, '') AS course,
                   COALESCE(t.teacher, c.teacher, '') AS teacher,
                   t.category
            FROM schedules s
            LEFT JOIN tasks t ON t.id=s.task_id
            LEFT JOIN weekly_classes c ON c.id=s.class_id
            WHERE s.notified=0 AND s.start_time>=? AND s.start_time<=?
              AND (t.status IS NULL OR t.status!='Done')
            """,
            (
                earliest.isoformat(timespec="minutes"),
                latest.isoformat(timespec="minutes"),
            ),
        ).fetchall()
        if rows:
            connection.executemany(
                "UPDATE schedules SET notified=1 WHERE id=?", [(row["id"],) for row in rows]
            )
        events: list[dict[str, Any]] = []
        for row in rows:
            if row["task_id"] is not None:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO schedule_alert_log(task_id, start_time, sent_at)
                    VALUES (?, ?, ?)
                    """,
                    (
                        row["task_id"],
                        row["start_time"],
                        datetime.now().isoformat(timespec="seconds"),
                    ),
                )
                if cursor.rowcount == 0:
                    continue
            events.append(dict(row))
        class_days = {earliest.date(), latest.date()}
        for class_day in class_days:
            day_start = earliest if class_day == earliest.date() else datetime.combine(
                class_day, datetime.min.time()
            )
            day_end = latest if class_day == latest.date() else datetime.combine(
                class_day, datetime.max.time()
            )
            classes = connection.execute(
                """
                SELECT id, course AS title, course, teacher, start_time, end_time, event_type
                FROM weekly_classes
                WHERE enabled=1 AND all_day=0 AND start_time>=? AND start_time<=?
                  AND (
                    (
                        event_date IS NULL
                        AND instr(
                            ',' || COALESCE(weekdays, CAST(weekday AS TEXT)) || ',',
                            ',' || CAST(? AS TEXT) || ','
                        ) > 0
                    )
                    OR event_date=?
                  )
                """,
                (
                    day_start.strftime("%H:%M"),
                    day_end.strftime("%H:%M"),
                    class_day.weekday(),
                    class_day.isoformat(),
                ),
            ).fetchall()
            for item in classes:
                class_start = datetime.combine(
                    class_day, datetime.strptime(item["start_time"], "%H:%M").time()
                )
                if not earliest <= class_start <= latest:
                    continue
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO class_alert_log(class_id, event_day, sent_at)
                    VALUES (?, ?, ?)
                    """,
                    (
                        item["id"],
                        class_day.isoformat(),
                        datetime.now().isoformat(timespec="seconds"),
                    ),
                )
                if cursor.rowcount:
                    events.append(
                        {
                            "event_type": item["event_type"],
                            "title": item["title"],
                            "course": item["course"],
                            "teacher": item["teacher"],
                            "start_time": class_start.isoformat(timespec="minutes"),
                            "category": "Class",
                        }
                    )
        return events


def claim_advance_alerts(
    today: date | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    current_dt = now or datetime.now()
    current_day = today or current_dt.date()
    current_time = current_dt.strftime("%H:%M")
    assignment_period = None
    if "09:00" <= current_time < "09:05":
        assignment_period = "morning"
    elif "18:00" <= current_time < "18:05":
        assignment_period = "evening"
    settings = get_settings()
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        tasks = connection.execute(
            "SELECT * FROM tasks WHERE status='Pending' AND deadline IS NOT NULL"
        ).fetchall()
        alerts: list[dict[str, Any]] = []
        for row in tasks:
            try:
                days_left = (date.fromisoformat(row["deadline"]) - current_day).days
            except ValueError:
                continue
            if days_left < 0:
                continue
            if days_left == 0:
                if row["category"] != "Assignment" or assignment_period is None:
                    continue
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO assignment_due_alert_log
                        (task_id, deadline, period, sent_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        row["id"],
                        row["deadline"],
                        assignment_period,
                        current_dt.isoformat(timespec="seconds"),
                    ),
                )
                if cursor.rowcount:
                    alerts.append(
                        dict(row)
                        | {"days_left": 0, "alert_period": assignment_period}
                    )
                continue
            if row["alert_days"] is not None:
                thresholds = {int(row["alert_days"])} if int(row["alert_days"]) > 0 else set()
            else:
                setting_key = {
                    "Assignment": "assignment_alert_days",
                    "Class": "class_alert_days",
                    "Class Test (CT)": "ct_alert_days",
                    "Exam": "exam_alert_days",
                    "Exam / Deadline": "exam_alert_days",
                    "Homework": "homework_alert_days",
                    "Self-Study": "self_study_alert_days",
                    "Study": "self_study_alert_days",
                    "Project / Work": "project_alert_days",
                    "Personal": "personal_alert_days",
                }[row["category"]]
                thresholds = {int(settings.get(setting_key, "0"))}
            if days_left not in thresholds or days_left == 0:
                continue
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO alert_log(task_id, deadline, days_before, sent_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    row["id"], row["deadline"], days_left,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            if cursor.rowcount:
                alerts.append(dict(row) | {"days_left": days_left})
        return alerts


def get_settings() -> dict[str, str]:
    with _connect() as connection:
        values = dict(connection.execute("SELECT key, value FROM settings").fetchall())
    return {**DEFAULT_SETTINGS, **values}


def set_settings(values: dict[str, str | int]) -> None:
    with _connect() as connection:
        connection.executemany(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(key, str(value)) for key, value in values.items()],
        )


def get_progress(today: date | None = None) -> dict[str, int]:
    current_day = today or date.today()
    today_text = current_day.isoformat()
    with _connect() as connection:
        totals = connection.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status='Done' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN status='Pending' THEN 1 ELSE 0 END) AS pending
            FROM tasks
            """
        ).fetchone()
        daily = connection.execute(
            """
            SELECT COALESCE(SUM(estimated_minutes), 0) AS minutes
            FROM tasks WHERE status='Done' AND substr(completed_at, 1, 10)=?
            """,
            (today_text,),
        ).fetchone()
        due_soon = connection.execute(
            """
            SELECT COUNT(*) FROM tasks
            WHERE status='Pending' AND deadline BETWEEN ? AND ?
            """,
            (today_text, (current_day + timedelta(days=14)).isoformat()),
        ).fetchone()[0]
        return {
            "total": int(totals["total"] or 0),
            "completed": int(totals["completed"] or 0),
            "pending": int(totals["pending"] or 0),
            "minutes_today": int(daily["minutes"] or 0),
            "upcoming": int(due_soon or 0),
        }


def get_day_events(day: date) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for task in get_tasks(on_date=day):
        is_assignment = task["category"] == "Assignment"
        events.append(
            {
                "event_type": task["category"].lower().replace(" ", "_"),
                "category": task["category"],
                "title": task["title"],
                "time": "" if is_assignment else "All day",
                "due_date": task["deadline"] if is_assignment else None,
                "_sort_time": "00:00",
                "detail": " · ".join(
                    value
                    for value in (
                        task["course"],
                        task["teacher"],
                        task.get("description", ""),
                    )
                    if value
                ),
            }
        )
    for item in get_classes_for_day(day):
        events.append(
            {
                "event_type": item.get("event_type", "class"),
                "category": {
                    "class": "Class",
                    "study": "Study",
                    "project": "Project / Work",
                    "task": "Project / Work",
                    "assignment": "Assignment",
                    "exam": "Exam / Deadline",
                    "personal": "Personal",
                }.get(item.get("event_type", "class"), "Class"),
                "title": item["course"],
                "time": (
                    "All day / Flexible time"
                    if item.get("all_day")
                    else (
                        f"{format_time_12h(item['start_time'])} – "
                        f"{format_time_12h(item['end_time'])}"
                    )
                ),
                "due_date": None,
                "_sort_time": (
                    datetime.fromisoformat(item["start_time"]).strftime("%H:%M")
                    if "T" in item["start_time"]
                    else item["start_time"]
                ),
                "detail": " · ".join(
                    value
                    for value in (
                        item["teacher"],
                        item["location"],
                        item.get("description", ""),
                        item.get("priority", ""),
                    )
                    if value
                ),
            }
        )
    for item in get_schedules(day):
        if item["event_type"] == "study":
            category = str(item.get("category") or "Study")
            events.append(
                {
                    "event_type": "study",
                    "category": category,
                    "title": item["title"] or "Study block",
                    "time": (
                        f"{format_time_12h(item['start_time'])} – "
                        f"{format_time_12h(item['end_time'])}"
                    ),
                    "due_date": None,
                    "_sort_time": item["start_time"],
                    "detail": item.get("course") or "",
                }
            )
    events.sort(key=lambda event: event["_sort_time"])
    for event in events:
        event.pop("_sort_time")
    return events


def format_time_12h(value: str) -> str:
    return _format_time_12h(value)


def get_class_blocks(day: date) -> list[dict[str, Any]]:
    blocks = []
    for item in get_classes_for_day(day):
        if item.get("all_day"):
            continue
        start = datetime.combine(day, datetime.strptime(item["start_time"], "%H:%M").time())
        end = datetime.combine(day, datetime.strptime(item["end_time"], "%H:%M").time())
        blocks.append(
            {
                "class_id": item["id"],
                "title": item["course"],
                "is_fixed_class": bool(item["is_fixed_class"]),
                "category": item.get("event_type", "class"),
                "priority": item.get("priority", "Medium"),
                "description": item.get("description", ""),
                "start_time": start.isoformat(timespec="minutes"),
                "end_time": end.isoformat(timespec="minutes"),
            }
        )
    return blocks


def replace_schedule_for_day(
    day: date,
    items: Iterable[dict[str, Any]],
    preserve_manual: bool = True,
) -> None:
    records = list(items)
    day_text = day.isoformat()
    with _connect() as connection:
        if day <= date.today():
            _snapshot_history_day(connection, day)
        if preserve_manual:
            connection.execute(
                """
                DELETE FROM schedules
                WHERE event_type='study' AND is_manual=0 AND substr(start_time,1,10)=?
                """,
                (day_text,),
            )
            manual_task_ids = {
                row["task_id"]
                for row in connection.execute(
                    """
                    SELECT task_id FROM schedules
                    WHERE event_type='study' AND is_manual=1
                      AND substr(start_time,1,10)=? AND task_id IS NOT NULL
                    """,
                    (day_text,),
                )
            }
            records = [
                item for item in records if item["task_id"] not in manual_task_ids
            ]
        else:
            connection.execute(
                "DELETE FROM schedules WHERE event_type='study' AND substr(start_time,1,10)=?",
                (day_text,),
            )
        connection.executemany(
            """
            INSERT INTO schedules
                (task_id, event_type, start_time, end_time, recurrence, target_date,
                 notified, is_manual)
            VALUES (?, 'study', ?, ?, 'once', ?, 0, ?)
            """,
            [
                (
                    item["task_id"],
                    item["start_time"],
                    item["end_time"],
                    datetime.fromisoformat(str(item["start_time"])).date().isoformat(),
                    int(bool(item.get("is_manual", False))),
                )
                for item in records
            ],
        )
