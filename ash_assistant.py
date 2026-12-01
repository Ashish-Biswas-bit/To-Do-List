"""OpenRouter and speech helpers for the Ash voice assistant."""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import io
import logging
import re
import tempfile
import threading
import unicodedata
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from typing import Any, Callable
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import requests

import database

LOGGER = logging.getLogger(__name__)
KEYRING_SERVICE = "StudyFlow Planner"
KEYRING_USERNAME = "openrouter-api-key"
GROQ_STT_KEYRING_USERNAME = "groq-whisper-stt-key"
ELEVENLABS_KEYRING_USERNAME = "elevenlabs-api-key"
GROQ_TRANSCRIPT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
VOICE_TANISHAA = "bn-IN-TanishaaNeural"
VOICE_NABANITA = "bn-BD-NabanitaNeural"
VOICE_ELEVENLABS = "elevenlabs"
DEFAULT_ASSISTANT_VOICE = VOICE_TANISHAA
DEFAULT_ELEVENLABS_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"
AI_PROVIDER_GOOGLE_GEMINI = "Google Gemini (AI Studio)"
AI_PROVIDER_OPENROUTER = "OpenRouter"
AI_PROVIDER_CUSTOM = "Custom"
AI_PROVIDER_OPTIONS = (
    AI_PROVIDER_GOOGLE_GEMINI,
    AI_PROVIDER_OPENROUTER,
    AI_PROVIDER_CUSTOM,
)
GOOGLE_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GOOGLE_GEMINI_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
)
DEFAULT_GOOGLE_GEMINI_MODEL = GOOGLE_GEMINI_MODELS[0]
ASSISTANT_VOICE_OPTIONS = {
    "Tanishaa (Warm & Expressive Bangla Female)": VOICE_TANISHAA,
    "Nabanita (Soft Bangladeshi Female)": VOICE_NABANITA,
    "ElevenLabs Ultra-Realistic Female (Optional API Key)": VOICE_ELEVENLABS,
}
ASSISTANT_VOICE_LABELS = {
    voice: label for label, voice in ASSISTANT_VOICE_OPTIONS.items()
}
FREE_MODELS = (
    "openrouter/free",
)
DEFAULT_OPENROUTER_MODEL = "openrouter/free"
_LIVE_MODEL_CACHE_TTL = 30 * 60
_LIVE_MODEL_CACHE: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}
_LIVE_MODEL_CACHE_LOCK = threading.Lock()
_LIVE_GOOGLE_MODELS_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}
TIMEZONE = ZoneInfo("Asia/Dhaka")
_SPEECH_LOCK = threading.Lock()
_SPEECH_ENGINE: Any | None = None
_ASSISTANT_MUSIC_LOCK = threading.Lock()
_ASSISTANT_MUSIC_ACTIVE = False
_ASSISTANT_CHANNEL: Any | None = None
_ACTIVE_WAKE_STREAM_LOCK = threading.Lock()
_ACTIVE_WAKE_STREAM: Any | None = None


class OpenRouterUnavailableError(RuntimeError):
    """Raised when all configured OpenRouter model attempts are unavailable."""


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


def get_api_key() -> str:
    try:
        value = _keyring_module().get_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except Exception as exc:
        raise RuntimeError("Could not read the AI API key from secure storage.") from exc
    return value or ""


