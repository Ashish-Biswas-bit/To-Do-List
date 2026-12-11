"""Google Gemini and speech helpers for the Ash voice assistant."""

from __future__ import annotations

import asyncio
import calendar
import io
import json
import logging
import re
import struct
import sys
import tempfile
import threading
import time as time_module
import unicodedata
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

import database

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

LOGGER = logging.getLogger(__name__)
KEYRING_SERVICE = "StudyFlow Planner"
KEYRING_USERNAME = "gemini-api-key"
GROQ_STT_KEYRING_USERNAME = "groq-whisper-stt-key"
ELEVENLABS_KEYRING_USERNAME = "elevenlabs-api-key"
GROQ_TRANSCRIPT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_CHAT_MODEL = "llama-3.3-70b-versatile"
VOICE_TANISHAA = "bn-IN-TanishaaNeural"
VOICE_NABANITA = "bn-BD-NabanitaNeural"
VOICE_ELEVENLABS = "elevenlabs"
DEFAULT_ASSISTANT_VOICE = VOICE_NABANITA
DEFAULT_ELEVENLABS_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"
GOOGLE_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GOOGLE_GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
)
DEFAULT_GOOGLE_GEMINI_MODEL = "gemini-3.5-flash-lite"
ASSISTANT_VOICE_OPTIONS = {
    "Nabanita (Soft Bangladeshi Female)": VOICE_NABANITA,
    "Tanishaa (Warm & Expressive Bangla Female)": VOICE_TANISHAA,
    "ElevenLabs Ultra-Realistic Female (Optional API Key)": VOICE_ELEVENLABS,
}
ASSISTANT_VOICE_LABELS = {
    voice: label for label, voice in ASSISTANT_VOICE_OPTIONS.items()
}
TIMEZONE = ZoneInfo("Asia/Dhaka")
_SPEECH_LOCK = threading.Lock()
_SPEAK_REPLY_LOCK = threading.Lock()
_SPEECH_ENGINE: Any | None = None
_ASSISTANT_MUSIC_LOCK = threading.Lock()
_ASSISTANT_MUSIC_ACTIVE = False
_ASSISTANT_CHANNEL: Any | None = None
_MIC_SENSITIVITY_LOCK = threading.Lock()
_MIC_SENSITIVITY = 1.0
_VOICE_CAPTURE_LOCK = threading.Lock()
_VOICE_SPEECH_ACTIVE = threading.Event()
_VOICE_CAPTURE_BLOCKED_UNTIL = 0.0
_MICROPHONE_SESSION_LOCK = threading.Lock()
_WAKE_LISTENER_LOCK = threading.Lock()
_ACTIVE_WAKE_STREAM_LOCK = threading.Lock()
_ACTIVE_WAKE_STREAM: Any | None = None
_INVALID_TRANSCRIPT_PATTERN = re.compile(
    r"[\u0400-\u04ff\u0600-\u06ff\u4e00-\u9fff\u0900-\u097f]"
)
_WHISPER_NOISE_PHRASES = (
    "дякуємо",
    "thank you for watching",
    "subtitles",
    "mbc",
)
VOICE_MIN_ACTIVE_DURATION = 1.0
VOICE_DYNAMIC_ENERGY_ADJUSTMENT_DAMPING = 0.3
VOICE_DYNAMIC_ENERGY_RATIO = 2.0
MICROPHONE_MIN_ENERGY_THRESHOLD = 800
MICROPHONE_AMBIENT_ENERGY_MULTIPLIER = 2.5


def configure_microphone_sensitivity(value: float) -> None:
    if not 0.5 <= value <= 2.0:
        raise ValueError("Mic sensitivity must be between 0.5 and 2.0.")
    global _MIC_SENSITIVITY
    with _MIC_SENSITIVITY_LOCK:
        _MIC_SENSITIVITY = value


def _mic_energy_threshold() -> int:
    with _MIC_SENSITIVITY_LOCK:
        sensitivity = _MIC_SENSITIVITY
    return int(500 / sensitivity)


class GeminiUnavailableError(RuntimeError):
    """Raised when no configured Google Gemini model can answer."""


class GroqUnavailableError(RuntimeError):
    """Raised when the Groq chat fallback cannot return a usable response."""


def _keyring_module() -> Any:
    try:
        import keyring
    except ImportError as exc:
        raise RuntimeError(
            "Secure API-key storage is unavailable. Install the project requirements."
        ) from exc
    try:
        backend = keyring.get_keyring()
    except Exception as exc:
        raise RuntimeError("Could not access the system credential store.") from exc
    if getattr(backend, "priority", 0) <= 0:
        raise RuntimeError(
            "No secure system credential store is available for the AI API key."
        )
    return keyring


def get_gemini_api_key() -> str:
    try:
        settings = database.get_settings()
    except Exception as exc:
        raise RuntimeError("Could not read the Gemini API key from SQLite.") from exc
    if "gemini_api_key" in settings:
        return settings["gemini_api_key"].strip()
    try:
        value = _keyring_module().get_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except Exception as exc:
        LOGGER.warning(
            "Could not read the Gemini key from keyring; SQLite has no saved key: %s",
            exc,
        )
        return ""
    return (value or "").strip()


def save_gemini_api_key(value: str) -> None:
    normalized = value.strip()
    try:
        database.set_settings({"gemini_api_key": normalized})
    except Exception as exc:
        raise RuntimeError("Could not save the Gemini API key to SQLite.") from exc
    try:
        keyring = _keyring_module()
        if normalized:
            keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, normalized)
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
            except keyring.errors.PasswordDeleteError:
                pass
    except Exception as exc:
        LOGGER.warning(
            "Could not update the Gemini key in keyring; SQLite remains authoritative: %s",
            exc,
        )


def get_groq_stt_key() -> str:
    try:
        value = _keyring_module().get_password(
            KEYRING_SERVICE, GROQ_STT_KEYRING_USERNAME
        )
    except Exception as exc:
        raise RuntimeError("Could not read the Groq STT key from secure storage.") from exc
    return value or ""


def save_groq_stt_key(value: str) -> None:
    keyring = _keyring_module()
    try:
        if value.strip():
            keyring.set_password(
                KEYRING_SERVICE,
                GROQ_STT_KEYRING_USERNAME,
                value.strip(),
            )
        else:
            keyring.delete_password(KEYRING_SERVICE, GROQ_STT_KEYRING_USERNAME)
    except keyring.errors.PasswordDeleteError:
        return
    except Exception as exc:
        raise RuntimeError("Could not save the Groq STT key to secure storage.") from exc


def get_elevenlabs_api_key() -> str:
    try:
        value = _keyring_module().get_password(
            KEYRING_SERVICE, ELEVENLABS_KEYRING_USERNAME
        )
    except Exception as exc:
        raise RuntimeError(
            "Could not read the ElevenLabs key from secure storage."
        ) from exc
    return value or ""


def save_elevenlabs_api_key(value: str) -> None:
    keyring = _keyring_module()
    try:
        if value.strip():
            keyring.set_password(
                KEYRING_SERVICE,
                ELEVENLABS_KEYRING_USERNAME,
                value.strip(),
            )
        else:
            keyring.delete_password(
                KEYRING_SERVICE,
                ELEVENLABS_KEYRING_USERNAME,
            )
    except keyring.errors.PasswordDeleteError:
        return
    except Exception as exc:
        raise RuntimeError(
            "Could not save the ElevenLabs key to secure storage."
        ) from exc


def build_schedule_context(
    now: datetime | None = None,
    target_date: date | None = None,
) -> str:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    today = local_now.date()
    last_context_day = today + timedelta(days=6)
    calendar_day_lines = []
    for offset in range(7):
        mapped_day = today + timedelta(days=offset)
        label = (
            "Today"
            if offset == 0
            else "Tomorrow"
            if offset == 1
            else mapped_day.strftime("%A")
        )
        calendar_day_lines.append(
            f"{label}: {mapped_day:%A, %B} {mapped_day.day}, {mapped_day:%Y}"
        )
    calendar_day_mapping = " | ".join(calendar_day_lines)
    weekday_order = (5, 6, 0, 1, 2, 3, 4)
    weekday_names = (
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
    )
    routine: dict[int, list[dict[str, Any]]] = {
        weekday: [] for weekday in weekday_order
    }
    dated_classes: list[dict[str, Any]] = []
    for item in database.get_weekly_classes():
        if item.get("event_date"):
            dated_classes.append(item)
            continue
        weekdays = item.get("weekdays") or str(item["weekday"])
        for value in weekdays.split(","):
            if value:
                weekday = int(value)
                if weekday in routine:
                    routine[weekday].append(item)

    def format_class(item: dict[str, Any]) -> str:
        time_range = (
            "All day"
            if item.get("all_day")
            else f"{item['start_time']}–{item['end_time']}"
        )
        details = [f"{time_range}: {item['course']}"]
        if item.get("teacher"):
            details.append(f"teacher {item['teacher']}")
        if item.get("location"):
            details.append(f"location {item['location']}")
        details.append("Fixed" if item.get("is_fixed_class") else "Custom")
        return " | ".join(details)

    def calculate_free_slots(
        intervals: list[tuple[str, str]],
        not_before: time | None = None,
    ) -> str:
        day_start = time(0, 0)
        day_end = time(23, 59)
        cursor = max(day_start, not_before or day_start)
        if cursor >= day_end:
            return "No remaining free time today."
        if not intervals:
            return "No classes or study blocks are scheduled today."
        free_slots: list[str] = []
        parsed_intervals: list[tuple[time, time]] = []
        for start, end in intervals:
            busy_start = datetime.strptime(start, "%H:%M").time()
            busy_end = datetime.strptime(end, "%H:%M").time()
            if busy_end < busy_start:
                busy_end = day_end
            parsed_intervals.append((busy_start, busy_end))
        parsed_intervals.sort()
        for busy_start, busy_end in parsed_intervals:
            busy_start = max(day_start, busy_start)
            busy_end = min(day_end, busy_end)
            if busy_start > cursor:
                free_slots.append(f"{cursor:%H:%M}–{busy_start:%H:%M}")
            cursor = max(cursor, busy_end)
        if cursor < day_end:
            free_slots.append(f"{cursor:%H:%M}–{day_end:%H:%M}")
        return ", ".join(free_slots) or "No clear free slot."

    routine_lines: list[str] = []
    free_slot_lines: list[str] = []
    for weekday in weekday_order:
        items = sorted(routine[weekday], key=lambda item: item["start_time"])
        routine_lines.append(
            f"{weekday_names[weekday]}:\n"
            + (
                "\n".join(f"  {format_class(item)}" for item in items)
                if items
                else "  No routine entries."
            )
        )
        intervals = [
            (
                ("00:00", "23:59")
                if item.get("all_day")
                else (item["start_time"], item["end_time"])
            )
            for item in items
        ]
        free_slot_lines.append(
            f"{weekday_names[weekday]}: {calculate_free_slots(intervals)}"
        )

    all_tasks = database.get_tasks(include_done=True)
    active_tasks = [
        task
        for task in all_tasks
        if str(task.get("status") or "").casefold()
        not in {"done", "completed", "incomplete"}
    ]
    completed_today = sorted(
        (
            task
            for task in all_tasks
            if task.get("status") == "Done"
            and str(task.get("completed_at") or "").startswith(today.isoformat())
        ),
        key=lambda task: str(task.get("completed_at") or ""),
        reverse=True,
    )[:5]
    task_by_id = {int(task["id"]): task for task in active_tasks}
    tasks = [
        task
        for task in active_tasks
        if str(task.get("category") or "").casefold() in {"assignment", "exam"}
        or (
            task.get("deadline")
            and date.fromisoformat(task["deadline"]) <= last_context_day
        )
    ][:20]
    deadline_urgency: dict[str, list[str]] = {
        "Overdue": [],
        "Due today": [],
        "Due within three days": [],
        "Due later": [],
        "No due date": [],
    }

    def task_urgency(task: dict[str, Any]) -> str:
        deadline = task.get("deadline")
        if not deadline:
            return "No due date"
        due_date = date.fromisoformat(deadline)
        if due_date < today:
            return f"Overdue by {(today - due_date).days} day(s)"
        if due_date == today:
            return "Due today"
        if due_date <= today + timedelta(days=3):
            return f"Due in {(due_date - today).days} day(s)"
        return "Due later"

    task_lines = [
        " | ".join(
            part
            for part in (
                task["title"],
                f"category {task['category']}",
                f"due {task.get('deadline') or 'no due date'}",
                f"priority {task['priority']}",
                f"status {task['status']}",
                f"urgency {task_urgency(task)}",
                f"course {task['course']}" if task.get("course") else "",
                f"teacher {task['teacher']}" if task.get("teacher") else "",
            )
            if part
        )
        for task in tasks
    ]
    task_lines = [line for line in task_lines if line]
    for task in tasks:
        urgency = task_urgency(task)
        if urgency.startswith("Overdue"):
            group = "Overdue"
        elif urgency == "Due today":
            group = "Due today"
        elif urgency.startswith("Due in"):
            group = "Due within three days"
        elif urgency == "Due later":
            group = "Due later"
        else:
            group = "No due date"
        deadline_urgency[group].append(
            f"{task['title']} ({task.get('deadline') or 'no due date'}, "
            f"{task['priority']} priority)"
        )
    deadline_urgency_lines = "\n".join(
        f"{label}: {', '.join(entries) or 'None.'}"
        for label, entries in deadline_urgency.items()
    )

    schedule_lines: list[tuple[date, str]] = []
    daily_busy: dict[date, list[tuple[str, str]]] = {
        today + timedelta(days=offset): [] for offset in range(7)
    }
    for day in daily_busy:
        for item in database.get_classes_for_day(day):
            daily_busy[day].append(
                (
                    ("00:00", "23:59")
                    if item.get("all_day")
                    else (item["start_time"], item["end_time"])
                )
            )
    for item in database.get_schedules():
        if item.get("class_id") is not None:
            continue
        start = datetime.fromisoformat(item["start_time"])
        end = datetime.fromisoformat(item["end_time"])
        if start.date() < today or start.date() > last_context_day:
            continue
        if start.date() in daily_busy:
            daily_busy[start.date()].append(
                (start.strftime("%H:%M"), end.strftime("%H:%M"))
            )
        task = task_by_id.get(int(item["task_id"])) if item.get("task_id") else None
        title = item.get("title") or item["event_type"].replace("_", " ").title()
        details = [
            f"{start:%A, %B} {start.day}: {start:%H:%M}–{end:%H:%M}",
            title,
            f"type {item['event_type']}",
        ]
        if task is not None:
            details.extend(
                (
                    f"due {task.get('deadline') or 'no due date'}",
                    f"priority {task['priority']}",
                    f"status {task['status']}",
                )
            )
            if task.get("course"):
                details.append(f"course {task['course']}")
            if task.get("teacher"):
                details.append(f"teacher {task['teacher']}")
        details.append("Custom time" if item.get("is_manual") else "Scheduled")
        schedule_lines.append((start.date(), " | ".join(details)))
    for item in dated_classes:
        event_day = date.fromisoformat(item["event_date"])
        if today <= event_day <= last_context_day:
            schedule_lines.append(
                (
                    event_day,
                    f"{event_day:%A, %B} {event_day.day}: {format_class(item)}",
                )
            )
    schedule_lines.sort()

    daily_free_lines = []
    for day, intervals in daily_busy.items():
        not_before = (
            local_now.replace(tzinfo=None).time()
            if day == today
            else None
        )
        daily_free_lines.append(
            f"{day:%A, %B} {day.day}: "
            f"{calculate_free_slots(intervals, not_before)}"
        )
    completed_today_lines = [
        f"{task['title']} ({task['category']})"
        for task in completed_today
    ]

    context = (
        f"Current local date: {local_now:%A, %B} {today.day}, {today:%Y}\n"
        f"Current local time: {local_now:%I:%M:%S %p} Asia/Dhaka\n"
        f"Exact calendar mapping for the next 7 dates "
        f"(authoritative; do not infer weekdays):\n"
        f"{calendar_day_mapping}\n"
        f"Weekly routine (Saturday through Friday):\n"
        f"{chr(10).join(routine_lines)}\n"
        f"Potential free slots from the weekly class routine "
        f"(one-off events and breaks not deducted):\n"
        f"{chr(10).join(free_slot_lines)}\n"
        f"Potential free slots by date (excluding scheduled classes and study blocks):\n"
        f"{chr(10).join(daily_free_lines)}\n"
        f"Active / pending tasks, assignments, and exams:\n"
        f"{chr(10).join(task_lines) or 'None.'}\n"
        f"Deadline urgency:\n"
        f"{deadline_urgency_lines}\n"
        f"Tasks completed today:\n"
        f"{chr(10).join(completed_today_lines) or 'None.'}\n"
        f"Upcoming study blocks and dated events in the next 7 days:\n"
        f"{chr(10).join(line for _, line in schedule_lines) or 'None.'}\n"
        f"Complete searchable SQLite records (all dates and statuses):\n"
        f"{_all_database_records_context()}"
    )
    if target_date is None:
        return context
    return f"{_build_target_date_context(target_date)}\n\n{context}"


def _build_target_date_context(target_day: date) -> str:
    date_label = f"{target_day:%A, %B} {target_day.day}, {target_day:%Y}"
    lines = [
        f"REQUESTED TARGET DATE: {date_label} ({target_day.isoformat()})",
        f"Exact database records for {target_day.isoformat()} only:",
    ]
    history_items = database.get_daily_history(target_day)
    history_class_ids = {
        str(item["class_id"])
        for item in history_items
        if item.get("class_id") is not None
    }
    history_class_signatures = {
        (
            str(item.get("course") or item.get("title") or "").casefold(),
            str(item.get("start_time") or ""),
            str(item.get("end_time") or ""),
        )
        for item in history_items
        if item.get("class_id") is not None
    }
    for class_item in database.get_classes_for_day(target_day):
        class_id = class_item.get("id")
        signature = (
            str(class_item.get("course") or "").casefold(),
            str(class_item.get("start_time") or ""),
            str(class_item.get("end_time") or ""),
        )
        if (
            (class_id is not None and str(class_id) in history_class_ids)
            or signature in history_class_signatures
        ):
            continue
        history_items.append(
            {
                "class_id": class_id,
                "start_time": class_item.get("start_time"),
                "end_time": class_item.get("end_time"),
                "title": class_item.get("course"),
                "category": class_item.get("event_type") or "class",
                "status": "pending",
                "course": class_item.get("course"),
                "teacher": class_item.get("teacher"),
                "location": class_item.get("location"),
                "is_fixed_class": class_item.get("is_fixed_class"),
            }
        )
        if class_id is not None:
            history_class_ids.add(str(class_id))
        history_class_signatures.add(signature)
    for item in history_items:
        if item.get("start_time") and item.get("end_time"):
            start = str(item["start_time"])
            end = str(item["end_time"])
            time_label = (
                f"{start[11:16] if 'T' in start else start}–"
                f"{end[11:16] if 'T' in end else end}"
            )
        else:
            time_label = "Deadline / flexible time"
        details = [
            f"{item.get('category', 'Task')}: {time_label}",
            str(item.get("title") or "Untitled item"),
            f"status {item.get('status', 'pending')}",
        ]
        if item.get("course"):
            details.append(f"course {item['course']}")
        if item.get("priority"):
            details.append(f"priority {item['priority']}")
        if item.get("teacher"):
            details.append(f"teacher {item['teacher']}")
        if item.get("location"):
            details.append(f"location {item['location']}")
        if item.get("is_fixed_class"):
            details.append("Fixed class")
        lines.append(" | ".join(details))

    if len(lines) == 2:
        lines.append("No classes, scheduled tasks, or assignments are recorded.")
    return "\n".join(lines)


def _all_database_records_context() -> str:
    return json.dumps(
        {
            "tasks": database.get_tasks(include_done=True),
            "task_history": database.get_all_task_history(),
            "weekly_classes": database.get_weekly_classes(enabled_only=False),
            "dated_schedules": database.get_schedules(include_done=True),
        },
        ensure_ascii=False,
        default=str,
        separators=(",", ":"),
    )


def get_google_gemini_model_chain(selected_model: str) -> list[str]:
    selected_model = selected_model.strip().removeprefix("models/")
    if selected_model not in GOOGLE_GEMINI_MODELS:
        selected_model = DEFAULT_GOOGLE_GEMINI_MODEL
    return list(
        dict.fromkeys(
            (
                selected_model.strip() or DEFAULT_GOOGLE_GEMINI_MODEL,
                *GOOGLE_GEMINI_MODELS,
            )
        )
    )


def google_gemini_generate_content_url(model: str) -> str:
    model_name = model.strip().removeprefix("models/")
    if not model_name:
        raise ValueError("Google Gemini model name cannot be empty.")
    return (
        f"{GOOGLE_GEMINI_BASE_URL}/models/"
        f"{quote(model_name, safe='.-')}:generateContent"
    )


def _google_gemini_error_detail(response: Any, model: str) -> str:
    status_code = getattr(response, "status_code", "unknown")
    reason = str(getattr(response, "reason", "") or "").strip()
    message = ""
    error_status = ""
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "").strip()
            error_status = str(error.get("status") or "").strip()
    if not message:
        body = getattr(response, "text", "")
        message = body.strip() if isinstance(body, str) else ""
    lowered_message = message.casefold()
    if status_code == 400 and "api key" in lowered_message:
        error_status = "API_KEY_INVALID"
    elif status_code == 403:
        error_status = "PERMISSION_DENIED"
    elif status_code == 429 and any(
        word in lowered_message for word in ("quota", "rate", "exceed")
    ):
        error_status = "QUOTA_EXCEEDED"
    detail = f"HTTP {status_code}"
    if error_status:
        detail += f" {error_status}"
    elif reason:
        detail += f" {reason}"
    detail += f" from {model}"
    if message:
        detail += f": {message}"
    return detail


