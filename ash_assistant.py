"""OpenRouter and speech helpers for the Ash voice assistant."""

from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

import database

LOGGER = logging.getLogger(__name__)
KEYRING_SERVICE = "StudyFlow Planner"
KEYRING_USERNAME = "openrouter-api-key"
FREE_MODELS = (
    "meta-llama/llama-3.3-70b-instruct:free",
    "google/gemini-2.0-flash-exp:free",
    "mistralai/mistral-small-3.1-24b-instruct:free",
    "openrouter/free",
)
TIMEZONE = ZoneInfo("Asia/Dhaka")
_SPEECH_LOCK = threading.Lock()
_SPEECH_ENGINE: Any | None = None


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
            "No secure system credential store is available for the OpenRouter API key."
        )
    return keyring


def get_api_key() -> str:
    try:
        value = _keyring_module().get_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except Exception as exc:
        raise RuntimeError("Could not read the OpenRouter key from secure storage.") from exc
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
        raise RuntimeError("Could not save the OpenRouter key to secure storage.") from exc


def build_schedule_context(now: datetime | None = None) -> str:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    today = local_now.date()
    today_events: list[tuple[str, str]] = []
    busy_intervals: list[tuple[datetime, datetime]] = []

    category_names = {
        "class": "Class",
        "study": "Study session",
        "exam": "Exam",
        "project": "Project / work",
        "personal": "Personal task",
    }
    for item in database.get_classes_for_day(today):
        start = "All day" if item.get("all_day") else item["start_time"]
        end = "" if item.get("all_day") else f"–{item['end_time']}"
        today_events.append(
            (
                start,
                f"{category_names.get(item.get('event_type', 'class'), 'Schedule item')}: "
                f"{item['course']}{end}",
            )
        )
        if not item.get("all_day"):
            busy_intervals.append(
                (
                    datetime.combine(
                        today, datetime.strptime(item["start_time"], "%H:%M").time()
                    ),
                    datetime.combine(
                        today, datetime.strptime(item["end_time"], "%H:%M").time()
                    ),
                )
            )

    for item in database.get_schedules(today):
        if item.get("class_id") is not None:
            continue
        start = datetime.fromisoformat(item["start_time"])
        end = datetime.fromisoformat(item["end_time"])
        title = item.get("title") or category_names.get(item["event_type"], "Schedule item")
        kind = (
            item.get("category")
            if item.get("task_id") and item.get("category")
            else category_names.get(item["event_type"], "Schedule item")
        )
        today_events.append(
            (
                start.strftime("%H:%M"),
                f"{kind}: {title} ({start:%H:%M}–{end:%H:%M})",
            )
        )
        busy_intervals.append(
            (start.replace(tzinfo=None), end.replace(tzinfo=None))
        )

    tasks_today = database.get_tasks(include_done=False, on_date=today)
    for task in tasks_today:
        today_events.append(
            (
                "23:59",
                f"Due today: {task['title']} ({task['category']})",
            )
        )
    today_events.sort(key=lambda event: event[0])

    last_upcoming_day = today + timedelta(days=3)
    upcoming = [
        task
        for task in database.get_tasks(include_done=False)
        if task.get("deadline")
        and today < date.fromisoformat(task["deadline"]) <= last_upcoming_day
        and task.get("category") in {"Assignment", "Exam", "Exam / Deadline", "Class Test (CT)"}
    ]
    upcoming.sort(key=lambda task: (task["deadline"], task["title"].casefold()))

    today_text = "\n".join(f"{time}: {event}" for time, event in today_events)
    free_slots: list[str] = []
    workday_start = max(
        datetime.combine(today, datetime.strptime("08:00", "%H:%M").time()),
        local_now.replace(tzinfo=None),
    )
    workday_end = datetime.combine(today, datetime.strptime("22:00", "%H:%M").time())
    cursor = workday_start
    for busy_start, busy_end in sorted(busy_intervals):
        busy_start = max(workday_start, busy_start)
        busy_end = min(workday_end, busy_end)
        if busy_start > cursor:
            free_slots.append(f"{cursor:%H:%M}–{busy_start:%H:%M}")
        cursor = max(cursor, busy_end)
    if cursor < workday_end:
        free_slots.append(f"{cursor:%H:%M}–{workday_end:%H:%M}")
    upcoming_text = "\n".join(
        f"{task['deadline']}: {task['category']} — {task['title']}"
        for task in upcoming
    )
    return (
        f"Current local date: {local_now:%A, %B %d, %Y}\n"
        f"Current local time: {local_now:%I:%M %p} Asia/Dhaka\n"
        f"Today's schedule:\n{today_text or 'No events or tasks due today.'}\n"
        f"Potential free study slots (08:00–22:00, before considering breaks):\n"
        f"{', '.join(free_slots) or 'No clear free slot.'}\n"
        f"Assignments and exams due in the next three days:\n"
        f"{upcoming_text or 'None.'}"
    )


def _chat_completions_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("OpenRouter API Base URL cannot be empty.")
    if cleaned.endswith("/api/v1"):
        return f"{cleaned}/chat/completions"
    return f"{cleaned}/api/v1/chat/completions"