def save_api_key(value: str) -> None:
    keyring = _keyring_module()
    try:
        if value.strip():
            keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, value.strip())
        else:
            keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except keyring.errors.PasswordDeleteError:
        return
    except Exception as exc:
        raise RuntimeError("Could not save the AI API key to secure storage.") from exc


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
        workday_start = datetime.strptime("08:00", "%H:%M").time()
        workday_end = datetime.strptime("22:00", "%H:%M").time()
        cursor = max(workday_start, not_before or workday_start)
        if cursor >= workday_end:
            return "No remaining free time during the active day."
        if not intervals:
            return "No classes or study blocks are scheduled during the active day."
        free_slots: list[str] = []
        parsed_intervals = sorted(
            (
                datetime.strptime(start, "%H:%M").time(),
                datetime.strptime(end, "%H:%M").time(),
            )
            for start, end in intervals
        )
        for busy_start, busy_end in parsed_intervals:
            busy_start = max(workday_start, busy_start)
            busy_end = min(workday_end, busy_end)
            if busy_start > cursor:
                free_slots.append(f"{cursor:%H:%M}–{busy_start:%H:%M}")
            cursor = max(cursor, busy_end)
        if cursor < workday_end:
            free_slots.append(f"{cursor:%H:%M}–{workday_end:%H:%M}")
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
                ("08:00", "22:00")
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
        task for task in all_tasks if task.get("status") != "Done"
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
                    ("08:00", "22:00")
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
        f"{chr(10).join(line for _, line in schedule_lines) or 'None.'}"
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

    for item in database.get_classes_for_day(target_day):
        time_label = (
            "All day"
            if item.get("all_day")
            else f"{item['start_time']}–{item['end_time']}"
        )
        details = [
            f"{item.get('event_type', 'class')}: {time_label}",
            item.get("course") or "Untitled class",
        ]
        if item.get("teacher"):
            details.append(f"teacher {item['teacher']}")
        if item.get("location"):
            details.append(f"location {item['location']}")
        details.append("Fixed" if item.get("is_fixed_class") else "Custom")
        lines.append(" | ".join(details))

    for item in database.get_schedules(target_day):
        if item.get("class_id") is not None:
            continue
        start = datetime.fromisoformat(item["start_time"])
        end = datetime.fromisoformat(item["end_time"])
        details = [
            f"Scheduled {item.get('event_type') or 'task'}: "
            f"{start:%H:%M}–{end:%H:%M}",
            item.get("title") or "Untitled task",
        ]
        if item.get("deadline"):
            details.append(f"due {item['deadline']}")
        if item.get("priority"):
            details.append(f"priority {item['priority']}")
        if item.get("status"):
            details.append(f"status {item['status']}")
        if item.get("task_course"):
            details.append(f"course {item['task_course']}")
        if item.get("task_teacher"):
            details.append(f"teacher {item['task_teacher']}")
        lines.append(" | ".join(details))

    for task in database.get_tasks(include_done=False, on_date=target_day):
        details = [
            f"Due task: {task['title']}",
            f"category {task['category']}",
            f"due {task['deadline']}",
            f"priority {task['priority']}",
            f"status {task['status']}",
        ]
        if task.get("course"):
            details.append(f"course {task['course']}")
        if task.get("teacher"):
            details.append(f"teacher {task['teacher']}")
        lines.append(" | ".join(details))

    if len(lines) == 2:
        lines.append("No classes, scheduled tasks, or assignments are recorded.")
    return "\n".join(lines)


def normalize_api_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("API Base URL cannot be empty.")
    if cleaned.endswith("/chat/completions"):
        cleaned = cleaned[: -len("/chat/completions")]
    if is_google_gemini_endpoint(cleaned):
        return GOOGLE_GEMINI_BASE_URL
    if cleaned.casefold() == "https://openrouter.aiapi/v1":
        cleaned = "https://openrouter.ai/api/v1"
    elif cleaned.casefold().startswith("https://openrouter.aiapi/"):
        malformed_prefix = "https://openrouter.aiapi/"
        cleaned = "https://openrouter.ai/api/" + cleaned[len(malformed_prefix) :]
    if "://openrouter.ai" in cleaned.casefold() and not cleaned.endswith("/api/v1"):
        cleaned = f"{cleaned}/api/v1"
    return cleaned


def is_google_gemini_endpoint(base_url: str) -> bool:
    try:
        hostname = urlsplit(base_url.strip()).hostname
    except ValueError:
        return False
    return hostname in {
        "googleapis.com",
        "generativelanguage.googleapis.com",
    }


def is_openrouter_endpoint(base_url: str) -> bool:
    return "://openrouter.ai" in base_url.casefold()


def _chat_completions_url(base_url: str) -> str:
    return f"{normalize_api_base_url(base_url)}/chat/completions"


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


def google_gemini_generate_content_url(base_url: str, model: str) -> str:
    model_name = model.strip().removeprefix("models/")
    if not model_name:
        raise ValueError("Google Gemini model name cannot be empty.")
    normalized_base = normalize_api_base_url(base_url).rstrip("/")
    return (
        f"{normalized_base}/models/{quote(model_name, safe='.-')}:generateContent"
    )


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