def _redact_api_key(message: str, api_key: str) -> str:
    return message.replace(api_key, "[REDACTED]") if api_key else message


def test_google_gemini_api_key(api_key: str, model: str) -> tuple[bool, str]:
    normalized_key = api_key.strip()
    model_name = model.strip().removeprefix("models/")
    if not normalized_key:
        return False, "Enter a Gemini API key."
    if model_name not in GOOGLE_GEMINI_MODELS:
        return False, f"Unsupported Gemini model: {model_name or '(empty)'}"
    try:
        response = requests.post(
            google_gemini_generate_content_url(model_name),
            params={"key": normalized_key},
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": normalized_key,
            },
            json={
                "contents": [{"role": "user", "parts": [{"text": "Hi"}]}],
                "generationConfig": {"maxOutputTokens": 1},
            },
            timeout=(6, 25),
        )
    except requests.RequestException as exc:
        detail = _redact_api_key(str(exc), normalized_key)
        return False, f"Gemini connection failed ({type(exc).__name__}): {detail}"
    if response.status_code >= 400:
        return False, _google_gemini_error_detail(response, model_name)
    return True, f"✓ Connected to {model_name}"


def extract_google_gemini_text(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        return ""
    content = candidate.get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return "\n".join(
        part["text"].strip()
        for part in parts
        if isinstance(part, dict)
        and isinstance(part.get("text"), str)
        and part["text"].strip()
    )


def _extract_first_json_object(response: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    for start, character in enumerate(response):
        if character != "{":
            continue
        try:
            payload, _ = decoder.raw_decode(response, start)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    raise ValueError("The response did not contain a valid JSON object.")


def clean_bangla_response(text: str) -> str:
    cleaned = re.sub(r"\*\*|__|[*#`]", " ", text)
    has_bangla = re.search(r"[\u0980-\u09ff]", cleaned) is not None
    cleaned = re.sub(r"बीच\s+में", "মাঝখানে", cleaned)
    cleaned = re.sub(r"[\u0900-\u0963\u0965-\u097f]+", " ", cleaned)
    cleaned = re.sub(r"(?<![০-৯0-9])০([১-৯])(?![০-৯0-9])", r"\1", cleaned)
    cleaned = re.sub(
        r"(?<![\u0980-\u09ff])মাম(?=(?:ের|কে|রা|দের)?(?:\s|[,.!?।]|$))",
        "ম্যাম",
        cleaned,
    )
    if has_bangla:
        cleaned = re.sub(
            r"\bpersonal\s+study\s+mentor\b",
            "পার্সোনাল স্টাডি অ্যাসিস্ট্যান্ট",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            r"\bfour\s+scheduled(?:\s+class(?:es)?)?\b",
            "চারটি ক্লাস আছে",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\bscheduled\b", "নির্ধারিত", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\btaken\b", "নেওয়া হয়েছে", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bclasses\b", "ক্লাস", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"\bMa(?:['’]am|am)\b",
            "ম্যাম",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\bSir\b", "স্যার", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bAI\b", "এ আই", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"রুটিনে\s+চারটি\s+ক্লাস\s+আছে",
            "মোট চারটি ক্লাস আছে",
            cleaned,
        )
        lines: list[str] = []
        list_item = re.compile(r"^(?:[-*•]|\d+[.)]|[০-৯]+[.)])\s+")
        list_item_count = 0
        for line in cleaned.splitlines():
            line = line.strip()
            match = list_item.match(line)
            if match:
                line = line[match.end() :].strip()
                if line and not re.match(r"^(প্রথমে|এরপর|তারপর)\b", line):
                    connector = "প্রথমে, " if list_item_count == 0 else "এরপর, "
                    line = connector + line
                list_item_count += 1
            if line:
                lines.append(line)
        cleaned = "\n".join(lines)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\s+([,।!?])", r"\1", cleaned)
    return cleaned.strip()


def _ask_google_gemini(
    question: str,
    api_key: str,
    model: str,
    system_prompt: str,
    structured_output: bool = False,
) -> str:
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key.strip(),
    }

    last_issue = "No model returned a response."
    model_names = get_google_gemini_model_chain(model)
    if structured_output:
        model_names = model_names[:1]
    for model_name in model_names:
        request_payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": question.strip()}],
                }
            ],
            "generationConfig": {
                "temperature": 0.1 if structured_output else 0.6,
                "maxOutputTokens": 450,
                **(
                    {"responseMimeType": "application/json"}
                    if structured_output
                    else {}
                ),
            },
        }
        try:
            response = requests.post(
                google_gemini_generate_content_url(model_name),
                params={"key": api_key.strip()},
                headers=headers,
                json=request_payload,
                timeout=(2, 4) if structured_output else (4, 8),
            )
            response_body = getattr(response, "text", "")
            if response.status_code == 400 and "INVALID_ARGUMENT" in str(
                response_body
            ).upper() and not structured_output:
                retry_generation_config: dict[str, Any] = {
                    "temperature": 0.1 if structured_output else 0.6,
                    "maxOutputTokens": 450,
                }
                if structured_output:
                    retry_generation_config["responseMimeType"] = "application/json"
                retry_payload = {
                    **request_payload,
                    "generationConfig": retry_generation_config,
                }
                LOGGER.info(
                    "Gemini model %s returned INVALID_ARGUMENT; retrying with "
                    "minimal generation settings.",
                    model_name,
                )
                response = requests.post(
                    google_gemini_generate_content_url(model_name),
                    params={"key": api_key.strip()},
                    headers=headers,
                    json=retry_payload,
                    timeout=(2, 4) if structured_output else (4, 8),
                )
        except requests.RequestException as exc:
            last_issue = (
                f"{type(exc).__name__}: "
                f"{_redact_api_key(str(exc), api_key.strip())}"
            )
            LOGGER.warning("Google Gemini request failed: %s", last_issue)
            break

        if response.status_code >= 400:
            last_issue = _google_gemini_error_detail(response, model_name)
            LOGGER.warning("Google Gemini model fallback: %s", last_issue)
            if response.status_code in {401, 403, 408, 429, 500, 502, 503, 504}:
                break
            continue

        try:
            reply_text = extract_google_gemini_text(response.json())
        except (TypeError, ValueError):
            reply_text = ""
        if reply_text:
            LOGGER.info("Google Gemini answered using model %s", model_name)
            return (
                reply_text.strip()
                if structured_output
                else clean_bangla_response(reply_text)
            )
        last_issue = f"{model_name} returned an empty response."
        LOGGER.warning("Google Gemini model fallback: %s", last_issue)
    raise GeminiUnavailableError(
        f"No Google Gemini model could answer. Last result: {last_issue}"
    )


def ask_groq_chat(
    question: str,
    api_key: str,
    system_prompt: str,
    structured_output: bool = False,
) -> str:
    if not api_key.strip():
        raise GroqUnavailableError("Groq API key is not configured.")
    request_payload: dict[str, Any] = {
        "model": GROQ_CHAT_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": question.strip()},
        ],
        "temperature": 0.1 if structured_output else 0.6,
        "max_tokens": 450,
    }
    if structured_output:
        request_payload["response_format"] = {"type": "json_object"}
    response = requests.post(
        GROQ_CHAT_COMPLETIONS_URL,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
        },
        json=request_payload,
        timeout=(2, 4) if structured_output else (4, 10),
    )
    if response.status_code >= 400:
        raise GroqUnavailableError(
            f"Groq returned HTTP {response.status_code}."
        )
    try:
        payload = response.json()
    except (TypeError, ValueError) as exc:
        raise GroqUnavailableError("Groq returned invalid JSON.") from exc
    try:
        choices = payload["choices"]
        reply = choices[0]["message"]["content"]
    except (IndexError, KeyError, TypeError) as exc:
        raise GroqUnavailableError("Groq returned no chat response.") from exc
    if not isinstance(reply, str) or not reply.strip():
        raise GroqUnavailableError("Groq returned an empty chat response.")
    reply = reply.strip()
    if structured_output:
        try:
            payload = _extract_first_json_object(reply)
        except ValueError as exc:
            raise GroqUnavailableError("Groq returned invalid structured output.") from exc
        return json.dumps(payload, ensure_ascii=False)
    return clean_bangla_response(reply)


def ask_gemini(
    question: str,
    api_key: str,
    model: str,
    context: str | None = None,
    target_date: date | None = None,
    now: datetime | None = None,
    structured_output: bool = False,
) -> str:
    model = model.strip() or DEFAULT_GOOGLE_GEMINI_MODEL
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    target_day = target_date or extract_target_date(question, local_now)
    if not structured_output:
        casual_response = _casual_greeting_response(question)
        if casual_response:
            return casual_response
    if target_day is None:
        date_focus = (
            "DATE SCOPE: No single target date was detected. Follow the "
            "timeframe the user asks about; do not substitute today for another date."
        )
        prompt_context = (
            context
            if context is not None
            else build_schedule_context(local_now)
        )
    else:
        if context is None:
            full_context = build_schedule_context(local_now, target_day)
            date_focus, separator, prompt_context = full_context.partition("\n\n")
            if not separator:
                date_focus = _build_target_date_context(target_day)
                prompt_context = full_context
        else:
            date_focus = _build_target_date_context(target_day)
            prompt_context = context
    system_prompt = (
        f"{date_focus}\n\n"
        "CRITICAL DATE RULE: Pay strict attention to the exact date or weekday "
        "requested. If a target date is shown above, answer ONLY for that date, "
        "never substitute today. Start the first sentence by confirming its "
        "weekday and date in Bangla. Only mention classes and tasks that exist "
        "in the database for that exact date; never invent classes or free hours. "
        "Start the first sentence by confirming the target weekday and date in "
        "the user's response language. When no single target date is shown, answer "
        "the timeframe the user asks about and do not assume today. Spell the "
        "user's name as 'আশীষ' or omit it.\n"
        "You are Ash, an intelligent, warm personal study mentor. Use the supplied "
        "Asia/Dhaka date, exact local time, completed and upcoming tasks, deadlines, "
        "study gaps, schedule, and exact seven-day calendar mapping as the source of "
        "truth; never guess a weekday or date, and do not invent events. "
        "Never read the schedule line-by-line like a timetable sheet. Describe each "
        "event naturally according to its category and title; do not repeat generic "
        "phrases such as 'সিডিউলে পড়ার সময় আছে' for every item. Calculate any remaining "
        "free time from the actual latest scheduled end time; never assume a fixed "
        "08:00 AM–10:00 PM day. Analyze the day's workload, group events naturally, "
        "skip or briefly summarize finished events if it is late, and highlight useful "
        "free gaps or urgent assignments. "
        "Detect the user's language and intent. If the user speaks in Bangla or Banglish "
        "(for example, 'ajke amr class ache?', 'kal ki ki routine?', or "
        "'amar assignment kobe?'), you MUST write 100% in pure, natural Bangladeshi "
        "Bangla using ONLY Bengali script (বাংলা লিপি). Never output Hindi or Devanagari "
        "words such as 'बीच में', or raw English words such as 'scheduled', 'dedicado', "
        "'slot', or 'pending'; use natural Bangla equivalents such as "
        "'নির্ধারিত ছিল', 'সময়', and 'বাকি আছে'. Transliterate course names and acronyms "
        "into Bangla script, such as মেশিন লার্নিং, কম্পাইলার ডিজাইন, and এআই. Use the "
        "seven-day calendar mapping for every date reference, carefully resolve whether "
        "the user means today, tomorrow, or next Thursday, and write weekday names in "
        "Bangla rather than English: Monday is সোমবার, Tuesday মঙ্গলবার, Wednesday বুধবার, "
        "Thursday বৃহস্পতিবার, Friday শুক্রবার, Saturday শনিবার, and Sunday রবিবার. "
        "If the user speaks purely in English, reply in English. "
        "Never write 24-hour times, colons, hyphens, or dashes. Express time ranges in "
        "natural 12-hour spoken Bangla, such as 'বিকেল ৪টা থেকে ৪টা ৩০ মিনিট' or "
        "'সকাল ৯টা ৩০ মিনিট থেকে দুপুর ১২টা ১০ মিনিট'; for a single time, say "
        "'সকাল ১০টা ২০ মিনিটে'. Never add leading zeros to dates or numbers; write "
        "'২ ডিসেম্বর' and '৫ মিনিট', never '০২ ডিসেম্বর' or '০৫ মিনিট'. Write Maam as "
        "'ম্যাম' and Sir as 'স্যার'. Explain routines like a warm, helpful friend speaking "
        "natural Dhaka or Khulna Bangla, using connectors such as 'মাঝখানে', 'প্রথমে', "
        "'এরপর', and 'বিকেলে'. Do not repeat a teacher's title mechanically after every "
        "class; weave teacher and course names naturally into the explanation. Avoid dry "
        "list reading. Use natural 12-hour wording in English replies too. "
        "Do not mention irrelevant background scanner or calculation "
        "windows. For casual greetings, answer warmly in only one or two friendly "
        "sentences and do not list the schedule unless asked. For other Bangla "
        "replies, write 4 to 5 short, rhythmic sentences, each "
        "about 8 to 14 words, with natural commas and Bangla dari. Never end a Bangla "
        "sentence with broken English fragments such as 'taken', 'personal study "
        "mentor', or 'four scheduled'; express the thought naturally in Bangla. Be "
        "warm and emotionally caring, like a helpful friend: for example, "
        "'হ্যালো আশীষ! আগামীকাল বুধবার, ২ ডিসেম্বর তোমার দিনটা বেশ ব্যস্ত কাটবে।' "
        "and 'চিন্তা করো না, ক্লাসের মাঝখানে তোমার জন্য কিছু সুন্দর ফ্রি সময়ও আছে।' "
        "Use the correct Bangla spelling ফাঁকা in every reply. "
        "End with one practical suggestion. English replies may be natural English. "
        "When asked a specific factual question about whether a task is saved, "
        "or about the status of a task on a date, answer that exact question first "
        "from the complete database records below. Never replace a specific lookup "
        "with a generic schedule summary. Use plain text without markdown.\n\n"
        f"Schedule context:\n{prompt_context}"
    )
    if structured_output:
        system_prompt = (
            f"{date_focus}\n"
            f"Current local date and time: {local_now.isoformat()} Asia/Dhaka.\n"
            "First distinguish a factual database question from a command. For "
            "questions about saved records, dates, or completion history, choose "
            "QUERY_SCHEDULE and answer the exact question from all supplied task, "
            "schedule, and history rows. A question such as 'which tasks were not "
            "completed yesterday?' is never a completion command. "
            "Action verbs take precedence over schedule nouns: if the user "
            "imperatively asks to add, create, edit, change, cancel, delete, or "
            "complete something, classify that mutation even when the utterance "
            "also contains words like class, schedule, or routine. "
            "Classify the user's Bangla, Banglish, or English utterance into "
            "exactly one action: ADD_SCHEDULE, EDIT_SCHEDULE, CANCEL_SCHEDULE, "
            "MARK_COMPLETE, or QUERY_SCHEDULE. Completion has highest priority: "
            "only when the user explicitly commands Ash to mark a named task "
            "complete; completion words inside factual questions do not qualify. "
            "Never turn a completion statement into QUERY_SCHEDULE. Match the "
            "target pending task using its title and any mentioned date/time. "
            "Use only the supplied database inventory; never "
            "invent an existing item or its identifier. Resolve relative dates "
            "against the supplied Asia/Dhaka time. Dates must be YYYY-MM-DD and "
            "times must be 24-hour HH:MM. ADD_SCHEDULE requires title, category "
            "(Class / Academic, Study / Reading, Work / Project, "
            "Assignment / Deadline, Gaming / Entertainment, Outing / Hangout, "
            "Fitness / Health, or Personal / Daily Habit), date, "
            "start_time, end_time, priority (High, Medium, or Low), and recurrence. "
            "Use recurrence='weekly' for প্রতি সপ্তাহে/প্রতি শুক্রবার/every week/"
            "every Friday, recurrence='daily' only for an explicit daily request, "
            "and recurrence='once' for a single date or when recurrence is not "
            "mentioned. If the "
            "end time is omitted, set it to one hour after the start. EDIT_SCHEDULE "
            "requires target_title and target_date and may set new_title, new_date, "
            "new_start_time, or new_end_time. CANCEL_SCHEDULE requires "
            "target_title and target_date. Set confirmed_fixed true only when the "
            "user explicitly says they confirm changing or cancelling that fixed "
            "class; otherwise false. QUERY_SCHEDULE includes a short natural "
            "response in the user's language in the response field. Describe "
            "events naturally by category and title; never repeat a generic "
            "schedule-reading phrase after each item. Use the actual free-time "
            "intervals supplied for the full calendar day, especially the gap "
            "after the latest event; do not assume fixed working hours. Return one "
            "JSON object only, without markdown or extra text. Schemas: "
            '{"action":"ADD_SCHEDULE","title":"...","category":"Study",'
            '"date":"YYYY-MM-DD","start_time":"HH:MM","end_time":"HH:MM",'
            '"recurrence":"once",'
            '"priority":"Medium"}; '
            '{"action":"EDIT_SCHEDULE","target_title":"...","target_date":"YYYY-MM-DD",'
            '"new_title":null,"new_date":null,"new_start_time":null,'
            '"new_end_time":null,"confirmed_fixed":false}; '
            '{"action":"CANCEL_SCHEDULE","target_title":"...",'
            '"target_date":"YYYY-MM-DD","confirmed_fixed":false}; '
            '{"action":"MARK_COMPLETE","task_id":123,"target_title":"...",'
            '"target_date":"YYYY-MM-DD"}; '
            '{"action":"QUERY_SCHEDULE","response":"..."}.\n\n'
            "For Bangla schedule explanations, use the correct spelling ফাঁকা.\n"
            f"Complete database inventory:\n{prompt_context}"
        )
    last_issue = "Google Gemini API key is not configured."
    if api_key.strip():
        try:
            return _ask_google_gemini(
                question,
                api_key,
                model,
                system_prompt,
                structured_output=structured_output,
            )
        except GeminiUnavailableError as exc:
            last_issue = str(exc)
            LOGGER.warning("Google Gemini unavailable; trying Groq fallback: %s", exc)
    else:
        LOGGER.info("Gemini key is unavailable; trying Groq fallback.")

    try:
        groq_api_key = get_groq_stt_key().strip()
    except RuntimeError as exc:
        LOGGER.warning("Could not read the saved Groq key: %s", exc)
        groq_api_key = ""
    if groq_api_key:
        try:
            return ask_groq_chat(
                question,
                groq_api_key,
                system_prompt,
                structured_output=structured_output,
            )
        except (GroqUnavailableError, requests.RequestException) as exc:
            LOGGER.warning("Groq chat fallback failed: %s", exc)
    else:
        LOGGER.info("No saved Groq key is available for chat fallback.")

    LOGGER.warning(
        "Gemini and Groq are unavailable; using local schedule fallback. %s",
        last_issue,
    )
    if structured_output:
        return json.dumps(
            _classify_local_voice_command(question, local_now),
            ensure_ascii=False,
        )
    if _is_pending_summary_query(question):
        return build_local_pending_summary_response()
    if is_schedule_query(question):
        return build_local_schedule_response(
            question,
            local_now,
            target_date=target_day,
        )
    return build_local_voice_answer(question, local_now)