def ask_openrouter(
    question: str,
    api_key: str,
    base_url: str,
    model: str,
    context: str | None = None,
) -> str:
    if not api_key.strip():
        raise RuntimeError("Add your OpenRouter API key in Settings before asking Ash.")
    if model not in FREE_MODELS:
        raise ValueError("Choose one of the listed OpenRouter free models.")
    prompt_context = context if context is not None else build_schedule_context()
    system_prompt = (
        "You are Ash, a smart personal study and schedule assistant. Use the supplied "
        "Asia/Dhaka date, time, and schedule as the source of truth; do not invent events. "
        "Answer in the same language as the user: conversational natural Bangla for Bangla "
        "or Banglish questions, and English for English questions. Return clean, spoken-friendly "
        "plain text only, with no markdown, headings, bullets, or asterisks. When relevant, "
        "summarize today's classes, identify free study time from the schedule, remind about "
        "due assignments, and say what task comes next. Be concise and clear.\n\n"
        f"Schedule context:\n{prompt_context}"
    )
    endpoint = _chat_completions_url(base_url)
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "HTTP-Referer": "http://localhost",
        "X-Title": "StudyFlow Planner",
    }

    def request(model_name: str) -> requests.Response:
        return requests.post(
            endpoint,
            headers=headers,
            json={
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question.strip()},
                ],
                "temperature": 0.4,
            },
            timeout=(5, 45),
        )

    response = request(model)
    if response.status_code == 429 and model != "openrouter/free":
        LOGGER.info("OpenRouter model is rate-limited; retrying with openrouter/free.")
        response = request("openrouter/free")
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError("OpenRouter returned an empty assistant response.")
    return content.strip()


def _recognize(audio: Any, recognizer: Any) -> str:
    errors: list[Exception] = []
    for language in ("bn-BD", "en-US"):
        try:
            return recognizer.recognize_google(audio, language=language)
        except Exception as exc:
            errors.append(exc)
    raise RuntimeError(
        "Speech could not be recognized in Bangla or English. Please try again."
    ) from errors[-1]


def listen_once(stop_event: threading.Event) -> str:
    try:
        import speech_recognition as sr
    except ImportError as exc:
        raise RuntimeError(
            "Voice input is unavailable. Install SpeechRecognition with its audio extra."
        ) from exc
    recognizer = sr.Recognizer()
    with sr.Microphone() as source:
        recognizer.adjust_for_ambient_noise(source, duration=0.4)
        if stop_event.is_set():
            return ""
        audio = recognizer.listen(source, timeout=8, phrase_time_limit=15)
    if stop_event.is_set():
        return ""
    return _recognize(audio, recognizer).strip()


def _has_wake_word(text: str) -> bool:
    normalized = re.sub(r"[^a-z ]", " ", text.lower())
    normalized = " ".join(normalized.split())
    return any(phrase in normalized for phrase in ("hey ash", "he ash", "hey aish"))


def listen_for_wake_word(
    stop_event: threading.Event,
    busy_event: threading.Event,
    microphone_lock: threading.Lock,
    on_wake: Any,
    on_error: Any,
) -> None:
    try:
        import speech_recognition as sr
    except ImportError as exc:
        on_error(
            "Wake-word listening is unavailable. Install SpeechRecognition with its audio extra."
        )
        return

    recognizer = sr.Recognizer()
    try:
        with sr.Microphone() as source:
            recognizer.adjust_for_ambient_noise(source, duration=0.4)
            while not stop_event.is_set():
                if busy_event.wait(0.1):
                    continue
                try:
                    with microphone_lock:
                        if stop_event.is_set() or busy_event.is_set():
                            continue
                        audio = recognizer.listen(
                            source, timeout=1, phrase_time_limit=4
                        )
                except sr.WaitTimeoutError:
                    continue
                if stop_event.is_set() or busy_event.is_set():
                    continue
                try:
                    transcript = _recognize(audio, recognizer)
                except RuntimeError:
                    continue
                if _has_wake_word(transcript):
                    busy_event.set()
                    on_wake(source, recognizer)
    except Exception as exc:
        if not stop_event.is_set():
            LOGGER.exception("Wake-word listener stopped unexpectedly.")
            on_error(f"Wake-word listening stopped: {exc}")


def listen_after_wake(
    source: Any,
    recognizer: Any,
    stop_event: threading.Event,
) -> str:
    recognizer.adjust_for_ambient_noise(source, duration=0.2)
    audio = recognizer.listen(source, timeout=8, phrase_time_limit=15)
    if stop_event.is_set():
        return ""
    return _recognize(audio, recognizer).strip()


def play_listening_chime() -> None:
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_OK)
    except (ImportError, RuntimeError):
        LOGGER.debug("Could not play the listening chime.", exc_info=True)


def speak_reply(text: str, stop_event: threading.Event) -> None:
    try:
        _speak_with_edge_tts(text, stop_event)
    except Exception:
        if stop_event.is_set():
            return
        LOGGER.info("edge-TTS speech unavailable; using offline speech.", exc_info=True)
        _speak_offline(text, stop_event)


def _speak_with_edge_tts(text: str, stop_event: threading.Event) -> None:
    import edge_tts
    import pygame

    voice = (
        "bn-BD-NabanitaNeural"
        if re.search(r"[\u0980-\u09ff]", text)
        else "en-US-AriaNeural"
    )

    async def synthesize(path: str) -> None:
        await edge_tts.Communicate(text, voice).save(path)

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as audio:
        path = Path(audio.name)
    try:
        asyncio.run(synthesize(str(path)))
        if stop_event.is_set():
            return
        if not pygame.mixer.get_init():
            pygame.mixer.init()
        pygame.mixer.set_num_channels(max(pygame.mixer.get_num_channels(), 3))
        channel = pygame.mixer.Channel(2)
        channel.play(pygame.mixer.Sound(str(path)))
        while channel.get_busy() and not stop_event.wait(0.1):
            pass
        if stop_event.is_set():
            channel.stop()
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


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
        if pygame.mixer.get_init():
            pygame.mixer.Channel(2).stop()
    except pygame.error:
        LOGGER.debug("Could not stop assistant audio.", exc_info=True)