def get_live_google_gemini_models(api_key: str) -> list[str]:
    key = api_key.strip()
    if not key:
        return []
    cache_key = hashlib.sha256(key.encode("utf-8")).hexdigest()
    now = monotonic()
    with _LIVE_MODEL_CACHE_LOCK:
        cached = _LIVE_GOOGLE_MODELS_CACHE.get(cache_key)
        if cached and now - cached[0] < _LIVE_MODEL_CACHE_TTL:
            return list(cached[1])

    try:
        response = requests.get(
            f"{GOOGLE_GEMINI_BASE_URL}/models",
            headers={"x-goog-api-key": key},
            timeout=(3, 6),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError, TypeError) as exc:
        response = getattr(exc, "response", None)
        response_body = getattr(response, "text", "")
        if not isinstance(response_body, str):
            response_body = ""
        LOGGER.warning(
            "Could not discover Google Gemini models (%s): %s; response: %s",
            type(exc).__name__,
            exc,
            response_body[:300],
        )
        if cached:
            return list(cached[1])
        return []

    models = payload.get("models", []) if isinstance(payload, dict) else []
    excluded_terms = (
        "tts",
        "image",
        "embedding",
        "aqa",
        "imagen",
        "veo",
        "audio",
        "robotics",
    )
    preferred_order = {
        model_name: index for index, model_name in enumerate(GOOGLE_GEMINI_MODELS)
    }

    def is_supported_text_flash_model(item: object) -> bool:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            return False
        name = item["name"].removeprefix("models/").casefold()
        return (
            "generateContent" in item.get("supportedGenerationMethods", [])
            and not any(term in name for term in excluded_terms)
            and re.match(r"^gemini-(?:3(?:\.\d+)?|2\.5)-.*flash", name) is not None
        )

    def model_priority(item: dict[str, Any]) -> tuple[int, str]:
        name = item["name"].removeprefix("models/")
        if name in preferred_order:
            return preferred_order[name], name.casefold()
        if name.casefold().startswith("gemini-3"):
            return len(preferred_order), name.casefold()
        return len(preferred_order) + 1, name.casefold()

    model_names = tuple(
        dict.fromkeys(
            item["name"].removeprefix("models/")
            for item in sorted(
                (item for item in models if is_supported_text_flash_model(item)),
                key=model_priority,
            )
        )
    )
    with _LIVE_MODEL_CACHE_LOCK:
        _LIVE_GOOGLE_MODELS_CACHE[cache_key] = (now, model_names)
    return list(model_names)


def get_live_openrouter_free_models(
    api_base_url: str, api_key: str
) -> list[str]:
    if not api_key.strip():
        return []
    base_url = normalize_api_base_url(api_base_url)
    cache_key = (
        base_url,
        hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest(),
    )
    now = monotonic()
    with _LIVE_MODEL_CACHE_LOCK:
        cached = _LIVE_MODEL_CACHE.get(cache_key)
        if cached and now - cached[0] < _LIVE_MODEL_CACHE_TTL:
            return list(cached[1])

    try:
        response = requests.get(
            f"{base_url}/models",
            headers={"Authorization": f"Bearer {api_key.strip()}"},
            timeout=(3, 8),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError, TypeError) as exc:
        LOGGER.warning(
            "Could not discover OpenRouter free models (%s): %s",
            type(exc).__name__,
            exc,
        )
        if cached:
            with _LIVE_MODEL_CACHE_LOCK:
                _LIVE_MODEL_CACHE[cache_key] = (now, cached[1])
            return list(cached[1])
        return []

    data = payload.get("data", []) if isinstance(payload, dict) else []
    model_ids = {
        item.get("id")
        for item in data
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item["id"].endswith(":free")
        and not re.search(
            r"(?:^|[/_.-])(?:r1|reasoner|reasoning|qwq|thinking)(?:$|[_.:-])",
            item["id"].casefold(),
        )
    }
    preferred_prefixes = (
        "google/gemma",
        "meta-llama/",
        "qwen/",
        "mistralai/",
        "nvidia/",
        "deepseek/",
    )

    def priority(model_id: str) -> tuple[int, str]:
        for index, prefix in enumerate(preferred_prefixes):
            if model_id.casefold().startswith(prefix):
                return index, model_id.casefold()
        return len(preferred_prefixes), model_id.casefold()

    ordered_models = sorted(model_ids, key=priority)
    ordered_models.append(DEFAULT_OPENROUTER_MODEL)
    result = tuple(dict.fromkeys(ordered_models))
    with _LIVE_MODEL_CACHE_LOCK:
        _LIVE_MODEL_CACHE[cache_key] = (now, result)
    return list(result)


def get_openrouter_model_chain(
    selected_model: str, api_base_url: str, api_key: str
) -> list[str]:
    live_models = get_live_openrouter_free_models(api_base_url, api_key)
    return list(
        dict.fromkeys(
            (
                selected_model.strip() or DEFAULT_OPENROUTER_MODEL,
                DEFAULT_OPENROUTER_MODEL,
                *live_models[:5],
            )
        )
    )