def classify_voice_command(
    question: str,
    api_key: str,
    model: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    casual_response = _casual_greeting_response(question)
    if casual_response:
        return {
            "action": "QUERY_SCHEDULE",
            "response": casual_response,
            "target_date": local_now.date().isoformat(),
        }
    if (
        is_task_completion_request(question)
        and not _is_database_record_query(question)
    ):
        return _match_task_completion(question, local_now)
    if is_schedule_cancel_request(question):
        return _classify_local_cancel_command(question, local_now)
    if _ADD_SCHEDULE_REQUEST_PATTERN.search(question) and _spoken_clock_times(
        question
    ):
        local_action = _classify_local_voice_command(question, local_now)
        if local_action["action"] == "ADD_SCHEDULE":
            return local_action

    tasks = [
        {
            "task_id": int(task["id"]),
            "title": task["title"],
            "category": task["category"],
            "status": task["status"],
            "deadline": task.get("deadline"),
        }
        for task in database.get_tasks(include_done=True)
    ]
    weekly_classes = [
        {
            "class_id": int(item["id"]),
            "title": item["course"],
            "weekday": int(item["weekday"]),
            "weekdays": item.get("weekdays"),
            "event_date": item.get("event_date"),
            "recurrence": item.get("recurrence"),
            "start_time": item["start_time"],
            "end_time": item["end_time"],
            "is_fixed_class": bool(item.get("is_fixed_class")),
        }
        for item in database.get_weekly_classes(enabled_only=False)
    ]
    schedules = [
        {
            "schedule_id": int(item["id"]),
            "task_id": item.get("task_id"),
            "title": item.get("title") or item.get("class_course"),
            "category": item.get("category") or item.get("event_type"),
            "start_time": item["start_time"],
            "end_time": item["end_time"],
            "is_fixed_class": bool(item.get("class_is_fixed")),
        }
        for item in database.get_schedules(include_done=True)
    ]
    inventory = json.dumps(
        {
            "current_date_time": local_now.isoformat(),
            "timezone": "Asia/Dhaka",
            "tasks": tasks,
            "weekly_classes": weekly_classes,
            "dated_schedules": schedules,
            "task_history": database.get_all_task_history(),
        },
        ensure_ascii=False,
        default=str,
        separators=(",", ":"),
    )
    response = ask_gemini(
        question,
        api_key,
        model,
        context=inventory,
        now=local_now,
        structured_output=True,
    ).strip()
    try:
        payload = _extract_first_json_object(response)
    except ValueError:
        LOGGER.warning(
            "The AI returned no valid JSON voice action; using a safe schedule query."
        )
        return _safe_query_fallback(question, local_now)
    supported_actions = {
        "ADD_SCHEDULE",
        "EDIT_SCHEDULE",
        "CANCEL_SCHEDULE",
        "MARK_COMPLETE",
        "QUERY_SCHEDULE",
    }
    action = payload.get("action")
    if not isinstance(action, str) or action not in supported_actions:
        LOGGER.warning(
            "The AI returned unsupported voice action %r; using a safe schedule query.",
            action,
        )
        return _safe_query_fallback(question, local_now)
    if payload["action"] == "ADD_SCHEDULE" and isinstance(
        payload.get("title"), str
    ):
        payload["title"] = clean_extracted_title(payload["title"])
        payload["recurrence"] = _requested_schedule_recurrence(question)
        model_day = None
        if isinstance(payload.get("date"), str):
            try:
                model_day = date.fromisoformat(payload["date"])
            except ValueError:
                model_day = None
        payload["date"] = (
            extract_target_date(question, local_now)
            or model_day
            or local_now.date()
        ).isoformat()
        detected_category = _category_from_schedule_title(payload["title"])
        if detected_category:
            payload["category"] = detected_category
    return payload


_BANGLA_WEEKDAY_NAMES = (
    "সোমবার",
    "মঙ্গলবার",
    "বুধবার",
    "বৃহস্পতিবার",
    "শুক্রবার",
    "শনিবার",
    "রবিবার",
)
_BANGLA_MONTH_NAMES = (
    "জানুয়ারি",
    "ফেব্রুয়ারি",
    "মার্চ",
    "এপ্রিল",
    "মে",
    "জুন",
    "জুলাই",
    "আগস্ট",
    "সেপ্টেম্বর",
    "অক্টোবর",
    "নভেম্বর",
    "ডিসেম্বর",
)
_ASCII_DIGIT_TRANSLATION = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_MONTH_ALIASES = {
    1: ("january", "jan", "জানুয়ারি", "জানুয়ারি"),
    2: ("february", "feb", "ফেব্রুয়ারি", "ফেব্রুয়ারি"),
    3: ("march", "mar", "মার্চ"),
    4: ("april", "apr", "এপ্রিল"),
    5: ("may", "মে"),
    6: ("june", "jun", "জুন"),
    7: ("july", "jul", "জুলাই"),
    8: ("august", "aug", "আগস্ট"),
    9: ("september", "sep", "sept", "সেপ্টেম্বর"),
    10: ("october", "oct", "অক্টোবর"),
    11: ("november", "nov", "নভেম্বর"),
    12: ("december", "dec", "ডিসেম্বর"),
}


def _month_name_pattern(name: str) -> str:
    escaped = re.escape(name)
    if name.isascii():
        return rf"(?<![A-Za-z]){escaped}(?![A-Za-z])"
    return escaped


def _resolve_month_day(day_number: int, month: int, today: date) -> date | None:
    candidates: list[date] = []
    for year in range(today.year - 8, today.year + 9):
        if day_number > calendar.monthrange(year, month)[1]:
            continue
        candidates.append(date(year, month, day_number))
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda candidate: (
            abs((candidate - today).days),
            candidate < today,
        ),
    )


def _resolve_upcoming_day_number(day_number: int, today: date) -> date | None:
    year, month = today.year, today.month
    for _ in range(24):
        if day_number <= calendar.monthrange(year, month)[1]:
            candidate = date(year, month, day_number)
            if candidate >= today:
                return candidate
        month += 1
        if month == 13:
            month = 1
            year += 1
    return None


