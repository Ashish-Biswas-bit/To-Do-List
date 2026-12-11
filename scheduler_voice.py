"""Occurrence-based reminders, looping alarms, desktop notifications, and speech."""

from __future__ import annotations

import asyncio
import logging
import math
import struct
import tempfile
import threading
import wave
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import database
from app_paths import resource_path
from ash_assistant import select_female_pyttsx3_voice
from time_utils import format_time_12h

LOGGER = logging.getLogger(__name__)
JOB_PREFIX = "planner-alarm:"
CHECKIN_JOB_PREFIX = "planner-checkin:"
LEAD_PREFIXES = {
    "class": "class",
    "assignment": "assignment",
    "exam": "exam",
    "study": "study",
    "project": "project",
    "personal": "personal",
}


class VoiceNotifier:
    def __init__(
        self,
        on_event: Callable[[dict[str, object]], None] | None = None,
        on_alarm: Callable[[dict[str, object], str], None] | None = None,
        interval_seconds: int = 30,
        on_checkin: Callable[[int, int], None] | None = None,
    ) -> None:
        self.on_event = on_event
        self.on_alarm = on_alarm
        self.on_checkin = on_checkin
        self.interval_seconds = interval_seconds
        self.scheduler: Any = None
        self.timezone = ZoneInfo("Asia/Dhaka")
        self._lock = threading.RLock()
        self._active_alarm: dict[str, Any] | None = None
        self._pending_alarms: list[dict[str, Any]] = []
        self._voice_stop = threading.Event()
        self._voice_channel: Any = None
        self._tts_engine: Any = None
        self._audio_initialized = False
        self._sync_job_ids: set[str] | None = None
        self._fallback_directory = tempfile.TemporaryDirectory(
            prefix="study-planner-alarm-"
        )
        self._fallback_alarm_path = Path(self._fallback_directory.name) / "alarm.wav"
        self._create_fallback_alarm()
        bundled_alarm = resource_path(Path("assets") / "alarm.wav")
        self._builtin_alarm_path = (
            bundled_alarm if bundled_alarm.is_file() else self._fallback_alarm_path
        )

    def start(self) -> None:
        if self.scheduler is not None and self.scheduler.running:
            return
        from apscheduler.schedulers.background import BackgroundScheduler

        self.scheduler = BackgroundScheduler(timezone=self.timezone, daemon=True)
        self.scheduler.start()
        if not self.reload_jobs():
            self.scheduler.shutdown(wait=False)
            self.scheduler = None
            raise RuntimeError("Planner reminder jobs could not be initialized.")

    def stop(self) -> None:
        self._stop_audio()
        if self.scheduler is not None:
            self.scheduler.shutdown(wait=False)
            self.scheduler = None
        self._fallback_directory.cleanup()

    def reload_jobs(self) -> bool:
        scheduler = self.scheduler
        if scheduler is None or not scheduler.running:
            return False
        self._sync_job_ids = set()
        try:
            now = datetime.now(self.timezone)
            settings = database.get_settings()
            for snoozed in database.get_snoozed_alarms():
                event = snoozed["event"]
                resume_at = self._local_datetime(str(snoozed["resume_at"]))
                if resume_at <= now:
                    resume_at = now + timedelta(seconds=1)
                self._add_job(
                    self._fire_alert,
                    "date",
                    run_date=resume_at,
                    args=[event],
                    id=self._job_id(event),
                    replace_existing=True,
                    misfire_grace_time=None,
                )

            for item in database.get_weekly_classes(enabled_only=True):
                if item.get("all_day"):
                    continue
                search_from = now
                category = self._class_category(item)
                lead_time = self._lead_time(category, settings)
                while True:
                    occurrence = self._next_class_occurrence(item, search_from)
                    if occurrence is None:
                        break
                    event = self._build_event(
                        event_key=f"class:{item['id']}",
                        title=str(item.get("course") or "Class"),
                        category=category,
                        start=occurrence,
                        event_type="class",
                        detail=str(item.get("teacher") or ""),
                    )
                    recurrence = database.normalize_recurrence(
                        item.get("recurrence")
                    )
                    if not item.get("event_date") and recurrence != "once":
                        if recurrence == "daily":
                            repeat_weekdays = list(range(7))
                        else:
                            repeat_weekdays = [
                                int(value)
                                for value in (
                                    item.get("weekdays") or str(item["weekday"])
                                ).split(",")
                                if value.strip()
                            ]
                        event["repeat_weekdays"] = repeat_weekdays
                    scheduled_at = self._schedule_event(event, lead_time, now)
                    if scheduled_at is not None:
                        break
                    search_from = occurrence + timedelta(seconds=1)

            for item in database.get_schedules():
                start = self._local_datetime(str(item["start_time"]))
                task_id = item.get("task_id")
                is_fixed_class = bool(item.get("class_is_fixed"))
                if (
                    task_id is not None
                    and not is_fixed_class
                    and str(item.get("task_status") or "").casefold()
                    in {"pending", "in progress"}
                ):
                    end = self._local_datetime(str(item["end_time"]))
                    if end > now:
                        self._add_job(
                            self._fire_task_checkin,
                            "date",
                            run_date=end,
                            args=[int(item["id"]), int(task_id)],
                            id=f"{CHECKIN_JOB_PREFIX}schedule:{item['id']}",
                            replace_existing=True,
                            misfire_grace_time=None,
                        )

                if start <= now:
                    continue
                category = str(
                    item.get("category")
                    or ("Class" if item.get("class_id") is not None else "Study")
                )
                event = self._build_event(
                    event_key=f"schedule:{item['id']}",
                    title=str(
                        item.get("title")
                        or item.get("class_course")
                        or "Scheduled block"
                    ),
                    category=category,
                    start=start,
                    event_type="class" if item.get("class_id") is not None else "study",
                    detail=str(item.get("teacher") or ""),
                )
                if task_id is not None:
                    event["task_id"] = int(task_id)
                lead_time = (
                    timedelta(0)
                    if task_id is not None and not is_fixed_class
                    else self._lead_time(category, settings)
                )
                self._schedule_event(event, lead_time, now)

            for task in database.get_tasks(include_done=False):
                deadline = task.get("deadline")
                if not deadline:
                    continue
                category = str(task.get("category") or "Personal")
                # Date-only deadlines use 9:00 AM Asia/Dhaka time.
                due = self._local_datetime(f"{deadline}T09:00")
                if due <= now:
                    continue
                event_key = f"task:{task['id']}"
                lead = self._task_lead_time(task, category, settings)
                due_event = self._build_event(
                    event_key=event_key,
                    title=str(task.get("title") or "Task deadline"),
                    category=category,
                    start=due,
                    event_type="deadline",
                    detail=str(task.get("course") or ""),
                )
                scheduled_at = self._schedule_event(due_event, lead, now)

                if category == "Assignment":
                    if scheduled_at != due:
                        morning = self._build_event(
                            event_key=f"assignment-morning:{task['id']}",
                            title=str(task.get("title") or "Assignment"),
                            category=category,
                            start=due,
                            event_type="deadline",
                            detail=str(task.get("course") or ""),
                        )
                        self._schedule_event(morning, timedelta(0), now)
                    evening = due.replace(hour=18)
                    if evening > now:
                        evening_event = self._build_event(
                            event_key=f"assignment-evening:{task['id']}",
                            title=str(task.get("title") or "Assignment"),
                            category=category,
                            start=evening,
                            event_type="deadline",
                            detail=str(task.get("course") or ""),
                        )
                        self._schedule_event(evening_event, timedelta(0), now)
            for job in scheduler.get_jobs():
                if (
                    job.id.startswith((JOB_PREFIX, CHECKIN_JOB_PREFIX))
                    and job.id not in self._sync_job_ids
                ):
                    scheduler.remove_job(job.id)
            return True
        except Exception:
            LOGGER.exception("Could not reload planner reminder jobs.")
            return False
        finally:
            self._sync_job_ids = None

    def _fire_task_checkin(self, schedule_id: int, task_id: int) -> None:
        schedule = database.get_schedule(schedule_id)
        if (
            schedule is None
            or int(schedule.get("task_id") or 0) != task_id
            or schedule.get("class_is_fixed")
            or str(schedule.get("task_status") or "").casefold()
            not in {"pending", "in progress"}
        ):
            return
        end_time = self._local_datetime(str(schedule["end_time"]))
        if end_time > datetime.now(self.timezone):
            return
        if self.on_checkin is not None:
            self.on_checkin(schedule_id, task_id)

    def check_reminders(self) -> None:
        """Compatibility entry point for older callers; rebuild jobs from SQLite."""
        self.reload_jobs()

    def stop_alarm(self) -> None:
        self._finish_active_alarm("acknowledged")

    def snooze_alarm(self, minutes: int = 5) -> None:
        if minutes < 1:
            raise ValueError("Snooze duration must be at least one minute.")
        with self._lock:
            active = self._active_alarm
            if active is None:
                return
            resume_at = datetime.now(self.timezone) + timedelta(minutes=minutes)
            self._clear_active_alarm_locked()
        try:
            database.set_alarm_state(
                str(active["event_key"]),
                str(active["occurrence_start"]),
                "snoozed",
                resume_at.isoformat(timespec="seconds"),
                active,
            )
            if self.scheduler is not None and self.scheduler.running:
                self._add_job(
                    self._fire_alert,
                    "date",
                    run_date=resume_at,
                    args=[active],
                    id=self._job_id(active),
                    replace_existing=True,
                    misfire_grace_time=None,
                )
        except Exception:
            self._activate_next_alarm()
            raise
        self._activate_next_alarm()

    def _finish_active_alarm(self, state: str) -> None:
        with self._lock:
            active = self._active_alarm
            if active is None:
                return
            self._clear_active_alarm_locked()
        try:
            database.set_alarm_state(
                str(active["event_key"]),
                str(active["occurrence_start"]),
                state,
            )
        except Exception:
            self._activate_next_alarm()
            raise
        self._activate_next_alarm()

    def _clear_active_alarm_locked(self) -> None:
        self._active_alarm = None
        self._voice_stop.set()
        self._stop_audio()

    def _activate_next_alarm(self) -> None:
        with self._lock:
            if self._active_alarm is not None or not self._pending_alarms:
                return
            event = self._pending_alarms.pop(0)
        self._activate_alarm(event)

    def _fire_alert(self, event: dict[str, Any]) -> None:
        state = database.get_alarm_state(
            str(event["event_key"]), str(event["occurrence_start"])
        )
        if state and state["state"] == "acknowledged":
            return
        try:
            self._schedule_next_class_occurrence(event)
        except Exception:
            LOGGER.exception("Could not schedule the next recurring class occurrence.")
        database.set_alarm_state(
            str(event["event_key"]), str(event["occurrence_start"]), "ringing"
        )
        with self._lock:
            if self._active_alarm is not None:
                self._pending_alarms.append(event)
                return
        self._activate_alarm(event)

    def _schedule_next_class_occurrence(self, event: dict[str, Any]) -> None:
        repeat_weekdays = event.get("repeat_weekdays")
        if not repeat_weekdays:
            return
        current_start = self._local_datetime(str(event["start_time"]))
        start_time = current_start.timetz().replace(tzinfo=None)
        next_start = next(
            (
                self._combine_local(
                    current_start.date() + timedelta(days=offset), start_time
                )
                for offset in range(1, 8)
                if (current_start.date() + timedelta(days=offset)).weekday()
                in repeat_weekdays
            ),
            None,
        )
        if next_start is None:
            return
        next_event = dict(event)
        next_event["occurrence_start"] = next_start.isoformat(timespec="minutes")
        next_event["start_time"] = next_start.isoformat(timespec="minutes")
        settings = database.get_settings()
        self._schedule_event(
            next_event,
            self._lead_time(str(event["category"]), settings),
            datetime.now(self.timezone),
        )

    def _activate_alarm(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._active_alarm = event
            self._voice_stop = threading.Event()
            voice_stop = self._voice_stop
        settings = database.get_settings()
        name = settings.get("display_name", "Ashish").strip()
        greeting = f"{name}, " if name else ""
        if event["event_type"] == "deadline":
            message = (
                f"{greeting}{event['title']} is due on "
                f"{datetime.fromisoformat(str(event['start_time'])).strftime('%b %d')} at "
                f"{self._display_time(str(event['start_time']))}"
            )
            notification_title = f"{event['category']} deadline"
        else:
            teacher = f" with {event['detail']}" if event.get("detail") else ""
            if event.get("task_id") is not None:
                message = (
                    f"আশীষ, এখন তোমার {event['title']} শুরু করার সময় হয়েছে।"
                )
                notification_title = "Task reminder"
            elif event["event_type"] == "class":
                message = (
                    f"{greeting}it is time to attend your {event['title']}{teacher}. "
                    f"It starts at {self._display_time(str(event['start_time']))}"
                )
            else:
                message = (
                    f"{greeting}it is time to work on {event['title']}. "
                    f"Your scheduled time starts at "
                    f"{self._display_time(str(event['start_time']))}"
                )
            notification_title = "Planner alarm"

        self._play_alarm_sound(settings.get("alarm_sound_path", ""))
        threading.Thread(
            target=self._send_notification,
            args=(notification_title, message),
            name="planner-desktop-notification",
            daemon=True,
        ).start()
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                LOGGER.exception("Planner reminder callback failed.")
        if self.on_alarm is not None:
            try:
                self.on_alarm(event, message)
            except Exception:
                LOGGER.exception("Alarm popup callback failed.")
        threading.Thread(
            target=self._speak_with_fallback,
            args=(message, voice_stop),
            name="planner-alarm-voice",
            daemon=True,
        ).start()

    def _schedule_event(
        self,
        event: dict[str, Any],
        lead_time: timedelta,
        now: datetime,
    ) -> datetime | None:
        start = self._local_datetime(str(event["start_time"]))
        occurrence = str(event["occurrence_start"])
        state = database.get_alarm_state(str(event["event_key"]), occurrence)
        if state and state["state"] == "acknowledged":
            return None
        if self._is_active(event):
            return None
        if state and state["state"] == "snoozed" and state.get("resume_at"):
            trigger = self._local_datetime(str(state["resume_at"]))
            if trigger <= now:
                trigger = now + timedelta(seconds=1)
        else:
            if start <= now:
                return None
            trigger = start - lead_time
            if trigger <= now:
                trigger = start
        if self.scheduler is None or not self.scheduler.running:
            return trigger
        self._add_job(
            self._fire_alert,
            "date",
            run_date=trigger,
            args=[event],
            id=self._job_id(event),
            replace_existing=True,
            misfire_grace_time=None,
        )
        return trigger

    def _add_job(self, *args: Any, **kwargs: Any) -> Any:
        if self.scheduler is None:
            raise RuntimeError("The reminder scheduler is not running.")
        job_id = str(kwargs["id"])
        existing = self.scheduler.get_job(job_id)
        if (
            existing is not None
            and existing.func == args[0]
            and existing.args == tuple(kwargs.get("args", ()))
            and existing.next_run_time == kwargs.get("run_date")
        ):
            if self._sync_job_ids is not None:
                self._sync_job_ids.add(job_id)
            return existing
        job = self.scheduler.add_job(*args, **kwargs)
        if self._sync_job_ids is not None:
            self._sync_job_ids.add(job_id)
        return job

    def _is_active(self, event: dict[str, Any]) -> bool:
        with self._lock:
            matching = lambda active: (
                active.get("event_key") == event.get("event_key")
                and active.get("occurrence_start") == event.get("occurrence_start")
            )
            if self._active_alarm is not None and matching(self._active_alarm):
                return True
            return any(matching(active) for active in self._pending_alarms)

    @staticmethod
    def _job_id(event: dict[str, Any]) -> str:
        occurrence_id = str(event["occurrence_start"]).replace(":", "-")
        return f"{JOB_PREFIX}{event['event_key']}:{occurrence_id}"

    def _build_event(
        self,
        event_key: str,
        title: str,
        category: str,
        start: datetime,
        event_type: str,
        detail: str = "",
    ) -> dict[str, Any]:
        start = start.astimezone(self.timezone)
        return {
            "event_key": event_key,
            "occurrence_start": start.isoformat(timespec="minutes"),
            "title": title,
            "category": category,
            "event_type": event_type,
            "detail": detail,
            "start_time": start.isoformat(timespec="minutes"),
        }

    def _next_class_occurrence(
        self, item: dict[str, Any], now: datetime
    ) -> datetime | None:
        recurrence = database.normalize_recurrence(item.get("recurrence"))
        if item.get("event_date") or recurrence == "once":
            event_date = item.get("event_date")
            if not event_date:
                return None
            candidates = [date.fromisoformat(str(event_date))]
        elif recurrence == "daily":
            candidates = [now.date() + timedelta(days=offset) for offset in range(8)]
        else:
            if recurrence == "custom_days":
                weekdays = {
                    int(value)
                    for value in (item.get("weekdays") or "").split(",")
                    if value.strip()
                }
            else:
                weekdays = {
                    int(value)
                    for value in (item.get("weekdays") or str(item["weekday"])).split(",")
                    if value.strip()
                }
            candidates = [
                now.date() + timedelta(days=offset)
                for offset in range(8)
                if (now.date() + timedelta(days=offset)).weekday() in weekdays
            ]
        start_time = datetime.strptime(str(item["start_time"]), "%H:%M").time()
        future = [
            self._combine_local(day, start_time)
            for day in candidates
            if self._combine_local(day, start_time) > now
        ]
        return min(future) if future else None

    def _lead_time(self, category: str, settings: dict[str, str]) -> timedelta:
        prefix = LEAD_PREFIXES[self._lead_group(category)]
        try:
            days = int(settings[f"{prefix}_lead_days"])
            hours = int(settings[f"{prefix}_lead_hours"])
            minutes = int(settings[f"{prefix}_lead_minutes"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid {category} alert lead-time setting.") from exc
        if min(days, hours, minutes) < 0:
            raise ValueError(f"{category} alert lead times cannot be negative.")
        return timedelta(days=days, hours=hours, minutes=minutes)

    def _task_lead_time(
        self, task: dict[str, Any], category: str, settings: dict[str, str]
    ) -> timedelta:
        if task.get("alert_days") is not None:
            days = int(task["alert_days"])
            if days < 0:
                raise ValueError("Task alert days cannot be negative.")
            return timedelta(days=days)
        return self._lead_time(category, settings)

    @staticmethod
    def _lead_group(category: str) -> str:
        normalized = category.strip().lower()
        if normalized in {"class", "class / academic"}:
            return "class"
        if normalized in {"assignment", "assignment / deadline"}:
            return "assignment"
        if normalized in ("exam", "exam / deadline", "class test (ct)"):
            return "exam"
        if normalized in {"study", "self-study", "study / reading"}:
            return "study"
        if normalized in {
            "project / work",
            "work / project",
            "project",
            "homework",
        }:
            return "project"
        return "personal"

    @staticmethod
    def _class_category(item: dict[str, Any]) -> str:
        event_type = str(item.get("event_type", "class"))
        return {
            "class": "Class / Academic",
            "study": "Study / Reading",
            "assignment": "Assignment / Deadline",
            "project": "Work / Project",
            "exam": "Assignment / Deadline",
            "entertainment": "Gaming / Entertainment",
            "outing": "Outing / Hangout",
            "fitness": "Fitness / Health",
            "personal": "Personal / Daily Habit",
        }.get(event_type, "Class / Academic")

    def _local_datetime(self, value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=self.timezone)
        return parsed.astimezone(self.timezone)

    def _combine_local(self, day: date, value: time) -> datetime:
        return datetime.combine(day, value).replace(tzinfo=self.timezone)

    @staticmethod
    def _display_time(value: str) -> str:
        return format_time_12h(value, pad_hour=False)

    def _send_notification(self, title: str, message: str) -> None:
        try:
            from plyer import notification

            notification.notify(
                title=title,
                message=message,
                app_name="Life & Routine Planner",
                timeout=12,
            )
        except Exception:
            LOGGER.exception("Desktop notification failed.")

    def _play_alarm_sound(self, chosen_path: str) -> None:
        try:
            import pygame

            if not pygame.mixer.get_init():
                pygame.mixer.init()
            self._audio_initialized = True
            alarm_path = Path(chosen_path).expanduser() if chosen_path else None
            if alarm_path is None or not alarm_path.is_file():
                if chosen_path:
                    LOGGER.warning("Alarm sound file is unavailable; using built-in alarm.")
                alarm_path = self._builtin_alarm_path
            try:
                pygame.mixer.music.load(str(alarm_path))
            except Exception:
                LOGGER.exception("Custom alarm sound could not be loaded; using fallback.")
                pygame.mixer.music.load(str(self._builtin_alarm_path))
            pygame.mixer.music.play(loops=-1)
        except Exception:
            LOGGER.exception("Could not start alarm sound.")

    def _stop_audio(self) -> None:
        if self._audio_initialized or self._voice_channel is not None:
            try:
                import pygame

                if pygame.mixer.get_init():
                    pygame.mixer.music.stop()
                if self._voice_channel is not None:
                    self._voice_channel.stop()
            except Exception:
                LOGGER.exception("Could not stop alarm audio.")
        with self._lock:
            engine = self._tts_engine
            self._tts_engine = None
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                LOGGER.exception("Could not stop offline voice playback.")

    def _speak_with_fallback(
        self, message: str, stop_event: threading.Event
    ) -> None:
        try:
            self._speak_edge(message, stop_event)
        except Exception:
            if stop_event.is_set():
                return
            LOGGER.info("Using offline voice for alarm.", exc_info=True)
            try:
                self._speak_offline(message, stop_event)
            except Exception:
                if not stop_event.is_set():
                    LOGGER.exception("Alarm speech failed.")

    def _speak_edge(self, message: str, stop_event: threading.Event) -> None:
        import edge_tts
        import pygame

        async def synthesize(path: str) -> None:
            voice = (
                "bn-BD-NabanitaNeural"
                if any("\u0980" <= character <= "\u09ff" for character in message)
                else "en-US-AriaNeural"
            )
            await edge_tts.Communicate(message, voice).save(path)

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as audio:
            path = Path(audio.name)
        try:
            asyncio.run(synthesize(str(path)))
            if stop_event.is_set():
                return
            if not pygame.mixer.get_init():
                pygame.mixer.init()
            pygame.mixer.set_num_channels(max(pygame.mixer.get_num_channels(), 2))
            channel = pygame.mixer.Channel(1)
            self._voice_channel = channel
            channel.play(pygame.mixer.Sound(str(path)))
            while channel.get_busy() and not stop_event.wait(0.1):
                pass
        finally:
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def _speak_offline(
        self, message: str, stop_event: threading.Event
    ) -> None:
        import pyttsx3

        if stop_event.is_set():
            return
        engine = pyttsx3.init()
        with self._lock:
            self._tts_engine = engine
        try:
            if not select_female_pyttsx3_voice(engine):
                LOGGER.warning(
                    "No recognized female offline speech voice is installed; "
                    "skipping alarm speech."
                )
                return
            if not stop_event.is_set():
                engine.say(message)
                engine.runAndWait()
        finally:
            engine.stop()
            with self._lock:
                if self._tts_engine is engine:
                    self._tts_engine = None

    def _create_fallback_alarm(self) -> None:
        sample_rate = 22050
        duration_seconds = 0.6
        frame_count = int(sample_rate * duration_seconds)
        with wave.open(str(self._fallback_alarm_path), "wb") as alarm_file:
            alarm_file.setnchannels(1)
            alarm_file.setsampwidth(2)
            alarm_file.setframerate(sample_rate)
            for index in range(frame_count):
                time_position = index / sample_rate
                envelope = 0.45 if time_position < 0.22 else 0.05
                frequency = 880 if time_position < 0.22 else 660
                sample = int(
                    32767
                    * envelope
                    * math.sin(2 * math.pi * frequency * time_position)
                )
                alarm_file.writeframesraw(struct.pack("<h", sample))