def clean_bangla_response(text: str) -> str:
    cleaned = re.sub(r"\*\*|__|[*#`]", " ", text)
    has_bangla = re.search(r"[\u0980-\u09ff]", cleaned) is not None
    cleaned = re.sub(r"बीच\s+में", "মাঝখানে", cleaned)
    cleaned = re.sub(r"[\u0900-\u0963\u0965-\u097f]+", " ", cleaned)
    cleaned = re.sub(r"০([১-৯])", r"\1", cleaned)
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
    base_url: str,
    model: str,
    system_prompt: str,
) -> str:
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key.strip(),
    }

    def try_models(model_names: list[str]) -> tuple[str | None, bool, str]:
        all_not_found = bool(model_names)
        last_issue = "No model returned a response."
        for model_name in model_names:
            try:
                response = requests.post(
                    google_gemini_generate_content_url(base_url, model_name),
                    headers=headers,
                    json={
                        "systemInstruction": {
                            "parts": [{"text": system_prompt}]
                        },
                        "contents": [
                            {
                                "role": "user",
                                "parts": [{"text": question.strip()}],
                            }
                        ],
                        "generationConfig": {
                            "temperature": 0.6,
                            "maxOutputTokens": 700,
                        },
                    },
                    timeout=(4, 10),
                )
            except requests.RequestException as exc:
                last_issue = f"{type(exc).__name__}: {exc}"
                LOGGER.warning("Google Gemini request failed: %s", last_issue)
                return None, False, last_issue

            if response.status_code >= 400:
                response_body = getattr(response, "text", "")
                if not isinstance(response_body, str):
                    response_body = ""
                response_body = response_body[:300]
                last_issue = (
                    f"HTTP {response.status_code} "
                    f"{response.reason or 'error'} from {model_name}"
                )
                LOGGER.warning(
                    "Google Gemini model fallback: %s; response: %s",
                    last_issue,
                    response_body,
                )
                if response.status_code in {401, 403}:
                    raise RuntimeError(
                        f"Google Gemini returned HTTP {response.status_code}. "
                        f"Response: {response_body}"
                    )
                if response.status_code == 429 or (
                    response.status_code in {408, 500, 502, 503, 504}
                    and is_schedule_query(question)
                ):
                    return None, False, last_issue
                if response.status_code != 404:
                    all_not_found = False
                continue

            all_not_found = False
            try:
                reply_text = extract_google_gemini_text(response.json())
            except (TypeError, ValueError):
                reply_text = ""
            if reply_text:
                LOGGER.info("Google Gemini answered using model %s", model_name)
                return clean_bangla_response(reply_text), False, ""
            last_issue = f"{model_name} returned an empty response."
            LOGGER.warning("Google Gemini model fallback: %s", last_issue)
        return None, all_not_found, last_issue

    models = get_google_gemini_model_chain(model)
    reply, all_not_found, last_issue = try_models(models)
    if reply:
        return reply
    if all_not_found:
        live_models = [
            model_name
            for model_name in get_live_google_gemini_models(api_key)
            if model_name not in models
        ][:3]
        reply, _all_live_not_found, live_issue = try_models(live_models)
        if reply:
            return reply
        if live_issue != "No model returned a response.":
            last_issue = live_issue
    raise OpenRouterUnavailableError(
        f"No Google Gemini model could answer. Last result: {last_issue}"
    )