def extract_target_date(
    question: str, now: datetime | date | None = None
) -> date | None:
    if now is None:
        today = datetime.now(TIMEZONE).date()
    elif isinstance(now, datetime):
        local_now = (
            now.replace(tzinfo=TIMEZONE)
            if now.tzinfo is None
            else now.astimezone(TIMEZONE)
        )
        today = local_now.date()
    else:
        today = now

    lowered = question.casefold().translate(_ASCII_DIGIT_TRANSLATION)
    month_names = sorted(
        (
            (alias, month)
            for month, aliases in _MONTH_ALIASES.items()
            for alias in aliases
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    for month_name, month in month_names:
        month_pattern = _month_name_pattern(month_name)
        ordinal_suffix = r"(?:\s*(?:st|nd|rd|th|শে|ই|লা|রা|ঠা))?"
        day_before_month = re.search(
            rf"(?<!\d)(\d{{1,2}}){ordinal_suffix}\s+{month_pattern}",
            lowered,
        )
        month_before_day = re.search(
            rf"{month_pattern}\s+(\d{{1,2}}){ordinal_suffix}(?!\d)",
            lowered,
        )
        match = day_before_month or month_before_day
        if match:
            day_number = int(match.group(1))
            if 1 <= day_number <= 31:
                return _resolve_month_day(day_number, month, today)

    day_expression = re.search(
        r"(?<!\d)(\d{1,2})\s*(?:তারিখ(?:ে|ের)?|তারিকে|"
        r"tarik(?:h)?|tarikh|st|nd|rd|th|শে|ই|লা|রা|ঠা)(?![A-Za-z])",
        lowered,
    )
    if day_expression:
        day_number = int(day_expression.group(1))
        if 1 <= day_number <= 31:
            return _resolve_upcoming_day_number(day_number, today)

    if re.search(r"\bday after tomorrow\b|\bporshu\b|পরশু", lowered):
        return today + timedelta(days=2)
    if re.search(r"\byesterday\b|গতকাল", lowered):
        return today - timedelta(days=1)
    if re.search(
        r"\btomorrow\b|\bagamikal\b|\bkal(?:ke|ker)?\b|আগামীকাল|"
        r"(?<![\u0980-\u09ff])কাল(?:কে|কের|ে)?(?![\u0980-\u09ff])",
        lowered,
    ):
        return today + timedelta(days=1)
    if re.search(
        r"\btoday\b|\baj(?:ke|ker)?\b|"
        r"(?<![\u0980-\u09ff])আজ(?:কে|কের|ে)?(?![\u0980-\u09ff])",
        lowered,
    ):
        return today

    weekdays = (
        ("monday", "সোমবার", 0),
        ("tuesday", "মঙ্গলবার", 1),
        ("wednesday", "বুধবার", 2),
        ("thursday", "বৃহস্পতিবার", 3),
        ("friday", "শুক্রবার", 4),
        ("saturday", "শনিবার", 5),
        ("sunday", "রবিবার", 6),
    )
    for english_name, bangla_name, weekday in weekdays:
        if (
            re.search(rf"\b{english_name}\b", lowered)
            or bangla_name in lowered
        ):
            offset = (weekday - today.weekday()) % 7
            if offset == 0 and re.search(
                r"\bnext\b|আগামী|পরের", lowered
            ):
                offset = 7
            return today + timedelta(days=offset)
    return None


def _requested_schedule_recurrence(question: str) -> str:
    lowered = question.casefold()
    if re.search(r"\b(?:daily|every\s+day)\b|প্রতিদিন|রোজ", lowered):
        return "daily"
    if re.search(
        r"\bweekly\b|\bevery\s+(?:week|"
        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|"
        r"সাপ্তাহিক|প্রতি\s*(?:সপ্তাহে?|"
        r"সোমবার|মঙ্গলবার|বুধবার|বৃহস্পতিবার|শুক্রবার|শনিবার|রবিবার)",
        lowered,
    ):
        return "weekly"
    return "once"


def _casual_greeting_response(question: str) -> str | None:
    lowered = question.casefold()
    if re.search(
        r"\b(?:class|classes|task|tasks|schedule|routine|meeting|work)\b|"
        r"ক্লাস|কাজ|শিডিউল|সিডিউল|রুটিন|মিটিং|অ্যাসাইনমেন্ট",
        lowered,
    ):
        return None
    if not re.search(
        r"কেমন\s+(?:আছো|আছেন|আছিস)|কী\s+খবর|কি\s+খবর|"
        r"\bhow\s+are\s+you\b|\bhow['’]s\s+it\s+going\b",
        lowered,
    ):
        return None
    if re.search(r"[\u0980-\u09ff]", question):
        return "আমি ভালো আছি, তোমার সঙ্গে কথা বলে আরও ভালো লাগছে! তুমি কেমন আছো?"
    return "I'm doing well, thanks for asking! How are you today?"


_COMPLETION_PHRASE_PATTERN = re.compile(
    r"\b(?:done|completed?|finished|mark\s+done)\b|"
    r"(?:কমপ্লিট|সম্পন্ন|শেষ|হয়ে\s*গেছে|হয়ে\s*গেছে|করে\s*ফেলেছি)",
    re.IGNORECASE,
)
_COMPLETION_TITLE_STOPWORDS = {
    "স্যার",
    "আমি",
    "আজ",
    "আজকে",
    "আজকের",
    "কাল",
    "কালকে",
    "কালকের",
    "আগামীকাল",
    "পরশু",
    "kal",
    "kalke",
    "kalker",
    "ajke",
    "ajker",
    "porshu",
    "kore",
    "dao",
    "koro",
    "যে",
    "ছিল",
    "সেটা",
    "এটা",
    "কাজ",
    "কাজটা",
    "কাজটি",
    "টা",
    "টি",
    "থেকে",
    "পর্যন্ত",
    "সময়",
    "সময়টা",
    "কাজের",
    "বিকেল",
    "সকাল",
    "দুপুর",
    "রাত",
    "সন্ধ্যা",
    "যোগ",
    "কর",
    "করো",
    "করে",
    "দাও",
    "দিয়ে",
    "দিয়ে",
    "সম্পন্ন",
    "হয়েছে",
    "হয়েছে",
    "করেছি",
    "সঙ্গে",
    "জন্য",
    "অ্যাড",
    "শিডিউল",
    "ক্যানসেল",
    "বাতিল",
    "ডিলিট",
    "মুছে",
    "করতে",
    "দরকার",
    "please",
    "add",
    "create",
    "schedule",
    "book",
    "cancel",
    "delete",
    "remove",
    "tomorrow",
    "yesterday",
    "on",
    "at",
    "from",
    "to",
    "until",
    "please",
    "the",
    "that",
    "was",
    "task",
    "work",
    "today",
    "completed",
    "complete",
    "done",
    "finished",
    "ফেলো",
    "বাদ",
}
_ADD_SCHEDULE_REQUEST_PATTERN = re.compile(
    r"\b(?:add|create|book)\b|"
    r"\bschedule\s+(?:an?\s+)?(?:class|meeting|study|assignment|project|exam|task)\b|"
    r"(?:যোগ\s*কর(?:ো|ে|ুন)?|"
    r"(?:অ্যাড|এড)(?:\s*কর(?:ো|ে|ুন)?)?|"
    r"যুক্ত(?:\s*কর(?:ো|ে|ুন)?)?|সেট\s*কর(?:ো|ে|ুন)?|"
    r"শিডিউল\s*কর(?:ো|ে|ুন)?|রুটিনে\s*রাখ|রাখো)",
    re.IGNORECASE,
)
_CANCEL_SCHEDULE_REQUEST_PATTERN = re.compile(
    r"\b(?:cancel|delete|remove)\b|"
    r"(?:ক্যানসেল|বাতিল|ডিলিট|"
    r"মুছে(?:\s*(?:ফেলো|ফেল|দাও|দিন))?|"
    r"বাদ\s*দাও|সরিয়ে\s*দাও|সরিয়ে\s*দাও)",
    re.IGNORECASE,
)


def is_task_completion_request(text: str) -> bool:
    return _COMPLETION_PHRASE_PATTERN.search(text.casefold()) is not None


def is_schedule_cancel_request(text: str) -> bool:
    return _CANCEL_SCHEDULE_REQUEST_PATTERN.search(text) is not None


def _completion_title_tokens(text: str) -> set[str]:
    normalized = text.casefold().translate(_ASCII_DIGIT_TRANSLATION)
    normalized = re.sub(r"[^\w\s\u0980-\u09ff]", " ", normalized)
    tokens: set[str] = set()
    for token in normalized.split():
        if token.isdigit():
            continue
        if token.startswith("ম্যাথ"):
            token = "math"
        elif token.startswith(("প্রাকটিস", "প্র্যাকটিস", "প্র্যাক্টিস")):
            token = "practice"
        elif token.startswith("প্রজেক্ট"):
            token = "project"
        elif token.startswith("অ্যাসাইনমেন্ট"):
            token = "assignment"
        elif token.startswith(("এক্সাম", "পরীক্ষা")):
            token = "exam"
        elif token.startswith(("ক্লাস", "ক্লাসের")):
            token = "class"
        elif token.startswith(("আর্টিফিশিয়াল", "আর্টিফিশিয়াল")):
            token = "artificial"
        elif token.startswith("ইন্টেলিজেন্স"):
            token = "intelligence"
        elif token.startswith("মিটিং"):
            token = "meeting"
        elif token.startswith(("রায়ান", "রায়ান")):
            token = "ryan"
        elif token.startswith("স্যার"):
            token = "sir"
        elif token.startswith("এআই"):
            token = "ai"
        if token not in _COMPLETION_TITLE_STOPWORDS and len(token) > 1:
            tokens.add(token)
    return tokens


def _voice_title_tokens(text: str) -> set[str]:
    return _completion_title_tokens(clean_extracted_title(text))


def _voice_title_match_score(
    query_tokens: set[str],
    title_tokens: set[str],
    category: str | None = None,
) -> float:
    if not query_tokens or not title_tokens:
        return 0.0
    candidates: list[tuple[float, str, str]] = []
    for query_token in query_tokens:
        for title_token in title_tokens:
            if query_token == title_token:
                similarity = 1.0
            elif min(len(query_token), len(title_token)) >= 4:
                similarity = SequenceMatcher(
                    None, query_token, title_token
                ).ratio()
                if similarity < 0.72:
                    continue
                similarity *= 0.8
            else:
                continue
            candidates.append((similarity, query_token, title_token))

    matched_query_tokens: set[str] = set()
    matched_title_tokens: set[str] = set()
    matched_score = 0.0
    for similarity, query_token, title_token in sorted(
        candidates, reverse=True
    ):
        if (
            query_token in matched_query_tokens
            or title_token in matched_title_tokens
        ):
            continue
        matched_query_tokens.add(query_token)
        matched_title_tokens.add(title_token)
        matched_score += similarity

    score = matched_score / len(title_tokens)
    normalized_category = (category or "").casefold()
    if (
        "meeting" in query_tokens
        and "meeting" in title_tokens
        and normalized_category == "work / project"
    ):
        score += 0.2
    elif (
        "class" in query_tokens
        and "class" in title_tokens
        and normalized_category == "class / academic"
    ):
        score += 0.2
    return min(score, 1.0)


def _spoken_clock_times(text: str) -> list[tuple[int, int, str | None]]:
    normalized = text.casefold().translate(_ASCII_DIGIT_TRANSLATION)
    pattern = re.compile(
        r"(?<!\d)(?P<hour>\d{1,2})\s*:\s*(?P<minute>\d{2})(?!\d)|"
        r"(?<!\d)(?P<bangla_hour>\d{1,2})\s*টা"
        r"(?:\s*(?P<bangla_minute>\d{1,2})\s*মিনিট)?|"
        r"(?<!\d)(?P<meridiem_hour>\d{1,2})\s*"
        r"(?P<meridiem>am|pm)\b"
    )
    results: list[tuple[int, int, str | None]] = []
    for match in pattern.finditer(normalized):
        hour = int(
            match.group("hour")
            or match.group("bangla_hour")
            or match.group("meridiem_hour")
        )
        minute = int(match.group("minute") or match.group("bangla_minute") or 0)
        if hour > 23 or minute > 59:
            continue
        nearby = normalized[max(0, match.start() - 15) : match.end() + 15]
        if match.group("meridiem") == "am" or "সকাল" in nearby or "ভোর" in nearby:
            period = "AM"
        elif (
            match.group("meridiem") == "pm"
            or any(
                daypart in nearby
                for daypart in ("দুপুর", "বিকেল", "সন্ধ্যা", "রাত")
            )
        ):
            period = "PM"
        else:
            period = None
        results.append((hour, minute, period))
    return results


def _schedule_time_matches(
    spoken_times: list[tuple[int, int, str | None]],
    start_time: str,
    end_time: str,
) -> bool:
    def matches(spoken: tuple[int, int, str | None], value: str) -> bool:
        scheduled = datetime.fromisoformat(value)
        hour, minute, period = spoken
        if period == "AM":
            hour = hour % 12
        elif period == "PM":
            hour = (hour % 12) + 12
        else:
            return scheduled.minute == minute and scheduled.hour % 12 == hour % 12
        return scheduled.hour == hour and scheduled.minute == minute

    if len(spoken_times) > 1:
        return matches(spoken_times[0], start_time) and matches(
            spoken_times[-1], end_time
        )
    if spoken_times:
        return matches(spoken_times[0], start_time) or matches(
            spoken_times[0], end_time
        )
    return True


def _match_task_completion(
    question: str,
    local_now: datetime,
) -> dict[str, Any]:
    target_day = extract_target_date(question, local_now) or local_now.date()
    utterance_tokens = _voice_title_tokens(question)
    spoken_times = _spoken_clock_times(question)
    matches: list[tuple[float, dict[str, Any]]] = []
    if utterance_tokens:
        for item in database.get_schedules(target_day, include_done=True):
            if (
                item.get("task_id") is None
                or item.get("class_is_fixed")
                or str(item.get("task_status") or "").casefold()
                in {"done", "completed"}
            ):
                continue
            title_tokens = _voice_title_tokens(str(item.get("title") or ""))
            if not title_tokens:
                continue
            score = _voice_title_match_score(
                utterance_tokens,
                title_tokens,
                str(item.get("category") or ""),
            )
            if score < 0.3:
                continue
            if not _schedule_time_matches(
                spoken_times,
                str(item["start_time"]),
                str(item["end_time"]),
            ):
                continue
            matches.append((score, item))
        history_by_class_id = {
            int(item["class_id"]): item
            for item in database.get_daily_history(target_day)
            if item.get("class_id") is not None
        }
        class_categories = {
            "class": "Class / Academic",
            "study": "Study / Reading",
            "project": "Work / Project",
            "assignment": "Assignment / Deadline",
            "exam": "Assignment / Deadline",
            "entertainment": "Gaming / Entertainment",
            "outing": "Outing / Hangout",
            "fitness": "Fitness / Health",
            "personal": "Personal / Daily Habit",
        }
        for item in database.get_classes_for_day(target_day):
            history = history_by_class_id.get(int(item["id"]))
            if history and str(history.get("status") or "").casefold() in {
                "done",
                "completed",
            }:
                continue
            title = str(item.get("course") or "")
            title_tokens = _voice_title_tokens(title)
            if not title_tokens:
                continue
            category = class_categories.get(
                str(item.get("event_type") or "class").casefold(),
                "Class / Academic",
            )
            score = _voice_title_match_score(
                utterance_tokens,
                title_tokens,
                category,
            )
            if score < 0.3:
                continue
            start_text = datetime.combine(
                target_day,
                datetime.strptime(str(item["start_time"]), "%H:%M").time(),
                tzinfo=TIMEZONE,
            ).isoformat()
            end_text = datetime.combine(
                target_day,
                datetime.strptime(str(item["end_time"]), "%H:%M").time(),
                tzinfo=TIMEZONE,
            ).isoformat()
            if not _schedule_time_matches(spoken_times, start_text, end_text):
                continue
            matches.append(
                (
                    score,
                    {
                        "target_type": "class",
                        "class_id": int(item["id"]),
                        "title": title,
                        "category": category,
                        "start_time": start_text,
                        "end_time": end_text,
                        "history_id": int(history["id"]) if history else None,
                    },
                )
            )

    matches.sort(key=lambda result: result[0], reverse=True)
    best = matches[0][0] if matches else 0
    best_matches = [
        item
        for score, item in matches
        if abs(score - best) < 0.0001 and score >= 0.3
    ]
    if len(best_matches) == 1:
        item = best_matches[0]
        title = str(item.get("title") or "কাজ")
        display_title = (
            "ম্যাথ প্র্যাকটিস"
            if _completion_title_tokens(title) == {"math", "practice"}
            else title
        )
        result = {
            "action": "MARK_COMPLETE",
            "target_title": title,
            "display_title": display_title,
            "target_date": target_day.isoformat(),
            "match_status": "matched",
        }
        if item.get("target_type") == "class":
            result.update(
                {
                    "target_type": "class",
                    "class_id": int(item["class_id"]),
                    "history_id": item.get("history_id"),
                }
            )
        else:
            result["task_id"] = int(item["task_id"])
        return result
    return {
        "action": "MARK_COMPLETE",
        "task_id": None,
        "target_date": target_day.isoformat(),
        "match_status": "ambiguous" if best_matches else "not_found",
    }


def clean_extracted_title(raw_title: str) -> str:
    title = str(raw_title or "").casefold().translate(_ASCII_DIGIT_TRANSLATION)
    title = re.sub(r"(?<!\w)এই(?=\s*ক্লাস)", "এআই", title)
    title = re.sub(r"এ\s*আই", "এআই", title)
    title = re.sub(
        r"(?:আমার\s+)?(?:একটা|একটি)\s+(?:ক্লাস|কাজ)(?:\s+আছে)?",
        " ",
        title,
    )
    title = re.sub(
        r"এড\s+করো|অ্যাড\s+করো|সেটা\s+এড|সেটা\s+অ্যাড",
        " ",
        title,
    )
    title = re.sub(
        r"(?<!\d)\d{1,2}\s*:\s*\d{2}(?:\s*(?:am|pm))?"
        r"|\d{1,2}\s*টা(?:র|য়|য়|তে)?(?:\s*\d{1,2}\s*মিনিট)?"
        r"|\d{1,2}\s*(?:am|pm)\b",
        " ",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(
        r"(?<!\d)\d{1,2}\s*(?:তারিখ(?:ে|ের)?|তারিকে|tarik(?:h)?|tarikh)",
        " ",
        title,
        flags=re.IGNORECASE,
    )
    filler_words = {
        "a", "after", "am", "an", "and", "at", "before", "between", "book",
        "create", "day", "for", "from", "high", "is", "low", "medium", "minute",
        "minutes", "my", "on", "please", "pm", "priority", "schedule", "scheduled",
        "the", "to", "today", "tomorrow", "until", "add", "every", "week",
        "weekly", "friday", "saturday", "sunday", "monday", "tuesday",
        "wednesday", "thursday", "প্রতি", "সপ্তাহে", "কাল", "কালকে",
        "কালকের", "আগামীকাল", "পরশু", "আজ", "আজকে", "আজকের", "সোমবার",
        "মঙ্গলবার", "বুধবার", "বৃহস্পতিবার", "শুক্রবার", "শনিবার", "রবিবার",
        "সকাল", "ভোর", "দুপুর", "বিকেল", "সন্ধ্যা", "রাত", "থেকে", "পর্যন্ত",
        "সময়ে", "সময়", "সময়েও", "সময়ে", "মিনিট", "টা", "টার", "টায়", "টায়",
        "ভিতরে", "মধ্যে", "জন্য", "আমার", "একটা", "একটি", "আছে", "সেটা", "এটা",
        "শিডিউল", "শিডিউলে", "সিডিউল", "সিডিউলে", "এড", "অ্যাড", "যোগ", "যুক্ত",
        "সেট", "কর", "করো", "করে", "করুন", "করতে", "রাখো", "দাও", "দিয়ে", "দিয়ে",
        "উচ্চ", "মাঝারি", "নিম্ন", "প্রায়োরিটি",
    }
    words = re.sub(r"[^\w\s\u0980-\u09ff]", " ", title).split()
    cleaned = " ".join(word for word in words if word not in filler_words)
    cleaned = cleaned.title()
    return re.sub(
        r"(?<![A-Za-z])Ai(?![A-Za-z])",
        "AI",
        cleaned,
    )


def _category_from_schedule_title(title: str) -> str | None:
    lowered = title.casefold()
    if "meeting" in lowered or "মিটিং" in lowered:
        return "Work / Project"
    if "class" in lowered or "ক্লাস" in lowered:
        return "Class / Academic"
    return None


def _local_schedule_title(question: str) -> str:
    return clean_extracted_title(question)


def _local_schedule_time(value: tuple[int, int, str | None]) -> time | None:
    hour, minute, period = value
    if period == "AM":
        hour = hour % 12
    elif period == "PM":
        hour = (hour % 12) + 12
    elif hour > 12:
        pass
    else:
        return None
    return time(hour, minute)


def _local_action_query(response: str, target_day: date) -> dict[str, Any]:
    return {
        "action": "QUERY_SCHEDULE",
        "response": response,
        "target_date": target_day.isoformat(),
    }


def _safe_query_fallback(question: str, local_now: datetime) -> dict[str, Any]:
    target_day = extract_target_date(question, local_now) or local_now.date()
    return _local_action_query(
        build_local_voice_answer(question, local_now),
        target_day,
    )


def _is_database_record_query(question: str) -> bool:
    lowered = question.casefold()
    asks_question = bool(
        re.search(r"\b(?:which|what|is|are|did|was|were)\b|কোন|কি|কী|আছে", lowered)
    )
    mentions_task = bool(
        re.search(r"\b(?:task|tasks|work|routine|record|database|saved|stored)\b|কাজ|রুটিন|ডাটাবেজ|ডেটাবেজ|সেভ|সংরক্ষণ|ইতিহাস", lowered)
    )
    asks_status = bool(
        re.search(
            r"\b(?:not completed|incomplete|missed|not done|unfinished)\b|"
            r"কমপ্লিট\s*হয়নি|কমপ্লিট\s*হয়নি|শেষ\s*হয়নি|শেষ\s*হয়নি|"
            r"অসম্পূর্ণ|করিনি",
            lowered,
        )
    )
    asks_if_saved = bool(
        re.search(
            r"\b(?:database|saved|stored|record)\b|"
            r"ডাটাবেজ|ডেটাবেজ|সেভ|সংরক্ষণ",
            lowered,
        )
    )
    return asks_question and mentions_task and (asks_status or asks_if_saved)


def _local_database_answer(
    question: str, local_now: datetime
) -> str:
    if _is_history_question(question):
        return build_local_history_response(question, local_now)
    return build_local_task_lookup_response(question, local_now)


def _schedule_match_tokens(text: str) -> set[str]:
    tokens = _voice_title_tokens(text)
    tokens.difference_update(
        {
            "database",
            "saved",
            "stored",
            "when",
            "what",
            "which",
            "time",
            "কয়টায়",
            "কয়টায়",
            "কখন",
            "কোন",
            "কি",
            "কী",
            "আছে",
            "ডাটাবেজে",
            "ডেটাবেজে",
            "সেভ",
            "সংরক্ষণ",
        }
    )
    aliases = {
        "sleep": "sleeping",
        "স্লিপিং": "sleeping",
        "টাইম": "time",
        "এই": "ai",
    }
    return {aliases.get(token, token) for token in tokens}


def _classify_local_cancel_command(
    question: str,
    local_now: datetime,
) -> dict[str, Any]:
    target_day = extract_target_date(question, local_now)
    spoken_times = _spoken_clock_times(question)
    utterance_tokens = _schedule_match_tokens(question)
    candidates: list[dict[str, Any]] = []
    scheduled_task_ids: set[int] = set()

    for item in database.get_schedules(include_done=True):
        if item.get("class_id") is not None:
            continue
        start = datetime.fromisoformat(str(item["start_time"]))
        end = datetime.fromisoformat(str(item["end_time"]))
        if target_day is not None and start.date() != target_day:
            continue
        if not _schedule_time_matches(
            spoken_times, str(item["start_time"]), str(item["end_time"])
        ):
            continue
        task_id = item.get("task_id")
        if task_id is not None:
            scheduled_task_ids.add(int(task_id))
        candidates.append(
            {
                "target_type": "schedule",
                "target_id": int(item["id"]),
                "task_id": int(task_id) if task_id is not None else None,
                "target_title": str(item.get("title") or "Scheduled task"),
                "category": str(item.get("category") or ""),
                "target_date": start.date().isoformat(),
                "start_time": item["start_time"],
                "end_time": item["end_time"],
                "is_fixed_class": bool(item.get("class_is_fixed")),
            }
        )

    for item in database.get_weekly_classes(enabled_only=True):
        weekdays = {
            int(value)
            for value in (item.get("weekdays") or str(item["weekday"])).split(",")
            if value
        }
        event_date = (
            date.fromisoformat(str(item["event_date"]))
            if item.get("event_date")
            else None
        )
        if target_day is not None:
            occurrence_day = target_day
            if (
                (event_date is not None and event_date != target_day)
                or (
                    event_date is None
                    and target_day.weekday() not in weekdays
                )
            ):
                continue
        elif event_date is not None:
            occurrence_day = event_date
        else:
            occurrence_day = min(
                local_now.date()
                + timedelta(days=(weekday - local_now.date().weekday()) % 7)
                for weekday in weekdays
            )
        start_text = datetime.combine(
            occurrence_day, datetime.strptime(item["start_time"], "%H:%M").time()
        ).isoformat()
        end_text = datetime.combine(
            occurrence_day, datetime.strptime(item["end_time"], "%H:%M").time()
        ).isoformat()
        if not _schedule_time_matches(spoken_times, start_text, end_text):
            continue
        candidates.append(
            {
                "target_type": "class",
                "target_id": int(item["id"]),
                "task_id": None,
                "target_title": str(item["course"]),
                "category": "",
                "target_date": occurrence_day.isoformat(),
                "start_time": start_text,
                "end_time": end_text,
                "is_fixed_class": bool(item.get("is_fixed_class")),
            }
        )

    for task in database.get_tasks(include_done=True):
        task_id = int(task["id"])
        if task_id in scheduled_task_ids:
            continue
        deadline = task.get("deadline")
        if target_day is not None and deadline and deadline != target_day.isoformat():
            continue
        if spoken_times:
            continue
        candidates.append(
            {
                "target_type": "task",
                "target_id": task_id,
                "task_id": task_id,
                "target_title": str(task["title"]),
                "category": str(task.get("category") or ""),
                "target_date": deadline,
                "start_time": None,
                "end_time": None,
                "is_fixed_class": False,
            }
        )

    if not utterance_tokens:
        return {
            "action": "CANCEL_SCHEDULE",
            "match_status": "not_found",
        }

    ranked: list[tuple[float, dict[str, Any]]] = []
    for candidate in candidates:
        title_tokens = _schedule_match_tokens(candidate["target_title"])
        if not title_tokens:
            continue
        score = _voice_title_match_score(
            utterance_tokens,
            title_tokens,
            str(candidate.get("category") or ""),
        )
        if score < 0.3:
            continue
        ranked.append((score, candidate))

    if not ranked:
        return {
            "action": "CANCEL_SCHEDULE",
            "match_status": "not_found",
        }
    highest_score = max(score for score, _candidate in ranked)
    matches = [
        candidate
        for score, candidate in ranked
        if abs(score - highest_score) < 0.0001 and score >= 0.3
    ]
    if len(matches) != 1:
        return {
            "action": "CANCEL_SCHEDULE",
            "match_status": "ambiguous",
        }
    return {
        "action": "CANCEL_SCHEDULE",
        "match_status": "matched",
        **matches[0],
        "confirmed_fixed": False,
    }


def _classify_local_voice_command(
    question: str,
    local_now: datetime,
) -> dict[str, Any]:
    target_day = extract_target_date(question, local_now) or local_now.date()
    add_request = _ADD_SCHEDULE_REQUEST_PATTERN.search(question)
    if is_schedule_cancel_request(question):
        return _classify_local_cancel_command(question, local_now)
    if not add_request and (
        _is_specific_task_lookup_question(question)
        or _is_pending_summary_query(question)
        or _is_history_question(question)
    ):
        return _local_action_query(
            build_local_voice_answer(question, local_now),
            target_day,
        )
    if _is_database_record_query(question) and not add_request:
        return _local_action_query(
            _local_database_answer(question, local_now),
            target_day,
        )
    if is_task_completion_request(question):
        return _match_task_completion(question, local_now)

    if add_request:
        title = _local_schedule_title(question)
        category = _category_from_schedule_title(title)
        category_options = (
            ("Assignment", ("assignment", "অ্যাসাইনমেন্ট")),
            ("Project", ("project", "প্রজেক্ট")),
            ("Exam", ("exam", "পরীক্ষা", "এক্সাম")),
            ("Class", ("class", "ক্লাস")),
            ("Personal", ("personal", "ব্যক্তিগত")),
            ("Study", ("study", "পড়াশোনা", "পড়াশোনা", "পড়ার", "পড়ার")),
        )
        lowered = question.casefold()
        if category is None:
            category = next(
                (
                    label
                    for label, terms in category_options
                    if any(term in lowered for term in terms)
                ),
                "Personal",
            )
        spoken_times = _spoken_clock_times(question)
        if not title or not spoken_times:
            return _local_action_query(
                "কাজটি যোগ করতে নাম ও শুরুর সময়টা বলো।",
                target_day,
            )
        start = _local_schedule_time(spoken_times[0])
        if len(spoken_times) > 1:
            end = _local_schedule_time(spoken_times[-1])
        elif start:
            end_minutes = start.hour * 60 + start.minute + 60
            end = (
                time(end_minutes // 60, end_minutes % 60)
                if end_minutes < 24 * 60
                else None
            )
        else:
            end = None
        if start is None or end is None or end <= start:
            return _local_action_query(
                "সময়টা সকাল, বিকেল বা রাতসহ আবার বলো, তাহলে ঠিকভাবে যোগ করতে পারব।",
                target_day,
            )
        priority = "High" if re.search(r"\bhigh\b|জরুরি|উচ্চ", lowered) else "Medium"
        return {
            "action": "ADD_SCHEDULE",
            "title": title,
            "category": category,
            "date": target_day.isoformat(),
            "start_time": start.strftime("%H:%M"),
            "end_time": end.strftime("%H:%M"),
            "priority": priority,
            "recurrence": _requested_schedule_recurrence(question),
        }

    if is_schedule_query(question):
        return _local_action_query(
            build_local_schedule_response(
                question,
                local_now,
                target_date=extract_target_date(question, local_now),
            ),
            target_day,
        )
    return _local_action_query(
        build_local_voice_answer(question, local_now),
        target_day,
    )


def is_schedule_query(question: str) -> bool:
    lowered = question.casefold()
    return bool(
        re.search(
            r"\b(?:class|schedule|routine|timetable|assignment|exam|study|"
            r"homework|course|teacher|task|database|saved|stored|record|"
            r"incomplete|not done|today|tomorrow|week(?:ly)?|"
            r"free time|free slots?|deadline|due date|monday|tuesday|"
            r"wednesday|thursday|friday|saturday|sunday|"
            r"ajke|ajker|kal|routine|porashona)\b",
            lowered,
        )
        or re.search(
            r"(ক্লাস|রুটিন|সময়সূচি|অ্যাসাইনমেন্ট|পরীক্ষা|পড়াশোনা|পড়াশোনা|"
            r"কোর্স|শিক্ষক|কাজ|ডাটাবেজ|ডেটাবেজ|সেভ|সংরক্ষণ|ইতিহাস|"
            r"অসম্পূর্ণ|কমপ্লিট হয়নি|কমপ্লিট হয়নি|আজ|আগামীকাল|কাল|সপ্তাহ|ফাঁকা সময়|খালি সময়|"
            r"ফ্রি সময়|সোমবার|মঙ্গলবার|বুধবার|বৃহস্পতিবার|শুক্রবার|শনিবার|"
            r"রবিবার|জমা|ডেডলাইন)",
            lowered,
        )
    )


def _is_pending_summary_query(question: str) -> bool:
    lowered = question.casefold()
    has_pending = bool(
        re.search(r"\bpending\b", lowered)
        or re.search(r"(পেন্ডিং|বাকি)", lowered)
    )
    asks_for_pending_items = bool(
        re.search(r"\b(?:summary|dashboard|task|tasks|which|what|how many)\b", lowered)
        or re.search(
            r"(কুইক\s*সামারি|সারাংশ|ড্যাশবোর্ড|কাজ|কোন|কত|কয়টা|কয়টা|"
            r"দেখাচ্ছে|জানাও|কেন|কি\s+জন্য|কী\s+জন্য)",
            lowered,
        )
        or len(lowered.split()) <= 2
    )
    return has_pending and asks_for_pending_items


def _is_history_question(question: str) -> bool:
    lowered = question.casefold()
    asks_history = bool(
        re.search(r"\bhistory\b|হিস্ট্রি|ইতিহাস", lowered)
    )
    asks_status_history = bool(
        re.search(
            r"\b(?:completed?|done|incomplete|missed|not done|unfinished)\b|"
            r"সম্পূর্ণ|কমপ্লিট|অসম্পূর্ণ|হয়নি|হয়নি|হয়েছে|হয়েছে",
            lowered,
        )
    )
    mentions_task = bool(
        re.search(r"\b(?:task|tasks|class|classes|work)\b|কাজ|ক্লাস", lowered)
    )
    asks_question = bool(
        re.search(r"\b(?:which|what|when|did|were|was)\b|কোন|কি|কী|কত", lowered)
    )
    return asks_history or (asks_status_history and (mentions_task or asks_question))


def _is_specific_task_lookup_question(question: str) -> bool:
    lowered = question.casefold()
    lookup_phrase = bool(
        re.search(
            r"\b(?:database|saved|stored|what time|when|which|where)\b|"
            r"ডাটাবেজ|ডেটাবেজ|সেভ|সংরক্ষণ|কয়টায়|কয়টায়|"
            r"কখন|কোন\s+সময়|কোন\s+সময়",
            lowered,
        )
    )
    asks_if_exists = bool(re.search(r"আছে(?:\s*কি)?", lowered))
    title_tokens = _schedule_match_tokens(question) - {
        "assignment",
        "class",
        "day",
        "exam",
        "meeting",
        "project",
        "routine",
        "schedule",
        "study",
        "task",
        "time",
        "work",
    }
    has_specific_title = bool(title_tokens)
    mentions_record = bool(
        re.search(
            r"\b(?:task|tasks|class|classes|meeting|schedule|routine)\b|"
            r"কাজ|ক্লাস|মিটিং|রুটিন|শিডিউল|সিডিউল",
            lowered,
        )
    )
    return (
        (
            (lookup_phrase and (mentions_record or has_specific_title))
            or (asks_if_exists and has_specific_title)
        )
        and not _is_history_question(question)
    )


def is_local_information_query(question: str) -> bool:
    return bool(
        _is_pending_summary_query(question)
        or _is_history_question(question)
        or _is_specific_task_lookup_question(question)
        or is_schedule_query(question)
        or _is_database_record_query(question)
    )


def is_voice_mutation_request(text: str) -> bool:
    return bool(
        is_task_completion_request(text)
        or _ADD_SCHEDULE_REQUEST_PATTERN.search(text)
        or is_schedule_cancel_request(text)
        or re.search(
            r"\b(?:edit|change|update|move|reschedule)\b|"
            r"\b(?:schedule|book)\s+(?:an?\s+)?(?:class|meeting|"
            r"study|assignment|project|exam|task)\b|"
            r"(?:এড|যোগ কর|অ্যাড|শিডিউল কর|রাখো|বদল|চেঞ্জ|পরিবর্তন|"
            r"বদলে দাও)",
            text,
            re.IGNORECASE,
        )
    )


def _bangla_date_label(day: date) -> str:
    return (
        f"{_BANGLA_WEEKDAY_NAMES[day.weekday()]}, "
        f"{day.day}".translate(_BANGLA_DIGIT_TRANSLATION)
        + f" {_BANGLA_MONTH_NAMES[day.month - 1]}"
    )


def _local_schedule_events(
    day: date,
) -> tuple[list[dict[str, Any]], list[tuple[time, time]]]:
    events: list[dict[str, Any]] = []
    busy_intervals: list[tuple[time, time]] = []
    for item in database.get_classes_for_day(day):
        start = "00:00" if item.get("all_day") else item["start_time"]
        end = "23:59" if item.get("all_day") else item["end_time"]
        events.append(
            {
                "start": start,
                "end": end,
                "title": item.get("course") or "নির্ধারিত ক্লাস",
                "teacher": item.get("teacher") or "",
                "kind": "class",
            }
        )
        busy_intervals.append(
            (
                datetime.strptime(start, "%H:%M").time(),
                datetime.strptime(end, "%H:%M").time(),
            )
        )
    for item in database.get_schedules(day):
        if item.get("class_id") is not None:
            continue
        start_dt = datetime.fromisoformat(item["start_time"])
        end_dt = datetime.fromisoformat(item["end_time"])
        start = start_dt.time().replace(tzinfo=None)
        end = end_dt.time().replace(tzinfo=None)
        title = item.get("title") or item.get("event_type") or "Scheduled activity"
        title_lower = str(title).casefold()
        category = str(item.get("category") or item.get("event_type") or "").casefold()
        if "meeting" in title_lower or "মিটিং" in title_lower:
            kind = "meeting"
        elif category in {"class", "class / academic"}:
            kind = "class"
        elif category in {"assignment", "assignment / deadline", "exam"}:
            kind = "assignment"
        elif category in {"study", "study / reading"}:
            kind = "study"
        elif category in {"fitness", "fitness / health"}:
            kind = "fitness"
        elif category in {"gaming", "gaming / entertainment"}:
            kind = "gaming"
        elif category in {"outing", "outing / hangout"}:
            kind = "outing"
        elif category in {"project", "work / project", "homework"}:
            kind = "work"
        else:
            kind = "activity"
        events.append(
            {
                "start": start.strftime("%H:%M"),
                "end": end.strftime("%H:%M"),
                "title": title,
                "teacher": item.get("task_teacher") or "",
                "kind": kind,
            }
        )
        busy_intervals.append((start, end))
    events.sort(key=lambda event: event["start"])
    return events, busy_intervals


def _local_event_summary(event: dict[str, Any]) -> str:
    time_range = _spoken_bangla_time_range(event["start"], event["end"])
    title = str(event["title"])
    kind = event.get("kind")
    if kind == "class":
        class_suffix = (
            ""
            if re.search(r"\bclass\b|ক্লাস", title, re.IGNORECASE)
            else " ক্লাস"
        )
        summary = f"{time_range} পর্যন্ত {title}{class_suffix} রয়েছে"
    elif kind == "meeting":
        summary = f"{time_range} পর্যন্ত {title} আছে"
    elif kind == "study":
        summary = f"{time_range} পর্যন্ত {title} নিয়ে পড়াশোনা হবে"
    elif kind == "assignment":
        summary = f"{time_range} পর্যন্ত {title} জমা দিতে হবে"
    elif kind == "fitness":
        summary = f"{time_range} পর্যন্ত {title} করবে"
    elif kind == "gaming":
        summary = f"{time_range} পর্যন্ত {title} খেলবে"
    elif kind == "outing":
        summary = f"{time_range} পর্যন্ত {title} উপভোগ করবে"
    elif kind == "work":
        summary = f"{time_range} পর্যন্ত {title} কাজ রয়েছে"
    else:
        summary = f"{time_range} পর্যন্ত {title} নির্ধারিত আছে"

    teacher = str(event.get("teacher") or "")
    if teacher and teacher.casefold() not in title.casefold():
        summary += f", শিক্ষক {teacher}"
    return summary


def _spoken_bangla_time_after(value: str) -> str:
    phrase = _spoken_bangla_time(value)
    if phrase.endswith("টা"):
        return f"{phrase}র"
    if phrase.endswith("মিনিট"):
        return f"{phrase}ের"
    return f"{phrase}এর"


def _build_local_week_response(local_now: datetime) -> str:
    week_end = local_now.date() + timedelta(days=6)
    day_summaries: list[str] = []
    for offset in range(7):
        day = local_now.date() + timedelta(days=offset)
        events, _ = _local_schedule_events(day)
        if day == local_now.date():
            current_time = local_now.replace(tzinfo=None).time()
            events = [
                event
                for event in events
                if datetime.strptime(event["end"], "%H:%M").time()
                > current_time
            ]
        if not events:
            continue
        summary = (
            f"{_bangla_date_label(day)} তোমার {len(events)}"
            .translate(_BANGLA_DIGIT_TRANSLATION)
            + f"টি নির্ধারিত বিষয় আছে, যেমন {_local_event_summary(events[0])}"
        )
        if len(events) > 1:
            summary += (
                f", আরও {len(events) - 1}".translate(
                    _BANGLA_DIGIT_TRANSLATION
                )
                + "টি কাজ রয়েছে"
            )
        day_summaries.append(summary)

    sentences = ["আগামী সাত দিনের রুটিনের সংক্ষিপ্ত চিত্র দিচ্ছি"]
    if day_summaries:
        sentences.extend(day_summaries[:4])
        if len(day_summaries) > 4:
            sentences.append(
                f"আরও {len(day_summaries) - 4}".translate(
                    _BANGLA_DIGIT_TRANSLATION
                )
                + " দিনের ক্লাসও আছে"
            )
    else:
        sentences.append("আগামী সাত দিনে কোনো ক্লাস বা পড়ার সময় নির্ধারিত নেই")

    tasks = [
        task
        for task in database.get_tasks(include_done=False)
        if task.get("status") != "Done"
        and task.get("deadline")
        and date.fromisoformat(task["deadline"]) <= week_end
    ]
    tasks.sort(
        key=lambda task: (
            task.get("deadline") or "9999-12-31",
            task.get("priority") != "High",
        )
    )
    if tasks:
        first_task = tasks[0]
        sentences.append(
            f"সামনে {first_task['title']} কাজটি "
            f"{_bangla_date_label(date.fromisoformat(first_task['deadline']))} "
            "জমা দিতে হবে"
        )
    sentences.append("আমার পরামর্শ, কাছের সময়সীমার কাজটি আগে গুছিয়ে নাও")
    return prepare_text_for_tts(
        "। ".join(sentences),
        spoken_hour_words=False,
    )


def build_local_schedule_response(
    question: str,
    now: datetime | None = None,
    target_date: date | None = None,
) -> str:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    if _is_database_record_query(question):
        return _local_database_answer(question, local_now)
    target_day = target_date or extract_target_date(question, local_now)
    has_target_date = target_day is not None
    if target_day is None and re.search(
        r"\bweek(?:ly)?\b|সপ্তাহ", question.casefold()
    ):
        return _build_local_week_response(local_now)
    target_day = target_day or local_now.date()
    day_offset = (target_day - local_now.date()).days
    day_prefix = (
        "আজ"
        if day_offset == 0
        else "আগামীকাল"
        if day_offset == 1
        else _bangla_date_label(target_day)
    )
    events, busy_intervals = _local_schedule_events(target_day)

    current_time = (
        local_now.replace(tzinfo=None).time()
        if target_day == local_now.date()
        else time(0, 0)
    )
    visible_events = [
        event
        for event in events
        if target_day != local_now.date()
        or datetime.strptime(event["end"], "%H:%M").time() > current_time
    ]
    sentences: list[str] = []
    if events and not visible_events:
        sentences.append(
            f"{day_prefix}, {_bangla_date_label(target_day)} তোমার দিনের "
            "সব নির্ধারিত ক্লাস ও পড়ার সময় শেষ হয়েছে"
        )
    elif visible_events:
        count = len(visible_events)
        sentences.append(
            f"{day_prefix}, {_bangla_date_label(target_day)} তোমার "
            f"{count}".translate(_BANGLA_DIGIT_TRANSLATION)
            + "টি নির্ধারিত বিষয় আছে"
        )
        descriptions = [
            _local_event_summary(event) for event in visible_events[:3]
        ]
        if len(visible_events) > 3:
            descriptions.append(
                f"আরও {len(visible_events) - 3}".translate(
                    _BANGLA_DIGIT_TRANSLATION
                )
                + "টি নির্ধারিত বিষয় আছে"
            )
        sentences.append("। এরপর ".join(descriptions))
    else:
        sentences.append(
            f"{day_prefix}, {_bangla_date_label(target_day)} তোমার কোনো "
            "ক্লাস বা পড়ার সময় নির্ধারিত নেই"
        )

    if events and busy_intervals:
        last_event_end = max(end for _start, end in busy_intervals)
        free_after = max(current_time, last_event_end)
        if free_after < time(23, 59):
            free_after_text = _spoken_bangla_time_after(
                free_after.strftime("%H:%M")
            )
            sentences.append(
                f"{free_after_text} পর থেকে তোমার বাকি দিনটা ফাঁকা আছে"
            )

    if has_target_date:
        pending_tasks = [
            task
            for task in database.get_tasks(
                include_done=False, on_date=target_day
            )
            if task.get("status") != "Done"
        ]
    else:
        pending_tasks = [
            task
            for task in database.get_tasks(include_done=False)
            if task.get("status") != "Done"
            and (
                str(task.get("category") or "").casefold()
                in {"assignment", "exam", "exam / deadline"}
                or (
                    task.get("deadline")
                    and date.fromisoformat(task["deadline"])
                    <= target_day + timedelta(days=7)
                )
            )
        ]
    pending_tasks.sort(
        key=lambda task: (
            task.get("deadline") or "9999-12-31",
            task.get("priority") != "High",
            task["title"],
        )
    )
    if pending_tasks:
        task = pending_tasks[0]
        due_date = task.get("deadline")
        due_phrase = (
            f"{_bangla_date_label(date.fromisoformat(due_date))}"
            if due_date
            else "নির্দিষ্ট জমার তারিখ নেই"
        )
        sentences.append(
            f"সামনে {task['title']} কাজটি {due_phrase} জমা দিতে হবে"
        )
    sentences.append("আমার পরামর্শ, সবচেয়ে জরুরি কাজটি আগে গুছিয়ে নাও")
    return prepare_text_for_tts(
        "। ".join(sentences),
        spoken_hour_words=False,
    )


def build_local_pending_summary_response(
    now: datetime | None = None,
) -> str:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    tasks = [
        task
        for task in database.get_tasks(include_done=True)
        if str(task.get("status") or "").casefold()
        in {"pending", "incomplete"}
    ]
    if not tasks:
        return "এখন কোনো পেন্ডিং বা অসম্পূর্ণ কাজ নেই।"

    schedules_by_task: dict[int, list[dict[str, Any]]] = {}
    for schedule in database.get_schedules(include_done=True):
        task_id = schedule.get("task_id")
        if task_id is not None:
            schedules_by_task.setdefault(int(task_id), []).append(schedule)

    pending_count = sum(
        str(task.get("status") or "").casefold() == "pending"
        for task in tasks
    )
    incomplete_count = len(tasks) - pending_count
    pending_count_text = str(pending_count).translate(_BANGLA_DIGIT_TRANSLATION)
    incomplete_count_text = str(incomplete_count).translate(
        _BANGLA_DIGIT_TRANSLATION
    )
    if incomplete_count:
        total_text = str(len(tasks)).translate(_BANGLA_DIGIT_TRANSLATION)
        message = (
            f"এখন তোমার মোট {total_text}টি অসম্পন্ন কাজ আছে, "
            f"{pending_count_text}টি পেন্ডিং আর {incomplete_count_text}টি "
            "অসম্পূর্ণ।"
        )
    else:
        message = f"এখন তোমার মোট {pending_count_text}টি কাজ পেন্ডিং আছে।"

    def local_start(schedule: dict[str, Any]) -> datetime:
        start = datetime.fromisoformat(str(schedule["start_time"]))
        return (
            start.replace(tzinfo=TIMEZONE)
            if start.tzinfo is None
            else start.astimezone(TIMEZONE)
        )

    def task_sort_key(task: dict[str, Any]) -> tuple[str, str, int]:
        schedules = schedules_by_task.get(int(task["id"]), [])
        if schedules:
            ordered = sorted(schedules, key=local_start)
            upcoming = [item for item in ordered if local_start(item) >= local_now]
            start = local_start((upcoming or ordered)[0]).isoformat()
            return start[:10], start, int(task["id"])
        return (
            str(task.get("deadline") or "9999-12-31"),
            "",
            int(task["id"]),
        )

    for index, task in enumerate(sorted(tasks, key=task_sort_key), start=1):
        task_id = int(task["id"])
        schedules = schedules_by_task.get(task_id, [])
        title = str(task["title"])
        status = str(task.get("status") or "").casefold()
        status_text = "অসম্পূর্ণ" if status == "incomplete" else "পেন্ডিং"
        if schedules:
            ordered = sorted(schedules, key=local_start)
            upcoming = [item for item in ordered if local_start(item) >= local_now]
            schedule = (upcoming or ordered)[0]
            start = datetime.fromisoformat(str(schedule["start_time"]))
            end = datetime.fromisoformat(str(schedule["end_time"]))
            when = (
                f"{_bangla_date_label(start.date())}, "
                f"{_spoken_bangla_time_range(start.strftime('%H:%M'), end.strftime('%H:%M'))}"
            )
        elif task.get("deadline"):
            due_day = date.fromisoformat(str(task["deadline"]))
            when = f"{_bangla_date_label(due_day)}, জমার নির্ধারিত তারিখ"
        else:
            when = "নির্ধারিত তারিখ বা সময় নেই"
        order = str(index).translate(_BANGLA_DIGIT_TRANSLATION)
        message += f" {order} নম্বর কাজটি {when}, {title}, অবস্থা {status_text}।"
    message += " সম্পন্ন হিসেবে চিহ্নিত করলে পেন্ডিং সংখ্যা কমবে।"
    return message


def build_local_history_response(
    question: str,
    now: datetime | None = None,
) -> str:
    local_now = now or datetime.now(TIMEZONE)
    target_day = extract_target_date(question, local_now) or local_now.date()
    lowered = question.casefold()
    wants_incomplete = bool(
        re.search(
            r"\b(?:incomplete|missed|not completed|not done|unfinished)\b|"
            r"অসম্পূর্ণ|হয়নি|হয়নি|সম্পূর্ণ\s*হয়নি|সম্পূর্ণ\s*হয়নি|"
            r"কমপ্লিট\s*হয়নি|কমপ্লিট\s*হয়নি",
            lowered,
        )
    )
    wants_completed = bool(
        re.search(
            r"\b(?:completed|complete|done|finished)\b|সম্পন্ন|"
            r"কমপ্লিট|সম্পূর্ণ",
            lowered,
        )
    )
    statuses = (
        {"incomplete"}
        if wants_incomplete and not wants_completed
        else {"completed"}
        if wants_completed and not wants_incomplete
        else {"completed", "incomplete"}
    )
    records = [
        item
        for item in database.get_daily_history(target_day)
        if item.get("task_id") is not None and item.get("status") in statuses
    ]
    day_label = _bangla_date_label(target_day)
    if not records:
        if statuses == {"incomplete"}:
            return f"{day_label} কোনো কাজ অসম্পূর্ণ হিসেবে রেকর্ড নেই।"
        if statuses == {"completed"}:
            return f"{day_label} কোনো সম্পন্ন কাজের রেকর্ড নেই।"
        return f"{day_label} সম্পন্ন বা অসম্পূর্ণ কাজের ইতিহাস পাওয়া যায়নি।"

    lines = [f"{day_label} কাজের ইতিহাস:"]
    for item in records:
        title = str(item.get("title") or "নামহীন কাজ")
        status_text = (
            "সম্পন্ন"
            if item.get("status") == "completed"
            else "সম্পূর্ণ হয়নি"
        )
        if item.get("start_time") and item.get("end_time"):
            start = datetime.fromisoformat(str(item["start_time"]))
            end = datetime.fromisoformat(str(item["end_time"]))
            when = _spoken_bangla_time_range(
                start.strftime("%H:%M"), end.strftime("%H:%M")
            )
            lines.append(f"{title}, {when}, {status_text}")
        else:
            lines.append(f"{title}, {status_text}")
    return "। ".join(lines) + "।"


def build_local_task_lookup_response(
    question: str,
    now: datetime | None = None,
) -> str:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    target_day = extract_target_date(question, local_now)
    spoken_times = _spoken_clock_times(question)
    query_tokens = _schedule_match_tokens(question)
    candidates: list[dict[str, Any]] = []
    scheduled_task_ids: set[int] = set()

    for item in database.get_schedules(include_done=True):
        if item.get("class_id") is not None:
            continue
        start = datetime.fromisoformat(str(item["start_time"]))
        end = datetime.fromisoformat(str(item["end_time"]))
        if target_day is not None and start.date() != target_day:
            continue
        if not _schedule_time_matches(
            spoken_times, str(item["start_time"]), str(item["end_time"])
        ):
            continue
        task_id = item.get("task_id")
        if task_id is not None:
            scheduled_task_ids.add(int(task_id))
        task_status = str(item.get("task_status") or "pending").casefold()
        status = (
            "incomplete"
            if task_status == "incomplete"
            or str(item.get("checkin_status") or "").casefold() == "incomplete"
            else task_status
        )
        candidates.append(
            {
                "title": str(item.get("title") or "Scheduled task"),
                "date": start.date(),
                "start": start,
                "end": end,
                "status": status,
                "recurrence": "once",
                "tokens": _schedule_match_tokens(str(item.get("title") or "")),
            }
        )

    for task in database.get_tasks(include_done=True):
        if int(task["id"]) in scheduled_task_ids:
            continue
        deadline = task.get("deadline")
        if target_day is not None and deadline and deadline != target_day.isoformat():
            continue
        if spoken_times:
            continue
        candidates.append(
            {
                "title": str(task["title"]),
                "date": date.fromisoformat(deadline) if deadline else None,
                "start": None,
                "end": None,
                "status": str(task.get("status") or "pending").casefold(),
                "recurrence": "once",
                "tokens": _schedule_match_tokens(str(task["title"])),
            }
        )

    for item in database.get_weekly_classes(enabled_only=True):
        event_date = (
            date.fromisoformat(str(item["event_date"]))
            if item.get("event_date")
            else None
        )
        weekdays = {
            int(value)
            for value in (item.get("weekdays") or str(item["weekday"])).split(",")
            if value
        }
        if target_day is not None:
            occurrence_day = target_day
            if (
                (event_date and event_date != target_day)
                or (event_date is None and target_day.weekday() not in weekdays)
            ):
                continue
        elif event_date:
            occurrence_day = event_date
        else:
            occurrence_day = min(
                local_now.date()
                + timedelta(days=(weekday - local_now.date().weekday()) % 7)
                for weekday in weekdays
            )
        start = datetime.combine(
            occurrence_day, datetime.strptime(item["start_time"], "%H:%M").time()
        )
        end = datetime.combine(
            occurrence_day, datetime.strptime(item["end_time"], "%H:%M").time()
        )
        if not _schedule_time_matches(
            spoken_times, start.isoformat(), end.isoformat()
        ):
            continue
        candidates.append(
            {
                "title": str(item.get("course") or "Class"),
                "date": occurrence_day,
                "start": start,
                "end": end,
                "status": "class",
                "recurrence": database.normalize_recurrence(
                    item.get("recurrence")
                ),
                "tokens": _schedule_match_tokens(str(item.get("course") or "")),
            }
        )

    ranked: list[tuple[float, dict[str, Any]]] = []
    for candidate in candidates:
        tokens = candidate["tokens"]
        if not tokens:
            continue
        overlap = len(query_tokens & tokens)
        query_coverage = overlap / max(len(query_tokens), 1)
        title_coverage = overlap / len(tokens)
        if query_coverage >= 0.4 and title_coverage >= 0.35:
            ranked.append(
                (
                    query_coverage * 0.7 + title_coverage * 0.3,
                    candidate,
                )
            )
    if not ranked:
        return "ওই নামের কোনো কাজ বা ক্লাস সংরক্ষিত তালিকায় খুঁজে পেলাম না।"

    best_score = max(score for score, _item in ranked)
    matches = [
        item for score, item in ranked if abs(score - best_score) < 0.0001
    ]
    if len(matches) > 1:
        titles = " এবং ".join(str(item["title"]) for item in matches[:3])
        return (
            f"একাধিক রেকর্ড মিলে যাচ্ছে: {titles}। "
            "কোনটির সময় বা তারিখ জানতে চাও, সেটি বলো।"
        )

    item = matches[0]
    title = str(item["title"])
    status_text = {
        "pending": "পেন্ডিং",
        "incomplete": "অসম্পূর্ণ",
        "done": "সম্পন্ন",
        "completed": "সম্পন্ন",
        "class": "নিয়মিত ক্লাস",
    }.get(str(item["status"]), str(item["status"]))
    item_day = item["date"]
    is_class = item["status"] == "class"
    time_detail = ""
    if item["start"] and item["end"]:
        time_detail = _spoken_bangla_time_range_words(
            item["start"].strftime("%H:%M"),
            item["end"].strftime("%H:%M"),
        )
    if item_day is None:
        detail = "তারিখ নির্ধারিত নেই"
        if time_detail:
            detail += f", {time_detail}"
        return (
            f"হ্যাঁ, {title} ডাটাবেজে আছে; {detail} সময় নির্ধারিত আছে, "
            f"অবস্থা {status_text}।"
        )

    item_weekday = _BANGLA_WEEKDAY_NAMES[item_day.weekday()]
    date_label = _bangla_date_label(item_day)
    if target_day is None and item_day > local_now.date():
        recurrence = item.get("recurrence")
        occurrence_label = (
            f"প্রতি {item_weekday}"
            if recurrence in {"weekly", "custom_days"}
            else "প্রতিদিন"
            if recurrence == "daily"
            else date_label
        )
        item_label = "ক্লাসটি" if is_class else "কাজটি"
        time_phrase = f" {time_detail}" if time_detail else ""
        if is_class:
            scheduled_phrase = "ক্লাস রয়েছে"
        else:
            scheduled_phrase = f"কাজটি নির্ধারিত আছে, অবস্থা {status_text}"
        return (
            f"না, আজ {_BANGLA_WEEKDAY_NAMES[local_now.weekday()]} "
            f"এই {item_label} নেই—তবে {occurrence_label}{time_phrase} "
            f"পর্যন্ত তোমার {title} {scheduled_phrase}।"
        )

    if item_day != local_now.date():
        detail = date_label
        if time_detail:
            detail += f", {time_detail}"
        return (
            f"হ্যাঁ, {title} ডাটাবেজে আছে; {detail} সময় নির্ধারিত আছে, "
            f"অবস্থা {status_text}।"
        )

    day_label = f"আজ {item_weekday}"
    time_phrase = f" {time_detail}" if time_detail else ""
    if is_class:
        return (
            f"হ্যাঁ, {day_label}{time_phrase} পর্যন্ত তোমার "
            f"{title} ক্লাস রয়েছে।"
        )
    return (
        f"হ্যাঁ, {day_label}{time_phrase} পর্যন্ত তোমার {title} কাজটি "
        f"নির্ধারিত আছে, অবস্থা {status_text}।"
    )


def build_local_voice_answer(
    question: str,
    now: datetime | None = None,
) -> str:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    if _is_specific_task_lookup_question(question):
        return build_local_task_lookup_response(question, local_now)
    if _is_pending_summary_query(question):
        return build_local_pending_summary_response(local_now)
    if _is_history_question(question):
        return build_local_history_response(question, local_now)
    if is_schedule_query(question):
        return build_local_schedule_response(
            question,
            local_now,
            target_date=extract_target_date(question, local_now),
        )
    if _is_database_record_query(question):
        return _local_database_answer(question, local_now)
    return "তোমার সংরক্ষিত কাজ, সময়সূচি বা ইতিহাসের তথ্য থেকে উত্তর খুঁজে পেলাম না।"


def _speech_recognition_module() -> Any:
    try:
        import speech_recognition as sr
    except ImportError as exc:
        raise RuntimeError("SpeechRecognition is not installed.") from exc
    return sr


def _audio_meets_minimum_duration(
    audio: Any,
    minimum_duration: float = 0.9,
) -> bool:
    try:
        frame_data = audio.frame_data
        if not isinstance(frame_data, (bytes, bytearray, memoryview)):
            return True
        sample_rate = int(audio.sample_rate)
        sample_width = int(audio.sample_width)
    except AttributeError:
        return True
    except (TypeError, ValueError):
        return False
    bytes_per_second = sample_rate * sample_width
    if bytes_per_second <= 0:
        return False
    duration = len(frame_data) / bytes_per_second
    return minimum_duration <= duration <= 10.0


def _audio_passes_human_speech_gate(
    audio: Any,
    energy_threshold: int | float | None = None,
    *,
    minimum_total_duration: float = 0.9,
    minimum_active_duration: float = VOICE_MIN_ACTIVE_DURATION,
) -> bool:
    try:
        frame_data = audio.frame_data
        sample_rate = int(audio.sample_rate)
        sample_width = int(audio.sample_width)
    except AttributeError:
        return True
    except (TypeError, ValueError):
        return False
    if not isinstance(frame_data, (bytes, bytearray, memoryview)):
        return True
    if sample_rate <= 0 or sample_width not in (1, 2, 4):
        return False
    if not _audio_meets_minimum_duration(audio, minimum_total_duration):
        return False

    raw_frames = bytes(frame_data)
    if sample_width == 1:
        samples = [sample - 128 for sample in raw_frames]
    else:
        sample_format = "<h" if sample_width == 2 else "<i"
        usable_length = len(raw_frames) - len(raw_frames) % sample_width
        samples = [
            sample[0]
            for sample in struct.iter_unpack(
                sample_format, raw_frames[:usable_length]
            )
        ]
    if len(samples) < max(1, round(sample_rate * minimum_total_duration)):
        return False

    frame_size = max(1, round(sample_rate * 0.02))
    frame_rms: list[float] = []
    frame_zcr: list[float] = []
    for start in range(0, len(samples), frame_size):
        frame = samples[start : start + frame_size]
        if not frame:
            continue
        frame_rms.append(
            (sum(sample * sample for sample in frame) / len(frame)) ** 0.5
        )
        crossings = sum(
            (left < 0 <= right) or (right < 0 <= left)
            for left, right in zip(frame, frame[1:])
        )
        frame_zcr.append(crossings / max(1, len(frame) - 1))

    sorted_rms = sorted(frame_rms)
    ambient_rms = max(1.0, sorted_rms[int((len(sorted_rms) - 1) * 0.2)])
    peak_rms = max(frame_rms, default=0.0)
    try:
        threshold = float(energy_threshold)
    except (TypeError, ValueError):
        threshold = float(_mic_energy_threshold())
    active_frames = [
        index for index, rms in enumerate(frame_rms) if rms >= threshold
    ]
    active_duration = len(active_frames) * frame_size / sample_rate
    active_zcr = (
        sum(frame_zcr[index] for index in active_frames) / len(active_frames)
        if active_frames
        else 0.0
    )
    return (
        minimum_active_duration <= active_duration <= 10.0
        and peak_rms > ambient_rms * 3.5
        and 0.008 <= active_zcr <= 0.35
    )


def _is_valid_stt_transcript(transcript: str) -> bool:
    if _INVALID_TRANSCRIPT_PATTERN.search(transcript):
        return False
    normalized = transcript.casefold()
    if any(phrase in normalized for phrase in _WHISPER_NOISE_PHRASES):
        return False
    tokens: list[str] = []
    current_token = ""
    for character in normalized:
        if character.isalnum() or unicodedata.category(character).startswith("M"):
            current_token += character
        elif current_token:
            tokens.append(current_token)
            current_token = ""
    if current_token:
        tokens.append(current_token)
    previous_token = ""
    consecutive_count = 0
    for token in tokens:
        if token == previous_token:
            consecutive_count += 1
            if consecutive_count >= 3:
                return False
        else:
            previous_token = token
            consecutive_count = 1
    return True


def _recognize_google(
    audio: Any, recognizer: Any, language: str, sr: Any
) -> tuple[str | None, Exception | None]:
    try:
        transcript = recognizer.recognize_google(audio, language=language).strip()
    except sr.UnknownValueError:
        return None, None
    except sr.RequestError as exc:
        LOGGER.warning(
            "Google STT request failed (%s): %s",
            type(exc).__name__,
            str(exc),
        )
        return None, exc
    if transcript and not _is_valid_stt_transcript(transcript):
        LOGGER.warning("Discarded STT transcript containing unsupported script/noise/repetition.")
        return None, None
    return (transcript or None), None


def _recognize_with_groq(audio: Any, api_key: str) -> str:
    wav_buffer = io.BytesIO(audio.get_wav_data())
    try:
        response = requests.post(
            GROQ_TRANSCRIPT_URL,
            headers={"Authorization": f"Bearer {api_key.strip()}"},
            data={
                "model": "whisper-large-v3-turbo",
                "language": "bn",
                "temperature": 0.0,
                "prompt": (
                    "Hey Ash, schedule, class, assignment, আজকের শিডিউল, রুটিন"
                ),
            },
            files={"file": ("ash-command.wav", wav_buffer, "audio/wav")},
            timeout=(5, 45),
        )
    finally:
        wav_buffer.close()
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("Groq STT returned invalid JSON.") from exc
    transcript = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(transcript, str) or not transcript.strip():
        raise RuntimeError("Groq STT returned an empty transcript.")
    transcript = transcript.strip()
    if not _is_valid_stt_transcript(transcript):
        raise RuntimeError(
            "Groq STT returned a rejected script/noise/repetition transcript."
        )
    return transcript


def _recognize_offline(
    audio: Any, recognizer: Any, sr: Any
) -> str | None:
    try:
        transcript = recognizer.recognize_sphinx(audio).strip()
    except sr.UnknownValueError:
        return None
    except sr.RequestError as exc:
        LOGGER.debug(
            "Offline PocketSphinx is unavailable (%s): %s",
            type(exc).__name__,
            str(exc),
        )
        return None
    if transcript and not _is_valid_stt_transcript(transcript):
        LOGGER.warning(
            "Discarded offline STT transcript containing unsupported script/noise/repetition."
        )
        return None
    return transcript or None


def _get_groq_stt_key_for_fallback() -> str:
    try:
        return get_groq_stt_key()
    except RuntimeError as exc:
        LOGGER.warning(
            "Could not access optional Groq STT credentials (%s): %s",
            type(exc).__name__,
            str(exc),
        )
        return ""


def _recognize(
    audio: Any,
    recognizer: Any,
    groq_api_key: str = "",
    languages: tuple[str, ...] = ("bn-BD",),
    *,
    minimum_total_duration: float = 0.9,
    minimum_active_duration: float = VOICE_MIN_ACTIVE_DURATION,
) -> str:
    if not _audio_meets_minimum_duration(audio, minimum_total_duration):
        LOGGER.debug("Discarded audio shorter than the minimum speech duration.")
        return ""
    if not _audio_passes_human_speech_gate(
        audio,
        getattr(recognizer, "energy_threshold", None),
        minimum_total_duration=minimum_total_duration,
        minimum_active_duration=minimum_active_duration,
    ):
        LOGGER.debug("Discarded audio that did not pass the human-speech gate.")
        return ""
    sr = _speech_recognition_module()
    request_errors: list[Exception] = []
    for language in languages:
        transcript, error = _recognize_google(audio, recognizer, language, sr)
        if transcript:
            return transcript
        if error is not None:
            request_errors.append(error)

    api_key = groq_api_key or _get_groq_stt_key_for_fallback()
    if api_key:
        try:
            return _recognize_with_groq(audio, api_key)
        except (requests.RequestException, RuntimeError) as exc:
            LOGGER.warning(
                "Groq STT request failed (%s): %s",
                type(exc).__name__,
                str(exc),
            )
            request_errors.append(exc)

    offline_transcript = _recognize_offline(audio, recognizer, sr)
    if offline_transcript:
        return offline_transcript
    if request_errors:
        details = "; ".join(
            f"{type(error).__name__}: {error}" for error in request_errors
        )
        raise RuntimeError(f"Speech recognition service failed: {details}") from request_errors[-1]
    return ""


_WAKE_WORD_PATTERN = re.compile(
    r"(?<!\w)(?:hey[\s,]+ash|hi[\s,]+ash|he[\s,]+ash|"
    r"হেয়ার|হেয়ার|হেই[\s,]+অ্যাশ|হেই[\s,]+আশ|"
    r"হে[\s,]+অ্যাশ|হে[\s,]+আশ)(?!\w)",
    re.IGNORECASE,
)

VOICE_PAUSE_THRESHOLD = 1.0
VOICE_NON_SPEAKING_DURATION = 0.4
VOICE_PHRASE_TIME_LIMIT = 20
VOICE_FOLLOW_UP_TIMEOUT = 8

def extract_wake_command(text: str) -> str | None:
    match = _WAKE_WORD_PATTERN.search(text)
    if match is None:
        return None
    command = text[match.end() :].strip(" \t,.;:!?-")
    while command:
        repeated_wake = _WAKE_WORD_PATTERN.match(command)
        if repeated_wake is None:
            break
        command = command[repeated_wake.end() :].strip(" \t,.;:!?-")
    return command


def _has_wake_word(text: str) -> bool:
    return extract_wake_command(text) is not None


def _normalize_voice_control_command(text: str) -> str:
    normalized = re.sub(r"[^\w\u0980-\u09ff]+", " ", text.casefold())
    return re.sub(r"\s+", " ", normalized).strip()


def is_open_app_command(text: str) -> bool:
    normalized = _normalize_voice_control_command(text)
    wake_command = extract_wake_command(normalized)
    if wake_command is not None:
        normalized = _normalize_voice_control_command(wake_command)
    phrases = (
        "open studyflow",
        "studyflow open",
        "open study flow",
        "open interface",
        "show interface",
        "show app",
        "open app",
        "studyflow open koro",
        "interface open koro",
        "স্টাডিফ্লো ওপেন করো",
        "স্টাডি ফ্লো ওপেন করো",
        "ইন্টারফেস ওপেন করো",
        "অ্যাপ ওপেন করো",
        "অ্যাপ দেখাও",
        "সামনে আনো",
    )
    padded_command = f" {normalized} "
    return any(
        f" {phrase} " in padded_command
        for phrase in phrases
    )


def is_app_exit_command(text: str) -> bool:
    normalized = _normalize_voice_control_command(text)
    wake_command = extract_wake_command(normalized)
    if wake_command is not None:
        normalized = _normalize_voice_control_command(wake_command)
    if re.search(
        r"\b(?:do not|don t|dont|never|not)\s+(?:exit|close|quit)\b",
        normalized,
    ):
        return False
    if normalized in {
        "exit",
        "please exit",
        "exit now",
        "please exit now",
    }:
        return True
    phrases = (
        "exit app",
        "exit studyflow",
        "close app",
        "close studyflow",
        "quit app",
        "এক্সিট",
        "অ্যাপ বন্ধ করো",
        "স্টাডিফ্লো বন্ধ করো",
        "অ্যাপ ক্লোজ করো",
    )
    padded_command = f" {normalized} "
    return any(
        f" {phrase} " in padded_command
        for phrase in phrases
    )


def is_voice_dismissal_command(text: str) -> bool:
    normalized = _normalize_voice_control_command(text)
    wake_command = extract_wake_command(normalized)
    if wake_command is not None:
        normalized = _normalize_voice_control_command(wake_command)
    if normalized in {
        "stop",
        "quiet",
        "shut up",
        "বন্ধ হও",
        "থামো",
        "চুপ করো",
    }:
        return True
    return normalized in {
        "please stop",
        "please be quiet",
        "চুপ",
    }


def _is_meaningful_transcript(text: str) -> bool:
    if is_app_exit_command(text) or is_open_app_command(text):
        return True
    if is_voice_dismissal_command(text):
        return True
    if re.search(r"[\u0980-\u09ff]+-[\u0980-\u09ff]+", text):
        return False
    tokens: list[str] = []
    current_token = ""
    for character in text.casefold():
        if character.isalnum() or unicodedata.category(character).startswith("M"):
            current_token += character
        elif current_token:
            tokens.append(current_token)
            current_token = ""
    if current_token:
        tokens.append(current_token)

    # A standalone wake word only opens the follow-up capture; it is not a command.
    wake_only = _has_wake_word(text) and len(tokens) == 1
    if wake_only:
        return True

    meaningful_words = [token for token in tokens if len(token) >= 2]
    valid_vocabulary = {
        "ash", "hey", "hi", "aish", "অ্যাশ", "হেয়ার", "হেয়ার",
        "হেই", "হে",
        "রুটিন", "ক্লাস", "শিডিউল", "সিডিউল", "অ্যাসাইনমেন্ট", "কাজ",
        "সময়", "সময়", "আজ", "আজকে", "আজকের", "কাল", "আগামী",
        "আগামীকাল", "বলো", "অ্যাড", "কমপ্লিট", "ক্যানসেল", "চেঞ্জ",
        "তুমি", "আমার", "কী", "কি", "কয়টায়", "কয়টায়",
        "schedule", "schedules", "routine", "class", "classes",
        "task", "tasks", "today", "tomorrow", "what", "add", "done",
        "cancel", "change", "hello", "yes", "no", "please", "tell",
        "show", "check", "time", "when", "open", "interface", "app",
        "studyflow", "study", "flow", "close", "quit", "exit", "stop",
        "quiet", "shut",
        "স্টাডিফ্লো", "স্টাডি", "ফ্লো", "ওপেন", "ইন্টারফেস", "অ্যাপ",
        "বন্ধ", "ক্লোজ", "সামনে", "আনো",
        "হ্যাঁ", "হ্যা", "না", "হবে", "হয়েছে", "হয়েছে", "হয়ে", "গেছে",
        "আছে", "করে", "দাও", "দেখাও", "করো", "কখন", "কোথায়", "কোথায়",
        "পরের", "পরবর্তী", "পড়ব", "পড়ব", "পড়তে", "পড়তে",
    }
    return (
        len(meaningful_words) >= 2
        and any(word in valid_vocabulary for word in meaningful_words)
    )


def needs_follow_up(command: str) -> bool:
    return len(command.split()) < 2


def _recognize_wake_word(
    audio: Any, recognizer: Any, groq_api_key: str = ""
) -> str:
    if not _audio_meets_minimum_duration(audio, minimum_duration=0.35):
        LOGGER.debug("Discarded wake-word audio shorter than the minimum duration.")
        return ""
    if not _audio_passes_human_speech_gate(
        audio,
        getattr(recognizer, "energy_threshold", None),
        minimum_total_duration=0.35,
        minimum_active_duration=0.2,
    ):
        LOGGER.debug("Discarded wake-word audio that did not pass the speech gate.")
        return ""
    sr = _speech_recognition_module()
    request_errors: list[Exception] = []
    transcript, error = _recognize_google(audio, recognizer, "bn-BD", sr)
    if transcript:
        return transcript
    if error is not None:
        request_errors.append(error)

    api_key = groq_api_key or _get_groq_stt_key_for_fallback()
    if api_key:
        try:
            transcript = _recognize_with_groq(audio, api_key)
            if transcript:
                return transcript
        except (requests.RequestException, RuntimeError) as exc:
            LOGGER.warning(
                "Groq STT request failed (%s): %s",
                type(exc).__name__,
                str(exc),
            )
            request_errors.append(exc)

    offline_transcript = _recognize_offline(audio, recognizer, sr)
    if offline_transcript:
        return offline_transcript
    if request_errors:
        details = "; ".join(
            f"{type(error).__name__}: {error}" for error in request_errors
        )
        raise RuntimeError(f"Speech recognition service failed: {details}") from request_errors[-1]
    return ""


class _WakeListenerStopped(Exception):
    pass


def _apply_microphone_threshold(recognizer: Any) -> None:
    ambient_threshold = getattr(
        recognizer,
        "_ash_ambient_energy_threshold",
        recognizer.energy_threshold,
    )
    with _MIC_SENSITIVITY_LOCK:
        sensitivity = _MIC_SENSITIVITY
    recognizer.energy_threshold = max(
        650,
        int(
            max(
                float(ambient_threshold) * MICROPHONE_AMBIENT_ENERGY_MULTIPLIER,
                float(MICROPHONE_MIN_ENERGY_THRESHOLD),
            )
            / sensitivity
        ),
    )


def _calibrate_microphone(recognizer: Any, source: Any) -> None:
    recognizer.dynamic_energy_threshold = False
    recognizer.dynamic_energy_adjustment_damping = (
        VOICE_DYNAMIC_ENERGY_ADJUSTMENT_DAMPING
    )
    recognizer.dynamic_energy_ratio = VOICE_DYNAMIC_ENERGY_RATIO
    recognizer.energy_threshold = _mic_energy_threshold()
    recognizer.adjust_for_ambient_noise(source, duration=1.0)
    recognizer._ash_ambient_energy_threshold = float(recognizer.energy_threshold)
    _apply_microphone_threshold(recognizer)
    recognizer.dynamic_energy_threshold = True


def _wait_for_speech_cooldown(stop_event: threading.Event) -> bool:
    while _VOICE_SPEECH_ACTIVE.is_set():
        if stop_event.wait(0.05):
            return False
    while True:
        with _VOICE_CAPTURE_LOCK:
            remaining = _VOICE_CAPTURE_BLOCKED_UNTIL - time_module.monotonic()
        if remaining <= 0:
            return not stop_event.is_set()
        if stop_event.wait(min(remaining, 0.05)):
            return False


def _hold_to_talk_transcript(
    audio: Any,
    recognizer: Any,
) -> str:
    if not _audio_passes_human_speech_gate(
        audio,
        getattr(recognizer, "energy_threshold", None),
        minimum_total_duration=0.25,
        minimum_active_duration=0.2,
    ):
        return ""
    recognizer.operation_timeout = 8.0
    speech_recognition = _speech_recognition_module()
    try:
        transcript = recognizer.recognize_google(
            audio,
            language="bn-BD",
        ).strip()
    except speech_recognition.UnknownValueError:
        LOGGER.info("Google STT could not understand the Push-to-Talk audio.")
        return ""
    except speech_recognition.RequestError:
        LOGGER.exception("Google STT failed for the Push-to-Talk recording.")
        raise
    if not transcript or not _is_valid_stt_transcript(transcript):
        return ""
    _print_heard(transcript)
    wake_command = extract_wake_command(transcript)
    if wake_command is not None:
        transcript = wake_command
    return transcript if _is_meaningful_transcript(transcript) else ""


def record_push_to_talk(
    hold_down: threading.Event,
    duration: Callable[[], float],
) -> str:
    if not hold_down.is_set():
        return ""
    import pyaudio

    speech_recognition = _speech_recognition_module()
    recognizer = speech_recognition.Recognizer()
    recognizer.energy_threshold = _mic_energy_threshold()
    recognizer.operation_timeout = 8.0
    sample_rate = 16000
    sample_width = 2
    frames_per_buffer = 1024
    read_size = 256
    maximum_reads = sample_rate * 15 // read_size
    frames: list[bytes] = []
    audio_interface = pyaudio.PyAudio()
    stream: Any | None = None
    print("[Ash PTT] Recording started...", flush=True)
    try:
        stream = audio_interface.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=sample_rate,
            input=True,
            frames_per_buffer=frames_per_buffer,
        )
        while hold_down.is_set():
            frame = stream.read(read_size, exception_on_overflow=False)
            if len(frames) < maximum_reads:
                frames.append(frame)
    finally:
        if stream is not None:
            try:
                stream.stop_stream()
            except Exception:
                LOGGER.warning(
                    "Could not stop the Push-to-Talk audio stream.",
                    exc_info=True,
                )
            try:
                stream.close()
            except Exception:
                LOGGER.warning(
                    "Could not close the Push-to-Talk audio stream.",
                    exc_info=True,
                )
        try:
            audio_interface.terminate()
        except Exception:
            LOGGER.warning(
                "Could not terminate the Push-to-Talk audio interface.",
                exc_info=True,
            )

    captured_seconds = len(frames) * read_size / sample_rate
    print(
        f"[Ash PTT] Captured {captured_seconds:.1f}s of audio, transcribing...",
        flush=True,
    )
    if duration() < 0.25 or captured_seconds < 0.25:
        return ""
    audio = speech_recognition.AudioData(
        b"".join(frames),
        sample_rate,
        sample_width,
    )
    return _hold_to_talk_transcript(audio, recognizer)


def _capture_hold_to_talk(
    source: Any,
    recognizer: Any,
    hold_down: threading.Event,
    microphone_lock: threading.Lock,
    stop_event: threading.Event,
    duration: Callable[[], float],
) -> str:
    if duration() < 0.25 or not hold_down.is_set():
        return ""
    try:
        sample_rate = int(source.SAMPLE_RATE)
        sample_width = int(source.SAMPLE_WIDTH)
        chunk_size = int(source.CHUNK)
    except (AttributeError, TypeError, ValueError):
        LOGGER.warning("Hold-to-talk microphone source is unavailable.")
        return ""
    if sample_rate <= 0 or sample_width not in (1, 2, 4) or chunk_size <= 0:
        LOGGER.warning("Hold-to-talk received invalid microphone parameters.")
        return ""

    frames: list[bytes] = []
    maximum_duration = float(VOICE_PHRASE_TIME_LIMIT)
    with microphone_lock:
        while (
            hold_down.is_set()
            and not stop_event.is_set()
            and len(frames) * chunk_size / sample_rate < maximum_duration
        ):
            try:
                frame = source.stream.read(chunk_size)
            except _WakeListenerStopped:
                return ""
            if not isinstance(frame, (bytes, bytearray)):
                continue
            frames.append(bytes(frame))
    if stop_event.is_set() or duration() < 0.25 or not frames:
        return ""

    audio = _speech_recognition_module().AudioData(
        b"".join(frames),
        sample_rate,
        sample_width,
    )
    return _hold_to_talk_transcript(audio, recognizer)


class _StopAwareStream:
    def __init__(self, stream: Any, stop_event: threading.Event) -> None:
        self._stream = stream
        self._stop_event = stop_event
        self._lock = threading.Lock()
        self._closed = False

    def read(self, size: int) -> bytes:
        with self._lock:
            if self._closed or self._stop_event.is_set():
                raise _WakeListenerStopped()
            return self._stream.read(size)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._stream.close()
            except Exception:
                LOGGER.exception("Could not close the active microphone stream.")


def stop_wake_listener() -> None:
    with _ACTIVE_WAKE_STREAM_LOCK:
        stream = _ACTIVE_WAKE_STREAM
    if stream is not None:
        stream.close()


def _print_heard(transcript: str) -> None:
    try:
        print(f"[Ash Heard]: {transcript}", flush=True)
    except UnicodeEncodeError:
        safe_transcript = transcript.encode("ascii", "backslashreplace").decode("ascii")
        print(f"[Ash Heard]: {safe_transcript}", flush=True)


def _listen_for_wake_word_impl(
    stop_event: threading.Event,
    busy_event: threading.Event,
    microphone_lock: threading.Lock,
    on_wake: Any,
    on_error: Any,
    on_heard: Any | None = None,
    direct_mode_enabled: Callable[[], bool] | None = None,
    on_listening: Callable[[], None] | None = None,
    listener_enabled: Callable[[], bool] | None = None,
    hold_to_talk_down: threading.Event | None = None,
    hold_to_talk_pending: threading.Event | None = None,
    hold_to_talk_duration: Callable[[], float] | None = None,
    on_hold_to_talk_finished: Callable[[bool], None] | None = None,
) -> None:
    global _ACTIVE_WAKE_STREAM
    try:
        import speech_recognition as sr
    except ImportError as exc:
        on_error(
            "Wake-word listening is unavailable. Install SpeechRecognition with its audio extra."
        )
        return

    recognizer = sr.Recognizer()
    recognizer.pause_threshold = VOICE_PAUSE_THRESHOLD
    recognizer.non_speaking_duration = VOICE_NON_SPEAKING_DURATION
    recognizer.energy_threshold = _mic_energy_threshold()
    recognizer.dynamic_energy_threshold = False
    recognizer.dynamic_energy_adjustment_damping = (
        VOICE_DYNAMIC_ENERGY_ADJUSTMENT_DAMPING
    )
    recognizer.dynamic_energy_ratio = VOICE_DYNAMIC_ENERGY_RATIO
    wake_stream: _StopAwareStream | None = None
    try:
        with _MICROPHONE_SESSION_LOCK:
            with sr.Microphone(sample_rate=16000) as source:
                wake_stream = _StopAwareStream(source.stream, stop_event)
                source.stream = wake_stream
                with _ACTIVE_WAKE_STREAM_LOCK:
                    _ACTIVE_WAKE_STREAM = wake_stream
                if on_listening is not None:
                    on_listening()
                _calibrate_microphone(recognizer, source)
                recalibrate_at = time_module.monotonic() + 30.0

                def process_transcript(
                    transcript: str,
                    *,
                    hold_to_talk: bool = False,
                ) -> None:
                    if not transcript or not _is_meaningful_transcript(transcript):
                        return
                    _print_heard(transcript)
                    if on_heard is not None:
                        on_heard(transcript)
                    if hold_to_talk or _has_wake_word(transcript):
                        busy_event.set()
                        on_wake(source, recognizer, transcript)

                while not stop_event.is_set():
                    if listener_enabled is not None and not listener_enabled():
                        busy_event.wait(0.1)
                        continue
                    if busy_event.wait(0.1):
                        if (
                            hold_to_talk_pending is not None
                            and hold_to_talk_pending.is_set()
                            and hold_to_talk_down is not None
                            and hold_to_talk_down.is_set()
                            and hold_to_talk_duration is not None
                        ):
                            try:
                                transcript = _capture_hold_to_talk(
                                    source,
                                    recognizer,
                                    hold_to_talk_down,
                                    microphone_lock,
                                    stop_event,
                                    hold_to_talk_duration,
                                )
                            except Exception:
                                LOGGER.exception(
                                    "Hold-to-talk microphone capture failed."
                                )
                                transcript = ""
                            hold_to_talk_pending.clear()
                            if on_hold_to_talk_finished is not None:
                                on_hold_to_talk_finished(bool(transcript))
                            process_transcript(transcript, hold_to_talk=True)
                        elif (
                            hold_to_talk_pending is not None
                            and hold_to_talk_pending.is_set()
                            and hold_to_talk_down is not None
                            and not hold_to_talk_down.is_set()
                        ):
                            hold_to_talk_pending.clear()
                            if on_hold_to_talk_finished is not None:
                                on_hold_to_talk_finished(False)
                        else:
                            busy_event.wait(0.05)
                        continue
                    if (
                        hold_to_talk_pending is not None
                        and hold_to_talk_pending.is_set()
                        and hold_to_talk_down is not None
                        and hold_to_talk_down.is_set()
                        and hold_to_talk_duration is not None
                    ):
                        try:
                            transcript = _capture_hold_to_talk(
                                source,
                                recognizer,
                                hold_to_talk_down,
                                microphone_lock,
                                stop_event,
                                hold_to_talk_duration,
                            )
                        except Exception:
                            LOGGER.exception(
                                "Hold-to-talk microphone capture failed."
                            )
                            transcript = ""
                        hold_to_talk_pending.clear()
                        if on_hold_to_talk_finished is not None:
                            on_hold_to_talk_finished(bool(transcript))
                        process_transcript(transcript, hold_to_talk=True)
                        continue
                    if (
                        hold_to_talk_pending is not None
                        and hold_to_talk_pending.is_set()
                        and hold_to_talk_down is not None
                        and not hold_to_talk_down.is_set()
                        and hold_to_talk_duration is not None
                        and hold_to_talk_duration() < 0.25
                    ):
                        hold_to_talk_pending.clear()
                        if on_hold_to_talk_finished is not None:
                            on_hold_to_talk_finished(False)
                        continue
                    if time_module.monotonic() >= recalibrate_at:
                        _calibrate_microphone(recognizer, source)
                        recalibrate_at = time_module.monotonic() + 30.0
                    if (
                        (
                            hold_to_talk_pending is None
                            or not hold_to_talk_pending.is_set()
                        )
                        and not _wait_for_speech_cooldown(stop_event)
                    ):
                        break
                    _apply_microphone_threshold(recognizer)
                    try:
                        with microphone_lock:
                            if (
                                stop_event.is_set()
                                or busy_event.is_set()
                                or (
                                    listener_enabled is not None
                                    and not listener_enabled()
                                )
                            ):
                                continue
                            audio = recognizer.listen(
                                source,
                                timeout=0.25,
                                phrase_time_limit=VOICE_PHRASE_TIME_LIMIT,
                            )
                    except sr.WaitTimeoutError:
                        if (
                            hold_to_talk_pending is not None
                            and hold_to_talk_pending.is_set()
                            and hold_to_talk_down is not None
                            and not hold_to_talk_down.is_set()
                        ):
                            hold_to_talk_pending.clear()
                            if on_hold_to_talk_finished is not None:
                                on_hold_to_talk_finished(False)
                        continue
                    except _WakeListenerStopped:
                        if stop_event.is_set():
                            break
                        raise
                    except Exception as exc:
                        if stop_event.is_set():
                            break
                        LOGGER.exception("Microphone audio capture failed.")
                        on_error(
                            f"Microphone audio capture failed "
                            f"({type(exc).__name__}): {exc}"
                        )
                        return
                    if (
                        stop_event.is_set()
                        or busy_event.is_set()
                        or (
                            listener_enabled is not None
                            and not listener_enabled()
                        )
                    ):
                        continue
                    if (
                        hold_to_talk_pending is not None
                        and hold_to_talk_pending.is_set()
                        and hold_to_talk_duration is not None
                    ):
                        try:
                            transcript = (
                                _hold_to_talk_transcript(audio, recognizer)
                                if hold_to_talk_duration() >= 0.25
                                else ""
                            )
                        except Exception:
                            LOGGER.exception(
                                "Hold-to-talk transcription failed."
                            )
                            transcript = ""
                        hold_to_talk_pending.clear()
                        if on_hold_to_talk_finished is not None:
                            on_hold_to_talk_finished(bool(transcript))
                        process_transcript(transcript, hold_to_talk=True)
                        continue
                    if not _audio_passes_human_speech_gate(
                        audio,
                        recognizer.energy_threshold,
                        minimum_total_duration=0.35,
                        minimum_active_duration=0.2,
                    ):
                        _calibrate_microphone(recognizer, source)
                        recalibrate_at = time_module.monotonic() + 30.0
                        continue
                    try:
                        transcript = _recognize_wake_word(audio, recognizer)
                    except RuntimeError as exc:
                        LOGGER.warning(
                            "Ash transcription failed (%s): %s",
                            type(exc).__name__,
                            str(exc),
                        )
                        if on_heard is not None:
                            on_heard(f"Transcription failed: {exc}")
                        continue
                    if not transcript or not _has_wake_word(transcript):
                        continue
                    process_transcript(transcript)
    except _WakeListenerStopped:
        if not stop_event.is_set():
            LOGGER.warning("Microphone stream stopped unexpectedly.")
            on_error("Microphone stream stopped unexpectedly.")
    except Exception as exc:
        if not stop_event.is_set():
            LOGGER.exception("Could not initialize or use the microphone.")
            on_error(f"Microphone access failed ({type(exc).__name__}): {exc}")
    finally:
        with _ACTIVE_WAKE_STREAM_LOCK:
            if _ACTIVE_WAKE_STREAM is wake_stream:
                _ACTIVE_WAKE_STREAM = None


def listen_for_wake_word(
    stop_event: threading.Event,
    busy_event: threading.Event,
    microphone_lock: threading.Lock,
    on_wake: Any,
    on_error: Any,
    on_heard: Any | None = None,
    direct_mode_enabled: Callable[[], bool] | None = None,
    on_listening: Callable[[], None] | None = None,
    listener_enabled: Callable[[], bool] | None = None,
    hold_to_talk_down: threading.Event | None = None,
    hold_to_talk_pending: threading.Event | None = None,
    hold_to_talk_duration: Callable[[], float] | None = None,
    on_hold_to_talk_finished: Callable[[bool], None] | None = None,
) -> None:
    if not _WAKE_LISTENER_LOCK.acquire(blocking=False):
        LOGGER.warning("Ignoring duplicate Ash wake-listener request.")
        return
    try:
        _listen_for_wake_word_impl(
            stop_event,
            busy_event,
            microphone_lock,
            on_wake,
            on_error,
            on_heard,
            direct_mode_enabled,
            on_listening,
            listener_enabled,
            hold_to_talk_down,
            hold_to_talk_pending,
            hold_to_talk_duration,
            on_hold_to_talk_finished,
        )
    finally:
        _WAKE_LISTENER_LOCK.release()


def listen_after_wake(
    source: Any,
    recognizer: Any,
    stop_event: threading.Event,
) -> str:
    if not _wait_for_speech_cooldown(stop_event):
        return ""
    recognizer.pause_threshold = VOICE_PAUSE_THRESHOLD
    recognizer.non_speaking_duration = VOICE_NON_SPEAKING_DURATION
    sr = _speech_recognition_module()
    try:
        audio = recognizer.listen(
            source,
            timeout=VOICE_FOLLOW_UP_TIMEOUT,
            phrase_time_limit=VOICE_PHRASE_TIME_LIMIT,
        )
    except sr.WaitTimeoutError:
        return ""
    if stop_event.is_set():
        return ""
    transcript = _recognize(
        audio, recognizer, _get_groq_stt_key_for_fallback()
    ).strip()
    wake_command = extract_wake_command(transcript)
    if wake_command is not None:
        transcript = wake_command
    return transcript if _is_meaningful_transcript(transcript) else ""


def listen_for_task_checkin(
    stop_event: threading.Event,
    timeout: float = 15.0,
) -> str:
    if stop_event.is_set():
        return ""
    if not _wait_for_speech_cooldown(stop_event):
        return ""
    sr = _speech_recognition_module()
    recognizer = sr.Recognizer()
    recognizer.pause_threshold = VOICE_PAUSE_THRESHOLD
    recognizer.non_speaking_duration = VOICE_NON_SPEAKING_DURATION
    try:
        with _MICROPHONE_SESSION_LOCK:
            with sr.Microphone(sample_rate=16000) as source:
                _calibrate_microphone(recognizer, source)
                audio = recognizer.listen(
                    source,
                    timeout=timeout,
                    phrase_time_limit=VOICE_PHRASE_TIME_LIMIT,
                )
    except sr.WaitTimeoutError:
        return ""
    except Exception as exc:
        LOGGER.exception("Task check-in microphone capture failed.")
        raise RuntimeError(
            f"Task check-in microphone access failed ({type(exc).__name__}): {exc}"
        ) from exc
    if stop_event.is_set():
        return ""
    return _recognize(
        audio,
        recognizer,
        _get_groq_stt_key_for_fallback(),
        languages=("bn-BD", "en-US"),
    ).strip()


def classify_task_completion(transcript: str) -> bool | None:
    normalized = transcript.casefold().strip()
    if not normalized:
        return None
    negative_phrases = (
        "না",
        "হয়নি",
        "হয়নি",
        "হয় নাই",
        "হয় নাই",
        "শেষ হয়নি",
        "শেষ হয়নি",
        "not yet",
        "not done",
        "not finished",
        "not completed",
        "no",
    )
    if any(phrase in normalized for phrase in negative_phrases):
        return False
    if any(
        phrase in normalized
        for phrase in (
            "হ্যাঁ",
            "হ্যা",
            "হয়ে গেছে",
            "হয়ে গেছে",
            "সম্পন্ন",
            "কমপ্লিট",
        )
    ) or re.search(r"\b(?:yes|yeah|yep|done|finished|completed)\b", normalized):
        return True
    return None


def parse_duration_minutes(transcript: str) -> int | None:
    normalized = transcript.casefold().translate(
        str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
    )
    if any(
        phrase in normalized
        for phrase in ("half an hour", "half hour", "আধা ঘণ্টা", "আধা ঘন্টা")
    ):
        return 30
    if "দেড় ঘণ্টা" in normalized or "দেড় ঘন্টা" in normalized:
        return 90
    if "আড়াই ঘণ্টা" in normalized or "আড়াই ঘন্টা" in normalized:
        return 150

    number_words = {
        "এক": 1,
        "একটি": 1,
        "দুই": 2,
        "দু": 2,
        "তিন": 3,
        "চার": 4,
        "পাঁচ": 5,
        "দশ": 10,
        "পনেরো": 15,
        "বিশ": 20,
        "ত্রিশ": 30,
        "চল্লিশ": 40,
        "পঞ্চাশ": 50,
    }
    unit_pattern = r"(?:minutes?|mins?|মিনিট|hours?|hrs?|ঘণ্টা|ঘন্টা)"
    match = re.search(
        rf"(?P<amount>\d+(?:\.\d+)?)\s*(?P<unit>{unit_pattern})",
        normalized,
    )
    amount: float | None = None
    unit = ""
    if match is not None:
        amount = float(match.group("amount"))
        unit = match.group("unit")
    else:
        for word, value in number_words.items():
            match = re.search(
                rf"(?<!\w){re.escape(word)}\s*(?P<unit>{unit_pattern})",
                normalized,
            )
            if match is not None:
                amount = float(value)
                unit = match.group("unit")
                break
    if amount is None:
        return None
    minutes = (
        round(amount * 60)
        if unit.startswith(("hour", "hr", "ঘণ্টা", "ঘন্টা"))
        else round(amount)
    )
    if not 1 <= minutes <= 10080:
        return None
    return minutes


def play_listening_chime() -> None:
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_OK)
    except (ImportError, RuntimeError):
        LOGGER.debug("Could not play the listening chime.", exc_info=True)


def _speak_reply(text: str, stop_event: threading.Event) -> None:
    clean_text = prepare_text_for_tts(_clean_tts_text(text))
    if not clean_text:
        return
    has_bangla = re.search(r"[\u0980-\u09ff]", clean_text) is not None
    settings = database.get_settings()
    voice_preference = settings.get(
        "assistant_voice",
        DEFAULT_ASSISTANT_VOICE,
    )
    if voice_preference not in {
        VOICE_TANISHAA,
        VOICE_NABANITA,
        VOICE_ELEVENLABS,
    }:
        voice_preference = DEFAULT_ASSISTANT_VOICE
    if voice_preference == VOICE_ELEVENLABS:
        try:
            elevenlabs_key = get_elevenlabs_api_key()
        except RuntimeError:
            LOGGER.warning(
                "ElevenLabs credentials are unavailable; using Edge TTS instead.",
                exc_info=True,
            )
            elevenlabs_key = ""
        if elevenlabs_key:
            voice_id = settings.get(
                "elevenlabs_voice_id",
                DEFAULT_ELEVENLABS_VOICE_ID,
            ).strip()
            try:
                _speak_with_elevenlabs(
                    clean_text,
                    voice_id,
                    elevenlabs_key,
                    stop_event,
                    prepared=True,
                )
                return
            except Exception:
                if stop_event.is_set():
                    return
                LOGGER.warning(
                    "ElevenLabs speech failed; falling back to Nabanita.",
                    exc_info=True,
                )
        else:
            LOGGER.warning(
                "ElevenLabs is selected but no API key is configured; "
                "using Nabanita instead."
            )
        voice_preference = VOICE_NABANITA
    try:
        _speak_with_edge_tts(
            clean_text,
            stop_event,
            voice_preference,
            prepared=True,
        )
        return
    except asyncio.TimeoutError:
        if stop_event.is_set():
            return
        LOGGER.warning(
            "edge-TTS speech timed out; trying Google Translate TTS."
        )
    except Exception:
        if stop_event.is_set():
            return
        LOGGER.warning(
            "edge-TTS speech failed; trying Google Translate TTS.",
            exc_info=True,
        )

    try:
        _speak_with_google_tts(
            clean_text,
            "bn" if has_bangla else "en",
            stop_event,
        )
        return
    except Exception:
        if stop_event.is_set():
            return
        LOGGER.warning(
            "Google Translate TTS failed; trying offline speech.",
            exc_info=True,
        )

    if stop_event.is_set():
        return
    offline_text = (
        "I have displayed your schedule on screen"
        if has_bangla
        else clean_text
    )
    try:
        _speak_offline(offline_text, stop_event)
    except Exception:
        LOGGER.exception("All available speech fallbacks failed.")


def speak_reply(text: str, stop_event: threading.Event) -> None:
    global _VOICE_CAPTURE_BLOCKED_UNTIL
    if not _SPEAK_REPLY_LOCK.acquire(blocking=False):
        LOGGER.warning("Ignoring a duplicate Ash speech request.")
        return
    try:
        stop_speech()
        _VOICE_SPEECH_ACTIVE.set()
        try:
            _speak_reply(text, stop_event)
        finally:
            with _VOICE_CAPTURE_LOCK:
                _VOICE_CAPTURE_BLOCKED_UNTIL = time_module.monotonic() + 1.2
            _VOICE_SPEECH_ACTIVE.clear()
    finally:
        _SPEAK_REPLY_LOCK.release()


def initialize_audio() -> bool:
    try:
        import pygame
    except ImportError:
        LOGGER.warning("Pygame is unavailable; assistant audio cannot be initialized.")
        return False
    try:
        if not pygame.mixer.get_init():
            pygame.mixer.init(frequency=24000)
    except pygame.error:
        LOGGER.warning("Could not initialize the assistant audio mixer.", exc_info=True)
        return False
    return True


def speak_offline(text: str, stop_event: threading.Event) -> None:
    _speak_offline(text, stop_event)


def select_female_pyttsx3_voice(engine: Any) -> bool:
    voices = engine.getProperty("voices") or []
    preferred_terms = (
        "female",
        "zira",
        "hazel",
        "aria",
        "heera",
        "samantha",
        "tessa",
        "susan",
    )
    for voice in voices:
        identity = " ".join(
            str(getattr(voice, field, "") or "")
            for field in ("name", "id")
        ).casefold()
        voice_id = getattr(voice, "id", None)
        if voice_id and any(term in identity for term in preferred_terms):
            engine.setProperty("voice", voice_id)
            return True
    return False


_EMOJI_CODEPOINT_RANGES = (
    (0x2300, 0x23FF),
    (0x2600, 0x27BF),
    (0x2B00, 0x2BFF),
    (0x1F000, 0x1FAFF),
    (0xFE0E, 0xFE0F),
    (0x20E3, 0x20E3),
)


def _clean_tts_text(text: str) -> str:
    cleaned_characters: list[str] = []
    for character in text:
        category = unicodedata.category(character)
        codepoint = ord(character)
        if any(start <= codepoint <= end for start, end in _EMOJI_CODEPOINT_RANGES):
            continue
        if category == "Cc":
            cleaned_characters.append("\n" if character in "\r\n" else " ")
        elif category.startswith("C"):
            continue
        else:
            cleaned_characters.append(character)

    cleaned = (
        "".join(cleaned_characters)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    cleaned = re.sub(r"[^\S\n]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    return cleaned.strip()


_DIGITAL_TIME_PATTERN = re.compile(
    r"(?<![0-9০-৯])(?P<hour>[0-9০-৯]{1,2}):(?P<minute>[0-9০-৯]{2})"
    r"(?:\s*(?P<meridiem>AM|PM))?(?!\d)",
    re.IGNORECASE,
)
_TIME_TOKEN = r"[0-9০-৯]{1,2}:[0-9০-৯]{2}(?:\s*(?:AM|PM))?"
_DIGITAL_TIME_RANGE_PATTERN = re.compile(
    rf"(?P<start>{_TIME_TOKEN})\s*(?:[–—-]|\bto\b)\s*"
    rf"(?P<end>{_TIME_TOKEN})",
    re.IGNORECASE,
)
_BANGLA_DIGIT_TRANSLATION = str.maketrans(
    "0123456789",
    "০১২৩৪৫৬৭৮৯",
)
_BANGLA_HOUR_WORDS = {
    1: "একটা",
    2: "দুটো",
    3: "তিনটে",
    4: "চারটে",
    5: "পাঁচটা",
    6: "ছয়টা",
    7: "সাতটা",
    8: "আটটা",
    9: "নয়টা",
    10: "দশটা",
    11: "এগারোটা",
    12: "বারোটা",
}
_BANGLA_MINUTE_WORDS = (
    "",
    "এক",
    "দুই",
    "তিন",
    "চার",
    "পাঁচ",
    "ছয়",
    "সাত",
    "আট",
    "নয়",
    "দশ",
    "এগারো",
    "বারো",
    "তেরো",
    "চৌদ্দ",
    "পনেরো",
    "ষোলো",
    "সতেরো",
    "আঠারো",
    "উনিশ",
    "বিশ",
    "একুশ",
    "বাইশ",
    "তেইশ",
    "চব্বিশ",
    "পঁচিশ",
    "ছাব্বিশ",
    "সাতাশ",
    "আটাশ",
    "ঊনত্রিশ",
    "ত্রিশ",
    "একত্রিশ",
    "বত্রিশ",
    "তেত্রিশ",
    "চৌত্রিশ",
    "পঁয়ত্রিশ",
    "ছত্রিশ",
    "সাঁইত্রিশ",
    "আটত্রিশ",
    "উনচল্লিশ",
    "চল্লিশ",
    "একচল্লিশ",
    "বিয়াল্লিশ",
    "তেতাল্লিশ",
    "চুয়াল্লিশ",
    "পঁয়তাল্লিশ",
    "ছেচল্লিশ",
    "সাতচল্লিশ",
    "আটচল্লিশ",
    "ঊনপঞ্চাশ",
    "পঞ্চাশ",
    "একান্ন",
    "বাহান্ন",
    "তিপ্পান্ন",
    "চুয়ান্ন",
    "পঞ্চান্ন",
    "ছাপ্পান্ন",
    "সাতান্ন",
    "আটান্ন",
    "ঊনষাট",
)
_BANGLA_HOUR_UNIT_PATTERN = re.compile(
    r"(?<![0-9০-৯])(?P<hour>[0-9০-৯]{1,2})\s*"
    r"(?P<unit>টার|টা)(?![\u0980-\u09ff])"
)
_PHONETIC_TTS_REPLACEMENTS = (
    (
        r"\bComputer Vision and Image Processing\b",
        "কম্পিউটার ভিশন অ্যান্ড ইমেজ প্রসেসিং",
    ),
    (
        r"\bInformation Security and Control\b",
        "ইনফরমেশন সিকিউরিটি অ্যান্ড কন্ট্রোল",
    ),
    (r"\bArtificial Intelligence\b", "আর্টিফিশিয়াল ইন্টেলিজেন্স"),
    (r"\bMachine Learning\b", "মেশিন লার্নিং"),
    (r"\bCompiler Design\b", "কম্পাইলার ডিজাইন"),
    (r"\bLaboratory\b", "ল্যাবরেটরি"),
    (r"\bAssignment\b", "অ্যাসাইনমেন্ট"),
    (r"\bSchedule\b", "শিডিউল"),
    (r"\bFixed\b", "ফিক্সড"),
    (r"\bLab\b", "ল্যাব"),
    (r"\bSir\b", "স্যার"),
    (r"\bAI\b", "এ আই"),
    (r"\bMa(?:['’]am|am)\b", "ম্যাম"),
)


def _bangla_time_parts(value: str) -> tuple[str, int, int] | None:
    match = _DIGITAL_TIME_PATTERN.fullmatch(value.strip())
    if match is None:
        return None

    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    meridiem = (match.group("meridiem") or "").upper()
    if minute > 59 or (meridiem and not 1 <= hour <= 12):
        return None
    if not meridiem and hour > 23:
        return None
    hour_24 = (
        (hour % 12) + (12 if meridiem == "PM" else 0)
        if meridiem
        else hour
    )
    hour_12 = hour_24 % 12 or 12
    if 5 <= hour_24 < 12:
        daypart = "সকাল"
    elif 12 <= hour_24 < 16:
        daypart = "দুপুর"
    elif 16 <= hour_24 < 18:
        daypart = "বিকেল"
    elif 18 <= hour_24 < 20:
        daypart = "সন্ধ্যা"
    else:
        daypart = "রাত"
    return daypart, hour_12, minute


def _format_bangla_time(
    parts: tuple[str, int, int],
    *,
    include_daypart: bool = True,
) -> str:
    daypart, hour, minute = parts
    bangla_hour = str(hour).translate(_BANGLA_DIGIT_TRANSLATION)
    phrase = f"{bangla_hour}টা"
    if minute:
        bangla_minute = str(minute).translate(_BANGLA_DIGIT_TRANSLATION)
        phrase += f" {bangla_minute} মিনিট"
    return f"{daypart} {phrase}" if include_daypart else phrase


def _spoken_bangla_time(value: str) -> str:
    parts = _bangla_time_parts(value)
    if parts is None:
        return value
    daypart, hour, minute = parts
    bangla_hour = str(hour).translate(_BANGLA_DIGIT_TRANSLATION)
    phrase = f"{bangla_hour}টা"
    if minute:
        bangla_minute = str(minute).translate(_BANGLA_DIGIT_TRANSLATION)
        phrase += f" {bangla_minute} মিনিট"
    return f"{daypart} {phrase}"


def _spoken_bangla_time_range(start: str, end: str) -> str:
    start_parts = _bangla_time_parts(start)
    end_parts = _bangla_time_parts(end)
    if start_parts is None or end_parts is None:
        return f"{start} থেকে {end}"
    return (
        f"{_spoken_bangla_time(start)} থেকে "
        f"{_format_bangla_time(end_parts, include_daypart=start_parts[0] != end_parts[0])}"
    )


def _spoken_bangla_time_range_words(start: str, end: str) -> str:
    start_parts = _bangla_time_parts(start)
    end_parts = _bangla_time_parts(end)
    if start_parts is None or end_parts is None:
        return f"{start} থেকে {end}"

    def format_time(
        parts: tuple[str, int, int],
        *,
        include_daypart: bool,
    ) -> str:
        daypart, hour, minute = parts
        phrase = _BANGLA_HOUR_WORDS[hour]
        if minute:
            phrase += f" {_BANGLA_MINUTE_WORDS[minute]} মিনিট"
        return f"{daypart} {phrase}" if include_daypart else phrase

    return (
        f"{format_time(start_parts, include_daypart=True)} থেকে "
        f"{format_time(end_parts, include_daypart=start_parts[0] != end_parts[0])}"
    )


def _spoken_english_time(value: str) -> str:
    match = _DIGITAL_TIME_PATTERN.fullmatch(value.strip())
    if match is None:
        return value

    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    meridiem = (match.group("meridiem") or "").upper()
    if minute > 59 or (meridiem and not 1 <= hour <= 12):
        return value
    if not meridiem and hour > 23:
        return value
    if meridiem:
        hour_24 = (hour % 12) + (12 if meridiem == "PM" else 0)
    else:
        hour_24 = hour
        meridiem = "PM" if hour_24 >= 12 else "AM"
    hour_12 = hour_24 % 12 or 12
    minute_text = f" {minute:02d}" if minute else ""
    return f"{hour_12}{minute_text} {meridiem}"


def prepare_text_for_tts(
    text: str,
    *,
    spoken_hour_words: bool = True,
) -> str:
    """Make assistant text easier for the selected neural voice to pronounce."""
    text = clean_bangla_response(text)
    has_bangla = re.search(r"[\u0980-\u09ff]", text) is not None
    prepared = text.replace("\r\n", "\n").replace("\r", "\n")

    def replace_time_range(match: re.Match[str]) -> str:
        start, end = match.group("start"), match.group("end")
        if has_bangla:
            return _spoken_bangla_time_range(start, end)
        return f"{_spoken_english_time(start)} to {_spoken_english_time(end)}"

    prepared = _DIGITAL_TIME_RANGE_PATTERN.sub(replace_time_range, prepared)
    if has_bangla:
        prepared = _DIGITAL_TIME_PATTERN.sub(
            lambda match: _spoken_bangla_time(match.group(0)),
            prepared,
        )
        prepared = re.sub(
            r"(?<=[\u0980-\u09ff])\.(?=\s|$)",
            "।",
            prepared,
        )
    else:
        prepared = _DIGITAL_TIME_PATTERN.sub(
            lambda match: _spoken_english_time(match.group(0)),
            prepared,
        )

    prepared = prepared.replace("\n", ", ")
    prepared = re.sub(r"[#:/|*–—()\-]+", ", ", prepared)
    prepared = re.sub(r"\s*,\s*", ", ", prepared)
    prepared = re.sub(r"(?:,\s*){2,}", ", ", prepared)
    if has_bangla:
        for pattern, replacement in _PHONETIC_TTS_REPLACEMENTS:
            prepared = re.sub(pattern, replacement, prepared, flags=re.IGNORECASE)
        if spoken_hour_words:

            def replace_bangla_hour(match: re.Match[str]) -> str:
                hour_digits = match.group("hour").translate(
                    _ASCII_DIGIT_TRANSLATION
                )
                hour = int(hour_digits)
                spoken_hour = _BANGLA_HOUR_WORDS.get(hour)
                if spoken_hour is None:
                    return match.group(0)
                if match.group("unit") == "টার":
                    return f"{spoken_hour}র"
                return spoken_hour

            prepared = _BANGLA_HOUR_UNIT_PATTERN.sub(
                replace_bangla_hour,
                prepared,
            )
    prepared = re.sub(r"\s+([,।.!?])", r"\1", prepared)
    prepared = re.sub(r"([,।.!?])(?=\S)", r"\1 ", prepared)
    prepared = prepared.strip(" ,")
    if has_bangla and prepared and prepared[-1] not in "।?!":
        prepared += "।"
    if has_bangla:
        prepared = re.sub(r"\.{2,}", "।", prepared)
    prepared = re.sub(r"\s+", " ", prepared).strip()
    if has_bangla:
        prepared = re.sub(
            r"\b(সকাল|দুপুর|বিকেল|সন্ধ্যা|রাত)\s+\1\b",
            r"\1",
            prepared,
        )
    return prepared


def _speak_with_edge_tts(
    text: str,
    stop_event: threading.Event,
    voice_preference: str = DEFAULT_ASSISTANT_VOICE,
    *,
    prepared: bool = False,
) -> None:
    import edge_tts

    clean_text = text if prepared else prepare_text_for_tts(_clean_tts_text(text))
    if not clean_text or stop_event.is_set():
        return
    has_bangla = re.search(r"[\u0980-\u09ff]", clean_text) is not None
    voice = voice_preference if has_bangla else "en-US-AriaNeural"
    if voice not in {VOICE_TANISHAA, VOICE_NABANITA}:
        voice = DEFAULT_ASSISTANT_VOICE if has_bangla else "en-US-AriaNeural"
    alternate_voice = (
        VOICE_NABANITA if voice == VOICE_TANISHAA else VOICE_TANISHAA
    )
    no_audio_received = getattr(
        getattr(edge_tts, "exceptions", None),
        "NoAudioReceived",
        None,
    )

    async def synthesize(
        path: str, selected_voice: str, chunk: str
    ) -> None:
        is_question = chunk.rstrip().endswith("?")
        try:
            await asyncio.wait_for(
                edge_tts.Communicate(
                    chunk,
                    selected_voice,
                    rate="-4%" if is_question else "-6%",
                    pitch="+8Hz" if is_question else "+5Hz",
                ).save(path),
                timeout=5.0,
            )
        finally:
            if sys.platform == "win32":
                await asyncio.sleep(0.25)

    chunks = _edge_tts_sentence_chunks(clean_text)
    if not chunks:
        return
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as audio:
        path = Path(audio.name)
    try:
        selected_voice = voice
        retried_bangla_voice = False
        for index, chunk in enumerate(chunks):
            if stop_event.is_set():
                return
            try:
                asyncio.run(synthesize(str(path), selected_voice, chunk))
            except Exception as exc:
                is_no_audio = (
                    isinstance(no_audio_received, type)
                    and isinstance(exc, no_audio_received)
                )
                if (
                    has_bangla
                    and selected_voice in {VOICE_TANISHAA, VOICE_NABANITA}
                    and is_no_audio
                    and not retried_bangla_voice
                ):
                    LOGGER.warning(
                        "Bangla edge-TTS voice returned no audio; retrying with %s.",
                        alternate_voice,
                    )
                    selected_voice = alternate_voice
                    retried_bangla_voice = True
                    try:
                        asyncio.run(synthesize(str(path), selected_voice, chunk))
                    except Exception:
                        if index == 0:
                            raise
                        _speak_with_google_tts(
                            " ".join(chunks[index:]),
                            "bn",
                            stop_event,
                        )
                        return
                elif index == 0:
                    raise
                else:
                    _speak_with_google_tts(
                        " ".join(chunks[index:]),
                        "bn" if has_bangla else "en",
                        stop_event,
                    )
                    return
            _play_assistant_audio(path, stop_event)
            if index < len(chunks) - 1 and stop_event.wait(0.22):
                return
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _speak_with_elevenlabs(
    text: str,
    voice_id: str,
    api_key: str,
    stop_event: threading.Event,
    *,
    prepared: bool = False,
) -> None:
    if stop_event.is_set():
        return
    clean_text = text if prepared else prepare_text_for_tts(text)
    if not clean_text:
        return
    if not voice_id.strip():
        raise ValueError("An ElevenLabs voice ID is required.")
    response = requests.post(
        "https://api.elevenlabs.io/v1/text-to-speech/"
        f"{quote(voice_id.strip(), safe='')}",
        headers={
            "xi-api-key": api_key,
            "Accept": "audio/mpeg",
            "Content-Type": "application/json",
        },
        json={
            "text": clean_text,
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {
                "stability": 0.42,
                "similarity_boost": 0.80,
                "style": 0.45,
            },
        },
        timeout=(4, 25),
    )
    response.raise_for_status()
    if not response.content:
        raise RuntimeError("ElevenLabs returned an empty audio response.")
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as audio:
        path = Path(audio.name)
    try:
        path.write_bytes(response.content)
        _play_assistant_audio(path, stop_event)
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _google_tts_text_chunks(text: str, max_chars: int = 180) -> list[str]:
    sentences = re.split(r"(?<=[.!?।])\s+|\n+", text.strip())
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        remaining = sentence.strip()
        while len(remaining) > max_chars:
            split_at = remaining.rfind(" ", 0, max_chars + 1)
            if split_at <= 0:
                split_at = max_chars
            piece = remaining[:split_at].strip()
            remaining = remaining[split_at:].strip()
            if current:
                chunks.append(current)
                current = ""
            if piece:
                chunks.append(piece)
        if not remaining:
            continue
        combined = f"{current} {remaining}".strip()
        if current and len(combined) > max_chars:
            chunks.append(current)
            current = remaining
        else:
            current = combined
    if current:
        chunks.append(current)
    return chunks


def _edge_tts_sentence_chunks(text: str) -> list[str]:
    sentences = re.split(r"(?<=[.!?।])\s+|\n+", text.strip())
    return [
        chunk
        for sentence in sentences
        for chunk in _google_tts_text_chunks(sentence.strip())
        if chunk
    ]


def _speak_with_google_tts(
    text: str,
    language: str,
    stop_event: threading.Event,
) -> None:
    if stop_event.is_set():
        return
    chunks = _google_tts_text_chunks(text)
    if not chunks:
        return
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as audio:
        path = Path(audio.name)
    try:
        audio_data: list[bytes] = []
        for chunk in chunks:
            if stop_event.is_set():
                return
            response = requests.get(
                "https://translate.google.com/translate_tts",
                params={
                    "ie": "UTF-8",
                    "client": "tw-ob",
                    "tl": language,
                    "q": chunk,
                },
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=(1, 3),
            )
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").casefold()
            if content_type and "audio" not in content_type:
                raise RuntimeError("Google Translate TTS returned non-audio content.")
            if not response.content:
                raise RuntimeError("Google Translate TTS returned an empty audio chunk.")
            audio_data.append(response.content)
        path.write_bytes(b"".join(audio_data))
        _play_assistant_audio(path, stop_event)
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _play_assistant_audio(path: Path, stop_event: threading.Event) -> None:
    global _ASSISTANT_CHANNEL, _ASSISTANT_MUSIC_ACTIVE
    import pygame

    if stop_event.is_set():
        return
    if not pygame.mixer.get_init():
        pygame.mixer.init(frequency=24000)
    if pygame.mixer.music.get_busy():
        sound = pygame.mixer.Sound(str(path))
        channel = pygame.mixer.Channel(2)
        with _ASSISTANT_MUSIC_LOCK:
            if stop_event.is_set():
                return
            _ASSISTANT_CHANNEL = channel
            channel.play(sound)
        try:
            while channel.get_busy() and not stop_event.wait(0.1):
                pass
        finally:
            with _ASSISTANT_MUSIC_LOCK:
                if stop_event.is_set():
                    channel.stop()
                if _ASSISTANT_CHANNEL is channel:
                    _ASSISTANT_CHANNEL = None
        return
    with _ASSISTANT_MUSIC_LOCK:
        if stop_event.is_set():
            return
        _ASSISTANT_MUSIC_ACTIVE = True
    try:
        with _ASSISTANT_MUSIC_LOCK:
            if stop_event.is_set():
                return
            pygame.mixer.music.load(str(path))
            pygame.mixer.music.play()
        while pygame.mixer.music.get_busy() and not stop_event.wait(0.1):
            pass
    finally:
        try:
            with _ASSISTANT_MUSIC_LOCK:
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
                _ASSISTANT_MUSIC_ACTIVE = False
        except pygame.error:
            LOGGER.debug("Could not unload assistant audio.", exc_info=True)


def _speak_offline(text: str, stop_event: threading.Event) -> None:
    global _SPEECH_ENGINE
    import pyttsx3

    if stop_event.is_set():
        return
    engine = pyttsx3.init()
    with _SPEECH_LOCK:
        _SPEECH_ENGINE = engine
    try:
        if not select_female_pyttsx3_voice(engine):
            LOGGER.warning(
                "No recognized female offline speech voice is installed; "
                "skipping offline speech."
            )
            return
        engine.say(text)
        engine.runAndWait()
    finally:
        engine.stop()
        with _SPEECH_LOCK:
            if _SPEECH_ENGINE is engine:
                _SPEECH_ENGINE = None


def stop_speech() -> None:
    global _ASSISTANT_CHANNEL, _ASSISTANT_MUSIC_ACTIVE
    with _SPEECH_LOCK:
        engine = _SPEECH_ENGINE
    if engine is not None:
        engine.stop()
    try:
        import pygame
    except ImportError:
        LOGGER.debug("Could not stop assistant audio.", exc_info=True)
        return
    try:
        with _ASSISTANT_MUSIC_LOCK:
            channel = _ASSISTANT_CHANNEL
            if channel is not None:
                channel.stop()
                _ASSISTANT_CHANNEL = None
            if pygame.mixer.get_init() and (
                _ASSISTANT_MUSIC_ACTIVE or pygame.mixer.music.get_busy()
            ):
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
            _ASSISTANT_MUSIC_ACTIVE = False
    except pygame.error:
        LOGGER.debug("Could not stop assistant audio.", exc_info=True)


def interrupt_speech(stop_event: threading.Event) -> None:
    stop_event.set()
    try:
        import pygame
    except ImportError:
        LOGGER.debug("Pygame is unavailable while interrupting speech.")
    else:
        try:
            with _ASSISTANT_MUSIC_LOCK:
                if pygame.mixer.get_init():
                    pygame.mixer.music.stop()
        except pygame.error:
            LOGGER.debug("Could not immediately stop assistant music.", exc_info=True)
    stop_speech()