def ask_openrouter(
    question: str,
    api_key: str,
    base_url: str,
    model: str,
    context: str | None = None,
    target_date: date | None = None,
    now: datetime | None = None,
) -> str:
    if not api_key.strip():
        raise OpenRouterUnavailableError(
            "AI API key is not configured."
        )
    model = model.strip() or DEFAULT_OPENROUTER_MODEL
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    target_day = target_date or extract_target_date(question, local_now)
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
        "Never read the schedule line-by-line like a timetable sheet. Analyze the day's "
        "workload first, group events naturally by morning, midday, afternoon, and evening, "
        "skip or briefly summarize already-finished events if it is late in the day, and "
        "highlight useful free gaps or urgent assignments. "
        "Detect the user's language and intent. If the user speaks in Bangla or Banglish "
        "(for example, 'ajke amr class ache?', 'kal ki ki routine?', or "
        "'amar assignment kobe?'), you MUST write 100% in pure, natural Bangladeshi "
        "Bangla using ONLY Bengali script (বাংলা লিপি). Never output Hindi or Devanagari "
        "words such as 'बीच में', or raw English words such as 'scheduled', 'dedicado', "
        "'slot', or 'pending'; use natural Bangla equivalents such as "
        "'নির্ধারিত ছিল', 'সময়', and 'বাকি আছে'. Transliterate course names and acronyms "
        "into Bangla script, such as মেশিন লার্নিং, কম্পাইলার ডিজাইন, and এ আই. Use the "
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
        "windows. For Bangla replies, write 4 to 5 short, rhythmic sentences, each "
        "about 8 to 14 words, with natural commas and Bangla dari. Never end a Bangla "
        "sentence with broken English fragments such as 'taken', 'personal study "
        "mentor', or 'four scheduled'; express the thought naturally in Bangla. Be "
        "warm and emotionally caring, like a helpful friend: for example, "
        "'হ্যালো আশীষ! আগামীকাল বুধবার, ২ ডিসেম্বর তোমার দিনটা বেশ ব্যস্ত কাটবে।' "
        "and 'চিন্তা করো না, ক্লাসের মাঝখানে তোমার জন্য কিছু সুন্দর ফ্রি সময়ও আছে।' "
        "End with one practical suggestion. English replies may be natural English. "
        "Use plain text without markdown.\n\n"
        f"Schedule context:\n{prompt_context}"
    )
    if is_google_gemini_endpoint(base_url):
        return _ask_google_gemini(
            question,
            api_key,
            base_url,
            model,
            system_prompt,
        )
    endpoint = _chat_completions_url(base_url)
    headers = {"Authorization": f"Bearer {api_key.strip()}"}
    if is_openrouter_endpoint(base_url):
        headers.update(
            {
                "HTTP-Referer": "http://localhost",
                "X-Title": "StudyFlow Planner",
            }
        )
        models = get_openrouter_model_chain(model, base_url, api_key)
        provider_name = "OpenRouter"
    else:
        headers["Content-Type"] = "application/json"
        models = [model]
        provider_name = "Custom AI provider"
    last_issue = "No model returned a response."
    for model_name in models:
        request_payload: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": question.strip()},
            ],
            "temperature": 0.4,
            "max_tokens": 800,
        }
        if is_openrouter_endpoint(base_url):
            request_payload["reasoning"] = {"effort": "none"}
        try:
            response = requests.post(
                endpoint,
                headers=headers,
                json=request_payload,
                timeout=(4, 12),
            )
        except requests.RequestException as exc:
            last_issue = f"{type(exc).__name__}: {exc}"
            LOGGER.warning(
                "%s request failed; using local fallback: %s",
                provider_name,
                last_issue,
            )
            break
        if response.status_code == 401:
            raise RuntimeError(
                f"{provider_name} returned HTTP 401 Unauthorized. "
                "Check your API key."
            )
        if response.status_code in {400, 404, 408, 429, 500, 502, 503, 504}:
            last_issue = (
                f"HTTP {response.status_code} {response.reason or 'error'} "
                f"from {model_name}"
            )
            LOGGER.warning("%s model fallback: %s", provider_name, last_issue)
            continue
        response.raise_for_status()
        try:
            payload = response.json()
            choices = payload.get("choices", []) if isinstance(payload, dict) else []
            message = choices[0].get("message", {}) if choices else {}
            content = message.get("content") if isinstance(message, dict) else None
        except (AttributeError, IndexError, TypeError, ValueError):
            content = None
        if isinstance(content, str) and content.strip():
            return clean_bangla_response(content.strip())
        last_issue = f"{model_name} returned an empty response."
        LOGGER.warning("%s model fallback: %s", provider_name, last_issue)
    raise OpenRouterUnavailableError(
        f"No {provider_name} model could answer. Last result: {last_issue}"
    )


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
    for year in range(today.year, today.year + 9):
        if day_number > calendar.monthrange(year, month)[1]:
            continue
        candidate = date(year, month, day_number)
        if candidate >= today:
            return candidate
    return None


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
        day_before_month = re.search(
            rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?\s+{month_pattern}",
            lowered,
        )
        month_before_day = re.search(
            rf"{month_pattern}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b",
            lowered,
        )
        match = day_before_month or month_before_day
        if match:
            day_number = int(match.group(1))
            if 1 <= day_number <= 31:
                return _resolve_month_day(day_number, month, today)

    day_expression = re.search(
        r"(?<!\d)(\d{1,2})\s*(?:তারিখ(?:ে|ের)?|তারিকে|tarik(?:h)?|tarikh)(?![A-Za-z])",
        lowered,
    ) or re.search(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)\b", lowered)
    if day_expression:
        day_number = int(day_expression.group(1))
        if 1 <= day_number <= 31:
            return _resolve_upcoming_day_number(day_number, today)

    if re.search(r"\bday after tomorrow\b|\bporshu\b|পরশু", lowered):
        return today + timedelta(days=2)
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


def is_schedule_query(question: str) -> bool:
    lowered = question.casefold()
    return bool(
        re.search(
            r"\b(?:class|schedule|routine|timetable|assignment|exam|study|"
            r"homework|course|teacher|task|today|tomorrow|week(?:ly)?|"
            r"free time|free slots?|deadline|due date|monday|tuesday|"
            r"wednesday|thursday|friday|saturday|sunday|"
            r"ajke|ajker|kal|routine|porashona)\b",
            lowered,
        )
        or re.search(
            r"(ক্লাস|রুটিন|সময়সূচি|অ্যাসাইনমেন্ট|পরীক্ষা|পড়াশোনা|পড়াশোনা|"
            r"কোর্স|শিক্ষক|কাজ|আজ|আগামীকাল|কাল|সপ্তাহ|ফাঁকা সময়|খালি সময়|"
            r"ফ্রি সময়|সোমবার|মঙ্গলবার|বুধবার|বৃহস্পতিবার|শুক্রবার|শনিবার|"
            r"রবিবার|জমা|ডেডলাইন)",
            lowered,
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
        start = "08:00" if item.get("all_day") else item["start_time"]
        end = "22:00" if item.get("all_day") else item["end_time"]
        events.append(
            {
                "start": start,
                "end": end,
                "title": item.get("course") or "নির্ধারিত ক্লাস",
                "teacher": item.get("teacher") or "",
                "kind": "ক্লাস",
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
        events.append(
            {
                "start": start.strftime("%H:%M"),
                "end": end.strftime("%H:%M"),
                "title": item.get("title") or item.get("event_type") or "পড়ার সময়",
                "teacher": item.get("task_teacher") or "",
                "kind": "পড়ার সময়",
            }
        )
        busy_intervals.append((start, end))
    events.sort(key=lambda event: event["start"])
    return events, busy_intervals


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
        first_event = events[0]
        time_range = _spoken_bangla_time_range(
            first_event["start"], first_event["end"]
        )
        summary = (
            f"{_bangla_date_label(day)} তোমার {len(events)}"
            .translate(_BANGLA_DIGIT_TRANSLATION)
            + f"টি নির্ধারিত বিষয় আছে, যেমন {time_range} সময়ে "
            f"{first_event['title']}"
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
    return prepare_text_for_tts("। ".join(sentences))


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
        else time(8, 0)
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
        descriptions = []
        for event in visible_events[:3]:
            time_range = _spoken_bangla_time_range(
                event["start"], event["end"]
            )
            description = (
                f"{time_range} সময়ে {event['title']} {event['kind']} আছে"
            )
            if event["teacher"]:
                description += f", শিক্ষক {event['teacher']}"
            descriptions.append(description)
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

    workday_start = time(8, 0)
    workday_end = time(22, 0)
    cursor = max(workday_start, current_time)
    free_intervals: list[tuple[time, time]] = []
    for busy_start, busy_end in sorted(busy_intervals):
        busy_start = max(workday_start, busy_start)
        busy_end = min(workday_end, busy_end)
        if busy_start > cursor:
            free_intervals.append((cursor, busy_start))
        cursor = max(cursor, busy_end)
    if cursor < workday_end:
        free_intervals.append((cursor, workday_end))
    useful_gaps = [
        (start, end)
        for start, end in free_intervals
        if datetime.combine(target_day, end)
        - datetime.combine(target_day, start)
        >= timedelta(minutes=45)
    ]
    if useful_gaps:
        gap_start, gap_end = max(
            useful_gaps,
            key=lambda interval: (
                datetime.combine(target_day, interval[1])
                - datetime.combine(target_day, interval[0])
            ),
        )
        sentences.append(
            f"মাঝখানে {_spoken_bangla_time_range(gap_start.strftime('%H:%M'), gap_end.strftime('%H:%M'))} "
            "পর্যন্ত ভালো একটি ফাঁকা সময় আছে"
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
    sentences.append(
        "আমার পরামর্শ, ফাঁকা সময়টুকু সবচেয়ে জরুরি পড়ার কাজে লাগাও"
    )
    return prepare_text_for_tts("। ".join(sentences))


def _speech_recognition_module() -> Any:
    try:
        import speech_recognition as sr
    except ImportError as exc:
        raise RuntimeError("SpeechRecognition is not installed.") from exc
    return sr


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
    return (transcript or None), None


def _recognize_with_groq(audio: Any, api_key: str) -> str:
    wav_buffer = io.BytesIO(audio.get_wav_data())
    try:
        response = requests.post(
            GROQ_TRANSCRIPT_URL,
            headers={"Authorization": f"Bearer {api_key.strip()}"},
            data={"model": "whisper-large-v3"},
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
    return transcript.strip()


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


def _recognize(audio: Any, recognizer: Any, groq_api_key: str = "") -> str:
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
    r"(?<!\w)(?:hey[\s,]+ash|hi[\s,]+ash|he[\s,]+ash|hey[\s,]+aish|"
    r"hay[\s,]+ash|hey[\s,]+as|hey[\s,]+s|ok[\s,]+ash|"
    r"ash(?=[,،]|\b)|aish|ei[\s,]+ash|"
    r"হেয়ার|হেয়ার|হে[\s,]+আস|হে[\s,]+আশ|হেই[\s,]+আশ|"
    r"হেই[\s,]+অ্যাশ|হে[\s,]+অ্যাশ|এই[\s,]+অ্যাশ|এশ|অ্যাশ)(?!\w)",
    re.IGNORECASE,
)


def extract_wake_command(text: str) -> str | None:
    match = _WAKE_WORD_PATTERN.search(text)
    if match is None:
        return None
    return text[match.end() :].strip(" \t,.;:!?-")


def _has_wake_word(text: str) -> bool:
    return extract_wake_command(text) is not None


def _is_meaningful_transcript(text: str) -> bool:
    if _has_wake_word(text):
        return True
    normalized = " ".join(
        re.sub(r"[^\w\s]", " ", text.casefold(), flags=re.UNICODE).split()
    )
    if normalized in {"thank you", "you", "bye", "আহ", "হুম"}:
        return False
    meaningful_words = re.findall(r"[^\W_]+", text, flags=re.UNICODE)
    meaningful_characters = len(re.sub(r"\s", "", text))
    return len(meaningful_words) >= 2 and meaningful_characters >= 6


def needs_follow_up(command: str) -> bool:
    return len(command.split()) < 2


def _recognize_wake_word(
    audio: Any, recognizer: Any, groq_api_key: str = ""
) -> str:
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
            stream = self._stream
        return stream.read(size)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stream = self._stream
        stream.close()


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


def listen_for_wake_word(
    stop_event: threading.Event,
    busy_event: threading.Event,
    microphone_lock: threading.Lock,
    on_wake: Any,
    on_error: Any,
    on_heard: Any | None = None,
    direct_mode_enabled: Callable[[], bool] | None = None,
    on_listening: Callable[[], None] | None = None,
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
    recognizer.pause_threshold = 0.8
    recognizer.non_speaking_duration = 0.4
    recognizer.energy_threshold = 400
    recognizer.dynamic_energy_threshold = True
    recognizer.dynamic_energy_adjustment_damping = 0.15
    wake_stream: _StopAwareStream | None = None
    try:
        with sr.Microphone(sample_rate=16000) as source:
            wake_stream = _StopAwareStream(source.stream, stop_event)
            source.stream = wake_stream
            with _ACTIVE_WAKE_STREAM_LOCK:
                _ACTIVE_WAKE_STREAM = wake_stream
            if on_listening is not None:
                on_listening()
            recognizer.adjust_for_ambient_noise(source, duration=0.5)
            recognizer.energy_threshold = 400
            while not stop_event.is_set():
                if busy_event.wait(0.1):
                    continue
                try:
                    with microphone_lock:
                        if stop_event.is_set() or busy_event.is_set():
                            continue
                        audio = recognizer.listen(
                            source, timeout=1.5, phrase_time_limit=6
                        )
                except sr.WaitTimeoutError:
                    continue
                if stop_event.is_set() or busy_event.is_set():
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
                if not transcript or not _is_meaningful_transcript(transcript):
                    continue
                _print_heard(transcript)
                if on_heard is not None:
                    on_heard(transcript)
                has_wake_word = _has_wake_word(transcript)
                direct_mode = (
                    direct_mode_enabled is not None
                    and direct_mode_enabled()
                )
                if has_wake_word or direct_mode:
                    busy_event.set()
                    on_wake(source, recognizer, transcript)
    finally:
        with _ACTIVE_WAKE_STREAM_LOCK:
            if _ACTIVE_WAKE_STREAM is wake_stream:
                _ACTIVE_WAKE_STREAM = None


def listen_after_wake(
    source: Any,
    recognizer: Any,
    stop_event: threading.Event,
) -> str:
    audio = recognizer.listen(source, timeout=1.5, phrase_time_limit=6)
    if stop_event.is_set():
        return ""
    transcript = _recognize(
        audio, recognizer, _get_groq_stt_key_for_fallback()
    ).strip()
    return transcript if _is_meaningful_transcript(transcript) else ""


def play_listening_chime() -> None:
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_OK)
    except (ImportError, RuntimeError):
        LOGGER.debug("Could not play the listening chime.", exc_info=True)


def speak_reply(text: str, stop_event: threading.Event) -> None:
    source_text = _clean_tts_text(text)
    if not source_text:
        return
    clean_text = _clean_tts_text(prepare_text_for_tts(source_text))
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
                    source_text,
                    voice_id,
                    elevenlabs_key,
                    stop_event,
                )
                return
            except Exception:
                if stop_event.is_set():
                    return
                LOGGER.warning(
                    "ElevenLabs speech failed; falling back to Tanishaa.",
                    exc_info=True,
                )
        else:
            LOGGER.warning(
                "ElevenLabs is selected but no API key is configured; "
                "using Tanishaa instead."
            )
        voice_preference = VOICE_TANISHAA
    try:
        _speak_with_edge_tts(source_text, stop_event, voice_preference)
        return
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


def prepare_text_for_tts(text: str) -> str:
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
    prepared = re.sub(r"\s+([,।.!?])", r"\1", prepared)
    prepared = re.sub(r"([,।.!?])(?=\S)", r"\1 ", prepared)
    prepared = prepared.strip(" ,")
    if has_bangla and prepared and prepared[-1] not in "।?!":
        prepared += "।"
    if has_bangla:
        prepared = re.sub(r"([।?!])\s*", r"\1 ... ", prepared)
        prepared = re.sub(r"(?:\s*\.\.\.){2,}", " ...", prepared)
    prepared = re.sub(r"\s+", " ", prepared).strip()
    return prepared


def _speak_with_edge_tts(
    text: str,
    stop_event: threading.Event,
    voice_preference: str = DEFAULT_ASSISTANT_VOICE,
) -> None:
    import edge_tts

    clean_text = _clean_tts_text(prepare_text_for_tts(_clean_tts_text(text)))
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
        await asyncio.wait_for(
            edge_tts.Communicate(
                chunk,
                selected_voice,
                rate="-2%",
                pitch="+3Hz",
            ).save(path),
            timeout=5.0,
        )

    chunks = _google_tts_text_chunks(clean_text)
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
) -> None:
    if stop_event.is_set():
        return
    clean_text = _clean_tts_text(prepare_text_for_tts(text))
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
        try:
            channel.play(sound)
            while channel.get_busy() and not stop_event.wait(0.1):
                pass
        finally:
            if stop_event.is_set():
                channel.stop()
            with _ASSISTANT_MUSIC_LOCK:
                if _ASSISTANT_CHANNEL is channel:
                    _ASSISTANT_CHANNEL = None
        return
    with _ASSISTANT_MUSIC_LOCK:
        if stop_event.is_set():
            return
        _ASSISTANT_MUSIC_ACTIVE = True
    try:
        pygame.mixer.music.load(str(path))
        pygame.mixer.music.play()
        while pygame.mixer.music.get_busy() and not stop_event.wait(0.1):
            pass
    finally:
        try:
            pygame.mixer.music.stop()
            pygame.mixer.music.unload()
        except pygame.error:
            LOGGER.debug("Could not unload assistant audio.", exc_info=True)
        with _ASSISTANT_MUSIC_LOCK:
            _ASSISTANT_MUSIC_ACTIVE = False


def _speak_offline(text: str, stop_event: threading.Event) -> None:
    global _SPEECH_ENGINE
    import pyttsx3

    if stop_event.is_set():
        return
    engine = pyttsx3.init()
    with _SPEECH_LOCK:
        _SPEECH_ENGINE = engine
    try:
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
    with _ASSISTANT_MUSIC_LOCK:
        channel = _ASSISTANT_CHANNEL
        music_active = _ASSISTANT_MUSIC_ACTIVE
    try:
        if channel is not None:
            channel.stop()
        if music_active and pygame.mixer.get_init():
            pygame.mixer.music.stop()
            pygame.mixer.music.unload()
    except pygame.error:
        LOGGER.debug("Could not stop assistant audio.", exc_info=True)
